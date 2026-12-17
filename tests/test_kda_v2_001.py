import json
import os
import random
from types import SimpleNamespace as NS

import pytest

from knowledge_authority import kda_v2 as kv
from opportunity_engine import score_v2 as s2
from research_governance import evidence_policy as ep


def _sig(sym="AAA", mom=0.8, legacy=7.0, kind="equity", direction="BUY", conf=6.0, scanner=6.0):
    return NS(symbol=sym, signal_type=NS(value=kind), direction=NS(value=direction), momentum_pct=mom,
              kda_conviction=legacy, kda_conviction_legacy=None, kda_conviction_source="LEGACY",
              kda_decision="KNOWLEDGE_BUY", scanner_score=scanner, confidence=conf, entry_price=100.0)


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    import config
    monkeypatch.setattr(config, "ENABLE_KDA_V2", True, raising=False)
    kv._CACHE["at"] = 0.0
    yield
    kv._CACHE["at"] = 0.0


def test_conviction_scales_with_momentum_inside_the_legacy_range():
    assert kv.conviction_v2(0.0) == 6.5 and kv.conviction_v2(1.0) == 9.5 and kv.conviction_v2(0.5) == 8.0
    assert kv.conviction_v2(None) is None and kv.conviction_v2(5) == 9.5 and kv.conviction_v2(-1) == 6.5


def test_apply_keeps_legacy_and_sets_v2_for_equity_buys():
    s = _sig(mom=0.9, legacy=7.0)
    out = kv.apply(s, "KNOWLEDGE_BUY")
    assert out == pytest.approx(9.2) and s.kda_conviction == pytest.approx(9.2)
    assert s.kda_conviction_legacy == 7.0 and s.kda_conviction_source == "V2_MOMENTUM"


def test_apply_gives_conviction_to_states_the_legacy_rule_ignored():
    s = _sig(mom=0.7, legacy=None)                      # USEFUL/DEVELOPING: legacy conviction was None (ranked 0)
    kv.apply(s, "KNOWLEDGE_BUY")
    assert s.kda_conviction == pytest.approx(8.6) and s.kda_conviction_legacy is None


@pytest.mark.parametrize("kw,dec", [({"kind": "options"}, "KNOWLEDGE_BUY"), ({"direction": "SELL"}, "KNOWLEDGE_SELL"),
                                    ({"mom": None}, "KNOWLEDGE_BUY"), ({}, "KNOWLEDGE_HOLD")])
def test_apply_leaves_everything_else_on_the_legacy_value(kw, dec):
    s = _sig(legacy=7.5, **kw)
    assert kv.apply(s, dec) == 7.5 and s.kda_conviction == 7.5 and s.kda_conviction_source == "LEGACY"


def test_config_switch_and_never_raises(monkeypatch):
    import config
    monkeypatch.setattr(config, "ENABLE_KDA_V2", False, raising=False)
    s = _sig(legacy=7.0)
    assert kv.apply(s, "KNOWLEDGE_BUY") == 7.0 and s.kda_conviction_source == "LEGACY"
    assert kv.apply(object(), "KNOWLEDGE_BUY") is None                   # no attributes at all: no exception


def _results(d, comp, by_date):
    with open(os.path.join(d, f"{comp}.results.jsonl"), "w") as f:
        for date, v in by_date.items():
            f.write(json.dumps({"date": date, "symbol": "X", "direction": "BUY", "excess_signed": v}) + "\n")


def test_automatic_fallback_only_when_v2_is_clearly_worse(tmp_path):
    rnd = random.Random(2)
    ds = [f"2027-01-{i + 1:02d}" for i in range(25)]
    _results(str(tmp_path), kv.OLD_COMPONENT, {d: 0.005 + rnd.gauss(0, 0.001) for d in ds})
    _results(str(tmp_path), kv.NEW_COMPONENT, {d: -0.005 + rnd.gauss(0, 0.001) for d in ds})
    assert kv.enabled(str(tmp_path)) is False
    kv._CACHE["at"] = 0.0
    _results(str(tmp_path), kv.NEW_COMPONENT, {d: 0.005 + rnd.gauss(0, 0.03) for d in ds})     # noisy: undecided
    assert kv.enabled(str(tmp_path)) is True


