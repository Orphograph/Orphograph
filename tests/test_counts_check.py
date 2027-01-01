"""TEMPORARY counts-only reconciliation endpoint.

Wrong or missing X-Counts-Key must 404. A correct key returns integer counts
only. A missing credit ledger is treated as empty and reported missing.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import _srv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))

ROUTE = "/api/internal/counts-check"
TEST_TOKEN = "counts-check-test-token"
PLANTED = (
    "evt_PLANTEDSECRET99",
    "cs_planted_session_id",
    "planted@example.test",
    "pk_plantedclaimcode",
    "plantedreceiptid01",
    TEST_TOKEN,
)
ID_LIKE = re.compile(
    r"(?i)(cs_|evt_|cus_|pi_|sub_|ch_|in_|pk_|@[a-z0-9.-]+\.[a-z]{2,})"
)

_MODULES = (
    "app", "engine", "auth", "rate_limit", "credits", "stats",
    "health", "counts_check", "subscriptions", "teams", "stripe_webhook",
    "mailer", "api_keys", "affiliate", "newsletter", "waitlist",
    "blog", "unsubscribe", "gdpr", "public_config",
    "receipt_export", "stripe_api", "analytics", "file_lock",
    "reconcile_stripe_ledger",
)


def _evict() -> dict:
    saved = {m: sys.modules[m] for m in list(sys.modules) if m in _MODULES}
    for name in list(sys.modules):
        if name in _MODULES:
            sys.modules.pop(name, None)
    return saved


def _restore(saved: dict) -> None:
    for name in list(sys.modules):
        if name in _MODULES:
            sys.modules.pop(name, None)
    sys.modules.update(saved)


def _start(data_dir: Path):
    os.environ["ORPHO_DATA_DIR"] = str(data_dir)
    os.environ["ORPHO_CREDIT_LEDGER"] = str(data_dir / "credit_ledger.jsonl")
    os.environ["ORPHO_PROCESSED_EVENTS"] = str(data_dir / "stripe_processed_events.jsonl")
    os.environ["HOST"] = "127.0.0.1"
    os.environ["PORT"] = "0"
    os.environ["ORPHO_COOKIE_SECURE"] = "0"
    os.environ.pop("STRIPE_SECRET_KEY", None)
    os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
    import app
    import counts_check
    counts_check.COUNTS_KEY_SHA256 = hashlib.sha256(TEST_TOKEN.encode("utf-8")).hexdigest()
    counts_check.reset_for_tests()
    server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}", counts_check


def _stop(server) -> None:
    server.shutdown()
    server.server_close()


_ENV_KEYS = (
    "ORPHO_DATA_DIR", "ORPHO_CREDIT_LEDGER", "ORPHO_PROCESSED_EVENTS",
    "HOST", "PORT", "ORPHO_COOKIE_SECURE", "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
)


@pytest.fixture()
def harness(tmp_path):
    saved_mods = _evict()
    saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
    server = None
    try:
        server, base, counts_check = _start(tmp_path)
        yield tmp_path, base, counts_check
    finally:
        if server is not None:
            _stop(server)
        _restore(saved_mods)
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _assert_counts_only(payload: dict) -> None:
    import counts_check
    assert set(payload) == set(counts_check.COUNT_KEYS)
    blob = json.dumps(payload)
    for planted in PLANTED:
        assert planted not in blob
    assert ID_LIKE.search(blob) is None
    for key, value in payload.items():
        assert isinstance(key, str)
        assert type(value) is int


def test_missing_key_is_404(harness):
    _data, base, _mod = harness
    status, _body, _headers = _srv.request(base, ROUTE)
    assert status == 404


def test_wrong_key_is_404(harness):
    _data, base, _mod = harness
    status, body, _headers = _srv.request(
        base, ROUTE, headers={"X-Counts-Key": "definitely-wrong"})
    assert status == 404
    text = body if isinstance(body, str) else body.decode("utf-8", "replace")
    assert "definitely-wrong" not in text
    assert "counts-check" not in text.lower()


def test_non_ascii_key_is_404_not_a_dropped_connection(tmp_path):
    for base in _srv.server_processes(tmp_path, stub_calendars=True):
        raw = _srv.raw_request(base, ROUTE, headers="X-Counts-Key: caf\xe9\r\n")
        assert raw, "the server closed the connection without answering"
        assert int(raw.split(b" ", 2)[1]) == 404


def test_correct_key_returns_counts_only(harness):
    data, base, _mod = harness
    (data / "stripe_processed_events.jsonl").write_text(
        json.dumps({
            "event_id": "evt_PLANTEDSECRET99",
            "result": {
                "claim_code_minted": True,
                "event_type": "checkout.session.completed",
                "email": "planted@example.test",
            },
        }) + "\n"
        + json.dumps({
            "event_id": "evt_PLANTEDSECRET99b",
            "result": {"subscription_event": True},
        }) + "\n",
        encoding="utf-8",
    )
    (data / "credit_ledger.jsonl").write_text(
        json.dumps({
            "claim_code": "pk_plantedclaimcode",
            "email": "planted@example.test",
            "credits_delta": 25,
            "source": "stripe:cs_planted_session_id",
        }) + "\n",
        encoding="utf-8",
    )
    batch = data / "quarantine" / "removed-20260101" / "receipts" / "plantedreceiptid01"
    batch.mkdir(parents=True)

    status, body, headers = _srv.request(
        base, ROUTE, headers={"X-Counts-Key": TEST_TOKEN})
    assert status == 200
    assert "json" in headers.get("Content-Type", "")
    payload = json.loads(body)
    _assert_counts_only(payload)
    assert payload["stripe_processed_events_exists"] == 1
    assert payload["stripe_processed_events_rows"] == 2
    assert payload["event_claim_code_minted"] == 1
    assert payload["event_subscription_event"] == 1
    assert payload["credit_ledger_exists"] == 1
    assert payload["credit_ledger_rows"] == 1
    assert payload["quarantine_removed_receipts"] == 1
    assert payload["stripe_key_present"] == 0
    assert payload["stripe_scan_complete"] == 0


def test_missing_ledger_is_reported_empty(harness):
    data, base, counts_check = harness
    (data / "stripe_processed_events.jsonl").write_text(
        json.dumps({
            "event_id": "evt_PLANTEDSECRET99",
            "result": {"ignored": True, "event_type": "invoice.paid"},
        }) + "\n",
        encoding="utf-8",
    )
    assert not (data / "credit_ledger.jsonl").exists()

    os.environ["STRIPE_SECRET_KEY"] = "sk_test_counts_dummy"
    counts_check.reset_for_tests()

    def fake_events(_secret):
        return [{
            "id": "evt_PLANTEDSECRET99",
            "type": "checkout.session.completed",
            "data": {"object": {
                "id": "cs_planted_session_id",
                "mode": "payment",
                "payment_status": "paid",
            }},
        }]

    counts_check._stripe_events = fake_events
    status, body, _headers = _srv.request(
        base, ROUTE, headers={"X-Counts-Key": TEST_TOKEN})
    assert status == 200
    payload = json.loads(body)
    _assert_counts_only(payload)
    assert payload["credit_ledger_exists"] == 0
    assert payload["credit_ledger_rows"] == 0
    assert payload["event_ignored"] == 1
    assert payload["stripe_key_present"] == 1
    assert payload["stripe_scan_complete"] == 1
    assert payload["stripe_checkout_sessions"] == 1
    assert payload["reconciliation_lost"] == 1


def test_stripe_scan_failure_reports_incomplete_without_ids(harness):
    _data, base, counts_check = harness
    os.environ["STRIPE_SECRET_KEY"] = "sk_test_counts_dummy"
    counts_check.reset_for_tests()

    def boom(_secret):
        raise RuntimeError("cs_planted_session_id evt_PLANTEDSECRET99")

    counts_check._stripe_events = boom
    status, body, _headers = _srv.request(
        base, ROUTE, headers={"X-Counts-Key": TEST_TOKEN})
    assert status == 200
    payload = json.loads(body)
    _assert_counts_only(payload)
    assert payload["stripe_scan_complete"] == 0
    assert payload["check_failed"] == 0


def test_recompute_is_rate_limited_when_cache_is_cold(harness):
    _data, base, counts_check = harness
    counts_check.RATE_MAX_COMPUTES = 0
    counts_check.reset_for_tests()
    status, body, _headers = _srv.request(
        base, ROUTE, headers={"X-Counts-Key": TEST_TOKEN})
    assert status == 429
    payload = json.loads(body)
    assert payload["error"] == "rate limited"
    assert type(payload["retry_after_seconds"]) is int
    assert payload["retry_after_seconds"] >= 1
    blob = json.dumps(payload)
    for planted in PLANTED:
        assert planted not in blob


def test_rate_limit_returns_stale_cache_instead_of_rescanning(harness):
    _data, base, counts_check = harness
    os.environ["STRIPE_SECRET_KEY"] = "sk_test_counts_dummy"
    counts_check.reset_for_tests()
    calls = {"n": 0}

    def fake_events(_secret):
        calls["n"] += 1
        return []

    counts_check._stripe_events = fake_events
    headers = {"X-Counts-Key": TEST_TOKEN}
    status1, body1, _ = _srv.request(base, ROUTE, headers=headers)
    counts_check.CACHE_SEC = 0
    counts_check.RATE_MAX_COMPUTES = 1
    status2, body2, _ = _srv.request(base, ROUTE, headers=headers)
    assert status1 == 200 and status2 == 200
    assert json.loads(body1) == json.loads(body2)
    assert calls["n"] == 1


def test_repeat_call_uses_cache(harness):
    _data, base, counts_check = harness
    os.environ["STRIPE_SECRET_KEY"] = "sk_test_counts_dummy"
    counts_check.reset_for_tests()
    calls = {"n": 0}

    def fake_events(_secret):
        calls["n"] += 1
        return []

    counts_check._stripe_events = fake_events
    headers = {"X-Counts-Key": TEST_TOKEN}
    status1, body1, _ = _srv.request(base, ROUTE, headers=headers)
    status2, body2, _ = _srv.request(base, ROUTE, headers=headers)
    assert status1 == 200 and status2 == 200
    assert json.loads(body1) == json.loads(body2)
    assert calls["n"] == 1


def test_route_is_absent_from_public_docs():
    needles = (ROUTE, "counts-check", "X-Counts-Key")
    public = [
        ROOT / "web" / "openapi.json",
        ROOT / "web" / "llms.txt",
        ROOT / "web" / "sitemap.xml",
        ROOT / "web" / "robots.txt",
        ROOT / "web" / "docs" / "api.html",
    ]
    for path in public:
        text = path.read_text(encoding="utf-8")
        for needle in needles:
            assert needle not in text, f"{needle} found in {path}"


def test_wrong_key_is_not_written_to_the_access_log(tmp_path):
    distinctive = "counts-key-must-not-be-logged-9f3a"
    for base in _srv.server_processes(tmp_path, stub_calendars=True, egress_guard=True):
        status, _body, _headers = _srv.request(
            base, ROUTE, headers={"X-Counts-Key": distinctive})
        assert status == 404
        logs = list(tmp_path.glob("server-*.log"))
        assert logs, "server log missing"
        log = logs[0].read_text(errors="replace")
        assert distinctive not in log
        assert ROUTE in log
