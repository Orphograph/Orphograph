"""Default-off read-only ChatGPT MCP route, in the existing Orphograph app."""
import base64
from datetime import datetime
import hmac
import json
import re
import os
import threading
import time
from typing import Callable

OLD = "2025-11-25"
CURRENT = "2026-07-28"
RID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
DIGEST = re.compile(r"[a-fA-F0-9]{64}\Z")
BODY_LIMIT = 8_192
ROUTE = "/chatgpt/mcp"
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?[.])*orphograph[.]com\Z")
HOSTED_ORIGINS = {"https://chatgpt.com", "https://chat.openai.com"}
REJECT_HEADERS = {"authorization", "cookie", "proxy-authorization", "x-orpho-api-key", "x-pack-token",
                  "payment-signature", "x-payment", "payment-required", "x-orpho-x402"}
SCOPE = "OFFICE_RECORD_ONLY_NOT_INDEPENDENT_BITCOIN_OR_AUTHORSHIP_VERIFICATION"
STATUS = "orphograph_verify_receipt"
MATCH = "orphograph_verify_output"
HINTS = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True, "idempotentHint": True}


def strict(raw):
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise ValueError("duplicate")
            out[k] = v
        return out

    def reject(_):
        raise ValueError("nonfinite")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=reject)


def header_name(values):
    if len(values) != 1:
        return None
    val = values[0]
    if val.startswith("=?base64?") and val.endswith("?="):
        try:
            if len(val) > 256:
                return None
            return base64.b64decode(val[9:-2], validate=True).decode("utf-8")
        except (ValueError, UnicodeError):
            return None
    return val


