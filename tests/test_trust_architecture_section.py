#!/usr/bin/env python3
"""test_trust_architecture_section.py — the trust-architecture section holds.

Audit item 10 (2026-08-12) pins the three distinct parties and the
continuity message. The homepage must explain how to preserve enough
material for independent verification without promising availability.
"""
import unittest
from pathlib import Path

INDEX = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text()


class TestTrustArchitecture(unittest.TestCase):
    def test_three_layers_present_in_order(self):
        i = INDEX.find('class="orpho-card orpho-arch"')
        self.assertGreater(i, -1, "architecture section missing")
        section = INDEX[i:INDEX.find("</section>", i)]
        positions = [section.find(a) for a in
                     ("Orphograph", "OpenTimestamps", "Bitcoin")]
        self.assertTrue(all(p > -1 for p in positions), positions)
        self.assertEqual(positions, sorted(positions),
                         "layers out of order — the chain reads top-down")

    def test_continuity_requires_retained_proof(self):
        start = INDEX.index('class="orpho-card orpho-arch"')
        section = INDEX[start:INDEX.index("</section>", start)]
        self.assertIn("The office may disappear.", section)
        self.assertIn("Keep your original file and completed proof.", section)
        self.assertIn(
            "verify a completed proof against Bitcoin data without relying on Orphograph",
            section,
        )
        self.assertNotIn("The evidence does not.", section)


if __name__ == "__main__":
    unittest.main()
