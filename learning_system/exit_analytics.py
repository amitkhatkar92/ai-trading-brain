"""
K-002 — Exit Analytics
=======================
Research-only exit quality analytics.  Called from OrderManager.close_position()
for every completed trade.

SAFETY CONTRACT
---------------
• No broker calls, orders, modifications, or cancellations.
• No changes to production targets, stops, or risk limits.
• Append-only writes to data/exit_analytics/exit_analytics_YYYY-MM-DD.jsonl.
• Never raises — all errors are swallowed (non-fatal research record).

EXIT OUTCOME CLASSES
--------------------
  TARGET_HIT      — price reached target
  STOP_HIT        — stop-loss triggered
  SESSION_EXPIRED — held past session / carry expired
  EARLY_EXIT      — manual or system early exit before target/stop
  EARLY_LOSS      — adaptive early-exit on loss signal
  PROFIT_GIVEBACK — closed in profit but well short of target
  REPLACEMENT     — position replaced by higher-conviction signal (swap)
  TIME_EXIT       — closed by a fixed clock rule (e.g. the selection engine's 14:00 exit)
  UNKNOWN         — close_reason not recognised

LOSS CAUSES (for pnl < 0; the point is to learn why a decision failed)
-----------------------------------------------------------------------
  COST_ONLY        — gross price result was not negative; charges/slippage made it a loss
  ENTRY_SLIPPAGE   — filled more than 0.3R worse than the signal's price
  SWAPPED_OUT      — closed to make room for another signal, not because the trade failed
  GAVE_BACK_GAIN   — went at least +0.75R in favour first, then closed at a loss
  NEVER_WENT_GREEN — never got to +0.25R in favour: direction or timing was wrong from the start
  CHOPPED          — moved both ways (between those extremes) and ended negative
  NO_EXCURSION_DATA— no price path was tracked (e.g. restored after a restart)
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from utils import get_logger

log = get_logger(__name__)

_ROOT         = Path(__file__).resolve().parents[1]
_ANALYTICS_DIR = _ROOT / "data" / "exit_analytics"

# Map OrderManager close_reason values to canonical classes
_REASON_MAP: Dict[str, str] = {
    "TARGET_HIT":      "TARGET_HIT",
    "target_hit":      "TARGET_HIT",
    "STOP_HIT":        "STOP_HIT",
    "stop_hit":        "STOP_HIT",
    "SL_HIT":          "STOP_HIT",
    "SESSION_EXPIRED": "SESSION_EXPIRED",
    "session_expired": "SESSION_EXPIRED",
    "EARLY_LOSS":      "EARLY_LOSS",
    "early_loss":      "EARLY_LOSS",
    "REPLACEMENT":     "REPLACEMENT",
    "replacement":     "REPLACEMENT",
    "KDA_SHOCK_DAY":   "THESIS_BROKEN",
    "KDA_LEADERSHIP_LOST": "THESIS_BROKEN",
}

_PROFIT_GIVEBACK_THRESHOLD = 0.20  # pnl > 0 but < 20% of target move → giveback
_SLIPPAGE_R = 0.3
_GAVE_BACK_R = 0.75
_NEVER_GREEN_R = 0.25


def _classify_exit(reason: str, pnl: float, entry: float,
                   target: float, direction: str) -> str:
    canonical = _REASON_MAP.get(reason, "")
    if canonical:
        return canonical
    reason_up = reason.upper()
    if "TARGET" in reason_up:
        return "TARGET_HIT"
    if "STOP" in reason_up or "SL" in reason_up:
        return "STOP_HIT"
    if "SESSION" in reason_up or "EXPIRED" in reason_up:
        return "SESSION_EXPIRED"
    if "EARLY" in reason_up and "LOSS" in reason_up:
        return "EARLY_LOSS"
    if "EARLY" in reason_up:
        return "EARLY_EXIT"
    if "REPLACE" in reason_up or "SWAP" in reason_up:
        return "REPLACEMENT"
    if "TIME_EXIT" in reason_up:
        return "TIME_EXIT"
    # Heuristic: in profit but fell short of target
    if pnl > 0 and target and entry and entry != target:
        target_move = abs(target - entry)
        actual_move = abs(pnl / max(1, 1))  # rough proxy; full calc requires qty
        if target_move > 0 and actual_move < _PROFIT_GIVEBACK_THRESHOLD * target_move:
            return "PROFIT_GIVEBACK"
    return "UNKNOWN"


def _excursions_r(direction: str, fill: float, risk: float, high: float, low: float):
    """(best, worst) excursion in R multiples of the initial risk, direction-aware; None if untracked."""
    if risk <= 0 or fill <= 0 or high <= 0 or low <= 0:
        return None, None
    if direction == "BUY":
        return round((high - fill) / risk, 2), round((fill - low) / risk, 2)
    return round((fill - low) / risk, 2), round((high - fill) / risk, 2)


def _loss_cause(pnl: float, gross: Optional[float], exit_class: str,
                slip_r: Optional[float], fav_r: Optional[float]) -> Optional[str]:
    """Why a losing trade lost. None for non-losers."""
    if pnl >= 0:
        return None
    if gross is not None and gross >= 0:
        return "COST_ONLY"
    if slip_r is not None and slip_r > _SLIPPAGE_R:
        return "ENTRY_SLIPPAGE"
    if exit_class == "REPLACEMENT":
        return "SWAPPED_OUT"
    if fav_r is None:
        return "NO_EXCURSION_DATA"
    if fav_r >= _GAVE_BACK_R:
        return "GAVE_BACK_GAIN"
    if fav_r < _NEVER_GREEN_R:
        return "NEVER_WENT_GREEN"
    return "CHOPPED"


def record_exit(
    rec: Any,                       # OrderRecord instance
    exit_price: float,
    pnl: float,
    reason: str,
    trading_date: Optional[str] = None,
) -> None:
    """
    Append one exit analytics record.  Called from close_position().
    rec is an OrderRecord; all fields accessed via getattr for safety.
    """
    try:
        today = trading_date or date.today().isoformat()
        entry     = float(getattr(rec, "entry_price", 0) or 0)
        target    = float(getattr(rec, "target", 0) or 0)
        stop      = float(getattr(rec, "stop_loss", 0) or 0)
        direction = str(getattr(rec, "direction", "BUY") or "BUY").upper()
        strategy  = str(getattr(rec, "strategy", "") or "")
        symbol    = str(getattr(rec, "symbol", "") or "")
        qty       = int(getattr(rec, "quantity", 0) or 0)
        placed_at = getattr(rec, "placed_at", None)
        closed_at = datetime.now(timezone.utc)

        # Holding duration in minutes. placed_at is a naive local (IST) time, so compare with local
        # now; comparing with UTC made every value 330 minutes too small (negative for same-day trades).
        holding_mins: Optional[float] = None
        if placed_at is not None:
            try:
                _placed = placed_at.replace(tzinfo=None) if getattr(placed_at, "tzinfo", None) else placed_at
                holding_mins = round((datetime.now() - _placed).total_seconds() / 60.0, 1)
            except Exception:
                pass

        # Actual return % based on actual fill price
        fill_price = float(getattr(rec, "actual_fill_price", 0) or 0) or entry
        actual_ret_pct: Optional[float] = None
        if fill_price > 0:
            if direction == "BUY":
                actual_ret_pct = round((exit_price / fill_price - 1.0) * 100.0, 4)
            else:
                actual_ret_pct = round((fill_price / exit_price - 1.0) * 100.0, 4) \
                    if exit_price > 0 else None

        # Target vs stop distance
        target_dist_pct: Optional[float] = None
        stop_dist_pct:   Optional[float] = None
        if entry > 0:
            if target > 0:
                target_dist_pct = round(abs(target - entry) / entry * 100.0, 4)
            if stop > 0:
                stop_dist_pct = round(abs(entry - stop) / entry * 100.0, 4)

        exit_class = _classify_exit(reason, pnl, entry, target, direction)

        # Why-it-failed fields. Risk is measured from the initial stop (the stop may have been trailed).
        init_stop = float(getattr(rec, "initial_stop_loss", 0) or 0) or stop
        risk = abs(fill_price - init_stop) if init_stop > 0 and fill_price > 0 else 0.0
        high = float(getattr(rec, "mfe_price", 0) or 0)
        low = float(getattr(rec, "mae_price", 0) or 0)
        fav_r, adv_r = _excursions_r(direction, fill_price, risk, high, low)
        sig_entry = float(getattr(rec, "signal_entry_price", 0) or 0)
        slip_r: Optional[float] = None
        if sig_entry > 0 and risk > 0 and fill_price > 0:
            slip_r = round(((fill_price - sig_entry) if direction == "BUY" else (sig_entry - fill_price)) / risk, 2)
        gross: Optional[float] = None
        if fill_price > 0 and exit_price > 0 and qty:
            gross = round(((exit_price - fill_price) if direction == "BUY" else (fill_price - exit_price)) * qty, 2)
        loss_cause = _loss_cause(pnl, gross, exit_class, slip_r, fav_r)
        result_r = round(pnl / (risk * qty), 2) if risk > 0 and qty else None

        row: Dict[str, Any] = {
            "ts_utc":           closed_at.isoformat(),
            "trading_date":     today,
            "order_id":         str(getattr(rec, "order_id", "") or ""),
            "opportunity_id":   str(getattr(rec, "opportunity_id", "") or ""),
            "symbol":           symbol,
            "strategy":         strategy,
            "direction":        direction,
            "regime":           str(getattr(rec, "signal_regime", "") or ""),
            "entry_price":      entry,
            "actual_fill_price": fill_price,
            "exit_price":       exit_price,
            "quantity":         qty,
            "stop_loss":        stop,
            "target":           target,
            "pnl":              round(pnl, 2),
            "actual_ret_pct":   actual_ret_pct,
            "target_dist_pct":  target_dist_pct,
            "stop_dist_pct":    stop_dist_pct,
            "holding_mins":     holding_mins,
            "close_reason":     reason,
            "exit_class":       exit_class,
            "confidence_score": float(getattr(rec, "confidence_score", 0) or 0),
            "gross_pnl":        gross,
            "result_r":         result_r,
            "best_excursion_r": fav_r,
            "worst_excursion_r": adv_r,
            "entry_slippage_r": slip_r,
            "loss_cause":       loss_cause,
            "no_lookahead":     True,
            "broker_calls":     0,
        }

        _ANALYTICS_DIR.mkdir(parents=True, exist_ok=True)
        out_path = _ANALYTICS_DIR / f"exit_analytics_{today}.jsonl"
        with out_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, default=str) + "\n")

    except Exception as exc:
        log.debug("[ExitAnalytics] record_exit failed: %s", exc)


def summarize_loss_causes(days: int = 14, directory: Optional[Path] = None) -> Dict[str, Any]:
    """Count losing trades by cause (overall and per strategy) over the last `days` days. Never raises."""
    try:
        base = Path(directory) if directory else _ANALYTICS_DIR
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        rows = []
        for f in sorted(base.glob("exit_analytics_*.jsonl")):
            if f.stem[-10:] < cutoff:
                continue
            for line in f.read_text(encoding="utf-8").splitlines():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        losers = [r for r in rows if r.get("loss_cause")]
        by_cause: Dict[str, int] = {}
        by_strategy: Dict[str, Dict[str, int]] = {}
        for r in losers:
            by_cause[r["loss_cause"]] = by_cause.get(r["loss_cause"], 0) + 1
            s = by_strategy.setdefault(r.get("strategy", ""), {})
            s[r["loss_cause"]] = s.get(r["loss_cause"], 0) + 1
        return {"window_days": days, "trades": len(rows), "losers": len(losers),
                "by_cause": dict(sorted(by_cause.items(), key=lambda kv: -kv[1])), "by_strategy": by_strategy}
    except Exception as exc:
        log.debug("[ExitAnalytics] summarize failed: %s", exc)
        return {"window_days": days, "trades": 0, "losers": 0, "by_cause": {}, "by_strategy": {}}
