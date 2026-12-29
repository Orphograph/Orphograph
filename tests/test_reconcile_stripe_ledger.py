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
