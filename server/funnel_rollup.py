"""Shared browser-funnel observation parser, recovered from weekly digest.

Pure standard library. This is not a payment or buyer aggregation: only the
four existing browser event types are counted.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

FUNNEL_EVENTS = (
    "drop_zone_visible",
    "file_anchored",
    "checkout_clicked",
    "checkout_returned_success",
)


def rollup(
    events_path: Path,
    now_utc: datetime,
    window_days: int,
) -> tuple[dict[str, int], dict[str, dict[str, int]], int | None, dict | None]:
    """Return totals, days, scanned count and compaction metadata from one read.

    A missing/corrupt source has scanned=None. Counts returned with that
    state are not observations and must not be published.
    """
    return rollup_snapshot(read_snapshot(events_path), now_utc, window_days)


def read_snapshot(events_path: Path) -> str | None:
    """Capture one ledger read, so all windows and markers use the same bytes."""
    try:
        return events_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def retained_from(marker: dict | None) -> datetime | None:
    """A declared retention boundary, not proof of event-capture completeness."""
    if not marker:
        return None
    try:
        stamp = datetime.fromisoformat(str(marker.get("oldest_kept_ts", "")).replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            return None
        return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def window_complete(marker: dict | None, cutoff: datetime) -> bool:
    """Whether the declared retention boundary covers this window."""
    boundary = retained_from(marker)
    return marker is None or (boundary is not None and boundary <= cutoff)


def rollup_snapshot(
    raw: str | None,
    now_utc: datetime,
    window_days: int,
) -> tuple[dict[str, int], dict[str, dict[str, int]], int | None, dict | None]:
    """Compute a window from captured source bytes without reopening the ledger."""
    totals: dict[str, int] = {e: 0 for e in FUNNEL_EVENTS}
    per_day: dict[str, dict[str, int]] = {}
    scanned = 0
    marker = None
    cutoff = now_utc - timedelta(days=window_days)
    if raw is None:
        return totals, per_day, None, None
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            return totals, per_day, None, None
        scanned += 1
        if not isinstance(rec, dict):
            return totals, per_day, None, None
        ev = rec.get("event")
        if not isinstance(ev, str) or not ev:
            return totals, per_day, None, None
        if ev == "_compacted":
            if scanned != 1:
                return totals, per_day, None, None
            # Use metadata from these exact bytes; never return arbitrary
            # additional record fields. Legacy clients expect the marker.
            marker = {"event": ev}
            for field in ("ts", "oldest_kept_ts"):
                if isinstance(rec.get(field), str):
                    marker[field] = rec[field]
            if type(rec.get("dropped_bytes")) is int:
                marker["dropped_bytes"] = rec["dropped_bytes"]
            continue
        if ev not in FUNNEL_EVENTS:
            continue
        ts = rec.get("ts") or rec.get("timestamp")
        if not isinstance(ts, str):
            return totals, per_day, None, None
        try:
            when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if when.tzinfo is None or when.utcoffset() is None:
                return totals, per_day, None, None
            when = when.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            # The row might belong in this window. Do not publish incomplete
            # totals or mistake a malformed ledger for measured inactivity.
            return totals, per_day, None, None
        if not cutoff <= when < now_utc:
            continue
        day = when.date().isoformat()
        per_day.setdefault(day, {e: 0 for e in FUNNEL_EVENTS})
        per_day[day][ev] = per_day[day].get(ev, 0) + 1
        totals[ev] += 1
    return totals, per_day, scanned, marker
