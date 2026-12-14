"""Protect the notary and photo guides across authored and generated surfaces."""
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import blog

SUMMARIES = {
    "digital-notary-vs-cryptographic-timestamp": "What notaries and cryptographic timestamps establish, and why a pending proof is not Bitcoin confirmation.",
    "prove-photo-existed-before-ai": "How photographers can preserve evidence of exact image bytes, check Bitcoin confirmation, and understand what a timestamp cannot prove.",
}

@pytest.mark.parametrize("slug", SUMMARIES)
def test_articles_and_archived_feed_keep_evidence_boundaries(slug):
    paths = [ROOT / "web/blog" / f"{slug}.html", ROOT / "content/blog" / f"{slug}.md"]
    archive = (ROOT / "web/blog/atom.xml").read_text()
    entry = next(e for e in re.findall(r"<entry>.*?</entry>", archive, re.S)
                 if f"/blog/{slug}.html</id>" in e)
    for body in [p.read_text() for p in paths] + [entry]:
        assert "A pending proof may never upgrade." in body
        assert "independently validated Bitcoin chain data" in body
        assert "from about an hour to several days later" not in body
        assert "can confirm that the hash existed at time T" not in body
    rss = ET.parse(ROOT / "web/blog/rss.xml")
    item = next(i for i in rss.findall(".//item") if i.findtext("link").endswith(f"/{slug}.html"))
    assert item.findtext("description") == SUMMARIES[slug]

@pytest.mark.parametrize("slug", SUMMARIES)
def test_runtime_atom_publishes_the_corrected_description(slug):
    entries = ET.fromstring(blog.atom_feed_xml()).findall("{*}entry")
    entry = next(e for e in entries if e.findtext("{*}id").rstrip("/").endswith(f"/{slug}"))
    assert entry.findtext("{*}summary") == SUMMARIES[slug]
    assert entry.findtext("{*}updated") == "2026-12-14T00:00:00Z"


def test_notary_guide_does_not_promise_admissibility_or_node_only_verification():
    slug = "digital-notary-vs-cryptographic-timestamp"
    article = (ROOT / "web/blog" / f"{slug}.html").read_text()
    markdown = (ROOT / "content/blog" / f"{slug}.md").read_text()
    feed = (ROOT / "web/blog/atom.xml").read_text()
    archived = next(e for e in re.findall(r"<entry>.*?</entry>", feed, re.S)
                    if f"/blog/{slug}.html</id>" in e)
    for text in [article, markdown, archived]:
        plain = " ".join(text.casefold().split())
        assert "treated as a form of self-authenticating" not in plain
        assert "admissible, but the weight" not in plain
        assert "verify against any bitcoin node" not in plain
        assert "a bitcoin timestamp does not by itself establish authenticity or admissibility in court." in plain
        assert "with the original file, an upgraded proof, a compatible verifier, and independently validated bitcoin chain data." in plain
