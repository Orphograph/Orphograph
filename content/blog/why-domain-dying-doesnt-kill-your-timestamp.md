---
title: Why your domain dying shouldn't kill your timestamp receipt
slug: why-domain-dying-doesnt-kill-your-timestamp
date: 2026-05-14
updated: 2026-12-14
author: Orphograph
summary: What to save for independent timestamp verification, and why a pending proof can still fail to upgrade.
tags: [opentimestamps, durability, photographers]
---

# Why your domain dying shouldn't kill your timestamp receipt

A completed OpenTimestamps proof can be checked independently of Orphograph if you keep the required files and can validate the Bitcoin chain data it relies on.

## Save these files

1. **The original file, unchanged.** An edit changes its digest.
2. **The receipt JSON.** It records the digest and details of your request. It is not a substitute for an upgraded Bitcoin proof.
3. **The upgraded `.ots` proof for that file.** Keep it separately from the pending copy. If you have several proof files, keep them and track which ones independently verify.

Keep a backup you can restore. If your proof files are in an archive, extract them before verification.

## Check the proof before you need it

A pending proof may never upgrade. A file match, calendar acceptance or status displayed by Orphograph is not independent Bitcoin confirmation.

Follow the [verification guide](/docs/verify) with the exact file, a usable upgraded proof, compatible OpenTimestamps software and independently validated Bitcoin chain data. A successful check shows that a commitment matching those bytes was included in the chain by the attested block. It does not establish authorship, ownership or the exact time the file was created.

## What can still fail

- If Orphograph goes offline, hosted verification and downloads may disappear. Saved files can still be checked with compatible software and independently validated chain data.
- If calendars become unavailable before upgrade, the pending proof may never upgrade. An already upgraded proof does not need the calendar for verification.
- If any required evidence is missing, or the referenced block is not on the chain you independently validate, do not claim independent verification. Prior confirmation does not guarantee against a reorganization.

Portable proof lets you verify without the issuer when the required evidence is available. It does not guarantee that the evidence or the service will always be available.
