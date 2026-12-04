"""Compare exact public Base x402 listings. No transaction or seller writes."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "server/prices.json"
ROUTE = "https://orphograph.com/api/anchor/paid"
ORIGIN = "https://orphograph.com"
BASE = "eip155:8453"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
BAZAAR = "https://api.cdp.coinbase.com/platform/v2/x402/discovery/search?" + urlencode({
    "urlSubstring": ROUTE, "network": BASE, "asset": USDC, "scheme": "exact",
})
X402_INDEX = "https://x402-list.com/api/v1/services"
X402_SEARCH = X402_INDEX + "?q=orphograph&per_page=25"
DRIFT_EXIT = 10
MAX_BODY = 2_000_000
SOURCES = {
    "Coinbase Bazaar": BAZAAR,
    "x402 List": X402_SEARCH,
}
SKIPPED = {
    "PyPI": "https://pypi.org/project/orphograph-mcp/",
    "Glama": "https://glama.ai/mcp/servers/Orphograph/Orphograph",
    "MCP Registry": "https://registry.modelcontextprotocol.io/",
    "Virtuals ACP": "https://app.virtuals.io/",
}
STATUS = {
    "match": "verified match",
    "drift": "verified drift",
    "unconfirmed": "unverified: exact, fresh Base USDC quote not confirmed",
    "not_supported": "unverified: no authoritative current price source in this check",
    "source_error": "unverified: source unavailable",
    "shape_error": "unverified: unsupported response",
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _get(url):
    req = urllib.request.Request(url, method="GET", headers={
        "User-Agent": "orphograph-price-check/2", "Accept": "application/json",
    })
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=12) as resp:
        if resp.status != 200 or resp.geturl() != url:
            raise ValueError("unexpected final response")
        body = resp.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise ValueError("response too large")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("expected object")
    return data


def fresh(value, now):
    try:
        seen = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return seen.tzinfo is not None and timedelta(0) <= now - seen <= timedelta(days=7)
    except (ValueError, TypeError, AttributeError, OverflowError):
        return False


def _amount(rows, network_key, asset_key, amount_key):
    if not isinstance(rows, list):
        return None
    matches = []
    for offer in rows:
        if not isinstance(offer, dict) or offer.get(network_key) != BASE or offer.get("scheme") != "exact":
            continue
        asset = offer.get(asset_key)
        if not isinstance(asset, str) or asset.lower() != USDC:
            continue
        amt = offer.get(amount_key)
        if not isinstance(amt, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,17})", amt):
            return None
        matches.append(int(amt))
    return matches[0] if len(matches) == 1 else None


def _bazaar_method(resource):
    try:
        return resource["extensions"]["bazaar"]["info"]["input"]["method"]
    except (KeyError, TypeError):
        return None


def bazaar_amount(payload, now):
    items = payload.get("resources")
    if (payload.get("x402Version") != 2 or not isinstance(items, list)
            or type(payload.get("partialResults")) is not bool):
        raise ValueError("unsupported Coinbase search")
    if payload["partialResults"]:
        return None  # An incomplete search can hide another exact row.
    exact = [row for row in items if isinstance(row, dict)
             and row.get("resource") == ROUTE and row.get("type") == "http"
             and row.get("x402Version") == 2 and _bazaar_method(row) == "POST"]
    if len(exact) != 1 or not fresh(exact[0].get("lastUpdated"), now):
        return None
    return _amount(exact[0].get("accepts"), "network", "asset", "amount")


def _slug(data):
    rows, meta = data.get("data"), data.get("meta")
    if not isinstance(rows, list) or not isinstance(meta, dict):
        raise ValueError("unsupported x402 List search")
    if type(meta.get("total_pages")) is not int or meta["total_pages"] > 1:
        return None  # A truncated search may hide ambiguous rows.
    exact = [row for row in rows if isinstance(row, dict)
             and row.get("base_url") in (ORIGIN, ORIGIN + "/")]
    if len(exact) != 1:
        return None
    slug = exact[0].get("slug")
    return slug if isinstance(slug, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", slug) else None


def x402_list_amount(search, read, now):
    slug = _slug(search)
    if slug is None:
        return None
    data = read(X402_INDEX + "/" + slug).get("data")
    if not isinstance(data, dict):
        raise ValueError("unsupported x402 List detail")
    if data.get("slug") != slug or data.get("base_url") not in (ORIGIN, ORIGIN + "/"):
        return None
    endpoints = data.get("endpoints")
    if not isinstance(endpoints, list):
        raise ValueError("unsupported x402 List endpoints")
    exact = [ep for ep in endpoints if isinstance(ep, dict)
             and ep.get("method") == "POST" and ep.get("path") == "/api/anchor/paid"]
    if len(exact) != 1 or exact[0].get("is_active") is not True or not fresh(exact[0].get("last_seen_at"), now):
        return None
    return _amount(exact[0].get("pricing"), "network_caip2", "asset_address", "price")


def expected(catalog):
    cents = catalog["x402_default_cents"]
    if type(cents) is not int or not 1 <= cents <= 10**10:
        raise ValueError("invalid catalog price")
    return cents * 10_000


def observe(read, now, want):
    result = {}
    for label, url in SOURCES.items():
        try:
            data = read(url)
            amount = (bazaar_amount(data, now) if label == "Coinbase Bazaar"
                      else x402_list_amount(data, read, now))
        except (urllib.error.URLError, TimeoutError, OSError):
            result[label] = ("source_error", None)
        except (ValueError, TypeError, AttributeError, RecursionError):
            result[label] = ("shape_error", None)
        else:
            result[label] = (("unconfirmed" if amount is None
                              else "match" if amount == want else "drift"), amount)
    return result


def report(findings, want):
    # Source names and URLs are local constants. Only validated, bounded
    # integers reach Markdown; no provider text, URLs, identifiers or errors.
    lines = ["Price listing check for POST /api/anchor/paid, exact Base USDC.",
             "", f"Configured default: {want:d} USDC atomic units.", ""]
    for label, url in SOURCES.items():
        status, amount = findings[label]
        units = f" ({amount:d} USDC atomic units)" if amount is not None else ""
        lines.append(f"- [{label}]({url}): {STATUS[status]}{units}.")
    for label, url in SKIPPED.items():
        lines.append(f"- [{label}]({url}): {STATUS['not_supported']}.")
    lines += ["", "An unreadable or missing listing does not imply agreement or drift.",
              "ACP figures in the site's price note are historical, not a current quote.",
              "Data: x402-list.com (CC BY 4.0)."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    want = expected(json.loads(CATALOG_PATH.read_text(encoding="utf-8")))
    findings = observe(_get, datetime.now(timezone.utc), want)
    text = report(findings, want)
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return DRIFT_EXIT if any(state == "drift" for state, _ in findings.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
