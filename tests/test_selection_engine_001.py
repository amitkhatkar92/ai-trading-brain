"""DTA-SELECTION-ENGINE-001: walk-forward models, 20/20 + 5/5 ranks, evidence-driven allocation,
scanner gate, live bridge, and the downstream changes that let engine signals reach execution."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault("PAPER_TRADING", "true")

from selection_engine import settings as S
from selection_engine import live, models, ranking, scorecard
from selection_engine.dataset import build_features
from selection_engine.engine import status

N_DAYS, N_SYM = 470, 180


def _panel(seed: int = 7, n_days: int = N_DAYS, n_sym: int = N_SYM, shock=None):
    """Random-walk prices with per-name volatility and mild next-day mean reversion."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end="2026-06-30", periods=n_days)
    syms = [f"S{i:03d}.NS" for i in range(n_sym)]
    vol = rng.uniform(0.008, 0.04, n_sym)
    z = rng.standard_normal((n_days, n_sym))
    ret = np.zeros((n_days, n_sym))
    ret[1:] = vol * (z[1:] - 0.15 * z[:-1])
    close = 100.0 * np.exp(np.cumsum(ret, axis=0))
    if shock:
        day, sym_i, factor = shock
        close[day:, sym_i] *= factor
    prev = np.vstack([close[:1], close[:-1]])
    open_ = prev * (1 + vol * 0.3 * rng.standard_normal((n_days, n_sym)))
    spread = vol * 0.5 * np.abs(rng.standard_normal((n_days, n_sym)))
    high = np.maximum(open_, close) * (1 + spread)
    low = np.minimum(open_, close) * (1 - spread)
    volume = 2e7 * (1 + 0.1 * rng.standard_normal((n_days, n_sym)))
    mk = lambda a: pd.DataFrame(a, index=dates, columns=syms)
    return {"open": mk(open_), "high": mk(high), "low": mk(low), "close": mk(close), "volume": mk(volume)}


@pytest.fixture(scope="module")
def fs():
    return build_features(_panel())


@pytest.fixture()
def data_dir(tmp_path):
    return tmp_path / "se"


# ── dataset ──────────────────────────────────────────────────────────────────

class TestDataset:
    def test_features_use_no_future_data(self, fs):
        panel = _panel()
        for k in ("open", "high", "low", "close"):
            panel[k].iloc[-5:] *= 1.37               # rewrite the last five days
        altered = build_features(panel)
        j = fs.n - 12
        for name in ("r5", "atr14", "pos20", "seas"):
            np.testing.assert_allclose(fs.F[name].iloc[j].values, altered.F[name].iloc[j].values, equal_nan=True)

    def test_corporate_action_step_is_not_a_return(self):
        shocked = build_features(_panel(shock=(300, 5, 0.5)))   # a 50% one-day drop in S005
        col = shocked.symbols[5]
        assert bool(shocked.ok.iloc[300][col]) is False          # the step day itself
        assert np.isnan(shocked.T["mag"].iloc[299][col])         # and the day before: its target is the step
        assert not np.isnan(shocked.T["mag"].iloc[299][shocked.symbols[6]])

    def test_illiquid_names_are_not_tradeable(self):
        panel = _panel()
        panel["volume"].iloc[:, 0] = 1.0
        thin = build_features(panel)
        assert not thin.ok.iloc[-1][thin.symbols[0]]


# ── models and registry ──────────────────────────────────────────────────────

