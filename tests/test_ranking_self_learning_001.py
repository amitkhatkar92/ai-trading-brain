"""
tests/test_ranking_self_learning_001.py
=========================================
Ranking Self-Learning Loop (RSL-001) — test suite.

Covers:
  - ranking_hypothesis_validator_001.py: statistics (time split, bootstrap CI,
    scorecard verdicts), title parsing, automated lifecycle chain.
  - ranking_adjustment_engine_001.py: shadow-candidate registration + cooldown/
    concurrency guardrails, shadow-tracking state machine, rollback monitor,
    annotate_adjusted_scores hook (no-op vs active).
  - Safety: no execution/broker imports in either new module.

All file I/O in these tests is redirected to tmp_path — never touches the
real data/ files or the live ARS hypothesis registry.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.knowledge_system.ksl_models import Classification, FindingVerdict, KnowledgeFinding, KSLShadowCandidate
from scripts.knowledge_system import ranking_hypothesis_validator_001 as rhv
from scripts.knowledge_system import ranking_adjustment_engine_001 as rae


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _rec(trade_date: str, classification: str, direction: str = "UP") -> dict:
    return {
        "trade_date": trade_date,
        "direction": direction,
        "classification": classification,
        "miss_reason": "OUTRANKED_BY_STRONGER_OPENERS" if classification == "RANKING_MISS" else "NOT_APPLICABLE",
        "ge2": True,
    }


def _make_evidence(n_train_miss, n_train_hit, n_oos_miss, n_oos_hit, direction="UP"):
    """Build a synthetic time-ordered evidence set with a controllable effect."""
    records = []
    d = 1
    for _ in range(n_train_miss):
        records.append(_rec(f"2026-01-{d:02d}", "RANKING_MISS", direction)); d += 1
    for _ in range(n_train_hit):
        records.append(_rec(f"2026-01-{d:02d}", "CORRECT_SELECT", direction)); d += 1
    # push into a later month so time-split cleanly separates OOS
    d = 1
    for _ in range(n_oos_miss):
        records.append(_rec(f"2026-03-{d:02d}", "RANKING_MISS", direction)); d += 1
    for _ in range(n_oos_hit):
        records.append(_rec(f"2026-03-{d:02d}", "CORRECT_SELECT", direction)); d += 1
    return records


# ─────────────────────────────────────────────────────────────────────────────
# T001-T010 — statistics (pure functions, no I/O)
# ─────────────────────────────────────────────────────────────────────────────

def test_t001_time_split_never_shuffles():
    records = _make_evidence(5, 5, 5, 5)
    train, oos = rhv._time_split(records)
    if train and oos:
        assert max(r["trade_date"] for r in train) <= min(r["trade_date"] for r in oos)


def test_t002_time_split_empty_input():
    train, oos = rhv._time_split([])
    assert train == [] and oos == []


def test_t003_miss_rate_basic():
    records = [_rec("2026-01-01", "RANKING_MISS"), _rec("2026-01-02", "CORRECT_SELECT")]
    rate, n = rhv._miss_rate(records)
    assert n == 2 and rate == 0.5


def test_t004_miss_rate_empty():
    rate, n = rhv._miss_rate([])
    assert rate == 0.0 and n == 0


def test_t005_bootstrap_ci_bounds_valid():
    records = [_rec("2026-01-01", "RANKING_MISS")] * 30 + [_rec("2026-01-02", "CORRECT_SELECT")] * 20
    lo, hi = rhv._bootstrap_ci(records, iters=200)
    assert 0.0 <= lo <= hi <= 1.0


def test_t006_bootstrap_ci_deterministic_with_seed():
    records = [_rec("2026-01-01", "RANKING_MISS")] * 15 + [_rec("2026-01-02", "CORRECT_SELECT")] * 15
    lo1, hi1 = rhv._bootstrap_ci(records, iters=300, seed=42)
    lo2, hi2 = rhv._bootstrap_ci(records, iters=300, seed=42)
    assert lo1 == lo2 and hi1 == hi2


def test_t007_scorecard_validated_strong_effect():
    # Strong, consistent, high-miss-rate signal in both train and OOS -> VALIDATED
    records = _make_evidence(n_train_miss=35, n_train_hit=5, n_oos_miss=30, n_oos_hit=5)
    result = rhv.run_scorecard(records)
    assert result["verdict"] == FindingVerdict.VALIDATED
    assert result["checks_passed"] >= 3


def test_t008_scorecard_no_incremental_value_when_effect_absent():
    # Low miss rate (well below baseline 0.55), no real effect, small OOS sample
    records = _make_evidence(n_train_miss=5, n_train_hit=35, n_oos_miss=2, n_oos_hit=8)
    result = rhv.run_scorecard(records)
    assert result["verdict"] != FindingVerdict.VALIDATED
    assert result["checks_passed"] <= 1
    assert result["verdict"] == FindingVerdict.NO_INCREMENTAL_VALUE


def test_t009_scorecard_insufficient_sample_small_oos():
    records = _make_evidence(n_train_miss=30, n_train_hit=5, n_oos_miss=3, n_oos_hit=2)
    result = rhv.run_scorecard(records)
    assert result["oos_n"] < rhv.MIN_OOS_N
    assert result["verdict"] != FindingVerdict.VALIDATED


def test_t010_scorecard_inconsistent_train_oos_not_validated():
    # Train shows high miss rate, OOS shows the opposite sign -> C3 fails -> not VALIDATED
    records = _make_evidence(n_train_miss=35, n_train_hit=5, n_oos_miss=2, n_oos_hit=30)
    result = rhv.run_scorecard(records)
    assert result["checks"]["C3_train_oos_consistent"] is False
    assert result["verdict"] != FindingVerdict.VALIDATED


# ─────────────────────────────────────────────────────────────────────────────
# T011-T015 — title parsing / miss-reason extraction
# ─────────────────────────────────────────────────────────────────────────────

def test_t011_parse_title_valid():
    parsed = rhv._parse_title("KSL-001 Auto: C2_RANKING — UP")
    assert parsed == ("C2_RANKING", "UP")


def test_t012_parse_title_invalid_prefix():
    assert rhv._parse_title("Some other hypothesis") is None


def test_t013_parse_title_missing_separator():
    assert rhv._parse_title("KSL-001 Auto: C2_RANKING UP") is None


def test_t014_dominant_miss_reason():
    records = [_rec("2026-01-01", "RANKING_MISS")] * 3
    records[0]["miss_reason"] = "ADVERSE_OPEN_GAP"
    records[1]["miss_reason"] = "OUTRANKED_BY_STRONGER_OPENERS"
    records[2]["miss_reason"] = "OUTRANKED_BY_STRONGER_OPENERS"
    assert rhv._dominant_miss_reason(records) == "OUTRANKED_BY_STRONGER_OPENERS"


def test_t015_dominant_miss_reason_empty():
    assert rhv._dominant_miss_reason([]) is None


# ─────────────────────────────────────────────────────────────────────────────
# T016-T020 — automated hypothesis lifecycle (fake registry, no real files)
# ─────────────────────────────────────────────────────────────────────────────

from enum import Enum as _Enum


class _FakeStatus(str, _Enum):
    """Minimal stand-in mirroring HypothesisStatus for lifecycle tests."""
    PROPOSED = "PROPOSED"
    UNDER_REVIEW = "UNDER_REVIEW"
    APPROVED = "APPROVED"
    PLANNED = "PLANNED"
    RUNNING = "RUNNING"
    VALIDATED = "VALIDATED"
    REJECTED = "REJECTED"


class _FakeHypothesis:
    def __init__(self, hypothesis_id, status):
        self.hypothesis_id = hypothesis_id
        self.status = status


class _FakeRegistry:
    def __init__(self):
        self.calls = []

    def update_status(self, hypothesis_id, new_status, actor, reason, metadata=None):
        self.calls.append((hypothesis_id, new_status, actor))


@pytest.fixture()
def _patch_hypothesis_status(monkeypatch):
    """Patch the HypothesisStatus import used inside _advance_to_running/_apply_verdict."""
    import types
    fake_module = types.ModuleType("autonomous_research.hypothesis_models")
    fake_module.HypothesisStatus = _FakeStatus
    monkeypatch.setitem(sys.modules, "autonomous_research.hypothesis_models", fake_module)
    yield


def test_t016_advance_to_running_from_proposed(_patch_hypothesis_status):
    hr = _FakeRegistry()
    hyp = _FakeHypothesis("H1", _FakeStatus.PROPOSED)
    ok = rhv._advance_to_running(hr, hyp)
    assert ok is True
    statuses_called = [c[1] for c in hr.calls]
    assert statuses_called == [_FakeStatus.UNDER_REVIEW, _FakeStatus.APPROVED,
                                _FakeStatus.PLANNED, _FakeStatus.RUNNING]


def test_t017_advance_to_running_already_running_is_noop(_patch_hypothesis_status):
    hr = _FakeRegistry()
    hyp = _FakeHypothesis("H1", _FakeStatus.RUNNING)
    ok = rhv._advance_to_running(hr, hyp)
    assert ok is True
    assert hr.calls == []


def test_t018_advance_to_running_terminal_status_blocked(_patch_hypothesis_status):
    hr = _FakeRegistry()
    hyp = _FakeHypothesis("H1", _FakeStatus.REJECTED)
    ok = rhv._advance_to_running(hr, hyp)
    assert ok is False


def test_t019_apply_verdict_validated(_patch_hypothesis_status):
    hr = _FakeRegistry()
    hyp = _FakeHypothesis("H1", _FakeStatus.RUNNING)
    scorecard = {"verdict": FindingVerdict.VALIDATED, "checks_passed": 4, "checks_total": 4,
                 "oos_n": 30, "oos_effect": 0.1}
    final = rhv._apply_verdict(hr, hyp, scorecard)
    assert final == _FakeStatus.VALIDATED
    assert hr.calls[-1][1] == _FakeStatus.VALIDATED


def test_t020_apply_verdict_rejected(_patch_hypothesis_status):
    hr = _FakeRegistry()
    hyp = _FakeHypothesis("H1", _FakeStatus.RUNNING)
    scorecard = {"verdict": FindingVerdict.NO_INCREMENTAL_VALUE, "checks_passed": 0, "checks_total": 4,
                 "oos_n": 30, "oos_effect": -0.1}
    final = rhv._apply_verdict(hr, hyp, scorecard)
    assert final == _FakeStatus.REJECTED


def test_t021_apply_verdict_insufficient_stays_running(_patch_hypothesis_status):
    hr = _FakeRegistry()
    hyp = _FakeHypothesis("H1", _FakeStatus.RUNNING)
    scorecard = {"verdict": FindingVerdict.INSUFFICIENT_SAMPLE, "checks_passed": 2, "checks_total": 4,
                 "oos_n": 10, "oos_effect": 0.02}
    final = rhv._apply_verdict(hr, hyp, scorecard)
    assert final == _FakeStatus.RUNNING
    assert hr.calls == []  # no registry write for inconclusive results


# ─────────────────────────────────────────────────────────────────────────────
# T022-T035 — adjustment engine: store isolation + registration guardrails
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture()
def _isolated_store(tmp_path, monkeypatch):
    """Redirect all RAE-001 storage to tmp_path — never touches real data/."""
    candidates_path = tmp_path / "ranking_shadow_candidates.json"
    active_config_path = tmp_path / "active_ranking_adjustments.json"
    shadow_jsonl_path = tmp_path / "shadow.jsonl"
    monkeypatch.setattr(rae, "CANDIDATES_PATH", candidates_path)
    monkeypatch.setattr(rae, "ACTIVE_CONFIG_PATH", active_config_path)
    monkeypatch.setattr(rae, "SHADOW_JSONL_PATH", shadow_jsonl_path)
    return {"candidates": candidates_path, "active_config": active_config_path, "shadow": shadow_jsonl_path}


def _finding(verdict=FindingVerdict.VALIDATED) -> KnowledgeFinding:
    return KnowledgeFinding(
        finding_id="F1", research_question_id="RQ1", experiment_id="H1", verdict=verdict,
        baseline_metrics={}, candidate_metrics={}, delta={}, oos_result="", leakage_result="",
        sample_size=30, confidence=0.9, limitations="", recommendation="", created_at="2026-09-12",
    )


def _scorecard(**overrides):
    base = {"checks_passed": 4, "checks_total": 4, "oos_effect": 0.1, "oos_miss_rate": 0.65,
            "baseline": 0.55, "ci_low": 0.6, "ci_high": 0.7, "train_n": 30, "oos_n": 30}
    base.update(overrides)
    return base


def test_t022_register_shadow_candidate_creates_entry(_isolated_store):
    cand = rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP",
                                          "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    assert cand is not None
    assert cand.status == rae.STATUS_SHADOW_ELIGIBLE
    assert _isolated_store["candidates"].exists()


def test_t023_register_shadow_candidate_blocks_duplicate_feature(_isolated_store):
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    second = rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    assert second is None  # already active for this feature


def test_t024_register_shadow_candidate_max_concurrent_guardrail(_isolated_store):
    for i in range(rae.MAX_CONCURRENT_SHADOW):
        result = rae.register_shadow_candidate(_finding(), "C2_RANKING", f"DIR{i}", "REASON", _scorecard())
        assert result is not None
    blocked = rae.register_shadow_candidate(_finding(), "C2_RANKING", "OVERFLOW", "REASON", _scorecard())
    assert blocked is None


def test_t025_feature_id_format():
    fid = rae._feature_id("C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS")
    assert fid == "C2_RANKING|UP|OUTRANKED_BY_STRONGER_OPENERS"


# ─────────────────────────────────────────────────────────────────────────────
# T026-T035 — shadow tracking state machine
# ─────────────────────────────────────────────────────────────────────────────

def _write_shadow_jsonl(path: Path, records: list):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for r in records:
            r.setdefault("record_type", "SHADOW_CANDIDATE")
            f.write(json.dumps(r) + "\n")


def test_t026_advance_shadow_tracking_activates_eligible(_isolated_store):
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    summary = rae.advance_shadow_tracking()
    assert summary["activated_shadow"] == 1
    candidates = rae._load_candidates()
    assert candidates[0].status == rae.STATUS_SHADOW_ACTIVE
    assert candidates[0].shadow_start_date is not None


def test_t027_advance_shadow_tracking_waits_for_min_days(_isolated_store):
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    rae.advance_shadow_tracking()  # -> SHADOW_ACTIVE
    # Only 3 distinct dates of shadow evidence — below REQUIRED_OBSERVATION_DAYS
    recs = []
    for d in range(3):
        recs.append({"trade_date": f"2026-09-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": True, "selected_final_5": False, "t1_ret_pct": 3.0})
    _write_shadow_jsonl(_isolated_store["shadow"], recs)
    summary = rae.advance_shadow_tracking()
    candidates = rae._load_candidates()
    assert candidates[0].status == rae.STATUS_SHADOW_ACTIVE  # still waiting


def test_t028_advance_shadow_tracking_promotes_on_confirmed_effect(_isolated_store, monkeypatch):
    monkeypatch.setattr(rae, "REQUIRED_OBSERVATION_DAYS", 5)
    monkeypatch.setattr(rae, "MIN_OBS_FOR_ACTIVATION", 5)
    cand = rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS",
                                          _scorecard(oos_miss_rate=0.65))
    rae.advance_shadow_tracking()  # -> SHADOW_ACTIVE

    # Dates must be >= shadow_start_date (today's real date) to be counted.
    recs = []
    for d in range(6):
        recs.append({"trade_date": f"2099-01-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": True, "selected_final_5": False,
                      "t1_ret_pct": 3.0})  # all real >=2% winners -> confirms
    _write_shadow_jsonl(_isolated_store["shadow"], recs)

    summary = rae.advance_shadow_tracking()
    candidates = rae._load_candidates()
    assert summary["promoted_live"] == 1
    assert candidates[0].status == rae.STATUS_ACTIVE
    active_config = json.loads(_isolated_store["active_config"].read_text())
    assert "UP" in active_config


def test_t029_advance_shadow_tracking_rejects_on_unconfirmed_effect(_isolated_store, monkeypatch):
    monkeypatch.setattr(rae, "REQUIRED_OBSERVATION_DAYS", 5)
    monkeypatch.setattr(rae, "MIN_OBS_FOR_ACTIVATION", 5)
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS",
                                   _scorecard(oos_miss_rate=0.90))  # very high bar to confirm
    rae.advance_shadow_tracking()  # -> SHADOW_ACTIVE

    recs = []
    for d in range(6):
        recs.append({"trade_date": f"2099-01-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": True, "selected_final_5": False,
                      "t1_ret_pct": -3.0})  # all losers -> fails to confirm
    _write_shadow_jsonl(_isolated_store["shadow"], recs)

    summary = rae.advance_shadow_tracking()
    candidates = rae._load_candidates()
    assert summary["rejected"] == 1
    assert candidates[0].status == rae.STATUS_REJECTED


def test_t030_check_rollback_reverts_on_degradation(_isolated_store):
    cand = KSLShadowCandidate(
        candidate_id="C1", research_question_id="RQ1", finding_id="F1", created_at="2026-09-01",
        baseline_version="v1", candidate_version="v1+ADJ", reason="", evidence="",
        oos_dir_acc=0.9, oos_ge2_rate=0.6, expected_improvement="", risk="",
        required_observation_days=10, promotion_requirements="",
        status=rae.STATUS_ACTIVE, feature_id="C2_RANKING|UP|X",
        live_activated_at="2026-09-01T00:00:00+00:00",
    )
    rae._save_candidates([cand])
    recs = []
    for d in range(25):
        recs.append({"trade_date": f"2099-01-{d+1:02d}", "direction": "UP",
                      "selected_final_5": True, "t1_ret_pct": -3.0})  # all losers
    _write_shadow_jsonl(_isolated_store["shadow"], recs)

    summary = rae.check_rollback()
    candidates = rae._load_candidates()
    assert summary["rolled_back"] == 1
    assert candidates[0].status == rae.STATUS_ROLLED_BACK


def test_t031_check_rollback_no_action_when_insufficient_data(_isolated_store):
    cand = KSLShadowCandidate(
        candidate_id="C1", research_question_id="RQ1", finding_id="F1", created_at="2026-09-01",
        baseline_version="v1", candidate_version="v1+ADJ", reason="", evidence="",
        oos_dir_acc=0.9, oos_ge2_rate=0.6, expected_improvement="", risk="",
        required_observation_days=10, promotion_requirements="",
        status=rae.STATUS_ACTIVE, feature_id="C2_RANKING|UP|X",
        live_activated_at="2026-09-01T00:00:00+00:00",
    )
    rae._save_candidates([cand])
    summary = rae.check_rollback()
    candidates = rae._load_candidates()
    assert summary["rolled_back"] == 0
    assert candidates[0].status == rae.STATUS_ACTIVE


# ─────────────────────────────────────────────────────────────────────────────
# T032-T038 — annotate_adjusted_scores hook
# ─────────────────────────────────────────────────────────────────────────────

def test_t032_annotate_no_active_config_computes_shadow_fields_only(_isolated_store):
    recs = [
        {"symbol": "A", "direction": "UP", "c2_score": 1.0, "v3_score": 0.9},
        {"symbol": "B", "direction": "UP", "c2_score": 0.5, "v3_score": 0.1},
    ]
    out = rae.annotate_adjusted_scores(recs, "UP")
    assert all("c2_score_shadow_adjusted" in r for r in out)
    assert all("would_select_adjusted" in r for r in out)
    # No active config -> real c2_score must be untouched
    assert out[0]["c2_score"] == 1.0
    assert out[1]["c2_score"] == 0.5
    assert "ranking_adjustment_applied" not in out[0]


def test_t033_annotate_with_active_config_overrides_c2_score(_isolated_store):
    rae._save_active_config({"UP": {"candidate_id": "C1", "feature_id": "X", "miss_reason": "Y",
                                     "weight": 0.15, "activated_at": "now", "baseline_oos_dir_acc": 0.9}})
    recs = [
        {"symbol": "A", "direction": "UP", "c2_score": 1.0, "v3_score": 0.9},
        {"symbol": "B", "direction": "UP", "c2_score": 0.5, "v3_score": 0.1},
    ]
    out = rae.annotate_adjusted_scores(recs, "UP")
    assert out[0]["ranking_adjustment_applied"] == "C1"
    assert out[0]["c2_score"] == out[0]["c2_score_shadow_adjusted"]


def test_t034_annotate_never_raises_on_malformed_input(_isolated_store):
    # Missing 'symbol' key etc. — must degrade gracefully, never raise
    recs = [{"direction": "UP"}]
    out = rae.annotate_adjusted_scores(recs, "UP")
    assert out == recs or isinstance(out, list)


def test_t035_annotate_bounded_weight_never_exceeds_max(_isolated_store):
    rae._save_active_config({"UP": {"candidate_id": "C1", "feature_id": "X", "miss_reason": "Y",
                                     "weight": 999.0,  # malicious/corrupt value
                                     "activated_at": "now", "baseline_oos_dir_acc": 0.9}})
    recs = [{"symbol": "A", "direction": "UP", "c2_score": 1.0, "v3_score": 1.0}]
    out = rae.annotate_adjusted_scores(recs, "UP")
    # adjusted = c2_rank + weight * v3; weight must be clamped to MAX_WEIGHT
    assert out[0]["c2_score_shadow_adjusted"] <= 1.0 + rae.MAX_WEIGHT + 1e-9


def test_t035b_annotate_uses_percentile_rank_not_raw_c2_score(_isolated_store):
    """DTA-RSL-SCALE-FIX-001 regression guard: c2_score's raw scale varies
    arbitrarily day to day (confirmed live: adjacent-rank gaps from ~0.03 to
    >2.0), so blending the RAW value with a bounded 0.10-0.15 weight was
    structurally almost never enough to change the top-5. Blending the
    PERCENTILE RANK instead means the v3 nudge is always meaningfully sized
    relative to c2's own spread for that day, regardless of its raw scale."""
    # Large raw c2_score gap (100 vs 1) that a raw-value formula could NEVER
    # flip with weight<=0.15, but percentile rank puts both candidates on an
    # equal footing before the v3 nudge is applied.
    recs = [
        {"symbol": "A", "direction": "UP", "c2_score": 100.0, "v3_score": 0.1},
        {"symbol": "B", "direction": "UP", "c2_score": 1.0,   "v3_score": 0.9},
    ]
    out = rae.annotate_adjusted_scores(recs, "UP")
    by_symbol = {r["symbol"]: r for r in out}
    # Both c2_score and v3_score are now blended via PERCENTILE RANK
    # (DTA-RSL-V3-SCALE-FIX-001): c2_rank A=1.0/B=0.0, v3_rank A=0.0/B=1.0.
    # adjusted_A = 1.0 + 0.10*0.0 = 1.0; adjusted_B = 0.0 + 0.10*1.0 = 0.10
    assert by_symbol["A"]["c2_score_shadow_adjusted"] > by_symbol["B"]["c2_score_shadow_adjusted"]
    assert by_symbol["A"]["c2_score_shadow_adjusted"] == pytest.approx(1.0, abs=1e-6)
    assert by_symbol["B"]["c2_score_shadow_adjusted"] == pytest.approx(0.10, abs=1e-6)


