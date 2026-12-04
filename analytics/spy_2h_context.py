"""SPY 2H market-structure context for the 2H regular-session candle pings.

For each 2H RTH candle close we tag the Telegram ping with a one-line read of
SPY's own structure on the 2H timeframe (user 2026-12-04: "add a spy context
based on 2h candles — higher highs, lower highs/lower lows, range"):

  - 📈 Uptrend   — higher highs & higher lows
  - 📉 Downtrend — lower highs & lower lows
  - ↔ Range      — balancing in the same area

The read is computed AS OF a given candle-close time, so the backfill shows the
structure that was true at each past close (not "now"). 2H RTH candles are built
from 5m bars (Alpaca has no native 2h) on the 09:30-anchored RTH grid:
  9:30-11:30, 11:30-13:30, 13:30-15:30, 15:30-16:00 ET.

Pure logic (bar-building + classification) is separated from the data fetch so
it unit-tests without the network.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, time
from typing import Optional

import pandas as pd

logger = logging.getLogger(__name__)

# 2H RTH buckets by (start, end) time-of-day, ET. The last is the 30-min stub.
_RTH_2H_BUCKETS = [
    (time(9, 30), time(11, 30)),
    (time(11, 30), time(13, 30)),
    (time(13, 30), time(15, 30)),
    (time(15, 30), time(16, 0)),
]


@dataclass
class Candle:
    close_dt: datetime  # naive ET — the bucket's nominal close
    open: float
    high: float
    low: float
    close: float


def _lookback() -> int:
    try:
        return max(2, int(os.getenv("SPY_2H_CTX_LOOKBACK", "3")))
    except ValueError:
        return 3


def _tol_pct() -> float:
    try:
        return float(os.getenv("SPY_2H_CTX_TOL_PCT", "0.1")) / 100.0
    except ValueError:
        return 0.001


# ──────────────────────────────────────────────────────────────────────────
def build_2h_rth_candles(bars5m: pd.DataFrame) -> list[Candle]:
    """Build 09:30-anchored 2H RTH candles from 5m bars (naive ET index)."""
    if bars5m is None or bars5m.empty:
        return []
    out: list[Candle] = []
    # group by calendar day, then slice each RTH 2H bucket
    for day, day_bars in bars5m.groupby(bars5m.index.normalize()):
        day_date = day.date() if hasattr(day, "date") else day
        for start_t, end_t in _RTH_2H_BUCKETS:
            lo_dt = datetime.combine(day_date, start_t)
            hi_dt = datetime.combine(day_date, end_t)
            # [start, end) for intraday buckets; include the 16:00 bar for the stub
            if end_t == time(16, 0):
                mask = (day_bars.index >= lo_dt) & (day_bars.index <= hi_dt)
            else:
                mask = (day_bars.index >= lo_dt) & (day_bars.index < hi_dt)
            b = day_bars.loc[mask]
            if b.empty:
                continue
            out.append(Candle(
                close_dt=hi_dt,
                open=float(b["Open"].iloc[0]),
                high=float(b["High"].max()),
                low=float(b["Low"].min()),
                close=float(b["Close"].iloc[-1]),
            ))
    out.sort(key=lambda c: c.close_dt)
    return out


def _dir(seq: list[float], tol: float) -> int:
    """Net direction over a sequence: +1 rising, -1 falling, 0 mixed/flat.

    Counts step-by-step rises vs falls (with a relative tolerance so noise reads
    as flat) and returns the sign of the difference.
    """
    up = dn = 0
    for a, b in zip(seq, seq[1:]):
        if b > a * (1 + tol):
            up += 1
        elif b < a * (1 - tol):
            dn += 1
    if up > dn:
        return 1
    if dn > up:
        return -1
    return 0


def classify(candles: list[Candle], as_of: datetime,
             lookback: Optional[int] = None, tol: Optional[float] = None) -> Optional[str]:
    """Return a one-line SPY 2H structure read as of `as_of`, or None if thin."""
    lookback = _lookback() if lookback is None else lookback
    tol = _tol_pct() if tol is None else tol

    usable = [c for c in candles if c.close_dt <= as_of]
    if len(usable) < 2:
        return None
    window = usable[-lookback:]
    highs = [c.high for c in window]
    lows = [c.low for c in window]
    hi_dir = _dir(highs, tol)
    lo_dir = _dir(lows, tol)

    band_hi = max(highs)
    band_lo = min(lows)
    if hi_dir > 0 and lo_dir > 0:
        return f"SPY 2H: 📈 Uptrend · higher highs & higher lows (H {band_hi:.2f} / L {band_lo:.2f})"
    if hi_dir < 0 and lo_dir < 0:
        return f"SPY 2H: 📉 Downtrend · lower highs & lower lows (H {band_hi:.2f} / L {band_lo:.2f})"
    return f"SPY 2H: ↔ Range · same area (H {band_hi:.2f} / L {band_lo:.2f})"


# ──────────────────────────────────────────────────────────────────────────
def context_line(as_of: datetime, hours_back: int = 168) -> str:
    """Fetch SPY 5m, build 2H RTH candles, classify as of `as_of`.

    Returns "" on any failure/thin data so the caller can append it safely
    (the ping still sends without a context line).
    """
    try:
        from analytics.intraday_data import _fetch_alpaca_bars
        bars5m = _fetch_alpaca_bars("SPY", interval="5m", hours_back=hours_back)
        candles = build_2h_rth_candles(bars5m)
        line = classify(candles, as_of)
        return line or ""
    except Exception:
        logger.exception("SPY 2H context failed for as_of=%s", as_of)
        return ""
