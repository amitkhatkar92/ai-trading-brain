import random
import types

import pytest

from debate_system import debate_weight_refinement_engine as dw


def _recs(n, p_approve, p_fav, skill=0.0, seed=3):
    """Debate records for one debater. skill = extra probability the debater's approve/reject matches the outcome."""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        fav = rng.random() < p_fav
        if rng.random() < skill:
            approved = fav
        else:
            approved = rng.random() < p_approve
        out.append({"decision_date": f"2026-{1 + i // 300:02d}-{1 + (i // 11) % 28:02d}", "approved": approved,
                    "favorable": fav, "correct": approved == fav})
    return out


def test_an_always_approve_debater_has_no_effect_whatever_the_market_hit_rate():
    recs = _recs(600, 1.0, 0.58)
    assert dw._null_rate(recs) == pytest.approx(sum(r["favorable"] for r in recs) / len(recs))
    sc = dw._scorecard(recs)
    assert not sc["passed"]                       # the old 0.50 null would have read +8 points of "accuracy"
    assert abs(sc["oos_accuracy"] - sc["oos_null"]) < 0.05


def test_a_debater_that_really_discriminates_still_validates():
    recs = _recs(800, 0.5, 0.5, skill=0.5)
    sc = dw._scorecard(recs)
    assert sc["passed"] and sc["direction"] == 1 and dw._candidate_delta(sc) > 0


def test_old_style_records_fall_back_to_the_fixed_null():
    recs = [{"decision_date": "2026-01-01", "correct": True}] * 10
    assert dw._null_rate(recs) == 0.5
    assert dw._reconfirm_scorecard(recs)["passed"]


def test_tracker_records_carry_the_fields_the_null_needs(tmp_path, monkeypatch):
    import json
    from debate_system import debate_vote_tracker as t
    p = tmp_path / "v.jsonl"
    p.write_text(json.dumps({"decision_date": "2026-01-01", "outcome_resolved": True, "favorable": True,
                             "votes": [{"agent_name": "A", "score": 8.0, "correct": True}]}) + "\n")
    monkeypatch.setattr(t, "_VOTE_LOG", str(p))
    r = t.get_resolved_records_for_agent("A")[0]
    assert r["approved"] is True and r["favorable"] is True and r["correct"] is True


def _snap(level, change=1.0):
    from global_intelligence.global_data_ai import GlobalSnapshot
    return GlobalSnapshot(timestamp=__import__("datetime").datetime.now(), sgx_nifty_level=level, sgx_nifty_change=change,
                          sp500_change=0.5, nasdaq_change=0.5)


def test_expected_gap_ignores_a_missing_sgx_source_but_uses_a_real_one():
    from global_intelligence.premarket_bias_ai import PremarketBiasAI
    gap = PremarketBiasAI._expected_gap
    assert gap(0.4, _snap(0.0, 0.0)) == pytest.approx(0.2)                      # sentiment alone, not (0 + 0.2) / 2
    assert gap(0.4, _snap(25000.0, 1.0)) == pytest.approx((0.6 + 0.2) / 2, abs=1e-3)


def test_correlation_bias_redistributes_the_missing_sgx_weight():
    from global_intelligence.correlation_engine import CorrelationEngine
    eng = CorrelationEngine()
    missing = eng.compute(_snap(0.0, 0.0)).nifty_bias_score
    flat = eng.compute(_snap(25000.0, 0.0)).nifty_bias_score
    assert missing == pytest.approx(flat / 0.95, abs=2e-4) and abs(missing) > abs(flat)
