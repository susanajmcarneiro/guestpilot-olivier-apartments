"""API for receiving apartment, reservation and conversation data, storing relevant information in a local database, and returning AI-generated draft replies."""
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.routing import APIRoute
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictInt, model_validator

from app.create_draft import APARTMENT_FIELDS, DraftRequest, Id, Message, build_draft
from app.draft_requests import AUTH, SuggestedMessage, jobs_router
from online_apartments import lifespan

app = FastAPI(title="Olivier Apartments", lifespan=lifespan)
app.state.enable_drive_sync = os.getenv("PMS_SYNC_GOOGLE_SHEET") == "1"
app.include_router(jobs_router)


class ExportRequest(Request):
    async def json(self):
        raw = await self.body()
        try:
            return json.loads(raw)
        except UnicodeDecodeError:
            try:
                return json.loads(raw.decode("cp1252"))
            except UnicodeDecodeError as exc:
                raise HTTPException(422, "Codificação JSON inválida.") from exc


class ExportRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def read_export(request):
            return await handler(ExportRequest(request.scope, request.receive))

        return read_export


router = APIRouter(prefix="/api/v1/pms", dependencies=AUTH, route_class=ExportRoute)
RecordId = Id | StrictInt


class Apartment(BaseModel):
    model_config = ConfigDict(extra="allow")
    apt_id: Id = Field(validation_alias=AliasChoices("PropertyCode", "apt_id"))


class ApartmentExport(BaseModel):
    apartments: dict[Id, dict]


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


class ExportMessage(BaseModel):
    message_id: RecordId
    sender: Literal["G", "H"]
    text: str | None = None


class Conversation(BaseModel):
    conversation_id: RecordId
    booking_id: RecordId
    Messages: list[ExportMessage] = Field(min_length=1)


class Proposal(BaseModel):
    conversation_id: RecordId
    booking_id: RecordId
    reply_to_message_id: RecordId
    draft: SuggestedMessage
    staff_note: str


class FullMessage(Message):
    text: str = Field(min_length=1)


class ExportDraft(DraftRequest):
    messages: list[FullMessage] = Field(min_length=1, max_length=30)


@contextmanager
def database():
    path = os.getenv("PMS_INBOX_DB") or Path(__file__).with_name("pms_inbox.sqlite3")
    try:
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS units(id TEXT PRIMARY KEY, facts TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS bookings(id TEXT PRIMARY KEY, facts TEXT NOT NULL)")
            yield db
    except sqlite3.Error as exc:
        raise HTTPException(503, "Base de dados indisponível.") from exc


def save_records(table, records):
    with database() as db:
        seen = set()
        for key, facts in records:
            if key in seen:
                raise HTTPException(422, f"Identificador repetido no lote: {key}")
            seen.add(key)
            db.execute(f"INSERT INTO {table}(id,facts) VALUES (?,?) "
                       "ON CONFLICT(id) DO UPDATE SET facts=excluded.facts",
                       (key, json.dumps(facts, ensure_ascii=False)))
    return {"processed": len(seen)}


@router.post("/units")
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
    return save_records("units", ((key, normalize(fields)) for key, fields in rows))


@router.post("/bookings")
def save_bookings(payload: list[Reservation]):
    def facts(row):
        return {"apt_id": row.apt_id, "arrival": row.arrival.isoformat(),
                "departure": row.departure.isoformat(), "n_days": (row.departure - row.arrival).days,
                "n_guests": len(row.guests)}
    return save_records("bookings", ((str(row.booking_id), facts(row)) for row in payload))


@router.post("/conversations/draft", response_model=Proposal)
def draft_conversation_reply(payload: Conversation | Annotated[list[Conversation], Field(min_length=1, max_length=1)],
            response: Response):
    conversation = payload[0] if isinstance(payload, list) else payload
    latest = conversation.Messages[-1]
    if latest.sender != "G" or not (latest.text or "").strip():
        raise HTTPException(422, "A última mensagem deve conter texto do hóspede (G).")
    with database() as db:
        row = db.execute("SELECT facts FROM bookings WHERE id=?", (str(conversation.booking_id),)).fetchone()
        if row is None:
            raise HTTPException(404, "Reserva por carregar.")
        booking = json.loads(row[0])
        row = db.execute("SELECT facts FROM units WHERE id=?", (booking["apt_id"],)).fetchone()
        if row is None:
            raise HTTPException(404, f"Unidade por carregar: {booking['apt_id']}")
        unit = {"timezone": "Europe/Lisbon", **json.loads(row[0])}
    messages = [FullMessage(sender="guest" if m.sender == "G" else "staff", text=m.text.strip())
                for m in conversation.Messages if m.text and m.text.strip()]
    request = ExportDraft(conversation_id=str(conversation.conversation_id),
                          reservation_id=str(conversation.booking_id), messages=messages[-30:])
    result = build_draft(request, booking=(booking, unit))
    response.headers["Cache-Control"] = "no-store"
    return Proposal(conversation_id=conversation.conversation_id, booking_id=conversation.booking_id,
                    reply_to_message_id=latest.message_id, draft=SuggestedMessage(text=result.draft),
                    staff_note=result.staff_note)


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
            data = json.loads(raw)
        except UnicodeDecodeError:
            data = json.loads(raw.decode("cp1252"))
        print(name, save(TypeAdapter(schema).validate_python(data)))
