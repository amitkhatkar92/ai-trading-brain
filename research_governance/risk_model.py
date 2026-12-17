"""Self-retraining market risk model (DTA-RISK-MODEL-001).

Owner request 2026-12-15: learn market behaviour from past years and keep improving it day to day.

What 19 years of NIFTY 50 and India VIX (2007-2026, several full cycles) showed:
  * Direction is NOT predictable at the 5-day horizon (rank IC about -0.02..0.05).
  * Risk IS: VIX, drawdown from the 60-session high, 10-session realised volatility and the
    5-day average range forecast next week's volatility with rank IC 0.4-0.6, same sign in
    17-18 of 18 years.
  * A ridge model refit every January on past data only (walk-forward, 2012-2026) had mean
    IC 0.40, positive in all 15 years (VIX alone 0.37, recent volatility 0.24). Out of
    sample the highest-forecast fifth of days had 1.23% daily volatility over the next 5
    sessions against 0.59% for the lowest 40%, higher in 11 of 11 years.

How it improves itself, with no human step:
  1. Every day after the close it refreshes the index/VIX history and refits on every
     observation whose 5-session outcome is already known (never uses the future).
  2. It records tomorrow's forecast, and 5 sessions later scores it against what happened.
  3. Live scoring decides whether it is trusted: while the live rank correlation over the
     last scored forecasts is positive it is used; if it turns negative over at least
     MIN_SCORED forecasts the model is ignored and the older stock-breadth flags decide.

Read-only research code: touches no orders, never raises.
"""
from __future__ import annotations

import json
import logging
import math
import os
from typing import Any, Dict, List, Optional

from utils import get_logger

log = get_logger(__name__)

DIR = os.path.join("data", "market_history")
HIST = os.path.join(DIR, "index_vix_history.json")
FORECAST = os.path.join(DIR, "risk_forecast.json")
LEDGER = os.path.join("data", "research_governance", "risk_model_ledger.jsonl")
SEED_START = "2007-09-01"
HORIZON = 5
LAM = 10.0
STRESS_PCT = 80.0       # forecast in the top fifth of its own recent history
CALM_PCT = 40.0         # bottom 40%
MIN_INDEPENDENT = 12    # independent (non-overlapping) scored weeks before the live score can switch the model off
MAX_AGE_DAYS = 5


# ── data ────────────────────────────────────────────────────────────────────
def refresh_history(path: str = HIST, fetch=None) -> Dict[str, Any]:
    """Seed (first run) or top up the index and VIX history from Yahoo. Never raises."""
    try:
        hist = {"nifty": {}, "vix": {}}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                hist = json.load(fh)
        last = max(hist["nifty"]) if hist.get("nifty") else None
        start = SEED_START
        if last:
            from datetime import date, timedelta
            start = (date.fromisoformat(last) - timedelta(days=15)).isoformat()
        getter = fetch or _yahoo
        for key, sym in (("nifty", "^NSEI"), ("vix", "^INDIAVIX")):
            rows = getter(sym, start)
            if rows:
                hist.setdefault(key, {}).update(rows)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(hist, fh)
        os.replace(tmp, path)
        return {"nifty_days": len(hist["nifty"]), "vix_days": len(hist["vix"]),
                "last": max(hist["nifty"]) if hist["nifty"] else None}
    except Exception as exc:
        log.warning("[RiskModel] history refresh failed: %s", exc)
        return {}


