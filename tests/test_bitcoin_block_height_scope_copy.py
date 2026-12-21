"""Keep the served guide and search/feed variants aligned on proof scope."""
import re
from pathlib import Path
from xml.etree import ElementTree as ET

from server import blog

ROOT = Path(__file__).resolve().parents[1]
SLUG = "bitcoin-block-height-as-source-of-truth"
TITLE = "What a Bitcoin block height tells you about a timestamp"
WEB = ROOT / "web/blog"
NS = {"a": "http://www.w3.org/2005/Atom"}


def test_public_and_fallback_post_require_the_complete_proof():
    for post in ((WEB / f"{SLUG}.html").read_text(), blog.render_post_html(SLUG)):
        assert post is not None and f"<h1>{TITLE}</h1>" in post
        for marker in ("does not prove anything about your file on its own",
                       "an upgraded OpenTimestamps proof",
                       "independently validated Bitcoin chain data",
                       "no fixed number makes a block immutable",
                       "cannot establish a Bitcoin timestamp",
                       "It does not establish who created the file"):
            assert marker in post
        assert "strongest proof" not in post and "sixteen-year track record" not in post


def test_index_feeds_and_previews_use_corrected_scope():
    rt = ET.fromstring(blog.atom_feed_xml())
    archived = ET.parse(WEB / "atom.xml").getroot()
    for feed in (rt, archived):
        entry, = [e for e in feed.findall("a:entry", NS)
                  if SLUG in e.findtext("a:id", namespaces=NS)]
        assert entry.findtext("a:title", namespaces=NS) == TITLE
        assert "strongest" not in entry.findtext("a:summary", namespaces=NS).lower()
    rt = ET.parse(WEB / "rss.xml").getroot()
    item, = [e for e in rt.findall("./channel/item") if SLUG in e.findtext("link")]
    assert item.findtext("title") == TITLE
    assert "pending receipt" in item.findtext("description")
    index = (WEB / "index.html").read_text()
    card, = re.findall(rf'<a [^>]*href="/blog/{SLUG}"[^>]*>(.*?)</a>', index)
    assert card == TITLE
    page = (WEB / f"{SLUG}.html").read_text()
    assert f'<meta property="og:title" content="{TITLE}">' in page
    assert f'<meta name="twitter:title" content="{TITLE}">' in page
