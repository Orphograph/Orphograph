"""AgentPeering-compatible A2A v0.3 public receipt reads, default off."""
import os
import re
import threading
import time
from uuid import uuid4

from chatgpt_remote import DIGEST, MATCH, RID, SCOPE, STATUS, json_bytes, strict, tool_call

CARD = "/.well-known/agent-card.json"
RPC = "/a2a"
PATHS = frozenset({CARD, RPC})
HOST = "orphograph.com"
ORIGIN = "https://" + HOST
DIRECT_DISCOVERY = ORIGIN + "/.well-known/x402"
DIRECT_ENDPOINT = ORIGIN + "/api/anchor/paid"
REGISTRY_ORIGIN = "https://agentpeering.com"
VERIFY = "verify_receipt"
STAMP = "bitcoin_timestamp_receipt"
MIMES = ["text/plain", "application/json"]
MAX_BODY = 4096
MARKER = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")
COMMAND = re.compile(r"(verify_receipt|bitcoin_timestamp_receipt) ([A-Za-z0-9_-]{1,64})(?: ([a-fA-F0-9]{64}))?\Z")
REJECT = {
    "authorization", "proxy-authorization", "cookie", "x-orpho-api-key",
    "x-pack-token", "payment-signature", "payment-required", "payment-response",
    "x-payment", "x-orpho-x402", "x-a2a-extensions", "a2a-extensions",
}
HELP = ("Use verify_receipt PUBLIC_RECEIPT_ID [SHA256] or "
        "bitcoin_timestamp_receipt PUBLIC_RECEIPT_ID_OR_SHA256. Only existing public receipts; "
        "no files, new anchors, private receipts or payments.")


def card():
    return {
        "name": "Orphograph",
        "description": ("Check public cryptographic receipt status, recorded Bitcoin attestation, or a "
                        "locally computed SHA-256 match. A2A is read-only and does not accept payment "
                        "or create receipts. Separate HTTP x402 discovery: " + DIRECT_DISCOVERY),
        "url": ORIGIN + RPC,
        "version": "0.1.0",
        "protocolVersion": "0.3.0",
        "preferredTransport": "JSONRPC",
        "documentationUrl": ORIGIN + "/docs/agents",
        "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": False},
        "defaultInputModes": MIMES, "defaultOutputModes": MIMES,
        "skills": [{
            "id": STAMP, "name": "Read recorded Bitcoin timestamp receipt status",
            "description": ("Read Orphograph's recorded Bitcoin attestation status for an existing public "
                            "receipt. Does not create receipts and is not an independent Bitcoin check. "
                            "New paid anchors are a separate HTTP x402 service at " + DIRECT_ENDPOINT
                            + "; fetch its advertised terms from " + DIRECT_DISCOVERY + "."),
            "tags": ["bitcoin", "timestamp", "public-receipt"],
            "examples": [STAMP + " PUBLIC_RECEIPT_ID", STAMP + " SHA256"],
        }, {
            "id": VERIFY, "name": "Verify a public receipt",
            "description": ("Check an existing public receipt or compare a locally computed SHA-256 to a "
                            "public single-file receipt. No uploads, private records, or authorship claims."),
            "tags": ["verification", "sha256", "public-receipt"],
            "examples": [VERIFY + " PUBLIC_RECEIPT_ID"],
        }],
    }


MESSAGE_FIELDS = {"kind", "role", "parts", "messageId", "contextId", "taskId",
                  "extensions", "referenceTaskIds", "metadata"}
BODY_FIELDS = {"message", "configuration", "metadata"}
CONFIG_FIELDS = {"acceptedOutputModes", "blocking", "historyLength", "pushNotificationConfig"}


class ProtocolError(ValueError):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg


def object_fields(o, allowed, required=frozenset()):
    return type(o) is dict and required <= o.keys() <= allowed


def opaque(s):
    return type(s) is str and MARKER.fullmatch(s) is not None


def no_metadata(value):
    return type(value) is dict and not value


