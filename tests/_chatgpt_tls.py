"""TLS edge stand-in for tests using the shared Orphograph server fixture."""
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import ssl
import subprocess
import threading
from urllib.parse import urlsplit

HOST = "orphograph.com"
OLD = "2025-11-25"

class DirectTls(http.client.HTTPSConnection):
    def connect(self):
        self.sock = self._context.wrap_socket(socket.create_connection(("127.0.0.1", self.port), self.timeout),
                                              server_hostname=self.host)


def request(port, context, method, path, q=None, headers=None, raw=None, *, human_page=False):
    defaults = ({"Accept": "text/html"} if human_page else
                {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                 "MCP-Protocol-Version": OLD})
    h = {"Host": HOST, **defaults, **(headers or {})}
    box = DirectTls(HOST, port, timeout=5, context=context)
    try:
        box.request(method, path, raw if raw is not None else json.dumps(q).encode() if q is not None else None,
                    headers=h)
        response = box.getresponse()
        return response.status, dict(response.headers), response.read()
    finally:
        box.close()


class Proxy(BaseHTTPRequestHandler):
    def log_message(self, *unused):
        pass

    def forward(self):
        # A test stand-in for a platform TLS terminator. Outer Host is
        # simplified here; it does not affect the application's own check.
        if self.headers.get_all("Host", []) != [HOST]:
            self.send_error(421)
            return
        upstream = http.client.HTTPConnection("127.0.0.1", self.server.app_port, timeout=4)
        try:
            n = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(n) if n else None
            # Scrub spoofed forwarding, do not depend on it as authorization.
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in {"connection", "forwarded", "x-forwarded-for",
                                            "x-forwarded-proto", "x-forwarded-host", "x-forwarded-port"}}
            headers["X-Forwarded-Proto"] = "https"
            upstream.request(self.command, self.path, raw, headers)
            r = upstream.getresponse()
            body = r.read()
            self.send_response_only(r.status)
            for k, v in r.getheaders():
                if k.lower() not in {"connection", "transfer-encoding"}:
                    self.send_header(k, v)
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)
        finally:
            upstream.close()

    do_GET = do_HEAD = do_POST = do_OPTIONS = do_DELETE = forward


@contextmanager
def proxy_for(tmp, base):
    cert, private_key = tmp / "tls.pem", tmp / "tls.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(private_key), "-out", str(cert), "-days", "3",
                    "-subj", "/CN=orphograph.com", "-addext", "subjectAltName=DNS:orphograph.com"],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, private_key)
    client_ctx = ssl.create_default_context(cafile=str(cert))
    app_port = urlsplit(base).port
    edge = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    edge.app_port = app_port
    try:
        edge.socket = server_ctx.wrap_socket(edge.socket, server_side=True)
        worker = threading.Thread(target=edge.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        worker.start()
        try:
            yield edge.server_port, client_ctx
        finally:
            edge.shutdown()
            worker.join(3)
    finally:
        edge.server_close()
