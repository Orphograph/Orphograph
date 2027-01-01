#!/usr/bin/env python3
"""test_privacy_matches_wire.py — the privacy page must describe exactly what
crosses the network, derived from the code that sends it.

Found 2026-08-08 (external audit, then verified against v2.js): privacy.html
said "Only the 32-byte SHA-256 digest is sent to us" while the anchoring page
computed BOTH digests and submitted `sha512_hex` alongside `hash_hex`. On a
trust product a privacy statement that understates the wire is a false claim,
not a nuance.

These pins are CONDITIONAL on the sending code, so they cannot rot in either
direction: if v2.js stops sending sha512_hex, the privacy mention becomes the
stale side and the test flips to demand its removal.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRIVACY = (ROOT / "web" / "privacy.html").read_text(encoding="utf-8")
V2JS = (ROOT / "web" / "v2.js").read_text(encoding="utf-8")
API_DOC = (ROOT / "web" / "docs" / "api.html").read_text(encoding="utf-8")


class TestPrivacyMatchesWire(unittest.TestCase):
    def test_sha512_disclosure_tracks_the_sender(self):
        sends_512 = "sha512_hex" in V2JS
        mentions_512 = "SHA-512" in PRIVACY
        if sends_512:
            self.assertTrue(
                mentions_512,
                "v2.js submits sha512_hex but privacy.html never mentions "
                "SHA-512 — the privacy page understates what crosses the wire.")
        else:
            self.assertFalse(
                mentions_512,
                "privacy.html discusses SHA-512 but nothing sends it — the "
                "privacy page overstates the wire; remove the stale mention.")

    def test_no_sha256_only_absolute(self):
        self.assertNotRegex(
            PRIVACY, r"[Oo]nly the 32-byte SHA-256 digest is\s+sent",
            "The 'only SHA-256 is sent' absolute is false while sha512_hex "
            "is on the wire.")

    def test_private_receipts_are_described(self):
        """The product ships owner-only private receipts (fail-closed).
        A privacy page describing receipts as public-by-design without the
        private posture misdescribes the product."""
        self.assertIn("Private receipt", PRIVACY)
        self.assertIn("fails\n      closed", PRIVACY.replace("fails closed", "fails\n      closed"),)

    def test_api_docs_free_allowance_is_a_replenishing_bucket(self):
        """The default capacity is three, not a fixed 24-hour cutoff."""
        self.assertNotRegex(API_DOC, r"\d+\s+anchors/hour")
        self.assertNotRegex(API_DOC, r"3 anchors per 24 hours|3 / 24h / truncated IP")
        self.assertIn("3 slots per IP prefix", API_DOC)
        self.assertIn("every 8 hours by default", API_DOC)
        self.assertIn("An anonymous batch returns <code>429</code>", API_DOC)
        self.assertIn("<code>402</code> x402 payment challenge", API_DOC)
        self.assertIn("while Pack credits remain", API_DOC)
        self.assertIn("not free anchors", API_DOC)
        self.assertIn("does not carry an x402 challenge", API_DOC)

    def test_machine_and_mcp_guides_describe_the_same_default(self):
        import json
        contract = json.loads((ROOT / "web/openapi.json").read_text())
        for route in ("/api/anchor", "/api/anchor/batch"):
            with self.subTest(route=route):
                desc = contract["paths"][route]["post"]["description"]
                self.assertIn("three slots per IP prefix", desc)
                self.assertIn("every eight hours", desc)
                self.assertNotIn("three anchors per 24 hours", desc)
        guide = (ROOT / "web/llms.txt").read_text()
        mcp = (ROOT / "web/mcp.html").read_text()
        self.assertIn("3 slots per IP prefix", guide)
        self.assertIn("every 8 hours", guide)
        self.assertIn("three slots per IP prefix", mcp)
        self.assertIn("every eight hours", mcp)
        self.assertNotIn("three anchors per twenty-four hours", guide + mcp)

    def test_pricing_and_writer_pages_do_not_promise_daily_reset(self):
        for name in ("pricing", "writers"):
            with self.subTest(page=name):
                page = (ROOT / f"web/{name}.html").read_text()
                self.assertNotIn("Free tier resets every twenty-four hours", page)
                self.assertIn("3 slots per IP prefix", page)
                self.assertIn("every 8 hours, not at a daily reset", page)

    def test_free_badges_show_capacity_not_daily_reset_or_remaining_balance(self):
        for name in ("index.html", "writers.html", "v2.js", "app.js"):
            with self.subTest(path=name):
                source = (ROOT / "web" / name).read_text()
                self.assertIn("Default: 3 slots", source)
                self.assertIn("refills over time", source)
                self.assertNotIn("3 anchors per 24 hours", source)
        for name in ("pricing.html", "writers.html", "index.html"):
            page = (ROOT / "web" / name).read_text()
            self.assertNotRegex(page, r"3 (?:anchors|anchored sessions) (?:every 24 hours|per day)")
        alternate = (ROOT / "web/v2/index.html").read_text()
        self.assertIn("three slots per IP prefix", alternate)
        self.assertIn("every eight hours", alternate)
        self.assertNotIn("Three anchors are free every 24 hours", alternate)
        self.assertNotIn("free tier covers three anchors a day", alternate)
        readme = (ROOT / "README.md").read_text()
        self.assertIn("3 slots per IP prefix by default", readme)
        self.assertNotIn("3 anchors every 24 hours", readme)

    def test_agent_guide_preserves_batch_scope(self):
        guide = (ROOT / "web/llms.txt").read_text()
        section = guide.split("- POST https://orphograph.com/api/anchor/batch", 1)[1].split("\n- ", 1)[0]
        for phrase in ("1 to 50", "one shared free slot", "all-invalid batch uses none",
                       "separate receipts", "does not offer x402", "reconcile before retrying",
                       "may create new receipts"):
            self.assertIn(phrase, section)


if __name__ == "__main__":
    unittest.main()
