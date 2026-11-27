"""Live consumers of the selection engine: the scanner gate and the signal bridge.

Gate    every signal the scanner produces is checked against the prior-close ranks. A BUY on a
        name predicted weak (or extremely large-moving), or a SHORT on a name predicted strong,
        is vetoed. Each decision is logged and later resolved against the next session; if the
        vetoed names turn out to do better than the passed ones the gate stops enforcing itself.
Bridge  the engine's own picks become real TradeSignals at the first cycle inside the entry
        window, sized by the allocation state of each side. They carry `selection_engine=True`,
        which routes them through an isolated capacity lane in the orchestrator.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from selection_engine import settings as S
from selection_engine.ranking import load_ranks
from selection_engine.scorecard import gate_enforced, load_allocation, log_gate_decision

log = logging.getLogger(__name__)

_RANKS_CACHE: Dict[str, Any] = {"at": 0.0, "ranks": None, "dir": None}
_LOGGED: set = set()


def _bare(symbol: str) -> str:
    return symbol.replace(".NS", "").replace(".BO", "").strip()


def _sector_map(db_path: Path = S.DB_PATH) -> Dict[str, str]:
    """bare symbol -> sector from the OIOS universe table; empty on any problem."""
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute("SELECT symbol, sector FROM universe_stocks WHERE sector IS NOT NULL").fetchall()
        finally:
            con.close()
        return {_bare(s): str(sec) for s, sec in rows if sec and str(sec).upper() != "UNKNOWN"}
    except Exception:
        return {}


def latest_ranks(data_dir: Path = S.DATA_DIR, today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Newest ranks, cached for five minutes; None if missing or older than MAX_RANKS_AGE_DAYS."""
    now = time.monotonic()
    if _RANKS_CACHE["ranks"] is not None and _RANKS_CACHE["dir"] == str(data_dir) and now - _RANKS_CACHE["at"] < 300:
        ranks = _RANKS_CACHE["ranks"]
    else:
        ranks = load_ranks(data_dir=data_dir)
        _RANKS_CACHE.update(at=now, ranks=ranks, dir=str(data_dir))
    if not ranks:
        return None
    age = ((today or date.today()) - date.fromisoformat(ranks["as_of"])).days
    return ranks if age <= S.MAX_RANKS_AGE_DAYS else None


