"""Unit tests for analytics/spy_2h_context.py — SPY 2H structure read used to
tag the 2H regular-session candle pings."""
from datetime import datetime, timedelta

import pandas as pd

from analytics import spy_2h_context as ctx


def _bars(start: datetime, rows):
    idx = [start + timedelta(minutes=5 * i) for i in range(len(rows))]
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx),
                        columns=["Open", "High", "Low", "Close", "Volume"])


def _candle(close_dt, hi, lo, c=None, o=None):
    return ctx.Candle(close_dt=close_dt, open=o if o is not None else lo,
                      high=hi, low=lo, close=c if c is not None else hi)


# ── build_2h_rth_candles ────────────────────────────────────────────────
def test_build_2h_rth_buckets_one_day():
    # one RTH day of 5m bars 09:30-16:00 -> 4 candles
    day = datetime(2026, 12, 3, 9, 30)
    rows = [(100.0, 100.5, 99.5, 100.0, 100)] * 78  # 09:30..16:25 (78 bars covers RTH)
    bars = _bars(day, rows)
    cs = ctx.build_2h_rth_candles(bars)
    closes = [c.close_dt for c in cs]
    assert datetime(2026, 12, 3, 11, 30) in closes
    assert datetime(2026, 12, 3, 13, 30) in closes
    assert datetime(2026, 12, 3, 15, 30) in closes
    assert datetime(2026, 12, 3, 16, 0) in closes
    assert len(cs) == 4


def test_build_2h_rth_high_low_from_bars():
    day = datetime(2026, 12, 3, 9, 30)
    rows = [(100.0, 100.5, 99.5, 100.0, 100)] * 24  # 09:30..11:25 (first 2H bucket)
    rows[5] = (100.0, 103.0, 99.5, 101.0, 100)   # high in bucket 1
    rows[9] = (100.0, 100.5, 98.0, 99.0, 100)    # low in bucket 1
    bars = _bars(day, rows)
    cs = ctx.build_2h_rth_candles(bars)
    c1 = [c for c in cs if c.close_dt == datetime(2026, 12, 3, 11, 30)][0]
    assert c1.high == 103.0
    assert c1.low == 98.0


# ── classify ──────────────────────────────────────────────────────────────
def test_classify_uptrend_hh_hl():
    cs = [
        _candle(datetime(2026, 12, 3, 11, 30), 100.0, 98.0),
        _candle(datetime(2026, 12, 3, 13, 30), 101.5, 99.5),
        _candle(datetime(2026, 12, 3, 15, 30), 103.0, 101.0),
    ]
    line = ctx.classify(cs, as_of=datetime(2026, 12, 3, 15, 30), tol=0.0)
    assert "Uptrend" in line and "higher highs" in line


def test_classify_downtrend_lh_ll():
    cs = [
        _candle(datetime(2026, 12, 3, 11, 30), 103.0, 101.0),
        _candle(datetime(2026, 12, 3, 13, 30), 101.5, 99.5),
        _candle(datetime(2026, 12, 3, 15, 30), 100.0, 98.0),
    ]
    line = ctx.classify(cs, as_of=datetime(2026, 12, 3, 15, 30), tol=0.0)
    assert "Downtrend" in line and "lower highs" in line


def test_classify_range_mixed():
    cs = [
        _candle(datetime(2026, 12, 3, 11, 30), 101.0, 99.0),
        _candle(datetime(2026, 12, 3, 13, 30), 101.2, 98.9),  # higher high, lower low = no trend
        _candle(datetime(2026, 12, 3, 15, 30), 100.9, 99.1),
    ]
    line = ctx.classify(cs, as_of=datetime(2026, 12, 3, 15, 30), tol=0.0)
    assert "Range" in line
    assert "H 101.20" in line  # band high across the window


def test_classify_tolerance_reads_tiny_moves_as_range():
    # highs/lows drift up by ~0.05% each — within a 0.1% tol -> flat -> range
    cs = [
        _candle(datetime(2026, 12, 3, 11, 30), 600.00, 598.00),
        _candle(datetime(2026, 12, 3, 13, 30), 600.30, 598.30),
        _candle(datetime(2026, 12, 3, 15, 30), 600.60, 598.60),
    ]
    line = ctx.classify(cs, as_of=datetime(2026, 12, 3, 15, 30), tol=0.001)
    assert "Range" in line


def test_classify_as_of_filters_future_candles():
    # a later candle exists but as_of is at the 2nd close -> only first 2 used
    cs = [
        _candle(datetime(2026, 12, 3, 11, 30), 100.0, 98.0),
        _candle(datetime(2026, 12, 3, 13, 30), 101.5, 99.5),
        _candle(datetime(2026, 12, 3, 15, 30), 90.0, 88.0),  # crash later — must be ignored
    ]
    line = ctx.classify(cs, as_of=datetime(2026, 12, 3, 13, 30), tol=0.0)
    assert "Uptrend" in line  # first two are HH/HL; the crash candle is after as_of


def test_classify_none_when_thin():
    cs = [_candle(datetime(2026, 12, 3, 11, 30), 100.0, 98.0)]
    assert ctx.classify(cs, as_of=datetime(2026, 12, 3, 11, 30)) is None


def test_classify_backfill_uses_prior_day_candles():
    # today's candle 1 (11:30) + two from the prior day -> structure spans days
    cs = [
        _candle(datetime(2026, 12, 3, 13, 30), 100.0, 98.0),
        _candle(datetime(2026, 12, 3, 15, 30), 101.0, 99.0),
        _candle(datetime(2026, 12, 4, 11, 30), 102.0, 100.0),  # today candle 1
    ]
    line = ctx.classify(cs, as_of=datetime(2026, 12, 4, 11, 30), tol=0.0)
    assert "Uptrend" in line
