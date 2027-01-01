"""Embedding and sharing preserve destination without attesting the receipt."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DRIVER = r"""
const fs = require("fs"), vm = require("vm");
const [path, kind, rid] = process.argv.slice(2);
const source = fs.readFileSync(path, "utf8");
const calls = [], elements = new Map();
function node() {
  return {style:{}, attrs:{}, children:[], listeners:{}, hidden:true,
    appendChild(el){ this.children.push(el); },
    setAttribute(key,val){ this.attrs[key]=val; },
    addEventListener(key, fn){ this.listeners[key]=fn; }};
}
function get(id) {
  if (!elements.has(id)) elements.set(id,node());
  return elements.get(id);
}
const holder = node();
const script = {src:"https://orphograph.test/badge.js", parentNode:holder,
  getAttribute:()=>rid};
const ctx = {
  window:{location:{origin:"https://orphograph.test"}}, URL, encodeURIComponent,
  document:{currentScript:script, body:holder, getElementById:get,
    createElement:node, createElementNS:node},
  $:s=>get(s.slice(1)), openShareFromHash:()=>{},
  fetch:()=>{ calls.push("fetch"); throw Error("unexpected fetch"); },
  navigator:{clipboard:{writeText:async s=>calls.push(["clipboard",s])},
    share:async data=>calls.push(["share",data])},
  setTimeout:()=>{},
};
(async()=>{
  if(kind==="badge"){
    vm.runInNewContext(source,ctx);
    const link=holder.children[0];
    process.stdout.write(JSON.stringify({href:link?.href, label:link?.children[1].textContent,
      aria:link?.attrs["aria-label"], calls}));
    return;
  }
  const fn = source.match(/^function initShareBlock\([^\n]*\) \{[\s\S]*?^\}/m)[0];
  vm.runInNewContext(fn + "\ninitShareBlock(input);",
    {...ctx,input:kind==="receipt"?{receipt_id:rid,bitcoin_attested:false}:rid});
  await get("copy-link-btn").listeners.click();
  await get("copy-embed-btn").listeners.click();
  await get("native-share-btn").listeners.click();
  process.stdout.write(JSON.stringify({preview:get("badge-preview").src,
    embed:get("embed-code").value, calls}));
})().catch(e=>{ console.error(e); process.exitCode=1; });
"""


def run_script(tmp_path, kind, rid="PendingExample_12"):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    driver = tmp_path / "share-driver.js"
    driver.write_text(DRIVER)
    result = subprocess.run(
        [node, str(driver), str(ROOT / "web" / f"{kind}.js"), kind, rid],
        check=True, capture_output=True, text=True, timeout=10,
    )
    return json.loads(result.stdout)


def test_legacy_badge_is_neutral_and_does_not_fetch(tmp_path):
    assert run_script(tmp_path, "badge") == {
        "href": "https://orphograph.test/r/PendingExample_12",
        "label": "Orphograph receipt · view receipt",
        "aria": "View the Orphograph receipt",
        "calls": [],
    }


def test_legacy_badge_omits_invalid_identifier(tmp_path):
    assert run_script(tmp_path, "badge", "not a receipt") == {"calls": []}


@pytest.mark.parametrize("kind,route,title,description,alt", [
    ("receipt", "r", "Orphograph receipt", "View the receipt on Orphograph.", "Orphograph receipt"),
    ("certificate", "certificate", "Dataset Provenance Certificate",
     "View the dataset provenance certificate on Orphograph.", "Orphograph dataset certificate"),
])
def test_copy_and_share_keep_expected_targets(tmp_path, kind, route, title, description, alt):
    got = run_script(tmp_path, kind)
    rid = "PendingExample_12"
    url = f"https://orphograph.test/{route}/{rid}"
    svg = f"https://orphograph.test/api/badge/{rid}.svg"
    assert got["preview"] == svg
    assert f'href="{url}"' in got["embed"]
    assert f'src="{svg}" alt="{alt}"' in got["embed"]
    assert "bitcoin" not in got["embed"].lower()
    assert got["calls"] == [
        ["clipboard", url], ["clipboard", got["embed"]],
        ["share", {"title": f"{title} {rid}", "text": description, "url": url}],
    ]


def test_api_guide_describes_svg_as_current_neutral_image():
    page = (ROOT / "web/docs/api.html").read_text()
    section = page.split('id="get-api-badge">', 1)[1].split("</section>", 1)[0]
    assert "image/svg+xml" in section
    assert "does not report Bitcoin status" in section
    assert "planned" not in section.lower()
    assert "badge.js" not in section
