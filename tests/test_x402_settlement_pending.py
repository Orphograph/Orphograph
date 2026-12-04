"""Finding D1: settlement_pending is non-terminal, never a 502 or a 402.

x402 v2 spec section 9 and CDP's "Settlement Pending and Reconciliation"
guide: the facilitator broadcast the transfer but did not see it confirm in
its synchronous window (CDP: HTTP 500 with a SettleResponse body). The
resource server resends the identical settle request once; if it is still
pending it must record the attempt, make no anchor, never ask for a new
payment, and on the identical resubmission resend the same settle request
(no verify(): the broadcast nonce is spent) and deliver exactly once.

Real HTTP handler (tests/_srv.py), mock facilitator; plus in-process unit
tests of the HTTP 500 body path through the real urllib code.
"""
from __future__ import annotations

import base64
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

import _srv
from test_x402_payment_flow import (
    HASH_A, HASH_B, X402_ENV, _exhaust_free_tier, _ledger_rows, _post,
    _receipts_on_disk_for, _settled_rows, _signed_payload, x402_const,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import x402  # noqa: E402

PAID = "/api/anchor/paid"
SITE = "https://orphograph.example.test"
ENV = {**X402_ENV, "SITE_URL": SITE}


@pytest.fixture()
def server(tmp_path):
    yield from _srv.server_processes(tmp_path, stub_calendars=True, egress_guard=True, **ENV)


def _quote(base):
    s, _h, body = _post(base, PAID, {"hash_hex": HASH_A})
    assert s == 402, body
    return body


def _paid_header(quote, *, nonce, outcome):
    payment = _signed_payload(nonce=nonce, outcome=outcome)
    payment["resource"] = dict(quote["resource"])
    payment["accepted"] = json.loads(json.dumps(quote["accepts"][0]))
    return {x402_const.PAYMENT_SIGNATURE_HEADER:
            base64.b64encode(json.dumps(payment).encode()).decode()}


def _pending_rows(tmp_path):
    return [r for r in _ledger_rows(tmp_path) if r.get("reason") == x402.SETTLEMENT_PENDING]


def _refund_rows(tmp_path):
    return [r for r in _ledger_rows(tmp_path) if r.get("reason") == x402.REFUND_OWED]


def test_pending_once_is_resent_and_delivered_in_one_request(server, tmp_path):
    quote = _quote(server)
    h = _paid_header(quote, nonce="0x" + "71" * 32, outcome="settle_pending_once")
    s, _hd, b = _post(server, PAID, {"hash_hex": HASH_A}, h)
    assert s == 200, b
    assert b["receipt_id"]
    assert len(_settled_rows(tmp_path)) == 1
    assert [r["tx_hash"] for r in _pending_rows(tmp_path)] == [_settled_rows(tmp_path)[0]["tx_hash"]]


def test_still_pending_is_503_retryable_with_attempt_row_and_no_anchor(server, tmp_path):
    quote = _quote(server)
    h = _paid_header(quote, nonce="0x" + "72" * 32, outcome="settle_pending")
    s, hd, b = _post(server, PAID, {"hash_hex": HASH_A}, h)
    assert s == 503, b
    assert b["x402_settlement_pending"] is True
    assert b["x402_transaction"].startswith("0xmockpending")
    assert hd["Retry-After"] == str(b["retry_after_seconds"])
    assert "Do not sign a fresh" in b["hint"]
    rows = _pending_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["settled"] is False
    assert rows[0]["tx_hash"] == b["x402_transaction"]
    assert _settled_rows(tmp_path) == []
    assert not _receipts_on_disk_for(tmp_path, HASH_A)
    # Still pending on the identical resubmission: still 503, never 402/502.
    s, _hd, b = _post(server, PAID, {"hash_hex": HASH_A}, h)
    assert s == 503 and b["x402_settlement_pending"] is True
    assert _settled_rows(tmp_path) == []
    assert not _receipts_on_disk_for(tmp_path, HASH_A)


def test_identical_resubmission_resends_settle_and_delivers_once(server, tmp_path):
    quote = _quote(server)
    h = _paid_header(quote, nonce="0x" + "73" * 32, outcome="settle_pending_twice")
    s, _hd, b = _post(server, PAID, {"hash_hex": HASH_A}, h)
    assert s == 503 and b["x402_settlement_pending"] is True
    tx = b["x402_transaction"]
    # The mock's verify() refuses a broadcast nonce, as the chain would; a
    # 200 here proves the resubmission went straight to settle().
    s, hd, b = _post(server, PAID, {"hash_hex": HASH_A}, h)
    assert s == 200, b
    settled = _settled_rows(tmp_path)
    assert len(settled) == 1 and settled[0]["tx_hash"] == tx
    resp = json.loads(base64.b64decode(hd[x402_const.PAYMENT_RESPONSE_HEADER]))
    assert resp["transaction"] == tx and resp["success"] is True
    assert len(_receipts_on_disk_for(tmp_path, HASH_A)) == 1
    # A third identical send is a replay of the delivered anchor, not a charge.
    s, _hd, b2 = _post(server, PAID, {"hash_hex": HASH_A}, h)
    assert s == 200 and b2["receipt_id"] == b["receipt_id"]
    assert len(_settled_rows(tmp_path)) == 1


@pytest.mark.parametrize(("outcome", "retries"), [
    ("settle_pending_then_timeout", 1),
    ("settle_pending_then_two_timeouts", 2),
])
def test_lost_reconciliation_response_can_recover_original_transaction(server, tmp_path,
                                                                       outcome, retries):
    quote = _quote(server)
    headers = _paid_header(quote, nonce="0x" + "79" * 32, outcome=outcome)
    body = {"hash_hex": HASH_A}
    original_tx = None
    for _ in range(retries):
        status, response_headers, response = _post(server, PAID, body, headers)
        assert status == 503, response
        assert response["x402_settlement_pending"] is True
        assert response_headers["Retry-After"] == str(response["retry_after_seconds"])
        assert "fresh authorization" in response["hint"]
        assert "x402_refund_review" not in response and "x402_refund_owed" not in response
        original_tx = original_tx or response["x402_transaction"]
        assert response["x402_transaction"] == original_tx
        assert original_tx.startswith("0xmockpending")
        assert not _refund_rows(tmp_path)
        assert not _settled_rows(tmp_path)
        assert not _receipts_on_disk_for(tmp_path, HASH_A)
    assert [row["tx_hash"] for row in _pending_rows(tmp_path)] == [original_tx]
    assert all(row["settled"] is False for row in _pending_rows(tmp_path))

    status, response_headers, delivered = _post(server, PAID, body, headers)
    assert status == 200, delivered
    payment = json.loads(base64.b64decode(response_headers[x402_const.PAYMENT_RESPONSE_HEADER]))
    assert payment["success"] is True and payment["transaction"] == original_tx
    status, _, replayed = _post(server, PAID, body, headers)
    assert status == 200
    assert replayed["x402_replay"] is True
    assert replayed["receipt_id"] == delivered["receipt_id"]
    assert [row["tx_hash"] for row in _settled_rows(tmp_path)] == [original_tx]
    assert len(_receipts_on_disk_for(tmp_path, HASH_A)) == 1
    assert not _refund_rows(tmp_path)


def test_pending_payload_with_a_different_body_is_not_resent(server, tmp_path):
    quote = _quote(server)
    h = _paid_header(quote, nonce="0x" + "74" * 32, outcome="settle_pending_twice")
    s, _hd, _b = _post(server, PAID, {"hash_hex": HASH_A}, h)
    assert s == 503
    # Same payment, different body: not the request that is pending. It goes
    # through verify(), which refuses the broadcast nonce, and the refusal
    # says an earlier attempt exists instead of "nothing was charged".
    s, _hd, b = _post(server, PAID, {"hash_hex": HASH_B}, h)
    assert s == 402, b
    assert b.get("x402_earlier_attempt") is True
    assert _settled_rows(tmp_path) == []


def test_pending_then_explicit_failure_requires_review_and_retry_is_idempotent(server, tmp_path):
    quote = _quote(server)
    h = _paid_header(quote, nonce="0x" + "77" * 32, outcome="settle_pending_then_fail")
    s, _hd, b = _post(server, PAID, {"hash_hex": HASH_A}, h)
    assert s == 503, b
    assert b["x402_refund_review"] is True
    assert b["x402_transaction"].startswith("0xmockpending")
    assert "moved no money" not in b["hint"]
    assert "need office review" in b["hint"]
    assert "x402_refund_owed" not in b
    assert "fresh authorization" in b["hint"]
    assert len(_refund_rows(tmp_path)) == 1
    assert _refund_rows(tmp_path)[0]["settled"] is False
    assert _refund_rows(tmp_path)[0]["tx_hash"] == b["x402_transaction"]
    assert _settled_rows(tmp_path) == []
    assert not _receipts_on_disk_for(tmp_path, HASH_A)
    # Identical retries report the same recorded state and do not settle again.
    for _ in range(2):
        s2, _hd2, b2 = _post(server, PAID, {"hash_hex": HASH_A}, h)
        assert s2 == 503 and b2["x402_refund_review"] is True
        assert b2["x402_transaction"] == b["x402_transaction"]
    assert len(_refund_rows(tmp_path)) == 1
    assert _settled_rows(tmp_path) == []
    assert not _receipts_on_disk_for(tmp_path, HASH_A)


def test_plain_settle_failure_is_not_refund_review(server, tmp_path):
    quote = _quote(server)
    h = _paid_header(quote, nonce="0x" + "78" * 32, outcome="settle_fail")
    s, _hd, b = _post(server, PAID, {"hash_hex": HASH_A}, h)
    assert s == 402, b
    assert b.get("x402_refund_review") is not True
    assert _refund_rows(tmp_path) == []
    assert not _receipts_on_disk_for(tmp_path, HASH_A)


def test_legacy_route_pending_is_also_503_not_502(server, tmp_path):
    _exhaust_free_tier(server)
    payment = _signed_payload(nonce="0x" + "75" * 32, outcome="settle_pending")
    h = {x402_const.PAYMENT_SIGNATURE_HEADER:
         base64.b64encode(json.dumps(payment).encode()).decode()}
    s, _hd, b = _post(server, "/api/anchor", {"hash_hex": HASH_A}, h)
    assert s == 503, b
    assert b["x402_settlement_pending"] is True
    assert len(_pending_rows(tmp_path)) == 1


def test_unexpected_settle_answer_records_an_attempt(server, tmp_path):
    quote = _quote(server)
    h = _paid_header(quote, nonce="0x" + "76" * 32, outcome="settle_http_error")
    s, _hd, b = _post(server, PAID, {"hash_hex": HASH_A}, h)
    assert s == 502, b
    assert b["x402_earlier_attempt"] is True
    rows = [r for r in _ledger_rows(tmp_path) if r.get("reason") == x402.UNEXPECTED_ANSWER_REASON]
    assert len(rows) == 1 and rows[0]["settled"] is False
    assert not _receipts_on_disk_for(tmp_path, HASH_A)


# ── in-process: the CDP HTTP 500 body through the real urllib path ─────────

class _Resp(io.BytesIO):
    def __init__(self, body: dict, headers=None):
        super().__init__(json.dumps(body).encode())
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(url, code, body):
    return urllib.error.HTTPError(url, code, "err", {}, io.BytesIO(json.dumps(body).encode()))


PENDING_BODY = {"success": False, "errorReason": "settlement_pending",
                "transaction": "0x" + "ab" * 32, "network": "eip155:8453"}


@pytest.fixture()
def real_backend(monkeypatch):
    monkeypatch.delenv("ORPHO_X402_BACKEND", raising=False)
    monkeypatch.setenv("ORPHO_X402_FACILITATOR_URL", "https://facilitator.example.test")
    calls = []
    yield calls


def test_cdp_http_500_pending_body_is_resent_once_then_returned(real_backend, monkeypatch):
    calls = real_backend

    def fake_urlopen(req, timeout):
        calls.append((req.full_url, json.loads(req.data)))
        raise _http_error(req.full_url, 500, PENDING_BODY)

    monkeypatch.setattr(x402.urllib.request, "urlopen", fake_urlopen)
    out = x402.settle({"x402Version": 2, "payload": {}}, {"network": "eip155:8453"})
    assert x402.is_settlement_pending(out)
    assert out["transaction"] == PENDING_BODY["transaction"]
    assert len(calls) == 2 and calls[0] == calls[1]   # identical resend, once
    assert all(u.endswith("/settle") for u, _ in calls)


@pytest.mark.parametrize("facilitator_network", ["eip155:8453", "base"])
def test_pending_then_success_on_the_resend(real_backend, monkeypatch, facilitator_network):
    calls = real_backend
    ok = {"success": True, "transaction": PENDING_BODY["transaction"],
          "network": facilitator_network}

    def fake_urlopen(req, timeout):
        calls.append(req.full_url)
        if len(calls) == 1:
            raise _http_error(req.full_url, 500, {**PENDING_BODY, "network": facilitator_network})
        return _Resp(ok)

    monkeypatch.setattr(x402.urllib.request, "urlopen", fake_urlopen)
    assert x402.settle({"x402Version": 2, "payload": {}}, {"network": "eip155:8453"}) == {
        **ok, "network": "eip155:8453"}
    assert len(calls) == 2


def test_pending_then_http_error_remains_pending_with_original_transaction(real_backend, monkeypatch):
    calls = real_backend

    def fake_urlopen(req, timeout):
        calls.append(json.loads(req.data))
        if len(calls) == 1:
            raise _http_error(req.full_url, 500, PENDING_BODY)
        raise _http_error(req.full_url, 400, {"success": False, "errorReason": "unexpected_settle_error"})

    monkeypatch.setattr(x402.urllib.request, "urlopen", fake_urlopen)
    out = x402.settle({"x402Version": 2, "payload": {}}, {"network": "eip155:8453"})
    assert x402.is_settlement_pending(out)
    assert "refundReview" not in out
    assert out["success"] is False
    assert out["transaction"] == PENDING_BODY["transaction"]
    assert len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.parametrize("response", [
    [],
    {"success": False, "errorReason": "indeterminate", "transaction": "",
     "network": "eip155:8453"},
    {"success": False, "errorReason": "settlement_pending", "transaction": "",
     "network": "eip155:8453"},
    {"success": False, "errorReason": "invalid_exact_evm_nonce_already_used",
     "transaction": PENDING_BODY["transaction"], "network": "eip155:8453"},
    {"success": False, "errorReason": "settle_exact_evm_transaction_confirmation_timed_out",
     "transaction": PENDING_BODY["transaction"], "network": "eip155:8453"},
    {"success": False, "errorReason": "settle_exact_node_failure",
     "transaction": PENDING_BODY["transaction"], "network": "eip155:8453"},
    {"success": False, "errorReason": "settle_exact_failed_onchain",
     "transaction": "0x" + "bb" * 32, "network": "eip155:8453"},
    {"success": True, "transaction": "0x" + "bb" * 32, "network": "eip155:8453"},
    {"success": True, "transaction": PENDING_BODY["transaction"], "network": "eip155:10"},
])
def test_ambiguous_resend_answer_does_not_replace_original_broadcast(
        real_backend, monkeypatch, response):
    calls = real_backend

    def fake_urlopen(req, timeout):
        calls.append(req.data)
        return _Resp(response)

    monkeypatch.setattr(x402.urllib.request, "urlopen", fake_urlopen)
    out = x402.settle({"x402Version": 2, "payload": {}}, {"network": "eip155:8453"},
                      pending={"tx_hash": PENDING_BODY["transaction"]})
    assert x402.is_settlement_pending(out)
    assert out["transaction"] == PENDING_BODY["transaction"]
    assert out["network"] == "eip155:8453"
    assert len(calls) == 1


@pytest.mark.parametrize("recorded", [True, False])
def test_first_pending_is_recorded_before_resend_and_second_call_blocks_on_write_failure(
        real_backend, monkeypatch, recorded):
    events = real_backend

    def fake_urlopen(req, timeout):
        events.append("facilitator")
        if len(events) == 1:
            raise _http_error(req.full_url, 500, PENDING_BODY)
        raise _http_error(req.full_url, 500, {**PENDING_BODY,
                          "errorReason": "settle_exact_failed_onchain"})

    def remember(result):
        assert result["transaction"] == PENDING_BODY["transaction"]
        events.append("record")
        return recorded

    monkeypatch.setattr(x402.urllib.request, "urlopen", fake_urlopen)
    result = x402.settle({"x402Version": 2, "payload": {}}, {"network": "eip155:8453"},
                         remember_pending=remember)
    if recorded:
        assert events == ["facilitator", "record", "facilitator"]
        assert result["refundReview"] is True and result["success"] is False
    else:
        assert events == ["facilitator", "record"]
        assert x402.is_settlement_pending(result)
    assert result["transaction"] == PENDING_BODY["transaction"]


def test_other_http_errors_still_raise_and_verify_is_never_resent(real_backend, monkeypatch):
    calls = real_backend

    def fake_urlopen(req, timeout):
        calls.append(req.full_url)
        raise _http_error(req.full_url, 500, {"success": False, "errorReason": "unexpected_settle_error",
                                              "transaction": "", "network": "eip155:8453"})

    monkeypatch.setattr(x402.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(x402.FacilitatorError):
        x402.settle({"x402Version": 2, "payload": {}}, {"network": "eip155:8453"})
    assert len(calls) == 1

    calls.clear()

    def fake_verify(req, timeout):
        calls.append(req.full_url)
        raise _http_error(req.full_url, 500, PENDING_BODY)

    monkeypatch.setattr(x402.urllib.request, "urlopen", fake_verify)
    with pytest.raises(x402.FacilitatorError):   # a pending body is only meaningful on /settle
        x402.verify({"x402Version": 2, "payload": {}}, {"network": "eip155:8453"})
    assert len(calls) == 1


def test_record_attempt_refuses_a_terminal_reason():
    with pytest.raises(ValueError):
        x402.record_attempt(ident="nonce:0x1", digest="d", amount_atomic="1", asset_addr="a",
                            network_id="n", payer=None, reason="mock: settlement failed")
