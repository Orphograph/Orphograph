---
title: OpenTimestamps for non-developers — a 10-minute walkthrough
slug: opentimestamps-for-non-developers
date: 2026-05-13
updated: 2026-12-14
author: Orphograph
summary: How OpenTimestamps batches file digests, what pending means, and what you need to verify a Bitcoin timestamp.
tags: [opentimestamps, bitcoin, non-developers, photographers]
---

# OpenTimestamps for non-developers — a 10-minute walkthrough

## What OpenTimestamps records

OpenTimestamps creates a proof for a file digest, not a copy of the file. Compatible clients hash the original bytes. SHA-256 produces a fixed-length digest, but the client still has to read every byte. Hashing a larger file generally takes longer.

## Why batching helps

Calendars can combine many commitments into a Merkle tree and commit its root in a Bitcoin transaction. A proof links one digest into that shared commitment. The shared transaction still has a fee; the batching design does not require a separate on-chain transaction for every file.

## Pending and confirmed are different

A calendar can accept your commitment before there is a Bitcoin attestation. The first .ots file can be pending. A pending proof may never upgrade. There is no guaranteed confirmation time. Several calendars improve redundancy without guaranteeing an upgrade.

## How to verify

Keep the exact original file and a usable upgraded .ots proof. Independent Bitcoin verification needs compatible software and independently validated Bitcoin chain data. A local check of the digest or proof structure alone cannot confirm Bitcoin inclusion. A reorganization or unavailable evidence can also change what you can verify.

## What a successful check means

You have evidence that a commitment matching those bytes was included by the attested block. The proof does not establish who created the file, its exact creation time, whether it is accurate, or whether an AI model used it.

## Using Orphograph

For the basic file workflow, the browser sends a digest rather than uploading the file itself. Save the exact file and your proof separately. For instructions and the requirements for independent verification, see the verification guide.

[Open the verification guide](/docs/verify).
