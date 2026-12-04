"""Render or check the public paid-route summary and flag a stale roadmap."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from html import escape
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
PAID = "/api/anchor/paid"
MARKER = re.compile(r"<!-- paid-route:start -->.*?<!-- paid-route:end -->", re.S)


def render(doc: str, spec: dict) -> str:
    if len(MARKER.findall(doc)) != 1:
        raise ValueError("expected one managed paid-route section")
    operations = spec["paths"][PAID]
    lines = ["<!-- paid-route:start -->"]
    for method in ("get", "post"):
        operation = operations[method]
        if "402" not in operation["responses"]:
            raise ValueError(f"{method.upper()} lost the documented payment quote")
        lines.append(
            f"<p><code>{method.upper()} {PAID}</code>: "
            f"{escape(operation['description'])}</p>"
        )
    lines.append("<!-- paid-route:end -->")
    return MARKER.sub(lambda _: "\n".join(lines), doc)


def roadmap_warning(doc: str, today: date) -> str | None:
    reviews = re.findall(r"<!-- roadmap-reviewed: (\d{4}-\d{2}-\d{2}) -->", doc)
    try:
        if len(reviews) != 1:
            raise ValueError("expected one review date")
        age = (today - date.fromisoformat(reviews[0])).days
    except ValueError:
        return "Roadmap review date is missing, ambiguous or invalid."
    if age < 0:
        return "Roadmap review date is in the future."
    if age > 30:
        return f"Roadmap has not been reviewed in {age} days."
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    path = ROOT / "web/docs/api.html"
    doc = path.read_text(encoding="utf-8")
    result = render(doc, json.loads((ROOT / "web/openapi.json").read_text(encoding="utf-8")))
    if result != doc:
        if not args.write:
            print("Paid-route docs drifted. Run python3 tools/check_public_discovery_docs.py --write")
            return 1
        path.write_text(result, encoding="utf-8")
    if warning := roadmap_warning(
        (ROOT / "web/roadmap.html").read_text(encoding="utf-8"),
        datetime.now(timezone.utc).date(),
    ):
        print(f"::warning file=web/roadmap.html::{warning}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