class TestModels:
    def test_gate_rules(self):
        assert models.passes_gate("mag", {"ic": 0.25, "baseline_atr_ic": 0.26})
        assert not models.passes_gate("mag", {"ic": 0.05, "baseline_atr_ic": None})
        assert not models.passes_gate("mag", {"ic": 0.12, "baseline_atr_ic": 0.30})   # worse than 0.9 x ATR
        assert models.passes_gate("dir", {"ic": 0.01})
        assert not models.passes_gate("dir", {"ic": -0.01})

    def test_refit_promotes_size_model_and_persists(self, fs, data_dir):
        out = models.refit_models(fs, data_dir, force=True)
        assert out["mag"]["action"] == "promoted"
        assert out["mag"]["report"]["ic"] > 0.2
        assert models.active_model("mag", data_dir) is not None
        again = models.refit_models(fs, data_dir)                    # fresh: nothing to do
        assert again["mag"] == {"action": "kept", "reason": "fresh"}

    def test_failed_refit_keeps_previous_model(self, fs, data_dir):
        models.refit_models(fs, data_dir, force=True)
        before = models.active_model("mag", data_dir)
        with patch.object(models, "holdout_report", return_value={"kind": "mag", "ic": 0.0, "baseline_atr_ic": 0.3,
                                                                   "holdout_days": 60, "ic_t": 0.0}):
            out = models.refit_models(fs, data_dir, force=True)
        assert out["mag"]["action"] == "rejected"
        assert models.active_model("mag", data_dir).trained_through == before.trained_through

    def test_predictions_are_nan_for_untradeable_rows(self, fs, data_dir):
        models.refit_models(fs, data_dir, force=True)
        pred = models.predict(models.active_model("mag", data_dir), fs, fs.n - 1)
        assert np.isnan(pred[~fs.ok.iloc[-1].values]).all() if (~fs.ok.iloc[-1].values).any() else True
        assert not np.isnan(pred[fs.ok.iloc[-1].values]).any()


# ── ranks, pool and selection ────────────────────────────────────────────────

class TestRanking:
    def test_pool_and_final_structure(self, fs, data_dir):
        r = ranking.build_ranks(fs, data_dir=data_dir)
        assert len(r["pool_up"]) == len(r["pool_down"]) == S.POOL_SIZE
        assert len(r["final_up"]) == len(r["final_down"]) == S.FINAL_N
        assert set(r["final_up"]) <= set(r["pool_up"]) and set(r["final_down"]) <= set(r["pool_down"])
        assert r["mag_model"] == "ATR_FALLBACK" and r["direction_active"] is False   # no promoted model yet
        assert all(0.0 <= v["mag"] <= 1.0 and 0.0 <= v["dir"] <= 1.0 for v in r["names"].values())
        assert r["trade_date"] > r["as_of"]
        assert datetime.fromisoformat(r["trade_date"]).weekday() < 5

    def test_models_drive_the_ranks_once_promoted(self, fs, data_dir):
        models.refit_models(fs, data_dir, force=True)
        r = ranking.build_ranks(fs, data_dir=data_dir)
        assert r["mag_model"] != "ATR_FALLBACK"

    def test_direction_moves_the_two_pools_apart(self, fs):
        mag = fs.F["atr14"].iloc[-1].values
        up_dir = np.linspace(0.0, 1.0, len(mag))
        r = ranking.rank_scores(fs, fs.n - 1, mag, up_dir, "t", "t")
        assert r["direction_active"] is True
        high_dir = np.mean([r["names"][n]["dir"] for n in r["final_up"]])
        low_dir = np.mean([r["names"][n]["dir"] for n in r["final_down"]])
        assert high_dir > low_dir

    def test_too_small_a_universe_gives_no_pool(self, fs):
        mag = fs.F["atr14"].iloc[-1].values.copy()
        mag[10:] = np.nan
        assert ranking.rank_scores(fs, fs.n - 1, mag, None, "t", None) is None

    def test_save_and_load_round_trip(self, fs, data_dir):
        r = ranking.build_ranks(fs, data_dir=data_dir)
        ranking.save_ranks(r, data_dir)
        assert ranking.load_ranks(data_dir=data_dir)["final_down"] == r["final_down"]
        assert ranking.load_ranks(r["as_of"], data_dir)["as_of"] == r["as_of"]
        assert ranking.load_ranks("1999-01-01", data_dir) is None


# ── scoring and allocation ───────────────────────────────────────────────────

def _write_scorecard(data_dir, down, up=None, start="2026-01-01"):
    dates = pd.bdate_range(start=start, periods=len(down))
    for i, d in enumerate(dates):
        rec = {"as_of": d.date().isoformat(), "down_implementable": down[i],
               "up_implementable": None if up is None else up[i]}
        scorecard.record_score(rec, data_dir)


