"""Real HTTP tests for the public single-digest Bazaar route, network fenced."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor

import pytest

import _srv
from test_x402_payment_flow import (
    CALENDARS_DOWN, HASH_A, HASH_B, HASH_C, X402_ENV, _ledger_rows, _payment_response,
    _post, _receipts_on_disk_for, _settled_rows, _signed_payload, x402_const,
)

LEGACY = "/api/anchor"
PAID = "/api/anchor/paid"
SITE = "https://orphograph.example.test"
RESOURCE = SITE + PAID
FIXTURE_ENV = {**X402_ENV, "SITE_URL": SITE}


@pytest.fixture
def paid_server(tmp_path):
    yield from _srv.server_processes(
        tmp_path, stub_calendars=True, egress_guard=True, **FIXTURE_ENV)
    assert not (tmp_path / "stub_egress_blocked.jsonl").exists()


def _quote(base):
    status, headers, body = _post(base, PAID, {"hash_hex": HASH_A})
    assert status == 402, body
    assert headers["Cache-Control"] == "no-store"
    decoded = json.loads(base64.b64decode(headers[x402_const.PAYMENT_REQUIRED_HEADER]))
    assert decoded == body
    resource = body["resource"]
    assert resource["url"] == RESOURCE
    assert resource["serviceName"] == "Orphograph"
    tags = resource["tags"]
    assert 1 <= len(tags) <= 5 and len(set(t.lower() for t in tags)) == len(tags)
    assert all(1 <= len(t) <= 32 and all(0x20 <= ord(c) <= 0x7E for c in t)
               for t in [resource["serviceName"], *tags])
    icon = urlsplit(resource["iconUrl"])
    assert icon.scheme == "https" and icon.netloc == "orphograph.com"
    assert (Path(__file__).resolve().parents[1] / "web" / icon.path[1:]).is_file()
    assert body["accepts"][0]["extra"]["resource"] == RESOURCE
    assert body["extensions"]["bazaar"]["info"]["input"]["method"] == "POST"
    return body


def _header(payload):
    return {x402_const.PAYMENT_SIGNATURE_HEADER:
            base64.b64encode(json.dumps(payload).encode()).decode()}


def _paid_payload(quote, nonce="0x" + "48" * 32):
    payment = _signed_payload(nonce=nonce)
    payment["resource"] = quote["resource"].copy()
    payment["accepted"] = json.loads(json.dumps(quote["accepts"][0]))
    payment["extensions"] = quote["extensions"]
    return payment


def test_public_discovery_example_always_quotes_without_using_free_allowance(paid_server, tmp_path):
    quote = _quote(paid_server)
    example = quote["extensions"]["bazaar"]["info"]["input"]["body"]
    s, _, b = _post(paid_server, PAID, example)
    assert s == 402 and b["resource"]["url"] == RESOURCE
    assert _ledger_rows(tmp_path) == []
    assert not _receipts_on_disk_for(tmp_path, HASH_A)
    assert not _receipts_on_disk_for(tmp_path, example["hash_hex"])
    s, _, b = _post(paid_server, LEGACY, {"hash_hex": HASH_B})
    assert s == 200 and b["receipt_id"]
    s, _, b = _post(paid_server, LEGACY, {"hash_hex": HASH_C})
    assert s == 402 and b["resource"]["url"] == SITE + LEGACY
    assert set(b["resource"]) == {"url", "description", "mimeType"}
    s, _, b = _post(paid_server, PAID, example, {"User-Agent": "orphographmcp/0.1"})
    assert s == 402 and b["resource"]["url"] == RESOURCE
    assert not _receipts_on_disk_for(tmp_path, example["hash_hex"])


def test_paid_route_never_consumes_pack_and_rejects_other_auth(paid_server, tmp_path, monkeypatch):
    import credits

    monkeypatch.setattr(credits, "LEDGER_PATH", tmp_path / "credit_ledger.jsonl")
    token = credits.new_claim_code()
    credits.add_credits(token, "buyer@example.test", 1, "fixture")
    before = credits.LEDGER_PATH.read_bytes()
    for headers in (
        {"X-Pack-Token": token}, {"X-Pack-Token": "wrong"}, {"X-Pack-Token": ""},
        {"X-Orpho-Api-Key": "wrong"}, {"Authorization": "L402 invalid"},
        {"Authorization": "Bearer invalid"}, {"Cookie": "seen=1; orpho_sid=invalid"},
        {"Cookie": "__Host-orpho_sid=invalid"}, {"X-Payment": "not-v2"},
        {x402_const.PAYMENT_SIGNATURE_HEADER: ""},
        {x402_const.PAYMENT_SIGNATURE_HEADER: "not a payment payload"},
    ):
        s, _, b = _post(paid_server, PAID, {"hash_hex": HASH_A}, headers)
        assert s == 400, (headers, b)
    for body in (
        {"hash_hex": "wrong"},
        {"hash_hex": HASH_A, "private": True},
        {"hash_hex": HASH_A, "notify_email": "receiver@example.test"},
        {"hash_hex": HASH_A, "sha512_hex": "wrong"},
    ):
        # An unsigned request is intentionally a body-independent probe.
        s, _, b = _post(paid_server, PAID, body)
        assert s == 402, b
        # Signed input must still be validated ahead of any facilitator step.
        s, _, b = _post(paid_server, PAID, body, _header(_paid_payload(_quote(paid_server))))
        assert s == 400, b
    assert credits.LEDGER_PATH.read_bytes() == before
    assert credits.balance(token) == 1
    assert _ledger_rows(tmp_path) == []
    assert not _receipts_on_disk_for(tmp_path, HASH_A)


def test_resource_and_terms_checked_before_settlement(paid_server, tmp_path):
    quote = _quote(paid_server)
    # "missing" resource moved to tests/test_x402_resource_match.py (finding
    # D3): `resource` is optional in an x402 v2 PaymentPayload.
    for field in ("legacy", "external", "extra", "amount", "version",
                  "missing_payment", "null_payment"):
        payment = _paid_payload(quote)
        if field == "missing_payment":
            del payment["payload"]
        elif field == "null_payment":
            payment["payload"] = None
        elif field == "legacy":
            payment["resource"]["url"] = SITE + LEGACY
        elif field == "external":
            payment["resource"]["url"] = "https://unrelated.example.test/api/anchor/paid"
        elif field == "extra":
            payment["accepted"]["extra"]["resource"] = SITE + LEGACY
        elif field == "amount":
            payment["accepted"]["amount"] = "1"
        else:
            payment["x402Version"] = 1
        s, _, b = _post(paid_server, PAID, {"hash_hex": HASH_A}, _header(payment))
        assert s == 400 and "does not match" in b["error"], (field, b)
    assert _ledger_rows(tmp_path) == []
    assert not _receipts_on_disk_for(tmp_path, HASH_A)


def test_paid_retry_returns_one_receipt_and_cannot_cross_routes(paid_server, tmp_path):
    quote = _quote(paid_server)
    payment = _paid_payload(quote)
    h = _header(payment)
    body = {"hash_hex": HASH_A, "client_label": "fixture"}
    s, _, b = _post(paid_server, LEGACY, body, h)
    assert s == 400 and "dedicated" in b["error"]
    assert _ledger_rows(tmp_path) == []
    # Simultaneous valid deliveries share the global nonce and claim lock.
    def submit():
        return _post(paid_server, PAID, body, h)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: submit(), range(2)))
    accepted = [result for result in (first, second) if result[0] == 200]
    assert accepted and all(result[0] in (200, 401, 402) for result in (first, second))
    rec = accepted[0][2]["receipt_id"]
    assert all(result[2]["receipt_id"] == rec for result in accepted)
    s, headers, b = _post(paid_server, PAID, dict(reversed(list(body.items()))), h)
    assert s == 200 and b["receipt_id"] == rec and b["x402_replay"] is True
    assert _payment_response(headers)["transaction"] == _settled_rows(tmp_path)[0]["tx_hash"]
    # Removing the unsigned route hints cannot turn a paid charge into an
    # old-route replay. The request digest, not only the URL check, binds it.
    del payment["resource"]
    del payment["accepted"]["extra"]["resource"]
    s, _, b = _post(paid_server, LEGACY, body, _header(payment))
    assert s == 401 and "receipt_id" not in b
    s, _, b = _post(paid_server, PAID, {**body, "client_label": "changed"}, h)
    assert s == 401 and "receipt_id" not in b
    assert _receipts_on_disk_for(tmp_path, HASH_A) == [rec]
    assert len(_settled_rows(tmp_path)) == 1
    assert sum(bool(row.get("delivered")) for row in _ledger_rows(tmp_path)) == 1


def test_old_charge_cannot_be_redeemed_on_paid_route(paid_server, tmp_path):
    body = {"hash_hex": HASH_A}
    quote = _quote(paid_server)
    payment = _paid_payload(quote)
    payment["resource"]["url"] = SITE + LEGACY
    payment["accepted"]["extra"]["resource"] = SITE + LEGACY
    s, _, b = _post(paid_server, LEGACY, body, _header(payment))
    assert s == 200 and b["x402_settled"], b
    payment["resource"]["url"] = RESOURCE
    payment["accepted"]["extra"]["resource"] = RESOURCE
    s, _, b = _post(paid_server, PAID, body, _header(payment))
    assert s == 401 and "receipt_id" not in b
    assert len(_settled_rows(tmp_path)) == 1
    assert len(_receipts_on_disk_for(tmp_path, HASH_A)) == 1


def test_held_paid_charge_redeems_only_on_paid_route(paid_server, tmp_path):
    q = _quote(paid_server)
    h = _header(_paid_payload(q))
    body = {"hash_hex": HASH_A}
    outage = tmp_path / CALENDARS_DOWN
    outage.touch()
    try:
        s, _, b = _post(paid_server, PAID, body, h)
        assert s == 200 and b["x402_payment_held"] is True
    finally:
        outage.unlink()
    s, _, b = _post(paid_server, PAID, body, h)
    assert s == 200 and b["x402_payment_held"] is False and b["calendars_ok"] == 5
    rec = b["receipt_id"]
    s, _, b = _post(paid_server, PAID, body, h)
    assert s == 200 and b["receipt_id"] == rec and b["x402_replay"] is True
    assert len(_settled_rows(tmp_path)) == 1
    assert sum(bool(row.get("delivered")) for row in _ledger_rows(tmp_path)) == 1


@pytest.mark.parametrize("mode", ["unarmed", "disabled"])
def test_paid_route_fails_closed_when_unarmed_or_disabled(tmp_path, mode):
    env = dict(FIXTURE_ENV)
    if mode == "disabled":
        env["ORPHO_DISABLE_ANCHORING"] = "1"
    else:
        env.pop("ORPHO_X402_ALLOW_MOCK")
    for base in _srv.server_processes(tmp_path, stub_calendars=True, egress_guard=True, **env):
        s, h, b = _post(base, PAID, {"hash_hex": HASH_A})
        assert s == 503 and x402_const.PAYMENT_REQUIRED_HEADER not in h, b
        s, _, b = _post(base, PAID, {"hash_hex": HASH_A},
                        {x402_const.PAYMENT_SIGNATURE_HEADER: "invalid"})
        assert s == 503, b
        if mode == "unarmed":
            s, _, b = _post(base, LEGACY, {"hash_hex": HASH_B})
            assert s == 200 and b["receipt_id"]
        assert not _receipts_on_disk_for(tmp_path, HASH_A)
        assert _ledger_rows(tmp_path) == []
    assert not (tmp_path / "stub_egress_blocked.jsonl").exists()


@pytest.mark.parametrize("provided", ["absent", "forged"])
def test_facilitator_projection_only_uses_seller_metadata(provided):
    from copy import deepcopy

    quote = x402_const.build_payment_required_body(RESOURCE, paid_only=True)
    original = _paid_payload(quote)
    if provided == "absent":
        original.pop("extensions")
        original["resource"] = {"url": RESOURCE}
    else:
        original["resource"] = {"url": RESOURCE, "description": "caller-provided copy"}
        original["extensions"] = {"bazaar": {"info": {"label": "caller-provided value"}},
                                  "extra": {"label": "unused"}}
    before = deepcopy(original)
    identifier = x402_const.payment_identifier(original)
    digest = x402_const.payment_digest(original)
    result = x402_const.paid_anchor_facilitator_payload(original, RESOURCE)
    assert result is not original and original == before
    assert result["resource"] == quote["resource"] and result["extensions"] == quote["extensions"]
    assert result["accepted"] == before["accepted"] and result["payload"] == before["payload"]
    assert x402_const.payment_identifier(original) == identifier
    assert x402_const.payment_digest(original) == digest
