"""A temporary HTTP failure is not a safe signal to buy another attempt."""
from pathlib import Path
import re

PAGE = Path(__file__).resolve().parents[1] / "web/docs/api.html"

def unavailable_row():
    html = PAGE.read_text(encoding="utf-8")
    row = next(r for r in re.findall(r"<tr>.*?</tr>", html, flags=re.S) if "<td><code>503</code></td>" in r)
    return " ".join(re.sub(r"<[^>]+>", "", row).split())

def test_client_does_not_blanket_retry_anchor_writes():
    row = unavailable_row()
    assert "read-only requests" in row
    assert "reconcile the original attempt before resubmitting" in row
    assert "retry in ~60 s" not in row

def test_paid_authorization_and_timestamp_outcomes_stay_separate():
    row = unavailable_row()
    assert "do not sign a fresh payment authorization while settlement is unknown" in row
    assert "200" in row and "calendars_ok: 0" in row
    assert "no calendar accepted the hash" in row
