"""
Global Configuration — AI Trading Brain
All system-wide settings, constants, and environment variable bindings.
"""

import os
import datetime as _dt
from dotenv import load_dotenv

load_dotenv()

# ─────────────────────────────────────────────
# BROKER CREDENTIALS
# ─────────────────────────────────────────────
ZERODHA_API_KEY       = os.getenv("ZERODHA_API_KEY", "")
ZERODHA_API_SECRET    = os.getenv("ZERODHA_API_SECRET", "")
ZERODHA_ACCESS_TOKEN  = os.getenv("ZERODHA_ACCESS_TOKEN", "")

DHAN_CLIENT_ID        = os.getenv("DHAN_CLIENT_ID", "")
DHAN_ACCESS_TOKEN     = os.getenv("DHAN_ACCESS_TOKEN", "")

ANGELONE_API_KEY      = os.getenv("ANGELONE_API_KEY", "")
ANGELONE_CLIENT_ID    = os.getenv("ANGELONE_CLIENT_ID", "")
ANGELONE_PASSWORD     = os.getenv("ANGELONE_PASSWORD", "")
ANGELONE_TOTP_SECRET  = os.getenv("ANGELONE_TOTP_SECRET", "")

# ─────────────────────────────────────────────
# ACTIVE BROKER
# ─────────────────────────────────────────────
ACTIVE_BROKER = os.getenv("ACTIVE_BROKER", "zerodha")   # zerodha | dhan | angelone

# ─────────────────────────────────────────────
# RISK PARAMETERS
# ─────────────────────────────────────────────
TOTAL_CAPITAL            = float(os.getenv("TOTAL_CAPITAL", 10_000_000))  # INR — ₹1Cr paper trading (increased from ₹10L for strategy validation coverage)
# DTA-RISK-BASE-001 (2026-12-04, approved plan): when capital is added for breadth, rupee risk must not
# grow with it until the scale-up gate is met. RISK_BASE_CAPITAL is the capital that the risk limits were
# set for; every percentage-of-capital risk limit is multiplied by min(1, RISK_BASE_CAPITAL / TOTAL_CAPITAL),
# so Rs 1 lakh with RISK_BASE_CAPITAL=50000 risks exactly what Rs 50k risks today. Default 0 = disabled
# (scale 1, no behaviour change). Raising RISK_BASE_CAPITAL later is the explicit scale-up decision.
RISK_BASE_CAPITAL        = float(os.getenv("RISK_BASE_CAPITAL", 0))
RISK_SCALE               = min(1.0, RISK_BASE_CAPITAL / TOTAL_CAPITAL) if RISK_BASE_CAPITAL > 0 and TOTAL_CAPITAL > 0 else 1.0
MAX_RISK_PER_TRADE_PCT   = float(os.getenv("MAX_RISK_PER_TRADE_PCT", 0.004 * RISK_SCALE))
# 0.40% of capital per trade (was 0.25%, OPS-02; 0.01 before that). Raised 2026-12-03 on the owner's
# instruction: the capital is learning capital and losses are refilled, and a Rs 24 round-trip charge
# on a ~Rs 4.9k position (0.49%) distorts what the research measures. At 0.40% a normal 3%-stop
# position reaches the unchanged 15%-of-capital per-trade cap (about Rs 7.3k, cost drag about 0.33%).
# Every other limit is unchanged: 15% per-trade cap, 5 positions, 2% daily loss halt, 10% drawdown halt.
# Roll back without a code change by setting MAX_RISK_PER_TRADE_PCT=0.0025 in .env and restarting.
MAX_PORTFOLIO_RISK_PCT   = 0.08 * RISK_SCALE   # 8% total portfolio risk (INCREASED 5→8 to unlock execution)
MAX_DRAWDOWN_PCT         = 0.10      # StressTestAI worst-loss threshold (a per-trade scenario limit, not the halt)
DRAWDOWN_HALT_PCT        = 0.10 * RISK_SCALE   # account drawdown that halts trading (10% of base capital in rupees)
MIN_CONFIDENCE_SCORE     = 6.8       # Minimum Decision AI score to execute (INCREASED 6.2→6.8 to filter weak trades)

# ── Pilot / capital-tier position limit ───────────────────────────────────────
# Scales max simultaneous positions with capital size. Overridable via env var.
# ₹10k pilot → 3 positions   ₹50k → 5   ₹1Cr (default) → 8
# Prevents a small live-money account from running 8 open positions designed for ₹1Cr.
def _compute_max_positions() -> int:
    _cap = TOTAL_CAPITAL
    _env = os.getenv("MAX_POSITIONS")
    if _env:
        return max(1, int(_env))
    if _cap <= 25_000:
        return 3
    if _cap <= 100_000:
        return 5
    return 8

MAX_POSITIONS            = _compute_max_positions()

