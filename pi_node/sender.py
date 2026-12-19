from datetime import datetime, timedelta, timezone
from time import monotonic

from config import (
    DELIVERY_LEASE_SECONDS,
    NODE_URL,
    SEND_BATCH_SIZE,
    SEND_IF_OLDEST_PENDING_SECONDS,
    SEND_IF_PENDING_AT_LEAST,
    SENDER_RETRY_DELAYS_SEC,
    SENDER_RETRY_MAX_SEC,
    SQLITE_PATH,
)
from pi_node.api_client import post_batch
from storage.database import (
    claim_eligible_pending,
    count_new_pending,
    enqueue_label_print_jobs,
    has_due_retry,
    has_eligible_pending,
    mark_rows_sent,
    oldest_new_pending_created_at,
    quarantine_rows,
    release_lease,
    schedule_rows_retry,
)
from storage.wakeup import notify_queue

_last_wait_state = None


def _log(event: str, **fields) -> None:
    details = " ".join(f"{key}={value}" for key, value in fields.items())
    print(f"{event}{' ' if details else ''}{details}", flush=True)


def _log_wait_state_once(**fields) -> None:
    global _last_wait_state
    state = tuple(sorted(fields.items()))
    if state == _last_wait_state:
        return
    _last_wait_state = state
    _log("gateway_send_waiting", **fields)


def retry_delay_seconds(attempt_number: int) -> int:
    index = max(0, int(attempt_number) - 1)
    if index < len(SENDER_RETRY_DELAYS_SEC):
        return int(SENDER_RETRY_DELAYS_SEC[index])
    return int(SENDER_RETRY_MAX_SEC)


def should_send(db_path=SQLITE_PATH, *, force: bool = False) -> bool:
    if not NODE_URL:
        _log_wait_state_once(reason="node_url_missing", sqlitePath=db_path)
        return False
    if force:
        return True
    if SEND_IF_PENDING_AT_LEAST == 1:
        return has_eligible_pending(db_path)
    if has_due_retry(db_path):
        return True
    pending = count_new_pending(db_path)
    if pending >= SEND_IF_PENDING_AT_LEAST:
        return True
    oldest = oldest_new_pending_created_at(db_path)
    if not oldest:
        return False
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(oldest)
        age_seconds = max(0, int(age.total_seconds()))
        if age_seconds >= SEND_IF_OLDEST_PENDING_SECONDS:
            return True
        _log_wait_state_once(
            reason="below_threshold",
            pending=pending,
            threshold=SEND_IF_PENDING_AT_LEAST,
            oldestAgeSeconds=age_seconds,
            maxAgeSeconds=SEND_IF_OLDEST_PENDING_SECONDS,
        )
        return False
    except ValueError:
        return True


def _retry_updates(rows) -> list[tuple[int, int, str]]:
    now = datetime.now(timezone.utc)
    updates = []
    for row in rows:
        attempts = int(row["attempts"] or 0) + 1
        retry_at = now + timedelta(seconds=retry_delay_seconds(attempts))
        updates.append(
            (int(row["id"]), attempts, retry_at.isoformat(timespec="seconds"))
        )
    return updates


def send_eligible_once(db_path=SQLITE_PATH, *, force: bool = False) -> bool:
    if not should_send(db_path, force=force):
        return False

    lease_token, rows = claim_eligible_pending(
        db_path,
        limit=SEND_BATCH_SIZE,
        lease_seconds=DELIVERY_LEASE_SECONDS,
    )
    if not rows or not lease_token:
        if force:
            _log("gateway_queue_empty", sqlitePath=db_path)
        return False

    by_record_id = {str(row["record_id"]): row for row in rows}
    record_ids = ",".join(by_record_id)
    _log(
        "gateway_send_attempt",
        rows=len(rows),
        recordIds=record_ids,
        sqlitePath=db_path,
    )
    try:
        started_at = monotonic()
        result = post_batch(rows)
        http_ms = round((monotonic() - started_at) * 1000)
        print_queue_started_at = monotonic()
        queued_print_jobs = (
            enqueue_label_print_jobs(db_path, result.print_jobs) if result.print_jobs else []
        )
        if queued_print_jobs:
            _log("gateway_labels_queued", recordIds=record_ids,
                 jobIds=",".join(queued_print_jobs),
                 queueMs=round((monotonic() - print_queue_started_at) * 1000))
            notify_queue(db_path, "printer")
        accepted_rows = [
            int(by_record_id[record_id]["id"])
            for record_id in result.accepted_record_ids
            if record_id in by_record_id
        ]
        if accepted_rows:
            mark_rows_sent(
                db_path,
                accepted_rows,
                lease_token=lease_token,
            )

        quarantined_rows = [
            int(by_record_id[record_id]["id"])
            for record_id in result.rejected
            if record_id in by_record_id
        ]
        if quarantined_rows:
            quarantine_rows(
                db_path,
                quarantined_rows,
                error="; ".join(result.rejected.values()),
                lease_token=lease_token,
            )

        retry_rows = [
            by_record_id[record_id]
            for record_id in result.retryable_record_ids
            if record_id in by_record_id
        ]
        if retry_rows:
            schedule_rows_retry(
                db_path,
                _retry_updates(retry_rows),
                error=result.error or "backend requested retry",
                lease_token=lease_token,
            )

        release_lease(db_path, lease_token)
        _log(
            "gateway_delivery_result",
            recordIds=record_ids,
            httpMs=http_ms,
            accepted=len(accepted_rows),
            retry=len(retry_rows),
            quarantined=len(quarantined_rows),
            printJobs=len(result.print_jobs),
            printJobsQueued=len(queued_print_jobs),
            error=result.error or "none",
        )
        return bool(accepted_rows)
    except Exception as exc:
        schedule_rows_retry(
            db_path,
            _retry_updates(rows),
            error=str(exc),
            lease_token=lease_token,
        )
        _log("gateway_delivery_error", rows=len(rows), error=exc)
        return False
