"""DTA-SELECTION-ENGINE-001 pre-Monday hardening: short stop orders, exit-fill verification,
unfilled-entry stop cleanup, untracked-holdings audit, exit price lookup, log-only gate default."""
from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("PAPER_TRADING", "true")

from execution_engine import order_manager as omod
from execution_engine.order_manager import OrderManager, OrderRecord


def _om(broker=None, paper=False):
    om = OrderManager.__new__(OrderManager)
    om._paper_mode = paper
    om._orders = {}
    om._portfolio = MagicMock()
    om._portfolio.positions = {}
    om._portfolio.realised_pnl = 0.0
    om._broker = broker
    om._reentry_slots = {}
    om._aet_pending = {}
    om._ltp_stale_at = {}
    om._journal_lock = threading.Lock()
    om._restore_stats = {"restored_today": 0}
    om._trade_monitor = None
    om._swap_rotation_date = ""
    om._append_live_journal = MagicMock()
    return om


def _rec(order_id="O1", symbol="AAA", direction="SHORT", qty=3, **kw):
    r = OrderRecord(order_id=order_id, broker_order_id=order_id, symbol=symbol, direction=direction,
                    quantity=qty, entry_price=100.0, stop_loss=105.0 if direction != "BUY" else 95.0,
                    target=90.0, strategy="Selection_Engine", status="open", fill_status="FILLED",
                    placed_at=datetime.now(), initial_stop_loss=105.0, product_type="INTRADAY")
    for k, v in kw.items():
        setattr(r, k, v)
    return r


# ── stop-limit price side ────────────────────────────────────────────────────

class TestStopLimitSide:
    def test_buy_stop_limit_sits_above_the_trigger_sell_below(self):
        assert omod._sl_limit_price("BUY", 100.0) == pytest.approx(100.5)
        assert omod._sl_limit_price("SELL", 100.0) == pytest.approx(99.5)

    def test_short_entry_places_a_buy_stop_with_limit_above_trigger(self):
        from models.trade_signal import SignalDirection, SignalStrength, SignalType, TradeSignal
        broker = MagicMock()
        broker.place_sl_order.return_value = "SL1"
        om = _om(broker)
        sig = TradeSignal(symbol="AAA", direction=SignalDirection.SHORT, signal_type=SignalType.EQUITY,
                          strength=SignalStrength.MODERATE, entry_price=100.0, stop_loss=105.0,
                          target_price=90.0, quantity=3)
        with patch.object(omod, "_resolve_tick_size", return_value=0.05):
            assert om._place_stop_loss(sig, 3, "E1", product_type="INTRADAY") == "SL1"
        kw = broker.place_sl_order.call_args.kwargs
        assert kw["transaction_type"] == "BUY"
        assert kw["price"] > kw["trigger_price"] == pytest.approx(105.0)

    def test_long_entry_stop_is_unchanged(self):
        from models.trade_signal import SignalDirection, SignalStrength, SignalType, TradeSignal
        broker = MagicMock()
        om = _om(broker)
        sig = TradeSignal(symbol="AAA", direction=SignalDirection.BUY, signal_type=SignalType.EQUITY,
                          strength=SignalStrength.MODERATE, entry_price=100.0, stop_loss=95.0,
                          target_price=110.0, quantity=3)
        with patch.object(omod, "_resolve_tick_size", return_value=0.05):
            om._place_stop_loss(sig, 3, "E1", product_type="CNC")
        kw = broker.place_sl_order.call_args.kwargs
        assert kw["transaction_type"] == "SELL" and kw["price"] < kw["trigger_price"]


# ── an unfilled entry must not leave its stop order alive ────────────────────

def test_expired_unfilled_entry_cancels_its_stop_order():
    broker = MagicMock()
    broker.get_positions.return_value = {"status": "success", "data": []}
    broker.get_portfolio.return_value = {"status": "success", "data": []}
    broker.get_order_status.return_value = {"status": "TRIGGER_PENDING"}
    om = _om(broker)
    rec = _rec("PEND1", fill_status="PENDING", sl_order_id="SL9", order_type="LIMIT",
               sl_placed_date=datetime.now().date().isoformat(),
               placed_at=datetime.now() - timedelta(minutes=30))
    om._orders["PEND1"] = rec
    with patch("data_feeds.dhan_feed.DHAN_SECURITY_MAP", {"AAA": {"security_id": "111", "segment": "NSE_EQ"}}):
        assert om.check_and_expire_stale_limits(candle_expiry=1) == ["PEND1"]
    cancelled = [c.args[0] if c.args else c.kwargs.get("order_id") for c in broker.cancel_order.call_args_list]
    assert "PEND1" in cancelled and "SL9" in cancelled


