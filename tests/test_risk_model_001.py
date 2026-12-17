import json
import math
import random
from datetime import date, timedelta

from research_governance import risk_model as rm, market_context as mc


def _hist(days=1600, seed=3):
    rnd = random.Random(seed)
    nif, vix = {}, {}
    level, vol, d = 10000.0, 1.0, date(2015, 1, 1)
    for _ in range(days):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        vol = max(0.3, 0.97 * vol + 0.03 * 1.0 + rnd.gauss(0, 0.12))        # clustered volatility
        r = rnd.gauss(0, vol) / 100
        o = level; level *= 1 + r
        h = max(o, level) * (1 + abs(rnd.gauss(0, vol)) / 300); l = min(o, level) * (1 - abs(rnd.gauss(0, vol)) / 300)
        nif[d.isoformat()] = [o, h, l, level]
        vix[d.isoformat()] = [0, 0, 0, vol * 16 + rnd.gauss(0, 0.8)]
        d += timedelta(days=1)
    return {"nifty": nif, "vix": vix}


def _write(tmp_path, hist):
    p = tmp_path / "h.json"; p.write_text(json.dumps(hist)); return str(p)


def test_model_learns_volatility_and_scores_itself(tmp_path):
    hp = _write(tmp_path, _hist())
    fc, led = str(tmp_path / "f.json"), str(tmp_path / "l.jsonl")
    out = rm.run_daily(hp, fc, led, refresh=False)
    assert out["state"] in ("CALM", "NORMAL", "STRESSED") and out["trained_on"] > 500
    assert out["expected_daily_vol_pct"] > 0
    rows = [json.loads(x) for x in open(led)]
    assert len(rows) == 1 and rows[0]["realised"] is None       # tomorrow's outcome is not known yet


def test_forecast_ranks_future_volatility_out_of_sample():
    import numpy as np
    d, X, y = rm.build(_hist())
    cut = len(d) - 400
    known = [i for i in range(cut - 5) if y[i] is not None]
    model = rm.fit(X[known], np.array([y[i] for i in known]))
    test = [i for i in range(cut, len(d) - 5)]
    ic = rm._rank_ic(rm.predict(model, X[test]), [y[i] for i in test])
    assert ic is not None and ic > 0.3


def test_no_lookahead_unknown_outcomes_never_used_for_fitting(tmp_path):
    d, X, y = rm.build(_hist(days=700))
    assert all(v is None for v in y[-5:]) and all(v is not None for v in y[:-5])


def test_past_forecasts_get_scored_once_outcomes_exist(tmp_path):
    hist = _hist(); hp = _write(tmp_path, hist)
    fc, led = str(tmp_path / "f.json"), str(tmp_path / "l.jsonl")
    dates = sorted(hist["nifty"])
    old = dates[-12]
    open(led, "w").write(json.dumps({"date": old, "forecast": 0.1, "pct": 50, "state": "NORMAL", "realised": None}) + "\n")
    rm.run_daily(hp, fc, led, refresh=False)
    rows = {r["date"]: r for r in map(json.loads, open(led))}
    assert rows[old]["realised"] is not None and rows[dates[-1]]["realised"] is None


def test_model_is_switched_off_only_when_clearly_wrong():
    good = [{"forecast": i, "realised": i} for i in range(70)]
    bad = [{"forecast": i, "realised": -i} for i in range(70)]
    few_bad = [{"forecast": i, "realised": -i} for i in range(30)]
    assert rm.live_health(good)["trusted"] is True
    assert rm.live_health(bad)["trusted"] is False
    assert rm.live_health(few_bad)["trusted"] is True          # 6 independent weeks: not enough evidence to switch off


def test_stale_or_untrusted_forecast_is_ignored(tmp_path):
    p = tmp_path / "f.json"
    p.write_text(json.dumps({"asof": "2026-12-01", "state": "STRESSED", "trusted": True}))
    assert rm.current_forecast(str(p), today="2026-12-03")["state"] == "STRESSED"
    assert rm.current_forecast(str(p), today="2026-12-15") is None
    p.write_text(json.dumps({"asof": "2026-12-14", "state": "STRESSED", "trusted": False}))
    assert rm.current_forecast(str(p), today="2026-12-15") is None
    assert rm.current_forecast(str(tmp_path / "missing.json")) is None


def test_market_context_takes_stress_from_either_source(monkeypatch):
    base = {"state": "NORMAL", "flags": 1}
    monkeypatch.setattr(rm, "current_forecast", lambda *a, **k: {"state": "STRESSED", "percentile": 91, "expected_daily_vol_pct": 1.4})
    assert mc._merge_model(base)["state"] == "STRESSED"
    monkeypatch.setattr(rm, "current_forecast", lambda *a, **k: {"state": "CALM", "percentile": 20, "expected_daily_vol_pct": 0.6})
    assert mc._merge_model(base)["state"] == "CALM"
    assert mc._merge_model({"state": "STRESSED", "flags": 2})["state"] == "STRESSED"      # flags still count
    monkeypatch.setattr(rm, "current_forecast", lambda *a, **k: None)
    assert mc._merge_model(base) == base                                                  # model absent: unchanged


def test_refresh_failure_never_raises(tmp_path):
    def boom(sym, start):
        raise RuntimeError("network")
    assert rm.refresh_history(str(tmp_path / "h.json"), fetch=boom) == {}
    assert rm.run_daily(str(tmp_path / "none.json"), str(tmp_path / "f.json"), str(tmp_path / "l.jsonl"), refresh=False)["status"] == "ERROR"
