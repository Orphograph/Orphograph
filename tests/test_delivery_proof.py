"""Private inputs are synthesized at runtime. No payments or network calls."""

import base64, hashlib, json, secrets, sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import delivery_proof as dp
import _ed25519


def sample():
    seed = secrets.token_bytes(32)
    pub = _ed25519.publickey(seed)
    data = b'{"ok":true}'
    file = dict(
        path="out.json", size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest()
    )
    payload = dict(
        order_id="o",
        attempt_id="a",
        revision="1",
        created_at="2027-01-01T01:00:00Z",
        files=[dict(file, media_type="application/json")],
    )
    signature = _ed25519.signature(bytes.fromhex(dp.digest(payload)), seed, pub)
    manifest = dict(
        payload=payload,
        signature=dict(alg="ed25519", signer=pub.hex(), value=signature.hex()),
    )
    cs = [dict(path=file["path"], type="size_range", min_bytes=2, max_bytes=50)]
    terms = dict(files=[file.copy()], criteria=cs, expected_signer=pub.hex())
    order = dict(
        order_id="o", attempt_id="a", revision="1", source="buyer_asserted", terms=terms
    )
    return dict(
        schema="orphograph.delivery-proof-request/v1",
        order=order,
        delivery=dict(
            mode="hash_only", manifest=manifest, observed_files=[file.copy()]
        ),
        payment_reference=None,
    )


def evaluate(x, **kw):
    return dp.inspect_request(dp.canonical(x), **kw)[1]


def codes(r):
    return {v["code"] for v in r["reasons"]}


def test_binding():
    x = sample()
    r = evaluate(x)
    assert r["verdict"] == "accept" and r["payment_state"] == "not_supplied"
    assert dp.canonical({"\ue000": 1, "😀": None}) == '{"😀":null,"\ue000":1}'.encode()
    assert (
        dp.digest({})
        == "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
    )
    assert evaluate(json.loads(json.dumps(x, sort_keys=True))) == r
    x["order"]["pinned_order_sha256"] = r["order_sha256"]
    assert evaluate(x)["order_sha256"] == r["order_sha256"]
    x["order"]["terms"]["not_after"] = "2026-12-01T00:00:00Z"
    x["delivery"]["pinned_manifest_sha256"] = "0" * 64
    x["delivery"]["manifest"]["payload"]["attempt_id"] = "b"
    x["delivery"]["manifest"]["payload"]["order_id"] = "wrong"
    x["order"]["terms"]["expected_signer"] = "0" * 64
    assert codes(evaluate(x)) == {
        "ORDER_HASH_MISMATCH",
        "MANIFEST_HASH_MISMATCH",
        "MANIFEST_SIGNATURE_INVALID",
        "MANIFEST_SIGNER_MISMATCH",
        "MANIFEST_TIME_OUT_OF_WINDOW",
        "MANIFEST_ORDER_MISMATCH",
        "MANIFEST_ATTEMPT_MISMATCH",
    }


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b'{"x":0,"x":1}',
        b'{"a":NaN}',
        b"1.2",
        b"9007199254740992",
        b"\xff",
        b'"\\ud800"',
        b"[" * 20 + b"]" * 20,
    ],
)
def test_strict_json(raw):
    with pytest.raises(dp.Invalid):
        dp.parse(raw)


def test_files():
    x = sample()
    d = x["delivery"]
    f = d["observed_files"][0]
    f.update(sha256="0" * 64, size_bytes=999)
    assert codes(evaluate(x)) == {
        "FILE_HASH_MISMATCH",
        "FILE_SIZE_MISMATCH",
        "CONTENT_CHECK_FAILED",
    }
    f["path"] = "wrong"
    assert codes(evaluate(x)) == {"FILE_UNEXPECTED", "FILE_MISSING"}
    d["observed_files"].append(f)
    with pytest.raises(dp.Invalid):
        evaluate(x)


def test_inline():
    x = sample()
    cs = x["order"]["terms"]["criteria"]
    cs.extend(
        [
            dict(path="out.json", type="magic_bytes", hex="7b"),
            dict(path="out.json", type="json_parses"),
            dict(
                path="out.json",
                type="json_schema",
                schema={"type": "object", "required": ["ok"]},
            ),
        ]
    )
    assert codes(evaluate(x)) == {"CONTENT_UNAVAILABLE"}
    d = x["delivery"]
    d.update(
        mode="inline",
        inline_files={"out.json": base64.b64encode(b'{"ok":true}').decode()},
    )
    assert evaluate(x)["verdict"] == "accept"
    d["inline_files"]["out.json"] = "AA=="
    assert codes(evaluate(x)) == {
        "CONTENT_CHECK_FAILED",
        "FILE_SIZE_MISMATCH",
        "FILE_HASH_MISMATCH",
    }
    cs[-1]["schema"]["$ref"] = "remote"
    with pytest.raises(dp.Invalid):
        evaluate(x)


def test_claims_are_not_observations():
    x = sample()
    terms = dict(
        rail="base_x402",
        network="eip155:8453",
        asset="token",
        issuer=None,
        amount="123",
        payee="seller",
    )
    x["order"]["terms"]["expected_payment"] = terms
    reference = dict(terms, transaction="event1", event="0")
    x["payment_reference"] = reference
    assert evaluate(x)["payment_state"] == "unknown"
    assert evaluate(x, observe=lambda _: reference)["payment_state"] == "observed_match"
    for k in ["payee", "asset", "amount"]:
        other = dict(reference, **{k: "234"})
        r = evaluate(x, observe=lambda _: other)
        assert r["payment_state"] == "observed_mismatch" and codes(r) == {
            "PAYMENT_REFERENCE_MISMATCH"
        }
        x["payment_reference"] = other
        assert evaluate(x)["verdict"] == "reject"
        x["payment_reference"] = reference
    assert (
        evaluate(x, observe=lambda _: dict(reference, event="2"))["payment_state"]
        == "unknown"
    )


def test_provider_cannot_rewrite_bound_request():
    x = sample()
    p = dict(
        rail="base_x402",
        network="eip155:8453",
        asset="token",
        issuer=None,
        amount="123",
        payee="seller",
    )
    x["order"]["terms"]["expected_payment"] = p
    ref = dict(p, transaction="test", event="0")
    x["payment_reference"] = ref

    def change(row):
        row["event"] = "1"
        return row

    result = evaluate(x, observe=change)
    assert (
        result["request_sha256"] == dp.digest(x)
        and result["payment_state"] == "unknown"
    )
    x["payment_reference"] = dict(ref, amount="456")
    assert evaluate(x, observe=lambda _: ref)["payment_state"] == "observed_mismatch"
    with pytest.raises(dp.Invalid):
        evaluate(x, observe=lambda _: {})


def test_inline_decimal_syntax():
    x = sample()
    x["order"]["terms"]["criteria"] = [dict(type="json_parses", path="out.json")]
    x["delivery"].update(
        mode="inline",
        inline_files={"out.json": base64.b64encode(b'{"n":1.25}').decode()},
    )
    assert "CONTENT_CHECK_FAILED" not in codes(evaluate(x))
