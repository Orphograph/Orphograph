"""The anchor routes are dispatched in a shape the route enumerator reads.

The candidate dispatched POST /api/anchor and /api/anchor/paid with
`self.path not in (_SINGLE_ANCHOR_PATH, _PAID_ANCHOR_PATH)` and
`paid_only = self.path == _PAID_ANCHOR_PATH`. scripts/enumerate_surface.py
reads only literal comparisons (and module-level frozensets of literals), so
both routes vanished from the enumeration and its shape oracle failed:
test_enumerate_named_sets, test_head_is_a_safe_method and
test_waitlist_double_opt_in. The dispatch now compares literals; this pins
that the literals still equal the constants the rest of the handler uses.
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from _srv import APP as _APP_PATH  # the path only; no server is started here

REPO = Path(__file__).resolve().parents[1]
APP = _APP_PATH.read_text()


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_lit_{name}", REPO / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_literals_equal_the_constants():
    single = re.search(r'^_SINGLE_ANCHOR_PATH = "([^"]+)"$', APP, re.M).group(1)
    paid = re.search(r'^_PAID_ANCHOR_PATH = "([^"]+)"$', APP, re.M).group(1)
    assert f'paid_only = self.path == "{paid}"' in APP
    assert f'if not paid_only and self.path != "{single}":' in APP


def test_both_anchor_routes_are_enumerated_and_the_shape_oracle_holds():
    es = _load("enumerate_surface")
    tracked = {str(p.relative_to(REPO)) for p in (REPO / "web").rglob("*") if p.is_file()}
    rep = es.routes_report(APP, (REPO / "scripts" / "all_endpoints_probe.py").read_text(), tracked)
    lits = {(e["method"], e["literal"]) for e in rep["elements"]}
    assert ("POST", "/api/anchor") in lits and ("POST", "/api/anchor/paid") in lits
    assert not rep["shape_unaccounted"], rep["shape_unaccounted"]
    assert rep["ok"]
