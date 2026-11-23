import argparse
import json
import sqlite3
from contextlib import closing
from datetime import date


import argparse
import json
import sqlite3
from contextlib import closing
from datetime import date


# Edit the examples here. The demo rebuilds its in-memory database on each run.
APARTMENTS = {
    "APT-01": {
        "apt_address": "12 Example Lane, Lisbon (fictional)",
        "timezone": "Europe/Lisbon",
        "checkin_from": "15:00",
        "checkout_by": "11:00",
        "luggage_storage_info": "You can leave your luggage at Lisbon Central Station.",
        "parking": "One reserved space in the courtyard, marked 1.",
        "airco_instructions": "Use the remote on the living room shelf. Press and hold the power button for 3 seconds to turn it on.",
        "pets_allowed": False,
        "breakfast_info": "Breakfast is not provided.",
        "apt_amenities": {"sheets": True, "towels": True, "shampoo": True,
                      "shower_gel": True, "hair_dryer": True, "iron": True},
        "cot_availability": "Available on request, subject to staff confirmation.",
        "restaurant_recommendation": "Example Garden Bistro (fictional)",
        "wifi_network": "DemoGarden",
        "wifi_password": "garden-demo-only",
        "apt_floor_plan_file": None,
    },
    "APT-02": {
        "apt_address": "8 Example Square, Lisbon (fictional)",
        "timezone": "Europe/Lisbon",
        "checkin_from": "16:00",
        "checkout_by": "10:00",
        "luggage_storage_info": "No storage available before check-in or after checkout.",
        "parking": "There is no on-site parking.",
        "airco_instructions": "Select cool mode on the wall unit.",
        "pets_allowed": False,
        "breakfast_info": "A breakfast basket can be ordered the day before.",
        "apt_amenities": {"sheets": True, "towels": True, "shampoo": False,
                      "shower_gel": True, "hair_dryer": True, "iron": False},
        "cot_availability": "No cot available.",
        "restaurant_recommendation": "",
        "wifi_network": "DemoTerrace",
        "wifi_password": "terrace-demo-only",
        "apt_floor_plan_file": None,
    },
}

# Reservation ID, apartment ID, arrival, departure, guest count, child count, ages.
# Counts come from the booking. Use None for an unknown age.
RESERVATIONS = [
    ("RES-01", "APT-01", "2026-12-01", "2026-12-04", 3, 1, [34, 36, 2]),
    ("RES-02", "APT-02", "2026-12-02", "2026-12-07", 3, 1, [39, 41, None]),
]

CONVERSATIONS = [("CHAT-01", "RES-01"), ("CHAT-02", "RES-02")]

# Sequence numbers preserve the order of messages within each thread.
MESSAGES = [
    ("CHAT-01", 1, "guest", "Our flight lands early. When can we check in?"),
    ("CHAT-01", 2, "staff", "Check-in starts at 15:00."),
    ("CHAT-01", 3, "guest", "Can we leave our bags at noon? Is a cot available?"),
    ("CHAT-02", 1, "guest", "What time is our checkout, and where can we park?"),
]


def load_mock_database(db):
    """Create tables and load fixtures into a fresh SQLite connection."""
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE apartments (id TEXT PRIMARY KEY, facts TEXT NOT NULL);
        CREATE TABLE reservations (
            id TEXT PRIMARY KEY, apt_id TEXT NOT NULL REFERENCES apartments(id),
            arrival TEXT NOT NULL, departure TEXT NOT NULL CHECK (departure > arrival),
            n_guests INTEGER NOT NULL, n_children INTEGER NOT NULL,
            guests_ages TEXT NOT NULL
        );
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY, reservation_id TEXT NOT NULL REFERENCES reservations(id)
        );
        CREATE TABLE messages (
            conversation_id TEXT NOT NULL REFERENCES conversations(id),
            sequence INTEGER NOT NULL, sender TEXT NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY (conversation_id, sequence)
        );
    """)
    with db:
        db.executemany("INSERT INTO apartments VALUES (?, ?)",
                       [(key, json.dumps(facts)) for key, facts in APARTMENTS.items()])
        db.executemany(
            "INSERT INTO reservations VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(*booking_fields, json.dumps(ages)) for *booking_fields, ages in RESERVATIONS],
        )
        db.executemany("INSERT INTO conversations VALUES (?, ?)", CONVERSATIONS)
        db.executemany("INSERT INTO messages VALUES (?, ?, ?, ?)", MESSAGES)


def get_conversation_context(db, conversation_id):
    """Look up the booking and apartment from the thread, then load its messages."""
    row = db.execute("""
        SELECT r.*, a.facts FROM conversations c
        JOIN reservations r ON r.id = c.reservation_id
        JOIN apartments a ON a.id = r.apt_id
        WHERE c.id = ?
    """, (conversation_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown conversation: {conversation_id}")

    reservation = dict(row)
    apartment = json.loads(reservation.pop("facts"))
    arrival = date.fromisoformat(reservation["arrival"])
    departure = date.fromisoformat(reservation["departure"])
    reservation["n_days"] = (departure - arrival).days
    reservation["guests_ages"] = json.loads(reservation["guests_ages"])
    messages = db.execute("""
        SELECT sender, body FROM messages
        WHERE conversation_id = ? ORDER BY sequence
    """, (conversation_id,))
    return {"conversation_id": conversation_id, "apartment": apartment,
            "reservation": reservation, "messages": [dict(m) for m in messages]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("conversation", nargs="?", default="CHAT-01",
                        choices=[chat_id for chat_id, _ in CONVERSATIONS])
