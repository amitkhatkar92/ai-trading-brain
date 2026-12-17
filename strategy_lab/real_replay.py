"""Real strategy replay (DTA-REAL-BACKTEST-001), replacing the random-number backtest gate.

Audit 2026-12-17: BacktestingAI scored strategies from `random.Random(hash(strategy_name))`, so every strategy got the
same fixed 'WR 58%, Sharpe 2.40' every cycle, passed 48 of 48 signals, and then added `0.5 x Sharpe` (about +1.2) to the
confidence of every signal it passed. That score measured nothing.

This module replays each equity setup on the real daily price history of the liquid universe: entry at the close of the
signal day, the live trade design (stop 1.5 ATR, target 2.5R, 5-session hold, early exits ignored), a 0.35% round-trip
cost, scored against the equal-weight universe over the same window. The verdict comes from the evidence policy:
CLEARLY_BAD only when the day-clustered mean excess is clearly below zero. Strategies without a daily-bar definition
(options, arbitrage, knowledge-referred, engine, sleeve) have no replay and pass through unchanged.

Computed once a day after the close (cheap, vectorised) and read from a small cache by the live gate. Never raises.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from utils import get_logger

log = get_logger(__name__)

DB_PATH = os.path.join("data", "market_behavior.db")
CACHE_PATH = os.path.join("data", "strategy_lab", "replay_results.json")
UNIVERSE = 300
LOOKBACK_DAYS = 760
COST = 0.0035
HOLD = 5
STOP_ATR = 1.5
MIN_DAYS = 30                  # entry dates (day-clustered) before a verdict can be anything but UNDECIDED
MAX_AGE_DAYS = 10

# assigned StrategyLab names -> (setup key, target multiple of risk)
SETUPS = {
    "Breakout_Volume": ("breakout", 2.5), "Equity_Breakout": ("breakout", 2.5),
    "Momentum_Retest": ("retest", 2.5), "Equity_Retest": ("retest", 2.5),
    "Trend_Pullback": ("pullback", 3.0),
    "Mean_Reversion": ("bounce", 2.5),
}


def _panel(db_path: str):
    import numpy as np
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        syms = [r[0] for r in con.execute(
            "SELECT symbol FROM (SELECT symbol, AVG(close*volume) v, COUNT(*) n FROM ohlcv_daily "
            "WHERE trade_date >= date('now','-90 day') AND symbol NOT LIKE '^%' GROUP BY symbol HAVING n >= 40) "
            "ORDER BY v DESC LIMIT ?", (UNIVERSE,))]
        if not syms:
            return None
        ph = ",".join("?" * len(syms))
        rows = con.execute(
            f"SELECT symbol, trade_date, high, low, close, volume FROM ohlcv_daily WHERE symbol IN ({ph}) "
            f"AND trade_date >= date('now','-{LOOKBACK_DAYS} day') AND close > 0", syms).fetchall()
    finally:
        con.close()
    cnt: Dict[str, int] = {}
    for r in rows:
        cnt[r[1]] = cnt.get(r[1], 0) + 1
    dates = sorted(d for d, n in cnt.items() if n >= 100)
    di = {d: i for i, d in enumerate(dates)}
    si = {s: i for i, s in enumerate(syms)}
    T, N = len(dates), len(syms)
    H, L, C, V = (np.full((T, N), np.nan) for _ in range(4))
    for s, d, h, l, c, v in rows:
        if d in di:
            i, j = di[d], si[s]
            H[i, j], L[i, j], C[i, j], V[i, j] = h, l, c, v
    prev = np.vstack([np.full((1, N), np.nan), C[:-1]])
    step = np.abs(C / prev - 1) > 0.25                       # split / demerger steps: blank the stock around them
    for j in range(N):
        for i in np.where(step[:, j])[0]:
            for a in (H, L, C, V):
                a[max(0, i - 1):i + 30, j] = np.nan
    return dates, H, L, C, V


def _rsi(C, period: int = 14):
    import numpy as np
    d = np.vstack([np.full((1, C.shape[1]), np.nan), np.diff(C, axis=0)])
    g, l = np.fmax(d, 0), np.fmax(-d, 0)
    ag, al = np.full_like(C, np.nan), np.full_like(C, np.nan)
    for t in range(period, C.shape[0]):
        if t == period:
            ag[t], al[t] = np.nanmean(g[1:t + 1], 0), np.nanmean(l[1:t + 1], 0)
        else:
            ag[t] = (ag[t - 1] * (period - 1) + np.nan_to_num(g[t])) / period
            al[t] = (al[t - 1] * (period - 1) + np.nan_to_num(l[t])) / period
    return 100 - 100 / (1 + ag / np.where(al == 0, np.nan, al))


def replay(db_path: str = DB_PATH) -> Dict[str, Any]:
    """Replay every mapped setup. Returns {strategy_name: {...verdict...}}."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")          # all-NaN slices (stocks without history yet) are expected
        return _replay(db_path)


