import os
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_real_backtest_001 import _db  # noqa: E402

from validation_engine import ValidationEngine, real_evidence as re_  # noqa: E402
from strategy_lab import real_replay as rr  # noqa: E402
from strategy_lab import strategy_evolution_ai as sev  # noqa: E402


def _recs(n_kda=20, n_eng=20, kda_mu=5.0, eng_mu=-3.0, start=date(2026, 9, 1)):
    out, d = [], start
    for i in range(n_kda + n_eng):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        kda = i < n_kda
        out.append({"trading_date": d.isoformat(), "pnl": (kda_mu if kda else eng_mu) + (i % 5 - 2),
                    "strategy": "KDA_AUTHORITY" if kda else "Selection_Engine", "direction": "BUY" if kda else "SHORT"})
        d += timedelta(days=3)
    return out


def test_segments_use_real_sleeves_and_need_two_groups():
    r = re_.segment_result("P", _recs(), 50000)
    assert {m.market for m in r.market_results} == {"kda_carry", "engine_short"}
    assert r.pass_count == 1 and r.total_tested == 2 and not r.passed
    by = {m.market: m for m in r.market_results}
    assert by["kda_carry"].passed and not by["engine_short"].passed
    assert re_.segment_result("P", _recs(n_eng=3), 50000) is None          # one usable group: not run, not faked


def test_stability_flags_outlier_dependence_and_needs_evidence():
    recs = _recs(n_kda=40, n_eng=0, kda_mu=-1.0)
    recs[0]["pnl"] = 500.0                                                  # a single trade carries the whole result
    r = re_.stability_result("P", recs)
    assert r.cliff_detected and not r.passed and r.optimal_params["mean_all"] > 0 >= r.optimal_params["mean_without_best_10pct"]
    steady = re_.stability_result("P", _recs(n_kda=40, n_eng=0, kda_mu=5.0))
    assert steady.passed and not steady.cliff_detected
    assert re_.stability_result("P", _recs(n_kda=10, n_eng=0)) is None


def test_regime_stage_groups_by_market_state_and_skips_when_unlabelled():
    recs = _recs(n_kda=24, n_eng=0)
    labels = {r["trading_date"]: ("UP" if i % 2 else "DOWN") for i, r in enumerate(recs)}
    for r in recs:
        r["pnl"] = 10.0 if labels[r["trading_date"]] == "UP" else -10.0
    res = re_.regime_result("P", recs, 50000, labels=labels)
    by = {x.regime: x for x in res.regime_results}
    assert by["UP"].passed and not by["DOWN"].passed and res.weakest_regime == "DOWN"
    assert re_.regime_result("P", recs, 50000, labels={}) is None


def test_date_state_labels_come_from_the_price_panel():
    p = _db(days=200, n_sym=160)
    import sqlite3
    last = sqlite3.connect(p).execute("select max(trade_date) from ohlcv_daily").fetchone()[0]
    labels = re_.date_state_labels([last], p)
    assert labels.get(last) in ("UP", "RANGE", "DOWN")
    assert re_.date_state_labels([last], os.path.join(os.path.dirname(p), "none.db")) == {}


def test_engine_runs_real_stages_only_and_unrun_stages_do_not_score_zero():
    recs = _recs(n_kda=40, n_eng=0, kda_mu=5.0)
    eng = ValidationEngine(n_mc_runs=200)
    with_records = eng.validate("P", [r["pnl"] for r in recs], 50000, print_report=False, records=recs)
    without = eng.validate("P", [r["pnl"] for r in recs], 50000, print_report=False)
    assert without.cross_market is None and without.sensitivity is None and without.regime is None
    assert all(s.detail.startswith("Not run") for s in without.stage_scores if s.stage in ("cross_market", "sensitivity", "regime"))
    assert with_records.sensitivity is not None                                  # stability stage ran on real records
    assert without.overall_score > 0                                            # unrun stages are not counted as zeros


def test_validation_needs_no_simulated_stage_calls(monkeypatch):
    called = []
    for cls in (eng_cls := [type(ValidationEngine(n_mc_runs=10)._cross_mkt), type(ValidationEngine(n_mc_runs=10)._sensitivity),
                            type(ValidationEngine(n_mc_runs=10)._regime)]):
        monkeypatch.setattr(cls, "run", lambda *a, **k: called.append(1))
    recs = _recs(n_kda=40, n_eng=0)
    ValidationEngine(n_mc_runs=50).validate("P", [r["pnl"] for r in recs], 50000, print_report=False, records=recs)
    assert not called


def test_evolution_uses_real_replay_approves_nothing_on_noise_and_never_boosts_confidence(monkeypatch):
    monkeypatch.setattr(rr, "DB_PATH", _db(days=420, n_sym=140))
    ev = sev.StrategyEvolutionAI()
    ev.generations, ev.pop_size = 4, 10
    assert ev.run_evolution("Mean_Reversion") == []                             # random prices: no variant is clearly good
    assert ev.run_evolution("Iron_Condor_Range") == []                          # no daily-bar definition
    assert all(p.get("confidence_modifier", 0.0) == 0.0 for p in sev.EVOLVED_PARAMS.values())


def test_evolution_fitness_is_measured_not_a_formula(monkeypatch):
    monkeypatch.setattr(rr, "DB_PATH", _db(days=420, n_sym=140))
    ev = sev.StrategyEvolutionAI()
    ev._ctx = rr._context(rr.DB_PATH)
    a = sev.StrategyVariant("Mean_Reversion", volume_ratio=0.0, stop_loss_pct=0.02, target_multiplier=2.0)
    b = sev.StrategyVariant("Mean_Reversion", volume_ratio=0.0, stop_loss_pct=0.02, target_multiplier=4.0)
    fa, fb = ev._evaluate(a), ev._evaluate(b)
    assert fa != fb and -5 < fa < 5                                             # the old formula gave 4.0 + ... for a
    src = open(os.path.join("strategy_lab", "strategy_evolution_ai.py"), encoding="utf-8").read()
    assert "score = v.target_multiplier * 2.0" not in src and "backtest_variant" not in src