class TestAllocation:
    def test_fewer_than_thirty_days_is_paused(self, data_dir):
        _write_scorecard(data_dir, [1.0] * 20, [1.0] * 20)
        st = scorecard.update_allocation(data_dir)
        assert st["SHORT"]["state"] == "PAUSED" and st["SHORT"]["n_picks"] == 0

    def test_strong_net_evidence_is_active_with_full_picks(self, data_dir):
        rng = np.random.default_rng(1)
        _write_scorecard(data_dir, list(0.9 + rng.normal(0, 0.8, 40)), list(rng.normal(-1, 1, 40)))
        st = scorecard.update_allocation(data_dir)
        assert st["SHORT"]["state"] == "ACTIVE" and st["SHORT"]["n_picks"] == S.FINAL_N
        assert st["LONG"]["state"] == "PAUSED"

    def test_thin_positive_evidence_is_probation(self, data_dir):
        rng = np.random.default_rng(3)
        x = rng.normal(0, 1.0, 40)
        x = (x - x.mean()) / x.std() * 1.2 + (S.ASSUMED_COST_PCT["SHORT"] + 0.28)   # net mean 0.28, t ~ 1.5
        _write_scorecard(data_dir, list(x), [None] * 40)
        st = scorecard.update_allocation(data_dir)
        assert st["SHORT"]["state"] == "PROBATION" and st["SHORT"]["n_picks"] == S.PROBATION_N

    def test_net_of_cost_not_gross(self, data_dir):
        x = np.full(40, S.ASSUMED_COST_PCT["SHORT"] - 0.05) + np.random.default_rng(5).normal(0, 0.1, 40)
        _write_scorecard(data_dir, list(x), [None] * 40)
        assert scorecard.update_allocation(data_dir)["SHORT"]["state"] == "PAUSED"   # gross positive, net negative

    def test_probation_holds_through_a_weak_positive_stretch_then_pauses(self, data_dir):
        def sample(net_mean, sd):
            x = np.random.default_rng(9).normal(0, 1, 40)
            return list((x - x.mean()) / x.std(ddof=1) * sd + net_mean + S.ASSUMED_COST_PCT["SHORT"])

        _write_scorecard(data_dir, sample(0.9, 0.6), [None] * 40)
        assert scorecard.update_allocation(data_dir)["SHORT"]["state"] == "ACTIVE"
        (data_dir / "scorecard.jsonl").unlink()
        _write_scorecard(data_dir, sample(0.02, 3.0), [None] * 40)
        assert scorecard.update_allocation(data_dir)["SHORT"]["state"] == "PROBATION"   # positive, not enough t
        (data_dir / "scorecard.jsonl").unlink()
        _write_scorecard(data_dir, sample(-0.5, 1.0), [None] * 40)
        assert scorecard.update_allocation(data_dir)["SHORT"]["state"] == "PAUSED"

    def test_later_scorecard_line_replaces_earlier_for_same_day(self, data_dir):
        scorecard.record_score({"as_of": "2026-02-02", "down_implementable": 1.0}, data_dir)
        scorecard.record_score({"as_of": "2026-02-02", "down_implementable": 2.0}, data_dir)
        rows = scorecard.read_scorecard(data_dir)
        assert len(rows) == 1 and rows[0]["down_implementable"] == 2.0

    def test_score_day_measures_next_session_and_recall(self, fs):
        j = fs.n - 30
        mag = fs.F["atr14"].iloc[j].values
        ranks = ranking.rank_scores(fs, j, mag, None, "t", None)
        rec = scorecard.score_day(fs, ranks, intraday=False)
        assert rec["as_of"] == ranks["as_of"] and rec["down_implementable"] is None
        assert 0 <= rec["recall_up"] <= S.POOL_SIZE
        assert rec["down_picks"] == ranks["final_down"]
        assert scorecard.score_day(fs, ranking.rank_scores(fs, fs.n - 1, fs.F["atr14"].iloc[-1].values, None, "t", None),
                                   intraday=False) is None      # outcome not in yet

    def test_window_return_uses_entry_and_exit_bars(self):
        idx = pd.date_range("2026-06-01 09:15", periods=25, freq="15min", tz="Asia/Kolkata")
        bars = pd.DataFrame({"Open": np.linspace(100.0, 110.0, 25)}, index=idx)
        bars = pd.concat([bars, pd.DataFrame({"Open": [200.0]}, index=[idx[-1] + pd.Timedelta(hours=3)])])
        assert scorecard.window_return(bars, idx[0].date(), entry=(9, 15), exit_=(9, 30)) == pytest.approx(
            (bars["Open"].iloc[1] / 100.0 - 1) * 100)
        assert scorecard.window_return(None, idx[0].date()) is None


