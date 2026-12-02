from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from learning_system import exit_analytics as XA


def _rec(direction="BUY", fill=100.0, stop=95.0, qty=10, high=0.0, low=0.0, signal_entry=0.0, placed_minutes_ago=240):
    return SimpleNamespace(order_id="O1", opportunity_id="", symbol="AAA", strategy="KDA_AUTHORITY", direction=direction,
                           entry_price=fill, actual_fill_price=fill, stop_loss=stop, initial_stop_loss=stop, target=110.0,
                           quantity=qty, signal_regime="range_market", confidence_score=7.0, mfe_price=high, mae_price=low,
                           signal_entry_price=signal_entry, placed_at=datetime.now() - timedelta(minutes=placed_minutes_ago))


@pytest.fixture(autouse=True)
def _tmp_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(XA, "_ANALYTICS_DIR", tmp_path)
    return tmp_path


def _row(tmp_path):
    f = next(tmp_path.glob("exit_analytics_*.jsonl"))
    return json.loads(f.read_text().splitlines()[-1])


class TestHoldingTime:
    def test_holding_minutes_use_local_time_not_utc(self, tmp_path):
        XA.record_exit(_rec(placed_minutes_ago=240), exit_price=99.0, pnl=-10.0, reason="EARLY_LOSS")
        assert 238 <= _row(tmp_path)["holding_mins"] <= 242       # was about -90 before the fix (UTC vs IST)


class TestExitClasses:
    @pytest.mark.parametrize("reason,expected", [("LATE_CAP_SWAP", "REPLACEMENT"), ("SELECTION_ENGINE_TIME_EXIT", "TIME_EXIT"),
                                                 ("EARLY_LOSS", "EARLY_LOSS"), ("SESSION_EXPIRED", "SESSION_EXPIRED")])
    def test_swap_and_time_exits_are_classified(self, reason, expected):
        assert XA._classify_exit(reason, -1.0, 100.0, 110.0, "BUY") == expected


class TestLossCause:
    def test_never_went_green(self, tmp_path):
        XA.record_exit(_rec(high=100.5, low=96.0), exit_price=96.0, pnl=-45.0, reason="EARLY_LOSS")
        r = _row(tmp_path)
        assert r["loss_cause"] == "NEVER_WENT_GREEN" and r["best_excursion_r"] == 0.1 and r["worst_excursion_r"] == 0.8

    def test_gave_back_gain(self, tmp_path):
        XA.record_exit(_rec(high=104.5, low=97.0), exit_price=97.0, pnl=-35.0, reason="EARLY_LOSS")
        assert _row(tmp_path)["loss_cause"] == "GAVE_BACK_GAIN"

    def test_chopped_between_the_extremes(self, tmp_path):
        XA.record_exit(_rec(high=102.0, low=97.0), exit_price=97.5, pnl=-25.0, reason="EARLY_LOSS")
        assert _row(tmp_path)["loss_cause"] == "CHOPPED"

    def test_cost_only_when_the_price_move_was_not_a_loss(self, tmp_path):
        XA.record_exit(_rec(high=101.0, low=99.5), exit_price=100.5, pnl=-4.0, reason="SESSION_EXPIRED")   # gross +5
        r = _row(tmp_path)
        assert r["loss_cause"] == "COST_ONLY" and r["gross_pnl"] == 5.0

    def test_entry_slippage_beats_other_causes(self, tmp_path):
        XA.record_exit(_rec(fill=101.6, stop=96.6, high=101.8, low=99.0, signal_entry=100.0), exit_price=99.0, pnl=-26.0, reason="EARLY_LOSS")
        assert _row(tmp_path)["loss_cause"] == "ENTRY_SLIPPAGE"     # filled 0.32R above the signal price

    def test_swapped_out_is_not_blamed_on_the_trade(self, tmp_path):
        XA.record_exit(_rec(high=101.0, low=98.0), exit_price=98.0, pnl=-20.0, reason="LATE_CAP_SWAP")
        assert _row(tmp_path)["loss_cause"] == "SWAPPED_OUT"

    def test_untracked_path_is_reported_as_such_and_winners_have_no_cause(self, tmp_path):
        XA.record_exit(_rec(), exit_price=97.0, pnl=-30.0, reason="EARLY_LOSS")
        assert _row(tmp_path)["loss_cause"] == "NO_EXCURSION_DATA"
        XA.record_exit(_rec(high=106.0, low=99.0), exit_price=105.0, pnl=50.0, reason="TARGET_HIT")
        assert _row(tmp_path)["loss_cause"] is None

    def test_short_excursions_are_direction_aware(self, tmp_path):
        XA.record_exit(_rec(direction="SELL", fill=100.0, stop=105.0, high=101.0, low=95.0), exit_price=103.0, pnl=-30.0, reason="EARLY_LOSS")
        r = _row(tmp_path)
        assert r["best_excursion_r"] == 1.0 and r["worst_excursion_r"] == 0.2 and r["loss_cause"] == "GAVE_BACK_GAIN"


class TestSummary:
    def test_counts_causes_overall_and_per_strategy(self, tmp_path):
        XA.record_exit(_rec(high=100.5, low=96.0), exit_price=96.0, pnl=-45.0, reason="EARLY_LOSS")
        XA.record_exit(_rec(high=100.5, low=96.0), exit_price=96.0, pnl=-45.0, reason="EARLY_LOSS")
        XA.record_exit(_rec(high=106.0, low=99.0), exit_price=105.0, pnl=50.0, reason="TARGET_HIT")
        s = XA.summarize_loss_causes(14, tmp_path)
        assert s["trades"] == 3 and s["losers"] == 2 and s["by_cause"] == {"NEVER_WENT_GREEN": 2}
        assert s["by_strategy"]["KDA_AUTHORITY"] == {"NEVER_WENT_GREEN": 2}

    def test_never_raises_on_missing_directory(self, tmp_path):
        assert XA.summarize_loss_causes(14, tmp_path / "nope")["losers"] == 0
