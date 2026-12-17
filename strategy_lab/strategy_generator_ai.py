"""
Strategy Generator AI — Layer 4 Agent 1
=========================================
Assigns the optimal trading strategy to each signal based on the current
market regime, volatility environment, and signal characteristics.

Strategy catalogue:
  1. Breakout Strategy        — BULL_TREND + volume breakout
  2. Momentum Strategy        — BULL_TREND + RSI continuation
  3. Mean Reversion           — RANGE_MARKET + RSI extremes
  4. Options Spread (Bull CS) — BULL_TREND + options signal
  5. Iron Condor              — RANGE_MARKET + low IV
  6. Hedging Model            — BEAR_MARKET / VOLATILE
"""

from __future__ import annotations
import json
import os
from typing import Any, Dict, List, Optional, Set

from models.market_data  import MarketSnapshot, RegimeLabel, VolatilityLevel
from models.trade_signal import TradeSignal, SignalDirection, SignalType
from models.agent_output import AgentOutput
from utils import get_logger

log = get_logger(__name__)

EVOLVED_STRATEGIES_PATH = os.path.join(
    os.path.dirname(__file__), "..", "data", "evolved_strategies.json"
)

# ── Strategy parameter library (tuned by StrategyEvolutionAI) ──────────────
# Asymmetric payoff philosophy: every strategy targets at least 2:1 R:R.
# At 2:1, only 33% win rate is needed to break even.
# Strategies below 2.0 must rely on high frequency or premium capture.
STRATEGY_PARAMS = {
    "Breakout_Volume":        {"min_rr": 2.5, "max_loss_pct": 0.02},   # trend explosions → aim for fat tail
    "Momentum_Retest":        {"min_rr": 2.0, "max_loss_pct": 0.025},  # was 1.8
    "Trend_Pullback":         {"min_rr": 2.5, "max_loss_pct": 0.02},   # ATR-based pullback inside trend
    "Mean_Reversion":         {"min_rr": 2.0, "max_loss_pct": 0.015},  # was 1.5
    "Bull_Call_Spread":       {"min_rr": 2.0, "max_loss_pct": 0.01},   # was 1.5
    "Bear_Put_Spread":        {"min_rr": 2.0, "max_loss_pct": 0.01},   # mirrors Bull_Call_Spread — was missing, caused silent StrategyLab mislabel to Hedging_Model
    "Iron_Condor_Range":      {"min_rr": 1.5, "max_loss_pct": 0.01},   # premium income — needs consistency
    "Hedging_Model":          {"min_rr": 1.5, "max_loss_pct": 0.02},   # was 1.0 — hedges must still pay
    "Short_Straddle_IV_Spike":{"min_rr": 1.5, "max_loss_pct": 0.015},
    "Long_Straddle_Pre_Event":{"min_rr": 2.5, "max_loss_pct": 0.02},   # event plays → fat tail
    "Futures_Basis_Arb":      {"min_rr": 1.2, "max_loss_pct": 0.005},  # arb — tight spreads
    "ETF_NAV_Arb":            {"min_rr": 1.2, "max_loss_pct": 0.003},  # arb — tight spreads
    # Volatile-regime equity strategies — balanced: lowered rr bars allow 1-3 trades/day
    # while keeping meaningful asymmetry (2.5:1 and 2.0:1 still require more winners than losers)
    "Equity_Breakout":        {"min_rr": 2.5, "max_loss_pct": 0.015},  # balanced: was 3.0
    "Equity_Retest":          {"min_rr": 2.0, "max_loss_pct": 0.015},  # balanced: was 2.5
    # DTA-GAP-CONTINUATION-001: registered so a real, held, volume-confirmed
    # gap signal (equity_scanner_ai.py Setup 0) keeps its own identity through
    # StrategyLab instead of being silently relabeled by auto-assign (same
    # precedent as Bear_Put_Spread's prior missing-entry fix).
    "Gap_Continuation":       {"min_rr": 2.0, "max_loss_pct": 0.015},
    # V3 Mover Discovery live bridge (opportunity_engine/v3_live_bridge.py) —
    # registered for the same reason as Gap_Continuation/Bear_Put_Spread above.
    "V3_Mover_Discovery":     {"min_rr": 2.0, "max_loss_pct": 0.015},
    # DTA-SELECTION-ENGINE-001: without an entry here StrategyLab relabelled engine signals
    # to Mean_Reversion (auto-disabled) or Momentum_Retest, losing their identity.
    "Selection_Engine":       {"min_rr": 2.0, "max_loss_pct": 0.015},
    # DTA-MOMENTUM-SLEEVE-001: same reason; the sleeve's 12% disaster stop is deliberately wide.
    "Momentum_Positional":    {"min_rr": 2.0, "max_loss_pct": 0.12},
}

