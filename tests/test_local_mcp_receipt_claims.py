"""The local MCP client reports observed receipt fields, not a verified time."""
import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))
import orphograph_mcp as mcp


class LocalReceiptClaims(unittest.TestCase):
    def test_office_pin_keeps_legacy_enums_not_a_chain_claim(self):
        confirmed = mcp._bitcoin_state("2026-01-01T00:00:00Z")
        pending = mcp._bitcoin_state(None)
        self.assertEqual(set(confirmed), {"bitcoin_note", "bitcoin_status"})
        self.assertEqual(set(pending), set(confirmed))
        self.assertEqual(confirmed["bitcoin_status"], "confirmed")
        self.assertEqual(pending["bitcoin_status"], "pending")
        self.assertIn("reports an observed Bitcoin pin time", confirmed["bitcoin_note"])
        self.assertIn("does not independently verify Bitcoin", confirmed["bitcoin_note"])
        self.assertIn("may not have accepted", pending["bitcoin_note"])
        self.assertIn("confirmation is not guaranteed", pending["bitcoin_note"])

    def test_digest_match_or_mismatch_does_not_attest_time(self):
        text = "synthetic version"
        h = hashlib.sha256(text.encode()).hexdigest()
        def record(method, path, body=None):
            if path.startswith("/api/verify/"):
                return {"receipt_id": "Demo", "hash_hex": h,
                        "created_at": "2026-01-01T00:00:00Z", "btc_pinned_at": None}
            self.assertTrue(path.startswith("/api/verify_folder/"))
            return {"error": "http_error", "status": 400}
        with patch.object(mcp, "_http", side_effect=record):
            matched = mcp.tool_verify_output({"receipt_id": "Demo", "text": text})
            mismatched = mcp.tool_verify_output({"receipt_id": "Demo", "text": text + "!"})
        self.assertIs(matched["match"], True)
        self.assertIs(mismatched["match"], False)
        for result in (matched, mismatched):
            self.assertIsNone(result["btc_pinned_at_utc"])
            self.assertIn("does not independently verify", result["scope"])
            self.assertIn("existence time", result["scope"])
            self.assertNotIn("existed by the anchor time", result["scope"])

    def test_lineage_failure_never_claims_verified_time(self):
        with patch.object(mcp, "_http", return_value={
            "receipt": {"receipt_id": "Demo", "hash_hex": "f"*64},
            "manifest": {}
        }):
            result = mcp.tool_verify_lineage({"receipt_id": "Demo"})
        self.assertIs(result["ok"], False)
        self.assertIn("does not verify anchor-time ordering", result["note"])
        self.assertNotIn("Verified anchor-time ordering", result["note"])

    def test_tool_and_bundle_descriptors_distinguish_calendar_acceptance(self):
        described = {tool["name"]: tool["description"] for tool in mcp.TOOL_DEFINITIONS}
        for action in ("file", "folder", "output", "run"):
            text = described[f"orphograph_anchor_{action}"]
            self.assertIn("Calendar acceptance is not Bitcoin confirmation", text)
            self.assertIn("may have no usable proof or remain pending", text)
        manifest = json.loads(package_manifest())
        self.assertEqual(manifest["version"], "0.1.8")
        self.assertIn("Calendar acceptance is not Bitcoin confirmation", manifest["long_description"])
        self.assertNotIn("records a calendar commit", manifest["long_description"])


def package_manifest():
    return (ROOT / "mcp" / "manifest.json").read_text(encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
