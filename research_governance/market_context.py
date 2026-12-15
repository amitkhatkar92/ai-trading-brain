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


_CACHE: Dict[str, Any] = {"day": None, "state": None, "at": 0.0}
DOWN_CAP_SHARE = 0.6        # in a downtrend the carry lane may hold 60% of its normal positions
LEDGER = os.path.join("data", "research_governance", "trend_ledger.jsonl")
SYSTEM_VIEW_TO_LABEL = {"bull_trend": "UP", "range_market": "RANGE", "bear_market": "DOWN", "volatile": "RANGE",
                        "volatile_market": "RANGE", "bear_trend": "DOWN"}


def cached_state(today: Optional[str] = None, max_age_s: float = 3600.0) -> Optional[Dict[str, Any]]:
    """Market state, recomputed at most once per hour (the underlying data is daily)."""
    import time
    from datetime import date as _d
    day = today or _d.today().isoformat()
    if _CACHE["day"] == day and time.time() - _CACHE["at"] < max_age_s and _CACHE["state"] is not None:
        return _CACHE["state"]
    st = market_state()
    _CACHE.update({"day": day, "state": st, "at": time.time()})
    return st


def exposure_cap(base_positions: int, state: Optional[Dict[str, Any]]) -> int:
    """Carry-lane capacity for new entries. Normal in UP/RANGE; 60% (never below 1) in a downtrend.
    Open positions are never closed by this; it only limits how many new ones are added."""
    if state and state.get("label") == "DOWN":
        return max(1, int(round(base_positions * DOWN_CAP_SHARE)))
    return base_positions


def trend_position_cap(base_positions: int) -> int:
    """Used by the orchestrator. Fails open to the normal capacity; ENABLE_TREND_EXPOSURE_CAP=false switches it off."""
    try:
        import config
        if not getattr(config, "ENABLE_TREND_EXPOSURE_CAP", True):
            return base_positions
        cap = exposure_cap(base_positions, cached_state())
        if cap != base_positions:
            log.warning("[TrendExposure] downtrend: new-carry capacity %d -> %d", base_positions, cap)
        return cap
    except Exception:
        return base_positions


def _system_view(path: str = os.path.join("data", "regime_probability_history.json"), day: Optional[str] = None) -> Optional[str]:
    try:
        import json
        with open(path, encoding="utf-8") as fh:
            hist = json.load(fh)
        rows = [r for r in hist if (day is None or str(r.get("ts", ""))[:10] == day)]
        return (rows[-1].get("probabilities") or {}).get("dominant") if rows else None
    except Exception:
        return None


def record_daily(day: Optional[str] = None, path: str = LEDGER, base_positions: Optional[int] = None) -> Dict[str, Any]:
    """One line per day: independent trend label, what the system's own regime model said, the capacity applied.
    Returns the running agreement between the two. Never raises."""
    try:
        import json
        from datetime import date as _d
        day = day or _d.today().isoformat()
        rows = []
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                rows = [json.loads(x) for x in fh if x.strip()]
        if not any(r.get("date") == day for r in rows):
            st = market_state()
            if st:
                if base_positions is None:
                    import config
                    base_positions = int(config.MAX_POSITIONS)
                sysv = _system_view(day=day)
                row = {"date": day, "label": st["label"], "ret20_pct": st["ret20_pct"],
                       "system_view": sysv, "system_label": SYSTEM_VIEW_TO_LABEL.get(str(sysv)),
                       "cap": exposure_cap(base_positions, st), "base_cap": base_positions}
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
                rows.append(row)
        scored = [r for r in rows if r.get("system_label")]
        agree = sum(1 for r in scored if r["system_label"] == r["label"])
        return {"days": len(rows), "scored": len(scored), "agreement": round(agree / len(scored), 2) if scored else None}
    except Exception as exc:
        log.debug("[TrendLedger] failed: %s", exc)
        return {}


def describe(state: Optional[Dict[str, Any]]) -> str:
    if not state:
        return ""
    word = {"UP": "uptrend", "DOWN": "downtrend", "RANGE": "sideways"}[state["label"]]
    text = (f"Market: {word}. The average liquid stock is {state['ret20_pct']:+.1f}% over 20 sessions "
            f"({'above' if state['above_ma20'] else 'below'} its 20-day average).")
    if state["label"] == "UP":
        text += " Profits in an uptrend are not proof of skill."
    return text