def test_final_cap_ranks_by_v2_conviction_and_falls_back_to_debate_score():
    from orchestrator.master_orchestrator import _rank_and_split_by_position_cap as split
    dec = lambda score: NS(confidence_score=score)
    a = _sig("A", mom=0.95); kv.apply(a, "KNOWLEDGE_BUY")        # v2 9.35, Debate score low
    b = _sig("B", mom=0.10); kv.apply(b, "KNOWLEDGE_BUY")        # v2 6.8, Debate score high
    c = NS(symbol="C")                                           # no v2: Debate score only
    ex, capped = split([(b, dec(8.9), None), (a, dec(6.6), None), (c, dec(7.0), None)], 0, 2)
    assert [t[0].symbol for t in ex] == ["A", "C"] and [t[0].symbol for t in capped] == ["B"]
    # nothing carries v2: identical to the old ordering
    ex2, _ = split([(NS(symbol="X"), dec(6.5), None), (NS(symbol="Y"), dec(8.0), None)], 0, 1)
    assert ex2[0][0].symbol == "Y"


def test_shadow_pair_logged_once_a_day_with_the_top_five_of_each(tmp_path):
    pool = [_sig(f"S{i}", mom=i / 10.0, legacy=(None if i % 2 else 7.0 + i / 100)) for i in range(10)]
    for s in pool:
        kv.apply(s, "KNOWLEDGE_BUY")
    out = str(tmp_path)
    assert kv.log_shadow_pair(pool, "2027-01-04", out)["status"] == "OK"
    new = [json.loads(x)["symbol"] for x in open(os.path.join(out, f"{kv.NEW_COMPONENT}.jsonl"))]
    assert new == ["S9", "S8", "S7", "S6", "S5"] or set(new) == {"S9", "S8", "S7", "S6", "S5"}
    old = {json.loads(x)["symbol"] for x in open(os.path.join(out, f"{kv.OLD_COMPONENT}.jsonl"))}
    assert old == {"S8", "S6", "S4", "S2", "S0"}                       # even indexes carry a legacy conviction
    assert kv.log_shadow_pair(pool, "2027-01-04", out)["status"] == "ALREADY_LOGGED"
    assert kv.log_shadow_pair(pool[:3], "2027-01-05", out)["status"] == "POOL_TOO_SMALL"


def test_shadow_components_are_scored_at_20_sessions_too():
    from shadow_bench import bench as sb
    assert "kda_rank_v2_top5".startswith(sb.LONG_HORIZON_PREFIXES)


def test_orchestrator_skips_options_in_kda_and_wires_v2():
    src = open(os.path.join("orchestrator", "master_orchestrator.py"), encoding="utf-8").read()
    a = src.index("if _kda_sig.signal_type in (_SigType.OPTIONS, _SigType.SPREAD):")
    assert a < src.index("self.knowledge_pipeline.run_knowledge_shadow(", a - 2000)
    assert "_kv2.apply(_kda_sig" in src and "_kv2b.log_shadow_pair(enriched_signals)" in src


def test_index_records_never_reach_the_kda_outcome_data(tmp_path, monkeypatch):
    from knowledge_authority import kda_constant_refinement_engine as cre
    p = tmp_path / "ds.jsonl"
    rows = [{"symbol": "BANKNIFTY", "status": "OUTCOME_COMPLETE", "direction_correct": True, "trading_date": "2026-11-01"},
            {"symbol": "TCS", "status": "OUTCOME_COMPLETE", "direction_correct": False, "trading_date": "2026-11-01"}]
    p.write_text("\n".join(json.dumps(r) for r in rows))
    monkeypatch.setattr(cre, "_DATASET_PATH", p)
    assert [r["symbol"] for r in cre._load_dataset()] == ["TCS"]


def test_scanner_passes_momentum_to_the_signal():
    src = open(os.path.join("opportunity_engine", "equity_scanner_ai.py"), encoding="utf-8").read()
    assert '"mom_pct":          c.get("mom_pct")' in src and 'sig.momentum_pct = stock.get("mom_pct")' in src


def test_evidence_report_has_the_kda_v2_line():
    rep = ep.evidence_report()
    assert "kda_v2" in rep and "verdict" in rep["kda_v2"] and "kda_rank_v2_top5@20d" in rep["selection_bench"]
