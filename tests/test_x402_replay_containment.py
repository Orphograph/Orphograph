"""A paid replay must read the same contained receipt, never linked metadata.
All HTTP runs are the native egress-fenced mock fixture, not live purchases."""
from __future__ import annotations

import os

import pytest

from test_x402_paid_anchor_route import (
    PAID, HASH_A, _quote, _header, _paid_payload, paid_server,
)
from test_x402_payment_flow import _ledger_rows, _post, x402_const


@pytest.mark.parametrize("mutation", ["directory_link", "metadata_link", "invalid_utf8", "malformed_json", "overdeep_json", "huge_integer", "wrong_type", "wrong_receipt", "fifo"])
def test_replay_refuses_linked_or_unreadable_metadata(paid_server, tmp_path, mutation):
    headers = _header(_paid_payload(_quote(paid_server)))
    request = {"hash_hex": HASH_A}
    status, _, first = _post(paid_server, PAID, request, headers)
    assert status == 200 and first["x402_settled"] is True
    rid = first["receipt_id"]
    receipt = tmp_path / "receipts" / rid
    ledger_before = _ledger_rows(tmp_path)
    ledger_bytes = (tmp_path / "x402_ledger.jsonl").read_bytes()
    claim_bytes = (tmp_path / "x402_claimed.jsonl").read_bytes()
    if mutation == "directory_link":
        outside = tmp_path / "outside_receipt"
        receipt.rename(outside)
        receipt.symlink_to(outside, target_is_directory=True)
    elif mutation == "metadata_link":
        outside = tmp_path / "outside.json"
        (receipt / "receipt.json").rename(outside)
        (receipt / "receipt.json").symlink_to(outside)
    elif mutation == "fifo":
        (receipt / "receipt.json").unlink()
        os.mkfifo(receipt / "receipt.json")
    else:
        malformed = {
            "invalid_utf8": b"\xff",
            "malformed_json": b"{",
            "overdeep_json": b"[" * 2000 + b"]" * 2000,
            "huge_integer": b"1" * 5000,
            "wrong_type": b"[]",
            "wrong_receipt": b'{"receipt_id":"OtherId"}',
        }[mutation]
        (receipt / "receipt.json").write_bytes(malformed)
    status, h, replay = _post(paid_server, PAID, request, headers)
    assert status == 401 and replay.get("receipt_id") == rid
    assert "hash_hex" not in replay and "receipt_url" not in replay
    assert x402_const.PAYMENT_RESPONSE_HEADER not in h
    assert _ledger_rows(tmp_path) == ledger_before
    assert (tmp_path / "x402_ledger.jsonl").read_bytes() == ledger_bytes
    assert (tmp_path / "x402_claimed.jsonl").read_bytes() == claim_bytes


def test_replay_reuses_original_response_on_contained_receipt(paid_server, tmp_path):
    headers = _header(_paid_payload(_quote(paid_server)))
    request = {"hash_hex": HASH_A}
    status, h, first = _post(paid_server, PAID, request, headers)
    assert status == 200
    ledger_before = _ledger_rows(tmp_path)
    ledger_bytes = (tmp_path / "x402_ledger.jsonl").read_bytes()
    claim_bytes = (tmp_path / "x402_claimed.jsonl").read_bytes()
    status, h2, replay = _post(paid_server, PAID, request, headers)
    assert status == 200 and replay == {**first, "x402_replay": True}
    assert h2[x402_const.PAYMENT_RESPONSE_HEADER] == h[x402_const.PAYMENT_RESPONSE_HEADER]
    assert _ledger_rows(tmp_path) == ledger_before
    assert (tmp_path / "x402_ledger.jsonl").read_bytes() == ledger_bytes
    assert (tmp_path / "x402_claimed.jsonl").read_bytes() == claim_bytes


def test_distinct_calendar_replay_reads_only_open_directory(tmp_path, monkeypatch):
    """The valid metadata's directory remains the proof source if path moves."""
    import engine
    from test_distinct_calendars import A, ALICE, pending_body, proof
    rid = "FixtureReceipt1"
    root = tmp_path / "receipts"
    receipt = root / rid
    receipt.mkdir(parents=True)
    monkeypatch.setattr(engine, "RECEIPTS_DIR", root)
    record = {"receipt_id": rid, "successes": [{"calendar": A}, {"calendar": ALICE}]}
    (receipt / "a.ots").write_bytes(proof(pending_body("https://finney.calendar.eternitywall.com")))
    (receipt / "alice.ots").write_bytes(proof(pending_body(ALICE)))
    root_fd, receipt_fd = engine._contained_receipt_dir(rid)
    try:
        outside = tmp_path / "external.ots"
        outside.write_bytes(proof(pending_body(ALICE)))
        (receipt / "a.ots").unlink()
        (receipt / "a.ots").symlink_to(outside)
        # If the link is followed it says ALICE; static mapping also ALICE.
        # Change target to a distinct upstream and require static fallback.
        outside.write_bytes(proof(pending_body("https://finney.calendar.eternitywall.com")))
        assert engine.receipt_distinct_counts(record, receipt_fd=receipt_fd)["calendars_distinct_ok"] == 1
        # Actual in-directory proof must retain proof-first semantics.
        (receipt / "a.ots").unlink()
        (receipt / "a.ots").write_bytes(proof(pending_body("https://finney.calendar.eternitywall.com")))
        assert engine.receipt_distinct_counts(record, receipt_fd=receipt_fd)["calendars_distinct_ok"] == 2
        old = tmp_path / "old_receipt"
        receipt.rename(old)
        receipt.mkdir()
        (receipt / "a.ots").write_bytes(proof(pending_body(ALICE)))
        assert engine.receipt_distinct_counts(record, receipt_fd=receipt_fd)["calendars_distinct_ok"] == 2
    finally:
        os.close(receipt_fd)
        os.close(root_fd)


def test_paid_replay_linked_proof_uses_existing_unreadable_fallback(paid_server, tmp_path):
    from test_distinct_calendars import ALICE, pending_body, proof
    headers = _header(_paid_payload(_quote(paid_server)))
    request = {"hash_hex": HASH_A}
    status, h, first = _post(paid_server, PAID, request, headers)
    assert status == 200 and first["calendars_distinct_ok"] == 4
    ledger_before = _ledger_rows(tmp_path)
    ledger_bytes = (tmp_path / "x402_ledger.jsonl").read_bytes()
    claim_bytes = (tmp_path / "x402_claimed.jsonl").read_bytes()
    receipt = tmp_path / "receipts" / first["receipt_id"]
    outside = tmp_path / "outside.ots"
    outside.write_bytes(proof(pending_body(ALICE)))
    (receipt / "b.ots").unlink()
    (receipt / "b.ots").symlink_to(outside)
    status, h2, replay = _post(paid_server, PAID, request, headers)
    assert status == 200 and replay["x402_replay"] is True
    assert replay["calendars_distinct_ok"] == 4
    assert h2[x402_const.PAYMENT_RESPONSE_HEADER] == h[x402_const.PAYMENT_RESPONSE_HEADER]
    assert _ledger_rows(tmp_path) == ledger_before
    assert (tmp_path / "x402_ledger.jsonl").read_bytes() == ledger_bytes
    assert (tmp_path / "x402_claimed.jsonl").read_bytes() == claim_bytes
