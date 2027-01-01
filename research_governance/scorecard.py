"""Two separate scorecards, appended once per day (read-only):

  agent_intelligence  - are experiments being decided, and did research validate anything?
  trading             - rolling 30-day vs previous 30-day realised results (net of charges).

More agents, signals or code are deliberately not counted.
"""
from __future__ import annotations

import glob
import json
import logging
import os
from datetime import date, timedelta
from typing import Dict, List, Optional

from research_governance import governor

log = logging.getLogger(__name__)

OUT_PATH = os.path.join("data", "research_governance", "scorecard.jsonl")
EXIT_DIR = os.path.join("data", "exit_analytics")
JOURNAL_PATH = os.path.join("data", "live", "live_orders.jsonl")
STUDY_GLOB = os.path.join("data", "intraday_research", "study_*.json")
_IST_SHIFT_S = 19800


def _journal_rows(path: str = JOURNAL_PATH) -> List[Dict]:
    """Closed trades from the live order journal (authoritative: it includes carry-expiry closes,
    which the exit analytics never recorded). One row per CLOSE event, dated in IST."""
    from analysis.broker_pnl_reconciliation import load_trade_truth
    truth = load_trade_truth()
    rows: List[Dict] = []
    seen = set()
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("event") != "CLOSE" or r.get("pnl") is None:
                    continue
                try:
                    from datetime import datetime, timedelta
                    ts = datetime.fromisoformat(str(r["timestamp"]).replace("Z", "+00:00"))
                    day = (ts + timedelta(seconds=_IST_SHIFT_S)).date().isoformat() if ts.tzinfo else ts.date().isoformat()
                except (KeyError, ValueError):
                    continue
                key = (r.get("order_id"), r.get("reason"), r.get("pnl"), day)
                if key in seen:
                    continue
                seen.add(key)
                # Broker fills and billed charges when known: the journal booked quoted exit prices and, before
                # mid-November, a brokerage model that overstated losses (-3,694 against a true -1,973).
                fact = truth.get(str(r.get("order_id")))
                rows.append({"trading_date": day, "pnl": float(fact["net"] if fact else r["pnl"]),
                             "pnl_source": "BROKER" if fact else "JOURNAL", "reason": r.get("reason") or "",
                             "strategy": r.get("strategy") or "", "symbol": r.get("symbol") or "",
                             "direction": r.get("direction") or ""})
    except OSError:
        return []
    return rows


def _exit_rows(directory: str = EXIT_DIR) -> List[Dict]:
    rows = []
    for f in sorted(glob.glob(os.path.join(directory, "exit_analytics_*.jsonl"))):
        try:
            with open(f, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            continue
    return rows


def _window(rows: List[Dict], start: date, end: date) -> Dict:
    sel = [r for r in rows if start.isoformat() <= str(r.get("trading_date", "")) < end.isoformat()]
    pnl = [float(r.get("pnl") or 0) for r in sel]
    gross = [float(r["gross_pnl"]) for r in sel if r.get("gross_pnl") is not None]
    rs = [float(r["result_r"]) for r in sel if r.get("result_r") is not None]
    n = len(sel)
    by_reason: Dict[str, Dict] = {}
    for r in sel:
        k = str(r.get("reason") or "")
        if not k:
            continue
        b = by_reason.setdefault(k, {"n": 0, "net": 0.0, "wins": 0})
        b["n"] += 1
        b["net"] = round(b["net"] + float(r.get("pnl") or 0), 2)
        b["wins"] += 1 if float(r.get("pnl") or 0) > 0 else 0
    return {"trades": n,
            "win_rate": round(sum(1 for p in pnl if p > 0) / n, 3) if n else None,
            "net_pnl": round(sum(pnl), 2), "gross_pnl": round(sum(gross), 2) if gross else None,
            "mean_r": round(sum(rs) / len(rs), 3) if rs else None,
            **({"by_exit_reason": by_reason} if by_reason else {})}


def trading_scorecard(today: Optional[date] = None, rows: Optional[List[Dict]] = None) -> Dict:
    today = today or date.today()
    if rows is None:
        rows = _journal_rows() or _exit_rows()
    end = today + timedelta(days=1)
    return {"last_30d": _window(rows, today - timedelta(days=29), end),
            "previous_30d": _window(rows, today - timedelta(days=59), today - timedelta(days=29))}


def agent_scorecard(today: Optional[date] = None, registry_path: Optional[str] = None,
                    study_glob: str = STUDY_GLOB) -> Dict:
    today = today or date.today()
    exps = governor.load_registry(registry_path)
    late = governor.overdue(exps, today)
    decided = [e for e in exps if e.get("decision") in governor.FINAL_DECISIONS]
    validated_net_of_shuffle = None
    studies = sorted(glob.glob(study_glob))
    if studies:
        try:
            s = json.load(open(studies[-1], encoding="utf-8")).get("search", {})
            shuffled = s.get("shuffled_validated") or [0]
            validated_net_of_shuffle = int(s.get("real_validated", 0)) - max(shuffled)
        except Exception:
            pass
    return {"experiments": len(exps), "decided": len(decided), "waiting": len(exps) - len(decided),
            "overdue": len(late), "record_problems": len(governor.validate(exps)),
            "intraday_rules_validated_minus_shuffled": validated_net_of_shuffle}


def record_scorecard(today: Optional[date] = None, path: str = OUT_PATH, **kw) -> Dict:
    """Append one line per calendar day (idempotent). Never raises."""
    try:
        today = today or date.today()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    if f'"date": "{today.isoformat()}"' in line:
                        return {"status": "ALREADY_RECORDED"}
        row = {"date": today.isoformat(), "agent_intelligence": agent_scorecard(today, **kw),
               "trading": trading_scorecard(today)}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        t = row["trading"]
        log.info("[Scorecard] agents=%s | trades 30d=%s net=%s mean_r=%s vs prev=%s net=%s",
                 row["agent_intelligence"], t["last_30d"]["trades"], t["last_30d"]["net_pnl"], t["last_30d"]["mean_r"],
                 t["previous_30d"]["trades"], t["previous_30d"]["net_pnl"])
        return {"status": "OK", **row}
    except Exception as exc:
        log.warning("[Scorecard] failed: %s", exc)
        return {"status": "ERROR", "error": str(exc)}
