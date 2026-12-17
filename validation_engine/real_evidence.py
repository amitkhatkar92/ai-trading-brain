"""Evidence-based replacements for the three simulated validation stages (DTA-REAL-VALIDATION-001).

Audit 2026-12-17: the cross-market, parameter-sensitivity and regime stages of the validation engine did not look at
any other market, parameter or regime. Each one re-scaled the SAME per-trade P&L list with invented constants
(volatility multipliers per "market", random noise and drift per "parameter step", drift and win-bias per
"regime"), so their pass/fail results were a function of the constants, not of anything the strategy did.

These versions use only what happened, taken from the live trade journal records
({trading_date, pnl, strategy, direction, ...}):

  * segments   - the portfolio's real P&L split by sleeve (engine short / engine long / KDA carry / momentum ...);
  * regimes    - the real P&L split by the market state on the trade date (UP / RANGE / DOWN, from the equal-weight
                 index of the 300 most liquid stocks, as in research_governance.market_context);
  * stability  - leave-out checks: the mean P&L without the best 10% of trades and with each calendar month removed.

A group counts only with at least MIN_GROUP trades; a stage with fewer than two usable groups is NOT RUN (None),
never a made-up pass or fail. Each function returns the existing result dataclass so the report builder is unchanged.
Never raises.
"""
from __future__ import annotations

import math
import os
from typing import Any, Dict, List, Optional, Sequence

from utils import get_logger

from .cross_market_test import CrossMarketResult, MarketTestResult
from .parameter_sensitivity import SensitivityResult
from .regime_robustness_test import RegimePeriodResult, RegimeRobustnessResult

log = get_logger(__name__)

MIN_GROUP = 8
MIN_GROUPS = 2
MIN_MONTHS = 3
PASS_RATE_PCT = 60.0
CATASTROPHIC_PCT = -15.0
DB_PATH = os.path.join("data", "market_behavior.db")


def _sleeve(rec: Dict[str, Any]) -> str:
    from research_governance.sleeves import sleeve_of
    return sleeve_of(rec.get("strategy", ""), rec.get("direction", "")) or "excluded"


def _group_stats(pnls: Sequence[float], capital: float) -> Dict[str, float]:
    n = len(pnls)
    total = float(sum(pnls))
    mean = total / n
    var = sum((x - mean) ** 2 for x in pnls) / (n - 1) if n > 1 else 0.0
    sd = math.sqrt(var)
    return {"n": n, "total": total, "ret_pct": total / capital * 100 if capital else 0.0,
            "win": sum(1 for x in pnls if x > 0) / n * 100, "mean": mean,
            "sharpe": (mean / sd) if sd > 0 else 0.0}


def _group_passed(pnls: Sequence[float]) -> bool:
    """Passed = positive mean and not clearly negative by the evidence policy (day-level t is not available here)."""
    from research_governance.evidence_policy import mean_verdict, BAD
    return sum(pnls) > 0 and mean_verdict(pnls, 0.0, MIN_GROUP) != BAD


def segment_result(strategy_name: str, records: List[Dict[str, Any]], capital: float) -> Optional[CrossMarketResult]:
    try:
        groups: Dict[str, List[float]] = {}
        for r in records:
            s = _sleeve(r)
            if s != "excluded":
                groups.setdefault(s, []).append(float(r["pnl"]))
        used = {k: v for k, v in groups.items() if len(v) >= MIN_GROUP}
        if len(used) < MIN_GROUPS:
            return None
        results = []
        for name, v in sorted(used.items()):
            st = _group_stats(v, capital)
            ok = _group_passed(v)
            results.append(MarketTestResult(market=name, n_trades=st["n"], total_pnl=round(st["total"], 2),
                                            return_pct=round(st["ret_pct"], 2), sharpe=round(st["sharpe"], 3),
                                            win_rate=round(st["win"], 1), passed=ok, notes="real sleeve P&L"))
        passed_n = sum(1 for r in results if r.passed)
        rate = passed_n / len(results) * 100
        return CrossMarketResult(strategy_name=strategy_name, market_results=results, pass_count=passed_n,
                                 total_tested=len(results), pass_rate_pct=round(rate, 1), passed=rate >= PASS_RATE_PCT)
    except Exception as exc:
        log.warning("[RealEvidence] segments failed: %s", exc)
        return None


