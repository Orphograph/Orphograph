#!/usr/bin/env python3
"""engine.py — submit a SHA-256 hash to OpenTimestamps calendars and persist receipts.

Client computes the hash; this module never sees user content.
Stdlib only. Builds the .ots binary directly from calendar HTTP responses.

Public API:
    anchor_hash(hash_hex: str, client_label: str | None = None) -> dict
    verify_receipt(receipt_id: str) -> dict
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import socket
import stat
import ssl
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Data root: defaults to repo root in dev; /app/data in prod (mounted volume).
DATA_DIR = Path(os.environ.get("ORPHO_DATA_DIR", str(ROOT / "data") if (ROOT / "data").is_dir() else str(ROOT)))
RECEIPTS_DIR = Path(os.environ.get("ORPHO_RECEIPTS_DIR", str(DATA_DIR / "receipts")))
LEDGER = Path(os.environ.get("ORPHO_LEDGER", str(DATA_DIR / "ledger.jsonl")))

try:
    import ots_timestamp  # noqa: E402
except ImportError:  # package-style caller (import server.engine)
    from server import ots_timestamp  # type: ignore[no-redef]  # noqa: E402

# One home for the OTS byte constants: ots_timestamp. Re-exported here because
# callers and tests address them through this module; a second literal copy
# silently desyncs the builder's header from the verifier's header check.
OTS_HEADER_MAGIC = ots_timestamp.OTS_HEADER_MAGIC
OTS_VERSION = ots_timestamp.OTS_VERSION
OTS_TAG_SHA256 = ots_timestamp.OTS_TAG_SHA256

CALENDARS = [
    "https://a.pool.opentimestamps.org",
    "https://b.pool.opentimestamps.org",
    "https://alice.btc.calendar.opentimestamps.org",
    "https://finney.calendar.eternitywall.com",
    "https://btc.calendar.catallaxy.com",
]

# Which upstream CALENDAR each submitted SERVER actually reaches.
#
# `a.pool` and `b.pool` are AGGREGATORS, not calendars of their own: a.pool
# forwards to alice, b.pool forwards to bob.
#
# Evidence, a.pool -> alice (2026-09-18/19): a fresh a.pool proof names alice
# as its pending attestation, and on one receipt the a.pool and alice proofs
# were BOTH still pending after 24h — both waiting on alice — while bob,
# catallaxy and finney had confirmed.
#
# Evidence, b.pool -> bob (2026-09-19): a proof obtained from b.pool, read
# with the OpenTimestamps library, carries the pending attestation URI
# https://bob.btc.calendar.opentimestamps.org, and after `ots upgrade` it
# confirmed in the same Bitcoin block as the bob proof path.
#
# This table is the FALLBACK, not the authority. Each pending proof names its
# own upstream in its attestation URI, so `_resolve_upstream` reads the
# artifact first and only consults this map when the proof cannot say (an
# already-upgraded proof carries no pending attestation). A disagreement is
# logged and the PROOF wins.
#
# So the five servers above reach FOUR distinct calendars (alice, bob, finney,
# catallaxy) across THREE operators (opentimestamps.org, eternitywall.com,
# catallaxy.com). Counting server acknowledgements OVERSTATES durability:
# a.pool + alice + b.pool reads as "3 OK" while resting on two calendars, one
# of them counted twice, and both under one operator's domain.
#
# Every entry of CALENDARS must appear here; tests/test_distinct_calendars.py
# fails if a server is added without a mapping. This map does NOT change which
# servers are submitted to — DOCTRINE.md's five-calendar code invariant is
# untouched. It only changes how the reached calendars are COUNTED.
CALENDAR_UPSTREAM = {
    "https://a.pool.opentimestamps.org": "alice",
    "https://b.pool.opentimestamps.org": "bob",
    "https://alice.btc.calendar.opentimestamps.org": "alice",
    "https://finney.calendar.eternitywall.com": "finney",
    "https://btc.calendar.catallaxy.com": "catallaxy",
}

# Upstream calendars as their HOSTS appear inside a proof's own pending
# attestation URI. `bob.btc.calendar.opentimestamps.org` is here but not in
# CALENDARS: we never submit to bob directly, we reach it through b.pool.
#
# This is the third hand-kept host list in the tree (the others being
# CALENDARS/CALENDAR_UPSTREAM above and upgrade_worker.ALLOWED_CALENDAR_HOSTS,
# which gates the same URIs before the worker fetches them).
# tests/test_distinct_calendars.py fails if the three drift apart.
CALENDAR_HOST_UPSTREAM = {
    "a.pool.opentimestamps.org": "alice",
    "b.pool.opentimestamps.org": "bob",
    "alice.btc.calendar.opentimestamps.org": "alice",
    "bob.btc.calendar.opentimestamps.org": "bob",
    "finney.calendar.eternitywall.com": "finney",
    "btc.calendar.catallaxy.com": "catallaxy",
}
HTTP_TIMEOUT_SEC = 15
USER_AGENT = "orphograph/0.1 (stdlib)"


def _calendar_short(url: str) -> str:
    return url.split("//", 1)[1].split(".", 1)[0]


# Lookup index over every form a receipt actually carries a calendar in: the
# full URL (`successes[].calendar`) and the short token used for the `.ots`
# filename. Derived from CALENDAR_UPSTREAM so there is one source of truth.
_UPSTREAM_BY_KEY = {}
for _url, _upstream in CALENDAR_UPSTREAM.items():
    _UPSTREAM_BY_KEY[_url.rstrip("/")] = _upstream
    _UPSTREAM_BY_KEY[_calendar_short(_url)] = _upstream
del _url, _upstream


def calendar_upstream(server: object) -> str | None:
    """The upstream calendar a submitted server reaches, or None if unknown.

    Accepts the three forms a receipt carries a calendar in: the full URL
    from ``successes[].calendar``, the short token used for the ``.ots``
    filename (``"a"``, ``"alice"``), or that filename itself (``"a.ots"``).

    An UNMAPPED server returns None and therefore contributes NOTHING to the
    distinct count. Unknown is never promoted to "independent" — that is the
    exact error this module is correcting. The completeness test makes an
    unmapped CALENDARS entry unreachable in a shipped build, so the fallback
    under-counts loudly rather than overstating durability quietly.
    """
    if not isinstance(server, str):
        return None
    key = server.strip()
    if key.endswith(".ots"):
        key = key[:-4]
    key = key.rstrip("/")
    if not key:
        return None
    return _UPSTREAM_BY_KEY.get(key)


def distinct_calendar_names(entries: object) -> set:
    """The set of upstream calendars reached by ``entries``.

    ``entries`` is any iterable of success records (``{"calendar": url, ...}``),
    plain URLs, short tokens, or ``.ots`` filenames — the forms the receipt,
    the response body and the receipt directory each use.
    """
    out: set = set()
    if isinstance(entries, (str, bytes)) or not hasattr(entries, "__iter__"):
        return out
    for item in entries:
        if isinstance(item, dict):
            item = item.get("calendar")
        upstream = calendar_upstream(item)
        if upstream is not None:
            out.add(upstream)
    return out


def distinct_calendars(entries: object) -> int:
    """How many DISTINCT upstream calendars ``entries`` reached, by map alone.

    Pure function, no I/O. This is the number a durability threshold must be
    compared against: five server acknowledgements are four calendars, and
    three acknowledgements can be as few as two calendars under one operator.

    Deliberately NOT a redefinition of ``calendars_ok``. That field is
    committed by renewal records for already-issued receipts
    (``server/renewal.py`` CORE_ALWAYS) and its meaning must never change.

    Callers that hold the proof bytes should prefer ``distinct_calendars_of``,
    which reads each proof's own pending attestation and falls back to here.
    """
    return len(distinct_calendar_names(entries))


# Distinct calendars the shipped server list reaches. Four today. This is the
# ONE meaning of `calendars_distinct_total` on every surface: how many
# distinct calendars we SUBMIT to, never how many a given receipt happened to
# reach. A receipt that reached two must read "2 of 4", never "2 of 2".
CALENDARS_DISTINCT_TOTAL = len(distinct_calendar_names(CALENDARS))


def upstream_from_proof(blob: object) -> str | None:
    """The upstream calendar a stored proof names in its own attestation.

    The artifact is the authority: a.pool writes alice's URL into the pending
    attestation it returns, b.pool writes bob's. Returns None when the blob is
    not a well-formed proof, carries no pending attestation (already upgraded)
    or names a host we do not recognise — in every one of those cases the
    caller falls back to CALENDAR_UPSTREAM rather than inventing a calendar.
    """
    if not isinstance(blob, (bytes, bytearray)):
        return None
    try:
        uris = ots_timestamp.proof_pending_uris(bytes(blob))
    except (ValueError, IndexError, RecursionError):
        return None
    for uri in uris:
        host = uri[len("https://"):].split("/", 1)[0].lower()
        upstream = CALENDAR_HOST_UPSTREAM.get(host)
        if upstream is not None:
            return upstream
    return None


def _log_upstream_disagreement(key: str, from_map: str, from_proof: str) -> None:
    """A proof that names a different calendar than the table expects means
    the table is stale. Loud, and never silently absorbed."""
    print(
        f"[orphograph] calendar upstream disagreement for {key!r}: "
        f"CALENDAR_UPSTREAM says {from_map!r}, the proof names {from_proof!r} "
        f"— using the proof",
        file=sys.stderr, flush=True,
    )


def _resolve_upstream(key: object, blob: object = None) -> str | None:
    """Upstream calendar for one submission: PROOF first, table second."""
    from_proof = upstream_from_proof(blob)
    from_map = calendar_upstream(key)
    if from_proof is not None and from_map is not None and from_proof != from_map:
        _log_upstream_disagreement(str(key), from_map, from_proof)
    return from_proof if from_proof is not None else from_map


def distinct_calendars_of(pairs: object) -> int:
    """Distinct upstream calendars for ``(key, proof_bytes)`` pairs.

    ``key`` is the URL, short token or ``.ots`` filename; ``proof_bytes`` may
    be None when the caller does not hold them, in which case the static map
    decides on its own.
    """
    out: set = set()
    for key, blob in pairs:
        upstream = _resolve_upstream(key, blob)
        if upstream is not None:
            out.add(upstream)
    return len(out)


def _proof_bytes_for(receipt_id: str, calendar_url: str) -> bytes | None:
    try:
        return (RECEIPTS_DIR / receipt_id
                / f"{_calendar_short(calendar_url)}.ots").read_bytes()
    except (OSError, IndexError):
        return None


def receipt_distinct_counts(record: dict, *, receipt_fd: int | None = None) -> dict:
    """The two distinct-calendar fields for an anchor response.

    ONE helper for every anchor surface (single, batch, folder) so the pair
    cannot drift between them. Reads each success's freshly-written proof so
    the count comes from the artifact; falls back to CALENDAR_UPSTREAM per
    proof that cannot be read or cannot say.

    Derived on every call and never stored: a correction to the map or to the
    calendars themselves then applies to every receipt retroactively, instead
    of freezing today's belief into a permanent record.
    """
    rid = record.get("receipt_id")
    successes = record.get("successes")
    pairs = []
    for item in successes if isinstance(successes, list) else []:
        cal = item.get("calendar") if isinstance(item, dict) else item
        blob = None
        if isinstance(rid, str) and isinstance(cal, str):
            if receipt_fd is None:
                blob = _proof_bytes_for(rid, cal)
            else:
                # A replay already opened the authorized receipt directory.
                # Do not resolve its pathname again or follow a linked proof.
                # An unreadable proof keeps the existing static-map fallback.
                try:
                    blob = _read_regular_at(receipt_fd, f"{_calendar_short(cal)}.ots")
                except (OSError, IndexError):
                    pass
        pairs.append((cal, blob))
    return {
        "calendars_distinct_ok": distinct_calendars_of(pairs),
        "calendars_distinct_total": CALENDARS_DISTINCT_TOTAL,
    }


def _submit(calendar_url: str, hash_bytes: bytes) -> tuple[bool, bytes | str]:
    if len(hash_bytes) != 32:
        return False, "hash must be exactly 32 bytes (SHA-256)"
    req = urllib.request.Request(
        calendar_url.rstrip("/") + "/digest",
        data=hash_bytes,
        method="POST",
        headers={
            "Accept": "application/vnd.opentimestamps.v1",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
            return True, resp.read()
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.reason}"
    except (urllib.error.URLError, socket.timeout, ssl.SSLError, ConnectionError, OSError) as e:
        return False, f"{type(e).__name__}: {e}"


def _build_ots(hash_bytes: bytes, calendar_body: bytes) -> bytes:
    return OTS_HEADER_MAGIC + OTS_VERSION + OTS_TAG_SHA256 + hash_bytes + calendar_body


def _append_ledger(record: dict) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(LEDGER.parent, 0o700)
    except OSError:
        pass
    with LEDGER.open("a") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")
    try:
        os.chmod(LEDGER, 0o600)
    except OSError:
        pass


def _new_receipt_id() -> str:
    # Never mint an id that starts with "-" (about 1 draw in 64): command-line
    # tools parse such an id as an option flag (2026-11-17,
    # tests/test_dash_receipt_ids.py). Existing ids keep working; the CLIs
    # accept them.
    while True:
        rid = secrets.token_urlsafe(12)
        if not rid.startswith("-"):
            return rid


def _is_hex(s: str, length: int) -> bool:
    return isinstance(s, str) and len(s) == length and all(c in "0123456789abcdef" for c in s)


# ── edit-lineage (docs/DESIGN_EDIT_LINEAGE.md) ────────────────────────────
# Reserved manifest path whose file_sha256_hex carries the PARENT receipt's
# anchored root. The leaf rides the existing orphograph-merkle-v1-rfc6962
# manifest unchanged (no merkle.py change, no algorithm-tag bump — design Q1
# working assumption), so the parent root is committed inside the anchored
# 32 bytes. The `.orphograph/` path prefix is documented as reserved.
RESERVED_PARENT_PATH = ".orphograph/parent"


def _is_receipt_id(s: object) -> bool:
    """True when s matches the receipt-id alphabet (alnum + _ -, 1..64 chars).

    Same rule the MCP applies before hitting /api/verify — the id is used to
    build filesystem paths under RECEIPTS_DIR, so the alphabet check doubles
    as a traversal guard.
    """
    return (
        isinstance(s, str)
        and 0 < len(s) <= 64
        and all(c.isalnum() or c in ("_", "-") for c in s)
    )


def _lineage_leaf_hex(parent_root_hex: str) -> str:
    """Recompute the reserved parent leaf exactly per merkle._leaf_hash.

    SHA-256(0x00 || ".orphograph/parent" || 0x00 || parent_root). Kept local
    (stdlib hashlib) so this module stays import-light; byte-identical to
    server/merkle._leaf_hash(RESERVED_PARENT_PATH, parent_root_bytes).
    """
    return hashlib.sha256(
        b"\x00" + RESERVED_PARENT_PATH.encode("utf-8") + b"\x00" + bytes.fromhex(parent_root_hex)
    ).hexdigest()


def derive_lineage_from_manifest(manifest: dict, verify_tree: bool = True) -> dict | None:
    """Derive the receipt's `lineage` mirror block from a folder manifest.

    Returns None when the manifest carries no lineage elements (the common
    case — plain folder anchors are untouched). Otherwise returns
    ``{"parent_receipt_id", "parent_root", "committed": True}`` — the block
    §2.3 of docs/DESIGN_EDIT_LINEAGE.md specifies — after recomputing the
    commitment from the reserved leaf itself. Hints are never trusted:
    ``committed`` is True only because the reserved leaf's ``leaf_hex`` is
    re-derived here from ``(RESERVED_PARENT_PATH, file_sha256_hex)`` and,
    with ``verify_tree=True``, the whole manifest is re-folded to its root
    via merkle.MerkleTree.from_manifest.

    Raises ValueError on every malformed-lineage shape (server maps these to
    400 per design §2.1):
      * reserved leaf present without a top-level ``parent`` block, or the
        converse;
      * ``parent.root_hex`` differing from the reserved leaf's
        ``file_sha256_hex``;
      * more than one reserved leaf;
      * reserved path with ``size_bytes != 0`` (design Q2 working
        assumption: a real user file may not shadow the reserved path);
      * non-canonical (not 64 lowercase hex) parent root;
      * a reserved ``leaf_hex`` that does not derive from its
        ``file_sha256_hex``;
      * an invalid ``parent.receipt_id``.
    """
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a dict")
    leaves = manifest.get("leaves")
    if not isinstance(leaves, list):
        raise ValueError("manifest leaves must be a list")
    reserved = [
        leaf for leaf in leaves
        if isinstance(leaf, dict) and leaf.get("path") == RESERVED_PARENT_PATH
    ]
    parent_block = manifest.get("parent")
    if not reserved:
        if parent_block is not None:
            raise ValueError(
                "manifest has a top-level parent block but no reserved "
                f"{RESERVED_PARENT_PATH!r} leaf"
            )
        return None
    if len(reserved) > 1:
        raise ValueError(f"manifest has more than one reserved {RESERVED_PARENT_PATH!r} leaf")
    leaf = reserved[0]
    # Q2 working assumption: reject a reserved-path leaf that claims bytes on
    # disk — the reserved leaf is synthetic and must carry size_bytes == 0.
    if leaf.get("size_bytes") != 0:
        raise ValueError(
            f"reserved {RESERVED_PARENT_PATH!r} leaf must have size_bytes 0 "
            "(the path is reserved for the parent-root commitment; rename any "
            "real file under .orphograph/)"
        )
    parent_root = leaf.get("file_sha256_hex")
    if not _is_hex(parent_root, 64):
        raise ValueError(
            "reserved parent leaf's file_sha256_hex must be 64 lowercase hex "
            "characters (the parent receipt's anchored root, canonical form)"
        )
    # Recompute the commitment — the hint block is never the authority.
    if _lineage_leaf_hex(parent_root) != leaf.get("leaf_hex"):
        raise ValueError(
            "reserved parent leaf_hex does not derive from its file_sha256_hex"
        )
    if not isinstance(parent_block, dict):
        raise ValueError(
            f"a manifest with a reserved {RESERVED_PARENT_PATH!r} leaf must "
            "carry a top-level parent block {receipt_id, root_hex}"
        )
    if parent_block.get("root_hex") != parent_root:
        raise ValueError(
            "parent.root_hex does not match the reserved leaf's file_sha256_hex"
        )
    parent_receipt_id = parent_block.get("receipt_id")
    if not _is_receipt_id(parent_receipt_id):
        raise ValueError("parent.receipt_id is not a valid receipt id")
    if verify_tree:
        # Confirm the reserved leaf is actually folded into root_hex — the
        # same recomputation the server runs at anchor time. Import is lazy
        # so engine keeps zero import-time coupling to merkle.
        try:
            import merkle as _merkle
        except ImportError:  # pragma: no cover — package-style import fallback
            from server import merkle as _merkle  # type: ignore[no-redef]
        _merkle.MerkleTree.from_manifest(manifest)  # raises ValueError on any mismatch
    return {
        "parent_receipt_id": parent_receipt_id,
        "parent_root": parent_root,
        "committed": True,
    }


def attach_lineage(receipt_id: str, manifest: dict) -> dict | None:
    """Mirror a manifest's committed lineage onto an existing receipt.

    Additive companion to the folder-anchor path: after a lineage manifest is
    anchored (its root is the receipt's hash_hex) and persisted, this derives
    the `lineage` block from the reserved leaf — recomputed, never trusted
    from hints — and rewrites ``receipt.json`` with it, the same post-anchor
    rewrite pattern the folder path already uses for kind/leaf_count.

    Returns ``{parent_receipt_id, parent_root, committed, parent_receipt_found}``
    (the design §2.4 response delta), or None for a non-lineage manifest.
    Raises ValueError when the manifest does not bind to this receipt, when
    the lineage elements are malformed, or when a locally known parent
    receipt's anchored hash contradicts the committed parent root.
    """
    if not _is_receipt_id(receipt_id):
        raise ValueError("invalid receipt id")
    lineage = derive_lineage_from_manifest(manifest)
    if lineage is None:
        return None
    receipt_file = RECEIPTS_DIR / receipt_id / "receipt.json"
    if not receipt_file.exists():
        raise ValueError("receipt not found")
    record = json.loads(receipt_file.read_text())
    if record.get("hash_hex") != manifest.get("root_hex"):
        raise ValueError("manifest root_hex does not match the receipt's anchored hash")
    # Design §2.1 rule 2: when the parent receipt exists locally its anchored
    # hash MUST equal the committed parent root; a missing parent is fine —
    # the commitment is self-contained (anchored elsewhere or pruned).
    parent_receipt_found = False
    parent_file = RECEIPTS_DIR / lineage["parent_receipt_id"] / "receipt.json"
    if parent_file.exists():
        try:
            parent_record = json.loads(parent_file.read_text())
        except (OSError, json.JSONDecodeError):
            parent_record = {}
        if parent_record.get("hash_hex") != lineage["parent_root"]:
            raise ValueError(
                "parent receipt exists locally but its anchored hash does not "
                "match the committed parent root"
            )
        parent_receipt_found = True
    record["lineage"] = lineage
    receipt_file.write_text(json.dumps(record, indent=2))
    try:
        os.chmod(receipt_file, 0o600)
    except OSError:
        pass
    return {**lineage, "parent_receipt_found": parent_receipt_found}


def anchor_hash(
    hash_hex: str,
    client_label: str | None = None,
    sha512_hex: str | None = None,
    source: str = "free",
    private: bool = False,
    owner_id: str | None = None,
    account_id: str | None = None,
    attestation: dict | None = None,
    metadata: dict | None = None,
    c2pa_manifest_hash: str | None = None,
    zk_proof: dict | None = None,
    hardware_attestation: dict | None = None,
    parent_root: str | None = None,
    parent_receipt_id: str | None = None,
    *, _before_submit=None,
) -> dict:
    """Anchor a client-supplied SHA-256 hex digest. Returns the receipt record.

    sha512_hex is an optional sibling digest: a SHA-512 of the same file,
    stored in the receipt as the client supplied it (trimmed, lowercased). It is NOT
    anchored (the OTS protocol only anchors SHA-256) and the office never
    derives or checks it, so it is a cross-check for a verifier that holds
    the file, not a second timestamp and not a safeguard if SHA-256 broke.
    """
    hash_hex = hash_hex.strip().lower()
    if not _is_hex(hash_hex, 64):
        raise ValueError("hash_hex must be 64 lowercase hex characters")
    if sha512_hex is not None:
        sha512_hex = sha512_hex.strip().lower()
        if not _is_hex(sha512_hex, 128):
            raise ValueError("sha512_hex must be 128 lowercase hex characters")
    # Optional C2PA manifest reference. The customer pre-computes the
    # SHA-256 of the C2PA manifest JSON (or of the embedded JUMBF block)
    # and supplies it here; the receipt records the relationship without
    # the office ever seeing the manifest itself.
    if c2pa_manifest_hash is not None:
        c2pa_manifest_hash = c2pa_manifest_hash.strip().lower()
        if not _is_hex(c2pa_manifest_hash, 64):
            raise ValueError("c2pa_manifest_hash must be 64 lowercase hex characters")
    # Optional edit-lineage hints (docs/DESIGN_EDIT_LINEAGE.md §2.2). On this
    # bare single-hash path they are RECORDED ONLY — never committed inside
    # the anchored 32 bytes. Binding lineage goes through the folder-manifest
    # path (reserved leaf + attach_lineage), which is the only place
    # `committed` becomes true. Canonical form is required, not repaired.
    if parent_root is not None:
        parent_root = parent_root.strip()
        if not _is_hex(parent_root, 64):
            raise ValueError("parent_root must be 64 lowercase hex characters")
    if parent_receipt_id is not None:
        parent_receipt_id = parent_receipt_id.strip()
        if not _is_receipt_id(parent_receipt_id):
            raise ValueError("parent_receipt_id is not a valid receipt id")
    hash_bytes = bytes.fromhex(hash_hex)

    receipt_id = _new_receipt_id()
    if _before_submit is not None:
        _before_submit(receipt_id)
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    receipt_dir = RECEIPTS_DIR / receipt_id
    receipt_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(RECEIPTS_DIR, 0o700)
        os.chmod(receipt_dir, 0o700)
    except OSError:
        pass

    # Submit to all calendars in parallel. Total wall time becomes
    # max(per-calendar latency) instead of sum(); one slow calendar no
    # longer blocks anchoring on the others. Ordering of successes/
    # failures is preserved by collecting via the input index.
    from concurrent.futures import ThreadPoolExecutor, as_completed
    results: list[tuple[bool, object]] = [(False, "not run")] * len(CALENDARS)
    with ThreadPoolExecutor(max_workers=len(CALENDARS)) as pool:
        future_to_idx = {
            pool.submit(_submit, cal, hash_bytes): i
            for i, cal in enumerate(CALENDARS)
        }
        for fut in as_completed(future_to_idx):
            idx = future_to_idx[fut]
            try:
                results[idx] = fut.result()
            except Exception as exc:  # noqa: BLE001 — calendar errors are recorded, not raised
                results[idx] = (False, f"executor: {exc}")

    successes, failures = [], []
    for cal, (ok, body) in zip(CALENDARS, results):
        if ok:
            # The body becomes the customer's proof. A 200 that is not one
            # well-formed timestamp (a proxy's HTML page, an empty read)
            # would be written with no pending marker and read as "already
            # upgraded" by the worker forever. Same guard as the upgrade
            # path, one hop earlier.
            valid, why = ots_timestamp.timestamp_verdict(body, require_bitcoin=False)
            if not valid:
                ok, body = False, why
        if ok:
            ots_bytes = _build_ots(hash_bytes, body)
            ots_path = receipt_dir / f"{_calendar_short(cal)}.ots"
            ots_path.write_bytes(ots_bytes)
            try:
                os.chmod(ots_path, 0o600)
            except OSError:
                pass
            successes.append({
                "calendar": cal,
                # Logical path within the data root; informational only — verifier
                # discovers .ots files via glob, not by reading this field.
                "ots_path": f"receipts/{receipt_id}/{_calendar_short(cal)}.ots",
                "ots_bytes": len(ots_bytes),
            })
        else:
            failures.append({"calendar": cal, "error": str(body)})

    record = {
        "receipt_id": receipt_id,
        "created_at": created_at,
        "hash_hex": hash_hex,
        "sha512_hex": sha512_hex,
        "client_label": client_label,
        # source: "free" | "pack:<claim_code_prefix>" | "sub:<email_hash>" — used
        # by the expiry worker to identify free-tier receipts eligible for pruning.
        "source": source,
        # Private flag: when True, /api/receipt/<id> requires session cookie
        # matching owner_id. owner_id is the HMAC-keyed email_id (not the
        # plaintext email) — so an attacker with disk access cannot
        # dictionary-attack receipts→emails.
        "private": bool(private),
        "owner_id": owner_id,
        # Optional attestation: a free-form claim the anchorer makes about the
        # file at anchor time. Examples: {"claim": "I took this photo on
        # 2026-05-15", "author": "Orphograph", "license": "CC-BY 4.0"}. The
        # claim is part of the receipt JSON, so its existence at anchor time
        # is itself anchored to Bitcoin — anyone disputing it later would
        # need to forge the receipt's full content, not just the hash.
        "attestation": _sanitize_attestation(attestation),
        # Optional C2PA assertion: the hash of a Coalition for Content
        # Provenance and Authenticity manifest the anchorer wishes the
        # receipt to reference. The manifest itself stays with the file;
        # only its fingerprint is recorded here. Coexistence-first design.
        "c2pa_manifest_hash": c2pa_manifest_hash,
        # Optional metadata: client-extracted EXIF / file metadata. Strong
        # corroborating evidence in disputes (camera serial, capture time,
        # GPS). Caller is responsible for redacting fields they don't want
        # public (GPS often is redacted client-side before anchoring).
        "metadata": _sanitize_metadata(metadata),
        "calendars_ok": len(successes),
        "calendars_total": len(CALENDARS),
        # NOTE: the distinct-calendar count is NOT stored. It is derived on
        # every read (engine.receipt_distinct_counts / verify_receipt) from
        # the proofs themselves, so a correction to CALENDAR_UPSTREAM applies
        # retroactively to every receipt instead of freezing today's table
        # into a permanent record — and nothing new enters the renewal core.
        "successes": successes,
        "failures": failures,
    }
    # Internal immutable account association; never a proof/renewal field.
    if account_id:
        record["account_id"] = account_id
    # Optional zero-knowledge provenance proof (machine proof, distinct from
    # the human `attestation` claim above). Sanitized to a strict shape; only
    # written when present so existing receipts remain shape-stable.
    zk_sanitized = _sanitize_zk_provenance(zk_proof, hash_hex)
    if zk_sanitized is not None:
        record["zk_provenance"] = zk_sanitized
    # Optional hardware attestation (docs/HARDWARE_ATTESTATION_SPIKE.md §3):
    # a device-resident-key signature over the anchored hash. Machine artifact
    # like zk_provenance, NOT a human claim — so it gets its own strict
    # sanitizer and is only written when present (shape-stability rule).
    # Honest scope: it says "a hardware-resident key signed this hash at
    # capture time" — never scene/content authenticity or authorship.
    hw_sanitized = _sanitize_hardware_attestation(hardware_attestation, hash_hex)
    if hw_sanitized is not None:
        record["hardware_attestation"] = hw_sanitized
    # Edit-lineage hints: written only when supplied so existing receipts
    # remain shape-stable. `committed` is False here by construction — a
    # bare hash anchor cannot commit a parent inside the anchored bytes;
    # offline verifiers report such links as recorded_only, never committed.
    if parent_root is not None or parent_receipt_id is not None:
        record["lineage"] = {
            "parent_receipt_id": parent_receipt_id,
            "parent_root": parent_root,
            "committed": False,
        }
    receipt_file = receipt_dir / "receipt.json"
    receipt_file.write_text(json.dumps(record, indent=2))
    try:
        os.chmod(receipt_file, 0o600)
    except OSError:
        pass
    _append_ledger(record)
    return record


def _sanitize_attestation(attestation: dict | None) -> dict | None:
    """Limit attestation to a small set of expected fields with size caps.

    Reject anything that looks like an attempt to smuggle binary data or
    a giant blob into the receipt. The attestation is meant to be a brief
    authorship claim, not a generic data dump.
    """
    if not attestation or not isinstance(attestation, dict):
        return None
    allowed = ("claim", "author", "license", "url", "signed_at")
    out: dict = {}
    for k in allowed:
        v = attestation.get(k)
        if isinstance(v, str):
            stripped = v.strip()
            if stripped:
                out[k] = stripped[:500]
    return out or None


def _sanitize_zk_provenance(proof: dict | None, hash_hex: str) -> dict | None:
    """Strictly validate a zero-knowledge provenance proof for the receipt.

    Unlike `attestation` (a brief human authorship claim), this field carries
    a machine-verifiable proof whose numeric fields are large decimal strings
    (a 2048-bit group element is ~617 digits) — so it gets its own sanitizer
    with shape validation instead of the attestation allowlist's short caps.

    Rejects the whole proof (returns None) on ANY violation rather than
    persisting a partial proof that could never re-verify.
    """
    if not proof or not isinstance(proof, dict):
        return None
    if proof.get("proof_type") == "snark-exec-v1":
        return _sanitize_snark_exec_v1(proof, hash_hex)
    if proof.get("proof_type") not in ("schnorr-zk-pok-v1",):
        return None
    # The proof must be bound to the hash being anchored — a proof for a
    # different output riding on this receipt is meaningless at best.
    output_hash = proof.get("output_hash")
    if not isinstance(output_hash, str) or output_hash.strip().lower() != hash_hex:
        return None
    out = {"proof_type": proof["proof_type"], "output_hash": hash_hex}
    model_id = proof.get("model_id")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    out["model_id"] = model_id.strip()[:200]
    # Decimal group elements / scalars: digits only, bounded well above the
    # 2048-bit maximum (~617 digits) but low enough to stop blob-smuggling.
    for k in ("commitment", "A", "s1", "s2", "challenge"):
        v = proof.get(k)
        if not isinstance(v, str):
            return None
        v = v.strip()
        if not v or len(v) > 700 or not v.isdigit():
            return None
        out[k] = v
    return out


def _sanitize_snark_exec_v1(proof: dict, hash_hex: str) -> dict | None:
    """snark-exec-v1: a groth16 proof that PROGRAM_V2 (the 8-round SHA-256
    chain) produced the anchored output.

    The server performs every check that is PURE HASHING — these are real
    bindings, not decoration:
      1. output_hash == the hash being anchored;
      2. output_hash == SHA-256("out2:" + hex(stN)) recomputed from the
         proof's own public signals (signals [0:256], MSB-first) — a proof
         whose circuit output does not hash to the anchored value is
         rejected outright;
      3. st0 (signals [512:768]) == SHA-256("orpho-prog-v2" || model_id) —
         the claimed model binds to the circuit's public input.
    The groth16 pairing check itself is NOT run here (no snarkjs on the
    server); verifiers run it client-side against vk_sha256's key. A proof
    that passes 1-3 but fails the pairing check is caught there — see the
    forgery test in tests/test_snark_receipt.py. Whole-record rejection on
    any violation, like every provenance sanitizer in this file.
    """
    output_hash = proof.get("output_hash")
    if not isinstance(output_hash, str) or output_hash.strip().lower() != hash_hex:
        return None
    model_id = proof.get("model_id")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    model_id = model_id.strip()[:200]
    if proof.get("program") != "orpho-prog-v2/8":
        return None
    if proof.get("protocol") != "groth16" or proof.get("curve") != "bn128":
        return None
    vk_sha256 = proof.get("vk_sha256")
    if not isinstance(vk_sha256, str):
        return None
    vk_sha256 = vk_sha256.strip().lower()
    if len(vk_sha256) != 64 or any(c not in "0123456789abcdef" for c in vk_sha256):
        return None

    # Public signals travel as the three 64-hex identities, NOT the raw
    # 768-bit array snarkjs emits — the array is fully reconstructible
    # (MSB-first) from these, and the compact form keeps the payload
    # inside /api/anchor's 4KB body cap. verify_snark.py rebuilds the
    # bit array before the pairing check.
    st_n = proof.get("stN_hex")
    commitment = proof.get("commitment_hex")
    st0 = proof.get("st0_hex")
    for v in (st_n, commitment, st0):
        if not isinstance(v, str) or not _is_hex(v, 64):
            return None
    # Binding 2: the anchored hash must be the hash of the circuit's output.
    recomputed = hashlib.sha256(("out2:" + st_n).encode()).hexdigest()
    if recomputed != hash_hex:
        return None
    # Binding 3: st0 is the program's domain-separated model commitment.
    expected_st0 = hashlib.sha256(b"orpho-prog-v2" + model_id.encode()).hexdigest()
    if st0 != expected_st0:
        return None

    # groth16 proof shape: bn128 field elements are < 2^254 (≤ 77 decimal
    # digits); cap at 80. pi_a/pi_c: 3 elements; pi_b: 3 pairs.
    def _dec(v) -> bool:
        return isinstance(v, str) and 0 < len(v) <= 80 and v.isdigit()

    p = proof.get("proof")
    if not isinstance(p, dict):
        return None
    pi_a, pi_b, pi_c = p.get("pi_a"), p.get("pi_b"), p.get("pi_c")
    if not (isinstance(pi_a, list) and len(pi_a) == 3 and all(_dec(v) for v in pi_a)):
        return None
    if not (isinstance(pi_c, list) and len(pi_c) == 3 and all(_dec(v) for v in pi_c)):
        return None
    if not (isinstance(pi_b, list) and len(pi_b) == 3
            and all(isinstance(row, list) and len(row) == 2
                    and all(_dec(v) for v in row) for row in pi_b)):
        return None

    return {
        "proof_type": "snark-exec-v1",
        "output_hash": hash_hex,
        "model_id": model_id,
        "program": "orpho-prog-v2/8",
        "protocol": "groth16",
        "curve": "bn128",
        "vk_sha256": vk_sha256,
        "proof": {"pi_a": pi_a, "pi_b": pi_b, "pi_c": pi_c},
        # The three public-signal identities — proven consistent with the
        # anchored hash and model commitment above; verifiers reconstruct
        # the full 768-bit snarkjs array from these.
        "stN_hex": st_n,
        "commitment_hex": commitment,
        "st0_hex": st0,
    }
# ─── Hardware attestation (docs/HARDWARE_ATTESTATION_SPIKE.md §3.2) ──────────
# v1 attestation types. "p256-device-sig-v1" is the element-agnostic P-256
# shape the spike doc specifies; SE / ATECC / TPM all emit it.
HW_ATTESTATION_TYPES = ("p256-device-sig-v1",)
HW_COUNTER_KINDS = ("software", "hardware")
# Fixed 26-byte SubjectPublicKeyInfo prefix for an uncompressed P-256 point
# (ecPublicKey OID + prime256v1 OID + BIT STRING header). A v1 device_pubkey
# MUST be exactly this prefix + 0x04 || X || Y (91 bytes total).
HW_P256_SPKI_PREFIX = bytes.fromhex(
    "3059301306072a8648ce3d020106082a8648ce3d030107034200"
)
# ISO-8601 UTC-ish timestamp: claimed client clock readings, format-checked
# only — they are corroborating hints, never load-bearing time (H3: the only
# load-bearing time bound remains the OTS→Bitcoin path).
_HW_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?$"
)


def _hw_b64_decode(value: str, max_chars: int) -> bytes | None:
    """Strict base64 decode with a length cap. None on any violation."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > max_chars:
        return None
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def _sanitize_hardware_attestation(att: dict | None, hash_hex: str) -> dict | None:
    """Strictly validate a hardware-attestation payload for the receipt.

    Mirrors `_sanitize_zk_provenance`: this is a machine-verifiable
    cryptographic artifact (a device-resident-key ECDSA signature over the
    anchored hash), not a human claim, so it gets its own shape validator
    instead of the `attestation` allowlist's short caps.

    Rejects the WHOLE record (returns None) on ANY violation — never
    persists a partial attestation that could not re-verify offline.

    Honest scope (binding): a valid record means "a device-held key signed
    this hash at capture time" under first-use (TOFU) pinning. It does NOT
    mean the content is authentic capture, who made it, or that the device
    was uncompromised. The signature is checked offline by verifiers
    (dist/orphograph-verify/verify_hw.py), not here — the server stays
    dependency-free and never becomes the trust root.
    """
    if not att or not isinstance(att, dict):
        return None
    if att.get("attestation_type") not in HW_ATTESTATION_TYPES:
        return None
    # Bind to the hash being anchored — an attestation for a different hash
    # riding on this receipt is the attestation-swapper adversary.
    att_hash = att.get("hash_hex")
    if not isinstance(att_hash, str) or att_hash.strip().lower() != hash_hex:
        return None
    # Device public key: base64 DER SubjectPublicKeyInfo, uncompressed P-256.
    pubkey_b64 = att.get("device_pubkey")
    pubkey_der = _hw_b64_decode(pubkey_b64, 200) if isinstance(pubkey_b64, str) else None
    if pubkey_der is None or len(pubkey_der) != 91:
        return None
    if not pubkey_der.startswith(HW_P256_SPKI_PREFIX):
        return None
    # device_id is DERIVED (SHA-256 of the pubkey DER), never merely asserted
    # — so it cannot disagree with device_pubkey.
    device_id = att.get("device_id")
    if not isinstance(device_id, str):
        return None
    device_id = device_id.strip().lower()
    if device_id != hashlib.sha256(pubkey_der).hexdigest():
        return None
    # Claimed timestamps: signed_at (signing moment, inside the signed
    # message) and key_created_at (the TOFU pinning moment — when the device
    # key was first created). Format-checked, corroborating only.
    signed_at = att.get("signed_at")
    if not isinstance(signed_at, str) or len(signed_at) > 40 \
            or not _HW_TS_RE.match(signed_at.strip()):
        return None
    key_created_at = att.get("key_created_at")
    if not isinstance(key_created_at, str) or len(key_created_at) > 40 \
            or not _HW_TS_RE.match(key_created_at.strip()):
        return None
    # Counter: ordering hint. bool is an int subclass — reject explicitly.
    counter = att.get("counter")
    if isinstance(counter, bool) or not isinstance(counter, int) \
            or not (0 <= counter < 2 ** 64):
        return None
    if att.get("counter_kind") not in HW_COUNTER_KINDS:
        return None
    # Signature: base64 DER ECDSA-SHA256 (SEQUENCE of two INTEGERs).
    sig_b64 = att.get("signature")
    sig_der = _hw_b64_decode(sig_b64, 200) if isinstance(sig_b64, str) else None
    if sig_der is None or not (8 <= len(sig_der) <= 72) or sig_der[0] != 0x30:
        return None
    out = {
        "attestation_type": att["attestation_type"],
        "hash_hex": hash_hex,
        "device_id": device_id,
        "device_pubkey": pubkey_b64.strip(),
        "signed_at": signed_at.strip(),
        "key_created_at": key_created_at.strip(),
        "counter": counter,
        "counter_kind": att["counter_kind"],
        "signature": sig_b64.strip(),
    }
    # element: a client-asserted label (like model_id in the ZK layer — no
    # cryptographic tie to the actual silicon in v1). Optional.
    element = att.get("element")
    if element is not None:
        if not isinstance(element, str):
            return None
        element = element.strip()
        if not element or len(element) > 60:
            return None
        out["element"] = element
    # cert_chain: OPTIONAL, expected ABSENT in v1 (TOFU). Present only for
    # elements that ship manufacturer certs; capped hard.
    cert_chain = att.get("cert_chain")
    if cert_chain is not None:
        if not isinstance(cert_chain, list) or not (1 <= len(cert_chain) <= 4):
            return None
        chain_out = []
        for cert in cert_chain:
            if not isinstance(cert, str):
                return None
            if _hw_b64_decode(cert, 4000) is None:
                return None
            chain_out.append(cert.strip())
        out["cert_chain"] = chain_out
    return out


def _sanitize_metadata(metadata: dict | None) -> dict | None:
    """Allow a known subset of EXIF / file metadata fields with size caps.

    Drops anything outside the allowlist. This protects against a malicious
    client trying to write large or sensitive data into the public receipt.
    """
    if not metadata or not isinstance(metadata, dict):
        return None
    allowed = (
        "filename", "size_bytes", "mime_type",
        "exif_camera_make", "exif_camera_model", "exif_camera_serial",
        "exif_lens", "exif_capture_time", "exif_software",
        "exif_iso", "exif_aperture", "exif_shutter", "exif_focal_length",
        # Note: GPS deliberately omitted — clients should redact GPS before
        # passing metadata to the server; we don't accept it here.
        "image_width", "image_height", "image_format",
    )
    out: dict = {}
    for k in allowed:
        v = metadata.get(k)
        if isinstance(v, str):
            stripped = v.strip()
            if stripped:
                out[k] = stripped[:200]
        elif isinstance(v, (int, float)) and -1e15 < v < 1e15:
            out[k] = v
    return out or None


# The anonymous hosted MCP route has per-lookup IO limits. The direct
# verifier and other existing integrations keep their original behavior.
_HOSTED_META_MAX = 65536
_HOSTED_PROOF_MAX = 65536
_HOSTED_ENTRY_MAX = 32
_HOSTED_PROOF_COUNT = 8


def _is_single_path_component(name: object) -> bool:
    """One directory entry. This is the containment check, not the receipt-id alphabet."""
    return (type(name) is str and name not in ("", ".", "..") and "\0" not in name
            and not os.path.isabs(name) and os.path.basename(name) == name)


def _open_receipt_root():
    """Directory fd for the configured store. A symlink root is followed once.

    Later lookups use openat relative to this fd, so replacing the path after
    the open cannot retarget them. Failure is closed: the caller reports the
    receipt missing.
    """
    try:
        return os.open(RECEIPTS_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return None


def _open_contained_dir(parent_fd, name):
    if not _is_single_path_component(name):
        raise OSError("bounded public lookup name rejected")
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                   dir_fd=parent_fd)


def _read_regular_at(parent_fd, name):
    """Read one regular file relative to parent_fd. Symlinks are not followed."""
    if not _is_single_path_component(name):
        raise OSError("receipt name rejected")
    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise OSError("receipt file is not regular")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                 dir_fd=parent_fd)
    try:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode):
            raise OSError("receipt file is not regular")
        chunks = []
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            chunks.append(block)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _contained_receipt_dir(receipt_id):
    """Return (root_fd, receipt_fd) or None when the id is not a real directory.

    The caller closes both fds. A symlink, a missing id, or a name that is
    not one path component fails closed.
    """
    if not _is_single_path_component(receipt_id) or not _is_receipt_id(receipt_id):
        return None
    root_fd = _open_receipt_root()
    if root_fd is None:
        return None
    try:
        receipt_fd = _open_contained_dir(root_fd, receipt_id)
    except OSError:
        os.close(root_fd)
        return None
    return root_fd, receipt_fd


