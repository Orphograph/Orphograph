# Orphograph MCP server

The local stdio package for [Orphograph](https://orphograph.com). It is not
the hosted endpoint at `https://orphograph.com/mcp`, which is free and read-only
and exposes only `orphograph_verify_receipt` and
`orphograph_verify_output` for public receipts. This package hashes files on
the machine and submits fingerprints for timestamping. Depending on the tool,
it also sends manifest metadata and optional labels. Calendar acceptance is not Bitcoin confirmation. A receipt may have no usable
proof or may remain pending. A recorded pin time is an office observation,
not an independent Bitcoin check.

<!-- Ownership marker for the official MCP registry (registry.modelcontextprotocol.io).
     The registry fetches this README from PyPI and requires this exact line to
     confirm the package belongs to the io.github.Orphograph namespace. -->
`mcp-name: io.github.Orphograph/orphograph`

- **License:** MIT
- **Dependencies:** Python ≥ 3.9 standard library only. See [PyPI release history](https://pypi.org/project/orphograph-mcp/#history) for published package versions.
- **Implementation:** Single Python file, version 0.1.8. x402 requires 0.1.6 or later and stays off unless a payer key and a daily cap are both set. See the [MCP release notes](https://github.com/Orphograph/Orphograph/releases) for its bundle.
- **Protocol:** MCP 2024-11-05 over stdio.

## Install

Save the script anywhere:

```
curl -sSL https://orphograph.com/mcp/orphograph_mcp.py -o ~/bin/orphograph_mcp.py
```

Then register it with your MCP host.

### Claude Desktop (`~/Library/Application Support/Claude/claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "orphograph": {
      "command": "python3",
      "args": ["/Users/YOU/bin/orphograph_mcp.py"],
      "env": {
        "ORPHO_API_KEY": ""
      }
    }
  }
}
```

### Claude Code

```
claude mcp add orphograph python3 /Users/YOU/bin/orphograph_mcp.py
```

Or edit `~/.claude/settings.json` and add the same `mcpServers` block.

### Cursor (`~/.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "orphograph": {
      "command": "python3",
      "args": ["/Users/YOU/bin/orphograph_mcp.py"],
      "env": {
        "ORPHO_API_KEY": ""
      }
    }
  }
}
```

## Tools exposed

| Tool | Purpose | Auth |
|---|---|---|
| `orphograph_anchor_file(path)` | Hash a local file and submit the fingerprint for an OpenTimestamps Bitcoin timestamp. The reply's `bitcoin_status` stays `pending` until the office records a pin time. | Optional API key |
| `orphograph_anchor_folder(path)` | Hash a folder locally and submit its Merkle root and manifest, including relative paths, digests and sizes. The reply may still be pending. | Optional API key |
| `orphograph_anchor_output(text, …)` | Hash generated output in-process and submit the fingerprint. Accepts an optional `zk_proof`. For short or guessable output pass `salt: true`: it submits SHA-256(salt + text), returns `salt_hex` (never transmitted), and needs it to verify. `bitcoin_status` stays `pending` until the office records a pin time. A later `confirmed` value is that office record, not an independent chain check. | Optional API key |
| `orphograph_verify_receipt(receipt_id)` | Look up what the office recorded for a receipt. A lookup. It does not consult the chain; run `ots verify` for that. The Bitcoin timestamp may still be pending. | None |
| `orphograph_verify_lineage(receipt_id)` | Walk the committed parent links and report office timestamps. Does not verify clock order or Bitcoin. Local package only. | None |
| `orphograph_list_vault(limit?)` | List the subscriber's receipts. Local package only. | API key required |
| `orphograph_anchor_run(steps, label?)` | Hash steps locally and send a numbered run manifest, not raw step text. Each step can be checked against the recorded root; a digest match is not Bitcoin verification. | None |
| `orphograph_verify_output(receipt_id, text \| sha256_hex, salt_hex?)` | Check whether a receipt covers an exact output, trusting only the anchored hash. Pass `salt_hex` for an output anchored with a salt. Accepts text or a digest. The hosted tool of the same name accepts only `sha256_hex`. | None |

## Privacy contract

- The local anchoring client does not upload file bodies or raw run-step text
  to Orphograph. A single-file anchor sends SHA-256 and SHA-512 digests
  and an optional label; output anchoring can also send an optional
  execution-proof object.
- Folder requests send a Merkle root and a manifest with relative file
  paths, byte sizes and digests, not file bodies.
- Run requests send numbered step IDs, step and Merkle leaf SHA-256 digests,
  UTF-8 byte lengths (zero for prehashed steps), tree format and Merkle root,
  plus an optional label. The client requests public visibility for the
  numbered IDs. Do not put secrets in labels or other supplied metadata.
- The script makes no network call until a tool is explicitly invoked by
  the host.
- File reads stream in 1 MB chunks; large files do not load into memory.

## Configuration

| Environment variable | Purpose |
|---|---|
| `ORPHO_API_KEY` | Optional. Issued from [orphograph.com/account.html](https://orphograph.com/account.html). Without it, the install is rate-limited to the free tier (3 anchors per 24 hours). |
| `ORPHO_BASE_URL` | Optional. Defaults to `https://orphograph.com`. Override for testing or self-hosted instances. |
| `ORPHO_X402_PAYER_KEY_FILE` | Optional (0.1.6). Path to a `chmod 600` file holding the hex private key of a dedicated Base wallet with USDC. With the daily cap below, anchors past the free tier are paid with x402. The key never leaves the machine. |
| `ORPHO_X402_DAILY_CAP_CENTS` | Optional (0.1.6). The most the server may pay in one UTC day, in cents. Paying stays off unless this and the key file are both set. |
| `ORPHO_X402_MAX_CENTS_PER_CALL` | Optional (0.1.6). The most one anchor may cost, in cents. Default 5. |
| `ORPHO_X402_PAID_ONLY` | Optional (0.1.7, off by default). Set to `1` to use `/api/anchor/paid` for public single-file or single-output anchors on a server offering that endpoint. Requires both payer key file and daily cap; incompatible with `ORPHO_API_KEY`. The documented setting for agent fleets that pay per run, once the server's paid route is live; free installs need nothing. See `docs/X402_AGENT_PAYMENTS.md`. |

