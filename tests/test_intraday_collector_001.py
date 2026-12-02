import os
import tempfile
from datetime import date

from intraday_research import collector, store


def _resp(ts_list):
    n = len(ts_list)
    return {"status": "success", "data": {
        "timestamp": ts_list, "open": [1.0] * n, "high": [2.0] * n, "low": [0.5] * n,
        "close": [1.5] * n, "volume": [100] * n}}


class FakeDhan:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def intraday_minute_data(self, **kw):
        self.calls.append(kw)
        return self.script.pop(0) if self.script else _resp([])


def _con():
    return store.connect(os.path.join(tempfile.mkdtemp(), "t.db"))


def test_parse_rejects_failures_and_short_arrays():
    assert store.parse_dhan_response({"status": "failure"}) == []
    assert store.parse_dhan_response(None) == []
    assert store.parse_dhan_response({"status": "success", "data": {"timestamp": [1, 2], "open": [1]}}) == []
    rows = store.parse_dhan_response(_resp([1000, 1300]))
    assert [r[0] for r in rows] == [1000, 1300]


def test_windows_never_exceed_90_days_and_cover_range():
    w = store.windows("2024-10-01", "2026-12-02")
    assert w[0][0] == "2024-10-01" and w[-1][1] == "2026-12-02"
    for a, b in w:
        assert (date.fromisoformat(b) - date.fromisoformat(a)).days < 90


def test_collect_inserts_dedups_and_resumes():
    con = _con()
    dhan = FakeDhan([_resp([1748835900, 1748836200])] * 5)
    lookup = lambda s: {"security_id": "1", "segment": "NSE_EQ", "itype": "EQUITY"}
    s1 = collector.collect(dhan, lookup, ["AAA"], start="2025-06-01", end="2025-06-10", con=con, sleep=lambda x: None)
    assert s1["bars"] == 2 and s1["calls"] == 1
    # second run: the bars already exist, resume from the day after the last bar
    s2 = collector.collect(dhan, lookup, ["AAA"], start="2025-06-01", end="2025-06-10", con=con, sleep=lambda x: None)
    assert s2["bars"] == 0
    assert con.execute("select count(*) from intraday_bars").fetchone()[0] == 2


def test_rate_limit_backs_off_then_succeeds():
    con = _con()
    limited = {"status": "failure", "remarks": {"error_code": "DH-904"}}
    dhan = FakeDhan([limited, limited, _resp([1748835900])])
    slept = []
    collector.collect(dhan, lambda s: {"security_id": "1", "segment": "NSE_EQ"}, ["AAA"], start="2025-06-01",
                      end="2025-06-05", con=con, sleep=slept.append)
    assert len(dhan.calls) == 3 and con.execute("select count(*) from intraday_bars").fetchone()[0] == 1
    assert max(slept) >= 4.0


def test_unknown_symbol_and_failure_are_counted_not_raised():
    con = _con()
    s = collector.collect(FakeDhan([{"status": "failure", "remarks": {}}]),
                          lambda x: None if x == "ZZZ" else {"security_id": "1", "segment": "NSE_EQ"},
                          ["ZZZ", "AAA"], start="2025-06-01", end="2025-06-05", con=con, sleep=lambda x: None)
    assert s["no_meta"] == 1 and s["failed"] == 1
    assert con.execute("select status from fetch_log").fetchone()[0] == "FAILED"


def test_end_date_is_passed_exclusive_plus_one():
    con = _con()
    dhan = FakeDhan([_resp([1748835900])])
    collector.collect(dhan, lambda s: {"security_id": "1", "segment": "NSE_EQ"}, ["AAA"], start="2025-06-01",
                      end="2025-06-05", con=con, sleep=lambda x: None)
    assert dhan.calls[0]["to_date"] == "2025-06-06"


def test_topup_is_scheduled_after_close_and_cli_only_disables_logging():
    import config
    from pathlib import Path
    assert config.SCHEDULE["intraday_5m_topup"] > config.SCHEDULE["selection_engine_score"]
    orch = Path("orchestrator/master_orchestrator.py").read_text(encoding="utf-8")
    assert 'SCHEDULE["intraday_5m_topup"]' in orch and "_run_intraday_topup" in orch
    seed = Path("scripts/seed_intraday_5m_001.py").read_text(encoding="utf-8")
    main_body = seed.split("def main", 1)[1].split("if __name__", 1)[0]
    assert "logging.disable" not in main_body
