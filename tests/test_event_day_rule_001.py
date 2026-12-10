"""DTA-EVENT-CALENDAR-001 / DTA-EVENT-DAY-RULE-001."""
import json
import sqlite3
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from market_intelligence import event_calendar as cal
from research_governance import event_day_rule as rule


def _sig(sym="SBIN", direction="BUY", intraday=False, entry=100.0, stop=95.0):
    return SimpleNamespace(symbol=sym, direction=direction, intraday_only=intraday,
                           entry_price=entry, stop_loss=stop, strategy_name="KDA_AUTHORITY")


def _order(sym="SBIN", qty=10, entry=100.0, stop=95.0, product="CNC", direction="BUY", oid="o1"):
    return SimpleNamespace(symbol=sym, quantity=qty, entry_price=entry, stop_loss=stop,
                           product_type=product, direction=direction, order_id=oid,
                           strategy="KDA_AUTHORITY", status="open", fill_price=entry)


# ── calendar ────────────────────────────────────────────────────────────────
def test_calendar_matches_official_dates():
    fomc = {e["date"] for e in cal.EVENTS if e["kind"] == "FOMC"}
    assert "2026-12-09" in fomc and "2026-10-28" in fomc and "2027-03-17" in fomc
    # dates the old scanner list wrongly held
    assert "2026-05-07" not in fomc and "2026-11-05" not in fomc
    assert "2027-10-27" not in fomc  # strategy meeting, no decision


def test_after_close_events_carry_gap_risk_but_rbi_does_not():
    assert [e["kind"] for e in cal.carry_gap_risk_events(date(2026, 12, 9))] == ["FOMC"]
    assert [e["kind"] for e in cal.carry_gap_risk_events(date(2026, 12, 10))] == ["US_CPI"]
    assert cal.carry_gap_risk_events(date(2026, 12, 4)) == []  # RBI only, resolves by 11:00 IST
    assert cal.carry_gap_risk_events(date(2026, 12, 11)) == []


def test_scanner_and_event_detection_use_calendar():
    from global_intelligence.market_distortion_scanner import CENTRAL_BANK_DATES
    from market_intelligence.event_detection_ai import KNOWN_EVENTS
    assert CENTRAL_BANK_DATES["2026-12-09"].startswith("US Fed")
    assert "2026-12-10" in CENTRAL_BANK_DATES  # reaction day / CPI
    assert "2026-05-07" not in CENTRAL_BANK_DATES
    assert KNOWN_EVENTS["2026-12-09"]["resolve_hour_ist"] is None
    assert "2027-01-13" in KNOWN_EVENTS


# ── shadow rule ─────────────────────────────────────────────────────────────
def test_would_block_only_late_delivery_buys_on_event_day(tmp_path):
    led = str(tmp_path / "l.jsonl")
    ev_day = datetime(2026, 12, 10, 13, 30)
    assert rule.shadow_check_new_entry(_sig(), ev_day, led) is True
    assert rule.shadow_check_new_entry(_sig("INFY"), datetime(2026, 12, 10, 11, 0), led) is False  # before cutoff
    assert rule.shadow_check_new_entry(_sig("AVALON", "SHORT", True), ev_day, led) is False        # intraday short
    assert rule.shadow_check_new_entry(_sig("TCS", "BUY", True), ev_day, led) is False             # intraday flag
    assert rule.shadow_check_new_entry(_sig(), datetime(2026, 12, 11, 14, 0), led) is False        # no event
    rows = [json.loads(x) for x in open(led)]
    assert [r["symbol"] for r in rows] == ["SBIN"] and rows[0]["kind"] == "WOULD_BLOCK"


def test_would_block_is_idempotent_and_never_raises(tmp_path):
    led = str(tmp_path / "l.jsonl")
    t = datetime(2026, 12, 10, 14, 0)
    rule.shadow_check_new_entry(_sig(), t, led)
    rule.shadow_check_new_entry(_sig(), t, led)
    assert len(open(led).read().splitlines()) == 1
    assert rule.shadow_check_new_entry(object(), t, led) is False


# ── exposure / snapshot ─────────────────────────────────────────────────────
def test_exposure_report_counts_only_open_delivery_longs(tmp_path, monkeypatch):
    monkeypatch.setattr(rule, "_sector_map", lambda: {"SBIN": "Financial Services", "ITC": "FMCG"})
    orders = [_order("SBIN"), _order("ITC", oid="o2"), _order("AVALON", product="INTRADAY", direction="SHORT", oid="o3")]
    rep = rule.exposure_report(orders, date(2026, 12, 10))
    assert rep["carries"] == 2 and rep["rate_sensitive_symbols"] == ["SBIN"]
    assert rep["loss_if_all_stops_hit"] == 100.0  # 2 x (100-95) x 10
    assert "Rs" in rule.format_exposure_alert(rep)


