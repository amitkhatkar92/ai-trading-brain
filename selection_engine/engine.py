"""Selection Engine entry points: one idempotent daily run, plus status for monitoring."""
from __future__ import annotations

import logging
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

from selection_engine import settings as S
from selection_engine.dataset import FeatureSet, load_feature_set
from selection_engine.models import load_registry, refit_models, walk_forward
from selection_engine.ranking import build_ranks, load_ranks, rank_scores, save_ranks
from selection_engine.scorecard import (
    load_allocation, read_scorecard, record_score, score_day, score_gate, update_allocation,
)

log = logging.getLogger(__name__)


def backfill_scorecard(fs: FeatureSet, days: int = 120, with_intraday: bool = True,
                       data_dir: Path = S.DATA_DIR) -> int:
    """Seed the scorecard with walk-forward would-be results so allocation starts from evidence."""
    end = fs.n - 2                       # the last day with a next-session outcome
    start = max(0, end - days)
    mag = walk_forward(fs, "mag", start, end + 1)
    direction = walk_forward(fs, "dir", start, end + 1)
    have = {r["as_of"] for r in read_scorecard(data_dir)}
    bars_cache: Dict[str, Any] = {}
    written = 0
    for j in range(start, end + 1):
        if j not in mag or j not in direction:
            continue
        as_of = fs.dates[j].date().isoformat()
        if as_of in have:
            continue
        ranks = rank_scores(fs, j, mag[j], direction[j], mag_label="WALK_FORWARD", dir_label="WALK_FORWARD")
        if ranks is None:
            continue
        recent = (date.today() - fs.dates[j].date()).days <= 55
        rec = score_day(fs, ranks, intraday=with_intraday and recent, bars_cache=bars_cache,
                        source="WALK_FORWARD_SEED")
        if rec is not None:
            record_score(rec, data_dir)
            written += 1
    return written


def score_pending(fs: FeatureSet, data_dir: Path = S.DATA_DIR) -> int:
    """Score every saved day whose next session is now in the data and is not yet scored LIVE."""
    done = {r["as_of"] for r in read_scorecard(data_dir) if r.get("source") == "LIVE"}
    written = 0
    bars_cache: Dict[str, Any] = {}
    for path in sorted((data_dir / "ranks").glob("RANKS_*.json")):
        as_of = path.stem.replace("RANKS_", "")
        if as_of in done:
            continue
        ranks = load_ranks(as_of, data_dir)
        if not ranks:
            continue
        rec = score_day(fs, ranks, intraday=True, bars_cache=bars_cache, source="LIVE")
        if rec is not None:
            record_score(rec, data_dir)
            written += 1
    return written


def run_daily(data_dir: Path = S.DATA_DIR, force_refit: bool = False, seed_days: int = 120,
              with_intraday: bool = True) -> Dict[str, Any]:
    """Refit if due, build today's ranks and pool, score finished days, update allocation and gate.

    Idempotent and safe to call at any time; never raises.
    """
    out: Dict[str, Any] = {"at": datetime.now().isoformat(timespec="seconds")}
    try:
        fs = load_feature_set()
        out["bars_through"] = str(fs.dates[-1].date())
        out["models"] = refit_models(fs, data_dir, force=force_refit)
        ranks = build_ranks(fs, data_dir=data_dir)
        if ranks:
            save_ranks(ranks, data_dir)
            out["ranks"] = {k: ranks[k] for k in ("as_of", "trade_date", "universe_n", "mag_model", "dir_model",
                                                  "final_up", "final_down")}
        else:
            out["ranks"] = None
        if not read_scorecard(data_dir):
            out["seeded"] = backfill_scorecard(fs, days=seed_days, with_intraday=with_intraday, data_dir=data_dir)
        out["scored"] = score_pending(fs, data_dir)
        out["allocation"] = {s: v["state"] for s, v in update_allocation(data_dir).items()}
        out["gate"] = score_gate(fs, data_dir)
    except Exception as exc:
        log.warning("[SelectionEngine] daily run failed: %s", exc, exc_info=True)
        out["error"] = str(exc)
    return out


def status(data_dir: Path = S.DATA_DIR) -> Dict[str, Any]:
    reg = load_registry(data_dir)
    models = {k: ({"trained_through": v["active"]["model"]["trained_through"],
                   "holdout_ic": round(v["active"]["report"]["ic"], 4)} if v.get("active") else None)
              for k, v in reg.items()}
    ranks = load_ranks(data_dir=data_dir)
    score = read_scorecard(data_dir)
    recent = [r for r in score if r.get("source") == "LIVE"][-30:] or score[-30:]
    recall = None
    if recent:
        recall = {"days": len(recent),
                  "up": round(float(np.mean([r["recall_up"] for r in recent])), 2),
                  "down": round(float(np.mean([r["recall_down"] for r in recent])), 2),
                  "random": round(float(np.mean([r["recall_random"] for r in recent])), 2)}
    return {"models": models,
            "ranks": ({k: ranks[k] for k in ("as_of", "trade_date", "universe_n", "direction_active")} if ranks else None),
            "allocation": {s: {"state": v["state"], "reason": v["reason"]} for s, v in load_allocation(data_dir).items()},
            "scorecard_days": len(score), "recall": recall}
