"""Container memory watch (DTA-MEMORY-GUARD-001).

The live container ran at 2.9 of its 3 GiB limit after three days, close enough that
an out-of-memory kill during market hours was a matter of time (one already happened
on 2026-12-02). The leak source is not yet identified, so this module does two cheap
things: it records the resident size every few minutes so growth is visible, and when
usage is high it asks glibc to give freed heap pages back to the OS (malloc_trim),
logging the size before and after so its effect is measured, not assumed.

It never raises and never touches trading state.
"""
from __future__ import annotations

import ctypes
import logging
import os
from typing import Any, Dict, Optional

from utils import get_logger

log = get_logger(__name__)

CGROUP_CURRENT = ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes")
CGROUP_MAX = ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")
TRIM_AT_PCT = 75.0
WARN_AT_PCT = 88.0


def _read_int(paths) -> Optional[int]:
    for p in paths:
        try:
            with open(p, encoding="utf-8") as fh:
                raw = fh.read().strip()
            if raw and raw != "max":
                return int(raw)
        except (OSError, ValueError):
            continue
    return None


def _rss_mb(status_path: str = "/proc/self/status") -> Optional[float]:
    try:
        with open(status_path, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    return None


def _malloc_trim() -> bool:
    try:
        return bool(ctypes.CDLL("libc.so.6").malloc_trim(0))
    except Exception:
        return False


def sample(trim: bool = True, current_paths=CGROUP_CURRENT, max_paths=CGROUP_MAX,
           status_path: str = "/proc/self/status", trimmer=_malloc_trim) -> Dict[str, Any]:
    """Return {rss_mb, limit_mb, pct, trimmed, rss_after_mb}; log one line. Never raises."""
    try:
        rss = _rss_mb(status_path)
        cur = _read_int(current_paths)
        limit = _read_int(max_paths)
        if limit is not None and limit > 1 << 50:      # cgroup v1 "unlimited"
            limit = None
        used_mb = (cur / 1048576.0) if cur is not None else rss
        limit_mb = (limit / 1048576.0) if limit else None
        pct = (used_mb / limit_mb * 100.0) if (used_mb and limit_mb) else None
        out: Dict[str, Any] = {"rss_mb": rss, "limit_mb": limit_mb, "pct": pct,
                               "trimmed": False, "rss_after_mb": None}
        if trim and pct is not None and pct >= TRIM_AT_PCT:
            out["trimmed"] = bool(trimmer())
            out["rss_after_mb"] = _rss_mb(status_path)
        msg = "[Memory] rss=%s MB  container=%s of %s MB (%s%%)%s" % (
            f"{rss:.0f}" if rss else "?", f"{used_mb:.0f}" if used_mb else "?",
            f"{limit_mb:.0f}" if limit_mb else "?", f"{pct:.0f}" if pct is not None else "?",
            f"  trim: {rss:.0f} -> {out['rss_after_mb']:.0f} MB" if out["rss_after_mb"] and rss else "")
        (log.warning if (pct or 0) >= WARN_AT_PCT else log.info)(msg)
        return out
    except Exception as exc:
        log.debug("[Memory] sample failed: %s", exc)
        return {"rss_mb": None, "limit_mb": None, "pct": None, "trimmed": False, "rss_after_mb": None}
