"""
Event calendar (DTA-EVENT-CALENDAR-001)
=======================================
One verified list of scheduled market-moving events, used by both
MarketDistortionScanner (central-bank flag) and EventDetectionAI.

Sources (checked 2026-12-10):
  * FOMC decision days  - federalreserve.gov calendar and the 2026-11-12
    revised 2027 schedule (the 2027-10-27 meeting has no policy decision).
  * RBI MPC decision days - RBI press release of 2026-03-23 (third day of each
    meeting).
  * US CPI and US jobs report - BLS schedule of releases (08:30 ET).
  * ECB decision days - ecb.europa.eu calendar; Bank of Japan - BoJ schedule
    published 2026-07-31.
  * Union Budget 2027-02-01 - press reports only (verified=False).
  * Indian elections - no dates announced yet; see the note below.

`date` is the announcing country's local decision day. `resolve_hour_ist` is the
IST hour by which the news is out; None means it lands after the Indian close
(US events: FOMC about 00:30 IST next day, CPI 19:00 IST same day), so Indian
positions carried through that session face the reaction as an opening gap.

Extend this file when new schedules are published; nothing else holds dates.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List


def _ev(d: str, name: str, impact: str, sectors: List[str],
        resolve_hour_ist, kind: str, verified: bool = True) -> Dict[str, Any]:
    return {"date": d, "name": name, "impact": impact, "sectors": sectors,
            "resolve_hour_ist": resolve_hour_ist, "kind": kind, "verified": verified}


_FOMC_2026 = ["2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
              "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09"]
_FOMC_2027 = ["2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
              "2027-07-28", "2027-09-15", "2027-11-17"]
_RBI = ["2026-04-08", "2026-06-05", "2026-08-05", "2026-10-07",
        "2026-12-04", "2027-02-05"]
_US_CPI = ["2026-12-10", "2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13"]
# BLS Employment Situation, 08:30 ET = 19:00 IST (after the Indian close)
_US_NFP = ["2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02", "2027-05-07"]
# ECB decision 14:15 CET = about 18:45 IST (after the close); ecb.europa.eu calendar
_ECB = ["2026-12-17", "2027-02-04", "2027-03-18", "2027-04-29", "2027-06-10",
        "2027-07-22", "2027-09-09", "2027-10-28", "2027-12-16"]
# Bank of Japan decision day (second day of the meeting), announced around
# midday JST = before 11:00 IST, so resolved inside the Indian session; BoJ
# 2027 schedule published 2026-07-31.
_BOJ = ["2026-12-18", "2027-01-22", "2027-03-18", "2027-04-28", "2027-06-11",
        "2027-07-22", "2027-09-22", "2027-10-29"]

# NOT in this list on purpose: Indian state/general election dates. As of
# 2026-12-10 the Election Commission had announced none (UP, Punjab,
# Uttarakhand, Goa, Manipur are expected Feb-Mar 2027; announcement expected
# around mid-January). Add the voting and counting dates here once announced.

EVENTS: List[Dict[str, Any]] = (
    [_ev(d, "US Fed FOMC decision", "HIGH", ["All"], None, "FOMC")
     for d in _FOMC_2026 + _FOMC_2027]
    + [_ev(d, "RBI Monetary Policy decision", "HIGH", ["Banking"], 11, "RBI")
       for d in _RBI]
    + [_ev(d, "US CPI Release", "HIGH", ["All"], None, "US_CPI") for d in _US_CPI]
    + [_ev(d, "US jobs report (NFP)", "HIGH", ["All"], None, "US_NFP") for d in _US_NFP]
    + [_ev(d, "ECB rate decision", "MEDIUM", ["Banking"], None, "ECB") for d in _ECB]
    + [_ev(d, "Bank of Japan rate decision", "MEDIUM", ["All"], 11, "BOJ") for d in _BOJ]
    # Press reports (Economic Times, BusinessToday) say 1 Feb 2027 with the
    # Economic Survey on 29 or 31 Jan; no Parliament notice seen yet.
    + [_ev("2027-02-01", "Union Budget (expected date)", "HIGH", ["All"], 13,
           "BUDGET", verified=False)]
)

# BoJ is excluded here: it would add stress points on days the old scanner never flagged.
_KINDS_FOR_SCANNER = {"FOMC", "RBI", "US_CPI", "US_NFP", "ECB"}


def events_on(d: date) -> List[Dict[str, Any]]:
    iso = d.isoformat()
    return [e for e in EVENTS if e["date"] == iso]


def carry_gap_risk_events(d: date) -> List[Dict[str, Any]]:
    """HIGH-impact events announced after the Indian close on day `d`: a
    delivery position bought on `d` holds the reaction as an opening gap."""
    return [e for e in events_on(d)
            if e["impact"] == "HIGH" and e["resolve_hour_ist"] is None]


def known_events_dict() -> Dict[str, Dict[str, Any]]:
    """Shape EventDetectionAI expects: one dict per date (names merged)."""
    out: Dict[str, Dict[str, Any]] = {}
    for e in EVENTS:
        cur = out.get(e["date"])
        if cur is None:
            out[e["date"]] = {k: e[k] for k in ("name", "impact", "sectors", "resolve_hour_ist")}
        else:
            cur["name"] = f'{cur["name"]} + {e["name"]}'
            if cur["resolve_hour_ist"] is not None and e["resolve_hour_ist"] is None:
                cur["resolve_hour_ist"] = None
    return out


def central_bank_dates() -> Dict[str, str]:
    """Dates MarketDistortionScanner flags as a central-bank / macro event day.
    After-close events are also flagged on the following day (reaction day)."""
    out: Dict[str, str] = {}
    for e in EVENTS:
        if e["kind"] not in _KINDS_FOR_SCANNER:
            continue
        out[e["date"]] = e["name"]
        if e["resolve_hour_ist"] is None:
            nxt = (date.fromisoformat(e["date"]) + timedelta(days=1)).isoformat()
            out.setdefault(nxt, e["name"] + " (reaction day)")
    return out
