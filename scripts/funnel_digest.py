#!/usr/bin/env python3
"""funnel_digest.py — autonomous weekly funnel digest to the founder.

Reads data/events.jsonl directly (no HTTP — runs in-process on the Fly
machine with the same filesystem the server uses), rolls up the same
four funnel events the /api/founder/funnel endpoint exposes
(drop_zone_visible, file_anchored, checkout_clicked,
checkout_returned_success), and emails a 7-day rollup with a 30-day
context block to the founder via the Resend transactional path.

Operational invariants:
  - 7-day window for the headline numbers; 30-day window for context.
  - Idempotent: refuses to re-send if `data/.funnel_digest_last_run`
    already contains today's ISO date. Writes that file on send success.
  - --dry-run prints the email body to stdout and never calls the mailer.
  - Pure stdlib. No third-party dependencies.
  - Transactional category — operational founder mail, not marketing.

Usage:
    python3 scripts/funnel_digest.py             # send (idempotent)
    python3 scripts/funnel_digest.py --dry-run   # print, never send

Designed to be invoked by `_start_funnel_digest_scheduler()` in
server/app.py once per week (Monday 14:00 UTC). Honors the
ORPHO_FUNNEL_DIGEST_DISABLED kill switch at the scheduler layer.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import html as _html
import json
import os
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "server"))

from funnel_rollup import (FUNNEL_EVENTS, read_snapshot, retained_from,
                           rollup as rollup_funnel, rollup_snapshot, window_complete)

DATA_DIR = REPO / "data"
EVENTS_PATH = DATA_DIR / "events.jsonl"
STATE_PATH = DATA_DIR / ".funnel_digest_last_run"

# Founder destination resolved at runtime from ORPHO_FOUNDER_EMAIL so the
# repo never carries a personal address in a deploy-eligible path. Fly
# secrets set this; local dev defaults to the brand mailbox.
FOUNDER_EMAIL = os.environ.get("ORPHO_FOUNDER_EMAIL", "hello@orphograph.com")

# Browser returns are activity, not confirmed sales.
EVENT_LABELS = {
    "drop_zone_visible": "Drop zone visible",
    "file_anchored": "File anchored",
    "checkout_clicked": "Checkout clicked",
    "checkout_returned_success": "Checkout return events",
}


def _rate(num: int, den: int) -> float | None:
    return round(100.0 * num / den, 1) if den else None


def _rate_text(value: float | None) -> str:
    return "not measured" if value is None else f"{value}%"


def _window_label(now_utc: _dt.datetime, days: int) -> str:
    start = now_utc - _dt.timedelta(days=days)
    return f"[{start.isoformat()}, {now_utc.isoformat()}) UTC"


def _daily_dates(now_utc: _dt.datetime):
    start = now_utc - _dt.timedelta(days=7)
    first = start.date()
    last = (now_utc - _dt.timedelta(microseconds=1)).date()
    for i in range((last - first).days + 1):
        day = first + _dt.timedelta(days=i)
        midnight = _dt.datetime.combine(day, _dt.time(), tzinfo=_dt.timezone.utc)
        partial = midnight < start or midnight + _dt.timedelta(days=1) > now_utc
        yield day.isoformat(), partial


def _compacted_note(kept_from: str) -> str:
    return (f"Note: the ledger was compacted to stay under its size cap. Rows "
            f"before the declared retention boundary {kept_from} may be missing, so "
            "a window extending before it is a lower bound, not a full count.")


def _kept_from(events_path: pathlib.Path) -> str | None:
    """oldest_kept_ts from the ledger's compaction marker (its first row)."""
    try:
        with events_path.open("rb") as f:
            first = json.loads(f.readline(4096) or b"null")
    except (OSError, ValueError):
        return None
    if isinstance(first, dict) and first.get("event") == "_compacted":
        return str(first.get("oldest_kept_ts") or "") or None
    return None


def _rollup(
    events_path: pathlib.Path,
    now_utc: _dt.datetime,
    window_days: int,
) -> tuple[dict[str, int], dict[str, dict[str, int]], int | None]:
    """Preserve the digest's existing triple; use the shared parser."""
    totals, per_day, scanned, _marker = rollup_funnel(events_path, now_utc, window_days)
    return totals, per_day, scanned


def _retention_marker(kept_from: str | None, marker_present: bool) -> dict | None:
    return {"oldest_kept_ts": kept_from} if marker_present or kept_from is not None else None


