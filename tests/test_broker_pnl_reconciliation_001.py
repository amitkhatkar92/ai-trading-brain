from __future__ import annotations

import json
from datetime import date
from unittest.mock import MagicMock

from analysis import broker_pnl_reconciliation as R


def _t(sym, side, qty, price, time, oid="", sid=""):
    return {"symbol": sym, "side": side, "qty": qty, "price": price, "time": time, "order_id": oid, "security_id": sid}


class TestFifo:
    def test_long_round_trip_and_partial_close(self):
        out = R.fifo_realised([_t("A", "BUY", 10, 100, "2026-12-01T10:00:00"),
                               _t("A", "SELL", 4, 110, "2026-12-01T11:00:00"),
                               _t("A", "SELL", 6, 90, "2026-12-02T11:00:00")])
        assert [(r["qty"], r["pnl"], r["date"]) for r in out] == [(4, 40.0, "2026-12-01"), (6, -60.0, "2026-12-02")]

    def test_short_round_trip(self):
        out = R.fifo_realised([_t("A", "SELL", 5, 200, "2026-12-01T10:00:00"),
                               _t("A", "BUY", 5, 190, "2026-12-01T14:00:00")])
        assert out == [{"symbol": "A", "date": "2026-12-01", "qty": 5, "pnl": 50.0}]

    def test_sell_of_a_lot_bought_before_the_window_yields_no_row(self):
        assert R.fifo_realised([_t("A", "SELL", 3, 100, "2026-12-01T10:00:00")]) == []


class TestSymbolResolution:
    def test_company_name_is_replaced_via_the_journal_order_id(self, tmp_path):
        j = tmp_path / "j.jsonl"
        j.write_text(json.dumps({"event": "OPEN", "order_id": "O1", "broker_order_id": "O1", "symbol": "KEC"}) + "\n")
        trades = [dict(_t("KEC International", "SELL", 8, 294.85, "2026-12-01T10:02:58", "O1", "13260")),
                  dict(_t("KEC International", "BUY", 8, 294.4, "2026-12-01T14:03:49", "X9", "13260")),
                  dict(_t("Mystery Co", "BUY", 1, 10, "2026-12-01T10:00:00", "Z", "99999"))]
        out = R.resolve_symbols(trades, str(j))
        assert [t["symbol"] for t in out[:2]] == ["KEC", "KEC"]      # exit order id is unknown, security id is shared
        assert out[2].get("unresolved") is True


class TestCompare:
    def _j(self, oid, sym, day, pnl, direction="BUY"):
        return {"order_id": oid, "symbol": sym, "date": day, "qty": 1, "pnl": pnl, "reason": "X",
                "strategy": "S", "direction": direction}

    def test_close_without_an_opposite_fill_that_day_is_phantom(self):
        fills = [_t("A", "BUY", 1, 100, "2026-12-01T10:00:00")]          # no SELL ever
        res = R.compare([self._j("O1", "A", "2026-12-01", 5.0)], [], fills)
        assert [p["order_id"] for p in res["phantom_closes"]] == ["O1"]

    def test_short_close_needs_a_buy_fill(self):
        fills = [_t("A", "SELL", 1, 100, "2026-12-01T10:00:00"), _t("A", "BUY", 1, 99, "2026-12-01T14:00:00")]
        res = R.compare([self._j("O1", "A", "2026-12-01", 1.0, "SHORT")], [], fills)
        assert res["phantom_closes"] == []

    def test_day_gap_flagged_only_above_tolerance(self):
        res = R.compare([self._j("O1", "A", "2026-12-01", 100.0), self._j("O2", "B", "2026-12-02", 10.0)],
                        [{"symbol": "A", "date": "2026-12-01", "qty": 1, "pnl": 10.0},
                         {"symbol": "B", "date": "2026-12-02", "qty": 1, "pnl": 0.0}], [])
        assert [d["date"] for d in res["days_flagged"]] == ["2026-12-01"]


class TestDailyRun:
    def test_no_broker_and_errors_never_raise(self, tmp_path):
        assert R.run_daily_reconciliation(None, out_dir=str(tmp_path))["status"] == "NO_BROKER"
        b = MagicMock()
        b._dhan.get_trade_history.side_effect = RuntimeError("boom")
        assert R.run_daily_reconciliation(b, out_dir=str(tmp_path))["status"] == "ERROR"

    def test_today_is_excluded_and_new_phantoms_alert_once(self, tmp_path):
        journal = tmp_path / "j.jsonl"
        rows = [{"event": "OPEN", "order_id": "O1", "broker_order_id": "O1", "symbol": "A"},
                {"event": "CLOSE", "order_id": "O1", "symbol": "A", "direction": "BUY", "quantity": 1, "pnl": 5.0,
                 "timestamp": "2026-12-01T05:00:00+00:00", "reason": "X", "strategy": "S"},
                {"event": "CLOSE", "order_id": "O2", "symbol": "A", "direction": "BUY", "quantity": 1, "pnl": 9.0,
                 "timestamp": "2026-12-02T05:00:00+00:00", "reason": "X", "strategy": "S"}]
        journal.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        b = MagicMock()
        b._dhan.get_trade_history.side_effect = [
            {"data": [{"customSymbol": "Alpha", "securityId": "1", "orderId": "O1", "transactionType": "BUY",
                       "tradedQuantity": 1, "tradedPrice": 100, "exchangeTime": "2026-11-30T10:00:00"}]}, {"data": []}]
        out = tmp_path / "out"
        first = R.run_daily_reconciliation(b, today=date(2026, 12, 2), out_dir=str(out), journal_path=str(journal))
        assert first["status"] == "OK" and [p["order_id"] for p in first["new_phantoms"]] == ["O1"]   # O2 is today
        b._dhan.get_trade_history.side_effect = [
            {"data": [{"customSymbol": "Alpha", "securityId": "1", "orderId": "O1", "transactionType": "BUY",
                       "tradedQuantity": 1, "tradedPrice": 100, "exchangeTime": "2026-11-30T10:00:00"}]}, {"data": []}]
        second = R.run_daily_reconciliation(b, today=date(2026, 12, 3), out_dir=str(out), journal_path=str(journal))
        assert [p["order_id"] for p in second["new_phantoms"]] == ["O2"]      # O1 already reported
        assert R.get_latest_summary(str(out))["date"] == "2026-12-03"
