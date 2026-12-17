"""
Strategy Evolution AI — Layer 4 Agent 2
=========================================
Genetic search over a strategy's trade-design parameters, judged on REAL price history.

Audit 2026-12-17 (DTA-REAL-EVOLUTION-001): the original GA scored variants with a hand-written formula
(reward a high target multiple and a tight stop: no data involved), sent the top five through BacktestingAI's
random generator, and gave every approved variant a `confidence_modifier` of `0.5 x Sharpe` from that random
score. Nothing in it measured a market. It ran only from the CLI (`main.py --evolve`), so its in-memory
EVOLVED_PARAMS stayed empty in the live process.

Now (genes the replay can express: stop %, target multiple, volume-ratio floor, RSI band):
  * fitness = mean net excess return (after costs, against the equal-weight universe) on the TRAIN part of the
    price history (the first 70% of sessions) -- strategy_lab/real_replay.py;
  * the five best variants are then replayed on the untouched LAST 30% (out of sample);
  * a variant is approved only when its out-of-sample result is CLEARLY_GOOD (evidence policy) and its train
    result is positive; approval carries NO confidence modifier (always 0.0).
With ~60 variants tried, a variant clearing that bar is a lead for the shadow bench, not a trading rule. The
`lookback_days` gene is kept for compatibility but the replay does not use it.

Approved variants are persisted to data/evolved_strategies.json and registered in EVOLVED_PARAMS.
This runs on demand (not every cycle).
"""

from __future__ import annotations
import copy
import json
import os
import random
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from models.trade_signal import TradeSignal
from models.agent_output import AgentOutput
from config import EVOLUTION_GENERATIONS, EVOLUTION_POPULATION
from utils import get_logger

log = get_logger(__name__)

EVOLVED_STRATEGIES_PATH = os.path.join(
    os.path.dirname(__file__), "..", "data", "evolved_strategies.json"
)

TRAIN_FRACTION = 0.70
MIN_TRAIN_DAYS = 60            # entry dates a variant needs on the train part to have a fitness at all

# Shared mutable parameter store (updated by evolution, read by StrategyGeneratorAI)
EVOLVED_PARAMS: Dict[str, Dict[str, Any]] = {}


# ── Variant dataclass ─────────────────────────────────────────────────────────

@dataclass
class StrategyVariant:
    """One candidate strategy configuration produced by the GA."""
    base_strategy:    str
    lookback_days:    int          = 20
    volume_ratio:     float        = 1.5
    use_rsi_filter:   bool         = False
    rsi_min:          int          = 50
    rsi_max:          int          = 65
    stop_loss_pct:    float        = 0.02
    target_multiplier: float       = 2.0
    confidence_modifier: float     = 0.0
    # Filled after backtesting
    variant_name:     str          = ""
    approved:         bool         = False
    cross_market_rate: float       = 0.0
    wf_consistency:   float        = 0.0   # share of the out-of-sample thirds with a positive mean
    overfitting_ratio: float       = 1.0   # train mean / out-of-sample mean (>1 = worse out of sample)
    approved_at:      str          = ""
    train_excess_pct: Optional[float] = None
    oos_excess_pct:   Optional[float] = None
    oos_verdict:      str          = ""

    def auto_name(self) -> str:
        """Generate a human-readable variant name from its active filters."""
        parts: List[str] = []
        if self.use_rsi_filter:
            parts.append("RSI")
        if self.volume_ratio >= 2.0:
            parts.append("HiVol")
        if self.lookback_days <= 15:
            parts.append("Fast")
        elif self.lookback_days >= 25:
            parts.append("Slow")
        if not parts:
            parts.append("v1")
        return f"{self.base_strategy}_{'_'.join(parts)}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "base_strategy":    self.base_strategy,
            "lookback_days":    self.lookback_days,
            "volume_ratio":     self.volume_ratio,
            "use_rsi_filter":   self.use_rsi_filter,
            "rsi_min":          self.rsi_min,
            "rsi_max":          self.rsi_max,
            "stop_loss_pct":    self.stop_loss_pct,
            "target_multiplier":self.target_multiplier,
            "confidence_modifier": self.confidence_modifier,
            "variant_name":     self.variant_name,
            "approved":         self.approved,
            "cross_market_rate":self.cross_market_rate,
            "wf_consistency":   self.wf_consistency,
            "overfitting_ratio":self.overfitting_ratio,
            "approved_at":      self.approved_at,
            "train_excess_pct": self.train_excess_pct,
            "oos_excess_pct":   self.oos_excess_pct,
            "oos_verdict":      self.oos_verdict,
        }


