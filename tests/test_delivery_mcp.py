import json
from test_mcp_x402_pay import _load

FLAG = "ORPHO_DELIVERY_PROOF_ENABLED"
PAID = "orphograph_delivery_proof"
FREE = "orphograph_verify_delivery_proof"


def invoke(m, name, args):
    return m.handle(
        dict(method="tools/call", id=1, params=dict(name=name, arguments=args))
    )


def value(result):
    return json.loads(result["result"]["content"][0]["text"])


def names(m):
    return {
        t["name"] for t in m.handle(dict(method="tools/list", id=1))["result"]["tools"]
    }


def test_gated(monkeypatch):
    m = _load(monkeypatch)
    monkeypatch.delenv(FLAG, raising=False)
    assert not {PAID, FREE} & names(m)
    assert "error" in invoke(m, PAID, {})
    monkeypatch.setenv(FLAG, "1")
    assert {PAID, FREE} <= names(m)
    assert (
        value(invoke(m, FREE, dict(record_id="../x")))["error"] == "invalid_record_id"
    )
    assert value(invoke(m, PAID, {}))["error"] == "invalid_request"
    req = dict(schema="orphograph.delivery-proof-request/v1")
    assert value(invoke(m, PAID, dict(request=req)))["error"] == "x402_config"
    rid = "dp_" + "a" * 32
    monkeypatch.setattr(m, "_http", lambda method, path: dict(method=method, path=path))
    assert value(invoke(m, FREE, dict(record_id=rid))) == dict(
        method="GET", path=f"/api/delivery-proof/{rid}/verify"
    )


def test_wrong_quote(monkeypatch):
    m = _load(monkeypatch)
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setattr(m, "_x402_payer", lambda: (None, None, 1, 1))
    calls = []

    def post(method, path, payload, headers):
        calls.append(path)
        return 402, {}, {}

    monkeypatch.setattr(m, "_http_full", post)
    payload = dict(schema="orphograph.delivery-proof-request/v1")
    assert value(invoke(m, PAID, dict(request=payload)))["error"] == "payment_declined"
    assert calls == ["/api/delivery-proof/paid"]


def test_paid_restart_uses_identical_signature(monkeypatch, tmp_path):
    import base64
    from test_mcp_x402_pay import _req, TEST_KEY_HEX, TEST_ADDR

    m = _load(monkeypatch)
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setattr(
        m, "_x402_payer", lambda: (int(TEST_KEY_HEX, 16), TEST_ADDR, 10, 5)
    )
    monkeypatch.setattr(m, "_spend_path", lambda: str(tmp_path / "spend"))
    quote = _req()
    quote["resource"] = {"url": m.BASE_URL + "/api/delivery-proof/paid"}
    signed = []

    def transport(method, path, payload, headers):
        if m._PAYMENT_SIGNATURE_HEADER not in headers:
            raw = base64.b64encode(json.dumps(quote).encode()).decode()
            return 402, {m._PAYMENT_REQUIRED_HEADER: raw}, quote
        signed.append(headers[m._PAYMENT_SIGNATURE_HEADER])
        if len(signed) == 1:
            return 503, {}, dict(retry_same_authorization=True)
        if len(signed) == 2:
            raise TimeoutError()
        return 200, {}, dict(record_id="dp_" + "b" * 32)

    monkeypatch.setattr(m, "_http_full", transport)
    args = dict(request=dict(schema="orphograph.delivery-proof-request/v1"))
    assert value(invoke(m, PAID, args))["error"] == "delivery_check_incomplete"
    assert value(invoke(m, PAID, args))["record_id"].startswith("dp_")
    assert len(signed) == 3 and len(set(signed)) == 1
    assert len(json.loads((tmp_path / "spend").read_text())["payments"]) == 1
    quote["accepts"][0]["amount"] = "20000"
    assert value(invoke(m, PAID, args))["error"] == "recovery_required"


def test_changed_selection_blocks_recovery(tmp_path, monkeypatch):
    from test_mcp_x402_pay import _req, TEST_ADDR

    m = _load(monkeypatch)
    monkeypatch.setattr(m, "_spend_path", lambda: str(tmp_path / "spend"))
    import pytest

    first = _req()["accepts"][0]
    second = dict(first, amount="20000")
    options = [first, second]
    auth = dict(value=first["amount"], validAfter="1", validBefore="2", nonce="test")
    assert m._proof_authorization(TEST_ADDR, {}, [options, first], auth, 100000)[0]
    with pytest.raises(ValueError):
        m._proof_authorization(TEST_ADDR, {}, [options, second], auth, 100000)
