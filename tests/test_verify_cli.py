from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
VERIFY_CLI = REPO_ROOT / "server" / "verify_cli.py"
SAMPLE_DIR = REPO_ROOT / "web" / "sample"


def _run(*args: str) -> tuple[int, str]:
    """Run verify_cli.py and return (exit_code, stdout)."""
    cmd = [sys.executable, str(VERIFY_CLI), *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode, proc.stdout + proc.stderr


def test_sample_receipt_validates_clean():
    receipt = SAMPLE_DIR / "receipt.json"
    sample = SAMPLE_DIR / "sample.txt"
    if not receipt.exists() or not sample.exists():
        pytest.skip("sample receipt not present in web/sample/")
    code, out = _run(str(receipt), "--file", str(sample))
    assert code == 0, out
    assert "file matches:   YES" in out


def test_missing_receipt_exits_2(tmp_path):
    code, out = _run(str(tmp_path / "does-not-exist.json"))
    assert code == 2


def test_file_mismatch_exits_3(tmp_path):
    receipt = SAMPLE_DIR / "receipt.json"
    if not receipt.exists():
        pytest.skip("sample receipt not present in web/sample/")
    wrong = tmp_path / "wrong.txt"
    wrong.write_text("definitely not the sample contents")
    code, out = _run(str(receipt), "--file", str(wrong))
    assert code == 3, out
    assert "file matches:   NO" in out


def test_tampered_ots_exits_4(tmp_path):
    receipt = SAMPLE_DIR / "receipt.json"
    if not receipt.exists():
        pytest.skip("sample receipt not present in web/sample/")
    fake = tmp_path / "receipt-dir"
    fake.mkdir()
    record = json.loads(receipt.read_text())
    (fake / "receipt.json").write_text(json.dumps(record))
    for ots in SAMPLE_DIR.glob("*.ots"):
        target = fake / ots.name
        data = ots.read_bytes()
        # zero out the embedded hash bytes to force a magic+hash mismatch
        target.write_bytes(data[:50] + b"\x00" * 32 + data[82:])
    code, out = _run(str(fake / "receipt.json"))
    assert code == 4, out


def test_empty_bundle_fails_instead_of_vacuous_pass(tmp_path):
    # Regression: with zero .ots files the validation loop never ran, `bad`
    # stayed 0, and an empty bundle printed "all receipts valid" with exit 0.
    # A bundle with nothing to verify must fail loudly.
    bundle = tmp_path / "empty-bundle"
    bundle.mkdir()
    (bundle / "receipt.json").write_text(json.dumps({
        "receipt_id": "EMPTY00000000000",
        "created_at": "2026-08-03T00:00:00+00:00",
        "hash_hex": "ab" * 32,
    }))
    code, out = _run(str(bundle / "receipt.json"))
    assert code == 4, out
    assert "proves nothing" in out
    assert "all receipts valid" not in out


@pytest.fixture
def receipt_fixture(tmp_path):
    # Independent of web/sample, so the new cases never skip.
    import hashlib

    import ots_timestamp

    data = b"independently reproducible buyer receipt fixture\n"
    original = tmp_path / "output.bin"
    original.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    record = {"hash_hex": sha.upper(), "receipt_id": "receipt-fixture",
              "created_at": "2026-11-24T00:00:00Z",
              "sha512_hex": hashlib.sha512(data).hexdigest().upper()}
    proof = tmp_path / "alice.ots"
    proof.write_bytes(ots_timestamp.OTS_HEADER_MAGIC + b"\x01\x08" + bytes.fromhex(sha))
    return tmp_path / "receipt.json", original, record


@pytest.mark.parametrize("body", [b"{not JSON", b"[]", b"null", b"", b"\xff", b"[" * 3000])
def test_corrupt_receipt_document_exits_2(tmp_path, body):
    receipt = tmp_path / "receipt.json"
    receipt.write_bytes(body)
    code, out = _run(str(receipt))
    assert code == 2 and "corrupt receipt:" in out and "Traceback" not in out


@pytest.mark.parametrize("field,value", [
    ("hash_hex", "ab" * 31), ("hash_hex", "zz" * 32), ("hash_hex", 1),
    ("hash_hex", None), ("receipt_id", ""), ("created_at", 1),
    ("sha512_hex", "zz" * 64),
])
def test_corrupt_receipt_field_exits_2(receipt_fixture, field, value):
    receipt, original, record = receipt_fixture
    record[field] = value
    receipt.write_text(json.dumps(record))
    code, out = _run(str(receipt), "--file", str(original))
    assert code == 2 and "corrupt receipt:" in out and field in out and "Traceback" not in out


def test_case_normalization_preserves_exact_bytes_check(receipt_fixture):
    receipt, original, record = receipt_fixture
    receipt.write_text(json.dumps(record))
    code, out = _run(str(receipt), "--file", str(original))
    assert code == 0 and "file matches:   YES" in out and "sha-512 match:   YES" in out
    data = original.read_bytes()
    original.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    code, out = _run(str(receipt), "--file", str(original))
    assert code == 3 and "file matches:   NO" in out
