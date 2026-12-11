"""DTA-MESSAGE-CLARITY-001: plain-language Telegram messages and HTML transport."""
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from notifications import message_text as mt
from notifications.daily_report import (build_report, closed_today, guardian_risk, open_positions,
                                        send_daily_report)
from notifications.notifier_manager import Alert, AlertType


# ── wording ─────────────────────────────────────────────────────────────────
def test_trade_opened_states_size_risk_and_gain():
    title, body = mt.trade_opened_text("HDFCLIFE", "BUY", 580.35, 570.86, 600.0, "KDA_AUTHORITY", "live", 12)
    assert title == "🟢 Bought HDFCLIFE"
    assert "12 shares at ₹580.35" in body and "lose about ₹114" in body and "gain about ₹236" in body
    assert "Live" in body and "PAPER" not in body


def test_short_is_described_as_intraday():
    title, body = mt.trade_opened_text("AVALON", "SHORT", 2185, 2294.25, 2000, "Selection_Engine", "live", 1)
    assert title == "🔴 Shorted AVALON" and "closed the same day" in body and "1 share at" in body


def test_trade_closed_explains_reason_and_result():
    title, body = mt.trade_closed_text("RAYMOND", -1130.3, -2.3, "Momentum_Positional", "live",
                                       "STOP_HIT", 1370.2, 1003.39, 3, "BUY")
    assert title == "🔴 Closed RAYMOND: loss ₹1,130"
    assert "Bought 3 at ₹1,370.20, sold at ₹1,003.39" in body
    assert "230% of the risk we planned" in body and "Why: stop loss hit" in body


def test_trade_closed_win_wording_and_unknown_reason():
    title, body = mt.trade_closed_text("ITC", 120, 1.4, "x", "live", "SOMETHING_NEW")
    assert title.startswith("💰") and "profit" in title and "1.4× the risk" in body
    assert "Why: something new" in body


def test_monitoring_gap_and_distortion_text():
    g = mt.monitoring_gap_text(12, 5, "11:20", "11:32")
    assert "paused for 12 minutes" in g and "5 open positions" in g and "broker stayed active" in g
    d = mt.distortion_text("HIGH", 4, ["central_bank_event", "equity_panic"])
    assert "HIGH (score 4 of 8)" in d and "US stocks fell sharply" in d and "limits are not changed" in d
    assert "equity_panic" not in d


def test_daily_report_halted_day():
    closed = [{"symbol": "RAYMOND", "pnl": -1130.0, "reason": "STOP_HIT"},
              {"symbol": "COALINDIA", "pnl": 55.5, "reason": "SESSION_EXPIRED"}]
    opens = [{"symbol": "CUPID", "unrealised": 100.0, "stop": 397.76, "near_stop": False}]
    title, body = mt.daily_report_text("Thu 10 Dec", 50000, closed, opens,
                                       {"halted": True, "daily_pnl": -1215.7, "limit_pct": 2.0},
                                       ["US CPI tonight"], [])
    assert title == "📋 Daily report – Thu 10 Dec"
    assert "₹-1,074 (-2.1% of ₹50,000)" in body and "2 closed, 1 won, 1 lost" in body
    assert body.index("RAYMOND") < body.index("COALINDIA")          # worst first
    assert "stop loss hit" in body and "New trades were stopped" in body
    assert "Needs your attention: none" in body and "Tomorrow: US CPI tonight" in body


def test_daily_report_quiet_day_and_caps_long_lists():
    _, body = mt.daily_report_text("x", 50000, [], [], {"halted": False, "daily_pnl": 0}, [], [])
    assert "no trades closed" in body and "Open now: none" in body and "within limits" in body
    many = [{"symbol": f"S{i}", "pnl": -i, "reason": None} for i in range(12)]
    assert "and 4 more" in mt.daily_report_text("x", 50000, many, [], {}, [], [])[1]


def test_sandy_short_text():
    t = mt.sandy_short_text(28, 20, 5, ["A: stuck", "B: x"])
    assert "28 checked. 20 working, 5 waiting" in t and "2 flagged" in t and "Sandy report" in t


# ── collectors ──────────────────────────────────────────────────────────────
def _journal(tmp_path, rows):
    p = tmp_path / "j.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return str(p)


def test_closed_today_uses_ist_date(tmp_path):
    # 22:00 UTC on 9 Dec = 03:30 IST on 10 Dec
    j = _journal(tmp_path, [
        {"event": "CLOSE", "timestamp": "2026-12-09T22:00:00+00:00", "order_id": "a", "symbol": "A",
         "quantity": 1, "pnl": 10, "reason": "STOP_HIT", "direction": "BUY"},
        {"event": "CLOSE", "timestamp": "2026-12-10T05:00:00+00:00", "order_id": "b", "symbol": "B",
         "quantity": 1, "pnl": -5, "reason": "EARLY_LOSS", "direction": "BUY"},
        {"event": "OPEN", "timestamp": "2026-12-10T05:00:00+00:00", "order_id": "c", "symbol": "C"}])
    assert sorted(r["symbol"] for r in closed_today(date(2026, 12, 10), j)) == ["A", "B"]
    assert [r["symbol"] for r in closed_today(date(2026, 12, 9), j)] == []


