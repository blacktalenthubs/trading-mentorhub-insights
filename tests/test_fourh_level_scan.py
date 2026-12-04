"""Unit tests for analytics/fourh_level_scan.py — the server-side 4H level
break/reclaim/reject scanner (parallel trial vs the TV-native pine binding).

All dates use December 2026 (EST, UTC-5), where 09:30 ET = 14:30 UTC falls in
the 12:00-16:00 UTC 4H bucket = 07:00-11:00 ET. So the RTH-bound 4H candle opens
07:00 ET and the pre-RTH candle is 03:00-07:00 ET.
"""
from datetime import datetime, timedelta

import pandas as pd
import pytest

from analytics import fourh_level_scan as fls


def _bars(start: datetime, rows: list[tuple]) -> pd.DataFrame:
    """rows = list of (O,H,L,C,V); bars spaced 5 min from `start` (naive ET)."""
    idx = [start + timedelta(minutes=5 * i) for i in range(len(rows))]
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx),
                        columns=["Open", "High", "Low", "Close", "Volume"])


# ── grid ────────────────────────────────────────────────────────────────
def test_bucket_grid_est_contains_open():
    # 09:30 ET on an EST date → bucket starts 07:00 ET
    b = fls._bucket4h_start_et(datetime(2026, 12, 4, 9, 30))
    assert b == datetime(2026, 12, 4, 7, 0)


def test_bucket_grid_pre_rth_is_prior_block():
    rth = fls._bucket4h_start_et(datetime(2026, 12, 4, 9, 30))
    pre = rth - timedelta(seconds=fls._FOURH_SECONDS)
    assert pre == datetime(2026, 12, 4, 3, 0)


# ── compute_levels ──────────────────────────────────────────────────────
def test_compute_levels_pre_candle_and_rth_open():
    # pre-RTH candle 03:00-06:55 ET: engineer hi=105, lo=98, last close=101
    start = datetime(2026, 12, 4, 3, 0)
    pre_rows = []
    for i in range(48):  # 03:00..06:55 = 48 bars
        pre_rows.append((100.0, 100.5, 99.5, 100.0, 1000))
    pre_rows[10] = (100.0, 105.0, 99.5, 101.0, 1000)   # the high
    pre_rows[20] = (100.0, 100.5, 98.0, 99.0, 1000)    # the low
    pre_rows[-1] = (100.5, 100.8, 100.2, 101.0, 1000)  # last close -> pre_close
    df = _bars(start, pre_rows)

    # RTH open bar at 09:30 with open=102.5 (prepend the 07:00-09:25 gap bars too)
    gap = _bars(datetime(2026, 12, 4, 7, 0), [(100.0, 100.5, 99.5, 100.0, 500)] * 30)
    rth = _bars(datetime(2026, 12, 4, 9, 30), [(102.5, 103.0, 102.0, 102.8, 2000)] * 6)
    bars = pd.concat([df, gap, rth])

    lv = fls.compute_levels(bars, now_et=datetime(2026, 12, 4, 10, 0))
    assert lv is not None
    assert lv.pre_hi == pytest.approx(105.0)
    assert lv.pre_lo == pytest.approx(98.0)
    assert lv.pre_close == pytest.approx(101.0)
    assert lv.rth_open == pytest.approx(102.5)
    assert lv.pre_bucket_start == datetime(2026, 12, 4, 3, 0)


def test_compute_levels_none_before_pre_candle_closes():
    # now is 06:00 ET — pre candle (ends 07:00) hasn't closed yet
    start = datetime(2026, 12, 4, 3, 0)
    bars = _bars(start, [(100.0, 100.5, 99.5, 100.0, 1000)] * 36)
    assert fls.compute_levels(bars, now_et=datetime(2026, 12, 4, 6, 0)) is None


