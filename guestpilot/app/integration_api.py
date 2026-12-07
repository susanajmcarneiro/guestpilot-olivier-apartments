"""API for receiving apartment, reservation and conversation data, storing relevant information in a local database, and returning AI-generated draft replies."""
import json
import os
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from app.create_draft import APARTMENT_FIELDS, Id
from app.draft_requests import AUTH, callback_settings, jobs_router
from app.pms_inbox import database
from online_apartments import lifespan as drive_lifespan


@asynccontextmanager
async def lifespan(application):
    application.state.pms_callback = callback_settings()
    async with drive_lifespan(application):
        yield


app = FastAPI(title="GuestPilot", version="1.0.3", lifespan=lifespan,
              redoc_url=None, swagger_ui_oauth2_redirect_url=None)


@app.get("/health")
def health():
    return {"status": "ok"}


app.state.enable_drive_sync = os.getenv("PMS_SYNC_GOOGLE_SHEET") == "1"
app.include_router(jobs_router)


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise HTTPException(422, f"Chave JSON repetida: {key}")
        result[key] = value
    return result


def reject_json_constant(_value):
    raise HTTPException(422, "Os dados contêm um valor JSON inválido.")


class ExportRequest(Request):
    async def json(self):
        raw = await self.body()
        try:
            return json.loads(raw, object_pairs_hook=unique_json_object, parse_constant=reject_json_constant)
        except UnicodeDecodeError:
            try:
                decoded = raw.decode("cp1252")
            except UnicodeDecodeError as exc:
                raise HTTPException(422, "Codificação JSON inválida.") from exc
            return json.loads(decoded, object_pairs_hook=unique_json_object, parse_constant=reject_json_constant)


class ExportRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def read_export(request):
            return await handler(ExportRequest(request.scope, request.receive))

        return read_export


router = APIRouter(prefix="/api/v1", dependencies=AUTH, route_class=ExportRoute)
RecordId = Id | StrictInt


class Apartment(BaseModel):
    model_config = ConfigDict(extra="allow")
    apt_id: Id = Field(validation_alias=AliasChoices("PropertyCode", "apt_id"))


class ApartmentExport(BaseModel):
    apartments: dict[Id, dict]

    @field_validator("apartments", mode="before")
    @classmethod
    def check_distinct_ids(cls, value):
        if isinstance(value, dict) and len({key.strip() if isinstance(key, str) else key
                                           for key in value}) != len(value):
            raise ValueError("Identificador de unidade repetido no lote.")
        return value


class Guest(BaseModel):
    name: str | None = None
    birth_date: str | None = None


class Reservation(BaseModel):
    booking_id: RecordId
    apt_id: Id
    arrival: date
    departure: date
    guests: list[Guest]

    @model_validator(mode="after")
    def check_dates(self):
        if self.departure <= self.arrival:
            raise ValueError("A saída deve ser posterior à chegada.")
        return self


def replace_records(table, records):
    snapshot = {}
    for key, facts in records:
        if key in snapshot:
            raise HTTPException(422, f"Identificador repetido no lote: {key}")
        try:
            snapshot[key] = json.dumps(facts, ensure_ascii=False, allow_nan=False)
        except ValueError as exc:
            raise HTTPException(422, "Os dados contêm um valor JSON inválido.") from exc

    with database() as db:
        db.execute(f"DELETE FROM {table}")
        db.executemany(f"INSERT INTO {table}(id,facts) VALUES (?,?)", snapshot.items())
    return {"processed": len(snapshot)}


@router.post("/SetLodgingUnit", description="Replace the entire PMS lodging-unit dataset. An empty snapshot clears it.")
def save_lodging_units(payload: ApartmentExport | list[Apartment]):
    rows = (payload.apartments.items() if isinstance(payload, ApartmentExport)
            else ((unit.apt_id, unit.model_extra) for unit in payload))
    def normalize(fields):
        facts = {k: v for k, v in fields.items() if k in APARTMENT_FIELDS}
        for source, target in [("CheckInHour", "checkin_from"), ("CheckOutHour", "checkout_by"),
                               ("PropertyGuide", "property_guide"),
                               ("Parking_NeedsReservation", "parking_needs_reservation")]:
            if source in fields:
                facts[target] = fields[source]
        if fields.get("Address"):
            facts["apt_address"] = ", ".join(str(fields[k]) for k in ("Address", "AddressApt", "PostCode")
                                             if fields.get(k))
        return facts
    return replace_records("units", ((key, normalize(fields)) for key, fields in rows))


@router.post("/SetBookings", description="Replace the entire PMS booking dataset. An empty list clears it.")
def save_bookings(payload: list[Reservation]):
    def facts(row):
        return {"apt_id": row.apt_id, "arrival": row.arrival.isoformat(),
                "departure": row.departure.isoformat(), "n_days": (row.departure - row.arrival).days,
                "n_guests": len(row.guests)}
    return replace_records("bookings", ((str(row.booking_id), facts(row)) for row in payload))


app.include_router(router)


if __name__ == "__main__":
    import argparse
    from pydantic import TypeAdapter

    parser = argparse.ArgumentParser(description="Load the units and bookings from the export folder.")
    parser.add_argument("folder", type=Path)
    folder = parser.parse_args().folder
    for name, schema, save in [
        ("OlivierAptsLodingUnits.json", list[Apartment], save_lodging_units),
        ("OlivierAptsBookings.json", list[Reservation], save_bookings),
    ]:
        raw = (folder / name).read_bytes()
        try:
            data = json.loads(raw, object_pairs_hook=unique_json_object)
        except UnicodeDecodeError:
            data = json.loads(raw.decode("cp1252"), object_pairs_hook=unique_json_object)
        print(name, save(TypeAdapter(schema).validate_python(data)))
