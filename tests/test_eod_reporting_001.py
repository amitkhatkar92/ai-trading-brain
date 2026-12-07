"""DTA-EOD-REPORTING-001: three EOD defects found on 2026-12-07 (live mode)."""
from __future__ import annotations

import json
from pathlib import Path

from learning_system import daily_self_evaluation as dse
from learning_system import eod_retrospective as retro


def _journal(tmp_path, rows):
    d = tmp_path / "live"
    d.mkdir()
    (d / "live_orders.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _retro(tmp_path, monkeypatch, today="2026-12-07"):
    monkeypatch.setattr(retro, "_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(retro, "_TRADES_CSV", str(tmp_path / "none.csv"))
    r = retro.EODRetrospective.__new__(retro.EODRetrospective)
    r._today = today
    return r


def test_retrospective_sees_todays_live_journal_trades(tmp_path, monkeypatch):
    base = {"symbol": "ITC", "direction": "BUY", "quantity": 22, "entry_price": 302.0, "strategy": "KDA_AUTHORITY"}
    _journal(tmp_path, [
        dict(base, event="OPEN", order_id="A", fill_status="PENDING", timestamp="2026-12-07T04:21:00+00:00"),
        dict(base, event="OPEN", order_id="A", fill_status="FILLED", timestamp="2026-12-07T04:21:20+00:00"),
        dict(base, event="OPEN", order_id="B", fill_status="FILLED", symbol="HCLTECH", timestamp="2026-12-07T04:21:22+00:00"),
        dict(base, event="CLOSE", order_id="C", symbol="X", pnl=-5.0, reason="STOP_HIT", timestamp="2026-12-07T06:00:00+00:00"),
        dict(base, event="OPEN", order_id="OLD", fill_status="FILLED", timestamp="2026-12-04T04:21:00+00:00"),   # other day
        dict(base, event="OPEN", order_id="R", fill_status="REJECTED", timestamp="2026-12-07T04:30:00+00:00"),   # never a position
    ])
    rows = _retro(tmp_path, monkeypatch)._read_trades()
    assert {r["order_id"] for r in rows} == {"A", "B", "C"}
    assert all(r["timestamp"].startswith("2026-12-07") for r in rows)
    assert next(r for r in rows if r["order_id"] == "C")["pnl"] == -5.0


def test_ist_date_boundary_uses_local_trading_day(tmp_path, monkeypatch):
    # 19:00 UTC on the 6th is 00:30 IST on the 7th
    _journal(tmp_path, [{"event": "OPEN", "order_id": "N", "symbol": "S", "fill_status": "FILLED", "strategy": "x",
                         "timestamp": "2026-12-06T19:00:00+00:00"}])
    assert [r["order_id"] for r in _retro(tmp_path, monkeypatch)._read_trades()] == ["N"]


def test_missing_journal_still_returns_csv_rows_only(tmp_path, monkeypatch):
    assert _retro(tmp_path, monkeypatch)._read_trades() == []


def test_zero_trade_result_is_serialisable_and_not_written_to_history(tmp_path, monkeypatch):
    res = dse.SelfEvalResult(date="2026-12-07", learning_notes=["none"])
    assert res.to_dict()["strategy_mutation_blocked"] is False            # used to raise AttributeError
    hist = tmp_path / "h.json"
    monkeypatch.setattr(dse, "_HISTORY_PATH", str(hist))
    monkeypatch.setattr(dse, "_DATA_DIR", str(tmp_path))
    ev = dse.DailyAISelfEvaluator.__new__(dse.DailyAISelfEvaluator)
    ev._append_history(res)
    assert not hist.exists()                                              # a 0.0 'nothing to evaluate' must not drag the 7-day average
    res.total_trades = 2
    ev._append_history(res)
    assert json.loads(hist.read_text(encoding="utf-8"))[0]["total_trades"] == 2


def test_validation_engine_is_fed_the_full_journal_not_only_todays_new_trades():
    src = Path("orchestrator/master_orchestrator.py").read_text(encoding="utf-8")
    block = src[src.index("Layer 12: Strategy Validation"):]
    block = block[:block.index("_total_official = sum(")]
    assert "_journal_rows()" in block and "sleeves as _val_sl" in block and "all_pnls = _journal_pnls" in block
