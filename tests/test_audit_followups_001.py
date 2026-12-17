import json
import os
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_real_backtest_001 import _db  # noqa: E402


def _ohlcv(prices):
    p = os.path.join(tempfile.mkdtemp(), "m.db")
    con = sqlite3.connect(p)
    con.execute("create table ohlcv_daily(symbol text, trade_date text, open real, high real, low real, close real, volume real)")
    for sym, series in prices.items():
        for d, c in series:
            con.execute("insert into ohlcv_daily values (?,?,?,?,?,?,?)", (sym, d, c, c, c, c, 1e6))
    con.commit(); con.close()
    return p


def test_forward_return_comes_from_next_session_prices_not_trade_pnl(monkeypatch):
    from edge_discovery import edge_discovery_engine as ede
    db = _ohlcv({"AAA.NS": [("2026-12-10", 100.0), ("2026-12-11", 103.0), ("2026-12-14", 103.0)],
                 "^NSEI": [("2026-12-10", 200.0), ("2026-12-11", 198.0)]})
    rows = [
        {"features": {}, "forward_return": 0.0, "symbol": "AAA.NS", "ts": "2026-12-10T15:35:00"},
        {"features": {}, "forward_return": 0.0, "symbol": "AAA", "ts": "2026-12-10T15:35:00"},       # bare name maps to .NS
        {"features": {}, "forward_return": 0.0, "symbol": "NIFTY", "ts": "2026-12-10T15:35:00"},     # index alias
        {"features": {}, "forward_return": 0.0, "symbol": "AAA.NS", "ts": "2026-12-14T15:35:00"},    # no next session yet
        {"features": {}, "forward_return": 0.02, "symbol": "AAA.NS", "ts": "2026-12-10"},            # already resolved: untouched
    ]
    eng = ede.EdgeDiscoveryEngine()
    assert eng.resolve_forward_returns(rows, db_path=db) == 3
    assert rows[0]["forward_return"] == pytest.approx(0.03) and rows[1]["forward_return"] == pytest.approx(0.03)
    assert rows[2]["forward_return"] == pytest.approx(-0.01)
    assert rows[3]["forward_return"] == 0.0 and rows[4]["forward_return"] == 0.02
    eng.enrich_with_outcomes("AAA.NS", 123.0)                                  # deprecated: must not write anything
    assert rows[3]["forward_return"] == 0.0


def test_forward_return_resolution_never_raises_without_a_database(tmp_path):
    from edge_discovery import edge_discovery_engine as ede
    rows = [{"features": {}, "forward_return": 0.0, "symbol": "AAA", "ts": "2026-12-10"}]
    assert ede.EdgeDiscoveryEngine().resolve_forward_returns(rows, db_path=str(tmp_path / "none.db")) == 0


def test_global_snapshot_maps_every_field_the_feed_provides():
    import dataclasses
    from global_intelligence.global_data_ai import GlobalSnapshot
    from data_feeds import data_feed_manager as m
    src = open(m.__file__, encoding="utf-8").read()
    fields = {f.name for f in dataclasses.fields(GlobalSnapshot)}
    for key in ("eurusd_rate", "eurusd_change", "silver_price", "silver_change", "us10y_change_bps"):
        assert key in fields and f'"{key}"' in src
    assert '"eurusd":' not in src                                               # the old key was not a snapshot field


def test_regime_check_fills_actual_regime_and_records_evidence(tmp_path):
    from research_governance import regime_model_check as rc
    start = date(2026, 6, 1)
    days = []
    d = start
    while len(days) < 90:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    # index_levels needs >= 150 names with a price on a date
    prices = {f"S{i}.NS": [(dt, 100 * (1 + 0.004 * k)) for k, dt in enumerate(days)] for i in range(160)}
    db = _ohlcv(prices)
    hist = [{"ts": f"{dt}T15:00:00", "indicators": {}, "actual_regime": None,
             "probabilities": {"trend_prob": 0.6, "range_prob": 0.2, "volatile_prob": 0.1, "bear_prob": 0.1, "dominant": "bull_trend"}}
            for dt in days[30:70]]
    out = tmp_path / "check.jsonl"
    res = rc.run_daily(db_path=db, out_path=str(out), history=hist, write_history=False)
    assert res["status"] == "OK" and res["filled_today"] > 0
    assert any(r["actual_regime"] == "UP" for r in hist)                      # steady rise: independent label is UP
    assert res["agreement_with_independent_label"] == 1.0
    assert json.loads(out.read_text().splitlines()[-1])["states_seen"] == ["bull_trend"]


def test_regime_check_never_raises(tmp_path):
    from research_governance import regime_model_check as rc
    assert rc.run_daily(db_path=str(tmp_path / "none.db"), out_path=str(tmp_path / "o.jsonl"), history=[{"ts": "2026-01-01"}])["status"] in ("ERROR", "NO_DATA")
