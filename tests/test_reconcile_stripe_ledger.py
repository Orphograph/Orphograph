"""test_reconcile_stripe_ledger.py — unit tests for the Stripe/ledger reconciler.

All Stripe calls are mocked via unittest.mock.patch on urllib.request.urlopen
inside the reconcile module — we NEVER hit the real Stripe API.

Run with:  pytest -p no:anchorpy tests/test_reconcile_stripe_ledger.py
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts" / "reconcile_stripe_ledger.py"


def _load_module():
    """Load scripts/reconcile_stripe_ledger.py as an importable module."""
    spec = importlib.util.spec_from_file_location(
        "reconcile_stripe_ledger", str(SCRIPT_PATH),
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["reconcile_stripe_ledger"] = mod
    spec.loader.exec_module(mod)
    return mod


reconcile = _load_module()


def _mock_resp(payload: dict) -> MagicMock:
    """Build a context-manager mock that mimics urlopen's response."""
    body = json.dumps(payload).encode("utf-8")
    m = MagicMock()
    m.__enter__ = MagicMock(return_value=MagicMock(read=MagicMock(return_value=body)))
    m.__exit__ = MagicMock(return_value=False)
    return m


def _make_event(event_type: str, session_id: str, event_id: str = "evt_x") -> dict:
    if event_type == "checkout.session.completed":
        return {
            "id": event_id,
            "type": event_type,
            "data": {"object": {"id": session_id}},
        }
    # charge.refunded / charge.dispute.created — put session id on metadata
    return {
        "id": event_id,
        "type": event_type,
        "data": {
            "object": {
                "metadata": {"checkout_session_id": session_id},
            }
        },
    }


def _build_responses(events_by_type: dict[str, list[dict]]) -> list[MagicMock]:
    """One non-paginated response per event-type fetched, in fetch_events order."""
    responses: list[MagicMock] = []
    for et in reconcile.EVENT_TYPES:
        responses.append(_mock_resp({
            "data": events_by_type.get(et, []),
            "has_more": False,
        }))
    return responses


