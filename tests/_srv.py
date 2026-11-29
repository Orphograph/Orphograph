"""_srv.py — ONE correct way to spin a server in a test.

Written 2026-08-25 after three separate defects traced to eleven hand-copied
server fixtures that had each drifted:

  * PORT REUSE RACE. `_free_port()` binds :0 and closes, so calling it twice
    can hand back the SAME port and the second server fails to bind. Twenty-one
    test files carry a copy of that helper. First fix: reserve every port at
    once, holding the sockets, and release them together. That still left the
    window between releasing a port and the server binding it, which failed
    the deploy of #275 on 2026-09-27. Fix now: the server binds port 0 itself
    and prints the port it got; spin() reads it from that server's own log.

  * STARTUP DEADLINE TOO SHORT. Copies used 10s or 15s. With eleven fixtures
    the suite times out under load, which reads as a product failure. Fix: one
    deadline, tuned in one place.

  * STDERR THROWN AWAY — the expensive one. Seven copies pass
    `stderr=subprocess.DEVNULL`, so a server that CRASHES on boot reports only
    "server did not start". A real crash-on-boot race in _seed_sample_receipt
    (FileExistsError when two processes share ORPHO_DATA_DIR) hid behind that
    message until the output was captured by hand. Fix: always capture, and
    put the server's own last words in the failure message.

Use `spin(tmp_path, n=1)` and get back bases you can hit. Anything a specific
test needs beyond this belongs in that test, not in another copy of this.
"""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
APP = REPO_ROOT / "server" / "app.py"
TEST_SERVER = REPO_ROOT / "tests" / "_run_server.py"

STARTUP_TIMEOUT_SEC = 45
_TAIL_CHARS = 1500
# app.main writes this only after its bind succeeds, with the port it got.
_LISTENING = re.compile(r"orphograph listening on http://[^\s:]+:(\d+)\n")

# base URL -> log path of the server spun on it, so a request that finds the
# server gone can say what the server said last.
_LOG_BY_BASE: dict[str, Path] = {}


class ServerGone(RuntimeError):
    """A spun server stopped answering. The message carries its log tail."""


def reserve_ports(n: int) -> list[int]:
    """N distinct free ports. Reserved together so two calls cannot collide."""
    holders = [socket.socket() for _ in range(n)]
    try:
        for h in holders:
            h.bind(("127.0.0.1", 0))
        ports = [h.getsockname()[1] for h in holders]
    finally:
        for h in holders:
            h.close()
    assert len(set(ports)) == n, f"port collision: {ports}"
    return ports


def base_env(data_dir: str | os.PathLike, port: int, **extra: str) -> dict:
    env = {
        **os.environ,
        "PORT": str(port),
        "HOST": "127.0.0.1",
        "ORPHO_DATA_DIR": str(data_dir),
        "ORPHO_COOKIE_SECURE": "0",
        # NO OFFLINE-CALENDAR KNOB EXISTS. This fixture used to set
        # ORPHO_OFFLINE_CALENDARS=1, which NOTHING in the product reads
        # (verified 2026-08-26 across 161 shipped files). engine.CALENDARS is
        # a hardcoded list of five real OpenTimestamps URLs with no env
        # override, so any test that anchors through this fixture SUBMITS
        # OVER THE NETWORK to third-party public calendars: about 3s per
        # anchor, and flaky whenever they are slow. That is a live
        # constraint on the suite, not a setting. Adding an override touches
        # DOCTRINE.md's five-calendar code invariant, so it is a founder
        # decision, not a test-side fix.
        # Default generous: a rate-limited response is the LIMITER's verdict,
        # not the handler's, and a test that cannot tell them apart is vacuous.
        "RATE_LIMIT_PER_DAY": "100000",
        # Pinned for the same reason: an inherited value would move the
        # checkout ceiling the budget tests assert exactly.
        "CHECKOUT_RATE_PER_HOUR": "10",
        **extra,
    }
    env.pop("RESEND_API_KEY", None)
    return env


