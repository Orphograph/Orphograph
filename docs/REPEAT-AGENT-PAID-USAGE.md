# Repeat agent-paid usage: D4 default, per-run anchoring, bundling, pricing, milestones

Status: **PROPOSAL, no code.** Written 2026-11-26 (AST) against master
`194b2270707116bc7235b64ac7ae10f59cbd52fa` and the x402 release candidate (patch `0332b273`,
tree `d93fb268`, not edited here). Line numbers are at `194b227` unless marked "(candidate)".

Evidence tags: **[S]** sourced (file, page or command output read in this review), **[I]** inferred,
**[U]** unknown. Raw evidence is in `orphograph-review-2026-11-26/` (files cited by number, for
example `41-` is `41-bazaar-comparable-services.tsv`). No number below is a forecast. Where a
threshold is needed it is marked as a proposal for Francisco to set.

The goal this serves, in Francisco's words: constant, repeat, agent-paid usage (metered 1 cent USDC
on Base, standing orders, packs) rather than one-off sales.

Claims boundary for any copy derived from this document: a confirmed receipt shows only that
specific bytes existed by a verified Bitcoin block. It does not show authorship, approval,
accuracy or legal admissibility. A payment shows that a wallet authorized a USDC transfer; it is
not durable evidence of who requested an anchor. A pending or server-reported "confirmed" receipt
is not independent verification.

## 1. Where things stand (live, read-only, 2026-11-26 12:38-12:40 AST)

| Fact | Tag | Evidence |
|---|---|---|
| `GET /api/health` reports x402 armed on `eip155:8453`, `price_atomic` 10000 (1 cent). | [S] | `10-live-health-stats.txt` |
| `POST /api/anchor/paid` returns 404 on production: the candidate is not deployed. | [S] | `11-live-paid-route.txt` |
| 462 anchors in total: 342 free, 120 subscription/API, **0 pack, 0 x402**, 0 agent-labelled, 0 run anchors. 36 in the last 7 days, 0 in the last 24 hours. Last anchor 2026-11-24 18:48 UTC. | [S] | `10b-stats-full.json` |
| The CDP Bazaar catalog (88,751 resources) holds no Orphograph resource. | [S] | `12-cdp-search-summary.txt`, `12-cdp-search-orphograph.json` |
| Legacy `POST /api/anchor` already accepts x402 payment past the free tier (3 per 24 hours); the MCP client pays on a 402 when a wallet key and daily cap are set. | [S] | `server/app.py:3685-4030`; `mcp/orphograph_mcp.py` (candidate) `:94-97,655-766` |
| x402 is handled **only** in the single-anchor handler. `/api/anchor/batch` (`app.py:4500`) and `/api/anchor_folder` (`app.py:5904`) contain no x402 code in master or in the candidate; past the free tier the folder route answers 429 "Buy a Pack or sign in" (`app.py:5970-5980`). | [S] | grep of `x402` line numbers in `server/app.py` |
| Per-anchor price today: x402 1 cent; Writer Pack $5 for 25 (20 cents each); Pack of Two Hundred $20 for 200 (10 cents each); Standing Order $9/month. | [S] arithmetic from `README.md` and `web/pricing.html:46-52` | |
| Live MCP: the Registry and the latest GitHub release are 0.1.6; PyPI `orphograph-mcp` is 0.1.2; the candidate bumps to 0.1.7. | [S] | `20-live-distribution.txt`, `21b-registry-versions.txt` |

## 2. Milestones, kept separate

A launch is not one event. Each row needs its own evidence and its own approval. None of them is
done on the live service today.

