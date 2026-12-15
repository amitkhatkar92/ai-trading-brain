"""DTA-TREND-EXPOSURE-001: fewer new carries in a downtrend; trend-understanding ledger."""
import json

from research_governance import market_context as mc

DOWN = {"label": "DOWN", "ret20_pct": -3.0, "above_ma20": False}
UP = {"label": "UP", "ret20_pct": 3.0, "above_ma20": True}


def test_capacity_is_cut_only_in_a_downtrend_and_never_below_one():
    assert mc.exposure_cap(5, UP) == 5 and mc.exposure_cap(5, {"label": "RANGE"}) == 5
    assert mc.exposure_cap(5, DOWN) == 3 and mc.exposure_cap(1, DOWN) == 1 and mc.exposure_cap(5, None) == 5


def test_trend_position_cap_fails_open_and_respects_switch(monkeypatch):
    import config
    monkeypatch.setattr(mc, "cached_state", lambda *a, **k: DOWN)
    monkeypatch.setattr(config, "ENABLE_TREND_EXPOSURE_CAP", True, raising=False)
    assert mc.trend_position_cap(5) == 3
    monkeypatch.setattr(config, "ENABLE_TREND_EXPOSURE_CAP", False, raising=False)
    assert mc.trend_position_cap(5) == 5
    monkeypatch.setattr(config, "ENABLE_TREND_EXPOSURE_CAP", True, raising=False)
    monkeypatch.setattr(mc, "cached_state", lambda *a, **k: 1 / 0)
    assert mc.trend_position_cap(5) == 5


def test_ledger_records_once_a_day_and_scores_agreement(tmp_path, monkeypatch):
    p = str(tmp_path / "t.jsonl")
    monkeypatch.setattr(mc, "market_state", lambda *a, **k: DOWN)
    monkeypatch.setattr(mc, "_system_view", lambda *a, **k: "bull_trend")
    out = mc.record_daily("2026-12-15", p, base_positions=5)
    assert out == {"days": 1, "scored": 1, "agreement": 0.0}          # system said UP, market was DOWN
    row = json.loads(open(p).read())
    assert row["label"] == "DOWN" and row["system_label"] == "UP" and row["cap"] == 3
    assert mc.record_daily("2026-12-15", p, base_positions=5)["days"] == 1   # idempotent


def test_orchestrator_uses_the_trend_cap_for_the_main_lane_only():
    src = open("orchestrator/master_orchestrator.py", encoding="utf-8").read()
    assert "_exec_max_positions = _trend_cap(_exec_max_positions)" in src
    assert "_se_cfg.LANE_MAX_POSITIONS, True" in src and "_mom_cfg.MAX_NAMES, True" in src   # other lanes untouched
