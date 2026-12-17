"""Daily selection benchmark (DTA-SELECTION-V2-001, steps 1, 3 and 5 of the selection audit).

Each day after the close it logs, to the shadow bench, what each ranking WOULD have bought:
  rank_old_top20   the legacy scanner score's top 20 (what the scanner ranked first)
  rank_v2_top20    the v2 (12-1 momentum + 20-day proximity) top 20
  kda_buys_all     every symbol KDA approved as a BUY that day (so KDA's picks can be scored at 20 sessions
                   instead of the 5-session carry the live lane uses)
The bench scores them against the equal-weight liquid universe at 5 and 20 sessions. Nothing here places
orders or touches a live decision. Never raises.
"""
from __future__ import annotations

import glob
import json
import os
import sqlite3
from typing import Any, Dict, List, Optional

from utils import get_logger

log = get_logger(__name__)

DB_PATH = os.path.join("data", "market_behavior.db")
KDA_GLOB = os.path.join("data", "klp", "kda", "kda_decisions_*.jsonl")
UNIVERSE = 300
MIN_ADV_CRORE = 50.0
TOP_N = 20
KDA_DAYS_BACK = 3


def _panel(db_path: str):
    import pandas as pd
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        syms = [r[0] for r in con.execute(
            "SELECT symbol FROM (SELECT symbol, AVG(close*volume) v, COUNT(*) n FROM ohlcv_daily "
            "WHERE trade_date >= date('now','-60 day') AND symbol NOT LIKE '^%' GROUP BY symbol HAVING n >= 30) "
            "ORDER BY v DESC LIMIT ?", (UNIVERSE,))]
        if not syms:
            return None
        ph = ",".join("?" * len(syms))
        df = pd.read_sql_query(
            f"SELECT symbol, trade_date d, high h, low l, close c, volume v FROM ohlcv_daily "
            f"WHERE symbol IN ({ph}) AND trade_date >= date('now','-520 day') AND close > 0 ORDER BY symbol, trade_date",
            con, params=syms)
    finally:
        con.close()
    return df


def rank_today(db_path: str = DB_PATH) -> Optional[Dict[str, Any]]:
    """Legacy and v2 scores for the liquid universe as of the latest complete bar. None when data is missing."""
    try:
        from opportunity_engine import score_v2 as s2
        from opportunity_engine.market_scanner import _compute_base_score, _compute_rsi, _compute_atr
        import pandas as pd
        df = _panel(db_path)
        if df is None or df.empty:
            return None
        counts = df.groupby("d").symbol.nunique()
        asof = max(d for d, n in counts.items() if n >= 100)
        rows: List[Dict[str, Any]] = []
        for sym, g in df.groupby("symbol"):
            g = g[g.d <= asof]
            if len(g) < 30 or g.d.iloc[-1] != asof:
                continue
            c, h, l, v = g.c.reset_index(drop=True), g.h.reset_index(drop=True), g.l.reset_index(drop=True), g.v.reset_index(drop=True)
            ltp = float(c.iloc[-1])
            atr = float(_compute_atr(h, l, c).iloc[-1])
            rsi = float(_compute_rsi(c).iloc[-1])
            if not (atr > 0 and ltp > 0) or rsi != rsi:
                continue
            atr_pct = atr / ltp * 100
            adv = float((c.iloc[-20:] * v.iloc[-20:]).mean()) / 1e7
            if adv < MIN_ADV_CRORE or atr_pct < 0.5 or atr_pct > 6.0:
                continue
            res, sup = float(c.iloc[-20:].max()), float(c.iloc[-20:].min())
            avg_vol = float(v.iloc[-20:].mean())
            vr = min(max(float(v.iloc[-3:].mean()) / avg_vol if avg_vol > 0 else 1.0, 0.1), 8.0)
            rows.append({"symbol": sym, "price": ltp, "v1": _compute_base_score(ltp, res, sup, rsi, vr, atr, atr_pct),
                         "mom": s2.momentum_12_1(c.tolist()), "prox": s2.proximity(ltp, res, sup)})
        if len(rows) < 100:
            return None
        pct = s2.percentiles({r["symbol"]: r["mom"] for r in rows})
        for r in rows:
            r["mom_pct"] = pct.get(r["symbol"])
            r["v2"] = s2.v2_raw(r["mom_pct"], r["prox"])
        return {"asof": asof, "rows": rows}
    except Exception as exc:
        log.warning("[RankBench] ranking failed: %s", exc)
        return None


def log_rankings(db_path: str = DB_PATH, top_n: int = TOP_N) -> Dict[str, Any]:
    from shadow_bench.bench import log_shadow
    r = rank_today(db_path)
    if not r:
        return {"status": "NO_DATA"}
    asof, rows = r["asof"], r["rows"]
    n_old = n_new = 0
    for x in sorted(rows, key=lambda x: -x["v1"])[:top_n]:
        n_old += log_shadow("rank_old_top20", x["symbol"], "BUY", x["price"], {"v1": round(x["v1"], 3)}, trade_date=asof)
    for x in sorted(rows, key=lambda x: -x["v2"])[:top_n]:
        n_new += log_shadow("rank_v2_top20", x["symbol"], "BUY", x["price"],
                            {"v2": round(x["v2"], 3), "mom_pct": x["mom_pct"]}, trade_date=asof)
    return {"status": "OK", "asof": asof, "logged_old": n_old, "logged_v2": n_new, "universe": len(rows)}


def log_kda_buys(db_path: str = DB_PATH, days_back: int = KDA_DAYS_BACK) -> Dict[str, Any]:
    """Log each KDA-approved BUY of the last few ledger days (unique per day and symbol) at the day's close."""
    from shadow_bench.bench import log_shadow
    try:
        import pandas as pd
        files = sorted(glob.glob(KDA_GLOB))[-days_back:]
        buys: Dict[str, set] = {}
        for f in files:
            with open(f, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("decision") == "KNOWLEDGE_BUY":
                        buys.setdefault(str(r.get("timestamp"))[:10], set()).add(str(r.get("symbol", "")).replace(".NS", ""))
        if not buys:
            return {"status": "NONE"}
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            n = 0
            for d, syms in buys.items():
                for s in syms:
                    row = con.execute("SELECT close FROM ohlcv_daily WHERE symbol=? AND trade_date=?", (s + ".NS", d)).fetchone()
                    if row and row[0]:
                        n += log_shadow("kda_buys_all", s, "BUY", float(row[0]), {}, trade_date=d)
        finally:
            con.close()
        return {"status": "OK", "logged": n}
    except Exception as exc:
        log.warning("[RankBench] KDA buys failed: %s", exc)
        return {"status": "ERROR"}


def run_daily(db_path: str = DB_PATH) -> Dict[str, Any]:
    """Never raises."""
    try:
        out = {"rankings": log_rankings(db_path), "kda": log_kda_buys(db_path)}
        log.info("[RankBench] %s", out)
        return out
    except Exception as exc:
        log.warning("[RankBench] failed: %s", exc)
        return {}