| # | Milestone | Counts only when | Evidence that proves it | Status |
|---|---|---|---|---|
| M0 | Offline mock | Tests and demos pass against a fake facilitator on Base Sepolia (`eip155:84532`). | Candidate logs: `broad-tests.log` (459 passed), `sdk-python-tests.log` (72 passed), `paid-demo-*.json`; my rerun of the 76 new/changed tests (`14-new-tests-rerun.txt`). | **Done offline** [S]. Proves code paths, not money. |
| M1 | Live settlement | One real USDC transfer on Base mainnet settles through the facilitator for a call to the deployed route. | Transaction hash on Base, `PAYMENT-RESPONSE` header, ledger row with source `x402:...`, `/api/stats` `x402_anchors` above 0. | **Not done** (0 x402 anchors, route 404) [S]. |
| M2 | Receipt delivery | The paid call returns 200 with a receipt id, the receipt page loads, and a retry with the identical request returns the same receipt with no second charge. Bitcoin confirmation is a **later, separate** check. | HTTP transcript, `x402_replay: true` on retry, `.ots` files present. Then, when it lands, an independent `ots verify` against block headers. Pending or "confirmed" per the server does not count. | **Not done** [S]. |
| M3 | Bazaar listing | A Bazaar search returns the resource with the right price, network and metadata. | `GET` of the CDP discovery search showing the URL, plus the `EXTENSION-RESPONSES` diagnostics (finding D2 in the review). CDP says a validated endpoint is eligible for indexing after a successful settled payment, so M3 depends on M1 [S, `13-cdp-get-discovered.md`]. | **Not done**: 0 of 88,751 [S]. |
| M4 | First external buyer | A payer wallet that is not Orphograph's, Dot's, Francisco's or a test wallet pays for an anchor. | On-chain transfer to the pay-to address from a wallet not on an exclusion list kept in the repo. | **Not done** [S]. |
| M5 | Repeat external buyers | The same external wallet pays on more than one day. **Threshold is Francisco's to set**; a proposal for discussion is two or more distinct UTC days, then three or more such wallets. | On-chain history grouped by payer wallet, excluding the exclusion list and any wallet that only pays itself or a known wash pattern. | **Not done**; no threshold set [U]. |

Counting rules [I]: count from on-chain payers, not from the server's call counter (third-party
trackers say self-reported call counts inflate the picture; `40-https___x402intel.uk_reference_buyer-structure.txt`).
Publish the exclusion list. Do not describe M0 or M3-without-M1 as "launched".

## 3. D4: what the MCP client should do by default

Facts [S, candidate `mcp/orphograph_mcp.py:655-700`]:

- With no wallet configured, the client posts to `/api/anchor` and the user gets the free tier, then a
  plain error when the free tier is spent.
- With a wallet key and daily cap configured, the client posts to `/api/anchor`, uses the free tier
  first, and **pays on a 402** within its per-call and daily caps. So repeat paid usage by MCP users
  with a wallet already works on the legacy route.
- `ORPHO_X402_PAID_ONLY=1` sends the client to `/api/anchor/paid` instead. It refuses to run without
  a wallet, cannot be combined with `ORPHO_API_KEY`, and accepts public single hashes only.
- Bazaar-discovered buyers call the HTTP route directly with their own x402 client. The MCP default
  does not affect them [I].

Options:

| Option | What happens | For | Against |
|---|---|---|---|
| **A. Keep free-first, pay on 402 (today)** | MCP users with a wallet pay once the free tier is spent. | No broken installs; free users unchanged; paid usage already possible. | The free tier absorbs the first 3 anchors per 24 hours per IP, so a light user never pays. The paid route sees no MCP traffic. |
| **B. Make paid-only the default** | Every MCP install posts to `/api/anchor/paid`. | Every anchor is a paid anchor and a listed resource gets traffic. | Installs without a wallet fail by design (`x402_config` error), so this removes the free path for the people who have no wallet. It also forbids API-key users. It does not create wallets. [I] |
| **C. Explicit choice at setup, default A** | Setup asks "free first, then pay" or "always pay"; the mcpb manifest and docs expose it; no silent flip. | Keeps the default safe; gives agent fleets a clear switch; the choice is visible in config. | Needs setup copy and a manifest field; fleets must opt in. |
| **D. A, plus a clear message at the 402/429** | When the free tier is spent and no wallet is set, the error tells the agent exactly which two variables enable paying and what the cap is. | Cheapest way to convert "free limit reached" into a paying user. | Only helps users who read errors. |

Status in the 2026-11-28 complete branch [S]: the default is **unchanged (A)**. Option C is covered in
the docs only: `docs/X402_AGENT_PAYMENTS.md` ("Choosing the paid route from the MCP client") lists
the three settings and names `ORPHO_X402_PAID_ONLY=1` with a payer and cap as the setting for agent
fleets. No setup prompt or manifest field was added, and option D's error text was not changed,
because either would change `mcp/orphograph_mcp.py` or `mcp/manifest.json` and with them the
reviewed 0.1.7 mcpb digest (`cdd15834…`). Both stay open for the owner and the next mcpb build [U].

