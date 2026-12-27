"""Clock discontinuity controls: exact application entry point, synthetic state only."""
from __future__ import annotations
import json
import time
from types import SimpleNamespace

import pytest
import _srv
import rate_limit
from rate_limit import TokenBucket

@pytest.fixture
def clock(monkeypatch):
    c = SimpleNamespace(wall=1000.0, mono=20.0)
    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(time=lambda: c.wall,
                                                        monotonic=lambda: c.mono))
    return c

@pytest.mark.parametrize("jump", [-9000.0, 9000.0])
@pytest.mark.parametrize("persistent", [False, True])
def test_in_process_clock_step_does_not_change_allowance(clock, tmp_path, jump, persistent):
    b = TokenBucket(1, .125, snapshot_path=tmp_path/"rate.json" if persistent else None)
    assert b.check("k") == (True, 0)
    clock.wall += jump
    assert b.check("k") == (False, 8)
    clock.mono += 7
    assert b.check("k") == (False, 1)
    clock.wall -= jump
    clock.mono += 1
    assert b.check("k") == (True, 0)

def test_refund_and_read_only_retry_use_same_clock(clock):
    b = TokenBucket(1, .125)
    b.check("k")
    clock.wall += 10000
    b.refund("k", .25)
    before = dict(b._buckets)
    assert b.peek("k") == .25
    assert b._buckets == before
    assert b.check("k") == (False, 6)

def test_restart_normal_downtime(clock, tmp_path):
    p = tmp_path/"rate.json"
    b = TokenBucket(1, .125, snapshot_path=p)
    assert b.check("k")[0]
    clock.mono += 4
    b.save()
    # New process uses a new monotonic origin; trusted wall time advanced 4s.
    clock.wall += 4
    clock.mono = 150
    b2 = TokenBucket(1, .125, snapshot_path=p)
    assert b2.peek("k") == .5
    assert b2.check("k") == (False, 4)
    clock.mono += 4
    assert b2.check("k") == (True, 0)

def test_restart_from_future_cursor_retains_balance_and_recovers(clock, tmp_path):
    p = tmp_path/"rate.json"
    p.write_text(json.dumps({"saved_at":1010, "buckets":{"k":[0,1010]}}))
    b = TokenBucket(1,.125,snapshot_path=p)
    assert b.check("k") == (False,8)
    b.save()
    assert json.loads(p.read_text())["buckets"]["k"] == [0,1000]
    clock.mono += 8
    assert b.check("k") == (True,0)

@pytest.mark.parametrize("cursor", ["Infinity", "NaN", "1e309", "1"+"0"*400])
def test_nonfinite_cursor_cannot_permanently_deny_recovery(clock, tmp_path, cursor):
    p = tmp_path/"rate.json"
    p.write_text('{"saved_at":1000,"buckets":{"k":[0,'+cursor+']}}')
    b = TokenBucket(1,.125,snapshot_path=p)
    assert b.peek("k") == 0
    assert b.check("k") == (False,8)
    b.save()
    assert json.loads(p.read_text())["buckets"]["k"] == [0,1000]
    clock.mono += 8
    assert b.check("k") == (True,0)

@pytest.mark.parametrize("balance", ["Infinity", "NaN", "1e309", "1"+"0"*400])
def test_invalid_balance_does_not_credit_untrusted_downtime(clock,tmp_path,balance):
    p=tmp_path/"rate.json"
    p.write_text('{"saved_at":900,"buckets":{"k":['+balance+',900]}}')
    b=TokenBucket(1,.125,snapshot_path=p)
    assert b.check("k") == (False,8)
    b.save()
    assert json.loads(p.read_text())["buckets"]["k"] == [0,1000]
    clock.mono+=8
    assert b.check("k") == (True,0)

def test_future_restart_then_corrected_restart_does_not_stall(clock,tmp_path):
    p=tmp_path/"rate.json"
    b=TokenBucket(1,.125,snapshot_path=p)
    b.check("k"); b.save()
    clock.wall=10000;clock.mono=90
    # Wall-clock error at boot is indistinguishable from downtime.
    # Preserve the existing assumption, then ensure corrected reboot recovers.
    erroneous=TokenBucket(1,.125,snapshot_path=p)
    assert erroneous.check("k")[0]
    erroneous.save()
    clock.wall=1001;clock.mono=5
    corrected=TokenBucket(1,.125,snapshot_path=p)
    assert corrected.check("k")== (False,8)
    clock.mono+=8
    assert corrected.check("k") == (True,0)

def test_snapshot_debounce_uses_elapsed_clock(clock, tmp_path):
    p = tmp_path/"rate.json"
    b = TokenBucket(1,.125,snapshot_path=p,snapshot_interval_sec=5)
    b.check("k")
    before = p.read_bytes()
    clock.wall += 5000
    b.check("k")
    assert p.read_bytes() == before
    clock.mono += 5
    b.check("k")
    assert json.loads(p.read_text())["saved_at"] == 1005

def test_real_folder_preflight_recovers_after_future_snapshot(tmp_path):
    future = time.time() + 120
    (tmp_path/"rate_limit_state.json").write_text(json.dumps({
        "saved_at":future, "capacity":21600, "refill_per_sec":.25,
        "buckets":{"127.0.0.0/24":[0,future]},
    }))
    for base in _srv.server_processes(tmp_path, stub_calendars=True, egress_guard=True,
                                      RATE_LIMIT_PER_DAY="21600"):
        status,b,headers=_srv.request(base,"/api/anchor_folder","POST",b"{}",
                                     {"Content-Type":"application/json"})
        assert status == 429, (status,b)
        retry=json.loads(b)["retry_after_seconds"]
        assert 1 <= retry <= 5, retry
        assert headers["Retry-After"] == str(retry)
        assert headers["Cache-Control"] == "no-store"
        time.sleep(4.2)
        # Invalid input passes just the recovered preflight, never anchors.
        status, b, _ = _srv.request(base,"/api/anchor_folder","POST",b"{}",
                                     {"Content-Type":"application/json"})
        assert status == 400, (status,b)
