#!/usr/bin/env python3
"""test_public_config.py — pin the public config endpoint's secret-non-leak
and bad-env-var resilience.

The endpoint is fetched on every page load. If it 500s, the entire site
appears broken. If it ever leaks a secret, that's a credential-exposure
incident on every visitor.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))


class TestPublicConfig(unittest.TestCase):
    def setUp(self):
        # Snapshot env so each test starts clean
        self._env_keys = [
            "STRIPE_PACK_URL", "STRIPE_PERSONAL_MONTHLY_URL",
            "STRIPE_PERSONAL_ANNUAL_URL", "STRIPE_CREATOR_MONTHLY_URL",
            "PACK_PRICE_USD", "PACK_CREDIT_COUNT",
            "PERSONAL_MONTHLY_USD", "PERSONAL_ANNUAL_USD", "CREATOR_MONTHLY_USD",
            "ORPHO_MAINTENANCE_MODE", "ORPHO_DISABLE_CHECKOUT",
            "ORPHO_DISABLE_ANCHORING",
            "ORPHO_DEMAND_PACK_V1",
            "BTC_PAYMENTS_ENABLED", "CREATOR_TIER_LIVE",
            # Things that must NEVER appear in the snapshot:
            "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET",
            "ORPHO_FOUNDER_TOKEN", "RESEND_API_KEY",
        ]
        self._saved = {k: os.environ.get(k) for k in self._env_keys}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _snapshot(self) -> dict:
        # Re-import each time so env changes take effect
        sys.modules.pop("public_config", None)
        import public_config
        return public_config.snapshot()

    def test_snapshot_returns_required_top_level_keys(self):
        snap = self._snapshot()
        for key in ("stripe", "pricing", "toggles", "features", "experiments"):
            self.assertIn(key, snap)

    def test_snapshot_never_returns_stripe_secret(self):
        """Stripe secret keys, webhook secrets, founder tokens, and Resend keys
        must NEVER appear in the public snapshot — even if accidentally added."""
        os.environ["STRIPE_SECRET_KEY"] = "sk_test_DO_NOT_LEAK"
        os.environ["STRIPE_WEBHOOK_SECRET"] = "whsec_DO_NOT_LEAK"
        os.environ["ORPHO_FOUNDER_TOKEN"] = "founder_DO_NOT_LEAK"
        os.environ["RESEND_API_KEY"] = "re_live_DO_NOT_LEAK"
        snap = self._snapshot()
        import json
        snap_text = json.dumps(snap)
        for forbidden in ("sk_test_DO_NOT_LEAK", "whsec_DO_NOT_LEAK",
                          "founder_DO_NOT_LEAK", "re_live_DO_NOT_LEAK"):
            self.assertNotIn(forbidden, snap_text,
                f"public_config snapshot leaked {forbidden}")

    def test_bad_integer_env_falls_back_to_default(self):
        """A typo in pricing env vars must NOT crash /api/config — that endpoint
        is fetched on every page load."""
        os.environ["PACK_PRICE_USD"] = "$7"  # typo
        snap = self._snapshot()
        self.assertEqual(snap["pricing"]["pack_usd"], 5)  # canonical Writer Pack default

    def test_bad_integer_env_falls_back_for_all_pricing_fields(self):
        os.environ["PACK_PRICE_USD"] = "not_a_number"
        os.environ["PERSONAL_MONTHLY_USD"] = ""
        os.environ["CREATOR_MONTHLY_USD"] = "nineteen"
        snap = self._snapshot()
        self.assertEqual(snap["pricing"]["pack_usd"], 5)
        self.assertEqual(snap["pricing"]["personal_monthly_usd"], 9)
        self.assertEqual(snap["pricing"]["creator_monthly_usd"], 19)

    def test_empty_stripe_urls_default_to_empty_string(self):
        # Unset everything
        for k in ("STRIPE_PACK_URL", "STRIPE_PERSONAL_MONTHLY_URL",
                  "STRIPE_PERSONAL_ANNUAL_URL", "STRIPE_CREATOR_MONTHLY_URL"):
            os.environ.pop(k, None)
        snap = self._snapshot()
        for url_key in ("pack_url", "personal_monthly_url",
                        "personal_annual_url", "creator_monthly_url"):
            self.assertEqual(snap["stripe"][url_key], "")

    def test_toggles_parse_truthy_values(self):
        os.environ["ORPHO_MAINTENANCE_MODE"] = "1"
        os.environ["ORPHO_DISABLE_CHECKOUT"] = "0"
        os.environ["ORPHO_DISABLE_ANCHORING"] = ""
        snap = self._snapshot()
        self.assertTrue(snap["toggles"]["maintenance_mode"])
        self.assertFalse(snap["toggles"]["checkout_disabled"])
        self.assertFalse(snap["toggles"]["anchoring_disabled"])

    def test_toggles_only_treat_exact_1_as_true(self):
        """Defensive: 'true', 'yes', 'on' should NOT enable a toggle.
        Only '1' should, matching the rest of the server's convention."""
        os.environ["ORPHO_MAINTENANCE_MODE"] = "true"
        snap = self._snapshot()
        self.assertFalse(snap["toggles"]["maintenance_mode"])

    def test_features_block_is_present(self):
        snap = self._snapshot()
        for f in ("creator_tier_live", "private_receipts", "receipt_vault"):
            self.assertIn(f, snap["features"])

    def test_no_feature_flag_advertises_the_retired_btc_rail(self):
        """`btc_payments` was served to every visitor in /api/config. The direct
        rail was retired on 2026-09-19; a flag for it would advertise a checkout
        that answers 410. The hosted processor's flag stays — it is live."""
        features = self._snapshot()["features"]
        self.assertNotIn("btc_payments", features)
        self.assertIn("nowpayments_enabled", features)   # control: block is real

    def test_demand_experiment_is_non_transactional_and_default_off(self):
        os.environ.pop("ORPHO_DEMAND_PACK_V1", None)
        offer = self._snapshot()["experiments"]["demand_pack_v1"]
        self.assertEqual(offer, {
            "enabled": False,
            "offer_version": "demand-pack-v1",
            "price_usd": 5,
            "credits": 25,
            "transactional": False,
        })

    def test_demand_experiment_requires_exact_enable_value(self):
        os.environ["ORPHO_DEMAND_PACK_V1"] = "true"
        self.assertFalse(self._snapshot()["experiments"]["demand_pack_v1"]["enabled"])
        os.environ["ORPHO_DEMAND_PACK_V1"] = "1"
        self.assertTrue(self._snapshot()["experiments"]["demand_pack_v1"]["enabled"])