# ── Late position-cap architecture (DTA-CRE-LATE-CAP-001) ────────────────────
# CapitalRiskEngine's per-cycle candidate cutoff no longer IS the real
# "how many new positions can we open" limit -- it only bounds how many
# candidates get evaluated by Simulation/RiskGuardian/Debate (a compute-cost
# guard, since those stages are expensive per-signal). The real MAX_POSITIONS
# limit is enforced once, at the very end, right before execution -- ranked
# by Debate/KDA's own final confidence_score, not CapitalRiskEngine's cheap
# pre-score. This means a signal that narrowly missed CRE's old early cutoff
# now gets a real chance to be evaluated by every downstream gate.
CRE_EVAL_POOL_MULTIPLIER = 3    # widen CRE pass-through to N x MAX_POSITIONS
CRE_EVAL_POOL_MAX_ABS    = 20   # hard ceiling regardless of MAX_POSITIONS (latency safety)
ENABLE_LATE_POSITION_CAP = os.getenv("ENABLE_LATE_POSITION_CAP", "true").lower() == "true"

# DTA-SELECTION-ENGINE-001: emergency switches (default on). The bridge builds the
# engine's own signals; the gate vetoes scanner signals the ranks call weak. Both also
# govern themselves from evidence (selection_engine/scorecard.py).
ENABLE_SELECTION_ENGINE_BRIDGE = os.getenv("ENABLE_SELECTION_ENGINE_BRIDGE", "true").lower() == "true"
ENABLE_SELECTION_ENGINE_GATE   = os.getenv("ENABLE_SELECTION_ENGINE_GATE", "true").lower() == "true"
# DTA-MESSAGE-CLARITY-001: one short daily Telegram report instead of five overlapping end-of-day
# messages (the detailed reports are still saved to data/logs). false restores the old messages.
ENABLE_CONSOLIDATED_DAILY_REPORT = os.getenv("ENABLE_CONSOLIDATED_DAILY_REPORT", "true").lower() == "true"
# DTA-TREND-EXPOSURE-001: in a measured downtrend (equal-weight liquid index down >2% over 20 sessions and below
# its 20-day average) the carry lane takes 60% of its normal number of new positions. Existing positions are
# never closed by it. false restores the normal capacity.
ENABLE_TREND_EXPOSURE_CAP = os.getenv("ENABLE_TREND_EXPOSURE_CAP", "true").lower() == "true"
# Risk-state forecast (research_governance/market_context.py): stressed weeks (expected moves ~2x) block
# short-volatility option structures. Rollback: ENABLE_RISK_STATE_GATES=false.
ENABLE_RISK_STATE_GATES = os.getenv("ENABLE_RISK_STATE_GATES", "true").lower() == "true"
# Candidate ordering by 12-1 momentum + 20-day proximity (opportunity_engine/score_v2.py). Orders only; KDA still
# decides. Also falls back to the legacy score automatically if the shadow bench shows v2 clearly worse.
ENABLE_SCORE_V2 = os.getenv("ENABLE_SCORE_V2", "true").lower() == "true"
# KDA v2 conviction (knowledge_authority/kda_v2.py): the live conviction that ranks trades in the capital engine,
# correlation filter, execution filter and the final position cap, and scales size, comes from 12-1 momentum
# instead of the evidence count. The original conviction stays in the shadow bench; automatic fallback to it
# if the bench shows v2 clearly worse.
ENABLE_KDA_V2 = os.getenv("ENABLE_KDA_V2", "true").lower() == "true"
# Equity BUYs for the 5-session carry lane must be in the top fifth of the universe by 12-1 month momentum; the
# rest go to the shadow bench. Two years, point-in-time top-300, next-open entry, net of measured costs (0.49%
# at a Rs 7k ticket): the other four fifths lose 0.52% per trade (t -1.9). 0 switches the rule off.
CARRY_MIN_MOMENTUM_PCT = float(os.getenv("CARRY_MIN_MOMENTUM_PCT", 0.80))
# Who decides how long a carry position is held (knowledge_authority/position_review.py). "shadow": the fixed rules
# trade, KDA's nightly HOLD/EXIT calls are recorded and compared. "live": KDA's calls replace the early-loss,
# breakeven, trailing, target and session-count exits of carry BUYs; the initial stop always stands.
KDA_POSITION_AUTHORITY = os.getenv("KDA_POSITION_AUTHORITY", "shadow")
# Broker holdings no tracked order accounts for are adopted under carry governance and exited by
# carry expiry (execution_engine/order_manager.py::adopt_untracked_holdings). List any symbol that
# is deliberately held outside this system (a manual long-term holding) to exempt it.
ENABLE_ORPHAN_ADOPTION = os.getenv("ENABLE_ORPHAN_ADOPTION", "true").lower() == "true"
ORPHAN_ADOPTION_EXCLUDE = tuple(s.strip().upper() for s in os.getenv("ORPHAN_ADOPTION_EXCLUDE", "").split(",") if s.strip())

