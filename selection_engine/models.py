"""Walk-forward ridge models and the registry that promotes them.

Two models, both trained on cross-sectional ranks so the scale of a day never matters:
  mag  expected size of next-day movement (target: rank of |close-to-close return|)
  dir  expected direction (target: rank of the next-day close-to-close return)

A refit is promoted only if it beats a held-out check; otherwise the previous active
model stays, and with none the callers use their fallbacks (ATR rank / neutral).
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

from selection_engine import settings as S
from selection_engine.dataset import DIR_FEATURES, MAG_FEATURES, FeatureSet

KINDS = {
    "mag": {"features": MAG_FEATURES, "target": "mag", "horizon": 1},
    "dir": {"features": DIR_FEATURES, "target": "cc1", "horizon": 1},
}


@dataclass
class RidgeModel:
    kind: str
    features: List[str]
    mu: List[float]
    sd: List[float]
    w: List[float]
    trained_through: str
    n_obs: int
    lam: float = S.RIDGE_LAMBDA

    def predict_rows(self, X: np.ndarray) -> np.ndarray:
        z = (X - np.asarray(self.mu)) / np.asarray(self.sd)
        return np.where(np.isnan(X).any(axis=1), np.nan, z @ np.asarray(self.w))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "RidgeModel":
        return RidgeModel(**{k: d[k] for k in RidgeModel.__dataclass_fields__ if k in d})


def _design(fs: FeatureSet, features: List[str], idx: range, cache: Dict[str, np.ndarray]) -> np.ndarray:
    mats = []
    for name in features:
        if name not in cache:
            cache[name] = fs.rank_matrix(name)
        mats.append(cache[name][list(idx)])
    return np.stack(mats, axis=-1)            # days x symbols x features


def fit_ridge(fs: FeatureSet, kind: str, end_idx: int, train_days: int = S.TRAIN_DAYS,
              lam: float = S.RIDGE_LAMBDA, cache: Optional[Dict[str, np.ndarray]] = None) -> Optional[RidgeModel]:
    """Fit on days [end_idx - train_days, end_idx - horizon): targets never reach end_idx."""
    spec = KINDS[kind]
    cache = {} if cache is None else cache
    lo, hi = max(0, end_idx - train_days), end_idx - spec["horizon"]
    if hi - lo < 60:
        return None
    X = _design(fs, spec["features"], range(lo, hi), cache)
    y = fs.target_rank(spec["target"])[lo:hi]
    X2, y2 = X.reshape(-1, X.shape[-1]), y.reshape(-1)
    keep = ~np.isnan(X2).any(axis=1) & ~np.isnan(y2)
    if keep.sum() < 3000:
        return None
    X2, y2 = X2[keep], y2[keep]
    mu, sd = X2.mean(axis=0), X2.std(axis=0) + 1e-9
    z = (X2 - mu) / sd
    w = np.linalg.solve(z.T @ z + lam * np.eye(z.shape[1]), z.T @ (y2 - y2.mean()))
    return RidgeModel(kind=kind, features=list(spec["features"]), mu=mu.tolist(), sd=sd.tolist(),
                      w=w.tolist(), trained_through=str(fs.dates[end_idx - 1].date()),
                      n_obs=int(keep.sum()), lam=lam)


def predict(model: RidgeModel, fs: FeatureSet, idx: int, cache: Optional[Dict[str, np.ndarray]] = None) -> np.ndarray:
    cache = {} if cache is None else cache
    X = _design(fs, model.features, range(idx, idx + 1), cache)[0]
    return model.predict_rows(X)


def _rank_ic(pred: np.ndarray, target_rank: np.ndarray) -> Optional[float]:
    keep = ~np.isnan(pred) & ~np.isnan(target_rank)
    if keep.sum() < 100:
        return None
    a = np.argsort(np.argsort(pred[keep])).astype(float)
    return float(np.corrcoef(a, target_rank[keep])[0, 1])


def walk_forward(fs: FeatureSet, kind: str, start_idx: int, end_idx: int,
                 step: int = 21) -> Dict[int, np.ndarray]:
    """Out-of-sample predictions for days [start_idx, end_idx): refit every `step` days."""
    spec = KINDS[kind]
    cache: Dict[str, np.ndarray] = {}
    out: Dict[int, np.ndarray] = {}
    for block in range(start_idx, end_idx, step):
        model = fit_ridge(fs, kind, block, cache=cache)
        if model is None:
            continue
        for j in range(block, min(block + step, end_idx)):
            out[j] = predict(model, fs, j, cache)
    return out


def holdout_report(fs: FeatureSet, kind: str, end_idx: Optional[int] = None,
                   holdout: int = S.HOLDOUT_DAYS) -> Optional[Dict[str, Any]]:
    """Fit before the last `holdout` days, score the held-out days, compare to a baseline."""
    spec = KINDS[kind]
    end_idx = fs.n if end_idx is None else end_idx
    split = end_idx - holdout - spec["horizon"]
    model = fit_ridge(fs, kind, split)
    if model is None:
        return None
    cache: Dict[str, np.ndarray] = {}
    target = fs.target_rank(spec["target"])
    baseline_rank = fs.rank_matrix("atr14")
    ics, base = [], []
    for j in range(split + spec["horizon"], end_idx - spec["horizon"]):
        ic = _rank_ic(predict(model, fs, j, cache), target[j])
        if ic is not None:
            ics.append(ic)
            b = _rank_ic(baseline_rank[j], target[j])
            if b is not None:
                base.append(b)
    if len(ics) < 20:
        return None
    mean = float(np.mean(ics))
    return {"kind": kind, "holdout_days": len(ics), "ic": mean,
            "ic_t": mean / (float(np.std(ics, ddof=1)) / math.sqrt(len(ics)) + 1e-12),
            "baseline_atr_ic": float(np.mean(base)) if base else None}


# ── registry ─────────────────────────────────────────────────────────────────

def _registry_path(data_dir: Path) -> Path:
    return data_dir / "model_registry.json"


def load_registry(data_dir: Path = S.DATA_DIR) -> Dict[str, Any]:
    try:
        return json.loads(_registry_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"mag": {"active": None, "history": []}, "dir": {"active": None, "history": []}}


def _save_registry(reg: Dict[str, Any], data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp = _registry_path(data_dir).with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, indent=1), encoding="utf-8")
    os.replace(tmp, _registry_path(data_dir))


def active_model(kind: str, data_dir: Path = S.DATA_DIR) -> Optional[RidgeModel]:
    entry = load_registry(data_dir).get(kind, {}).get("active")
    return RidgeModel.from_dict(entry["model"]) if entry else None


def passes_gate(kind: str, report: Dict[str, Any]) -> bool:
    ic = report["ic"]
    if kind == "mag":
        floor = S.MAG_MIN_IC
        base = report.get("baseline_atr_ic")
        return ic >= floor and (base is None or ic >= 0.9 * base)
    return ic > S.DIR_MIN_IC


def refit_models(fs: FeatureSet, data_dir: Path = S.DATA_DIR, force: bool = False,
                 now: Optional[datetime] = None) -> Dict[str, Any]:
    """Refit each model when due; promote only a model that passes its held-out gate."""
    now = now or datetime.now(timezone.utc)
    reg = load_registry(data_dir)
    summary: Dict[str, Any] = {}
    for kind in KINDS:
        entry = reg.setdefault(kind, {"active": None, "history": []})
        active = entry.get("active")
        if active and not force:
            fitted = datetime.fromisoformat(active["fitted_at"])
            if now - fitted < timedelta(days=S.REFIT_EVERY_DAYS):
                summary[kind] = {"action": "kept", "reason": "fresh"}
                continue
        report = holdout_report(fs, kind)
        if report is None:
            summary[kind] = {"action": "kept", "reason": "insufficient_data"}
            continue
        if not passes_gate(kind, report):
            entry["history"].append({"at": now.isoformat(), "action": "rejected", "report": report})
            summary[kind] = {"action": "rejected", "report": report}
            continue
        model = fit_ridge(fs, kind, fs.n)
        if model is None:
            summary[kind] = {"action": "kept", "reason": "fit_failed"}
            continue
        entry["active"] = {"fitted_at": now.isoformat(), "report": report, "model": model.to_dict()}
        entry["history"].append({"at": now.isoformat(), "action": "promoted", "report": report,
                                 "trained_through": model.trained_through})
        entry["history"] = entry["history"][-30:]
        summary[kind] = {"action": "promoted", "report": report, "trained_through": model.trained_through}
    _save_registry(reg, data_dir)
    return summary