def test_config_route_omits_unknown_stripe_availability_without_changing_known_flags(tmp_path):
    import contextlib
    import json
    import _srv

    pack_url = "https://buy.stripe.test/pack"
    # Each state gets a fresh process/cache and a scripted response from the
    # loopback Stripe fixture, not a mock of the endpoint under test.
    for case, flag, answer in (
        ("enabled", True, {"status": 200, "data": {"charges_enabled": True}}),
        ("disabled", False, {"status": 200, "data": {"charges_enabled": False}}),
        ("outage", None, {"status": 503, "error": {"type": "api_error", "message": "fixture outage"}}),
    ):
        data = tmp_path / case
        data.mkdir()
        (data / "stub_stripe_answers.json").write_text(json.dumps({"/account": answer}))
        with contextlib.contextmanager(_srv.server_processes)(
            data, stub_calendars=True, stub_stripe=True, egress_guard=True,
            STRIPE_SECRET_KEY="stub-placeholder", STRIPE_PACK_URL=pack_url,
        ) as base:
            status, cfg = _srv.get_json(base, "/api/config")
            assert status == 200
            assert cfg["stripe"]["pack_url"] == pack_url
            if flag is None:
                assert "card_charges_enabled" not in cfg["stripe"]
            else:
                assert cfg["stripe"]["card_charges_enabled"] is flag
        calls = [json.loads(line) for line in (data / "stub_stripe_calls.jsonl").read_text().splitlines()]
        assert any(c["method"] == "GET" and c["path"] == "/account" for c in calls)
        assert all(c["method"] == "GET" for c in calls)


if __name__ == "__main__":
    unittest.main()
