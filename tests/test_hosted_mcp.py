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
    hdr = {"Host": "orphograph.com", "Content-Type": "application/json", "Accept": ACCEPT}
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
        assert "post-quantum" not in result["instructions"]
        assert "does not show authorship" in result["instructions"]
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


def test_transport_origin_version_media_and_human_cache_variant(tmp_path):
    with contextmanager(_srv.server_processes)(tmp_path, stub_calendars=True, egress_guard=True) as base:
        q = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        host = {"Host": "orphograph.com"}
        version = {"MCP-Protocol-Version": "2025-11-25"}
        assert _post(base, q, version)[0] == 200
        assert _post(base, q, {"Origin": "https://orphograph.com", **version})[0] == 200
        assert _post(base, q, {"Origin": "https://unlisted.example.invalid"})[0] == 403
        assert _post(base, q, {"Host": "unlisted.example.invalid"})[0] == 403
        assert _post(base, q, {"MCP-Protocol-Version": "2026-07-28"})[0] == 400
        assert _post(base, q, {"MCP-Protocol-Version": "n/a"})[0] == 400
        assert _post(base, q, {"Accept": "application/json;q=1,text/event-stream;q=0"})[0] == 406
        assert _post(base, q, {"Accept": "APPLICATION/JSON; q=1.0, text/event-stream; q=0.5"})[0] == 200
        init = {"jsonrpc": "2.0", "id": 2, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"}}
        assert _post(base, init, version)[0] == 400
        assert json.loads(_post(base, init)[1])["result"]["protocolVersion"] == "2025-06-18"
        assert _post(base, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                     {"MCP-Protocol-Version": "2000-01-01"})[0] == 400
        sse = {**host, **version, "Accept": "text/event-stream"}
        s, b, h = _srv.request(base, "/mcp", headers=sse)
        assert s == 405 and not b and h["Allow"] == "POST"
        assert h["Cache-Control"] == "no-store" and "Accept" in h["Vary"]
        assert _srv.request(base, "/mcp", headers={**sse, "Origin": "https://no.example.invalid"})[0] == 403
        assert _srv.request(base, "/mcp", headers={**sse, "MCP-Protocol-Version": "unknown"})[0] == 400
        assert _srv.request(base, "/mcp", headers={**host, **version, "Accept": "application/json"})[0] == 406
        assert _srv.request(base, "/mcp", "DELETE", headers=host)[0] == 405
        s, html, h = _srv.request(base, "/mcp", headers={"Accept": "text/html"})
        assert s == 200 and "text/html" in h["Content-Type"] and "Accept" in h["Vary"]
        s, b, n = _srv.request(base, "/mcp", headers={"Accept": "text/html", "If-None-Match": h["ETag"]})
        assert s == 304 and not b and n["Vary"] == h["Vary"]


def test_actual_https_bounded_public_only_receipt_projection(tmp_path):
    from test_chatgpt_unified_mcp import HASH, request, service
    with service(tmp_path, {}) as (port, tls, data):
        def check(receipt, tool="orphograph_verify_receipt", **args):
            payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": tool, "arguments": {"receipt_id": receipt, **args}}}
            s, h, raw = request(port, tls, "POST", "/mcp", payload)
            assert s == 200 and h["Cache-Control"] == "no-store"
            assert b"NO_OWNER_" not in raw and b"NO_EXPENSE_" not in raw and b"NO_LABEL" not in raw
            return json.loads(raw)["result"]["structuredContent"]
        assert check("pending")["recorded_bitcoin_status"] == "pending"
        stock = json.loads((ROOT / "web/sample/index.json").read_text())["receipt_id"]
        assert check(stock)["recorded_bitcoin_status"] == "recorded_attestation"
        assert check("public", "orphograph_verify_output", sha256_hex=HASH)["match"] is True
        (data / "receipts" / "private" / "broken.ots").symlink_to("/no-local-fixture")
        assert check("private") == check("does-not-exist")
        (data / "receipts" / "public" / "oversize.ots").write_bytes(b"0"*65537)
        assert check("public")["status"] == "office_unavailable"
        p = data / "receipts" / "pending"
        for i in range(33):
            (p / f"ordinary-entry-{i}").touch()
        assert check("pending")["status"] == "office_unavailable"
        assert not any((data / n).exists() for n in (
            "ledger.jsonl", "stub_mail_sent.jsonl", "stub_stripe_calls.jsonl", "stub_egress_blocked.jsonl"))


def test_disable_transport_keeps_page(tmp_path):
    with contextmanager(_srv.server_processes)(
            tmp_path, ORPHO_HOSTED_MCP="0", stub_calendars=True, egress_guard=True) as base:
        assert _srv.request(base, "/mcp", headers={"Accept": "text/html"})[0] == 200
        assert _srv.request(base, "/mcp", headers={"Host": "orphograph.com", "Accept": "text/event-stream"})[0] == 404
        assert _post(base, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})[0] == 404
