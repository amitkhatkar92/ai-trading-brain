import random

from research_governance import market_context as mc


def _closes(daily_moves, names=150):
    """{symbol: {date: close}} where every name moves with the market plus small noise."""
    rnd = random.Random(1)
    out = {f"S{i}": {} for i in range(names)}
    level = {s: 100.0 for s in out}
    for d, m in enumerate(daily_moves):
        day = f"2026-{1 + d // 28:02d}-{1 + d % 28:02d}"
        for s in out:
            level[s] *= 1 + m / 100 + rnd.uniform(-0.002, 0.002)
            out[s][day] = level[s]
    return out


def _risk(moves):
    closes = _closes(moves)
    levels = mc.index_levels(closes)
    return mc.risk_from_levels(levels, closes)


def test_quiet_rising_market_is_calm():
    r = _risk([0.1] * 80)
    assert r["state"] == "CALM" and r["flags"] == 0


def test_sharp_fall_with_big_daily_swings_is_stressed():
    moves = [0.1] * 65 + [-2.0, 1.5, -2.0, 1.5, -2.0, -1.5, 1.0, -2.0, -1.5, -1.0]
    r = _risk(moves)
    assert r["state"] == "STRESSED" and r["flags"] >= 2
    assert r["drawdown_pct"] < mc.DD_STRESS and r["rv10_pct"] > mc.RV_STRESS


def test_too_little_history_gives_no_state():
    assert _risk([0.1] * 30) is None


def test_stressed_state_cuts_new_position_capacity_like_a_downtrend():
    calm = {"label": "RANGE", "risk": {"state": "CALM"}}
    stressed = {"label": "RANGE", "risk": {"state": "STRESSED"}}
    assert mc.exposure_cap(5, calm) == 5
    assert mc.exposure_cap(5, stressed) == 3
    assert mc.exposure_cap(1, stressed) == 1
    assert mc.exposure_cap(5, {"label": "UP"}) == 5          # state without a risk block is unchanged


def test_is_stressed_follows_state_and_switch_and_fails_open(monkeypatch):
    import config
    monkeypatch.setattr(mc, "cached_state", lambda *a, **k: {"label": "RANGE", "risk": {"state": "STRESSED"}})
    monkeypatch.setattr(config, "ENABLE_RISK_STATE_GATES", True, raising=False)
    assert mc.is_stressed() is True
    monkeypatch.setattr(config, "ENABLE_RISK_STATE_GATES", False, raising=False)
    assert mc.is_stressed() is False
    monkeypatch.setattr(config, "ENABLE_RISK_STATE_GATES", True, raising=False)
    monkeypatch.setattr(mc, "cached_state", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert mc.is_stressed() is False


def test_options_selector_skips_iron_condor_only_when_stressed(monkeypatch):
    from opportunity_engine.options_opportunity_ai import OptionsOpportunityAI
    from models.market_data import RegimeLabel
    from types import SimpleNamespace as NS
    ai = OptionsOpportunityAI.__new__(OptionsOpportunityAI)
    snap = NS(regime=RegimeLabel.RANGE_MARKET, events_today=[])
    chain = NS(symbol="NIFTY", iv_rank=50.0)
    monkeypatch.setattr(mc, "is_stressed", lambda: False)
    assert ai._select_strategy(snap, chain) == "Iron_Condor_Range"
    monkeypatch.setattr(mc, "is_stressed", lambda: True)
    assert ai._select_strategy(snap, chain) is None
    bull = NS(regime=RegimeLabel.BULL_TREND, events_today=[])
    assert ai._select_strategy(bull, chain) == "Bull_Call_Spread"   # directional structures unchanged


def test_describe_mentions_risk_state():
    s = {"label": "RANGE", "ret20_pct": 0.5, "above_ma20": True, "risk": {"state": "STRESSED"}}
    assert "stressed" in mc.describe(s).lower()
    assert mc.describe({"label": "RANGE", "ret20_pct": 0.5, "above_ma20": True}).startswith("Market:")
