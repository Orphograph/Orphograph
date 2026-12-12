"""Bounded source-policy scan. Output is status only; never paths or findings."""
from __future__ import annotations

import argparse
import html
import json
import os
from pathlib import Path
import re
import sys
import unicodedata
from urllib.parse import unquote

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_FILES = 8_000
MAX_TREE_BYTES = 64 * 1024 * 1024
# Media/archive internals need their own explicit review; they are not decoded
# by this source-text gate.
BINARY = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2",
          ".ttf", ".otf", ".pdf", ".zip", ".gz", ".tgz", ".ots", ".mp3", ".mp4"}
MAX_POLICY_BYTES = 64 * 1024
SCOPES = ("public", "outreach", "templates", "secrets")
SCHEMA = "orphograph.source-privacy-policy/1"
GAP = r"[-_.\s]*"
LITERAL_ALPHABET = re.compile(r"^[A-Za-z0-9/][- A-Za-z0-9_./]{0,95}$")
ESCAPE = re.compile(r"\\u([a-fA-F0-9]{4})|\\x([a-fA-F0-9]{2})")
CSS_ESCAPE = re.compile(r"\\([a-fA-F0-9]{1,6})[ \t\r\n\f]?")
INLINE_MARKUP = re.compile(r"<!--.*?-->|</?(?:a|b|code|em|i|mark|small|span|strong|u|wbr)(?:\s+[^<>]*?)?/?>", re.IGNORECASE | re.DOTALL)
SAFE_MESSAGES = {
    0: "privacy source gate: PASS",
    1: "privacy source gate: BLOCK (policy match; details suppressed)",
    2: "privacy source gate: BLOCK (incomplete scan; details suppressed)",
}


def normalized(value: str) -> str:
    # Only formats used on public text surfaces. No recursive decode of
    # arbitrarily nested encodings, arbitrary escapes, bundles or media.
    for _ in range(2):
        value = html.unescape(unquote(value))
        value = ESCAPE.sub(lambda m: chr(int(m[1] or m[2], 16)), value)
    value = CSS_ESCAPE.sub(lambda m: chr(min(int(m[1], 16), 0x10ffff)), value)
    value = unicodedata.normalize("NFKD", value).casefold()
    return "".join("-" if unicodedata.category(c) == "Pd" else c for c in value
                   if unicodedata.category(c) not in ("Cf", "Mn"))


