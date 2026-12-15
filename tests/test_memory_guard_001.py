"""DTA-MEMORY-GUARD-001."""
from system_monitor import memory_guard as mg


def _f(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def test_reports_usage_and_trims_when_high(tmp_path):
    status = _f(tmp_path, "s", "Name: x\nVmRSS:\t 2900000 kB\n")
    cur = _f(tmp_path, "c", str(2900 * 1048576))
    mx = _f(tmp_path, "m", str(3072 * 1048576))
    calls = []
    out = mg.sample(current_paths=(cur,), max_paths=(mx,), status_path=status,
                    trimmer=lambda: calls.append(1) or True)
    assert round(out["pct"]) == 94 and out["trimmed"] is True and calls == [1]
    assert round(out["limit_mb"]) == 3072


def test_no_trim_below_threshold_and_unlimited_cgroup(tmp_path):
    status = _f(tmp_path, "s", "VmRSS:\t 1000000 kB\n")
    cur = _f(tmp_path, "c", str(1000 * 1048576))
    mx = _f(tmp_path, "m", "max")
    out = mg.sample(current_paths=(cur,), max_paths=(mx,), status_path=status, trimmer=lambda: 1 / 0)
    assert out["pct"] is None and out["trimmed"] is False
    mx2 = _f(tmp_path, "m2", str(4096 * 1048576))
    out2 = mg.sample(current_paths=(cur,), max_paths=(mx2,), status_path=status, trimmer=lambda: 1 / 0)
    assert round(out2["pct"]) == 24 and out2["trimmed"] is False


def test_never_raises_on_missing_files():
    out = mg.sample(current_paths=("/nope",), max_paths=("/nope",), status_path="/nope")
    assert out["rss_mb"] is None and out["trimmed"] is False
