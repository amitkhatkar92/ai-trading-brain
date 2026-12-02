import numpy as np
import pandas as pd

from intraday_research import features as F

IST = 19800


def _day_frame(day_index, base_price=100.0, drift=0.0, vol=1000.0):
    """One full session of bars for epoch-day `day_index` (IST day)."""
    start_local = day_index * 86400 + F.OPEN_MIN * 60
    ts = [start_local - IST + 300 * i for i in range(F.SLOTS)]
    px = [base_price * (1 + drift * i) for i in range(F.SLOTS)]
    return pd.DataFrame({"ts": ts, "o": px, "h": [p * 1.001 for p in px], "l": [p * 0.999 for p in px],
                         "c": px, "v": [vol] * F.SLOTS})


def _history(n_days=30, last_drift=0.0005):
    frames = []
    base = 20000
    for i in range(n_days):
        drift = last_drift if i == n_days - 1 else 0.0
        frames.append(_day_frame(base + i, 100.0, drift))
    return pd.concat(frames, ignore_index=True)


def test_sessions_use_ist_slots_and_drop_short_days():
    df = _history(3)
    s = F.sessions_from_frame(df)
    assert len(s) == 3
    arr = next(iter(s.values()))
    assert np.isfinite(arr[3]).all()
    short = df.iloc[:40]
    assert F.sessions_from_frame(short) == {}


def test_features_never_use_bars_at_or_after_the_decision_slot():
    df = _history(30)
    sess = F.sessions_from_frame(df)
    last = sorted(sess)[-1]
    base = {r["k"]: r for r in F.session_rows("X", sess) if r["date"] == last}
    # corrupt every bar from slot 12 on: features at k=12 must not change
    sess2 = {d: a.copy() for d, a in sess.items()}
    sess2[last][:4, 13:] *= 1.5
    sess2[last][4, 12:] *= 7
    changed = {r["k"]: r for r in F.session_rows("X", sess2) if r["date"] == last}
    for key in ("gap", "ret_open", "vwap_dist", "range_pos", "rel_vol", "mom3", "range_x"):
        assert base[12][key] == changed[12][key], key
    # the target must change, because it is measured after the decision
    assert base[12]["y_1505"] != changed[12]["y_1505"]


def test_target_is_measured_from_next_bar_open():
    df = _history(30, last_drift=0.001)
    sess = F.sessions_from_frame(df)
    last = sorted(sess)[-1]
    row = [r for r in F.session_rows("X", sess) if r["date"] == last and r["k"] == 12][0]
    o = sess[last][0]
    assert abs(row["y_1505"] - (o[F.EXIT_1505] / o[12] - 1)) < 1e-12
    assert row["gap"] == sess[last][0][0] / sess[sorted(sess)[-2]][3][-1] - 1


def test_warmup_and_step_filters():
    df = _history(F.WARMUP_DAYS)
    assert F.session_rows("X", F.sessions_from_frame(df)) == []
