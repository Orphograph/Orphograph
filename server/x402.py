#!/usr/bin/env python3
"""x402.py — x402 pay-per-anchor rail (USDC on Base), agent-pays path.

An AI agent with no Orphograph account pays cents in USDC for exactly one
anchor, no invoice, no account — the same shape as the L402 rail
(lightning.py) but over the x402 protocol (coinbase/x402), which speaks
plain HTTP + JSON instead of Lightning invoices:

    1. POST /api/anchor with no payment header, past the free tier
         -> 402 with a JSON PaymentRequired body naming price, asset,
            network and the pay-to address (the x402 "accepts" list)
    2. the agent signs an EIP-3009 transferWithAuthorization for that
       exact amount (the x402 client SDK does this; we never do)
    3. retry with the signed payload in the PAYMENT-SIGNATURE header
         -> we VERIFY it with the facilitator (cheap, no chain write),
            then SETTLE it (the facilitator submits the transfer
            on-chain), and only once settlement has SUCCEEDED do we do
            the paid work (the anchor).

Settle BEFORE work, never after. The first cut of this rail did the
opposite — anchor first, settle() only afterwards — on the theory that an
on-chain USDC transfer cannot be refunded, so nothing should be charged
for an anchor that never happened. That made the anchor free whenever
settlement failed: verify() proves nothing about settlement (it is
side-effect-free; the facilitator marks nothing used), so any payload
that passed verify() bought a real receipt — on disk, served at /r/<id>
with HTTP 200 — before a single unit of USDC moved, and a settle()
failure afterwards changed nothing about the answer already sent. With
the local single-use identifier keyed on the raw nonce STRING, a
resubmission with the nonce's hex re-cased (0xAABB.. -> 0xaabb..) read as
a brand-new payment, anchored, and then predictably failed to settle (the
real nonce was already spent): a second receipt for free, deterministic,
no race needed. Now the order is the one L402 already had —
verify_l402() requires invoice_settled() to be TRUE before app.py ever
reaches the anchor — a payment that has not settled buys nothing.

The fairness the old order was after is kept a different way: a
settlement whose anchor then fails (a 0-calendar outage, no Bitcoin
commitment) is HELD, not forfeit — the same signed payload, resubmitted,
redeems it for another anchor attempt with no second settle(). See
settlement_state() below and _handle_anchor's x402 block in app.py.

Custody posture: this module never holds a wallet key. Verification and
settlement happen at the FACILITATOR (a hosted service — the public
x402.org testnet facilitator by default, or a self-hosted/CDP one via
ORPHO_X402_FACILITATOR_URL); we only relay the two JSON calls the
protocol defines (/verify, /settle) and read the answer.

Backends (ORPHO_X402_BACKEND):
    (unset)   — real facilitator over HTTPS (ORPHO_X402_FACILITATOR_URL,
                default the public testnet one)
    mock      — deterministic in-process backend for tests ONLY; refuses
                to load unless ORPHO_X402_ALLOW_MOCK=1 so prod can never
                fake a payment.

Wire format verified against the reference implementation's own source
(github.com/coinbase/x402, python/x402/http/constants.py and
python/x402/schemas/payments.py, read 2026-09-29) rather than assumed:
header names, the /verify and /settle request body shape
({x402Version, paymentPayload, paymentRequirements}), and the V2
PaymentRequirements/PaymentPayload field names below are all taken from
that source, not from a summary of it.

Stdlib only, matching the rest of the server. The `x402` PyPI package
(the actual reference client, needed for EIP-712/EIP-3009 signing) is a
CLIENT-side concern for whatever wallet signs the payment; this
server-side module only builds/parses plain JSON and never signs
anything, so it needs no crypto dependency at all.
"""
from __future__ import annotations

import base64
import decimal
import functools
import hashlib
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

import file_lock

USER_AGENT = "orphograph/0.1 (stdlib)"
HTTP_TIMEOUT_SEC = 15

# ── protocol constants, verified against python/x402/http/constants.py ────
PAYMENT_SIGNATURE_HEADER = "PAYMENT-SIGNATURE"   # v2 request header
PAYMENT_REQUIRED_HEADER = "PAYMENT-REQUIRED"      # v2, set on the 402 response
PAYMENT_RESPONSE_HEADER = "PAYMENT-RESPONSE"      # v2, set on the paid 200
X_PAYMENT_HEADER = "X-PAYMENT"                    # v1, legacy — still widely
X_PAYMENT_RESPONSE_HEADER = "X-PAYMENT-RESPONSE"  # v1, legacy — sent by tooling
CDP_BAZAAR_FACILITATOR_URL = "https://api.cdp.coinbase.com/platform/v2/x402"
DEFAULT_FACILITATOR_URL = "https://x402.org/facilitator"  # free, public, testnet-only

SCHEME = "exact"
# CAIP-2 network identifiers (confirmed against the spec: Base Sepolia is
# chain 84532, Base mainnet is chain 8453).
NETWORK_BASE_SEPOLIA = "eip155:84532"
NETWORK_BASE_MAINNET = "eip155:8453"
# USDC contract addresses, confirmed against Circle's own docs, BaseScan and
# Blockscout (three independent sources, 2026-09-29). 6 decimals on both.
USDC_BASE_SEPOLIA = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
USDC_BASE_MAINNET = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"  # not used until mainnet is approved

# The EIP-712 domain (name, version) of each known asset, as the reference
# implementation lists them (python/x402/mechanisms/evm constants). The
# exact-EVM facilitators reject requirements without extra.name and
# extra.version before they look at the signature (missing_eip712_domain),
# and the reference TS client will not sign without them (review of
# 9b909c1, 2026-10-02: reproduced against the reference facilitator code).
# Another asset needs ORPHO_X402_ASSET_NAME and ORPHO_X402_ASSET_VERSION.
_EIP712_DOMAINS = {
    USDC_BASE_SEPOLIA.lower(): ("USDC", "2"),
    USDC_BASE_MAINNET.lower(): ("USD Coin", "2"),
}

MAX_TIMEOUT_SECONDS = 60
_LEDGER_FILE = "x402_ledger.jsonl"


def _data_dir() -> Path:
    # Re-read the env each call: tests point ORPHO_DATA_DIR at temp dirs.
    # Without the env var, the same rule as engine.DATA_DIR (ROOT/data when it
    # exists, else ROOT) -- never the process's working directory, where a
    # charge ledger could land outside the persistent volume and be lost on
    # the next deploy (drift audit, 2026-10-01; production sets the var).
    env = os.environ.get("ORPHO_DATA_DIR")
    if env:
        return Path(env)
    root = Path(__file__).resolve().parent.parent
    return root / "data" if (root / "data").is_dir() else root


_KNOWN_NETWORKS = {NETWORK_BASE_SEPOLIA: USDC_BASE_SEPOLIA, NETWORK_BASE_MAINNET: USDC_BASE_MAINNET}


# ── Pay-to address check (2026-11-04) ───────────────────────────────────────
# Before this, a non-empty ORPHO_X402_PAY_TO_ADDRESS armed the rail whatever
# it said. A typo would publish a payTo nobody controls, and on mainnet every
# payment to it is real USDC lost. EIP-55 mixed-case checksums catch a mistyped
# character (a wrong letter or digit fails with probability ~0.9998). The
# checksum needs Keccak-256, which hashlib does not have: hashlib.sha3_256 is
# FIPS 202 SHA3, same permutation but a different padding byte (0x06, not
# Keccak's 0x01). The sponge below is the Keccak team's CompactFIPS202
# reference, parametrised by that byte, so tests check it against hashlib's
# SHA3 (suffix 0x06) as well as published Keccak-256 vectors (suffix 0x01).

def _rol64(a: int, n: int) -> int:
    n %= 64
    return ((a >> (64 - n)) | (a << n)) & 0xFFFFFFFFFFFFFFFF