# ─────────────────────────────────────────────
# ATR-BASED EXECUTION  (replaces all hardcoded % stops)
# ─────────────────────────────────────────────
ATR_STOP_MULTIPLIER      = 1.5       # stop_distance  = ATR(14) × multiplier  (raised 1.2→1.5 for FRAG robustness)
ATR_ZONE_MULTIPLIER      = 0.10      # entry_zone = entry ± ATR(14) × 0.10  (fallback when zone bounds not pre-computed)
VOLATILITY_GUARD_ATR_PCT = 4.0       # skip signal if ATR% of price exceeds this (normal NSE large-cap ~1.5-3%)

# ─────────────────────────────────────────────
# CAPITAL PROTECTION GOVERNOR
# ─────────────────────────────────────────────
DD_REDUCE_PCT            = 2.0 * RISK_SCALE   # daily loss %  → scale position to DD_REDUCE_FACTOR
DD_PAUSE_PCT             = 4.0 * RISK_SCALE   # daily loss %  → pause trading entirely
DD_REDUCE_FACTOR         = 0.5       # position size multiplier in reduce tier

# ─────────────────────────────────────────────
# LIQUIDITY CAPACITY GUARD
# ─────────────────────────────────────────────
# Prevents market impact / slippage as capital scales.
# Rule: position value ≤ ADV × MAX_ADV_PCT
# Stocks with ADV below MIN_ADV_CRORE are filtered out entirely.
MIN_ADV_CRORE            = 50.0      # minimum average daily volume (₹ crore) to trade
MAX_ADV_PCT              = 0.02      # max position value as fraction of daily ADV (2%)

# ─────────────────────────────────────────────
# CAPITAL ALLOCATION
# ─────────────────────────────────────────────
ALLOCATION = {
    "large_cap":     0.40,
    "mid_cap":       0.30,
    "small_cap":     0.15,
    "options_hedge": 0.15,
}

# ─────────────────────────────────────────────
# MARKET UNIVERSE
# ─────────────────────────────────────────────
INDICES = ["NIFTY 50", "NIFTY BANK", "NIFTY 500", "NIFTY MIDCAP 150",
           "NIFTY SMALLCAP 250", "NIFTY IT", "NIFTY PSU BANK",
           "NIFTY PHARMA", "NIFTY AUTO", "NIFTY FMCG"]

# ─────────────────────────────────────────────
# STRATEGY SETTINGS
# ─────────────────────────────────────────────
BACKTEST_LOOKBACK_DAYS   = 252       # 1 trading year
EVOLUTION_GENERATIONS    = 50
EVOLUTION_POPULATION     = 30

# ─────────────────────────────────────────────
# SCHEDULING  (24-hr HH:MM)
# ─────────────────────────────────────────────
SCHEDULE = {
    # ── Morning deep scans (matches MarketMonitor.DEEP_SCAN_SCHEDULE) ──────
    "market_open_regime":     "09:05",   # regime detection after open
    "first_opportunity_scan": "09:10",   # first equity + options scan
    "strategy_evaluation":    "09:20",   # select active strategies
    "trade_decision":         "09:45",   # first trade window (09:45 IST = 30 min after open)
    # DTA-EARLY-MOVE-SCAN-001: EMP-001's own 60-day live research (recommendation
    # OPTION_E, "previous-day + opening-window combined") found 10:00 IST already
    # shows 68.3% directional continuation to close -- a real, evidenced
    # checkpoint the schedule never scanned (09:45 -> 10:30 was a 45-min gap
    # with zero per-stock scanning). Closes that gap; no execution-window change.
    "late_morning_scan":      "10:00",   # catches Case-2 "normal open, then moves" stocks
    # ── Intraday deep scans ────────────────────────────────────────────────
    "mid_morning_scan":       "10:30",   # re-check regime + new setups    (10:30 IST)
    "mid_session_scan":        "11:30",   # post-circuit / momentum phase    (11:30 IST)
    "afternoon_scan":         "13:00",   # post-lunch session               (13:00 IST)
    "early_afternoon_scan":   "14:00",   # afternoon momentum window        (14:00 IST)
    "closing_analysis":       "15:00",   # pre-expiry / closing trades      (15:00 IST — matches MarketMonitor)
    # ── EOD ────────────────────────────────────────────────────────────────
    "eod_learning":           "15:35",   # performance learning cycle       (15:35 IST = post market close)
    # DTA-EOD-SAME-DAY-RETRY-001: bounded same-day retries if 15:35 gets
    # interrupted (e.g. a deploy landing mid-run). Each slot is a cheap
    # no-op if the day is already COMPLETED. Times chosen to avoid the
    # 16:15 universe rebuild and 16:45 post_market_scan (~20min) slots.
    "eod_learning_retry_1":       "16:00",
    "eod_learning_retry_2":       "17:10",
    "eod_learning_final_check":  "17:50",   # alert if still not COMPLETED after 3 attempts
    # ── Multi-Stage Market Preparation Engine ──────────────────────────────
    "post_market_scan":       "16:45",   # Phase D: full Nifty500 scanner   (runs ~20 min, after MF NAV settle)
    "premarket_refiner":      "08:45",   # Phase G: pre-open conviction decay + gap refresh
    # ── Weekend intelligence ────────────────────────────────────────────────
    "saturday_intelligence":  "08:00",   # Saturday: deep accumulation cycle
    "sunday_intelligence":    "09:00",   # Sunday:   Monday tactical preparation
    # ── DTA-SELECTION-ENGINE-001 ────────────────────────────────────────────
    "selection_engine_build": "08:20",   # refit if due, build today's ranks / 20-20 pool / 5-5 (after the 08:03 OHLCV refresh)
    "selection_engine_exit":  "14:00",   # time exit for the engine's intraday positions (evidenced exit window)
    "selection_engine_score": "16:55",   # score yesterday's picks vs the real session (after the 16:47 OHLCV refresh)
    "intraday_5m_topup":      "17:25",   # DTA-INTRADAY-RESEARCH-001: append the day's 5-minute bars to the research store (after the close)
    "options_iv_snapshot":    "16:20",   # DTA-OPTIONS-IV-001: log ATM straddle / implied vol for a liquid F&O set (after the close)
}

