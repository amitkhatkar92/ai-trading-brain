"""Which entries of data/evolved_strategies.json may influence live behaviour (DTA-EDGE-OOS-001).

Audit 2026-12-17: EdgeDiscoveryEngine wrote 62 'approved' rules. Its decision-tree patterns were mined and then
'tested' on the same rows (in-sample), claimed 0.73 mean precision, and fell to the base rate on later data;
mining shuffled labels produced equally impressive claims. They must not be registered as strategies, loaded
into the backtest cache with invented metrics, or offered to the regime controller until they pass a test on
rows that were not used to mine them (`oos_verified`, set by edge_discovery.strategy_tester).

Entries from other sources (the GA in strategy_evolution_ai) are unaffected. The data file itself is not edited.
"""
from __future__ import annotations

from typing import Any, Dict

EDGE_SOURCE = "EdgeDiscoveryEngine"


def is_trusted(params: Dict[str, Any]) -> bool:
    """True unless the entry is an Edge Discovery rule without a held-out verification."""
    try:
        if params.get("source") == EDGE_SOURCE:
            return bool(params.get("oos_verified"))
        return True
    except Exception:
        return False
