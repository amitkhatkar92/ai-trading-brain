"""Candidate ranking v2 (DTA-SELECTION-V2-001).

Audit of the scanner's candidate score (300 liquid stocks, 2024-09..2026-12, next-5-session excess return):
the legacy score has no selection value (top-fifth minus bottom-fifth +0.06%, t 0.4) and two of its parts are
inverse (RSI sweet spot -0.30%, volatility sweet spot -0.39%). The solid factors are 12-1 month momentum
(+0.68% per 5 sessions, t 2.8; +1.41% net over 20 sessions for the top fifth) and closeness to the 20-day range
extreme (+0.43%, t 3.2).

v2 ranks by those two: 0.6 x momentum percentile among today's candidates + 0.4 x proximity. It only
ORDERS candidates (KDA still decides). Candidates the legacy score would drop below MIN_PREPARED_SCORE stay
dropped, so the pool is the same and only its order (and so what survives the caps) changes.

Safety: ENABLE_SCORE_V2 switches it off; it also switches itself off if the shadow bench shows v2's picks
CLEARLY worse than the legacy picks (evidence policy). Never raises.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional, Sequence

from utils import get_logger

log = get_logger(__name__)

W_MOMENTUM = 0.6
W_PROXIMITY = 0.4
MOM_WINDOW = 251              # closes needed: price 20 sessions ago over price 250 sessions ago
STEP_LIMIT = 0.25             # a one-day move beyond this inside the window is a split/demerger step
BENCH_DIR = os.path.join("data", "shadow_bench")
OLD_COMPONENT, NEW_COMPONENT = "rank_old_top20", "rank_v2_top20"
MIN_DATES_FOR_VERDICT = 15


def momentum_12_1(closes: Sequence[float]) -> Optional[float]:
    """Return from 250 to 20 sessions ago. None when history is short or a split-like step sits in the window."""
    try:
        n = len(closes)
        if n < MOM_WINDOW:
            return None
        win = [float(x) for x in closes[-MOM_WINDOW:-20]]
        if any(x <= 0 for x in win):
            return None
        for a, b in zip(win, win[1:]):
            if abs(b / a - 1) > STEP_LIMIT:
                return None
        return win[-1] / win[0] - 1
    except Exception:
        return None


def proximity(ltp: float, resistance: float, support: float) -> float:
    """Closeness to either end of the 20-day range, 0..1 (same definition as the legacy score's setup term)."""
    try:
        rng = max(resistance - support, 1.0)
        d_res = max(resistance - ltp, 0.0) / rng
        d_sup = max(ltp - support, 0.0) / rng
        return 1.0 - min(min(d_res, d_sup) * 2.5, 1.0)
    except Exception:
        return 0.0


def percentiles(values: Dict[str, Optional[float]]) -> Dict[str, float]:
    """Rank percentile (0..1) of each non-None value among the others."""
    items = [(k, v) for k, v in values.items() if v is not None]
    if len(items) < 20:
        return {}
    order = sorted(items, key=lambda kv: kv[1])
    n = len(order)
    return {k: i / (n - 1) for i, (k, _) in enumerate(order)}


def v2_raw(mom_pct: Optional[float], prox: float) -> float:
    return W_MOMENTUM * (0.5 if mom_pct is None else mom_pct) + W_PROXIMITY * prox


DISTRIBUTION_FILE = os.path.join("data", "momentum_distribution.json")
SHADOW_COMPONENT = "low_momentum_buys"


def save_distribution(values: Dict[str, Optional[float]], path: Optional[str] = None) -> None:
    """Store the universe's momentum values so a name outside the candidate file can be placed in them."""
    try:
        from datetime import date
        ordered = sorted(v for v in values.values() if v is not None)
        if len(ordered) < 100:
            return
        path = path or DISTRIBUTION_FILE
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"date": date.today().isoformat(), "values": [round(v, 5) for v in ordered]}, fh)
        os.replace(tmp, path)
    except OSError as exc:
        log.debug("[ScoreV2] momentum distribution not saved: %s", exc)


def universe_percentile(momentum: Optional[float], path: Optional[str] = None) -> Optional[float]:
    """Percentile (0..1) of a 12-1 momentum value within the last stored universe; None when unknown."""
    if momentum is None:
        return None
    try:
        from bisect import bisect_left
        with open(path or DISTRIBUTION_FILE, encoding="utf-8") as fh:
            values = json.load(fh)["values"]
        return round(min(bisect_left(values, float(momentum)) / (len(values) - 1), 1.0), 3)
    except (OSError, ValueError, KeyError, ZeroDivisionError):
        return None


