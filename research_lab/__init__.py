"""
Research Lab — Experimental Strategy Sandbox
=============================================
Isolated environment for testing new strategy ideas.

STATUS (audit 2026-12-17): the live process constructs ResearchLab but nothing ever calls it. It has no
fabricated numbers (it only scores whatever signal function and snapshots it is given), but it is superseded
by the evidence tooling that is actually used: strategy_lab/real_replay.py (replay on real price history with a
train / out-of-sample split), shadow_bench/ (forward scoring of non-trading components) and the experiment
registry (research_governance/experiments.json). New ideas go through those; its fixed promotion thresholds
(win rate >= 50%, Sharpe > 0.8) are not the evidence policy and must not be used to promote anything.

Public API::
    from research_lab import ResearchLab, ExperimentConfig, LabResult

    lab    = ResearchLab()
    config = ExperimentConfig(name="MyStrategy", description="...", params={})
    result = lab.run_experiment(config, signal_fn, snapshots)
"""

from .research_lab import ResearchLab, ExperimentConfig, LabResult, LabTrade

__all__ = ["ResearchLab", "ExperimentConfig", "LabResult", "LabTrade"]
