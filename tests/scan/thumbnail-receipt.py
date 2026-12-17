#!/usr/bin/env python3
"""No-launch thumbnail scans reuse the real scan gate with a benign test scanner."""
from contextlib import ExitStack
import hashlib
import fcntl
import importlib.util
import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("thumbnail_receipt_gate", ROOT / "src/scan/scan-and-open.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def plain_pdf():
    payload = "0 0 1 rg 1 1 40 40 re f\n"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 50 50] /Contents 4 0 R >>",
        f"<< /Length {len(payload)} >>\nstream\n{payload}endstream",
    ]
    pdf = "%PDF-1.4\n"
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{index} 0 obj\n{obj}\nendobj\n"
    end = len(pdf)
    pdf += "xref\n0 5\n0000000000 65535 f \n"
    pdf += "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    pdf += f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{end}\n%%EOF\n"
    return pdf.encode("ascii")


class ThumbnailReceiptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.installed = Path(temporary.name)
        self.db = self.installed / "signatures"
        self.db.mkdir()
        self.stamp = self.db / "last-successful-update"
        self.stamp.write_text(str(time.time()))
        for file, version in (("main.cvd", 10), ("daily.cvd", 20)):
            (self.db / file).write_bytes(f"ClamAV-VDB:date:{version}:fixture".encode())
        self.source = plain_pdf()

    def context(self, stack, run=None):
        for name, value in {
            "INSTALL_DIR": self.installed,
            "DATABASE": self.db,
            "STAMP": self.stamp,
            "CACHE_DB": self.installed / "cache.sqlite3",
            "SCAN_REQUEST_DB": self.installed / "audit.sqlite3",
        }.items():
            stack.enter_context(patch.object(gate, name, value))
        stack.enter_context(patch.object(gate, "detect_clamav_installation", return_value="/scanner"))
        stack.enter_context(patch.object(gate, "scan_engine_version", return_value="1.5.0"))
        stack.enter_context(patch.object(gate, "verify_local_file_available"))
        for name in ("intended_destination", "launch_clean_file", "verify_launch_target",
                     "remove_quarantine", "record_scan_destination", "record_scan_request",
                     "record_opened_document_origin", "cached_clean", "remember_clean"):
            stack.enter_context(patch.object(gate, name, side_effect=AssertionError(name)))
        return stack.enter_context(patch.object(gate, "run_scan_command", side_effect=run))

    def test_fresh_receipt_binds_scanned_bytes_and_never_launches_or_persists(self):
        staged = []

        def scanner(argv, *, timeout):
            path = Path(argv[-1])
            staged.append(path)
            self.assertTrue(path.is_file())
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.read_bytes(), self.source)
            self.assertIn("--alert-encrypted=yes", argv)
            self.assertIn("--alert-exceeds-max=yes", argv)
            self.assertLessEqual(timeout, 90)
            return subprocess.CompletedProcess(argv, 0, f"{path}: OK", "")

        with ExitStack() as stack:
            helper = self.context(stack, scanner)
            result = gate.scan_thumbnail_bytes(self.source)
            second = gate.scan_thumbnail_bytes(self.source)
            self.assertEqual(helper.call_count, 2)
        for verdict in (result, second):
            self.assertEqual(verdict["status"], "clean")
            self.assertEqual(verdict["protocolVersion"], 1)
            self.assertEqual(verdict["sha256"], hashlib.sha256(self.source).hexdigest())
            self.assertEqual(verdict["effectivePolicy"], "built-in")
            self.assertEqual(verdict["scannerVersion"], "1.5.0")
            self.assertEqual(verdict["signatureDatabase"], "main=10,daily=20")
            self.assertEqual(verdict["expiresAt"] - verdict["scannedAt"], 30)
        self.assertTrue(all(not path.parent.exists() for path in staged))
        self.assertFalse((self.installed / "cache.sqlite3").exists())
        self.assertFalse((self.installed / "audit.sqlite3").exists())

    def test_changed_snapshot_signature_drift_and_unclean_result_deny(self):
        for reason in ("changed", "drift", "unclean"):
            with self.subTest(reason=reason), ExitStack() as stack:
                def scanner(argv, *, timeout):
                    path = Path(argv[-1])
                    if reason == "changed":
                        path.write_bytes(self.source + b"\n")
                    elif reason == "drift":
                        (self.db / "daily.cvd").write_bytes(b"ClamAV-VDB:date:21:changed")
                    status = 2 if reason == "unclean" else 0
                    return subprocess.CompletedProcess(argv, status, f"{path}: OK", "")
                self.context(stack, scanner)
                self.assertEqual(gate.scan_thumbnail_bytes(self.source), {
                    "protocolVersion": 1, "status": "denied"})
                (self.db / "daily.cvd").write_bytes(b"ClamAV-VDB:date:20:fixture")

    def test_invalid_input_stale_signatures_and_missing_scanner_fail_before_decode(self):
        with ExitStack() as stack:
            scanner = self.context(stack)
            self.assertEqual(gate.scan_thumbnail_bytes(b"text")["status"], "denied")
            oversized = self.source + bytes(gate.THUMBNAIL_SCAN_BYTES)
            self.assertEqual(gate.scan_thumbnail_bytes(oversized)["status"], "denied")
            self.stamp.write_text(str(time.time() - gate.MAX_DATABASE_AGE - 1))
            self.assertEqual(gate.scan_thumbnail_bytes(self.source)["status"], "unavailable")
            self.stamp.write_text(str(time.time()))
            with patch.object(gate, "detect_clamav_installation", return_value=None):
                self.assertEqual(gate.scan_thumbnail_bytes(self.source)["status"], "unavailable")
            scanner.assert_not_called()

    def test_saturated_queue_times_out_without_starting_a_scan(self):
        with ExitStack() as stack:
            scanner = self.context(stack)
            queue = self.installed / "scan-slots"
            queue.mkdir()
            for index in range(gate.MAX_CONCURRENT_SCANS):
                file = stack.enter_context((queue / f"slot-{index}.lock").open("wb"))
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stack.enter_context(patch.object(gate, "THUMBNAIL_QUEUE_TIMEOUT", 0.01))
            self.assertEqual(gate.scan_thumbnail_bytes(self.source)["status"], "denied")
            scanner.assert_not_called()

    def test_cli_reads_a_bounded_stream_and_rejects_caller_paths(self):
        with patch.object(gate.sys, "platform", "darwin"), patch.object(
                gate, "scan_thumbnail_bytes", return_value={"protocolVersion": 1, "status": "denied"}) as scan:
            data = io.BytesIO(self.source + bytes(gate.THUMBNAIL_SCAN_BYTES))
            out = io.StringIO()
            self.assertEqual(gate.run_thumbnail_cli([gate.THUMBNAIL_SCAN_FLAG], data, out), 1)
            self.assertEqual(len(scan.call_args.args[0]), gate.THUMBNAIL_SCAN_BYTES + 1)
            self.assertEqual(json.loads(out.getvalue()), {"protocolVersion": 1, "status": "denied"})
            scan.reset_mock()
            args = [gate.THUMBNAIL_SCAN_FLAG, "untrusted.pdf"]
            self.assertEqual(gate.run_thumbnail_cli(args, io.BytesIO(self.source), io.StringIO()), 1)
            scan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
