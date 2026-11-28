# x402 on the XRP Ledger (RLUSD via t54): optional second accept

**Status: ON BY DEFAULT on `xrpl:0` (mainnet), by the owner's decision of
2026-11-28.** Once this is deployed, the paid route offers XRPL whenever the
Base rail is armed and the XRPL config below is clean. The kill switch is
`ORPHO_X402_XRPL=0` (or `false`, `off`, `no`) as a Fly secret or env var. It
turns the accept off on the next restart, with no code change.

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
| `ORPHO_X402_XRPL` | unset (on) | Kill switch: `0`, `false`, `off` or `no` turns the accept off. Anything else, or unset, means on |
| `ORPHO_X402_XRPL_NETWORK` | `xrpl:0` | `xrpl:0` mainnet or `xrpl:1` testnet |
| `ORPHO_X402_XRPL_ADDRESS` | `rBKkVieQUNtDff7andppiFBuTvVKKnpWTQ` | Receiving classic address. It needs an RLUSD trust line |
| `ORPHO_X402_XRPL_ASSET` | RLUSD code | 40-hex issued-currency code. v1 refuses native XRP |
| `ORPHO_X402_XRPL_ISSUER` | `rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De` | On mainnet with the RLUSD code, it must be Ripple's issuer |
| `ORPHO_X402_XRPL_FACILITATOR_URL` | t54 hosted, by network | Must be https, not CDP, and not a testnet host for mainnet (or the reverse) |

`/api/health` reports `x402_xrpl`: enabled, armed, network, facilitator host
and a count of config problems. To see the reasons on the machine, run
`python3 -c "import x402_xrpl; print(x402_xrpl.config_problems())"` from
`server/`. The top-level `xrpl` key is the separate RLUSD pack checkout.

## Going live (the owner approves the deploy)

1. The accept ships on. It goes live together with the Base paid route when
   the owner approves the merge and deploy. D1's pending handling covers it:
   t54's settle can wait up to 60 s, the relay timeout is 90 s, and a
   `settlement_pending` answer is a 503 with Retry-After, never a request for a
   new payment.
2. Receiving-address reserve: `rBKkVieQUNtDff7andppiFBuTvVKKnpWTQ` has an
   RLUSD trust line but only about 1.8 XRP, so its reserve is tight. At the
   current 1 XRP base reserve plus 0.2 XRP per owned object, about 1.2 XRP is
   locked and roughly 0.6 XRP is spendable. Receiving RLUSD costs the receiver
   no XRP. Outgoing transactions, such as refunds, burn fees and must keep the
   balance above the reserve. Top it up before adding objects or doing refunds.
3. After deploy, make one 1-cent RLUSD payment from a wallet the owner
   controls, and check the receipt and the transaction.
4. If anything is wrong, set `ORPHO_X402_XRPL=0` and restart.
5. Only then list the route on the XRPL AI Hub (https://xrpl-ai.org/join/service)
   and serve `/.well-known/x402`. Neither is part of this change.

Custody: receive-only. The server holds no seed and signs nothing. Refunds
stay manual from the owner's wallet.

## Not in v1

Native XRP pricing, `ticketSequence`-only policy, `batch-settlement` / Check
sessions (t54 still lists them as an internal beta), `upto`, x402 Secure,
and any use of XRPL as a receipt anchor. Receipts are anchored to Bitcoin.
