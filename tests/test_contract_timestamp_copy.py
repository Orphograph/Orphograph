"""Proof scope stays aligned in the two static guides and feed entries."""
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from server import blog

WEB = Path(__file__).resolve().parents[1] / "web/blog"
NS = {"a": "http://www.w3.org/2005/Atom"}


@pytest.mark.parametrize(("slug", "title"), [
    ("prove-a-contract-existed-before-a-date", "How a Bitcoin timestamp can document a contract version"),
    ("what-makes-a-digital-timestamp-legally-defensible", "What to check before relying on a digital timestamp"),
])
def test_contract_guides_require_verified_proof(slug, title):
    page = (WEB / f"{slug}.html").read_text()
    atom, = [e for e in ET.parse(WEB / "atom.xml").findall("a:entry", NS)
             if slug in e.findtext("a:id", namespaces=NS)]
    for surface in (page, atom.findtext("a:content", namespaces=NS)):
        assert title in surface
        assert "independently validated Bitcoin chain data" in surface
        assert "Block height is a lookup reference, not proof on its own." in surface or (
            "A block height is a lookup reference, not proof on its own." in surface
        )
        assert "pending" in surface
        for forbidden in ("sixteen-year track record", "the date of record is now fixed",
                          "every receipt issued today still verifies"):
            assert forbidden not in surface.lower()
    assert f'<meta property="og:title" content="{title}">' in page
    index = (WEB / "index.html").read_text()
    assert f'href="/blog/{slug}">{title}</a>' in index
    item, = [e for e in ET.parse(WEB / "rss.xml").findall("./channel/item") if slug in e.findtext("link")]
    assert item.findtext("title") == title
    assert atom.findtext("a:title", namespaces=NS) == title
    # The running Atom generator reads Markdown; these articles are static.
    dynamic = ET.fromstring(blog.atom_feed_xml())
    assert not any(slug in e.findtext("a:id", namespaces=NS) for e in dynamic.findall("a:entry", NS))
