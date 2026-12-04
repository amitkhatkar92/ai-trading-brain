"""DTA-RISK-BASE-001: adding capital must not add rupee risk until the scale-up gate is met.

Each scenario runs in its own interpreter so no module state can leak into other tests."""
import json
import os
import subprocess
import sys

import pytest

SNIPPET = r"""
import json, logging
logging.disable(logging.CRITICAL)
import config as c
from execution_engine import order_manager as om
from risk_control import portfolio_allocation_ai as pa
from risk_guardian import risk_guardian as rg
from selection_engine import settings as se
cap = c.TOTAL_CAPITAL
print(json.dumps({
  "scale": c.RISK_SCALE, "max_drawdown_pct": c.MAX_DRAWDOWN_PCT, "risk_pct": c.MAX_RISK_PER_TRADE_PCT,
  "risk_per_trade": c.MAX_RISK_PER_TRADE_PCT * cap, "engine_risk": se.ENGINE_RISK_PCT * cap,
  "trade_cap": om.MAX_CAPITAL_PER_TRADE_PCT / 100 * cap, "single_trade_cap": pa._MAX_SINGLE_TRADE_FRACTION * cap,
  "symbol_cap": pa._MAX_SYMBOL_NOTIONAL_FRACTION * cap, "daily_loss_halt": rg.MAX_DAILY_LOSS_PCT / 100 * cap,
  "guardian_portfolio_risk": rg.MAX_PORTFOLIO_RISK_PCT / 100 * cap, "drawdown_halt": c.DRAWDOWN_HALT_PCT * cap,
  "heat_limit": c.MAX_PORTFOLIO_RISK_PCT * cap, "dd_reduce": c.DD_REDUCE_PCT / 100 * cap}))
"""


def _run(capital, base=None, **extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("TOTAL_CAPITAL", "RISK_BASE_CAPITAL", "MAX_RISK_PER_TRADE_PCT", "PAPER_TRADING", "LIVE_TRADING_AUTHORIZED")}
    env["TOTAL_CAPITAL"] = str(capital)
    if base is not None:
        env["RISK_BASE_CAPITAL"] = str(base)
    env.update(extra)
    out = subprocess.run([sys.executable, "-c", SNIPPET], capture_output=True, text=True, env=env, timeout=120)
    assert out.returncode == 0, out.stderr[-800:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_default_is_no_change():
    r = _run(50000)
    assert r["scale"] == 1.0
    assert r["risk_per_trade"] == pytest.approx(200) and r["daily_loss_halt"] == pytest.approx(1000)
    assert r["drawdown_halt"] == pytest.approx(5000) and r["trade_cap"] == pytest.approx(7500)


def test_doubling_capital_keeps_every_rupee_limit():
    before, after = _run(50000), _run(100000, 50000)
    for k in ("risk_per_trade", "engine_risk", "trade_cap", "single_trade_cap", "symbol_cap", "daily_loss_halt",
              "guardian_portfolio_risk", "drawdown_halt", "heat_limit", "dd_reduce"):
        assert after[k] == pytest.approx(before[k]), k
    assert after["scale"] == 0.5


def test_scale_never_loosens_and_stresstest_threshold_is_untouched():
    assert _run(40000, 50000)["scale"] == 1.0            # base above capital: capped at 1
    assert _run(100000, 50000)["max_drawdown_pct"] == 0.10   # StressTestAI scenario limit, not the halt


def test_explicit_risk_override_is_respected():
    assert _run(100000, 50000, MAX_RISK_PER_TRADE_PCT="0.0025")["risk_pct"] == 0.0025