def _read_contained_file(parent_fd, name, max_size):
    """Read one regular file by name relative to parent_fd, or raise OSError.

    Symlinks, directories, fifos and device nodes are rejected before any
    byte is returned. A type change between the stat and the open fails closed.
    """
    if not _is_single_path_component(name):
        raise OSError("bounded public lookup name rejected")
    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_size > max_size:
        raise OSError("bounded public lookup file unavailable")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                 dir_fd=parent_fd)
    try:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > max_size:
            raise OSError("bounded public lookup file unavailable")
        remaining = max_size + 1
        chunks = []
        while remaining:
            block = os.read(fd, remaining)
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        data = b"".join(chunks)
        if len(data) > max_size:
            raise OSError("bounded public lookup file unavailable")
        return data
    finally:
        os.close(fd)


def _verify_bounded_public_receipt(receipt_id: str) -> dict:
    """Public hosted-MCP lookup. Reads stay inside the open receipt directory.

    The same `missing` object is returned for a bad id, a missing directory,
    a symlink directory, a private record, and an unreadable receipt.json.
    Proof-budget failures raise OSError so the tool can say the office is
    unavailable without describing the file.
    """
    missing = {"receipt_id": receipt_id, "found": False, "error": "receipt not found"}
    if not _is_receipt_id(receipt_id):
        return missing
    root_fd = _open_receipt_root()
    if root_fd is None:
        return missing
    try:
        try:
            receipt_fd = _open_contained_dir(root_fd, receipt_id)
        except OSError:
            return missing
        try:
            try:
                raw = _read_contained_file(receipt_fd, "receipt.json", _HOSTED_META_MAX)
                record = json.loads(raw)
                if (type(record) is not dict
                        or record.get("private", False) is not False
                        or ("private" not in record and (record.get("owner_id") is not None
                                                         or record.get("account_id") is not None))):
                    return missing
                recorded_hex = record["hash_hex"]
                if not isinstance(recorded_hex, str) or len(recorded_hex) != 64:
                    raise ValueError("malformed hash in receipt")
                expected_hash = bytes.fromhex(recorded_hex)
            except (json.JSONDecodeError, KeyError, ValueError, OSError, RecursionError):
                return missing
            # scandir borrows receipt_fd; the surrounding finally closes it.
            # Stop at the entry cap instead of listing the entire directory.
            ots_names = []
            with os.scandir(receipt_fd) as entries:
                for i, entry in enumerate(entries, 1):
                    if i > _HOSTED_ENTRY_MAX:
                        raise OSError("bounded public lookup entry limit exceeded")
                    name = entry.name
                    if type(name) is str and name.endswith(".ots"):
                        ots_names.append(name)
                        if len(ots_names) > _HOSTED_PROOF_COUNT:
                            raise OSError("bounded public lookup proof count exceeded")
            valid_pairs: list[tuple[str, bytes]] = []
            pinned_pairs: list[tuple[str, bytes]] = []
            for name in sorted(ots_names):
                data = _read_contained_file(receipt_fd, name, _HOSTED_PROOF_MAX)
                magic_ok = data.startswith(OTS_HEADER_MAGIC)
                offset = len(OTS_HEADER_MAGIC) + 2
                embedded = data[offset:offset + 32] if magic_ok else b""
                if magic_ok and embedded == expected_hash:
                    valid_pairs.append((name, data))
                    if ots_timestamp.proof_verdict(data, require_bitcoin=True)[0]:
                        pinned_pairs.append((name, data))
            return {"receipt_id": receipt_id, "found": True, "private": False,
                    "hash_hex": recorded_hex, "kind": record.get("kind"),
                    "calendars_ok": len(valid_pairs), "calendars_pinned_ok": len(pinned_pairs),
                    "bitcoin_attested": int(record.get("pinned_count", 0) or 0) > 0,
                    "btc_pinned_at": record.get("btc_pinned_at")}
        finally:
            os.close(receipt_fd)
    finally:
        os.close(root_fd)


