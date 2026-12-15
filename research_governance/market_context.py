"""Market context: what the market itself did (DTA-MARKET-CONTEXT-001).

A long-only book earns when the market rises whatever the quality of its picks, so
profit alone cannot show skill (owner's point, 2026-12-15). This module describes
the market from the data we already hold: an equal-weight index of the 300 most
liquid stocks, its 20-session move and whether it is above its 20-session average.

Measured on two years of this universe (2024-10 to 2026-12), the trend state has
NO timing value for entries: the 5-session forward return was +0.29% after "above
20-day average" and +0.44% after "below" (short-term mean reversion). The state is
therefore reported and used to judge results, not used to gate trades.

Read-only. Never raises.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

DB_PATH = os.path.join("data", "market_behavior.db")
UNIVERSE = 300
UP_PCT = 2.0


def classify(ret20_pct: float, above_ma20: bool) -> str:
    if ret20_pct > UP_PCT and above_ma20:
        return "UP"
    if ret20_pct < -UP_PCT and not above_ma20:
        return "DOWN"
    return "RANGE"


def index_levels(closes: Dict[str, Dict[str, float]], min_names: int = 150) -> List[tuple]:
    """Equal-weight index from {symbol: {date: close}}; daily moves beyond 25% are split/demerger steps and ignored."""
    count: Dict[str, int] = {}
    for per in closes.values():
        for d in per:
            count[d] = count.get(d, 0) + 1
    dates = sorted(d for d, n in count.items() if n >= min_names)
    level = 100.0
    out = [(dates[0], level)] if dates else []
    for a, b in zip(dates, dates[1:]):
        moves = [per[b] / per[a] - 1 for per in closes.values() if a in per and b in per and per[a] > 0]
        moves = [m for m in moves if abs(m) < 0.25]
        level *= 1 + (sum(moves) / len(moves) if moves else 0.0)
        out.append((b, level))
    return out


def state_from_levels(levels: List[tuple]) -> Optional[Dict[str, Any]]:
    if len(levels) < 21:
        return None
    last = levels[-1][1]
    ret20 = (last / levels[-21][1] - 1) * 100
    ret5 = (last / levels[-6][1] - 1) * 100 if len(levels) >= 6 else None
    ma20 = sum(v for _, v in levels[-20:]) / 20
    return {"date": levels[-1][0], "ret20_pct": round(ret20, 2),
            "ret5_pct": round(ret5, 2) if ret5 is not None else None,
            "above_ma20": last > ma20, "label": classify(ret20, last > ma20)}


def market_state(db_path: str = DB_PATH, lookback_days: int = 120) -> Optional[Dict[str, Any]]:
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            syms = [r[0] for r in con.execute(
                "SELECT symbol FROM (SELECT symbol, AVG(close*volume) v FROM ohlcv_daily "
                "WHERE trade_date >= date('now','-60 day') AND symbol NOT LIKE '^%' "
                "GROUP BY symbol HAVING COUNT(*) >= 30) ORDER BY v DESC LIMIT ?", (UNIVERSE,))]
            if not syms:
                return None
            ph = ",".join("?" * len(syms))
            closes: Dict[str, Dict[str, float]] = {}
            for s, d, c in con.execute(
                    f"SELECT symbol, trade_date, close FROM ohlcv_daily WHERE symbol IN ({ph}) "
                    f"AND trade_date >= date('now','-{int(lookback_days)} day')", syms):
                if c and c > 0:
                    closes.setdefault(s, {})[d] = c
        finally:
            con.close()
        return state_from_levels(index_levels(closes))
    except Exception as exc:
        log.debug("[MarketContext] unavailable: %s", exc)
        return None


def describe(state: Optional[Dict[str, Any]]) -> str:
    if not state:
        return ""
    word = {"UP": "uptrend", "DOWN": "downtrend", "RANGE": "sideways"}[state["label"]]
    text = (f"Market: {word}. The average liquid stock is {state['ret20_pct']:+.1f}% over 20 sessions "
            f"({'above' if state['above_ma20'] else 'below'} its 20-day average).")
    if state["label"] == "UP":
        text += " Profits in an uptrend are not proof of skill."
    return text