class StrategyEvolutionAI:
    """
    Genetic search over trade-design parameters, judged on real price history (see module docstring).

    Main flow
    ---------
    run_evolution(strategy_name)
      → build the price panel once (strategy_lab.real_replay)
      → evolve `pop_size` variants for `generations`, fitness = TRAIN-period net excess return
      → replay the top-5 on the held-out last 30% of sessions
      → approve only a CLEARLY_GOOD out-of-sample result (no confidence modifier)
      → print the comparison table, persist approved variants
    """

    ELITE_SIZE        = 5    # variants replayed out of sample

    def __init__(self):
        self.generations   = EVOLUTION_GENERATIONS
        self.pop_size      = EVOLUTION_POPULATION
        self.mutation_rate = 0.15
        self._ctx: Optional[Dict[str, Any]] = None
        self._fit_cache: Dict[Tuple, Optional[float]] = {}
        log.info("[StrategyEvolutionAI] Initialised. Generations=%d Pop=%d",
                 self.generations, self.pop_size)

    def _setup_key(self, strategy_name: str) -> Optional[str]:
        from strategy_lab.real_replay import SETUPS
        entry = SETUPS.get(strategy_name)
        return entry[0] if entry else None

    def _variant_mask(self, v: StrategyVariant, key: str):
        """The base setup's entries narrowed by the variant's volume floor and (optional) RSI band."""
        ctx = self._ctx
        mask = ctx["setups"][key] & (ctx["VR"] >= v.volume_ratio)
        if v.use_rsi_filter:
            mask = mask & (ctx["R"] >= v.rsi_min) & (ctx["R"] <= v.rsi_max)
        return mask

    def _replay_variant(self, v: StrategyVariant, key: str, part: str):
        """(entries, per-date mean net excess %) for the variant on 'train' or 'test'."""
        split = int(self._ctx["T"] * TRAIN_FRACTION)
        from strategy_lab.real_replay import simulate
        return simulate(self._ctx, self._variant_mask(v, key), tgt_r=v.target_multiplier, stop_pct=v.stop_loss_pct,
                        t_from=30 if part == "train" else split, t_to=split if part == "train" else None)
    # ─────────────────────────────────────────────
    # PUBLIC
    # ─────────────────────────────────────────────

    def apply_evolved_params(self, signals: List[TradeSignal]) -> List[TradeSignal]:
        """Apply best-known evolved parameters to signals (confidence boost/penalty)."""
        for signal in signals:
            params = EVOLVED_PARAMS.get(signal.strategy_name)
            if params and "confidence_modifier" in params:
                signal.confidence = min(
                    10.0,
                    signal.confidence + params["confidence_modifier"]
                )
        return signals

    def run_evolution(self, strategy_name: str) -> List[StrategyVariant]:
        """
        Run full GA + backtest pipeline for one base strategy.
        Returns list of approved variants.
        """
        log.info("[StrategyEvolutionAI] ═══ Starting evolution: '%s' ═══", strategy_name)
        import numpy as np
        from research_governance.evidence_policy import mean_verdict, GOOD, UNDECIDED
        from strategy_lab import real_replay as rr

        key = self._setup_key(strategy_name)
        if key is None:
            log.info("[StrategyEvolutionAI] '%s' has no daily-bar replay definition; nothing to evolve.", strategy_name)
            return []
        self._ctx = rr._context(rr.DB_PATH)
        self._fit_cache = {}
        if self._ctx is None:
            log.warning("[StrategyEvolutionAI] no price history available; evolution skipped.")
            return []
        split = int(self._ctx["T"] * TRAIN_FRACTION)

        # ── 1. The "before" benchmark: the base setup with the live design, train and out of sample ─────
        tgt0 = rr.SETUPS[strategy_name][1]
        _, base_train = rr.simulate(self._ctx, self._ctx["setups"][key], tgt0, t_to=split)
        _, base_oos = rr.simulate(self._ctx, self._ctx["setups"][key], tgt0, t_from=split)
        base_info = {"train": round(float(np.mean(base_train)), 3) if base_train else None,
                     "oos": round(float(np.mean(base_oos)), 3) if base_oos else None,
                     "verdict": mean_verdict(base_oos, 0.0, rr.MIN_DAYS) if len(base_oos) >= rr.MIN_DAYS else UNDECIDED}

        # ── 2. Run GA (fitness = train-period net excess) ────────────────
        population = self._init_population(strategy_name)

        for gen in range(self.generations):
            scored = [(v, self._evaluate(v)) for v in population]
            scored.sort(key=lambda x: x[1], reverse=True)
            elite_variants = [v for v, _ in scored[:max(2, self.pop_size // 5)]]

            if gen % 10 == 0:
                log.debug("[StrategyEvolutionAI] Gen %d | Best fitness=%.3f",
                          gen, scored[0][1])

            population = self._next_generation(elite_variants)

        scored_final = sorted(
            [(v, self._evaluate(v)) for v in population],
            key=lambda x: x[1], reverse=True
        )
        top_variants = [v for v, _ in scored_final[:self.ELITE_SIZE]]

        # ── 3. Replay every elite variant on the held-out last 30% ───────
        approved: List[StrategyVariant] = []
        tested_names: set = set()

        for variant in top_variants:
            name = variant.auto_name()
            # Deduplicate identical variant names
            if name in tested_names:
                continue
            tested_names.add(name)
            variant.variant_name = name

            _, train_days = self._replay_variant(variant, key, "train")
            _, oos_days = self._replay_variant(variant, key, "test")
            variant.train_excess_pct = round(float(np.mean(train_days)), 3) if train_days else None
            variant.oos_excess_pct = round(float(np.mean(oos_days)), 3) if oos_days else None
            variant.oos_verdict = (mean_verdict(oos_days, 0.0, rr.MIN_DAYS)
                                   if len(oos_days) >= rr.MIN_DAYS else UNDECIDED)
            thirds = [oos_days[i::3] for i in range(3)] if len(oos_days) >= 9 else []
            variant.wf_consistency = (sum(1 for t in thirds if t and float(np.mean(t)) > 0) / 3) if thirds else 0.0
            if variant.train_excess_pct and variant.oos_excess_pct and variant.oos_excess_pct > 0:
                variant.overfitting_ratio = round(variant.train_excess_pct / variant.oos_excess_pct, 2)
            variant.confidence_modifier = 0.0

            if (variant.oos_verdict == GOOD and (variant.train_excess_pct or 0) > 0):
                variant.approved   = True
                variant.approved_at = datetime.now().isoformat()
                EVOLVED_PARAMS[name] = variant.to_dict()
                approved.append(variant)
                log.info("[StrategyEvolutionAI] ✅ APPROVED: %s | train=%+.2f%% OOS=%+.2f%% (%s)",
                         name, variant.train_excess_pct, variant.oos_excess_pct, variant.oos_verdict)
            else:
                log.info("[StrategyEvolutionAI] ❌ REJECTED: %s | train=%s OOS=%s (%s)",
                         name, variant.train_excess_pct, variant.oos_excess_pct, variant.oos_verdict)

        # ── 4. Print before/after table ──────────────────────────────────
        self._print_evolution_table(strategy_name, base_info, top_variants)

        # ── 5. Persist approved variants to disk ─────────────────────────
        if approved:
            self._persist(approved)

        return approved

    # ─────────────────────────────────────────────
    # PRIVATE — GENETIC ALGORITHM
    # ─────────────────────────────────────────────

    def _init_population(self, strategy_name: str) -> List[StrategyVariant]:
        population: List[StrategyVariant] = []
        for _ in range(self.pop_size):
            v = StrategyVariant(
                base_strategy    = strategy_name,
                lookback_days    = random.choice([10, 15, 20, 25, 30]),
                volume_ratio     = round(random.uniform(1.5, 3.0), 1),
                use_rsi_filter   = random.random() > 0.5,
                rsi_min          = random.randint(45, 55),
                rsi_max          = random.randint(60, 72),
                stop_loss_pct    = round(random.uniform(0.01, 0.04), 3),
                target_multiplier= round(random.uniform(1.5, 4.0), 2),
                confidence_modifier = 0.0,
            )
            population.append(v)
        return population

    def _evaluate(self, v: StrategyVariant) -> float:
        """
        Fitness = mean net excess return (% per entry date, after costs, vs the equal-weight universe) of the
        variant on the TRAIN part of the price history. A variant with too few train entry dates gets a large
        negative score so it cannot be selected. Memoised by genotype.
        """
        k = (v.base_strategy, v.volume_ratio, v.use_rsi_filter, v.rsi_min if v.use_rsi_filter else 0,
             v.rsi_max if v.use_rsi_filter else 0, v.stop_loss_pct, v.target_multiplier)
        if k not in self._fit_cache:
            key = self._setup_key(v.base_strategy)
            score = -99.0
            if key is not None and self._ctx is not None:
                _, days = self._replay_variant(v, key, "train")
                if len(days) >= MIN_TRAIN_DAYS:
                    score = round(sum(days) / len(days), 4)
            self._fit_cache[k] = score
        return self._fit_cache[k]

    def _next_generation(self, elite: List[StrategyVariant]) -> List[StrategyVariant]:
        new_pop: List[StrategyVariant] = list(elite)
        while len(new_pop) < self.pop_size:
            p1, p2 = random.sample(elite, 2)
            child  = self._crossover(p1, p2)
            child  = self._mutate(child)
            new_pop.append(child)
        return new_pop

    def _crossover(self, p1: StrategyVariant,
                   p2: StrategyVariant) -> StrategyVariant:
        pick = lambda a, b: a if random.random() < 0.5 else b
        return StrategyVariant(
            base_strategy    = p1.base_strategy,
            lookback_days    = pick(p1.lookback_days,    p2.lookback_days),
            volume_ratio     = pick(p1.volume_ratio,     p2.volume_ratio),
            use_rsi_filter   = pick(p1.use_rsi_filter,   p2.use_rsi_filter),
            rsi_min          = pick(p1.rsi_min,          p2.rsi_min),
            rsi_max          = pick(p1.rsi_max,          p2.rsi_max),
            stop_loss_pct    = pick(p1.stop_loss_pct,    p2.stop_loss_pct),
            target_multiplier= pick(p1.target_multiplier,p2.target_multiplier),
            confidence_modifier = pick(p1.confidence_modifier, p2.confidence_modifier),
        )

    def _mutate(self, v: StrategyVariant) -> StrategyVariant:
        v = copy.copy(v)
        if random.random() < self.mutation_rate:
            v.lookback_days     = random.choice([10, 15, 20, 25, 30])
        if random.random() < self.mutation_rate:
            v.volume_ratio      = round(random.uniform(1.5, 3.0), 1)
        if random.random() < self.mutation_rate:
            v.use_rsi_filter    = not v.use_rsi_filter
        if random.random() < self.mutation_rate:
            v.stop_loss_pct     = round(random.uniform(0.01, 0.04), 3)
        if random.random() < self.mutation_rate:
            v.target_multiplier = round(random.uniform(1.5, 4.0), 2)
        return v

    # ─────────────────────────────────────────────
    # PRIVATE — REPORTING
    # ─────────────────────────────────────────────

    def _print_evolution_table(self, base_name: str, base_info: Dict[str, Any],
                                tested: List[StrategyVariant]):
        """Print a before/after comparison table (net excess % per entry date, train vs held-out)."""
        w = 100
        fmt = lambda x: "   n/a" if x is None else f"{x:>+6.2f}"
        print("\n" + "═" * w)
        print(f"  EVOLUTION RESULTS (real replay, net of costs)  |  Base strategy: {base_name}")
        print("═" * w)
        print(f"  {'Variant':<38} {'Vol':>5} {'RSI':>6} {'Train%':>7} {'OOS%':>7} {'OOS thirds+':>11} {'Verdict':>13} {'Status':>10}")
        print("─" * w)
        print(f"  {base_name + ' [LIVE DESIGN]':<38} {'-':>5} {'-':>6} {fmt(base_info['train']):>7} {fmt(base_info['oos']):>7} "
              f"{'-':>11} {base_info['verdict']:>13} {'-':>10}")
        print("  " + "·" * (w - 4))
        for v in (x for x in tested if x.variant_name):
            status = "APPROVED" if v.approved else "REJECTED"
            rsi_str = f"{v.rsi_min}-{v.rsi_max}" if v.use_rsi_filter else "Off"
            print(f"  {v.variant_name:<38} {v.volume_ratio:>4.1f}x {rsi_str:>6} "
                  f"{fmt(v.train_excess_pct):>7} {fmt(v.oos_excess_pct):>7} {v.wf_consistency:>11.0%} "
                  f"{v.oos_verdict:>13} {status:>10}")
        print("═" * w + "\n")

    # ─────────────────────────────────────────────
    # PRIVATE — PERSISTENCE
    # ─────────────────────────────────────────────

    def _persist(self, variants: List[StrategyVariant]):
        """Save approved variants to data/evolved_strategies.json."""
        os.makedirs(os.path.dirname(EVOLVED_STRATEGIES_PATH), exist_ok=True)

        # Load existing
        existing: Dict[str, Any] = {}
        if os.path.exists(EVOLVED_STRATEGIES_PATH):
            try:
                with open(EVOLVED_STRATEGIES_PATH, "r", encoding="utf-8") as f:
                    existing = json.load(f)
            except Exception:
                pass

        for v in variants:
            existing[v.variant_name] = v.to_dict()

        with open(EVOLVED_STRATEGIES_PATH, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2)

        log.info("[StrategyEvolutionAI] Persisted %d approved variants → %s",
                 len(variants), EVOLVED_STRATEGIES_PATH)

