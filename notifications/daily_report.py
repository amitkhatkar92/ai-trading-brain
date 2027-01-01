"""One short end-of-day Telegram report (DTA-MESSAGE-CLARITY-001).

Replaces five overlapping end-of-day messages (EOD summary, self-evaluation,
retrospective, performance report, stability check), which disagreed with each
other (5 trades vs 2) and used internal vocabulary. The detailed reports are still
generated and saved to data/logs; only their Telegram sends are replaced.

Read-only: reads the live order journal, the risk-guardian state file and the
current open positions. Never places, changes or cancels anything.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from notifications.message_text import daily_report_text

log = logging.getLogger(__name__)

JOURNAL = os.path.join("data", "live", "live_orders.jsonl")
GUARDIAN_STATE = os.path.join("data", "risk_guardian_state.json")


def closed_today(today: date, journal: str = JOURNAL) -> List[Dict[str, Any]]:
    from analysis.broker_pnl_reconciliation import load_journal_closes
    rows = [r for r in load_journal_closes(journal, since=today) if r["date"] == today.isoformat()]
    return [{"symbol": r["symbol"], "pnl": r["pnl"], "reason": r.get("reason")} for r in rows]


def closed_from_trades(trades: List[Any]) -> List[Dict[str, Any]]:
    return [{"symbol": getattr(t, "symbol", "?"), "pnl": float(getattr(t, "pnl", 0.0) or 0.0),
             "reason": getattr(t, "close_reason", None)} for t in trades]


def open_positions(orders: List[Any], ltp_of) -> List[Dict[str, Any]]:
    out = []
    for o in orders:
        if getattr(o, "status", "open") != "open":
            continue
        if getattr(o, "fill_status", "FILLED") not in ("FILLED", "PARTIALLY_FILLED", "", None):
            continue
        entry = float(getattr(o, "fill_price", 0) or o.entry_price)
        ltp = ltp_of(o) or entry
        sign = 1 if str(o.direction).upper() == "BUY" else -1
        out.append({"symbol": o.symbol, "stop": float(o.stop_loss or 0),
                    "unrealised": (ltp - entry) * o.quantity * sign,
                    "near_stop": _near_stop(entry, ltp, float(o.stop_loss or 0), sign)})
    return out


def _near_stop(entry: float, ltp: float, stop: float, sign: int) -> bool:
    risk = abs(entry - stop)
    if risk <= 0:
        return False
    return (ltp - stop) * sign / risk < 0.3


def guardian_risk(today: date, path: str = GUARDIAN_STATE, fallback_pnl: float = 0.0) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
        if st.get("session_date") == today.isoformat():
            return {"halted": bool(st.get("trading_halted")), "daily_pnl": float(st.get("daily_pnl", 0.0)),
                    "limit_pct": 2.0}
    except Exception:
        pass
    return {"halted": False, "daily_pnl": fallback_pnl, "limit_pct": 2.0}


def tomorrow_notes(today: date) -> List[str]:
    try:
        from market_intelligence.event_calendar import carry_gap_risk_events, events_on
        notes = [f"{e['name']} tonight after the close; open carries face the reaction at the next open"
                 for e in carry_gap_risk_events(today)]
        nxt = today + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        notes += [f"{e['name']} on {nxt:%a %d %b}" for e in events_on(nxt)
                  if e["impact"] == "HIGH" and e["resolve_hour_ist"] is not None]
        return notes
    except Exception:
        return []


def build_report(today: date, capital: float, closed: List[Dict[str, Any]], open_pos: List[Dict[str, Any]],
                 risk: Dict[str, Any], untracked: Optional[List[Dict[str, Any]]] = None) -> tuple[str, str]:
    attention: List[str] = []
    near = [p["symbol"] for p in open_pos if p.get("near_stop")]
    if near:
        attention.append(f"Close to their stop: {', '.join(near)}. The stop will sell automatically if hit.")
    if untracked:
        attention.append("The broker holds shares the system is not tracking: "
                         + ", ".join(str(u.get("symbol")) for u in untracked))
    market = ""
    try:
        from research_governance.market_context import market_state, describe
        market = describe(market_state())
    except Exception:
        market = ""
    try:
        from knowledge_authority.position_review import describe as kda_view
        market = "\n".join(x for x in (market, kda_view()) if x)
    except Exception:
        pass
    return daily_report_text(f"{today:%a} {today.day} {today:%b}", capital, closed, open_pos, risk,
                             tomorrow_notes(today), attention, market)


def send_daily_report(notifier: Any, order_manager: Any, trade_monitor: Any, capital: float,
                      paper_trades: Optional[List[Any]] = None, today: Optional[date] = None) -> bool:
    """Collect and send. Never raises; returns True when a message was sent."""
    try:
        today = today or date.today()
        closed = closed_today(today)
        if not closed and paper_trades:
            closed = closed_from_trades(paper_trades)
        ltps = getattr(trade_monitor, "_last_good_ltp", {}) or {}
        opens = open_positions(order_manager.get_open_orders(), lambda o: ltps.get(o.order_id))
        risk = guardian_risk(today, fallback_pnl=sum(c["pnl"] for c in closed))
        untracked = None
        try:
            untracked = order_manager.audit_untracked_holdings()
        except Exception:
            untracked = None
        title, body = build_report(today, capital, closed, opens, risk, untracked)
        notifier.plain_alert(title, body)
        return True
    except Exception as exc:
        log.warning("[DailyReport] failed (non-critical): %s", exc)
        return False
