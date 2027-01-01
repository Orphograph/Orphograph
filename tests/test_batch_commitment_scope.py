"""A batch success count is not a count of calendar-accepted or Bitcoin proofs."""
from pathlib import Path
import json

import pytest
import _srv

ROOT = Path(__file__).resolve().parents[1]
ROUTE = "/api/anchor/batch"
ALL = "a,b,alice,finney,btc"


@pytest.mark.parametrize(("fails", "accepts"), [(ALL, 0), ("a,b,alice,finney", 1)])
def test_wire_counts_recorded_items_not_calendar_acceptances(tmp_path, fails, accepts):
    for base in _srv.server_processes(tmp_path, stub_calendars=True, fail_calendars=fails, egress_guard=True):
        code, batch = _srv.post_json(base, ROUTE, {"hashes": [
            {"hash_hex": "3" * 64}, {"hash_hex": "not-a-digest"}]})
        assert code == 200 and batch["ok"] is True
        assert (batch["submitted"], batch["succeeded"], batch["failed"]) == (2, 1, 1)
        recorded, rejected = batch["results"]
        assert recorded["ok"] is True and recorded["receipt_id"]
        assert recorded["calendars_ok"] == accepts
        assert rejected["ok"] is False and "receipt_id" not in rejected
        code, stored = _srv.get_json(base, "/api/receipt/" + recorded["receipt_id"])
        assert code == 200 and stored["bitcoin_attested"] is False
        assert not list(tmp_path.rglob("stub_egress_blocked.jsonl"))


def test_batch_public_contract_describes_zero_calendar_success():
    spec = json.loads((ROOT / "web/openapi.json").read_text())
    op = spec["paths"][ROUTE]["post"]
    html = (ROOT / "web/docs/api.html").read_text().split('id="post-api-anchor-batch"', 1)[1].split("</section>", 1)[0]
    for surface in (op["responses"]["200"]["description"], html):
        assert "no calendar accepted" in surface
        assert "does not establish Bitcoin confirmation" in surface
    success = spec["components"]["schemas"]["BatchAnchorSuccess"]["properties"]
    assert "no calendar accepted" in success["calendars_ok"]["description"]
