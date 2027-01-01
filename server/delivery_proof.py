"""Bounded delivery-proof v1. Data only. No fetching, custody or settlement.
RFC 8785 restricted JSON subset: UTF-8 scalars, exact safe integers, strings,
null and booleans; floating point, duplicate keys, and unsafe integers refused.
No trust, signature, timestamp, payment, or delivery verification is implied.
"""

import hashlib, json, re, base64
import _ed25519
from datetime import datetime

MAX_BYTES = 131072
MAX_DEPTH = 16
MAX_ITEMS = 2048
MAX_INT = 2**53 - 1
HEX = re.compile(r"^[0-9a-f]{64}$")
IDENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
ATOMIC = re.compile(r"^(0|[1-9][0-9]{0,77})$")
DECIMAL = re.compile(r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,16})?$")


class Invalid(ValueError):
    pass


def require(cond, reason):
    if not cond:
        raise Invalid(reason)


def pairs(items):
    out = {}
    for key, val in items:
        require(key not in out, "duplicate key")
        out[key] = val
    return out


def reject_num(_):
    raise Invalid("unsupported number")


def parse(raw):
    require(type(raw) is bytes and 0 < len(raw) <= MAX_BYTES, "payload size")
    try:
        obj = json.loads(
            raw.decode("utf-8", "strict"),
            object_pairs_hook=pairs,
            parse_float=reject_num,
            parse_constant=reject_num,
        )
    except (UnicodeError, ValueError, RecursionError) as e:
        raise Invalid("invalid JSON") from e
    canonical(obj)
    return obj


def canonical(obj):
    nodes = 0

    def encode(v, depth):
        nonlocal nodes
        nodes += 1
        require(depth <= MAX_DEPTH and nodes <= MAX_ITEMS, "complexity")
        t = type(v)
        if v is None:
            return "null"
        if t is bool:
            return "true" if v else "false"
        if t is int:
            require(abs(v) <= MAX_INT, "unsafe integer")
            return str(v)
        if t is str:
            try:
                v.encode("utf-8", "strict")
            except UnicodeError as e:
                raise Invalid("invalid Unicode") from e
            return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
        if t is list:
            return "[" + ",".join(encode(x, depth + 1) for x in v) + "]"
        if t is dict:
            require(all(type(k) is str for k in v), "nonstring key")
            try:
                keys = sorted(v, key=lambda k: k.encode("utf-16-be", "strict"))
            except UnicodeError as e:
                raise Invalid("invalid Unicode key") from e
            return (
                "{"
                + ",".join(
                    encode(k, depth + 1) + ":" + encode(v[k], depth + 1) for k in keys
                )
                + "}"
            )
        raise Invalid("unsupported type")

    try:
        result = encode(obj, 0).encode("utf-8")
    except RecursionError as e:
        raise Invalid("complexity") from e
    require(len(result) <= MAX_BYTES, "canonical size")
    return result


def digest(o):
    return hashlib.sha256(canonical(o)).hexdigest()


def fields(o, *keys):
    require(type(o) is dict and set(o) == set(keys), "unexpected/missing fields")


def ident(v):
    require(type(v) is str and IDENT.fullmatch(v) is not None, "identifier")


def sha(v):
    require(type(v) is str and HEX.fullmatch(v) is not None, "digest")


def path(v):
    require(
        type(v) is str
        and 0 < len(v) <= 256
        and "\\" not in v
        and ":" not in v
        and not any(ord(c) < 32 or ord(c) == 127 for c in v)
        and all(p not in ("", ".", "..") for p in v.split("/")),
        "path",
    )


def size(v):
    require(type(v) is int and 0 <= v <= MAX_INT, "size")


def filelist(xs, media=False):
    require(type(xs) is list and 0 < len(xs) <= 100, "file count")
    seen = set()
    for x in xs:
        fields(
            x,
            *(
                ["path", "sha256", "size_bytes", "media_type"]
                if media
                else ["path", "sha256", "size_bytes"]
            ),
        )
        path(x["path"])
        sha(x["sha256"])
        size(x["size_bytes"])
        require(x["path"] not in seen, "duplicate path")
        seen.add(x["path"])
        if media:
            require(
                type(x["media_type"]) is str
                and bool(
                    re.fullmatch(
                        r"[A-Za-z0-9.+-]{1,64}/[A-Za-z0-9.+-]{1,64}", x["media_type"]
                    )
                ),
                "media type",
            )
    return seen


def instant(s):
    require(
        type(s) is str
        and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", s),
        "utc",
    )
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise Invalid("utc") from exc


