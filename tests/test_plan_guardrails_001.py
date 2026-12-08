"""DTA-PLAN-GUARDRAILS-001: minimum position size and total open-risk cap (live mode only)."""
from datetime import datetime
from pathlib import Path

from execution_engine import order_manager as omod
from execution_engine.order_manager import OrderManager, OrderRecord

SOURCE = Path("execution_engine/order_manager.py").read_text(encoding="utf-8")


def _om(*recs):
    om = OrderManager.__new__(OrderManager)
    om._orders = {r.order_id: r for r in recs}
    return om


def _rec(oid, direction="BUY", qty=10, entry=100.0, stop=97.0, status="open", fill="FILLED", fill_px=0.0):
    return OrderRecord(order_id=oid, symbol=oid, direction=direction, quantity=qty, entry_price=entry,
                       stop_loss=stop, target=110.0, strategy="X", status=status, fill_status=fill,
                       placed_at=datetime.now(), actual_fill_price=fill_px)


def test_defaults_are_the_approved_values():
    assert omod.MIN_POSITION_NOTIONAL_INR == 3500.0
    assert omod.MAX_TOTAL_OPEN_RISK_INR == 1500.0


def test_open_risk_sums_filled_open_positions_both_directions():
    om = _om(_rec("A", qty=10, entry=100, stop=97),                       # long: 30
             _rec("B", direction="SHORT", qty=5, entry=200, stop=206),    # short: 30
             _rec("C", qty=10, entry=100, stop=97, status="closed"),      # closed: ignored
             _rec("D", qty=10, entry=100, stop=97, fill="PENDING"))       # not filled: ignored
    assert om._open_risk_inr() == 60.0


def test_fill_price_is_used_and_a_stop_beyond_entry_counts_zero():
    om = _om(_rec("A", qty=10, entry=100, stop=97, fill_px=99.0),         # (99-97)*10 = 20
             _rec("B", qty=10, entry=100, stop=104))                      # trailed into profit
    assert om._open_risk_inr() == 20.0


def test_position_without_a_stop_is_counted_conservatively():
    om = _om(_rec("A", qty=10, entry=100, stop=0.0))
    assert om._open_risk_inr() == 10 * 100 * 0.03


def test_helper_never_raises():
    om = OrderManager.__new__(OrderManager)
    om._orders = None
    assert om._open_risk_inr() == 0.0


def test_guards_are_live_only_and_run_before_price_integrity_and_funds_checks():
    execute = SOURCE.index("    def execute(self, signal: TradeSignal,")
    guard = SOURCE.index("DTA-PLAN-GUARDRAILS-001: minimum position size", execute)
    integrity = SOURCE.index("PRE-ORDER PRICE INTEGRITY GUARD", execute)
    funds = SOURCE.index("self._check_available_funds(signal.symbol", execute)
    assert guard < integrity < funds
    block = SOURCE[guard:guard + 600]
    assert "if not self._paper_mode" in block
    assert "BELOW_MIN_POSITION_SIZE" in SOURCE and "TOTAL_OPEN_RISK_CAP" in SOURCE


def test_minimum_size_applies_to_delivery_orders_only():
    """2026-12-07: all four engine shorts (intraday, Rs 1.9-2.5k) were rejected by the minimum meant for delivery."""
    guard = SOURCE[SOURCE.index("DTA-PLAN-GUARDRAILS-001: minimum position size"):]
    guard = guard[:guard.index("_new_risk = ")]
    assert "_is_delivery and notional_capital < MIN_POSITION_NOTIONAL_INR" in guard
    om = OrderManager.__new__(OrderManager)
    assert om._entry_product_type("SHORT", intraday=True) == "INTRADAY"     # engine short: exempt
    assert om._entry_product_type("BUY", intraday=True) == "INTRADAY"
    assert om._entry_product_type("BUY") == "CNC"                           # carry buy: minimum still applies


def test_broker_stop_resolves_names_outside_the_static_map_through_the_live_map(monkeypatch):
    """2026-12-07: IRCTC had no broker-side stop ('not in DHAN_SECURITY_MAP')."""
    from types import SimpleNamespace
    from execution_engine.brokers.dhan_broker import DhanBroker
    import data_feeds
    calls = {}
    b = DhanBroker.__new__(DhanBroker)
    b._connected = True
    b._dhan = SimpleNamespace(place_order=lambda **kw: calls.update(kw) or {"status": "success", "data": {"orderId": "X1"}})
    b._validate_order_response = lambda resp, sid, name: "X1"
    live = SimpleNamespace(dhan=SimpleNamespace(_extra_map={"IRCTC": {"security_id": "13611", "segment": "NSE_EQ"}}))
    monkeypatch.setattr(data_feeds, "get_feed_manager", lambda: live)
    assert b.place_sl_order("IRCTC", "NSE", "SELL", 24, 426.0, 424.0, product_type="CNC") == "X1"
    assert calls["security_id"] == "13611" and calls["product_type"] == "CNC"
    live.dhan._extra_map = {}
    assert b.place_sl_order("NOSUCHNAME", "NSE", "SELL", 1, 10.0, 9.9) is None   # still fails closed to the software stop


def test_stop_rejected_for_price_band_is_not_retried_and_not_called_protection():
    """2026-12-08 RAYMOND: the sleeve's 12% stop was outside the +/-10% band; three rejected stops were stacked."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from datetime import datetime
    om = OrderManager.__new__(OrderManager)
    om._paper_mode = False
    rec = _rec("RAY", qty=3, entry=1370.0, stop=1205.8)
    rec.symbol, rec.sl_order_id = "RAYMOND", "S1"
    rec.sl_placed_date = datetime.now().date().isoformat()
    om._orders = {"RAY": rec}
    broker = MagicMock()
    broker.get_order_status.return_value = {"status": "REJECTED",
                                            "oms_error_detail": "RMS:S1:Rate Not Within Ckt Limit 1245.10 To 1521.70"}
    broker.get_working_stop_orders.return_value = []
    om._broker = broker
    om.SL_WINDOW_START, om.SL_WINDOW_END = (0, 0), (23, 59)
    assert om._sl_rejected_by_circuit(rec) is True
    assert om.ensure_broker_stop_losses({"RAYMOND": 1380.0}) == 0
    assert om.ensure_broker_stop_losses({"RAYMOND": 1380.0}) == 0
    broker.place_sl_order.assert_not_called()
    broker.get_order_status.return_value = {"status": "REJECTED", "oms_error_detail": "insufficient margin"}
    assert om._sl_rejected_by_circuit(rec) is False
