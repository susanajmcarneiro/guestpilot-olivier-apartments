"""Shared access to imported PMS lodging-unit facts and reply-job storage."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import HTTPException


def database_path():
    return Path(os.getenv("PMS_INBOX_DB") or Path(__file__).with_name("pms_inbox.sqlite3")).resolve()


def restrict_database_file(path, *, create=False):
    flags = os.O_WRONLY | os.O_NOFOLLOW
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        if create:
            raise
        return
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


@contextmanager
def database(path=None):
    path = path or database_path()
    try:
        restrict_database_file(path, create=True)
        for suffix in ("-wal", "-shm", "-journal"):
            restrict_database_file(f"{path}{suffix}")
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS units(id TEXT PRIMARY KEY, facts TEXT NOT NULL)")
            yield db
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "Base de dados indisponível.") from exc


def remove_booking_snapshot():
    with database() as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bookings'").fetchone():
            db.execute("PRAGMA secure_delete = ON")
            db.execute("DROP TABLE IF EXISTS bookings")


def load_lodging_unit(apt_id):
    with database() as db:
        row = db.execute("SELECT facts FROM units WHERE id=?", (apt_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Unidade por carregar.")
    return json.loads(row[0])
