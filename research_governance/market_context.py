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

from utils import get_logger

log = get_logger(__name__)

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


# Risk state (DTA-RISK-STATE-001). Direction of the market is not predictable from these data
# (every feature has rank correlation ~0 with the next 5-session return), but the SIZE of the
# next week's moves is: on 491 sessions, with thresholds fixed on the first half, the average
# absolute 5-session index move was 1.4% with no flag and 3.3-3.6% with all three, in both
# halves. This is a forecast of risk, not of direction.
RV_STRESS = 1.25        # 10-session realised volatility of the index, % per day
DD_STRESS = -4.3        # index below its 60-session high by more than this, %
BREADTH_STRESS = 0.40   # share of stocks above their own 50-session average


def risk_from_levels(levels: List[tuple], closes: Dict[str, Dict[str, float]]) -> Optional[Dict[str, Any]]:
    """CALM (0 flags) / NORMAL (1) / STRESSED (2+). None when there is too little history."""
    if len(levels) < 61:
        return None
    vals = [v for _, v in levels]
    rets = [(vals[i] / vals[i - 1] - 1) * 100 for i in range(len(vals) - 10, len(vals))]
    mean = sum(rets) / len(rets)
    rv = (sum((x - mean) ** 2 for x in rets) / len(rets)) ** 0.5
    dd = (vals[-1] / max(vals[-60:]) - 1) * 100
    above = total = 0
    for per in closes.values():
        px = [per[d] for d, _ in levels[-50:] if d in per]
        if len(px) >= 40 and levels[-1][0] in per:
            total += 1
            above += per[levels[-1][0]] > sum(px) / len(px)
    breadth = above / total if total >= 100 else None
    flags = (rv > RV_STRESS) + (dd < DD_STRESS) + (breadth is not None and breadth < BREADTH_STRESS)
    return {"state": "CALM" if flags == 0 else "NORMAL" if flags == 1 else "STRESSED", "flags": int(flags),
            "rv10_pct": round(rv, 2), "drawdown_pct": round(dd, 2),
            "breadth50": round(breadth, 2) if breadth is not None else None}


def _merge_model(risk: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Add the self-retraining 19-year model (risk_model.py). STRESSED if either it or the stock-breadth flags say so.
    Both were validated independently; the model is ignored automatically if its live score turns negative."""
    try:
        from research_governance.risk_model import current_forecast
        fc = current_forecast()
        if not fc:
            return risk
        merged = dict(risk or {"state": "NORMAL", "flags": 0})
        merged["model_state"] = fc["state"]
        merged["model_pct"] = fc["percentile"]
        merged["expected_daily_vol_pct"] = fc["expected_daily_vol_pct"]
        if fc["state"] == "STRESSED":
            merged["state"] = "STRESSED"
        elif fc["state"] == "CALM" and merged.get("state") == "NORMAL":
            merged["state"] = "CALM"
        return merged
    except Exception:
        return risk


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
        levels = index_levels(closes)
        state = state_from_levels(levels)
        if state is not None:
            state["risk"] = _merge_model(risk_from_levels(levels, closes))
        return state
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
    """Carry-lane capacity for new entries. Normal in UP/RANGE; 60% (never below 1) in a downtrend
    or when the risk state is STRESSED (moves expected to be about twice as large, so the same
    number of names carries more gap risk). Open positions are never closed by this."""
    if state and (state.get("label") == "DOWN" or (state.get("risk") or {}).get("state") == "STRESSED"):
        return max(1, int(round(base_positions * DOWN_CAP_SHARE)))
    return base_positions


def is_stressed() -> bool:
    """True when the forecast says the next week's moves will be unusually large. Fails open (False)."""
    try:
        import config
        if not getattr(config, "ENABLE_RISK_STATE_GATES", True):
            return False
        return ((cached_state() or {}).get("risk") or {}).get("state") == "STRESSED"
    except Exception:
        return False


def trend_position_cap(base_positions: int) -> int:
    """Used by the orchestrator. Fails open to the normal capacity; ENABLE_TREND_EXPOSURE_CAP=false switches it off."""
    try:
        import config
        if not getattr(config, "ENABLE_TREND_EXPOSURE_CAP", True):
            return base_positions
        cap = exposure_cap(base_positions, cached_state())
        if cap != base_positions:
            log.warning("[TrendExposure] downtrend or stressed market: new-carry capacity %d -> %d", base_positions, cap)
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
                rk = st.get("risk") or {}
                row.update({"risk_state": rk.get("state"), "risk_flags": rk.get("flags"),
                            "rv10_pct": rk.get("rv10_pct"), "drawdown_pct": rk.get("drawdown_pct"),
                            "breadth50": rk.get("breadth50")})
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
    rk = state.get("risk")
    if rk:
        text += {"CALM": " Risk: calm, moves of about 1.4% a week are normal.",
                 "NORMAL": " Risk: normal.",
                 "STRESSED": " Risk: stressed, weekly moves are likely to be about twice as large; "
                             "fewer new positions and no short-volatility option trades."}[rk["state"]]
        if rk.get("expected_daily_vol_pct") is not None:
            text += f" Model forecast: about {rk['expected_daily_vol_pct']:.1f}% a day over the next week."
    return text


def forward_check(path: str = LEDGER) -> Dict[str, Any]:
    """Mean absolute next-5-session index move by recorded risk state, for ledger days that now have 5 sessions
    after them. Measures whether the forecast keeps working on new data. Never raises."""
    try:
        import json
        rows = [json.loads(x) for x in open(path, encoding="utf-8") if x.strip()] if os.path.exists(path) else []
        rows = [r for r in rows if r.get("risk_state")]
        if not rows:
            return {}
        import sqlite3
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            syms = [r[0] for r in con.execute(
                "SELECT symbol FROM (SELECT symbol, AVG(close*volume) v FROM ohlcv_daily WHERE trade_date >= date('now','-60 day') "
                "AND symbol NOT LIKE '^%' GROUP BY symbol HAVING COUNT(*) >= 30) ORDER BY v DESC LIMIT ?", (UNIVERSE,))]
            ph = ",".join("?" * len(syms))
            closes: Dict[str, Dict[str, float]] = {}
            first = min(r["date"] for r in rows)
            for s, d, c in con.execute(f"SELECT symbol, trade_date, close FROM ohlcv_daily WHERE symbol IN ({ph}) AND trade_date >= ?",
                                       syms + [first]):
                if c and c > 0:
                    closes.setdefault(s, {})[d] = c
        finally:
            con.close()
        lv = index_levels(closes)
        pos = {d: i for i, (d, _) in enumerate(lv)}
        out: Dict[str, List[float]] = {}
        for r in rows:
            i = pos.get(r["date"])
            if i is not None and i + 5 < len(lv):
                out.setdefault(r["risk_state"], []).append(abs(lv[i + 5][1] / lv[i][1] - 1) * 100)
        return {k: {"n": len(v), "mean_abs_move_5d_pct": round(sum(v) / len(v), 2)} for k, v in out.items()}
    except Exception as exc:
        log.debug("[RiskForward] failed: %s", exc)
        return {}
