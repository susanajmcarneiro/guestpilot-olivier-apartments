"""Authenticated reply jobs using the existing Codex reply generator."""

import asyncio
import base64
import binascii
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import requests
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, model_validator

from app.create_reply import (
    MAX_PHOTO_BYTES, PHOTO_PLACEHOLDER, ReplyRequest, Id, build_reply, prepare_photo, require_pms_token,
)
from app.pms_inbox import load_imported_booking
from app.reply_store import ReplyStore
from reply_generator import reply_shutdown

jobs_router = APIRouter()

logger = logging.getLogger(__name__)
CALLBACK_RETRY_DELAYS = (1, 5, 15, 30)
DISPATCH_INTERVAL = 0.2
CLEANUP_INTERVAL = 60
CALLBACK_WORKERS = 4
MAX_TOTAL_PHOTO_BYTES = 20 * 1024**2
MAX_ENCODED_PHOTO_LENGTH = 4 * ((MAX_PHOTO_BYTES + 2) // 3)

PMSId = Id | int


class PMSMessage(BaseModel):
    message_id: PMSId
    sender: Literal["G", "H"]
    text: str | None = Field(default=None, max_length=4000)
    photo_base64: str | None = Field(default=None, description="Standard base64 image data without a data URL prefix")


class Booking(BaseModel):
    apt_id: Id
    arrival: date
    departure: date
    n_guests: int | None = Field(default=None, ge=1)
    n_children: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def check_booking(self):
        if self.departure <= self.arrival:
            raise ValueError("departure must be after arrival")
        if self.n_guests is not None and (self.n_children or 0) > self.n_guests:
            raise ValueError("n_children cannot exceed n_guests")
        return self


class PMSRequest(BaseModel):
    conversation_id: PMSId
    booking_id: PMSId
    booking: Booking | None = None
    messages: list[PMSMessage] = Field(alias="Messages", min_length=1, max_length=30)

    @model_validator(mode="after")
    def check_thread(self):
        if self.messages[-1].sender != "G":
            raise ValueError("The final message must be from the guest (G)")
        if len({str(message.message_id) for message in self.messages}) != len(self.messages):
            raise ValueError("Message identifiers must be unique in the thread")
        return self


PMSPayload = PMSRequest | Annotated[list[PMSRequest], Field(min_length=1, max_length=1)]


class ReplyMessage(BaseModel):
    sender: Literal["H"] = "H"
    text: str


class JobResult(BaseModel):
    job_id: UUID
    conversation_id: PMSId
    booking_id: PMSId
    reply_to_message_id: PMSId
    status: Literal["queued", "running", "completed", "failed"] = "queued"
    reply: ReplyMessage | None = None
    staff_note: str | None = None
    error_code: int | None = None


@dataclass(frozen=True)
class CallbackSettings:
    url: str
    token: str


def callback_settings():
    url = os.getenv("PMS_CALLBACK_URL", "").strip()
    token = os.getenv("PMS_CALLBACK_TOKEN", "")
    if not url and not token:
        return None
    try:
        address = urlsplit(url)
        valid_url = (address.scheme == "https" and address.hostname and address.username is None
                     and "#" not in url and address.port != 0
                     and not re.search(r"[\s\x00-\x1f\x7f\\]", url))
        if valid_url:
            requests.Request("POST", url).prepare()
    except (ValueError, requests.RequestException):
        valid_url = False
    if not valid_url or not re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", token):
        logger.warning("PMS callback delivery disabled. Configure both PMS_CALLBACK_URL as an HTTPS URL and "
                       "PMS_CALLBACK_TOKEN as a valid bearer token. Polling remains available.")
        return None
    return CallbackSettings(url, token)


def load_result(row):
    status, data = row
    result = JobResult.model_validate_json(data)
    result.status = status
    return result


class ReplyJobs:
    def __init__(self):
        self.callback = callback_settings()
        self.store = ReplyStore()
        self.scratch = self.store.path.with_name(self.store.path.name + ".reply-photos")
        self.stop = Event()
        self.dispatcher = Thread(target=self.dispatch, name="pms-dispatch")
        self.dispatcher.start()

    def dispatch(self):
        # Keep the lock across generation, HTTP delivery and their commits.
        # The OS releases it on process death so another instance can recover.
        lock_path = self.store.path.with_name(self.store.path.name + ".reply-worker.lock")
        while not self.stop.is_set():
            try:
                with lock_path.open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self.stop.wait(1)
                        continue
                    if self.scratch.exists():
                        shutil.rmtree(self.scratch)
                    self.scratch.mkdir(mode=0o700)
                    try:
                        self.run_workers()
                    finally:
                        self.scratch.rmdir()
            except Exception:
                logger.exception("Reply dispatcher unavailable. Retrying.")
                self.stop.wait(1)

    def run_workers(self):
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="pms-reply") as generation, \
             ThreadPoolExecutor(max_workers=CALLBACK_WORKERS, thread_name_prefix="pms-callback") as callbacks:
            generation_task = None
            deliveries = {}
            cleanup_at = 0
            while not self.stop.is_set():
                if monotonic() >= cleanup_at:
                    self.store.cleanup()
                    cleanup_at = monotonic() + CLEANUP_INTERVAL
                if generation_task is not None and generation_task.done():
                    generation_task.result()
                    generation_task = None
                if generation_task is None:
                    job = self.store.claim_generation()
                    if job:
                        generation_task = generation.submit(process_reply_job, self, *job)
                for job_id, task in list(deliveries.items()):
                    if task.done():
                        task.result()
                        del deliveries[job_id]
                if self.callback and len(deliveries) < CALLBACK_WORKERS:
                    for job_id, result, attempts in self.store.due_callbacks():
                        if job_id not in deliveries:
                            deliveries[job_id] = callbacks.submit(deliver_callback, self, job_id, result, attempts)
                        if len(deliveries) >= CALLBACK_WORKERS:
                            break
                self.stop.wait(DISPATCH_INTERVAL)

    def close(self):
        self.stop.set()
        self.dispatcher.join()


