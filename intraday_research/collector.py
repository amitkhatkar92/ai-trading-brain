"""Resumable 5-minute history collector (Dhan data API) -- research only.

Never touches order/position code. Safe to re-run: bars are INSERT OR IGNORE and
completed windows are logged.  Rate-limit (DH-904) is handled with back-off.
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from typing import Callable, Dict, Iterable, Optional

from intraday_research import store

log = logging.getLogger(__name__)

DEFAULT_START = "2024-10-01"
THROTTLE_S = 0.25
MAX_RETRIES = 6


def _is_rate_limited(resp) -> bool:
    try:
        return resp.get("remarks", {}).get("error_code") == "DH-904"
    except Exception:
        return False


def fetch_window(dhan, meta: Dict, frm: str, to: str, sleep: Callable[[float], None] = time.sleep):
    """Return the raw Dhan response for [frm, to]; to is passed +1 day because the API end is exclusive."""
    to_excl = (datetime.strptime(to, "%Y-%m-%d").date() + timedelta(days=1)).isoformat()
    resp = None
    for attempt in range(MAX_RETRIES):
        resp = dhan.intraday_minute_data(
            security_id=meta["security_id"], exchange_segment=meta["segment"],
            instrument_type=meta.get("itype", "EQUITY"), interval="5",
            from_date=frm, to_date=to_excl)
        if _is_rate_limited(resp):
            sleep(2.0 * (attempt + 1))
            continue
        break
    return resp


def collect(dhan, lookup: Callable[[str], Optional[Dict]], symbols: Iterable[str], start: str = DEFAULT_START,
            end: Optional[str] = None, con=None, max_calls: Optional[int] = None,
            throttle: float = THROTTLE_S, deadline_ts: Optional[float] = None,
            sleep: Callable[[float], None] = time.sleep) -> Dict[str, int]:
    """Fill missing history for each symbol. Returns counters. Stops at max_calls or deadline."""
    con = con or store.connect()
    end = end or date.today().isoformat()
    stats = {"symbols": 0, "calls": 0, "bars": 0, "failed": 0, "no_meta": 0, "empty": 0}
    for sym in symbols:
        if deadline_ts and time.time() > deadline_ts:
            break
        if max_calls is not None and stats["calls"] >= max_calls:
            break
        meta = lookup(sym)
        if not meta:
            stats["no_meta"] += 1
            continue
        stats["symbols"] += 1
        last = store.last_date(con, sym)
        frm0 = (datetime.strptime(last, "%Y-%m-%d").date() + timedelta(days=1)).isoformat() if last else start
        if frm0 > end:
            continue
        done = store.done_windows(con, sym)
        for frm, to in store.windows(frm0, end):
            if (frm, to) in done and to < end:
                continue
            resp = fetch_window(dhan, meta, frm, to, sleep=sleep)
            stats["calls"] += 1
            rows = store.parse_dhan_response(resp)
            if rows:
                n = store.insert_bars(con, sym, rows)
                stats["bars"] += n
                store.log_fetch(con, sym, frm, to, "OK", n)
            elif isinstance(resp, dict) and resp.get("status") == "success":
                stats["empty"] += 1
                store.log_fetch(con, sym, frm, to, "EMPTY", 0)
            else:
                stats["failed"] += 1
                store.log_fetch(con, sym, frm, to, "FAILED", 0)
            sleep(throttle)
            if (deadline_ts and time.time() > deadline_ts) or (max_calls is not None and stats["calls"] >= max_calls):
                break
        con.commit()
    con.commit()
    return stats
