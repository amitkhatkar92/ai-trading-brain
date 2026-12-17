"""Daily check of the regime probability model against what the market then did (DTA-REGIME-CHECK-001).

Audit 2026-12-17: RegimeProbabilityModel appends one record per cycle to data/regime_probability_history.json with
`actual_regime: None`, "filled by the LearningEngine at EOD", which never happened (500 of 500 records unlabelled), so
the model was never scored. Scored here against the 72 days with a known outcome: it only ever output two states
(range 42 days, bull_trend 30; never volatile or bear in four months), its volatile+bear probability had rank
correlation 0.10 with the next 5 sessions' absolute index move (about 14 independent weeks, not significant), its
trend probability -0.06 with the next 5-session return, and it agreed with an independent trend label on 14 of 77 days.
Its inputs were partly random until DTA-REAL-MARKET-INPUTS-001, so that history says little about the repaired model.

This module closes the loop, read-only: it fills `actual_regime` (the independent label, UP/RANGE/DOWN, of the
equal-weight liquid-stock index five sessions after the record) and records the evidence with the shared evidence
policy. It changes no weight, gate or decision; the model feeds only a 20% blend into strategy weights.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from datetime import date
from typing import Any, Dict, List, Optional

from utils import get_logger

log = get_logger(__name__)

DB_PATH = os.path.join("data", "market_behavior.db")
OUT_PATH = os.path.join("data", "research_governance", "regime_model_check.jsonl")
HORIZON = 5


def _levels(db_path: str):
    from research_governance import market_context as mc
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        syms = [r[0] for r in con.execute(
            "SELECT symbol FROM (SELECT symbol, AVG(close*volume) v FROM ohlcv_daily "
            "WHERE trade_date >= date('now','-300 day') AND symbol NOT LIKE '^%' "
            "GROUP BY symbol HAVING COUNT(*) >= 60) ORDER BY v DESC LIMIT ?", (mc.UNIVERSE,))]
        if not syms:
            return []
        ph = ",".join("?" * len(syms))
        closes: Dict[str, Dict[str, float]] = {}
        for s, d, c in con.execute(
                f"SELECT symbol, trade_date, close FROM ohlcv_daily WHERE symbol IN ({ph}) "
                f"AND trade_date >= date('now','-300 day')", syms):
            if c and c > 0:
                closes.setdefault(s, {})[d] = c
    finally:
        con.close()
    return mc.index_levels(closes)


def _rank(x: List[float]) -> List[float]:
    order = sorted(range(len(x)), key=lambda i: x[i])
    r = [0.0] * len(x)
    for k, i in enumerate(order):
        r[i] = float(k)
    return r


def _spearman(a: List[float], b: List[float]) -> Optional[float]:
    if len(a) < 5:
        return None
    ra, rb = _rank(a), _rank(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    den = math.sqrt(sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb))
    return sum((x - ma) * (y - mb) for x, y in zip(ra, rb)) / den if den else None


def run_daily(db_path: str = DB_PATH, out_path: str = OUT_PATH, history: Optional[List[Dict[str, Any]]] = None,
              write_history: bool = True) -> Dict[str, Any]:
    """Fill actual_regime where the outcome exists and record the model's evidence. Never raises."""
    try:
        from research_governance import market_context as mc
        from research_governance.evidence_policy import correlation_verdict
        from market_intelligence import regime_probability_model as rpm
        hist = history if history is not None else rpm._load_regime_history()
        lv = _levels(db_path)
        if len(lv) < 40 or not hist:
            return {"status": "NO_DATA"}
        dates = [d for d, _ in lv]
        idx = {d: i for i, d in enumerate(dates)}
        changed = 0
        last_per_day: Dict[str, Dict[str, Any]] = {}
        for rec in hist:
            day = str(rec.get("ts", ""))[:10]
            if day in idx and idx[day] + HORIZON < len(lv):
                if rec.get("actual_regime") is None:
                    st = mc.state_from_levels(lv[:idx[day] + HORIZON + 1])
                    if st:
                        rec["actual_regime"] = st["label"]
                        changed += 1
                last_per_day[day] = rec
        if changed and write_history:
            rpm._atomic_write_regime_history(hist)

        risk, move, trend, ret, dom, labels = [], [], [], [], [], []
        for day, rec in sorted(last_per_day.items()):
            p = rec.get("probabilities") or {}
            try:
                i = idx[day]
                fwd = lv[i + HORIZON][1] / lv[i][1] - 1
                risk.append(float(p["volatile_prob"]) + float(p["bear_prob"]))
                trend.append(float(p["trend_prob"]))
            except (KeyError, TypeError, ValueError):
                continue
            move.append(abs(fwd) * 100)
            ret.append(fwd * 100)
            dom.append(str(p.get("dominant")))
            labels.append(rec.get("actual_regime"))
        n = len(risk)
        ic_risk, ic_trend = _spearman(risk, move), _spearman(trend, ret)
        out = {"date": date.today().isoformat(), "scored_days": n, "filled_today": changed,
               "ic_risk_prob_vs_next5d_abs_move": None if ic_risk is None else round(ic_risk, 3),
               "ic_trend_prob_vs_next5d_return": None if ic_trend is None else round(ic_trend, 3),
               "verdict_risk": correlation_verdict(ic_risk, n, overlap=HORIZON),
               "states_seen": sorted(set(dom)),
               "agreement_with_independent_label": None}
        pairs = [(d, l) for d, l in zip(dom, labels) if l]
        if pairs:
            m = {"trend": "UP", "bull_trend": "UP", "range_market": "RANGE", "range": "RANGE", "bear_market": "DOWN",
                 "bear": "DOWN", "volatile": "RANGE", "volatile_market": "RANGE"}
            out["agreement_with_independent_label"] = round(sum(1 for d, l in pairs if m.get(d) == l) / len(pairs), 2)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(out) + "\n")
        log.info("[RegimeModelCheck] %s", out)
        return {"status": "OK", **out}
    except Exception as exc:
        log.warning("[RegimeModelCheck] failed: %s", exc)
        return {"status": "ERROR"}
