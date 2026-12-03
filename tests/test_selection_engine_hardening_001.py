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
        assert out == [{"symbol": "SBIN", "broker_qty": 5, "tracked_qty": 0, "diff": 5, "value": 5500.0,
                        "avg_price": 1100.0}]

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

class TestOrphanAdoption:
    T0 = datetime(2026, 11, 30, 10, 0)

    def _live(self, tmp_path, holdings, positions=()):
        b = MagicMock()
        b.get_positions.return_value = {"status": "success", "data": list(positions)}
        b.get_portfolio.return_value = {"status": "success", "data": list(holdings)}
        om = _om(b)
        om._ORPHAN_STATE_PATH = str(tmp_path / "orphans.json")
        return om

    SBIN = {"tradingSymbol": "SBIN", "totalQty": 5, "lastTradedPrice": 1125.0, "avgCostPrice": 1106.0}

    def test_adopts_only_after_the_same_gap_persists(self, tmp_path):
        om = self._live(tmp_path, [self.SBIN])
        assert om.adopt_untracked_holdings(self.T0) == []                       # first sighting
        assert om.adopt_untracked_holdings(self.T0 + timedelta(minutes=20)) == []   # not confirmed yet
        assert om.adopt_untracked_holdings(self.T0 + timedelta(minutes=61)) == ["SBIN"]
        rec = next(iter(om._orders.values()))
        assert (rec.symbol, rec.quantity, rec.strategy, rec.product_type) == ("SBIN", 5, "ORPHAN_ADOPTED", "CNC")
        assert rec.entry_price == 1106.0 and rec.stop_loss == pytest.approx(1106.0 * 0.97, abs=0.01)
        assert rec.fill_status == "FILLED" and rec.order_type == "MARKET" and rec.status == "open"
        _, kwargs = om._append_live_journal.call_args
        assert kwargs["extra"]["adopted"] is True and "original_placed_at" in kwargs["extra"]

    def test_adopted_carry_is_already_past_its_budget_so_expiry_exits_it(self, tmp_path):
        om = self._live(tmp_path, [self.SBIN])
        om.adopt_untracked_holdings(self.T0)
        om.adopt_untracked_holdings(self.T0 + timedelta(minutes=61))
        rec = next(iter(om._orders.values()))
        age = omod._trading_days_elapsed(rec.placed_at, self.T0 + timedelta(minutes=61))
        assert age >= omod._carry_days_for(rec.strategy)
        # Past 2x its budget, so expiry no longer defers waiting for a validated price.
        assert age >= 2 * omod._carry_days_for(rec.strategy)

    def test_adopted_position_is_registered_with_the_trade_monitor(self, tmp_path):
        om = self._live(tmp_path, [self.SBIN])
        om._trade_monitor = MagicMock()
        om.adopt_untracked_holdings(self.T0)
        om.adopt_untracked_holdings(self.T0 + timedelta(minutes=61))
        om._trade_monitor.register.assert_called_once()
        assert om._trade_monitor.register.call_args[0][0].symbol == "SBIN"

    def test_a_changed_gap_restarts_the_confirmation(self, tmp_path):
        om = self._live(tmp_path, [dict(self.SBIN)])
        om.adopt_untracked_holdings(self.T0)
        om._broker.get_portfolio.return_value = {"status": "success", "data": [dict(self.SBIN, totalQty=6)]}
        assert om.adopt_untracked_holdings(self.T0 + timedelta(minutes=61)) == []   # qty changed: new first sighting
        assert om.adopt_untracked_holdings(self.T0 + timedelta(minutes=125)) == ["SBIN"]

    def test_audits_are_throttled(self, tmp_path):
        om = self._live(tmp_path, [self.SBIN])
        om.adopt_untracked_holdings(self.T0)
        om._broker.get_portfolio.reset_mock()
        om.adopt_untracked_holdings(self.T0 + timedelta(minutes=5))
        om._broker.get_portfolio.assert_not_called()

    def test_shorts_missing_positions_excluded_and_unsettled_symbols_are_never_adopted(self, tmp_path):
        om = self._live(tmp_path, [self.SBIN, {"tradingSymbol": "ITC", "totalQty": 4, "lastTradedPrice": 300,
                                                "avgCostPrice": 290}],
                        positions=[{"tradingSymbol": "XYZ", "netQty": -3}])
        om._orders["P"] = _rec("P", "ITC", "BUY", 4, fill_status="PENDING")     # entry still unfilled
        om._orders["G"] = _rec("G", "GAIL", "BUY", 26)                           # tracked but not held
        with patch("config.ORPHAN_ADOPTION_EXCLUDE", ("SBIN",)):
            om.adopt_untracked_holdings(self.T0)
            assert om.adopt_untracked_holdings(self.T0 + timedelta(minutes=61)) == []
        assert not [o for o in om._orders if o.startswith("ADOPT-")]

    def test_switch_paper_mode_and_failures_do_nothing(self, tmp_path):
        om = self._live(tmp_path, [self.SBIN])
        with patch("config.ENABLE_ORPHAN_ADOPTION", False):
            assert om.adopt_untracked_holdings(self.T0 + timedelta(hours=2)) == []
        assert _om(om._broker, paper=True).adopt_untracked_holdings(self.T0) == []
        om2 = self._live(tmp_path, [self.SBIN])
        om2._broker.get_positions.side_effect = RuntimeError("down")
        assert om2.adopt_untracked_holdings(self.T0) == []

    def test_restore_keeps_the_adopted_age_and_a_14_day_window(self, tmp_path):
        import json as _json
        now = datetime.now()
        rows = [
            {"event": "OPEN", "timestamp": now.isoformat(), "order_id": "ADOPT-SBIN-1", "symbol": "SBIN",
             "direction": "BUY", "quantity": 5, "entry_price": 1106.0, "stop_loss": 1070.0, "target_price": 1170.0,
             "strategy": "ORPHAN_ADOPTED", "fill_status": "FILLED", "actual_fill_price": 1106.0,
             "product_type": "CNC", "original_placed_at": (now - timedelta(days=10)).isoformat()},
            {"event": "OPEN", "timestamp": (now - timedelta(days=9)).isoformat(), "order_id": "OLD9", "symbol": "ITC",
             "direction": "BUY", "quantity": 1, "entry_price": 300.0, "stop_loss": 290.0, "target_price": 320.0,
             "strategy": "KDA_AUTHORITY", "fill_status": "FILLED", "actual_fill_price": 300.0, "product_type": "CNC"},
            {"event": "OPEN", "timestamp": (now - timedelta(days=20)).isoformat(), "order_id": "OLD20", "symbol": "GAIL",
             "direction": "BUY", "quantity": 1, "entry_price": 170.0, "stop_loss": 160.0, "target_price": 180.0,
             "strategy": "KDA_AUTHORITY", "fill_status": "FILLED", "actual_fill_price": 170.0, "product_type": "CNC"},
        ]
        path = tmp_path / "live_orders.jsonl"
        path.write_text("\n".join(_json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        om = _om(MagicMock())
        om._restore_stats = {"restored_today": 0}
        with patch.object(omod, "LIVE_ORDER_LOG", str(path)), patch.object(omod, "PAPER_TRADE_LOG", str(tmp_path / "x.csv")):
            om._restore_from_live_journal()
        assert set(om._orders) == {"ADOPT-SBIN-1", "OLD9"}                      # 9-day carry kept, 20-day dropped
        assert (now - om._orders["ADOPT-SBIN-1"].placed_at).days >= 9           # adopted age survives a restart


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


# ── stop cancellation must finish before the exit order ─────────────────────

class TestCancelStopWaitsForRelease:
    def test_waits_until_the_stop_is_really_gone(self):
        b = MagicMock()
        # alive check, then two "still cancelling" polls, then released
        b.get_order_status.side_effect = [{"status": "TRIGGER_PENDING"}, {"status": "TRIGGER_PENDING"},
                                          {"status": "TRIGGER_PENDING"}, {"status": "CANCELLED"}]
        om = _om(b)
        rec = _rec(direction="BUY", sl_order_id="SL1", sl_placed_date=datetime.now().date().isoformat())
        with patch.object(omod.time, "sleep") as slept:
            om._cancel_broker_sl(rec)
        b.cancel_order.assert_called_once_with("SL1")
        assert b.get_order_status.call_count == 4 and slept.call_count == 2
        assert rec.sl_order_id == ""

    def test_wait_is_bounded_when_the_stop_never_clears(self):
        b = MagicMock()
        b.get_order_status.return_value = {"status": "TRIGGER_PENDING"}
        om = _om(b)
        rec = _rec(direction="BUY", sl_order_id="SL1", sl_placed_date=datetime.now().date().isoformat())
        with patch.object(omod.time, "sleep") as slept:
            om._cancel_broker_sl(rec)
        assert slept.call_count == 4 and rec.sl_order_id == ""


# ── engine signals are sized on the engine's own risk, not 0.25% x 0.6 ─────

class TestPortfolioAllocationEngineSizing:
    def _sig(self, engine):
        from models.trade_signal import TradeSignal, SignalDirection, SignalType
        from tests.test_selection_engine_001 import _panel  # noqa: F401  (ensures package import path)
        s = TradeSignal(symbol="APLAPOLLO", signal_type=SignalType.EQUITY, direction=SignalDirection.SHORT,
                        entry_price=1600.0, stop_loss=1680.55, target_price=1422.0, quantity=0,
                        confidence=7.2, strategy_name="Selection_Engine")
        s.selection_engine = engine
        return s

    def _size(self, sig):
        from risk_control.portfolio_allocation_ai import PortfolioAllocationAI
        pa = PortfolioAllocationAI.__new__(PortfolioAllocationAI)
        snap = MagicMock()
        with patch.object(PortfolioAllocationAI, "_bucket_capital", return_value=7500.0), \
             patch("risk_control.portfolio_allocation_ai.TOTAL_CAPITAL", 27000.0):
            return pa._size(sig, snap, None)

    def test_wide_stop_engine_signal_is_no_longer_sized_to_zero(self):
        out = self._size(self._sig(True))
        assert out is not None and out.quantity >= 1

    def test_non_engine_signal_keeps_the_generic_sizing(self):
        assert self._size(self._sig(False)) is None   # 0.25% x 0.6 of 27k against an 80 stop is 0 shares



class TestGateNeedsEvidenceFlag:
    """DTA-GATE-EVIDENCE-001: a persisted enforce=true without the evidence flag must never veto."""

    def test_legacy_enforcing_state_does_not_enforce(self, tmp_path):
        import json
        from selection_engine import scorecard
        (tmp_path / "gate_state.json").write_text(json.dumps({"enforce": True, "vetoed_n": 16, "passed_n": 90}))
        assert scorecard.gate_enforced(tmp_path) is False

    def test_evidence_confirmed_state_enforces(self, tmp_path):
        import json
        from selection_engine import scorecard
        (tmp_path / "gate_state.json").write_text(json.dumps({"enforce": True, "evidence_confirmed": True}))
        assert scorecard.gate_enforced(tmp_path) is True

    def test_scoring_clears_a_legacy_enforce_flag(self, tmp_path):
        import json
        from selection_engine import scorecard
        from selection_engine.dataset import build_features
        from tests.test_selection_engine_001 import _panel
        (tmp_path / "gate_state.json").write_text(json.dumps({"enforce": True}))
        state = scorecard.score_gate(build_features(_panel()), tmp_path)
        assert state["enforce"] is False and state["evidence_confirmed"] is False
        assert scorecard.gate_enforced(tmp_path) is False


# DTA-RISK-040-001: these tests exercise cap/selection logic with fixtures sized for the former 0.25%
# per-trade risk; pin it so they keep testing that logic rather than the live risk setting.
import importlib as _il
import pytest as _pt


@_pt.fixture(autouse=True)
def _pin_legacy_risk_pct(monkeypatch):
    for _m in ("risk_control.capital_risk_engine", "risk_control.portfolio_allocation_ai", "risk_control.risk_manager_ai"):
        monkeypatch.setattr(_il.import_module(_m), "MAX_RISK_PER_TRADE_PCT", 0.0025, raising=False)
