"""SQLite storage for reply requests, results and callback retry state."""

import json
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
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS reply_jobs (
                    id TEXT PRIMARY KEY NOT NULL,
                    fingerprint TEXT UNIQUE NOT NULL,
                    created_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    result TEXT NOT NULL,
                    generation_input TEXT,
                    conversation TEXT,
                    finished_at REAL,
                    callback_due REAL,
                    callback_attempts INTEGER NOT NULL DEFAULT 0
                )
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(reply_jobs)")}
            if "labels" not in columns:
                db.execute("ALTER TABLE reply_jobs ADD COLUMN labels TEXT")
            if "conversation" not in columns:
                db.execute("ALTER TABLE reply_jobs ADD COLUMN conversation TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS reply_jobs_finished_at ON reply_jobs(finished_at)")

    @contextmanager
    def connect(self):
        with database(self.path) as db:
            db.execute("PRAGMA secure_delete = ON")
            yield db

    @staticmethod
    def prune(db, now):
        cutoff = now - RETENTION_SECONDS
        db.execute("DELETE FROM reply_jobs WHERE finished_at <= ?", (cutoff,))
        db.execute("""UPDATE reply_jobs SET conversation = NULL, labels = NULL
                      WHERE finished_at IS NULL AND created_at <= ? AND conversation IS NOT NULL""", (cutoff,))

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

    def list_conversations(self, cutoff, offset, limit, callback_outcomes, failures, rejections):
        period = """
            WITH period AS (
                SELECT jobs.id, jobs.status, jobs.created_at, jobs.finished_at, callback.value AS delivered,
                       CASE WHEN jobs.status = 'failed' OR
                           (callback.value = 0 AND jobs.callback_due IS NULL)
                           THEN 1 ELSE 0 END AS failed
                FROM reply_jobs AS jobs
                LEFT JOIN json_each(?) AS callback ON callback.key = jobs.id
                WHERE COALESCE(jobs.finished_at, jobs.created_at) > ?
            )
        """
        parameters = (json.dumps(callback_outcomes), cutoff)
        with self.connect() as db:
            generated, delivered, failed = db.execute(period + """
                SELECT count(*) FILTER (WHERE status = 'completed'),
                       count(*) FILTER (WHERE status = 'completed' AND delivered = 1),
                       count(*) FILTER (WHERE failed = 1)
                FROM period
            """, parameters).fetchone()
            rows = db.execute(period + """
                , timeline AS (
                    SELECT id, COALESCE(finished_at, created_at) AS at, 0 AS rejected
                    FROM period WHERE failed = 1 OR ? = 0
                    UNION ALL
                    SELECT key, value, 1 FROM json_each(?)
                ), page AS (
                    SELECT * FROM timeline ORDER BY at DESC, rejected, id LIMIT ? OFFSET ?
                )
                SELECT page.id, j.status, j.created_at, delivered, j.callback_due, j.finished_at,
                       result ->> 'conversation_id', result ->> 'reply_to_message_id',
                       (SELECT message.value FROM json_each(conversation) AS message
                        WHERE message.value ->> 'sender' = 'G'
                          AND message.value ->> 'message_id' = CAST(j.result ->> 'reply_to_message_id' AS TEXT)
                        LIMIT 1), labels, page.rejected
                FROM page LEFT JOIN period ON page.rejected = 0 AND period.id = page.id
                LEFT JOIN reply_jobs AS j ON j.id = period.id
                ORDER BY page.at DESC, page.rejected, page.id
            """, (*parameters, failures, json.dumps(rejections), limit, offset)).fetchall()
        return rows, {"generated": generated, "delivered": delivered, "failed": failed}

    def get_conversation(self, reply_id):
        cutoff = time() - RETENTION_SECONDS
        with self.connect() as db:
            return db.execute(
                """SELECT status, result, conversation, callback_due, finished_at, created_at, labels FROM reply_jobs
                   WHERE id = ? AND COALESCE(finished_at, created_at) > ?""",
                (reply_id, cutoff),
            ).fetchone()

    def insert(self, job_id, fingerprint, result, generation_input, callback_enabled, *, conversation=None, labels=None):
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
                """INSERT INTO reply_jobs (id, fingerprint, created_at, result, generation_input, callback_due, conversation, labels)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (job_id, fingerprint, now, result, generation_input, now if callback_enabled else None, conversation,
                 json.dumps(labels) if labels else None),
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
