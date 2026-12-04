"""The repo's ERC-8004 registration describes Orphograph.

The identity registry address is the Base deployment that answered
tokenURI for this agent id. This file does not send a transaction, and it
does not copy an owner wallet.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import _srv

ROOT = Path(__file__).resolve().parents[1]
# ERC-8004 identity registry on Base. A contract address, checked by a
# read-only tokenURI call. Not an operator wallet.
IDENTITY = "eip155:8453:0x8004A169FB4a3325136EB29fA0ceB6D2e539a432"


def _doc():
    return json.loads((ROOT / "web/.well-known/agent-registration.json").read_text(encoding="utf-8"))


def test_registration_describes_orphograph_on_the_identity_registry():
    doc = _doc()
    assert doc["type"] == "https://eips.ethereum.org/EIPS/eip-8004#registration-v1"
    assert doc["name"] == "Orphograph"
    assert doc["active"] is True
    assert doc["x402Support"] is True
    assert doc["registrations"] == [{"agentId": 68763, "agentRegistry": IDENTITY}]
    assert "ownerAddress" not in doc
    text = json.dumps(doc)
    assert "not post-quantum" in doc["description"]
    assert "quantum-proof" not in text
    assert "only looks up public receipts" in doc["description"]
    assert "https://orphograph.com/api/anchor/paid" in doc["description"]
    assert "separate marketplace escrow workflow" in doc["description"]
    endpoints = {row["name"]: row["endpoint"] for row in doc["services"]}
    assert endpoints["web"] == "https://orphograph.com/"
    assert endpoints["email"] == "hello@orphograph.com"
    assert endpoints["MCP"] == "https://orphograph.com/mcp"


def test_registration_is_served(tmp_path):
    with contextmanager(_srv.server_processes)(
            tmp_path, stub_calendars=True, egress_guard=True) as base:
        status, raw, headers = _srv.request(base, "/.well-known/agent-registration.json")
        assert status == 200
        assert headers["Content-Type"].startswith("application/json")
        assert json.loads(raw)["name"] == "Orphograph"
