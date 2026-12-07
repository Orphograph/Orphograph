from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json

import pytest

import _srv
import public_status as status

NOW = datetime(2026, 12, 7, 19, 0, tzinfo=timezone.utc)


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def activity_rows(count, now=NOW):
    return [{"created_at": (now - timedelta(days=1)).isoformat(),
             "payer": "private-address", "receipt_id": "private-receipt",
             "source": "private-method"} for _ in range(count)]


@pytest.mark.parametrize("count,level", [(0, "LOW"), (9, "LOW"), (10, "MEDIUM"),
                                        (49, "MEDIUM"), (50, "HIGH"), (500, "HIGH")])
def test_activity_bounds_and_independent_health(tmp_path, count, level):
    ledger = tmp_path / "ledger"
    worker = tmp_path / "worker"
    # A row at today's boundary proves the source was present but isn't counted.
    write_rows(ledger, activity_rows(count) + [{"created_at": NOW.isoformat()}])
    write_rows(worker, [{"ts": (NOW - timedelta(hours=1)).isoformat()}])
    assert status.activity_level(ledger, NOW) == level
    assert status.health_state(tmp_path, worker, NOW) == "OK"


@pytest.mark.parametrize("seconds,expected", [(0, "OK"), (21599, "OK"),
                                             (21600, "DEGRADED"), (-1, "UNKNOWN")])
def test_heartbeat_boundaries(tmp_path, seconds, expected):
    heartbeat = tmp_path / "worker"
    write_rows(heartbeat, [{"ts": (NOW-timedelta(seconds=seconds)).isoformat()}])
    assert status.health_state(tmp_path, heartbeat, NOW) == expected


def test_missing_corrupt_and_oversize_sources(tmp_path, monkeypatch):
    ledger = tmp_path / "ledger"
    worker = tmp_path / "worker"
    assert status.activity_level(ledger, NOW) == "UNKNOWN"
    assert status.health_state(tmp_path, worker, NOW) == "UNKNOWN"
    ledger.write_bytes(b'{"created_at": "2060-01-01T00:00:00Z"}\n')
    assert status.activity_level(ledger, NOW) == "UNKNOWN"
    ledger.write_bytes(b'["broken"]\n')
    assert status.activity_level(ledger, NOW) == "UNKNOWN"
    worker.write_bytes(b'{"ts": "2026-12-07T18:59:00Z"}')
    assert status.health_state(tmp_path, worker, NOW) == "UNKNOWN"
    assert status.health_state(worker, ledger, NOW) == "DOWN"
    write_rows(ledger, activity_rows(50))
    monkeypatch.setattr(status, "_MAX_LEDGER_BYTES", 20)
    assert status.activity_level(ledger, NOW) == "UNKNOWN"


def test_cache_does_not_read_on_each_request(tmp_path, monkeypatch):
    service = status.PublicStatus(tmp_path, tmp_path/"worker", tmp_path/"ledger")
    seen = []
    def high(*args):
        seen.append("activity")
        return "HIGH"
    monkeypatch.setattr(status, "activity_level", high)
    monkeypatch.setattr(status, "health_state", lambda *_: "OK")
    assert service.snapshot() == {"health": "OK", "activity": "HIGH"}
    assert service.snapshot() == {"health": "OK", "activity": "HIGH"}
    assert service.snapshot(maintenance=True) == {"health": "DOWN", "activity": "HIGH"}
    assert service.snapshot(anchoring_disabled=True) == {"health": "DEGRADED", "activity": "HIGH"}
    assert seen == ["activity"]


@pytest.mark.parametrize("maintenance,heartbeat,expected", [
    ("0", True, "OK"), ("0", False, "UNKNOWN"), ("1", True, "DOWN"),
])
def test_anonymous_http_get_and_head(tmp_path, maintenance, heartbeat, expected):
    now = datetime.now(timezone.utc)
    (tmp_path/"receipts").mkdir()
    if heartbeat:
        write_rows(tmp_path/"upgrade_log.jsonl", [{"ts": now.isoformat(), "results": [{"rid": "private-id"}]}])
    write_rows(tmp_path/"ledger.jsonl", activity_rows(50, now))
    with contextmanager(_srv.server_processes)(
        tmp_path, stub_calendars=True, egress_guard=True,
        ORPHO_MAINTENANCE_MODE=maintenance, ORPHO_UPGRADE_LEADER="0",
    ) as base:
        code, body, headers = _srv.request(base, "/api/status")
        assert code == 200
        assert json.loads(body) == {"health": expected, "activity": "HIGH"}
        assert headers["Cache-Control"] == "no-store"
        assert headers.get("Set-Cookie") is None
        code, body, headers = _srv.request(base, "/api/status", method="HEAD")
        assert code == 200 and body == b""
        assert headers["Content-Type"].startswith("application/json")
