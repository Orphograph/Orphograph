"""Public pages must not present a recorded fingerprint as verified time proof."""
from pathlib import Path

import pytest


WEB = Path(__file__).resolve().parents[1] / "web"


@pytest.mark.parametrize(
    ("filename", "section_marker", "retired_claim"),
    [
        ("index.html", "An empirical notary, nothing more", "records that a file existed"),
        ("pricing.html", "Orphograph is not a law firm", "a receipt is cryptographic proof"),
    ],
)
def test_exact_byte_timing_requires_independent_bitcoin_proof(
    filename, section_marker, retired_claim
):
    """An unconditional service or receipt claim is false for pending proofs."""
    html = (WEB / filename).read_text(encoding="utf-8")
    assert retired_claim not in html
    expected = "An independently verified Bitcoin proof can show that matching bytes existed by a recorded time."
    paragraphs = [line for line in html.splitlines() if expected in line]
    assert paragraphs
    if filename == "index.html":
        assert section_marker not in html
        assert any("proof status" in line and "does not establish authorship" in line for line in paragraphs)
    else:
        assert any(section_marker in line and "A receipt records a fingerprint and its status." in line for line in paragraphs)


@pytest.mark.parametrize(
    ("filename", "required", "limitation"),
    [
        ("index.html", "A completed, independently verified Bitcoin proof can show that matching bytes existed by a recorded time.", "It does not establish authorship, ownership, or the outcome of a dispute."),
        ("experience.html", "a completed, independently verified Bitcoin proof can establish a time bound for matching bytes.", "It does not establish authorship or resolve the dispute on its own."),
    ],
)
def test_timestamp_marketing_does_not_guarantee_dispute_outcome(filename, required, limitation):
    html = (WEB / filename).read_text(encoding="utf-8")
    assert "every dispute reduces" not in html.lower()
    assert "you are always the one who can" not in html.lower()
    assert required in html
    assert limitation in html
