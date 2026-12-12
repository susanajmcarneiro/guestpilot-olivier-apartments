"""Decode PMS JSON without silently accepting duplicate keys or non-JSON numbers."""

import json
import re
from math import isfinite

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute


UTC_TIMESTAMP_SCHEMA = {
    "type": "string",
    "format": "date-time",
    "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?Z$",
    "example": "2014-01-01T00:00:00Z",
}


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
    async def json(self):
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
            return await handler(ExportRequest(request.scope, request.receive))

        return read_export