def gate_decision(symbol: str, direction: str, ranks: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Would the gate veto this signal? Pure: no logging, no enforcement state."""
    entry = (ranks or {}).get("names", {}).get(_bare(symbol))
    if entry is None:
        return {"would_veto": False, "reason": "NOT_RANKED"}
    d, m = entry["dir"], entry["mag"]
    direction_active = bool(ranks.get("direction_active"))
    reason = None
    if direction == "BUY":
        if direction_active and d < S.GATE_BUY_MIN_DIR_RANK:
            reason = "WEAK_DIRECTION_RANK"
        elif m >= S.GATE_BUY_MAX_MAG_RANK:
            reason = "EXTREME_SIZE_RANK"
    elif direction == "SHORT":
        if direction_active and d > S.GATE_SHORT_MAX_DIR_RANK:
            reason = "STRONG_DIRECTION_RANK"
    return {"would_veto": reason is not None, "reason": reason or "PASS", "dir_rank": d, "mag_rank": m,
            "as_of": ranks.get("as_of")}


def apply_scanner_gate(sig: Any, symbol: str, reason: str,
                       data_dir: Path = S.DATA_DIR) -> Tuple[Any, str]:
    """Annotate a scanner signal with its ranks and veto it if the gate says so. Never raises."""
    try:
        from config import ENABLE_SELECTION_ENGINE_GATE
        if not ENABLE_SELECTION_ENGINE_GATE:
            return sig, reason
        direction = getattr(sig.direction, "value", str(sig.direction))
        if direction not in ("BUY", "SHORT"):
            return sig, reason
        ranks = latest_ranks(data_dir)
        decision = gate_decision(symbol, direction, ranks)
        if decision["reason"] == "NOT_RANKED":
            return sig, reason
        sig.selection_dir_rank, sig.selection_mag_rank = decision["dir_rank"], decision["mag_rank"]
        key = (date.today().isoformat(), _bare(symbol), direction)
        if key not in _LOGGED:
            _LOGGED.add(key)
            log_gate_decision({"date": key[0], "symbol": key[1], "direction": direction,
                               "vetoed": decision["would_veto"], "reason": decision["reason"],
                               "dir_rank": decision["dir_rank"], "mag_rank": decision["mag_rank"],
                               "price": float(getattr(sig, "entry_price", 0.0) or 0.0)}, data_dir)
        if decision["would_veto"] and gate_enforced(data_dir) and getattr(sig, "strategy_name", "") != S.STRATEGY_NAME:
            log.info("[SelectionGate] VETO %s %s — %s (dir=%.2f mag=%.2f)", direction, symbol,
                     decision["reason"], decision["dir_rank"], decision["mag_rank"])
            return None, f"selection_gate_{decision['reason'].lower()}"
    except Exception as exc:
        log.debug("[SelectionGate] skipped: %s", exc)
    return sig, reason


# ── bridge ───────────────────────────────────────────────────────────────────

def _state_path(data_dir: Path) -> Path:
    return data_dir / "bridge_state.json"


def _already_ran(trade_date: str, data_dir: Path) -> bool:
    try:
        return json.loads(_state_path(data_dir).read_text(encoding="utf-8")).get("trade_date") == trade_date
    except (OSError, json.JSONDecodeError):
        return False


def _mark_ran(trade_date: str, summary: Dict[str, Any], data_dir: Path) -> None:
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        tmp = _state_path(data_dir).with_suffix(".tmp")
        tmp.write_text(json.dumps({"trade_date": trade_date, **summary}), encoding="utf-8")
        os.replace(tmp, _state_path(data_dir))
    except OSError:
        pass


def _default_prices(symbols: List[str]) -> Dict[str, float]:
    from opportunity_engine.equity_scanner_ai import _do_fetch_prices
    return _do_fetch_prices(symbols)


def latest_price(symbol: str) -> Optional[float]:
    """Live last price for one name, or None. Goes through the batch quote path the scanner uses,
    which resolves the whole expanded universe (single get_quote only knows ~90 hand-mapped names
    and otherwise falls to Yahoo). Does not touch the scanner's caches."""
    try:
        from data_feeds import get_feed_manager
        sym = f"{_bare(symbol)}.NS"
        q = get_feed_manager().get_multiple_quotes([sym]).get(sym)
        ltp = float(getattr(q, "ltp", 0.0) or 0.0)
        return ltp if ltp > 0 else None
    except Exception:
        return None


def build_signal(symbol: str, side: str, entry: Dict[str, Any], price: float, rr: float = S.TARGET_RR):
    """One engine pick as a TradeSignal. side is 'SHORT' or 'LONG'."""
    from models.trade_signal import SignalDirection, SignalStrength, SignalType, TradeSignal
    atr = max(float(entry["atr14"]) * price, price * 0.005)
    stop_dist = min(max(S.STOP_ATR_MULT * atr, price * S.STOP_MIN_PCT), price * S.STOP_MAX_PCT)
    if side == "SHORT":
        direction, stop, target = SignalDirection.SHORT, round(price + stop_dist, 2), round(price - rr * stop_dist, 2)
        edge = entry["mag"] - entry["dir"]
    else:
        direction, stop, target = SignalDirection.BUY, round(price - stop_dist, 2), round(price + rr * stop_dist, 2)
        edge = entry["mag"] + entry["dir"]
    if target <= 0 or stop <= 0:
        return None
    confidence = round(min(S.CONFIDENCE_BASE + max(edge, 0.0) * 0.4, S.CONFIDENCE_MAX), 2)
    return TradeSignal(
        symbol=symbol, direction=direction, signal_type=SignalType.EQUITY, strength=SignalStrength.MODERATE,
        entry_price=price, stop_loss=stop, target_price=target, quantity=1,
        strategy_name=S.STRATEGY_NAME, confidence=confidence,
        source_agent="SelectionEngineBridge", atr=atr, adv_crore=float(entry.get("adv_cr", 0.0)),
        entry_zone_low=round(max(0.0, price - atr * 0.10), 2), entry_zone_high=round(price + atr * 0.10, 2),
        scanner_score=round(edge, 4), notes=f"selection_engine_{side.lower()} dir={entry['dir']:.2f} mag={entry['mag']:.2f}",
        price_is_live=True, selection_engine=True, intraday_only=True,
        selection_dir_rank=entry["dir"], selection_mag_rank=entry["mag"],
    )


def run_selection_live_bridge(snapshot: Any = None, now: Optional[datetime] = None,
                              data_dir: Path = S.DATA_DIR,
                              price_fetcher: Optional[Callable[[List[str]], Dict[str, float]]] = None) -> List[Any]:
    """Build today's engine signals once, inside the entry window. Never raises."""
    try:
        import config
        if not getattr(config, "ENABLE_SELECTION_ENGINE_BRIDGE", True):
            return []
        now = now or datetime.now()
        if not (S.ENTRY_NOT_BEFORE <= (now.hour, now.minute) <= S.ENTRY_NOT_AFTER):
            return []
        trade_date = now.date().isoformat()
        if _already_ran(trade_date, data_dir):
            return []
        ranks = load_ranks(data_dir=data_dir)
        if not ranks or ranks.get("trade_date") != trade_date:
            log.warning("[SelectionBridge] no ranks built for %s (latest: %s) — no signals.",
                        trade_date, (ranks or {}).get("trade_date"))
            return []
        alloc = load_allocation(data_dir)
        picks: List[Tuple[str, str]] = []
        for side, key in (("SHORT", "final_down"), ("LONG", "final_up")):
            n = int(alloc.get(side, {}).get("n_picks", 0))
            picks += [(side, sym) for sym in ranks.get(key, [])[:n]]
        if not picks:
            _mark_ran(trade_date, {"signals": 0, "reason": "no side allocated", "allocation":
                                   {s: v.get("state") for s, v in alloc.items()}}, data_dir)
            return []
        prices = (price_fetcher or _default_prices)([sym for _, sym in picks])
        sectors = _sector_map()
        signals = []
        for side, sym in picks:
            entry, price = ranks["names"].get(sym), prices.get(sym)
            if not entry or not price or price <= 0:
                continue
            if abs(price / float(entry["close"]) - 1.0) * 100.0 > S.MAX_ENTRY_GAP_PCT:
                log.info("[SelectionBridge] skip %s: price %.2f is >%.0f%% from the prior close.", sym, price, S.MAX_ENTRY_GAP_PCT)
                continue
            sig = build_signal(sym, side, entry, float(price))
            if sig is not None:
                # CorrelationEngine caps a sector at two names; an unclassified name must not share a bucket
                sig.sector = sectors.get(_bare(sym)) or sym
                signals.append(sig)
        if signals or any(prices.values()):          # a total price-feed failure is retried next cycle
            _mark_ran(trade_date, {"signals": len(signals), "picks": [f"{s}:{y}" for s, y in picks],
                                   "allocation": {s: v.get("state") for s, v in alloc.items()}}, data_dir)
        log.info("[SelectionBridge] trade_date=%s picks=%d signals=%d allocation=%s", trade_date, len(picks),
                 len(signals), {s: v.get("state") for s, v in alloc.items()})
        return signals
    except Exception as exc:
        log.warning("[SelectionBridge] failed, returning no signals: %s", exc, exc_info=True)
        return []
