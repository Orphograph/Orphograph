"""Keep the sample, certificate status and time-proof prerequisites distinct."""
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "web" / "dataset-provenance.html"


def test_dataset_time_bound_requires_separate_confirmation():
    text = PAGE.read_text()
    assert "A fingerprint alone establishes neither a date nor an author." in text
    assert "A pending receipt does not establish a Bitcoin time bound." in text
    assert "An independently verified OpenTimestamps proof establishes" in text
    assert "A fingerprint binds a file to a date" not in text
    assert "A receipt records that bytes existed at a moment" not in text


def test_dataset_metadata_and_checkout_avoid_unconditional_bitcoin_language():
    text = PAGE.read_text()
    title = "Dataset commitments and timestamp verification"
    assert text.count(title) == 4
    assert 'name="description"' in text and "verify a Bitcoin time bound separately" in text
    assert 'property="og:description"' in text and "after independently verifying the Bitcoin proof" in text
    assert "Dataset provenance, anchored to Bitcoin" not in text
    assert "A successful CLI exit or receipt is not Bitcoin confirmation." in text


def test_dataset_copy_preserves_online_metadata_and_offline_scope():
    text = PAGE.read_text()
    assert "literal relative paths, digests, sizes, and the root" in text
    assert "<code>--offline</code> writes an unanchored certificate and manifest" in text
    assert "dataset file bytes" in text
    assert "not an approval or deployment record" in text