def spin(data_dir: str | os.PathLike, n: int = 1, *,
         stub_calendars: bool = False, fail_calendars: str = "",
         stub_stripe: bool = False, arm_lightning: bool = False, capture_mail: bool = False,
         egress_guard: bool = False, **env_extra: str):
    """Start n server processes on one data dir. Yields (bases, procs, logs).

    Caller is responsible for stopping them; `server_processes` below does it.

    `fail_calendars` (only meaningful with `stub_calendars`) is a
    comma-separated list of short calendar tokens — "a", "b", "alice",
    "finney", "btc" — the stub refuses. Default "" keeps every existing
    caller's behaviour: all five accept.

    `stub_stripe` (also needs `stub_calendars`) records every Stripe API call
    in <data_dir>/stub_stripe_calls.jsonl instead of sending it; see
    tests/_run_server.py for how a test makes those calls fail.

    `arm_lightning` (also needs `stub_calendars`) lifts the retirement of the
    Lightning rail in the spun process only, for the tests of the armed code.
    Lightning secrets still have to be passed as env, as before.
    `capture_mail` (also needs `stub_calendars`) records every email the
    mailer would send in <data_dir>/stub_mail_sent.jsonl, full text included,
    instead of sending it; see tests/_run_server.py.
    `egress_guard` (also needs `stub_calendars`) refuses every connection and
    name lookup for a host other than this machine, from anywhere in the
    process, and records each in <data_dir>/stub_egress_blocked.jsonl.
    """
    procs, starting = [], []
    for i in range(n):
        # Named for its port once the server has one (see _bound_port).
        log_path = Path(data_dir) / f"server-starting-{os.getpid()}-{i}.log"
        lf = open(log_path, "w")
        starting.append((log_path, lf))
        command = [sys.executable, str(APP)]
        if stub_calendars:
            # A test-harness process patch, not a product environment knob.
            # The handler, request parsing, engine persistence and response
            # serialization remain real; only third-party calendar I/O is
            # replaced with a valid deterministic acceptance body.
            command = [sys.executable, str(TEST_SERVER), "--stub-calendars"]
            if fail_calendars:
                command += ["--fail-calendars", fail_calendars]
            if stub_stripe:
                command += ["--stub-stripe"]
            if arm_lightning:
                command += ["--arm-lightning"]
            if capture_mail:
                command += ["--capture-mail"]
            if egress_guard:
                command += ["--egress-guard"]
        elif fail_calendars:
            raise ValueError("fail_calendars requires stub_calendars=True — "
                             "the real calendars cannot be shaped")
        elif stub_stripe:
            raise ValueError("stub_stripe requires stub_calendars=True — "
                             "only the test launcher can replace Stripe")
        elif arm_lightning:
            raise ValueError("arm_lightning requires stub_calendars=True — "
                             "only the test launcher can lift the retirement")
        elif capture_mail:
            raise ValueError("capture_mail requires stub_calendars=True — "
                             "only the test launcher can capture mail")
        elif egress_guard:
            raise ValueError("egress_guard requires stub_calendars=True — "
                             "only the test launcher can guard egress")
        procs.append(subprocess.Popen(
            command,
            env=base_env(data_dir, 0, **env_extra),
            stdout=lf, stderr=subprocess.STDOUT,   # never DEVNULL — see docstring
        ))
    bases, logs = [], []
    for i, (proc, (log_path, lf)) in enumerate(zip(procs, starting)):
        port, why = _bound_port(proc, log_path)
        if port is None:
            _kill_all(procs, logs + starting[i:])
            pytest.fail(f"server {why}\n--- server output ---\n{_tail(log_path)}")
        named = log_path.with_name(f"server-{port}.log")
        log_path.rename(named)          # the server keeps writing to the same file
        logs.append((named, lf))
        bases.append(f"http://127.0.0.1:{port}")
        _LOG_BY_BASE[bases[-1]] = named
    return bases, procs, logs


def _bound_port(proc, log_path: Path) -> tuple[int | None, str]:
    """(port, "") for the port this server bound, read from the line its own
    process writes after the bind succeeds; nothing else can hold that port
    while it lives, so no answer on it comes from another process. Or
    (None, why) when it died or never bound."""
    deadline = time.time() + STARTUP_TIMEOUT_SEC
    while time.time() < deadline:
        try:
            m = _LISTENING.search(log_path.read_text(errors="replace"))
        except OSError:
            m = None
        if m:
            return int(m.group(1)), ""
        if proc.poll() is not None:
            return None, f"EXITED during startup (code {proc.returncode})"
        time.sleep(0.05)
    return None, f"did not bind within {STARTUP_TIMEOUT_SEC}s"


def _tail(log_path: Path) -> str:
    try:
        return log_path.read_text(errors="replace")[-_TAIL_CHARS:]
    except OSError:
        return "(no server log)"


