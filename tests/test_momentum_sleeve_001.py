"""DTA-MOMENTUM-SLEEVE-001: the live momentum sleeve (rule, lane, risk cap, carry budget, exit handling)."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from execution_engine import order_manager as omod
from execution_engine.order_manager import OrderManager, OrderRecord, _carry_days_for
from positional_research import momentum_sleeve as ms
from trade_monitoring import trade_monitor as tm_mod
from trade_monitoring.trade_monitor import TradeMonitor

NOW = datetime(2026, 12, 8, 10, 5)


def _ranks(tmp_path, as_of="2026-12-07", names=None):
    names = names or [
        {"symbol": "CUPID", "mom": 4.7, "close": 440.0, "adv_cr": 530.0},
        {"symbol": "SANSERA", "mom": 2.1, "close": 5100.0, "adv_cr": 100.0},     # 1 share > 110% of notional
        {"symbol": "AEROFLEX", "mom": 2.0, "close": 505.0, "adv_cr": 79.0},
        {"symbol": "RATNAVEER", "mom": 1.9, "close": 480.0, "adv_cr": 170.0},
        {"symbol": "WELCORP", "mom": 1.8, "close": 2335.0, "adv_cr": 190.0},
    ]
    (tmp_path / ms.RANKS_FILE).write_text(json.dumps({"as_of": as_of, "names": names}), encoding="utf-8")


def _om(*orders):
    return SimpleNamespace(get_open_orders=lambda: list(orders))


def _price(close_map):
    return lambda syms: {s: close_map[s] for s in syms if s in close_map}


@pytest.fixture(autouse=True)
def _no_shadow_writes(monkeypatch):
    import shadow_bench.bench as bench
    monkeypatch.setattr(bench, "log_shadow", lambda *a, **k: True)


# ── constants and sizing ─────────────────────────────────────────────────────

def test_constants_match_the_other_modules():
    assert tm_mod._MOMENTUM_STRATEGY == ms.STRATEGY_NAME == omod.MOMENTUM_STRATEGY_NAME
    assert _carry_days_for(ms.STRATEGY_NAME) == ms.HOLD_SESSIONS == 20


def test_momentum_carry_budget_does_not_change_other_momentum_strategies():
    assert _carry_days_for("Momentum_Retest") == 5
    assert _carry_days_for("Breakout_Volume") == 5
    assert _carry_days_for("Trend_Pullback") == 7


def test_quantity_floors_and_allows_one_share_only_a_little_above_the_notional():
    assert ms.target_quantity(440.0) == 10
    assert ms.target_quantity(4500.0) == 1
    assert ms.target_quantity(4900.0) == 1          # within 10% of the notional
    assert ms.target_quantity(5100.0) == 0          # not affordable at this capital
    assert ms.target_quantity(0) == 0


def test_signal_is_a_delivery_buy_with_a_wide_disaster_stop_and_no_real_target():
    sig = ms.build_signal({"symbol": "CUPID", "mom": 4.7, "adv_cr": 530.0, "close": 440.0}, 440.0)
    assert sig.positional_sleeve and not sig.selection_engine and not sig.intraday_only
    assert sig.direction.value == "BUY" and sig.strategy_name == ms.STRATEGY_NAME
    assert sig.stop_loss == pytest.approx(440.0 * 0.88, abs=0.01)
    assert sig.target_price == pytest.approx(440.0 * 1.6, abs=0.01)
    assert sig.quantity == 10 and sig.risk_reward_ratio >= 2.0
    assert sig.confidence >= 6.5


# ── bridge: window, once a day, affordability, lanes ────────────────────────

def test_only_inside_the_entry_window_and_only_once_a_day(tmp_path):
    _ranks(tmp_path)
    px = _price({"CUPID": 441.0, "AEROFLEX": 506.0, "RATNAVEER": 481.0})
    assert ms.run_momentum_sleeve_bridge(_om(), datetime(2026, 12, 8, 9, 30), tmp_path, px) == []
    assert ms.run_momentum_sleeve_bridge(_om(), datetime(2026, 12, 8, 12, 0), tmp_path, px) == []
    first = ms.run_momentum_sleeve_bridge(_om(), NOW, tmp_path, px)
    assert [s.symbol for s in first] == ["CUPID", "AEROFLEX"]       # SANSERA skipped: unaffordable
    assert ms.run_momentum_sleeve_bridge(_om(), NOW + timedelta(minutes=30), tmp_path, px) == []
    # a new day runs again
    assert ms.run_momentum_sleeve_bridge(_om(), NOW + timedelta(days=1), tmp_path, px) != []


def test_fills_only_free_slots_and_never_buys_a_name_already_held(tmp_path):
    _ranks(tmp_path)
    held = SimpleNamespace(symbol="CUPID", strategy=ms.STRATEGY_NAME)
    other = SimpleNamespace(symbol="AEROFLEX", strategy="KDA_AUTHORITY")        # held by another lane
    px = _price({"CUPID": 441.0, "AEROFLEX": 506.0, "RATNAVEER": 481.0, "WELCORP": 2340.0})
    sigs = ms.run_momentum_sleeve_bridge(_om(held, other), NOW, tmp_path, px)
    assert [s.symbol for s in sigs] == ["RATNAVEER"]                           # one free slot, top free affordable name


def test_full_sleeve_makes_no_signal(tmp_path):
    _ranks(tmp_path)
    a = SimpleNamespace(symbol="X1", strategy=ms.STRATEGY_NAME)
    b = SimpleNamespace(symbol="X2", strategy=ms.STRATEGY_NAME)
    assert ms.run_momentum_sleeve_bridge(_om(a, b), NOW, tmp_path, _price({})) == []


def test_a_name_that_gapped_far_from_the_prior_close_is_skipped_for_the_next_rank(tmp_path):
    _ranks(tmp_path)
    px = _price({"CUPID": 440.0 * 1.12, "AEROFLEX": 506.0, "RATNAVEER": 481.0, "WELCORP": 2340.0})
    sigs = ms.run_momentum_sleeve_bridge(_om(), NOW, tmp_path, px)
    assert [s.symbol for s in sigs] == ["AEROFLEX", "RATNAVEER"]


def test_stale_or_missing_ranks_make_no_signal(tmp_path):
    assert ms.run_momentum_sleeve_bridge(_om(), NOW, tmp_path, _price({})) == []
    _ranks(tmp_path, as_of="2026-11-20")
    assert ms.load_ranks(tmp_path, date(2026, 12, 8)) is None
    assert ms.run_momentum_sleeve_bridge(_om(), NOW, tmp_path, _price({"CUPID": 441.0})) == []


def test_disabled_switch_and_failures_never_raise(tmp_path, monkeypatch):
    _ranks(tmp_path)
    monkeypatch.setenv("ENABLE_MOMENTUM_SLEEVE", "false")
    assert ms.run_momentum_sleeve_bridge(_om(), NOW, tmp_path, _price({"CUPID": 441.0})) == []
    monkeypatch.setenv("ENABLE_MOMENTUM_SLEEVE", "true")

    def boom(_):
        raise RuntimeError("feed down")
    assert ms.run_momentum_sleeve_bridge(_om(), NOW, tmp_path, boom) == []


def test_a_total_price_failure_is_retried_the_same_day(tmp_path):
    _ranks(tmp_path)
    assert ms.run_momentum_sleeve_bridge(_om(), NOW, tmp_path, _price({})) == []
    again = ms.run_momentum_sleeve_bridge(_om(), NOW + timedelta(minutes=10), tmp_path, _price({"CUPID": 441.0, "AEROFLEX": 506.0}))
    assert [s.symbol for s in again] == ["CUPID", "AEROFLEX"]


# ── order manager: own risk lane, restore window ────────────────────────────

def _rec(oid, strategy, qty=10, entry=100.0, stop=88.0):
    return OrderRecord(order_id=oid, symbol=oid, direction="BUY", quantity=qty, entry_price=entry, stop_loss=stop,
                       target=160.0, strategy=strategy, status="open", fill_status="FILLED", placed_at=datetime.now())


def test_open_risk_is_split_between_the_sleeve_and_everything_else():
    om = OrderManager.__new__(OrderManager)
    om._orders = {r.order_id: r for r in (_rec("M1", ms.STRATEGY_NAME), _rec("K1", "KDA_AUTHORITY", stop=97.0))}
    assert om._open_risk_inr() == 120.0 + 30.0
    assert om._open_risk_inr(momentum=True) == 120.0
    assert om._open_risk_inr(momentum=False) == 30.0


def test_two_sleeve_names_fit_the_sleeve_cap_but_would_not_fit_the_shared_cap_alongside_the_engine():
    two = 2 * 4500 * 0.12
    assert two <= omod.MOMENTUM_MAX_OPEN_RISK_INR
    assert two + 1250 > omod.MAX_TOTAL_OPEN_RISK_INR      # five engine shorts at their stops: why it needs its own cap


def test_risk_guard_uses_the_lane_cap_for_sleeve_signals():
    src = Path("execution_engine/order_manager.py").read_text(encoding="utf-8")
    block = src[src.index("DTA-PLAN-GUARDRAILS-001: minimum position size"):]
    block = block[:block.index("_trade_type = getattr(decision")]
    assert "MOMENTUM_MAX_OPEN_RISK_INR if _is_mom else MAX_TOTAL_OPEN_RISK_INR" in block
    assert "_open_risk_inr(momentum=_is_mom)" in block


def _journal(tmp_path, monkeypatch, rows):
    path = tmp_path / "live_orders.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    monkeypatch.setattr(omod, "LIVE_ORDER_LOG", str(path))
    monkeypatch.setattr(omod, "PAPER_TRADE_LOG", str(tmp_path / "none.csv"))
    om = OrderManager.__new__(OrderManager)
    om._paper_mode = False
    om._orders = {}
    om._restore_stats = {}
    om._portfolio = SimpleNamespace(positions={})
    return om


def _open_row(oid, strategy, days_ago):
    ts = (datetime.now() - timedelta(days=days_ago)).isoformat()
    return {"event": "OPEN", "order_id": oid, "symbol": oid, "direction": "BUY", "quantity": 5, "entry_price": 100.0,
            "stop_loss": 88.0, "target_price": 160.0, "strategy": strategy, "fill_status": "FILLED",
            "actual_fill_price": 100.0, "timestamp": ts}


def test_a_four_week_old_momentum_position_is_still_restored_after_a_restart(tmp_path, monkeypatch):
    om = _journal(tmp_path, monkeypatch, [_open_row("MOM1", ms.STRATEGY_NAME, 28), _open_row("OLD1", "KDA_AUTHORITY", 28)])
    om._restore_from_live_journal()
    assert "MOM1" in om._orders and "OLD1" not in om._orders        # other strategies keep the 14-day window


def test_a_momentum_position_closed_long_ago_is_not_restored(tmp_path, monkeypatch):
    close = dict(_open_row("MOM1", ms.STRATEGY_NAME, 20), event="CLOSE", reason="SESSION_EXPIRED", pnl=10.0)
    om = _journal(tmp_path, monkeypatch, [_open_row("MOM1", ms.STRATEGY_NAME, 28), close])
    om._restore_from_live_journal()
    assert "MOM1" not in om._orders


# ── trade monitor: plain hold with a disaster stop ──────────────────────────

def _order(strategy, entry=100.0, stop=88.0, target=160.0):
    return OrderRecord(order_id="O1", symbol="T", direction="BUY", quantity=10, entry_price=entry, stop_loss=stop,
                       target=target, strategy=strategy)


def test_momentum_position_gets_no_breakeven_or_trailing_move_and_exits_only_on_stop_or_target():
    tm = TradeMonitor()
    o = _order(ms.STRATEGY_NAME)
    assert tm._evaluate(o, 115.0) is None and o.stop_loss == 88.0          # +1.25R: a normal position would move to breakeven
    assert tm._evaluate(o, 130.0) is None and o.stop_loss == 88.0          # +2.5R: a normal position would trail
    assert tm._evaluate(o, 87.9) == "close_sl"
    assert tm._evaluate(o, 160.5) == "close_target"


def test_other_strategies_keep_breakeven_and_trailing():
    tm = TradeMonitor()
    o = _order("KDA_AUTHORITY")
    tm._evaluate(o, 115.0)
    assert o.stop_loss == 100.0                                            # breakeven armed at +1R


def test_momentum_position_is_exempt_from_early_loss_and_time_stale_exits():
    import inspect
    assert "_MOMENTUM_STRATEGY" in inspect.getsource(TradeMonitor._adaptive_check)


# ── downstream gates know the sleeve ────────────────────────────────────────

def test_sleeve_signals_skip_the_synthetic_backtest_and_stability_gates_and_are_sized_by_notional():
    from strategy_lab.strategy_generator_ai import STRATEGY_PARAMS
    from risk_control.capital_risk_engine import _STRATEGY_SHARE
    assert ms.STRATEGY_NAME in STRATEGY_PARAMS and ms.STRATEGY_NAME in _STRATEGY_SHARE
    for path in ("strategy_lab/backtesting_ai.py", "market_simulation/strategy_resilience_ai.py"):
        assert "positional_sleeve" in Path(path).read_text(encoding="utf-8")


def test_stress_test_judges_the_sleeve_by_account_loss_not_position_loss():
    from risk_control.stress_test_ai import StressTestAI
    sig = ms.build_signal({"symbol": "CUPID", "mom": 4.7, "adv_cr": 530.0, "close": 440.0}, 440.0)
    snap = SimpleNamespace()
    assert StressTestAI().validate([sig], snap) == [sig]                  # 16% position stress loss, 1.5% of the account
    sig.quantity = 40                                                     # 4x the notional: now costs the account over 2%
    assert StressTestAI().validate([sig], snap) == []
    plain = ms.build_signal({"symbol": "CUPID", "mom": 4.7, "adv_cr": 530.0, "close": 440.0}, 440.0)
    plain.positional_sleeve = False                                       # same 12% stop on a normal signal still fails
    assert StressTestAI().validate([plain], snap) == []


def test_orchestrator_adds_a_separate_sleeve_lane():
    src = Path("orchestrator/master_orchestrator.py").read_text(encoding="utf-8")
    assert "run_momentum_sleeve_bridge(self.order_manager)" in src
    assert "_mom_cfg.MAX_NAMES" in src and "positional_sleeve" in src
    # the sleeve joins after the shadow-bench routing and before the capital risk engine
    assert src.index("run_momentum_sleeve_bridge(self.order_manager)") > src.index("DTA-PLAN-SHADOW-001")
    assert src.index("run_momentum_sleeve_bridge(self.order_manager)") < src.index("cre_momentum_signals =")
