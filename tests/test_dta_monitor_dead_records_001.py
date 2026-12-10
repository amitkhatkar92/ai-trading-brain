"""DTA-MONITOR-DEAD-RECORDS-001: TradeMonitor drops positions closed elsewhere."""
from types import SimpleNamespace

from trade_monitoring.trade_monitor import TradeMonitor
from execution_engine.order_manager import OrderRecord


def _rec(oid, status="open"):
    return OrderRecord(order_id=oid, symbol="X", direction="BUY", quantity=1, entry_price=100.0,
                       stop_loss=95.0, target=110.0, strategy="s", status=status,
                       order_type="MARKET", product_type="CNC", initial_stop_loss=95.0)


def test_prune_removes_closed_and_cancelled_only():
    tm = TradeMonitor()
    for oid, st in (("a", "open"), ("b", "closed"), ("c", "cancelled")):
        tm.register(_rec(oid, st))
    assert tm.prune_closed() == 2
    assert list(tm._open_orders) == ["a"]


def test_check_all_prunes_before_evaluating():
    tm = TradeMonitor()
    tm.register(_rec("a", "open"))
    tm.register(_rec("dead", "closed"))
    tm.check_all(price_feed={"X": 100.0})
    assert "dead" not in tm._open_orders and "a" in tm._open_orders


def test_non_string_status_is_never_pruned():
    tm = TradeMonitor()
    odd = _rec("m"); odd.status = object()
    tm.register(odd)
    assert tm.prune_closed() == 0 and "m" in tm._open_orders


def test_deregister_default_message_unchanged_signature():
    tm = TradeMonitor()
    tm.register(_rec("z"))
    tm.deregister("z")
    assert "z" not in tm._open_orders