def date_state_labels(dates: Sequence[str], db_path: str = DB_PATH) -> Dict[str, str]:
    """Market state label (UP/RANGE/DOWN) on each date, from the data up to that date only. Empty on any problem."""
    try:
        import sqlite3
        from research_governance import market_context as mc
        first = min(dates)
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            syms = [r[0] for r in con.execute(
                "SELECT symbol FROM (SELECT symbol, AVG(close*volume) v FROM ohlcv_daily "
                "WHERE trade_date >= date(?, '-60 day') AND symbol NOT LIKE '^%' "
                "GROUP BY symbol HAVING COUNT(*) >= 30) ORDER BY v DESC LIMIT ?", (first, mc.UNIVERSE))]
            if not syms:
                return {}
            ph = ",".join("?" * len(syms))
            closes: Dict[str, Dict[str, float]] = {}
            for s, d, c in con.execute(
                    f"SELECT symbol, trade_date, close FROM ohlcv_daily WHERE symbol IN ({ph}) "
                    f"AND trade_date >= date(?, '-60 day')", syms + [first]):
                if c and c > 0:
                    closes.setdefault(s, {})[d] = c
        finally:
            con.close()
        levels = mc.index_levels(closes)
        idx = {d: i for i, (d, _) in enumerate(levels)}
        ordered = [d for d, _ in levels]
        out: Dict[str, str] = {}
        for d in set(dates):
            j = max((i for i, x in enumerate(ordered) if x <= d), default=None)
            if j is None:
                continue
            st = mc.state_from_levels(levels[:j + 1])
            if st:
                out[d] = st["label"]
        return out
    except Exception as exc:
        log.debug("[RealEvidence] state labels unavailable: %s", exc)
        return {}


def regime_result(strategy_name: str, records: List[Dict[str, Any]], capital: float,
                  labels: Optional[Dict[str, str]] = None, db_path: str = DB_PATH) -> Optional[RegimeRobustnessResult]:
    try:
        recs = [r for r in records if _sleeve(r) != "excluded"]
        if not recs:
            return None
        labels = labels if labels is not None else date_state_labels([r["trading_date"] for r in recs], db_path)
        groups: Dict[str, List[float]] = {}
        for r in recs:
            lab = labels.get(r["trading_date"])
            if lab:
                groups.setdefault(lab, []).append(float(r["pnl"]))
        used = {k: v for k, v in groups.items() if len(v) >= MIN_GROUP}
        if len(used) < MIN_GROUPS:
            return None
        desc = {"UP": "index 20-session move > +2% and above its 20-day average",
                "DOWN": "index 20-session move < -2% and below its 20-day average",
                "RANGE": "neither"}
        results = []
        for name, v in sorted(used.items()):
            st = _group_stats(v, capital)
            results.append(RegimePeriodResult(regime=name, n_trades=st["n"], total_pnl=round(st["total"], 2),
                                              return_pct=round(st["ret_pct"], 2), win_rate=round(st["win"], 1),
                                              passed=_group_passed(v), catastrophic=st["ret_pct"] <= CATASTROPHIC_PCT,
                                              description=desc.get(name, "")))
        passed_n = sum(1 for r in results if r.passed)
        rate = passed_n / len(results) * 100
        worst = min(results, key=lambda r: r.return_pct)
        best = max(results, key=lambda r: r.return_pct)
        any_cat = any(r.catastrophic for r in results)
        return RegimeRobustnessResult(strategy_name=strategy_name, regime_results=results, pass_count=passed_n,
                                      total_regimes=len(results), pass_rate_pct=round(rate, 1),
                                      weakest_regime=worst.regime, best_regime=best.regime, any_catastrophic=any_cat,
                                      passed=rate >= PASS_RATE_PCT and not any_cat)
    except Exception as exc:
        log.warning("[RealEvidence] regimes failed: %s", exc)
        return None


def stability_result(strategy_name: str, records: List[Dict[str, Any]]) -> Optional[SensitivityResult]:
    """Leave-out checks on the real P&L: without the best 10% of trades, and with each calendar month removed."""
    try:
        recs = [(r["trading_date"], float(r["pnl"])) for r in records if _sleeve(r) != "excluded"]
        n = len(recs)
        months = sorted({d[:7] for d, _ in recs})
        if n < 30 or len(months) < MIN_MONTHS:
            return None
        pnls = sorted(p for _, p in recs)
        mean_all = sum(pnls) / n
        k = max(1, int(math.ceil(n * 0.10)))
        mean_trim = sum(pnls[:-k]) / (n - k)
        lomo = []
        for m in months:
            rest = [p for d, p in recs if d[:7] != m]
            if rest:
                lomo.append(sum(rest) / len(rest))
        pos_share = sum(1 for x in lomo if x > 0) / len(lomo)
        outlier_dependent = mean_all > 0 and mean_trim <= 0
        checks = [mean_all > 0, mean_trim > 0] + [x > 0 for x in lomo]
        score = sum(checks) / len(checks) * 100
        details = []
        if outlier_dependent:
            details.append(f"mean {mean_all:+.1f} turns to {mean_trim:+.1f} without the best {k} trades")
        return SensitivityResult(strategy_name=strategy_name, params_tested=["drop_top_10pct", "leave_one_month_out"],
                                 stability_score=round(score, 1), cliff_detected=outlier_dependent,
                                 cliff_details=details,
                                 optimal_params={"mean_all": round(mean_all, 2), "mean_without_best_10pct": round(mean_trim, 2),
                                                 "leave_one_month_out_positive_share": round(pos_share, 2)},
                                 passed=mean_all > 0 and not outlier_dependent and pos_share >= 0.6)
    except Exception as exc:
        log.warning("[RealEvidence] stability failed: %s", exc)
        return None
