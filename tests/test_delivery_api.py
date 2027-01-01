"""Network-fenced integration through the production x402 handler."""

from contextlib import contextmanager
import sqlite3, json
import _srv
from test_delivery_proof import sample
from test_x402_paid_anchor_route import FIXTURE_ENV, _header, _paid_payload
from test_x402_payment_flow import (
    _post,
    _settled_rows,
    _receipts_on_disk_for,
    CALENDARS_DOWN,
)
import delivery_store as store

serve = contextmanager(_srv.server_processes)
PAID = store.PAID
ENV = dict(
    stub_calendars=True,
    egress_guard=True,
    **FIXTURE_ENV,
    ORPHO_DELIVERY_PROOF_ENABLED="1",
)


def quote(base, x, nonce="aa"):
    status, headers, q = _post(base, PAID, x)
    assert status == 402, q
    assert q["resource"]["url"].endswith(PAID) and "extensions" not in q
    return _header(_paid_payload(dict(q, extensions={}), nonce="0x" + nonce * 32))


def test_default_off(tmp_path):
    with serve(tmp_path, stub_calendars=True, egress_guard=True, **FIXTURE_ENV) as base:
        assert _post(base, PAID, sample())[0] == 404
        for suffix in ("", "/verify"):
            assert (
                _srv.get_json(base, "/api/delivery-proof/dp_" + "a" * 32 + suffix)[0]
                == 404
            )
        assert not _settled_rows(tmp_path)


def test_record_failure_then_restart(tmp_path):
    x = sample()
    with serve(tmp_path, **ENV) as base:
        assert _post(base, PAID, dict(x, schema="bad"))[0] == 400
        headers = quote(base, x)
        assert _srv.get_json(base, "/api/delivery-proof/dp_" + "a" * 32)[0] == 404
        with sqlite3.connect(tmp_path / "delivery.sqlite3") as con:
            con.execute("""CREATE TRIGGER fail_link BEFORE UPDATE OF receipt ON proofs
                         BEGIN SELECT RAISE(ABORT,'disk fault'); END""")
        status, _, failure = _post(base, PAID, x, headers)
        assert status == 503 and failure.get("retry_same_authorization"), failure
        assert len(_settled_rows(tmp_path)) == 1
        with sqlite3.connect(tmp_path / "delivery.sqlite3") as con:
            (rid,) = con.execute(
                "SELECT id FROM proofs WHERE receipt IS NULL"
            ).fetchone()
            con.execute("DROP TRIGGER fail_link")
        assert _srv.get_json(base, "/api/delivery-proof/" + rid)[0] == 404
    with serve(tmp_path, **ENV) as base:
        status, _, r = _post(base, PAID, x, headers)
        assert status == 200 and r["x402_replay"] and r["verdict"] == "accept", r
        assert r["payment_state"] == "not_supplied"
        assert _receipts_on_disk_for(tmp_path, r["record_sha256"]) == [r["receipt_id"]]
        assert _post(base, PAID, x, headers)[2] == r
        assert _post(base, PAID, x, quote(base, x, "bb"))[2] == r
        status, env = _srv.get_json(base, r["record_url"])
        assert (
            status == 200
            and "verified" not in env
            and "out.json" not in json.dumps(env)
        )
        assert _srv.get_json(base, r["verify_url"])[1]["verified"]
        x["order"]["revision"] = "2"
        assert _post(base, PAID, x, headers)[0] == 401
        assert _post(base, PAID, x, quote(base, x, "cc"))[0] == 409
        assert len(_settled_rows(tmp_path)) == 1
        with sqlite3.connect(tmp_path / "delivery.sqlite3") as con:
            con.execute("UPDATE proofs SET digest=?", ("a" * 64,))
        assert not _srv.get_json(base, r["verify_url"])[1]["verified"]
    assert not (tmp_path / "stub_egress_blocked.jsonl").exists()


def test_held_redeems_reject(tmp_path):
    x = sample()
    x["delivery"]["observed_files"][0]["sha256"] = "0" * 64
    with serve(tmp_path, **ENV) as base:
        header = quote(base, x)
        down = tmp_path / CALENDARS_DOWN
        down.touch()
        assert _post(base, PAID, x, header)[0] == 503
        down.unlink()
        code, _, r = _post(base, PAID, x, header)
        assert code == 200 and r["verdict"] == "reject", r
        assert r["reasons"][0]["code"] == "FILE_HASH_MISMATCH"
        assert len(_settled_rows(tmp_path)) == 1


def test_independent_payment_observation_and_reuse(tmp_path):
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
    ref = dict(terms, transaction="test", event="0")
    x["payment_reference"] = ref
    directory = tmp_path / "delivery-observations"
    directory.mkdir()
    (directory / (store.event_key(ref) + ".json")).write_text(
        json.dumps(dict(state="final", source_sha256="a" * 64, event=ref))
    )
    with serve(tmp_path, **ENV) as base:
        code, _, r = _post(base, PAID, x, quote(base, x))
        assert code == 200 and r["payment_state"] == "observed_match", r
        x["order"]["attempt_id"] = "retry"
        assert _post(base, PAID, x, quote(base, x, "ff"))[0] == 409
        assert len(_settled_rows(tmp_path)) == 1


