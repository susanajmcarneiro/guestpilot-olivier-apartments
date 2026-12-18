"""Decode PMS JSON without silently accepting duplicate keys or non-JSON numbers."""

import json
import os
import re
from math import isfinite

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute

from app.operations import clean_label, request_labels
from app.rejection_context import RequestCapture, project
from app.reply_context import bearer, require_pms_token


# Allow room for 20 MiB of decoded photos, Base64 overhead, and conversation text.
BODY_LIMITS = {"Chatbot_CreateReply": 32 * 1024**2, "SetLodgingUnits": 8 * 1024**2}
BODY_TOO_LARGE = "Request body exceeds the allowed size."


UTC_TIMESTAMP_SCHEMA = {
    "type": "string",
    "format": "date-time",
    "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?Z$",
    "example": "2014-01-01T00:00:00Z",
}


FIELD_ERRORS = {
    ("apt_id", "string_too_short"): "apt_id must be 1–200 characters after trimming.",
    ("n_guests", "greater_than_equal"): "n_guests must be an integer >= 1.",
    ("Messages", "too_short"): "Messages must contain at least 1 item.",
    ("sender", "literal_error"): "sender must be G (guest) or H (host).",
    ("n_children", "greater_than_equal"): "n_children must be an integer >= 0.",
    ("photos_base64", "too_long"): "Maximum 30 photos per request.",
}


def api_validation_message(error):
    field = error["loc"][-1] if error["loc"] else None
    kind = error["type"]
    cause = error.get("ctx", {}).get("error")
    if hasattr(cause, "submitted_index"):
        return (f"Messages[{cause.submitted_index}] is latest after sent_at ordering. "
                "Expected sender G (guest), got H (host).")
    if field == "n_guests" and kind == "value_error":
        return FIELD_ERRORS["n_guests", "greater_than_equal"]
    if field in ("conversation_id", "booking_id", "apt_id", "message_id") and kind in (
        "string_too_short", "string_too_long"
    ):
        return f"{field} must be 1–200 characters after trimming."
    return FIELD_ERRORS.get((field, kind), error["msg"].removeprefix("Value error, "))


def configured_reply_body_limit():
    setting = os.getenv("GUESTPILOT_REPLY_BODY_MIB")
    if setting is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]*", setting):
        raise ValueError("GUESTPILOT_REPLY_BODY_MIB must be a positive integer in MiB.")
    return int(setting) * 1024**2


def require_utc_timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(UTC_TIMESTAMP_SCHEMA["pattern"], value):
        raise ValueError("Use a UTC timestamp such as 2014-01-01T00:00:00Z.")
    return value


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise HTTPException(422, "Os dados contêm uma chave JSON repetida.")
        result[key] = value
    return result


def reject_json_constant(_value):
    raise HTTPException(422, "Os dados contêm um valor JSON inválido.")


def finite_json_number(value):
    number = float(value)
    if not isfinite(number):
        reject_json_constant(value)
    return number


class ExportRequest(Request):
    async def body(self):
        raw = await super().body()
        if hasattr(self.state, "capture"):
            self.state.capture.raw = raw
        return raw

    async def json(self):
        value = await self.decode_body()
        if hasattr(self.state, "reply_labels"):
            self.state.capture.body = value
            self.state.reply_labels.update(request_labels(value))
            if isinstance(value, dict):
                self.state.submitted_messages = project(value.get("Messages"))
        return value

    async def decode_body(self):
        raw = await self.body()
        try:
            return json.loads(raw, object_pairs_hook=unique_json_object, parse_constant=reject_json_constant,
                              parse_float=finite_json_number)
        except UnicodeDecodeError:
            try:
                decoded = raw.decode("cp1252")
            except UnicodeDecodeError as exc:
                raise HTTPException(422, "Codificação JSON inválida.") from exc
            return json.loads(decoded, object_pairs_hook=unique_json_object, parse_constant=reject_json_constant,
                              parse_float=finite_json_number)


class ExportRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def read_export(request):
            limit = BODY_LIMITS.get(self.operation_id)
            if self.operation_id == "Chatbot_CreateReply":
                override = getattr(request.app.state, "reply_body_limit", None)
                if override is not None:
                    limit = override
            if limit is None:
                return await handler(ExportRequest(request.scope, request.receive))

            # FastAPI reads the body before resolving route dependencies.
            require_pms_token(await bearer(request))
            if self.operation_id == "Chatbot_CreateReply":
                request.state.capture = RequestCapture(request.query_params)
                request.state.reply_labels = {
                    key: value for key in ("apt_id", "conversation_id")
                    if len(request.query_params.getlist(key)) == 1
                    and (value := clean_label(request.query_params.get(key)))
                }
            declared_size = request.headers.get("content-length")
            if declared_size is not None:
                try:
                    declared_size = int(declared_size)
                except ValueError as exc:
                    raise HTTPException(400, "Invalid Content-Length.") from exc
                if declared_size < 0:
                    raise HTTPException(400, "Invalid Content-Length.")
                if declared_size > limit:
                    raise HTTPException(413, BODY_TOO_LARGE)

            received = 0

            async def receive_with_limit():
                nonlocal received
                message = await request.receive()
                if message["type"] == "http.request":
                    received += len(message.get("body", b""))
                    if received > limit:
                        raise HTTPException(413, BODY_TOO_LARGE)
                return message

            return await handler(ExportRequest(request.scope, receive_with_limit))

        return read_export


