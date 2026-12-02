"""Seed / top up the isolated 5-minute research store (manual or scheduled).

Run on the VPS after the close, e.g.
  docker exec -d -w /app ai-trading-brain python3 -m scripts.seed_intraday_5m_001
Never imports order/risk code.  Resumable.
"""
from __future__ import annotations

import logging
import os
import sys
import time

sys.path.insert(0, os.getcwd())


def _symbols():
    import sqlite3
    con = sqlite3.connect("file:data/market_behavior.db?mode=ro", uri=True)
    rows = con.execute("SELECT symbol FROM universe_stocks WHERE is_active=1 ORDER BY symbol").fetchall()
    con.close()
    syms = [r[0].replace(".NS", "") for r in rows]
    return ["NIFTY"] + syms


def main(max_minutes: float = 0, start: str = None) -> dict:
    from data_feeds.data_feed_manager import get_feed_manager
    from intraday_research import collector
    feed = get_feed_manager().dhan
    if not feed._extra_map:   # fresh process: the instrument list loads in a background thread
        feed._load_instrument_list()
        for _ in range(90):
            if feed._extra_map:
                break
            time.sleep(2)
    deadline = time.time() + max_minutes * 60 if max_minutes else None
    stats = collector.collect(feed._dhan, feed._lookup, _symbols(), start=start or collector.DEFAULT_START,
                              deadline_ts=deadline)
    print("collector:", stats, flush=True)
    return stats


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)   # CLI only: never silence logging inside the live process
    mm = float(sys.argv[1]) if len(sys.argv) > 1 else 0
    main(mm)
