#!/usr/bin/env python3
"""Temporary counts-only Stripe/ledger reconciliation check.

TEMPORARY: remove this module and its route after the one-time production
check. Returns fixed category names and integer counts only. Reads local
ledgers and, when STRIPE_SECRET_KEY is set, Stripe Events via GET. Writes
nothing.

Public API:
    key_matches(supplied) -> bool
    snapshot() -> dict
    reset_for_tests() -> None
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# SHA-256 of the caller token. The token itself is not stored.
COUNTS_KEY_SHA256 = "7055a9be67afd0eb4159bd5955e799dbbe60c3f22003cc1f9e8d8f0e37c00998"
CACHE_SEC = 600.0
RATE_WINDOW_SEC = 600.0
RATE_MAX_COMPUTES = 2
STRIPE_WINDOW_DAYS = 30

EVENT_CATEGORIES = (
    "subscription_event",
    "ignored",
    "subscription_checkout",
    "awaiting_settlement",
    "already_delivered",
    "settlement_failed",
    "claim_code_minted",
    "no_session_id",
)
EVENT_TYPE_CATEGORIES = {
    "charge.refunded": "event_refund",
    "charge.dispute.created": "event_dispute",
    "checkout.session.async_payment_failed": "event_async_payment_failed",
}

COUNT_KEYS = (
    "check_failed",
    "stripe_processed_events_exists",
    "stripe_processed_events_rows",
    "stripe_processed_events_invalid_rows",
    "event_invalid_result",
    *(f"event_{name}" for name in EVENT_CATEGORIES),
    "event_refund",
    "event_dispute",
    "event_async_payment_failed",
    "event_other",
    "credit_ledger_exists",
    "credit_ledger_rows",
    "credit_ledger_invalid_rows",
    "quarantine_exists",
    "quarantine_batches",
    "quarantine_removed_receipts",
    "stripe_key_present",
    "stripe_window_days",
    "stripe_events_fetched",
    "stripe_checkout_sessions",
    "stripe_non_subscription_sessions",
    "stripe_refund_dispute_failed_events",
    "stripe_scan_complete",
    "reconciliation_lost",
    "reconciliation_held",
    "reconciliation_ghost",
    "reconciliation_leak",
    "reconciliation_consumed",
)

_lock = threading.Lock()
_cached: dict[str, int] | None = None
_cached_at = 0.0
_compute_times: list[float] = []


def key_matches(supplied: str | None) -> bool:
    """True when SHA-256(utf-8 token) equals the hardcoded digest."""
    if not supplied:
        return False
    digest = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, COUNTS_KEY_SHA256)


def reset_for_tests() -> None:
    global _cached, _cached_at, _compute_times
    with _lock:
        _cached = None
        _cached_at = 0.0
        _compute_times = []


def _data_dir() -> Path:
    root = Path(__file__).resolve().parent.parent
    default = str(root / "data") if (root / "data").is_dir() else str(root)
    return Path(os.environ.get("ORPHO_DATA_DIR", default))


def _ledger_paths() -> tuple[Path, Path, Path]:
    data = _data_dir()
    events = Path(os.environ.get(
        "ORPHO_PROCESSED_EVENTS", str(data / "stripe_processed_events.jsonl")))
    ledger = Path(os.environ.get(
        "ORPHO_CREDIT_LEDGER", str(data / "credit_ledger.jsonl")))
    return data, events, ledger


def _empty_counts() -> dict[str, int]:
    out = {key: 0 for key in COUNT_KEYS}
    out["stripe_window_days"] = STRIPE_WINDOW_DAYS
    return out


def _as_counts(raw: dict) -> dict[str, int]:
    out = _empty_counts()
    for key in COUNT_KEYS:
        value = raw.get(key, out[key])
        if isinstance(value, bool):
            out[key] = int(value)
        elif isinstance(value, int):
            out[key] = value
        else:
            out[key] = 0
    return out


def _read_jsonl(path: Path, prefix: str, out: dict[str, int]) -> list[dict]:
    exists = path.exists()
    out[prefix + "_exists"] = int(exists)
    rows: list[dict] = []
    if not exists:
        return rows
    try:
        with path.open() as handle:
            for line in handle:
                if not line.strip():
                    continue
                out[prefix + "_rows"] += 1
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError()
                    rows.append(row)
                except ValueError:
                    out[prefix + "_invalid_rows"] += 1
    except OSError:
        out["check_failed"] = 1
    return rows


def _count_processed_events(rows: list[dict], out: dict[str, int]) -> None:
    for row in rows:
        result = row.get("result")
        if not isinstance(result, dict):
            out["event_invalid_result"] += 1
            continue
        matched = False
        for key in EVENT_CATEGORIES:
            if result.get(key):
                out["event_" + key] += 1
                matched = True
                break
        if matched:
            continue
        event_type = result.get("event_type")
        if isinstance(event_type, str):
            out[EVENT_TYPE_CATEGORIES.get(event_type, "event_other")] += 1
        else:
            out["event_other"] += 1


def _count_quarantine(data: Path, out: dict[str, int]) -> None:
    quarantine = data / "quarantine"
    out["quarantine_exists"] = int(quarantine.exists())
    if not quarantine.exists():
        return
    try:
        for batch in quarantine.iterdir():
            if batch.is_dir() and not batch.is_symlink() and batch.name.startswith("removed-"):
                out["quarantine_batches"] += 1
                receipts = batch / "receipts"
                if receipts.is_dir() and not receipts.is_symlink():
                    for receipt in receipts.iterdir():
                        if receipt.is_dir() and not receipt.is_symlink():
                            out["quarantine_removed_receipts"] += 1
    except OSError:
        out["check_failed"] = 1


def _load_reconcile():
    existing = sys.modules.get("reconcile_stripe_ledger")
    if existing is not None:
        return existing
    path = Path(__file__).resolve().parent.parent / "scripts" / "reconcile_stripe_ledger.py"
    spec = importlib.util.spec_from_file_location("reconcile_stripe_ledger", path)
    if spec is None or spec.loader is None:
        raise ImportError("reconcile_stripe_ledger unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules["reconcile_stripe_ledger"] = module
    spec.loader.exec_module(module)
    return module


def _stripe_events(secret_key: str) -> list[dict]:
    rec = _load_reconcile()
    since = datetime.now(timezone.utc) - timedelta(days=STRIPE_WINDOW_DAYS)
    return rec.fetch_events(secret_key, int(since.timestamp()))


def _ledger_rows_for_correlate(ledger: Path) -> list[dict]:
    rec = _load_reconcile()
    if not ledger.exists():
        return []
    return rec.load_ledger_rows(ledger, reject_corrupt=True)


def _scan_stripe(ledger: Path, out: dict[str, int]) -> None:
    secret_key = os.environ.get("STRIPE_SECRET_KEY", "")
    out["stripe_key_present"] = int(bool(secret_key))
    if not secret_key:
        return
    try:
        rec = _load_reconcile()
        events = _stripe_events(secret_key)
        rows = _ledger_rows_for_correlate(ledger)
        result = rec.correlate(events, rows)
        credit_sessions = set()
        for event in events:
            if event.get("type") in (
                "checkout.session.completed",
                "checkout.session.async_payment_succeeded",
            ):
                obj = event.get("data", {}).get("object", {}) or {}
                if obj.get("mode") != "subscription":
                    credit_sessions.add(obj.get("id"))
        out["stripe_events_fetched"] = len(events)
        out["stripe_checkout_sessions"] = len(result["stripe_session_ids"])
        out["stripe_non_subscription_sessions"] = len(credit_sessions)
        out["stripe_refund_dispute_failed_events"] = int(result["refund_dispute_count"])
        out["stripe_scan_complete"] = 1
        for name in ("lost", "held", "ghost", "leak", "consumed"):
            out["reconciliation_" + name] = len(result[name])
    except Exception:
        out["stripe_scan_complete"] = 0


def compute() -> dict[str, int]:
    """Read-only counts. Missing ledger is empty and reported as missing."""
    out = _empty_counts()
    try:
        data, events_path, ledger_path = _ledger_paths()
        event_rows = _read_jsonl(events_path, "stripe_processed_events", out)
        _count_processed_events(event_rows, out)
        _read_jsonl(ledger_path, "credit_ledger", out)
        _count_quarantine(data, out)
        _scan_stripe(ledger_path, out)
    except Exception:
        out["check_failed"] = 1
    return _as_counts(out)


def _rate_limited_locked(now: float) -> bool:
    cutoff = now - RATE_WINDOW_SEC
    while _compute_times and _compute_times[0] < cutoff:
        _compute_times.pop(0)
    return len(_compute_times) >= RATE_MAX_COMPUTES


def snapshot() -> tuple[dict[str, int] | None, int]:
    """Cached counts, or (None, retry_after) when a fresh compute is refused.

    Cache hits do not consume the compute budget. A stale cache is returned
    when the budget is exhausted so Stripe is not scanned again.
    """
    global _cached, _cached_at
    now = time.monotonic()
    with _lock:
        if _cached is not None and (now - _cached_at) < CACHE_SEC:
            return dict(_cached), 0
        if _rate_limited_locked(now):
            if _cached is not None:
                return dict(_cached), 0
            retry = int(RATE_WINDOW_SEC)
            if _compute_times:
                retry = max(1, int(RATE_WINDOW_SEC - (now - _compute_times[0])))
            return None, retry
        _compute_times.append(now)
    counts = compute()
    with _lock:
        _cached = dict(counts)
        _cached_at = time.monotonic()
        return dict(_cached), 0