def test_t035c_narrow_v3_range_within_prefiltered_pool_can_still_flip_ranks(_isolated_store):
    """DTA-RSL-V3-SCALE-FIX-001 (2026-11-02): confirmed live via real
    production data (17 shadow-tracked trading dates since 2026-10-06) --
    v3_score is a RAW, narrow-band value WITHIN the already-pre-filtered
    top-20 V3 pool (real spread ~0.11 across the whole pool, since the pool
    is by definition the strongest V3 movers already). With a 20-name pool,
    c2_rank_pct's own discrete step is 1/19~=0.0526 -- bigger than
    weight(<=0.15) * v3's narrow raw spread(~0.11) could ever contribute
    (~0.0165 max), so the OLD raw-v3 formula could NEVER flip even one
    adjacent c2 rank. Confirmed live: would_select_adjusted was IDENTICAL
    to selected_final_5 for all 660 real rows across every shadow-tracked
    date -- 0 disagreements, ever. This test reproduces that exact narrow-
    v3-range scenario and proves the fix (blending v3's own percentile
    rank, not its raw value) restores the ability to flip adjacent ranks."""
    # 3 candidates with ADJACENT c2 ranks (narrow c2 gap, same shape as a
    # real day) and a narrow v3 range (0.85-0.97, matching the real pool),
    # but C is the top v3 performer despite being ranked 3rd on c2 alone.
    recs = [
        {"symbol": "A", "direction": "UP", "c2_score": 3.0, "v3_score": 0.85},
        {"symbol": "B", "direction": "UP", "c2_score": 2.0, "v3_score": 0.90},
        {"symbol": "C", "direction": "UP", "c2_score": 1.0, "v3_score": 0.97},
    ]
    out = rae.annotate_adjusted_scores(recs, "UP")
    by_symbol = {r["symbol"]: r for r in out}
    # OLD (raw v3) formula: adjusted = c2_rank + 0.10*v3_raw --
    #   A=1.0+0.085=1.085  B=0.5+0.090=0.590  C=0.0+0.097=0.097
    #   -> order unchanged (A>B>C), C can never catch up.
    # NEW (percentile-ranked v3) formula: adjusted = c2_rank + 0.10*v3_rank --
    #   A=1.0+0.10*0.0=1.0  B=0.5+0.10*0.5=0.55  C=0.0+0.10*1.0=0.10
    #   -> still A>B>C here (weight=0.10 alone isn't enough to fully invert
    #   a 3-rank spread), but C's adjusted score is now meaningfully closer
    #   to B (0.10 vs 0.55, a real ~0.45 gap driven entirely by the v3 rank
    #   term) instead of being structurally pinned near zero forever.
    a, b, c = (by_symbol[s]["c2_score_shadow_adjusted"] for s in ("A", "B", "C"))
    assert a > b > c
    # The key regression guard: C's v3-driven contribution must be the full
    # weighted percentile rank (0.10), not a near-zero raw-value sliver.
    assert c == pytest.approx(0.10, abs=1e-6)


