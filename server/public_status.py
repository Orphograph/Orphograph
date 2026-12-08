"""A coarse service observation, deliberately independent of request volume."""
from __future__ import annotations

import json
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

_MAX_LEDGER_BYTES = 4 * 1024 * 1024
_MAX_HEARTBEAT_BYTES = 512 * 1024
_ACTIVITY_TTL = 300
_HEALTH_TTL = 30
_STALE_HEARTBEAT = timedelta(hours=6)


def _timestamp(row: dict, key: str) -> datetime:
    value = row[key]
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("invalid time")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("missing offset")
    return result.astimezone(timezone.utc)


def _line_time(line: bytes, key: str) -> datetime:
    row = json.loads(line)
    if not isinstance(row, dict):
        raise ValueError("invalid row")
    return _timestamp(row, key)


_READ_FAILURES = (OSError, ValueError, KeyError, OverflowError, RecursionError)


def health_state(receipts: Path, heartbeat: Path, now: datetime) -> str:
    try:
        if not stat.S_ISDIR(receipts.stat().st_mode):
            return "DOWN"  # known local storage obstruction
        with heartbeat.open("rb") as stream:
            size = stream.seek(0, 2)
            start = max(0, size - _MAX_HEARTBEAT_BYTES)
            stream.seek(start)
            tail = stream.read(size - start)
        lines = tail.split(b"\n")
        if len(tail) != size - start or lines[-1] or len(lines) < (3 if start else 2):
            return "UNKNOWN"
        last = _line_time(lines[-2], "ts")
    except _READ_FAILURES:
        return "UNKNOWN"
    if last > now:
        return "UNKNOWN"
    return "DEGRADED" if now - last >= _STALE_HEARTBEAT else "OK"


def activity_level(ledger: Path, now: datetime) -> str:
    try:
        with ledger.open("rb") as stream:
            data = stream.read(_MAX_LEDGER_BYTES + 1)
        if not data or data[-1:] != b"\n" or len(data) > _MAX_LEDGER_BYTES:
            return "UNKNOWN"
        today = now.date()
        yesterday = today - timedelta(days=1)
        count = 0
        for line in data.splitlines():
            if line.strip():
                created_at = _line_time(line, "created_at")
                if created_at > now:
                    return "UNKNOWN"
                count += created_at.date() == yesterday
    except _READ_FAILURES:
        return "UNKNOWN"
    return "HIGH" if count >= 50 else "MEDIUM" if count >= 10 else "LOW"


class PublicStatus:
    def __init__(self, receipts: Path, heartbeat: Path, ledger: Path):
        self.receipts = receipts
        self.heartbeat = heartbeat
        self.ledger = ledger
        self._health = ("UNKNOWN", float("-inf"))
        self._activity = ("UNKNOWN", float("-inf"), None)
        self._lock = threading.Lock()

    def snapshot(self, *, maintenance: bool = False, anchoring_disabled: bool = False) -> dict:
        now = datetime.now(timezone.utc)
        tick = time.monotonic()
        day = now.date()
        # At most one reader computes observations during a cold poll burst.
        if self._lock.acquire(blocking=False):
            try:
                if not maintenance and tick - self._health[1] >= _HEALTH_TTL:
                    self._health = (health_state(self.receipts, self.heartbeat, now), tick)
                if self._activity[2] != day or tick - self._activity[1] >= _ACTIVITY_TTL:
                    self._activity = (activity_level(self.ledger, now), tick, day)
            finally:
                self._lock.release()
        state, health_tick = self._health
        level, activity_tick, cached_day = self._activity
        if tick - health_tick >= _HEALTH_TTL:
            state = "UNKNOWN"
        if maintenance:
            state = "DOWN"
        elif anchoring_disabled and state != "DOWN":
            state = "DEGRADED"
        if cached_day != day or tick - activity_tick >= _ACTIVITY_TTL:
            level = "UNKNOWN"
        return {"health": state, "activity": level}
