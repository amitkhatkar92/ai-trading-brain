import json
import os
import tempfile
from datetime import date

import numpy as np

from research_governance import sleeves as S


def _rows(strategy, pnls, direction="BUY"):
    return [{"trading_date": f"2026-11-{1 + i % 28:02d}", "pnl": p, "strategy": strategy, "direction": direction}
            for i, p in enumerate(pnls)]


def test_sleeve_mapping():
    assert S.sleeve_of("KDA_AUTHORITY") == "kda_carry"
    assert S.sleeve_of("Selection_Engine", "SHORT") == "engine_short"
    assert S.sleeve_of("Selection_Engine", "BUY") == "engine_long"
    assert S.sleeve_of("Momentum_Positional") == "momentum"
    assert S.sleeve_of("ORPHAN_ADOPTED") is None          # housekeeping closes are not a strategy
    assert S.sleeve_of("Mean_Reversion") == "other"


def test_states_follow_the_rules():
    rng = np.random.default_rng(0)
    assert S.sleeve_state([10.0] * 5)["evidence_state"] == "PROBATION"            # too few trades
    assert S.sleeve_state(list(20 + rng.normal(0, 5, 50)))["evidence_state"] == "ACTIVE"
    assert S.sleeve_state(list(-20 + rng.normal(0, 5, 25)))["evidence_state"] == "PAUSED"
    noisy = list(rng.normal(0, 50, 50))
    assert S.sleeve_state(noisy)["evidence_state"] == "PROBATION"                 # no decisive evidence
    assert S.sleeve_state([])["n"] == 0


def test_a_recent_losing_streak_pauses_even_a_good_history():
    rng = np.random.default_rng(1)
    pnls = list(30 + rng.normal(0, 5, 60)) + list(-25 + rng.normal(0, 5, 20))
    assert S.sleeve_state(pnls)["evidence_state"] == "PAUSED"


def test_compute_groups_rows_and_lists_planned_sleeves():
    rows = _rows("KDA_AUTHORITY", [50, -20, 30]) + _rows("Selection_Engine", [5, -5], "SHORT") + _rows("ORPHAN_ADOPTED", [-999])
    res = S.compute(rows)
    assert res["kda_carry"]["n"] == 3 and res["kda_carry"]["net"] == 60 and res["engine_short"]["n"] == 2
    assert "momentum" in res and res["momentum"]["n"] == 0 and res["momentum"]["planned_budget_inr"] == 15000
    assert all(v["net"] != -999 for v in res.values())


def test_record_is_idempotent_and_never_raises():
    p = os.path.join(tempfile.mkdtemp(), "s.jsonl")
    assert S.record_daily(date(2026, 12, 4), path=p, rows=_rows("KDA_AUTHORITY", [1, 2]))["status"] == "OK"
    assert S.record_daily(date(2026, 12, 4), path=p, rows=[])["status"] == "ALREADY_RECORDED"
    assert len(open(p).read().splitlines()) == 1
    assert S.record_daily(date(2026, 12, 5), path=os.path.join(p, "x", "\0bad"), rows=[])["status"] == "ERROR"
