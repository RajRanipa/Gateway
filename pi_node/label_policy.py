import re

BARCODE_FORMAT = "CODE_128"


def label_serial(job: dict) -> str | None:
    """Read the printable serial, including from a previously queued template."""
    if job.get("schemaVersion") != "1.0":
        return None
    data = job.get("data")
    serial = data.get("serialNo") if isinstance(data, dict) else None
    if not isinstance(serial, str) or not re.fullmatch(r"[0-9]{16}", serial):
        return None
    template = job.get("template")
    if template == "BLANKET_ROLL_TRACE_V1":
        # Never print or dereference the URL from a legacy job.
        return serial
    barcode = job.get("barcode")
    if template == "BLANKET_ROLL_BARCODE_V1" and isinstance(barcode, dict):
        if barcode.get("format") == BARCODE_FORMAT and barcode.get("value") == serial:
            return serial
    return None

def should_print_label(result: dict) -> bool:
    """Return True only for a complete, printer-safe Blanket label result.

    storageStatus is deliberately not checked. A DUPLICATE response can be the
    first response that reached the Pi after the backend completed an earlier
    request, so jobId-based local deduplication is the authoritative safeguard.
    """
    
    if not isinstance(result, dict):
        return False
    if result.get("accepted") is not True or result.get("retryable") is True:
        return False
    if result.get("inventoryStatus") != "POSTED":
        return False
    if result.get("printStatus") != "READY":
        return False

    job = result.get("printJob")
    if not isinstance(job, dict):
        return False
    if job.get("schemaVersion") != "1.0" or job.get("copies") != 1:
        return False
    if job.get("kind") != "SERIAL_LABEL":
        return False
    serial_no = label_serial(job)
    if serial_no is None:
        return False

    data = job["data"]
    job_id = str(job.get("jobId") or "")
    weight = data.get("weight")
    gateway_record_id = str(data.get("gatewayRecordId") or "")
    try:
        weight_value = float(weight.get("value") or 0) if isinstance(weight, dict) else 0
    except (TypeError, ValueError):
        return False
    return bool(
        serial_no
        and job_id == f"SERIAL_LABEL:{serial_no}"
        and data.get("manufacturerName")
        and data.get("productName")
        and data.get("sku")
        and data.get("lotNo")
        and data.get("manufacturedAt")
        and isinstance(weight, dict)
        and weight_value > 0
        and weight.get("uom")
        and gateway_record_id == str(result.get("recordId") or "")
    )