# Minimum confidence (0–10) required for equity signals in volatile regime.
# Balanced: 6.8 — modestly above the DecisionEngine default of 6.5 (was 7.0).
VOLATILE_EQUITY_MIN_CONFIDENCE: float = 6.8


def classify_rejection_reason(
    signal_type: str,
    direction: str,
    confidence: float,
    strategy_name: str,
    risk_reward_ratio: float,
    min_rr: float,
    cycle_regime: str,
    disabled_strategies: Set[str],
) -> str:
    """
    Evidence-labeling helper (observability only): attributes which gate in
    `_assign()` caused a signal to be dropped, checked in the exact same
    order `_assign()` itself evaluates them, so downstream rejection-outcome
    tracking (analysis/rejection_tracker.py) can measure per-gate accuracy
    instead of lumping every drop into one generic "ASSIGN_REJECTED" bucket.
    Never changes which signals are dropped -- pure post-hoc labeling.
    """
    # DTA-FORENSIC-AUDIT-001: knowledge_referred signals are NEVER rejected
    # by StrategyLab -- _assign() returns None for them purely to preserve
    # KDA-only routing (DTA-SYSTEM-019/020), not because a gate fired. Must
    # be checked FIRST, mirroring _assign()'s own gate order, so these are
    # never mislabeled "ASSIGN_REJECTED" (a real reject) in rejection_audit.db.
    if strategy_name == "knowledge_referred":
        return "KDA_ONLY_ROUTED"
    if cycle_regime == "BEAR_MARKET" and signal_type == "equity" and direction == "BUY":
        return "BEAR_MARKET_BUY_REJECTED"
    if risk_reward_ratio < min_rr:
        return f"RR_{risk_reward_ratio:.1f}_below_min_{min_rr:.1f}"
    if (cycle_regime == "VOLATILE" and strategy_name in ("Equity_Breakout", "Equity_Retest")
            and confidence < VOLATILE_EQUITY_MIN_CONFIDENCE):
        return "VOLATILE_LOW_CONFIDENCE_REJECTED"
    if strategy_name in disabled_strategies:
        return "STRATEGY_DISABLED"
    return "ASSIGN_REJECTED"



