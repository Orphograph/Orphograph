# Receipt crypto-agility: algorithm identifiers, a second digest inside the anchor, and renewal

Status: **SPEC ONLY.** No code changes in this document's patch. Written 2026-11-26 (AST) against
`194b2270707116bc7235b64ac7ae10f59cbd52fa` (master). Every `file:line` below is at that commit;
the x402 release candidate (tree `d93fb268`) touches `server/verify_cli.py`, `server/app.py` and
`mcp/orphograph_mcp.py`, so those line numbers will shift after it merges.

Evidence tags: **[S]** sourced (a page or file read in this review), **[I]** inferred,
**[U]** unknown or not verified. Sources are in section 2 and in the research notes
(`orphograph-crypto-agility-2026-11-26/NOTES.md`, `SOURCES.tsv`).

This document extends, and does not replace, `docs/DESIGN_RENEWAL_PATH.md` (renewal, digest-set,
trigger policy) and `docs/QUANTUM_EXPOSURE_AUDIT.md` (primitive inventory, SLH-DSA co-signature
design). Where they already decide something, this spec cites them and adds only what is missing.
Note that the line references inside `DESIGN_RENEWAL_PATH.md` (for example `engine.py:382-451`,
`upgrade_worker.py:252-287`) predate later edits and are stale; use the references below.

## 0. Claims boundary (applies to every sentence in this spec and to any copy derived from it)

- A confirmed receipt shows only that specific bytes existed by a verified Bitcoin block. It does
  not show authorship, approval, reading, accuracy, model execution or legal admissibility.
- A receipt that is pending, or that a server merely *reports* as confirmed, is not independently
  verified. Independent verification is the `.ots` proof checked against Bitcoin block headers.
- Nothing here is "quantum-proof", "quantum-safe" or "future-proof". The anchored claim rests on
  SHA-256, a Merkle tree and proof-of-work. The optional layers (signatures, payment signature,
  TLS) rest on elliptic curves and are a separate track.
- A second digest inside the anchored bytes defends against a **collision or chosen-prefix** break
  of SHA-256. It does **not** defend against a SHA-256 **second-preimage** break, because the
  outer commitment, the OpenTimestamps ops and Bitcoin are all SHA-256
  (`docs/DESIGN_RENEWAL_PATH.md` section 3.1).
- Renewal preserves evidence only if it runs **before** the algorithm weakens (RFC 4998 section 7).
  A renewal that runs after a break attests nothing.

## 1. Problem statement in four lines

1. Today `sha512_hex` is client-supplied, stored in `receipt.json`, and not anchored
   (`server/engine.py:520-551,636`; `server/app.py:4086,4120-4121`; privacy table in `README.md`).
   The site copy implied more until the companion copy patch.
2. The receipt has **no schema version and no hash-algorithm identifier**; the algorithm is implied
   by `hash_hex` being 64 hex characters.
3. The only algorithm registry-like checks that exist are `merkle.ALGORITHM`/`VERSION` and the
   manifest signature `alg`/`curve` pair, each a single hard-coded value.
4. Signed or hashed objects carry **no domain-separation tag**, and two different JSON
   canonicalizations are in use.

## 2. Sourced facts that drive the design

