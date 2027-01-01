"""The photo provenance guide must not guarantee confirmation or storage."""
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "web/blog/prove-photo-existed-before-ai.html").read_text()


def test_anchor_paths_do_not_guarantee_same_block_or_confirmation():
    assert "the same OpenTimestamps proofs land in the same Bitcoin blocks" not in PAGE
    assert "Different calendars or submissions can produce proofs for different blocks." in PAGE
    assert "A pending proof may never upgrade." in PAGE


def test_hosted_example_explains_what_reader_keeps():
    assert "three anchors per 24 hours, permanent" not in PAGE
    assert "Keep the exact original photo and its receipt bundle." in PAGE
    assert "If a proof upgrades, save the upgraded proof for independent verification." in PAGE
