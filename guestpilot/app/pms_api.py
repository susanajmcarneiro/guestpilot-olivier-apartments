"""API for receiving apartment, reservation and conversation data, storing relevant information in a local database, and returning AI-generated replies."""
import json
import os
from contextlib import asynccontextmanager
from datetime import date, datetime, time
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, FiniteFloat, WithJsonSchema, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from apartment_sync import lifespan as drive_lifespan
from app import operations
from app.pms_database import database
from app.pms_openapi import convert_openapi
from app.pms_validation import (
    ExportRoute, UTC_TIMESTAMP_SCHEMA, api_validation_message, configured_reply_body_limit, finite_json_number, reject_json_constant,
    require_utc_timestamp, unique_json_object,
)
from app.reply_context import Id
from app.reply_manager import AUTH, AUTH_HEADER, jobs_router, reply_jobs_lifespan

PUBLIC_URL = "https://olivierapts.tail217ce1.ts.net"


def addon_version():
    config = Path(__file__).resolve().parents[1] / "config.yaml"
    for line in config.read_text(encoding="utf-8").splitlines():
        if line.startswith("version:"):
            version = line.removeprefix("version:").strip().strip('"\'')
            if version:
                return version
    raise RuntimeError(f"Missing add-on version in {config}")


@asynccontextmanager
async def lifespan(application):
    application.state.reply_body_limit = configured_reply_body_limit()
    async with drive_lifespan(application), reply_jobs_lifespan(application):
        yield


app = FastAPI(title="GuestPilot", version=addon_version(), lifespan=lifespan,
              docs_url=None, redoc_url=None, swagger_ui_oauth2_redirect_url=None,
              servers=[{"url": PUBLIC_URL}])


app.middleware("http")(operations.record_api)
app.include_router(operations.router)


@app.exception_handler(StarletteHTTPException)
async def http_error(request, exc):
    if isinstance(exc.detail, str):
        request.state.operation_detail = operations.ERROR_DETAILS.get(exc.detail, "")
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    errors = exc.errors()
    request.state.operation_detail = operations.validation_detail(errors)
    if hasattr(request.state, "reply_labels"):
        request.state.capture.issues = [
            {"loc": [part if isinstance(part, int) or part in operations.KNOWN_FIELDS else "?"
                     for part in error["loc"][:8]], "type": error["type"],
             "msg": operations.rejection_context.redact(api_validation_message(error)[:300], contact=True)}
            for error in errors[:8]
        ]
        for error in errors:
            cause = error.get("ctx", {}).get("error")
            if hasattr(cause, "submitted_index"):
                request.state.reply_labels["latest_host_index"] = cause.submitted_index
                break
    return JSONResponse(status_code=422, content={"detail": [
        {"loc": error["loc"], "msg": api_validation_message(error), "type": error["type"]}
        for error in errors
    ]})


@app.get("/docs", include_in_schema=False)
def swagger(request: Request):
    root_path = request.scope.get("root_path", "").rstrip("/")
    page = get_swagger_ui_html(openapi_url=f"{root_path}/openapi-3.0.json", title="GuestPilot API")
    style = "<style>.swagger-ui .renderedMarkdown :not(pre) > code, .swagger-ui .markdown :not(pre) > code { color: #000; }</style>"
    return HTMLResponse(page.body.decode().replace("</head>", style + "</head>", 1))


@app.get("/openapi-3.0.json", include_in_schema=False)
def openapi_30():
    return convert_openapi(app.openapi(), PUBLIC_URL)


class HealthResponse(BaseModel):
    status: Literal["ok"]


@app.get("/watchdog", include_in_schema=False)
@app.get("/health", operation_id="Health", summary="Check service health",
         dependencies=AUTH, openapi_extra=AUTH_HEADER)
def health() -> HealthResponse:
    return HealthResponse(status="ok")


app.state.enable_drive_sync = os.getenv("PMS_SYNC_GOOGLE_SHEET") == "1"
app.include_router(jobs_router)


router = APIRouter(prefix="/api/v1", dependencies=AUTH, route_class=ExportRoute)


ParkingDate = Annotated[datetime | date, WithJsonSchema(UTC_TIMESTAMP_SCHEMA)]


class LodgingUnit(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    PropertyCode: Id
    CheckInHour: time
    CheckOutHour: time
    Parking_IsAvailableFrom: ParkingDate | None
    Parking_IsAvailableTo: ParkingDate | None
    Address: str
    AddressApt: str
    PostCode: str
    BedroomsNr: str | None = None
    LicenseNr: str | None = None
    MinCheckOutHour: time | None = None
    MaxCheckInHour: time | None = None
    Parking_NeedsReservation: bool | None = None
    Parking_DailyCost: FiniteFloat | None = None
    MapLink: str | None = None
    PropertyGuide: str | None = None

    @field_validator("Parking_IsAvailableFrom", "Parking_IsAvailableTo", mode="before")
    @classmethod
    def validate_parking_date(cls, value):
        if value is None:
            return None
        if isinstance(value, str) and len(value) == 10:
            # Preserve the date-only values in existing lodging-unit exports.
            return date.fromisoformat(value)
        return datetime.fromisoformat(require_utc_timestamp(value))

    @field_validator("CheckInHour", "CheckOutHour", "MinCheckOutHour", "MaxCheckInHour", mode="before")
    @classmethod
    def validate_hour(cls, value):
        if value is not None and not isinstance(value, str):
            raise ValueError("Use a time string.")
        return value


class ImportResponse(BaseModel):
    processed: int


@router.post(
    "/SetLodgingUnits", operation_id="SetLodgingUnits",
    summary="Replace lodging units", openapi_extra=AUTH_HEADER,
    description="Send the full list of lodging units. Units left out are removed. Maximum JSON body size: 8 MiB (HTTP 413 if exceeded).",
)
def save_lodging_units(payload: list[LodgingUnit]) -> ImportResponse:
    snapshot = {}
    for unit in payload:
        if unit.PropertyCode in snapshot:
            raise HTTPException(422, "Identificador repetido no lote.")
        try:
            snapshot[unit.PropertyCode] = json.dumps(
                unit.model_dump(mode="json", exclude_unset=True), allow_nan=False,
            )
        except ValueError as exc:
            raise HTTPException(422, "Os dados contêm um valor JSON inválido.") from exc

    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        obsolete = {key for key, in db.execute("SELECT id FROM units")} - snapshot.keys()
        db.executemany(
            """INSERT INTO units(id, facts) VALUES (?, ?)
               ON CONFLICT(id) DO UPDATE SET facts = excluded.facts""",
            snapshot.items(),
        )
        db.executemany("DELETE FROM units WHERE id = ?", ((key,) for key in obsolete))
    return ImportResponse(processed=len(snapshot))


app.include_router(router)


if __name__ == "__main__":
    import argparse
    from pydantic import TypeAdapter

    parser = argparse.ArgumentParser(description="Load the units from the export folder.")
    parser.add_argument("folder", type=Path)
    path = parser.parse_args().folder / "OlivierAptsLodingUnits.json"
    raw = path.read_bytes()
    try:
        data = json.loads(raw, object_pairs_hook=unique_json_object, parse_constant=reject_json_constant,
                          parse_float=finite_json_number)
    except UnicodeDecodeError:
        data = json.loads(raw.decode("cp1252"), object_pairs_hook=unique_json_object,
                          parse_constant=reject_json_constant,
                          parse_float=finite_json_number)
    print(path.name, save_lodging_units(TypeAdapter(list[LodgingUnit]).validate_python(data)).model_dump())
