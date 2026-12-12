"""Checkout return proves payment status only, not fulfillment.

Preserve delayed-method waiting guidance without naming a payment method.
A missing response, an unknown status, and no payment required are distinct
from an explicit paid status. Even a paid session does not confirm delivery.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

BUY_JS = Path(__file__).resolve().parent.parent / "web" / "buy.js"

_DRIVER = r"""
const fs = require("fs");
const vm = require("vm");
const [src, status, mode] = process.argv.slice(2);
function mk() {
  return { hidden: true, textContent: "", href: "", firstChild: null,
           removeAttribute() {}, removeChild() {}, appendChild(c) { return c; },
           querySelector(sel) { return el("settled:" + sel); } };
}
const els = new Map();
function el(sel) { if (!els.has(sel)) els.set(sel, mk()); return els.get(sel); }
const document = { querySelector: el, createElement: () => mk(),
                   createTextNode: (t) => ({ textContent: t }), addEventListener() {} };
const fetch = (url) => {
  if (status === "__offline") return Promise.reject(new Error("offline"));
  if (status === "__503") return Promise.resolve({ok: false});
  if (status === "__bad_json") return Promise.resolve({ok: true, json: async () => { throw new Error("bad JSON"); }});
  return Promise.resolve({ ok: true, json: async () => (
  { mode: mode || "payment", customer_email: "b@example.test", payment_status: status === "__missing" ? undefined : status }) });
};
const ctx = vm.createContext({ document, fetch, console, URLSearchParams,
  location: { search: "?stripe_session=cs_test_copy&status=success" },
  window: {} });
vm.runInContext(fs.readFileSync(src, "utf8"), ctx);
setTimeout(() => {
  process.stdout.write(JSON.stringify({
    h: el("settled:h1, h2").textContent, p: el("settled:p").textContent }));
}, 50);
"""


def _page(tmp_path: Path, status: str, mode: str = "payment") -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH: this check runs the real buy.js")
    driver = tmp_path / "buy_driver.js"
    driver.write_text(_DRIVER)
    proc = subprocess.run([node, str(driver), str(BUY_JS), status, mode],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)



def test_a_payment_still_clearing_is_told_it_takes_days(tmp_path):
    page = _page(tmp_path, "unpaid")
    assert page["h"] == "Payment not yet confirmed."
    assert "few business days" in page["p"] and "before trying to pay again" in page["p"]
    assert "few minutes" not in page["p"], page


@pytest.mark.parametrize("mode", ["payment", "subscription"])
def test_pending_names_no_payment_method_and_promises_no_delivery(tmp_path, mode):
    page = _page(tmp_path, "unpaid", mode)
    assert page["h"] == "Payment not yet confirmed.", page
    assert "bank" not in page["p"].lower(), page
    assert "few business days" in page["p"], page
    assert "Pack code" not in page["p"] and "welcome email" not in page["p"], page


@pytest.mark.parametrize("status", ["__offline", "__503", "__bad_json", "__missing", "new_status"])
def test_unavailable_or_unknown_status_is_not_a_success(tmp_path, status):
    page = _page(tmp_path, status)
    assert page["h"] == "Payment status is not confirmed yet.", page
    assert "before trying to pay again" in page["p"], page
    assert "email" not in page["p"], page


@pytest.mark.parametrize(("status", "heading"), [
    ("paid", "Payment confirmed."),
    ("no_payment_required", "No payment was required."),
])
def test_known_pack_status_does_not_claim_email_delivery(tmp_path, status, heading):
    page = _page(tmp_path, status)
    assert page["h"] == heading, page
    assert "Pack code" in page["p"] and "can’t confirm delivery" in page["p"], page


def test_paid_subscription_does_not_claim_activation_or_delivery(tmp_path):
    page = _page(tmp_path, "paid", mode="subscription")
    assert page["h"] == "Payment confirmed.", page
    assert "whether your plan is ready" in page["p"], page
    assert "Pack code" not in page["p"] and "welcome email" not in page["p"], page


def test_checkout_return_title_is_neutral_before_lookup(tmp_path):
    from _srv import request, server_processes

    for base in server_processes(tmp_path, stub_calendars=True, egress_guard=True):
        for path in ("/buy", "/buy?stripe_session=cs_test_copy&status=success"):
            status, body, headers = request(base, path, timeout=5)
            assert status == 200
            assert headers.get_content_type() == "text/html"
            assert "<title>Payment status — Orphograph</title>" in body.decode("utf-8")
            assert "<title>Payment confirmed" not in body.decode("utf-8")
