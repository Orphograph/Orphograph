"""The live homepage must distinguish integrity from availability."""
from pathlib import Path

HOME = (Path(__file__).resolve().parents[1] / "web/index.html").read_text(encoding="utf-8")

def test_receipt_claim_does_not_promise_an_immutable_record():
    assert "A receipt cannot." not in HOME
    assert "once the proof completes" in HOME
    assert "compare a fresh fingerprint" in HOME

def test_bitcoin_role_does_not_promise_permanence():
    assert "provides permanence" not in HOME
    assert "records the proof commitment" in HOME

def test_independent_verification_requires_retained_material():
    assert "The evidence does not." not in HOME
    assert "Keep your original file and completed proof." in HOME
    assert "against Bitcoin data without relying on Orphograph" in HOME
