"""Actual app.py process behind an owner-controlled test TLS reverse proxy."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import _srv
from _chatgpt_tls import proxy_for, request
ROOT = Path(__file__).resolve().parent.parent

MCP = "/chatgpt/mcp"
HOST = "orphograph.com"
OLD = "2025-11-25"
NEW = "2026-07-28"
STATUS = "orphograph_verify_receipt"
MATCH = "orphograph_verify_output"
HASH = "abcd" * 16


@contextmanager
def service(tmp, env_overrides):
    data = tmp / "data"
    data.mkdir(mode=0o700)
    for rid, flags in (("public", {"private": False}), ("private", {"private": True}),
                       ("pending", {"private": False}),
                       ("inconsistent", {"private": False, "pinned_count": 1,
                                         "btc_pinned_at": "2026-11-29T10:00:00Z"}),
                       ("bad-kind", {"private": False, "kind": "folder"})):
        root = data / "receipts" / rid
        root.mkdir(parents=True, mode=0o700)
        (root / "receipt.json").write_text(json.dumps({
            **flags, "created_at": "2026-11-29T00:00:00Z", "hash_hex": HASH, "owner_id": "NO_OWNER_IN_MCP",
            "metadata": {"expense-private": "NO_EXPENSE_IN_MCP"}, "client_label": "NO_LABEL_IN_MCP"
        }))
        if rid == "pending":
            # Shape-valid receipt/digest record, deliberately no BTC
            # timestamp tree. Engine scope is local structural status.
            prefix = bytes.fromhex("004f70656e54696d657374616d7073000050726f6f6600bf89e2e884e892940108")
            (root / "pending.ots").write_bytes(prefix + bytes.fromhex(HASH))
    # Keep startup/teardown and timeout diagnostics identical to other app tests.
    values = {"HOME": str(tmp), "ORPHO_UPGRADE_LEADER": "0", "ORPHO_CADENCE_DISABLED": "1",
              "ORPHO_FUNNEL_DIGEST_DISABLED": "1", "ORPHO_HMAC_SECRET": "test-local-only-demo-secret",
              "ORPHO_COOKIE_SECURE": "1", **env_overrides}
    with contextmanager(_srv.server_processes)(data, stub_calendars=True, egress_guard=True,
                                               stub_stripe=True, capture_mail=True, **values) as base:
        with proxy_for(tmp, base) as (port, client):
            yield port, client, data


def q(method, params=None, ident=1):
    return {"jsonrpc": "2.0", "id": ident, "method": method, **({"params": params} if params is not None else {})}


def tool(port, client, name, args):
    s, h, body = request(port, client, "POST", MCP, q("tools/call", {"name": name, "arguments": args}))
    return s, h, json.loads(body)


def snapshot_receipts(data):
    return {str(path.relative_to(data)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted((data / "receipts").rglob("*")) if path.is_file()}


class UnifiedTests(unittest.TestCase):
    def test_actual_tls_proxy_website_preserved_and_off_by_default(self):
        docs = []
        for flags, expected in [({}, 404), ({"ORPHO_CHATGPT_MCP": "1", "ORPHO_CHATGPT_MCP_HOST": "other.invalid"}, 404),
                                ({"ORPHO_CHATGPT_MCP": "1", "ORPHO_CHATGPT_MCP_HOST": HOST,
                                  "ORPHO_MAINTENANCE_MODE": "1"}, 503),
                                ({"ORPHO_CHATGPT_MCP": "1", "ORPHO_CHATGPT_MCP_HOST": HOST}, 200)]:
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as location:
                with service(Path(location), flags) as (port, client, data):
                    code, headers, content = request(port, client, "GET", "/mcp", human_page=True)
                    if flags.get("ORPHO_MAINTENANCE_MODE") != "1":
                        self.assertEqual(code, 200)
                        self.assertIn("text/html", headers["Content-Type"])
                        docs.append(hashlib.sha256(content).hexdigest())
                    self.assertEqual(request(port, client, "POST", MCP, q("tools/list"))[0], expected)
        self.assertEqual(len(set(docs)), 1)

    def test_actual_receipts_private_projection_no_writes_and_both_wire_shapes(self):
        with tempfile.TemporaryDirectory() as location, service(Path(location), {
                "ORPHO_CHATGPT_MCP": "1", "ORPHO_CHATGPT_MCP_HOST": HOST}) as (port, client, data):
            before = snapshot_receipts(data)
            st, h, b = request(port, client, "POST", MCP, q("initialize", {"protocolVersion": OLD}))
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(b)["result"]["protocolVersion"], OLD)
            self.assertEqual(request(port, client, "POST", MCP,
                                     {"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
            modern = {"MCP-Protocol-Version": NEW, "Mcp-Method": "tools/list", "Origin": "https://chatgpt.com"}
            payload = q("tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion": NEW,
                         "io.modelcontextprotocol/clientInfo": {"name": "Fixture", "version": "1"},
                         "io.modelcontextprotocol/clientCapabilities": {}}})
            st, h, b = request(port, client, "POST", MCP, payload, modern)
            self.assertEqual(st, 200)
            self.assertEqual(h["Cache-Control"], "no-store")
            self.assertIn("Strict-Transport-Security", h)
            self.assertEqual({row["name"] for row in json.loads(b)["result"]["tools"]}, {STATUS, MATCH})
            self.assertEqual(json.loads(b)["result"]["resultType"], "complete")
            discover = q("server/discover", payload["params"])
            st, _, b = request(port, client, "POST", MCP, discover, {**modern, "Mcp-Method": "server/discover"})
            self.assertEqual(st, 200)
            self.assertIn(NEW, json.loads(b)["result"]["supportedVersions"])
            self.assertEqual(json.loads(b)["result"]["ttlMs"], 0)
            st, _, b = request(port, client, "POST", MCP, payload, {**modern, "Mcp-Method": "ping"})
            self.assertEqual((st, json.loads(b)["error"]["code"]), (400, -32020))
            st, _, b = request(port, client, "POST", MCP, payload, {**modern, "MCP-Protocol-Version": "2030-01-01"})
            self.assertEqual((st, json.loads(b)["error"]["code"]), (400, -32022))
            body = q("tools/call", {"_meta": payload["params"]["_meta"], "name": MATCH,
                                     "arguments": {"receipt_id": "public", "sha256_hex": HASH}})
            st, _, b = request(port, client, "POST", MCP, body,
                               {**modern, "Mcp-Method": "tools/call", "Mcp-Name": MATCH})
            modern_result = json.loads(b)["result"]
            self.assertEqual((st, modern_result["resultType"], modern_result["structuredContent"]["match"]),
                             (200, "complete", True))
            self.assertNotIn(HASH, b.decode())
            st, _, b = tool(port, client, STATUS, {"receipt_id": "public"})
            self.assertEqual(st, 200)
            self.assertEqual(b["result"]["structuredContent"]["recorded_bitcoin_status"], "no_usable_proof")
            self.assertNotIn("NO_", json.dumps(b))
            self.assertEqual(tool(port, client, STATUS, {"receipt_id": "pending"})[2]["result"]
                             ["structuredContent"]["recorded_bitcoin_status"], "pending")
            example = json.loads((ROOT / "web/sample/index.json").read_text())["receipt_id"]
            self.assertEqual(tool(port, client, STATUS, {"receipt_id": example})[2]["result"]
                             ["structuredContent"]["recorded_bitcoin_status"], "recorded_attestation")
            self.assertEqual(tool(port, client, STATUS, {"receipt_id": "private"})[2],
                             tool(port, client, STATUS, {"receipt_id": "absent"})[2])
            self.assertEqual(tool(port, client, STATUS, {"receipt_id": "inconsistent"})[2]["result"]
                             ["structuredContent"]["recorded_bitcoin_status"], "inconsistent")
            self.assertTrue(tool(port, client, MATCH, {"receipt_id": "public", "sha256_hex": HASH})[2]["result"]
                            ["structuredContent"]["match"])
            self.assertFalse(tool(port, client, MATCH, {"receipt_id": "public", "sha256_hex": "0"*64})[2]["result"]
                             ["structuredContent"]["match"])
            self.assertEqual(tool(port, client, MATCH, {"receipt_id": "bad-kind", "sha256_hex": HASH})[2]["result"]
                             ["structuredContent"]["status"], "unsupported_receipt_kind")
            for forbidden in ("orphograph_anchor_hash", "orphograph_list_vault", "orphograph_agent_rates",
                              "expense_report", "purchase_x402"):
                self.assertIn("error", tool(port, client, forbidden, {})[2])
            self.assertEqual(snapshot_receipts(data), before)
            self.assertFalse((data / "ledger.jsonl").exists())

    def test_symlink_directory_matches_a_missing_receipt(self):
        # /chatgpt/mcp is the legacy reader. A directory symlink must not
        # be followed into another folder the way verify_receipt would.
        with tempfile.TemporaryDirectory() as location, service(Path(location), {
                "ORPHO_CHATGPT_MCP": "1", "ORPHO_CHATGPT_MCP_HOST": HOST}) as (port, client, data):
            outside = data / "outside"
            outside.mkdir()
            canary = "CANARY-not-a-customer@example.test"
            secret_hash = "cd" * 32
            (outside / "receipt.json").write_text(json.dumps({
                "receipt_id": "linked", "private": False, "hash_hex": secret_hash,
                "notify_email": canary, "pinned_count": 1,
                "btc_pinned_at": "2026-01-02T03:04:05+00:00",
            }))
            (data / "receipts" / "linked").symlink_to(outside, target_is_directory=True)
            missing = tool(port, client, STATUS, {"receipt_id": "no-such-receipt"})
            linked = tool(port, client, STATUS, {"receipt_id": "linked"})
            self.assertEqual(linked[0], 200)
            self.assertEqual(linked[2], missing[2])
            self.assertEqual(linked[2]["result"]["structuredContent"]["status"], "receipt_unavailable")
            self.assertNotIn(canary, json.dumps(linked[2]))
            self.assertNotIn(secret_hash, json.dumps(linked[2]))
            rejected = tool(port, client, STATUS, {"receipt_id": "../outside"})
            self.assertEqual(rejected[2]["result"]["structuredContent"]["status"], "invalid_input")
            still = tool(port, client, STATUS, {"receipt_id": "public"})
            self.assertEqual(still[2]["result"]["structuredContent"]["status"], "ok")

    def test_actual_boundary_and_shared_budget(self):
        with tempfile.TemporaryDirectory() as location, service(Path(location), {
                "ORPHO_CHATGPT_MCP": "1", "ORPHO_CHATGPT_MCP_HOST": HOST}) as (port, client, data):
            for reason, headers, expected in (
                ("cross-origin", {"Origin": "https://another.invalid"}, 403),
                ("no-bearer", {"Authorization": "Bearer synthetic"}, 400),
                ("no-api-key", {"X-Orpho-Api-Key": "synthetic"}, 400),
                ("no-cookie", {"Cookie": "synthetic"}, 400),
                ("no-payment-signature", {"Payment-Signature": "synthetic"}, 400),
            ):
                with self.subTest(reason=reason):
                    self.assertEqual(request(port, client, "POST", MCP, q("tools/list"), headers)[0], expected)
            self.assertEqual(request(port, client, "GET", MCP)[0], 405)
            self.assertEqual(request(port, client, "HEAD", MCP)[2], b"")
            self.assertEqual(request(port, client, "DELETE", MCP)[0], 405)
            self.assertEqual(request(port, client, "POST", MCP+"?x=1", q("tools/list"))[0], 404)
            self.assertEqual(request(port, client, "POST", MCP, raw=b"x"*9000)[0], 413)
            self.assertEqual(request(port, client, "POST", MCP, raw=b'{"id":1,"id":2}')[0], 400)
            attempts = []
            for number in range(45):
                attempts.append(request(port, client, "POST", MCP, q("tools/list"),
                                        {"X-Forwarded-For": f"192.0.2.{number}"}))
            self.assertIn(200, [x[0] for x in attempts])
            self.assertTrue(any(x[0] == 429 and x[1].get("Retry-After") == "1" for x in attempts))


if __name__ == "__main__":
    unittest.main()