def test_compute_levels_rth_open_none_in_premarket():
    # pre candle closed (07:30 now) but RTH hasn't opened → rth_open None
    start = datetime(2026, 12, 4, 3, 0)
    pre = _bars(start, [(100.0, 101.0, 99.0, 100.0, 1000)] * 48)
    gap = _bars(datetime(2026, 12, 4, 7, 0), [(100.0, 100.5, 99.5, 100.0, 500)] * 6)
    bars = pd.concat([pre, gap])
    lv = fls.compute_levels(bars, now_et=datetime(2026, 12, 4, 7, 30))
    assert lv is not None
    assert lv.rth_open is None
    assert lv.pre_hi == pytest.approx(101.0)


# ── aggregate_10m ─────────────────────────────────────────────────────────
def test_aggregate_10m_pairs_and_drops_forming_bar():
    start = datetime(2026, 12, 4, 9, 30)
    # four 5m bars -> two 10m bars (09:30, 09:40); now=09:50 so both complete
    rows = [
        (100.0, 101.0, 99.5, 100.5, 10),   # 09:30
        (100.5, 102.0, 100.0, 101.5, 12),  # 09:35  -> 10m 09:30: O100 H102 L99.5 C101.5
        (101.5, 101.8, 100.8, 101.0, 8),   # 09:40
        (101.0, 103.0, 100.5, 102.5, 9),   # 09:45  -> 10m 09:40: O101.5 H103 L100.5 C102.5
    ]
    bars = _bars(start, rows)
    out = fls.aggregate_10m(bars, now_et=datetime(2026, 12, 4, 9, 50))
    assert list(out.index) == [datetime(2026, 12, 4, 9, 30), datetime(2026, 12, 4, 9, 40)]
    assert out.iloc[0]["High"] == pytest.approx(102.0)
    assert out.iloc[0]["Close"] == pytest.approx(101.5)
    assert out.iloc[1]["Low"] == pytest.approx(100.5)
    assert out.iloc[1]["Close"] == pytest.approx(102.5)

    # If now=09:45 the 09:40 bar is still forming -> dropped
    out2 = fls.aggregate_10m(bars, now_et=datetime(2026, 12, 4, 9, 45))
    assert list(out2.index) == [datetime(2026, 12, 4, 9, 30)]


# ── eval_level_signals ────────────────────────────────────────────────────
def _levels(pre_hi=105.0, pre_lo=95.0, rth_open=100.0):
    return fls.Levels(
        session_date="2026-12-04", pre_hi=pre_hi, pre_lo=pre_lo, pre_close=100.0,
        rth_open=rth_open, pre_bucket_start=datetime(2026, 12, 4, 3, 0),
        pre_bucket_end=datetime(2026, 12, 4, 7, 0),
    )


def _tenmin(rows):
    start = datetime(2026, 12, 4, 10, 0)
    idx = [start + timedelta(minutes=10 * i) for i in range(len(rows))]
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx),
                        columns=["Open", "High", "Low", "Close", "Volume"])


def test_long_breakup_over_pre_hi():
    bars10 = _tenmin([
        (104.0, 104.9, 103.8, 104.5, 10),  # prev close 104.5 <= 105
        (104.5, 106.0, 104.3, 105.8, 12),  # close 105.8 > 105  -> breakup
    ])
    sigs = fls.eval_level_signals("NVDA", _levels(), bars10, now_et=datetime(2026, 12, 4, 10, 25), state={})
    hi = [s for s in sigs if s.level_name == "pre H"]
    assert len(hi) == 1
    assert hi[0].direction == "BUY"
    assert hi[0].rule == "fourh_breakup"
    assert hi[0].stop == pytest.approx(104.3)  # 10m low


def test_short_reject_wick_and_lost_at_pre_hi():
    # high tags 105 but closes back below; prior close was also below -> wick+lost reject
    bars10 = _tenmin([
        (103.0, 104.0, 102.5, 103.5, 10),
        (103.5, 105.3, 103.0, 104.0, 12),  # high 105.3 >= 105, close 104 < 105
    ])
    sigs = fls.eval_level_signals("NVDA", _levels(), bars10, now_et=datetime(2026, 12, 4, 10, 25), state={})
    hi = [s for s in sigs if s.level_name == "pre H"]
    assert len(hi) == 1
    assert hi[0].direction == "SHORT"
    assert hi[0].rule == "fourh_reject"
    assert hi[0].stop == pytest.approx(105.3)  # 10m high


