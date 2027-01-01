from pathlib import Path
import json
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ("ai-image-detector-vs-provenance", "bitcoin-timestamp-file", "index",
          "manuscript-priority-date", "prove-photo-pre-ai", "wedding-photographer-proof")
CURRENT = "The default free allowance holds three slots per IP prefix and refills one slot about every eight hours."
STALE = re.compile(r"\bthree anchors?\s*(?:every|per)\s*24 hours", re.I)

class GuideAllowanceCopy(unittest.TestCase):
    def test_active_guides_describe_replenishing_default(self):
        for guide in GUIDES:
            with self.subTest(guide=guide):
                page = (ROOT / "web/lp" / (guide + ".html")).read_text()
                self.assertIn(CURRENT, page)
                self.assertIsNone(STALE.search(page))

    def test_structured_price_faq_matches_visible_copy(self):
        for guide in ("ai-image-detector-vs-provenance", "wedding-photographer-proof"):
            with self.subTest(guide=guide):
                page = (ROOT / "web/lp" / (guide + ".html")).read_text()
                doc = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>',page,re.S)[1])
                answers = [q["acceptedAnswer"]["text"] for q in doc["mainEntity"]]
                matches = [a for a in answers if CURRENT in a]
                self.assertEqual(len(matches), 1)
                self.assertIn(matches[0],page.split("</head>",1)[1])
                self.assertIsNone(STALE.search(matches[0]))

    def test_guides_do_not_promise_usable_proof_or_confirmation(self):
        for guide in ("bitcoin-timestamp-file", "index", "prove-photo-pre-ai"):
            with self.subTest(guide=guide):
                page=(ROOT/"web/lp"/(guide+".html")).read_text()
                self.assertIn("If a receipt is issued",page)
                self.assertIn("If a proof completes",page)
                self.assertNotIn("watch the five calendars confirm",page)
                self.assertNotIn("first returns a pending receipt",page)

    def test_guide_proof_and_private_receipt_are_conditional(self):
        bitcoin=(ROOT/"web/lp/bitcoin-timestamp-file.html").read_text()
        self.assertNotIn("any public block explorer",bitcoin)
        self.assertNotIn("via any public explorer",bitcoin)
        self.assertNotIn("JSON receipt plus five",bitcoin)
        self.assertNotIn("one</em> surviving calendar",bitcoin)
        self.assertNotIn("immediately useful as a calendar-attested proof",bitcoin)
        self.assertNotIn("Step four: you receive a small proof file",bitcoin)
        self.assertNotIn("a receipt is cryptographic proof",bitcoin)
        self.assertEqual(bitcoin.count("an upgrade is not guaranteed."),2)
        self.assertIn("independently validated Bitcoin chain data",bitcoin)
        wedding=(ROOT/"web/lp/wedding-photographer-proof.html").read_text()
        self.assertEqual(wedding.count("Standing Order supports private receipts when requested."),2)
        self.assertNotIn("Standing Order receipts are private;",wedding)
        ai=(ROOT/"web/lp/ai-image-detector-vs-provenance.html").read_text()
        self.assertNotIn("starts with a pending receipt",ai)
        self.assertNotIn("successful submission returns a pending receipt",ai)
        self.assertIn("pending proof or no usable proof",ai)

if __name__ == "__main__":
    unittest.main()
