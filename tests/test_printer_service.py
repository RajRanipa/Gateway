import errno
import subprocess
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from printer_worker.preview_label import render_label
from printer_worker.printer_service import LP_POUTPA, process_next_job, send_label
from storage.database import connect, enqueue_label_print_jobs, init_db
from storage.label_queue import claim_print_job, prepare_print_queue, resolve_print_job


def label_job(serial="2021666972747207"):
    return {
        "schemaVersion": "1.0",
        "template": "BLANKET_ROLL_BARCODE_V1",
        "jobId": f"SERIAL_LABEL:{serial}",
        "data": {
            "manufacturerName": "OCFL", "productName": "Orwool Blanket",
            "serialNo": serial, "gatewayRecordId": f"record-{serial}",
            "sku": "ITEM_ORE_001", "lotNo": "hidden-lot", "weight": {"value": 5, "uom": "kg"},
            "manufacturedAt": "2026-10-10T10:14:00Z",
            "specifications": [
                {"code": "classification_temperature", "value": "1260 °C"},
                {"code": "density", "value": "64 kg/m³"},
                {"code": "length", "value": "7300 mm"},
                {"code": "width", "value": "610 mm"},
                {"code": "thickness", "value": "25 mm"},
            ],
        },
        "barcode": {"format": "CODE_128", "value": serial},
    }


class PrinterTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(self.temp) / "queue.db"
        init_db(self.db_path)
        self.db = self.enterContext(closing(connect(self.db_path)))
        self.job = label_job()
        self.gap = Decimal("3")

    def add_job(self):
        enqueue_label_print_jobs(self.db_path, [self.job])

    def get_job(self):
        return self.db.execute("SELECT * FROM label_print_jobs").fetchone()

    def test_layout_order_and_single_copy(self):
        label = render_label(self.job, self.gap).decode("cp1252")
        fields = ['TEXT 32,18,"ROMAN.TTF",0,16,16,"Orwool Blanket"', "SKU:", "Temperature: 1260°C",
                  "Density: 64 kg/m", "Size: 7300 x 610 x 25 mm",
                  "Weight: 5.00 kg", "Made at: 10 Oct 26 15:44 IST"]
        self.assertEqual(sorted(fields, key=label.index), fields)
        self.assertNotIn("OCFL", label)
        self.assertRegex(label, r'TEXT \d+,134,"1",0,1,1,"3"')
        self.assertNotIn("hidden-lot", label)
        self.assertNotIn("TEST COPY", label)
        self.assertEqual(label.count("\r\nPRINT 1,1\r\n"), 1)
        self.assertIn(b"TEST COPY", render_label(self.job, self.gap, test_copy=True))
        self.assertIn('BARCODE 115,250,"128",73,0,0,3,3,"2021666972747207"', label)
        self.assertNotIn("QRCODE", label)
        self.assertNotIn("https://", label)

        self.job["data"]["productName"] = "orewool blanket industrial grade"
        longer_label = render_label(self.job, self.gap).decode("cp1252")
        self.assertIn('TEXT 32,18,"2",0,1,2,"orewool blanket industrial grade"', longer_label)

    def test_older_queued_labels_use_barcode_and_new_payloads_must_match_serial(self):
        with self.assertRaises(ValueError):
            render_label({**self.job, "barcode": {"format": "CODE_128", "value": "0000000000000000"}}, self.gap)
        legacy = {**self.job, "template": "BLANKET_ROLL_TRACE_V1",
                  "qr": {"value": "https://example.test/trace/2021666972747207"}}
        del legacy["barcode"]
        self.assertEqual(render_label(legacy, self.gap), render_label(self.job, self.gap))

    def test_legacy_queue_preserved_and_held_on_first_start(self):
        with self.db:
            self.db.execute("DROP TABLE label_print_jobs")
            self.db.execute("""
                CREATE TABLE label_print_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT UNIQUE,
                    gateway_record_id TEXT, serial_no TEXT, payload TEXT,
                    status TEXT DEFAULT 'PENDING' CHECK(status IN ('PENDING', 'PRINTING', 'PRINTED', 'FAILED')),
                    attempts INTEGER DEFAULT 0, last_error TEXT, created_at TEXT, printed_at TEXT
                )
            """)
        self.add_job()
        original = self.get_job()["payload"]
        prepare_print_queue(self.db)
        self.assertEqual(self.get_job()["payload"], original)
        self.assertEqual(self.get_job()["auto_print"], 0)
        self.assertIsNone(claim_print_job(self.db))
        self.assertTrue(resolve_print_job(self.db, self.job["jobId"], printed=False))
        prepare_print_queue(self.db)
        self.assertEqual(claim_print_job(self.db)["job_id"], self.job["jobId"])

    def test_offline_job_stays_pending_then_submits_once(self):
        prepare_print_queue(self.db)
        self.add_job()
        self.assertTrue(process_next_job(self.db, Path(self.temp) / "missing-usb", self.gap))
        job = self.get_job()
        self.assertEqual(job["status"], "PENDING")
        self.assertTrue(job["next_retry_at"])
        self.assertIsNone(claim_print_job(self.db))
        self.assertTrue(resolve_print_job(self.db, self.job["jobId"], printed=False))
        with patch("printer_worker.printer_service.send_label") as send:
            self.assertTrue(process_next_job(self.db, Path("/dev/null"), self.gap))
            self.assertEqual(enqueue_label_print_jobs(self.db_path, [self.job]), [])
            self.assertFalse(process_next_job(self.db, Path("/dev/null"), self.gap))
            send.assert_called_once()
        self.assertEqual(self.get_job()["status"], "SUBMITTED")
        self.assertTrue(resolve_print_job(self.db, self.job["jobId"], printed=True))
        self.assertEqual(self.get_job()["status"], "PRINTED")

    def test_uncertain_delivery_requires_review_and_survives_restart(self):
        prepare_print_queue(self.db)
        self.add_job()
        with patch("printer_worker.printer_service.send_label", side_effect=subprocess.TimeoutExpired("cat", 10)):
            self.assertTrue(process_next_job(self.db, Path("/dev/null"), self.gap))
        self.assertEqual(self.get_job()["status"], "NEEDS_REVIEW")
        self.assertTrue(resolve_print_job(self.db, self.job["jobId"], printed=False))
        claim_print_job(self.db)
        prepare_print_queue(self.db)
        self.assertEqual(self.get_job()["status"], "NEEDS_REVIEW")
        self.assertIsNone(claim_print_job(self.db))

    def test_usb_transport_uses_character_device_and_completes_blocking_write(self):
        # Substitute the Linux printer status query on non-Pi test hosts.
        with patch("printer_worker.printer_service.fcntl.ioctl", side_effect=OSError(errno.ENOTTY, "unsupported")):
            send_label(Path("/dev/null"), b"test")

    def test_reported_paper_out_keeps_label_pending_without_sending(self):
        prepare_print_queue(self.db)
        self.add_job()

        def paper_out(_fd, _request, status):
            status[0] = LP_POUTPA

        with (
            patch("printer_worker.printer_service.fcntl.ioctl", side_effect=paper_out),
            patch("printer_worker.printer_service.subprocess.run") as write,
        ):
            self.assertTrue(process_next_job(self.db, Path("/dev/null"), self.gap))
        write.assert_not_called()
        self.assertEqual(self.get_job()["status"], "PENDING")
        self.assertEqual(self.get_job()["last_error"], "Printer reports no label stock")
