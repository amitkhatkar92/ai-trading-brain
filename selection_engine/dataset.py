"""Point-in-time feature panel built from daily bars.

Every feature at date t uses data up to and including t's close only. Prices are
chained through corporate actions (a one-day move beyond CORP_ACTION_STEP is treated
as a split/demerger) so returns and levels stay comparable across them.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from selection_engine import settings as S

MAG_FEATURES = [
    "atr14", "hv20", "hv60", "vr1", "vr5", "absr1", "absr5", "r1", "r5", "r20",
    "atrexp", "range0", "absgap0", "hi252", "pos20", "seas", "seas1",
]
DIR_FEATURES = [
    "r1", "r2", "r3", "r5", "r10", "r20", "r60", "gap0", "oc0", "range0", "clv0",
    "atr14", "atr60", "atrexp", "hv20", "hv60", "vr1", "vr5", "hi252", "lo252", "pos20",
    "seas", "seas1",
]
FEATURE_NAMES = sorted(set(MAG_FEATURES) | set(DIR_FEATURES))


def bare(symbol: str) -> str:
    return symbol.replace(".NS", "").replace(".BO", "").strip()


def _chg(df: pd.DataFrame, n: int) -> pd.DataFrame:
    return df / df.shift(n) - 1.0


@dataclass
class FeatureSet:
    dates: pd.DatetimeIndex
    symbols: List[str]
    F: Dict[str, pd.DataFrame]
    T: Dict[str, pd.DataFrame]
    adv: pd.DataFrame
    raw_open: pd.DataFrame
    raw_close: pd.DataFrame
    ok: pd.DataFrame
    regime: Dict[str, pd.Series] = field(default_factory=dict)

    @property
    def n(self) -> int:
        return len(self.dates)

    def index_of(self, date) -> Optional[int]:
        ts = pd.Timestamp(date)
        pos = self.dates.get_indexer([ts])[0]
        return None if pos < 0 else int(pos)

    def rank_matrix(self, name: str) -> np.ndarray:
        """Per-date percentile rank in [-0.5, 0.5] of a feature across tradeable names."""
        return (self.F[name].rank(axis=1, pct=True) - 0.5).values

    def target_rank(self, name: str) -> np.ndarray:
        return (self.T[name].rank(axis=1, pct=True) - 0.5).values


def load_panel(db_path: Path = S.DB_PATH, min_bars: int = S.MIN_BARS,
               as_of: Optional[str] = None) -> Dict[str, pd.DataFrame]:
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
    try:
        query = (
            "SELECT symbol, trade_date, open, high, low, close, volume FROM ohlcv_daily "
            "WHERE close > 0 AND open > 0 AND high > 0 AND low > 0 AND volume > 0 "
            "AND symbol LIKE '%.NS' AND symbol NOT LIKE '^%'"
        )
        params: tuple = ()
        if as_of:
            query += " AND trade_date <= ?"
            params = (as_of,)
        df = pd.read_sql_query(query, conn, params=params)
    finally:
        conn.close()
    if df.empty:
        raise ValueError("no daily bars available")
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    counts = df.groupby("symbol").size()
    df = df[df["symbol"].isin(counts[counts >= min_bars].index)]
    panel = {k: df.pivot(index="trade_date", columns="symbol", values=k).sort_index()
             for k in ("open", "high", "low", "close", "volume")}
    coverage = panel["close"].notna().sum(axis=1)
    keep = coverage[coverage >= S.MIN_UNIVERSE].index
    return {k: v.loc[keep] for k, v in panel.items()}


def _adjustment_factor(close: pd.DataFrame, step: pd.DataFrame) -> pd.DataFrame:
    ratio = (close / close.shift(1)).where(step, 1.0).fillna(1.0).values
    reverse_cum = np.cumprod(ratio[::-1], axis=0)[::-1]
    return pd.DataFrame(reverse_cum / ratio, index=close.index, columns=close.columns)


def build_features(panel: Dict[str, pd.DataFrame]) -> FeatureSet:
    O, H, L, C, V = (panel[k] for k in ("open", "high", "low", "close", "volume"))
    step = (C / C.shift(1) - 1.0).abs() > S.CORP_ACTION_STEP
    fac = _adjustment_factor(C, step)
    Ca, Oa, Ha, La = C * fac, O * fac, H * fac, L * fac

    adv = (C * V).rolling(20).mean() / 1e7
    r = _chg(Ca, 1)
    f: Dict[str, pd.DataFrame] = {}
    for n in (1, 2, 3, 5, 10, 20, 60):
        f[f"r{n}"] = _chg(Ca, n)
    f["gap0"] = Oa / Ca.shift(1) - 1.0
    f["oc0"] = Ca / Oa - 1.0
    f["range0"] = (Ha - La) / Ca
    f["clv0"] = (Ca - La) / (Ha - La).replace(0, np.nan)
    true_range = np.maximum(Ha - La, np.maximum((Ha - Ca.shift(1)).abs(), (La - Ca.shift(1)).abs()))
    atr14 = true_range.rolling(14).mean() / Ca
    atr60 = true_range.rolling(60).mean() / Ca
    f["atr14"], f["atr60"], f["atrexp"] = atr14, atr60, atr14 / atr60
    f["hv20"], f["hv60"] = r.rolling(20).std(), r.rolling(60).std()
    vol20 = V.rolling(20).mean()
    f["vr1"], f["vr5"] = V / vol20, V.rolling(5).mean() / vol20
    f["hi252"] = Ca / Ca.rolling(252, min_periods=120).max() - 1.0
    f["lo252"] = Ca / Ca.rolling(252, min_periods=120).min() - 1.0
    f["pos20"] = (Ca - La.rolling(20).min()) / (Ha.rolling(20).max() - La.rolling(20).min()).replace(0, np.nan)
    f["absr1"], f["absr5"] = r.abs(), _chg(Ca, 5).abs()
    f["absgap0"] = f["gap0"].abs()
    # Earnings seasonality, from the price history itself: a volume-and-move spike one,
    # two, three or four quarters (63 trading days each) before the target day. The window
    # is +-3 days; because every lag is at least 62 days it never reaches the present.
    spike = ((V / vol20.shift(1) > 2.5) & (r.abs() > 0.03)).astype(float)
    window = spike.rolling(7, center=True, min_periods=1).max()
    f["seas"] = sum(window.shift(k - 1).fillna(0.0) for k in (63, 126, 189, 252))
    f["seas1"] = window.shift(62).fillna(0.0)

    feature_ok = (adv >= S.MIN_ADV_CRORE) & f["r60"].notna() & atr14.notna() & ~step
    for name in f:
        f[name] = f[name].where(feature_ok)

    next_valid = ~step.shift(-1, fill_value=True)
    target_ok = feature_ok & next_valid
    t = {
        "mag": r.shift(-1).abs(),
        "cc1": r.shift(-1),
        "oc1": Ca.shift(-1) / Oa.shift(-1) - 1.0,
        "h3": Ca.shift(-3) / Oa.shift(-1) - 1.0,
        "h5": Ca.shift(-5) / Oa.shift(-1) - 1.0,
    }
    t = {k: v.where(target_ok) for k, v in t.items()}
    regime = {
        "r1": r.median(axis=1),
        "breadth": (r > 0).sum(axis=1) / r.notna().sum(axis=1),
    }
    return FeatureSet(dates=C.index, symbols=list(C.columns), F=f, T=t, adv=adv,
                      raw_open=O, raw_close=C, ok=feature_ok, regime=regime)


def load_feature_set(db_path: Path = S.DB_PATH, as_of: Optional[str] = None) -> FeatureSet:
    return build_features(load_panel(db_path, as_of=as_of))
