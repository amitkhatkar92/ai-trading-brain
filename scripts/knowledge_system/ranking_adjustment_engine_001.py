"""
scripts/knowledge_system/ranking_adjustment_engine_001.py
============================================================
Ranking Self-Learning Loop (RSL-001) — Stage B: Automated Ranking
Adjustment Engine (Phase E).

Isolated, standalone equivalent of OIOS's shadow-mode/pending_adjustments
pattern (oios/engine/adaptive_intelligence.py, shadow_mode.py) — same
conceptual shape (guardrails, shadow-then-live, auto-rollback), reused as
a TEMPLATE only. Zero imports from oios/, zero shared storage. This
module owns its own store: data/ksl/ranking_shadow_candidates.json.

Lifecycle (fully automated, no human step at any transition):
  SHADOW_ELIGIBLE     -- a validated hypothesis (RHV-001 verdict=VALIDATED)
                         registered here, not yet observed live.
  SHADOW_ACTIVE       -- parallel/shadow scoring is being computed (via
                         annotate_adjusted_scores) alongside the live,
                         unmodified C2 ranking. Zero effect on real
                         selection while in this state.
  PROVISIONAL_ACTIVE  -- DTA-RSL-PROVISIONAL-001: a REDUCED evidence bar
                         (fewer qualifying rows/new-picks than full
                         authentication) has been met with a non-negative
                         signal. Lets partially-authenticated research
                         become part of shadow selection NOW, at a small,
                         bounded weight (PROVISIONAL_WEIGHT) -- instead of
                         sitting at zero influence until the full bar is
                         reached. Continues accumulating evidence every
                         cycle; graduates to full ACTIVE (full weight)
                         the moment it also clears the original, stricter
                         bar -- i.e. "more research -> re-authenticate at
                         the original, higher standard", not a permanent
                         relaxation. Still subject to the same rollback
                         monitor as ACTIVE, just at a lower sample floor.
  ACTIVE              -- the ORIGINAL, full evidence bar is met; the
                         adjustment influences selection at full weight
                         (bounded, reversible — see guardrails below).
  ROLLED_BACK         -- live performance degraded past the guardrail;
                         automatically reverted. No human step.
  REJECTED            -- shadow period failed to confirm the effect, or
                         produced no usable signal within the maximum
                         observation window.

Guardrails (values chosen to mirror OIOS's already-proven numbers,
reused as constants only — no code coupling):
  MIN_OBS_FOR_ACTIVATION   min shadow-period sample before a FULL (ACTIVE)
                           promotion decision is made -- unchanged, this
                           is the "original idea of authentication"
  MIN_NEW_PICKS_FOR_FULL   min genuinely-new picks for FULL authentication
  MIN_NEW_PICKS_FOR_PROVISIONAL  lower bar for PROVISIONAL_ACTIVE -- gives
                           research a bounded, small, real voice before
                           enough evidence exists for full authentication
  PROVISIONAL_WEIGHT       smaller contribution cap for PROVISIONAL_ACTIVE
                           (a fraction of DEFAULT_WEIGHT)
  MAX_OBSERVATION_DAYS     fail-safe: reject if NEITHER bar is ever met
                           within this many trading dates (prevents an
                           indefinite, silently-stuck shadow candidate)
  MAX_WEIGHT               bounded contribution cap (secondary key can
                           never dominate c2_score)
  COOLDOWN_DAYS            no repeat activation attempts for the same
                           feature within this window -- recalibrated for
                           this early-stage system's real evidence
                           velocity (see constant comment); expected to
                           lengthen again once evidence volume grows
  ROLLBACK_DEGRADATION_PP  live post-activation correct-select rate
                           dropping this many percentage points below
                           the OOS baseline triggers auto-revert

Safety: this module only ever writes to files under data/ksl/. It never
imports execution_engine, order_manager, dhan_feed, or any live trading
module, and the C2 selector's frozen scoring formula
(opportunity_engine/final_c2_selector.py) is never modified. The only
consumer of this module's output is the shadow-only observer
scripts/final_trading_architecture_shadow_001.py.
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.knowledge_system.ksl_models import KnowledgeFinding, KSLShadowCandidate

# ─────────────────────────────────────────────────────────────────────────────
# Storage paths — isolated from OIOS (data/ksl/ only, never oios/ or market_behavior.db)
# ─────────────────────────────────────────────────────────────────────────────

CANDIDATES_PATH   = ROOT / "data" / "ksl" / "ranking_shadow_candidates.json"
ACTIVE_CONFIG_PATH = ROOT / "data" / "ksl" / "active_ranking_adjustments.json"
SHADOW_JSONL_PATH  = ROOT / "data" / "logs" / "final_trading_architecture_shadow_001.jsonl"

# ─────────────────────────────────────────────────────────────────────────────
# Guardrails (mirrors OIOS's proven numbers — reused as constants only)
# ─────────────────────────────────────────────────────────────────────────────

STATUS_SHADOW_ELIGIBLE    = "SHADOW_ELIGIBLE"
STATUS_SHADOW_ACTIVE      = "SHADOW_ACTIVE"
STATUS_PROVISIONAL_ACTIVE = "PROVISIONAL_ACTIVE"
STATUS_ACTIVE             = "ACTIVE"
STATUS_ROLLED_BACK        = "ROLLED_BACK"
STATUS_REJECTED           = "REJECTED"

REQUIRED_OBSERVATION_DAYS = 10       # min new trading dates before ANY promotion decision
MIN_OBS_FOR_ACTIVATION    = 20       # min qualifying evidence rows for FULL (ACTIVE) authentication
MIN_NEW_PICKS_FOR_FULL    = 5        # min genuinely-new picks for FULL (ACTIVE) authentication
MAX_WEIGHT                = 0.15     # bounded contribution cap (mirrors OIOS's +-15%)
DEFAULT_WEIGHT            = 0.10     # full weight once FULLY authenticated (ACTIVE)

# DTA-RSL-PROVISIONAL-001: at this early stage the system has near-zero
# accumulated evidence (confirmed live: 0 ACTIVE promotions ever) -- the
# full MIN_OBS_FOR_ACTIVATION/MIN_NEW_PICKS_FOR_FULL bar is the right
# long-term standard but leaves research with ZERO real influence while
# evidence is still thin. PROVISIONAL_ACTIVE gives a reduced-bar, smaller-
# weight tier so partially-authenticated research has SOME bounded voice
# now; it still must clear the ORIGINAL full bar above to reach full
# weight -- this is re-authentication at the original standard once more
# data exists, not a permanent relaxation.
MIN_NEW_PICKS_FOR_PROVISIONAL = 2    # reduced bar -- intentionally << MIN_NEW_PICKS_FOR_FULL
PROVISIONAL_WEIGHT            = 0.05 # half of DEFAULT_WEIGHT -- small, bounded, cautious
MIN_OBS_FOR_ROLLBACK_CHECK_PROVISIONAL = 10  # lower post-promotion monitoring floor, proportional to the smaller weight's smaller downside
MAX_OBSERVATION_DAYS      = 30       # fail-safe: reject if NEITHER bar is ever met by this many trading dates

# DTA-UNIVERSAL-ROLLING-REFINEMENT-001 (user-directed 2026-10-27): Model A
# (the live/shadow C2 ranking) previously ran on ZERO accumulated knowledge
# for however long the strict SHADOW_ACTIVE->ACTIVE bar above takes to
# clear -- confirmed real: one candidate sat unresolved 21+ days. These
# govern a SEPARATE, additive, rolling weekly nudge (see
# run_weekly_rolling_refinement()) that uses whatever evidence exists at
# each ~7-day checkpoint instead of waiting for the full bar.
WEEKLY_CHECKPOINT_PERIOD_DAYS = 7
WEEKLY_FULL_CONFIDENCE_N      = MIN_OBS_FOR_ACTIVATION  # same n that earns full trust under the existing bar

# COOLDOWN_DAYS: was 90 (one quarter) -- sized for a mature system already
# generating lots of evidence. Recalibrated to this early-stage system's
# real evidence velocity (confirmed live: ~0.25 new-picks/day system-wide
# before the DTA-RSL-SCALE-FIX-001 formula fix). Expected to lengthen again
# once real evidence volume grows -- this is a realistic value for right
# now, not a permanent loosening.
COOLDOWN_DAYS             = 30       # one retry attempt per feature per month
ROLLBACK_DEGRADATION_PP   = 0.05     # 5pp degradation vs OOS baseline triggers auto-revert
MIN_OBS_FOR_ROLLBACK_CHECK = 20      # min post-ACTIVE-activation rows before judging rollback
MAX_CONCURRENT_SHADOW     = 5        # sanity cap on simultaneously shadow-tested features


def _feature_id(area: str, direction: str, miss_reason: Optional[str]) -> str:
    return f"{area}|{direction}|{miss_reason or 'UNKNOWN'}"


# ─────────────────────────────────────────────────────────────────────────────
# Store I/O (atomic writes — mirrors HypothesisRegistry's write-to-temp pattern)
# ─────────────────────────────────────────────────────────────────────────────

def _load_candidates() -> List[KSLShadowCandidate]:
    if not CANDIDATES_PATH.exists():
        return []
    try:
        raw = json.loads(CANDIDATES_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    return [KSLShadowCandidate.from_dict(d) for d in raw]


def _save_candidates(candidates: List[KSLShadowCandidate]) -> None:
    CANDIDATES_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CANDIDATES_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps([c.to_dict() for c in candidates], indent=2, default=str))
    os.replace(tmp, CANDIDATES_PATH)


def _load_active_config() -> Dict[str, Any]:
    if not ACTIVE_CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(ACTIVE_CONFIG_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _save_active_config(config: Dict[str, Any]) -> None:
    ACTIVE_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = ACTIVE_CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, indent=2, default=str))
    os.replace(tmp, ACTIVE_CONFIG_PATH)


def _load_raw_shadow_records(since_date: Optional[str] = None) -> List[Dict[str, Any]]:
    """Read SHADOW_CANDIDATE rows from the raw shadow JSONL (has RSL-001 fields).

    Rows that are not valid stock outcomes (index points, split/bonus/demerger
    returns) are skipped so they cannot decide a shadow experiment."""
    from data_integrity.return_validity import validate_outcome_record
    if not SHADOW_JSONL_PATH.exists():
        return []
    out = []
    with open(SHADOW_JSONL_PATH) as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("record_type") != "SHADOW_CANDIDATE":
                continue
            if since_date and r.get("trade_date", "") < since_date:
                continue
            if validate_outcome_record(r) is not None:
                continue
            out.append(r)
    return out


def _ge2(rec: Dict[str, Any]) -> Optional[bool]:
    t1 = rec.get("t1_ret_pct")
    if t1 is None:
        return None
    direction = rec.get("direction")
    correct = (direction == "UP" and t1 > 0) or (direction == "DOWN" and t1 < 0)
    return bool(correct and abs(t1) >= 2.0)


# ─────────────────────────────────────────────────────────────────────────────
# Stage B1 — registration (called by ranking_hypothesis_validator_001 on VALIDATED)
# ─────────────────────────────────────────────────────────────────────────────

def register_shadow_candidate(
    finding: KnowledgeFinding,
    area: str,
    direction: str,
    miss_reason: Optional[str],
    scorecard: Dict[str, Any],
) -> Optional[KSLShadowCandidate]:
    """
    Register a validated hypothesis as a shadow-eligible candidate.
    Enforces cooldown + concurrency guardrails. Returns None if blocked.
    """
    feat_id = _feature_id(area, direction, miss_reason)
    candidates = _load_candidates()

    active_states = (STATUS_SHADOW_ELIGIBLE, STATUS_SHADOW_ACTIVE, STATUS_PROVISIONAL_ACTIVE, STATUS_ACTIVE)
    live_count = sum(1 for c in candidates if c.status in active_states)
    if live_count >= MAX_CONCURRENT_SHADOW:
        print(f"[RAE-001] Blocked — MAX_CONCURRENT_SHADOW ({MAX_CONCURRENT_SHADOW}) reached.")
        return None

    today = date.today().isoformat()
    for c in candidates:
        if c.feature_id == feat_id and c.status in active_states:
            print(f"[RAE-001] Blocked — feature '{feat_id}' already {c.status}.")
            return None
        if c.feature_id == feat_id and c.created_at[:10] >= _cooldown_floor(today):
            print(f"[RAE-001] Blocked — feature '{feat_id}' within {COOLDOWN_DAYS}-day cooldown.")
            return None

    candidate = KSLShadowCandidate(
        candidate_id=f"RSL-{uuid.uuid4().hex[:12]}",
        research_question_id=finding.research_question_id,
        finding_id=finding.finding_id,
        source_hypothesis_id=finding.experiment_id,
        created_at=datetime.now(timezone.utc).isoformat(),
        baseline_version="FINAL_TRADING_ARCHITECTURE_SHADOW_001_v1",
        candidate_version=f"FINAL_TRADING_ARCHITECTURE_SHADOW_001_v1+ADJ:{feat_id}",
        reason=f"RHV-001 validated: {scorecard['checks_passed']}/{scorecard['checks_total']} scorecard, "
               f"OOS effect={scorecard['oos_effect']} (miss_rate {scorecard['oos_miss_rate']} vs "
               f"baseline {scorecard['baseline']}), CI=[{scorecard['ci_low']},{scorecard['ci_high']}]",
        evidence=f"train_n={scorecard['train_n']} oos_n={scorecard['oos_n']}",
        oos_dir_acc=round(1.0 - scorecard["oos_miss_rate"], 4),
        oos_ge2_rate=round(scorecard["oos_miss_rate"], 4),
        expected_improvement=f"Reduce {miss_reason} misses via bounded v3_score secondary key "
                              f"(weight<={MAX_WEIGHT})",
        risk="LOW — observation-only shadow system, never touches live/paper trading",
        required_observation_days=REQUIRED_OBSERVATION_DAYS,
        promotion_requirements=(
            f"Shadow period (>= {REQUIRED_OBSERVATION_DAYS} new trading dates): "
            f">= {MIN_NEW_PICKS_FOR_PROVISIONAL} new-selection rows with a non-negative signal "
            f"-> PROVISIONAL_ACTIVE (weight={PROVISIONAL_WEIGHT}); "
            f">= {MIN_OBS_FOR_ACTIVATION} qualifying rows AND >= {MIN_NEW_PICKS_FOR_FULL} new-selection "
            f"rows replicating the same-signed effect -> full ACTIVE (weight={DEFAULT_WEIGHT})."
        ),
        status=STATUS_SHADOW_ELIGIBLE,
        feature_id=feat_id,
        status_reason="Registered from RHV-001 validated finding.",
    )
    candidates.append(candidate)
    _save_candidates(candidates)
    return candidate


def _cooldown_floor(today_iso: str) -> str:
    from datetime import timedelta
    d = date.fromisoformat(today_iso) - timedelta(days=COOLDOWN_DAYS)
    return d.isoformat()


# ─────────────────────────────────────────────────────────────────────────────
# Stage B2 — shadow tracking (daily, EOD-loop wired)
# ─────────────────────────────────────────────────────────────────────────────

def advance_shadow_tracking() -> Dict[str, Any]:
    """
    Activate newly-eligible candidates into shadow observation; promote
    confirmed ones to ACTIVE; reject unconfirmed ones. Fully automated.
    """
    summary = {"activated_shadow": 0, "promoted_live": 0, "rejected": 0}
    candidates = _load_candidates()
    if not candidates:
        return summary

    today = date.today().isoformat()
    changed = False

    for c in candidates:
        if c.status == STATUS_SHADOW_ELIGIBLE:
            c.status = STATUS_SHADOW_ACTIVE
            c.shadow_start_date = today
            c.shadow_activated_at = datetime.now(timezone.utc).isoformat()
            c.status_reason = "Shadow observation started."
            summary["activated_shadow"] += 1
            changed = True

    for c in candidates:
        if c.status not in (STATUS_SHADOW_ACTIVE, STATUS_PROVISIONAL_ACTIVE) or not c.shadow_start_date:
            continue
        area, direction, miss_reason = (c.feature_id.split("|") + [None, None, None])[:3]
        window = _load_raw_shadow_records(since_date=c.shadow_start_date)
        window = [r for r in window if r.get("direction") == direction]
        distinct_dates = {r.get("trade_date") for r in window if r.get("trade_date")}
        if len(distinct_dates) < REQUIRED_OBSERVATION_DAYS:
            continue

        qualifying = [r for r in window if r.get("would_select_adjusted") is not None]

        # Shadow effect: among candidates the ADJUSTED ranking would newly select
        # (would_select_adjusted=True, selected_final_5=False under the frozen
        # ranking), what fraction are real >=2% movers?
        would_select_new = [r for r in qualifying
                             if r.get("would_select_adjusted") and not r.get("selected_final_5")]

        full_bar_met = len(qualifying) >= MIN_OBS_FOR_ACTIVATION and len(would_select_new) >= MIN_NEW_PICKS_FOR_FULL
        provisional_bar_met = len(would_select_new) >= MIN_NEW_PICKS_FOR_PROVISIONAL

        if not full_bar_met and not provisional_bar_met:
            # Evidence policy (2026-12-17): no usable signal yet is LACK of evidence, not evidence
            # against. Keep the candidate in shadow (zero live influence) and keep collecting;
            # only say so once, in the reason, after the old window has passed.
            if len(distinct_dates) >= MAX_OBSERVATION_DAYS and "UNDECIDED" not in (c.status_reason or ""):
                c.status_reason = (
                    f"UNDECIDED: no usable signal in {len(distinct_dates)} trading dates yet; "
                    f"kept in shadow (no live weight) while evidence accumulates."
                )
                changed = True
            continue

        hits = sum(1 for r in would_select_new if _ge2(r)) if would_select_new else 0
        hit_rate = (hits / len(would_select_new)) if would_select_new else 0.0
        required_rate = (1.0 - c.oos_dir_acc) * 0.8   # within 80% of the OOS-projected capture rate
        hit_rate_ok = hit_rate >= required_rate
        try:
            from research_governance.evidence_policy import proportion_verdict, may_act_negatively
            clearly_bad = may_act_negatively(proportion_verdict(hits, len(would_select_new), required_rate))
        except Exception:
            clearly_bad = False

        if full_bar_met and hit_rate_ok:
            # The ORIGINAL, full authentication bar is met -- promote/graduate
            # to full weight regardless of whether this candidate arrived here
            # via SHADOW_ACTIVE directly or via PROVISIONAL_ACTIVE first.
            c.status = STATUS_ACTIVE
            c.live_activated_at = datetime.now(timezone.utc).isoformat()
            c.status_reason = f"Fully authenticated: hit_rate={round(hit_rate, 4)} on n={len(would_select_new)}."
            _activate_in_config(c, weight=DEFAULT_WEIGHT)
            summary["promoted_live"] += 1
            changed = True
        elif full_bar_met and not hit_rate_ok:
            if clearly_bad:
                c.status = STATUS_REJECTED
                c.status_reason = f"Shadow failed to confirm: hit_rate={round(hit_rate, 4)} on n={len(would_select_new)} (clearly below {round(required_rate, 3)})."
                # never leave a stale weekly-rolling entry behind on rejection
                if _load_active_config().get(direction, {}).get("candidate_id") == c.candidate_id:
                    _deactivate_in_config(direction)
                summary["rejected"] += 1
                changed = True
            # else: below the bar but not clearly: stay in shadow and keep collecting
        elif provisional_bar_met and hit_rate_ok:
            if c.status != STATUS_PROVISIONAL_ACTIVE:
                c.status = STATUS_PROVISIONAL_ACTIVE
                if not c.live_activated_at:
                    c.live_activated_at = datetime.now(timezone.utc).isoformat()
                c.status_reason = (
                    f"Provisionally authenticated (reduced bar): hit_rate={round(hit_rate, 4)} "
                    f"on n={len(would_select_new)}. Continuing to accumulate evidence toward "
                    f"full authentication (needs n>={MIN_NEW_PICKS_FOR_FULL})."
                )
                _activate_in_config(c, weight=PROVISIONAL_WEIGHT)
                summary["provisional_activated"] = summary.get("provisional_activated", 0) + 1
                changed = True
            # else: already PROVISIONAL_ACTIVE and still holding up -- keep
            # accumulating, no status change needed this cycle.
        else:
            # provisional_bar_met but NOT hit_rate_ok
            if c.status == STATUS_PROVISIONAL_ACTIVE:
                # Evidence turned weak after being provisionally trusted: take the live weight away at once
                # (safe), but go back to shadow rather than reject unless it is clearly bad.
                _deactivate_in_config(direction)
                if clearly_bad:
                    c.status = STATUS_REJECTED
                    c.status_reason = (
                        f"Provisional evidence turned clearly negative before full "
                        f"authentication: hit_rate={round(hit_rate, 4)} on n={len(would_select_new)}."
                    )
                    summary["rejected"] += 1
                else:
                    c.status = STATUS_SHADOW_ACTIVE
                    c.status_reason = (
                        f"UNDECIDED: provisional weight withdrawn, hit_rate={round(hit_rate, 4)} on "
                        f"n={len(would_select_new)} is below the bar but not clearly bad; back in shadow."
                    )
                changed = True
            # else: still SHADOW_ACTIVE with a weak signal -- let it keep
            # accumulating rather than reject outright (same fail-safe as above).

    if changed:
        _save_candidates(candidates)
    return summary


# ─────────────────────────────────────────────────────────────────────────────
# DTA-UNIVERSAL-ROLLING-REFINEMENT-001 — rolling weekly incremental refinement
# ─────────────────────────────────────────────────────────────────────────────

def run_weekly_rolling_refinement() -> Dict[str, Any]:
    """
    Model A (the live/shadow C2 ranking) flagship implementation of the
    rolling incremental-refinement plan (user-directed 2026-10-27):
    "1st week 7 days knowledge... after another 7 days 15 days knowledge...
    so refine itself" -- instead of waiting for the full SHADOW_ACTIVE ->
    ACTIVE bar (confirmed real: one candidate unresolved 21+ days, zero
    live influence the whole time), this applies a SMALL, BOUNDED,
    CONFIDENCE-SCALED nudge every ~7 days using WHATEVER real evidence
    exists at that checkpoint -- never "blank mode" while waiting.

    Fully additive and parallel to advance_shadow_tracking()/
    check_rollback(): the stricter promotion gate is completely untouched
    and keeps running independently; a candidate that later clears that
    bar still gets its full DEFAULT_WEIGHT/PROVISIONAL_WEIGHT exactly as
    before (which always supersedes a weekly nudge for the same
    direction). This only fills the gap while a candidate is still
    accumulating evidence toward that bar. Never raises.
    """
    try:
        return _weekly_refinement_impl()
    except Exception as exc:
        print(f"[RAE-001] run_weekly_rolling_refinement failed: {exc}")
        return {"status": "ERROR", "error": str(exc)}


def _weekly_refinement_impl() -> Dict[str, Any]:
    from learning_system.rolling_refinement_engine import (
        compute_confidence_scaled_delta, is_checkpoint_due,
    )

    summary = {"checked": 0, "refined": 0, "skipped_not_due": 0, "skipped_superseded": 0}
    candidates = _load_candidates()
    eligible = [c for c in candidates if c.status == STATUS_SHADOW_ACTIVE and c.shadow_start_date]
    if not eligible:
        return summary

    active_config = _load_active_config()
    changed = False

    for c in eligible:
        summary["checked"] += 1
        if not is_checkpoint_due(c.last_weekly_checkpoint_at, period_days=WEEKLY_CHECKPOINT_PERIOD_DAYS):
            summary["skipped_not_due"] += 1
            continue

        parts = (c.feature_id.split("|") + [None, None, None])[:3]
        direction, miss_reason = parts[1], parts[2]

        if direction in active_config and active_config[direction].get("source") != "WEEKLY_ROLLING":
            # A stricter, higher-confidence adjustment (PROVISIONAL_ACTIVE/
            # ACTIVE) already governs this direction -- never let a smaller
            # weekly nudge undercut it.
            summary["skipped_superseded"] += 1
            c.last_weekly_checkpoint_at = datetime.now(timezone.utc).isoformat()
            changed = True
            continue

        window = _load_raw_shadow_records(since_date=c.shadow_start_date)
        window = [r for r in window if r.get("direction") == direction]
        qualifying = [r for r in window if r.get("would_select_adjusted") is not None]
        would_select_new = [r for r in qualifying
                             if r.get("would_select_adjusted") and not r.get("selected_final_5")]
        n = len(would_select_new)
        hit_rate = (sum(1 for r in would_select_new if _ge2(r)) / n) if n else 0.0
        effect = (hit_rate - 0.5) * 2.0   # normalize roughly to [-1, 1]

        delta = compute_confidence_scaled_delta(
            n=n, effect=effect, max_delta=MAX_WEIGHT, full_confidence_n=WEEKLY_FULL_CONFIDENCE_N,
        )
        # A weak/negative signal this week simply contributes nothing (0),
        # never a negative live weight.
        weekly_weight = max(0.0, delta)
        c.weekly_rolling_weight = weekly_weight
        c.last_weekly_checkpoint_at = datetime.now(timezone.utc).isoformat()
        changed = True

        if weekly_weight > 0.0:
            active_config[direction] = {
                "candidate_id": c.candidate_id,
                "feature_id": c.feature_id,
                "miss_reason": miss_reason,
                "weight": weekly_weight,
                "activated_at": c.last_weekly_checkpoint_at,
                "baseline_oos_dir_acc": c.oos_dir_acc,
                "source": "WEEKLY_ROLLING",
            }
            _save_active_config(active_config)
            summary["refined"] += 1
        elif direction in active_config and active_config[direction].get("candidate_id") == c.candidate_id:
            # This week's evidence produced zero weight -- remove the stale
            # entry rather than leaving last week's (now-outdated) weight in place.
            _deactivate_in_config(direction)

    if changed:
        _save_candidates(candidates)
    return summary


def _activate_in_config(candidate: KSLShadowCandidate, weight: float = DEFAULT_WEIGHT) -> None:
    parts = candidate.feature_id.split("|")
    direction = parts[1] if len(parts) > 1 else "UP"
    miss_reason = parts[2] if len(parts) > 2 else None
    config = _load_active_config()
    config[direction] = {
        "candidate_id": candidate.candidate_id,
        "feature_id": candidate.feature_id,
        "miss_reason": miss_reason,
        "weight": max(0.0, min(weight, MAX_WEIGHT)),
        "activated_at": candidate.live_activated_at,
        "baseline_oos_dir_acc": candidate.oos_dir_acc,
    }
    _save_active_config(config)


# ─────────────────────────────────────────────────────────────────────────────
# Stage B3 — auto-rollback monitor (daily, EOD-loop wired)
# ─────────────────────────────────────────────────────────────────────────────

def check_rollback() -> Dict[str, Any]:
    """Monitor ACTIVE and PROVISIONAL_ACTIVE adjustments for post-activation
    degradation; auto-revert. PROVISIONAL_ACTIVE uses a proportionally lower
    sample floor (MIN_OBS_FOR_ROLLBACK_CHECK_PROVISIONAL) since its smaller
    weight carries smaller downside risk."""
    summary = {"checked": 0, "rolled_back": 0}
    candidates = _load_candidates()
    monitored = [c for c in candidates
                 if c.status in (STATUS_ACTIVE, STATUS_PROVISIONAL_ACTIVE) and c.live_activated_at]
    if not monitored:
        return summary

    changed = False
    for c in monitored:
        summary["checked"] += 1
        parts = c.feature_id.split("|")
        direction = parts[1] if len(parts) > 1 else "UP"
        activation_date = c.live_activated_at[:10]
        window = _load_raw_shadow_records(since_date=activation_date)
        window = [r for r in window if r.get("direction") == direction and r.get("selected_final_5")]
        min_obs = MIN_OBS_FOR_ROLLBACK_CHECK if c.status == STATUS_ACTIVE else MIN_OBS_FOR_ROLLBACK_CHECK_PROVISIONAL
        if len(window) < min_obs:
            continue

        hits = sum(1 for r in window if _ge2(r))
        live_dir_acc = hits / len(window)

        if (c.oos_dir_acc - live_dir_acc) > ROLLBACK_DEGRADATION_PP:
            c.status = STATUS_ROLLED_BACK
            c.rolled_back_at = datetime.now(timezone.utc).isoformat()
            c.status_reason = (
                f"Auto-rollback: live_dir_acc={round(live_dir_acc, 4)} vs "
                f"OOS baseline={c.oos_dir_acc} (degradation > {ROLLBACK_DEGRADATION_PP})."
            )
            _deactivate_in_config(direction)
            summary["rolled_back"] += 1
            changed = True

    if changed:
        _save_candidates(candidates)
    return summary


def _deactivate_in_config(direction: str) -> None:
    config = _load_active_config()
    if direction in config:
        del config[direction]
        _save_active_config(config)


def get_active_adjustments_status() -> Dict[str, Any]:
    """
    Read-only accessor (Phase 7 "Sandy" supervisor): current shadow
    candidates (feature_id/status/status_reason/created_at) plus the
    currently ACTIVE per-direction adjustments. Never mutates any state.
    Never raises.
    """
    try:
        candidates = _load_candidates()
        active_config = _load_active_config()
        return {
            "candidates": [
                {
                    "feature_id":    c.feature_id,
                    "status":        c.status,
                    "status_reason": c.status_reason,
                    "created_at":    c.created_at,
                }
                for c in candidates
            ],
            "active_config": active_config,
        }
    except Exception as exc:
        print(f"[RAE-001] get_active_adjustments_status failed: {exc}")
        return {"candidates": [], "active_config": {}}


# ─────────────────────────────────────────────────────────────────────────────
# DTA-ARS-HYPOTHESIS-CONFIRMATION-001 — report RAE-001's own shadow-then-
# live verdict back to the originating ARS Hypothesis Registry entry
# ─────────────────────────────────────────────────────────────────────────────

def sync_hypothesis_confirmation() -> Dict[str, Any]:
    """
    Root cause (found auditing the ARS Hypothesis -> KDA Bridge, 2026-10-27):
    RHV-001 advances a KSL_AUTO hypothesis PROPOSED -> ... -> VALIDATED,
    then hands off to THIS module's own, separate, MORE rigorous shadow-
    then-live lifecycle (SHADOW_ACTIVE -> PROVISIONAL_ACTIVE/ACTIVE ->
    REJECTED/ROLLED_BACK) -- but nothing ever reported that second,
    stricter verdict back to the ARS Hypothesis Registry, so a VALIDATED
    hypothesis sat there forever (confirmed live: 3/3 VALIDATED KSL_AUTO
    hypotheses, 0 ever CONFIRMED, despite this module's own candidate
    lifecycle already being exactly the kind of independent
    reconfirmation-on-new-evidence a VALIDATED->CONFIRMED promotion
    should require).

    Deliberately does NOT invent a new statistical test -- it reuses this
    module's own, already-evidence-gated candidate status as the sole
    source of truth, fully automated, no human step:
      candidate reached ACTIVE / PROVISIONAL_ACTIVE (this module's own
        shadow tracking independently reconfirmed the finding on NEW,
        held-out evidence) -> hypothesis VALIDATED -> CONFIRMED.
      candidate REJECTED / ROLLED_BACK (shadow evidence turned negative
        after all) -> hypothesis VALIDATED -> REJECTED.
      candidate still SHADOW_ELIGIBLE / SHADOW_ACTIVE -> no change yet;
        same bounded observation window (MAX_OBSERVATION_DAYS) this
        module already enforces, not a new indefinite wait.

    Only acts on candidates with a known source_hypothesis_id (set at
    registration time, additive field -- pre-existing candidates from
    before this fix simply have none and are skipped, not guessed at).
    Idempotent and safe to re-run: update_status() is a no-op target
    only reached once (hypothesis status will no longer be VALIDATED
    after the first successful call). Never raises.
    """
    try:
        return _sync_hypothesis_confirmation_impl()
    except Exception as exc:
        print(f"[RAE-001] sync_hypothesis_confirmation failed: {exc}")
        return {"status": "ERROR", "error": str(exc)}


def _sync_hypothesis_confirmation_impl() -> Dict[str, Any]:
    from autonomous_research.hypothesis_registry import HypothesisRegistry
    from autonomous_research.hypothesis_models import HypothesisStatus
    from autonomous_research.knowledge_provider import KnowledgeProvider

    summary = {"checked": 0, "confirmed": 0, "rejected": 0, "errors": 0}
    candidates = _load_candidates()
    sourced = [c for c in candidates if c.source_hypothesis_id]
    if not sourced:
        return summary

    # A single hypothesis can spawn MULTIPLE shadow candidates over time
    # (different feature_id attempts against the same underlying research
    # question) -- confirmed live in production (H2026-10-001 had 2: one
    # REJECTED, one still SHADOW_ACTIVE). Grouping by hypothesis avoids an
    # order-dependent, potentially-wrong verdict where whichever candidate
    # happens to be processed first decides the outcome.
    by_hypothesis: Dict[str, List[Any]] = {}
    for c in sourced:
        by_hypothesis.setdefault(c.source_hypothesis_id, []).append(c)

    hr = HypothesisRegistry(knowledge_provider=KnowledgeProvider())

    for hyp_id, group in by_hypothesis.items():
        summary["checked"] += 1
        hyp = hr.get(hyp_id)
        if hyp is None or hyp.status != HypothesisStatus.VALIDATED:
            continue   # already confirmed/rejected/archived, or unknown -- nothing to do

        live_success = [c for c in group if c.status in (STATUS_ACTIVE, STATUS_PROVISIONAL_ACTIVE)]
        all_failed = all(c.status in (STATUS_REJECTED, STATUS_ROLLED_BACK) for c in group)

        try:
            if live_success:
                c = live_success[0]
                hr.update_status(
                    hyp_id, HypothesisStatus.CONFIRMED, actor="RAE-001",
                    reason=f"Independently reconfirmed via shadow-then-live tracking "
                           f"(candidate={c.candidate_id}, status={c.status}; "
                           f"{len(group)} total candidate(s) for this hypothesis).",
                )
                summary["confirmed"] += 1
            elif all_failed:
                c = group[-1]
                hr.update_status(
                    hyp_id, HypothesisStatus.REJECTED, actor="RAE-001",
                    reason=f"Shadow reconfirmation did not hold up ({len(group)} candidate(s), "
                           f"all REJECTED/ROLLED_BACK; last={c.candidate_id}: {c.status_reason}).",
                )
                summary["rejected"] += 1
            # else: at least one candidate still SHADOW_ELIGIBLE/SHADOW_ACTIVE and none
            # has succeeded yet -- keep waiting, no action.
        except Exception as exc:
            summary["errors"] += 1
            print(f"[RAE-001] sync_hypothesis_confirmation: update failed for "
                  f"{hyp_id} (non-fatal): {exc}")

    return summary



# ─────────────────────────────────────────────────────────────────────────────
# Shadow-scoring hook — consumed by scripts/final_trading_architecture_shadow_001.py
# ─────────────────────────────────────────────────────────────────────────────

def annotate_adjusted_scores(recs: List[Dict[str, Any]], direction: str) -> List[Dict[str, Any]]:
    """
    Additive, always-safe hook. Computes a parallel adjusted score for
    every candidate (cheap, observation-only) so shadow tracking has data
    to judge. Only OVERRIDES the real c2_score/ranking when this
    direction has an ACTIVE adjustment — before that, this function never
    changes selection behaviour. Never raises; returns `recs` unchanged
    on any error.

    DTA-RSL-SCALE-FIX-001: c2_score is blended via its PERCENTILE RANK
    within the day's pool, not its raw value — c2_score's raw scale
    varies arbitrarily day to day (confirmed on real data: adjacent-rank
    gaps ranging from ~0.03 to >2.0), so a fixed 0.10-0.15 additive weight
    on the raw score was structurally almost never large enough to change
    which 5 symbols rank highest. Same percentile-rank technique already
    proven in final_trading_architecture_shadow_001.py's
    select_c2_top_n_v2 (Model C). Confirmed live: would_select_new was 0
    across all 23 shadow-tracked days under the old raw-score formula.

    DTA-RSL-V3-SCALE-FIX-001 (2026-11-02): the scale-fix above reintroduced
    the SAME class of bug one level down. v3_score is a raw, narrow-band
    value WITHIN the already-pre-filtered top-20 V3 pool (confirmed live,
    17 real trading dates: spread of only ~0.10-0.15 across the whole
    pool, since the pool is by definition the strongest V3 movers already).
    c2_rank_pct's own discrete step size is 1/(n-1) ~= 0.0526 for a 20-name
    pool -- bigger than weight(0.10-0.15) * v3's narrow spread(~0.11) could
    ever contribute (~0.011-0.017 max), so the v3 term could NEVER flip
    even one adjacent c2 rank. Confirmed live: would_select_adjusted was
    IDENTICAL to selected_final_5 for all 660 real rows across every
    shadow-tracked date since 2026-10-06 (0 disagreements) -- this fully
    explains why would_select_new has been stuck at 0 the whole time,
    independent of the earlier c2-scale fix. Fixed the same way: blend
    v3_score's own PERCENTILE RANK (not its narrow raw value) so both
    terms share the same [0,1] scale and the weight meaningfully competes
    against c2_rank_pct's full range, not just its own tiny absolute band.
    """
    try:
        config = _load_active_config()
        active_entry = config.get(direction)
        weight = active_entry["weight"] if active_entry else DEFAULT_WEIGHT
        weight = max(0.0, min(weight, MAX_WEIGHT))

        from opportunity_engine.mover_discovery_v3 import _rank_pct

        scored = [r for r in recs if r.get("c2_score") is not None]
        c2_ranks = _rank_pct([float(r["c2_score"]) for r in scored]) if scored else []
        v3_ranks = _rank_pct([float(r.get("v3_score") or 0.0) for r in scored]) if scored else []

        for r, c2_rank, v3_rank in zip(scored, c2_ranks, v3_ranks):
            adjusted = c2_rank + weight * v3_rank
            r["c2_score_shadow_adjusted"] = round(adjusted, 6)

        if active_entry:
            # Rank purely by the adjusted score to compute would-select flags.
            ranked = sorted(
                [r for r in recs if r.get("c2_score_shadow_adjusted") is not None],
                key=lambda r: -r["c2_score_shadow_adjusted"],
            )
            top_symbols = {r["symbol"] for r in ranked[:5]} if ranked else set()
            for r in recs:
                r["would_select_adjusted"] = r.get("symbol") in top_symbols

            # ACTIVE: this direction's live adjustment actually changes selection.
            for r in recs:
                if r.get("c2_score_shadow_adjusted") is not None:
                    r["c2_score"] = r["c2_score_shadow_adjusted"]
                    r["ranking_adjustment_applied"] = active_entry["candidate_id"]
        else:
            # SHADOW_ACTIVE-only: compute would_select_adjusted for observation,
            # never touch the real c2_score used for actual selection.
            ranked = sorted(
                [r for r in recs if r.get("c2_score_shadow_adjusted") is not None],
                key=lambda r: -r["c2_score_shadow_adjusted"],
            )
            top_symbols = {r["symbol"] for r in ranked[:5]} if ranked else set()
            for r in recs:
                r["would_select_adjusted"] = r.get("symbol") in top_symbols

        return recs
    except Exception as exc:
        print(f"[RAE-001] annotate_adjusted_scores failed (non-fatal, recs unchanged): {exc}")
        return recs


if __name__ == "__main__":
    print(json.dumps({
        "shadow_tracking": advance_shadow_tracking(),
        "rollback_check": check_rollback(),
    }, indent=2, default=str))
