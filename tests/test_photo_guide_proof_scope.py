"""Public photo guides must not equate anchor submission with verification."""
import json
from pathlib import Path
import re

import pytest

PAGES = Path(__file__).resolve().parents[1] / "web/lp"
GUIDES = ("prove-photo-pre-ai", "ai-image-detector-vs-provenance")


def page(slug):
    return (PAGES / f"{slug}.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("slug", ("index", *GUIDES))
def test_no_unsupported_free_tier_or_timing_claim(slug):
    raw = page(slug).lower()
    assert "free forever" not in raw and "free, forever" not in raw
    assert "receipts verify forever" not in raw and "to bitcoin in under a minute" not in raw
    assert "pending receipt" in raw


@pytest.mark.parametrize("slug", GUIDES)
def test_proof_scope_visible_and_machine_readable(slug):
    raw = page(slug)
    match = re.search(r'<script type="application/ld\+json">(.*?)</script>', raw, re.S)
    entries = json.loads(match[1])["mainEntity"]
    body = raw.split("<body", 1)[1]
    scope = "An independently verified Bitcoin proof can show that matching bytes existed by the attested time. It does not establish creation time, authorship or whether AI generated the image."
    assert scope in body
    assert any(e["acceptedAnswer"]["text"] == scope for e in entries)
    assert '<link rel="canonical" href="https://orphograph.com/lp/' + slug + '">' in raw
    assert 'href="/#drop"' in body


def test_old_photo_cannot_be_backdated_and_price_links_to_current_terms():
    raw = page("ai-image-detector-vs-provenance")
    assert raw.count("A new submission cannot backdate a photo.") == 2
    assert "$9/month unlimited" not in raw and "covers unlimited anchors" not in raw
    assert "See current plans on the pricing page" in raw and 'href="/pricing"' in raw


def test_index_describes_log_bytes_not_verified_actions():
    raw = page("index")
    assert "can verify what happened" not in raw
    assert "not that the logged action happened" in raw
