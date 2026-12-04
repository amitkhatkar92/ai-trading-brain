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
