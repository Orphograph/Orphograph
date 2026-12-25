"""test_founder_funnel_endpoint.py — gate /api/founder/funnel.

The endpoint reads data/events.jsonl, filters the 4 funnel events, and
returns per-day counts + 30-day totals + stage conversion rates. Gated by
the shared-secret X-Orpho-Founder header that must match the
ORPHO_FOUNDER_TOKEN env var.

Test classes mirror tests/test_admin_toggles.py: evict app+sibling modules
so the next `import app` re-reads os.environ.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))


_MODULES_TO_EVICT = (
    "app", "engine", "auth", "rate_limit", "credits", "stats",
    "health", "subscriptions", "teams", "stripe_webhook",
    "mailer", "api_keys", "affiliate", "newsletter", "waitlist",
    "blog", "unsubscribe", "gdpr", "public_config",
    "receipt_export", "btc_price", "btc_payments", "stripe_api",
    "og_svg", "qrcode_svg", "badge_svg", "analytics",
    "support_tools", "onboarding", "referrals", "file_lock",
)


def _evict() -> dict:
    saved = {m: sys.modules[m] for m in list(sys.modules.keys()) if m in _MODULES_TO_EVICT}
    for m in list(sys.modules.keys()):
        if m in _MODULES_TO_EVICT:
            sys.modules.pop(m, None)
    return saved


def _restore(saved: dict) -> None:
    for m in list(sys.modules.keys()):
        if m in _MODULES_TO_EVICT:
            sys.modules.pop(m, None)
    for m, mod in saved.items():
        sys.modules[m] = mod


def _start(data_dir: Path):
    os.environ["ORPHO_DATA_DIR"] = str(data_dir)
    os.environ["HOST"] = "127.0.0.1"
    os.environ["PORT"] = "0"
    os.environ["ORPHO_COOKIE_SECURE"] = "0"
    os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
    import app
    from http.server import ThreadingHTTPServer
    server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{port}", app


def _stop(server) -> None:
    server.shutdown()
    server.server_close()


def _get(base: str, path: str, headers: dict | None = None):
    req = urllib.request.Request(base + path, method="GET")
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, (e.read() if hasattr(e, "read") else b""), (
            dict(e.headers) if hasattr(e, "headers") else {}
        )


def _stub_events(data_dir: Path) -> None:
    """Plant a few funnel events plus one non-funnel event for filtering."""
    events_path = data_dir.parent / "data" / "events.jsonl"
    events_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    lines = []
    for offset, ev in [
        (0, "drop_zone_visible"),
        (0, "drop_zone_visible"),
        (0, "file_anchored"),
        (1, "checkout_clicked"),
        (1, "checkout_returned_success"),
        (1, "some_other_event"),  # must be filtered out
    ]:
        ts = (now - timedelta(hours=offset)).isoformat()
        lines.append(json.dumps({"event": ev, "ts": ts}))
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# The endpoint reads the ledger the collector writes: <ORPHO_DATA_DIR>/events.jsonl.
# (It used to read the source tree's data/, so this test planted its stub in the
# repository and restored the original afterwards.)
def _events_path_in(data_dir: Path) -> Path:
    return data_dir / "events.jsonl"


class TestFunnelEndpointTokenUnset(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls._old_env = {k: os.environ.get(k) for k in (
            "ORPHO_FOUNDER_TOKEN", "ORPHO_DATA_DIR",
            "HOST", "PORT", "ORPHO_COOKIE_SECURE",
        )}
        os.environ.pop("ORPHO_FOUNDER_TOKEN", None)
        cls._saved = _evict()
        cls._server, cls._base, cls._app = _start(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        _stop(cls._server)
        cls._tmp.cleanup()
        _restore(cls._saved)
        for k, v in cls._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_no_token_returns_404(self):
        status, _, _ = _get(self._base, "/api/founder/funnel")
        self.assertEqual(status, 404)

    def test_no_token_with_any_header_still_404(self):
        status, _, _ = _get(self._base, "/api/founder/funnel",
                            headers={"X-Orpho-Founder": "anything"})
        self.assertEqual(status, 404)


class TestFunnelEndpointTokenSet(unittest.TestCase):
    TOKEN = "test-funnel-token-xyz789"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls._old_env = {k: os.environ.get(k) for k in (
            "ORPHO_FOUNDER_TOKEN", "ORPHO_DATA_DIR",
            "HOST", "PORT", "ORPHO_COOKIE_SECURE",
        )}
        os.environ["ORPHO_FOUNDER_TOKEN"] = cls.TOKEN

        events = _events_path_in(Path(cls._tmp.name))
        now = datetime.now(timezone.utc)
        stub_lines = []
        for offset, ev in [
            (0, "drop_zone_visible"),
            (0, "drop_zone_visible"),
            (0, "file_anchored"),
            (1, "checkout_clicked"),
            (1, "checkout_returned_success"),
            (1, "some_other_event"),
        ]:
            ts = (now - timedelta(hours=offset)).isoformat()
            stub_lines.append(json.dumps({"event": ev, "ts": ts}))
        events.write_text("\n".join(stub_lines) + "\n", encoding="utf-8")

        cls._saved = _evict()
        cls._server, cls._base, cls._app = _start(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        _stop(cls._server)
        cls._tmp.cleanup()
        _restore(cls._saved)
        for k, v in cls._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_wrong_token_returns_404(self):
        status, _, _ = _get(self._base, "/api/founder/funnel",
                            headers={"X-Orpho-Founder": "WRONG"})
        self.assertEqual(status, 404)

    def test_missing_header_returns_404(self):
        status, _, _ = _get(self._base, "/api/founder/funnel")
        self.assertEqual(status, 404)

    def test_correct_token_returns_funnel_json(self):
        status, body, _ = _get(self._base, "/api/founder/funnel",
                               headers={"X-Orpho-Founder": self.TOKEN})
        self.assertEqual(status, 200)
        data = json.loads(body)
        # Shape contract: per the _handle_founder_funnel implementation.
        self.assertIn("timestamp", data)
        self.assertIn("totals_30d", data)
        self.assertIn("rates_30d_pct", data)
        self.assertIn("events_scanned", data)
        self.assertIn("series_by_day", data)

        totals = data["totals_30d"]
        for ev in ("drop_zone_visible", "file_anchored",
                   "checkout_clicked", "checkout_returned_success"):
            self.assertIn(ev, totals)
            self.assertIsInstance(totals[ev], int)

        # Stub planted 2 + 1 + 1 + 1 of the four funnel events; non-funnel
        # event must be filtered out.
        self.assertGreaterEqual(totals["drop_zone_visible"], 2)
        self.assertGreaterEqual(totals["file_anchored"], 1)
        self.assertGreaterEqual(totals["checkout_clicked"], 1)
        self.assertGreaterEqual(totals["checkout_returned_success"], 1)

        rates = data["rates_30d_pct"]
        for k in ("visible_to_anchored", "anchored_to_checkout"):
            self.assertIsInstance(rates[k], (int, float), f"{k} = {rates[k]!r}")
        for k in ("checkout_to_paid", "visible_to_paid"):
            self.assertIsNone(rates[k])
            self.assertIn("browser return events are not payments", data["unmeasured_reason"][k])

        self.assertIsInstance(data["series_by_day"], list)

    def test_a_rate_with_no_observations_is_null_not_zero(self):
        """NOTHING OBSERVED IS NOT ZERO PERCENT.

        A rate whose denominator is 0 used to render as 0.0. A founder reads
        0% as "nobody converted" — a measurement — when the truth is "nothing
        was measured". The two are opposite signals: one says the funnel is
        broken, the other says the instrument is.

        """
        # An events file with NO funnel events at all — every denominator 0.
        path = _events_path_in(Path(self._tmp.name))
        original = path.read_text(encoding="utf-8") if path.exists() else None
        try:
            path.write_text(
                json.dumps({"event": "some_other_event",
                            "ts": datetime.now(timezone.utc).isoformat()}) + "\n",
                encoding="utf-8")
            status, body, _ = _get(self._base, "/api/founder/funnel",
                                   headers={"X-Orpho-Founder": self.TOKEN})
            self.assertEqual(status, 200)
            data = json.loads(body)
            rates = data["rates_30d_pct"]
            for k in ("visible_to_anchored", "anchored_to_checkout",
                      "checkout_to_paid", "visible_to_paid"):
                self.assertIsNone(
                    rates[k],
                    f"{k} reported {rates[k]!r} with nothing observed — a "
                    "founder reads that as a measured zero")
                self.assertIn(k, data["unmeasured_reason"],
                              f"{k} is null with no reason given")
                self.assertIn("not 0%", data["unmeasured_reason"][k])
        finally:
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(original, encoding="utf-8")


    def test_missing_corrupt_and_empty_source_are_distinct(self):
        path = _events_path_in(Path(self._tmp.name))
        original = path.read_bytes()
        valid = json.dumps({"event": "drop_zone_visible", "ts": datetime.now(timezone.utc).isoformat()}).encode()
        cases = [
            None, b"\xff", b"{invalid", b"[]", b"{}",
            valid + b"\n" + b"{invalid",
            b'{"event":"file_anchored","ts":"not-a-date"}',
            b'{"event":"file_anchored","ts":"2026-12-25T17:00:00"}',
            b'{"event":"file_anchored","ts":"0001-01-01T00:00:00+01:00"}',
        ]
        try:
            for payload in cases:
                with self.subTest(payload=payload):
                    if payload is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(payload)
                    status, body, _ = _get(self._base, "/api/founder/funnel",
                                           headers={"X-Orpho-Founder": self.TOKEN})
                    self.assertEqual(status, 503)
                    data = json.loads(body)
                    self.assertFalse(data["source_available"])
                    self.assertFalse(data["window_complete"])
                    self.assertIsNone(data["events_scanned"])
                    self.assertTrue(all(v is None for v in data["totals_30d"].values()))
                    self.assertTrue(all(v is None for v in data["rates_30d_pct"].values()))
                    self.assertEqual(data["series_by_day"], [])
                    self.assertIn("browser return events are not payments",
                                  data["unmeasured_reason"]["checkout_to_paid"])
            path.write_bytes(b"")
            status, body, _ = _get(self._base, "/api/founder/funnel",
                                   headers={"X-Orpho-Founder": self.TOKEN})
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertTrue(data["source_available"])
            self.assertTrue(data["window_complete"])
            self.assertEqual(data["events_scanned"], 0)
            self.assertTrue(all(v == 0 for v in data["totals_30d"].values()))
            self.assertTrue(all(v is None for v in data["rates_30d_pct"].values()))
        finally:
            path.write_bytes(original)

    def test_founder_rollup_uses_same_utc_window_as_digest(self):
        path = _events_path_in(Path(self._tmp.name))
        original = path.read_bytes()
        now = datetime.now(timezone.utc)
        past = now - timedelta(days=1)
        samples = [
            {"event": "drop_zone_visible", "ts": past.isoformat()},
            {"event": "file_anchored", "ts": past.astimezone(timezone(timedelta(hours=13))).isoformat()},
            {"event": "checkout_clicked", "ts": (now + timedelta(days=1)).isoformat()},
            {"event": "checkout_returned_success", "ts": (now - timedelta(days=31)).isoformat()},
        ]
        try:
            path.write_text("".join(json.dumps(row) + "\n" for row in samples))
            status, body, _ = _get(self._base, "/api/founder/funnel", headers={"X-Orpho-Founder": self.TOKEN})
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertTrue(data["source_available"])
            self.assertEqual(data["totals_30d"], {"drop_zone_visible": 1, "file_anchored": 1,
                                                       "checkout_clicked": 0, "checkout_returned_success": 0})
            self.assertEqual(data["series_by_day"], [{"date": past.date().isoformat(),
                "drop_zone_visible": 1, "file_anchored": 1, "checkout_clicked": 0, "checkout_returned_success": 0}])
            self.assertEqual(data["rates_30d_pct"]["visible_to_anchored"], 100.0)
            self.assertEqual(data["rates_30d_pct"]["anchored_to_checkout"], 0.0)
            self.assertIsNone(data["rates_30d_pct"]["checkout_to_paid"])
        finally:
            path.write_bytes(original)

    def test_compacted_source_retained_counts_are_lower_bounds_not_full_window_ratios(self):
        path = _events_path_in(Path(self._tmp.name))
        original = path.read_bytes()
        now = datetime.now(timezone.utc)
        stamp = (now - timedelta(days=2)).isoformat()
        marker = {"event":"_compacted", "ts":stamp, "oldest_kept_ts":stamp, "dropped_bytes":10, "fixture_unused":"not-exported"}
        try:
            path.write_text(json.dumps(marker) + "\n" +
                            json.dumps({"event":"drop_zone_visible","ts":stamp}) + "\n")
            status, body, _ = _get(self._base, "/api/founder/funnel", headers={"X-Orpho-Founder": self.TOKEN})
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertTrue(data["source_available"])
            self.assertFalse(data["window_complete"])
            self.assertEqual(data["events_scanned"], 1)
            self.assertEqual(data["totals_30d"]["drop_zone_visible"], 1)
            self.assertEqual(data["ledger_compacted"]["oldest_kept_ts"], stamp)
            self.assertNotIn("fixture_unused", data["ledger_compacted"])
            self.assertTrue(all(v is None for v in data["rates_30d_pct"].values()))
            self.assertIn("incomplete", data["unmeasured_reason"]["visible_to_anchored"])
        finally:
            path.write_bytes(original)


def test_founder_dashboard_distinguishes_unavailable_empty_and_retained_counts(tmp_path):
    import subprocess

    driver = tmp_path / "driver.cjs"
    driver.write_text(r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const ids = ["auth-card", "content", "totals", "rates", "series-wrap", "meta",
             "ts", "token", "err", "load-btn"];
const fields = ["drop_zone_visible", "file_anchored", "checkout_clicked",
                "checkout_returned_success"];
function nodes() {
  class Node {
    constructor() { this.children = []; this.text = ""; }
    get firstChild() { return this.children[0]; }
    removeChild(child) { this.children.splice(this.children.indexOf(child), 1); }
    appendChild(child) { this.children.push(child); }
    get textContent() { return this.text + this.children.map(c => c.textContent).join(" "); }
    set textContent(value) { this.text = String(value); }
    setAttribute() {}
    addEventListener(event, fn) { this[event] = fn; }
  }
  const els = Object.fromEntries(ids.map(id => [id, new Node()]));
  els.token.value = "fixture-token";
  els.content.hidden = true;
  return {els, document: {getElementById: id => els[id], createElement: () => new Node()}};
}
const code = fs.readFileSync(process.argv[2], "utf8");
async function run(status, data) {
  const {els, document} = nodes();
  let calls = 0;
  vm.runInNewContext(code, {document, fetch: async (url, options) => {
    assert.equal(url, "/api/founder/funnel");
    assert.equal(options.headers["X-Orpho-Founder"], "fixture-token");
    assert.equal(options.method || "GET", "GET");
    calls++;
    return {status, ok: status === 200, json: async () => data};
  }});
  els["load-btn"].click();
  await new Promise(setImmediate);
  assert.equal(calls, 1);
  return els;
}
(async () => {
  const nulls = Object.fromEntries(fields.map(field => [field, null]));
  const zeros = Object.fromEntries(fields.map(field => [field, 0]));
  const rates = {visible_to_anchored:null, anchored_to_checkout:null,
                 visible_to_paid:null, checkout_to_paid:null};
  const unavailable = await run(503,{source_available:false, window_complete:false,
      totals_30d:nulls, events_scanned:null, rates_30d_pct:rates, series_by_day:[]});
  assert.equal(unavailable.content.hidden,false);
  assert.match(unavailable.totals.textContent,/not measured/);
  assert.doesNotMatch(unavailable.totals.textContent,/\b0\b/);
  assert.match(unavailable.meta.textContent,/events_scanned=not measured/);
  assert.match(unavailable["series-wrap"].textContent,/Source unavailable/);
  const empty = await run(200,{source_available:true, window_complete:true,
      totals_30d:zeros, events_scanned:0, rates_30d_pct:rates, series_by_day:[]});
  assert.match(empty.totals.textContent,/\b0\b/);
  assert.doesNotMatch(empty.totals.textContent,/not measured/);
  assert.match(empty["series-wrap"].textContent,/no funnel events recorded/);
  const retained = await run(200,{source_available:true, window_complete:false,
      totals_30d:{...zeros,drop_zone_visible:1}, events_scanned:1,
      rates_30d_pct:rates, series_by_day:[]});
  assert.match(retained.totals.textContent,/lower bound/);
  assert.match(retained.rates.textContent,/not measured/);
  assert.match(retained["series-wrap"].textContent,/incomplete window/);
  const legacy = await run(200,{window_complete:true, totals_30d:zeros,
      events_scanned:0, rates_30d_pct:{visible_to_anchored:0}, series_by_day:[{date:"fixture"}]});
  assert.match(legacy.totals.textContent,/not measured/);
  assert.match(legacy.meta.textContent,/events_scanned=not measured/);
  assert.match(legacy.rates.textContent,/not measured/);
  assert.match(legacy["series-wrap"].textContent,/Source unavailable/);
  const mixed = await run(200,{source_available:true,window_complete:false,
      totals_30d:zeros,events_scanned:0,rates_30d_pct:{visible_to_anchored:0}});
  assert.match(mixed.rates.textContent,/not measured/);
  const noCompleteness = await run(200,{source_available:true,
      totals_30d:zeros,events_scanned:0,rates_30d_pct:{visible_to_anchored:0}});
  assert.match(noCompleteness.totals.textContent,/lower bound/);
  assert.match(noCompleteness.rates.textContent,/not measured/);
  const denied = await run(404,{});
  assert.equal(denied.content.hidden,true);
  assert.match(denied.err.textContent,/404/);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")
    result = subprocess.run(["node", str(driver), str(ROOT / "web/founder/funnel.js")],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


if __name__ == "__main__":
    unittest.main()


class LpCtaEventTests(unittest.TestCase):
    """lp_cta_clicked is a whitelisted funnel event and the LP wires it up."""

    def test_lp_cta_clicked_in_whitelist(self):
        import app
        self.assertIn("lp_cta_clicked", app.FUNNEL_EVENTS)

    def test_agent_receipts_lp_loads_cta_binder(self):
        html = (ROOT / "web" / "lp" / "agent-receipts.html").read_text()
        self.assertIn('src="/assets/lp-cta.js', html)
        self.assertIn('src="/assets/event.js', html)

    def test_lp_cta_binder_asset_exists_and_calls_orpho_event(self):
        js = (ROOT / "web" / "assets" / "lp-cta.js").read_text()
        self.assertIn('orphoEvent("lp_cta_clicked")', js)
