"""Keep the public iOS guide aligned with the single-anchor response contract."""
import html
import json
import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web"
PAGE = (WEB / "ios.html").read_text()
TEXT = html.unescape(re.sub(r"<[^>]*>", "", PAGE))
API = json.loads((WEB / "openapi.json").read_text())
ANCHOR = API["paths"]["/api/anchor"]["post"]


def test_pack_and_standing_order_use_distinct_credentials():
    headers = {item["name"]: item["description"] for item in ANCHOR["parameters"]}
    assert "consumes one credit" in headers["X-Pack-Token"]
    assert "active Standing Order" in headers["X-Orpho-Api-Key"]
    assert "Pack claim code in X-Pack-Token" in TEXT
    assert "subscription API key in X-Orpho-Api-Key" in TEXT
    assert "without restriction" not in TEXT


def test_private_is_an_explicit_boolean_in_the_example():
    schema = API["components"]["schemas"]["AnchorRequest"]["properties"]
    assert schema["private"]["type"] == "boolean"
    public, private = [json.loads(html.unescape(example)) for example in
                       re.findall(r"<code>(\{ &quot;.*?\}|\{ \"hash_hex\".*?\})</code>", PAGE)]
    assert set(public) == {"hash_hex"}
    assert private == {**public, "private": True}
    assert private["private"] is True
    assert "does not make a receipt private by itself" in TEXT
    assert "Never retry with the flag removed or changed to false." in TEXT


def test_link_display_requires_receipt_success_and_correct_visibility():
    assert "only on success with both receipt_id and receipt_url present" in TEXT
    assert "The POST response does not report receipt visibility." in TEXT
    assert "check the receipt in your Vault while signed in as its owner" in TEXT
    assert "including 402 or 429" in TEXT
    assert "timeout leaves the outcome unknown" in TEXT
    assert "do not automatically submit again" in TEXT


def test_receipt_is_not_bitcoin_confirmation():
    assert "calendar acceptances and can be zero" in TEXT
    assert "does not mean a Bitcoin proof has been confirmed" in TEXT
    assert "a pending proof may never confirm" in TEXT
    assert "anchors any file" not in PAGE
