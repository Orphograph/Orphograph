"""A public receipt page must not say it is private.

The sentence used to sit in the static HTML of every /r/<id> page, including
receipts the API reports as public. The hidden attribute keeps it off screen,
but the words are still in the response a crawler, a link preview, or a
no-JS reader downloads. The page now ships an empty placeholder. The script
fills it only after the record says the viewer is the owner of a private receipt.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HTML = ROOT / "web" / "receipt.html"
JS = ROOT / "web" / "receipt.js"
SENTENCE = "This receipt is private. You are seeing it because you are signed in as its owner."

_DRIVER = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");
const rec = JSON.parse(process.argv[3]);
function mk() {
  return { hidden: true, textContent: "", className: "",
           classList: { add() {} },
           querySelector() { return null; },
           addEventListener() {} };
}
const els = new Map();
function el(sel) {
  if (!els.has(sel)) els.set(sel, mk());
  return els.get(sel);
}
const document = { querySelector: el, getElementById: (id) => el("#" + id),
                   querySelectorAll: () => [], createElement: () => mk() };
const ctx = vm.createContext({
  document, console, URLSearchParams, Intl, Date, encodeURIComponent,
  location: { pathname: "/not-a-receipt", hash: "", replace() {} },
  fetch: () => Promise.reject(new Error("unused")),
  navigator: {},
  window: { addEventListener() {} },
});
vm.runInContext(src, ctx);
ctx.renderVerdict(rec);
const node = el("#verdict-private");
process.stdout.write(JSON.stringify({ text: node.textContent, hidden: node.hidden }));
"""


def test_static_receipt_html_does_not_claim_the_page_is_private():
    html = HTML.read_text(encoding="utf-8")
    assert SENTENCE not in html
    assert 'id="verdict-private"' in html
    assert 'id="verdict-private" class="verdict-private" hidden' in html


def _banner(tmp_path: Path, rec: dict) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH: this check runs the real receipt.js")
    driver = tmp_path / "receipt_private_driver.js"
    driver.write_text(_DRIVER)
    proc = subprocess.run([node, str(driver), str(JS), json.dumps(rec)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_public_record_does_not_fill_the_private_banner(tmp_path):
    shown = _banner(tmp_path, {
        "private": False, "created_at": "2026-05-14T12:00:00Z",
        "status": "pending", "calendars_ok": 1, "calendars_total": 5,
    })
    assert shown["text"] == ""
    assert shown["hidden"] is True


def test_a_private_record_shows_the_owner_sentence(tmp_path):
    shown = _banner(tmp_path, {
        "private": True, "created_at": "2026-05-14T12:00:00Z",
        "status": "pending", "calendars_ok": 1, "calendars_total": 5,
    })
    assert shown["text"] == SENTENCE
    assert shown["hidden"] is False


@pytest.mark.parametrize("rec", [{}, {"private": None}, {"private": "false"}])
def test_missing_or_non_boolean_privacy_is_not_reported_as_private(tmp_path, rec):
    shown = _banner(tmp_path, {
        "created_at": "2026-05-14T12:00:00Z",
        "status": "pending", "calendars_ok": 1, "calendars_total": 5,
        **rec,
    })
    assert shown == {"text": "", "hidden": True}
