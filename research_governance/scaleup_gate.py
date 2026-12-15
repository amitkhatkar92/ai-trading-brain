"""Scale-up gate (week-13 plan): is the evidence strong enough to add capital? Read-only, recorded daily.

Pre-registered criteria, all must hold for READY (the owner still decides; this never changes a limit):
  trades        >= MIN_TRADES closed live trades since PLAN_START
  months        >= MIN_DAYS calendar days since PLAN_START
  regimes       the market (equal-weight liquid universe) rose AND fell over at least one 20-session stretch
                inside the window, so the result is not one regime
  net_positive  total net P&L after every cost > 0 and trade-level t >= MIN_T
  beats_market  closed multi-session trades beat the equal-weight liquid universe over the same holding days
                (mean excess > 0, t >= MIN_T, at least MIN_EXCESS_N trades): profit in a rising market is not skill
  drawdown      peak-to-trough drop of cumulative realised P&L < MAX_DRAWDOWN_PCT of capital
  reconciled    no phantom closes in the last RECON_DAYS days of broker reconciliation
  concentration no sleeve contributes more than MAX_SLEEVE_SHARE of total profit
Steps if READY: Rs 50k -> Rs 100k -> Rs 200k, with MIN_TRADES_NEXT_STEP more trades at each step.
"""
from __future__ import annotations

import json
import logging
import math
import os
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from research_governance import scorecard, sleeves

log = logging.getLogger(__name__)

OUT_PATH = os.path.join("data", "research_governance", "scaleup_gate.jsonl")
RECON_PATH = os.path.join("data", "reconciliation", "daily_summary.jsonl")
PLAN_START = "2026-12-04"
MIN_TRADES = 100
MIN_DAYS = 90
MIN_T = 2.0
MAX_DRAWDOWN_PCT = 10.0
MAX_SLEEVE_SHARE = 0.60
RECON_DAYS = 30
MIN_TRADES_NEXT_STEP = 60
MIN_EXCESS_N = 20   # multi-session closed trades needed before the beat-the-market test counts


def _t(vals: List[float]) -> Optional[float]:
    n = len(vals)
    if n < 5:
        return None
    m = sum(vals) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in vals) / (n - 1))
    return round(m / (sd / math.sqrt(n)), 2) if sd > 0 else None


def max_drawdown_pct(pnls: List[float], capital: float) -> float:
    peak = cum = worst = 0.0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        worst = max(worst, peak - cum)
    return round(worst / capital * 100.0, 2) if capital > 0 else 0.0


def market_regimes_seen(start: str = PLAN_START, db_path: str = os.path.join("data", "market_behavior.db")) -> Optional[Dict[str, Any]]:
    """Both an up and a down 20-session stretch of the equal-weight liquid universe since `start`; None if unknown."""
    try:
        from shadow_bench.bench import _load_panel
        _, C, _ = _load_panel(db_path, start)
        ret = C.pct_change(fill_method=None).clip(-0.3, 0.3).mean(axis=1).dropna()
        if len(ret) < 25:
            return {"up": False, "down": False, "sessions": int(len(ret))}
        roll = ret.rolling(20).sum().dropna()
        return {"up": bool((roll > 0.02).any()), "down": bool((roll < -0.02).any()), "sessions": int(len(ret))}
    except Exception as exc:
        log.debug("[ScaleUpGate] regimes unknown: %s", exc)
        return None


def market_excess(start: str = PLAN_START, db_path: str = os.path.join("data", "market_behavior.db")) -> Optional[List[float]]:
    """Per-trade return minus the equal-weight universe return over the same holding days, closed multi-session
    live trades since `start`. None when the data is unavailable."""
    try:
        from research_governance import decision_quality as dq
        from shadow_bench.bench import _load_panel
        _, C, _ = _load_panel(db_path, start)
        decisions = [d for d in dq.load_decisions() if (d["entry_date"] or "") >= start]
        return dq.excess_returns(decisions, C)
    except Exception as exc:
        log.debug("[ScaleUpGate] market excess unknown: %s", exc)
        return None


def reconciliation_clean(path: str = RECON_PATH, days: int = RECON_DAYS, today: Optional[date] = None) -> Optional[bool]:
    try:
        today = today or date.today()
        seen = False
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                if (today - date.fromisoformat(r["date"])).days <= days:
                    seen = True
                    if r.get("phantom_closes"):
                        return False
        return True if seen else None
    except (OSError, ValueError, KeyError):
        return None