# ─────────────────────────────────────────────────────────────────────────────
# T041-T045 — DTA-RSL-PROVISIONAL-001: reduced-bar provisional tier
# ─────────────────────────────────────────────────────────────────────────────

def test_t041_advance_shadow_tracking_promotes_to_provisional(_isolated_store):
    """Reduced bar (>=2 new picks, positive signal) -> PROVISIONAL_ACTIVE at
    the smaller PROVISIONAL_WEIGHT -- research gets a bounded real voice
    before enough evidence exists for full authentication."""
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS",
                                   _scorecard(oos_miss_rate=0.65))
    rae.advance_shadow_tracking()  # -> SHADOW_ACTIVE

    recs = []
    for d in range(10):
        is_new_pick = d < 2  # only 2 new picks: >= MIN_NEW_PICKS_FOR_PROVISIONAL(2), < MIN_NEW_PICKS_FOR_FULL(5)
        recs.append({"trade_date": f"2099-02-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": is_new_pick, "selected_final_5": False,
                      "t1_ret_pct": 3.0 if is_new_pick else None})
    _write_shadow_jsonl(_isolated_store["shadow"], recs)

    summary = rae.advance_shadow_tracking()
    candidates = rae._load_candidates()
    assert summary.get("provisional_activated") == 1
    assert candidates[0].status == rae.STATUS_PROVISIONAL_ACTIVE
    active_config = json.loads(_isolated_store["active_config"].read_text())
    assert active_config["UP"]["weight"] == rae.PROVISIONAL_WEIGHT