# ── scanner gate ─────────────────────────────────────────────────────────────

def _ranks(direction_active=True):
    return {"as_of": datetime.now().date().isoformat(), "direction_active": direction_active,
            "names": {"AAA": {"dir": 0.10, "mag": 0.50, "close": 100.0},
                      "BBB": {"dir": 0.90, "mag": 0.50, "close": 100.0},
                      "CCC": {"dir": 0.50, "mag": 0.95, "close": 100.0}}}


class TestGate:
    def test_decisions(self):
        r = _ranks()
        assert live.gate_decision("AAA.NS", "BUY", r)["reason"] == "WEAK_DIRECTION_RANK"
        assert live.gate_decision("BBB", "BUY", r)["would_veto"] is False
        assert live.gate_decision("BBB", "SHORT", r)["reason"] == "STRONG_DIRECTION_RANK"
        assert live.gate_decision("AAA", "SHORT", r)["would_veto"] is False
        assert live.gate_decision("CCC", "BUY", r)["reason"] == "EXTREME_SIZE_RANK"
        assert live.gate_decision("ZZZ", "BUY", r)["reason"] == "NOT_RANKED"

    def test_direction_rule_is_off_without_a_direction_model(self):
        r = _ranks(direction_active=False)
        assert live.gate_decision("AAA", "BUY", r)["would_veto"] is False
        assert live.gate_decision("CCC", "BUY", r)["would_veto"] is True      # size rule still applies

    def _sig(self, direction="BUY", strategy="Breakout_Volume"):
        from models.trade_signal import SignalDirection, SignalStrength, SignalType, TradeSignal
        d = SignalDirection.BUY if direction == "BUY" else SignalDirection.SHORT
        return TradeSignal(symbol="AAA", direction=d, signal_type=SignalType.EQUITY, strength=SignalStrength.MODERATE,
                           entry_price=100.0, stop_loss=95.0, target_price=110.0, quantity=1, strategy_name=strategy)

    def _gate(self, data_dir, sig, **kw):
        live._LOGGED.clear()
        live._RANKS_CACHE.update(at=0.0, ranks=None, dir=None)
        ranking.save_ranks(_ranks(), data_dir)
        return live.apply_scanner_gate(sig, "AAA.NS", "ok", data_dir)

    def _enforce(self, data_dir):
        scorecard._write_json(data_dir / "gate_state.json", {"enforce": True, "evidence_confirmed": True})

    def test_default_is_log_only_but_still_annotates_and_logs(self, data_dir):
        sig, reason = self._gate(data_dir, self._sig("BUY"))
        assert sig is not None and reason == "ok"                      # would be vetoed, but not enforced yet
        assert sig.selection_dir_rank == pytest.approx(0.10)
        row = json.loads((data_dir / "gate_log.jsonl").read_text().splitlines()[0])
        assert row["vetoed"] is True and row["symbol"] == "AAA"

    def test_veto_is_enforced_once_the_gate_has_earned_it(self, data_dir):
        self._enforce(data_dir)
        sig, reason = self._gate(data_dir, self._sig("BUY"))
        assert sig is None and reason.startswith("selection_gate_")

    def test_pass_annotates_ranks(self, data_dir):
        self._enforce(data_dir)
        sig, reason = self._gate(data_dir, self._sig("SHORT"))
        assert sig is not None and sig.selection_dir_rank == pytest.approx(0.10)

    def test_disabled_gate_logs_but_does_not_veto(self, data_dir):
        scorecard._write_json(data_dir / "gate_state.json", {"enforce": False})
        sig, _ = self._gate(data_dir, self._sig("BUY"))
        assert sig is not None
        assert (data_dir / "gate_log.jsonl").exists()

    def test_engine_signals_are_never_vetoed(self, data_dir):
        self._enforce(data_dir)
        sig, _ = self._gate(data_dir, self._sig("BUY", strategy=S.STRATEGY_NAME))
        assert sig is not None

    def test_gate_stops_enforcing_when_vetoed_names_do_better(self, fs, data_dir):
        self._enforce(data_dir)
        col = {s.replace(".NS", ""): s for s in fs.symbols}
        date_i = fs.n - 40
        d = fs.dates[date_i].date().isoformat()
        base = fs.raw_close.iloc[date_i]
        rows = []
        for k, sym in enumerate(list(col)[:120]):
            vetoed = k < 60
            close_next = float(fs.raw_close.iloc[date_i + 1][col[sym]])
            # entry price chosen so vetoed BUYs would have gained 5% and passed ones lost 5%
            price = close_next / (1.05 if vetoed else 0.95)
            rows.append({"date": d, "symbol": sym, "direction": "BUY", "vetoed": vetoed, "price": price})
        for r in rows:
            scorecard._append_jsonl(data_dir / "gate_log.jsonl", r)
        state = scorecard.score_gate(fs, data_dir)
        assert state["vetoed_n"] == 60 and state["passed_n"] == 60
        assert state["enforce"] is False and scorecard.gate_enforced(data_dir) is False

    def test_gate_state_does_not_change_without_enough_evidence(self, fs, data_dir):
        scorecard._append_jsonl(data_dir / "gate_log.jsonl",
                                {"date": fs.dates[-10].date().isoformat(), "symbol": "S001", "direction": "BUY",
                                 "vetoed": True, "price": 100.0})
        assert scorecard.score_gate(fs, data_dir)["enforce"] is False