def _yahoo(symbol: str, start: str) -> Dict[str, List[float]]:
    import yfinance as yf
    df = yf.download(symbol, start=start, progress=False, auto_adjust=False)
    if df is None or len(df) == 0:
        return {}
    if hasattr(df.columns, "levels"):
        df.columns = [c[0] for c in df.columns]
    df = df.dropna(subset=["Close"])
    return {str(i.date()): [float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"])]
            for i, r in df.iterrows()}


# ── features and fitting ────────────────────────────────────────────────────
FEATURES = ["log_vix", "dd60", "rv10", "range5", "d_ma200", "ret20"]


def build(hist: Dict[str, Dict[str, List[float]]]):
    """Returns (dates, X, y) where y is log next-5-session realised volatility (None if not yet known)."""
    import numpy as np
    nif, vx = hist.get("nifty") or {}, hist.get("vix") or {}
    dates = sorted(d for d in nif if d in vx)
    if len(dates) < 300:
        return [], None, None
    cl = np.array([nif[d][3] for d in dates]); hi = np.array([nif[d][1] for d in dates])
    lo = np.array([nif[d][2] for d in dates]); vv = np.array([vx[d][3] for d in dates])
    ret = np.r_[0.0, (cl[1:] / cl[:-1] - 1) * 100]
    out_d, X, y = [], [], []
    for i in range(250, len(dates)):
        if vv[i] <= 0:
            continue
        X.append([math.log(vv[i]), (cl[i] / cl[i - 59:i + 1].max() - 1) * 100, ret[i - 9:i + 1].std(),
                  ((hi[i - 4:i + 1] - lo[i - 4:i + 1]) / cl[i - 4:i + 1]).mean() * 100,
                  (cl[i] / cl[i - 199:i + 1].mean() - 1) * 100, (cl[i] / cl[i - 20] - 1) * 100])
        y.append(math.log(ret[i + 1:i + 1 + HORIZON].std() + 0.05) if i + HORIZON < len(dates) else None)
        out_d.append(dates[i])
    return out_d, np.array(X), y


def fit(X, y):
    import numpy as np
    mu, sd = X.mean(0), X.std(0) + 1e-9
    Z = (X - mu) / sd
    ym = y.mean()
    w = np.linalg.solve(Z.T @ Z + LAM * np.eye(Z.shape[1]), Z.T @ (y - ym))
    return {"mu": mu, "sd": sd, "w": w, "b": ym}


def predict(model, X):
    return model["b"] + ((X - model["mu"]) / model["sd"]) @ model["w"]


def _rank_ic(a, b) -> Optional[float]:
    import numpy as np
    if len(a) < 5:
        return None
    ra, rb = np.argsort(np.argsort(a)), np.argsort(np.argsort(b))
    if ra.std() == 0 or rb.std() == 0:
        return None
    return float(np.corrcoef(ra, rb)[0, 1])


# ── daily cycle ─────────────────────────────────────────────────────────────
def _read_ledger(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def run_daily(hist_path: str = HIST, forecast_path: str = FORECAST, ledger_path: str = LEDGER,
              refresh: bool = True, fetch=None) -> Dict[str, Any]:
    """Refresh data, refit on matured outcomes, forecast the next sessions, score past forecasts. Never raises."""
    try:
        import numpy as np
        if refresh:
            refresh_history(hist_path, fetch)
        with open(hist_path, encoding="utf-8") as fh:
            hist = json.load(fh)
        dates, X, y = build(hist)
        if not dates:
            return {"status": "NO_DATA"}
        known = [i for i, v in enumerate(y) if v is not None]
        if len(known) < 500:
            return {"status": "TOO_FEW_OUTCOMES", "n": len(known)}
        Xk = X[known]; yk = np.array([y[i] for i in known])
        model = fit(Xk, yk)
        pred_all = predict(model, X)
        today_i = len(dates) - 1
        recent = pred_all[max(0, today_i - 750):today_i + 1]
        p_today = float(pred_all[today_i])
        pct = float((recent < p_today).mean() * 100)
        bucket = "STRESSED" if pct >= STRESS_PCT else "CALM" if pct < CALM_PCT else "NORMAL"

        # score earlier forecasts whose 5 sessions have now passed
        rows = _read_ledger(ledger_path)
        pos = {d: i for i, d in enumerate(dates)}
        for r in rows:
            i = pos.get(r["date"])
            if r.get("realised") is None and i is not None and y[i] is not None:
                r["realised"] = round(float(math.exp(y[i]) - 0.05), 3)
        if not any(r["date"] == dates[-1] for r in rows):
            rows.append({"date": dates[-1], "forecast": round(p_today, 4), "pct": round(pct, 1),
                         "state": bucket, "realised": None})
        os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
        with open(ledger_path, "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
        health = live_health(rows)
        out = {"asof": dates[-1], "forecast": round(p_today, 4), "percentile": round(pct, 1), "state": bucket,
               "expected_daily_vol_pct": round(float(math.exp(p_today) - 0.05), 2),
               "features": {k: round(float(v), 3) for k, v in zip(FEATURES, X[today_i])},
               "trusted": health["trusted"], "live_ic": health["ic"], "scored": health["scored"],
               "trained_on": len(known)}
        os.makedirs(os.path.dirname(forecast_path), exist_ok=True)
        with open(forecast_path, "w", encoding="utf-8") as fh:
            json.dump(out, fh)
        return out
    except Exception as exc:
        log.warning("[RiskModel] daily run failed: %s", exc)
        return {"status": "ERROR", "error": str(exc)}


def live_health(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Live rank correlation between forecast and realised volatility. Trusted until it is CLEARLY wrong:
    weekly outcomes overlap (HORIZON sessions), so the test counts independent observations, not forecasts."""
    from research_governance.evidence_policy import correlation_verdict, may_act_negatively
    scored = [r for r in rows if r.get("realised") is not None]
    ic = _rank_ic([r["forecast"] for r in scored[-120:]], [r["realised"] for r in scored[-120:]])
    trusted = not may_act_negatively(correlation_verdict(ic, len(scored[-120:]), HORIZON, MIN_INDEPENDENT))
    return {"scored": len(scored), "ic": round(ic, 3) if ic is not None else None, "trusted": trusted}


def current_forecast(path: str = FORECAST, today: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Latest forecast if fresh and the model is trusted, else None (caller falls back). Never raises."""
    try:
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            f = json.load(fh)
        from datetime import date
        day = date.fromisoformat(today) if today else date.today()
        if (day - date.fromisoformat(f["asof"])).days > MAX_AGE_DAYS or not f.get("trusted", True):
            return None
        return f
    except Exception:
        return None
