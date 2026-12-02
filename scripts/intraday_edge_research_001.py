"""Systematic intraday edge research (read-only, research only).

Usage (on the VPS, after the 5-minute store is seeded):
  docker exec -w /app ai-trading-brain python3 -u -W ignore scripts/intraday_edge_research_001.py

Studies
  A  visibility: are the day's biggest movers visible at 09:30 / 10:15 / 11:15?
  B  single-feature rank IC and decile long/short, by half, net of cost
  C  systematic 1- and 2-condition rule search: train on the first 60% of dates,
     validate on the rest, with label-shuffled controls to measure the false-discovery rate
  D  walk-forward ridge on all features vs the best single feature
All returns are entry at the open of the decision bar, exit at 14:00 or 15:05.
"""
from __future__ import annotations

import itertools
import json
import math
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.getcwd())
import numpy as np
import pandas as pd

from intraday_research import features as F

COST = 0.0020                     # intraday round trip incl. slippage (about 0.10% charges + 0.10% slippage)
CONT = ["gap", "ret_open", "mom3", "vwap_dist", "range_pos", "range_x", "rel_vol", "r1", "r5", "atr",
        "rel_mkt", "rel_sector"]
BIN = ["orb_up", "orb_dn", "gap_filled"]
TARGETS = ["y_1400", "y_1505"]
OUT_DIR = os.path.join("data", "intraday_research")


def tstat(a):
    a = np.asarray(a, float)
    a = a[np.isfinite(a)]
    if len(a) < 10 or a.std(ddof=1) == 0:
        return float("nan")
    return float(a.mean() / (a.std(ddof=1) / math.sqrt(len(a))))


def add_context(df, db_path=os.path.join("data", "market_behavior.db")):
    """Market and sector context at the decision time (uses only bars seen by then)."""
    g = df.groupby(["date", "k"])["ret_open"]
    df["mkt_ret"] = g.transform("mean")
    df["rel_mkt"] = df["ret_open"] - df["mkt_ret"]
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        sec = dict((s.replace(".NS", ""), c) for s, c in con.execute("SELECT symbol, sector FROM universe_stocks"))
        con.close()
    except Exception:
        sec = {}
    df["sector"] = df["symbol"].map(sec).fillna("UNKNOWN")
    known = df["sector"] != "UNKNOWN"
    grp = df[known].groupby(["date", "k", "sector"])["ret_open"]
    ssum, scnt = grp.transform("sum"), grp.transform("count")
    # leave-one-out sector mean; undefined (NaN) for unknown sectors or sectors with fewer than 4 peers
    loo = (ssum - df.loc[known, "ret_open"]) / (scnt - 1).where(scnt > 4)
    df["rel_sector"] = np.nan
    df.loc[known, "rel_sector"] = df.loc[known, "ret_open"] - loo
    return df


def add_ranks(df):
    g = df.groupby(["date", "k"])
    for c in CONT:
        df["rk_" + c] = g[c].rank(pct=True)
    return df


def conditions(df):
    conds = {}
    for c in CONT:
        conds[f"{c}:low"] = (df["rk_" + c] < 0.33).to_numpy()
        conds[f"{c}:high"] = (df["rk_" + c] > 0.67).to_numpy()
    for c in BIN:
        conds[f"{c}=1"] = (df[c] == 1).to_numpy()
    return conds


def daily_means(mask, y, date_code, ndates, min_rows=5):
    cnt = np.bincount(date_code[mask], minlength=ndates).astype(float)
    sm = np.bincount(date_code[mask], weights=y[mask], minlength=ndates)
    ok = cnt >= min_rows
    return np.where(ok, sm / np.maximum(cnt, 1), np.nan), int(cnt[ok].sum())


