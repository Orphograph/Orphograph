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


def test_roadmap_names_planned_acceptor_and_reconciler():
    page = (ROOT / "web/roadmap.html").read_text(encoding="utf-8")
    assert guard.roadmap_warning(page, date(2026, 12, 17)) is None
    section = page.split("<h2>Planned, not offered</h2>", 1)[1].split("</section>", 1)[0]
    assert "Acceptor" in section and "Reconciler" in section
    assert "are not live" in section
    assert "would not release or refund funds" in section
    assert (
        "This repository does not bind a service to accept.orphograph.com "
        "or reconcile.orphograph.com."
    ) in section
    lowered = section.lower()
    for phrase in ("now available", "is live", "are live", "in production", "open for use"):
        assert phrase not in lowered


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


def test_agent_receipts_landing_links_recipient_to_the_file_verifier():
    import html
    import re

    landing = (ROOT / "web/lp/agent-receipts.html").read_text(encoding="utf-8")
    verifier = (ROOT / "web/verify-js.html").read_text(encoding="utf-8")
    section = landing.split('<h2>If you are the one accepting agent work</h2>', 1)[1].split('<h2>', 1)[0]
    assert 'href="/verify-js">Open the file verifier' in section
    assert 'href="/docs/quickstart">two-file Quickstart example' in section
    assert 'href="/accept">developer acceptance guide' in section
    assert set(re.findall(r'<input id="([^"]+)" type="file"', verifier)) == {
        "filePicker", "receiptPicker",
    }
    faq_script = re.search(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', landing, re.S)
    answers = [item["acceptedAnswer"]["text"] for item in json.loads(faq_script.group(1))["mainEntity"]]
    visible = landing.split('<div class="faq">', 1)[1].split("</div>", 1)[0]
    assert all(answer in html.unescape(re.sub(r"<[^>]+>", "", visible)) for answer in answers)
    assert "A pending receipt does not establish a Bitcoin time bound" in answers[0]
    assert "A mismatch means the file and receipt do not correspond" in answers[2]
    assert "The browser does not verify Bitcoin" in answers[2]
    assert "the log changed" not in landing


def test_run_anchor_docs_disclose_manifest_metadata():
    for path in ("web/docs/agents.html", "web/mcp.html"):
        doc = (ROOT / path).read_text(encoding="utf-8")
        for term in (
            "<code>POST /api/anchor_folder</code>",
            "public numbered step IDs",
            "step and Merkle leaf SHA-256 digests",
            "byte lengths (zero for prehashed steps)",
            "tree format and Merkle root",
            "plus a label if supplied",
            "does not include raw step text",
        ):
            assert term in doc, (path, term)
        assert "only one sha-256 per step" not in doc.lower(), path
        assert "only one fingerprint per step" not in doc.lower(), path


def test_ordinary_anchor_docs_separate_confirmation_and_safe_readback():
    doc = (ROOT / "web/docs/api.html").read_text(encoding="utf-8")
    assert "A receipt can be issued before Bitcoin confirmation." in doc
    assert "An issued receipt alone is not a verified Bitcoin proof." in doc
    assert "check that same receipt later" in doc
    assert "reconcile that attempt before" in doc
    assert "Every receipt verifies against" not in doc
    assert "this exact UTC moment" not in doc
    assert "Retry in a minute; the failed calendars" not in doc
    assert "A receipt asserts existence at a specific UTC moment" not in doc


def test_run_metadata_warning_covers_shipped_local_client_wording():
    guide = (ROOT / "web/docs/agents.html").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for item in ("numbered step IDs", "byte lengths", "zero for prehashed steps",
                 "tree format", "Merkle root", "label if supplied"):
        assert item in guide
    assert 'The 0.1.7 local client may describe this request as sending only' in guide
    assert "Do not use that message as the full list of fields sent." in guide
    assert "Only digests are sent" not in readme
    assert "No raw step text is sent" in readme
    assert "step and leaf digests, byte lengths (zero for prehashed steps)" in readme


def test_webhook_guide_does_not_promise_unemitted_or_retried_events():
    docs = (ROOT / "web/docs/webhooks.html").read_text(encoding="utf-8")
    events = docs.split("<h2>Events currently dispatched</h2>", 1)[1].split("</table>", 1)[0]
    assert "anchor.created" in events and "anchor.btc_pinned" in events
    assert "subscription.renewed" not in events
    assert "<code>subscription.renewed</code> is not currently sent." in docs
    assert "best-effort notifications" in docs
    assert "timeouts and failed responses are not retried" in docs
    assert "Fetch the current receipt" in docs
    assert "Dispatch is at-least-once" not in docs
    assert "anchor and subscription events" not in docs


def test_agent_guide_discloses_folder_and_run_metadata():
    guide = (ROOT / "web/llms.txt").read_text(encoding="utf-8")
    folder, run = guide.split("- Folder anchors:", 1)[1].split("- Local MCP run anchors:", 1)
    run = run.split("\n\n", 1)[0]
    for term in ("relative paths", "file byte lengths", "file and Merkle leaf SHA-256",
                 "tree format and Merkle root", "optional label"):
        assert term in " ".join(folder.split())
    for term in ("public numbered step IDs", "step and Merkle leaf SHA-256",
                 "byte lengths (zero for prehashed steps)", "tree format and Merkle root",
                 "optional label", "not raw step text"):
        assert term in " ".join(run.split())


def test_served_mcp_guide_distinguishes_receipt_match_and_bitcoin_proof(tmp_path):
    with contextmanager(_srv.server_processes)(tmp_path, stub_calendars=True, egress_guard=True) as base:
        status, page, _ = _srv.request(base, "/mcp")
    assert status == 200
    page = page if isinstance(page, str) else page.decode()
    assert "Calendar acceptance is not Bitcoin confirmation." in page
    assert "The match alone does not establish a time bound" in page
    assert "An independently verified Bitcoin proof shows that matching bytes existed by a time." in page
    assert "not a law firm, not a notary, and not a qualified electronic-trust-service provider" in page
    for overclaim in (
        "until the office records a calendar commit",
        "It shows the output existed by the anchor time",
        "A receipt is cryptographic proof that a file existed",
    ):
        assert overclaim not in page
