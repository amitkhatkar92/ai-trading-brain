import json
import os
import tempfile
from datetime import date

from research_governance import governor


def test_shipped_registry_is_complete_and_valid():
    exps = governor.load_registry()
    assert len(exps) >= 10
    assert governor.validate(exps) == []


def test_validate_flags_missing_fields_bad_decision_and_duplicates():
    good = {k: "x" for k in governor.REQUIRED_FIELDS}
    good.update(decision="CONTINUE", decision_date="2026-12-31", id="a")
    bad = dict(good, id="a", success_criteria="", decision="MAYBE", decision_date="soon")
    problems = governor.validate([good, bad])
    text = " ".join(problems)
    assert "duplicate id" in text and "missing success_criteria" in text
    assert "not in" in text and "ISO date" in text


def test_overdue_only_counts_waiting_decisions_on_or_after_due_date():
    base = {k: "x" for k in governor.REQUIRED_FIELDS}
    e = lambda i, d, dd: dict(base, id=i, decision=d, decision_date=dd)
    exps = [e("a", "CONTINUE", "2026-12-02"), e("b", "CONTINUE", "2026-12-03"),
            e("c", "DISCONTINUE", "2026-11-01"), e("d", "AWAITING_OWNER", "2026-12-01")]
    assert {x["id"] for x in governor.overdue(exps, date(2026, 12, 2))} == {"a", "d"}


def test_daily_check_alerts_once_per_experiment_and_never_raises(monkeypatch):
    tmp = tempfile.mkdtemp()
    monkeypatch.setattr(governor, "STATE_PATH", os.path.join(tmp, "s.json"))
    reg = os.path.join(tmp, "r.json")
    base = {k: "x" for k in governor.REQUIRED_FIELDS}
    json.dump({"experiments": [dict(base, id="a", decision="CONTINUE", decision_date="2026-12-01")]}, open(reg, "w"))
    sent = []
    s1 = governor.run_daily_check(date(2026, 12, 2), notify=sent.append, registry_path=reg)
    s2 = governor.run_daily_check(date(2026, 12, 3), notify=sent.append, registry_path=reg)
    assert s1["overdue"] == ["a"] and len(sent) == 1 and s2["overdue"] == ["a"]
    assert "error" in governor.run_daily_check(registry_path=os.path.join(tmp, "missing.json"))


def test_lessons_file_is_complete():
    import json
    from pathlib import Path
    data = json.loads((Path(governor.REGISTRY_PATH).parent / "lessons.json").read_text(encoding="utf-8"))
    ids = [x["id"] for x in data["lessons"]]
    assert len(ids) == len(set(ids)) >= 8
    for x in data["lessons"]:
        for k in ("id", "date", "area", "lesson", "evidence", "action"):
            assert str(x.get(k, "")).strip(), (x.get("id"), k)


def test_a_discontinued_experiment_is_stopped_and_nothing_else(tmp_path):
    import json
    import pytest
    from research_governance import governor as g
    path = tmp_path / "r.json"
    path.write_text(json.dumps({"experiments": [{"id": "a", "decision": "DISCONTINUE"}, {"id": "b", "decision": "UNDECIDED"}]}))
    with pytest.raises(g.ExperimentStopped):
        g.require_running("a", str(path))
    g.require_running("b", str(path))
    g.require_running("unknown", str(path))
    g.require_running("a", str(tmp_path / "missing.json"))
