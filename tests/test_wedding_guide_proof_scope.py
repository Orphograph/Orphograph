"""Keep wedding-guide claims bounded in page, previews, and FAQ data."""
import json
from pathlib import Path
import re

BASE = Path(__file__).resolve().parents[1] / "web/lp"
URL = "/lp/wedding-photographer-proof"
TITLE = "Record the exact files in your wedding gallery"
PAGE = (BASE / "wedding-photographer-proof.html").read_text()
INDEX = (BASE / "index.html").read_text()


def test_overclaim_absent_from_page_and_guide_card():
    joined = (PAGE + INDEX).lower()
    for claim in ("prove the exact wedding photos you delivered", "defeats most of these",
                  "that defense is permanent", "couldn't have produced",
                  "within minutes you have a bitcoin-anchored receipt",
                  "receipts last decades"):
        assert claim not in joined, claim
    assert PAGE.count(TITLE) == 3 and TITLE in INDEX


def test_scope_and_workflow():
    assert 'href="https://orphograph.com' + URL + '"' in PAGE
    assert 'href="/#drop"' in PAGE and 'href="/docs/verify"' in PAGE
    assert 'href="/pricing"' in PAGE
    assert "pending receipt" in PAGE.lower()
    assert "An independently verified Bitcoin proof can show that matching bytes existed by the attested time." in PAGE
    assert "does not show when the photos were taken, who made them, how they were made, or whether a client received them." in PAGE


def test_faq_visible_and_structured_agree():
    entries = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', PAGE, re.S)[1])["mainEntity"]
    visible = re.findall(r"<h3>(.*?)</h3>\s*<p>(.*?)</p>", PAGE, re.S)
    assert len(visible) == 5
    assert visible == [(item["name"], item["acceptedAnswer"]["text"]) for item in entries]
    for offer in ("$5 for 25", "$20 for 200", "$9/month"):
        assert offer in visible[-1][1]
