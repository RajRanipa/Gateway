import json
import importlib.util
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

if importlib.util.find_spec("requests") is None:
    requests_stub = types.ModuleType("requests")
    requests_stub.RequestException = Exception
    requests_stub.Session = lambda: type(
        "Session",
        (),
        {"post": lambda *_args, **_kwargs: None},
    )()
    sys.modules["requests"] = requests_stub

if importlib.util.find_spec("snap7") is None:
    snap7_stub = types.ModuleType("snap7")
    snap7_stub.client = types.SimpleNamespace(Client=lambda: None)
    sys.modules["snap7"] = snap7_stub

from gateway_main import run, validate_snapshot
from pi_node.api_client import DeliveryResult, post_batch
from pi_node.label_policy import should_print_label
from pi_node.sender import send_eligible_once, should_send
from plc_pi.client import PLCClient
from storage.database import (
    claim_eligible_pending,
    clear_capture_state,
    clear_idle_source,
    connect,
    enqueue_label_print_jobs,
    init_db,
    mark_rows_sent,
    prune_sent,
)
from storage.repository import save_plc_event, snapshot_fingerprint
from storage.wakeup import listen_for_queue, notify_queue


SNAPSHOT = {
    "scaleNo": 1,
    "eventSequence": 42,
    "productCode": 1,
    "temperature": 1260,
    "density": 64,
    "sizeCode": 1,
    "weight": 7.65,
    "status": 1,
    "plcStatus": 1,
}
DIMENSION_SNAPSHOT = {
    **{key: value for key, value in SNAPSHOT.items() if key != "sizeCode"},
    "dimensions": {"length": 7300, "width": 610, "thickness": 8},
}


def label_result(*, storage_status="INSERTED", serial_no="7310585483169850"):
    record_id = f"record-{serial_no}"
    return {
        "recordId": record_id,
        "accepted": True,
        "retryable": False,
        "storageStatus": storage_status,
        "inventoryStatus": "POSTED",
        "printStatus": "READY",
        "printJob": {
            "schemaVersion": "1.0",
            "jobId": f"SERIAL_LABEL:{serial_no}",
            "kind": "SERIAL_LABEL",
            "template": "BLANKET_ROLL_BARCODE_V1",
            "copies": 1,
            "data": {
                "manufacturerName": "OCFL",
                "productName": "orewool blanket",
                "serialNo": serial_no,
                "sku": "ITEM_ORE_003",
                "lotNo": "GW-20261006-OK-PB",
                "weight": {"value": 15.4, "uom": "kg"},
                "manufacturedAt": "2026-10-06T10:17:15.000Z",
                "gatewayRecordId": record_id,
            },
            "barcode": {
                "format": "CODE_128",
                "value": serial_no,
            },
        },
    }


class FakeSnap7Client:
    def __init__(self, dbs):
        self.dbs = {db_no: bytearray(value) for db_no, value in dbs.items()}
        self.reads = []
        self.writes = []

    def db_read(self, db_no, offset, size):
        self.reads.append((db_no, offset, size))
        return bytes(self.dbs[db_no][offset:offset + size])

    def db_write(self, db_no, offset, data):
        self.writes.append((db_no, offset, bytes(data)))
        self.dbs[db_no][offset:offset + len(data)] = data

    @staticmethod
    def get_connected():
        return True


class QueueWakeTests(unittest.TestCase):
    def setUp(self):
        short_temp = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))
        self.db_path = Path(short_temp) / "queue.db"
        init_db(self.db_path)

    def assert_woke(self, wait):
        start = time.monotonic()
        wait(2)
        self.assertLess(time.monotonic() - start, 1)

    @patch("storage.repository._append_jsonl")
    def test_committed_capture_wakes_sender_and_label_wakes_printer(self, _backup):
        with listen_for_queue(self.db_path, "sender") as wait_sender:
            inserted, record, _ = save_plc_event("scale-1", SNAPSHOT, db_path=self.db_path)
            self.assertTrue(inserted)
            self.assert_woke(wait_sender)

        ready = label_result()
        ready["printJob"]["data"]["gatewayRecordId"] = record["recordId"]
        delivery = DeliveryResult(frozenset({record["recordId"]}), frozenset(), {},
                                  print_jobs=(ready["printJob"],))
        with (
            listen_for_queue(self.db_path, "printer") as wait_printer,
            patch("pi_node.sender.post_batch", return_value=delivery),
        ):
            self.assertTrue(send_eligible_once(self.db_path, force=True))
            self.assert_woke(wait_printer)
        with closing(connect(self.db_path)) as db:
            payload = json.loads(db.execute("SELECT payload FROM label_print_jobs").fetchone()[0])
            self.assertEqual(payload["barcode"], ready["printJob"]["barcode"])

    def test_lost_signal_does_not_stop_fallback_timeout(self):
        notify_queue(self.db_path, "sender")  # No listener yet.
        with listen_for_queue(self.db_path, "sender") as wait:
            start = time.monotonic()
            wait(.1)
            self.assertGreaterEqual(time.monotonic() - start, .09)
            notify_queue(self.db_path, "sender")
            self.assert_woke(wait)


def put_int16(block, offset, value):
    import struct

    struct.pack_into(">h", block, offset, value)


def put_int32(block, offset, value):
    import struct

    struct.pack_into(">i", block, offset, value)


