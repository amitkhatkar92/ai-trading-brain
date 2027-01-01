"""KDA position review: does the reason for holding a stock still stand?

Until 2027-01-01 KDA decided only at entry. KNOWLEDGE_EXIT and THESIS_INVALIDATED were labels nobody read, and
every exit was a fixed rule (early loss, breakeven, trailing, a 3-7 session clock). This module gives KDA the
rest of the trade: each evening it re-judges every open carry position and answers HOLD or EXIT with reasons.

The thesis of a carry BUY is leadership: the stock is among the strongest by 12-1 month momentum. It is broken
when one of two things is observed (11.5 years, top-300 by traded value at each date, next-open trades, 0.45%
round trip; details in research_governance/lessons.json L-2027-01-01-08..12):

  SHOCK_DAY        a fall of more than 1 ATR on more than twice normal volume. Followed by 0.5-1.9% further
                   underperformance over 10-20 sessions, same sign in 9-12 of 12 years.
  LEADERSHIP_LOST  the momentum rank fell below 0.60.

Time is not a reason to sell or to hold. Evidence that did NOT predict further losses, and is therefore shown but
never acts alone: a slow drift down, a new 20-day low, low RSI, lagging the market for a week, and a close below
the 50-day average (weaker on average, but selling on it cut winners and halved the result). Selling part of a
position was not better than selling all or none of it, and doubles the fixed fee, so REDUCE is never returned.

Authority (config.KDA_POSITION_AUTHORITY): "shadow" records and scores the decisions; "live" lets them manage
carry positions. The hard stop is enforced in both. Shadow evidence is a paired book: the same real entries under
today's exit rules and under this one.

Learning: every evening each exit reason is re-tested on the last year of prices, and one that is clearly wrong
(flagged stocks went on to beat their peers) stops acting until it is right again.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from knowledge_authority.kda_models import KDADecision
from utils import get_logger

log = get_logger(__name__)

DATA_DIR = os.path.join("data", "kda_lifecycle")
DB_PATH = os.path.join("data", "market_behavior.db")
RANK_FLOOR = 0.60             # below this the stock is no longer a leader
ENTRY_RANK = 0.80             # == config.CARRY_MIN_MOMENTUM_PCT, the entry side of the same thesis
SHOCK_ATR, SHOCK_VOLUME = 1.0, 2.0
STOP_ATR = 1.5                # the live initial stop
COST = 0.0045                 # round trip at the live ticket size
SLOTS = 5
MIN_STOCKS = 300              # sessions with fewer stocks are not evidence
STEP = 0.30                   # a one-day move beyond this is a split or demerger, not a return
REVIEW_MAX_AGE_DAYS = 5       # an older review no longer manages a position; the fixed rules take over
MIN_BLOCKS, BLOCK = 8, 5      # forward verdict: at least 8 five-session blocks
# How long positions lasted under this rule, sessions (25th / 50th / 75th percentile). An expectation, not a limit.
EXPECTED_SESSIONS = {"if_stopped_included": [3, 13, 42], "if_thesis_survives_entry": [24, 52, 109]}

HOLD, EXIT, WAIT = (KDADecision.KNOWLEDGE_HOLD.value, KDADecision.KNOWLEDGE_EXIT.value, KDADecision.KNOWLEDGE_WAIT.value)
SHOCK_DAY, LEADERSHIP_LOST = "SHOCK_DAY", "LEADERSHIP_LOST"


def _bare(symbol: str) -> str:
    return str(symbol).replace(".NS", "")


def _path(name: str, data_dir: Optional[str]) -> str:
    return os.path.join(data_dir or DATA_DIR, name)


def _read_lines(path: str) -> List[Dict[str, Any]]:
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def _append(path: str, rows: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in rows)


def _write_json(path: str, value: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(value, fh, indent=1)
    os.replace(path + ".tmp", path)


# ── evidence ────────────────────────────────────────────────────────────────
class Evidence:
    """Everything the review looks at, for every stock and session in the price store."""

    def __init__(self, bars: Any):
        import numpy as np
        import pandas as pd
        bars = bars[(bars.v > 0) & (bars.c > 0)]
        P = {k: bars.pivot_table(index="d", columns="s", values=k, aggfunc="last").astype("float32") for k in "ohlcv"}
        full = P["c"].notna().sum(axis=1)
        full = full[full >= MIN_STOCKS]
        if len(full) > 1 and full.iloc[-1] < 0.6 * full.iloc[-2]:
            full = full.iloc[:-1]                                         # the last session is still loading
        days = full.index
        O, H, L, C, V = (P[k].loc[days] for k in "ohlcv")
        prev = C.ffill().shift()
        ret = C / prev - 1
        self.step = ((ret.abs() > STEP) | ((O / prev - 1).abs() > STEP)).fillna(False)
        tr = np.maximum(np.maximum((H - L).values, (H - prev).abs().values), (L - prev).abs().values)
        self.atr = (pd.DataFrame(tr, C.index, C.columns).rolling(14, min_periods=10).mean() / C)
        momentum = (C.shift(21) / C.shift(250) - 1).where(~(self.step.astype("float32").rolling(251, min_periods=1).max() > 0))
        value = (C * V).rolling(20, min_periods=15).mean() / 1e7
        self.liquid = C.notna() & momentum.notna() & (value >= 5) & (value.rank(axis=1, ascending=False) <= 300)
        rank = np.full(C.shape, np.nan, dtype="float32")
        ref, value_of = momentum.where(self.liquid).values, momentum.values
        for i in range(len(C)):                                           # place every stock in the liquid distribution
            r = np.sort(ref[i][~np.isnan(ref[i])])
            if len(r) >= 100:
                m = value_of[i]
                rank[i] = np.where(np.isnan(m), np.nan, np.searchsorted(r, m, side="right") / len(r))
        self.rank = pd.DataFrame(rank, C.index, C.columns)
        self.move = ret / self.atr.shift()
        self.volume_ratio = V / V.rolling(20, min_periods=15).mean().shift()
        self.shock = (self.move < -SHOCK_ATR) & (self.volume_ratio > SHOCK_VOLUME) & ~self.step
        self.vs_50d = C / C.rolling(50, min_periods=40).mean() - 1
        self.O, self.H, self.L, self.C, self.ret = O, H, L, C, ret
        self.days = list(C.index)
        self.column = {_bare(s): i for i, s in enumerate(C.columns)}

    @classmethod
    def load(cls, db_path: str = DB_PATH, sessions: int = 560) -> "Evidence":
        import pandas as pd
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            first = con.execute("SELECT MIN(d) FROM (SELECT DISTINCT trade_date d FROM ohlcv_daily ORDER BY d DESC LIMIT ?)",
                                (sessions,)).fetchone()[0]
            bars = pd.read_sql_query("SELECT symbol s, trade_date d, open o, high h, low l, close c, volume v FROM ohlcv_daily "
                                     "WHERE symbol NOT LIKE '^%' AND trade_date >= ?", con, params=(first,))
        finally:
            con.close()
        return cls(bars)

    def at(self, symbol: str, i: int) -> Optional[Dict[str, Any]]:
        k = self.column.get(_bare(symbol))
        if k is None or self.C.values[i, k] != self.C.values[i, k]:
            return None
        g = lambda f: None if f.values[i, k] != f.values[i, k] else round(float(f.values[i, k]), 4)
        return {"momentum_rank": g(self.rank), "move_atr": g(self.move), "volume_ratio": g(self.volume_ratio),
                "shock": bool(self.shock.values[i, k]), "vs_50d_avg": g(self.vs_50d), "atr_pct": g(self.atr), "close": g(self.C)}


def judge(evidence: Optional[Dict[str, Any]], suspended: Any = ()) -> Dict[str, Any]:
    """The decision on one position from one session's evidence."""
    if not evidence or evidence.get("momentum_rank") is None and not evidence.get("shock"):
        return {"decision": WAIT, "reasons": ["NO_EVIDENCE"], "watch": []}
    rank, reasons, watch = evidence.get("momentum_rank"), [], []
    if evidence["shock"]:
        (watch if SHOCK_DAY in suspended else reasons).append(SHOCK_DAY)
    if rank is not None and rank < RANK_FLOOR:
        (watch if LEADERSHIP_LOST in suspended else reasons).append(LEADERSHIP_LOST)
    if (evidence.get("vs_50d_avg") or 0) < 0:
        watch.append("BELOW_50D_AVERAGE")
    return {"decision": EXIT if reasons else HOLD, "reasons": reasons or ["LEADERSHIP_INTACT"], "watch": watch}


