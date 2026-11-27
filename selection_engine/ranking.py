"""Daily cross-sectional ranks, the 20/20 pool and the 5/5 selection."""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from selection_engine import settings as S
from selection_engine.dataset import FeatureSet, bare
from selection_engine.models import active_model, predict


def next_trading_date(d: date) -> date:
    from config import is_nse_holiday
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5 or is_nse_holiday(nxt):
        nxt += timedelta(days=1)
    return nxt


def _pct_rank(values: pd.Series) -> pd.Series:
    return values.rank(pct=True, method="average")


def build_ranks(fs: FeatureSet, as_of_idx: Optional[int] = None,
                data_dir: Path = S.DATA_DIR) -> Optional[Dict[str, Any]]:
    idx = fs.n - 1 if as_of_idx is None else as_of_idx
    cache: Dict[str, np.ndarray] = {}
    mag_model = active_model("mag", data_dir)
    dir_model = active_model("dir", data_dir)
    mag_raw = predict(mag_model, fs, idx, cache) if mag_model else fs.F["atr14"].iloc[idx].values
    dir_raw = predict(dir_model, fs, idx, cache) if dir_model else None
    return rank_scores(
        fs, idx, mag_raw, dir_raw,
        mag_label=mag_model.trained_through if mag_model else "ATR_FALLBACK",
        dir_label=dir_model.trained_through if dir_model else None,
    )


def rank_scores(fs: FeatureSet, idx: int, mag_raw: np.ndarray, dir_raw: Optional[np.ndarray],
                mag_label: str, dir_label: Optional[str]) -> Optional[Dict[str, Any]]:
    """Turn raw model scores for one date into ranks, the 20/20 pool and the 5/5 selection."""
    as_of = fs.dates[idx].date()
    ok = fs.ok.iloc[idx].values

    valid = ok & ~np.isnan(mag_raw)
    if dir_raw is not None:
        valid &= ~np.isnan(dir_raw)
    if valid.sum() < S.MIN_UNIVERSE:
        return None

    symbols = np.array(fs.symbols)[valid]
    mag = _pct_rank(pd.Series(mag_raw[valid], index=symbols))
    direction = (_pct_rank(pd.Series(dir_raw[valid], index=symbols)) if dir_raw is not None
                 else pd.Series(0.5, index=symbols))

    pool_up = (mag + S.W_POOL * direction).sort_values(ascending=False).index[:S.POOL_SIZE]
    pool_dn = (mag - S.W_POOL * direction).sort_values(ascending=False).index[:S.POOL_SIZE]
    final_up = (mag[pool_up] + S.W_FINAL * direction[pool_up]).sort_values(ascending=False).index[:S.FINAL_N]
    final_dn = (mag[pool_dn] - S.W_FINAL * direction[pool_dn]).sort_values(ascending=False).index[:S.FINAL_N]

    def _field(frame: pd.DataFrame) -> pd.Series:
        return frame.iloc[idx][fs.symbols].astype(float)

    atr = _field(fs.F["atr14"]); adv = fs.adv.iloc[idx].astype(float); close = fs.raw_close.iloc[idx].astype(float)
    r1 = _field(fs.F["r1"])
    names = {
        bare(s): {"mag": round(float(mag[s]), 4), "dir": round(float(direction[s]), 4),
                  "atr14": round(float(atr[s]), 5), "adv_cr": round(float(adv[s]), 1),
                  "close": round(float(close[s]), 2), "r1": round(float(r1[s]), 4)}
        for s in symbols
    }
    return {
        "version": "SELECTION_ENGINE_v1",
        "as_of": as_of.isoformat(),
        "trade_date": next_trading_date(as_of).isoformat(),
        "built_at": datetime.now().isoformat(timespec="seconds"),
        "universe_n": int(valid.sum()),
        "mag_model": mag_label,
        "dir_model": dir_label,
        "direction_active": dir_label is not None,
        "weights": {"pool": S.W_POOL, "final": S.W_FINAL},
        "pool_up": [bare(s) for s in pool_up], "pool_down": [bare(s) for s in pool_dn],
        "final_up": [bare(s) for s in final_up], "final_down": [bare(s) for s in final_dn],
        "names": names,
    }


def save_ranks(ranks: Dict[str, Any], data_dir: Path = S.DATA_DIR) -> Path:
    out_dir = data_dir / "ranks"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"RANKS_{ranks['as_of']}.json"
    for target in (path, data_dir / "latest_ranks.json"):
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(ranks), encoding="utf-8")
        os.replace(tmp, target)
    return path


def load_ranks(as_of: Optional[str] = None, data_dir: Path = S.DATA_DIR) -> Optional[Dict[str, Any]]:
    path = (data_dir / "ranks" / f"RANKS_{as_of}.json") if as_of else (data_dir / "latest_ranks.json")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
