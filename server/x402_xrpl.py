#!/usr/bin/env python3
"""x402_xrpl.py — optional second x402 accept: RLUSD on the XRP Ledger.

ON BY DEFAULT (owner decision, 2026-11-28). The paid route offers it whenever
the Base rail (x402.py) is armed AND the XRPL config below is clean.
Kill switch: ORPHO_X402_XRPL=0 (or false/off/no) turns it off without a
deploy of new code; any other value, or unset, means on.

When armed, the paid-only route's 402 (`POST /api/anchor/paid`) lists a
second `accepts` entry beside USDC on Base:

    {"scheme": "exact", "network": "xrpl:0",
     "asset": "524C555344000000000000000000000000000000",   # RLUSD
     "amount": "0.01", "payTo": "r...", "maxTimeoutSeconds": 600,
     "extra": {"areFeesSponsored": false, "invoiceId": "<per challenge>",
               "sourceTag": 804681468, "issuer": "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"}}

The buyer signs a standard XRPL Payment locally (InvoiceID = SHA-256 of the
invoiceId) and retries with PAYMENT-SIGNATURE {x402Version: 2, accepted,
payload: {signedTxBlob}}. x402.py relays /verify and /settle for xrpl:*
networks to t54's hosted facilitator (never to CDP, whose network list has
no XRPL), with a timeout above t54's 60-second settle wait. Everything else
(settle before anchor, held/delivered ledgers, settlement_pending handling,
replay rules) is the Base rail's code path, keyed by invoice.

Sources (read 2026-11-28): x402 `exact` scheme for XRPL,
github.com/coinbase/x402 specs/schemes/exact/scheme_exact_xrpl.md; t54/XRPL
AI Hub FAQ, xrpl-ai.org/faq; t54 mainnet /supported (exact on xrpl:0);
Ripple RLUSD token addresses, docs.ripple.com. Design note:
3-xrpl-design/INTEGRATION.md in the 2026-11-28 bundle.

Invoice IDs are stateless: a UUID-shaped string carrying a time, random
bits and an HMAC under the installation secret (auth.keyed_hex), so an
unpaid challenge writes nothing to disk and only invoices this server minted
are accepted. Single use comes from the payment ledger: the identifier is
`xrpl-invoice:<invoiceId>`, so a second blob for a paid invoice is
"foreign" and refused. Invoice IDs carry no order or personal data; the
ledger only ever sees their SHA-256.

Custody: receive-only. No seed, no signing, no sending. Refunds stay manual
from the owner's wallet, as on the pack rail (docs/XRPL_RAIL.md).

Stdlib only.
"""
from __future__ import annotations

import decimal
import hashlib
import hmac
import os
import re
import secrets
import time
import urllib.parse

ENABLE_ENV = "ORPHO_X402_XRPL"

NETWORK_MAINNET = "xrpl:0"
NETWORK_TESTNET = "xrpl:1"
FACILITATORS = {
    NETWORK_MAINNET: "https://xrpl-facilitator-mainnet.t54.ai",
    NETWORK_TESTNET: "https://xrpl-facilitator-testnet.t54.ai",
}
# RLUSD: "RLUSD" is longer than XRPL's 3-character codes, so it is the
# 160-bit nonstandard code (ASCII, zero padded). The issuer is the identity
# of the token; anyone can issue something whose code reads "RLUSD".
RLUSD_CODE = "524C555344000000000000000000000000000000"
RLUSD_ISSUER_MAINNET = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"
# The owner's public Xaman address (has an RLUSD trust line; public ledger
# read 2026-11-28). Public, not a secret; override with ORPHO_X402_XRPL_ADDRESS.
DEFAULT_PAY_TO = "rBKkVieQUNtDff7andppiFBuTvVKKnpWTQ"
# t54's hosted SourceTag: how the XRPL AI Hub attributes settled volume.
T54_SOURCE_TAG = 804681468
MAX_TIMEOUT_SECONDS = 600
INVOICE_TTL_SEC = 900          # the t54 SDK's default invoice TTL
# t54 /settle blocks until the ledger validates, polling for up to 60 s. A
# shorter client timeout would turn a slow but valid submit into an
# unknown outcome.
HTTP_TIMEOUT_SEC = 90
# accepted.extra keys the buyer must echo exactly (they bind the payment).
BIND_EXTRA = ("invoiceId", "issuer", "sourceTag", "areFeesSponsored")

