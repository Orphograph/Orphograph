"""A public badge is a link and status display, not independent proof."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DRIVER = r"""
const fs = require("fs"), vm = require("vm");
const [path, raw] = process.argv.slice(2);
const data = JSON.parse(raw);
function node() {
  return {style:{}, children:[], attrs:{},
    appendChild(el){ this.children.push(el); },
    setAttribute(key,val){ this.attrs[key]=val; }};
}
let holder = node();
const script = {src:"https://orphograph.test/widget.js", parentNode:holder,
  getAttribute:()=>"ZlZXKD4CGxkOzx-T"};
const ctx = {document:{currentScript:script,body:holder,createElement:node}, URL, window:{},
  fetch:async(url, opt)=>{
    if(url!=="https://orphograph.test/api/verify/ZlZXKD4CGxkOzx-T" ||
       opt.method!=="GET" || opt.credentials!=="omit") throw Error("unexpected fetch");
    if(data==="network") throw Error("offline");
    return {ok:data!=="404", json:async()=>{
      if(data==="invalid-json") throw Error("invalid JSON");
      return data;
    }};
  }};
vm.runInNewContext(fs.readFileSync(path,"utf8"),ctx);
setImmediate(()=>{
  const link=holder.children[0];
  process.stdout.write(JSON.stringify([link.href,link.attrs["aria-label"],
    link.children[1].textContent,link.children[4].textContent]));
});
"""


@pytest.mark.parametrize("reply,expected", [
    ({"receipt_id":"ZlZXKD4CGxkOzx-T","found":True,"calendars_ok":1,"bitcoin_attested":False}, "NO ATTESTATION REPORTED"),
    ({"receipt_id":"ZlZXKD4CGxkOzx-T","found":True,"calendars_ok":5,"bitcoin_attested":False}, "NO ATTESTATION REPORTED"),
    ({"receipt_id":"ZlZXKD4CGxkOzx-T","found":True,"calendars_ok":0,"bitcoin_attested":True}, "BITCOIN ATTESTATION REPORTED"),
    ({"receipt_id":"ZlZXKD4CGxkOzx-T","found":True,"calendars_ok":5}, "STATUS UNKNOWN"),
    ({"receipt_id":"ZlZXKD4CGxkOzx-T","found":True,"calendars_ok":5,"bitcoin_attested":"true"}, "STATUS UNKNOWN"),
    ({"found":False,"bitcoin_attested":True}, "STATUS UNKNOWN"),
    ({"receipt_id":"another-receipt","found":True,"bitcoin_attested":True}, "STATUS UNKNOWN"),
    ({"found":True,"bitcoin_attested":True}, "STATUS UNKNOWN"),
    ({"receipt_id":"another-receipt","found":True,"bitcoin_attested":False}, "STATUS UNKNOWN"),
    ({"receipt_id":"zlZXKD4CGxkOzx-T","found":True,"bitcoin_attested":True}, "STATUS UNKNOWN"),
    ({"receipt_id":"ZlZXKD4CGxkOzx-T ","found":True,"bitcoin_attested":True}, "STATUS UNKNOWN"),
    ("404", "STATUS UNKNOWN"),
    ("network", "STATUS UNKNOWN"),
    ("invalid-json", "STATUS UNKNOWN"),
])
def test_widget_status_requires_explicit_report(tmp_path, reply, expected):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    driver = tmp_path / "badge-driver.js"
    driver.write_text(DRIVER)
    p = subprocess.run([node, str(driver), str(ROOT/"web/widget.js"), json.dumps(reply)],
                       check=True, capture_output=True, text=True, timeout=10)
    assert json.loads(p.stdout) == [
        "https://orphograph.test/r/ZlZXKD4CGxkOzx-T",
        f"Orphograph receipt. {expected.capitalize()}. View the receipt.",
        "Orphograph receipt", expected,
    ]


@pytest.mark.parametrize("page", ["badge.html", "badge-demo.html"])
def test_embed_examples_do_not_claim_proof_completion(page):
    text = (ROOT / "web" / page).read_text()
    assert "Verified on Bitcoin" not in text
    assert 'alt="Orphograph receipt"' in text
    assert "widget.js?v=3" in text
    assert "does not independently verify" in text
