import xml.etree.ElementTree as ET
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
SLUG="opentimestamps-for-non-developers"
SUMMARY="How OpenTimestamps batches file digests, what pending means, and what you need to verify a Bitcoin timestamp."


def test_proof_and_timing_limits_in_both_guide_sources():
    paths=[ROOT/"web/blog"/(SLUG+".html"),ROOT/"content/blog"/(SLUG+".md")]
    for path in paths:
        article=path.read_text()
        assert "A pending proof may never upgrade." in article
        assert "compatible software and independently validated Bitcoin chain data" in article
        assert "Hashing a larger file generally takes longer." in article
        assert "any Bitcoin node" not in article
        assert "same fixed time" not in article
        assert "verifies forever" not in article


def test_public_summaries_agree(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT/"server"))
    import blog
    n="{http://www.w3.org/2005/Atom}"
    runtime=ET.fromstring(blog.atom_feed_xml())
    entry=next(x for x in runtime.findall(n+"entry") if SLUG in (x.findtext(n+"id") or ""))
    assert entry.findtext(n+"summary")==SUMMARY
    assert entry.findtext(n+"updated")=="2026-12-14T00:00:00Z"
    rss=ET.parse(ROOT/"web/blog/rss.xml")
    item=next(x for x in rss.findall("./channel/item") if SLUG in (x.findtext("link") or ""))
    assert item.findtext("description")==SUMMARY
