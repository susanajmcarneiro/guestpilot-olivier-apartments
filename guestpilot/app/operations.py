"""Operational events and a read-only dashboard separate from the PMS API."""

import json
import logging
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from html.parser import HTMLParser
from secrets import compare_digest, token_urlsafe
from time import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool

from app import rejection_context
from app.dashboard_assets import dashboard_html
from app.pms_database import database_path, restrict_database_file
from app.reply_database import RETENTION_SECONDS

logger = logging.getLogger(__name__)
RETENTION = RETENTION_SECONDS
MAX_EVENTS = 10000
router = APIRouter(include_in_schema=False)
bearer = HTTPBearer(auto_error=False)

ENDPOINTS = {
    ("POST", "/api/v1/SetLodgingUnits"): "SetLodgingUnits",
    ("POST", "/api/v1/Chatbot_CreateReply"): "Chatbot_CreateReply",
    ("GET", "/health"): "Health",
}
KNOWN_FIELDS = frozenset("""
body query path header Messages message_id sender sent_at text photos_base64 photo_base64 n_children
conversation_id booking_id apt_id n_guests arrival departure reply_id PropertyCode CheckInHour CheckOutHour
Parking_IsAvailableFrom Parking_IsAvailableTo Address AddressApt PostCode BedroomsNr LicenseNr MinCheckOutHour
MaxCheckInHour Parking_NeedsReservation Parking_DailyCost MapLink PropertyGuide
""".split())
ERROR_DETAILS = {
    "Os dados contêm uma chave JSON repetida.": "Chave JSON repetida",
    "Os dados contêm um valor JSON inválido.": "Valor JSON inválido",
    "Codificação JSON inválida.": "Codificação JSON inválida",
    "Request body exceeds the allowed size.": "Pedido acima do limite de tamanho",
    "Identificador repetido no lote.": "Código de alojamento repetido no lote",
    "Unidade por carregar.": "Alojamento ainda não importado",
    "Set APP_TOKEN on the reply service.": "Token da API por configurar",
    "Base de dados indisponível.": "Base de dados indisponível",
    "Send at most 30 photos per reply request.": "Mais de 30 fotos",
    "Photos must contain standard base64 image data.": "Base64 inválido",
    "Choose a readable JPEG, PNG or WebP photo.": "Imagem ilegível ou formato inválido",
    "Photos must total at most 20 MiB per reply request.": "Fotos acima do limite total",
    "Choose a photo smaller than 10 MiB.": "Foto acima do limite individual",
    "Choose a photo under 32 megapixels.": "Foto acima do limite de resolução",
    "The final guest message needs text or an uploaded photo.": "Última mensagem sem texto nem foto",
    "Each required query parameter must be supplied once.": "Parâmetro obrigatório repetido",
    "departure must be after arrival": "Saída anterior ou igual à chegada",
    "n_children cannot exceed n_guests": "Número de crianças superior ao total de hóspedes",
    "Appliance lookup timed out.": "Pesquisa de equipamento excedeu o tempo limite",
    "Codex took too long to generate a reply.": "Codex excedeu o tempo limite",
    "Codex could not generate a reply. Please try again.": "Falha na geração ou validação da resposta",
}
VALIDATION_MESSAGES = {
    "Value error, The latest message must be from the guest (G)": "Última mensagem tem de ser do hóspede",
    "Value error, Message identifiers must be unique in the thread": "Identificador de mensagem repetido",
    "Value error, Use a UTC timestamp such as 2014-01-01T00:00:00Z.": "Data e hora UTC inválidas",
    "Value error, Use a date and time with a UTC offset, such as 2027-01-02T14:30:00Z.": "Data e hora sem formato ou fuso válido",
}


FIELD_ERRORS = {
    ("apt_id", "string_too_short"): "Indique o código do apartamento (1 a 200 caracteres após remover espaços nas extremidades).",
    ("n_guests", "greater_than_equal"): "Indique pelo menos 1 hóspede.",
    ("Messages", "too_short"): "Envie pelo menos 1 mensagem na lista Messages.",
    ("sender", "literal_error"): "Use G para hóspede ou H para anfitrião.",
    ("n_children", "greater_than_equal"): "O número de crianças deve ser igual ou superior a 0.",
    ("photos_base64", "too_long"): "Envie no máximo 30 fotografias por pedido.",
}


