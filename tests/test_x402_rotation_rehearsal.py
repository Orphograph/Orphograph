"""Local recovery checks for Base recipient rotation; synthetic payments only."""
from contextlib import contextmanager
import pytest
import _srv
from test_x402_paid_anchor_route import (
    FIXTURE_ENV, HASH_A, PAID, CALENDARS_DOWN, _quote, _paid_payload, _header,
    _post, _settled_rows, _ledger_rows,
)

ENV = {**FIXTURE_ENV, "ORPHO_X402_NETWORK": "eip155:8453"}
NEW = "0x" + "7" * 40
SERVER = contextmanager(_srv.server_processes)


@pytest.mark.parametrize("previous", ["delivered", "held", "pending", "not_submitted"])
def test_exact_retry_after_recipient_change(tmp_path, previous):
    body = {"hash_hex": HASH_A, "client_label": "rotation-rehearsal"}
    marker = tmp_path / CALENDARS_DOWN
    with SERVER(tmp_path, stub_calendars=True, egress_guard=True, **ENV) as base:
        old = _paid_payload(_quote(base))
        h = _header(old)
        original_receipt = None
        if previous == "pending":
            old["payload"]["mock_outcome"] = "settle_pending"
            h = _header(old)
            assert _post(base, PAID, body, h)[0] == 503
        elif previous != "not_submitted":
            if previous == "held":
                marker.touch()
            first, _, result = _post(base, PAID, body, h)
            marker.unlink(missing_ok=True)
            assert first == 200 and bool(result.get("x402_payment_held")) is (previous == "held")
            original_receipt = result["receipt_id"]
    with SERVER(tmp_path, stub_calendars=True, egress_guard=True,
                **{**ENV, "ORPHO_X402_PAY_TO_ADDRESS": NEW}) as base:
        new_quote = _quote(base)
        assert new_quote["accepts"][0]["payTo"] == NEW
        rejected, _, _ = _post(base, PAID, {**body, "client_label": "different"}, h)
        assert rejected == 400
        status, _, result = _post(base, PAID, body, h)
        if previous in ("pending", "not_submitted"):
            assert status == 400 and "before signing" in result["hint"]
            assert not _settled_rows(tmp_path)
        else:
            assert status == 200 and not result.get("x402_payment_held")
            assert len(_settled_rows(tmp_path)) == 1
            assert sum(bool(row.get("delivered")) for row in _ledger_rows(tmp_path)) == 1
            if previous == "delivered":
                assert result["receipt_id"] == original_receipt and result["x402_replay"]
        # Ordinary new requests still follow the new terms.
        fresh = _paid_payload(new_quote, nonce="0x" + "49" * 32)
        fresh["payload"]["authorization"]["to"] = NEW
        assert _post(base, PAID, body, _header(fresh))[0] == 200
    assert not (tmp_path / "stub_egress_blocked.jsonl").exists()
