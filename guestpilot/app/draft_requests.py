"""Authenticated draft jobs using the existing Codex reply generator."""

import base64
import binascii
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import requests
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, model_validator

from app.create_draft import (
    MAX_PHOTO_BYTES, PHOTO_PLACEHOLDER, DraftRequest, Id, build_draft, prepare_photo, require_pms_token,
)
from app.pms_inbox import load_imported_booking

jobs_router = APIRouter()

logger = logging.getLogger(__name__)
worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pms-draft")
callback_worker = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pms-callback")
job_lock = Lock()
CALLBACK_RETRY_DELAYS = (1, 5, 15, 30)
RETENTION_SECONDS = 3600
MAX_ACTIVE_JOBS = 8
MAX_JOBS = 128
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


class SuggestedMessage(BaseModel):
    sender: Literal["H"] = "H"
    text: str


class JobResult(BaseModel):
    job_id: UUID
    conversation_id: PMSId
    booking_id: PMSId
    reply_to_message_id: PMSId
    status: Literal["queued", "running", "completed", "failed"] = "queued"
    draft: SuggestedMessage | None = None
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
                     and not address.fragment and address.port != 0)
    except ValueError:
        valid_url = False
    if not valid_url or not re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", token):
        raise ValueError("Configure PMS_CALLBACK_URL as an HTTPS URL and PMS_CALLBACK_TOKEN as a bearer token.")
    return CallbackSettings(url, token)


@dataclass
class Job:
    result: JobResult
    finished_at: float | None = None
    callback_pending: bool = False


jobs: dict[UUID, Job] = {}


def expire_jobs():
    cutoff = monotonic() - RETENTION_SECONDS
    for job_id, job in list(jobs.items()):
        if not job.callback_pending and job.finished_at is not None and job.finished_at <= cutoff:
            del jobs[job_id]


def deliver_callback(job, callback):
    try:
        payload = job.result.model_dump(mode="json", exclude_none=True)
        headers = {"Authorization": f"Bearer {callback.token}"}
        with requests.Session() as session:
            # Keep ambient netrc credentials from replacing the callback bearer token.
            session.trust_env = False
            for attempt, delay in enumerate((0, *CALLBACK_RETRY_DELAYS), start=1):
                if delay:
                    sleep(delay)
                try:
                    with session.post(callback.url, json=payload, headers=headers,
                                       timeout=(5, 10), allow_redirects=False, stream=True) as response:
                        status = response.status_code
                    if 200 <= status < 300:
                        return
                    logger.warning("PMS callback for job %s returned HTTP %s on attempt %s.",
                                   job.result.job_id, status, attempt)
                    if status not in (408, 429) and not 500 <= status < 600:
                        break
                except requests.RequestException as exc:
                    logger.warning("PMS callback for job %s raised %s on attempt %s.",
                                   job.result.job_id, type(exc).__name__, attempt)
                    if isinstance(exc, (requests.exceptions.InvalidURL, requests.exceptions.InvalidHeader)):
                        break
        logger.error("PMS callback for job %s could not be delivered.", job.result.job_id)
    finally:
        with job_lock:
            job.callback_pending = False


def process_draft_job(job, request, booking, photo_folder, photos_by_message, callback):
    with job_lock:
        job.result.status = "running"
    try:
        reply = build_draft(request, booking=booking, photos_by_message=photos_by_message)
        draft = SuggestedMessage(text=reply.draft)
    except Exception as exc:
        if not isinstance(exc, HTTPException):
            logger.error("Draft job %s raised %s", job.result.job_id, type(exc).__name__)
        with job_lock:
            job.result.status = "failed"
            job.result.error_code = exc.status_code if isinstance(exc, HTTPException) else 500
            job.finished_at = monotonic()
    else:
        with job_lock:
            job.result.status = "completed"
            job.result.draft = draft
            job.result.staff_note = reply.staff_note
            job.finished_at = monotonic()
    finally:
        if callback:
            try:
                callback_worker.submit(deliver_callback, job, callback)
            except RuntimeError:
                with job_lock:
                    job.callback_pending = False
                logger.error("PMS callback worker unavailable for job %s.", job.result.job_id)
        if photo_folder:
            photo_folder.cleanup()


def prepare_inline_photos(attachments, directory):
    paths = {}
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
            raise HTTPException(413, "Photos must total at most 20 MiB per draft request.")
        path = directory / f"photo-{index}.jpg"
        prepare_photo(BytesIO(data), path)
        paths[index] = path
    return paths


def enqueue_draft_job(payload, callback, photo_folder=None, inline_photos=None):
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
    request = DraftRequest(conversation_id=str(payload.conversation_id),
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
    job = Job(result, callback_pending=callback is not None)
    with job_lock:
        expire_jobs()
        if len(jobs) >= MAX_JOBS or sum(j.finished_at is None for j in jobs.values()) >= MAX_ACTIVE_JOBS:
            raise HTTPException(429, "Draft service is busy. Try again shortly.",
                                headers={"Retry-After": "5"})
        jobs[result.job_id] = job
        try:
            worker.submit(process_draft_job, job, request, booking, photo_folder, photos_by_message, callback)
        except RuntimeError as exc:
            del jobs[result.job_id]
            raise HTTPException(503, "Draft worker is unavailable.") from exc
        return result.model_copy()


AUTH = [Depends(require_pms_token)]


@jobs_router.post(
    "/api/v1/Chatbot_CreateReply", status_code=202, response_model=JobResult,
    response_model_exclude_none=True, dependencies=AUTH,
    description="Queue a draft from text, Base64 photos, or both. When a PMS callback is configured, "
                "GuestPilot POSTs the completed or failed JobResult as JSON with a dedicated bearer token. "
                "The receiver should deduplicate by job_id and return a 2xx after saving the result.",
)
def submit_draft(payload: PMSPayload, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if isinstance(payload, list):
        payload = payload[0]
    attachments = {
        index: message.photo_base64 for index, message in enumerate(payload.messages)
        if message.photo_base64 is not None
    }
    callback = request.app.state.pms_callback
    if not attachments:
        return enqueue_draft_job(payload, callback)
    folder = TemporaryDirectory(prefix="pms-photos-")
    try:
        photos = prepare_inline_photos(attachments, Path(folder.name))
        return enqueue_draft_job(payload, callback, photo_folder=folder, inline_photos=photos)
    except Exception:
        folder.cleanup()
        raise


@jobs_router.get(
    "/api/v1/chatbot_GetReply/{job_id}", response_model=JobResult, response_model_exclude_none=True,
    dependencies=AUTH, description="Retrieve job status or recover the result if a callback did not arrive.",
)
def read_draft_job(job_id: UUID, response: Response):
    with job_lock:
        expire_jobs()
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "Draft job not found or expired.")
        response.headers["Cache-Control"] = "no-store"
        return job.result.model_copy()
