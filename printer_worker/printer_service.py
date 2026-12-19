"""Dispatch SQLite label jobs to the Pi's USB label printer."""

import argparse
import array
import errno
import fcntl
import json
import logging
import os
import signal
import stat
import subprocess
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from config import PRINTER_POLL_SEC, SQLITE_PATH
from printer_worker.preview_label import render_label, valid_gap
from storage.database import connect
from storage.label_queue import (
    claim_print_job,
    finish_print_attempt,
    prepare_print_queue,
    resolve_print_job,
)
from storage.wakeup import listen_for_queue, notify_queue


LOG = logging.getLogger(__name__)
LPGETSTATUS = 0x060B
LP_POUTPA = 0x20
RETRY_SECONDS = (5, 15, 30, 60, 120)


class PrinterUnavailable(Exception):
    """No label bytes were sent. Another attempt is safe."""


def send_label(device: Path, payload: bytes) -> None:
    try:
        fd = os.open(device, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as error:
        raise PrinterUnavailable(str(error)) from error

    try:
        try:
            if not stat.S_ISCHR(os.fstat(fd).st_mode):
                raise PrinterUnavailable(f"{device} is not a printer character device")
            status = array.array("i", [0])
            try:
                fcntl.ioctl(fd, LPGETSTATUS, status)
            except OSError as error:
                if error.errno not in (errno.ENOTTY, errno.EINVAL, errno.EOPNOTSUPP):
                    raise
            if status[0] & LP_POUTPA:
                raise PrinterUnavailable("Printer reports no label stock")
            os.set_blocking(fd, True)
        except OSError as error:
            raise PrinterUnavailable(str(error)) from error

        # Use blocking USB writes so closing the device does not cancel an
        # outstanding transfer. Bound the time spent waiting for the device.
        subprocess.run(
            ["/bin/cat"], input=payload, stdout=fd, stderr=subprocess.PIPE,
            timeout=10, check=True,
        )
    finally:
        os.close(fd)


def process_next_job(db, device: Path, gap: Decimal) -> bool:
    claim_started_at = time.monotonic()
    row = claim_print_job(db)
    if row is None:
        return False

    started_at = time.monotonic()
    try:
        job = json.loads(row["payload"])
        expected_job_id = f'SERIAL_LABEL:{job["data"]["serialNo"]}'
        if job["jobId"] != row["job_id"] or job["jobId"] != expected_job_id:
            raise ValueError("Label payload does not match its queue identity")
        payload = render_label(job, gap)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        finish_print_attempt(db, row["id"], "FAILED", error=str(error))
        LOG.error("%s could not be rendered: %s", row["job_id"], error)
        return True

    try:
        usb_started_at = time.monotonic()
        LOG.info("gateway_label_usb_start jobId=%s recordId=%s renderMs=%d claimMs=%d",
                 row["job_id"], row["gateway_record_id"],
                 round((usb_started_at - started_at) * 1000),
                 round((started_at - claim_started_at) * 1000))
        send_label(device, payload)
    except PrinterUnavailable as error:
        delay = RETRY_SECONDS[min(row["attempts"] - 1, len(RETRY_SECONDS) - 1)]
        retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(
            timespec="seconds"
        )
        finish_print_attempt(db, row["id"], "PENDING", error=str(error), retry_at=retry_at)
        LOG.warning("%s pending, retry in %ss: %s", row["job_id"], delay, error)
    except (OSError, subprocess.SubprocessError) as error:
        finish_print_attempt(db, row["id"], "NEEDS_REVIEW", error=str(error))
        LOG.error("%s needs a physical print check: %s", row["job_id"], error)
    else:
        usb_finished_at = time.monotonic()
        usb_ms = round((usb_finished_at - usb_started_at) * 1000)
        finish_print_attempt(db, row["id"], "SUBMITTED")
        LOG.info("gateway_label_usb_submitted jobId=%s recordId=%s usbMs=%d statusMs=%d",
                 row["job_id"], row["gateway_record_id"], usb_ms,
                 round((time.monotonic() - usb_finished_at) * 1000))
    return True


def run(db_path: Path, device: Path, gap: Decimal) -> None:
    running = True

    def stop(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    # Hold a kernel-released lock for the worker's lifetime. A second process
    # cannot recover or re-dispatch the job being printed by this one.
    lock_path = db_path.with_name(db_path.name + ".printer.lock")
    with lock_path.open("a") as lock, closing(connect(db_path)) as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        prepare_print_queue(db)
        LOG.info("Watching %s for labels on %s", db_path, device)
        with listen_for_queue(db_path, "printer") as wait:
            while running:
                if not process_next_job(db, device, gap):
                    wait(PRINTER_POLL_SEC)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=SQLITE_PATH)
    commands = parser.add_subparsers(dest="command", required=True)
    worker = commands.add_parser("run")
    worker.add_argument(
        "--device", type=Path, default=os.environ.get("GATEWAY_PRINTER_DEVICE", "/dev/usb/lp0")
    )
    worker.add_argument(
        "--gap-mm", type=Decimal, default=os.environ.get("GATEWAY_PRINTER_GAP_MM", "3")
    )
    retry = commands.add_parser("retry", help="Queue one held or failed job after checking the printer")
    retry.add_argument("job_id")
    confirm = commands.add_parser("confirm", help="Mark one physically verified label as printed")
    confirm.add_argument("job_id")
    args = parser.parse_args()

    db_path = args.db.resolve()
    if not db_path.is_file():
        parser.error(f"Gateway queue database does not exist: {db_path}")
    if args.command == "run":
        if not valid_gap(args.gap_mm):
            parser.error("Label gap must be between 0.1 and 25.4 mm")
        run(db_path, args.device, args.gap_mm)
    else:
        with closing(connect(db_path)) as db:
            if not resolve_print_job(db, args.job_id, printed=args.command == "confirm"):
                parser.error("Job not found or its current status does not permit this action")
        if args.command == "retry":
            notify_queue(db_path, "printer")
        print(f"{args.job_id}: {'PRINTED' if args.command == 'confirm' else 'PENDING'}")


if __name__ == "__main__":
    main()
