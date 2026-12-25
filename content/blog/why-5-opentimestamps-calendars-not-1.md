---
title: Why Orphograph uses five OpenTimestamps calendar servers instead of one
slug: why-5-opentimestamps-calendars-not-1
date: 2026-05-17
updated: 2026-12-24
canonical: https://orphograph.com/blog/why-5-opentimestamps-calendars-not-1/
author: Orphograph
summary: Five configured submission addresses normally reach four upstream calendars in three operator groups. Proof availability and Bitcoin confirmation are not guaranteed.
description: Five configured submission addresses normally reach four upstream calendars in three operator groups. Proof availability and Bitcoin confirmation are not guaranteed.
tags: [opentimestamps, redundancy, infrastructure, reliability]
---

# Why Orphograph uses five OpenTimestamps calendar servers instead of one

Orphograph attempts to submit a file's locally calculated SHA-256 digest to five configured submission addresses. Those addresses normally reach four upstream calendars in three operator groups. A particular receipt can contain fewer proof files, including none if no submission is accepted. This is redundancy in submission routes, not a guarantee of five proofs or a Bitcoin confirmation.

## What a calendar server does

A calendar receives submitted digests, batches them into a Merkle tree, and arranges for a commitment to reach Bitcoin. A pending OpenTimestamps proof can later be upgraded with the information linking its digest to a Bitcoin block. The calendar does not receive the original file in this workflow. A pending proof may never upgrade.

## Why use more than one route?

A temporary outage can prevent a calendar from accepting a submission. If an operator becomes unavailable before a proof is upgraded, the information needed to complete that proof may no longer be obtainable. Another successful route can help, but an outage or interruption can affect more than one route.

The five configured addresses are `a.pool`, `b.pool`, `alice.btc.calendar`, `finney.calendar.eternitywall.com` and `btc.calendar.catallaxy.com`. The pools normally forward to alice and bob respectively. The `a.pool` and alice addresses normally reach the same upstream, and alice and bob share an operator group. The pending attestation in each proof is the evidence of which upstream it names; configuration is not proof of the route actually reached.

## Redundancy does not establish reliability odds

Different operators can reduce reliance on a single submission path. They can still have shared failure modes, including infrastructure dependencies or disruption before upgrade. Losing all remaining upgrade routes over time need not involve a single simultaneous outage. The number of addresses or operators does not establish their future availability, failure probabilities, statistical independence, or the number of distinct Bitcoin transactions. We do not have a measured joint failure rate to quote here.

## Check the proof files you actually received

A receipt archive may include `a.ots`, `b.ots`, `alice.ots`, `finney.ots` and `btc.ots`; inspect the files actually present. Use `ots info` to inspect a proof and a compatible OpenTimestamps verifier to check it against independently validated Bitcoin chain data. For example, if you have `alice.ots` and the exact original file:

```bash
ots verify -f my_photo.jpg alice.ots
```

A matching file digest or a pending calendar attestation is not Bitcoin confirmation. An invalid proof must not be accepted merely because another operator supplied it. One valid, independently verified upgraded proof can establish that the matching bytes existed by the referenced Bitcoin block. Additional verified proofs may provide additional paths, but repeated filenames or upstreams do not establish distinct transactions.

## Keep a completed proof

Save the exact original file and an upgraded proof. With those bytes, a compatible verifier and independently validated Bitcoin chain data, verification does not require the original calendar or Orphograph to remain online. An unupgraded proof is different: it can still depend on obtaining missing upgrade information. No provider can guarantee that all future verification dependencies will remain available.

## The trade-off

Attempting five submissions entails more calls and can add proof bytes when submissions succeed. The engineering aim is to offer redundant opportunities for a proof to upgrade instead of relying solely on one route. Verify the outcome for the particular receipt rather than inferring confirmation or durability from the configured count.

*Corrected 2026-09-18: the earlier post conflated addresses, calendars and transactions. Revised 2026-12-24: distinguish attempted submissions from received proofs, remove unsupported reliability estimates, and clarify the independent verification boundary. The post address is unchanged.*

---

*Orphograph is a Bitcoin file-timestamping service. Three free
anchors every 24 hours, $5 for a 25-anchor pack, $9/mo for
unlimited. Inspect the proof files actually present. Independently verify an upgraded proof against validated Bitcoin chain data.*