_INVOICE_RE = re.compile(r"^([0-9a-f]{8})-([0-9a-f]{4})-([0-9a-f]{4})-([0-9a-f]{4})-([0-9a-f]{12})$")
_ISSUED_CODE_RE = re.compile(r"^[0-9A-F]{40}$")
_INVOICE_LABEL = b"x402-xrpl-invoice:"


def is_xrpl_network(network_id) -> bool:
    return isinstance(network_id, str) and network_id.startswith("xrpl:")


_KILL_VALUES = frozenset({"0", "false", "off", "no"})


def enabled() -> bool:
    """On unless the kill switch ORPHO_X402_XRPL is 0/false/off/no."""
    return os.environ.get(ENABLE_ENV, "").strip().lower() not in _KILL_VALUES


def network() -> str:
    return os.environ.get("ORPHO_X402_XRPL_NETWORK", NETWORK_MAINNET).strip() or NETWORK_MAINNET


def asset() -> str:
    return (os.environ.get("ORPHO_X402_XRPL_ASSET", RLUSD_CODE).strip() or RLUSD_CODE).upper()


def issuer() -> str:
    return os.environ.get("ORPHO_X402_XRPL_ISSUER", RLUSD_ISSUER_MAINNET).strip() or RLUSD_ISSUER_MAINNET


def pay_to() -> str:
    return os.environ.get("ORPHO_X402_XRPL_ADDRESS", DEFAULT_PAY_TO).strip() or DEFAULT_PAY_TO


def facilitator_url() -> str:
    default = FACILITATORS.get(network(), FACILITATORS[NETWORK_MAINNET])
    return (os.environ.get("ORPHO_X402_XRPL_FACILITATOR_URL", default).strip() or default).rstrip("/")


def price_value() -> str:
    """The same price as the Base rail, as an XRPL issued-currency value
    string: 1 cent -> "0.01" (RLUSD is 1:1 with USD)."""
    import x402
    cents = decimal.Decimal(x402.price_cents())
    value = (cents / decimal.Decimal(100)).normalize()
    return format(value, "f")


def config_problems() -> list[str]:
    """Why the XRPL accept must NOT be offered, or [] when it may be. Names
    env vars only. Empty when the rail is not enabled at all."""
    if not enabled():
        return []
    import xrpl_pay   # address/codec helpers shared with the pack rail
    out = []
    net = network()
    if net not in FACILITATORS:
        out.append(f"ORPHO_X402_XRPL_NETWORK={net!r} is not xrpl:0 or xrpl:1")
    code = asset()
    if code == "XRP" or not _ISSUED_CODE_RE.match(code) or code == "0" * 40:
        out.append("ORPHO_X402_XRPL_ASSET must be a 40-hex issued-currency code (v1 is RLUSD only)")
    for name, value in (("ORPHO_X402_XRPL_ADDRESS", pay_to()), ("ORPHO_X402_XRPL_ISSUER", issuer())):
        why = xrpl_pay.address_problem(name, value)
        if why:
            out.append(why)
    if pay_to() == issuer():
        out.append("ORPHO_X402_XRPL_ADDRESS is the issuer itself")
    if net == NETWORK_MAINNET and code == RLUSD_CODE and issuer() != RLUSD_ISSUER_MAINNET:
        out.append("ORPHO_X402_XRPL_ISSUER is not Ripple's published mainnet RLUSD issuer")
    fac = facilitator_url()
    host = (urllib.parse.urlsplit(fac).hostname or "").lower()
    if not fac.startswith("https://") or not host:
        out.append("ORPHO_X402_XRPL_FACILITATOR_URL must be https")
    import cdp_auth
    if cdp_auth.is_cdp_url(fac):
        out.append("ORPHO_X402_XRPL_FACILITATOR_URL points at CDP, which does not settle XRPL")
    if net == NETWORK_MAINNET and "testnet" in host:
        out.append("xrpl:0 (mainnet) selected but the XRPL facilitator is a testnet one")
    if net == NETWORK_TESTNET and "mainnet" in host:
        out.append("xrpl:1 (testnet) selected but the XRPL facilitator is a mainnet one")
    return out


