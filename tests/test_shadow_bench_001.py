import json
import os
import sqlite3
import tempfile

import numpy as np

from shadow_bench import bench as B


def _db(n_dates=12, n_sym=150, edge=None):
    """Synthetic ohlcv_daily; `edge` maps symbol -> daily drift."""
    p = os.path.join(tempfile.mkdtemp(), "m.db")
    con = sqlite3.connect(p)
    con.execute("create table ohlcv_daily(symbol text, trade_date text, open real, close real, volume real)")
    rng = np.random.default_rng(0)
    for s in range(n_sym):
        sym = f"S{s}.NS"
        px = 100.0
        drift = (edge or {}).get(f"S{s}", 0.0)
        for d in range(n_dates):
            o = px
            px = px * (1 + drift + rng.normal(0, 0.002))
            con.execute("insert into ohlcv_daily values (?,?,?,?,?)", (sym, f"2026-11-{1 + d:02d}", o, px, 1e6))
    con.commit(); con.close()
    return p


def test_log_is_idempotent_and_never_raises():
    d = tempfile.mkdtemp()
    assert B.log_shadow("c", "S1.NS", "BUY", 100, trade_date="2026-11-01", out_dir=d) is True
    assert B.log_shadow("c", "S1", "BUY", 100, trade_date="2026-11-01", out_dir=d) is False
    assert B.log_shadow("c", "S1", "SHORT", 100, trade_date="2026-11-01", out_dir=d) is True
    assert B.log_shadow("c", "S1", "BUY", 1, trade_date="x", out_dir="\0bad") is False


def test_resolution_uses_next_open_to_close_after_hold_sessions_and_signs_by_direction():
    db, d = _db(n_dates=22, edge={"S1": 0.01, "S2": -0.01}), tempfile.mkdtemp()
    B.log_shadow("c", "S1", "BUY", 100, trade_date="2026-11-12", out_dir=d)
    B.log_shadow("c", "S2", "BUY", 100, trade_date="2026-11-12", out_dir=d)
    B.log_shadow("c", "S2", "SHORT", 100, trade_date="2026-11-12", out_dir=d)
    assert B.resolve("c", d, db)["resolved"] == 3
    rows = {(r["symbol"], r["direction"]): r for r in map(json.loads, open(os.path.join(d, "c.results.jsonl")))}
    assert rows[("S1", "BUY")]["excess_signed"] > 0.03          # rising name, long
    assert rows[("S2", "BUY")]["excess_signed"] < -0.03         # falling name, long
    assert rows[("S2", "SHORT")]["excess_signed"] > 0.03        # falling name, short pays
    assert B.resolve("c", d, db)["resolved"] == 0               # idempotent


def test_rows_without_an_exit_bar_stay_unresolved():
    db, d = _db(n_dates=4), tempfile.mkdtemp()
    B.log_shadow("c", "S1", "BUY", 100, trade_date="2026-11-02", out_dir=d)
    assert B.resolve("c", d, db)["resolved"] == 0


def test_summary_verdicts():
    d = tempfile.mkdtemp()
    assert B.summary("c", d)["verdict"] == "COLLECTING"
    rng = np.random.default_rng(1)

    def write(vals):
        with open(os.path.join(d, "c.results.jsonl"), "w") as f:
            for i, v in enumerate(vals):
                f.write(json.dumps({"date": f"2026-11-{1 + i // 3:02d}", "symbol": f"S{i}", "direction": "BUY", "excess_signed": v}) + "\n")
    write(list(0.02 + rng.normal(0, 0.005, 60)))
    assert B.summary("c", d)["verdict"] == "BEATS_UNIVERSE"
    write(list(-0.02 + rng.normal(0, 0.005, 60)))
    assert B.summary("c", d)["verdict"] == "UNDERPERFORMS"
    write(list(rng.normal(0, 0.02, 60)))
    assert B.summary("c", d)["verdict"] in ("NO_DIFFERENCE", "COLLECTING")


def test_run_daily_handles_missing_folder():
    assert B.run_daily(out_dir=os.path.join(tempfile.mkdtemp(), "none"))["status"] == "EMPTY"