def _daily_coverage(day: str, partial: bool, marker: dict | None, now_utc: _dt.datetime) -> tuple[str, bool]:
    """Return label and whether recorded counts cover the day's report interval."""
    suffix = " (partial UTC day)" if partial else ""
    if marker is None:
        return suffix, True
    boundary = retained_from(marker)
    day_start = _dt.datetime.combine(_dt.date.fromisoformat(day), _dt.time(), tzinfo=_dt.timezone.utc)
    start = max(day_start, now_utc - _dt.timedelta(days=7))
    end = min(day_start + _dt.timedelta(days=1), now_utc)
    if boundary is None:
        return suffix + " (retention unknown)", False
    if start >= boundary:
        return suffix, True
    if end <= boundary:
        return suffix + " (before retained coverage)", False
    return suffix + " (partial retained day)", False


def _retention_note(marker: dict | None, kept_from: str | None) -> str | None:
    if marker is None:
        return None
    if retained_from(marker) is None:
        return "Retention boundary unknown after ledger compaction; counts are retained lower bounds, not full-window totals."
    return _compacted_note(kept_from)


def _format_text_body(
    now_utc: _dt.datetime,
    totals_7d: dict[str, int],
    per_day_7d: dict[str, dict[str, int]],
    totals_30d: dict[str, int],
    events_scanned: int | None,
    kept_from: str | None = None,
    marker_present: bool = False,
) -> str:
    marker = _retention_marker(kept_from, marker_present)
    complete_7d = window_complete(marker, now_utc - _dt.timedelta(days=7))
    complete_30d = window_complete(marker, now_utc - _dt.timedelta(days=30))
    rates_7d = {
        "visible_to_anchored": _rate(totals_7d["file_anchored"], totals_7d["drop_zone_visible"]) if complete_7d else None,
        "anchored_to_checkout": _rate(totals_7d["checkout_clicked"], totals_7d["file_anchored"]) if complete_7d else None,
    }

    lines: list[str] = []
    lines.append("Orphograph weekly funnel digest")
    lines.append(f"Week ending {now_utc.date().isoformat()}")
    lines.append("─" * 32)
    lines.append("")
    lines.append("Totals (last 7 days):")
    lines.append(_window_label(now_utc, 7))
    lines.append("Unit: recorded browser events, not unique people or payments.")
    if events_scanned is None:
        lines.append("Source unavailable: counts and ratios not measured.")
        lines.append("Paid conversion is not measured; checkout return events do not confirm payment.")
        return "\n".join(lines) + "\n"
    if not complete_7d:
        lines.append("7-day retained counts (lower bound); full-window ratios not measured.")
    lines.append(f"  Drop zone visible: {totals_7d['drop_zone_visible']}")
    lines.append(
        f"  File anchored:     {totals_7d['file_anchored']}  "
        f"(visible → anchored: {_rate_text(rates_7d['visible_to_anchored'])})"
    )
    lines.append(
        f"  Checkout clicked:  {totals_7d['checkout_clicked']}  "
        f"(anchored → checkout: {_rate_text(rates_7d['anchored_to_checkout'])})"
    )
    lines.append(f"  Checkout return events: {totals_7d['checkout_returned_success']}")
    lines.append("Paid conversion is not measured; checkout return events do not confirm payment.")
    lines.append("")
    lines.append("Daily series:")
    for day, partial in _daily_dates(now_utc):
        row = per_day_7d.get(day, {e: 0 for e in FUNNEL_EVENTS})
        suffix, complete_day = _daily_coverage(day, partial, marker, now_utc)
        if not complete_day and not any(row.values()):
            lines.append(f"  {day}  not measured{suffix}")
            continue
        lines.append(
            f"  {day}  visible={row['drop_zone_visible']}  "
            f"anchored={row['file_anchored']}  "
            f"checkout={row['checkout_clicked']}  "
            f"returns={row['checkout_returned_success']}"
            + suffix + (" (retained lower bound)" if not complete_day else "")
        )
    lines.append("")
    lines.append("30-day totals for context:")
    lines.append(_window_label(now_utc, 30))
    if not complete_30d:
        lines.append("30-day retained counts (lower bound); full-window counts not measured.")
    lines.append(f"  Drop zone visible: {totals_30d['drop_zone_visible']}")
    lines.append(f"  File anchored:     {totals_30d['file_anchored']}")
    lines.append(f"  Checkout clicked:  {totals_30d['checkout_clicked']}")
    lines.append(f"  Checkout return events: {totals_30d['checkout_returned_success']}")
    lines.append("")
    lines.append("─" * 32)
    lines.append(f"Source: data/events.jsonl on the Fly machine ({events_scanned} lines scanned)")
    note = _retention_note(marker, kept_from)
    if note:
        lines.append(note)
    return "\n".join(lines) + "\n"