@asynccontextmanager
async def reply_jobs_lifespan(application):
    queue = application.state.reply_jobs = ReplyJobs()
    try:
        yield
    finally:
        queue.stop.set()
        await asyncio.to_thread(queue.close)


def deliver_callback(queue, job_id, result, attempts):
    if queue.stop.is_set():
        return
    callback = queue.callback
    attempt = attempts + 1
    retry = False
    try:
        headers = {"Authorization": f"Bearer {callback.token}"}
        with requests.Session() as session:
            # Keep ambient netrc credentials from replacing the callback bearer token.
            session.trust_env = False
            with session.post(callback.url, json=json.loads(result), headers=headers,
                              timeout=(5, 10), allow_redirects=False, stream=True) as response:
                status = response.status_code
        if not 200 <= status < 300:
            logger.warning("PMS callback for job %s returned HTTP %s on attempt %s.", job_id, status, attempt)
            retry = status in (408, 429) or 500 <= status < 600
    except requests.RequestException as exc:
        logger.warning("PMS callback for job %s raised %s on attempt %s.", job_id, type(exc).__name__, attempt)
        retry = not isinstance(exc, (requests.exceptions.InvalidURL, requests.exceptions.InvalidHeader))
    except Exception as exc:
        logger.error("PMS callback for job %s raised %s.", job_id, type(exc).__name__)

    delay = CALLBACK_RETRY_DELAYS[attempts] if retry and attempts < len(CALLBACK_RETRY_DELAYS) else None
    if retry and delay is None:
        logger.error("PMS callback for job %s exhausted its retries.", job_id)
    queue.store.finish_callback_attempt(job_id, attempt, delay)


def process_reply_job(queue, job_id, result_data, generation_input):
    if queue.stop.is_set():
        return
    token = reply_shutdown.set(queue.stop)
    result = JobResult.model_validate_json(result_data)
    try:
        data = json.loads(generation_input)
        request = ReplyRequest.model_validate(data["request"])
        with TemporaryDirectory(dir=queue.scratch) as directory:
            photos = {}
            for index, encoded in data["photos"].items():
                path = Path(directory) / f"photo-{index}.jpg"
                path.write_bytes(base64.b64decode(encoded))
                photos[int(index)] = path
            generated = build_reply(request, booking=tuple(data["booking"]), photos_by_message=photos)
        result.status = "completed"
        result.reply = ReplyMessage(text=generated.reply)
        result.staff_note = generated.staff_note
    except Exception as exc:
        if queue.stop.is_set():
            return  # Keep the input so the next dispatcher can recover the job.
        if not isinstance(exc, HTTPException):
            logger.error("Reply job %s raised %s", job_id, type(exc).__name__)
        result.status = "failed"
        result.error_code = exc.status_code if isinstance(exc, HTTPException) else 500
    finally:
        reply_shutdown.reset(token)
    queue.store.finish_generation(job_id, result.status, result.model_dump_json(exclude_none=True))