def _keccak_f1600(state: bytearray) -> bytearray:
    lanes = [[int.from_bytes(state[8 * (x + 5 * y):8 * (x + 5 * y) + 8], "little")
              for y in range(5)] for x in range(5)]
    r = 1
    for _ in range(24):
        c = [lanes[x][0] ^ lanes[x][1] ^ lanes[x][2] ^ lanes[x][3] ^ lanes[x][4] for x in range(5)]
        d = [c[(x + 4) % 5] ^ _rol64(c[(x + 1) % 5], 1) for x in range(5)]
        lanes = [[lanes[x][y] ^ d[x] for y in range(5)] for x in range(5)]
        x, y = 1, 0
        current = lanes[x][y]
        for t in range(24):
            x, y = y, (2 * x + 3 * y) % 5
            current, lanes[x][y] = lanes[x][y], _rol64(current, (t + 1) * (t + 2) // 2)
        for y in range(5):
            row = [lanes[x][y] for x in range(5)]
            for x in range(5):
                lanes[x][y] = row[x] ^ ((~row[(x + 1) % 5]) & row[(x + 2) % 5])
        for j in range(7):
            r = ((r << 1) ^ ((r >> 7) * 0x71)) % 256
            if r & 2:
                lanes[0][0] ^= 1 << ((1 << j) - 1)
    out = bytearray(200)
    for x in range(5):
        for y in range(5):
            out[8 * (x + 5 * y):8 * (x + 5 * y) + 8] = lanes[x][y].to_bytes(8, "little")
    return out


def _keccak256(data: bytes, suffix: int = 0x01) -> bytes:
    """Keccak-256 (suffix 0x01, Ethereum's hash) or SHA3-256 (suffix 0x06)."""
    rate = 136
    state = bytearray(200)
    off = 0
    block = 0
    while off < len(data):
        block = min(len(data) - off, rate)
        for i in range(block):
            state[i] ^= data[off + i]
        off += block
        if block == rate:
            state = _keccak_f1600(state)
            block = 0
    state[block] ^= suffix
    if (suffix & 0x80) and block == rate - 1:
        state = _keccak_f1600(state)
    state[rate - 1] ^= 0x80
    return bytes(_keccak_f1600(state)[:32])


def eip55_checksum(address: str) -> str:
    """The EIP-55 mixed-case form of a 0x + 40-hex address."""
    body = address[2:].lower()
    h = _keccak256(body.encode("ascii")).hex()
    return "0x" + "".join(ch.upper() if ch.isalpha() and int(h[i], 16) >= 8 else ch
                          for i, ch in enumerate(body))


_HEX_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")


@functools.lru_cache(maxsize=8)
def pay_to_problem(address: str) -> str | None:
    """Why `address` must not be published as payTo, or None.

    Cached per address string: configured() runs up to three times per
    anchor request, and the checksum is pure-Python Keccak. Messages name
    the env var, never the value."""
    name = "ORPHO_X402_PAY_TO_ADDRESS"
    if not _HEX_ADDRESS.fullmatch(address):
        return f"{name} is not a 0x-prefixed, 40-hex-digit address"
    body = address[2:]
    if body.lower() == "0" * 40:
        return f"{name} is the zero address"
    if address.lower() in {a.lower() for a in _KNOWN_NETWORKS.values()}:
        return f"{name} is a USDC token contract, not a wallet"
    mixed = body != body.lower() and body != body.upper()
    if mixed and eip55_checksum(address) != address:
        return f"{name} fails its EIP-55 checksum (a mistyped character)"
    return None


def is_testnet() -> bool:
    return network() == NETWORK_BASE_SEPOLIA


def config_problems() -> list[str]:
    """Why the configured rail must NOT be armed, or [] when it may be.

    Added 2026-11-04 for the mainnet switch. Network, asset and facilitator
    are three separate env vars; setting one to mainnet and forgetting the
    others would publish requirements no facilitator can settle (mainnet
    network + testnet USDC), or send mainnet payments to the testnet-only
    x402.org facilitator. Every such mix fails closed here. Messages name
    env vars only, never their secret values.
    """
    if os.environ.get("ORPHO_X402_BACKEND", "").strip().lower() == "mock":
        return []
    out = []
    net = network()
    if net not in _KNOWN_NETWORKS:
        out.append(f"ORPHO_X402_NETWORK={net!r} is not a known network")
    else:
        want = _KNOWN_NETWORKS[net]
        if asset().lower() in {a.lower() for a in _KNOWN_NETWORKS.values()} and asset().lower() != want.lower():
            out.append("ORPHO_X402_ASSET is the USDC of the other network")
    if pay_to():
        why = pay_to_problem(pay_to())
        if why:
            out.append(why)
    why = price_problem()
    if why:
        out.append(why)
    fac = facilitator_url()
    if net == NETWORK_BASE_MAINNET and fac == DEFAULT_FACILITATOR_URL.rstrip("/"):
        out.append("mainnet selected but the facilitator is x402.org, which is testnet-only")
    if not fac.startswith("https://"):
        out.append("ORPHO_X402_FACILITATOR_URL must be https")
    import cdp_auth  # local: keeps the module importable without it in odd test layouts
    if cdp_auth.is_cdp_url(fac):
        why = cdp_auth.credentials_problem()
        if why:
            out.append(why)
    out.extend(stripe_record_problems())
    return out


def configured() -> bool:
    """True iff a real payment can be accepted right now.

    Mirrors lightning.configured(): the mock backend is a separate, always
    explicit opt-in so a stray env var can never make production accept a
    fake payment.
    """
    backend = os.environ.get("ORPHO_X402_BACKEND", "").strip().lower()
    if backend == "mock":
        return os.environ.get("ORPHO_X402_ALLOW_MOCK") == "1"
    # Fail closed: requirements without the asset's EIP-712 domain cannot be
    # verified by any facilitator, so such a rail is not armed at all.
    return (bool(os.environ.get("ORPHO_X402_PAY_TO_ADDRESS", "").strip())
            and asset_domain() is not None and not config_problems())


def network() -> str:
    return os.environ.get("ORPHO_X402_NETWORK", NETWORK_BASE_SEPOLIA).strip()


def asset() -> str:
    # Default follows the network, so switching ORPHO_X402_NETWORK alone
    # cannot pair mainnet with testnet USDC (2026-11-04).
    default = USDC_BASE_MAINNET if network() == NETWORK_BASE_MAINNET else USDC_BASE_SEPOLIA
    return os.environ.get("ORPHO_X402_ASSET", default).strip() or default


def asset_domain():
    """(name, version) of the asset's EIP-712 domain, or None if unknown."""
    name = os.environ.get("ORPHO_X402_ASSET_NAME", "").strip()
    version = os.environ.get("ORPHO_X402_ASSET_VERSION", "").strip()
    if name and version:
        return name, version
    return _EIP712_DOMAINS.get(asset().lower())


def facilitator_url() -> str:
    return os.environ.get("ORPHO_X402_FACILITATOR_URL", DEFAULT_FACILITATOR_URL).rstrip("/")



def base_facilitator_discovery_status() -> dict:
    """Public readiness publishes only a hostname and an exact CDP-base match."""
    url = facilitator_url()
    try:
        host = urllib.parse.urlsplit(url).hostname
    except (ValueError, UnicodeError):
        host = None
    # Reject urlsplit's permissive handling of malformed names before exposing
    # anything from the operator-provided URL.
    if not host or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host):
        host = None
    return {"facilitator_host": host,
            "cdp_bazaar_facilitator": url == CDP_BAZAAR_FACILITATOR_URL}

def pay_to() -> str:
    """The only Base pay-to address.

    /.well-known/x402, /api/config, the served OpenAPI document, and x402
    payment requirements all read this function. XRPL uses x402_xrpl.pay_to() and must
    not be copied from here. The value is deployment configuration; this
    function does not choose or rewrite it.
    """
    return os.environ.get("ORPHO_X402_PAY_TO_ADDRESS", "").strip()


# Agent price per receipt, in US cents (2026-11-05, founder "competing and
# accessible"). One payment buys one receipt of any kind: a single file or
# output, or a whole folder or agent run (up to the manifest limits) under
# ONE receipt, so the per-step price of a run falls far below a cent.
# Verification is never charged. 1 cent is the floor this rail can express
# (USDC atomic units are derived from cents) and stays above the CDP
# facilitator's own $0.001 per on-chain settlement after its free tier.
DEFAULT_PRICE_CENTS = json.loads(
    Path(__file__).with_name("prices.json").read_text(encoding="utf-8")
)["x402_default_cents"]


def price_problem() -> str | None:
    """Why ORPHO_X402_PRICE_CENTS is unusable, or None. A zero, negative or
    non-integer price would publish a challenge no one should pay (or one
    that charges nothing), so it refuses to arm instead."""
    raw = os.environ.get("ORPHO_X402_PRICE_CENTS")
    if raw is None or raw.strip() == "":
        return None
    try:
        cents = int(raw.strip())
    except ValueError:
        return "ORPHO_X402_PRICE_CENTS is not a whole number of cents"
    if cents < 1:
        return "ORPHO_X402_PRICE_CENTS must be at least 1"
    return None


def price_cents() -> int:
    if price_problem():
        return DEFAULT_PRICE_CENTS
    raw = os.environ.get("ORPHO_X402_PRICE_CENTS", "").strip()
    return int(raw) if raw else DEFAULT_PRICE_CENTS


def price_atomic() -> str:
    """USDC has 6 decimals: 1 cent = 10_000 atomic units."""
    return str(price_cents() * 10_000)


# ── requirements / challenge body (server -> agent) ────────────────────────

def build_payment_requirements(resource_url: str) -> dict:
    """The PaymentRequirements object we ask the agent to satisfy.

    Field names are the exact V2 wire names from
    python/x402/schemas/payments.py: scheme, network, asset, amount,
    payTo, maxTimeoutSeconds, extra.
    """
    return {
        "scheme": SCHEME,
        "network": network(),
        "asset": asset(),
        "amount": price_atomic(),
        "payTo": pay_to(),
        "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS,
        "extra": {"resource": resource_url,
                  **(dict(zip(("name", "version"), asset_domain())) if asset_domain() else {})},
    }


def bazaar_extension(resource_url: str) -> dict:
    """x402 v2 discovery metadata ("bazaar"), so a discovering facilitator
    can list the anchor endpoint. Shape matched to the reference SDK
    (coinbase/x402 python/x402/extensions/bazaar, resource_service.py
    _create_body_discovery_extension + server.py enrich_declaration, read at
    main 0e6e8c55d8, 2026-11-04): info.input {type, method, bodyType, body},
    info.output {type, example}, and a JSON schema over both. Only the wire
    format is matched; no code is copied. Example values are illustrative."""
    site = resource_url.rsplit("/api/", 1)[0]
    return {"bazaar": {
        "info": {
            "input": {"type": "http", "method": "POST", "bodyType": "json",
                      "body": {"hash_hex": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
                               "client_label": "agent-run-42"}},
            "output": {"type": "json", "example": {
                "receipt_id": "AbCdEf123456", "hash_hex": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
                "created_at": "2026-11-04T18:00:00+00:00", "calendars_ok": 5, "calendars_total": 5,
                "receipt_url": f"{site}/r/AbCdEf123456",
                "verify_url": (f"{site}/api/receipt/AbCdEf123456" if resource_url.endswith("/api/anchor/paid")
                               else f"{site}/api/verify/AbCdEf123456")}},
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {"type": "object", "properties": {
                    "type": {"type": "string", "const": "http"},
                    "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                    "bodyType": {"type": "string", "enum": ["json", "form-data", "text"]},
                    "body": {"type": "object", "required": ["hash_hex"], "properties": {
                        "hash_hex": {"type": "string", "pattern": "^[0-9a-f]{64}$",
                                     "description": "SHA-256 of the content, computed by the client; the content is never sent"},
                        "client_label": {"type": "string"},
                        "sha512_hex": {"type": "string", "pattern": "^[0-9a-f]{128}$"},
                        "metadata": {"type": "object"}}},
                }, "required": ["type", "method", "bodyType", "body"], "additionalProperties": False},
                "output": {"type": "object", "properties": {
                    "type": {"type": "string"},
                    "example": {"type": "object", "required": ["receipt_id", "hash_hex", "created_at"]}},
                    "required": ["type"]},
            },
            "required": ["input"],
        },
    }}


def _anchor_resource_info(resource_url: str, *, paid_only: bool) -> dict:
    resource = {"url": resource_url, "description": "Anchor a SHA-256 hash to Bitcoin",
                "mimeType": "application/json"}
    if paid_only:
        # Bazaar indexes ResourceInfo.description and ResourceInfo.tags.
        # Data/verification are discovery tags, not a marketplace category
        # override. Keep the standard ResourceInfo shape.
        resource.update({
            "description": (
                "Verification data for files, datasets, and AI agent outputs. Orphograph "
                "takes a client-computed SHA-256 hash without a file upload and returns a "
                "public timestamp receipt and verification URL. OpenTimestamps (.ots) proofs "
                "are available when a calendar accepts the commitment. Bitcoin confirmation "
                "is asynchronous. A confirmed proof can establish that matching bytes existed "
                "by the attested time, not authorship, ownership, or content accuracy."
            ),
            "serviceName": "Orphograph",
            "tags": ["data", "verification", "opentimestamps", "bitcoin", "proof-of-existence"],
            "iconUrl": "https://orphograph.com/seal-display.png",
        })
    return resource


