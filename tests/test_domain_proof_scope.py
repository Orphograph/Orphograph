import html
import xml.etree.ElementTree as ET
from pathlib import Path

WEB=Path(__file__).resolve().parents[1]/"web"/"blog"
SLUG="why-domain-dying-doesnt-kill-your-timestamp"
SUMMARY="What to save for independent timestamp verification, and why a pending proof can still fail to upgrade."


def test_article_does_not_promise_permanence_or_pending_success():
    page=(WEB/(SLUG+".html")).read_text()
    assert "A pending proof may never upgrade." in page
    assert "independently validated Bitcoin chain data" in page
    assert 'href="/docs/verify"' in page
    assert "user error is the limit" not in page
    assert "no future events can affect it" not in page
    assert "orpho.tar/*.ots" not in page
    assert page.count(SUMMARY)==4


def test_external_previews_match_bounded_claim():
    index=(WEB/"index.html").read_text()
    assert f"<p>{SUMMARY}</p>" in index
    rss=ET.parse(WEB/"rss.xml").getroot()
    item=next(x for x in rss.findall("./channel/item") if SLUG in (x.findtext("link") or ""))
    assert item.findtext("description")==SUMMARY
    ns={"a":"http://www.w3.org/2005/Atom"}
    atom=ET.parse(WEB/"atom.xml").getroot()
    entry=next(x for x in atom.findall("./a:entry",ns) if SLUG in (x.findtext("a:id",namespaces=ns) or ""))
    assert "A pending proof may never upgrade." in html.unescape(entry.findtext("a:content",namespaces=ns) or "")
    assert "user error is the limit" not in html.unescape(entry.findtext("a:content",namespaces=ns) or "")


def test_runtime_atom_summary_matches_the_guide(monkeypatch):
    import sys
    monkeypatch.syspath_prepend(str(WEB.parents[1]/"server"))
    import blog
    ns={"a":"http://www.w3.org/2005/Atom"}
    feed=ET.fromstring(blog.atom_feed_xml())
    entry=next(x for x in feed.findall("./a:entry",ns) if SLUG in (x.findtext("a:id",namespaces=ns) or ""))
    assert entry.findtext("a:summary",namespaces=ns)==SUMMARY
    assert entry.findtext("a:updated",namespaces=ns)=="2026-12-14T00:00:00Z"
    post=next(p for p in blog.list_posts() if p["slug"]==SLUG)
    assert post["date"]=="2026-05-14"
