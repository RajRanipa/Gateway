import math
import time

from config import PLC_CONNECT_RETRY_SEC, PLC_POLL_MS, PLC_SNAPSHOT_LAYOUT, SQLITE_PATH
from plc_pi.client import PLCClient, READY
from storage.database import (
    clear_capture_state,
    init_db,
    mark_capture_acknowledged,
)
from storage.repository import save_plc_event


def validate_snapshot(source: str, record: dict) -> None:
    if int(record["eventSequence"]) <= 0:
        raise ValueError(
            f"{source}: invalid eventSequence={record['eventSequence']}"
        )
    if record["scaleNo"] not in (1, 2, 3):
        raise ValueError(f"{source}: invalid scaleNo={record['scaleNo']}")
    if record["productCode"] not in (1, 2, 3, 4, 5):
        raise ValueError(
            f"{source}: unsupported productCode={record['productCode']}"
        )
    weight = float(record["weight"])
    if not math.isfinite(weight) or weight <= 0:
        raise ValueError(f"{source}: invalid captured weight={weight}")
    product_code = record["productCode"]
    if product_code != 5 and int(record["temperature"]) <= 0:
        raise ValueError(f"{source}: invalid temperature={record['temperature']}")

    if "sizeCode" in record:
        if product_code != 5 and int(record["sizeCode"]) <= 0:
            raise ValueError(f"{source}: invalid sizeCode={record['sizeCode']}")
        return

    dimensions = record.get("dimensions")
    if dimensions is None and product_code not in (1, 4):
        return
    if not isinstance(dimensions, dict) or any(
        type(dimensions.get(field)) is not int or dimensions[field] <= 0
        for field in ("length", "width", "thickness")
    ):
        raise ValueError(f"{source}: invalid dimensions={dimensions!r}; expected positive whole millimetres")


def run() -> None:
    plc = PLCClient()
    init_db(SQLITE_PATH)
    print(f"gateway_capture_started plcSnapshotLayout={PLC_SNAPSHOT_LAYOUT}")

    while True:
        try:
            plc.ensure_connected()
            states = plc.read_states()

            for source, state in states.items():
                if state == 0:
                    # A full 1 -> 2 -> 0 PLC cycle separates identical products.
                    clear_capture_state(SQLITE_PATH, source)
                    continue
                if state != READY:
                    continue

                ready_at = time.monotonic()
                snapshot = plc.read_ready_snapshot(source)
                validate_snapshot(source, snapshot)
                inserted, record, key = save_plc_event(source, snapshot)
                saved_at = time.monotonic()

                # Both new and replayed rows are durably present. ACKing a replay
                # is required to recover from a process crash after SQLite commit.
                plc.acknowledge_persisted(source)
                mark_capture_acknowledged(SQLITE_PATH, source)
                action = "✅ captured" if inserted else "❌ recovered_ack"
                print("------------------------------------------------------")
                print(
                    f"{action} source={source} recordId={record['recordId']} "
                    f"weightKg={record['weight']} key={key} "
                    f"readyToSavedMs={round((saved_at - ready_at) * 1000)} "
                    f"savedToPlcAckMs={round((time.monotonic() - saved_at) * 1000)}",
                    flush=True,
                )
                print(record)

            time.sleep(PLC_POLL_MS / 1000.0)
        except KeyboardInterrupt:
            plc.disconnect()
            print("gateway_capture_stopped")
            return
        except Exception as exc:
            print(f"gateway_capture_error error={exc}")
            plc.disconnect()
            time.sleep(PLC_CONNECT_RETRY_SEC)


if __name__ == "__main__":
    run()
