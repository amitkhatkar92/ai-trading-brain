"""Sleeve allocator (read-only first): which strategy is earning its capital?

Each live strategy is a sleeve.  Daily, from the live order journal (authoritative), compute per-sleeve
closed-trade results and the state its own evidence supports:

  PROBATION  fewer than MIN_TRADES_PROBATION closed trades, or no decisive evidence either way
  ACTIVE     n >= MIN_TRADES_ACTIVE, positive mean net P&L per trade, t >= 2
  PAUSED     last PAUSE_WINDOW closed trades net negative with t <= -2

This phase only reports and records (data/research_governance/sleeves.jsonl); it never changes a
limit.  The Selection Engine keeps its own, already-live side allocation.
"""
from __future__ import annotations

import json
import logging
import math
import os
from datetime import date
from typing import Dict, List, Optional

from research_governance import scorecard

log = logging.getLogger(__name__)

OUT_PATH = os.path.join("data", "research_governance", "sleeves.jsonl")
MIN_TRADES_PROBATION = 20
MIN_TRADES_ACTIVE = 40
PAUSE_WINDOW = 20
EXCLUDED = {"ORPHAN_ADOPTED"}          # housekeeping closes of positions of unknown origin

# Planned capital budgets (INR) from the 13-week plan; informational until enforcement is approved.
BUDGETS = {"momentum": 15000, "kda_carry": 20000}


def sleeve_of(strategy: str, direction: str = "") -> Optional[str]:
    s = (strategy or "").strip()
    if s in EXCLUDED:
        return None
    if s == "KDA_AUTHORITY":
        return "kda_carry"
    if s == "Selection_Engine":
        return "engine_short" if str(direction).upper() in ("SHORT", "SELL") else "engine_long"
    if s == "Momentum_Positional":
        return "momentum"
    return "other"


def _t(vals: List[float]) -> Optional[float]:
    n = len(vals)
    if n < 5:
        return None
    m = sum(vals) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in vals) / (n - 1))
    return round(m / (sd / math.sqrt(n)), 2) if sd > 0 else None


def sleeve_state(pnls: List[float]) -> Dict:
    """pnls oldest-first."""
    n = len(pnls)
    out = {"n": n, "net": round(sum(pnls), 2), "net_per_trade": round(sum(pnls) / n, 2) if n else None,
           "win_rate": round(sum(1 for p in pnls if p > 0) / n, 3) if n else None, "t": _t(pnls)}
    last = pnls[-PAUSE_WINDOW:]
    t_last = _t(last) if len(last) >= PAUSE_WINDOW else None
    if t_last is not None and sum(last) < 0 and t_last <= -2:
        out["evidence_state"] = "PAUSED"
    elif n >= MIN_TRADES_ACTIVE and out["net_per_trade"] and out["net_per_trade"] > 0 and (out["t"] or 0) >= 2:
        out["evidence_state"] = "ACTIVE"
    else:
        out["evidence_state"] = "PROBATION"
    return out


def compute(rows: Optional[List[Dict]] = None) -> Dict[str, Dict]:
    rows = scorecard._journal_rows() if rows is None else rows
    by: Dict[str, List[float]] = {}
    for r in sorted(rows, key=lambda x: x["trading_date"]):
        k = sleeve_of(r.get("strategy", ""), r.get("direction", ""))
        if k:
            by.setdefault(k, []).append(float(r["pnl"]))
    res = {k: sleeve_state(v) for k, v in by.items()}
    for k, b in BUDGETS.items():
        res.setdefault(k, sleeve_state([]))
        res[k]["planned_budget_inr"] = b
    return res


def record_daily(today: Optional[date] = None, path: str = OUT_PATH, rows: Optional[List[Dict]] = None) -> Dict:
    """Append one line per calendar day (idempotent). Never raises."""
    try:
        today = today or date.today()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                if any(f'"date": "{today.isoformat()}"' in line for line in f):
                    return {"status": "ALREADY_RECORDED"}
        sleeves = compute(rows)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"date": today.isoformat(), "sleeves": sleeves}) + "\n")
        log.info("[Sleeves] %s", {k: (v["n"], v["net"], v["evidence_state"]) for k, v in sleeves.items()})
        return {"status": "OK", "sleeves": sleeves}
    except Exception as exc:
        log.warning("[Sleeves] failed: %s", exc)
        return {"status": "ERROR", "error": str(exc)}
