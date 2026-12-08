"""Receipt lookup compatibility using ordinary synthetic files. No egress."""
import os
import json

import _srv
import engine
import pytest

from conftest import make_pending_ots

HASH = "ab" * 32


def _make_receipt(store, name, **extra):
    target = store / name
    target.mkdir()
    meta = {"receipt_id": name, "created_at": "2026-01-02T03:04:05+00:00",
            "hash_hex": HASH, "private": False}
    meta.update(extra)
    (target / "receipt.json").write_text(json.dumps(meta), encoding="utf-8")
    (target / "a.ots").write_bytes(make_pending_ots(bytes.fromhex(HASH)))
    return target


def test_website_retains_full_shape_and_separate_size_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "RECEIPTS_DIR", tmp_path)
    _make_receipt(tmp_path, "prior")
    _make_receipt(tmp_path, "current", client_label="public label",
                  metadata={"description": "a" * engine._HOSTED_META_MAX},
                  lineage={"parent_receipt_id": "prior", "relation": "revision"})
    legacy = engine.verify_receipt("current")
    assert legacy["found"] is True
    assert legacy["client_label"] == "public label"
    assert legacy["lineage"]["parent_receipt_found"] is True
    assert legacy["checks"] == [{"file": "a.ots", "magic_ok": True,
                                "hash_match": True, "ok": True}]
    assert engine.verify_bounded_public_receipt("current")["found"] is False


def test_legacy_owner_record_is_available_to_existing_access_layer(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "RECEIPTS_DIR", tmp_path)
    _make_receipt(tmp_path, "owned", private=True, owner_id="synthetic-owner")
    assert engine.verify_receipt("owned")["owner_id"] == "synthetic-owner"
    assert engine.verify_receipt("owned", public_only=True) == {
        "receipt_id": "owned", "found": False, "error": "receipt not found"}
    assert engine.verify_bounded_public_receipt("owned")["found"] is False


@pytest.mark.parametrize("reader", [engine.verify_receipt, engine.verify_bounded_public_receipt])
def test_receipt_lookup_does_not_leak_scandir_descriptor(tmp_path, monkeypatch, reader):
    monkeypatch.setattr(engine, "RECEIPTS_DIR", tmp_path)
    _make_receipt(tmp_path, "current")
    for_scandir = []
    scandir = os.scandir

    def capture(entry):
        if type(entry) is int:
            for_scandir.append(entry)
        return scandir(entry)

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", capture)
        assert reader("current")["found"] is True

    assert len(for_scandir) == 1
    with pytest.raises(OSError):
        os.fstat(for_scandir[0])


@pytest.fixture
def local_a2a(tmp_path):
    store = tmp_path / "receipts"
    store.mkdir()
    _make_receipt(store, "synthetic-valid")
    yield from _srv.server_processes(tmp_path, stub_calendars=True,
                                    egress_guard=True, ORPHO_A2A_ENABLED="1")


def test_a2a_verifies_synthetic_public_receipt_over_existing_transport(local_a2a):
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "message/send",
        "params": {"message": {"kind": "message", "role": "user",
                               "messageId": "synthetic-reader",
                               "parts": [{"kind": "data", "data": {
                                   "skill": "verify_receipt",
                                   "receipt_id": "synthetic-valid",
                                   "sha256_hex": HASH,
                               }}]}},
    }
    status, response = _srv.post_json(local_a2a, "/a2a", payload, {"Host": "orphograph.com"})
    reply = _srv.ok_json(status, response)["result"]["parts"][0]["data"]
    assert reply["status"] == "ok"
    assert reply["match"] is True
    status, _ = _srv.post_json(local_a2a, "/not-a2a", payload, {"Host": "orphograph.com"})
    assert status == 404
