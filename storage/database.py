import json
import logging
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from typing import Iterable, Iterator

from utility.time_utils import utc_now_iso

SLOW_WRITE_SECONDS = 0.2


LABEL_PRINT_JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS label_print_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL UNIQUE,
    gateway_record_id TEXT NOT NULL,
    serial_no TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN (
        'PENDING', 'PRINTING', 'SUBMITTED', 'PRINTED', 'FAILED', 'NEEDS_REVIEW'
    )),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    printed_at TEXT,
    submitted_at TEXT,
    next_retry_at TEXT,
    auto_print INTEGER NOT NULL DEFAULT 1 CHECK(auto_print IN (0, 1))
)
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=10.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=FULL")
    con.execute("PRAGMA busy_timeout=10000")
    con.execute("PRAGMA foreign_keys=ON")
    return con


@contextmanager
def _timed_write(db_path: Path, operation: str, context: str) -> Iterator[sqlite3.Connection]:
    """Keep timings outside SQLite and log only slow transactions, including failures."""
    phases = {"open": monotonic()}
    try:
        with closing(connect(db_path)) as con:
            try:
                phases["begin"] = monotonic()
                con.execute("BEGIN IMMEDIATE")
                phases["work"] = monotonic()
                yield con
                phases["commit"] = monotonic()
                con.commit()
            except BaseException:
                phases["rollback"] = monotonic()
                con.rollback()
                raise
            finally:
                phases["close"] = monotonic()
    finally:
        end = monotonic()
        total = end - phases["open"]
        if total >= SLOW_WRITE_SECONDS:
            ends = [*phases.values(), end][1:]
            durations = " ".join(
                f"{name}Ms={round((stop - start) * 1000)}"
                for (name, start), stop in zip(phases.items(), ends)
            )
            logging.warning("gateway_sqlite_slow operation=%s %s totalMs=%d %s",
                            operation, context, round(total * 1000), durations)


def _column_exists(con: sqlite3.Connection, table: str, column: str) -> bool:
    return any(
        row["name"] == column
        for row in con.execute(f"PRAGMA table_info({table})").fetchall()
    )


def init_db(db_path: Path) -> None:
    con = connect(db_path)
    try:
        con.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                unique_key TEXT NOT NULL UNIQUE,
                record_id TEXT NOT NULL,
                source TEXT,
                at TEXT NOT NULL,
                payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK(status IN ('PENDING', 'SENT', 'QUARANTINED')),
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                last_attempt_at TEXT,
                next_retry_at TEXT,
                lease_token TEXT,
                lease_expires_at TEXT,
                created_at TEXT NOT NULL,
                sent_at TEXT
            );

            CREATE TABLE IF NOT EXISTS capture_state (
                source TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                record_id TEXT NOT NULL,
                unique_key TEXT NOT NULL,
                captured_at TEXT NOT NULL,
                acknowledged_at TEXT
            );

            CREATE TABLE IF NOT EXISTS kv (
                k TEXT PRIMARY KEY,
                v TEXT
            );

            {LABEL_PRINT_JOBS_SCHEMA};
            """
        )

        migrations = {
            "source": "ALTER TABLE records ADD COLUMN source TEXT",
            "last_attempt_at": "ALTER TABLE records ADD COLUMN last_attempt_at TEXT",
            "next_retry_at": "ALTER TABLE records ADD COLUMN next_retry_at TEXT",
            "lease_token": "ALTER TABLE records ADD COLUMN lease_token TEXT",
            "lease_expires_at": "ALTER TABLE records ADD COLUMN lease_expires_at TEXT",
        }
        for column, statement in migrations.items():
            if not _column_exists(con, "records", column):
                con.execute(statement)

        # Historical queue versions legitimately reused record_id values.
        # A short-lived v2 schema referenced that non-unique legacy column from
        # capture_state. Rebuild only the handshake table without the invalid
        # foreign key, preserving any active capture identity.
        if con.execute("PRAGMA foreign_key_list(capture_state)").fetchall():
            con.executescript(
                """
                ALTER TABLE capture_state RENAME TO capture_state_with_legacy_fk;

                CREATE TABLE capture_state (
                    source TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    unique_key TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    acknowledged_at TEXT
                );

                INSERT INTO capture_state (
                    source, fingerprint, record_id, unique_key,
                    captured_at, acknowledged_at
                )
                SELECT
                    source, fingerprint, record_id, unique_key,
                    captured_at, acknowledged_at
                FROM capture_state_with_legacy_fk;

                DROP TABLE capture_state_with_legacy_fk;
                """
            )

        # Older versions used FAILED for ordinary network failures.
        con.execute(
            """
            UPDATE records
            SET status='PENDING', next_retry_at=NULL
            WHERE status='FAILED'
            """
        )
        con.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_records_delivery
            ON records(status, next_retry_at, lease_expires_at, created_at);

            CREATE INDEX IF NOT EXISTS idx_records_created
            ON records(created_at);

            DROP INDEX IF EXISTS idx_records_record_id_unique;

            CREATE UNIQUE INDEX IF NOT EXISTS idx_records_source_record_id_unique
            ON records(source, record_id)
            WHERE source IS NOT NULL;

            CREATE INDEX IF NOT EXISTS idx_label_print_jobs_status
            ON label_print_jobs(status, created_at);
            """
        )
        con.commit()
    finally:
        con.close()


