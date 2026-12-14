"""Nested lists in blog markdown stay inside the item that introduces them.

A results list that continues after a nested bullet used to be split, and
the later items started again at 1. Nesting is taken only when the parent
list has another item after the run, so a wrapped line in an older post is
still rendered the way it was.
"""
from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))

import blog  # noqa: E402
import _srv  # noqa: E402


SLUG = "composite-indicator-negative-result"
TITLE = (
    "A composite indicator did not beat simple baselines: "
    "a pre-registered negative result"
)


def test_flat_lists_render_as_before():
    assert blog._render_markdown("1. alpha\n2. beta\n3. gamma\n") == (
        "<ol>\n  <li>alpha</li>\n  <li>beta</li>\n  <li>gamma</li>\n</ol>"
    )
    assert blog._render_markdown("- a\n- b\n") == (
        "<ul>\n  <li>a</li>\n  <li>b</li>\n</ul>"
    )


def test_nested_bullets_do_not_restart_a_continued_numbered_list():
    html = blog._render_markdown(
        "1. one\n2. two\n3. three:\n   - nested\n4. four\n5. five\n"
    )
    assert html.count("<ol>") == 1
    ol = html.split("<ol>", 1)[1].split("</ol>", 1)[0]
    assert "<li>three:<ul><li>nested</li></ul></li>" in ol
    assert "<li>four</li>" in ol and "<li>five</li>" in ol


def test_nested_numbers_stay_inside_a_continued_bullet():
    html = blog._render_markdown("- outer\n  1. inner\n  2. inner-two\n- next\n")
    assert html == (
        "<ul>\n"
        "  <li>outer<ol><li>inner</li><li>inner-two</li></ol></li>\n"
        "  <li>next</li>\n"
        "</ul>"
    )


def test_a_wrapped_line_is_not_treated_as_a_nested_list():
    html = blog._render_markdown(
        "- parent:\n  1. child line\n     wrapped remainder\n"
    )
    assert "<li>parent:</li>" in html
    assert "<li>parent:<ol>" not in html
    assert "<li>child line</li>" in html
    assert "<p>wrapped remainder</p>" in html


def test_indented_prose_does_not_open_a_nested_list():
    html = blog._render_markdown("1. parent:\n   not a list\n2. next\n")
    assert "<li>parent:</li>" in html
    assert "<li>parent:<ul>" not in html
    assert "<li>parent:<ol>" not in html
    assert "<p>not a list</p>" in html
    assert html.count("<ol>") == 2


def test_a_nested_list_with_no_following_sibling_stays_separate():
    html = blog._render_markdown("1. parent:\n   - only\n")
    assert "<li>parent:</li>" in html
    assert "<li>parent:<ul>" not in html
    assert "<ul>\n  <li>only</li>\n</ul>" in html


def test_a_sibling_at_a_different_indent_is_not_a_reason_to_nest():
    html = blog._render_markdown("1. parent:\n   - child\n  2. shifted\n")
    assert "<li>parent:</li>" in html
    assert "<li>parent:<ul>" not in html
    assert "<li>child</li>" in html
    assert "<li>shifted</li>" in html


def test_prose_after_a_nested_run_is_not_a_sibling():
    html = blog._render_markdown("1. parent:\n   - child\nprose\n")
    assert "<li>parent:<ul>" not in html
    assert "<li>child</li>" in html
    assert "<p>prose</p>" in html


def test_helper_declines_when_there_is_nothing_to_read():
    lines = ["1. parent:"]
    assert blog._nested_list_before_sibling(lines, 1, 0, blog._OL_RE) is None
    assert blog._nested_list_before_sibling(["1. only"], 5, 0, blog._OL_RE) is None
    # The nested item is the last line, so no sibling exists to continue into.
    assert blog._nested_list_before_sibling(
        ["1. parent:", "   - only"], 1, 0, blog._OL_RE
    ) is None


