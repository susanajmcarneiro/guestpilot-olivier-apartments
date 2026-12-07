"""HTTP interface between the PMS Inbox and the reply generator."""

from datetime import datetime
from zoneinfo import ZoneInfo
import json
import os
import re
import sqlite3
from tempfile import TemporaryDirectory
from io import BytesIO
from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Form, File, UploadFile
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, StringConstraints, ValidationError

from property_guide import official, read_offers
from equipment import collect_appliance_context
from apartment_import import find_apartment_facts
from apartment_guides import find_passages
from reply_generator import CodexUnavailable, DraftError, DraftTimeout, research_places, generate_reply_draft

app = FastAPI(title="Olivier Apartments Draft API")
DATABASE_FILE = Path(__file__).resolve().with_name("database.json")
bearer = HTTPBearer(auto_error=False)
MAX_PHOTO_BYTES = 10 * 1024**2
Id = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
MessageText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]

# Only forward facts that can be shared with guests.
RESERVATION_FIELDS = {"arrival", "departure", "n_days", "n_guests", "n_children"}
APARTMENT_FIELDS = {
    "property_guide", "parking_needs_reservation", "apt_address", "timezone", "checkin_from", "checkout_by", "luggage_storage_info",
    "parking", "airco_instructions", "pets_allowed", "breakfast_info",
    "apt_amenities", "cot_availability", "restaurant_recommendation",
}


class Message(BaseModel):
    sender: Literal["guest", "staff"]
    text: MessageText


class DraftRequest(BaseModel):
    conversation_id: Id
    reservation_id: Id
    messages: list[Message] = Field(min_length=1, max_length=30)


class DraftResponse(BaseModel):
    draft: str
    staff_note: str