# Continuous monitoring (Q2 — light scan interval)
CONTINUOUS_SCAN_INTERVAL = 30   # seconds between price/volume/breakout checks

# ─────────────────────────────────────────────
# WEEKEND INTELLIGENCE OPERATING PRINCIPLE
# ─────────────────────────────────────────────
# Weekend periods are high-value intelligence accumulation windows.
# Saturday: deep market intelligence (rescan, sector, regime, telemetry review)
# Sunday:   Monday tactical preparation (global context, ranking, readiness)
#
# GOVERNANCE: weekend cycles are read-and-report ONLY.
#   - No threshold mutations
#   - No strategy enable/disable
#   - No adaptive weight updates
#   - Mutation freeze (MIN_CLEAN_PREPARED_TRADES) remains active
# Set False to idle the system on weekends (reverts to prior behaviour).
WEEKEND_INTELLIGENCE_ENABLED: bool = True

# ─────────────────────────────────────────────
# EVALUATION BASELINE
# ─────────────────────────────────────────────
# Trades BEFORE this date are Ledger A — historical archive (engineering era).
# Trades ON/AFTER this date are Ledger B — official performance evaluation.
#
# The baseline is only *confirmed* after STABILITY_REQUIRED_SESSIONS consecutive
# clean sessions (no crashes, no false halts, no journaling corruption).
# Until then BASELINE_CANDIDATE_DATE is Day 1 of the candidate window.
BASELINE_CANDIDATE_DATE    = "2026-04-27"   # Day 1 of candidate stability window
STABILITY_REQUIRED_SESSIONS = 10             # consecutive clean sessions → baseline trusted

# ─────────────────────────────────────────────
# ADAPTIVE EXIT ENGINE  (Phase 1)
# Master toggle — set False to revert to pure rule-based exits instantly.
# ─────────────────────────────────────────────
ENABLE_ADAPTIVE_EXIT        = True

# Time-stale exit: exit if trade open this many minutes AND price barely moved
ADAPTIVE_TIME_STALE_MINUTES = 180        # 3 hours intraday lock-up limit
ADAPTIVE_STALE_MAX_R        = 0.30       # ≤ 0.3R movement = "no progress"

# Early loss control: exit early when approaching full SL
# Regime-aware: trending market gives more room, sideways/bear tightens
ADAPTIVE_EARLY_LOSS_R           = -0.60  # default: exit at -0.6R
ADAPTIVE_EARLY_LOSS_TRENDING_R  = -0.70  # bull_trend: wider — momentum needs breathing room
ADAPTIVE_EARLY_LOSS_SIDEWAYS_R  = -0.50  # range_market / bear_market: tighter — cuts dead weight faster

# Guardrails: never fire adaptive exits in these situations
ADAPTIVE_MIN_R_TO_GUARD     = 2.50      # do NOT apply time-exit if already ≥2.5R profit
ADAPTIVE_NEAR_TARGET_R      = 2.00      # do NOT apply early-loss if trade was ≥2R at any point

