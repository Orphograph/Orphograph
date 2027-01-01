from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web"


def test_receipts_are_not_equated_to_completed_portable_proofs():
    page = (WEB / "continuity.html").read_text()
    assert "containing a Bitcoin attestation" in page
    assert "trusted view of the Bitcoin chain" in page
    assert "still pending" in page and "save the upgraded proof" in page
    assert "A pending receipt is not Bitcoin confirmation." in page
    assert "jointly ensure" not in page
    assert "A receipt is cryptographic proof" not in page
    assert "2050" not in page
    assert "Every receipt issued by Orphograph is verifiable" not in page
    assert "Existing receipts remain valid and verifiable" not in page
    assert "No action by this office is required for a previously-issued receipt" not in page


def test_continuity_distinguishes_local_comparison_and_previously_saved_files():
    page = (WEB / "continuity.html").read_text()
    assert "previously saved receipt or vault exports" in page
    assert "compares file digests, not Bitcoin confirmations" in page
    assert "creates no contractual undertaking" in page
    assert "retained for a period of at least ninety days" in page


def test_offline_verifier_footer_and_scope_do_not_imply_confirmation():
    page = (WEB / "verify-js.html").read_text()
    footer = page.split("<footer>", 1)[1].split("</footer>", 1)[0]
    assert "not a law firm" in footer and "not legal advice" in footer
    assert "A matching digest is not Bitcoin verification." in footer
    assert "A receipt is cryptographic proof" not in footer
    assert "This page does not verify Bitcoin" in page
    assert "corresponding file or manifest" in page
    assert "trusted view of the Bitcoin chain" in page
    assert 'src="/verify-js.js?v=5"' in page


def test_public_mcp_copy_distinguishes_submission_lineage_and_proof():
    page = (WEB / "mcp.html").read_text()
    assert "at the moment it produced it" not in page
    assert "Reports the order of commitment only" not in page
    assert "does not establish who produced the output or when" in page
    assert "does not establish the order or time of submission" in page
    assert "An independently verified Bitcoin proof can show matching bytes existed by a time." in page
    assert "A pending receipt is not Bitcoin confirmation." in page
    assert "Folder and run anchors also send metadata manifests." in page
