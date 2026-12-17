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
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import requests
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import (
    AliasChoices, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer, PrivateAttr, WithJsonSchema, field_validator, model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from app.reply_context import (
    MAX_PHOTO_BYTES, PHOTO_PLACEHOLDER, ReplyRequest, Id, build_reply, prepare_photo, require_pms_token,
)
from app.operations import ERROR_DETAILS, apartment_label, first_label, prune_events, record_event
from app.pms_database import load_lodging_unit, remove_booking_snapshot
from app.pms_validation import ExportRoute, FIELD_ERRORS, UTC_TIMESTAMP_SCHEMA, require_utc_timestamp
from app.reply_database import ReplyStore
from reply_generator import reply_shutdown

jobs_router = APIRouter(route_class=ExportRoute)

logger = logging.getLogger(__name__)
CALLBACK_RETRY_DELAYS = (1, 5, 15, 30)
DISPATCH_INTERVAL = 0.2
CLEANUP_INTERVAL = 60
CALLBACK_WORKERS = 4
MAX_PHOTOS = 30
MAX_TOTAL_PHOTO_BYTES = 20 * 1024**2
MAX_ENCODED_PHOTO_LENGTH = 4 * ((MAX_PHOTO_BYTES + 2) // 3)

MessageId = Annotated[
    Id | int, WithJsonSchema({"type": "string", "minLength": 1, "maxLength": 200}, mode="validation"),
]
ResultId = Annotated[Id | int, PlainSerializer(str, return_type=str, when_used="json")]


def require_integer(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        raise ValueError("n_guests must be a positive integer.")
    return value


QueryDate = Annotated[AwareDatetime, BeforeValidator(require_utc_timestamp), WithJsonSchema(UTC_TIMESTAMP_SCHEMA)]
Photo = Annotated[str, Field(
    max_length=MAX_ENCODED_PHOTO_LENGTH, description="Standard base64 image data without a data URL prefix",
)]

SENT_AT_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$"


class ConversationMessage(BaseModel):
    message_id: MessageId
    sender: Literal["G", "H"]
    sent_at: AwareDatetime | None = Field(
        default=None,
        description="Message send time in ISO 8601. Include seconds and Z or a UTC offset such as +01:00.",
        json_schema_extra={"pattern": SENT_AT_PATTERN, "examples": ["2027-01-02T14:30:00Z"]},
    )
    text: str | None = Field(default=None, description="The latest guest message needs at least 1 non-whitespace character or a photo. No fixed text limit.")
    photo_base64: SkipJsonSchema[Photo | None] = None
    photos_base64: list[Photo] | None = Field(default=None, max_length=MAX_PHOTOS)

    # datetime keeps only six fractional digits. OutSystems may supply more.
    _fraction_tail: str = PrivateAttr(default="")

    @model_validator(mode="wrap")
    @classmethod
    def retain_precision(cls, data, handler):
        message = handler(data)
        if isinstance(data, dict) and message.sent_at is not None:
            fraction = re.search(r"\.([0-9]+)", data["sent_at"])
            if fraction:
                message._fraction_tail = fraction[1][6:].rstrip("0")
        return message

    def recorded_time(self):
        if self.sent_at is None:
            return None
        if not self._fraction_tail:
            return self.sent_at.isoformat()
        return self.sent_at.isoformat(timespec="microseconds").replace("+00:00", self._fraction_tail + "+00:00")

    @field_validator("sent_at", mode="before")
    @classmethod
    def validate_timestamp(cls, value):
        if value is not None and (not isinstance(value, str) or not re.fullmatch(SENT_AT_PATTERN, value)):
            raise ValueError("Use a date and time with a UTC offset, such as 2027-01-02T14:30:00Z.")
        return value

    @field_validator("sent_at")
    @classmethod
    def normalize_timestamp(cls, value):
        if value is None:
            return None
        try:
            return value.astimezone(UTC)
        except OverflowError as exc:
            raise ValueError("The timestamp is outside the supported date range.") from exc


class Reservation(BaseModel):
    conversation_id: Id
    booking_id: Id
    apt_id: Id
    arrival: datetime
    departure: datetime
    n_guests: int
    n_children: int | None
    additional_information: dict


class LatestHostMessage(ValueError):
    def __init__(self, submitted_index):
        self.submitted_index = submitted_index
        super().__init__("The latest message must be from the guest (G)")


class CreateReplyRequest(BaseModel):
    model_config = ConfigDict(extra="allow", json_schema_extra={
        "examples": [{"Messages": [{"message_id": "M101", "sender": "G", "sent_at": "2027-01-02T14:30:00Z",
                                   "text": "What time is check-in?"}]}],
    })

    n_children: int | None = Field(default=None, ge=0)
    messages: list[ConversationMessage] = Field(
        alias="Messages", min_length=1,
        description="At least 1 message, no fixed maximum count. Use unique message IDs (1–200 characters). Timestamped messages are sorted oldest first. "
                    "Messages without timestamps stay in place, and equal timestamps keep their submitted order. "
                    "The last message after sorting must be from the guest and contain text or a photo.",
    )

    @model_validator(mode="after")
    def check_thread(self):
        # Keep undated messages in their submitted slots.
        dated = sorted((message for message in self.messages if message.sent_at is not None),
                       key=lambda message: (message.sent_at, message._fraction_tail))
        submitted = self.messages
        dated_messages = iter(dated)
        self.messages = [next(dated_messages) if message.sent_at is not None else message
                         for message in self.messages]
        if self.messages[-1].sender != "G":
            raise LatestHostMessage(next(i for i, msg in enumerate(submitted) if msg is self.messages[-1]))
        if len({str(message.message_id) for message in self.messages}) != len(self.messages):
            raise ValueError("Message identifiers must be unique in the thread")
        return self


class ReplyMessage(BaseModel):
    sender: Literal["H"] = "H"
    text: str


class ReplyResult(BaseModel):
    reply_id: UUID = Field(validation_alias=AliasChoices("reply_id", "job_id"))
    conversation_id: ResultId
    booking_id: ResultId
    reply_to_message_id: ResultId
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
    result = ReplyResult.model_validate_json(data)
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
                    prune_events()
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
    remove_booking_snapshot()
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
    status = None
    detail = f"Tentativa {attempt}"
    try:
        headers = {"Authorization": f"Bearer {callback.token}"}
        body = ReplyResult.model_validate_json(result).model_dump(mode="json", exclude_none=True)
        with requests.Session() as session:
            # Keep ambient netrc credentials from replacing the callback bearer token.
            session.trust_env = False
            with session.post(callback.url, json=body, headers=headers,
                              timeout=(5, 10), allow_redirects=False, stream=True) as response:
                status = response.status_code
        if not 200 <= status < 300:
            logger.warning("PMS callback for job %s returned HTTP %s on attempt %s.", job_id, status, attempt)
            retry = status in (408, 429) or 500 <= status < 600
    except requests.RequestException as exc:
        detail += f" · {type(exc).__name__}"
        logger.warning("PMS callback for job %s raised %s on attempt %s.", job_id, type(exc).__name__, attempt)
        retry = not isinstance(exc, (requests.exceptions.InvalidURL, requests.exceptions.InvalidHeader))
    except Exception as exc:
        detail += f" · {type(exc).__name__}"
        logger.error("PMS callback for job %s raised %s.", job_id, type(exc).__name__)

    delay = CALLBACK_RETRY_DELAYS[attempts] if retry and attempts < len(CALLBACK_RETRY_DELAYS) else None
    if retry and delay is None:
        logger.error("PMS callback for job %s exhausted its retries.", job_id)
    queue.store.finish_callback_attempt(job_id, attempt, delay)
    if delay is not None:
        detail += f" · nova tentativa em {delay} s"
    record_event("Callback", "Entrega de resposta", status, status is None or not 200 <= status < 300,
                 detail, job_id)


def process_reply_job(queue, job_id, result_data, generation_input):
    if queue.stop.is_set():
        return
    token = reply_shutdown.set(queue.stop)
    result = ReplyResult.model_validate_json(result_data)
    detail = ""
    try:
        data = json.loads(generation_input)
        request = ReplyRequest.model_validate(data["request"])
        with TemporaryDirectory(dir=queue.scratch) as directory:
            photos = {}
            for index, attachments in data["photos"].items():
                # Earlier jobs stored one encoded image per message.
                if isinstance(attachments, str):
                    attachments = [attachments]
                paths = []
                for number, encoded in enumerate(attachments):
                    path = Path(directory) / f"photo-{index}-{number}.jpg"
                    path.write_bytes(base64.b64decode(encoded))
                    paths.append(path)
                photos[int(index)] = paths
            generated = build_reply(request, booking=tuple(data["booking"]), photos_by_message=photos)
        result.status = "completed"
        result.reply = ReplyMessage(text=generated.reply)
        result.staff_note = generated.staff_note
    except Exception as exc:
        if queue.stop.is_set():
            return  # Keep the input so the next dispatcher can recover the job.
        if not isinstance(exc, HTTPException):
            logger.error("Reply job %s raised %s", job_id, type(exc).__name__)
        detail = (ERROR_DETAILS.get(exc.detail, "Falha ao gerar a resposta")
                  if isinstance(exc, HTTPException) and isinstance(exc.detail, str) else type(exc).__name__)
        result.status = "failed"
        result.error_code = exc.status_code if isinstance(exc, HTTPException) else 500
    finally:
        reply_shutdown.reset(token)
    queue.store.finish_generation(job_id, result.status, result.model_dump_json(exclude_none=True))
    record_event("Resposta", "Geração", result.error_code, result.status == "failed", detail, job_id)


def prepare_inline_photos(attachments):
    if sum(map(len, attachments.values())) > MAX_PHOTOS:
        raise HTTPException(422, "Send at most 30 photos per reply request.")
    photos = {}
    total_bytes = 0
    for index, values in attachments.items():
        photos[index] = []
        for value in values:
            try:
                data = base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(422, "Photos must contain standard base64 image data.") from exc
            total_bytes += len(data)
            if total_bytes > MAX_TOTAL_PHOTO_BYTES:
                raise HTTPException(413, "Photos must total at most 20 MiB per reply request.")
            prepared = BytesIO()
            prepare_photo(BytesIO(data), prepared)
            photos[index].append(base64.b64encode(prepared.getvalue()).decode("ascii"))
    return photos


def enqueue_reply_job(queue, payload, reservation, apartment, fingerprint, inline_photos, labels):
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
        messages.append({
            "sender": "guest" if message.sender == "G" else "staff",
            "text": text,
            "sent_at": message.sent_at,
        })
    request = ReplyRequest(conversation_id=reservation.conversation_id,
                           reservation_id=reservation.booking_id, messages=messages)
    facts = reservation.model_dump(mode="json", exclude_none=True)
    facts["n_days"] = (reservation.departure.date() - reservation.arrival.date()).days
    result = ReplyResult(reply_id=uuid4(), conversation_id=reservation.conversation_id,
                       booking_id=reservation.booking_id,
                       reply_to_message_id=payload.messages[-1].message_id)
    if queue.stop.is_set():
        raise HTTPException(503, "Reply worker is shutting down.")
    data = {"request": request.model_dump(mode="json"), "booking": (facts, apartment), "photos": photos_by_message}
    conversation = [
        {
            "message_id": str(message.message_id),
            "sender": message.sender,
            "sent_at": message.recorded_time(),
            "text": message.text,
            "photo_count": len(inline_photos.get(index, ())),
        }
        for index, message in enumerate(payload.messages)
    ]
    row = queue.store.insert(str(result.reply_id), fingerprint, result.model_dump_json(exclude_none=True),
                             json.dumps(data, ensure_ascii=True), queue.callback is not None,
                             conversation=json.dumps(conversation, ensure_ascii=True), labels=labels)
    return load_result(row)


AUTH = [Depends(require_pms_token)]
AUTH_HEADER = {"parameters": [{
    "name": "Authorization", "in": "header", "required": True,
    "description": "Use Bearer followed by your API token.",
    "schema": {"type": "string"},
}]}


REPLY_VALIDATION_EXAMPLE = {"detail": [
    {"loc": ["query", "apt_id"], "type": "string_too_short",
     "msg": FIELD_ERRORS["apt_id", "string_too_short"]},
    {"loc": ["query", "n_guests"], "type": "greater_than_equal",
     "msg": FIELD_ERRORS["n_guests", "greater_than_equal"]},
    {"loc": ["body", "Messages"], "type": "too_short", "msg": FIELD_ERRORS["Messages", "too_short"]},
]}


@jobs_router.post(
    "/api/v1/Chatbot_CreateReply", operation_id="Chatbot_CreateReply",
    status_code=202, response_model=ReplyResult,
    response_model_exclude_none=True, dependencies=AUTH,
    openapi_extra={
        **AUTH_HEADER,
        "responses": {"422": {"content": {"application/json": {"example": REPLY_VALIDATION_EXAMPLE}}}},
    },
    summary="Create a reply",
    description="""**202 Accepted** · Use the reply ID to poll for the result or receive it by callback.

**Reservation**

- **Apartment** · `apt_id` must match an imported `PropertyCode`.
- **Guests** · `n_guests` ≥ 1. Optional `n_children` from 0 to `n_guests`.
- **Stay** · UTC timestamps. Departure must follow arrival.

**Messages**

- **Required** · At least one message with a unique `message_id` and `sender` (G or H).
- **Order** · GuestPilot orders dated messages oldest first. Undated messages stay in place.
- **Latest** · Guest (G) with at least 1 non-whitespace character or a photo.

**Photos**

- **Formats** · JPEG, PNG or WebP. Up to 30 photos per request.
- **Size** · 10 MiB and 32 megapixels per photo. 20 MiB decoded in total.

**Request limits**

- **JSON body** · 32 MiB by default, including Base64. Configurable via `reply_body_limit_mib`.

**Errors**

- **413** · Body, decoded image size or resolution exceeds the limit.
- **422** · Invalid fields, conversation or attachment. Read `detail`.

<details>
<summary>Technical details · parameters and timestamps</summary>

- Send **each query parameter once**: `conversation_id`, `booking_id`, `apt_id`, `n_guests`, `arrival`, `departure`.
- **IDs** · Strings, 1–200 characters after trimming. **Counts** · Integers. Send `n_children` in the body.
- **Stay** · ISO 8601 with seconds and UTC Z, e.g. `2027-01-02T14:30:00Z`. Fractional seconds optional.
- **Messages** · No fixed message count or text length cap. Unique string `message_id` per thread, 1–200 characters after trimming. G = guest, H = host.
- **sent_at** · Optional ISO 8601 with seconds and Z or ±HH:MM, e.g. `2027-01-02T15:40:00.1234567+01:00`.
- **Ordering** · Compare instants including fractional digits beyond microseconds. Ties keep submitted order. Missing or null times keep their original slots. Without timestamps, use submitted order.

</details>

<details>
<summary>Technical details · photo encoding and errors</summary>

- **Attachments** · `photos_base64` array per message. Legacy `photo_base64` string also accepted. Both count towards the request limits.
- **Encoding** · Standard Base64 without data URL prefixes. Maximum 13,981,016 encoded characters per photo. 20 MiB decoded uses about 26.7 MiB before JSON and text.
- **JSON** · Use unique keys and finite numbers. Send `Content-Type: application/json` and bearer authentication.
- **422 detail** · A string for a request-wide error, or a list of issues. Each issue includes `loc` (field path), `msg` (explanation) and `type` (code). Array indices start at zero in the submitted order.
- **404** · Apartment has not been imported.

</details>""",
)
def submit_reply(
    payload: CreateReplyRequest,
    request: Request,
    response: Response,
    conversation_id: Annotated[Id, Query()],
    booking_id: Annotated[Id, Query()],
    apt_id: Annotated[Id, Query(description="Imported PropertyCode, 1–200 characters after trimming.")],
    n_guests: Annotated[int, Field(ge=1), BeforeValidator(require_integer), Query(description="At least 1 guest.")],
    arrival: Annotated[QueryDate, Query()],
    departure: Annotated[QueryDate, Query()],
):
    response.headers["Cache-Control"] = "no-store"
    if any(len(request.query_params.getlist(key)) != 1 for key in
           ("conversation_id", "booking_id", "apt_id", "n_guests", "arrival", "departure")):
        raise HTTPException(422, "Each required query parameter must be supplied once.")
    if departure <= arrival:
        raise HTTPException(422, "departure must be after arrival")
    if payload.n_children is not None and payload.n_children > n_guests:
        raise HTTPException(422, "n_children cannot exceed n_guests")
    reservation = Reservation(
        conversation_id=conversation_id, booking_id=booking_id, apt_id=apt_id, n_guests=n_guests,
        arrival=arrival, departure=departure, n_children=payload.n_children,
        additional_information=payload.model_extra,
    )
    # Keep the existing deduplication format without serializing the entire
    # text and Base64 payload into another large string at once.
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=True)
    for chunk in encoder.iterencode({
        "reservation": reservation.model_dump(mode="json"),
        "messages": [
            message.model_dump(mode="json", exclude={"sent_at"} if message.sent_at is None else None)
            for message in payload.messages
        ],
    }):
        digest.update(chunk.encode())
    fingerprint = digest.hexdigest()
    queue = request.app.state.reply_jobs
    existing = queue.store.get(fingerprint=fingerprint)
    if existing:
        result = load_result(existing)
        request.state.operation_reply_id = str(result.reply_id)
        return result

    apartment = load_lodging_unit(apt_id)
    labels = request.state.reply_labels
    if name := apartment_label(apartment) or first_label(apartment, "Name", "name"):
        labels["apartment_name"] = name
    attachments = {}
    for index, message in enumerate(payload.messages):
        values = [message.photo_base64] if message.photo_base64 is not None else []
        values.extend(message.photos_base64 or [])
        if values:
            attachments[index] = values
    result = enqueue_reply_job(queue, payload, reservation, apartment, fingerprint, prepare_inline_photos(attachments),
                               {k: v for k, v in labels.items() if k != "conversation_id"})
    request.state.operation_reply_id = str(result.reply_id)
    return result


@jobs_router.get(
    "/api/v1/chatbot_GetReply/{reply_id}", operation_id="chatbot_GetReply",
    response_model=ReplyResult, response_model_exclude_none=True,
    dependencies=AUTH, openapi_extra=AUTH_HEADER, summary="Get a reply",
    description="Check the reply status and read the reply when it is ready.",
)
def read_reply(reply_id: UUID, request: Request, response: Response):
    queue = request.app.state.reply_jobs
    row = queue.store.get(job_id=str(reply_id))
    if row is None:
        raise HTTPException(404, "Reply not found or expired.")
    request.state.operation_reply_id = str(reply_id)
    response.headers["Cache-Control"] = "no-store"
    return load_result(row)
