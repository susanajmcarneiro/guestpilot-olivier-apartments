"""SQLite storage for reply requests, results and callback retry state."""

from contextlib import contextmanager
from time import time

from fastapi import HTTPException

from app.pms_database import database, database_path

RETENTION_SECONDS = 7 * 24 * 60 * 60
MAX_ACTIVE_JOBS = 8


class ReplyStore:
    def __init__(self):
        self.path = database_path()
        with database(self.path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS reply_jobs (
                    id TEXT PRIMARY KEY NOT NULL,
                    fingerprint TEXT UNIQUE NOT NULL,
                    created_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    result TEXT NOT NULL,
                    generation_input TEXT,
                    finished_at REAL,
                    callback_due REAL,
                    callback_attempts INTEGER NOT NULL DEFAULT 0
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS reply_jobs_finished_at ON reply_jobs(finished_at)")

    @contextmanager
    def connect(self):
        with database(self.path) as db:
            db.execute("PRAGMA secure_delete = ON")
            yield db

    @staticmethod
    def prune(db, now):
        db.execute("DELETE FROM reply_jobs WHERE finished_at <= ?", (now - RETENTION_SECONDS,))

    def cleanup(self):
        with self.connect() as db:
            self.prune(db, time())

    def get(self, *, job_id=None, fingerprint=None):
        with self.connect() as db:
            return db.execute(
                """SELECT status, result FROM reply_jobs
                   WHERE (id = ? OR fingerprint = ?) AND (finished_at IS NULL OR finished_at > ?)""",
                (job_id, fingerprint, time() - RETENTION_SECONDS),
            ).fetchone()

    def insert(self, job_id, fingerprint, result, generation_input, callback_enabled):
        now = time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.prune(db, now)
            existing = db.execute("SELECT status, result FROM reply_jobs WHERE fingerprint = ?",
                                  (fingerprint,)).fetchone()
            if existing:
                return existing

            active, = db.execute("SELECT count(*) FROM reply_jobs WHERE finished_at IS NULL").fetchone()
            if active >= MAX_ACTIVE_JOBS:
                raise HTTPException(429, "Reply service is busy. Try again shortly.",
                                    headers={"Retry-After": "5"})
            db.execute(
                """INSERT INTO reply_jobs (id, fingerprint, created_at, result, generation_input, callback_due)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (job_id, fingerprint, now, result, generation_input, now if callback_enabled else None),
            )
            return "queued", result

    def claim_generation(self):
        # The dispatcher holds the process lock and has no other generation
        # task running. A running row therefore belongs to an interrupted job.
        with self.connect() as db:
            row = db.execute(
                """SELECT id, result, generation_input FROM reply_jobs
                   WHERE status IN ('queued', 'running')
                   ORDER BY status = 'running' DESC, created_at, id LIMIT 1"""
            ).fetchone()
            if row:
                db.execute("UPDATE reply_jobs SET status = 'running' WHERE id = ?", (row[0],))
            return row

    def finish_generation(self, job_id, status, result):
        now = time()
        with self.connect() as db:
            db.execute(
                """UPDATE reply_jobs
                   SET status = ?, result = ?, generation_input = NULL, finished_at = ?,
                       callback_due = CASE WHEN callback_due IS NOT NULL THEN ? END
                   WHERE id = ? AND status = 'running'""",
                (status, result, now, now, job_id),
            )

    def due_callbacks(self):
        now = time()
        with self.connect() as db:
            return db.execute(
                """SELECT id, result, callback_attempts FROM reply_jobs
                   WHERE callback_due <= ? AND finished_at > ?
                   ORDER BY callback_due, created_at, id""",
                (now, now - RETENTION_SECONDS),
            ).fetchall()

    def finish_callback_attempt(self, job_id, attempt, delay):
        due = None if delay is None else time() + delay
        with self.connect() as db:
            db.execute("UPDATE reply_jobs SET callback_attempts = ?, callback_due = ? WHERE id = ?",
                       (attempt, due, job_id))
