"""
opportunity_engine/klp_outcome_engine.py
==========================================
KLP Outcome Engine  —  KLP-002

PURPOSE
-------
Fill outcome fields for pending KLP KNOWLEDGE_OBSERVATION records by
computing the theoretical trade outcome from daily OHLCV price data.

For each observation that has reference_entry/knowledge_target/knowledge_stop_loss
set and at least T+1 data available:

  1. Resolve NSE ticker for yfinance
  2. Fetch T+1 .. T+5 daily OHLCV bars (no intraday — daily resolution only)
  3. Compute target_hit, stop_hit, first_event, theoretical_R
  4. Compute MFE, MAE over T+1..T+5 horizon
  5. Compute T+1, T+3, T+5 return (%) vs reference_entry
  6. Write OUTCOME_UPDATE record (append-only, keyed by obs_id)

OUTCOME STATUSES (first_event field)
-------------------------------------
  TARGET_HIT        — target reached before stop (or alone)
  STOP_HIT          — stop reached before target (or alone)
  OUTCOME_AMBIGUOUS — target and stop both reachable on the same bar
                      (intrabar order cannot be established from daily OHLCV)
  OUTCOME_EXPIRED   — T+5 passed; neither target nor stop reached
  OUTCOME_PENDING   — T+1 is today or future; no data yet
  OUTCOME_NO_DATA   — yfinance returned no data for this symbol/period

LOOK-AHEAD RULES
----------------
• Entry = reference_entry (frozen at scan time — never the T+1 open)
• Target and stop are frozen values from the original KNOWLEDGE_OBSERVATION
• Outcome is evaluated ONLY from T+1 bars onward
• T+0 close / high / low are NOT used for outcome computation

CONTRACT
--------
• Never raises — all public methods swallow exceptions
• Never modifies existing KLP records
• Append-only OUTCOME_UPDATE records with no_lookahead=True
• Dedup: one OUTCOME_UPDATE per obs_id per session
• broker_calls = 0, orders = 0, portfolio_changes = 0
"""
from __future__ import annotations

import json
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

# ── Default data directory ────────────────────────────────────────────────────
_DEFAULT_DATA_DIR = Path(__file__).parent.parent / "data" / "klp"

# ── Horizon ───────────────────────────────────────────────────────────────────
_OUTCOME_HORIZON_DAYS = 5   # T+1 .. T+5

# ── Session-level dedup set ───────────────────────────────────────────────────
_OUTCOMES_WRITTEN_THIS_SESSION: Set[str] = set()
_DEDUP_LOCK = threading.Lock()

# ── Outcome status constants ──────────────────────────────────────────────────
TARGET_HIT        = "TARGET_HIT"
STOP_HIT          = "STOP_HIT"
OUTCOME_AMBIGUOUS = "OUTCOME_AMBIGUOUS"
OUTCOME_EXPIRED   = "OUTCOME_EXPIRED"
OUTCOME_PENDING   = "OUTCOME_PENDING"
OUTCOME_NO_DATA   = "OUTCOME_NO_DATA"

# Written instead of an outcome when the observation's reference price was not a
# real price for its session (simulated / stale fallback). Readers of
# OUTCOME_UPDATE / SCAN_NO_SETUP_OUTCOME never see it, so no return is measured
# from a bad base price; the original numbers are not computed at all.
OUTCOME_INVALID_ENTRY_EVENT = "OUTCOME_INVALID_ENTRY"


