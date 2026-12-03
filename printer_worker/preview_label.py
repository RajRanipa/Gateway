"""Render one queued blanket label as a test copy without updating the queue."""

import argparse
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


def label_text(value: str, width: int) -> str:
    value = value.replace("℃", "°C").replace("×", "x")
    value = re.sub(r'[^\x20-\x7e°³]|["\\]', " ", value)
    value = " ".join(value.split())
    return value if len(value) <= width else value[:width - 3].rstrip() + "..."


def render_test_label(job: dict, gap: Decimal) -> bytes:
    if not gap.is_finite() or not Decimal("0.1") <= gap <= Decimal("25.4"):
        raise ValueError("Gap must be between 0.1 and 25.4 mm")
    if job["schemaVersion"] != "1.0" or job["template"] != "BLANKET_ROLL_TRACE_V1":
        raise ValueError("Unsupported label template")

    data = job["data"]
    serial_no = data["serialNo"]
    if not re.fullmatch(r"[0-9]{16}", serial_no):
        raise ValueError("Expected a 16-digit blanket serial number")
    qr = job["qr"]["value"]
    trace_url = urlsplit(qr)
    if (
        not re.fullmatch(r'[\x21\x23-\x5b\x5d-\x7e]{1,90}', qr)
        or trace_url.scheme != "https"
        or not trace_url.netloc
        or not trace_url.path.endswith(f"/trace/{serial_no}")
    ):
        raise ValueError("Trace URL is invalid or too long for this label layout")

    made_at = datetime.fromisoformat(data["manufacturedAt"].replace("Z", "+00:00"))
    if made_at.utcoffset() is None:
        raise ValueError("Manufacturing time must include a timezone")
    made_at = made_at.astimezone(ZoneInfo("Asia/Kolkata"))
    weight = data["weight"]
    commands = ["SIZE 75 mm,48 mm", f"GAP {gap:f} mm,0 mm", "DIRECTION 1", "CODEPAGE 1252", "CLS"]

    def text(y: int, value: str, *, x: int = 32, font: int = 2, width: int = 28) -> None:
        commands.append(f'TEXT {x},{y},"{font}",0,1,1,"{label_text(value, width)}"')

    text(30, data["manufacturerName"], font=3, width=21)
    text(68, data["productName"])
    text(103, serial_no, font=3, width=21)
    text(146, f'SKU: {data["sku"]}')
    text(176, f'Weight: {weight["value"]:.2f} {weight["uom"]}')
    text(206, made_at.strftime("Made: %d %b %y %H:%M IST"))

    specs = {spec["code"]: spec["value"] for spec in data.get("specifications", [])}
    # Two columns below the QR code, including its clear margin.
    for code, label, x, y in (
        ("classification_temperature", "Temperature", 32, 244),
        ("density", "Density", 312, 244),
        ("length", "Length", 32, 274),
        ("width", "Width", 312, 274),
        ("thickness", "Thickness", 32, 304),
    ):
        if specs.get(code):
            text(y, f"{label}: {specs[code]}", x=x, width=22)

    text(344, "TEST COPY")
    commands.extend([f'QRCODE 400,54,M,4,A,0,"{qr}"', "PRINT 1,1"])
    return ("\r\n".join(commands) + "\r\n").encode("cp1252")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--gap-mm", required=True, type=Decimal)
    args = parser.parse_args()

    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT payload FROM label_print_jobs WHERE job_id=? AND status='PENDING'",
                (args.job_id,),
            ).fetchone()
        if row is None:
            parser.error("That job ID was not found in the pending label queue")
        job = json.loads(row[0])
        if job["jobId"] != args.job_id:
            parser.error("Stored payload job ID does not match the queue entry")
        output = render_test_label(job, args.gap_mm)
    except (sqlite3.Error, KeyError, TypeError, ValueError) as error:
        parser.error(str(error))
    sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
