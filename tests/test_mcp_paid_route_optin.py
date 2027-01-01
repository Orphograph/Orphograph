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


def test_mcpb_descriptor_digest_is_pinned_to_its_release():
    server = json.loads((REPO / "mcp" / "server.json").read_text())
    expected_by_version = {
        "0.1.7": "997f949e0281e9c0efb866da45e2b337f7c84a5c20628bace79bd7ceff21b198",
        "0.1.8": "e174cf40421e5830f0bb8d4614b4c12bab3551ba06fe0b452a9be86e7e1c3ab9",
        "0.1.9": "d58eea5c23a547b425f8261e32e66b01a1abff42dd8fbac0dd81983d6575e25b",
    }
    bundles = [p for p in server["packages"] if p["registryType"] == "mcpb"]
    assert len(bundles) == 1
    bundle = bundles[0]
    version = server["version"]
    assert bundle["version"] == version
    assert bundle["fileSha256"] == expected_by_version[version]