def _format_html_body(
    now_utc: _dt.datetime,
    totals_7d: dict[str, int],
    per_day_7d: dict[str, dict[str, int]],
    totals_30d: dict[str, int],
    events_scanned: int | None,
    kept_from: str | None = None,
    marker_present: bool = False,
) -> str:
    marker = _retention_marker(kept_from, marker_present)
    complete_7d = window_complete(marker, now_utc - _dt.timedelta(days=7))
    complete_30d = window_complete(marker, now_utc - _dt.timedelta(days=30))
    rates_7d = {
        "visible_to_anchored": _rate(totals_7d["file_anchored"], totals_7d["drop_zone_visible"]) if complete_7d else None,
        "anchored_to_checkout": _rate(totals_7d["checkout_clicked"], totals_7d["file_anchored"]) if complete_7d else None,
    }

    def _row(label: str, count: int, rate_label: str = "", rate_val: float | None = None) -> str:
        rate_cell = (
            f"<td style=\"padding:4px 10px;text-align:right;color:#555;\">{rate_label}: {_rate_text(rate_val)}</td>"
            if rate_label
            else "<td></td>"
        )
        return (
            "<tr>"
            f"<td style=\"padding:4px 10px;\">{_html.escape(label)}</td>"
            f"<td style=\"padding:4px 10px;text-align:right;\"><b>{count}</b></td>"
            f"{rate_cell}"
            "</tr>"
        )

    daily_rows: list[str] = []
    for day, partial in _daily_dates(now_utc):
        row = per_day_7d.get(day, {e: 0 for e in FUNNEL_EVENTS})
        suffix, complete_day = _daily_coverage(day, partial, marker, now_utc)
        show_counts = complete_day or any(row.values())
        cells = "".join(f'<td style="padding:3px 10px;text-align:right;">{row[e] if show_counts else "not measured"}</td>' for e in FUNNEL_EVENTS)
        daily_rows.append(
            "<tr>"
            f'<td style="padding:3px 10px;font-family:monospace;">{day}{suffix}{" (retained lower bound)" if not complete_day and show_counts else ""}</td>'
            + cells + "</tr>"
        )

    html = []
    html.append(
        "<div style=\"font-family:Georgia,serif;color:#222;max-width:640px;\">"
    )
    html.append("<h2 style=\"margin:0 0 4px 0;\">Orphograph weekly funnel digest</h2>")
    html.append(f"<p style=\"margin:0 0 16px 0;color:#666;\">Week ending {now_utc.date().isoformat()}</p>")

    html.append("<h3 style=\"margin:16px 0 6px 0;\">Totals (last 7 days)</h3>")
    html.append(f"<p>{_window_label(now_utc, 7)}</p>")
    html.append("<p>Unit: recorded browser events, not unique people or payments.</p>")
    if events_scanned is None:
        html.append("<p>Source unavailable: counts and ratios not measured.</p>")
        html.append("<p>Paid conversion is not measured; checkout return events do not confirm payment.</p></div>")
        return "".join(html)
    if not complete_7d:
        html.append("<p>7-day retained counts (lower bound); full-window ratios not measured.</p>")
    html.append("<table style=\"border-collapse:collapse;width:100%;\">")
    html.append(_row("Drop zone visible", totals_7d["drop_zone_visible"]))
    html.append(_row("File anchored", totals_7d["file_anchored"], "visible &rarr; anchored", rates_7d["visible_to_anchored"]))
    html.append(_row("Checkout clicked", totals_7d["checkout_clicked"], "anchored &rarr; checkout", rates_7d["anchored_to_checkout"]))
    html.append(_row("Checkout return events", totals_7d["checkout_returned_success"]))
    html.append("</table>")
    html.append("<p>Paid conversion is not measured; checkout return events do not confirm payment.</p>")

    html.append("<h3 style=\"margin:20px 0 6px 0;\">Daily series</h3>")
    html.append("<table style=\"border-collapse:collapse;width:100%;font-size:13px;\">")
    html.append(
        "<tr style=\"background:#f5f5f0;\">"
        "<th style=\"padding:4px 10px;text-align:left;\">Date</th>"
        "<th style=\"padding:4px 10px;text-align:right;\">visible</th>"
        "<th style=\"padding:4px 10px;text-align:right;\">anchored</th>"
        "<th style=\"padding:4px 10px;text-align:right;\">checkout</th>"
        "<th style=\"padding:4px 10px;text-align:right;\">returns</th>"
        "</tr>"
    )
    html.extend(daily_rows)
    html.append("</table>")

    html.append("<h3 style=\"margin:20px 0 6px 0;\">30-day totals for context</h3>")
    html.append(f"<p>{_window_label(now_utc, 30)}</p>")
    if not complete_30d:
        html.append("<p>30-day retained counts (lower bound); full-window counts not measured.</p>")
    html.append("<table style=\"border-collapse:collapse;width:100%;\">")
    html.append(_row("Drop zone visible", totals_30d["drop_zone_visible"]))
    html.append(_row("File anchored", totals_30d["file_anchored"]))
    html.append(_row("Checkout clicked", totals_30d["checkout_clicked"]))
    html.append(_row("Checkout return events", totals_30d["checkout_returned_success"]))
    html.append("</table>")

    html.append(
        "<p style=\"margin-top:24px;color:#888;font-size:12px;\">"
        f"Source: data/events.jsonl on the Fly machine ({events_scanned} lines scanned)."
        "</p>"
    )
    note = _retention_note(marker, kept_from)
    if note:
        html.append("<p style=\"color:#b45309;font-size:12px;\">" + _html.escape(note) + "</p>")
    html.append("</div>")
    return "".join(html)


