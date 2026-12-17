"""KDA v2 conviction (DTA-KDA-V2-001).

Audit of KDA (2026-12-17) on about 6,300 unique BUY decisions: its authority score, sample count, stability and
its own expected move have zero rank correlation with the next 5 or 20 sessions' excess return, and it says BUY on
about 95% of what the scanner shows it. The conviction built from them (7 or 8 by sample size, plus a win-rate
term, and only for VALIDATED/DECISION_ELIGIBLE states) therefore ranked trades by how much history existed, and
gave nothing at all (rank 0) to USEFUL/DEVELOPING decisions. The Debate score that ranks trades under the final
position cap is no better (rank correlation 0.002; 374 of 381 BUYs approved).

The one input with measured value is 12-1 month momentum (top-fifth +0.68% per 5 sessions, t 2.8; +1.41% net over
20 sessions). v2 conviction is therefore  6.5 + 3.0 x momentum percentile  (6.5 to 9.5, the same range the legacy
value lives in, so position sizing keeps its scale). It lifts nothing above the existing quality gates and removes
nothing: it only orders trades and scales size, for equity BUYs whose scan carried a momentum percentile.

The legacy conviction stays on the signal (`kda_conviction_legacy`) and both rankings are logged to the shadow
bench every day (`kda_rank_v2_top5`, `kda_rank_legacy_top5`) and scored at 5 and 20 sessions. If the bench shows
v2 CLEARLY worse (evidence policy, 15 dates) the system returns to the legacy conviction by itself;
ENABLE_KDA_V2=false does it immediately. Never raises.
"""
from __future__ import annotations

import os
import time
from datetime import date
from typing import Any, Dict, Iterable, List, Optional

from utils import get_logger

log = get_logger(__name__)

BASE = 6.5
SPAN = 3.0
NEW_COMPONENT, OLD_COMPONENT = "kda_rank_v2_top5", "kda_rank_legacy_top5"
TOP_N = 5
MIN_POOL = 8                 # log the day's comparison only from a cycle with at least this many authorised BUYs
SOURCE = "V2_MOMENTUM"
_CACHE: Dict[str, Any] = {"at": 0.0, "value": True}


def conviction_v2(momentum_pct: Optional[float]) -> Optional[float]:
    try:
        if momentum_pct is None:
            return None
        return round(BASE + SPAN * min(max(float(momentum_pct), 0.0), 1.0), 2)
    except Exception:
        return None


def enabled(bench_dir: Optional[str] = None, max_age_s: float = 3600.0) -> bool:
    """Config switch, then the automatic fallback. Fails open to v2 (the configured default)."""
    try:
        import config
        if not getattr(config, "ENABLE_KDA_V2", True):
            return False
        now = time.time()
        if now - _CACHE["at"] < max_age_s:
            return bool(_CACHE["value"])
        from opportunity_engine import score_v2 as s2
        from research_governance.evidence_policy import BAD
        v = s2.bench_verdict(bench_dir or s2.BENCH_DIR, NEW_COMPONENT, OLD_COMPONENT)
        ok = v["verdict"] != BAD
        _CACHE.update({"at": now, "value": ok})
        if not ok:
            log.warning("[KDA-V2] shadow bench shows v2 ranking clearly worse than the legacy one: using legacy conviction")
        return ok
    except Exception:
        return True


def _is_equity_buy(sig: Any) -> bool:
    try:
        st = getattr(getattr(sig, "signal_type", None), "value", getattr(sig, "signal_type", None))
        dr = getattr(getattr(sig, "direction", None), "value", getattr(sig, "direction", None))
        return str(st).lower() == "equity" and str(dr).upper() in ("BUY", "LONG")
    except Exception:
        return False


def apply(sig: Any, kda_decision: Optional[str]) -> Optional[float]:
    """Called after the legacy conviction is set. Keeps the legacy value, and when v2 applies puts the v2 value in
    `kda_conviction`. Returns the conviction now on the signal. Never raises."""
    try:
        legacy = getattr(sig, "kda_conviction", None)
        sig.kda_conviction_legacy = legacy
        sig.kda_conviction_source = "LEGACY"
        if kda_decision != "KNOWLEDGE_BUY" or not _is_equity_buy(sig):
            return legacy
        v2 = conviction_v2(getattr(sig, "momentum_pct", None))
        if v2 is None or not enabled():
            return legacy
        sig.kda_conviction = v2
        sig.kda_conviction_source = SOURCE
        return v2
    except Exception:
        return getattr(sig, "kda_conviction", None)


def rank_key(sig: Any, decision: Any) -> tuple:
    """Key for the final position cap (highest first): v2 conviction when the signal carries it, otherwise the
    Debate score the cap used before; Debate score breaks ties."""
    try:
        score = float(getattr(decision, "confidence_score", 0.0) or 0.0)
    except Exception:
        score = 0.0
    try:
        if getattr(sig, "kda_conviction_source", None) == SOURCE and getattr(sig, "kda_conviction", None) is not None:
            return (float(sig.kda_conviction), score)
    except Exception:
        pass
    return (score, score)


def log_shadow_pair(signals: Iterable[Any], trade_date: Optional[str] = None, out_dir: Optional[str] = None) -> Dict[str, Any]:
    """Once per day, from the first cycle with a real pool: log the top 5 by v2 conviction and the top 5 by the
    legacy conviction (None counts as 0, as the capital engine treats it) to the shadow bench. Never raises."""
    try:
        from shadow_bench import bench as sb
        out_dir = out_dir or sb.OUT_DIR
        day = trade_date or date.today().isoformat()
        pool = [s for s in signals if _is_equity_buy(s) and getattr(s, "kda_decision", None) == "KNOWLEDGE_BUY"
                and getattr(s, "momentum_pct", None) is not None]
        if len(pool) < MIN_POOL:
            return {"status": "POOL_TOO_SMALL", "pool": len(pool)}
        if any(r.get("date") == day for r in sb._read(sb._path(NEW_COMPONENT, out_dir))):
            return {"status": "ALREADY_LOGGED"}
        v2 = sorted(pool, key=lambda s: (conviction_v2(s.momentum_pct) or 0.0), reverse=True)[:TOP_N]
        old = sorted(pool, key=lambda s: ((s.kda_conviction_legacy if getattr(s, "kda_conviction_legacy", None) is not None else 0.0),
                                          float(getattr(s, "scanner_score", 0.0) or 0.0)), reverse=True)[:TOP_N]
        for s in v2:
            sb.log_shadow(NEW_COMPONENT, s.symbol, "BUY", getattr(s, "entry_price", 0), {"mom_pct": s.momentum_pct}, day, out_dir)
        for s in old:
            sb.log_shadow(OLD_COMPONENT, s.symbol, "BUY", getattr(s, "entry_price", 0),
                          {"legacy": getattr(s, "kda_conviction_legacy", None)}, day, out_dir)
        log.info("[KDA-V2] shadow pair logged: pool=%d v2=%s legacy=%s", len(pool), [s.symbol for s in v2], [s.symbol for s in old])
        return {"status": "OK", "pool": len(pool)}
    except Exception as exc:
        log.warning("[KDA-V2] shadow pair failed: %s", exc)
        return {"status": "ERROR"}
