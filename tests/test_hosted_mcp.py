"""POST /mcp speaks Streamable HTTP initialize and tools/list.

GET /mcp remains the human page. The route does not accept payment or
account headers, and it does not write a receipt.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import _srv

ROOT = Path(__file__).resolve().parents[1]
ACCEPT = "application/json, text/event-stream"


def _post(base, payload, headers=None):
    body = json.dumps(payload).encode()
    hdr = {"Content-Type": "application/json", "Accept": ACCEPT}
    if headers:
        hdr.update(headers)
    return _srv.request(base, "/mcp", "POST", body, hdr)


def test_initialize_and_tools_list_and_get_page_stays_html(tmp_path):
    with contextmanager(_srv.server_processes)(
            tmp_path, stub_calendars=True, egress_guard=True) as base:
        status, page, headers = _srv.request(base, "/mcp")
        assert status == 200
        assert headers["Content-Type"].startswith("text/html")
        status, raw, headers = _post(base, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "fixture", "version": "0"}},
        })
        assert status == 200, raw
        assert headers["Content-Type"].startswith("application/json")
        result = json.loads(raw)["result"]
        assert result["protocolVersion"] == "2025-03-26"
        assert result["serverInfo"]["name"] == "Orphograph"
        assert "not post-quantum" in result["instructions"]
        status, raw, _ = _post(base, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert status == 202 and raw == b""
        status, raw, _ = _post(base, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert status == 200
        names = {tool["name"] for tool in json.loads(raw)["result"]["tools"]}
        assert names == {"orphograph_verify_receipt", "orphograph_verify_output"}
        assert "orphograph_anchor_file" not in names
        status, raw, _ = _post(base, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                               {"Authorization": "Bearer synthetic"})
        assert status == 400
        assert not (tmp_path / "ledger.jsonl").exists()


def test_registry_metadata_names_the_remote_endpoint():
    for rel in ("mcp/server.json", "web/.well-known/mcp/server-card.json", "glama.json"):
        doc = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        remotes = doc.get("remotes") or []
        assert {"type": "streamable-http", "url": "https://orphograph.com/mcp"} in remotes, rel
    card = json.loads((ROOT / "web/.well-known/mcp/server-card.json").read_text(encoding="utf-8"))
    assert card["transport"] == "stdio"
