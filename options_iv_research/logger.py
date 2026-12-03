"""Option implied-volatility versus realised-move research ledger (read-only, never trades).

Question: size of move is predictable, direction is not.  A long straddle profits from size
without direction, but only if options under-price the move that follows.  This ledger logs the
ATM straddle price and implied vol for a liquid F&O set every trading day and later resolves it
against the realised move to expiry, so the question can be answered with data instead of opinion.

Pre-registered analysis (written before any resolved data exists):
  primary sample   one snapshot per (symbol, expiry): the earliest with 20 <= DTE <= 30
  H0 (all)         mean return on premium of a long ATM straddle held to expiry, net of the
                   ask-side entry cost and a 1% exit/charges allowance
  H1 (subset)      the same when IV/RV20 <= 0.9 and ATR rank >= 0.7 (cheap options on a name
                   that is already moving more than usual), the one subset fixed in advance
  PROMOTE_CANDIDATE  H1 n >= 40, mean >= +10% of premium, expiry-cycle-clustered t >= 2
  FAIL               overall n >= 120 and both H0 and H1 means <= 0
  otherwise          COLLECTING
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import time
from datetime import date, datetime
from typing import Callable, Dict, List, Optional

log = logging.getLogger(__name__)

OUT_DIR = os.path.join("data", "options_iv_research")
DB_PATH = os.path.join("data", "market_behavior.db")
DTE_TARGET = 25
CHAIN_SLEEP_S = 3.2          # Dhan option-chain endpoint allows one request per 3 seconds
EXIT_CHARGE_PCT = 0.01       # of premium, covers exit-side charges
PRIMARY_DTE = (20, 30)
H1_IV_RV_MAX = 0.9
H1_ATR_RANK_MIN = 0.7
MIN_N_H1 = 40
MIN_N_ALL = 120
PROMOTE_MEAN = 0.10

UNIVERSE = [
    "NIFTY", "BANKNIFTY",
    "RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN", "ITC", "AXISBANK", "KOTAKBANK", "LT",
    "BAJFINANCE", "BHARTIARTL", "MARUTI", "TATASTEEL", "WIPRO", "HCLTECH", "SUNPHARMA", "ONGC", "COALINDIA",
    "NTPC", "TITAN", "HINDALCO", "JSWSTEEL", "ADANIGREEN", "ADANIENT", "VEDL", "IDEA", "DLF", "PNB",
    "BANKBARODA", "ETERNAL", "TATAMOTORS", "TVSMOTOR", "HEROMOTOCO", "SBILIFE", "GAIL", "BPCL", "INDUSINDBK",
]
_INDEX_TICKER = {"NIFTY": "^NSEI", "BANKNIFTY": "^NSEBANK"}


def _read(path: str) -> List[Dict]:
    out: List[Dict] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def _append(path: str, rows: List[Dict]) -> None:
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def _closes(con: sqlite3.Connection, symbol: str, upto: str, n: int) -> List[float]:
    tick = _INDEX_TICKER.get(symbol, symbol + ".NS")
    rows = con.execute("SELECT close FROM ohlcv_daily WHERE symbol=? AND trade_date<=? ORDER BY trade_date DESC LIMIT ?",
                       (tick, upto, n)).fetchall()
    return [float(r[0]) for r in reversed(rows) if r[0]]


def price_context(symbol: str, today: str, db_path: str = DB_PATH) -> Dict[str, Optional[float]]:
    """Realised vol, ATR rank and recent returns from daily bars up to and including `today`."""
    ctx: Dict[str, Optional[float]] = {"rv20": None, "rv60": None, "atr_rank": None, "ret5": None, "ret20": None}
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            c = _closes(con, symbol, today, 280)
        finally:
            con.close()
        if len(c) < 62:
            return ctx
        lr = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]

        def rv(k: int) -> float:
            w = lr[-k:]
            m = sum(w) / len(w)
            return math.sqrt(sum((x - m) ** 2 for x in w) / (len(w) - 1)) * math.sqrt(252) * 100

        ctx["rv20"], ctx["rv60"] = round(rv(20), 2), round(rv(60), 2)
        # ATR proxy from closes only (mean absolute daily move over 14 days) ranked within the own history
        am = [abs(x) for x in lr]
        cur = sum(am[-14:]) / 14
        hist = [sum(am[i - 14:i]) / 14 for i in range(14, len(am) + 1)]
        ctx["atr_rank"] = round(sum(1 for h in hist if h <= cur) / len(hist), 3)
        ctx["ret5"], ctx["ret20"] = round(c[-1] / c[-6] - 1, 4), round(c[-1] / c[-21] - 1, 4)
    except Exception:
        log.debug("[OptionsIV] price context failed for %s", symbol, exc_info=True)
    return ctx


def snapshot_from_chain(chain, today: str, ctx: Dict) -> Optional[Dict]:
    """One ATM-straddle record from an OptionsChain, or None when the chain is unusable."""
    try:
        strikes = sorted({c.strike for c in chain.contracts})
        if not strikes or chain.spot_price <= 0:
            return None
        k = min(strikes, key=lambda s: abs(s - chain.spot_price))
        ce = next((c for c in chain.contracts if c.strike == k and c.option_type == "CE"), None)
        pe = next((c for c in chain.contracts if c.strike == k and c.option_type == "PE"), None)
        if ce is None or pe is None or ce.ltp <= 0 or pe.ltp <= 0 or ce.iv <= 0 or pe.iv <= 0:
            return None
        dte = (date.fromisoformat(chain.expiry) - date.fromisoformat(today)).days
        if dte <= 0:
            return None
        ce_ask = ce.ask if ce.ask > 0 else ce.ltp
        pe_ask = pe.ask if pe.ask > 0 else pe.ltp
        atm_iv = (ce.iv + pe.iv) / 2
        return {"date": today, "symbol": chain.underlying, "spot": chain.spot_price, "expiry": chain.expiry, "dte": dte,
                "strike": k, "ce_ltp": ce.ltp, "pe_ltp": pe.ltp, "ce_ask": ce_ask, "pe_ask": pe_ask,
                "ce_bid": ce.bid, "pe_bid": pe.bid, "ce_iv": round(ce.iv, 2), "pe_iv": round(pe.iv, 2),
                "atm_iv": round(atm_iv, 2), "oi_ce": ce.oi, "oi_pe": pe.oi, "pcr": chain.pcr,
                "straddle_pct": round((ce.ltp + pe.ltp) / chain.spot_price, 5),
                "iv_move_pct": round(atm_iv / 100 * math.sqrt(dte / 365), 5),
                **ctx, "iv_rv20": round(atm_iv / ctx["rv20"], 3) if ctx.get("rv20") else None}
    except Exception:
        log.debug("[OptionsIV] snapshot failed", exc_info=True)
        return None


def run_daily_snapshot(dhan, today: Optional[str] = None, out_dir: str = OUT_DIR, db_path: str = DB_PATH,
                       symbols: Optional[List[str]] = None, sleep: Callable[[float], None] = time.sleep) -> Dict:
    """Snapshot each symbol once per date (idempotent). Never raises."""
    try:
        today = today or date.today().isoformat()
        path = os.path.join(out_dir, "iv_snapshots.jsonl")
        have = {(r["date"], r["symbol"]) for r in _read(path)}
        rows, none = [], 0
        for sym in symbols or UNIVERSE:
            if (today, sym) in have:
                continue
            try:
                chain = dhan.get_options_chain(sym, dte_target=DTE_TARGET)
            except Exception:
                chain = None
            rec = snapshot_from_chain(chain, today, price_context(sym, today, db_path)) if chain else None
            if rec:
                rows.append(rec)
            else:
                none += 1
            sleep(CHAIN_SLEEP_S)
        _append(path, rows)
        return {"status": "OK", "date": today, "recorded": len(rows), "no_chain": none}
    except Exception as exc:
        log.warning("[OptionsIV] snapshot run failed: %s", exc)
        return {"status": "ERROR", "error": str(exc)}


def resolve_snapshot(rec: Dict, close_on_expiry: float) -> Dict:
    """Realised result of a long ATM straddle held to expiry."""
    spot0, k = float(rec["spot"]), float(rec["strike"])
    premium = float(rec["ce_ask"]) + float(rec["pe_ask"])
    payoff = abs(close_on_expiry - k)
    net = payoff - premium - EXIT_CHARGE_PCT * premium
    realised = abs(close_on_expiry / spot0 - 1)
    return {"date": rec["date"], "symbol": rec["symbol"], "expiry": rec["expiry"], "dte": rec["dte"],
            "close_on_expiry": close_on_expiry, "realised_move_pct": round(realised, 5),
            "straddle_pct": rec["straddle_pct"], "realised_over_straddle": round(realised / rec["straddle_pct"], 3),
            "return_on_premium": round(net / premium, 4), "iv_rv20": rec.get("iv_rv20"), "atr_rank": rec.get("atr_rank")}


def resolve_matured(out_dir: str = OUT_DIR, db_path: str = DB_PATH) -> Dict:
    """Resolve every snapshot whose expiry has a daily close. Never raises."""
    try:
        snaps = _read(os.path.join(out_dir, "iv_snapshots.jsonl"))
        res_path = os.path.join(out_dir, "iv_results.jsonl")
        done = {(r["date"], r["symbol"]) for r in _read(res_path)}
        today = date.today().isoformat()
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        out = []
        try:
            for s in snaps:
                if (s["date"], s["symbol"]) in done or s["expiry"] >= today:
                    continue
                tick = _INDEX_TICKER.get(s["symbol"], s["symbol"] + ".NS")
                row = con.execute("SELECT close FROM ohlcv_daily WHERE symbol=? AND trade_date<=? AND trade_date>=date(?, '-4 day') "
                                  "ORDER BY trade_date DESC LIMIT 1", (tick, s["expiry"], s["expiry"])).fetchone()
                if row and row[0]:
                    out.append(resolve_snapshot(s, float(row[0])))
        finally:
            con.close()
        _append(res_path, out)
        return {"status": "OK", "resolved": len(out)}
    except Exception as exc:
        log.warning("[OptionsIV] resolve failed: %s", exc)
        return {"status": "ERROR", "error": str(exc)}


def _cluster_t(rows: List[Dict], key: str = "return_on_premium") -> Optional[float]:
    """t-statistic clustering by expiry (symbols expiring together are not independent)."""
    by: Dict[str, List[float]] = {}
    for r in rows:
        by.setdefault(r["expiry"], []).append(r[key])
    means = [sum(v) / len(v) for v in by.values()]
    if len(means) < 3:
        return None
    m = sum(means) / len(means)
    sd = math.sqrt(sum((x - m) ** 2 for x in means) / (len(means) - 1))
    return round(m / (sd / math.sqrt(len(means))), 2) if sd > 0 else None


def _primary(rows: List[Dict]) -> List[Dict]:
    """One resolved row per (symbol, expiry): the earliest with DTE inside the primary window."""
    best: Dict[tuple, Dict] = {}
    for r in sorted(rows, key=lambda x: x["date"]):
        if PRIMARY_DTE[0] <= r["dte"] <= PRIMARY_DTE[1]:
            best.setdefault((r["symbol"], r["expiry"]), r)
    return list(best.values())


def summary(out_dir: str = OUT_DIR) -> Dict:
    rows = _primary(_read(os.path.join(out_dir, "iv_results.jsonl")))
    n = len(rows)
    out: Dict = {"snapshots": len(_read(os.path.join(out_dir, "iv_snapshots.jsonl"))), "primary_resolved": n,
                 "min_all": MIN_N_ALL, "min_h1": MIN_N_H1}
    if n == 0:
        out["verdict"] = "COLLECTING"
        return out
    mean_all = sum(r["return_on_premium"] for r in rows) / n
    h1 = [r for r in rows if r.get("iv_rv20") is not None and r["iv_rv20"] <= H1_IV_RV_MAX
          and r.get("atr_rank") is not None and r["atr_rank"] >= H1_ATR_RANK_MIN]
    mean_h1 = sum(r["return_on_premium"] for r in h1) / len(h1) if h1 else None
    out.update(mean_return_all=round(mean_all, 4), t_all=_cluster_t(rows),
               realised_over_straddle=round(sum(r["realised_over_straddle"] for r in rows) / n, 3),
               h1_n=len(h1), mean_return_h1=round(mean_h1, 4) if mean_h1 is not None else None,
               t_h1=_cluster_t(h1) if h1 else None)
    if len(h1) >= MIN_N_H1 and mean_h1 >= PROMOTE_MEAN and (out["t_h1"] or 0) >= 2:
        out["verdict"] = "PROMOTE_CANDIDATE"
    elif n >= MIN_N_ALL and mean_all <= 0 and (mean_h1 is None or mean_h1 <= 0):
        out["verdict"] = "FAIL"
    else:
        out["verdict"] = "COLLECTING"
    return out