def test_open_positions_unrealised_and_near_stop():
    o = SimpleNamespace(order_id="1", symbol="X", direction="BUY", quantity=10, entry_price=100.0,
                        fill_price=100.0, stop_loss=95.0, status="open", fill_status="FILLED")
    s = SimpleNamespace(order_id="2", symbol="Y", direction="SHORT", quantity=2, entry_price=50.0,
                        fill_price=50.0, stop_loss=55.0, status="open", fill_status="FILLED")
    p = SimpleNamespace(order_id="3", symbol="P", direction="BUY", quantity=1, entry_price=10.0,
                        fill_price=0, stop_loss=9.0, status="open", fill_status="PENDING")
    got = {r["symbol"]: r for r in open_positions([o, s, p], lambda r: {"1": 96.0, "2": 48.0}.get(r.order_id))}
    assert set(got) == {"X", "Y"}                      # unfilled order is not a position
    assert got["X"]["unrealised"] == -40.0 and got["X"]["near_stop"] is True
    assert got["Y"]["unrealised"] == 4.0 and got["Y"]["near_stop"] is False


def test_guardian_risk_reads_only_todays_state(tmp_path):
    p = tmp_path / "g.json"
    p.write_text(json.dumps({"session_date": "2026-12-10", "daily_pnl": -1215.7, "trading_halted": True}))
    assert guardian_risk(date(2026, 12, 10), str(p))["halted"] is True
    assert guardian_risk(date(2026, 12, 11), str(p), fallback_pnl=-5)["halted"] is False


def test_build_report_flags_untracked_and_near_stop():
    _, body = build_report(date(2026, 12, 11), 50000, [], [{"symbol": "X", "unrealised": -40, "stop": 95,
                                                              "near_stop": True}],
                           {"halted": False, "daily_pnl": 0}, [{"symbol": "SBIN"}])
    assert "Close to their stop: X" in body and "not tracking: SBIN" in body


def test_send_daily_report_never_raises_and_sends(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sent = []
    n = SimpleNamespace(plain_alert=lambda t, b: sent.append((t, b)))
    om = SimpleNamespace(get_open_orders=lambda: [], audit_untracked_holdings=lambda: None)
    assert send_daily_report(n, om, SimpleNamespace(_last_good_ltp={}), 50000, today=date(2026, 12, 11))
    assert sent and sent[0][0].startswith("📋 Daily report")
    assert send_daily_report(None, om, None, 50000) is False


# ── Telegram transport ──────────────────────────────────────────────────────
def test_html_body_is_sent_as_html_with_escaping():
    a = Alert(AlertType.MARKET_ALERT, "Pipeline & health", "<b>calendar</b> n<10 & more")
    assert a.is_html()
    h = a.to_telegram_html()
    assert "<b>Pipeline &amp; health</b>" in h and "<b>calendar</b>" in h
    assert "n&lt;10 &amp; more" in h
    plain = a.to_plain_message()
    assert "<b>" not in plain and "calendar n<10 & more" in plain


def test_force_html_protects_underscores_and_markdown_chars():
    a = Alert(AlertType.MARKET_ALERT, "t", "Strategy: KDA_AUTHORITY *x*", force_html=True)
    assert a.is_html() and "KDA_AUTHORITY *x*" in a.to_telegram_html()
    assert not Alert(AlertType.MARKET_ALERT, "t", "plain `code`").is_html()


# ── monitoring-gap alert only inside one trading day ────────────────────────
def _run_gap(monkeypatch, last_ts, now):
    import orchestrator.master_orchestrator as mo
    sent = []

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(mo, "datetime", FakeDT)
    import notifications.notifier_manager as nm
    monkeypatch.setattr(nm, "get_notifier", lambda: SimpleNamespace(plain_alert=lambda t, b: sent.append(b)))
    stub = SimpleNamespace(_last_monitor_ts=last_ts, _is_market_session=lambda: True,
                           trade_monitor=SimpleNamespace(get_open_trades=lambda: [1, 2, 3]),
                           order_manager=SimpleNamespace(update_restore_stats=lambda **k: None))
    try:
        mo.MasterOrchestrator._do_monitor(stub)
    except Exception:
        pass                      # the rest of the cycle needs a full orchestrator
    return sent


def test_overnight_gap_is_not_reported(monkeypatch):
    now = datetime(2026, 12, 11, 9, 17)
    assert _run_gap(monkeypatch, datetime(2026, 12, 10, 15, 30), now) == []


def test_midday_gap_is_reported_in_plain_words(monkeypatch):
    now = datetime(2026, 12, 11, 11, 32)
    out = _run_gap(monkeypatch, datetime(2026, 12, 11, 11, 10), now)
    assert len(out) == 1 and "paused for 22 minutes" in out[0] and "11:10–11:32" in out[0]
