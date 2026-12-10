"""Synchronise the reply API inventory from Drive, or run one immediate check."""
import asyncio
import fcntl
import logging
import os
import re
import signal
import sqlite3
import sys
from contextlib import asynccontextmanager, closing
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from apartment_spreadsheet import DEFAULT_DB, SCHEMA, download_if_changed, fetch_sources, import_workbook

DRIVE_FILES = "https://www.googleapis.com/drive/v3/files"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
INTERVAL = 86400
log = logging.getLogger("uvicorn.error")


def interval_seconds():
    value = int(os.getenv("PMS_SYNC_INTERVAL_SECONDS", str(INTERVAL)))
    if value <= 0:
        raise ValueError("PMS_SYNC_INTERVAL_SECONDS must be a positive integer")
    return value


def drive_session():
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])
    return AuthorizedSession(credentials, refresh_timeout=30)


def drive_metadata(session, file_id, fields, headers=None):
    with session.get(f"{DRIVE_FILES}/{file_id}", params={"fields": fields},
                     headers=headers, timeout=30) as response:
        response.raise_for_status()
        return response.json()


def sync_sheet(db, session):
    sheet_id = os.environ["PMS_GOOGLE_SHEET_ID"]
    modified_time = drive_metadata(session, sheet_id, "modifiedTime")["modifiedTime"]
    if not isinstance(modified_time, str) or not modified_time:
        raise ValueError("Drive returned no spreadsheet modification time")
    last_sync = db.execute("SELECT modified_time FROM drive_sheet_sync WHERE id=1").fetchone()
    if last_sync == (modified_time,):
        return
    with session.get(f"{DRIVE_FILES}/{sheet_id}/export", params={"mimeType": XLSX},
                     timeout=45) as response:
        response.raise_for_status()
        import_workbook(db, BytesIO(response.content), queue_changes=True,
                        drive_modified_time=modified_time)
    log.info("Apartment inventory updated from Google Sheets.")


def sync_document(session, url, etag, last_modified):
    address = urlsplit(url)
    file_match = re.fullmatch(r"/file/d/([\w-]+)(?:/.*)?", address.path, re.ASCII)
    if address.hostname != "drive.google.com" or not file_match:
        return download_if_changed(url, etag, last_modified)
    if session is None:
        raise RuntimeError("Drive credentials are unavailable")

    file_id = file_match[1]
    resource_key = parse_qs(address.query).get("resourcekey", [""])[0]
    headers = {}
    if re.fullmatch(r"[\w-]+", resource_key, re.ASCII):
        headers["X-Goog-Drive-Resource-Keys"] = f"{file_id}/{resource_key}"
    metadata = drive_metadata(session, file_id, "md5Checksum,version,mimeType", headers)
    revision = "drive:" + (metadata.get("md5Checksum") or metadata["version"])
    if etag == revision:
        return None, None, revision, None
    with session.get(f"{DRIVE_FILES}/{file_id}", params={"alt": "media"},
                     headers=headers, stream=True, timeout=45) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_content(chunk_size=64 * 1024):
            body.extend(chunk)
            if len(body) > 64 * 1024**2:
                raise ValueError("Source exceeds 64 MiB")
    return bytes(body), metadata["mimeType"], revision, None


def sync():
    db_path = Path(os.getenv("PMS_INFO_DB") or DEFAULT_DB).resolve()
    with open(str(db_path) + ".sync.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("Apartment synchronisation is already running.")
            return 0

        with closing(sqlite3.connect(db_path, timeout=30)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            session = None
            sheet_failed = False
            try:
                try:
                    session = drive_session()
                    sync_sheet(db, session)
                except Exception as exc:
                    sheet_failed = True
                    log.error("Google Sheet synchronisation failed (%s).", type(exc).__name__)
                failures = fetch_sources(
                    db, os.getenv("APARTMENT_VISION_MODEL", "qwen3-vl:4b"), refresh=True,
                    revalidate=lambda url, etag, modified: sync_document(session, url, etag, modified),
                )
                return int(sheet_failed or failures > 0)
            finally:
                if session is not None:
                    session.close()


async def monitor(interval):
    while True:
        started = asyncio.get_running_loop().time()
        try:
            process = await asyncio.create_subprocess_exec(sys.executable, __file__, "--sync",
                                                           start_new_session=True)
            try:
                if await process.wait():
                    log.warning("Apartment synchronisation had failures. The next check will retry them.")
            finally:
                if process.returncode is None:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                        await asyncio.wait_for(process.wait(), timeout=2)
                    except ProcessLookupError:
                        pass
                    except TimeoutError:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        await process.wait()
        except OSError:
            log.exception("Could not run apartment synchronisation.")
        await asyncio.sleep(max(0, started + interval - asyncio.get_running_loop().time()))


@asynccontextmanager
async def lifespan(application):
    if not (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or
            getattr(application.state, "enable_drive_sync", False)):
        yield
        return
    task = asyncio.create_task(monitor(interval_seconds()))
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sync", action="store_true", required=True,
                        help="Check Drive and linked documents immediately")
    parser.parse_args()
    sys.exit(sync())
