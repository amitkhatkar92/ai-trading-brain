"""Plain-language Telegram message text (DTA-MESSAGE-CLARITY-001).

Pure functions: no I/O, no trading logic. Every message states what happened, the
numbers that matter, and whether the owner has to do anything.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

_REASONS = {
    "STOP_HIT": "stop loss hit",
    "CLOSE_SL": "stop loss hit",
    "TARGET_HIT": "target reached",
    "CLOSE_TARGET": "target reached",
    "EARLY_LOSS": "early exit: price kept moving against the trade",
    "TIME_STALE": "early exit: no progress for hours",
    "SESSION_EXPIRED": "planned exit: holding period ended",
    "SELECTION_ENGINE_TIME_EXIT": "planned 14:00 exit (intraday trade)",
    "EOD_INTRADAY_SQUAREOFF": "end-of-day close of an intraday position",
    "KDA_SHOCK_DAY": "KDA exit: heavy-volume fall broke the reason to hold",
    "KDA_LEADERSHIP_LOST": "KDA exit: no longer among the strong stocks",
    "LATE_CAP_SWAP": "replaced by a stronger signal",
    "REPLACEMENT": "replaced by a stronger signal",
    "EMERGENCY_CLOSE": "emergency close",
    "ORPHAN_CLOSE": "closed: position was not being tracked",
    "EXIT_VIA_RESURRECTED_ORDER": "closed by a duplicate exit (data repair)",
}

_FLAGS = {
    "central_bank_event": "a major central-bank or economic release is due (Fed, RBI, ECB, US CPI or jobs data)",
    "equity_panic": "US stocks fell sharply overnight",
    "energy_shock": "oil moved sharply",
    "bond_yield_spike": "US bond yields jumped",
    "safe_haven_surge": "investors are rushing to gold and safe assets",
    "currency_stress": "the dollar is strengthening or the rupee is weakening",
    "war_escalation": "a geopolitical escalation was detected",
}


def reason_text(reason: Optional[str]) -> str:
    if not reason:
        return "closed"
    key = str(reason).strip().upper()
    return _REASONS.get(key, str(reason).replace("_", " ").lower())


def _inr(x: float, sign: bool = False) -> str:
    return f"₹{x:+,.0f}" if sign else f"₹{x:,.0f}"


def _mode(mode: str) -> str:
    return "Paper" if str(mode).lower() == "paper" else "Live"


def trade_opened_text(symbol: str, direction: str, entry: float, stop: float, target: float,
                      strategy: str, mode: str = "live", quantity: int = 0) -> tuple[str, str]:
    short = str(direction).upper() in ("SHORT", "SELL")
    verb = "Shorted" if short else "Bought"
    icon = "🔴" if short else "🟢"
    per_share_risk = abs(entry - stop)
    per_share_gain = abs(target - entry)
    if quantity:
        size = f"{quantity} share{'s' if quantity != 1 else ''} at ₹{entry:,.2f} (about {_inr(quantity * entry)})"
        risk = f"Stop ₹{stop:,.2f}: if hit, we lose about {_inr(per_share_risk * quantity)}"
        gain = f"Target ₹{target:,.2f}: if hit, we gain about {_inr(per_share_gain * quantity)}"
    else:
        size = f"at ₹{entry:,.2f}"
        risk = f"Stop ₹{stop:,.2f}"
        gain = f"Target ₹{target:,.2f}"
    lines = [size, risk, gain]
    if short:
        lines.append("Intraday short: it is closed the same day.")
    lines.append(f"Strategy: {strategy} | {_mode(mode)}")
    return f"{icon} {verb} {symbol}", "\n".join(lines)


def trade_closed_text(symbol: str, pnl: float, r_multiple: float, strategy: str,
                      mode: str = "live", reason: Optional[str] = None,
                      entry_price: float = 0.0, exit_price: float = 0.0,
                      quantity: int = 0, direction: str = "BUY") -> tuple[str, str]:
    won = pnl > 0
    word = "profit" if won else "loss"
    title = f"{'💰' if won else '🔴'} Closed {symbol}: {word} {_inr(abs(pnl))}"
    lines: List[str] = []
    if entry_price and exit_price and quantity:
        short = str(direction).upper() in ("SHORT", "SELL")
        lines.append(f"{'Shorted' if short else 'Bought'} {quantity} at ₹{entry_price:,.2f}, "
                     f"{'bought back' if short else 'sold'} at ₹{exit_price:,.2f}")
    if abs(r_multiple) >= 0.05:
        if won:
            lines.append(f"Result: {_inr(pnl, True)} ({abs(r_multiple):.1f}× the risk we planned to take)")
        else:
            lines.append(f"Result: {_inr(pnl, True)} ({abs(r_multiple) * 100:.0f}% of the risk we planned to take)")
    else:
        lines.append(f"Result: {_inr(pnl, True)}")
    lines.append(f"Why: {reason_text(reason)}")
    lines.append(f"Strategy: {strategy} | {_mode(mode)}")
    return title, "\n".join(lines)


def monitoring_gap_text(gap_min: float, open_count: int, last_check: str, now: str) -> str:
    return (
        f"⚠️ Position checks were paused for {gap_min:.0f} minutes ({last_check}–{now}).\n"
        f"{open_count} open position{'s' if open_count != 1 else ''} were not checked against their stops "
        f"in that time. Stop orders already placed at the broker stayed active.\n"
        f"Checks have resumed. If this repeats, tell me."
    )


def distortion_text(risk_level: str, score: int, flags: Iterable[str]) -> str:
    reasons = [_FLAGS.get(f, f.replace("_", " ")) for f in flags]
    why = "\n".join(f"• {r}" for r in reasons) if reasons else "• several smaller stress signals added up"
    return (
        f"🚨 Market stress is {str(risk_level).upper()} (score {score} of 8).\n"
        f"Why:\n{why}\n"
        f"What it means: a warning only. Trading continues, some entries may wait for "
        f"confirmation, and position sizes and limits are not changed."
    )


def _cap(items: List[str], n: int) -> List[str]:
    return items[:n] + ([f" • and {len(items) - n} more"] if len(items) > n else [])


def daily_report_text(date_label: str, capital: float, closed: List[Dict[str, Any]],
                      open_pos: List[Dict[str, Any]], risk: Dict[str, Any],
                      tomorrow: List[str], attention: List[str],
                      market: str = "") -> tuple[str, str]:
    net = sum(c["pnl"] for c in closed)
    wins = sum(1 for c in closed if c["pnl"] > 0)
    losses = sum(1 for c in closed if c["pnl"] < 0)
    pct = net / capital * 100 if capital else 0.0
    lines: List[str] = []
    if closed:
        lines.append(f"Today: {_inr(net, True)} ({pct:+.1f}% of {_inr(capital)}): "
                     f"{len(closed)} closed, {wins} won, {losses} lost")
        rows = [f" • {c['symbol']}  {_inr(c['pnl'], True)}  {reason_text(c.get('reason'))}"
                for c in sorted(closed, key=lambda c: c["pnl"])]
        lines += _cap(rows, 8)
    else:
        lines.append("Today: no trades closed.")
    if open_pos:
        unreal = sum(p.get("unrealised", 0.0) for p in open_pos)
        lines.append(f"Open now ({len(open_pos)}): {_inr(unreal, True)} unrealised")
        rows = [f" • {p['symbol']}  {_inr(p.get('unrealised', 0.0), True)}  stop ₹{p.get('stop', 0):,.2f}"
                for p in open_pos]
        lines += _cap(rows, 8)
    else:
        lines.append("Open now: none")
    limit = risk.get("limit_pct", 2.0)
    loss_pct = abs(min(0.0, risk.get("daily_pnl", net))) / capital * 100 if capital else 0.0
    if risk.get("halted"):
        lines.append(f"Risk: daily loss limit ({limit:.0f}% of capital) was reached "
                     f"({loss_pct:.1f}%). New trades were stopped for the day; it resets tomorrow.")
    else:
        lines.append(f"Risk: within limits (daily loss {loss_pct:.1f}% of the {limit:.0f}% limit).")
    if market:
        lines.append(market)
    lines.append("Needs your attention: " + ("none" if not attention else ""))
    lines += [f" • {a}" for a in attention]
    if tomorrow:
        lines.append("Tomorrow: " + "; ".join(tomorrow))
    return f"📋 Daily report – {date_label}", "\n".join(lines)


def sandy_short_text(total: int, working: int, waiting: int, attention: List[str]) -> str:
    lines = [f"🤖 Learning agents (weekly): {total} checked. {working} working, "
             f"{waiting} waiting for enough evidence, {len(attention)} flagged."]
    lines += [f" • {a}" for a in attention[:5]]
    if len(attention) > 5:
        lines.append(f" • and {len(attention) - 5} more")
    lines.append("None of this changes trading. Reply 'Sandy report' for the full list.")
    return "\n".join(lines)