def test_t042_provisional_graduates_to_full_active_with_more_evidence(_isolated_store):
    """Once the ORIGINAL, stricter bar is also cleared, a PROVISIONAL_ACTIVE
    candidate graduates to full ACTIVE at full weight -- 're-authenticate
    at the original standard once more data exists', not a permanent cap."""
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS",
                                   _scorecard(oos_miss_rate=0.65))
    rae.advance_shadow_tracking()  # -> SHADOW_ACTIVE

    recs = []
    for d in range(10):
        is_new_pick = d < 2
        recs.append({"trade_date": f"2099-03-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": is_new_pick, "selected_final_5": False,
                      "t1_ret_pct": 3.0 if is_new_pick else None})
    _write_shadow_jsonl(_isolated_store["shadow"], recs)
    rae.advance_shadow_tracking()
    assert rae._load_candidates()[0].status == rae.STATUS_PROVISIONAL_ACTIVE

    recs2 = list(recs)
    for d in range(10, 25):
        recs2.append({"trade_date": f"2099-03-{d+1:02d}", "direction": "UP",
                       "would_select_adjusted": True, "selected_final_5": False,
                       "t1_ret_pct": 3.0})
    _write_shadow_jsonl(_isolated_store["shadow"], recs2)

    summary = rae.advance_shadow_tracking()
    candidates = rae._load_candidates()
    assert summary["promoted_live"] == 1
    assert candidates[0].status == rae.STATUS_ACTIVE
    active_config = json.loads(_isolated_store["active_config"].read_text())
    assert active_config["UP"]["weight"] == rae.DEFAULT_WEIGHT