def prepare_inline_photos(attachments):
    photos = {}
    total_bytes = 0
    for index, value in attachments.items():
        if len(value) > MAX_ENCODED_PHOTO_LENGTH:
            raise HTTPException(413, "Each photo must be at most 10 MiB.")
        try:
            data = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "photo_base64 must contain standard base64 image data.") from exc
        total_bytes += len(data)
        if total_bytes > MAX_TOTAL_PHOTO_BYTES:
            raise HTTPException(413, "Photos must total at most 20 MiB per reply request.")
        prepared = BytesIO()
        prepare_photo(BytesIO(data), prepared)
        photos[index] = base64.b64encode(prepared.getvalue()).decode("ascii")
    return photos


def enqueue_reply_job(queue, payload, fingerprint, inline_photos=None):
    inline_photos = inline_photos or {}
    last_index = len(payload.messages) - 1
    latest = payload.messages[-1]
    if last_index not in inline_photos and not (latest.text or "").strip():
        raise HTTPException(422, "The final guest message needs text or an uploaded photo.")

    messages = []
    photos_by_message = {}
    for index, message in enumerate(payload.messages):
        if index in inline_photos:
            photos_by_message[len(messages)] = inline_photos[index]
        text = (message.text or "").strip()
        if not text:
            if index not in inline_photos:
                continue
            text = PHOTO_PLACEHOLDER
        messages.append({"sender": "guest" if message.sender == "G" else "staff", "text": text})
    request = ReplyRequest(conversation_id=str(payload.conversation_id),
                           reservation_id=str(payload.booking_id), messages=messages)
    if payload.booking is None:
        booking = load_imported_booking(payload.booking_id)
    else:
        reservation = payload.booking.model_dump(mode="json", exclude_none=True)
        reservation["n_days"] = (payload.booking.departure - payload.booking.arrival).days
        booking = (reservation, {"timezone": "Europe/Lisbon"})
    result = JobResult(job_id=uuid4(), conversation_id=payload.conversation_id,
                       booking_id=payload.booking_id,
                       reply_to_message_id=payload.messages[-1].message_id)
    if queue.stop.is_set():
        raise HTTPException(503, "Reply worker is shutting down.")
    data = {"request": request.model_dump(mode="json"), "booking": booking, "photos": photos_by_message}
    row = queue.store.insert(str(result.job_id), fingerprint, result.model_dump_json(exclude_none=True),
                             json.dumps(data, ensure_ascii=False), queue.callback is not None)
    return load_result(row)


AUTH = [Depends(require_pms_token)]


@jobs_router.post(
    "/api/v1/Chatbot_CreateReply", status_code=202, response_model=JobResult,
    response_model_exclude_none=True, dependencies=AUTH,
    description="Queue a reply from text, Base64 photos, or both. When a PMS callback is configured, "
                "GuestPilot POSTs the completed or failed JobResult as JSON with a dedicated bearer token. "
                "The receiver should deduplicate by job_id and return a 2xx after saving the result.",
)
def submit_reply(payload: PMSPayload, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if isinstance(payload, list):
        payload = payload[0]
    attachments = {
        index: message.photo_base64 for index, message in enumerate(payload.messages)
        if message.photo_base64 is not None
    }
    queue = request.app.state.reply_jobs
    fingerprint = hashlib.sha256(payload.model_dump_json(by_alias=True).encode()).hexdigest()
    existing = queue.store.get(fingerprint=fingerprint)
    if existing:
        return load_result(existing)
    return enqueue_reply_job(queue, payload, fingerprint, prepare_inline_photos(attachments))


@jobs_router.get(
    "/api/v1/chatbot_GetReply/{job_id}", response_model=JobResult, response_model_exclude_none=True,
    dependencies=AUTH, description="Retrieve job status or recover the result if a callback did not arrive.",
)
def read_reply_job(job_id: UUID, request: Request, response: Response):
    queue = request.app.state.reply_jobs
    row = queue.store.get(job_id=str(job_id))
    if row is None:
        raise HTTPException(404, "Reply job not found or expired.")
    response.headers["Cache-Control"] = "no-store"
    return load_result(row)
