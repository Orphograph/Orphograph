// buy.js — post-Stripe-Checkout confirmation for /buy.
//
// WHAT THIS IS, AND WHY THE NAME IS CONFUSING. Until 2026-09-19 this file and
// web/buy.html served TWO URLs on one document:
//
//   /buy?stripe_session=cs_…   the card buyer's confirmation page, which is
//                              what server/app.py builds as Stripe's
//                              success_url, reached from the homepage CTA
//   /buy/<btc_order_id>        a per-order page on the direct on-chain BTC
//                              rail, served by a startswith("/buy/") route
//
// The BTC rail was retired. Only the SECOND of those was ever part of it: the
// `/buy/` prefix answers 410 Gone, and every BTC branch is gone from this
// file — no order polling, no address, no sat amount, no wallet deep link.
//
// Deleting the whole file took the card confirmation with it and left paying
// customers on a 410. Restored deliberately, card-only.
//
// textContent only — strict CSP, no innerHTML.

"use strict";

function $(sel) { return document.querySelector(sel); }

// Stripe appends query strings, never path segments:
//   ?stripe_session=cs_…&status=success   on success
//   ?stripe=canceled                      on cancel
function stripeSessionFromUrl() {
  return new URLSearchParams(location.search).get("stripe_session") || "";
}

function stripeWasCanceled() {
  return new URLSearchParams(location.search).get("stripe") === "canceled";
}

function showError(message) {
  const loading = $("#loading");
  if (loading) loading.hidden = true;
  const err = $("#error");
  if (err) err.hidden = false;
  const msg = $("#error-message");
  if (msg) msg.textContent = message;
}

async function showStripeConfirmation(sessionId) {
  const loading = $("#loading");
  if (loading) loading.hidden = true;
  const settledEl = $("#settled");
  if (!settledEl) return;
  settledEl.hidden = false;

  // Historical event name: this counts a browser return, not a payment.
  if (typeof window !== "undefined" && typeof window.orphoEvent === "function") {
    try { window.orphoEvent("checkout_returned_success"); } catch (e) { /* no-op */ }
  }

  let mode = "";
  let paymentStatus = "";
  try {
    const r = await fetch("/api/stripe/session?id=" + encodeURIComponent(sessionId));
    if (r.ok) {
      const j = await r.json();
      mode = (j && j.mode) || "";
      paymentStatus = (j && j.payment_status) || "";
    }
  } catch (e) { /* fall back to the generic copy below */ }

  const h = settledEl.querySelector("h1, h2");
  const p = settledEl.querySelector("p");
  const a = $("#next-link");

  if (a) {
    a.textContent = "Open your account →";
    a.href = "/account";
  }

  if (paymentStatus === "unpaid") {
    if (h) h.textContent = "Payment not yet confirmed.";
    if (p) p.textContent =
      "Payments of this kind can take a few business days to clear. " +
      "Check your account or refresh this page later before trying to pay again.";
    return;
  }

  if (paymentStatus !== "paid" && paymentStatus !== "no_payment_required") {
    if (h) h.textContent = "We can’t confirm payment status yet.";
    if (p) p.textContent =
      "Check your account or refresh this page later before trying to pay again.";
    return;
  }

  if (h) h.textContent = paymentStatus === "paid"
    ? "Payment confirmed."
    : "No payment was required.";

  if (mode === "subscription") {
    if (p) p.textContent =
      "Sign in with the email you used at checkout to check whether your plan is ready.";
    if (a) {
      a.textContent = "Sign in to your account →";
      a.href = "/signin";
    }
  } else if (mode === "payment") {
    if (p) p.textContent =
      "Once your purchase is processed, look for your Pack code by email. This page can’t confirm delivery.";
  } else if (p) {
    p.textContent = "Check your account for the next step.";
  }
}

function showStripeCanceled() {
  const loading = $("#loading");
  if (loading) loading.hidden = true;
  showError(
    "You returned from checkout without a payment confirmation. " +
    "Check your account before starting another checkout."
  );
}

async function main() {
  if (stripeWasCanceled()) { showStripeCanceled(); return; }
  const ssid = stripeSessionFromUrl();
  if (ssid) { await showStripeConfirmation(ssid); return; }
  // No Stripe parameters at all: someone opened /buy directly. There is no
  // order to look up any more, so say so instead of spinning on "loading…".
  showError("Nothing to confirm here. Pick a plan on the pricing page to buy.");
}

main();
