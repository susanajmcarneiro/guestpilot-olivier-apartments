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
        "method": "POST", "scheme": "https", "path": path, "root_path": "",
        "query_string": urlencode(QUERY if path == REPLY else {}).encode(),
        "server": ("test.invalid", 443), "client": ("127.0.0.1", 12345), "headers": headers, "state": {},
    }, receive, send)
    return responses[0]["status"], calls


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
