"""The timestamp guide and its mirrors must not conflate receipt and proof."""
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1] / "web"
SLUG = "date-stamp-a-document-permanently"
TITLE = "How to verify a document’s timestamp"
SUMMARY = ("A matching file and an independently verified Bitcoin proof show "
           "the bytes existed by the referenced block.")


@pytest.mark.parametrize("surface", [
    f"blog/{SLUG}.html", "blog/index.html", "blog/rss.xml", "blog/atom.xml",
    "sitemap-news.xml", "blog/prove-i-created-something-before-someone-else.html",
    "blog/prove-a-photo-was-not-edited.html",
])
def test_consistent_guide_title_and_stable_link(surface):
    text = (ROOT / surface).read_text()
    assert f"/blog/{SLUG}" in text
    assert TITLE in text
    assert "How to date-stamp a document permanently" not in text


def test_article_explains_pending_and_retention():
    text = (ROOT / f"blog/{SLUG}.html").read_text()
    assert SUMMARY in text
    assert "A pending receipt is not Bitcoin confirmation." in text
    assert "Keep the original file and a completed OpenTimestamps proof." in text
    assert "not the exact creation time" in text
    assert "with no expiry" not in text
    assert "on the public chain, forever" not in text


def test_feed_copy_does_not_guarantee_permanence():
    rss = ET.parse(ROOT / "blog/rss.xml").find(f".//item[title='{TITLE}']")
    assert rss is not None and rss.findtext("description") == SUMMARY
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for entry in ET.parse(ROOT / "blog/atom.xml").findall("a:entry", ns):
        if entry.findtext("a:title", namespaces=ns) == TITLE:
            assert entry.findtext("a:summary", namespaces=ns) == SUMMARY
            assert "A pending receipt is not Bitcoin confirmation." in entry.findtext("a:content", namespaces=ns)
            break
    else:
        pytest.fail("timestamp guide missing from static Atom mirror")
