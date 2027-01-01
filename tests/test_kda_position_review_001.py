"""KDA decides on open positions: hold while the thesis stands, exit when it is broken, never because of the calendar."""
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest

import config
import knowledge_authority.position_review as P


@pytest.fixture(scope="module")
def bars():
    """400 stocks, 300 sessions ending today. N399 is the strongest, N000 the weakest."""
    days = [d.date().isoformat() for d in pd.bdate_range(end=date.today(), periods=300)]
    rng = np.random.default_rng(1)
    rows = []
    for k in range(400):
        c = 100 * np.exp(np.cumsum((k - 200) / 200 * 0.003 + rng.normal(0, 0.004, 300)))
        rows.append(pd.DataFrame({"s": f"N{k:03d}.NS", "d": days, "o": c, "h": c * 1.01, "l": c * 0.99, "c": c, "v": 2e6}))
    return pd.concat(rows, ignore_index=True)


@pytest.fixture(scope="module")
def ev(bars):
    return P.Evidence(bars)


def shocked(bars, symbol, fall=0.06, volume=6e6, day=-1):
    b = bars.copy()
    i = b.index[(b.s == symbol + ".NS") & (b.d == sorted(b.d.unique())[day])][0]
    prev = b.at[i - 1, "c"]
    b.loc[i, ["o", "h", "l", "c", "v"]] = [prev, prev, prev * (1 - fall - .01), prev * (1 - fall), volume]
    return P.Evidence(b)


def order(symbol="N390", oid="1", days=12, **kw):
    return NS(**{**dict(order_id=oid, symbol=symbol, direction="BUY", product_type="CNC", strategy="KDA_AUTHORITY", entry_price=100.0,
                        actual_fill_price=100.0, stop_loss=95.0, target=112.0, fill_status="FILLED",
                        placed_at=datetime.now() - timedelta(days=days)), **kw})


def test_leader_is_held_however_long_it_has_been_held(ev, tmp_path):
    rows = P.review_positions([order(days=5), order("N395", "2", days=200)], ev, data_dir=str(tmp_path))
    assert [r["decision"] for r in rows] == [P.HOLD, P.HOLD] and rows[1]["sessions_held"] > 100


def test_stock_that_lost_its_leadership_is_sold_even_on_day_one(ev, tmp_path):
    r = P.review_positions([order("N100", days=1)], ev, data_dir=str(tmp_path))[0]
    assert r["decision"] == P.EXIT and r["reasons"] == [P.LEADERSHIP_LOST]


def test_heavy_volume_fall_breaks_the_thesis_but_a_quiet_fall_does_not(bars):
    last = -1
    assert P.judge(shocked(bars, "N390").at("N390", last))["reasons"] == [P.SHOCK_DAY]
    assert P.judge(shocked(bars, "N390", volume=2e6).at("N390", last))["decision"] == P.HOLD
    assert P.judge(shocked(bars, "N390", fall=0.004).at("N390", last))["decision"] == P.HOLD


def test_suspended_evidence_is_shown_but_does_not_sell(bars):
    d = P.judge(shocked(bars, "N390").at("N390", -1), suspended=[P.SHOCK_DAY])
    assert d["decision"] == P.HOLD and P.SHOCK_DAY in d["watch"]


def test_split_or_missing_history_gives_no_opinion(bars, ev):
    assert P.judge(None)["decision"] == P.WAIT
    split = P.Evidence(bars.assign(**{c: bars[c].where(~((bars.s == "N390.NS") & (bars.d == bars.d.max())), bars[c] / 2) for c in "ohlc"}))
    assert P.judge(split.at("N390", -1))["decision"] == P.WAIT


def test_half_loaded_last_session_is_ignored(bars):
    last = bars.d.max()
    assert P.Evidence(bars[(bars.d != last) | (bars.s < "N200")]).days[-1] < last


def test_shrinking_stock_count_is_not_mistaken_for_a_half_loaded_day(bars):
    last = bars.d.max()
    assert P.Evidence(bars[(bars.d != last) | (bars.s >= "N080")]).days[-1] == last