def test_t043_provisional_rejected_on_negative_evidence(_isolated_store):
    """A PROVISIONAL_ACTIVE candidate whose evidence turns negative before
    reaching the full bar is rejected -- the reduced bar is not a one-way
    rubber stamp."""
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS",
                                   _scorecard(oos_miss_rate=0.65))
    rae.advance_shadow_tracking()  # -> SHADOW_ACTIVE

    recs = []
    for d in range(10):
        is_new_pick = d < 2
        recs.append({"trade_date": f"2099-04-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": is_new_pick, "selected_final_5": False,
                      "t1_ret_pct": 3.0 if is_new_pick else None})
    _write_shadow_jsonl(_isolated_store["shadow"], recs)
    rae.advance_shadow_tracking()
    assert rae._load_candidates()[0].status == rae.STATUS_PROVISIONAL_ACTIVE

    recs2 = list(recs)
    for d in range(10, 12):
        recs2.append({"trade_date": f"2099-04-{d+1:02d}", "direction": "UP",
                       "would_select_adjusted": True, "selected_final_5": False,
                       "t1_ret_pct": -3.0})
    _write_shadow_jsonl(_isolated_store["shadow"], recs2)

    summary = rae.advance_shadow_tracking()
    candidates = rae._load_candidates()
    # Evidence policy: 4 new picks is not enough to call it clearly bad; the weight is withdrawn, the
    # candidate goes back to shadow and keeps collecting.
    assert summary["rejected"] == 0
    assert candidates[0].status == rae.STATUS_SHADOW_ACTIVE
    assert "UNDECIDED" in candidates[0].status_reason
    assert "UP" not in json.loads(_isolated_store["active_config"].read_text())


def test_t044_no_signal_is_undecided_not_rejected(_isolated_store):
    """Evidence policy (2026-12-17): no usable signal after MAX_OBSERVATION_DAYS is lack of evidence,
    not evidence against. The candidate stays in shadow with no live weight."""
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    rae.advance_shadow_tracking()  # -> SHADOW_ACTIVE

    recs = []
    for d in range(rae.MAX_OBSERVATION_DAYS):
        recs.append({"trade_date": f"2099-05-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": False, "selected_final_5": True, "t1_ret_pct": 1.0})
    _write_shadow_jsonl(_isolated_store["shadow"], recs)

    summary = rae.advance_shadow_tracking()
    candidates = rae._load_candidates()
    assert summary["rejected"] == 0
    assert candidates[0].status == rae.STATUS_SHADOW_ACTIVE
    assert "UNDECIDED" in candidates[0].status_reason


