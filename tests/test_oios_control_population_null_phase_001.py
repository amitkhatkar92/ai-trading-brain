"""control_population crashed on sectors with a NULL theme_phase (float(None))."""
import sqlite3

from oios.phase_f.control_population import _compute_fingerprint_for_symbol


def _conn(theme_phase):
    c = sqlite3.connect(":memory:")
    c.executescript("""
        CREATE TABLE ohlcv_daily (symbol TEXT, trade_date TEXT, close REAL, volume REAL);
        CREATE TABLE universe_stocks (symbol TEXT, sector TEXT);
        CREATE TABLE sector_conviction_daily (record_date TEXT, sector TEXT,
            sector_conviction_score REAL, theme_phase TEXT);
        CREATE TABLE bhav_daily (symbol TEXT, trade_date TEXT, delivery_pct REAL);
    """)
    c.execute("INSERT INTO universe_stocks VALUES ('ACC.NS','CEMENT')")
    c.execute("INSERT INTO sector_conviction_daily VALUES ('2026-12-10','CEMENT',0.0,?)", (theme_phase,))
    for i in range(25):
        c.execute("INSERT INTO ohlcv_daily VALUES ('ACC.NS', ?, 100+?, 1000)",
                  (f"2026-11-{i + 1:02d}" if i < 30 else "", i))
    return c


def test_null_theme_phase_does_not_raise():
    fp = _compute_fingerprint_for_symbol("ACC.NS", "2026-12-10", _conn(None))
    assert fp["theme_phase"] == 0.0 and fp["sector"] == "CEMENT"


def test_named_theme_phase_is_one():
    assert _compute_fingerprint_for_symbol("ACC.NS", "2026-12-10", _conn("CONSENSUS"))["theme_phase"] == 1.0


def test_missing_sector_row_stays_none():
    c = _conn("X")
    c.execute("DELETE FROM sector_conviction_daily")
    assert _compute_fingerprint_for_symbol("ACC.NS", "2026-12-10", c)["theme_phase"] is None