def test_held_and_shadow_stocks_keep_their_prices_after_leaving_the_universe(tmp_path):
    P._append(str(tmp_path / "entries.jsonl"), [{"date": date.today().isoformat(), "symbol": "NEW"}, {"date": "2026-01-01", "symbol": "OLD"}])
    P._write_json(str(tmp_path / "books.json"), {"kda_review": {"open": [{"symbol": "BOOK"}]}})
    assert P.symbols_to_refresh([order("HELD"), order("SHRT", direction="SHORT")], str(tmp_path)) == ["BOOK.NS", "HELD.NS", "NEW.NS"]


def test_review_is_written_once_a_day_and_skips_shorts(ev, tmp_path):
    o = [order(), order("N391", "2", direction="SHORT", product_type="INTRADAY")]
    assert len(P.review_positions(o, ev, data_dir=str(tmp_path))) == 1
    assert P.review_positions(o, ev, data_dir=str(tmp_path)) == []


def test_evidence_never_looks_ahead(bars, ev):
    cut = ev.days[-30]
    early = P.Evidence(bars[bars.d <= cut])
    i = ev.days.index(cut)
    assert early.at("N390", -1) == ev.at("N390", i)


def test_books_take_the_same_entries_and_differ_only_in_exits(ev):
    en = {ev.days[-40]: ["N390", "N395"]}
    both = P.books(ev, en)
    fixed, kda = both["fixed_rules"], both["kda_review"]
    assert {t["symbol"] for t in fixed["trades"]} == {"N390", "N395"} and {t["sessions"] for t in fixed["trades"]} <= set(range(6))
    assert kda["trades"] == [] and {p["symbol"] for p in kda["open"]} == {"N390", "N395"}
    assert fixed["trades"][0]["entered"] == ev.days[-39], "known on a day, bought at the next open"
    json.dumps(both)


def test_stop_fills_at_the_open_when_the_price_gaps_through_it():
    assert P._stop_only({"stop": 95.0}, 90.0, 91.0, 89.0) == (90.0, "STOP_HIT")
    assert P._stop_only({"stop": 95.0}, 99.0, 99.0, 94.0) == (95.0, "STOP_HIT")


def test_verdict_needs_eight_blocks_and_clear_evidence():
    eq = lambda daily, n: {"equity": [1 + daily * i for i in range(n)], "trades": []}
    assert P.compare({"fixed_rules": eq(-.001, 21), "kda_review": eq(.002, 21)})["status"] == "COLLECTING"
    assert P.compare({"fixed_rules": eq(-.001, 46), "kda_review": eq(.002, 46)})["status"] == "READY_FOR_OWNER_DECISION"
    assert P.compare({"fixed_rules": eq(.002, 46), "kda_review": eq(-.001, 46)})["status"] == "DISCONTINUE"


def test_entry_log_keeps_carry_buys_once(tmp_path):
    s = lambda **k: NS(**{**dict(symbol="A", direction="BUY", signal_type="equity", momentum_pct=.9, entry_price=10, strategy_name="x"), **k})
    sig = [s(), s(), s(symbol="B", direction="SHORT"), s(symbol="C", selection_engine=True), s(symbol="D", signal_type="options")]
    assert P.log_entries(sig, str(tmp_path)) == 1 and P.log_entries(sig, str(tmp_path)) == 0


# ?? authority ???????????????????????????????????????????????????????????????
def reviewed(tmp_path, monkeypatch, decision, mode="live", day=None, oid="1"):
    monkeypatch.setattr(config, "KDA_POSITION_AUTHORITY", mode)
    monkeypatch.setattr(P, "DATA_DIR", str(tmp_path))
    d = day or (date.today() - timedelta(days=1)).isoformat()
    P._append(str(tmp_path / "reviews.jsonl"), [{"date": d, "order_id": oid, "symbol": "N390", "decision": decision, "reasons": ["SHOCK_DAY"]}])


MORNING = datetime.now().replace(hour=10, minute=0)


def test_shadow_is_the_default_and_changes_nothing(tmp_path, monkeypatch):
    assert config.KDA_POSITION_AUTHORITY == "shadow"
    reviewed(tmp_path, monkeypatch, P.EXIT, mode="shadow")
    assert not P.manages(order()) and P.exits_due([order()], now=MORNING) == []


def test_live_exit_is_due_next_morning_not_before_prices_settle(tmp_path, monkeypatch):
    reviewed(tmp_path, monkeypatch, P.EXIT)
    assert [w for _, w in P.exits_due([order()], now=MORNING)] == ["SHOCK_DAY"]
    assert P.exits_due([order()], now=MORNING.replace(hour=9, minute=16)) == []
    assert P.exits_due([order(fill_status="PENDING")], now=MORNING) == []


