import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

from .report import report_signature, validate_report

log = logging.getLogger("shaking_poster")


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY,
                    eid TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    report TEXT NOT NULL,
                    state TEXT NOT NULL,
                    next_attempt REAL NOT NULL DEFAULT 0,
                    error TEXT,
                    post_id TEXT,
                    snapshot_signature TEXT,
                    created REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(state, next_attempt, id);
                CREATE TABLE IF NOT EXISTS published (
                    eid TEXT PRIMARY KEY, signature TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS replies (
                    job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
                    url TEXT NOT NULL,
                    post_id TEXT,
                    state TEXT NOT NULL,
                    reply_id TEXT,
                    error TEXT
                );
            """)
            reply_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(replies)").fetchall()
            }
            if "text" not in reply_columns:
                db.execute("ALTER TABLE replies ADD COLUMN text TEXT")

    def recover(self) -> None:
        with self.connect() as db:
            # A crash while contacting X must never automatically create a duplicate.
            posts = db.execute(
                "UPDATE jobs SET state='uncertain', error='Restarted during X post creation; inspect X before resolving' WHERE state='posting'"
            ).rowcount
            jobs = db.execute("UPDATE jobs SET state='pending' WHERE state='processing'").rowcount
            replies = db.execute(
                "UPDATE replies SET state='uncertain', error='Restarted during X reply creation; inspect X before resolving' WHERE state='replying'"
            ).rowcount
            uncertain_jobs = db.execute(
                "SELECT COUNT(*) FROM jobs WHERE state='uncertain'"
            ).fetchone()[0]
            uncertain_replies = db.execute(
                "SELECT COUNT(*) FROM replies WHERE state='uncertain'"
            ).fetchone()[0]
        log.log(
            logging.WARNING if uncertain_jobs or uncertain_replies else logging.INFO,
            "queue_recovery requeued_jobs=%s interrupted_posts=%s interrupted_replies=%s "
            "uncertain_jobs=%s uncertain_replies=%s",
            jobs,
            posts,
            replies,
            uncertain_jobs,
            uncertain_replies,
        )

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def state_counts(self) -> dict[str, dict[str, int]]:
        with self.connect() as db:
            return {
                "jobs": dict(db.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state")),
                "replies": dict(db.execute("SELECT state, COUNT(*) FROM replies GROUP BY state")),
            }

    def unresolved_error(self) -> str | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT error FROM jobs WHERE error IS NOT NULL "
                "AND state IN ('pending','processing','posting','uncertain') "
                "ORDER BY next_attempt DESC LIMIT 1"
            ).fetchone()
            if row is None:
                row = db.execute("SELECT error FROM replies WHERE state='uncertain'").fetchone()
            return row["error"] if row else None

    def enqueue(self, report: dict[str, Any]) -> bool:
        eid = validate_report(report)
        signature = report_signature(report)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute(
                "SELECT id, signature FROM jobs WHERE eid=? ORDER BY id DESC LIMIT 1", (eid,)
            ).fetchone()
            if last and last["signature"] == signature:
                added = False
                job_id = last["id"]
                superseded = 0
            else:
                superseded = db.execute(
                    "UPDATE jobs SET state='superseded' WHERE eid=? AND state='pending'", (eid,)
                ).rowcount
                cursor = db.execute(
                    "INSERT INTO jobs(eid,signature,report,state,created) VALUES(?,?,?,'pending',?)",
                    (
                        eid,
                        signature,
                        json.dumps(report, ensure_ascii=False, allow_nan=False),
                        time.time(),
                    ),
                )
                added = True
                job_id = cursor.lastrowid
        log.info(
            "report_%s event_id=%s job_id=%s superseded_jobs=%s",
            "queued" if added else "duplicate",
            eid,
            job_id,
            superseded,
        )
        return added

    def claim(self) -> dict[str, Any] | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute(
                "SELECT * FROM jobs WHERE state='pending' AND next_attempt<=? "
                "AND NOT EXISTS (SELECT 1 FROM jobs u WHERE u.eid=jobs.eid AND u.state='uncertain') "
                "ORDER BY id LIMIT 1",
                (time.time(),),
            ).fetchone()
            if job:
                db.execute("UPDATE jobs SET state='processing' WHERE id=?", (job["id"],))
            return dict(job) if job else None

    def superseded(self, job: dict[str, Any]) -> bool:
        with self.connect() as db:
            newer = db.execute(
                "SELECT 1 FROM jobs WHERE eid=? AND id>? LIMIT 1", (job["eid"], job["id"])
            ).fetchone()
            if newer:
                db.execute("UPDATE jobs SET state='superseded' WHERE id=?", (job["id"],))
            return bool(newer)

    def is_published(self, eid: str, signature: str) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT signature FROM published WHERE eid=?", (eid,)).fetchone()
            return bool(row and row["signature"] == signature)

    def set_state(
        self,
        job_id: int,
        state: str,
        error: str | None = None,
        delay: float = 0,
        post_id: str | None = None,
    ) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE jobs SET state=?, error=?, next_attempt=?, post_id=? WHERE id=?",
                (state, error, time.time() + delay, post_id, job_id),
            )

    def mark_posting(
        self,
        job: dict[str, Any],
        signature: str,
        reply_url: str,
        reply_text: str | None = None,
    ) -> bool:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            newer = db.execute(
                "SELECT 1 FROM jobs WHERE eid=? AND id>? LIMIT 1", (job["eid"], job["id"])
            ).fetchone()
            if newer:
                db.execute("UPDATE jobs SET state='superseded' WHERE id=?", (job["id"],))
                return False
            db.execute(
                "UPDATE jobs SET state='posting', snapshot_signature=? WHERE id=?",
                (signature, job["id"]),
            )
            db.execute(
                "INSERT INTO replies(job_id,url,text,state) VALUES(?, ?, ?, 'waiting') "
                "ON CONFLICT(job_id) DO UPDATE SET url=excluded.url, text=excluded.text, "
                "state='waiting', post_id=NULL, reply_id=NULL, error=NULL",
                (job["id"], reply_url, reply_text),
            )
            return True

    def complete(self, job: dict[str, Any], signature: str, post_id: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE jobs SET state='done', post_id=?, error=NULL WHERE id=?",
                (post_id, job["id"]),
            )
            db.execute(
                "INSERT INTO published(eid,signature) VALUES(?,?) ON CONFLICT(eid) DO UPDATE SET signature=excluded.signature",
                (job["eid"], signature),
            )
            db.execute(
                "UPDATE replies SET state='pending', post_id=?, error=NULL WHERE job_id=? AND state='waiting'",
                (post_id, job["id"]),
            )

    def claim_reply(self) -> dict[str, Any] | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            reply = db.execute(
                "SELECT replies.*, jobs.eid AS eid FROM replies JOIN jobs ON jobs.id=replies.job_id "
                "WHERE replies.state='pending' AND jobs.state='done' ORDER BY replies.job_id LIMIT 1"
            ).fetchone()
            if reply:
                db.execute("UPDATE replies SET state='replying' WHERE job_id=?", (reply["job_id"],))
            return dict(reply) if reply else None

    def finish_reply(self, job_id: int, reply_id: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE replies SET state='done', reply_id=?, error=NULL WHERE job_id=?",
                (reply_id, job_id),
            )

    def uncertain_reply(self, job_id: int, error: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE replies SET state='uncertain', error=? WHERE job_id=?", (error, job_id)
            )

    def resolve_reply(self, job_id: int, posted_id: str | None = None) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            reply = db.execute("SELECT state FROM replies WHERE job_id=?", (job_id,)).fetchone()
            if not reply or reply["state"] != "uncertain":
                raise ValueError("Reply must be uncertain")
            if posted_id:
                db.execute(
                    "UPDATE replies SET state='done', reply_id=?, error=NULL WHERE job_id=?",
                    (posted_id, job_id),
                )
            else:
                db.execute(
                    "UPDATE replies SET state='pending', error=NULL WHERE job_id=?", (job_id,)
                )

    def resolve(self, job_id: int, posted_id: str | None = None) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job or job["state"] not in ("uncertain", "previewed"):
                raise ValueError("Job must be uncertain or previewed")
            if posted_id:
                if job["state"] != "uncertain" or not job["snapshot_signature"]:
                    raise ValueError("Only uncertain posts can be marked as posted")
                db.execute(
                    "UPDATE jobs SET state='done', post_id=?, error=NULL WHERE id=?",
                    (posted_id, job_id),
                )
                db.execute(
                    "INSERT INTO published(eid,signature) VALUES(?,?) ON CONFLICT(eid) DO UPDATE SET signature=excluded.signature",
                    (job["eid"], job["snapshot_signature"]),
                )
                db.execute(
                    "UPDATE replies SET state='pending', post_id=?, error=NULL WHERE job_id=? AND state='waiting'",
                    (posted_id, job_id),
                )
            else:
                db.execute(
                    "UPDATE jobs SET state='pending', next_attempt=0, error=NULL WHERE id=?",
                    (job_id,),
                )