def test_snapshot_only_on_event_day_and_once(tmp_path):
    led = str(tmp_path / "l.jsonl")
    assert rule.snapshot_open_carries([_order()], date(2026, 12, 11), ledger=led) == 0
    assert rule.snapshot_open_carries([_order()], date(2026, 12, 10), ledger=led) == 1
    assert rule.snapshot_open_carries([_order()], date(2026, 12, 10), ledger=led) == 0


# ── resolution and verdict ──────────────────────────────────────────────────
def _db(tmp_path, bars):
    p = str(tmp_path / "m.db")
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE ohlcv_daily (symbol TEXT, trade_date TEXT, open REAL, close REAL)")
    con.executemany("INSERT INTO ohlcv_daily VALUES (?,?,?,?)", bars)
    con.commit(); con.close()
    return p


def test_resolve_uses_next_session_and_flags_stop_gap(tmp_path):
    led, res = str(tmp_path / "l.jsonl"), str(tmp_path / "r.jsonl")
    rule._append(led, {"date": "2026-12-10", "kind": "OPEN_CARRY", "event": "x", "symbol": "SBIN",
                       "order_id": "o1", "ref_price": 100.0, "stop": 95.0})
    db = _db(tmp_path, [("SBIN.NS", "2026-12-10", 100, 100), ("SBIN.NS", "2026-12-11", 94, 97)])
    assert rule.resolve_matured(led, res, db) == 1
    r = json.loads(open(res).read())
    assert r["next_session"] == "2026-12-11" and r["ret_open_pct"] == -6.0
    assert r["ret_close_pct"] == -3.0 and r["gapped_through_stop"] is True
    assert rule.resolve_matured(led, res, db) == 0  # idempotent


def test_unresolved_when_no_next_session(tmp_path):
    led, res = str(tmp_path / "l.jsonl"), str(tmp_path / "r.jsonl")
    rule._append(led, {"date": "2026-12-10", "kind": "WOULD_BLOCK", "event": "x", "symbol": "SBIN",
                       "ref_price": 100.0, "stop": 95.0})
    db = _db(tmp_path, [("SBIN.NS", "2026-12-10", 100, 100)])
    assert rule.resolve_matured(led, res, db) == 0


@pytest.mark.parametrize("close_ret,expected", [(-1.0, "SUPPORTS_RULE"), (1.0, "CONTRADICTS_RULE"), (0.0, "NO_CLEAR_EFFECT")])
def test_verdict_needs_enough_events(tmp_path, close_ret, expected):
    res = str(tmp_path / "r.jsonl")
    for i in range(rule.MIN_EVENTS_FOR_VERDICT):
        rule._append(res, {"date": f"2027-01-{10 + i}", "kind": "WOULD_BLOCK", "symbol": "A",
                           "ret_open_pct": close_ret, "ret_close_pct": close_ret, "gapped_through_stop": False})
    assert rule.summarize(res)["verdict"] == expected
    assert rule.summarize(str(tmp_path / "none.jsonl"))["verdict"] == "TOO_EARLY"


def test_additional_events_and_shadow_scope():
    kinds = {e["kind"] for e in cal.EVENTS}
    assert {"US_NFP", "ECB", "BOJ", "BUDGET"} <= kinds
    # NFP after the close is HIGH and feeds the shadow rule; ECB is MEDIUM and does not
    assert [e["kind"] for e in cal.carry_gap_risk_events(date(2027, 3, 5))] == ["US_NFP"]
    assert cal.carry_gap_risk_events(date(2027, 3, 18)) == []  # ECB and BoJ: medium / in-session
    from global_intelligence.market_distortion_scanner import CENTRAL_BANK_DATES
    assert "2027-03-18" in CENTRAL_BANK_DATES            # ECB flagged
    assert "2027-04-28" in CENTRAL_BANK_DATES            # FOMC day, not a BoJ-only day
    assert "2027-01-22" not in CENTRAL_BANK_DATES        # BoJ-only day is not a scanner flag
    assert "2026-12-10" in CENTRAL_BANK_DATES            # old wrong ECB date no longer the reason
    assert "2026-10-22" not in CENTRAL_BANK_DATES        # wrong old ECB date removed


def test_experiment_registry_still_valid():
    from research_governance.governor import load_registry, validate
    reg = load_registry()
    assert any(e["id"] == "event_day_carry_rule" for e in reg)
    assert validate(reg) == []


def test_module_never_imports_trading_code():
    src = open(rule.__file__, encoding="utf-8").read()
    for bad in ("execution_engine", "order_manager", "risk_control", "dhan_"):
        assert bad not in src
