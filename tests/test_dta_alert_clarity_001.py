"""DTA-ALERT-CLARITY-001: slow-carry alert wording."""
from datetime import datetime

from execution_engine.order_manager import OrderRecord
from trade_monitoring.alert_text import format_slow_carry_alert


def _itc(direction="BUY", strategy="KDA_AUTHORITY"):
    return OrderRecord(order_id="o", symbol="ITC", direction=direction, quantity=22,
                       entry_price=302.35, stop_loss=294.21, target=318.84, strategy=strategy,
                       placed_at=datetime(2026, 12, 7, 9, 51))


def test_itc_case_is_plain_and_says_no_action():
    title, body = format_slow_carry_alert(_itc(), 300.75, -0.20, 3, now=datetime(2026, 12, 11, 9, 17))
    assert "information only" in title
    assert "No action needed" in body and "exits by itself" in body
    assert "20% of the way down to the stop" in body
    assert "unrealised Rs -35" in body
    assert "after 5 trading days (in about 1 more trading day)" in body
    assert "Manual review" not in body


def test_short_and_gain_wording():
    _, body = format_slow_carry_alert(_itc("SHORT"), 300.0, 0.29, 3, now=datetime(2026, 12, 8, 10, 0))
    assert "shorted" in body and "up 29% of the stop distance" in body and "Rs +52" in body


def test_exit_line_falls_back_when_order_has_no_placed_at():
    o = _itc(); o.placed_at = None
    _, body = format_slow_carry_alert(o, 301.0, -0.1, 3)
    assert "No action needed" in body and "carry limit" in body
