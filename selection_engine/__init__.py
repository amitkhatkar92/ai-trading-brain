"""Selection Engine: one coherent system for the 20/20 pool and the 5/5 selection.

Why it exists (DTA-SELECTION-ENGINE-001, evidence in .github/copilot-instructions.md):
the earlier pool (V3) scored volatility and momentum-continuation together, ranked names
nobody could trade, and its 5/5 rule (C2) was validated against a return that already
contained the opening gap. This package replaces it with:

  dataset     point-in-time features from two years of daily bars (corporate-action clean)
  models      walk-forward ridge models for movement size and direction, with a registry
              that only promotes a refit when it beats a held-out baseline
  ranking     daily cross-sectional ranks, the 20/20 pool and the 5/5 selection
  scorecard   daily scoring of pools and picks against what really happened, on the
              timing the system can actually trade
  allocation  a per-side state machine: capital follows measured, implementable evidence
  live        the scanner gate and the signal bridge that feed the live pipeline
  engine      entry points used by the orchestrator (build, score, status)
"""
