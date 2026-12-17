import json
import os
import sqlite3
import tempfile
from datetime import date, timedelta
from types import SimpleNamespace as NS

import numpy as np
import pytest

from strategy_lab import real_replay as rr
from strategy_lab.backtesting_ai import BacktestingAI
from research_governance import evidence_policy as ep


def _db(drift=0.0, n_sym=130, days=330, seed=1):
    p = os.path.join(tempfile.mkdtemp(), "m.db")
    con = sqlite3.connect(p)
    con.execute("create table ohlcv_daily(symbol text, trade_date text, open real, high real, low real, close real, volume real)")
    rng = np.random.default_rng(seed)
    ds, d = [], date.today() - timedelta(days=days * 7 // 5 + 5)
    while len(ds) < days:
        if d.weekday() < 5:
            ds.append(d.isoformat())
        d += timedelta(days=1)
    for s in range(n_sym):
        px = 100.0
        for i, dt in enumerate(ds):
            o = px
            px *= 1 + rng.normal(0, 0.015)
            vol = 4e6 * (40 if i % 20 == 0 else 1)           # periodic volume bursts so the breakout setup fires
            con.execute("insert into ohlcv_daily values (?,?,?,?,?,?,?)", (f"S{s}.NS", dt, o, max(o, px) * 1.004, min(o, px) * 0.996, px, vol))
    con.commit(); con.close()
    return p


def test_replay_on_noise_finds_no_edge_and_charges_costs(tmp_path):
    res = rr.replay(_db())
    assert set(res) == set(rr.SETUPS)
    for name, r in res.items():
        assert r["entries"] > 0 and r["mean_net_excess_pct"] is not None
        assert r["mean_net_excess_pct"] < 0.5                 # random prices: no real edge, and 0.35% cost is charged
        assert r["verdict"] in (ep.UNDECIDED, ep.BAD)


def test_too_little_data_is_undecided_never_bad(monkeypatch):
    monkeypatch.setattr(rr, "MIN_DAYS", 10_000)
    res = rr.replay(_db(days=140, n_sym=120))
    assert res and all(r["verdict"] == ep.UNDECIDED for r in res.values())


def test_replay_never_raises_without_a_database(tmp_path):
    assert rr.run_daily(str(tmp_path / "none.db"), str(tmp_path / "c.json"))["status"] in ("ERROR", "NO_DATA")


def test_cache_roundtrip_staleness_and_unmapped_names(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"computed_on": date.today().isoformat(),
                             "results": {"Mean_Reversion": {"verdict": ep.BAD}, "Breakout_Volume": {"verdict": ep.UNDECIDED}}}))
    rr._CACHE["mtime"] = None
    assert rr.strategy_verdict("Mean_Reversion", str(p)) == ep.BAD
    assert rr.strategy_verdict("Breakout_Volume", str(p)) == ep.UNDECIDED
    assert rr.strategy_verdict("Iron_Condor_Range", str(p)) is None             # no replay for options
    assert rr.strategy_verdict("knowledge_referred", str(p)) is None
    assert rr.strategy_verdict("Mean_Reversion", str(p), today=date.today() + timedelta(days=rr.MAX_AGE_DAYS + 1)) is None
    assert rr.strategy_verdict("Mean_Reversion", str(tmp_path / "missing.json")) is None


def _sig(name, conf=6.0, **kw):
    d = dict(strategy_name=name, confidence=conf, selection_engine=False, positional_sleeve=False)
    d.update(kw)
    return NS(**d)


def test_gate_rejects_only_a_clearly_bad_replay_and_never_adds_confidence(monkeypatch):
    verdicts = {"Mean_Reversion": ep.BAD, "Breakout_Volume": ep.UNDECIDED, "Trend_Pullback": ep.GOOD}
    monkeypatch.setattr(rr, "strategy_verdict", lambda name, *a, **k: verdicts.get(name))
    bt = BacktestingAI.__new__(BacktestingAI)
    sigs = [_sig("Mean_Reversion"), _sig("Breakout_Volume"), _sig("Trend_Pullback"), _sig("Iron_Condor_Range"),
            _sig("Mean_Reversion"), _sig("anything", selection_engine=True)]
    sigs[-1].selection_engine = True
    out = bt.filter_by_backtest(sigs, vix=14.0, regime=None)
    assert [s.strategy_name for s in out] == ["Breakout_Volume", "Trend_Pullback", "Iron_Condor_Range", "anything"]
    assert all(s.confidence == 6.0 for s in out)                       # the fabricated Sharpe boost is gone


def test_gate_fails_open_when_the_replay_module_errors(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(rr, "strategy_verdict", boom)
    out = BacktestingAI.__new__(BacktestingAI).filter_by_backtest([_sig("Mean_Reversion")], vix=14.0, regime=None)
    assert len(out) == 1 and out[0].confidence == 6.0


def test_no_random_generator_in_the_live_gate_and_replay_is_wired_post_market():
    src = open(os.path.join("strategy_lab", "backtesting_ai.py"), encoding="utf-8").read()
    body = src[src.index("def filter_by_backtest"):src.index("def run_full_backtest")]
    body = "\n".join(l for l in body.splitlines() if not l.strip().startswith("#"))
    assert "random" not in body and "boost" not in body
    orch = open(os.path.join("orchestrator", "master_orchestrator.py"), encoding="utf-8").read()
    assert "from strategy_lab.real_replay import run_daily" in orch
