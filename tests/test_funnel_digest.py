"""test_funnel_digest.py — gate scripts/funnel_digest.py.

The script runs autonomously on the Fly machine once a week (Monday
14:00 UTC). Three behaviours must hold:

  1. The text body it formats contains the required sections so the
     founder sees a parseable digest.
  2. --dry-run never invokes the mailer (no Resend calls during testing
     and no actual sends on staging).
  3. Same-day re-runs are refused via the state file (matches the
     cadence_scheduler idempotency contract).

Tests use subprocess to invoke the script as the scheduler would so the
real argv parsing and module-load path are exercised.
"""
from __future__ import annotations

import datetime as _dt
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest


REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "funnel_digest.py"


def _load_module():
    """Load scripts/funnel_digest.py as an importable module for unit-level tests."""
    sys.path.insert(0, str(REPO))
    sys.path.insert(0, str(REPO / "server"))
    spec = importlib.util.spec_from_file_location("funnel_digest_under_test", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestFormatTextBody(unittest.TestCase):
    """The formatted text body must contain every required section."""

    def test_format_text_body_contains_expected_sections(self) -> None:
        mod = _load_module()
        week_ending = _dt.date(2026, 5, 24)
        totals_7d = {
            "drop_zone_visible": 50,
            "file_anchored": 12,
            "checkout_clicked": 4,
            "checkout_returned_success": 2,
        }
        per_day_7d = {
            "2026-05-24": {
                "drop_zone_visible": 10,
                "file_anchored": 3,
                "checkout_clicked": 1,
                "checkout_returned_success": 1,
            }
        }
        totals_30d = {
            "drop_zone_visible": 200,
            "file_anchored": 48,
            "checkout_clicked": 16,
            "checkout_returned_success": 8,
        }
        body = mod._format_text_body(
            now_utc=_dt.datetime.combine(week_ending, _dt.time(12), tzinfo=_dt.timezone.utc),
            totals_7d=totals_7d,
            per_day_7d=per_day_7d,
            totals_30d=totals_30d,
            events_scanned=512,
        )
        # Header
        self.assertIn("Orphograph weekly funnel digest", body)
        self.assertIn("Week ending 2026-05-24", body)
        # Totals block
        self.assertIn("Totals (last 7 days):", body)
        self.assertIn("Drop zone visible: 50", body)
        self.assertIn("File anchored:     12", body)
        self.assertIn("Checkout clicked:  4", body)
        self.assertIn("Checkout return events: 2", body)
        # Returns are never represented as paid conversion.
        self.assertNotIn("Checkout paid", body)
        self.assertIn("Paid conversion is not measured", body)
        # Daily series — must include every UTC date touched by the trailing interval
        self.assertIn("Daily series:", body)
        for i in range(8):
            day = (week_ending - _dt.timedelta(days=i)).isoformat()
            self.assertIn(day, body)
        # The day we planted data for shows the right counts
        self.assertIn(
            "2026-05-24  visible=10  anchored=3  checkout=1  returns=1",
            body,
        )
        # 30-day context block
        self.assertIn("30-day totals for context:", body)
        self.assertIn("Drop zone visible: 200", body)
        self.assertIn("File anchored:     48", body)
        # Source footer
        self.assertIn("Source: data/events.jsonl on the Fly machine", body)
        self.assertIn("512 lines scanned", body)

    def test_rate_helper_handles_zero_denominator(self) -> None:
        mod = _load_module()
        self.assertIsNone(mod._rate(0, 0))
        self.assertEqual(mod._rate(1, 2), 50.0)
        self.assertEqual(mod._rate(0, 100), 0.0)


class TestWindowAndRateParity(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()
        self.now = _dt.datetime(2026, 12, 25, 21, tzinfo=_dt.timezone.utc)
        self.zeros = dict.fromkeys(self.mod.FUNNEL_EVENTS, 0)

    def render(self, counts, by_day=None, scanned=5):
        kwargs = dict(now_utc=self.now, totals_7d=counts,
                      per_day_7d=by_day or {}, totals_30d=counts,
                      events_scanned=scanned)
        return (self.mod._format_text_body(**kwargs),
                self.mod._format_html_body(**kwargs))

    def test_unmeasured_vs_measured_zero(self):
        for body in self.render(self.zeros):
            self.assertIn("not measured", body)
            self.assertNotIn("0.0%", body)
            self.assertNotIn("None%", body)
        for body in self.render(dict(self.zeros, drop_zone_visible=5)):
            self.assertIn("0.0%", body)
            self.assertIn("checkout: not measured", body)
            self.assertIn("not unique people or payments", body)

    def test_half_open_utc_windows_and_daily_table(self):
        stamps = ["2026-12-18T20:59:59Z", "2026-12-18T21:00:00Z",
                  "2026-12-25T20:59:59Z", "2026-12-25T21:00:00Z",
                  "2026-12-25T21:00:01Z", "2026-12-19T01:30:00+04:00"]
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "events.jsonl"
            path.write_text("\n".join(json.dumps({"event":"file_anchored", "ts":t})
                                      for t in stamps))
            totals, by_day, scanned = self.mod._rollup(path, self.now, 7)
        self.assertEqual(scanned, 6)
        self.assertEqual(totals["file_anchored"], 3)
        self.assertEqual(set(by_day), {"2026-12-18", "2026-12-25"})
        self.assertEqual(sum(v["file_anchored"] for v in by_day.values()), 3)
        for body in self.render(totals, by_day, scanned):
            self.assertIn("[2026-12-18T21:00:00+00:00, 2026-12-25T21:00:00+00:00) UTC",body)
            self.assertIn("[2026-11-25T21:00:00+00:00, 2026-12-25T21:00:00+00:00) UTC",body)
            self.assertEqual(body.count("partial UTC day"), 2)
            for i in range(8):
                self.assertIn(f"2026-12-{18+i:02d}",body)
        text, html = self.render(totals, by_day, scanned)
        self.assertIn("2026-12-18  visible=0  anchored=2",text)
        self.assertIn("2026-12-18 (partial UTC day)</td>",html)
        self.assertIn("2026-12-25 (partial UTC day)</td>",html)

    def test_corrupt_rows_and_unusable_funnel_timestamps_suppress_totals(self):
        valid = json.dumps({"event": "file_anchored", "ts": "2026-12-25T20:00:00Z"})
        cases = [
            "{invalid", "[]", "{}", '{"event": 17}',
            '{"event":"file_anchored"}',
            '{"event":"file_anchored","ts":"not-a-date"}',
            '{"event":"file_anchored","ts":"2026-12-25T20:59:59"}',
            '{"event":"file_anchored","ts":"0001-01-01T00:00:00+01:00"}',
        ]
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "events.jsonl"
            for bad in cases:
                for payload in (bad, valid + "\n" + bad):
                    with self.subTest(payload=payload):
                        path.write_text(payload)
                        totals, days, scanned = self.mod._rollup(path, self.now, 7)
                        self.assertIsNone(scanned)
                        for body in self.render(totals, days, scanned):
                            self.assertIn("Source unavailable", body)
                            self.assertNotIn("Drop zone visible", body)
                            self.assertNotIn("0.0%", body)
            # The file also holds unrelated analytics. Those do not count as
            # funnel events, but a recognizable unrelated event is not corruption.
            path.write_text(json.dumps({"event":"page_view","ts":"2026-12-25T20:00:00Z"}))
            totals, days, scanned = self.mod._rollup(path, self.now, 7)
            self.assertEqual(scanned, 1)
            self.assertEqual(totals, self.zeros)
            self.assertEqual(days, {})

    def test_retained_windows_and_daily_observation_state(self):
        # A retention marker inside 7d invalidates the 7d ratios even when
        # the retained subset has nonzero denominators. A marker between
        # 7d and 30d invalidates only the broader window.
        counts = dict(self.zeros, drop_zone_visible=2, file_anchored=1)
        data = {"2026-12-25": counts}
        for stamp, present, full7, full30 in (
            (None, False, True, True),
            ("2026-12-18T21:00:00Z", True, True, False),
            ("2026-12-15T00:00:00Z", True, True, False),
            ("2026-12-23T21:00:00Z", True, False, False),
            (None, True, False, False),
            ("not-a-date", True, False, False),
            ("2026-12-15T00:00:00", True, False, False),
            ("0001-01-01T00:00:00+01:00", True, False, False),
        ):
            with self.subTest(stamp=stamp,present=present):
                kw = dict(now_utc=self.now, totals_7d=counts, per_day_7d=data,
                          totals_30d=counts, events_scanned=3, kept_from=stamp, marker_present=present)
                for fmt in (self.mod._format_text_body, self.mod._format_html_body):
                    body = fmt(**kw)
                    self.assertEqual("50.0%" in body, full7)
                    self.assertEqual("7-day retained counts (lower bound)" in body, not full7)
                    self.assertEqual("30-day retained counts (lower bound)" in body, not full30)
                    self.assertIn("Paid conversion is not measured", body)
                    if not full7:
                        self.assertNotIn("2026-12-19  visible=0", body)
                        self.assertIn("not measured", body)
                        self.assertIn("lower bound", body)
                    if present and stamp == "2026-12-23T21:00:00Z":
                        self.assertIn("partial retained day", body)
                        retained = fmt(**{**kw, "per_day_7d": {"2026-12-23": counts}})
                        self.assertIn("retained lower bound", retained)

    def test_dry_run_uses_one_snapshot_across_atomic_replace(self):
        import contextlib
        import io
        from unittest.mock import patch
        observed = []
        class FrozenDateTime(_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return self.now.astimezone(tz) if tz else self.now.replace(tzinfo=None)
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "events.jsonl"
            path.write_text(json.dumps({"event": "file_anchored", "ts": "2026-12-24T21:00:00Z"}) + "\n")
            replacement = pathlib.Path(td) / "next.jsonl"
            replacement.write_text(json.dumps({"event":"_compacted", "oldest_kept_ts":"2026-12-25T20:00:00Z"}) + "\n")
            real_open = pathlib.Path.open
            def opened(obj, *args, **kw):
                f = real_open(obj, *args, **kw)
                if obj == path:
                    observed.append(1)
                    if len(observed) == 1:
                        replacement.replace(path)
                return f
            with patch.object(self.mod, "EVENTS_PATH", path), patch.object(self.mod, "FOUNDER_EMAIL", "fixture@example.test"), patch.object(self.mod._dt, "datetime", FrozenDateTime), patch.object(pathlib.Path, "open", opened), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(self.mod.main(["--dry-run"]), 0)
            self.assertEqual(observed, [1])
            self.assertEqual(out.getvalue().count("File anchored:     1"), 2)
            self.assertNotIn("ledger was compacted", out.getvalue())

    def test_midnight_has_seven_full_dates(self):
        midnight = self.now.replace(hour=0)
        rows = list(self.mod._daily_dates(midnight))
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0], ("2026-12-18", False))
        self.assertEqual(rows[-1], ("2026-12-24", False))

    def test_missing_or_invalid_source_never_reports_zero(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "events.jsonl"
            for payload in (None, b"\xff"):
                if payload is not None:
                    p.write_bytes(payload)
                _, _, scanned = self.mod._rollup(p, self.now, 7)
                self.assertIsNone(scanned)
                for body in self.render(self.zeros, scanned=scanned):
                    self.assertIn("Source unavailable",body)
                    self.assertNotIn("0.0%",body)
                    self.assertNotIn("Drop zone visible",body)
                    self.assertIn("Paid conversion is not measured",body)
            p.write_text("")
            _, _, scanned = self.mod._rollup(p, self.now, 7)
            self.assertEqual(scanned, 0)
            for body in self.render(self.zeros, scanned=scanned):
                self.assertNotIn("Source unavailable",body)
                self.assertIn("recorded browser events",body)


class TestDryRunDoesNotSend(unittest.TestCase):
    """--dry-run prints the email but must never reach mailer._send."""

    def test_dry_run_prints_and_does_not_send(self) -> None:
        # Run via subprocess so the real argv parser executes. The script's
        # mailer import is lazy and only happens on the live-send path, so
        # --dry-run cannot accidentally call out even if RESEND_API_KEY is
        # set on the test machine.
        env = dict(os.environ)
        # Force-disable Resend at the env layer as belt-and-suspenders so a
        # leaked credential in CI cannot send a real email.
        env.pop("RESEND_API_KEY", None)
        # Pin the destination to a non-PII value so this assertion does not
        # depend on whichever ORPHO_FOUNDER_EMAIL is set on the dev box.
        env["ORPHO_FOUNDER_EMAIL"] = "founder@example.test"
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--dry-run"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            cwd=str(REPO),
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        # Dry-run prints SUBJECT / TO / TEXT block on stdout.
        self.assertIn("SUBJECT: Orphograph weekly funnel digest", proc.stdout)
        self.assertIn("TO: founder@example.test", proc.stdout)
        self.assertIn("---- TEXT ----", proc.stdout)
        self.assertIn("Totals (last 7 days):", proc.stdout)
        # The inert mailer log marker MUST NOT appear — mailer is never imported.
        self.assertNotIn("[email:inert]", proc.stderr)
        self.assertNotIn("[email:inert]", proc.stdout)


class TestIdempotencyGuard(unittest.TestCase):
    """If the state file says today, the script refuses to re-send."""

    def test_state_file_with_today_blocks_send(self) -> None:
        mod = _load_module()
        today = _dt.date.today()

        with tempfile.TemporaryDirectory() as td:
            state_path = pathlib.Path(td) / ".funnel_digest_last_run"
            state_path.write_text(today.isoformat(), encoding="utf-8")
            # Unit-level: function returns True for today.
            self.assertTrue(mod._already_ran_today(state_path, today))
            # And False for any other date.
            self.assertFalse(
                mod._already_ran_today(
                    state_path, today - _dt.timedelta(days=1)
                )
            )
            # Missing file -> False.
            missing = pathlib.Path(td) / "nope"
            self.assertFalse(mod._already_ran_today(missing, today))

    def test_main_refuses_when_state_says_today(self) -> None:
        """Run the script with the real state path stamped to today.

        Back up any existing state file so the test does not clobber a
        live deployment's idempotency record.
        """
        mod = _load_module()
        # Match the script's clock: main() computes `today` from
        # datetime.now(timezone.utc).date(), so the state file must be stamped
        # with that SAME UTC date. A local date() flakes in UTC-behind zones
        # (e.g. an AST evening is already the next UTC day); CI (UTC) agreed,
        # which is why this only ever broke on a local run.
        today = _dt.datetime.now(_dt.timezone.utc).date()
        state_path = mod.STATE_PATH

        backup: bytes | None = None
        existed = state_path.exists()
        if existed:
            backup = state_path.read_bytes()
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(today.isoformat(), encoding="utf-8")

            env = dict(os.environ)
            env.pop("RESEND_API_KEY", None)
            proc = subprocess.run(
                [sys.executable, str(SCRIPT)],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
                cwd=str(REPO),
            )
            # Returns 0 (no-op) and logs the refusal.
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("already sent", proc.stderr)
            # And — critically — never prints the dry-run body or hits the mailer.
            self.assertNotIn("SUBJECT: Orphograph weekly funnel digest", proc.stdout)
            self.assertNotIn("[email:inert]", proc.stderr)
        finally:
            if existed and backup is not None:
                state_path.write_bytes(backup)
            else:
                try:
                    state_path.unlink()
                except FileNotFoundError:
                    pass


if __name__ == "__main__":
    unittest.main()
