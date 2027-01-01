"""Carry-lane BUYs must be in the top momentum fifth; everything else is scored in shadow (2027-01-01)."""
from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest

from opportunity_engine import score_v2 as sv


def sig(symbol="A", pct=0.5, direction="BUY", kind="equity", **kw):
    return NS(symbol=symbol, direction=direction, signal_type=kind, momentum_pct=pct, **kw)


def test_only_high_momentum_carry_buys_are_kept():
    kept, low = sv.split_by_momentum([sig("HI", 0.91), sig("EDGE", 0.80), sig("LO", 0.79), sig("UNKNOWN", None)], 0.8)
    assert [s.symbol for s in kept] == ["HI", "EDGE"]
    assert [s.symbol for s in low] == ["LO", "UNKNOWN"]


@pytest.mark.parametrize("other", [
    sig(pct=0.1, direction="SHORT"), sig(pct=None, kind="options"), sig(pct=0.1, selection_engine=True),
    sig(pct=None, positional_sleeve=True)])
def test_other_lanes_are_never_touched(other):
    assert sv.split_by_momentum([other], 0.8) == ([other], [])


def test_zero_switches_the_rule_off():
    s = sig(pct=0.0)
    assert sv.split_by_momentum([s], 0) == ([s], [])


def test_percentile_against_the_stored_universe(tmp_path):
    path = str(tmp_path / "d.json")
    sv.save_distribution({f"S{i}": i / 100 for i in range(201)}, path)
    assert sv.universe_percentile(1.0, path) == 0.5
    assert sv.universe_percentile(9.0, path) == 1.0 and sv.universe_percentile(-1.0, path) == 0.0
    assert sv.universe_percentile(None, path) is None
    assert sv.universe_percentile(1.0, str(tmp_path / "missing.json")) is None


def test_a_thin_universe_never_replaces_the_stored_one(tmp_path):
    path = tmp_path / "d.json"
    path.write_text(json.dumps({"values": [1, 2, 3]}))
    sv.save_distribution({"A": 0.1, "B": None}, str(path))
    assert json.loads(path.read_text())["values"] == [1, 2, 3]