# ─────────────────────────────────────────────
# ADAPTIVE PROFIT EXTENSION  (Phase 2)
# When a trade nears its fixed target and conditions are strong,
# instead of exiting, tighten SL and let trailing take over.
# NEVER modifies order.target — only tightens order.stop_loss.
# ─────────────────────────────────────────────
ENABLE_ADAPTIVE_EXTENSION       = True
ADAPTIVE_EXTENSION_TRIGGER_R    = 2.80   # activate when trade reaches this R (near 3R target)
ADAPTIVE_EXTENSION_LOCK_R       = 2.50   # tighten SL to lock this much profit (moderate move)
ADAPTIVE_EXTENSION_LOCK_STRONG_R = 2.70  # tighter lock when move is very strong (3.1R+)
ADAPTIVE_EXTENSION_STRONG_R     = 3.10   # R threshold that defines a "very strong" move
ADAPTIVE_EXTENSION_MAX_VIX      = 20.0   # do NOT extend if VIX above this (volatile market)
ADAPTIVE_EXTENSION_TARGET_PCT   = 0.10   # only extend if within last 10% of target distance
ADAPTIVE_EXTENSION_TIME_CAP_MIN = 90     # extended trade still going after this many minutes
                                          # → tighten SL to 0.5R step (force trailing close)

# ─────────────────────────────────────────────
# DYNAMIC TARGET EXPANSION  (self-learning #29 — adaptive_exit_roadmap.md Phase 3)
# When a trade is already deep in profit WELL BEFORE its original fixed
# target and the trend is still strong, push the effective exit price much
# further out instead of capping the win at the original R:R target — the
# "don't cut a confirmed winner short" pattern (Dixon/CDSL podcast case).
# NEVER modifies order.target (the CSV/journal-logged fixed price) — only
# order.adaptive_target, checked BEFORE order.target by TradeMonitor.
# Mutually exclusive per-trade with ADAPTIVE PROFIT EXTENSION above (that
# mechanism only makes sense relative to the ORIGINAL target).
# The multiplier below is only the fallback default — once enough real
# trade evidence exists, learning_system/target_expansion_refinement_engine.py
# auto-tunes it (bounded, shadow-then-live, auto-rollback) with zero human
# step, exactly like every other self-learning module in this system.
# ─────────────────────────────────────────────
ENABLE_ADAPTIVE_TARGET_EXPANSION       = True
# DTA-TARGET-EXPANSION-TRIGGER-FIX-001: was 2.50, IDENTICAL to this system's
# own RR_DEFAULT=2.5 (equity_scanner_ai.py) -- the trigger and the original
# target were reached at the SAME r_multiple for the majority of trades,
# leaving ZERO "well before the original target" headroom this gate's own
# docstring promises (a 2.5R target is typically hit via TARGET_HIT before
# r_multiple can ever reach 2.5R to trigger expansion). Confirmed live:
# 0/44 real closed trades ever reached 2.5R; the single highest (a real
# TARGET_HIT) closed at exactly 1.51R. Lowered to 1.5 -- genuine headroom
# below the 2.5R default target (and even more below RR_TREND_PULLBACK=3.0),
# grounded in the real observed r_multiple ceiling.
ADAPTIVE_TARGET_EXPANSION_TRIGGER_R    = 1.50   # fire well before the original target
ADAPTIVE_TARGET_EXPANSION_MAX_VIX      = 15.0   # tighter than Adaptive Extension — bigger commitment
ADAPTIVE_TARGET_EXPANSION_MULTIPLIER   = 5.0    # default: new target = entry + risk * 5.0

# ─────────────────────────────────────────────
# MULTI-STAGE MARKET PREPARATION ENGINE
# Phase C-H feature flags — each independently disable-able at runtime.
# Set False to instantly revert any phase without redeployment.
# ─────────────────────────────────────────────

# Phase E — Prepared universe injection into OpportunityEngine
# When True: _prepared_watchlist() is consulted; falls back to static on failure.
# When False: scanner always uses static _BASE_WATCHLIST + _EXTENDED_WATCHLIST.
USE_PREPARED_UNIVERSE: bool = True   # ACTIVATED — Controlled Telemetry-Governed activation

# Minimum scan coverage for a candidate file to be considered valid.
# If scanner_stats.coverage_pct < this → file treated as invalid → static fallback.
PREPARED_UNIVERSE_MIN_COVERAGE_PCT: float = 60.0

# Phase F — Overnight macro/regime context overlay on candidate scores
USE_OVERNIGHT_OVERLAY: bool = True   # ACTIVATED — Controlled Telemetry-Governed activation

# Minimum regime confidence before overnight overlay fires.
# Below this threshold the adaptive_adjustment remains 0 (neutral).
OVERNIGHT_OVERLAY_REGIME_CONFIDENCE_MIN: float = 0.70

# Phase G — Premarket refinement (gap/decay re-scoring at 08:45 IST)
USE_PREMARKET_REFINEMENT: bool = True   # ACTIVATED — Controlled Telemetry-Governed activation

