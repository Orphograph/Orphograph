# x402 on the XRP Ledger (RLUSD via t54): optional second accept

**Status: built and OFF.** Merging this changes nothing live. The paid route
offers XRPL only when `ORPHO_X402_XRPL=1` is set, the Base rail is already
armed, and the XRPL config below is clean. Turning it on is the owner's
decision, and so is any mainnet use.

## What it does

When armed, the 402 from `POST /api/anchor/paid` lists a second entry in
`accepts`, beside USDC on Base:

| Field | Value |
|---|---|
| `scheme` | `exact` |
| `network` | `xrpl:0` (mainnet) or `xrpl:1` (testnet) |
| `asset` | `524C555344000000000000000000000000000000` (RLUSD) |
| `amount` | the Base price as an RLUSD value: 1 cent is `"0.01"` |
| `payTo` | `ORPHO_X402_XRPL_ADDRESS`, default the owner's public Xaman address `rBKkVieQUNtDff7andppiFBuTvVKKnpWTQ` |
| `maxTimeoutSeconds` | 600 |
| `extra.invoiceId` | a fresh invoice per challenge (UUID-shaped, HMAC-bound, 15-minute window) |
| `extra.issuer` | `rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De` (Ripple's mainnet RLUSD issuer) |
| `extra.sourceTag` | `804681468` (t54's hosted tag, so the XRPL AI Hub can attribute volume) |
| `extra.areFeesSponsored` | `false` (the payer pays the XRPL fee) |

The buyer signs a standard XRPL `Payment` locally, with `InvoiceID` set to
SHA-256 of the invoiceId, and retries with `PAYMENT-SIGNATURE`
`{x402Version: 2, accepted, payload: {signedTxBlob}}`. The server relays
`/verify` and `/settle` to t54's facilitator
(`https://xrpl-facilitator-mainnet.t54.ai`, or the testnet one for `xrpl:1`).
XRPL payloads never go to CDP, and Base payloads never go to t54. The relay
timeout is 90 s because t54's settle waits up to 60 s for ledger validation.
The rest is the Base rail's path: settle before anchor, held and delivered
ledgers, replay rules, and `settlement_pending` handling (503 plus
Retry-After, then the identical resubmission resends settle).

Single use: the payment identifier is `xrpl-invoice:<invoiceId>`, so one
invoice buys one anchor, and a second blob for a paid invoice is refused
(401). Invoices are stateless. An unpaid challenge writes nothing to disk.
An invoiceId the server did not mint is refused with 400 before any
facilitator call. A fresh payment on an expired invoice gets a new 402. A
held or pending payment is still redeemable after its window.

XRPL is offered on the paid route only. An XRPL payment sent to
`/api/anchor` gets a 400. Settlements on XRPL are not booked in Stripe
(`ORPHO_X402_STRIPE_RECORD` covers Base USDC only).

## Configuration (all values are public; none is a secret)

| Env var | Default | Meaning |
|---|---|---|
| `ORPHO_X402_XRPL` | unset (off) | `1` offers the XRPL accept. Anything else means off |
| `ORPHO_X402_XRPL_NETWORK` | `xrpl:0` | `xrpl:0` mainnet or `xrpl:1` testnet |
| `ORPHO_X402_XRPL_ADDRESS` | `rBKkVieQUNtDff7andppiFBuTvVKKnpWTQ` | Receiving classic address. It needs an RLUSD trust line |
| `ORPHO_X402_XRPL_ASSET` | RLUSD code | 40-hex issued-currency code. v1 refuses native XRP |
| `ORPHO_X402_XRPL_ISSUER` | `rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De` | On mainnet with the RLUSD code, it must be Ripple's issuer |
| `ORPHO_X402_XRPL_FACILITATOR_URL` | t54 hosted, by network | Must be https, not CDP, and not a testnet host for mainnet (or the reverse) |

`/api/health` reports `x402_xrpl`: enabled, armed, network, facilitator host
and a count of config problems. To see the reasons on the machine, run
`python3 -c "import x402_xrpl; print(x402_xrpl.config_problems())"` from
`server/`. The top-level `xrpl` key is the separate RLUSD pack checkout.

## Turning it on (owner-approved steps, in order)

1. Base paid route deployed, its 402 confirmed live, and finding D1's fix
   deployed with it.
2. Testnet first: set `ORPHO_X402_XRPL=1`, `ORPHO_X402_XRPL_NETWORK=xrpl:1`, a
   testnet receiving address, a testnet issuer, and pay one invoice from a
   testnet wallet. Check the receipt and the transaction.
3. Mainnet: top up the receiving address's XRP reserve, then make one 1-cent
   RLUSD payment from a wallet the owner controls.
4. Only then list the route on the XRPL AI Hub (https://xrpl-ai.org/join/service)
   and serve `/.well-known/x402`. Neither is part of this change.

Custody: receive-only. The server holds no seed and signs nothing. Refunds
stay manual from the owner's wallet.

## Not in v1

Native XRP pricing, `ticketSequence`-only policy, `batch-settlement` / Check
sessions (t54 still lists them as an internal beta), `upto`, x402 Secure,
and any use of XRPL as a receipt anchor. Receipts are anchored to Bitcoin.