def test_stale_or_missing_review_hands_the_position_back_to_the_fixed_rules(tmp_path, monkeypatch):
    reviewed(tmp_path, monkeypatch, P.HOLD, day=(date.today() - timedelta(days=9)).isoformat())
    assert not P.manages(order())
    reviewed(tmp_path, monkeypatch, P.WAIT, oid="2")
    assert not P.manages(order(oid="2")) and P.manages(order(oid="3", days=0))


@pytest.mark.parametrize("other", [dict(strategy="Momentum_Positional"), dict(strategy="Selection_Engine"), dict(direction="SHORT"), dict(product_type="INTRADAY")])
def test_other_lanes_are_never_managed(tmp_path, monkeypatch, other):
    reviewed(tmp_path, monkeypatch, P.HOLD)
    assert P.manages(order()) and not P.manages(order(**other))


def test_monitor_keeps_the_stop_and_drops_every_other_exit_when_kda_manages(tmp_path, monkeypatch):
    from trade_monitoring.trade_monitor import TradeMonitor
    m = TradeMonitor()
    o = order(adaptive_target=None, order_type="MARKET", confidence_score=7.0)
    m._last_regime = "range_market"
    assert m._adaptive_check("1", o, 97.0) == "adaptive_exit", "fixed rules: early loss at half the risk"
    reviewed(tmp_path, monkeypatch, P.HOLD)
    assert m._adaptive_check("1", o, 97.0) is None
    assert m._evaluate(o, 120.0) is None and o.stop_loss == 95.0, "no target, breakeven or trailing"
    assert m._evaluate(o, 94.9) == "close_sl"


def test_daily_sentence_says_whether_it_is_acted_on(tmp_path):
    P._write_json(str(tmp_path / "status.json"), {"authority": "shadow", "reviewed": {"A": [P.HOLD, "x"], "B": [P.EXIT, "SHOCK_DAY"]}})
    assert P.describe(str(tmp_path)) == "KDA view at the last close: keep A; sell B (heavy-volume fall) (advice only, not acted on)."


def test_daily_run_never_raises(tmp_path):
    assert P.run_daily([order()], db_path=str(tmp_path / "none.db"), data_dir=str(tmp_path))["status"] == "FAILED"


# ?? live authority through the real order manager ???????????????????????????
from tests.test_position_truth_001 import Broker, add, journal, make  # noqa: E402,F401


def test_calendar_no_longer_sells_a_position_kda_holds(make, tmp_path, monkeypatch):
    broker = Broker(held=9)
    om = make(broker)
    add(om, oid="1", days=30).strategy = "KDA_AUTHORITY"
    reviewed(tmp_path, monkeypatch, P.HOLD)
    assert om.check_and_expire_carries({"CUPID": 480.0}) == 0 and broker.orders == []
    monkeypatch.setattr(config, "KDA_POSITION_AUTHORITY", "shadow")
    assert om.check_and_expire_carries({"CUPID": 480.0}) == 1, "shadow: the fixed rule still applies"


@pytest.mark.parametrize("mode,found", [("live", True), ("shadow", False)])
def test_restart_keeps_a_position_held_longer_than_the_restore_window(make, tmp_path, monkeypatch, mode, found):
    om = make(Broker(held=9))
    row = {"event": "OPEN", "timestamp": (datetime.now() - timedelta(days=60)).astimezone().isoformat(), "order_id": "1", "broker_order_id": "1",
           "symbol": "CUPID", "direction": "BUY", "quantity": 9, "entry_price": 452.0, "stop_loss": 397.76, "target_price": 700.0,
           "strategy": "KDA_AUTHORITY", "fill_status": "FILLED", "actual_fill_price": 452.0, "product_type": "CNC", "initial_stop_loss": 397.76}
    old = {**row, "order_id": "2", "symbol": "OLDONE"}
    (tmp_path / "live.jsonl").write_text(json.dumps(row) + "\n" + json.dumps(old) + "\n", encoding="utf-8")
    reviewed(tmp_path, monkeypatch, P.HOLD, mode=mode)
    om._restore_from_live_journal()
    assert ("1" in om._orders) is found and "2" not in om._orders
