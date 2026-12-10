"""DTA-SIM-QUOTE-LEAK-001: a simulated quote must never reach the monitor as 'DHAN'."""
from types import SimpleNamespace

from data_feeds.market_data_router import MarketDataRouter


def _quote(sym, ltp, src):
    return SimpleNamespace(symbol=sym, ltp=ltp, feed_source=src, fallback_active=False,
                           feed_degraded=False)


def _router(dhan_raw, yahoo_raw=None):
    r = MarketDataRouter.__new__(MarketDataRouter)
    r._dhan = SimpleNamespace(is_live=True, get_multiple_quotes=lambda syms: dhan_raw)
    r._yahoo = SimpleNamespace(is_live=True, get_multiple_quotes=lambda syms: yahoo_raw or {})
    r._ltp_cache = {}
    for n in ("_dhan_success", "_dhan_fail", "_yahoo_success", "_yahoo_fail",
              "_cache_served", "_degraded_count", "_divergence_count", "_total_calls"):
        setattr(r, n, 0)
    r._last_degraded, r._last_source_dist, r._last_symbol_sources = set(), {}, {}
    return r


def test_sim_quote_is_not_returned_as_dhan():
    r = _router({"RAYMOND": _quote("RAYMOND", 1003.39, "SIM"),
                 "ITC": _quote("ITC", 301.6, "DHAN")})
    out = r.get_live_prices(["RAYMOND", "ITC"])
    assert "RAYMOND" not in out and out["ITC"].ltp == 301.6
    assert "RAYMOND" in r.get_degraded_symbols()   # no cache, no Yahoo: excluded, not faked


def test_sim_quote_falls_back_to_recent_cache_not_to_sim_price():
    import time
    r = _router({"RAYMOND": _quote("RAYMOND", 1003.39, "SIM")})
    r._ltp_cache["RAYMOND"] = (1252.1, time.monotonic(), "DHAN")
    q = r.get_live_prices(["RAYMOND"])["RAYMOND"]
    assert q.ltp == 1252.1 and q.feed_source == "CACHE" and q.feed_degraded


def test_real_dhan_quote_still_labelled_live():
    r = _router({"ITC": _quote("ITC", 301.6, "DHAN")})
    q = r.get_live_prices(["ITC"])["ITC"]
    assert q.feed_source == "DHAN" and not q.feed_degraded