def validation_message(error):
    field = error["loc"][-1] if error["loc"] else None
    kind = error["type"]
    cause = error.get("ctx", {}).get("error")
    if hasattr(cause, "submitted_index"):
        return (f"Messages[{cause.submitted_index}] é do anfitrião. Após ordenar por sent_at, "
                "a mensagem mais recente deve ser do hóspede (G).")
    if kind == "json_invalid":
        return "O corpo do pedido não contém JSON válido."
    if kind == "missing":
        return "Campo obrigatório."
    if field == "n_guests" and kind == "value_error":
        return "Indique um número inteiro de hóspedes igual ou superior a 1."
    if (field, kind) in FIELD_ERRORS:
        return FIELD_ERRORS[field, kind]
    if field in ("conversation_id", "booking_id", "apt_id", "message_id") and kind in (
        "string_too_short", "string_too_long"
    ):
        return "Indique um identificador com 1 a 200 caracteres após remover espaços nas extremidades."
    return VALIDATION_MESSAGES.get(error["msg"])


def validation_detail(errors):
    issues = []
    for error in errors[:8]:
        location = ".".join(
            str(part) if isinstance(part, int) or (isinstance(part, str) and part in KNOWN_FIELDS) else "?"
            for part in error["loc"][:8]
        )
        issues.append(f"{location}: {validation_message(error) or error['type']}")
    return " · ".join(issues)


def clean_label(value):
    if isinstance(value, str):
        value = value.strip()
        if 0 < len(value) <= 200 and value.isprintable():
            return value
    return None


def first_label(source, *keys):
    if isinstance(source, dict):
        for key in keys:
            if value := clean_label(source.get(key)):
                return value
    return None


def request_labels(body):
    """Only explicit labels. Never parse names out of free text or save arbitrary extras."""
    if not isinstance(body, dict):
        return {}
    result = {}
    for source in (body, body.get("reservation"), body.get("Reservation"),
                   body.get("conversation"), body.get("Conversation")):
        if not isinstance(source, dict):
            continue
        guest = (first_label(source, "guest_name", "GuestName", "guestName", "guest_full_name", "GuestFullName")
                 or first_label(source.get("guest"), "name", "full_name", "Name")
                 or first_label(source.get("Guest"), "Name", "FullName", "name"))
        if not guest:
            first = first_label(source, "guest_first_name", "GuestFirstName", "guestFirstName")
            last = first_label(source, "guest_last_name", "GuestLastName", "guestLastName")
            guest = clean_label(" ".join(filter(None, (first, last))))
        if guest:
            result.setdefault("guest_name", guest)
        if apartment := apartment_label(source):
            result.setdefault("apartment_name", apartment)
    messages = body.get("Messages")
    if "guest_name" not in result and isinstance(messages, list):
        # A thread can contain several guests. Only show an unambiguous explicit label.
        names = set()
        for message in messages:
            if isinstance(message, dict) and message.get("sender") == "G":
                if name := first_label(message, "guest_name", "GuestName", "sender_name", "SenderName"):
                    names.add(name)
                    if len(names) > 1:
                        break
        if len(names) == 1:
            result["guest_name"] = names.pop()
    return result


def apartment_label(source):
    return first_label(source, "apartment_name", "ApartmentName", "apartmentName", "apt_name", "AptName",
                       "property_name", "PropertyName", "propertyName", "LodgingUnitName", "NameApt")



