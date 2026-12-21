from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LANDING = (ROOT / "web/verify/index.html").read_text()
GUIDE = (ROOT / "web/docs/verify.html").read_text()


def test_landing_names_local_checks_only():
    assert "header and embedded digest" in LANDING
    assert "does not check the full proof or Bitcoin" in LANDING
    assert "Local checks passed; no Bitcoin verdict" in LANDING
    assert "Both run" not in LANDING


def test_current_instructions_distinguish_unresolved_from_mismatch():
    assert "does not explain why" in GUIDE
    assert "Bitcoin Core node" in GUIDE
    assert "neither means the bytes were altered" in GUIDE


def test_historical_bundle_points_to_current_instructions():
    assert "historical v0.1 bundle" in LANDING
    assert '<a href="/docs/verify">independent verification guide</a>' in LANDING
    assert 'href="/verify/orphograph-verify-0.1.tar.gz"' in LANDING
    assert "historical v0.1 README" in LANDING
    assert "use the current verification guide above" in LANDING
