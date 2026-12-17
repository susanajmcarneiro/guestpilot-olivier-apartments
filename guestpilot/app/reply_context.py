"""Shared authentication, photo preparation and reply generation for the PMS API."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo
import os
import re
import sqlite3
from io import BytesIO
from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Literal

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints

from recommendation_offers import official, read_offers, read_stay_section
from apartment_equipment import collect_appliance_context
from apartment_spreadsheet import find_apartment_facts
from apartment_guides import find_passages
from reply_generator import (
    CodexUnavailable, ReplyError, ReplyTimeout, generate_reply, research_places,
    verify_reply_language,
)

bearer = HTTPBearer(auto_error=False)
MAX_PHOTO_BYTES = 10 * 1024**2
PHOTO_PLACEHOLDER = "[Image attached]"
Id = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
MessageText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

# Only forward facts that can be shared with guests.
RESERVATION_FIELDS = {"arrival", "departure", "n_days", "n_guests", "n_children"}
APARTMENT_FIELDS = {
    "property_guide", "parking_needs_reservation", "apt_address", "timezone", "checkin_from", "checkout_by", "luggage_storage_info",
    "parking", "airco_instructions", "pets_allowed", "breakfast_info",
    "apt_amenities", "cot_availability", "restaurant_recommendation",
}


def reservation_reply_facts(reservation):
    facts = {key: reservation[key] for key in RESERVATION_FIELDS if key in reservation}
    extra = reservation.get("additional_information", {})
    # Extensible storage does not grant permission to disclose arbitrary values.
    for key in ("cot_requested", "parking_requested"):
        if type(extra.get(key)) is bool:
            facts[key] = extra[key]
    return facts


def apartment_reply_facts(apartment):
    facts = {"timezone": "Europe/Lisbon"}
    if "PropertyCode" not in apartment:
        # Legacy snapshots already used the guest-facing field names.
        facts.update({key: apartment[key] for key in APARTMENT_FIELDS
                      if key != "timezone" and apartment.get(key) is not None})
    else:
        for source, target in (
            ("CheckInHour", "checkin_from"), ("CheckOutHour", "checkout_by"),
            ("PropertyGuide", "property_guide"), ("Parking_NeedsReservation", "parking_needs_reservation"),
        ):
            if apartment.get(source) is not None:
                facts[target] = apartment[source]
        address = ", ".join(apartment[key] for key in ("Address", "AddressApt", "PostCode") if apartment[key])
        if address:
            facts["apt_address"] = address
    for key in ("has_elevator", "has_washing_machine", "pets_allowed", "cot_availability"):
        if type(apartment.get(key)) is bool:
            facts[key] = apartment[key]
    return facts


class Message(BaseModel):
    sender: Literal["guest", "staff"]
    text: MessageText
    sent_at: AwareDatetime | None = None


class ReplyRequest(BaseModel):
    conversation_id: Id
    reservation_id: Id
    messages: list[Message] = Field(min_length=1)


class ReplyResponse(BaseModel):
    reply: str
    staff_note: str


def require_pms_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    token = os.getenv("APP_TOKEN")
    if not token:
        raise HTTPException(503, "Set APP_TOKEN on the reply service.")
    if credentials is None or not compare_digest(
        credentials.credentials.encode(), token.encode()
    ):
        raise HTTPException(
            401, "Invalid or missing service credential.",
            headers={"WWW-Authenticate": "Bearer"},
        )


STAY_LOOKUPS = {
    "LOOKUP_ARRIVAL": ("arrival",),
    "LOOKUP_DEPARTURE": ("departure",),
    "LOOKUP_BOTH": ("arrival", "departure"),
}


def add_stay_guide(context, guide_url, sections, notes):
    context["stay_guide"] = {}
    for section in sections:
        page = read_stay_section(guide_url, section)
        context["stay_guide"][section] = page
        label = "chegada" if section == "arrival" else "saída"
        notes.append(f"Guia de {label} consultado." if page else f"Guia de {label} indisponível.")


def build_reply(
    request: ReplyRequest,
    *,
    booking: tuple[dict, dict],
    photos_by_message: dict[int, list[Path]] | None = None,
) -> ReplyResponse:
    if request.messages[-1].sender != "guest":
        raise HTTPException(422, "The last message must be from a guest.")

    reservation, apartment = booking
    notes = []
    now = datetime.now(UTC)
    lisbon = ZoneInfo("Europe/Lisbon")
    messages = []
    for msg in request.messages:
        message = {"sender": msg.sender, "body": msg.text}
        if msg.sent_at is not None:
            message["sent_at"] = msg.sent_at.astimezone(lisbon).isoformat()
            message["age_seconds"] = int((now - msg.sent_at).total_seconds())
        messages.append(message)
    context = {
        "messages": messages,
        "reservation": reservation_reply_facts(reservation),
        "apartment": apartment_reply_facts(apartment),
        "local_time": now.astimezone(lisbon).isoformat(timespec="seconds"),
    }
    photo = None
    if photos_by_message:
        ordered_photos = []
        for message_index, paths in photos_by_message.items():
            message = context["messages"][message_index]
            first = len(ordered_photos) + 1
            ordered_photos.extend(paths)
            message["photo_numbers"] = list(range(first, len(ordered_photos) + 1))
            if message["body"] == PHOTO_PLACEHOLDER:
                message["photo_only"] = True
        photo = tuple(ordered_photos)
    try:
        equipment = collect_appliance_context(reservation["apt_id"], context["messages"], notes)
        if equipment:
            context["equipment"] = equipment
        workbook_facts = find_apartment_facts(reservation["apt_id"], request.messages[-1].text,
                                include_passages=not equipment)
        if workbook_facts:
            context["workbook_facts"] = workbook_facts
        guides = [] if equipment else find_passages(reservation["apt_id"], request.messages[-1].text)
    except ReplyTimeout as exc:
        raise HTTPException(504, "Appliance lookup timed out.") from exc
    except ReplyError as exc:
        raise HTTPException(503, str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(503, "Apartment guides are unavailable.") from exc
    if guides:
        context["guide_passages"] = guides
        notes.append("Guia do apartamento: " + ", ".join(dict.fromkeys(g["guide"] for g in guides)))

    try:
        guide_url = context["apartment"].pop("property_guide", "")
        context["offers_lookup_available"] = True
        # Explicit requests can use the guide on the first pass. The existing
        # model routing pass handles other languages and context-only follow-ups.
        latest = request.messages[-1].text
        sections = [key for key, pattern in (("arrival", r"\bcheck[\s‑–-]*in\b"),
                                             ("departure", r"\bcheck[\s‑–-]*out\b"))
                    if re.search(pattern, latest, re.I)]
        if sections:
            add_stay_guide(context, guide_url, sections, notes)
        reply = generate_reply(context, photo=photo)
        if not sections and reply.strip() in STAY_LOOKUPS:
            add_stay_guide(context, guide_url, STAY_LOOKUPS[reply.strip()], notes)
            reply = generate_reply(context, photo=photo)
        if reply.strip() in STAY_LOOKUPS:
            raise ReplyError("Unresolved property guide lookup.")
        del context["offers_lookup_available"]
        if reply.strip() == "LOOKUP_PROPERTY_GUIDE":
            offers = ""
            if isinstance(guide_url, str) and guide_url and official(guide_url):
                offers = read_offers(guide_url)
            context["property_offers"] = {"text": offers[:60000], "url": guide_url} if offers else {}
            notes.append("Consultado o guia de ofertas do alojamento." if offers else
                         "Guia de ofertas indisponível.")
            reply = generate_reply(context, photo=photo)
            if reply.strip().startswith("SEARCH_PLACES"):
                query = reply.strip()[len("SEARCH_PLACES"):].strip(" :\n")
                # The export combines the public street address, private flat and postcode.
                address = context["apartment"].get("apt_address", "")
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
                    raise ReplyError("Missing public search brief.")
                if query:
                    for broaden in (False, True):
                        try:
                            places = research_places(query, origin, local_time, broaden=broaden)
                            search_note = "Foram consultados resultados públicos, mas não foi possível validar uma opção." if broaden else "Sem resultado validado pelo Codex."
                        except ReplyError as exc:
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
                reply = generate_reply(context, photo=photo)
        tasks = verify_reply_language(context["messages"], reply,
                                      reservation=context["reservation"], local_time=context["local_time"])
    except CodexUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except ReplyTimeout as exc:
        raise HTTPException(504, "Codex took too long to generate a reply.") from exc
    except ReplyError as exc:
        raise HTTPException(502, "Codex could not generate a reply. Please try again.") from exc
    if not equipment and workbook_facts:
        notes.append("Foram consultados dados da folha de cálculo do apartamento.")
    if photo:
        notes = [line.removesuffix(" A equipa deve confirmar os comandos no manual ou no aparelho.") for line in notes]
        notes.append("A fotografia enviada pelo hóspede foi incluída na preparação da resposta.")
    if not notes:
        notes.append(f"Foram consultados os dados da reserva e do apartamento {reservation['apt_id']}.")
    if tasks:
        notes.extend(["Tarefas sugeridas", *(f"• {task}" for task in tasks)])
    return ReplyResponse(reply=reply, staff_note="\n".join(notes))


def prepare_photo(file, output: BytesIO) -> None:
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
            image.save(output, format="JPEG", quality=90)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "Choose a readable JPEG, PNG or WebP photo.") from exc