def _context(db_path: str) -> Optional[Dict[str, Any]]:
    """Price panel, indicators and the four setup masks. Shared by the daily replay and by StrategyEvolutionAI."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")          # all-NaN slices (stocks without history yet) are expected
        return _build_context(db_path)


def _build_context(db_path: str) -> Optional[Dict[str, Any]]:
    import numpy as np
    p = _panel(db_path)
    if p is None:
        return None
    dates, H, L, C, V = p
    T, N = C.shape
    if T < 120:
        return None
    prev = np.vstack([np.full((1, N), np.nan), C[:-1]])
    TR = np.fmax(H - L, np.fmax(np.abs(H - prev), np.abs(L - prev)))
    ATR = np.full((T, N), np.nan)
    for t in range(14, T):
        ATR[t] = np.nanmean(TR[t - 13:t + 1], 0)
    R = _rsi(C)
    avgv20 = np.full((T, N), np.nan); v3 = np.full((T, N), np.nan); hi20 = np.full((T, N), np.nan); lo20 = np.full((T, N), np.nan)
    for t in range(20, T):
        avgv20[t] = np.nanmean(V[t - 19:t + 1], 0)
        v3[t] = np.nanmean(V[t - 2:t + 1], 0)
        hi20[t] = np.nanmax(C[t - 20:t], 0)            # prior 20 closes (resistance), excluding today
        lo20[t] = np.nanmin(C[t - 19:t + 1], 0)        # 20-day low including today (support)
    VR = v3 / avgv20
    atrp = ATR / C
    base = (atrp < 0.04) & (atrp > 0.005) & (avgv20 * C / 1e7 >= 5.0)
    setups = {
        "breakout": base & (C > hi20) & (VR >= 2.0) & (R < 75),
        "retest": base & (C >= hi20 * 0.995) & (C <= hi20 * 1.01) & (R >= 50) & (R <= 65),
        "pullback": base & (C >= lo20 * 0.97) & (C <= lo20 * 1.04) & (R >= 38) & (R <= 56) & (VR >= 1.2),
        "bounce": base & (R <= 45) & (C <= lo20 * 1.02),
    }
    return {"dates": dates, "H": H, "L": L, "C": C, "V": V, "ATR": ATR, "R": R, "VR": VR, "setups": setups,
            "T": T, "N": N, "_univ": {}}


def simulate(ctx: Dict[str, Any], mask, tgt_r: float, stop_atr: float = STOP_ATR, hold: int = HOLD,
             stop_pct: Optional[float] = None, t_from: int = 30, t_to: Optional[int] = None):
    """Replay every entry in `mask` (T x N booleans). Returns (entries, per-entry-date mean net excess in %).
    Stop is stop_atr x ATR, or stop_pct of the entry price when given; early exits are ignored (as in the live design)."""
    import numpy as np
    H, L, C, ATR, T = ctx["H"], ctx["L"], ctx["C"], ctx["ATR"], ctx["T"]
    if hold not in ctx["_univ"]:
        fwd = np.full(C.shape, np.nan)
        fwd[:-hold] = C[hold:] / C[:-hold] - 1
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")     # dates with no valid forward return are expected
            ctx["_univ"][hold] = np.nanmean(np.where(np.abs(fwd) < 0.3, fwd, np.nan), axis=1)   # equal-weight universe, same window
    univ = ctx["_univ"][hold]
    hi_t = T if t_to is None else t_to
    by_day: Dict[int, List[float]] = {}
    n_entries = 0
    tt, jj = np.where(mask)
    for t, j in zip(tt, jj):
        if t < t_from or t >= hi_t or t + hold >= T or np.isnan(univ[t]):
            continue
        e, a = C[t, j], ATR[t, j]
        risk = stop_pct * e if stop_pct else stop_atr * a
        if not risk or np.isnan(risk):
            continue
        stop, tgt = e - risk, e + tgt_r * risk
        px = None
        for k in range(1, hold + 1):
            h, l_ = H[t + k, j], L[t + k, j]
            if np.isnan(h) or np.isnan(l_):
                px = None
                break
            if l_ <= stop:
                px = stop
                break
            if h >= tgt:
                px = tgt
                break
        else:
            px = C[t + hold, j]
        if px is None or np.isnan(px):
            continue
        by_day.setdefault(int(t), []).append((px / e - 1) - univ[t] - COST)
        n_entries += 1
    return n_entries, [float(np.mean(v)) * 100 for v in by_day.values()]


def _replay(db_path: str) -> Dict[str, Any]:
    import numpy as np
    from research_governance.evidence_policy import mean_verdict, UNDECIDED
    ctx = _context(db_path)
    if ctx is None:
        return {}
    out: Dict[str, Any] = {}
    cache: Dict[str, Any] = {}
    for name, (key, tgt_r) in SETUPS.items():
        if key not in cache:
            n_entries, days = simulate(ctx, ctx["setups"][key], tgt_r)
            cache[key] = {"entries": n_entries, "days": len(days), "mean_net_excess_pct": round(float(np.mean(days)), 3) if days else None,
                          "verdict": mean_verdict(days, 0.0, MIN_DAYS) if len(days) >= MIN_DAYS else UNDECIDED}
        out[name] = {**cache[key], "setup": key}
    return out


def run_daily(db_path: str = DB_PATH, cache_path: str = CACHE_PATH) -> Dict[str, Any]:
    """Recompute and persist. Never raises."""
    try:
        res = replay(db_path)
        if not res:
            return {"status": "NO_DATA"}
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        tmp = cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"computed_on": date.today().isoformat(), "results": res}, fh)
        os.replace(tmp, cache_path)
        log.info("[RealReplay] %s", {k: (v["entries"], v["mean_net_excess_pct"], v["verdict"]) for k, v in res.items()})
        return {"status": "OK", "results": res}
    except Exception as exc:
        log.warning("[RealReplay] failed: %s", exc)
        return {"status": "ERROR"}


_CACHE: Dict[str, Any] = {"mtime": None, "data": {}}


def strategy_verdict(name: str, cache_path: str = CACHE_PATH, today: Optional[date] = None) -> Optional[str]:
    """CLEARLY_BAD / CLEARLY_GOOD / UNDECIDED from the latest replay; None when there is no replay for this strategy
    (unmapped name, no cache, or a cache older than MAX_AGE_DAYS). Never raises."""
    try:
        if name not in SETUPS or not os.path.exists(cache_path):
            return None
        m = os.path.getmtime(cache_path)
        if _CACHE["mtime"] != m:
            with open(cache_path, encoding="utf-8") as fh:
                _CACHE.update({"mtime": m, "data": json.load(fh)})
        d = _CACHE["data"]
        age = ((today or date.today()) - datetime.fromisoformat(d["computed_on"]).date()).days
        if age > MAX_AGE_DAYS:
            return None
        return (d.get("results", {}).get(name) or {}).get("verdict")
    except Exception:
        return None
