import json
import os
import tempfile

import numpy as np
import pandas as pd

from positional_research import momentum_book as M


def _panel(n_dates=300, n_sym=520, edge=0.0, seed=1):
    """Synthetic prices; `edge` adds a drift proportional to a persistent per-symbol quality."""
    rng = np.random.default_rng(seed)
    q = rng.normal(0, 1, n_sym)
    r = rng.normal(0, 0.01, (n_dates, n_sym)) + edge * q / 100
    C = pd.DataFrame(100 * np.cumprod(1 + r, axis=0),
                     index=[f"2025-{1 + i // 30:02d}-{1 + i % 30:02d}" for i in range(n_dates)],
                     columns=[f"S{i}" for i in range(n_sym)])
    V = pd.DataFrame(1000.0 * (1 + rng.random((n_dates, n_sym))), index=C.index, columns=C.columns)
    return C, V


def test_picks_use_only_data_up_to_the_formation_row():
    C, V = _panel()
    i = 270
    p1, _ = M.picks_at(C, V, i)
    C2 = C.copy()
    C2.iloc[i + 1:] *= 3.0
    p2, _ = M.picks_at(C2, V, i)
    assert p1 == p2 and len(p1) > 50


def test_real_momentum_is_resolved_with_positive_excess_and_noise_is_not():
    C, V = _panel(edge=0.6)
    p, u = M.picks_at(C, V, 260)
    res = M.resolve_record(C, {"date": C.index[260], "picks": p, "universe": u})
    assert res["status"] == "OK" and res["excess"] > 0
    # noise: average excess over many formation dates is near zero
    Cn, Vn = _panel(edge=0.0, seed=2)
    ex = []
    for i in range(252, 275):
        p, u = M.picks_at(Cn, Vn, i)
        ex.append(M.resolve_record(Cn, {"date": Cn.index[i], "picks": p, "universe": u})["excess"])
    assert abs(np.mean(ex)) < 0.01


def test_unresolved_until_exit_bar_exists_and_corporate_action_step_excluded():
    C, V = _panel(edge=0.3)
    p, u = M.picks_at(C, V, 290)
    assert M.resolve_record(C, {"date": C.index[290], "picks": p, "universe": u}) is None
    C2 = C.copy()
    bad = p[0]
    C2.iloc[280:, C2.columns.get_loc(bad)] *= 0.4          # unadjusted split-like step inside the window
    res = M.resolve_record(C2, {"date": C2.index[265], "picks": p, "universe": u})
    assert res["status"] in ("OK", "INSUFFICIENT") and (res["status"] == "INSUFFICIENT" or res["picks"] <= len(p) - 1)


def test_summary_verdicts_follow_the_preregistered_rule():
    d = tempfile.mkdtemp()
    path = os.path.join(d, "momentum_results.jsonl")

    def write(vals):
        with open(path, "w") as f:
            for i, v in enumerate(vals):
                f.write(json.dumps({"date": f"2027-{1 + i // 25:02d}-{1 + i % 25:02d}", "status": "OK", "entry_date": f"2027-{1 + i // 25:02d}-01", "excess": v}) + "\n")
    write([0.02] * 3)
    assert M.summary(d)["verdict"] == "COLLECTING"
    rng = np.random.default_rng(0)
    write(list(0.015 + rng.normal(0, 0.003, 70)))
    assert M.summary(d)["verdict"] == "PROMOTE_CANDIDATE"
    write(list(-0.01 + rng.normal(0, 0.003, 70)))
    assert M.summary(d)["verdict"] == "FAIL"
    write(list(0.004 + rng.normal(0, 0.002, 70)))
    assert M.summary(d)["verdict"] == "EXTEND_ONCE"


def test_run_daily_never_raises():
    assert M.run_daily(db_path="missing.db", out_dir=tempfile.mkdtemp())["status"] == "ERROR"


def test_pre_forward_dates_never_count_toward_the_verdict():
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "momentum_results.jsonl"), "w") as f:
        for i in range(80):
            f.write(json.dumps({"date": f"2026-11-{1 + i % 28:02d}", "status": "OK", "entry_date": "2026-11-30", "excess": 0.05}) + "\n")
    s = M.summary(d)
    assert s["resolved_dates"] == 0 and s["verdict"] == "COLLECTING"
