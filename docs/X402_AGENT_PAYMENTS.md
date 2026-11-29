# x402 — pay-per-anchor for agents (USDC on Base)

An AI agent with no account pays cents in USDC for exactly one anchor: the
x402 protocol (coinbase/x402 reference implementation), plain HTTP and
JSON, no invoice round-trip. See `server/x402.py` for the implementation
and `tests/test_x402_payment_flow.py` for the proof.

**Not the same rail as L402** (`docs/LIGHTNING_L402.md`): L402 pays in
Bitcoin sats over Lightning; x402 pays in USDC on Base. Both sit on the
SAME endpoint (`POST /api/anchor`). **L402 was retired on 2026-09-28**; x402
was not. While L402 is retired, a request carrying an
`Authorization: L402 ...` credential is answered 410 before anything else
on it is read, including an x402 payment header: the x402 payment is not
verified, not settled and not charged, and the 410 body says so. Without an
L402 credential the order is pack token → x402 — the first credential
present wins, so a request is never charged twice.

## Paid-only discovery route (local release candidate)

The candidate adds `POST /api/anchor/paid` for a single SHA-256 digest
and the same Orphograph receipt shape as `POST /api/anchor`. It does **not** replace
the legacy path or alter its quota, credit, client compatibility, or
challenge rules. A syntactically valid unpaid request receives an x402 v2
`402` when the rail is armed, even when the caller still has free quota.
The paid-only lane never spends a free allowance or Pack credit. It does
not introduce paid folder or batch anchors. Its canonical production
resource, once deployed, is `https://orphograph.com/api/anchor/paid`.

This is the anonymous public-receipt lane. The request requires `hash_hex`
and may include `sha512_hex`, `client_label`, and `metadata`. No file bytes,
secrets or personal information belong in the body. The lane rejects other
fields, private receipts, account or Pack credentials, and the legacy
`X-PAYMENT` header rather than silently falling back. A paid retry uses the
v2 `PAYMENT-SIGNATURE` header and identifies the exact paid resource; retry
a held payment only with the original payload and body. An unarmed lane
fails closed rather than creating a free receipt.

| Step | Evidence |
|---|---|
| **Local check (no funds)** | Send a valid digest to the candidate route without a payment. Decode `PAYMENT-REQUIRED` and check v2, the exact paid resource, the accepted terms and the Bazaar request schema/example; legacy callers still follow the old path. A mock settlement is not live evidence. |
| **Production validation (after approved deployment)** | Confirm that the public HTTPS endpoint responds to the valid unpaid challenge before running Coinbase's endpoint validation. An OpenAPI entry or a 402 alone does not establish indexing. |
| **First live settlement (separate owner approval)** | Make one capped call with an approved payer through the CDP facilitator. The signed payment payload must include the exact resource object and `extensions.bazaar` from the challenge. Record HTTP result, receipt ID, payment amount/network, settlement transaction and facilitator Bazaar status, never a signing key or raw payment authorization. Check the settlement on Base. |
| **Independent discovery and proof** | Search the Bazaar for the exact paid URL and separately check the receipt's OpenTimestamps proof against Bitcoin once attested. A pending receipt is not Bitcoin-chain evidence; a facilitator status of `processing` is not proof of listing. |

For discovery, an unsigned anonymous POST to the paid-only path returns the
quote before inspecting the JSON body, even for a bodyless or invalid-JSON
probe. The GET/HEAD of that same path also returns the quote for **POST** and
never processes payment. Supplying a payment signature on POST still requires
a valid request before verification or settlement; alternate account or Pack
credentials are refused. A fresh quote has a fresh XRPL invoice. The
`/.well-known/x402` catalog describes available rails but does not assign an
invoice; use the 402's terms to pay. If XRPL has no existing installation
identity, read-only discovery omits that rail instead of creating a key.
`/.well-known/trustline-merchant.txt` lists the configured XRPL payout address
only when the paid lane is available and the XRPL invoice rail is ready.