# ── signal construction and bridge ───────────────────────────────────────────

ENTRY = {"mag": 0.9, "dir": 0.05, "atr14": 0.03, "adv_cr": 120.0, "close": 100.0, "r1": 0.0}


class TestSignals:
    @pytest.mark.parametrize("side", ["SHORT", "LONG"])
    def test_signal_clears_strategylab_and_risk_minimums(self, side):
        s = live.build_signal("AAA", side, ENTRY, 100.0)
        assert s.selection_engine and s.intraday_only and s.strategy_name == S.STRATEGY_NAME
        assert s.risk_reward_ratio >= 2.0
        assert S.CONFIDENCE_BASE <= s.confidence <= S.CONFIDENCE_MAX
        assert (s.stop_loss > s.entry_price) == (side == "SHORT")
        assert (s.target_price < s.entry_price) == (side == "SHORT")

    def test_stop_is_capped_so_stress_test_passes(self):
        wide = dict(ENTRY, atr14=0.09)                         # 1.5 x ATR would be 13.5%
        s = live.build_signal("AAA", "LONG", wide, 100.0)
        assert abs(s.entry_price - s.stop_loss) / s.entry_price == pytest.approx(S.STOP_MAX_PCT)
        from risk_control.stress_test_ai import StressTestAI
        assert StressTestAI().validate([s], None)

    def test_stop_has_a_floor(self):
        s = live.build_signal("AAA", "SHORT", dict(ENTRY, atr14=0.001), 100.0)
        assert abs(s.stop_loss - 100.0) / 100.0 >= S.STOP_MIN_PCT - 1e-9

    def test_impossible_target_is_dropped(self):
        assert live.build_signal("AAA", "SHORT", dict(ENTRY, atr14=0.04), 3.0, rr=60.0) is None


def _write_day(data_dir, trade_date, short_state="PROBATION", long_state="PAUSED"):
    ranks = {"as_of": "2026-01-01", "trade_date": trade_date, "direction_active": True,
             "final_down": ["AAA", "BBB", "CCC"], "final_up": ["DDD", "EEE"],
             "names": {k: dict(ENTRY) for k in ("AAA", "BBB", "CCC", "DDD", "EEE")}}
    ranking.save_ranks(ranks, data_dir)
    scorecard._write_json(data_dir / "allocation.json", {
        "SHORT": {"state": short_state, "n_picks": {"PROBATION": 2, "ACTIVE": 5}.get(short_state, 0)},
        "LONG": {"state": long_state, "n_picks": {"PROBATION": 2, "ACTIVE": 5}.get(long_state, 0)}})


