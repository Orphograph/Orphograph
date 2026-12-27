"""The browser regression harnesses must await actual completion, not sleep.

Delay native WebCrypto only in these isolated Node test processes. The
digest implementation and browser code still run unchanged; no network I/O.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def delayed_node(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for browser harness challenge")
    preload = tmp_path / "delay-webcrypto.mjs"
    preload.write_text(
        '''import {webcrypto} from "node:crypto";
const proto=Object.getPrototypeOf(webcrypto.subtle);
const digest=proto.digest;
proto.digest=async function(...args) {
  await new Promise(resolve=>setTimeout(resolve,80));
  return digest.apply(this,args);
};
''',
        encoding="utf-8",
    )
    return [node, "--import", str(preload)]


@pytest.mark.parametrize("scenario,expected", [
    ("answer-label", ["holiday photo.jpg"]),
    ("answer-nolabel", [None]),
])
def test_extension_harness_awaits_delayed_real_hash(delayed_node, scenario, expected):
    out = subprocess.run(
        delayed_node + [str(ROOT / "tests/js/browser_extension_harness.mjs"),
                        str(ROOT / "dist/browser-extension/background.js"), scenario],
        capture_output=True, text=True, timeout=20, cwd=ROOT, check=False,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["anchors"] == expected
    assert got["pending"] == []


def test_verifier_harness_awaits_delayed_real_hash(delayed_node):
    out = subprocess.run(
        delayed_node + ["--test", "tests/browser_verifier_selection.cjs"],
        capture_output=True, text=True, timeout=20, cwd=ROOT, check=False,
    )
    assert out.returncode == 0, out.stdout + out.stderr
