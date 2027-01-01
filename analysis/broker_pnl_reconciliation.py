"""Broker-vs-journal reconciliation (read-only).

The live journal (`data/live/live_orders.jsonl`) is what restart recovery and EOD learning read, but it is
written by this system, not by the exchange. An exit that was journaled and never executed (COALINDIA,
SBIN, TATACONSUM in Nov 2026) is a phantom close: it trains the learning modules on a trade that did not
happen. This module rebuilds realised P&L from the broker's own trade history (FIFO, gross of charges)
and compares it with the journal per day and per symbol.

It never places, cancels or edits anything, and never raises: a failure returns a status instead.
Output: `data/reconciliation/daily_summary.jsonl` (append-only, one line per run date).
"""
from __future__ import annotations

import json
import logging
import os
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

log = logging.getLogger(__name__)

_DIR = os.path.join("data", "reconciliation")
_JOURNAL = os.path.join("data", "live", "live_orders.jsonl")
TRUTH_PATH = os.path.join("data", "reconciliation", "trade_truth.json")
_CHARGES = ("stt", "sebiTax", "brokerageCharges", "serviceTax", "exchangeTransactionCharges", "stampDuty")
DP_CHARGE_INR = 14.75     # per delivery sale; billed separately, absent from the trade history
LOOKBACK_DAYS = 14
LIVE_START = date(2026, 9, 14)
# A day or symbol is flagged only when the gap is larger than modelled costs and rounding could explain.
PNL_TOLERANCE_INR = 25.0