Coinbase's [Get discovered (Bazaar)](https://docs.cdp.coinbase.com/x402/seller/get-discovered)
guide describes the public 402 validation, metadata screening, and a
settled call that makes a resource eligible for indexing. The paid route
describes its public timestamp receipts in x402 `resource.description` and
advertises `data` and `verification` in `resource.tags`. These are seller
discovery hints, not a way to set an Agentic.Market category. The seller
manifest mirrors them. The validator can check deployed metadata without
paying; it does not update the public index. A subsequent legitimate
settlement through the CDP facilitator can trigger discovery again.
Indexing, categorization, ranking, and continued listing are not assured.

The companion MCP client keeps legacy routing by default. When
`ORPHO_X402_PAID_ONLY=1` is enabled, a configured payer with a daily cap
is required for single-digest paid-only calls. Keep the payer key in a
restricted local key file; never paste wallet or CDP keys into chat.

## Choosing the paid route from the MCP client (finding D4)

The MCP client's default is unchanged: it posts to `/api/anchor`, uses the
free tier first and, only when a payer is configured, pays a 402 within its
caps. Nothing in this branch flips that default, so free installs and
API-key users keep working. The paid-only route is an explicit opt-in:

| Setting | Route | Who it suits |
|---|---|---|
| (nothing set) | `/api/anchor`, free tier, then a plain "limit reached" error | People trying it out; no wallet needed |
| `ORPHO_X402_PAYER_KEY_FILE` + `ORPHO_X402_DAILY_CAP_CENTS` | `/api/anchor`, free tier first, then pays 1¢ per anchor on a 402 | Existing installs that want to keep anchoring past the free tier |
| the two above + `ORPHO_X402_PAID_ONLY=1` | `/api/anchor/paid`, every anchor paid, nothing drawn from the free tier | Agent fleets that pay per run and want each call to be a paid, Bazaar-listed call |

The third row is the documented setting for repeat agent-paid usage
(`docs/REPEAT-AGENT-PAID-USAGE.md`, section 3, options C and D). Use it only
once `POST /api/anchor/paid` is deployed and answers a valid unpaid request
with a 402. A default flip (option B) stays the owner's decision after a
first live settlement.

## Settlement pending, extension diagnostics and resource matching

These apply to both `/api/anchor` and `/api/anchor/paid`.

- **`settlement_pending` (finding D1).** If the facilitator broadcast the
  transfer but did not see it confirm, the server resends the identical
  settle request once. If it is still pending, the answer is **503** with
  `Retry-After`, `x402_settlement_pending: true`, `x402_transaction` and
  `x402_network`. No anchor is made, and an attempt row (settled=false, with
  the transaction) is written. **Resend the identical request** (same
  `PAYMENT-SIGNATURE`, same body) after the delay. The server then goes
  straight back to settle, without a second verify, and delivers exactly one
  receipt once the transfer confirms. Do not sign a new authorization while
  the transaction is pending. That can charge twice. An unexpected settle
  answer (502) also writes an outcome-unknown attempt row now.
- **`EXTENSION-RESPONSES` (finding D2).** The facilitator's extension
  sidechannel (CDP reports Bazaar cataloging there) is kept for the seller.
  It goes to the server log and `x402_extension_responses.jsonl`, and the
  latest status per extension is shown under `x402_extensions` on
  `/api/health`. It is never forwarded to buyers (x402 v2 spec, section 7.2).
- **Resource matching (finding D3).** `resource` is optional in a v2 payment
  payload. On the paid route, an absent resource, or one written as the same
  URL with a trailing slash, an upper-case host or `:443`, is accepted.
  Another host, path, scheme or port is refused with 400 before any
  facilitator call. EVM `payTo`/`asset` compare case-insensitively.

## Second accept: RLUSD on XRPL (on by default)

