"""Finding D4: the MCP client's paid route stays an explicit, documented opt-in.

Free installs must keep the legacy route; ORPHO_X402_PAID_ONLY=1 is the
documented switch to /api/anchor/paid. The shipped source and its web mirror
stay byte-identical. The 2026-12-10 description correction rolled the mcpb
digest; this pin is that rebuilt package, and the assertions above keep the
paid route opt-in.
"""
from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_default_is_legacy_and_paid_only_is_opt_in():
    src = (REPO / "mcp" / "orphograph_mcp.py").read_text()
    assert 'paid_only = paid_only_setting == "1"' in src
    assert 'path = "/api/anchor/paid" if paid_only else "/api/anchor"' in src
    assert (REPO / "web" / "mcp" / "orphograph_mcp.py").read_bytes() == (
        REPO / "mcp" / "orphograph_mcp.py").read_bytes()


def test_docs_name_the_opt_in_and_keep_the_default():
    doc = (REPO / "docs" / "X402_AGENT_PAYMENTS.md").read_text()
    assert "Choosing the paid route from the MCP client" in doc
    assert "`ORPHO_X402_PAID_ONLY=1`" in doc and "default is unchanged" in doc
    assert "ORPHO_X402_PAID_ONLY" in (REPO / "mcp" / "README.md").read_text()


def test_mcpb_descriptor_digest_is_unchanged():
    server = json.loads((REPO / "mcp" / "server.json").read_text())
    digests = {p.get("fileSha256") for p in server.get("packages", []) if p.get("fileSha256")}
    assert digests == {"997f949e0281e9c0efb866da45e2b337f7c84a5c20628bace79bd7ceff21b198"}