# UTC time of day after which premarket job is considered overdue.
# 03:40 UTC = 09:10 IST — 5 min buffer before first live cycle.
PREMARKET_DEADLINE_UTC_HHMM: str = "03:40"

# Phase H — Hybrid live engine (80% prepared core + 20% opportunistic exploration)
USE_HYBRID_EXPLORATION: bool = True    # ACTIVATED — 80/20 capital structure

# Fraction of the prepared candidate pool reserved for opportunistic discovery.
# Deliberate 80/20 decision (2026-05-22): exploration expanded from 3→20 after
# architecture review confirmed governance infrastructure is sufficient:
#   telemetry integrity, safe-mode, mutation freeze, fallback isolation,
#   validator enforcement, and deterministic routing all active.
# Bounded: [1, 20].  Mutation freeze (MIN_CLEAN_PREPARED_TRADES=100) remains.
# Do NOT increase to 25 without [ExplorationAudit] telemetry review.
EXPLORATION_BUDGET_PCT: int = 20

# Capital cap for the exploration bucket (% of deployable capital).
# Architectural placeholder — records the 80/20 intent at config level.
# Not yet wired into CapitalRiskEngine; wiring deferred until CRE review
# confirms no conflict with per-strategy _STRATEGY_SHARE buckets.
# Enforcement: manual review of [DhanPartialSuccess] + [ExplorationAudit] logs.
EXPLORATION_CAPITAL_CAP_PCT: int = 20

# Signal threshold for opportunistic (non-prepared) candidates.
# Raised to 7.2 vs standard 6.8 to compensate for lack of overnight validation.
# Review after 10+ live sessions before any reduction.
EXPLORATION_THRESHOLD: float = 7.2

# ── Research Integrity — Architecture Generation Tagging ──────────────────
# Date when the Prepared Universe architecture was activated in production.
# All trades BEFORE this date carry architecture_generation="LEGACY_STATIC".
# All trades ON or AFTER carry architecture_generation="PREPARED_UNIVERSE_V1".
# This constant is the single source of truth for classification across all modules.
PREPARED_UNIVERSE_ACTIVATION_DATE: str = "2026-05-22"

# Research weight per architecture generation.
# LEGACY_STATIC trades contain execution/governance information but structurally
# biased setup-quality data (stale levels, narrow universe, proxy ATR distortion).
# Only PREPARED_UNIVERSE_V1 trades carry full research-grade market intelligence.
RESEARCH_WEIGHT_LEGACY_STATIC:     float = 0.25
RESEARCH_WEIGHT_PREPARED_V1:       float = 1.00

# Minimum PREPARED_UNIVERSE_V1 trades required per strategy before ANY
# auto-disable, threshold mutation, or adaptive suppression may fire.
# Lowered from 25 to 5 (GAP-003): the original value was calibrated for
# high-frequency systems; this system trades ~1-2/day so 25 is unreachable.
MIN_PREPARED_UNIVERSE_TRADES_FOR_STRATEGY_JUDGMENT: int = 5

# System-wide adaptive mutation freeze.
# Lowered from 100 to 15 (GAP-003): allow governance to activate sooner.
MIN_CLEAN_PREPARED_TRADES: int = 15

# ── Scanner resource bounds (prevent silent infrastructure creep) ──────────
SCANNER_MAX_SYMBOLS:          int   = 600    # hard cap on symbols attempted per run
# DTA-UNIVERSE-COVERAGE-001: raised 120->250 -- this cap predates the Sep-2026
# universe expansion (230->500+ symbols) and was never revisited, silently
# capping daily coverage at ~24% of the real prepared universe.
SCANNER_MAX_CANDIDATES:       int   = 250    # hard cap on candidates written to store
SCANNER_MAX_RUNTIME_MINUTES:  int   = 20     # abort if scanner exceeds this
PREMARKET_MAX_RUNTIME_MINUTES: int  = 25     # abort if premarket refiner exceeds this
SCANNER_MEMORY_RETENTION_DAYS: int  = 30     # days of concentration history to keep

# ── Shadow mode (validation before live activation) ────────────────────────
# When True: prepared universe is generated and logged but does NOT influence
# execution. Allows 5-10 sessions of silent validation before Phase E goes live.
SCANNER_SHADOW_MODE: bool = False  # set True when Phase D first runs, False after validation
MOVER_DISCOVERY_V3_SHADOW_MODE: bool = True   # enable to run V3 shadow alongside Phase D (read-only, never trades)

# ── Candidate quality floor — Patch 4 ─────────────────────────────────────
# Candidates scored below this threshold by market_scanner are dropped before
# being written to the store.  Prevents weak/choppy-market candidates entering
# the prepared universe.  Do NOT weaken this dynamically.
MIN_PREPARED_SCORE: float = 0.55

