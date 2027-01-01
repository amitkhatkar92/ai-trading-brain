"""Experiment governor: no experiment may wait without a decision.

Reads research_governance/experiments.json (versioned config, edited with the
evidence behind each decision).  The daily check flags experiments whose decision
date has arrived while their recorded decision is still a "wait" (CONTINUE,
CONTINUE_BRIEFLY, AWAITING_OWNER), or whose record is incomplete.  Read-only with
respect to trading; it only reports.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date
from typing import Dict, List, Optional

from utils import get_logger

log = get_logger(__name__)

REGISTRY_PATH = os.path.join(os.path.dirname(__file__), "experiments.json")
STATE_PATH = os.path.join("data", "research_governance", "alert_state.json")

REQUIRED_FIELDS = ("id", "objective", "baseline", "started", "observations", "validation_period",
                   "success_criteria", "failure_criteria", "decision_date", "decision", "next_action")
WAITING_DECISIONS = {"CONTINUE", "CONTINUE_BRIEFLY", "AWAITING_OWNER", "UNDECIDED"}
FINAL_DECISIONS = {"PROMOTE", "REDESIGN", "DISCONTINUE"}
VALID_DECISIONS = WAITING_DECISIONS | FINAL_DECISIONS


def load_registry(path: Optional[str] = None) -> List[Dict]:
    with open(path or REGISTRY_PATH, encoding="utf-8") as f:
        return list(json.load(f).get("experiments", []))


class ExperimentStopped(RuntimeError):
    """The registry has discontinued this experiment."""


def require_running(experiment_id: str, registry_path: Optional[str] = None) -> None:
    """Raise ExperimentStopped when the registry says DISCONTINUE.

    Makes the registry's decision binding: discontinued experiments used to keep running every evening
    because nothing read the decision. Unknown ids and an unreadable registry never stop anything."""
    try:
        record = next((e for e in load_registry(registry_path) if e.get("id") == experiment_id), None)
    except (OSError, ValueError):
        return
    if record and record.get("decision") == "DISCONTINUE":
        raise ExperimentStopped(f"{experiment_id} discontinued on {record.get('decision_date')}")


def validate(experiments: List[Dict]) -> List[str]:
    """Return a list of problems (empty when every record is complete)."""
    problems, seen = [], set()
    for e in experiments:
        eid = e.get("id", "<missing id>")
        if eid in seen:
            problems.append(f"{eid}: duplicate id")
        seen.add(eid)
        for k in REQUIRED_FIELDS:
            if not str(e.get(k, "")).strip():
                problems.append(f"{eid}: missing {k}")
        if e.get("decision") not in VALID_DECISIONS:
            problems.append(f"{eid}: decision '{e.get('decision')}' not in {sorted(VALID_DECISIONS)}")
        try:
            date.fromisoformat(str(e.get("decision_date")))
        except ValueError:
            problems.append(f"{eid}: decision_date is not an ISO date")
    return problems


def overdue(experiments: List[Dict], today: Optional[date] = None) -> List[Dict]:
    today = today or date.today()
    out = []
    for e in experiments:
        try:
            due = date.fromisoformat(str(e.get("decision_date")))
        except ValueError:
            continue
        if e.get("decision") in WAITING_DECISIONS and due <= today:
            out.append(e)
    return out


def _load_state() -> Dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(state: Dict) -> None:
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=1)
        os.replace(tmp, STATE_PATH)
    except Exception:
        log.debug("[Governor] state write failed", exc_info=True)


def run_daily_check(today: Optional[date] = None, notify=None, registry_path: Optional[str] = None) -> Dict:
    """Never raises. Alerts once per (experiment, decision_date)."""
    try:
        today = today or date.today()
        exps = load_registry(registry_path)
        problems = validate(exps)
        late = overdue(exps, today)
        state = _load_state()
        alerted = set(state.get("alerted", []))
        fresh = [e for e in late if f"{e['id']}@{e['decision_date']}" not in alerted]
        if fresh and notify:
            try:
                notify("Experiments past their review date (review the evidence; if it is too thin to be clearly "
                       "good or clearly bad, record UNDECIDED and keep collecting. Do not discontinue on thin evidence):\n" +
                       "\n".join(f"- {e['id']} (due {e['decision_date']}): {e['next_action'][:140]}" for e in fresh))
                alerted.update(f"{e['id']}@{e['decision_date']}" for e in fresh)
            except Exception:
                log.debug("[Governor] notify failed", exc_info=True)
        _save_state({"alerted": sorted(alerted), "checked": today.isoformat()})
        summary = {"total": len(exps), "overdue": [e["id"] for e in late], "problems": problems,
                   "waiting": sum(1 for e in exps if e.get("decision") in WAITING_DECISIONS),
                   "decided": sum(1 for e in exps if e.get("decision") in FINAL_DECISIONS)}
        log.info("[ExperimentGovernor] total=%d decided=%d waiting=%d overdue=%s problems=%d",
                 summary["total"], summary["decided"], summary["waiting"], summary["overdue"], len(problems))
        return summary
    except Exception as exc:  # pragma: no cover - last-resort guard
        log.warning("[ExperimentGovernor] check failed: %s", exc)
        return {"error": str(exc)}
