import json
import re
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "web/lp/manuscript-priority-date.html"

def test_manuscript_no_unqualified_claims():
    html = PAGE.read_text()
    for phrase in ("defeats", "Decades of verifiable priority", "As long as the Bitcoin chain",
                   "Only the 32-byte hash", "three files per 24 hours forever",
                   "cheap priority", "Most courts know", "never expire"):
        assert phrase not in html

def test_manuscript_visible_and_structured_faq_match():
    html = PAGE.read_text()
    schema = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)[1])
    visible = re.findall(r"<h3>([^<]+)</h3>\s*<p>([^<]+)</p>", html.split('<div class="faq">', 1)[1])
    assert len(visible) == 5
    assert visible == [(x["name"], x["acceptedAnswer"]["text"]) for x in schema["mainEntity"]]

def test_manuscript_stages_and_export():
    html = PAGE.read_text()
    for phrase in ("A new receipt may still be pending",
                   "independently verified against Bitcoin", "by the attesting block",
                   "does not identify the author", "does not identify how the file was made",
                   'href="/docs/verify"', 'href="/#drop"'):
        assert phrase in html
