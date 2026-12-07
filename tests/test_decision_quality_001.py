"""Decision quality is measured on price moves and R, never on rupees; unplaced approved decisions are still logged."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from research_governance import decision_quality as dq


def _journal(tmp_path, trades):
    rows = []
    for i, (strat, direc, entry, exit_, stop, d0, d1) in enumerate(trades):
        oid = f"O{i}"
        rows.append({"event": "OPEN", "order_id": oid, "symbol": f"S{i}", "direction": direc, "strategy": strat,
                     "fill_status": "FILLED", "actual_fill_price": entry, "initial_stop_loss": stop,
                     "timestamp": f"{d0}T05:00:00+00:00"})
        rows.append({"event": "CLOSE", "order_id": oid, "symbol": f"S{i}", "direction": direc, "strategy": strat,
                     "entry_price": entry, "exit_price": exit_, "pnl": 1.0, "timestamp": f"{d1}T09:00:00+00:00", "reason": "X"})
    p = tmp_path / "j.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return str(p)


def test_verdict_depends_on_direction_and_returns_not_on_rupee_pnl(tmp_path):
    good = [("KDA_AUTHORITY", "BUY", 100.0, 100.0 + 1 + (i % 3), 95.0, "2026-12-01", "2026-12-04") for i in range(25)]
    bad = [("Selection_Engine", "SHORT", 100.0, 100.0 + 1 + (i % 3), 105.0, "2026-12-01", "2026-12-01") for i in range(25)]
    res = dq.summarize(dq.load_decisions(_journal(tmp_path, good + bad)))
    assert res["kda_carry"]["verdict"] == "SUPPORTED" and res["kda_carry"]["direction_right"] == 1.0
    assert res["engine_short"]["verdict"] == "CONTRADICTED"          # shorts that went up were wrong, whatever the pnl field says
    assert res["engine_short"]["mean_r"] < 0


def test_small_samples_are_too_early_and_r_uses_the_initial_stop(tmp_path):
    res = dq.summarize(dq.load_decisions(_journal(tmp_path, [("KDA_AUTHORITY", "BUY", 100.0, 110.0, 95.0, "2026-12-01", "2026-12-04")])))
    assert res["kda_carry"]["verdict"] == "TOO_EARLY" and res["kda_carry"]["mean_r"] == 2.0


def test_housekeeping_and_unfilled_orders_are_skipped(tmp_path):
    rows = _journal(tmp_path, [("ORPHAN_ADOPTED", "BUY", 100.0, 90.0, 95.0, "2026-12-01", "2026-12-04")])
    assert dq.load_decisions(rows) == []
    assert dq.load_decisions(str(tmp_path / "missing.jsonl")) == []


def test_excess_over_universe_for_multi_session_holds(tmp_path):
    dates = [f"2026-12-{d:02d}" for d in range(1, 8)]
    C = pd.DataFrame(100.0 * np.cumprod(np.full((7, 150), 1.01), axis=0), index=dates, columns=[f"X{i}.NS" for i in range(150)])
    j = _journal(tmp_path, [("KDA_AUTHORITY", "BUY", 100.0, 105.0, 95.0, "2026-12-01", "2026-12-04")])
    res = dq.summarize(dq.load_decisions(j), C)
    assert abs(res["kda_carry"]["excess_pct"] - (5.0 - 3.0301)) < 0.01      # universe rose 1% a day for 3 sessions


def test_record_is_idempotent_and_never_raises(tmp_path):
    p, j = str(tmp_path / "o.jsonl"), str(tmp_path / "none.jsonl")
    assert dq.record_daily(date(2026, 12, 8), p, j, panel=pd.DataFrame())["status"] == "OK"
    assert dq.record_daily(date(2026, 12, 8), p, j, panel=pd.DataFrame())["status"] == "ALREADY_RECORDED"


def test_unplaced_approved_decisions_go_to_the_shadow_bench(monkeypatch):
    from orchestrator.master_orchestrator import MasterOrchestrator
    import shadow_bench.bench as bench
    seen = []
    monkeypatch.setattr(bench, "log_shadow", lambda *a, **k: seen.append((a, k)) or True)
    sig = SimpleNamespace(symbol="SWIGGY", direction=SimpleNamespace(value="SHORT"), entry_price=300.0, strategy_name="Selection_Engine")
    MasterOrchestrator._log_unplaced_decision(sig, "BELOW_MIN_POSITION_SIZE")
    assert seen[0][0][:3] == ("approved_not_placed", "SWIGGY", "SHORT")
    assert seen[0][1]["meta"]["reason"] == "BELOW_MIN_POSITION_SIZE"
    MasterOrchestrator._log_unplaced_decision(object(), None)               # malformed input never raises


def test_orchestrator_wiring():
    src = Path("orchestrator/master_orchestrator.py").read_text(encoding="utf-8")
    assert "research_governance.decision_quality import record_daily" in src
    assert src.count("_log_unplaced_decision(") >= 3