Recommendation [I]: **C with D**, default unchanged for 0.1.7. A default flip trades the free path
for paid traffic that needs a wallet nobody has yet, and the evidence (M1 not done, 0 x402 anchors)
says the route is unproven. Revisit B only after M1 and M2 pass. Owner: Francisco decides; Dot
implements if approved.

Separate gap, found in this review [S]: the natural recurring pattern, one anchor per run, goes
through `orphograph_anchor_run` and `/api/anchor_folder`, which has no x402 path. See section 4.

## 4. Per-run anchoring pattern

What agents do on a loop, and which routes can take x402 today:

| Pattern | Tool and route | Pays by x402 today? | Notes |
|---|---|---|---|
| One output per anchor | `orphograph_anchor_output` -> `/api/anchor` (single hash) | **Yes**, past the free tier | Simple; cost scales with outputs. |
| One anchor per run (steps `step-NNNNNN` under one root) | `orphograph_anchor_run` -> `/api/anchor_folder` (`mcp/orphograph_mcp.py:58-61,1353`) | **No** [S] | Folder route answers 429 past the free tier; no x402 code. Cost is one anchor per run, the cheapest pattern per step. |
| Batch of hashes | `/api/anchor/batch` (`app.py:4500`) | **No** [S] | No x402 code. |

Per-run pattern proposed for agent fleets [I]:

1. At run end, hash each step output locally (nothing leaves the machine but digests).
2. Build the run manifest, anchor once, store `receipt_id` with the run log.
3. When another agent receives an output, it calls `orphograph_verify_output(receipt_id, text)`,
   which trusts only the anchored hash and recomputes the manifest locally
   (`mcp/orphograph_mcp.py:63-66`).
4. Treat the receipt as "these bytes existed by block N" once an independent `ots verify` passes.
   Do not describe it as proof of who ran what.

Decision for Francisco, because it changes what can earn money:

- **Option P1, no server change:** document that a paid fleet anchors the run's root hash through the
  single-hash route (the root is already a SHA-256). Whether `orphograph_verify_output` and the
  receipt page treat a single-hash receipt as a run receipt is **[U]**; test before documenting.
- **Option P2, code change:** extend x402 to `/api/anchor_folder`. Larger change, touches the money
  path, and belongs with Dot's candidate review. It also needs its own M0-M2 evidence.

## 5. Packs and standing-order bundling

Arithmetic from the published prices [S]:

| Offer | Price | Per anchor |
|---|---|---|
| x402 | 1 cent | 1 cent |
| Pack of Two Hundred | $20 | 10 cents |
| Writer Pack | $5 for 25 | 20 cents |
| Standing Order | $9 per month | 1 cent equals 900 anchors a month, so above 900 a month the subscription is cheaper per anchor [I, arithmetic; any rate limit on subscriptions is **[U]**] |

Observations:

- At current prices packs cost **10 to 20 times** the x402 per-anchor price, so an agent with a
  wallet has no price reason to buy one. Pack anchors to date: 0 of 462 [S].
- Subscriptions account for 120 of 462 anchors [S]; who they are is **[U]** (the stats code reads
  only counts, `server/stats.py:120-190`).
- A Standing Order needs a human with a card or an API key; it is recurring revenue but not
  autonomous agent payment [I].

Proposal [I], no new numbers:

1. Do **not** market packs to agents at current prices.
2. Position x402 as the agent default and the Standing Order as the heavy-user plan; state the
   900-a-month crossover on the pricing page only after Francisco confirms the subscription has no
   hidden limit.
3. If a prepaid bundle for agents is wanted, its per-anchor price has to be at or below 1 cent to
   make sense; choose the number after M1 and M2, using real facilitator and calendar costs, which
   are **[U]** today.

## 6. Pricing against the Bazaar comparables

Data: `41-bazaar-comparable-services.tsv` (35 rows found by search, columns: URL, price in cents,
calls in 30 days, payers in 30 days, description) and `31-cdp-sample-stats.txt`. The rows come from
my searches, not a census. Calls and payers are CDP's own counters.

Of the 35 rows, 24 are timestamp, notarize or anchor services by my filter (I dropped chain-data
lookups, verify-only and media-inspection endpoints; the filter is a judgment) [I].

