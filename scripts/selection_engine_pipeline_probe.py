"""Selection-engine downstream gate probe (diagnostic, paper-safe).

Feeds the engine's real signals (from data/selection_engine/latest_ranks.json) through the same
agent chain the orchestrator uses, one stage at a time, and reports which stage drops what.
It builds each agent standalone (never MasterOrchestrator) and places no orders.

    python scripts/selection_engine_pipeline_probe.py [--positions N] [--regime BULL_MARKET] [--vix 16]
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

os.environ["PAPER_TRADING"] = "true"
os.environ["LIVE_TRADING_AUTHORIZED"] = "false"
os.environ.setdefault("PYTEST_CURRENT_TEST", "selection_engine_pipeline_probe")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _snapshot(regime: str, vix: float, breadth: float):
    from models.market_data import IndexData, MarketSnapshot, RegimeLabel, VolatilityLevel
    vol = VolatilityLevel.HIGH if vix >= 20 else VolatilityLevel.MEDIUM if vix >= 13 else VolatilityLevel.LOW
    idx = {"NIFTY": IndexData(symbol="NIFTY", ltp=24000.0, open=24000.0, high=24100.0, low=23900.0,
                              close=24000.0, volume=0)}
    return MarketSnapshot(timestamp=datetime.now(), indices=idx, regime=RegimeLabel[regime.upper()],
                          volatility=vol, vix=vix, market_breadth=breadth)


def _portfolio(n_positions: int, capital: float = 50_000.0):
    from models.portfolio import Portfolio, Position
    pf = Portfolio(capital=capital, peak_capital=capital)
    for i in range(n_positions):
        sym = f"HELD{i}"
        pf.positions[sym] = Position(symbol=sym, quantity=5, avg_entry_price=500.0, ltp=500.0,
                                     stop_loss=490.0, target_price=520.0, strategy_name="KDA_AUTHORITY",
                                     has_live_ltp=True)
    return pf


def _names(sigs):
    return [f"{s.symbol}:{getattr(s.direction, 'value', s.direction)}" for s in sigs]


def run(positions: int, regime: str, vix: float, breadth: float, short_n: int, long_n: int) -> dict:
    import json
    from selection_engine import settings as S
    from selection_engine.live import _bare, _sector_map, build_signal
    sectors = _sector_map()

    ranks = json.loads((S.DATA_DIR / "latest_ranks.json").read_text(encoding="utf-8"))
    sigs = []
    for side, key, n in (("SHORT", "final_down", short_n), ("LONG", "final_up", long_n)):
        for sym in ranks[key][:n]:
            e = ranks["names"][sym]
            s = build_signal(sym, side, e, float(e["close"]))
            if s is not None:
                s.sector = sectors.get(_bare(sym)) or sym
                sigs.append(s)

    snapshot, portfolio = _snapshot(regime, vix, breadth), _portfolio(positions)
    report = {"in": _names(sigs), "stages": []}

    def stage(name, before, after):
        kept = {s.symbol for s in after}
        report["stages"].append({"stage": name, "in": len(before), "out": len(after),
                                 "dropped": [f"{s.symbol}:{getattr(s.direction, 'value', s.direction)}"
                                             for s in before if s.symbol not in kept]})
        return after

    from strategy_lab.backtesting_ai import BacktestingAI
    from strategy_lab.meta_strategy_controller import MetaStrategyController
    from strategy_lab.strategy_generator_ai import StrategyGeneratorAI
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

    cur = sigs
    gen = StrategyGeneratorAI(meta_controller=MetaStrategyController())
    cur = stage("StrategyLab.assign", cur, gen.assign_strategy(cur, snapshot, excluded_strategies=set()))
    report["strategies_after_assign"] = sorted({s.strategy_name for s in cur})
    cur = stage("StrategyLab.backtest", cur, BacktestingAI().filter_by_backtest(cur, vix=snapshot.vix, regime=snapshot.regime))
    cur = stage("CapitalRiskEngine", cur, CapitalRiskEngine().allocate(cur, snapshot, portfolio))

    rm = RiskManagerAI()
    checked, _heat_blocked = rm.filter_with_heat_split(cur)
    cur = stage("RiskManagerAI", cur, checked)
    sized = PortfolioAllocationAI().size_positions(cur, snapshot)
    cur = stage("PortfolioAllocationAI", cur, sized)
    cur = stage("StressTestAI", cur, StressTestAI().validate(cur, snapshot))
    report["qty_after_sizing"] = {s.symbol: s.quantity for s in cur}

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
                              "votes": {v.agent_name: round(v.score, 1) for v in votes}}
        if d.approved:
            approved.append(s)
    report["debate"] = verdicts
    stage("Debate/Decision", cur, approved)
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--positions", type=int, default=0)
    ap.add_argument("--regime", default="RANGE_MARKET")
    ap.add_argument("--vix", type=float, default=16.0)
    ap.add_argument("--breadth", type=float, default=0.5)
    ap.add_argument("--short-n", type=int, default=5)
    ap.add_argument("--long-n", type=int, default=5)
    a = ap.parse_args()
    rep = run(a.positions, a.regime, a.vix, a.breadth, a.short_n, a.long_n)
    print(f"INPUT {rep['in']}")
    for st in rep["stages"]:
        print(f"{st['stage']:<24} {st['in']:>2} -> {st['out']:>2}  dropped={st['dropped']}")
    for k in ("strategies_after_assign", "qty_after_sizing", "guardian", "smart_exec_rejections", "debate"):
        print(k, rep.get(k))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
