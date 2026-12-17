"""Daily scoring of the pools and picks, the side allocation state machine, and the gate monitor.

Evidence is scored on timing the system can actually trade: the picks' intraday return from the
entry bar to the exit bar (15-minute data), alongside the daily-bar outcomes. Capital follows
that evidence automatically, in both directions, with hysteresis.
"""
from __future__ import annotations

import json
import math
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from selection_engine import settings as S
from selection_engine.dataset import FeatureSet, bare

SIDES = ("SHORT", "LONG")
_SIDE_KEY = {"SHORT": "down", "LONG": "up"}
_SIGN = {"SHORT": -1.0, "LONG": 1.0}


# ── small io helpers ─────────────────────────────────────────────────────────

def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
    except OSError:
        pass
    return rows


def _append_jsonl(path: Path, rec: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def read_scorecard(data_dir: Path = S.DATA_DIR) -> List[Dict[str, Any]]:
    """Latest record per as_of date (a later line replaces an earlier one), oldest first."""
    latest: Dict[str, Dict[str, Any]] = {}
    for rec in _read_jsonl(data_dir / "scorecard.jsonl"):
        latest[rec["as_of"]] = rec
    return [latest[k] for k in sorted(latest)]


# ── intraday evidence ────────────────────────────────────────────────────────

def fetch_intraday(symbol: str):
    """15-minute bars in IST for the last ~60 days (None when unavailable)."""
    try:
        import yfinance as yf
        h = yf.download(f"{bare(symbol)}.NS", period="60d", interval="15m", progress=False,
                        auto_adjust=False, timeout=15)
        if h is None or h.empty:
            return None
        if isinstance(h.columns, pd.MultiIndex):
            h.columns = h.columns.droplevel(-1)
        return h.tz_convert("Asia/Kolkata") if h.index.tz is not None else h.tz_localize("UTC").tz_convert("Asia/Kolkata")
    except Exception:
        return None


def window_return(bars, trade_date: date, entry=S.IMPLEMENTABLE_ENTRY, exit_=S.IMPLEMENTABLE_EXIT) -> Optional[float]:
    """Long return (%) from the entry bar's open to the exit bar's open on trade_date."""
    if bars is None:
        return None
    day = bars[bars.index.date == trade_date]
    if len(day) < 20:
        return None

    def at(hm):
        v = day[(day.index.hour == hm[0]) & (day.index.minute == hm[1])]
        return float(v["Open"].iloc[0]) if len(v) else None

    a, b = at(entry), at(exit_)
    if not a or not b:
        return None
    return (b / a - 1.0) * 100.0


# ── scoring one day ──────────────────────────────────────────────────────────

def _mean(values: List[float]) -> Optional[float]:
    vals = [v for v in values if v is not None and not math.isnan(v)]
    return float(np.mean(vals)) if vals else None


def score_day(fs: FeatureSet, ranks: Dict[str, Any], intraday: bool = True,
              bars_cache: Optional[Dict[str, Any]] = None, source: str = "LIVE") -> Optional[Dict[str, Any]]:
    """Score one day's pools and picks against the next session. None if the outcome isn't in yet."""
    i = fs.index_of(ranks["as_of"])
    if i is None or i + 1 >= fs.n:
        return None
    names = list(ranks["names"])
    col = {bare(s): s for s in fs.symbols}
    cc = fs.T["cc1"].iloc[i]
    oc = fs.T["oc1"].iloc[i]
    h3 = fs.T["h3"].iloc[i]

    def vals(frame: pd.Series, group: List[str]) -> List[float]:
        return [float(frame[col[n]]) for n in group if n in col and not math.isnan(frame[col[n]])]

    univ = {k: _mean(vals(f, names)) for k, f in (("cc", cc), ("oc", oc), ("h3", h3))}
    top_gain = set(cc[[col[n] for n in names if n in col]].dropna().sort_values(ascending=False).index[:S.POOL_SIZE])
    top_lose = set(cc[[col[n] for n in names if n in col]].dropna().sort_values().index[:S.POOL_SIZE])
    pool_up = [col[n] for n in ranks["pool_up"] if n in col]
    pool_dn = [col[n] for n in ranks["pool_down"] if n in col]
    n_univ = len(names)
    rec: Dict[str, Any] = {
        "as_of": ranks["as_of"], "trade_date": ranks["trade_date"], "source": source,
        "universe_n": n_univ, "direction_active": ranks.get("direction_active", False),
        "recall_up": len(top_gain & set(pool_up)), "recall_down": len(top_lose & set(pool_dn)),
        "recall_random": round(S.POOL_SIZE * S.POOL_SIZE / max(1, n_univ), 2),
    }
    for side, group in (("up", pool_up), ("down", pool_dn)):
        pc = _mean([float(cc[s]) for s in group if not math.isnan(cc[s])])
        rec[f"pool_{side}_excess_cc"] = None if pc is None or univ["cc"] is None else round((pc - univ["cc"]) * 100, 4)
    trade_date = date.fromisoformat(ranks["trade_date"])
    for side in SIDES:
        key = _SIDE_KEY[side]
        picks = [col[n] for n in ranks[f"final_{key}"] if n in col]
        sign = _SIGN[side]
        rec[f"{key}_picks"] = [bare(s) for s in picks]
        oc_m = _mean([float(oc[s]) * sign * 100 for s in picks if not math.isnan(oc[s])])
        h3_m = _mean([float(h3[s]) * sign * 100 for s in picks if not math.isnan(h3[s])])
        rec[f"{key}_gross_oc"] = None if oc_m is None else round(oc_m, 4)
        rec[f"{key}_gross_h3"] = None if h3_m is None else round(h3_m, 4)
        imp = None
        if intraday and picks:
            cache = bars_cache if bars_cache is not None else {}
            rets = []
            for s in picks:
                if s not in cache:
                    cache[s] = fetch_intraday(s)
                r = window_return(cache[s], trade_date)
                if r is not None:
                    rets.append(r * sign)
            imp = _mean(rets)
        rec[f"{key}_implementable"] = None if imp is None else round(imp, 4)
    return rec


def record_score(rec: Dict[str, Any], data_dir: Path = S.DATA_DIR) -> None:
    _append_jsonl(data_dir / "scorecard.jsonl", rec)


# ── side allocation ──────────────────────────────────────────────────────────

def side_stats(records: List[Dict[str, Any]], side: str) -> Dict[str, Any]:
    key = _SIDE_KEY[side]
    gross = [r[f"{key}_implementable"] for r in records if r.get(f"{key}_implementable") is not None]
    gross = gross[-S.ALLOC_WINDOW:]
    cost = S.ASSUMED_COST_PCT[side]
    net = np.array(gross, dtype=float) - cost
    n = len(net)
    mean = float(net.mean()) if n else None
    t = float(mean / (net.std(ddof=1) / math.sqrt(n))) if n > 2 and net.std(ddof=1) > 0 else None
    return {"days": n, "mean_gross": float(np.mean(gross)) if n else None, "mean_net": mean, "t": t,
            "hit": float((net > 0).mean()) if n else None}


def _live_engine_short_pnls(rows: Optional[List[Dict[str, Any]]] = None, today: Optional[date] = None) -> List[float]:
    """Net P&L of closed live engine SHORT trades in the last LIVE_GUARD_DAYS calendar days, oldest first."""
    try:
        if rows is None:
            from research_governance import scorecard as _rg
            rows = _rg._journal_rows()
        cutoff = ((today or date.today()) - timedelta(days=S.LIVE_GUARD_DAYS)).isoformat()
        sel = [r for r in rows if r.get("strategy") == S.STRATEGY_NAME
               and str(r.get("direction", "")).upper() in ("SHORT", "SELL") and str(r.get("trading_date", "")) >= cutoff]
        return [float(r["pnl"]) for r in sorted(sel, key=lambda r: r["trading_date"])]
    except Exception:
        return []


def _live_clearly_bad(pnls: List[float]) -> bool:
    """Evidence policy: the live guard pauses only when the real results are clearly below zero, not merely <= 0."""
    try:
        from research_governance.evidence_policy import mean_verdict, may_act_negatively
        return may_act_negatively(mean_verdict(pnls, 0.0, S.LIVE_GUARD_MIN_TRADES))
    except Exception:
        return False


def update_allocation(data_dir: Path = S.DATA_DIR, live_rows: Optional[List[Dict[str, Any]]] = None,
                      today: Optional[date] = None) -> Dict[str, Any]:
    """PAUSED (0 picks) -> PROBATION (PROBATION_N) -> ACTIVE (FINAL_N), by measured net evidence.

    Live guard (week-13 plan, Dec 31 decision made automatic): the implementable scorecard is a
    simulation, so real money outcomes override it. If the last LIVE_GUARD_DAYS days hold at least
    LIVE_GUARD_MIN_TRADES closed live SHORT trades with net P&L <= 0, SHORT is PAUSED. With no new
    trades during the pause the window empties and the simulated evidence decides again (cool-off)."""
    records = read_scorecard(data_dir)
    state = _read_json(data_dir / "allocation.json", {})
    now = datetime.now().isoformat(timespec="seconds")
    live = _live_engine_short_pnls(live_rows, today)
    for side in SIDES:
        st = side_stats(records, side)
        prev = state.get(side, {}).get("state", "PAUSED")
        mean, t, n = st["mean_net"], st["t"], st["days"]
        if side == "SHORT" and len(live) >= S.LIVE_GUARD_MIN_TRADES and sum(live) <= 0 and _live_clearly_bad(live):
            new, reason = "PAUSED", (f"live guard: {len(live)} closed live shorts in {S.LIVE_GUARD_DAYS} days net "
                                     f"Rs{sum(live):.0f} (<= 0) overrides the simulated evidence")
            st = {**st, "live_trades": len(live), "live_net": round(sum(live), 2)}
        elif n < S.ALLOC_MIN_DAYS or mean is None or t is None:
            new, reason = "PAUSED", f"only {n} days of implementable evidence (need {S.ALLOC_MIN_DAYS})"
        elif mean > S.ALLOC_ACTIVATE_MEAN and t > S.ALLOC_ACTIVATE_T:
            new, reason = "ACTIVE", f"net {mean:.3f}% over {n} days (t={t:.2f}) clears the full-allocation bar"
        elif mean > S.ALLOC_ACTIVATE_MEAN and t > S.ALLOC_PROBATION_T:
            new, reason = "PROBATION", f"net {mean:.3f}% over {n} days (t={t:.2f}): small allocation while evidence builds"
        elif mean > S.ALLOC_DEACTIVATE_MEAN and prev in ("ACTIVE", "PROBATION"):
            new, reason = "PROBATION", f"net {mean:.3f}% over {n} days (t={t:.2f}): weak but positive, held at probation"
        else:
            new, reason = "PAUSED", f"net {mean:.3f}% over {n} days (t={t:.2f}): no positive evidence"
        changed = new != prev
        state[side] = {"state": new, "reason": reason, "stats": st,
                       "since": now if changed else state.get(side, {}).get("since", now),
                       "n_picks": {"ACTIVE": S.FINAL_N, "PROBATION": S.PROBATION_N}.get(new, 0)}
    _write_json(data_dir / "allocation.json", state)
    return state


def load_allocation(data_dir: Path = S.DATA_DIR) -> Dict[str, Any]:
    return _read_json(data_dir / "allocation.json", {})


# ── gate monitor (the scanner veto judges itself) ────────────────────────────

def log_gate_decision(entry: Dict[str, Any], data_dir: Path = S.DATA_DIR) -> None:
    try:
        _append_jsonl(data_dir / "gate_log.jsonl", entry)
    except OSError:
        pass


def score_gate(fs: FeatureSet, data_dir: Path = S.DATA_DIR) -> Dict[str, Any]:
    """Resolve logged gate decisions against the next session and decide whether to keep enforcing."""
    rows = _read_jsonl(data_dir / "gate_log.jsonl")
    col = {bare(s): s for s in fs.symbols}
    resolved: List[Dict[str, Any]] = []
    seen = set()
    for r in rows:
        key = (r["date"], r["symbol"], r["direction"])
        if key in seen or r["symbol"] not in col:
            continue
        seen.add(key)
        i = fs.index_of(r["date"])
        if i is None or i + 1 >= fs.n:
            continue
        price = float(r.get("price") or 0.0)
        close = fs.raw_close.iloc[i + 1][col[r["symbol"]]]
        if price <= 0 or math.isnan(close):
            continue
        ret = (close / price - 1.0) * 100.0
        if abs(ret) > 35:
            continue
        resolved.append({"vetoed": bool(r["vetoed"]), "ret": ret * (1.0 if r["direction"] == "BUY" else -1.0)})
    v = [x["ret"] for x in resolved if x["vetoed"]]
    p = [x["ret"] for x in resolved if not x["vetoed"]]
    prev = _read_json(data_dir / "gate_state.json", {"enforce": S.GATE_ENFORCE_DEFAULT})
    enforce = bool(prev.get("enforce", S.GATE_ENFORCE_DEFAULT))
    # Enforcement is only valid when this scorer itself switched it on from forward evidence. A state
    # file carried over from an old default (enforce true, no evidence flag) must never enforce.
    confirmed = bool(prev.get("evidence_confirmed", False))
    if enforce and not confirmed:
        enforce = False
    diff = (float(np.mean(v)) - float(np.mean(p))) if v and p else None
    if len(v) >= S.GATE_MIN_RESOLVED and len(p) >= S.GATE_MIN_RESOLVED and diff is not None:
        if enforce and diff > S.GATE_DISABLE_IF_VETOED_BETTER_BY:
            enforce, confirmed = False, False
        elif not enforce and diff < -S.GATE_DISABLE_IF_VETOED_BETTER_BY:
            enforce, confirmed = True, True
    state = {"enforce": enforce, "evidence_confirmed": confirmed, "vetoed_n": len(v), "passed_n": len(p),
             "vetoed_mean": float(np.mean(v)) if v else None, "passed_mean": float(np.mean(p)) if p else None,
             "vetoed_minus_passed": diff, "updated_at": datetime.now().isoformat(timespec="seconds")}
    _write_json(data_dir / "gate_state.json", state)
    return state


def gate_enforced(data_dir: Path = S.DATA_DIR) -> bool:
    st = _read_json(data_dir / "gate_state.json", {"enforce": S.GATE_ENFORCE_DEFAULT})
    return bool(st.get("enforce", S.GATE_ENFORCE_DEFAULT)) and bool(st.get("evidence_confirmed", False))
