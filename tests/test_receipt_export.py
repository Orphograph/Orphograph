#!/usr/bin/env python3
"""test_receipt_export.py — pin the (data, err) tuple contract on
receipt_export.export_zip and export_readable_json.

The previous None-or-data contract collapsed "not found" and "broken on disk"
into the same return value, causing paying subscribers to see 404 when they
should have seen 500 + a stderr-logged data-integrity event. Tests below
make sure that regression cannot return.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))


class TestReceiptExport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_data = os.environ.get("ORPHO_DATA_DIR")
        self._old_receipts = os.environ.get("ORPHO_RECEIPTS_DIR")
        os.environ["ORPHO_DATA_DIR"] = self._tmp.name
        os.environ["ORPHO_RECEIPTS_DIR"] = str(Path(self._tmp.name) / "receipts")
        # Fresh import with the new dirs
        sys.modules.pop("receipt_export", None)
        import receipt_export
        self.rx = receipt_export
        # Materialize one valid receipt + one broken one + one missing one
        self.rid_ok = "r_ok123"
        self.rid_broken = "r_broken"
        self.rid_missing = "r_does_not_exist"

        valid_dir = Path(receipt_export.RECEIPTS_DIR) / self.rid_ok
        valid_dir.mkdir(parents=True, exist_ok=True)
        receipt_json = valid_dir / "receipt.json"
        receipt_json.write_text(json.dumps({
            "receipt_id": self.rid_ok,
            "created_at": "2026-05-15T00:00:00+00:00",
            "hash_hex": "a" * 64,
            "client_label": "test.jpg",
            "calendars_ok": 5,
            "calendars_total": 5,
        }))
        # Two .ots files
        (valid_dir / "alice.ots").write_bytes(b"OTS_PROOF_BYTES")
        (valid_dir / "finney.ots").write_bytes(b"ANOTHER_PROOF")

        # Broken receipt: dir exists, receipt.json is malformed JSON
        broken_dir = Path(receipt_export.RECEIPTS_DIR) / self.rid_broken
        broken_dir.mkdir(parents=True, exist_ok=True)
        (broken_dir / "receipt.json").write_text("{this is not valid json")

    def tearDown(self):
        sys.modules.pop("receipt_export", None)
        if self._old_data is None:
            os.environ.pop("ORPHO_DATA_DIR", None)
        else:
            os.environ["ORPHO_DATA_DIR"] = self._old_data
        if self._old_receipts is None:
            os.environ.pop("ORPHO_RECEIPTS_DIR", None)
        else:
            os.environ["ORPHO_RECEIPTS_DIR"] = self._old_receipts
        self._tmp.cleanup()

    # ── export_zip ──────────────────────────────────────────────────────

    def test_zip_success(self):
        zipped, err = self.rx.export_zip(self.rid_ok)
        self.assertIsNone(err)
        self.assertIsInstance(zipped, bytes)
        self.assertGreater(len(zipped), 0)
        # ZIP magic
        self.assertEqual(zipped[:2], b"PK")
        # Verify the archive contains receipt.json + the .ots files
        with zipfile.ZipFile(io.BytesIO(zipped)) as zf:
            names = set(zf.namelist())
        self.assertIn("receipt.json", names)
        self.assertIn("alice.ots", names)
        self.assertIn("finney.ots", names)

    def test_zip_not_found(self):
        zipped, err = self.rx.export_zip(self.rid_missing)
        self.assertIsNone(zipped)
        self.assertEqual(err, self.rx.NOT_FOUND)

    def test_zip_distinguishes_not_found_from_broken(self):
        """The whole point of the (data, err) refactor: a missing receipt
        returns NOT_FOUND; a corrupted one returns BROKEN. They must NOT
        collapse to the same return value."""
        # Since 2026-09-23 the zip parses receipt.json so it can project out
        # the operational fields (notify_email, a public owner_id) that must
        # never ship in a public bundle. A file that cannot be parsed cannot
        # be checked for what it holds, so serving its raw bytes would fail
        # OPEN: the zip now answers BROKEN (a 500), like the summary does.
        zipped, err = self.rx.export_zip(self.rid_broken)
        self.assertEqual(err, self.rx.BROKEN)
        self.assertIsNone(zipped)
        zipped, err = self.rx.export_zip("does_not_exist_0000")
        self.assertEqual(err, self.rx.NOT_FOUND)

    def test_export_uses_already_authorized_identity(self):
        path = Path(self.rx.RECEIPTS_DIR) / self.rid_ok / "receipt.json"
        public = json.loads(path.read_text())
        public["private"] = False
        for export in (self.rx.export_zip, self.rx.export_readable_json):
            with self.subTest(export=export.__name__):
                path.write_text(json.dumps(public))
                self.assertIsNone(export(self.rid_ok, expected_identity=public)[1])
                # Simulate the record changing after the route gated it.
                private = dict(public, private=True, owner_id="synthetic-owner")
                path.write_text(json.dumps(private))
                self.assertEqual(export(self.rid_ok, expected_identity=public), (None, self.rx.NOT_FOUND))
                self.assertIsNone(export(self.rid_ok, owner_view=True, expected_identity=private)[1])
                path.write_text(json.dumps(dict(private, owner_id="different-fixture-owner")))
                self.assertEqual(export(self.rid_ok, owner_view=True, expected_identity=private), (None, self.rx.NOT_FOUND))
                path.write_text(json.dumps(dict(public, hash_hex="b" * 64)))
                self.assertEqual(export(self.rid_ok, expected_identity=public), (None, self.rx.NOT_FOUND))

    def test_present_nonregular_receipt_record_is_broken(self):
        directory = Path(self.rx.RECEIPTS_DIR) / self.rid_ok
        target = Path(self._tmp.name) / "neighbor.json"
        target.write_text('{"receipt_id":"neighbor-fixture"}')
        path = directory / "receipt.json"
        for invalid in ("symlink", "dangling", "directory", "fifo"):
            with self.subTest(invalid=invalid):
                path.unlink(missing_ok=True)
                if invalid == "symlink": path.symlink_to(target)
                elif invalid == "dangling": path.symlink_to(target.with_name("absent"))
                elif invalid == "directory": path.mkdir()
                else: os.mkfifo(path)
                try:
                    if invalid == "fifo":
                        # A regression must fail quickly, never block the whole suite.
                        import subprocess
                        proc = subprocess.run([sys.executable, "-B", "-c",
                            "import receipt_export as r; "
                            "assert r.export_zip('r_ok123') == (None,r.BROKEN); "
                            "assert r.export_readable_json('r_ok123') == (None,r.BROKEN)"],
                            cwd=ROOT / "server", capture_output=True, text=True, timeout=10)
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                    else:
                        for export in (self.rx.export_zip, self.rx.export_readable_json):
                            self.assertEqual(export(self.rid_ok), (None, self.rx.BROKEN))
                finally:
                    if invalid == "directory": path.rmdir()
                    else: path.unlink()
        for export in (self.rx.export_zip, self.rx.export_readable_json):
            self.assertEqual(export(self.rid_ok), (None, self.rx.NOT_FOUND))

    def test_zip_never_follows_optional_member_or_renewal_directory(self):
        directory = Path(self.rx.RECEIPTS_DIR) / self.rid_ok
        target = Path(self._tmp.name) / "neighbor.json"
        target.write_text('{"fixture":"OUTSIDE"}')
        for name in ("manifest.json", "outside.ots", "renewal/001.json", "renewal"):
            path = directory / name
            if name.startswith("renewal/"):
                path.parent.mkdir()
            try:
                path.symlink_to(target)
                self.assertEqual(self.rx.export_zip(self.rid_ok), (None, self.rx.BROKEN))
                self.assertIsNone(self.rx.export_readable_json(self.rid_ok)[1])
            finally:
                path.unlink()
                if name.startswith("renewal/"):
                    path.parent.rmdir()
        self.assertIsNone(self.rx.export_zip(self.rid_ok)[1])

    # ── export_readable_json ────────────────────────────────────────────

    def test_summary_success(self):
        data, err = self.rx.export_readable_json(self.rid_ok)
        self.assertIsNone(err)
        self.assertIsInstance(data, dict)
        self.assertEqual(data["receipt_id"], self.rid_ok)
        # Honest-copy disclaimers must be present in every summary
        self.assertIn("what_this_does_not_prove", data)
        self.assertIsInstance(data["what_this_does_not_prove"], list)
        # Must contain the no-court-admissible disclaimer
        joined = " ".join(data["what_this_does_not_prove"]).lower()
        self.assertIn("court-admissible", joined)

    def test_summary_does_not_present_pending_or_missing_proof_as_bitcoin_confirmed(self):
        record_path = Path(self.rx.RECEIPTS_DIR) / self.rid_ok / "receipt.json"
        initial = json.loads(record_path.read_text())
        for state, office_pin, clocks_consistent in (
            ("pending", "2026-05-15T01:00:00Z", False),
            ("partial", None, False),
            ("partial", "2026-05-15T01:00:00Z", True),
            ("pinned", "2026-05-15T01:00:00Z", True),
        ):
            with self.subTest(state=state, office_pin=office_pin):
                record_path.write_text(json.dumps(dict(initial, status=state, btc_pinned_at=office_pin)))
                summary, err = self.rx.export_readable_json(self.rid_ok)
                self.assertIsNone(err)
                copy = summary["what_this_proves"]
                if clocks_consistent:
                    self.assertIn("Verify the proof against Bitcoin", copy)
                else:
                    self.assertIn("does not establish a Bitcoin confirmation", copy)
                self.assertNotIn("anchored to the Bitcoin blockchain", copy)

    def test_summary_not_found(self):
        data, err = self.rx.export_readable_json(self.rid_missing)
        self.assertIsNone(data)
        self.assertEqual(err, self.rx.NOT_FOUND)

    def test_summary_broken_returns_broken_not_not_found(self):
        """The critical distinction: broken-on-disk must surface BROKEN,
        not NOT_FOUND. A paying subscriber whose receipt is corrupted needs
        to see a 500 + a logged data-integrity event, not a misleading 404."""
        data, err = self.rx.export_readable_json(self.rid_broken)
        self.assertIsNone(data)
        self.assertEqual(err, self.rx.BROKEN,
            "corrupted receipt.json must return BROKEN, not NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