def build_payment_required_body(resource_url: str, *, error: str | None = None,
                                paid_only: bool = False) -> dict:
    """The 402 response body: PaymentRequired, V2 shape."""
    accepts = [build_payment_requirements(resource_url)]
    if paid_only:
        # Optional second accept, RLUSD on XRPL (server/x402_xrpl.py). On by
        # default with clean config (kill switch ORPHO_X402_XRPL=0); paid route only.
        import x402_xrpl
        xrpl_accept = x402_xrpl.discovery_challenge_requirements()
        if xrpl_accept is not None:
            accepts.append(xrpl_accept)
    return {
        "x402Version": 2,
        "error": error,
        "resource": _anchor_resource_info(resource_url, paid_only=paid_only),
        "accepts": accepts,
        "extensions": bazaar_extension(resource_url),
    }


def build_paid_anchor_discovery(resource_url: str, *, available: bool) -> dict:
    """XRPL AI Hub catalog; quote-dependent invoice IDs are not catalog terms."""
    manifest = {"x402Version": 2, "kind": "resource-server",
                "name": "Orphograph", "resources": []}
    if not available:
        return manifest
    import x402_xrpl
    resource = _anchor_resource_info(resource_url, paid_only=True)
    extension = bazaar_extension(resource_url)
    accepts = [build_payment_requirements(resource_url)]
    if x402_xrpl.discovery_armed():
        details = x402_xrpl.build_requirements("")
        del details["extra"]["invoiceId"]
        accepts.append(details)
    input_schema = extension["bazaar"]["schema"]["properties"]["input"]["properties"]["body"].copy()
    input_schema["additionalProperties"] = False
    manifest["resources"].append({
        "url": resource_url, "resource": resource_url, "method": "POST",
        "name": "Public Bitcoin Timestamp Receipt",
        "description": resource["description"], "mimeType": resource["mimeType"],
        "iconUrl": resource["iconUrl"], "tags": resource["tags"],
        "inputSchema": input_schema,
        "outputSchema": {
            "type": "object",
            "required": ["receipt_id", "hash_hex", "created_at", "receipt_url", "verify_url"],
            "properties": {
                "receipt_id": {"type": "string"}, "hash_hex": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "created_at": {"type": "string", "format": "date-time"},
                "calendars_ok": {"type": "integer", "minimum": 0},
                "calendars_total": {"type": "integer", "minimum": 0},
                "receipt_url": {"type": "string", "format": "uri"},
                "verify_url": {"type": "string", "format": "uri"},
            },
        },
        "accepts": accepts, "extensions": extension,
    })
    return manifest


# ── matching a payment to the quote (finding D3) ────────────────────────────
#
# x402 v2 PaymentPayload: `resource` is OPTIONAL and `accepted` is the
# PaymentRequirements the buyer chose (specs/x402-specification-v2.md 5.2).
# The candidate required a byte-identical resource.url echo, so a client that
# omits the optional resource, or writes the same URL with a trailing slash,
# an upper-case host or an explicit :443, was refused before verify(). The
# facilitator payload never carried the buyer's resource anyway
# (paid_anchor_facilitator_payload uses the seller's), so the echo is a
# route hint: absent is fine, present must name THIS resource. A different
# host or path is still refused.

def _normalized_url(url: str) -> tuple | None:
    try:
        parts = urllib.parse.urlsplit(url.strip())
        port = parts.port
    except (ValueError, AttributeError):
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in ("https", "http") or not host:
        return None
    if port in (None, 443 if scheme == "https" else 80):
        port = None
    return scheme, host, port, parts.path.rstrip("/") or "/"


def resource_url_matches(candidate, expected: str) -> bool:
    """True when an optional resource hint names `expected`: absent (None),
    or the same scheme, host, port and path once normalized (case of scheme
    and host, default port, trailing slash; query and fragment ignored). A
    present non-string, unparsable, other-host or other-path value is False."""
    if candidate is None:
        return True
    if not isinstance(candidate, str):
        return False
    a, b = _normalized_url(candidate), _normalized_url(expected)
    return a is not None and a == b


def _same_amount(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return False
    try:
        return decimal.Decimal(str(a)) == decimal.Decimal(str(b))
    except (decimal.InvalidOperation, ValueError):
        return False


def accepted_matches(accepted, requirements: dict, bind_extra: tuple = ()) -> bool:
    """The buyer's `accepted` names the quoted terms: same scheme and
    network, the same amount (numerically: "10000" == 10000; "0.010" ==
    "0.01"), and the same asset and payTo, compared case-insensitively for
    EVM hex addresses (an EIP-55 checksum is case, not identity) and exactly
    for everything else (XRPL classic addresses are case-sensitive base58).
    Each `extra` key named in `bind_extra` (XRPL invoiceId, issuer) must be
    echoed exactly. The facilitator still verifies the signature
    against OUR requirements, never the buyer's copy."""
    if not isinstance(accepted, dict):
        return False
    if accepted.get("scheme") != requirements.get("scheme"):
        return False
    if accepted.get("network") != requirements.get("network"):
        return False
    if not _same_amount(accepted.get("amount"), requirements.get("amount")):
        return False
    evm = str(requirements.get("network", "")).startswith("eip155:")
    for k in ("asset", "payTo"):
        got, want = accepted.get(k), requirements.get(k)
        if not isinstance(got, str) or not isinstance(want, str):
            return False
        if evm or _HEX_ONLY.fullmatch(want):
            if got.lower() != want.lower():
                return False
        elif got != want:
            return False
    got_extra = accepted.get("extra") if isinstance(accepted.get("extra"), dict) else {}
    want_extra = requirements.get("extra") or {}
    return all(got_extra.get(k) == want_extra.get(k) for k in bind_extra)


_HEX_ONLY = re.compile(r"(?:0x)?[0-9a-fA-F]{40}")


def paid_anchor_facilitator_payload(payment: dict, resource_url: str) -> dict:
    """Project a validated v2 paid-only anchor for facilitator transport.

    Discovery metadata is seller-owned and isn't signed. Never use a caller's
    catalog description, examples or schemas as our declaration. Preserve the
    actual authorization and accepted terms for the facilitator to verify.
    The caller keeps its original payload for identity, ledger and replay;
    the legacy anchor path does not call this function.
    """
    projected = {
        "x402Version": payment["x402Version"],
        "accepted": payment["accepted"],
        "payload": payment["payload"],
        "resource": _anchor_resource_info(resource_url, paid_only=True),
        "extensions": bazaar_extension(resource_url),
    }
    if str((payment.get("accepted") or {}).get("network", "")).startswith("xrpl:"):
        # The Bazaar declaration is a CDP catalog extension; the XRPL
        # facilitator does not index it (XRPL discovery is the XRPL AI Hub).
        del projected["extensions"]
    return projected


def encode_payment_required_header(payment_required: dict) -> str:
    """The PAYMENT-REQUIRED header value: the PaymentRequired object as
    base64 JSON, None fields left out, exactly as the reference server builds
    it (python/x402/http/utils.py encode_payment_required_header). A v2
    client reads the requirements only from this header; it used to carry
    the literal "true", and no real v2 client could have paid (found
    2026-10-02 reading the reference client, x402_http_client_base.py)."""
    clean = {k: v for k, v in payment_required.items() if v is not None}
    return base64.b64encode(json.dumps(clean, separators=(",", ":")).encode()).decode()


# ── parsing the agent's retry (agent -> server) ─────────────────────────────

def parse_payment_header(headers) -> tuple[int, dict] | None:
    """Read the payment payload the agent sent back, if any.

    Checks the current header first, then the v1 legacy one — a lot of
    already-built x402 tooling still defaults to v1 (observed across
    third-party SDKs, 2026-09-29), and accepting either costs nothing.

    Returns (x402_version, payment_payload_dict), or None if neither
    header is present. Raises ValueError if a header is present but not
    valid base64 JSON — that is a caller bug, not "no payment offered".
    """
    raw = headers.get(PAYMENT_SIGNATURE_HEADER, "").strip()
    version = 2
    if not raw:
        raw = headers.get(X_PAYMENT_HEADER, "").strip()
        version = 1
    if not raw:
        return None
    try:
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4))
        payload = json.loads(decoded)
    except (ValueError, TypeError, json.JSONDecodeError) as e:
        raise ValueError(f"malformed payment header: {e}") from e
    if not isinstance(payload, dict):
        raise ValueError("payment payload must be a JSON object")
    # payment_identifier() and payment_digest() read these as a dict and a
    # string. A string where `payload` should be raised AttributeError in
    # the handler and the client saw a dropped connection (review of
    # 672be2f, 2026-09-30); a shape we cannot key is a 400, like bad base64.
    inner = payload.get("payload")
    if inner is not None:
        if not isinstance(inner, dict):
            raise ValueError("payment payload's `payload` must be a JSON object")
        if inner.get("authorization") is not None and not isinstance(inner["authorization"], dict):
            raise ValueError("payment payload's `authorization` must be a JSON object")
        if inner.get("signature") is not None and not isinstance(inner["signature"], str):
            raise ValueError("payment payload's `signature` must be a string")
        blob = inner.get("signedTxBlob")
        if blob is not None and (not isinstance(blob, str) or not _HEX_BLOB.fullmatch(blob)):
            raise ValueError("payment payload's `signedTxBlob` must be a hex string")
    return version, payload


_HEX_BLOB = re.compile(r"(?:[0-9a-fA-F]{2}){1,8192}")


def encode_payment_response_header(settle_response: dict) -> str:
    """Base64-encode a SettleResponse for the PAYMENT-RESPONSE header."""
    return base64.b64encode(json.dumps(settle_response, separators=(",", ":")).encode()).decode()


# ── facilitator calls ───────────────────────────────────────────────────────

class FacilitatorUnavailable(RuntimeError):
    """The facilitator could not be reached at all (network/timeout).

    Never treated as "payment failed" and never as "payment ok" — same
    discipline as lightning.SpentSetUnavailable: an unknown answer must
    fail the request loudly, not resolve it in either direction.
    """


class FacilitatorError(RuntimeError):
    """The facilitator answered, but with an error or unparseable body."""


