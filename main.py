"""
AI Trading Brain — Main Entry Point
======================================
Usage:
  python main.py                 # Run one immediate analysis cycle
  python main.py --schedule      # Run on intraday schedule (daemon mode)
  python main.py --backtest      # Re-run all strategy backtests
  python main.py --evolve        # Trigger strategy evolution pass
  python main.py --report        # Print learning engine report
  python main.py --dashboard     # Launch Control Tower Streamlit dashboard
  python main.py --discover      # Run Edge Discovery Engine manually
  python main.py --readiness     # Run system readiness checklist
  python main.py --paper         # Run in paper trading mode (no live orders)
  python main.py --pilot         # Run with pilot capital rules (₹20k, max 2 trades)
  python main.py --telegram      # Start Telegram command bot (@Amitkhatkarbot)
"""

import argparse
import sys
import os
import threading
from datetime import datetime as _dt

# Ensure console output handles Unicode/emoji characters (box-drawing, ₹, ✅, etc.)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Add project root to path so all imports resolve correctly
sys.path.insert(0, os.path.dirname(__file__))

from orchestrator import MasterOrchestrator
from utils import get_logger

log = get_logger("main")


def is_running_in_docker() -> bool:
    """Detect Docker execution via structural evidence only.

    The RUNNING_IN_DOCKER=1 env var is NOT sufficient proof on Linux.
    Old systemd-spawned host processes can carry that env var inherited
    from the service file.  We require physical container evidence:
      - /.dockerenv  (Docker bind-mounts this on every container)
      - cgroup markers (docker / kubepods / containerd in cgroup entries)

    The env var is accepted ONLY on Windows (where /.dockerenv cannot
    exist on the host and cgroup files don't exist).
    """
    import platform
    _on_windows = platform.system() == "Windows"

    # Windows: Docker Desktop containers don't have /proc or /.dockerenv
    # reliably, so fall back to the explicit env var as the only signal.
    if _on_windows:
        return os.getenv("RUNNING_IN_DOCKER") == "1"

    # Linux / macOS: require structural evidence — NOT just the env var.
    # /.dockerenv is bind-mounted by Docker on every container.
    if os.path.exists("/.dockerenv"):
        return True
    # cgroup v1 / v2 containment markers
    for cg_path in ("/proc/1/cgroup", "/proc/self/cgroup"):
        try:
            with open(cg_path, "r") as _f:
                _cg = _f.read()
                if "docker" in _cg or "kubepods" in _cg or "containerd" in _cg:
                    return True
        except Exception:
            pass
    return False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="AI Trading Brain — Hierarchical Multi-Agent System"
    )
    parser.add_argument("--schedule",  action="store_true",
                        help="Run on intraday schedule (daemon)")
    parser.add_argument("--backtest",  action="store_true",
                        help="Re-run all strategy backtests")
    parser.add_argument("--evolve",    action="store_true",
                        help="Run genetic algorithm evolution pass")
    parser.add_argument("--report",    action="store_true",
                        help="Print learning report and exit")
    parser.add_argument("--dashboard", action="store_true",
                        help="Launch Control Tower Streamlit dashboard")
    parser.add_argument("--discover",  action="store_true",
                        help="Run Edge Discovery Engine manually and print report")
    parser.add_argument("--readiness", action="store_true",
                        help="Run system readiness pre-flight checklist")
    parser.add_argument("--paper",     action="store_true",
                        help="Force paper trading mode (no live orders sent)")
    parser.add_argument("--pilot",     action="store_true",
                        help="Run with pilot capital rules (₹20k, max 2 trades)")
    parser.add_argument("--telegram",  action="store_true",
                        help="Start Telegram command bot (@Amitkhatkarbot) and block")
    parser.add_argument("--status",    action="store_true",
                        help="Print running status (PID, mode, start time) and exit")
    return parser.parse_args()


def _print_status() -> None:
    """Print current engine running status to stdout."""
    from utils import instance_lock
    s = instance_lock.get_status()
    width = 48
    print()
    print("=" * width)
    print("  AI TRADING ENGINE — STATUS")
    print("=" * width)
    if s["running"]:
        print(f"  Status  : RUNNING")
        print(f"  PID     : {s['pid']}")
        print(f"  Mode    : {s.get('mode', '?')}")
        print(f"  Started : {s.get('started_at', '?')}")
    else:
        print("  Status  : NOT RUNNING")
    print("=" * width)
    print()