def calibrate(ev: Evidence, sessions: int = 250, ahead: int = 10) -> Dict[str, Any]:
    """Re-test each exit reason on recent prices: excess of flagged stocks over unflagged strong ones, next-open
    entry, `ahead` sessions, sampled so windows do not overlap. Suspended only when flagged stocks clearly won."""
    import numpy as np
    from research_governance.evidence_policy import GOOD, mean_verdict
    was_strong = (ev.rank.rolling(20, min_periods=1).max() >= ENTRY_RANK) & ev.liquid
    fwd = ev.C.ffill().shift(-ahead) / ev.O.shift(-1) - 1
    fwd = fwd.where(~(ev.step.iloc[::-1].astype("float32").rolling(ahead, min_periods=1).max().iloc[::-1].shift(-1) > 0))
    peers = fwd.where(was_strong & ~ev.shock & (ev.rank >= RANK_FLOOR)).mean(axis=1)
    out: Dict[str, Any] = {}
    for name, flag in ((SHOCK_DAY, was_strong & ev.shock), (LEADERSHIP_LOST, ev.liquid & (ev.rank < RANK_FLOOR))):
        daily = (fwd.where(flag).mean(axis=1) - peers).iloc[-sessions - ahead - 1:-ahead - 1]
        n = len(daily) // ahead
        blocks = [x for x in (daily.iloc[i * ahead:(i + 1) * ahead].mean() for i in range(n)) if x == x]
        verdict = mean_verdict(blocks, 0.0, 10)
        out[name] = {"excess_pct": round(float(np.mean(blocks)) * 100, 2) if blocks else None, "windows": len(blocks),
                     "verdict_for_holding": verdict, "suspended": verdict == GOOD}
    return out


