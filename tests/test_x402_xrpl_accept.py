"""XRPL accept (server/x402_xrpl.py): on by default, kill switch ORPHO_X402_XRPL=0, t54-routed.

Server-level tests drive the real handler (tests/_srv.py) with the mock
facilitator; in-process tests drive the real urllib relay with a stubbed
urlopen to pin facilitator routing (XRPL -> t54, never CDP), the timeout
above t54's 60-second settle wait, and the settlement_pending resend.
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
    HASH_A, HASH_B, X402_ENV, _ledger_rows, _post, _receipts_on_disk_for, _settled_rows,
    _signed_payload, x402_const,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import importlib  # noqa: E402
import x402  # noqa: E402
import x402_xrpl  # noqa: E402

PAID = "/api/anchor/paid"
SITE = "https://orphograph.example.test"
SECRET = "xrpl-accept-test-secret"
# No ORPHO_X402_XRPL here on purpose: the accept is on by default.
XRPL_ON = {**X402_ENV, "SITE_URL": SITE, "ORPHO_HMAC_SECRET": SECRET,
           "ORPHO_HEALTH_CACHE_SEC": "0"}
BLOB = "1200002280000000240000000361D4" + "ab" * 40


@pytest.fixture()
def xrpl_server(tmp_path):
    yield from _srv.server_processes(tmp_path, stub_calendars=True, egress_guard=True, **XRPL_ON)


@pytest.fixture()
def off_server(tmp_path):
    env = {**XRPL_ON, "ORPHO_X402_XRPL": "0"}       # the kill switch
    yield from _srv.server_processes(tmp_path, stub_calendars=True, egress_guard=True, **env)


def _quote(base, body=None):
    s, h, q = _post(base, PAID, body or {"hash_hex": HASH_A})
    assert s == 402, q
    assert json.loads(base64.b64decode(h[x402_const.PAYMENT_REQUIRED_HEADER])) == q
    return q


def _xrpl_accept(quote):
    return next(a for a in quote["accepts"] if a["network"].startswith("xrpl:"))


def _xrpl_payment(accept, *, blob=BLOB, outcome="ok"):
    return {"x402Version": 2, "accepted": json.loads(json.dumps(accept)),
            "payload": {"signedTxBlob": blob, "mock_outcome": outcome},
            "resource": {"url": SITE + PAID}}


def _send(base, payment, body=None, path=PAID):
    return _post(base, path, body or {"hash_hex": HASH_A},
                 {x402_const.PAYMENT_SIGNATURE_HEADER:
                  base64.b64encode(json.dumps(payment).encode()).decode()})


def _health(base):
    s, raw, _ = _srv.request(base, "/api/health")
    assert s == 200
    return json.loads(raw)


def _reset_secret(mp):
    """Drop the cached installation secret in whichever `auth` module is
    live now (other suites may have replaced sys.modules["auth"])."""
    mp.setattr(importlib.import_module("auth"), "_HMAC_SECRET_CACHE", None)


# ── kill switch ─────────────────────────────────────────────────────────

def test_kill_switch_restores_the_base_only_402(off_server, tmp_path):
    q = _quote(off_server)
    assert [a["network"] for a in q["accepts"]] == ["eip155:84532"]
    assert _health(off_server)["x402_xrpl"] == {"enabled": False, "armed": False, "network": None,
                                                "facilitator_host": None, "config_problems": 0}
    # An XRPL payment while off is refused before any facilitator call.
    fake = x402_xrpl.build_requirements("00000000-0000-0000-0000-000000000000")
    s, _h, b = _send(off_server, _xrpl_payment(fake))
    assert s == 400, b
    assert _ledger_rows(tmp_path) == []


# ── armed ─────────────────────────────────────────────────────────────────

def test_challenge_lists_a_second_xrpl_accept_with_a_fresh_invoice(xrpl_server):
    q1, q2 = _quote(xrpl_server), _quote(xrpl_server)
    assert [a["network"] for a in q1["accepts"]] == ["eip155:84532", "xrpl:0"]
    a = _xrpl_accept(q1)
    assert a["scheme"] == "exact" and a["asset"] == "524C555344000000000000000000000000000000"
    assert a["amount"] == "0.05"      # X402_ENV prices at 5 cents; 1 cent would be "0.01"
    assert a["payTo"] == "rBKkVieQUNtDff7andppiFBuTvVKKnpWTQ"
    assert a["extra"]["issuer"] == "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"
    assert a["extra"]["sourceTag"] == 804681468 and a["extra"]["areFeesSponsored"] is False
    assert a["extra"]["invoiceId"] != _xrpl_accept(q2)["extra"]["invoiceId"]
    # Legacy route: Base only.
    _post(xrpl_server, "/api/anchor", {"hash_hex": HASH_B})
    s, _h, legacy = _post(xrpl_server, "/api/anchor", {"hash_hex": HASH_B})
    assert s == 402 and [x["network"] for x in legacy["accepts"]] == ["eip155:84532"]
    h = _health(xrpl_server)["x402_xrpl"]
    assert h == {"enabled": True, "armed": True, "network": "xrpl:0",
                 "facilitator_host": "xrpl-facilitator-mainnet.t54.ai", "config_problems": 0}


def test_xrpl_payment_settles_once_and_anchors(xrpl_server, tmp_path):
    accept = _xrpl_accept(_quote(xrpl_server))
    s, h, b = _send(xrpl_server, _xrpl_payment(accept))
    assert s == 200, b
    rows = _settled_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["network"] == "xrpl:0"
    assert rows[0]["amount_atomic"] == "0.05" and rows[0]["asset"] == accept["asset"]
    assert rows[0]["id"] == "xrpl-invoice:" + accept["extra"]["invoiceId"]
    assert json.loads(base64.b64decode(h[x402_const.PAYMENT_RESPONSE_HEADER]))["success"] is True
    # The same invoice with another signed blob is single-use: refused.
    s, _h, b2 = _send(xrpl_server, _xrpl_payment(accept, blob=BLOB[:-2] + "cd"))
    assert s == 401, b2
    # The identical request replays the receipt with no second charge.
    s, _h, b3 = _send(xrpl_server, _xrpl_payment(accept))
    assert s == 200 and b3["receipt_id"] == b["receipt_id"]
    assert len(_settled_rows(tmp_path)) == 1
    assert len(_receipts_on_disk_for(tmp_path, HASH_A)) == 1


@pytest.mark.parametrize("tamper", ["invoice", "amount", "payTo", "issuer", "sourceTag", "network"])
def test_tampered_or_unminted_terms_are_refused_before_the_facilitator(xrpl_server, tmp_path, tamper):
    accept = _xrpl_accept(_quote(xrpl_server))
    if tamper == "invoice":
        inv = accept["extra"]["invoiceId"]
        accept["extra"]["invoiceId"] = inv[:-1] + ("0" if inv[-1] != "0" else "1")
    elif tamper == "amount":
        accept["amount"] = "0.01"
    elif tamper == "payTo":
        accept["payTo"] = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"
    elif tamper == "issuer":
        accept["extra"]["issuer"] = "rBKkVieQUNtDff7andppiFBuTvVKKnpWTQ"
    elif tamper == "sourceTag":
        accept["extra"]["sourceTag"] = 1
    else:
        accept["network"] = "xrpl:1"
    s, _h, b = _send(xrpl_server, _xrpl_payment(accept))
    assert s == 400, (tamper, b)
    assert _ledger_rows(tmp_path) == []


def test_xrpl_payment_on_the_legacy_route_is_refused(xrpl_server, tmp_path):
    accept = _xrpl_accept(_quote(xrpl_server))
    s, _h, b = _send(xrpl_server, _xrpl_payment(accept), path="/api/anchor")
    assert s == 400 and "paid only" in b["error"], b
    assert _ledger_rows(tmp_path) == []


def test_expired_invoice_gets_a_fresh_challenge(xrpl_server, tmp_path, monkeypatch):
    monkeypatch.setenv("ORPHO_HMAC_SECRET", SECRET)
    _reset_secret(monkeypatch)
    old = x402_xrpl.mint_invoice_id(now=1_700_000_000)
    accept = _xrpl_accept(_quote(xrpl_server))
    accept["extra"]["invoiceId"] = old
    s, h, b = _send(xrpl_server, _xrpl_payment(accept))
    assert s == 402 and b["error"] == "x402 XRPL invoice expired", b
    fresh = _xrpl_accept(json.loads(base64.b64decode(h[x402_const.PAYMENT_REQUIRED_HEADER])))
    assert fresh["extra"]["invoiceId"] != old
    assert _ledger_rows(tmp_path) == []


def test_xrpl_settlement_pending_then_identical_resubmission(xrpl_server, tmp_path):
    accept = _xrpl_accept(_quote(xrpl_server))
    payment = _xrpl_payment(accept, outcome="settle_pending_twice")
    s, h, b = _send(xrpl_server, payment)
    assert s == 503 and b["x402_settlement_pending"] is True, b
    assert b["x402_network"] == "xrpl:0" and h["Retry-After"]
    assert _settled_rows(tmp_path) == []
    s, _h, b = _send(xrpl_server, payment)
    assert s == 200, b
    assert len(_settled_rows(tmp_path)) == 1


def test_base_payment_still_works_with_xrpl_armed(xrpl_server, tmp_path):
    q = _quote(xrpl_server)
    payment = _signed_payload(nonce="0x" + "c3" * 32)
    payment["accepted"] = json.loads(json.dumps(q["accepts"][0]))
    s, _h, b = _send(xrpl_server, payment)
    assert s == 200, b
    assert _settled_rows(tmp_path)[0]["network"] == "eip155:84532"


# ── in-process: config, invoices, facilitator routing ─────────────────────

@pytest.fixture()
def armed_env(monkeypatch):
    for k, v in {**X402_ENV, "ORPHO_HMAC_SECRET": SECRET}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("ORPHO_X402_XRPL", raising=False)       # default: on
    _reset_secret(monkeypatch)
    yield monkeypatch


def test_config_problems_fail_closed(armed_env):
    assert x402_xrpl.config_problems() == [] and x402_xrpl.armed()
    for env, value in (("ORPHO_X402_XRPL_ADDRESS", "rNotAValidAddress"),
                       ("ORPHO_X402_XRPL_ADDRESS", x402_xrpl.RLUSD_ISSUER_MAINNET),
                       ("ORPHO_X402_XRPL_ISSUER", "rBKkVieQUNtDff7andppiFBuTvVKKnpWTQ"),
                       ("ORPHO_X402_XRPL_ASSET", "XRP"),
                       ("ORPHO_X402_XRPL_NETWORK", "xrpl:7"),
                       ("ORPHO_X402_XRPL_FACILITATOR_URL", "http://xrpl-facilitator-mainnet.t54.ai"),
                       ("ORPHO_X402_XRPL_FACILITATOR_URL", "https://xrpl-facilitator-testnet.t54.ai"),
                       ("ORPHO_X402_XRPL_FACILITATOR_URL", "https://api.cdp.coinbase.com/platform/v2/x402")):
        armed_env.setenv(env, value)
        assert x402_xrpl.config_problems() and not x402_xrpl.armed(), (env, value)
        armed_env.delenv(env)
    armed_env.setenv("ORPHO_X402_XRPL", "0")
    assert x402_xrpl.config_problems() == [] and not x402_xrpl.armed()
    armed_env.setenv("ORPHO_X402_XRPL", "1")
    armed_env.delenv("ORPHO_X402_ALLOW_MOCK")      # Base rail not armed -> XRPL not offered
    assert not x402_xrpl.armed()


def test_testnet_selection_uses_the_testnet_facilitator(armed_env):
    armed_env.setenv("ORPHO_X402_XRPL_NETWORK", "xrpl:1")
    armed_env.setenv("ORPHO_X402_XRPL_ISSUER", "rBi1QrVjwaNofisZAQnovoXdHkS73FG1tJ")
    assert x402_xrpl.facilitator_url() == "https://xrpl-facilitator-testnet.t54.ai"
    assert x402_xrpl.config_problems() == []


def test_invoices_are_uuid_shaped_hmac_bound_and_expire(armed_env):
    inv = x402_xrpl.mint_invoice_id()
    assert len(inv) == 36 and inv.count("-") == 4
    assert x402_xrpl.invoice_problem(inv) is None
    assert x402_xrpl.invoice_problem(inv[:-1] + ("0" if inv[-1] != "0" else "1")) == "unknown"
    assert x402_xrpl.invoice_problem("INV-1") == "malformed"
    assert x402_xrpl.invoice_problem(x402_xrpl.mint_invoice_id(now=1_700_000_000)) == "expired"
    assert x402_xrpl.invoice_problem(x402_xrpl.mint_invoice_id(now=1_700_000_000),
                                     check_expiry=False) is None
    armed_env.setenv("ORPHO_HMAC_SECRET", "another-installation")
    _reset_secret(armed_env)
    assert x402_xrpl.invoice_problem(inv) == "unknown"


def test_price_follows_the_base_rail(armed_env):
    armed_env.setenv("ORPHO_X402_PRICE_CENTS", "1")
    assert x402_xrpl.price_value() == "0.01"
    armed_env.setenv("ORPHO_X402_PRICE_CENTS", "100")
    assert x402_xrpl.price_value() == "1"


class _Resp(io.BytesIO):
    def __init__(self, body):
        super().__init__(json.dumps(body).encode())
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture()
def real_relay(armed_env):
    armed_env.delenv("ORPHO_X402_BACKEND")
    armed_env.setenv("ORPHO_X402_FACILITATOR_URL", "https://base-facilitator.example.test")
    calls = []
    yield armed_env, calls


def _xrpl_body():
    req = x402_xrpl.build_requirements(x402_xrpl.mint_invoice_id())
    return {"x402Version": 2, "accepted": req, "payload": {"signedTxBlob": BLOB}}, req


def test_xrpl_calls_go_to_t54_with_a_long_timeout_and_no_auth(real_relay):
    mp, calls = real_relay

    def fake(req, timeout):
        calls.append((req.full_url, timeout, dict(req.header_items()), json.loads(req.data)))
        if req.full_url.endswith("/verify"):
            return _Resp({"isValid": True, "payer": "rPayer"})
        return _Resp({"success": True, "transaction": "AB" * 32, "network": "xrpl:0", "payer": "rPayer"})

    mp.setattr(x402.urllib.request, "urlopen", fake)
    payload, req = _xrpl_body()
    assert x402.verify(payload, req)["isValid"] is True
    assert x402.settle(payload, req)["success"] is True
    assert [c[0] for c in calls] == ["https://xrpl-facilitator-mainnet.t54.ai/verify",
                                     "https://xrpl-facilitator-mainnet.t54.ai/settle"]
    assert all(c[1] >= 60 for c in calls)
    assert all("Authorization" not in c[2] for c in calls)
    assert calls[1][3]["paymentRequirements"] == req
    # A Base payment still goes to the Base facilitator, with the short timeout.
    calls.clear()
    x402.verify({"x402Version": 2, "payload": {}}, {"network": "eip155:84532"})
    assert calls[0][0] == "https://base-facilitator.example.test/verify" and calls[0][1] == x402.HTTP_TIMEOUT_SEC


def test_t54_pending_is_resent_once(real_relay):
    mp, calls = real_relay
    pending = {"success": False, "errorReason": "settlement_pending", "transaction": "CD" * 32,
               "network": "xrpl:0"}

    def fake(req, timeout):
        calls.append(req.full_url)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 500, "pending", {},
                                         io.BytesIO(json.dumps(pending).encode()))
        return _Resp({"success": True, "transaction": "CD" * 32, "network": "xrpl:0"})

    mp.setattr(x402.urllib.request, "urlopen", fake)
    payload, req = _xrpl_body()
    assert x402.settle(payload, req)["success"] is True
    assert calls == ["https://xrpl-facilitator-mainnet.t54.ai/settle"] * 2


def test_xrpl_relay_is_refused_while_the_rail_is_off(real_relay):
    mp, calls = real_relay
    payload, req = _xrpl_body()
    mp.setenv("ORPHO_X402_XRPL", "0")
    mp.setattr(x402.urllib.request, "urlopen", lambda *a, **k: calls.append(a) or _Resp({}))
    with pytest.raises(x402.FacilitatorError):
        x402.settle(payload, req)
    assert calls == []


def test_identifier_and_digest_for_xrpl_payloads():
    accept = {"network": "xrpl:0", "extra": {"invoiceId": "0000abcd-0000-0000-0000-000000000000"}}
    p = {"x402Version": 2, "accepted": accept, "payload": {"signedTxBlob": "AB" * 10}}
    assert x402.payment_identifier(p) == "xrpl-invoice:0000abcd-0000-0000-0000-000000000000"
    q = {**p, "payload": {"signedTxBlob": "ab" * 10}}
    assert x402.payment_digest(p) == x402.payment_digest(q)
    assert x402.payment_digest(p) != x402.payment_digest({**p, "payload": {"signedTxBlob": "ac" * 10}})
    with pytest.raises(ValueError):
        x402.parse_payment_header({x402.PAYMENT_SIGNATURE_HEADER: base64.b64encode(
            json.dumps({"payload": {"signedTxBlob": "not hex"}}).encode()).decode()})


@pytest.mark.parametrize("value,on", [(None, True), ("", True), ("1", True), ("yes", True),
                                      ("0", False), ("false", False), ("OFF", False), (" no ", False)])
def test_on_by_default_with_an_env_kill_switch(armed_env, value, on):
    if value is None:
        armed_env.delenv("ORPHO_X402_XRPL", raising=False)
    else:
        armed_env.setenv("ORPHO_X402_XRPL", value)
    assert x402_xrpl.enabled() is on
    assert x402_xrpl.armed() is on
    assert (x402_xrpl.health_state()["network"] == "xrpl:0") is on


def test_default_config_is_mainnet_rlusd_to_the_owner_address(armed_env):
    armed_env.delenv("ORPHO_X402_XRPL", raising=False)
    for k in ("NETWORK", "ADDRESS", "ASSET", "ISSUER", "FACILITATOR_URL"):
        armed_env.delenv(f"ORPHO_X402_XRPL_{k}", raising=False)
    assert x402_xrpl.config_problems() == []
    r = x402_xrpl.challenge_requirements()
    assert (r["scheme"], r["network"], r["payTo"]) == ("exact", "xrpl:0", "rBKkVieQUNtDff7andppiFBuTvVKKnpWTQ")
    assert r["extra"]["issuer"] == "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"
    assert x402_xrpl.facilitator_url() == "https://xrpl-facilitator-mainnet.t54.ai"
    a, b = x402_xrpl.challenge_requirements(), x402_xrpl.challenge_requirements()
    assert a["extra"]["invoiceId"] != b["extra"]["invoiceId"]