def test_short_loss_of_pre_lo():
    # was above pre_lo (95), closes below -> loss (short)
    bars10 = _tenmin([
        (96.0, 96.5, 95.2, 95.8, 10),  # prev close 95.8 >= 95
        (95.8, 96.0, 94.0, 94.3, 12),  # close 94.3 < 95
    ])
    sigs = fls.eval_level_signals("MU", _levels(), bars10, now_et=datetime(2026, 12, 4, 10, 25), state={})
    lo = [s for s in sigs if s.level_name == "pre L"]
    assert len(lo) == 1
    assert lo[0].direction == "SHORT"


def test_min_stop_filter_drops_noise():
    # breakup but 10m low is right at the close -> stop distance ~0 -> filtered
    bars10 = _tenmin([
        (104.0, 104.9, 103.8, 104.5, 10),
        (105.79, 106.0, 105.78, 105.8, 12),  # close 105.8, low 105.78 -> <0.08%
    ])
    sigs = fls.eval_level_signals("NVDA", _levels(), bars10, now_et=datetime(2026, 12, 4, 10, 25), state={})
    assert [s for s in sigs if s.level_name == "pre H"] == []


def test_dedup_cooldown_blocks_second_fire_same_level():
    state: dict = {}
    bars_a = _tenmin([
        (104.0, 104.9, 103.8, 104.5, 10),
        (104.5, 106.0, 104.3, 105.8, 12),
    ])
    first = fls.eval_level_signals("NVDA", _levels(), bars_a, now_et=datetime(2026, 12, 4, 10, 25),
                                   cooldown_min=30, state=state)
    assert len(first) == 1
    # same bar re-evaluated (next poll) -> no new fire
    again = fls.eval_level_signals("NVDA", _levels(), bars_a, now_et=datetime(2026, 12, 4, 10, 27),
                                   cooldown_min=30, state=state)
    assert again == []


def test_dedup_rearm_after_cooldown():
    state: dict = {}
    bars_a = _tenmin([
        (104.0, 104.9, 103.8, 104.5, 10),
        (104.5, 106.0, 104.3, 105.8, 12),  # bar @10:10
    ])
    fls.eval_level_signals("NVDA", _levels(), bars_a, now_et=datetime(2026, 12, 4, 10, 25),
                           cooldown_min=30, state=state)
    # a later bar (>30 min after the first fire) that re-crosses up -> re-arms
    later = pd.DataFrame(
        [(104.0, 104.9, 103.8, 104.5, 10), (104.5, 106.0, 104.3, 105.9, 12)],
        index=pd.DatetimeIndex([datetime(2026, 12, 4, 10, 50), datetime(2026, 12, 4, 11, 0)]),
        columns=["Open", "High", "Low", "Close", "Volume"],
    )
    out = fls.eval_level_signals("NVDA", _levels(), later, now_et=datetime(2026, 12, 4, 11, 15),
                                 cooldown_min=30, state=state)
    assert len(out) == 1


def test_no_signal_when_between_levels():
    bars10 = _tenmin([
        (99.0, 99.5, 98.5, 99.2, 10),
        (99.2, 99.8, 98.8, 99.4, 12),  # sits between pre_lo 95 and pre_hi 105, no cross
    ])
    # rth_open 100 — close 99.4 < 100 but prior 99.2 also < 100 and high 99.8 < 100 -> no reject
    sigs = fls.eval_level_signals("SPY", _levels(), bars10, now_et=datetime(2026, 12, 4, 10, 25), state={})
    assert sigs == []


def test_format_signal_contains_key_fields():
    sig = fls.Signal("NVDA", "pre H", "SHORT", "fourh_reject", 105.0, 104.0, 105.3,
                     datetime(2026, 12, 4, 10, 10), session_date="2026-12-04")
    msg = fls.format_signal(sig)
    assert "SCANNER" in msg and "NVDA SHORT" in msg
    assert "pre H 105.00" in msg
    assert "stop 105.30" in msg
