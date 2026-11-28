"""Finding D2: the facilitator's EXTENSION-RESPONSES header is kept.

x402 v2 spec section 7.2: extension outcomes ride in the EXTENSION-RESPONSES
header (base64 JSON keyed by extension name), a seller-side sidechannel that
is not forwarded to buyers. CDP reports Bazaar cataloging there (success,
processing, rejected + rejectedReason). The candidate discarded it.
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
from test_x402_payment_flow import HASH_A, X402_ENV, _post, _signed_payload, x402_const

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import x402  # noqa: E402

PAID = "/api/anchor/paid"
ENV = {**X402_ENV, "SITE_URL": "https://orphograph.example.test", "ORPHO_HEALTH_CACHE_SEC": "0"}


def _b64(obj) -> str:
    return base64.b64encode(json.dumps(obj).encode()).decode()


@pytest.fixture()
def server(tmp_path):
    yield from _srv.server_processes(tmp_path, stub_calendars=True, egress_guard=True, **ENV)


def _pay(base, nonce, outcome="ok"):
    s, _h, quote = _post(base, PAID, {"hash_hex": HASH_A})
    assert s == 402
    payment = _signed_payload(nonce=nonce, outcome=outcome)
    payment["resource"] = dict(quote["resource"])
    payment["accepted"] = json.loads(json.dumps(quote["accepts"][0]))
    payment["extensions"] = quote["extensions"]
    return _post(base, PAID, {"hash_hex": HASH_A},
                 {x402_const.PAYMENT_SIGNATURE_HEADER: _b64(payment)})


def _health(base):
    s, raw, _h = _srv.request(base, "/api/health")
    assert s == 200
    return json.loads(raw)


def _ext_rows(tmp_path):
    p = tmp_path / "x402_extension_responses.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_bazaar_status_is_recorded_and_not_forwarded_to_the_buyer(server, tmp_path):
    s, headers, body = _pay(server, "0x" + "81" * 32)
    assert s == 200, body
    assert x402.EXTENSION_RESPONSES_HEADER.lower() not in {k.lower() for k in headers.keys()}
    assert "processing" not in json.dumps(body)
    rows = _ext_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["path"] == "/settle"
    assert rows[0]["extensions"] == {"bazaar": {"status": "processing"}}
    assert _health(server)["x402_extensions"]["bazaar"]["status"] == "processing"


def test_bazaar_rejection_reason_is_kept_for_the_seller(server, tmp_path):
    s, _headers, body = _pay(server, "0x" + "82" * 32, outcome="bazaar_rejected")
    assert s == 200, body   # a discovery rejection never fails the payment
    rows = _ext_rows(tmp_path)
    assert rows[-1]["extensions"]["bazaar"] == {
        "status": "rejected", "rejectedReason": "mock: input does not match schema"}
    assert _health(server)["x402_extensions"]["bazaar"] == {
        "status": "rejected", "at": rows[-1]["ts"]}


def test_decode_is_strict_and_bounded():
    assert x402.decode_extension_responses(None) == {}
    assert x402.decode_extension_responses("not base64 json!!") == {}
    assert x402.decode_extension_responses(_b64(["a"])) == {}
    long = "x" * 1000
    out = x402.decode_extension_responses(_b64({
        "bazaar": {"status": "rejected", "rejectedReason": long + "\n\x00", "secret": "drop"},
        "other": "not an object"}))
    assert set(out) == {"bazaar"}
    assert set(out["bazaar"]) == {"status", "rejectedReason"}
    assert len(out["bazaar"]["rejectedReason"]) == 200


class _Resp(io.BytesIO):
    def __init__(self, body, headers):
        super().__init__(json.dumps(body).encode())
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_real_http_path_reads_the_header_on_success_and_on_error(monkeypatch, tmp_path):
    monkeypatch.delenv("ORPHO_X402_BACKEND", raising=False)
    monkeypatch.setenv("ORPHO_X402_FACILITATOR_URL", "https://facilitator.example.test")
    monkeypatch.setattr(x402, "_data_dir", lambda: tmp_path)
    hdr = {"Extension-Responses": _b64({"bazaar": {"status": "success"}})}
    monkeypatch.setattr(x402.urllib.request, "urlopen",
                        lambda req, timeout: _Resp({"isValid": True}, hdr))
    assert x402.verify({"x402Version": 2}, {"network": "eip155:8453"}) == {"isValid": True}
    assert x402.last_extension_responses()["bazaar"]["status"] == "success"

    def boom(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 400, "bad",
                                     {"EXTENSION-RESPONSES": _b64({"bazaar": {"status": "rejected"}})},
                                     io.BytesIO(b'{"error":"x"}'))

    monkeypatch.setattr(x402.urllib.request, "urlopen", boom)
    with pytest.raises(x402.FacilitatorError):
        x402.settle({"x402Version": 2}, {"network": "eip155:8453"})
    assert x402.last_extension_responses()["bazaar"]["status"] == "rejected"
    assert len(_ext_rows(tmp_path)) == 2
