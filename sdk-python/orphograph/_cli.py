"""orphograph._cli — argparse-based command-line interface.

Subcommands:

    verify-inclusion <file> <rel_path> <proof.json> [root_hex]
                                    Verify ONE file against a saved proof.
                                    Purely local: no server, no network.
    anchor <folder>                 Anchor a folder; prints one line of JSON.
    verify <folder> <receipt_id>    Verify a folder against a receipt.
    inclusion-proof <rid> <path>    Fetch an inclusion proof; prints JSON.

``verify-inclusion`` is the relying party's command. It needs only the file,
its POSIX path inside the anchored folder, and the ``proof.json`` written by
``inclusion-proof`` (or a bare proof array plus an explicit ``root_hex``).
It never consults ``--server-url``; the service can be gone. Same positional
shape as the Node CLI's ``verify-inclusion``, except that ``root_hex`` may be
omitted when ``proof.json`` already carries it.

Both ``anchor`` and ``verify`` accept repeatable ``--exclude GLOB`` flags.
A folder anchored with custom excludes can only re-derive the same Merkle
root when verified with the SAME excludes (AUDIT_VERIFIER_DRIFT D2). Since
Wedge 01 the manifest records them in its ``scope`` block and ``verify``
reads them from there (the manifest is authoritative — VERIFIER_SPEC §4.2);
the ``--exclude`` flag on ``verify`` only applies to manifests that carry no
scope block (issued before scope existed).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import List, Optional

from . import anchor_folder, inclusion_proof, verify_folder_detail, verify_inclusion
from ._client import DEFAULT_SERVER_URL, OrphographError


# A scheme (two or more letters, then "://") in an argument slot is a server
# URL in the wrong place; two or more letters so C://Users/me is a folder.
# Only http(s) servers can be named, so every server URL holds "://".
_HOLDS_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+://")
_SERVER_URL = re.compile(r"^https?://", re.I)
_RECEIPT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _env_server() -> str:
    # Empty means unset, as for ORPHO_API_KEY.
    return os.environ.get("ORPHO_SERVER_URL", "").strip() or DEFAULT_SERVER_URL


def _env_api_key() -> Optional[str]:
    val = os.environ.get("ORPHO_API_KEY", "").strip()
    return val or None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orphograph",
        description=(
            "Folder receipts for an OpenTimestamps Bitcoin timestamp. "
            "verify-inclusion checks a file against a saved proof with no "
            "server involved. A new anchor may still be pending. anchor / "
            "verify / inclusion-proof talk to the Orphograph service."
        ),
    )
    parser.add_argument(
        "--server-url",
        default=None,
        help="Base URL of the Orphograph service (default: ORPHO_SERVER_URL or https://orphograph.com).",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Optional API key (default: ORPHO_API_KEY).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    exclude_help = (
        "Glob pattern to exclude (repeatable). Supplying any --exclude "
        "REPLACES the default deny-list rather than extending it. "
        "On verify: applies only to manifests without a scope block — a "
        "manifest's recorded scope.exclude is authoritative (VERIFIER_SPEC §4.2)."
    )

    p_anchor = sub.add_parser("anchor", help="Anchor a folder.")
    p_anchor.add_argument("folder", help="Local folder to anchor.")
    p_anchor.add_argument("--label", default=None, help="Optional short client label.")
    p_anchor.add_argument(
        "--exclude", action="append", default=None, metavar="GLOB", help=exclude_help
    )

    p_verify = sub.add_parser("verify", help="Verify a folder against a receipt.")
    p_verify.add_argument("folder", help="Local folder to verify.")
    p_verify.add_argument("receipt_id", help="Receipt id returned at anchor time.")
    p_verify.add_argument(
        "--exclude", action="append", default=None, metavar="GLOB", help=exclude_help
    )

    p_proof = sub.add_parser("inclusion-proof", help="Fetch an inclusion proof.")
    p_proof.add_argument("receipt_id", help="Folder receipt id.")
    p_proof.add_argument("path", help="POSIX relative path inside the folder.")

    p_vi = sub.add_parser(
        "verify-inclusion",
        help="Verify one file against a saved proof. Local only; no network.",
    )
    p_vi.add_argument("file", help="Local file to check.")
    p_vi.add_argument("rel_path", help="POSIX relative path the file had inside the anchored folder.")
    p_vi.add_argument(
        "proof_json",
        help="Path to the JSON written by `inclusion-proof` (or a bare proof array).",
    )
    p_vi.add_argument(
        "root_hex",
        nargs="?",
        default=None,
        help="Merkle root to verify against. Overrides the root inside proof_json; "
             "required when proof_json is a bare array.",
    )

    return parser


def _load_proof(proof_json: str, root_override: Optional[str]) -> tuple:
    """Read ``proof.json`` and pin the root. Returns ``(proof, root, source, path)``.

    ``path`` is the relative path recorded in the file when it is the object
    ``inclusion-proof`` writes, else None. It is advisory only: the leaf hash
    binds the path the caller passes, so a disagreement is reported as a
    warning and the verdict is computed on the caller's ``rel_path``.

    Accepts the object ``inclusion-proof`` writes (``{"root_hex", "proof", ...}``)
    or a bare ``[[direction, hex], ...]`` array, exactly like the Node CLI.
    An explicit ``root_hex`` always wins over the one inside the file: a
    relying party handed the root out-of-band is pinning THAT root.

    ``source`` is ``"argument"`` or ``"proof_json"`` and is echoed in the
    verdict. A root read from the same file that supplied the proof is
    self-attested: ``ok`` then means "consistent with the root written in
    this bundle", and the relying party must still match that root against
    the receipt (or the OpenTimestamps proof) for it to mean anything.
    """
    with open(proof_json, "r", encoding="utf-8") as f:
        parsed = json.load(f)
    embedded_path = None
    if isinstance(parsed, list):
        proof, embedded_root = parsed, None
    elif isinstance(parsed, dict):
        if "proof" not in parsed:
            # A wrong file (e.g. receipt.json) must be a USAGE error, exit 2.
            # Defaulting to an empty proof compared the bare leaf to the root
            # and printed the MISMATCH/tamper verdict (exit 1) for a mixed-up
            # argument — a usage slip must never read as evidence of tampering.
            raise ValueError(
                "proof_json object has no 'proof' key — is this the receipt "
                "instead of the inclusion-proof JSON written by inclusion-proof?")
        proof, embedded_root = parsed["proof"], parsed.get("root_hex")
        if isinstance(parsed.get("path"), str):
            embedded_path = parsed["path"]
    else:
        raise ValueError("proof_json must be an object or an array")
    if root_override is not None:
        root, source = root_override, "argument"
    else:
        root, source = embedded_root, "proof_json"
    if not isinstance(root, str) or not root:
        raise ValueError("no root_hex: pass it as the 4th argument or use the JSON written by inclusion-proof")
    if not isinstance(proof, list):
        raise ValueError("proof must be a list of [direction, hex] steps")
    return proof, root, source, embedded_path


# Receipt ids are 16 base64url characters; about 1 in 64 starts with "-",
# which argparse reads as an option flag (2026-11-17). An id-shaped token that
# is not one of our own options is shielded from argparse and restored after.
_DASH_ID = re.compile(r"-[A-Za-z0-9_-]{15}")
_SHIELD = "\ue000"


def _shield_dash_ids(parser, argv):
    known = set()

    def walk(p):
        for action in p._actions:
            known.update(action.option_strings)
            if isinstance(action, argparse._SubParsersAction):
                for sub in action.choices.values():
                    walk(sub)

    walk(parser)
    return [_SHIELD + a if _DASH_ID.fullmatch(a) and a not in known else a for a in argv]


def _unshield(args):
    for k, v in vars(args).items():
        if isinstance(v, str) and v.startswith(_SHIELD):
            setattr(args, k, v[len(_SHIELD):])
    return args


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    argv = sys.argv[1:] if argv is None else list(argv)
    args = _unshield(parser.parse_args(_shield_dash_ids(parser, argv)))
    # An empty --server-url (an unset variable in `--server-url "$URL"`) fell
    # through to ORPHO_SERVER_URL or the live default: the caller named a
    # server and got another one. verify-inclusion makes no request.
    if args.command != "verify-inclusion" and args.server_url is not None and not args.server_url.strip():
        print("orphograph: --server-url is empty; give a URL or leave the option out.", file=sys.stderr)
        return 2
    # A server URL in an argument slot (`inclusion-proof <id> <URL>`, the
    # option forgotten) was sent as an id or path to the default server.
    if args.command != "verify-inclusion":
        for name in ("folder", "receipt_id", "path"):
            value = getattr(args, name, None)
            if isinstance(value, str) and _HOLDS_URL.search(value):
                print(f"orphograph: {name} looks like a server URL; give it as --server-url URL.", file=sys.stderr)
                return 2
        receipt_id = getattr(args, "receipt_id", None)
        if isinstance(receipt_id, str) and not _RECEIPT_ID.fullmatch(receipt_id):
            print(f"orphograph: not a receipt id: {receipt_id}", file=sys.stderr)
            return 2
        named = args.server_url if args.server_url is not None else os.environ.get("ORPHO_SERVER_URL", "").strip()
        if named and not _SERVER_URL.match(named.strip()):
            print(f"orphograph: not an http(s) server URL: {named}", file=sys.stderr)
            return 2
    server_url = args.server_url or _env_server()
    api_key = args.api_key if args.api_key is not None else _env_api_key()

    try:
        if args.command == "verify-inclusion":
            # Deliberately first and deliberately without server_url/api_key:
            # this branch must stay correct with the service unreachable.
            proof, root_hex, source, embedded_path = _load_proof(args.proof_json, args.root_hex)
            ok = verify_inclusion(args.file, args.rel_path, proof, root_hex)
            # After the verdict, so an I/O or parse failure keeps stderr to
            # its single error line (exit 2 stays machine-readable).
            if embedded_path is not None and embedded_path != args.rel_path:
                sys.stderr.write(json.dumps({
                    "warning": "rel_path differs from the path recorded in proof_json; "
                               "the leaf hash binds rel_path, so a mismatch verdict is expected",
                    "rel_path": args.rel_path,
                    "proof_json_path": embedded_path,
                }) + "\n")
            sys.stdout.write(json.dumps(
                {"ok": bool(ok), "root_hex": root_hex, "root_source": source}
            ) + "\n")
            return 0 if ok else 1
        if args.command == "anchor":
            result = anchor_folder(
                args.folder,
                server_url=server_url,
                api_key=api_key,
                client_label=args.label,
                exclude=args.exclude,
            )
            sys.stdout.write(json.dumps(result) + "\n")
            # calendars_ok 0: no calendar accepted the root, so this receipt
            # has no Bitcoin commitment and never gets one. Exiting 0 let a CI
            # gate pass it. 2, not 1: exit 1 is the verify MISMATCH verdict.
            if not result.get("receipt_id"):
                sys.stderr.write("orphograph: the service answered without a receipt.\n")
                return 2
            if result.get("calendars_ok") == 0:
                sys.stderr.write("orphograph: no calendar accepted the root; this receipt "
                                 "has no Bitcoin commitment. Try again later.\n")
                return 2
            return 0
        if args.command == "verify":
            detail = verify_folder_detail(
                args.folder,
                args.receipt_id,
                server_url=server_url,
                api_key=api_key,
                exclude=args.exclude,
            )
            if detail.get("root_served", True) is False:
                # A broken answer is an error, not a verdict on the folder:
                # exit 1 reads as "these bytes were changed".
                sys.stderr.write("orphograph: the server's answer has no manifest root_hex; "
                                 "nothing was compared.\n")
                return 2
            ok = bool(detail["match"])
            # calendars_ok 0: the bytes may match, but no calendar accepted
            # the root, so the receipt has no Bitcoin commitment and nothing
            # bounds the bytes in time. It does not verify (the dataset CLI's
            # rule); exit 1, the not-verified verdict.
            if ok and detail.get("calendars_ok") == 0:
                sys.stdout.write(json.dumps({"match": True, "verified": False, "calendars_ok": 0}) + "\n")
                sys.stderr.write("orphograph: no calendar accepted this receipt's root; "
                                 "it has no Bitcoin commitment.\n")
                return 1
            sys.stdout.write(json.dumps({"match": ok}) + "\n")
            return 0 if ok else 1
        if args.command == "inclusion-proof":
            proof = inclusion_proof(
                args.receipt_id,
                args.path,
                server_url=server_url,
                api_key=api_key,
            )
            sys.stdout.write(json.dumps(proof) + "\n")
            return 0
    except OrphographError as e:
        sys.stderr.write(json.dumps({"error": e.message, "status": e.status}) + "\n")
        return 2
    except (OSError, ValueError) as e:
        sys.stderr.write(json.dumps({"error": str(e)}) + "\n")
        return 2
    except Exception as e:  # noqa: BLE001 — see below
        # Exit 1 is the MISMATCH verdict. An uncaught exception also exits 1
        # (Python's default), so a crash — a proof.json nested deep enough to
        # raise RecursionError inside json.load, say — would read as "not
        # included". Every failure that is not a verdict must be exit 2.
        sys.stderr.write(json.dumps({"error": f"{type(e).__name__}: {e}"}) + "\n")
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