def payment(p, reference=False):
    if p is None:
        return
    keys = ["rail", "network", "asset", "issuer", "amount", "payee"]
    if reference:
        keys.extend(["transaction", "event"])
    fields(p, *keys)
    for k in keys:
        if k not in ("amount", "issuer"):
            ident(p[k])
    a = p["amount"]
    require(type(a) is str and any(c in "123456789" for c in a), "amount")
    if p["rail"] == "base_x402":
        require(
            p["network"] == "eip155:8453"
            and p["issuer"] is None
            and ATOMIC.fullmatch(a),
            "base",
        )
    else:
        ident(p["issuer"])
        require(
            p["rail"] == "xrpl_x402"
            and p["network"] == "xrpl:0"
            and DECIMAL.fullmatch(a),
            "xrpl",
        )


def payment_state(expected, ref, observation):
    # Only an independently sourced, final event may establish a match.
    # The caller's reference never supplies its own observation.
    if ref is None:
        return "not_supplied"
    if observation is None:
        return "unknown"
    payment(observation, True)
    if any(
        observation[k] != ref[k] for k in ("rail", "network", "transaction", "event")
    ):
        return "unknown"
    if expected is None or any(ref[k] != v for k, v in expected.items()):
        return "observed_mismatch"
    return "observed_match" if observation == ref else "observed_mismatch"


def criteria(cs, paths):
    require(type(cs) is list and len(cs) <= 100, "criteria")
    for c in cs:
        require(
            type(c) is dict and type(c.get("path")) is str and c["path"] in paths,
            "target",
        )
        t = c.get("type")
        if t == "size_range":
            fields(c, "type", "path", "min_bytes", "max_bytes")
            size(c["min_bytes"])
            size(c["max_bytes"])
            require(c["min_bytes"] <= c["max_bytes"], "range")
        elif t == "magic_bytes":
            fields(c, "type", "path", "hex")
            require(
                type(c["hex"]) is str
                and re.fullmatch("(?:[0-9a-f]{2}){1,128}", c["hex"]),
                "magic",
            )
        elif t == "json_schema":
            # Deliberately limited JSON Schema vocabulary; no URLs or regex.
            fields(c, "type", "path", "schema")
            schema = c["schema"]
            fields(schema, "type", "required")
            require(
                schema["type"] == "object"
                and type(schema["required"]) is list
                and 0 < len(schema["required"]) <= 32
                and all(type(k) is str and k for k in schema["required"])
                and len(set(schema["required"])) == len(schema["required"]),
                "object schema",
            )
        else:
            fields(c, "type", "path")
            require(t == "json_parses", "criterion")


def optional(obj, required, allowed):
    require(
        type(obj) is dict and set(required) <= set(obj) <= set(required) | set(allowed),
        "fields",
    )


