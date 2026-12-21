from pathlib import Path
from html.parser import HTMLParser

import pytest

WEB = Path(__file__).resolve().parents[1] / "web/docs"


class Footer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.inside = False
        self.text = []
    def handle_starttag(self, tag, attrs):
        if tag == "footer":
            self.inside = True
    def handle_endtag(self, tag):
        if tag == "footer":
            self.inside = False
    def handle_data(self, text):
        if self.inside:
            self.text.append(text)


@pytest.mark.parametrize("name", ["api.html", "agents.html"])
def test_developer_guide_footer_does_not_turn_pending_receipt_into_proof(name):
    foot = Footer()
    foot.feed((WEB / name).read_text())
    text = " ".join(" ".join(foot.text).split())
    assert "not a law firm, not a notary, and not a qualified electronic-trust-service provider" in text
    assert "A pending receipt is not a verified Bitcoin proof." in text
    assert "matching bytes existed by the time the proof establishes" in text
    assert "not legal advice" in text
    assert "a receipt is cryptographic proof" not in text


def test_agent_guide_distinguishes_proof_structure_from_chain_verification():
    text = (WEB / "agents.html").read_text()
    assert "A receipt cannot:" not in text
    assert "Checking a proof file’s structure offline does not verify the Bitcoin anchor." in text
    assert "verify against Bitcoin chain data" in text
    assert 'href="/docs/verify"' in text
