"""Plain-language text for position alerts (DTA-ALERT-CLARITY-001)."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Tuple


def _exit_line(order: Any, now: datetime) -> str:
    """When the system will leave the position by itself (trading days, same rule as carry expiry)."""
    try:
        from execution_engine.order_manager import _carry_days_for, _trading_days_elapsed
        max_days = _carry_days_for(order.strategy or "")
        left = max(0, max_days - _trading_days_elapsed(order.placed_at, now))
        when = ("at the next check" if left == 0
                else f"in about {left} more trading day{'s' if left != 1 else ''}")
        return f"after {max_days} trading days ({when})"
    except Exception:
        return "when its carry limit is reached"


def format_slow_carry_alert(order: Any, ltp: float, r_now: float, age_days: int,
                            now: datetime | None = None) -> Tuple[str, str]:
    """Return (title, body) for a carry that has barely moved. Informational only."""
    now = now or datetime.now()
    is_long = str(order.direction).upper() == "BUY"
    side = "bought" if is_long else "shorted"
    pnl = ((ltp - order.entry_price) if is_long else (order.entry_price - ltp)) * order.quantity
    share_of_stop = abs(r_now) * 100
    if r_now < 0:
        move = f"it is {share_of_stop:.0f}% of the way down to the stop"
    elif r_now > 0:
        move = f"it is up {share_of_stop:.0f}% of the stop distance"
    else:
        move = "it is exactly at the entry price"
    body = (
        f"{order.symbol}: {side} {order.quantity} shares, held {age_days} day(s), price has barely moved.\n"
        f"Now Rs {ltp:.2f} against entry Rs {order.entry_price:.2f}: {move} "
        f"(unrealised Rs {pnl:+,.0f}).\n"
        f"Stop Rs {order.stop_loss:.2f}  |  Target Rs {order.target:.2f}\n"
        f"No action needed. The system exits by itself at the stop, at the target, "
        f"or {_exit_line(order, now)}.\n"
        f"Strategy: `{order.strategy}`"
    )
    return "ℹ️ Slow carry (information only)", body