| Measure over those 24 | Value | Tag |
|---|---|---|
| Price, cents: minimum / median / maximum | 0.1 / 1.0 / 100 | [S] computed |
| Priced below 1 cent / at 1 cent / above 1 cent | 11 / 3 / 10 | [S] computed |
| Resources with 2 or more payers in 30 days | 8 of 24; the other 16 have exactly 1 | [S] computed |
| Resources with 5 or more payers | 3: `notary.forgemesh.io/api/notarize` (0.5 cents, 58 calls, 10 payers), its `/batch` (0.5, 10, 6), `timestamp.kopachelli.workers.dev` (0.3, 7, 5) | [S] |
| Bitcoin/OpenTimestamps-specific rows | `stampthisfile.com` 5 cents, `format.halowerk.com/v1/ots-stamp` 0.5, `daten.halowerk.com/v1/git-commit-stamp` 0.4, each 1 call and 1 payer | [S] |

Reading [I]:

- 1 cent is the **median** of the category, not a discount. Five of the seven services with 2 or more
  payers at or under 1 cent charge **0.5 cents or less**.
- The only service with real repeat use is an AI-output notarizer that returns a signed Ed25519
  attestation, not a Bitcoin proof. That is the closest demand signal for `orphograph_anchor_output`
  and the clearest differentiator Orphograph has: standard `.ots` proofs that anyone can check
  without Orphograph. Whether buyers value that over price is **[U]**.
- The three Bitcoin-anchoring rows, at 0.4 to 5 cents, each show one call from one payer in 30 days.
  So this narrow category has had almost no organic demand at any price tested [I].
- Wider market, third-party and self-described [S]: `agentic.market` via AgentFi.News shows 40,948
  buyer wallets and 14,450 seller wallets in 30 days; x402stats lists 91 "organic" sellers of 14,142
  with any revenue (its own heuristic); x402intel says over 17,000 distinct on-chain buyers on Base
  in 30 days, 29.1% recurring (`40-*.txt`). In the first 6,000 resources the CDP list endpoint
  returned (not a random sample): 437 have 10 or more payers, 2,313 have exactly 1, and the median
  calls per payer among the 437 is 3.2 (`31-cdp-sample-stats.txt`).
- What the market shows is that recurring buyers exist on x402. It does not show that any of them
  want timestamping.

Not claimed: any revenue, margin or conversion figure. Facilitator cost, calendar cost and the
share of Bazaar listings that convert are **[U]**.

## 7. What to measure, and what already exists

Exists today [S]: `x402_anchors`, `agent_label_anchors` (label begins `agent-`), `run_anchors`
(folder anchors whose paths are all `step-NNNNNN`) in `/api/stats` (`server/stats.py:130-205`); a
`free_limit_reached` demand event on the single, batch and folder routes (`server/app.py:4067-4076`,
`5972-5975`); the ledger row `source` field.

Missing [I]:

1. A count of x402 challenges issued, by route, and how many were never paid. This is the funnel
   between "wanted to pay" and "paid". **[U]** whether it is logged anywhere today.
2. Settlement outcomes, including `settlement_pending` (finding D1), so a paid-but-undelivered call
   is visible.
3. Distinct external payer wallets per day, from the chain, with the exclusion list from section 2.
4. Which route and client each paid call used (MCP, SDK, raw HTTP).

These are spec items, not code in this patch, and they overlap Dot's candidate work.

## 8. Next actions, with approvals

| Action | Owner | Needs approval from |
|---|---|---|
| Decide D4: C with D recommended, default unchanged for 0.1.7. | Francisco | Francisco |
| Decide whether per-run anchoring must be payable by x402 (P1 test or P2 code). | Francisco, Dot | Francisco |
| Deploy the candidate (MCP default and route are inert until then). | Dot | Francisco, explicit |
| One live paid mainnet call (M1, M2, then M3): who pays, from which wallet, which cap. | Francisco | Francisco, explicit |
| Set the M5 threshold and publish the exclusion list. | Francisco | Francisco |
| Any pricing or pack change; any pricing-page copy about the 900-a-month crossover. | Francisco | Francisco |
| Publish MCP 0.1.7 to PyPI and the Registry (separate tracks: PyPI is 0.1.2, Registry is 0.1.6). | Dot | Francisco, explicit |

Nothing in this document was executed against production: no push, post, payment or anchor.
