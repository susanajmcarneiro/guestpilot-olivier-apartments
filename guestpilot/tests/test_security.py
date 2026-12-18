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


    async def test_follow_up_context_at_model_boundary(self):
        from types import SimpleNamespace
        import reply_generator

        stamp = "2027-01-02T14:00:00Z"
        messages = [
            {"message_id": "1", "sender": "H", "sent_at": stamp,
             "text": "Hi Patti! We can offer early check-in from 1 PM for €30, subject to availability. "
                     "Please request it at least 48 hours in advance."},
            {"message_id": "2", "sender": "G", "sent_at": stamp,
             "text": "That's great news, thank you Sandra. I will reach out closer to our arrival."},
            {"message_id": "3", "sender": "G", "sent_at": stamp,
             "text": "We would love to check in prior to 1pm if that would be possible."},
            {"message_id": "4", "sender": "G", "sent_at": stamp,
             "text": "Sorry about that, what I meant to ask for is after 1pm 😀 thank you. Patti"},
        ]
        # Capture the serialized CLI input after validation, persistence and worker reload.
        calls = []

        def capture(command, **kwargs):
            context = json.loads(kwargs["input"])
            calls.append(context)
            return SimpleNamespace(returncode=0, stdout="PASS" if "reply" in context else "Thanks for clarifying!")

        auth = f"Bearer {TOKEN}"
        with patch.object(reply_generator, "require_chatgpt_login"), \
             patch.object(reply_generator, "run_codex_process", side_effect=capture):
            async with app.router.lifespan_context(app):
                await post(UNITS, [json.dumps([UNIT]).encode()], auth)
                for tied in (True, False):
                    submitted = messages
                    if not tied:
                        # Two guest messages fall within the same second. Undated slots stay fixed.
                        submitted = [messages[3] | {"sent_at": "2027-01-02T15:00:00.900+01:00"},
                                     messages[1] | {"sent_at": None}, messages[2],
                                     messages[0] | {"sent_at": "2027-01-02T13:59:59Z"}]
                    calls.clear()
                    status, raw = await exchange(REPLY, [json.dumps({"Messages": submitted}).encode()], auth)
                    self.assertEqual(status, 202)
                    job = json.loads(raw)
                    self.assertEqual(job["reply_to_message_id"], "4")
                    async with asyncio.timeout(10):
                        while True:
                            _, data = await exchange("/api/v1/chatbot_GetReply/" + job["reply_id"], [b""],
                                                     auth, method="GET")
                            if json.loads(data)["status"] in ("completed", "failed"):
                                break
                            await asyncio.sleep(.05)
                    self.assertEqual(json.loads(data)["status"], "completed")
                    request, check = calls
                    history = request["messages"]
                    self.assertEqual(check["messages"], history)
                    self.assertEqual([m["body"] for m in history], [m["text"] for m in messages])
                    self.assertEqual([m["sender"] for m in history], ["staff", "guest", "guest", "guest"])
                    times = [m.get("sent_at") for m in history]
                    if tied:
                        self.assertEqual(times, ["2027-01-02T14:00:00+00:00"] * 4)
                    else:
                        self.assertEqual(times, ["2027-01-02T13:59:59+00:00", None,
                                                 "2027-01-02T14:00:00+00:00", "2027-01-02T14:00:00.900000+00:00"])
                    stored = app.state.reply_jobs.store.get_conversation(job["reply_id"])
                    self.assertEqual([m["sent_at"] for m in json.loads(stored[2])], times)

    def test_guide_sections_follow_imported_property(self):
        from contextlib import nullcontext
        from unittest.mock import MagicMock
        import recommendation_offers as guides

        base = "https://olivier.outsystemscloud.com/PropertyGuide/PageContent"
        exported = base + "?l=EN&m=8&p=LxAug"
        arrival = base + "?l=EN&s=&p=LxAug&m=2&b=0"
        departure = base + "?p=LxAug&l=EN&m=99"  # discovered, not a configured menu number
        page = MagicMock()
        root = page.locator.return_value
        heading = root.get_by_text.return_value.first
        heading.is_visible.return_value = True
        links = [{"label": "Bags", "url": "https://partner.example/bags"}]
        root.locator.return_value.evaluate_all.return_value = links

        def navigate(url, **kwargs):
            page.url = url
            root.inner_text.return_value = {
                exported: "Offers", arrival: "Arrival Instructions: Early access costs €17.",
                departure: "Departure Instructions: Check out by noon.",
            }[url]
            return MagicMock(ok=True)

        page.goto.side_effect = navigate
        with patch.object(guides, "guide_browser", return_value=nullcontext(page)) as browser:
            for bad in (None, "", base, base + "?p=A&p=B", "https://[", "https://other.invalid/?p=test"):
                self.assertIsNone(guides.read_stay_section(bad, "arrival"))
            browser.assert_not_called()
            for section, link, expected in [("arrival", arrival, "€17"), ("departure", departure, "noon")]:
                heading.evaluate.return_value = link
                result = guides.read_stay_section(exported, section)
                self.assertEqual(result["url"], link)
                self.assertEqual(result["links"], links)
                self.assertIn(expected, result["text"])
                self.assertEqual(page.goto.call_args_list[-2].args[0], exported)
                self.assertTrue(root.get_by_text.call_args.args[0].match(section + " Instructions"))
            for link in (arrival.replace("LxAug", "Other"), "https://other.invalid/?p=LxAug"):
                heading.evaluate.return_value = link
                self.assertIsNone(guides.read_stay_section(exported, "arrival"))
                self.assertEqual(page.goto.call_args.args[0], exported)
            page.goto.side_effect = OSError("offline")
            self.assertIsNone(guides.read_stay_section(exported, "arrival"))

    def test_guide_routing_and_follow_ups(self):
        from unittest.mock import Mock
        import reply_generator
        url = "https://olivier.outsystemscloud.com/PropertyGuide/PageContent?l=EN&m=8&p=LxAug"
        booking = ({"apt_id": "LxAug5"}, UNIT | {"PropertyCode": "LxAug5", "PropertyGuide": url})
        for text, routing, sections in [
            ("Can we check in early?", None, ["arrival"]),
            ("Can we have a late check-out?", None, ["departure"]),
            ("What are check-in and checkout times?", None, ["arrival", "departure"]),
            ("Sorry, I meant after 1 pm.", "LOOKUP_ARRIVAL", ["arrival"]),
            ("Podemos sair mais tarde?", "LOOKUP_DEPARTURE", ["departure"]),
            ("Thanks!", None, []),
        ]:
            with self.subTest(text=text):
                request = reply_context.ReplyRequest(conversation_id="test", reservation_id="id", messages=[
                    {"sender": "staff", "text": "Let us know when you are ready to request early check-in."},
                    {"sender": "guest", "text": text},
                ])
                lookup = Mock(side_effect=lambda url, section: {"text": "Dynamic " + section})
                with patch.object(reply_context, "read_stay_section", lookup), \
                     patch.object(reply_context, "verify_reply_language", return_value=[]), \
                     patch.object(reply_generator, "run_codex", side_effect=([routing] if routing else []) + ["OK"]) as model:
                    result = reply_context.build_reply(request, booking=booking)
                self.assertEqual(result.reply, "OK")
                self.assertEqual([call.args for call in lookup.call_args_list], [(url, s) for s in sections])
                context, instructions = model.call_args.args
                self.assertEqual(context.get("stay_guide", {}), {s: {"text": "Dynamic " + s} for s in sections})
                self.assertNotIn("€30", instructions)
                self.assertNotIn("luggit.app", instructions)
                self.assertEqual(context["messages"][-1]["body"], text)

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
        payload = {"Messages": messages, "n_children": 1, "cot_requested": True, "GuestName": "Ana Silva"}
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
                await api(UNITS, [UNIT | {"PropertyCode": "APT-01", "PropertyName": "Alfama", "Parking_IsAvailableFrom": "2027-01-01"}])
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
                for row in (record, listing["items"][0]):
                    self.assertEqual(row["guest_name"], "Ana Silva")
                    self.assertEqual(row["apt_id"], "APT-01")
                    self.assertEqual(row["apartment_name"], "Alfama")
                    self.assertLessEqual(row["created_at"], row["generated_at"])
                self.assertNotIn("guest_name", result)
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

    async def test_rejected_labels_and_unauthorized_privacy(self):
        from app import operations
        from app.reply_database import ReplyStore
        from types import SimpleNamespace

        payload = {"reservation": {"GuestName": "Ana Silva", "email": "hidden@example.invalid"},
                   "Messages": [{"message_id": "m", "sender": "H", "text": "Never save this"}]}
        for auth, expected in [(f"Bearer {TOKEN}", 422), ("Bearer wrong", 401)]:
            status, _ = await exchange(REPLY, [json.dumps(payload).encode()], auth)
            self.assertEqual(status, expected)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(reply_jobs=SimpleNamespace(store=ReplyStore()))))
        result = operations.conversations(request, failures=True)
        self.assertNotIn(b"Never save", result.body)
        self.assertNotIn(b"hidden@", result.body)
        data = json.loads(result.body)
        self.assertEqual(data["summary"]["failed"], 2)
        rejected = {row["http_status"]: row for row in data["items"]}
        self.assertEqual(rejected[422]["apt_id"], QUERY["apt_id"])
        self.assertEqual(rejected[422]["conversation_id"], QUERY["conversation_id"])
        self.assertEqual(rejected[422]["guest_name"], "Ana Silva")
        self.assertIn("Messages[0]", rejected[422]["reason"])
        self.assertNotIn("guest_name", rejected[401])
        self.assertNotIn("apt_id", rejected[401])
        self.assertEqual(operations.request_labels({"Messages": [{"sender": "G", "text": "I'm Ana"}]}), {})
        self.assertEqual(operations.request_labels({"Messages": [{"sender": "G", "sender_name": "Ana"}]}),
                         {"guest_name": "Ana"})

    async def rejection(self, expected, raw, *, key=TOKEN, size=None):
        token = "test-dashboard-token-never-record-123"
        self.enterContext(patch.dict(os.environ, GUESTPILOT_DASHBOARD_TOKEN=token))
        status, _ = await exchange(REPLY, [raw], f"Bearer {key}", size)
        self.assertEqual(status, expected)
        auth = f"Bearer {token}"
        status, data = await exchange("/ops/events", [b""], auth, method="GET")
        self.assertEqual(status, 200)
        event = json.loads(data)["events"][0]
        self.assertNotIn("submission", event)
        path = f"/ops/rejections/{event['id']}"
        self.assertEqual((await exchange(path, [b""], f"Bearer {TOKEN}", method="GET"))[0], 401)
        status, data = await exchange(path, [b""], auth, method="GET")
        self.assertEqual(status, 200)
        return json.loads(data)

    async def test_rejection_original_order_and_timestamp_precision(self):
        await post(UNITS, [json.dumps([UNIT | {"PropertyName": "Baixa"}]).encode()], f"Bearer {TOKEN}")
        messages = [
            dict(message_id="h", sender="H", sent_at="2027-01-02T15:00:00.0000002+01:00", text="  Yes.  "),
            dict(message_id="g", sender="G", sent_at="2027-01-02T14:00:00.0000001Z", text="Arrival?"),
        ]
        for sequence in (messages, messages[::-1]):
            data = await self.rejection(422, json.dumps({"Messages": sequence, "GuestName": "Ana"}).encode())
            self.assertEqual(data["latest_host_index"], sequence.index(messages[0]))
            self.assertEqual(data["apartment_name"], "Baixa")
            self.assertEqual(data["guest_name"], "Ana")
            self.assertEqual(data["conversation_id"], QUERY["conversation_id"])
            for index, row in enumerate(data["submission"]["messages"]):
                self.assertEqual(row, dict(sequence[index], index=index, photo_count=0))

    async def test_rejection_query_errors_and_empty_array(self):
        payload = {"Messages": [{"message_id": "m", "sender": "G", "text": "Hi"}]}
        for params in ({"apt_id": " "}, {"apt_id": "a" * 201}, {"n_guests": 0}, {"n_guests": "two"}, {}):
            with patch.dict(QUERY, params):
                if not params:
                    del QUERY["apt_id"]
                data = await self.rejection(422, json.dumps(payload).encode())
                self.assertEqual(data["submission"]["messages"][0]["text"], "Hi")
                self.assertEqual(data["conversation_id"], QUERY["conversation_id"])
                self.assertEqual("apt_id" in data, "n_guests" in params)
        data = await self.rejection(422, b'{"Messages":[]}')
        self.assertEqual(data["submission"], {"count": 0, "messages": []})

    async def test_rejected_request_diagnostics(self):
        for body in ({"Messages": []}, {"Messages": None}, {"messages": []}, {}, [1]):
            data = await self.rejection(422, json.dumps(body).encode())
            info = data["request"]
            self.assertEqual(info["body"], body)
            self.assertEqual(info["query"], {k: str(v) for k, v in QUERY.items()})
            self.assertTrue(info["issues"][0]["msg"])
            self.assertFalse(info["truncated"])
        with patch.dict(QUERY, {"api_key": "do-not-store"}):
            data = await self.rejection(422, b'{"Extra":{"accessToken":"hidden-value","Flag":false},"Messages":[]}')
            self.assertFalse(data["request"]["body"]["Extra"]["Flag"])
            self.assertNotIn("do-not-store", str(data))
            self.assertNotIn("hidden-value", str(data))
            self.assertEqual(data["request"]["issues"][0]["loc"], ["body", "Messages"])

    async def test_request_limits_and_duplicate_parameters(self):
        from app.rejection_context import RequestCapture
        from starlette.datastructures import QueryParams
        capture = RequestCapture(QueryParams("apt_id=123456789&apt_id=002"))
        self.assertEqual(capture.diagnostic()["query"]["apt_id"], ["123456789", "002"])
        body = {"Messages": [], "Extra": "x " * 50000}
        data = await self.rejection(422, json.dumps(body).encode())
        self.assertTrue(data["request"]["truncated"])
        self.assertEqual(data["request"]["body"]["Messages"], [])
        self.assertLess(len(data["request"]["body"]["Extra"]), 17000)
        data = await self.rejection(422, b'{"Messages":[],"Messages":null}')
        self.assertEqual(data["request"]["preview"].count('"Messages"'), 2)
        data = await self.rejection(422, b'')
        self.assertEqual(data["request"]["bytes"], 0)

    async def test_rejection_unavailable_and_oversize(self):
        data = await self.rejection(422, b'{"Messages":[{"text":"sensitive')
        self.assertIsNone(data["submission"])
        self.assertNotIn("sensitive", str(data))
        self.assertIn('"Messages"', data["request"]["preview"])
        data = await self.rejection(413, b'{"Messages":[]}', size=BODY_LIMITS["Chatbot_CreateReply"] + 1)
        self.assertIsNone(data["submission"])
        self.assertIsNone(data["request"])
        data = await self.rejection(401, b'{"Messages":[]}', key="wrong")
        self.assertIsNone(data["submission"])
        self.assertNotIn("apt_id", data)
        self.assertIsNone(data["request"])

    async def test_rejection_photo_limit_after_decoding(self):
        from app import operations
        await post(UNITS, [json.dumps([UNIT]).encode()], f"Bearer {TOKEN}")
        data = {"Messages": [{"message_id": "m", "sender": "G", "text": "No snapshot",
                              "photos_base64": ["QUJD"]}]}
        with patch("app.reply_manager.MAX_TOTAL_PHOTO_BYTES", 1):
            async with app.router.lifespan_context(app):
                result = await self.rejection(413, json.dumps(data).encode())
        self.assertIsNone(result["submission"])
        with operations.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM rejected_context").fetchone()[0], 0)

    def test_rejection_event_cap_and_expired_detail(self):
        from fastapi import HTTPException
        from app import operations, rejection_context
        fields = rejection_context.project([{"sender": "H", "text": "Example"}])
        with patch.object(operations, "MAX_EVENTS", 1):
            operations.record_event("API", "Chatbot_CreateReply", 422, True, submitted=fields)
            operations.record_event("API", "Chatbot_CreateReply", 422, True, submitted=fields)
        with operations.connection() as db:
            ids = db.execute("SELECT event_id FROM rejected_context").fetchall()
            self.assertEqual(len(ids), 1)
            db.execute("UPDATE events SET at=0")
        with self.assertRaises(HTTPException) as expired:
            operations.rejected_request(ids[0][0])
        self.assertEqual(expired.exception.status_code, 404)

    async def test_rejection_photos_and_redaction(self):
        from app import operations
        raw = BytesIO()
        Image.new("RGB", (240, 200), "blue").save(raw, format="PNG")
        photo = base64.b64encode(raw.getvalue()).decode()
        messages = [
            dict(message_id="a", sender="H", text='Photo <a href="https://test.invalid/a?sig=private-url">view</a>',
                 photos_base64=[photo, "invalid-image"], password="not-retained"),
            dict(message_id="b", sender="H", text="Hello\nAuthorization: Bearer secret-value\npassword: private-pass\n" + TOKEN),
        ]
        data = await self.rejection(422, json.dumps({"Messages": messages, "api_key": "unknown-extra"}).encode())
        sizes = data["request"]["body"]["Messages"][0]["photos_base64"]
        self.assertIn(str(len(photo)), sizes[0])
        first, last = data["submission"]["messages"]
        self.assertEqual(first["photo_count"], 2)
        self.assertEqual(len(first["previews"]), 1)
        with Image.open(BytesIO(base64.b64decode(first["previews"][0]))) as small:
            self.assertEqual(small.format, "JPEG")
            self.assertLessEqual(max(small.size), 160)
        self.assertIn("Hello", last["text"])
        with operations.connection() as db:
            saved = str(db.execute("SELECT * FROM events").fetchall()) + str(db.execute("SELECT * FROM rejected_context").fetchall())
        for secret in (photo, TOKEN, "test.invalid", "private-url", "secret-value", "private-pass",
                       "not-retained", "unknown-extra", "invalid-image"):
            self.assertNotIn(secret, saved)

    def test_history_explains_legacy_and_evicted_snapshots(self):
        from app import operations, rejection_context
        with operations.connection() as db:
            db.execute("""INSERT INTO events(id,at,kind,operation,status,failed,detail)
                         VALUES(26,unixepoch(),'API','Chatbot_CreateReply',422,1,
                         'Última mensagem tem de ser do hóspede')""")
        old = json.loads(operations.rejected_request(26).body)
        self.assertIsNone(old["submission"])
        self.assertIn("não inclui uma cópia", old["history_note"])
        projected = rejection_context.project([{"sender": "H", "text": "Test", "photo_base64": "bad"}])
        with patch.object(rejection_context, "thumbnail", side_effect=RuntimeError):
            operations.record_event("API", "Chatbot_CreateReply", 422, True, submitted=projected)
        new = json.loads(operations.rejected_request(27).body)
        self.assertEqual(new["submission"]["messages"][0]["text"], "Test")
        with operations.connection() as db:
            db.execute("DELETE FROM rejected_context WHERE event_id=27")
        self.assertIn("armazenamento", json.loads(operations.rejected_request(27).body)["history_note"])

    def test_rejection_storage_bounds_and_expiry(self):
        from app import operations, rejection_context as context
        projected = context.project([{"sender": "H", "text": "last"}] * (context.MAX_MESSAGES + 2))
        snapshot = context.snapshot(projected)
        self.assertLessEqual(len(snapshot), context.MAX_SNAPSHOT)
        self.assertEqual(json.loads(snapshot)["messages"][-1]["index"], context.MAX_MESSAGES + 1)
        with patch.object(context, "MAX_STORAGE", len(snapshot)):
            for _ in range(2):
                operations.record_event("API", "Chatbot_CreateReply", 422, True, submitted=projected)
        with operations.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM rejected_context").fetchone()[0], 1)
            db.execute("UPDATE events SET at=0")
        operations.prune_events()
        with operations.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM rejected_context").fetchone()[0], 0)

    def test_terminal_failures_and_rejections(self):
        from app import operations
        from app.reply_database import ReplyStore
        from types import SimpleNamespace
        from uuid import uuid4

        store = ReplyStore()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(reply_jobs=SimpleNamespace(store=store))))
        jobs = [str(uuid4()) for _ in range(4)]
        for idx, job in enumerate(jobs):
            store.insert(job, job, "{}", "{}", True)
            store.claim_generation()
            store.finish_generation(job, "failed" if idx == 0 else "completed", "{}")
            store.finish_callback_attempt(job, 1, 120 if idx == 3 else None)
            operations.record_event("Callback", "delivery", 500, True, "retry", job)
        operations.record_event("Resposta", "generation", 503, True, "unavailable", jobs[0])
        operations.record_event("Callback", "delivery", 502, True, "final", jobs[1])
        operations.record_event("Callback", "delivery", 204, False, "success", jobs[2])
        for operation in ("Health", "SetLodgingUnits", "chatbot_GetReply", "Chatbot_CreateReply"):
            operations.record_event("API", operation, 500, True, "error")
        data = json.loads(operations.conversations(request, failures=True).body)
        self.assertEqual(data["summary"], {"generated": 3, "delivered": 1, "failed": 3})
        self.assertEqual(len(data["items"]), 3)
        rows = {item["status"]: item for item in data["items"]}
        self.assertEqual(rows["rejected"]["http_status"], 500)
        self.assertEqual(rows["failed"]["reply_id"], jobs[0])
        self.assertEqual(rows["completed"]["delivery"], "failed")
        self.assertIn("final", rows["completed"]["reason"])
        for _ in range(31):
            operations.record_event("API", "Chatbot_CreateReply", 422, True, "missing")
        first = json.loads(operations.conversations(request, failures=True).body)
        last = json.loads(operations.conversations(request, offset=first["next_offset"], failures=True).body)
        self.assertEqual(len(first["items"]), 30)
        self.assertEqual(len(last["items"]), 4)
        self.assertIsNone(last["next_offset"])
        with operations.connection() as db:
            db.execute("UPDATE events SET at=0 WHERE kind='API'")
        self.assertEqual(json.loads(operations.conversations(request).body)["summary"]["failed"], 2)

    def test_dashboard_upgrade_preserves_existing_rows(self):
        from app import operations
        from app.reply_database import ReplyStore
        from time import time
        from uuid import uuid4

        job = str(uuid4())
        store = ReplyStore()
        store.insert(job, job, "{}", "{}", False, conversation="[]")
        operations.record_event("API", "Chatbot_CreateReply", 422, True, "legacy")
        with store.connect() as db:
            db.execute("ALTER TABLE reply_jobs DROP COLUMN labels")
        with operations.connection() as db:
            db.execute("ALTER TABLE events DROP COLUMN labels")
        upgraded = ReplyStore()
        self.assertEqual(upgraded.get_conversation(job)[2], "[]")
        self.assertIsNone(upgraded.get_conversation(job)[-1])
        event = json.loads(operations.events().body)["events"][0]
        self.assertEqual(event["detail"], "legacy")
        self.assertNotIn("guest_name", event)
        with upgraded.connect() as db:
            db.execute("UPDATE reply_jobs SET labels=?, created_at=0", ('{"guest_name":"Expired"}',))
            upgraded.prune(db, time())
            self.assertIsNone(db.execute("SELECT labels FROM reply_jobs").fetchone()[0])

    def test_signed_dashboard_fallback(self):
        from app import dashboard_assets as assets
        from app.operations import dashboard
        from tools import dashboard as publisher
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(publisher, "KEY", folder / "test.key"))
        self.enterContext(patch.object(assets, "OVERRIDE", folder / assets.OVERRIDE.name))
        key = publisher.signing_key(create=True)
        public = base64.b64encode(key.public_key().public_bytes_raw()).decode()
        self.enterContext(patch.dict(os.environ, GUESTPILOT_DASHBOARD_PUBLIC_KEY=public,
                                     GUESTPILOT_DASHBOARD_TOKEN="x" * 40))
        self.assertEqual(assets.dashboard_html()[1], "bundled")
        with patch("builtins.print"):
            publisher.publish(folder, key)
        signed = assets.OVERRIDE.read_bytes()
        response = dashboard()
        self.assertEqual(response.headers["X-GuestPilot-Dashboard"], "signed")
        self.assertNotIn(b"__NONCE__", response.body)
        self.assertEqual(dashboard(True).headers["X-GuestPilot-Dashboard"], "bundled")
        for content in [signed + b"bad", b"", b"x" * (assets.MAX_HTML + 65)]:
            assets.OVERRIDE.write_bytes(content)
            self.assertEqual(assets.dashboard_html()[1], "bundled")
        assets.OVERRIDE.unlink()
        (folder / "other").write_bytes(signed)
        assets.OVERRIDE.symlink_to(folder / "other")
        self.assertEqual(assets.dashboard_html()[1], "bundled")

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
            description = operation["description"]
            self.assertIn("1 non-whitespace character or a photo", description)
            self.assertEqual(description.count("<details>"), 2)
            for section in ("Reservation", "Messages", "Photos", "Request limits", "Errors"):
                self.assertIn(f"**{section}**", description)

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
