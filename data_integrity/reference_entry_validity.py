"""Reference-entry validity: was the price a signal was built on a real price for that session?

A scan-time price that the scanner observed during a session must lie inside that
session's [low, high] range. Prices that were simulated, or that fell back to a
stale base price, usually do not (e.g. a pre-split price, or yesterday's close
after a gap), and any return measured from them is wrong.

This module only classifies. It never edits data, reads the local daily-bar
store read-only, and fails open: when the session bar is missing the result is
UNVERIFIED (never INVALID), unless the signal itself says its price was not live.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from utils import get_logger

log = get_logger(__name__)

DB_PATH = Path(__file__).resolve().parents[1] / "data" / "market_behavior.db"

VALID = "VALID"
INVALID = "INVALID"
UNVERIFIED = "UNVERIFIED"

# A real quote can sit outside the daily bar (feed vs exchange bar differences,
# auction ticks). Measured on production: 18% of out-of-range entries were
# within 1%, i.e. plausible feed noise, so only larger misses are "provably bad".
RANGE_TOLERANCE = 0.01

REASON_OUTSIDE_RANGE = "ENTRY_OUTSIDE_SESSION_RANGE"
REASON_NOT_LIVE = "NOT_LIVE_PRICE_UNVERIFIABLE"
REASON_NO_ENTRY = "NO_ENTRY_PRICE"

_cache: Dict[Tuple[str, str, str], Optional[Tuple[float, float, float]]] = {}
_lock = threading.Lock()


def _bare(symbol: str) -> str:
    return (symbol or "").strip().upper().replace(".NS", "").replace(".BO", "")


def _load_bar(symbol: str, trading_date: str, db_path: Path) -> Optional[Tuple[float, float, float]]:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT low, high, close FROM ohlcv_daily WHERE symbol = ? AND trade_date = ?",
            (f"{_bare(symbol)}.NS", trading_date),
        ).fetchone()
    finally:
        conn.close()
    if not row or None in row or row[0] <= 0 or row[1] <= 0 or row[1] < row[0]:
        return None
    return float(row[0]), float(row[1]), float(row[2])


def session_bar(
    symbol: str, trading_date: str, db_path: Optional[Path] = None,
) -> Optional[Tuple[float, float, float]]:
    """Return (low, high, close) of the symbol's bar on trading_date, or None."""
    path = db_path or DB_PATH
    key = (str(path), _bare(symbol), trading_date)
    with _lock:
        if key in _cache and _cache[key] is not None:
            return _cache[key]
    try:
        bar = _load_bar(symbol, trading_date, path)
    except (sqlite3.Error, ValueError, OSError) as exc:
        log.debug("[ReferenceEntry] %s %s bar unavailable: %s", symbol, trading_date, exc)
        return None
    if bar is not None:
        with _lock:
            _cache[key] = bar
    return bar


def check_reference_entry(
    symbol: str,
    trading_date: str,
    entry: Any,
    price_is_live: Optional[bool] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Classify a scan-time entry price. Returns {"status", "reason", ...details}."""
    try:
        price = float(entry or 0.0)
    except (TypeError, ValueError):
        price = 0.0
    if price <= 0:
        return {"status": INVALID, "reason": REASON_NO_ENTRY}

    bar = session_bar(symbol, trading_date, db_path)
    if bar is None:
        if price_is_live is False:
            return {"status": INVALID, "reason": REASON_NOT_LIVE}
        return {"status": UNVERIFIED, "reason": "NO_SESSION_BAR"}

    low, high, close = bar
    details = {
        "entry": round(price, 4),
        "session_low": low,
        "session_high": high,
        "session_close": close,
    }
    if low * (1 - RANGE_TOLERANCE) <= price <= high * (1 + RANGE_TOLERANCE):
        return {"status": VALID, "reason": "", **details}
    return {"status": INVALID, "reason": REASON_OUTSIDE_RANGE, **details}
