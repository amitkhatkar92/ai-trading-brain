"""Real market inputs for MarketDataAI (DTA-REAL-MARKET-INPUTS-001).

Audit 2026-12-17: the live market snapshot used random numbers for market breadth, FII/DII flows, VIX when a quote was
missing and every index without a live quote (so PSU Bank, the NIFTY 500 / midcap / smallcap rows). The regime
classifier, sector leaders, liquidity bias and KDA's market context were therefore partly noise.

This module supplies the real values, or None when they are not available. Callers must treat None as "unknown",
never replace it with a random or invented number. Every function is cached, bounded in time and never raises.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Dict, Optional

from utils import get_logger

log = get_logger(__name__)

DB_PATH = os.path.join("data", "market_behavior.db")
VIX_HISTORY = os.path.join("data", "market_history", "index_vix_history.json")
MIN_VALUE_TRADED_CR = 5.0          # liquid stocks only: close x volume of the latest session, in crore
MIN_NAMES = 100
FII_URL = "https://www.nseindia.com/api/fiidiiTradeReact"
FII_TTL_S = 1800.0

_BREADTH: Dict[str, Any] = {"key": None, "value": None}
_FII: Dict[str, Any] = {"at": 0.0, "value": None}
_VIX: Dict[str, Any] = {"value": None, "at": 0.0}


def advance_ratio(db_path: str = DB_PATH) -> Optional[Dict[str, Any]]:
    """Share of liquid stocks that closed higher than the previous close on the latest complete session.
    {"value": 0..1, "date": ..., "names": n} or None."""
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT trade_date FROM ohlcv_daily WHERE symbol NOT LIKE '^%' GROUP BY trade_date "
                              "HAVING COUNT(*) >= ? ORDER BY trade_date DESC LIMIT 2", (MIN_NAMES * 3,)).fetchall()
            if len(row) < 2:
                return None
            last, prev = row[0][0], row[1][0]
            if _BREADTH["key"] == last:
                return _BREADTH["value"]
            rows = con.execute(
                "SELECT a.close, b.close, a.volume FROM ohlcv_daily a JOIN ohlcv_daily b ON a.symbol = b.symbol "
                "WHERE a.trade_date = ? AND b.trade_date = ? AND a.symbol NOT LIKE '^%' AND a.close > 0 AND b.close > 0",
                (last, prev)).fetchall()
        finally:
            con.close()
        rets = [(c / p - 1) for c, p, v in rows if c * (v or 0) / 1e7 >= MIN_VALUE_TRADED_CR and abs(c / p - 1) < 0.25]
        if len(rets) < MIN_NAMES:
            return None
        val = {"value": round(sum(1 for r in rets if r > 0) / len(rets), 3), "date": last, "names": len(rets)}
        _BREADTH.update({"key": last, "value": val})
        return val
    except Exception as exc:
        log.debug("[RealInputs] breadth unavailable: %s", exc)
        return None


def fii_dii_today() -> Optional[Dict[str, float]]:
    """Latest published FII/FPI and DII cash-market buy/sell in INR crore (NSE public API), or None."""
    now = time.time()
    if now - _FII["at"] < FII_TTL_S:
        return _FII["value"]
    _FII["at"] = now                       # a failed call is not retried for FII_TTL_S either
    try:
        import requests
        r = requests.get(FII_URL, timeout=6, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
            "Referer": "https://www.nseindia.com/"})
        if r.status_code != 200:
            _FII["value"] = None
            return None
        out: Dict[str, float] = {}
        for row in r.json():
            cat = str(row.get("category", "")).upper()
            key = "fii" if cat.startswith("FII") else "dii" if cat.startswith("DII") else None
            if key:
                out[f"{key}_buy"] = float(str(row["buyValue"]).replace(",", ""))
                out[f"{key}_sell"] = float(str(row["sellValue"]).replace(",", ""))
                out["date"] = str(row.get("date", ""))
        ok = all(k in out for k in ("fii_buy", "fii_sell", "dii_buy", "dii_sell"))
        _FII["value"] = out if ok else None
        return _FII["value"]
    except Exception as exc:
        log.debug("[RealInputs] FII/DII unavailable: %s", exc)
        _FII["value"] = None
        return None


def remember_vix(value: float) -> None:
    if value and value > 0:
        _VIX.update({"value": float(value), "at": time.time()})


def last_known_vix(history_path: str = VIX_HISTORY) -> Optional[Dict[str, Any]]:
    """Most recent real India VIX: the last live reading of this process, else the last close in the history file."""
    try:
        if _VIX["value"]:
            return {"value": _VIX["value"], "source": "LAST_LIVE"}
        with open(history_path, encoding="utf-8") as fh:
            h = json.load(fh).get("vix") or {}
        if h:
            d = max(h)
            return {"value": float(h[d][3]), "source": f"HISTORY_{d}"}
    except Exception:
        pass
    return None
