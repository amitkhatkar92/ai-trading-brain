import json
import os
import sqlite3
import tempfile
import random

import numpy as np
import pytest

from opportunity_engine import score_v2 as s2
from research_governance import evidence_policy as ep
from shadow_bench import bench as B


def _series(n=300, step=0.001):
    return [100 * (1 + step) ** i for i in range(n)]


# ── step 2: score v2 ────────────────────────────────────────────────────────

def test_momentum_is_return_from_250_to_20_sessions_ago():
    c = _series(300, 0.001)
    m = s2.momentum_12_1(c)
    assert m == pytest.approx(c[-21] / c[-251] - 1)
    assert s2.momentum_12_1(c[:200]) is None                         # short history


def test_momentum_ignores_split_like_steps_in_the_window():
    c = _series(300, 0.001)
    c[150:] = [x * 0.4 for x in c[150:]]                            # 60% one-day drop = split/demerger
    assert s2.momentum_12_1(c) is None


def test_proximity_is_one_at_an_extreme_and_zero_mid_range():
    assert s2.proximity(110, 110, 90) == pytest.approx(1.0)
    assert s2.proximity(100, 110, 90) == pytest.approx(0.0)


def _rows(n=60):
    rnd = random.Random(3)
    out = []
    for i in range(n):
        out.append({"symbol": f"S{i}", "score": 0.70 + rnd.random() * 0.2, "mom_12_1": i / 100.0, "proximity": 0.5})
    return out


def test_v2_orders_by_momentum_and_maps_into_floor_to_one(monkeypatch):
    monkeypatch.setattr(s2, "enabled", lambda *a, **k: True)
    rows = _rows()
    s2.apply_to_candidates(rows, 0.55)
    assert all(0.55 <= r["score"] <= 1.0 for r in rows)
    top = max(rows, key=lambda r: r["score"])
    bottom = min(rows, key=lambda r: r["score"])
    assert top["symbol"] == "S59" and bottom["symbol"] == "S0"
    assert rows[0]["score_v1"] != rows[0]["score"] and rows[0]["mom_pct"] == 0.0


def test_candidates_below_the_legacy_floor_stay_below_it(monkeypatch):
    monkeypatch.setattr(s2, "enabled", lambda *a, **k: True)
    rows = _rows()
    rows[5]["score"] = 0.40
    s2.apply_to_candidates(rows, 0.55)
    assert rows[5]["score"] == 0.40                                 # still dropped by the unchanged floor


def test_disabled_keeps_legacy_score_but_records_v2(monkeypatch):
    monkeypatch.setattr(s2, "enabled", lambda *a, **k: False)
    rows = _rows(); before = [r["score"] for r in rows]
    s2.apply_to_candidates(rows, 0.55)
    assert [r["score"] for r in rows] == before and "score_v2" in rows[0]


def test_failure_never_mutates_or_raises(monkeypatch):
    monkeypatch.setattr(s2, "enabled", lambda *a, **k: True)
    rows = _rows(); rows[3]["proximity"] = "bad"
    before = [dict(r) for r in rows]
    assert s2.apply_to_candidates(rows, 0.55) == 0
    assert rows == before


def test_missing_momentum_is_neutral(monkeypatch):
    monkeypatch.setattr(s2, "enabled", lambda *a, **k: True)
    rows = _rows(); rows[0]["mom_12_1"] = None
    s2.apply_to_candidates(rows, 0.55)
    assert rows[0]["mom_pct"] is None and rows[0]["score_v2"] == pytest.approx(0.6 * 0.5 + 0.4 * 0.5)


def _results(d, comp, by_date):
    with open(os.path.join(d, f"{comp}.results.jsonl"), "w") as f:
        for date, v in by_date.items():
            f.write(json.dumps({"date": date, "symbol": "X", "direction": "BUY", "excess_signed": v}) + "\n")


def _dates(n):
    return [f"2027-01-{i + 1:02d}" for i in range(n)]


def test_auto_fallback_only_when_v2_is_clearly_worse(monkeypatch, tmp_path):
    import config
    monkeypatch.setattr(config, "ENABLE_SCORE_V2", True, raising=False)
    rnd = random.Random(1)
    ds = _dates(25)
    _results(str(tmp_path), s2.OLD_COMPONENT, {d: 0.004 + rnd.gauss(0, 0.001) for d in ds})
    _results(str(tmp_path), s2.NEW_COMPONENT, {d: -0.004 + rnd.gauss(0, 0.001) for d in ds})
    assert s2.bench_verdict(str(tmp_path))["verdict"] == ep.BAD
    s2._CACHE["at"] = 0.0
    assert s2.enabled(str(tmp_path)) is False
    # noisy, not clearly different: stays on
    _results(str(tmp_path), s2.NEW_COMPONENT, {d: 0.004 + rnd.gauss(-0.0003, 0.02) for d in ds})
    assert s2.bench_verdict(str(tmp_path))["verdict"] == ep.UNDECIDED
    s2._CACHE["at"] = 0.0
    assert s2.enabled(str(tmp_path)) is True
    s2._CACHE["at"] = 0.0


def test_too_few_dates_is_undecided_and_stays_on(monkeypatch, tmp_path):
    import config
    monkeypatch.setattr(config, "ENABLE_SCORE_V2", True, raising=False)
    ds = _dates(6)
    _results(str(tmp_path), s2.OLD_COMPONENT, {d: 0.01 for d in ds})
    _results(str(tmp_path), s2.NEW_COMPONENT, {d: -0.01 for d in ds})
    assert s2.bench_verdict(str(tmp_path))["verdict"] == ep.UNDECIDED
    s2._CACHE["at"] = 0.0
    assert s2.enabled(str(tmp_path)) is True