def rule_table(sub, conds_sub, y, date_code, ndates, max_pair=True):
    """Stats for every single condition and every pair of different-feature conditions."""
    names = list(conds_sub)
    items = [((n,), conds_sub[n]) for n in names]
    if max_pair:
        for a, b in itertools.combinations(names, 2):
            if a.split(":")[0].split("=")[0] == b.split(":")[0].split("=")[0]:
                continue
            items.append(((a, b), conds_sub[a] & conds_sub[b]))
    rows = []
    for key, m in items:
        dm, n = daily_means(m, y, date_code, ndates)
        rows.append((key, n, np.nanmean(dm) if np.isfinite(dm).any() else np.nan, tstat(dm)))
    return rows


def study_visibility(df, out):
    print("\n== A. Are the day's biggest movers visible early? (top-20 gainers / losers by open-to-15:05 move)")
    res = {}
    for k in (3, 6, 12, 24):
        s = df[df.k == k]
        hits = {"up_signal": [], "down_signal": [], "up_abs_gap_or_move": []}
        for d, g in s.groupby("date"):
            if len(g) < 40:
                continue
            top_up = set(g.nlargest(20, "y_day").symbol)
            top_dn = set(g.nsmallest(20, "y_day").symbol)
            early_up = set(g.nlargest(40, "ret_open").symbol)
            early_dn = set(g.nsmallest(40, "ret_open").symbol)
            big = set(g.assign(a=g.ret_open.abs()).nlargest(40, "a").symbol)
            hits["up_signal"].append(len(top_up & early_up) / 20)
            hits["down_signal"].append(len(top_dn & early_dn) / 20)
            hits["up_abs_gap_or_move"].append(len((top_up | top_dn) & big) / 40)
        n_per = s.groupby("date").size().median()
        rnd = 40 / n_per
        res[k] = {kk: float(np.mean(v)) for kk, v in hits.items() if v}
        res[k]["random_expect"] = float(rnd)
        t = 9 * 60 + 15 + 5 * k
        print(f"  by {t//60:02d}:{t%60:02d}: of the day's top-20 gainers, {res[k]['up_signal']*100:.0f}% were in the early top-40 risers; "
              f"top-20 losers {res[k]['down_signal']*100:.0f}% in early top-40 fallers (random {rnd*100:.0f}%); "
              f"any big mover among the 40 largest early |moves| {res[k]['up_abs_gap_or_move']*100:.0f}% (random {rnd*100:.0f}%)")
    out["visibility"] = res


