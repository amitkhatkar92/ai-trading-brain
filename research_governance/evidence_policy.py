"""Evidence policy (DTA-EVIDENCE-POLICY-001): never act negatively on thin evidence.

Owner rule 2026-12-17: pausing, rolling back, rejecting or discontinuing a component on a small
sample can put us on the wrong path, and it also stops the evidence that would tell us. Every
automatic negative action therefore asks this module for a verdict with three outcomes:

    CLEARLY_GOOD / CLEARLY_BAD / UNDECIDED

Only CLEARLY_BAD may switch something off. UNDECIDED means: keep it running in shadow or at the
smallest live size and keep collecting. Overlapping observations are counted as fewer independent
ones (`effective_n`). Pure functions, no I/O except `evidence_report`, which only reads.
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, Iterable, Optional

from utils import get_logger

log = get_logger(__name__)

GOOD, BAD, UNDECIDED = "CLEARLY_GOOD", "CLEARLY_BAD", "UNDECIDED"
ALPHA = 0.05
T_CRIT = 1.7          # one-sided about 5% for the sample sizes used here


def effective_n(n: int, overlap: int = 1) -> int:
    """Independent observations when each one overlaps `overlap` neighbours (e.g. 5-session outcomes scored daily)."""
    return max(0, int(n) // max(1, int(overlap)))


def _binom_cdf(k: int, n: int, p: float) -> float:
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(0, max(-1, min(k, n)) + 1))


def proportion_verdict(hits: int, n: int, null: float, min_n: int = 5, alpha: float = ALPHA) -> str:
    """Exact one-sided binomial test of a hit rate against `null`."""
    try:
        if n < min_n:
            return UNDECIDED
        if _binom_cdf(hits, n, null) < alpha:
            return BAD
        if 1 - _binom_cdf(hits - 1, n, null) < alpha:
            return GOOD
    except Exception:
        pass
    return UNDECIDED


def mean_verdict(values: Iterable[float], floor: float = 0.0, min_n: int = 10, t_crit: float = T_CRIT) -> str:
    """Is the mean clearly below / above `floor`? t statistic on the values themselves."""
    try:
        v = [float(x) for x in values]
        n = len(v)
        if n < min_n:
            return UNDECIDED
        mean = sum(v) / n
        sd = (sum((x - mean) ** 2 for x in v) / (n - 1)) ** 0.5
        if sd == 0:
            return BAD if mean < floor else GOOD if mean > floor else UNDECIDED
        t = (mean - floor) / (sd / math.sqrt(n))
        return BAD if t <= -t_crit else GOOD if t >= t_crit else UNDECIDED
    except Exception:
        return UNDECIDED


def correlation_verdict(ic: Optional[float], n: int, overlap: int = 1, min_independent: int = 12) -> str:
    """Is a rank correlation clearly negative/positive given overlapping observations?"""
    if ic is None:
        return UNDECIDED
    ne = effective_n(n, overlap)
    if ne < min_independent:
        return UNDECIDED
    bound = 1.65 / math.sqrt(ne)
    return BAD if ic < -bound else GOOD if ic > bound else UNDECIDED


def may_act_negatively(verdict: str) -> bool:
    return verdict == BAD


# ── daily evidence line ─────────────────────────────────────────────────────
def evidence_report() -> Dict[str, Any]:
    """For each component with an automatic negative action: evidence so far, what the rule needs, verdict.
    Read-only, never raises. Appended to data/research_governance/evidence_status.jsonl by the EOD hook."""
    out: Dict[str, Any] = {}
    try:
        from positional_research import momentum_sleeve as ms
        p = ms.closed_sleeve_pnls()
        pct = [x / ms.NOTIONAL_INR * 100 for x in p]
        out["momentum_sleeve"] = {"n": len(p), "needs": ms.FAIL_MIN_TRADES, "mean_pct_of_notional": round(sum(pct) / len(pct), 2) if pct else None,
                                  "verdict": mean_verdict(pct, 0.0, ms.FAIL_MIN_TRADES)}
    except Exception:
        pass
    try:
        from selection_engine import scorecard as sc, settings as S
        live = sc._live_engine_short_pnls()
        out["engine_shorts_live"] = {"n": len(live), "needs": S.LIVE_GUARD_MIN_TRADES, "net_rs": round(sum(live), 1) if live else None,
                                     "verdict": mean_verdict(live, 0.0, S.LIVE_GUARD_MIN_TRADES)}
    except Exception:
        pass
    try:
        import json
        from research_governance import risk_model as rm
        rows = rm._read_ledger(rm.LEDGER)
        h = rm.live_health(rows)
        out["risk_model"] = {"scored": h["scored"], "independent": effective_n(h["scored"], rm.HORIZON), "needs_independent": rm.MIN_INDEPENDENT,
                             "live_ic": h["ic"], "trusted": h["trusted"]}
    except Exception:
        pass
    try:
        from opportunity_engine import score_v2 as s2
        from shadow_bench import bench as sb
        out["score_v2"] = {**s2.bench_verdict(), "in_use": s2.enabled()}
        sel = {}
        for comp in (s2.OLD_COMPONENT, s2.NEW_COMPONENT, "kda_buys_all"):
            for hold in (sb.HOLD, sb.LONG_HOLD):
                s = sb.summary(comp, hold=hold)
                sel[f"{comp}@{hold}d"] = {"resolved": s.get("resolved"), "mean_excess_pct": s.get("mean_excess_pct"), "verdict": s.get("verdict")}
        out["selection_bench"] = sel
        from knowledge_authority import kda_v2 as kv
        out["kda_v2"] = {**s2.bench_verdict(s2.BENCH_DIR, kv.NEW_COMPONENT, kv.OLD_COMPONENT), "in_use": kv.enabled()}
        for hold in (sb.HOLD, sb.LONG_HOLD):
            for comp in (kv.NEW_COMPONENT, kv.OLD_COMPONENT):
                s = sb.summary(comp, hold=hold)
                sel[f"{comp}@{hold}d"] = {"resolved": s.get("resolved"), "mean_excess_pct": s.get("mean_excess_pct"), "verdict": s.get("verdict")}
    except Exception:
        pass
    return out


def record_daily(path: Optional[str] = None) -> Dict[str, Any]:
    """Append today's evidence status (one line per date) and log it."""
    import json
    import os
    from datetime import date
    path = path or os.path.join("data", "research_governance", "evidence_status.jsonl")
    try:
        rep = evidence_report()
        day = date.today().isoformat()
        rows = []
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                rows = [json.loads(x) for x in fh if x.strip()]
        if not any(r.get("date") == day for r in rows):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"date": day, **rep}) + "\n")
        log.info("[EvidenceStatus] %s", rep)
        return rep
    except Exception as exc:
        log.debug("[EvidenceStatus] failed: %s", exc)
        return {}
