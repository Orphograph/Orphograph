"""Buyer-facing copy must not call a pending receipt confirmed.

A confirmed OpenTimestamps proof shows that matching bytes existed by a
time. It does not show authorship or accuracy. The phrases below are the
ones that collapsed that distinction.
"""
from __future__ import annotations

from pathlib import Path

import app
import chatgpt_remote
import x402

ROOT = Path(__file__).resolve().parents[1]
SKIP = {".git", "__pycache__", "node_modules", ".pytest_cache"}
# Built so this file does not itself contain the banned phrases.
FORBIDDEN = (
    "-".join(("bitcoin", "verified")),
    " ".join(("bitcoin", "verified")),
    " ".join(("verified", "on", "bitcoin")),
)
PAID_SENTENCE = (
    "Submit a SHA-256 hash for an OpenTimestamps Bitcoin timestamp (starts pending)."
)
EXISTED = "existed on or before the recorded Bitcoin block"


def test_forbidden_confirmation_phrases_are_absent_from_the_tree():
    hits = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or SKIP.intersection(path.parts):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        low = text.lower()
        for phrase in FORBIDDEN:
            if phrase in low:
                hits.append(f"{path.relative_to(ROOT)}: {phrase}")
    assert hits == []


def test_paid_and_default_resource_descriptions_say_the_timestamp_starts_pending():
    paid = x402._anchor_resource_info("https://orphograph.com/api/anchor/paid", paid_only=True)
    plain = x402._anchor_resource_info("https://orphograph.com/api/anchor", paid_only=False)
    assert paid["description"] == plain["description"] == PAID_SENTENCE


def test_nft_existence_sentence_is_only_for_a_recorded_attestation():
    pending = app.nft_description({"status": "pending"})
    partial = app.nft_description({"status": "partial"})
    assert "is pending" in pending and EXISTED not in pending
    assert "is pending" in partial and EXISTED not in partial
    confirmed = app.nft_description({
        "status": "partial",
        "bitcoin_attested": True,
        "btc_pinned_at": "2026-05-14T18:00:00+00:00",
    })
    pinned = app.nft_description({"status": "pinned"})
    named = app.nft_description({"status": "confirmed"})
    for text in (confirmed, pinned, named):
        assert EXISTED in text
        assert "is pending" not in text


def test_unfurl_does_not_call_a_pending_receipt_verified():
    pending = app.receipt_unfurl_text({
        "found": True, "private": False, "status": "pending",
        "created_at": "2026-05-14T12:00:00+00:00",
    })
    assert pending == "Sealed 2026-05-14. Its Bitcoin timestamp is pending."
    confirmed = app.receipt_unfurl_text({
        "found": True, "private": False, "status": "partial",
        "bitcoin_attested": True, "btc_pinned_at": "2026-05-14T18:00:00+00:00",
        "created_at": "2026-05-14T12:00:00+00:00",
    })
    assert "existed by the recorded Bitcoin time" in confirmed
    assert "pending" not in confirmed
    assert app.receipt_unfurl_text({"found": False}) == "No record with this id."
    assert app.receipt_unfurl_text({"found": True, "private": True}) == "No record with this id."


def test_hosted_chatgpt_tools_use_the_required_titles_and_descriptions():
    by_name = {tool["name"]: tool for tool in chatgpt_remote.TOOLS}
    receipt = by_name["orphograph_verify_receipt"]
    output = by_name["orphograph_verify_output"]
    assert receipt["title"] == "Look up a public Orphograph receipt"
    assert receipt["description"] == (
        "Look up what Orphograph recorded for one public receipt ID, including whether "
        "its Bitcoin timestamp is still pending or an attestation has been recorded. "
        "Use when someone gives you an Orphograph receipt ID or link and asks whether "
        "it is real or finished. This reads Orphograph's own record. It does not check "
        "the Bitcoin chain or say who made the file. For an independent check, run an "
        "OpenTimestamps client on the receipt's .ots file."
    )
    assert output["title"] == "Check content against a public receipt"
    assert output["description"] == (
        "Check whether a file or output you received matches a public single-file "
        "Orphograph receipt. Compute the SHA-256 of the exact bytes yourself and pass "
        "the hex digest with the receipt ID; the content itself is never sent. Returns "
        "whether the digest matches what Orphograph recorded. It does not check the "
        "Bitcoin chain, folder or salted receipts, or who made the content."
    )


def test_anchor_tool_descriptions_start_with_when_to_use_them_and_start_pending():
    import importlib.util
    import json
    source = ROOT / "mcp" / "orphograph_mcp.py"
    spec = importlib.util.spec_from_file_location("orphograph_mcp_claims", source)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    names = (
        "orphograph_anchor_file", "orphograph_anchor_folder",
        "orphograph_anchor_output", "orphograph_anchor_run",
    )
    by_name = {tool["name"]: tool["description"] for tool in mod.TOOL_DEFINITIONS}
    card = json.loads((ROOT / "web" / ".well-known" / "mcp" / "server-card.json").read_text())
    card_by_name = {tool["name"]: tool["description"] for tool in card["tools"]}
    for name in names:
        for text in (by_name[name], card_by_name[name]):
            assert text.startswith("Use when"), name
            assert "starts pending" in text, name
    for rel in ("README.md", "mcp/README.md"):
        text = (ROOT / rel).read_text()
        assert "Use when you have a local file" in text
        assert "The Bitcoin timestamp starts pending" in text
        for name in names:
            assert name in text


def test_registry_description_is_within_one_hundred_characters():
    import json
    description = json.loads((ROOT / "mcp" / "server.json").read_text())["description"]
    assert description == (
        "Timestamps file and output hashes via OpenTimestamps (pending until Bitcoin). "
        "Free read-only verify."
    )
    assert len(description) <= 100