# ── reviews of the real positions ───────────────────────────────────────────
def manageable(order: Any) -> bool:
    """Long delivery positions of the carry lane. The engine and the momentum sleeve have their own tested rules."""
    from positional_research.momentum_sleeve import STRATEGY_NAME as SLEEVE
    return (getattr(order, "direction", "") == "BUY" and getattr(order, "product_type", "") == "CNC"
            and getattr(order, "strategy", "") not in (SLEEVE, "Selection_Engine", "ORPHAN_ADOPTED"))


def review_positions(orders: List[Any], ev: Evidence, suspended: Any = (), data_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    """One row per open long delivery position for the last session in the store; idempotent per day and order."""
    path, day, i = _path("reviews.jsonl", data_dir), ev.days[-1], len(ev.days) - 1
    done = {(r["date"], r["order_id"]) for r in _read_lines(path)}
    rows = []
    for o in orders:
        if getattr(o, "direction", "") != "BUY" or getattr(o, "product_type", "") != "CNC" or (day, o.order_id) in done:
            continue
        e = ev.at(o.symbol, i)
        entered = o.placed_at.date().isoformat() if getattr(o, "placed_at", None) else day
        entry = float(getattr(o, "actual_fill_price", 0) or o.entry_price)
        rows.append({"date": day, "order_id": o.order_id, "symbol": _bare(o.symbol), "strategy": o.strategy,
                     "managed_lane": manageable(o), "sessions_held": sum(d > entered for d in ev.days),
                     "return_pct": round((e["close"] / entry - 1) * 100, 2) if e and entry else None,
                     **judge(e, suspended), "evidence": e})
    if rows:
        _append(path, rows)
    return rows


def score_reviews(ev: Evidence, data_dir: Optional[str] = None, ahead: int = 5) -> Dict[str, Any]:
    """Were the calls right? Excess return over the liquid universe after each HOLD and each EXIT."""
    import numpy as np
    at = {d: i for i, d in enumerate(ev.days)}
    got: Dict[str, List[float]] = {HOLD: [], EXIT: []}
    for r in _read_lines(_path("reviews.jsonl", data_dir)):
        i, k = at.get(r["date"]), ev.column.get(r["symbol"])
        if i is None or k is None or i + ahead >= len(ev.days) or r["decision"] not in got:
            continue
        w = slice(i + 1, i + ahead + 1)
        if ev.step.values[w, k].any():
            continue
        move = ev.C.values[i + ahead] / ev.O.values[i + 1] - 1
        x = move[k] - np.nanmean(move[ev.liquid.values[i]])
        if x == x:
            got[r["decision"]].append(float(x))
    return {k: {"n": len(v), "excess_pct": round(float(np.mean(v)) * 100, 2) if v else None} for k, v in got.items()}


# ── the two books ───────────────────────────────────────────────────────────
def log_entries(signals: List[Any], data_dir: Optional[str] = None, today: Optional[str] = None) -> int:
    """Carry BUYs that passed every KDA entry gate today. Both books are fed from this list. Never raises."""
    try:
        today = today or date.today().isoformat()
        path = _path("entries.jsonl", data_dir)
        done = {(r["date"], r["symbol"]) for r in _read_lines(path)}
        rows = []
        for s in signals:
            if (getattr(s.direction, "value", s.direction) != "BUY" or getattr(s.signal_type, "value", s.signal_type) != "equity"
                    or getattr(s, "selection_engine", False) or getattr(s, "positional_sleeve", False)
                    or (today, _bare(s.symbol)) in done):
                continue
            done.add((today, _bare(s.symbol)))
            rows.append({"date": today, "symbol": _bare(s.symbol), "momentum_pct": getattr(s, "momentum_pct", None),
                         "price": float(getattr(s, "entry_price", 0) or 0), "strategy": getattr(s, "strategy_name", "")})
        if rows:
            _append(path, rows)
        return len(rows)
    except Exception as exc:
        log.debug("[KDALifecycle] entries not logged: %s", exc)
        return 0


def _fixed_rules(p: Dict[str, float], o: float, h: float, l: float) -> Optional[tuple]:
    """Today's live exits on a daily bar: stop, early loss at half the risk, 2.5R target, breakeven at 1R, trail at 2R."""
    e, R = p["px"], p["risk"]
    if l <= p["stop"]:
        return min(p["stop"], o), "STOP_HIT"
    if p["peak"] < 0.5 and l <= e - 0.5 * R and p["stop"] < e:
        return min(e - 0.5 * R, o), "EARLY_LOSS"
    if h >= e + 2.5 * R:
        return max(e + 2.5 * R, o), "TARGET_HIT"
    p["peak"] = max(p["peak"], (h - e) / R)
    if p["peak"] >= 2:
        p["stop"] = max(p["stop"], h - R)
    elif p["peak"] >= 1:
        p["stop"] = max(p["stop"], e)
    return None


def _stop_only(p: Dict[str, float], o: float, h: float, l: float) -> Optional[tuple]:
    return (min(p["stop"], o), "STOP_HIT") if l <= p["stop"] else None


def run_book(ev: Evidence, entries: Dict[str, List[str]], intraday: Callable, at_close: Callable, slots: int = SLOTS) -> Dict[str, Any]:
    """Equal-weight book: entries known on a day are bought at the next open, close decisions are sold at the next open."""
    O, H, L, C, A, step = ev.O.values, ev.H.values, ev.L.values, ev.C.ffill().values, ev.atr.values, ev.step.values
    first = next((i for i, d in enumerate(ev.days) if d in entries), None)
    if first is None:
        return {"days": [], "equity": [], "trades": []}
    held: List[Dict[str, Any]] = []
    equity, curve, trades = 1.0, [1.0], []

    def close(p, price, t, why):
        nonlocal equity
        price = float(price)
        equity += p["v"] * (price / p["last"] - 1) - p["v"] * price / p["last"] * COST / 2
        trades.append({"symbol": p["s"], "entered": ev.days[p["t"]], "left": ev.days[t], "why": why,
                       "sessions": t - p["t"], "net_pct": round((price / p["px"] - 1 - COST) * 100, 2)})

    for t in range(first + 1, len(ev.days)):
        staying = []
        for p in held:
            price = O[t, p["k"]]
            if p["sell"]:
                close(p, price if price == price else p["last"], t, p["sell"])
            else:
                staying.append(p)
        held = staying
        names = {p["s"] for p in held}
        for s in entries.get(ev.days[t - 1], []):
            k = ev.column.get(s)
            if len(held) >= slots or k is None or s in names or not (O[t, k] > 0 and A[t - 1, k] > 0) or step[t, k]:
                continue
            risk = min(max(STOP_ATR * float(A[t - 1, k]), 0.01), 0.12) * float(O[t, k])
            v = equity / slots
            equity -= v * COST / 2
            held.append({"s": s, "k": k, "t": t, "px": float(O[t, k]), "last": float(O[t, k]), "v": v, "risk": risk,
                         "stop": float(O[t, k]) - risk, "peak": 0.0, "sell": ""})
            names.add(s)
        staying = []
        for p in held:
            k = p["k"]
            if step[t, k]:                                    # unadjusted split: leave at the last good price
                close(p, p["last"], t, "PRICE_STEP")
                continue
            if O[t, k] != O[t, k]:
                staying.append(p)
                continue
            hit = intraday(p, float(O[t, k]) if t != p["t"] else p["px"], float(H[t, k]), float(L[t, k]))
            if hit:
                close(p, hit[0], t, hit[1])
                continue
            c = float(C[t, k])
            equity += p["v"] * (c / p["last"] - 1)
            p["v"] *= c / p["last"]
            p["last"] = c
            p["sell"] = at_close(p, t) or ""
            staying.append(p)
        held = staying
        curve.append(equity)
    return {"days": ev.days[first:], "equity": curve, "trades": trades,
            "open": [{"symbol": p["s"], "entered": ev.days[p["t"]], "return_pct": round((p["last"] / p["px"] - 1) * 100, 2)} for p in held]}


def books(ev: Evidence, entries: Dict[str, List[str]], suspended: Any = ()) -> Dict[str, Dict[str, Any]]:
    """The same entries under today's exit rules and under the thesis review."""
    def review(p, t):
        d = judge(ev.at(p["s"], t), suspended)
        return d["reasons"][0] if d["decision"] == EXIT else None
    return {"fixed_rules": run_book(ev, entries, _fixed_rules, lambda p, t: "SESSION_EXPIRED" if t - p["t"] + 1 >= 5 else None),
            "kda_review": run_book(ev, entries, _stop_only, review)}


def compare(result: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Paired forward verdict: five-session differences between the books, same entries, same sessions."""
    import math
    from research_governance.evidence_policy import BAD, GOOD, mean_verdict
    a, b = result["fixed_rules"]["equity"], result["kda_review"]["equity"]
    diffs = [(math.log(b[i + BLOCK] / b[i]) - math.log(a[i + BLOCK] / a[i])) * 100 for i in range(0, len(a) - BLOCK, BLOCK)]
    verdict = mean_verdict(diffs, 0.0, MIN_BLOCKS)
    info = {k: {"return_pct": round((v["equity"][-1] - 1) * 100, 2) if v["equity"] else None, "closed": len(v["trades"]),
                "open": len(v.get("open", []))} for k, v in result.items()}
    return {**info, "sessions": max(0, len(a) - 1), "blocks": len(diffs), "needs_blocks": MIN_BLOCKS,
            "mean_diff_pct_per_5_sessions": round(sum(diffs) / len(diffs), 3) if diffs else None, "verdict": verdict,
            "status": {GOOD: "READY_FOR_OWNER_DECISION", BAD: "DISCONTINUE"}.get(verdict, "COLLECTING")}


def symbols_to_refresh(orders: List[Any], data_dir: Optional[str] = None) -> List[str]:
    """Stocks whose prices the review needs even after they leave the scan universe: real and book positions, new entries."""
    need = {_bare(o.symbol) for o in orders if getattr(o, "direction", "") == "BUY" and getattr(o, "product_type", "") == "CNC"}
    since = (date.today() - timedelta(days=10)).isoformat()
    need |= {r["symbol"] for r in _read_lines(_path("entries.jsonl", data_dir)) if r["date"] >= since}
    try:
        with open(_path("books.json", data_dir), encoding="utf-8") as fh:
            need |= {p["symbol"] for b in json.load(fh).values() for p in b.get("open", [])}
    except (OSError, ValueError):
        pass
    return sorted(s + ".NS" for s in need)


def run_daily(orders: List[Any], db_path: str = DB_PATH, data_dir: Optional[str] = None) -> Dict[str, Any]:
    """Evening run after the price refresh: re-test the evidence, review positions, score old calls, run both books."""
    try:
        ev = Evidence.load(db_path)
        tested = calibrate(ev)
        suspended = [k for k, v in tested.items() if v["suspended"]]
        rows = review_positions(orders, ev, suspended, data_dir)
        entries: Dict[str, List[str]] = {}
        for r in sorted(_read_lines(_path("entries.jsonl", data_dir)), key=lambda r: -(r.get("momentum_pct") or 0)):
            entries.setdefault(r["date"], []).append(r["symbol"])
        both = books(ev, entries, suspended)
        status = {"as_of": ev.days[-1], "authority": authority(), "evidence": tested, "suspended": suspended,
                  "reviewed": {r["symbol"]: [r["decision"], *r["reasons"]] for r in rows},
                  "calls_scored_5_sessions": score_reviews(ev, data_dir), "forward_test": compare(both),
                  "expected_sessions": EXPECTED_SESSIONS}
        _write_json(_path("status.json", data_dir), status)
        _write_json(_path("books.json", data_dir), both)
        for r in rows:
            log.info("[KDAReview] %s %s held=%s ret=%s%% reasons=%s watch=%s", r["decision"], r["symbol"], r["sessions_held"],
                     r["return_pct"], ",".join(r["reasons"]), ",".join(r["watch"]) or "none")
        return status
    except Exception as exc:
        log.warning("[KDAReview] daily review failed: %s", exc, exc_info=True)
        return {"status": "FAILED", "error": str(exc)}


# ── live authority (off unless config.KDA_POSITION_AUTHORITY == "live") ─────
_CACHE: Dict[str, Any] = {"mtime": None, "latest": {}}


def describe(data_dir: Optional[str] = None) -> str:
    """One plain sentence for the daily message; empty when there is nothing to say."""
    try:
        with open(_path("status.json", data_dir), encoding="utf-8") as fh:
            s = json.load(fh)
        words = {SHOCK_DAY: "heavy-volume fall", LEADERSHIP_LOST: "no longer a strong stock"}
        keep = [k for k, v in s["reviewed"].items() if v[0] == HOLD]
        sell = [f"{k} ({words.get(v[1], v[1])})" for k, v in s["reviewed"].items() if v[0] == EXIT]
        parts = (["keep " + ", ".join(keep)] if keep else []) + (["sell " + ", ".join(sell)] if sell else [])
        if not parts:
            return ""
        acted = "acted on automatically" if s.get("authority") == "live" else "advice only, not acted on"
        return f"KDA view at the last close: {'; '.join(parts)} ({acted})."
    except Exception:
        return ""


def authority() -> str:
    try:
        import config
        return "live" if str(getattr(config, "KDA_POSITION_AUTHORITY", "shadow")).lower() == "live" else "shadow"
    except Exception:
        return "shadow"


def latest_review(order_id: str, data_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The newest review of an order that is not too old to act on."""
    path = _path("reviews.jsonl", data_dir)
    try:
        mtime = (path, os.path.getmtime(path), os.path.getsize(path))
    except OSError:
        return None
    if _CACHE["mtime"] != mtime:
        _CACHE.update(mtime=mtime, latest={r["order_id"]: r for r in _read_lines(path)})
    r = _CACHE["latest"].get(order_id)
    fresh = r and date.fromisoformat(r["date"]) >= date.today() - timedelta(days=REVIEW_MAX_AGE_DAYS)
    return r if fresh else None


def manages(order: Any, data_dir: Optional[str] = None) -> bool:
    """True when KDA's review, not the fixed rules, decides how long this position is held. The stop always stands."""
    try:
        if authority() != "live" or not manageable(order):
            return False
        placed = getattr(order, "placed_at", None)
        if placed and placed.date() == date.today():
            return True                                       # bought today: first review is tonight
        r = latest_review(order.order_id, data_dir)
        return bool(r) and r["decision"] in (HOLD, EXIT)        # no evidence: the fixed rules apply
    except Exception:
        return False


def exits_due(orders: List[Any], data_dir: Optional[str] = None, now: Optional[datetime] = None) -> List[tuple]:
    """(order, reason) for managed positions whose last review said EXIT. Acted on from 09:20, once prices settle."""
    now = now or datetime.now()
    if authority() != "live" or (now.hour, now.minute) < (9, 20):
        return []
    out = []
    for o in orders:
        if not manageable(o) or getattr(o, "fill_status", "") not in ("FILLED", "PARTIALLY_FILLED"):
            continue
        r = latest_review(o.order_id, data_dir)
        if r and r["decision"] == EXIT and r["date"] < now.date().isoformat():
            out.append((o, r["reasons"][0]))
    return out
