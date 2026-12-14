"""The public article and syndication must not claim proof of authorship or priority."""
from pathlib import Path
from xml.etree import ElementTree as XML

WEB = Path(__file__).resolve().parents[1] / "web"
SLUG = "prove-i-created-something-before-someone-else"
TITLE = "How to document when a draft already existed"
BLOG = WEB / "blog"


def test_article_states_exact_scope_including_pending_and_portability():
    html = (BLOG / (SLUG + ".html")).read_text()
    for text in (TITLE, "A pending receipt is not a Bitcoin time bound.",
                 "matching bytes existed by the attesting Bitcoin block",
                 "does not show who created them, when they were created, or who owns them",
                 "upgraded OpenTimestamps proof", "Folder anchoring also sends manifest metadata"):
        assert text in html
    for unsupported in ("public and permanent", "The chain decides.",
                        "The verdict is binary.", "in your possession existed"):
        assert unsupported not in html


def test_feed_and_index_retain_url_but_do_not_offer_proof_of_founder_or_priority():
    files = ("blog/index.html", "blog/date-stamp-a-document-permanently.html",
             "blog/atom.xml", "blog/rss.xml", "sitemap-news.xml")
    for path in files:
        full = WEB / path
        text = full.read_text()
        assert TITLE in text and SLUG in text
        assert "How to prove you created something before someone else" not in text, path
        if full.suffix == ".xml":
            XML.parse(full)
    atom = XML.parse(WEB / "blog/atom.xml")
    entries = [e for e in atom.getroot()
               if e.tag.endswith("entry") and any(SLUG in (k.text or "") for k in e if k.tag.endswith("id"))]
    assert len(entries) == 1
    assert any("A pending receipt is not a Bitcoin time bound." in (x.text or "") for x in entries[0])
