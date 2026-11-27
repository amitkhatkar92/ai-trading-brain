"""Quarantine learning evidence whose reference price was not a real session price.

Before the reference-entry guard existed, scan-time prices that were simulated or
stale (pre-split base prices, yesterday's close after a gap) became the base for
KLP outcome returns. This tool finds every stored outcome whose observation price
lies outside that session's [low, high] range and:

  * replaces its OUTCOME_UPDATE / SCAN_NO_SETUP_OUTCOME line in the KLP file with
    an OUTCOME_INVALID_ENTRY line that keeps the original outcome for audit
    (readers of the outcome event types then never see it), and
  * moves the matching rows out of the shadow and knowledge evidence ledgers into
    ``data/ksl/quarantined_klp_evidence.jsonl``.

Observations themselves are never touched. Dry run by default. Run while no EOD
or learning cycle is writing these files. Every changed file is backed up first,
writes are atomic, the tool is idempotent, and each applied run is appended to
``data/learning_system/klp_entry_repairs.jsonl``.

    python scripts/repairs/repair_klp_invalid_entries.py --data-dir data [--apply]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from data_integrity.reference_entry_validity import INVALID, check_reference_entry  # noqa: E402

INVALID_EVENT = "OUTCOME_INVALID_ENTRY"
LEDGERS = ("shadow_evidence_ledger.jsonl", "knowledge_evidence_ledger.jsonl")
QUARANTINE_FILE = Path("ksl") / "quarantined_klp_evidence.jsonl"
AUDIT_FILE = Path("learning_system") / "klp_entry_repairs.jsonl"
BACKUP_DIR = Path("learning_system") / "klp_entry_repair_backups"
OBSERVATION_KINDS = {
    "OUTCOME_UPDATE": "KNOWLEDGE_OBSERVATION",
    "SCAN_NO_SETUP_OUTCOME": "SCAN_NO_SETUP",
}


def _parse(line: str) -> Optional[Dict[str, Any]]:
    try:
        rec = json.loads(line)
    except json.JSONDecodeError:
        return None
    return rec if isinstance(rec, dict) else None


def _atomic_write(path: Path, lines: List[str]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for line in lines:
            fh.write(line + "\n")
    os.replace(tmp, path)


def _backup(path: Path, stamp: str, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{path.name}.pre_klp_entry_repair_{stamp}"
    backup.write_bytes(path.read_bytes())
    return backup


def scan_klp_file(path: Path, db_path: Optional[Path]) -> Tuple[List[str], Set[str], Counter]:
    """Return (new_lines, invalid_observation_ids, counts) for one KLP file."""
    raw = path.read_text(encoding="utf-8").splitlines()
    parsed = [_parse(line) if line.strip() else None for line in raw]

    observations: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for rec in parsed:
        if rec and rec.get("event_type") in OBSERVATION_KINDS.values():
            obs_id = rec.get("observation_id") or rec.get("obs_id")
            if obs_id:
                observations[(rec["event_type"], obs_id)] = rec

    counts: Counter = Counter()
    invalid_ids: Set[str] = set()
    out: List[str] = []
    for line, rec in zip(raw, parsed):
        kind = OBSERVATION_KINDS.get((rec or {}).get("event_type", ""))
        if rec is None or kind is None:
            out.append(line)
            continue
        obs_id = rec.get("observation_id") or rec.get("obs_id")
        obs = observations.get((kind, obs_id), {})
        entry = (
            obs.get("reference_entry") or obs.get("ltp")
            or rec.get("reference_entry") or rec.get("reference_ltp")
        )
        check = check_reference_entry(
            obs.get("symbol") or rec.get("symbol", ""),
            obs.get("trading_date") or rec.get("trading_date", ""),
            entry,
            obs.get("price_is_live"),
            db_path=db_path,
        )
        counts["outcomes_checked"] += 1
        if check["status"] != INVALID:
            counts["kept_" + check["status"].lower()] += 1
            out.append(line)
            continue
        counts["quarantined"] += 1
        if kind == "KNOWLEDGE_OBSERVATION":
            invalid_ids.add(obs_id)
        out.append(json.dumps({
            "obs_id": obs_id,
            "observation_id": obs_id,
            "event_type": INVALID_EVENT,
            "observation_event_type": kind,
            "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "trading_date": rec.get("trading_date", ""),
            "symbol": rec.get("symbol", ""),
            "direction": rec.get("direction", ""),
            "reference_entry": entry,
            "entry_check": check,
            "outcome_version": "KLP_OUTCOME_INVALID_ENTRY_v1",
            "repaired_from": rec.get("event_type"),
            "original_outcome": rec,
            "no_lookahead": True,
        }, ensure_ascii=False))
    return out, invalid_ids, counts


def scan_ledger(path: Path, invalid_ids: Set[str]) -> Tuple[List[str], List[str]]:
    """Return (kept_lines, quarantined_lines) for one evidence ledger."""
    keys = {f"klp_{oid}" for oid in invalid_ids}
    kept: List[str] = []
    quarantined: List[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        rec = _parse(line) if line.strip() else None
        if rec and rec.get("source") == "klp" and rec.get("source_run_id") in keys:
            quarantined.append(line)
        else:
            kept.append(line)
    return kept, quarantined


def run(data_dir: Path, db_path: Optional[Path], apply: bool) -> Dict[str, Any]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    klp_changes: List[Tuple[Path, List[str]]] = []
    invalid_ids: Set[str] = set()
    totals: Counter = Counter()
    by_month: Counter = Counter()

    for path in sorted((data_dir / "klp").glob("KLP_*.jsonl")):
        new_lines, ids, counts = scan_klp_file(path, db_path)
        totals.update(counts)
        invalid_ids |= ids
        if counts["quarantined"]:
            klp_changes.append((path, new_lines))
            by_month[path.stem[4:11]] += counts["quarantined"]

    ledger_changes: List[Tuple[Path, List[str], List[str]]] = []
    quarantined_rows: List[str] = []
    for name in LEDGERS:
        path = data_dir / name
        if not path.exists():
            continue
        kept, removed = scan_ledger(path, invalid_ids)
        if removed:
            ledger_changes.append((path, kept, removed))
            if name == LEDGERS[0]:
                quarantined_rows = removed

    summary = {
        "applied": apply,
        "klp_files_changed": len(klp_changes),
        "outcomes_checked": totals["outcomes_checked"],
        "outcomes_quarantined": totals["quarantined"],
        "outcomes_unverified_kept": totals["kept_unverified"],
        "quarantined_by_month": dict(sorted(by_month.items())),
        "ledger_rows_moved": {p.name: len(r) for p, _, r in ledger_changes},
    }
    if not apply:
        return summary

    backups: List[str] = []
    backup_dir = data_dir / BACKUP_DIR
    quarantine_path = data_dir / QUARANTINE_FILE
    quarantine_path.parent.mkdir(parents=True, exist_ok=True)
    with quarantine_path.open("a", encoding="utf-8") as fh:
        for line in quarantined_rows:
            fh.write(line + "\n")
    for path, new_lines in klp_changes:
        backups.append(str(_backup(path, stamp, backup_dir)))
        _atomic_write(path, new_lines)
    for path, kept, _ in ledger_changes:
        backups.append(str(_backup(path, stamp, backup_dir)))
        _atomic_write(path, kept)

    audit_path = data_dir / AUDIT_FILE
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": stamp, **summary, "backups": backups}) + "\n")
    summary["backups"] = backups
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--db", default=None, help="market_behavior.db path (default: data/market_behavior.db)")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir)
    db_path = Path(args.db) if args.db else data_dir / "market_behavior.db"
    print(json.dumps(run(data_dir, db_path, args.apply), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
