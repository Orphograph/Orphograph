#!/usr/bin/env python3
"""receipt_export.py — export receipts as ZIP bundles.

Public API:
    export_zip(receipt_id: str) -> bytes | None
        Returns ZIP file bytes containing receipt.json + 5 .ots files,
        or None if receipt not found or export failed.
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import zipfile
from contextlib import contextmanager
from pathlib import Path

try:
    from engine import _open_contained_dir, _read_regular_at
except ImportError:  # package-style caller
    from server.engine import _open_contained_dir, _read_regular_at

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("ORPHO_DATA_DIR", str(ROOT / "data") if (ROOT / "data").is_dir() else str(ROOT)))
RECEIPTS_DIR = Path(os.environ.get("ORPHO_RECEIPTS_DIR", str(DATA_DIR / "receipts")))

# Sentinel return value distinguishing "receipt does not exist on disk"
# from "receipt exists but we could not read/serve it". Callers translate
# the latter into a 500 so the customer sees an actionable error instead
# of a misleading 404 — paying subscribers trying to download their vault
# deserve to know the difference.
NOT_FOUND = "not_found"
BROKEN = "broken"

# receipt.json holds proof data AND operational fields: `notify_email` (where
# upgrade notices go), `owner_id` (an HMAC of the owner's email), a `source`
# tag that can carry the same HMAC ("sub:<id>") or a key/code prefix, and the
# upgrade worker's bookkeeping. The JSON route answers from an ALLOW-list
# (engine.verify_receipt); the /summary and .zip exports spread the raw file,
# so a public receipt served the buyer's email address to anyone (found
# 2026-09-23: 23 public receipts in production carried one). Public exports
# are now an allow-list too: a field added to receipt.json later stays out of
# them until someone decides it is proof data.
EXPORT_FIELDS = frozenset({
    # identity and the anchored digests
    "receipt_id", "created_at", "hash_hex", "sha512_hex", "client_label",
    # what the anchor carried
    "attestation", "c2pa_manifest_hash", "metadata", "zk_provenance",
    "hardware_attestation", "lineage",
    # the calendar/Bitcoin evidence and its public status
    "calendars_ok", "calendars_total", "successes", "failures",
    "status", "btc_pinned_at", "pinned_count", "pinned_total",
    # folder receipts
    "kind", "leaf_count", "merkle_algorithm", "paths_public",
    "private",
    # The office's signature over (client_label, hash_hex) on its weekly
    # Standing Record anchors. Shipped so anyone can check it against the
    # public key pinned in server/standing_record.py without trusting the
    # page. It carries nothing personal, and copying it gains nothing: the
    # page shows each signed statement once, at its earliest receipt.
    "office_signature",
})
# `source` is renewal CORE (renewal.CORE_ALWAYS): an offline renewal check
# re-hashes it, so a bundle whose receipt carries renewal records must ship
# it. Otherwise it stays out: "sub:<id>" links every receipt one subscriber
# made, "api:"/"pack:" leak a key or claim-code prefix.
SOURCE_FIELD = "source"
_NEVER_EXPORTED = frozenset({"notify_email"})


def public_receipt_view(data: dict, *, owner_view: bool, keep_source: bool = False) -> dict:
    """receipt.json as an export may show it.

    The owner's view of a PRIVATE receipt is the whole record minus
    `notify_email`. Everyone else gets EXPORT_FIELDS only, plus `source` when
    `keep_source` (the bundle carries renewal records that re-hash it)."""
    if owner_view and data.get("private"):
        return {k: v for k, v in data.items() if k not in _NEVER_EXPORTED}
    out = {k: data[k] for k in EXPORT_FIELDS if k in data}
    if keep_source and SOURCE_FIELD in data:
        out[SOURCE_FIELD] = data[SOURCE_FIELD]
    return out


@contextmanager
def _export_dir(receipt_id: str):
    """Borrow the configured store fd and open the receipt without following links.

    The root may be a configured mount/symlink, just as the verifier permits.
    All children are opened relative to descriptors, never re-resolved by path.
    """
    if not isinstance(receipt_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", receipt_id):
        yield None
        return
    try:
        root_fd = os.open(RECEIPTS_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        yield None
        return
    try:
        try:
            receipt_fd = _open_contained_dir(root_fd, receipt_id)
        except OSError:
            yield None
            return
        try:
            yield receipt_fd
        finally:
            os.close(receipt_fd)
    finally:
        os.close(root_fd)


def _json_record(raw: bytes) -> dict:
    record = json.loads(raw)
    if type(record) is not dict:
        raise ValueError("receipt or manifest must be a JSON object")
    return record


def _identity_matches(data: dict, expected: dict | None, receipt_id: str, owner_view: bool) -> bool:
    """Revalidate the already-authorized identity on the actual export record.

    The route's prior verifier read does not authorize a different record if
    the directory or receipt.json was replaced between the gate and export.
    Do not compare evolving proof status or renewal fields.
    """
    if expected is None:
        return True  # trusted local callers; HTTP always supplies the gate record
    return (expected.get("receipt_id") == receipt_id
            and data.get("receipt_id", receipt_id) == receipt_id
            and data.get("hash_hex") == expected.get("hash_hex")
            and data.get("created_at") == expected.get("created_at")
            and data.get("private", False) is owner_view
            and expected.get("private", False) is owner_view
            and (not owner_view or data.get("owner_id") == expected.get("owner_id")))


def _names_at(fd: int, suffix: str) -> list[str]:
    # Like engine's verifier, scandir borrows the descriptor. Opening each
    # name via the existing regular-file helper rejects symlinks and FIFOs.
    with os.scandir(fd) as entries:
        return sorted(e.name for e in entries if e.name.endswith(suffix))


def _renewal_members(fd: int) -> list[tuple[str, bytes]]:
    try:
        renewal_fd = _open_contained_dir(fd, "renewal")
    except FileNotFoundError:
        return []
    try:
        return [(name, _read_regular_at(renewal_fd, name))
                for name in _names_at(renewal_fd, ".json")]
    finally:
        os.close(renewal_fd)


# A folder manifest's own schema (merkle.MerkleTree.manifest() plus the two
# keys the anchor route adds and the lineage hint). /api/anchor_folder used to
# persist the whole request body as manifest.json, so request fields could sit
# in it; both the stored copy and every export are projected to these.
MANIFEST_FIELDS = frozenset({"algorithm", "version", "root_hex", "leaves",
                             "scope", "receipt_id", "kind", "parent", "signature"})
LEAF_FIELDS = ("path", "file_sha256_hex", "leaf_hex", "size_bytes")
# The reserved lineage leaf (engine.RESERVED_PARENT_PATH) is structure, not a
# customer's file: redacting it would break every offline lineage walk.
RESERVED_PARENT_PATH = ".orphograph/parent"

PATHS_REDACTION_REASON = (
    "Leaf paths are visible only to the receipt owner. Each "
    "file's SHA-256 digest and size remain public, so anyone "
    "holding a candidate file can confirm its membership; only "
    "the human-readable paths are withheld. Inclusion proofs "
    "remain available to anyone who already knows the path of "
    "the file they wish to prove. This projected manifest cannot reproduce a "
    "renewal commitment to the original manifest bytes."
)


def manifest_view(manifest: dict, *, redact_paths: bool) -> dict:
    """A folder manifest projected to its own schema; with `redact_paths`,
    every customer path withheld (index, leaf hash, file digest and size stay;
    the reserved lineage leaf keeps its path). The one implementation the
    anchor route, the folder verify route and the .zip all use."""
    out = {k: manifest[k] for k in MANIFEST_FIELDS if k in manifest and k != "leaves"}
    leaves = []
    for i, leaf in enumerate(manifest.get("leaves", []) or []):
        leaf = leaf if isinstance(leaf, dict) else {}
        view = {k: leaf.get(k) for k in LEAF_FIELDS if k in leaf}
        if redact_paths:
            path = leaf.get("path")
            keep = path == RESERVED_PARENT_PATH
            view = {"index": i, **{k: v for k, v in view.items() if keep or k != "path"}}
        leaves.append(view)
    out["leaves"] = leaves
    if redact_paths:
        out["paths_redacted"] = True
        out["paths_redaction_reason"] = PATHS_REDACTION_REASON
    if "signature" in manifest:
        # Signature bytes bind the complete pre-anchor manifest, including paths.
        # Never present a signature as usable over a changed projection.
        signed_keys = set(manifest) - {"signature", "receipt_id", "kind"}
        projected_keys = set(out) - {"signature", "receipt_id", "kind"}
        unchanged = signed_keys == projected_keys and all(
            manifest[k] == out[k] for k in signed_keys)
        sig = manifest["signature"]
        if unchanged and isinstance(sig, dict):
            out["signature"] = {k: sig[k] for k in
                                ("alg", "curve", "kid", "signature_b64") if k in sig}
        else:
            out.pop("signature", None)
            out["signature_unavailable_reason"] = "Manifest projection changed signed fields; obtain the original owner manifest to verify its signature."
    return out


def redact_manifest_paths(manifest: dict) -> dict:
    return manifest_view(manifest, redact_paths=True)


def export_zip(receipt_id: str, *, owner_view: bool = False,
               expected_identity: dict | None = None) -> tuple[bytes | None, str | None]:
    """Export a receipt and its available local proof files, without following links.

    Return (zip_bytes, None), (None, NOT_FOUND), or (None, BROKEN). No partial
    bundle is returned if an existing member is unreadable or non-regular.
    """
    with _export_dir(receipt_id) as receipt_fd:
        if receipt_fd is None:
            return None, NOT_FOUND
        try:
            try:
                raw = _read_regular_at(receipt_fd, "receipt.json")
            except FileNotFoundError:
                return None, NOT_FOUND
            data = _json_record(raw)
            if not _identity_matches(data, expected_identity, receipt_id, owner_view):
                return None, NOT_FOUND
            renewals = _renewal_members(receipt_fd)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                view = public_receipt_view(data, owner_view=owner_view, keep_source=bool(renewals))
                zf.writestr("receipt.json", json.dumps(view, indent=2))
                # Parse and preserve the SAME manifest bytes. A second read
                # could otherwise export a revision different from the projection.
                try:
                    manifest_raw = _read_regular_at(receipt_fd, "manifest.json")
                except FileNotFoundError:
                    manifest_raw = None
                if manifest_raw is not None:
                    manifest = _json_record(manifest_raw)
                    redact = not (owner_view or data.get("paths_public"))
                    projected = manifest_view(manifest, redact_paths=redact)
                    payload = (manifest_raw if projected == manifest else
                               json.dumps(projected, indent=2).encode("utf-8"))
                    zf.writestr("manifest.json", payload)
                for name in _names_at(receipt_fd, ".ots"):
                    zf.writestr(name, _read_regular_at(receipt_fd, name))
                for name, raw_renewal in renewals:
                    zf.writestr(f"renewal/{name}", raw_renewal)
            return buf.getvalue(), None
        except (OSError, zipfile.BadZipFile, ValueError, UnicodeError, RecursionError, TypeError) as e:
            sys.stderr.write(f"[receipt_export] could not build zip for {receipt_id}: {type(e).__name__}\n")
            return None, BROKEN


def export_readable_json(receipt_id: str, *, owner_view: bool = False,
                         expected_identity: dict | None = None) -> tuple[dict | None, str | None]:
    """Export a human-readable summary from one contained regular receipt record."""
    with _export_dir(receipt_id) as receipt_fd:
        if receipt_fd is None:
            return None, NOT_FOUND
        try:
            raw = _read_regular_at(receipt_fd, "receipt.json")
            data = _json_record(raw)
            if not _identity_matches(data, expected_identity, receipt_id, owner_view):
                return None, NOT_FOUND
        except FileNotFoundError:
            return None, NOT_FOUND
        except (OSError, ValueError, UnicodeError, RecursionError, TypeError) as e:
            sys.stderr.write(f"[receipt_export] corrupt receipt {receipt_id}: {type(e).__name__}\n")
            return None, BROKEN

    return {
        **public_receipt_view(data, owner_view=owner_view),  # no `source`: not a verifier input
        "what_this_proves": (
            "The office recorded a Bitcoin proof for this fingerprint. "
            "Verify the proof against Bitcoin to establish an independent existence bound."
            if data.get("status") in ("pinned", "partial") and data.get("btc_pinned_at")
            and data.get("calendars_ok") != 0 else
            "The office recorded this fingerprint. This summary does not establish "
            "a Bitcoin confirmation or an independently verified existence date."
        ),
        "what_this_does_not_prove": [
            "Does not prove you created the file",
            "Does not prove you own the copyright",
            "Does not prove the file is original or unique",
            "Is not court-admissible legal evidence",
            "Does not prevent others from copying the file",
        ],
        "how_to_verify": (
            "Two independent checks, in order. (1) STRUCTURE — the MIT-licensed "
            "verifier at https://github.com/Orphograph/Orphograph checks this "
            "receipt's internal consistency and the shape of its .ots files. It "
            "makes no network calls and does NOT consult Bitcoin. (2) CHAIN — "
            "run the OpenTimestamps client (`ots verify <file>.ots`) from "
            "https://github.com/opentimestamps/opentimestamps-client to confirm "
            "the commitment actually landed in a Bitcoin block. Only step 2 "
            "checks the chain."
        ),
    }, None