def verify_bounded_public_receipt(receipt_id: str) -> dict:
    return _verify_bounded_public_receipt(receipt_id)


def verify_receipt(receipt_id: str, *, public_only=False, _bounded=False) -> dict:
    """Verify a receipt: check .ots magic + recover hash from .ots, return status."""
    if _bounded:
        return _verify_bounded_public_receipt(receipt_id)
    missing = {"receipt_id": receipt_id, "found": False, "error": "receipt not found"}
    opened = _contained_receipt_dir(receipt_id)
    if opened is None:
        return missing
    root_fd, receipt_fd = opened
    try:
        return _verify_open_receipt(receipt_id, root_fd, receipt_fd, missing, public_only)
    finally:
        os.close(receipt_fd)
        os.close(root_fd)


def _verify_open_receipt(receipt_id, root_fd, receipt_fd, missing, public_only) -> dict:
    try:
        raw = _read_regular_at(receipt_fd, "receipt.json")
        record = json.loads(raw)
        # Check privacy before opening proofs. Old public receipts (including
        # the stock sample) predate the flag; never accept a flagless receipt
        # with an owner or an account identity.
        if public_only and (type(record) is not dict
                           or record.get("private", False) is not False
                           or ("private" not in record and (record.get("owner_id") is not None
                                                           or record.get("account_id") is not None))):
            return missing
        recorded_hex = record["hash_hex"]
        if not isinstance(recorded_hex, str) or len(recorded_hex) != 64:
            raise ValueError("malformed hash in receipt")
        expected_hash = bytes.fromhex(recorded_hex)
    except FileNotFoundError:
        return missing
    except (json.JSONDecodeError, KeyError, ValueError, OSError, RecursionError):
        return (missing if public_only else
                {"receipt_id": receipt_id, "found": False, "error": "corrupt receipt"})

    ots_names = []
    with os.scandir(receipt_fd) as entries:
        for entry in entries:
            name = entry.name
            if type(name) is str and name.endswith(".ots") and _is_single_path_component(name):
                ots_names.append(name)
    checks = []
    # Per-proof facts the published conformance vectors do NOT pin (they pin
    # exactly file/magic_ok/hash_match/ok), kept alongside `checks` rather
    # than inside it so adding them cannot break an independent verifier.
    valid_pairs: list[tuple[str, bytes]] = []
    pinned_pairs: list[tuple[str, bytes]] = []
    for name in sorted(ots_names):
        try:
            data = _read_regular_at(receipt_fd, name)
        except OSError:
            data = b""
        magic_ok = data.startswith(OTS_HEADER_MAGIC)
        offset = len(OTS_HEADER_MAGIC) + 2
        embedded = data[offset:offset + 32] if magic_ok else b""
        hash_match = embedded == expected_hash
        ok = magic_ok and hash_match
        checks.append({
            "file": name,
            "magic_ok": magic_ok,
            "hash_match": hash_match,
            "ok": ok,
        })
        if ok:
            valid_pairs.append((name, data))
            # "Confirmed" is a Bitcoin fact, not a file-validity fact. A proof
            # still waiting on its calendar is a stamp, not a confirmation —
            # measured today: a.pool and alice pending past 24h while bob,
            # finney and catallaxy were already in a block.
            if ots_timestamp.proof_verdict(data, require_bitcoin=True)[0]:
                pinned_pairs.append((name, data))
    out = {
        "receipt_id": receipt_id,
        "found": True,
        "created_at": record["created_at"],
        "hash_hex": record["hash_hex"],
        "sha512_hex": record.get("sha512_hex"),
        "client_label": record.get("client_label"),
        "private": bool(record.get("private", False)),
        "owner_id": record.get("owner_id"),
        "attestation": record.get("attestation"),
        "metadata": record.get("metadata"),
        "calendars_ok": sum(1 for c in checks if c["ok"]),
        "calendars_total": len(checks),
        # THREE totals live in this payload and they answer three questions.
        # `calendars_total` — how many .ots files are on disk right now (the
        #   published conformance vectors pin this; unchanged).
        # `calendars_submitted_total` — how many calendar SERVERS this
        #   receipt was submitted to when it was issued, read from the
        #   receipt's own CORE field. This is the honest denominator for
        #   "N of M servers": a receipt only three calendars answered must
        #   read "3 of 5", never "3 of 3".
        # `calendars_distinct_total` — how many DISTINCT calendars we submit
        #   to, always 4. Never the number a given receipt happened to reach.
        # A receipt without `calendars_total` is MALFORMED (it is CORE_ALWAYS
        # and renewal.receipt_core refuses one that lacks it), so the fallback
        # is unreachable in a well-formed corpus. It still errs toward the
        # honest denominator rather than the flattering one: len(checks) would
        # regenerate the "3 of 3 servers" full score this field exists to end.
        "calendars_submitted_total": (
            record["calendars_total"]
            if isinstance(record.get("calendars_total"), int)
            else len(CALENDARS)),
        # Distinct upstream calendars, derived HERE from the proofs on disk —
        # never read from the receipt — so a receipt issued before any of
        # this existed reports the same numbers as a fresh one. Each proof
        # names its own upstream; the static map is only the fallback.
        "calendars_distinct_ok": distinct_calendars_of(valid_pairs),
        "calendars_distinct_total": CALENDARS_DISTINCT_TOTAL,
        # Bitcoin-CONFIRMED counts, both derived from the same blobs so the
        # server number and the calendar number can never disagree about the
        # same receipt (the stored pinned_count below is the upgrade worker's
        # last snapshot and may lag the files).
        "calendars_pinned_ok": len(pinned_pairs),
        "calendars_distinct_pinned": distinct_calendars_of(pinned_pairs),
        "status": record.get("status", "pending"),
        # `status` answers "are ALL calendars Bitcoin-pinned?" — which for every
        # receipt issued so far is permanently "partial", because
        # a.pool/b.pool.opentimestamps.org return 404 for their commitments and
        # never upgrade (measured 2026-07-26: pending on 214/214, while alice,
        # btc and finney upgraded on every receipt). The upgrade worker
        # correctly freezes after repeated no-progress runs.
        #
        # That leaves the API saying "partial" about a receipt that IS anchored,
        # to consumers — SDKs, third-party verifiers — who reasonably read it as
        # incomplete. The question they actually need answered is the one below,
        # and it is answered factually: at least one calendar carries a Bitcoin
        # attestation, which is what makes the timestamp checkable against the
        # chain. Additive; `status` semantics are unchanged.
        "bitcoin_attested": int(record.get("pinned_count", 0) or 0) > 0,
        "pinned_count": int(record.get("pinned_count", 0) or 0),
        "pinned_total": int(record.get("pinned_total", 0) or 0),
        # Surfaced so a stalled receipt is diagnosable rather than mysterious:
        # frozen means polling has stopped, not that anything is wrong.
        "upgrade_frozen": bool(record.get("upgrade_frozen", False)),
        "btc_pinned_at": record.get("btc_pinned_at"),
        "checks": checks,
    }
    # Folder anchors carry three extra fields so verifiers can fetch the
    # manifest in addition to the .ots files. Only surface them when set
    # so single-file receipts remain shape-stable.
    # ZK provenance proof: surfaced only when present (same shape-stability
    # rule as the folder fields below).
    # C2PA manifest binding: surfaced only when present (same rule). Stored
    # since the field shipped and treated as CORE by renewal.py — but never
    # surfaced, so the commitment was WRITE-ONLY on the wire: an integrator
    # could anchor a manifest hash and no relying party could ever read it
    # back to check the binding (found 2026-08-09 by the R16 execution
    # re-proof; same class as the zk_proof drop, one field over).
    if record.get("c2pa_manifest_hash"):
        out["c2pa_manifest_hash"] = record["c2pa_manifest_hash"]
    if record.get("zk_provenance"):
        out["zk_provenance"] = record["zk_provenance"]
    # Hardware attestation: surfaced only when present (same shape-stability
    # rule). Scope: "a device-held key signed this hash at capture time"
    # under TOFU pinning — offline signature check is verify_hw.py's job.
    if record.get("hardware_attestation"):
        out["hardware_attestation"] = record["hardware_attestation"]
    # Edit-lineage mirror: surfaced only when present (same shape-stability
    # rule). The block is an index, not the proof — the committed authority
    # is the reserved leaf inside the manifest + the .ots files. The
    # parent_receipt_found flag is recomputed live on every verify (never
    # stored) so a parent pruned after anchoring is reported honestly and
    # the UI links /r/<parent> only when it actually resolves here.
    if record.get("lineage"):
        lineage_out = dict(record["lineage"])
        parent_id = lineage_out.get("parent_receipt_id")
        if _is_receipt_id(parent_id) and _is_single_path_component(parent_id):
            found_parent = False
            try:
                parent_fd = _open_contained_dir(root_fd, parent_id)
            except OSError:
                parent_fd = None
            if parent_fd is not None:
                try:
                    _read_regular_at(parent_fd, "receipt.json")
                    found_parent = True
                except OSError:
                    found_parent = False
                finally:
                    os.close(parent_fd)
            lineage_out["parent_receipt_found"] = found_parent
        out["lineage"] = lineage_out
    if record.get("kind"):
        out["kind"] = record["kind"]
    if record.get("leaf_count") is not None:
        out["leaf_count"] = record["leaf_count"]
    if record.get("merkle_algorithm"):
        out["merkle_algorithm"] = record["merkle_algorithm"]
    # Opt-in: a folder receipt whose owner has chosen to publish file paths
    # (e.g. a shareable provenance certificate) skips the default path
    # redaction in /api/verify_folder. Absent/false → paths stay owner-only.
    if record.get("paths_public"):
        out["paths_public"] = True
    # Optional Ed25519 authorship signature. Only surface when a signature
    # was actually presented at anchor time — single-file receipts and folder
    # anchors with no signature remain shape-stable.
    if "signature_verified" in record:
        out["signature_verified"] = bool(record["signature_verified"])
    if record.get("signer_kid"):
        out["signer_kid"] = record["signer_kid"]
    return out


