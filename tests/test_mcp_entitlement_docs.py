from pathlib import Path
import re

PAGE = (Path(__file__).resolve().parents[1] / "web/mcp.html").read_text()

def test_subscription_key_is_not_pack_token():
    assert "any pack credits attached" not in PAGE
    assert "Pack credits require" in PAGE
    assert "X-Pack-Token" in PAGE

def test_vault_is_not_visibility():
    assert "A Vault entry does not make a receipt private" in PAGE
    assert "A subscription key alone does not make an anchor private." in PAGE
    assert re.search(r"do not send <code[^>]*>private: true</code>", PAGE)
