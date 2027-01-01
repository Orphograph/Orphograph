"""Matching bytes and Bitcoin timestamp verification are different claims."""
import json
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web"


def test_check_page_explains_match_scope():
    html = (WEB / "check.html").read_text()
    assert "This check does not verify a Bitcoin timestamp" in html
    assert "This exact output existed by the time it was anchored" not in html


def test_check_result_labels_received_timestamps_as_reported():
    js = (WEB / "check.js").read_text()
    assert "Recorded by the office" in js
    assert "Office-reported Bitcoin status" in js
    assert "Not independently verified here" in js
    assert "In a Bitcoin block" not in js


def test_output_api_docs_explain_what_a_digest_match_cannot_prove():
    html = (WEB / "docs/api.html").read_text()
    block = html.split("GET /api/verify_output/&lt;id&gt;</code> takes", 1)[1].split("</p>", 1)[0]
    assert "This endpoint does not verify Bitcoin confirmation" in block
    assert "receipt creation time" in block


def test_openapi_separates_record_time_from_independent_proof():
    doc = json.loads((WEB / "openapi.json").read_text())
    op = doc["paths"]["/api/verify_output/{receipt_id}"]["get"]["description"]
    fields = doc["components"]["schemas"]["VerifyOutputResponse"]["properties"]
    assert "does not verify Bitcoin confirmation or time of existence" in op
    assert "Shows this exact output existed" not in op
    assert "receipt creation time" in fields["anchored_at_utc"]["description"]
    assert "not the block timestamp" in fields["btc_pinned_at_utc"]["description"]
