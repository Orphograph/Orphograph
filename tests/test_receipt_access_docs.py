"""Receipt documentation must distinguish a shared link from owner access."""
import json
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "web"
GUIDE = (WEB / "docs/api.html").read_text()
PATHS = json.loads((WEB / "openapi.json").read_text())["paths"]


def section(key):
    return GUIDE.split(f'<section class="endpoint" id="{key}">', 1)[1].split("</section>", 1)[0]


@pytest.mark.parametrize("key", ["get-api-receipt", "get-api-verify", "get-api-receipt-summary"])
def test_guide_public_and_private_access(key):
    doc = section(key)
    assert "Public receipts require no sign-in" in doc
    assert "authenticated owner's browser session" in doc
    assert "A 404 response does not distinguish these cases" in doc


def test_privacy_paragraph_does_not_treat_id_as_private_access():
    privacy = GUIDE.split('id="privacy">', 1)[1].split('id="versioning">', 1)[0]
    assert "Anyone with a public receipt ID" in privacy
    assert "Knowing the ID alone does not grant access to a private receipt" in privacy
    assert "world-readable by ID" not in GUIDE


def test_existing_zip_access_guidance_is_preserved():
    assert "None for public receipts; session cookie required for private receipts" in section("get-api-receipt-zip")


@pytest.mark.parametrize("path", ["/api/receipt/{receipt_id}", "/api/verify/{receipt_id}"])
def test_openapi_describes_private_visibility_without_requiring_auth_for_public(path):
    operation = PATHS[path]["get"]
    assert operation["security"] == []
    assert "authenticated owner's browser session" in operation.get("description", "")
    description = operation["responses"]["404"]["description"]
    assert "not accessible to this requester" in description
    assert "does not distinguish these cases" in description