| # | Fact | Tag | Source |
|---|---|---|---|
| F1 | No credible break of RSA, elliptic curves, ML-KEM or SLH-DSA at standard parameters was found as of 2026-11-26. Absence of evidence in one review is not proof. | [I] | NOTES.md sections 1-2 |
| F2 | Resource estimates for quantum attacks fell sharply: RSA-2048 under 1M noisy qubits (Gidney, arXiv:2505.15917); secp256k1 about 1,200-1,450 logical qubits, under 500k physical (Google et al., arXiv:2603.28846, with a patched proof-system bug found by Trail of Bits); neutral-atom Shor with about 10,000 atomic qubits as a minimum threshold, P-256 about 26,000 qubits and days (arXiv:2603.28627). These are estimates, not machines. | [S] | https://arxiv.org/abs/2505.15917 https://arxiv.org/abs/2603.28846 https://arxiv.org/abs/2603.28627 https://blog.trailofbits.com/2026/04/17/we-beat-googles-zero-knowledge-proof-of-quantum-cryptanalysis/ |
| F3 | Headline lattice breaks did not hold: Chen's 2024 LWE algorithm was retracted by its author; Luo's 2026 ML-KEM attack is reported refuted by Apon and Espitau (second-hand). The Hou-Jiang ring-structure result is real but limited to sparse-secret Ring-LWE parameters used in FHE. | [S] Chen; [S-secondary] Luo; [S via search snippet only] Hou-Jiang | https://www.chenyilei.net/outputs.html https://arxiv.org/abs/2605.17412 https://postquantum.com/security-pqc/luo-ml-kem-quantum-attack-analysis/ |
| F4 | NIST IR 8547 went final on 2026-10-27: ECDSA, EdDSA and RSA deprecated after 2030 and disallowed after 2035. The IR is informative; binding dates for US federal agencies come from EO 14412 and OMB M-26-15. | [S] | https://csrc.nist.gov/pubs/ir/8547/final |
| F5 | NIST IR 8547 says existing hash functions (FIPS 180, FIPS 202) are significantly less vulnerable to quantum attack; SHA-256 is its listed Category 2 example for collision search. | [S] | NOTES.md section 3, `fetched/nistir8547.txt` |
| F6 | FIPS 203, 204 and 205 are published (2024-08-13). FIPS 206 (FN-DSA) has no published draft; FIPS 207 (HQC) has none either. | [S] | https://csrc.nist.gov/Projects/Post-Quantum-Cryptography/Post-Quantum-Cryptography-Standardization |
| F7 | RFC 9980 (post-quantum OpenPGP) was published June 2026: ML-DSA-65+Ed25519 and ML-KEM-768+X25519 composites, SLH-DSA standalone. GnuPG 2.4.7 does not implement it. | [S] | https://www.rfc-editor.org/rfc/rfc9980.txt https://gnupg.org/news.html |
| F8 | Reduced-round SHA-256 results exist in 2026 (preimages to 19-20 of 64 steps, arXiv:2611.00512, single author). No practical break of full SHA-256 was found. | [S] result; [I] conclusion | https://arxiv.org/abs/2611.00512 |
| F9 | Grover does not meaningfully threaten Bitcoin mining; Shor on signatures is the exposure. BIP-360 and BIP-361 are drafts with no activation plan. | [S] | https://arxiv.org/abs/1710.10377 https://arxiv.org/abs/2606.14484 https://github.com/bitcoin/bips/blob/master/bip-0361.mediawiki |
| F10 | OpenTimestamps defines four hash ops (SHA-1, RIPEMD-160, SHA-256, KECCAK-256), no SHA-512 and no NIST SHA-3. Old verifiers hard-fail on an unknown op, so a second algorithm can only ride inside SHA-256-committed bytes. | [S via repo doc] not re-fetched this run | `docs/DESIGN_RENEWAL_PATH.md` section 3.1 |
| F11 | NSA CNSA 2.0 lists SHA-384/512 and LMS/XMSS for firmware signing; SHA-256 is not a CNSA 2.0 hash. Secondary source only; the NSA PDF returned 403. | [S-secondary] | https://pqchandbook.com/standards/national-algorithm-positions/cnsa-2-0/ |
| F12 | USDC `transferWithAuthorization` accepts contract-wallet signatures, but the x402 exact/EVM spec uses a 65-byte ECDSA signature today. Whether production facilitators accept EIP-1271 is unknown. | [S] spec; [U] production | https://raw.githubusercontent.com/coinbase/x402/main/specs/schemes/exact/scheme_exact_evm.md |
| F13 | Google and Cloudflare target 2029 for post-quantum migration, prioritising authentication. Targets, not predictions. | [S] | https://blog.google/innovation-and-ai/technology/safety-security/cryptography-migration-timeline/ https://blog.cloudflare.com/post-quantum-roadmap/ |
| F14 | Browser WebCrypto `crypto.subtle.digest` offers SHA-1/256/384/512, not SHA-3. The site hashes in the browser with exactly SHA-256 and SHA-512 (`web/app.js` `dualHash`). Not re-verified against a current browser in this run. | [I] | `web/app.js:250-270` |

