"""Synthetic containment cases for the hosted MCP's bounded public lookup.

Receipt ids are alphabet-checked before use. These tests also force that
check to succeed, so a path that would leave the receipt store is refused
by the directory descriptor itself. No live customer receipt is read.
"""
from __future__ import annotations

import json
import os
import signal
import stat
import time
from pathlib import Path

import pytest

import chatgpt_remote
import engine
from conftest import make_pending_ots

ROOT = Path(__file__).resolve().parents[1]
HASH = "ab" * 32
CANARY = "CANARY-not-a-customer-secret@example.test"
MISSING = {"found": False, "error": "receipt not found"}
SCOPE = chatgpt_remote.SCOPE


def _store(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    monkeypatch.setattr(engine, "RECEIPTS_DIR", receipts)
    monkeypatch.setattr(engine, "LEDGER", tmp_path / "ledger.jsonl")
    return receipts


def _public(receipts, rid, **extra):
    folder = receipts / rid
    folder.mkdir()
    record = {"receipt_id": rid, "private": False, "hash_hex": HASH,
              "created_at": "2026-01-02T03:04:05+00:00", "pinned_count": 0}
    record.update(extra)
    (folder / "receipt.json").write_text(json.dumps(record))
    (folder / "a.ots").write_bytes(make_pending_ots(bytes.fromhex(HASH)))
    return folder


def _alarm(seconds):
    def _handle(_signum, _frame):
        raise TimeoutError("bounded lookup blocked")
    signal.signal(signal.SIGALRM, _handle)
    signal.alarm(seconds)


def test_public_projection_omits_customer_fields_and_keeps_limits(tmp_path, monkeypatch):
    receipts = _store(tmp_path, monkeypatch)
    _public(receipts, "public-one", client_label="NO_LABEL", owner_id="NO_OWNER",
            metadata={"expense": "NO_EXPENSE"}, notify_email=CANARY)
    found = engine.verify_bounded_public_receipt("public-one")
    assert found["found"] is True and found["private"] is False
    assert found["hash_hex"] == HASH and found["calendars_ok"] == 1
    assert set(found) == {"receipt_id", "found", "private", "hash_hex", "kind",
                          "calendars_ok", "calendars_pinned_ok", "bitcoin_attested",
                          "btc_pinned_at"}
    body = chatgpt_remote.tool_call(engine.verify_bounded_public_receipt,
                                    chatgpt_remote.STATUS, {"receipt_id": "public-one"})
    text = json.dumps(body)
    assert CANARY not in text and "NO_LABEL" not in text and "NO_OWNER" not in text
    assert body["structuredContent"]["recorded_bitcoin_status"] == "pending"
    assert body["structuredContent"]["scope"] == SCOPE


def test_private_and_missing_are_the_same_tool_result(tmp_path, monkeypatch):
    receipts = _store(tmp_path, monkeypatch)
    _public(receipts, "private-one", private=True, notify_email=CANARY,
            client_label="NO_LABEL", owner_id="NO_OWNER")
    private = engine.verify_bounded_public_receipt("private-one")
    missing = engine.verify_bounded_public_receipt("no-such-receipt")
    assert private["found"] is False and missing["found"] is False
    assert private["error"] == missing["error"] == "receipt not found"
    left = chatgpt_remote.tool_call(engine.verify_bounded_public_receipt,
                                    chatgpt_remote.STATUS, {"receipt_id": "private-one"})
    right = chatgpt_remote.tool_call(engine.verify_bounded_public_receipt,
                                     chatgpt_remote.STATUS, {"receipt_id": "no-such-receipt"})
    assert left == right
    assert left["isError"] is True
    assert left["structuredContent"] == {"status": "receipt_unavailable", "scope": SCOPE}
    assert CANARY not in json.dumps(left)
    samples = []
    for _ in range(30):
        started = time.perf_counter()
        engine.verify_bounded_public_receipt("private-one")
        samples.append(("private", time.perf_counter() - started))
        started = time.perf_counter()
        engine.verify_bounded_public_receipt("no-such-receipt")
        samples.append(("missing", time.perf_counter() - started))
    private_times = sorted(t for kind, t in samples if kind == "private")
    missing_times = sorted(t for kind, t in samples if kind == "missing")
    gap = abs(private_times[len(private_times) // 2] - missing_times[len(missing_times) // 2])
    # Both are local directory operations. A multi-millisecond gap would mean
    # one path did extra proof or network work.
    assert gap < 0.05
    assert private_times[-1] < 0.05 and missing_times[-1] < 0.05


def test_directory_and_file_substitution_stay_inside_the_store(tmp_path, monkeypatch):
    receipts = _store(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = {"receipt_id": "linked", "private": False, "hash_hex": "cd" * 32,
              "notify_email": CANARY, "pinned_count": 1,
              "btc_pinned_at": "2026-01-02T03:04:05+00:00"}
    (outside / "receipt.json").write_text(json.dumps(secret))
    (outside / "a.ots").write_bytes(make_pending_ots(bytes.fromhex("cd" * 32)))
    (receipts / "linked").symlink_to(outside, target_is_directory=True)
    linked = engine.verify_bounded_public_receipt("linked")
    assert linked["found"] is False
    assert CANARY not in json.dumps(linked)
    folder = receipts / "symfile"
    folder.mkdir()
    (folder / "receipt.json").symlink_to(outside / "receipt.json")
    assert engine.verify_bounded_public_receipt("symfile")["found"] is False


def test_validation_bypass_cannot_leave_the_open_directory(tmp_path, monkeypatch):
    receipts = _store(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "receipt.json").write_text(json.dumps({
        "private": False, "hash_hex": HASH, "notify_email": CANARY}))
    monkeypatch.setattr(engine, "_is_receipt_id", lambda _value: True)
    for bad in ("../outside", "..", ".", "/etc/passwd", "outside/../../outside",
                "a/b", "a\x00b", "", "foo/"):
        result = engine.verify_bounded_public_receipt(bad)
        assert result["found"] is False, bad
        assert CANARY not in json.dumps(result)


def test_nonregular_files_fail_closed(tmp_path, monkeypatch):
    receipts = _store(tmp_path, monkeypatch)
    fifo_dir = receipts / "fifo-meta"
    fifo_dir.mkdir()
    os.mkfifo(fifo_dir / "receipt.json")
    _alarm(2)
    try:
        fifo = engine.verify_bounded_public_receipt("fifo-meta")
    finally:
        signal.alarm(0)
    assert fifo["found"] is False
    nested = receipts / "fifo-proof"
    _public(receipts, "fifo-proof")
    os.mkfifo(nested / "b.ots")
    _alarm(2)
    try:
        with pytest.raises(OSError):
            engine.verify_bounded_public_receipt("fifo-proof")
    finally:
        signal.alarm(0)
    tool = chatgpt_remote.public_record(engine.verify_bounded_public_receipt, "fifo-proof")
    assert tool[0] == "office_unavailable"
    as_dir = receipts / "dir-meta"
    as_dir.mkdir()
    (as_dir / "receipt.json").mkdir()
    assert engine.verify_bounded_public_receipt("dir-meta")["found"] is False
    dev = os.open("/dev", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    opened = []
    real_open = os.open

    def _spy(path, flags, mode=0o777, *, dir_fd=None):
        opened.append(path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", _spy)
    try:
        with pytest.raises(OSError):
            engine._read_contained_file(dev, "null", 64)
    finally:
        os.close(dev)
    assert "null" not in opened


def test_malformed_metadata_matches_a_missing_receipt(tmp_path, monkeypatch):
    receipts = _store(tmp_path, monkeypatch)
    for rid, body in (("broken", "{"), ("array", "[1,2,3]"),
                      ("ownerless", json.dumps({"hash_hex": HASH, "owner_id": "NO_OWNER"}))):
        folder = receipts / rid
        folder.mkdir()
        (folder / "receipt.json").write_text(body)
    for rid in ("broken", "array", "ownerless", "no-such-receipt"):
        assert engine.verify_bounded_public_receipt(rid)["found"] is False
        got = chatgpt_remote.tool_call(engine.verify_bounded_public_receipt,
                                       chatgpt_remote.STATUS, {"receipt_id": rid})
        assert got["structuredContent"]["status"] == "receipt_unavailable"
        assert "NO_OWNER" not in json.dumps(got)


def test_proof_and_byte_limits_fail_closed(tmp_path, monkeypatch):
    receipts = _store(tmp_path, monkeypatch)
    many = _public(receipts, "many-proofs")
    for i in range(8):
        (many / f"extra-{i}.ots").write_bytes(b"x")
    with pytest.raises(OSError, match="proof count"):
        engine.verify_bounded_public_receipt("many-proofs")
    assert chatgpt_remote.public_record(
        engine.verify_bounded_public_receipt, "many-proofs")[0] == "office_unavailable"
    crowded = _public(receipts, "crowded")
    for i in range(40):
        (crowded / f"note-{i}").write_text("x")
    with pytest.raises(OSError, match="entry limit"):
        engine.verify_bounded_public_receipt("crowded")
    huge = receipts / "huge-meta"
    huge.mkdir()
    (huge / "receipt.json").write_bytes(b"{" + b" " * engine._HOSTED_META_MAX)
    assert engine.verify_bounded_public_receipt("huge-meta")["found"] is False
    huge_proof = _public(receipts, "huge-proof")
    (huge_proof / "a.ots").write_bytes(b"0" * (engine._HOSTED_PROOF_MAX + 1))
    with pytest.raises(OSError, match="unavailable"):
        engine.verify_bounded_public_receipt("huge-proof")


def test_website_verifier_refuses_escape_and_symlink(tmp_path, monkeypatch):
    receipts = _store(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "receipt.json").write_text(json.dumps({
        "receipt_id": "x", "private": False, "hash_hex": HASH,
        "created_at": "2026-01-02T03:04:05+00:00", "notify_email": CANARY,
    }))
    (receipts / "linked").symlink_to(outside, target_is_directory=True)
    for bad in ("linked", "../outside", "/etc/passwd"):
        result = engine.verify_receipt(bad)
        assert result["found"] is False
        assert CANARY not in json.dumps(result)
    _public(receipts, "public-one")
    found = engine.verify_receipt("public-one")
    assert found["found"] is True and found["hash_hex"] == HASH


def test_stdio_bundle_asks_the_office_over_http(monkeypatch):
    """The local stdio package does not open the receipt store."""
    import sys
    sys.path.insert(0, str(ROOT / "mcp"))
    import orphograph_mcp as local_mcp

    calls = []

    def _http(method, path, body=None):
        calls.append((method, path, body))
        return {"error": "receipt not found", "status": 404}

    monkeypatch.setattr(local_mcp, "_http", _http)
    out = local_mcp.tool_verify_receipt({"receipt_id": "public-one"})
    assert calls == [("GET", "/api/verify/public-one", None)]
    assert out["ok"] is False
    assert "CANARY" not in json.dumps(out)


def test_lookup_does_not_anchor_pay_mail_or_append_the_ledger(tmp_path, monkeypatch):
    receipts = _store(tmp_path, monkeypatch)
    _public(receipts, "public-one", notify_email=CANARY)
    _public(receipts, "private-one", private=True, notify_email=CANARY)

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("hosted lookup reached a side-effect entry point")

    monkeypatch.setattr(engine, "_append_ledger", _forbidden)
    monkeypatch.setattr(engine, "_submit", _forbidden)
    monkeypatch.setattr(engine, "anchor_hash", _forbidden)
    import socket
    import urllib.request
    import mailer
    monkeypatch.setattr(urllib.request, "urlopen", _forbidden)
    monkeypatch.setattr(socket, "create_connection", _forbidden)
    monkeypatch.setattr(mailer, "_send", _forbidden)
    import stripe_api
    for name in ("charges_enabled", "create_checkout_session", "record_x402_payment"):
        monkeypatch.setattr(stripe_api, name, _forbidden)
    before = {path.name for path in tmp_path.iterdir()}
    for rid in ("public-one", "private-one", "no-such-receipt"):
        chatgpt_remote.tool_call(engine.verify_bounded_public_receipt,
                                 chatgpt_remote.STATUS, {"receipt_id": rid})
        chatgpt_remote.tool_call(engine.verify_bounded_public_receipt,
                                 chatgpt_remote.MATCH,
                                 {"receipt_id": rid, "sha256_hex": HASH})
    assert {path.name for path in tmp_path.iterdir()} == before
    assert not (tmp_path / "ledger.jsonl").exists()
    assert stat.S_ISDIR((receipts / "public-one").stat().st_mode)
