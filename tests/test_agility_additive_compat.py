"""Pins the compatibility facts that docs/RECEIPT-CRYPTO-AGILITY.md depends on.

Offline, no network. Nothing here changes behaviour; it records what the
CURRENT verifiers do with additive fields, so a future change that breaks the
"old verifier keeps working" promise fails loudly instead of silently.

Facts pinned:
  1. A receipt.json carrying extra, unknown top-level fields (receipt_version,
     hash_alg, digestset, ...) still verifies in the two shipped Python
     verifiers (server/verify_cli.py, web/verify/verify.py).
  2. A co-signature nested INSIDE manifest["signature"] leaves the legacy
     Ed25519 signature valid, because canonical_manifest_bytes drops the whole
     `signature` key.
  3. A co-signature added as a TOP-LEVEL sibling key (what
     docs/QUANTUM_EXPOSURE_AUDIT.md section 10.1 calls `pq_signature`)
     INVALIDATES the legacy Ed25519 signature on current code, because that key
     is not in manifest_signature._POST_ANCHOR_FIELDS. So the sibling design is
     not "strictly additive" until old verifiers are updated; the nested form is.
  4. An unknown manifest `algorithm` or `version` is rejected, not skipped.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))

import manifest_signature as ms  # noqa: E402
import merkle  # noqa: E402

SAMPLE = ROOT / "web" / "sample"
VERIFIERS = [ROOT / "server" / "verify_cli.py", ROOT / "web" / "verify" / "verify.py"]


def _run(verifier: Path, receipt: Path, file: Path) -> tuple[int, str]:
    p = subprocess.run([sys.executable, str(verifier), str(receipt), "--file", str(file)],
                       capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


@pytest.mark.parametrize("verifier", VERIFIERS, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_unknown_additive_receipt_fields_do_not_break_the_verifier(tmp_path, verifier):
    if not (SAMPLE / "receipt.json").exists():
        pytest.skip("sample receipt not present")
    work = tmp_path / "sample"
    shutil.copytree(SAMPLE, work)
    rec = json.loads((work / "receipt.json").read_text())
    rec.update({
        "receipt_version": 2,
        "hash_alg": "sha256",
        "digestset": {"kind": "orphograph-digestset-v1", "sha3_256": "e" * 64},
        "some_future_field": {"nested": [1, 2, 3]},
    })
    (work / "receipt.json").write_text(json.dumps(rec))
    code, out = _run(verifier, work / "receipt.json", work / "sample.txt")
    assert code == 0, out
    assert "file matches:   YES" in out


def _manifest() -> dict:
    return {
        "algorithm": merkle.ALGORITHM,
        "version": merkle.VERSION,
        "root_hex": "a" * 64,
        "leaves": [{"path": "doc.txt", "file_sha256_hex": "b" * 64,
                    "leaf_hex": "c" * 64, "size_bytes": 12}],
    }


def test_cosignature_nested_in_signature_block_keeps_legacy_signature_valid():
    signed = ms.sign_manifest(_manifest(), os.urandom(32))
    signed["signature"]["pq"] = {"alg": "SLH-DSA-SHA2-128s", "signature_b64": "AAAA", "pk_b64": "AAAA"}
    signed["signature"]["future_key"] = 1
    ok, reason = ms.verify_manifest_signature(signed)
    assert ok, reason


def test_cosignature_as_top_level_sibling_breaks_legacy_signature_today():
    """Documents a design hazard; flip this assertion only together with a
    verifier release that adds the new key to _POST_ANCHOR_FIELDS."""
    signed = ms.sign_manifest(_manifest(), os.urandom(32))
    assert ms.verify_manifest_signature(signed)[0]
    signed["pq_signature"] = {"alg": "SLH-DSA-SHA2-128s", "signature_b64": "AAAA"}
    ok, _ = ms.verify_manifest_signature(signed)
    assert ok is False
    assert "pq_signature" not in ms._POST_ANCHOR_FIELDS


@pytest.mark.parametrize("field,value", [("algorithm", "orphograph-merkle-v2-sha512"), ("version", 2)])
def test_unknown_merkle_scheme_is_rejected_not_skipped(field, value):
    m = _manifest()
    m[field] = value
    with pytest.raises(ValueError):
        merkle.MerkleTree.from_manifest(m)