@contextmanager
def connection():
    path = database_path().with_name("guestpilot_operations.sqlite3")
    # Create the history with owner-only permissions before SQLite opens it.
    restrict_database_file(path, create=True)
    with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
        db.execute("PRAGMA secure_delete = ON")
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("""CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL, operation TEXT NOT NULL,
            status INTEGER, failed INTEGER NOT NULL, detail TEXT NOT NULL, reply_id TEXT, labels TEXT
        )""")
        if "labels" not in {row[1] for row in db.execute("PRAGMA table_info(events)")}:
            db.execute("BEGIN IMMEDIATE")
            if "labels" not in {row[1] for row in db.execute("PRAGMA table_info(events)")}:
                db.execute("ALTER TABLE events ADD COLUMN labels TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS event_time ON events(at)")
        db.execute("""CREATE TABLE IF NOT EXISTS rejected_context (
            event_id INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
            payload BLOB NOT NULL
        )""")
        yield db


def prune_events():
    try:
        with connection() as db:
            db.execute("DELETE FROM events WHERE at < ?", (time() - RETENTION,))
    except (OSError, sqlite3.Error):
        logger.warning("GuestPilot could not clean up operational events.")


def rejection_labels(labels):
    safe = {}
    for key, value in (labels or {}).items():
        if key == "latest_host_index" and isinstance(value, int):
            safe[key] = value
        elif key in ("conversation_id", "apt_id", "guest_name", "apartment_name") and isinstance(value, str):
            safe[key] = rejection_context.redact(value, contact=key.endswith("_name"))
    # Use the imported name at rejection time. Never attach a current name to an old request.
    if safe.get("apt_id") and not safe.get("apartment_name") and database_path().is_file():
        try:
            with closing(sqlite3.connect(database_path().as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
                row = db.execute("SELECT facts FROM units WHERE id=?", (safe["apt_id"],)).fetchone()
            if row:
                unit = json.loads(row[0])
                name = apartment_label(unit) or first_label(unit, "Name", "name")
                if name:
                    safe["apartment_name"] = rejection_context.redact(name, contact=True)
        except (OSError, sqlite3.Error, ValueError):
            pass
    return safe


def record_event(kind, operation, status=None, failed=False, detail="", reply_id=None, labels=None,
                 submitted=None, at=None, capture=None):
    payload = None
    if kind == "API" and operation == "Chatbot_CreateReply" and failed:
        try:
            labels = rejection_labels(labels)
        except Exception:
            labels = {}
            logger.warning("GuestPilot could not prepare rejection labels.")
        if status not in (401, 403, 413):
            labels["history_state"] = "no_list"
            info = None
            if capture is not None:
                try:
                    info = capture.diagnostic()
                    if len(json.dumps(info).encode()) > rejection_context.MAX_SNAPSHOT // 2:
                        info.pop("body", None)
                        info["truncated"] = True
                except Exception:
                    logger.warning("GuestPilot could not prepare PMS diagnostics.")
            if submitted is not None:
                try:
                    reserved = len(json.dumps(info).encode()) + 64 if info else 0
                    payload = rejection_context.snapshot(submitted, rejection_context.MAX_SNAPSHOT - reserved)
                    labels["history_state"] = "saved" if payload else "failed"
                except Exception:
                    labels["history_state"] = "failed"
                    logger.warning("GuestPilot could not prepare rejection history.")
            if info:
                bundle = json.loads(payload) if payload else {}
                bundle["request"] = info
                payload = json.dumps(bundle, ensure_ascii=False).encode()
    try:
        with connection() as db:
            cursor = db.execute(
                "INSERT INTO events(at,kind,operation,status,failed,detail,reply_id,labels) VALUES (?,?,?,?,?,?,?,?)",
                (at or time(), kind, operation, status, failed, detail[:600], reply_id,
                 json.dumps(labels) if labels else None),
            )
            if payload and len(payload) <= min(rejection_context.MAX_SNAPSHOT, rejection_context.MAX_STORAGE):
                db.execute("INSERT INTO rejected_context VALUES (?, ?)", (cursor.lastrowid, payload))
                db.execute("""DELETE FROM rejected_context WHERE event_id IN (
                    SELECT event_id FROM (
                        SELECT event_id, sum(length(payload)) OVER (ORDER BY event_id DESC) AS bytes
                        FROM rejected_context
                    ) WHERE bytes > ?
                )""", (rejection_context.MAX_STORAGE,))
            db.execute("DELETE FROM events WHERE id <= (SELECT max(id) - ? FROM events)", (MAX_EVENTS,))
    except (OSError, sqlite3.Error):
        logger.warning("GuestPilot could not store an operational event.")


async def record_api(request: Request, call_next):
    path = request.scope["path"]
    operation = ENDPOINTS.get((request.method, path))
    if request.method == "GET" and re.fullmatch(r"/api/v1/chatbot_GetReply/[^/]+", path):
        operation = "chatbot_GetReply"
    if not operation:
        return await call_next(request)
    started = time()
    try:
        response = await call_next(request)
    except Exception as exc:
        await run_in_threadpool(record_event, "API", operation, 500, True, type(exc).__name__,
                                labels=getattr(request.state, "reply_labels", None),
                                submitted=getattr(request.state, "submitted_messages", None), at=started,
                                capture=getattr(request.state, "capture", None))
        raise
    await run_in_threadpool(
        record_event, "API", operation, response.status_code, response.status_code >= 400,
        getattr(request.state, "operation_detail", ""), getattr(request.state, "operation_reply_id", None),
        getattr(request.state, "reply_labels", None) if response.status_code >= 400 else None,
        getattr(request.state, "submitted_messages", None) if response.status_code >= 400 else None,
        started, getattr(request.state, "capture", None) if response.status_code >= 400 else None,
    )
    return response


def dashboard_token():
    token = os.getenv("GUESTPILOT_DASHBOARD_TOKEN", "")
    if len(token) < 32 or token in (os.getenv("APP_TOKEN"), os.getenv("PMS_CALLBACK_TOKEN")):
        raise HTTPException(503, "Configure um token exclusivo de pelo menos 32 caracteres.")
    return token


def authorize(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    token = dashboard_token()
    if credentials is None or not compare_digest(credentials.credentials.encode(), token.encode()):
        raise HTTPException(401, "Token do painel inválido.")


@router.get("/ops")
def dashboard(bundled: bool = False):
    dashboard_token()
    nonce = token_urlsafe(24)
    html, source = dashboard_html(bundled)
    return HTMLResponse(html.replace("__NONCE__", nonce), headers={
        "Cache-Control": "no-store", "X-GuestPilot-Dashboard": source,
        "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                                   "img-src data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    })


def event_data(row):
    event = dict(row)
    event.update(json.loads(event.pop("labels") or "{}"))
    return event


@router.get("/ops/events", dependencies=[Depends(authorize)])
def events(window: Literal["24h", "7d"] = "24h", failures: bool = True, reply_id: UUID | None = None):
    target = str(reply_id) if reply_id else None
    cutoff = time() - (86400 if window == "24h" else RETENTION)
    try:
        with connection() as db:
            db.row_factory = sqlite3.Row
            groups = db.execute(
                """SELECT kind, status, failed, count(*) AS total FROM events
                   WHERE at >= ? AND (? IS NULL OR reply_id = ?) GROUP BY kind, status, failed""",
                (cutoff, target, target),
            ).fetchall()
            recent = db.execute(
                """SELECT id, at, kind, operation, status, failed, detail, reply_id, labels FROM events
                   WHERE at >= ? AND (failed = 1 OR ? = 0) AND (? IS NULL OR reply_id = ?)
                   ORDER BY id DESC LIMIT 200""",
                (cutoff, failures, target, target),
            ).fetchall()
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "Histórico temporariamente indisponível.") from exc
    return JSONResponse({"groups": [dict(row) for row in groups], "events": [event_data(row) for row in recent]},
                        headers={"Cache-Control": "no-store"})


class AttachmentPreview(HTMLParser):
    """Show attachment labels without loading remote content or exposing signed URLs."""
    def __init__(self):
        super().__init__()
        self.parts = []
        self.in_link = False

    def handle_starttag(self, tag, attrs):
        if tag in ("a", "img") and not self.in_link:
            if self.parts and not self.parts[-1].endswith((" ", "\n")):
                self.parts.append(" ")
            self.parts.append("[Fotografia]" if tag == "img" else "[Anexo]")
            self.in_link = tag == "a"
        elif tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "a":
            self.in_link = False

    def handle_data(self, data):
        if not self.in_link:
            self.parts.append(data)


def display_text(text):
    if not text or not re.search(r"<(?:a|img)\b", text, re.I):
        return text
    parser = AttachmentPreview()
    try:
        parser.feed(text)
        parser.close()
    except (AssertionError, ValueError):
        return "[Anexo]"
    return "".join(parser.parts).strip()


def preview_text(raw):
    if not raw:
        return None
    message = json.loads(raw)
    text = (display_text(message.get("text")) or "").strip()
    return text[:180] or ("Fotografia" if message.get("photo_count") else None)


def delivery_status(outcome, callback_due):
    if outcome == 1:
        return "delivered"
    if callback_due is not None:
        return "retrying" if outcome == 0 else "pending"
    if outcome == 0:
        return "failed"
    return "unconfirmed"


def event_reason(event):
    code = f"HTTP {event['status']}" if event["status"] else ""
    return " · ".join(filter(None, (event["detail"], code))) or "Sem detalhe registado."


def rejection_reason(event):
    if event["detail"]:
        return event["detail"]
    return {400: "Pedido inválido", 401: "Autenticação inválida ou em falta",
            403: "Acesso recusado", 404: "Alojamento não encontrado", 413: "Pedido demasiado grande",
            422: "Dados inválidos", 429: "Fila de pedidos cheia", 503: "Serviço indisponível"}.get(
                event["status"], "Sem detalhe registado")


def unavailable_history(status, state):
    if status in (401, 403):
        return "O pedido não foi autorizado. A conversa não foi guardada."
    if status == 413:
        return "O pedido excedeu os limites de tamanho. A conversa não foi guardada."
    return {
        "no_list": "Não foi possível ler uma lista de mensagens neste pedido.",
        "failed": "Ocorreu um erro ao guardar a conversa.",
        "saved": "A conversa foi removida para respeitar o limite de armazenamento.",
    }.get(state, "Este registo contém o erro, mas não inclui uma cópia da conversa enviada.")


@router.get("/ops/rejections/{event_id}", dependencies=[Depends(authorize)])
def rejected_request(event_id: int):
    if not 0 < event_id < 2**63:
        raise HTTPException(404, "Pedido inexistente ou expirado.")
    try:
        with connection() as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                """SELECT id, at, status, detail, labels, payload FROM events
                   LEFT JOIN rejected_context ON event_id = id
                   WHERE id = ? AND at >= ? AND kind = 'API' AND operation = 'Chatbot_CreateReply'
                     AND status BETWEEN 400 AND 599 AND reply_id IS NULL""",
                (event_id, time() - RETENTION),
            ).fetchone()
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "Histórico temporariamente indisponível.") from exc
    if row is None:
        raise HTTPException(404, "Pedido inexistente ou expirado.")
    labels = json.loads(row["labels"] or "{}")
    state = labels.pop("history_state", None)
    bundle = json.loads(row["payload"]) if row["payload"] else {}
    diagnostic = bundle.pop("request", None)
    return JSONResponse({
        **labels, "event_id": row["id"], "created_at": row["at"],
        "reason": rejection_reason(row), "http_status": row["status"],
        "submission": bundle or None, "request": diagnostic,
        "history_note": None if bundle else unavailable_history(row["status"], state),
    }, headers={"Cache-Control": "no-store"})


