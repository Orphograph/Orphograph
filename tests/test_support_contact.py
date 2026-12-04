"""/support is a public page and /contact redirects to it.

The address is the business mailbox already published on /status. The test
also checks that the status link on the page resolves.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import _srv

WEB = Path(__file__).resolve().parents[1] / "web"
EMAIL = "hello@orphograph.com"


def test_page_uses_the_published_business_email_and_https_status():
    status = (WEB / "status.html").read_text(encoding="utf-8")
    page = (WEB / "support.html").read_text(encoding="utf-8")
    assert EMAIL in status
    assert f"mailto:{EMAIL}" in page
    assert "https://orphograph.com/support" in page
    assert "https://orphograph.com/status" in page
    assert "http://" not in page.replace("https://", "")
    assert "quantum-proof" not in page.lower()
    assert "not post-quantum" in page


def test_support_is_served_and_contact_redirects(tmp_path):
    with contextmanager(_srv.server_processes)(
            tmp_path, stub_calendars=True, egress_guard=True) as base:
        status, body, _ = _srv.request(base, "/support")
        assert status == 200
        text = body.decode()
        assert f"mailto:{EMAIL}" in text
        assert "https://orphograph.com/status" in text
        code, _, _ = _srv.request(base, "/status")
        assert code == 200
        for path in ("/contact", "/contact.html"):
            code, raw, headers = _srv.request(base, path)
            assert code == 301, path
            assert headers.get("Location") == "/support"
            assert raw == b""