What F1-F13 mean for the format [I]: the hash path (SHA-256, RFC 6962 tree, OTS, proof-of-work) is
not what the 2026 quantum estimates attack; the optional signatures and the x402 payer signature
are. So the near-term agility work is (a) make algorithm names explicit and fail-closed, (b) put a
second digest under the anchor, (c) keep renewal running, and (d) make signatures swappable
without breaking old verifiers. None of it depends on a CRQC existing.

## 3. The format today (file:line at 194b227)

| Thing | Where | What is there | Gap |
|---|---|---|---|
| Anchored value | `server/engine.py:520-551` | `hash_hex`, 64 lowercase hex, SHA-256 of the file (or Merkle root for folders). | No `hash_alg` field. |
| OTS framing | `server/engine.py:44,307-308` | `MAGIC ‖ VERSION ‖ 0x08 ‖ hash_bytes ‖ calendar_body`. Only the SHA-256 tag is emitted. | n/a (OTS limit, F10) |
| Receipt record | `server/engine.py:632-660` | `receipt_id, created_at, hash_hex, sha512_hex, client_label, source, private, owner_id, attestation, c2pa_manifest_hash, metadata, calendars_*` and more. | No `receipt_version`. |
| SHA-512 sibling | `engine.py:636`; `app.py:4086,4120-4121,4572-4579` | Stored as given; a non-string is silently dropped. | Not anchored; not derived. |
| Sibling check, Python verifiers | `server/verify_cli.py:68-77`; `web/verify/verify.py:80-88` | Checked only when present; mismatch exits 3. | Reference behavior. |
| Sibling check, shipped bundle | `dist/orphograph-verify/verify.py` | No `sha512` reference at all (grep). | Bundle ignores the sibling. [S] |
| Sibling check, JS | `verifier-js/orphograph_verify.js:162-175` | Reads `sha512_hex`; compares when present. | n/a |
| Folder scheme id | `server/merkle.py:37-38,320-323,399-400` | `ALGORITHM = "orphograph-merkle-v1-rfc6962"`, `VERSION = 1`; `from_manifest` **rejects** any other value. | Good precedent; not a registry. |
| Merkle prefixes | `server/merkle.py:41-42,161,169` | Leaf `0x00`, internal `0x01`, SHA-256. | RFC 6962 style; fine. |
| Manifest signature | `server/manifest_signature.py:178-195,246-307` | `alg:"EdDSA", curve:"Ed25519"` hard-coded; unknown pair returns `False, "unsupported algorithm"` (`:286-291`). | Single value; no co-signature slot defined. |
| Signature signed bytes | `manifest_signature.py:181-195` | Canonical JSON (`sort_keys`, compact, `ensure_ascii=True`) of the manifest minus `receipt_id`, `kind`, `signature`. | **No domain-separation tag.** |
| Renewal record | `server/renewal.py:42,67-72,91-100,138-166` | `kind:"orphograph-renewal-v1"`; allow-list core; canonical JSON with `ensure_ascii=False`. | Second canonicalization. |
| Renewal tooling | `server/renewal.py:291-435`; `dist/orphograph-verify/verify_renewal.py`; export at `server/app.py:2985-2991` | Batch renewal with SHA-512 and SHA3-256 of the receipt core, dry-run by default, verifier shipped, export zip includes `renewal/`. | Cadence, run log and "has it ever run in production" are not evidenced here. [U] |
| Mutable receipt | `server/upgrade_worker.py:256-291,434,491` | Rewrites `receipt.json` and `.ots` in place. | Any new commitment must exclude mutable fields. |

## 4. Rules for every change in this spec

