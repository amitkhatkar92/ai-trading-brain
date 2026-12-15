"""DTA-MARKET-CONTEXT-001: describe the market, judge trades against it."""
from research_governance import market_context as mc
from research_governance import decision_quality as dq


def _closes(n=40, drift=0.0, names=200):
    dates = [f"2026-11-{i + 1:02d}" if i < 30 else f"2026-12-{i - 29:02d}" for i in range(n)]
    return {f"S{k}": {d: 100 * (1 + drift) ** i for i, d in enumerate(dates)} for k in range(names)}


def test_classification_rules():
    assert mc.classify(3.0, True) == "UP" and mc.classify(-3.0, False) == "DOWN"
    assert mc.classify(3.0, False) == "RANGE" and mc.classify(-1.0, False) == "RANGE"


def test_uptrend_and_downtrend_are_detected_from_prices():
    up = mc.state_from_levels(mc.index_levels(_closes(drift=0.005)))
    dn = mc.state_from_levels(mc.index_levels(_closes(drift=-0.005)))
    assert up["label"] == "UP" and up["ret20_pct"] > 2 and up["above_ma20"]
    assert dn["label"] == "DOWN" and dn["ret20_pct"] < -2


def test_split_steps_do_not_move_the_index():
    c = _closes(drift=0.0)
    d = sorted(c["S0"])[10]
    for dd in sorted(c["S0"])[10:]:
        c["S0"][dd] *= 0.4          # a 60% one-day drop in one name (demerger)
    lv = mc.index_levels(c)
    assert abs(lv[-1][1] - 100.0) < 1e-6


def test_too_little_history_gives_no_state_and_describe_is_plain():
    assert mc.state_from_levels([("2026-12-01", 100.0)] * 5) is None
    assert mc.describe(None) == ""
    s = mc.state_from_levels(mc.index_levels(_closes(drift=0.005)))
    assert "uptrend" in mc.describe(s) and "not proof of skill" in mc.describe(s)
    flat = {"label": "RANGE", "ret20_pct": 1.2, "above_ma20": True}
    assert "sideways" in mc.describe(flat) and "skill" not in mc.describe(flat)


def test_missing_database_never_raises(tmp_path):
    assert mc.market_state(str(tmp_path / "none.db")) is None


def test_excess_returns_subtract_market_for_longs_and_add_back_for_shorts():
    import pandas as pd
    idx = pd.to_datetime(["2026-12-01", "2026-12-02", "2026-12-03"])
    C = pd.DataFrame({f"S{k}": [100.0, 101.0, 102.0] for k in range(150)}, index=idx.strftime("%Y-%m-%d"))
    longs = [{"entry_date": "2026-12-01", "exit_date": "2026-12-03", "return_pct": 5.0, "direction": "BUY"}]
    shorts = [{"entry_date": "2026-12-01", "exit_date": "2026-12-03", "return_pct": 1.0, "direction": "SHORT"}]
    same_day = [{"entry_date": "2026-12-01", "exit_date": "2026-12-01", "return_pct": 9.0, "direction": "BUY"}]
    assert abs(dq.excess_returns(longs, C)[0] - 3.0) < 1e-9        # market +2%
    assert abs(dq.excess_returns(shorts, C)[0] - 3.0) < 1e-9       # short gained 1% while market rose 2%: +3% vs market
    assert dq.excess_returns(same_day, C) == [] and dq.excess_returns(longs, None) == []
