"""Confirmed payments are not browser returns.

The founder funnel counts a payment only from a verified Stripe webhook fact
or a settled x402 transfer with a transaction hash. These tests are the
cases that used to be wrong or invisible: a return with no payment, one
payment reported twice, test mode, a refund, an internal payer, and a repeat
that is only a repeat once 24 hours have passed since the first receipt.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import credits
import payment_facts
import stripe_webhook
import subscriptions
import x402

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
EMAIL = "payer-live@example.test"
INTERNAL_EMAIL = "payer-internal@example.test"
CUSTOMER = "cus_livepayer"
INTERNAL_CUSTOMER = "cus_internalpayer"
WALLET = "0x" + "ab" * 20
INTERNAL_WALLET = "0x" + "cd" * 20
TX_A = "0x" + "11" * 32
TX_B = "0x" + "22" * 32
TX_C = "0x" + "33" * 32


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ORPHO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ORPHO_PAYMENT_FACTS", str(tmp_path / "payment_facts.jsonl"))
    monkeypatch.delenv("ORPHO_INTERNAL_PAYERS_FILE", raising=False)
    monkeypatch.setattr(credits, "LEDGER_PATH", tmp_path / "credits.jsonl")
    monkeypatch.setattr(stripe_webhook, "PROCESSED_EVENTS_PATH", tmp_path / "processed.jsonl")
    monkeypatch.setattr(stripe_webhook, "PI_SESSION_MAP_PATH", tmp_path / "pi.jsonl")
    monkeypatch.setattr(subscriptions, "CUSTOMER_MAP", tmp_path / "customers.jsonl")
    monkeypatch.setattr(subscriptions, "SUB_LEDGER", tmp_path / "subs.jsonl")
    monkeypatch.setattr(stripe_webhook.mailer, "send_pack_claim_email", lambda *args, **kwargs: True)
    monkeypatch.setattr(stripe_webhook.mailer, "send_pack_gift_email", lambda *args, **kwargs: True)
    monkeypatch.setattr(stripe_webhook.mailer, "send_subscription_welcome_email", lambda *args, **kwargs: True)
    monkeypatch.setattr(stripe_webhook.mailer, "send_pack_clearing_email", lambda *args, **kwargs: True)
    return tmp_path


def _created(delta: timedelta = timedelta(0)) -> int:
    return int((NOW + delta).timestamp())


def _summary(**kwargs):
    return payment_facts.summarize(NOW, window_days=kwargs.get("window_days", 30))


def _handle(event: dict) -> dict:
    return stripe_webhook.handle_event(json.dumps(event).encode())


def _paid_session(event_id: str, pi: str, email: str = EMAIL, *, livemode: bool = True,
                  created: int | None = None, customer: str = CUSTOMER,
                  payment_status: str = "paid") -> dict:
    return {
        "id": event_id,
        "type": "checkout.session.completed",
        "livemode": livemode,
        "created": _created() if created is None else created,
        "data": {"object": {
            "id": "cs_" + pi,
            "payment_status": payment_status,
            "payment_intent": pi,
            "customer_email": email,
            "customer": customer,
            "mode": "payment",
        }},
    }


def _pi_succeeded(event_id: str, pi: str, *, livemode: bool = True, created: int | None = None,
                  email: str = EMAIL, customer: str = CUSTOMER) -> dict:
    return {
        "id": event_id,
        "type": "payment_intent.succeeded",
        "livemode": livemode,
        "created": _created() if created is None else created,
        "data": {"object": {
            "id": pi,
            "status": "succeeded",
            "receipt_email": email,
            "customer": customer,
            "latest_charge": "ch_" + pi,
        }},
    }


def _refund(event_id: str, pi: str, *, full: bool = True, livemode: bool = True,
            created: int | None = None) -> dict:
    amount = 2500
    return {
        "id": event_id,
        "type": "charge.refunded",
        "livemode": livemode,
        "created": _created() if created is None else created,
        "data": {"object": {
            "id": "ch_" + pi,
            "payment_intent": pi,
            "refunded": full,
            "amount": amount,
            "amount_refunded": amount if full else 400,
            "customer": CUSTOMER,
            "billing_details": {"email": EMAIL},
        }},
    }


def _assert_no_payer(summary: dict, *secrets: str) -> None:
    blob = json.dumps(summary)
    for secret in secrets:
        assert secret not in blob
    for note in summary["notes"]:
        for secret in secrets:
            assert secret not in note


def _x402_row(when: datetime, tx: str, payer: str, *, delivered: bool = False,
              receipt: str = "", network: str | None = None, settled: bool = True,
              ident: str | None = None) -> dict:
    return {
        "ts": int(when.timestamp()),
        "id": ident or tx,
        "receipt_id": receipt,
        "amount_atomic": "10000",
        "asset": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
        "network": network or x402.NETWORK_BASE_MAINNET,
        "tx_hash": tx,
        "payer": payer,
        "settled": settled,
        "delivered": delivered,
    }


def _write_x402(tmp_path: Path, rows: list[dict]) -> None:
    path = tmp_path / "x402_ledger.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_browser_return_without_a_payment_is_zero_paid(isolated):
    summary = _summary()
    assert summary["confirmed_live"] == 0
    assert summary["paid_net"] == 0
    assert summary["refunds"] == 0


def test_unpaid_checkout_session_is_not_a_payment(isolated):
    event = _paid_session("evt_unpaid", "pi_unpaid", payment_status="unpaid")
    assert payment_facts.observe_stripe_event(event) is False
    assert _summary()["confirmed_live"] == 0


def test_duplicate_webhook_for_the_same_payment_intent_is_one_paid(isolated):
    assert _handle(_pi_succeeded("evt_pi", "pi_one"))["ok"] is True
    minted = _handle(_paid_session("evt_cs", "pi_one"))
    assert minted.get("claim_code_minted") is True
    replay = _handle(_pi_succeeded("evt_pi", "pi_one"))
    assert replay.get("duplicate") == "evt_pi"
    # A charge.succeeded for the same payment_intent is the same payment.
    assert _handle({
        "id": "evt_ch",
        "type": "charge.succeeded",
        "livemode": True,
        "created": _created(),
        "data": {"object": {
            "id": "ch_pi_one",
            "payment_intent": "pi_one",
            "billing_details": {"email": EMAIL},
        }},
    })["ok"] is True
    summary = _summary()
    assert summary["confirmed_live"] == 1
    assert summary["paid_net"] == 1
    _assert_no_payer(summary, EMAIL, "pi_one", CUSTOMER, "ch_pi_one")


def test_test_mode_payment_is_excluded_from_live(isolated):
    assert _handle(_paid_session("evt_test", "pi_test", livemode=False))["ok"] is True
    assert _handle(_paid_session("evt_live", "pi_live", livemode=True))["ok"] is True
    summary = _summary()
    assert summary["confirmed_live"] == 1
    assert summary["paid_net"] == 1
    assert summary["test_mode_excluded"] == 1


def test_sepolia_x402_transfer_is_test_mode(isolated):
    _write_x402(isolated, [
        _x402_row(NOW - timedelta(days=1), TX_A, WALLET, network=x402.NETWORK_BASE_SEPOLIA),
        _x402_row(NOW - timedelta(days=1), TX_B, WALLET),
    ])
    summary = _summary()
    assert summary["confirmed_live"] == 1
    assert summary["test_mode_excluded"] == 1
    _assert_no_payer(summary, WALLET, TX_A, TX_B)


def test_full_refund_is_shown_separately_and_netted_out(isolated):
    assert _handle(_paid_session("evt_pay", "pi_refunded"))["ok"] is True
    refunded = _handle(_refund("evt_rf", "pi_refunded", full=True))
    assert refunded["ok"] is True
    summary = _summary()
    assert summary["confirmed_live"] == 1
    assert summary["refunds"] == 1
    assert summary["paid_net"] == 0
    assert summary["partial_refunds"] == 0


def test_partial_refund_stays_in_paid_and_is_shown_on_its_own(isolated):
    payment_facts.observe_stripe_event(_paid_session("evt_pay", "pi_partial"))
    payment_facts.observe_stripe_event(_refund("evt_rf", "pi_partial", full=False))
    summary = _summary()
    assert summary["confirmed_live"] == 1
    assert summary["paid_net"] == 1
    assert summary["refunds"] == 0
    assert summary["partial_refunds"] == 1


def test_refund_for_a_different_payment_is_not_subtracted(isolated):
    payment_facts.observe_stripe_event(_paid_session("evt_pay", "pi_kept"))
    payment_facts.observe_stripe_event(_refund("evt_rf", "pi_other", full=True))
    summary = _summary()
    assert summary["paid_net"] == 1
    assert summary["refunds"] == 0
    assert summary["refunds_unlinked"] == 1


def test_internal_payer_is_excluded(isolated, monkeypatch):
    exclusion = isolated / "internal_payers.json"
    exclusion.write_text(json.dumps({
        "wallets": [INTERNAL_WALLET.upper()],
        "emails": ["Payer-Internal@Example.test"],
        "customer_ids": [INTERNAL_CUSTOMER],
    }), encoding="utf-8")
    monkeypatch.setenv("ORPHO_INTERNAL_PAYERS_FILE", str(exclusion))
    payment_facts.observe_stripe_event(_paid_session(
        "evt_in_email", "pi_in_email", email=INTERNAL_EMAIL, customer="cus_otherone"))
    payment_facts.observe_stripe_event(_paid_session(
        "evt_in_cus", "pi_in_cus", email=EMAIL, customer=INTERNAL_CUSTOMER))
    payment_facts.observe_stripe_event(_paid_session(
        "evt_out", "pi_out", email=EMAIL, customer=CUSTOMER))
    _write_x402(isolated, [
        _x402_row(NOW - timedelta(days=1), TX_A, INTERNAL_WALLET),
        _x402_row(NOW - timedelta(days=1), TX_B, WALLET),
    ])
    summary = _summary()
    assert summary["internal_exclusion_applied"] is True
    assert summary["internal_excluded"] == 3
    assert summary["confirmed_live"] == 2
    assert summary["paid_net"] == 2
    _assert_no_payer(summary, INTERNAL_EMAIL, EMAIL, INTERNAL_CUSTOMER, CUSTOMER,
                     INTERNAL_WALLET, WALLET, TX_A, TX_B)


def test_missing_exclusion_file_excludes_nobody(isolated):
    summary = _summary()
    assert summary["internal_exclusion_applied"] is True
    assert summary["internal_excluded"] == 0
    example = Path(__file__).resolve().parent.parent / "config" / "internal_payers.example.json"
    parsed = json.loads(example.read_text(encoding="utf-8"))
    assert parsed == {"wallets": [], "emails": [], "customer_ids": []}
    assert "@" not in example.read_text(encoding="utf-8")
    ignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8")
    assert "config/internal_payers.json" in ignore


def test_unreadable_exclusion_file_is_not_measured(isolated, tmp_path, monkeypatch):
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    monkeypatch.setenv("ORPHO_INTERNAL_PAYERS_FILE", str(broken))
    payment_facts.observe_stripe_event(_paid_session(
        "evt_in", "pi_in", email=INTERNAL_EMAIL, customer=INTERNAL_CUSTOMER))
    summary = _summary()
    assert summary["internal_exclusion_applied"] is False
    assert summary["internal_excluded"] is None
    assert summary["confirmed_live"] == 1
    assert any("could not be read" in note for note in summary["notes"])


def test_paid_session_without_a_payment_object_is_not_counted(isolated):
    event = _paid_session("evt_bare", "pi_ignored")
    event["data"]["object"]["payment_intent"] = ""
    assert payment_facts.observe_stripe_event(event) is True
    summary = _summary()
    assert summary["confirmed_live"] == 0
    assert summary["unkeyed_not_counted"] == 1


def test_settled_x402_without_a_tx_hash_is_not_counted(isolated):
    row = _x402_row(NOW - timedelta(days=1), TX_A, WALLET)
    row["tx_hash"] = ""
    _write_x402(isolated, [row, _x402_row(NOW - timedelta(days=1), TX_B, WALLET, settled=False)])
    summary = _summary()
    assert summary["confirmed_live"] == 0
    assert summary["paid_net"] == 0
    assert summary["settled_without_tx"] == 1


def test_repeat_counts_only_a_distinct_payment_at_least_24h_after_delivery(isolated):
    first = NOW - timedelta(days=3)
    _write_x402(isolated, [
        _x402_row(first, TX_A, WALLET, delivered=False, receipt=""),
        _x402_row(first, TX_A, WALLET, delivered=True, receipt="r_test_receipt"),
        _x402_row(first + timedelta(hours=24) - timedelta(seconds=1), TX_B, WALLET),
        _x402_row(first + timedelta(hours=24), TX_C, WALLET),
        # Same transaction as the repeat, written twice. Still one payment.
        _x402_row(first + timedelta(hours=24), TX_C, WALLET),
    ])
    summary = _summary()
    assert summary["confirmed_live"] == 3
    assert summary["delivered_with_receipt"] == 1
    assert summary["repeats"] == 1
    assert summary["repeats_not_measured"] == 0
    _assert_no_payer(summary, WALLET, TX_A, TX_B, TX_C, "r_test_receipt")


def test_repeat_is_zero_when_the_second_payment_is_under_24h(isolated):
    first = NOW - timedelta(days=3)
    _write_x402(isolated, [
        _x402_row(first, TX_A, WALLET, delivered=True, receipt="r_test_receipt"),
        _x402_row(first + timedelta(hours=24) - timedelta(seconds=1), TX_B, WALLET),
    ])
    summary = _summary()
    assert summary["confirmed_live"] == 2
    assert summary["repeats"] == 0
    assert summary["repeats_not_measured"] == 0


def test_stripe_delivery_and_repeat_are_not_measured_without_a_receipt(isolated):
    payment_facts.observe_stripe_event(_paid_session(
        "evt_first", "pi_first", created=_created(timedelta(days=-3))))
    payment_facts.observe_stripe_event(_paid_session(
        "evt_second", "pi_second", created=_created(timedelta(days=-1))))
    summary = _summary()
    assert summary["confirmed_live"] == 2
    assert summary["paid_net"] == 2
    assert summary["delivered_with_receipt"] is None
    assert summary["delivery_not_measured"] == 2
    assert summary["repeats"] == 0
    assert summary["repeats_not_measured"] == 1
    assert "receipt" in summary["reasons"]["delivered_with_receipt"].lower()


def test_repeat_uses_a_receipt_older_than_the_window(isolated):
    first = NOW - timedelta(days=40)
    _write_x402(isolated, [
        _x402_row(first, TX_A, WALLET, delivered=True, receipt="r_old"),
        _x402_row(NOW - timedelta(days=1), TX_B, WALLET),
    ])
    summary = _summary()
    assert summary["confirmed_live"] == 1
    assert summary["repeats"] == 1


def test_fact_recorder_failure_does_not_block_delivery(isolated, monkeypatch):
    def boom(event):
        raise RuntimeError("disk")

    monkeypatch.setattr(payment_facts, "observe_stripe_event", boom)
    result = _handle(_paid_session("evt_still", "pi_still"))
    assert result.get("claim_code_minted") is True


def test_test_mode_refund_does_not_change_live_paid(isolated):
    payment_facts.observe_stripe_event(_paid_session("evt_live", "pi_live", livemode=True))
    payment_facts.observe_stripe_event(_paid_session("evt_test", "pi_test", livemode=False))
    payment_facts.observe_stripe_event(_refund("evt_rf", "pi_test", livemode=False))
    summary = _summary()
    assert summary["paid_net"] == 1
    assert summary["refunds"] == 0
    assert summary["test_mode_excluded"] == 1


def test_unreadable_facts_ledger_is_not_a_measured_zero(isolated, monkeypatch):
    blocked = isolated / "not-a-file"
    blocked.mkdir()
    monkeypatch.setenv("ORPHO_PAYMENT_FACTS", str(blocked))
    summary = _summary()
    assert summary["ledger_readable"] is False
    assert summary["confirmed_live"] == 0
    assert any("lower bound" in note for note in summary["notes"])


def test_mode_unknown_network_is_not_live(isolated):
    _write_x402(isolated, [
        _x402_row(NOW - timedelta(days=1), TX_A, WALLET, network="eip155:999999"),
    ])
    summary = _summary()
    assert summary["confirmed_live"] == 0
    assert summary["mode_unmeasured"] == 1
