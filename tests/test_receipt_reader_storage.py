"""Receipt lookup compatibility using ordinary synthetic files. No egress."""
from types import SimpleNamespace

import os
import json

import app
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


def test_a2a_uses_same_bounded_public_lookup_without_changing_transport(monkeypatch):
    observed = []
    monkeypatch.setattr(app.a2a_remote.APP, "handle",
                        lambda handler, lookup, security_headers, **kwargs:
                        observed.append((handler.path, lookup)))
    handler = SimpleNamespace(path="/a2a")
    assert app.Handler._handle_a2a_public(handler) is True
    assert observed == [("/a2a", engine.verify_bounded_public_receipt)]
    assert app.Handler._handle_a2a_public(SimpleNamespace(path="/not-a2a")) is False
