"""Evaluators judge trades on broker fills and billed charges, not on the journal's quoted prices."""
from __future__ import annotations

import datetime as dt
import json
from unittest.mock import patch

import analysis.broker_pnl_reconciliation as recon
from data_integrity.nse_holiday_sync import needs_sync
from research_governance import decision_quality as dq
from research_governance import scorecard


def _fill(oid, side, price, when, qty=10, product="CNC", charge=4.0):
    return {"orderId": oid, "transactionType": side, "tradedQuantity": qty, "tradedPrice": price,
            "exchangeTime": when, "securityId": "7", "customSymbol": "Alpha Ltd", "productType": product,
            "stt": charge, "brokerageCharges": 0}


class Broker:
    def __init__(self, fills):
        self.fills, self._dhan = fills, self

    def get_trade_history(self, start, end, page):
        return {"data": self.fills if page == 0 else []}


def _journal(path, rows):
    base = {"symbol": "AAA", "direction": "BUY", "quantity": 10, "strategy": "KDA_AUTHORITY", "entry_price": 101.0}
    path.write_text("\n".join(json.dumps({**base, **r}) for r in rows), encoding="utf-8")
    return str(path)


def _run(tmp_path, fills, rows, today=dt.date(2026, 12, 20)):
    journal = _journal(tmp_path / "j.jsonl", rows)
    result = recon.run_daily_reconciliation(Broker(fills), today, str(tmp_path / "out"), journal)
    return result, recon.load_trade_truth(str(tmp_path / "out" / "trade_truth.json")), journal


CLOSE = {"event": "CLOSE", "order_id": "B1", "timestamp": "2026-12-15T05:00:00+00:00", "exit_price": 90.0,
         "pnl": -150.0, "reason": "STOP_HIT"}


def test_truth_uses_fills_charges_and_the_depository_fee(tmp_path):
    fills = [_fill("B1", "BUY", 100.0, "2026-12-10 10:00:00"), _fill("S1", "SELL", 105.0, "2026-12-15 10:30:10")]
    result, truth, journal = _run(tmp_path, fills, [CLOSE])
    assert truth["B1"]["gross"] == 50.0
    assert truth["B1"]["net"] == round(50.0 - 8.0 - recon.DP_CHARGE_INR, 2)
    assert [g["order_id"] for g in result["trade_gaps"]] == ["B1"]          # journal said -150
    with patch.object(recon, "TRUTH_PATH", str(tmp_path / "out" / "trade_truth.json")):
        assert scorecard._journal_rows(journal)[0]["pnl"] == truth["B1"]["net"]
        assert round(dq.load_decisions(journal)[0]["return_pct"], 2) == 5.0
    assert scorecard._journal_rows(journal)[0]["pnl_source"] == "JOURNAL"   # no truth file: journal as before


def test_exit_order_id_wins_over_the_nearest_fill_and_each_fill_is_used_once(tmp_path):
    fills = [_fill("B1", "BUY", 100.0, "2026-12-10 10:00:00"), _fill("B2", "BUY", 100.0, "2026-12-11 10:00:00"),
             _fill("S1", "SELL", 95.0, "2026-12-15 10:30:00"), _fill("S2", "SELL", 110.0, "2026-12-15 10:30:05")]
    rows = [{**CLOSE, "exit_order_id": "S2"}, {**CLOSE, "order_id": "B2"}]
    _, truth, _ = _run(tmp_path, fills, rows)
    assert truth["B1"]["exit"] == 110.0 and truth["B2"]["exit"] == 95.0


def test_intraday_short_pays_no_depository_fee_and_profits_when_price_falls(tmp_path):
    fills = [_fill("B1", "SELL", 100.0, "2026-12-15 10:05:00", product="INTRADAY"),
             _fill("S1", "BUY", 98.0, "2026-12-15 10:29:00", product="INTRADAY")]
    _, truth, _ = _run(tmp_path, fills, [{**CLOSE, "direction": "SHORT"}])
    assert truth["B1"]["net"] == 20.0 - 8.0


def test_unmatched_or_partial_exits_are_left_out_and_old_truth_is_kept(tmp_path):
    fills = [_fill("B1", "BUY", 100.0, "2026-12-10 10:00:00"), _fill("S1", "SELL", 95.0, "2026-12-15 10:30:00", qty=4)]
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "trade_truth.json").write_text(json.dumps({"OLD": {"exit_date": "2026-10-01", "net": 1}}))
    _, truth, _ = _run(tmp_path, fills, [CLOSE])
    assert set(truth) == {"OLD"}


def test_an_uncovered_current_year_is_still_fetched_in_january():
    assert needs_sync(dt.date(2027, 1, 1), {2026})
    assert not needs_sync(dt.date(2027, 1, 1), {2026, 2027})
    assert needs_sync(dt.date(2027, 10, 1), {2027})


def test_republic_day_2027_is_a_holiday():
    import config
    assert config.is_nse_holiday(dt.date(2027, 1, 26)) and not config.is_nse_holiday(dt.date(2027, 1, 4))
