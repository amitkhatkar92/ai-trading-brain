"""DTA-REFERENCE-ENTRY-GUARD-001: no return is measured from a price the market never traded."""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from data_integrity import reference_entry_validity as rev
from data_integrity.reference_entry_validity import check_reference_entry
from opportunity_engine import equity_scanner_ai as scanner
from opportunity_engine.klp_outcome_engine import KLPOutcomeEngine
from scripts.repairs import repair_klp_invalid_entries as repair

TRADE_DATE = "2026-11-24"


@pytest.fixture(autouse=True)
def _clear_bar_cache():
    rev._cache.clear()
    yield
    rev._cache.clear()


@pytest.fixture
def db(tmp_path) -> Path:
    path = tmp_path / "market_behavior.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE ohlcv_daily (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL)"
    )
    conn.executemany(
        "INSERT INTO ohlcv_daily VALUES (?,?,?,?,?,?)",
        [("NESTLEIND.NS", TRADE_DATE, 1330.0, 1370.0, 1320.0, 1358.5),
         ("ITC.NS", TRADE_DATE, 300.0, 305.0, 298.0, 303.0)],
    )
    conn.commit()
    conn.close()
    return path


def _bars(*_args):
    return [{"date": "2026-11-25", "open": 1358, "high": 1362, "low": 1350, "close": 1355}] * 5


def _obs(obs_id, symbol, entry, event="KNOWLEDGE_OBSERVATION", **extra):
    rec = {
        "event_type": event, "obs_id": obs_id, "observation_id": obs_id,
        "trading_date": TRADE_DATE, "symbol": symbol, "direction": "BUY",
        "reference_entry": entry, "knowledge_target": entry * 1.03,
        "knowledge_stop_loss": entry * 0.98,
    }
    rec.update(extra)
    return rec


