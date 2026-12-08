"""Synthetic controls for source policy isolation and detached projection."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCANNER = ROOT / "tools/check_public_privacy.py"
FIXTURE = ROOT / "tests/fixtures/synthetic_source_privacy.json"
MARKER = "AmberKestrel"
SENTINEL = "DO-NOT-RETURN-THIS-SYNTHETIC-SENTINEL"
SAFE_ENV = {"PATH": os.defpath, "LC_ALL": "C.UTF-8"}


def save(root, rel, body):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(body if type(body) is bytes else body.encode("utf-8"))
    return p


def scan(root, scope, *, policy=FIXTURE):
    cmd = [sys.executable, "-I", str(SCANNER), scope, "--root", str(root),
           "--fixture", "--policy-file", str(policy)]
    out = subprocess.run(cmd, check=False, capture_output=True, env=SAFE_ENV)
    assert SENTINEL.encode() not in out.stdout + out.stderr
    assert str(root).encode() not in out.stdout + out.stderr
    assert not out.stderr
    return out


@pytest.fixture
def public_root(tmp_path):
    root = tmp_path / "checkout"
    save(root, "web/ok.html", "general anchor instructions")
    save(root, "content/blog/ok.md", "public note")
    save(root, "scripts/ok.plist.template", "/synthetic/okay")
    return root


@pytest.mark.parametrize(("rel","body"), [
    ("web/blog/post.html", "AMBER<em>KESTREL</em>"),
    ("content/blog/post.md", "Amber Késtrél"),
    ("web/.well-known/metadata.json", r"""{"description":"\u0041mber–Kestrel"}"""),
    ("web/assets/module.js", "a\u200bmber_kestrel"),
    ("web/assets/vary.css", r".a\6d ber-kestrel{display:none}"),
    ("web/notes.txt", "%61mber%2Dkestrel"),
    ("web/other-formulation.svg", "amber&#45;kestrel"),
    ("web/word-list.custom", "AMBER.KESTREL"),
    ("web/private-slug.txt", "source_"+MARKER+"_notes"),
    ("web/content-map.json", "archived_QZX_signal"),
    ("web/notes-utf16.txt", "Amber—Kestrel".encode("utf-16")),
    ("web/downloads/" + MARKER + ".zip", b"intentionally-not-decoded"),
])
def test_blocks_scoped_sources_and_variants_without_leaking(public_root,rel,body):
    header = body if type(body) is bytes else body + " " + SENTINEL
    save(public_root,rel,header)
    assert scan(public_root,"public").returncode == 1


def test_missing_or_unknown_text_scope_blocks(public_root):
    (public_root/"content/blog/ok.md").unlink()
    (public_root/"content/blog").rmdir()
    assert scan(public_root,"public").returncode == 2
    save(public_root,"content/blog/ok.md","public note")
    save(public_root,"web/binary.custom",b"\x00\xf5")
    assert scan(public_root,"public").returncode == 2


def test_refuses_to_follow_source_symlinks(public_root):
    p = save(public_root,"not-in-scope",SENTINEL)
    (public_root / "web" / "look.txt").symlink_to(p)
    assert scan(public_root,"public").returncode == 2


def test_binary_internals_not_claimed(public_root):
    save(public_root,"web/media.bin.png",b"\x00"+MARKER.encode())
    assert scan(public_root,"public").returncode == 0


def test_optional_outreach_and_template_controls(public_root):
    assert scan(public_root,"outreach").returncode == 0
    save(public_root,"outbox/legacy_drafts/COLD_OUTREACH_untouched.md",MARKER)
    assert scan(public_root,"outreach").returncode == 0
    save(public_root,"outbox/COLD_OUTREACH_probe.md","MOCK-PATH / FIXTURE-ONLY " + SENTINEL)
    assert scan(public_root,"outreach").returncode == 1
    (public_root/"scripts/ok.plist.template").unlink()
    assert scan(public_root,"templates").returncode == 2
    p = save(public_root,"scripts/safe.plist.template","/synthetic/example")
    assert scan(public_root,"templates").returncode == 0
    p.write_text("/SYNTHETIC/USER/FAKE-ONLY/" + SENTINEL)
    assert scan(public_root,"templates").returncode == 1


def test_secret_gate_never_prints_matches(public_root):
    save(public_root,"web/config.json",'{"x":"' + "mock_fixture_canary_" + "abc" + SENTINEL + '"}')
    assert scan(public_root,"secrets").returncode == 1


def test_synthetic_scanner_cannot_treat_private_policy_as_fixture(public_root):
    policy = json.loads(FIXTURE.read_text())
    policy["classification"] = "private"
    private = save(public_root.parent,"fictional-private.json",json.dumps(policy))
    assert scan(public_root,"all",policy=private).returncode == 2


def test_fixture_incomplete_and_malformed_fail_closed(public_root):
    policy = json.loads(FIXTURE.read_text())
    policy["scopes"].pop("outreach")
    incomplete = save(public_root.parent,"incomplete.json",json.dumps(policy))
    assert scan(public_root,"all",policy=incomplete).returncode == 2
    malformed = save(public_root.parent,"malformed.json",'{"schema":"x","schema":"' + SENTINEL + '"}')
    assert scan(public_root,"all",policy=malformed).returncode == 2


def test_predeploy_check_13_fires_and_stays_quiet(public_root):
    for name in ("scripts/predeploy.sh", "tools/check_public_privacy.py"):
        q = public_root / name
        q.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT/name,q)
    stub = save(public_root,"scripts/run_gate_tests.sh","#!/bin/sh\nexit 0\n")
    stub.chmod(0o700)
    save(public_root,"web/sitemap.xml",'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" />')
    save(public_root,"web/index.html","sample-receipt-card")
    save(public_root,"web/blog/index.html","Blog")
    save(public_root,"web/v2.js","// comment")
    save(public_root,"web/writers.html",'<a href="/pay/crypto">Purchase</a>')
    script = public_root/"scripts/predeploy.sh"
    clean = subprocess.run(["bash",str(script)],check=False,capture_output=True,env=SAFE_ENV)
    assert clean.returncode == 0, clean.stdout
    legacy = next(line.split('"')[1] for line in script.read_text().splitlines() if "grep -Eil --" in line)
    # Reuse one already-public legacy check term rather than duplicating it here.
    marker = legacy.split("|")[2]
    hit = save(public_root,"outbox/COLD_OUTREACH_test.md",marker + " " + SENTINEL)
    blocked = subprocess.run(["bash",str(script)],check=False,capture_output=True,env=SAFE_ENV)
    assert blocked.returncode == 1
    check = next(l for l in blocked.stdout.decode().splitlines() if "13. cold" in l)
    assert check.endswith("FAIL")
    assert b"details suppressed" in blocked.stdout
    assert SENTINEL.encode() not in blocked.stdout + blocked.stderr
    hit.unlink()
    hit.mkdir()  # grep cannot read a directory as a draft; never call it clean.
    incomplete = subprocess.run(["bash",str(script)],check=False,capture_output=True,env=SAFE_ENV)
    assert incomplete.returncode == 1
    check = next(l for l in incomplete.stdout.decode().splitlines() if "13. cold" in l)
    assert check.endswith("FAIL")


def test_pull_request_uses_only_explicit_synthetic_policy():
    text = (ROOT/".github/workflows/test.yml").read_text()
    deploy = yaml.safe_load((ROOT/".github/workflows/deploy.yml").read_text())
    assert "--fixture --policy-file tests/fixtures/synthetic_source_privacy.json" in text
    assert "secrets." not in text
    assert deploy["jobs"]["deploy"]["needs"] == "test"


def test_legacy_compliance_match_formatter_redacts_examples():
    import importlib.util
    spec=importlib.util.spec_from_file_location("prior_compliance",ROOT/"tests/test_compliance.py")
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result=module._format_hits([(Path(SENTINEL), 739, SENTINEL)])
    assert SENTINEL not in result
    assert "739" not in result