def put_real32(block, offset, value):
    import struct

    struct.pack_into(">f", block, offset, value)


class PLCLayoutTests(unittest.TestCase):
    def test_scale_snapshot_uses_only_the_source_specific_db(self):
        block = bytearray(145)
        put_int16(block, 0, 1)
        put_real32(block, 118, 7.65)
        put_int32(block, 132, 42)
        put_int16(block, 136, 1)
        put_int16(block, 138, 2)
        put_int16(block, 140, 96)
        put_int16(block, 142, 1260)
        block[144] |= 1

        fake = FakeSnap7Client({1: block})
        plc = PLCClient()
        plc.client = fake

        snapshot = plc.read_ready_snapshot("scale-1")

        self.assertEqual(snapshot["eventSequence"], 42)
        self.assertEqual(snapshot["productCode"], 1)
        self.assertEqual(snapshot["sizeCode"], 2)
        self.assertEqual(snapshot["density"], 96)
        self.assertEqual(snapshot["temperature"], 1260)
        self.assertEqual(snapshot["weight"], 7.65)
        self.assertEqual(snapshot["status"], 1)
        self.assertEqual(fake.reads, [(1, 0, 145), (1, 0, 2)])

    def test_et_snapshot_is_fully_read_from_db12(self):
        block = bytearray(28)
        put_int16(block, 0, 1)
        put_int32(block, 10, 9)
        put_int16(block, 14, 5)
        put_int16(block, 16, 0)
        put_int16(block, 18, 0)
        put_int16(block, 20, 1260)
        put_real32(block, 24, 3.25)

        fake = FakeSnap7Client({12: block})
        plc = PLCClient()
        plc.client = fake

        snapshot = plc.read_ready_snapshot("et")

        self.assertEqual(snapshot["eventSequence"], 9)
        self.assertEqual(snapshot["productCode"], 5)
        self.assertEqual(snapshot["weight"], 3.25)
        self.assertEqual(snapshot["status"], 0)
        self.assertEqual(fake.reads, [(12, 0, 28), (12, 0, 2)])

    def test_lane_quality_mismatch_is_rejected(self):
        block = bytearray(145)
        put_int16(block, 0, 1)
        put_int32(block, 132, 1)
        put_int16(block, 136, 1)

        plc = PLCClient()
        plc.client = FakeSnap7Client({1: block})

        with self.assertRaisesRegex(RuntimeError, "quality mismatch"):
            plc.read_ready_snapshot("scale-1")

    def test_acknowledgement_is_written_and_verified_in_the_source_db(self):
        block = bytearray(2)
        put_int16(block, 0, 1)
        fake = FakeSnap7Client({7: block})
        plc = PLCClient()
        plc.client = fake

        plc.acknowledge_persisted("scale-2")

        self.assertEqual(fake.writes, [(7, 0, b"\x00\x02")])
        self.assertEqual(bytes(fake.dbs[7]), b"\x00\x02")

    def test_direct_dimensions_are_decoded_on_each_scale(self):
        for source, db, scale_no, quality in [("scale-1", 1, 1, 1), ("scale-2", 7, 2, 0)]:
            with self.subTest(source=source):
                block = bytearray(149)
                put_int16(block, 0, 1)
                put_real32(block, 118, 7.65)
                put_int32(block, 132, 42)
                put_int16(block, 136, 1)
                put_int16(block, 138, 7300)
                put_int16(block, 140, 610)
                put_int16(block, 142, 8)
                put_int16(block, 144, 64)
                put_int16(block, 146, 1260)
                block[112] = block[148] = quality

                plc = PLCClient(snapshot_layout="dimensions")
                plc.client = FakeSnap7Client({db: block})
                snapshot = plc.read_ready_snapshot(source)
                validate_snapshot(source, snapshot)

                self.assertEqual(snapshot, {
                    **DIMENSION_SNAPSHOT, "scaleNo": scale_no, "status": quality, "plcStatus": quality,
                })
                self.assertEqual(plc.client.reads, [(db, 0, 149), (db, 0, 2)])

    def test_direct_et_reads_relocated_weight_and_allows_unsized_capture(self):
        block = bytearray(32)
        put_int16(block, 0, 1)
        put_int32(block, 10, 9)
        put_int16(block, 14, 5)
        put_int16(block, 24, 1260)
        put_real32(block, 28, 3.25)

        plc = PLCClient(snapshot_layout="dimensions")
        plc.client = FakeSnap7Client({12: block})
        snapshot = plc.read_ready_snapshot("et")
        validate_snapshot("et", snapshot)

        self.assertEqual(snapshot, {
            "scaleNo": 3, "eventSequence": 9, "productCode": 5,
            "temperature": 1260, "density": 0, "weight": 3.25, "status": 0, "plcStatus": 0,
        })
        self.assertEqual(plc.client.reads, [(12, 0, 32), (12, 0, 2)])

        for offset, value in [(16, 3650), (18, 610), (20, 25), (22, 96)]:
            put_int16(plc.client.dbs[12], offset, value)
        snapshot = plc.read_ready_snapshot("et")
        validate_snapshot("et", snapshot)
        self.assertEqual(snapshot["dimensions"], {"length": 3650, "width": 610, "thickness": 25})
        self.assertEqual(snapshot["density"], 96)

    def test_direct_dimensions_must_be_complete_for_sized_products(self):
        snapshot = {key: value for key, value in DIMENSION_SNAPSHOT.items() if key != "dimensions"}
        for product_code in (1, 4):
            with self.subTest(product_code=product_code):
                with self.assertRaisesRegex(ValueError, "invalid dimensions"):
                    validate_snapshot("scale-1", {**snapshot, "productCode": product_code})

        for dimensions in ({"length": 7300, "width": 610}, {"length": 7300, "width": 610, "thickness": -8}):
            with self.subTest(dimensions=dimensions):
                with self.assertRaisesRegex(ValueError, "invalid dimensions"):
                    validate_snapshot("et", {**snapshot, "productCode": 5, "dimensions": dimensions})

    def test_unknown_layout_fails_before_connecting(self):
        with self.assertRaisesRegex(ValueError, "Unsupported PLC_SNAPSHOT_LAYOUT"):
            PLCClient(snapshot_layout="automatic")

    def test_optional_frozen_packing_pair_on_scale_one(self):
        for layout, offset, quality in [("legacy", 146, 144), ("dimensions", 150, 148)]:
            with self.subTest(layout=layout):
                block = bytearray(offset + 4)
                put_int16(block, 0, 1)
                put_int32(block, 132, 42)
                put_int16(block, 136, 1)
                block[quality] = 1
                plc = PLCClient(snapshot_layout=layout, scale1_packing_offset=offset)
                plc.client = FakeSnap7Client({1: block})
                for code, units in [(0, 0), (103, 0), (-1, 3), (103, 3)]:
                    put_int16(plc.client.dbs[1], offset, code)
                    put_int16(plc.client.dbs[1], offset + 2, units)
                    snap = plc.read_ready_snapshot("scale-1")
                    if code or units:
                        self.assertEqual((snap["packingChoiceCode"], snap["unitsPerPack"]), (code, units))
                    else:
                        self.assertNotIn("packingChoiceCode", snap)
                        self.assertNotIn("unitsPerPack", snap)
                put_int16(plc.client.dbs[1], 136, 4)
                self.assertNotIn("packingChoiceCode", plc.read_ready_snapshot("scale-1"))
                self.assertEqual(plc.client.reads[-2:], [(1, 0, offset + 4), (1, 0, 2)])
                self.assertNotIn("packing_offset", plc.sources["scale-2"])
                self.assertNotIn("packing_offset", plc.sources["et"])

        for offset in (144, 149):
            with self.assertRaisesRegex(ValueError, "PLC_SCALE1_PACKING_OFFSET"):
                PLCClient(snapshot_layout="dimensions", scale1_packing_offset=offset)

    def test_two_hmi_words_emit_raw_type_and_capacity_from_the_frozen_scale_one_block(self):
        plc = PLCClient(snapshot_layout="dimensions", scale1_hmi_packing_offset=150)
        block = bytearray(154)
        put_int16(block, 0, 1)
        put_int32(block, 132, 42)
        put_int16(block, 136, 1)
        block[148] = 1
        plc.client = FakeSnap7Client({1: block})
        for code, capacity in ((1, 1), (2, 1), (3, 4), (4, 2), (5, 2), (0, 0), (5, -1), (103, 2)):
            with self.subTest(code=code, capacity=capacity):
                put_int16(plc.client.dbs[1], 150, code)
                put_int16(plc.client.dbs[1], 152, capacity)
                snapshot = plc.read_ready_snapshot("scale-1")
                self.assertEqual((snapshot["packingTypeCode"], snapshot["unitsPerPack"]), (code, capacity))
                self.assertNotIn("packingChoiceCode", snapshot)
                self.assertEqual(plc.client.reads[-2:], [(1, 0, 154), (1, 0, 2)])
        put_int16(plc.client.dbs[1], 136, 4)
        self.assertNotIn("packingTypeCode", plc.read_ready_snapshot("scale-1"))
        for source in ("scale-2", "et"):
            self.assertNotIn("packing_offset", plc.sources[source])

    def test_packing_settings_reject_overlapping_tags_and_competing_code_schemes(self):
        with self.assertRaisesRegex(ValueError, "PLC_SCALE1_HMI_PACKING_OFFSET"):
            PLCClient(snapshot_layout="dimensions", scale1_hmi_packing_offset=148)
        with self.assertRaisesRegex(ValueError, "only one"):
            PLCClient(scale1_packing_offset=146, scale1_hmi_packing_offset=152)


class DurableCaptureTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "queue.db"
        init_db(self.db_path)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_inserted_and_duplicate_ready_results_are_both_printable(self):
        self.assertTrue(should_print_label(label_result(storage_status="INSERTED")))
        self.assertTrue(should_print_label(label_result(storage_status="DUPLICATE")))

    def test_incomplete_or_unposted_results_are_not_printable(self):
        pending = label_result()
        pending["printStatus"] = "PENDING"
        self.assertFalse(should_print_label(pending))

        unposted = label_result()
        unposted["inventoryStatus"] = "FAILED"
        self.assertFalse(should_print_label(unposted))

        mismatched = label_result()
        mismatched["printJob"]["data"]["gatewayRecordId"] = "another-record"
        self.assertFalse(should_print_label(mismatched))
        mismatched = label_result()
        mismatched["printJob"]["barcode"]["value"] = "0000000000000000"
        self.assertFalse(should_print_label(mismatched))

    def test_label_queue_uses_job_id_to_prevent_duplicate_printing(self):
        first = label_result(serial_no="7310585483169850")["printJob"]
        second = label_result(serial_no="9425902965883791")["printJob"]

        self.assertEqual(
            enqueue_label_print_jobs(self.db_path, [first, second]),
            ["SERIAL_LABEL:7310585483169850", "SERIAL_LABEL:9425902965883791"],
        )
        self.assertEqual(enqueue_label_print_jobs(self.db_path, [first]), [])

        con = connect(self.db_path)
        try:
            rows = con.execute(
                "SELECT job_id, status FROM label_print_jobs ORDER BY id"
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual([row["status"] for row in rows], ["PENDING", "PENDING"])
        finally:
            con.close()

    def test_conflicting_job_rolls_back_whole_batch(self):
        existing = label_result()["printJob"]
        fresh = label_result(serial_no="9425902965883791")["printJob"]
        enqueue_label_print_jobs(self.db_path, [existing])
        with self.assertRaisesRegex(RuntimeError, "conflicting"):
            enqueue_label_print_jobs(self.db_path, [fresh, {**existing, "copies": 2}])
        with closing(connect(self.db_path)) as db:
            jobs = db.execute("SELECT job_id FROM label_print_jobs").fetchall()
            self.assertEqual([job["job_id"] for job in jobs], [existing["jobId"]])

    def test_slow_label_queue_distinguishes_writer_wait_from_commit(self):
        with (
            patch("storage.database.monotonic", side_effect=[0, .01, .41, .42, .43, .44]),
            self.assertLogs(level="WARNING") as log,
        ):
            enqueue_label_print_jobs(self.db_path, [label_result()["printJob"]])
        self.assertIn("gateway_sqlite_slow operation=label_enqueue", log.output[0])
        self.assertIn("beginMs=400 workMs=10 commitMs=10 closeMs=10", log.output[0])

    @patch("storage.repository._append_jsonl")
    def test_slow_backup_logged_separately_after_waking_sender(self, backup):
        with (
            patch("storage.repository.monotonic", side_effect=[0, .01, .02, .32]),
            patch("storage.repository.notify_queue") as wake,
            self.assertLogs(level="WARNING") as log,
        ):
            backup.side_effect = lambda _row: wake.assert_called_once_with(self.db_path, "sender")
            _, record, _ = save_plc_event("scale-1", SNAPSHOT, db_path=self.db_path)
        self.assertIn(f"gateway_jsonl_slow recordId={record['recordId']} backupMs=300", log.output[0])

    @patch("storage.repository._append_jsonl")
    def test_capture_returns_its_own_row_even_if_legacy_id_matches(self, _backup):
        with closing(connect(self.db_path)) as db, db:
            db.execute("""
                INSERT INTO records (unique_key, record_id, at, payload, status, created_at)
                VALUES ('old', 'same-id', '', '{}', 'SENT', '')
            """)
        with patch("storage.repository.uuid.uuid4", return_value="same-id"):
            inserted, record, key = save_plc_event("scale-1", SNAPSHOT, db_path=self.db_path)
        self.assertTrue(inserted)
        self.assertEqual(record["recordId"], "same-id")
        self.assertTrue(key.endswith(":scale-1:same-id"))

    @patch("storage.repository._append_jsonl")
    def test_idle_poll_reads_without_writer_and_sees_other_connections(self, _backup):
        with closing(connect(self.db_path)) as db, closing(connect(self.db_path)) as writer:
            db.execute("PRAGMA busy_timeout=10")
            writer.execute("BEGIN IMMEDIATE")
            clear_idle_source(db, "scale-1")
            writer.rollback()
            save_plc_event("scale-1", SNAPSHOT, db_path=self.db_path)
            clear_idle_source(db, "scale-2")
            self.assertEqual(writer.execute("SELECT source FROM capture_state").fetchone()[0], "scale-1")
            clear_idle_source(db, "scale-1")
            self.assertIsNone(writer.execute("SELECT source FROM capture_state").fetchone())

    @patch("storage.repository._append_jsonl")
    def test_startup_ready_replay_and_idle_after_reconnect(self, _backup):
        _, original, _ = save_plc_event("scale-1", SNAPSHOT, db_path=self.db_path)
        observed = []

        def verify_committed(source):
            with closing(connect(self.db_path)) as db:
                row = db.execute(
                    "SELECT record_id FROM capture_state WHERE source=?", (source,)
                ).fetchone()
                observed.append(row["record_id"])

        with (
            patch("gateway_main.SQLITE_PATH", self.db_path),
            patch("gateway_main.PLCClient") as client,
            patch("gateway_main.time.sleep"),
        ):
            plc = client.return_value
            plc.read_states.side_effect = [
                {"scale-1": 1}, {"scale-1": 2}, ConnectionError(),
                {"scale-1": 0}, {"scale-1": 0}, {"scale-1": 1}, KeyboardInterrupt(),
            ]
            plc.read_ready_snapshot.return_value = SNAPSHOT
            plc.acknowledge_persisted.side_effect = verify_committed
            run()
        self.assertEqual(len(observed), 2)
        self.assertEqual(observed[0], original["recordId"])
        self.assertNotEqual(observed[0], observed[1])

    @patch("storage.repository._append_jsonl")
    def test_immediate_sender_observes_retry_dates_and_leases(self, _backup):
        save_plc_event("scale-1", SNAPSHOT, db_path=self.db_path)
        with (
            patch("pi_node.sender.NODE_URL", "https://erp.example.test/gateway"),
            patch("pi_node.sender.SEND_IF_PENDING_AT_LEAST", 1),
            closing(connect(self.db_path)) as db,
        ):
            with db:
                db.execute("UPDATE records SET next_retry_at='2999-01-01'")
            self.assertFalse(should_send(self.db_path))
            with db:
                db.execute("UPDATE records SET next_retry_at='2000-01-01'")
            self.assertTrue(should_send(self.db_path))
            claim_eligible_pending(self.db_path, limit=5, lease_seconds=120)
            self.assertFalse(should_send(self.db_path))

    @patch("storage.repository._append_jsonl")
    def test_sender_queues_label_before_marking_production_sent(self, _backup):
        _, record, _ = save_plc_event(
            "scale-1",
            SNAPSHOT,
            db_path=self.db_path,
            gateway_id="test-gateway",
        )
        result = label_result(serial_no="7310585483169850")
        result["recordId"] = record["recordId"]
        result["printJob"]["data"]["gatewayRecordId"] = record["recordId"]
        delivery = DeliveryResult(
            accepted_record_ids=frozenset({record["recordId"]}),
            retryable_record_ids=frozenset(),
            rejected={},
            print_jobs=(result["printJob"],),
        )

        with (
            patch("pi_node.sender.NODE_URL", "https://erp.example.test/gateway"),
            patch("pi_node.sender.post_batch", return_value=delivery),
        ):
            self.assertTrue(send_eligible_once(self.db_path, force=True))

        con = connect(self.db_path)
        try:
            self.assertEqual(
                con.execute("SELECT status FROM records").fetchone()["status"],
                "SENT",
            )
            label = con.execute(
                "SELECT job_id, status FROM label_print_jobs"
            ).fetchone()
            self.assertEqual(label["job_id"], "SERIAL_LABEL:7310585483169850")
            self.assertEqual(label["status"], "PENDING")
        finally:
            con.close()

    @patch("storage.repository._append_jsonl")
    def test_reread_of_same_ready_flag_reuses_identity(self, _backup):
        inserted_1, record_1, _ = save_plc_event(
            "scale-1",
            SNAPSHOT,
            db_path=self.db_path,
            gateway_id="test-gateway",
        )
        inserted_2, record_2, _ = save_plc_event(
            "scale-1",
            SNAPSHOT,
            db_path=self.db_path,
            gateway_id="test-gateway",
        )

        self.assertTrue(inserted_1)
        self.assertFalse(inserted_2)
        self.assertEqual(record_1["recordId"], record_2["recordId"])
        con = connect(self.db_path)
        try:
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM records").fetchone()[0],
                1,
            )
        finally:
            con.close()

    @patch("storage.repository._append_jsonl")
    def test_direct_replay_reuses_queued_dimensions_and_detects_edited_size(self, _backup):
        inserted, record, _ = save_plc_event("scale-1", DIMENSION_SNAPSHOT, db_path=self.db_path)
        duplicate, replay, _ = save_plc_event("scale-1", DIMENSION_SNAPSHOT, db_path=self.db_path)
        self.assertTrue(inserted)
        self.assertFalse(duplicate)
        self.assertEqual(replay, record)
        self.assertEqual(replay["dimensions"], DIMENSION_SNAPSHOT["dimensions"])
        self.assertNotIn("sizeCode", replay)

        edited = {**DIMENSION_SNAPSHOT, "dimensions": {"length": 7300, "width": 610, "thickness": 25}}
        with self.assertRaisesRegex(RuntimeError, "changed while"):
            save_plc_event("scale-1", edited, db_path=self.db_path)

    def test_legacy_fingerprint_is_unchanged(self):
        self.assertEqual(
            snapshot_fingerprint("scale-1", SNAPSHOT),
            "cf197cac6f6ce6fd3283cc407312c4fa3ad32db86634d31f6170c9a1373d3df9",
        )

    @patch("storage.repository._append_jsonl")
    def test_delivery_replays_original_packing_pair_and_record_id(self, _backup):
        selection = {**DIMENSION_SNAPSHOT, "packingChoiceCode": 101, "unitsPerPack": 2}
        _, original, _ = save_plc_event("scale-1", selection, db_path=self.db_path)
        inserted, replay, _ = save_plc_event("scale-1", selection, db_path=self.db_path)
        self.assertFalse(inserted)
        self.assertEqual(replay, original)
        for changed in [{"packingChoiceCode": 102}, {"unitsPerPack": 3}]:
            with self.assertRaisesRegex(RuntimeError, "changed while"):
                save_plc_event("scale-1", {**selection, **changed}, db_path=self.db_path)
        with closing(connect(self.db_path)) as db:
            rows = db.execute("SELECT payload FROM records").fetchall()
        with patch("pi_node.api_client._session.post") as send:
            send.return_value.status_code = 503
            send.return_value.headers = {}
            send.return_value.json.return_value = {"message": "offline"}
            post_batch(rows)
            post_batch(rows)
        for call in send.call_args_list:
            self.assertEqual(call.kwargs["json"]["records"], [original])

    @patch("storage.repository._append_jsonl")
    def test_pack_members_survive_restarts_pruning_and_other_scales(self, _backup):
        selection = {**DIMENSION_SNAPSHOT, "packingChoiceCode": 101, "unitsPerPack": 2}
        def capture(sequence):
            return save_plc_event("scale-1", {**selection, "eventSequence": sequence},
                                  db_path=self.db_path)[1]

        first = capture(42)
        self.assertEqual(first["packingGroupId"], first["recordId"])
        self.assertEqual(first["packingMemberNo"], 1)
        with closing(connect(self.db_path)) as db, db:
            db.execute("UPDATE records SET status='SENT', sent_at='2000-01-01'")
        self.assertEqual(prune_sent(self.db_path, 1), 0)  # READY could still be replayed.
        self.assertEqual(capture(42), first)
        clear_capture_state(self.db_path, "scale-1")
        self.assertEqual(prune_sent(self.db_path, 1), 1)
        init_db(self.db_path)
        for source, scale_no in [("scale-2", 2), ("et", 3)]:
            _, other, _ = save_plc_event(source, {**SNAPSHOT, "scaleNo": scale_no, "status": 0},
                                         db_path=self.db_path)
            self.assertNotIn("packingGroupId", other)
        second = capture(43)
        self.assertEqual((second["packingGroupId"], second["packingMemberNo"]), (first["packingGroupId"], 2))
        clear_capture_state(self.db_path, "scale-1")
        third = capture(44)
        self.assertNotEqual(third["packingGroupId"], first["packingGroupId"])
        self.assertEqual(third["packingMemberNo"], 1)

    @patch("storage.repository._append_jsonl")
    def test_box_rolls_keep_their_original_group_through_restart_and_queue_replay(self, _backup):
        def capture(sequence, **selection):
            snapshot = {**DIMENSION_SNAPSHOT, "eventSequence": sequence, **selection}
            return save_plc_event("scale-1", snapshot, db_path=self.db_path)[1]

        old = capture(40, packingChoiceCode=5, unitsPerPack=2)
        clear_capture_state(self.db_path, "scale-1")
        first = capture(41, packingTypeCode=5, unitsPerPack=2)
        self.assertEqual(first["packingMemberNo"], 1)
        self.assertNotEqual(first["packingGroupId"], old["packingGroupId"])
        init_db(self.db_path)
        self.assertEqual(capture(41, packingTypeCode=5, unitsPerPack=2), first)
        for other in ({"packingChoiceCode": 5, "unitsPerPack": 2},
                      {"packingTypeCode": 4, "unitsPerPack": 2},
                      {"packingTypeCode": 5, "unitsPerPack": 1}):
            with self.assertRaisesRegex(RuntimeError, "changed while"):
                capture(41, **other)
        clear_capture_state(self.db_path, "scale-1")
        second = capture(42, packingTypeCode=5, unitsPerPack=2)
        self.assertEqual((second["packingGroupId"], second["packingMemberNo"]), (first["recordId"], 2))
        with closing(connect(self.db_path)) as db:
            rows = db.execute("SELECT payload FROM records ORDER BY id").fetchall()
        with patch("pi_node.api_client._session.post") as send:
            send.return_value.status_code = 503
            send.return_value.headers = {}
            send.return_value.json.return_value = {"message": "offline"}
            post_batch(rows)
        self.assertEqual(send.call_args.kwargs["json"]["records"], [old, first, second])

    @patch("storage.repository._append_jsonl")
    def test_hmi_base_bags_unknown_types_and_invalid_capacity_interrupt_an_open_pack(self, _backup):
        sequence = 0
        def capture(code, capacity):
            nonlocal sequence
            sequence += 1
            clear_capture_state(self.db_path, "scale-1")
            return save_plc_event("scale-1", {
                **SNAPSHOT, "eventSequence": sequence, "packingTypeCode": code, "unitsPerPack": capacity,
            }, db_path=self.db_path)[1]

        for code, capacity in ((1, 1), (1, 2), (0, 0), (103, 2), (5, 0)):
            first = capture(3, 4)
            self.assertEqual(first["packingMemberNo"], 1)
            reviewed = capture(code, capacity)
            self.assertEqual((reviewed["packingTypeCode"], reviewed["unitsPerPack"]), (code, capacity))
            self.assertNotIn("packingGroupId", reviewed)

    @patch("storage.repository._append_jsonl")
    def test_pack_restarts_at_setup_and_sequence_boundaries(self, _backup):
        selection = {**SNAPSHOT, "packingChoiceCode": 101, "unitsPerPack": 4, "batchNo": "A"}
        def capture(sequence, **changes):
            clear_capture_state(self.db_path, "scale-1")
            return save_plc_event("scale-1", {**selection, "eventSequence": sequence, **changes},
                                  db_path=self.db_path)[1]

        first = capture(1)
        for sequence, changes in [(2, {"sizeCode": 2}), (3, {"density": 96}),
                (4, {"packingChoiceCode": 102}), (5, {"unitsPerPack": 3}),
                (6, {"batchNo": "B"}), (8, {}), (1, {})]:
            with self.subTest(sequence=sequence, changes=changes):
                current = capture(sequence, **changes)
                self.assertEqual(current["packingMemberNo"], 1)
                self.assertNotEqual(current["packingGroupId"], first["packingGroupId"])
                first = current
        for sequence, changes in [(2, {"productCode": 4}), (4, {"packingChoiceCode": 0, "unitsPerPack": 0}),
                                  (6, {"packingChoiceCode": 101, "unitsPerPack": -1})]:
            skipped = capture(sequence, **changes)
            self.assertNotIn("packingGroupId", skipped)
            first = capture(sequence + 1)
            self.assertEqual(first["packingMemberNo"], 1)
        single = capture(8, unitsPerPack=1)
        next_single = capture(9, unitsPerPack=1)
        self.assertNotEqual(single["packingGroupId"], next_single["packingGroupId"])
        self.assertEqual(next_single["packingMemberNo"], 1)

    @patch("storage.repository._append_jsonl")
    def test_failed_record_insert_rolls_back_group_advance(self, _backup):
        setup = {**SNAPSHOT, "packingChoiceCode": 101, "unitsPerPack": 2}
        _, first, _ = save_plc_event("scale-1", setup, db_path=self.db_path)
        clear_capture_state(self.db_path, "scale-1")
        next_roll = {**setup, "eventSequence": setup["eventSequence"] + 1}
        with patch("storage.repository.uuid.uuid4", return_value=first["recordId"]):
            with self.assertRaises(sqlite3.IntegrityError):
                save_plc_event("scale-1", next_roll, db_path=self.db_path)
        _, second, _ = save_plc_event("scale-1", next_roll, db_path=self.db_path)
        self.assertEqual((second["packingGroupId"], second["packingMemberNo"]), (first["packingGroupId"], 2))

    @patch("storage.repository._append_jsonl")
    def test_one_pending_record_is_immediately_eligible_for_delivery(self, _backup):
        save_plc_event(
            "scale-1",
            SNAPSHOT,
            db_path=self.db_path,
            gateway_id="test-gateway",
        )

        with (
            patch("pi_node.sender.NODE_URL", "https://erp.example.test/gateway"),
            patch("pi_node.sender.SEND_IF_PENDING_AT_LEAST", 1),
        ):
            self.assertTrue(should_send(self.db_path))

    @patch("storage.repository._append_jsonl")
    def test_idle_transition_allows_identical_next_product(self, _backup):
        _, first, _ = save_plc_event(
            "scale-1",
            SNAPSHOT,
            db_path=self.db_path,
            gateway_id="test-gateway",
        )
        clear_capture_state(self.db_path, "scale-1")
        _, second, _ = save_plc_event(
            "scale-1",
            SNAPSHOT,
            db_path=self.db_path,
            gateway_id="test-gateway",
        )
        self.assertNotEqual(first["recordId"], second["recordId"])

    @patch("storage.repository._append_jsonl")
    def test_delivery_lease_prevents_two_senders_claiming_same_row(self, _backup):
        save_plc_event(
            "scale-1",
            SNAPSHOT,
            db_path=self.db_path,
            gateway_id="test-gateway",
        )
        token_1, rows_1 = claim_eligible_pending(
            self.db_path,
            limit=5,
            lease_seconds=120,
        )
        token_2, rows_2 = claim_eligible_pending(
            self.db_path,
            limit=5,
            lease_seconds=120,
        )
        self.assertIsNotNone(token_1)
        self.assertEqual(len(rows_1), 1)
        self.assertIsNone(token_2)
        self.assertEqual(rows_2, [])

        updated = mark_rows_sent(
            self.db_path,
            [rows_1[0]["id"]],
            lease_token=token_1,
        )
        self.assertEqual(updated, 1)

    @patch("storage.repository._append_jsonl")
    def test_snapshot_mutation_while_ready_is_rejected(self, _backup):
        save_plc_event(
            "scale-1",
            SNAPSHOT,
            db_path=self.db_path,
            gateway_id="test-gateway",
        )
        changed = json.loads(json.dumps(SNAPSHOT))
        changed["weight"] = 8.0
        with self.assertRaisesRegex(RuntimeError, "changed while"):
            save_plc_event(
                "scale-1",
                changed,
                db_path=self.db_path,
                gateway_id="test-gateway",
            )

    def test_legacy_duplicate_record_ids_do_not_block_schema_migration(self):
        legacy_path = Path(self.tempdir.name) / "legacy-queue.db"
        con = sqlite3.connect(legacy_path)
        try:
            con.executescript(
                """
                CREATE TABLE records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    unique_key TEXT NOT NULL UNIQUE,
                    record_id INTEGER,
                    at TEXT,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    sent_at TEXT
                );
                INSERT INTO records (
                    unique_key, record_id, at, payload, status, created_at
                ) VALUES
                    ('legacy-a', 0, '', '{}', 'SENT', '2026-01-01T00:00:00+00:00'),
                    ('legacy-b', 0, '', '{}', 'SENT', '2026-01-01T00:00:01+00:00');
                """
            )
            con.commit()
        finally:
            con.close()

        init_db(legacy_path)
        migrated = connect(legacy_path)
        try:
            self.assertEqual(
                migrated.execute("SELECT COUNT(*) FROM records").fetchone()[0],
                2,
            )
            indexes = {
                row["name"]
                for row in migrated.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            self.assertIn("idx_records_source_record_id_unique", indexes)
            self.assertNotIn("idx_records_record_id_unique", indexes)
        finally:
            migrated.close()

    @patch("pi_node.api_client._session.post")
    def test_sender_requires_ack_for_each_record(self, post):
        class Response:
            status_code = 200
            text = ""
            headers = {"Server-Timing": "gateway_ingest;dur=42, app;dur=43"}

            @staticmethod
            def json():
                return {
                    "data": {
                        "recordResults": [
                            {
                                "recordId": "accepted-id",
                                "accepted": True,
                                "retryable": False,
                                "inventoryStatus": "POSTED",
                                "printStatus": "READY",
                                "printJob": {
                                    "schemaVersion": "1.0",
                                    "jobId": "SERIAL_LABEL:7310585483169850",
                                    "kind": "SERIAL_LABEL",
                                    "template": "BLANKET_ROLL_BARCODE_V1",
                                    "copies": 1,
                                    "data": {
                                        "manufacturerName": "OCFL",
                                        "productName": "orewool blanket",
                                        "serialNo": "7310585483169850",
                                        "sku": "ITEM_ORE_003",
                                        "lotNo": "GW-20261006-OK-PB",
                                        "weight": {"value": 15.4, "uom": "kg"},
                                        "manufacturedAt": "2026-10-06T10:17:15.000Z",
                                        "gatewayRecordId": "accepted-id",
                                    },
                                    "barcode": {
                                        "format": "CODE_128",
                                        "value": "7310585483169850",
                                    },
                                },
                            }
                        ]
                    }
                }

        post.return_value = Response()
        rows = [
            {
                "payload": json.dumps(
                    {**SNAPSHOT, "recordId": "accepted-id", "at": "2026-01-01T00:00:00+00:00"}
                )
            },
            {
                "payload": json.dumps(
                    {**DIMENSION_SNAPSHOT, "recordId": "missing-id", "at": "2026-01-01T00:00:01+00:00"}
                )
            },
        ]
        result = post_batch(rows)
        self.assertEqual(result.accepted_record_ids, {"accepted-id"})
        self.assertEqual(result.retryable_record_ids, {"missing-id"})
        self.assertEqual(len(result.print_jobs), 1)
        self.assertEqual(result.print_jobs[0]["jobId"], "SERIAL_LABEL:7310585483169850")
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["labelFormat"], "CODE_128")
        self.assertEqual(sent["contractVersion"], "2.0")
        self.assertEqual(sent["records"], [json.loads(row["payload"]) for row in rows])

    @patch("pi_node.api_client._session.post")
    def test_mismatched_ready_barcode_leaves_production_event_pending(self, post):
        result = label_result()
        result["printJob"]["barcode"]["value"] = "0000000000000000"
        post.return_value.status_code = 200
        post.return_value.headers = {}
        post.return_value.json.return_value = {"data": {"recordResults": [result]}}
        delivery = post_batch([
            {"payload": json.dumps({**SNAPSHOT, "recordId": result["recordId"]})}
        ])
        self.assertEqual(delivery.accepted_record_ids, set())
        self.assertEqual(delivery.retryable_record_ids, {result["recordId"]})
        self.assertEqual(delivery.print_jobs, ())

    @patch("pi_node.api_client._session.post")
    def test_unmatched_packing_prints_while_another_roll_waits_for_its_bom(self, post):
        posted = {**label_result(), "packingGroupStatus": "REVIEW_REQUIRED"}
        held = {"recordId": "missing-bom", "accepted": True, "inventoryStatus": "PENDING_MAPPING",
                "printStatus": "PENDING", "printJob": None, "awaitingRecoveredLabel": True}
        post.return_value.status_code = 200
        post.return_value.headers = {}
        post.return_value.json.return_value = {"data": {"recordResults": [held, posted]}}
        rows = [{"payload": json.dumps({**SNAPSHOT, "recordId": row["recordId"]})} for row in (held, posted)]
        delivery = post_batch(rows)
        self.assertEqual(delivery.accepted_record_ids, {posted["recordId"]})
        self.assertEqual(delivery.retryable_record_ids, {held["recordId"]})
        self.assertEqual(delivery.print_jobs, (posted["printJob"],))

    @patch("pi_node.api_client._session.post")
    def test_saved_row_only_waits_for_label_while_automatic_recovery_is_pending(self, post):
        post.return_value.status_code = 200
        post.return_value.headers = {}
        result = {"recordId": "saved-row", "accepted": True, "printStatus": "PENDING",
                  "awaitingRecoveredLabel": True}
        post.return_value.json.return_value = {"data": {"recordResults": [result]}}
        rows = [{"payload": json.dumps({**SNAPSHOT, "recordId": "saved-row"})}]
        delivery = post_batch(rows)
        self.assertEqual(delivery.retryable_record_ids, {"saved-row"})
        self.assertFalse(delivery.accepted_record_ids)
        self.assertEqual(delivery.print_jobs, ())
        result.pop("awaitingRecoveredLabel")
        delivery = post_batch(rows)
        self.assertFalse(delivery.retryable_record_ids)
        self.assertEqual(delivery.accepted_record_ids, {"saved-row"})

    @patch("pi_node.api_client._session.post")
    def test_unrecognized_2xx_response_never_deletes_local_rows(self, post):
        class Response:
            status_code = 200
            text = ""
            headers = {}

            @staticmethod
            def json():
                return {"data": {"summary": {"inserted": 1}}}

        post.return_value = Response()
        rows = [
            {
                "payload": json.dumps(
                    {**SNAPSHOT, "recordId": "record-1", "at": "2026-01-01T00:00:00+00:00"}
                )
            }
        ]
        result = post_batch(rows)
        self.assertFalse(result.accepted_record_ids)
        self.assertEqual(result.retryable_record_ids, {"record-1"})


if __name__ == "__main__":
    unittest.main()