def unique_fields(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("repeated policy field")
        result[k] = v
    return result


def compile_rule(rule):
    if type(rule) is not dict or rule.keys() != {"kind", "text"}:
        raise ValueError("invalid rule fields")
    text, kind = rule["text"], rule["kind"]
    if type(text) is not str or not LITERAL_ALPHABET.fullmatch(text) or len(text.strip()) < 3:
        raise ValueError("invalid rule literal")
    if type(kind) is not str or kind not in ("literal", "spelling", "word", "prefix"):
        raise ValueError("unsupported rule kind")
    normalized_text = normalized(text)
    if kind in ("spelling", "word"):
        letters = re.sub(r"[-_.\s]+", "", normalized_text)
        pattern = GAP.join(re.escape(c) for c in letters)
        if kind == "word":
            pattern = r"(?<![^\W_])" + pattern + r"(?![^\W_])"
    else:
        pattern = re.escape(normalized_text)
        if kind == "prefix":
            pattern += "[a-z0-9]"
    return re.compile(pattern)


def parse_policy(raw: bytes):
    if not 0 < len(raw) <= MAX_POLICY_BYTES:
        raise ValueError("missing or oversized policy")
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    if (type(obj) is not dict or obj.keys() != {"schema", "classification", "scopes"}
            or obj["schema"] != SCHEMA
            or obj["classification"] != "synthetic"):
        raise ValueError("wrong policy schema or classification")
    policy = obj["scopes"]
    if type(policy) is not dict or set(policy) != set(SCOPES):
        raise ValueError("incomplete policy")
    if any(type(rules) is not list or not 1 <= len(rules) <= 50 for rules in policy.values()):
        raise ValueError("invalid rule set")
    return {scope: tuple(map(compile_rule, policy[scope])) for scope in SCOPES}


def children(root: Path, *, optional: bool = False):
    if not root.exists() and not root.is_symlink() and optional:
        return
    if root.is_symlink() or not root.is_dir():
        raise ValueError("missing scan scope")
    def fail(error):
        raise error
    for parent, dirs, names in os.walk(root, followlinks=False, onerror=fail):
        parent_path = Path(parent)
        for name in sorted(dirs):
            if (parent_path / name).is_symlink():
                raise ValueError("ambiguous directory")
        for name in sorted(names):
            path = parent_path / name
            if path.is_symlink() or not path.is_file():
                raise ValueError("ambiguous file")
            yield path


def read_text(path: Path) -> str:
    with path.open("rb") as f:
        data = f.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("file too large")
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    value = data.decode(encoding)
    if "\x00" in value:
        raise ValueError("unexpected binary")
    return value


def select(root: Path, scope: str):
    if scope == "public":
        yield from children(root / "web")
        yield from children(root / "content" / "blog")
    elif scope == "outreach":
        # Select the legacy check's exact target; never open other drafts.
        outbox = root / "outbox"
        if outbox.is_symlink() or (outbox.exists() and not outbox.is_dir()):
            raise ValueError("ambiguous outbox")
        if outbox.exists():
            with os.scandir(outbox) as entries:
                for e in entries:
                    if e.name.startswith("COLD_OUTREACH_") and e.name.endswith(".md"):
                        yield outbox / e.name
    elif scope == "templates":
        script_dir = root / "scripts"
        if script_dir.is_symlink() or not script_dir.is_dir():
            raise ValueError("missing templates scope")
        templates = sorted(script_dir.glob("*.plist.template"))
        if not templates:
            raise ValueError("missing templates")
        yield from templates
    elif scope == "secrets":
        yield from children(root / "web")
        yield from children(root / "outbox", optional=True)


def scan(root: Path, scope: str, rules: tuple[re.Pattern[str], ...]) -> int:
    matches = False
    seen = total_bytes = 0
    for p in select(root, scope):
        seen += 1
        if seen > MAX_FILES:
            raise ValueError("file count limit")
        if p.is_symlink() or not p.is_file():
            raise ValueError("ambiguous file")
        # Scan relative names as well as contents. Never print either.
        values = [normalized(p.relative_to(root).as_posix())]
        if p.suffix.lower() not in BINARY:
            total_bytes += p.stat().st_size
            if total_bytes > MAX_TREE_BYTES:
                raise ValueError("scan byte limit")
            value = normalized(read_text(p))
            values.append(value)
            if p.suffix.lower() in (".html", ".htm", ".svg", ".xml", ".md"):
                values.append(INLINE_MARKUP.sub("", value))
        matches |= any(rule.search(value) for rule in rules for value in values)
    if scope in ("public", "secrets") and not seen:
        raise ValueError("empty scan scope")
    return int(matches)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("scope", choices=SCOPES + ("all",))
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    ap.add_argument("--policy-file", type=Path, required=True)
    ap.add_argument("--fixture", action="store_true", required=True, help="public test policy only")
    args = ap.parse_args()
    try:
        with args.policy_file.open("rb") as stream:
            raw = stream.read(MAX_POLICY_BYTES + 1)
        policy = parse_policy(raw)
        del raw
        selected = SCOPES if args.scope == "all" else (args.scope,)
        status = max(scan(args.root, scope, policy[scope]) for scope in selected)
    except (OSError, ValueError, RecursionError):
        status = 2
    print(SAFE_MESSAGES[status])
    return status


if __name__ == "__main__":
    sys.exit(main())
