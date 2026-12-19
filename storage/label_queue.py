"""Persistent print dispatch state for the gateway's SQLite label queue."""

import sqlite3

from storage.database import LABEL_PRINT_JOBS_SCHEMA
from utility.time_utils import utc_now_iso


def prepare_print_queue(db: sqlite3.Connection) -> None:
    """Upgrade the old queue and hold labels that predate automatic printing."""
    db.execute("BEGIN IMMEDIATE")
    with db:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(label_print_jobs)")}
        if columns and "auto_print" not in columns:
            # SQLite cannot modify the old status CHECK in place. Preserve job IDs,
            # payloads and history in the same transaction as the schema change.
            db.execute("ALTER TABLE label_print_jobs RENAME TO label_print_jobs_legacy")
            db.execute(LABEL_PRINT_JOBS_SCHEMA)
            db.execute("""
                INSERT INTO label_print_jobs (
                    id, job_id, gateway_record_id, serial_no, payload, status,
                    attempts, last_error, created_at, printed_at
                )
                SELECT id, job_id, gateway_record_id, serial_no, payload, status,
                       attempts, last_error, created_at, printed_at
                FROM label_print_jobs_legacy
            """)
            db.execute("DROP TABLE label_print_jobs_legacy")
        else:
            db.execute(LABEL_PRINT_JOBS_SCHEMA)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_label_print_jobs_ready
            ON label_print_jobs(id) WHERE status='PENDING' AND auto_print=1
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_label_print_jobs_status
            ON label_print_jobs(status, created_at)
        """)
        first_start = db.execute(
            "INSERT OR IGNORE INTO kv(k, v) VALUES('auto_print_started_at', ?)",
            (utc_now_iso(),),
        ).rowcount == 1
        if first_start:
            db.execute("UPDATE label_print_jobs SET auto_print=0 WHERE status='PENDING'")

        # The USB write may have completed before the process stopped. Require
        # an operator check before another physical label is sent.
        db.execute("""
            UPDATE label_print_jobs
            SET status='NEEDS_REVIEW', last_error='Service stopped during a print attempt'
            WHERE status='PRINTING'
        """)


def claim_print_job(db: sqlite3.Connection) -> sqlite3.Row | None:
    now = utc_now_iso()
    # Keep empty polls read-only. Recheck eligibility in the UPDATE so
    # competing claims and operator changes cannot send a stale candidate.
    eligible = """
        status='PENDING' AND auto_print=1
        AND (next_retry_at IS NULL OR next_retry_at<=?)
    """
    candidate = db.execute(
        f"SELECT id FROM label_print_jobs WHERE {eligible} ORDER BY id LIMIT 1", (now,)
    ).fetchone()
    if candidate is None:
        return None
    with db:
        rows = db.execute(f"""
            UPDATE label_print_jobs
            SET status='PRINTING', attempts=attempts+1, next_retry_at=NULL
            WHERE id=? AND {eligible}
            RETURNING id, job_id, gateway_record_id, payload, attempts
        """, (candidate["id"], now)).fetchall()
    return rows[0] if rows else None


def finish_print_attempt(
    db: sqlite3.Connection,
    row_id: int,
    status: str,
    *,
    error: str | None = None,
    retry_at: str | None = None,
) -> None:
    with db:
        db.execute("""
            UPDATE label_print_jobs
            SET status=?, last_error=?, next_retry_at=?, submitted_at=?
            WHERE id=? AND status='PRINTING'
        """, (status, error, retry_at, utc_now_iso() if status == "SUBMITTED" else None, row_id))


def resolve_print_job(db: sqlite3.Connection, job_id: str, *, printed: bool) -> bool:
    with db:
        if printed:
            changed = db.execute("""
                UPDATE label_print_jobs
                SET status='PRINTED', printed_at=?, last_error=NULL
                WHERE job_id=? AND status IN ('SUBMITTED', 'NEEDS_REVIEW')
            """, (utc_now_iso(), job_id)).rowcount
        else:
            changed = db.execute("""
                UPDATE label_print_jobs
                SET status='PENDING', auto_print=1, next_retry_at=NULL,
                    submitted_at=NULL, last_error=NULL
                WHERE job_id=? AND (
                    status IN ('FAILED', 'SUBMITTED', 'NEEDS_REVIEW') OR status='PENDING'
                )
            """, (job_id,)).rowcount
    return changed == 1
