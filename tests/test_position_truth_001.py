"""Broker and system must agree about what is held (2027-01-01 rectification).

CUPID (2026-12-22): the broker's stop order sold the shares, the software stop then sent a second
SELL that was rejected, the position left the monitor although "will retry" was logged, its loss was
never learned, and it stayed "open" for ten days. Separately, closed trades never left the portfolio
book, so the exposure guard rejected about 60 approved entries.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from execution_engine import order_manager as om_mod
from execution_engine.order_manager import OrderManager, OrderRecord
from models.portfolio import Position
from trade_monitoring.trade_monitor import TradeMonitor


class Broker:
    """Minimal live broker: order statuses by id, holdings, positions and trade history."""

    def __init__(self, fills=None, held=0, net=0, history=()):
        self.fills, self.held, self.net, self.history = fills or {}, held, net, list(history)
        self.orders, self._dhan = [], self

    def get_fill_details(self, oid):
        return self.fills.get(oid, {"status": "API_ERROR"})

    def get_order_status(self, oid):
        return {"status": "TRADED" if self.fills.get(oid, {}).get("status") == "FILLED" else "CANCELLED"}

    def place_order(self, **kw):
        self.orders.append(kw)
        return "EXIT-1"

    def cancel_order(self, oid):
        return True

    def get_positions(self):
        rows = [{"tradingSymbol": "CUPID", "securityId": "18520", "netQty": self.net, "positionType": "CLOSED"}]
        return {"status": "success", "data": rows}

    def get_portfolio(self):
        rows = [{"tradingSymbol": "CUPID", "securityId": "18520", "totalQty": self.held}] if self.held else []
        return {"status": "success", "data": rows}

    def get_trade_history(self, start, end, page):
        return {"data": self.history if page == 0 else []}


@pytest.fixture
def make(tmp_path):
    import config as cfg

    def build(broker):
        with (patch.object(cfg, "PAPER_TRADING", False),
              patch.dict(os.environ, {"LIVE_TRADING_AUTHORIZED": "true"}),
              patch.object(OrderManager, "_load_broker", return_value=broker),
              patch.object(OrderManager, "_restore_from_live_journal", return_value=None),
              patch.object(OrderManager, "reconcile_startup_fills", return_value=0),
              patch.object(OrderManager, "_reconcile_sim_paper_artifacts", return_value=None)):
            om = OrderManager()
        om._broker_security_id = lambda s: "18520"
        return om

    with (patch.object(om_mod, "LIVE_ORDER_LOG", str(tmp_path / "live.jsonl")),
          patch.object(om_mod, "PAPER_TRADE_LOG", str(tmp_path / "paper.csv")),
          patch("learning_system.eod_trade_dedup._STATE_PATH", str(tmp_path / "dedup.json")),
          patch("data_feeds.dhan_feed.DHAN_SECURITY_MAP", {"CUPID": {"security_id": "18520", "segment": "NSE_EQ"}})):
        yield build


def add(om, oid="O1", symbol="CUPID", direction="BUY", qty=9, entry=452.0, stop=397.76, days=0, **kw):
    placed = datetime.now() - timedelta(days=days)
    rec = OrderRecord(order_id=oid, symbol=symbol, direction=direction, quantity=qty, entry_price=entry,
                      actual_fill_price=entry, stop_loss=stop, target=700.0, strategy="Momentum_Positional",
                      status="open", fill_status="FILLED", placed_at=placed, initial_stop_loss=stop,
                      product_type=kw.pop("product_type", "CNC"), **kw)
    om._orders[oid] = rec
    pos = om._portfolio.positions.get(symbol)
    om._portfolio.positions[symbol] = Position(
        symbol=symbol, quantity=qty + (pos.quantity if pos else 0), avg_entry_price=entry, ltp=entry)
    return rec


def journal(tmp_path):
    with open(tmp_path / "live.jsonl", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


STOP_FILLED = {"SL1": {"status": "FILLED", "actual_fill_price": 397.65, "filled_quantity": 9}}


def test_broker_stop_fill_is_booked_at_its_price_without_an_order(make, tmp_path):
    broker = Broker(fills=STOP_FILLED, held=9, net=-9)
    om = make(broker)
    rec = add(om, sl_order_id="SL1", days=14, sl_placed_date=datetime.now().date().isoformat())
    assert om.book_broker_stop_fills() == ["O1"]
    assert broker.orders == []
    assert rec.status == "closed" and rec.close_reason == "STOP_HIT"
    row = journal(tmp_path)[-1]
    assert row["event"] == "CLOSE" and row["exit_price"] == 397.65
    assert row["pnl"] < (397.65 - 452.0) * 9           # net of costs


def test_software_exit_defers_to_a_stop_that_already_filled(make):
    broker = Broker(fills=STOP_FILLED, held=9, net=-9)
    om = make(broker)
    rec = add(om, sl_order_id="SL1")
    assert om.close_position("O1", 396.75, reason="EARLY_LOSS")
    assert broker.orders == [] and rec.close_reason == "STOP_HIT"


@pytest.mark.parametrize("fill", [
    {"status": "PENDING"}, {"status": "FILLED", "actual_fill_price": 397.65, "filled_quantity": 3}, None, "x"])
def test_unfilled_or_partial_stop_changes_nothing(make, fill):
    om = make(Broker(fills={"SL1": fill}))
    rec = add(om, sl_order_id="SL1")
    assert om.book_broker_stop_fills() == [] and rec.status == "open"


def test_exit_is_booked_at_the_executed_price(make, tmp_path):
    broker = Broker(fills={"EXIT-1": {"status": "FILLED", "actual_fill_price": 449.5, "filled_quantity": 9}}, held=9)
    om = make(broker)
    add(om)
    assert om.close_position("O1", 300.0, reason="STOP_HIT")       # a bad quote must not become the P&L
    assert journal(tmp_path)[-1]["exit_price"] == 449.5


def test_closed_trade_leaves_the_portfolio_book(make):
    om = make(Broker(held=9, fills={"EXIT-1": {"status": "FILLED", "actual_fill_price": 450.0}}))
    add(om)
    add(om, oid="O2", qty=4, entry=440.0)
    om.close_position("O1", 450.0)
    assert om._portfolio.positions["CUPID"].quantity == 4
    assert om._portfolio.positions["CUPID"].avg_entry_price == 440.0
    om.close_position("O2", 450.0)
    assert "CUPID" not in om._portfolio.positions


def history(side="SELL", qty=9, price=397.65, when=None):
    return {"securityId": "18520", "customSymbol": "Cupid", "transactionType": side, "tradedQuantity": qty,
            "tradedPrice": price, "exchangeTime": (when or datetime.now() - timedelta(days=10)).isoformat()[:19],
            "orderId": "X1"}


def test_position_missing_at_the_broker_is_closed_from_trade_history(make, tmp_path):
    from learning_system import eod_trade_dedup as dedup
    broker = Broker(history=[history()])
    om = make(broker)
    guardian = MagicMock()
    om._risk_guardian = guardian
    rec = add(om, days=24)
    dedup.mark_processed([rec])                                    # wrongly learned earlier with P&L 0
    t0 = datetime.now()
    assert om.resolve_missing_positions(t0) == []                  # first sighting only
    assert om.resolve_missing_positions(t0 + timedelta(minutes=16)) == []
    assert om.resolve_missing_positions(t0 + timedelta(minutes=32)) == ["O1"]
    assert broker.orders == [] and rec.close_reason == "STOP_HIT"
    assert rec.closed_at.date() == (datetime.now() - timedelta(days=10)).date()
    guardian.record_trade_result.assert_not_called()               # an old loss is not today's loss
    assert dedup.filter_unprocessed([rec]) == [rec]                # the real outcome can be learned now


def test_exit_is_found_before_the_instrument_list_has_loaded(make):
    entry = {**history(side="BUY", price=452.5, when=datetime.now() - timedelta(days=24)), "orderId": "O1"}
    om = make(Broker(history=[entry, history()]))
    om._broker_security_id = lambda s: None
    rec = add(om, days=25)
    assert om._find_broker_exit(rec, datetime.now())[0] == 397.65


def test_startup_exit_of_a_flat_position_books_the_broker_fill_not_the_quote(make, tmp_path):
    """2027-01-01 13:28: the startup stop check booked the live quote (228.89) for a 397.65 sale."""
    broker = Broker(history=[history()])
    om = make(broker)
    om._risk_guardian = MagicMock()
    rec = add(om, days=24)
    assert om.close_position("O1", 228.89, reason="STOP_HIT")
    assert broker.orders == [] and journal(tmp_path)[-1]["exit_price"] == 397.65
    om._risk_guardian.record_trade_result.assert_not_called()
    assert rec.status == "closed"


def test_analytics_use_the_booked_price_not_the_trigger(make):
    from trade_monitoring.trade_monitor import TradeMonitor
    om = make(Broker(history=[history()]))
    rec = add(om, days=24)
    monitor = TradeMonitor()
    monitor._order_manager = om
    monitor._analytics = MagicMock()
    assert monitor._act("O1", rec, 228.89, "close_sl")
    assert monitor._analytics.record_closed_trade.call_args[0][1] == 397.65


def test_flat_position_without_a_known_fill_stays_open_and_sends_nothing(make):
    broker = Broker()
    om = make(broker)
    rec = add(om, days=24)
    assert om.close_position("O1", 228.89, reason="STOP_HIT") is False
    assert broker.orders == [] and rec.status == "open" and "CUPID" in om._portfolio.positions


def test_carry_expiry_of_a_flat_position_books_the_broker_fill(make, tmp_path):
    broker = Broker(history=[history()])
    om = make(broker)
    add(om, days=60)
    assert om.check_and_expire_carries({"CUPID": 228.89}) == 1
    assert broker.orders == [] and journal(tmp_path)[-1]["exit_price"] == 397.65


def test_exit_made_today_is_found_in_the_order_book(make):
    om = make(Broker())
    om._broker.get_order_list = lambda: {"data": [
        {"orderId": "S", "securityId": "18520", "transactionType": "SELL", "orderStatus": "TRADED", "filledQty": 9,
         "averageTradedPrice": 410.0, "updateTime": datetime.now().isoformat()[:19]}]}
    rec = add(om, days=3)
    assert om._find_broker_exit(rec, datetime.now())[0] == 410.0


@pytest.mark.parametrize("rows", [[], [history(qty=5)], [history(side="BUY")],
                                  [history(when=datetime.now() - timedelta(days=40))]])
def test_missing_position_without_a_matching_fill_is_left_open(make, rows):
    om = make(Broker(history=rows))
    rec = add(om, days=24)
    for minutes in (0, 16, 32):
        om.resolve_missing_positions(datetime.now() + timedelta(minutes=minutes))
    assert rec.status == "open"


def test_position_still_held_is_never_closed(make):
    om = make(Broker(held=9, history=[history()]))
    rec = add(om, days=24)
    for minutes in (0, 16, 32, 48):
        assert om.resolve_missing_positions(datetime.now() + timedelta(minutes=minutes)) == []
    assert rec.status == "open"


def test_covered_short_is_not_adopted_as_a_long(make):
    om = make(Broker(held=0, net=0))
    add(om, direction="SHORT", product_type="INTRADAY", stop=480.0)
    t0 = datetime.now()
    assert om.adopt_untracked_holdings(t0) == []
    assert om.adopt_untracked_holdings(t0 + timedelta(minutes=70)) == []
    assert list(om._orders) == ["O1"]


def _monitor(close_result):
    tm = TradeMonitor()
    om = MagicMock()
    om.close_position.side_effect = list(close_result)
    om._restored_extended_oids = set()
    tm.inject_order_manager(om)
    rec = OrderRecord(order_id="O1", symbol="CUPID", direction="BUY", quantity=9, entry_price=452.0,
                      stop_loss=397.76, target=700.0, strategy="Momentum_Positional", status="open",
                      placed_at=datetime.now(), initial_stop_loss=397.76)
    tm.register(rec)
    return tm, om


def test_failed_exit_stays_monitored_and_is_retried():
    tm, om = _monitor([False, True])
    with patch("data_integrity.session_close_reference.plausible_band", return_value=None):
        tm.check_all({"CUPID": 396.0})
        assert [o.order_id for o in tm.get_open_trades()] == ["O1"] and tm.get_closed_trades() == []
        for _ in range(3):
            tm.check_all({"CUPID": 396.0})
    assert om.close_position.call_count == 2
    assert tm.get_open_trades() == [] and len(tm.get_closed_trades()) == 1


def test_real_move_after_restart_is_not_frozen_at_entry():
    tm, om = _monitor([True])
    with patch("data_integrity.session_close_reference.plausible_band", return_value=(360.0, 320.0, 400.0)):
        tm.check_all({"CUPID": 355.0})                             # 21% below the entry baseline
    om.close_position.assert_called_once()


def test_bad_price_outside_both_references_is_still_frozen():
    tm, om = _monitor([True])
    with patch("data_integrity.session_close_reference.plausible_band", return_value=(450.0, 410.0, 490.0)):
        tm.check_all({"CUPID": 250.0})
    om.close_position.assert_not_called()
