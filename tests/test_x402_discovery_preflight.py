"""Read-only/no-money discovery; any signed fixture is strictly mocked."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import json
import time
from urllib.parse import urlsplit

import pytest

import _srv
from test_x402_paid_anchor_route import _header, _paid_payload
from test_x402_payment_flow import HASH_A, _ledger_rows, _receipts_on_disk_for, _signed_payload
from test_x402_xrpl_accept import XRPL_ON, PAID, SITE, _xrpl_accept
import x402

RESOURCE = SITE + PAID
_MANIFEST = "/.well-known/x402"
_TRUST = "/.well-known/trustline-merchant.txt"


@pytest.fixture
def server(tmp_path):
    # Isolated mock, with an explicit existing installation identity.
    yield from _srv.server_processes(tmp_path, stub_calendars=True, egress_guard=True, **XRPL_ON)
    assert not (tmp_path / "stub_egress_blocked.jsonl").exists()


def quote(base, verb="GET", data=None, hdr=None):
    status, body, headers = _srv.request(base, PAID, verb, data, hdr)
    assert status == 402
    decoded = json.loads(base64.b64decode(headers[x402.PAYMENT_REQUIRED_HEADER], validate=True))
    if verb != "HEAD":
        assert json.loads(body) == decoded
    else:
        assert body == b""
    assert headers["Cache-Control"] == "no-store"
    assert headers["Connection"] == "close"
    assert x402.PAYMENT_RESPONSE_HEADER not in headers
    assert decoded["resource"]["url"] == RESOURCE
    assert decoded["extensions"]["bazaar"]["info"]["input"]["method"] == "POST"
    return decoded


def normalize(decoded):
    decoded = json.loads(json.dumps(decoded))
    _xrpl_accept(decoded)["extra"].pop("invoiceId")
    return decoded


def test_unsigned_post_get_and_head_share_terms_but_not_invoices(server, tmp_path):
    baseline = quote(server)
    ids = [_xrpl_accept(baseline)["extra"]["invoiceId"]]
    for verb, data, headers in (
        ("HEAD", None, {}),
        ("GET", json.dumps({"hash_hex": HASH_A}).encode(), _header(_paid_payload(baseline))),
        ("POST", None, {}),
        ("POST", b"", {"Content-Type":"text/plain"}),
        ("POST", b"not-json", {"Content-Type":"text/plain"}),
        ("POST", b"not-json", {"Content-Type":"application/json"}),
        ("POST", b"{}", {"Content-Type":"application/json"}),
        ("POST", json.dumps({"hash_hex":HASH_A}).encode(), {"Content-Type":"application/json"}),
    ):
        candidate = quote(server, verb, data, headers)
        assert normalize(candidate) == normalize(baseline)
        ids.append(_xrpl_accept(candidate)["extra"]["invoiceId"])
    assert len(set(ids)) == len(ids)
    assert [i["network"] for i in baseline["accepts"]] == ["eip155:84532", "xrpl:0"]
    assert _ledger_rows(tmp_path) == []
    assert not _receipts_on_disk_for(tmp_path,HASH_A)


def test_actual_discovery_endpoints_publish_configured_rails_and_original_png(server):
    required = quote(server)
    status, raw, hdr = _srv.request(server, _MANIFEST)
    assert status == 200 and hdr["Content-Type"].startswith("application/json")
    assert hdr["Cache-Control"] == "no-store"
    catalog = json.loads(raw)
    assert catalog["x402Version"] == 2 and catalog["name"] == "Orphograph"
    listing, = catalog["resources"]
    assert listing["url"] == listing["resource"] == required["resource"]["url"]
    assert listing["method"] == "POST" and listing["name"]
    resource = required["resource"]
    description = resource["description"]
    assert listing["description"] == description
    assert 0 < len(description) <= 500
    for term in ("Verification data", "client-computed SHA-256", "public timestamp receipt",
                 "verification URL", "OpenTimestamps", "Bitcoin confirmation", "not authorship"):
        assert term in description
    assert listing["tags"] == resource["tags"] == [
        "data", "verification", "opentimestamps", "bitcoin", "proof-of-existence"]
    assert "category" not in resource and "category" not in required["extensions"]["bazaar"]["info"]
    assert listing["accepts"] == normalize(required)["accepts"]
    assert listing["extensions"] == required["extensions"]
    assert "hash_hex" in listing["inputSchema"]["required"]
    assert "verify_url" in listing["outputSchema"]["required"]
    assert required["extensions"]["bazaar"]["info"]["output"]["example"]["verify_url"].startswith(
        "https://orphograph.example.test/api/receipt/")
    status, doc, headers = _srv.request(server, _TRUST)
    assert status == 200 and headers["Content-Type"].startswith("text/plain")
    assert doc == ("xrpl:"+_xrpl_accept(required)["payTo"]+"\n").encode("ascii")
    assert XRPL_ON["ORPHO_HMAC_SECRET"].encode() not in raw+doc
    icon = urlsplit(listing["iconUrl"])
    assert icon.scheme == "https" and icon.netloc == "orphograph.com"
    status, raw, hdr = _srv.request(server, icon.path)
    assert status == 200 and hdr["Content-Type"] == "image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize("mode",["x402_off","anchoring_disabled","maintenance","xrpl_off","no_identity"])
def test_discovery_never_advertises_inactive_lanes(tmp_path, mode):
    env = XRPL_ON.copy()
    if mode == "x402_off": env["ORPHO_X402_ALLOW_MOCK"] = "0"
    elif mode == "anchoring_disabled": env["ORPHO_DISABLE_ANCHORING"] = "1"
    elif mode == "maintenance": env["ORPHO_MAINTENANCE_MODE"] = "1"
    elif mode == "xrpl_off": env["ORPHO_X402_XRPL"] = "0"
    else: env["ORPHO_HMAC_SECRET"] = ""
    with contextmanager(_srv.server_processes)(
            tmp_path, stub_calendars=True, egress_guard=True, **env) as base:
        status, body, _ = _srv.request(base, _MANIFEST)
        assert status == 200
        resources = json.loads(body)["resources"]
        assert _srv.request(base, _TRUST)[0] == 404
        if mode in {"xrpl_off","no_identity"}:
            assert [a["network"] for a in resources[0]["accepts"]] == ["eip155:84532"]
            assert [a["network"] for a in quote(base)["accepts"]] == ["eip155:84532"]
            assert [a["network"] for a in quote(base,"POST")["accepts"]] == ["eip155:84532"]
        else:
            assert resources == []
            assert _srv.request(base, PAID)[0] == _srv.request(base, PAID, "POST")[0] == 503
    if mode == "no_identity":
        assert not (tmp_path/".hmac_secret").exists()


@pytest.mark.parametrize("identity", [False, True])
def test_rate_card_and_discovery_agree_without_creating_identity(tmp_path, identity):
    env = dict(XRPL_ON, ORPHO_HMAC_SECRET=XRPL_ON["ORPHO_HMAC_SECRET"] if identity else "")
    expected = ["eip155:84532", "xrpl:0"] if identity else ["eip155:84532"]
    with contextmanager(_srv.server_processes)(
            tmp_path, stub_calendars=True, egress_guard=True, **env) as base:
        status, raw, _ = _srv.request(base, "/api/config")
        assert status == 200
        offers = json.loads(raw)["agent_pricing"]["offers"]
        status, raw, _ = _srv.request(base, _MANIFEST)
        assert status == 200
        listing, = json.loads(raw)["resources"]
        for rails in (offers, listing["accepts"], quote(base)["accepts"]):
            assert [rail["network"] for rail in rails] == expected
        assert not (tmp_path / ".hmac_secret").exists()
        assert _ledger_rows(tmp_path) == []
    assert not (tmp_path / "stub_egress_blocked.jsonl").exists()


def test_signed_body_validation_precedes_any_attempt(server,tmp_path):
    payload = _signed_payload(nonce="0x" + "55"*32)
    sig = base64.b64encode(json.dumps(payload).encode()).decode()
    headers={"Content-Type":"application/json",x402.PAYMENT_SIGNATURE_HEADER:sig}
    for body in (None, b"garbage", b"{}",b'{"hash_hex":"wrong"}'):
        assert _srv.request(server, PAID, "POST", body, headers)[0] == 400
    assert _srv.request(server, PAID, "POST", b"{}", {**headers,"Content-Type":"text/plain"})[0] == 415
    assert _ledger_rows(tmp_path)==[]


def test_quote_closes_after_single_response_with_ordinary_pipeline(server):
    with _srv.raw_connection(server, timeout=3) as conn:
        conn.sendall(("POST " + PAID + " HTTP/1.1\r\nHost: localhost\r\n"
                      "Connection: keep-alive\r\nContent-Length: 3\r\n\r\nbad"
                      "GET /api/health HTTP/1.1\r\nHost: localhost\r\n\r\n").encode())
        got = b""
        while (p := conn.recv(16384)):
            got += p
    assert got.startswith(b"HTTP/1.0 402 ") and got.count(b"HTTP/1.0 ") == 1
    assert b"Connection: close\r\n" in got


def test_partial_body_wait_has_absolute_deadline(server):
    import threading

    with _srv.raw_connection(server, timeout=3) as conn:
        conn.sendall(("POST " + PAID + " HTTP/1.1\r\nHost: localhost\r\n"
                      "Content-Length: 20\r\n\r\n").encode())
        stop=threading.Event()
        def drip():
            while not stop.is_set():
                try: conn.sendall(b"x")
                except OSError: break
                stop.wait(.20)
        worker=threading.Thread(target=drip)
        worker.start()
        t0=time.monotonic()
        try:
            with conn.makefile("rb") as wire:
                line = wire.readline()
        finally:
            stop.set()
            worker.join(timeout=1)
        assert line.startswith(b"HTTP/1.0 402 ") and time.monotonic()-t0<2


@pytest.mark.parametrize(("url","host","exact"),[
    ("https://api.cdp.coinbase.com/platform/v2/x402","api.cdp.coinbase.com",True),
    ("https://username:secret@api.cdp.coinbase.com/platform/v2/x402?token=secret","api.cdp.coinbase.com",False),
    ("https://api.cdp.coinbase.com/platform/v1/x402","api.cdp.coinbase.com",False),
    ("https://api.cdp.coinbase.com.bad.example/platform/v2/x402","api.cdp.coinbase.com.bad.example",False),
])
def test_base_facilitator_health_is_safe_and_exact(monkeypatch,url,host,exact):
    monkeypatch.setenv("ORPHO_X402_FACILITATOR_URL",url)
    assert x402.base_facilitator_discovery_status() == {
        "facilitator_host":host,"cdp_bazaar_facilitator":exact}