def test_existing_merkle_post_keeps_its_wrapped_attack_steps():
    html = blog.get_post("bitcoin-merkle-roots-unforgeable-timestamps")["html"]
    assert "<li>Replacing it would require an attacker to:</li>" in html
    assert "<li>Replacing it would require an attacker to:<ol>" not in html
    assert "<li>Rewrite that block (cost: the proof-of-work the original</li>" in html
    assert "<li>Rewrite EVERY subsequent block on top of it (cost: ALL the</li>" in html


def test_the_negative_result_post_keeps_its_five_results_in_one_list():
    post = blog.get_post(SLUG)
    assert post is not None
    assert post["title"] == TITLE
    assert post["date"] == "2026-12-07"
    assert post["slug"] == SLUG
    assert post["author"] == ""
    page = blog.render_post_html(SLUG)
    assert page is not None
    assert f"<h1>{TITLE}</h1>" in page
    assert "By Orphograph" not in page.split("<article", 1)[1].split("</header>", 1)[0]
    assert f'<p class="post-meta muted">{post["date"]}</p>' in page
    kept = blog.render_post_html("prove-photo-existed-before-ai")
    assert kept is not None and "By Orphograph · 2026-05-12" in kept
    assert "<em>December 7, 2026.</em>" in page
    assert "We built the indicator; this is a self-audit." in page
    assert "did <em>not</em> inflate" in page
    assert "A matched random-alert result was not verified" in page
    assert "not all hashed before the data were fetched" in page
    assert "every script was hashed" not in page
    assert page.count("<ol>") == 1
    ol = page.split("<ol>", 1)[1].split("</ol>", 1)[0]
    for label in (
        "Volatility forecasting",
        "Calibration.",
        "Event detection",
        "Synthetic sanity checks.",
        "Leakage hypothesis rejected.",
        "Best baseline, AR(p) residual: recall 0.938.",
        "Holm-adjusted p = 1 for every variant.",
    ):
        assert label in ol
    assert ol.index("Best baseline") < ol.index("Synthetic sanity checks.")
    assert ol.index("Synthetic sanity checks.") < ol.index("Leakage hypothesis rejected.")
    # The five results plus the five event-detection bullets are one list.
    assert ol.count("<li>") == 10


def test_the_atom_feed_carries_the_post_and_moves_forward():
    feed = blog.atom_feed_xml()
    entry = next(part for part in feed.split("<entry>")[1:] if f"/blog/{SLUG}<" in part)
    assert f"<title>{TITLE}</title>" in entry
    assert "<updated>2026-12-07T00:00:00Z</updated>" in entry
    assert "lost to the file drawer." in entry
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(feed)
    updates = [e.findtext("a:updated", namespaces=ns) for e in root.findall("a:entry", ns)]
    # Compare with rendered entries rather than freezing the feed at this post.
    assert root.findtext("a:updated", namespaces=ns) == max(updates)
    assert max(updates) >= "2026-12-07T00:00:00Z"


def test_the_blog_index_and_sitemap_list_the_post():
    index = (ROOT / "web" / "blog" / "index.html").read_text(encoding="utf-8")
    assert f'href="/blog/{SLUG}"' in index
    assert TITLE in index
    sitemap = (ROOT / "web" / "sitemap.xml").read_text(encoding="utf-8")
    assert f"https://orphograph.com/blog/{SLUG}" in sitemap


def test_the_post_url_returns_the_title(tmp_path):
    with contextmanager(_srv.server_processes)(
        tmp_path, stub_calendars=True, egress_guard=True
    ) as base:
        status, body, _headers = _srv.request(base, f"/blog/{SLUG}")
        assert status == 200
        text = body.decode("utf-8")
        assert TITLE in text
        assert "We built the indicator; this is a self-audit." in text
        missing, _body, _headers = _srv.request(base, "/blog/not-a-published-post")
        assert missing == 404
