import importlib.util
import os

import numpy as np
import pandas as pd

_P = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "intraday_edge_research_001.py")
_spec = importlib.util.spec_from_file_location("intraday_edge_research_001", _P)
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)


def _panel(inject, n_dates=260, n_sym=120, seed=3):
    rng = np.random.default_rng(seed)
    dates = [f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(n_dates)]
    rows = []
    for d in dates:
        f = {c: rng.random(n_sym) for c in R.CONT}
        y = rng.normal(0, 0.01, n_sym)
        if inject:
            y = y + 0.006 * ((f["gap"] > 0.67) & (f["vwap_dist"] > 0.67))
        rows.append(pd.DataFrame({"date": d, "k": 12, "symbol": [f"S{i}" for i in range(n_sym)],
                                  **{"rk_" + c: f[c] for c in R.CONT}, **{c: f[c] for c in R.CONT},
                                  "orb_up": (rng.random(n_sym) > 0.8).astype(float),
                                  "orb_dn": (rng.random(n_sym) > 0.8).astype(float),
                                  "gap_filled": (rng.random(n_sym) > 0.5).astype(float),
                                  "y_1400": y, "y_1505": y}))
    df = pd.concat(rows, ignore_index=True)
    for t in ("y_1400", "y_1505"):
        df[t + "_x"] = df[t] - df.groupby(["date", "k"])[t].transform("mean")
    return df


def test_search_recovers_an_injected_rule_and_not_noise():
    real = R.search(_panel(True), "y_1505", 12)[2]
    assert any({"gap:high", "vwap_dist:high"} <= set(r["rule"].split(" & ")) for r in real)
    noise = _panel(False)
    assert R.search(noise, "y_1505", 12)[2] == []


def test_shuffled_labels_destroy_the_injected_rule():
    shuffled = R.search(_panel(True), "y_1505", 12, shuffle_seed=0)[2]
    assert shuffled == []


def test_tstat_handles_degenerate_input():
    assert np.isnan(R.tstat([1.0] * 5))
    assert np.isnan(R.tstat([]))
