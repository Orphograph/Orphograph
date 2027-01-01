"""test_dependency_audit_workflow.py — the dependency audit covers what CI installs.

.github/workflows/dependency-audit.yml lists the Python packages and npm
lockfiles it audits. Those lists are copies, so they drift: a new
`pip install foo` in test.yml or a new package-lock.json would go unscanned
while the audit stayed green. These tests fail when that happens.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WF = ROOT / ".github" / "workflows"
AUDIT = WF / "dependency-audit.yml"

# Installed to run the audit or to manage pip itself, not dependencies of the code.
TOOLING = {"pip", "pip-audit", "--upgrade"}


def _audit() -> dict:
    return yaml.safe_load(AUDIT.read_text(encoding="utf-8"))


def _triggers(doc: dict) -> dict:
    return doc.get(True, doc.get("on", {}))


def _run_text(doc: dict) -> str:
    return "\n".join(s.get("run", "") for j in doc["jobs"].values() for s in j.get("steps", []))


def _pip_installed_by(path: Path) -> set[str]:
    names = set()
    for line in re.findall(r"pip install ([^\n&|;]+)", path.read_text(encoding="utf-8")):
        for tok in line.split():
            if tok.startswith("-"):
                continue
            names.add(re.split(r"[=<>\[]", tok)[0].lower())
    return names - TOOLING


def _audited_python(doc: dict) -> set[str]:
    m = re.search(r"printf '([^']+)' > /tmp/ci-reqs.txt", _run_text(doc))
    assert m, "the pip-audit step no longer writes its requirements list"
    return {re.split(r"[=<>\[]", x)[0].lower() for x in m.group(1).split("\\n") if x}


def test_runs_on_prs_master_and_a_schedule() -> None:
    trig = _triggers(_audit())
    for key in ("pull_request", "push", "schedule"):
        assert key in trig, f"dependency audit lost its {key} trigger"
    assert _audit().get("permissions") == {"contents": "read"}


def test_every_python_package_ci_installs_is_audited() -> None:
    audited = _audited_python(_audit())
    for wf in ("test.yml", "deploy.yml"):
        missing = _pip_installed_by(WF / wf) - audited
        assert not missing, f"{wf} installs {sorted(missing)} but the audit does not scan them"


def test_every_tracked_npm_lockfile_is_audited() -> None:
    tracked = subprocess.run(["git", "ls-files", "*package-lock.json"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout.split()
    lock_dirs = {str(Path(p).parent) for p in tracked if "node_modules" not in p}
    assert lock_dirs, "found no tracked package-lock.json; the scan would be vacuous"
    matrix = set(_audit()["jobs"]["npm-audit"]["strategy"]["matrix"]["dir"])
    assert lock_dirs <= matrix, f"lockfiles not audited: {sorted(lock_dirs - matrix)}"


def test_drift_checks_can_fire() -> None:
    # Control: the parsers see a real install line and a real omission.
    fake = ROOT / "tests" / "_tmp_fake_wf.yml"
    fake.write_text("run: pip install pytest leftpad==1.0\n", encoding="utf-8")
    try:
        assert _pip_installed_by(fake) == {"pytest", "leftpad"}
    finally:
        fake.unlink()
    assert "leftpad" not in _audited_python(_audit())


def _operator_lock_pins(text: str) -> set[str]:
    """No implicit install, include, range, URL or duplicate-name requirements."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion, Version

    pins: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # Keep the operator lock a literal complete list of plain exact pins.
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([^\s*]+)", line)
        if match is None:
            raise ValueError(f"not an exact operator pin: {line!r}")
        try:
            Requirement(line)
            Version(match[2])
        except (ValueError, InvalidVersion) as exc:
            raise ValueError(f"invalid operator pin: {line!r}") from exc
        name = canonicalize_name(match[1])
        if name in pins:
            raise ValueError(f"duplicate operator dependency: {name!r}")
        pins.add(name)
    return pins


def test_pinned_operator_requirements_have_strict_scan() -> None:
    import shlex
    lock_path = "tools/xrpl_anchor/requirements.txt"
    pins = _operator_lock_pins((ROOT / lock_path).read_text(encoding="utf-8"))
    assert "xrpl-py" in pins and len(pins) > 1, "missing operator lock inputs"
    job = _audit()["jobs"]["pip-audit"]
    assert not job.get("continue-on-error") and "if" not in job
    steps = [s for s in job["steps"] if lock_path in s.get("run", "")]
    assert len(steps) == 1, "operator lock must have exactly one audit step"
    step = steps[0]
    assert not step.get("continue-on-error") and "if" not in step
    assert shlex.split(step["run"]) == [
        "pip-audit", "--no-deps", "--disable-pip", "-r", lock_path,
        "--strict", "--progress-spinner", "off",
    ], "operator scan must examine all listed pins without installation or silent errors"


def test_operator_lock_rejects_unpinned_or_ambiguous_inputs() -> None:
    import pytest
    assert _operator_lock_pins("Example_Pkg==1.0\nother==2.0") == {"example-pkg", "other"}
    for fixture in (
        "example>=1", "example==1.*", "example==bogus", "bad==1;python_version<'3.12'",
        "example_pkg==1.0\nEXAMPLE-pkg==2.0", "-r other.txt",
        "git+https://example.invalid/repo",
    ):
        with pytest.raises(ValueError):
            _operator_lock_pins(fixture)