def study_single(df, out):
    print("\n== B. Single-feature decile long/short, market-neutral and raw, by half (net of %.2f%% round trip)" % (COST * 100))
    dates = sorted(df.date.unique())
    half = dates[len(dates) // 2]
    rows = []
    for k in (6, 12, 24):
        s = df[df.k == k]
        for tgt in TARGETS:
            for c in CONT + BIN:
                x = s["rk_" + c] if c in CONT else s[c].astype(float)
                if c in CONT:
                    hi, lo = s[x > 0.9], s[x < 0.1]
                else:
                    hi, lo = s[x == 1], s[x == 0]
                for side, grp, sign in (("high", hi, 1), ("low", lo, 1)):
                    if len(grp) < 500:
                        continue
                    per = grp.groupby("date")[[tgt, tgt + "_x"]].mean()
                    for direction in (1, -1):
                        raw = direction * per[tgt]
                        xs = direction * per[tgt + "_x"]
                        net = raw - COST
                        rows.append((k, tgt, c, side, "LONG" if direction == 1 else "SHORT", len(per),
                                     raw.mean() * 100, net.mean() * 100, tstat(net), xs.mean() * 100, tstat(xs - COST),
                                     net[per.index <= half].mean() * 100, net[per.index > half].mean() * 100))
    t = pd.DataFrame(rows, columns=["k", "tgt", "feature", "bucket", "side", "dates", "gross%", "net%", "t_net",
                                    "xs_gross%", "t_xs_net", "net_h1%", "net_h2%"])
    good = t[(t.t_net >= 2) & (t["net_h1%"] > 0) & (t["net_h2%"] > 0) & (t["xs_gross%"] > COST * 100)]
    print("  tested %d decile rules; %d have net t>=2, positive in both halves and market-neutral gross above cost" % (len(t), len(good)))
    print(good.sort_values("t_net", ascending=False).head(12).round(3).to_string(index=False))
    print("  best 5 by net t regardless of halves (for context):")
    print(t.sort_values("t_net", ascending=False).head(5).round(3).to_string(index=False))
    out["single_pass"] = good.sort_values("t_net", ascending=False).head(20).round(4).to_dict("records")
    out["single_tested"] = int(len(t))


def search(df, tgt, k, shuffle_seed=None, train_frac=0.6):
    s = df[df.k == k].reset_index(drop=True)
    dates = sorted(s.date.unique())
    code = {d: i for i, d in enumerate(dates)}
    dcode = s.date.map(code).to_numpy()
    cut = int(len(dates) * train_frac)
    y = s[tgt].to_numpy().copy()
    yx = s[tgt + "_x"].to_numpy().copy()
    if shuffle_seed is not None:
        rng = np.random.default_rng(shuffle_seed)
        order = np.lexsort((rng.random(len(s)), dcode))
        base = np.argsort(dcode, kind="stable")
        perm = np.empty(len(s), int)
        perm[base] = order
        y, yx = y[perm], yx[perm]
    conds = conditions(s)
    tr = dcode < cut
    ntd = len(dates)
    train_rows = rule_table(s, {n: m & tr for n, m in conds.items()}, yx, dcode, ntd)
    # candidate: strong, adequately sized, sign by market-neutral train mean
    cand = [(key, n, mu, t) for key, n, mu, t in train_rows if n >= 800 and t == t and abs(t) >= 3.0 and abs(mu) > COST]
    cm = {}
    for n_, m_ in conds.items():
        cm[n_] = m_
    passed = []
    for key, n, mu, t in cand:
        m = cm[key[0]].copy()
        for extra in key[1:]:
            m &= cm[extra]
        va = m & (dcode >= cut)
        direction = 1 if mu > 0 else -1
        dm_raw, nv = daily_means(va, y, dcode, ntd)
        dm_x, _ = daily_means(va, yx, dcode, ntd)
        raw = direction * dm_raw[cut:] - COST
        xs = direction * dm_x[cut:] - COST
        if nv >= 300 and np.nanmean(raw) > 0 and np.nanmean(xs) > 0 and tstat(raw) >= 2:
            passed.append({"rule": " & ".join(key), "k": k, "target": tgt, "side": "LONG" if direction == 1 else "SHORT",
                           "train_n": n, "train_t": round(t, 2), "train_xs_mean%": round(mu * 100, 3),
                           "val_n": nv, "val_net%": round(float(np.nanmean(raw)) * 100, 3), "val_t": round(tstat(raw), 2),
                           "val_xs_net%": round(float(np.nanmean(xs)) * 100, 3)})
    return len(train_rows), len(cand), passed


def study_search(df, out, n_shuffles=3):
    print("\n== C. Rule search: train on first 60%% of dates, validate on the rest, vs label-shuffled controls")
    real_pass, shuf_pass, tested = [], [], 0
    regimes = (("all days", df), ("market up at decision time", df[df.mkt_ret > 0]), ("market down", df[df.mkt_ret < 0]))
    for label, sub in regimes:
        sub = sub.reset_index(drop=True)
        for k in (6, 12, 24):
            for tgt in TARGETS:
                nrules, ncand, passed = search(sub, tgt, k)
                tested += nrules
                for p in passed:
                    p["regime"] = label
                real_pass += passed
                print(f"  [{label}] k={k:2d} {tgt}: rules {nrules}, train candidates {ncand}, validated {len(passed)}")
    for sd in range(n_shuffles):
        c = 0
        for label, sub in regimes:
            sub = sub.reset_index(drop=True)
            for k in (6, 12, 24):
                for tgt in TARGETS:
                    c += len(search(sub, tgt, k, shuffle_seed=sd)[2])
        shuf_pass.append(c)
    print(f"  total rules tested {tested}; validated on real labels {len(real_pass)}; validated on shuffled labels {shuf_pass}")
    print("  (a real result must clearly exceed the shuffled count; the difference is the evidence)")
    if real_pass:
        print(pd.DataFrame(real_pass).sort_values("val_t", ascending=False).head(15).to_string(index=False))
    out["search"] = {"tested": tested, "real_validated": len(real_pass), "shuffled_validated": shuf_pass,
                     "top": sorted(real_pass, key=lambda r: -r["val_t"])[:25]}


def ridge_fit(X, y, alpha):
    A = X.T @ X + alpha * np.eye(X.shape[1])
    return np.linalg.solve(A, X.T @ y)


def study_walkforward(df, out):
    print("\n== D. Walk-forward ridge on all features (refit every 21 dates, 120-date warm-up), decile long/short")
    feats = ["rk_" + c for c in CONT] + BIN
    res = {}
    for k in (6, 12, 24):
        s = df[df.k == k].dropna(subset=["y_1505_x"]).reset_index(drop=True)
        s[feats] = s[feats].fillna(0.5)
        dates = sorted(s.date.unique())
        if len(dates) < 200:
            continue
        X = s[feats].to_numpy(float)
        X = (X - 0.5)
        y = s["y_1505_x"].to_numpy()
        dcode = s.date.map({d: i for i, d in enumerate(dates)}).to_numpy()
        per_long, per_short, ics = [], [], []
        beta = None
        for i in range(120, len(dates)):
            if beta is None or (i - 120) % 21 == 0:
                m = dcode < i
                beta = ridge_fit(X[m], y[m], alpha=len(y[m]) * 0.5)
            m = dcode == i
            if m.sum() < 100:
                continue
            p = X[m] @ beta
            rr = s.loc[m, "y_1505"].to_numpy()
            o = np.argsort(p)
            n10 = max(10, len(o) // 10)
            per_short.append(-rr[o[:n10]].mean() - COST)
            per_long.append(rr[o[-n10:]].mean() - COST)
            ics.append(np.corrcoef(p, y[m])[0, 1])
        res[k] = {"dates": len(ics), "IC": float(np.mean(ics)), "t_IC": tstat(ics),
                  "long_net%": float(np.mean(per_long) * 100), "t_long": tstat(per_long),
                  "short_net%": float(np.mean(per_short) * 100), "t_short": tstat(per_short)}
        r = res[k]
        print(f"  k={k:2d}: dates {r['dates']} IC {r['IC']:+.4f} (t {r['t_IC']:+.1f}) | top-decile LONG net {r['long_net%']:+.3f}% (t {r['t_long']:+.1f})"
              f" | bottom-decile SHORT net {r['short_net%']:+.3f}% (t {r['t_short']:+.1f})")
    out["walkforward"] = res


def main():
    t0 = time.time()
    con = sqlite3.connect(os.path.join("data", "intraday_5m.db"))
    syms = [r[0] for r in con.execute("SELECT symbol FROM intraday_bars GROUP BY symbol HAVING COUNT(*) > 4000")]
    syms = [s for s in syms if s != "NIFTY"]
    print("symbols with enough history:", len(syms))
    df = F.build_panel(con, syms)
    print("panel rows", len(df), "dates", df.date.nunique(), "first", df.date.min(), "last", df.date.max(), "| built in %.0fs" % (time.time() - t0))
    df = add_context(df)
    df = add_ranks(df)
    out = {"symbols": len(syms), "rows": int(len(df)), "first": df.date.min(), "last": df.date.max(), "cost": COST}
    study_visibility(df, out)
    study_single(df, out)
    study_search(df, out)
    study_walkforward(df, out)
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "study_%s.json" % time.strftime("%Y%m%d_%H%M"))
    json.dump(out, open(path, "w"), indent=1, default=str)
    print("\nsaved", path, "| total %.0fs" % (time.time() - t0))


if __name__ == "__main__":
    main()