# x402 v2 spec section 9 (coinbase/x402 specs/x402-specification-v2.md) and
# CDP "Settlement Pending and Reconciliation" (docs.cdp.coinbase.com/x402/
# seller/settlement-pending, read 2026-11-28): the settle transaction was
# BROADCAST but its confirmation was not observed in the synchronous window.
# NON-terminal: the transfer may still land. CDP returns it as an HTTP 500
# whose JSON body is a SettleResponse {success:false, errorReason:
# "settlement_pending", transaction:<broadcast hash>, network}. The canonical
# resource servers resend the identical settle request ONCE; if it is still
# pending they surface the pending outcome. Never ask the buyer for a new
# payment while it is unresolved (that can charge twice). Finding D1: this
# body used to raise FacilitatorError -> HTTP 502 with no attempt row.
SETTLEMENT_PENDING = "settlement_pending"
# CDP /settle documents this separately from node failure, nonce used,
# and confirmation timeout. Only the exact original Base transaction may
# enter office review on this response; it still isn't a chain check.
_CDP_FAILED_ONCHAIN = "settle_exact_failed_onchain"
# Legacy ledger reason for a known broadcast requiring manual review.
# It is not proof of settlement or a determination that a refund is owed.
REFUND_OWED = "refund_owed"


def is_settlement_pending(settle_response) -> bool:
    """True iff a SettleResponse is the non-terminal settlement_pending."""
    return (isinstance(settle_response, dict)
            and settle_response.get("success") is not True
            and settle_response.get("errorReason") == SETTLEMENT_PENDING)


# ── EXTENSION-RESPONSES (finding D2) ───────────────────────────────────────
#
# x402 v2 spec section 7.2: a facilitator MAY report extension outcomes on
# verify and settle responses in the `EXTENSION-RESPONSES` HTTP header,
# base64 JSON keyed by extension name. It is a seller-side sidechannel and
# is "not forwarded to buyers". CDP uses it for Bazaar discovery: the
# `bazaar` key carries status success | processing | rejected, plus
# rejectedReason (docs.cdp.coinbase.com/x402/seller/get-discovered, read
# 2026-11-26). The candidate read only the JSON body, so whether the Bazaar
# accepted Orphograph's metadata was invisible. It is now kept for the
# seller: the last outcome per extension in memory (surfaced as a status on
# /api/health) and one audit row per answer in x402_extension_responses.jsonl.
# Only `status` and `rejectedReason` are kept, as short printable strings;
# nothing from the header is ever sent to a buyer.
EXTENSION_RESPONSES_HEADER = "EXTENSION-RESPONSES"
_EXTENSION_FILE = "x402_extension_responses.jsonl"
_EXTENSION_FIELDS = ("status", "rejectedReason")
_EXTENSION_MAX_KEYS = 8
_EXTENSION_MAX_LEN = 200
_LAST_EXTENSION_RESPONSES: dict[str, dict] = {}


def _clean_text(v) -> str | None:
    if not isinstance(v, str):
        return None
    v = "".join(c for c in v if 0x20 <= ord(c) < 0x7F)
    return v[:_EXTENSION_MAX_LEN]