def _assign_packing_group(con: sqlite3.Connection, gateway_id: str, record: dict) -> None:
    """Assign consecutive Scale 1 Blankets inside the same commit as the roll."""
    key = "scale1_open_packing_group"
    row = con.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
    previous = json.loads(row["v"]) if row else None
    sequence = record["eventSequence"]
    if previous and previous["sequence"] + 1 != sequence:
        logging.warning("gateway_packing_sequence_gap groupId=%s previousSequence=%s currentSequence=%s",
                        previous["groupId"], previous["sequence"], sequence)
    if "packingTypeCode" in record:
        # The HMI's woven bags and boxes each represent an outer pack.
        selection_field = "packingTypeCode"
        groupable = record[selection_field] in (2, 3, 4, 5)
    else:
        selection_field = "packingChoiceCode"
        groupable = record.get(selection_field, 0) > 0
    capacity = record.get("unitsPerPack", 0)
    if record["productCode"] != 1 or record["status"] != 1 or not groupable or capacity <= 0:
        if previous:
            con.execute("DELETE FROM kv WHERE k=?", (key,))
        return

    setup = {field: record.get(field) for field in (
        "productCode", "temperature", "density", "sizeCode", "dimensions",
        "batchNo", selection_field, "unitsPerPack",
    )}
    setup["gatewayId"] = gateway_id
    group_id = record["recordId"]
    member = 1
    if previous and previous["setup"] == setup and previous["sequence"] + 1 == sequence:
        group_id = previous["groupId"]
        member = previous["member"] + 1
    record.update(packingGroupId=group_id, packingMemberNo=member)
    if member == capacity:
        con.execute("DELETE FROM kv WHERE k=?", (key,))
    else:
        state = {"setup": setup, "sequence": sequence, "groupId": group_id, "member": member}
        con.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?, ?)", (key, json.dumps(state)))