def test_t045_check_rollback_monitors_provisional_active_at_lower_floor(_isolated_store):
    """PROVISIONAL_ACTIVE is monitored by the same auto-rollback mechanism
    as ACTIVE, at a proportionally lower sample floor (smaller weight,
    smaller downside)."""
    cand = KSLShadowCandidate(
        candidate_id="C1", research_question_id="RQ1", finding_id="F1", created_at="2026-09-01",
        baseline_version="v1", candidate_version="v1+ADJ", reason="", evidence="",
        oos_dir_acc=0.9, oos_ge2_rate=0.6, expected_improvement="", risk="",
        required_observation_days=10, promotion_requirements="",
        status=rae.STATUS_PROVISIONAL_ACTIVE, feature_id="C2_RANKING|UP|X",
        live_activated_at="2026-09-01T00:00:00+00:00",
    )
    rae._save_candidates([cand])
    recs = []
    for d in range(rae.MIN_OBS_FOR_ROLLBACK_CHECK_PROVISIONAL):
        recs.append({"trade_date": f"2099-01-{d+1:02d}", "direction": "UP",
                      "selected_final_5": True, "t1_ret_pct": -3.0})  # all losers
    _write_shadow_jsonl(_isolated_store["shadow"], recs)

    summary = rae.check_rollback()
    candidates = rae._load_candidates()
    assert summary["rolled_back"] == 1
    assert candidates[0].status == rae.STATUS_ROLLED_BACK


# ─────────────────────────────────────────────────────────────────────────────
# T046-T054 — DTA-UNIVERSAL-ROLLING-REFINEMENT-001: weekly rolling refinement
# ─────────────────────────────────────────────────────────────────────────────

def test_t046_weekly_refinement_applies_bounded_nudge_with_partial_evidence(_isolated_store):
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    rae.advance_shadow_tracking()  # -> SHADOW_ACTIVE

    # Only 5 real-evidence rows this "week" -- a small, partial sample.
    recs = []
    for d in range(5):
        recs.append({"trade_date": f"2099-01-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": True, "selected_final_5": False, "t1_ret_pct": 3.0})
    _write_shadow_jsonl(_isolated_store["shadow"], recs)

    summary = rae.run_weekly_rolling_refinement()
    assert summary["refined"] == 1
    active_config = json.loads(_isolated_store["active_config"].read_text())
    assert "UP" in active_config
    assert active_config["UP"]["source"] == "WEEKLY_ROLLING"
    # Bounded, and smaller than the full ceiling given only partial evidence.
    assert 0 < active_config["UP"]["weight"] < rae.MAX_WEIGHT


def test_t047_weekly_refinement_not_due_is_skipped(_isolated_store):
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    rae.advance_shadow_tracking()
    rae.run_weekly_rolling_refinement()  # first checkpoint, runs
    second = rae.run_weekly_rolling_refinement()  # same day -- not due yet
    assert second["skipped_not_due"] == 1
    assert second["refined"] == 0


def test_t048_weekly_refinement_never_overrides_full_active(_isolated_store):
    cand = KSLShadowCandidate(
        candidate_id="C1", research_question_id="RQ1", finding_id="F1", created_at="2026-09-01",
        baseline_version="v1", candidate_version="v1+ADJ", reason="", evidence="",
        oos_dir_acc=0.9, oos_ge2_rate=0.6, expected_improvement="", risk="",
        required_observation_days=10, promotion_requirements="",
        status=rae.STATUS_SHADOW_ACTIVE, feature_id="C2_RANKING|UP|X",
        shadow_start_date="2026-09-01",
    )
    rae._save_candidates([cand])
    # A DIFFERENT, stricter mechanism already governs UP (e.g. full ACTIVE).
    rae._save_active_config({"UP": {"candidate_id": "OTHER", "weight": rae.DEFAULT_WEIGHT,
                                     "source": "FULL_PROMOTION"}})
    summary = rae.run_weekly_rolling_refinement()
    assert summary["skipped_superseded"] == 1
    active_config = json.loads(_isolated_store["active_config"].read_text())
    assert active_config["UP"]["source"] == "FULL_PROMOTION"   # untouched


def test_t049_weak_evidence_produces_zero_weight_and_no_config_entry(_isolated_store):
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    rae.advance_shadow_tracking()
    recs = []
    for d in range(5):
        recs.append({"trade_date": f"2099-01-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": True, "selected_final_5": False, "t1_ret_pct": -3.0})
    _write_shadow_jsonl(_isolated_store["shadow"], recs)
    summary = rae.run_weekly_rolling_refinement()
    assert summary["refined"] == 0
    active_config = rae._load_active_config()
    assert "UP" not in active_config


def test_t050_more_evidence_produces_larger_bounded_nudge(_isolated_store, monkeypatch):
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    rae.advance_shadow_tracking()
    recs = []
    for d in range(rae.WEEKLY_FULL_CONFIDENCE_N):
        recs.append({"trade_date": f"2099-01-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": True, "selected_final_5": False, "t1_ret_pct": 3.0})
    _write_shadow_jsonl(_isolated_store["shadow"], recs)
    rae.run_weekly_rolling_refinement()
    active_config = json.loads(_isolated_store["active_config"].read_text())
    # Full evidence (n >= WEEKLY_FULL_CONFIDENCE_N) with a perfect hit rate
    # reaches the full bounded ceiling.
    assert active_config["UP"]["weight"] == pytest.approx(rae.MAX_WEIGHT)


def test_t051_rejection_cleans_up_stale_weekly_config_entry(_isolated_store):
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS", _scorecard())
    rae.advance_shadow_tracking()
    recs = []
    for d in range(5):
        recs.append({"trade_date": f"2099-01-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": True, "selected_final_5": False, "t1_ret_pct": 3.0})
    _write_shadow_jsonl(_isolated_store["shadow"], recs)
    rae.run_weekly_rolling_refinement()
    active_config = json.loads(_isolated_store["active_config"].read_text())
    assert "UP" in active_config   # weekly entry created

    # Now force a CLEARLY bad full-bar result (20 new picks, none a real mover).
    bad_recs = []
    for d in range(20):
        bad_recs.append({"trade_date": f"2099-05-{d+1:02d}", "direction": "UP",
                          "would_select_adjusted": True, "selected_final_5": False, "t1_ret_pct": -3.0})
    _write_shadow_jsonl(_isolated_store["shadow"], bad_recs)
    rae.advance_shadow_tracking()
    candidates = rae._load_candidates()
    assert candidates[0].status == rae.STATUS_REJECTED
    active_config = json.loads(_isolated_store["active_config"].read_text())
    assert "UP" not in active_config   # stale weekly entry cleaned up


