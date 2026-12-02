"""Isolated store for historical intraday (5-minute) bars -- research only.

Own SQLite file (data/intraday_5m.db), never read by any live trading path.
Bars are stored once and never edited: INSERT OR IGNORE on (symbol, ts).
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional, Tuple

DB_PATH = os.path.join("data", "intraday_5m.db")
_IST = timezone(timedelta(hours=5, minutes=30))

SCHEMA = """
CREATE TABLE IF NOT EXISTS intraday_bars (
    symbol TEXT NOT NULL,
    ts     INTEGER NOT NULL,          -- epoch seconds (UTC) of the bar start
    o REAL, h REAL, l REAL, c REAL, v REAL,
    PRIMARY KEY (symbol, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS fetch_log (
    symbol TEXT NOT NULL,
    from_date TEXT NOT NULL,
    to_date TEXT NOT NULL,
    status TEXT NOT NULL,             -- OK | EMPTY | FAILED
    bars INTEGER NOT NULL DEFAULT 0,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (symbol, from_date, to_date)
);
"""


def connect(path: Optional[str] = None) -> sqlite3.Connection:
    p = path or DB_PATH
    d = os.path.dirname(p)
    if d:
        os.makedirs(d, exist_ok=True)
    con = sqlite3.connect(p, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def parse_dhan_response(resp) -> List[Tuple[int, float, float, float, float, float]]:
    """Dhan intraday payload -> [(ts, o, h, l, c, v)]. Empty list on anything unexpected."""
    try:
        if not isinstance(resp, dict) or resp.get("status") != "success":
            return []
        data = resp.get("data") or {}
        ts = data.get("timestamp") or data.get("start_Time") or []
        o, h, l, c, v = (data.get(k) or [] for k in ("open", "high", "low", "close", "volume"))
        n = min(len(ts), len(o), len(h), len(l), len(c), len(v))
        rows = []
        for i in range(n):
            if None in (ts[i], o[i], h[i], l[i], c[i]):
                continue
            rows.append((int(ts[i]), float(o[i]), float(h[i]), float(l[i]), float(c[i]), float(v[i] or 0)))
        return rows
    except Exception:
        return []


def insert_bars(con: sqlite3.Connection, symbol: str, rows: Iterable[Tuple]) -> int:
    before = con.total_changes
    con.executemany(
        "INSERT OR IGNORE INTO intraday_bars(symbol, ts, o, h, l, c, v) VALUES (?,?,?,?,?,?,?)",
        [(symbol, *r) for r in rows],
    )
    return con.total_changes - before


def last_date(con: sqlite3.Connection, symbol: str) -> Optional[str]:
    r = con.execute("SELECT MAX(ts) FROM intraday_bars WHERE symbol=?", (symbol,)).fetchone()
    if not r or r[0] is None:
        return None
    return datetime.fromtimestamp(r[0], _IST).strftime("%Y-%m-%d")


def done_windows(con: sqlite3.Connection, symbol: str) -> set:
    return {(a, b) for a, b in con.execute(
        "SELECT from_date, to_date FROM fetch_log WHERE symbol=? AND status IN ('OK','EMPTY')", (symbol,))}


def log_fetch(con: sqlite3.Connection, symbol: str, frm: str, to: str, status: str, bars: int) -> None:
    con.execute(
        "INSERT OR REPLACE INTO fetch_log(symbol, from_date, to_date, status, bars, fetched_at) VALUES (?,?,?,?,?,?)",
        (symbol, frm, to, status, bars, datetime.now(_IST).isoformat(timespec="seconds")),
    )


def windows(start: str, end: str, step_days: int = 80) -> List[Tuple[str, str]]:
    """Calendar windows [from, to] each at most step_days wide (Dhan allows 90)."""
    s = datetime.strptime(start, "%Y-%m-%d").date()
    e = datetime.strptime(end, "%Y-%m-%d").date()
    out, cur = [], s
    while cur <= e:
        nxt = min(cur + timedelta(days=step_days - 1), e)
        out.append((cur.isoformat(), nxt.isoformat()))
        cur = nxt + timedelta(days=1)
    return out
