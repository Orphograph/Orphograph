"""Only approved public quote metadata is carried into a paid retry."""
from __future__ import annotations

import base64
import copy
import json
from contextlib import contextmanager

import pytest

import _srv
import test_mcp_x402_pay as helpers

x402 = helpers.server_x402
RESOURCE = "https://orphograph.com/api/anchor"


@pytest.fixture
def app(tmp_path):
    yield from _srv.server_processes(tmp_path, stub_calendars=True, egress_guard=True,
                                     **helpers.SERVER_ENV)


@contextmanager
def at_loopback(mcp, base):
    # The application's advertised canonical HTTPS URL remains production-like
    # for origin matching. Only the socket transport is remapped to the fixture.
    saved = mcp.BASE_URL
    mcp.BASE_URL = base
    try:
        yield
    finally:
        mcp.BASE_URL = saved


def paid_round_trip(app, monkeypatch, tmp_path, alter):
    mcp = helpers._paying(monkeypatch, tmp_path, "https://orphograph.com")
    wire = mcp._http_full
    seen, delivered = [], []
    advertised = {}

    def local_wire(method, path, body, headers=None):
        with at_loopback(mcp, app):
            status, hs, value = wire(method, path, body, headers)
        if status == 402:
            quote = json.loads(base64.b64decode(hs["PAYMENT-REQUIRED"]))
            alter(quote)
            advertised.update(quote)
            hs.replace_header("PAYMENT-REQUIRED", x402.encode_payment_required_header(quote))
        if headers and "PAYMENT-SIGNATURE" in headers:
            seen.append((copy.deepcopy(body), headers["PAYMENT-SIGNATURE"]))
            assert status == 200 and value["x402_settled"]
            delivered.append(value["receipt_id"])
            if len(seen) == 1:
                raise TimeoutError("discard the first paid response after local settlement")
            assert value["x402_replay"] is True
        return status, hs, value

    mcp._http_full = local_wire
    assert mcp._anchor_post({"hash_hex": "b1" * 32})["receipt_id"]
    result = mcp.tool_anchor_output({"text": "Private test artifact\n", "label": "fixture-label"})
    assert result["ok"] and result["x402_payment"]["transaction"].startswith("0xmock")
    assert delivered == [result["receipt_id"]] * 2 and seen[0] == seen[1]
    application_body, header = seen[0]
    assert set(application_body) == {"hash_hex", "sha512_hex", "client_label"}
    ledger = _srv.jsonl_rows(tmp_path / "x402_ledger.jsonl")
    assert len(ledger) == 2
    assert ledger[0]["settled"] and not ledger[0]["delivered"]
    assert ledger[1]["delivered"] and ledger[1]["receipt_id"] == result["receipt_id"]
    assert not (tmp_path / "stub_egress_blocked.jsonl").exists()
    return json.loads(base64.b64decode(header)), advertised


def test_valid_public_bazaar_is_forwarded_without_sibling_extensions_and_replay_is_identical(
        app, monkeypatch, tmp_path):
    def add_unrelated(q):
        q["extensions"]["unrelated"] = {"marker": "ignore-this-extension"}
    outgoing, quote = paid_round_trip(app, monkeypatch, tmp_path, add_unrelated)
    assert outgoing["resource"] == quote["resource"]
    assert outgoing["extensions"] == {"bazaar": quote["extensions"]["bazaar"]}
    assert set(outgoing) == {"x402Version", "accepted", "payload", "resource", "extensions"}
    assert "ignore-this-extension" not in json.dumps(outgoing)
    assert "Private test artifact" not in json.dumps(outgoing)
    assert "fixture-label" not in json.dumps(outgoing)

    forwarded = []
    def fake_facilitator(path, body):
        forwarded.append((path, copy.deepcopy(body["paymentPayload"])))
        return x402._mock_facilitator_call(path, body)
    monkeypatch.setattr(x402, "_facilitator_call", fake_facilitator)
    assert x402.verify(outgoing, outgoing["accepted"])["isValid"]
    assert x402.settle(outgoing, outgoing["accepted"])["success"]
    assert forwarded == [("/verify", outgoing), ("/settle", outgoing)]


@pytest.mark.parametrize("case", ["missing_resource", "wrong_origin", "bad_schema", "external_ref",
                                  "oversize", "bad_example", "other_method"])
def test_invalid_bazaar_is_omitted_but_payment_still_works(app, monkeypatch, tmp_path, case):
    def change(q):
        if case == "missing_resource":
            q.pop("resource")
        elif case == "wrong_origin":
            q["resource"]["url"] = "https://example.invalid/api/anchor"
        elif case == "bad_schema":
            q["extensions"]["bazaar"]["schema"] = []
        elif case == "external_ref":
            q["extensions"]["bazaar"]["schema"]["$ref"] = "https://example.invalid/schema"
        elif case == "oversize":
            q["extensions"]["bazaar"]["schema"]["description"] = "x" * 20000
        elif case == "bad_example":
            q["extensions"]["bazaar"]["info"]["input"]["body"]["hash_hex"] = "Not SHA-256"
        elif case == "other_method":
            q["extensions"]["bazaar"]["info"]["input"]["method"] = "GET"
    outgoing, _ = paid_round_trip(app, monkeypatch, tmp_path, change)
    assert "extensions" not in outgoing