class TestBridge:
    NOW = datetime(2026, 11, 30, 10, 5)
    PRICES = staticmethod(lambda syms: {s: 100.0 for s in syms})

    def test_emits_only_the_allocated_picks(self, data_dir):
        _write_day(data_dir, "2026-11-30")
        sigs = live.run_selection_live_bridge(now=self.NOW, data_dir=data_dir, price_fetcher=self.PRICES)
        assert [s.symbol for s in sigs] == ["AAA", "BBB"]                       # PROBATION = 2 shorts, longs paused
        assert all(s.direction.value == "SHORT" for s in sigs)

    def test_active_long_side_adds_buys(self, data_dir):
        _write_day(data_dir, "2026-11-30", short_state="ACTIVE", long_state="PROBATION")
        sigs = live.run_selection_live_bridge(now=self.NOW, data_dir=data_dir, price_fetcher=self.PRICES)
        assert [(s.symbol, s.direction.value) for s in sigs] == [
            ("AAA", "SHORT"), ("BBB", "SHORT"), ("CCC", "SHORT"), ("DDD", "BUY"), ("EEE", "BUY")]

    def test_runs_once_per_day(self, data_dir):
        _write_day(data_dir, "2026-11-30")
        assert live.run_selection_live_bridge(now=self.NOW, data_dir=data_dir, price_fetcher=self.PRICES)
        assert live.run_selection_live_bridge(now=self.NOW, data_dir=data_dir, price_fetcher=self.PRICES) == []

    @pytest.mark.parametrize("hh,mm", [(9, 59), (11, 31), (14, 0)])
    def test_only_inside_the_entry_window(self, data_dir, hh, mm):
        _write_day(data_dir, "2026-11-30")
        now = datetime(2026, 11, 30, hh, mm)
        assert live.run_selection_live_bridge(now=now, data_dir=data_dir, price_fetcher=self.PRICES) == []
        assert not (data_dir / "bridge_state.json").exists()                    # a missed window is not "done"

    def test_stale_ranks_are_not_used(self, data_dir):
        _write_day(data_dir, "2026-11-27")
        assert live.run_selection_live_bridge(now=self.NOW, data_dir=data_dir, price_fetcher=self.PRICES) == []

    def test_paused_everything_emits_nothing_and_marks_done(self, data_dir):
        _write_day(data_dir, "2026-11-30", short_state="PAUSED")
        assert live.run_selection_live_bridge(now=self.NOW, data_dir=data_dir, price_fetcher=self.PRICES) == []
        assert live._already_ran("2026-11-30", data_dir)

    def test_name_already_far_from_prior_close_is_skipped(self, data_dir):
        _write_day(data_dir, "2026-11-30")
        prices = lambda syms: {"AAA": 100.0, "BBB": 130.0}
        sigs = live.run_selection_live_bridge(now=self.NOW, data_dir=data_dir, price_fetcher=prices)
        assert [s.symbol for s in sigs] == ["AAA"]

    def test_price_feed_failure_is_retried_next_cycle(self, data_dir):
        _write_day(data_dir, "2026-11-30")
        assert live.run_selection_live_bridge(now=self.NOW, data_dir=data_dir, price_fetcher=lambda s: {}) == []
        assert not live._already_ran("2026-11-30", data_dir)

    def test_unclassified_names_do_not_share_a_sector_bucket(self, data_dir):
        _write_day(data_dir, "2026-11-30")
        with patch.object(live, "_sector_map", return_value={"AAA": "METALS"}):
            sigs = live.run_selection_live_bridge(now=self.NOW, data_dir=data_dir, price_fetcher=self.PRICES)
        assert [s.sector for s in sigs] == ["METALS", "BBB"]

    def test_failure_returns_no_signals(self, data_dir):
        _write_day(data_dir, "2026-11-30")
        assert live.run_selection_live_bridge(now=self.NOW, data_dir=data_dir,
                                              price_fetcher=lambda s: 1 / 0) == []

    def test_sector_map_reads_the_universe_table(self, tmp_path):
        import sqlite3
        db = tmp_path / "m.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE universe_stocks (symbol TEXT, sector TEXT)")
        con.executemany("INSERT INTO universe_stocks VALUES (?,?)",
                        [("AAA.NS", "METALS"), ("BBB.NS", "UNKNOWN"), ("CCC.NS", None)])
        con.commit(); con.close()
        assert live._sector_map(db) == {"AAA": "METALS"}
        assert live._sector_map(tmp_path / "missing.db") == {}


