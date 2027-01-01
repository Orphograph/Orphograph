"""The build inventory uses canonical complete rows and fails on malformed input."""
import importlib.util
from pathlib import Path
import hashlib
import pytest

spec = importlib.util.spec_from_file_location(
    "runtime_inventory", Path(__file__).resolve().parents[1] / "scripts" / "runtime_inventory.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_os_inventory_is_order_independent_and_ignores_uninstalled():
    rows = mod.os_rows("installed\tz\tamd64\t1:2-3\nconfig-files\tx\tall\t2\ninstalled\ta\tall\t1\n")
    expected = hashlib.sha256(b"a\tall\t1\nz\tamd64\t1:2-3\n").hexdigest()
    assert mod.commitment(rows) == mod.commitment(rows[::-1]) == {"count":2,"sha256":expected}


@pytest.mark.parametrize("bad", [[], ["a","a"], [""], ["a\nb"]])
def test_bad_inventory_rejected(bad):
    with pytest.raises(ValueError):
        mod.commitment(bad)


@pytest.mark.parametrize("bad", ["installed\ta\tamd64", "installed\t\tamd64\t1",
                                  "installed\ta\t\t1","installed\ta\tall\t"])
def test_malformed_package_rejected(bad):
    with pytest.raises(ValueError):
        mod.os_rows(bad)


def _fixture(monkeypatch, tmp_path, distributions, raw=None):
    from email.parser import Parser
    from types import SimpleNamespace
    root = tmp_path / "stdlib"
    (root / "lib-dynload").mkdir(parents=True)
    (root / "lib-dynload" / "sample.so").touch()
    (root / "ensurepip" / "_bundled").mkdir(parents=True)
    (root / "ensurepip" / "_bundled" / "sample.whl").touch()
    monkeypatch.setattr(mod.sysconfig, "get_path", lambda name: str(root))
    monkeypatch.setattr(mod.subprocess, "check_output",
                        lambda *args, **kwargs: raw if raw is not None else "installed\tfoo\tamd64\t1\n")
    ds = [Parser().parsestr(s) for s in distributions]
    monkeypatch.setattr(mod.importlib.metadata, "distributions",
                        lambda: [SimpleNamespace(metadata=d, version=d["Version"]) for d in ds])


def test_full_inventory_fixture(monkeypatch, tmp_path):
    _fixture(monkeypatch, tmp_path, ["Name: Sample_Name\nVersion: 1.2\n"])
    result = mod.inventory()
    assert result["debian"] == mod.commitment(["foo\tamd64\t1"])
    assert result["python"] == mod.commitment(["Sample_Name\t1.2"])
    assert result["native_extensions"] == mod.commitment(["sample.so"])
    assert result["ensurepip_wheels"] == mod.commitment(["sample.whl"])


@pytest.mark.parametrize("distributions", [
    ["Version: 1.2\n"], ["Name: pkg\n"], ["Name:\nVersion: 1.2\n"],
    ["Name: pkg\nVersion:\n"], ["Name: pkg\nName: pkg\nVersion: 1.2\n"],
    ["Name: pkg\nVersion: 1.2\nVersion: 1.2\n"],
    ["Name: pkg\nVersion: 1.2\n", "Name: PKG\nVersion: 2.0\n"],
    ["Name: a_b\nVersion: 1.2\n", "Name: a-b\nVersion: 2.0\n"],
    ["Name: pkg\tbad\nVersion: 1.2\n"], ["Name: pkg\nVersion: 1.2\tbad\n"],
])
def test_full_inventory_rejects_malformed_metadata(monkeypatch, tmp_path, distributions):
    _fixture(monkeypatch, tmp_path, distributions)
    with pytest.raises(ValueError):
        mod.inventory()


@pytest.mark.parametrize("raw", [
    "installed\tfoo\tamd64\t1\nunknown\tbar\tall\t2\n",
    "installed\tfoo\tamd64\t1\ninstalled\tfoo\tamd64\t2\n",
    "installed\tfoo\tamd64\t1\nunpacked\tbar\tall\t2\n",
])
def test_full_inventory_rejects_invalid_os_state(monkeypatch, tmp_path, raw):
    _fixture(monkeypatch, tmp_path, ["Name: pkg\nVersion: 1.2\n"], raw=raw)
    with pytest.raises(ValueError):
        mod.inventory()


def test_artifact_byte_changes_distinguished(tmp_path):
    path = tmp_path / "sample.so"
    path.write_bytes(b"a")
    first = mod.artifact_commitments([path])
    path.write_bytes(b"b")
    second = mod.artifact_commitments([path])
    assert first[0] == second[0]
    assert first[1] != second[1]
    alias = tmp_path / "alias.so"
    alias.symlink_to(path)
    with pytest.raises(ValueError):
        mod.artifact_commitments([alias])


def test_noninstalled_states_do_not_become_inventory():
    assert mod.os_rows("config-files\tfoo\tall\t1\nnot-installed\tbar\tall\t\n") == []


def test_multiarch_unique_identity_allowed():
    assert len(mod.os_rows("installed\tfoo\tamd64\t1\ninstalled\tfoo\ti386\t1\n")) == 2

def test_artifact_delimiter_rejected(tmp_path):
    path = tmp_path / "bad\tname.so"
    path.write_bytes(b"a")
    with pytest.raises(ValueError):
        mod.artifact_commitments([path])
