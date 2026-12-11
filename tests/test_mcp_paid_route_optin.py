"""Finding D4: the MCP client's paid route stays an explicit, documented opt-in.

Free installs must keep the legacy route; ORPHO_X402_PAID_ONLY=1 is the
documented switch to /api/anchor/paid. The shipped source and its web mirror
stay byte-identical. The .mcpb pin is the rebuild of these sources, including
LICENSE, and the assertions above keep the paid route opt-in.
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


def test_mcpb_includes_the_license_and_matches_its_pin():
    import io
    import sys
    import zipfile
    sys.path.insert(0, str(REPO / "scripts"))
    import build_mcpb
    version, data, digest = build_mcpb.build_from_tree()
    server = json.loads((REPO / "mcp" / "server.json").read_text())
    assert version == server["version"]
    assert digest == server["packages"][0]["fileSha256"]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist() == ["manifest.json", "orphograph_mcp.py", "LICENSE"]
        assert archive.read("LICENSE") == (REPO / "LICENSE").read_bytes()
