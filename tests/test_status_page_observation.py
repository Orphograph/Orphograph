"""A local browser observation is not a conclusion about service availability."""
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "web" / "status.html"
SCRIPT = ROOT / "web" / "status-page.js"

_DRIVER = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const cases = [
  ["healthy", 200, "application/json; charset=utf-8", {ok:true}, "health check passed"],
  ["negative", 200, "application/json", {ok:false}, "endpoint reports a problem"],
  ["proxy-html", 200, "text/html", {ok:true}, "health not verified"],
  ["wrong-media-type", 200, "application/json-patch+json", {ok:true}, "health not verified"],
  ["missing-type", 200, null, {ok:true}, "health not verified"],
  ["missing-ok", 200, "application/json", {}, "health not verified"],
  ["string-ok", 200, "application/json", {ok:"true"}, "health not verified"],
  ["malformed-json", 200, "application/json", null, "health not verified"],
  ["rate-limited", 429, "application/json", {ok:true}, "health not verified"],
  ["bad-gateway", 502, "text/html", null, "health not verified"],
  ["offline", null, null, null, "health not verified"],
  ["timeout", null, null, null, "health not verified"],
];
const wanted = process.argv[2];
const [name, status, type, body, expected] = cases.find(case_ => case_[0] === wanted);
const els = {"status-pill":{}, "status-detail":{}, "status-rtt":{}};
let requests = 0;
let aborted = false;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  document:{getElementById:id=>els[id]},
  performance:{now:()=>10}, AbortController,
  setTimeout:cb=>setTimeout(cb,1), clearTimeout,
  fetch:(url, opts)=>{
    requests++;
    assert.equal(url,"/api/health");
    assert.equal(opts.method,"GET");
    assert.equal(opts.cache,"no-store");
    if(name==="timeout"){
      assert(opts.signal, "missing timeout signal");
      return new Promise((_,reject)=>opts.signal.addEventListener("abort",()=>{
        aborted = true;
        reject(Error("timeout"));
      }));
    }
    if(name==="offline") return Promise.reject(Error("offline"));
    return Promise.resolve({status,headers:{get:()=>type},
      json:()=>name==="malformed-json" ? Promise.reject(Error("invalid JSON")) : Promise.resolve(body)});
  }
});
setTimeout(()=>{
  assert.equal(requests,1);
  assert.equal(els["status-pill"].textContent,expected,name);
  if(name==="timeout"){
    assert(aborted, "request did not time out");
    assert.equal(els["status-detail"].textContent,"No response from this browser");
  }
  if(status===null) assert.equal(els["status-rtt"].textContent,"—");
},15);
"""


@pytest.mark.parametrize("case", (
    "healthy", "negative", "proxy-html", "wrong-media-type", "missing-type",
    "missing-ok", "string-ok", "malformed-json", "rate-limited", "bad-gateway",
    "offline", "timeout",
))
def test_real_status_script_distinguishes_health_from_reachability(case):
    node = shutil.which("node")
    assert node, "Node is required to exercise the real status probe"
    result = subprocess.run(
        [node, "-e", _DRIVER, str(SCRIPT), case],
        text=True, capture_output=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_status_copy_limits_health_logs_and_timestamp_claims():
    html = PAGE.read_text(encoding="utf-8")
    assert 'id="status-pill" role="status"' in html
    assert "A missing or unreadable response does not establish a service outage." in html
    assert "A past run does not establish current availability or receipt processing." in html
    assert "It does not cover every route." in html
    assert "A pending receipt or a fingerprint match alone does not establish that time." in html
    assert "Continuous probe (every five minutes)" not in html
    assert "Daily on-chain attestation" not in html
