"""Base pay-to is one deployment value across the public surfaces.

/.well-known/x402, /api/config, the served OpenAPI document, and unpaid
payment challenges must report the same Base address. The address is whatever
ORPHO_X402_PAY_TO_ADDRESS the process was given. This test does not choose
a production address. XRPL keeps its own pay-to.
"""
from __future__ import annotations

import base64
import json
from contextlib import contextmanager
from pathlib import Path

import _srv
from test_x402_payment_flow import PAY_TO
from test_x402_xrpl_accept import XRPL_ON

ROOT = Path(__file__).resolve().parents[1]
SITE = "https://orphograph.example.test"


def test_committed_contract_does_not_bake_in_a_base_payto():
    spec = json.loads((ROOT / "web/openapi.json").read_text(encoding="utf-8"))
    assert "x-base-pay-to" not in spec.get("info", {})


def test_offered_surfaces_share_one_base_payto(tmp_path):
    env = {**XRPL_ON, "SITE_URL": SITE, "ORPHO_HEALTH_CACHE_SEC": "0"}
    with contextmanager(_srv.server_processes)(tmp_path, stub_calendars=True, egress_guard=True, **env) as base:
        status, raw, _ = _srv.request(base, "/.well-known/x402")
        assert status == 200
        catalog = json.loads(raw)
        resource = catalog["resources"][0]
        base_accepts = [a for a in resource["accepts"] if str(a.get("network", "")).startswith("eip155:")]
        xrpl_accepts = [a for a in resource["accepts"] if str(a.get("network", "")).startswith("xrpl:")]
        assert len(base_accepts) == 1
        published = base_accepts[0]["payTo"]
        assert published == PAY_TO
        assert "payTo" not in resource["extensions"]["bazaar"]["info"]
        assert len(xrpl_accepts) == 1 and xrpl_accepts[0]["payTo"] != published
        status, _, headers = _srv.request(base, "/api/anchor/paid")
        assert status == 402
        challenge = json.loads(base64.b64decode(headers["PAYMENT-REQUIRED"], validate=True))
        expected_by_network = {a["network"]: a["payTo"] for a in resource["accepts"]}
        assert {a["network"]: a["payTo"] for a in challenge["accepts"]} == expected_by_network
        assert challenge["extensions"]["bazaar"] == resource["extensions"]["bazaar"]

        status, raw, _ = _srv.request(base, "/api/config")
        assert status == 200
        card = json.loads(raw)["agent_pricing"]
        assert card["base_pay_to"] == published
        assert card["offers"][0]["asset"] == "USDC"

        status, raw, headers = _srv.request(base, "/openapi.json")
        assert status == 200
        assert headers["Cache-Control"] == "no-store"
        assert json.loads(raw)["info"]["x-base-pay-to"] == published


def test_disarmed_openapi_stays_the_file_and_config_omits_the_address(tmp_path):
    with contextmanager(_srv.server_processes)(tmp_path, stub_calendars=True, egress_guard=True) as base:
        status, raw, headers = _srv.request(base, "/openapi.json")
        assert status == 200
        assert raw == (ROOT / "web/openapi.json").read_bytes()
        assert headers["Cache-Control"] == "public, max-age=3600"
        status, raw, _ = _srv.request(base, "/api/config")
        assert json.loads(raw)["agent_pricing"]["base_pay_to"] == ""
        status, raw, _ = _srv.request(base, "/.well-known/x402")
        assert json.loads(raw)["resources"] == []