def json_bytes(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def obj_schema(props, required):
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


ID_ARG = {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$",
          "description": "ID of a receipt the user knows is public; never pass a private receipt."}
SHA_ARG = {"type": "string", "pattern": "^[a-fA-F0-9]{64}$",
           "description": "Exact SHA-256 digest computed on your device. Do not include text, salt or a path."}
OUTPUT = obj_schema({"status": {"type": "string", "enum": [
    "ok", "receipt_unavailable", "office_unavailable", "invalid_input", "unsupported_receipt_kind"]},
    "receipt_id": {"type": "string"}, "scope": {"const": SCOPE, "type": "string"},
    "recorded_bitcoin_status": {"type": "string", "enum": [
        "recorded_attestation", "pending", "no_usable_proof", "inconsistent", "unavailable"]},
    "match": {"type": "boolean"}}, ["status", "scope"])
TOOLS = [{
    "name": STATUS, "title": "Look up a public Orphograph receipt",
    "description": (
        "Look up what Orphograph recorded for one public receipt ID, including whether "
        "its Bitcoin timestamp is still pending or an attestation has been recorded. "
        "Use when someone gives you an Orphograph receipt ID or link and asks whether "
        "it is real or finished. This reads Orphograph's own record. It does not check "
        "the Bitcoin chain or say who made the file. For an independent check, run an "
        "OpenTimestamps client on the receipt's .ots file."
    ),
    "inputSchema": obj_schema({"receipt_id": ID_ARG}, ["receipt_id"]),
    "outputSchema": OUTPUT, "annotations": HINTS,
}, {
    "name": MATCH, "title": "Check content against a public receipt",
    "description": (
        "Check whether a file or output you received matches a public single-file "
        "Orphograph receipt. Compute the SHA-256 of the exact bytes yourself and pass "
        "the hex digest with the receipt ID; the content itself is never sent. Returns "
        "whether the digest matches what Orphograph recorded. It does not check the "
        "Bitcoin chain, folder or salted receipts, or who made the content."
    ),
    "inputSchema": obj_schema({"receipt_id": ID_ARG, "sha256_hex": SHA_ARG}, ["receipt_id", "sha256_hex"]),
    "outputSchema": OUTPUT, "annotations": HINTS,
}]


def recorded_status(record):
    pinned = record.get("calendars_pinned_ok")
    valid = record.get("calendars_ok")
    announced = record.get("bitcoin_attested")
    timestamp = record.get("btc_pinned_at")
    if type(pinned) is not int or type(valid) is not int or type(announced) is not bool:
        return "unavailable"
    if (not 0 <= pinned <= valid <= 1_000 or (pinned > 0) != announced
            or bool(timestamp) != announced or (timestamp is not None and type(timestamp) is not str)):
        return "inconsistent"
    if announced:
        try:
            if datetime.fromisoformat(timestamp).utcoffset() is None:
                return "inconsistent"
        except ValueError:
            return "inconsistent"
    return "recorded_attestation" if announced else ("pending" if valid else "no_usable_proof")


def tool_call(lookup, name, args):
    fields = {"receipt_id"} if name == STATUS else {"receipt_id", "sha256_hex"}
    if (type(args) is not dict or set(args) != fields
            or type(args["receipt_id"]) is not str or not RID.fullmatch(args["receipt_id"])
            or (name == MATCH and (type(args["sha256_hex"]) is not str or not DIGEST.fullmatch(args["sha256_hex"])))):
        out = {"status": "invalid_input"}
    else:
        rid = args["receipt_id"]
        state, record = public_record(lookup, rid)
        out = {"status": state}
        if state == "ok":
            if name == STATUS:
                out.update(receipt_id=rid, recorded_bitcoin_status=recorded_status(record))
            elif record.get("kind") not in (None, "single", "file"):
                out["status"] = "unsupported_receipt_kind"
            elif type(record.get("hash_hex")) is not str or not DIGEST.fullmatch(record["hash_hex"]):
                out["status"] = "office_unavailable"
            else:
                out.update(receipt_id=rid, match=hmac.compare_digest(args["sha256_hex"].lower(),
                                                                     record["hash_hex"].lower()))
    out["scope"] = SCOPE
    return {"content": [{"type": "text", "text": json_bytes(out).decode()}], "structuredContent": out,
            "isError": out["status"] != "ok"}


def public_record(lookup, rid):
    # Never use the authenticated owner view, upstream fallback or analytics.
    try:
        record = lookup(rid)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return "office_unavailable", None
    if type(record) is not dict or record.get("receipt_id") != rid:
        return "office_unavailable", None
    if record.get("found") is not True or record.get("private") is not False:
        return "receipt_unavailable", None
    return "ok", record


class ReadOnlyMCP:
    def __init__(self, environ):
        candidate = environ.get("ORPHO_CHATGPT_MCP_HOST", "")
        self.host = candidate if (environ.get("ORPHO_CHATGPT_MCP") == "1"
                                  and len(candidate) <= 253 and HOST.fullmatch(candidate)) else None
        self.gate = threading.BoundedSemaphore(8)
        self.lock = threading.Lock()
        self.left = 24.0
        self.last = time.monotonic()

    def take(self):
        with self.lock:
            now = time.monotonic()
            self.left = min(24, self.left + (now - self.last) * 4)
            self.last = now
            if self.left < 1:
                return False
            self.left -= 1
            return True

    def handle(self, handler, lookup: Callable, security_headers: Callable, *, maintenance=False):
        # Requests are HTTPS-terminated by the same app's approved platform
        # proxy. Never trust X-Forwarded-* as proof of TLS, identity or quota.
        def reply(status, payload=None, *, headers=()):
            raw = b"" if payload is None else json_bytes(payload)
            handler.close_connection = True
            handler.send_response(status)
            handler.send_header("Connection", "close")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Length", str(len(raw)))
            if payload is not None:
                handler.send_header("Content-Type", "application/json")
            for name, value in headers:
                handler.send_header(name, value)
            security_headers(handler)
            handler.end_headers()
            if raw and handler.command != "HEAD":
                handler.wfile.write(raw)

        if not self.host or handler.path != ROUTE:
            return reply(404)
        h = handler.headers
        if h.get_all("Host", []) != [self.host] or len(h.get_all("Origin", [])) > 1:
            return reply(403)
        if h.get("Origin") not in {None, "https://" + self.host, *HOSTED_ORIGINS}:
            return reply(403)
        if any(k.lower() in REJECT_HEADERS for k in h.keys()):
            return reply(400)
        if handler.command != "POST":
            return reply(405, headers=(("Allow", "POST"),))
        if maintenance:
            return reply(503)
        if not self.take() or not self.gate.acquire(blocking=False):
            return reply(429, headers=(("Retry-After", "1"),))
        try:
            return self.post(handler, lookup, reply)
        finally:
            self.gate.release()

    @staticmethod
    def post(handler, lookup, reply):
        h = handler.headers
        if len(h.get_all("Content-Type", [])) != 1 or h["Content-Type"].split(";")[0].strip() != "application/json":
            return reply(415)
        accepts = {m.split(";")[0].strip() for m in h.get("Accept", "").split(",")}
        if not {"application/json", "text/event-stream"} <= accepts:
            return reply(406)
        if len(h.get_all("Content-Length", [])) != 1 or h.get("Transfer-Encoding") is not None:
            return reply(400)
        if not re.fullmatch(r"[0-9]{1,5}", h["Content-Length"]):
            return reply(400)
        n = int(h["Content-Length"])
        if not 1 <= n <= BODY_LIMIT:
            return reply(413 if n > BODY_LIMIT else 400)
        try:
            handler.connection.settimeout(3)
            msg = strict(handler.rfile.read(n))
        except (ValueError, OSError, RecursionError):
            return reply(400)
        if (type(msg) is not dict or not set(msg) <= {"id", "jsonrpc", "method", "params"}
                or msg.get("jsonrpc") != "2.0" or type(msg.get("method")) is not str
                or type(msg.get("params", {})) is not dict):
            return reply(400)
        method, params = msg["method"], msg.get("params", {})
        version = h.get("MCP-Protocol-Version")
        ident = msg.get("id")

        def error(code, message, status=200, data=None):
            payload = {"code": code, "message": message}
            if data is not None:
                payload["data"] = data
            return reply(status, {"jsonrpc": "2.0", "id": ident if type(ident) in (str, int) else None,
                                  "error": payload})

        if len(h.get_all("MCP-Protocol-Version", [])) > 1:
            return error(-32020, "Invalid protocol header.", 400)
        if version == CURRENT:
            meta = params.get("_meta")
            if (type(meta) is not dict or meta.get("io.modelcontextprotocol/protocolVersion") != CURRENT
                    or type(meta.get("io.modelcontextprotocol/clientCapabilities")) is not dict
                    or h.get_all("Mcp-Method", []) != [method]
                    or (method == "tools/call" and (type(params.get("name")) is not str
                         or header_name(h.get_all("Mcp-Name", [])) != params["name"]))):
                return error(-32020, "Mismatched MCP metadata.", 400)
        elif version not in (None, OLD) or (version is None and method != "initialize"):
            requested = version if version and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version) else ""
            return error(-32022, "Unsupported or missing MCP version.", 400,
                         {"supported": [CURRENT, OLD], "requested": requested})
        if "id" not in msg:
            return reply(202 if method == "notifications/initialized" and version == OLD else 400)
        if type(ident) not in (str, int):
            return error(-32600, "Invalid message identifier.", 400)
        if method == "initialize" and version != CURRENT:
            result = {"protocolVersion": OLD, "serverInfo": {"name": "Orphograph", "version": "0.1.0"},
                      "capabilities": {"tools": {"listChanged": False}}}
        elif method == "server/discover" and version == CURRENT:
            result = {"supportedVersions": [CURRENT, OLD], "capabilities": {"tools": {}},
                      "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "Orphograph", "version": "0.1.0"}},
                      "ttlMs": 0, "cacheScope": "public"}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            if set(params) - {"name", "arguments", "_meta"} or type(name) is not str or name not in (STATUS, MATCH):
                return error(-32602, "Unknown or unsupported receipt tool.")
            result = tool_call(lookup, name, params.get("arguments"))
        else:
            return error(-32601, "Method not found.", 404 if version == CURRENT else 200)
        if version == CURRENT:
            result = {"resultType": "complete", **result}
        return reply(200, {"jsonrpc": "2.0", "id": ident, "result": result})


APP = ReadOnlyMCP(os.environ)
