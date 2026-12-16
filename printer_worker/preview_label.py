"""Render one queued blanket label as a test copy without updating the queue."""

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo
from pi_node.label_policy import label_serial


LOG = logging.getLogger(__name__)
TITLE_SIZE_DOTS = round(16 * 203 / 72)
TITLE_WIDTH_DOTS = 536
TITLE_HEIGHT_DOTS = 53


def label_text(value: str, width: int) -> str:
    value = value.replace("℃", "°C").replace("×", "x")
    value = re.sub(r'[^\x20-\x7e°³]|["\\]', " ", value)
    value = " ".join(value.split())
    return value if len(value) <= width else value[:width - 3].rstrip() + "..."


def valid_gap(gap: Decimal) -> bool:
    return gap.is_finite() and Decimal("0.1") <= gap <= Decimal("25.4")


@lru_cache(maxsize=1)
def load_title_font(configured_path: str):
    try:
        from PIL import ImageFont
    except ImportError as error:
        LOG.warning("Pillow unavailable, using the printer font: %s", error)
        return None

    if configured_path:
        try:
            return ImageFont.truetype(configured_path, TITLE_SIZE_DOTS)
        except OSError as error:
            LOG.warning("Label font %s unavailable, trying Inter SemiBold: %s", configured_path, error)

    try:
        path = Path(__file__).with_name("fonts") / "Inter-SemiBold.ttf"
        return ImageFont.truetype(path, TITLE_SIZE_DOTS)
    except OSError as error:
        LOG.warning("Inter label font unavailable, using the printer font: %s", error)
        return None


def title_bitmap(product_name: str) -> bytes | None:
    font = load_title_font(os.environ.get("GATEWAY_LABEL_TITLE_FONT", ""))
    if font is None or not product_name:
        return None

    from PIL import Image, ImageDraw

    left, top, right, bottom = font.getbbox(product_name)
    while right - left > TITLE_WIDTH_DOTS or bottom - top > TITLE_HEIGHT_DOTS:
        font = font.font_variant(size=font.size - 1)
        left, top, right, bottom = font.getbbox(product_name)

    row_bytes = (right - left + 7) // 8
    height = bottom - top
    image = Image.new("L", (row_bytes * 8, height), 255)
    ImageDraw.Draw(image).text((-left, -top), product_name, font=font, fill=0)
    # TSPL expects black bits to be 0 and white padding to be 1.
    pixels = image.convert("1", dither=Image.Dither.NONE).tobytes()
    return f"BITMAP 32,18,{row_bytes},{height},0,".encode("ascii") + pixels


def render_label(job: dict, gap: Decimal, *, test_copy: bool = False) -> bytes:
    if not valid_gap(gap):
        raise ValueError("Gap must be between 0.1 and 25.4 mm")
    serial_no = label_serial(job)
    if not serial_no:
        raise ValueError("Invalid label template or missing/mismatched 16-digit serial")

    data = job["data"]
    made_at = datetime.fromisoformat(data["manufacturedAt"].replace("Z", "+00:00"))
    if made_at.utcoffset() is None:
        raise ValueError("Manufacturing time must include a timezone")
    made_at = made_at.astimezone(ZoneInfo("Asia/Kolkata"))
    weight = data["weight"]
    commands: list[str | bytes] = [
        "SIZE 75 mm,48 mm", f"GAP {gap:f} mm,0 mm", "DIRECTION 1", "CODEPAGE 1252", "CLS",
    ]

    def text(
        y: int, value: str, *, x: int = 32, font: int = 2, width: int = 28,
        scale: tuple[int, int] = (1, 1),
    ) -> None:
        scale_x, scale_y = scale
        commands.append(f'TEXT {x},{y},"{font}",0,{scale_x},{scale_y},"{label_text(value, width)}"')

    product_name = label_text(data["productName"], 38)
    title = title_bitmap(product_name)
    if title is not None:
        commands.append(title)
    elif len(product_name) <= 17:
        commands.append(f'TEXT 32,18,"ROMAN.TTF",0,16,16,"{product_name}"')
    else:
        text(18, product_name, width=38, scale=(1, 2))
    text(79, f'SKU: {data["sku"]}', width=38)

    specs = {spec["code"]: spec["value"] for spec in data.get("specifications", [])}
    temperature = specs.get("classification_temperature")
    if temperature:
        temperature = re.sub(r"\s*[°˚]\s*[cC]\b|\s*℃", "°C", temperature)
        text(107, f"Temperature: {temperature}")

    density = specs.get("density")
    if density:
        density = re.sub(r"\s*kg\s*/\s*m\s*(?:³|\^?3)\s*$", " kg/m³", density)
        if density.endswith("³"):
            base = label_text(f"Density: {density[:-1]}", 24)
            text(135, base)
            # Use a raised, full 8x12 font-1 digit for a clearer exponent.
            text(134, "3", x=32 + 14 * len(base), font=1)
        else:
            text(135, f"Density: {density}")

    dimensions = [specs.get(key) for key in ("length", "width", "thickness")]
    if all(dimensions):
        if all(
            re.fullmatch(r"\s*[0-9]+(?:\.[0-9]+)?\s*(?:mm)?\s*", value, re.I)
            for value in dimensions
        ):
            dimensions = [
                re.sub(r"\s*mm\s*$", "", value, flags=re.I).strip() for value in dimensions
            ]
            text(164, f"Size: {' x '.join(dimensions)} mm", width=38)
        else:
            text(164, f"Size: {' x '.join(dimensions)}", width=38)

    text(192, f'Weight: {weight["value"]:.2f} {weight["uom"]}')
    text(220, made_at.strftime("Made at: %d %b %y %H:%M IST"), width=38)
    # 16 digits auto-select Code Set C: about 369 dots at 3 dots/module.
    # Leave clear margins and print the serial separately for manual entry.
    commands.append(f'BARCODE 115,250,"128",73,0,0,3,3,"{serial_no}"')
    text(333, serial_no, x=172, font=3, width=16)
    if test_copy:
        text(363, "TEST COPY", font=1)
    commands.append("PRINT 1,1")
    return b"\r\n".join(
        command.encode("cp1252") if isinstance(command, str) else command for command in commands
    ) + b"\r\n"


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
        output = render_label(job, args.gap_mm, test_copy=True)
    except (sqlite3.Error, KeyError, TypeError, ValueError) as error:
        parser.error(str(error))
    sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
