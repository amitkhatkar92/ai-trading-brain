"""Decision quality, independent of capital: was each decision logically right?

For every closed live trade (per lane) and every shadow-bench component, report:
  * direction_right   share of trades whose price moved the way the decision said, before costs
  * mean_return_pct   mean price return in the decision's direction (position size does not matter)
  * mean_r            mean result in units of the initial risk (entry to initial stop)
  * excess_pct        mean return minus the equal-weight liquid-universe return over the same hold
                      (multi-session holds only; intraday lanes are compared on the shadow bench)
  * sample / t        number of decisions and a t statistic where n >= 5

Nothing here uses rupee P&L, so the verdicts are the same at Rs 50k, Rs 1 lakh or any size. Verdict words:
SUPPORTED (n >= MIN_N, mean_return > 0 and t >= 2), CONTRADICTED (n >= MIN_N, mean_return < 0 and t <= -2),
otherwise TOO_EARLY. Appended once per day to data/research_governance/decision_quality.jsonl.
"""
from __future__ import annotations

import json
import logging
import math
import os
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from research_governance import sleeves

log = logging.getLogger(__name__)

JOURNAL = os.path.join("data", "live", "live_orders.jsonl")
OUT_PATH = os.path.join("data", "research_governance", "decision_quality.jsonl")
MIN_N = 20
_IST = timedelta(hours=5, minutes=30)


def _t(vals: List[float]) -> Optional[float]:
    n = len(vals)
    if n < 5:
        return None
    m = sum(vals) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in vals) / (n - 1))
    return round(m / (sd / math.sqrt(n)), 2) if sd > 0 else None


def _ist_date(ts: str) -> Optional[str]:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return (d + _IST).date().isoformat() if d.tzinfo else d.date().isoformat()
    except ValueError:
        return None


def load_decisions(path: str = JOURNAL) -> List[Dict[str, Any]]:
    """One record per closed trade: lane, direction, prices, dates. Duplicate closes and housekeeping skipped."""
    opens: Dict[str, Dict] = {}
    closes: Dict[str, Dict] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                oid = r.get("order_id")
                if not oid:
                    continue
                if r.get("event") == "OPEN" and r.get("fill_status") == "FILLED":
                    opens[oid] = r
                elif r.get("event") == "CLOSE" and r.get("pnl") is not None:
                    closes.setdefault(oid, r)
    except OSError:
        return []
    from analysis.broker_pnl_reconciliation import load_trade_truth
    truth = load_trade_truth()
    out = []
    for oid, c in closes.items():
        o = opens.get(oid, {})
        strategy = c.get("strategy") or o.get("strategy") or ""
        lane = sleeves.sleeve_of(strategy, c.get("direction", ""))
        if lane is None:
            continue
        try:
            entry = float(o.get("actual_fill_price") or c.get("entry_price") or 0)
            exit_ = float(c.get("exit_price") or 0)
            stop = float(o.get("initial_stop_loss") or c.get("initial_stop_loss") or o.get("stop_loss") or 0)
        except (TypeError, ValueError):
            continue
        if oid in truth:                       # the broker's own average fills
            entry, exit_ = truth[oid]["entry"], truth[oid]["exit"]
        if entry <= 0 or exit_ <= 0:
            continue
        direction = str(c.get("direction") or o.get("direction") or "BUY").upper()
        sign = -1.0 if direction in ("SHORT", "SELL") else 1.0
        ret = sign * (exit_ / entry - 1.0) * 100.0
        risk = abs(entry - stop)
        r = sign * (exit_ - entry) / risk if risk > 0 else None
        out.append({"order_id": oid, "lane": lane, "symbol": c.get("symbol") or o.get("symbol"), "direction": direction,
                    "entry_date": _ist_date(o.get("timestamp") or c.get("timestamp")), "exit_date": _ist_date(c.get("timestamp")),
                    "return_pct": ret, "r": r, "reason": c.get("reason") or ""})
    return sorted(out, key=lambda d: d["exit_date"] or "")