def test_office_charge_append_fails_after_settlement(tmp_path):
    x = sample()
    ledger = tmp_path / "x402_ledger.jsonl"
    with serve(tmp_path, **ENV) as base:
        headers = quote(base, x)
        ledger.symlink_to(tmp_path / "missing" / "ledger")
        status, _, fault = _post(base, PAID, x, headers)
        assert status == 503 and fault["retry_same_authorization"], fault
        assert fault["x402_transaction"] and "receipt_id" not in fault
        assert _post(base, PAID, x, headers)[0] == 503
        ledger.unlink()
    with serve(tmp_path, **ENV) as base:
        changed = dict(x, order=dict(x["order"], revision="2"))
        assert _post(base, PAID, changed, headers)[0] == 401
        assert not _settled_rows(tmp_path)
        status, _, r = _post(base, PAID, x, headers)
        assert status == 200, r
        assert _post(base, PAID, x, headers)[2]["receipt_id"] == r["receipt_id"]
        assert len(_settled_rows(tmp_path)) == 1
        assert _settled_rows(tmp_path)[0]["tx_hash"] == fault["x402_transaction"]
        assert _receipts_on_disk_for(tmp_path, r["record_sha256"]) == [r["receipt_id"]]


def test_missing_delivery_row_replays_single_physical_receipt(tmp_path):
    x = sample()
    with serve(tmp_path, **ENV) as base:
        headers = quote(base, x)
        r = _post(base, PAID, x, headers)[2]
        ledger = tmp_path / "x402_ledger.jsonl"
        # Reproduce durable state if the mark_delivered append was lost.
        lines = ledger.read_bytes().splitlines(keepends=True)
        assert len(lines) == 2 and json.loads(lines[-1])["delivered"]
        ledger.write_bytes(lines[0])
        assert _post(base, PAID, x, headers)[2]["receipt_id"] == r["receipt_id"]
        assert json.loads(ledger.read_bytes().splitlines()[-1])["delivered"]
        ledger.write_bytes(lines[0])
    with serve(tmp_path, **ENV) as base:
        assert len(ledger.read_bytes().splitlines()) == 1
        assert _post(base, PAID, x, headers)[2]["receipt_id"] == r["receipt_id"]
        assert _receipts_on_disk_for(tmp_path, r["record_sha256"]) == [r["receipt_id"]]
        assert len(_settled_rows(tmp_path)) == 1


def test_fresh_nonce_after_definite_refusal_only(tmp_path):
    x = sample()
    with serve(tmp_path, **ENV) as base:
        q = _post(base, PAID, x)[2]
        payment = _paid_payload(dict(q, extensions={}))
        payment["payload"]["mock_outcome"] = "settle_fail"
        assert _post(base, PAID, x, _header(payment))[0] == 402
        assert not _settled_rows(tmp_path)
        assert _post(base, PAID, x, quote(base, x, "ff"))[0] == 200
        assert len(_settled_rows(tmp_path)) == 1


def test_uncertain_transfer_cannot_change_authorization(tmp_path):
    x = sample()
    with serve(tmp_path, **ENV) as base:
        q = _post(base, PAID, x)[2]
        payment = _paid_payload(dict(q, extensions={}))
        payment["payload"]["mock_outcome"] = "unreachable_settle"
        assert _post(base, PAID, x, _header(payment))[0] == 503
        assert _post(base, PAID, x, quote(base, x, "ff"))[0] == 409
        assert not _settled_rows(tmp_path)


def test_concurrent_retry(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    x = sample()
    with serve(tmp_path, **ENV) as base:
        headers = quote(base, x)
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: _post(base, PAID, x, headers), range(4)))
        assert {s for s, _, _ in rows} == {200}
        assert len({r["receipt_id"] for _, _, r in rows}) == 1
        assert len(_settled_rows(tmp_path)) == 1
        r = rows[0][2]
        assert _receipts_on_disk_for(tmp_path, r["record_sha256"]) == [r["receipt_id"]]


def test_crash_after_anchor_before_either_link(tmp_path):
    x = sample()
    with serve(tmp_path, **ENV) as base:
        headers = quote(base, x)
        r = _post(base, PAID, x, headers)[2]
    # Recreate the durable state at the interruption point. The intent,
    # claim, charge and physical anchor survived. Neither link did.
    ledger = tmp_path / "x402_ledger.jsonl"
    ledger.write_bytes(ledger.read_bytes().splitlines(keepends=True)[0])
    with sqlite3.connect(tmp_path / "delivery.sqlite3") as con:
        con.execute("UPDATE proofs SET receipt=NULL")
        assert (
            con.execute("SELECT receipt FROM intents").fetchone()[0] == r["receipt_id"]
        )
    with serve(tmp_path, **ENV) as base:
        status, _, replay = _post(base, PAID, x, headers)
        assert status == 200 and replay["x402_replay"]
        assert replay["receipt_id"] == r["receipt_id"]
        assert _receipts_on_disk_for(tmp_path, r["record_sha256"]) == [r["receipt_id"]]
        assert len(_settled_rows(tmp_path)) == 1
        assert _srv.get_json(base, r["verify_url"])[1]["verified"]