def test_paid_only_without_payer_config_fails_locally(monkeypatch):
    mcp = helpers._load(monkeypatch, ORPHO_X402_PAID_ONLY="1")
    unexpected = lambda *a, **kw: pytest.fail("no HTTP call permitted")
    mcp._http, mcp._http_full = unexpected, unexpected
    result = mcp._anchor_post({"hash_hex": "b3" * 32})
    assert result["error"] == "x402_config"
    assert "payer key and daily cap" in result["reason"]


def test_paid_only_uses_fixed_route_and_passes_matching_quote_on_exact_retry(app, monkeypatch, tmp_path):
    monkeypatch.setenv("ORPHO_X402_PAID_ONLY", "1")
    mcp = helpers._paying(monkeypatch, tmp_path, "https://orphograph.com")
    wire = mcp._http_full
    paid, receipts = [], []

    def local_wire(method, path, body, headers=None):
        assert method == "POST" and path == "/api/anchor/paid"
        with at_loopback(mcp, app):
            status, hs, value = wire(method, path, body, headers)
        if status == 402:
            quote = json.loads(base64.b64decode(hs["PAYMENT-REQUIRED"]))
            assert quote["resource"]["url"] == RESOURCE + "/paid"
            assert quote["accepts"][0]["extra"]["resource"] == RESOURCE + "/paid"
            assert quote["extensions"]["bazaar"]["info"]["input"]["method"] == "POST"
        if headers and "PAYMENT-SIGNATURE" in headers:
            signed = json.loads(base64.b64decode(headers["PAYMENT-SIGNATURE"]))
            assert signed["resource"]["url"] == RESOURCE + "/paid"
            assert signed["accepted"]["extra"]["resource"] == RESOURCE + "/paid"
            assert "bazaar" in signed["extensions"]
            paid.append(headers["PAYMENT-SIGNATURE"])
            assert status == 200 and value["x402_settled"]
            receipts.append(value["receipt_id"])
            if len(paid) == 1:
                raise TimeoutError("simulate lost paid response")
            assert value["x402_replay"]
        return status, hs, value

    mcp._http_full = local_wire
    result = mcp.tool_anchor_output({"text": "paid-only test"})
    assert result["ok"] and len(receipts) == 2 and receipts[0] == receipts[1]
    assert len(paid) == 2 and paid[0] == paid[1]
    assert len(_srv.jsonl_rows(tmp_path / "x402_ledger.jsonl")) == 2
    assert not (tmp_path / "stub_egress_blocked.jsonl").exists()


@pytest.mark.parametrize("case", ["absent_header", "wrong_version", "wrong_host", "regular_route",
                                  "wrong_terms_url", "non_exact_scheme", "no_quote"])
def test_paid_only_bad_quote_never_signs_or_reserves(monkeypatch, tmp_path, case):
    monkeypatch.setenv("ORPHO_X402_PAID_ONLY", "1")
    mcp = helpers._paying(monkeypatch, tmp_path, "https://orphograph.com")
    quote = x402.build_payment_required_body(RESOURCE + "/paid")
    terms = quote["accepts"][0]
    terms["network"] = "eip155:84532"
    terms["asset"] = x402.USDC_BASE_SEPOLIA
    terms["amount"] = "10000"
    terms["payTo"] = helpers.PAY_TO
    if case == "wrong_version":
        quote["x402Version"] = 1
    elif case == "wrong_host":
        quote["resource"]["url"] = "https://example.invalid/api/anchor/paid"
    elif case == "regular_route":
        quote["resource"]["url"] = RESOURCE
    elif case == "wrong_terms_url":
        terms["extra"]["resource"] = RESOURCE
    elif case == "non_exact_scheme":
        terms["scheme"] = "unsupported"
    calls = []

    def response(method, path, body, headers=None):
        calls.append((method, path))
        assert not headers or "PAYMENT-SIGNATURE" not in headers
        header = {} if case == "absent_header" else {
            "PAYMENT-REQUIRED": x402.encode_payment_required_header(quote)}
        return (200 if case == "no_quote" else 402), header, quote

    mcp._http_full = response
    result = mcp._anchor_post({"hash_hex": "b4" * 32})
    assert result["error"] == "payment_declined", result
    assert calls == [("POST", "/api/anchor/paid")]
    assert "nothing was signed" in result["reason"]
    assert not (tmp_path / "spend" / "x402_spend.json").exists()


@pytest.mark.parametrize("case", ["api_key", "private", "c2pa", "zk"])
def test_paid_only_rejects_conflicting_credentials_or_unsupported_options_locally(
        monkeypatch, tmp_path, case):
    monkeypatch.setenv("ORPHO_X402_PAID_ONLY", "1")
    mcp = helpers._paying(monkeypatch, tmp_path, "https://orphograph.com")
    unexpected = lambda *a, **kw: pytest.fail("no HTTP call permitted")
    mcp._http, mcp._http_full = unexpected, unexpected
    payload = {"hash_hex": "b3" * 32}
    if case == "api_key":
        monkeypatch.setattr(mcp, "API_KEY", "not-real")
    elif case == "private":
        payload["private"] = True
    elif case == "c2pa":
        payload["c2pa_manifest_hash"] = "a1" * 32
    elif case == "zk":
        payload["zk_proof"] = {"fixture": True}
    result = mcp._anchor_post(payload)
    assert result["error"] == "x402_config"
    assert not (tmp_path / "spend" / "x402_spend.json").exists()
