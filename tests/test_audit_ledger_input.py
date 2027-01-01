"""Offline entry-point checks for interrupted ledger writes."""
from contextlib import redirect_stderr
from datetime import datetime, timezone
import io
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "server")]
import credits
import reconcile_stripe_ledger as reconcile


class LedgerAuditInput(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.ledger = self.root / "ledger.jsonl"
        self.now = datetime(2026, 12, 30, tzinfo=timezone.utc)
        self.report_dir = self.root / "reports"
        self.report = self.report_dir / "reconciliation_2026-12-30.md"

    def audit(self, raw):
        self.ledger.write_bytes(raw)
        stderr = io.StringIO()
        with patch.object(reconcile, "fetch_events", return_value=[]), redirect_stderr(stderr):
            code, _ = reconcile.run("unused-fixture", self.ledger, self.report_dir, now=self.now)
        return code, stderr.getvalue()

    def test_torn_tail_and_skipped_rows_cannot_create_clean_report(self):
        for raw in (
            b'{"claim_code":"pk_fixture","credits_delta":',
            b'{"claim_code":\n{"claim_code":"pk_valid","credits_delta":1}\n',
            b'[]\n',
            b'{"claim_code": ["pk_fixture"]}\n',
        ):
            with self.subTest(raw=raw):
                code, stderr = self.audit(raw)
                self.assertEqual(code, 2)
                self.assertIn("no new report", stderr)
                self.assertNotIn("pk_fixture", stderr)
                self.assertFalse(self.report.exists())

    def test_invalid_delta_cannot_create_clean_report(self):
        for raw in (b'{"claim_code":"pk_fixture","credits_delta":"not-a-number"}',
                    b'{"claim_code":"pk_fixture","credits_delta":true}',
                    b'{"claim_code":"pk_fixture","credits_delta":0.5}'):
            with self.subTest(raw=raw):
                code, stderr = self.audit(raw)
                self.assertEqual(code, 2)
                self.assertIn("no new report", stderr)
                self.assertFalse(self.report.exists())

    def test_bad_input_keeps_previous_success(self):
        self.report_dir.mkdir()
        self.report.write_bytes(b"prior successful report\n")
        code, _ = self.audit(b'{"claim_code":')
        self.assertEqual(code, 2)
        self.assertEqual(self.report.read_bytes(), b"prior successful report\n")

    def test_empty_blanks_and_complete_final_row_remain_admissible(self):
        for raw in (b"", b"  \n\n", b'{"claim_code":"pk_fixture","credits_delta":"2.0"}'):
            with self.subTest(raw=raw):
                code, _ = self.audit(raw)
                self.assertEqual(code, 0)
                self.assertTrue(self.report.is_file())

    def test_optional_and_required_operational_readers_keep_recovery_semantics(self):
        self.ledger.write_bytes(b'bad JSON\n[]\n{"claim_code":"pk_fixture","credits_delta":"2.0"}\n')
        expected = [{"claim_code": "pk_fixture", "credits_delta": "2.0"}]
        self.assertEqual(list(credits.iter_ledger_rows(self.ledger)), expected)
        self.assertEqual(list(credits.iter_ledger_rows(self.ledger, required=True)), expected)
        self.assertEqual(reconcile.load_ledger_rows(self.ledger), expected)


if __name__ == "__main__":
    unittest.main()