def wait_ready(bases, procs, logs) -> None:
    """Block until every server answers /api/health, or fail with its OUTPUT.

    spin() already proved each server bound its own port, so the answer comes
    from that process. (Asking /api/health alone used to prove nothing: when a
    port was lost to another server, that server answered; found 2026-09-27.)"""
    for base, proc, (log_path, _lf) in zip(bases, procs, logs):
        deadline = time.time() + STARTUP_TIMEOUT_SEC   # per server, not shared
        while time.time() < deadline:
            if proc.poll() is not None:
                break                                   # died — stop waiting
            try:
                urllib.request.urlopen(base + "/api/health", timeout=1).read()
                break
            except Exception:
                time.sleep(0.2)
        else:
            _kill_all(procs, logs)
            pytest.fail(f"{base} did not start within {STARTUP_TIMEOUT_SEC}s\n"
                        f"--- server output ---\n{_tail(log_path)}")
        if proc.poll() is not None:
            _kill_all(procs, logs)
            pytest.fail(f"{base} EXITED during startup (code {proc.returncode})\n"
                        f"--- server output ---\n{_tail(log_path)}")


def _kill_all(procs, logs) -> None:
    gone = {path for path, _lf in logs}
    for base in [b for b, path in _LOG_BY_BASE.items() if path in gone]:
        del _LOG_BY_BASE[base]          # a reused port must not inherit this log
    for p in procs:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
    for _path, lf in logs:
        try:
            lf.close()
        except Exception:
            pass


def server_processes(data_dir, n: int = 1, *,
                     stub_calendars: bool = False, fail_calendars: str = "",
                     stub_stripe: bool = False, arm_lightning: bool = False, capture_mail: bool = False,
                     egress_guard: bool = False, **env_extra: str):
    """Context-manager-ish generator for a pytest fixture:

        @pytest.fixture(scope="module")
        def server(tmp_path_factory):
            yield from _srv.server_processes(tmp_path_factory.mktemp("x"))
    """
    bases, procs, logs = spin(
        data_dir, n=n, stub_calendars=stub_calendars,
        fail_calendars=fail_calendars, stub_stripe=stub_stripe,
        arm_lightning=arm_lightning, capture_mail=capture_mail,
        egress_guard=egress_guard, **env_extra)
    wait_ready(bases, procs, logs)
    try:
        yield bases[0] if n == 1 else bases
    finally:
        _kill_all(procs, logs)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def request(base: str, path: str, method: str = "GET", body: bytes | None = None,
            headers: dict | None = None,
            timeout: float = 10) -> tuple[int, bytes, http.client.HTTPMessage]:
    """Exactly one round-trip against a spun server: (status, body, headers).
    3xx/4xx/5xx come back as sent — redirects are never followed, so a POST
    is never replayed as a GET against its Location. Headers come back as the
    HTTPMessage itself: `.get()` is case-insensitive and `.get_all()` /
    `.items()` keep a header the server sent twice, which a dict would hide.
    A server spun by `spin()` that has stopped answering — refused, reset or
    timed out — raises ServerGone with its last output instead of a bare
    connection error."""
    req = urllib.request.Request(base + path, data=body, method=method, headers=headers or {})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers
    except (OSError, http.client.BadStatusLine, http.client.IncompleteRead) as e:
        # OSError covers URLError (refused), ConnectionError (reset) and
        # TimeoutError (wedged). NOT HTTPException as a whole: InvalidURL is
        # raised client-side before anything is sent, and is the test's bug.
        log_path = _LOG_BY_BASE.get(base)
        if log_path is None:
            raise
        raise ServerGone(f"{method} {base}{path} got no answer ({e!r})\n"
                         f"--- server output ---\n{_tail(log_path)}") from e


@contextlib.contextmanager
def raw_connection(base: str, *, timeout: float = 15):
    """Open a shared fixture's actual TCP connection for wire-level tests.

    Use request() for normal HTTP. Raw clients are for tests that must control
    framing, half-written bodies, or how requests arrive on one connection.
    """
    from urllib.parse import urlsplit

    address = urlsplit(base)
    try:
        if address.scheme != "http" or address.hostname != "127.0.0.1" or base not in _LOG_BY_BASE:
            raise ValueError("raw_connection requires a loopback server started by _srv.spin")
        with socket.create_connection((address.hostname, address.port), timeout=timeout) as conn:
            yield conn
    except OSError as e:
        raise ServerGone(f"{base} raw connection failed ({e!r})\n"
                         f"--- server output ---\n{_tail(_LOG_BY_BASE[base])}") from e