@router.get("/ops/conversations", dependencies=[Depends(authorize)])
def conversations(request: Request, window: Literal["24h", "7d"] = "24h",
                  offset: Annotated[int, Query(ge=0)] = 0, failures: bool = False):
    cutoff = time() - (86400 if window == "24h" else RETENTION)
    page_size = 30
    try:
        with connection() as db:
            db.row_factory = sqlite3.Row
            # One API middleware event per rejected submission. Generation and callback
            # events describe the same job, so only its terminal state counts.
            rejected = {str(row["id"]): row for row in db.execute(
                """SELECT id, at, status, detail, labels FROM events WHERE at >= ?
                   AND kind = 'API' AND operation = 'Chatbot_CreateReply'
                   AND status BETWEEN 400 AND 599 AND reply_id IS NULL""", (cutoff,)
            )}
            outcomes = {}
            reasons = {}
            for event in db.execute(
                """SELECT kind, reply_id, failed, status, detail FROM events
                   WHERE kind IN ('Callback', 'Resposta') AND reply_id IS NOT NULL AND at >= ? ORDER BY id""",
                (time() - RETENTION,),
            ):
                job = event["reply_id"]
                if event["kind"] == "Callback":
                    outcomes[job] = int(not event["failed"] and 200 <= (event["status"] or 0) < 300)
                if event["failed"]:
                    reasons[job, event["kind"]] = event_reason(event)
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "Histórico temporariamente indisponível.") from exc
    rows, summary = request.app.state.reply_jobs.store.list_conversations(
        cutoff, offset, page_size + 1, outcomes, failures, {k: v["at"] for k, v in rejected.items()},
    )
    summary["failed"] += len(rejected)
    items = []
    for job, status, created, outcome, due, finished, thread, target, raw, labels, rejection in rows[:page_size]:
        if rejection:
            event = rejected[job]
            items.append({
                **json.loads(event["labels"] or "{}"), "event_id": event["id"], "status": "rejected",
                "created_at": event["at"], "reason": rejection_reason(event), "http_status": event["status"],
            })
            continue
        delivery = delivery_status(outcome, due)
        reason = None
        if status == "failed":
            reason = reasons.get((job, "Resposta"), "Não foi possível gerar a resposta.")
        elif delivery == "failed":
            reason = reasons.get((job, "Callback"), "O envio falhou.")
        items.append({
            **json.loads(labels or "{}"), "reply_id": job, "status": status, "created_at": created,
            "conversation_id": thread, "reply_to_message_id": target, "reason": reason,
            "generated_at": finished if status == "completed" else None,
            "preview": preview_text(raw), "delivery": delivery,
        })
    return JSONResponse({
        "summary": summary,
        "items": items,
        "next_offset": offset + page_size if len(rows) > page_size else None,
    }, headers={"Cache-Control": "no-store"})