def armed() -> bool:
    """True iff the XRPL accept is offered right now: not killed,
    clean config, and the Base rail itself armed."""
    if not enabled() or config_problems():
        return False
    import x402
    return x402.configured()


# ── invoices (stateless, HMAC-bound) ───────────────────────────────────────

def _mac(ts_hex: str, rand_hex: str) -> str:
    import auth
    return auth.keyed_hex(_INVOICE_LABEL, ts_hex + rand_hex)[:16]


def mint_invoice_id(now: float | None = None, *, key: bytes | None = None) -> str:
    ts_hex = f"{int(time.time() if now is None else now) & 0xFFFFFFFF:08x}"
    rand_hex = secrets.token_hex(4)
    mac = (_mac(ts_hex, rand_hex) if key is None else
           hmac.new(key, _INVOICE_LABEL + (ts_hex + rand_hex).encode(), hashlib.sha256).hexdigest()[:16])
    return f"{ts_hex}-{rand_hex[:4]}-{rand_hex[4:]}-{mac[:4]}-{mac[4:]}"


def invoice_problem(invoice_id, *, now: float | None = None, check_expiry: bool = True) -> str | None:
    """None if this server minted `invoice_id` (and, with check_expiry, it is
    within INVOICE_TTL_SEC); otherwise "malformed", "unknown" or "expired"."""
    if not isinstance(invoice_id, str):
        return "malformed"
    m = _INVOICE_RE.match(invoice_id)
    if not m:
        return "malformed"
    ts_hex, r1, r2, m1, m2 = m.groups()
    if not hmac.compare_digest(_mac(ts_hex, r1 + r2), m1 + m2):
        return "unknown"
    if check_expiry:
        age = (time.time() if now is None else now) - int(ts_hex, 16)
        if age > INVOICE_TTL_SEC or age < -60:
            return "expired"
    return None


# ── requirements ───────────────────────────────────────────────────────────

def build_requirements(invoice_id: str) -> dict:
    """The PaymentRequirements for one invoice (x402 exact scheme, XRPL)."""
    return {
        "scheme": "exact",
        "network": network(),
        "asset": asset(),
        "amount": price_value(),
        "payTo": pay_to(),
        "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS,
        "extra": {"areFeesSponsored": False, "invoiceId": invoice_id,
                  "sourceTag": T54_SOURCE_TAG, "issuer": issuer()},
    }


def challenge_requirements() -> dict:
    """A fresh accept for a 402: a new invoice per challenge."""
    return build_requirements(mint_invoice_id())



def discovery_armed() -> bool:
    """Advertise only when an installation can mint invoices without writes."""
    if not armed():
        return False
    import auth
    return bool(auth.existing_hmac_secret())


def discovery_challenge_requirements() -> dict | None:
    """Mint a payable quote with the existing identity; GET/HEAD must not create it."""
    if not armed():
        return None
    import auth
    key = auth.existing_hmac_secret()
    return build_requirements(mint_invoice_id(key=key)) if key else None


def requirements_for(accepted) -> dict | None:
    """Our requirements for the invoice a buyer's `accepted` names, or None
    when it names no invoice this server minted (expiry is checked
    separately, so a held or pending payment can still be redeemed after
    its invoice window)."""
    extra = accepted.get("extra") if isinstance(accepted, dict) else None
    invoice_id = extra.get("invoiceId") if isinstance(extra, dict) else None
    if invoice_problem(invoice_id, check_expiry=False):
        return None
    return build_requirements(invoice_id)


def health_state() -> dict:
    """Public /api/health view: on or off, never an address or a reason."""
    on = discovery_armed()
    fac_host = urllib.parse.urlsplit(facilitator_url()).hostname if on else None
    return {"enabled": enabled(), "armed": on, "network": network() if on else None,
            "facilitator_host": fac_host, "config_problems": len(config_problems())}