# ── exit-fill verification ───────────────────────────────────────────────────

class TestExitVerification:
    def _broker(self, statuses):
        b = MagicMock()
        b.get_fill_details.side_effect = [{"status": s, "detail": "RMS: blocked"} for s in statuses]
        return b

    @pytest.mark.parametrize("status", ["REJECTED", "CANCELLED"])
    def test_definitive_negative_status_is_reported(self, status):
        om = _om(self._broker([status]))
        assert status in om._exit_order_rejected("X1")

    def test_filled_pending_unknown_and_errors_are_not_rejections(self):
        with patch.object(omod.time, "sleep"):
            assert _om(self._broker(["FILLED"]))._exit_order_rejected("X") is None
            assert _om(self._broker(["PENDING", "PENDING", "PENDING"]))._exit_order_rejected("X") is None
            b = MagicMock(); b.get_fill_details.side_effect = RuntimeError("api down")
            assert _om(b)._exit_order_rejected("X") is None

    def test_pending_then_rejected_is_caught_on_a_later_poll(self):
        with patch.object(omod.time, "sleep"):
            assert "REJECTED" in _om(self._broker(["PENDING", "REJECTED"]))._exit_order_rejected("X")

    def test_paper_sim_and_missing_ids_skip_the_check(self):
        broker = self._broker(["REJECTED"])
        assert _om(broker, paper=True)._exit_order_rejected("X") is None
        assert _om(broker)._exit_order_rejected("SIM_X") is None
        assert _om(broker)._exit_order_rejected(None) is None
        broker.get_fill_details.assert_not_called()

    def _live_close(self, fill_status):
        broker = MagicMock()
        broker.get_positions.return_value = {"status": "success", "data": [
            {"securityId": "111", "netQty": -3, "positionType": "SHORT"}]}
        broker.get_portfolio.return_value = {"status": "success", "data": []}
        broker.get_fill_details.return_value = {"status": fill_status, "detail": "x"}
        om = _om(broker)
        rec = _rec()
        om._orders["O1"] = rec
        with patch.object(OrderManager, "_broker_place", return_value="EXIT1") as bp, \
                patch.object(omod, "_resolve_tick_size", return_value=0.05), \
                patch.object(omod.time, "sleep"), \
                patch("data_feeds.dhan_feed.DHAN_SECURITY_MAP", {"AAA": {"security_id": "111", "segment": "NSE_EQ"}}):
            ok = om.close_position("O1", 99.0, reason="SELECTION_ENGINE_TIME_EXIT")
        return ok, rec, bp, om

    def test_rejected_cover_keeps_the_short_open_for_retry(self):
        ok, rec, bp, om = self._live_close("REJECTED")
        assert ok is False and rec.status == "open"
        assert bp.call_args.args[1] == "BUY"                       # a short is closed with a BUY

    def test_filled_cover_closes_normally_with_short_pnl(self):
        ok, rec, _, _ = self._live_close("FILLED")
        assert ok is True and rec.status == "closed" and rec.pnl > 0   # sold 100, covered 99


# ── untracked-holdings audit ─────────────────────────────────────────────────