def work(params, lookup):
    if not object_fields(params, BODY_FIELDS, {"message"}) or not no_metadata(params.get("metadata", {})):
        raise ProtocolError(-32602, "Expected a single stateless message.")
    m = params["message"]
    if (not object_fields(m, MESSAGE_FIELDS, {"role", "parts", "messageId"})
            or m["role"] != "user" or m.get("kind", "message") != "message" or not opaque(m["messageId"])
            or not no_metadata(m.get("metadata", {}))):
        raise ProtocolError(-32602, "Invalid message.")
    if m.get("taskId") is not None or m.get("referenceTaskIds", []) != []:
        raise ProtocolError(-32001, "No persistent tasks.")
    if m.get("extensions", []) != []:
        raise ProtocolError(-32004, "Extensions are not supported.")
    context = m.get("contextId")
    if context is not None and not opaque(context):
        raise ProtocolError(-32602, "Invalid context identifier.")
    config = params.get("configuration", {})
    if (not object_fields(config, CONFIG_FIELDS) or type(config.get("blocking", True)) is not bool
            or type(config.get("historyLength", 0)) is not int or not 0 <= config.get("historyLength", 0) <= 100):
        raise ProtocolError(-32602, "Invalid message configuration.")
    if config.get("pushNotificationConfig") is not None:
        raise ProtocolError(-32003, "Push notification is not supported.")
    modes = config.get("acceptedOutputModes", MIMES)
    if type(modes) is not list or not 1 <= len(modes) <= 8 or any(type(v) is not str for v in modes):
        raise ProtocolError(-32602, "Invalid output modes.")
    if not any(mime in modes for mime in MIMES):
        raise ProtocolError(-32005, "Incompatible output modes.")

    parts = m["parts"]
    if type(parts) is not list or len(parts) != 1 or type(parts[0]) is not dict:
        raise ProtocolError(-32602, "Expected one message part.")
    part = parts[0]
    if part.get("kind") == "text" and set(part) == {"kind", "text"} and type(part["text"]) is str:
        matched = COMMAND.fullmatch(part["text"].strip()) if len(part["text"]) <= 200 else None
        skill, rid, sha = matched.groups() if matched else (None, None, None)
        if skill == STAMP and sha is None and DIGEST.fullmatch(rid):
            rid, sha = None, rid
        prefer_text = "text/plain" in modes
    elif part.get("kind") == "data" and set(part) == {"kind", "data"} and object_fields(
            part["data"], {"skill", "receipt_id", "sha256_hex"}, {"skill"}):
        skill, rid, sha = (part["data"].get(field) for field in ("skill", "receipt_id", "sha256_hex"))
        if (("sha256_hex" in part["data"] and sha is None)
                or ("receipt_id" in part["data"] and rid is None)):
            raise ProtocolError(-32602, "Invalid receipt ID or digest.")
        prefer_text = "application/json" not in modes
    else:
        raise ProtocolError(-32005, "Use one text or structured data part. No files or URLs.")

    if skill is None and rid is None and part["kind"] == "text":
        result = {"status": "usage", "instructions": HELP, "scope": SCOPE}
    elif skill == STAMP and rid is None and type(sha) is str and DIGEST.fullmatch(sha):
        result = {"status": "separate_http_service", "scope": SCOPE,
                  "x402_discovery_url": DIRECT_DISCOVERY, "x402_endpoint_url": DIRECT_ENDPOINT,
                  "instructions": "A2A did not create a receipt or request payment. See standalone HTTP x402 discovery for current availability and terms."}
    else:
        if (skill not in (VERIFY, STAMP) or type(rid) is not str or not RID.fullmatch(rid)
                or (sha is not None and (skill != VERIFY or type(sha) is not str or not DIGEST.fullmatch(sha)))):
            raise ProtocolError(-32602, "Invalid receipt command.")
        args = {"receipt_id": rid}
        selection = STATUS
        if sha is not None:
            args["sha256_hex"], selection = sha, MATCH
        result = tool_call(lookup, selection, args)["structuredContent"]
        result.pop("receipt_id", None)
    reply = ({"kind": "text", "text": json_bytes(result).decode("ascii")} if prefer_text
             else {"kind": "data", "data": result})
    return {"kind": "message", "role": "agent", "messageId": str(uuid4()),
            "contextId": context or str(uuid4()), "parts": [reply]}


