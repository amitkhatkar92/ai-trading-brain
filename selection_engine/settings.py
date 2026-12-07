"""Selection Engine settings. Every number carries its evidence.

Evidence (production data, 2024-09 to 2026-11, walk-forward, liquid names only):
  * movement size is predictable: rank IC 0.28 (t=46), top-40 recall 12.6/40 vs 5 random
  * direction is weakly predictable: IC 0.04-0.08 (t 6-9), decile spread 0.25-0.4%
  * short picks beat the average stock after the open; long picks do not (any horizon)
  * the edge is front-loaded: entry 10:00-10:30, exit 12:00-14:00 keeps +0.2% to +0.35% gross
"""
from __future__ import annotations

from pathlib import Path

try:
    from config import RISK_SCALE as _RISK_SCALE
except Exception:          # settings must stay importable without the full config
    _RISK_SCALE = 1.0

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data" / "selection_engine"
DB_PATH = ROOT / "data" / "market_behavior.db"

# ── universe: only names the live pipeline can actually trade ───────────────
MIN_ADV_CRORE = 50.0          # LiquidityGuard's own minimum (20-day average value traded)
MIN_BARS = 300                # a symbol needs this much history to be modelled
MIN_UNIVERSE = 150            # fewer tradeable names than this on a day: no pool
CORP_ACTION_STEP = 0.35       # a one-day move beyond this is a split/demerger, not a return

# ── pool and selection ──────────────────────────────────────────────────────
POOL_SIZE = 20
FINAL_N = 5
W_POOL = 1.0                  # pool score = rank(size) +/- W_POOL * rank(direction)
W_FINAL = 4.0                 # 5/5 score  = rank(size) +/- W_FINAL * rank(direction)

# ── models ──────────────────────────────────────────────────────────────────
TRAIN_DAYS = 250
HOLDOUT_DAYS = 60
RIDGE_LAMBDA = 50.0
REFIT_EVERY_DAYS = 7
MAG_MIN_IC = 0.10             # promotion gate: held-out IC for the size model
DIR_MIN_IC = 0.0              # promotion gate: held-out IC for the direction model

# ── trading rule evidenced for the short side ───────────────────────────────
ENTRY_NOT_BEFORE = (10, 0)    # first cycle at or after this time may enter
ENTRY_NOT_AFTER = (11, 30)
EXIT_AT = (14, 0)             # time exit for engine positions
IMPLEMENTABLE_ENTRY = (10, 0)
IMPLEMENTABLE_EXIT = (14, 0)
MAX_ENTRY_GAP_PCT = 10.0      # skip a name already moved this far from the prior close

# ── side allocation (capital follows evidence) ──────────────────────────────
ASSUMED_COST_PCT = {"SHORT": 0.20, "LONG": 0.60}   # round trip: charges + slippage; delivery costs more
ALLOC_WINDOW = 40
ALLOC_MIN_DAYS = 30
ALLOC_ACTIVATE_MEAN = 0.05    # % net per trade
ALLOC_ACTIVATE_T = 1.5        # full allocation (FINAL_N picks)
ALLOC_PROBATION_T = 0.8       # probation: PROBATION_N picks while evidence builds
PROBATION_N = 2
ALLOC_DEACTIVATE_MEAN = 0.0
LIVE_GUARD_MIN_TRADES = 30    # closed live SHORT trades in the window before real money can override the scorecard
LIVE_GUARD_DAYS = 30          # window (calendar days); also the cool-off: no trades while paused empties it

# ── order construction ──────────────────────────────────────────────────────
# The real exit is the 14:00 time exit; the stop is a disaster stop. It is capped at 5% because
# StressTestAI fails any long whose stop plus 5% slippage exceeds MAX_DRAWDOWN_PCT (10%).
STOP_ATR_MULT = 1.5
STOP_MIN_PCT = 0.010
STOP_MAX_PCT = 0.050
TARGET_RR = 2.2               # above StrategyLab's min_rr (2.0) so rounding of the target never drops it
CONFIDENCE_BASE = 6.8         # RiskManagerAI/DecisionEngine minimum; the pick is already evidence-gated
CONFIDENCE_MAX = 7.8
ENGINE_BUDGET_SHARE = 0.20    # per-position slice of deployable capital: five lane slots
ENGINE_RISK_PCT = 0.005 * _RISK_SCALE   # max loss at the stop per position, % of total capital (2x the standard 0.25%); rupee-parity if capital is added

# ── scanner gate on the signals the scanner already produces ────────────────
# The thresholds came from 666 real BUY candidates (bottom 30% by direction rank lost 0.93% more,
# t=2.5; top size quartile lost -3.4% vs -1.3..-1.9%), but they were fitted on that same data. Out of
# sample (re-run 2026-11-27 on 586 corrected candidates, split at 15 Oct) the passed-minus-vetoed
# difference was +0.70% (t=1.57) in the first half and +0.06% (t=0.10) in the second, and the SHORT
# rule has no evidence (2 scanner shorts). So the gate starts log-only: it records every decision,
# resolves it against the next session, and switches itself on only when passed names beat vetoed
# names by GATE_DISABLE_IF_VETOED_BETTER_BY on its own forward log (and off again if that reverses).
GATE_ENFORCE_DEFAULT = False
GATE_BUY_MIN_DIR_RANK = 0.30
GATE_BUY_MAX_MAG_RANK = 0.85
GATE_SHORT_MAX_DIR_RANK = 0.70
GATE_MIN_RESOLVED = 40        # veto outcomes needed before the gate can judge itself
GATE_DISABLE_IF_VETOED_BETTER_BY = 0.30   # % mean signed return

STRATEGY_NAME = "Selection_Engine"
LANE_MAX_POSITIONS = 5        # engine positions are intraday and count against their own cap
MAX_RANKS_AGE_DAYS = 5        # older ranks than this are ignored (fail open)