class TestHoldingsAudit:
    def _books(self, positions, holdings):
        b = MagicMock()
        b.get_positions.return_value = {"status": "success", "data": positions}
        b.get_portfolio.return_value = {"status": "success", "data": holdings}
        return b

    def test_flags_shares_the_broker_holds_that_nothing_tracks(self):
        holdings = [{"tradingSymbol": "SBIN", "totalQty": 5, "lastTradedPrice": 1100.0},
                    {"tradingSymbol": "WIPRO", "totalQty": 19, "lastTradedPrice": 190.0}]
        positions = [{"tradingSymbol": "WIPRO", "netQty": 20}]
        om = _om(self._books(positions, holdings))
        om._orders["W1"] = _rec("W1", "WIPRO", "BUY", 19)
        om._orders["W2"] = _rec("W2", "WIPRO", "BUY", 20)
        out = om.audit_untracked_holdings()
        assert out == [{"symbol": "SBIN", "broker_qty": 5, "tracked_qty": 0, "diff": 5, "value": 5500.0}]

    def test_sold_but_still_settling_shares_net_against_the_position_book(self):
        holdings = [{"tradingSymbol": "BAJAJFINSV", "totalQty": 4, "lastTradedPrice": 1850.0}]
        positions = [{"tradingSymbol": "BAJAJFINSV", "netQty": -2}]
        om = _om(self._books(positions, holdings))
        assert om.audit_untracked_holdings()[0]["diff"] == 2

    def test_tracked_short_matches_a_short_position_and_pending_entries_are_ignored(self):
        om = _om(self._books([{"tradingSymbol": "AAA", "netQty": -3}], []))
        om._orders["S1"] = _rec("S1", "AAA", "SHORT", 3)
        om._orders["P1"] = _rec("P1", "BBB", "BUY", 4, fill_status="PENDING")
        assert om.audit_untracked_holdings() == []

    def test_tracked_but_not_held_is_reported_too(self):
        om = _om(self._books([], []))
        om._orders["G1"] = _rec("G1", "GAIL", "BUY", 26)
        assert om.audit_untracked_holdings()[0]["diff"] == -26

    def test_unreadable_books_and_paper_mode_return_none(self):
        b = MagicMock(); b.get_positions.return_value = {"status": "error"}
        assert _om(b).audit_untracked_holdings() is None
        assert _om(self._books([], []), paper=True).audit_untracked_holdings() is None
        assert _om(None).audit_untracked_holdings() is None

    def test_health_check_wraps_the_audit(self):
        from analysis.pipeline_health_monitor import check_untracked_holdings
        assert check_untracked_holdings(None)["status"] == "INFO"
        assert check_untracked_holdings(lambda: None)["status"] == "INFO"
        assert check_untracked_holdings(lambda: [])["status"] == "OK"
        r = check_untracked_holdings(lambda: [{"symbol": "SBIN", "broker_qty": 5, "tracked_qty": 0,
                                                "diff": 5, "value": 5500.0}])
        assert r["status"] == "WARN" and "SBIN" in r["detail"] and r["metrics"]["value"] == 5500.0


# ── exit price lookup for the 14:00 engine exit ──────────────────────────────

def test_latest_price_uses_the_batch_quote_path_with_a_suffixed_symbol():
    from selection_engine.live import latest_price
    fm = MagicMock()
    fm.get_multiple_quotes.return_value = {"SWIGGY.NS": MagicMock(ltp=183.4)}
    with patch("data_feeds.get_feed_manager", return_value=fm):
        assert latest_price("SWIGGY") == pytest.approx(183.4)
        assert latest_price("SWIGGY.NS") == pytest.approx(183.4)
    fm.get_multiple_quotes.assert_called_with(["SWIGGY.NS"])
    fm.get_multiple_quotes.return_value = {}
    with patch("data_feeds.get_feed_manager", return_value=fm):
        assert latest_price("SWIGGY") is None
    fm.get_multiple_quotes.side_effect = RuntimeError("feed down")
    with patch("data_feeds.get_feed_manager", return_value=fm):
        assert latest_price("SWIGGY") is None


# ── gate is log-only until forward evidence earns enforcement ────────────────

class TestGateDefault:
    def test_default_is_log_only(self, tmp_path):
        from selection_engine import scorecard, settings as S
        assert S.GATE_ENFORCE_DEFAULT is False
        assert scorecard.gate_enforced(tmp_path) is False

    def test_turns_itself_on_when_passed_names_beat_vetoed_names(self, tmp_path):
        import numpy as np, pandas as pd
        from selection_engine import scorecard
        from selection_engine.dataset import build_features
        from tests.test_selection_engine_001 import _panel
        fs = build_features(_panel())
        col = {s.replace(".NS", ""): s for s in fs.symbols}
        i = fs.n - 40
        d = fs.dates[i].date().isoformat()
        for k, sym in enumerate(list(col)[:120]):
            vetoed = k < 60
            nxt = float(fs.raw_close.iloc[i + 1][col[sym]])
            price = nxt / (0.95 if vetoed else 1.05)          # vetoed BUYs lose 5%, passed ones gain 5%
            scorecard._append_jsonl(tmp_path / "gate_log.jsonl",
                                    {"date": d, "symbol": sym, "direction": "BUY", "vetoed": vetoed, "price": price})
        state = scorecard.score_gate(fs, tmp_path)
        assert state["enforce"] is True and scorecard.gate_enforced(tmp_path) is True