def persist_capture(
    db_path: Path,
    *,
    source: str,
    fingerprint: str,
    gateway_id: str,
    record: dict,
) -> tuple[bool, sqlite3.Row]:
    """
    Atomically persist one PLC event and its active handshake identity.

    When the same ready flag is reread after an ACK/network/process failure,
    return the already committed row instead of creating another product.
    """
    with _timed_write(db_path, "capture", f"source={source}") as con:
        active = con.execute(
            "SELECT * FROM capture_state WHERE source=?",
            (source,),
        ).fetchone()
        if active:
            if active["fingerprint"] != fingerprint:
                raise RuntimeError(
                    f"PLC snapshot changed while {source} remained READY; "
                    "refusing to acknowledge an ambiguous product"
                )
            row = con.execute(
                "SELECT * FROM records WHERE unique_key=?",
                (active["unique_key"],),
            ).fetchone()
            if not row:
                raise RuntimeError(
                    f"Capture state for {source} references a missing queue row"
                )
            return False, row

        if source == "scale-1":
            _assign_packing_group(con, gateway_id, record)
        record_id = record["recordId"]
        captured_at = record["at"]
        unique_key = f"{gateway_id}:{source}:{record_id}"
        inserted = con.execute(
            """
            INSERT INTO records (
                unique_key, record_id, source, at, payload, status,
                attempts, created_at
            ) VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?)
            """,
            (
                unique_key,
                record_id,
                source,
                captured_at,
                json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                utc_now_iso(),
            ),
        )
        con.execute(
            """
            INSERT INTO capture_state (
                source, fingerprint, record_id, unique_key, captured_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (source, fingerprint, record_id, unique_key, captured_at),
        )
        # A record_id alone is neither indexed nor unique in historical queues.
        row = con.execute(
            "SELECT * FROM records WHERE id=?", (inserted.lastrowid,)
        ).fetchone()
        return True, row


def mark_capture_acknowledged(db_path: Path, source: str) -> None:
    con = connect(db_path)
    try:
        con.execute(
            "UPDATE capture_state SET acknowledged_at=? WHERE source=?",
            (utc_now_iso(), source),
        )
        con.commit()
    finally:
        con.close()


def clear_capture_state(db_path: Path, source: str) -> None:
    with closing(connect(db_path)) as db:
        clear_idle_source(db, source)


def clear_idle_source(db: sqlite3.Connection, source: str) -> None:
    # Check the committed identity on every IDLE poll, including immediately
    # after a restart. Most polls can finish without taking the writer lock.
    active = db.execute(
        "SELECT unique_key FROM capture_state WHERE source=?", (source,)
    ).fetchone()
    if active:
        with db:
            db.execute("DELETE FROM capture_state WHERE source=? AND unique_key=?",
                       (source, active["unique_key"]))


def count_new_pending(db_path: Path) -> int:
    con = connect(db_path)
    try:
        row = con.execute(
            """
            SELECT COUNT(*) AS c
            FROM records
            WHERE status='PENDING'
              AND next_retry_at IS NULL
              AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
            """,
            (utc_now_iso(),),
        ).fetchone()
        return int(row["c"])
    finally:
        con.close()


def oldest_new_pending_created_at(db_path: Path) -> str | None:
    con = connect(db_path)
    try:
        row = con.execute(
            """
            SELECT created_at
            FROM records
            WHERE status='PENDING'
              AND next_retry_at IS NULL
            ORDER BY created_at
            LIMIT 1
            """
        ).fetchone()
        return row["created_at"] if row else None
    finally:
        con.close()


def has_due_retry(db_path: Path) -> bool:
    now = utc_now_iso()
    con = connect(db_path)
    try:
        return con.execute(
            """
            SELECT 1
            FROM records
            WHERE status='PENDING'
              AND next_retry_at IS NOT NULL
              AND next_retry_at <= ?
              AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
            LIMIT 1
            """,
            (now, now),
        ).fetchone() is not None
    finally:
        con.close()


_ELIGIBLE_PENDING = """
    status='PENDING'
    AND (next_retry_at IS NULL OR next_retry_at <= ?)
    AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
"""


def has_eligible_pending(db_path: Path) -> bool:
    now = utc_now_iso()
    with closing(connect(db_path)) as con:
        return con.execute(
            f"SELECT 1 FROM records WHERE {_ELIGIBLE_PENDING} LIMIT 1", (now, now)
        ).fetchone() is not None


def claim_eligible_pending(
    db_path: Path,
    *,
    limit: int,
    lease_seconds: int,
) -> tuple[str | None, list[sqlite3.Row]]:
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat(timespec="seconds")
    lease_token = str(uuid.uuid4())
    lease_expires = (now + timedelta(seconds=lease_seconds)).isoformat(
        timespec="seconds"
    )
    with _timed_write(db_path, "sender_claim", f"limit={limit}") as con:
        rows = con.execute(
            f"""
            SELECT *
            FROM records
            WHERE {_ELIGIBLE_PENDING}
            ORDER BY created_at, id
            LIMIT ?
            """,
            (now_iso, now_iso, int(limit)),
        ).fetchall()
        if not rows:
            return None, []
        ids = [int(row["id"]) for row in rows]
        placeholders = ",".join("?" for _ in ids)
        con.execute(
            f"""
            UPDATE records
            SET lease_token=?, lease_expires_at=?
            WHERE id IN ({placeholders})
            """,
            (lease_token, lease_expires, *ids),
        )
        claimed = con.execute(
            f"SELECT * FROM records WHERE id IN ({placeholders}) ORDER BY id",
            ids,
        ).fetchall()
        return lease_token, claimed


def mark_rows_sent(
    db_path: Path,
    row_ids: Iterable[int],
    *,
    lease_token: str,
) -> int:
    ids = [int(value) for value in row_ids]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    now = utc_now_iso()
    con = connect(db_path)
    try:
        cur = con.execute(
            f"""
            UPDATE records
            SET status='SENT', sent_at=?, last_attempt_at=?,
                last_error=NULL, next_retry_at=NULL,
                lease_token=NULL, lease_expires_at=NULL
            WHERE id IN ({placeholders}) AND lease_token=?
            """,
            (now, now, *ids, lease_token),
        )
        con.commit()
        return int(cur.rowcount or 0)
    finally:
        con.close()


def schedule_rows_retry(
    db_path: Path,
    updates: Iterable[tuple[int, int, str]],
    *,
    error: str,
    lease_token: str,
) -> int:
    values = list(updates)
    if not values:
        return 0
    now = utc_now_iso()
    safe_error = str(error or "delivery failed")[:1000]
    con = connect(db_path)
    try:
        con.executemany(
            """
            UPDATE records
            SET attempts=?, last_error=?, last_attempt_at=?,
                next_retry_at=?, sent_at=NULL,
                lease_token=NULL, lease_expires_at=NULL
            WHERE id=? AND status='PENDING' AND lease_token=?
            """,
            [
                (attempts, safe_error, now, retry_at, row_id, lease_token)
                for row_id, attempts, retry_at in values
            ],
        )
        con.commit()
        return int(con.total_changes)
    finally:
        con.close()


def quarantine_rows(
    db_path: Path,
    row_ids: Iterable[int],
    *,
    error: str,
    lease_token: str,
) -> int:
    ids = [int(value) for value in row_ids]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    con = connect(db_path)
    try:
        cur = con.execute(
            f"""
            UPDATE records
            SET status='QUARANTINED', last_error=?, last_attempt_at=?,
                lease_token=NULL, lease_expires_at=NULL
            WHERE id IN ({placeholders}) AND lease_token=?
            """,
            (str(error)[:1000], utc_now_iso(), *ids, lease_token),
        )
        con.commit()
        return int(cur.rowcount or 0)
    finally:
        con.close()


def release_lease(db_path: Path, lease_token: str) -> None:
    con = connect(db_path)
    try:
        con.execute(
            """
            UPDATE records
            SET lease_token=NULL, lease_expires_at=NULL
            WHERE lease_token=? AND status='PENDING'
            """,
            (lease_token,),
        )
        con.commit()
    finally:
        con.close()


def kv_get(db_path: Path, key: str) -> str | None:
    con = connect(db_path)
    try:
        row = con.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row else None
    finally:
        con.close()


def kv_set(db_path: Path, key: str, value: str) -> None:
    con = connect(db_path)
    try:
        con.execute(
            """
            INSERT INTO kv(k, v) VALUES(?, ?)
            ON CONFLICT(k) DO UPDATE SET v=excluded.v
            """,
            (key, value),
        )
        con.commit()
    finally:
        con.close()


def enqueue_label_print_jobs(db_path: Path, jobs: Iterable[dict]) -> list[str]:
    """Durably queue new label jobs, ignoring an already known identical job."""
    queued: list[str] = []
    prepared = []
    for job in jobs:
        job_id = str(job.get("jobId") or "")
        data = job.get("data") if isinstance(job.get("data"), dict) else {}
        gateway_record_id = str(data.get("gatewayRecordId") or "")
        serial_no = str(data.get("serialNo") or "")
        if not job_id or not gateway_record_id or not serial_no:
            raise ValueError("Label job identity is incomplete")
        payload = json.dumps(job, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        prepared.append((job_id, gateway_record_id, serial_no, payload))
    if not prepared:
        return []

    with _timed_write(db_path, "label_enqueue", f"recordId={prepared[0][1]}") as con:
        for job_id, gateway_record_id, serial_no, payload in prepared:
            existing = con.execute(
                "SELECT payload FROM label_print_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if existing:
                if existing["payload"] != payload:
                    raise RuntimeError(
                        f"Label job {job_id} was received with conflicting data"
                    )
                continue

            con.execute(
                """
                INSERT INTO label_print_jobs (
                    job_id, gateway_record_id, serial_no, payload, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (job_id, gateway_record_id, serial_no, payload, utc_now_iso()),
            )
            queued.append(job_id)
        return queued


def prune_sent(db_path: Path, retention_days: int) -> int:
    if retention_days <= 0:
        return 0
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=retention_days)
    ).isoformat(timespec="seconds")
    con = connect(db_path)
    try:
        cur = con.execute(
            """DELETE FROM records WHERE status='SENT' AND sent_at < ?
               AND unique_key NOT IN (SELECT unique_key FROM capture_state)""",
            (cutoff,),
        )
        con.commit()
        return int(cur.rowcount or 0)
    finally:
        con.close()