def _write(path: Path, records):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def _read(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ── validity check ──────────────────────────────────────────────────────────

def test_price_inside_session_range_is_valid(db):
    assert check_reference_entry("NESTLEIND", TRADE_DATE, 1345.0, db_path=db)["status"] == "VALID"


def test_price_just_outside_range_within_tolerance_is_valid(db):
    assert check_reference_entry("NESTLEIND", TRADE_DATE, 1371.5, db_path=db)["status"] == "VALID"
    assert check_reference_entry("NESTLEIND", TRADE_DATE, 1382.0, db_path=db)["status"] == "VALID"
    assert check_reference_entry("NESTLEIND", TRADE_DATE, 1390.0, db_path=db)["status"] == "INVALID"


def test_stale_price_outside_range_is_invalid(db):
    result = check_reference_entry("NESTLEIND", TRADE_DATE, 1448.46, db_path=db)
    assert result["status"] == "INVALID"
    assert result["reason"] == rev.REASON_OUTSIDE_RANGE
    assert result["session_high"] == 1370.0


def test_missing_bar_is_unverified_not_invalid(db):
    assert check_reference_entry("UNKNOWNCO", TRADE_DATE, 100.0, db_path=db)["status"] == "UNVERIFIED"


def test_missing_bar_with_flagged_non_live_price_is_invalid(db):
    result = check_reference_entry("UNKNOWNCO", TRADE_DATE, 100.0, price_is_live=False, db_path=db)
    assert result["status"] == "INVALID"


def test_missing_database_fails_open(tmp_path):
    assert check_reference_entry("ITC", TRADE_DATE, 300.0, db_path=tmp_path / "none.db")["status"] == "UNVERIFIED"


def test_no_entry_price_is_invalid(db):
    assert check_reference_entry("ITC", TRADE_DATE, 0, db_path=db)["status"] == "INVALID"


# ── outcome engine ──────────────────────────────────────────────────────────

def _engine(tmp_path, db, fetcher):
    return KLPOutcomeEngine(
        data_dir=tmp_path / "klp", pit_dir=tmp_path / "pit", _ohlcv_fetcher=fetcher,
        _today=date(2026, 11, 27),
        _entry_checker=lambda s, d, e, live: check_reference_entry(s, d, e, live, db_path=db),
    )


def test_invalid_entry_gets_marker_and_no_outcome(tmp_path, db):
    (tmp_path / "klp").mkdir()
    klp = tmp_path / "klp" / f"KLP_{TRADE_DATE}.jsonl"
    _write(klp, [_obs("bad", "NESTLEIND", 1448.46), _obs("good", "ITC", 301.0)])
    fetched = []
    engine = _engine(tmp_path, db, lambda s, d: fetched.append(s) or _bars())

    summary = engine.fill_pending_outcomes([TRADE_DATE])

    records = _read(klp)
    by_type = {(r["event_type"], r["obs_id"]) for r in records}
    assert ("OUTCOME_INVALID_ENTRY", "bad") in by_type
    assert ("OUTCOME_UPDATE", "bad") not in by_type
    assert ("OUTCOME_UPDATE", "good") in by_type
    assert fetched == ["ITC"]
    assert summary["invalid_entry"] == 1 and summary["processed"] == 1


def test_invalid_entry_is_not_retried(tmp_path, db):
    (tmp_path / "klp").mkdir()
    klp = tmp_path / "klp" / f"KLP_{TRADE_DATE}.jsonl"
    _write(klp, [_obs("bad", "NESTLEIND", 1448.46)])
    _engine(tmp_path, db, _bars).fill_pending_outcomes([TRADE_DATE])
    second = _engine(tmp_path, db, _bars).fill_pending_outcomes([TRADE_DATE])
    assert second["invalid_entry"] == 0
    assert len([r for r in _read(klp) if r["event_type"] == "OUTCOME_INVALID_ENTRY"]) == 1


def test_no_setup_observation_with_bad_price_is_marked(tmp_path, db):
    (tmp_path / "klp").mkdir()
    klp = tmp_path / "klp" / f"KLP_{TRADE_DATE}.jsonl"
    rec = {"event_type": "SCAN_NO_SETUP", "obs_id": "ns1", "observation_id": "ns1",
           "trading_date": TRADE_DATE, "symbol": "NESTLEIND", "ltp": 1448.46}
    _write(klp, [rec])
    engine = _engine(tmp_path, db, _bars)
    engine.fill_pending_outcomes([TRADE_DATE])
    types = [r["event_type"] for r in _read(klp)]
    assert "OUTCOME_INVALID_ENTRY" in types and "SCAN_NO_SETUP_OUTCOME" not in types
    assert engine._load_pending_no_setup_obs(TRADE_DATE) == []


def test_checker_failure_fails_open(tmp_path, db):
    (tmp_path / "klp").mkdir()
    klp = tmp_path / "klp" / f"KLP_{TRADE_DATE}.jsonl"
    _write(klp, [_obs("ok", "ITC", 301.0)])

    def boom(*_a):
        raise RuntimeError("db locked")

    engine = KLPOutcomeEngine(
        data_dir=tmp_path / "klp", pit_dir=tmp_path / "pit", _ohlcv_fetcher=_bars,
        _today=date(2026, 11, 27), _entry_checker=boom,
    )
    assert engine.fill_pending_outcomes([TRADE_DATE])["processed"] == 1


# ── scanner producer ────────────────────────────────────────────────────────

def test_missing_live_quote_is_tagged_simulated_and_yields_no_signal(monkeypatch):
    live = {"RELIANCE": 1307.0}
    monkeypatch.setattr(scanner, "_fetch_live_prices", lambda symbols: live)
    monkeypatch.setattr(scanner, "_PRICE_CACHE", dict(live))
    monkeypatch.setattr(scanner, "_PRICE_CACHE_TS", time.monotonic())
    rows = {r["symbol"]: r for r in scanner._live_watchlist()}
    assert rows["RELIANCE"]["price_source"] == "LIVE" and rows["RELIANCE"]["price_is_live"] is True
    simulated = next(r for s, r in rows.items() if s != "RELIANCE")
    assert simulated["price_source"] == "SIMULATED" and simulated["price_is_live"] is False
    assert scanner.EquityScannerAI()._identify_setup(simulated, None) == (None, "simulated_price")


def test_old_cached_quote_is_real_but_not_live(monkeypatch):
    live = {"RELIANCE": 1307.0}
    monkeypatch.setattr(scanner, "_fetch_live_prices", lambda symbols: live)
    monkeypatch.setattr(scanner, "_PRICE_CACHE", dict(live))
    monkeypatch.setattr(scanner, "_PRICE_CACHE_TS", time.monotonic() - scanner._PRICE_MAX_AGE_S - 5)
    row = next(r for r in scanner._live_watchlist() if r["symbol"] == "RELIANCE")
    assert row["price_source"] == "STALE" and row["price_is_live"] is False


# ── scan-time price refresh (prepared pool was priced at yesterday's close) ──

def _fresh_cache(monkeypatch, prices, age_s=0.0):
    monkeypatch.setattr(scanner, "_PRICE_CACHE", dict(prices))
    monkeypatch.setattr(scanner, "_PRICE_CACHE_TS", time.monotonic() - age_s)


def test_scan_refresh_fetches_static_and_prepared_symbols(monkeypatch):
    _fresh_cache(monkeypatch, {"OLD": 1.0}, age_s=3600)
    monkeypatch.setattr(scanner, "_PREPARED_PRICE_SYMBOLS", {"APLAPOLLO", "RUBICON"})
    requested = []
    monkeypatch.setattr(scanner, "_do_fetch_prices",
                        lambda syms: requested.extend(syms) or {s: 100.0 for s in syms})
    assert scanner._refresh_prices_for_scan(["RELIANCE   "]) is True
    assert set(requested) == {"RELIANCE", "APLAPOLLO", "RUBICON"}
    assert scanner._PRICE_CACHE["APLAPOLLO"] == 100.0 and "OLD" not in scanner._PRICE_CACHE
    assert scanner._prices_are_fresh()


def test_scan_refresh_is_a_noop_when_cache_is_fresh(monkeypatch):
    _fresh_cache(monkeypatch, {"RELIANCE": 1307.0}, age_s=5)
    monkeypatch.setattr(scanner, "_do_fetch_prices", lambda syms: pytest.fail("must not fetch"))
    assert scanner._refresh_prices_for_scan(["RELIANCE"]) is True


def test_scan_refresh_keeps_cache_on_empty_result_or_failure(monkeypatch):
    _fresh_cache(monkeypatch, {"RELIANCE": 1307.0}, age_s=3600)
    monkeypatch.setattr(scanner, "_do_fetch_prices", lambda syms: {})
    assert scanner._refresh_prices_for_scan(["RELIANCE"]) is False
    assert scanner._PRICE_CACHE == {"RELIANCE": 1307.0}

    def boom(_syms):
        raise RuntimeError("feed down")

    monkeypatch.setattr(scanner, "_do_fetch_prices", boom)
    assert scanner._refresh_prices_for_scan(["RELIANCE"]) is False
    assert scanner._PRICE_CACHE == {"RELIANCE": 1307.0}


def test_scan_refresh_gives_up_after_the_timeout(monkeypatch):
    _fresh_cache(monkeypatch, {"RELIANCE": 1307.0}, age_s=3600)
    monkeypatch.setattr(scanner, "_SCAN_PRICE_REFRESH_TIMEOUT_S", 0.05)
    monkeypatch.setattr(scanner, "_do_fetch_prices", lambda syms: time.sleep(0.5) or {"X": 1.0})
    assert scanner._refresh_prices_for_scan(["RELIANCE"]) is False
    assert scanner._PRICE_CACHE == {"RELIANCE": 1307.0}


def test_refresh_is_disabled_under_pytest():
    assert scanner._scan_price_refresh_enabled() is False


# ── KLP observation carries the flag ────────────────────────────────────────

def test_observation_record_records_price_liveness():
    from datetime import datetime, timezone
    from opportunity_engine.klp_evaluator import _build_obs_record

    sig = SimpleNamespace(symbol="ITC", direction=SimpleNamespace(value="BUY"), entry_price=300.0,
                          stop_loss=295.0, target_price=310.0, atr=3.0, price_is_live=False)
    rec = _build_obs_record(sig, 0.5, 1, True, datetime.now(timezone.utc), TRADE_DATE, 10)
    assert rec["price_is_live"] is False


# ── repair tool ─────────────────────────────────────────────────────────────

def _repair_fixture(tmp_path):
    data = tmp_path / "data"
    (data / "klp").mkdir(parents=True)
    outcome = {"event_type": "OUTCOME_UPDATE", "obs_id": "bad", "observation_id": "bad",
               "trading_date": TRADE_DATE, "symbol": "NESTLEIND", "t1_ret_pct": -8.8}
    good_outcome = dict(outcome, obs_id="good", observation_id="good", symbol="ITC", t1_ret_pct=0.4)
    _write(data / "klp" / f"KLP_{TRADE_DATE}.jsonl", [
        _obs("bad", "NESTLEIND", 1448.46), outcome,
        _obs("good", "ITC", 301.0), good_outcome,
    ])
    ledger_rows = [
        {"source": "klp", "source_run_id": "klp_bad", "symbol": "NESTLEIND", "t1_ret_pct": -8.8},
        {"source": "klp", "source_run_id": "klp_good", "symbol": "ITC", "t1_ret_pct": 0.4},
        {"source": "shadow", "source_run_id": "klp_bad", "symbol": "NESTLEIND"},
    ]
    _write(data / "shadow_evidence_ledger.jsonl", ledger_rows)
    _write(data / "knowledge_evidence_ledger.jsonl", ledger_rows)
    return data


def test_repair_dry_run_changes_nothing(tmp_path, db):
    data = _repair_fixture(tmp_path)
    before = (data / "shadow_evidence_ledger.jsonl").read_text(encoding="utf-8")
    summary = repair.run(data, db, apply=False)
    assert summary["outcomes_quarantined"] == 1 and summary["applied"] is False
    assert (data / "shadow_evidence_ledger.jsonl").read_text(encoding="utf-8") == before
    assert not (data / "ksl").exists()


def test_repair_apply_quarantines_only_the_invalid_evidence(tmp_path, db):
    data = _repair_fixture(tmp_path)
    summary = repair.run(data, db, apply=True)

    klp = _read(data / "klp" / f"KLP_{TRADE_DATE}.jsonl")
    marker = next(r for r in klp if r["event_type"] == "OUTCOME_INVALID_ENTRY")
    assert marker["obs_id"] == "bad" and marker["original_outcome"]["t1_ret_pct"] == -8.8
    assert [r["obs_id"] for r in klp if r["event_type"] == "OUTCOME_UPDATE"] == ["good"]

    for name in repair.LEDGERS:
        rows = _read(data / name)
        assert [r["symbol"] for r in rows if r["source"] == "klp"] == ["ITC"]
        assert any(r["source"] == "shadow" for r in rows)
    assert len(_read(data / repair.QUARANTINE_FILE)) == 1
    assert len(summary["backups"]) == 3
    assert all(Path(b).exists() for b in summary["backups"])


def test_repair_is_idempotent(tmp_path, db):
    data = _repair_fixture(tmp_path)
    repair.run(data, db, apply=True)
    again = repair.run(data, db, apply=True)
    assert again["outcomes_quarantined"] == 0 and again["klp_files_changed"] == 0
    assert len(_read(data / repair.QUARANTINE_FILE)) == 1
