import json
import random

from research_governance import evidence_policy as ep


def test_proportion_verdict_needs_clear_evidence():
    assert ep.proportion_verdict(0, 4, 0.5) == ep.UNDECIDED            # too few
    assert ep.proportion_verdict(0, 7, 0.45) == ep.BAD                 # the late-cap-swap case: 0 of 7
    assert ep.proportion_verdict(3, 7, 0.45) == ep.UNDECIDED
    assert ep.proportion_verdict(7, 7, 0.45) == ep.GOOD


def test_mean_verdict_separates_noise_from_signal():
    rnd = random.Random(2)
    noise = [rnd.gauss(-0.2, 3.0) for _ in range(12)]                    # mean slightly negative, very noisy
    assert ep.mean_verdict(noise, 0.0, 10) == ep.UNDECIDED
    assert ep.mean_verdict([-3.0 + rnd.gauss(0, 0.5) for _ in range(12)], 0.0, 10) == ep.BAD
    assert ep.mean_verdict([-3.0] * 9, 0.0, 10) == ep.UNDECIDED          # below minimum sample


def test_overlapping_observations_count_as_fewer():
    assert ep.effective_n(60, 5) == 12
    assert ep.correlation_verdict(-0.6, 30, 5) == ep.UNDECIDED           # 6 independent weeks: too few
    assert ep.correlation_verdict(-0.6, 60, 5) == ep.BAD                 # 12 independent, clearly negative
    assert ep.correlation_verdict(-0.3, 60, 5) == ep.UNDECIDED           # negative but within noise at 12 weeks
    assert ep.correlation_verdict(-0.1, 120, 5) == ep.UNDECIDED          # weak negative: not clear
    assert ep.correlation_verdict(None, 120, 5) == ep.UNDECIDED


def test_only_clearly_bad_may_act():
    assert ep.may_act_negatively(ep.BAD) and not ep.may_act_negatively(ep.UNDECIDED) and not ep.may_act_negatively(ep.GOOD)


def test_sleeve_noisy_poor_mean_is_not_paused_but_clearly_bad_is(monkeypatch):
    from positional_research import momentum_sleeve as ms
    monkeypatch.delenv("MOMENTUM_IGNORE_FAIL_RULE", raising=False)
    rows = lambda ps: [{"trading_date": f"2027-01-{i + 1:02d}", "pnl": p, "strategy": ms.STRATEGY_NAME} for i, p in enumerate(ps)]
    unit = 0.01 * ms.NOTIONAL_INR
    noisy = [-14 * unit, 9 * unit, -12 * unit, 10 * unit, -13 * unit, 8 * unit, -15 * unit, 7 * unit, -11 * unit, 6 * unit]  # mean -3%, huge spread
    assert sum(noisy) / len(noisy) / ms.NOTIONAL_INR * 100 <= -1.0
    assert not ms.paused_by_evidence(rows(noisy))
    clear = [-3.0 * unit + (i % 3 - 1) * 0.3 * unit for i in range(12)]
    assert ms.paused_by_evidence(rows(clear))


def test_engine_short_guard_needs_clearly_negative_live_results(tmp_path):
    from datetime import date, timedelta
    import numpy as np
    from selection_engine import scorecard as sc, settings as S
    today = date(2027, 1, 20)
    with (tmp_path / "scorecard.jsonl").open("w", encoding="utf-8") as f:
        rng = np.random.default_rng(1)
        for i in range(45):
            f.write(json.dumps({"as_of": f"2026-10-{(i % 28) + 1:02d}-{i}", "down_implementable": 1.0 + float(rng.normal(0, 0.3)), "up_implementable": -1.0}) + "\n")
    day = (today - timedelta(days=3)).isoformat()
    rnd = random.Random(4)
    noisy = [{"trading_date": day, "pnl": rnd.gauss(-1, 60), "strategy": S.STRATEGY_NAME, "direction": "SHORT"} for _ in range(30)]
    assert sum(r["pnl"] for r in noisy) <= 0
    assert sc.update_allocation(tmp_path, live_rows=noisy, today=today)["SHORT"]["state"] == "ACTIVE"      # undecided: not paused


def test_risk_model_stays_on_until_clearly_wrong():
    from research_governance import risk_model as rm
    mild = [{"forecast": i, "realised": (i if i % 4 else -i)} for i in range(60)]
    assert rm.live_health(mild)["trusted"] is True
    clear = [{"forecast": i, "realised": -i} for i in range(60)]
    assert rm.live_health(clear)["trusted"] is False
    assert rm.live_health(clear[:30])["trusted"] is True               # 6 independent weeks: not enough


def test_perf_tracker_does_not_disable_on_a_not_clearly_low_win_rate():
    from learning_system import strategy_performance_tracker as spt
    from research_governance.evidence_policy import proportion_verdict, may_act_negatively
    # 11 of 36 wins (30.6%) against the 35% floor: below it, but not clearly
    assert not may_act_negatively(proportion_verdict(11, 36, spt.WIN_RATE_FLOOR, spt.MIN_SAMPLE))
    assert may_act_negatively(proportion_verdict(3, 36, spt.WIN_RATE_FLOOR, spt.MIN_SAMPLE))


def test_governor_accepts_undecided_as_a_waiting_decision():
    from research_governance import governor as g
    assert "UNDECIDED" in g.WAITING_DECISIONS and "UNDECIDED" in g.VALID_DECISIONS
    assert g.validate(g.load_registry()) == []


def test_daily_evidence_line_is_written_once_and_never_raises(tmp_path):
    p = str(tmp_path / "e.jsonl")
    ep.record_daily(p); ep.record_daily(p)
    rows = [json.loads(x) for x in open(p)]
    assert len(rows) == 1 and "date" in rows[0]