def evaluate(rows: Optional[List[Dict]] = None, today: Optional[date] = None, capital: Optional[float] = None,
             regimes: Optional[Dict[str, Any]] = None, recon_clean: Optional[bool] = None,
             excess: Optional[List[float]] = None) -> Dict[str, Any]:
    today = today or date.today()
    rows = scorecard._journal_rows() if rows is None else rows
    if capital is None:
        try:
            import config
            capital = float(config.TOTAL_CAPITAL) * float(getattr(config, "RISK_SCALE", 1.0))
        except Exception:
            capital = 50000.0
    rows = [r for r in sorted(rows, key=lambda x: x["trading_date"])
            if r["trading_date"] >= PLAN_START and r.get("strategy") not in sleeves.EXCLUDED]
    pnls = [float(r["pnl"]) for r in rows]
    days = (today - date.fromisoformat(PLAN_START)).days
    net = round(sum(pnls), 2)
    t = _t(pnls)
    by_sleeve: Dict[str, float] = {}
    for r in rows:
        k = sleeves.sleeve_of(r.get("strategy", ""), r.get("direction", "")) or "other"
        by_sleeve[k] = by_sleeve.get(k, 0.0) + float(r["pnl"])
    gains = sum(v for v in by_sleeve.values() if v > 0)
    top_share = round(max(by_sleeve.values()) / gains, 2) if gains > 0 and by_sleeve else None
    regimes = market_regimes_seen() if regimes is None else regimes
    recon = reconciliation_clean() if recon_clean is None else recon_clean
    dd = max_drawdown_pct(pnls, capital)
    ex = market_excess() if excess is None else excess
    ex_t = _t(ex) if ex else None
    ex_mean = round(sum(ex) / len(ex), 3) if ex else None
    crit = {
        "trades": {"value": len(pnls), "need": MIN_TRADES, "pass": len(pnls) >= MIN_TRADES},
        "days": {"value": days, "need": MIN_DAYS, "pass": days >= MIN_DAYS},
        "regimes": {"value": regimes, "pass": bool(regimes and regimes.get("up") and regimes.get("down"))},
        "net_positive": {"net": net, "t": t, "need_t": MIN_T, "pass": net > 0 and t is not None and t >= MIN_T},
        # Profit in a rising market is not skill: the trades must also beat the market over the same days.
        "beats_market": {"mean_excess_pct": ex_mean, "t": ex_t, "n": len(ex or []), "need_n": MIN_EXCESS_N,
                         "need_t": MIN_T,
                         "pass": bool(ex) and len(ex) >= MIN_EXCESS_N and ex_mean > 0 and ex_t is not None and ex_t >= MIN_T},
        "drawdown": {"value_pct": dd, "limit_pct": MAX_DRAWDOWN_PCT, "pass": dd < MAX_DRAWDOWN_PCT},
        "reconciled": {"value": recon, "pass": recon is True},
        "concentration": {"top_sleeve_share_of_gains": top_share, "limit": MAX_SLEEVE_SHARE, "by_sleeve": {k: round(v, 2) for k, v in by_sleeve.items()},
                          "pass": top_share is not None and top_share <= MAX_SLEEVE_SHARE},
    }
    failing = [k for k, v in crit.items() if not v["pass"]]
    return {"date": today.isoformat(), "verdict": "READY_FOR_OWNER_REVIEW" if not failing else "NOT_READY",
            "failing": failing, "criteria": crit, "capital_basis": capital}


def record_daily(today: Optional[date] = None, path: str = OUT_PATH, **kw) -> Dict[str, Any]:
    """Append one line per day (idempotent). Never raises."""
    try:
        today = today or date.today()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                if any(f'"date": "{today.isoformat()}"' in line for line in f):
                    return {"status": "ALREADY_RECORDED"}
        res = evaluate(today=today, **kw)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(res) + "\n")
        log.info("[ScaleUpGate] %s failing=%s trades=%s net=%s", res["verdict"], res["failing"],
                 res["criteria"]["trades"]["value"], res["criteria"]["net_positive"]["net"])
        return {"status": "OK", **res}
    except Exception as exc:
        log.warning("[ScaleUpGate] failed: %s", exc)
        return {"status": "ERROR", "error": str(exc)}