@router.get("/ops/conversations/{reply_id}", dependencies=[Depends(authorize)])
def conversation(reply_id: UUID, request: Request):
    row = request.app.state.reply_jobs.store.get_conversation(str(reply_id))
    if row is None:
        raise HTTPException(404, "Conversa inexistente ou expirada.")
    status, stored_result, messages, callback_due, finished, created, labels = row
    try:
        with connection() as db:
            db.row_factory = sqlite3.Row
            recent = db.execute(
                """SELECT kind, operation, status, detail, at, failed FROM events
                   WHERE reply_id = ? AND at >= ? AND (failed = 1 OR kind = 'Callback')
                   ORDER BY id DESC""",
                (str(reply_id), time() - RETENTION),
            ).fetchall()
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "Histórico temporariamente indisponível.") from exc
    callback = next((event for event in recent if event["kind"] == "Callback"), None)
    outcome = None
    if callback is not None:
        outcome = int(not callback["failed"] and 200 <= (callback["status"] or 0) < 300)
    result = json.loads(stored_result)
    history = json.loads(messages) if messages is not None else None
    for message in history or ():
        message["text"] = display_text(message.get("text"))
    return JSONResponse({
        **json.loads(labels or "{}"), "created_at": created,
        "reply_id": str(reply_id),
        "status": status,
        "delivery": delivery_status(outcome, callback_due),
        "messages": history,
        "conversation_id": result.get("conversation_id"),
        "reply_to_message_id": result.get("reply_to_message_id"),
        "generated_at": finished if status == "completed" else None,
        "reply": result.get("reply"),
        "staff_note": result.get("staff_note"),
        "error_code": result.get("error_code"),
        "errors": [dict(event) for event in recent if event["failed"]][:20],
    }, headers={"Cache-Control": "no-store"})
