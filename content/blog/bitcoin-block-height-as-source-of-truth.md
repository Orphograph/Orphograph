---
title: What a Bitcoin block height tells you about a timestamp
slug: bitcoin-block-height-as-source-of-truth
date: 2026-05-17
updated: 2026-12-14
canonical: https://orphograph.com/blog/bitcoin-block-height-as-source-of-truth/
author: Orphograph
summary: A block height is a lookup reference. Verification needs the matching file, an upgraded OpenTimestamps proof and independently validated Bitcoin chain data.
description: What a Bitcoin block height can tell you, how to check an OpenTimestamps proof, and what a pending receipt does not prove.
tags: [bitcoin, proof-of-existence, timestamps, security]
---

# What a Bitcoin block height tells you about a timestamp

A block height tells you where to look in the Bitcoin chain. It does not prove anything about your file on its own. To verify a Bitcoin timestamp, you need the exact file, an upgraded OpenTimestamps proof linking its digest to a block, and independently validated Bitcoin chain data.

## From a file digest to a block

An OpenTimestamps proof records the operations that link a file digest to a commitment in Bitcoin. An upgraded proof includes a Bitcoin attestation. The attestation identifies a block height, and the proof operations must reproduce the Merkle root in the corresponding block header. A height copied into a receipt, or a matching file digest by itself, is not a Bitcoin verification.

A calendar can accept a digest before it has been committed to a Bitcoin block. That proof is pending. It can take time to upgrade, and it may never upgrade. A receipt with no upgraded proof cannot establish a Bitcoin timestamp.

## What confirmations change

A Bitcoin node identifies the active chain from the valid chain with the most accumulated proof of work. A chain reorganization can replace a block. More confirmations generally reduce that risk, but no fixed number makes a block immutable and block arrivals are not on a fixed schedule.

The block header contains a miner-set time subject to network rules. That is not a precise clock reading for the file or the moment it was created.

## How to check a receipt

1. Keep the original bytes and the upgraded proof. Check that the digest in the proof matches the file you actually received.
2. Use an OpenTimestamps client to verify the proof against a synced Bitcoin node you trust or independently validated Bitcoin chain data.
3. Confirm that the proof links the matching digest to a block in the active chain. If the proof is pending, missing or cannot be checked against the chain, do not report Bitcoin confirmation.

A valid match is evidence that those exact bytes already existed by the time of the verified commitment. It does not establish who created the file, when they created it, who owns it, or whether its contents are true. Keep the bytes and proof together so the check does not depend on a receipt page remaining available.

See [OpenTimestamps](https://opentimestamps.org/) for the proof format and client, and [Bitcoin Core's chain status documentation](https://bitcoincore.org/en/doc/29.0.0/rpc/blockchain/getblockchaininfo/) for what a node reports.