def split_by_momentum(signals: List[Any], minimum: float) -> tuple:
    """(kept, shadowed): equity BUYs of the carry lane below the momentum minimum, or of unknown momentum, are
    shadowed. Shorts, options, arbitrage and the engine and sleeve lanes are never touched."""
    kept, shadowed = [], []
    for s in signals:
        carry_buy = (getattr(s.direction, "value", s.direction) == "BUY"
                     and getattr(s.signal_type, "value", s.signal_type) == "equity"
                     and not getattr(s, "selection_engine", False) and not getattr(s, "positional_sleeve", False))
        pct = getattr(s, "momentum_pct", None)
        (shadowed if minimum > 0 and carry_buy and (pct is None or pct < minimum) else kept).append(s)
    return kept, shadowed


# ── live switch ─────────────────────────────────────────────────────────────
_CACHE: Dict[str, Any] = {"at": 0.0, "mtime": None, "value": True}


def _results(component: str, bench_dir: str) -> Dict[str, float]:
    """date -> mean signed excess of that component's resolved 5-session rows."""
    path = os.path.join(bench_dir, f"{component}.results.jsonl")
    by: Dict[str, List[float]] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    by.setdefault(r["date"], []).append(float(r["excess_signed"]))
                except (ValueError, KeyError):
                    continue
    except OSError:
        return {}
    return {d: sum(v) / len(v) for d, v in by.items()}


def bench_verdict(bench_dir: str = BENCH_DIR, new_component: str = NEW_COMPONENT,
                  old_component: str = OLD_COMPONENT) -> Dict[str, Any]:
    """Paired by date: new top-N minus old top-N, 5-session excess. Verdict from the evidence policy."""
    from research_governance.evidence_policy import mean_verdict, UNDECIDED
    new, old = _results(new_component, bench_dir), _results(old_component, bench_dir)
    diffs = [(new[d] - old[d]) * 100 for d in sorted(set(new) & set(old))]
    if len(diffs) < MIN_DATES_FOR_VERDICT:
        return {"dates": len(diffs), "needs": MIN_DATES_FOR_VERDICT, "mean_diff_pct": None, "verdict": UNDECIDED}
    return {"dates": len(diffs), "needs": MIN_DATES_FOR_VERDICT, "mean_diff_pct": round(sum(diffs) / len(diffs), 3),
            "verdict": mean_verdict(diffs, 0.0, MIN_DATES_FOR_VERDICT)}


def enabled(bench_dir: str = BENCH_DIR, max_age_s: float = 3600.0) -> bool:
    """Config switch, then the automatic fallback. Fails open to the configured default."""
    try:
        import config
        if not getattr(config, "ENABLE_SCORE_V2", True):
            return False
        now = time.time()
        if now - _CACHE["at"] < max_age_s:
            return bool(_CACHE["value"])
        from research_governance.evidence_policy import BAD
        ok = bench_verdict(bench_dir)["verdict"] != BAD
        _CACHE.update({"at": now, "value": ok})
        if not ok:
            log.warning("[ScoreV2] shadow bench shows v2 picks clearly worse than legacy: falling back to the legacy score")
        return ok
    except Exception:
        return True


def apply_to_candidates(processed: List[Dict[str, Any]], floor: float) -> int:
    """Re-order scanner candidates by v2. Sets mom_pct/score_v2 on every row; replaces `score` only for rows the
    legacy score already admits (>= floor), mapping v2 into [floor, 1]. Returns how many rows changed order basis."""
    try:
        momentum = {r["symbol"]: r.get("mom_12_1") for r in processed}
        pct = percentiles(momentum)
        save_distribution(momentum)
        use = enabled()
        updates = []
        for r in processed:
            mp = pct.get(r["symbol"])
            raw = v2_raw(mp, float(r.get("proximity", 0.0)))
            updates.append((r, mp, raw))
        changed = 0
        for r, mp, raw in updates:          # nothing is mutated unless every row computed
            r["score_v1"] = r.get("score", 0.0)
            r["mom_pct"] = None if mp is None else round(mp, 3)
            r["score_v2"] = round(raw, 4)
            if use and r["score_v1"] >= floor:
                r["score"] = round(floor + (1.0 - floor) * raw, 4)
                changed += 1
        log.info("[ScoreV2] applied=%s rows=%d with_momentum=%d", use, len(processed), len(pct))
        return changed
    except Exception as exc:
        log.warning("[ScoreV2] failed, legacy score kept: %s", exc)
        return 0
