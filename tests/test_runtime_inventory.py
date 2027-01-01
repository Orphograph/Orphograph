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
