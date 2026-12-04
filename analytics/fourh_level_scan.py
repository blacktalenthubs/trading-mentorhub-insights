"""Server-side 4H level break / reclaim / reject scanner.

A polling (every ~3 min) re-implementation of the `4h-candle-close.pine`
LEVEL SIGNALS, run server-side so the signals can be delivered WITHOUT binding
a TradingView alert per symbol. Built 2026-12-04 as a PARALLEL trial against the
TV-native binding (user: "lets also try the scanner approach and tomorrow we see
if its accurate") — it delivers on its OWN clearly-tagged Telegram stream
(founder only), independent of the /tv/webhook pipeline, so both streams fire
freely and can be compared bar-for-bar.

Trading model (Victor's words): trade the new RTH-bound 4H candle off the prior
(pre-RTH) candle. The levels are:
  - pre H  = high of the 4H candle BEFORE the RTH-bound candle (the ~3-8am ET
             pre-market 4H block)
  - pre L  = its low
  - RTH open = today's 09:30 ET regular-session open

Signals, judged on 10-minute closes (aggregated from 5m bars — Alpaca has no
native 10m):
  - LONG  "fourh_breakup": 10m close crosses ABOVE a level (covers a clean break
          AND a lost-and-reclaim), i.e. close > L and prior 10m close <= L.
  - SHORT "fourh_reject":  10m close back BELOW a level after tagging it, i.e.
          close < L and (prior 10m close >= L OR this 10m high >= L) — the
          "wick and lost" rejection plus an outright loss of the level.

Per-level-per-session dedup with a cooldown; a min-stop filter drops ticks where
the entry→stop distance is noise.

KNOWN LIMITS (the whole point of the trial — see the memory
`alert-delivery-topology-and-signals-only` / `muse-signal-engines-path`):
  - 10m is aggregated from 5m, and the poll cadence (~3 min) samples the last
    COMPLETED 10m bar — a fast wick-reject that reverses between polls can be
    missed; the pine evaluates the exact 10m close in realtime.
  - The pre-RTH candle + RTH open need pre-market data; server-side that is
    Alpaca IEX (thin pre-market), so the levels may be off vs the chart.

This module is deliberately PURE analytics (pandas + the shared data fetch) with
delivery INJECTED as a callback, so it imports nothing from the protected
alert/webhook pipeline and cannot perturb it.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional

import pandas as pd
import pytz

logger = logging.getLogger(__name__)

ET = pytz.timezone("America/New_York")
_UTC = pytz.utc
_FOURH_SECONDS = 4 * 60 * 60  # 14400 — the pine's 24h/UTC 4H grid step

# Module-level dedup state, reset when the session date rolls.
# { session_date(str) : { (symbol, level_name, direction) : last_fire_dt(ET naive) } }
_STATE: dict[str, dict[tuple[str, str, str], datetime]] = {}


@dataclass
class Levels:
    session_date: str
    pre_hi: float
    pre_lo: float
    pre_close: float
    rth_open: Optional[float]  # None before 09:30 ET / before the open bar exists
    pre_bucket_start: datetime  # ET naive — start of the pre-RTH 4H candle
    pre_bucket_end: datetime    # ET naive — its close


@dataclass
class Signal:
    symbol: str
    level_name: str   # "pre H" | "pre L" | "RTH open"
    direction: str    # "BUY" | "SHORT"
    rule: str         # "fourh_breakup" | "fourh_reject"
    level: float
    entry: float      # 10m close
    stop: float       # 10m low (BUY) / high (SHORT)
    bar_time: datetime  # ET naive — the completed 10m bar's start
    session_date: str = ""


# ──────────────────────────────────────────────────────────────────────────
# config
# ──────────────────────────────────────────────────────────────────────────
def _enabled() -> bool:
    return os.getenv("FOURH_SCAN_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")


def _symbols() -> list[str]:
    raw = os.getenv("FOURH_SCAN_SYMBOLS", "SPY,QQQ,SMH,NVDA,MU,SNDK")
    return [s.strip().upper() for s in raw.split(",") if s.strip()]


def _cooldown_min() -> float:
    try:
        return float(os.getenv("FOURH_SCAN_COOLDOWN_MIN", "30"))
    except ValueError:
        return 30.0


def _min_stop_pct() -> float:
    try:
        return float(os.getenv("FOURH_SCAN_MIN_STOP_PCT", "0.08"))
    except ValueError:
        return 0.08


# ──────────────────────────────────────────────────────────────────────────
# grid helpers — reproduce the pine's 24h/UTC 4H grid from a naive ET timestamp
# ──────────────────────────────────────────────────────────────────────────
def _utc_epoch(ts_et_naive: datetime) -> float:
    """Naive-ET timestamp -> UTC epoch seconds (DST-correct via pytz)."""
    return ET.localize(ts_et_naive).astimezone(_UTC).timestamp()


def _bucket4h_start_et(ts_et_naive: datetime) -> datetime:
    """Return the ET-naive start of the UTC 4H bucket that CONTAINS ts."""
    epoch = _utc_epoch(ts_et_naive)
    start_epoch = (int(epoch) // _FOURH_SECONDS) * _FOURH_SECONDS
    start_utc = datetime.fromtimestamp(start_epoch, tz=_UTC)
    return start_utc.astimezone(ET).replace(tzinfo=None)


# ──────────────────────────────────────────────────────────────────────────
# levels
# ──────────────────────────────────────────────────────────────────────────
def compute_levels(bars5m: pd.DataFrame, now_et: datetime) -> Optional[Levels]:
    """Derive pre-RTH candle H/L/C + today's RTH open from 5m bars (naive ET).

    Mirrors the pine: the RTH-bound 4H candle is the UTC-grid bucket that
    CONTAINS today's 09:30 ET; the pre-RTH candle is the bucket immediately
    before it. Returns None when the data can't support the read yet.
    """
    if bars5m is None or bars5m.empty:
        return None

    session_date = now_et.strftime("%Y-%m-%d")
    rth_open_dt = now_et.replace(hour=9, minute=30, second=0, microsecond=0)

    rth_bucket_start = _bucket4h_start_et(rth_open_dt)
    pre_bucket_start = rth_bucket_start - timedelta(seconds=_FOURH_SECONDS)
    pre_bucket_end = rth_bucket_start  # the pre candle closes where the RTH-bound one opens

    # The pre-RTH candle must be fully closed before its levels are tradeable.
    if now_et < pre_bucket_end:
        return None

    pre_mask = (bars5m.index >= pre_bucket_start) & (bars5m.index < pre_bucket_end)
    pre_bars = bars5m.loc[pre_mask]
    if pre_bars.empty:
        return None

    pre_hi = float(pre_bars["High"].max())
    pre_lo = float(pre_bars["Low"].min())
    pre_close = float(pre_bars["Close"].iloc[-1])

    # RTH open = open of the first 5m bar at/after 09:30 ET today.
    rth_open: Optional[float] = None
    rth_mask = bars5m.index >= rth_open_dt
    rth_bars = bars5m.loc[rth_mask]
    if not rth_bars.empty:
        rth_open = float(rth_bars["Open"].iloc[0])

    return Levels(
        session_date=session_date,
        pre_hi=pre_hi,
        pre_lo=pre_lo,
        pre_close=pre_close,
        rth_open=rth_open,
        pre_bucket_start=pre_bucket_start,
        pre_bucket_end=pre_bucket_end,
    )


def aggregate_10m(bars5m: pd.DataFrame, now_et: datetime) -> pd.DataFrame:
    """Aggregate 5m bars (naive ET) into COMPLETED 10m bars on the :00/:10/... grid.

    Drops any 10m bar still forming (start + 10m > now). 10-min boundaries align
    with the 09:30 open because 30 is a multiple of 10.
    """
    if bars5m is None or bars5m.empty:
        return pd.DataFrame()
    agg = bars5m.resample("10min", label="left", closed="left").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    ).dropna(subset=["Open", "High", "Low", "Close"])
    if agg.empty:
        return agg
    cutoff = now_et - timedelta(minutes=10)
    return agg.loc[agg.index <= cutoff]


# ──────────────────────────────────────────────────────────────────────────
# signals
# ──────────────────────────────────────────────────────────────────────────
def eval_level_signals(
    symbol: str,
    levels: Levels,
    bars10m: pd.DataFrame,
    *,
    now_et: datetime,
    cooldown_min: Optional[float] = None,
    min_stop_pct: Optional[float] = None,
    state: Optional[dict] = None,
) -> list[Signal]:
    """Evaluate the last COMPLETED 10m close against pre H / pre L / RTH open.

    Pure: pass `state` (a dict keyed (symbol, level_name, direction) -> last_fire
    datetime) to control dedup; omit it to use the module-global per-session
    store. Returns the signals that fired on THIS evaluation.
    """
    if bars10m is None or len(bars10m) < 2:
        return []

    cooldown_min = _cooldown_min() if cooldown_min is None else cooldown_min
    min_stop_pct = _min_stop_pct() if min_stop_pct is None else min_stop_pct
    if state is None:
        state = _STATE.setdefault(levels.session_date, {})

    last = bars10m.iloc[-1]
    prev = bars10m.iloc[-2]
    bar_time = bars10m.index[-1].to_pydatetime()
    c10 = float(last["Close"])
    h10 = float(last["High"])
    l10 = float(last["Low"])
    c10p = float(prev["Close"])

    candidates = [
        ("pre H", levels.pre_hi),
        ("pre L", levels.pre_lo),
        ("RTH open", levels.rth_open),
    ]

    out: list[Signal] = []
    for name, lvl in candidates:
        if lvl is None:
            continue
        lng = c10 > lvl and c10p <= lvl
        sht = c10 < lvl and (c10p >= lvl or h10 >= lvl)
        if not (lng or sht):
            continue
        direction = "BUY" if lng else "SHORT"
        rule = "fourh_breakup" if lng else "fourh_reject"
        entry = c10
        stop = l10 if lng else h10

        # min-stop filter — drop noise ticks hugging the level
        if entry == 0.0 or abs(entry - stop) / entry * 100.0 < min_stop_pct:
            continue

        key = (symbol, name, direction)
        last_fire = state.get(key)
        if last_fire is not None:
            # one fire per 10m bar, plus a cooldown across bars
            if bar_time <= last_fire:
                continue
            if (bar_time - last_fire) < timedelta(minutes=cooldown_min):
                continue

        state[key] = bar_time
        out.append(Signal(
            symbol=symbol, level_name=name, direction=direction, rule=rule,
            level=float(lvl), entry=entry, stop=stop, bar_time=bar_time,
            session_date=levels.session_date,
        ))
    return out


# ──────────────────────────────────────────────────────────────────────────
# message + runner
# ──────────────────────────────────────────────────────────────────────────
def format_signal(sig: Signal) -> str:
    stop_pct = abs(sig.entry - sig.stop) / sig.entry * 100.0 if sig.entry else 0.0
    verb = "Break / reclaim over" if sig.direction == "BUY" else "Reject at"
    return (
        f"🧪 <b>SCANNER · {sig.symbol} {sig.direction}</b>\n"
        f"{verb} {sig.level_name} {sig.level:.2f}\n"
        f"10m close {sig.entry:.2f} · stop {sig.stop:.2f} ({stop_pct:.2f}%)\n"
        f"{sig.bar_time.strftime('%H:%M')} ET · {sig.session_date}".rstrip(" ·")
    )


def _in_session_window(now_et: datetime) -> bool:
    """Run only pre-market-through-close on weekdays (08:00–16:05 ET, Mon–Fri)."""
    if now_et.weekday() >= 5:  # 5=Sat, 6=Sun
        return False
    mins = now_et.hour * 60 + now_et.minute
    return (8 * 60) <= mins <= (16 * 60 + 5)


def run(send_fn: Optional[Callable[[str, str], None]] = None, now_et: Optional[datetime] = None) -> int:
    """Poll each configured symbol, evaluate 10m level signals, deliver new ones.

    `send_fn(body, label)` delivers one signal (founder-only Telegram, injected
    by the caller). Returns the number of signals delivered this run.
    """
    if not _enabled():
        return 0
    now_et = now_et or datetime.now(ET).replace(tzinfo=None)
    if not _in_session_window(now_et):
        return 0

    # prune stale session-date buckets
    today = now_et.strftime("%Y-%m-%d")
    for sd in list(_STATE.keys()):
        if sd != today:
            _STATE.pop(sd, None)

    from analytics.intraday_data import _fetch_alpaca_bars

    sent = 0
    for symbol in _symbols():
        try:
            # 20h lookback so the pre-RTH (pre-market) 4H candle is always in range,
            # even late in the RTH session (fetch_intraday's default 8h isn't enough).
            bars5m = _fetch_alpaca_bars(symbol, interval="5m", hours_back=20)
            if bars5m is None or bars5m.empty or len(bars5m) < 12:
                logger.info("FOURH SCAN %s: no/thin bars (%s)", symbol, 0 if bars5m is None else len(bars5m))
                continue
            levels = compute_levels(bars5m, now_et)
            if levels is None:
                continue
            bars10m = aggregate_10m(bars5m, now_et)
            signals = eval_level_signals(symbol, levels, bars10m, now_et=now_et)
            for sig in signals:
                body = format_signal(sig)
                label = f"fourh_scan {sig.symbol} {sig.rule}"
                logger.info(
                    "FOURH SCAN FIRE: %s %s %s @ %s %.2f (close %.2f stop %.2f)",
                    sig.symbol, sig.direction, sig.level_name, sig.rule, sig.level, sig.entry, sig.stop,
                )
                if send_fn is not None:
                    try:
                        send_fn(body, label)
                    except Exception:
                        logger.exception("FOURH SCAN %s: delivery failed", symbol)
                sent += 1
        except Exception:
            logger.exception("FOURH SCAN %s: scan failed", symbol)
    return sent
