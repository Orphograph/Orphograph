"""Public read-only Streamable HTTP MCP endpoint at POST /mcp.

GET /mcp stays the human page. This route does not anchor, spend, or read
account credentials. Tools are the two office-record lookups already used by
the gated ChatGPT route. No client address is stored.
"""
from __future__ import annotations

import os
import re
import threading
import time

import chatgpt_remote

ROUTE = "/mcp"
HOST = "orphograph.com"
ORIGIN = "https://" + HOST
VERSION_HEADER = "MCP-Protocol-Version"
VARY = "Accept, MCP-Protocol-Version, Mcp-Session-Id, Last-Event-ID"
MCP_GET_HEADERS = (VERSION_HEADER, "Mcp-Session-Id", "Last-Event-ID")
SSE = "text/event-stream"
QVALUE = re.compile(r"(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)\Z")


def accepts(headers, media):
    """An explicit, positively weighted media type (not a wildcard)."""
    for line in headers.get_all("Accept", []):
        for item in line.split(","):
            name, *params = item.split(";")
            if name.strip().lower() != media:
                continue
            quality = [v.strip() for p in params for k, sep, v in (p.partition("="),)
                       if sep and k.strip().lower() == "q"]
            if not quality or (len(quality) == 1 and QVALUE.fullmatch(quality[0]) and float(quality[0]) > 0):
                return True
    return False


def is_transport_get(headers):
    return accepts(headers, SSE) or any(name in headers for name in MCP_GET_HEADERS)
SUPPORTED = ("2025-03-26", "2025-06-18", "2025-11-25")
SERVER_VERSION = "0.1.7"
REJECT_HEADERS = chatgpt_remote.REJECT_HEADERS


class HostedMCP:
    def __init__(self):
        self.gate = threading.BoundedSemaphore(8)
        self.lock = threading.Lock()
        self.left = 30.0
        self.last = time.monotonic()

    def take(self) -> bool:
        with self.lock:
            now = time.monotonic()
            self.left = min(30.0, self.left + (now - self.last) * 5)
            self.last = now
            if self.left < 1:
                return False
            self.left -= 1
            return True

    def handle(self, handler, lookup, security_headers, *, maintenance=False):
        def reply(status, payload=None, *, headers=()):
            raw = b"" if payload is None else chatgpt_remote.json_bytes(payload)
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

        if handler.path != ROUTE or not enabled():
            return reply(404)
        h = handler.headers
        # Permit non-browser HTTP clients without Origin. Do not trust proxy
        # or user-supplied forwarding headers as the origin or authority.
        if h.get_all("Host", []) != [HOST] or h.get_all("Origin", []) not in ([], [ORIGIN]):
            return reply(403)
        versions = h.get_all(VERSION_HEADER, [])
        if len(versions) > 1 or (versions and versions[0] not in SUPPORTED):
            return reply(400)
        if any(k.lower() in REJECT_HEADERS for k in h.keys()):
            return reply(400)
        if handler.command in ("GET", "HEAD") and not accepts(h, SSE):
            return reply(406)
        if handler.command != "POST":
            return reply(405, headers=(("Allow", "POST"),))
        if maintenance:
            return reply(503)
        if not self.take() or not self.gate.acquire(blocking=False):
            return reply(429, headers=(("Retry-After", "1"),))
        try:
            return self.post(handler, lookup, reply, versions[0] if versions else None)
        finally:
            self.gate.release()

    @staticmethod
    def post(handler, lookup, reply, version_header):
        h = handler.headers
        if len(h.get_all("Content-Type", [])) != 1 or h["Content-Type"].split(";")[0].strip().lower() != "application/json":
            return reply(415)
        if not (accepts(h, "application/json") and accepts(h, SSE)):
            return reply(406)
        if len(h.get_all("Content-Length", [])) != 1 or h.get("Transfer-Encoding") is not None:
            return reply(400)
        if not re.fullmatch(r"[0-9]{1,5}", h["Content-Length"]):
            return reply(400)
        n = int(h["Content-Length"])
        if not 1 <= n <= chatgpt_remote.BODY_LIMIT:
            return reply(413 if n > chatgpt_remote.BODY_LIMIT else 400)
        try:
            handler.connection.settimeout(3)
            raw = handler.rfile.read(n)
            if len(raw) != n:
                return reply(400)
            msg = chatgpt_remote.strict(raw)
        except (ValueError, OSError, RecursionError):
            return reply(400)
        if (type(msg) is not dict or not set(msg) <= {"id", "jsonrpc", "method", "params"}
                or msg.get("jsonrpc") != "2.0" or type(msg.get("method")) is not str
                or type(msg.get("params", {})) is not dict):
            return reply(400)
        method, params = msg["method"], msg.get("params", {})
        ident = msg.get("id")

        def error(code, message, status=200):
            return reply(status, {"jsonrpc": "2.0",
                                  "id": ident if type(ident) in (str, int) else None,
                                  "error": {"code": code, "message": message}})

        # No session state is assigned. Supported legacy requests without
        # a version header are treated as 2025-03-26; common methods use the
        # same wire shape for all three revisions.
        if "id" not in msg:
            return reply(202 if method == "notifications/initialized" else 400)
        if type(ident) not in (str, int):
            return error(-32600, "Invalid message identifier.", 400)
        if method == "initialize":
            requested = params.get("protocolVersion")
            if (type(requested) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", requested)
                    or (version_header is not None and version_header != requested)):
                return error(-32602, "Invalid initialize protocol version.", 400)
            version = requested if requested in SUPPORTED else SUPPORTED[-1]
            result = {"protocolVersion": version,
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "Orphograph", "version": SERVER_VERSION},
                      "instructions": (
                          "Read-only office record. A receipt can show that a SHA-256 "
                          "was committed by a time. It does not show authorship. "
                          "Bitcoin, Base, XRPL, and Ed25519 are not post-quantum."
                      )}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": chatgpt_remote.TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            if type(name) is not str or name not in (chatgpt_remote.STATUS, chatgpt_remote.MATCH):
                return error(-32602, "Unknown or unsupported tool.")
            result = chatgpt_remote.tool_call(lookup, name, params.get("arguments"))
        else:
            return error(-32601, "Method not found.")
        return reply(200, {"jsonrpc": "2.0", "id": ident, "result": result})


APP = HostedMCP()


def enabled() -> bool:
    """The public route is on unless an operator turns it off. It cannot spend."""
    return os.environ.get("ORPHO_HOSTED_MCP", "1") != "0"
