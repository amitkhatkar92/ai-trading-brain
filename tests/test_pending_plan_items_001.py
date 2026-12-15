"""Plan items completed on 2026-12-07: automatic live guards, retired gap signal bookkeeping, scale-up gate,
and the performance-tracker startup recursion fix."""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np

from positional_research import momentum_sleeve as ms
from research_governance import scaleup_gate as sg
from selection_engine import scorecard as sc
from selection_engine import settings as S

TODAY = date(2026, 12, 31)


# ── engine SHORT live guard ─────────────────────────────────────────────────

def _scorecard(tmp_path: Path, days=45, gross=1.0):
    rng = np.random.default_rng(1)
    with (tmp_path / "scorecard.jsonl").open("w", encoding="utf-8") as f:
        for i in range(days):
            f.write(json.dumps({"as_of": f"2026-10-{(i % 28) + 1:02d}-{i}", "down_implementable": gross + float(rng.normal(0, 0.3)),
                                "up_implementable": -1.0}) + "\n")


def _live(n, pnl, direction="SHORT", day=None):
    d = (day or TODAY - timedelta(days=3)).isoformat()
    return [{"trading_date": d, "pnl": pnl, "strategy": S.STRATEGY_NAME, "direction": direction} for _ in range(n)]


def test_strong_simulated_evidence_keeps_short_active_without_live_trades(tmp_path):
    _scorecard(tmp_path)
    assert sc.update_allocation(tmp_path, live_rows=[], today=TODAY)["SHORT"]["state"] == "ACTIVE"


def test_losing_live_shorts_pause_short_despite_simulated_evidence(tmp_path):
    _scorecard(tmp_path)
    out = sc.update_allocation(tmp_path, live_rows=_live(30, -10.0), today=TODAY)
    assert out["SHORT"]["state"] == "PAUSED" and "live guard" in out["SHORT"]["reason"]
    assert out["SHORT"]["n_picks"] == 0


def test_too_few_live_trades_or_positive_live_net_does_not_pause(tmp_path):
    _scorecard(tmp_path)
    assert sc.update_allocation(tmp_path, live_rows=_live(29, -10.0), today=TODAY)["SHORT"]["state"] == "ACTIVE"
    assert sc.update_allocation(tmp_path, live_rows=_live(30, 5.0), today=TODAY)["SHORT"]["state"] == "ACTIVE"


def test_old_live_trades_age_out_so_a_pause_cools_off(tmp_path):
    _scorecard(tmp_path)
    old = _live(40, -10.0, day=TODAY - timedelta(days=S.LIVE_GUARD_DAYS + 5))
    assert sc.update_allocation(tmp_path, live_rows=old, today=TODAY)["SHORT"]["state"] == "ACTIVE"


def test_guard_only_counts_engine_shorts(tmp_path):
    _scorecard(tmp_path)
    other = _live(40, -10.0, direction="BUY") + [dict(r, strategy="KDA_AUTHORITY") for r in _live(40, -10.0)]
    assert sc.update_allocation(tmp_path, live_rows=other, today=TODAY)["SHORT"]["state"] == "ACTIVE"


# ── momentum sleeve failure rule ────────────────────────────────────────────

def _mrows(pnls):
    return [{"trading_date": f"2027-01-{i + 1:02d}", "pnl": p, "strategy": ms.STRATEGY_NAME} for i, p in enumerate(pnls)]


def test_sleeve_pauses_new_entries_only_after_enough_trades_and_a_bad_mean(monkeypatch):
    monkeypatch.delenv("MOMENTUM_IGNORE_FAIL_RULE", raising=False)
    bad = -0.02 * ms.NOTIONAL_INR
    assert not ms.paused_by_evidence(_mrows([bad] * 9))               # too few
    assert ms.paused_by_evidence(_mrows([bad] * 10))
    assert not ms.paused_by_evidence(_mrows([-0.005 * ms.NOTIONAL_INR] * 10))   # mild loss: continue
    assert not ms.paused_by_evidence(_mrows([bad] * 5 + [-bad] * 5))
    monkeypatch.setenv("MOMENTUM_IGNORE_FAIL_RULE", "true")
    assert not ms.paused_by_evidence(_mrows([bad] * 12))


