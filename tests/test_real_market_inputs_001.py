import os
import sqlite3
import tempfile
import json
from types import SimpleNamespace as NS

import pytest

from market_intelligence import real_market_inputs as rmi
from market_intelligence.liquidity_ai import LiquidityAI
from market_intelligence.sector_rotation_ai import SectorRotationAI


def _db(n_names=150, up_share=0.7, days=("2026-12-15", "2026-12-16")):
    p = os.path.join(tempfile.mkdtemp(), "m.db")
    con = sqlite3.connect(p)
    con.execute("create table ohlcv_daily(symbol text, trade_date text, open real, close real, volume real)")
    for i in range(n_names):
        up = i < int(n_names * up_share)
        con.execute("insert into ohlcv_daily values (?,?,?,?,?)", (f"S{i}.NS", days[0], 100, 100, 1e6))
        con.execute("insert into ohlcv_daily values (?,?,?,?,?)", (f"S{i}.NS", days[1], 100, 101 if up else 99, 1e6))
    con.commit(); con.close()
    return p


def test_breadth_is_the_real_advance_ratio_and_cached_per_session():
    p = _db(320, 0.7)
    rmi._BREADTH.update({"key": None, "value": None})
    r = rmi.advance_ratio(p)
    assert r["value"] == pytest.approx(0.7, abs=0.01) and r["date"] == "2026-12-16" and r["names"] == 320
    assert rmi.advance_ratio(p) is r                                          # second call: served from the cache
    rmi._BREADTH.update({"key": None, "value": None})


def test_breadth_is_unknown_not_random_when_data_is_thin_or_missing():
    rmi._BREADTH.update({"key": None, "value": None})
    assert rmi.advance_ratio(_db(40, 0.5)) is None
    assert rmi.advance_ratio("/nonexistent.db") is None


def test_fii_dii_parses_nse_payload_and_fails_to_none(monkeypatch):
    payload = [{"category": "DII", "buyValue": "14,303.37", "sellValue": "13491.04", "date": "14-Dec-2026"},
               {"category": "FII/FPI", "buyValue": "15806.22", "sellValue": "14064.23", "date": "14-Dec-2026"}]
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: NS(status_code=200, json=lambda: payload))
    rmi._FII.update({"at": 0.0, "value": None})
    out = rmi.fii_dii_today()
    assert out["fii_buy"] == 15806.22 and out["dii_buy"] == 14303.37 and out["dii_sell"] == 13491.04
    rmi._FII.update({"at": 0.0, "value": None})
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("net")))
    assert rmi.fii_dii_today() is None
    rmi._FII.update({"at": 0.0, "value": None})


def test_last_known_vix_prefers_live_then_history(tmp_path):
    h = tmp_path / "h.json"
    h.write_text(json.dumps({"vix": {"2026-12-15": [0, 0, 0, 14.2], "2026-12-16": [0, 0, 0, 14.9]}}))
    rmi._VIX.update({"value": None, "at": 0.0})
    assert rmi.last_known_vix(str(h))["value"] == 14.9
    rmi.remember_vix(16.3)
    assert rmi.last_known_vix(str(h)) == {"value": 16.3, "source": "LAST_LIVE"}
    rmi._VIX.update({"value": None, "at": 0.0})
    assert rmi.last_known_vix(str(tmp_path / "none.json")) is None


def test_market_data_has_no_random_numbers_in_its_snapshot_path():
    src = open(os.path.join("market_intelligence", "market_data_ai.py"), encoding="utf-8").read()
    body = src[src.index("def _fetch_live_data"):src.index("def _fetch_live_pcr")]
    for bad in ("random.uniform", "random.randint", "random.seed"):
        assert bad not in body
    assert "random.uniform" not in src[src.index("def _fetch_fii_dii"):]


def test_missing_index_is_marked_missing_with_a_neutral_move(monkeypatch):
    from market_intelligence import market_data_ai as m
    import data_feeds.yahoo_feed as yf
    monkeypatch.setattr(yf, "YahooFeed", lambda: NS(is_live=False))
    monkeypatch.setattr(rmi, "advance_ratio", lambda *a, **k: None)
    monkeypatch.setattr(rmi, "fii_dii_today", lambda: None)
    monkeypatch.setattr(rmi, "last_known_vix", lambda *a, **k: {"value": 14.9, "source": "HISTORY_x"})
    ai = m.MarketDataAI.__new__(m.MarketDataAI)
    ai.indices = ["NIFTY 50", "NIFTY 500"]
    ai._pcr_fresh_reads = ai._pcr_stale_reads = ai._pcr_expired_reads = ai._pcr_fallback_reads = 0
    monkeypatch.setattr(m.MarketDataAI, "_fetch_live_pcr", lambda self, r: 0.9)
    d = ai._fetch_live_data()
    assert d["breadth"] == 0.5 and d["breadth_source"] == "NEUTRAL_DEFAULT"
    assert d["vix"] == 14.9 and d["vix_source"] == "HISTORY_x" and d["fii_dii"] == {}
    assert all(v["source"] == "MISSING" and v["change_pct"] == 0.0 and v["volume"] == 0 for v in d["indices"].values())


def _idx(**moves):
    names = {"PSU": "NIFTY PSU BANK", "IT": "NIFTY IT", "PHARMA": "NIFTY PHARMA", "AUTO": "NIFTY AUTO",
             "FMCG": "NIFTY FMCG", "BANK": "NIFTY BANK", "METAL": "NIFTY METAL"}
    out = {}
    for k, name in names.items():
        if k in moves:
            src, chg = moves[k] if isinstance(moves[k], tuple) else ("LIVE", moves[k])
            out[name] = {"change_pct": chg, "volume": 5_000_000, "source": src}
    return out


def test_sector_ranking_uses_only_live_indices_and_the_days_move_not_volume():
    r = SectorRotationAI().analyse({"indices": _idx(PSU=("MISSING", 9.0), IT=1.2, PHARMA=-0.4, AUTO=0.3, FMCG=0.9, BANK=0.1)})
    assert r.data["leaders"] == ["IT", "FMCG", "Auto"]
    assert "PSU Banks" not in [f.sector_name for f in r.data["flows"]]


def test_too_few_live_sectors_gives_no_ranking():
    r = SectorRotationAI().analyse({"indices": _idx(IT=1.0, PHARMA=0.5)})
    assert r.data["leaders"] == [] and r.confidence == 0.0


def test_liquidity_reports_unknown_when_there_is_no_data():
    out = LiquidityAI().analyse({"fii_dii": {}})
    assert out.data["liquidity_bias"] == "UNKNOWN" and out.data["fii_net"] is None
    ok = LiquidityAI().analyse({"fii_dii": {"fii_buy": 5000, "fii_sell": 3000, "dii_buy": 4000, "dii_sell": 3500}})
    assert ok.data["liquidity_bias"] == "STRONG_INFLOW" and ok.data["fii_net"] == 2000