def _write_ledger(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


# ----------------------------------------------------------- test 1: clean


def test_clean_state_exit_zero(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    report_dir = tmp_path / "out"

    _write_ledger(ledger, [
        {"claim_code": "pk_a", "credits_delta": 10, "source": "stripe:cs_1"},
        {"claim_code": "pk_b", "credits_delta": 10, "source": "stripe:cs_2"},
        {"claim_code": "pk_c", "credits_delta": 10, "source": "stripe:cs_3"},
    ])

    responses = _build_responses({
        "checkout.session.completed": [
            _make_event("checkout.session.completed", "cs_1", "evt_1"),
            _make_event("checkout.session.completed", "cs_2", "evt_2"),
            _make_event("checkout.session.completed", "cs_3", "evt_3"),
        ],
    })

    with patch.object(reconcile.urllib.request, "urlopen", side_effect=responses):
        code, report_path = reconcile.run(
            secret_key="sk_test_dummy",
            ledger_path=ledger,
            report_dir=report_dir,
        )

    assert code == 0
    text = report_path.read_text()
    assert "OK — no drift" in text
    assert "LOST credits (paid, no grant): 0" in text
    assert "GHOST credits (granted, no payment): 0" in text
    assert "LEAK credits (refund/dispute, no revoke): 0" in text


# ----------------------------------------------------------- test 2: lost


def test_lost_credit_flagged(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    report_dir = tmp_path / "out"

    # Empty ledger.
    _write_ledger(ledger, [])

    responses = _build_responses({
        "checkout.session.completed": [
            _make_event("checkout.session.completed", "cs_LOST", "evt_lost"),
        ],
    })

    with patch.object(reconcile.urllib.request, "urlopen", side_effect=responses):
        code, report_path = reconcile.run(
            secret_key="sk_test_dummy",
            ledger_path=ledger,
            report_dir=report_dir,
        )

    assert code == 1
    text = report_path.read_text()
    assert "DRIFT DETECTED" in text
    assert "LOST credits (paid, no grant): 1" in text
    assert "cs_LOST" in text


# ----------------------------------------------------------- test 3: ghost


def test_ghost_credit_flagged(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    report_dir = tmp_path / "out"

    # Ledger claims a stripe session that Stripe never returns.
    _write_ledger(ledger, [
        {"claim_code": "pk_g", "credits_delta": 10, "source": "stripe:cs_GHOST"},
    ])

    responses = _build_responses({})  # Stripe returns zero events for all types.

    with patch.object(reconcile.urllib.request, "urlopen", side_effect=responses):
        code, report_path = reconcile.run(
            secret_key="sk_test_dummy",
            ledger_path=ledger,
            report_dir=report_dir,
        )

    assert code == 1
    text = report_path.read_text()
    assert "DRIFT DETECTED" in text
    assert "GHOST credits (granted, no payment): 1" in text
    assert "stripe:cs_GHOST" in text


# ----------------------------------------------------------- test 4: leak


def test_refund_without_revocation_flagged(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    report_dir = tmp_path / "out"

    # 1 grant entry, no revoke entry.
    _write_ledger(ledger, [
        {"claim_code": "pk_r", "credits_delta": 10, "source": "stripe:cs_REFUND"},
    ])

    responses = _build_responses({
        "checkout.session.completed": [
            _make_event("checkout.session.completed", "cs_REFUND", "evt_pay"),
        ],
        "charge.refunded": [
            _make_event("charge.refunded", "cs_REFUND", "evt_ref"),
        ],
    })

    with patch.object(reconcile.urllib.request, "urlopen", side_effect=responses):
        code, report_path = reconcile.run(
            secret_key="sk_test_dummy",
            ledger_path=ledger,
            report_dir=report_dir,
        )

    assert code == 1
    text = report_path.read_text()
    assert "DRIFT DETECTED" in text
    assert "LEAK credits (refund/dispute, no revoke): 1" in text
    assert "stripe-refund:cs_REFUND" in text
    assert "evt_ref" in text


# ----------------------------------------------------------- test 5: leak resolved


def test_refund_with_revocation_clean(tmp_path: Path) -> None:
    """Bonus sanity: when a matching revoke row exists, the leak clears."""
    ledger = tmp_path / "credit_ledger.jsonl"
    report_dir = tmp_path / "out"

    _write_ledger(ledger, [
        {"claim_code": "pk_r", "credits_delta": 10, "source": "stripe:cs_REFUND"},
        {"claim_code": "pk_r", "credits_delta": -10, "source": "stripe-refund:cs_REFUND"},
    ])

    responses = _build_responses({
        "checkout.session.completed": [
            _make_event("checkout.session.completed", "cs_REFUND", "evt_pay"),
        ],
        "charge.refunded": [
            _make_event("charge.refunded", "cs_REFUND", "evt_ref"),
        ],
    })

    with patch.object(reconcile.urllib.request, "urlopen", side_effect=responses):
        code, _ = reconcile.run(
            secret_key="sk_test_dummy",
            ledger_path=ledger,
            report_dir=report_dir,
        )

    assert code == 0


def test_the_report_reads_the_ledger_like_balance_does(tmp_path: Path) -> None:
    """correlate() parsed deltas itself: "10.0" (which balance() reads as 10)
    and a non-string source crashed the whole drift report."""
    ledger = tmp_path / "credit_ledger.jsonl"
    ledger.write_text("\n".join(json.dumps(r) for r in [
        {"claim_code": "pk_a", "credits_delta": "10.0", "source": "stripe:cs_ok"},
        {"claim_code": "pk_b", "credits_delta": 1, "source": 5},
        ["not", "a", "row"],
    ]) + "\n")
    rows = reconcile.load_ledger_rows(ledger)
    assert len(rows) == 2
    result = reconcile.correlate([], rows)
    assert isinstance(result, dict)



# A complete Stripe scan is required before any clean/no-drift report.
def _subscription_event(event_id: str) -> dict:
    event = _make_event("checkout.session.completed", "cs_" + event_id, event_id)
    event["data"]["object"]["mode"] = "subscription"
    return event


def _no_events() -> dict:
    return {"data": [], "has_more": False}


@pytest.mark.parametrize("pages", [
    [None],
    [[]],
    [{}],
    [{"has_more": False}],
    [{"data": None, "has_more": False}],
    [{"data": {}, "has_more": False}],
    [{"data": [], "has_more": None}],
    [{"data": []}],
    [{"data": [], "has_more": "false"}],
    [{"data": [], "has_more": 0}],
    [{"data": [], "has_more": True}],
    [{"data": [None], "has_more": False}],
    [{"data": [{"type": "checkout.session.completed"}], "has_more": False}],
    [{"data": [_subscription_event("")], "has_more": True}],
    [{"data": [{"id": 7, "type": "checkout.session.completed"}], "has_more": False}],
    [{"data": [_subscription_event(" ")], "has_more": False}],
    [{"data": [_make_event("charge.refunded", "cs_wrong", "evt_wrong")], "has_more": False}],
    [{"data": [{"id": "evt_missing_payload", "type": "checkout.session.completed"}],
      "has_more": False}],
    [{"data": [{"id": "evt_missing_object", "type": "checkout.session.completed", "data": {}}],
      "has_more": False}],
    [{"data": [{"id": "evt_bad_object", "type": "checkout.session.completed", "data": {"object": []}}],
      "has_more": False}],
    [{"data": [_subscription_event("evt_dup"), _subscription_event("evt_dup")],
      "has_more": False}],
    [{"data": [_subscription_event("evt_dup")], "has_more": True},
     {"data": [_subscription_event("evt_dup")], "has_more": False}],
    [{"data": [_subscription_event("evt_first")], "has_more": True},
     {"data": [], "has_more": True}],
    [{"data": [_subscription_event("evt_first")], "has_more": True},
     {"data": [_subscription_event("evt_first")], "has_more": True}],
], ids=[
    "null-envelope", "list-envelope", "missing-envelope-fields", "missing-data",
    "null-data", "wrong-data-type", "null-has-more", "missing-has-more",
    "string-has-more", "numeric-has-more", "empty-continuation", "non-object-event",
    "missing-id", "empty-cursor", "wrong-id-type", "blank-id", "wrong-event-type",
    "missing-event-data", "missing-event-object", "wrong-event-object-type",
    "duplicate-in-page", "duplicate-across-pages", "later-empty-continuation",
    "repeated-cursor",
])
def test_incomplete_stripe_scan_fails_closed(tmp_path: Path, pages: list[dict]) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    report_dir = tmp_path / "out"
    _write_ledger(ledger, [])
    # Additional terminal empty responses keep the baseline's accidental
    # fallthrough deterministic without real API calls.
    responses = [_mock_resp(p) for p in pages + [_no_events()] * 6]
    with patch.object(reconcile.urllib.request, "urlopen", side_effect=responses):
        code, _ = reconcile.run("sk_test_dummy", ledger, report_dir)
    assert code == 2
    assert not report_dir.exists()


def test_stripe_pagination_cap_with_more_events_fails_closed(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    report_dir = tmp_path / "out"
    _write_ledger(ledger, [])
    pages = [{"data": [_subscription_event(f"evt_{i}")], "has_more": True}
             for i in range(100)]
    responses = [_mock_resp(p) for p in pages + [_no_events()] * 4]
    with patch.object(reconcile.urllib.request, "urlopen", side_effect=responses) as api:
        code, _ = reconcile.run("sk_test_dummy", ledger, report_dir)
    assert code == 2
    assert api.call_count == 100
    assert not report_dir.exists()


def test_duplicate_event_id_across_type_queries_fails_closed(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    report_dir = tmp_path / "out"
    _write_ledger(ledger, [])
    pages = [
        {"data": [_subscription_event("evt_same")], "has_more": False},
        _no_events(), _no_events(),
        {"data": [_make_event("charge.refunded", "cs_ref", "evt_same")],
         "has_more": False},
        _no_events(),
    ]
    with patch.object(reconcile.urllib.request, "urlopen",
                      side_effect=[_mock_resp(p) for p in pages]):
        code, _ = reconcile.run("sk_test_dummy", ledger, report_dir)
    assert code == 2
    assert not report_dir.exists()


def test_valid_empty_terminal_pages_are_complete(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    _write_ledger(ledger, [])
    with patch.object(reconcile.urllib.request, "urlopen",
                      side_effect=_build_responses({})) as api:
        code, report = reconcile.run("sk_test_dummy", ledger, tmp_path / "out")
    assert api.call_count == len(reconcile.EVENT_TYPES)
    assert code == 0
    assert "OK — no drift" in report.read_text()


def test_multipage_stripe_scan_uses_exact_cursor_and_checks_later_event(tmp_path: Path) -> None:
    from urllib.parse import parse_qs, urlsplit

    ledger = tmp_path / "credit_ledger.jsonl"
    _write_ledger(ledger, [])
    pages = [
        {"data": [_subscription_event("evt_first")], "has_more": True},
        {"data": [_make_event("checkout.session.completed", "cs_second", "evt_second")],
         "has_more": True},
        _no_events(),
    ] + [_no_events()] * 4
    with patch.object(reconcile.urllib.request, "urlopen",
                      side_effect=[_mock_resp(p) for p in pages]) as api:
        code, report = reconcile.run("sk_test_dummy", ledger, tmp_path / "out")
    queries = [parse_qs(urlsplit(call.args[0].full_url).query)
               for call in api.call_args_list]
    assert "starting_after" not in queries[0]
    assert queries[1]["starting_after"] == ["evt_first"]
    assert queries[2]["starting_after"] == ["evt_second"]
    assert "starting_after" not in queries[3]  # reset for next type
    assert code == 1
    assert "cs_second" in report.read_text()
    assert "LOST credits (paid, no grant): 1" in report.read_text()


def test_page_cap_allows_complete_hundredth_page(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    _write_ledger(ledger, [])
    pages = [{"data": [_subscription_event(f"evt_{i}")], "has_more": i < 99}
             for i in range(100)] + [_no_events()] * 4
    with patch.object(reconcile.urllib.request, "urlopen",
                      side_effect=[_mock_resp(p) for p in pages]) as api:
        code, report = reconcile.run("sk_test_dummy", ledger, tmp_path / "out")
    assert api.call_count == 104
    assert code == 0
    assert "OK — no drift" in report.read_text()


def test_main_does_not_claim_report_written_after_stripe_failure(tmp_path: Path, capsys) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    report_dir = tmp_path / "out"
    _write_ledger(ledger, [])
    with (
        patch.dict(reconcile.os.environ, {"STRIPE_SECRET_KEY": "sk_test_dummy"}),
        patch.object(reconcile, "LEDGER_PATH", ledger),
        patch.object(reconcile, "REPORT_DIR", report_dir),
        patch.object(reconcile.urllib.request, "urlopen",
                     side_effect=reconcile.urllib.error.URLError("synthetic failure")),
    ):
        assert reconcile.main([]) == 2
    error = capsys.readouterr().err
    assert "network error reaching Stripe" in error
    assert "report written" not in error
    assert not report_dir.exists()



# Required ledger presence and the documented Events retention window are
# source-admission gates, separate from the existing correlation policy.
def test_missing_required_ledger_cannot_be_reported_clean(tmp_path: Path, capsys) -> None:
    report_dir = tmp_path / "out"
    with patch.object(reconcile.urllib.request, "urlopen", side_effect=_build_responses({})):
        code, _ = reconcile.run("sk_test_dummy", tmp_path / "missing.jsonl", report_dir)
    assert code == 2
    assert not report_dir.exists()
    assert "ledger" in capsys.readouterr().err.lower()


def test_unreadable_required_ledger_cannot_be_reported_clean(tmp_path: Path, capsys) -> None:
    report_dir = tmp_path / "out"
    ledger = tmp_path / "directory-not-file"
    ledger.mkdir()
    with patch.object(reconcile.urllib.request, "urlopen", side_effect=_build_responses({})):
        code, _ = reconcile.run("sk_test_dummy", ledger, report_dir)
    assert code == 2
    assert not report_dir.exists()
    assert "ledger" in capsys.readouterr().err.lower()


def test_ledger_permission_error_is_not_clean(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    _write_ledger(ledger, [])
    actual_open = Path.open

    def denied(path, *args, **kwargs):
        if path == ledger:
            raise PermissionError("synthetic denied read")
        return actual_open(path, *args, **kwargs)

    report_dir = tmp_path / "out"
    with (
        patch.object(reconcile.urllib.request, "urlopen", side_effect=_build_responses({})),
        patch.object(Path, "open", denied),
    ):
        code, _ = reconcile.run("sk_test_dummy", ledger, report_dir)
    assert code == 2
    assert not report_dir.exists()


def test_invalid_utf8_ledger_is_not_clean(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    ledger.write_bytes(b"\xff\n")
    report_dir = tmp_path / "out"
    with patch.object(reconcile.urllib.request, "urlopen", side_effect=_build_responses({})):
        code, _ = reconcile.run("sk_test_dummy", ledger, report_dir)
    assert code == 2
    assert not report_dir.exists()


def test_missing_ledger_does_not_overwrite_old_same_day_report(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    report_dir = tmp_path / "out"
    report_dir.mkdir()
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    old_report = report_dir / f"reconciliation_{now.date().isoformat()}.md"
    old_report.write_text("prior successfully generated report\n", encoding="utf-8")
    with patch.object(reconcile.urllib.request, "urlopen", side_effect=_build_responses({})):
        code, _ = reconcile.run("sk_test_dummy", tmp_path / "missing.jsonl", report_dir, now=now)
    assert code == 2
    assert old_report.read_text() == "prior successfully generated report\n"


def test_ordinary_optional_ledger_reader_retains_missing_as_empty(tmp_path: Path) -> None:
    import credits

    missing = tmp_path / "missing.jsonl"
    assert list(credits.iter_ledger_rows(missing)) == []
    with pytest.raises(FileNotFoundError):
        list(credits.iter_ledger_rows(missing, required=True))


def test_required_ledger_uses_same_ordinary_row_parser(tmp_path: Path) -> None:
    import credits

    ledger = tmp_path / "credit_ledger.jsonl"
    ledger.write_text('torn JSON\n[]\n{"claim_code":"pk_demo","credits_delta":"2.0"}\n',
                      encoding="utf-8")
    ordinary = list(credits.iter_ledger_rows(ledger))
    assert reconcile.load_ledger_rows(ledger) == ordinary == [
        {"claim_code": "pk_demo", "credits_delta": "2.0"}
    ]


@pytest.mark.parametrize("window_days", [0, -1, 31, 10000, True, 7.0, "7", None])
def test_invalid_stripe_event_window_refused_before_network(tmp_path: Path, window_days) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    _write_ledger(ledger, [])
    report_dir = tmp_path / "out"
    with patch.object(reconcile.urllib.request, "urlopen", side_effect=_build_responses({})) as api:
        code, _ = reconcile.run("sk_test_dummy", ledger, report_dir, window_days=window_days)
    assert code == 2
    api.assert_not_called()
    assert not report_dir.exists()


@pytest.mark.parametrize("window_days", [1, 30])
def test_valid_nominal_stripe_event_window_bounds_are_preserved(tmp_path: Path, window_days: int) -> None:
    from datetime import datetime, timedelta, timezone
    from urllib.parse import parse_qs, urlsplit

    ledger = tmp_path / "credit_ledger.jsonl"
    _write_ledger(ledger, [])
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    with patch.object(reconcile.urllib.request, "urlopen", side_effect=_build_responses({})) as api:
        code, report = reconcile.run("sk_test_dummy", ledger, tmp_path / "out",
                                     window_days=window_days, now=now)
    expected_since = str(int((now - timedelta(days=window_days)).timestamp()))
    queries = [parse_qs(urlsplit(call.args[0].full_url).query)
               for call in api.call_args_list]
    assert len(queries) == len(reconcile.EVENT_TYPES)
    assert all(q["created[gte]"] == [expected_since] for q in queries)
    assert code == 0
    assert f"Window: last {window_days} day(s)" in report.read_text()


def test_malformed_window_env_is_configuration_error_not_import_crash(tmp_path: Path) -> None:
    ledger = tmp_path / "credit_ledger.jsonl"
    _write_ledger(ledger, [])
    report_dir = tmp_path / "out"
    spec = importlib.util.spec_from_file_location("reconcile_bad_window", str(SCRIPT_PATH))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(reconcile.os.environ, {
        "ORPHO_RECONCILE_WINDOW_DAYS": "not_an_integer",
        "STRIPE_SECRET_KEY": "sk_test_dummy",
        "ORPHO_CREDIT_LEDGER": str(ledger),
        "ORPHO_RECONCILE_DIR": str(report_dir),
    }):
        spec.loader.exec_module(mod)
        with patch.object(mod.urllib.request, "urlopen", side_effect=_build_responses({})) as api:
            code = mod.main([])
    assert code == 2
    api.assert_not_called()
    assert not report_dir.exists()


def test_required_ledger_read_does_not_depend_on_preflight_exists(tmp_path: Path) -> None:
    import credits

    ledger = tmp_path / "credit_ledger.jsonl"
    _write_ledger(ledger, [])
    actual_exists = Path.exists
    actual_open = Path.open
    opened = []

    def no_preflight(path):
        if path == ledger:
            raise AssertionError("required read must not check existence first")
        return actual_exists(path)

    def count_open(path, *args, **kwargs):
        if path == ledger:
            opened.append(path)
        return actual_open(path, *args, **kwargs)

    with patch.object(Path, "exists", no_preflight), patch.object(Path, "open", count_open):
        assert list(credits.iter_ledger_rows(ledger, required=True)) == []
    assert opened == [ledger]