def decode_extension_responses(raw) -> dict:
    """The EXTENSION-RESPONSES header value, reduced to
    {extension: {"status": str, "rejectedReason": str}}. Malformed input
    yields {}: a diagnostic sidechannel must never fail a payment."""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    raw = raw.strip()
    try:
        decoded = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)))
    except (ValueError, TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(decoded, dict):
        return {}
    out: dict[str, dict] = {}
    for name, outcome in list(decoded.items())[:_EXTENSION_MAX_KEYS]:
        key = _clean_text(name)
        if not key or not isinstance(outcome, dict):
            continue
        kept = {f: _clean_text(outcome.get(f)) for f in _EXTENSION_FIELDS}
        kept = {f: v for f, v in kept.items() if v}
        if kept:
            out[key[:64]] = kept
    return out


def note_extension_responses(path: str, network_id: str, raw) -> dict:
    """Keep a facilitator's EXTENSION-RESPONSES for the seller. Never raises."""
    decoded = decode_extension_responses(raw)
    if not decoded:
        return decoded
    now = int(time.time())
    for name, outcome in decoded.items():
        _LAST_EXTENSION_RESPONSES[name] = {**outcome, "path": path, "at": now}
    try:
        sys.stderr.write(f"[x402] {EXTENSION_RESPONSES_HEADER} on {path}: "
                         f"{json.dumps(decoded, sort_keys=True)}\n")
        target = _data_dir() / _EXTENSION_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        with file_lock.locked(target, mode="a") as f:
            f.write(json.dumps({"ts": now, "path": path, "network": _clean_text(network_id) or "",
                                "extensions": decoded}, separators=(",", ":")) + "\n")
    except OSError as e:
        sys.stderr.write(f"[x402] extension responses not written: {e}\n")
    return decoded


def last_extension_responses() -> dict:
    """{extension: {status, rejectedReason?, path, at}} seen by THIS process."""
    return {k: dict(v) for k, v in _LAST_EXTENSION_RESPONSES.items()}


def _facilitator_call(path: str, body: dict, *, reconciling: bool = False) -> dict:
    """The ONE function that talks to the facilitator. Tests stub the
    mock backend below rather than this function directly, so the real
    JSON-building and header-parsing code always runs end to end."""
    network_id = str((body.get("paymentRequirements") or {}).get("network") or "")
    backend = os.environ.get("ORPHO_X402_BACKEND", "").strip().lower()
    if backend == "mock":
        if os.environ.get("ORPHO_X402_ALLOW_MOCK") != "1":
            raise FacilitatorError("mock backend not allowed")
        answer, ext_raw = _mock_facilitator_call(path, body), _mock_extension_header(path, body)
        note_extension_responses(path, network_id, ext_raw)
        return answer
    import cdp_auth
    import x402_xrpl
    timeout = HTTP_TIMEOUT_SEC
    if x402_xrpl.is_xrpl_network(network_id):
        # XRPL payments go to the XRPL facilitator (t54), never to CDP, and
        # only while that rail is enabled. Its /settle waits up to 60 s for
        # ledger validation, so the timeout is longer than the Base one.
        if not x402_xrpl.enabled():
            raise FacilitatorError("xrpl facilitator call refused: the XRPL accept is off")
        url = x402_xrpl.facilitator_url() + path
        if cdp_auth.is_cdp_url(url):
            raise FacilitatorError("xrpl facilitator call refused: URL is a CDP host")
        timeout = x402_xrpl.HTTP_TIMEOUT_SEC
    else:
        url = facilitator_url() + path
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if cdp_auth.is_cdp_url(url) and not x402_xrpl.is_xrpl_network(network_id):
        # The CDP facilitator (mainnet; OFAC/KYT screening on payer and
        # payee) authenticates every call with a 120 s, URI-bound JWT.
        try:
            headers["Authorization"] = cdp_auth.bearer_for("POST", url)
        except cdp_auth.CdpKeyError as e:
            raise FacilitatorUnavailable(f"CDP credentials unusable: {e}") from None
    req = urllib.request.Request(
        url, method="POST", data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            answer = json.loads(resp.read())
            note_extension_responses(path, network_id, _header(resp, EXTENSION_RESPONSES_HEADER))
            return answer
    except urllib.error.HTTPError as e:
        note_extension_responses(path, network_id, _header(e, EXTENSION_RESPONSES_HEADER))
        try:
            detail = json.loads(e.read())
        except (ValueError, json.JSONDecodeError):
            detail = {"raw": str(e)}
        # CDP sends settlement_pending as HTTP 500 with a SettleResponse
        # body. It is an answer (the transfer was broadcast), not an error:
        # hand it back so settle() can retry once and app.py can record it.
        if path == "/settle" and (is_settlement_pending(detail) or (
                reconciling and isinstance(detail, dict)
                and detail.get("errorReason") == _CDP_FAILED_ONCHAIN)):
            return detail
        raise FacilitatorError(f"facilitator {path} HTTP {e.code}: {detail}") from e
    except (urllib.error.URLError, socket.timeout, OSError, json.JSONDecodeError) as e:
        raise FacilitatorUnavailable(f"{type(e).__name__}: {e}") from e


def _header(resp, name: str):
    """A response header, case-insensitively, from a urllib response or
    HTTPError (or a test double with a plain dict). None when absent."""
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get(name)
        if value is None and isinstance(headers, dict):
            value = next((v for k, v in headers.items() if k.lower() == name.lower()), None)
        return value
    except Exception:  # a diagnostic must never fail a payment
        return None


def verify(payment_payload: dict, payment_requirements: dict) -> dict:
    """Ask the facilitator whether this payload would settle. No chain
    write happens here — cheap, and safe to call before doing any work.

    Returns a dict shaped like VerifyResponse: {"isValid": bool, "payer":
    str | None, "invalidReason": str | None}. Raises FacilitatorUnavailable
    / FacilitatorError; never returns a fabricated isValid on a failure to
    reach the facilitator.
    """
    body = {
        "x402Version": payment_payload.get("x402Version", 2),
        "paymentPayload": payment_payload,
        "paymentRequirements": payment_requirements,
    }
    return _facilitator_call("/verify", body)


def _settlement_network_matches(expected: str, actual) -> bool:
    # CDP's v2 settle documentation also shows legacy Base response aliases.
    # Accept only these unambiguous aliases and keep the buyer/ledger CAIP-2.
    if not isinstance(actual, str):
        return False
    aliases = {"base": NETWORK_BASE_MAINNET, "base-sepolia": NETWORK_BASE_SEPOLIA}
    return expected == aliases.get(actual, actual)


def settle(payment_payload: dict, payment_requirements: dict, *,
           pending: dict | None = None,
           remember_pending: Callable[[dict], bool] | None = None) -> dict:
    """Submit or reconcile a payment. On initial pending, resend the same
    body once; on exact-request recovery, use the recorded broadcast identity.

    A missing, malformed, or ambiguous answer after a known broadcast is
    still pending. Only CDP's documented on-chain failure for that same
    transaction can pause automatic retries for office review. Neither state
    is payment. Persist a newly reported broadcast before resending when
    called from the paid HTTP flow; do not resend if persistence failed.
    """
    body = {
        "x402Version": payment_payload.get("x402Version", 2),
        "paymentPayload": payment_payload,
        "paymentRequirements": payment_requirements,
    }
    network_id = payment_requirements.get("network")
    first_attempt = pending is None
    if first_attempt:
        result = _facilitator_call("/settle", body)
        if not is_settlement_pending(result):
            if not isinstance(result, dict) or type(result.get("success")) is not bool:
                raise FacilitatorError("malformed settlement response")
            return {key: value for key, value in result.items() if key != "refundReview"}
        pending = {"tx_hash": (result.get("transaction")
                               if _settlement_network_matches(network_id, result.get("network"))
                               else None),
                   "payer": result.get("payer")}

    original_tx = pending.get("tx_hash")
    if not isinstance(original_tx, str) or not original_tx:
        original_tx = None
    unresolved = {"success": False, "transaction": original_tx, "network": network_id,
                  "payer": pending.get("payer"), "errorReason": SETTLEMENT_PENDING}
    if first_attempt and remember_pending is not None and not remember_pending(unresolved):
        return unresolved
    try:
        result = _facilitator_call("/settle", body, reconciling=True)
    except (FacilitatorError, FacilitatorUnavailable):
        return unresolved
    if not isinstance(result, dict):
        return unresolved
    tx = result.get("transaction")
    same_tx = (original_tx is not None and isinstance(tx, str)
               and tx.lower() == original_tx.lower())
    matching_network = _settlement_network_matches(network_id, result.get("network"))
    if is_settlement_pending(result):
        if original_tx is None and matching_network and isinstance(tx, str) and tx:
            unresolved["transaction"] = tx
        return unresolved
    if result.get("success") is True and matching_network and (
            same_tx or (original_tx is None and isinstance(tx, str) and tx)):
        return {**result, "transaction": original_tx or tx, "network": network_id}
    if (result.get("success") is False and same_tx and matching_network
            and network_id in (NETWORK_BASE_MAINNET, NETWORK_BASE_SEPOLIA)
            and result.get("errorReason") == _CDP_FAILED_ONCHAIN):
        return {**unresolved, "errorReason": _CDP_FAILED_ONCHAIN, "refundReview": True}
    return unresolved


# ── mock backend (tests only) ───────────────────────────────────────────────

_MOCK_SETTLED_NONCES: set[str] = set()
# settle() calls answered settlement_pending so far, per nonce (tests only).
_MOCK_PENDING_CALLS: dict[str, int] = {}
# How many settle() calls each pending outcome answers pending before the
# transfer is reported confirmed. "settle_pending" never confirms.
_MOCK_PENDING_OUTCOMES = {"settle_pending_once": 1, "settle_pending_twice": 2,
                          "settle_pending": 10 ** 9}
# Additional reconciliation outcomes used only by the explicitly gated mock.
_MOCK_FAIL_AFTER_PENDING = {"settle_pending_then_fail": 1}
_MOCK_TIMEOUT_DURING_PENDING = {"settle_pending_then_timeout": (1,),
                                "settle_pending_then_two_timeouts": (1, 2)}


def _mock_inner_and_nonce(body: dict) -> tuple[dict, str]:
    inner = (body.get("paymentPayload") or {}).get("payload") or {}
    nonce = (inner.get("authorization") or {}).get("nonce") or inner.get("nonce") or ""
    if not nonce and isinstance(inner.get("signedTxBlob"), str):
        # XRPL: a signed blob can be submitted once, like a nonce.
        nonce = "blob:" + hashlib.sha256(inner["signedTxBlob"].lower().encode()).hexdigest()
    # A bytes32 nonce is the same nonce whatever case its hex is written
    # in; the chain does not see the string. The mock must not be more
    # lenient than the chain it stands in for, or a re-cased replay would
    # "settle" here and fail there.
    return inner, nonce.lower()


def _mock_facilitator_call(path: str, body: dict) -> dict:
    """Deterministic stand-in for the real facilitator. A test controls the
    outcome by setting payload["mock_outcome"] on the PaymentPayload it
    builds: "ok" (default), "invalid", "settle_fail", "unreachable",
    "unreachable_settle", "settle_http_error" (an unexpected facilitator
    answer), and the settlement_pending family: "settle_pending_once",
    "settle_pending_twice" (pending for that many settle() calls, then
    confirmed), "settle_pending_then_fail" (pending once, then explicit
    failure), "settle_pending_then_timeout" and its two-timeout variant
    (transient transport loss during reconciliation), and "settle_pending" (never
    confirms). Once a pending
    transfer was broadcast its nonce is spent, so verify() refuses it, as the
    chain would: a resubmission must go straight to settle(). Enforces the SAME single-use-nonce property the
    real chain gives an EIP-3009 authorization for free, so a test can
    prove replay protection without a real signature.
    """
    inner, nonce = _mock_inner_and_nonce(body)
    outcome = inner.get("mock_outcome", "ok")
    payer = (inner.get("authorization") or {}).get("from") or "0xmockPayerAddress00000000000000000000000"
    net = (body.get("paymentRequirements") or {}).get("network", network())

    if path == "/verify":
        if nonce and _MOCK_PENDING_CALLS.get(nonce):
            return {"isValid": False, "payer": payer,
                    "invalidReason": "mock: authorization already broadcast"}
        if outcome == "unreachable":
            raise FacilitatorUnavailable("mock: simulated network failure on verify")
        if outcome == "invalid":
            return {"isValid": False, "payer": payer, "invalidReason": "mock: invalid signature"}
        return {"isValid": True, "payer": payer, "invalidReason": None}

    if path == "/settle":
        if outcome == "unreachable_settle":
            raise FacilitatorUnavailable("mock: simulated network failure on settle")
        if outcome == "settle_fail":
            return {"success": False, "transaction": None, "network": net,
                    "payer": payer, "errorReason": "mock: settlement failed"}
        if outcome == "settle_http_error":
            raise FacilitatorError("mock: facilitator /settle HTTP 400: unexpected body")
        if outcome in _MOCK_TIMEOUT_DURING_PENDING and nonce not in _MOCK_SETTLED_NONCES:
            done = _MOCK_PENDING_CALLS.get(nonce, 0)
            _MOCK_PENDING_CALLS[nonce] = done + 1
            tx = "0xmockpending" + hashlib.sha256(nonce.encode()).hexdigest()[:24]
            if done == 0:
                return {"success": False, "transaction": tx, "network": net,
                        "payer": payer, "errorReason": SETTLEMENT_PENDING}
            if done in _MOCK_TIMEOUT_DURING_PENDING[outcome]:
                raise FacilitatorUnavailable("mock: reconciliation response timed out")
            _MOCK_SETTLED_NONCES.add(nonce)
            return {"success": True, "transaction": tx, "network": net,
                    "payer": payer}
        if outcome in _MOCK_FAIL_AFTER_PENDING and nonce not in _MOCK_SETTLED_NONCES:
            done = _MOCK_PENDING_CALLS.get(nonce, 0)
            tx = "0xmockpending" + hashlib.sha256(nonce.encode()).hexdigest()[:24]
            if done < _MOCK_FAIL_AFTER_PENDING[outcome]:
                _MOCK_PENDING_CALLS[nonce] = done + 1
                return {"success": False, "transaction": tx, "network": net,
                        "payer": payer, "errorReason": SETTLEMENT_PENDING}
            return {"success": False, "transaction": tx, "network": net,
                    "payer": payer, "errorReason": _CDP_FAILED_ONCHAIN}
        if outcome in _MOCK_PENDING_OUTCOMES and nonce not in _MOCK_SETTLED_NONCES:
            done = _MOCK_PENDING_CALLS.get(nonce, 0)
            tx = "0xmockpending" + hashlib.sha256(nonce.encode()).hexdigest()[:24]
            if done < _MOCK_PENDING_OUTCOMES[outcome]:
                _MOCK_PENDING_CALLS[nonce] = done + 1
                return {"success": False, "transaction": tx, "network": net,
                        "payer": payer, "errorReason": SETTLEMENT_PENDING}
            _MOCK_SETTLED_NONCES.add(nonce)
            return {"success": True, "transaction": tx, "network": net,
                    "payer": payer, "errorReason": None}
        if nonce and nonce in _MOCK_SETTLED_NONCES:
            return {"success": False, "transaction": None, "network": net,
                    "payer": payer, "errorReason": "mock: authorization nonce already used"}
        if nonce:
            _MOCK_SETTLED_NONCES.add(nonce)
        return {"success": True, "transaction": f"0xmock{secrets.token_hex(16)}",
                "network": net, "payer": payer, "errorReason": None}

    raise FacilitatorError(f"mock: unknown path {path}")


def _mock_extension_header(path: str, body: dict) -> str | None:
    """TESTS ONLY: what CDP sends in EXTENSION-RESPONSES. A settle whose
    payload declares extensions.bazaar gets {"bazaar": {"status":
    "processing"}}; mock_outcome "bazaar_rejected" gets a rejection."""
    payment = body.get("paymentPayload") or {}
    if path != "/settle" or not isinstance((payment.get("extensions") or {}).get("bazaar"), dict):
        return None
    inner = payment.get("payload") or {}
    outcome = ({"status": "rejected", "rejectedReason": "mock: input does not match schema"}
               if inner.get("mock_outcome") == "bazaar_rejected" else {"status": "processing"})
    return base64.b64encode(json.dumps({"bazaar": outcome}).encode()).decode()


def reset_mock_state() -> None:
    """TESTS ONLY: clear the mock nonce set between test cases."""
    _MOCK_SETTLED_NONCES.clear()
    _MOCK_PENDING_CALLS.clear()


# ── settlement state: paid? delivered? (two append-only ledgers) ──────────
#
# One settled payment buys exactly one valuable anchor. Two facts are kept
# per payment identifier, each in its own append-only, last-row-wins file
# (the shape lightning.py's spent-set established):
#
#   PAID       x402_ledger.jsonl — a row with settled=true, written the
#              moment settle() succeeds and BEFORE any anchor work. Never
#              undone: money moved on-chain. A failed settle() attempt is
#              recorded too (settled=false) for the audit trail, and counts
#              for nothing.
#   DELIVERED  x402_claimed.jsonl — the atomic claim taken immediately
#              before the anchor and left standing once a calendars_ok>0
#              receipt exists; RELEASED when the anchor produced nothing
#              worth paying for, so the same payload can redeem the held
#              settlement with another attempt.
#
# The claim also does what lightning.claim() does: N concurrent requests
# carrying the SAME signed payload get one anchor, not N — the read and the
# mark happen under one exclusive lock, so no two can both find it free.

_CLAIM_FILE = "x402_claimed.jsonl"


def _claim_path() -> Path:
    return _data_dir() / _CLAIM_FILE


# Claim ownership across processes (@x402-two-process-boot-release). A
# process that takes a claim holds a SHARED flock on this file for the rest
# of its life; the boot-time release runs only when it can take the lock
# EXCLUSIVELY, i.e. when no other live process on this data dir can hold a
# claim. The kernel drops a dead process's lock, so the crash-then-restart
# case still releases. One descriptor per process and path: flock converts
# the lock this process already holds instead of conflicting with it.
_OWNER_FILE = "x402_claims.owner.lock"
_OWNER_FDS: dict[str, int] = {}

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX: the old single-process rule
    _fcntl = None


def _owner_fd() -> int | None:
    if _fcntl is None:
        return None
    path = str(_data_dir() / _OWNER_FILE)
    fd = _OWNER_FDS.get(path)
    if fd is None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        _OWNER_FDS[path] = fd
    return fd


def _hold_claim_ownership() -> None:
    """Mark this process as one that may hold claims (shared, blocking: it
    waits out a boot-time release that is running in another process)."""
    fd = _owner_fd()
    if fd is not None:
        _fcntl.flock(fd, _fcntl.LOCK_SH)


def payment_identifier(payment_payload: dict) -> str:
    """A stable single-use identifier for a signed payment payload.

    The exact-EVM scheme's own single-use property is the EIP-3009
    authorization nonce — that is what actually gets consumed on-chain.
    Falling back to a hash of the whole payload keeps any other scheme
    safely single-use too, rather than silently skipping the claim for a
    shape this module doesn't specifically recognise.

    The nonce is lower-cased before it becomes the key. It used to be
    taken as sent: a bytes32 value the chain compares as bytes was being
    compared here as a STRING, so 0xAABB.. and 0xaabb.. — one signed
    authorization — were two identifiers, and the re-cased resubmission of
    a spent payload passed the single-use check as new. Every caller keys
    on this function, so every caller gets the same key for the same nonce.
    """
    inner = payment_payload.get("payload") or {}
    nonce = (inner.get("authorization") or {}).get("nonce")
    if isinstance(nonce, str) and nonce:
        return f"nonce:{nonce.lower()}"
    # XRPL exact scheme (server/x402_xrpl.py): one server-minted invoice buys
    # one anchor. The signed Payment commits to it (InvoiceID = SHA-256 of
    # the invoiceId), so the invoice is the single-use key, as EIP-3009's
    # nonce is on Base.
    accepted = payment_payload.get("accepted") or {}
    invoice = (accepted.get("extra") or {}).get("invoiceId") if isinstance(accepted, dict) else None
    if (isinstance(inner.get("signedTxBlob"), str) and isinstance(invoice, str) and invoice
            and str(accepted.get("network", "")).startswith("xrpl:")):
        return f"xrpl-invoice:{invoice.lower()}"
    digest = hashlib.sha256(
        json.dumps(payment_payload, sort_keys=True).encode()).hexdigest()
    return f"payload:{digest}"


def payment_digest(payment_payload: dict) -> str:
    """A digest of the signed part of the payload (the signature and the
    authorization it covers), hex lower-cased so re-casing cannot make two
    of one. It tells two different signed payloads that share a nonce
    apart. It is NOT a secret and proves nothing about who presents it.

    Round 2 (672be2f) bound redemption of a held payment to this digest on
    the premise "only the payer holds the signature". That premise is
    false for this scheme: the facilitator settles by calling EIP-3009
    transferWithAuthorization(from, to, value, validAfter, validBefore,
    nonce, signature), so every field hashed here is in the settling
    transaction's calldata the moment the transfer lands. Review of
    672be2f (2026-09-30, reproduced three times): an observer rebuilt the
    payload from calldata, redeemed a victim's held payment for their own
    hash, and the victim's resubmission was told the observer's receipt.
    What binds a redemption now is request_digest() below, which nothing
    on-chain contains.
    """
    inner = payment_payload.get("payload") or {}
    def _norm(v):
        if isinstance(v, str):
            return v.lower()
        if isinstance(v, dict):
            return {k: _norm(x) for k, x in v.items()}
        if isinstance(v, list):
            return [_norm(x) for x in v]
        return v
    signed = {"signature": _norm(inner.get("signature")),
              "authorization": _norm(inner.get("authorization"))}
    if isinstance(inner.get("signedTxBlob"), str):
        # XRPL: the signed Payment blob is the whole signed object.
        signed = {"signedTxBlob": inner["signedTxBlob"].lower()}
    elif not signed["signature"] and not signed["authorization"]:
        signed = _norm(payment_payload)
    return hashlib.sha256(
        json.dumps(signed, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def request_digest(request_body: dict) -> str:
    """What binds a held payment's redemption, and the naming of the
    receipt it bought, to the request that PAID: a digest of the whole
    parsed request body (canonical JSON, keys sorted, so key order does not
    matter and every value does).

    Nothing here is on-chain. That does NOT make the body secret: a
    non-private receipt serves hash_hex, the label and the rest of the body
    publicly at /api/receipt/<id>, and the held 0-calendar 200 hands out
    that receipt's URL. Review of ca45f33 (2026-09-30) rebuilt a victim's
    body from a shared receipt. What the binding guarantees is therefore
    narrower and still holds: the most anyone holding a rebuilt payload
    and body can do with a held payment is make the exact anchor its payer
    asked for — same hash, same label, same metadata — never their own,
    and it is filed under whoever it was charged for (the stored owner_id;
    see record_settlement). Its receipt email and anchor.created webhook go
    only to that identity when it presents the request itself, or to a
    notify_email carried in the paid body, never to whoever else redeems. Accepted residual, stated in
    docs/X402_AGENT_PAYMENTS.md: whoever can rebuild the body can confirm
    which receipt a payment bought (the replay 401 names it). No public
    route finds a receipt by hash, so this needs a receipt already shared.
    Only the digest is stored, never the body, so no request metadata
    enters the payment ledger.
    """
    return hashlib.sha256(json.dumps(
        request_body, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode()).hexdigest()


class ClaimSetUnavailable(RuntimeError):
    """A settlement-state ledger (claims or settlements) exists but could
    not be read, so the state is UNKNOWN. Mirrors lightning.SpentSetUnavailable:
    the caller must fail the request rather than resolve an unprovable
    state to "not claimed" or "not paid"."""


def _last_claim_state(fh, ident: str) -> str:
    state = ""
    for line in fh:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("id") != ident:
            continue
        state = "released" if row.get("released") else "claimed"
    return state


def is_claimed(ident: str) -> bool:
    """True iff this payment's anchor attempt is claimed and never released
    — after a calendars_ok>0 receipt, that is the DELIVERED state. Read
    under the file's shared lock, like paid_record(), so a claim row being
    appended by claim() is never read half-written."""
    path = _claim_path()
    if not path.exists():
        return False
    try:
        with file_lock.locked(path, mode="r", exclusive=False) as f:
            return _last_claim_state(f, ident) == "claimed"
    except OSError as e:
        raise ClaimSetUnavailable(str(e)) from e


def _write_all(fd: int, data: bytes) -> None:
    """os.write until every byte is out. If a write fails after some bytes
    of a row reached the file, terminate the torn row with a newline so the
    NEXT writer's row starts on a line of its own (a torn row is skipped by
    the readers; a row glued onto it would be lost with it)."""
    written = 0
    try:
        while written < len(data):
            written += os.write(fd, data[written:])
    except OSError:
        if 0 < written < len(data):
            try:
                os.write(fd, b"\n")
            except OSError:
                pass
        raise


def claim(payment_payload: dict, receipt_id: str = "") -> tuple[bool, str]:
    """Atomically reserve this payment's one anchor attempt. Returns
    (claimed, ident).

    Taken immediately before the anchor, for a just-settled payment and for
    a held one being redeemed alike. Read and append happen under one
    exclusive lock (file_lock.locked), so the check and the mark cannot be
    interleaved by another thread or process — the same guarantee
    lightning.claim() gives L402 credentials. A claim left standing IS the
    "delivered" state; release() is the only way back.
    """
    ident = payment_identifier(payment_payload)
    path = _claim_path()
    try:
        _hold_claim_ownership()
    except OSError as e:
        raise ClaimSetUnavailable(str(e)) from e
    # Every OSError, including the OPEN: a claim file that cannot be opened
    # escaped as an unhandled exception after settle() had moved the money
    # (self-review of 672be2f). The caller answers ClaimSetUnavailable with
    # a 503 that says the payment is held.
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock.locked(path, mode="a+") as f:
            f.seek(0)
            if _last_claim_state(f, ident) == "claimed":
                return False, ident
            # Unbuffered, straight to the O_APPEND descriptor, while the lock
            # is held. Through the buffered file object a failed flush left
            # the claim line (and the release row after it) in the buffer,
            # and file_lock closes the file only AFTER unlocking: the late
            # rows then landed on top of a concurrent request's claim and
            # released it (review of d9d95e9). With os.write nothing of this
            # call is left to reach the file once the lock drops.
            fd = f.fileno()
            _write_all(fd, (json.dumps({
                "id": ident, "receipt_id": receipt_id,
                "claimed_at": int(time.time()),
            }) + "\n").encode())
            try:
                os.fsync(fd)
            except OSError:
                # The claim line may already be on disk; left standing it
                # reads as DELIVERED and the 503 below ("held — resubmit")
                # would be false (review of ca45f33). Release it under the
                # same lock, best effort; if even that fails, boot-time
                # release_stranded_claims() covers it.
                try:
                    _write_all(fd, (json.dumps({
                        "id": ident, "released": True,
                        "released_at": int(time.time()),
                    }) + "\n").encode())
                except OSError:
                    pass
                raise
    except OSError as e:
        raise ClaimSetUnavailable(str(e)) from e
    return True, ident


def release(ident: str) -> None:
    """Undo a claim whose anchor produced nothing worth paying for (the
    anchor raised, or a 0-calendar outage). The settlement behind it stays
    PAID and is now held: the same payload redeems it on its next try."""
    path = _claim_path()
    try:
        with file_lock.locked(path, mode="a") as f:
            f.write(json.dumps({
                "id": ident, "released": True,
                "released_at": int(time.time()),
            }) + "\n")
    except OSError:
        # Best effort, in the safe direction (same call lightning.release()
        # makes): a claim that stays standing reads as delivered, so its
        # charged payment is answered 401 until the next boot releases it
        # (release_stranded_claims); a lost claim would risk free anchors.
        pass


# ── ledger (append-only; same shape as credits.py / referrals.py) ─────────

def _ledger_path() -> Path:
    return _data_dir() / _LEDGER_FILE


def record_settlement(*, ident: str, receipt_id: str, amount_atomic: str,
                       asset_addr: str, network_id: str, tx_hash: str | None,
                       payer: str | None, settled: bool, reason: str = "",
                       delivered: bool = False, digest: str = "",
                       request_digest: str = "", owner_id: str = "") -> None:
    """Append one row per settle() attempt, written the moment the
    facilitator answers — before any anchor, so `receipt_id` is empty on
    the charge row; mark_delivered() appends the row that names the
    receipt once one exists. `ident` is what settlement_state() reads the
    file by. Flushed and fsynced before the lock is released, like claim():
    a charge that only lived in a buffer when the process died would be
    money taken with no record of it.

    Payer identity: the on-chain address already present in `payer` /
    `tx_hash`, and `owner_id`, the HMAC account id (never the email) of a
    caller who was SUBSCRIBED at charge time, which a held private
    redemption needs to file the receipt under its payer. Nobody else's
    account is linked to a payment (review of d9d95e9)."""
    path = _ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.locked(path, mode="a") as f:
        f.write(json.dumps({
            "ts": int(time.time()),
            "id": ident,
            "receipt_id": receipt_id,
            "amount_atomic": amount_atomic,
            "asset": asset_addr,
            "network": network_id,
            "tx_hash": tx_hash,
            "payer": payer,
            "settled": settled,
            "delivered": delivered,
            "reason": reason,
            # Tells two signed payloads sharing a nonce apart; public
            # on-chain once settled, so it binds nothing on its own. See
            # payment_digest().
            "digest": digest,
            # Binds a redemption to the REQUEST that paid; nothing on-chain
            # contains it. See request_digest(). A charge row without it is
            # redeemable by no request at all.
            "request_digest": request_digest,
            # Who the charge was made FOR: auth.email_id() of the payer's
            # session / API key (the HMAC id, never the email), "" when
            # anonymous. A held redemption files the receipt under this,
            # not under whoever presents the identical request (review of
            # ca45f33).
            "owner_id": owner_id,
        }, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _last_settled_row(fh, ident: str) -> dict | None:
    """The last row that records a SUCCESSFUL settle() for this identifier
    (a failed attempt, settled=false, is audit only and never counts as
    paid), or None. Corrupt lines are skipped, as in _last_claim_state."""
    found = None
    for line in fh:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("id") == ident and row.get("settled"):
            found = row
    return found


NO_ANSWER_REASON = "no answer from the facilitator; on-chain outcome unknown"
# The facilitator answered /settle with something that is neither a
# SettleResponse nor settlement_pending (an HTTP error with an unknown body).
# Whether it broadcast anything is not known, so it is treated like no answer.
UNEXPECTED_ANSWER_REASON = "unexpected facilitator answer to settle; on-chain outcome unknown"
# Every attempt reason whose transfer MAY have landed. Rows with these count
# for nothing as payment, and make later refusals say an attempt existed.
_OUTCOME_UNKNOWN_REASONS = frozenset({NO_ANSWER_REASON, UNEXPECTED_ANSWER_REASON,
                                      SETTLEMENT_PENDING, REFUND_OWED})


def record_attempt(*, ident: str, digest: str, amount_atomic: str, asset_addr: str,
                   network_id: str, payer: str | None, request_digest: str = "",
                   tx_hash: str | None = None, reason: str = NO_ANSWER_REASON) -> None:
    """A settle() call whose outcome is NOT known: no answer at all
    (NO_ANSWER_REASON), an unexpected answer (UNEXPECTED_ANSWER_REASON), or
    settlement_pending, which carries the broadcast `tx_hash`. The transfer
    may or may not have landed, so this row counts for nothing as payment
    (settled=false) — but it is the only record that the office asked the
    network to move this customer's money. A later refusal of the same
    authorization as "used" then reads differently from a refusal with no
    such history, and a pending row lets the identical resubmission go
    straight back to settle() (see pending_settlement())."""
    if reason not in _OUTCOME_UNKNOWN_REASONS:
        raise ValueError(f"not an outcome-unknown reason: {reason!r}")
    record_settlement(ident=ident, receipt_id="", amount_atomic=amount_atomic,
                      asset_addr=asset_addr, network_id=network_id, tx_hash=tx_hash,
                      payer=payer, settled=False, reason=reason, digest=digest,
                      request_digest=request_digest)


# Identifiers whose settle() SUCCEEDED but whose charge row could not be
# written. Process-lifetime only (the disk that should hold it is the thing
# that failed), so it is a bonus signal: the refusal wording in app.py never
# claims "nothing was charged" on its own, and does not depend on this.
_UNRECORDED_SETTLEMENTS: set[str] = set()


def note_unrecorded_settlement(ident: str) -> None:
    """settle() succeeded and record_settlement() raised: remember it so
    the next refusal of the same authorization says an earlier attempt
    existed instead of contradicting the 503 that carried the tx id."""
    _UNRECORDED_SETTLEMENTS.add(ident)


def unanswered_attempt(ident: str) -> bool:
    """True iff a settle() for this identifier once got no answer (or
    succeeded without a written record, this process) and no successful
    settlement has been recorded since."""
    if ident in _UNRECORDED_SETTLEMENTS:
        return True
    path = _ledger_path()
    if not path.exists():
        return False
    seen = False
    try:
        with file_lock.locked(path, mode="r", exclusive=False) as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("id") != ident:
                    continue
                if row.get("settled"):
                    seen = False
                elif row.get("reason") in _OUTCOME_UNKNOWN_REASONS:
                    seen = True
    except OSError as e:
        raise ClaimSetUnavailable(str(e)) from e
    return seen


def pending_verify_result(pending_row: dict) -> dict:
    """The VerifyResponse-shaped stand-in app.py uses for an identical
    resubmission of a settlement_pending payment: verify() is NOT called
    again (the broadcast nonce is spent, so it could only refuse), and the
    facilitator re-checks everything on the resent settle request anyway.
    Only reachable through pending_settlement(), i.e. for the exact signed
    payload and body that already passed verify() once."""
    return {"isValid": True, "payer": pending_row.get("payer"), "invalidReason": None,
            "resent_after_pending": True}


def pending_settlement(ident: str, digest: str, request_digest: str) -> dict | None:
    """The settlement_pending attempt this exact request is waiting on, or
    None. Only the identical request counts (same signed payload digest and
    same request body digest), and only while no settled row and no later
    terminal attempt has been written for the identifier. The caller then
    resends the original settle request unchanged instead of calling
    verify() again: a broadcast authorization's nonce is already spent, so
    verify() can only refuse it, and the facilitator reconciles the earlier
    broadcast on settle (CDP settlement-pending guide, step 3). Raises
    ClaimSetUnavailable like paid_record()."""
    path = _ledger_path()
    if not path.exists():
        return None
    last = None
    try:
        with file_lock.locked(path, mode="r", exclusive=False) as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("id") == ident:
                    last = row
    except OSError as e:
        raise ClaimSetUnavailable(str(e)) from e
    if (last is None or last.get("settled") or last.get("reason") != SETTLEMENT_PENDING
            or not digest or last.get("digest") != digest
            or not request_digest or last.get("request_digest") != request_digest):
        return None
    return last


def refund_owed_record(ident: str, digest: str, request_digest: str) -> dict | None:
    """The manual refund-review row for this exact request, or None.

    The identical resubmission reports review, without calling the
    facilitator again. The row establishes neither payment nor refund.
    Raises ClaimSetUnavailable like pending_settlement()."""
    path = _ledger_path()
    if not path.exists():
        return None
    last = None
    try:
        with file_lock.locked(path, mode="r", exclusive=False) as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("id") == ident:
                    last = row
    except OSError as e:
        raise ClaimSetUnavailable(str(e)) from e
    if (last is None or last.get("settled") or last.get("reason") != REFUND_OWED
            or not digest or last.get("digest") != digest
            or not request_digest or last.get("request_digest") != request_digest):
        return None
    return last


def paid_record(ident: str) -> dict | None:
    """The settlement this identifier is paid by, or None if settle() has
    never succeeded for it. Read under the ledger's shared lock, so a row
    being appended is never read half-written.

    Raises ClaimSetUnavailable when the ledger exists but cannot be read —
    an unreadable ledger is not "unpaid". Resolving it that way would
    settle the same nonce again (which can only fail on-chain) or, worse,
    treat a held payment as never made.
    """
    path = _ledger_path()
    if not path.exists():
        return None
    try:
        with file_lock.locked(path, mode="r", exclusive=False) as f:
            return _last_settled_row(f, ident)
    except OSError as e:
        raise ClaimSetUnavailable(str(e)) from e


def mark_delivered(ident: str, receipt_id: str) -> None:
    """Append the row that links a held settlement to the receipt it
    finally bought — the audit trail's payment -> artifact link, the same
    annotation lightning.mark_spent() makes. The DELIVERED decision itself
    is the claim left standing (claim()/release()); this row records it."""
    paid = paid_record(ident) or {}
    record_settlement(
        ident=ident, receipt_id=receipt_id,
        amount_atomic=paid.get("amount_atomic", ""), asset_addr=paid.get("asset", ""),
        network_id=paid.get("network", ""), tx_hash=paid.get("tx_hash"),
        payer=paid.get("payer"), settled=True, delivered=True,
        digest=paid.get("digest", ""), request_digest=paid.get("request_digest", ""),
        owner_id=paid.get("owner_id", ""))


def charge_owner(ident: str) -> str:
    """The owner_id recorded when this payment was charged ("" when the
    payer was anonymous, or the row predates the field). Raises
    ClaimSetUnavailable like paid_record()."""
    return (paid_record(ident) or {}).get("owner_id") or ""


def settlement_state(ident: str, digest: str = "",
                     request_digest: str = "") -> tuple[str, dict | None]:
    """Where a payment identifier stands, before any facilitator call:

        ("foreign", record)    settled, but the request presented is not
                               the one that paid: a different signed
                               payload (digest mismatch) or — the binding
                               that matters, since the signed payload is
                               public on-chain once settled — a different
                               request body (request_digest mismatch). A
                               replay answer that names no receipt, never
                               a redemption. A charge row missing either
                               digest is foreign to every request.

        ("unpaid", None)       settle() has never succeeded for it: a fresh
                               payment — app.py must verify(), then settle(),
                               then record the charge, then anchor
        ("held", record)       settled, but no valuable anchor delivered yet
                               (a 0-calendar outage, or the anchor raised):
                               the same payload redeems it — claim + anchor
                               again, NO second verify()/settle()
        ("delivered", record)  settled AND a valuable anchor was delivered:
                               any further resubmission is a replay

    `record` is the charge rebuilt in SettleResponse shape (the ledger row
    stores it as tx_hash/payer/network), so a redeemed anchor answers with
    the real transaction it was paid by, in the same PAYMENT-RESPONSE
    header a first-try anchor gets. Raises ClaimSetUnavailable when either
    ledger exists but cannot be read; the caller must fail the request.
    """
    row = paid_record(ident)
    if row is None:
        return "unpaid", None
    record = {"success": True, "transaction": row.get("tx_hash"),
              "network": row.get("network"), "payer": row.get("payer"),
              "errorReason": None}
    if (not digest or row.get("digest") != digest
            or not request_digest or row.get("request_digest") != request_digest):
        return "foreign", record
    delivered = is_claimed(ident)
    if delivered:
        # The delivery row (last settled row, delivered=true) names the
        # receipt the payment bought, so the rightful payer's replay can be
        # answered with it even when the first response was lost.
        record["receipt_id"] = row.get("receipt_id") or ""
        return "delivered", record
    return "held", record


def release_stranded_claims() -> int:
    """Release every standing claim that never reached delivery.

    A claim is taken just before the anchor; delivery appends a
    delivered=true row. If the process died in between, the claim stood
    for ever and the customer's charged payment answered 401 with no way
    back (review of a2d37d2, 2026-09-30). No anchor is in flight when the
    server starts, so a standing claim with no delivery row at boot is
    exactly that case. Returns the number released; counts only, no ids,
    go to the log.

    Production runs one process per data directory (one Fly machine, one
    volume). A second process booting on a shared data dir used to release
    a claim the first held mid-anchor, so the identical request bought a
    second anchor on one payment (reproduced with two processes,
    2026-10-17). Now the release runs only while this process holds the
    claim-ownership lock exclusively: with another live claimer on the data
    dir it releases nothing and returns 0. Not age-gated on purpose: a crash
    followed by a restart seconds later is the common case, and its fresh
    claim must be released too (the dead process's lock is gone)."""
    fd = None
    try:
        fd = _owner_fd()
        if fd is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except BlockingIOError:
        sys.stderr.write("[x402] boot release skipped: another live process holds "
                         "claims on this data directory\n")
        return 0
    except OSError as e:
        raise ClaimSetUnavailable(str(e)) from e
    try:
        return _release_stranded_locked()
    finally:
        if fd is not None:
            # Keep holding it shared: this process may take claims next.
            _fcntl.flock(fd, _fcntl.LOCK_SH)


def _release_stranded_locked() -> int:
    cpath = _claim_path()
    if not cpath.exists():
        return 0
    delivered: set[str] = set()
    lpath = _ledger_path()
    if lpath.exists():
        try:
            with file_lock.locked(lpath, mode="r", exclusive=False) as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if row.get("settled") and row.get("delivered"):
                        delivered.add(row.get("id"))
        except OSError as e:
            raise ClaimSetUnavailable(str(e)) from e
    states: dict[str, str] = {}
    try:
        with file_lock.locked(cpath, mode="r", exclusive=False) as f:
            for line in f:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ident = row.get("id")
                if not isinstance(ident, str):
                    continue
                states[ident] = "released" if row.get("released") else "claimed"
    except OSError as e:
        raise ClaimSetUnavailable(str(e)) from e
    stranded = [i for i, st in states.items() if st == "claimed" and i not in delivered]
    for ident in stranded:
        release(ident)
    return len(stranded)


def iter_ledger_rows():
    path = _ledger_path()
    if not path.exists():
        return
    with path.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue



# ── Paying into Stripe (2026-11-04) ─────────────────────────────────────────
# With ORPHO_X402_STRIPE_RECORD=1 the pay-to address is a Stripe crypto
# deposit address, and every SUCCESSFUL settlement, once its charge row is in
# the ledger above, is also recorded in Stripe as a PaymentIntent
# (stripe_api.record_x402_payment). Off by default.
#
# The money has already moved on-chain by then, so recording never blocks or
# fails the paid anchor: it runs on a background thread. Its row is written
# to x402_stripe_pending.jsonl BEFORE the Stripe call (a crash mid-call leaves
# it there) and removed only once Stripe answered success. What is left is
# retried at boot and by retry_stripe_pending(), always with the same
# Idempotency-Key (the payment identifier), so a retry cannot create a second
# PaymentIntent. /api/health shows the on/off switch and the pending COUNT.

_STRIPE_PENDING_FILE = "x402_stripe_pending.jsonl"
_STRIPE_RECORD_ENV = "ORPHO_X402_STRIPE_RECORD"
_STRIPE_DEPOSIT_ENV = "ORPHO_X402_STRIPE_DEPOSIT_ADDRESS"


# The names are spelled out at each read (not via the constants above) so a
# search for the variable, and tests/test_deploy_docs_name_real_env_vars.py,
# find where it is read.
def stripe_record_enabled() -> bool:
    return os.environ.get("ORPHO_X402_STRIPE_RECORD", "").strip() == "1"


def stripe_deposit_address() -> str:
    return os.environ.get("ORPHO_X402_STRIPE_DEPOSIT_ADDRESS", "").strip()


def stripe_record_problems() -> list[str]:
    """Why recording into Stripe is misconfigured, or []. Part of
    config_problems(), so a misconfigured recorder keeps the rail unarmed
    rather than taking payments Stripe will never book. Names env vars only,
    never their values."""
    raw = os.environ.get("ORPHO_X402_STRIPE_RECORD", "").strip()
    if raw not in ("", "0", "1"):
        return [f"{_STRIPE_RECORD_ENV} must be 1 (on) or 0 / unset (off)"]
    if raw != "1":
        return []
    out = []
    deposit = stripe_deposit_address()
    if not deposit:
        out.append(f"{_STRIPE_RECORD_ENV}=1 but {_STRIPE_DEPOSIT_ENV} is unset")
    elif pay_to().lower() != deposit.lower():
        out.append(f"{_STRIPE_RECORD_ENV}=1 but ORPHO_X402_PAY_TO_ADDRESS is not "
                   f"{_STRIPE_DEPOSIT_ENV}: payments would not reach Stripe")
    if network() not in (NETWORK_BASE_MAINNET, NETWORK_BASE_SEPOLIA):
        out.append(f"{_STRIPE_RECORD_ENV}=1 but ORPHO_X402_NETWORK is not Base "
                   "mainnet or Base Sepolia")
    if not os.environ.get("STRIPE_SECRET_KEY", "").strip():
        out.append(f"{_STRIPE_RECORD_ENV}=1 but STRIPE_SECRET_KEY is unset")
    return out


def _stripe_pending_path() -> Path:
    return _data_dir() / _STRIPE_PENDING_FILE


def _stripe_pending_lock() -> Path:
    # A sidecar lock, not the file itself: removal os.replace()s the file,
    # which changes its inode (same reason as analytics.append_event).
    return _data_dir() / (_STRIPE_PENDING_FILE + ".lock")


def stripe_pending_add(row: dict) -> None:
    """Append one pending row, fsynced, under the sidecar lock."""
    path = _stripe_pending_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, separators=(",", ":")) + "\n"
    with file_lock.locked(_stripe_pending_lock(), mode="a"):
        if file_lock.ends_mid_line(path):
            line = "\n" + line
        with open(path, "a") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def stripe_pending_rows() -> list[dict]:
    """Pending rows, the last one per payment identifier. Torn or foreign
    lines are skipped. Unlocked read: removal replaces the file whole."""
    path = _stripe_pending_path()
    rows: dict[str, dict] = {}
    try:
        with path.open() as f:
            for line in f:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict) and isinstance(row.get("id"), str):
                    rows[row["id"]] = row
    except FileNotFoundError:
        return []
    return list(rows.values())


def stripe_pending_count() -> int:
    return len(stripe_pending_rows())


def stripe_pending_remove(ident: str) -> None:
    """Drop every row for `ident`: the rest go to a temp file, fsynced, then
    os.replace()d over the pending file, so a crash leaves the old file or
    the new one, never a half-written one."""
    path = _stripe_pending_path()
    with file_lock.locked(_stripe_pending_lock(), mode="a"):
        try:
            lines = path.read_text().splitlines(keepends=True)
        except FileNotFoundError:
            return
        kept = []
        for line in lines:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                if line.strip():
                    kept.append(line if line.endswith("\n") else line + "\n")
                continue
            if not (isinstance(row, dict) and row.get("id") == ident):
                kept.append(line if line.endswith("\n") else line + "\n")
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with open(tmp, "w") as out:
                os.chmod(tmp, 0o600)
                out.write("".join(kept))
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
        try:
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass


def _stripe_attempt(row: dict, *, on_disk: bool) -> bool:
    """One Stripe call for one pending row. True when Stripe booked it.
    Logs the error CATEGORY only: no key, no tx hash, no payer."""
    import stripe_api  # local: x402 stays importable without the Stripe module
    try:
        res = stripe_api.record_x402_payment(
            tx_hash=row.get("tx_hash") or "", amount_atomic=row.get("amount_atomic"),
            network_id=row.get("network") or "", payer=row.get("payer"),
            idempotency_key=row["id"])
    except Exception as e:  # never let a recorder bug escape a thread
        res = {"ok": False, "category": f"exception:{type(e).__name__}"}
    if res.get("ok"):
        if on_disk:
            try:
                stripe_pending_remove(row["id"])
            except OSError as e:
                # Booked, but still listed: the next retry re-sends the same
                # Idempotency-Key and Stripe answers with the same intent.
                sys.stderr.write(f"[x402] stripe recorded; pending row not removed "
                                 f"({type(e).__name__})\n")
        return True
    if not on_disk:
        try:
            stripe_pending_add(row)
            on_disk = True
        except OSError as e:
            sys.stderr.write(f"[x402] stripe record failed (category={res.get('category')}) "
                             f"and its pending row could not be written "
                             f"({type(e).__name__}); not retried\n")
            return False
    sys.stderr.write(f"[x402] stripe record failed (category={res.get('category')}); "
                     "kept pending for retry\n")
    return False


def stripe_record_settlement(*, ident: str, tx_hash: str | None, amount_atomic,
                             network_id: str, payer: str | None,
                             wait: bool = False) -> threading.Thread:
    """Queue one settled payment for Stripe and record it on a background
    thread. Call only after record_settlement() wrote the SUCCESSFUL charge
    row. The pending row is written here, synchronously, before the thread
    starts; `wait` joins the thread (tests)."""
    row = {"ts": int(time.time()), "id": ident, "tx_hash": tx_hash or "",
           "amount_atomic": str(amount_atomic), "network": network_id,
           "payer": payer or ""}
    try:
        stripe_pending_add(row)
        on_disk = True
    except OSError as e:
        sys.stderr.write(f"[x402] stripe pending row not written ({type(e).__name__}); "
                         "recording anyway\n")
        on_disk = False
    t = threading.Thread(target=_stripe_attempt, args=(row,), kwargs={"on_disk": on_disk},
                         name="x402-stripe-record", daemon=True)
    t.start()
    if wait:
        t.join()
    return t


def retry_stripe_pending() -> tuple[int, int]:
    """Re-send every pending row with its original Idempotency-Key. Returns
    (recorded, still_pending). Runs at boot (server/app.py main) and is
    callable directly."""
    done = 0
    rows = stripe_pending_rows()
    for row in rows:
        if _stripe_attempt(row, on_disk=True):
            done += 1
    return done, len(rows) - done
