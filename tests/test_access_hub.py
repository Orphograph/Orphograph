"""test_access_hub.py

Covers the discoverable "Sign in / access your account" front door added
2026-07-23:

  * GET /access                      — page route serves 200            [http]
  * /access routes BOTH customer types: links to /pack AND /signin      [static]
  * header "Sign in" -> /access is present on the homepage(s) and a
    couple of other shared-header pages                                 [static]
  * /access in sitemap.xml + footer                                     [http/static]
  * CSP-clean: no inline <script>/<style> or on*= handlers on /access   [static]

The static assertions read the shipped HTML directly (fast, no server); the
route/sitemap assertions exercise a real server instance the same way the
pack-access suite does.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import _srv

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB = REPO_ROOT / "web"


# ─────────────────────────────── static checks ────────────────────────────

def _read(rel: str) -> str:
    return (WEB / rel).read_text(encoding="utf-8")


def _header_block(html: str) -> str:
    m = re.search(r'<header[^>]*>.*?</header>|<nav aria-label="Primary">.*?</nav>',
                  html, re.S)
    assert m, "no header/primary-nav block found"
    return m.group(0)


def test_access_page_links_to_both_doors():
    html = _read("access.html")
    assert 'href="/pack"' in html, "access hub must route pack buyers to /pack"
    assert 'href="/signin"' in html, "access hub must route subscribers to /signin"
    # Newcomer path to pricing.
    assert 'href="/pricing"' in html


def test_access_page_is_csp_clean():
    html = _read("access.html")
    # No inline script/style blocks and no inline event handlers (style-src /
    # script-src are 'self'; anything inline is dropped by CSP).
    assert not re.search(r'<script(?![^>]*\bsrc=)[^>]*>', html), "inline <script> present"
    assert "<style" not in html.lower(), "inline <style> present"
    assert not re.search(r'\son\w+\s*=', html), "inline on*= handler present"
    assert 'style="' not in html, "inline style attribute present"


def test_access_page_header_is_brand_lockup_one_cta():
    """2026-08-08: the wordmark-only rule is SUPERSEDED.

    It was introduced in b776d2b as "wordmark-only header and one CTA
    preserved" — a convention carried forward while adding /access, not a
    constraint with a technical reason. The archival design system puts the
    canonical crest at top-left beside the wordmark, sitewide, so the header
    now carries exactly one <img> and that image must be the shipped seal
    artwork rather than a redrawn emblem.

    The one-CTA rule is NOT superseded and is still asserted below: a header
    with two primary buttons has no primary.
    """
    header = _header_block(_read("access.html"))
    assert 'class="orpho-brand__name">Orphograph' in header, "wordmark missing"
    assert 'class="orpho-brand__sub">Empirical Notary' in header, "subtitle missing"
    assert header.count("<img") == 1, "header carries exactly one mark"
    assert "seal-display.png" in header, (
        "the header mark must be the canonical seal artwork, never a redraw")
    # Exactly one primary CTA in the header. Matched on the cta-btn class
    # token rather than an exact class string: the design system prepends
    # orpho-btn utilities, so the attribute is no longer literally
    # class="cta cta-btn".
    assert header.count("cta-btn") == 1


HOMEPAGES = ["index.html", "v2/index.html"]
OTHER_PAGES = ["pricing.html", "pack.html", "faq.html"]


@pytest.mark.parametrize("page", HOMEPAGES + OTHER_PAGES)
def test_header_has_signin_link_to_access(page):
    header = _header_block(_read(page))
    assert 'href="/access"' in header, f"{page} header missing Sign in -> /access"
    # It is a subordinate text link, not a second big CTA button.
    assert 'class="cta cta-btn"' not in _signin_anchor(header), \
        f"{page} Sign in link must not be a primary CTA button"


def _signin_anchor(header: str) -> str:
    m = re.search(r'<a href="/access"[^>]*>.*?</a>', header, re.S)
    return m.group(0) if m else ""


def test_homepage_signin_is_text_link_not_stacked_button():
    # The homepage(s) must keep exactly ONE primary Anchor CTA in the header —
    # the Sign in link must not introduce a second stacked button.
    for page in HOMEPAGES:
        header = _header_block(_read(page))
        anchor = _signin_anchor(header)
        assert anchor, f"{page} missing /access link"
        assert "nav-signin" in anchor, f"{page} Sign in should use nav-signin styling"


def test_footer_links_to_access():
    assert 'href="/access"' in _read("index.html")
    assert 'href="/access"' in _read("v2/index.html")


# ─────────────────────────────── http: route + sitemap ────────────────────

@pytest.fixture(scope="module")
def server(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("access_hub_data")
    yield from _srv.server_processes(data_dir, stub_calendars=True)


def _get(base, path, timeout=5):
    status, body, _ = _srv.request(base, path, timeout=timeout)
    return status, body.decode("utf-8", "replace")


def test_access_route_200(server):
    status, body = _get(server, "/access")
    assert status == 200
    assert "Access your account" in body
    assert 'href="/pack"' in body and 'href="/signin"' in body


def test_access_in_sitemap(server):
    status, body = _get(server, "/sitemap.xml")
    assert status == 200
    assert "/access</loc>" in body


def test_access_distinguishes_receipt_matching_from_bitcoin_verification(server):
    code, body = _get(server, "/access")
    assert code == 200
    assert "Everything you anchored verifies against Bitcoin" not in body
    assert "binding here forever" not in body
    assert "Matching a file to a receipt does not establish Bitcoin confirmation." in body
    assert 'href="/docs/verify"' in body
    assert "A pending proof is not a Bitcoin confirmation." in body


def test_access_preview_explains_email_is_for_requesting_signin_link():
    body = _read("access.html")
    assert "a Standing Order email opens your receipt vault" not in body
    assert "request a one-time sign-in link" in body
