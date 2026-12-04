"""Diff public price listings against server/prices.json.

Read-only. Exit 0 when nothing contradicts the catalog, including when a
listing could not be read. Exit 1 when a parsed price disagrees. The report
names each source as verified, inferred, or unverified and omits addresses.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import price_note  # noqa: E402

CATALOG_PATH = ROOT / "server/prices.json"
UA = "orphograph-price-check/1"
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
DIRECT = re.compile(r"Direct x402 is ([0-9]+\.[0-9]{2}) ([A-Za-z]+)")
ACP_STAMP = re.compile(r"last published ACP price is ([0-9]+\.[0-9]{2}) ([A-Za-z]+)")
ROW = re.compile(r"Direct x402 \|[^|]*\| ([0-9]+\.[0-9]{2}) USDC")
SOURCES = (
    ("PyPI", "https://pypi.org/pypi/orphograph-mcp/json"),
    ("Glama", "https://glama.ai/mcp/servers/Orphograph/Orphograph"),
    ("MCP Registry", "https://registry.modelcontextprotocol.io/v0/servers?search=orphograph&version=latest"),
    ("x402 list", "https://api.cdp.coinbase.com/platform/v2/x402/discovery/search?query=orphograph&limit=20"),
    ("Bazaar", "https://api.cdp.coinbase.com/platform/v2/x402/discovery/search?query=orphograph&limit=20"),
)


def scrub(text: str) -> str:
    return ADDRESS.sub("[address omitted]", text)


def direct_price(catalog: dict) -> str:
    cents = catalog["x402_default_cents"]
    return f"{int(cents) / 100:.2f}"


def judge_text(catalog: dict, text: str) -> dict:
    """Compare prose that uses this repo's generated sentences."""
    asset = str(catalog["acp_last_published"]["asset"])
    want_direct = direct_price(catalog)
    want_acp = str(catalog["acp_last_published"]["bitcoin_timestamp_receipt"])
    direct = DIRECT.search(text) or ROW.search(text)
    acp = ACP_STAMP.search(text)
    if direct is None and acp is None:
        return {"status": "unverified", "drift": False,
                "detail": "no generated direct-x402 or ACP price sentence found"}
    problems = []
    if direct is not None and direct.group(1) != want_direct:
        problems.append(f"direct price {direct.group(1)} != catalog {want_direct}")
    if acp is not None and (acp.group(1) != want_acp or acp.group(2) != asset):
        problems.append(f"ACP timestamp price {acp.group(1)} {acp.group(2)} != catalog {want_acp} {asset}")
    status = "verified" if DIRECT.search(text) or ACP_STAMP.search(text) else "inferred"
    return {"status": status, "drift": bool(problems),
            "detail": "; ".join(problems) or "parsed prices match the catalog"}


def judge_bazaar(catalog: dict, payload: dict) -> dict:
    want = str(int(catalog["x402_default_cents"]) * 10_000)
    found = []
    items = payload.get("resources")
    if items is None:
        items = payload.get("items")
    if not isinstance(items, list):
        return {"status": "unverified", "drift": False, "detail": "discovery answer had no resource list"}
    for item in items:
        if not isinstance(item, dict):
            continue
        for accept in item.get("accepts") or []:
            if not isinstance(accept, dict):
                continue
            if str(accept.get("network", "")).startswith("eip155:") and accept.get("amount") is not None:
                found.append(str(accept.get("amount")))
    if not found:
        return {"status": "unverified", "drift": False,
                "detail": "no Base amount in the discovery answer"}
    bad = sorted({amount for amount in found if amount != want})
    if bad:
        return {"status": "verified", "drift": True,
                "detail": f"Base amount {', '.join(bad)} != catalog atomic {want}"}
    return {"status": "verified", "drift": False, "detail": "Base amount matches the catalog"}


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json, text/html"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read(1_000_000)


def fetch(name: str, url: str) -> dict:
    try:
        raw = _get(url)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return {"name": name, "url": url, "status": "unverified", "drift": False,
                "detail": f"not read ({type(exc).__name__})"}
    if name in {"x402 list", "Bazaar"}:
        try:
            judged = judge_bazaar(json.loads(CATALOG_PATH.read_text(encoding="utf-8")), json.loads(raw))
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            return {"name": name, "url": url, "status": "unverified", "drift": False,
                    "detail": f"not parsed ({type(exc).__name__})"}
    else:
        text = raw.decode("utf-8", "replace")
        if name == "PyPI":
            try:
                text = json.loads(text)["info"].get("description") or ""
            except (json.JSONDecodeError, KeyError, TypeError):
                return {"name": name, "url": url, "status": "unverified", "drift": False,
                        "detail": "PyPI JSON had no description"}
        judged = judge_text(json.loads(CATALOG_PATH.read_text(encoding="utf-8")), text)
    return {"name": name, "url": url, **judged}


def report(findings: list[dict], catalog: dict) -> str:
    lines = [
        "Price listing check against server/prices.json.",
        "",
        scrub(price_note.note(catalog)),
        "",
        "Bitcoin, Base, XRPL, and Ed25519 are not post-quantum.",
        "",
    ]
    for row in findings:
        lines.append(f"- {row['name']}: {row['status']}. {scrub(row['detail'])} ({row['url']})")
    lines.append("")
    lines.append("A drift line is a parsed price that disagrees with the catalog. "
                 "Unverified means the listing was missing or unreadable, not that it matched.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    findings = [fetch(name, url) for name, url in SOURCES]
    text = report(findings, catalog)
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 1 if any(row["drift"] for row in findings) else 0


if __name__ == "__main__":
    raise SystemExit(main())