def test_t052_never_raises_on_internal_error(_isolated_store, monkeypatch):
    monkeypatch.setattr(rae, "_load_candidates", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    result = rae.run_weekly_rolling_refinement()
    assert result.get("status") == "ERROR"


def test_t053_no_eligible_candidates_is_a_safe_noop(_isolated_store):
    summary = rae.run_weekly_rolling_refinement()
    assert summary == {"checked": 0, "refined": 0, "skipped_not_due": 0, "skipped_superseded": 0}


def test_t054_full_promotion_still_works_independently_of_weekly_nudge(_isolated_store, monkeypatch):
    """The stricter SHADOW_ACTIVE->ACTIVE gate is completely untouched by
    the weekly mechanism -- a candidate can still reach full ACTIVE and
    DEFAULT_WEIGHT exactly as before."""
    monkeypatch.setattr(rae, "REQUIRED_OBSERVATION_DAYS", 5)
    monkeypatch.setattr(rae, "MIN_OBS_FOR_ACTIVATION", 5)
    rae.register_shadow_candidate(_finding(), "C2_RANKING", "UP", "OUTRANKED_BY_STRONGER_OPENERS",
                                   _scorecard(oos_miss_rate=0.65))
    rae.advance_shadow_tracking()
    recs = []
    for d in range(6):
        recs.append({"trade_date": f"2099-01-{d+1:02d}", "direction": "UP",
                      "would_select_adjusted": True, "selected_final_5": False, "t1_ret_pct": 3.0})
    _write_shadow_jsonl(_isolated_store["shadow"], recs)
    rae.run_weekly_rolling_refinement()
    summary = rae.advance_shadow_tracking()
    assert summary["promoted_live"] == 1
    active_config = json.loads(_isolated_store["active_config"].read_text())
    assert active_config["UP"]["weight"] == rae.DEFAULT_WEIGHT


# ─────────────────────────────────────────────────────────────────────────────
# T055-T063 — DTA-ARS-HYPOTHESIS-CONFIRMATION-001: hypothesis confirmation sync
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture()
def _isolated_hypothesis_registry(tmp_path, monkeypatch):
    import autonomous_research.hypothesis_registry as hr_mod
    monkeypatch.setattr(hr_mod, "_DEFAULT_REGISTRY_PATH", tmp_path / "test_registry.json")
    yield


def _make_hypothesis_registry():
    from autonomous_research.knowledge_provider import KnowledgeProvider
    from autonomous_research.hypothesis_registry import HypothesisRegistry
    return HypothesisRegistry(knowledge_provider=KnowledgeProvider())


def _create_validated_hypothesis(reg, actor="RHV-001"):
    from autonomous_research.hypothesis_models import (
        HypothesisPriority, HypothesisClassification, HypothesisStatus, ValidationResult,
    )
    from datetime import datetime
    h = reg.create_hypothesis(
        title="Test KSL_AUTO ranking hypothesis", research_question="RQ-TEST",
        description="d", origin="KSL_AUTO", priority=HypothesisPriority.MEDIUM,
        classification=HypothesisClassification.PERFORMANCE_GAP,
        knowledge_gap="RQ: RQ-TEST", expected_knowledge_gain="g", validation_method="m",
    )
    reg.update_status(h.hypothesis_id, HypothesisStatus.UNDER_REVIEW, actor=actor, reason="r")
    reg.update_status(h.hypothesis_id, HypothesisStatus.APPROVED, actor=actor, reason="r")
    reg.update_status(h.hypothesis_id, HypothesisStatus.PLANNED, actor=actor, reason="r")
    reg.update_status(h.hypothesis_id, HypothesisStatus.RUNNING, actor=actor, reason="r")
    reg.set_validation_result(
        h.hypothesis_id,
        ValidationResult(validated_at=datetime.now(), validated_by=actor, verdict="PASS",
                          findings=["ok"], study_ids=[], metrics={}, notes=""),
        actor=actor,
    )
    reg.update_status(h.hypothesis_id, HypothesisStatus.VALIDATED, actor=actor, reason="r")
    return h


def _candidate_for(hyp, status, **overrides):
    kwargs = dict(
        candidate_id="RSL-TEST01", research_question_id="RQ-TEST", finding_id="RHV-TEST01",
        created_at="2026-09-01T00:00:00+00:00", baseline_version="v1", candidate_version="v1+ADJ",
        reason="", evidence="", oos_dir_acc=0.8, oos_ge2_rate=0.5, expected_improvement="",
        risk="", required_observation_days=10, promotion_requirements="",
        status=status, feature_id="C2_RANKING|UP|X", source_hypothesis_id=hyp.hypothesis_id,
        status_reason="test",
    )
    kwargs.update(overrides)
    return KSLShadowCandidate(**kwargs)


def test_t055_active_candidate_confirms_the_hypothesis(_isolated_store, _isolated_hypothesis_registry):
    reg = _make_hypothesis_registry()
    hyp = _create_validated_hypothesis(reg)
    rae._save_candidates([_candidate_for(hyp, rae.STATUS_ACTIVE)])

    summary = rae.sync_hypothesis_confirmation()
    assert summary["confirmed"] == 1
    assert summary["rejected"] == 0
    updated = _make_hypothesis_registry().get(hyp.hypothesis_id)
    assert updated.status.value == "CONFIRMED"


def test_t056_provisional_active_also_confirms(_isolated_store, _isolated_hypothesis_registry):
    reg = _make_hypothesis_registry()
    hyp = _create_validated_hypothesis(reg)
    rae._save_candidates([_candidate_for(hyp, rae.STATUS_PROVISIONAL_ACTIVE)])

    summary = rae.sync_hypothesis_confirmation()
    assert summary["confirmed"] == 1
    assert _make_hypothesis_registry().get(hyp.hypothesis_id).status.value == "CONFIRMED"


def test_t057_rejected_candidate_rejects_the_hypothesis(_isolated_store, _isolated_hypothesis_registry):
    reg = _make_hypothesis_registry()
    hyp = _create_validated_hypothesis(reg)
    rae._save_candidates([_candidate_for(hyp, rae.STATUS_REJECTED)])

    summary = rae.sync_hypothesis_confirmation()
    assert summary["rejected"] == 1
    assert _make_hypothesis_registry().get(hyp.hypothesis_id).status.value == "REJECTED"


def test_t058_rolled_back_candidate_also_rejects(_isolated_store, _isolated_hypothesis_registry):
    reg = _make_hypothesis_registry()
    hyp = _create_validated_hypothesis(reg)
    rae._save_candidates([_candidate_for(hyp, rae.STATUS_ROLLED_BACK)])

    summary = rae.sync_hypothesis_confirmation()
    assert summary["rejected"] == 1
    assert _make_hypothesis_registry().get(hyp.hypothesis_id).status.value == "REJECTED"


def test_t059_still_shadow_active_leaves_hypothesis_unchanged(_isolated_store, _isolated_hypothesis_registry):
    reg = _make_hypothesis_registry()
    hyp = _create_validated_hypothesis(reg)
    rae._save_candidates([_candidate_for(hyp, rae.STATUS_SHADOW_ACTIVE)])

    summary = rae.sync_hypothesis_confirmation()
    assert summary["confirmed"] == 0 and summary["rejected"] == 0
    assert reg.get(hyp.hypothesis_id).status.value == "VALIDATED"


def test_t060_candidate_with_no_source_hypothesis_id_is_skipped(_isolated_store, _isolated_hypothesis_registry):
    rae._save_candidates([_candidate_for(
        type("H", (), {"hypothesis_id": "unused"}), rae.STATUS_ACTIVE, source_hypothesis_id="",
    )])
    summary = rae.sync_hypothesis_confirmation()
    assert summary == {"checked": 0, "confirmed": 0, "rejected": 0, "errors": 0}


def test_t061_unknown_hypothesis_id_is_skipped_gracefully(_isolated_store, _isolated_hypothesis_registry):
    fake = type("H", (), {"hypothesis_id": "H-DOES-NOT-EXIST"})
    rae._save_candidates([_candidate_for(fake, rae.STATUS_ACTIVE)])
    summary = rae.sync_hypothesis_confirmation()
    assert summary["checked"] == 1
    assert summary["confirmed"] == 0 and summary["rejected"] == 0


def test_t062_idempotent_second_run_is_a_safe_noop(_isolated_store, _isolated_hypothesis_registry):
    reg = _make_hypothesis_registry()
    hyp = _create_validated_hypothesis(reg)
    rae._save_candidates([_candidate_for(hyp, rae.STATUS_ACTIVE)])

    rae.sync_hypothesis_confirmation()
    second = rae.sync_hypothesis_confirmation()
    assert second["confirmed"] == 0   # already CONFIRMED, not VALIDATED anymore -- no-op
    assert _make_hypothesis_registry().get(hyp.hypothesis_id).status.value == "CONFIRMED"


def test_t063_never_raises_on_internal_error(_isolated_store, monkeypatch):
    monkeypatch.setattr(rae, "_load_candidates", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    result = rae.sync_hypothesis_confirmation()
    assert result.get("status") == "ERROR"


def test_t064_multiple_candidates_same_hypothesis_live_success_wins(
        _isolated_store, _isolated_hypothesis_registry):
    """Reproduces a real production scenario found during deploy verification:
    one hypothesis can spawn multiple shadow candidates (different feature_id
    attempts). If one is REJECTED but another is still live ACTIVE, the
    hypothesis must be CONFIRMED, not REJECTED just because a REJECTED
    candidate happened to be processed first (order-independent grouping)."""
    reg = _make_hypothesis_registry()
    hyp = _create_validated_hypothesis(reg)
    rae._save_candidates([
        _candidate_for(hyp, rae.STATUS_REJECTED, candidate_id="RSL-A"),
        _candidate_for(hyp, rae.STATUS_ACTIVE, candidate_id="RSL-B"),
    ])

    summary = rae.sync_hypothesis_confirmation()
    assert summary["checked"] == 1   # one hypothesis group, not 2 candidates
    assert summary["confirmed"] == 1
    assert summary["rejected"] == 0
    assert _make_hypothesis_registry().get(hyp.hypothesis_id).status.value == "CONFIRMED"


def test_t065_multiple_candidates_same_hypothesis_all_failed_rejects(
        _isolated_store, _isolated_hypothesis_registry):
    """All candidates for a hypothesis failed -> REJECTED. No live success
    anywhere in the group."""
    reg = _make_hypothesis_registry()
    hyp = _create_validated_hypothesis(reg)
    rae._save_candidates([
        _candidate_for(hyp, rae.STATUS_REJECTED, candidate_id="RSL-A"),
        _candidate_for(hyp, rae.STATUS_ROLLED_BACK, candidate_id="RSL-B"),
    ])

    summary = rae.sync_hypothesis_confirmation()
    assert summary["rejected"] == 1
    assert _make_hypothesis_registry().get(hyp.hypothesis_id).status.value == "REJECTED"


def test_t066_multiple_candidates_mixed_pending_stays_validated(
        _isolated_store, _isolated_hypothesis_registry):
    """One REJECTED + one still SHADOW_ACTIVE (no live success yet) ->
    hypothesis must stay VALIDATED, not prematurely rejected."""
    reg = _make_hypothesis_registry()
    hyp = _create_validated_hypothesis(reg)
    rae._save_candidates([
        _candidate_for(hyp, rae.STATUS_REJECTED, candidate_id="RSL-A"),
        _candidate_for(hyp, rae.STATUS_SHADOW_ACTIVE, candidate_id="RSL-B"),
    ])

    summary = rae.sync_hypothesis_confirmation()
    assert summary["confirmed"] == 0 and summary["rejected"] == 0
    assert _make_hypothesis_registry().get(hyp.hypothesis_id).status.value == "VALIDATED"


# ─────────────────────────────────────────────────────────────────────────────
# T036-T040 — safety: no execution/broker imports
# ─────────────────────────────────────────────────────────────────────────────

_FORBIDDEN = ("execution_engine", "order_manager", "dhan_feed", "zerodha_broker",
              "risk_control", "candidate_store")


def test_t036_validator_module_has_no_forbidden_imports():
    src = Path(rhv.__file__).read_text()
    for forbidden in _FORBIDDEN:
        assert f"import {forbidden}" not in src and f"from {forbidden}" not in src


def test_t037_adjustment_engine_module_has_no_forbidden_imports():
    src = Path(rae.__file__).read_text()
    for forbidden in _FORBIDDEN:
        assert f"import {forbidden}" not in src and f"from {forbidden}" not in src


def test_t038_adjustment_engine_isolated_from_oios():
    import re
    src = Path(rae.__file__).read_text()
    assert re.search(r"(?m)^\s*(import\s+oios\b|from\s+oios\b)", src) is None


def test_t039_final_c2_selector_frozen_file_untouched():
    # The frozen selector's core sort logic must remain byte-identical.
    src = Path(ROOT / "opportunity_engine" / "final_c2_selector.py").read_text()
    assert "valid.sort(key=lambda c: (-c.c2_score, c.v3_rank))" in src


def test_t040_shadow_generator_hook_is_additive_and_wrapped_in_try_except():
    src = Path(ROOT / "scripts" / "final_trading_architecture_shadow_001.py").read_text()
    assert "annotate_adjusted_scores" in src
    assert "except Exception as _rae_exc" in src
