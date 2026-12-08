"""Shared access to imported PMS booking and lodging-unit facts."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import HTTPException


def database_path():
    return Path(os.getenv("PMS_INBOX_DB") or Path(__file__).with_name("pms_inbox.sqlite3")).resolve()


@contextmanager
def database(path=None):
    path = path or database_path()
    try:
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS units(id TEXT PRIMARY KEY, facts TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS bookings(id TEXT PRIMARY KEY, facts TEXT NOT NULL)")
            yield db
    except sqlite3.Error as exc:
        raise HTTPException(503, "Base de dados indisponível.") from exc


def load_imported_booking(booking_id):
    with database() as db:
        row = db.execute("SELECT facts FROM bookings WHERE id=?", (str(booking_id),)).fetchone()
        if row is None:
            raise HTTPException(404, "Reserva por carregar.")
        booking = json.loads(row[0])
        row = db.execute("SELECT facts FROM units WHERE id=?", (booking["apt_id"],)).fetchone()
        if row is None:
            raise HTTPException(404, f"Unidade por carregar: {booking['apt_id']}")
        unit = {"timezone": "Europe/Lisbon", **json.loads(row[0])}
    return booking, unit
