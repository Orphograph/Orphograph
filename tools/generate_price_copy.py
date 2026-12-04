"""Generate published price copy; never changes a live offer or checkout."""
import argparse
from decimal import Decimal
import html
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import price_note  # noqa: E402


def replace(doc, key, content):
    start, end = (f"<!-- {key}:{side} -->" for side in ("start", "end"))
    pattern = re.escape(start) + ".*?" + re.escape(end)
    rendered, count = re.subn(pattern, lambda _: start + content + end, doc, flags=re.S)
    if count != 1:
        raise ValueError(f"{key}: expected exactly one generated block")
    return rendered


def generate(catalog, readme, docs, root_readme):
    c = catalog["card_defaults"]
    a = catalog["acp_last_published"]
    price = Decimal(catalog["x402_default_cents"]) / 100
    explanation = price_note.note(catalog)
    table = f"""
| Tier | Cap | Price |
|---|---|---|
| Free | 3 anchors / 24h | $0 |
| Writer Pack | {c['PACK_CREDIT_COUNT']} anchors | ${c['PACK_PRICE_USD']} one-time |
| Pack of Two Hundred | {c['PACK50_CREDIT_COUNT']} anchors | ${c['PACK50_PRICE_USD']} one-time |
| Standing Order | Active monthly subscription | ${c['PERSONAL_MONTHLY_USD']} / month |
| Direct x402 | One public commitment per paid call | {price:.2f} USDC on Base by default |

{explanation}

"""
    readme = replace(readme, "package-prices", table)
    for key, offer in (("acp-timestamp", "bitcoin_timestamp_receipt"), ("acp-verify", "verify_receipt")):
        docs = replace(docs, key, f"Last published price {html.escape(a[offer])} {html.escape(a['asset'])}.")
    docs = replace(docs, "price-note", html.escape(explanation))
    root_readme = replace(root_readme, "price-note", "\n" + explanation + "\n")
    return readme, docs, root_readme


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    catalog = json.loads((ROOT / "server/prices.json").read_text(encoding="utf-8"))
    paths = [ROOT / "mcp/README.md", ROOT / "web/docs/agents.html", ROOT / "README.md"]
    original = [path.read_text(encoding="utf-8") for path in paths]
    rendered = generate(catalog, *original)
    if list(rendered) == original:
        return 0
    if not args.write:
        print("Price copy drifted. Run python3 tools/generate_price_copy.py --write")
        return 1
    for path, value in zip(paths, rendered):
        path.write_text(value, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