class Surface:
    def __init__(self, env):
        self.enabled = env.get("ORPHO_A2A_ENABLED") == "1"
        self.lock = threading.Lock()
        self.active = threading.BoundedSemaphore(4)
        self.burst = 16.0
        self.last = time.monotonic()

    def take(self):
        with self.lock:
            now = time.monotonic()
            self.burst = min(16, self.burst + (now-self.last)*2)
            self.last = now
            if self.burst < 1:
                return False
            self.burst -= 1
            return True

    def handle(self, h, lookup, security_headers, *, maintenance=False):
        headers = h.headers
        origin = headers.get_all("Origin", [])
        allowed_origin = origin == [REGISTRY_ORIGIN]

        def reply(status, payload=None, *, extra=()):
            raw = b"" if payload is None else json_bytes(payload)
            h.close_connection = True
            h.send_response(status)
            h.send_header("Connection", "close")
            h.send_header("Cache-Control", "no-store")
            h.send_header("Vary", "Origin")
            h.send_header("Content-Length", str(len(raw)))
            if payload is not None:
                h.send_header("Content-Type", "application/json")
            if allowed_origin and status not in (403, 404):
                h.send_header("Access-Control-Allow-Origin", REGISTRY_ORIGIN)
            for key, val in extra:
                h.send_header(key, val)
            security_headers(h)
            h.end_headers()
            if raw and h.command != "HEAD":
                h.wfile.write(raw)

        if not self.enabled or h.path not in PATHS:
            return reply(404)
        if (headers.get_all("Host", []) != [HOST] or origin not in ([], [ORIGIN], [REGISTRY_ORIGIN])
                or any(name.lower() in REJECT for name in headers.keys())):
            return reply(403)
        if maintenance:
            return reply(503)
        if h.command == "OPTIONS" and allowed_origin and h.path == RPC:
            blocked = headers.get_all("Access-Control-Request-Method", []) != ["POST"]
            asked = headers.get_all("Access-Control-Request-Headers", [])
            if blocked or len(asked) > 1 or (asked and asked[0].lower().strip() != "content-type"):
                return reply(403)
            return reply(204, extra=(("Access-Control-Allow-Methods", "POST"),
                                     ("Access-Control-Allow-Headers", "Content-Type")))
        if h.path == CARD:
            if h.command not in ("GET", "HEAD"):
                return reply(405, extra=(("Allow", "GET, HEAD"),))
            return reply(200, card())
        if h.command != "POST":
            return reply(405, extra=(("Allow", "POST"),))
        if not self.take() or not self.active.acquire(blocking=False):
            return reply(429, extra=(("Retry-After", "1"),))
        try:
            return self.request(h, lookup, reply)
        finally:
            self.active.release()

    @staticmethod
    def request(h, lookup, reply):
        ident = None

        def error(code, message):
            return reply(200, {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}})

        headers = h.headers
        content_type = headers.get_all("Content-Type", [])
        if len(content_type) != 1 or content_type[0].split(";")[0].strip().lower() != "application/json":
            return reply(415)
        lengths = headers.get_all("Content-Length", [])
        if (headers.get_all("Transfer-Encoding", []) or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,5}", lengths[0])):
            return reply(400)
        size = int(lengths[0])
        if not 1 <= size <= MAX_BODY:
            return reply(413 if size > MAX_BODY else 400)
        try:
            h.connection.settimeout(3)
            raw = h.rfile.read(size)
            if len(raw) != size:
                return reply(400)
            q = strict(raw)
        except (ValueError, OSError, RecursionError):
            return error(-32700, "Invalid JSON payload.")
        if object_fields(q, {"jsonrpc", "id", "method", "params"}, {"jsonrpc", "id", "method"}):
            req_id = q["id"]
            if opaque(req_id) or (type(req_id) is int and -(2**53)+1 <= req_id <= 2**53-1):
                ident = req_id
        if ident is None or q["jsonrpc"] != "2.0" or type(q["method"]) is not str:
            return error(-32600, "Invalid JSON-RPC request.")
        method = q["method"]
        if method in {"tasks/get", "tasks/cancel"}:
            return error(-32001, "No persistent tasks.")
        if method.startswith("tasks/pushNotificationConfig/"):
            return error(-32003, "Push notification is not supported.")
        if method in {"message/stream", "tasks/resubscribe"}:
            return error(-32004, "Streaming is not supported.")
        if method == "agent/getAuthenticatedExtendedCard":
            return error(-32007, "No authenticated extended agent card.")
        if method != "message/send":
            return error(-32601, "Unsupported method.")
        try:
            out = work(q.get("params"), lookup)
        except ProtocolError as exc:
            return error(exc.code, exc.msg)
        return reply(200, {"jsonrpc": "2.0", "id": ident, "result": out})


APP = Surface(os.environ)
