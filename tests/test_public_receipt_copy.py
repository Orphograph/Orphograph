"""A file match, pending receipt, and independently checked proof are distinct."""
from html.parser import HTMLParser
from pathlib import Path
import re

import pytest

from _srv import request, server_processes

WEB = Path(__file__).resolve().parents[1] / "web"
PAGES = ("experience", "press-kit", "privacy")
PERMANENCE = re.compile(r"\bforever\b|\bpermanen(?:t(?:ly)?|ce)\b|∞|\bthe proof remains\b", re.I)


class ClaimText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if value and ((tag == "meta" and key == "content") or key == "aria-label"):
                self.parts.append(value)


def claims(html):
    parser = ClaimText()
    parser.feed(html)
    return " ".join(" ".join(parser.parts).split()).casefold()


@pytest.mark.parametrize("page", PAGES)
def test_no_unconditional_permanence(page):
    text = claims((WEB / f"{page}.html").read_text())
    assert not PERMANENCE.search(text)
    assert "pending" in text


@pytest.mark.parametrize(
    "page,match_scope,proof_scope",
    [
        ("experience", "matching fingerprint checks the file’s bytes",
         "independently verifying a completed proof against bitcoin"),
        ("press-kit", "matching a file to the receipt only checks its bytes",
         "when a completed proof is available, you can download it and verify it independently against bitcoin"),
        ("privacy", "fingerprint match alone does not verify a bitcoin timestamp",
         "after the bitcoin proof is available, you can check it independently"),
    ],
)
def test_match_does_not_imply_timestamp(page, match_scope, proof_scope):
    text = claims((WEB / f"{page}.html").read_text())
    assert match_scope in text
    assert proof_scope in text


@pytest.mark.parametrize("old", [
    "<h2>One page. <em>Verifiable forever.</em></h2>",
    "<p>Verifiable by anyone, forever.</p>",
    "<p>The proof <strong>remains</strong>.</p>",
    '<meta name="description" content="Permanent verification">',
    '<section aria-label="On permanence"></section>',
    "<span>2009 — &#8734;</span>",
])
def test_guard_detects_prior_and_encoded_claims(old):
    assert PERMANENCE.search(claims(old))


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    yield from server_processes(tmp_path_factory.mktemp("public-copy"), stub_calendars=True, egress_guard=True)


@pytest.mark.parametrize("page", PAGES)
def test_actual_public_route_serves_corrected_source(page, base):
    status, body, headers = request(base, f"/{page}", timeout=5)
    assert status == 200
    assert headers.get_content_type() == "text/html"
    assert body == (WEB / f"{page}.html").read_bytes()


def test_homepage_receipt_offer_does_not_promise_a_completed_timestamp(base):
    status, body, headers = request(base, "/", timeout=5)
    assert status == 200
    assert headers.get_content_type() == "text/html"
    text = claims(body.decode("utf-8"))
    assert "you get a receipt first. its bitcoin timestamp may still be pending." in text
    assert "with the time it existed, anchored in bitcoin" not in text