# ── Absolute candidate cap — Patch 3 ──────────────────────────────────────
# Hard ceiling applied AFTER all ranking, sector-cap, and score-floor filters.
# Guarantees the prepared universe never silently expands beyond this count.
# Emits [PreparedUniverseCap] when truncation actually occurs.
# DTA-UNIVERSE-COVERAGE-001: raised 120->250 in step with SCANNER_MAX_CANDIDATES.
MAX_PREPARED_CANDIDATES: int = 250

# ── Safe mode trigger thresholds — Patch 7 ────────────────────────────────
# SAFE MODE reduces system sophistication (disables prepared universe +
# exploration) but NEVER stops the engine or closes positions.
SAFE_MODE_MAX_FALLBACK_SESSIONS: int   = 3     # >N consecutive static fallbacks → safe mode
SAFE_MODE_MAX_MISSING_LTP_PCT:   float = 50.0  # >N% of prepared symbols have LTP=0 → safe mode

# ─────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────
LOG_DIR   = os.path.join(os.path.dirname(__file__), "data", "logs")
LOG_LEVEL = os.getenv("LOG_LEVEL", "DEBUG")

# ─────────────────────────────────────────────
# NOTIFICATIONS (Telegram)
# ─────────────────────────────────────────────
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID", "")

# ─────────────────────────────────────────────
# DHAN BROKER API
# ─────────────────────────────────────────────
# Get credentials from: https://dhan.co → My Profile → API → Create App
# Leave blank to run without live broker (paper trading still works via yfinance).
DHAN_CLIENT_ID    = os.getenv("DHAN_CLIENT_ID",    "")
DHAN_ACCESS_TOKEN = os.getenv("DHAN_ACCESS_TOKEN", "")

# ─────────────────────────────────────────────
# PAPER TRADING & DATA MODE
# ─────────────────────────────────────────────
# PAPER_TRADING = True  (canonical default — system ships in paper mode)
# All orders are simulated; no real broker calls are made.
# Override via env:   PAPER_TRADING=false  (only when ready for live money)
# Override via CLI:   python run_live.py --mode paper   (explicit paper mode)
#                     python run_live.py --mode live    (requires PAPER_TRADING=false in .env)
PAPER_TRADING  = os.getenv("PAPER_TRADING", "true").lower() == "true"
USE_LIVE_DATA  = os.getenv("USE_LIVE_DATA",  "true").lower() == "true"

# ─────────────────────────────────────────────
# SELECTION INTELLIGENCE — CONTROLLED LIVE CANDIDATES (Phase 8)
# ─────────────────────────────────────────────
# Mechanism-only flag. Phase 8's controlled_live_candidates_001.py writes
# data/controlled_live_candidates.json (fingerprints that have earned
# automatic, criteria-based eligibility for controlled live consideration)
# regardless of this flag. NOTHING currently reads that file — V3
# discovery (mover_discovery_v3.py) and C2 selection (final_c2_selector.py)
# are NOT wired to consume it. This flag exists so a SEPARATE, future,
# explicit change can gate consumption without needing to revisit Phase 8's
# code. Default False. Do not flip this without a dedicated review — it is
# the one setting in this project that is one step removed from actually
# changing which stocks get selected for real/paper trades.
ENABLE_CONTROLLED_LIVE_CANDIDATES = os.getenv("ENABLE_CONTROLLED_LIVE_CANDIDATES", "false").lower() == "true"

# ─────────────────────────────────────────────
# SELECTION INTELLIGENCE — LIVE ELIGIBILITY (Phase 9)
# ─────────────────────────────────────────────
# Bridges Phase 8's CONTROLLED_LIVE_CANDIDATE fingerprints into the live
# scanner (opportunity_engine/equity_scanner_ai.py) as ONE bounded,
# additive confidence input on matching signals — never an override,
# never a buy/sell command. Gating is DATA-DRIVEN: an empty eligibility
# file (data/live_selection_eligibility.json, written only by
# scripts/knowledge_system/live_selection_eligibility_001.py) means zero
# effect. This flag exists only as an emergency kill-switch, not a
# "waiting for permission" gate — per explicit instruction, no manual
# step should be required once a fingerprint earns CONTROLLED_LIVE_
# CANDIDATE status. Default True; set False via env var to disable.
ENABLE_FINGERPRINT_EVIDENCE_IN_SCANNER = os.getenv("ENABLE_FINGERPRINT_EVIDENCE_IN_SCANNER", "true").lower() == "true"
# Bounded confidence nudge (0-10 scale, same scale as TradeSignal.confidence).
# Small relative to a full setup pattern's base confidence (5.0-9.5) so it
# can meaningfully tip a borderline candidate but never dominate the decision.
FINGERPRINT_EVIDENCE_BOOST_AMOUNT = float(os.getenv("FINGERPRINT_EVIDENCE_BOOST_AMOUNT", "0.3"))

