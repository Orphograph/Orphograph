// checkout-cta.js — light up the homepage CARD CTAs from the live Stripe
// Payment Links exposed by /api/config. The crypto CTAs are static links and
// need no JS; this only reveals the card option when Stripe is configured, and
// hides it otherwise so a returning visitor never sees a dead "Pay with card"
// button. Self-contained, no dependencies (CSP: script-src 'self').
//
// Wires:
//   #buy-pack     -> cfg.stripe.pack_url             (Writer Pack, one-time $5, 25 anchors)
//   #buy-pack50   -> cfg.stripe.pack50_url           (Pack of Two Hundred, one-time $20, 200 anchors)
//   #buy-personal -> cfg.stripe.personal_monthly_url (Standing Order, $9/mo);
//                    for a signed-in subscriber, /account instead (no second one)
//
// Card-notify fallback (funnel-hygiene): while card_charges_enabled is FALSE
// the card buttons stay hidden and the per-tier notify forms (#notify-pack,
// #notify-pack50, #notify-personal) are revealed instead — a card-only buyer
// can leave an email and be told when card checkout returns. The forms POST
// to the existing /api/waitlist endpoint with the tier encoded as `interest`.
// The moment the flag flips true, the same apply() pass hides the forms and
// reveals the buttons — one mechanism, no divergence.
(function () {
  "use strict";

  function wire(id, url) {
    var a = document.getElementById(id);
    if (!a) return;
    if (url) {
      a.href = url;
      a.target = "_blank";
      a.rel = "noopener";
      a.hidden = false;
    } else {
      // No Stripe URL configured for this SKU → keep the card button hidden;
      // the crypto CTA beside it stays fully functional.
      a.hidden = true;
    }
  }

  // A line under the notify row for what the server said, made here so the
  // markup stays as it is (no inline style, nothing to keep in step).
  function sayInForm(form, text) {
    var el = form.querySelector(".card-notify-msg");
    if (!el) {
      el = document.createElement("p");
      el.className = "card-notify-note card-notify-msg";
      el.setAttribute("role", "status");
      form.appendChild(el);
    }
    el.textContent = text;
    el.hidden = !text;
  }

  function wireNotify(id, tier, show) {
    var form = document.getElementById(id);
    if (!form) return;
    form.hidden = !show;
    if (!show || form.getAttribute("data-wired") === "1") return;
    form.setAttribute("data-wired", "1");
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var input = form.querySelector('input[type="email"]');
      var email = input ? input.value.trim() : "";
      if (!email || email.indexOf("@") < 1) return;
      var btn = form.querySelector("button");
      if (btn) btn.disabled = true;
      // An earlier answer's hint goes now, so no outcome of this submit
      // (the network failing included) leaves it showing.
      sayInForm(form, "");
      fetch("/api/waitlist", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ email: email, interest: tier })
      }).then(function (r) {
        sayInForm(form, "");   // a hint from an earlier answer never outlives this one
        if (r.ok) {
          var row = form.querySelector(".card-notify-row");
          var note = form.querySelector(".card-notify-note:not(.card-notify-msg)");
          var done = form.querySelector(".card-notify-done");
          if (row) row.hidden = true;
          if (note) note.hidden = true;
          if (done) done.hidden = false;
        } else {
          if (btn) btn.disabled = false;
          return r.json().then(function (j) {
            if (j && j.error === "email_needs_lowercase") sayInForm(form, j.message);
          }, function () {});
        }
      }).catch(function () {
        if (btn) btn.disabled = false;
      });
    });
  }

  function cardStatus(id, message) {
    var a = document.getElementById("buy-" + id);
    if (!a) return;
    var statusId = "card-status-" + id;
    var el = document.getElementById(statusId);
    if (!el && message) {
      el = document.createElement("p");
      el.id = statusId;
      el.className = "card-notify-note";
      el.setAttribute("role", "status");
      a.insertAdjacentElement("afterend", el);
    }
    if (el) {
      el.textContent = message;
      el.hidden = !message;
    }
  }

  function apply(cfg) {
    var s = (cfg && cfg.stripe) || {};
    function tier(id, interest, url) {
      var enabled = s.card_charges_enabled === true;
      var disabled = s.card_charges_enabled === false;
      var link = enabled && typeof url === "string" ? url : "";
      wire("buy-" + id, link);
      wireNotify("notify-" + id, interest, disabled);
      cardStatus(id, enabled && !link ? "Card checkout link unavailable for this option." :
        !enabled && !disabled ? "Could not check card checkout availability." : "");
    }
    tier("pack", "card_pack", s.pack_url);
    tier("pack50", "card_pack50", s.pack50_url);
    tier("personal", "card_personal", s.personal_monthly_url);
  }

  // A signed-in account that already holds a Standing Order of its own
  // (active, or past due) must not be sold a second one. A team member
  // covered by the owner's subscription holds none and may still buy. The
  // server's 409 guard sits on /api/stripe/checkout, which these Payment
  // Links never reach (drift audit 2026-10-01), so the page applies the same
  // rule: the card button becomes a link to the account page instead.
  function guardSubscriber(me) {
    if (!me || me.signed_in !== true) return;
    if (me.subscription_own_active !== true && me.subscription_past_due !== true) return;
    var a = document.getElementById("buy-personal");
    if (!a) return;
    a.href = "/account";
    a.removeAttribute("target");
    a.textContent = "You have a Standing Order: manage it";
    a.hidden = false;
    var n = document.getElementById("notify-personal");
    if (n) n.hidden = true;
    cardStatus("personal", "");
  }

  fetch("/api/config", { credentials: "same-origin" })
    .then(function (r) { return r.ok ? r.json() : {}; })
    .then(apply)
    .catch(function () { apply({}); })
    .then(function () {
      return fetch("/api/me", { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(guardSubscriber);
    })
    .catch(function () { /* signed out or offline: the button stays as configured */ });
})();
