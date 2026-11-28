"""Finding D3: the paid route matches the quote the way the spec allows.

x402 v2 PaymentPayload.resource is optional (spec 5.2.2) and the facilitator
always receives the seller's own resource object, so the buyer's echo is a
route hint: absent or equivalent is accepted, another host or path is not.
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

import _srv
from test_x402_payment_flow import (
    HASH_A, X402_ENV, _ledger_rows, _post, _settled_rows, _signed_payload, x402_const,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import x402  # noqa: E402

PAID = "/api/anchor/paid"
SITE = "https://orphograph.example.test"
RESOURCE = SITE + PAID


@pytest.fixture()
def server(tmp_path):
    yield from _srv.server_processes(tmp_path, stub_calendars=True, egress_guard=True,
                                     **{**X402_ENV, "SITE_URL": SITE})


def _payment(base, nonce):
    s, _h, quote = _post(base, PAID, {"hash_hex": HASH_A})
    assert s == 402
    payment = _signed_payload(nonce=nonce)
    payment["resource"] = dict(quote["resource"])
    payment["accepted"] = json.loads(json.dumps(quote["accepts"][0]))
    return payment


def _send(base, payment):
    return _post(base, PAID, {"hash_hex": HASH_A},
                 {x402_const.PAYMENT_SIGNATURE_HEADER:
                  base64.b64encode(json.dumps(payment).encode()).decode()})


@pytest.mark.parametrize("variant", ["missing", "trailing_slash", "host_case", "default_port",
                                     "no_extra_hint", "lowercase_addresses"])
def test_equivalent_or_absent_resource_is_accepted(server, tmp_path, variant):
    payment = _payment(server, "0x" + ("9%d" % len(variant)) * 32)
    if variant == "missing":
        del payment["resource"]
    elif variant == "trailing_slash":
        payment["resource"]["url"] = RESOURCE + "/"
    elif variant == "host_case":
        payment["resource"]["url"] = "HTTPS://Orphograph.Example.Test" + PAID
    elif variant == "default_port":
        payment["resource"]["url"] = "https://orphograph.example.test:443" + PAID
    elif variant == "no_extra_hint":
        del payment["accepted"]["extra"]["resource"]
    else:
        payment["accepted"]["payTo"] = payment["accepted"]["payTo"].lower()
        payment["accepted"]["asset"] = payment["accepted"]["asset"].lower()
    s, _h, b = _send(server, payment)
    assert s == 200, (variant, b)
    assert len(_settled_rows(tmp_path)) == 1


@pytest.mark.parametrize("url", [SITE + "/api/anchor", SITE + "/api/anchor/paid/x",
                                 "https://other.example.test" + PAID, "http://orphograph.example.test" + PAID,
                                 "https://orphograph.example.test:8443" + PAID, "not a url", 7])
def test_a_different_resource_is_still_refused(server, tmp_path, url):
    payment = _payment(server, "0x" + "a1" * 32)
    payment["resource"]["url"] = url
    s, _h, b = _send(server, payment)
    assert s == 400 and "does not match" in b["error"], (url, b)
    assert _ledger_rows(tmp_path) == []


def test_accepted_matches_unit():
    req = {"scheme": "exact", "network": "eip155:8453", "asset": x402.USDC_BASE_MAINNET,
           "amount": "10000", "payTo": "0x000000000000000000000000000000000000BEEF", "extra": {}}
    ok = dict(req, asset=req["asset"].lower(), payTo=req["payTo"].lower(), amount=10000)
    assert x402.accepted_matches(ok, req)
    assert not x402.accepted_matches(dict(req, amount="10001"), req)
    assert not x402.accepted_matches(dict(req, amount=True), req)
    assert not x402.accepted_matches(dict(req, network="eip155:84532"), req)
    assert not x402.accepted_matches(dict(req, payTo="0x" + "0" * 39 + "1"), req)
    xr = {"scheme": "exact", "network": "xrpl:0", "asset": "524C555344000000000000000000000000000000",
          "amount": "0.01", "payTo": "rBKkVieQUNtDff7andppiFBuTvVKKnpWTQ",
          "extra": {"invoiceId": "i1", "issuer": "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"}}
    bind = ("invoiceId", "issuer")
    assert x402.accepted_matches(dict(xr, amount="0.010"), xr, bind)
    assert not x402.accepted_matches(dict(xr, payTo=xr["payTo"].lower()), xr, bind)
    assert not x402.accepted_matches(dict(xr, extra={"invoiceId": "i2", "issuer": xr["extra"]["issuer"]}),
                                     xr, bind)
    assert x402.resource_url_matches(None, RESOURCE)
    assert not x402.resource_url_matches("", RESOURCE)
