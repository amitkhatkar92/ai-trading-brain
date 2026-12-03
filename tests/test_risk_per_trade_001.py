"""DTA-RISK-040-001: per-trade risk raised to 0.40% on the owner's instruction; every other limit unchanged."""
import importlib
import os


def test_per_trade_risk_is_forty_basis_points_unless_overridden():
    import config
    assert config.MAX_RISK_PER_TRADE_PCT == float(os.getenv("MAX_RISK_PER_TRADE_PCT", 0.004))


def test_env_override_restores_the_previous_value(monkeypatch):
    import config
    monkeypatch.setenv("MAX_RISK_PER_TRADE_PCT", "0.0025")
    try:
        assert importlib.reload(config).MAX_RISK_PER_TRADE_PCT == 0.0025
    finally:
        monkeypatch.delenv("MAX_RISK_PER_TRADE_PCT")
        importlib.reload(config)


def test_no_other_limit_was_relaxed():
    import config
    from execution_engine import order_manager
    from risk_control import portfolio_allocation_ai as pa
    assert order_manager.MAX_CAPITAL_PER_TRADE_PCT == 15.0
    assert pa._MAX_SINGLE_TRADE_FRACTION == 0.15 and pa._MAX_SYMBOL_NOTIONAL_FRACTION == 0.15
    assert config.MAX_DRAWDOWN_PCT == 0.10
    assert config.MAX_PORTFOLIO_RISK_PCT == 0.08
    assert config.PILOT_DAILY_LOSS_PCT == 0.02
