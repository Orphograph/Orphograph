import html
import json
import re
from pathlib import Path

import pytest

PAGE = (Path(__file__).resolve().parents[1] / "web" / "faq.html").read_text()
EXPECTED = (
    ("What does the receipt prove?", "independently verified against Bitcoin"),
    ("What if the file is renamed or modified later?", "Folder proofs also commit to relative paths"),
    ("Why Bitcoin?", "not a guarantee of absolute finality"),
    ("How long does it take?", "Calendar acceptance is not Bitcoin confirmation"),
    ("How is the receipt verified later?", "not the full proof or Bitcoin"),
    ("Does Orphograph attest that a file is human-made or not AI-generated?", "identifies who or what made the file"),
    ("Can the receipt be used in court?", "no opinion on admissibility"),
    ("What happens to the receipt if Orphograph closes?", "A receipt link or pending proof alone"),
    ("Is there an account requirement?", "One-time packs buy a fixed number of credits"),
)


def representations(page):
    json_ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)[1])
    structured = {x["name"]: x["acceptedAnswer"]["text"] for x in json_ld["mainEntity"]}
    visible = {
        q: html.unescape(re.sub(r"<[^>]*>", "", a))
        for q, a in re.findall(r'<p class="faq-q">(.*?)</p>\s*<p class="faq-a">(.*?)</p>', page, re.S)
    }
    assert len(structured) == len(visible) == 13
    assert set(structured) == set(visible)
    return visible, structured


@pytest.mark.parametrize("question,phrase", EXPECTED)
def test_visible_and_machine_answers_agree_on_scope(question, phrase):
    visible, structured = representations(PAGE)
    assert phrase in visible[question]
    assert visible[question] == structured[question]


def test_guide_link_and_footer_do_not_imply_pending_confirmation():
    assert 'href="/docs/verify">independent verification guide</a>' in PAGE
    assert "A matching proof independently verified against Bitcoin supports" in PAGE
    assert "A receipt is cryptographic proof" not in PAGE
