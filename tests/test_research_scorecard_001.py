import json
import os
import tempfile
from datetime import date

from research_governance import scorecard as S


def _rows():
    return [{"trading_date": "2026-11-20", "pnl": 10, "gross_pnl": 12, "result_r": 0.5},
            {"trading_date": "2026-11-25", "pnl": -20, "gross_pnl": -18, "result_r": -1.0},
            {"trading_date": "2026-10-10", "pnl": 5, "gross_pnl": None, "result_r": None},
            {"trading_date": "2026-09-01", "pnl": 99}]


def test_trading_windows_split_last_and_previous_30_days():
    t = S.trading_scorecard(date(2026, 12, 2), rows=_rows())
    assert t["last_30d"]["trades"] == 2 and t["last_30d"]["net_pnl"] == -10
    assert t["last_30d"]["win_rate"] == 0.5 and t["last_30d"]["mean_r"] == -0.25
    assert t["previous_30d"]["trades"] == 1 and t["previous_30d"]["gross_pnl"] is None


def test_agent_scorecard_counts_and_shuffle_adjusted_discoveries():
    tmp = tempfile.mkdtemp()
    p = os.path.join(tmp, "study_20261203_1000.json")
    json.dump({"search": {"real_validated": 5, "shuffled_validated": [1, 2, 0]}}, open(p, "w"))
    a = S.agent_scorecard(date(2026, 12, 2), study_glob=os.path.join(tmp, "study_*.json"))
    assert a["experiments"] >= 10 and a["decided"] + a["waiting"] == a["experiments"]
    assert a["intraday_rules_validated_minus_shuffled"] == 3 and a["record_problems"] == 0


def test_record_is_idempotent_per_day_and_never_raises():
    path = os.path.join(tempfile.mkdtemp(), "sc.jsonl")
    assert S.record_scorecard(date(2026, 12, 2), path=path)["status"] == "OK"
    assert S.record_scorecard(date(2026, 12, 2), path=path)["status"] == "ALREADY_RECORDED"
    assert len(open(path).read().strip().splitlines()) == 1
    assert S.record_scorecard(date(2026, 12, 3), path=path, registry_path="missing.json")["status"] == "ERROR"


def test_journal_close_rows_include_carry_expiry_and_skip_duplicates(tmp_path):
    j = tmp_path / "live_orders.jsonl"
    rows = [
        {"event": "OPEN", "timestamp": "2026-11-20T04:00:00+00:00", "order_id": "A", "symbol": "X"},
        {"event": "CLOSE", "timestamp": "2026-11-25T04:00:00+00:00", "order_id": "A", "symbol": "X", "pnl": 120.0,
         "reason": "SESSION_EXPIRED", "strategy": "KDA_AUTHORITY"},
        {"event": "CLOSE", "timestamp": "2026-11-26T04:00:00+00:00", "order_id": "B", "symbol": "Y", "pnl": -60.0,
         "reason": "EARLY_LOSS", "strategy": "KDA_AUTHORITY"},
        {"event": "CLOSE", "timestamp": "2026-11-26T04:00:00+00:00", "order_id": "B", "symbol": "Y", "pnl": -60.0,
         "reason": "EARLY_LOSS", "strategy": "KDA_AUTHORITY"},
        {"event": "CLOSE", "timestamp": "2026-11-27T04:00:00+00:00", "order_id": "C", "symbol": "Z", "pnl": None},
    ]
    j.write_text("\n".join(json.dumps(r) for r in rows))
    got = S._journal_rows(str(j))
    assert [r["pnl"] for r in got] == [120.0, -60.0]
    t = S.trading_scorecard(date(2026, 12, 2), rows=got)
    assert t["last_30d"]["trades"] == 2 and t["last_30d"]["net_pnl"] == 60.0
    assert t["last_30d"]["by_exit_reason"]["SESSION_EXPIRED"] == {"n": 1, "net": 120.0, "wins": 1}
    assert S._journal_rows(str(tmp_path / "missing.jsonl")) == []
