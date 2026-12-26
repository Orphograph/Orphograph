# Agent delivery evidence: keep payment, delivery and timestamp separate

Design decision, December 4, 2026. This document adds acceptance criteria, not an API or a claim of deployed behavior. It extends the existing Acceptor, Reconciler and receipt work (P4-02, P4-08, P4-10 and P7-12). It does not authorize custody, a transfer, escrow release, production logging of payloads, or an additional payment rail.

## Why this is worth building

[BlackRock's Smart Contract Blockchains paper](https://www.blackrock.com/us/individual/literature/whitepaper/smart-contract-blockchains.pdf), Fig. 2, illustrates a conditional USDC release after the customer confirms delivery. The ledger enforces the release rule; it does not decide whether an off-chain dataset is the one ordered or fit for purpose. **Give the authorized buyer evidence to make that decision; do not make the decision or move money on its behalf.** Fig. 3 and the network trust/performance discussion also argue against treating an observed transaction, stronger finality and a separate evidence timestamp as interchangeable. Fig. 7 supplies market context, not demand evidence for Orphograph.

Orphograph already has portable file/Merkle receipts, off-chain hashing and selective disclosure, a Bitcoin anchor through OpenTimestamps, and a direct x402 route that can offer Base USDC and, when configured, XRPL RLUSD. Base payment has been observed; do not infer XRPL settlement from a quote or listing. These components do not yet prove joined settlement, delivery and buyer acceptance for a third-party job. A supplier-signed manifest and free OpenTimestamps remain valid alternatives when the buyer only needs a timestamp.

## Contract for the next private integration rehearsal

Keep the order ID and attempt ID opaque and private. The buyer pins the expected order, revision, amount, asset, network, recipient, root or file hash, and acceptance policy before comparing evidence. Use the existing receipt engine, proof formats, and published price quote. Do not put order data, fund details, catalog names, private file paths, or receipts on a public chain. Commit only an approved fingerprint later. Use integer Base atomic units and exact XRPL decimal strings, never floating-point amounts.

<table>
<thead><tr><th>Independent record</th><th>Expected evidence</th><th>What it does not prove</th></tr></thead>
<tbody>
<tr><td>Payment</td><td>Rail, chain ID, verifier/evidence source, expected asset contract or currency plus issuer, recipient, actual delivered amount, transaction and event identity, finality observation</td><td>That any bytes were delivered or accepted</td></tr>
<tr><td>Delivery</td><td>Exact committed bytes or permitted Merkle inclusion, order and attempt binding, durable receipt/delivery linkage, separate buyer acknowledgment if present</td><td>Settlement, content quality, or terms acceptance merely because a receipt exists</td></tr>
<tr><td>Timestamp</td><td>Calendar acceptance, independently checked Bitcoin block evidence when available, with explicit pending, reported and verified states</td><td>Authorship, ownership, legal rights, accuracy, or payment</td></tr>
</tbody>
</table>

Below the buyer's Base threshold record the observed stage, not a generic “final.” On XRPL require a validated successful transaction and compare actual delivered amount, issuer, currency and destination to the quote; bind the invoice when required by the route. Use [Base's finality tiers](https://docs.base.org/specifications/transactions/transaction-finality) and [XRPL's delivered amount guidance](https://xrpl.org/docs/concepts/payment-types/partial-payments). A state that was not checked must stay unknown. Acceptor produces an advisory match or discrepancy. Reconciler keeps the seller's durable delivery separate from buyer acknowledgment; it never releases or refunds funds. A later customer or marketplace may apply its own approval policy outside these tools.

## Gates before an external trial

1. Rehearse a synthetic buyer purchasing a dataset from a supplier. Compare the same requirements against a supplier-signed manifest plus free OpenTimestamps. Time integration, ordinary verification, and recovery separately.
2. Require the correct advisory outcome on a normal handoff and on controls for a wrong file or attempt, wrong destination or asset identity, unvalidated or insufficient delivery, duplicate settlement reference, a verified payment with no receipt, and a receipt without buyer acknowledgment. A pending Bitcoin proof cannot pass a policy that requires independent confirmation.
3. Lose the initial response after durable delivery, restart the seller, recover the receipt linked to the original attempt without a second payment, and record time to reconcile. Keep ambiguous/no evidence cases visible rather than resolving them by assumption. A later receipt GET with the same receipt ID and digest is not evidence of the original response bytes or buyer possession. Preserve buyer-held original response bytes separately when available; a retry marked `x402_replay: true` is a separately dated recovery response, not the first delivery. Do not retain payment authorization secrets as delivery evidence. Publish no private fixture evidence.
4. Only after separately authorized participation, use the existing 30-day issuer-neutral test: up to three unrelated buyers with two scheduled supplier jobs, at most $25 cash and six founder hours. Observe who introduced the evidence rule, who chose the issuer, matched outside paid delivery, exception-handling time, and use on the next eligible job. Distinguish no next job from switching or skipping. Count neither owner tests nor returned or duplicate transactions as outside demand. Expand only if the next eligible job shows repeat outside paid delivery and the observed support burden fits positive contribution; otherwise retain the free interoperable workflow and defer additional chain adapters and issuance products.

No token, bridge, automatic escrow, new signing primitive, or tokenized-asset ownership service is needed for this test. Receipt-format and signing changes remain under the separate [crypto-agility design](RECEIPT-CRYPTO-AGILITY.md).