class StrategyGeneratorAI:
    """
    Maps each TradeSignal to the most appropriate strategy,
    guided by the current market regime.

    On startup, loads any approved evolved variants from
    data/evolved_strategies.json and registers them so that
    signals can be assigned to them instead of the base strategy.

    When a MetaStrategyController is provided, only strategies
    that are both regime-appropriate AND pass quality gates are
    eligible for assignment.
    """

    def __init__(self, meta_controller=None):
        self._meta = meta_controller   # MetaStrategyController | None
        self._load_evolved_strategies()
        log.info("[StrategyGeneratorAI] Initialised with %d strategies.",
                 len(STRATEGY_PARAMS))

    def _load_evolved_strategies(self):
        """Load approved evolved variants and add to STRATEGY_PARAMS."""
        if not os.path.exists(EVOLVED_STRATEGIES_PATH):
            return
        try:
            with open(EVOLVED_STRATEGIES_PATH, "r", encoding="utf-8") as f:
                evolved = json.load(f)
            added = 0
            for name, params in evolved.items():
                if params.get("approved") and name not in STRATEGY_PARAMS:
                    from strategy_lab.evolved_filter import is_trusted
                    if not is_trusted(params):
                        continue
                    # Inherit min_rr and max_loss_pct from the base strategy,
                    # but honour any explicit values stored in the JSON first.
                    base = params.get("base_strategy", "Breakout_Volume")
                    base_params = STRATEGY_PARAMS.get(base, {"min_rr": 2.0, "max_loss_pct": 0.02})
                    STRATEGY_PARAMS[name] = {
                        "min_rr":         params.get("min_rr") or base_params["min_rr"],
                        "max_loss_pct":   params.get("max_loss_pct") or base_params["max_loss_pct"],
                        "base_strategy":  base,
                        "use_rsi_filter": params.get("use_rsi_filter", False),
                        "volume_ratio":   params.get("volume_ratio", 1.5),
                    }
                    added += 1
            if added:
                log.info("[StrategyGeneratorAI] Loaded %d evolved variants from disk.", added)
        except Exception as exc:
            log.warning("[StrategyGeneratorAI] Could not load evolved strategies: %s", exc)

    def assign_strategy(self, signals: List[TradeSignal],
                        snapshot: MarketSnapshot,
                        excluded_strategies: Optional[Set[str]] = None,
                        shm_ref=None) -> List[TradeSignal]:
        """
        Validates and/or overrides each signal's strategy_name based on regime.
        Re-calculates minimum required confidence.
        excluded_strategies: set of strategy names hard-blocked by SHM/PerfTracker.
        shm_ref: optional StrategyHealthMonitor instance for rich audit logging.
        """
        # Ask MetaStrategyController which strategies are live this cycle
        passing = set(STRATEGY_PARAMS.keys())   # default: all
        if excluded_strategies:
            passing -= excluded_strategies
        active: Set[str] | None = None
        if self._meta is not None:
            # passing = surviving strategies after exclusions
            active = self._meta.get_active_strategies(snapshot, passing)
            log.info("[StrategyGeneratorAI] MetaController active set (%d): %s",
                     len(active), ", ".join(sorted(active)))

        enriched: List[TradeSignal] = []
        for signal in signals:
            assigned = self._assign(signal, snapshot, active)
            if assigned:
                # DTA-EQUITY-STRATEGYLAB-OBSERVATION-001: StrategyLab is
                # observation-only for ALL signal types — SHM/PerfTracker
                # health status is recorded as context, never a blocking gate.
                # KDA is the sole authority on whether the trade proceeds.
                if excluded_strategies and assigned.strategy_name in excluded_strategies:
                    meta: Dict[str, Any] = {}
                    if shm_ref is not None:
                        meta = shm_ref.get_disable_metadata(assigned.strategy_name)
                    assigned.strategy_health_status = meta.get("reason", "SHM_EXCLUDED")
                    log.info(
                        "[StrategyObservation] %s  strategy=%s  reason=%s  wr=%.0f%%"
                        "  trades=%s  total_r=%s  — recorded only, forwarded to KDA",
                        assigned.symbol,
                        assigned.strategy_name,
                        meta.get("reason", "SHM_EXCLUDED"),
                        (meta.get("wr") or 0) * 100,
                        meta.get("at_trades", "?"),
                        f"{meta.get('total_r') or 0:.2f}",
                    )
                enriched.append(assigned)

        log.info("[StrategyGeneratorAI] %d/%d signals assigned strategies.",
                 len(enriched), len(signals))
        return enriched

    # ─────────────────────────────────────────────
    # PRIVATE
    # ─────────────────────────────────────────────

    def _assign(self, signal: TradeSignal,
                snapshot: MarketSnapshot,
                active: Optional[Set[str]] = None) -> TradeSignal | None:
        regime    = snapshot.regime
        vol_level = snapshot.volatility

        # ── Bear-market equity BUY: KDA-only decision, not a StrategyLab block ──
        # DTA-EQUITY-STRATEGYLAB-OBSERVATION-001 extension: previously a hard
        # reject; now recorded as an observation only and still forwarded, so
        # KDA (the sole knowledge-based final authority) weighs real evidence
        # instead of a rigid directional rule silently deciding for it.
        if (regime == RegimeLabel.BEAR_MARKET
                and signal.signal_type == SignalType.EQUITY
                and signal.direction == SignalDirection.BUY):
            signal.strategy_health_status = "BEAR_MARKET_BUY_OBSERVED"
            log.debug("[StrategyGeneratorAI] %s bear-market BUY — recorded only, "
                      "forwarded to KDA.", signal.symbol)

        # DTA-SYSTEM-020: knowledge_referred signals are KDA-only.
        # Returning None here preserves strategy_name = "knowledge_referred" on the
        # signal object so the KDA loop and Phase 2 merge can identify and route them.
        # They are intentionally excluded from enriched_signals (StrategyLab path).
        if getattr(signal, "strategy_name", "") == "knowledge_referred":
            log.debug("[StrategyGeneratorAI] %s strategy_name=knowledge_referred — "
                      "routing to KDA-only path (StrategyLab skipped).", signal.symbol)
            return None

        # ── Override strategy if already correctly named ──────────────
        if signal.strategy_name in STRATEGY_PARAMS:
            rr = signal.risk_reward_ratio
            # Upgrade to the best evolved variant the signal's R:R can actually satisfy.
            # IMPORTANT: pass rr so we never upgrade to a variant with min_rr > signal.rr.
            evolved = self._best_evolved_variant(signal.strategy_name, active,
                                                  min_signal_rr=rr)
            if evolved:
                signal.strategy_name = evolved
            # If MetaController says this strategy is inactive, record it as
            # context only — never a blocking gate (DTA-EQUITY-STRATEGYLAB-
            # OBSERVATION-001). KDA is the sole authority for every signal
            # type; StrategyLab's health judgement is observation-only.
            if active is not None and signal.strategy_name not in active:
                signal.strategy_health_status = "META_INACTIVE"
                log.debug("[StrategyGeneratorAI] %s strategy %s not in active set — "
                          "recorded only, still forwarded.",
                          signal.symbol, signal.strategy_name)
            # Validate R:R against whichever strategy (evolved or original) is selected.
            # Options/spread signals (Iron Condor, Short Straddle, Bull Call Spread) have
            # their own quality gates inside the OptionsOpportunityAI builder:
            #   • credit-to-width ratio ≥ IC_MIN_CREDIT_TO_WIDTH
            #   • chain quality score ≥ 0.5
            #   • leg OI ≥ MIN_TRADABLE_OI
            #   • DTE ≥ MIN_DTE_ENTRY
            #   • live chain required (SYNTHETIC_PENALTY blocks Black-Scholes signals)
            # The equity RR formula (reward/risk on entry/target/stop) does NOT apply
            # to premium-selling strategies where RR is structurally < 1.0 by design.
            params = STRATEGY_PARAMS[signal.strategy_name]
            if (signal.signal_type not in (SignalType.OPTIONS, SignalType.SPREAD)
                    and rr < params["min_rr"]):
                log.debug("[StrategyGeneratorAI] %s RR %.1f < min %.1f — skipped.",
                          signal.symbol, rr, params["min_rr"])
                return None
            # Volatile regime: KDA-only decision, not a StrategyLab block (same
            # DTA-EQUITY-STRATEGYLAB-OBSERVATION-001 extension as bear-market
            # above). Reduced sizing is still applied as a StrategyLab-level
            # risk margin even when confidence is low -- it is a safety measure,
            # not a gate.
            if (regime == RegimeLabel.VOLATILE
                    and signal.strategy_name in ("Equity_Breakout", "Equity_Retest")):
                if signal.confidence < VOLATILE_EQUITY_MIN_CONFIDENCE:
                    signal.strategy_health_status = "VOLATILE_LOW_CONFIDENCE_OBSERVED"
                    log.debug("[StrategyGeneratorAI] %s volatile equity low-confidence "
                              "(%.1f < %.1f) — recorded only, forwarded to KDA.",
                              signal.symbol, signal.confidence, VOLATILE_EQUITY_MIN_CONFIDENCE)
                signal.quantity = max(1, int(signal.quantity * 0.5))
                log.info("[StrategyGeneratorAI] Volatile regime: Equity strategies enabled "
                         "with reduced risk — %s qty halved.", signal.symbol)
            return signal

        # ── Auto-assign based on regime + signal type ─────────────────
        strategy = self._pick_strategy(signal, regime, vol_level, active)
        if strategy:
            signal.strategy_name = strategy
        else:
            # Fallback: if no strategy picked (active set empty or no match),
            # assign a safe default based on signal type
            if signal.signal_type == SignalType.EQUITY:
                signal.strategy_name = "Mean_Reversion"  # safest default for equities
            elif signal.signal_type in (SignalType.OPTIONS, SignalType.SPREAD):
                signal.strategy_name = "Bull_Call_Spread"
            else:
                signal.strategy_name = "Mean_Reversion"
            log.debug("[StrategyGeneratorAI] %s assigned fallback strategy %s.",
                     signal.symbol, signal.strategy_name)
        # Volatile regime: KDA-only decision, not a StrategyLab block (same
        # DTA-EQUITY-STRATEGYLAB-OBSERVATION-001 extension as bear-market above).
        if (regime == RegimeLabel.VOLATILE
                and signal.strategy_name in ("Equity_Breakout", "Equity_Retest")):
            if signal.confidence < VOLATILE_EQUITY_MIN_CONFIDENCE:
                signal.strategy_health_status = "VOLATILE_LOW_CONFIDENCE_OBSERVED"
                log.debug("[StrategyGeneratorAI] %s volatile equity low-confidence "
                          "(%.1f < %.1f) — recorded only, forwarded to KDA.",
                          signal.symbol, signal.confidence, VOLATILE_EQUITY_MIN_CONFIDENCE)
            signal.quantity = max(1, int(signal.quantity * 0.5))
            log.info("[StrategyGeneratorAI] Volatile regime: Equity strategies enabled "
                     "with reduced risk — %s qty halved.", signal.symbol)
        return signal

    def _pick_strategy(self, signal: TradeSignal,
                       regime: RegimeLabel,
                       vol: VolatilityLevel,
                       active: Optional[Set[str]] = None) -> str:
        """Pick best regime-appropriate strategy that is also in the active set."""

        rr = signal.risk_reward_ratio

        def _choose(candidates: List[str]) -> str:
            """Return first candidate that is in the active set, or first if no filter."""
            for c in candidates:
                if active is None or c in active:
                    return c
            return ""

        # Prefer approved evolved variants over base strategies
        if regime in (RegimeLabel.BULL_TREND,):
            if signal.signal_type == SignalType.EQUITY:
                evolved = self._best_evolved_variant("Breakout_Volume", active,
                                                      min_signal_rr=rr)
                return evolved or _choose(["Breakout_Volume"])
            elif signal.signal_type in (SignalType.OPTIONS, SignalType.SPREAD):
                return _choose(["Bull_Call_Spread"])

        elif regime == RegimeLabel.RANGE_MARKET:
            if signal.signal_type == SignalType.EQUITY:
                # Diversify range-market equity strategy by signal characteristics
                # (fix for backlog #12 — Mean_Reversion was dominating all signals).
                if (signal.direction == SignalDirection.BUY
                        and signal.strength.value == "strong"):
                    # Strong-volume breakout near top of range → Breakout_Volume
                    evolved = self._best_evolved_variant("Breakout_Volume", active,
                                                          min_signal_rr=rr)
                    return evolved or _choose(["Breakout_Volume", "Mean_Reversion"])
                elif (signal.direction == SignalDirection.BUY
                        and signal.confidence >= 7.0):
                    # Moderate-confidence BUY at range boundary → Momentum_Retest
                    evolved = self._best_evolved_variant("Momentum_Retest", active,
                                                          min_signal_rr=rr)
                    return evolved or _choose(["Momentum_Retest", "Trend_Pullback",
                                               "Mean_Reversion"])
                else:
                    # Default: pure mean-reversion (oversold bounce / short fade)
                    evolved = self._best_evolved_variant("Mean_Reversion", active,
                                                          min_signal_rr=rr)
                    # G-003: audit why evolved variant was not selected when base is excluded
                    if not evolved and active is not None and "Mean_Reversion" not in active:
                        self._log_evolved_variant_audit("Mean_Reversion", active, rr, signal.symbol)
                    return evolved or _choose(["Mean_Reversion"])
            elif signal.signal_type in (SignalType.OPTIONS, SignalType.SPREAD):
                return _choose(["Iron_Condor_Range"])
            elif signal.signal_type == SignalType.FUTURES:
                return _choose(["Futures_Basis_Arb"])
            elif signal.signal_type == SignalType.ETF:
                return _choose(["ETF_NAV_Arb"])

        elif regime == RegimeLabel.VOLATILE:
            if signal.signal_type == SignalType.EQUITY:
                return _choose(["Equity_Breakout", "Equity_Retest"])
            return _choose(["Hedging_Model"])

        elif regime == RegimeLabel.BEAR_MARKET:
            return _choose(["Hedging_Model"])

        return _choose(["Breakout_Volume"])   # default fallback

    def _best_evolved_variant(self, base_strategy: str,
                              active: Optional[Set[str]] = None,
                              min_signal_rr: float = 0.0) -> str:
        """
        Return the name of the best evolved variant for a base strategy
        that is also in the active set (if provided) AND whose min_rr the
        signal can actually satisfy (min_rr <= min_signal_rr).

        Among qualifying variants, picks the one with the highest min_rr
        (i.e. the highest-quality bar the signal can still clear).
        Returns empty string if none qualify.
        """
        candidates = [
            (name, params) for name, params in STRATEGY_PARAMS.items()
            if params.get("base_strategy") == base_strategy
            and (active is None or name in active)
            and (min_signal_rr == 0.0 or params["min_rr"] <= min_signal_rr)
        ]
        if candidates:
            return max(candidates, key=lambda x: x[1]["min_rr"])[0]
        return ""

    def _log_evolved_variant_audit(
        self,
        base_strategy: str,
        active: Optional[Set[str]],
        signal_rr: float,
        symbol: str = "",
    ) -> None:
        """G-003: emit diagnostic when base strategy is excluded but evolved variant
        should theoretically be available.  Helps diagnose VPS routing gaps."""
        variants = [
            (name, params) for name, params in STRATEGY_PARAMS.items()
            if params.get("base_strategy") == base_strategy
        ]
        if not variants:
            log.info(
                "[G003 EvolvedVariantAudit] symbol=%s base=%s "
                "NO_VARIANTS_REGISTERED — evolved_strategies.json may not be "
                "loaded or contains no approved variants for this base.",
                symbol, base_strategy,
            )
            return
        for name, params in variants:
            min_rr   = params.get("min_rr", 0.0)
            in_active = active is None or name in (active or set())
            rr_ok     = signal_rr == 0.0 or min_rr <= signal_rr
            log.info(
                "[G003 EvolvedVariantAudit] symbol=%s variant=%s "
                "in_active=%s min_rr=%.1f signal_rr=%.1f rr_ok=%s "
                "eligible=%s",
                symbol, name, in_active, min_rr, signal_rr, rr_ok,
                in_active and rr_ok,
            )
