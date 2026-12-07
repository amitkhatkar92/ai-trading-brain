"""Pre-registered forward test of the 250-day momentum finding (research only, never trades).

Finding (historical, 2024-09..2026-12, point-in-time top-500 by traded value, entry next close,
20-session hold, top quintile vs universe mean): about +1.6% excess, non-overlapping t 2.7 (n=13),
positive in both halves.  Weak in falling markets.  One regime window only, so it is not
tradeable on that evidence alone; this ledger collects out-of-sample evidence going forward.

Pre-registered promotion rule (evaluated at DECISION_MIN_DATES resolved formation dates):
  mean excess >= PROMOTE_MIN_EXCESS, sqrt(hold)-adjusted t >= 2, and at least 2 of the last 3
  calendar months with positive mean excess.  FAIL if mean excess <= 0 at that point.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

DB_PATH = os.path.join("data", "market_behavior.db")
OUT_DIR = os.path.join("data", "positional_research")
LOOKBACK = 250
HOLD = 20
UNIVERSE_N = 500
TOP_FRAC = 0.2
MIN_PRICE = 20.0
STEP = 0.30
DECISION_MIN_DATES = 60
PROMOTE_MIN_EXCESS = 0.008
# Dates before this overlap the sample in which the rule was found; they are kept for reference
# but never counted toward the forward verdict.
FORWARD_START = "2026-12-02"


def load_panel(db_path: str = DB_PATH, sessions: int = 330) -> Tuple[pd.DataFrame, pd.DataFrame]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        last = con.execute("SELECT MAX(trade_date) FROM ohlcv_daily").fetchone()[0]
        d = pd.read_sql_query(
            "SELECT symbol, trade_date d, close c, volume v FROM ohlcv_daily "
            "WHERE symbol NOT LIKE '^%' AND trade_date >= date(?, '-' || ? || ' day')",
            con, params=(last, int(sessions * 1.6)))
    finally:
        con.close()
    C = d.pivot_table(index="d", columns="symbol", values="c", aggfunc="last").sort_index()
    V = d.pivot_table(index="d", columns="symbol", values="v", aggfunc="last").reindex_like(C)
    return C.where(V.fillna(0) > 0), V


def _step_counter(C: pd.DataFrame) -> pd.DataFrame:
    return (C.pct_change(fill_method=None).abs() > STEP).astype(int).fillna(0).cumsum()


def picks_at(C: pd.DataFrame, V: pd.DataFrame, i: int, step: Optional[pd.DataFrame] = None) -> Tuple[List[str], List[str]]:
    """(picks, universe) formed with data up to and including row i only."""
    if i < LOOKBACK:
        return [], []
    step = _step_counter(C) if step is None else step
    adv = (C * V).iloc[max(0, i - 19):i + 1].mean()
    uni = adv.rank(ascending=False) <= UNIVERSE_N
    mom = C.iloc[i] / C.iloc[i - LOOKBACK] - 1
    clean = (step.iloc[i] - step.iloc[i - LOOKBACK]) == 0
    ok = uni & mom.notna() & clean & (C.iloc[i] > MIN_PRICE)
    if ok.sum() < 150:
        return [], []
    q = mom[ok].rank(pct=True)
    return sorted(q[q >= 1 - TOP_FRAC].index), sorted(ok[ok].index)


def resolve_record(C: pd.DataFrame, rec: Dict, step: Optional[pd.DataFrame] = None) -> Optional[Dict]:
    """Realised excess for one pick record, or None if the exit bar does not exist yet."""
    dates = list(C.index)
    if rec["date"] not in dates:
        return None
    i = dates.index(rec["date"])
    if i + 1 + HOLD >= len(dates):
        return None
    step = _step_counter(C) if step is None else step
    ent, ext = C.iloc[i + 1], C.iloc[i + 1 + HOLD]
    clean = (step.iloc[i + 1 + HOLD] - step.iloc[max(0, i - LOOKBACK)]) == 0
    r = (ext / ent - 1)
    uni = [s for s in rec["universe"] if s in r.index and r[s] == r[s] and clean.get(s, False)]
    pk = [s for s in rec["picks"] if s in uni]
    if len(pk) < 10 or len(uni) < 100:
        return {"date": rec["date"], "status": "INSUFFICIENT"}
    return {"date": rec["date"], "status": "OK", "entry_date": dates[i + 1], "exit_date": dates[i + 1 + HOLD],
            "picks": len(pk), "pick_return": float(r[pk].mean()), "universe_return": float(r[uni].mean()),
            "excess": float(r[pk].mean() - r[uni].mean())}


def _read_jsonl(path: str) -> List[Dict]:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def _append(path: str, rows: List[Dict]) -> None:
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def write_latest_ranks(C: pd.DataFrame, V: pd.DataFrame, step: pd.DataFrame, out_dir: str = OUT_DIR,
                       top_n: int = 15, min_adv_cr: float = 50.0) -> Optional[Dict]:
    """Persist today's ranked momentum picks (highest 250-day momentum first) for the live sleeve,
    which reads this file instead of recomputing the panel inside the trading process. Only names the
    live LiquidityGuard can trade (20-day average value traded >= min_adv_cr crore) are listed; the
    forward ledger above keeps the whole top-500 universe."""
    i = len(C) - 1
    picks, _ = picks_at(C, V, i, step)
    if not picks:
        return None
    adv = (C * V).iloc[max(0, i - 19):i + 1].mean()
    picks = [s for s in picks if float(adv[s]) / 1e7 >= min_adv_cr]
    if not picks:
        return None
    mom = (C.iloc[i] / C.iloc[i - LOOKBACK] - 1)[picks].sort_values(ascending=False)
    names = [{"symbol": str(s).replace(".NS", ""), "mom": round(float(mom[s]), 4), "close": round(float(C.iloc[i][s]), 2),
              "adv_cr": round(float(adv[s]) / 1e7, 1)} for s in mom.index[:top_n]]
    rec = {"as_of": str(C.index[i]), "lookback": LOOKBACK, "names": names, "quintile_size": len(picks)}
    os.makedirs(out_dir, exist_ok=True)
    tmp = os.path.join(out_dir, "latest_ranks.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f)
    os.replace(tmp, os.path.join(out_dir, "latest_ranks.json"))
    return rec


def run_daily(db_path: str = DB_PATH, out_dir: str = OUT_DIR) -> Dict:
    """Record today's picks (once per date) and resolve matured ones. Never raises."""
    try:
        picks_path, res_path = os.path.join(out_dir, "momentum_picks.jsonl"), os.path.join(out_dir, "momentum_results.jsonl")
        C, V = load_panel(db_path)
        if len(C) < LOOKBACK + HOLD + 5:
            return {"status": "NOT_ENOUGH_HISTORY"}
        step = _step_counter(C)
        try:
            write_latest_ranks(C, V, step, out_dir)
        except Exception as exc:
            log.warning("[MomentumBook] latest ranks not written: %s", exc)
        recs = _read_jsonl(picks_path)
        seen = {r["date"] for r in recs}
        new = []
        # formation dates: every session not yet recorded in the last HOLD+5 sessions (catches missed days)
        for i in range(max(LOOKBACK, len(C) - HOLD - 5), len(C)):
            d = C.index[i]
            if d in seen:
                continue
            p, u = picks_at(C, V, i, step)
            if p:
                new.append({"date": d, "signal": f"mom{LOOKBACK}", "picks": p, "universe": u})
        _append(picks_path, new)
        recs += new
        done = {r["date"] for r in _read_jsonl(res_path)}
        resolved = []
        for rec in recs:
            if rec["date"] in done:
                continue
            res = resolve_record(C, rec, step)
            if res:
                resolved.append(res)
        _append(res_path, resolved)
        return {"status": "OK", "recorded": len(new), "resolved": len(resolved), **summary(out_dir)}
    except Exception as exc:
        log.warning("[MomentumBook] failed: %s", exc)
        return {"status": "ERROR", "error": str(exc)}


