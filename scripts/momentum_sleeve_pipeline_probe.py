"""Momentum-sleeve downstream gate probe (diagnostic, paper-safe).

Builds the sleeve's real signals from the latest momentum ranks (computed from the market database when the
ranks file is missing) and feeds them through the agent chain in the order the orchestrator uses after the
sleeve joins (CapitalRiskEngine onward). Reports which stage drops what. Builds each agent standalone and
places no orders. Run against a COPY of the data directory, never the live one.

    python scripts/momentum_sleeve_pipeline_probe.py [--positions N] [--regime BULL_TREND] [--vix 16]
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

os.environ["PAPER_TRADING"] = "true"
os.environ["LIVE_TRADING_AUTHORIZED"] = "false"
os.environ.setdefault("PYTEST_CURRENT_TEST", "momentum_sleeve_pipeline_probe")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.selection_engine_pipeline_probe import _names, _portfolio, _snapshot  # noqa: E402


def _signals(n: int):
    from positional_research import momentum_book as mb
    from positional_research import momentum_sleeve as ms
    C, V = mb.load_panel()
    rec = mb.write_latest_ranks(C, V, mb._step_counter(C), out_dir=os.path.join("data", "positional_research"))
    if not rec:
        raise SystemExit("no momentum ranks could be built")
    sigs = []
    for e in rec["names"]:
        if len(sigs) >= n:
            break
        s = ms.build_signal(e, float(e["close"])) if ms.target_quantity(float(e["close"])) > 0 else None
        if s is not None:
            sigs.append(s)
    return rec, sigs


def run(positions: int, regime: str, vix: float, breadth: float, n: int) -> dict:
    rec, sigs = _signals(n)
    snapshot, portfolio = _snapshot(regime, vix, breadth), _portfolio(positions)
    report = {"as_of": rec["as_of"], "in": _names(sigs), "stages": [],
              "notional": {s.symbol: round(s.quantity * s.entry_price) for s in sigs}}

    def stage(name, before, after):
        kept = {s.symbol for s in after}
        report["stages"].append({"stage": name, "in": len(before), "out": len(after),
                                 "dropped": [s.symbol for s in before if s.symbol not in kept]})
        return after

    from risk_control.capital_risk_engine import CapitalRiskEngine
    from risk_control.risk_manager_ai import RiskManagerAI
    from risk_control.portfolio_allocation_ai import PortfolioAllocationAI
    from risk_control.stress_test_ai import StressTestAI
    from risk_control.correlation_engine import CorrelationEngine
    from risk_control.smart_execution import SmartExecutionEngine
    from market_simulation.simulation_engine import SimulationEngine
    from risk_guardian import FailSafeRiskGuardian
    from debate_system.multi_agent_debate import MultiAgentDebate
    from decision_ai.decision_engine import DecisionEngine

    cur = stage("CapitalRiskEngine", sigs, CapitalRiskEngine().allocate(sigs, snapshot, portfolio))
    report["qty_after_cre"] = {s.symbol: s.quantity for s in cur}
    checked, _ = RiskManagerAI().filter_with_heat_split(cur)
    cur = stage("RiskManagerAI", cur, checked)
    cur = stage("PortfolioAllocationAI", cur, PortfolioAllocationAI().size_positions(cur, snapshot))
    report["qty_after_sizing"] = {s.symbol: s.quantity for s in cur}
    cur = stage("StressTestAI", cur, StressTestAI().validate(cur, snapshot))
    sim = SimulationEngine(mc_runs=1_000).run(cur, snapshot)
    cur = stage("MarketSimulation", cur, list(sim.approved_trades))
    gd = FailSafeRiskGuardian(total_capital=50_000.0).evaluate(cur, snapshot, portfolio)
    report["guardian"] = {"approved": gd.approved, "reason": getattr(gd, "reason", "")}
    cur = stage("RiskGuardian", cur, list(gd.approved_signals) if gd.approved else [])

    dicts = [{"symbol": s.symbol, "sector": getattr(s, "sector", "OTHER"),
              "direction": getattr(s.direction, "value", str(s.direction)),
              "confidence": max(0.0, min(s.confidence / 10.0, 1.0)), "_original_signal": s} for s in cur]
    dec = CorrelationEngine(max_per_sector=2).reduce_correlation(dicts)
    cur = stage("CorrelationEngine", cur, [d["_original_signal"] for d in dec if d.get("_original_signal")])
    trades = [{"symbol": s.symbol, "sector": getattr(s, "sector", "OTHER"),
               "direction": getattr(s.direction, "value", str(s.direction)),
               "confidence": max(0.0, min(s.confidence / 10.0, 1.0)), "quantity": getattr(s, "quantity", 0),
               "entry_price": s.entry_price, "stop_loss": s.stop_loss, "target": s.target_price,
               "original_signal": s} for s in cur]
    out = SmartExecutionEngine(capital=50_000.0).filter_trades(trades=trades)
    cur = stage("SmartExecution", cur, [t["original_signal"] for t in out if "position_size" in t])
    report["smart_exec_rejections"] = [(t.get("symbol"), t.get("rejection_reason")) for t in out if "rejection_reason" in t]

    debate, engine = MultiAgentDebate(), DecisionEngine()
    approved, verdicts = [], {}
    for s in cur:
        votes = debate.run(s, snapshot)
        d = engine.decide(s, votes, snapshot)
        verdicts[s.symbol] = {"approved": d.approved, "score": round(d.confidence_score, 2),
                              "votes": {v.agent_name: (v.vote, round(v.score, 1)) for v in votes}}
        if d.approved:
            approved.append(s)
    report["debate"] = verdicts
    stage("Debate/Decision", cur, approved)
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--positions", type=int, default=0)
    ap.add_argument("--regime", default="BULL_TREND")
    ap.add_argument("--vix", type=float, default=16.0)
    ap.add_argument("--breadth", type=float, default=0.5)
    ap.add_argument("--n", type=int, default=2)
    a = ap.parse_args()
    rep = run(a.positions, a.regime, a.vix, a.breadth, a.n)
    print(f"AS_OF {rep['as_of']}  INPUT {rep['in']}  notional {rep['notional']}")
    for st in rep["stages"]:
        print(f"{st['stage']:<24} {st['in']:>2} -> {st['out']:>2}  dropped={st['dropped']}")
    for k in ("qty_after_cre", "qty_after_sizing", "guardian", "smart_exec_rejections", "debate"):
        print(k, rep.get(k))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