`docs/X402_XRPL.md` describes a second `accepts` entry for the paid route:
RLUSD on the XRP Ledger, settled through t54's facilitator. It is on by
default whenever the Base rail is armed and the XRPL config is clean. The
kill switch is `ORPHO_X402_XRPL=0`.

## Protocol

    POST /api/anchor (past free tier, x402 armed)
                                  → 402 PaymentRequired: the PAYMENT-REQUIRED
                                    header is the requirements as base64 JSON
                                    (price, asset, network, pay-to address),
                                    exactly as the reference server sends it;
                                    the JSON body repeats them plus the classic
                                    limit fields and Retry-After
    agent signs an EIP-3009 authorization for that exact amount
    POST /api/anchor
      PAYMENT-SIGNATURE: <base64 PaymentPayload>   (or legacy X-PAYMENT)
                                  → 200 receipt, PAYMENT-RESPONSE header
                                    carries the settlement

Server checks, in order: parse the header → look up what this
authorization's nonce has already bought (hex case ignored: `0xAABB..` and
`0xaabb..` are one nonce) → if it already bought an anchor, nothing else
runs: the identical request is answered with the receipt it bought (a safe
retry, below) and any other request gets 401 → otherwise VERIFY with the
facilitator (cheap, no chain write) → SETTLE for real, still before any anchor work, and record the charge →
claim the nonce atomically (our own single-use lock, the same one
`lightning.claim()` gives L402 — verify() alone is not single-use) → do the
actual anchor. A payment that has not settled buys nothing: a refused
settlement is a 402 with no receipt anywhere, an unreachable facilitator a
503 with no charge — only an audit row saying the settlement call got no
answer, which never blocks a resubmission of the identical request. If the
network then refuses that resubmission as "used", the 402 says an earlier
attempt existed (`x402_earlier_attempt: true`) instead of claiming nothing
was ever charged — whether that refusal comes at settle() or already at
verify() — and a plain refusal speaks only for itself ("this request moved
no money"), never for calls the office may not have on record. The payer's
wallet is the arbiter, and support has the row.

One more office-side failure is answered by name: a settlement that
succeeded but whose ledger row could not be written is a 503 carrying
`x402_transaction` (the on-chain transaction id — the customer's proof) and
no anchor; the charge cannot be held or redeemed without its row, so the
hint says to contact support with that id rather than resubmit. A paid 200
always carries `x402_settled: true`.

Redemption is bound to the REQUEST that paid, not to anything on-chain.
Once a payment settles, the whole signed payload is public: the
facilitator settles with EIP-3009 `transferWithAuthorization(from, to,
value, validAfter, validBefore, nonce, signature)`, and every one of those
fields is in the transaction's calldata. So the charge row carries a
digest of the request body the payer sent (canonical JSON, key order
ignored; only the digest is stored), and a held payment is redeemed — and
a delivered payment's receipt is served back — only for the identical
request. Anything else presenting that payment's payload is answered like
a replay (401, no receipt named). The most anyone who rebuilds the payload
from the chain can do with a held payment is make the exact anchor its
payer asked for: same hash, same label, same metadata. A held payment
cannot be redeemed for a different hash; that is the price of the binding.

The body is not secret either, once a receipt is shared: a non-private
receipt serves its hash, label and metadata publicly, and the held 200
hands out that receipt's URL. So the binding does not rest on anyone being
unable to rebuild the body. It rests on what a redemption can produce:
the exact anchor the payer asked for, filed under whoever the charge was
made for. When the payer is a subscriber, the charge row records their
account identity (an HMAC id, never an address; nobody else's account is
linked to a payment), and a held redemption files a private receipt under
that identity, never under whoever presents the request. The redeemed
receipt's email and `anchor.created` webhook go only to that identity when
it presents the request itself (signed in, subscribed), or to a
`notify_email` carried in the paid body; otherwise nobody is mailed, and
the payer's retry of the identical request is answered with the receipt. A held
private payment also stays redeemable after the payer's subscription
lapses: it was authorised as private when it was charged. If the office
cannot read its payment records during that redemption, the answer is the
same 503 as everywhere else ("resubmit the identical request shortly"),
never the private-receipt refusal.

Safe retries. A client whose first 200 never arrived (a timeout, a dropped
connection) resends the identical request: same signed payload, same body.
Once the payment has bought its anchor, that resend is answered 200 with the
same receipt, in the shape a first paid anchor returns, with
`x402_settled: true`, `x402_payment_held: false`, `x402_replay: true` and
the same PAYMENT-RESPONSE header, rebuilt from the recorded settlement.
Nothing runs again: no verify(), no settle(), no claim, no anchor, and no
pack credit or free-tier budget is touched. A private receipt is served
that way only to its owner (the same rule as `/api/receipt/<id>`); anyone
else presenting the identical private request gets the 401, which names only
the receipt id. A request that differs in any field stays a 401 with no
receipt named. A resend that arrives while the first is still anchoring
loses the claim and gets the 401; resend it once that one has answered.

Accepted residual, stated rather than hidden: anyone who can rebuild both
the payload (from the chain) and the body (from a shared receipt) can
confirm which receipt a payment bought, because the identical request is
answered with it. No public route finds a receipt by its hash (every
receipt route takes a receipt id), so this needs a receipt that was
already shared, and it links a payment to a receipt the viewer can already
see (for a private receipt, only its id, as before).

(An earlier version of this rail, never deployed, bound redemption to a
digest of the signature and authorization on the premise that only the
payer holds the signature. That premise is false for this scheme, for the
reason above; a review reproduced an observer redeeming a held payment for
their own hash from calldata alone. The payload digest is still stored —
it tells two signed payloads sharing a nonce apart — but it binds nothing.)

A crash between the claim and delivery used to leave the claim standing,
which reads as delivered: the charged payment answered 401 for ever. Now
any failure inside the anchor releases the claim (the charge stays held),
and at boot — when no anchor can be in flight, given ONE server process
per data directory, which is the production shape — every standing claim
without a delivery row is released. One bounded consequence, stated
rather than hidden: if the anchor succeeded and the delivery row itself
could not be written (the ledger file unwritable seconds after it took the
charge row), the next boot releases that claim too, and the identical
request can redeem it for a second anchor. The cost is one anchor's price,
to the payer who did pay, on a disk that is already failing.

The first cut settled AFTER the anchor, so that nothing would be charged
for an anchor that never happened. That handed out real receipts on
verify() alone — a settle() failure afterwards could not take the 200 back
— and, with the nonce compared as a string, a re-cased resubmission of a
spent payload bought a second one. The fairness that order was after is
kept the other way round: a settled payment whose anchor then fails (a
total calendar outage, 0 of 5 accepted, no Bitcoin commitment) is HELD,
not lost. That 200 says `x402_payment_held: true` and carries no
PAYMENT-RESPONSE header; the identical request (same payload, same body),
resubmitted once calendars answer, goes straight to another anchor attempt on the money already
collected — no second settle() — and after that it is a replay like any
other. Both facts live on disk: the charge in `x402_ledger.jsonl`, the
delivery as the claim in `x402_claimed.jsonl`.

Who gets the 402: anyone past the free tier except our own pages and our
own shipped clients. Our pages: a browser marks its fetches
`Sec-Fetch-Site: same-origin`, and one with no Fetch Metadata still sends a
matching `Origin` on a POST. Our clients, by User-Agent prefix: USB capture,
the watch folder, the marketplace skill, the MCP server, both SDKs, the ACP
seller and the GitHub Action, all of which handle the 429 and some of which
are installed copies that cannot be updated. Both keep the classic 429
they already handle (the reference middleware likewise shows browsers a
paywall page, not the 402). Sending one of those headers only opts a caller
out of paying.

Before 2026-10-02 the PAYMENT-REQUIRED header carried the literal "true",
which no v2 client can read: a v2 client takes the requirements from the
header only, and falls back to the body for v1 alone
(`x402_http_client_base.py`).

## Custody posture (stated plainly)

Inbound payments only. Verification and settlement happen at the
FACILITATOR — the public `x402.org` testnet facilitator by default, or a
self-hosted / Coinbase-hosted one via `ORPHO_X402_FACILITATOR_URL`.
This module never holds a wallet key and never signs anything; signing is
entirely the agent's own client-side responsibility (the `x402` reference
package, or any x402-compliant client).

## Arming it (founder steps — until then every path falls through to the
## classic 429, exactly as before; L402 is retired and issues no challenge)

Unarmed, the server does not read the payment header at all: no
facilitator is called and no x402 ledger is touched (pinned by
`test_an_unarmed_rail_ignores_a_payment_header_and_calls_no_facilitator`).
Disarming a rail that holds settled-but-undelivered (HELD) payments
therefore leaves them unredeemable until it is armed again; check
`x402_ledger.jsonl` for held charges before removing the pay-to address.

> 2026-11-05: mainnet was approved and switched; see `docs/X402_MAINNET.md`. Item 1
> below is kept as written.

1. **Testnet only until mainnet is explicitly approved.** Create a Base
   Sepolia address to receive payments (a fresh EOA is enough; no ETH is
   needed to RECEIVE — the facilitator pays gas to settle).
2. `fly secrets set ORPHO_X402_PAY_TO_ADDRESS=0x…`
3. Optional: `ORPHO_X402_PRICE_CENTS` (default 1: one cent per receipt of any
   kind; a whole agent run or folder is one receipt; a value below 1 or not a
   whole number refuses to arm), `ORPHO_X402_NETWORK`
   (default `eip155:84532`, Base Sepolia), `ORPHO_X402_ASSET` (default the
   Base Sepolia USDC contract, confirmed against Circle's own docs:
   `0x036CbD53842c5426634e7929541eC2318f3dCF7e`), `ORPHO_X402_FACILITATOR_URL`
   (default `https://x402.org/facilitator`, free and public).
   Requirements carry the asset's EIP-712 domain (`extra.name`,
   `extra.version`), which the exact-EVM facilitators require. Base Sepolia
   USDC (`USDC`, `2`) and Base USDC (`USD Coin`, `2`) are built in; any other
   asset also needs `ORPHO_X402_ASSET_NAME` and `ORPHO_X402_ASSET_VERSION`, or
   the rail stays unarmed and the server logs `[x402] NOT ARMED` at boot.