def summary(out_dir: str = OUT_DIR) -> Dict:
    rows = [r for r in _read_jsonl(os.path.join(out_dir, "momentum_results.jsonl"))
            if r.get("status") == "OK" and str(r.get("date", "")) >= FORWARD_START]
    n = len(rows)
    out = {"resolved_dates": n, "decision_at": DECISION_MIN_DATES}
    if n < 5:
        out["verdict"] = "COLLECTING"
        return out
    ex = np.array([r["excess"] for r in rows])
    t = float(ex.mean() / (ex.std(ddof=1) / math.sqrt(n))) if ex.std(ddof=1) > 0 else float("nan")
    t_adj = t / math.sqrt(HOLD)
    months: Dict[str, List[float]] = {}
    for r in rows:
        months.setdefault(str(r["entry_date"])[:7], []).append(r["excess"])
    last3 = [float(np.mean(v)) for _, v in sorted(months.items())[-3:]]
    out.update(mean_excess=round(float(ex.mean()), 5), t_adj=round(t_adj, 2),
               months_positive=sum(1 for m in last3 if m > 0), months_counted=len(last3))
    if n < DECISION_MIN_DATES:
        out["verdict"] = "COLLECTING"
    elif ex.mean() >= PROMOTE_MIN_EXCESS and t_adj >= 2 and out["months_positive"] >= 2:
        out["verdict"] = "PROMOTE_CANDIDATE"
    elif ex.mean() <= 0:
        out["verdict"] = "FAIL"
    else:
        out["verdict"] = "EXTEND_ONCE"
    return out