def test_config_switch_turns_it_off(monkeypatch):
    import config
    monkeypatch.setattr(config, "ENABLE_SCORE_V2", False, raising=False)
    s2._CACHE["at"] = 0.0
    assert s2.enabled() is False


def test_scanner_wires_v2_before_the_concentration_penalty():
    src = open(os.path.join("opportunity_engine", "market_scanner.py"), encoding="utf-8").read()
    assert src.index("_apply_v2(processed, MIN_PREPARED_SCORE)") < src.index("# ── Apply concentration penalties")
    assert '"mom_12_1":' in src and '"proximity":' in src and '"conviction_decay": conviction_decay' in src


# ── step 1/5: bench horizons and rank logging ───────────────────────────────

def _db(n_dates=40, n_sym=150, edge=None):
    p = os.path.join(tempfile.mkdtemp(), "m.db")
    con = sqlite3.connect(p)
    con.execute("create table ohlcv_daily(symbol text, trade_date text, open real, close real, volume real)")
    rng = np.random.default_rng(0)
    for s in range(n_sym):
        px, drift = 100.0, (edge or {}).get(f"S{s}", 0.0)
        for d in range(n_dates):
            o = px; px = px * (1 + drift + rng.normal(0, 0.002))
            con.execute("insert into ohlcv_daily values (?,?,?,?,?)", (f"S{s}.NS", f"2026-11-{1 + d:02d}" if d < 30 else f"2026-12-{d - 29:02d}", o, px, 1e6))
    con.commit(); con.close()
    return p


def test_bench_scores_a_component_at_20_sessions_in_its_own_file():
    db, d = _db(edge={"S1": 0.01}), tempfile.mkdtemp()
    B.log_shadow("rank_v2_top20", "S1", "BUY", 100, trade_date="2026-11-12", out_dir=d)
    assert B.resolve("rank_v2_top20", d, db, hold=20)["resolved"] == 1
    assert os.path.exists(os.path.join(d, "rank_v2_top20.h20.results.jsonl"))
    assert not os.path.exists(os.path.join(d, "rank_v2_top20.results.jsonl"))       # the 5-session file is untouched
    row = json.loads(open(os.path.join(d, "rank_v2_top20.h20.results.jsonl")).read())
    assert row["excess_signed"] > 0.1
    assert B.summary("rank_v2_top20", d, 20)["hold"] == 20


def test_run_daily_adds_20_session_scoring_for_selection_components_only():
    db, d = _db(edge={"S1": 0.01}), tempfile.mkdtemp()
    B.log_shadow("rank_v2_top20", "S1", "BUY", 100, trade_date="2026-11-12", out_dir=d)
    B.log_shadow("approved_not_placed", "S1", "BUY", 100, trade_date="2026-11-12", out_dir=d)
    res = B.run_daily(d, db)["components"]
    assert "rank_v2_top20@20d" in res and "approved_not_placed@20d" not in res


def test_rank_today_and_logging_on_a_synthetic_universe(tmp_path):
    from shadow_bench import candidate_rank_bench as cb
    p = os.path.join(str(tmp_path), "m.db")
    con = sqlite3.connect(p)
    con.execute("create table ohlcv_daily(symbol text, trade_date text, open real, high real, low real, close real, volume real)")
    rng = np.random.default_rng(2)
    import datetime as dt
    start = dt.date.today() - dt.timedelta(days=420)
    days = []
    d0 = start
    while d0 <= dt.date.today() - dt.timedelta(days=1):
        if d0.weekday() < 5:
            days.append(d0.isoformat())
        d0 += dt.timedelta(days=1)
    days = days[-280:]
    for s in range(130):
        px = 100.0; drift = (s - 65) / 20000.0
        for d in days:
            o = px; px *= 1 + drift + rng.normal(0, 0.012)
            con.execute("insert into ohlcv_daily values (?,?,?,?,?,?,?)", (f"S{s}.NS", d, o, max(o, px) * 1.004, min(o, px) * 0.996, px, 3e7))
    con.commit(); con.close()
    r = cb.rank_today(p)
    assert r and len(r["rows"]) >= 100 and r["asof"] == days[-1]
    assert all(x["v2"] >= 0 for x in r["rows"]) and any(x["mom_pct"] is not None for x in r["rows"])
    out = tmp_path / "bench"
    import shadow_bench.bench as bench
    monkey = bench.OUT_DIR
    bench.OUT_DIR = str(out)
    try:
        res = cb.log_rankings(p)
    finally:
        bench.OUT_DIR = monkey
    assert res["status"] == "OK" or res["status"] == "NO_DATA"


def test_rank_bench_never_raises_without_data(tmp_path):
    from shadow_bench import candidate_rank_bench as cb
    assert cb.rank_today(str(tmp_path / "none.db")) is None
    assert isinstance(cb.run_daily(str(tmp_path / "none.db")), dict)


# ── step 3: sleeve capacity switch ──────────────────────────────────────────

def test_sleeve_capacity_defaults_unchanged_and_scales_its_risk_cap():
    import importlib
    from positional_research import momentum_sleeve as ms
    assert ms.MAX_NAMES == 2 and ms.RISK_CAP_INR == 1200
    os.environ["MOMENTUM_MAX_NAMES"] = "4"
    try:
        importlib.reload(ms)
        assert ms.MAX_NAMES == 4 and ms.RISK_CAP_INR == 2400
    finally:
        os.environ.pop("MOMENTUM_MAX_NAMES", None)
        importlib.reload(ms)
    assert ms.MAX_NAMES == 2


def test_evidence_report_includes_the_selection_results():
    rep = ep.evidence_report()
    assert "score_v2" in rep and "selection_bench" in rep
    assert "rank_v2_top20@20d" in rep["selection_bench"]
