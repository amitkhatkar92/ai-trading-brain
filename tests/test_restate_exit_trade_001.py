"""restate_exit_trade: replace a wrongly booked exit with the real one, keeping the loss."""
import json
import os

import pytest

from scripts.repairs import restate_exit_trade as rs

ORDER = "34126120834203"
OLD_R, NEW_R = -2.292, -0.802


def _setup(tmp_path):
    d = tmp_path / "data"
    (d / "live").mkdir(parents=True)
    (d / "risk_control" / "sizing_calibration").mkdir(parents=True)
    (d / "meta_learning").mkdir()
    (d / "strategy_performance.json").write_text(json.dumps({
        "Momentum_Positional": {"name": "Momentum_Positional", "total_trades": 1, "wins": 0, "losses": 1,
                                "total_r": OLD_R, "win_r": 0.0, "loss_r": -OLD_R, "last_trades": [OLD_R],
                                "official_trades": 1, "prepared_universe_trades": 1}}))
    (d / "risk_control" / "sizing_calibration" / "evidence.jsonl").write_text(
        json.dumps({"strategy": "Momentum_Positional", "r_multiple": OLD_R, "won": False}) + "\n"
        + json.dumps({"strategy": "KDA_AUTHORITY", "r_multiple": OLD_R, "won": False}) + "\n")
    (d / "meta_learning" / "regime_map_evidence.jsonl").write_text(
        json.dumps({"order_id": ORDER, "r_multiple": OLD_R, "won": False}) + "\n"
        + json.dumps({"order_id": "other", "r_multiple": 1.0, "won": True}) + "\n")
    (d / "live" / "live_orders.jsonl").write_text(
        json.dumps({"event": "OPEN", "order_id": ORDER}) + "\n"
        + json.dumps({"event": "CLOSE", "order_id": ORDER, "exit_price": 1003.39, "pnl": -1130.3}) + "\n")
    return str(d)


def _args(d, apply):
    return (d, ORDER, "Momentum_Positional", OLD_R, NEW_R, 1248.6, -395.4, "simulated quote", apply)


def test_dry_run_changes_nothing(tmp_path):
    d = _setup(tmp_path)
    before = open(os.path.join(d, "live", "live_orders.jsonl")).read()
    assert rs.run(*_args(d, False))["status"] == "DRY_RUN"
    assert open(os.path.join(d, "live", "live_orders.jsonl")).read() == before


def test_apply_restates_every_record_and_is_idempotent(tmp_path):
    d = _setup(tmp_path)
    out = rs.run(*_args(d, True))
    assert out["status"] == "APPLIED" and len(out["backups"]) == 4
    close = [json.loads(x) for x in open(os.path.join(d, "live", "live_orders.jsonl"))][1]
    assert close["exit_price"] == 1248.6 and close["pnl"] == -395.4
    assert close["restated_from"] == {"exit_price": 1003.39, "pnl": -1130.3}
    perf = json.load(open(os.path.join(d, "strategy_performance.json")))["Momentum_Positional"]
    assert perf["total_trades"] == 1 and perf["losses"] == 1 and perf["last_trades"] == [NEW_R]
    assert abs(perf["total_r"] - NEW_R) < 1e-9 and abs(perf["loss_r"] + NEW_R) < 1e-9
    sizing = [json.loads(x) for x in open(os.path.join(d, "risk_control", "sizing_calibration", "evidence.jsonl"))]
    assert sizing[0]["r_multiple"] == NEW_R and sizing[1]["r_multiple"] == OLD_R   # other strategy untouched
    reg = [json.loads(x) for x in open(os.path.join(d, "meta_learning", "regime_map_evidence.jsonl"))]
    assert reg[0]["r_multiple"] == NEW_R and reg[1]["r_multiple"] == 1.0
    assert rs.run(*_args(d, True))["status"] == "ALREADY_APPLIED"


def test_refuses_and_writes_nothing_when_a_record_is_missing(tmp_path):
    d = _setup(tmp_path)
    os.remove(os.path.join(d, "meta_learning", "regime_map_evidence.jsonl"))
    open(os.path.join(d, "meta_learning", "regime_map_evidence.jsonl"), "w").write(
        json.dumps({"order_id": "other", "r_multiple": 1.0}) + "\n")
    before = open(os.path.join(d, "strategy_performance.json")).read()
    with pytest.raises(rs.base.CorrectionError):
        rs.run(*_args(d, True))
    assert open(os.path.join(d, "strategy_performance.json")).read() == before


def test_restated_trade_must_remain_a_loss():
    with pytest.raises(rs.base.CorrectionError):
        rs.add_loss({"s": {"total_trades": 0, "wins": 0, "losses": 0, "total_r": 0.0, "win_r": 0.0,
                           "loss_r": 0.0, "last_trades": []}}, "s", 0.4)