- **R1 Additive only.** No existing field changes meaning. `hash_hex` stays "the SHA-256 of your
  bytes (or the folder root)" for as long as the product exists. (This is `DESIGN_RENEWAL_PATH.md`
  section 3.2 Option B; Option A, changing the anchored value, stays rejected.)
- **R2 Absent means v1.** A receipt or manifest without the new fields is read as
  `receipt_version = 1`, `hash_alg = "sha256"`, scheme as today. It is not "degraded".
- **R3 Fail closed on what a claim depends on, ignore what it doesn't.** An unknown algorithm name in
  a field that a verification result depends on (`hash_alg`, merkle `algorithm`/`version`,
  signature `alg`) is an error that names the unknown value. It is never skipped and never
  reported as success. Unknown **informational** keys are ignored.
- **R4 Never rewrite an issued receipt** (`DESIGN_RENEWAL_PATH.md` section 2.5): new evidence goes in
  `receipts/<rid>/renewal/`, never beside the old `.ots` files, because every `*.ots` glob is
  non-recursive and fails closed on a hash mismatch.
- **R5 Names come from one in-repo registry** (`docs/REGISTRY-ALGORITHMS.md`, to be created with the
  first code change). A name is added to the allow-list only together with its verifier and test
  vectors.
- **R6 Copy follows evidence.** No page or API text says an algorithm "protects" anything until the
  corresponding artifact is anchored and a verifier checks it.

## 5. Field and object specifications

### 5.1 `receipt_version`

- Integer. Absent means `1`. New receipts written after the first agility release carry `2`.
- Lives in `receipt.json` only. It is **not** in the renewal `receipt_core` allow-list
  (`renewal.py:67-72`) for `orphograph-renewal-v1`, so adding it cannot change any existing core
  digest. A future `orphograph-renewal-v2` may include it.