# ── status ───────────────────────────────────────────────────────────────────

def test_status_reports_models_ranks_allocation(fs, data_dir):
    models.refit_models(fs, data_dir, force=True)
    ranking.save_ranks(ranking.build_ranks(fs, data_dir=data_dir), data_dir)
    for d in pd.bdate_range(start="2026-01-01", periods=35):
        scorecard.record_score({"as_of": d.date().isoformat(), "down_implementable": 1.0, "up_implementable": 0.0,
                                "recall_up": 2, "recall_down": 3, "recall_random": 1.2}, data_dir)
    scorecard.update_allocation(data_dir)
    s = status(data_dir)
    assert s["models"]["mag"]["holdout_ic"] > 0.2
    assert s["ranks"]["universe_n"] > 100 and s["scorecard_days"] == 35
    assert s["recall"] == {"days": 30, "up": 2.0, "down": 3.0, "random": 1.2}
    assert set(s["allocation"]) == {"SHORT", "LONG"}


# ── downstream changes that let engine signals reach execution ───────────────

class TestDownstream:
    def _engine_signal(self, side="SHORT", price=500.0, atr=0.03):
        s = live.build_signal("AAA", side, dict(ENTRY, atr14=atr), price)
        s.sector = "AAA"
        return s

    def test_strategy_lab_keeps_the_engine_strategy_name(self):
        from strategy_lab.strategy_generator_ai import STRATEGY_PARAMS
        assert S.STRATEGY_NAME in STRATEGY_PARAMS
        assert STRATEGY_PARAMS[S.STRATEGY_NAME]["min_rr"] <= live.build_signal("A", "SHORT", ENTRY, 100.0).risk_reward_ratio

    def test_backtest_gate_does_not_judge_engine_signals(self):
        from strategy_lab.backtesting_ai import BacktestingAI
        from models.market_data import RegimeLabel
        out = BacktestingAI().filter_by_backtest([self._engine_signal()], vix=16.0, regime=RegimeLabel.RANGE_MARKET)
        assert len(out) == 1

    def test_capital_risk_engine_sizes_wide_stop_engine_names(self):
        from risk_control.capital_risk_engine import CapitalRiskEngine
        sig = self._engine_signal(price=1500.0, atr=0.07)
        engine = CapitalRiskEngine()
        budget = engine._strategy_budget(S.STRATEGY_NAME, 25_000.0)
        assert budget == pytest.approx(25_000.0 * S.ENGINE_BUDGET_SHARE)
        assert engine._size_position(sig, budget) >= 1
        sig.selection_engine = False                             # the ordinary formula gives 0 shares here
        assert engine._size_position(sig, 2_500.0) == 0

    def test_stability_gate_is_skipped_for_engine_signals_only(self):
        from market_simulation.strategy_resilience_ai import ResilienceScore, StrategyResilienceAI
        ai = StrategyResilienceAI.__new__(StrategyResilienceAI)
        for engine_flag, expect in ((True, True), (False, False)):
            sig = self._engine_signal()
            sig.selection_engine = engine_flag
            score = ResilienceScore(signal=sig, scenario_results=[], regime="range_market")
            score.survival_rate, score.worst_loss_r, score.stability_score = 1.0, -1.0, 0.10
            score.monte_carlo_profit_prob = 0.9
            ai._apply_acceptance_rules(score)
            assert score.approved is expect

    def test_correlation_engine_keeps_a_signals_own_sector(self):
        from risk_control.correlation_engine import CorrelationEngine
        eng = CorrelationEngine(max_per_sector=2)
        trades = [{"symbol": f"ZZ{i}", "sector": f"ZZ{i}", "confidence": 0.7} for i in range(5)]
        assert len(eng.reduce_correlation(trades)) == 5
        pooled = [{"symbol": f"ZZ{i}", "sector": "OTHER", "confidence": 0.7} for i in range(5)]
        assert len(eng.reduce_correlation(pooled)) == 2           # unchanged behaviour for unclassified names
        mapped = eng.assign_sector({"symbol": "TCS", "sector": "FOO"})
        assert mapped["sector"] == eng.sector_map["TCS"]          # the static map still wins

    def test_debate_does_not_reject_shorts_in_a_bear_market(self):
        from debate_system.multi_agent_debate import MultiAgentDebate
        from models.market_data import IndexData, MarketSnapshot, RegimeLabel
        snap = MarketSnapshot(timestamp=datetime.now(), indices={}, regime=RegimeLabel.BEAR_MARKET, vix=15.0)
        debate = MultiAgentDebate()
        short = {v.agent_name: v for v in debate.run(self._engine_signal("SHORT"), snap)}
        long_ = {v.agent_name: v for v in debate.run(self._engine_signal("LONG"), snap)}
        assert short["MacroAnalystAI"].vote != "reject"
        assert long_["MacroAnalystAI"].vote == "reject"           # "avoid longs" is unchanged
        assert short["RegimeDebateAI"].vote == "approve"          # engine is listed for every regime

    def test_order_manager_product_type_for_intraday_engine_orders(self):
        from execution_engine.order_manager import OrderManager
        om = OrderManager.__new__(OrderManager)
        assert OrderManager._entry_product_type(om, "BUY") == "CNC"
        assert OrderManager._entry_product_type(om, "BUY", intraday=True) == "INTRADAY"
        assert OrderManager._entry_product_type(om, "SELL") == "INTRADAY"
        assert OrderManager._entry_product_type(om, "SELL", intraday=True) == "INTRADAY"

    def test_adaptive_exits_do_not_cut_engine_positions_short(self):
        from types import SimpleNamespace
        from trade_monitoring import trade_monitor as tm
        assert tm._SELECTION_ENGINE_STRATEGY == S.STRATEGY_NAME
        mon = tm.TradeMonitor.__new__(tm.TradeMonitor)
        mon._dg_stale_count, mon._peak_r, mon._adaptive_reasons = {}, {}, {}
        mon._last_regime, mon._last_vix, mon._extended, mon._extended_at = "range_market", 16.0, {}, {}

        def order(strategy):
            return SimpleNamespace(order_id="o1", symbol="AAA", strategy=strategy, direction="SELL",
                                   entry_price=100.0, stop_loss=105.0, target=89.0,
                                   created_at=datetime.now())
        # price 103 against a short = -0.6R: an ordinary position hits EARLY_LOSS (-0.5R in a range market)
        assert mon._adaptive_check("o1", order("Breakout_Volume"), 103.0) == "adaptive_exit"
        assert mon._adaptive_check("o1", order(S.STRATEGY_NAME), 103.0) is None

    def test_fingerprint_evidence_matches_suffixed_and_bare_symbols(self):
        from models.trade_signal import SignalDirection
        from opportunity_engine import equity_scanner_ai as sc
        entry = {"symbol": "ABC.NS", "direction": "UP"}
        with patch("scripts.knowledge_system.live_selection_eligibility_001.load_eligibility", return_value=[entry]):
            sc._FP_EVIDENCE_CACHE, sc._FP_EVIDENCE_CACHE_TS = {}, 0.0
            try:
                assert sc._match_fingerprint_evidence("ABC", SignalDirection.BUY) == entry
                assert sc._match_fingerprint_evidence("ABC.NS", SignalDirection.BUY) == entry
                assert sc._match_fingerprint_evidence("ABC", SignalDirection.SHORT) is None
            finally:
                sc._FP_EVIDENCE_CACHE, sc._FP_EVIDENCE_CACHE_TS = {}, 0.0