def main():
    args = parse_args()

    # ── Override env with CLI flags ─────────────────────────────────────
    if args.paper:
        import config as _cfg
        _cfg.PAPER_TRADING = True
        os.environ["PAPER_TRADING"] = "true"

    # ── Status query — read-only, no lock needed ──────────────────────────
    if args.status:
        _print_status()
        return

    # ── Docker-only runtime guard ─────────────────────────────────────────
    if not is_running_in_docker():
        log.error(
            "[GUARD] Docker detection failed — not running inside a container. "
            "ENV RUNNING_IN_DOCKER=%s  /.dockerenv=%s  "
            "Use 'docker compose up' or set RUNNING_IN_DOCKER=1. Exiting.",
            os.getenv("RUNNING_IN_DOCKER", "<unset>"),
            os.path.exists("/.dockerenv"),
        )
        sys.exit(1)

    log.info("[Guard] Running inside Docker — single runtime enforced.")

    log.info("=" * 65)
    log.info("  AI TRADING BRAIN  |  HIERARCHICAL MULTI-AGENT SYSTEM")
    log.info("  Layers: 17  |  Agents: ~62  |  Date: %s",
             _dt.now().strftime("%Y-%m-%d"))
    log.info("=" * 65)

    # ── Mode: System readiness check ─────────────────────────────────────
    if args.readiness:
        import runpy
        readiness_path = os.path.join(os.path.dirname(__file__),
                                      "system_readiness_test.py")
        sys.argv = [readiness_path]   # strip --readiness; script has its own argparse
        runpy.run_path(readiness_path, run_name="__main__")
        return

    # ── Mode: Telegram command bot ────────────────────────────────────────
    if args.telegram:
        from notifications.telegram_bot import run_bot
        run_bot()
        return

    # ── Mode: Control Tower dashboard (no brain needed) ──────────────────
    if args.dashboard:
        log.info("Launching Control Tower dashboard…")
        dashboard_script = os.path.join(
            os.path.dirname(__file__), "control_tower", "dashboard_app.py")
        os.execv(
            sys.executable,
            [sys.executable, "-m", "streamlit", "run", dashboard_script],
        )
        return   # unreachable but keeps linters happy

    # ── Single-instance lock — prevent duplicate processes ────────────────
    from utils import instance_lock
    _lock_mode = (
        "schedule"     if args.schedule  else
        "pilot"        if args.pilot     else
        "backtest"     if args.backtest  else
        "evolve"       if args.evolve    else
        "discover"     if args.discover  else
        "report"       if args.report    else
        "single-cycle"
    )
    if not instance_lock.acquire(_lock_mode):
        sys.exit(1)

    import config as _cfgmod

    # Safety gate: live execution requires an explicit LIVE_TRADING_AUTHORIZED=true
    # alongside PAPER_TRADING=false.  Broker connectivity alone is NOT authorization.
    if not _cfgmod.PAPER_TRADING and os.getenv("LIVE_TRADING_AUTHORIZED", "").lower() != "true":
        log.warning(
            "[SAFETY] PAPER_TRADING=False but LIVE_TRADING_AUTHORIZED not set "
            "— forcing paper mode. Set LIVE_TRADING_AUTHORIZED=true in .env "
            "together with PAPER_TRADING=false to explicitly authorize live execution."
        )
        _cfgmod.PAPER_TRADING = True
        os.environ["PAPER_TRADING"] = "true"

    _trading_mode_str = "PAPER" if _cfgmod.PAPER_TRADING else "LIVE"
    log.info("=== TRADING ENGINE STARTED ===")
    log.info("  Mode    : %s | %s", _lock_mode, _trading_mode_str)
    log.info("  PID     : %d", os.getpid())
    log.info("  Time    : %s", _dt.now().strftime("%Y-%m-%d %H:%M:%S"))

    try:
        brain = MasterOrchestrator()

        # ── Mode: Edge Discovery (manual run) ─────────────────────────
        if args.discover:
            log.info("Running Edge Discovery Engine…")
            from models.market_data import MarketSnapshot, RegimeLabel, VolatilityLevel
            dummy = MarketSnapshot(
                timestamp=_dt.now(), indices={},
                regime=RegimeLabel.RANGE_MARKET,
                volatility=VolatilityLevel.MEDIUM,
                vix=15.0,
            )
            report = brain.edge_discovery.run_discovery_cycle(dummy, publish_event=False)
            print(report)
            print(brain.edge_discovery.get_ranking_report())

        # ── Mode: Learning report ──────────────────────────────────────
        elif args.report:
            brain.learning_engine._print_report()

        # ── Mode: Strategy backtests ───────────────────────────────────
        elif args.backtest:
            from strategy_lab.strategy_generator_ai import STRATEGY_PARAMS
            from strategy_lab.backtesting_ai import _BACKTEST_CACHE

            base_strategies = [
                "Breakout_Volume", "Momentum_Retest", "Mean_Reversion", "Trend_Pullback",
                "Bull_Call_Spread", "Iron_Condor_Range", "Hedging_Model",
                "Short_Straddle_IV_Spike", "Long_Straddle_Pre_Event",
                "Futures_Basis_Arb", "ETF_NAV_Arb",
            ]

            # Run backtests for all base strategies (evolved variants auto-loaded)
            for s in base_strategies:
                brain.backtesting_ai.run_full_backtest(s)

            # Collect all results (base + evolved variants populated by _populate_cache)
            results = dict(_BACKTEST_CACHE)

            # ── Print rich BACKTEST REPORT table ──────────────────────────
            from datetime import datetime
            width = 82
            date_str = datetime.now().strftime("%Y-%m-%d")
            passing  = [r for r in results.values() if r.passes_gate]
            failing  = [r for r in results.values() if not r.passes_gate]
            evolved_names = {n for n, p in STRATEGY_PARAMS.items()
                             if p.get("base_strategy")}

            print()
            print("═" * width)
            print(f"  BACKTEST REPORT  |  {date_str}  |  {len(results)} strategies tested")
            print("═" * width)
            header = (
                f"  {'Strategy':<34} {'WinRate':>7} {'Sharpe':>7} "
                f"{'WF%':>5} {'XMkt%':>6} {'OvFit':>6}  Status"
            )
            print(header)
            print("  " + "─" * (width - 2))

            for name, r in sorted(results.items(),
                                   key=lambda x: (not x[1].passes_gate, x[0])):
                tag      = " *" if name in evolved_names else "  "
                status   = "✅ PASS" if r.passes_gate else "❌ FAIL"
                reasons  = ""
                if not r.passes_gate and r.failure_reasons:
                    reasons = f"  [{'; '.join(r.failure_reasons[:2])}]"
                print(
                    f"  {name+tag:<34} "
                    f"{r.win_rate:>6.0%} "
                    f"{r.sharpe:>7.2f} "
                    f"{r.wf_consistency:>5.0%} "
                    f"{r.cross_market_pass_rate:>5.0%} "
                    f"{r.overfitting_ratio:>6.2f}  "
                    f"{status}{reasons}"
                )

            print("  " + "─" * (width - 2))
            disabled = [r.strategy_name for r in failing]
            disabled_str = ", ".join(disabled) if disabled else "None"
            print(f"  ✅ Passing: {len(passing)}   ❌ Failing: {len(failing)}")
            print(f"  Disabled this cycle: {disabled_str}")
            print(f"  (* = evolved variant)")
            print("═" * width)

            # Show SHM live health status (carry-over from previous runs)
            print()
            print("  Strategy Health Monitor — Live Performance Status:")
            brain.strategy_health.print_health_report()

            # Show MetaController regime view for a simulated snapshot
            print()
            from models.market_data import MarketSnapshot, RegimeLabel, VolatilityLevel
            dummy_snapshot = MarketSnapshot(
                timestamp=datetime.now(),
                indices={},
                regime=RegimeLabel.BULL_TREND,
                volatility=VolatilityLevel.MEDIUM,
                vix=14.0,
            )
            passing_set = {r.strategy_name for r in passing}
            all_strats  = list(STRATEGY_PARAMS.keys())
            print("  Simulated activation (Bull Trend / Normal Vol):")
            brain.meta_strategy.print_activation_report(dummy_snapshot, passing_set, all_strats)

        # ── Mode: Strategy evolution ───────────────────────────────────
        elif args.evolve:
            log.info("Running strategy GA evolution pass…")
            strategies = ["Breakout_Volume", "Momentum_Retest", "Mean_Reversion", "Trend_Pullback"]
            all_approved = []
            for s in strategies:
                approved = brain.strategy_evolution.run_evolution(s)
                all_approved.extend(approved)

            w = 80
            print("\n" + "═" * w)
            print("  EVOLUTION SUMMARY")
            print("═" * w)
            if all_approved:
                for v in all_approved:
                    print(f"  ✅  {v.variant_name:<40} "
                          f"train {v.train_excess_pct:+.2f}%  out-of-sample {v.oos_excess_pct:+.2f}%  "
                          f"({v.oos_verdict})")
                print()
                print(f"  {len(all_approved)} variant(s) saved to data/evolved_strategies.json")
                print(f"  They are leads for the shadow bench, not trading rules: test them forward before use.")
            else:
                print("  No variant was clearly profitable out of sample after costs this run.")
                print("  (Expected: the shipped setups have no edge as short-horizon trades; see lesson L-2026-12-17-06.)")
            print("═" * w + "\n")

        # ── Mode: Scheduled daemon ─────────────────────────────────────
        elif args.schedule:
            import signal

            log.info("Starting in scheduled daemon mode.")
            log.info("System will initialize at 08:00 and follow the intraday schedule.")
            log.info("Press Ctrl+C or send SIGTERM to stop.")

            # Verify runtime files match the build manifest (drift detection)
            try:
                from deployment.runtime_verifier import verify as _verify_runtime
                _verify_runtime()
            except Exception as _ve:
                log.warning("[Main] Runtime verification failed: %s", _ve)

            # FRZ-001 Phase 9: Startup self-check
            try:
                from release_manager.frz_runner import run_startup_checks as _frz_startup
                _frz_result = _frz_startup()
                log.info("[FRZ-001] Startup check: %s", "OK" if _frz_result.get("ok") else "WARNINGS — see STARTUP_HEALTH_REPORT.md")
                if _frz_result.get("failed_checks"):
                    log.warning("[FRZ-001] Failed: %s", ", ".join(_frz_result["failed_checks"]))
            except Exception as _frz_exc:
                log.warning("[FRZ-001] Startup check failed (non-critical): %s", _frz_exc)

            # Start Telegram command bot polling (daemon thread)
            # This enables /token, /status, /perf etc. in --schedule mode.
            try:
                from notifications.telegram_bot import get_telegram_bot
                _cmd_bot = get_telegram_bot()
                _cmd_bot.start()
                log.info("[Main] Telegram command bot started (polling for /token, /status, etc.)")
            except Exception as _e:
                log.warning("[Main] Telegram command bot failed to start: %s", _e)

            brain.start_scheduler()

            # Register clean shutdown on SIGTERM (sent by Windows Task Scheduler
            # and Windows Services when stopping the process)
            _stop = threading.Event()

            def _handle_stop(signum, frame):
                log.info("Stop signal received — shutting down scheduler…")
                brain.shutdown()
                _stop.set()

            signal.signal(signal.SIGTERM, _handle_stop)
            if hasattr(signal, "SIGBREAK"):          # Windows Ctrl+Break
                signal.signal(signal.SIGBREAK, _handle_stop)

            # Give the scheduler thread the real stop event so a kill-switch
            # halt (drawdown breach) also wakes the main loop and exits cleanly.
            brain.set_stop_event(_stop)

            try:
                while not _stop.is_set():
                    _stop.wait(timeout=60)
                    if _stop.is_set():
                        log.info("[Main] Stop event set — exiting main loop.")
            except KeyboardInterrupt:
                log.info("KeyboardInterrupt — shutting down scheduler…")
                brain.shutdown()

        # ── Mode: Pilot run ───────────────────────────────────────────────
        elif args.pilot:
            from pilot import get_pilot_controller, get_paper_broker
            pilot = get_pilot_controller()
            paper = get_paper_broker(capital=pilot._capital)
            log.info("Running PILOT cycle with ₹%.0f capital…", pilot._capital)
            brain.run_full_cycle()
            pilot.log_status()
            paper.print_portfolio()

        # ── Default: Single cycle ──────────────────────────────────────
        else:
            brain.run_full_cycle()

    except KeyboardInterrupt:
        log.info("KeyboardInterrupt — shutting down.")
    except Exception:
        log.exception("Unexpected crash in trading engine.")
        raise
    finally:
        log.info("=== TRADING ENGINE STOPPED ===")
        instance_lock.release()


if __name__ == "__main__":
    # Hard guard BEFORE any heavy imports or orchestrator init.
    # Prevents accidental execution via systemd, cron, nohup, or bare
    # `python main.py` on the host.  Only Docker sets RUNNING_IN_DOCKER=1
    # (or has /.dockerenv), so this exits immediately outside a container.
    if not is_running_in_docker():
        print(
            "ERROR: This system must run only inside Docker.\n"
            "Use: docker compose up -d\n"
            "Direct execution on the host is permanently blocked."
        )
        sys.exit(1)
    main()
