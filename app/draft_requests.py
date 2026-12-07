"""Authenticated draft jobs using the existing Codex reply generator."""

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field, ValidationError, model_validator

from app.create_draft import DraftRequest, Id, app as draft_app, build_draft, prepare_photo, require_pms_token

jobs_router = APIRouter()

logger = logging.getLogger(__name__)
worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pms-draft")
job_lock = Lock()
RETENTION_SECONDS = 3600
MAX_ACTIVE_JOBS = 8
MAX_JOBS = 128

PMSId = Id | int


class PMSMessage(BaseModel):
    message_id: PMSId
    sender: Literal["G", "H"]
    text: str | None = Field(default=None, max_length=4000)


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
    booking: Booking
    messages: list[PMSMessage] = Field(alias="Messages", min_length=1, max_length=30)

    @model_validator(mode="after")
    def check_thread(self):
        if self.messages[-1].sender != "G":
            raise ValueError("The final message must be from the guest (G)")
        if len({str(message.message_id) for message in self.messages}) != len(self.messages):
            raise ValueError("Message identifiers must be unique in the thread")
        return self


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


def process_draft_job(job, request, booking, photo, photo_folder):
    with job_lock:
        job.result.status = "running"
    try:
        reply = build_draft(request, photo=photo, booking=booking)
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


def enqueue_draft_job(payload, photo=None, photo_folder=None):
    messages = []
    for index, message in enumerate(payload.messages):
        text = (message.text or "").strip()
        if not text:
            if photo and index == len(payload.messages) - 1:
                text = "[Image attached]"
            else:
                raise HTTPException(422, "Each message needs text except a guest message with the uploaded photo.")
        messages.append({"sender": "guest" if message.sender == "G" else "staff", "text": text})
    request = DraftRequest(conversation_id=str(payload.conversation_id),
                           reservation_id=str(payload.booking_id), messages=messages)
    reservation = payload.booking.model_dump(mode="json", exclude_none=True)
    reservation["n_days"] = (payload.booking.departure - payload.booking.arrival).days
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
            worker.submit(process_draft_job, job, request, (reservation, {"timezone": "Europe/Lisbon"}),
                          photo, photo_folder)
        except RuntimeError as exc:
            del jobs[result.job_id]
            raise HTTPException(503, "Draft worker is unavailable.") from exc
        return result.model_copy()


AUTH = [Depends(require_pms_token)]
PREFIX = "/api/v1/pms/draft-jobs"


@jobs_router.post(PREFIX, status_code=202, response_model=JobResult, response_model_exclude_none=True,
          dependencies=AUTH)
def submit_draft(payload: PMSRequest, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return enqueue_draft_job(payload)


@jobs_router.post(PREFIX + "/photo", status_code=202, response_model=JobResult,
          response_model_exclude_none=True, dependencies=AUTH)
def submit_photo(
    response: Response,
    request_json: Annotated[str, Form(description="Same JSON as the text draft request")],
    photo: Annotated[UploadFile, File(description="One photo from the final guest message")],
):
    try:
        payload = PMSRequest.model_validate_json(request_json)
    except ValidationError as exc:
        raise HTTPException(422, "Invalid conversation or booking in request_json.") from exc
    folder = TemporaryDirectory(prefix="pms-photo-")
    try:
        path = Path(folder.name, "guest.jpg")
        prepare_photo(photo.file, path)
        result = enqueue_draft_job(payload, path, folder)
    except Exception:
        folder.cleanup()
        raise
    response.headers["Cache-Control"] = "no-store"
    return result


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