def verify_hash_against_receipt(receipt_id: str, hash_hex: str) -> dict:
    """Verify that a supplied hash matches the receipt's anchored hash."""
    result = verify_receipt(receipt_id)
    if not result.get("found"):
        return result
    supplied = hash_hex.strip().lower() if isinstance(hash_hex, str) else ""
    result["supplied_hash"] = supplied
    result["supplied_matches_receipt"] = supplied == result["hash_hex"]
    # A malformed digest currently lands as "does not match", which is
    # indistinguishable from a genuine mismatch: the caller cannot tell "you
    # pasted something that is not a SHA-256" from "this is the wrong file".
    # Surfaced separately so the two can be reported differently.
    #
    # SCOPE NOTE: full Field Kit semantics would RAISE on malformed input and
    # strip a leading "0x" before comparing. Both are deliberately not done
    # here. `verify_hash_against_receipt` is pinned by tests/vectors/
    # verifier_vectors.json — v05 expects malformed input to return a result,
    # not an exception — and those vectors are the conformance target for
    # verifier-js and both SDKs. Changing the comparison contract is a spec
    # change that has to move the spec, the vectors and all four
    # implementations together, not a one-file edit. This field is additive and
    # creates no drift.
    result["supplied_hash_valid"] = _is_hex(supplied, 64)
    return result
