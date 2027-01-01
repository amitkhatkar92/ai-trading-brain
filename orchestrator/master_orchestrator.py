"""
Layer 1 — Master Orchestrator AI
=====================================
The central brain of the AI Trading Brain system.

Responsibilities:
  • Coordinate all 10 layers in sequence
  • Schedule analysis tasks throughout the trading day
  • Aggregate results from every division
  • Halt trading if risk limits are breached
  • Trigger end-of-day learning cycle
  • Publish and consume events via the EDA communication layer

Flow:
  market_intelligence → opportunity_engine → strategy_lab
      → risk_control → debate → decision → execution
      → trade_monitoring → learning_system

EDA (Event-Driven Architecture) layer:
  Each completed layer step publishes typed events to the EventBus.
  Any other agent can subscribe to those events for reactive behaviour.
  The TaskQueue is used for scheduled background tasks (monitoring,
  EOD learning) so they never block the main trading cycle.
"""

from __future__ import annotations
import os
import sched
import time
import threading
from datetime import date, datetime, timezone
from typing import List, Optional, Set, Dict, Tuple, Any

from config import SCHEDULE, MAX_DRAWDOWN_PCT, DRAWDOWN_HALT_PCT, TOTAL_CAPITAL
from models import MarketSnapshot, TradeSignal, Portfolio
from utils  import get_logger
from utils.kill_switch import is_trading_enabled, get_kill_switch_status

# ── Layer imports ──────────────────────────────────────────────────────────
from market_intelligence.market_data_ai      import MarketDataAI
from market_intelligence.market_regime_ai    import MarketRegimeAI
from market_intelligence.market_monitor      import MarketMonitor
from market_intelligence.sector_rotation_ai  import SectorRotationAI
from market_intelligence.liquidity_ai        import LiquidityAI
from market_intelligence.event_detection_ai       import EventDetectionAI
from market_intelligence.regime_probability_model  import RegimeProbabilityModel, RegimeProbabilities

from opportunity_engine.equity_scanner_ai         import EquityScannerAI
from opportunity_engine.options_opportunity_ai    import OptionsOpportunityAI
from opportunity_engine.arbitrage_ai              import ArbitrageAI
from opportunity_engine.opportunity_density_monitor import OpportunityDensityMonitor

from strategy_lab.strategy_generator_ai     import StrategyGeneratorAI
from strategy_lab.strategy_evolution_ai     import StrategyEvolutionAI
from strategy_lab.backtesting_ai            import BacktestingAI
from strategy_lab.meta_strategy_controller  import MetaStrategyController

from risk_control.risk_manager_ai           import RiskManagerAI
from risk_control.portfolio_allocation_ai   import PortfolioAllocationAI
from risk_control.stress_test_ai            import StressTestAI
from risk_control.capital_risk_engine       import CapitalRiskEngine
from risk_control.smart_execution           import SmartExecutionEngine
from risk_control.correlation_engine        import CorrelationEngine

from debate_system.multi_agent_debate       import MultiAgentDebate
from decision_ai.decision_engine            import DecisionEngine
from execution_engine.order_manager             import OrderManager
from execution_engine.options_order_manager     import OptionsOrderManager, get_options_order_manager
from risk_control.options_risk_engine           import get_options_risk_engine
from learning_system.options_performance_tracker import get_options_performance_tracker
from models.trade_signal                        import SignalType as _SigType
from models.agent_output                        import DecisionResult as _DecisionResult
from trade_monitoring.trade_monitor             import TradeMonitor
from trade_monitoring.strategy_health_monitor import StrategyHealthMonitor
from learning_system.learning_engine        import LearningEngine
from learning_system.strategy_performance_tracker import StrategyPerformanceTracker
from learning_system.daily_self_evaluation  import DailyAISelfEvaluator

from market_simulation.simulation_engine    import SimulationEngine, SimulationResult

from global_intelligence                    import GlobalIntelligenceEngine, DistortionResult

# ── Production safety & evaluation layers ─────────────────────────────────
from data_integrity                         import DataIntegrityEngine
from risk_guardian                          import FailSafeRiskGuardian, GuardianDecision
from system_monitor                         import SystemMonitor
from system_monitor.trade_blocker_report    import TradeDiagnosticEngine
from performance                            import PerformanceEvaluator
from research_lab                           import ResearchLab
from validation_engine                      import ValidationEngine
from meta_learning                          import MetaLearningEngine
from meta_learning.regime_strategy_map      import RegimeStrategyMap

# ── EDA / Communication layer ──────────────────────────────────────────────
from communication import (
    get_bus, get_router, get_memory, get_task_queue,)
# ── Control Tower (monitoring) ────────────────────────────────────────────
from control_tower import ControlTower

# ── Edge Discovery Engine ─────────────────────────────────────────────
from edge_discovery import EdgeDiscoveryEngine
# ── Weekend Intelligence ──────────────────────────────────────────────
from orchestrator.weekend_intelligence import WeekendIntelligenceEngine

from communication import (
    EventType, MarketEvent, OpportunityEvent, RiskEvent,
    DecisionEvent, ExecutionEvent, LearningEvent, SystemEvent,
    Priority,
)

log = get_logger(__name__)

# ── Daily replacement audit accumulator (reset at midnight) ───────────────
_REPLACEMENT_DAILY_AUDIT: List[dict] = []
_REPLACEMENT_DAILY_DATE: str = ""

def _reset_replacement_accumulator() -> None:
    global _REPLACEMENT_DAILY_AUDIT, _REPLACEMENT_DAILY_DATE
    today = datetime.now().strftime("%Y-%m-%d")
    if _REPLACEMENT_DAILY_DATE != today:
        _REPLACEMENT_DAILY_AUDIT = []
        _REPLACEMENT_DAILY_DATE  = today

# ── All agent names (used to register with the MessageRouter) ──────────────
ALL_AGENTS = [
    "MasterOrchestrator",
    # Layer 0: Data Integrity
    "DataIntegrityEngine", "DataValidator", "AnomalyDetector",
    # Layer 1: Global Intelligence
    "GlobalDataAI", "MacroSignalAI", "CorrelationEngine",
    "GlobalSentimentAI", "PremarketBiasAI",
    # Layer 2: Market Intelligence
    "MarketDataAI", "MarketRegimeAI", "SectorRotationAI",
    "LiquidityAI", "EventDetectionAI", "RegimeProbabilityModel",
    # Layer 1.5: Global Distortion
    "MarketDistortionScanner",
    # Layer 3: Opportunity Engine
    "EquityScannerAI", "OptionsOpportunityAI", "ArbitrageAI",
    # Layer 4: Strategy Lab
    "StrategyGeneratorAI", "StrategyEvolutionAI", "BacktestingAI", "MetaStrategyController",
    "CapitalRiskEngine",
    # Layer 5: Risk Control
    "RiskManagerAI", "PortfolioAllocationAI", "StressTestAI",
    # Layer 5.5: Simulation
    "SimulationEngine",
    # Layer 6-7: Debate & Decision
    "MultiAgentDebate", "DecisionEngine",
    # Layer 7.5: Fail-Safe Risk Guardian
    "FailSafeRiskGuardian",
    # Layer 8: Execution
    "OrderManager",
    # Layer 9: Monitoring
    "TradeMonitor", "StrategyHealthMonitor",
    # Layer 10: Learning
    "LearningEngine",
    # Operational layers
    "SystemMonitor", "PerformanceEvaluator", "ResearchLab",
    # Validation Engine
    "ValidationEngine", "BacktestEngine", "WalkForwardAnalyzer",
    "CrossMarketValidator", "MonteCarloSimulator",
    "ParameterSensitivityAnalyzer", "RegimeRobustnessTester",
    "ValidationReportBuilder",
    # Meta-Learning Engine
    "MetaLearningEngine", "FeatureExtractor", "MetaModel",
    "TrainingEngine", "StrategyWeightPredictor", "PerformanceDataset",
]


# Module-level accessor — set by MasterOrchestrator.__init__(); used by
# Telegram bot to reach order_manager and cycle reports without creating
# a second orchestrator instance.
_ORCH_INSTANCE: "Optional[MasterOrchestrator]" = None


def get_orchestrator() -> "Optional[MasterOrchestrator]":
    """Return the running MasterOrchestrator instance (None before first init)."""
    return _ORCH_INSTANCE


def _rank_and_split_by_position_cap(
    approved_decisions: List[tuple],
    open_positions: int,
    max_positions: int,
    enabled: bool = True,
) -> Tuple[List[tuple], List[tuple]]:
    """DTA-CRE-LATE-CAP-001: the real "how many new positions can we open"
    decision, moved here (after Debate/KDA) from CapitalRiskEngine's old
    early cutoff.

    Ranks Debate/KDA-approved (signal, decision, votes) tuples by final
    decision.confidence_score (highest conviction first) and splits them
    into (to_execute, capped) using the REAL number of currently open
    positions -- not CapitalRiskEngine's cheap pre-Debate score. A signal
    that narrowly missed CRE's old early cutoff now gets a real chance to
    be evaluated by Simulation/RiskGuardian/Debate, and the position count
    is only enforced once every candidate's true quality is known.

    Pure function, never mutates its input list. `enabled=False` restores
    the pre-DTA-CRE-LATE-CAP-001 behavior (execute every Debate-approved
    signal, no late cap) — an emergency rollback switch, not a normal path.
    """
    if not approved_decisions:
        return [], []
    if not enabled:
        return list(approved_decisions), []
    available = max(0, max_positions - open_positions)
    # DTA-KDA-V2-001: the Debate score approved 374 of 381 BUYs and has no rank correlation with outcomes
    # (0.002), so the cap ranks by the v2 (12-1 momentum) conviction where a signal carries it; Debate score
    # is the fallback and the tie-break, so signals without momentum rank exactly as before.
    try:
        from knowledge_authority.kda_v2 import rank_key as _v2_key
        ranked = sorted(approved_decisions, key=lambda t: _v2_key(t[0], t[1]), reverse=True)
    except Exception:
        ranked = sorted(approved_decisions, key=lambda t: t[1].confidence_score, reverse=True)
    return ranked[:available], ranked[available:]


class MasterOrchestrator:
    """
    Chief AI Officer — coordinates all agents and manages the full
    trade lifecycle from market open to end-of-day learning.

    EDA additions
    -------------
    • self.bus       — EventBus singleton (publish/subscribe)
    • self.router    — MessageRouter singleton (point-to-point messaging)
    • self.memory    — OrchestratorAI's own AgentMemory
    • self.task_queue— Global TaskQueue; workers started for monitoring/learning
    """

    def __init__(self):
        log.info("═" * 60)
        log.info("  AI TRADING BRAIN — Master Orchestrator Initialising")
        log.info("═" * 60)
        # ── Layer 0: Data Integrity ────────────────────────────────────
        self.data_integrity      = DataIntegrityEngine()
        # ── Layer 1: Global Market Intelligence (pre-market context) ─────
        self.global_intelligence = GlobalIntelligenceEngine()
        # ── Layer 2: Market Intelligence ──────────────────────────────
        self.market_data_ai      = MarketDataAI()
        self.market_regime_ai    = MarketRegimeAI()
        self.sector_rotation_ai  = SectorRotationAI()
        self.liquidity_ai        = LiquidityAI()
        self.event_detection_ai       = EventDetectionAI()
        self.regime_probability_model = RegimeProbabilityModel()
        # ── Continuous Monitoring (Q2 — runs in background thread) ─────
        self.market_monitor = MarketMonitor(
            feed=None,   # feed wired after order_manager init; see _start_monitor()
            on_signal=self._on_market_signal,
            on_deep_scan=self._on_deep_scan,
        )

        # ── Layer 3: Opportunity Engine ────────────────────────────────
        self.equity_scanner      = EquityScannerAI()
        self.options_opportunity  = OptionsOpportunityAI()
        self.arbitrage_ai        = ArbitrageAI()
        self.odm                 = OpportunityDensityMonitor()  # density-tracking control layer

        # ── Layer 4: Strategy Lab ──────────────────────────────────────
        self.meta_strategy       = MetaStrategyController()
        # ── Layer 2.5: Meta-Learning Engine ────────────────────────────
        self.meta_learning       = MetaLearningEngine()
        self.strategy_generator  = StrategyGeneratorAI(meta_controller=self.meta_strategy)
        self.strategy_evolution  = StrategyEvolutionAI()
        self.backtesting_ai      = BacktestingAI()
        # ── Meta-Control: Capital Risk Engine (between Lab and Risk Control) ───
        self.capital_risk_engine = CapitalRiskEngine()
        # ── Layer 5: Risk Control ──────────────────────────────────────
        self.risk_manager        = RiskManagerAI()
        self.portfolio_allocator = PortfolioAllocationAI()
        self.stress_test_ai      = StressTestAI()
        
        # ── Layer 5.5: Smart Execution & Correlation Control ──────────
        # Get capital from config; defaults to 50k for safety
        from config import TOTAL_CAPITAL
        _capital = getattr(_cfg, 'TOTAL_CAPITAL', TOTAL_CAPITAL) if '_cfg' in dir() else TOTAL_CAPITAL
        try:
            _capital = float(TOTAL_CAPITAL)
        except (TypeError, ValueError):
            _capital = 50_000
        self.smart_execution = SmartExecutionEngine(capital=_capital)
        self.correlation_engine = CorrelationEngine(max_per_sector=2)

        # ── Market Simulation Engine (between Risk Control and Debate) ────
        self.simulation_engine   = SimulationEngine(mc_runs=1_000)

        # ── Layer 7.5: Fail-Safe Risk Guardian ────────────────────────
        self.risk_guardian       = FailSafeRiskGuardian(total_capital=TOTAL_CAPITAL)

        # ── Layer 6–7: Debate & Decision ───────────────────────────────
        self.debate_system       = MultiAgentDebate()
        self.decision_engine     = DecisionEngine()

        # ── Layer 8: Execution ─────────────────────────────────────────
        self.order_manager       = OrderManager()
        # D11-001: wire RiskGuardian into OrderManager so close_position() can
        # call record_trade_result() on every confirmed trade close.
        self.order_manager.inject_risk_guardian(self.risk_guardian)

        # ── Layer 8b: Options Execution (dedicated, lot-aware) ─────────
        self.options_order_manager = get_options_order_manager()
        self.options_risk_engine   = get_options_risk_engine()
        # Pre-warm the learning tracker so it loads persisted weights
        get_options_performance_tracker()
        # ── Options Knowledge Research Pipeline (background learning loop) ──
        # GAP-024: only start when live options data is actually available
        try:
            from knowledge_system.options_research_pipeline import (
                get_options_research_pipeline as _get_orp,
            )
            from data_feeds import get_feed_manager as _gfm_orp
            _orp_cap = _gfm_orp().get_options_capability("NIFTY")
            if _orp_cap.get("chain_live", False):
                _orp = _get_orp()
                _orp.start()
                log.info("[Orchestrator] OptionsResearchPipeline background loop started (live chain confirmed).")
            else:
                log.info("[Orchestrator] OptionsResearchPipeline NOT started — Dhan options chain unavailable (synthetic data only).")
        except Exception as _orp_exc:
            log.warning("[Orchestrator] OptionsResearchPipeline not started: %s", _orp_exc)

        # ── Layer 9: Trade Monitoring ──────────────────────────────────
        self.trade_monitor       = TradeMonitor()
        # Cross-wire: both directions so each can call the other's close/deregister methods.
        self.order_manager.inject_trade_monitor(self.trade_monitor)
        self.trade_monitor.inject_order_manager(self.order_manager)
        # Re-register any positions restored from the journal so TradeMonitor
        # monitors their SL/target and can fire adaptive profit extension on them.
        for _carry in self.order_manager.get_open_orders():
            self.trade_monitor.register(_carry)
            log.debug("[Orchestrator] TradeMonitor registered carry: %s %s",
                      _carry.symbol, _carry.order_id)

        # ── Meta-Control: Strategy Health Monitor (between Monitoring & Learning)
        self.strategy_health     = StrategyHealthMonitor()

        # ── Layer 10: Learning ─────────────────────────────────────
        self.learning_engine     = LearningEngine()
        self.learning_engine.inject_health_monitor(self.strategy_health)
        # ── Q3: Strategy Performance Tracker (win rate / expectancy / auto-disable)
        self.perf_tracker        = StrategyPerformanceTracker()
        # ── Q3: Regime → Strategy best-fit map (meta-learning mechanism 2)
        self.regime_strategy_map = RegimeStrategyMap()
        # ── KDA-003: Shadow Knowledge Intelligence Pipeline ─────────────────
        try:
            from knowledge_authority.knowledge_decision_pipeline import get_knowledge_pipeline as _get_kdp
            self.knowledge_pipeline = _get_kdp()
            log.info("[Orchestrator] KnowledgeDecisionPipeline initialised (shadow mode).")
        except Exception as _kdp_init_exc:
            log.warning("[Orchestrator] KnowledgeDecisionPipeline not loaded: %s", _kdp_init_exc)
            self.knowledge_pipeline = None
        # ── KBS-001: Historical Knowledge Bootstrap (background, idempotent) ─
        # Injects up to 1yr of breakout-signal OutcomeRecords into the HBE pool
        # so KDA can produce DEVELOPING/USEFUL evidence from day 1 rather than
        # waiting months for live observations to accumulate.
        # Runs in a background thread so it never delays startup.
        # Idempotency: noop if bootstrap ran within the last 30 calendar days.
        def _run_kb_bootstrap():
            try:
                from learning_system.historical_bootstrap import run_bootstrap_if_needed as _kbs_run
                _kbs_result = _kbs_run()
                log.info(
                    "[KBS-001] Background bootstrap complete: status=%s injected=%d",
                    _kbs_result.get("status"), _kbs_result.get("records_injected", 0),
                )
            except Exception as _kbs_exc:
                log.warning("[KBS-001] Background bootstrap failed (non-critical): %s", _kbs_exc)
        try:
            import threading as _threading_kbs
            _kbs_thread = _threading_kbs.Thread(
                target=_run_kb_bootstrap, daemon=True, name="KBS001-bootstrap"
            )
            _kbs_thread.start()
            log.info("[KBS-001] Historical bootstrap thread started.")
        except Exception as _kbs_thread_exc:
            log.warning("[KBS-001] Could not start bootstrap thread: %s", _kbs_thread_exc)
        # ── R-001 Phase 2: Platform Intelligence Gateway adapter ──────────────
        try:
            from market_learning.pig_integration import PIGTradingAdapter, PIGInfluencePolicy
            from market_learning.mls_config import MLSConfig as _MLSConfig
            _pig_cfg = _MLSConfig()
            self.pig_adapter: Optional[PIGTradingAdapter] = PIGTradingAdapter(
                policy=PIGInfluencePolicy.from_config(_pig_cfg),
                config=_pig_cfg,
            )
        except Exception as _pig_init_exc:
            log.warning("[Orchestrator] PIG adapter not loaded: %s", _pig_init_exc)
            self.pig_adapter = None
        # ── MarketLearningCoordinator (owns AMLS + DRE, resolves O-ADD-001) ──
        try:
            from market_learning.market_learning_coordinator import MarketLearningCoordinator as _MLC
            from market_learning.amls import AutonomousMarketLearningScheduler as _AMLS
            from market_learning.dre_engine import DNAReinforcementEngine as _DRE
            from config import AMLS_ENABLED as _amls_enabled
            _amls_inst = _AMLS(pig_adapter=self.pig_adapter) if _amls_enabled else None
            _dre_inst  = _DRE()
            self.mlc  = _MLC(amls=_amls_inst, dre=_dre_inst, pig_adapter=self.pig_adapter)
            self.amls = _amls_inst   # backward-compat alias
            log.info("[Orchestrator] MarketLearningCoordinator ready (amls=%s dre=%s pig=%s)",
                     _amls_inst is not None, True, self.pig_adapter is not None)
        except Exception as _mlc_init_exc:
            log.warning("[Orchestrator] MarketLearningCoordinator not loaded: %s", _mlc_init_exc)
            self.mlc  = None
            self.amls = None
        # ── Daily AI Self-Evaluation ──────────────────────────────
        self.self_evaluator      = DailyAISelfEvaluator()

        # ── Operational layers ─────────────────────────────────────────
        self.system_monitor      = SystemMonitor()
        self.performance_evaluator = PerformanceEvaluator(capital=TOTAL_CAPITAL)  # GAP-005 fix
        self.research_lab        = ResearchLab()
        # ── Validation Engine ──────────────────────────────────────────
        self.validation_engine   = ValidationEngine(n_mc_runs=1_000)

        self._halt = False
        # ── Cycle diagnostic state (set by sub-methods, read at cycle end) ──
        self._last_sl_reject_summary: dict = {}
        self._last_rc_reject_summary: dict = {}
        self._last_options_placed: int = 0
        self._last_oqg_summary: dict = {}

        # ── EDA Communication Layer ────────────────────────────────────
        self.bus        = get_bus()
        self.router     = get_router()
        self.memory     = get_memory("MasterOrchestrator")
        self.task_queue = get_task_queue()
        self._setup_eda()
        # ── Control Tower (passive observer — wire after bus is ready) ─────
        self.control_tower = ControlTower.get_instance(self.bus)

        # ── Edge Discovery Engine (research layer) ────────────────────
        self.edge_discovery = EdgeDiscoveryEngine()
        # ── Weekend Intelligence Engine ───────────────────────────────
        self.weekend_intelligence = WeekendIntelligenceEngine(orchestrator=self)
        # Cache last snapshot so the EOD learning cycle can run EDE
        self._last_snapshot: Optional[MarketSnapshot] = None
        # K-003: Accumulate today's signals for cross-signal aggregation at EOD
        self._todays_signals: list = []
        # Last completed cycle report — read by Telegram /cycle command
        self._last_cycle_report: dict = {}
        # Feed-degraded escalation counter (symbol → consecutive degraded cycles)
        self._feed_degraded_counts: dict = {}
        # OIOS pipeline stage consecutive failure counters (stage_name → int).
        # Telegram alert fires when a stage fails 3 consecutive daily runs.
        # Resets to 0 on any successful run of that stage.
        self._oios_fail_counts: dict = {}
        # Monitoring continuity: tracks last successful _do_monitor execution.
        # Used by FIX #3 blackout detection to emit [MonitoringGap] warnings.
        # P0: restored from data/monitor_state.json on startup so container
        # restarts during market hours don't silently hide monitoring gaps.
        self._last_monitor_ts: Optional[datetime] = None
        try:
            import json as _json_mts_init
            _mts_path = os.path.join(os.path.dirname(__file__), '..', 'data', 'monitor_state.json')
            with open(_mts_path) as _mts_f:
                _mts_saved = _json_mts_init.load(_mts_f).get('last_monitor_ts')
                if _mts_saved:
                    self._last_monitor_ts = datetime.fromisoformat(_mts_saved)
                    log.info('[Monitor] Restored _last_monitor_ts=%s from disk.', _mts_saved)
        except FileNotFoundError:
            pass  # first run — no state file yet
        except Exception as _mts_exc:
            log.debug('[Monitor] Could not restore monitor timestamp: %s', _mts_exc)
        # Counts cycles where open positions existed but the price feed was empty.
        # Incremented in _do_monitor; reset to 0 on any successful check_all().
        self._missed_monitor_cycles: int = 0
        # GAP-030: consecutive full-cycle abort counter (market intelligence failure)
        # Sends a Telegram alert after 5 consecutive aborts and resets on any success.
        self._consecutive_cycle_aborts: int = 0

        # ── Persistence + Notifications ───────────────────────────────
        try:
            from database      import get_db
            from notifications import get_notifier
            self.db       = get_db()
            self.notifier = get_notifier()
            self.db.log_event("orchestrator", "SYSTEM_START",
                              "Master Orchestrator initialised")
        except Exception as _exc:
            log.warning("[Orchestrator] DB/Notifier not available: %s", _exc)
            self.db       = None
            self.notifier = None

        log.info("All agents initialised successfully.")

        # Phase 1 — [RuntimeImportAudit]: prove exact files executing after restart
        try:
            import inspect as _inspect
            import learning_system.daily_self_evaluation as _dse_mod
            import trade_monitoring.trade_analytics       as _ta_mod
            import learning_system.eod_retrospective      as _retro_mod
            log.info(
                "[RuntimeImportAudit] daily_self_evaluation=%s "
                "trade_analytics=%s eod_retrospective=%s pid=%d",
                os.path.abspath(_inspect.getfile(_dse_mod.DailyAISelfEvaluator)),
                os.path.abspath(_inspect.getfile(_ta_mod.TradeAnalytics)),
                os.path.abspath(_inspect.getfile(_retro_mod.EODRetrospective))
                    if hasattr(_retro_mod, "EODRetrospective")
                    else _retro_mod.__file__,
                os.getpid(),
            )
        except Exception as _ria_exc:
            log.warning("[RuntimeImportAudit] FAILED: %s", _ria_exc)

        # Register as the global singleton (for Telegram bot access)
        global _ORCH_INSTANCE
        _ORCH_INSTANCE = self

        # Bootstrap: write universe seed if data/nifty500_universe.json is absent.
        # The scheduled Monday 08:30 rebuild owns the file on an ongoing basis; this
        # one-time write on startup ensures coverage between deploy and the first
        # scheduled rebuild (e.g. fresh VPS, wiped volume, mid-week first deploy).
        # Uses the same _write_universe_json() that the weekly scheduler calls.
        try:
            from pathlib import Path as _Path_u
            _uf = _Path_u(__file__).parent.parent / "data" / "nifty500_universe.json"
            if not _uf.exists():
                from opportunity_engine.market_scanner import _write_universe_json
                if _write_universe_json():
                    log.info("[UniverseBootstrap] data/nifty500_universe.json written on first startup.")
                else:
                    log.warning("[UniverseBootstrap] Universe seed write failed — scanner will use 230-symbol builtin fallback.")
        except Exception as _ub_exc:
            log.warning("[UniverseBootstrap] Could not write universe seed: %s", _ub_exc)

        # GAP-023: Startup health gate — verify critical components initialised
        _failed_components = []
        for _comp_name, _comp_obj in [
            ("OrderManager",          self.order_manager),
            ("TradeMonitor",          self.trade_monitor),
            ("RiskGuardian",          self.risk_guardian),
            ("LearningEngine",        self.learning_engine),
            ("EquityScanner",         self.equity_scanner),
        ]:
            if _comp_obj is None:
                _failed_components.append(_comp_name)
        if _failed_components:
            log.critical("[StartupHealthGate] CRITICAL: %d component(s) failed to init: %s",
                         len(_failed_components), _failed_components)
            try:
                from notifications.notifier_manager import get_notifier as _sng
                _sng().send_alert(
                    f"\u26a0\ufe0f STARTUP FAILURE: {len(_failed_components)} critical components failed.\n"
                    f"Failed: {_failed_components}\n"
                    f"Trading disabled until restart."
                )
            except Exception:
                pass
            self._halt = True
        else:
            log.info("[StartupHealthGate] All critical components initialised successfully.")

    # ──────────────────────────────────────────────────────────────────
    # EDA SETUP
    # ──────────────────────────────────────────────────────────────────

    def _setup_eda(self):
        """
        • Register all agents with the MessageRouter so they can exchange
          direct messages.
        • Subscribe the Orchestrator to key system events.
        • Start background TaskQueue workers for monitoring and learning.
        """
        # Register every agent in the router
        for name in ALL_AGENTS:
            self.router.register(name)

        # Subscribe to SYSTEM_HALT events (e.g. Risk Manager sends one on breach)
        self.bus.subscribe(
            EventType.SYSTEM_HALT,
            self._on_system_halt,
            agent_name="MasterOrchestrator",
            priority=10,   # highest priority
        )

        # Subscribe to DRAWDOWN_ALERT
        self.bus.subscribe(
            EventType.DRAWDOWN_ALERT,
            self._on_drawdown_alert,
            agent_name="MasterOrchestrator",
        )

        # Start TaskQueue workers so background tasks run without blocking cycles
        self.task_queue.start_worker("TradeMonitor")
        self.task_queue.start_worker("LearningEngine")
        self.task_queue.start_worker("MasterOrchestrator")

        # ── Wire OIOS execution feedback bridge (shadow-safe, fire-and-forget) ──
        try:
            from oios.execution_bridge import get_execution_bridge
            self._oios_exec_bridge = get_execution_bridge()
            self._oios_exec_bridge.subscribe(self.bus)
            log.info("[EDA] OIOS execution feedback bridge wired.")
        except Exception as _bridge_exc:
            log.warning("[EDA] OIOS execution bridge not loaded: %s", _bridge_exc)

        # ── Wire Equity-Hedge Shadow Engine (shadow-safe, fire-and-forget) ──
        # DTA-EQUITY-HEDGE-SHADOW-001: read-only observer of equity's own
        # ORDER_PLACED events (source_agent="OrderManager" only -- ignores
        # OptionsOrderManager's own events, keeping index-options and
        # single-stock evidence domains separate). Never reads from or
        # writes back into equity decisions -- equity ecosystem behaviour
        # is unaffected whether this loads or not.
        try:
            from knowledge_system.equity_hedge_shadow_engine import (
                get_equity_hedge_shadow_engine,
            )
            self._equity_hedge_shadow = get_equity_hedge_shadow_engine()
            self._equity_hedge_shadow.subscribe(self.bus)
            self._equity_hedge_shadow.start()
            log.info("[EDA] Equity-hedge shadow engine wired (shadow-only, no live capital).")
        except Exception as _ehs_exc:
            log.warning("[EDA] Equity-hedge shadow engine not loaded: %s", _ehs_exc)

        try:
            from knowledge_system.option_research_observer import start_option_research
            start_option_research()
            log.info("[OptionResearch] Isolated observation worker started.")
        except Exception:
            log.warning("[OptionResearch] Observer startup failed", exc_info=True)

        log.info("[EDA] Communication layer wired. Bus ready. Workers started.")

    def _on_system_halt(self, event):
        log.critical("[EDA] SYSTEM_HALT event received — halting trading. Source: %s",
                     event.source_agent)
        self._halt = True
        self.order_manager.close_all_positions()
        # Mark session dirty — streak must reset at EOD
        try:
            from learning_system.strategy_performance_tracker import get_stability_ledger
            get_stability_ledger().flag_session_issue(
                f"SYSTEM_HALT from {event.source_agent}")
        except Exception:
            pass

    def _on_drawdown_alert(self, event):
        pct = event.payload.get("drawdown_pct", 0) * 100
        log.warning("[EDA] DRAWDOWN_ALERT: %.1f%% drawdown reported.", pct)
        if pct >= DRAWDOWN_HALT_PCT * 100:
            self._halt = True
            self.order_manager.close_all_positions()
            # Mark session dirty — a real drawdown halt is a structural event
            try:
                from learning_system.strategy_performance_tracker import get_stability_ledger
                get_stability_ledger().flag_session_issue(
                    f"DRAWDOWN_HALT {pct:.1f}%")
            except Exception:
                pass

    # ── Continuous Monitoring callbacks (Q2) ──────────────────────────────────

    def _start_monitor(self) -> None:
        """Wire a live feed into MarketMonitor and start the background thread."""
        if self.market_monitor.is_running:
            return
        try:
            from data_feeds import get_feed_manager
            self.market_monitor._feed = get_feed_manager().dhan  # reuse singleton DhanFeed
            self.market_monitor.start()
            log.info("[Orchestrator] ✅ Continuous market monitoring started.")
        except Exception as exc:
            log.warning("[Orchestrator] Could not start market monitor: %s", exc)

    def _sync_dhan_token(self) -> None:
        """
        DTA-002: Detect a new DTA-001 token (changed generation_id) and hot-swap
        it into the live DhanFeed singleton, AND into the live order-placement
        brokers (OrderManager, OptionsOrderManager) -- without restarting the
        container. Extended to cover the order-placement brokers after a real
        incident where they kept using a stale daily-session token (Dhan
        DH-901 Invalid_Authentication) even though the data feed's token was
        correctly refreshed every day.

        Runs every 5 minutes via the scheduler.  Safe to call any time — idempotent.
        Never logs the JWT; never places/modifies/cancels orders.
        """
        try:
            from scripts.dhan_auth.dhan_token_sync import get_token_sync
            from data_feeds import get_feed_manager
            result = get_token_sync().maybe_sync(
                get_feed_manager(),
                order_managers=[self.order_manager, self.options_order_manager],
            )
            action = result.get("action", "")
            if action == "RELOADED":
                log.info(
                    "[DTA-002] Token hot-swapped into live DhanFeed. "
                    "generation_id=%s broker_reloads=%s",
                    result.get("generation_id"), result.get("broker_reloads"),
                )
            elif action == "RELOAD_FAILED":
                log.warning(
                    "[DTA-002] Token reload failed — will retry next cycle. "
                    "generation_id=%s error=%s",
                    result.get("generation_id"), result.get("error"),
                )
                # DTA-003: notify Telegram on reload failure (rate-limited 1/h)
                try:
                    from scripts.dhan_auth.dhan_token_notifier import get_token_notifier
                    get_token_notifier().notify_reload_result(
                        gen_id=result.get("generation_id", ""),
                        success=False,
                        error=str(result.get("error", "")),
                    )
                except Exception:
                    pass
            # NO_CHANGE / NO_METADATA / SKIPPED_LOCK_BUSY → silent (expected no-ops)
        except Exception as exc:
            log.debug("[DTA-002] Token sync check skipped: %s", exc)

    def _write_readiness_health(self) -> None:
        """Write dhan_readiness.json snapshot (scheduled every 30 min)."""
        try:
            from live_operations.dhan_readiness_health import write_readiness_health
            write_readiness_health()
        except Exception as exc:
            log.debug("[Readiness] Health write failed: %s", exc)

    def _on_market_signal(self, event_type: str, data: dict) -> None:
        """
        Called by MarketMonitor on every real-time signal.
        Routes events to the EventBus for downstream agents.
        """
        log.info("[Orchestrator] 📡 Market signal: %s — %s", event_type, data)
        try:
            self.bus.publish(MarketEvent(
                event_type=EventType.PRICE_UPDATE,
                source_agent="MarketMonitor",
                payload={"signal_type": event_type, **data},
            ))
            # Telegram alert for high-priority signals
            if event_type in ("CIRCUIT_DROP_ALERT", "VIX_SPIKE") and self.notifier:
                sym  = data.get("symbol", "")
                val  = data.get("change_pct") or data.get("jump_pct", "")
                self.notifier.send_alert(
                    f"⚠️ <b>{event_type}</b> — {sym} {val}"
                )
        except Exception as exc:
            log.debug("[Orchestrator] Signal dispatch error: %s", exc)

    def _on_deep_scan(self, scan_name: str) -> None:
        """
        Called by MarketMonitor when a scheduled deep-scan time fires.
        Triggers the appropriate analysis layer.
        scan_name may carry a correlation ID: "{name}#{id}" — strip before use.
        """
        # Parse optional correlation ID embedded by MarketMonitor
        if "#" in scan_name:
            actual_name, scan_id = scan_name.split("#", 1)
        else:
            actual_name, scan_id = scan_name, scan_name

        log.info("[Orchestrator] [ScanStart] id=%s scan=%s", scan_id, actual_name)
        _t0 = time.monotonic()
        if self._halt:
            log.info("[Orchestrator] [ScanDone]  id=%s scan=%s result=HALTED duration=0ms", scan_id, actual_name)
            return
        try:
            # Force-expire the GlobalDataAI cache so the next cycle fetches fresh data
            try:
                self.global_intelligence.data_ai._last_fetch_ts = 0.0
            except Exception:
                pass

            if actual_name == "market_open_regime":
                # Re-run regime classification with fresh data
                raw = self.market_data_ai.fetch()
                self.market_regime_ai.classify(raw)
            elif actual_name in ("first_opportunity_scan", "strategy_evaluation",
                               "mid_morning_scan", "mid_session_scan",
                               "afternoon_scan", "early_afternoon_scan"):
                # ── Layer 1: ExecutionWindowGuard ─────────────────────────
                # The deep-scan path bypasses _guarded_cycle and calls
                # run_full_cycle directly via the task queue.  Guard here
                # so no full cycle (and therefore no order placement) is
                # submitted before the 09:45 execution window opens.
                _now_scan = datetime.now()
                _scan_win = _now_scan.replace(hour=9, minute=45, second=0, microsecond=0)
                if _now_scan < _scan_win:
                    _mins = int((_scan_win - _now_scan).total_seconds() / 60)
                    log.info(
                        "[ExecWindowGuard] L1 deep_scan=%s suppressed at %s — "
                        "execution window opens 09:45 (%d min remaining).",
                        actual_name, _now_scan.strftime("%H:%M:%S"), _mins,
                    )
                    return
                # ── end Layer 1 ───────────────────────────────────────────
                # Lightweight opportunity re-scan (non-blocking)
                self.task_queue.submit_to(
                    "MasterOrchestrator",
                    self.run_full_cycle,
                    priority=Priority.HIGH,
                    description=f"deep_scan:{actual_name}:{scan_id}",
                )
            elif actual_name == "closing_analysis":
                log.info("[Orchestrator] Closing analysis — checking positions.")
                self.bus.publish(SystemEvent(
                    event_type=EventType.CYCLE_STARTED,
                    source_agent="MasterOrchestrator",
                    payload={"ts": datetime.now().isoformat(), "label": "closing_analysis"},
                ))
                self.trade_monitor.check_open_positions()
                # Also evaluate options exit conditions
                try:
                    _closed = self.options_order_manager.check_exits()
                    if _closed:
                        log.info("[Orchestrator] Options check_exits: %d position(s) closed.", _closed)
                except Exception as _oe:
                    log.debug("[Orchestrator] options check_exits error: %s", _oe)
                self.bus.publish(SystemEvent(
                    event_type=EventType.CYCLE_COMPLETE,
                    source_agent="MasterOrchestrator",
                    payload={"label": "closing_analysis"},
                ))
            _dur = int((time.monotonic() - _t0) * 1000)
            log.info("[Orchestrator] [ScanDone]  id=%s scan=%s result=OK duration=%dms", scan_id, actual_name, _dur)
        except Exception as exc:
            _dur = int((time.monotonic() - _t0) * 1000)
            log.warning("[Orchestrator] [ScanDone]  id=%s scan=%s result=ERROR duration=%dms: %s",
                        scan_id, actual_name, _dur, exc)

    # ──────────────────────────────────────────────────────────────────
    # PRIMARY CYCLE
    # ──────────────────────────────────────────────────────────────────

    def run_full_cycle(self) -> None:
        """Execute one complete analysis + execution cycle."""
        if self._halt:
            log.warning("Trading halted — skipping cycle.")
            log.info("[GlobalAbortCause] cause=self._halt cycle_skipped=True")
            return

        # ── Layer 2: ExecutionWindowGuard ─────────────────────────────────
        # Defence-in-depth: catch any call path that bypassed Layer 1.
        # run_full_cycle() must never execute before 09:45 IST.
        _rfc_now = datetime.now()
        _rfc_win = _rfc_now.replace(hour=9, minute=45, second=0, microsecond=0)
        if _rfc_now < _rfc_win:
            _rfc_mins = int((_rfc_win - _rfc_now).total_seconds() / 60)
            log.info(
                "[ExecWindowGuard] L2 run_full_cycle suppressed at %s — "
                "execution window opens 09:45 (%d min remaining).",
                _rfc_now.strftime("%H:%M:%S"), _rfc_mins,
            )
            log.info("[GlobalAbortCause] cause=exec_window_not_open cycle_skipped=True")
            return
        # ── end Layer 2 ───────────────────────────────────────────────────

        # ── Emergency Kill Switch Check ──────────────────────────────────
        if not is_trading_enabled():
            status = get_kill_switch_status()
            log.critical(
                "🚨 EMERGENCY KILL SWITCH ACTIVE — Trading disabled. Reason: %s",
                status.get("reason", "Unknown")
            )
            log.info("[GlobalAbortCause] cause=kill_switch reason=%s cycle_skipped=True",
                     status.get("reason", "Unknown"))
            return

        log.info("▶ Starting full analysis cycle — %s",
                 datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        self.system_monitor.start_cycle()

        # ── Observability: CandidateFreshnessAudit ────────────────────────
        try:
            import json as _json_cfa
            from pathlib import Path as _Path_cfa
            from datetime import datetime as _dt_cfa, date as _date_cfa
            _cfa_today  = _date_cfa.today().isoformat()
            _cfa_path   = _Path_cfa("data/daily_candidates.json")
            _cfa_n      = 0
            _cfa_fresh  = False
            _cfa_stale_n = 0
            _cfa_ttl_h  = 0.0
            if _cfa_path.exists():
                try:
                    _cfa_data = _json_cfa.loads(_cfa_path.read_text(encoding="utf-8"))
                    _cfa_cands = _cfa_data.get("candidates", [])
                    _cfa_n    = len(_cfa_cands)
                    _cfa_mtime = _cfa_path.stat().st_mtime
                    _cfa_fresh = _date_cfa.fromtimestamp(_cfa_mtime).isoformat() == _cfa_today
                    _now_ts   = _dt_cfa.now().timestamp()
                    for _c in _cfa_cands:
                        _vu = _c.get("valid_until_utc") or _c.get("expires_at")
                        if _vu:
                            try:
                                import time as _time_cfa
                                _exp = _dt_cfa.fromisoformat(_vu.replace("Z", "+00:00")).timestamp()
                                if _exp < _now_ts:
                                    _cfa_stale_n += 1
                            except Exception:
                                pass
                except Exception:
                    pass
            log.info(
                "[CandidateFreshnessAudit] date=%s candidates=%d fresh=%s stale_count=%d",
                _cfa_today, _cfa_n, _cfa_fresh, _cfa_stale_n,
            )
        except Exception as _cfa_exc:
            log.debug("[CandidateFreshnessAudit] skipped: %s", _cfa_exc)

        # V2.5: Shadow audit — fire-and-forget, never delays the cycle
        try:
            from opportunity_engine.delta_refresh_shadow import run_shadow_audit as _rsa
            _rsa(datetime.now().strftime("%H%M"))
        except Exception:
            pass

        # ── Expire / context-invalidate LIMIT orders from prior cycle(s) ─
        # Four checks (in priority order):
        #   1. Time expiry (3 × 5-min candles = 15 min)
        #   2. Distortion event active this cycle
        #   3. Market regime has changed since signal was created
        #   4. VIX spike ≥ threshold + 30% relative rise vs. signal VIX
        # All context values come from the PREVIOUS cycle's snapshot so the
        # check is available at the very start of the new cycle, before new
        # market data is fetched.
        _prev_regime    = (
            str(self._last_snapshot.regime.value)
            if self._last_snapshot and hasattr(self._last_snapshot.regime, "value")
            else str(getattr(self._last_snapshot, "regime", ""))
            if self._last_snapshot else ""
        )
        _prev_vix       = float(getattr(self._last_snapshot, "vix", 0.0)) if self._last_snapshot else 0.0
        # DTA-AET-FIX-001: use trading_allowed (scanner's own behavior verdict),
        # not the raw any_distortion flag. any_distortion flips True from a
        # single low-severity flag (e.g. currency_stress) even while the
        # scanner's own risk_level=NORMAL and trading_allowed=True in the same
        # snapshot -- trading_allowed is only False at risk_level=EXTREME
        # (see global_intelligence/market_distortion_scanner.py::_build_behavior_overrides).
        # Audited 2026-09-11: 18/18 any_distortion=True snapshots in the prior
        # week also had trading_allowed=True, and 0 of 54 resulting AET
        # deferrals that week ever resolved into a placed order.
        _prev_distortion = not bool(getattr(
            getattr(self.global_intelligence.last_distortion, "behavior_overrides", None),
            "trading_allowed", True,
        ))
        _expired_ids = self.order_manager.check_and_expire_stale_limits(
            current_regime    = _prev_regime,
            current_vix       = _prev_vix,
            distortion_active = _prev_distortion,
        )
        for _oid in _expired_ids:
            self.bus.publish(SystemEvent(
                event_type=EventType.ORDER_REJECTED,
                source_agent="OrderManager",
                payload={"order_id": _oid, "reason": "context_invalidated"},
            ))

        # ── Re-entry: attempt to re-place time-expired limit orders ───
        # Only runs when context is still valid (regime unchanged, no
        # distortion, VIX not spiked).  Uses previous-cycle snapshot so
        # the check is available before new market data is fetched.
        _reentry_records = self.order_manager.attempt_all_reentries(
            current_prices    = {},           # skip price-proximity in live loop
            current_regime    = _prev_regime,
            current_vix       = _prev_vix,
            distortion_active = _prev_distortion,
        )
        for _reo in _reentry_records:
            self.trade_monitor.register(_reo)
            self.bus.publish(ExecutionEvent(
                event_type=EventType.ORDER_PLACED,
                source_agent="OrderManager",
                payload={
                    "order_id":    _reo.order_id,
                    "symbol":      _reo.symbol,
                    "direction":   _reo.direction,
                    "entry_price": _reo.entry_price,
                    "strategy":    _reo.strategy,
                    "reason":      "reentry",
                },
            ))

        # ── AET confirmations: place deferred CONFIRMATION-mode orders ─
        # Orders deferred because VIX was elevated or distortion was active
        # at signal time are re-evaluated each cycle.  If conditions have
        # normalised within AET_MAX_WAIT_CANDLES, the limit order is placed now.
        _aet_records = self.order_manager.attempt_aet_confirmations(
            current_vix       = _prev_vix,
            current_regime    = _prev_regime,
            distortion_active = _prev_distortion,
        )
        for _aeo in _aet_records:
            self.trade_monitor.register(_aeo)
            self.bus.publish(ExecutionEvent(
                event_type=EventType.ORDER_PLACED,
                source_agent="OrderManager",
                payload={
                    "order_id":    _aeo.order_id,
                    "symbol":      _aeo.symbol,
                    "direction":   _aeo.direction,
                    "entry_price": _aeo.entry_price,
                    "strategy":    _aeo.strategy,
                    "reason":      "aet_confirmed",
                },
            ))

        self.bus.publish(SystemEvent(
            event_type=EventType.CYCLE_STARTED,
            source_agent="MasterOrchestrator",
            payload={"ts": datetime.now().isoformat()},
        ))

        # ── S/R Level validity guard — runs once per calendar day ────────────
        # If container started late (missed 08:00 premarket_init), stale levels
        # would persist. The same-day guard in validate_and_refresh_sr_levels()
        # makes this a no-op after the first successful run each day.
        try:
            from opportunity_engine.equity_scanner_ai import validate_and_refresh_sr_levels
            _sr = validate_and_refresh_sr_levels()
            if _sr.get("repaired", 0) > 0:
                log.warning(
                    "[SRLevelGuard] %d stale S/R levels repaired before cycle — "
                    "symbols: %s", _sr["repaired"], _sr.get("broken_symbols", []),
                )
        except Exception as _sr_exc:
            log.debug("[SRLevelGuard] skipped: %s", _sr_exc)

        # ── STEP 0: Global Market Intelligence ────────────────────────
        with self.system_monitor.time_layer("GlobalIntelligence"):
            log.info("── Layer 1: Global Market Intelligence ──")
            premarket_bias = self.global_intelligence.run()
        if self._abort_if_timed_out("GlobalIntelligence"): return

        # ── STEP 0.5: Publish distortion result to event bus ──────────
        _dist = self.global_intelligence.last_distortion
        if _dist.any_distortion or _dist.stress_score >= 3:
            log.warning("[Orchestrator] ⚠ Distortion: Risk=%s  Score=%d/8  Flags=%s",
                        _dist.risk_level, _dist.stress_score,
                        _dist.active_flags or "none")
            if self.notifier and _dist.risk_level in ("HIGH", "EXTREME"):
                from notifications.message_text import distortion_text
                self.notifier.plain_alert(
                    "Market stress warning",
                    distortion_text(_dist.risk_level, _dist.stress_score,
                                    _dist.active_flags or []),
                )
        self.bus.publish(SystemEvent(
            event_type=EventType.DISTORTION_DETECTED,
            source_agent="MarketDistortionScanner",
            payload={
                "risk_level":          _dist.risk_level,
                "stress_score":        _dist.stress_score,
                "any_distortion":      _dist.any_distortion,
                "active_flags":        _dist.active_flags,
                "trading_allowed":     _dist.behavior_overrides.trading_allowed,
                "size_multiplier":     _dist.behavior_overrides.position_size_multiplier,
                "max_new_trades":      _dist.behavior_overrides.max_new_trades,
                "hedge_preferred":     _dist.behavior_overrides.hedge_preferred,
                "sector_watches":      _dist.sector_watches,
            },
        ))

        # ── STEP 1: Market Intelligence (+ Data Integrity gate) ────────
        with self.system_monitor.time_layer("MarketIntelligence"):
            snapshot: MarketSnapshot = self._run_market_intelligence(premarket_bias)
        if snapshot is None:
            log.error("Market intelligence failed. Aborting cycle.")
            self.system_monitor.finalize_cycle(had_error=True)
            # GAP-030: consecutive abort circuit breaker
            self._consecutive_cycle_aborts += 1
            if self._consecutive_cycle_aborts >= 5:
                log.critical("[CircuitBreaker] %d consecutive cycle aborts — market data failure persistent.",
                             self._consecutive_cycle_aborts)
                try:
                    from notifications.notifier_manager import get_notifier as _cb_ntf
                    _cb_ntf().send_alert(
                        f"\u26a0\ufe0f CIRCUIT BREAKER: {self._consecutive_cycle_aborts} consecutive cycle aborts.\n"
                        f"MarketIntelligence returning None. Data feed may be down.\n"
                        f"System is running but generating zero signals."
                    )
                    self._consecutive_cycle_aborts = 0  # reset after alert
                except Exception:
                    pass
            return
        if self._abort_if_timed_out("MarketIntelligence"): return

        # ── STEP 1.3: Regime Probability Model ────────────────────────
        # Computes soft probabilities for all 4 regimes so the system can
        # lean toward strategies early — before a regime is fully confirmed.
        # Also provides fallback strategy weights when the ML model is cold.
        with self.system_monitor.time_layer("RegimeProbabilityModel"):
            log.info("── Layer 2.3: Regime Probability Model ──")
            _regime_probs: RegimeProbabilities = self.regime_probability_model.compute(
                snapshot,
                stress_score=self.global_intelligence.last_distortion.stress_score,
            )
            self.bus.publish(SystemEvent(
                event_type=EventType.REGIME_PROBABILITY_COMPUTED,
                source_agent="RegimeProbabilityModel",
                payload=_regime_probs.to_dict(),
            ))

        # ── STEP 1.5: Meta-Learning — predict strategy weights ─────────
        with self.system_monitor.time_layer("MetaLearning"):
            log.info("── Layer 2.5: Meta-Learning Engine ──")
            from strategy_lab.strategy_generator_ai import STRATEGY_PARAMS
            _all_strats = list(STRATEGY_PARAMS.keys())
            ml_allocation = self.meta_learning.predict(
                snapshot, _all_strats, print_report=False)
            if ml_allocation.model_active:
                # ML model is warm — use its weights; blend in 20% MRPM for stability
                _mrpm_w = _regime_probs.map_to_strategy_names(_all_strats)
                _ml_w   = ml_allocation.allocations or {}
                _blended = {
                    s: round(_ml_w.get(s, 0.0) * 0.80 + _mrpm_w.get(s, 0.0) * 0.20, 4)
                    for s in _all_strats
                }
                self.meta_strategy.set_ml_weights(_blended)
            else:
                # ML model is cold — use MRPM directly as strategy allocation
                _mrpm_w = _regime_probs.map_to_strategy_names(_all_strats)
                self.meta_strategy.set_ml_weights(_mrpm_w)
            log.info("[MetaLearning] Top strategy: %s  |  Model: %s  |  MRPM dominant: %s",
                     ml_allocation.top_strategy or "(warming up)",
                     "Active" if ml_allocation.model_active else "→ MRPM fallback",
                     _regime_probs.dominant.value)
            self.bus.publish(SystemEvent(
                event_type=EventType.META_LEARNING_APPLIED,
                source_agent="MetaLearningEngine",
                payload={
                    "top_strategy": ml_allocation.top_strategy or "",
                    "model_active": ml_allocation.model_active,
                    "allocations":  {k: round(v, 4)
                                     for k, v in (ml_allocation.allocations or {}).items()},
                },
            ))

        # ── STEP 2: Opportunity Scan (ODM-guided) ─────────────────────
        _diag = TradeDiagnosticEngine()  # observability only — no pipeline effect
        # ── DTA-038: record cycle start ───────────────────────────────
        _dta038_cycle_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
        try:
            from audit.dta038_manager import get_dta038_manager as _get_dta038
            _get_dta038().on_cycle_start(
                cycle_id=_dta038_cycle_id,
                regime=str(getattr(snapshot.regime, "value", str(getattr(snapshot, "regime", ""))) or ""),
                vix=float(getattr(snapshot, "vix", 0.0) or 0.0),
            )
        except Exception as _dta_exc:
            log.debug("[DTA038] cycle_start hook error: %s", _dta_exc)
        # ─────────────────────────────────────────────────────────────
        odm_directive = self.odm.get_directive(snapshot)
        if odm_directive.tier != "NORMAL":
            log.info("[ODM] %s", odm_directive.message)
        with self.system_monitor.time_layer("OpportunityEngine"):
            signals: List[TradeSignal] = self._run_opportunity_engine(snapshot, odm_directive)
        if not signals:
            log.info("No opportunities found this cycle.")
            _diag.record_stage("OpportunityEngine", 0, 0, "NO_ENTRY_CONDITIONS_MET")
            _diag.set_totals(0, 0)
            _diag.generate()
            # ── DTA-038: Zero-signals early exit ──────────────────────
            try:
                from audit.dta038_manager import get_dta038_manager as _get_dta038
                _get_dta038().on_cycle_end(signals_generated=0)
            except Exception as _dta_exc:
                log.debug("[DTA038] zero_signals cycle_end error: %s", _dta_exc)
            # ──────────────────────────────────────────────────────────
            self.odm.record_cycle(signals_generated=0, approved_trades=0)
            self.system_monitor.finalize_cycle()
            return

        # ── KLP-001: Knowledge evaluation (before StrategyLab) ───────
        # Scores and ranks all signals using KNOWLEDGE_RESEARCH_SCORE_v1,
        # selects a knowledge top-5, and writes KNOWLEDGE_OBSERVATION records.
        # Runs BEFORE StrategyLab to ensure independence.  Never raises.
        _lol_trading_date = getattr(snapshot, "date", None) or datetime.now().strftime("%Y-%m-%d")
        try:
            from learning_system.learning_observation_ledger import get_lol as _get_lol
            _get_lol().record_observations(signals, _lol_trading_date)
        except Exception as _lol_obs_exc:
            log.debug("[LOL] Observation recording skipped: %s", _lol_obs_exc)
        try:
            from opportunity_engine.klp_evaluator import get_klp_evaluator as _get_klp
            _klp_obs = _get_klp().evaluate_and_record(signals, snapshot)
            if _klp_obs:
                log.info(
                    "[KLP-001] Knowledge evaluation: total=%d selected=%d",
                    len(_klp_obs),
                    sum(1 for r in _klp_obs if r.get("knowledge_selected")),
                )
        except Exception as _klp_exc:
            log.debug("[KLP-001] Knowledge evaluation skipped: %s", _klp_exc)

        # ── STEP 3: Strategy Evaluation ──────────────────────────────
        with self.system_monitor.time_layer("StrategyLab"):
            enriched_signals = self._run_strategy_lab(signals, snapshot)
        if self._abort_if_timed_out("StrategyLab"): return

        # ── KLP-001: Strategy annotation (after StrategyLab) ─────────
        # Annotates each original signal with its StrategyLab outcome and
        # computes the knowledge-vs-strategy disagreement label.  Never raises.
        try:
            from opportunity_engine.klp_evaluator import get_klp_evaluator as _get_klp2
            _approved_syms = {s.symbol for s in enriched_signals}
            _rejected_syms = {
                s.symbol: "STRATEGY_REJECTED"
                for s in signals
                if s.symbol not in _approved_syms
            }
            _get_klp2().annotate_strategy_outcome(
                signals, _approved_syms, _rejected_syms, snapshot
            )
        except Exception as _klp2_exc:
            log.debug("[KLP-001] Strategy annotation skipped: %s", _klp2_exc)

        _sl_reasons = getattr(self, '_last_sl_reject_summary', {})
        # KDA_ONLY_ROUTED signals are not blocked: StrategyLab hands them to KDA, which evaluates them (DTA-SYSTEM-019/020).
        # Counting them as StrategyLab drops made it the "dominant blocker" and sent the diagnostic's advice to the wrong place.
        _sl_routed = int(_sl_reasons.get("KDA_ONLY_ROUTED", 0) or 0) if isinstance(_sl_reasons, dict) else 0
        _sl_blockers = {k: v for k, v in _sl_reasons.items() if k != "KDA_ONLY_ROUTED"} if isinstance(_sl_reasons, dict) else {}
        _sl_top = max(_sl_blockers, key=_sl_blockers.get, default="NONE") if _sl_blockers else "OK"
        _diag.record_stage("StrategyLab", len(signals), min(len(signals), len(enriched_signals) + _sl_routed), _sl_top)
        # ── DTA-038: Strategy stage trace ────────────────────────────────
        try:
            from audit.dta038_trace import get_trace_manager as _dta038_tm
            _dta038_tm().record_strategy_outcomes(signals, enriched_signals)
        except Exception as _dta_exc:
            log.debug("[DTA038] strategy_outcomes hook error: %s", _dta_exc)
        # ─────────────────────────────────────────────────────────────
        try:
            from audit.dta041_pit_discovery_evidence import get_pit_discovery_evidence_recorder
            get_pit_discovery_evidence_recorder().record_stage_outcomes(
                signals, {signal.symbol for signal in enriched_signals}, "STRATEGYLAB", "STRATEGY_REJECTED",
            )
        except Exception:
            pass

        # ── KDA: Knowledge Intelligence Authority + signal merge ─────────────
        # DTA-KDA-FINAL-AUTHORITY-001 (architectural rule, formalized 2026-09-11):
        #   KDA is the SOLE, FINAL authority on BUY / SELL / REJECT.
        #   StrategyLab is OBSERVATION ONLY from this point forward in the
        #   pipeline: its output is recorded (authorization_source, comparison
        #   logs, override-rate metrics) for research/audit purposes, but is
        #   NEVER read again to approve, reject, size, or rank a trade.
        #   A StrategyLab REJECT does not block a KDA BUY/SELL. A StrategyLab
        #   PASS does not survive a KDA HOLD. Downstream risk layers
        #   (CapitalRiskEngine, RiskControl, RiskGuardian, MarketSimulation,
        #   CorrelationEngine) remain fully independent vetoes -- this rule
        #   only concerns StrategyLab's role, not risk/safety gating.
        # KDA runs on ALL original scanner signals. Signals authorized by KDA
        # (KNOWLEDGE_BUY/SELL) enter the production path even if StrategyLab
        # rejected them. StrategyLab is demoted to SHADOW/CONTEXT.
        # PAPER_TRADING=true is enforced downstream in OrderManager — unchanged.
        # Failure: any exception → enriched_signals unchanged (StrategyLab output used).
        _sl_signal_map = {s.symbol: s for s in enriched_signals}  # StrategyLab-approved
        _kda_results: dict = {}          # symbol → KDA result dict
        _kda_authorized: set = set()    # symbols where KDA says KNOWLEDGE_BUY/SELL
        if self.knowledge_pipeline is not None and signals:
            try:
                # ARCH-003 GAP-A: enriched market context — was only 5 fields
                _dist_info = getattr(self.global_intelligence, "last_distortion", None)
                _kda_mc = {
                    "regime":  str(getattr(snapshot, "regime", {}) and
                                   getattr(snapshot.regime, "value", str(getattr(snapshot, "regime", "")))
                                   or ""),
                    "vix":     float(getattr(snapshot, "vix",     0.0) or 0.0),
                    "pcr":     float(getattr(snapshot, "pcr",     0.0) or 0.0),
                    "breadth": float(getattr(snapshot, "breadth", 0.0) or 0.0),
                    "global_bias": str(getattr(premarket_bias, "bias", "") if premarket_bias else ""),
                    # Additional context: global sentiment, distortion, sector
                    "global_sentiment_score": float(
                        getattr(premarket_bias, "sentiment_score", 0.0) or 0.0
                        if premarket_bias else 0.0),
                    "stress_score": int(
                        getattr(_dist_info, "stress_score", 0) or 0
                        if _dist_info else 0),
                    "distortion_risk_level": str(
                        getattr(_dist_info, "risk_level", "NORMAL") or "NORMAL"
                        if _dist_info else "NORMAL"),
                    "sector_flows": {
                        sf.sector_name: sf.flow_score
                        for sf in (getattr(snapshot, "sector_flows", []) or [])
                        if hasattr(sf, "sector_name")
                    },
                    "advance_decline": float(
                        getattr(snapshot, "advance_decline_ratio", 0.0) or 0.0),
                }
                _kda_approved_syms = {s.symbol for s in enriched_signals}
                _kda_strat_map     = {s.symbol: s for s in enriched_signals}
                for _kda_sig in signals:
                    # DTA-KDA-V2-001 (root cause of 715 garbage KDA records, 2.3% of the ledger): options and
                    # spread signals carry a premium as "entry price" and the index ATR, so the equity KDA
                    # produced targets like -21,458 and an "expected move" of 99.8%, and polluted the evidence
                    # base. They have their own gates (OptionsRiskEngine); KDA does not evaluate them.
                    if _kda_sig.signal_type in (_SigType.OPTIONS, _SigType.SPREAD):
                        continue
                    _is_approved   = _kda_sig.symbol in _kda_approved_syms
                    _enr_sig       = _kda_strat_map.get(_kda_sig.symbol, _kda_sig)
                    _kda_strat_ctx = {
                        "status": "PASS" if _is_approved else "REJECT",
                        "strategy_pass": _is_approved,
                        "strategy_name": str(getattr(_enr_sig, "strategy_name", "") or "UNKNOWN"),
                        "strategy_score": float(getattr(_enr_sig, "confidence", 0.0) or 0.0),
                        "strategy_rejection_reason": (
                            None if _is_approved else
                            str(_sl_reasons.get(_kda_sig.symbol, "STRATEGY_REJECTED"))
                        ),
                    }
                    _r = self.knowledge_pipeline.run_knowledge_shadow(
                        signal=_kda_sig,
                        market_context=_kda_mc,
                        strategy_info=_kda_strat_ctx,
                    )
                    _kda_results[_kda_sig.symbol] = _r
                    if _r.get("kda_decision") in ("KNOWLEDGE_BUY", "KNOWLEDGE_SELL"):
                        _kda_authorized.add(_kda_sig.symbol)

                    # Attach first-class KDA authority score
                    _kda_sig.knowledge_authority_score = (
                        float(_r.get("knowledge_authority_score"))
                        if _r.get("knowledge_authority_score") is not None else None
                    )

                    # KDA Conviction Calculation: compute standardized conviction for ALL KDA-authorized
                    # opportunities with eligible or validated evidence, independent of strategy_name.
                    if (
                        _r.get("kda_decision") in ("KNOWLEDGE_BUY", "KNOWLEDGE_SELL")
                        and _r.get("evidence_state") in ("DECISION_ELIGIBLE", "VALIDATED")
                    ):
                        _kr_ev_b   = _r.get("evidence_state", "")
                        _kr_ess    = float(_r.get("effective_sample_size") or
                                           _r.get("hbe_ess") or 0.0)
                        _kr_thp    = _r.get("hbe_target_hit_prob")  # P(target hit) = win rate
                        _kr_base   = 8.0 if _kr_ess >= 100.0 else 7.0
                        # DTA-KDA-CONV-002: win-rate adjustment made symmetric.
                        # Previously this term only ever added (0 to +1.5) for a
                        # win-rate above 55% and floored at 0 otherwise -- meaning a
                        # large sample with a POOR historical win-rate (e.g. 8%)
                        # got no penalty at all, and conviction was driven almost
                        # entirely by sample size (_kr_base). Same slope, now applied
                        # symmetrically below 55% as well, so a bad track record
                        # actually pulls conviction down instead of just failing to
                        # raise it. Evidenced in production 2026-09-11 (MOTHERSON,
                        # ess=1669, thp=8%, conviction was 8.0 -- now 6.5).
                        _kr_wr     = (max(-1.5, min(1.5, (_kr_thp - 0.55) * 7.5))
                                      if _kr_thp is not None else 0.0)
                        _kr_conv   = round(min(9.5, max(0.0, _kr_base + _kr_wr)), 2)
                        _kda_sig.kda_conviction = _kr_conv

                        # DTA-KDA-AUTHORITY-001: confidence floor now applies to ANY
                        # KDA-authorized VALIDATED/DECISION_ELIGIBLE signal, not only ones
                        # labeled knowledge_referred — evidence quality is the gate, not the
                        # scanner/StrategyLab strategy label attached to the signal.
                        if _kr_conv > _kda_sig.confidence:
                            log.info(
                                "[KDA-AUTHORITY] %s: KDA conviction "
                                "%.1f → %.2f (ess=%.0f thp=%.0f%% evidence=%s strategy=%s)",
                                _kda_sig.symbol, _kda_sig.confidence, _kr_conv,
                                _kr_ess, (_kr_thp or 0) * 100, _kr_ev_b,
                                getattr(_kda_sig, "strategy_name", ""),
                            )
                            _kda_sig.confidence = _kr_conv
                            # DTA-CONFIDENCE-PROVENANCE-001: make the override
                            # permanent on the signal itself, not just a log line,
                            # so every downstream consumer/record can tell this is
                            # no longer the raw scanner value.
                            _kda_sig.confidence_source = "KDA_CONVICTION_OVERRIDE"
                    else:
                        _kda_sig.kda_conviction = None
                    # DTA-KDA-V2-001: keep the legacy conviction, and where v2 applies (equity BUY with a
                    # momentum percentile) make the 12-1 momentum conviction the live one. Fail-open.
                    try:
                        from knowledge_authority import kda_v2 as _kv2
                        _kv2.apply(_kda_sig, _r.get("kda_decision"))
                    except Exception:
                        pass

                # ── Build merged signal list (KDA union StrategyLab) ─────────
                # Phase 1: annotate and keep StrategyLab-approved signals.
                # ARCH-005: KNOWLEDGE_HOLD = KDA found material conflict → StrategyLab cannot override.
                _kda_hold_blocked = 0
                _merged: list = []
                _seen: set = set()
                for _sig in enriched_signals:
                    _r2 = _kda_results.get(_sig.symbol, {})
                    _kda_dec2 = _r2.get("kda_decision")
                    # KDA HOLD = evidence reviewed + material conflict. StrategyLab approval overridden.
                    if _kda_dec2 == "KNOWLEDGE_HOLD":
                        log.info(
                            "[KDA-AUTHORITY] %s: StrategyLab PASS blocked by KDA HOLD "
                            "(material conflict, evidence_state=%s).",
                            _sig.symbol, _r2.get("evidence_state"),
                        )
                        _kda_hold_blocked += 1
                        continue
                    _sig.authorization_source = (
                        "BOTH" if _sig.symbol in _kda_authorized else "STRATEGY_LAB"
                    )
                    _sig.kda_decision       = _kda_dec2
                    _sig.kda_evidence_state = _r2.get("evidence_state")
                    _sig.knowledge_authority_score = (
                        float(_r2.get("knowledge_authority_score"))
                        if _r2.get("knowledge_authority_score") is not None else None
                    )
                    _kda_tgt = _r2.get("knowledge_target")
                    _kda_stp = _r2.get("knowledge_stop")
                    _kda_hor = _r2.get("expected_days_p50")
                    _kda_hor_src = _r2.get("horizon_source", "NONE")
                    _sig.kda_target      = float(_kda_tgt) if _kda_tgt else None
                    _sig.kda_stop        = float(_kda_stp) if _kda_stp else None
                    _sig.kda_horizon_p50 = int(_kda_hor)  if _kda_hor else None
                    _sig.horizon_source  = _kda_hor_src
                    # KDA empirical target/stop when VALIDATED or DECISION_ELIGIBLE
                    if (
                        _sig.symbol in _kda_authorized
                        and _kda_tgt and _kda_stp
                        and not _r2.get("fallback_used")
                        and _r2.get("evidence_state") in ("VALIDATED", "DECISION_ELIGIBLE")
                    ):
                        _sig.target_price  = float(_kda_tgt)
                        _sig.stop_loss     = float(_kda_stp)
                        _sig.target_source = "KDA_EMPIRICAL"
                        _sig.stop_source   = "KDA_EMPIRICAL"
                    else:
                        _sig.target_source = "ATR_FALLBACK"
                        _sig.stop_source   = "ATR_FALLBACK"
                    _merged.append(_sig)
                    _seen.add(_sig.symbol)

                # Phase 2: add KDA-only authorized signals (StrategyLab rejected)
                # DTA-KDA-AUTHORITY-WIDEN-001: GAP-029's confidence floor removed — it
                # used StrategyLab/scanner-mutable confidence to gate an already-
                # authorized KDA decision. Independent risk/safety gates downstream
                # (RiskManagerAI R:R/stop/heat/duplicate, RiskGuardian, CRE exposure
                # caps) remain fully intact and unaffected by this removal.
                _kda_only_added = 0
                for _orig_sig in signals:
                    if _orig_sig.symbol in _seen or _orig_sig.symbol not in _kda_authorized:
                        continue
                    _r3 = _kda_results[_orig_sig.symbol]
                    _r3_ev = _r3.get("evidence_state", "")
                    _kda_hor_src3 = _r3.get("horizon_source", "NONE")
                    _orig_sig.authorization_source = "KDA"
                    _orig_sig.kda_decision       = _r3.get("kda_decision")
                    _orig_sig.kda_evidence_state = _r3.get("evidence_state")
                    _orig_sig.knowledge_authority_score = (
                        float(_r3.get("knowledge_authority_score"))
                        if _r3.get("knowledge_authority_score") is not None else None
                    )
                    _kda_tgt3 = _r3.get("knowledge_target")
                    _kda_stp3 = _r3.get("knowledge_stop")
                    _kda_hor3 = _r3.get("expected_days_p50")
                    _orig_sig.kda_target      = float(_kda_tgt3) if _kda_tgt3 else None
                    _orig_sig.kda_stop        = float(_kda_stp3) if _kda_stp3 else None
                    _orig_sig.kda_horizon_p50 = int(_kda_hor3)   if _kda_hor3 else None
                    _orig_sig.horizon_source  = _kda_hor_src3
                    if _kda_tgt3 and _kda_stp3 and not _r3.get("fallback_used"):
                        _orig_sig.target_price  = float(_kda_tgt3)
                        _orig_sig.stop_loss     = float(_kda_stp3)
                        _orig_sig.target_source = "KDA_EMPIRICAL"
                        _orig_sig.stop_source   = "KDA_EMPIRICAL"
                    else:
                        _orig_sig.target_source = "ATR_FALLBACK"
                        _orig_sig.stop_source   = "ATR_FALLBACK"
                    # D13-005: attribute KDA-only trades to KDA, not the scanner strategy
                    _orig_sig.strategy_name = "KDA_AUTHORITY"
                    try:
                        from audit.dta041_pit_discovery_evidence import get_pit_discovery_evidence_recorder as _gpd2
                        _gpd2().record_kda_authority_gate(
                            _orig_sig, granted=True, evidence_state=_r3_ev,
                            kda_conviction=getattr(_orig_sig, "kda_conviction", None),
                            strategylab_rejection_reason=_sl_reasons.get(_orig_sig.symbol, "STRATEGY_REJECTED"),
                            confidence=_orig_sig.confidence,
                        )
                    except Exception:
                        pass
                    try:
                        from audit.dta038_trace import get_trace_manager as _dta038_tm2
                        _dta038_tm2().record_kda_authority_gate(_orig_sig, granted=True)
                    except Exception:
                        pass
                    _merged.append(_orig_sig)
                    _seen.add(_orig_sig.symbol)
                    _kda_only_added += 1

                enriched_signals = _merged

                # DTA-KDA-V2-001: once a day, log the v2 and legacy top-5 rankings to the shadow bench.
                try:
                    from knowledge_authority import kda_v2 as _kv2b
                    _kv2b.log_shadow_pair(enriched_signals)
                except Exception:
                    pass
                # ── DTA-PLAN-SHADOW-001 (approved plan, 2026-12-04): BUY candidates with no empirical
                # evidence (KDA fell back to ATR-derived target/stop) move to the shadow bench instead
                # of trading. Measured: these were 66% of KDA decisions with about zero excess return
                # (+0.04% at 5 days) versus +0.70% for evidence-backed ones. They are still logged and
                # scored daily so the comparison continues. Rollback: ENABLE_SHADOW_NO_EVIDENCE_BUYS=false.
                try:
                    if os.getenv("ENABLE_SHADOW_NO_EVIDENCE_BUYS", "true").lower() == "true":
                        from shadow_bench.bench import log_shadow as _sb_log
                        _kept, _shadowed = [], 0
                        for _s in enriched_signals:
                            _fb = _kda_results.get(_s.symbol, {}).get("fallback_used")
                            if (_fb is True and getattr(_s.direction, "value", _s.direction) == "BUY"
                                    and getattr(_s.signal_type, "value", _s.signal_type) == "equity"):
                                _sb_log("no_evidence_buys", _s.symbol, "BUY", getattr(_s, "entry_price", 0),
                                        meta={"strategy": getattr(_s, "strategy_name", ""),
                                              "kda_decision": getattr(_s, "kda_decision", None),
                                              "evidence_state": getattr(_s, "kda_evidence_state", None),
                                              "confidence": getattr(_s, "confidence", None)})
                                _shadowed += 1
                            else:
                                _kept.append(_s)
                        if _shadowed:
                            log.info("[ShadowBench] %d no-evidence BUY candidate(s) routed to shadow, %d kept",
                                     _shadowed, len(_kept))
                        enriched_signals = _kept
                except Exception as _sb_exc:
                    log.debug("[ShadowBench] routing skipped: %s", _sb_exc)

                # Carry-lane BUYs outside the top momentum fifth lose after costs (config.CARRY_MIN_MOMENTUM_PCT);
                # they are logged and scored on the shadow bench instead of traded.
                try:
                    from config import CARRY_MIN_MOMENTUM_PCT as _min_mom
                    from opportunity_engine import score_v2 as _sv2
                    from shadow_bench.bench import log_shadow as _sb_log2
                    _kept, _low = _sv2.split_by_momentum(enriched_signals, _min_mom)
                    for _s in _low:
                        _sb_log2(_sv2.SHADOW_COMPONENT, _s.symbol, "BUY", getattr(_s, "entry_price", 0),
                                 meta={"mom_pct": getattr(_s, "momentum_pct", None),
                                       "strategy": getattr(_s, "strategy_name", ""),
                                       "confidence": getattr(_s, "confidence", None)})
                    if _low:
                        log.info("[MomentumGate] %d carry BUY(s) below the %.0fth momentum percentile routed to "
                                 "shadow, %d signal(s) kept", len(_low), _min_mom * 100, len(_kept))
                    enriched_signals = _kept
                except Exception as _mg_exc:
                    log.warning("[MomentumGate] skipped: %s", _mg_exc)
                try:
                    from knowledge_authority.position_review import log_entries as _kda_log_entries
                    _kda_log_entries(enriched_signals)
                except Exception:
                    pass

                try:
                    from audit.dta041_pit_discovery_evidence import get_pit_discovery_evidence_recorder
                    get_pit_discovery_evidence_recorder().record_kda_results(signals, _kda_results)
                except Exception:
                    pass

                # ── Persist KDA vs StrategyLab comparison ────────────────────
                try:
                    import json as _kda_json
                    from pathlib import Path as _KP
                    _kda_cmp_dir = _KP("data/klp/kda")
                    _kda_cmp_dir.mkdir(parents=True, exist_ok=True)
                    _kda_cmp_path = _kda_cmp_dir / f"kda_vs_stratlab_{datetime.now().strftime('%Y-%m-%d')}.jsonl"
                    _kda_cmp_ts   = datetime.now().isoformat()
                    with open(_kda_cmp_path, "a", encoding="utf-8") as _kda_cmp_fh:
                        for _cmp_sig in signals:
                            _cr = _kda_results.get(_cmp_sig.symbol, {})
                            _cmp_fh_row = {
                                "ts": _kda_cmp_ts,
                                "symbol": _cmp_sig.symbol,
                                "scanner_direction": str(getattr(_cmp_sig.direction, "value", _cmp_sig.direction)),
                                "scanner_confidence": float(getattr(_cmp_sig, "confidence", 0.0) or 0.0),
                                "scanner_target": float(getattr(_cmp_sig, "target_price", 0.0) or 0.0),
                                "scanner_stop": float(getattr(_cmp_sig, "stop_loss", 0.0) or 0.0),
                                "strategylab_approved": _cmp_sig.symbol in _kda_approved_syms,
                                "strategylab_strategy": str(getattr(_kda_strat_map.get(_cmp_sig.symbol, _cmp_sig), "strategy_name", "N/A")),
                                "kda_decision": _cr.get("kda_decision"),
                                "kda_evidence_state": _cr.get("evidence_state"),
                                "kda_authority": _cr.get("kda_authority"),
                                "kda_target": _cr.get("knowledge_target"),
                                "kda_stop": _cr.get("knowledge_stop"),
                                "kda_horizon_p50": _cr.get("expected_days_p50"),
                                "kda_authorized": _cmp_sig.symbol in _kda_authorized,
                                "authorization_source": (
                                    "BOTH" if _cmp_sig.symbol in _kda_approved_syms and _cmp_sig.symbol in _kda_authorized
                                    else "STRATEGY_LAB" if _cmp_sig.symbol in _kda_approved_syms
                                    else "KDA" if _cmp_sig.symbol in _kda_authorized
                                    else "NONE"
                                ),
                                "kda_fallback_used": _cr.get("fallback_used"),
                                "target_source": getattr(_kda_strat_map.get(_cmp_sig.symbol, _cmp_sig), "target_source", None),
                                "stop_source": getattr(_kda_strat_map.get(_cmp_sig.symbol, _cmp_sig), "stop_source", None),
                                "horizon_source": _cr.get("horizon_source"),
                                "kda_hold_blocked": _kda_dec2 == "KNOWLEDGE_HOLD" if (_kda_dec2 := _cr.get("kda_decision")) else False,
                            }
                            _kda_cmp_fh.write(_kda_json.dumps(_cmp_fh_row) + "\n")
                except Exception:
                    pass

                _last_r = next(iter(_kda_results.values()), {}) if _kda_results else {}
                log.info(
                    "[KDA] Authority decisions: %d/%d signals processed. "
                    "kda_authorized=%d kda_only_added=%d kda_hold_blocked=%d "
                    "hbe_ess=%s kfe_pool=%s",
                    len(_kda_results), len(signals),
                    len(_kda_authorized), _kda_only_added, _kda_hold_blocked,
                    _last_r.get("hbe_ess") or "?",
                    _last_r.get("kfe_pool_size") or "?",
                )
                # DTA-KDA-DIAG-001: accumulate today's override rate so it's
                # visible as a daily metric, not just in per-cycle logs.
                try:
                    from control_tower.pipeline_forensic_reporter import get_forensic_reporter as _gfr_kda
                    _gfr_kda().record_kda_authority(
                        total=len(_kda_results),
                        authorized=len(_kda_authorized),
                        only_added=_kda_only_added,
                        hold_blocked=_kda_hold_blocked,
                    )
                except Exception as _kda_diag_exc:
                    log.debug("[KDA] Daily aggregate recording error: %s", _kda_diag_exc)
            except Exception as _kda_intraday_exc:
                log.debug("[KDA] Authority pipeline error: %s", _kda_intraday_exc)

        # ── LOL: Record lifecycle decision state for all signals ──────────────
        # Called after KDA merge so we know the authorization_source for each signal.
        # Non-blocking: wrapped in try/except; never affects the production path.
        try:
            from learning_system.learning_observation_ledger import get_lol as _get_lol2
            _get_lol2().update_decisions(
                original_signals=signals,
                enriched_signals=enriched_signals,
                kda_results=_kda_results if '_kda_results' in locals() else {},
                trading_date=_lol_trading_date,
            )
        except Exception as _lol_dec_exc:
            log.debug("[LOL] Decision update skipped: %s", _lol_dec_exc)

        # ── STEP 3.6 (DTA-OPTIONS-CRE-ISOLATION-001): split options/spread
        # signals out of enriched_signals BEFORE CapitalRiskEngine.
        # Root cause (Phase D audit): CapitalRiskEngine ranked ALL signals
        # (equity + options + arb) together and enforced ONE shared
        # MAX_POSITIONS cap. Equity generates 25-40 candidates/cycle vs. ~2
        # for options, so options were crowded out of the ranked cutoff on
        # effectively every cycle (100% of CRE rejections in the retention
        # window were MAX_POSITIONS_CAP). Options now bypass CapitalRiskEngine
        # entirely -- OptionsRiskEngine (Step 4b Layer C) is their sole,
        # independent capital/risk gate, exactly as already documented at the
        # Options Fast-Path site. Equity's enriched_signals, ranking, and
        # MAX_POSITIONS cap below are completely unaffected: this only
        # removes options/spread entries from the list equity was never
        # meaningfully competing with anyway.
        _early_options_signals = [
            s for s in enriched_signals
            if s.signal_type in (_SigType.OPTIONS, _SigType.SPREAD)
        ]
        enriched_signals = [
            s for s in enriched_signals
            if s.signal_type not in (_SigType.OPTIONS, _SigType.SPREAD)
        ]

        # ── DTA-MOMENTUM-SLEEVE-001: the momentum sleeve's names join here, after KDA and StrategyLab
        # (their own evidence is the pre-registered momentum ledger, and KDA would replace the sleeve's
        # stop and target with short-horizon empirical ones). They run through every risk gate below.
        try:
            from positional_research.momentum_sleeve import run_momentum_sleeve_bridge
            _momentum_new = run_momentum_sleeve_bridge(self.order_manager)
            if _momentum_new:
                log.info("[MomentumSleeve] %d signal(s) added to this cycle.", len(_momentum_new))
                enriched_signals = list(enriched_signals) + list(_momentum_new)
        except Exception as _mom_exc:
            log.debug("[MomentumSleeve] skipped: %s", _mom_exc)

        # ── STEP 3.5: Capital Risk Engine ────────────────────────────
        # DTA-SELECTION-ENGINE-001: the selection engine's signals are ranked among
        # themselves (their own capacity lane); mixed into the equity pool they sat at
        # cap_rank 44-55 of a 15-name cutoff and were pruned before any real gate saw them.
        _engine_sigs = [s for s in enriched_signals if getattr(s, "selection_engine", False)]
        _momentum_sigs = [s for s in enriched_signals if getattr(s, "positional_sleeve", False)]
        _cre_input = [s for s in enriched_signals
                      if not getattr(s, "selection_engine", False) and not getattr(s, "positional_sleeve", False)]
        with self.system_monitor.time_layer("CapitalRiskEngine"):
            portfolio = self.order_manager.get_portfolio()
            cre_engine_signals = (
                self.capital_risk_engine.allocate(_engine_sigs, snapshot, portfolio)
                if _engine_sigs else []
            )
            cre_momentum_signals = (
                self.capital_risk_engine.allocate(_momentum_sigs, snapshot, portfolio)
                if _momentum_sigs else []
            )
            cre_signals = self.capital_risk_engine.allocate(
                _cre_input, snapshot, portfolio
            ) + cre_engine_signals + cre_momentum_signals
        # DTA-CRE-DIAG-001: surface CRE's own already-computed dominant
        # rejection reason instead of leaving the diagnostic as "unknown".
        from risk_control.capital_risk_engine import (
            get_last_cycle_dominant_rejection_reason as _get_cre_dom_reason,
        )
        _diag.record_stage(
            "CapitalRiskEngine", len(enriched_signals), len(cre_signals),
            primary_blocker=_get_cre_dom_reason(),
        )
        # ── DTA-038: CRE stage trace ──────────────────────────────────────
        try:
            from audit.dta038_trace import get_trace_manager as _dta038_tm
            _dta038_tm().record_cre_outcomes(enriched_signals, cre_signals)
        except Exception as _dta_exc:
            log.debug("[DTA038] cre_outcomes hook error: %s", _dta_exc)
        # ─────────────────────────────────────────────────────────────
        try:
            from audit.dta041_pit_discovery_evidence import get_pit_discovery_evidence_recorder
            get_pit_discovery_evidence_recorder().record_stage_outcomes(
                enriched_signals, {signal.symbol for signal in cre_signals}, "CRE", "CRE_QTY_ZERO",
            )
        except Exception:
            pass

        # ── LOL: Record CRE-blocked signals (QTY_ZERO etc.) ──────────────────
        # Signals that passed StrategyLab but were blocked by CapitalRiskEngine
        # are recorded as BLOCKED with block_reason for counterfactual analysis.
        # Non-blocking: never affects the production path.
        try:
            from learning_system.learning_observation_ledger import get_lol as _get_lol_cre
            _cre_pass_syms   = {s.symbol for s in cre_signals}
            _cre_blocked_sigs = [s for s in enriched_signals if s.symbol not in _cre_pass_syms]
            if _cre_blocked_sigs:
                _get_lol_cre().update_cre_blocking(
                    signals=_cre_blocked_sigs,
                    block_reason="CRE_QTY_ZERO",
                    trading_date=_lol_trading_date,
                )
                log.debug("[LOL] CRE blocking recorded for %d signals", len(_cre_blocked_sigs))
        except Exception as _lol_cre_exc:
            log.debug("[LOL] CRE blocking update skipped: %s", _lol_cre_exc)

        # ── [PortfolioCapacityAudit] — slot utilization ───────────────────
        try:
            from risk_control.capital_risk_engine import _MAX_POSITIONS as _CRE_MAX
            _pca_positions   = list(portfolio.positions.values()) if portfolio else []
            _pca_n_open      = len(_pca_positions)
            _pca_now         = datetime.now()
            _pca_profitable  = sum(1 for p in _pca_positions if p.unrealised_pnl > 0)
            _pca_losing      = sum(1 for p in _pca_positions if p.unrealised_pnl < 0)
            _pca_stale       = sum(1 for p in _pca_positions if not p.has_live_ltp)
            _pca_over2d      = sum(
                1 for p in _pca_positions
                if (_pca_now - p.entry_time).total_seconds() >= 2 * 86400
            )
            _pca_over3d      = sum(
                1 for p in _pca_positions
                if (_pca_now - p.entry_time).total_seconds() >= 3 * 86400
            )
            _pca_slots_avail = max(0, _CRE_MAX - _pca_n_open)
            _pca_blocked     = _pca_n_open >= _CRE_MAX
            log.info(
                "[PortfolioCapacityAudit] max_positions=%d positions_open=%d "
                "positions_stale=%d positions_profitable=%d positions_losing=%d "
                "positions_over_2_days=%d positions_over_3_days=%d "
                "available_slots=%d blocked_due_to_capacity=%s",
                _CRE_MAX, _pca_n_open,
                _pca_stale, _pca_profitable, _pca_losing,
                _pca_over2d, _pca_over3d,
                _pca_slots_avail, _pca_blocked,
            )
        except Exception as _pca_exc:
            log.debug("[PortfolioCapacityAudit] skipped: %s", _pca_exc)

        # ── [PortfolioQualityAudit] + [ReplacementOpportunityAudit] ──────────
        try:
            from risk_control.capital_risk_engine import (
                get_last_cycle_exposure_rejections as _get_ec_cycle,
                _MAX_POSITIONS as _CRE_MAX_POS,
            )
            _ec_cycle_rejs = _get_ec_cycle()

            # ── [PortfolioQualityAudit] ─────────────────────────────────
            _pqa_orders = self.order_manager.get_open_orders()
            _pqa_n      = len(_pqa_orders)
            if _pqa_n > 0:
                _pqa_scores    = [r.confidence_score for r in _pqa_orders]
                _pqa_avg_sc    = round(sum(_pqa_scores) / _pqa_n, 2)
                _pqa_min_sc    = min(_pqa_scores)
                _pqa_max_sc    = max(_pqa_scores)
                _pqa_weakest   = next((r.symbol for r in _pqa_orders
                                       if r.confidence_score == _pqa_min_sc), "NONE")
                _pqa_strongest = next((r.symbol for r in _pqa_orders
                                       if r.confidence_score == _pqa_max_sc), "NONE")
            else:
                _pqa_avg_sc = _pqa_min_sc = _pqa_max_sc = 0.0
                _pqa_weakest = _pqa_strongest = "NONE"
            log.info(
                "[PortfolioQualityAudit] positions_open=%d avg_portfolio_score=%.2f "
                "lowest_score=%.2f highest_score=%.2f avg_confidence=%.2f "
                "weakest_position=%s strongest_position=%s",
                _pqa_n, _pqa_avg_sc, _pqa_min_sc, _pqa_max_sc, _pqa_avg_sc,
                _pqa_weakest, _pqa_strongest,
            )

            # ── [ReplacementOpportunityAudit] per heat-rejected signal ──
            _reset_replacement_accumulator()
            _pqa_now = datetime.now()
            for _ec_r in _ec_cycle_rejs:
                try:
                    _roa_sym   = _ec_r["symbol"]
                    _roa_score = _ec_r.get("score", 0.0)
                    _roa_conv  = _ec_r.get("conviction", 0.0)
                    _roa_strat = _ec_r.get("strategy", "unknown")
                    _roa_entry = _ec_r.get("entry", 0.0)
                    _roa_stop  = _ec_r.get("stop", 0.0)
                    _roa_tgt   = _ec_r.get("target", 0.0)
                    _roa_rr    = _ec_r.get("rr", 0.0)

                    # Build evictable candidate list (mirrors _smart_swap_check logic)
                    _roa_candidates = []
                    for _roa_rec in _pqa_orders:
                        if _roa_rec.status != "open":
                            continue
                        _roa_age = ((_pqa_now - _roa_rec.placed_at).total_seconds() / 60.0
                                    if _roa_rec.placed_at else 999.0)
                        if _roa_age < 20.0:
                            continue  # too fresh
                        _roa_risk = (abs(_roa_rec.entry_price - _roa_rec.stop_loss)
                                     if _roa_rec.stop_loss and
                                     _roa_rec.stop_loss != _roa_rec.entry_price else 0.0)
                        _roa_pos  = portfolio.positions.get(_roa_rec.symbol)
                        _roa_r    = None
                        if _roa_pos and _roa_pos.has_live_ltp and _roa_risk > 0:
                            _roa_r = (
                                (_roa_pos.ltp - _roa_rec.entry_price) / _roa_risk
                                if _roa_rec.direction == "BUY"
                                else (_roa_rec.entry_price - _roa_pos.ltp) / _roa_risk
                            )
                        if _roa_r is not None and _roa_r >= 1.5:
                            continue  # safe winner — never evict
                        _roa_candidates.append((_roa_r, _roa_age, _roa_rec))

                    _roa_portfolio_full = _pqa_n >= _CRE_MAX_POS
                    _roa_has_candidate  = len(_roa_candidates) > 0
                    _roa_wk_sym = _roa_wk_strat = "NONE"
                    _roa_wk_sc  = _roa_wk_conf  = 0.0
                    _roa_eligible = False

                    if _roa_has_candidate:
                        _roa_candidates.sort(
                            key=lambda x: (x[0] if x[0] is not None else 0.0,
                                           x[2].confidence_score, -x[1])
                        )
                        _, _, _roa_wk_rec = _roa_candidates[0]
                        _roa_wk_sym   = _roa_wk_rec.symbol
                        _roa_wk_strat = _roa_wk_rec.strategy
                        _roa_wk_sc    = _roa_wk_rec.confidence_score
                        _roa_wk_conf  = _roa_wk_rec.confidence_score
                        # Score-delta gate (mirrors _SWAP_SCORE_DELTA = 0.5)
                        _roa_eligible = _roa_score >= _roa_wk_sc + 0.5
                        # RR gate (mirrors _SWAP_MIN_NEW_RR = 1.5)
                        if _roa_rr < 1.5:
                            _roa_eligible = False

                    _roa_sc_delta   = round(_roa_score - _roa_wk_sc, 2)
                    _roa_conf_delta = round(_roa_conv - _roa_wk_conf, 2)

                    if not _roa_portfolio_full:
                        _roa_rej = "PORTFOLIO_NOT_FULL"
                    elif not _roa_has_candidate:
                        _roa_rej = "NO_EVICTABLE_POSITIONS"
                    elif _roa_rr < 1.5:
                        _roa_rej = "NEW_SIGNAL_RR_TOO_LOW"
                    elif not _roa_eligible:
                        _roa_rej = "SCORE_DELTA_INSUFFICIENT"
                    else:
                        _roa_rej = "REPLACEMENT_ELIGIBLE_NOT_TRIGGERED"

                    log.info(
                        "[ReplacementOpportunityAudit] symbol=%s strategy=%s "
                        "new_signal_score=%.2f new_signal_confidence=%.2f "
                        "new_signal_conviction=%.2f portfolio_full=%s "
                        "lowest_position_symbol=%s lowest_position_strategy=%s "
                        "lowest_position_score=%.2f lowest_position_confidence=%.2f "
                        "score_delta=%.2f confidence_delta=%.2f "
                        "replacement_candidate=%s replacement_eligible=%s "
                        "replacement_triggered=False rejection_reason=%s",
                        _roa_sym, _roa_strat,
                        _roa_score, _roa_score, _roa_conv,
                        _roa_portfolio_full,
                        _roa_wk_sym, _roa_wk_strat,
                        _roa_wk_sc, _roa_wk_conf,
                        _roa_sc_delta, _roa_conf_delta,
                        _roa_has_candidate, _roa_eligible,
                        _roa_rej,
                    )
                    _REPLACEMENT_DAILY_AUDIT.append({
                        "symbol":        _roa_sym,
                        "strategy":      _roa_strat,
                        "score":         _roa_score,
                        "candidate":     _roa_has_candidate,
                        "eligible":      _roa_eligible,
                        "score_delta":   _roa_sc_delta,
                        "rej_reason":    _roa_rej,
                    })
                except Exception as _roa_exc:
                    log.debug("[ReplacementOpportunityAudit] per-signal error: %s", _roa_exc)

        except Exception as _rep_block_exc:
            log.debug("[ReplacementOpportunityAudit] block skipped: %s", _rep_block_exc)

        # ── STEP 4: Risk Filtering ─────────────────────────────────
        with self.system_monitor.time_layer("RiskControl"):
            approved_signals = self._run_risk_control(cre_signals, snapshot)
        if self._abort_if_timed_out("RiskControl"): return
        _rc_out_total = len(approved_signals)  # before options split; for TradeDiagnostic
        _rc_s = getattr(self, '_last_rc_reject_summary', {})
        _rc_blocker = (
            f"RR×{_rc_s.get('rr', 0)} HEAT×{_rc_s.get('heat', 0)} "
            f"OTHER×{_rc_s.get('other', 0)}"
        ) if any(_rc_s.get(k, 0) for k in ('rr', 'heat', 'other')) else "OK"
        _diag.record_stage("RiskControl", len(cre_signals), _rc_out_total, _rc_blocker)
        # ── DTA-038: RiskControl stage trace ──────────────────────────────
        try:
            from audit.dta038_trace import get_trace_manager as _dta038_tm
            _dta038_tm().record_risk_outcomes(cre_signals, approved_signals)
        except Exception as _dta_exc:
            log.debug("[DTA038] risk_outcomes hook error: %s", _dta_exc)
        # ─────────────────────────────────────────────────────────────
        try:
            from audit.dta041_pit_discovery_evidence import get_pit_discovery_evidence_recorder
            get_pit_discovery_evidence_recorder().record_stage_outcomes(
                cre_signals, {signal.symbol for signal in approved_signals}, "RISKCONTROL", "RISK_REJECTED",
            )
        except Exception:
            pass

        # ── STEP 4b: Options Fast-Path ────────────────────────────────
        # Options/spread signals must NOT pass through the equity-oriented
        # gates below (MarketSimulation stability, Debate R:R scoring,
        # SmartExecution, DecisionEngine 6.8 threshold).  They were already
        # split out at Step 3.6 (before CapitalRiskEngine) so they never
        # competed with equity for the shared MAX_POSITIONS cap either;
        # `approved_signals` here is equity/arb only by construction, no
        # re-filtering needed. Route options directly to OptionsRiskEngine
        # → OptionsOrderManager, then continue with equity signals only for
        # the remaining steps.
        _options_signals = _early_options_signals
        _n_opts_signals = len(_options_signals)  # captured for TradeDiagnostic

        if _options_signals:
            log.info("── Options Fast-Path: %d signal(s) ──", len(_options_signals))
            self._run_options_fast_path(_options_signals, snapshot)
            _oqg = getattr(self, '_last_oqg_summary', {})
            _diag.record_stage("OptionsQualityGate",
                               _oqg.get('in', _n_opts_signals),
                               _oqg.get('passed', 0),
                               "C1-C6_QUALITY_GATES" if _oqg.get('rejected', 0) > 0 else "OK")

        # ── STEP 4.5: Market Simulation ────────────────────────────────
        with self.system_monitor.time_layer("MarketSimulation"):
            sim_result: SimulationResult = self.simulation_engine.run(
                approved_signals, snapshot
            )
            self.bus.publish(SystemEvent(
                event_type=EventType.SIMULATION_COMPLETE,
                source_agent="SimulationEngine",
                payload={
                    "approved":  len(sim_result.approved_trades),
                    "rejected":  len(approved_signals) - len(sim_result.approved_trades),
                    "rate":      (len(sim_result.approved_trades)
                                  / max(len(approved_signals), 1)),
                },
            ))
            # ── Priority 6 (SimulationCalibrationAudit): threshold drift ──
            try:
                from market_simulation.simulation_calibration_audit import (
                    get_simulation_audit as _gsa,
                )
                _sa = _gsa()
                _sa.record_cycle(sim_result)
                _sa.emit_cycle_audit()
            except Exception:
                pass
        _diag.record_stage("MarketSimulation", len(approved_signals),
                           len(sim_result.approved_trades) if hasattr(sim_result, 'approved_trades') else len(approved_signals),
                           "STABILITY_THRESHOLD")

        # ── STEP 5: Fail-Safe Risk Guardian gate ───────────────────────
        with self.system_monitor.time_layer("RiskGuardian"):
            guardian_decision: GuardianDecision = self.risk_guardian.evaluate(
                sim_result.approved_trades, snapshot, portfolio
            )
        # ── Emit guardian funnel event so replay can track the rejection stage ──
        self.bus.publish(SystemEvent(
            event_type=EventType.RISK_GUARDIAN_COMPLETE,
            source_agent="RiskGuardian",
            payload={
                "approved": len(guardian_decision.approved_signals) if guardian_decision.approved else 0,
                "blocked":  len(guardian_decision.rejected_signals) if not guardian_decision.approved else 0,
                "decision": "APPROVED" if guardian_decision.approved else "BLOCKED",
            },
        ))
        try:
            from audit.dta041_pit_discovery_evidence import get_pit_discovery_evidence_recorder
            get_pit_discovery_evidence_recorder().record_stage_outcomes(
                sim_result.approved_trades,
                {signal.symbol for signal in guardian_decision.approved_signals},
                "RISK_GUARDIAN",
                guardian_decision.reason or "GUARDIAN_BLOCKED",
            )
        except Exception:
            pass
        if not guardian_decision.approved:
            log.warning("[RiskGuardian] BLOCKED: %s", guardian_decision.reason)
            # D11-013: persist RiskGuardian-blocked signals so false-rejection rate is learnable
            try:
                from analysis.rejection_tracker import get_rejection_tracker as _get_rt_rg
                _rg_rt = _get_rt_rg()
                _rg_blocked_signals = list(getattr(guardian_decision, "rejected_signals", []) or [])
                _rg_block_reason = (guardian_decision.reason or "GUARDIAN_BLOCKED")[:200]
                _rg_rule         = (guardian_decision.rule_triggered or "GUARDIAN_BLOCKED")[:80]
                for _rg_sig in _rg_blocked_signals:
                    try:
                        _rg_rt.ingest_rejection(
                            symbol=str(getattr(_rg_sig, "symbol", "UNKNOWN")),
                            strategy=str(getattr(_rg_sig, "strategy_name", "UNKNOWN") or "UNKNOWN"),
                            trade_date=datetime.now().strftime("%Y-%m-%d"),
                            decision_score=float(getattr(_rg_sig, "confidence_score", 0.0) or 0.0),
                            quality_score=0.0,
                            quality_tier="RISK_GUARDIAN_BLOCKED",
                            rejected_reason=_rg_block_reason,
                            price_at_rejection=float(getattr(_rg_sig, "entry_price", 0.0) or 0.0),
                            direction=str(getattr(_rg_sig, "direction", {}) and
                                          getattr(_rg_sig.direction, "value",
                                                  str(getattr(_rg_sig, "direction", "BUY"))) or "BUY"),
                            market_regime=_rg_rule,
                        )
                    except Exception:
                        pass
            except Exception:
                pass
            _diag.record_stage("RiskGuardian",
                               len(sim_result.approved_trades) if hasattr(sim_result, 'approved_trades') else 0,
                               0, guardian_decision.reason or "GUARDIAN_BLOCKED")
            _diag.set_totals(len(signals), 0, _n_opts_signals,
                             getattr(self, '_last_options_placed', 0))
            _diag.generate()
            # ── DTA-038: Guardian blocked — record and close cycle ─────
            try:
                from audit.dta038_trace import get_trace_manager as _dta038_tm
                _dta038_tm().record_guardian_outcome(
                    list(getattr(guardian_decision, "rejected_signals", []) or []),
                    passed=False,
                    reason=guardian_decision.reason or "GUARDIAN_BLOCKED",
                )
                from audit.dta038_manager import get_dta038_manager as _get_dta038
                _get_dta038().on_cycle_end(
                    signals_generated=len(signals),
                    strategy_passed=len(enriched_signals),
                    cre_passed=len(cre_signals),
                    risk_passed=_rc_out_total,
                    guardian_passed=0,
                )
            except Exception as _dta_exc:
                log.debug("[DTA038] guardian_blocked hook error: %s", _dta_exc)
            # ──────────────────────────────────────────────────────────
            self.system_monitor.finalize_cycle()
            return

        # ── STEP 5.5: Smart Execution & Correlation Filtering ─────────────
        # Apply intelligent trade selection BEFORE debate & decision
        log.info("── Layer 5.5: Smart Execution & Correlation Filtering ──")
        
        # Step 1: Decorrelate by sector
        # Convert TradeSignal objects to dicts for correlation engine
        # DTA-CORRELATION-001: the previous "confidence_score" attribute does
        # not exist on TradeSignal (always silently defaulted to 0.7), making
        # the "keep best per sector" ranking a no-op. Fixed to use the same
        # canonical KDA-authoritative substitution already established for
        # CRE ranking / PortfolioAllocation sizing — kda_conviction for
        # KDA-authoritative signals (neutral 0.0 if missing, never a legacy
        # fallback), legacy confidence unchanged for everyone else.
        signals_as_dicts_for_corr = []
        for s in guardian_decision.approved_signals:
            _corr_kda_authoritative = (
                getattr(s, "kda_decision", None) in ("KNOWLEDGE_BUY", "KNOWLEDGE_SELL")
                and getattr(s, "authorization_source", None) in ("KDA", "BOTH")
            )
            if _corr_kda_authoritative:
                _corr_kda_conv = getattr(s, "kda_conviction", None)
                _corr_conf = (
                    max(0.0, min(_corr_kda_conv / 10.0, 1.0))
                    if _corr_kda_conv is not None else 0.0
                )
            else:
                _corr_conf = max(0.0, min(s.confidence / 10.0, 1.0))
            signals_as_dicts_for_corr.append({
                "symbol": s.symbol,
                "sector": getattr(s, "sector", "OTHER"),
                "direction": s.direction.value if hasattr(s.direction, "value") else str(s.direction),
                "confidence": _corr_conf,
                "_original_signal": s,  # Keep reference
            })
        
        with self.system_monitor.time_layer("CorrelationEngine"):
            decorrelated_dicts = self.correlation_engine.reduce_correlation(signals_as_dicts_for_corr)
            
            # Extract original signals from decorrelated dicts
            decorrelated_signals = [
                d.get("_original_signal") for d in decorrelated_dicts
                if "_original_signal" in d and d.get("_original_signal") is not None
            ]
            
            sector_summary = self.correlation_engine.get_sector_summary(decorrelated_dicts)
            log.info(
                "[CorrelationEngine] After decorrelation: %d signals "
                "(Sector breakdown: %s)",
                len(decorrelated_signals),
                ", ".join(f"{s}: {c}" for s, c in sector_summary.items())
            )
            self.bus.publish(SystemEvent(
                event_type=EventType.RISK_CHECK_PASSED,
                source_agent="CorrelationEngine",
                payload={
                    "approved": len(decorrelated_signals),
                    "before_correlation": len(guardian_decision.approved_signals),
                    "after_correlation": len(decorrelated_signals),
                    "sector_breakdown": sector_summary,
                },
            ))
        
        # Step 2: Apply smart execution filtering
        with self.system_monitor.time_layer("SmartExecutionEngine"):
            # DTA-SMARTEXEC-002: Rule 4 ranking input uses the same canonical
            # KDA-authoritative substitution already established for CRE /
            # PortfolioAllocation / CorrelationEngine — kda_conviction/10 for
            # KDA-authoritative signals (neutral 0.0 if missing, never a
            # legacy fallback), legacy confidence/10 unchanged for everyone
            # else. Rule 1/3 no longer need a KDA flag — they operate on the
            # real quantity*entry_price notional, not a confidence-weighted
            # estimate (see filter_trades()).
            _se_trades = []
            for s in decorrelated_signals:
                _se_kda_authoritative = (
                    getattr(s, "kda_decision", None) in ("KNOWLEDGE_BUY", "KNOWLEDGE_SELL")
                    and getattr(s, "authorization_source", None) in ("KDA", "BOTH")
                )
                if _se_kda_authoritative:
                    _se_kda_conv = getattr(s, "kda_conviction", None)
                    _se_conf = (
                        max(0.0, min(_se_kda_conv / 10.0, 1.0))
                        if _se_kda_conv is not None else 0.0
                    )
                else:
                    _se_conf = max(0.0, min(s.confidence / 10.0, 1.0))
                _se_trades.append({
                    "symbol": s.symbol,
                    "sector": getattr(s, "sector", "OTHER"),
                    "direction": s.direction.value if hasattr(s.direction, "value") else str(s.direction),
                    "confidence": _se_conf,
                    "quantity": getattr(s, "quantity", 0),
                    "entry_price": s.entry_price,
                    "stop_loss": s.stop_loss,
                    "target": s.target_price,           # TradeSignal uses target_price, not target
                    "original_signal": s,
                })

            final_signals = self.smart_execution.filter_trades(trades=_se_trades)
            
            # Separate accepted and rejected
            accepted_trade_dicts = [t for t in final_signals if "position_size" in t]
            rejected_trade_dicts = [t for t in final_signals if "rejection_reason" in t]
            
            # Extract original signals from accepted trades
            final_approved_signals = [
                t.get("original_signal") for t in accepted_trade_dicts
                if "original_signal" in t and t.get("original_signal") is not None
            ]
            
            # Log summary
            exec_summary = self.smart_execution.get_summary(final_signals)
            log.info(
                "[SmartExecutionEngine] Summary: "
                "Accepted=%d | Rejected=%d | "
                "Total Exposure=$%.0f (%.1f%%) | "
                "Bullish=$%.0f | Bearish=$%.0f",
                exec_summary["accepted_count"],
                exec_summary["rejected_count"],
                exec_summary["total_exposure"],
                exec_summary["exposure_pct"],
                exec_summary["direction_breakdown"]["BUY"],
                exec_summary["direction_breakdown"]["SELL"],
            )
            self.bus.publish(SystemEvent(
                event_type=EventType.PORTFOLIO_UPDATED,
                source_agent="SmartExecutionEngine",
                payload=exec_summary,
            ))
        
        # Use filtered signals for debate & decision
        signals_for_debate = final_approved_signals

        # ── STEP 6: Debate + Decision ──────────────────────────────────
        # GAP-013: run debates concurrently (one thread per signal)
        executed: List[dict] = []
        # DTA-DEBATE-AUTHORITY-004: signals Debate/Decision approved but
        # OrderManager could not place — distinct from genuine rejection.
        execution_failed_syms: Set[str] = set()
        # DTA-CRE-LATE-CAP-001: signals Debate/Decision approved, but the
        # real MAX_POSITIONS cap (ranked by confidence_score across ALL of
        # this cycle's approved signals) had no room left — distinct from
        # both a genuine Debate rejection and an execution failure.
        cap_rejected_syms: Set[str] = set()
        debate_scores: Dict[str, float] = {}
        _approved_decisions: List[tuple] = []  # (signal, decision, votes)

        def _handle_eval_row(sig, row):
            if isinstance(row, tuple) and row and row[0] == "APPROVED":
                _, _sig, _decision, _votes = row
                _approved_decisions.append((_sig, _decision, _votes))
                debate_scores[sig.symbol] = _decision.confidence_score
            # row is None => Debate/Decision rejected; TRADE_REJECTED
            # already published inside _run_debate_and_decide().

        with self.system_monitor.time_layer("DebateAndDecision"):
            if len(signals_for_debate) > 1:
                from concurrent.futures import ThreadPoolExecutor, as_completed as _as_completed
                with ThreadPoolExecutor(max_workers=min(len(signals_for_debate), 4),
                                        thread_name_prefix="debate") as _pool:
                    _futs = {_pool.submit(self._run_debate_and_decide, sig, snapshot): sig
                             for sig in signals_for_debate}
                    for _fut in _as_completed(_futs):
                        _sig = _futs[_fut]
                        try:
                            row = _fut.result()
                            _handle_eval_row(_sig, row)
                        except Exception as _de_exc:
                            log.warning("[DebateAndDecision] parallel debate error: %s", _de_exc)
            else:
                for signal in signals_for_debate:
                    row = self._run_debate_and_decide(signal, snapshot)
                    _handle_eval_row(signal, row)

            # ── DTA-CRE-LATE-CAP-001: real MAX_POSITIONS cap, enforced HERE
            # — after Debate/KDA has scored every candidate — instead of
            # pre-emptively at CapitalRiskEngine before Debate ever saw
            # them. Rank Debate-approved signals by confidence_score
            # (highest conviction first) and only execute up to the real
            # number of currently-available slots.
            if _approved_decisions:
                from config import MAX_POSITIONS as _exec_max_positions
                # DTA-TREND-EXPOSURE-001: fewer new carries in a downtrend (see research_governance/market_context.py)
                from research_governance.market_context import trend_position_cap as _trend_cap
                _exec_max_positions = _trend_cap(_exec_max_positions)
                from config import ENABLE_LATE_POSITION_CAP as _enable_late_cap
                # DTA-SELECTION-ENGINE-001: the engine's intraday positions have their own
                # lane (LANE_MAX_POSITIONS) and do not use up, or wait on, the carry slots.
                from selection_engine import settings as _se_cfg
                _engine_dec = [t for t in _approved_decisions if getattr(t[0], "selection_engine", False)]
                _mom_dec = [t for t in _approved_decisions if getattr(t[0], "positional_sleeve", False)]
                _main_dec = [t for t in _approved_decisions
                             if not getattr(t[0], "selection_engine", False) and not getattr(t[0], "positional_sleeve", False)]
                _open_orders = self.order_manager.get_open_orders()
                _open_engine = sum(1 for o in _open_orders if getattr(o, "strategy", "") == _se_cfg.STRATEGY_NAME)
                from positional_research import momentum_sleeve as _mom_cfg
                _open_mom = sum(1 for o in _open_orders if getattr(o, "strategy", "") == _mom_cfg.STRATEGY_NAME)
                _open_now = len(_open_orders) - _open_engine - _open_mom
                _to_execute, _capped = _rank_and_split_by_position_cap(
                    _main_dec, _open_now, _exec_max_positions, _enable_late_cap,
                )
                _engine_exec, _engine_capped = _rank_and_split_by_position_cap(
                    _engine_dec, _open_engine, _se_cfg.LANE_MAX_POSITIONS, True,
                )
                _mom_exec, _mom_capped = _rank_and_split_by_position_cap(
                    _mom_dec, _open_mom, _mom_cfg.MAX_NAMES, True,
                )
                _to_execute = list(_to_execute) + list(_engine_exec) + list(_mom_exec)
                for _sig, _decision, _votes in _mom_capped:
                    cap_rejected_syms.add(_sig.symbol)
                    log.info("[MomentumLane] %s approved (score=%.2f) but the sleeve is full (%d/%d).",
                             _sig.symbol, _decision.confidence_score, _open_mom, _mom_cfg.MAX_NAMES)
                for _sig, _decision, _votes in _engine_capped:
                    cap_rejected_syms.add(_sig.symbol)
                    log.info("[SelectionLane] %s approved (score=%.2f) but the engine lane is full (%d/%d).",
                             _sig.symbol, _decision.confidence_score, _open_engine, _se_cfg.LANE_MAX_POSITIONS)
                for _sig, _decision, _votes in _capped:
                    # DTA-LATE-CAP-SWAP-BRIDGE-001: give the existing, already-
                    # tested OrderManager swap mechanism a chance to free a
                    # slot for this high-conviction, capped candidate before
                    # rejecting it outright. SHADOW mode (the default until
                    # real evidence confirms a net benefit) always returns
                    # False here -- zero behavior change until promoted.
                    try:
                        from risk_control.late_cap_swap_bridge import (
                            register_late_cap_swap_opportunity as _try_late_cap_swap,
                        )
                        _swapped = _try_late_cap_swap(
                            self.order_manager, _sig, _decision,
                            datetime.now().strftime("%Y-%m-%d"),
                        )
                    except Exception:
                        _swapped = False
                    if _swapped:
                        row = self._execute_decided_signal(_sig, _decision, _votes, snapshot)
                        if isinstance(row, dict):
                            executed.append(row)
                        elif isinstance(row, tuple) and row and row[0] == "EXECUTION_FAILED":
                            execution_failed_syms.add(_sig.symbol)
                        continue

                    cap_rejected_syms.add(_sig.symbol)
                    self._log_unplaced_decision(_sig, "MAX_POSITIONS_CAP_FINAL")
                    log.info(
                        "[LatePositionCap] %s approved by Debate (score=%.2f) but "
                        "capped — %d open + %d max, not enough room this cycle.",
                        _sig.symbol, _decision.confidence_score, _open_now,
                        _exec_max_positions,
                    )
                    try:
                        from analysis.rejection_tracker import get_rejection_tracker as _get_rt_cap
                        _get_rt_cap().ingest_rejection(
                            symbol=_sig.symbol,
                            strategy=str(_sig.strategy_name or "UNKNOWN"),
                            trade_date=datetime.now().strftime("%Y-%m-%d"),
                            decision_score=float(_decision.confidence_score),
                            quality_score=float(_decision.confidence_score),
                            quality_tier="LATE_POSITION_CAP",
                            rejected_reason="MAX_POSITIONS_CAP_FINAL",
                            price_at_rejection=float(getattr(_sig, "entry_price", 0.0) or 0.0),
                            direction=str(getattr(_sig.direction, "value", _sig.direction) or "BUY"),
                            market_regime=(
                                snapshot.regime.value if hasattr(snapshot.regime, "value")
                                else str(snapshot.regime)
                            ),
                            notes=f"price_is_live={getattr(_sig, 'price_is_live', None)}",
                        )
                    except Exception:
                        pass
                    self.bus.publish(DecisionEvent(
                        event_type=EventType.TRADE_REJECTED,
                        source_agent="LatePositionCap",
                        payload={
                            "symbol":    _sig.symbol,
                            "strategy":  _sig.strategy_name or "",
                            "direction": str(getattr(_sig.direction, "value", _sig.direction) or "").upper(),
                            "score":     _decision.confidence_score,
                            "reason":    "MAX_POSITIONS_CAP_FINAL",
                        },
                    ))
                for _sig, _decision, _votes in _to_execute:
                    row = self._execute_decided_signal(_sig, _decision, _votes, snapshot)
                    if isinstance(row, dict):
                        executed.append(row)
                    elif isinstance(row, tuple) and row and row[0] == "EXECUTION_FAILED":
                        execution_failed_syms.add(_sig.symbol)
        # DEBATE_APPROVED = executed (order placed) OR execution_failed
        # (approved but OrderManager produced no order) — NEVER derived
        # from execution success alone.
        approved_symbols: Set[str] = (
            {str(r.get("symbol", "")) for r in executed if r} | execution_failed_syms
        )
        _diag.record_stage("DebateAndDecision", len(signals_for_debate), len(executed),
                           "CONFIDENCE_BELOW_THRESHOLD_6.5")
        # ── DTA-038: Debate stage trace ───────────────────────────────────
        try:
            from audit.dta038_trace import get_trace_manager as _dta038_tm
            _dta038_tm().record_debate_outcome(
                signals_for_debate, executed, approved_symbols, debate_scores,
            )
        except Exception as _dta_exc:
            log.debug("[DTA038] debate_outcome hook error: %s", _dta_exc)
        # ─────────────────────────────────────────────────────────────
        try:
            from audit.dta041_pit_discovery_evidence import get_pit_discovery_evidence_recorder
            _pit_rec = get_pit_discovery_evidence_recorder()
            # DTA-DEBATE-AUTHORITY-004: DEBATE and EXECUTION are now two
            # independently attributable stages, not one conflated stage.
            _pit_rec.record_stage_outcomes(
                signals_for_debate, approved_symbols,
                "DEBATE", "CONFIDENCE_BELOW_THRESHOLD",
            )
            _pit_rec.record_stage_outcomes(
                signals_for_debate,
                {str(row.get("symbol", "")) for row in executed if row},
                "EXECUTION", "EXECUTION_FAILED",
            )
        except Exception:
            pass

        # ── SIGNAL LIFECYCLE FUNNEL SUMMARY ───────────────────────────
        # Counts each signal as it passes through each filter stage.
        # Lets you see exactly where signals are disappearing each cycle.
        _n_generated   = len(signals)
        _n_strategy    = len(enriched_signals)
        _n_risk        = len(approved_signals)
        _n_sim         = len(sim_result.approved_trades)   if hasattr(sim_result, "approved_trades")   else _n_risk
        _n_guardian    = len(guardian_decision.approved_signals) if guardian_decision.approved else 0
        _n_debate      = len(signals_for_debate)
        _n_executed    = len(executed)
        log.info(
            "[SignalLifecycle] generated=%d  strategy_lab=%d  risk_control=%d  "
            "simulation=%d  guardian=%d  debate_input=%d  executed=%d",
            _n_generated, _n_strategy, _n_risk, _n_sim,
            _n_guardian, _n_debate, _n_executed,
        )

        # ── [PipelineAttrition] structured funnel report ──────────────────────
        def _pct(a: int, b: int) -> str:
            return f"{100 * a // b if b else 0}%"
        _prep_attrition = getattr(
            __import__(
                "opportunity_engine.equity_scanner_ai",
                fromlist=["_LAST_PREPARED_STATS"],
            ),
            "_LAST_PREPARED_STATS", {},
        )
        _n_watchlist = _prep_attrition.get("watchlist_count", 0) if isinstance(_prep_attrition, dict) else 0
        _n_prepared  = _prep_attrition.get("prepared_count",  0) if isinstance(_prep_attrition, dict) else 0
        log.info(
            "[PipelineAttrition] "
            "watchlist=%d prepared=%d(-%.0f%%) "
            "signals=%d(-%.0f%%) "
            "strategy_lab=%d(-%.0f%%) "
            "risk_control=%d(-%.0f%%) "
            "simulation=%d(-%.0f%%) "
            "approved=%d(-%.0f%%) "
            "dominant_attrition=%s",
            _n_watchlist,
            _n_prepared,  100 - (100 * _n_prepared  // _n_watchlist  if _n_watchlist  else 100),
            _n_generated, 100 - (100 * _n_generated // _n_prepared   if _n_prepared   else 100),
            _n_strategy,  100 - (100 * _n_strategy  // _n_generated  if _n_generated  else 100),
            _n_risk,      100 - (100 * _n_risk      // _n_strategy   if _n_strategy   else 100),
            _n_sim,       100 - (100 * _n_sim       // _n_risk       if _n_risk       else 100),
            _n_executed,  100 - (100 * _n_executed  // _n_sim        if _n_sim        else 100),
            max(
                [
                    ("prepared_enrichment",  _n_watchlist  - _n_prepared),
                    ("signal_generation",    _n_prepared   - _n_generated),
                    ("strategy_lab",         _n_generated  - _n_strategy),
                    ("risk_control",         _n_strategy   - _n_risk),
                    ("simulation",           _n_risk       - _n_sim),
                    ("debate_execution",     _n_sim        - _n_executed),
                ],
                key=lambda x: x[1],
            )[0],
        )

        # ── Self-Diagnostic: "Why no trade?" synthesis ────────────────────────────
        _diag.set_totals(
            generated=_n_generated,
            executed=_n_executed,
            options_in=getattr(self, '_last_oqg_summary', {}).get('in', 0),
            options_fast_path_passed=getattr(self, '_last_options_placed', 0),
        )
        _diag.generate()
        # ── DTA-038: Cycle end trace ──────────────────────────────────────
        try:
            from audit.dta038_manager import get_dta038_manager as _get_dta038
            _get_dta038().on_cycle_end(
                signals_generated=_n_generated,
                strategy_passed=_n_strategy,
                cre_passed=len(cre_signals),
                risk_passed=_n_risk,
                guardian_passed=_n_guardian,
                debate_input=_n_debate,
                executed=_n_executed,
            )
        except Exception as _dta_exc:
            log.debug("[DTA038] cycle_end hook error: %s", _dta_exc)
        # ─────────────────────────────────────────────────────────────

        # ── Forensic telemetry: execution stage (observational only) ─────────────
        try:
            from control_tower.pipeline_forensic_reporter import get_forensic_reporter as _gfr
            _regime_val_f = (
                getattr(snapshot.regime, "value", str(snapshot.regime))
                if snapshot else "UNKNOWN"
            )
            _carry_cnt = len(self.trade_monitor.get_open_trades()) if hasattr(self.trade_monitor, "get_open_trades") else 0
            _forensic_r = _gfr()
            _forensic_r.record_execution_cycle(
                candidates=_n_generated,
                approved=_n_risk,
                orders=_n_executed,
                regime=_regime_val_f,
                stale_count=_carry_cnt,
            )
            # Emit per-cycle pipeline tags for intraday observability
            from opportunity_engine.equity_scanner_ai import _LAST_PREPARED_STATS as _fps
            _prep_cnt = _fps.get("prepared_count", 0) if isinstance(_fps, dict) else 0
            _inv_cnt  = _fps.get("invalidated_count", 0) if isinstance(_fps, dict) else 0
            _forensic_r.emit_cycle_pipeline_tags(
                cycle_num=getattr(self.system_monitor, "_cycle_id", 0),
                prepared_count=_prep_cnt,
                invalidated_count=_inv_cnt,
                signals=_n_generated,
                approved=_n_risk,
                regime=_regime_val_f,
            )
        except Exception:
            pass

        self.bus.publish(SystemEvent(
            event_type=EventType.CYCLE_COMPLETE,
            source_agent="MasterOrchestrator",
            payload={"signals_processed": len(approved_signals)},
        ))

        # ── CYCLE SUMMARY TABLE ────────────────────────────────────────
        cycle_report = self.system_monitor.finalize_cycle()
        self.system_monitor.print_cycle_table(cycle_report)
        self._last_snapshot = snapshot    # cache for EOD EDE cycle
        # K-003: accumulate today's signals for cross-signal EOD research
        self._todays_signals.extend(signals)
        self._consecutive_cycle_aborts = 0  # GAP-030: reset on success
        # Inform ODM of outcome so it can tune density tier next cycle
        self.odm.record_cycle(signals_generated=len(signals), approved_trades=len(sim_result.approved_trades))
        # ── PER-CYCLE FEED HEALTH SUMMARY ─────────────────────────────
        try:
            from data_feeds import get_feed_manager as _gfm_cycle
            _fm = _gfm_cycle()
            log.info("[FeedHealth] %s", _fm.get_cycle_feed_summary())
            # Market Truth Governor: log warnings, fire Telegram on SYNTHETIC
            _fm.check_truth_governance()
            # Phase 7: persistent CSV audit trail
            _fm.write_cycle_audit()
            _fm.reset_cycle_stats()
            # Periodic token expiry check (warns at <24h and <6h)
            _fm.dhan.check_token_expiry()
        except Exception:
            pass

        # ── CAPTURE LAST CYCLE REPORT (for Telegram /cycle) ───────────
        try:
            from data_feeds.data_feed_manager import FeedTruthLevel as _FTL
            from data_feeds import get_feed_manager as _gfm2
            _fm2          = _gfm2()
            _truth_lvl, _truth_mod = _fm2.get_current_truth_level()
            _opts_lvl, _           = _fm2.get_options_truth_level()
            import config as _cfg
            _schedule = getattr(_cfg, "SCHEDULE", {})
            _now_slot = datetime.now().hour * 100 + datetime.now().minute
            _next_slot = next(
                (t for t in sorted(_schedule.keys()) if t > _now_slot), None
            )
            self._last_cycle_report = {
                "ts":           datetime.now().strftime("%d-%b %H:%M"),
                "regime":       str(getattr(snapshot.regime, "value", snapshot.regime)),
                "vix":          round(float(getattr(snapshot, "vix", 0.0)), 1),
                "truth_level":  str(_truth_lvl),
                "truth_mod":    _truth_mod,
                "opts_truth":   str(_opts_lvl),
                "feed_stats":   _fm2.get_cycle_stats_summary(),   # Phase 9
                "executed":     [
                    {
                        "symbol":    r.get("symbol", "?"),
                        "strategy":  r.get("strategy", "?"),
                        "score":     round(float(r.get("score", 0)), 2),
                        "direction": r.get("direction", "?"),
                        "entry":     round(float(r.get("entry", 0)), 2),
                    }
                    for r in executed
                ],
                "signals_scanned": len(signals),
                "next_slot":    f"{_next_slot // 100:02d}:{_next_slot % 100:02d}" if _next_slot else "—",
            }
        except Exception:
            pass

        if executed:
            self._print_cycle_summary(executed, snapshot)
        else:
            log.info("✔ Cycle complete. No trades executed this cycle.")
            return

        log.info("✔ Cycle complete.")

    # ──────────────────────────────────────────────────────────────────
    # INTERNAL LAYER RUNNERS
    # ──────────────────────────────────────────────────────────────────

    def _abort_if_timed_out(self, layer_name: str) -> bool:
        """
        Checks whether the last layer exceeded the CRITICAL latency threshold.
        If so, finalises the cycle as an error and returns True so the caller
        can `return` immediately (aborting downstream layers).

        Usage::
            with self.system_monitor.time_layer("StrategyLab"):
                enriched_signals = self._run_strategy_lab(...)
            if self._abort_if_timed_out("StrategyLab"): return
        """
        if self.system_monitor.should_abort_cycle():
            log.error("[Orchestrator] Layer '%s' exceeded critical latency — "
                      "aborting this cycle to protect downstream layers.",
                      layer_name)
            self.system_monitor.finalize_cycle(had_error=True)
            return True
        return False

    def _run_market_intelligence(self, premarket_bias=None) -> Optional[MarketSnapshot]:
        log.info("── Layer 2: Market Intelligence ──")
        raw      = self.market_data_ai.fetch()

        # ── Data Integrity Gate ──────────────────────────────────────
        integrity = self.data_integrity.run(raw)
        # Only abort on hard validation errors (corrupt/missing prices).
        # Statistical anomalies (VIX spikes, PCR outliers) are market signals —
        # they must NOT block the pipeline; downstream layers see the anomaly report.
        if not integrity.validation.passed:
            log.error("[DataIntegrity] FAILED — %d error(s). Skipping cycle.",
                      len(integrity.validation.errors))
            self.system_monitor.record_agent_error("DataIntegrityEngine")
            return None
        if integrity.anomaly.is_anomalous:
            log.warning("[DataIntegrity] Anomaly detected (non-blocking) — pipeline continues.")
        raw = integrity.clean_data   # use sanitised data

        # ── LIVE DATA VERIFICATION SNAPSHOT ─────────────────────────────
        _nifty  = raw.get("indices", {}).get("NIFTY 50", {})
        _bnk    = raw.get("indices", {}).get("NIFTY BANK", {})
        _vix    = raw.get("vix", 0.0)
        _src    = raw.get("data_source", "SIM")
        _vix_src= raw.get("vix_source", "SIM")
        _ts     = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _n_chg  = _nifty.get("change_pct", 0.0)
        _b_chg  = _bnk.get("change_pct", 0.0)
        _n_arrow = "+" if _n_chg >= 0 else ""
        _b_arrow = "+" if _b_chg >= 0 else ""
        _width  = 58
        log.info("┌" + "─" * _width + "┐")
        log.info("│  LIVE DATA SNAPSHOT  │  %-28s  [%s] │", _ts, _src)
        log.info("├" + "─" * _width + "┤")
        log.info("│  NIFTY 50    :  %10.2f   (%s%.2f%%)  [%s]%s│",
                 _nifty.get("ltp", 0), _n_arrow, _n_chg,
                 _nifty.get("source", "SIM"),
                 " " * max(0, 6 - len(_nifty.get("source", "SIM"))))
        log.info("│  BANKNIFTY   :  %10.2f   (%s%.2f%%)  [%s]%s│",
                 _bnk.get("ltp", 0),  _b_arrow, _b_chg,
                 _bnk.get("source", "SIM"),
                 " " * max(0, 6 - len(_bnk.get("source", "SIM"))))
        log.info("│  INDIA VIX   :  %10.2f                [%s]%s│",
                 _vix, _vix_src,
                 " " * max(0, 6 - len(_vix_src)))
        log.info("├" + "─" * _width + "┤")
        log.info("│  ► Cross-check vs NSE / Groww / Kite to verify accuracy  │")
        log.info("└" + "─" * _width + "┘")

        regime   = self.market_regime_ai.classify(
            raw,
            global_bias=getattr(premarket_bias, "regime_nudge", "neutral"),
            global_sentiment_score=getattr(premarket_bias, "bias_score", 0.0),
        )
        sectors  = self.sector_rotation_ai.analyse(raw)
        liquidity = self.liquidity_ai.analyse(raw)
        events   = self.event_detection_ai.scan()

        snapshot = MarketSnapshot(
            timestamp     = datetime.now(),
            indices       = raw.get("indices", {}),
            regime        = regime.data.get("regime"),
            volatility    = regime.data.get("volatility"),
            vix           = raw.get("vix", 15.0),
            sector_flows  = sectors.data.get("flows", []),
            sector_leaders= sectors.data.get("leaders", []),
            events_today  = events.data.get("events", []),
            market_breadth= raw.get("breadth", 0.5),
            pcr           = raw.get("pcr", 1.0),
            global_bias   = getattr(premarket_bias, "regime_nudge", None),
            global_sentiment_score = getattr(premarket_bias, "bias_score", 0.0),
        )
        log.info(snapshot.summary())

        # Publish to EDA bus so any subscriber gets the market context
        self.bus.publish(MarketEvent(
            event_type=EventType.MARKET_DATA_READY,
            source_agent="MarketDataAI",
            payload={"vix": snapshot.vix, "regime": snapshot.regime,
                     "breadth": snapshot.market_breadth, "pcr": snapshot.pcr},
        ))
        self.bus.publish(MarketEvent(
            event_type=EventType.MARKET_REGIME_CLASSIFIED,
            source_agent="MarketRegimeAI",
            payload={"regime": snapshot.regime,
                     "volatility": str(snapshot.volatility)},
        ))

        # Cache regime in every agent's memory via the shared memory registry
        self.memory.remember_regime(
            str(snapshot.regime), snapshot.vix)

        return snapshot

    def _run_opportunity_engine(self, snapshot: MarketSnapshot,
                                odm_directive=None) -> List[TradeSignal]:
        import time as _t
        log.info("── Layer 3: Opportunity Engine ──")

        _t0 = _t.monotonic()
        equity_signals  = self.equity_scanner.scan(snapshot, odm_directive=odm_directive)
        _t1 = _t.monotonic()

        # R-001 Phase 2 Part 1: enrich equity signal conviction with institutional DNA
        if self.pig_adapter is not None and equity_signals:
            try:
                from market_learning.pig_integration import pig_enrich_signals
                equity_signals = pig_enrich_signals(
                    equity_signals, self.pig_adapter, snapshot, self.pig_adapter._policy,
                )
            except Exception as _pig_oe:
                log.debug("[PIG] Opportunity enrichment error: %s", _pig_oe)

        options_signals = self.options_opportunity.scan(snapshot)
        _t2 = _t.monotonic()

        arb_signals     = self.arbitrage_ai.scan(snapshot)
        _t3 = _t.monotonic()

        # DTA-SELECTION-ENGINE-001: the selection engine's own signals (5/5 picks, sized by
        # each side's evidence-based allocation state). Replaces the V3 live bridge, whose
        # 85 signals over 17 days produced 0 orders (illiquid names, no capacity lane).
        # Flows through the same downstream pipeline; non-fatal: any failure yields none.
        v3_signals: List[TradeSignal] = []
        try:
            from selection_engine.live import run_selection_live_bridge
            v3_signals = run_selection_live_bridge(snapshot)
            if v3_signals:
                log.info("[SelectionBridge] %d signal(s) added to this cycle.", len(v3_signals))
        except Exception as _v3_exc:
            log.debug("[SelectionBridge] skipped: %s", _v3_exc)
        _t4 = _t.monotonic()

        log.info("[OE-timing] equity=%.0fms  options=%.0fms  arb=%.0fms  v3=%.0fms",
                 (_t1 - _t0) * 1000, (_t2 - _t1) * 1000, (_t3 - _t2) * 1000, (_t4 - _t3) * 1000)

        all_signals     = (equity_signals + options_signals + arb_signals + v3_signals)
        log.info("  Found %d raw opportunities", len(all_signals))

        # Publish one event per signal found
        for sig in all_signals:
            self.bus.publish(OpportunityEvent(
                event_type=EventType.EQUITY_OPPORTUNITY_FOUND,
                source_agent="EquityScannerAI",
                payload={"symbol":     sig.symbol,
                         "direction":  str(sig.direction),
                         "strategy":   sig.strategy_name or "",
                         "confidence": sig.confidence},
            ))

        # Publish SCAN_COMPLETE with totals so Control Tower funnel works
        self.bus.publish(SystemEvent(
            event_type=EventType.SCAN_COMPLETE,
            source_agent="MasterOrchestrator",
            payload={
                "equity":  len(equity_signals),
                "options": len(options_signals),
                "arb":     len(arb_signals),
                "v3":      len(v3_signals),
                "total":   len(all_signals),
            },
        ))

        return all_signals

    def _run_strategy_lab(self, signals: List[TradeSignal],
                          snapshot: MarketSnapshot) -> List[TradeSignal]:
        log.info("── Layer 4: Strategy Lab ──")
        # Compute the passing set = backtest gate ∩ SHM live health
        from strategy_lab.strategy_generator_ai import STRATEGY_PARAMS
        from strategy_lab.backtesting_ai import _BACKTEST_CACHE
        all_strategies = list(STRATEGY_PARAMS.keys())
        bt_passing  = {name for name, r in _BACKTEST_CACHE.items() if r.passes_gate}
        if not bt_passing:
            bt_passing = set(all_strategies)   # fallback before first backtest run
        shm_disabled  = self.strategy_health.get_disabled_strategies()
        perf_disabled = self.perf_tracker.get_disabled_set()
        # Self-learning #24: evidence-gated regime-scoped disables (additive
        # only -- see trade_monitoring/strategy_regime_health_engine.py).
        try:
            from trade_monitoring.strategy_regime_health_engine import get_regime_disabled_strategies
            regime_disabled = get_regime_disabled_strategies(snapshot.regime.value)
        except Exception as _srh_exc:
            log.debug("[SHMRegimeRE] read error (non-critical): %s", _srh_exc)
            regime_disabled = set()
        passing_set   = bt_passing - shm_disabled - perf_disabled - regime_disabled
        if perf_disabled:
            log.info("[StrategyLab] PerfTracker retired %d strategies: %s",
                     len(perf_disabled), ", ".join(sorted(perf_disabled)))
        if regime_disabled:
            log.info("[StrategyLab] Regime-scoped disable (%s): %d strategies: %s",
                     snapshot.regime.value, len(regime_disabled), ", ".join(sorted(regime_disabled)))
        # Print SHM health report if any data exists (else suppressed)
        self.strategy_health.print_health_report()
        self.meta_strategy.print_activation_report(snapshot, passing_set, all_strategies)

        matched = self.strategy_generator.assign_strategy(
            signals, snapshot,
            excluded_strategies=shm_disabled | perf_disabled | regime_disabled,
            shm_ref=self.strategy_health,
        )
        evolved = self.strategy_evolution.apply_evolved_params(matched)
        tested  = self.backtesting_ai.filter_by_backtest(
            evolved, vix=snapshot.vix, regime=snapshot.regime
        )
        log.info("  %d signals after strategy lab", len(tested))

        # ── [StrategyLabReject] forensic audit ────────────────────────────────
        # Emit one structured line per signal that did NOT survive strategy lab
        # so operators can identify the dominant rejection vector.
        from strategy_lab.backtesting_ai import _BACKTEST_CACHE as _BT_CACHE_REF
        from strategy_lab.strategy_generator_ai import (
            STRATEGY_PARAMS as _SP_REF,
            classify_rejection_reason as _classify_sl_reject,
        )
        _tested_syms  = {s.symbol for s in tested}
        _matched_syms = {s.symbol for s in matched}
        _reject_by_reason: dict = {}
        _reject_by_strategy: dict = {}
        _sl_attrition_recs: list = []   # [(signal, rej_reason, bt_score)] for ScanAttrition write
        _cycle_regime = (
            getattr(snapshot.regime, "value", str(snapshot.regime)) if snapshot else "UNKNOWN"
        )
        for _s in signals:
            if _s.symbol in _tested_syms:
                continue  # survived
            _strat    = getattr(_s, "strategy_name", "UNASSIGNED")
            _bt_result = _BT_CACHE_REF.get(_strat)
            _bt_score  = getattr(_bt_result, "composite_score", None) if _bt_result else None
            _passes_gate = getattr(_bt_result, "passes_gate", None) if _bt_result else None
            if _s.symbol not in _matched_syms:
                # Dropped by assign_strategy: bear-market equity long, R:R below
                # strategy min_rr, volatile-regime low-confidence, or MetaController
                # active-set exclusion. classify_rejection_reason() mirrors the exact
                # gate order in strategy_lab/strategy_generator_ai.py::_assign() so
                # the label attributes the gate that actually fired -- observability
                # only, no gate logic touched.
                _rr = getattr(_s, "risk_reward_ratio", 0.0)
                _assigned_strat = getattr(_s, "strategy_name", "UNKNOWN")
                _params = _SP_REF.get(_assigned_strat, {})
                _min_rr = _params.get("min_rr", 0.0)
                _rej_reason = _classify_sl_reject(
                    # signal_type/direction are str-mixin Enums (== compares by
                    # value directly) -- do NOT str() them, Enum.__str__ would
                    # yield "SignalType.EQUITY" instead of "equity".
                    signal_type=getattr(_s, "signal_type", "") or "",
                    direction=getattr(_s, "direction", "") or "",
                    confidence=float(getattr(_s, "confidence", 0.0) or 0.0),
                    strategy_name=_assigned_strat,
                    risk_reward_ratio=_rr,
                    min_rr=_min_rr,
                    cycle_regime=_cycle_regime,
                    disabled_strategies=(shm_disabled | perf_disabled),
                )
            elif _strat in (shm_disabled | perf_disabled):
                _rej_reason = "STRATEGY_DISABLED"
            elif _passes_gate is False:
                _rej_reason = "BACKTEST_GATE_FAIL"
            else:
                _rej_reason = "BACKTEST_SCORE_LOW"
            _regime_match = _cycle_regime
            _qgate = "PASS" if _passes_gate else ("FAIL" if _passes_gate is False else "NO_DATA")
            log.info(
                "[StrategyLabReject] symbol=%s strategy=%s rejection_reason=%s "
                "backtest_score=%s regime_match=%s quality_gate=%s",
                _s.symbol, _strat, _rej_reason,
                f"{_bt_score:.3f}" if _bt_score is not None else "N/A",
                _regime_match, _qgate,
            )
            _reject_by_reason[_rej_reason]    = _reject_by_reason.get(_rej_reason, 0) + 1
            _reject_by_strategy[_strat]       = _reject_by_strategy.get(_strat, 0) + 1
            _sl_attrition_recs.append((_s, _rej_reason, _bt_score))
            # DTA-FORENSIC-AUDIT-001: knowledge_referred signals are routed to
            # a separate KDA-only path, not rejected -- never persist them to
            # rejection_audit.db as a fake StrategyLab rejection (they were
            # never rejected; ingest_rejection() is a rejection ledger, not a
            # routing log). Still logged/counted above for observability.
            if _rej_reason == "KDA_ONLY_ROUTED":
                continue
            # GAP-009: feed StrategyLab rejections to rejection_audit.db so KFE
            # can distinguish strategy-rejected signals from risk-rejected ones.
            try:
                from analysis.rejection_tracker import get_rejection_tracker as _get_rt_sl
                _get_rt_sl().ingest_rejection(
                    symbol=_s.symbol,
                    strategy=str(_strat or "UNKNOWN"),
                    trade_date=datetime.now().strftime("%Y-%m-%d"),
                    decision_score=float(getattr(_s, "confidence", 0.0) or 0.0),
                    quality_score=float(_bt_score or 0.0),
                    quality_tier="STRATEGY_REJECTION",
                    rejected_reason=_rej_reason[:200],
                    price_at_rejection=float(getattr(_s, "entry_price", 0.0) or 0.0),
                    direction=str(getattr(_s, "direction", {}) and
                                  getattr(_s.direction, "value", str(getattr(_s, "direction", "BUY")))
                                  or "BUY"),
                    market_regime=_regime_match,
                    notes=f"price_is_live={getattr(_s, 'price_is_live', None)}",
                )
            except Exception:
                pass
        _strategy_reject_count = len(signals) - len(tested)
        if _strategy_reject_count:
            log.info(
                "[StrategyLabReject] AGGREGATE strategy_reject_count=%d "
                "reject_by_strategy=%s reject_by_reason=%s",
                _strategy_reject_count,
                dict(sorted(_reject_by_strategy.items(), key=lambda x: -x[1])),
                dict(sorted(_reject_by_reason.items(), key=lambda x: -x[1])),
            )
        self._last_sl_reject_summary = dict(_reject_by_reason)  # for TradeDiagnostic

        # ── [ScanAttrition] write StrategyLab rejects to daily staging file ──────
        # Observational only — no pipeline logic changed.
        try:
            from predictive_gap.scan_attrition import append_attrition, make_strategy_lab_reject
            _sa_cycle  = f"intraday_cycle_{getattr(self.system_monitor, '_cycle_id', 0)}"
            _sa_regime = (
                getattr(snapshot.regime, "value", str(snapshot.regime))
                if snapshot else "UNKNOWN"
            )
            _sa_write = [
                make_strategy_lab_reject(
                    symbol=_sa_sig.symbol,
                    cycle=_sa_cycle,
                    regime=_sa_regime,
                    strategy=getattr(_sa_sig, "strategy_name", "UNASSIGNED"),
                    scanner_score=float(getattr(_sa_sig, "confidence", 0.0)),
                    rejection_reason=_sa_rej,
                    backtest_score=_sa_bt,
                )
                for _sa_sig, _sa_rej, _sa_bt in _sl_attrition_recs
            ]
            if _sa_write:
                append_attrition(_sa_write)
        except Exception:
            pass  # attrition write must never affect the trading cycle

        self.bus.publish(SystemEvent(
            event_type=EventType.STRATEGY_LAB_COMPLETE,
            source_agent="StrategyGeneratorAI",
            payload={
                "assigned":   len(matched),
                "after_evo":  len(evolved),
                "after_bt":   len(tested),
            },
        ))
        return tested

    # ── Options-specific constants ──────────────────────────────────────────
    # Minimum confidence to enter an options trade.  Higher than equity
    # (6.0) because options skip the 5-agent debate that normally validates
    # signal quality — we compensate with stricter chain quality gates.
    _OPTIONS_MIN_CONFIDENCE   = 6.5

    # IVR must be ≥ this to sell premium (IC / short spreads)
    _IVR_SELL_MIN             = 20.0

    # IVR must be ≤ this to buy volatility (Straddle / debit spreads)
    _IVR_BUY_MAX              = 55.0

    # DTE window: don't enter outside this range (gamma / theta trade-off).
    # VIX-adaptive: high VIX compresses the window to shorter expiries where
    # the position reaches its profit target faster and carries less event risk.
    _DTE_MIN                  = 10
    _DTE_MAX                  = 60
    # VIX thresholds used to adapt the DTE window at runtime
    _VIX_HIGH_DTE_MAX         = 30    # DTE_MAX when VIX ≥ 25  (high vol — shorter)
    _VIX_LOW_DTE_MIN          = 20    # DTE_MIN when VIX < 15  (low vol — longer)

    # Chain quality score minimum (0.0–1.0, see OptionsFeed.chain_quality_score)
    _CHAIN_QUALITY_MIN        = 0.5

    def _record_options_shadow_decision(
        self,
        signal: TradeSignal,
        snapshot: MarketSnapshot,
        opportunity_id: Optional[str],
        prod_executed: bool,
    ) -> None:
        if not opportunity_id:
            return
        try:
            import json as _json
            from learning_system.options_shadow_scorer import get_options_shadow_scorer
            from knowledge_system.options_feature_extractor import _ivr_band, _dte_band

            meta = _json.loads(signal.notes or "{}")
            regime = str(
                snapshot.regime.value
                if hasattr(snapshot.regime, "value")
                else snapshot.regime
            )
            context_key = (
                f"{regime}|{_ivr_band(float(meta.get('iv_rank', 0.0)))}|"
                f"{_dte_band(int(meta.get('dte', 0) or 0))}"
            )
            get_options_shadow_scorer().record_decision(
                opportunity_id=opportunity_id,
                symbol=signal.symbol,
                strategy_name=signal.strategy_name or "",
                context_key=context_key,
                prod_confidence=float(signal.confidence),
                prod_executed=prod_executed,
            )
        except Exception as exc:
            log.debug("[OptionsShadow] decision recording skipped: %s", exc)

    def _register_options_counterfactual(
        self,
        signal: TradeSignal,
        snapshot: MarketSnapshot,
        rejection_reason: str,
    ) -> None:
        """Persist a no-order candidate for hypothetical options learning."""
        try:
            from knowledge_system.option_research_observer import observe_rejection
            observe_rejection(signal, rejection_reason)
        except Exception:
            log.warning("[OptionResearch] Rejection hook failed", exc_info=True)
        try:
            import json as _json
            meta = _json.loads(signal.notes or "{}")
            opportunity_id = meta.get("opportunity_id")
            if not opportunity_id:
                return
            expiry = meta.get("expiry_date") or meta.get("expiry") or getattr(signal, "expiry", None)
            if isinstance(expiry, str):
                expiry_date = expiry
            elif isinstance(expiry, date):
                expiry_date = expiry.isoformat()
            else:
                expiry_date = ""
            direction = str(
                signal.direction.value
                if hasattr(signal.direction, "value")
                else signal.direction
            )
            regime = str(
                snapshot.regime.value
                if hasattr(snapshot.regime, "value")
                else snapshot.regime
            )
            from knowledge_system.options_counterfactual_engine import (
                get_options_counterfactual_engine,
            )
            get_options_counterfactual_engine().register_rejection(
                opportunity_id=opportunity_id,
                symbol=signal.symbol,
                strategy_name=signal.strategy_name or "",
                direction=direction,
                rejection_reason=rejection_reason,
                expected_pnl=0.0,
                expected_entry_price=float(signal.entry_price or 0.0),
                dte=int(meta.get("dte", 0) or 0),
                spot=float(meta.get("spot", 0.0) or 0.0),
                iv=float(meta.get("atm_iv", meta.get("iv", 0.0)) or 0.0),
                regime=regime,
                confidence=float(signal.confidence),
                iv_rank=float(meta.get("iv_rank", 0.0) or 0.0),
                legs=meta.get("legs", []),
                lots=int(meta.get("lots", 1) or 1),
                lot_size=int(meta.get("lot_size", 1) or 1),
                expiry_date=expiry_date,
                stop_premium=float(signal.stop_loss or 0.0),
                target_premium=float(signal.target_price or 0.0),
                entry_quotes_live=bool(meta.get("is_live", False)),
                entry_quote_source=str(meta.get("data_source", "") or ""),
            )
        except Exception as exc:
            log.debug("[OptionsCounterfactual] registration skipped: %s", exc)

    def _run_options_fast_path(self, signals: List[TradeSignal],
                               snapshot: MarketSnapshot) -> None:
        """
        Proper multi-layer execution path for OPTIONS and SPREAD signals.

        Equity pipeline gates that are bypassed (wrong calibration):
          ✗  RiskManagerAI    — 2.0 R:R threshold doesn't apply to credit spreads
          ✗  MarketSimulation — stability threshold calibrated for equities
          ✗  CorrelationEngine — sector-based; index options are uncorrelated
          ✗  SmartExecution   — equity-specific position filtering
          ✗  MultiAgentDebate — R:R scoring penalises credit strategies
          ✗  DecisionEngine   — 6.8 threshold built for directional equity

        Options-specific gates applied (4 independent layers):
          Layer A: Universal kill-switch  — VIX > 45, trading disabled
          Layer B: Signal quality gate    — live data, confidence, DTE, IVR-strategy fit
          Layer C: OptionsRiskEngine      — capital %, per-trade loss, VIX sell limit, lot sizing
          Layer D: OptionsOrderManager    — execution, position limit, duplicate check
        """
        log.info("── Options Fast-Path: %d signal(s) entering 4-layer validation ──",
                 len(signals))

        # ── Layer 2 (options): ExecutionWindowGuard ───────────────────────
        # Options fast-path bypasses run_full_cycle; guard independently.
        _ofp_now = datetime.now()
        _ofp_win = _ofp_now.replace(hour=9, minute=45, second=0, microsecond=0)
        if _ofp_now < _ofp_win:
            log.info(
                "[ExecWindowGuard] L2 options_fast_path suppressed at %s — "
                "execution window opens 09:45.",
                _ofp_now.strftime("%H:%M:%S"),
            )
            for signal in signals:
                self._register_options_counterfactual(
                    signal, snapshot, "EXECUTION_WINDOW_CLOSED"
                )
            return
        # ── end Layer 2 (options) ─────────────────────────────────────────

        # ── LAYER A: Universal Kill-Switch ─────────────────────────────
        # These thresholds match RiskGuardian's hard-coded limits exactly.
        # Options must never trade when the entire system is halted.
        if not is_trading_enabled():
            log.warning("[OptionsFastPath] ⛔ Kill switch active — all options blocked.")
            for signal in signals:
                self._register_options_counterfactual(
                    signal, snapshot, "GLOBAL_KILL_SWITCH"
                )
            return

        if snapshot.vix > 45.0:
            log.warning(
                "[OptionsFastPath] ⛔ VIX=%.1f > 45 — extreme market stress, "
                "options blocked (all strategies).", snapshot.vix
            )
            for signal in signals:
                self._register_options_counterfactual(
                    signal, snapshot, "VIX_EXTREME_BLOCK"
                )
            return

        # ── LAYER B: Signal Quality Gate ────────────────────────────────
        qualified = self._options_quality_gate(signals, snapshot)
        self._last_oqg_summary = {  # for TradeDiagnostic
            "in": len(signals), "passed": len(qualified),
            "rejected": len(signals) - len(qualified),
        }
        self._last_options_placed = 0  # reset; incremented per placed order below
        if not qualified:
            return

        # ── LAYERS C + D: Risk sizing + Execution ───────────────────────
        _sig_ctx = {
            "regime": (
                snapshot.regime.value
                if hasattr(snapshot.regime, "value")
                else str(snapshot.regime)
            ),
            "vix": snapshot.vix,
        }
        for signal in qualified:
            # Extract opportunity_id from signal notes
            _sig_notes_meta = {}
            try:
                _sig_notes_meta = __import__("json").loads(signal.notes or "{}")
            except Exception:
                pass
            _sig_opp_id = _sig_notes_meta.get("opportunity_id")

            # Layer C: OptionsRiskEngine
            approved = self.options_risk_engine.approve_and_size(
                signal, snapshot,
                open_exposure_rs=self.options_order_manager.get_total_options_exposure_rs(),
            )
            if not approved:
                _risk_rejection_detail = str(
                    getattr(self.options_risk_engine, "last_rejection_detail", "")
                    or "OPTIONS_RISK_ENGINE_REJECTED"
                )
                log.info(
                    "[OptionsFastPath] ❌ [LayerC] Risk engine rejected %s %s.",
                    signal.symbol, signal.strategy_name,
                )
                try:
                    from execution_engine.options_observation_journal import (
                        get_options_observation_journal,
                        OptionsOpportunityObservation,
                    )
                    _j = get_options_observation_journal()
                    _j.record(OptionsOpportunityObservation(
                        obs_id        = _j.make_obs_id(signal.symbol, signal.strategy_name or ""),
                        symbol        = signal.symbol,
                        strategy_name = signal.strategy_name or "",
                        observed_at   = datetime.now().isoformat(),
                        state         = "BLOCKED",
                        opportunity_id = _sig_opp_id,
                        confidence    = signal.confidence,
                        direction     = str(
                            signal.direction.value
                            if hasattr(signal.direction, "value")
                            else signal.direction
                        ),
                        regime        = _sig_ctx.get("regime", ""),
                        vix           = _sig_ctx.get("vix", 0.0),
                        dte           = int(_sig_notes_meta.get("dte", 0) or 0),
                        iv_rank       = float(_sig_notes_meta.get("iv_rank", 0.0) or 0.0),
                        chain_quality = float(_sig_notes_meta.get("chain_quality", 0.0) or 0.0),
                        spot_price    = float(_sig_notes_meta.get("spot", 0.0) or 0.0),
                        atm_iv        = float(_sig_notes_meta.get("atm_iv", 0.0) or 0.0),
                        legs_context  = _sig_notes_meta.get("legs", []),
                        quality_checks_passed = ["C1", "C2", "C3", "C4", "C5", "C6"],
                        risk_approved         = False,
                        risk_rejection_reason = _risk_rejection_detail,
                    ))
                    self._register_options_counterfactual(
                        signal, snapshot, _risk_rejection_detail
                    )
                except Exception:
                    pass
                continue

            # APPROVED: emit APPROVED state before execution
            try:
                from execution_engine.options_observation_journal import (
                    get_options_observation_journal,
                    OptionsOpportunityObservation,
                    OBS_APPROVED,
                )
                _j = get_options_observation_journal()
                _j.record(OptionsOpportunityObservation(
                    obs_id        = _j.make_obs_id(signal.symbol, signal.strategy_name or ""),
                    symbol        = signal.symbol,
                    strategy_name = signal.strategy_name or "",
                    observed_at   = datetime.now().isoformat(),
                    state         = OBS_APPROVED,
                    opportunity_id = _sig_opp_id,
                    confidence    = signal.confidence,
                    direction     = str(signal.direction.value if hasattr(signal.direction, "value") else signal.direction),
                    regime        = _sig_ctx.get("regime", ""),
                    vix           = _sig_ctx.get("vix", 0.0),
                    dte           = int(_sig_notes_meta.get("dte", 0) or 0),
                    iv_rank       = float(_sig_notes_meta.get("iv_rank", 0.0) or 0.0),
                    chain_quality = float(_sig_notes_meta.get("chain_quality", 0.0) or 0.0),
                    spot_price    = float(_sig_notes_meta.get("spot", 0.0) or 0.0),
                    atm_iv        = float(_sig_notes_meta.get("atm_iv", 0.0) or 0.0),
                    legs_context  = _sig_notes_meta.get("legs", []),
                    quality_checks_passed = ["C1", "C2", "C3", "C4", "C5", "C6"],
                    risk_approved = True,
                ))
            except Exception:
                pass

            # Layer D: OptionsOrderManager
            order = self.options_order_manager.execute(signal, _DecisionResult(
                approved=True,
                confidence_score=signal.confidence,
                position_size_modifier=1.0,
                reasoning="options_quality_gate_approved",
            ), signal_context=_sig_ctx)

            if order:
                self._last_options_placed += 1
                self._record_options_shadow_decision(
                    signal, snapshot, _sig_opp_id, prod_executed=True
                )
                log.info(
                    "[OptionsFastPath] ✅ PLACED %s  %s  lots=%d  "
                    "max_loss=₹%.0f  DTE=%d  chain_quality=%.2f",
                    order.order_id, order.strategy, order.lots,
                    order.max_loss_rs, order.dte_at_entry,
                    signal._meta_quality if hasattr(signal, "_meta_quality") else 1.0,
                )

                # Record EXECUTED observation (knowledge loop — Phase 3/4)
                try:
                    from execution_engine.options_observation_journal import (
                        get_options_observation_journal,
                        OptionsOpportunityObservation,
                    )
                    _j = get_options_observation_journal()
                    _j.record(OptionsOpportunityObservation(
                        obs_id        = _j.make_obs_id(signal.symbol, signal.strategy_name or ""),
                        symbol        = signal.symbol,
                        strategy_name = signal.strategy_name or "",
                        observed_at   = datetime.now().isoformat(),
                        state         = "EXECUTED",
                        opportunity_id = _sig_opp_id,
                        confidence    = signal.confidence,
                        direction     = str(
                            signal.direction.value
                            if hasattr(signal.direction, "value")
                            else signal.direction
                        ),
                        regime        = _sig_ctx.get("regime", ""),
                        vix           = _sig_ctx.get("vix", 0.0),
                        quality_checks_passed = ["C1", "C2", "C3", "C4", "C5", "C6"],
                        risk_approved = True,
                        order_id      = order.order_id,
                    ))
                except Exception:
                    pass

                # Register multi-contract shadow tracking (spec §5, §6)
                try:
                    from knowledge_system.options_multi_contract_shadow import (
                        get_options_multi_contract_shadow,
                    )
                    _legs = []
                    try:
                        _legs_raw = __import__("json").loads(signal.notes or "{}").get("legs", [])
                        for _leg in _legs_raw:
                            _legs.append({
                                "strike":  _leg.get("strike", 0),
                                "type":    _leg.get("option_type", "CE"),
                                "premium": _leg.get("premium", 0.0),
                                "delta":   _leg.get("delta", 0.5),
                                "iv":      _leg.get("iv", 0.0),
                            })
                    except Exception:
                        pass
                    if _legs and _sig_opp_id:
                        _first = _legs[0]
                        get_options_multi_contract_shadow().register_opportunity(
                            opportunity_id=_sig_opp_id,
                            executed_strike=_first.get("strike", 0),
                            executed_type=_first.get("type", "CE"),
                            executed_premium=_first.get("premium", 0.0),
                            executed_delta=_first.get("delta", 0.5),
                            candidates=_legs[1:],
                        )
                except Exception:
                    pass
                # the trade has already been placed.  Visibility so the user
                # can make informed decisions about total index exposure.
                _INDEX_SYMBOLS = {"NIFTY", "BANKNIFTY"}
                if signal.symbol in _INDEX_SYMBOLS:
                    try:
                        _eq_open = self.order_manager.get_open_orders()
                        if _eq_open:
                            _eq_syms = [o.symbol for o in _eq_open]
                            log.warning(
                                "[CorrelationWarning] Index options + equity exposure overlap detected. "
                                "Options: %s %s  |  Open equity positions: %s  "
                                "— combined index exposure not independently diversified.",
                                signal.symbol, signal.strategy_name or "",
                                ", ".join(_eq_syms),
                            )
                    except Exception:
                        pass   # visibility only — never block execution

                self.bus.publish(ExecutionEvent(
                    event_type=EventType.ORDER_PLACED,
                    source_agent="OptionsOrderManager",
                    payload={
                        "symbol":      signal.symbol,
                        "order_id":    order.order_id,
                        "entry_price": signal.entry_price,
                        "strategy":    signal.strategy_name or "",
                        "lots":        order.lots,
                        "lot_size":    order.lot_size,
                        "max_loss_rs": order.max_loss_rs,
                        "expiry":      order.expiry_date.isoformat(),
                        "dte":         order.dte_at_entry,
                    },
                ))
            else:
                # Layer D blocked — record BLOCKED observation (knowledge loop — Phase 3/4)
                try:
                    from execution_engine.options_observation_journal import (
                        get_options_observation_journal,
                        OptionsOpportunityObservation,
                    )
                    _j = get_options_observation_journal()
                    _j.record(OptionsOpportunityObservation(
                        obs_id        = _j.make_obs_id(signal.symbol, signal.strategy_name or ""),
                        symbol        = signal.symbol,
                        strategy_name = signal.strategy_name or "",
                        observed_at   = datetime.now().isoformat(),
                        state         = "BLOCKED",
                        opportunity_id = _sig_opp_id,
                        confidence    = signal.confidence,
                        direction     = str(
                            signal.direction.value
                            if hasattr(signal.direction, "value")
                            else signal.direction
                        ),
                        regime        = _sig_ctx.get("regime", ""),
                        vix           = _sig_ctx.get("vix", 0.0),
                        quality_checks_passed = ["C1", "C2", "C3", "C4", "C5", "C6"],
                        risk_approved         = True,
                        risk_rejection_reason = "execution_engine_rejected_layer_d",
                    ))
                except Exception:
                    pass
                self._register_options_counterfactual(
                    signal,
                    snapshot,
                    getattr(
                        self.options_order_manager,
                        "last_rejection_detail",
                        "OPTIONS_LAYER_D_PLACEMENT_FAILED",
                    ) or "OPTIONS_LAYER_D_PLACEMENT_FAILED",
                )

        # Run exit checks each cycle to close positions that hit SL/TP/DTE
        self.options_order_manager.check_exits()

    def _options_quality_gate(
        self,
        signals:  List[TradeSignal],
        snapshot: MarketSnapshot,
    ) -> List[TradeSignal]:
        """
        Options-specific multi-check quality filter.

        Replaces the equity Debate + DecisionEngine for options signals.
        Each check is independent — all must pass.

        Check 1: Live data only — synthetic B-S chain rejected
        Check 2: Minimum confidence threshold (OPTIONS_MIN_CONFIDENCE = 6.5)
        Check 3: Chain quality score ≥ 0.5 (from OptionsFeed.chain_quality_score)
        Check 4: DTE window (VIX-adaptive):
                   VIX ≥ 25 → DTE 10–30 (shorter expiry during high vol)
                   VIX < 15 → DTE 20–60 (longer expiry during low vol)
                   else     → DTE 10–60 (normal window)
        Check 5: IVR–strategy alignment
          • Iron Condor / short spread: IVR ≥ 20 (enough premium to collect)
          • Long Straddle / debit buy:  IVR ≤ 55 (don't overpay for vol)
        Check 6: Correlation de-duplication
          • If two index signals share the same directional bias (both BUY or
            both SELL), only the higher-confidence one is kept.  Neutral
            strategies (Iron Condor / Straddle) are exempt.
        """
        import json as _json
        passed: List[TradeSignal] = []

        # ── Observation helper (knowledge loop — Phase 3/4) ───────────────────
        def _record_qg_obs(sig, state, check=None, reason=None, checks_passed=None):
            """Record one quality gate observation. Never raises."""
            try:
                from execution_engine.options_observation_journal import (
                    get_options_observation_journal,
                    OptionsOpportunityObservation,
                )
                from knowledge_system.options_knowledge_observer import (
                    get_options_knowledge_observer,
                )
                _j  = get_options_observation_journal()
                _ko = get_options_knowledge_observer()
                _obs_meta: dict = {}
                try:
                    _obs_meta = _json.loads(sig.notes or "{}")
                except Exception:
                    pass
                # Extract opportunity_id from signal notes (set at DISCOVERED time)
                _opportunity_id = _obs_meta.get("opportunity_id")
                _ks, _score = _ko.observe_opportunity(sig.symbol, sig.strategy_name or "")
                _obs = OptionsOpportunityObservation(
                    obs_id        = _j.make_obs_id(sig.symbol, sig.strategy_name or ""),
                    symbol        = sig.symbol,
                    strategy_name = sig.strategy_name or "",
                    observed_at   = datetime.now().isoformat(),
                    state         = state,
                    opportunity_id = _opportunity_id,
                    confidence    = sig.confidence,
                    direction     = str(
                        sig.direction.value
                        if hasattr(sig.direction, "value")
                        else sig.direction
                    ),
                    dte           = int(_obs_meta.get("dte", 0)),
                    iv_rank       = float(_obs_meta.get("iv_rank", 0.0)),
                    chain_quality = float(_obs_meta.get("chain_quality", 0.0)),
                    regime        = str(
                        snapshot.regime.value
                        if hasattr(snapshot.regime, "value")
                        else snapshot.regime
                    ),
                    vix               = snapshot.vix,
                    data_source       = _obs_meta.get("data_source", ""),
                    iv_source         = _obs_meta.get("iv_source", ""),
                    spot_price        = float(_obs_meta.get("spot", 0.0) or 0.0),
                    atm_iv            = float(_obs_meta.get("atm_iv", 0.0) or 0.0),
                    legs_context      = _obs_meta.get("legs", []),
                    quality_checks_passed = checks_passed or [],
                    rejection_check       = check,
                    rejection_reason      = reason,
                    knowledge_state       = _ks,
                    knowledge_score       = _score,
                )
                _j.record(_obs)

                # Register counterfactual monitoring for rejected signals
                if state == "REJECTED" and _opportunity_id:
                    self._register_options_counterfactual(
                        sig, snapshot, reason or check or "OPTIONS_QUALITY_GATE_REJECTED"
                    )

                # Shadow scorer: record production decision for quality-gate signals
                if state in ("SHORTLISTED", "REJECTED") and _opportunity_id:
                    try:
                        from learning_system.options_shadow_scorer import (
                            get_options_shadow_scorer,
                        )
                        from knowledge_system.options_feature_extractor import (
                            _ivr_band, _dte_band,
                        )
                        _regime_str = str(
                            snapshot.regime.value
                            if hasattr(snapshot.regime, "value")
                            else snapshot.regime
                        )
                        _ivr  = _ivr_band(float(_obs_meta.get("iv_rank", 0.0)))
                        _dte  = _dte_band(int(_obs_meta.get("dte", 0)))
                        _ctx  = f"{_regime_str}|{_ivr}|{_dte}"
                        get_options_shadow_scorer().record_decision(
                            opportunity_id  = _opportunity_id,
                            symbol          = sig.symbol,
                            strategy_name   = sig.strategy_name or "",
                            context_key     = _ctx,
                            prod_confidence = sig.confidence,
                            prod_executed   = False,
                        )
                    except Exception:
                        pass

            except Exception:
                pass

        # ── Compute VIX-adaptive DTE bounds for this cycle ─────────────
        vix = snapshot.vix
        if vix >= 25.0:
            dte_min = self._DTE_MIN                  # 10
            dte_max = self._VIX_HIGH_DTE_MAX         # 30 — shorter expiry during stress
            _dte_note = f"[VIX={vix:.1f}≥25 → DTE cap={dte_max}]"
        elif vix < 15.0:
            dte_min = self._VIX_LOW_DTE_MIN          # 20 — avoid theta waste on shorts
            dte_max = self._DTE_MAX                  # 60
            _dte_note = f"[VIX={vix:.1f}<15 → DTE floor={dte_min}]"
        else:
            dte_min = self._DTE_MIN                  # 10
            dte_max = self._DTE_MAX                  # 60
            _dte_note = f"[VIX={vix:.1f} normal window]"

        log.debug("[OptionsQuality] DTE window: %d–%d %s", dte_min, dte_max, _dte_note)

        for sig in signals:
            sym = sig.symbol
            strat = sig.strategy_name or ""

            # Parse signal metadata
            meta: dict = {}
            _notes_parse_ok = False
            _notes_raw = sig.notes or ""
            try:
                meta = _json.loads(_notes_raw or "{}")
                _notes_parse_ok = True
            except Exception as _pe:
                # Should not happen after CRE/LiquidityGuard were fixed to use
                # JSON-aware mutations.  Kept as a hard-stop safety net.
                log.info(
                    "[MetadataCorruptionDetected] "
                    "module=master_orchestrator._options_quality_gate  "
                    "symbol=%s  strategy=%s  error=%s  notes_snippet=%r",
                    sym, strat, type(_pe).__name__, _notes_raw[:100],
                )

            is_live      = meta.get("is_live", False)
            chain_qual   = meta.get("chain_quality", 0.0)
            dte          = meta.get("dte", 0)
            iv_rank      = meta.get("iv_rank", 50.0)
            chain_issues = meta.get("chain_issues", [])

            # ── Capability lookup (used by both audit lines below) ─────────────
            _cap_source = "UNKNOWN"
            _cap_live   = False
            try:
                from data_feeds import get_feed_manager as _gfm_qual
                _cap_info   = _gfm_qual().get_options_capability(sym)
                _cap_source = _cap_info.get("source", "UNKNOWN")
                _cap_live   = _cap_info.get("chain_live", False)
            except Exception:
                pass

            # [MetadataIntegrityAudit] — emitted for every signal ──────────────
            log.info(
                "[MetadataIntegrityAudit] symbol=%s  strategy=%s  "
                "notes_parse_ok=%s  metadata_keys=%s  is_live=%s  source=%s",
                sym, strat,
                _notes_parse_ok,
                sorted(meta.keys()),
                is_live,
                _cap_source,
            )

            # [OptionsDecisionTrace] — full pipeline journey ───────────────────
            _iv_source = (
                "DHAN_LIVE" if _cap_source == "DHAN"
                else "BS_SEED" if _cap_source in ("ANGELONE", "NSE")
                else "UNKNOWN"
            )
            log.info(
                "[OptionsDecisionTrace] symbol=%s  strategy=%s  confidence=%.1f  "
                "capability_source=%s  capability_live=%s  "
                "signal_dte=%d  signal_iv_rank=%.0f  "
                "notes_parse_ok=%s  is_live_in_notes=%s",
                sym, strat, sig.confidence,
                _cap_source, _cap_live,
                dte, iv_rank,
                _notes_parse_ok,
                is_live,
            )

            # Check 1: Live data gate
            if not is_live:
                log.info(
                    "[OptionsQualityAudit] symbol=%s  strategy=%s  "
                    "source=%s  chain_live=%s  iv_source=%s  iv_rank=%.0f  "
                    "is_synthetic=%s  rejection_reason=%s  notes_parse_ok=%s",
                    sym, strat,
                    _cap_source, _cap_live,
                    _iv_source, iv_rank,
                    not _cap_live,
                    "notes_json_corrupted" if not _notes_parse_ok else "is_live_false_in_notes",
                    _notes_parse_ok,
                )
                log.info(
                    "[OptionsQuality] ❌ [C1] %s %s — synthetic data, not permitted.",
                    sym, strat,
                )
                _record_qg_obs(
                    sig, "REJECTED", "C1",
                    "notes_json_corrupted" if not _notes_parse_ok else "is_live_false_in_notes",
                )
                continue

            # Check 2: Confidence threshold
            if sig.confidence < self._OPTIONS_MIN_CONFIDENCE:
                log.info(
                    "[OptionsQuality] ❌ [C2] %s %s — confidence %.1f < %.1f.",
                    sym, strat, sig.confidence, self._OPTIONS_MIN_CONFIDENCE,
                )
                _record_qg_obs(
                    sig, "REJECTED", "C2",
                    f"confidence_{sig.confidence:.1f}_lt_{self._OPTIONS_MIN_CONFIDENCE:.1f}",
                )
                continue

            # Check 3: Chain quality score
            if chain_qual < self._CHAIN_QUALITY_MIN:
                log.warning(
                    "[OptionsQuality] ❌ [C3] %s %s — chain_quality=%.2f < %.2f. "
                    "Issues: %s",
                    sym, strat, chain_qual, self._CHAIN_QUALITY_MIN,
                    "; ".join(chain_issues) if chain_issues else "unknown",
                )
                _record_qg_obs(
                    sig, "REJECTED", "C3",
                    f"chain_quality_{chain_qual:.2f}_lt_{self._CHAIN_QUALITY_MIN:.2f}",
                )
                continue

            # Check 4: VIX-adaptive DTE window
            if dte < dte_min:
                log.info(
                    "[OptionsQuality] ❌ [C4] %s %s — DTE=%d < %d %s.",
                    sym, strat, dte, dte_min, _dte_note,
                )
                _record_qg_obs(sig, "REJECTED", "C4", f"dte_{dte}_lt_min_{dte_min}")
                continue
            if dte > dte_max:
                log.info(
                    "[OptionsQuality] ❌ [C4] %s %s — DTE=%d > %d %s.",
                    sym, strat, dte, dte_max, _dte_note,
                )
                _record_qg_obs(sig, "REJECTED", "C4", f"dte_{dte}_gt_max_{dte_max}")
                continue

            # Check 5: IVR–strategy alignment
            is_credit_strat = any(k in strat for k in ["Iron_Condor", "Bear_Put_Spread",
                                                         "Bull_Call_Spread"])
            is_buy_vol_strat = "Straddle" in strat or "Strangle" in strat

            if is_credit_strat and iv_rank < self._IVR_SELL_MIN:
                log.info(
                    "[OptionsQuality] ❌ [C5] %s %s — IVR=%.0f < %.0f, "
                    "insufficient premium to sell.",
                    sym, strat, iv_rank, self._IVR_SELL_MIN,
                )
                _record_qg_obs(
                    sig, "REJECTED", "C5",
                    f"ivr_{iv_rank:.0f}_lt_sell_min_{self._IVR_SELL_MIN:.0f}",
                )
                continue

            if is_buy_vol_strat and iv_rank > self._IVR_BUY_MAX:
                log.info(
                    "[OptionsQuality] ❌ [C5] %s %s — IVR=%.0f > %.0f, "
                    "vol too expensive to buy.",
                    sym, strat, iv_rank, self._IVR_BUY_MAX,
                )
                _record_qg_obs(
                    sig, "REJECTED", "C5",
                    f"ivr_{iv_rank:.0f}_gt_buy_max_{self._IVR_BUY_MAX:.0f}",
                )
                continue

            sig._meta_quality = chain_qual  # attach for logging in fast-path
            passed.append(sig)
            _record_qg_obs(
                sig, "SHORTLISTED",
                checks_passed=["C1", "C2", "C3", "C4", "C5"],
            )
            log.info(
                "[OptionsQuality] ✅ %s %s passed C1–C5  "
                "confidence=%.1f  DTE=%d  IVR=%.0f  chain_quality=%.2f",
                sym, strat, sig.confidence, dte, iv_rank, chain_qual,
            )

        # ── Check 6: Correlation de-duplication ────────────────────────
        # Both NIFTY and BANKNIFTY are driven by the same broad market.
        # Two directional signals in the same direction double the index
        # exposure without adding independent edge.  Keep the higher-confidence
        # one.  Neutral strategies (Iron Condor, Long Straddle) are exempt
        # because they profit from range / vol, not a specific direction.
        _NEUTRAL = {"Iron_Condor_Range", "Long_Straddle"}
        directional = [s for s in passed
                       if (s.strategy_name or "") not in _NEUTRAL]
        neutral     = [s for s in passed
                       if (s.strategy_name or "") in _NEUTRAL]

        # Group directional signals by bias (BUY / SELL)
        from models.trade_signal import SignalDirection as _SD
        buys  = [s for s in directional if s.direction == _SD.BUY]
        sells = [s for s in directional if s.direction == _SD.SELL]

        def _deduplicate(group: List[TradeSignal]) -> List[TradeSignal]:
            """If >1 signal in same direction, keep highest confidence only."""
            if len(group) <= 1:
                return group
            best = max(group, key=lambda s: s.confidence)
            dropped = [s.symbol for s in group if s is not best]
            log.info(
                "[OptionsQuality] [C6] Correlation control: keeping %s %s "
                "(confidence=%.1f); dropping same-direction duplicate(s): %s",
                best.symbol, best.strategy_name, best.confidence, dropped,
            )
            for _d in group:
                if _d is not best:
                    _record_qg_obs(
                        _d, "REJECTED", "C6", "correlation_dedup_lower_confidence",
                        checks_passed=["C1", "C2", "C3", "C4", "C5"],
                    )
            return [best]

        passed = _deduplicate(buys) + _deduplicate(sells) + neutral

        log.info(
            "[OptionsQuality] %d/%d signal(s) passed all 6 checks (C1–C6).",
            len(passed), len(signals),
        )
        return passed



    def _run_risk_control(self, signals: List[TradeSignal],
                          snapshot: MarketSnapshot) -> List[TradeSignal]:
        log.info("── Layer 5: Risk Control ──")
        # NOTE: options/spread signals are removed from `signals` before this
        # function is called (see STEP 4b options fast-path above).
        # This function only handles equity and futures signals.

        # Use heat-split filter so we can hand heat-blocked elite signals to
        # the institutional rotation engine (SmartSwap 2.0).
        checked, heat_blocked = self.risk_manager.filter_with_heat_split(signals)

        sized      = self.portfolio_allocator.size_positions(checked, snapshot)
        stressed   = self.stress_test_ai.validate(sized, snapshot)
        log.info("  %d signals passed risk control", len(stressed))

        # ── [RiskControlDecision] for PortfolioAllocationAI drops ─────────────
        from risk_control.risk_manager_ai import MIN_RR_RATIO as _MIN_RR
        _pa_out_syms = {s.symbol for s in sized}
        for _s in checked:
            if _s.symbol not in _pa_out_syms:
                _req_rr = 0.5 if _s.signal_type in (_SigType.OPTIONS, _SigType.SPREAD) else _MIN_RR
                log.info(
                    "[RiskControlDecision] symbol=%s strategy=%s confidence=%.2f "
                    "conviction=%.2f rr_ratio=%.2f required_rr=%.1f "
                    "heat_before=%.4f heat_after=%.4f "
                    "rejection_reason=POSITION_LIMIT_REJECTION exact=SIZING_DROP_PA",
                    _s.symbol, _s.strategy_name, _s.confidence,
                    _s.confidence / 10.0, _s.risk_reward_ratio, _req_rr,
                    self.risk_manager._current_portfolio_heat,
                    self.risk_manager._current_portfolio_heat,
                )
                # DTA-ATTRIBUTION-TRAIL-001: persist to rejection_audit.db —
                # audit/observability only, does not change sizing/selection.
                try:
                    from analysis.rejection_tracker import get_rejection_tracker as _get_rt_pa
                    _get_rt_pa().ingest_rejection(
                        symbol=_s.symbol, strategy=str(_s.strategy_name or "UNKNOWN"),
                        trade_date=datetime.now().strftime("%Y-%m-%d"),
                        decision_score=float(_s.confidence or 0.0),
                        quality_score=float(_s.confidence / 10.0), quality_tier="RISK_REJECTION",
                        rejected_reason="SIZING_DROP_PA"[:200],
                        price_at_rejection=float(_s.entry_price or 0.0),
                        direction=str(_s.direction.value if hasattr(_s.direction, "value") else _s.direction),
                        market_regime=str(getattr(_s, "scanner_regime_label", "") or "UNKNOWN"),
                    )
                except Exception:
                    pass
        _pa_rej = len(checked) - len(sized)

        # ── [RiskControlDecision] for StressTestAI drops ──────────────────────
        _st_out_syms = {s.symbol for s in stressed}
        for _s in sized:
            if _s.symbol not in _st_out_syms:
                _req_rr = 0.5 if _s.signal_type in (_SigType.OPTIONS, _SigType.SPREAD) else _MIN_RR
                log.info(
                    "[RiskControlDecision] symbol=%s strategy=%s confidence=%.2f "
                    "conviction=%.2f rr_ratio=%.2f required_rr=%.1f "
                    "heat_before=%.4f heat_after=%.4f "
                    "rejection_reason=OTHER_EXACT exact=STRESS_TEST_FAIL",
                    _s.symbol, _s.strategy_name, _s.confidence,
                    _s.confidence / 10.0, _s.risk_reward_ratio, _req_rr,
                    self.risk_manager._current_portfolio_heat,
                    self.risk_manager._current_portfolio_heat,
                )
                # DTA-ATTRIBUTION-TRAIL-001: persist to rejection_audit.db —
                # audit/observability only, does not change simulation gating.
                try:
                    from analysis.rejection_tracker import get_rejection_tracker as _get_rt_st
                    _get_rt_st().ingest_rejection(
                        symbol=_s.symbol, strategy=str(_s.strategy_name or "UNKNOWN"),
                        trade_date=datetime.now().strftime("%Y-%m-%d"),
                        decision_score=float(_s.confidence or 0.0),
                        quality_score=float(_s.confidence / 10.0), quality_tier="RISK_REJECTION",
                        rejected_reason="STRESS_TEST_FAIL"[:200],
                        price_at_rejection=float(_s.entry_price or 0.0),
                        direction=str(_s.direction.value if hasattr(_s.direction, "value") else _s.direction),
                        market_regime=str(getattr(_s, "scanner_regime_label", "") or "UNKNOWN"),
                    )
                except Exception:
                    pass
        _st_rej = len(sized) - len(stressed)

        # ── [RiskControlSummary] ──────────────────────────────────────────────
        _rm_s = getattr(self.risk_manager, "_last_reject_summary", {})
        _rc_full = {
            "rr_rejected":              _rm_s.get("RR_REJECTION", 0),
            "heat_rejected":            _rm_s.get("HEAT_REJECTION", 0),
            "cooldown_rejected":        _rm_s.get("COOLDOWN_REJECTION", 0),
            "governance_rejected":      _rm_s.get("GOVERNANCE_REJECTION", 0),
            "liquidity_rejected":       _rm_s.get("LIQUIDITY_REJECTION", 0),
            "position_limit_rejected":  _rm_s.get("POSITION_LIMIT_REJECTION", 0) + _pa_rej,
            "sector_rejected":          _rm_s.get("SECTOR_LIMIT_REJECTION", 0),
            "correlation_rejected":     _rm_s.get("CORRELATION_REJECTION", 0),
            "stale_rejected":           _rm_s.get("STALE_SIGNAL_REJECTION", 0),
            # DTA-RISKCONTROL-ATTRIBUTION-001: StressTestAI rejections used to
            # be silently merged into other_rejected below, hiding a real gate
            # (STRESS_TEST_FAIL, 18 occurrences/7 trading days per the 7-day
            # audit) behind an opaque "other" bucket. Now its own key, same
            # attribution-fix pattern already applied to StrategyLab.
            "stress_test_rejected":     _st_rej,
            "other_rejected":           _rm_s.get("OTHER_EXACT", 0),
        }
        _rc_total_rej = sum(_rc_full.values())
        _rc_dom_key   = max(_rc_full, key=_rc_full.get) if _rc_total_rej > 0 else "none"
        _rc_signals_in = len(signals)
        log.info(
            "[RiskControlSummary] signals_in=%d signals_out=%d "
            "rr_rejected=%d heat_rejected=%d cooldown_rejected=%d governance_rejected=%d "
            "liquidity_rejected=%d position_limit_rejected=%d sector_rejected=%d "
            "correlation_rejected=%d stale_rejected=%d stress_test_rejected=%d other_rejected=%d "
            "dominant_reason=%s",
            _rc_signals_in, len(stressed),
            _rc_full["rr_rejected"], _rc_full["heat_rejected"],
            _rc_full["cooldown_rejected"], _rc_full["governance_rejected"],
            _rc_full["liquidity_rejected"], _rc_full["position_limit_rejected"],
            _rc_full["sector_rejected"], _rc_full["correlation_rejected"],
            _rc_full["stale_rejected"], _rc_full["stress_test_rejected"], _rc_full["other_rejected"],
            _rc_dom_key,
        )

        # ── [RiskControlVerdict] ─────────────────────────────────────────────
        if _rc_signals_in == 0 or _rc_total_rej == 0:
            _rc_verdict = "RISKCONTROL_HEALTHY"
        elif _rc_dom_key in ("rr_rejected", "heat_rejected"):
            _rc_verdict = "RISKCONTROL_HEALTHY"
        elif _rc_dom_key in (
            "governance_rejected", "other_rejected", "position_limit_rejected",
            "sector_rejected", "stale_rejected", "liquidity_rejected",
            "correlation_rejected", "stress_test_rejected",
        ):
            _rc_verdict = "RISKCONTROL_OVER_RESTRICTIVE"
        else:
            _rc_verdict = "INSUFFICIENT_EVIDENCE"
        log.info(
            "[RiskControlVerdict] verdict=%s dominant_reason=%s "
            "signals_in=%d signals_out=%d total_rejected=%d",
            _rc_verdict, _rc_dom_key, _rc_signals_in, len(stressed), _rc_total_rej,
        )

        # ── Update _last_rc_reject_summary for TradeDiagnostic blocker string ─
        self._last_rc_reject_summary = {
            "rr":   _rc_full["rr_rejected"],
            "heat": _rc_full["heat_rejected"],
            "other": (
                _rc_full["governance_rejected"] + _rc_full["cooldown_rejected"] +
                _rc_full["liquidity_rejected"]  + _rc_full["position_limit_rejected"] +
                _rc_full["sector_rejected"]     + _rc_full["correlation_rejected"] +
                _rc_full["stale_rejected"]      + _rc_full["stress_test_rejected"] +
                _rc_full["other_rejected"]
            ),
        }

        # ── [BorderlineConfidenceAudit] + shadow persistence ─────────────────
        try:
            import json as _json_bl
            from pathlib import Path as _Path_bl
            from datetime import datetime as _dt_bl
            from risk_control.risk_manager_ai import (
                get_last_cycle_borderline_rejections as _get_bl,
            )
            _bl_list = _get_bl()
            _bl_regime = str(getattr(snapshot, "regime", "UNKNOWN"))
            for _bl in _bl_list:
                log.info(
                    "[BorderlineConfidenceAudit] symbol=%s strategy=%s "
                    "confidence=%.2f conviction=%.2f rr_ratio=%.2f "
                    "sector=%s regime=%s "
                    "would_pass_simulation=%s would_pass_debate=%s",
                    _bl["symbol"], _bl["strategy"],
                    _bl["confidence"], _bl["conviction"], _bl["rr_ratio"],
                    _bl.get("sector", "UNKNOWN"), _bl_regime,
                    _bl["would_pass_simulation"], _bl["would_pass_debate"],
                )
            # Persist to shadow tracking file for [BorderlineOutcome] EOD
            if _bl_list:
                _bl_path = _Path_bl("/app/data") if _Path_bl("/app/data").exists() \
                    else _Path_bl(__file__).resolve().parents[1] / "data"
                _bl_file = _bl_path / "borderline_rejections.json"
                _existing: list = []
                if _bl_file.exists():
                    try:
                        _existing = _json_bl.loads(_bl_file.read_text(encoding="utf-8"))
                    except Exception:
                        _existing = []
                _today_str = _dt_bl.now().strftime("%Y-%m-%d")
                for _bl in _bl_list:
                    # Deduplicate: same symbol + same rejection date
                    _key = (_bl["symbol"], _today_str, _bl["strategy"])
                    if not any(
                        e.get("symbol") == _key[0]
                        and e.get("rejection_date") == _key[1]
                        and e.get("strategy") == _key[2]
                        for e in _existing
                    ):
                        _existing.append({
                            "symbol":        _bl["symbol"],
                            "strategy":      _bl["strategy"],
                            "confidence":    _bl["confidence"],
                            "rr_ratio":      _bl["rr_ratio"],
                            "entry_price":   _bl["entry_price"],
                            "stop_loss":     _bl["stop_loss"],
                            "direction":     _bl["direction"],
                            "rejection_date": _today_str,
                            "regime":        _bl_regime,
                            "sector":        _bl.get("sector", "UNKNOWN"),
                            "would_pass_simulation": _bl["would_pass_simulation"],
                            "would_pass_debate":     _bl["would_pass_debate"],
                            "day1_price":    None,
                            "day3_price":    None,
                            "day5_price":    None,
                        })
                _bl_file.write_text(
                    _json_bl.dumps(_existing, indent=2), encoding="utf-8"
                )
        except Exception as _bl_exc:
            log.debug("[BorderlineConfidenceAudit] block skipped: %s", _bl_exc)

        rejected_count = len(signals) - len(stressed)
        if rejected_count:
            self.bus.publish(RiskEvent(
                event_type=EventType.RISK_CHECK_FAILED,
                source_agent="RiskManagerAI",
                payload={
                    "rejected": rejected_count,
                    "rejection_summary": {
                        "rr":   _rc_full.get("rr_rejected", 0),
                        "heat": _rc_full.get("heat_rejected", 0),
                        "other": (
                            _rc_full.get("governance_rejected", 0)
                            + _rc_full.get("cooldown_rejected", 0)
                            + _rc_full.get("liquidity_rejected", 0)
                            + _rc_full.get("position_limit_rejected", 0)
                            + _rc_full.get("sector_rejected", 0)
                            + _rc_full.get("correlation_rejected", 0)
                            + _rc_full.get("stale_rejected", 0)
                            + _rc_full.get("stress_test_rejected", 0)
                            + _rc_full.get("other_rejected", 0)
                        ),
                        # DTA-REJECTION-ATTRIBUTION-001: named breakdown of the
                        # "other" bucket above — audit/reporting only, does not
                        # change any risk decision or threshold. Lets future
                        # audits identify the exact rejection rule instead of
                        # an opaque "other" count.
                        "other_breakdown": {
                            "governance":     _rc_full.get("governance_rejected", 0),
                            "cooldown":       _rc_full.get("cooldown_rejected", 0),
                            "liquidity":      _rc_full.get("liquidity_rejected", 0),
                            "position_limit": _rc_full.get("position_limit_rejected", 0),
                            "sector":         _rc_full.get("sector_rejected", 0),
                            "correlation":    _rc_full.get("correlation_rejected", 0),
                            "stale":          _rc_full.get("stale_rejected", 0),
                            # DTA-RISKCONTROL-ATTRIBUTION-001: previously hidden
                            # inside other_rejected -- now separately visible.
                            "stress_test":    _rc_full.get("stress_test_rejected", 0),
                            "other_rejected": _rc_full.get("other_rejected", 0),
                        },
                        "total_in":   len(signals),
                        "total_out":  len(stressed),
                    },
                },
            ))
        if stressed:
            self.bus.publish(RiskEvent(
                event_type=EventType.RISK_CHECK_PASSED,
                source_agent="RiskManagerAI",
                payload={"approved": len(stressed)},
            ))

        # ── SmartSwap 2.0: Institutional Rotation Engine ──────────────
        # Only heat-blocked signals that are independently valid enter here.
        # This is an upgrade path, never a rescue mechanism.
        if heat_blocked:
            log.info(
                "[RotationEngine] %d heat-blocked candidate(s) entering rotation eval.",
                len(heat_blocked),
            )
            portfolio = self.order_manager.get_portfolio()
            self._institutional_rotation_engine(heat_blocked, snapshot, portfolio)

        return stressed

    # ─────────────────────────────────────────────────────────────────────────
    # INSTITUTIONAL ROTATION ENGINE — SmartSwap 2.0
    # Portfolio-level upgrade path.  Only elite signals blocked by heat enter.
    # Never a rescue mechanism — only an upgrade mechanism.
    # ─────────────────────────────────────────────────────────────────────────

    def _institutional_rotation_engine(
        self,
        heat_blocked: List[TradeSignal],
        snapshot: "MarketSnapshot",
        portfolio: "Portfolio",
    ) -> None:
        """
        Institutional SmartSwap 2.0.

        Called with signals that passed all risk checks EXCEPT portfolio heat.
        Each candidate is evaluated through 7 strict institutional gates.
        If all gates pass, the single weakest position is closed and the
        incoming elite trade is opened.  Max 1 rotation per calendar day.

        Gate summary
        ─────────────
        1. Incoming score ≥ 8.0  (elite only — enforced upstream by heat-split,
           but double-checked here for defensive correctness)
        2. A weak existing position exists (R ≤ 0.25 OR stale > 3 days)
        3. Score edge: new_score ≥ weakest_score + 1.0
        4. No same-thesis duplication (same symbol OR same strategy_name)
        5. Daily rotation cap: max 1 forced rotation per calendar day
        6. No late-day rotations after 13:30 IST
        7. Forced-close loss cap: do not rotate if position is down > -0.50 R
        """
        today = datetime.now().date()

        for sig in heat_blocked:
            sig.notes += " [reason=HEAT_BLOCK_ROTATION_CANDIDATE]"
            log.info(
                "[RotationEval] %s %s score=%.2f reason=HEAT_BLOCK_ROTATION_CANDIDATE",
                sig.symbol, sig.direction, sig.confidence,
            )

            # ── Gate 1: Elite incoming signal ─────────────────────────────────
            if sig.confidence < 8.0:
                log.info(
                    "[RotationReject] %s score=%.2f < 8.0 — not elite",
                    sig.symbol, sig.confidence,
                )
                continue

            # ── Gate 5: Daily rotation cap ────────────────────────────────────
            last_date = getattr(self, "_last_rotation_date", None)
            if last_date == today:
                log.info(
                    "[RotationReject] %s — daily rotation cap reached (1/day). "
                    "Next eligible: tomorrow.",
                    sig.symbol,
                )
                continue

            # ── Gate 6: No late-day rotations ─────────────────────────────────
            now = datetime.now()
            cutoff = now.replace(hour=13, minute=30, second=0, microsecond=0)
            if now >= cutoff:
                log.info(
                    "[RotationReject] %s — after 13:30 IST cutoff (%s). "
                    "Too late to rotate safely.",
                    sig.symbol, now.strftime("%H:%M"),
                )
                continue

            # ── Gate 2: Find weakest eligible existing position ───────────────
            # Deterministic: rank by (r_multiple ASC, days_open DESC).
            weakest: Optional["Position"] = None
            weakest_r: float = float("inf")
            weakest_days: int = 0

            for pos in portfolio.positions.values():
                r = pos.r_multiple
                days_open = (now - pos.entry_time).days

                # Eligible for replacement: weak R or stale
                if r <= 0.25 or days_open > 3:
                    # Choose the weakest (lowest R); break ties by oldest
                    if (weakest is None
                            or r < weakest_r
                            or (r == weakest_r and days_open > weakest_days)):
                        weakest = pos
                        weakest_r = r
                        weakest_days = days_open

            if weakest is None:
                log.info(
                    "[RotationReject] %s — no weak/stale position eligible for rotation "
                    "(all positions healthy R > 0.25 and age ≤ 3 days).",
                    sig.symbol,
                )
                continue

            log.info(
                "[RotationEval] Weakest position: %s R=%.2f days=%d",
                weakest.symbol, weakest_r, weakest_days,
            )

            # ── Gate 3: Score edge — new must outperform by ≥ 1.0 ────────────
            weakest_confidence = getattr(weakest, "confidence", 0.0)
            score_edge = sig.confidence - weakest_confidence
            if score_edge < 1.0:
                log.info(
                    "[RotationReject] %s score_edge=%.2f < 1.0 "
                    "(new=%.1f old=%.1f). Not enough improvement.",
                    sig.symbol, score_edge, sig.confidence, weakest_confidence,
                )
                continue

            # ── Gate 4: No same-thesis duplication ───────────────────────────
            if (sig.symbol == weakest.symbol
                    or sig.strategy_name == weakest.strategy_name):
                log.info(
                    "[RotationReject] %s — same thesis as target position %s "
                    "(symbol=%s strategy=%s). Rotation would not diversify.",
                    sig.symbol, weakest.symbol,
                    sig.symbol == weakest.symbol,
                    sig.strategy_name == weakest.strategy_name,
                )
                continue

            # ── Gate 7: Forced-close loss cap (-0.50 R) ───────────────────────
            if weakest_r < -0.50:
                log.info(
                    "[RotationReject] %s — target position %s is down %.2f R "
                    "(limit -0.50 R). Closing a deep loser is a stop-loss, "
                    "not a rotation. Use normal SL management.",
                    sig.symbol, weakest.symbol, weakest_r,
                )
                continue

            # ── ALL GATES PASSED ──────────────────────────────────────────────
            log.warning(
                "[RotationApproved] ROTATION APPROVED: close %s (R=%.2f, %dd) "
                "→ open %s (score=%.1f, edge=+%.1f). Executing.",
                weakest.symbol, weakest_r, weakest_days,
                sig.symbol, sig.confidence, score_edge,
            )

            # ── Resolve OrderRecord + exit price for the weakest position ─────
            # portfolio.positions is keyed by symbol; close_position requires
            # the UUID order_id from the matching OrderRecord.
            _rot_records = self.order_manager.get_open_orders()
            _rot_rec     = next(
                (r for r in _rot_records
                 if r.symbol == weakest.symbol and r.status == "open"),
                None,
            )
            if _rot_rec is None:
                log.warning(
                    "[RotationReject] %s — no open OrderRecord found for weakest "
                    "position %s. Skipping rotation.",
                    sig.symbol, weakest.symbol,
                )
                continue
            # Prefer live LTP; fall back to entry price if no live feed.
            _rot_exit_px = (
                weakest.ltp
                if weakest.has_live_ltp and weakest.ltp > 0
                else _rot_rec.entry_price
            )

            # Close the weakest position via order manager
            try:
                self.order_manager.close_position(
                    _rot_rec.order_id,
                    _rot_exit_px,
                    reason=f"SMARTSWAP_ROTATION: replaced by {sig.symbol}",
                )
                log.info(
                    "[InstitutionalRotation] closed_symbol=%s closed_oid=%s "
                    "exit_price=%.2f incoming_symbol=%s incoming_score=%.2f "
                    "replaced_score=%.2f",
                    weakest.symbol, _rot_rec.order_id, _rot_exit_px,
                    sig.symbol, sig.confidence, weakest_confidence,
                )
            except Exception as exc:
                log.error(
                    "[RotationError] Failed to close %s for rotation: %s",
                    weakest.symbol, exc,
                )
                continue

            # Mark daily cap consumed — only 1 rotation per day
            self._last_rotation_date = today

            # Route the incoming signal through the full debate + decision path.
            # DTA-CRE-LATE-CAP-001: _run_debate_and_decide() is now
            # evaluation-only; a rotation is a deliberate 1-for-1 capital
            # swap (already vacated the slot just above), so it must still
            # execute immediately here, bypassing the cycle-wide late
            # position cap (that cap only governs NEW slots, not a
            # like-for-like replacement of a just-closed one).
            try:
                _rot_row = self._run_debate_and_decide(sig, snapshot)
                if isinstance(_rot_row, tuple) and _rot_row and _rot_row[0] == "APPROVED":
                    _, _rot_sig, _rot_decision, _rot_votes = _rot_row
                    self._execute_decided_signal(_rot_sig, _rot_decision, _rot_votes, snapshot)
            except Exception as exc:
                log.error(
                    "[RotationError] Failed to open %s after rotation close: %s",
                    sig.symbol, exc,
                )

            # Process at most one rotation per cycle regardless of candidate count
            break

    def _run_debate_and_decide(self, signal: TradeSignal,
                                snapshot: MarketSnapshot) -> tuple | None:
        """Run debate + decision for one signal (EVALUATION ONLY — does not
        execute). Returns ("APPROVED", signal, decision, votes) if
        Debate/KDA approved the trade (TRADE_APPROVED already published);
        None if rejected (TRADE_REJECTED already published).

        DTA-CRE-LATE-CAP-001: execution used to happen inline here, in
        arrival order, with no regard for how many OTHER signals this same
        cycle also got approved. It is now deferred to
        _execute_decided_signal(), called from run_full_cycle() after ALL
        of this cycle's candidates have been evaluated — so the real
        MAX_POSITIONS cap can rank every approved signal by its final
        confidence_score and execute the best ones first, instead of
        whichever happened to finish its debate thread first."""
        log.info("── Layer 6–7: Debate & Decision for %s ──", signal.symbol)
        votes    = self.debate_system.run(signal, snapshot)

        # R-001 Phase 2 Part 2: inject institutional DNA vote when PIG is available
        _pig_pi = None
        if self.pig_adapter is not None:
            try:
                from market_learning.pig_integration import pig_build_vote
                _pig_pi = self.pig_adapter.query(signal.symbol, signal, snapshot)
                if _pig_pi is not None:
                    _pig_vote = pig_build_vote(_pig_pi, self.pig_adapter._policy)
                    if _pig_vote is not None:
                        votes = list(votes) + [_pig_vote]
                        # Part 3 explainability: structured log with all 7 required fields
                        log.info(
                            "[PIGExplainability] symbol=%s raw_pmci=%.3f ca_pmci=%.3f "
                            "cds=%.3f inst_confidence=%.3f evidence=%d "
                            "dna_match=%.3f ctx_match=%.3f vote_score=%.2f",
                            signal.symbol,
                            float(getattr(_pig_pi, "raw_pmci", 0.0)),
                            float(getattr(_pig_pi, "ca_pmci", 0.0)),
                            float(getattr(_pig_pi, "cds_score", 0.0)),
                            float(getattr(_pig_pi, "institutional_confidence", 0.0)),
                            int(getattr(_pig_pi, "evidence_count", 0)),
                            float(getattr(_pig_pi, "winner_dna_match", 0.0)),
                            float(getattr(_pig_pi, "context_score", 0.0)),
                            _pig_vote.score,
                        )
            except Exception as _pig_de:
                log.debug("[PIG] Decision vote error for %s: %s", signal.symbol, _pig_de)

        decision = self.decision_engine.decide(signal, votes, snapshot)

        # Post-roadmap Priority 3: ACQUISITION for debate-weight self-tuning.
        # Records this debate's per-agent votes for later outcome resolution
        # (debate_system/debate_vote_tracker.py). Purely additive/observational
        # -- never affects this or any decision. Non-fatal.
        try:
            from debate_system.debate_vote_tracker import record_debate_votes
            record_debate_votes(signal, votes, decision)
        except Exception as _dvt_exc:
            log.debug("[DebateVoteTracker] record error (non-critical): %s", _dvt_exc)

        # ── Market Truth Governance ─────────────────────────────────────────
        # EQUITY truth controls hard suppression/cap (equity LTPs are the source
        # of truth for P&L).  OPTIONS truth applies a modest size penalty only —
        # it must never cause a hard block on equity trades.
        try:
            from data_feeds import get_feed_manager as _gfm_dd
            from data_feeds.data_feed_manager import FeedTruthLevel, OptionsTruthLevel
            _fm_gov      = _gfm_dd()
            _equity_lvl, _ = _fm_gov.get_current_truth_level()
            _opts_lvl, _   = _fm_gov.get_options_truth_level()

            # ── EQUITY TRUTH: hard rules ─────────────────────────────────────
            if decision.approved and _equity_lvl == FeedTruthLevel.SYNTHETIC:
                log.warning(
                    "[MarketTruthGovernor] EQUITY_SYNTHETIC — "
                    "SUPPRESSING new trade approval for %s", signal.symbol,
                )
                decision.approved               = False
                decision.trade_type             = "REJECT"
                decision.position_size_modifier = 0.0
                decision.reasoning += (
                    " | [GOVERNANCE] BLOCKED: 100% synthetic equity data — no live truth"
                )

            elif decision.approved and decision.trade_type == "FULL" and _equity_lvl == FeedTruthLevel.CRITICAL:
                log.warning(
                    "[MarketTruthGovernor] EQUITY_CRITICAL — "
                    "downgrading %s FULL→PARTIAL, size capped 50%%", signal.symbol,
                )
                decision.trade_type             = "PARTIAL"
                decision.position_size_modifier = min(decision.position_size_modifier, 0.5)
                decision.reasoning += (
                    " | [GOVERNANCE] Size capped 50%: CRITICAL equity feed (>60% sim)"
                )

            # ── OPTIONS TRUTH: soft penalty only — never a hard block ────────
            if decision.approved and _opts_lvl == OptionsTruthLevel.SYNTHETIC:
                _size_cap = 0.60
                decision.position_size_modifier = min(decision.position_size_modifier, _size_cap)
                if decision.trade_type == "FULL":
                    decision.trade_type = "PARTIAL"
                log.info(
                    "[OptionsGovernance] equity_truth=%s options_truth=SYNTHETIC "
                    "action=PARTIAL_DOWNGRADE size_cap=60%% symbol=%s",
                    _equity_lvl, signal.symbol,
                )
                decision.reasoning += (
                    f" | [GOVERNANCE] Options synthetic (equity={_equity_lvl}): size capped 60%%"
                )

            elif decision.approved and _opts_lvl == OptionsTruthLevel.DEGRADED_CACHE:
                _size_cap = 0.80
                decision.position_size_modifier = min(decision.position_size_modifier, _size_cap)
                log.info(
                    "[OptionsGovernance] equity_truth=%s options_truth=DEGRADED_CACHE "
                    "size_cap=80%% symbol=%s",
                    _equity_lvl, signal.symbol,
                )
                decision.reasoning += (
                    " | [GOVERNANCE] Options cache-degraded: size capped 80%%"
                )

        except Exception:
            pass

        if decision.approved:
            log.info("  ✅ %s", decision.summary())
            self.bus.publish(DecisionEvent(
                event_type=EventType.TRADE_APPROVED,
                source_agent="DecisionEngine",
                payload={
                    "symbol":    signal.symbol,
                    "strategy":  signal.strategy_name or "",
                    "direction": str(getattr(signal.direction, "value", signal.direction) or "").upper(),
                    "score":     decision.confidence_score,
                    "modifier":  decision.position_size_modifier,
                    "votes":     {v.agent_name: v.score for v in votes},
                },
            ))
            return ("APPROVED", signal, decision, votes)
        else:
            log.info("  ❌ %s", decision.summary())
            self.bus.publish(DecisionEvent(
                event_type=EventType.TRADE_REJECTED,
                source_agent="DecisionEngine",
                payload={
                    "symbol":    signal.symbol,
                    "strategy":  signal.strategy_name or "",
                    "direction": str(getattr(signal.direction, "value", signal.direction) or "").upper(),
                    "score":     decision.confidence_score,
                    "reason":    decision.summary(),
                    "votes":     {v.agent_name: v.score for v in votes},
                },
            ))
            # DTA-FORENSIC-AUDIT-001: Debate/KDA final rejections previously had
            # zero symbol-level record in rejection_audit.db (only CRE/
            # StrategyLab/RiskControl/RiskGuardian persisted there) -- closing
            # that forensic gap. Audit/observability only, never affects the
            # decision itself (already made above).
            try:
                from analysis.rejection_tracker import get_rejection_tracker as _get_rt_deb
                _get_rt_deb().ingest_rejection(
                    symbol=signal.symbol,
                    strategy=str(signal.strategy_name or "UNKNOWN"),
                    trade_date=datetime.now().strftime("%Y-%m-%d"),
                    decision_score=float(decision.confidence_score or 0.0),
                    quality_score=float(decision.confidence_score or 0.0),
                    quality_tier="DEBATE_REJECTION",
                    rejected_reason="CONFIDENCE_BELOW_THRESHOLD"[:200],
                    price_at_rejection=float(getattr(signal, "entry_price", 0.0) or 0.0),
                    direction=str(getattr(signal.direction, "value", signal.direction) or "BUY"),
                    market_regime=(
                        snapshot.regime.value if hasattr(snapshot.regime, "value")
                        else str(snapshot.regime)
                    ),
                    notes=f"price_is_live={getattr(signal, 'price_is_live', None)}",
                )
            except Exception:
                pass
        return None

    def _execute_decided_signal(self, signal: TradeSignal, decision, votes,
                                 snapshot: MarketSnapshot) -> dict | tuple:
        """Place the order for an already-Debate/KDA-approved (signal,
        decision) pair. Returns a summary dict on success,
        ("EXECUTION_FAILED", score) if OrderManager could not place the
        order. Extracted from the former _run_debate_and_decide() body
        (DTA-CRE-LATE-CAP-001) so run_full_cycle() can defer execution
        until after the real MAX_POSITIONS cap has ranked all of this
        cycle's approved signals — this method's own logic is otherwise
        byte-identical to what used to run inline."""
        # ── Equity / Futures path (original logic) ─────────────────
        # DTA-EVENT-DAY-RULE-001: shadow-only observation, never blocks.
        try:
            from research_governance.event_day_rule import shadow_check_new_entry
            shadow_check_new_entry(signal)
        except Exception:
            pass
        # NOTE: OPTIONS/SPREAD signals are handled in _run_options_fast_path()
        # BEFORE the debate loop.  They will never appear here.
        order = self.order_manager.execute(
            signal,
            decision,
            signal_context={
                "regime":     (
                    snapshot.regime.value
                    if hasattr(snapshot.regime, "value")
                    else str(snapshot.regime)
                ),
                "vix":        snapshot.vix,
                # DTA-AET-FIX-001: gate on trading_allowed (scanner's own
                # behavior verdict), not the raw any_distortion flag --
                # see the matching fix + rationale at check_and_expire_stale_limits()
                # call site above (same function, ~line 855).
                "distortion": not bool(
                    getattr(
                        getattr(self.global_intelligence.last_distortion,
                                "behavior_overrides", None),
                        "trading_allowed", True,
                    )
                ),
                # DTA-AET-DIAG-001: carry the specific distortion flags so
                # AET's deferral log can state the real trigger instead of
                # always attributing it to VIX.
                "distortion_flags": list(
                    getattr(self.global_intelligence.last_distortion,
                            "active_flags", None) or []
                ),
            },
        )
        if order:
            # ── Update portfolio heat (Portfolio Guard wiring) ────────────────
            # Every live open position uses MAX_RISK_PER_TRADE_PCT of
            # total capital.  Heat = open_positions * RISK_PER_TRADE.
            try:
                from config import MAX_RISK_PER_TRADE_PCT as _rpt
                _open_count = len(self.order_manager.get_open_orders())
                self.risk_manager.update_portfolio_heat(_open_count * _rpt)
            except Exception:
                pass
            self.trade_monitor.register(order)
            self.bus.publish(ExecutionEvent(
                event_type=EventType.ORDER_PLACED,
                source_agent="OrderManager",
                payload={
                    "symbol":       signal.symbol,
                    "order_id":     getattr(order, "order_id", "sim"),
                    "entry_price":  signal.entry_price,
                    "stop_loss":    signal.stop_loss,
                    "target_price": signal.target_price,
                    "strategy":     signal.strategy_name or "",
                    "direction":    (signal.direction.value
                                     if hasattr(signal.direction, "value")
                                     else str(signal.direction)),
                    "quantity":     getattr(order, "quantity",
                                            getattr(signal, "quantity", 0)),
                    "confidence":   getattr(signal, "confidence", 0.0),
                    "rr":           getattr(signal, "risk_reward_ratio", 0.0),
                },
            ))
            # Notify — Telegram + DB log
            # order_manager already sent the correct notification:
            #   paper LIMIT → limit_order_placed() (pending fill)
            #   live        → trade_opened() (submitted to broker)
            # Do NOT fire a second trade_opened() here to avoid duplicates.
            if False and self.notifier:  # disabled — notification handled by order_manager
                direction = getattr(signal, "direction", "")
                self.notifier.trade_opened(
                    signal.symbol,
                    direction.value if hasattr(direction, "value") else str(direction),
                    signal.entry_price, signal.stop_loss, signal.target_price,
                    signal.strategy_name or "", "paper",
                )
            if self.db:
                self.db.log_event("orchestrator", "TRADE_OPENED",
                                  f"symbol={signal.symbol} strategy={signal.strategy_name}")
            return {
                "symbol":   signal.symbol,
                "ltp":      signal.entry_price,   # LTP at time of scan
                "entry":    signal.entry_price,
                "sl":       signal.stop_loss,
                "target":   signal.target_price,
                "strategy": signal.strategy_name,
                "score":    decision.confidence_score,
                "modifier": decision.position_size_modifier,
                "qty":      getattr(order, "quantity", 0),
            }
        # DTA-DEBATE-AUTHORITY-004: Debate/Decision approved this signal,
        # but OrderManager produced no order (freshness/window/broker-
        # mapping/etc) — this is an execution failure, NOT a Debate
        # rejection. Publish a distinct event and a distinct marker so
        # the caller never has to infer this from list membership.
        # Approved but not placed (funds, caps, minimums, broker mapping): still scored against the
        # universe on the shadow bench, so learning about decision quality never depends on capital.
        self._log_unplaced_decision(signal, getattr(self.order_manager, "last_rejection_reason", None))
        self.bus.publish(ExecutionEvent(
            event_type=EventType.EXECUTION_FAILED,
            source_agent="OrderManager",
            payload={
                "symbol":    signal.symbol,
                "strategy":  signal.strategy_name or "",
                "direction": str(getattr(signal.direction, "value", signal.direction) or "").upper(),
                "score":     decision.confidence_score,
                # DTA-REJECTION-ATTRIBUTION-001: the specific reason
                # OrderManager.execute() returned None for (audit/
                # reporting only — never influences any decision).
                "reason":    getattr(self.order_manager, "last_rejection_reason", None),
                # DTA-BROKER-DIAG-001: the underlying broker error
                # (errorCode/remarks/exception text), when the reason
                # is BROKER_ENTRY_PLACEMENT_FAILED — persisted here so
                # it survives container restarts / log rotation.
                "detail":    getattr(self.order_manager, "last_rejection_detail", "") or None,
            },
        ))
        return ("EXECUTION_FAILED", decision.confidence_score)

    @staticmethod
    def _log_unplaced_decision(signal, reason) -> None:
        """Record an approved decision that was not turned into an order. Never raises."""
        try:
            from shadow_bench.bench import log_shadow
            log_shadow("approved_not_placed", signal.symbol,
                       str(getattr(signal.direction, "value", signal.direction) or "BUY").upper(),
                       getattr(signal, "entry_price", 0),
                       meta={"strategy": getattr(signal, "strategy_name", ""), "reason": reason or "UNKNOWN"})
        except Exception:
            pass

    def get_last_cycle_report(self) -> dict:
        """Return the most recently captured cycle summary (for Telegram /cycle)."""
        return dict(self._last_cycle_report)

    def _print_cycle_summary(self, executed: List[dict],
                              snapshot: MarketSnapshot) -> None:
        """Print a formatted cycle-end table including live LTP for data verification."""
        ts  = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        hdr = (f"\n{'═'*92}\n"
               f"  CYCLE SUMMARY  |  {ts}  |  Regime: {snapshot.regime.value}"
               f"  |  VIX: {snapshot.vix:.1f}\n"
               f"{'═'*92}")
        log.info(hdr)
        log.info(
            "  %-11s  %-13s  %-28s  %-8s  %-8s  %-8s  %s",
            "Symbol", "LTP (live)", "Strategy", "Entry", "SL", "Target", "Score  Qty"
        )
        log.info("  %s", "─" * 88)
        for r in executed:
            rr = (r["target"] - r["entry"]) / max(r["entry"] - r["sl"], 0.01)
            log.info(
                "  %-11s  %-13s  %-28s  %-8.2f  %-8.2f  %-8.2f  %.2f/10  qty=%d  R:R=%.1f",
                r["symbol"],
                f"₹{r['ltp']:,.2f}",
                r["strategy"],
                r["entry"], r["sl"], r["target"],
                r["score"], r["qty"], rr,
            )
        log.info("  %s", "─" * 88)
        log.info(
            "  %d trade(s) executed  |  Data source: EquityScannerAI (live per-cycle LTP)",
            len(executed),
        )
        log.info("  Market data timestamp: %s", ts)
        log.info("═" * 92)

    # ──────────────────────────────────────────────────────────────────
    # MONITORING & LEARNING
    # ──────────────────────────────────────────────────────────────────

    def _post_restore_governance_pass(self) -> None:
        """
        FIX #2 — Restart Recovery Safety Pass.

        Immediately after _restore_from_journal() restores carry positions,
        run a full governance reconciliation BEFORE the normal scheduler resumes.
        This ensures no restored position waits up to 5 minutes for its first
        SL/adaptive/carry-expiry check after a restart or crash window.

        Evaluates in order:
          1. Fetch fresh LTP via MarketDataRouter
          2. Update market context (regime + VIX from last snapshot)
          3. call check_all() — fires SL/adaptive/carry-expiry immediately
          4. Record reconciliation stats via order_manager.update_restore_stats()
          5. Telegram alert if market is open and any immediate actions fired
        """
        restored = self.order_manager.get_open_orders()
        if not restored:
            log.info("[PostRestoreGovernance] No carry positions — pass complete (clean start).")
            return

        log.info(
            "[PostRestoreGovernance] ▶ Running immediate governance pass for "
            "%d restored position(s) — evaluating SL/adaptive/carry-expiry now.",
            len(restored),
        )

        # Exits the broker executed while this process was down are booked first, at the broker's price.
        try:
            if self.order_manager.book_broker_stop_fills():
                restored = self.order_manager.get_open_orders()
        except Exception as _bsf_exc:
            log.warning("[PostRestoreGovernance] broker exit booking failed: %s", _bsf_exc)

        # Measure monitoring gap: time since last successful _do_monitor call.
        _gap_sec = 0
        if self._last_monitor_ts is not None:
            _gap_sec = int((datetime.now() - self._last_monitor_ts).total_seconds())
            if _gap_sec > 60:
                log.warning(
                    "[PostRestoreGovernance] Monitoring gap detected: %d sec "
                    "(%d min) — positions unmonitored during restart window.",
                    _gap_sec, _gap_sec // 60,
                )

        # Fetch live prices
        _live_pf: dict = {}
        _degraded_syms: set = set()
        _syms = list({o.symbol for o in restored})   # unique symbols (denominator for label)
        try:
            from data_feeds.market_data_router import get_market_data_router
            _router  = get_market_data_router()
            _quotes  = _router.get_live_prices(_syms)
            _degraded_syms = _router.get_degraded_symbols()
            for sym, q in _quotes.items():
                if q and getattr(q, "ltp", 0) > 0:
                    _live_pf[sym] = float(q.ltp)
            log.info(
                "[PostRestoreGovernance] LTP fetch: %d/%d symbols live  degraded=%s",
                len(_live_pf), len(_syms), sorted(_degraded_syms) or "none",
            )
        except Exception as _exc:
            log.warning("[PostRestoreGovernance] LTP fetch failed: %s", _exc)

        # Update market context
        if self._last_snapshot:
            try:
                _regime_str = (
                    self._last_snapshot.regime.value
                    if hasattr(self._last_snapshot.regime, "value")
                    else str(self._last_snapshot.regime)
                )
                self.trade_monitor.update_market_context(_regime_str, self._last_snapshot.vix)
            except Exception:
                pass

        # ── Migration-era plausibility validation ─────────────────────────
        # Compare stored entry_price against current live LTP.
        # A large deviation (>50%) indicates a possible instrument mapping
        # change, corporate action (demerger/split/bonus), or stale CSV data
        # from a pre-migration session.  These are flagged as
        # RECONCILIATION_SUSPECT so they can be investigated before SL fires.
        _PLAUSIBILITY_THRESHOLD = 0.50   # 50% max acceptable deviation
        _reconciliation_suspects: list = []
        for _rec in restored:
            _entry = getattr(_rec, "entry_price", 0)
            _ltp   = _live_pf.get(_rec.symbol)
            if _ltp and _entry > 0:
                _deviation = abs(_ltp - _entry) / _entry
                if _deviation > _PLAUSIBILITY_THRESHOLD:
                    _reconciliation_suspects.append(_rec.symbol)
                    log.warning(
                        "[PostRestoreGovernance] RECONCILIATION_SUSPECT %s "
                        "entry=%.2f  ltp=%.2f  deviation=%.0f%% — "
                        "possible instrument mapping change (demerger/split?) "
                        "or stale pre-migration position.  "
                        "SL governance remains active; manual review advised.",
                        _rec.symbol, _entry, _ltp, _deviation * 100,
                    )
        if _reconciliation_suspects:
            try:
                from notifications.notifier_manager import get_notifier
                get_notifier().send_alert(
                    f"⚠️ RECONCILIATION_SUSPECT on restore: "
                    f"{_reconciliation_suspects}\n"
                    f"Entry prices deviate >50% from current LTP. "
                    f"Check for demerger/corporate action or stale CSV data."
                )
            except Exception:
                pass
        # ── End plausibility check ─────────────────────────────────────────

        # Immediate governance check
        _open_before = len(self.trade_monitor.get_open_trades())
        if _live_pf:
            try:
                self.trade_monitor.check_all(_live_pf, degraded_symbols=_degraded_syms)
                log.info("[PostRestoreGovernance] check_all complete.")
            except Exception as _ca_exc:
                log.warning("[PostRestoreGovernance] check_all error: %s", _ca_exc)
        else:
            log.warning(
                "[PostRestoreGovernance] No live prices available — "
                "SL check deferred to first scheduler monitor cycle."
            )

        # Also run carry-expiry check with LTPGuard-validated prices
        # (raw _live_pf can contain corrupt Dhan values — must use resolved prices)
        try:
            _post_validated = self.trade_monitor.get_resolved_prices()
            _n_expired = self.order_manager.check_and_expire_carries(_post_validated or _live_pf)
            if _n_expired:
                log.info(
                    "[PostRestoreGovernance] CarryExpiry: %d position(s) "
                    "expired immediately at restart.", _n_expired,
                )
        except Exception as _ce_exc:
            log.warning("[PostRestoreGovernance] CarryExpiry check failed: %s", _ce_exc)

        _open_after = len(self.trade_monitor.get_open_trades())
        _immediate_actions = _open_before - _open_after

        # Record stats
        try:
            self.order_manager.update_restore_stats(
                monitoring_gap_seconds = _gap_sec,
                reconciled_count       = len(restored),
                immediate_sl_hits      = max(0, _immediate_actions),
            )
        except Exception:
            pass

        # Telegram alert (market hours only)
        if self._is_market_session():
            try:
                from notifications.notifier_manager import get_notifier
                _lines = [
                    f"Restart governance pass: {len(restored)} position(s) checked",
                    f"Gap: {_gap_sec // 60} min  Live symbols: {len(_live_pf)}/{len(_syms)}",
                ]
                if _immediate_actions:
                    _lines.append(
                        f"⚠️ {_immediate_actions} position(s) acted on immediately "
                        f"(SL/expiry breach during restart window)"
                    )
                if _degraded_syms:
                    _lines.append(f"Feed degraded: {sorted(_degraded_syms)}")
                get_notifier().send_alert("\n".join(_lines))
            except Exception:
                pass

        log.info(
            "[PostRestoreGovernance] ✅ Complete — reconciled=%d  "
            "immediate_actions=%d  gap=%ds",
            len(restored), _immediate_actions, _gap_sec,
        )

    def monitor_open_positions(self) -> None:
        """Called on a tick / every few minutes for live management."""
        # Submit as a background task so it never blocks a trading cycle
        self.task_queue.submit_to(
            "TradeMonitor",
            fn=self._do_monitor,
            priority=Priority.HIGH,
            description="monitor_open_positions",
        )

    def _do_monitor(self):
        """Internal — runs inside the TradeMonitor worker thread."""
        # ── FIX #3: Monitoring blackout detection ─────────────────────────
        _now_ts = datetime.now()
        _MONITOR_INTERVAL_SEC = 5 * 60   # expected 5-min cycle
        if self._last_monitor_ts is not None:
            _gap_sec = (_now_ts - self._last_monitor_ts).total_seconds()
            if _gap_sec > _MONITOR_INTERVAL_SEC * 2:   # > 10 min = blackout
                _open_count = len(self.trade_monitor.get_open_trades())
                log.warning(
                    "[MonitoringGap] %.0f sec gap detected (expected ≤%d sec)  "
                    "affected_positions=%d  last_monitor=%s",
                    _gap_sec, _MONITOR_INTERVAL_SEC, _open_count,
                    self._last_monitor_ts.strftime("%H:%M:%S"),
                )
                # DTA-MESSAGE-CLARITY-001: the first check of a new day always follows the
                # overnight break; only a gap inside one trading day is a real blackout.
                _same_session = (self._last_monitor_ts.date() == _now_ts.date()
                                 and self._last_monitor_ts.hour * 60 + self._last_monitor_ts.minute >= 9 * 60 + 15)
                if _open_count > 0 and self._is_market_session() and _same_session:
                    try:
                        from notifications.notifier_manager import get_notifier
                        from notifications.message_text import monitoring_gap_text
                        get_notifier().plain_alert(
                            "Position checks paused",
                            monitoring_gap_text(
                                _gap_sec / 60, _open_count,
                                self._last_monitor_ts.strftime("%H:%M"),
                                _now_ts.strftime("%H:%M")),
                        )
                    except Exception:
                        pass
                try:
                    self.order_manager.update_restore_stats(
                        monitoring_gap_seconds=int(_gap_sec)
                    )
                except Exception:
                    pass
        # ── End FIX #3 ────────────────────────────────────────────────────

        # Pass latest market context so adaptive exit thresholds are regime-aware
        if self._last_snapshot:
            _regime_str = (
                self._last_snapshot.regime.value
                if hasattr(self._last_snapshot.regime, "value")
                else str(self._last_snapshot.regime)
            )
            self.trade_monitor.update_market_context(_regime_str, self._last_snapshot.vix)
        # Pass live prices so check_all() evaluates real target/SL hits.
        # MarketDataRouter: Dhan-primary, Yahoo-fallback, cache-safety-net.
        # Accepts bare symbols; returns bare-keyed dict with feed_source set.
        try:
            from data_feeds.market_data_router import get_market_data_router
            _router   = get_market_data_router()
            _open_syms = list({o.symbol for o in self.trade_monitor.get_open_trades()})
            _live_pf: dict = {}
            _degraded_syms: set = set()

            if _open_syms:
                _quotes = _router.get_live_prices(_open_syms)
                _degraded_syms = _router.get_degraded_symbols()

                _INDEX_SYMBOLS = {"NIFTY", "BANKNIFTY", "INDIAVIX"}
                for _bare, _q in _quotes.items():
                    if _q and getattr(_q, "ltp", 0) > 0:
                        _live_pf[_bare] = float(_q.ltp)

                # ── Feed source summary ───────────────────────────────────
                _stats = _router.get_router_stats()
                if _stats["last_source_dist"] or _degraded_syms:
                    log.info(
                        "[Monitor] Feed: %s  degraded=%s",
                        _stats["last_source_dist"],
                        sorted(_degraded_syms),
                    )

                # ── Batch sanity check ────────────────────────────────────
                # Dhan typically returns correct prices; this guard catches
                # edge-cases where a feed returns garbage for ALL symbols
                # simultaneously (e.g. yfinance errno 24 / full-batch failure).
                _INDEX_SPOT_MIN = 10_000
                _bad = 0
                for _sym, _px in list(_live_pf.items()):
                    if _sym in _INDEX_SYMBOLS:
                        if _px < _INDEX_SPOT_MIN:
                            _bad += 1
                    else:
                        if not (5.0 < _px < 50_000):
                            _bad += 1
                if _bad > 0 and _live_pf and (_bad / len(_live_pf)) > 0.5:
                    log.warning(
                        "[Monitor] Batch price sanity FAILED (%d/%d symbols invalid) "
                        "— discarding entire tick to prevent false SL/target exits.",
                        _bad, len(_live_pf),
                    )
                    _live_pf = {}
                elif _bad > 0:
                    for _sym in [s for s, p in list(_live_pf.items())
                                 if (s in _INDEX_SYMBOLS and p < _INDEX_SPOT_MIN)
                                 or (s not in _INDEX_SYMBOLS and not (5.0 < p < 50_000))]:
                        log.warning(
                            "[Monitor] Dropping corrupt price for %s: %.2f",
                            _sym, _live_pf.pop(_sym),
                        )

                # ── Feed-degraded escalation (Telegram alert at 6 cycles ≈ 30 min) ─
                _FEED_DEGRADED_ALERT_CYCLES = 6
                for _sym in list(self._feed_degraded_counts.keys()):
                    if _sym not in _degraded_syms:
                        self._feed_degraded_counts.pop(_sym, None)
                for _sym in _degraded_syms:
                    cnt = self._feed_degraded_counts.get(_sym, 0) + 1
                    self._feed_degraded_counts[_sym] = cnt
                    if cnt == _FEED_DEGRADED_ALERT_CYCLES:
                        log.warning(
                            "[Orchestrator] FEED_DEGRADED_ESCALATION %s "
                            "-- %d consecutive cycles with no live price",
                            _sym, cnt,
                        )
                        try:
                            from notifications.notifier_manager import get_notifier
                            get_notifier().send_alert(
                                f"[FEED_DEGRADED] {_sym} has had no live price "
                                f"for {cnt} consecutive monitoring cycles (~30 min). "
                                "SL monitoring suppressed. Manual review recommended."
                            )
                        except Exception:
                            pass

        except Exception as _mon_exc:
            log.warning("[Monitor] Price fetch failed: %s", _mon_exc, exc_info=True)
            _live_pf = {}
            _degraded_syms = set()

        # ── Fix options positions: replace raw spot with synthetic premium ──
        # NIFTY SELL (Bull_Call_Spread) is priced in option premium units, not
        # spot units.  Passing spot (24535) against an SL of 1729 would cause
        # an immediate false SL trigger.  Instead, compute a Black-Scholes
        # synthetic premium using live spot + India VIX as the IV proxy.
        _OPTIONS_STRATEGIES = {
            "bull_call_spread", "bear_put_spread", "iron_condor",
            "long_straddle", "short_straddle", "covered_call",
            "bull_put_spread", "bear_call_spread",
        }
        _OPT_INDICES = {"NIFTY", "BANKNIFTY", "FINNIFTY"}
        _options_fixed: dict = {}
        for _order in self.trade_monitor.get_open_trades():
            _strat_lo = (_order.strategy or "").lower().replace("_", "").replace("-", "").replace(" ", "")
            _is_opt   = any(s.replace("_", "") in _strat_lo for s in _OPTIONS_STRATEGIES)
            if _is_opt and _order.symbol in _OPT_INDICES and _order.symbol in _live_pf:
                try:
                    from data_feeds.options_feed import get_options_feed, bs_greeks as _bs_greeks
                    _spot = _live_pf[_order.symbol]   # live spot from Dhan (Yahoo fallback)
                    # Guard: NIFTY/BANKNIFTY spot below 10,000 is corrupt data
                    # (they trade ~20,000–30,000).  Skip this tick rather than
                    # computing a nonsensical premium that could trigger false exits.
                    _min_idx_spot = {"NIFTY": 10_000, "BANKNIFTY": 20_000, "FINNIFTY": 10_000}
                    if _spot < _min_idx_spot.get(_order.symbol, 10_000):
                        log.warning(
                            "[Monitor] Skipping options pricing for %s — "
                            "spot %.0f looks corrupt (min expected %.0f)",
                            _order.symbol, _spot,
                            _min_idx_spot.get(_order.symbol, 10_000),
                        )
                        continue
                    _chain = get_options_feed().get_chain(_order.symbol, dte_target=30)
                    if _chain and _chain.atm_call():
                        # The chain may be up to 5 min old (cache TTL).
                        # Recompute the ATM premium with the LIVE spot so that
                        # the premium tracks the market tick-to-tick.
                        _ivl   = {"NIFTY": 50.0, "BANKNIFTY": 100.0, "FINNIFTY": 50.0}.get(
                                     _order.symbol, 50.0)
                        _atm_k = round(_spot / _ivl) * _ivl
                        _dte_v = max(_chain.dte, 1)
                        _iv_v  = _chain.atm_iv if _chain.atm_iv > 0 else 0.16
                        _bs    = _bs_greeks(_spot, _atm_k, _dte_v / 365.0, 0.065, _iv_v, True)
                        _syn_premium = max(_bs["price"], 0.01)
                        _options_fixed[_order.symbol] = _syn_premium
                        # Slide LTPGuard baseline BEFORE check_all so the
                        # 20%-deviation guard compares tick-to-tick movement
                        # (not entry-to-now).  Without this, options positions
                        # that move 40-60% from entry trigger the guard forever,
                        # making P&L and exit logic invisible.
                        self.trade_monitor.seed_ltp(_order.order_id, _syn_premium)
                        log.info(
                            "[Monitor] Options synthetic premium %s: %.2f "
                            "(BS live-recalc, spot=%.0f, atm_k=%.0f, iv=%.1f%%, dte=%d)",
                            _order.symbol, _syn_premium, _spot, _atm_k,
                            _iv_v * 100, _dte_v,
                        )
                except Exception as _opt_exc:
                    log.debug("[Monitor] Options pricing error for %s: %s",
                              _order.symbol, _opt_exc)
        # Merge — options synthetic prices override raw spot prices
        _live_pf.update(_options_fixed)

        # ── Empty-feed guard: warn when open positions will be silently skipped ──
        _open_trades = self.trade_monitor.get_open_trades()
        if not _live_pf and _open_trades:
            self._missed_monitor_cycles += 1
            _affected_syms = sorted({o.symbol for o in _open_trades})
            log.warning(
                "[Monitor] OPEN_POSITIONS_PRESENT_BUT_NO_PRICE_FEED "
                "missed_cycle=%d  open_positions=%d  symbols=%s  ts=%s",
                self._missed_monitor_cycles,
                len(_open_trades),
                _affected_syms,
                _now_ts.strftime("%H:%M:%S"),
            )
            try:
                from notifications.notifier_manager import get_notifier
                if self._missed_monitor_cycles == 1 or self._missed_monitor_cycles % 6 == 0:
                    get_notifier().send_alert(
                        f"[Monitor] No price feed for {len(_open_trades)} open "
                        f"position(s) — cycle #{self._missed_monitor_cycles} skipped.\n"
                        f"Symbols: {_affected_syms}\n"
                        f"Time: {_now_ts.strftime('%H:%M:%S IST')}"
                    )
            except Exception:
                pass
        elif _live_pf and self._missed_monitor_cycles > 0:
            # Feed recovered — reset counter
            log.info(
                "[Monitor] Price feed recovered after %d missed cycle(s).",
                self._missed_monitor_cycles,
            )
            self._missed_monitor_cycles = 0

        # ── Exits the broker already executed (its stop orders) are booked before the software
        # stops are evaluated, so no second exit order is sent for shares that are gone.
        try:
            _stopped = self.order_manager.book_broker_stop_fills()
            _stopped += self.order_manager.resolve_missing_positions()
            if _stopped:
                log.info("[Monitor] BrokerExit: recorded %d exit(s) executed at the broker.", len(_stopped))
        except Exception as _bsf_exc:
            log.warning("[Monitor] broker exit booking failed: %s", _bsf_exc)

        # ── Pass live prices to trade monitor so SL/target use real prices ──
        _check_all_ok = False   # FIX: initialise here so corruption-freeze guard
                                # can read it even when _live_pf is empty, preventing
                                # stale _corrected_symbols from a prior cycle from
                                # spuriously triggering the freeze.
        if _live_pf:
            log.debug("[Monitor] Passing %d live prices to check_all: %s",
                      len(_live_pf),
                      {s: round(p, 2) for s, p in _live_pf.items()})
            try:
                self.trade_monitor.check_all(_live_pf, degraded_symbols=_degraded_syms)
                _check_all_ok = True
            except Exception as _ca_exc:
                log.warning("[Monitor] check_all error: %s", _ca_exc, exc_info=True)

            # ── Exits KDA decided at the last close (only when its position authority is live) ──
            try:
                from knowledge_authority.position_review import exits_due as _kda_exits_due
                _kda_ltp = self.trade_monitor.get_resolved_prices()
                for _ko, _kwhy in _kda_exits_due(self.order_manager.get_open_orders()):
                    _kpx = _kda_ltp.get(_ko.symbol)
                    if _kpx and self.order_manager.close_position(_ko.order_id, _kpx, reason=f"KDA_{_kwhy}"):
                        self.trade_monitor.deregister(_ko.order_id)
                        log.info("[KDAReview] EXIT executed: %s (%s)", _ko.symbol, _kwhy)
            except Exception as _kd_exc:
                log.warning("[KDAReview] exits skipped this cycle: %s", _kd_exc)

            # ── Deterministic carry-expiry check ──────────────────────────────
            # Carry expiry must be time-bound (every cycle) not restart-bound.
            # CRITICAL: pass get_resolved_prices() (LTPGuard-validated), NOT raw
            # _live_pf.  _live_pf can contain corrupt Dhan values (~₹1000) that
            # LTPGuard corrects inside check_all().  Using raw prices here caused
            # phantom P&L on MARICO (exit=1001.96 vs real~810) on 2026-06-11.
            _validated_pf  = self.trade_monitor.get_resolved_prices() if _check_all_ok else {}
            try:
                # Shares the broker holds that nothing tracks are adopted first (rule-based, after a
                # confirmation delay) so the same cycle's carry-expiry governs them.
                self.order_manager.adopt_untracked_holdings()
            except Exception as _oa_exc:
                log.warning("[Monitor] OrphanAdoption failed: %s", _oa_exc)
            try:
                _n_expired = self.order_manager.check_and_expire_carries(_validated_pf or _live_pf)
                if _n_expired:
                    log.info("[Monitor] CarryExpiry: closed %d position(s) at live LTP.", _n_expired)
            except Exception as _ce_exc:
                log.warning("[Monitor] CarryExpiry check failed: %s", _ce_exc)

            # ── Sync portfolio position LTPs from LTPGuard-validated prices ──────
            # CRITICAL: use get_resolved_prices() NOT raw _live_pf.
            # Raw feed values can be garbage at market close (e.g. all NSE stocks
            # at ~₹1000 when yfinance retries fail).  They pass the coarse batch
            # sanity check (5 < px < 50,000) but are correctly corrected by
            # LTPGuard inside check_all().  Using the validated prices here
            # prevents corrupt values from reaching portfolio.drawdown_pct and
            # triggering a false emergency_close halt.
            _validated_pf  = self.trade_monitor.get_resolved_prices() if _check_all_ok else {}
            _portfolio_obj = self.order_manager.get_portfolio()
            for _sym, _px in _validated_pf.items():
                _pos = _portfolio_obj.positions.get(_sym)
                if _pos is not None:
                    _pos.ltp = _px
                    _pos.has_live_ltp = True

        portfolio: Portfolio = self.order_manager.get_portfolio()

        # ── P0.5: Freeze drawdown halt-decision on corrupted batch ───────────
        # If LTPGuard corrected more than 50% of symbols this cycle, the entire
        # batch is suspect.  The corrected prices are already in portfolio
        # positions (updated above), so the next clean cycle starts from a good
        # state.  But we skip the halt-decision here because even the corrected
        # values may not reflect the true market accurately when a majority of
        # the feed is broken.  This prevents a false emergency_close from firing.
        _guard_corr  = self.trade_monitor.get_guard_correction_count()
        _syms_count  = len(self.trade_monitor.get_resolved_prices())
        # FIX: gate on _check_all_ok so stale _corrected_symbols from a prior
        # cycle (when _live_pf was empty this cycle) cannot trigger the freeze.
        if _check_all_ok and _guard_corr > 0 and _syms_count > 0 and (_guard_corr / _syms_count) > 0.5:
            log.warning(
                "[Monitor] ⚠ BATCH CORRUPTION FREEZE: %d/%d symbols corrected by LTPGuard "
                "— skipping drawdown halt-check this cycle to prevent false emergency_close.",
                _guard_corr, _syms_count,
            )
            # LTP corruption at batch scale is a structural data failure — mark session dirty.
            try:
                from learning_system.strategy_performance_tracker import get_stability_ledger
                get_stability_ledger().flag_session_issue(
                    f"BATCH_CORRUPTION_FREEZE: {_guard_corr}/{_syms_count} symbols corrupted")
            except Exception:
                pass
            self.bus.publish(RiskEvent(
                event_type=EventType.PORTFOLIO_UPDATED,
                source_agent="TradeMonitor",
                payload={"drawdown_pct": portfolio.drawdown_pct,
                         "open_positions": len(portfolio.positions),
                         "data_quality": "CORRUPTED_BATCH_FROZEN"},
            ))
            self._last_monitor_ts = _now_ts   # FIX: update before early return so
                                              # subsequent cycles don't see a stale
                                              # timestamp and fire false gap alerts.
            self._persist_monitor_ts(_now_ts) # P0: persist to survive restart
            return

        self.bus.publish(RiskEvent(
            event_type=EventType.PORTFOLIO_UPDATED,
            source_agent="TradeMonitor",
            payload={"drawdown_pct": portfolio.drawdown_pct,
                     "open_positions": len(portfolio.positions)},
        ))

        if portfolio.drawdown_pct >= DRAWDOWN_HALT_PCT:
            log.critical(
                "⚠ Max drawdown %.1f%% hit — HALTING trading.",
                portfolio.drawdown_pct * 100
            )
            self.bus.publish(SystemEvent(
                event_type=EventType.SYSTEM_HALT,
                source_agent="TradeMonitor",
                payload={"reason": "max_drawdown_breached",
                         "drawdown_pct": portfolio.drawdown_pct},
            ))

        # ── FIX #3: Record successful monitor timestamp ────────────────
        self._last_monitor_ts = _now_ts
        self._persist_monitor_ts(_now_ts)  # P0: persist to survive restart

        # ── ARCH-006: partial-fill reconciliation (live mode only, no-op in paper) ──
        try:
            _pf_updated = self.order_manager.reconcile_partial_fills()
            if _pf_updated:
                log.warning(
                    "[Monitor] PartialFill reconciled %d order(s): %s",
                    len(_pf_updated), _pf_updated,
                )
        except Exception as _pf_exc:
            log.debug("[Monitor] reconcile_partial_fills skipped: %s", _pf_exc)

        # D11-005: intraday re-reconciliation of PENDING/UNRESOLVED orders
        try:
            _pr_updated = self.order_manager.reconcile_pending_orders()
            if _pr_updated:
                log.info(
                    "[Monitor] PendingReconcile resolved %d order(s): %s",
                    len(_pr_updated), _pr_updated,
                )
        except Exception as _pr_exc:
            log.debug("[Monitor] reconcile_pending_orders skipped: %s", _pr_exc)

        # Keep a working broker-side stop under every held long (DAY orders lapse nightly).
        try:
            _sl_placed = self.order_manager.ensure_broker_stop_losses(locals().get("_live_pf") or {})
            if _sl_placed:
                log.info("[Monitor] BrokerSL restored %d stop-loss order(s).", _sl_placed)
        except Exception as _sl_exc:
            log.debug("[Monitor] ensure_broker_stop_losses skipped: %s", _sl_exc)

    def _persist_monitor_ts(self, ts: datetime) -> None:
        """Atomically write _last_monitor_ts to data/monitor_state.json.

        Called every time _last_monitor_ts is updated (both the normal path and
        the BATCH_CORRUPTION_FREEZE early-return path).  Failures are silent —
        persistence is best-effort; monitoring logic is never blocked by I/O.
        """
        try:
            import json as _json_mts
            _mts_path = os.path.join(os.path.dirname(__file__), '..', 'data', 'monitor_state.json')
            _tmp = _mts_path + '.tmp'
            with open(_tmp, 'w') as _f:
                _json_mts.dump({'last_monitor_ts': ts.isoformat()}, _f)
            os.replace(_tmp, _mts_path)   # atomic on POSIX and Windows (Python 3.3+)
        except Exception as _mts_exc:
            log.debug('[Monitor] Could not persist monitor timestamp: %s', _mts_exc)

    def run_eod_learning(self) -> None:
        """End-of-day: feed outcomes back into the Learning Engine via TaskQueue."""
        from config import is_nse_holiday
        if is_nse_holiday():
            log.info("[Orchestrator] 🏖️  NSE HOLIDAY — EOD learning skipped.")
            return
        self.bus.publish(SystemEvent(
            event_type=EventType.CYCLE_STARTED,
            source_agent="MasterOrchestrator",
            payload={"ts": datetime.now().isoformat(), "label": "eod_learning"},
        ))
        self.task_queue.submit_to(
            "LearningEngine",
            fn=self._do_eod_learning,
            priority=Priority.NORMAL,
            description="eod_learning",
        )

    def _run_saturday_intelligence(self) -> None:
        """
        Weekend Intelligence — Saturday deep accumulation cycle.
        Runs only on Saturdays (weekday == 5). Guard is here so the
        scheduler can use every().day.at() without risk of firing on
        weekdays.
        """
        if datetime.now().weekday() != 5:
            return
        log.info("[WeekendResearch] Saturday deep accumulation cycle starting.")
        try:
            if self.notifier:
                self.notifier.market_alert("🔬 Weekend Research", "Saturday deep accumulation cycle starting...")
        except Exception:
            pass
        try:
            self.weekend_intelligence.run_saturday_cycle()
            try:
                if self.notifier:
                    self.notifier.market_alert("✅ Weekend Research", "Saturday deep accumulation cycle complete.")
            except Exception:
                pass
        except Exception as exc:
            log.error("[WeekendResearch] Saturday cycle crashed: %s", exc, exc_info=True)
            try:
                if self.notifier:
                    self.notifier.market_alert("⚠️ Weekend Research FAILED", f"Saturday cycle error: {exc}")
            except Exception:
                pass

    def _run_sunday_intelligence(self) -> None:
        """
        Weekend Intelligence — Sunday Monday preparation cycle.
        Runs only on Sundays (weekday == 6).
        """
        if datetime.now().weekday() != 6:
            return
        log.info("[MondayPreparation] Sunday Monday preparation cycle starting.")
        try:
            if self.notifier:
                self.notifier.market_alert("🔬 Weekend Research", "Sunday Monday prep cycle starting...")
        except Exception:
            pass
        try:
            self.weekend_intelligence.run_sunday_cycle()
            try:
                if self.notifier:
                    self.notifier.market_alert("✅ Weekend Research", "Sunday Monday prep cycle complete.")
            except Exception:
                pass
        except Exception as exc:
            log.error("[MondayPreparation] Sunday cycle crashed: %s", exc, exc_info=True)
            try:
                if self.notifier:
                    self.notifier.market_alert("⚠️ Monday Prep FAILED", f"Sunday cycle error: {exc}")
            except Exception:
                pass

    def _run_post_market_scan(self) -> None:
        """
        Phase D — Post-market deep scan.  Scheduled at 16:45 IST.
        Runs ~20 min, writes prepared candidates to data/daily_candidates.json.
        Skipped on NSE holidays; skipped if SCANNER_SHADOW_MODE=True until
        shadow validation is complete.
        """
        try:
            from config import is_nse_holiday
            if is_nse_holiday():
                log.info("[Orchestrator] NSE HOLIDAY — post-market scan skipped.")
                return
            log.info("[Orchestrator] 16:45 IST — starting Phase D post-market scanner.")
            from opportunity_engine.market_scanner import run_scan
            success = run_scan()
            if success:
                log.info("[Orchestrator] Phase D scanner complete — candidate store updated.")
            else:
                log.warning("[Orchestrator] Phase D scanner returned failure — static fallback active tomorrow.")
        except Exception as exc:
            log.error("[Orchestrator] Phase D scanner crashed: %s", exc, exc_info=True)

        # ── Observability: UniverseGenerationAudit ────────────────────────
        try:
            import json as _json_uga
            from pathlib import Path as _Path_uga
            from datetime import date as _date_uga
            _uga_today = _date_uga.today().isoformat()
            _uga_path  = _Path_uga("data/daily_candidates.json")
            _uga_n     = 0
            _uga_fresh = False
            _uga_source = "UNKNOWN"
            if _uga_path.exists():
                try:
                    _uga_data  = _json_uga.loads(_uga_path.read_text(encoding="utf-8"))
                    _uga_n     = len(_uga_data.get("candidates", []))
                    _uga_mtime = _uga_path.stat().st_mtime
                    _uga_fresh = _date_uga.fromtimestamp(_uga_mtime).isoformat() == _uga_today
                    _uga_source = _uga_data.get("source", "phase_d")
                except Exception:
                    pass
            log.info(
                "[UniverseGenerationAudit] date=%s candidates_written=%d fresh=%s source=%s",
                _uga_today, _uga_n, _uga_fresh, _uga_source,
            )
        except Exception as _uga_exc:
            log.debug("[UniverseGenerationAudit] skipped: %s", _uga_exc)

        # ── OIOS data refresh — ohlcv_daily + bhav_daily ─────────────────────
        # Runs BEFORE the signal scan so Layer 1A/1B always read current data.
        # Incremental: only fetches dates not yet in the database.
        # bhav backfill: tries last 7 calendar days for any dates still missing.
        # Non-critical: failure is logged; signal scan proceeds with stale data.
        try:
            from oios.db.connection import get_connection as _oios_dr_conn
            from oios.data.ohlcv_fetcher import run_daily_fetch as _run_ohlcv
            from oios.data.bhav_fetcher import (
                run_daily_bhav_fetch as _run_bhav,
                has_bhav_for_date as _has_bhav,
            )
            from datetime import date as _dr_date, timedelta as _dr_td
            _dr_today = _dr_date.today().isoformat()
            with _oios_dr_conn() as _dr_conn:
                _dr_symbols = [
                    r[0] for r in _dr_conn.execute(
                        "SELECT symbol FROM universe_stocks WHERE is_active=1"
                    ).fetchall()
                ]
                # Names dropped from the active universe after a snapshot still
                # need their later bars to resolve that snapshot's outcomes.
                try:
                    from scripts.knowledge_system.universe_selection_learning import (
                        pending_symbols as _usl_pending,
                    )
                    _dr_known = set(_dr_symbols)
                    _dr_extra = [s for s in _usl_pending() if s not in _dr_known]
                except Exception:
                    _dr_extra = []
                # A held stock that leaves the universe still needs prices, or KDA's review goes blind on it.
                try:
                    from knowledge_authority.position_review import symbols_to_refresh as _kda_syms
                    _dr_known = set(_dr_symbols) | set(_dr_extra)
                    _dr_extra += [s for s in _kda_syms(self.order_manager.get_open_orders()) if s not in _dr_known]
                except Exception:
                    pass
                if _dr_symbols:
                    # OHLCV — incremental fetch; lookback_days=90 ensures new
                    # symbols get enough history for the 30-row scanner minimum.
                    # DTA-SHADOW-NIFTY-STALE-001: '^NSEI' is not in universe_stocks
                    # (it's an index, not an equity) so it was never part of this
                    # daily refresh, silently going stale after its one-time
                    # historical seed. Regime classification and T+1 lookups in
                    # scripts/final_trading_architecture_shadow_001.py need it kept
                    # current — appended here, never touches universe_stocks itself.
                    _ohlcv_res = _run_ohlcv(
                        _dr_conn, _dr_symbols + _dr_extra + ["^NSEI"], _dr_today,
                        lookback_days=90,
                        inter_symbol_delay_s=0.1,
                    )
                    if _dr_extra:
                        log.info("[OIOS] refreshed %d extra symbol(s) still needed by "
                                 "unresolved universe-learning snapshots or held positions.", len(_dr_extra))
                    log.info(
                        "[OIOS] ohlcv_daily refresh: ok=%d failed=%d rows_new=%d gaps=%d",
                        len(_ohlcv_res.symbols_ok),
                        len(_ohlcv_res.symbols_failed),
                        _ohlcv_res.rows_inserted,
                        len(_ohlcv_res.gaps_by_symbol),
                    )
                    # BHAV — backfill last 7 calendar days for any missing dates
                    _bhav_rows = 0
                    for _bhav_delta in range(7):
                        _bhav_td = (_dr_date.today() - _dr_td(days=_bhav_delta)).isoformat()
                        if not _has_bhav(_dr_conn, _bhav_td):
                            _bhav_rows += _run_bhav(_dr_conn, _bhav_td)
                    log.info("[OIOS] bhav_daily refresh: rows_inserted=%d", _bhav_rows)

                    # Bulk/block deals and corporate announcements. Both tables
                    # had no scheduled writer (events were only ever ingested by
                    # tests), so every consumer and the mover cause attribution
                    # read empty tables. NSE's bulk CSV holds only the latest
                    # session, hence the twice-daily run; announcements are
                    # re-fetched for the last 3 days and are idempotent.
                    try:
                        from oios.data.bulk_block_fetcher import run_bulk_block_fetch as _run_bulk
                        from oios.data.corporate_announcement_fetcher import (
                            run_announcement_fetch as _run_ann,
                        )
                        _bulk_res = _run_bulk(_dr_conn)
                        _ann_res = _run_ann(_dr_conn)
                        log.info("[OIOS] bulk/block deals: %s | announcements: %s",
                                 _bulk_res, _ann_res)
                    except Exception as _ev_exc:
                        log.warning("[OIOS] event/deal refresh failed (non-critical): %s", _ev_exc)

                    # Real sectors for symbols still labelled UNKNOWN (48% of the active
                    # universe): the label was written once at insert time and never updated.
                    # Bounded per run; curated labels are never overwritten.
                    try:
                        from oios.data.sector_classifier import run_sector_classification as _run_sc
                        _sc_res = _run_sc(_dr_conn)
                        if _sc_res.get("fetched") or _sc_res.get("classified") or _sc_res.get("aliased"):
                            log.info("[OIOS] sector classification: %s", _sc_res)
                    except Exception as _sc_exc:
                        log.warning("[OIOS] sector classification failed (non-critical): %s", _sc_exc)
                else:
                    log.info("[OIOS] universe_stocks empty — data refresh skipped.")
        except Exception as _oios_dr_exc:
            log.warning("[OIOS] Data refresh failed (non-critical): %s", _oios_dr_exc)

        # ── OIOS pipeline: resolve trade_date ONCE for all downstream stages ──
        # All 5 stages use the same date, eliminating any race between a
        # mid-write OHLCV refresh and a downstream SELECT MAX query.
        _oios_trade_date = None
        try:
            from oios.db.connection import get_connection as _oios_td_conn
            with _oios_td_conn() as _oios_td_c:
                _oios_trade_date = _oios_td_c.execute(
                    "SELECT MAX(trade_date) FROM ohlcv_daily"
                ).fetchone()[0]
            if _oios_trade_date:
                log.info("[OIOS] pipeline trade_date=%s", _oios_trade_date)
            else:
                log.info("[OIOS] pipeline: ohlcv_daily empty — all stages skipped.")
        except Exception as _oios_td_exc:
            log.warning("[OIOS] Could not resolve pipeline trade_date: %s", _oios_td_exc)

        # ── OIOS outcome_tracker — fill forward returns for historical leaders ─
        # Runs daily after OHLCV refresh so each new trading day's close is
        # immediately used to fill return_1d for yesterday's leaders, return_3d
        # for leaders from 3 trading days ago, etc.
        # Prerequisite for compute_differentials() — outcome_gap_* will be NULL
        # unless these return values are populated first.
        # Non-critical: failure does not affect trading engine or positions.
        try:
            if _oios_trade_date:
                from oios.db.connection import get_connection as _ot_daily_conn
                from oios.phase_f.outcome_tracker import update_outcomes as _ot_daily_update
                with _ot_daily_conn() as _ot_conn:
                    _ot_n = _ot_daily_update(_oios_trade_date, _ot_conn)
                    log.info("[OIOS] outcome_tracker: updated=%d as_of=%s", _ot_n, _oios_trade_date)
                self._oios_fail_counts["outcome_tracker"] = 0
            else:
                log.info("[OIOS] outcome_tracker: skipped (no trade_date).")
        except Exception as _ot_daily_exc:
            log.warning("[OIOS] outcome_tracker update failed (non-critical): %s", _ot_daily_exc)
            _ot_cnt = self._oios_fail_counts.get("outcome_tracker", 0) + 1
            self._oios_fail_counts["outcome_tracker"] = _ot_cnt
            if _ot_cnt >= 3:
                self._oios_fail_counts["outcome_tracker"] = 0
                try:
                    from notifications.notifier_manager import get_notifier as _oios_ntf
                    _oios_ntf().send_alert(
                        f"[OIOS] outcome_tracker failed 3 consecutive days.\n"
                        f"Last error: {_ot_daily_exc}"
                    )
                except Exception:
                    pass

        # ── OIOS market_leaders_daily — capture after OHLCV refresh ──────────
        # Placed in the 16:45 IST post-market slot so today's closing prices are
        # already written to ohlcv_daily before the capture runs.
        # Uses MAX(trade_date) FROM ohlcv_daily — not datetime.now() — so the
        # capture always runs against data actually present in the DB.
        # Root-cause fix: the prior wiring at 15:35 (EOD learning) ran BEFORE
        # the 16:45 OHLCV refresh, so _compute_returns() found no data for
        # today's date and returned {} → captured=0 every day.
        try:
            if _oios_trade_date:
                from oios.db.connection import get_connection as _ml_oios_conn
                from oios.phase_f.leader_capture import capture_daily_leaders as _cap_leaders
                _ml_regime = "unknown"
                if self._last_snapshot is not None:
                    _snap_r2 = self._last_snapshot.regime
                    _ml_regime = (
                        _snap_r2.value if hasattr(_snap_r2, "value") else str(_snap_r2)
                    ) or "unknown"
                with _ml_oios_conn() as _ml_conn:
                    _ml_leaders = _cap_leaders(_oios_trade_date, _ml_conn, regime=_ml_regime)
                    log.info(
                        "[OIOS] market_leaders_daily: captured=%d date=%s regime=%s",
                        len(_ml_leaders), _oios_trade_date, _ml_regime,
                    )
                self._oios_fail_counts["leader_capture"] = 0
            else:
                log.info("[OIOS] market_leaders_daily: skipped (no trade_date).")
        except Exception as _ml_exc:
            log.warning("[OIOS] market_leaders_daily capture failed (non-critical): %s", _ml_exc)
            _ml_cnt = self._oios_fail_counts.get("leader_capture", 0) + 1
            self._oios_fail_counts["leader_capture"] = _ml_cnt
            if _ml_cnt >= 3:
                self._oios_fail_counts["leader_capture"] = 0
                try:
                    from notifications.notifier_manager import get_notifier as _oios_ntf
                    _oios_ntf().send_alert(
                        f"[OIOS] leader_capture failed 3 consecutive days.\n"
                        f"Last error: {_ml_exc}"
                    )
                except Exception:
                    pass

        # ── OIOS Phase F1.3 — feature extraction for today's leaders ─────────
        # Runs immediately after leader capture so features are always available
        # before control-population (Saturday) needs them for fingerprinting.
        # Uses INSERT OR REPLACE — safe to re-run; Saturday weekly research will
        # update features again with refined data but will never find 0 rows.
        # Non-critical: failure does not affect trading engine or positions.
        try:
            from oios.db.connection import get_connection as _fe_oios_conn
            from oios.phase_f import feature_extractor as _fe_mod
            with _fe_oios_conn() as _fe_conn:
                _fe_trade_date = _fe_conn.execute(
                    "SELECT MAX(trade_date) FROM ohlcv_daily"
                ).fetchone()[0]
                if _fe_trade_date:
                    _fe_leaders = [
                        dict(r) for r in _fe_conn.execute(
                            "SELECT leader_id, symbol, trade_date, sector "
                            "FROM market_leaders_daily WHERE trade_date=?",
                            (_fe_trade_date,),
                        ).fetchall()
                    ]
                    if _fe_leaders:
                        _fe_mod.extract_features_batch(_fe_leaders, _fe_conn)
                        # Verify row count
                        _fe_rows = _fe_conn.execute(
                            "SELECT COUNT(*) FROM market_leader_features "
                            "WHERE leader_id IN ("
                            "  SELECT leader_id FROM market_leaders_daily WHERE trade_date=?"
                            ")",
                            (_fe_trade_date,),
                        ).fetchone()[0]
                        log.info(
                            "[OIOS] market_leader_features: date=%s leaders=%d features=%d",
                            _fe_trade_date, len(_fe_leaders), _fe_rows,
                        )
                    else:
                        log.info("[OIOS] market_leader_features: no leaders for %s — skipped.",
                                 _fe_trade_date)
                else:
                    log.info("[OIOS] market_leader_features: ohlcv_daily empty — skipped.")
        except Exception as _fe_exc:
            log.warning("[OIOS] Feature extraction failed (non-critical): %s", _fe_exc)

        # ── OIOS control_population — build control cohort for today's leaders ─
        # Runs after feature extraction so _compute_fingerprint() finds populated
        # market_leader_features rows and builds meaningful similarity scores.
        # Uses INSERT OR IGNORE — safe to re-run on restarts.
        try:
            if _oios_trade_date:
                from oios.db.connection import get_connection as _cp_daily_conn
                from oios.phase_f.control_population import build_controls_for_date as _cp_daily_build
                with _cp_daily_conn() as _cp_conn:
                    _cp_n = _cp_daily_build(_oios_trade_date, _cp_conn)
                    log.info("[OIOS] control_population: date=%s controls=%d",
                             _oios_trade_date, _cp_n)
                self._oios_fail_counts["control_population"] = 0
            else:
                log.info("[OIOS] control_population: skipped (no trade_date).")
        except Exception as _cp_daily_exc:
            log.warning("[OIOS] control_population failed (non-critical): %s", _cp_daily_exc)
            _cp_cnt = self._oios_fail_counts.get("control_population", 0) + 1
            self._oios_fail_counts["control_population"] = _cp_cnt
            if _cp_cnt >= 3:
                self._oios_fail_counts["control_population"] = 0
                try:
                    from notifications.notifier_manager import get_notifier as _oios_ntf
                    _oios_ntf().send_alert(
                        f"[OIOS] control_population failed 3 consecutive days.\n"
                        f"Last error: {_cp_daily_exc}"
                    )
                except Exception:
                    pass

        # ── OIOS differential_engine — compute winner-vs-control gaps ─────────
        # Runs after control_population so pairs exist and after update_outcomes
        # so return_* columns are non-NULL → outcome_gap_* will be populated.
        # Uses INSERT OR REPLACE with deterministic ID — idempotent on restart.
        try:
            if _oios_trade_date:
                from oios.db.connection import get_connection as _de_daily_conn
                from oios.phase_f.differential_engine import compute_differentials as _de_daily_diff
                with _de_daily_conn() as _de_conn:
                    _de_n = _de_daily_diff(_oios_trade_date, _de_conn)
                    log.info("[OIOS] differential_engine: date=%s differentials=%d",
                             _oios_trade_date, _de_n)
                self._oios_fail_counts["differential_engine"] = 0
            else:
                log.info("[OIOS] differential_engine: skipped (no trade_date).")
        except Exception as _de_daily_exc:
            log.warning("[OIOS] differential_engine failed (non-critical): %s", _de_daily_exc)
            _de_cnt = self._oios_fail_counts.get("differential_engine", 0) + 1
            self._oios_fail_counts["differential_engine"] = _de_cnt
            if _de_cnt >= 3:
                self._oios_fail_counts["differential_engine"] = 0
                try:
                    from notifications.notifier_manager import get_notifier as _oios_ntf
                    _oios_ntf().send_alert(
                        f"[OIOS] differential_engine failed 3 consecutive days.\n"
                        f"Last error: {_de_daily_exc}"
                    )
                except Exception:
                    pass

        # ── OIOS Layer 1A + 1B signal scan — signal_births + opportunities ─────
        # Runs after Phase D candidate scan in the 16:45 IST post-market slot.
        # Shadow-safe: writes only to market_behavior.db; never touches the
        # execution engine, signals, risk control, or position sizing path.
        from datetime import date as _oios_date
        _oios_scan_date = _oios_date.today().isoformat()
        _oios_regime = "unknown"
        if self._last_snapshot is not None:
            _snap_r = self._last_snapshot.regime
            _oios_regime = (
                _snap_r.value if hasattr(_snap_r, "value") else str(_snap_r)
            ) or "unknown"
        try:
            from oios.db.connection import get_connection as _oios_get_conn
            from oios.scanners import layer_1a as _oios_l1a
            from oios.scanners import layer_1b as _oios_l1b
            from oios.scanners.signal_writer import write_scan_results as _oios_write
            with _oios_get_conn() as _oios_conn:
                _oios_symbols = [
                    r[0] for r in _oios_conn.execute(
                        "SELECT symbol FROM universe_stocks WHERE is_active=1"
                    ).fetchall()
                ]
                try:
                    from oios.engine.archetype_registry import seed_archetype_versions as _oios_seed_av
                    _oios_av = _oios_seed_av(_oios_conn, _oios_scan_date)
                    if _oios_av:
                        log.info("[OIOS] archetype_versions seeded: %d", _oios_av)
                except Exception as _oios_av_exc:
                    log.warning("[OIOS] archetype_versions seed failed (non-critical): %s", _oios_av_exc)
                if _oios_symbols:
                    _oios_sector_map = dict(
                        _oios_conn.execute(
                            "SELECT symbol, sector FROM universe_stocks"
                        ).fetchall()
                    )
                    # Layer 1A — Confirmation DNA scanner
                    _oios_r1a = _oios_l1a.run_scan(
                        _oios_conn, _oios_symbols, _oios_scan_date, _oios_regime
                    )
                    _oios_w1a = _oios_write(
                        _oios_conn, _oios_r1a,
                        birth_ttl_days=10,
                        symbol_to_sector=_oios_sector_map,
                    )
                    # Layer 1B — Early Warning DNA scanner
                    _oios_r1b = _oios_l1b.run_scan(
                        _oios_conn, _oios_symbols, _oios_scan_date, _oios_regime
                    )
                    _oios_w1b = _oios_write(
                        _oios_conn, _oios_r1b,
                        birth_ttl_days=18,
                        symbol_to_sector=_oios_sector_map,
                    )
                    log.info(
                        "[OIOS] signal_births: 1A=%d 1B=%d  new_opps=%d  merged=%d  date=%s",
                        _oios_w1a["written"], _oios_w1b["written"],
                        _oios_w1a["new_opps"] + _oios_w1b["new_opps"],
                        _oios_w1a["merged"]   + _oios_w1b["merged"],
                        _oios_scan_date,
                    )
                else:
                    log.info("[OIOS] universe_stocks empty — signal scan skipped.")
        except Exception as _oios_scan_exc:
            log.warning("[OIOS] Signal scan failed (non-critical): %s", _oios_scan_exc)

        # ── OIOS Layer 1.5 sector conviction (consensus / capital flow / theme phase) ──
        # run_sector_conviction() was fully built but had no caller, so
        # sector_conviction_daily and theme_phase_history were permanently empty and the
        # Phase C readiness gates C-Ready-2/3 could never pass. Point-in-time backfill of
        # the last 35 sessions runs once (skips dates already present) so the Theme Phase
        # Engine's 30-row history guard is met; then one row per sector per day.
        try:
            from oios.db.connection import get_connection as _sc15_conn
            from oios.data.sector_conviction_writer import (
                backfill_sector_conviction as _sc15_backfill,
                run_sector_conviction as _sc15_run,
            )
            with _sc15_conn() as _sc15:
                _sc15_bf = _sc15_backfill(_sc15, _oios_scan_date, days=35)
                _sc15_res = _sc15_run(_sc15, _oios_scan_date, _oios_regime)
                log.info("[OIOS] sector conviction: backfilled_dates=%d sectors_today=%d",
                         _sc15_bf.get("dates", 0), len(_sc15_res))
        except Exception as _sc15_exc:
            log.warning("[OIOS] sector conviction failed (non-critical): %s", _sc15_exc)

        # ── OIOS ELE (Edge Lifecycle Engine) daily cycle ──────────────────────
        # Root-cause fix: run_ele_daily() (oios/engine/ele.py) was fully built,
        # tested, and already computes RE score + conviction + drives the
        # DISCOVERED→ACTIVE/WATCHING/INVALID state machine — but was never
        # invoked anywhere in the live pipeline. Every opportunity created by
        # the Layer 1A/1B scan above was therefore permanently stuck at
        # conviction_score=0.0 in DISCOVERED (confirmed on real production
        # data: 40/40 opportunities, 100% DISCOVERED, zero transitions ever).
        # Shadow-safe: reads/writes only market_behavior.db; never touches
        # execution, risk control, or the decision path.
        try:
            import json as _ele_json
            from oios.db.connection import get_connection as _ele_get_conn
            from oios.engine.ele import run_ele_daily as _ele_run_daily
            _ele_state_path = os.path.join("data", "oios", "ele_age_advance_state.json")
            _ele_last_advanced = None
            if os.path.exists(_ele_state_path):
                try:
                    with open(_ele_state_path, "r", encoding="utf-8") as _ele_f:
                        _ele_last_advanced = _ele_json.load(_ele_f).get("last_advanced_date")
                except (OSError, ValueError):
                    _ele_last_advanced = None
            with _ele_get_conn() as _ele_conn:
                # The MAS requires the trading calendar before any age/TTL math; it was
                # never populated, so signal ages were always 0 and DISCOVERED expiries
                # were a 999-day sentinel. Idempotent; repair only touches sentinel rows.
                from oios.db.calendar import ensure_trading_calendar as _ele_cal
                from oios.domain.opportunity_service import (
                    repair_unset_discovered_expiry as _ele_repair_expiry,
                )
                _ele_cal_res = _ele_cal(_ele_conn)
                _ele_fix = _ele_repair_expiry(_ele_conn)
                if _ele_fix.get("repaired") or _ele_fix.get("skipped"):
                    log.info("[OIOS][ELE] calendar=%s discovered-expiry repair=%s",
                             _ele_cal_res, _ele_fix)
                if _ele_last_advanced != _oios_scan_date:
                    # run_ele_daily() deliberately does NOT advance
                    # age_trading_days (its own docstring: "that is the
                    # caller's responsibility"). Advance once per real
                    # trading day only — guarded by the state file above
                    # so a same-day re-trigger of this method never
                    # double-advances age.
                    _ele_conn.execute("""
                        UPDATE opportunities SET age_trading_days = age_trading_days + 1
                        WHERE current_state IN ('DISCOVERED', 'ACTIVE', 'WATCHING')
                    """)
                    _ele_conn.commit()
                    os.makedirs(os.path.dirname(_ele_state_path), exist_ok=True)
                    with open(_ele_state_path, "w", encoding="utf-8") as _ele_f:
                        _ele_json.dump({"last_advanced_date": _oios_scan_date}, _ele_f)
                _ele_result = _ele_run_daily(_ele_conn, _oios_scan_date, _oios_regime)
                # MAS Table 7 nightly retroactive job: later prices / excursions / counterfactual class
                try:
                    from oios.engine.counterfactual_engine import run_nightly_retroactive_job as _ele_retro
                    _ele_dl = _ele_retro(_ele_conn, _oios_scan_date)
                    _ele_conn.commit()
                    log.info("[OIOS][decision_log] retroactive job: %s", _ele_dl)
                except Exception as _ele_dl_exc:
                    log.warning("[OIOS][decision_log] retroactive job failed (non-critical): %s", _ele_dl_exc)
                log.info(
                    "[OIOS][ELE] processed=%d activated=%d watching=%d invalidated=%d audit=%d",
                    _ele_result.opps_processed, _ele_result.opps_activated,
                    _ele_result.opps_watching, _ele_result.opps_invalidated,
                    _ele_result.opps_audit,
                )
            self._oios_fail_counts["ele_daily_cycle"] = 0
        except Exception as _ele_exc:
            log.warning("[OIOS][ELE] Daily ELE cycle failed (non-critical): %s", _ele_exc)
            self._oios_fail_counts["ele_daily_cycle"] = self._oios_fail_counts.get("ele_daily_cycle", 0) + 1

        # ── OIOS signal outcome resolution — measurement only ─────────────────
        # Runs after signal scan so new births exist before resolution.
        # Requires OHLCV data to be refreshed first (this slot is post-market).
        # Non-critical: failure does not affect trading engine or positions.
        # Isolation: reads signal_births + ohlcv_daily; writes only outcome
        # measurement columns; never touches DecisionEngine, CRE, OrderManager.
        try:
            from oios.db.connection import get_connection as _sor_get_conn
            from oios.engine.signal_outcome_tracker import run_daily_outcome_resolution as _sor_run
            with _sor_get_conn() as _sor_conn:
                _sor_result = _sor_run(_sor_conn)
                log.info(
                    "[OutcomeResolver] as_of=%s eligible=%d resolved=%d "
                    "pending=%d no_data=%d errors=%d",
                    _sor_result.get("as_of_date", "?"),
                    _sor_result.get("total", 0),
                    _sor_result.get("resolved", 0),
                    _sor_result.get("pending", 0),
                    _sor_result.get("no_data", 0),
                    _sor_result.get("errors", 0),
                )
            self._oios_fail_counts["signal_outcome_resolver"] = 0
        except Exception as _sor_exc:
            log.warning("[OutcomeResolver] Signal outcome resolution failed (non-critical): %s", _sor_exc)
            _sor_cnt = self._oios_fail_counts.get("signal_outcome_resolver", 0) + 1
            self._oios_fail_counts["signal_outcome_resolver"] = _sor_cnt

        # ── OIOS Phase E1 shadow engines + weekly Layer 4/6 analytics ─────────
        # cause_intelligence, propagation_engine, shadow_scorer, outcome_distributor and
        # adaptive_intelligence were fully built and tested but had no caller, so their
        # tables stayed empty. Their inputs (daily_events, signal outcomes, conviction)
        # now exist. All are shadow-only by contract: they write only their own tables
        # (cause_scores, propagation_*, shadow_cause_outcomes, archetype_outcome_distributions,
        # pending_adjustments) and never touch opportunities' scores, state, execution or risk.
        # Proposals in pending_adjustments stay PENDING for human approval (MAS governance).
        try:
            from oios.db.connection import get_connection as _e1_get_conn
            from oios.engine.cause_intelligence import run_cause_cycle as _e1_cause
            from oios.engine.propagation_engine import run_propagation_cycle as _e1_prop
            from oios.engine.shadow_scorer import run_shadow_scoring_cycle as _e1_shadow
            with _e1_get_conn() as _e1:
                _e1_c = _e1_cause(_e1, _oios_scan_date)
                _e1_p = _e1_prop(_e1, _oios_scan_date)
                _e1_s = _e1_shadow(_e1, _oios_scan_date)
                _e1.commit()
                log.info("[OIOS][E1] causes=%s propagation=%s shadow=%s", _e1_c, _e1_p, _e1_s)
                _e1_dist_empty = _e1.execute(
                    "SELECT COUNT(*) FROM archetype_outcome_distributions").fetchone()[0] == 0
                if _e1_dist_empty or _oios_date.fromisoformat(_oios_scan_date).weekday() == 4:
                    from oios.engine.outcome_distributor import run_weekly_distribution_update as _e1_dist
                    from oios.engine.adaptive_intelligence import run_adaptive_cycle as _e1_adapt
                    _e1_d = _e1_dist(_e1, _oios_scan_date)
                    _e1_a = _e1_adapt(_e1, _oios_scan_date)
                    _e1.commit()
                    log.info("[OIOS][L4/L6] distributions_updated=%s adaptive=%s", _e1_d, _e1_a)
            self._oios_fail_counts["e1_shadow_cycle"] = 0
        except Exception as _e1_exc:
            log.warning("[OIOS][E1] shadow cycle failed (non-critical): %s", _e1_exc)
            self._oios_fail_counts["e1_shadow_cycle"] = self._oios_fail_counts.get("e1_shadow_cycle", 0) + 1

        # ── Mover Discovery V3 — read-only shadow (observation layer) ─────────
        # Runs AFTER existing Phase D scanner and OIOS refresh complete.
        # NEVER modifies CandidateStore, DecisionEngine, RiskControl, or
        # ExecutionEngine.  Appends to data/logs/mover_discovery_v3_shadow.jsonl.
        # Controlled by MOVER_DISCOVERY_V3_SHADOW_MODE in config.py (default OFF).
        try:
            from config import MOVER_DISCOVERY_V3_SHADOW_MODE as _v3_shadow_on
            if _v3_shadow_on:
                _v3_t0 = time.monotonic()
                from opportunity_engine.mover_discovery_v3_shadow_runner import (
                    run_phase_d_v3_shadow as _run_v3_shadow,
                )
                _v3_result = _run_v3_shadow()
                _v3_ms = round((time.monotonic() - _v3_t0) * 1000, 1)
                log.info(
                    "[V3Shadow] Phase D shadow complete: success=%s up=%d down=%d "
                    "overlap=%d v3_only=%d v3_shadow_duration_ms=%.1f",
                    _v3_result.get("success"),
                    _v3_result.get("v3_up_count", 0),
                    _v3_result.get("v3_down_count", 0),
                    _v3_result.get("total_overlap", 0),
                    _v3_result.get("v3_only_candidates", 0),
                    _v3_ms,
                )
            else:
                log.debug("[V3Shadow] MOVER_DISCOVERY_V3_SHADOW_MODE=False — skipped.")
        except Exception as _v3_exc:
            log.warning(
                "[V3Shadow] Phase D shadow failed — production unaffected: %s", _v3_exc
            )

        # NSE publishes next year's trading holidays late in the year; pick them up
        # automatically (no-op until October, and once the next year is covered).
        try:
            from data_integrity.nse_holiday_sync import sync_nse_holidays
            _nh = sync_nse_holidays()
            if _nh.get("status") not in ("NOT_NEEDED", "NOTHING_NEW"):
                log.info("[NSEHolidays] %s", _nh)
        except Exception as _nh_exc:
            log.warning("[NSEHolidays] sync failed (non-critical): %s", _nh_exc)

        # Pipeline health: detect silently broken data/learning links, repair
        # missing price bars, alert on change. Runs after the OHLCV refresh and
        # V3 shadow above, so it judges the state this scan just produced.
        try:
            from analysis.pipeline_health_monitor import run_pipeline_health_check
            _ph = run_pipeline_health_check(
                holdings_audit=getattr(self.order_manager, "audit_untracked_holdings", None))
            log.info("[PipelineHealth] overall=%s issues=%s repaired_rows=%s",
                     _ph.get("overall"), _ph.get("issues"), _ph.get("repaired_rows"))
        except Exception as _ph_exc:
            log.warning("[PipelineHealth] check failed (non-critical): %s", _ph_exc)

        # Self-retraining market risk model: refresh 19 years of index/VIX history, refit,
        # forecast the next sessions' volatility, score earlier forecasts. Read-only research.
        try:
            from research_governance.risk_model import run_daily as _rm_run
            _rm = _rm_run()
            log.info("[RiskModel] %s", {k: _rm.get(k) for k in ("asof", "state", "percentile", "expected_daily_vol_pct",
                                                             "trusted", "live_ic", "scored", "status")})
        except Exception as _rm_exc:
            log.warning("[RiskModel] failed (non-critical): %s", _rm_exc)

        # Selection audit follow-up: log what the legacy and v2 rankings (and KDA's BUYs) would have bought,
        # scored by the shadow bench at 5 and 20 sessions. Read-only research.
        try:
            from shadow_bench.candidate_rank_bench import run_daily as _rb_run
            _rb_run()
        except Exception as _rb_exc:
            log.warning("[RankBench] failed (non-critical): %s", _rb_exc)

        # KDA re-judges every open position on the day's close: hold while its thesis stands, exit when broken.
        # Acts only when config.KDA_POSITION_AUTHORITY is "live"; otherwise recorded and compared in shadow.
        try:
            from knowledge_authority.position_review import run_daily as _kr_run
            _kr = _kr_run(self.order_manager.get_open_orders())
            log.info("[KDAReview] authority=%s reviewed=%s suspended=%s forward_test=%s", _kr.get("authority"),
                     _kr.get("reviewed"), _kr.get("suspended"), _kr.get("forward_test"))
        except Exception as _kr_exc:
            log.warning("[KDAReview] failed (non-critical): %s", _kr_exc)

        # Regime probability model scored against what the market then did (read-only).
        try:
            from research_governance.regime_model_check import run_daily as _rm_run
            _rm_run()
        except Exception as _rm_exc:
            log.warning("[RegimeModelCheck] failed (non-critical): %s", _rm_exc)

        # Real replay of each equity setup on price history, read by the StrategyLab backtest gate.
        try:
            from strategy_lab.real_replay import run_daily as _rr_run
            _rr = _rr_run()
            if _rr.get("results"):
                log.info("[RealReplay] verdicts: %s", {k: v["verdict"] for k, v in _rr["results"].items()})
        except Exception as _rr_exc:
            log.warning("[RealReplay] failed (non-critical): %s", _rr_exc)

    def _run_options_iv_snapshot(self) -> None:
        """DTA-OPTIONS-IV-001: after the close, log the ATM straddle and implied vol of a liquid F&O set
        and resolve matured snapshots. Read-only research; background thread; one chain call per 3 s
        (about 2 minutes); never raises, never touches orders."""
        from config import is_nse_holiday
        if datetime.now().weekday() >= 5 or is_nse_holiday():
            return
        import threading as _thr
        if getattr(self, "_options_iv_running", False):
            return
        self._options_iv_running = True

        def _job():
            try:
                from data_feeds import get_feed_manager as _gfm
                from options_iv_research import logger as _iv
                log.info("[OptionsIV] snapshot %s", _iv.run_daily_snapshot(_gfm().dhan))
                log.info("[OptionsIV] resolve %s | %s", _iv.resolve_matured(), _iv.summary())
            except Exception as _iv_exc:
                log.warning("[OptionsIV] job failed (non-critical): %s", _iv_exc)
            finally:
                self._options_iv_running = False

        _thr.Thread(target=_job, daemon=True, name="OptionsIVSnapshot").start()

    def _run_intraday_topup(self) -> None:
        """DTA-INTRADAY-RESEARCH-001: after the close, append new 5-minute bars to the isolated
        research store (data/intraday_5m.db). Background thread, 25-minute cap, never raises,
        never touches orders. Scheduled once a day at 17:25 IST."""
        from config import is_nse_holiday
        if datetime.now().weekday() >= 5 or is_nse_holiday():
            return
        import threading as _thr
        if getattr(self, "_intraday_topup_running", False):
            return
        self._intraday_topup_running = True

        def _job():
            try:
                import time as _t
                from scripts.seed_intraday_5m_001 import main as _seed
                _stats = _seed(max_minutes=25)
                log.info("[IntradayStore] top-up %s", _stats)
            except Exception as _it_exc:
                log.warning("[IntradayStore] top-up failed (non-critical): %s", _it_exc)
            try:
                from positional_research.momentum_book import run_daily as _mom_run
                log.info("[MomentumBook] %s", _mom_run())
            except Exception as _mb_exc:
                log.warning("[MomentumBook] failed (non-critical): %s", _mb_exc)
            finally:
                self._intraday_topup_running = False

        _thr.Thread(target=_job, daemon=True, name="IntradayTopUp").start()

    def _run_selection_engine_daily(self) -> None:
        """DTA-SELECTION-ENGINE-001: refit if due, build today's ranks / pool / 5-5, score finished
        days, update side allocation and gate. Idempotent; runs in a background thread because a
        full run takes about a minute. Scheduled at 08:20 (build) and 16:55 (score)."""
        from config import is_nse_holiday
        if datetime.now().weekday() >= 5 or is_nse_holiday():
            return
        import threading as _thr
        if getattr(self, "_selection_engine_running", False):
            return
        self._selection_engine_running = True

        def _job():
            try:
                from selection_engine.engine import run_daily
                res = run_daily()
                log.info("[SelectionEngine] bars_through=%s ranks=%s scored=%s allocation=%s error=%s",
                         res.get("bars_through"), (res.get("ranks") or {}).get("trade_date"),
                         res.get("scored"), res.get("allocation"), res.get("error"))
            except Exception as _se_exc:
                log.warning("[SelectionEngine] daily run failed (non-critical): %s", _se_exc)
            try:
                # The momentum sleeve reads ranks written by the 17:25 job; refresh them here too so a
                # deploy or a failed evening run never leaves the sleeve without ranks for the day.
                from positional_research import momentum_book as _mb
                _C, _V = _mb.load_panel()
                _rec = _mb.write_latest_ranks(_C, _V, _mb._step_counter(_C))
                log.info("[MomentumSleeve] ranks refreshed as_of=%s names=%s", (_rec or {}).get("as_of"),
                         len((_rec or {}).get("names", [])))
            except Exception as _mr_exc:
                log.warning("[MomentumSleeve] rank refresh failed (non-critical): %s", _mr_exc)
            finally:
                self._selection_engine_running = False

        _thr.Thread(target=_job, daemon=True, name="SelectionEngineDaily").start()

    def _do_selection_engine_exit(self) -> None:
        """DTA-SELECTION-ENGINE-001: time exit for the engine's intraday positions at 14:00 IST.
        The evidenced window is entry 10:00 to exit 14:00; the 15:05 square-off remains the backstop."""
        from config import is_nse_holiday
        if is_nse_holiday():
            return
        try:
            from selection_engine import settings as _se_cfg
            from selection_engine.live import latest_price as _se_price
            _engine_pos = [o for o in self.order_manager.get_open_orders()
                           if getattr(o, "strategy", "") == _se_cfg.STRATEGY_NAME]
            for rec in _engine_pos:
                _ltp_se = _se_price(rec.symbol)
                if _ltp_se is None:
                    _ltp_se = rec.entry_price
                    log.warning("[SelectionEngine] no live price for %s; booking the exit at entry price.", rec.symbol)
                if self.order_manager.close_position(rec.order_id, _ltp_se, reason="SELECTION_ENGINE_TIME_EXIT"):
                    log.info("[SelectionEngine] Time exit %s %s @ %.2f", rec.direction, rec.symbol, _ltp_se)
                else:
                    log.error("[SelectionEngine] Time exit FAILED for %s — the 15:05 square-off will retry.", rec.symbol)
        except Exception as _se_exit_exc:
            log.warning("[SelectionEngine] time exit failed (non-critical): %s", _se_exit_exc)

    def _run_premarket_refiner(self) -> None:
        """
        Phase G — Pre-market refinement.  Scheduled at 08:45 IST.
        Applies overnight gap / conviction-decay re-scoring to prepared candidates.
        Skipped if USE_PREMARKET_REFINEMENT is False or candidate store is stale.
        """
        _ran_ok = False
        try:
            from config import USE_PREMARKET_REFINEMENT
            if not USE_PREMARKET_REFINEMENT:
                log.info("[Orchestrator] Premarket refiner disabled (USE_PREMARKET_REFINEMENT=False).")
                _ran_ok = True
                return
            from config import is_nse_holiday
            if is_nse_holiday():
                log.info("[Orchestrator] NSE HOLIDAY — premarket refiner skipped.")
                _ran_ok = True
                return
            log.info("[Orchestrator] 08:45 IST — starting Phase G premarket refiner.")
            from opportunity_engine.premarket_refiner import run_premarket_refinement
            run_premarket_refinement()
            _ran_ok = True
        except ImportError:
            # Phase G module not yet implemented — silently skip
            log.info("[Orchestrator] Phase G premarket_refiner not yet implemented — skipping.")
            _ran_ok = True
        except Exception as exc:
            log.error("[Orchestrator] Premarket refiner crashed: %s", exc, exc_info=True)
        finally:
            # Always emit a ct_event so the dashboard knows this slot was serviced
            try:
                self.bus.publish(SystemEvent(
                    event_type=EventType.PREMARKET_REFINER_RUN,
                    source_agent="PremarketRefiner",
                    payload={"ok": _ran_ok, "ts": datetime.now().isoformat()},
                ))
            except Exception:
                pass

        # ── Observability: PremarketReadinessAudit ────────────────────────
        try:
            import json as _json_pmra
            from pathlib import Path as _Path_pmra
            from datetime import datetime as _dt_pmra, date as _date_pmra
            _pmra_path = _Path_pmra("data/daily_candidates.json")
            _pmra_today = _date_pmra.today().isoformat()
            _pmra_n = 0
            _pmra_fresh = False
            _pmra_refined_at = None
            if _pmra_path.exists():
                try:
                    _pmra_data = _json_pmra.loads(_pmra_path.read_text(encoding="utf-8"))
                    _pmra_n = len(_pmra_data.get("candidates", []))
                    _pmra_mtime = _pmra_path.stat().st_mtime
                    _pmra_fresh = _date_pmra.fromtimestamp(_pmra_mtime).isoformat() == _pmra_today
                    _pmra_refined_at = _pmra_data.get("refined_at") or _pmra_data.get("prepared_at")
                except Exception:
                    pass
            log.info(
                "[PremarketReadinessAudit] date=%s candidates=%d fresh=%s refined_at=%s",
                _pmra_today, _pmra_n, _pmra_fresh, _pmra_refined_at or "UNKNOWN",
            )
        except Exception as _pmra_exc:
            log.debug("[PremarketReadinessAudit] skipped: %s", _pmra_exc)

        # ── Pre-Market Configuration Integrity Audit ────────────────────────────
        try:
            from utils.deployment_integrity_auditor import emit_deployment_integrity_audit as _dia
            _dia(context="premarket")
        except Exception as _dia_exc:
            log.debug("[DeploymentIntegrityAudit] premarket skipped: %s", _dia_exc)

    # ── Fix 1: Intraday expired-candidate refresh ─────────────────────────────

    def _run_intraday_refresh(self, label: str = "intraday") -> None:
        """
        Fix 1 — Mid-session refresh of expired prepared candidates.
        Scheduled at 11:30 IST and 13:30 IST.

        Fetches current LTPs for all 65 prepared candidates (expired + valid).
        Candidates whose price is still within ±5% of their stored base_ltp
        have their valid_until_utc extended by 4 hours.

        Runs only on market days; safely skips on NSE holidays.
        Never modifies RSI/ATR/S&R levels — only extends TTL for structurally
        unchanged setups so they remain in the prepared pool until session end.
        """
        _ret_scheduled  = datetime.now().strftime("%H:%M:%S")
        _ret_triggered  = False
        _ret_skipped    = False
        _ret_skip_reason = "NOT_REACHED"
        try:
            from config import is_nse_holiday
            if is_nse_holiday():
                _ret_skipped, _ret_skip_reason = True, "NSE_HOLIDAY"
                log.info(
                    "[RefreshExecutionTrace] scheduled_time=%s actual_time=%s "
                    "triggered=False skipped=True reason=NSE_HOLIDAY label=%s",
                    _ret_scheduled, _ret_scheduled, label,
                )
                return
            if not self._is_market_session():
                _ret_skipped, _ret_skip_reason = True, "OUTSIDE_MARKET_HOURS"
                log.info(
                    "[RefreshExecutionTrace] scheduled_time=%s actual_time=%s "
                    "triggered=False skipped=True reason=OUTSIDE_MARKET_HOURS label=%s",
                    _ret_scheduled, _ret_scheduled, label,
                )
                log.debug("[IntradayRefresh] Outside market hours — skipped (%s).", label)
                return

            from opportunity_engine.candidate_store import CandidateStore, STORE_FILE
            import json

            if not STORE_FILE.exists():
                _ret_skipped, _ret_skip_reason = True, "NO_STORE_FILE"
                log.info(
                    "[RefreshExecutionTrace] scheduled_time=%s actual_time=%s "
                    "triggered=False skipped=True reason=NO_STORE_FILE label=%s",
                    _ret_scheduled, _ret_scheduled, label,
                )
                log.debug("[IntradayRefresh] No store file — skipped (%s).", label)
                return

            payload   = json.loads(STORE_FILE.read_text(encoding="utf-8"))
            candidates = payload.get("candidates", [])
            all_syms  = [c["symbol"] for c in candidates if c.get("symbol")]
            if not all_syms:
                _ret_skipped, _ret_skip_reason = True, "NO_CANDIDATES"
                log.info(
                    "[RefreshExecutionTrace] scheduled_time=%s actual_time=%s "
                    "triggered=False skipped=True reason=NO_CANDIDATES label=%s",
                    _ret_scheduled, _ret_scheduled, label,
                )
                return

            # Count stale before refresh
            from datetime import timezone as _tz
            _now_utc = datetime.now(_tz.utc)

            def _count_stale(cands: list) -> int:
                total = 0
                for _c in cands:
                    vu = _c.get("valid_until_utc") or ""
                    if not vu:
                        continue
                    try:
                        if datetime.fromisoformat(vu.replace("Z", "+00:00")) < _now_utc:
                            total += 1
                    except Exception:
                        pass
                return total

            _stale_before = _count_stale(candidates)

            _ret_triggered = True
            _ret_actual    = datetime.now().strftime("%H:%M:%S")
            log.info(
                "[RefreshExecutionTrace] scheduled_time=%s actual_time=%s "
                "triggered=True skipped=False reason=OK label=%s "
                "candidates_total=%d stale_before=%d",
                _ret_scheduled, _ret_actual, label, len(candidates), _stale_before,
            )
            log.info("[IntradayRefresh] %s — fetching LTPs for %d prepared candidates...",
                     label, len(all_syms))

            try:
                from data_feeds import get_feed_manager
                feed = get_feed_manager()
                ns_syms = [f"{s}.NS" for s in all_syms]
                quotes  = feed.get_multiple_quotes(ns_syms)
                prices: dict = {}
                for ns_sym, q in quotes.items():
                    bare = ns_sym.replace(".NS", "")
                    if q is not None and hasattr(q, "ltp") and q.ltp and q.ltp > 0:
                        prices[bare] = float(q.ltp)
            except Exception as exc:
                log.warning("[IntradayRefresh] LTP fetch failed: %s — refresh aborted.", exc)
                log.info(
                    "[RefreshCandidateAudit] label=%s candidates_examined=%d "
                    "candidates_refreshed=0 candidates_skipped=%d "
                    "expired_before_refresh=%d failure_reason=LTP_FETCH_FAILED",
                    label, len(candidates), len(candidates), _stale_before,
                )
                log.info(
                    "[RefreshSummary] refresh_runs=1 total_candidates_refreshed=0 "
                    "stale_before=%d stale_after=%d dominant_reason=LTP_FETCH_FAILED",
                    _stale_before, _stale_before,
                )
                return

            extended = CandidateStore.refresh_expired(prices, extend_hours=4.0)

            # Recount stale after refresh
            _payload_after = json.loads(STORE_FILE.read_text(encoding="utf-8"))
            _cands_after   = _payload_after.get("candidates", [])
            _stale_after   = _count_stale(_cands_after)
            _prices_found  = sum(1 for s in all_syms if s in prices)
            _skipped_count = len(all_syms) - _prices_found

            log.info(
                "[RefreshCandidateAudit] label=%s candidates_examined=%d "
                "candidates_refreshed=%d candidates_skipped=%d "
                "expired_before_refresh=%d prices_found=%d prices_missing=%d",
                label, len(candidates), extended, _skipped_count,
                _stale_before, _prices_found, _skipped_count,
            )
            log.info(
                "[RefreshSummary] refresh_runs=1 total_candidates_refreshed=%d "
                "stale_before=%d stale_after=%d dominant_reason=%s",
                extended, _stale_before, _stale_after,
                "TTL_EXTENDED" if extended > 0 else
                ("NO_PRICES" if _prices_found == 0 else "PRICE_DRIFT_EXCEEDED"),
            )

            log.info("[IntradayRefresh] %s complete — %d/%d expired candidates revived.",
                     label, extended, len(all_syms))

        except Exception as exc:
            log.error("[IntradayRefresh] %s crashed: %s", label, exc, exc_info=True)
            if not _ret_triggered:
                log.info(
                    "[RefreshExecutionTrace] scheduled_time=%s actual_time=%s "
                    "triggered=False skipped=True reason=EXCEPTION label=%s error=%s",
                    _ret_scheduled, datetime.now().strftime("%H:%M:%S"), label, exc,
                )

    # ── Fix 7: Weekly nifty500_universe.json rebuild ──────────────────────────

    def _check_scanner_events(self) -> None:
        """
        V2 — Poll for pending event-driven mini rescan requests from equity_scanner_ai.
        Called every 5 minutes by the position-monitor slot during market hours.

        Handles the event by running _run_intraday_refresh() which re-fetches
        LTPs and extends TTL for structurally unchanged candidates.
        Trigger events: POOL_EXHAUSTION, REGIME_TRANSITION, BREADTH_COLLAPSE,
        VIX_SURGE, EXPLORATION_STARVATION.
        """
        try:
            from opportunity_engine.equity_scanner_ai import get_pending_mini_rescan
            event = get_pending_mini_rescan()
            if not event:
                return
            reason   = event.get("reason", "UNKNOWN")
            priority = event.get("priority", "NORMAL")
            log.info(
                "[ScannerEvent] Mini rescan requested: %s priority=%s — running intraday refresh.",
                reason, priority,
            )
            label = f"event_{reason.split(':')[0].lower()}"
            self._run_intraday_refresh(label=label)
        except Exception as exc:
            log.debug("[ScannerEvent] Poll failed: %s", exc)

    def _run_weekly_universe_rebuild(self) -> None:
        """
        Rebuild nifty500_universe.json daily at 16:15 IST (post-market).
        Writing runs every trading day so the evening candidate scan always
        uses the freshest symbol set. NSE direct is unreachable from the VPS
        (Akamai block); _write_universe_json() now tries a liquidity-filtered
        ~500-symbol universe sourced from Dhan's security master + real ADV
        (DTA-UNIVERSE-EXPANSION-001), falling back to the original embedded
        230-symbol list on any failure. Either way the subsequent post-market
        scan at 16:45 scores all symbols against today's closing prices
        instead of stale data.

        Guard: skips NSE holidays and files less than 20 hours old.
        """
        try:
            from config import is_nse_holiday
            if is_nse_holiday():
                log.info("[UniverseRebuild] NSE HOLIDAY — universe rebuild skipped.")
                return

            import time as _time
            from pathlib import Path as _Path
            _universe_file = _Path(__file__).parent.parent / "data" / "nifty500_universe.json"
            if _universe_file.exists():
                age_h = (_time.time() - _universe_file.stat().st_mtime) / 3600.0
                if age_h < 20.0:
                    log.info("[UniverseRebuild] nifty500_universe.json is only %.1fh old — skipping.", age_h)
                    return

            log.info("[UniverseRebuild] 16:15 — rebuilding universe (liquid broad-market, embedded fallback)...")
            from opportunity_engine.market_scanner import _write_universe_json
            success = _write_universe_json()
            if success:
                log.info("[UniverseRebuild] Universe rebuild complete — nifty500_universe.json written.")
            else:
                log.warning("[UniverseRebuild] Universe write failed — previous file retained.")

            # DTA-UNIVERSE-FRESHNESS-001: bounded rotating refresh of currently-
            # excluded broad-market symbols (so a stale/invisible symbol can be
            # rediscovered) + sync universe_stocks.is_active to this file's
            # membership (removes stale/legacy/ETF entries). Non-fatal, runs
            # only after a successful rebuild so reconciliation reflects
            # today's real file, not a stale one.
            if success:
                try:
                    from predictive_gap.universe_refresh_engine import run_daily_universe_refresh_cycle
                    _refresh_result = run_daily_universe_refresh_cycle()
                    log.info("[UniverseRefresh] cycle result: %s", _refresh_result)
                except Exception as _ur_exc:
                    log.warning("[UniverseRefresh] cycle failed, non-fatal: %s", _ur_exc)
        except Exception as exc:
            log.error("[UniverseRebuild] Crashed: %s", exc, exc_info=True)

    def _eod_status_today(self) -> Dict[str, Any]:
        """
        DTA-EOD-SAME-DAY-RETRY-001: read-only, always-fresh-from-disk check of
        today's EOD status (never trusts in-memory cache, since a container
        restart resets that but not the file). Returns {} if the file is
        missing/corrupt/stale (a different day) — callers treat that as
        "not completed yet".
        """
        from pathlib import Path as _EodPath
        import json as _eod_json
        try:
            _f = _EodPath("data/eod_status.json")
            if not _f.exists():
                return {}
            _d = _eod_json.loads(_f.read_text(encoding="utf-8"))
            if _d.get("last_eod_date") != datetime.now().strftime("%Y-%m-%d"):
                return {}
            return _d
        except Exception:
            return {}


    def _do_eod_learning(self):
        """Internal — runs inside the LearningEngine worker thread."""
        # DTA-EOD-RETRY-001: guard tracks STARTED vs COMPLETED (not just a date)
        # so a freeze/crash mid-pipeline leaves the day retryable instead of
        # permanently marked done. D-017 + D8-003 SOB: guard survives container
        # restart via disk persistence — in-memory state resets on restart, so
        # always consult disk first.
        from pathlib import Path as _EodPath
        import json as _eod_json
        _EOD_STATUS_FILE = _EodPath("data/eod_status.json")
        _today = datetime.now().strftime("%Y-%m-%d")

        def _write_eod_status(_status: str) -> None:
            """D9-010: atomic fsync write — survives process kill between write
            and flush. started_at is preserved from the STARTED write when completing;
            completed_at is only ever set on the COMPLETED write (never carried
            over stale from a prior day)."""
            try:
                import os as _eod_os
                import tempfile as _eod_tmp
                _EOD_STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
                _prev = getattr(self, "_eod_status_cache", {}) or {}
                _same_day_prev = _prev if _prev.get("last_eod_date") == _today else {}
                _payload = {
                    "last_eod_date": _today,
                    "status": _status,
                    "started_at": _same_day_prev.get("started_at") or datetime.now().isoformat(),
                    "completed_at": datetime.now().isoformat() if _status == "COMPLETED" else None,
                }
                _content = _eod_json.dumps(_payload, indent=2)
                _fd, _tmp = _eod_tmp.mkstemp(
                    dir=str(_EOD_STATUS_FILE.parent), prefix=".eod_status_", suffix=".tmp"
                )
                try:
                    with _eod_os.fdopen(_fd, "w", encoding="utf-8") as _fh:
                        _fh.write(_content)
                        _fh.flush()
                        _eod_os.fsync(_fh.fileno())
                    _eod_os.replace(_tmp, str(_EOD_STATUS_FILE))
                except Exception:
                    try:
                        _eod_os.unlink(_tmp)
                    except OSError:
                        pass
                    raise
                self._eod_status_cache = _payload
                self._last_eod_date = _today
            except Exception as _pe:
                log.error(
                    "[EOD] Could not persist EOD status (%s) to disk: %s  "
                    "— in-memory guard active for current process only.",
                    _status, _pe,
                )

        if getattr(self, "_eod_status_cache", None) is None:
            try:
                if _EOD_STATUS_FILE.exists():
                    self._eod_status_cache = _eod_json.loads(
                        _EOD_STATUS_FILE.read_text(encoding="utf-8")
                    )
                else:
                    self._eod_status_cache = {}
            except Exception as _le:
                log.warning("[EOD] Could not load EOD status file: %s", _le)
                self._eod_status_cache = {}

        _cached = self._eod_status_cache or {}
        if _cached.get("last_eod_date") == _today:
            if _cached.get("status") == "COMPLETED":
                log.info("[EOD] Duplicate guard: already completed EOD learning for %s — skipping.", _today)
                return
            log.warning(
                "[EOD] Previous attempt for %s did not complete (status=%s, started_at=%s) — "
                "retrying full pipeline now.",
                _today, _cached.get("status", "UNKNOWN"), _cached.get("started_at", "?"),
            )

        _write_eod_status("STARTED")
        log.info("── Layer 10: EOD Learning ──")
        # ── DTA-038: Generate EOD self-audit report ───────────────────
        try:
            from audit.dta038_manager import get_dta038_manager as _get_dta038
            _get_dta038().generate_eod_report(date_str=_today)
        except Exception as _dta_eod_exc:
            log.debug("[DTA038] eod_report hook error: %s", _dta_eod_exc)
        # ─────────────────────────────────────────────────────────────
        # K-003: take a snapshot of today's signals then reset for next session
        _eod_todays_signals = list(getattr(self, "_todays_signals", []))
        self._todays_signals = []
        trades = list(self.trade_monitor.get_closed_trades())

        # Recover any trades closed before a mid-day restart (not in in-memory
        # list because TradeMonitor._closed_orders is cleared on each startup).
        # Read today's CLOSE rows from the paper trade CSV and merge them in.
        _seen_oids = {t.order_id for t in trades}
        # ── LEARNING CLASSIFICATION INVARIANT ─────────────────────────────────
        # Every exit reason that exists in this system MUST be classified before
        # it is allowed to enter (or be blocked from) the learning pipeline.
        #
        # Classification rule — ask these three questions for every new reason:
        #
        #   (A) Strategy decision?    → INCLUDE  (real price, real outcome)
        #   (B) System intervention?  → EXCLUDE  (not a strategy outcome)
        #   (C) Data repair?          → EXCLUDE  (corrupted or synthetic data)
        #
        # WHY: Silent misclassification → AI learns wrong behaviour → all
        # downstream metrics degrade without any visible error. There is no
        # safety net below this filter.
        #
        # Current classification:
        #
        #   INCLUDE (A — strategy decisions at real market price):
        #     close_target    — target hit
        #     close_sl        — stop-loss hit
        #     adaptive_exit   — EARLY_LOSS / TIME_STALE / TIME_CAP exits
        #
        #   EXCLUDE (B — system intervention, price may be synthetic):
        #     emergency_close     — system halt; exit recorded @ entry_price (pnl=0)
        #     close_emergency     — TradeMonitor MAE guard; risk-engine intervened
        #     SESSION_EXPIRED     — broker auto-squared MIS position at EOD
        #     SESSION_EXPIRED_EXTENDED — same, for extended carry positions
        #     REPLACEMENT         — smart-swap leg; not a standalone trade decision
        #
        #   EXCLUDE (C — data repair):
        #     SYSTEM_CLEANUP      — cleanup_stale_opens.py manual repair
        #
        #   PENDING CLASSIFICATION (wired up = reclassify):
        #     close_eod  — currently dead code (nothing dispatches it).
        #                  If wired as strategy max-hold at real LTP → (A) INCLUDE
        #                  If wired as forced 15:30 system flatten     → (B) EXCLUDE
        # ──────────────────────────────────────────────────────────────────────
        _skip_reasons = {
            # (B) system interventions — synthetic or broker-forced exits
            # NOTE: SESSION_EXPIRED / SESSION_EXPIRED_EXTENDED are excluded here
            # because they have two sub-cases handled below:
            #   pnl == 0  → no real LTP obtained → skip (synthetic exit, no signal)
            #   pnl != 0  → real LTP fetched     → INCLUDE (genuine carry-limit outcome)
            "REPLACEMENT",
            "emergency_close",         # system halt → exit @ entry_price (synthetic pnl)
            "close_emergency",         # TradeMonitor MAE — risk-engine intervention
            "ORPHAN_CLOSE",            # closed before first monitoring cycle (never had live LTP)
            "EOD_CLOSE",               # forced end-of-day flatten (currently dead code; exclude until wired)
            # (C) data repair / journal housekeeping
            "SYSTEM_CLEANUP",
            "SESSION_EXPIRED_DEEP_ORPHAN",  # Pass 1.9: old SIM_ record expired at restart
            "PAPER_MODE_ARTIFACT",          # ORJ-001: historical SIM_ paper record reconciled
        }
        _session_expired_reasons = {"SESSION_EXPIRED", "SESSION_EXPIRED_EXTENDED"}
        try:
            import csv as _csv
            from execution_engine.order_manager import PAPER_TRADE_LOG
            _today = datetime.now().strftime("%Y-%m-%d")
            if os.path.exists(PAPER_TRADE_LOG):
                with open(PAPER_TRADE_LOG, newline="", encoding="utf-8") as _fh:
                    for _row in _csv.DictReader(_fh):
                        if not _row.get("timestamp", "").startswith(_today):
                            continue
                        if _row.get("event", "").upper() != "CLOSE":
                            continue
                        _oid = _row.get("order_id", "").strip()
                        if not _oid or _oid in _seen_oids:
                            continue
                        _reason = _row.get("reason", "")
                        if _reason in _skip_reasons:
                            continue
                        # SESSION_EXPIRED with real LTP → include in learning.
                        # SESSION_EXPIRED with pnl=0    → skip (no real price data).
                        if _reason in _session_expired_reasons:
                            try:
                                _se_pnl = float(_row.get("pnl", 0) or 0)
                            except (ValueError, TypeError):
                                _se_pnl = 0.0
                            if _se_pnl == 0.0:
                                log.info(
                                    "[LearningSkip] SESSION_EXPIRED skipped (zero pnl): "
                                    "%s %s strategy=%s",
                                    _row.get("symbol", ""), _oid, _row.get("strategy", ""),
                                )
                                continue  # synthetic ₹0 exit — no signal value
                            log.info(
                                "[LearningInclude] SESSION_EXPIRED accepted (real pnl): "
                                "%s %s strategy=%s pnl=₹%+.0f",
                                _row.get("symbol", ""), _oid, _row.get("strategy", ""), _se_pnl,
                            )
                        try:
                            _entry = float(_row.get("entry_price", 0) or 0)
                            _exit  = float(_row.get("exit_price",  0) or 0)
                            _qty   = int(float(_row.get("quantity",  1) or 1))
                            _pnl   = float(_row.get("pnl", 0) or 0)
                            _sl    = float(_row.get("stop_loss", 0) or 0)
                            _r_risk = abs(_entry - _sl) if _sl else 1.0
                            _r_mult = _pnl / (_r_risk * _qty) if _r_risk * _qty else 0.0
                            from execution_engine.order_manager import OrderRecord
                            _rec = OrderRecord(
                                order_id    = _oid,
                                symbol      = _row.get("symbol", ""),
                                direction   = _row.get("direction", "BUY"),
                                quantity    = _qty,
                                entry_price = _entry,
                                stop_loss   = _sl,
                                target      = float(_row.get("target", 0) or 0),
                                strategy    = _row.get("strategy", ""),
                                status      = "closed",
                                order_type  = "MARKET",
                                placed_at   = datetime.now(),
                            )
                            _rec.pnl        = _pnl
                            _rec.r_multiple = _r_mult
                            _seen_oids.add(_oid)
                            trades.append(_rec)
                            log.info(
                                "[EOD-Learn] Recovered CSV-closed trade: %s %s pnl=₹%s",
                                _oid, _row.get("symbol", ""), f"{_pnl:+,.0f}",
                            )
                        except Exception as _row_exc:
                            log.debug("[EOD-Learn] Skipping malformed close row %s: %s",
                                      _oid, _row_exc)
        except Exception as _csv_exc:
            log.warning("[EOD-Learn] Could not recover CSV trades: %s", _csv_exc)

        # DTA-EOD-LIVE-JOURNAL-RECOVERY-001: the CSV recovery above only
        # covers PAPER-mode trades for today. In LIVE mode, real closes are
        # in data/live/live_orders.jsonl, not paper_trades.csv -- recover any
        # CLOSE event (any date) not yet fed into learning, restart-safe via
        # a persisted processed-id set.
        try:
            from learning_system.live_journal_trade_recovery import recover_missed_closed_trades
            _recovered = recover_missed_closed_trades(_seen_oids)
            for _rrec in _recovered:
                _seen_oids.add(_rrec.order_id)
                trades.append(_rrec)
            if _recovered:
                log.info("[EOD-Learn] Recovered %d missed live-journal trade(s).", len(_recovered))
        except Exception as _live_rec_exc:
            log.warning("[EOD-Learn] Live-journal recovery failed (non-critical): %s", _live_rec_exc)

        # DTA-EOD-TRADE-REPROCESS-001: TradeMonitor._closed_orders is never
        # pruned, so get_closed_trades() keeps returning every trade ever
        # closed since the process last restarted -- without this filter,
        # every consumer below (learning_engine.learn(), perf_tracker,
        # regime_map_evidence_log, sizing_bounds_refinement_engine) would
        # silently re-process the same real trade on every subsequent day's
        # EOD cycle. Confirmed live: CASTROLIND order_id 221261028295303 was
        # written into regime_map_evidence_log on 3 separate days.
        try:
            from learning_system.eod_trade_dedup import filter_unprocessed
            trades = filter_unprocessed(trades)
        except Exception as _dedup_exc:
            log.warning("[EOD-Learn] Trade dedup filter failed (non-critical, proceeding unfiltered): %s", _dedup_exc)
        # Adopted untracked holdings were not chosen by any strategy; their exits are housekeeping,
        # not evidence about a strategy, regime or sizing rule.
        trades = [t for t in trades if getattr(t, "strategy", "") != "ORPHAN_ADOPTED"]

        if not trades:
            log.info("[EOD-Learn] No closed trades today — learning skipped.")
            # GAP-016: notify even on zero-trade days so user knows system ran
            if self.notifier:
                try:
                    _today_str = datetime.now().strftime("%d %b %Y")
                    self.notifier.market_alert(
                        "📊 EOD Summary",
                        f"Date: {_today_str}\nNo closed trades today.\n"
                        f"Open positions: {len(self.order_manager.get_open_orders()) if self.order_manager else 0}\n"
                        f"System running normally.",
                    )
                except Exception:
                    pass
        else:
            log.info("[EOD-Learn] Processing %d closed trade(s) (in-memory + CSV).", len(trades))
        self.learning_engine.learn(trades)

        # ── OIOS live_observations — ingest paper_trades.csv ─────────────────
        # Runs every EOD after learning so enrichment can use today's outcomes.
        # Non-critical: failure does not affect learning, risk, or notifications.
        try:
            from analysis.live_observation_collector import (
                ingest_from_csv as _ingest_live_obs,
                ingest_from_live_journal as _ingest_live_journal,
            )
            _obs_result = _ingest_live_obs()
            log.info(
                "[OIOS] live_observations: new=%d processed=%d skipped=%d errors=%d",
                _obs_result["new"], _obs_result["processed"],
                _obs_result["skipped"], _obs_result["errors"],
            )
            # Real orders live in the live journal, not in paper_trades.csv.
            _obs_live = _ingest_live_journal()
            log.info(
                "[OIOS] live_observations (live journal): new=%d processed=%d skipped=%d errors=%d",
                _obs_live["new"], _obs_live["processed"],
                _obs_live["skipped"], _obs_live["errors"],
            )
        except Exception as _live_obs_exc:
            log.warning("[OIOS] live_observation ingest failed (non-critical): %s", _live_obs_exc)

        self.bus.publish(LearningEvent(
            event_type=EventType.LEARNING_CYCLE_COMPLETE,
            source_agent="LearningEngine",
            payload={"trades_processed": len(trades)},
        ))

        # ── Performance Evaluation ──────────────────────────────────
        log.info("── Layer 11: Performance Evaluation ──")
        for trade in trades:
            # OrderRecord uses .strategy; fall back to .strategy_name for compat
            strategy   = getattr(trade, "strategy", None) or getattr(trade, "strategy_name", "unknown")
            regime     = getattr(trade, "signal_regime", None) or getattr(trade, "regime", "unknown")
            pnl        = getattr(trade, "pnl",           0.0)
            r_multiple = getattr(trade, "r_multiple",    0.0)
            won        = pnl > 0
            # DTA-PERFTRACKER-SILENT-FAIL-001: this block previously had no
            # try/except -- an exception on trade N (e.g. a malformed record)
            # would silently abort the loop for all remaining trades, with
            # nothing surfaced anywhere. Root-caused after strategy_performance.json
            # was found permanently empty ({}) despite StrategyHealthMonitor
            # (fed by the same `trades` list, a few lines earlier via
            # learning_engine.learn()) showing real, non-zero trade counts.
            try:
                self.performance_evaluator.record_trade(
                    strategy=strategy, regime=regime,
                    pnl=pnl, r_multiple=r_multiple, won=won,
                )
                # ── Q3: Strategy Performance Tracker (win rate, auto-disable) ──
                # Pass order_id so LearningGate can filter LEGACY_UNVERIFIED trades.
                _oid = getattr(trade, "order_id", "")
                self.perf_tracker.record_trade(strategy, pnl_r=r_multiple, order_id=_oid)
            except Exception as _pe_exc:
                log.error(
                    "[PerfTracker] record_trade FAILED for strategy=%s order_id=%s "
                    "r_multiple=%.3f -- this trade will NOT count toward win rate "
                    "or strategy_performance.json: %s",
                    strategy, getattr(trade, "order_id", ""), r_multiple, _pe_exc,
                    exc_info=True,
                )
                _oid = getattr(trade, "order_id", "")
            # ── Self-learning #27: sizing bounds calibration evidence ──────
            # Additive-only observer of the exact same trade event -- feeds
            # risk_control/sizing_bounds_refinement_engine.py's evidence
            # -gated perf_weight bounds calibration. Uses the CURRENT
            # perf_weight as a proxy for "was this trade boosted/reduced"
            # (perf_weight changes slowly; a documented, accepted
            # approximation, same limitation as regime_map_evidence_log's
            # own per-trade tagging below).
            try:
                from learning_system.sizing_bounds_refinement_engine import record_sizing_outcome
                _pw = self.perf_tracker.get_performance_weight(strategy)
                record_sizing_outcome(strategy, perf_weight=_pw, r_multiple=r_multiple, won=won)
            except Exception as _sbre_exc:
                log.debug("[SizingBoundsRE] record error (non-critical): %s", _sbre_exc)
            # Symbol follow-through (best/worst excursion while held) -- only for trades
            # whose price extremes TradeMonitor actually tracked.
            try:
                from learning_system.sft_ingest import record_trade_excursion
                record_trade_excursion(trade)
            except Exception as _sft_exc:
                log.debug("[SFT] record error (non-critical): %s", _sft_exc)
            # ── Q3: Regime → Strategy best-fit map ─────────────────────
            if regime and regime != "unknown":
                self.regime_strategy_map.record(regime, strategy, pnl_r=r_multiple)
                # ── Post-roadmap Priority 5: regime-map evidence log ────
                # Additive-only observer of the exact same trade event
                # (never replaces the line above) -- feeds
                # strategy_lab/regime_map_refinement_engine.py's
                # evidence-gated candidate-list demotion mechanism.
                try:
                    from meta_learning.regime_map_evidence_log import record_regime_trade
                    record_regime_trade(regime, strategy, r_multiple=r_multiple, won=won, order_id=_oid)
                except Exception as _rme_exc:
                    log.debug("[RegimeMapEvidence] record error (non-critical): %s", _rme_exc)
        # DTA-EOD-TRADE-REPROCESS-001: mark every trade in this run as fed
        # into EOD learning, so tomorrow's cycle (and any cycle while this
        # process keeps running without a restart) never re-feeds the same
        # real trade into learning_engine.learn()/perf_tracker/regime_map_
        # evidence_log/sizing_bounds_refinement_engine again.
        try:
            from learning_system.eod_trade_dedup import mark_processed
            mark_processed(trades)
        except Exception as _dedup_mark_exc:
            log.debug("[EOD-Learn] Trade dedup mark_processed failed (non-critical): %s", _dedup_mark_exc)
        if trades:
            report = self.performance_evaluator.evaluate()
            self.performance_evaluator.print_full_report(report)
            # Log leaderboard
            log.info("\n%s", self.perf_tracker.get_table())
            log.info("[RegimeStrategyMap] %s", self.regime_strategy_map.learning_stage())

        # ── Meta-Learning Feedback ─────────────────────────────────────
        log.info("── Layer 13: Meta-Learning Feedback ──")
        for trade in trades:
            self.meta_learning.record_result(
                strategy   = getattr(trade, "strategy", None) or getattr(trade, "strategy_name", "unknown"),
                snapshot   = None,    # uses cached last_snapshot
                r_multiple = getattr(trade, "r_multiple",    0.0),
                return_pct = getattr(trade, "pnl",           0.0) / 1_000_000 * 100,
                won        = getattr(trade, "pnl",           0.0) > 0,
            )
        self.meta_learning.retrain_if_due()

        # ── Validation Engine (runs when enough trade history exists) ──
        # INTEGRITY RULE: gate on cumulative *official* trades, not session count.
        # A single day with 30+ intraday trades must not unlock optimisation.
        log.info("── Layer 12: Strategy Validation ──")
        all_pnls = [getattr(t, "pnl", 0.0) for t in trades]
        _val_records = None
        # `trades` holds only today's NEW closes (duplicate-protection, DTA-EOD-TRADE-REPROCESS-001), but the
        # validation needs the whole record: since that change the engine saw 0 trades every day and
        # recorded a 0/100 REJECTED verdict. Use the live journal's closes (housekeeping excluded).
        try:
            from research_governance import scorecard as _val_sc, sleeves as _val_sl
            _journal_recs = sorted((r for r in _val_sc._journal_rows() if r.get("strategy") not in _val_sl.EXCLUDED),
                                   key=lambda x: x["trading_date"])
            _journal_pnls = [float(r["pnl"]) for r in _journal_recs]
            if len(_journal_pnls) >= len(all_pnls):
                all_pnls = _journal_pnls
                _val_records = _journal_recs       # real records feed the segment / regime / stability stages
        except Exception as _val_exc:
            log.debug("[ValidationEngine] journal pnl series unavailable: %s", _val_exc)
        _total_official = sum(
            s.official_trades for s in self.perf_tracker.get_all_stats().values()
        )
        if _total_official >= 30:
            _val_report = self.validation_engine.validate(
                strategy_name="Portfolio",
                pnl_series=all_pnls,
                capital=TOTAL_CAPITAL,
                print_report=True,
                records=_val_records,
            )
            try:
                from validation_engine import record_validation_report
                record_validation_report(_val_report)
            except Exception as exc:
                log.debug("[ValidationEngine] history persistence error: %s", exc)
        else:
            log.info("[ValidationEngine] Only %d official trades — need 30+ to validate.",
                     _total_official)

        # ── Edge Discovery (runs after learning so outcomes can seed the DB) ───
        log.info("── Edge Discovery Engine ──")
        ede_snapshot = self._last_snapshot
        if ede_snapshot is not None:
            # Feed closed-trade outcomes into the feature DB
            for trade in trades:
                sym    = getattr(trade, "symbol",    "?")
                pnl    = getattr(trade, "pnl",       0.0)
                entry  = getattr(trade, "entry_price", 1.0) or 1.0
                ret_pct = pnl / entry if entry else 0.0
                strat  = getattr(trade, "strategy_name", "")
                self.edge_discovery.enrich_with_outcomes(sym, ret_pct)
                self.edge_discovery.record_outcome(strat, pnl > 0)

            ede_report = self.edge_discovery.run_discovery_cycle(
                ede_snapshot, publish_event=True)
            log.info("%s", ede_report)
        else:
            log.info("[EDE] No snapshot cached — skipping discovery this cycle.")

        # ── EOD Notification + DB log + Platform JSON ──────────────────
        total_pnl    = sum(getattr(t, "pnl", 0.0) for t in trades) if trades else 0.0
        wins         = sum(1 for t in trades if getattr(t, "pnl", 0.0) > 0) if trades else 0
        losses       = len(trades) - wins if trades else 0
        win_rate_pct = round(wins / len(trades) * 100, 1) if trades else 0.0
        # Pre-fetch stability + official-trade counts for the EOD header
        _stab_streak   = 0
        _stab_required = 10
        _off_trades    = 0
        _off_target    = 30
        try:
            from learning_system.strategy_performance_tracker import (
                get_stability_ledger as _get_sl,
                get_performance_tracker as _get_pt,
            )
            _sl = _get_sl()
            # DTA-STABILITY-STALE-READ-001: close_session() must run BEFORE
            # this read, not ~120 lines later as it did previously -- reading
            # streak pre-close reported yesterday's (not-yet-updated) value,
            # so an operator could see "53/10 BASELINE CONFIRMED" in this EOD
            # summary and then "Day 0 of 10" moments later in the separate
            # Stability Check message, the same session having reset the
            # streak in between. Closing here means both messages now report
            # the same, final, already-decided value for today.
            _sl.close_session()
            _stab_streak   = _sl.streak
            _stab_required = _sl.required
            _off_trades    = sum(
                s.official_trades for s in _get_pt().get_all_stats().values()
            )
        except Exception:
            pass
        import config as _cfg_cr
        _consolidated = getattr(_cfg_cr, "ENABLE_CONSOLIDATED_DAILY_REPORT", True)
        if self.notifier and _consolidated:
            from notifications.daily_report import send_daily_report
            send_daily_report(self.notifier, self.order_manager, self.trade_monitor,
                              TOTAL_CAPITAL, paper_trades=trades)
        elif self.notifier:
            self.notifier.eod_summary(
                len(trades), wins, losses, total_pnl, TOTAL_CAPITAL,
                stability_streak=_stab_streak,
                stability_required=_stab_required,
                official_trades=_off_trades,
                official_target=_off_target,
            )
        if self.db:
            self.db.log_event(
                "orchestrator", "EOD_LEARNING",
                f"trades={len(trades)} wins={wins} pnl={total_pnl:+.0f}",
            )
        # ── Write platform dashboard JSON ──────────────────────────────
        try:
            import json as _json
            import pathlib as _pl
            import csv as _csv
            import config as _cfg_eod
            _pilot_cap = getattr(_cfg_eod, "TOTAL_CAPITAL", 1_000_000)
            _eod_date  = datetime.now().strftime("%Y-%m-%d")
            _nifty_eod = 0.0
            try:
                from data_feeds import get_feed_manager as _gfm_eod
                _q_eod = _gfm_eod().get_quote("NIFTY")
                if _q_eod and getattr(_q_eod, "ltp", None):
                    _nifty_eod = float(_q_eod.ltp)
            except Exception:
                pass
            _csv_path  = _pl.Path("data/paper_trades.csv")
            _open_trades, _closed_trades = [], []
            if _csv_path.exists():
                with open(_csv_path, newline="", encoding="utf-8") as _fh:
                    for _row in _csv.DictReader(_fh):
                        (_closed_trades if _row.get("event","").upper() == "CLOSED"
                         else _open_trades).append(_row)
            # Only count TODAY's in-memory open orders (not stale CSV rows from
            # previous sessions whose in-memory state was lost on restart)
            _live_open_count = len(self.order_manager.get_open_orders()) if self.order_manager else len(_open_trades)
            _cum_pnl  = sum(float(_r.get("pnl", 0) or 0) for _r in _closed_trades)
            _eod_payload = {
                "date":         _eod_date,
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "today": {
                    "trades":        len(trades),
                    "wins":          wins,
                    "losses":        losses,
                    "net_pnl":       round(total_pnl, 2),
                    "win_rate_pct":  win_rate_pct,
                },
                "cumulative": {
                    "closed_trades": len(_closed_trades),
                    "open_trades":   _live_open_count,
                    "cum_pnl":       round(_cum_pnl, 2),
                    "cum_return_pct": round(_cum_pnl / _pilot_cap * 100, 3) if _pilot_cap else 0,
                },
                "pilot_capital": _pilot_cap,
                "nifty_ltp":     _nifty_eod,
                "mode":          "paper",
            }
            _pl.Path("data").mkdir(exist_ok=True)
            _dash_path = _pl.Path("data/paper_trading_daily.json")
            _dash_path.write_text(
                _json.dumps(_eod_payload, indent=2, default=str),
                encoding="utf-8",
            )
            log.info("[EOD] Platform dashboard JSON → %s", _dash_path.resolve())
        except Exception as _dash_exc:
            log.warning("[EOD] Dashboard JSON write failed: %s", _dash_exc)

        # ── Daily AI Self-Evaluation ───────────────────────────────────
        log.info("── Daily AI Self-Evaluation ──")
        try:
            perf_report  = self.performance_evaluator.evaluate() if trades else None
            distortion   = getattr(self.global_intelligence, "last_distortion", None)
            eval_result  = self.self_evaluator.evaluate(
                trades, perf_report, last_distortion=distortion)
            eval_text    = self.self_evaluator.render(eval_result)
            log.info("\n%s", eval_text)
            self.self_evaluator.save(eval_result, eval_text)
            if not _consolidated:
                self.self_evaluator.notify(eval_result, eval_text)
            self.bus.publish(SystemEvent(
                event_type   = EventType.EOD_SELF_EVAL_COMPLETE,
                source_agent = "DailyAISelfEvaluator",
                payload      = {
                    "overall_score": eval_result.overall_score,
                    "grade":         eval_result.grade,
                    "issues_count":  len(eval_result.issues),
                },
            ))
        except Exception as _eval_exc:
            log.warning("[SelfEval] EOD evaluation failed: %s", _eval_exc)

        # ── Operational Retrospective (cycle health, funnel, ODM, flags) ───
        log.info("── EOD Operational Retrospective ──")
        try:
            from learning_system.eod_retrospective import run_eod_retrospective
            _retro_plain, _retro_html = run_eod_retrospective()
            if self.notifier and not _consolidated:
                self.notifier.market_alert("📊 Daily Retrospective", _retro_html)
            log.info("[EOD-Retro] Operational retrospective %s.",
                     "saved" if _consolidated else "sent")
        except Exception as _retro_exc:
            log.warning("[EOD-Retro] Retrospective failed: %s", _retro_exc)

        # ── Performance Analytics Layer ────────────────────────────────────
        log.info("── EOD Performance Analytics ──")
        try:
            analytics = self.trade_monitor.get_analytics()
            if analytics.trade_count() > 0:
                _perf_plain = analytics.daily_report()
                _perf_tg    = analytics.telegram_report()
                log.info("\n%s", _perf_plain)
                if self.notifier and not _consolidated:
                    self.notifier.market_alert("📊 AI Performance Report", _perf_tg)
                log.info("[TradeAnalytics] Performance report sent (%d trades).",
                         analytics.trade_count())
            else:
                log.info("[TradeAnalytics] No trades today — report suppressed.")
        except Exception as _pa_exc:
            log.warning("[TradeAnalytics] EOD report failed: %s", _pa_exc)

        # ── Stability Ledger (two-ledger baseline confirmation) ────────────
        # DTA-STABILITY-STALE-READ-001: close_session() already ran earlier
        # in this same EOD cycle (see the EOD Notification block above) so
        # this message reports the identical, already-finalised value -- it
        # must NOT call close_session() again (that would double-increment
        # or double-reset the streak for a single session).
        try:
            from learning_system.strategy_performance_tracker import get_stability_ledger
            _stability = get_stability_ledger()
            log.info("[EOD] %s", _stability.status_summary())
            if self.notifier and not _consolidated:
                self.notifier.market_alert(
                    "📊 Stability Check",
                    _stability.status_summary(),
                )
        except Exception as _stab_exc:
            log.warning("[EOD] Stability ledger update failed: %s", _stab_exc)

        # ── SHM Cooldown Tick — advance disabled-strategy session counter ──
        try:
            self.strategy_health.tick_session()
            log.info("[EOD] SHM session tick complete.")
            # G-001: post-cooldown revalidation trigger ──────────────────────
            # If tick_session() just marked any strategy as revalidation_pending,
            # log a structured governance event.  Does NOT enable the strategy.
            try:
                _reval_needed = self.strategy_health.get_revalidation_required()
                if _reval_needed:
                    for _reval_name, _reval_info in _reval_needed.items():
                        log.warning(
                            "[GovernanceRevalidation] strategy=%s "
                            "disable_reason=%s cooldown_start=%s cooldown_end=%s "
                            "revalidation_requested=%s wr=%.0f%% trades=%d total_r=%.2f "
                            "revalidation_result=PENDING "
                            "— governance review required before re-enable.",
                            _reval_name,
                            _reval_info.get("disable_reason"),
                            _reval_info.get("cooldown_start"),
                            _reval_info.get("cooldown_end"),
                            _reval_info.get("revalidation_requested"),
                            (_reval_info.get("wr") or 0) * 100,
                            _reval_info.get("trades", 0),
                            _reval_info.get("total_r", 0.0),
                        )
                    # G-002: run divergence check for each strategy needing revalidation
                    try:
                        from trade_monitoring.performance_divergence_detector import (
                            PerformanceDivergenceDetector,
                        )
                        from strategy_lab.backtesting_ai import _BACKTEST_CACHE
                        _div_detector = PerformanceDivergenceDetector()
                        for _reval_name, _reval_info in _reval_needed.items():
                            _bt = _BACKTEST_CACHE.get(_reval_name)
                            if _bt is not None:
                                _div_detector.check_divergence(
                                    strategy_name   = _reval_name,
                                    live_wr         = _reval_info.get("wr", 0.0),
                                    live_n          = _reval_info.get("trades", 0),
                                    live_avg_r      = (_reval_info.get("total_r", 0.0)
                                                       / max(_reval_info.get("trades", 1), 1)),
                                    synthetic_wr    = getattr(_bt, "win_rate", 0.0),
                                    synthetic_avg_r = getattr(_bt, "expectancy", 0.0),
                                )
                    except Exception as _div_exc:
                        log.warning("[EOD] Divergence check failed: %s", _div_exc)
            except Exception as _reval_exc:
                log.warning("[EOD] Revalidation check failed: %s", _reval_exc)

        except Exception as _shm_tick_exc:
            log.warning("[EOD] SHM tick_session failed: %s", _shm_tick_exc)

        # ── PCR Cache Quality Summary ──────────────────────────────────────
        try:
            self.market_data_ai.emit_pcr_cache_summary()
        except Exception as _pcr_sum_exc:
            log.warning("[EOD] PCR cache summary failed: %s", _pcr_sum_exc)

        # ── Phase 6: Dhan daily data-feed summary ─────────────────────────
        try:
            from data_feeds import get_feed_manager
            _fm = get_feed_manager()
            _dhan = getattr(_fm, "_dhan_feed", None) or getattr(_fm, "dhan_feed", None)
            if _dhan is not None and hasattr(_dhan, "emit_daily_summary"):
                _dhan.emit_daily_summary()
            else:
                log.debug("[EOD] DhanFeed not accessible via feed_manager — skipping emit_daily_summary")
        except Exception as _dhan_sum_exc:
            log.warning("[EOD] DhanFeed daily summary failed: %s", _dhan_sum_exc)

        # ── Symbol Normalization Health ────────────────────────────────────
        try:
            from utils.symbol_utils import get_normalization_health as _gnh
            from utils.symbol_utils import reset_normalization_counters as _rsc
            _h = _gnh()
            log.info(
                "[SymbolNormalizationHealth] symbols_processed=%d symbols_normalized=%d "
                "normalization_rate=%.6f lookup_failures_prevented=%d",
                _h["symbols_processed"], _h["symbols_normalized"],
                _h["normalization_rate"], _h["lookup_failures_prevented"],
            )
            _rsc()
        except Exception as _sym_e:
            log.debug("[SymbolNormalizationHealth] skipped: %s", _sym_e)

        # ── Options OI EOD Summary ─────────────────────────────────────────
        try:
            from data_feeds import get_feed_manager as _get_fm_ois
            _fm_ois  = _get_fm_ois()
            _ois_syms = ["NIFTY", "BANKNIFTY"]
            _ois_checked = 0
            _ois_with_oi = 0
            _ois_without_oi = 0
            _ois_pcr_vals: list = []
            _ois_fail_reasons: list = []
            for _ois_sym in _ois_syms:
                _ois_st  = getattr(_fm_ois, "_options_chain_state", {}).get(_ois_sym, {})
                _ois_ch  = _ois_st.get("chain")
                _ois_checked += 1
                if _ois_ch is None:
                    _ois_without_oi += 1
                    _ois_fail_reasons.append(f"{_ois_sym}:NO_CHAIN")
                    continue
                _ois_toi = _ois_ch.total_oi or 0
                if _ois_toi > 0:
                    _ois_with_oi += 1
                else:
                    _ois_without_oi += 1
                    # determine why: are any contracts non-zero?
                    _sample_c = next((c for c in _ois_ch.contracts if (c.oi or 0) > 0), None)
                    _ois_fail_reasons.append(
                        f"{_ois_sym}:ZERO_TOTAL_OI_but_contract_oi_nonzero={_sample_c is not None}"
                    )
                if _ois_ch.pcr:
                    _ois_pcr_vals.append(_ois_ch.pcr)
            _avg_pcr_ois  = sum(_ois_pcr_vals) / len(_ois_pcr_vals) if _ois_pcr_vals else 0.0
            _dom_fail_ois = _ois_fail_reasons[0] if _ois_fail_reasons else "NONE"
            log.info(
                "[OptionsOISummary] chains_checked=%d chains_with_oi=%d "
                "chains_without_oi=%d avg_pcr=%.4f dominant_failure_reason=%s",
                _ois_checked, _ois_with_oi, _ois_without_oi,
                _avg_pcr_ois, _dom_fail_ois,
            )
        except Exception as _ois_exc:
            log.debug("[OptionsOISummary] skipped: %s", _ois_exc)

        # ── EOD Configuration Integrity Audit ────────────────────────────────
        try:
            from utils.deployment_integrity_auditor import emit_deployment_integrity_audit as _dia_eod
            _dia_eod(context="eod")
        except Exception as _dia_eod_exc:
            log.debug("[DeploymentIntegrityAudit] eod skipped: %s", _dia_eod_exc)

        # GAP-008/018/021/025: daily data cleanup (KDA files, attrition, LOL, FRZ backups)
        try:
            from scripts.data_cleanup import run_daily_cleanup as _run_dc
            _dc_result = _run_dc()
            _kda_del   = _dc_result.get("kda", {}).get("deleted", 0)
            _lol_del   = _dc_result.get("lol", {}).get("deleted", 0)
            _frz_del   = _dc_result.get("frz_backups", {}).get("deleted", 0)
            log.info("[DataCleanup] EOD: kda_deleted=%d lol_deleted=%d frz_deleted=%d",
                     _kda_del, _lol_del, _frz_del)
        except Exception as _dc_exc:
            log.debug("[DataCleanup] EOD cleanup failed (non-critical): %s", _dc_exc)

        # ── [ExposureCapSummary] + [LearningOpportunityAudit] + [ExposureCapVerdict] ─
        try:
            from risk_control.capital_risk_engine import (
                get_daily_exposure_rejections as _get_ec_rej,
                _MAX_POSITIONS as _EC_MAX,
            )
            from config import MIN_CONFIDENCE_SCORE as _EC_MIN_CONF

            _ec_rejs = _get_ec_rej()
            _ec_n    = len(_ec_rejs)

            # ── [ExposureCapSummary] ────────────────────────────────────
            if _ec_n > 0:
                _ec_pass_rc  = sum(1 for r in _ec_rejs if r.get("would_pass_risk_control"))
                _ec_pass_sim = sum(1 for r in _ec_rejs if r.get("would_pass_simulation"))
                _ec_pass_deb = sum(1 for r in _ec_rejs if r.get("would_pass_debate"))
                _ec_scores   = [r["score"] for r in _ec_rejs]
                _ec_avg_sc   = round(sum(_ec_scores) / len(_ec_scores), 2)
                _ec_max_sc   = round(max(_ec_scores), 2)
                # Strategy distribution
                _ec_strat_d: dict = {}
                for r in _ec_rejs:
                    s = r.get("strategy", "unknown")
                    _ec_strat_d[s] = _ec_strat_d.get(s, 0) + 1
                # Sector distribution
                _ec_sect_d: dict = {}
                for r in _ec_rejs:
                    s = r.get("sector", "UNKNOWN")
                    _ec_sect_d[s] = _ec_sect_d.get(s, 0) + 1
                log.info(
                    "[ExposureCapSummary] signals_rejected=%d "
                    "signals_would_pass_risk_control=%d signals_would_pass_simulation=%d "
                    "signals_would_pass_debate=%d "
                    "avg_score_rejected=%.2f max_score_rejected=%.2f "
                    "strategy_distribution=%s sector_distribution=%s",
                    _ec_n, _ec_pass_rc, _ec_pass_sim, _ec_pass_deb,
                    _ec_avg_sc, _ec_max_sc,
                    _ec_strat_d, _ec_sect_d,
                )
            else:
                _ec_pass_rc = _ec_pass_sim = _ec_pass_deb = 0
                _ec_avg_sc  = _ec_max_sc = 0.0
                log.info(
                    "[ExposureCapSummary] signals_rejected=0 "
                    "signals_would_pass_risk_control=0 signals_would_pass_simulation=0 "
                    "signals_would_pass_debate=0 avg_score_rejected=0.00 "
                    "max_score_rejected=0.00 strategy_distribution={} sector_distribution={}"
                )

            # ── [LearningOpportunityAudit] ──────────────────────────────
            # Count today's executed trades from paper journal
            _ec_executed = len(trades)
            _ec_total    = _ec_executed + _ec_n
            _ec_loss_pct = round(_ec_n / _ec_total * 100, 1) if _ec_total > 0 else 0.0
            log.info(
                "[LearningOpportunityAudit] executed_trades=%d blocked_trades=%d "
                "learning_samples_generated=%d learning_samples_lost=%d "
                "estimated_learning_loss_pct=%.1f",
                _ec_executed, _ec_n,
                _ec_executed, _ec_n,
                _ec_loss_pct,
            )

            # ── [ExposureCapVerdict] ────────────────────────────────────
            _ec_pass_rc_pct = round(_ec_pass_rc / _ec_n * 100, 1) if _ec_n > 0 else 0.0
            if _ec_n < 3:
                _ec_verdict = "INSUFFICIENT_EVIDENCE"
                _ec_reason  = (
                    f"Only {_ec_n} EXPOSURE_CAP rejection(s) today — "
                    f"need >=3 for statistical verdict"
                )
            elif _ec_avg_sc < _EC_MIN_CONF:
                _ec_verdict = "EXPOSURE_CAP_HEALTHY"
                _ec_reason  = (
                    f"avg_score_rejected={_ec_avg_sc:.2f} < "
                    f"MIN_CONFIDENCE_SCORE={_EC_MIN_CONF} — "
                    f"rejected signals were below execution quality threshold; "
                    f"{_ec_pass_rc}/{_ec_n} projected to pass risk_control"
                )
            elif _ec_pass_rc_pct >= 50.0 and _ec_loss_pct >= 40.0:
                _ec_verdict = "EXPOSURE_CAP_TOO_RESTRICTIVE"
                _ec_reason  = (
                    f"avg_score_rejected={_ec_avg_sc:.2f} >= {_EC_MIN_CONF}; "
                    f"{_ec_pass_rc_pct:.0f}% projected to pass risk_control; "
                    f"estimated_learning_loss_pct={_ec_loss_pct:.1f}% — "
                    f"cap is blocking high-quality signals"
                )
            else:
                _ec_verdict = "INSUFFICIENT_EVIDENCE"
                _ec_reason  = (
                    f"avg_score={_ec_avg_sc:.2f} would_pass_rc={_ec_pass_rc_pct:.0f}% "
                    f"learning_loss={_ec_loss_pct:.1f}% — mixed evidence, "
                    f"need higher would_pass_rc_pct (>=50%) AND learning_loss (>=40%) "
                    f"to confirm restrictive"
                )
            log.info(
                "[ExposureCapVerdict] verdict=%s reason=\"%s\"",
                _ec_verdict, _ec_reason,
            )
        except Exception as _ec_eod_exc:
            log.debug("[ExposureCapSummary] EOD audit skipped: %s", _ec_eod_exc)

        # ── [ReplacementSummary] + [ReplacementVerdict] ────────────────────────
        try:
            _reset_replacement_accumulator()
            _rep_n      = len(_REPLACEMENT_DAILY_AUDIT)
            _rep_cands  = sum(1 for r in _REPLACEMENT_DAILY_AUDIT if r.get("candidate"))
            _rep_elig   = sum(1 for r in _REPLACEMENT_DAILY_AUDIT if r.get("eligible"))
            # replacement_triggered is always 0 — CRE does not call _smart_swap_check
            _rep_triggered = 0
            # higher_quality = eligible (score_delta passed AND rr >= 1.5)
            _rep_hq     = _rep_elig
            _rep_deltas = [r["score_delta"] for r in _REPLACEMENT_DAILY_AUDIT
                           if "score_delta" in r]
            _rep_avg_d  = round(sum(_rep_deltas) / len(_rep_deltas), 2) if _rep_deltas else 0.0
            _rep_max_d  = round(max(_rep_deltas), 2) if _rep_deltas else 0.0

            # Dominant rejection reason across all per-signal audits
            _rep_rej_counts: dict = {}
            for r in _REPLACEMENT_DAILY_AUDIT:
                _rr = r.get("rej_reason", "UNKNOWN")
                _rep_rej_counts[_rr] = _rep_rej_counts.get(_rr, 0) + 1
            _rep_dom_rej = (max(_rep_rej_counts, key=_rep_rej_counts.get)
                            if _rep_rej_counts else "NONE")

            log.info(
                "[ReplacementSummary] exposure_rejections=%d "
                "replacement_candidates=%d replacement_eligible=%d "
                "replacement_triggered=%d higher_quality_signals_rejected=%d "
                "avg_score_delta=%.2f max_score_delta=%.2f "
                "dominant_rejection_reason=%s",
                _rep_n, _rep_cands, _rep_elig,
                _rep_triggered, _rep_hq,
                _rep_avg_d, _rep_max_d,
                _rep_dom_rej,
            )

            # ── [ReplacementVerdict] ────────────────────────────────────
            if _rep_n == 0:
                _rep_verdict = "NO_REPLACEMENT_OPPORTUNITIES_FOUND"
                _rep_reason  = "No heat-rejected signals recorded today"
            elif _rep_elig == 0 and _rep_cands == 0:
                _rep_verdict = "REPLACEMENT_WORKING"
                _rep_reason  = (
                    f"{_rep_n} rejected signals; no evictable positions found "
                    f"(all positions fresh/winning) — cap is working correctly"
                )
            elif _rep_elig == 0 and _rep_cands > 0:
                _rep_verdict = "REPLACEMENT_TOO_STRICT"
                _rep_reason  = (
                    f"{_rep_cands}/{_rep_n} rejections had an evictable candidate "
                    f"but none passed score_delta >= 0.5 or rr >= 1.5 threshold; "
                    f"avg_score_delta={_rep_avg_d:.2f} max_score_delta={_rep_max_d:.2f}"
                )
            elif _rep_elig > 0 and _rep_triggered == 0:
                _rep_verdict = "REPLACEMENT_NOT_TRIGGERING"
                _rep_reason  = (
                    f"{_rep_elig}/{_rep_n} rejected signals met replacement eligibility "
                    f"(score_delta >= 0.5 and rr >= 1.5) but replacement_triggered=0 — "
                    f"CRE rejects at layer 3.5 before order_manager._smart_swap_check "
                    f"is reachable at layer 11; dominant_rej={_rep_dom_rej}"
                )
            else:
                _rep_verdict = "REPLACEMENT_WORKING"
                _rep_reason  = (
                    f"triggered={_rep_triggered} eligible={_rep_elig} "
                    f"candidates={_rep_cands} total_rejections={_rep_n}"
                )
            log.info(
                "[ReplacementVerdict] verdict=%s reason=\"%s\"",
                _rep_verdict, _rep_reason,
            )
        except Exception as _rep_eod_exc:
            log.debug("[ReplacementSummary] EOD audit skipped: %s", _rep_eod_exc)

        # ── [BorderlineOutcome] + [BorderlineConfidenceSummary] + [BorderlineConfidenceVerdict]
        try:
            import json as _json_bv
            from pathlib import Path as _Path_bv
            from datetime import datetime as _dt_bv
            from data_feeds.data_feed_manager import get_feed_manager as _get_feed_bv

            _bl_path_bv = _Path_bv("/app/data") if _Path_bv("/app/data").exists() \
                else _Path_bv(__file__).resolve().parents[1] / "data"
            _bl_file_bv = _bl_path_bv / "borderline_rejections.json"

            if _bl_file_bv.exists():
                _bl_data: list = _json_bv.loads(_bl_file_bv.read_text(encoding="utf-8"))
                _today_bv = _dt_bv.now().strftime("%Y-%m-%d")
                _feed_bv = _get_feed_bv()
                _changed = False

                for _entry in _bl_data:
                    try:
                        _rej_date = _dt_bv.strptime(_entry["rejection_date"], "%Y-%m-%d")
                        _days_elapsed = (_dt_bv.now() - _rej_date).days
                        _sym = _entry["symbol"]

                        # Fill price slots as days elapse
                        if _days_elapsed >= 1 and _entry.get("day1_price") is None:
                            _q = _feed_bv.get_quote(_sym)
                            if _q and getattr(_q, "ltp", None):
                                _entry["day1_price"] = float(_q.ltp)
                                _changed = True
                        if _days_elapsed >= 3 and _entry.get("day3_price") is None:
                            _q = _feed_bv.get_quote(_sym)
                            if _q and getattr(_q, "ltp", None):
                                _entry["day3_price"] = float(_q.ltp)
                                _changed = True
                        if _days_elapsed >= 5 and _entry.get("day5_price") is None:
                            _q = _feed_bv.get_quote(_sym)
                            if _q and getattr(_q, "ltp", None):
                                _entry["day5_price"] = float(_q.ltp)
                                _changed = True

                        # Emit [BorderlineOutcome] for signals with day5 filled
                        if _entry.get("day5_price") is not None:
                            _ep  = float(_entry["entry_price"])
                            _sl  = float(_entry["stop_loss"])
                            _dir = str(_entry.get("direction", "BUY")).upper()
                            _p1  = _entry.get("day1_price")
                            _p3  = _entry.get("day3_price")
                            _p5  = _entry["day5_price"]
                            _prices = [p for p in [_p1, _p3, _p5] if p is not None]
                            _risk = abs(_ep - _sl) if abs(_ep - _sl) > 0 else 1.0
                            if _dir == "SELL" or _dir == "SHORT":
                                _max_fav = _ep - min(_prices) if _prices else 0.0
                                _max_adv = max(_prices) - _ep if _prices else 0.0
                                _shadow_r = (_ep - _p5) / _risk
                            else:
                                _max_fav = max(_prices) - _ep if _prices else 0.0
                                _max_adv = _ep - min(_prices) if _prices else 0.0
                                _shadow_r = (_p5 - _ep) / _risk
                            log.info(
                                "[BorderlineOutcome] symbol=%s entry_price=%.2f "
                                "price_after_1_day=%s price_after_3_days=%s price_after_5_days=%.2f "
                                "max_favorable_move=%.2f max_adverse_move=%.2f shadow_R=%.2f",
                                _sym, _ep,
                                f"{_p1:.2f}" if _p1 else "N/A",
                                f"{_p3:.2f}" if _p3 else "N/A",
                                _p5, _max_fav, _max_adv, _shadow_r,
                            )
                    except Exception as _bv_row_exc:
                        log.debug("[BorderlineOutcome] row error %s: %s", _entry.get("symbol"), _bv_row_exc)

                if _changed:
                    _bl_file_bv.write_text(_json_bv.dumps(_bl_data, indent=2), encoding="utf-8")

                # ── [BorderlineConfidenceSummary] ─────────────────────────
                _bl_today = [e for e in _bl_data if e.get("rejection_date") == _today_bv]
                _bl_with_outcome = [
                    e for e in _bl_data if e.get("day5_price") is not None
                ]
                _n_rej = len(_bl_today)
                _avg_conf = (sum(e["confidence"] for e in _bl_today) / _n_rej) if _n_rej else 0.0
                _avg_rr   = (sum(e["rr_ratio"] for e in _bl_today) / _n_rej)   if _n_rej else 0.0

                # Shadow win rate: direction-adjusted R > 0 = win
                _shadow_results = []
                for _e in _bl_with_outcome:
                    try:
                        _ep  = float(_e["entry_price"])
                        _sl  = float(_e["stop_loss"])
                        _p5  = float(_e["day5_price"])
                        _dir = str(_e.get("direction", "BUY")).upper()
                        _risk = abs(_ep - _sl) if abs(_ep - _sl) > 0 else 1.0
                        _r = (_ep - _p5) / _risk if _dir in ("SELL", "SHORT") else (_p5 - _ep) / _risk
                        _shadow_results.append(_r)
                    except Exception:
                        pass
                _shadow_win_rate = (sum(1 for r in _shadow_results if r > 0) / len(_shadow_results)) if _shadow_results else 0.0
                _avg_shadow_r    = (sum(_shadow_results) / len(_shadow_results)) if _shadow_results else 0.0

                log.info(
                    "[BorderlineConfidenceSummary] signals_rejected=%d avg_confidence=%.2f "
                    "avg_rr=%.2f shadow_win_rate=%.1f%% avg_shadow_R=%.2f "
                    "total_with_outcome=%d",
                    _n_rej, _avg_conf, _avg_rr,
                    _shadow_win_rate * 100, _avg_shadow_r,
                    len(_bl_with_outcome),
                )

                # ── [BorderlineConfidenceVerdict] ─────────────────────────
                if len(_bl_with_outcome) < 5:
                    _bl_verdict = "INSUFFICIENT_EVIDENCE"
                    _bl_reason  = f"only {len(_bl_with_outcome)} completed outcome(s) — need >= 5"
                elif _shadow_win_rate >= 0.50 and _avg_shadow_r >= 0.5:
                    _bl_verdict = "CONFIDENCE_FLOOR_TOO_HIGH"
                    _bl_reason  = (
                        f"shadow_win_rate={_shadow_win_rate:.0%} avg_shadow_R={_avg_shadow_r:.2f} "
                        f"-- borderline signals are profitable above threshold"
                    )
                else:
                    _bl_verdict = "CONFIDENCE_FLOOR_HEALTHY"
                    _bl_reason  = (
                        f"shadow_win_rate={_shadow_win_rate:.0%} avg_shadow_R={_avg_shadow_r:.2f} "
                        f"-- below breakeven; floor is justified"
                    )
                log.info(
                    "[BorderlineConfidenceVerdict] verdict=%s reason=\"%s\"",
                    _bl_verdict, _bl_reason,
                )

        except Exception as _bl_eod_exc:
            log.debug("[BorderlineConfidenceSummary] EOD audit skipped: %s", _bl_eod_exc)


        # Observability-only: emits [UniverseGenerationAudit], [CandidateFreshnessAudit],
        # [RefreshValidationAudit], [SignalReadinessAudit], [PipelineReadinessAssessment],
        # [SystemReadinessReport]. No behavioral changes. All in try/except.
        try:
            import sqlite3 as _sq3_sra
            from pathlib import Path as _Path_sra
            from datetime import datetime as _dt_sra
            _sra_now     = _dt_sra.now()
            _sra_today   = _sra_now.strftime("%Y-%m-%d")
            _app_root_sra = _Path_sra("/app") if _Path_sra("/app").exists() else _Path_sra(__file__).resolve().parents[1]

            # ── Helpers ──────────────────────────────────────────────────
            def _sra_age_min(ts):
                if not ts:
                    return None
                try:
                    return (_sra_now - _dt_sra.fromisoformat(str(ts).replace("Z", ""))).total_seconds() / 60
                except Exception:
                    return None

            def _sra_open_dbs():
                _d = _app_root_sra / "data"
                return list(_d.glob("*.db")) + list(_d.glob("*.sqlite")) if _d.exists() else []

            def _sra_tables(conn):
                return [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()]

            def _sra_query(conn, sql, params=()):
                try:
                    cur = conn.execute(sql, params)
                    cols = [d[0] for d in cur.description]
                    return [dict(zip(cols, row)) for row in cur.fetchall()]
                except Exception:
                    return []

            # ── PHASE 1: Universe Generation ─────────────────────────────
            _sra_univ_candidates  = 0
            _sra_univ_data_ok     = 0
            _sra_univ_data_fail   = 0
            _sra_univ_trigger     = "UNKNOWN"
            _sra_univ_phase       = "UNKNOWN"
            _sra_univ_active      = False
            _sra_univ_last_upd    = "none"
            _sra_univ_sec_cap     = 0
            _sra_univ_score_floor = 0
            _sra_univ_scan_ok     = False

            try:
                import opportunity_engine.equity_scanner_ai as _esm_sra
                _sc = getattr(_esm_sra, "_scanner", getattr(_esm_sra, "_instance", None))
                if _sc is None:
                    # Try to access via orchestrator attribute
                    _sc = getattr(self, "equity_scanner", getattr(self, "_equity_scanner", None))
                if _sc is not None:
                    _sra_univ_phase    = str(getattr(_sc, "phase", getattr(_sc, "_phase", "UNKNOWN")))
                    _sra_univ_active   = bool(getattr(_sc, "prepared_universe_active",
                                                       getattr(_sc, "_prepared_universe_active", False)))
                    _llu = getattr(_sc, "last_level_update", getattr(_sc, "_last_level_update", None))
                    _sra_univ_last_upd = str(_llu) if _llu else "none"
                    _sra_univ_trigger  = "SCHEDULER"
            except Exception:
                pass

            # Query SQLite for today's candidate rows
            for _cdb in _sra_open_dbs():
                try:
                    with _sq3_sra.connect(str(_cdb)) as _cc:
                        for _tbl in _sra_tables(_cc):
                            if any(k in _tbl.lower() for k in ("candidate", "universe", "opportunity")):
                                _rows = _sra_query(_cc, f"SELECT * FROM {_tbl} ORDER BY rowid DESC LIMIT 200")
                                if not _rows:
                                    continue
                                _today_cnt = 0
                                for _r in _rows:
                                    for _tf in ("prepared_at", "created_at", "timestamp"):
                                        if _tf in _r and _r[_tf]:
                                            _am = _sra_age_min(_r[_tf])
                                            if _am is not None and 0 < _am < 1440:
                                                _today_cnt += 1
                                                _sra_univ_trigger = _r.get("trigger_source", "SCHEDULER")
                                            break
                                    _inv_r = str(_r.get("invalidation_reason", "")).upper()
                                    if _inv_r in ("SECTOR_CAP", "SECTOR_CONCENTRATION", "SECTOR_LIMIT"):
                                        _sra_univ_sec_cap += 1
                                    elif _inv_r in ("SCORE_FLOOR", "LOW_SCORE", "BELOW_THRESHOLD"):
                                        _sra_univ_score_floor += 1
                                if _today_cnt > 0:
                                    _sra_univ_candidates = _today_cnt
                                    _sra_univ_data_ok    = _today_cnt
                                    _sra_univ_scan_ok    = True
                                break
                except Exception:
                    pass

            # Fallback: JSON candidate stores
            for _jp in [_app_root_sra / "data" / "prepared_candidates.json",
                        _app_root_sra / "data" / "daily_candidates.json",
                        _app_root_sra / "data" / "candidates.json"]:
                if _jp.exists() and _sra_univ_candidates == 0:
                    try:
                        import json as _json_sra
                        _jd = _json_sra.loads(_jp.read_text())
                        _jl = _jd if isinstance(_jd, list) else list(_jd.values())
                        _sra_univ_candidates = len(_jl)
                        _sra_univ_data_ok    = _sra_univ_candidates
                        _sra_univ_scan_ok    = _sra_univ_candidates > 0
                        _sra_univ_trigger    = "SCHEDULER"
                    except Exception:
                        pass

            _sra_univ_coverage = round(100 * _sra_univ_data_ok / max(_sra_univ_candidates, 1), 1) if _sra_univ_candidates > 0 else 0.0

            log.info(
                "[UniverseGenerationAudit] date=%s scan_executed=%s trigger_source=%s "
                "universe_attempted=%d data_ok=%d data_failed=%d coverage_pct=%.1f%% "
                "sector_cap_removals=%d score_floor_removals=%d final_candidates_written=%d "
                "phase=%s prepared_universe_active=%s last_level_update=%s",
                _sra_today, _sra_univ_scan_ok, _sra_univ_trigger,
                _sra_univ_candidates, _sra_univ_data_ok, _sra_univ_data_fail,
                _sra_univ_coverage, _sra_univ_sec_cap, _sra_univ_score_floor,
                _sra_univ_candidates, _sra_univ_phase, _sra_univ_active,
                _sra_univ_last_upd,
            )

            # ── PHASE 2: Premarket Refinement ─────────────────────────────
            # Inferred from candidate timestamps: if any candidate has a refined_at
            # or prepared_at between 08:00-09:30 today, the refiner ran.
            _sra_pm_ran         = False
            _sra_pm_cands_after = _sra_univ_candidates
            _sra_pm_reason      = "NO_REFINEMENT_RECORD_FOUND"

            for _cdb in _sra_open_dbs():
                try:
                    with _sq3_sra.connect(str(_cdb)) as _cc:
                        for _tbl in _sra_tables(_cc):
                            if any(k in _tbl.lower() for k in ("candidate", "universe", "refine")):
                                _pmrows = _sra_query(
                                    _cc,
                                    f"SELECT * FROM {_tbl} WHERE "
                                    f"COALESCE(refined_at, prepared_at, created_at) >= ? "
                                    f"AND COALESCE(refined_at, prepared_at, created_at) < ? "
                                    f"ORDER BY rowid DESC LIMIT 50",
                                    (_sra_today + " 08:00:00", _sra_today + " 09:30:00"),
                                )
                                if _pmrows:
                                    _sra_pm_ran         = True
                                    _sra_pm_cands_after = len(_pmrows)
                                    _sra_pm_reason      = "REFINEMENT_INFERRED_FROM_DB"
                                    break
                except Exception:
                    pass

            if not _sra_pm_ran:
                if _sra_univ_candidates == 0:
                    _sra_pm_reason = "NO_GAP_DATA"
                elif _sra_now.hour < 8:
                    _sra_pm_reason = "PRE_SCHEDULE"
                else:
                    _sra_pm_reason = "NO_REFINEMENT_REQUIRED"

            log.info(
                "[PremarketReadinessAudit] date=%s refiner_executed=%s "
                "candidates_before=%d candidates_after=%d "
                "no_change_reason=%s",
                _sra_today, _sra_pm_ran,
                _sra_univ_candidates, _sra_pm_cands_after,
                _sra_pm_reason if not _sra_pm_ran else "none",
            )

            # ── PHASE 3: Candidate Freshness ──────────────────────────────
            _sra_cf_count  = 0
            _sra_cf_fresh  = 0
            _sra_cf_expire = 0
            _sra_cf_inval  = 0
            _sra_cf_ages   = []
            _sra_cf_ttl    = 480  # 8h default

            try:
                import config as _cfg_sra
                for _a in ("CANDIDATE_TTL_MINUTES", "UNIVERSE_TTL_MINUTES"):
                    if hasattr(_cfg_sra, _a):
                        _sra_cf_ttl = getattr(_cfg_sra, _a)
                        break
            except Exception:
                pass

            for _cdb in _sra_open_dbs():
                try:
                    with _sq3_sra.connect(str(_cdb)) as _cc:
                        for _tbl in _sra_tables(_cc):
                            if any(k in _tbl.lower() for k in ("candidate", "universe")):
                                _cfrows = _sra_query(_cc, f"SELECT * FROM {_tbl} ORDER BY rowid DESC LIMIT 200")
                                if not _cfrows:
                                    continue
                                for _r in _cfrows:
                                    _ts = None
                                    for _tf in ("prepared_at", "last_refresh_time", "refreshed_at", "created_at"):
                                        if _tf in _r and _r[_tf]:
                                            _ts = _r[_tf]
                                            break
                                    _age_m = _sra_age_min(_ts)
                                    if _age_m is not None:
                                        _sra_cf_ages.append(_age_m)
                                        if _age_m > _sra_cf_ttl:
                                            _sra_cf_expire += 1
                                        else:
                                            _sra_cf_fresh += 1
                                    else:
                                        _sra_cf_fresh += 1
                                    if _r.get("invalidated") or _r.get("is_invalid"):
                                        _sra_cf_inval += 1
                                _sra_cf_count = _sra_cf_fresh + _sra_cf_expire + _sra_cf_inval
                                break
                except Exception:
                    pass

            _sra_cf_avg_age = round(sum(_sra_cf_ages) / len(_sra_cf_ages), 1) if _sra_cf_ages else None
            _sra_cf_max_age = round(max(_sra_cf_ages), 1) if _sra_cf_ages else None

            log.info(
                "[CandidateFreshnessAudit] date=%s candidate_count=%d "
                "fresh=%d expired=%d invalidated=%d "
                "avg_age_minutes=%s oldest_age_minutes=%s ttl_minutes=%d ttl_rejected=%d",
                _sra_today, _sra_cf_count,
                _sra_cf_fresh, _sra_cf_expire, _sra_cf_inval,
                _sra_cf_avg_age, _sra_cf_max_age, _sra_cf_ttl, _sra_cf_expire,
            )

            # ── PHASE 4: Refresh Validation — top-20 before execution ─────
            _sra_rv_refreshed = 0
            _sra_rv_stale     = 0
            _sra_rv_target    = 30  # minutes
            _sra_rv_stale_flag = False

            try:
                import config as _cfg_sra2
                for _a2 in ("CANDIDATE_REFRESH_TARGET_MINUTES", "REFRESH_TARGET_MINUTES",
                            "MAX_CANDIDATE_AGE_MINUTES"):
                    if hasattr(_cfg_sra2, _a2):
                        _sra_rv_target = getattr(_cfg_sra2, _a2)
                        break
            except Exception:
                pass

            for _cdb in _sra_open_dbs():
                try:
                    with _sq3_sra.connect(str(_cdb)) as _cc:
                        for _tbl in _sra_tables(_cc):
                            if any(k in _tbl.lower() for k in ("candidate", "universe")):
                                _rvrows = _sra_query(
                                    _cc,
                                    f"SELECT * FROM {_tbl} ORDER BY "
                                    f"COALESCE(score, composite_score, rank_score, 0) DESC LIMIT 20"
                                )
                                if not _rvrows:
                                    _rvrows = _sra_query(_cc, f"SELECT * FROM {_tbl} LIMIT 20")
                                for _r in _rvrows:
                                    _ts = None
                                    for _tf in ("last_refresh_time", "refreshed_at", "prepared_at"):
                                        if _tf in _r and _r[_tf]:
                                            _ts = _r[_tf]
                                            break
                                    _age_m = _sra_age_min(_ts)
                                    if _age_m is not None and _age_m > _sra_rv_target:
                                        _sra_rv_stale += 1
                                        _sra_rv_stale_flag = True
                                        _sym = _r.get("symbol", _r.get("ticker", "?"))
                                        log.warning(
                                            "[RefreshValidationAudit] STALE symbol=%s "
                                            "age_minutes=%.1f freshness_target_minutes=%d "
                                            "stale_before_execution=True",
                                            _sym, _age_m, _sra_rv_target,
                                        )
                                    else:
                                        _sra_rv_refreshed += 1
                                break
                except Exception:
                    pass

            log.info(
                "[RefreshValidationAudit] date=%s top_n=%d refreshed=%d stale=%d "
                "stale_before_execution=%s freshness_target_minutes=%d",
                _sra_today, _sra_rv_refreshed + _sra_rv_stale,
                _sra_rv_refreshed, _sra_rv_stale,
                _sra_rv_stale_flag, _sra_rv_target,
            )

            # ── PHASE 5: Signal Readiness ──────────────────────────────────
            _sra_trades_today    = 0
            _sra_open_positions  = 0
            _sra_exec_eligible   = 0

            try:
                import csv as _csv_sra
                _cpath = _app_root_sra / "data" / "paper_trades.csv"
                if _cpath.exists():
                    with _cpath.open() as _cf:
                        for _cr in _csv_sra.DictReader(_cf):
                            _cts = _cr.get("timestamp", _cr.get("time", _cr.get("date", "")))
                            if _sra_today in str(_cts):
                                _sra_trades_today += 1
            except Exception:
                pass

            try:
                _positions = getattr(self.order_manager, "_positions",
                                     getattr(self.order_manager, "positions", {}))
                _sra_open_positions = len(_positions)
            except Exception:
                pass

            try:
                _om_stats = getattr(self.order_manager, "get_stats",
                                    getattr(self.order_manager, "stats", None))
                if callable(_om_stats):
                    _st = _om_stats()
                    _sra_exec_eligible = _st.get("execution_eligible",
                                                  _st.get("eligible_signals", 0))
            except Exception:
                pass

            log.info(
                "[SignalReadinessAudit] date=%s prepared_candidates=%d "
                "execution_eligible=%d open_positions=%d trades_today=%d",
                _sra_today, _sra_univ_candidates,
                _sra_exec_eligible, _sra_open_positions, _sra_trades_today,
            )

            # ── PHASE 6: Pipeline Readiness Assessment ─────────────────────
            _sra_blockers    = []
            _sra_dom_blocker = "NONE"
            _sra_sec_blocker = None

            if _sra_univ_candidates == 0:
                _sra_blockers.append("NO_UNIVERSE_CANDIDATES")
            if _sra_cf_expire > _sra_cf_fresh:
                _sra_blockers.append("MAJORITY_CANDIDATES_STALE")
            if _sra_rv_stale_flag:
                _sra_blockers.append(f"STALE_TOP_CANDIDATES_{_sra_rv_stale}")

            try:
                _ca_path = _app_root_sra / "data" / "ca_quarantine.json"
                if _ca_path.exists():
                    import json as _json_sra2
                    _ca = _json_sra2.loads(_ca_path.read_text())
                    _ca_count = len(_ca) if isinstance(_ca, (list, dict)) else 0
                    if _ca_count > 0:
                        _sra_blockers.append(f"CA_QUARANTINE_{_ca_count}_POSITIONS")
            except Exception:
                pass

            # Check daily P&L for risk-guardian trigger
            try:
                _cpath2 = _app_root_sra / "data" / "paper_trades.csv"
                if _cpath2.exists():
                    import csv as _csv_sra2
                    _today_pnl = 0.0
                    with _cpath2.open() as _cf2:
                        for _cr2 in _csv_sra2.DictReader(_cf2):
                            _ts2 = _cr2.get("timestamp", _cr2.get("date", ""))
                            if _sra_today in str(_ts2):
                                try:
                                    _today_pnl += float(_cr2.get("pnl", _cr2.get("realized_pnl", 0)) or 0)
                                except Exception:
                                    pass
                    if _today_pnl < -50000:
                        _sra_blockers.append(f"DAILY_LOSS_LIMIT_pnl={_today_pnl:.0f}")
            except Exception:
                pass

            if _sra_blockers:
                _sra_dom_blocker = _sra_blockers[0]
                _sra_sec_blocker = _sra_blockers[1] if len(_sra_blockers) > 1 else None

            log.info(
                "[PipelineReadinessAssessment] date=%s dominant_blocker=%s "
                "secondary_blocker=%s all_blockers=%s open_positions=%d trades_today=%d",
                _sra_today, _sra_dom_blocker, _sra_sec_blocker,
                _sra_blockers, _sra_open_positions, _sra_trades_today,
            )

            # ── PHASE 7: System Readiness Report (Final Score) ─────────────
            _sra_score_univ   = 100 if _sra_univ_candidates >= 10 else (50 if _sra_univ_candidates > 0 else 0)
            _sra_score_pm     = 100 if _sra_pm_ran else (100 if _sra_now.hour < 8 else 20)
            _sra_cf_total     = max(_sra_cf_fresh + _sra_cf_expire + _sra_cf_inval, 1)
            _sra_score_fresh  = int(100 * _sra_cf_fresh / _sra_cf_total) if _sra_cf_count > 0 else 0
            _sra_rv_total     = max(_sra_rv_refreshed + _sra_rv_stale, 1)
            _sra_score_refr   = int(100 * _sra_rv_refreshed / _sra_rv_total) if (_sra_rv_refreshed + _sra_rv_stale) > 0 else (0 if _sra_univ_candidates > 0 else 50)
            _sra_score_sig    = 100 if _sra_trades_today > 0 else (70 if _sra_open_positions > 0 else (30 if _sra_univ_candidates > 0 else 0))
            _sra_score_exec   = max(0, 100 - len(_sra_blockers) * 20)
            _sra_overall      = (_sra_score_univ + _sra_score_pm + _sra_score_fresh + _sra_score_refr + _sra_score_sig + _sra_score_exec) // 6
            _sra_status       = "READY" if _sra_overall >= 75 else ("PARTIAL" if _sra_overall >= 45 else "NOT_READY")
            _sra_reco         = "SYSTEM_HEALTHY" if _sra_overall >= 75 else ("MONITOR" if _sra_overall >= 45 else "ACTION_REQUIRED")

            log.info(
                "[SystemReadinessReport] date=%s "
                "universe_generation=%d premarket_refinement=%d candidate_freshness=%d "
                "refresh_health=%d signal_readiness=%d execution_readiness=%d "
                "overall=%d overall_status=%s recommendation=%s",
                _sra_today,
                _sra_score_univ, _sra_score_pm, _sra_score_fresh,
                _sra_score_refr, _sra_score_sig, _sra_score_exec,
                _sra_overall, _sra_status, _sra_reco,
            )

        except Exception as _sra_exc:
            log.debug("[SystemReadinessAudit] EOD phase skipped: %s", _sra_exc)

        # ── Phase 7: Re-entry audit summary ───────────────────────────────
        try:
            _reentry_events = self.order_manager.get_reentry_summary()
            _re_count  = len(_reentry_events)
            _re_same   = sum(1 for e in _reentry_events if e.get("same_direction"))
            _re_opp    = _re_count - _re_same
            _re_fast   = sum(1 for e in _reentry_events if e.get("gap_seconds", 9999) < 1800)
            log.info(
                "[ReEntrySummary] count=%d same_dir=%d opposite_dir=%d "
                "rapid_reentry_under30min=%d",
                _re_count, _re_same, _re_opp, _re_fast,
            )
        except Exception as _re_exc:
            log.debug("[EOD] ReEntrySummary failed: %s", _re_exc)

        # Print end-of-day diagnostics
        self.bus.print_stats()
        self.task_queue.print_stats()

        # V2.5: Shadow audit summary — decision-gate verdict for the day
        try:
            from opportunity_engine.delta_refresh_shadow import log_shadow_audit_summary as _lsas
            _lsas()
        except Exception as _shadow_exc:
            log.debug("[ShadowAuditSummary] Skipped: %s", _shadow_exc)

        # ── Patch 8: Prepared Universe Audit (shadow validation report) ───────
        # Compares today's prepared candidates vs actually-traded symbols.
        # Emits [PreparedUniverseAudit] — the primary activation-readiness report.
        # Always runs (even when USE_PREPARED_UNIVERSE=False) so shadow data
        # accumulates before activation.
        try:
            self._run_prepared_universe_audit(trades)
        except Exception as _audit_exc:
            log.debug("[PreparedUniverseAudit] Skipped: %s", _audit_exc)

        # ── Section 5: Exploration Performance Audit (EOD) ───────────────────
        # Emits [ExplorationAudit] — primary calibration telemetry for deciding
        # when to increase EXPLORATION_BUDGET_PCT beyond the soft-activation 3%.
        try:
            self._run_exploration_audit(trades)
        except Exception as _exp_exc:
            log.debug("[ExplorationAudit] Skipped: %s", _exp_exc)

        # ── Section 6: Daily Pipeline Forensic Summary (EOD) ────────────────
        # Emits [PipelineForensicSummary] — master daily observability report.
        # Purely observational, no behavioral mutation.
        try:
            from control_tower.pipeline_forensic_reporter import get_forensic_reporter as _gfr
            _gfr().emit_daily_summary()
        except Exception as _frs_exc:
            log.debug("[PipelineForensicSummary] Skipped: %s", _frs_exc)

        # ── Priority 7 (TelemetryCoverageAudit): meta-audit of all audit modules ──
        # Probes all 6 Forensic Refinement audit modules, reports coverage,
        # warns on dark (zero-activity) modules, and calls emit_eod_report()
        # on each — so all EOD forensic summaries fire from this single call.
        try:
            from control_tower.telemetry_coverage_audit import (
                get_telemetry_coverage_audit as _gtca,
            )
            _gtca().emit_coverage_report()
        except Exception as _tca_exc:
            log.debug("[TelemetryCoverageAudit] Skipped: %s", _tca_exc)

        # ── InvalidationEffectivenessReport: 5-section EOD invalidation summary ──
        # Crosses persistent invalidation_state.json with current store to
        # classify genuine vs feed-induced, recovery rates, and recurring symbols.
        try:
            from opportunity_engine.invalidation_tracker import get_invalidation_tracker as _git_eod
            _git_eod().emit_session_summary()
        except Exception as _inv_eod_exc:
            log.debug("[InvalidationEffectivenessReport] Skipped: %s", _inv_eod_exc)

        # ── MarketLearningCoordinator — EOD learning pipeline ─────────────
        # MLC owns AMLS + DRE + IDR refresh + PIG refresh (resolves O-ADD-001).
        # Invoked once per EOD cycle. Failure never aborts the workflow.
        try:
            if getattr(self, "mlc", None) is not None:
                _mlc_run = self.mlc.run_learning_pipeline(trades=trades)
                _mlc_tel = _mlc_run.telemetry
                log.info(
                    "[MLC] health=%s duration_ms=%.0f "
                    "dna_updated=%s idr_writes=%d pig_refresh=%s dre_reinforced=%d",
                    _mlc_run.health.value,
                    _mlc_run.total_duration_ms or 0.0,
                    _mlc_tel.dna_updated       if _mlc_tel else False,
                    _mlc_tel.repository_updates if _mlc_tel else 0,
                    _mlc_tel.gateway_refresh   if _mlc_tel else False,
                    _mlc_tel.dna_reinforced    if _mlc_tel else 0,
                )
            else:
                log.debug("[MLC] MarketLearningCoordinator not available — skipping EOD pipeline.")
        except Exception as _mlc_eod_exc:
            log.warning("[MLC] EOD pipeline failed (non-critical): %s", _mlc_eod_exc)

        # ── FINAL_TRADING_ARCHITECTURE_SHADOW_001 — daily shadow-day generator ──
        # Produces the 20+20 → C2 top-5+5 record that feeds KSL-001 below.
        # Fully DB-driven (ohlcv_daily), idempotent (skips already-processed
        # dates), read-only observation. Zero CandidateStore/broker/order calls.
        try:
            from scripts.final_trading_architecture_shadow_001 import run_shadow_day as _run_shadow_day
            _sd_t0 = time.monotonic()
            _sd_result = _run_shadow_day()
            _sd_ms = round((time.monotonic() - _sd_t0) * 1000, 1)
            log.info(
                "[V3ShadowDay] success=%s skipped=%s trade_date=%s duration_ms=%.1f",
                _sd_result.get("success"),
                _sd_result.get("skipped", False),
                _sd_result.get("trade_date", ""),
                _sd_ms,
            )
        except Exception as _sd_exc:
            log.warning("[V3ShadowDay] Shadow-day generation failed (non-critical): %s", _sd_exc)

        # ── DTA-SHADOW-BACKFILL-001 ─────────────────────────────────────────
        # Root-cause fix: run_shadow_day() above always runs SAME-DAY, where
        # T+1 opening prices structurally don't exist yet -- so the top-5-
        # per-direction C2 selection was silently selecting 0 stocks in both
        # directions, every day (confirmed live: c2_up_selected=0,
        # c2_down_selected=0, t1_data_available=False). This re-processes
        # the PREVIOUS trading date now that its T+1 (today's) data exists,
        # so the real top-5-per-direction selection can finally compute.
        # No-op once a date already has a genuine selection recorded.
        try:
            from scripts.final_trading_architecture_shadow_001 import run_shadow_day_backfill as _run_shadow_backfill
            _sdb_t0 = time.monotonic()
            _sdb_result = _run_shadow_backfill()
            _sdb_ms = round((time.monotonic() - _sdb_t0) * 1000, 1)
            log.info(
                "[V3ShadowBackfill] success=%s skipped=%s trade_date=%s "
                "c2_up_selected=%s c2_down_selected=%s duration_ms=%.1f",
                _sdb_result.get("success"),
                _sdb_result.get("skipped", False),
                _sdb_result.get("trade_date") or _sdb_result.get("backfill_of", ""),
                _sdb_result.get("c2_up_selected"), _sdb_result.get("c2_down_selected"),
                _sdb_ms,
            )
        except Exception as _sdb_exc:
            log.warning("[V3ShadowBackfill] Backfill failed (non-critical): %s", _sdb_exc)

        # ── DTA-SHADOW-BACKLOG-CATCHUP-001 ──────────────────────────────────
        # Root-cause fix: the single-date backfill above only ever checks the
        # ONE date immediately before "latest" -- a day the EOD pipeline
        # didn't run (or crashed) on permanently loses its one-shot backfill
        # chance, since "latest"/"previous" both advance day by day.
        # Confirmed live: 2026-09-04 through 2026-09-11 (6 trading days)
        # never received a real C2 selection this way. This retries every
        # still-unresolved recent date (bounded per run), so a missed day is
        # eventually caught up rather than lost forever.
        try:
            from scripts.final_trading_architecture_shadow_001 import run_shadow_backlog_catchup as _run_shadow_catchup
            _sdc_t0 = time.monotonic()
            _sdc_result = _run_shadow_catchup()
            _sdc_ms = round((time.monotonic() - _sdc_t0) * 1000, 1)
            log.info(
                "[V3ShadowBacklogCatchup] checked=%d unresolved=%d processed=%s "
                "still_remaining=%d duration_ms=%.1f",
                _sdc_result.get("scoreable_dates_checked", 0),
                _sdc_result.get("unresolved_found", 0),
                _sdc_result.get("dates_processed", []),
                _sdc_result.get("still_remaining", 0),
                _sdc_ms,
            )
        except Exception as _sdc_exc:
            log.warning("[V3ShadowBacklogCatchup] Catchup failed (non-critical): %s", _sdc_exc)

        # ── KSL-001: Knowledge System Learning feedback loop ──────────────────
        # Runs every EOD after all learning stages complete.
        # Guards on shadow file existence — now populated daily by V3ShadowDay above.
        # Never modifies trading engine, orders, risk control, or positions.
        try:
            from pathlib import Path as _ksl_chk
            _ksl_shadow = _ksl_chk(__file__).resolve().parents[1] / "data" / "logs" / "final_trading_architecture_shadow_001.jsonl"
            if _ksl_shadow.exists():
                from scripts.knowledge_system.knowledge_feedback_loop_001 import run_loop as _ksl_run
                _ksl_t0 = time.monotonic()
                _ksl_result = _ksl_run(seed_historical=False)
                _ksl_ms = round((time.monotonic() - _ksl_t0) * 1000, 1)
                log.info(
                    "[KSL-001] EOD loop complete: new_evidence=%d patterns=%d "
                    "new_questions=%d proposals=%d hypotheses=%d duration_ms=%.1f",
                    _ksl_result.get("new_evidence_records", 0),
                    _ksl_result.get("patterns_detected", 0),
                    _ksl_result.get("new_questions_generated", 0),
                    _ksl_result.get("proposals_built", 0),
                    _ksl_result.get("hypotheses_registered", 0),
                    _ksl_ms,
                )
            else:
                log.debug("[KSL-001] Shadow source not found — KSL loop skipped (VPS mode).")
        except Exception as _ksl_exc:
            log.warning("[KSL-001] Feedback loop failed (non-critical): %s", _ksl_exc)

        # ── LOL: EOD outcome fill — fills pending learning observations ─────────
        # Fills counterfactual outcomes for all pending signals (T+1..T+5 price data).
        # Non-blocking; never modifies executed orders or risk controls.
        try:
            from learning_system.learning_observation_ledger import get_lol as _get_lol_eod
            _lol_eod_result = _get_lol_eod().fill_pending_outcomes()
            if _lol_eod_result.get("processed", 0):
                log.info(
                    "[LOL-EOD] Outcome fill: processed=%d skipped_pending=%d no_data=%d",
                    _lol_eod_result.get("processed", 0),
                    _lol_eod_result.get("skipped_pending", 0),
                    _lol_eod_result.get("skipped_no_data", 0),
                )
        except Exception as _lol_eod_exc:
            log.debug("[LOL-EOD] Outcome fill skipped: %s", _lol_eod_exc)

        # ── LOL→KDA: Evidence bridge — ingest LOL outcomes into knowledge ledger ─
        # Runs after fill_pending_outcomes so OUTCOME_OBSERVED records are ready.
        # Converts LOL outcome_class → EVIDENCE records in knowledge_evidence_ledger.jsonl.
        # Non-blocking; never modifies execution, risk, or broker layers.
        try:
            from learning_system.lol_evidence_bridge import ingest_lol_outcomes as _lol_bridge
            _lol_bridge_result = _lol_bridge()
            _lol_new    = _lol_bridge_result.get("new_records", 0) or _lol_bridge_result.get("lol_evidence_created", 0)
            _lol_pend   = _lol_bridge_result.get("lol_pending", 0)
            _lol_skip   = _lol_bridge_result.get("skipped", 0) or _lol_bridge_result.get("lol_evidence_duplicate", 0)
            _lol_fail   = _lol_bridge_result.get("lol_evidence_failed", 0)
            _lol_result = _lol_bridge_result.get("last_run_result", "")
            if _lol_new:
                log.info(
                    "[LOL-BRIDGE] Evidence ingested: new=%d skipped=%d failed=%d pending=%d",
                    _lol_new, _lol_skip, _lol_fail, _lol_pend,
                )
            elif _lol_result == "NO_ELIGIBLE_OUTCOMES":
                log.warning(
                    "[LOL-BRIDGE] 0 eligible outcomes — all %d LOL records still pending "
                    "EOD fill. EOD learning will produce 0 evidence tonight. "
                    "This is EXPECTED when no trades were closed today.",
                    _lol_pend,
                )
            else:
                log.info(
                    "[LOL-BRIDGE] No new evidence. result=%s new=%d skip=%d fail=%d pend=%d",
                    _lol_result, _lol_new, _lol_skip, _lol_fail, _lol_pend,
                )
        except Exception as _lol_bridge_exc:
            log.error("[LOL-BRIDGE] Bridge error (non-critical): %s", _lol_bridge_exc)

        # ── K-001: Failure taxonomy — classify today's outcome records ──────────
        try:
            from learning_system.failure_taxonomy import write_failure_summary as _fail_tax
            import json as _ftjson
            from pathlib import Path as _FTPath
            _today_str   = __import__("datetime").date.today().isoformat()
            _lol_dir     = _FTPath("data/lol")
            _lol_recs_ft: list = []
            _lol_ft_file = _lol_dir / f"LOL_{_today_str}.jsonl"
            if _lol_ft_file.exists():
                with _lol_ft_file.open("r", encoding="utf-8") as _ft_fh:
                    for _ft_line in _ft_fh:
                        _ft_line = _ft_line.strip()
                        if _ft_line:
                            try:
                                _lol_recs_ft.append(_ftjson.loads(_ft_line))
                            except Exception:
                                pass
            if _lol_recs_ft:
                _ft_result = _fail_tax(_lol_recs_ft, trading_date=_today_str)
                log.info("[K-001] Failure taxonomy: classified=%d cats=%s",
                         _ft_result.get("total_classified", 0),
                         _ft_result.get("categories", {}))
        except Exception as _ft_exc:
            log.debug("[K-001] Failure taxonomy skipped: %s", _ft_exc)

        # ── K-003: Cross-signal aggregation EOD research record ───────────────
        # Summarises all signals generated today into a single window record.
        # Research-only; never modifies execution, risk, or strategy.
        try:
            from learning_system.cross_signal_aggregator import (
                record_signal_window as _record_sig_window,
            )
            _csa_signals = _eod_todays_signals
            _csa_snap    = getattr(self, "_last_snapshot", None)
            if _csa_signals and _csa_snap is not None:
                _csa_result = _record_sig_window(_csa_signals, _csa_snap,
                                                 trading_date=_today_str)
                log.info("[K-003] Cross-signal: %d signals aggregated",
                         _csa_result.get("total_signals", 0))
        except Exception as _csa_exc:
            log.debug("[K-003] Cross-signal aggregation skipped: %s", _csa_exc)

        # ── KLP-002: fill pending KLP observations ───────────────────────────
        # Runs every EOD; processes yesterday's and earlier pending observations.
        # Never modifies executed orders, positions, or risk controls.
        try:
            from opportunity_engine.klp_outcome_engine import get_klp_outcome_engine as _get_klpe
            _klpe_result = _get_klpe().fill_pending_outcomes()
            if _klpe_result.get("processed", 0):
                log.info(
                    "[KLP-002] Outcome fill: processed=%d skipped_pending=%d "
                    "skipped_no_data=%d",
                    _klpe_result.get("processed", 0),
                    _klpe_result.get("skipped_pending", 0),
                    _klpe_result.get("skipped_no_data", 0),
                )
        except Exception as _klpe_exc:
            log.debug("[KLP-002] Outcome engine skipped: %s", _klpe_exc)

        # ── D-008: HBE daily persistence snapshot ─────────────────────────────
        try:
            from opportunity_engine.historical_behaviour_engine import (
                HistoricalBehaviourEngine as _HBE,
            )
            _hbe_snap = _HBE()
            _hbe_snap.load_outcomes()
            _hbe_snap.write_daily_snapshot()
            log.info("[HBE] Daily snapshot written: %d outcomes.", _hbe_snap.get_outcome_count())
        except Exception as _hbe_snap_exc:
            log.debug("[HBE] Daily snapshot skipped: %s", _hbe_snap_exc)

        # ── KDA-003: EOD knowledge update — outcomes, comparisons, authority ──
        # DTA-KDP-EOD-FIX-001 root-cause fix: the previous call here always
        # passed trading_date=today, but outcome evaluation requires bars
        # STRICTLY AFTER decision_date -- a same-day decision can never have
        # any, so outcomes_evaluated was mathematically guaranteed to be 0
        # every single day in production (confirmed via live logs: 304
        # decisions/day, 0 evaluated, ~250+ wasted yfinance calls). Now calls
        # the backfill variant, which correctly evaluates a bounded batch of
        # already-matured PAST ledger dates instead (tracked via its own
        # state file so each date is only ever processed once).
        # SHADOW_ONLY — no broker calls, no orders, no execution authority changes.
        # Failure here is non-critical: logged as debug and cycle continues.
        if self.knowledge_pipeline is not None:
            try:
                _kda_eod = self.knowledge_pipeline.run_eod_outcome_backfill()
                if _kda_eod.get("status") == "OK":
                    log.info(
                        "[KDA-003] EOD backfill: dates=%s outcomes_evaluated=%d "
                        "last_evaluated=%s remaining_backlog=%d",
                        _kda_eod.get("dates_processed", []),
                        _kda_eod.get("total_outcomes_evaluated", 0),
                        _kda_eod.get("last_evaluated_date", "?"),
                        _kda_eod.get("remaining_backlog", 0),
                    )
                    # GAP-008: notify operator when authority gate advances
                    _kda_auth_report = (_kda_eod.get("authority_report") or {})
                    _kda_gate = str(_kda_auth_report.get("authority_status", "") or "")
                    if _kda_gate and _kda_gate not in ("NOT_VALIDATED", "") and self.notifier:
                        _total = _kda_auth_report.get("total_decisions", 0)
                        _acc   = _kda_auth_report.get("direction_accuracy")
                        _acc_s = f"{_acc:.1%}" if _acc is not None else "N/A"
                        self.notifier.market_alert(
                            "🧠 KDA Authority Update",
                            f"KDA shadow authority: <b>{_kda_gate}</b>\n"
                            f"Decisions: {_total} | Direction accuracy: {_acc_s}\n"
                            f"Use /kda for full details.",
                        )
            except Exception as _kda_eod_exc:
                log.debug("[KDA-003] EOD update error (non-critical): %s", _kda_eod_exc)

        # ── KDA-CRE-001: autonomous constant refinement (fully automated) ────
        # Checks whether any of KDA's 3 live evidence-gate constants
        # (_ESS_DECISION_ELIGIBLE, _STABILITY_DECISION_MIN,
        # _CONTRADICTION_DECISION_MIN) have enough new, statistically-
        # validated evidence to justify a bounded, shadow-tested change.
        # No human step at any transition. Self-inert until real outcome
        # data clears its guardrails (evidence volume + dynamic cooldown).
        try:
            from research_governance.governor import require_running
            require_running("kda_constant_refinement")
            from knowledge_authority.kda_constant_refinement_engine import run_daily_refinement_check
            _kda_cre = run_daily_refinement_check()
            _kda_cre_acted = {
                k: v for k, v in _kda_cre.get("per_constant", {}).items()
                if v.get("status") not in ("WAITING_FOR_EVIDENCE", None)
            }
            if _kda_cre_acted:
                log.info("[KDA-CRE] Constant refinement activity: %s", _kda_cre_acted)
        except Exception as _kda_cre_exc:
            log.debug("[KDA-CRE] refinement check error (non-critical): %s", _kda_cre_exc)

        # ── Self-Learning Ecosystem Phase 4: rejection-attribution monitor ────
        # Resolves PENDING rejection_audit.db rows (>=7 calendar days old) via
        # real yfinance follow-through prices, then recomputes per-reason
        # reliability stats. Pure observability -- advisory only, not wired
        # into any live risk/decision gate. Fully automated, no human step.
        try:
            from analysis.rejection_attribution_monitor import run_daily_rejection_attribution
            _rej_attr = run_daily_rejection_attribution()
            if _rej_attr.get("status") == "OK" and _rej_attr.get("resolved", 0):
                log.info(
                    "[RejectionAttribution] resolved=%d skipped_immature=%d "
                    "skipped_no_data=%d pending_remaining=%d reliable_reasons=%s",
                    _rej_attr.get("resolved", 0),
                    _rej_attr.get("skipped_immature", 0),
                    _rej_attr.get("skipped_no_data", 0),
                    _rej_attr.get("pending_remaining", 0),
                    _rej_attr.get("reasons_with_min_sample", []),
                )
        except Exception as _rej_attr_exc:
            log.debug("[RejectionAttribution] monitor error (non-critical): %s", _rej_attr_exc)

        # ── Broker-vs-journal P&L reconciliation (read-only) ─────────────────
        # Rebuilds realised P&L from Dhan's own fills and flags journal closes with no broker
        # fill (phantom exits) and days where the two disagree. Alerts only on newly seen phantoms.
        try:
            if not self.order_manager._paper_mode:
                from analysis.broker_pnl_reconciliation import run_daily_reconciliation
                _recon = run_daily_reconciliation(getattr(self.order_manager, "_broker", None))
                if _recon.get("status") == "OK":
                    log.info("[BrokerReconciliation] journal=%.2f broker=%.2f flagged_days=%d phantom=%d new_phantom=%d",
                             _recon["journal_total"], _recon["broker_total"], len(_recon["days_flagged"]),
                             len(_recon["phantom_closes"]), len(_recon["new_phantoms"]))
                    if _recon["new_phantoms"]:
                        from notifications.notifier_manager import get_notifier as _recon_ntf
                        _names = ", ".join(f"{p['symbol']} {p['date']}" for p in _recon["new_phantoms"][:6])
                        _recon_ntf().send_alert(
                            f"⚠️ <b>[BrokerReconciliation]</b> {len(_recon['new_phantoms'])} journal close(s) have no "
                            f"broker fill: {_names}. Learning evidence for these trades is not real.")
        except Exception as _recon_exc:
            log.debug("[BrokerReconciliation] error (non-critical): %s", _recon_exc)

        # ── Why-trades-fail summary (read-only): losing trades by cause, last 14 days ──
        try:
            from learning_system.exit_analytics import summarize_loss_causes
            _lc = summarize_loss_causes(14)
            if _lc["losers"]:
                log.info("[LossCauses] last %dd: %d losers of %d trades | %s",
                         _lc["window_days"], _lc["losers"], _lc["trades"], _lc["by_cause"])
        except Exception as _lc_exc:
            log.debug("[LossCauses] error (non-critical): %s", _lc_exc)

        # ── Experiment governor: flag experiments past their decision date ──
        try:
            from research_governance.governor import run_daily_check as _exp_check
            from notifications.notifier_manager import get_notifier as _exp_ntf
            _exp_check(notify=lambda m: _exp_ntf().send_alert("🧪 <b>[ExperimentGovernor]</b> " + m))
            from research_governance.scorecard import record_scorecard as _sc_rec
            _sc_rec()
            from research_governance.sleeves import record_daily as _sleeve_rec
            _sleeve_rec()
            from research_governance.scaleup_gate import record_daily as _scaleup_rec
            _scaleup_rec()
            from research_governance.decision_quality import record_daily as _dq_rec
            _dq_rec()
            from research_governance.event_day_rule import record_daily as _evd_rec
            _evd = _evd_rec()
            from research_governance.market_context import record_daily as _trend_rec, forward_check as _rk_fwd
            from research_governance.evidence_policy import record_daily as _ev_rec
            _ev_rec()
            _tr = _trend_rec()
            _rkf = _rk_fwd()
            if _rkf:
                log.info("[RiskForecast] mean |next-5-session move| by recorded state: %s", _rkf)
            if _tr.get("scored"):
                log.info("[TrendLedger] system regime view agrees with the independent trend label on %s of %d days",
                         _tr.get("agreement"), _tr["scored"])
            if _evd.get("would_block_n") or _evd.get("open_carry_n"):
                log.info("[EventDayRule] %s", _evd)
            from shadow_bench.bench import run_daily as _sb_run
            _sb = _sb_run()
            if _sb.get("components"):
                log.info("[ShadowBench] %s", {k: (v.get("resolved"), v.get("mean_excess_pct"), v.get("verdict"))
                                              for k, v in _sb["components"].items()})
        except Exception as _exp_exc:
            log.debug("[ExperimentGovernor] error (non-critical): %s", _exp_exc)

        # ── 7-day audit follow-up: standing execution-conversion metric ──────
        # Measures the approved -> actually-placed order rate daily (audit
        # found only 3/59 = 5% over 7 days, with zero prior visibility).
        # Pure observability -- reads control_tower.db only, writes only to
        # data/execution_conversion/daily_summary.jsonl. Never touches
        # execution_engine, risk_control, or any live decision path.
        try:
            from analysis.execution_conversion_monitor import run_daily_execution_conversion
            _exec_conv = run_daily_execution_conversion()
            if _exec_conv.get("status") == "OK":
                log.info(
                    "[ExecutionConversion] approved=%d placed=%d conversion_rate=%s "
                    "dominant_not_placed_reason=%s",
                    _exec_conv.get("approved", 0), _exec_conv.get("placed", 0),
                    _exec_conv.get("conversion_rate"),
                    _exec_conv.get("dominant_not_placed_reason"),
                )
        except Exception as _exec_conv_exc:
            log.debug("[ExecutionConversion] monitor error (non-critical): %s", _exec_conv_exc)

        # ── KLP→KSL: Knowledge evidence bridge (VPS-safe; no shadow JSONL needed) ──
        # Runs OUTSIDE the local shadow-file guard so completed KLP observations
        # reach the pattern/research pipeline on VPS.  Idempotent — re-runs
        # produce 0 new records when all outcomes are already ingested.
        # No broker calls, orders, execution, or PAPER_TRADING changes.
        try:
            from scripts.knowledge_system.knowledge_feedback_loop_001 import (
                run_klp_loop as _run_klp_loop,
            )
            _klp_ksl = _run_klp_loop()
            log.info(
                "[KLP-KSL] Bridge: klp_ingested=%d patterns=%d "
                "questions=%d proposals=%d health_written=%s",
                _klp_ksl.get("klp_evidence_ingested", 0),
                _klp_ksl.get("patterns_detected", 0),
                _klp_ksl.get("new_questions_generated", 0),
                _klp_ksl.get("proposals_built", 0),
                _klp_ksl.get("health_written", False),
            )
        except Exception as _klp_ksl_exc:
            log.warning("[KLP-KSL] Knowledge bridge failed (non-critical): %s", _klp_ksl_exc)

        try:
            from scripts.knowledge_system.universe_selection_learning import run_universe_learning
            _universe_learning = run_universe_learning()
            log.info("[UniverseLearning] Outcomes/research: %s", _universe_learning)
        except Exception:
            log.warning("[UniverseLearning] EOD research failed (non-critical)", exc_info=True)

        # Tag each resolved cohort's top movers by observable cause (gap, intraday trend,
        # volume surge, market/sector). Research only; no trading or risk gate reads it.
        try:
            from scripts.knowledge_system.mover_cause_attribution import run_mover_cause_attribution
            _cause_run = run_mover_cause_attribution()
            log.info("[CauseAttribution] %s", _cause_run)
        except Exception:
            log.warning("[CauseAttribution] failed (non-critical)", exc_info=True)

        # ── DTA-PHASE7-DISCOVERY-001: automatic fingerprint discovery + promotion ──
        # READ-ONLY, OBSERVATIONAL. Runs BEFORE Phase 2E so any fingerprint newly
        # promoted today is immediately trackable/scorable/validatable in this same
        # EOD cycle. Re-evaluates the 5 pre-specified, hypothesis-driven feature
        # combinations x both directions against an explicit, pre-specified bar
        # (overall_lift/rejected_only_lift >= 0.02, n>=15) — NOT a blind search.
        # Promotion writes only to data/discovered_fingerprints.json and
        # data/fingerprint_discovery_daily.jsonl. Zero reads/writes on V3 scoring,
        # C2 ranking, StrategyLab, KDA, DecisionEngine, Risk, or Execution, and
        # never influences any live trading decision. A failure here is logged
        # and never aborts EOD learning or trading.
        try:
            from scripts.knowledge_system.fingerprint_discovery_001 import (
                run_discovery_silent as _run_fp_discovery,
            )
            _disc_results = _run_fp_discovery()
            for _disc_r in _disc_results:
                if _disc_r.get("newly_promoted_today"):
                    log.info(
                        "[Phase7-Discovery] NEW research candidate promoted: %s (%s)",
                        _disc_r.get("name"), _disc_r.get("direction"),
                    )
        except Exception as _disc_exc:
            log.warning("[Phase7-Discovery] fingerprint discovery failed (non-critical): %s", _disc_exc)

        # ── DTA-PHASE2E-EOD-001: Selection-intelligence fingerprint tracker ──
        # READ-ONLY observation/learning layer. Runs after all evidence-
        # producing stages above (KSL-001, LOL-EOD, LOL-BRIDGE, KLP->KSL) so
        # it sees the latest resolved evidence. Extends the fingerprint
        # snapshot history in data/fingerprint_tracking_history.jsonl only —
        # zero reads/writes on V3 scoring, C2 ranking, StrategyLab, KDA,
        # DecisionEngine, Risk, or Execution, and never influences any live
        # trading decision. Idempotent per as-of-date (append_snapshot dedup).
        # A failure here is logged and never aborts EOD learning or trading.
        try:
            from scripts.knowledge_system.fingerprint_tracker_001 import (
                run_tracking_silent as _run_fp_tracking,
            )
            _fp_results = _run_fp_tracking()
            for _fp_r in _fp_results:
                log.info(
                    "[Phase2E-Tracker] fingerprint=%s as_of=%s new_snapshot=%s confidence=%s",
                    _fp_r.get("fingerprint_name"), _fp_r.get("as_of_date"),
                    _fp_r.get("wrote_new"), _fp_r.get("confidence"),
                )
        except Exception as _fp_exc:
            log.warning("[Phase2E-Tracker] fingerprint tracking failed (non-critical): %s", _fp_exc)

        # ── DTA-PHASE3-SELECTION-INTEL-001: daily missed-winner candidate scoring ──
        # READ-ONLY, OBSERVATIONAL. Runs after the Phase 2E fingerprint tracker
        # (same evidence, same idempotency-per-as-of-date pattern). Classifies
        # every candidate the shadow system already recorded into CONFIRMED_MATCH
        # / SELECTED_NO_MATCH / MISSED_WINNER_CANDIDATE / REJECTED_NO_MATCH and
        # writes to data/selection_intelligence_daily.jsonl only. Does NOT feed
        # KDA, DecisionEngine, StrategyLab, ExecutionEngine, or OrderManager —
        # this fingerprint has not cleared research/OOS validation, so per
        # standing policy it must not influence any live/paper trading path.
        # A failure here is logged and never aborts EOD learning or trading.
        try:
            from scripts.knowledge_system.selection_intelligence_001 import (
                run_daily_scoring_silent as _run_selection_intel,
            )
            _si_summary = _run_selection_intel()
            for _si_fp in _si_summary.get("per_fingerprint", []):
                log.info(
                    "[Phase3-SelectionIntel] fingerprint=%s as_of=%s n_candidates=%s "
                    "missed_winner_candidates=%s new_records=%s confidence=%s",
                    _si_fp.get("fingerprint_name"), _si_fp.get("as_of_date"),
                    _si_fp.get("n_candidates"), _si_fp.get("missed_winner_candidates"),
                    _si_fp.get("new_records_written"), _si_fp.get("confidence"),
                )
        except Exception as _si_exc:
            log.warning("[Phase3-SelectionIntel] scoring failed (non-critical): %s", _si_exc)

        # ── DTA-PHASE6-SHADOW-CHALLENGER-001: prospective challenger monitoring ──
        # READ-ONLY, OBSERVATIONAL. Runs Phase 5's promotion check fresh, then
        # for every CURRENTLY CHALLENGER_ELIGIBLE fingerprint records one more
        # day of Champion-vs-Challenger comparison — a forward-accumulating
        # shadow track record. Writes to data/shadow_challenger_daily.jsonl
        # only. Zero reads/writes on V3 scoring, C2 ranking, StrategyLab, KDA,
        # DecisionEngine, Risk, or Execution — no fingerprint currently
        # eligible is permitted to influence any live/paper trading decision.
        # A failure here is logged and never aborts EOD learning or trading.
        try:
            from scripts.knowledge_system.shadow_challenger_tracker_001 import (
                run_shadow_tracking_silent as _run_shadow_tracking,
            )
            _sc_results = _run_shadow_tracking()
            for _sc_r in _sc_results:
                if _sc_r.get("tracked_today"):
                    _sc_cum = _sc_r.get("cumulative", {})
                    log.info(
                        "[Phase6-ShadowChallenger] fingerprint=%s trade_date=%s new_entry=%s "
                        "cumulative_days=%s challenger_win_rate=%s",
                        _sc_r.get("fingerprint_name"), _sc_r.get("trade_date"),
                        _sc_r.get("wrote_new"), _sc_cum.get("n_days_tracked"),
                        _sc_cum.get("challenger_win_rate"),
                    )
                else:
                    log.debug(
                        "[Phase6-ShadowChallenger] fingerprint=%s skipped: %s",
                        _sc_r.get("fingerprint_name"), _sc_r.get("reason"),
                    )
        except Exception as _sc_exc:
            log.warning("[Phase6-ShadowChallenger] tracking failed (non-critical): %s", _sc_exc)

        # ── DTA-PHASE8-LIVE-CANDIDATE-001: controlled live-candidate check ──
        # READ-ONLY, OBSERVATIONAL, DORMANT MECHANISM. Runs after Phase 6 so it
        # sees that day's freshest shadow history. For every fingerprint at
        # PASS (Phase 7), additionally checks a stricter live-entry safety bar
        # (>=10 distinct shadow dates, >=60% day-win rate; fresh evidence after failure)
        # and refreshes data/controlled_live_candidates.json — recomputed fresh
        # every run, so any regression immediately withdraws a candidate.
        # Phase 9 reads this export for the existing bounded scanner evidence
        # bridge. KDA authority and all risk/execution gates are unchanged. A failure
        # here is logged and never aborts EOD learning or trading.
        try:
            from scripts.knowledge_system.controlled_live_candidates_001 import (
                run_live_candidate_check_silent as _run_live_candidate_check,
            )
            _lc_results = _run_live_candidate_check()
            for _lc_r in _lc_results:
                if _lc_r.get("controlled_live_candidate"):
                    log.info(
                        "[Phase8-LiveCandidate] %s (%s) is now a CONTROLLED_LIVE_CANDIDATE: %s",
                        _lc_r.get("name"), _lc_r.get("direction"), _lc_r.get("live_entry_reason"),
                    )
        except Exception as _lc_exc:
            log.warning("[Phase8-LiveCandidate] live-candidate check failed (non-critical): %s", _lc_exc)

        # ── DTA-PHASE9-SELECTION-ELIGIBILITY-001: PASS -> SELECTION_ELIGIBLE ──
        # THE FIRST STAGE IN THIS PIPELINE THAT ACTUALLY TOUCHES THE LIVE PATH.
        # Runs after Phase 8 so it sees the freshest CONTROLLED_LIVE_CANDIDATE
        # fingerprint list. For each such fingerprint, finds which symbols'
        # MOST RECENT (prior-close) evidence matches its pattern, and rebuilds
        # data/live_selection_eligibility.json fresh (rollback: a fingerprint
        # or symbol that stops matching disappears from the next day's file,
        # no manual withdrawal step). Also appends permanent ELIGIBLE/WITHDRAWN
        # entries to data/live_selection_eligibility_audit.jsonl.
        # opportunity_engine/equity_scanner_ai.py (the REAL live scanner) reads
        # this file once per scan() and, for any matching (symbol, direction),
        # attaches a small, bounded, configurable confidence nudge
        # (config.FINGERPRINT_EVIDENCE_BOOST_AMOUNT) plus a full audit
        # annotation on the TradeSignal itself — NEVER an override; the normal
        # debate/decision/risk/execution chain remains fully in control of the
        # final outcome. Gated by config.ENABLE_FINGERPRINT_EVIDENCE_IN_SCANNER
        # (default True — data-driven gate, not a manual-permission gate).
        # A failure here is logged and never aborts EOD learning or trading.
        try:
            from scripts.knowledge_system.live_selection_eligibility_001 import (
                run_eligibility_check_silent as _run_selection_eligibility,
            )
            _se_result = _run_selection_eligibility()
            log.info(
                "[Phase9-SelectionEligibility] eligible_fingerprints=%d matching_symbols=%d "
                "withdrawn=%d new_audit_entries=%d",
                _se_result.get("n_eligible_fingerprints", 0), _se_result.get("n_matching_symbols", 0),
                _se_result.get("n_withdrawn", 0), _se_result.get("new_audit_entries_written", 0),
            )
        except Exception as _se_exc:
            log.warning("[Phase9-SelectionEligibility] eligibility check failed (non-critical): %s", _se_exc)

        # DTA-EOD-RETRY-001: mark today COMPLETED only now that every stage
        # above has been reached. If the process freezes/crashes anywhere
        # before this point, the guard stays at STARTED and the next
        # invocation for the same day will retry the full pipeline instead
        # of silently skipping it.
        _write_eod_status("COMPLETED")
        log.info("[EOD] Learning pipeline marked COMPLETED for %s.", _today)

    def _run_prepared_universe_audit(self, trades: list) -> None:
        """
        Patch 8 — EOD prepared-universe audit.

        Compares:
          - Today's prepared candidates (from daily_candidates.json)
          - Actually-selected trade symbols (from closed + open orders today)
          - Missed opportunities (prepared but not traded)
          - Exploration catches (traded but NOT in prepared list)
          - Score distribution of prepared vs selected
          - Concentration metrics

        Emits [PreparedUniverseAudit] — the primary activation-readiness report.
        This report becomes the signal to enable USE_PREPARED_UNIVERSE=True when
        overlap ≥ 50% and missed_rate is stable over 5+ sessions.

        Telemetry only — no behavioral mutation.
        """
        try:
            from opportunity_engine.candidate_store import CandidateStore
        except ImportError:
            return

        candidates = CandidateStore.read()
        if not candidates:
            log.info("[PreparedUniverseAudit] No candidate store available — audit skipped.")
            return

        prepared_syms = {c["symbol"] for c in candidates}

        # Traded symbols today
        traded_syms: set = set()
        for t in trades:
            sym = getattr(t, "symbol", None)
            if sym:
                traded_syms.add(sym)
        # Also include open orders
        try:
            for o in self.order_manager.get_open_orders():
                sym = getattr(o, "symbol", getattr(o, "tradingsymbol", None))
                if sym:
                    traded_syms.add(sym.replace(".NS", ""))
        except Exception:
            pass

        # Metrics
        overlap_syms     = prepared_syms & traded_syms
        missed_syms      = prepared_syms - traded_syms
        exploration_syms = traded_syms - prepared_syms

        overlap_count     = len(overlap_syms)
        prepared_count    = len(prepared_syms)
        missed_count      = len(missed_syms)
        exploration_count = len(exploration_syms)
        traded_count      = len(traded_syms)

        overlap_pct  = round(overlap_count / traded_count * 100, 1) if traded_count else 0.0
        missed_pct   = round(missed_count  / prepared_count * 100, 1) if prepared_count else 0.0
        explore_pct  = round(exploration_count / max(traded_count, 1) * 100, 1)

        # Score distribution of prepared candidates
        scores  = [c.get("score", 0.0) for c in candidates]
        avg_score = round(sum(scores) / len(scores), 3) if scores else 0.0
        min_score = round(min(scores), 3) if scores else 0.0
        max_score = round(max(scores), 3) if scores else 0.0

        # Sector distribution of missed candidates
        sector_missed: dict = {}
        for c in candidates:
            if c["symbol"] in missed_syms:
                sec = c.get("sector", "UNKNOWN")
                sector_missed[sec] = sector_missed.get(sec, 0) + 1

        # Premarket completion status
        premarket_complete = False
        try:
            import json as _json
            from opportunity_engine.candidate_store import STORE_FILE
            if STORE_FILE.exists():
                _p = _json.loads(STORE_FILE.read_text(encoding="utf-8"))
                premarket_complete = bool(_p.get("premarket_refresh_complete", False))
        except Exception:
            pass

        log.info(
            "[PreparedUniverseAudit]"
            " date=%s"
            " prepared=%d"
            " traded=%d"
            " overlap=%d(%.1f%%)"
            " missed=%d(%.1f%%)"
            " exploration_catches=%d(%.1f%%)"
            " score_avg=%.3f score_min=%.3f score_max=%.3f"
            " premarket_complete=%s"
            " top_missed_sectors=%s",
            datetime.now().strftime("%Y-%m-%d"),
            prepared_count,
            traded_count,
            overlap_count, overlap_pct,
            missed_count, missed_pct,
            exploration_count, explore_pct,
            avg_score, min_score, max_score,
            premarket_complete,
            str(sorted(sector_missed.items(), key=lambda x: -x[1])[:5]),
        )

        # Readiness signal: ≥50% overlap for 5+ sessions → ready to enable
        if overlap_pct >= 50.0 and traded_count >= 3:
            log.info(
                "[PreparedUniverseAudit] READINESS_SIGNAL overlap=%.1f%% >= 50%%"
                " — consider enabling USE_PREPARED_UNIVERSE=True after 5+ consistent sessions.",
                overlap_pct,
            )
        elif overlap_pct < 30.0 and traded_count >= 3:
            log.info(
                "[PreparedUniverseAudit] LOW_OVERLAP overlap=%.1f%% < 30%%"
                " — scanner may be targeting wrong regime; review [PreparedUniverseStats].",
                overlap_pct,
            )

    def _run_exploration_audit(self, trades: list) -> None:
        """
        Section 5 — EOD exploration performance audit.

        Emits [ExplorationAudit] using:
          - Session counters from equity_scanner_ai._EXPLORE_STATS
          - Closed trades tagged [EXPLORATORY] in entry_label

        This is the primary calibration telemetry for EXPLORATION_BUDGET_PCT
        progression (3→5→8→10). Never raises.
        """
        try:
            from opportunity_engine.equity_scanner_ai import get_session_exploration_stats
            stats = get_session_exploration_stats()
        except Exception:
            stats = {}

        evaluated         = stats.get("evaluated", 0)
        signals_generated = stats.get("signals_generated", 0)

        # Identify exploration trades from today's closed trades
        explore_trades = []
        prepared_trades = []
        for t in trades:
            lbl = getattr(t, "entry_label", "") or ""
            if "[EXPLORATORY]" in lbl:
                explore_trades.append(t)
            else:
                prepared_trades.append(t)

        executed = len(explore_trades)

        # Win/loss and avg_r from exploration trades
        wins = 0
        total_r = 0.0
        for t in explore_trades:
            pnl  = getattr(t, "pnl", None)
            risk = getattr(t, "risk_amount", None)
            if pnl is not None:
                if pnl > 0:
                    wins += 1
                if risk and risk > 0:
                    total_r += pnl / risk

        wr    = round(wins / executed * 100, 1) if executed else 0.0
        avg_r = round(total_r / executed, 2) if executed else 0.0

        # False positive rate: signals generated but not executed
        false_pos_rate = round(
            (signals_generated - executed) / max(signals_generated, 1), 3
        )

        # Missed prepared equivalents: prepared candidates in today's store
        # that match symbols the exploration found — overlap shows redundancy
        missed_prepared_equiv = 0
        try:
            from opportunity_engine.candidate_store import CandidateStore
            candidates = CandidateStore.read() or []
            prepared_syms = {c["symbol"] for c in candidates}
            explore_syms  = {getattr(t, "symbol", "") for t in explore_trades}
            missed_prepared_equiv = len(explore_syms & prepared_syms)
        except Exception:
            pass

        log.info(
            "[ExplorationAudit]"
            " date=%s"
            " evaluated=%d"
            " signals_generated=%d"
            " executed=%d"
            " wr=%.1f"
            " avg_r=%.2f"
            " false_positive_rate=%.3f"
            " missed_prepared_equivalents=%d"
            " prepared_trades_today=%d",
            datetime.now().strftime("%Y-%m-%d"),
            evaluated,
            signals_generated,
            executed,
            wr,
            avg_r,
            false_pos_rate,
            missed_prepared_equiv,
            len(prepared_trades),
        )

        # Budget progression hint
        if executed >= 3 and wr >= 60.0 and false_pos_rate <= 0.15:
            log.info(
                "[ExplorationAudit] BUDGET_INCREASE_ELIGIBLE"
                " wr=%.1f avg_r=%.2f false_pos=%.3f"
                " — review 10+ sessions before increasing EXPLORATION_BUDGET_PCT",
                wr, avg_r, false_pos_rate,
            )

        # ── PGA-001: Predictive Gap Analysis ─────────────────────────────────
        # Runs post-market every trading day. Fully automatic. Non-blocking.
        # Analyses top gainers/losers, all decisions, and plans A–G learning actions.
        try:
            from predictive_gap.pga_runner import run_pga as _run_pga
            _pga = _run_pga()
            log.info(
                "[PGA-001] Daily analysis complete: "
                "gainers=%d losers=%d missed_winners=%d missed_losers=%d "
                "actions=%d report=%s",
                _pga.get("n_gainers", 0),
                _pga.get("n_losers", 0),
                _pga.get("n_missed_winners", 0),
                _pga.get("n_missed_losers", 0),
                _pga.get("n_learning_actions", 0),
                _pga.get("report_dir", "N/A"),
            )
        except Exception as _pga_exc:
            log.warning("[PGA-001] Daily analysis failed (non-critical): %s", _pga_exc)

        # ── ILC-001: Institutional Learning Cycle ─────────────────────────────
        # Runs after PGA every trading day. Full 12-phase learning pipeline.
        # Never affects trading. Wrapped in try/except — totally non-blocking.
        try:
            from institutional_learning.ilc_runner import run_ilc as _run_ilc
            _ilc = _run_ilc()
            log.info(
                "[ILC-001] Cycle complete: score=%.1f/100 (%s) "
                "actions=%d verified=%d improved=%d roi+_pct=%.0f%%",
                _ilc.get("learning_score", 0),
                _ilc.get("grade", "?"),
                _ilc.get("n_actions", 0),
                _ilc.get("n_verified_today", 0),
                _ilc.get("n_improved", 0),
                _ilc.get("roi_positive_pct", 0),
            )
        except Exception as _ilc_exc:
            log.warning("[ILC-001] Cycle failed (non-critical): %s", _ilc_exc)

        # ── CLE-001: Cat-E Automatic DNA Learning Executor ─────────────────────
        # Runs after ILC. Processes PENDING Cat-E actions from the learning
        # registry: fetches historical OHLCV, assesses evidence, and creates
        # DISCOVERED DNA candidates in the IDR when evidence is sufficient.
        # SAFETY: never modifies live trading rules. DNA starts at lifecycle=DISCOVERED.
        # Totally non-blocking — failure here must never stop the pipeline.
        try:
            from cle_learning_executor import run_cat_e_learning as _run_cle
            _cle = _run_cle(dry_run=False)
            log.info(
                "[CLE-001] Cat-E executor complete: found=%d processed=%d "
                "candidates=%d no_dna=%d skipped=%d failed=%d",
                _cle.get("n_found", 0),
                _cle.get("n_processed", 0),
                _cle.get("n_candidates", 0),
                _cle.get("n_no_dna", 0),
                _cle.get("n_skipped", 0),
                _cle.get("n_failed", 0),
            )
        except Exception as _cle_exc:
            log.warning("[CLE-001] Cat-E executor failed (non-critical): %s", _cle_exc)

        # ── EMP-001: Early-Move Persistence & Previous-Day Predictive Value Audit
        # Pure observational research — answers "does morning rank persist?" and
        # "does the previous day predict tomorrow's winners?"
        # SAFETY: never places orders, never modifies strategies, DNA, or risk rules.
        # Non-blocking — failure here must never stop the pipeline.
        try:
            from early_move_audit import run_emp_audit as _run_emp
            _today_str = datetime.now().strftime("%Y-%m-%d")
            _emp = _run_emp(days=60, date_str=_today_str, dry_run=False)
            log.info(
                "[EMP-001] Observation complete: days=%d symbols=%d "
                "recommendation=%s warnings=%d",
                _emp.persistence.n_trading_days,
                _emp.persistence.n_symbols,
                _emp.predictive.recommendation,
                len(_emp.warnings),
            )
        except Exception as _emp_exc:
            log.warning("[EMP-001] Audit failed (non-critical): %s", _emp_exc)

        # ── PRR-001: Production Readiness Pipeline ─────────────────────────────
        # Runs all 9 PRR phases after ILC. Generates 9 audit reports.
        # Each phase is failure-isolated; never affects trading.
        try:
            from production_readiness.prr_runner import run_prr as _run_prr
            # Root-cause fix: feed PRR's own already-executed PGA/ILC results
            # (computed above, this same cycle) into Phase 9's certification
            # check instead of always leaving it None -- never re-runs PGA/ILC.
            try:
                from production_readiness.ph5_daily_pipeline import (
                    build_pipeline_result_from_live_stages as _build_prr_pipeline,
                )
                _prr_pipeline = _build_prr_pipeline(
                    pga_result=_pga if "_pga" in locals() else None,
                    ilc_result=_ilc if "_ilc" in locals() else None,
                )
            except Exception:
                _prr_pipeline = None
            _prr = _run_prr(pipeline=_prr_pipeline)
            log.info(
                "[PRR-001] Readiness: %s  ils=%.1f/100 gva=%.1f/100 "
                "critical_failures=%d warnings=%d elapsed=%.1fs",
                _prr.get("certification_status", "?"),
                _prr.get("ils_score", 0.0),
                _prr.get("gva_score", 0.0),
                _prr.get("critical_failures", 0),
                _prr.get("warnings", 0),
                _prr.get("elapsed_seconds", 0.0),
            )
        except Exception as _prr_exc:
            log.warning("[PRR-001] Pipeline failed (non-critical): %s", _prr_exc)

        # ── Self-Learning Ecosystem Phase 5: PRR monitoring integration ────
        # run_prr()'s summary dict was discarded after the log line above.
        # Persists it to a queryable daily history + alerts only on
        # NOT_READY or a verdict change. Advisory only -- no trade halt.
        try:
            from production_readiness.prr_monitor import record_daily_result, check_and_alert
            record_daily_result(_prr)
            check_and_alert(_prr, notifier=self.notifier)
        except Exception as _prr_mon_exc:
            log.debug("[PRR-001] monitor error (non-critical): %s", _prr_mon_exc)

        # ── DTA-MARKET-BENCHMARK-001: Daily Market Opportunity Benchmark ──────
        # Collects Top-20 Gainers/Losers from the broad NSE-equity universe AND
        # the standardized NIFTY500 benchmark, classifies every mover against
        # our universe/20-pool/final-5/live-decision pipeline (categories
        # A-F), and feeds misses into the existing rejection_audit.db evidence
        # store. Read-only w.r.t. trading state; never blocks EOD learning.
        try:
            from opportunity_engine.market_opportunity_benchmark import (
                run_daily_market_benchmark_silent as _run_market_benchmark,
            )
            _mb = _run_market_benchmark()
            log.info(
                "[MarketBenchmark] trade_date=%s nifty500(g=%d,l=%d) "
                "broad_market(g=%d,l=%d) categories=%s",
                _mb.get("trade_date"), _mb.get("nifty500_gainers", 0),
                _mb.get("nifty500_losers", 0), _mb.get("broad_market_gainers", 0),
                _mb.get("broad_market_losers", 0), _mb.get("category_counts"),
            )
        except Exception as _mb_exc:
            log.warning("[MarketBenchmark] Daily benchmark failed (non-critical): %s", _mb_exc)

        # ── DTA-MARKET-BENCHMARK-RECLASSIFY-001 ────────────────────────────────
        # Root-cause fix: same-day benchmark above structurally can't see
        # shadow-evidence data for its own day (only populated later once C2
        # selection actually runs -- see V3ShadowBackfill above). Re-checks
        # the last 5 days' IN_UNIVERSE_NOT_IN_20POOL movers against the now
        # more-complete shadow evidence and records any genuine improvement,
        # append-only (original per-day files untouched).
        try:
            from opportunity_engine.market_opportunity_benchmark import (
                reclassify_stale_benchmarks_silent as _reclassify_mb,
            )
            _mbr = _reclassify_mb()
            log.info(
                "[MarketBenchmarkReclassify] dates_checked=%s reclassified=%s by_category=%s",
                _mbr.get("dates_checked"), _mbr.get("reclassified"), _mbr.get("by_category"),
            )
        except Exception as _mbr_exc:
            log.warning("[MarketBenchmarkReclassify] Failed (non-critical): %s", _mbr_exc)

        # ── Post-roadmap Priority 3: Debate weight self-tuning (VALIDATION+GOVERNANCE) ──
        # Resolves matured debate votes into real market outcomes, then runs the
        # fully-automated, shadow-then-live refinement check per debater. Never
        # touches AGENT_WEIGHTS directly -- only debate_weight_refinement_engine.py's
        # own isolated override store, read by DecisionEngine's _effective_weights().
        try:
            from debate_system.debate_vote_tracker import resolve_matured_votes
            _dvt_resolve = resolve_matured_votes()
            log.info("[DebateVoteTracker] resolved=%d skipped_immature=%d",
                      _dvt_resolve.get("resolved", 0), _dvt_resolve.get("skipped_immature", 0))
        except Exception as _dvt_resolve_exc:
            log.debug("[DebateVoteTracker] resolve error (non-critical): %s", _dvt_resolve_exc)

        try:
            from research_governance.governor import require_running
            require_running("debate_weight_refinement")
            from debate_system.debate_weight_refinement_engine import run_daily_refinement_check
            _dwre = run_daily_refinement_check()
            log.info("[DebateWRE] %s", _dwre.get("per_agent", {}))
        except Exception as _dwre_exc:
            log.debug("[DebateWRE] refinement check error (non-critical): %s", _dwre_exc)

        # ── Post-roadmap Priority 4: decision_tracer daily batch ──────────
        # Automatically runs DTA-001's existing, unchanged run_dta() across
        # a bounded sample of symbols that had a real decision recorded
        # today (previously required a human to invoke it manually per
        # symbol via CLI). Diagnostic/observability only -- never read back
        # into any live decision.
        try:
            from decision_tracer.dtrace_scheduler import run_daily_trace_batch
            _dtrace = run_daily_trace_batch()
            log.info("[DTraceScheduler] symbols_traced=%d", _dtrace.get("symbols_traced", 0))
        except Exception as _dtrace_exc:
            log.debug("[DTraceScheduler] batch error (non-critical): %s", _dtrace_exc)

        # ── Post-roadmap Priority 5: regime-map refinement check ──────────
        # Evidence-gated demotion of _REGIME_MAP candidates that show a
        # statistically real, negative win-rate signal in a given regime.
        # Correctly stays WAITING_FOR_EVIDENCE below MIN_SAMPLE_FOR_VALIDATION
        # per (regime, strategy) pair -- see that module's docstring.
        try:
            from research_governance.governor import require_running
            require_running("trade_sliced_refiners")
            from strategy_lab.regime_map_refinement_engine import run_daily_refinement_check as _run_regime_map_check
            _rmre = _run_regime_map_check()
            log.info("[RegimeMapRE] %s", _rmre.get("per_pair", {}))
        except Exception as _rmre_exc:
            log.debug("[RegimeMapRE] refinement check error (non-critical): %s", _rmre_exc)

        # ── Self-learning #24: SHM regime-aware disabling refinement check ──
        try:
            from research_governance.governor import require_running
            require_running("trade_sliced_refiners")
            from trade_monitoring.strategy_regime_health_engine import run_daily_refinement_check as _run_shm_regime_check
            _shmre = _run_shm_regime_check()
            log.info("[SHMRegimeRE] %s", _shmre.get("per_pair", {}))
        except Exception as _shmre_exc:
            log.debug("[SHMRegimeRE] refinement check error (non-critical): %s", _shmre_exc)

        # ── Self-learning #26: trust-weighted ranking daily snapshot ──────
        try:
            from opportunity_engine.trust_weighted_ranking_engine import run_daily_snapshot_and_check as _run_trust_check
            _trwr = _run_trust_check()
            log.info("[TrustWeightedRanking] history_days=%s gate_met=%s",
                      _trwr.get("history_days_count"), _trwr.get("gate_met"))
        except Exception as _trwr_exc:
            log.debug("[TrustWeightedRanking] snapshot error (non-critical): %s", _trwr_exc)

        # ── Self-learning #25: profile-aware governance auto-apply check ──
        try:
            from research_governance.governor import require_running
            require_running("trade_sliced_refiners")
            from trade_monitoring.strategy_profile_refinement_engine import run_daily_refinement_check as _run_profile_check
            _shmpre = _run_profile_check(self.strategy_health)
            log.info("[SHMProfileRE] %s", _shmpre.get("per_strategy", {}))
        except Exception as _shmpre_exc:
            log.debug("[SHMProfileRE] refinement check error (non-critical): %s", _shmpre_exc)

        # ── Self-learning #27: sizing bounds calibration refinement check ──
        try:
            from research_governance.governor import require_running
            require_running("trade_sliced_refiners")
            from learning_system.sizing_bounds_refinement_engine import run_daily_refinement_check as _run_sizing_check
            _sbre = _run_sizing_check()
            log.info("[SizingBoundsRE] %s", _sbre.get("state_status"))
        except Exception as _sbre_exc:
            log.debug("[SizingBoundsRE] refinement check error (non-critical): %s", _sbre_exc)

        # ── Self-learning #29: Dynamic Target Expansion calibration check ──
        try:
            from research_governance.governor import require_running
            require_running("target_and_event_calibration")
            from learning_system.target_expansion_refinement_engine import run_daily_refinement_check as _run_tgt_check
            _tgtre = _run_tgt_check()
            log.info("[TargetExpansionRE] %s", _tgtre.get("state_status"))
        except Exception as _tgtre_exc:
            log.debug("[TargetExpansionRE] refinement check error (non-critical): %s", _tgtre_exc)

        # ── Self-learning #30: Institutional flow (Positioning Intelligence) ──
        try:
            from learning_system.institutional_flow_refinement_engine import run_daily_refinement_check as _run_flow_check
            _flowre = _run_flow_check()
            log.info("[InstitutionalFlowRE] %s", _flowre.get("state_status"))
        except Exception as _flowre_exc:
            log.debug("[InstitutionalFlowRE] refinement check error (non-critical): %s", _flowre_exc)

        # ── Self-learning #31: Company growth (Company Intelligence) ──
        try:
            from learning_system.company_growth_refinement_engine import run_daily_refinement_check as _run_growth_check
            _growthre = _run_growth_check()
            log.info("[CompanyGrowthRE] %s", _growthre.get("state_status"))
        except Exception as _growthre_exc:
            log.debug("[CompanyGrowthRE] refinement check error (non-critical): %s", _growthre_exc)

        # ── Self-learning #32: Corporate events (Event Intelligence) ──
        try:
            from research_governance.governor import require_running
            require_running("target_and_event_calibration")
            from learning_system.corporate_event_refinement_engine import run_daily_refinement_check as _run_event_check
            _eventre = _run_event_check()
            log.info("[CorporateEventRE] %s", _eventre.get("state_status"))
        except Exception as _eventre_exc:
            log.debug("[CorporateEventRE] refinement check error (non-critical): %s", _eventre_exc)

        # ── DTA-RESEARCH-QUALITY-001: CLE-001 combination fingerprint quality ──
        try:
            from learning_system.cle_fingerprint_refinement_engine import run_daily_refinement_check as _run_cle_fp_check
            _clefpre = _run_cle_fp_check()
            log.info("[CLEFingerprintRE] %s", _clefpre.get("per_fingerprint"))
        except Exception as _clefpre_exc:
            log.debug("[CLEFingerprintRE] refinement check error (non-critical): %s", _clefpre_exc)

        # ── Self-learning #28: Intelligent Capital Reserve readiness gate ──
        # Read-only status check only -- never touches any open position.
        # See analysis/capital_reserve_readiness_engine.py for why the
        # actual swap mechanism is deliberately NOT built here.
        try:
            from research_governance.governor import require_running
            require_running("capital_reserve_readiness")
            from analysis.capital_reserve_readiness_engine import run_daily_readiness_check as _run_reserve_check
            _crre = _run_reserve_check()
            log.info("[CapitalReserveReadiness] status=%s", _crre.get("status"))
        except Exception as _crre_exc:
            log.debug("[CapitalReserveReadiness] readiness check error (non-critical): %s", _crre_exc)

        # ── DTA-LATE-CAP-SWAP-BRIDGE-001: resolve shadow swap records and
        # advance the SHADOW_ACTIVE -> ACTIVE -> ROLLED_BACK lifecycle.
        # Fully automatic, no human gate (same pattern as every other
        # self-learning module in this ecosystem) -- see risk_control/
        # late_cap_swap_bridge.py for the evidence bar.
        try:
            from risk_control.late_cap_swap_bridge import (
                resolve_matured_shadow_records as _lcsb_resolve,
                advance_lifecycle as _lcsb_advance,
            )
            _lcsb_r = _lcsb_resolve(self.order_manager)
            _lcsb_a = _lcsb_advance()
            log.info(
                "[LateCapSwapBridge] resolved=%s status=%s hit_rate=%s",
                _lcsb_r.get("resolved"), _lcsb_a.get("status"), _lcsb_a.get("hit_rate"),
            )
        except Exception as _lcsb_exc:
            log.debug("[LateCapSwapBridge] EOD cycle error (non-critical): %s", _lcsb_exc)

        # ── Item #10: options health metrics daily snapshot ───────────────
        try:
            from data_feeds.options_health_history import record_daily_options_health_snapshot as _run_opt_health
            _oph = _run_opt_health()
            log.info("[OptionsHealthHistory] recorded=%s", _oph.get("recorded"))
        except Exception as _oph_exc:
            log.debug("[OptionsHealthHistory] snapshot error (non-critical): %s", _oph_exc)

        # ── Post-roadmap Priority 1: ARS (autonomous_research) scheduler ──
        # Activates the 9-agent autonomous_research cluster (GapDetector,
        # RoadmapManager, StudyPlanner, ScientificDirector, ResearchCoordinator,
        # EvidenceValidator, CrossStudySynthesizer, MethodologyAuditor,
        # ScientificFindingsReview/DataQualityAssessor) -- previously built,
        # tested, but never invoked in production. Self-scheduling: silently
        # skips unless >=7 days have elapsed since the last real run (weekly
        # cadence, research is not a daily event). Writes only to
        # HypothesisRegistry (gap-based, subject_type unset -- does not feed
        # KDA's symbol-adjustment bridge) and its own isolated run history.
        try:
            from autonomous_research.ars_scheduler import run_autonomous_research_cycle
            _ars = run_autonomous_research_cycle()
            if _ars.get("status") == "OK":
                log.info(
                    "[ARSScheduler] gaps=%d plans=%d review=%s health=%s decisions=%d",
                    _ars.get("total_gaps_open", 0), _ars.get("plans_created", 0),
                    _ars.get("review_id"), _ars.get("review_health"), _ars.get("decisions", 0),
                )
        except Exception as _ars_exc:
            log.debug("[ARSScheduler] cycle error (non-critical): %s", _ars_exc)

        # ── Self-Learning Ecosystem Phase 7b: Sandy EOD digest ────────────
        # Folded into the existing EOD Telegram push (not a new alert type
        # or schedule). Read-only status summary of every self-learning
        # agent; never touches any trade/risk/decision state.
        try:
            from sandy import get_sandy_supervisor
            if self.notifier:
                import config as _cfg_sd
                if not getattr(_cfg_sd, "ENABLE_CONSOLIDATED_DAILY_REPORT", True):
                    self.notifier.market_alert("🤖 Sandy — Daily Agent Digest", get_sandy_supervisor().daily_digest())
                elif datetime.now().weekday() == 4:   # Friday: short weekly summary
                    self.notifier.plain_alert("Learning agents – weekly summary",
                                              get_sandy_supervisor().short_digest())
        except Exception as _sandy_exc:
            log.debug("[Sandy] EOD digest error (non-critical): %s", _sandy_exc)

    # ── Helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _is_market_session() -> bool:
        """
        Returns True only during NSE trading hours on weekdays that are not
        public holidays. Prevents the scheduler from firing full cycles on
        weekends, overnight hours, or NSE holidays.
        """
        from config import is_nse_holiday
        now = datetime.now()
        if now.weekday() >= 5:          # Saturday=5, Sunday=6
            return False
        if is_nse_holiday(now.date()):  # NSE public holiday
            return False
        # Container runs in IST (Asia/Kolkata). NSE hours: 09:15–15:30 IST
        market_open  = now.replace(hour=9,  minute=15, second=0, microsecond=0)
        market_close = now.replace(hour=15, minute=32, second=0, microsecond=0)
        return market_open <= now <= market_close

    def _premarket_init(self) -> None:
        """
        Pre-market initialization — runs at 08:00.
        Warms caches, validates data feeds, and notifies via Telegram.
        Skipped on NSE holidays.
        """
        from config import is_nse_holiday
        if is_nse_holiday():
            log.info("[Orchestrator] 🏖️  NSE HOLIDAY — pre-market init skipped.")
            return
        log.info("═" * 60)
        log.info("  🌅 PRE-MARKET INITIALIZATION — %s",
                 datetime.now().strftime("%Y-%m-%d %H:%M"))
        log.info("═" * 60)

        # ── DTA-038: Morning readiness check ─────────────────────────
        try:
            from audit.dta038_manager import get_dta038_manager as _get_dta038
            _dta038_morn = _get_dta038().run_morning_check()
            if _dta038_morn.get("status") == "NEEDS_REVIEW":
                log.warning("[DTA038] Morning check NEEDS_REVIEW: %s",
                            "; ".join(_dta038_morn.get("warnings", [])))
        except Exception as _dta_morn_exc:
            log.debug("[DTA038] morning_check hook error: %s", _dta_morn_exc)
        # ─────────────────────────────────────────────────────────────

        # Force-refresh global intelligence cache so it's hot for 09:05
        try:
            self.global_intelligence.data_ai.fetch(force=True)
            log.info("  ✅ GlobalDataAI cache refreshed")
        except Exception as exc:
            log.warning("  ⚠️  GlobalDataAI pre-warm failed: %s", exc)

        # ── Fix 2: S/R level auto-validation ─────────────────────────
        # Detects and repairs any resistance<LTP or support>LTP entries
        # using ATR(14)-anchored levels fetched from yfinance.
        try:
            from opportunity_engine.equity_scanner_ai import validate_and_refresh_sr_levels
            _sr_result = validate_and_refresh_sr_levels()
            if _sr_result["repaired"] > 0:
                log.warning(
                    "  ⚠️  S/R levels repaired: %d/%d symbols had broken levels — rebuilt with ATR(14).",
                    _sr_result["repaired"], _sr_result["total"],
                )
                try:
                    from notifications import get_notifier
                    get_notifier().market_alert(
                        "🔧 S/R Levels Auto-Repaired",
                        f"{_sr_result['repaired']} symbol(s) had stale resistance/support "
                        f"levels.\nRepaired: {_sr_result['broken_symbols']}\n"
                        f"ATR-anchored levels applied — levels are now valid.",
                    )
                except Exception:
                    pass
            else:
                log.info("  ✅ S/R levels valid — no repair needed.")
        except Exception as _sr_exc:
            log.warning("  ⚠️  S/R level validation failed: %s", _sr_exc)

        # Check data feed health
        try:
            from data_feeds import get_feed_manager
            status = get_feed_manager().get_status()
            log.info("  📡 Feed status: %s", status)
        except Exception:
            pass

        # Telegram notification — system is online and ready
        try:
            from notifications import get_notifier
            import config as _cfg
            n = get_notifier()
            now_str = datetime.now().strftime("%d %b %Y, %H:%M")
            _mode = "🧪 Paper" if getattr(_cfg, "PAPER_TRADING", False) else "💵 Live"
            _nifty = self._get_nifty_str()
            _body = (
                f"Date: {now_str}\n"
                f"Mode: {_mode} | Capital: ₹{getattr(_cfg, 'TOTAL_CAPITAL', 1_000_000):,.0f}\n"
                f"{_nifty}\n"
                f"First scan: 09:05 | Full cycles: 09:45 / 10:30 / 11:30 / 13:00 / 14:00 / 15:00\n"
                f"EOD report will be sent at 15:35.\n"
                f"Ready for market open at 09:15."
            )
            n.market_alert("🟢 AI Trading Brain Online", _body)
        except Exception as exc:
            log.debug("Telegram pre-market ping failed: %s", exc)

        # ── Fix 3: Prepared universe freshness check ─────────────────
        # If daily_candidates.json is missing or from a previous day,
        # trigger Phase D scanner now so first cycle has fresh candidates.
        try:
            import json as _json
            from pathlib import Path as _Path
            from datetime import date as _date
            _cand_path = _Path("data/daily_candidates.json")
            _needs_scan = False
            if not _cand_path.exists():
                log.warning("  ⚠️  daily_candidates.json missing — triggering Phase D scan.")
                _needs_scan = True
            else:
                _mtime = _date.fromtimestamp(_cand_path.stat().st_mtime)
                if _mtime < _date.today():
                    log.warning(
                        "  ⚠️  daily_candidates.json is stale (last updated %s) — triggering Phase D scan.",
                        _mtime,
                    )
                    _needs_scan = True
                else:
                    _cand_data = _json.loads(_cand_path.read_text())
                    _n_cands   = len(_cand_data.get("candidates", []))
                    log.info("  ✅ Prepared universe fresh: %d candidates.", _n_cands)
            if _needs_scan:
                import threading as _threading
                _t = _threading.Thread(
                    target=self._run_post_market_scan,
                    daemon=True, name="PremarketPhaseD",
                )
                _t.start()
                log.info("  Phase D scanner triggered in background thread.")
        except Exception as _cand_exc:
            log.warning("  ⚠️  Candidate freshness check failed: %s", _cand_exc)

        log.info("  Pre-market init complete. Waiting for 09:05 deep scan.")
        # Write readiness snapshot so dashboard/health checks are current
        try:
            from live_operations.dhan_readiness_health import write_readiness_health
            write_readiness_health()
            log.info("[Readiness] Health snapshot written to data/dhan_readiness.json")
        except Exception as _rh_exc:
            log.debug("[Readiness] Health write failed (non-critical): %s", _rh_exc)

    def _premarket_data_warmup(self) -> None:
        """
        Secondary pre-market pass at 08:30 — refresh all Indian index data
        so the first cycle at 09:05 runs with up-to-date quotes.
        """
        log.info("[Orchestrator] 08:30 data warm-up — refreshing index quotes…")
        try:
            from data_feeds import get_feed_manager
            fm = get_feed_manager()
            fm.get_multiple_quotes(["NIFTY", "BANKNIFTY", "INDIAVIX"])
            log.info("[Orchestrator] Index quotes refreshed ✓")
        except Exception as exc:
            log.warning("[Orchestrator] Data warm-up failed: %s", exc)

    def _get_nifty_str(self) -> str:
        """Return current NIFTY LTP formatted for Telegram messages (or 'NIFTY: N/A')."""
        try:
            from data_feeds import get_feed_manager
            q = get_feed_manager().get_quote("NIFTY")
            if q and getattr(q, "ltp", None):
                return f"NIFTY: ₹{float(q.ltp):,.2f}"
        except Exception:
            pass
        return "NIFTY: N/A"

    def _market_open_notify(self) -> None:
        """Send Telegram notification when NSE market opens at 09:15."""
        from config import is_nse_holiday
        if is_nse_holiday():
            log.info("[Orchestrator] 🏖️  NSE HOLIDAY — market-open notify skipped.")
            return
        log.info("[Orchestrator] 🔔 Market OPEN — 09:15 notification")
        try:
            from notifications import get_notifier
            import config as _cfg
            n = get_notifier()
            _mode = "🧪 Paper" if getattr(_cfg, "PAPER_TRADING", False) else "💵 Live"
            _nifty = self._get_nifty_str()
            n.market_alert(
                "🟢 Market OPEN — Trading Started",
                f"NSE/BSE opened at 09:15\n"
                f"Mode: {_mode}\n"
                f"{_nifty}\n"
                f"First full cycle: 09:45\n"
                f"Scanning every 30 seconds for opportunities.",
            )
        except Exception as exc:
            log.debug("Telegram market-open notify failed: %s", exc)

    def _dhan_equity_readiness_probe_0915(self) -> None:
        """
        FRZ-001 Phase 3 — Fire Dhan equity readiness probe at 09:15 IST.

        Ensures equity_verified=True is set BEFORE the 09:45 first trading
        cycle when the container starts pre-market.  Reuses the existing
        DhanFeed._readiness_probe() — this call is READ-ONLY and never
        places, modifies, or cancels any order.

        If verification fails: logs the reason and retains existing safe
        FALLBACK behavior.  Yahoo Finance continues to provide live equity
        data until Dhan is verified.
        """
        try:
            from data_feeds.data_feed_manager import get_feed_manager as _gfm
            _dhan = getattr(_gfm(), "dhan", None)
            if _dhan is None:
                log.info("[DhanReadiness09:15] Dhan feed not initialised — probe skipped.")
                return
            if getattr(_dhan, "_equity_verified", False):
                log.info("[DhanReadiness09:15] Equity already verified — probe skipped.")
                return
            log.info(
                "[DhanReadiness09:15] Firing equity readiness probe at market open "
                "(probe is read-only — no orders placed)."
            )
            _dhan._readiness_probe()
            if getattr(_dhan, "_equity_verified", False):
                log.info(
                    "[DhanReadiness09:15] ✅ Dhan equity verified — "
                    "09:45 first cycle will use LIVE_VERIFIED feed."
                )
            else:
                log.warning(
                    "[DhanReadiness09:15] ⚠️  Dhan equity NOT verified after probe — "
                    "09:45 cycle will use FALLBACK (Yahoo Finance). "
                    "FeedTruth governance remains active."
                )
        except Exception as _exc:
            log.warning("[DhanReadiness09:15] Probe exception: %s", _exc)

    def _do_eod_intraday_squareoff(self) -> None:
        """
        Called at 15:05 IST — 25 min before NSE close, ahead of the broker's
        own MIS/Intraday auto square-off window.

        ROOT CAUSE (DTA-EOD-INTRADAY-SQUAREOFF-001, found 2026-09-21):
        every order this system placed was sent to Dhan with productType=
        INTRADAY (see execution_engine/order_manager.py::_broker_place()).
        That product type is a broker/NSE-mandated same-day-only margin
        product: Dhan WILL forcibly square it off before close regardless of
        anything this system decides — but that forced close happens outside
        this system's own order-placement path (confirmed live: correlationId
        ="NA" on the broker's own close order, vs a real correlationId on our
        own entry order), so it is never logged to live_orders.jsonl or
        ct_events, and it happens at whatever price/moment the broker's own
        risk engine picks — not ours. A real position (ANANDRATHI,
        2026-09-21) was auto-squared by Dhan at 15:11:37, far short of its
        target, with zero record of the exit anywhere in this system.

        DTA-CARRY-CNC-001 (2026-09-21): BUY entries are now placed as CNC
        (delivery) — see OrderManager._entry_product_type() — so they are no
        longer force-flattened by the broker and can genuinely carry per each
        strategy's own multi-day budget (check_and_expire_carries() governs
        their eventual close). Only positions still on productType=INTRADAY
        (SELL/SHORT entries — mandatory same-day square-off in the cash
        segment — or a pre-fix legacy record) are subject to this square-off.

        Fix: proactively close any still-open INTRADAY-product position
        ourselves, a few minutes before Dhan's own window, through the normal
        close_position() path — so the exit is properly priced, logged, and
        fed into learning/risk exactly like every other system-driven exit.
        CNC positions are never touched here — same exclusion GAP-007 already
        uses for the paper-mode EOD force-close below.
        """
        from config import is_nse_holiday
        if is_nse_holiday():
            return
        import config as _cfg_sq
        if getattr(_cfg_sq, "PAPER_TRADING", False):
            return  # paper mode already handled by GAP-007 at 15:30
        try:
            _orders = self.order_manager.get_open_orders()
            _intraday = [o for o in _orders if getattr(o, "product_type", "INTRADAY") != "CNC"]
            if not _intraday:
                log.info("[EODSquareOff] 15:05 — no open INTRADAY-product positions. Nothing to do.")
                return
            log.warning(
                "[EODSquareOff] Square-off (before Dhan's own auto square-off): "
                "closing %d INTRADAY-product position(s).", len(_intraday),
            )
            closed = []
            for rec in _intraday:
                try:
                    from data_feeds import get_feed_manager as _gfm_sq
                    _IDX_SQ = {"NIFTY", "BANKNIFTY", "INDIAVIX"}
                    _sym_sq = rec.symbol if rec.symbol in _IDX_SQ else f"{rec.symbol}.NS"
                    _q_sq = _gfm_sq().get_quote(_sym_sq)
                    _ltp_sq = float(_q_sq.ltp) if (_q_sq and _q_sq.ltp and _q_sq.ltp > 0) else rec.entry_price
                except Exception:
                    _ltp_sq = rec.entry_price
                try:
                    if self.order_manager.close_position(
                        rec.order_id, _ltp_sq, reason="EOD_INTRADAY_SQUAREOFF",
                    ):
                        closed.append((rec.symbol, _ltp_sq))
                        log.info("[EODSquareOff] Closed %s @ %.2f", rec.symbol, _ltp_sq)
                    else:
                        log.error(
                            "[EODSquareOff] Exit FAILED for %s — position may still be "
                            "open when Dhan's own auto square-off fires (unlogged).",
                            rec.symbol,
                        )
                except Exception as _sq_close_exc:
                    log.error("[EODSquareOff] Could not close %s: %s", rec.symbol, _sq_close_exc)
            if closed:
                try:
                    from notifications import get_notifier
                    lines = "\n".join(f"  {s} @ {p:.2f}" for s, p in closed)
                    get_notifier().send_alert(
                        f"🔔 <b>[EOD Square-Off]</b> Closed {len(closed)} intraday "
                        f"position(s) at 15:05 (ahead of broker auto square-off):\n{lines}"
                    )
                except Exception:
                    pass
        except Exception as _sq_exc:
            log.error("[EODSquareOff] Square-off block failed: %s", _sq_exc)

    def _market_close_notify(self) -> None:
        """
        Called at 15:30 IST when NSE market closes.

        EOD RISK MANAGEMENT (not a force-flush):
        - This system is NOT purely intraday.  Positions with strong momentum
          or overnight thesis should be allowed to carry.
        - Action is risk-aware: only log position state for next-session awareness.
        - AdaptiveExitEngine (time/loss gates) handles intraday stale positions
          during the day.  Nothing is force-closed here.

        Sends Telegram market-close notification.
        """
        from config import is_nse_holiday
        if is_nse_holiday():
            log.info("[Orchestrator] 🏖️  NSE HOLIDAY — market-close notify skipped.")
            return
        log.info("[Orchestrator] 🔔 Market CLOSE — 15:30 notification")

        # DTA-EVENT-DAY-RULE-001: pre-event exposure report + carry snapshot
        # (shadow evidence). Report only; nothing is closed or blocked.
        try:
            from research_governance.event_day_rule import (
                risk_events_today as _ev_today, exposure_report as _ev_rep,
                format_exposure_alert as _ev_fmt, snapshot_open_carries as _ev_snap)
            if _ev_today():
                def _ev_px(sym):
                    from data_feeds import get_feed_manager as _gfm_ev
                    _q = _gfm_ev().get_quote(f"{sym}.NS")
                    return float(_q.ltp) if (_q and _q.ltp and _q.ltp > 0) else None
                _ev_orders = self.order_manager.get_open_orders()
                _ev_snap(_ev_orders, price_fn=_ev_px)
                _ev_report = _ev_rep(_ev_orders, price_fn=_ev_px)
                log.warning("[EventDay] %s", _ev_report)
                from notifications import get_notifier as _ev_ntf
                _ev_ntf().send_alert(_ev_fmt(_ev_report))
        except Exception as _ev_exc:
            log.debug("[EventDay] exposure report error (non-critical): %s", _ev_exc)

        # GAP-007: Paper mode EOD force-close — close all intraday positions with
        # best available LTP so learning engine receives real closed-trade records.
        # Carry positions (CARRY order_type) are NOT force-closed.
        try:
            import config as _cfg_mc
            if getattr(_cfg_mc, "PAPER_TRADING", False):
                _mc_orders = self.order_manager.get_open_orders()
                _mc_intraday = [o for o in _mc_orders if getattr(o, "order_type", "") != "CARRY"]
                if _mc_intraday:
                    log.info("[PaperEOD] Force-closing %d intraday paper position(s) at 15:30.",
                             len(_mc_intraday))
                    for _mc_rec in _mc_intraday:
                        try:
                            from data_feeds import get_feed_manager as _gfm_mc
                            _IDX_MC = {"NIFTY", "BANKNIFTY", "INDIAVIX"}
                            _sym_mc = _mc_rec.symbol if _mc_rec.symbol in _IDX_MC else f"{_mc_rec.symbol}.NS"
                            _q_mc = _gfm_mc().get_quote(_sym_mc)
                            _ltp_mc = float(_q_mc.ltp) if (_q_mc and _q_mc.ltp and _q_mc.ltp > 0) else _mc_rec.entry_price
                        except Exception:
                            _ltp_mc = _mc_rec.entry_price
                        try:
                            self.order_manager.close_position(
                                _mc_rec.order_id, _ltp_mc,
                                reason="close_eod_paper",
                            )
                            log.info("[PaperEOD] Closed %s @ %.2f", _mc_rec.symbol, _ltp_mc)
                        except Exception as _mc_close_exc:
                            log.warning("[PaperEOD] Could not close %s: %s", _mc_rec.symbol, _mc_close_exc)
        except Exception as _paper_eod_exc:
            log.warning("[PaperEOD] Force-close block failed: %s", _paper_eod_exc)

        # ── EOD risk summary (no forced close) ────────────────────────────
        # Log the state of every open position so the next session starts
        # with full awareness.  The AdaptiveExitEngine already cleared
        # genuinely stale/stopped positions during the day.
        try:
            open_orders = self.order_manager.get_open_orders()
            if open_orders:
                log.info("[Orchestrator] EOD state — %d position(s) carrying to next session:",
                         len(open_orders))
                for rec in open_orders:
                    try:
                        from data_feeds import get_feed_manager as _gfm
                        _IDX = {"NIFTY", "BANKNIFTY", "INDIAVIX"}
                        _sym = rec.symbol if rec.symbol in _IDX else f"{rec.symbol}.NS"
                        q = _gfm().get_quote(_sym)
                        ltp = q.ltp if (q and q.ltp and q.ltp > 0) else rec.entry_price
                    except Exception:
                        ltp = rec.entry_price
                    risk   = abs(rec.entry_price - rec.stop_loss) if rec.stop_loss else 0
                    r_mult = (ltp - rec.entry_price) / risk if (risk > 0 and rec.direction == "BUY") \
                              else (rec.entry_price - ltp) / risk if risk > 0 else 0
                    log.info(
                        "[Orchestrator]   CARRY  %s %s  entry=%.2f  ltp=%.2f  "
                        "sl=%.2f  r_mult=%.2fR  strategy=%s",
                        rec.symbol, rec.direction, rec.entry_price, ltp,
                        rec.stop_loss or 0, r_mult, rec.strategy,
                    )
            else:
                log.info("[Orchestrator] EOD — no open positions. Clean session end.")
        except Exception as eod_exc:
            log.warning("[Orchestrator] EOD position state read failed: %s", eod_exc)
        try:
            from notifications import get_notifier
            import config as _cfg
            n = get_notifier()
            _mode = "🧪 Paper" if getattr(_cfg, "PAPER_TRADING", False) else "💵 Live"
            # Gather quick P&L summary from paper journal if available
            summary = ""
            try:
                import csv, os
                journal = os.path.join(os.path.dirname(__file__), "..", "data", "paper_trades.csv")
                if os.path.exists(journal):
                    with open(journal, newline="", encoding="utf-8") as f:
                        rows = list(csv.DictReader(f))
                    today = datetime.now().strftime("%Y-%m-%d")
                    today_rows = [r for r in rows if r.get("timestamp", "").startswith(today)]
                    if today_rows:
                        summary = f"\nTrades today: {len(today_rows)}"
            except Exception:
                pass
            _nifty = self._get_nifty_str()
            n.market_alert(
                "🔴 Market CLOSED — Session Ended",
                f"NSE/BSE closed at 15:30\n"
                f"Mode: {_mode}{summary}\n"
                f"{_nifty}\n"
                f"EOD learning & report will run at 15:35.",
            )
        except Exception as exc:
            log.debug("Telegram market-close notify failed: %s", exc)

    def _guarded_cycle(self) -> None:
        """Run a full cycle; exceptions are caught so schedule.next_run always advances."""
        import traceback as _tb
        if not self._is_market_session():
            log.debug("[Orchestrator] Outside market session — cycle skipped.")
            return
        _slot = datetime.now().strftime("%H:%M")
        try:
            self.run_full_cycle()
            try:
                from orchestrator.scheduler_health import get_scheduler_health
                get_scheduler_health().record_slot_success(_slot)
            except Exception:
                pass
        except Exception as _exc:
            log.critical(
                "[GuardedCycle] \u26a0\ufe0f  CYCLE FAILURE  slot=%s  error=%s\n%s",
                _slot, _exc, _tb.format_exc(),
            )
            try:
                from orchestrator.scheduler_health import get_scheduler_health
                get_scheduler_health().record_slot_failure(_slot, str(_exc))
            except Exception:
                pass
            # DO NOT re-raise — schedule library must advance next_run to prevent
            # the infinite 15-second overdue-job loop (DTA-LIVE-004).

    def _run_oios_weekly_research(self) -> None:
        """
        OIOS Phase F weekly differential research pipeline — runs on Saturday.

        For each trading day in the past 7 calendar days that has
        market_leaders_daily rows, runs in sequence:
          1. feature_extractor.extract_features_batch()
          2. control_population.build_controls_for_date()
          3. differential_engine.compute_differentials()

        Day-of-week guard: returns immediately on non-Saturday days.
        Non-critical: failure does not affect trading engine or positions.
        """
        from datetime import timedelta
        if datetime.now().weekday() != 5:   # 5 = Saturday
            return
        log.info("[OIOS] Saturday Phase F weekly research pipeline starting.")
        try:
            from oios.db.connection import get_connection as _wk_oios_conn
            from oios.phase_f import feature_extractor as _wk_fe
            from oios.phase_f import control_population as _wk_cp
            from oios.phase_f import differential_engine as _wk_de
            _wk_today = datetime.now().date()
            _wk_processed = 0
            with _wk_oios_conn() as _wk_conn:
                # Update multi-horizon outcome returns ONCE before the per-date
                # loop so compute_differentials() finds non-NULL returns and can
                # produce meaningful outcome_gap_* values.
                from oios.phase_f.outcome_tracker import update_outcomes as _wk_ot
                _wk_as_of = _wk_conn.execute(
                    "SELECT MAX(trade_date) FROM ohlcv_daily"
                ).fetchone()[0] or _wk_today.isoformat()
                _wk_ot_n = _wk_ot(_wk_as_of, _wk_conn)
                log.info(
                    "[OIOS] Weekly research: outcome_tracker updated=%d as_of=%s",
                    _wk_ot_n, _wk_as_of,
                )
                for _wk_delta in range(7):
                    _wk_td = (_wk_today - timedelta(days=_wk_delta)).isoformat()
                    _wk_n_leaders = _wk_conn.execute(
                        "SELECT COUNT(*) FROM market_leaders_daily WHERE trade_date=?",
                        (_wk_td,),
                    ).fetchone()[0]
                    if _wk_n_leaders == 0:
                        continue
                    _wk_leaders = [
                        dict(r) for r in _wk_conn.execute(
                            "SELECT leader_id, symbol, trade_date, sector "
                            "FROM market_leaders_daily WHERE trade_date=?",
                            (_wk_td,),
                        ).fetchall()
                    ]
                    _wk_fe.extract_features_batch(_wk_leaders, _wk_conn)
                    _wk_cp.build_controls_for_date(_wk_td, _wk_conn)
                    _wk_n_diff = _wk_de.compute_differentials(_wk_td, _wk_conn)
                    log.info(
                        "[OIOS] Differential research %s: leaders=%d diffs=%d",
                        _wk_td, _wk_n_leaders, _wk_n_diff,
                    )
                    _wk_processed += 1
            log.info("[OIOS] Weekly research complete: %d trading day(s) processed.", _wk_processed)
        except Exception as _wk_exc:
            log.warning("[OIOS] Weekly research failed (non-critical): %s", _wk_exc)

    def start_scheduler(self) -> None:
        """
        Start the full intraday scheduler:
          • 08:00  — pre-market system initialization + Telegram ping
          • 08:30  — data warm-up (refresh index quotes)
          • 09:05–15:00 — deep-scan slots (via MarketMonitor callbacks)
          • 09:45 / 10:30 / 11:30 / 13:00 / 14:00 / 15:00 — full analysis cycles
          • 15:35  — EOD learning cycle
          • Every 5 min — open-position monitor (market hours only)

        Continuous 30-second light scan is handled by MarketMonitor in its
        own background thread (started by _start_monitor below).
        """
        import schedule as sched_lib   # pip install schedule

        # ── Startup ping — immediate Telegram on service boot ──────────
        try:
            from notifications import get_notifier
            import config as _cfg
            _mode = "🧪 Paper" if getattr(_cfg, "PAPER_TRADING", False) else "💵 Live"
            _nifty = self._get_nifty_str()
            # Restore integrity snapshot for startup ping
            _rs_ping = ""
            try:
                rs = self.order_manager.get_restore_stats()
                total_r = rs.get("restored_carry", 0)
                orphan  = rs.get("orphan_monitored_count", 0)
                expired = rs.get("expired_at_restore", 0)
                if total_r or orphan or expired:
                    _rs_ping = (
                        f"\nRestore: carry={total_r} orphan_watch={orphan} "
                        f"session_expired={expired}"
                    )
            except Exception:
                pass
            get_notifier().market_alert(
                "🚀 AI Trading Brain Started",
                f"System is ONLINE on cloud server\n"
                f"Date: {datetime.now().strftime('%d %b %Y, %H:%M IST')}\n"
                f"Mode: {_mode}\n"
                f"{_nifty}{_rs_ping}\n"
                f"Schedule: 08:00 pre-market → 09:15 open → 09:45/10:30/11:30/13:00/14:00/15:00 cycles → 15:30 close → 15:35 EOD\n"
                f"Dashboard: http://178.18.252.24:8501",
            )
        except Exception as exc:
            log.debug("Telegram startup ping failed: %s", exc)

        # ── Start continuous monitoring thread (30s light scan) ────────
        self._start_monitor()

        # ── Post-restore governance pass ────────────────────────────────
        # Immediately evaluate SL/adaptive/carry-expiry for all restored
        # positions BEFORE the normal scheduler begins.  Any SL breach or
        # carry limit that occurred during the restart window is caught here
        # rather than waiting up to 5 minutes for the first monitor cycle.
        self._post_restore_governance_pass()

        # ── Startup CSV orphan audit ────────────────────────────────
        # Detects any position in paper_trades.csv as OPEN-without-CLOSE
        # that is NOT tracked by order_manager — fires Telegram alert.
        self._startup_csv_orphan_audit()

        # ── Pre-market ─────────────────────────────────────────────────
        sched_lib.every().day.at("08:00").do(self._premarket_init)
        sched_lib.every().day.at("08:30").do(self._premarket_data_warmup)

        # ── Phase 8: GlobalDataAI pre-open force-refreshes ─────────────
        def _global_prewarm():
            try:
                self.global_intelligence.data_ai.fetch(force=True)
                log.info("[Orchestrator] GlobalDataAI pre-open prewarm complete.")
            except Exception as _pw_exc:
                log.warning("[Orchestrator] GlobalDataAI prewarm failed: %s", _pw_exc)
        sched_lib.every().day.at("08:45").do(_global_prewarm)
        sched_lib.every().day.at("09:00").do(_global_prewarm)
        sched_lib.every().day.at("09:10").do(_global_prewarm)

        # ── Intraday full-cycle slots ───────────────────────────────────
        # 09:45  first trade decision window
        sched_lib.every().day.at(SCHEDULE["trade_decision"]).do(self._guarded_cycle)
        # 10:00  DTA-EARLY-MOVE-SCAN-001: EMP-001-evidenced checkpoint, closes
        # the 09:45->10:30 scan gap for stocks that open normally then start
        # moving mid-morning (same full cycle, same risk/execution gates --
        # additive scan slot only, does not touch the 09:45 execution window)
        sched_lib.every().day.at(SCHEDULE["late_morning_scan"]).do(self._guarded_cycle)
        # 10:30  mid-morning re-scan
        sched_lib.every().day.at(SCHEDULE["mid_morning_scan"]).do(self._guarded_cycle)
        # 11:30  post-circuit / momentum phase
        sched_lib.every().day.at(SCHEDULE["mid_session_scan"]).do(self._guarded_cycle)
        # 13:00  afternoon session
        sched_lib.every().day.at(SCHEDULE["afternoon_scan"]).do(self._guarded_cycle)
        # 14:00  afternoon momentum window
        sched_lib.every().day.at(SCHEDULE["early_afternoon_scan"]).do(self._guarded_cycle)
        # 15:00  pre-expiry / closing trades
        sched_lib.every().day.at(SCHEDULE["closing_analysis"]).do(self._guarded_cycle)

        # ── Market open / close notifications ─────────────────────────
        sched_lib.every().day.at("09:15").do(self._market_open_notify)
        sched_lib.every().day.at("09:15").do(self._dhan_equity_readiness_probe_0915)  # FRZ-001
        # DTA-EOD-INTRADAY-SQUAREOFF-001: system-controlled close of ordinary
        # (non-CARRY) intraday positions, timed ahead of Dhan's own MIS auto
        # square-off (empirically observed firing as early as 15:11:37).
        sched_lib.every().day.at("15:05").do(self._do_eod_intraday_squareoff)
        sched_lib.every().day.at("15:30").do(self._market_close_notify)  # 15:30 IST = NSE close

        # ── EOD learning ───────────────────────────────────────────────
        def _guarded_eod():
            # EOD must never raise into run_pending() — independent of intraday failures.
            import traceback as _tb
            try:
                self.run_eod_learning()
                try:
                    from orchestrator.scheduler_health import get_scheduler_health
                    get_scheduler_health().record_eod_success()
                except Exception:
                    pass
            except Exception as _exc:
                log.critical(
                    "[GuardedEOD] \u26a0\ufe0f  EOD FAILURE  error=%s\n%s",
                    _exc, _tb.format_exc(),
                )
                try:
                    from orchestrator.scheduler_health import get_scheduler_health
                    get_scheduler_health().record_eod_failure(str(_exc))
                except Exception:
                    pass
        sched_lib.every().day.at(SCHEDULE["eod_learning"]).do(_guarded_eod)

        # ── DTA-EOD-SAME-DAY-RETRY-001: bounded same-day retry ──────────
        # The 15:35 slot above is the ONLY scheduled attempt per day — if it
        # gets interrupted (e.g. a deploy landing mid-run, as happened
        # 2026-09-22), there was previously no second chance until tomorrow's
        # regular slot. These 2 extra checks reuse the EXACT existing
        # STARTED/COMPLETED guard inside _do_eod_learning() (already
        # retry-safe) — they just give it 2 more chances THE SAME DAY.
        # Each check is cheap and a safe no-op if today is already COMPLETED.
        def _guarded_eod_retry(attempt_label: str):
            try:
                from config import is_nse_holiday
                if is_nse_holiday():
                    return  # market closed today — EOD is correctly NEVER_STARTED
                status = self._eod_status_today()
                if status.get("status") == "COMPLETED":
                    return  # already done — nothing to do, no wasted work
                log.warning(
                    "[GuardedEOD] Same-day retry (%s): today's EOD status=%s — "
                    "re-triggering full pipeline.",
                    attempt_label, status.get("status", "NEVER_STARTED"),
                )
                self.run_eod_learning()
            except Exception as _exc:
                log.critical("[GuardedEOD] Same-day retry (%s) FAILURE error=%s",
                             attempt_label, _exc)

        def _guarded_eod_final_check():
            try:
                from config import is_nse_holiday
                if is_nse_holiday():
                    return  # market closed today (weekend/NSE holiday) — not a failure
                status = self._eod_status_today()
                if status.get("status") == "COMPLETED":
                    return  # completed by the original slot or a retry — no alert
                from notifications.notifier_manager import get_notifier
                get_notifier().send_alert(
                    "\u26a0\ufe0f <b>[EOD Learning FAILED]</b> Today's EOD pipeline did "
                    "not complete after 3 attempts (15:35 + 2 same-day retries). "
                    f"Last known status: {status.get('status', 'NEVER_STARTED')}. "
                    "Check container logs — will retry again at tomorrow's regular slot."
                )
            except Exception as _exc:
                log.critical("[GuardedEOD] Final-check alert FAILURE error=%s", _exc)

        sched_lib.every().day.at(SCHEDULE["eod_learning_retry_1"]).do(
            lambda: _guarded_eod_retry("retry_1")
        )
        sched_lib.every().day.at(SCHEDULE["eod_learning_retry_2"]).do(
            lambda: _guarded_eod_retry("retry_2")
        )
        sched_lib.every().day.at(SCHEDULE["eod_learning_final_check"]).do(
            _guarded_eod_final_check
        )

        # ── Post-market deep scan (Phase D) — 16:45 IST ───────────────
        sched_lib.every().day.at(SCHEDULE["post_market_scan"]).do(self._run_post_market_scan)

        # ── Pre-market refiner (Phase G) — 08:45 IST ──────────────────
        sched_lib.every().day.at(SCHEDULE["premarket_refiner"]).do(self._run_premarket_refiner)

        # ── DTA-SELECTION-ENGINE-001: build (08:20), time exit (14:00), score (16:55) ──
        sched_lib.every().day.at(SCHEDULE["selection_engine_build"]).do(self._run_selection_engine_daily)
        sched_lib.every().day.at(SCHEDULE["selection_engine_exit"]).do(self._do_selection_engine_exit)
        sched_lib.every().day.at(SCHEDULE["selection_engine_score"]).do(self._run_selection_engine_daily)
        sched_lib.every().day.at(SCHEDULE["intraday_5m_topup"]).do(self._run_intraday_topup)
        sched_lib.every().day.at(SCHEDULE["options_iv_snapshot"]).do(self._run_options_iv_snapshot)

        # ── Fix 1: Intraday candidate TTL refresh — 11:30 and 13:30 IST ──────
        # Re-validates expired prepared candidates against live LTPs.
        # Extends TTL by 4h for setups that are still structurally intact.
        sched_lib.every().day.at("11:30").do(
            lambda: self._run_intraday_refresh("mid_session")
        )
        sched_lib.every().day.at("13:30").do(
            lambda: self._run_intraday_refresh("afternoon")
        )

        # ── Fix 7: Daily nifty500_universe.json rebuild — 16:15 IST (post-market) ──
        # Runs every trading day so the 16:45 post-market candidate scan always
        # scores all 230 symbols against today's closing prices.
        sched_lib.every().day.at("16:15").do(self._run_weekly_universe_rebuild)

        # ── Weekend intelligence ────────────────────────────────────────
        # Day-of-week guard is inside the runner methods; every().day fires
        # daily but the guard returns immediately on non-weekend days.
        sched_lib.every().day.at(SCHEDULE["saturday_intelligence"]).do(
            self._run_saturday_intelligence
        )
        sched_lib.every().day.at(SCHEDULE["sunday_intelligence"]).do(
            self._run_sunday_intelligence
        )

        # ── OIOS Phase F weekly research (Saturday 17:30 IST) ─────────────────
        # Day-of-week guard inside the method; fires daily but no-ops Mon–Fri, Sun.
        sched_lib.every().day.at("17:30").do(self._run_oios_weekly_research)

        # V2: position monitor + scanner event poll (every 5 min, market hours only)
        def _five_min_tasks():
            if not self._is_market_session():
                return
            self.monitor_open_positions()
            self._check_scanner_events()   # V2: handle event-driven mini rescans

        sched_lib.every(5).minutes.do(_five_min_tasks)

        # DTA-002: sync DTA-001 token into the live DhanFeed singleton every 5 min
        sched_lib.every(5).minutes.do(self._sync_dhan_token)

        # Readiness health snapshot every 30 min
        sched_lib.every(30).minutes.do(self._write_readiness_health)

        # Write initial readiness snapshot at scheduler start
        try:
            from live_operations.dhan_readiness_health import write_readiness_health
            write_readiness_health()
        except Exception as _rh0:
            log.debug("[Readiness] Startup health write failed: %s", _rh0)

        log.info("[Orchestrator] Scheduler armed.")
        log.info("  Pre-market : 08:00 init | 08:30 data warm-up + [Mon] universe rebuild")
        log.info("  Deep scans : 09:05 / 09:10 / 09:20  (MarketMonitor — opening window only)")
        log.info("  Full cycle : 09:45 / 10:30 / 11:30 / 13:00 / 14:00 / 15:00")
        log.info("  Intraday refresh: 11:30 (mid-session) | 13:30 (afternoon) — candidate TTL extension")
        log.info("  EOD        : 15:35")
        log.info("  Post-scan  : 16:45  (Phase D market scanner)")
        log.info("  Pre-mkt    : 08:45  (Phase G premarket refiner)")
        log.info("  Monitoring : every 5 min  |  Light scan: every 30s")
        log.info("  Weekend    : Saturday 08:00 deep accumulation | Sunday 09:00 Monday prep")

        self.bus.publish(SystemEvent(
            event_type=EventType.SYSTEM_STARTUP,
            source_agent="MasterOrchestrator",
            payload={"ts": datetime.now().isoformat()},
        ))
        try:
            from orchestrator.scheduler_health import get_scheduler_health
            import os as _os_sh
            get_scheduler_health().record_startup(
                container_id=_os_sh.environ.get("HOSTNAME", datetime.now().isoformat())
            )
        except Exception:
            pass

        def _run(_stop_event: threading.Event):
            _heartbeat_counter = 0
            log.info("[Scheduler] SYSTEM LOOP ACTIVE — 15s resolution")
            while not self._halt:
                try:
                    sched_lib.run_pending()
                except Exception as _exc:
                    log.error("[Scheduler] Exception in run_pending — continuing: %s", _exc)
                    # Flag session dirty — any unhandled slot exception (including
                    # order_manager mid-trade crashes) must reset the stability streak.
                    try:
                        from learning_system.strategy_performance_tracker import get_stability_ledger
                        get_stability_ledger().flag_session_issue(
                            f"SCHEDULER_EXCEPTION: {type(_exc).__name__}: {_exc}")
                    except Exception:
                        pass
                _heartbeat_counter += 1
                # Log heartbeat + publish event every 5 min (20 × 15s)
                if _heartbeat_counter >= 20:
                    _heartbeat_counter = 0
                    log.info("[Scheduler] SYSTEM LOOP ACTIVE — heartbeat OK")
                    try:
                        from system_monitor.memory_guard import sample as _mem_sample
                        _mem_sample()
                    except Exception:
                        pass
                    try:
                        self.bus.publish(SystemEvent(
                            event_type=EventType.SYSTEM_HEARTBEAT,
                            source_agent="MasterOrchestrator",
                            payload={"ts": datetime.now().isoformat(), "uptime": "ok"},
                        ))
                    except Exception:
                        pass
                time.sleep(15)   # 15s resolution gives < 15s slot jitter
            # _halt was set (kill-switch / drawdown breach) — signal main to exit
            # so the container can be restarted cleanly by Docker/systemd.
            log.critical("[Scheduler] _halt=True — scheduler loop exited. Signalling main thread.")
            _stop_event.set()

        # _stop_event is injected after signal handlers are registered in main.py;
        # use a placeholder Event here — main.py will replace it via set_stop_event().
        self._main_stop_event = threading.Event()

        t = threading.Thread(
            target=_run,
            args=(self._main_stop_event,),
            daemon=True,
            name="Scheduler",
        )
        t.start()
        log.info("[Orchestrator] Scheduler thread running (15s resolution).")


    def _startup_csv_orphan_audit(self) -> None:
        """
        Fix: Startup CSV Orphan Audit.

        Reads paper_trades.csv immediately on startup and detects any OPEN row
        that has no matching CLOSE row.  Cross-checks against order_manager's
        in-memory state so positions that ARE being tracked are not falsely
        flagged.  Any truly orphaned row → CRITICAL log + Telegram alert.

        This runs synchronously before the scheduler thread starts so the
        user is notified within seconds of container boot.
        """
        import csv
        from pathlib import Path

        csv_path = Path("data/paper_trades.csv")
        if not csv_path.exists():
            log.info("[OrphanAudit] paper_trades.csv not found — skipping.")
            return

        try:
            rows = list(csv.DictReader(open(csv_path)))
        except Exception as exc:
            log.warning("[OrphanAudit] Could not read CSV: %s", exc)
            return

        opens  = {r["order_id"]: r for r in rows if r.get("event", "").strip() == "OPEN"}
        closes = {r["order_id"] for r in rows  if r.get("event", "").strip() == "CLOSE"}
        orphan_ids = set(opens.keys()) - closes

        if not orphan_ids:
            log.info("[OrphanAudit] CSV integrity OK — 0 orphaned positions.")
            return

        # Cross-check: is the order_manager already tracking these?
        try:
            tracked_ids = {o.order_id for o in self.order_manager.get_open_orders()}
        except Exception:
            tracked_ids = set()

        truly_orphaned = orphan_ids - tracked_ids
        tracked_orphans = orphan_ids & tracked_ids

        for oid in tracked_orphans:
            log.info(
                "[OrphanAudit] %s is OPEN-without-CLOSE in CSV but IS tracked "
                "by order_manager — restore OK.",
                opens[oid].get("symbol", oid),
            )

        if not truly_orphaned:
            log.info(
                "[OrphanAudit] All %d CSV-open positions are tracked — no action needed.",
                len(orphan_ids),
            )
            return

        # ── Categorize: SIM_ paper artifacts vs real/Dhan orphans ──────────
        # HISTORICAL_SIM_ARTIFACT — order_id starts with "SIM_": created in a
        #   paper-mode session, never sent to Dhan, no live capital at risk.
        #   These should have been closed by _reconcile_sim_paper_artifacts()
        #   earlier in __init__; if they appear here it means they are within
        #   the 7-day restore window and require no immediate action.
        # REAL_ORPHAN — non-SIM_ order_id not tracked by OrderManager:
        #   could represent a live Dhan position without a corresponding record.
        #   Requires immediate investigation.
        sim_artifacts = {oid for oid in truly_orphaned if oid.startswith("SIM_")}
        real_orphans  = truly_orphaned - sim_artifacts

        if sim_artifacts:
            for oid in sorted(sim_artifacts):
                r = opens[oid]
                log.info(
                    "[OrphanAudit] HISTORICAL_SIM_ARTIFACT: %s %s %s @ %s — "
                    "SIM_ paper record, no live Dhan exposure. "
                    "Will be reconciled by ORJ-001 once outside the 7-day restore window.",
                    r.get("symbol", oid), r.get("direction", "?"),
                    r.get("quantity", "?"), r.get("entry_price", "?"),
                )

        if not real_orphans:
            log.info(
                "[OrphanAudit] %d HISTORICAL_SIM_ARTIFACT(s) noted — "
                "SIM_ paper records, no live trading risk. 0 REAL_ORPHAN(s). "
                "No alert required.",
                len(sim_artifacts),
            )
            return

        # Build CRITICAL alert for real/Dhan orphans only
        lines = []
        for oid in sorted(real_orphans):
            r = opens[oid]
            lines.append(
                f"  [REAL_ORPHAN] {r.get('symbol','?')} {r.get('direction','?')} "
                f"{r.get('quantity','?')} @ {r.get('entry_price','?')} "
                f"(SL={r.get('stop_loss','?')})  order_id={oid}"
            )
        alert_body = (
            f"WARNING: {len(real_orphans)} REAL_ORPHAN(s) found in paper_trades.csv "
            f"as OPEN without a CLOSE row AND not tracked by order_manager:\n"
            + "\n".join(lines)
            + "\nThese are non-SIM_ order IDs — potential live Dhan positions without "
            "a corresponding record. Manual review required immediately."
        )
        log.critical("[OrphanAudit] %s", alert_body)

        try:
            from notifications import get_notifier
            get_notifier().market_alert("⚠️ ORPHAN POSITION ALERT", alert_body)
        except Exception as exc:
            log.warning("[OrphanAudit] Telegram alert failed: %s", exc)

    def set_stop_event(self, stop_event: threading.Event) -> None:
        """Let main.py inject the real stop Event so halt propagates to the main loop."""
        self._main_stop_event = stop_event

    def shutdown(self):
        """Gracefully shut down the task queue and publish SYSTEM_SHUTDOWN event."""
        log.info("Shutting down AI Trading Brain…")
        try:
            from knowledge_system.option_research_observer import stop_option_research
            stop_option_research()
        except Exception:
            log.warning("[OptionResearch] Observer shutdown failed", exc_info=True)
        self.bus.publish(SystemEvent(
            event_type=EventType.SYSTEM_SHUTDOWN,
            source_agent="MasterOrchestrator",
            payload={"ts": datetime.now().isoformat()},
        ))
        self.task_queue.shutdown(timeout=5.0)
