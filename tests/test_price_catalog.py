"""The price note and the listing diff both come from server/prices.json."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import price_note  # noqa: E402
import public_config  # noqa: E402

CATALOG = json.loads((ROOT / "server/prices.json").read_text(encoding="utf-8"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_config_note_matches_the_generator_sentence():
    text = price_note.note(CATALOG)
    assert text == public_config.snapshot()["price_note"]
    assert "Direct x402 is 0.01 USDC" in text
    assert "0.50 USDC" in text
    assert "ACP adds escrow and marketplace fees" in text
    assert "not post-quantum" in text
    assert "quantum-proof" not in text


def test_generated_docs_contain_the_note():
    note = price_note.note(CATALOG)
    for rel in ("README.md", "mcp/README.md", "web/docs/agents.html"):
        assert note in (ROOT / rel).read_text(encoding="utf-8"), rel


def test_listing_judge_flags_only_a_parsed_disagreement():
    mod = _load("check_published_prices", ROOT / "tools/check_published_prices.py")
    match = mod.judge_text(CATALOG, price_note.note(CATALOG))
    assert match == {"status": "verified", "drift": False, "detail": "parsed prices match the catalog"}
    drifted = mod.judge_text(CATALOG, "Direct x402 is 0.50 USDC on Base for one public commitment.")
    assert drifted["drift"] is True and drifted["status"] == "verified"
    missing = mod.judge_text(CATALOG, "no prices on this page")
    assert missing["drift"] is False and missing["status"] == "unverified"
    bazaar = mod.judge_bazaar(CATALOG, {"resources": [{"accepts": [
        {"network": "eip155:8453", "amount": "10000"},
        {"network": "xrpl:0", "amount": "0.01", "payTo": "rNotIncluded"},
    ]}]})
    assert bazaar["drift"] is False and "rNotIncluded" not in bazaar["detail"]
    wrong = mod.judge_bazaar(CATALOG, {"resources": [{"accepts": [
        {"network": "eip155:8453", "amount": "500000"}]}]})
    assert wrong["drift"] is True
    assert "0x" not in mod.scrub("paid 0x" + "ab" * 20)
