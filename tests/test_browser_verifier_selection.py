"""Run the browser-verifier UI-state regression tests through the normal CI suite."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_browser_verifier_selection():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the browser verifier test")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, "--test", "tests/browser_verifier_selection.cjs"],
        cwd=root, capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
