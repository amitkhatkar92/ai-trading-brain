"""
Event-day carry rule, shadow mode (DTA-EVENT-DAY-RULE-001)
==========================================================
Question: on a day with a major event announced after the Indian close (US Fed,
US CPI), do delivery positions bought late in the session suffer from the
opening gap that follows?

Rule under test (NOT enforced): on such a day, open no new delivery carries
after CUTOFF_HOUR_IST. Intraday engine shorts are exempt (closed by 14:00).

This module only observes. It
  * logs each entry the rule would have blocked (WOULD_BLOCK),
  * snapshots the carries already open at the close (OPEN_CARRY),
  * resolves both against the next session's open and close from ohlcv_daily,
  * builds a pre-event exposure report (alert text),
  * summarises the evidence and a verdict once enough distinct events resolved.

It never raises and never touches orders, risk limits or broker calls.
Enforcement would be a separate, owner-approved change.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional

from market_intelligence.event_calendar import carry_gap_risk_events

log = logging.getLogger(__name__)

OUT_DIR = os.path.join("data", "research_governance")
LEDGER = os.path.join(OUT_DIR, "event_day_shadow.jsonl")
RESULTS = os.path.join(OUT_DIR, "event_day_shadow.results.jsonl")
SUMMARY = os.path.join(OUT_DIR, "event_day_summary.jsonl")
DB_PATH = os.path.join("data", "market_behavior.db")

CUTOFF_HOUR_IST = 13
MIN_EVENTS_FOR_VERDICT = 6
VERDICT_MOVE_PCT = 0.30

_RATE_SENSITIVE_TOKENS = {
    "BANK", "BANKS", "BANKING", "FINANCE", "FINANCIAL", "FINANCIALS", "INSURANCE",
    "NBFC", "IT", "TECHNOLOGY", "REALTY",
}


def _read(path: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
    except FileNotFoundError:
        pass
    return rows


def _append(path: str, row: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def _key(r: Dict[str, Any]) -> tuple:
    return (r.get("date"), r.get("kind"), r.get("symbol"), r.get("order_id", ""))


def risk_events_today(d: Optional[date] = None) -> List[Dict[str, Any]]:
    try:
        return carry_gap_risk_events(d or date.today())
    except Exception:
        return []


def _is_delivery_carry_signal(signal: Any) -> bool:
    direction = str(getattr(getattr(signal, "direction", ""), "value", getattr(signal, "direction", ""))).upper()
    return direction == "BUY" and not getattr(signal, "intraday_only", False)


def shadow_check_new_entry(signal: Any, now: Optional[datetime] = None,
                           ledger: str = LEDGER) -> bool:
    """Record an entry the rule would have blocked. Returns True if it would
    have been blocked. Observation only: the caller always proceeds."""
    try:
        now = now or datetime.now()
        events = risk_events_today(now.date())
        if not events or now.hour < CUTOFF_HOUR_IST or not _is_delivery_carry_signal(signal):
            return False
        row = {
            "date": now.date().isoformat(), "kind": "WOULD_BLOCK",
            "event": "; ".join(e["name"] for e in events),
            "symbol": getattr(signal, "symbol", ""),
            "strategy": getattr(signal, "strategy_name", "") or "",
            "ref_price": float(getattr(signal, "entry_price", 0) or 0),
            "stop": float(getattr(signal, "stop_loss", 0) or 0),
            "ts": now.isoformat(timespec="seconds"),
        }
        if row["ref_price"] <= 0:
            return False
        if any(_key(r) == _key(row) for r in _read(ledger)):
            return True
        _append(ledger, row)
        log.warning("[EventDayRule] SHADOW would block new carry %s (%s) after %02d:00",
                    row["symbol"], row["event"], CUTOFF_HOUR_IST)
        return True
    except Exception as exc:
        log.debug("[EventDayRule] shadow check error: %s", exc)
        return False


def _is_open_carry(rec: Any) -> bool:
    return (getattr(rec, "status", "open") == "open"
            and getattr(rec, "product_type", "") == "CNC"
            and str(getattr(rec, "direction", "")).upper() == "BUY")


def _sector_map() -> Dict[str, str]:
    try:
        from predictive_gap.liquid_universe_builder_001 import _load_existing_sector_map
        return _load_existing_sector_map()
    except Exception:
        return {}


def _rate_sensitive(symbol: str, sectors: Dict[str, str]) -> Optional[bool]:
    label = sectors.get(symbol) or sectors.get(symbol + ".NS")
    if not label:
        return None
    return bool(set(re.findall(r"[A-Za-z]+", label.upper())) & _RATE_SENSITIVE_TOKENS)


def exposure_report(orders: List[Any], d: Optional[date] = None,
                    price_fn: Optional[Callable[[str], Optional[float]]] = None) -> Dict[str, Any]:
    """Pre-event exposure of open delivery carries."""
    carries = [o for o in orders if _is_open_carry(o)]
    sectors = _sector_map()
    notional = loss_at_stop = 0.0
    sensitive = unknown = 0
    sens_syms: List[str] = []
    for o in carries:
        px = None
        try:
            px = price_fn(o.symbol) if price_fn else None
        except Exception:
            px = None
        px = px or getattr(o, "fill_price", 0) or o.entry_price
        notional += px * o.quantity
        if o.stop_loss and o.stop_loss > 0:
            loss_at_stop += max(0.0, (px - o.stop_loss) * o.quantity)
        flag = _rate_sensitive(o.symbol, sectors)
        if flag is None:
            unknown += 1
        elif flag:
            sensitive += 1
            sens_syms.append(o.symbol)
    return {
        "date": (d or date.today()).isoformat(),
        "events": [e["name"] for e in risk_events_today(d)],
        "carries": len(carries), "notional": round(notional, 2),
        "loss_if_all_stops_hit": round(loss_at_stop, 2),
        "rate_sensitive_count": sensitive, "rate_sensitive_symbols": sens_syms,
        "sector_unknown_count": unknown,
    }


def format_exposure_alert(rep: Dict[str, Any]) -> str:
    sens = ", ".join(rep["rate_sensitive_symbols"]) or "none"
    return (
        f"📅 <b>[EventDay]</b> {', '.join(rep['events'])} after the close.\n"
        f"Open delivery carries: {rep['carries']} (Rs {rep['notional']:,.0f}).\n"
        f"Loss if every stop is hit: Rs {rep['loss_if_all_stops_hit']:,.0f}.\n"
        f"Rate-sensitive (banks/finance/IT): {rep['rate_sensitive_count']} - {sens}"
        + (f"; sector unknown: {rep['sector_unknown_count']}" if rep["sector_unknown_count"] else "")
        + "\nShadow rule only: nothing was changed."
    )


def snapshot_open_carries(orders: List[Any], d: Optional[date] = None,
                          price_fn: Optional[Callable[[str], Optional[float]]] = None,
                          ledger: str = LEDGER) -> int:
    """Record every open delivery carry once per event day (reference = price
    near the close). Returns the number of new rows."""
    try:
        d = d or date.today()
        events = risk_events_today(d)
        if not events:
            return 0
        seen = {_key(r) for r in _read(ledger)}
        n = 0
        for o in orders:
            if not _is_open_carry(o):
                continue
            try:
                px = price_fn(o.symbol) if price_fn else None
            except Exception:
                px = None
            px = px or getattr(o, "fill_price", 0) or o.entry_price
            row = {"date": d.isoformat(), "kind": "OPEN_CARRY",
                   "event": "; ".join(e["name"] for e in events),
                   "symbol": o.symbol, "order_id": o.order_id, "strategy": o.strategy,
                   "ref_price": float(px), "stop": float(o.stop_loss or 0),
                   "ts": datetime.now().isoformat(timespec="seconds")}
            if _key(row) in seen or row["ref_price"] <= 0:
                continue
            _append(ledger, row)
            n += 1
        return n
    except Exception as exc:
        log.debug("[EventDayRule] snapshot error: %s", exc)
        return 0


def _next_session(con: sqlite3.Connection, symbol: str, after: str) -> Optional[tuple]:
    for tick in (symbol + ".NS", symbol):
        r = con.execute(
            "SELECT trade_date, open, close FROM ohlcv_daily WHERE symbol=? AND trade_date>? "
            "AND open>0 AND close>0 ORDER BY trade_date LIMIT 1", (tick, after)).fetchone()
        if r:
            return r
    return None


def resolve_matured(ledger: str = LEDGER, results: str = RESULTS,
                    db_path: str = DB_PATH) -> int:
    """Score each unresolved row against the next session after the event day.
    Returns the number resolved. Never raises."""
    try:
        done = {_key(r) for r in _read(results)}
        todo = [r for r in _read(ledger) if _key(r) not in done]
        if not todo or not os.path.exists(db_path):
            return 0
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        n = 0
        try:
            for r in todo:
                nxt = _next_session(con, r["symbol"], r["date"])
                if not nxt:
                    continue
                nd, o, c = nxt
                ref = r["ref_price"]
                _append(results, {
                    **{k: r[k] for k in ("date", "kind", "symbol", "event") if k in r},
                    "order_id": r.get("order_id", ""), "next_session": nd,
                    "ret_open_pct": round((o / ref - 1) * 100, 3),
                    "ret_close_pct": round((c / ref - 1) * 100, 3),
                    "gapped_through_stop": bool(r.get("stop") and o <= r["stop"]),
                })
                n += 1
        finally:
            con.close()
        return n
    except Exception as exc:
        log.debug("[EventDayRule] resolve error: %s", exc)
        return 0


def _mean(xs: List[float]) -> Optional[float]:
    return round(sum(xs) / len(xs), 3) if xs else None


def summarize(results: str = RESULTS) -> Dict[str, Any]:
    rows = _read(results)
    wb = [r for r in rows if r["kind"] == "WOULD_BLOCK"]
    oc = [r for r in rows if r["kind"] == "OPEN_CARRY"]
    events_resolved = len({r["date"] for r in wb})
    mean_close = _mean([r["ret_close_pct"] for r in wb])
    if events_resolved < MIN_EVENTS_FOR_VERDICT:
        verdict = "TOO_EARLY"
    elif mean_close is not None and mean_close <= -VERDICT_MOVE_PCT:
        verdict = "SUPPORTS_RULE"
    elif mean_close is not None and mean_close >= VERDICT_MOVE_PCT:
        verdict = "CONTRADICTS_RULE"
    else:
        verdict = "NO_CLEAR_EFFECT"
    return {
        "events_with_would_block": events_resolved,
        "would_block_n": len(wb),
        "would_block_mean_ret_open_pct": _mean([r["ret_open_pct"] for r in wb]),
        "would_block_mean_ret_close_pct": mean_close,
        "open_carry_n": len(oc),
        "open_carry_mean_ret_open_pct": _mean([r["ret_open_pct"] for r in oc]),
        "open_carry_gapped_through_stop": sum(1 for r in oc if r["gapped_through_stop"]),
        "verdict": verdict,
    }


def record_daily(d: Optional[date] = None) -> Dict[str, Any]:
    """EOD hook: resolve matured rows, append one summary line per day."""
    try:
        d = d or date.today()
        resolved = resolve_matured()
        s = summarize()
        s.update({"date": d.isoformat(), "newly_resolved": resolved})
        if not any(r.get("date") == s["date"] for r in _read(SUMMARY)):
            _append(SUMMARY, s)
        return s
    except Exception as exc:
        log.debug("[EventDayRule] daily error: %s", exc)
        return {}
