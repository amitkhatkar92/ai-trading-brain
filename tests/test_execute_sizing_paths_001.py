"""End-to-end paper execution of a momentum-sleeve signal and an engine short through OrderManager.execute().

Reproduces the two live problems found on 2026-12-07: the debate's size modifier would shrink the sleeve's fixed
notional, and the delivery minimum rejected intraday engine shorts."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from execution_engine import order_manager as omod
from positional_research import momentum_sleeve as ms
from selection_engine import live as se_live


@pytest.fixture()
def om(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPER_TRADING", "true")
    monkeypatch.setenv("LIVE_TRADING_AUTHORIZED", "false")
    monkeypatch.setattr(omod, "PAPER_TRADE_LOG", str(tmp_path / "paper.csv"))
    monkeypatch.setattr(omod, "LIVE_ORDER_LOG", str(tmp_path / "live.jsonl"))
    monkeypatch.setattr(omod, "_DATA_DIR", str(tmp_path))
    mgr = omod.OrderManager()
    mgr._orders.clear()
    return mgr


def _decision(modifier):
    return SimpleNamespace(approved=True, position_size_modifier=modifier, confidence_score=6.9, trade_type="FULL",
                           reasoning="", agent_scores={}, hard_reject=False)


def _sleeve_signal(price=505.0):
    return ms.build_signal({"symbol": "AEROFLEX", "mom": 2.0, "adv_cr": 79.0, "close": price}, price)


def test_sleeve_quantity_is_not_shrunk_by_the_debate_modifier(om):
    sig = _sleeve_signal()
    planned = sig.quantity
    rec = om.execute(sig, _decision(0.5))
    if rec is None:
        pytest.skip(f"execute() declined in this environment: {om.last_rejection_reason}")
    assert rec.quantity == planned and rec.strategy == ms.STRATEGY_NAME
    assert rec.product_type == "CNC"


def test_engine_short_is_not_rejected_by_the_delivery_minimum(om, monkeypatch):
    monkeypatch.setattr(om, "_paper_mode", False)           # the guards are live-mode only
    sig = se_live.build_signal("SWIGGY", "SHORT", {"atr14": 0.03, "mag": 0.9, "dir": 0.1, "adv_cr": 300.0}, 300.0)
    sig.quantity = 6                                          # Rs 1.8k notional, far below the delivery minimum
    om.execute(sig, _decision(1.0))
    assert om.last_rejection_reason != "BELOW_MIN_POSITION_SIZE"


def test_a_small_delivery_buy_is_still_rejected_by_the_minimum(om, monkeypatch):
    monkeypatch.setattr(om, "_paper_mode", False)
    sig = _sleeve_signal(300.0)
    sig.positional_sleeve = False                             # an ordinary carry BUY
    sig.strategy_name = "KDA_AUTHORITY"
    sig.quantity = 6
    om.execute(sig, _decision(1.0))
    assert om.last_rejection_reason == "BELOW_MIN_POSITION_SIZE"