- Verifiers: a value greater than the highest they know produces a visible warning ("receipt
  written by a newer format; checks below cover only the v1 fields") and still runs the v1 checks.
  This differs from R3 on purpose: `receipt_version` is informational, the fields it implies are
  not.
- [S] Python verifiers ignore unknown receipt fields: pinned by
  `tests/test_agility_additive_compat.py` in the companion test patch. [I] the JS verifier does too
  (it reads named fields); not covered by that test.

### 5.2 `hash_alg`

- String naming the algorithm of `hash_hex`. Registry for receipts v2: `"sha256"` only.
- `hash_hex` is SHA-256 in every v1 and v2 receipt (R1). `hash_alg` exists so that a later,
  explicitly new receipt version can say otherwise and so that a v2-aware verifier rejects an
  unknown name instead of comparing the wrong digest.
- Old verifiers always compare SHA-256. A hypothetical `hash_alg:"sha3-256"` receipt would make them
  report a mismatch for a correct file. That fails closed but is misleading, which is why no such
  receipt is proposed here.
- The sibling keeps its own field name (`sha512_hex`). It is not described as anchored anywhere
  until section 5.6 ships.

### 5.3 Merkle scheme identifier

- Do **not** add a new field. Folder manifests already carry `algorithm` and `version`
  (`merkle.py:399-400`), and `from_manifest` already rejects unknown values (`:320-323`). Pinned by
  the companion test.
- Registry: `orphograph-merkle-v1-rfc6962` (SHA-256, today). Reserved, not specified here:
  `orphograph-merkle-v1-rfc6962-sha512` from `DESIGN_RENEWAL_PATH.md` section 3.3 (a **new tag, not
  version 2**, five reimplementations, a second client-side hash pass).
- The interim for a second digest on folders is the reserved leaf `.orphograph/digestset` inside
  the existing SHA-256 tree (`DESIGN_RENEWAL_PATH.md` section 3.3). It must ship with the
  `from_folder` reconciliation, or `verify.py folder` disagrees with the manifest root.
- Single-file receipts have no tree; `hash_hex` is the leaf-less digest. Nothing to identify.

### 5.4 Signature algorithms: allow-list and co-signatures

Current behavior: exactly `EdDSA`/`Ed25519`; anything else returns `False` with a reason
(`manifest_signature.py:286-291`). The JS verifier does the same (`verifier-js/orphograph_signature.js:219`).
That is already fail-closed. The gap is extension.

**Finding (tested):** the audit's SLH-DSA design puts a `pq_signature` block as a top-level
**sibling** of `signature` (`docs/QUANTUM_EXPOSURE_AUDIT.md:683`) and calls it strictly additive.
On current code that is not true. `canonical_manifest_bytes` drops only `receipt_id`, `kind`,
`signature` (`manifest_signature.py:178,189`), so a top-level `pq_signature` key is part of the
signed bytes and **invalidates the existing Ed25519 signature in every deployed verifier**.
`tests/test_agility_additive_compat.py` shows both outcomes: a co-signature nested inside the
`signature` object leaves the legacy signature valid; the top-level sibling breaks it.

**Rule:** carry any new signature **inside** `manifest["signature"]` (for example
`signature.cosignatures: [ {alg, kid, signature_b64, ...} ]`). Old verifiers drop the whole
`signature` key from the signed bytes and read only `alg/curve/kid/signature_b64`, so they ignore
it. If a top-level key is ever preferred, it must first be added to `_POST_ANCHOR_FIELDS` in a
verifier release that all supported verifiers have adopted.

Allow-list (registry v1). Names are proposals; only the first row exists today.

| `alg` | Status | Notes |
|---|---|---|
| `EdDSA` + `curve:"Ed25519"` | Implemented | Shor-vulnerable (F2); optional layer; says who signed, not when. |
| `SLH-DSA-SHA2-128s` | Designed, not built | FIPS 205 (F6); security rests on SHA-256, the function the anchor already trusts. Ship gates: audit 10.1 (ACVP vectors, independent verifiers, planted bit-flip, a real request). |
| `ML-DSA-65+Ed25519` (composite) | Reserved name only | RFC 9980 defines this composite for OpenPGP (F7), not for Orphograph manifests; use only if a customer needs OpenPGP/CNSA alignment. [I] |
| FN-DSA / Falcon | **Do not use** | FIPS 206 has no draft (F6). |

Verification policy when `cosignatures` is present: every entry whose `alg` is on the allow-list
must verify; an unknown `alg` is listed as "not checked: unknown algorithm" and is never counted as
verified; the legacy Ed25519 entry keeps today's meaning. A manifest with a co-signature that fails
verification is rejected, as the audit already requires ("one with it MUST verify").

A signature, of any algorithm, says who held a key and signed these canonical bytes. It does not
establish authorship, approval or accuracy, and it is not part of the existed-by-block claim.

### 5.5 Domain separation and canonicalization

- **New signed objects** sign `DST ‖ canonical_bytes`, where `DST` is an ASCII tag ending in `0x00`:
  `orphograph-manifest-sig-v2\0`, `orphograph-digestset-v1\0`, `orphograph-renewal-v2\0`. The tag
  names the object and version, so bytes valid for one purpose are not valid for another and a new
  algorithm signs different bytes than the legacy one.
- **Legacy objects are untouched.** The v1 manifest signature has no prefix
  (`manifest_signature.py:181-195`) and the v1 renewal record's identity is its `kind` string. They
  keep verifying exactly as before; the v2 tag applies only to objects that say they are v2.
- **Anchored digest-set value** (section 5.6) is `SHA-256(DST ‖ canonical_bytes(digestset))`, not a
  bare hash of the JSON. Reason [I]: without a tag, a customer file whose bytes equal a canonical
  digest-set document has the same SHA-256 as that document's anchor, and the two meanings could be
  confused. Low risk, zero cost to avoid.
- **One canonicalization for new objects:** UTF-8, sorted keys, compact separators,
  `ensure_ascii=False`, `allow_nan=False` (the form in `renewal.py:91-100`). Today two forms exist
  (`ensure_ascii=True` in `manifest_signature.py:190-195`). Neither is changed. Objects contain only
  strings, integers, booleans, null, arrays and objects, so this equals RFC 8785 JCS for them
  [I, not checked against a JCS implementation]; do not add floats.

### 5.6 A second digest committed inside the anchored bytes

This is `DESIGN_RENEWAL_PATH.md` section 3.2 Option B, restated with the decisions that document
left open.

Object (new, forward-only, stored as `receipts/<rid>/renewal/digestset.json` plus its own `.ots`):

```json
{ "kind": "orphograph-digestset-v1",
  "receipt_id": "<rid>",
  "sha256": "<64 hex, equals receipt hash_hex>",
  "sha512": "<128 hex>",
  "sha3_256": "<64 hex>" }
```

Anchored value: `SHA-256(b"orphograph-digestset-v1\0" ‖ canonical_bytes(object))`, submitted as its
own OpenTimestamps request. `hash_hex` and the existing `.ots` files are unchanged.

Decisions:

1. **SHA3-256, not BLAKE3, as the third digest.** SHA-3 is a sponge, a different construction from
   SHA-2's Merkle-Damgard, so a structural break of SHA-256 is less likely to carry over. It is
   NIST-standardized (FIPS 202, covered by F5) and is in Python's standard library
   (`hashlib.sha3_256`), matching the server's stdlib-only rule. BLAKE3 is neither a NIST function
   nor in the standard library [I]. Keep SHA-512 in the set too (CNSA 2.0 hash family, F11).
2. **Do not make `sha512_hex` required yet.** The audit's R2b (require it on new anchors) is
   premature: the browser cannot compute SHA3-256 natively (F14), so the client would need a
   bundled JS implementation or the server would need to accept a set the client assembled
   without it. Decide that first (open question Q1).
3. **What the commitment proves, exactly.** That a document containing these three digests existed
   by the verified block. The digests are **client-supplied**: the office never sees the file, so
   it cannot check them. They bind to a file only when a verifier holds the file and recomputes all
   three. A client that supplies a wrong SHA-512 or SHA3-256 produces a digest set that fails
   file-side verification; it does not produce a stronger proof.
4. **Collision defense only.** For an attacker to substitute a different file after a SHA-256
   collision, the substitute must also match the committed SHA-512 and SHA3-256. A second-preimage
   break of SHA-256 is not covered (section 0).
5. **Forward-only.** Issued receipts cannot gain a file-side second digest unless the customer
   re-supplies the bytes (`DESIGN_RENEWAL_PATH.md` sections 1.2 and 6.4). Timestamp renewal, which
   needs no bytes, already exists (section 5.7).

### 5.7 Re-anchor and renewal procedure

What exists: batch renewal in `server/renewal.py` with a dry-run default (`:392-435`), an allow-list
`receipt_core` (`:67-72`), SHA-512 and SHA3-256 digests of that core, a standalone verifier
(`dist/orphograph-verify/verify_renewal.py`), and export-bundle inclusion (`app.py:2985-2991`). 24
tests cover it (`tests/test_renewal.py`).

What this spec adds is the operating procedure and its evidence trail:

1. **Cadence.** Annual batch renewal as the floor, plus the trigger table in
   `DESIGN_RENEWAL_PATH.md` section 5.2. Quantum headlines are **not** a trigger for the hash layer
   (its T6). They are triggers for the signature track (section 5.4).
2. **Procedure per cycle.** (a) Dry-run and archive the JSON output. (b) Commit with `--commit`.
   (c) Run `verify_renewal.py` on a sample of receipts, including one folder receipt and one with no
   ZK block. (d) Fetch the new `.ots` through the `ots` client and confirm the Bitcoin attestation
   when it lands; "submitted" and "pending" are not "confirmed". (e) Append the outcome (date, count,
   batch root, anchor receipt id, verifier result) to a durable log. A renewal programme whose
   failures are invisible is not a programme (`DESIGN_RENEWAL_PATH.md` section 5.2).
3. **Late is not renewed.** Record in the log that renewal protects only against a break that comes
   after it, and say so wherever the programme is described.
4. **Monitoring items to feed the trigger table**, quarterly: SHA-256 reduced-round progress (today:
   preimages to 19-20 of 64 steps, F8, below the "40 of 64 rounds" collision placeholder in T2 which
   itself still needs a cryptographer's number), NIST IR 8547 successors, FIPS 206/207, RFC 9980
   implementations, OpenTimestamps hash-op changes, BIP-360/361, Cloudflare post-quantum signature
   rollout.
5. **Unknown:** whether any production renewal has ever been run and what the cadence log says. [U]

### 5.8 Backward-compatibility matrix

| Surface | Effect of this spec | Evidence |
|---|---|---|
| Existing receipts | None. Nothing added, removed or rewritten. | R1, R4 |
| `server/verify_cli.py`, `web/verify/verify.py` | Unchanged. Ignore unknown receipt fields. | Companion test [S] |
| `dist/orphograph-verify/verify.py` and its zip | Unchanged. Already ignores the sibling. New `verify_renewal.py` sits beside it. | grep [S] |
| `verifier-js`, `/verify-js` page | Unchanged. Should ignore unknown fields. | [I] reading only |
| Old manifest signatures | Stay valid if co-signatures are nested in `signature`. Break if a top-level sibling key is added. | Companion test [S] |
| `/api/*` JSON responses | New fields are additive. `web/openapi.json` and `tests/test_openapi_contract.py` need the new properties. | [I] |
| Export zip | Must include `renewal/` including `digestset.json` and its `.ots`. Already does for `renewal/*.json` (`app.py:2985-2991`); the `.ots` files in that subdirectory need confirming. | [U] for the `.ots` |
| MCP client and SDKs | Optional: send `sha3_256` once the set is defined. Not required. | [I] |

### 5.9 Phases and acceptance tests

| Phase | Work | Gate before the next |
|---|---|---|
| A | Copy fixes (companion copy patch). | Site tests green. |
| B | Add `receipt_version`, `hash_alg`; verifier warning on higher version; registry doc; no behavior change. | Old verifiers still pass the compatibility tests; renewal core digests unchanged (golden vector). |
| C | Digest-set object, domain-separated anchor, second OTS submission, export-bundle inclusion, verifier. | Test vectors with planted one-bit flip fail; export contains the `.ots`; a v1 verifier result on the same receipt is identical to today. |
| D | Signature co-signature slot (nested) and allow-list parsing; SLH-DSA only against a real customer request and the audit's ship gates. | Audit 10.1 gates (1)-(4). |
| E | Folder second digest via reserved leaf, with the `from_folder` reconciliation in the same change. | `verify.py folder --dir` agrees with the manifest root. |

## 6. Not recommended

- Changing the anchored value to a combined digest.
- Adding a hash op to OpenTimestamps.
- Claiming that SHA-512 or SHA3-256 "protect" receipts before section 5.6 is anchored and verified.
- Building a post-quantum payment protocol for x402 (F12). Watch EIP-1271 support instead.
- Treating a quantum estimate or a retracted/refuted paper as a hash-layer trigger.
- Rewriting any issued `receipt.json` to add these fields.

## 7. Open questions

- **Q1** How does the browser produce SHA3-256 (bundled JS implementation, WebCrypto support
  re-checked, or server accepts a two-digest set)? [U]
- **Q2** Is `failures` in the renewal core and `manifest.json` write-once? (`DESIGN_RENEWAL_PATH.md` section 8.)
- **Q3** Is the sibling copy now correct on every page and in the API docs, including the static
  `web/blog/atom.xml`, which is not served (the feed is generated from `content/blog/*.md`) and still
  carries the old text? [I]
- **Q4** Has renewal ever run in production, and on what schedule? [U]
- **Q5** Which signature customers, if any, want a co-signature? Without one, Phase D does not start.

## 8. Approvals

None of this is applied. Merging this document, creating the registry file, any code in phases B-E,
and any production renewal run each need Francisco's explicit approval. Dot owns the x402 candidate
and the PR; this spec does not touch them.