class KLPOutcomeEngine:
    """
    Processes pending KLP observations and fills outcome fields.

    Usage:
        engine = KLPOutcomeEngine()
        result = engine.fill_pending_outcomes(["2026-08-19", "2026-08-20"])
        # {"processed": N, "skipped_pending": M, "skipped_no_data": K}

    For testing, inject a _ohlcv_fetcher callable:
        def mock_fetch(symbol, trading_date): return [{"date":..., "open":..., ...}, ...]
        engine = KLPOutcomeEngine(_ohlcv_fetcher=mock_fetch)
    """

    def __init__(
        self,
        data_dir: Optional[Path] = None,
        pit_dir: Optional[Path] = None,
        _ohlcv_fetcher=None,
        _today: Optional[date] = None,
        _entry_checker=None,
    ) -> None:
        self._data_dir     = Path(data_dir) if data_dir else _DEFAULT_DATA_DIR
        self._pit_dir      = Path(pit_dir) if pit_dir else (self._data_dir.parent / "audit" / "dta041")
        self._ohlcv_fetcher = _ohlcv_fetcher or _fetch_ohlcv_yfinance
        self._today        = _today
        self._outcomes_written: Set[str] = set()   # instance-level dedup
        # Injectable like _ohlcv_fetcher: (symbol, trading_date, entry, price_is_live) -> dict
        self._entry_checker = _entry_checker or _default_entry_checker

    def _entry_is_invalid(self, obs: Dict[str, Any], entry: Any) -> Optional[Dict[str, Any]]:
        """Return the check result when the observation's price is provably bad, else None.

        Never raises: a failing check means "cannot tell", which is not invalid.
        """
        try:
            check = self._entry_checker(
                (obs.get("symbol") or "").strip(),
                obs.get("trading_date", ""),
                entry,
                obs.get("price_is_live"),
            )
        except Exception:
            return None
        return check if check.get("status") == "INVALID" else None

    def _build_invalid_entry_record(
        self, obs: Dict[str, Any], check: Dict[str, Any], observation_event_type: str,
    ) -> Dict[str, Any]:
        _obs_id = obs.get("observation_id") or obs.get("obs_id", "")
        return {
            "obs_id":                 _obs_id,
            "observation_id":         _obs_id,
            "event_type":             OUTCOME_INVALID_ENTRY_EVENT,
            "observation_event_type": observation_event_type,
            "ts_utc":                 datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "trading_date":           obs.get("trading_date", ""),
            "symbol":                 obs.get("symbol", ""),
            "direction":              obs.get("direction", ""),
            "reference_entry":        obs.get("reference_entry") or obs.get("ltp"),
            "entry_check":            check,
            "outcome_version":        "KLP_OUTCOME_INVALID_ENTRY_v1",
            "no_lookahead":           True,
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Public API
    # ─────────────────────────────────────────────────────────────────────────

    def fill_pending_outcomes(
        self,
        dates: Optional[List[str]] = None,
        max_items: int = 200,
    ) -> Dict[str, Any]:
        """
        Process all KLP files for the given dates (default: last 7 days).
        max_items bounds how many observations are network-fetched in a
        single call -- prevents a large backlog from making one EOD run
        balloon in duration. Records beyond the cap stay pending for the
        next run. Returns summary stats.  Never raises.
        """
        try:
            return self._fill_impl(dates, max_items)
        except Exception as exc:
            return {"processed": 0, "error": str(exc)}

    def fill_pending_pit_outcomes(
        self,
        dates: Optional[List[str]] = None,
        pit_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """
        Process pending DTA-041 PIT discovery observations and append PIT_OUTCOME records.
        Never raises.
        """
        try:
            return self._fill_pit_impl(dates, pit_dir)
        except Exception as exc:
            return {"processed": 0, "error": str(exc), "skipped_pending": 0, "skipped_no_data": 0, "skipped_dedup": 0}

    def get_pending_count(
        self,
        date_str: Optional[str] = None,
    ) -> int:
        """
        Count KNOWLEDGE_OBSERVATION records without outcome data for date_str.
        Never raises.
        """
        try:
            if date_str is None:
                date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            obs = self._load_pending_obs(date_str)
            return len(obs)
        except Exception:
            return 0

    # ─────────────────────────────────────────────────────────────────────────
    # Implementation
    # ─────────────────────────────────────────────────────────────────────────

    def _fill_impl(self, dates: Optional[List[str]], max_items: int = 200) -> Dict[str, Any]:
        current_today = self._today or date.today()
        if dates is None:
            dates = [str(current_today - timedelta(days=i)) for i in range(1, 8)]

        summary = {
            "processed":         0,
            "skipped_pending":   0,
            "skipped_no_data":   0,
            "skipped_dedup":     0,
            "invalid_entry":     0,
            "error":             None,
        }

        _fetches_done = 0
        for date_str in dates:
            if _fetches_done >= max_items:
                summary["capped"] = True
                break
            pending = self._load_pending_obs(date_str)
            for obs in pending:
                if _fetches_done >= max_items:
                    summary["capped"] = True
                    break
                obs_id = obs.get("observation_id") or obs.get("obs_id", "")
                if obs_id in self._outcomes_written:
                    summary["skipped_dedup"] += 1
                    continue

                _bad = self._entry_is_invalid(obs, obs.get("reference_entry"))
                if _bad is not None:
                    self._write_record(
                        self._build_invalid_entry_record(obs, _bad, "KNOWLEDGE_OBSERVATION"),
                        date_str,
                    )
                    self._outcomes_written.add(obs_id)
                    summary["invalid_entry"] += 1
                    continue

                result = self._compute_outcome(obs)
                _fetches_done += 1
                if result["first_event"] == OUTCOME_PENDING:
                    summary["skipped_pending"] += 1
                    continue
                if result["first_event"] == OUTCOME_NO_DATA:
                    summary["skipped_no_data"] += 1
                    continue

                rec = self._build_outcome_record(obs, result)
                self._write_record(rec, date_str)

                with _DEDUP_LOCK:
                    _OUTCOMES_WRITTEN_THIS_SESSION.add(obs_id)
                self._outcomes_written.add(obs_id)
                summary["processed"] += 1

            # D-009 / KLP-002: Also fill SCAN_NO_SETUP directional outcomes
            no_setup_pending = self._load_pending_no_setup_obs(date_str)
            for obs in no_setup_pending:
                if _fetches_done >= max_items:
                    summary["capped"] = True
                    break
                obs_id = obs.get("observation_id") or obs.get("obs_id", "")
                if obs_id in self._outcomes_written:
                    summary["skipped_dedup"] += 1
                    continue

                _bad = self._entry_is_invalid(obs, obs.get("ltp") or obs.get("reference_ltp"))
                if _bad is not None:
                    self._write_record(
                        self._build_invalid_entry_record(obs, _bad, "SCAN_NO_SETUP"),
                        date_str,
                    )
                    self._outcomes_written.add(obs_id)
                    summary["invalid_entry"] += 1
                    continue

                result = self._compute_no_setup_outcome(obs)
                _fetches_done += 1
                if result.get("outcome_status") == OUTCOME_PENDING:
                    summary["skipped_pending"] += 1
                    continue
                if result.get("outcome_status") == OUTCOME_NO_DATA:
                    summary["skipped_no_data"] += 1
                    continue

                rec = self._build_no_setup_outcome_record(obs, result)
                self._write_record(rec, date_str)

                with _DEDUP_LOCK:
                    _OUTCOMES_WRITTEN_THIS_SESSION.add(obs_id)
                self._outcomes_written.add(obs_id)
                summary["processed"] += 1

            # DTA-041 Phase 2: Also fill pending PIT discovery outcomes
            if _fetches_done < max_items:
                pit_summary = self.fill_pending_pit_outcomes(dates=[date_str])
                summary["processed"] += pit_summary.get("processed", 0)
                summary["skipped_pending"] += pit_summary.get("skipped_pending", 0)
                summary["skipped_no_data"] += pit_summary.get("skipped_no_data", 0)
                summary["skipped_dedup"] += pit_summary.get("skipped_dedup", 0)

        return summary

    def _fill_pit_impl(
        self,
        dates: Optional[List[str]],
        pit_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        p_dir = Path(pit_dir) if pit_dir else self._pit_dir
        if not p_dir.exists():
            return {"processed": 0, "skipped_pending": 0, "skipped_no_data": 0, "skipped_dedup": 0}

        if dates is None:
            today = date.today()
            dates = [str(today - timedelta(days=i)) for i in range(1, 8)]

        summary = {
            "processed":       0,
            "skipped_pending": 0,
            "skipped_no_data": 0,
            "skipped_dedup":   0,
            "error":           None,
        }

        for date_str in dates:
            pit_file = p_dir / f"PIT_DISCOVERY_{date_str}.jsonl"
            if not pit_file.exists():
                continue

            obs_map: Dict[str, Dict[str, Any]] = {}
            outcome_map: Dict[str, Dict[str, Any]] = {}
            events_by_lineage: Dict[str, List[Dict[str, Any]]] = {}

            with pit_file.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    rt = rec.get("record_type")
                    lid = rec.get("lineage_id")
                    if not lid:
                        continue
                    if rt == "PIT_OBSERVATION":
                        obs_map[lid] = rec
                    elif rt == "PIT_OUTCOME":
                        outcome_map[lid] = rec
                    elif rt == "PIT_PIPELINE_EVENT":
                        events_by_lineage.setdefault(lid, []).append(rec)

            for lid, obs in obs_map.items():
                if lid in outcome_map or lid in self._outcomes_written:
                    summary["skipped_dedup"] += 1
                    continue

                symbol = (obs.get("symbol") or "").strip()
                trading_date = obs.get("trading_date", date_str)
                mprops = obs.get("market_properties", {})
                entry = float(mprops.get("price") or 0.0)

                events = events_by_lineage.get(lid, [])
                scanner_evt = next((e for e in events if e.get("stage") == "SCANNER"), None)
                kda_evt = next((e for e in events if e.get("stage") == "KDA"), None)
                debate_evt = next((e for e in events if e.get("stage") == "DEBATE_EXECUTION"), None)

                s_details = scanner_evt.get("details", {}) if scanner_evt else {}
                k_details = kda_evt.get("details", {}) if kda_evt else {}

                direction = (s_details.get("direction") or "BUY").upper()
                if entry <= 0 and s_details.get("entry"):
                    entry = float(s_details.get("entry") or 0.0)

                # PIT lineages have no outcome record type to write an
                # invalid-entry marker into, so a bad price is simply left
                # without an outcome (the check is a cheap local lookup).
                if self._entry_is_invalid({"symbol": symbol, "trading_date": trading_date}, entry) is not None:
                    summary["invalid_entry"] = summary.get("invalid_entry", 0) + 1
                    continue

                target = k_details.get("target")
                stop = k_details.get("stop")
                atr = float(mprops.get("atr") or 0.0)

                target_f = float(target) if target else None
                stop_f = float(stop) if stop else None

                if target_f is None and entry > 0:
                    offset = 2.5 * atr if atr > 0 else entry * 0.03
                    target_f = round(entry + offset if direction == "BUY" else entry - offset, 4)

                if stop_f is None and entry > 0:
                    offset = 1.0 * atr if atr > 0 else entry * 0.015
                    stop_f = round(entry - offset if direction == "BUY" else entry + offset, 4)

                # Check if T+1 is available
                current_today = self._today or date.today()
                try:
                    td = date.fromisoformat(trading_date)
                    if td >= current_today:
                        summary["skipped_pending"] += 1
                        continue
                except Exception:
                    summary["skipped_no_data"] += 1
                    continue

                try:
                    bars = self._ohlcv_fetcher(symbol, trading_date)
                except Exception:
                    summary["skipped_no_data"] += 1
                    continue

                if not bars:
                    summary["skipped_no_data"] += 1
                    continue

                bars = bars[:_OUTCOME_HORIZON_DAYS]

                result = _compute_outcome_from_bars(
                    entry=entry,
                    target=target_f,
                    stop=stop_f,
                    direction=direction,
                    bars=bars,
                )

                if result["first_event"] == OUTCOME_PENDING:
                    summary["skipped_pending"] += 1
                    continue
                if result["first_event"] == OUTCOME_NO_DATA:
                    summary["skipped_no_data"] += 1
                    continue

                # Determine maturity date/time
                first_event_day = result.get("first_event_day")
                if first_event_day:
                    maturity_ts = f"{first_event_day}T15:30:00+00:00"
                else:
                    last_bar_date = bars[-1].get("date", trading_date)
                    maturity_ts = f"{last_bar_date}T15:30:00+00:00"

                is_executed = bool(debate_evt and debate_evt.get("status") == "PASSED")
                outcome_type = "EXECUTED" if is_executed else "COUNTERFACTUAL_RESEARCH"

                outcome_rec = {
                    "record_type": "PIT_OUTCOME",
                    "schema_version": "1.0",
                    "lineage_id": lid,
                    "symbol": symbol,
                    "trading_date": trading_date,
                    "decision_timestamp": obs.get("decision_timestamp"),
                    "outcome_timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "maturity_timestamp": maturity_ts,
                    "outcome_type": outcome_type,
                    "direction": direction,
                    "reference_entry": entry,
                    "target": target_f,
                    "stop": stop_f,
                    "first_event": result.get("first_event"),
                    "first_event_day": result.get("first_event_day"),
                    "target_hit": result.get("target_hit"),
                    "stop_hit": result.get("stop_hit"),
                    "theoretical_R": result.get("theoretical_R"),
                    "t1_ret_pct": result.get("t1_ret_pct"),
                    "t3_ret_pct": result.get("t3_ret_pct"),
                    "t5_ret_pct": result.get("t5_ret_pct"),
                    "mfe_pct": result.get("mfe_pct"),
                    "mae_pct": result.get("mae_pct"),
                    "direction_correct": result.get("direction_correct"),
                    "bars_available": result.get("bars_available", 0),
                    "horizon_days": _OUTCOME_HORIZON_DAYS,
                    "no_lookahead": True,
                    "details": result,
                }

                with _DEDUP_LOCK:
                    with pit_file.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(outcome_rec, sort_keys=True) + "\n")
                    _OUTCOMES_WRITTEN_THIS_SESSION.add(lid)
                self._outcomes_written.add(lid)
                summary["processed"] += 1

        return summary

    def _load_pending_obs(self, date_str: str) -> List[Dict[str, Any]]:
        """Return KNOWLEDGE_OBSERVATION records with null outcome fields."""
        klp_file = self._data_dir / f"KLP_{date_str}.jsonl"
        if not klp_file.exists():
            return []

        # Collect obs_ids that already have outcomes
        completed_obs_ids: Set[str] = set()
        all_obs: List[Dict[str, Any]] = []

        with klp_file.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                et = rec.get("event_type", "")
                if et == "OUTCOME_UPDATE" or (
                    et == OUTCOME_INVALID_ENTRY_EVENT
                    and rec.get("observation_event_type") == "KNOWLEDGE_OBSERVATION"
                ):
                    completed_obs_ids.add(rec.get("observation_id") or rec.get("obs_id", ""))
                elif et == "KNOWLEDGE_OBSERVATION":
                    all_obs.append(rec)

        # Return observations without outcomes that have valid price data
        pending = []
        for obs in all_obs:
            _oid = obs.get("observation_id") or obs.get("obs_id", "")
            if _oid in completed_obs_ids:
                continue
            if not obs.get("reference_entry"):
                continue
            if not obs.get("knowledge_target") and not obs.get("knowledge_stop_loss"):
                continue
            pending.append(obs)
        return pending

    def _compute_outcome(self, obs: Dict[str, Any]) -> Dict[str, Any]:
        """
        Compute outcome fields for a single pending observation.
        Returns a dict with outcome fields (never raises).
        """
        trading_date = obs.get("trading_date", "")
        symbol       = (obs.get("symbol") or "").strip()
        direction    = (obs.get("direction") or "BUY").upper()
        entry        = float(obs.get("reference_entry") or 0.0)
        target       = obs.get("knowledge_target")
        stop         = obs.get("knowledge_stop_loss")

        target_f = float(target) if target else None
        stop_f   = float(stop)   if stop   else None

        # Check if T+1 is available (trading_date must be in the past)
        current_today = self._today or date.today()
        try:
            td = date.fromisoformat(trading_date)
            if td >= current_today:
                return {"first_event": OUTCOME_PENDING}
        except Exception:
            return {"first_event": OUTCOME_NO_DATA}

        # Fetch OHLCV bars
        try:
            bars = self._ohlcv_fetcher(symbol, trading_date)
        except Exception:
            return {"first_event": OUTCOME_NO_DATA}

        if not bars:
            return {"first_event": OUTCOME_NO_DATA}

        bars = bars[:_OUTCOME_HORIZON_DAYS]

        # ── Outcome logic ─────────────────────────────────────────────────
        result = _compute_outcome_from_bars(
            entry=entry,
            target=target_f,
            stop=stop_f,
            direction=direction,
            bars=bars,
        )
        return result

    def _build_outcome_record(
        self,
        obs: Dict[str, Any],
        outcome: Dict[str, Any],
    ) -> Dict[str, Any]:
        now_utc  = datetime.now(timezone.utc)
        date_str = obs.get("trading_date", now_utc.strftime("%Y-%m-%d"))
        _obs_id  = obs.get("observation_id") or obs.get("obs_id", "")
        return {
            "obs_id":              _obs_id,          # backward-compat alias
            "observation_id":      _obs_id,          # canonical field (matches LOL)
            "event_type":          "OUTCOME_UPDATE",
            "ts_utc":              now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "trading_date":        date_str,
            "symbol":              obs.get("symbol", ""),
            "direction":           obs.get("direction", ""),
            "reference_entry":     obs.get("reference_entry"),
            "knowledge_target":    obs.get("knowledge_target"),
            "knowledge_stop_loss": obs.get("knowledge_stop_loss"),
            "knowledge_RR":        obs.get("knowledge_RR"),
            # ── Computed outcomes ─────────────────────────────────────────
            "first_event":         outcome.get("first_event"),
            "first_event_day":     outcome.get("first_event_day"),
            "target_hit":          outcome.get("target_hit"),
            "stop_hit":            outcome.get("stop_hit"),
            "theoretical_R":       outcome.get("theoretical_R"),
            "t1_ret_pct":          outcome.get("t1_ret_pct"),
            "t3_ret_pct":          outcome.get("t3_ret_pct"),
            "t5_ret_pct":          outcome.get("t5_ret_pct"),
            "mfe_pct":             outcome.get("mfe_pct"),
            "mae_pct":             outcome.get("mae_pct"),
            "direction_correct":   outcome.get("direction_correct"),
            "ge1":                 outcome.get("ge1"),
            "ge2":                 outcome.get("ge2"),
            "ge3":                 outcome.get("ge3"),
            "bars_available":      outcome.get("bars_available", 0),
            "outcome_version":     "KLP_OUTCOME_v1",
            "no_lookahead":        True,
        }

    def _load_pending_no_setup_obs(self, date_str: str) -> List[Dict[str, Any]]:
        """Return SCAN_NO_SETUP records that have not yet received an outcome."""
        klp_file = self._data_dir / f"KLP_{date_str}.jsonl"
        if not klp_file.exists():
            return []

        completed_ids: Set[str] = set()
        candidates: List[Dict[str, Any]] = []

        with klp_file.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                et = rec.get("event_type", "")
                if et == "SCAN_NO_SETUP_OUTCOME" or (
                    et == OUTCOME_INVALID_ENTRY_EVENT
                    and rec.get("observation_event_type") == "SCAN_NO_SETUP"
                ):
                    completed_ids.add(rec.get("observation_id") or rec.get("obs_id", ""))
                elif et == "SCAN_NO_SETUP":
                    candidates.append(rec)

        return [
            obs for obs in candidates
            if (obs.get("observation_id") or obs.get("obs_id", "")) not in completed_ids
        ]

    def _compute_no_setup_outcome(self, obs: Dict[str, Any]) -> Dict[str, Any]:
        """
        Compute retrospective outcome for a SCAN_NO_SETUP observation.
        Uses the symbol's T+1..T+5 price vs scan LTP to estimate missed move.
        Never raises; returns {outcome_status: OUTCOME_PENDING} when data unavailable.
        """
        trading_date = obs.get("trading_date", "")
        symbol       = (obs.get("symbol") or "").strip()
        ltp          = float(obs.get("ltp") or obs.get("reference_ltp") or 0.0)

        if not trading_date or not symbol:
            return {"outcome_status": OUTCOME_NO_DATA}

        current_today = self._today or date.today()
        try:
            t1 = date.fromisoformat(trading_date) + timedelta(days=1)
        except Exception:
            return {"outcome_status": OUTCOME_NO_DATA}

        if t1 > current_today:
            return {"outcome_status": OUTCOME_PENDING}

        try:
            bars = self._ohlcv_fetcher(symbol, trading_date)
        except Exception:
            return {"outcome_status": OUTCOME_NO_DATA}

        if not bars:
            return {"outcome_status": OUTCOME_NO_DATA}

        def ret_at(n: int) -> Optional[float]:
            if n <= len(bars) and ltp > 0:
                return round((float(bars[n - 1]["close"]) / ltp - 1.0) * 100.0, 4)
            return None

        highs = [float(b["high"]) for b in bars]
        lows  = [float(b["low"])  for b in bars]

        mfe = round(max((h / ltp - 1.0) * 100.0 for h in highs), 4) if ltp > 0 else None
        mae = round(min((l / ltp - 1.0) * 100.0 for l in lows),  4) if ltp > 0 else None

        return {
            "outcome_status": OUTCOME_EXPIRED if len(bars) >= _OUTCOME_HORIZON_DAYS else OUTCOME_PENDING,
            "t1_ret_pct":     ret_at(1),
            "t3_ret_pct":     ret_at(3),
            "t5_ret_pct":     ret_at(5),
            "mfe_pct":        mfe,
            "mae_pct":        mae,
            "bars_available": len(bars),
        }

    def _build_no_setup_outcome_record(
        self,
        obs: Dict[str, Any],
        outcome: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Build append-only SCAN_NO_SETUP_OUTCOME record from outcome data."""
        now_utc  = datetime.now(timezone.utc)
        _obs_id  = obs.get("observation_id") or obs.get("obs_id", "")
        return {
            "obs_id":          _obs_id,
            "observation_id":  _obs_id,
            "event_type":      "SCAN_NO_SETUP_OUTCOME",
            "ts_utc":          now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "trading_date":    obs.get("trading_date", ""),
            "symbol":          obs.get("symbol", ""),
            "scan_reason":     obs.get("reason", ""),
            "reference_ltp":   obs.get("ltp") or obs.get("reference_ltp"),
            "t1_ret_pct":      outcome.get("t1_ret_pct"),
            "t3_ret_pct":      outcome.get("t3_ret_pct"),
            "t5_ret_pct":      outcome.get("t5_ret_pct"),
            "mfe_pct":         outcome.get("mfe_pct"),
            "mae_pct":         outcome.get("mae_pct"),
            "bars_available":  outcome.get("bars_available", 0),
            "no_lookahead":    True,
            "broker_calls":    0,
            "outcome_version": "SCAN_NO_SETUP_OUTCOME_v1",
        }

    def _write_record(self, rec: Dict[str, Any], date_str: str) -> None:
        """Append record to date's KLP JSONL file.  Never raises."""
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            out_path = self._data_dir / f"KLP_{date_str}.jsonl"
            with out_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False))
                fh.write("\n")
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Core outcome computation  (pure function — no I/O, fully testable)
# ─────────────────────────────────────────────────────────────────────────────

def compute_outcome_from_bars(
    entry: float,
    target: Optional[float],
    stop: Optional[float],
    direction: str,
    bars: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Public alias (testable entry point) for `_compute_outcome_from_bars`.
    bars: list of {"date", "open", "high", "low", "close"} dicts, T+1 first.
    """
    return _compute_outcome_from_bars(entry, target, stop, direction, bars)


def _compute_outcome_from_bars(
    entry: float,
    target: Optional[float],
    stop: Optional[float],
    direction: str,
    bars: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Compute outcome fields from pre-fetched OHLCV bars.

    bars: list of {"date", "open", "high", "low", "close"}, T+1 first.
    entry: reference_entry (frozen at scan time).
    direction: "BUY" or "SELL"/"SHORT" — determines favourable direction.

    Returns dict with:
      first_event, first_event_day, target_hit, stop_hit, theoretical_R,
      t1_ret_pct, t3_ret_pct, t5_ret_pct, mfe_pct, mae_pct,
      direction_correct, ge1, ge2, ge3, bars_available
    """
    is_long = direction == "BUY"
    out: Dict[str, Any] = {
        "first_event":     OUTCOME_PENDING,
        "first_event_day": None,
        "target_hit":      False,
        "stop_hit":        False,
        "theoretical_R":   None,
        "t1_ret_pct":      None,
        "t3_ret_pct":      None,
        "t5_ret_pct":      None,
        "mfe_pct":         None,
        "mae_pct":         None,
        "direction_correct": None,
        "ge1":             None,
        "ge2":             None,
        "ge3":             None,
        "bars_available":  len(bars),
    }

    if not bars or entry <= 0:
        out["first_event"] = OUTCOME_NO_DATA
        return out

    # ── T+N return calculations ────────────────────────────────────────────
    def ret_at(n: int) -> Optional[float]:
        if n <= len(bars):
            c = float(bars[n - 1]["close"])
            return round((c / entry - 1.0) * 100.0, 4)
        return None

    out["t1_ret_pct"] = ret_at(1)
    out["t3_ret_pct"] = ret_at(3)
    out["t5_ret_pct"] = ret_at(5)

    t1 = out["t1_ret_pct"]
    if t1 is not None:
        fav = t1 > 0 if is_long else t1 < 0
        out["direction_correct"] = fav
        out["ge1"] = abs(t1) >= 1.0 and fav
        out["ge2"] = abs(t1) >= 2.0 and fav
        out["ge3"] = abs(t1) >= 3.0 and fav

    # ── Target / stop hit detection ────────────────────────────────────────
    target_hit_day: Optional[str] = None
    stop_hit_day:   Optional[str] = None

    for bar in bars:
        bar_date = bar.get("date", "")
        high     = float(bar["high"])
        low      = float(bar["low"])

        if target is not None:
            if is_long  and high >= target and target_hit_day is None:
                target_hit_day = bar_date
            if not is_long and low  <= target and target_hit_day is None:
                target_hit_day = bar_date

        if stop is not None:
            if is_long  and low  <= stop and stop_hit_day is None:
                stop_hit_day = bar_date
            if not is_long and high >= stop and stop_hit_day is None:
                stop_hit_day = bar_date

    # ── First-event resolution ─────────────────────────────────────────────
    if target_hit_day is not None and stop_hit_day is not None:
        if target_hit_day < stop_hit_day:
            out["first_event"]     = TARGET_HIT
            out["first_event_day"] = target_hit_day
            out["target_hit"]      = True
        elif stop_hit_day < target_hit_day:
            out["first_event"]     = STOP_HIT
            out["first_event_day"] = stop_hit_day
            out["stop_hit"]        = True
        else:
            # Same bar — ambiguous (daily data cannot resolve intrabar order)
            out["first_event"]     = OUTCOME_AMBIGUOUS
            out["first_event_day"] = target_hit_day
            out["target_hit"]      = True
            out["stop_hit"]        = True
    elif target_hit_day is not None:
        out["first_event"]     = TARGET_HIT
        out["first_event_day"] = target_hit_day
        out["target_hit"]      = True
    elif stop_hit_day is not None:
        out["first_event"]     = STOP_HIT
        out["first_event_day"] = stop_hit_day
        out["stop_hit"]        = True
    elif len(bars) >= _OUTCOME_HORIZON_DAYS:
        # Full horizon available and neither target nor stop was hit
        out["first_event"] = OUTCOME_EXPIRED
    else:
        out["first_event"] = OUTCOME_PENDING

    # ── Path-bounded MFE / MAE (Fix D: stops accumulating after first event) ─
    # Cutoff = first_event_day when a terminal event occurred; None = full horizon.
    _mfe_cutoff = out.get("first_event_day")  # None when EXPIRED/PENDING/NO_DATA

    if is_long:
        _ph = [float(b["high"]) for b in bars
               if _mfe_cutoff is None or b.get("date", "") <= _mfe_cutoff]
        _pl = [float(b["low"])  for b in bars
               if _mfe_cutoff is None or b.get("date", "") <= _mfe_cutoff]
        if _ph:
            out["mfe_pct"] = round(max((h / entry - 1.0) * 100.0 for h in _ph), 4)
        if _pl:
            out["mae_pct"] = round(min((l / entry - 1.0) * 100.0 for l in _pl), 4)
    else:
        _ph = [float(b["high"]) for b in bars
               if _mfe_cutoff is None or b.get("date", "") <= _mfe_cutoff]
        _pl = [float(b["low"])  for b in bars
               if _mfe_cutoff is None or b.get("date", "") <= _mfe_cutoff]
        _valid_l = [l for l in _pl if l > 0]
        _valid_h = [h for h in _ph if h > 0]
        if _valid_l:
            out["mfe_pct"] = round(max((entry / l - 1.0) * 100.0 for l in _valid_l), 4)
        if _valid_h:
            out["mae_pct"] = round(min((entry / h - 1.0) * 100.0 for h in _valid_h), 4)

    # ── Theoretical R (risk multiple) ──────────────────────────────────────
    if out["target_hit"] and not out["stop_hit"]:
        # Use actual RR if target and stop are available
        if target is not None and stop is not None and entry > 0 and entry != stop:
            actual_rr = abs(target - entry) / abs(entry - stop)
            out["theoretical_R"] = round(actual_rr, 4)
    elif out["stop_hit"] and not out["target_hit"]:
        out["theoretical_R"] = -1.0
    elif out["first_event"] == OUTCOME_AMBIGUOUS:
        out["theoretical_R"] = None   # cannot determine

    return out


# ─────────────────────────────────────────────────────────────────────────────
# OHLCV fetcher (yfinance)
# ─────────────────────────────────────────────────────────────────────────────

def _fetch_ohlcv_yfinance(
    symbol: str,
    trading_date: str,
    horizon_days: int = _OUTCOME_HORIZON_DAYS,
) -> List[Dict[str, Any]]:
    """
    Fetch T+1..T+horizon daily OHLCV bars from yfinance.
    Returns list of {"date", "open", "high", "low", "close", "volume"} dicts.
    Returns [] on any error.
    """
    try:
        import yfinance as yf
        from data_feeds.yahoo_feed import GLOBAL_SYMBOL_MAP

        start_dt = date.fromisoformat(trading_date) + timedelta(days=1)
        end_dt   = start_dt + timedelta(days=horizon_days * 3)  # buffer for weekends/holidays

        ticker_sym = GLOBAL_SYMBOL_MAP.get(symbol.upper())
        if ticker_sym is None:
            ticker_sym = f"{symbol}.NS"

        df = yf.download(
            ticker_sym,
            start=str(start_dt),
            end=str(end_dt),
            interval="1d",
            progress=False,
            auto_adjust=True,
            timeout=10,
        )
        if df is None or df.empty:
            return []
        import pandas as _pd
        if isinstance(df.columns, _pd.MultiIndex):
            df = df.copy()
            df.columns = df.columns.droplevel(level=-1)
            df = df.loc[:, ~df.columns.duplicated()]

        bars = []
        for ts, row in df.iterrows():
            try:
                bars.append({
                    "date":   str(ts.date()) if hasattr(ts, "date") else str(ts)[:10],
                    "open":   float(row["Open"]),
                    "high":   float(row["High"]),
                    "low":    float(row["Low"]),
                    "close":  float(row["Close"]),
                    "volume": float(row.get("Volume", 0.0) or 0.0),
                })
            except (KeyError, TypeError, ValueError):
                continue
        return bars[:horizon_days]
    except Exception:
        return []


def _default_entry_checker(
    symbol: str, trading_date: str, entry: Any, price_is_live: Optional[bool] = None,
) -> Dict[str, Any]:
    from data_integrity.reference_entry_validity import check_reference_entry
    return check_reference_entry(symbol, trading_date, entry, price_is_live)


# ─────────────────────────────────────────────────────────────────────────────
# Module-level singleton
# ─────────────────────────────────────────────────────────────────────────────

_ENGINE_INSTANCE: Optional[KLPOutcomeEngine] = None
_ENGINE_LOCK = threading.Lock()


def get_klp_outcome_engine() -> KLPOutcomeEngine:
    """Return the session-scoped singleton KLPOutcomeEngine."""
    global _ENGINE_INSTANCE
    with _ENGINE_LOCK:
        if _ENGINE_INSTANCE is None:
            _ENGINE_INSTANCE = KLPOutcomeEngine()
    return _ENGINE_INSTANCE