def _universe_return(C, d0: str, d1: str) -> Optional[float]:
    try:
        import pandas as pd
        idx = C.index
        i0, i1 = idx.searchsorted(d0), idx.searchsorted(d1)
        if i0 >= len(idx) or i1 >= len(idx) or i1 <= i0:
            return None
        r = (C.iloc[i1] / C.iloc[i0] - 1.0)
        r = r[r.abs() < 0.30].dropna()
        return float(r.mean() * 100.0) if len(r) > 100 else None
    except Exception:
        return None


def excess_returns(decisions: List[Dict[str, Any]], panel) -> List[float]:
    """Per-trade return minus the equal-weight universe return over the same holding days (sign-aware).
    Same-day trades are skipped: there is no holding-period market move to subtract."""
    ex: List[float] = []
    if panel is None:
        return ex
    for d in decisions:
        if d["entry_date"] and d["exit_date"] and d["exit_date"] > d["entry_date"]:
            u = _universe_return(panel, d["entry_date"], d["exit_date"])
            if u is not None:
                ex.append(d["return_pct"] - (u if d["direction"] not in ("SHORT", "SELL") else -u))
    return ex


def summarize(decisions: List[Dict[str, Any]], panel=None) -> Dict[str, Dict[str, Any]]:
    by: Dict[str, List[Dict]] = {}
    for d in decisions:
        by.setdefault(d["lane"], []).append(d)
    res = {}
    for lane, ds in sorted(by.items()):
        rets = [d["return_pct"] for d in ds]
        rs = [d["r"] for d in ds if d["r"] is not None]
        ex = excess_returns(ds, panel)
        n, t = len(rets), _t(rets)
        mean = sum(rets) / n
        if n >= MIN_N and mean > 0 and (t or 0) >= 2:
            verdict = "SUPPORTED"
        elif n >= MIN_N and mean < 0 and (t or 0) <= -2:
            verdict = "CONTRADICTED"
        else:
            verdict = "TOO_EARLY"
        res[lane] = {"n": n, "direction_right": round(sum(1 for x in rets if x > 0) / n, 3), "mean_return_pct": round(mean, 3),
                     "mean_r": round(sum(rs) / len(rs), 3) if rs else None, "t": t,
                     "excess_pct": round(sum(ex) / len(ex), 3) if ex else None, "excess_n": len(ex),
                     "excess_t": _t(ex), "verdict": verdict}
    return res


def record_daily(today: Optional[date] = None, path: str = OUT_PATH, journal: str = JOURNAL, panel=None) -> Dict[str, Any]:
    """Append one line per day (idempotent). Never raises."""
    try:
        today = today or date.today()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                if any(f'"date": "{today.isoformat()}"' in line for line in f):
                    return {"status": "ALREADY_RECORDED"}
        if panel is None:
            try:
                from shadow_bench.bench import _load_panel
                _, panel, _ = _load_panel(os.path.join("data", "market_behavior.db"), "2026-11-01")
            except Exception:
                panel = None
        lanes = summarize(load_decisions(journal), panel)
        shadow = {}
        try:
            from shadow_bench.bench import summary
            d = os.path.join("data", "shadow_bench")
            for f in os.listdir(d):
                if f.endswith(".jsonl") and ".results" not in f:
                    s = summary(f.split(".")[0])
                    shadow[s["component"]] = {k: s.get(k) for k in ("logged", "resolved", "mean_excess_pct", "hit", "day_t", "verdict")}
        except Exception:
            pass
        rec = {"date": today.isoformat(), "live_lanes": lanes, "shadow_components": shadow}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        log.info("[DecisionQuality] lanes=%s", {k: (v["n"], v["mean_return_pct"], v["verdict"]) for k, v in lanes.items()})
        return {"status": "OK", **rec}
    except Exception as exc:
        log.warning("[DecisionQuality] failed: %s", exc)
        return {"status": "ERROR", "error": str(exc)}
