import base64
import json
import io
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import requests
from fastapi.testclient import TestClient
from PIL import Image

import reply_generator
from app import create_reply, reply_requests
from app.ha_start import configure
from app.integration_api import app
from app.pms_inbox import database
from app import reply_store

API = "/api/v1"
CREATE = API + "/Chatbot_CreateReply"
POLL = API + "/chatbot_GetReply/"
UNITS = API + "/SetLodgingUnits"
BOOKINGS = API + "/SetBookings"
HEADERS = {"Authorization": "Bearer test-api-credential"}
BOOKING = {"apt_id": "A", "arrival": "2027-01-02", "departure": "2027-01-04"}


def payload(text="Hello"):
    return {"conversation_id": "c1", "booking_id": 1, "booking": BOOKING,
            "Messages": [{"message_id": 2, "sender": "G", "text": text}]}


def poll(client, job_id):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        response = client.get(POLL + job_id)
        response.raise_for_status()
        result = response.json()
        if result["status"] in {"completed", "failed"}:
            return result
        time.sleep(0.01)
    raise AssertionError("Reply was not ready in time")


def job_row(job_id):
    with database() as db:
        return db.execute(
            "SELECT status, callback_due, callback_attempts, generation_input FROM reply_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()


def wait_until(predicate):
    deadline = time.monotonic() + 5
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Condition was not reached")
        time.sleep(0.01)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "APP_TOKEN": "test-api-credential", "PMS_CALLBACK_URL": "", "PMS_CALLBACK_TOKEN": "",
            "GOOGLE_APPLICATION_CREDENTIALS": "", "PMS_INBOX_DB": str(Path(folder) / "pms.sqlite3"),
        }))

    def test_callback_startup(self):
        for url, token, enabled, warns in (
            ("", "", False, False),
            ("https://pms.example/replies", "", False, True),
            ("", "test-callback", False, True),
            ("http://pms.example/replies", "test-callback", False, True),
            ("https://pms.example:65536/replies", "test-callback", False, True),
            ("https://pms.example/replies", "private token", False, True),
            ("https://pms.example/replies", "test-callback", True, False),
        ):
            with self.subTest(url=url, enabled=enabled), patch.dict(os.environ, {
                "PMS_CALLBACK_URL": url, "PMS_CALLBACK_TOKEN": token,
            }), patch.object(reply_requests.logger, "warning") as warning:
                with TestClient(app) as client:
                    self.assertEqual(client.get("/health").json(), {"status": "ok"})
                    self.assertEqual(app.state.reply_jobs.callback is not None, enabled)
                self.assertEqual(warning.called, warns)
                if warns:
                    self.assertIn("Polling remains available", str(warning.call_args))
                    self.assertNotIn(url or "unused", str(warning.call_args))
                    self.assertNotIn(token or "unused", str(warning.call_args))

    def test_invalid_home_assistant_callback_option(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ):
            data = Path(folder)
            (data / "options.json").write_text(
                '{"pms_callback_url": "https://pms.example/replies", "pms_callback_token": 123}'
            )
            with self.assertLogs("app.ha_start", level="WARNING") as logs:
                configure(data=data, config=data / "config")
            self.assertNotIn("123", str(logs.output))
            with TestClient(app) as client:
                self.assertEqual(client.get("/health").status_code, 200)
                self.assertIsNone(app.state.reply_jobs.callback)

    def test_snapshot_replacement_and_clear(self):
        with TestClient(app, headers=HEADERS) as client:
            self.assertEqual(client.post(API + "/SetLodgingUnit", json=[]).status_code, 404)
            self.assertEqual(client.post(UNITS, json={"apartments": {
                "A": {"Address": "First street"}, "B": {},
            }}).json(), {"processed": 2})
            self.assertEqual(client.post(UNITS, json=[{"PropertyCode": "A"}]).json(), {"processed": 1})
            rows = [{"booking_id": i, "guests": [{}], **BOOKING} for i in [1, 2]]
            self.assertEqual(client.post(BOOKINGS, json=rows).json(), {"processed": 2})
            self.assertEqual(client.post(BOOKINGS, json=rows[:1]).json(), {"processed": 1})
            self.assertEqual(client.post(BOOKINGS, json=rows[:1] * 2).status_code, 422)
            with database() as db:
                self.assertEqual(db.execute("SELECT id FROM units").fetchall(), [("A",)])
                self.assertEqual(db.execute("SELECT id FROM bookings").fetchall(), [("1",)])
            for endpoint in [UNITS, BOOKINGS]:
                self.assertEqual(client.post(endpoint, json=[]).json(), {"processed": 0})
            with database() as db:
                self.assertEqual(db.execute("SELECT id FROM units").fetchall(), [])
                self.assertEqual(db.execute("SELECT id FROM bookings").fetchall(), [])

    def test_polling_text_photo_and_language_guard(self):
        image = io.BytesIO()
        Image.new("RGB", (20, 20)).save(image, format="PNG")
        image_paths = []
        replies = {"Hello": "Hello!", "Olá": "Olá!", "Hola": "¡Hola!", "Bonjour": "Hello!"}

        def codex(context, instructions, **options):
            self.assertIn(reply_generator.REPLY_LANGUAGE_RULES, instructions)
            if "guest_texts" in context:
                expected = replies[context["guest_texts"][-1]]
                return "PASS" if context["reply"] == expected else "FAIL"
            for path in options.get("photo") or ():
                with Image.open(path) as prepared:
                    self.assertEqual(prepared.format, "JPEG")
                image_paths.append(path)
            guest_text = context["messages"][0]["body"]
            return replies[guest_text]

        with patch.object(reply_generator, "run_codex", side_effect=codex), \
             patch.object(create_reply, "collect_appliance_context", return_value=None), \
             patch.object(create_reply, "find_apartment_facts", return_value=None), \
             patch.object(create_reply, "find_passages", return_value=[]), \
             TestClient(app, headers=HEADERS) as client:
            for text in replies:
                with self.subTest(text=text):
                    data = payload(text)
                    if text == "Hola":
                        data["Messages"].append({"message_id": 3, "sender": "G",
                                                 "photo_base64": base64.b64encode(image.getvalue()).decode()})
                    submitted = client.post(CREATE, json=[data])
                    self.assertEqual(submitted.status_code, 202)
                    self.assertEqual(submitted.json()["status"], "queued")
                    result = poll(client, submitted.json()["job_id"])
                    self.assertEqual(result["status"], "completed")
                    self.assertEqual(result["reply"], {"sender": "H", "text": replies[text]})
            with patch.object(create_reply, "generate_reply", return_value="Bonjour!"):
                rejected = payload("Bonjour")
                rejected["Messages"][0]["message_id"] = 44
                submitted = client.post(CREATE, json=rejected)
                self.assertEqual(poll(client, submitted.json()["job_id"])["error_code"], 502)
        self.assertEqual(len(image_paths), 1)
        self.assertFalse(image_paths[0].exists())

    def test_callback_retry_and_polling(self):
        def response(status):
            reply = requests.Response()
            reply.status_code = status
            reply._content_consumed = True
            return reply

        for case, (outcomes, attempts) in enumerate([
            ([requests.ConnectionError(), response(503), response(204)], 3),
            ([response(400)], 1),
            ([RuntimeError("unexpected client failure")], 1),
        ]):
            with self.subTest(attempts=attempts), patch.dict(os.environ, {
                "PMS_CALLBACK_URL": "https://pms.example/replies", "PMS_CALLBACK_TOKEN": "test-callback",
            }), patch.object(reply_requests, "CALLBACK_RETRY_DELAYS", (0, 0)), \
                 patch.object(reply_requests, "build_reply", return_value=create_reply.ReplyResponse(
                     reply="Hello!", staff_note="An internal note")), \
                 patch.object(requests.Session, "post", side_effect=outcomes) as post, \
                 TestClient(app, headers=HEADERS) as client:
                job_id = client.post(CREATE, json=payload(f"Hello {case}")).json()["job_id"]
                result = poll(client, job_id)
                deadline = time.monotonic() + 3
                while job_row(job_id)[1] is not None:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                self.assertEqual(post.call_count, attempts)
                for call in post.call_args_list:
                    self.assertEqual(call.kwargs["json"], result)
                    self.assertEqual(call.kwargs["headers"], {"Authorization": "Bearer test-callback"})
                    self.assertFalse(call.kwargs["allow_redirects"])

    def test_openapi_contract(self):
        with TestClient(app) as client:
            original = client.get("/openapi.json").json()
            document = client.get("/openapi-3.0.json").json()
        self.assertEqual(original["openapi"], "3.1.0")
        self.assertEqual(document["openapi"], "3.0.3")
        self.assertEqual(document["info"]["version"], "1.0.5")
        self.assertEqual(document["servers"], [{"url": "https://olivierapts.tail217ce1.ts.net"}])
        self.assertEqual(set(document["paths"]), {"/health", UNITS, BOOKINGS, CREATE, POLL + "{job_id}"})
        paths = document["paths"]
        self.assertEqual(paths[POLL + "{job_id}"]["get"]["parameters"][0]["schema"]["format"], "uuid")
        for path, operation in [(UNITS, "post"), (BOOKINGS, "post"), (CREATE, "post"),
                                (POLL + "{job_id}", "get")]:
            self.assertEqual(paths[path][operation]["security"], [{"HTTPBearer": []}])
        schemas = document["components"]["schemas"]
        reply = schemas["JobResult"]["properties"]["reply"]
        self.assertEqual(reply["type"], "object")
        self.assertTrue(reply["nullable"])
        self.assertEqual(reply["properties"]["sender"]["enum"], ["H"])
        self.assertEqual(len(schemas["JobResult"]["properties"]["booking_id"]["anyOf"]), 2)
        self.assertIn("const", original["components"]["schemas"]["ReplyMessage"]["properties"]["sender"])

    def test_shutdown_interrupts_callback_backoff(self):
        attempted = Event()

        def unavailable(*args, **kwargs):
            attempted.set()
            raise requests.ConnectionError()

        with patch.dict(os.environ, {"PMS_CALLBACK_URL": "https://pms.example/replies",
                                     "PMS_CALLBACK_TOKEN": "test-callback"}), \
             patch.object(reply_requests, "CALLBACK_RETRY_DELAYS", (30,)), \
             patch.object(reply_requests, "build_reply", return_value=create_reply.ReplyResponse(
                 reply="Hello!", staff_note="")), \
             patch.object(requests.Session, "post", side_effect=unavailable) as post:
            with TestClient(app, headers=HEADERS) as client:
                self.assertEqual(client.post(CREATE, json=payload()).status_code, 202)
                self.assertTrue(attempted.wait(3))
                started = time.monotonic()
            self.assertLess(time.monotonic() - started, 3)
            self.assertEqual(post.call_count, 1)

    def test_worker_stops_subprocess(self):
        with TemporaryDirectory() as folder, TestClient(app, headers=HEADERS) as client:
            ready = Path(folder) / "child"
            command = [sys.executable, "-c",
                       "import os, pathlib, sys, time; "
                       "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)",
                       str(ready)]

            def generate(*args, **kwargs):
                reply_generator.run_codex_process(command, timeout=30, stdout=subprocess.PIPE)

            with patch.object(reply_requests, "build_reply", side_effect=generate):
                self.assertEqual(client.post(CREATE, json=payload()).status_code, 202)
                deadline = time.monotonic() + 3
                while not ready.exists() or not ready.read_text():
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                pid = int(ready.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


    def test_concurrent_submission_returns_one_durable_job(self):
        with patch.object(reply_requests, "build_reply", return_value=create_reply.ReplyResponse(
                reply="Hello!", staff_note="")) as generate, TestClient(app, headers=HEADERS) as client:
            with ThreadPoolExecutor(max_workers=8) as clients:
                responses = list(clients.map(lambda _: client.post(CREATE, json=payload()), range(8)))
            self.assertTrue(all(response.status_code == 202 for response in responses))
            ids = {response.json()["job_id"] for response in responses}
            self.assertEqual(len(ids), 1)
            job_id = ids.pop()
            result = poll(client, job_id)
            self.assertEqual(generate.call_count, 1)
            self.assertIsNone(job_row(job_id)[3])
        with TestClient(app, headers=HEADERS) as restarted:
            self.assertEqual(restarted.get(POLL + job_id).json(), result)
            self.assertEqual(restarted.post(CREATE, json=[payload()]).json(), result)

    def test_recovers_running_and_queued_jobs_after_process_death(self):
        image = io.BytesIO()
        Image.new("RGB", (20, 20)).save(image, format="PNG")
        interrupted = payload("Please check the panel")
        queued = payload("Another question")
        interrupted["Messages"][0]["photo_base64"] = base64.b64encode(image.getvalue()).decode()
        with TemporaryDirectory() as folder:
            ready = Path(folder) / "ready"
            command = """
import json, sys, time
from pathlib import Path
from fastapi.testclient import TestClient
from app import reply_requests
from app.integration_api import app

def blocked(*args, **kwargs):
    started.touch()
    time.sleep(60)

ready = Path(sys.argv[1])
started = ready.with_suffix(".started")
reply_requests.build_reply = blocked
with TestClient(app, headers={"Authorization": "Bearer test-api-credential"}) as client:
    jobs = [client.post("/api/v1/Chatbot_CreateReply", json=data).json()["job_id"]
            for data in json.loads(sys.argv[2])]
    while not started.exists():
        time.sleep(0.01)
    ready.write_text(json.dumps(jobs))
    time.sleep(60)
"""
            with subprocess.Popen([sys.executable, "-c", command, str(ready), json.dumps([interrupted, queued])],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
                try:
                    wait_until(lambda: ready.exists() or process.poll() is not None)
                    if not ready.exists():
                        self.fail(process.communicate()[1].decode())
                    wait_until(lambda: bool(ready.read_text()))
                    running_id, queued_id = json.loads(ready.read_text())
                    self.assertEqual(job_row(running_id)[0], "running")
                    self.assertEqual(job_row(queued_id)[0], "queued")
                    # A second dispatcher must leave the live owner's jobs alone.
                    with patch.object(reply_requests, "build_reply") as duplicate, TestClient(app):
                        self.assertEqual(job_row(running_id)[0], "running")
                        duplicate.assert_not_called()
                finally:
                    process.kill()
                    process.wait(timeout=5)

            photos = []

            def generate(request, *, booking, photos_by_message):
                for path in photos_by_message.values():
                    with Image.open(path) as restored:
                        self.assertEqual(restored.format, "JPEG")
                    photos.append(path)
                return create_reply.ReplyResponse(reply=request.messages[0].text, staff_note="")

            with patch.object(reply_requests, "build_reply", side_effect=generate) as build, \
                 TestClient(app, headers=HEADERS) as restarted:
                self.assertEqual(poll(restarted, running_id)["reply"]["text"], "Please check the panel")
                self.assertEqual(poll(restarted, queued_id)["reply"]["text"], "Another question")
                self.assertEqual(build.call_count, 2)
            self.assertEqual(len(photos), 1)
            self.assertFalse(photos[0].exists())

    def test_pending_callback_resumes_after_restart_and_is_recorded(self):
        settings = {"PMS_CALLBACK_URL": "https://pms.example/replies", "PMS_CALLBACK_TOKEN": "test-callback"}
        with patch.dict(os.environ, settings), patch.object(reply_requests, "CALLBACK_RETRY_DELAYS", (30,)), \
             patch.object(reply_requests, "build_reply", return_value=create_reply.ReplyResponse(
                 reply="Hello!", staff_note="")), \
             patch.object(requests.Session, "post", side_effect=requests.ConnectionError()) as first:
            with TestClient(app, headers=HEADERS) as client:
                job_id = client.post(CREATE, json=payload()).json()["job_id"]
                result = poll(client, job_id)
                wait_until(lambda: job_row(job_id)[2] == 1)
                self.assertGreater(job_row(job_id)[1], time.time())
            self.assertEqual(first.call_count, 1)

        # Polling still works with callbacks disabled, without losing the outbox entry.
        with TestClient(app, headers=HEADERS) as disabled:
            self.assertEqual(disabled.get(POLL + job_id).json(), result)
            self.assertEqual(job_row(job_id)[2], 1)
            self.assertIsNotNone(job_row(job_id)[1])

        with database() as db:
            db.execute("UPDATE reply_jobs SET callback_due = ? WHERE id = ?", (time.time(), job_id))
        # Simulate the receiver saving the callback before the sender records
        # its outcome. Killing the worker must leave that delivery recoverable.
        with TemporaryDirectory() as folder:
            receipt = Path(folder) / "receipt.json"
            command = """
import json, sys, time
from pathlib import Path
import requests
from app.reply_requests import ReplyJobs

def receive(*args, **kwargs):
    receipt = Path(sys.argv[1])
    temporary = receipt.with_suffix(".tmp")
    temporary.write_text(json.dumps(kwargs["json"]))
    temporary.replace(receipt)
    time.sleep(60)

requests.Session.post = receive
queue = ReplyJobs()
time.sleep(60)
"""
            with subprocess.Popen([sys.executable, "-c", command, str(receipt)],
                                  env={**os.environ, **settings}) as process:
                try:
                    wait_until(receipt.exists)
                    self.assertEqual(json.loads(receipt.read_text()), result)
                finally:
                    process.kill()
                    process.wait(timeout=5)
            self.assertEqual(job_row(job_id)[2], 1)
            self.assertIsNotNone(job_row(job_id)[1])

        delivered = requests.Response()
        delivered.status_code = 204
        delivered._content_consumed = True
        with patch.dict(os.environ, settings), patch.object(requests.Session, "post", return_value=delivered) as post:
            with TestClient(app, headers=HEADERS) as restarted:
                wait_until(lambda: job_row(job_id)[1] is None)
                self.assertEqual(job_row(job_id)[2], 2)
                self.assertEqual(post.call_args.kwargs["json"], result)
            with TestClient(app, headers=HEADERS) as restarted_again:
                self.assertEqual(restarted_again.get(POLL + job_id).json(), result)
            self.assertEqual(post.call_count, 1)

    def test_seven_day_retention_preserves_unfinished_jobs(self):
        def generate(request, **kwargs):
            if request.messages[0].text == "Failed":
                raise reply_requests.HTTPException(502, "Generation failed")
            return create_reply.ReplyResponse(reply="Hello!", staff_note="")

        with patch.object(reply_requests, "CLEANUP_INTERVAL", 0), \
             patch.object(reply_requests, "build_reply", side_effect=generate), \
             TestClient(app, headers=HEADERS) as client:
            completed_id = client.post(CREATE, json=payload()).json()["job_id"]
            completed = poll(client, completed_id)
            failed_id = client.post(CREATE, json=payload("Failed")).json()["job_id"]
            failed = poll(client, failed_id)
            self.assertEqual(failed["status"], "failed")
            self.assertIsNone(job_row(completed_id)[3])
            self.assertIsNone(job_row(failed_id)[3])

            now = time.time()
            age = 7 * 24 * 60 * 60
            store = app.state.reply_jobs.store
            with patch.object(store, "claim_generation", return_value=None), \
                 patch.object(reply_store, "time", return_value=now):
                queued_id = client.post(CREATE, json=payload("Queued")).json()["job_id"]
                running_id = client.post(CREATE, json=payload("Running")).json()["job_id"]
                with database() as db:
                    db.execute("UPDATE reply_jobs SET finished_at = ?, callback_due = ? WHERE id IN (?, ?)",
                               (now - age + 1, now, completed_id, failed_id))
                    db.execute("UPDATE reply_jobs SET created_at = ? WHERE id IN (?, ?)",
                               (now - age - 1, queued_id, running_id))
                    db.execute("UPDATE reply_jobs SET status = 'running' WHERE id = ?", (running_id,))
                self.assertEqual(client.get(POLL + completed_id).json(), completed)
                self.assertEqual(client.get(POLL + failed_id).json(), failed)
                self.assertEqual(client.post(CREATE, json=payload()).json(), completed)
                self.assertEqual(client.post(CREATE, json=payload("Failed")).json(), failed)
                self.assertEqual({row[0] for row in store.due_callbacks()}, {completed_id, failed_id})

                with patch.object(reply_store, "time", return_value=now + 1):
                    wait_until(lambda: job_row(completed_id) is None and job_row(failed_id) is None)
                    self.assertEqual(client.get(POLL + completed_id).status_code, 404)
                    self.assertEqual(client.get(POLL + failed_id).status_code, 404)
                    self.assertEqual(client.get(POLL + queued_id).json()["status"], "queued")
                    self.assertEqual(client.get(POLL + running_id).json()["status"], "running")
                    self.assertNotEqual(client.post(CREATE, json=payload()).json()["job_id"], completed_id)
