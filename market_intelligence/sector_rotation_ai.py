"""
Sector Rotation AI — Layer 2 Agent 3
=======================================
Detects inter-sector money flows and generates a ranked list of
sectors receiving capital inflows vs those seeing outflows.

Example output:
  Capital moving to:
    1. PSU Banks
    2. Capital Goods
    3. Defence
"""

from __future__ import annotations
from typing import Any, Dict, List

from models.market_data  import SectorFlow
from models.agent_output import AgentOutput
from utils import get_logger

log = get_logger(__name__)

SECTOR_INDICES = {
    "PSU Banks":      "NIFTY PSU BANK",
    "IT":             "NIFTY IT",
    "Pharma":         "NIFTY PHARMA",
    "Auto":           "NIFTY AUTO",
    "FMCG":           "NIFTY FMCG",
    "Private Banks":  "NIFTY BANK",
    "Metal":          "NIFTY METAL",
    "Energy":         "NIFTY ENERGY",
    "Realty":         "NIFTY REALTY",
}
MIN_LIVE_SECTORS = 4          # fewer live sector indices than this: no ranking is better than a wrong one


class SectorRotationAI:
    """Ranks sectors by their index's move on the day. Only sectors with a live index quote are ranked."""

    def __init__(self):
        log.info("[SectorRotationAI] Initialised.")

    def analyse(self, raw_data: Dict[str, Any]) -> AgentOutput:
        indices = raw_data.get("indices", {})
        flows: List[SectorFlow] = []

        for sector, index_symbol in SECTOR_INDICES.items():
            idx = indices.get(index_symbol, {})
            if idx.get("source") != "LIVE":
                continue                      # a missing or simulated index must never rank a sector
            # DTA-REAL-MARKET-INPUTS-001: the old flow score added index volume / 1e6 x 0.3; index volume is 0 on the
            # live feed (and was random on the simulated one), so it only ever added noise. The day's move is the signal.
            flow_score = float(idx.get("change_pct", 0.0))
            flows.append(SectorFlow(
                sector_name=sector,
                flow_score=round(flow_score, 3),
                rank=0,
            ))

        flows.sort(key=lambda x: x.flow_score, reverse=True)
        for rank, flow in enumerate(flows, 1):
            flow.rank = rank

        if len(flows) < MIN_LIVE_SECTORS:
            log.info("[SectorRotationAI] only %d live sector indices: no ranking this cycle.", len(flows))
            return AgentOutput(
                agent_name="SectorRotationAI", status="ok", summary="Sector data incomplete: no ranking",
                confidence=0.0, data={"flows": flows, "leaders": []},
            )

        top_sectors = [f.sector_name for f in flows[:3]]
        summary = f"Top inflow sectors: {', '.join(top_sectors)}"
        log.info("[SectorRotationAI] %s", summary)

        return AgentOutput(
            agent_name="SectorRotationAI",
            status="ok",
            summary=summary,
            confidence=7.5,
            data={"flows": flows, "leaders": top_sectors},
        )
