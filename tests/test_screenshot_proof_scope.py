from __future__ import annotations
import json
from html.parser import HTMLParser
from pathlib import Path
import unittest

PAGE = Path(__file__).resolve().parents[1] / "web/lp/screenshot-evidence-timestamp.html"

class Extract(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.meta = {}
        self.faq = ""
        self.in_json = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and a.get("name", a.get("property")) in ("description", "og:description"):
            self.meta[a.get("name", a.get("property"))] = a.get("content")
        if tag == "script" and a.get("type") == "application/ld+json":
            self.in_json = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_json = False

    def handle_data(self, data):
        if self.in_json:
            self.faq += data

class ScreenshotProofScope(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text()
        self.page = Extract(self.html)
        self.answers = [q["acceptedAnswer"]["text"] for q in json.loads(self.page.faq)["mainEntity"]]

    def test_search_metadata_and_cta_distinguish_pending(self):
        for description in self.page.meta.values():
            self.assertIn("pending or have no usable proof", description)
            self.assertTrue("completed proof" in description or "independently verified proof" in description)
        self.assertIn("request a receipt", self.html)
        self.assertIn("If a receipt is issued", self.html)
        self.assertNotIn("get a pending receipt", self.html)
        self.assertNotIn("Bitcoin-anchored receipt within seconds", self.html)

    def test_faq_and_body_do_not_assert_source_authenticity(self):
        self.assertIn("does not authenticate the original page", self.answers[0])
        self.assertIn("An independently verified proof can support a time bound", self.answers[4])
        self.assertIn("does not establish the capture time", self.answers[2])
        self.assertIn("does not establish the inbox message", self.html)
        self.assertIn("does not prove the page", self.html)
        self.assertIn("does not establish when the screenshot was captured", self.html)
        self.assertIn("independently verify against validated Bitcoin chain data", self.html)
        for unsupported in ("closes off that defense", "closes off the", "cuts off most", "Most users anchor", "claim becomes", "establishes the message existed"):
            self.assertNotIn(unsupported, self.html)

    def test_digest_and_archive_scope(self):
        self.assertIn("SHA-256 and SHA-512", self.answers[1])
        self.assertIn("optional metadata", self.answers[1])
        self.assertIn("Only SHA-256 is submitted", self.answers[1])
        self.assertIn("exact ZIP bytes", self.answers[3])
        self.assertIn("does not independently timestamp each member", self.answers[3])
        self.assertIn("exact ZIP bytes", self.html)

if __name__ == "__main__":
    unittest.main()
