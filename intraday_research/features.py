"""Point-in-time intraday features from 5-minute bars (research only).

For every symbol-session and decision slot k (number of 5-minute bars already
observed) the features use bars [0, k) only; the entry is the OPEN of bar k and the
targets are measured from that entry, so nothing in the features can see the target.
Slot 0 is 09:15 IST; 75 slots per session.
"""
from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Sequence

import numpy as np
import pandas as pd

SLOTS = 75
OPEN_MIN = 9 * 60 + 15
_IST_OFFSET = 19800
EXIT_1400 = 57          # open of the 14:00 bar
EXIT_1505 = 70          # open of the 15:05 bar (system square-off time)
DECISION_SLOTS = (3, 6, 12, 24, 39)   # 09:30, 09:45, 10:15, 11:15, 12:30
MIN_BARS = 70
WARMUP_DAYS = 21


def load_sessions(con: sqlite3.Connection, symbol: str) -> Dict[str, np.ndarray]:
    """{ 'YYYY-MM-DD': array shape (5, SLOTS) of o,h,l,c,v with NaN for missing bars }"""
    df = pd.read_sql_query("SELECT ts,o,h,l,c,v FROM intraday_bars WHERE symbol=? ORDER BY ts", con, params=(symbol,))
    return sessions_from_frame(df)


def sessions_from_frame(df: pd.DataFrame) -> Dict[str, np.ndarray]:
    out: Dict[str, np.ndarray] = {}
    if df.empty:
        return out
    local = df["ts"].to_numpy(dtype=np.int64) + _IST_OFFSET
    day_idx = local // 86400
    slot = ((local % 86400) // 60 - OPEN_MIN) // 5
    keep = (slot >= 0) & (slot < SLOTS)
    df = df[keep]
    day_idx, slot = day_idx[keep], slot[keep]
    vals = df[["o", "h", "l", "c", "v"]].to_numpy(dtype=float)
    for d in np.unique(day_idx):
        m = day_idx == d
        arr = np.full((5, SLOTS), np.nan)
        arr[:, slot[m]] = vals[m].T
        if np.isfinite(arr[3]).sum() >= MIN_BARS:
            out[(datetime(1970, 1, 1) + timedelta(days=int(d))).strftime("%Y-%m-%d")] = arr
    return out


def _daily(arr: np.ndarray) -> Dict[str, float]:
    o, h, l, c, v = arr
    first = np.where(np.isfinite(o))[0][0]
    last = np.where(np.isfinite(c))[0][-1]
    return {"open": o[first], "high": np.nanmax(h), "low": np.nanmin(l), "close": c[last], "vol": float(np.nansum(v))}


def session_rows(symbol: str, sessions: Dict[str, np.ndarray], slots: Sequence[int] = DECISION_SLOTS) -> List[dict]:
    dates = sorted(sessions)
    daily = [_daily(sessions[d]) for d in dates]
    cum = np.vstack([np.nancumsum(sessions[d][4]) for d in dates]) if dates else np.empty((0, SLOTS))
    rows: List[dict] = []
    for i in range(WARMUP_DAYS, len(dates)):
        d = dates[i]
        o, h, l, c, v = sessions[d]
        prev = daily[i - 1]
        pc = prev["close"]
        if not (pc > 0) or not np.isfinite(o[0]):
            continue
        # prior-day context, no look-ahead
        trs = []
        for j in range(i - 14, i):
            tr = max(daily[j]["high"] - daily[j]["low"],
                     abs(daily[j]["high"] - daily[j - 1]["close"]), abs(daily[j]["low"] - daily[j - 1]["close"]))
            trs.append(tr / daily[j - 1]["close"])
        atr = float(np.mean(trs))
        r1 = prev["close"] / daily[i - 2]["close"] - 1
        r5 = prev["close"] / daily[i - 6]["close"] - 1
        gap = o[0] / pc - 1
        for k in slots:
            if not (np.isfinite(o[k]) and np.isfinite(o[EXIT_1400]) and np.isfinite(o[EXIT_1505])):
                continue
            hh, ll, cc, oo, vv = h[:k], l[:k], c[:k], o[:k], v[:k]
            if not np.isfinite(cc[-1]) or not np.isfinite(hh).any():
                continue
            hi, lo = np.nanmax(hh), np.nanmin(ll)
            vol_k = float(np.nansum(vv))
            typ = (hh + ll + cc) / 3
            vwap = float(np.nansum(typ * np.nan_to_num(vv)) / vol_k) if vol_k > 0 else float("nan")
            avg_cum = float(np.mean(cum[max(0, i - 20):i, k - 1]))
            orb_n = min(3, k)
            or_hi, or_lo = np.nanmax(h[:orb_n]), np.nanmin(l[:orb_n])
            entry = o[k]
            rows.append({
                "symbol": symbol, "date": d, "k": k,
                "gap": gap, "ret_open": cc[-1] / o[0] - 1,
                "mom3": cc[-1] / cc[-4] - 1 if k >= 4 and np.isfinite(cc[-4]) else float("nan"),
                "vwap_dist": cc[-1] / vwap - 1 if vwap == vwap and vwap > 0 else float("nan"),
                "range_pos": (cc[-1] - lo) / (hi - lo) if hi > lo else 0.5,
                "range_x": ((hi - lo) / pc) / atr if atr > 0 else float("nan"),
                "rel_vol": vol_k / avg_cum if avg_cum > 0 else float("nan"),
                "orb_up": float(k > 3 and cc[-1] > or_hi), "orb_dn": float(k > 3 and cc[-1] < or_lo),
                "gap_filled": float((gap > 0 and lo <= pc) or (gap < 0 and hi >= pc)),
                "r1": r1, "r5": r5, "atr": atr,
                "y_1400": o[EXIT_1400] / entry - 1, "y_1505": o[EXIT_1505] / entry - 1,
                "y_day": o[EXIT_1505] / o[0] - 1,
                "y_next_open": float("nan"),
            })
    return rows


def build_panel(con: sqlite3.Connection, symbols: Sequence[str]) -> pd.DataFrame:
    frames: List[pd.DataFrame] = []
    for s in symbols:
        sess = load_sessions(con, s)
        if len(sess) > WARMUP_DAYS + 5:
            f = pd.DataFrame(session_rows(s, sess))
            if f.empty:
                continue
            num = f.select_dtypes("float64").columns
            f[num] = f[num].astype("float32")      # keep the full-universe panel small
            f["symbol"] = f["symbol"].astype("category")
            frames.append(f)
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    del frames
    df["symbol"] = df["symbol"].astype(str)
    # drop corporate-action style steps (unadjusted data) and add market-neutral targets
    bad = (df["gap"].abs() > 0.30) | (df["y_1505"].abs() > 0.30)
    df = df[~bad].copy()
    for y in ("y_1400", "y_1505"):
        df[y + "_x"] = df[y] - df.groupby(["date", "k"])[y].transform("mean")
    return df
