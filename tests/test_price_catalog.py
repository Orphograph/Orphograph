"""The price note and the listing diff both come from server/prices.json."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import price_note  # noqa: E402
import public_config  # noqa: E402

CATALOG = json.loads((ROOT / "server/prices.json").read_text(encoding="utf-8"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_config_note_matches_the_generator_sentence():
    text = price_note.note(CATALOG)
    assert text == public_config.snapshot()["price_note"]
    assert "Direct x402 is 0.01 USDC" in text
    assert "0.50 USDC" in text
    assert "Historical ACP terms were 0.50 USDC" in text
    assert "verify current offers, availability and fees separately" in text
    assert "not post-quantum" in text
    assert "quantum-proof" not in text


def test_generated_docs_contain_the_note():
    note = price_note.note(CATALOG)
    for rel in ("README.md", "mcp/README.md", "web/docs/agents.html"):
        assert note in (ROOT / rel).read_text(encoding="utf-8"), rel


def test_price_check_is_source_specific_and_fails_closed():
    from datetime import datetime, timezone
    from urllib.error import HTTPError
    from urllib.parse import parse_qs, urlsplit

    m = _load("check_published_prices", ROOT / "tools/check_published_prices.py")
    now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    fresh = "2026-12-04T11:00:00Z"
    amount = {"scheme": "exact", "network": m.BASE, "asset": m.USDC, "amount": "10000"}
    bazaar = {
        "resource": m.ROUTE, "type": "http", "x402Version": 2, "lastUpdated": fresh,
        "extensions": {"bazaar": {"info": {"input": {"method": "POST"}}}},
        "accepts": [
            amount,
            {**amount, "network": "eip155:1", "amount": "10000000"},
            {**amount, "asset": "not-usdc", "amount": "20000"},
        ],
    }
    search = {"data": [{"slug": "fixture", "base_url": m.ORIGIN}], "meta": {"total_pages": 1}}
    directory = {"data": {"slug": "fixture", "base_url": m.ORIGIN, "endpoints": [{
        "method": "POST", "path": "/api/anchor/paid", "is_active": True, "last_seen_at": fresh,
        "pricing": [{"scheme": "exact", "network_caip2": m.BASE, "asset_address": m.USDC, "price": "20000",
                     "pay_to": "NEVER PRINT @owner https://untrusted.example"}],
    }]}}
    def results(*rows, partial=False):
        return {"resources": list(rows), "x402Version": 2, "partialResults": partial}

    query = urlsplit(m.BAZAAR)
    assert query.path.endswith("/discovery/search")
    assert parse_qs(query.query) == {
        "urlSubstring": [m.ROUTE], "network": [m.BASE],
        "asset": [m.USDC], "scheme": ["exact"],
    }
    by_url = {
        m.BAZAAR: results({**bazaar, "resource": m.ROUTE + "-fake"}, bazaar),
        m.X402_SEARCH: search,
        m.X402_INDEX + "/fixture": directory,
    }
    wanted = m.expected(CATALOG)
    found = m.observe(by_url.__getitem__, now, wanted)
    assert found == {"Coinbase Bazaar": ("match", 10000), "x402 List": ("drift", 20000)}
    text = m.report(found, wanted)
    assert "verified drift" in text and "verified match" in text
    assert "NEVER PRINT" not in text and "@owner" not in text and "untrusted.example" not in text
    assert "fixture" not in text and "Historical" not in text  # No raw payload or exact seller data.
    directory["data"]["endpoints"][0]["pricing"][0]["price"] = "x\n@owner"
    assert m.observe(by_url.__getitem__, now, wanted)["x402 List"] == ("unconfirmed", None)
    by_url[m.BAZAAR] = results(bazaar, partial=True)
    assert m.observe(by_url.__getitem__, now, wanted)["Coinbase Bazaar"] == ("unconfirmed", None)
    by_url[m.BAZAAR] = results({**bazaar, "lastUpdated": "2026-11-01T00:00:00Z"})
    assert m.observe(by_url.__getitem__, now, wanted)["Coinbase Bazaar"] == ("unconfirmed", None)
    assert m.bazaar_amount(results({**bazaar, "extensions": {}}), now) is None
    assert m.bazaar_amount(results(bazaar, bazaar), now) is None
    assert m.bazaar_amount(results({**bazaar, "accepts": [amount, amount]}), now) is None
    assert m.bazaar_amount(results({**bazaar, "accepts": [{**amount, "scheme": "upto"}]}), now) is None

    def error(url):
        raise HTTPError(url, 402, "malicious remote reason @owner", {}, None)

    unavailable = m.observe(error, now, wanted)
    assert all(state == "source_error" for state, _ in unavailable.values())
    assert "malicious" not in m.report(unavailable, wanted)
    unsupported = m.observe(lambda _: {"unexpected": []}, now, wanted)
    assert all(state == "shape_error" for state, _ in unsupported.values())


def test_issue_step_only_runs_for_reserved_drift_status():
    source = (ROOT / ".github/workflows/price-listing-drift.yml").read_text()
    assert "10) echo \"verified_drift=true\"" in source
    assert "*) exit \"$code\" ;;" in source
    assert "if: success() && steps.price_check.outputs.verified_drift == 'true'" in source
    assert "if: failure()" not in source
