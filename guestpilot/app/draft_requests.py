"""Authenticated draft jobs using the existing Codex reply generator."""

import base64
import binascii
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, model_validator

from app.create_draft import (
    MAX_PHOTO_BYTES, DraftRequest, Id, app as draft_app, build_draft, prepare_photo, require_pms_token,
)
from app.pms_inbox import load_imported_booking

jobs_router = APIRouter()

logger = logging.getLogger(__name__)
worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pms-draft")
job_lock = Lock()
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


@dataclass
class Job:
    result: JobResult
    finished_at: float | None = None


jobs: dict[UUID, Job] = {}


def expire_jobs():
    cutoff = monotonic() - RETENTION_SECONDS
    for job_id, job in list(jobs.items()):
        if job.finished_at is not None and job.finished_at <= cutoff:
            del jobs[job_id]


def process_draft_job(job, request, booking, photo_folder, photos_by_message):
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


def enqueue_draft_job(payload, photo_folder=None, inline_photos=None):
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
            text = "[Image attached]"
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
    job = Job(result)
    with job_lock:
        expire_jobs()
        if len(jobs) >= MAX_JOBS or sum(j.finished_at is None for j in jobs.values()) >= MAX_ACTIVE_JOBS:
            raise HTTPException(429, "Draft service is busy. Try again shortly.",
                                headers={"Retry-After": "5"})
        jobs[result.job_id] = job
        try:
            worker.submit(process_draft_job, job, request, booking, photo_folder, photos_by_message)
        except RuntimeError as exc:
            del jobs[result.job_id]
            raise HTTPException(503, "Draft worker is unavailable.") from exc
        return result.model_copy()


AUTH = [Depends(require_pms_token)]
PREFIX = "/api/v1/pms/draft-jobs"


@jobs_router.post(PREFIX, status_code=202, response_model=JobResult, response_model_exclude_none=True,
          dependencies=AUTH)
def submit_draft(payload: PMSPayload, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if isinstance(payload, list):
        payload = payload[0]
    attachments = {
        index: message.photo_base64 for index, message in enumerate(payload.messages)
        if message.photo_base64 is not None
    }
    if not attachments:
        return enqueue_draft_job(payload)
    folder = TemporaryDirectory(prefix="pms-photos-")
    try:
        photos = prepare_inline_photos(attachments, Path(folder.name))
        return enqueue_draft_job(payload, photo_folder=folder, inline_photos=photos)
    except Exception:
        folder.cleanup()
        raise


@jobs_router.get(PREFIX + "/{job_id}", response_model=JobResult, response_model_exclude_none=True,
         dependencies=AUTH)
def read_draft_job(job_id: UUID, response: Response):
    with job_lock:
        expire_jobs()
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "Draft job not found or expired.")
        response.headers["Cache-Control"] = "no-store"
        return job.result.model_copy()


# Compatibility for existing services started with draft_requests:app.
app = FastAPI(title="Olivier Apartments Draft Jobs", lifespan=draft_app.router.lifespan_context)
app.include_router(jobs_router)
