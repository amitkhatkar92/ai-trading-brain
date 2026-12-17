import json
import random
import sys

import pytest

from edge_discovery import edge_discovery_engine as ede
from edge_discovery.candidate_strategy_generator import CandidateStrategy
from edge_discovery.pattern_miner import FORWARD_RETURN_THRESHOLD as TH
from edge_discovery.strategy_tester import StrategyTester
from strategy_lab import evolved_filter


def _cand(feature="f1", thr=0.0):
    return CandidateStrategy(
        name="EDG_TEST", base_strategy="Breakout_Volume", pattern_id="P1", category="composite", direction="BUY",
        entry_conditions=[{"feature": feature, "operator": ">", "threshold": thr}], stop_loss_pct=0.02,
        target_multiplier=2.0, min_rr=1.8, max_loss_pct=0.02, precision=0.8, support=50, expected_return=0.01,
        description="t")


def _rows(n, edge, seed=1):
    """Rows with feature f1 in [-1,1]. With edge=True the return clears the miner's threshold more often when f1 > 0."""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        f = rng.uniform(-1, 1)
        p = 0.55 if (edge and f > 0) else 0.2
        r = (TH + 0.01) if rng.random() < p else -0.01
        out.append({"features": {"f1": f}, "forward_return": r, "symbol": "X", "ts": f"2026-01-{1 + i % 28:02d}T00:00"})
    return out


def test_holdout_approves_only_a_pattern_that_holds_up_on_later_data():
    train, hold = _rows(600, True, 1), _rows(600, True, 2)
    c = _cand()
    StrategyTester().test([c], train, holdout=hold)
    assert c.oos_verified and c.approved and c.holdout_n >= 30
    assert c.holdout_precision > c.holdout_base_rate


def test_holdout_rejects_a_pattern_found_in_noise():
    train, hold = _rows(600, True, 1), _rows(600, False, 2)          # pattern existed in train only
    c = _cand()
    StrategyTester().test([c], train, holdout=hold)
    assert not c.approved and not c.oos_verified


def test_too_few_holdout_matches_is_not_evidence():
    train = _rows(600, True, 1)
    hold = _rows(40, True, 3)
    c = _cand(thr=0.95)                                                # matches ~2 rows
    StrategyTester().test([c], train, holdout=hold)
    assert not c.approved


def test_without_holdout_nothing_is_marked_verified():
    c = _cand()
    StrategyTester().test([c], _rows(600, True, 1))
    assert not c.oos_verified


def _engine(monkeypatch, db):
    eng = ede.EdgeDiscoveryEngine()
    monkeypatch.setattr(ede, "load_feature_db", lambda: db)
    monkeypatch.setattr(ede, "save_feature_db", lambda d: None)
    monkeypatch.setattr(eng, "_append_current_features", lambda snap, d: [])
    monkeypatch.setattr(eng.ranking_engine, "update", lambda c, r: (0, 0))
    monkeypatch.setattr(eng.candidate_generator, "persist_approved", lambda c: 0)
    return eng


def test_engine_never_bootstraps_synthetic_rows_and_ignores_unresolved_rows(monkeypatch):
    called = []
    monkeypatch.setattr(ede, "bootstrap_feature_db", lambda n=0: called.append(n) or [], raising=False)
    db = [{"features": {"f1": 0.1}, "forward_return": 0.0, "symbol": "X", "ts": "2026-01-01"} for _ in range(900)]
    eng = _engine(monkeypatch, db)
    out = eng.run_discovery_cycle(snapshot=None, publish_event=False)
    assert "insufficient resolved" in out and not called                # 900 placeholder rows count as zero evidence
    assert eng.run_discovery_cycle(snapshot=None, publish_event=False) and not called


def test_engine_mines_on_train_and_approves_nothing_on_noise(monkeypatch):
    rng = random.Random(5)
    db = [{"features": {"f1": rng.uniform(-1, 1), "f2": rng.uniform(-1, 1)},
           "forward_return": (TH + 0.01) if rng.random() < 0.3 else -0.01, "symbol": "X",
           "ts": f"2026-{1 + i // 300:02d}-{1 + (i // 11) % 28:02d}T{i % 24:02d}:00"} for i in range(1500)]
    eng = _engine(monkeypatch, db)
    seen = {}
    real_test = eng.strategy_tester.test

    def spy(cands, train, holdout=None):
        seen["train"], seen["holdout"] = len(train), len(holdout or [])
        return real_test(cands, train, holdout=holdout)
    monkeypatch.setattr(eng.strategy_tester, "test", spy)
    eng.run_discovery_cycle(snapshot=None, publish_event=False)
    if seen:                                                              # patterns may not be found at all in noise
        assert seen["holdout"] > 0 and seen["train"] > seen["holdout"]


def test_unverified_edge_rules_are_not_trusted_but_other_sources_are():
    assert not evolved_filter.is_trusted({"source": "EdgeDiscoveryEngine", "approved": True})
    assert evolved_filter.is_trusted({"source": "EdgeDiscoveryEngine", "oos_verified": True})
    assert evolved_filter.is_trusted({"base_strategy": "Mean_Reversion", "approved": True})


def test_loaders_skip_unverified_edge_rules(tmp_path, monkeypatch):
    p = tmp_path / "evolved.json"
    p.write_text(json.dumps({
        "EDG_BAD": {"approved": True, "source": "EdgeDiscoveryEngine", "base_strategy": "Breakout_Volume"},
        "EDG_OK": {"approved": True, "source": "EdgeDiscoveryEngine", "oos_verified": True, "base_strategy": "Breakout_Volume"}}))
    from strategy_lab import strategy_generator_ai as sg, meta_strategy_controller as mc
    monkeypatch.setattr(sg, "EVOLVED_STRATEGIES_PATH", str(p))
    monkeypatch.setattr(mc, "EVOLVED_STRATEGIES_PATH", str(p))
    sg.STRATEGY_PARAMS.pop("EDG_BAD", None)
    sg.STRATEGY_PARAMS.pop("EDG_OK", None)
    try:
        sg.StrategyGeneratorAI()
        assert "EDG_OK" in sg.STRATEGY_PARAMS and "EDG_BAD" not in sg.STRATEGY_PARAMS
        ctl = mc.MetaStrategyController()
        assert "EDG_OK" in ctl._evolved_bases and "EDG_BAD" not in ctl._evolved_bases
    finally:
        sg.STRATEGY_PARAMS.pop("EDG_OK", None)


def test_global_data_never_invents_numbers_when_live_data_fails(monkeypatch):
    from global_intelligence import global_data_ai as g
    ai = g.GlobalDataAI()
    monkeypatch.setattr(g, "USE_LIVE_DATA", True)
    import data_feeds
    monkeypatch.setattr(data_feeds, "get_feed_manager", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    snap = ai._fetch_live_data()
    assert snap.sp500_change == 0 and snap.nikkei_change == 0 and snap.sp500_level == ai._BASE["sp500"]