4. Verify: hit `/api/anchor` past the free tier with no payment header,
   confirm the 402 body's `accepts[0].payTo` matches the address above;
   sign a real testnet authorization (the `x402` PyPI package's client
   does this) and confirm the receipt's `source` starts with `x402:`.
5. Mainnet, later, needs explicit founder approval:
   `ORPHO_X402_NETWORK=eip155:8453`, `ORPHO_X402_ASSET` = the mainnet USDC
   contract (`0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`), and a mainnet
   facilitator (Coinbase-hosted, needs a CDP API key — not yet wired into
   `server/x402.py`'s auth path; the module currently assumes an
   unauthenticated facilitator, which is correct for the public testnet
   one and will need a small addition for a keyed mainnet facilitator).
6. Flip the public copy in the same PR as arming — the homepage, pricing
   page and API docs should say agents can pay in USDC, matching how
   L402's own arming step (5) treats its public copy (L402 is retired; its
   copy now only says so).

## What is NOT built yet (say so; do not imply otherwise)

- A mainnet facilitator auth path (see step 5 above).
- Sanctions screening on payer addresses — testnet does not need it;
  mainnet needs a founder decision on whether the chosen facilitator does
  it or whether this module must.
- A demo wallet / client: this document and `server/x402.py` cover the
  SERVER accepting a payment, not an agent that signs one. The `x402`
  reference package (PyPI, extras `evm,httpx`) is the intended client for
  that half.