With paying on, the server pins the USDC contract, its signing domain and the chain (Base); a 402 asking for anything else, or for more than either cap, is declined and nothing is signed. Spending is recorded in `~/.orphograph/x402_spend.json`. A paid result carries `x402_payment` with the amount and the on-chain transaction.

See [paid-only discovery route notes](../docs/X402_AGENT_PAYMENTS.md#paid-only-discovery-route-local-release-candidate). This configuration does not itself register or verify a Bazaar listing.

## Tiers and limits

<!-- package-prices:start -->
| Tier | Cap | Price |
|---|---|---|
| Free | 3 anchors / 24h | $0 |
| Writer Pack | 25 anchors | $5 one-time |
| Pack of Two Hundred | 200 anchors | $20 one-time |
| Standing Order | Active monthly subscription | $9 / month |
| Direct x402 | One public commitment per paid call | 0.01 USDC on Base by default |

Direct x402 is 0.01 USDC on Base for one public commitment. Historical ACP terms were 0.50 USDC for a managed timestamp job and 0.25 USDC for a managed check. ACP uses escrow; verify current offers, availability and fees separately. Direct x402 does not include marketplace escrow. Use the live x402 quote for that route. Bitcoin, Base, XRPL, and Ed25519 are not post-quantum.

<!-- package-prices:end -->

## Verification

The MCP server reports office records rather than independently checking
Bitcoin. Keep the original file and receipt bundle; a pending or absent
proof does not establish a Bitcoin time bound. The two checks answer
different questions:

1. **Structure** — the open-source verifier at
   [github.com/Orphograph/Orphograph](https://github.com/Orphograph/Orphograph)
   re-derives the hashes and checks the receipt offline. It makes no network
   calls of its own.
2. **Chain** — the [OpenTimestamps client](https://github.com/opentimestamps/opentimestamps-client)
   (`ots verify`) can independently check an upgraded proof with Bitcoin
   chain data. The standalone Orphograph verifier can invoke it for you
   when passed `--ots`.

Only step 2 consults Bitcoin.

## Reporting issues

Open an issue at the public repo, or write to `hello@orphograph.com`.

### One public receipt for a private expense report

From a repository checkout, run `node tools/expense-report.cjs mcp-file report.json local-root.bin` on a saved gateway report. Supply the new file to `orphograph_anchor_file`. Its SHA-256 equals the report root. Keep the report and its per-call proofs locally. Read `agent_pricing` at `GET /api/config` before requesting a binding quote. The built-in paying client signs supported Base USDC offers. For XRPL RLUSD, send the root through a compatible external wallet. [Gateway and pricing](https://orphograph.com/expense-report)
