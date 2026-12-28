"""The compact free-tier labels describe allowance, not a daily reset/balance."""
from __future__ import annotations

from contextlib import contextmanager
import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import _srv

ROOT = Path(__file__).resolve().parents[1]
FREE_RIBBON = "Free — 3 slots by default, refill over time"
FREE_BADGE = "Free tier · replenishing allowance"


def test_public_pricing_ribbon_matches_replenishing_allowance(tmp_path):
    with contextmanager(_srv.server_processes)(
            tmp_path, stub_calendars=True, egress_guard=True) as base:
        status, raw, _headers = _srv.request(base, "/pricing")
        assert status == 200
        page = raw.decode()
        match = re.search(r'<span class="pa-item"><strong>Free</strong>(.*?)</span>', page, re.S)
        assert match, "missing free tier ribbon"
        label = "Free " + html.unescape(match.group(1)).strip()
        assert label == FREE_RIBBON
        assert "3 slots per IP prefix" in page
        assert "every 8 hours, not at a daily reset" in page
        assert not (tmp_path / "stub_egress_blocked.jsonl").exists()


# Execute the shipped strip in a DOM-shaped Node VM. Only /api/me is mocked;
# no browser network, payments or real account/session data are involved.
_STATUSBAR_DRIVER = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const [src, payload] = process.argv.slice(1);
const data = JSON.parse(payload);
class El {
  constructor(tag) { this.tagName = tag; this.children = []; this.id = ""; }
  get firstChild() { return this.children[0] || null; }
  appendChild(child) { this.children.push(child); return child; }
  insertBefore(child, before) {
    const i = this.children.indexOf(before);
    this.children.splice(i < 0 ? this.children.length : i, 0, child);
    return child;
  }
  removeChild(child) { this.children.splice(this.children.indexOf(child), 1); }
  setAttribute() {}
  addEventListener() {}
}
const head = new El("head"), body = new El("body");
function find(root, id) {
  if (root.id === id) return root;
  for (const child of root.children) { const result = find(child, id); if (result) return result; }
  return null;
}
const document = {
  readyState: "complete", head, body,
  createElement: (tag) => new El(tag),
  getElementById: (id) => find(head, id) || find(body, id),
  querySelector: () => null,
};
const calls = [], cache = {};
const sessionStorage = {
  getItem: (key) => cache[key] ?? null,
  setItem: (key, value) => { cache[key] = value; },
  removeItem: (key) => { delete cache[key]; },
};
const window = {location: {pathname: "/pricing"}, addEventListener() {}};
const fetch = async (url, opts) => {
  calls.push([url, opts]);
  if (url !== "/api/me") throw new Error("unexpected fetch");
  return data === null
    ? {status: 401, ok: false}
    : {status: 200, ok: true, json: async () => data};
};
vm.runInNewContext(fs.readFileSync(src, "utf8"), {document, window, fetch, sessionStorage, Date});
setImmediate(() => {
  const strip = document.getElementById("orpho-statusbar");
  process.stdout.write(JSON.stringify({
    pills: strip ? strip.children.filter(x => (x.className || "").includes("ob-pill")).map(x => x.textContent) : [],
    mounted: Boolean(strip),
    styles: head.children.map(x => x.href),
    calls,
    cacheKeys: Object.keys(cache),
  }));
});
"""


@pytest.mark.parametrize("data,expected", [
    ({"email": "free@example.invalid", "signed_in": True, "plan": None,
      "subscription_active": False, "anchor_count": 0, "days_remaining": None},
     [FREE_BADGE, "0 anchors on this plan"]),
    ({"email": "paid@example.invalid", "signed_in": True, "plan": "Standing Order",
      "subscription_active": True, "anchor_count": 1, "days_remaining": 9},
     ["Standing Order · active", "1 anchor on this plan", "renews in 9d"]),
    (None, []),
], ids=["free", "paid", "anonymous"])
def test_statusbar_plan_label_and_existing_mount_behavior(data, expected):
    node = shutil.which("node")
    if not node:
        pytest.skip("node required for real statusbar script")
    proc = subprocess.run(
        [node, "-e", _STATUSBAR_DRIVER, str(ROOT / "web/statusbar.js"), json.dumps(data)],
        capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    assert got["calls"] == [["/api/me", {"credentials": "same-origin"}]]
    assert got["mounted"] is (data is not None)
    assert got["pills"] == expected
    assert got["styles"] == (["/statusbar.css?v=1"] if data is not None else [])
    assert got["cacheKeys"] == (["orpho_me_cache_v1"] if data is not None else [])
