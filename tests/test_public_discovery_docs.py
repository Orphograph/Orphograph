from contextlib import contextmanager
import importlib.util
import json
from datetime import date
from pathlib import Path

import _srv

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "check_public_discovery_docs", ROOT / "tools/check_public_discovery_docs.py"
)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def test_paid_reference_matches_openapi():
    doc = (ROOT / "web/docs/api.html").read_text(encoding="utf-8")
    contract = json.loads((ROOT / "web/openapi.json").read_text(encoding="utf-8"))
    assert guard.render(doc, contract) == doc
    contract["paths"][guard.PAID]["post"]["description"] = "<new contract>"
    assert "&lt;new contract&gt;" in guard.render(doc, contract)
    assert guard.render(doc, contract) != doc


def test_roadmap_warning_threshold_and_invalid_dates():
    review = "<!-- roadmap-reviewed: 2026-12-03 -->"
    assert guard.roadmap_warning(review, date(2027, 1, 2)) is None
    assert "31 days" in guard.roadmap_warning(review, date(2027, 1, 3))
    assert "future" in guard.roadmap_warning(review, date(2026, 12, 2))
    assert "invalid" in guard.roadmap_warning("", date(2026, 12, 3))


PUBLIC_ROUTES = (
    "/api/config",
    "/api/health",
    "/.well-known/x402",
    "/llms.txt",
    "/api/anchor/paid",
)


def test_ci_fails_closed_when_a_public_route_is_undocumented():
    doc = (ROOT / "web/docs/api.html").read_text(encoding="utf-8")
    spec = json.loads((ROOT / "web/openapi.json").read_text(encoding="utf-8"))
    workflow = (ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8")
    assert "python3 tools/check_public_discovery_docs.py" in workflow
    missing = []
    for path in spec["paths"]:
        needle = path.split("{", 1)[0]
        if needle not in doc and path not in doc:
            missing.append(path)
    for path in PUBLIC_ROUTES:
        if path not in doc:
            missing.append(path)
    assert missing == []
    assert "POST /api/anchor/paid" in doc


def test_static_and_served_robots_share_narrow_public_exceptions(tmp_path):
    with contextmanager(_srv.server_processes)(tmp_path, stub_calendars=True, egress_guard=True) as base:
        status, body, _ = _srv.request(base, "/robots.txt")
        assert status == 200
    live = body if isinstance(body, str) else body.decode()
    static = (ROOT / "web/robots.txt").read_text(encoding="utf-8")
    expected = {"Allow: /", "Allow: /api/config$", "Allow: /api/health$",
                "Allow: /.well-known/x402$", "Allow: /llms.txt$"}
    for policy in (live, static):
        assert {line for line in policy.splitlines() if line.startswith("Allow:")} == expected
        assert {"Disallow: /api/", "Disallow: /a/", "Disallow: /r/"} <= set(policy.splitlines())


def test_agent_file_delivery_example_matches_paid_catalog():
    import re
    import x402

    guide = (ROOT / "web/llms.txt").read_text(encoding="utf-8")
    route = "https://orphograph.com/api/anchor/paid"
    section = guide.split("- POST " + route, 1)[1].split("\n- ", 1)[0]
    example = json.loads(re.search(r"Send JSON (\{[^\n]+?\})", section).group(1))
    catalog = x402.build_paid_anchor_discovery(route, available=True)["resources"][0]
    assert catalog["method"] == "POST"
    schema = catalog["inputSchema"]
    assert set(example) == set(schema["required"]) == {"hash_hex"}
    assert schema["properties"]["hash_hex"]["pattern"] == "^[0-9a-f]{64}$"
    assert example["hash_hex"] == "<64 lowercase hex characters>"
    outputs = re.search(r"returned (\w+) and (\w+)\.", section).groups()
    assert set(outputs) == {"receipt_id", "verify_url"} <= set(catalog["outputSchema"]["required"])
    assert "A fresh receipt is pending" in guide
    assert "The Bitcoin time bound requires a confirmed proof" in guide
