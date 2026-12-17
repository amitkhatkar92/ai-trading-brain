"""Momentum sleeve: the one daily-bar edge that survived testing, traded small and live.

Evidence (production data 2024-09..2026-12, point-in-time top-500 universe, net of a 0.35% delivery
round trip, 20-session hold, entry at the next open):
  * top-quintile 250-day momentum, stop-free:  +1.88% per trade; universe mean +0.26%; both halves positive
  * stops cost return monotonically: 20% stop +1.67%, 15% +1.40%, 12% +1.18%, 10% +0.99%, 7% +0.69%
  * within the quintile the highest-momentum names did best (top 2 +9.6%, ranks 3-4 +3.4%, random +1.6%;
    only about 13 independent formations, so treat as direction of evidence, not as a measured edge)
  * high-ADV and low-volatility selection rules did worse than random
Caveats that stay open: one market regime, weak in falling markets, small independent sample. The
forward ledger (momentum_book.py, decision after 60 formation dates) is the real test; this sleeve is
how its execution cost, slippage and gaps get measured with real money at a size that cannot hurt.

Rule: hold at most MAX_NAMES names, the highest-momentum names of the latest ranks, bought at the first
cycle inside the entry window, each held HOLD_SESSIONS sessions (OrderManager carry budget), protected by
a disaster stop only. No target, no early-loss or time-stale exits, no breakeven or trailing stop.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger(__name__)

STRATEGY_NAME = "Momentum_Positional"
ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data" / "positional_research"
RANKS_FILE = "latest_ranks.json"
STATE_FILE = "sleeve_state.json"

MAX_NAMES = int(os.getenv("MOMENTUM_MAX_NAMES", 2))   # sleeve capacity (own lane, not part of MAX_POSITIONS); raising it is a risk-limit decision
NOTIONAL_INR = float(os.getenv("MOMENTUM_NOTIONAL_INR", 4500))   # per name; about 9% of Rs 50k
STOP_PCT = 0.12                # disaster stop (see evidence above: wider is better, risk bounds it)
TARGET_PCT = 0.60              # effectively none; keeps the risk/reward gate satisfied
HOLD_SESSIONS = 20
MAX_RANKS_AGE_DAYS = 4
ENTRY_NOT_BEFORE = (10, 0)
ENTRY_NOT_AFTER = (11, 30)
MAX_ENTRY_GAP_PCT = 8.0        # skip a name already this far from the prior close
CONFIDENCE = 7.0               # RiskManagerAI/DecisionEngine floor is 6.5; the pick is rule-based, not scored
SHADOW_NEXT = 3                # the next names in rank are logged to the shadow bench for comparison
RISK_CAP_INR = float(os.getenv("MOMENTUM_MAX_OPEN_RISK_INR", 600 * MAX_NAMES))   # sleeve's own open-risk cap (about 12% of up to 4.95k per name)


def enabled() -> bool:
    return os.getenv("ENABLE_MOMENTUM_SLEEVE", "true").lower() == "true"


# Pre-registered failure rule (research_governance/experiments.json, momentum_sleeve_live): after this many
# closed sleeve trades, a mean net result at or below -1% of the notional per trade stops NEW entries.
FAIL_MIN_TRADES = 10
FAIL_MEAN_PCT_OF_NOTIONAL = -1.0


def closed_sleeve_pnls(rows: Optional[List[Dict[str, Any]]] = None) -> List[float]:
    try:
        if rows is None:
            from research_governance import scorecard as _rg
            rows = _rg._journal_rows()
        return [float(r["pnl"]) for r in sorted(rows, key=lambda r: r["trading_date"]) if r.get("strategy") == STRATEGY_NAME]
    except Exception:
        return []


def paused_by_evidence(rows: Optional[List[Dict[str, Any]]] = None) -> bool:
    """True once the sleeve's own closed trades meet the pre-registered failure rule. Open positions keep
    running to their normal exit; only new entries stop. Resume by clearing the trades from the journal view
    or setting MOMENTUM_IGNORE_FAIL_RULE=true after an owner review."""
    if os.getenv("MOMENTUM_IGNORE_FAIL_RULE", "false").lower() == "true":
        return False
    pnls = closed_sleeve_pnls(rows)
    if len(pnls) < FAIL_MIN_TRADES:
        return False
    if (sum(pnls) / len(pnls)) / NOTIONAL_INR * 100.0 > FAIL_MEAN_PCT_OF_NOTIONAL:
        return False
    # Evidence policy (2026-12-17): a poor mean alone is not enough; stop only when it is clearly below zero.
    try:
        from research_governance.evidence_policy import mean_verdict, may_act_negatively
        return may_act_negatively(mean_verdict([p / NOTIONAL_INR * 100.0 for p in pnls], 0.0, FAIL_MIN_TRADES))
    except Exception:
        return False


def is_sleeve(obj: Any) -> bool:
    """True for a signal flagged positional_sleeve or any order/signal carrying the strategy name."""
    return bool(getattr(obj, "positional_sleeve", False)) or getattr(obj, "strategy_name", getattr(obj, "strategy", "")) == STRATEGY_NAME


def target_quantity(price: float) -> int:
    """Whole shares for NOTIONAL_INR. A name priced a little above the notional still gets one share
    (within 10%); a dearer one is not affordable at this capital and the sleeve moves to the next rank."""
    if not price or price <= 0:
        return 0
    q = int(NOTIONAL_INR / price)
    if q == 0 and price <= NOTIONAL_INR * 1.10:
        q = 1
    return q


def _bare(symbol: str) -> str:
    return symbol.replace(".NS", "").replace(".BO", "").strip()


def load_ranks(data_dir: Path = DATA_DIR, today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    try:
        ranks = json.loads((data_dir / RANKS_FILE).read_text(encoding="utf-8"))
        age = ((today or date.today()) - date.fromisoformat(str(ranks["as_of"])[:10])).days
        return ranks if age <= MAX_RANKS_AGE_DAYS and ranks.get("names") else None
    except (OSError, ValueError, KeyError):
        return None


def _already_ran(trade_date: str, data_dir: Path) -> bool:
    try:
        return json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8")).get("trade_date") == trade_date
    except (OSError, ValueError):
        return False


def _mark_ran(trade_date: str, summary: Dict[str, Any], data_dir: Path) -> None:
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        tmp = data_dir / (STATE_FILE + ".tmp")
        tmp.write_text(json.dumps({"trade_date": trade_date, **summary}), encoding="utf-8")
        os.replace(tmp, data_dir / STATE_FILE)
    except OSError:
        pass


def _default_prices(symbols: List[str]) -> Dict[str, float]:
    from opportunity_engine.equity_scanner_ai import _do_fetch_prices
    return _do_fetch_prices(symbols)


def _sector(symbol: str) -> str:
    try:
        from selection_engine.live import _sector_map
        return _sector_map().get(_bare(symbol)) or symbol
    except Exception:
        return symbol


def build_signal(entry: Dict[str, Any], price: float):
    """One sleeve pick as a TradeSignal: BUY, delivery, fixed notional, disaster stop, no real target."""
    from models.trade_signal import SignalDirection, SignalStrength, SignalType, TradeSignal
    sym = entry["symbol"]
    stop, target = round(price * (1 - STOP_PCT), 2), round(price * (1 + TARGET_PCT), 2)
    qty = target_quantity(price)
    if qty <= 0 or stop <= 0:
        return None
    atr = price * 0.025
    sig = TradeSignal(
        symbol=sym, direction=SignalDirection.BUY, signal_type=SignalType.EQUITY, strength=SignalStrength.MODERATE,
        entry_price=price, stop_loss=stop, target_price=target, quantity=qty,
        strategy_name=STRATEGY_NAME, confidence=CONFIDENCE, source_agent="MomentumSleeveBridge", atr=atr,
        adv_crore=float(entry.get("adv_cr", 0.0)),
        entry_zone_low=round(price * 0.995, 2), entry_zone_high=round(price * 1.005, 2),
        scanner_score=round(float(entry.get("mom", 0.0)), 4),
        notes=f"momentum250={entry.get('mom')} hold={HOLD_SESSIONS}s", price_is_live=True, positional_sleeve=True,
    )
    sig.sector = _sector(sym)     # CorrelationEngine caps a sector at two names; an unclassified name is its own bucket
    return sig


def run_momentum_sleeve_bridge(order_manager: Any = None, now: Optional[datetime] = None,
                               data_dir: Path = DATA_DIR,
                               price_fetcher: Optional[Callable[[List[str]], Dict[str, float]]] = None) -> List[Any]:
    """Signals for the sleeve's free slots, once per trading day inside the entry window. Never raises."""
    try:
        if not enabled():
            return []
        if paused_by_evidence():
            log.warning("[MomentumSleeve] paused: closed sleeve trades meet the pre-registered failure rule.")
            return []
        now = now or datetime.now()
        if not (ENTRY_NOT_BEFORE <= (now.hour, now.minute) <= ENTRY_NOT_AFTER):
            return []
        trade_date = now.date().isoformat()
        if _already_ran(trade_date, data_dir):
            return []
        ranks = load_ranks(data_dir, now.date())
        if not ranks:
            log.warning("[MomentumSleeve] no fresh ranks for %s — no signals.", trade_date)
            return []
        open_orders = list(order_manager.get_open_orders()) if order_manager is not None else []
        held_sleeve = {_bare(o.symbol) for o in open_orders if getattr(o, "strategy", "") == STRATEGY_NAME}
        held_any = {_bare(o.symbol) for o in open_orders}
        slots = MAX_NAMES - len(held_sleeve)
        names = [n for n in ranks["names"] if n["symbol"] not in held_any and target_quantity(float(n["close"])) > 0]
        if slots <= 0 or not names:
            _mark_ran(trade_date, {"signals": 0, "reason": "no free slot" if slots <= 0 else "no affordable names"}, data_dir)
            return []
        pool = names[:slots + 4]          # a few spare ranks in case a price is missing or has gapped
        prices = (price_fetcher or _default_prices)([n["symbol"] for n in pool])
        signals: List[Any] = []
        used = 0
        for n in pool:
            if len(signals) >= slots:
                break
            used += 1
            price = prices.get(n["symbol"])
            if not price or price <= 0:
                continue
            if abs(price / float(n["close"]) - 1.0) * 100.0 > MAX_ENTRY_GAP_PCT:
                log.info("[MomentumSleeve] skip %s: price %.2f is >%.0f%% from the prior close.", n["symbol"], price, MAX_ENTRY_GAP_PCT)
                continue
            if target_quantity(float(price)) <= 0:
                continue
            sig = build_signal(n, float(price))
            if sig is not None:
                signals.append(sig)
        nxt = pool[used:used + SHADOW_NEXT] or names[len(pool):len(pool) + SHADOW_NEXT]
        try:
            from shadow_bench.bench import log_shadow
            for n in nxt:
                p = prices.get(n["symbol"]) or n["close"]
                log_shadow("momentum_ranks_next", n["symbol"], "BUY", p, meta={"mom": n["mom"], "as_of": ranks["as_of"]})
        except Exception:
            pass
        if signals or any(prices.values()):          # a total price-feed failure is retried next cycle
            _mark_ran(trade_date, {"signals": len(signals), "picks": [s.symbol for s in signals], "as_of": ranks["as_of"]}, data_dir)
        log.info("[MomentumSleeve] trade_date=%s slots=%d signals=%d held=%s as_of=%s", trade_date, slots, len(signals),
                 sorted(held_sleeve), ranks["as_of"])
        return signals
    except Exception as exc:
        log.warning("[MomentumSleeve] failed, returning no signals: %s", exc, exc_info=True)
        return []
