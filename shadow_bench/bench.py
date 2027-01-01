"""Shadow bench: components that are not trading now, kept running and measured.

Each component appends what it WOULD have traded (one row per component, date, symbol, direction,
never edited) to data/shadow_bench/<component>.jsonl.  A daily resolver scores each row against the
real market (entry at the next session's open, exit at the close `HOLD` sessions later, excess
over the equal-weight liquid universe) and a summary compares components with each other and with
the live book.  Nothing here places orders or touches any live decision.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
from datetime import date
from typing import Dict, List, Optional

log = logging.getLogger(__name__)

OUT_DIR = os.path.join("data", "shadow_bench")
DB_PATH = os.path.join("data", "market_behavior.db")
HOLD = 5
UNIVERSE_N = 500
STEP = 0.30
MIN_N = 30
LONG_HOLD = 20
LONG_HORIZON_PREFIXES = ("rank_", "kda_buys", "kda_rank_", "low_momentum")


def _path(component: str, out_dir: str) -> str:
    return os.path.join(out_dir, f"{component}.jsonl")


def _results_path(component: str, out_dir: str, hold: int = HOLD) -> str:
    """The default 5-session results keep their original file name; other horizons get a suffix."""
    name = f"{component}.results.jsonl" if hold == HOLD else f"{component}.h{hold}.results.jsonl"
    return os.path.join(out_dir, name)


def _read(path: str) -> List[Dict]:
    out: List[Dict] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def log_shadow(component: str, symbol: str, direction: str, price: float, meta: Optional[Dict] = None,
               trade_date: Optional[str] = None, out_dir: str = OUT_DIR) -> bool:
    """Append one would-have-traded row (idempotent per component/date/symbol/direction). Never raises."""
    try:
        d = trade_date or date.today().isoformat()
        sym = str(symbol).replace(".NS", "")
        p = _path(component, out_dir)
        key = (d, sym, direction)
        if any((r.get("date"), r.get("symbol"), r.get("direction")) == key for r in _read(p)):
            return False
        os.makedirs(out_dir, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({"date": d, "symbol": sym, "direction": direction, "price": float(price or 0),
                                "meta": meta or {}}) + "\n")
        return True
    except Exception:
        log.debug("[ShadowBench] log failed", exc_info=True)
        return False


def _load_panel(db_path: str, since: str):
    import pandas as pd
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        d = pd.read_sql_query(
            "SELECT symbol, trade_date d, open o, close c, volume v FROM ohlcv_daily "
            "WHERE symbol NOT LIKE '^%' AND trade_date >= date(?, '-30 day')", con, params=(since,))
    finally:
        con.close()
    d["val"] = d.c * d.v
    O = d.pivot_table(index="d", columns="symbol", values="o", aggfunc="last").sort_index()
    C = d.pivot_table(index="d", columns="symbol", values="c", aggfunc="last").reindex_like(O)
    V = d.pivot_table(index="d", columns="symbol", values="val", aggfunc="last").reindex_like(O)
    return O, C, V


def resolve(component: str, out_dir: str = OUT_DIR, db_path: str = DB_PATH, hold: int = HOLD) -> Dict:
    """Score every unresolved row whose exit bar exists. Never raises. `hold` sessions after the next open."""
    try:
        rows = _read(_path(component, out_dir))
        res_path = _results_path(component, out_dir, hold)
        done = {(r["date"], r["symbol"], r["direction"]) for r in _read(res_path)}
        todo = [r for r in rows if (r["date"], r["symbol"], r["direction"]) not in done]
        if not todo:
            return {"status": "OK", "resolved": 0}
        O, C, V = _load_panel(db_path, min(r["date"] for r in todo))
        dates = list(C.index)
        adv = V.rolling(20, min_periods=10).mean()
        out = []
        for r in todo:
            if r["date"] not in dates:
                continue
            i = dates.index(r["date"])
            if i + 1 + hold > len(dates) - 1:
                continue
            tick = r["symbol"] + ".NS"
            if tick not in O.columns:
                continue
            entry, exit_ = O.iloc[i + 1][tick], C.iloc[i + 1 + hold][tick]
            if not (entry and exit_ and entry > 0 and exit_ > 0):
                continue
            ret = exit_ / entry - 1
            liq = adv.iloc[i].rank(ascending=False) <= UNIVERSE_N
            rets = (C.iloc[i + 1 + hold] / O.iloc[i + 1] - 1)[liq]
            rets = rets[rets.abs() < STEP]
            if abs(ret) >= STEP or len(rets) < 100:
                continue
            sign = 1.0 if r["direction"] in ("BUY", "LONG") else -1.0
            out.append({"date": r["date"], "symbol": r["symbol"], "direction": r["direction"],
                        "ret": round(float(ret), 5), "universe": round(float(rets.mean()), 5),
                        "excess_signed": round(float(sign * (ret - rets.mean())), 5)})
        if out:
            os.makedirs(out_dir, exist_ok=True)
            with open(res_path, "a", encoding="utf-8") as f:
                for x in out:
                    f.write(json.dumps(x) + "\n")
        return {"status": "OK", "resolved": len(out)}
    except Exception as exc:
        log.warning("[ShadowBench] resolve failed for %s: %s", component, exc)
        return {"status": "ERROR", "error": str(exc)}


def summary(component: str, out_dir: str = OUT_DIR, hold: int = HOLD) -> Dict:
    rows = _read(_results_path(component, out_dir, hold))
    n = len(rows)
    out: Dict = {"component": component, "hold": hold, "logged": len(_read(_path(component, out_dir))), "resolved": n}
    if n < 5:
        out["verdict"] = "COLLECTING"
        return out
    ex = [r["excess_signed"] for r in rows]
    m = sum(ex) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in ex) / (n - 1))
    by_day: Dict[str, List[float]] = {}
    for r in rows:
        by_day.setdefault(r["date"], []).append(r["excess_signed"])
    dm = [sum(v) / len(v) for v in by_day.values()]
    dmean = sum(dm) / len(dm)
    dsd = math.sqrt(sum((x - dmean) ** 2 for x in dm) / (len(dm) - 1)) if len(dm) > 2 else 0.0
    out.update(mean_excess_pct=round(m * 100, 3), hit=round(sum(1 for x in ex if x > 0) / n, 3),
               day_t=round(dmean / (dsd / math.sqrt(len(dm))), 2) if dsd > 0 else None, days=len(dm))
    if n < MIN_N:
        out["verdict"] = "COLLECTING"
    elif (out["day_t"] or 0) >= 2 and m > 0:
        out["verdict"] = "BEATS_UNIVERSE"
    elif (out["day_t"] or 0) <= -2:
        out["verdict"] = "UNDERPERFORMS"
    else:
        out["verdict"] = "NO_DIFFERENCE"
    return out


def run_daily(out_dir: str = OUT_DIR, db_path: str = DB_PATH) -> Dict:
    """Resolve and summarise every component found in the bench folder. Never raises."""
    try:
        comps = sorted({f.split(".")[0] for f in os.listdir(out_dir) if f.endswith(".jsonl") and ".results" not in f})
    except OSError:
        return {"status": "EMPTY"}
    result = {}
    for c in comps:
        resolve(c, out_dir, db_path)
        result[c] = summary(c, out_dir)
        if c.startswith(LONG_HORIZON_PREFIXES):        # selection components are also scored at the horizon momentum pays
            resolve(c, out_dir, db_path, hold=LONG_HOLD)
            result[f"{c}@{LONG_HOLD}d"] = summary(c, out_dir, LONG_HOLD)
    return {"status": "OK", "components": result}