def _already_ran_today(state_path: pathlib.Path, today: _dt.date) -> bool:
    if not state_path.exists():
        return False
    try:
        return state_path.read_text(encoding="utf-8").strip() == today.isoformat()
    except OSError:
        return False


def _write_state(state_path: pathlib.Path, today: _dt.date) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(today.isoformat(), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="print the email body and never call the mailer",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="bypass the same-day idempotency guard (test sends only)",
    )
    args = ap.parse_args(argv)

    now_utc = _dt.datetime.now(_dt.timezone.utc)
    today = now_utc.date()
    week_ending = today

    if not args.dry_run and not args.force and _already_ran_today(STATE_PATH, today):
        sys.stderr.write(
            f"[funnel-digest] already sent on {today.isoformat()}; refusing to re-send\n"
        )
        return 0

    snapshot = read_snapshot(EVENTS_PATH)
    totals_7d, per_day_7d, scanned_7d, _ = rollup_snapshot(snapshot, now_utc, 7)
    totals_30d, _per_day_30d, scanned_30d, marker = rollup_snapshot(snapshot, now_utc, 30)
    events_scanned = (None if scanned_7d is None or scanned_30d is None
                      else scanned_30d)
    kept_from = marker.get("oldest_kept_ts") if marker else None

    subject = f"Orphograph weekly funnel digest — week ending {week_ending.isoformat()}"
    text_body = _format_text_body(
        now_utc=now_utc,
        totals_7d=totals_7d,
        per_day_7d=per_day_7d,
        totals_30d=totals_30d,
        events_scanned=events_scanned,
        kept_from=kept_from,
        marker_present=marker is not None,
    )
    html_body = _format_html_body(
        now_utc=now_utc,
        totals_7d=totals_7d,
        per_day_7d=per_day_7d,
        totals_30d=totals_30d,
        events_scanned=events_scanned,
        kept_from=kept_from,
        marker_present=marker is not None,
    )

    if args.dry_run:
        sys.stdout.write(f"SUBJECT: {subject}\n")
        sys.stdout.write(f"TO: {FOUNDER_EMAIL}\n")
        sys.stdout.write("---- TEXT ----\n")
        sys.stdout.write(text_body)
        sys.stdout.write("---- END ----\n")
        return 0

    try:
        import mailer  # type: ignore  # provided by server/ on sys.path
    except ImportError as exc:
        sys.stderr.write(f"[funnel-digest] cannot import mailer: {exc}\n")
        return 1

    try:
        ok = mailer._send(
            to=FOUNDER_EMAIL,
            subject=subject,
            text=text_body,
            html=html_body,
            transactional=True,
            category="weekly_digest",
        )
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[funnel-digest] send error: {type(exc).__name__}: {exc}\n")
        return 1

    if not ok:
        sys.stderr.write("[funnel-digest] mailer reported failure\n")
        return 1

    try:
        _write_state(STATE_PATH, today)
    except OSError as exc:
        sys.stderr.write(f"[funnel-digest] state write error: {exc}\n")
        # Send succeeded; surface as success and let the next-week run handle.
        return 0

    sys.stderr.write(f"[funnel-digest] sent to founder for week ending {week_ending.isoformat()}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
