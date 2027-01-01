"""Scan inputs must be real and the scan must fit its time budget (2027-01-01 rectification)."""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pytest

import opportunity_engine.equity_scanner_ai as esa
from data_feeds.data_feed_manager import DataFeedManager
from data_feeds.dhan_feed import DhanFeed


def _bars(path, symbols, days=80, last_age=1, step=0.4):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE ohlcv_daily (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, "
                 "close REAL, volume REAL)")
    for sym in symbols:
        for i in range(days):
            day = (date.today() - timedelta(days=last_age + days - 1 - i)).isoformat()
            px = 500 + step * i + (3 if i % 2 else -3)
            conn.execute("INSERT INTO ohlcv_daily VALUES (?,?,?,?,?,?,?)",
                         (sym + ".NS", day, px, px + 6, px - 6, px, 2_000_000 + 1000 * i))
    conn.commit()
    conn.close()


def _entry(sym, **kw):
    return {"symbol": sym + "   ", "base_ltp": 100.0, "resistance": 110.0, "support": 90.0,
            "volume_ratio": 9.9, "rsi": 12.0, "adv_crore": 1, **kw}


@pytest.fixture
def static(tmp_path):
    db = tmp_path / "m.db"
    _bars(db, ["AAA"])
    entries = [_entry("AAA"), _entry("BBB")]                       # BBB has no bars
    with (patch.object(esa, "_BASE_WATCHLIST", entries), patch.object(esa, "_EXTENDED_WATCHLIST", []),
          patch.object(esa, "_sr_last_refresh_date", ""), patch.object(esa, "_STATIC_CONTEXT_OK", None),
          patch.object(esa, "_RSI_CACHE", {}),
          patch("oios.db.connection.get_connection", side_effect=lambda *a, **k: sqlite3.connect(db))):
        yield entries


def test_static_entries_get_todays_real_indicators(static):
    result = esa.validate_and_refresh_sr_levels()
    assert result["refreshed"] == 1 and result["broken_symbols"] == ["BBB"]
    row = static[0]
    assert row["base_ltp"] > 500 and row["support"] < row["base_ltp"] <= row["resistance"] + 20
    assert row["rsi"] != 12.0 and row["volume_ratio"] != 9.9


def test_static_rows_have_no_noise_and_skip_names_without_bars(static):
    esa.validate_and_refresh_sr_levels()
    with patch.object(esa, "_fetch_live_prices", return_value={"AAA": 530.0, "BBB": 100.0}):
        first, second = esa._live_watchlist(), esa._live_watchlist()
    assert [r["symbol"] for r in first] == ["AAA"]
    assert first[0]["rsi"] == second[0]["rsi"] == static[0]["rsi"]
    assert first[0]["volume_ratio"] == static[0]["volume_ratio"]


def test_static_list_is_not_scanned_when_no_bars_exist(static):
    with patch("oios.db.connection.get_connection", side_effect=sqlite3.OperationalError("gone")):
        assert esa.validate_and_refresh_sr_levels()["error"]
        assert esa._live_watchlist() == []


def test_local_closes_exclude_today_and_suspended_names(tmp_path):
    db = tmp_path / "m.db"
    _bars(db, ["AAA"], last_age=0)
    with patch("oios.db.connection.get_connection", side_effect=lambda *a, **k: sqlite3.connect(db)):
        closes = esa._local_daily_closes(["AAA", "ZZZ"])
    assert set(closes) == {"AAA"} and len(closes["AAA"]) == 60     # today's partial bar is not a close
    old = tmp_path / "old.db"
    _bars(old, ["AAA"], last_age=15)
    with patch("oios.db.connection.get_connection", side_effect=lambda *a, **k: sqlite3.connect(old)):
        assert esa._local_daily_closes(["AAA"]) == {}


def test_late_price_fetch_is_kept_and_not_repeated():
    calls, release = [], threading.Event()

    def slow(symbols):
        calls.append(1)
        release.wait(5)
        return {"AAA": 101.0}

    with (patch.object(esa, "_do_fetch_prices", side_effect=slow), patch.object(esa, "_PRICE_CACHE", {}),
          patch.object(esa, "_PRICE_CACHE_TS", 0.0), patch.object(esa, "_SCAN_FETCH_WORKER", None),
          patch.object(esa, "_SCAN_PRICE_REFRESH_TIMEOUT_S", 0.05)):
        assert esa._refresh_prices_for_scan(["AAA"]) is False      # timed out, still running
        release.set()
        with patch.object(esa, "_SCAN_PRICE_REFRESH_TIMEOUT_S", 5.0):
            assert esa._refresh_prices_for_scan(["AAA"]) is True
        assert esa._PRICE_CACHE == {"AAA": 101.0} and len(calls) == 1


def _feed():
    feed = DhanFeed.__new__(DhanFeed)
    feed._dhan = MagicMock()
    return feed


def test_quote_calls_are_spaced_and_a_refused_one_is_retried():
    feed, stamps = _feed(), []

    def quote(securities):
        stamps.append(time.monotonic())
        return {"status": "failure"} if len(stamps) == 1 else {"status": "success", "data": {}}

    feed._dhan.quote_data.side_effect = quote
    feed._classify_dhan_response = lambda r, e: "MULTI_SID_REJECTED"
    with patch.object(DhanFeed, "_QUOTE_INTERVAL_S", 0.1), patch.object(DhanFeed, "_last_quote_at", 0.0):
        assert feed._market_quote("quote_data", {"NSE_EQ": [1]})["status"] == "success"
        feed._market_quote("quote_data", {"NSE_EQ": [1]})
    assert len(stamps) == 3 and all(b - a >= 0.095 for a, b in zip(stamps, stamps[1:]))


def test_large_batch_failure_is_left_to_the_yahoo_batch():
    feed = _feed()
    feed._yf_quote = MagicMock()
    feed._sim_quote = MagicMock()
    assert feed._batch_fallback("X", 141) is None
    feed._yf_quote.assert_not_called()


def test_dynamically_mapped_symbols_are_priced_by_dhan_not_yahoo():
    mgr = DataFeedManager.__new__(DataFeedManager)
    mgr.dhan, mgr.angelone, mgr.yahoo, mgr._stats = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    mgr.dhan.is_live, mgr.angelone.is_live = True, False
    mgr.dhan._extra_map = {"GESHIP": {"security_id": "1", "segment": "NSE_EQ"}}
    mgr.dhan.get_multiple_quotes.side_effect = lambda syms: {s: MagicMock(feed_source="DHAN") for s in syms}
    mgr.yahoo.get_multiple_quotes.return_value = {}
    mgr._last_yahoo_refresh = None
    mgr.get_multiple_quotes(["RELIANCE.NS", "GESHIP.NS", "UNKNOWNX.NS"])
    assert mgr.dhan.get_multiple_quotes.call_args[0][0] == ["RELIANCE.NS", "GESHIP.NS"]
    assert mgr.yahoo.get_multiple_quotes.call_args[0][0] == ["UNKNOWNX.NS"]
