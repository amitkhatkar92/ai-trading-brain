"""Restate one trade whose recorded exit price was wrong, keeping the corrected loss.

``correct_invalid_exit_trade`` removes a trade from the learning aggregates. This
tool is for a trade that really happened but was booked at a price the market never
traded (RAYMOND, 2026-12-10: a simulated quote of 1003.39 closed a position the
broker actually sold at 1248.60). It rewrites, in one pass and with backups:

  * the live order journal CLOSE row (exit price and pnl; the old values are kept
    in ``restated_from``),
  * the strategy performance aggregate (the old loss is replaced by the new one),
  * the sizing-calibration evidence record,
  * the regime evidence record (matched by order id).

Dry run by default. Run with the application stopped (the performance tracker keeps
its state in memory). Idempotent per order id; refuses, writing nothing, when any
record does not match exactly once.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from scripts.repairs import correct_invalid_exit_trade as base

JOURNAL = os.path.join("live", "live_orders.jsonl")
REGIME_EVIDENCE = os.path.join("meta_learning", "regime_map_evidence.jsonl")


def add_loss(performance: Dict[str, Any], strategy: str, r_multiple: float) -> Dict[str, Any]:
    """Return a copy with one more losing trade of ``r_multiple`` recorded."""
    import copy
    if r_multiple >= 0:
        raise base.CorrectionError("the restated trade must still be a loss")
    out = copy.deepcopy(performance)
    e = out[strategy]
    e["total_trades"] += 1
    e["losses"] += 1
    e["total_r"] -= abs(r_multiple)
    e["loss_r"] += abs(r_multiple)
    e["last_trades"].append(r_multiple)
    for key in ("official_trades", "prepared_universe_trades"):
        if key in e:
            e[key] += 1
    base._check_invariants(e, "after restate")
    return out


def _replace_lines(lines: List[str], match, edit) -> List[str]:
    out, hits = [], 0
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            rec = json.loads(text)
        except ValueError:
            out.append(text)
            continue
        if match(rec):
            hits += 1
            rec = edit(rec)
            text = json.dumps(rec)
        out.append(text)
    if hits != 1:
        raise base.CorrectionError(f"expected exactly one matching record, found {hits}")
    return out


def run(data_dir: str, order_id: str, strategy: str, old_r: float, new_r: float,
        exit_price: float, pnl: float, reason: str, apply: bool) -> Dict[str, Any]:
    if base._already_applied(data_dir, order_id):
        return {"status": "ALREADY_APPLIED", "order_id": order_id}

    perf_path = os.path.join(data_dir, base.PERFORMANCE_FILE)
    sizing_path = os.path.join(data_dir, base.SIZING_FILE)
    journal_path = os.path.join(data_dir, JOURNAL)
    regime_path = os.path.join(data_dir, REGIME_EVIDENCE)

    perf = add_loss(base.correct_strategy_performance(base._read_json(perf_path), strategy, old_r),
                    strategy, new_r)
    writes: Dict[str, str] = {perf_path: json.dumps(perf, indent=2)}

    def _read_lines(path: str) -> Optional[List[str]]:
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().splitlines()

    sizing = _read_lines(sizing_path)
    if sizing is not None:
        writes[sizing_path] = "\n".join(_replace_lines(
            sizing,
            lambda r: r.get("strategy") == strategy and base._same(r.get("r_multiple", 1e9), old_r),
            lambda r: {**r, "r_multiple": new_r})) + "\n"

    regime = _read_lines(regime_path)
    if regime is not None:
        writes[regime_path] = "\n".join(_replace_lines(
            regime, lambda r: r.get("order_id") == order_id,
            lambda r: {**r, "r_multiple": new_r})) + "\n"

    journal = _read_lines(journal_path)
    if journal is None:
        raise base.CorrectionError("live journal not found")
    writes[journal_path] = "\n".join(_replace_lines(
        journal, lambda r: r.get("order_id") == order_id and r.get("event") == "CLOSE",
        lambda r: {**r, "restated_from": {"exit_price": r.get("exit_price"), "pnl": r.get("pnl")},
                   "exit_price": exit_price, "pnl": pnl})) + "\n"

    summary = {"status": "APPLIED" if apply else "DRY_RUN", "order_id": order_id, "strategy": strategy,
               "old_r": old_r, "new_r": new_r, "exit_price": exit_price, "pnl": pnl,
               "files": [os.path.relpath(p, data_dir) for p in writes]}
    if not apply:
        return summary

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backups = []
    for path in writes:
        backup = f"{path}.pre_correction_{stamp}"
        with open(path, "rb") as src, open(backup, "wb") as dst:
            dst.write(src.read())
        backups.append(backup)
    for path, content in writes.items():
        base._atomic_write(path, content)
    audit = os.path.join(data_dir, base.AUDIT_FILE)
    os.makedirs(os.path.dirname(audit), exist_ok=True)
    with open(audit, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({**summary, "reason": reason, "backups": backups,
                             "applied_at": datetime.now(timezone.utc).isoformat()}) + "\n")
    summary["backups"] = backups
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--data-dir", default="data")
    p.add_argument("--order-id", required=True)
    p.add_argument("--strategy", required=True)
    p.add_argument("--old-r", type=float, required=True)
    p.add_argument("--new-r", type=float, required=True)
    p.add_argument("--exit-price", type=float, required=True)
    p.add_argument("--pnl", type=float, required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--apply", action="store_true")
    a = p.parse_args(argv)
    try:
        print(json.dumps(run(a.data_dir, a.order_id, a.strategy, a.old_r, a.new_r, a.exit_price,
                             a.pnl, a.reason, a.apply), indent=2))
    except base.CorrectionError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