# ─────────────────────────────────────────────
# PILOT MODE  (₹10k–₹20k beginner capital)
# ─────────────────────────────────────────────
PILOT_CAPITAL        = float(os.getenv("PILOT_CAPITAL",         20_000))
PILOT_RISK_PCT       = float(os.getenv("PILOT_RISK_PCT",         0.005))   # 0.5% → ₹100
PILOT_MAX_TRADES     = int(os.getenv("PILOT_MAX_TRADES",             2))
PILOT_DAILY_LOSS_PCT = float(os.getenv("PILOT_DAILY_LOSS_PCT",    0.02))   # 2% → ₹400/day

# ─────────────────────────────────────────────
# NSE MARKET HOLIDAYS  (update annually)
# System skips ALL trading activity on these dates.
# DTA-NSE-HOLIDAY-CALENDAR-001 (2026-10-21): the prior 2026 list had
# Diwali-Balipratipada hardcoded on Oct 20/21 -- the real NSE/BSE date is
# 10-Nov-2026 (confirmed live against nseindia.com/resources/exchange-
# communication-holidays and bseindia.com/static/markets/marketinfo/
# listholi.aspx, both pages showing the market open on 21-Oct-2026). This
# caused the system to silently skip a real trading day. Replaced with the
# full, verified NSE equities-segment 2026 list from both sources.
# ─────────────────────────────────────────────
NSE_HOLIDAYS: frozenset = frozenset({
    _dt.date(2026, 1, 15),   # MCGM Election Day (Maharashtra)
    _dt.date(2026, 1, 26),   # Republic Day
    _dt.date(2026, 3,  3),   # Holi
    _dt.date(2026, 3, 26),   # Shri Ram Navami
    _dt.date(2026, 3, 31),   # Shri Mahavir Jayanti
    _dt.date(2026, 4,  3),   # Good Friday
    _dt.date(2026, 4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
    _dt.date(2026, 5,  1),   # Maharashtra Day
    _dt.date(2026, 5, 28),   # Bakri Id
    _dt.date(2026, 6, 26),   # Muharram
    _dt.date(2026, 9, 14),   # Ganesh Chaturthi
    _dt.date(2026, 10,  2),  # Mahatma Gandhi Jayanti
    _dt.date(2026, 10, 20),  # Dussehra
    _dt.date(2026, 11, 10),  # Diwali - Balipratipada
    _dt.date(2026, 11, 24),  # Prakash Gurpurb Sri Guru Nanak Dev
    _dt.date(2026, 12, 25),  # Christmas
    # 2027: NSE circular CMTR78111 (22-Dec-2026), identical to NSE's holiday-master API (read 2027-01-01).
    # Weekend dates in the circular need no entry.
    _dt.date(2027, 1, 26),   # Republic Day
    _dt.date(2027, 3, 10),   # Id-Ul-Fitr
    _dt.date(2027, 3, 22),   # Holi
    _dt.date(2027, 3, 26),   # Good Friday
    _dt.date(2027, 4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
    _dt.date(2027, 4, 15),   # Shri Ram Navami
    _dt.date(2027, 4, 19),   # Shri Mahavir Jayanti
    _dt.date(2027, 5, 17),   # Bakri Id
    _dt.date(2027, 6, 16),   # Muharram
    _dt.date(2027, 10, 29),  # Diwali Laxmi Pujan (evening Muhurat session only)
})


def _merge_synced_nse_holidays(static: frozenset) -> frozenset:
    """Add NSE-published holidays for calendar years the static list does not cover
    (data/nse_holidays_synced.json, written by data_integrity.nse_holiday_sync). A static
    date is never overridden or removed."""
    try:
        import json as _json
        import os as _os
        _path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "data", "nse_holidays_synced.json")
        with open(_path, "r", encoding="utf-8") as _fh:
            _years = _json.load(_fh).get("years", {})
        _static_years = {_d.year for _d in static}
        _extra = {_dt.date.fromisoformat(_s) for _y, _days in _years.items()
                  if int(_y) not in _static_years for _s in _days}
        return frozenset(static | _extra)
    except Exception:
        return static


NSE_HOLIDAYS = _merge_synced_nse_holidays(NSE_HOLIDAYS)


# ─────────────────────────────────────────────
# MLS Phase 6 — Autonomous Market Learning Scheduler
# ─────────────────────────────────────────────
AMLS_ENABLED: bool = True   # set False to disable without any behaviour change


def is_nse_holiday(d: "_dt.date | None" = None) -> bool:
    """Return True if *d* (default: today) is a weekend or in the NSE holiday list."""
    _d = d or _dt.date.today()
    if _d.weekday() >= 5:   # Saturday=5, Sunday=6 — NSE never trades on weekends
        return True
    return _d in NSE_HOLIDAYS