def load_booking(path: Path, reservation_id: str) -> tuple[dict, dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        reservations = data["reservations"]
        apartments = data["apartments"]
        if not isinstance(reservations, dict) or not isinstance(apartments, dict):
            raise ValueError("Invalid export structure")
        reservation = reservations.get(reservation_id)
        if reservation is None:
            raise HTTPException(404, "Reservation not found.")
        if not isinstance(reservation, dict):
            raise ValueError("Invalid reservation")
        apartment = apartments.get(reservation["apt_id"])
        if not isinstance(apartment, dict):
            raise ValueError("Invalid apartment")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(503, "Booking data is unavailable.") from exc
    return reservation, apartment


def require_pms_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    token = os.getenv("APP_TOKEN")
    if not token:
        raise HTTPException(503, "Set APP_TOKEN on the draft service.")
    if credentials is None or not compare_digest(
        credentials.credentials.encode(), token.encode()
    ):
        raise HTTPException(
            401, "Invalid or missing service credential.",
            headers={"WWW-Authenticate": "Bearer"},
        )


@app.post(
    "/api/v1/draft-replies",
    response_model=DraftResponse,
    dependencies=[Depends(require_pms_token)],
)
def draft_reply(request: DraftRequest) -> DraftResponse:
    return build_draft(request)


def build_draft(
    request: DraftRequest,
    photo: Path | tuple[Path, ...] | None = None,
    *,
    booking: tuple[dict, dict] | None = None,
    photos_by_message: dict[int, Path] | None = None,
) -> DraftResponse:
    if request.messages[-1].sender != "guest":
        raise HTTPException(422, "The last message must be from a guest.")

    if booking is None:
        data_file = os.getenv("PMS_DATA_FILE")
        path = Path(data_file) if data_file else DATABASE_FILE
        booking = load_booking(path, request.reservation_id)
    reservation, apartment = booking
    notes = []
    context = {
        "messages": [{"sender": msg.sender, "body": msg.text} for msg in request.messages],
        "reservation": {key: value for key, value in reservation.items() if key in RESERVATION_FIELDS},
        "apartment": {key: value for key, value in apartment.items() if key in APARTMENT_FIELDS},
        "local_time": datetime.now(ZoneInfo("Europe/Lisbon")).isoformat(timespec="minutes"),
    }
    if photos_by_message:
        photo = tuple(photos_by_message.values())
        for number, message_index in enumerate(photos_by_message, start=1):
            context["messages"][message_index]["photo_number"] = number
    try:
        equipment = collect_appliance_context(reservation["apt_id"], context["messages"], notes)
        if equipment:
            context["equipment"] = equipment
        workbook_facts = find_apartment_facts(reservation["apt_id"], request.messages[-1].text,
                                include_passages=not equipment)
        if workbook_facts:
            context["workbook_facts"] = workbook_facts
        guides = [] if equipment else find_passages(reservation["apt_id"], request.messages[-1].text)
    except DraftTimeout as exc:
        raise HTTPException(504, "Appliance lookup timed out.") from exc
    except DraftError as exc:
        raise HTTPException(503, str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(503, "Apartment guides are unavailable.") from exc
    if guides:
        context["guide_passages"] = guides
        notes.append("Guia do apartamento: " + ", ".join(dict.fromkeys(g["guide"] for g in guides)))

    try:
        guide_url = context["apartment"].pop("property_guide", "")
        context["offers_lookup_available"] = True
        draft = generate_reply_draft(context, photo=photo)
        del context["offers_lookup_available"]
        if draft.strip() == "LOOKUP_PROPERTY_GUIDE":
            offers = ""
            if isinstance(guide_url, str) and guide_url and official(guide_url):
                offers = read_offers(guide_url)
            context["property_offers"] = {"text": offers[:60000], "url": guide_url} if offers else {}
            notes.append("Consultado o guia de ofertas do alojamento." if offers else
                         "Guia de ofertas indisponível.")
            draft = generate_reply_draft(context, photo=photo)
            if draft.strip().startswith("SEARCH_PLACES"):
                query = draft.strip()[len("SEARCH_PLACES"):].strip(" :\n")
                # The export combines the public street address, private flat and postcode.
                address = str(apartment.get("apt_address") or "")
                if not address:
                    address = next((fact["value"] for fact in find_apartment_facts(reservation["apt_id"], "Morada",
                                   include_passages=False) if fact["field"].split()[0] == "Morada"), "")
                # Search from the public street and postcode. Drop the private unit.
                street = address.split(",")[0].splitlines()[0].strip() if address.strip() else ""
                postcode = re.search(r"\b\d{4}-\d{3}\b[^,\n]*", address)
                origin = ", ".join(dict.fromkeys(part for part in
                                   (street, postcode.group() if postcode else "") if part))
                local_time = datetime.now(ZoneInfo("Europe/Lisbon")).isoformat(timespec="minutes")
                places = []
                search_note = "Sem pedido de pesquisa."
                if not query:
                    raise DraftError("Missing public search brief.")
                if query:
                    for broaden in (False, True):
                        try:
                            places = research_places(query, origin, local_time, broaden=broaden)
                            search_note = "Foram consultados resultados públicos, mas não foi possível validar uma opção." if broaden else "Sem resultado validado pelo Codex."
                        except DraftError as exc:
                            detail = str(exc)
                            if isinstance(exc, CodexUnavailable):
                                raise
                            search_note = (detail if detail.startswith(("O motor", "Pesquisa pública", "A pesquisa"))
                                           else "O Codex não concluiu a análise dos resultados.")
                        if places:
                            break
                context["local_places"] = places
                sources = [p["name"] + " — " + ", ".join(dict.fromkeys(f["url"] for f in p["facts"])) for p in places]
                if sources:
                    notes.append("Fontes: " + "; ".join(sources))
                else:
                    notes.append(search_note)
                # End the lookup phase before requesting the final guest-facing text.
                del context["property_offers"]
                draft = generate_reply_draft(context, photo=photo)
    except CodexUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except DraftTimeout as exc:
        raise HTTPException(504, "Codex took too long to draft a reply.") from exc
    except DraftError as exc:
        raise HTTPException(502, "Codex could not draft a reply. Please try again.") from exc
    if not equipment and workbook_facts:
        notes.append("Foram consultados dados da folha de cálculo do apartamento.")
    if photo:
        notes = [line.removesuffix(" A equipa deve confirmar os comandos no manual ou no aparelho.") for line in notes]
        notes.append("A fotografia enviada pelo hóspede foi incluída na preparação da resposta.")
    if not notes:
        notes.append(f"Foram consultados os dados da reserva e do apartamento {reservation['apt_id']}.")
    return DraftResponse(draft=draft, staff_note="\n".join(notes))


PHOTO_EXAMPLE = json.dumps({
    "conversation_id": "CHAT-01", "reservation_id": "RES-01",
    "messages": [
        {"sender": "guest", "text": "How do I heat food for 30 seconds?"},
        {"sender": "guest", "text": "I’ve attached a photo of the controls."},
    ],
})


@app.post("/api/v1/draft-replies/photo", response_model=DraftResponse,
          dependencies=[Depends(require_pms_token)])
def draft_with_photo(
    photo: Annotated[UploadFile, File(description="Guest photo (JPEG, PNG or WebP, up to 10 MiB)")],
    request_json: Annotated[str, Form(description="Booking IDs and conversation, including the original question")] = PHOTO_EXAMPLE,
) -> DraftResponse:
    try:
        request = DraftRequest.model_validate_json(request_json)
    except ValidationError as exc:
        raise HTTPException(422, "Check the IDs and messages in request_json.") from exc
    with TemporaryDirectory(prefix="guest-photo-") as folder:
        path = Path(folder, "controls.jpg").resolve()
        prepare_photo(photo.file, path)
        return build_draft(request, path)


def prepare_photo(file, path: Path) -> None:
    from PIL import Image, ImageOps

    data = file.read(MAX_PHOTO_BYTES + 1)
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(413, "Choose a photo smaller than 10 MiB.")
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as original:
            if original.width * original.height > 32000000:
                raise HTTPException(413, "Choose a photo under 32 megapixels.")
            original.thumbnail((2400, 2400))
            image = ImageOps.exif_transpose(original).convert("RGB")
            image.info.clear()
            image.save(path, quality=90)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "Choose a readable JPEG, PNG or WebP photo.") from exc
