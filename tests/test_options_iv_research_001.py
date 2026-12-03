import json
import math
import os
import sqlite3
import tempfile
from datetime import date, datetime

import pytest

from data_feeds.base_feed import OptionsChain, OptionsContract
from options_iv_research import logger as L


def _chain(spot=100.0, expiry="2027-01-10", ce=5.0, pe=4.0, iv=30.0, sym="XYZ"):
    def c(t, ltp):
        return OptionsContract(symbol=sym, expiry=expiry, strike=100.0, option_type=t, ltp=ltp, iv=iv, delta=0.5, gamma=0,
                               theta=0, vega=0, oi=1000.0, volume=10.0, bid=ltp - 0.1, ask=ltp + 0.1)
    return OptionsChain(underlying=sym, expiry=expiry, spot_price=spot, timestamp=datetime.now(),
                        contracts=[c("CE", ce), c("PE", pe)], pcr=0.9)


def test_snapshot_records_atm_straddle_and_implied_move():
    r = L.snapshot_from_chain(_chain(), "2026-12-15", {"rv20": 25.0, "atr_rank": 0.8})
    assert r["strike"] == 100.0 and r["dte"] == 26
    assert r["straddle_pct"] == pytest.approx(0.09)
    assert r["iv_move_pct"] == pytest.approx(0.30 * math.sqrt(26 / 365), abs=1e-5)
    assert r["iv_rv20"] == pytest.approx(30.0 / 25.0, abs=1e-3)
    assert r["ce_ask"] == pytest.approx(5.1)


@pytest.mark.parametrize("kw", [{"iv": 0.0}, {"ce": 0.0}, {"expiry": "2026-12-10"}])
def test_unusable_chains_are_skipped(kw):
    assert L.snapshot_from_chain(_chain(**kw), "2026-12-15", {}) is None


def test_resolution_math_long_straddle():
    rec = L.snapshot_from_chain(_chain(), "2026-12-15", {"rv20": 25.0, "atr_rank": 0.8})
    premium = 5.1 + 4.1
    up = L.resolve_snapshot(rec, 112.0)
    assert up["return_on_premium"] == pytest.approx((12.0 - premium - 0.01 * premium) / premium, abs=1e-3)
    flat = L.resolve_snapshot(rec, 100.0)
    assert flat["return_on_premium"] == pytest.approx(-1.01, abs=1e-3)       # whole premium plus charges
    down = L.resolve_snapshot(rec, 88.0)
    assert down["return_on_premium"] == pytest.approx(up["return_on_premium"], abs=1e-6)   # direction does not matter


def test_daily_snapshot_is_idempotent_and_never_raises():
    d = tempfile.mkdtemp()

    class Dhan:
        calls = 0

        def get_options_chain(self, sym, dte_target=25):
            Dhan.calls += 1
            if sym == "BAD":
                raise RuntimeError("api down")
            return _chain(sym=sym)

    r1 = L.run_daily_snapshot(Dhan(), "2026-12-15", d, db_path="missing.db", symbols=["A", "B", "BAD"], sleep=lambda s: None)
    assert r1["recorded"] == 2 and r1["no_chain"] == 1
    r2 = L.run_daily_snapshot(Dhan(), "2026-12-15", d, db_path="missing.db", symbols=["A", "B"], sleep=lambda s: None)
    assert r2["recorded"] == 0 and Dhan.calls == 3          # recorded symbols are skipped before any API call
    assert len(open(os.path.join(d, "iv_snapshots.jsonl")).read().splitlines()) == 2
    assert L.run_daily_snapshot(None, "2026-12-15", d, symbols=["A"], sleep=lambda s: None)["recorded"] == 0


def test_resolve_matured_uses_the_expiry_close_and_skips_open_expiries(monkeypatch):
    d = tempfile.mkdtemp()
    db = os.path.join(d, "m.db")
    con = sqlite3.connect(db)
    con.execute("create table ohlcv_daily(symbol text, trade_date text, close real)")
    con.execute("insert into ohlcv_daily values ('XYZ.NS','2026-01-10',110.0)")
    con.commit(); con.close()
    past = L.snapshot_from_chain(_chain(expiry="2026-01-10"), "2025-12-15", {"rv20": 25.0, "atr_rank": 0.8})
    future = dict(past, expiry="2999-01-01", date="2025-12-16")
    with open(os.path.join(d, "iv_snapshots.jsonl"), "w") as f:
        f.write(json.dumps(past) + "\n" + json.dumps(future) + "\n")
    assert L.resolve_matured(d, db)["resolved"] == 1
    assert L.resolve_matured(d, db)["resolved"] == 0
    row = json.loads(open(os.path.join(d, "iv_results.jsonl")).read().splitlines()[0])
    assert row["close_on_expiry"] == 110.0 and row["return_on_premium"] > 0


def _write_results(d, rows):
    with open(os.path.join(d, "iv_results.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def _res(i, ret, iv_rv=0.8, atr=0.9, dte=25):
    return {"date": f"2027-01-{1 + i % 20:02d}", "symbol": f"S{i}", "expiry": f"2027-0{2 + i % 6}-28", "dte": dte,
            "return_on_premium": ret, "realised_over_straddle": 1.0 + ret, "iv_rv20": iv_rv, "atr_rank": atr}


def test_verdicts_follow_the_preregistered_rules():
    d = tempfile.mkdtemp()
    assert L.summary(d)["verdict"] == "COLLECTING"
    import random
    rnd = random.Random(1)
    _write_results(d, [_res(i, 0.30 + rnd.gauss(0, 0.05)) for i in range(60)])
    s = L.summary(d)
    assert s["verdict"] == "PROMOTE_CANDIDATE" and s["h1_n"] == 60
    _write_results(d, [_res(i, -0.2 + rnd.gauss(0, 0.05), iv_rv=1.2) for i in range(130)])
    assert L.summary(d)["verdict"] == "FAIL"
    _write_results(d, [_res(i, 0.30, dte=5) for i in range(60)])           # outside the primary DTE window
    assert L.summary(d)["primary_resolved"] == 0


def test_primary_keeps_one_row_per_symbol_and_expiry():
    rows = [dict(_res(0, 0.1), date="2027-01-05"), dict(_res(0, 0.9), date="2027-01-06")]
    assert [r["return_on_premium"] for r in L._primary(rows)] == [0.1]


def test_price_context_handles_missing_data():
    assert L.price_context("NOPE", "2026-12-15", "missing.db")["rv20"] is None


def test_snapshot_job_is_scheduled_after_the_close():
    from pathlib import Path
    import config
    assert "16:00" < config.SCHEDULE["options_iv_snapshot"] < "17:00"
    orch = Path("orchestrator/master_orchestrator.py").read_text(encoding="utf-8")
    assert 'SCHEDULE["options_iv_snapshot"]' in orch and "_run_options_iv_snapshot" in orch
