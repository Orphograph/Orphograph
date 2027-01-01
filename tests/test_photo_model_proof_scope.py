"""A file commitment is not a historical backdate or model-training audit."""
import re
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import blog

SLUG="how-to-prove-photo-existed-before-ai-model-released"
SUMMARY="Compare a verified photo timestamp with a documented model release date. It cannot backdate a file or tell you whether it was used in training."

def test_article_and_static_atom_keep_timeline_separate():
    root=ROOT/"web/blog"
    page=(root/(SLUG+".html")).read_text()
    md=(ROOT/"content/blog"/(SLUG+".md")).read_text()
    archived=next(e for e in re.findall(r"<entry>.*?</entry>",(root/"atom.xml").read_text(),re.S)
                  if f"/blog/{SLUG}.html</id>" in e)
    for body in (page,md,archived):
        assert "A new timestamp cannot backdate a photo." in body
        assert "A model's public release date is not its training cutoff." in body
        assert "A pending proof may never upgrade." in body
        assert "independently validated Bitcoin chain data" in body
        assert "any Bitcoin node" not in body
        assert "the model could not have produced the original" not in body
        assert "the working life of Bitcoin" not in body
    item=next(i for i in ET.parse(root/"rss.xml").findall(".//item")
              if i.findtext("link").endswith(f"/{SLUG}.html"))
    assert item.findtext("description")==SUMMARY

def test_generated_atom_and_index_match_scope():
    entries=ET.fromstring(blog.atom_feed_xml()).findall("{*}entry")
    entry=next(e for e in entries if e.findtext("{*}id").rstrip("/").endswith(f"/{SLUG}"))
    assert entry.findtext("{*}summary")==SUMMARY
    assert entry.findtext("{*}updated")=="2026-12-14T00:00:00Z"
    assert SUMMARY in (ROOT/"web/blog/index.html").read_text()
