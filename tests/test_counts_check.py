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


def test_invalid_rows_and_refund_categories_are_counted(tmp_path, monkeypatch):
    monkeypatch.setenv("ORPHO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ORPHO_PROCESSED_EVENTS", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("ORPHO_CREDIT_LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    (tmp_path / "events.jsonl").write_text(
        "\n"
        "not-json\n"
        "[1, 2]\n"
        + json.dumps({"event_id": "evt_PLANTEDSECRET99", "result": "nope"}) + "\n"
        + json.dumps({"result": {"event_type": "charge.refunded"}}) + "\n"
        + json.dumps({"result": {"event_type": "charge.dispute.created"}}) + "\n"
        + json.dumps({"result": {"event_type": "invoice.paid"}}) + "\n"
        + json.dumps({"result": {"ok": True}}) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "ledger.jsonl").write_text("{\n", encoding="utf-8")
    import counts_check
    counts = counts_check.compute()
    _assert_counts_only(counts)
    assert counts["stripe_processed_events_rows"] == 7
    assert counts["stripe_processed_events_invalid_rows"] == 2
    assert counts["event_invalid_result"] == 1
    assert counts["event_refund"] == 1
    assert counts["event_dispute"] == 1
    assert counts["event_other"] == 2
    assert counts["credit_ledger_invalid_rows"] == 1
    assert counts["stripe_scan_complete"] == 0


def test_unreadable_events_file_sets_check_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("ORPHO_DATA_DIR", str(tmp_path))
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("ORPHO_PROCESSED_EVENTS", str(path))
    monkeypatch.setenv("ORPHO_CREDIT_LEDGER", str(tmp_path / "missing-ledger.jsonl"))
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    path.write_text("{}\n", encoding="utf-8")
    path.chmod(0)
    try:
        import counts_check
        counts = counts_check.compute()
    finally:
        path.chmod(0o644)
    _assert_counts_only(counts)
    assert counts["check_failed"] == 1
    assert counts["stripe_processed_events_exists"] == 1


def test_compute_failure_sets_check_failed(monkeypatch):
    import counts_check

    def boom():
        raise RuntimeError("cs_planted_session_id")

    monkeypatch.setattr(counts_check, "_ledger_paths", boom)
    counts = counts_check.compute()
    _assert_counts_only(counts)
    assert counts["check_failed"] == 1


def test_existing_ledger_is_used_for_stripe_correlation(tmp_path, monkeypatch):
    monkeypatch.setenv("ORPHO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ORPHO_PROCESSED_EVENTS", str(tmp_path / "events.jsonl"))
    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("ORPHO_CREDIT_LEDGER", str(ledger))
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_counts_dummy")
    ledger.write_text(json.dumps({
        "claim_code": "pk_plantedclaimcode",
        "email": "planted@example.test",
        "credits_delta": 25,
        "source": "stripe:cs_planted_session_id",
    }) + "\n", encoding="utf-8")
    import counts_check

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

    monkeypatch.setattr(counts_check, "_stripe_events", fake_events)
    counts = counts_check.compute()
    _assert_counts_only(counts)
    assert counts["credit_ledger_exists"] == 1
    assert counts["stripe_scan_complete"] == 1
    assert counts["reconciliation_lost"] == 0
    assert counts["stripe_checkout_sessions"] == 1


def test_rate_limit_without_cache_reports_retry_after():
    import counts_check
    saved_cache = counts_check.CACHE_SEC
    saved_max = counts_check.RATE_MAX_COMPUTES
    counts_check.reset_for_tests()
    try:
        counts_check.RATE_MAX_COMPUTES = 1
        first, retry = counts_check.snapshot()
        assert first is not None and retry == 0
        counts_check._cached = None
        counts_check.CACHE_SEC = 0
        second, retry_after = counts_check.snapshot()
        assert second is None
        assert type(retry_after) is int and retry_after >= 1
    finally:
        counts_check.CACHE_SEC = saved_cache
        counts_check.RATE_MAX_COMPUTES = saved_max
        counts_check.reset_for_tests()


def test_quarantine_read_error_sets_check_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("ORPHO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ORPHO_PROCESSED_EVENTS", str(tmp_path / "missing-events.jsonl"))
    monkeypatch.setenv("ORPHO_CREDIT_LEDGER", str(tmp_path / "missing-ledger.jsonl"))
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    (tmp_path / "quarantine").write_text("not-a-directory\n", encoding="utf-8")
    import counts_check
    counts = counts_check.compute()
    _assert_counts_only(counts)
    assert counts["quarantine_exists"] == 1
    assert counts["check_failed"] == 1


def test_stripe_events_wrapper_uses_reconciler_fetch(monkeypatch):
    import counts_check
    seen = {}

    class FakeRec:
        @staticmethod
        def fetch_events(secret_key, since_unix):
            seen["secret"] = secret_key
            seen["since"] = since_unix
            return []

    monkeypatch.setattr(counts_check, "_load_reconcile", lambda: FakeRec)
    assert counts_check._stripe_events("sk_test_counts_dummy") == []
    assert seen["secret"] == "sk_test_counts_dummy"
    assert type(seen["since"]) is int


def test_expired_compute_times_leave_the_rate_window():
    import counts_check
    counts_check.reset_for_tests()
    counts_check._compute_times.append(counts_check.time.monotonic() - 10_000)
    assert counts_check._rate_limited_locked(counts_check.time.monotonic()) is False
    assert counts_check._compute_times == []
    counts_check.reset_for_tests()


def test_non_integer_count_values_are_zeroed():
    import counts_check
    cleaned = counts_check._as_counts({"check_failed": "nope", "credit_ledger_rows": True})
    assert cleaned["check_failed"] == 0
    assert cleaned["credit_ledger_rows"] == 1
    _assert_counts_only(cleaned)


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