def inspect_request(raw, *, observe=lambda ref: None):
    x = parse(raw)
    fields(x, "schema", "order", "delivery", "payment_reference")
    require(
        x["schema"] == "orphograph.delivery-proof-request/v1",
        "UNSUPPORTED_SCHEMA_VERSION",
    )
    o = x["order"]
    d = x["delivery"]
    optional(
        o,
        ["order_id", "attempt_id", "source", "terms"],
        ["revision", "pinned_order_sha256"],
    )
    optional(
        d,
        ["mode", "manifest", "observed_files"],
        ["inline_files", "pinned_manifest_sha256"],
    )
    require(o["source"] == "buyer_asserted", "source")
    terms = o["terms"]
    optional(
        terms,
        ["files", "criteria", "expected_signer"],
        ["expected_payment", "not_before", "not_after"],
    )
    paths = filelist(terms["files"])
    criteria(terms["criteria"], paths)
    expected = terms.get("expected_payment")
    payment(expected)
    ref = x["payment_reference"]
    payment(ref, True)
    require(not ref or expected is not None, "payment must be pinned")
    m = d["manifest"]
    fields(m, "payload", "signature")
    p = m["payload"]
    sig = m["signature"]
    optional(p, ["order_id", "attempt_id", "files", "created_at"], ["revision"])
    fields(sig, "alg", "signer", "value")
    require(sig["alg"] == "ed25519", "signature algorithm")
    for key in (sig["signer"], terms["expected_signer"]):
        sha(key)
    require(
        type(sig["value"]) is str and re.fullmatch("[0-9a-f]{128}", sig["value"]),
        "signature",
    )
    filelist(p["files"], True)
    filelist(d["observed_files"])
    order_hash = digest({k: v for k, v in o.items() if k != "pinned_order_sha256"})
    manifest_hash = digest(p)
    reasons = []

    def fail(code, name=None):
        reason = {"code": code, "severity": "fatal"}
        if name is not None:
            reason["path_sha256"] = digest(name)
        if reason not in reasons:
            reasons.append(reason)

    for pin, value, reason in [
        (o.get("pinned_order_sha256"), order_hash, "ORDER_HASH_MISMATCH"),
        (d.get("pinned_manifest_sha256"), manifest_hash, "MANIFEST_HASH_MISMATCH"),
    ]:
        if pin is not None:
            sha(pin)
            if pin != value:
                fail(reason)
    for k, code in [
        ("order_id", "ORDER"),
        ("attempt_id", "ATTEMPT"),
        ("revision", "ORDER"),
    ]:
        if k == "revision" and k not in o and k not in p:
            continue
        require(k in o and k in p, "revision")
        ident(o[k])
        ident(p[k])
        if o[k] != p[k]:
            fail("MANIFEST_" + code + "_MISMATCH")
    created = instant(p["created_at"])
    start = instant(terms.get("not_before", "0001-01-01T00:00:00Z"))
    end = instant(terms.get("not_after", "9999-12-31T23:59:59Z"))
    require(start <= end, "window")
    if not start <= created <= end:
        fail("MANIFEST_TIME_OUT_OF_WINDOW")
    if sig["signer"] != terms["expected_signer"]:
        fail("MANIFEST_SIGNER_MISMATCH")
    if not _ed25519.checkvalid(
        bytes.fromhex(sig["value"]),
        bytes.fromhex(manifest_hash),
        bytes.fromhex(sig["signer"]),
    ):
        fail("MANIFEST_SIGNATURE_INVALID")

    def index(xs):
        return {i["path"]: i for i in xs}

    expected_files = index(terms["files"])
    observed = index(d["observed_files"])
    for found in [index(p["files"]), observed]:
        for name in sorted(paths - found.keys()):
            fail("FILE_MISSING", name)
        for name in sorted(found.keys() - paths):
            fail("FILE_UNEXPECTED", name)
        for name in sorted(found.keys() & paths):
            for field, code in [
                ("sha256", "FILE_HASH_MISMATCH"),
                ("size_bytes", "FILE_SIZE_MISMATCH"),
            ]:
                if found[name][field] != expected_files[name][field]:
                    fail(code, name)
    inline = d.get("inline_files", {})
    require(
        type(inline) is dict
        and set(inline) <= observed.keys()
        and (
            (d["mode"] == "hash_only" and not inline)
            or (d["mode"] == "inline" and inline)
        ),
        "mode",
    )
    supplied = {}
    for name, b64 in inline.items():
        require(type(b64) is str, "base64")
        try:
            data = base64.b64decode(b64, validate=True)
        except ValueError as e:
            raise Invalid("base64") from e
        supplied[name] = data
        if hashlib.sha256(data).hexdigest() != observed[name]["sha256"]:
            fail("FILE_HASH_MISMATCH", name)
        if len(data) != observed[name]["size_bytes"]:
            fail("FILE_SIZE_MISMATCH", name)
    for c in terms["criteria"]:
        name = c["path"]
        t = c["type"]
        data = supplied.get(name)
        if t == "size_range":
            if name not in observed:
                continue
            ok = c["min_bytes"] <= observed[name]["size_bytes"] <= c["max_bytes"]
        elif data is None:
            fail("CONTENT_UNAVAILABLE", name)
            continue
        elif t == "magic_bytes":
            ok = data.startswith(bytes.fromhex(c["hex"]))
        else:
            try:
                # Validate inline UTF-8 JSON syntax without canonicalizing the content.
                # No conversion to floats, schema fetching or executable validators.
                doc = json.loads(
                    data.decode("utf-8"),
                    parse_float=str,
                    parse_int=str,
                    parse_constant=reject_num,
                    object_pairs_hook=pairs,
                )
                ok = t == "json_parses" or (
                    type(doc) is dict and all(k in doc for k in c["schema"]["required"])
                )
            except (ValueError, RecursionError):
                ok = False
        if not ok:
            fail("CONTENT_CHECK_FAILED", name)
    state = payment_state(expected, ref, observe(ref.copy()) if ref else None)
    if ref and (
        any(ref[k] != v for k, v in expected.items()) or state == "observed_mismatch"
    ):
        fail("PAYMENT_REFERENCE_MISMATCH")
    return x, dict(
        schema="orphograph.delivery-proof-record/v1",
        ruleset="delivery-proof-rules/v1",
        order_source=o["source"],
        order_sha256=order_hash,
        delivery_sha256=manifest_hash,
        observed_sha256=digest(d["observed_files"]),
        request_sha256=digest(x),
        criteria_sha256=digest(terms["criteria"]),
        payment_reference_sha256=digest(ref) if ref else None,
        payment_state=state,
        verdict="reject" if reasons else "accept",
        reasons=reasons,
    )
