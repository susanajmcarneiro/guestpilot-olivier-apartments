"""Local ASGI regression checks. No sockets or external services are used."""

import asyncio
import base64
from contextlib import closing
from io import BytesIO
import json
import os
import sqlite3
import stat
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from PIL import Image

from app import reply_context
from app.pms_api import app
from app.reply_context import ReplyResponse
from app.pms_database import database
from app.pms_validation import BODY_LIMITS

TOKEN = "synthetic-api-token"
REPLY = "/api/v1/Chatbot_CreateReply"
UNITS = "/api/v1/SetLodgingUnits"
QUERY = {
    "conversation_id": "test", "booking_id": "test", "apt_id": "TEST", "n_guests": 2,
    "arrival": "2027-01-02T00:00:00Z", "departure": "2027-01-04T00:00:00Z",
}
UNIT = {
    "PropertyCode": "TEST", "CheckInHour": "15:00:00", "CheckOutHour": "11:00:00",
    "Parking_IsAvailableFrom": None, "Parking_IsAvailableTo": None,
    "Address": "Synthetic test address", "AddressApt": "", "PostCode": "1000-001",
}


async def post(path, chunks=(), token=None, declared_length=None):
    """Call the ASGI app and measure how many times it requests the body."""
    return await exchange(path, chunks, token, declared_length, count_reads=True)


async def exchange(path, chunks, token, declared_length=None, method="POST", count_reads=False):
    headers = [(b"content-type", b"application/json")]
    if token is not None:
        headers.append((b"authorization", token.encode()))
    if declared_length is not None:
        headers.append((b"content-length", str(declared_length).encode()))
    responses = []
    calls = 0

    async def receive():
        nonlocal calls
        if calls >= len(chunks):
            await asyncio.Event().wait()
        chunk = chunks[calls]
        calls += 1
        return {"type": "http.request", "body": chunk, "more_body": calls < len(chunks)}

    async def send(message):
        responses.append(message)

    await app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
        "method": method, "scheme": "https", "path": path, "root_path": "",
        "query_string": urlencode(QUERY if path == REPLY else {}).encode(),
        "server": ("test.invalid", 443), "client": ("127.0.0.1", 12345), "headers": headers, "state": {},
    }, receive, send)
    body = b"".join(message.get("body", b"") for message in responses)
    return responses[0]["status"], calls if count_reads else body


class RequestSecurityTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "APP_TOKEN": TOKEN, "PMS_INBOX_DB": str(Path(folder) / "pms.sqlite3"),
            "GOOGLE_APPLICATION_CREDENTIALS": "", "PMS_CALLBACK_URL": "", "PMS_CALLBACK_TOKEN": "",
            "PMS_INFO_DB": str(Path(folder) / "info.sqlite3"),
            "PMS_GUIDES_DB": str(Path(folder) / "guides.sqlite3"),
        }))

    async def test_invalid_credentials_do_not_read_body(self):
        for path in (REPLY, UNITS):
            for authorization in (None, "Bearer", "Basic wrong", "Bearer wrong"):
                with self.subTest(path=path, authorization=authorization):
                    self.assertEqual(await post(path, [b"{}"], authorization), (401, 0))

    async def test_declared_oversize_is_rejected_without_reading(self):
        for path, operation in ((REPLY, "Chatbot_CreateReply"), (UNITS, "SetLodgingUnits")):
            with self.subTest(path=path):
                self.assertEqual(
                    await post(path, [b"{}"], f"Bearer {TOKEN}", BODY_LIMITS[operation] + 1), (413, 0),
                )

    async def test_streaming_limit_does_not_depend_on_content_length(self):
        with patch.dict(BODY_LIMITS, {"Chatbot_CreateReply": 10, "SetLodgingUnits": 10}):
            for path in (REPLY, UNITS):
                for declared_length in (None, 5):
                    with self.subTest(path=path, declared_length=declared_length):
                        # Stop on the second chunk. The third must never be consumed.
                        self.assertEqual(
                            await post(path, [b"[     ", b"      ", b"]"], f"Bearer {TOKEN}", declared_length),
                            (413, 2),
                        )

    async def test_authorized_import_and_reply(self):
        with patch("app.reply_manager.build_reply", return_value=ReplyResponse(reply="Hello", staff_note="")):
            async with app.router.lifespan_context(app):
                unit = json.dumps([UNIT]).encode()
                self.assertEqual(await post(UNITS, [unit], f"Bearer {TOKEN}", len(unit)), (200, 1))
                payload = json.dumps({"Messages": [{"message_id": "m", "sender": "G", "text": "Hello"}]}).encode()
                self.assertEqual(await post(REPLY, [payload], f"Bearer {TOKEN}", len(payload)), (202, 1))


    async def test_outsystems_round_trip(self):
        import requests
        from threading import Event

        dashboard = "synthetic-dashboard-token-for-testing"
        callback = "https://callback.invalid/replies"
        draft = "We can arrange a high chair for your stay."
        messages = [
            {"message_id": "M103", "sender": "G", "sent_at": "2027-01-02T15:40:00+01:00",
             "text": "Could you also leave a high chair?"},
            {"message_id": "M101", "sender": "G", "sent_at": "2027-01-01T14:30:00Z",
             "text": "Is there a cot in the apartment?"},
            {"message_id": "M102", "sender": "H", "sent_at": "2027-01-02T14:35:00Z",
             "text": "We can provide a cot."},
        ]
        payload = {"Messages": messages, "n_children": 1, "cot_requested": True}
        calls = []
        release = Event()

        def generate(context, photo):
            if not release.wait(5):
                raise TimeoutError()
            return draft

        def send(request, **kwargs):
            calls.append(request)
            response = requests.Response()
            response.status_code = 204
            response._content_consumed = True
            return response

        async def api(path, body=None, token=TOKEN, expected=200):
            chunks = [json.dumps(body).encode()] if body is not None else [b""]
            status, data = await exchange(path, chunks, f"Bearer {token}", method="GET" if body is None else "POST")
            self.assertEqual(status, expected, data)
            return json.loads(data)

        with patch.dict(os.environ, {"PMS_CALLBACK_URL": callback, "PMS_CALLBACK_TOKEN": "callback-test",
                                    "GUESTPILOT_DASHBOARD_TOKEN": dashboard}), \
             patch.dict(QUERY, conversation_id="C123", booking_id="B456", apt_id="APT-01"), \
             patch.object(reply_context, "generate_reply", side_effect=generate), \
             patch.object(reply_context, "verify_reply_language", return_value=[]), \
             patch.object(requests.Session, "send", side_effect=send):
            async with app.router.lifespan_context(app):
                self.assertEqual(await api("/health"), {"status": "ok"})
                await api("/health", token="wrong", expected=401)
                await api("/ops/conversations", expected=401)
                await api(UNITS, [UNIT | {"PropertyCode": "APT-01", "Parking_IsAvailableFrom": "2027-01-01"}])
                try:
                    accepted = await api(REPLY, payload, expected=202)
                    self.assertEqual(accepted["status"], "queued")
                    self.assertEqual(accepted["reply_to_message_id"], "M103")
                    job = accepted["reply_id"]
                    detail = "/ops/conversations/" + job
                    self.assertEqual((await api(detail, token=dashboard))["delivery"], "pending")
                    self.assertFalse(calls)
                finally:
                    release.set()
                async with asyncio.timeout(10):
                    while (record := await api(detail, token=dashboard))["delivery"] != "delivered":
                        await asyncio.sleep(.05)
                result = await api("/api/v1/chatbot_GetReply/" + job)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["reply"], {"sender": "H", "text": draft})
                self.assertEqual(len(calls), 1)
                self.assertEqual((calls[0].method, calls[0].url), ("POST", callback))
                self.assertEqual(calls[0].headers["Authorization"], "Bearer callback-test")
                self.assertEqual(json.loads(calls[0].body), result)
                self.assertEqual(record["reply"], result["reply"])
                self.assertEqual(record["reply_to_message_id"], "M103")
                self.assertEqual([m["message_id"] for m in record["messages"]], ["M101", "M102", "M103"])
                listing = await api("/ops/conversations", token=dashboard)
                self.assertEqual(listing["items"][0]["preview"], messages[0]["text"])
                self.assertEqual(listing["summary"], {"generated": 1, "delivered": 1, "failed": 0})

    async def test_readable_validation_and_private_diagnostics(self):
        dashboard = "synthetic-dashboard-token-for-testing"
        auth = f"Bearer {TOKEN}"
        with patch.dict(QUERY, apt_id=" ", n_guests=0):
            status, body = await exchange(REPLY, [b'{"Messages":[]}'], auth)
        self.assertEqual(status, 422)
        errors = json.loads(body)["detail"]
        content = app.openapi()["paths"][REPLY]["post"]["responses"]["422"]["content"]["application/json"]
        self.assertIn("schema", content)
        self.assertCountEqual(errors, content["example"]["detail"])
        by_field = {".".join(e["loc"]): e for e in errors}
        for field, kind, hint in [
            ("query.apt_id", "string_too_short", "1–200 characters"),
            ("query.n_guests", "greater_than_equal", "integer >= 1"),
            ("body.Messages", "too_short", "at least 1 item"),
        ]:
            self.assertEqual(by_field[field]["type"], kind)
            self.assertIn(hint, by_field[field]["msg"])
        messages = [
            dict(message_id="secret-host", text="private", sender="H", sent_at="2027-01-02T15:00:00Z"),
            dict(message_id="guest", text="private", sender="G", sent_at="2027-01-02T14:00:00Z"),
        ]
        status, body = await exchange(REPLY, [json.dumps({"Messages": messages}).encode()], auth)
        self.assertEqual(status, 422)
        self.assertEqual(json.loads(body)["detail"][0]["msg"],
                         "Messages[0] is latest after sent_at ordering. Expected sender G (guest), got H (host).")
        with patch.dict(os.environ, GUESTPILOT_DASHBOARD_TOKEN=dashboard):
            status, body = await exchange("/ops/events", [b""], f"Bearer {dashboard}", method="GET")
        self.assertEqual(status, 200)
        self.assertNotIn(b"secret-host", body)
        self.assertNotIn(b"private", body)
        self.assertIn("Messages[0] é do anfitrião", json.loads(body)["events"][0]["detail"])

    def test_swagger_limits(self):
        from app.pms_api import openapi_30, addon_version
        for spec in (openapi_30(), app.openapi()):
            self.assertEqual(spec["info"]["version"], addon_version())
            operation = spec["paths"][REPLY]["post"]
            params = {p["name"]: p["schema"] for p in operation["parameters"]}
            self.assertEqual(params["apt_id"]["minLength"], 1)
            self.assertEqual(params["apt_id"]["maxLength"], 200)
            self.assertEqual(params["n_guests"]["minimum"], 1)
            messages = spec["components"]["schemas"]["CreateReplyRequest"]["properties"]["Messages"]
            self.assertEqual(messages["minItems"], 1)
            self.assertNotIn("maxItems", messages)
            self.assertIn("1 non-whitespace character or a photo", operation["description"])

    async def test_reply_contract(self):
        guest = {"message_id": "g", "sender": "G", "text": "Olá"}
        host = {"message_id": "h", "sender": "H", "text": "Boa tarde"}
        earlier = "2027-01-02T15:00:00.0000001+01:00"
        later = "2027-01-02T14:00:00.0000002Z"
        with patch("app.reply_manager.build_reply", return_value=ReplyResponse(reply="Hello", staff_note="")):
            async with app.router.lifespan_context(app):
                auth = f"Bearer {TOKEN}"
                await post(UNITS, [json.dumps([UNIT]).encode()], auth)
                for params, messages, expected in [
                    ({"apt_id": "  "}, [guest], 422),
                    ({"n_guests": 0}, [guest], 422),
                    ({}, [], 422),
                    ({}, [guest, host], 422),
                    ({}, [guest | {"text": " "}], 422),
                    ({}, [guest, guest], 422),
                    ({}, [guest | {"sent_at": earlier}, host | {"sent_at": later}], 422),
                    ({}, [guest | {"sent_at": later}, host | {"sent_at": later}], 422),
                    ({}, [guest | {"sent_at": later}, host | {"sent_at": None}], 422),
                    ({"apt_id": " TEST "}, [host, guest], 202),
                    ({}, [guest | {"sent_at": later}, host | {"sent_at": earlier}], 202),
                ]:
                    with self.subTest(params=params, messages=messages), patch.dict(QUERY, params):
                        payload = json.dumps({"Messages": messages}).encode()
                        self.assertEqual((await post(REPLY, [payload], auth))[0], expected)

    def test_partial_timestamp_order(self):
        from app.reply_manager import CreateReplyRequest
        messages = [
            {"message_id": "a", "sender": "G", "sent_at": "2027-01-02T14:01:00Z"},
            {"message_id": "b", "sender": "H"},
            {"message_id": "c", "sender": "H", "sent_at": "2027-01-02T15:00:00+01:00"},
            {"message_id": "d", "sender": "G", "sent_at": "2027-01-02T14:00:00Z"},
        ]
        ordered = CreateReplyRequest(Messages=messages).messages
        self.assertEqual([m.message_id for m in ordered], ["c", "b", "d", "a"])

    def test_dashboard_request_snapshots(self):
        from app import operations
        from app.reply_database import ReplyStore
        from types import SimpleNamespace
        from uuid import uuid4

        store = ReplyStore()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(reply_jobs=SimpleNamespace(store=store))))
        messages = [{"message_id": "a", "sender": "G", "text": "Parking?"},
                    {"message_id": "b", "sender": "H", "text": "Yes"},
                    {"message_id": "c", "sender": "G", "text": 'Here <a href="secret"><img src="secret"></a>'}]
        ids = [str(uuid4()) for _ in range(3)]
        for job, target in zip(ids, ["a", "c", "missing"]):
            result = json.dumps(dict(conversation_id="same", reply_to_message_id=target,
                                     reply={"text": "Draft " + target}, staff_note="Internal"))
            store.insert(job, job, result, "{}", False, conversation=json.dumps(messages))
            store.claim_generation()
            store.finish_generation(job, "completed", result)
        operations.record_event("Callback", "test", 204, reply_id=ids[0])
        operations.record_event("API", "chatbot_GetReply", 200, reply_id=ids[1])
        operations.record_event("Callback", "test", 500, True, reply_id=ids[2])
        from uuid import UUID
        events = json.loads(operations.events(failures=False, reply_id=UUID(ids[0])).body)
        self.assertEqual([event["reply_id"] for event in events["events"]], [ids[0]])
        data = json.loads(operations.conversations(request).body)
        self.assertEqual(data["summary"], {"generated": 3, "delivered": 1, "failed": 1})
        rows = {item["reply_id"]: item for item in data["items"]}
        self.assertEqual([rows[j]["preview"] for j in ids], ["Parking?", "Here [Anexo]", None])
        self.assertEqual([rows[j]["delivery"] for j in ids], ["delivered", "unconfirmed", "failed"])
        for job in ids:
            detail = json.loads(operations.conversation(job, request).body)
            self.assertEqual(detail["generated_at"], rows[job]["generated_at"])
            self.assertTrue(detail["generated_at"])
            self.assertEqual(detail["reply"]["text"], "Draft " + rows[job]["reply_to_message_id"])
            self.assertNotIn("secret", str(detail))
        self.assertEqual(operations.delivery_status(None, 1), "pending")
        self.assertEqual(operations.delivery_status(0, 1), "retrying")

    async def test_configured_limit_preserves_large_conversation_and_photos(self):
        self.addCleanup(setattr, app.state, "reply_body_limit", None)
        limit = 4 * 1024**2
        random = Random(21)
        photos = []
        for _ in range(3):
            photo = Image.frombytes("RGB", (900, 900), random.randbytes(900 * 900 * 3))
            with BytesIO() as data:
                photo.save(data, format="JPEG", quality=93)
                photos.append(base64.b64encode(data.getvalue()).decode("ascii"))

        messages = [
            {"message_id": str(index), "sender": "G" if index % 2 else "H",
             "text": f"Message {index}. " + "We are planning our stay in Lisbon. " * 120}
            for index in range(60)
        ]
        for index, photo in zip((3, 31, 59), photos, strict=True):
            messages[index]["photos_base64"] = [photo]
        body = json.dumps({"Messages": messages}, separators=(",", ":")).encode()
        # The real JSON is already close to the test cap. Padding lets us
        # exercise exactly at and one byte beyond without changing the data.
        self.assertGreater(len(body), int(limit * 0.85))
        self.assertLessEqual(len(body), limit)
        body += b" " * (limit - len(body))
        chunks = [body[start:start + 64 * 1024] for start in range(0, len(body), 64 * 1024)]

        observed = asyncio.Event()
        loop = asyncio.get_running_loop()
        context_and_photos = []

        def generate(context, photo):
            dimensions = []
            for path in photo:
                with Image.open(path) as attachment:
                    dimensions.append(attachment.size)
            context_and_photos.append((context, dimensions))
            loop.call_soon_threadsafe(observed.set)
            return "Hello from GuestPilot."

        with patch.dict(os.environ, {"GUESTPILOT_REPLY_BODY_MIB": "4"}), \
             patch.object(reply_context, "generate_reply", side_effect=generate), \
             patch.object(reply_context, "verify_reply_language", return_value=[]):
            async with app.router.lifespan_context(app):
                unit = json.dumps([UNIT]).encode()
                self.assertEqual(await post(UNITS, [unit], f"Bearer {TOKEN}"), (200, 1))
                self.assertEqual(
                    await post(REPLY, [body], f"Bearer {TOKEN}", limit + 1), (413, 0),
                )
                self.assertEqual(
                    await post(REPLY, [*chunks, b" "], f"Bearer {TOKEN}"), (413, len(chunks) + 1),
                )
                self.assertEqual(
                    await post(REPLY, chunks, f"Bearer {TOKEN}"), (202, len(chunks)),
                )
                await asyncio.wait_for(observed.wait(), timeout=10)
        context, dimensions = context_and_photos[0]
        self.assertEqual([msg["body"] for msg in context["messages"]],
                         [msg["text"].strip() for msg in messages])
        self.assertEqual([msg["photo_numbers"] for msg in context["messages"] if "photo_numbers" in msg],
                         [[1], [2], [3]])
        self.assertEqual(dimensions, [(900, 900)] * 3)

    async def test_invalid_reply_limit_fails_at_startup(self):
        for invalid in ("0", "-1", "unlimited"):
            with self.subTest(setting=invalid), patch.dict(os.environ, {"GUESTPILOT_REPLY_BODY_MIB": invalid}):
                with self.assertRaisesRegex(ValueError, "must be a positive integer"):
                    async with app.router.lifespan_context(app):
                        self.fail("Invalid configuration should prevent startup")


class DatabasePermissionsTest(unittest.TestCase):
    def test_new_and_existing_files_are_private_and_data_is_preserved(self):
        with TemporaryDirectory() as folder:
            fresh = Path(folder) / "fresh.sqlite3"
            existing = Path(folder) / "existing.sqlite3"
            with database(fresh):
                pass
            with closing(sqlite3.connect(existing)) as old, old:
                old.execute("CREATE TABLE sample(body TEXT)")
                old.execute("INSERT INTO sample VALUES ('synthetic transcript')")
            existing.chmod(0o644)
            with database(existing) as secured:
                self.assertEqual(secured.execute("SELECT body FROM sample").fetchone(), ("synthetic transcript",))
            self.assertEqual(stat.S_IMODE(fresh.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o600)