def raw_request(base: str, target: str, method: str = "GET", *,
                line: str | None = None, headers: str = "", body: bytes = b"",
                timeout: float = 15) -> bytes:
    """Send one request line EXACTLY as written and return the raw response.

    urllib normalises the target, so it cannot send `//a/<token>`, `/./a/…` or
    the absolute form `http://host/a/<token>`, and those are shapes the server
    and its access log both see from real clients. `line` replaces the whole
    request line (a one-word line, a control character). `headers` is extra
    header lines, each ending in CRLF, sent as latin-1: a char 0x80-0xFF goes
    out as that one byte, which urllib refuses to send. `body`, if any, goes
    after the headers with its Content-Length. A server that has stopped
    answering raises ServerGone with its output, like request()."""
    from urllib.parse import urlparse
    u = urlparse(base)
    first = line if line is not None else f"{method} {target} HTTP/1.1"
    chunks = []
    with raw_connection(base, timeout=timeout) as s:
        length = f"Content-Length: {len(body)}\r\n" if body else ""
        s.sendall(f"{first}\r\nHost: {u.netloc}\r\n{headers}{length}"
                  "User-Agent: uptime-check/1.0\r\nConnection: close\r\n\r\n"
                  .encode("latin-1") + body)
        while chunk := s.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks)


@contextlib.contextmanager
def stalled_request(base: str, target: str, method: str = "POST", *,
                    declared_length: int = 1024, sent: bytes = b"",
                    content_type: str = "application/json"):
    """Hold a request open mid-body for the length of the `with` block.

    The request declares `declared_length` body bytes and sends only `sent`,
    so the server's handler thread sits in its body read the whole time: what
    a slow upload looks like. Leaving the block closes the socket, and the
    handler then reads end-of-file."""
    from urllib.parse import urlparse
    u = urlparse(base)
    with raw_connection(base) as s:
        s.sendall(f"{method} {target} HTTP/1.1\r\nHost: {u.netloc}\r\n"
                  f"Content-Type: {content_type}\r\nContent-Length: {declared_length}\r\n"
                  "User-Agent: uptime-check/1.0\r\n\r\n".encode("latin-1") + sent)
        yield


def jsonl_rows(path: str | os.PathLike) -> list:
    """The complete records of a JSONL file a server process may still be
    appending to. A record exists once its newline is on disk; text after the
    last newline is a write in progress, not a malformed row, so it is left
    for the next read (tests/test_jsonl_partial_line_reader.py)."""
    path = Path(path)
    if not path.exists():
        return []
    text = path.read_text()
    complete = text[:text.rfind("\n") + 1]
    return [json.loads(line) for line in complete.splitlines() if line.strip()]


def _json_object(raw: bytes) -> dict:
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return {"_raw": raw.decode("utf-8", "replace")}
    return parsed


def ok_json(status: int, rec: dict) -> dict:
    """The reply was a 200 carrying a JSON object. An empty or non-JSON body
    arrives as {"_raw": ...}; without this, `assert "field" not in rec` passes
    over a page that never rendered."""
    assert status == 200, (status, rec)
    assert "_raw" not in rec, f"200 without a JSON object: {rec['_raw'][:200]!r}"
    return rec


def get_json(base: str, path: str, headers: dict | None = None,
             timeout: float = 10) -> tuple[int, dict]:
    code, raw, _ = request(base, path, headers=headers, timeout=timeout)
    return code, _json_object(raw)


def post_json(base: str, path: str, payload: dict, headers: dict | None = None,
              timeout: float = 10) -> tuple[int, dict]:
    """POST a JSON body. The reply comes back as the object the server sent;
    anything that is not a JSON object comes back as {"_raw": ...}."""
    h = {"Content-Type": "application/json", **(headers or {})}
    code, raw, _ = request(base, path, "POST", json.dumps(payload).encode(), h,
                           timeout=timeout)
    return code, _json_object(raw)


def anchor(base: str, payload: dict, headers: dict | None = None,
           timeout: float = 10) -> tuple[int, dict]:
    return post_json(base, "/api/anchor", payload, headers, timeout)