def test_a_paused_sleeve_makes_no_signal(tmp_path, monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(ms, "paused_by_evidence", lambda rows=None: True)
    (tmp_path / ms.RANKS_FILE).write_text(json.dumps({"as_of": "2026-12-07", "names": [
        {"symbol": "CUPID", "mom": 4.0, "close": 440.0, "adv_cr": 500.0}]}), encoding="utf-8")
    om = type("O", (), {"get_open_orders": lambda self: []})()
    assert ms.run_momentum_sleeve_bridge(om, datetime(2026, 12, 8, 10, 5), tmp_path, lambda s: {"CUPID": 441.0}) == []


# ── scale-up gate ───────────────────────────────────────────────────────────

def _trades(n, pnl, strategy="KDA_AUTHORITY", direction="BUY", start=date(2026, 12, 10)):
    return [{"trading_date": (start + timedelta(days=i)).isoformat(), "pnl": pnl + (1 if i % 2 else -1) * 3.0,
             "strategy": strategy, "direction": direction} for i in range(n)]


BOTH = {"up": True, "down": True, "sessions": 80}
GOOD_EXCESS = [0.8, 1.2, 0.5, 1.6, 0.9, 1.1, 0.7, 1.4, 0.6, 1.0] * 3   # 30 trades, clearly positive


def test_gate_is_not_ready_with_too_few_trades_and_too_little_time():
    r = sg.evaluate(_trades(20, 50.0), today=date(2026, 12, 20), capital=50000, regimes=BOTH, recon_clean=True)
    assert r["verdict"] == "NOT_READY" and {"trades", "days"} <= set(r["failing"])


def test_gate_is_ready_when_every_criterion_holds():
    rows = _trades(70, 40.0) + _trades(40, 40.0, strategy="Selection_Engine", direction="SHORT") + _trades(
        10, 40.0, strategy="Momentum_Positional")
    r = sg.evaluate(rows, today=date(2027, 3, 5), capital=50000, regimes=BOTH, recon_clean=True, excess=GOOD_EXCESS)
    assert r["verdict"] == "READY_FOR_OWNER_REVIEW", r["failing"]


def test_gate_requires_beating_the_market_not_just_profit():
    rows = _trades(70, 40.0) + _trades(40, 40.0, strategy="Selection_Engine", direction="SHORT")
    base = dict(today=date(2027, 3, 5), capital=50000, regimes=BOTH, recon_clean=True)
    assert "net_positive" not in sg.evaluate(rows, **base, excess=[-0.5, 0.1] * 15)["failing"]
    for ex in ([-0.5, 0.1] * 15, [0.5, 0.2, 0.9] * 4, [], None):
        r = sg.evaluate(rows, **base, excess=ex) if ex is not None else sg.evaluate(rows, **base, excess=None)
        assert "beats_market" in r["failing"], ex
    assert "beats_market" not in sg.evaluate(rows, **base, excess=GOOD_EXCESS)["failing"]


def test_gate_blocks_on_each_single_failure():
    rows = _trades(70, 40.0) + _trades(40, 40.0, strategy="Selection_Engine", direction="SHORT")
    base = dict(today=date(2027, 3, 5), capital=50000, regimes=BOTH, recon_clean=True, excess=GOOD_EXCESS)
    assert "regimes" in sg.evaluate(rows, **{**base, "regimes": {"up": True, "down": False, "sessions": 80}})["failing"]
    assert "regimes" in sg.evaluate(rows, **{**base, "regimes": None})["failing"]
    assert "reconciled" in sg.evaluate(rows, **{**base, "recon_clean": False})["failing"]
    assert "reconciled" in sg.evaluate(rows, **{**base, "recon_clean": None})["failing"]
    losing = _trades(110, -20.0)
    assert "net_positive" in sg.evaluate(losing, **base)["failing"]
    crash = _trades(55, 40.0) + [{"trading_date": "2027-02-01", "pnl": -6000.0, "strategy": "KDA_AUTHORITY", "direction": "BUY"}] + _trades(
        55, 40.0, start=date(2027, 2, 2))
    assert "drawdown" in sg.evaluate(crash, **base)["failing"]
    one_sleeve = _trades(110, 40.0)
    assert "concentration" in sg.evaluate(one_sleeve, **base)["failing"]


def test_housekeeping_orphan_closes_and_pre_plan_trades_are_ignored():
    rows = _trades(5, 10.0, strategy="ORPHAN_ADOPTED") + _trades(5, 10.0, start=date(2026, 11, 1))
    assert sg.evaluate(rows, today=date(2027, 3, 5), capital=50000, regimes=BOTH, recon_clean=True)["criteria"]["trades"]["value"] == 0


def test_drawdown_helper_and_idempotent_record(tmp_path):
    assert sg.max_drawdown_pct([100, -300, 50, -100], 10000) == 3.5
    p = str(tmp_path / "g.jsonl")
    kw = dict(rows=[], capital=50000, regimes=BOTH, recon_clean=True)
    assert sg.record_daily(date(2026, 12, 8), p, **kw)["status"] == "OK"
    assert sg.record_daily(date(2026, 12, 8), p, **kw)["status"] == "ALREADY_RECORDED"
    assert sg.record_daily(date(2026, 12, 9), str(tmp_path / "nodir" / "g.jsonl"), rows=None, capital=1)["status"] in ("OK", "ERROR")


def test_reconciliation_reader(tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_text(json.dumps({"date": "2027-02-20", "phantom_closes": []}) + "\n", encoding="utf-8")
    assert sg.reconciliation_clean(str(p), today=date(2027, 3, 1)) is True
    p.write_text(json.dumps({"date": "2027-02-20", "phantom_closes": [{"order_id": "x"}]}) + "\n", encoding="utf-8")
    assert sg.reconciliation_clean(str(p), today=date(2027, 3, 1)) is False
    assert sg.reconciliation_clean(str(tmp_path / "missing.jsonl")) is None


# ── performance tracker startup (recursion) ─────────────────────────────────

def test_tracker_is_published_before_its_startup_freeze_check(tmp_path, monkeypatch):
    import learning_system.strategy_performance_tracker as spt
    perf = tmp_path / "perf.json"
    perf.write_text(json.dumps({"S1": {"name": "S1", "total_trades": 3}}), encoding="utf-8")
    monkeypatch.setattr(spt, "PERF_FILE", str(perf))
    monkeypatch.setattr(spt, "_TRACKER", None)
    seen = {}
    orig = spt.StrategyPerformanceTracker._check_disable

    def spy(self, s):
        seen["singleton_is_self"] = spt._TRACKER is self
        return orig(self, s)
    monkeypatch.setattr(spt.StrategyPerformanceTracker, "_check_disable", spy)
    t = spt.get_performance_tracker()
    assert t is spt._TRACKER
    assert seen.get("singleton_is_self", True) is True


def test_governance_and_wiring_strings():
    reg = json.loads(Path("research_governance/experiments.json").read_text(encoding="utf-8"))
    ids = {e["id"] for e in reg["experiments"]} if isinstance(reg, dict) else {e["id"] for e in reg}
    assert {"momentum_sleeve_live", "scale_up_gate"} <= ids
    src = Path("orchestrator/master_orchestrator.py").read_text(encoding="utf-8")
    assert "research_governance.scaleup_gate import record_daily" in src