def fifo_realised(trades: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Match broker fills FIFO (long and short) and return one row per closed slice.

    Each trade needs: symbol, side ("BUY"/"SELL"), qty, price, time (ISO string). Carry-in lots from
    before the window are simply unmatched, so the first sell of a symbol held before the window yields
    no row rather than a wrong one.
    """
    books: Dict[str, List[List[float]]] = defaultdict(list)   # symbol -> [[sign, qty, price], ...]
    out: List[Dict[str, Any]] = []
    for t in sorted(trades, key=lambda x: str(x.get("time"))):
        sym, qty, price = t["symbol"], int(t["qty"]), float(t["price"])
        sign = 1 if str(t["side"]).upper() == "BUY" else -1
        remaining = qty
        book = books[sym]
        while remaining and book and book[0][0] * sign < 0:
            lot = book[0]
            m = min(remaining, int(lot[1]))
            pnl = (price - lot[2]) * m if lot[0] > 0 else (lot[2] - price) * m
            out.append({"symbol": sym, "date": str(t["time"])[:10], "qty": m, "pnl": round(pnl, 2)})
            remaining -= m
            if m == int(lot[1]):
                book.pop(0)
            else:
                lot[1] -= m
        if remaining:
            book.append([sign, remaining, price])
    return out


def load_journal_closes(path: str = _JOURNAL, since: Optional[date] = None) -> List[Dict[str, Any]]:
    """CLOSE rows of the live journal, dated in IST."""
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                if '"CLOSE"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("event") != "CLOSE":
                    continue
                try:
                    ts = datetime.fromisoformat(r["timestamp"]) + timedelta(hours=5, minutes=30)
                except Exception:
                    continue
                d = ts.date()
                if since and d < since:
                    continue
                rows.append({"order_id": r.get("order_id"), "symbol": r.get("symbol"), "date": d.isoformat(),
                             "qty": int(r.get("quantity") or 0), "pnl": float(r.get("pnl") or 0.0),
                             "reason": r.get("reason"), "strategy": r.get("strategy"),
                             "direction": r.get("direction")})
    except FileNotFoundError:
        return []
    return rows


def compare(journal: List[Dict[str, Any]], broker_closes: List[Dict[str, Any]],
            broker_trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Per-day P&L gap and journal closes with no broker fill on the opposite side that day."""
    j_day: Dict[str, float] = defaultdict(float)
    b_day: Dict[str, float] = defaultdict(float)
    for r in journal:
        j_day[r["date"]] += r["pnl"]
    for r in broker_closes:
        b_day[r["date"]] += r["pnl"]

    fills = {(t["symbol"], str(t["time"])[:10], str(t["side"]).upper()) for t in broker_trades}
    phantom = []
    for r in journal:
        exit_side = "SELL" if str(r.get("direction")).upper() == "BUY" else "BUY"
        if (r["symbol"], r["date"], exit_side) not in fills:
            phantom.append({k: r[k] for k in ("order_id", "symbol", "date", "qty", "pnl", "reason", "strategy")})

    days = sorted(set(j_day) | set(b_day))
    per_day = [{"date": d, "journal_pnl": round(j_day.get(d, 0.0), 2), "broker_pnl": round(b_day.get(d, 0.0), 2),
                "gap": round(j_day.get(d, 0.0) - b_day.get(d, 0.0), 2)} for d in days]
    flagged = [x for x in per_day if abs(x["gap"]) > PNL_TOLERANCE_INR]
    return {"per_day": per_day, "days_flagged": flagged, "phantom_closes": phantom,
            "journal_total": round(sum(j_day.values()), 2), "broker_total": round(sum(b_day.values()), 2)}


def fetch_broker_trades(broker: Any, start: date, end: date, max_pages: int = 40) -> List[Dict[str, Any]]:
    """Normalised fills from Dhan's paged trade history (page index starts at 0)."""
    dhan = broker._dhan
    rows: List[Dict[str, Any]] = []
    for page in range(max_pages):
        resp = dhan.get_trade_history(start.isoformat(), end.isoformat(), page)
        part = resp.get("data", []) if isinstance(resp, dict) else []
        if not part:
            break
        rows.extend(part)
    out = []
    for t in rows:
        sym = t.get("customSymbol") or t.get("tradingSymbol")
        ts = str(t.get("exchangeTime") or t.get("createTime") or "")
        if not sym or not ts:
            continue
        out.append({"symbol": sym, "side": t.get("transactionType"), "qty": int(t.get("tradedQuantity") or 0),
                    "price": float(t.get("tradedPrice") or 0.0), "time": ts,
                    "order_id": str(t.get("orderId") or ""), "security_id": str(t.get("securityId") or ""),
                    "product": str(t.get("productType") or ""),
                    "charges": sum(float(t.get(k) or 0.0) for k in _CHARGES)})
    return out


def build_trade_truth(trades: Iterable[Dict[str, Any]], journal_path: str = _JOURNAL) -> Dict[str, Dict[str, Any]]:
    """What each journaled trade really earned: {order_id: {entry, exit, gross, charges, net, ...}}.

    Entry and exit are the broker's average fill prices and the charges are the ones it billed. Exits are
    matched by the journaled exit order id, else (older rows) by symbol, side, quantity and nearest time
    within a day, each broker order used once. A trade without both fills is left out, never estimated.
    """
    orders: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        o = orders.setdefault(t["order_id"], {"symbol": t["symbol"], "side": str(t["side"]).upper(), "qty": 0,
                                              "value": 0.0, "charges": 0.0, "time": t["time"],
                                              "product": t.get("product", "")})
        o["qty"] += t["qty"]
        o["value"] += t["qty"] * t["price"]
        o["charges"] += t.get("charges", 0.0)
        o["time"] = min(o["time"], t["time"])
    closes: Dict[str, Dict[str, Any]] = {}
    try:
        with open(journal_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if '"CLOSE"' not in line:
                    continue
                try:
                    r = json.loads(line)
                    if r.get("event") == "CLOSE":
                        stamp = datetime.fromisoformat(r.get("broker_exit_time") or r["timestamp"])
                        if stamp.tzinfo:
                            stamp = (stamp.astimezone(timezone.utc) + timedelta(hours=5, minutes=30)).replace(tzinfo=None)
                        closes.setdefault(str(r["order_id"]), dict(r, when=stamp))
                except (ValueError, KeyError):
                    continue
    except OSError:
        return {}
    used = set(closes) | {str(r.get("exit_order_id")) for r in closes.values() if r.get("exit_order_id")}
    truth: Dict[str, Dict[str, Any]] = {}
    for oid, r in sorted(closes.items(), key=lambda kv: kv[1]["when"]):
        entry = orders.get(oid)
        sign = 1 if str(r.get("direction")).upper() == "BUY" else -1
        qty = int(r.get("quantity") or 0)
        exit_id = str(r.get("exit_order_id") or "")
        exit_ = orders.get(exit_id)
        if exit_ is None:
            near = [(abs((datetime.fromisoformat(str(o["time"]).replace(" ", "T")[:19]) - r["when"]).total_seconds()), k)
                    for k, o in orders.items()
                    if k not in used and o["symbol"] == r.get("symbol") and o["qty"] == qty
                    and o["side"] == ("SELL" if sign > 0 else "BUY")]
            near = [x for x in near if x[0] < 86400]
            if near:
                exit_id = min(near)[1]
                exit_ = orders[exit_id]
        if entry is None or exit_ is None or not qty or entry["qty"] != qty or exit_["qty"] != qty:
            continue
        used.add(exit_id)
        p_in, p_out = entry["value"] / qty, exit_["value"] / qty
        delivery_sale = "CNC" in (entry["product"], exit_["product"]) and sign > 0
        charges = entry["charges"] + exit_["charges"] + (DP_CHARGE_INR if delivery_sale else 0.0)
        gross = (p_out - p_in) * qty * sign
        truth[oid] = {"symbol": r.get("symbol"), "qty": qty, "entry": round(p_in, 4), "exit": round(p_out, 4),
                      "exit_order_id": exit_id, "exit_date": str(exit_["time"])[:10], "gross": round(gross, 2),
                      "charges": round(charges, 2), "net": round(gross - charges, 2),
                      "journal_pnl": round(float(r.get("pnl") or 0.0), 2)}
    return truth


def load_trade_truth(path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Broker truth per order id; {} when it has not been built yet."""
    try:
        with open(path or TRUTH_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_trade_truth(new: Dict[str, Dict[str, Any]], path: str) -> Dict[str, Dict[str, Any]]:
    merged = {**load_trade_truth(path), **new}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(merged, fh, indent=0)
    os.replace(tmp, path)
    return merged


def resolve_symbols(trades: List[Dict[str, Any]], journal_path: str = _JOURNAL) -> List[Dict[str, Any]]:
    """Replace Dhan's company name (customSymbol, e.g. 'KEC International') with the trading symbol.

    securityId -> symbol is learned from the journal (an entry order's id is the broker's orderId) and
    from the static security map; fills whose security cannot be resolved keep the company name and
    are returned under `unresolved` by the caller's comparison (they never match a journal row).
    """
    sid_to_sym: Dict[str, str] = {}
    try:
        from data_feeds.dhan_feed import DHAN_SECURITY_MAP
        for sym, meta in DHAN_SECURITY_MAP.items():
            sid_to_sym[str(meta.get("security_id"))] = sym
    except Exception:
        pass
    oid_to_sym: Dict[str, str] = {}
    try:
        with open(journal_path, "r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("order_id") and r.get("symbol"):
                    oid_to_sym[str(r["order_id"])] = r["symbol"]
                if r.get("broker_order_id") and r.get("symbol"):
                    oid_to_sym[str(r["broker_order_id"])] = r["symbol"]
    except FileNotFoundError:
        pass
    for t in trades:
        sym = oid_to_sym.get(t.get("order_id", ""))
        if sym and t.get("security_id"):
            sid_to_sym[t["security_id"]] = sym
    resolved = []
    for t in trades:
        sym = sid_to_sym.get(t.get("security_id", ""))
        resolved.append(dict(t, symbol=sym) if sym else dict(t, unresolved=True))
    return resolved


def run_daily_reconciliation(broker: Any, today: Optional[date] = None, out_dir: str = _DIR,
                             journal_path: str = _JOURNAL) -> Dict[str, Any]:
    """Compare the last LOOKBACK_DAYS of journal closes with the broker's fills. Never raises."""
    today = today or date.today()
    try:
        if broker is None or not hasattr(broker, "_dhan"):
            return {"status": "NO_BROKER"}
        start = today - timedelta(days=LOOKBACK_DAYS)
        truth_path = os.path.join(out_dir, os.path.basename(TRUTH_PATH))
        since = start - timedelta(days=60)
        if not load_trade_truth(truth_path):
            since = min(since, LIVE_START)               # first build covers the whole live history
        trades = resolve_symbols(fetch_broker_trades(broker, since, today), journal_path)
        unresolved = sorted({t["symbol"] for t in trades if t.get("unresolved")})
        trades = [t for t in trades if not t.get("unresolved")]   # earlier buys feed the FIFO
        # Dhan's trade history lags same-day fills, so today is compared on tomorrow's run.
        cutoff = today.isoformat()
        broker_closes = [c for c in fifo_realised(trades) if start.isoformat() <= c["date"] < cutoff]
        journal = [j for j in load_journal_closes(journal_path, since=start) if j["date"] < cutoff]
        result = compare(journal, broker_closes,
                         [t for t in trades if start.isoformat() <= str(t["time"])[:10] < cutoff])
        result.update({"status": "OK", "date": today.isoformat(), "window_days": LOOKBACK_DAYS,
                       "broker_fills": len(trades), "journal_closes": len(journal),
                       "unresolved_symbols": unresolved})
        os.makedirs(out_dir, exist_ok=True)
        truth = _save_trade_truth(build_trade_truth(trades, journal_path), truth_path)
        recent = {k: v for k, v in truth.items() if v["exit_date"] >= start.isoformat()}
        result["trades_matched"] = len(recent)
        result["true_net"] = round(sum(v["net"] for v in recent.values()), 2)
        result["trade_gaps"] = [{"order_id": k, "symbol": v["symbol"], "journal": v["journal_pnl"], "true": v["net"]}
                                for k, v in recent.items() if abs(v["journal_pnl"] - v["net"]) > PNL_TOLERANCE_INR]
        path = os.path.join(out_dir, "daily_summary.jsonl")
        previous = get_latest_summary(out_dir) or {}
        seen = {p.get("order_id") for p in previous.get("phantom_closes", [])}
        result["new_phantoms"] = [p for p in result["phantom_closes"] if p["order_id"] not in seen]
        if not _already_written(path, today.isoformat()):
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({k: result[k] for k in
                                     ("date", "window_days", "journal_total", "broker_total", "days_flagged",
                                      "phantom_closes", "broker_fills", "journal_closes",
                                      "trades_matched", "true_net", "trade_gaps",
                                      "unresolved_symbols")}) + "\n")
        return result
    except Exception as exc:
        log.warning("[BrokerReconciliation] failed (non-critical): %s", exc)
        return {"status": "ERROR", "error": str(exc)}


def _already_written(path: str, day: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return any(f'"date": "{day}"' in line for line in fh)
    except FileNotFoundError:
        return False


def get_latest_summary(out_dir: str = _DIR) -> Optional[Dict[str, Any]]:
    try:
        with open(os.path.join(out_dir, "daily_summary.jsonl"), "r", encoding="utf-8") as fh:
            lines = [ln for ln in fh if ln.strip()]
        return json.loads(lines[-1]) if lines else None
    except Exception:
        return None
