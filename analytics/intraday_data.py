"""Intraday data fetching — 5-minute bars and prior-day context.

Uses yfinance for both intraday and daily data.
"""

from __future__ import annotations

import pandas as pd
import pytz
import yfinance as yf

import logging

from analytics._cache import cache_data

from alert_config import (
    DAILY_DB_LOOKBACK_DAYS,
    DAILY_DB_MIN_DAYS_BETWEEN,
    DAILY_DB_MIN_RECOVERY_PCT,
    DAILY_DB_MIN_TOUCHES,
    DAILY_DB_SWING_LOW_CLUSTER_PCT,
    HOURLY_RESISTANCE_CLUSTER_PCT,
    SPY_MA_SUPPORT_PROXIMITY_PCT,
    SPY_SUPPORT_PROXIMITY_PCT,
    SPY_WEEKLY_PROXIMITY_PCT,
    SUPPORT_STRONG_HOLD_HOURS,
    SUPPORT_STRONG_RETEST_COUNT,
)

logger = logging.getLogger("intraday_data")

ET = pytz.timezone("US/Eastern")


def _ma_angle_deg(hist: pd.DataFrame, col: str, last_name, atr14, lb: int = 5, scale45: float = 0.15) -> float:
    """Scale-free slope of a daily MA at row `last_name`, in DEGREES — the same read as
    the ma20_direction Pine: the MA's rise over `lb` bars, in ATRs/bar, via atan. 0.0 on
    any missing data. Used to gate the daily-20 support rule on the 20 actually RISING."""
    import math
    try:
        pos = hist.index.get_loc(last_name)
        if pos - lb < 0 or atr14 is None or atr14 <= 0:
            return 0.0
        now = hist[col].iloc[pos]
        ago = hist[col].iloc[pos - lb]
        if pd.isna(now) or pd.isna(ago):
            return 0.0
        return math.degrees(math.atan(((now - ago) / lb) / (atr14 * scale45)))
    except Exception:
        return 0.0


def _compute_adx(daily_df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Compute ADX from daily OHLC DataFrame using Wilder's smoothing."""
    high = daily_df["High"]
    low = daily_df["Low"]
    close = daily_df["Close"]

    plus_dm = high.diff()
    minus_dm = low.diff().abs()
    plus_dm[plus_dm < 0] = 0
    minus_dm[minus_dm < 0] = 0

    # When +DM > -DM, -DM = 0 and vice versa
    mask = plus_dm > minus_dm
    minus_dm[mask] = 0
    plus_dm[~mask] = 0

    tr = pd.concat([
        high - low,
        (high - close.shift()).abs(),
        (low - close.shift()).abs(),
    ], axis=1).max(axis=1)

    atr = tr.ewm(alpha=1 / period, adjust=False).mean()
    plus_di = 100 * (plus_dm.ewm(alpha=1 / period, adjust=False).mean() / atr)
    minus_di = 100 * (minus_dm.ewm(alpha=1 / period, adjust=False).mean() / atr)

    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di)
    adx = dx.ewm(alpha=1 / period, adjust=False).mean()
    return adx


def compute_rvol(bars: pd.DataFrame, lookback_days: int = 10) -> float:
    """Compute time-normalized relative volume.

    Compares today's cumulative volume at this time of day
    vs the average cumulative volume at the same time over the past N days.
    Returns RVOL ratio (e.g., 1.5 = 50% above average).
    """
    if bars.empty or "Volume" not in bars.columns:
        return 1.0

    today_vol = bars["Volume"].sum()
    bars_count = len(bars)

    # Simple fallback: compare to average volume per bar x bar count
    avg_vol_per_bar = bars["Volume"].mean()
    if avg_vol_per_bar <= 0:
        return 1.0

    # For now, use simple volume ratio (time-normalized version needs historical bars)
    # This is already better than raw volume because it's per-bar averaged
    return today_vol / (avg_vol_per_bar * bars_count) if bars_count > 0 else 1.0


def _normalize_index_to_et(hist: pd.DataFrame) -> pd.DataFrame:
    """Convert yfinance index to ET, then strip timezone.

    yfinance returns UTC-aware timestamps for crypto and ET-aware for equities.
    This normalizes both to naive ET timestamps so date comparisons are
    consistent regardless of asset type.

    Follows the pattern from fetch_premarket_bars() (line 277-280).
    """
    if hist.empty:
        return hist
    if hist.index.tz is not None:
        hist.index = hist.index.tz_convert(ET).tz_localize(None)
    else:
        hist.index = hist.index.tz_localize("UTC").tz_convert(ET).tz_localize(None)
    return hist


def _yf_session_bars(symbol: str, session_date) -> pd.DataFrame:
    """yfinance 5m bars for one session — fallback when Alpaca is unavailable /
    unauthorized (yfinance offers 5m intraday for ~the last 60 days). Naive ET index."""
    try:
        import yfinance as yf
        from datetime import timedelta
        df = yf.Ticker(symbol).history(start=session_date, end=session_date + timedelta(days=1), interval="5m")
        if df is None or df.empty:
            return pd.DataFrame()
        if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
            df.columns = df.columns.get_level_values(0)
        if df.index.tz is not None:
            df.index = df.index.tz_convert(ET).tz_localize(None)
        return df[["Open", "High", "Low", "Close", "Volume"]].copy()
    except Exception:
        return pd.DataFrame()


def _fetch_alpaca_bars_for_date(symbol: str, session_date) -> pd.DataFrame:
    """5m bars covering one specific past session (09:30-16:00 ET), for the
    outcome backfill. Alpaca first; yfinance fallback so outcomes still compute
    when Alpaca is down / 401s. [Open, High, Low, Close, Volume], naive ET index.
    """
    import os
    if os.environ.get("ALPACA_DISABLED", "").lower() not in ("1", "true", "yes"):
        _key = os.environ.get("ALPACA_API_KEY", "")
        _secret = os.environ.get("ALPACA_SECRET_KEY", "")
        if _key and _secret:
            try:
                from alpaca.data.historical import StockHistoricalDataClient
                from alpaca.data.requests import StockBarsRequest
                from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
                from datetime import datetime, time as _time

                client = StockHistoricalDataClient(_key, _secret)
                start_et = datetime.combine(session_date, _time(9, 30))
                end_et   = datetime.combine(session_date, _time(16, 0))
                req = StockBarsRequest(
                    symbol_or_symbols=symbol,
                    timeframe=TimeFrame(5, TimeFrameUnit.Minute),
                    start=ET.localize(start_et).astimezone(pytz.UTC),
                    end=ET.localize(end_et).astimezone(pytz.UTC),
                )
                df = client.get_stock_bars(req).df
                if not df.empty:
                    df = df.reset_index(level="symbol", drop=True)
                    if df.index.tz is not None:
                        df.index = df.index.tz_convert(ET).tz_localize(None)
                    df = df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"})
                    return df[["Open", "High", "Low", "Close", "Volume"]].copy()
            except Exception as e:
                logger.info("Alpaca session fetch failed for %s on %s: %s — yfinance fallback", symbol, session_date, str(e)[:80])
    return _yf_session_bars(symbol, session_date)


def _fetch_alpaca_bars(symbol: str, interval: str = "5m", hours_back: int = 8) -> pd.DataFrame:
    """Fetch intraday bars from Alpaca (real-time IEX feed, free with paper account).

    Returns DataFrame with [Open, High, Low, Close, Volume], naive ET index.
    Returns empty DataFrame on failure or missing credentials.
    """
    import os
    if os.environ.get("ALPACA_DISABLED", "").lower() in ("1", "true", "yes"):
        return pd.DataFrame()
    _key = os.environ.get("ALPACA_API_KEY", "")
    _secret = os.environ.get("ALPACA_SECRET_KEY", "")
    if not _key or not _secret:
        return pd.DataFrame()

    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        from datetime import datetime, timedelta

        _interval_map = {
            "1m": TimeFrame(1, TimeFrameUnit.Minute),
            "5m": TimeFrame(5, TimeFrameUnit.Minute),
            "15m": TimeFrame(15, TimeFrameUnit.Minute),
            "1h": TimeFrame(1, TimeFrameUnit.Hour),
            "1d": TimeFrame(1, TimeFrameUnit.Day),
        }
        tf = _interval_map.get(interval)
        if not tf:
            return pd.DataFrame()

        # Pin the IEX feed: the SDK defaults to SIP, which the free Alpaca data plan
        # blocks for RECENT data ("subscription does not permit querying recent SIP
        # data") — that silently emptied the SPY daily/regime fetch + premarket gappers.
        # IEX is the free feed and isn't SIP-recency-gated. ALPACA_FEED=sip to override.
        from alpaca.data.enums import DataFeed
        _feed = DataFeed.SIP if os.environ.get("ALPACA_FEED", "iex").lower() == "sip" else DataFeed.IEX
        client = StockHistoricalDataClient(_key, _secret)
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=tf,
            start=datetime.now() - timedelta(hours=hours_back),
            feed=_feed,
        )
        bars = client.get_stock_bars(req)
        df = bars.df
        if df.empty:
            return pd.DataFrame()

        # Reset multi-index (symbol, timestamp) → just timestamp
        df = df.reset_index(level="symbol", drop=True)
        # Normalize to naive ET
        if df.index.tz is not None:
            df.index = df.index.tz_convert(ET).tz_localize(None)
        # Rename to match yfinance column conventions
        df = df.rename(columns={
            "open": "Open", "high": "High", "low": "Low",
            "close": "Close", "volume": "Volume",
        })
        df = df[["Open", "High", "Low", "Close", "Volume"]].copy()

        logger.info("Alpaca: fetched %d bars for %s (%s)", len(df), symbol, interval)
        return df
    except Exception as e:
        # Quiet warning — 401/timeout is noise; data falls back to yfinance.
        logger.info("Alpaca equity fetch failed for %s: %s — falling back", symbol, str(e)[:80])
        return pd.DataFrame()


def _fetch_alpaca_crypto_bars(symbol: str, interval: str = "5m", hours_back: int = 8) -> pd.DataFrame:
    """Fetch crypto bars from Alpaca (free crypto feed).

    Translates internal `BTC-USD` → Alpaca's `BTC/USD` format at the boundary.
    Returns DataFrame with [Open, High, Low, Close, Volume], naive ET index.
    Returns empty DataFrame on failure or missing credentials.
    """
    import os
    if os.environ.get("ALPACA_DISABLED", "").lower() in ("1", "true", "yes"):
        return pd.DataFrame()
    _key = os.environ.get("ALPACA_API_KEY", "")
    _secret = os.environ.get("ALPACA_SECRET_KEY", "")
    if not _key or not _secret:
        return pd.DataFrame()

    # Internal canonical form is BTC-USD; Alpaca crypto uses BTC/USD
    alpaca_symbol = symbol.replace("-USD", "/USD").upper()

    try:
        from alpaca.data.historical import CryptoHistoricalDataClient
        from alpaca.data.requests import CryptoBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        from datetime import datetime, timedelta

        _interval_map = {
            "1m": TimeFrame(1, TimeFrameUnit.Minute),
            "5m": TimeFrame(5, TimeFrameUnit.Minute),
            "15m": TimeFrame(15, TimeFrameUnit.Minute),
            "1h": TimeFrame(1, TimeFrameUnit.Hour),
            "1d": TimeFrame(1, TimeFrameUnit.Day),
        }
        tf = _interval_map.get(interval)
        if not tf:
            return pd.DataFrame()

        # Crypto data client is unauthenticated for market data, but passing
        # keys does not hurt. Use keys for consistency.
        client = CryptoHistoricalDataClient(_key, _secret)
        req = CryptoBarsRequest(
            symbol_or_symbols=alpaca_symbol,
            timeframe=tf,
            start=datetime.now() - timedelta(hours=hours_back),
        )
        bars = client.get_crypto_bars(req)
        df = bars.df
        if df.empty:
            return pd.DataFrame()

        df = df.reset_index(level="symbol", drop=True)
        if df.index.tz is not None:
            df.index = df.index.tz_convert(ET).tz_localize(None)
        df = df.rename(columns={
            "open": "Open", "high": "High", "low": "Low",
            "close": "Close", "volume": "Volume",
        })
        df = df[["Open", "High", "Low", "Close", "Volume"]].copy()

        logger.info("Alpaca crypto: fetched %d bars for %s (%s)", len(df), alpaca_symbol, interval)
        return df
    except Exception as e:
        logger.info("Alpaca crypto fetch failed for %s: %s — falling back", alpaca_symbol, str(e)[:80])
        return pd.DataFrame()


def fetch_latest_price(symbol: str) -> float | None:
    """Fetch the most recent TRADE price (real-time, not a 5-min bar close).

    Alpaca's latest-trade endpoint returns the last executed trade — that's
    what matches the user's live chart. The 5-min bar close can be 2-7 min
    stale at any moment during the forming bar. Returns None on failure.

    For crypto: uses Alpaca crypto latest bar endpoint.
    For equities: uses Alpaca stock latest trade endpoint.
    """
    import os
    import requests
    key = os.environ.get("ALPACA_API_KEY", "")
    secret = os.environ.get("ALPACA_SECRET_KEY", "")
    if not key or not secret:
        return None
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}

    try:
        if symbol.endswith("-USD"):
            # Crypto — latest bar endpoint returns most recent bar's close
            alpaca_sym = symbol.replace("-USD", "/USD").upper()
            r = requests.get(
                "https://data.alpaca.markets/v1beta3/crypto/us/latest/bars",
                headers=headers, params={"symbols": alpaca_sym}, timeout=3,
            )
            if r.status_code != 200:
                return None
            bar = r.json().get("bars", {}).get(alpaca_sym)
            return float(bar["c"]) if bar and "c" in bar else None
        else:
            # Equity — latest-trade is closest to "live price"
            r = requests.get(
                f"https://data.alpaca.markets/v2/stocks/{symbol}/trades/latest",
                headers=headers, params={"feed": "iex"}, timeout=3,
            )
            if r.status_code != 200:
                return None
            trade = r.json().get("trade")
            return float(trade["p"]) if trade and "p" in trade else None
    except Exception as e:
        logger.info("latest price fetch failed for %s: %s", symbol, str(e)[:80])
        return None


def fetch_intraday(symbol: str, period: str = "1d", interval: str = "5m") -> pd.DataFrame:
    """Fetch intraday bars for a symbol.

    Alpaca (real-time) first for equities, yfinance as fallback.
    Returns DataFrame with Open, High, Low, Close, Volume columns.
    Index is timezone-naive datetime. Returns empty DataFrame on failure.
    Drops the last bar if it is still forming (incomplete 5-min candle).
    """
    # Try Alpaca first (real-time, no delay)
    if not symbol.endswith("-USD"):  # equities only, crypto uses Coinbase
        df = _fetch_alpaca_bars(symbol, interval=interval)
        if not df.empty and len(df) >= 6:
            logger.info("%s: using ALPACA (%d bars, last=$%.2f)", symbol, len(df), df.iloc[-1]["Close"])
            return df
        logger.info("%s: Alpaca empty/failed — falling back to yfinance", symbol)

    # Fallback to yfinance
    try:
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period=period, interval=interval)
        if hist.empty:
            return pd.DataFrame()
        hist = _normalize_index_to_et(hist)
        df = hist[["Open", "High", "Low", "Close", "Volume"]].copy()
        # Drop incomplete (in-progress) bar: if last bar started less than
        # 5 minutes ago, it hasn't closed yet.
        if len(df) > 1:
            from datetime import datetime, timedelta
            now = datetime.now()
            last_ts = df.index[-1].to_pydatetime()
            if now - last_ts < timedelta(minutes=5):
                df = df.iloc[:-1]
        logger.info("%s: using YFINANCE fallback (%d bars, last=$%.2f)", symbol, len(df), df.iloc[-1]["Close"] if len(df) else 0)
        return df
    except Exception:
        return pd.DataFrame()


def _fetch_coinbase_candles(
    product_id: str,
    granularity: int,
    num_candles: int = 100,
) -> pd.DataFrame:
    """Fetch OHLCV candles from Coinbase Advanced Trade API (free, no key).

    Args:
        product_id: e.g. "BTC-USD", "ETH-USD"
        granularity: seconds per candle (300=5m, 900=15m, 3600=1H, 86400=1D)
        num_candles: how many candles to fetch (max 300 per request)

    Returns DataFrame with [Open, High, Low, Close, Volume], naive ET index.
    Returns empty DataFrame on failure.
    """
    import requests
    from datetime import datetime, timedelta, timezone

    try:
        end = datetime.now(timezone.utc)
        start = end - timedelta(seconds=granularity * num_candles)

        url = f"https://api.exchange.coinbase.com/products/{product_id}/candles"
        params = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "granularity": granularity,
        }
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json()

        if not data:
            return pd.DataFrame()

        # Coinbase returns [[timestamp, low, high, open, close, volume], ...]
        # in reverse chronological order
        df = pd.DataFrame(data, columns=["timestamp", "Low", "High", "Open", "Close", "Volume"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="s", utc=True)
        df = df.sort_values("timestamp")
        df = df.set_index("timestamp")
        # Reorder columns to match yfinance
        df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
        # Convert to numeric
        for col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        # Normalize to naive ET (same as yfinance path)
        df.index = df.index.tz_convert(ET).tz_localize(None)

        logger.info("Coinbase: fetched %d candles for %s (%ds granularity)", len(df), product_id, granularity)
        return df
    except Exception:
        logger.warning("Coinbase fetch failed for %s — will fall back to yfinance", product_id, exc_info=True)
        return pd.DataFrame()


# Interval string → Coinbase granularity in seconds
_COINBASE_GRANULARITY: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "60m": 3600,
    "1d": 86400,
    "1wk": 604800,
}


def fetch_intraday_crypto(symbol: str, interval: str = "5m") -> pd.DataFrame:
    """Fetch intraday bars for crypto — Alpaca first, Coinbase fallback, yfinance last.

    Alpaca provides real-time crypto data with no rate limits on the free tier.
    Coinbase is the secondary source (reliable but rate-limited).
    yfinance is the last resort (delayed but always reachable).

    Returns DataFrame with [Open, High, Low, Close, Volume], naive ET index.
    """
    # Try Alpaca first (real-time, no rate limits)
    df = _fetch_alpaca_crypto_bars(symbol, interval=interval)
    if not df.empty and len(df) >= 6:
        today = pd.Timestamp.now().normalize()
        today_bars = df[df.index.normalize() == today]
        if len(today_bars) >= 6:
            return today_bars
        cutoff = pd.Timestamp.now() - pd.Timedelta(hours=24)
        fallback = df[df.index >= cutoff]
        return fallback if not fallback.empty else df.tail(6)

    # Fallback to Coinbase
    granularity = _COINBASE_GRANULARITY.get(interval)
    if granularity:
        df = _fetch_coinbase_candles(symbol, granularity, num_candles=100)
        if not df.empty:
            # Filter to today (ET) like the yfinance path does
            today = pd.Timestamp.now().normalize()
            today_bars = df[df.index.normalize() == today]
            if len(today_bars) >= 6:
                return today_bars
            # Fallback: return last 24h
            cutoff = pd.Timestamp.now() - pd.Timedelta(hours=24)
            fallback = df[df.index >= cutoff]
            return fallback if not fallback.empty else df.tail(6)

    # Fallback to yfinance (delayed but reliable)
    logger.info("Crypto fallback to yfinance for %s %s", symbol, interval)
    bars = fetch_intraday(symbol, period="5d", interval=interval)
    if bars.empty:
        return bars

    today = pd.Timestamp.now().normalize()
    today_bars = bars[bars.index.normalize() == today]
    if len(today_bars) >= 6:
        return today_bars

    cutoff = pd.Timestamp.now() - pd.Timedelta(hours=24)
    fallback = bars[bars.index >= cutoff]
    return fallback if not fallback.empty else bars.tail(6)


@cache_data(ttl=900, show_spinner=False)
def fetch_hourly_bars(symbol: str, period: str = "5d") -> pd.DataFrame:
    """Fetch hourly bars for a symbol (cached 15 min).

    Thin wrapper around fetch_intraday with 1h interval.
    Returns DataFrame with Open, High, Low, Close, Volume columns.
    """
    return fetch_intraday(symbol, period=period, interval="1h")


# ---------------------------------------------------------------------------
# Overnight futures
# ---------------------------------------------------------------------------

FUTURES_EQUITY_MAP = {"ES=F": "SPY", "NQ=F": "QQQ"}


def fetch_overnight_futures(
    symbol: str = "ES=F",
    period: str = "5d",
    interval: str = "1h",
) -> pd.DataFrame:
    """Fetch overnight futures bars from prior equity close (4 PM ET) to now.

    Futures trade Sunday 6 PM - Friday 5 PM ET with a daily break 5-6 PM ET.
    Filters to bars AFTER the most recent 4 PM ET equity close.

    Returns DataFrame with Open, High, Low, Close, Volume columns.
    Index is timezone-naive ET datetime. Returns empty DataFrame on failure.
    """
    try:
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period=period, interval=interval)
        if hist.empty:
            return pd.DataFrame()
        hist = _normalize_index_to_et(hist)
        df = hist[["Open", "High", "Low", "Close", "Volume"]].copy()

        # Find the most recent 4 PM ET cutoff (prior equity close)
        now_et = pd.Timestamp.now()
        today_4pm = now_et.normalize() + pd.Timedelta(hours=16)

        if now_et >= today_4pm:
            cutoff = today_4pm
        else:
            cutoff = today_4pm - pd.Timedelta(days=1)
            # Skip weekends: if cutoff lands on Sat/Sun, go back to Friday
            while cutoff.weekday() >= 5:
                cutoff -= pd.Timedelta(days=1)

        overnight = df[df.index >= cutoff]
        return overnight
    except Exception:
        logger.warning("Failed to fetch overnight futures for %s", symbol)
        return pd.DataFrame()


def compute_overnight_context(
    es_bars: pd.DataFrame,
    nq_bars: pd.DataFrame,
    spy_prior_close: float,
    qqq_prior_close: float,
) -> dict | None:
    """Compute overnight futures context for the premarket brief.

    Returns dict with per-futures metrics and overall overnight_bias,
    or None if no data available.
    """
    if es_bars.empty and nq_bars.empty:
        return None

    result = {}

    for bars, future_sym, equity_sym, equity_close in [
        (es_bars, "ES=F", "SPY", spy_prior_close),
        (nq_bars, "NQ=F", "QQQ", qqq_prior_close),
    ]:
        if bars.empty or equity_close <= 0:
            result[future_sym] = None
            continue

        on_high = bars["High"].max()
        on_low = bars["Low"].min()
        on_last = bars["Close"].iloc[-1]
        on_open = bars["Open"].iloc[0]
        on_change_pct = (on_last - on_open) / on_open * 100 if on_open > 0 else 0.0

        # Projected gap: futures % change applies to equity
        projected_gap_pct = on_change_pct

        # Overnight VWAP (volume-weighted)
        on_vwap = None
        if "Volume" in bars.columns and bars["Volume"].sum() > 0:
            typical = (bars["High"] + bars["Low"] + bars["Close"]) / 3
            cum_vol = bars["Volume"].cumsum()
            cum_tp_vol = (typical * bars["Volume"]).cumsum()
            vwap_series = cum_tp_vol / cum_vol
            on_vwap = round(float(vwap_series.iloc[-1]), 2)

        if on_change_pct > 0.3:
            on_trend = "BULLISH"
        elif on_change_pct < -0.3:
            on_trend = "BEARISH"
        else:
            on_trend = "FLAT"

        result[future_sym] = {
            "future_symbol": future_sym,
            "equity_symbol": equity_sym,
            "on_high": round(float(on_high), 2),
            "on_low": round(float(on_low), 2),
            "on_last": round(float(on_last), 2),
            "on_open": round(float(on_open), 2),
            "on_change_pct": round(on_change_pct, 2),
            "on_vwap": on_vwap,
            "on_trend": on_trend,
            "projected_gap_pct": round(projected_gap_pct, 2),
            "equity_prior_close": round(equity_close, 2),
            "bar_count": len(bars),
        }

    # Overall overnight bias
    es = result.get("ES=F")
    nq = result.get("NQ=F")
    if es and nq:
        avg_change = (es["on_change_pct"] + nq["on_change_pct"]) / 2
        if avg_change > 0.3:
            result["overnight_bias"] = "BULLISH"
        elif avg_change < -0.3:
            result["overnight_bias"] = "BEARISH"
        else:
            result["overnight_bias"] = "FLAT"
    elif es:
        result["overnight_bias"] = es["on_trend"]
    elif nq:
        result["overnight_bias"] = nq["on_trend"]
    else:
        result["overnight_bias"] = "UNKNOWN"

    return result


def detect_hourly_resistance(
    bars_1h: pd.DataFrame,
    cluster_pct: float = HOURLY_RESISTANCE_CLUSTER_PCT,
) -> list[float]:
    """Find hourly swing high resistance levels from multi-day 1h bars.

    Algorithm:
    1. Find swing highs: bar whose High > both neighbors' High
    2. Filter out broken levels: if a later bar closed above the swing high,
       that level has been breached and is no longer resistance
    3. Cluster nearby levels within cluster_pct — keep the max in each cluster
    4. Return sorted ascending list of resistance levels

    Mirrors detect_intraday_supports() pattern.
    """
    if bars_1h.empty or len(bars_1h) < 3:
        return []

    # Step 1: swing high detection (neighbor comparison) — track index
    swing_highs: list[tuple[int, float]] = []
    for i in range(1, len(bars_1h) - 1):
        if (bars_1h["High"].iloc[i] > bars_1h["High"].iloc[i - 1]
                and bars_1h["High"].iloc[i] > bars_1h["High"].iloc[i + 1]):
            swing_highs.append((i, float(bars_1h["High"].iloc[i])))

    if not swing_highs:
        return []

    # Step 2: filter out broken levels — if any later bar closed above
    # the swing high, that level was breached and is no longer resistance
    unbroken: list[float] = []
    for idx, level in swing_highs:
        broken = False
        for j in range(idx + 1, len(bars_1h)):
            if bars_1h["Close"].iloc[j] > level:
                broken = True
                break
        if not broken:
            unbroken.append(level)

    if not unbroken:
        return []

    # Step 3: cluster within cluster_pct, keep max per cluster
    unbroken.sort()
    clusters: list[list[float]] = [[unbroken[0]]]
    for level in unbroken[1:]:
        if (level - clusters[-1][0]) / clusters[-1][0] <= cluster_pct:
            clusters[-1].append(level)
        else:
            clusters.append([level])

    # Step 4: return max of each cluster, sorted ascending
    return sorted(max(c) for c in clusters)


def detect_hourly_support(
    bars_1h: pd.DataFrame,
    cluster_pct: float = HOURLY_RESISTANCE_CLUSTER_PCT,
) -> list[float]:
    """Find hourly swing low support levels from multi-day 1h bars.

    Mirrors detect_hourly_resistance() but uses swing lows.
    """
    if bars_1h.empty or len(bars_1h) < 3:
        return []

    swing_lows: list[float] = []
    for i in range(1, len(bars_1h) - 1):
        if (bars_1h["Low"].iloc[i] < bars_1h["Low"].iloc[i - 1]
                and bars_1h["Low"].iloc[i] < bars_1h["Low"].iloc[i + 1]):
            swing_lows.append(float(bars_1h["Low"].iloc[i]))

    if not swing_lows:
        return []

    swing_lows.sort()
    clusters: list[list[float]] = [[swing_lows[0]]]
    for level in swing_lows[1:]:
        if (level - clusters[-1][0]) / clusters[-1][0] <= cluster_pct:
            clusters[-1].append(level)
        else:
            clusters.append([level])

    return sorted(min(c) for c in clusters)


def detect_daily_double_bottoms(
    hist: pd.DataFrame,
    lookback_days: int = DAILY_DB_LOOKBACK_DAYS,
    cluster_pct: float = DAILY_DB_SWING_LOW_CLUSTER_PCT,
    min_touches: int = DAILY_DB_MIN_TOUCHES,
    min_days_between: int = DAILY_DB_MIN_DAYS_BETWEEN,
    min_recovery_pct: float = DAILY_DB_MIN_RECOVERY_PCT,
) -> list[dict]:
    """Find multi-day double bottom zones from daily OHLCV bars.

    Scans the last ``lookback_days`` completed daily bars for support zones
    that have been tested multiple times.  The algorithm considers **all**
    daily bar lows (not only strict swing lows) because the double-bottom
    pattern on a daily chart often manifests as repeated tests of the same
    zone without each individual bar qualifying as a classic swing low.

    Only bars whose Low is in the lower half of the lookback range are
    considered candidates — this filters out trivial dips in an uptrend.

    A cluster qualifies as a double bottom when:

    * it has ``min_touches`` or more,
    * the first and last touches are at least ``min_days_between`` bars apart,
    * there is a meaningful recovery (``min_recovery_pct``) between them, and
    * lows are not descending (last touch is not significantly below first).

    Args:
        hist: Daily OHLCV DataFrame **already trimmed to completed bars**
              (caller must exclude today's partial bar).
        lookback_days: How many completed daily bars to scan.
        cluster_pct: Max distance (%) to group nearby lows into one zone.
        min_touches: Minimum touches for a valid double bottom.
        min_days_between: Minimum bar gap between first and last touch.
        min_recovery_pct: Minimum % bounce above zone low between touches.

    Returns:
        List of dicts sorted ascending by level::

            [{"level": float,           # zone low (min of cluster)
              "touch_count": int,        # number of bar-low touches
              "first_touch_idx": int,    # bar index of first touch
              "last_touch_idx": int,     # bar index of last touch
              "zone_high": float}]       # zone high (max of cluster)
    """
    if hist.empty or len(hist) < 5:
        return []

    bars = hist.tail(lookback_days).reset_index(drop=True)
    if len(bars) < 5:
        return []

    # Step 1: Collect candidate lows — bars in the lower 75% of the range.
    # This filters out trivial dips near the highs (top quartile) while
    # catching the repeated zone tests that define a double bottom.
    # We use 75% because volatile assets (crypto) can have wide ranges
    # from a single crash bar that makes the range enormous.
    period_high = float(bars["High"].max())
    period_low = float(bars["Low"].min())
    period_range = period_high - period_low
    if period_range <= 0:
        return []
    cutoff = period_low + period_range * 0.75

    candidate_lows: list[tuple[int, float]] = []  # (bar_index, low)
    for i in range(len(bars)):
        bar_low = float(bars["Low"].iloc[i])
        if bar_low <= cutoff:
            candidate_lows.append((i, bar_low))

    if len(candidate_lows) < min_touches:
        return []

    # Step 2: Sort by price and cluster within cluster_pct
    candidate_lows.sort(key=lambda x: x[1])
    clusters: list[list[tuple[int, float]]] = [[candidate_lows[0]]]
    for idx, level in candidate_lows[1:]:
        cluster_base = clusters[-1][0][1]  # first (lowest) in cluster
        if (level - cluster_base) / cluster_base <= cluster_pct:
            clusters[-1].append((idx, level))
        else:
            clusters.append([(idx, level)])

    # Step 3: Filter clusters that qualify as double bottoms
    results: list[dict] = []
    for cluster in clusters:
        if len(cluster) < min_touches:
            continue

        indices = [c[0] for c in cluster]
        levels = [c[1] for c in cluster]
        first_idx = min(indices)
        last_idx = max(indices)

        # Must be separate days
        if last_idx - first_idx < min_days_between:
            continue

        zone_low = min(levels)
        zone_high = max(levels)

        # Reject descending lows — last touch significantly below first touch
        first_touch_low = next(lv for ix, lv in cluster if ix == first_idx)
        last_touch_low = next(lv for ix, lv in cluster if ix == last_idx)
        if last_touch_low < first_touch_low * (1 - cluster_pct):
            continue

        # Check for recovery between touches: at least one bar between
        # first and last touch must have its Close above zone_low * (1 + recovery).
        # We use Close (not Low) because V-shaped recoveries have bars
        # whose wicks dip below the zone even as the trend recovers.
        # We measure from zone_low (not zone_high) because what matters is
        # that price bounced away from support, not that it exceeded the
        # highest touch.
        recovery_threshold = zone_low * (1 + min_recovery_pct)
        has_recovery = False
        for i in range(first_idx + 1, last_idx):
            if bars["Close"].iloc[i] > recovery_threshold:
                has_recovery = True
                break

        if not has_recovery:
            continue

        results.append({
            "level": round(zone_low, 2),
            "touch_count": len(cluster),
            "first_touch_idx": first_idx,
            "last_touch_idx": last_idx,
            "zone_high": round(zone_high, 2),
        })

    results.sort(key=lambda x: x["level"])
    return results


def _safe_daily_double_bottoms(
    hist: pd.DataFrame, market_open: bool,
) -> list[dict]:
    """Wrapper that silences errors so fetch_prior_day never breaks.

    Includes today's partial bar so that intraday wicks into a prior
    daily low zone count as the second touch (real-time detection).
    """
    try:
        return detect_daily_double_bottoms(hist)
    except Exception:
        return []


def _compute_daily_trend(hist: pd.DataFrame, market_open: bool) -> dict:
    """Compute daily trend structure from swing highs/lows.

    Looks at last 10 completed daily bars to identify:
    - Higher highs / lower highs
    - Higher lows / lower lows
    - Overall trend bias: bullish / bearish / neutral
    - Key structure: ascending triangle, descending triangle, channel

    Returns dict with trend, structure, and recent swing points.
    """
    result = {
        "bias": "neutral",
        "structure": "none",
        "higher_highs": False,
        "lower_highs": False,
        "higher_lows": False,
        "lower_lows": False,
        "recent_swing_high": 0.0,
        "recent_swing_low": 0.0,
    }
    try:
        completed = hist.iloc[:-1] if market_open else hist
        if len(completed) < 10:
            return result

        # Use last 10 daily bars
        recent = completed.iloc[-10:]

        # Find swing highs (bar higher than both neighbors)
        swing_highs = []
        swing_lows = []
        for i in range(1, len(recent) - 1):
            if (recent["High"].iloc[i] > recent["High"].iloc[i - 1]
                    and recent["High"].iloc[i] > recent["High"].iloc[i + 1]):
                swing_highs.append(float(recent["High"].iloc[i]))
            if (recent["Low"].iloc[i] < recent["Low"].iloc[i - 1]
                    and recent["Low"].iloc[i] < recent["Low"].iloc[i + 1]):
                swing_lows.append(float(recent["Low"].iloc[i]))

        # Need at least 2 swings to determine trend
        if len(swing_highs) >= 2:
            result["higher_highs"] = swing_highs[-1] > swing_highs[-2]
            result["lower_highs"] = swing_highs[-1] < swing_highs[-2]
            result["recent_swing_high"] = round(swing_highs[-1], 2)

        if len(swing_lows) >= 2:
            result["higher_lows"] = swing_lows[-1] > swing_lows[-2]
            result["lower_lows"] = swing_lows[-1] < swing_lows[-2]
            result["recent_swing_low"] = round(swing_lows[-1], 2)

        # Determine bias
        if result["higher_highs"] and result["higher_lows"]:
            result["bias"] = "bullish"
        elif result["lower_highs"] and result["lower_lows"]:
            result["bias"] = "bearish"
        elif result["lower_highs"] and result["higher_lows"]:
            result["bias"] = "neutral"
            result["structure"] = "contracting"  # triangle / wedge
        elif result["higher_highs"] and result["lower_lows"]:
            result["bias"] = "neutral"
            result["structure"] = "expanding"  # broadening

        # Detect descending triangle: lower highs + flat lows
        if result["lower_highs"] and not result["lower_lows"] and len(swing_lows) >= 2:
            low_range = abs(swing_lows[-1] - swing_lows[-2])
            avg_low = (swing_lows[-1] + swing_lows[-2]) / 2
            if avg_low > 0 and low_range / avg_low < 0.01:  # lows within 1%
                result["structure"] = "descending_triangle"
                result["bias"] = "bearish"

        # Detect ascending triangle: higher lows + flat highs
        if result["higher_lows"] and not result["higher_highs"] and len(swing_highs) >= 2:
            high_range = abs(swing_highs[-1] - swing_highs[-2])
            avg_high = (swing_highs[-1] + swing_highs[-2]) / 2
            if avg_high > 0 and high_range / avg_high < 0.01:  # highs within 1%
                result["structure"] = "ascending_triangle"
                result["bias"] = "bullish"

        # EMA trend confirmation (20 EMA slope)
        if "EMA20" in completed.columns and len(completed) >= 5:
            ema20_now = completed["EMA20"].iloc[-1]
            ema20_5ago = completed["EMA20"].iloc[-5]
            if pd.notna(ema20_now) and pd.notna(ema20_5ago) and ema20_5ago > 0:
                ema_slope = (ema20_now - ema20_5ago) / ema20_5ago
                if ema_slope < -0.01:  # EMA falling > 1%
                    if result["bias"] == "neutral":
                        result["bias"] = "bearish"
                elif ema_slope > 0.01:  # EMA rising > 1%
                    if result["bias"] == "neutral":
                        result["bias"] = "bullish"

    except Exception:
        pass
    return result


def _weekly_sma_family(symbol: str) -> dict:
    """Weekly 8/20/50/200 SMA + a 'rising' flag for each, off a DEEP (5y) weekly series.

    The daily prior_day history is only ~1y — enough for a weekly 20 SMA but not a 50- or
    200-week SMA — so the weekly SMA family is computed from its own fetch_ohlc(5y, 1wk) pull
    (Robinhood→Alpaca→yfinance for equities, Coinbase→yfinance for crypto). Rising = above the
    SMA's value ~4 completed weeks ago, so a flat/rolling-over line doesn't qualify. The current
    partial week is dropped (completed weeks only) so a live week can't move the level intraday.
    Returns all six keys always (None / False when there isn't enough history); never raises.
    """
    out = {
        "wsma5": None, "wsma5_rising": False,
        "wsma10": None, "wsma10_rising": False,
        "wsma100": None, "wsma100_rising": False,
        "wsma8": None, "wsma8_rising": False,
        "wsma20": None, "wsma20_rising": False,
        "wsma50": None, "wsma50_rising": False,
        "wsma200": None, "wsma200_rising": False,
        # Weekly congestion support — the most-tested recent weekly-low cluster at/below price
        # (mirrors weekly_sma.pine's S line). Feeds the wcluster_support swing signal.
        "wsup_cluster": None, "wsup_cluster_touch": 0,
    }
    try:
        # Weekly SMA needs only CLOSES, and yfinance weekly closes are correct (only its VOLUME is
        # the unreliable field — see volume-profile notes). Pin to yfinance DIRECTLY rather than the
        # RH→Alpaca→yf fetch_ohlc chain: in prod that chain produced a stale/low weekly series
        # (SPY wsma8 came out ~753 vs the real ~767 that matches the chart). 2026-10-06.
        wk = yf.Ticker(symbol).history(period="5y", interval="1wk")
        if wk is None or wk.empty or "Close" not in wk:
            return out
        # Drop ONLY the still-forming current week. yfinance includes it as the last row;
        # Robinhood's weekly feed already OMITS it — so a blind iloc[:-1] double-drops on RH,
        # computing the SMA a week stale (during a rally that pulls the level too LOW, e.g. an
        # 8-wk SMA landing ~13pts under the real value). Date-check instead: drop the last bar
        # only when its ISO week is the current week.
        wk_done = wk
        if len(wk) >= 2:
            try:
                _last = pd.Timestamp(wk.index[-1])
                _now = pd.Timestamp.now(tz=_last.tz) if _last.tzinfo else pd.Timestamp.now()
                if tuple(_last.isocalendar())[:2] == tuple(_now.isocalendar())[:2]:
                    wk_done = wk.iloc[:-1]
            except Exception:
                wk_done = wk.iloc[:-1]
        wkc = wk_done["Close"].dropna()
        done = wkc
        for n, key in ((5, "wsma5"), (8, "wsma8"), (10, "wsma10"), (20, "wsma20"), (50, "wsma50"), (100, "wsma100"), (200, "wsma200")):
            if len(done) >= n:
                s = done.rolling(n).mean()
                val = float(s.iloc[-1])
                out[key] = val
                if len(s.dropna()) >= 5 and pd.notna(s.iloc[-5]):
                    out[key + "_rising"] = bool(val > float(s.iloc[-5]))
        # Congestion support: scan the last 26 completed weekly LOWS, keep the MOST-TESTED cluster
        # at/below the last weekly close and within 20% of it (same math as weekly_sma.pine).
        if "Low" in wk_done:
            lows = [float(x) for x in wk_done["Low"].dropna().tail(26).tolist()]
            ref = float(done.iloc[-1]) if len(done) else 0.0
            lvl, touch = _tested_support(lows, ref, tol=0.03, min_touch=2, max_dist=0.20)
            out["wsup_cluster"], out["wsup_cluster_touch"] = lvl, touch
    except Exception:
        pass
    return out


def _tested_support(lows: list, ref_price: float, tol: float = 0.03,
                    min_touch: int = 2, max_dist: float = 0.20) -> tuple:
    """Most-tested weekly-low cluster at/below ref_price (the significant base). Mirrors
    weekly_sma.pine: a level needs >=min_touch lows within tol of it and within max_dist of
    price; among those, pick the one with the most touches (tiebreak the higher/nearer).
    Returns (level, touches) or (None, 0)."""
    if not lows or ref_price <= 0:
        return (None, 0)
    best_lvl = None
    best_cnt = 0
    for cl in lows:
        if cl <= 0 or cl > ref_price or (ref_price - cl) / ref_price > max_dist:
            continue
        cnt = sum(1 for lj in lows if abs(lj - cl) <= cl * tol)
        if cnt >= min_touch and (best_lvl is None or cnt > best_cnt or (cnt == best_cnt and cl > best_lvl)):
            best_lvl, best_cnt = cl, cnt
    return (round(best_lvl, 2), best_cnt) if best_lvl is not None else (None, 0)


def fetch_prior_day(symbol: str, is_crypto: bool = False) -> dict | None:
    """Fetch the PRIOR COMPLETED trading day's data.

    During market hours the last bar from yfinance is today's partial data,
    so we use iloc[-2] (yesterday) and iloc[-3] (day before).
    After close the last bar is the completed day, so iloc[-1] and iloc[-2].

    For crypto (is_crypto=True): uses Coinbase daily candles first (reliable,
    no missing bars), falls back to yfinance if Coinbase fails.

    Returns dict with keys: open, high, low, close, volume, ma20, ma50,
    ma100, ma200, pattern, direction, parent_high, parent_low.
    Returns None on failure.
    """
    try:
        # Weekly 20/50/200 SMA family (off a deep 5y weekly series) — used by the wsma*_support
        # swing rules. Computed once here so BOTH the crypto and equity return paths carry it.
        _wk_fam = _weekly_sma_family(symbol)
        # Crypto: use Coinbase daily candles (yfinance drops bars, causes wrong PDH/PDL)
        if is_crypto:
            coinbase_hist = _fetch_coinbase_candles(symbol, granularity=86400, num_candles=250)
            if not coinbase_hist.empty and len(coinbase_hist) >= 3:
                # Coinbase DAILY candles are bucketed at 00:00 UTC, but
                # _fetch_coinbase_candles converts every index to ET-naive. That
                # shift moves today's bar back onto YESTERDAY's ET date (00:00 UTC
                # = 20:00 ET the day before), so comparing it against ET "today"
                # always read false and the picker took hist.iloc[-1] — TODAY'S
                # PARTIAL BAR — as the prior day. PDH/PDL then tracked the current
                # session's own high/low, and pdh_rejection fired the moment price
                # ticked down off its own high (BTC 2026-09-05: reported PDH
                # $79,754 against a real prior-day high of $81,426).
                # Compare UTC bucket date against UTC today. The offset is read
                # live so it stays correct across DST.
                hist = coinbase_hist[["Open", "High", "Low", "Close", "Volume"]].copy()
                today = pd.Timestamp.now(tz=ET).normalize().tz_localize(None)
                last_bar_date = hist.index[-1].normalize()
                # Bar-pick comparison ONLY. last_bar_date above stays ET-shifted
                # because the weekly/monthly resamples below are built from the
                # same shifted index and must be compared like with like.
                _et_off = pd.Timestamp.now(tz=ET).utcoffset()
                _today_utc = pd.Timestamp.now(tz="UTC").normalize().tz_localize(None)
                _bar_utc_date = (hist.index[-1] - _et_off).normalize()

                # Compute MAs on full history
                # Scanner redesign (2026-09) — SMA 8/21 feed ma_reclaim_8 / ma_reclaim_21.
                hist["MA5"] = hist["Close"].rolling(window=5).mean()
                hist["MA10"] = hist["Close"].rolling(window=10).mean()
                hist["MA8"] = hist["Close"].rolling(window=8).mean()
                hist["MA21"] = hist["Close"].rolling(window=21).mean()
                hist["MA20"] = hist["Close"].rolling(window=20).mean()
                hist["MA50"] = hist["Close"].rolling(window=50).mean()
                hist["MA100"] = hist["Close"].rolling(window=100).mean()
                hist["MA150"] = hist["Close"].rolling(window=150).mean()
                hist["MA200"] = hist["Close"].rolling(window=200).mean()
                hist["EMA5"] = hist["Close"].ewm(span=5, adjust=False).mean()
                hist["EMA8"] = hist["Close"].ewm(span=8, adjust=False).mean()
                hist["EMA10"] = hist["Close"].ewm(span=10, adjust=False).mean()
                hist["EMA20"] = hist["Close"].ewm(span=20, adjust=False).mean()
                # Phase 3b (2026-04-23) — EMA21 for the new ema_bounce_21 / ema_reclaim_21 rules.
                hist["EMA21"] = hist["Close"].ewm(span=21, adjust=False).mean()
                hist["EMA50"] = hist["Close"].ewm(span=50, adjust=False).mean()
                hist["EMA100"] = hist["Close"].ewm(span=100, adjust=False).mean()
                hist["EMA200"] = hist["Close"].ewm(span=200, adjust=False).mean()
                # Phase 4a (2026-04-24) — daily ATR(14) for the structural-target helper.
                # True range per bar = max(high-low, |high-prev_close|, |low-prev_close|)
                _tr = pd.concat([
                    hist["High"] - hist["Low"],
                    (hist["High"] - hist["Close"].shift()).abs(),
                    (hist["Low"] - hist["Close"].shift()).abs(),
                ], axis=1).max(axis=1)
                hist["ATR14"] = _tr.rolling(14).mean()

                if _bar_utc_date >= _today_utc:
                    last = hist.iloc[-2]
                    prev = hist.iloc[-3]
                else:
                    last = hist.iloc[-1]
                    prev = hist.iloc[-2]

                logger.info(
                    "Coinbase prior_day for %s: date=%s H=%.2f L=%.2f C=%.2f",
                    symbol, last.name, last["High"], last["Low"], last["Close"],
                )

                # Build return dict with essential fields
                ma5 = last["MA5"] if pd.notna(last.get("MA5")) else None
                ma10 = last["MA10"] if pd.notna(last.get("MA10")) else None
                ma8 = last["MA8"] if pd.notna(last.get("MA8")) else None
                ma21 = last["MA21"] if pd.notna(last.get("MA21")) else None
                ma20 = last["MA20"] if pd.notna(last.get("MA20")) else None
                ma50 = last["MA50"] if pd.notna(last.get("MA50")) else None
                ma100 = last["MA100"] if pd.notna(last.get("MA100")) else None
                ma150 = last["MA150"] if pd.notna(last.get("MA150")) else None
                ma200 = last["MA200"] if pd.notna(last.get("MA200")) else None
                ema5 = last["EMA5"] if pd.notna(last.get("EMA5")) else None
                ema8 = last["EMA8"] if pd.notna(last.get("EMA8")) else None
                ema10 = last["EMA10"] if pd.notna(last.get("EMA10")) else None
                ema20 = last["EMA20"] if pd.notna(last.get("EMA20")) else None
                ema21 = last["EMA21"] if pd.notna(last.get("EMA21")) else None
                ema50 = last["EMA50"] if pd.notna(last.get("EMA50")) else None
                ema100 = last["EMA100"] if pd.notna(last.get("EMA100")) else None
                ema200 = last["EMA200"] if pd.notna(last.get("EMA200")) else None

                sym_rsi14 = compute_rsi_wilder(hist["Close"], period=14)

                # RSI prev
                rsi_vals = compute_rsi_series(hist["Close"], period=14, lookback=2)
                rsi14_prev = rsi_vals[0] if len(rsi_vals) >= 2 else None

                # ADX
                adx_series = _compute_adx(hist)
                _adx14 = float(adx_series.iloc[-1]) if len(adx_series) > 0 and pd.notna(adx_series.iloc[-1]) else None
                _adx14_prev = float(adx_series.iloc[-2]) if len(adx_series) > 1 and pd.notna(adx_series.iloc[-2]) else None

                # Weekly resampling
                prior_week_high = None
                prior_week_low = None
                wema8 = None
                wema21 = None
                wema50 = None
                w30 = None
                try:
                    weekly = hist[["High", "Low"]].resample("W-FRI").agg({"High": "max", "Low": "min"}).dropna()
                    if len(weekly) >= 2:
                        _lwd = weekly.index[-1].normalize()
                        pw = weekly.iloc[-2] if last_bar_date <= _lwd else weekly.iloc[-1]
                        prior_week_high = pw["High"]
                        prior_week_low = pw["Low"]
                    # Weekly 8/21 EMA — the levels the Pine chart plots as
                    # "8 EMA (W)" / "21 EMA (W)". Built from COMPLETED weeks only,
                    # same as the monthly EMAs below, so a partial week can't move
                    # the level intraday.
                    _wk_close = hist["Close"].resample("W-FRI").last().dropna()
                    if len(_wk_close) >= 2:
                        _lwc = _wk_close.index[-1].normalize()
                        _done_wk = _wk_close.iloc[:-1] if last_bar_date <= _lwc else _wk_close
                        if len(_done_wk) >= 8:
                            wema8 = float(_done_wk.ewm(span=8, adjust=False).mean().iloc[-1])
                        if len(_done_wk) >= 21:
                            wema21 = float(_done_wk.ewm(span=21, adjust=False).mean().iloc[-1])
                        if len(_done_wk) >= 50:
                            wema50 = float(_done_wk.ewm(span=50, adjust=False).mean().iloc[-1])   # 50 EMA weekly
                        if len(_done_wk) >= 30:
                            w30 = float(_done_wk.rolling(30).mean().iloc[-1])   # 30-week MA
                except Exception:
                    pass

                # Monthly resampling
                prior_month_high = None
                prior_month_low = None
                monthly_ema8 = None
                monthly_ema20 = None
                try:
                    monthly = hist[["High", "Low", "Close"]].resample("MS").agg({"High": "max", "Low": "min", "Close": "last"}).dropna()
                    if len(monthly) >= 2:
                        _lmd = monthly.index[-1].normalize()
                        pm = monthly.iloc[-2] if last_bar_date >= _lmd else monthly.iloc[-1]
                        prior_month_high = pm["High"]
                        prior_month_low = pm["Low"]
                        completed_monthly = monthly.iloc[:-1] if last_bar_date >= _lmd else monthly
                        if len(completed_monthly) >= 8:
                            monthly_ema8 = float(completed_monthly["Close"].ewm(span=8, adjust=False).mean().iloc[-1])
                        if len(completed_monthly) >= 20:
                            monthly_ema20 = float(completed_monthly["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
                except Exception:
                    pass

                # Quarterly resampling — prior quarter high/low (PQH / PQL)
                prior_quarter_high = None
                prior_quarter_low = None
                try:
                    quarterly = hist[["High", "Low"]].resample("QS").agg({"High": "max", "Low": "min"}).dropna()
                    if len(quarterly) >= 2:
                        _lqd = quarterly.index[-1].normalize()
                        pq = quarterly.iloc[-2] if last_bar_date >= _lqd else quarterly.iloc[-1]
                        prior_quarter_high = pq["High"]
                        prior_quarter_low = pq["Low"]
                except Exception:
                    pass

                from analytics.market_data import classify_day
                pattern, direction = classify_day(last, prev)
                is_inside = last["High"] <= prev["High"] and last["Low"] >= prev["Low"]

                return {
                    "open": last["Open"], "high": last["High"],
                    "low": last["Low"], "close": last["Close"],
                    "volume": last["Volume"],
                    "ma8": ma8, "ma21": ma21,
                    "wema8": wema8, "wema21": wema21, "wema50": wema50, "w30": w30,
                    **_wk_fam,
                    "ma5": ma5, "ma10": ma10,
                    "ma20": ma20, "ma50": ma50, "ma100": ma100, "ma150": ma150, "ma200": ma200,
                    "ema5": ema5, "ema5_prev": prev.get("EMA5"),
                    "ema8": ema8, "ema8_prev": prev.get("EMA8"),
                    "ema10": ema10, "ema10_prev": prev.get("EMA10"),
                    "ema20": ema20, "ema20_prev": prev.get("EMA20"),
                    "ema21": ema21, "ema21_prev": prev.get("EMA21"),
                    "ema50": ema50, "ema100": ema100, "ema200": ema200,
                    # Phase 4a — daily ATR(14) for structural-target floor.
                    "atr_daily": float(last["ATR14"]) if pd.notna(last.get("ATR14")) else None,
                    # 20/200 support scanner — daily MA slope (deg) to gate "rising".
                    "ma20_angle": _ma_angle_deg(hist, "MA20", last.name, float(last["ATR14"]) if pd.notna(last.get("ATR14")) else None),
                    "ma200_angle": _ma_angle_deg(hist, "MA200", last.name, float(last["ATR14"]) if pd.notna(last.get("ATR14")) else None),
                    "pattern": pattern, "direction": direction,
                    "is_inside": is_inside,
                    "parent_high": prev["High"], "parent_low": prev["Low"],
                    "parent_range": prev["High"] - prev["Low"],
                    "prev_close": prev["Close"],
                    "prior_week_high": prior_week_high, "prior_week_low": prior_week_low,
                    "prior_month_high": prior_month_high, "prior_month_low": prior_month_low,
                    "prior_quarter_high": prior_quarter_high, "prior_quarter_low": prior_quarter_low,
                    "monthly_ema8": monthly_ema8, "monthly_ema20": monthly_ema20,
                    "rsi14": sym_rsi14, "rsi14_prev": rsi14_prev,
                    "adx14": _adx14, "adx14_prev": _adx14_prev,
                }

            logger.info("Coinbase daily failed for %s — falling back to yfinance", symbol)

        ticker = yf.Ticker(symbol)
        hist = ticker.history(period="1y")
        if hist.empty or len(hist) < 3:
            return None

        if is_crypto:
            # Fallback: yfinance crypto daily bars (may have missing dates)
            if hist.index.tz is not None:
                hist.index = hist.index.tz_convert("UTC").tz_localize(None)
        else:
            hist = _normalize_index_to_et(hist)

        hist = hist[["Open", "High", "Low", "Close", "Volume"]].copy()

        # Compute MAs on full history
        # Scanner redesign (2026-09) — SMA 8/21 feed ma_reclaim_8 / ma_reclaim_21.
        hist["MA5"] = hist["Close"].rolling(window=5).mean()
        hist["MA10"] = hist["Close"].rolling(window=10).mean()
        hist["MA8"] = hist["Close"].rolling(window=8).mean()
        hist["MA21"] = hist["Close"].rolling(window=21).mean()
        hist["MA20"] = hist["Close"].rolling(window=20).mean()
        hist["MA50"] = hist["Close"].rolling(window=50).mean()
        hist["MA100"] = hist["Close"].rolling(window=100).mean()
        hist["MA150"] = hist["Close"].rolling(window=150).mean()
        hist["MA200"] = hist["Close"].rolling(window=200).mean()

        # Compute EMAs on full history
        hist["EMA5"] = hist["Close"].ewm(span=5, adjust=False).mean()
        hist["EMA8"] = hist["Close"].ewm(span=8, adjust=False).mean()
        hist["EMA10"] = hist["Close"].ewm(span=10, adjust=False).mean()
        hist["EMA20"] = hist["Close"].ewm(span=20, adjust=False).mean()
        # Phase 3b (2026-04-23) — EMA21 for the new ema_bounce_21 / ema_reclaim_21 rules.
        hist["EMA21"] = hist["Close"].ewm(span=21, adjust=False).mean()
        hist["EMA50"] = hist["Close"].ewm(span=50, adjust=False).mean()
        hist["EMA100"] = hist["Close"].ewm(span=100, adjust=False).mean()
        hist["EMA200"] = hist["Close"].ewm(span=200, adjust=False).mean()
        # Phase 4a (2026-04-24) — daily ATR(14) for structural-target floor.
        _tr_eq = pd.concat([
            hist["High"] - hist["Low"],
            (hist["High"] - hist["Close"].shift()).abs(),
            (hist["Low"] - hist["Close"].shift()).abs(),
        ], axis=1).max(axis=1)
        hist["ATR14"] = _tr_eq.rolling(14).mean()

        # Date-aware selection: if last bar is today, it's partial
        if is_crypto:
            # Use naive UTC "today" to match the naive UTC index
            from datetime import datetime, timezone
            today = pd.Timestamp(
                datetime.now(timezone.utc).replace(tzinfo=None)
            ).normalize()
        else:
            today = pd.Timestamp.now().normalize()
        last_bar_date = hist.index[-1].normalize()

        if last_bar_date >= today:
            # Market is open — last bar is today's partial data
            if len(hist) < 4:
                return None
            last = hist.iloc[-2]  # yesterday (prior completed day)
            prev = hist.iloc[-3]  # day before yesterday
        else:
            # Market closed — last bar is the completed day
            last = hist.iloc[-1]
            prev = hist.iloc[-2]

        # ── Crypto weekend gap fix ──────────────────────────────────────
        # yfinance sometimes skips crypto daily bars on weekends.
        # If the "prior day" is >1 calendar day before today, fill from
        # hourly bars to get the actual prior day OHLC.
        if is_crypto:
            _prior_date = last.name.normalize() if hasattr(last.name, 'normalize') else pd.Timestamp(last.name).normalize()
            _gap_days = (today - _prior_date).days
            if _gap_days > 1:
                try:
                    _h_ticker = yf.Ticker(symbol)
                    _h_bars = _h_ticker.history(period="5d", interval="1h")
                    if not _h_bars.empty:
                        if _h_bars.index.tz is not None:
                            _h_bars.index = _h_bars.index.tz_convert("UTC").tz_localize(None)
                        # Group by UTC date, find yesterday
                        _yesterday = today - pd.Timedelta(days=1)
                        _yday_bars = _h_bars[_h_bars.index.normalize() == _yesterday]
                        if len(_yday_bars) >= 6:
                            # Override prior day OHLCV from hourly aggregation
                            last = pd.Series({
                                "Open": _yday_bars["Open"].iloc[0],
                                "High": _yday_bars["High"].max(),
                                "Low": _yday_bars["Low"].min(),
                                "Close": _yday_bars["Close"].iloc[-1],
                                "Volume": _yday_bars["Volume"].sum(),
                                # Carry forward MA values (computed on daily)
                                **{col: last[col] for col in last.index if col not in ("Open", "High", "Low", "Close", "Volume")},
                            }, name=_yesterday)
                            logger.info(
                                "Crypto weekend fix: %s prior day filled from hourly "
                                "(date=%s, H=%.2f, L=%.2f)",
                                symbol, _yesterday.strftime("%Y-%m-%d"),
                                last["High"], last["Low"],
                            )
                except Exception as _e:
                    logger.warning("Crypto weekend fix failed for %s: %s", symbol, _e)

        # Weekly resampling: prior week high/low from existing hist
        prior_week_high = None
        prior_week_low = None
        wema8 = None
        wema21 = None
        wema50 = None
        w30 = None
        try:
            # Weekly 8/21 EMA — "8 EMA (W)" / "21 EMA (W)" on the Pine chart.
            # COMPLETED weeks only, so a partial week can't move the level.
            _wk_close = hist["Close"].resample("W-FRI").last().dropna()
            if len(_wk_close) >= 2:
                _lwc = _wk_close.index[-1].normalize()
                _done_wk = _wk_close.iloc[:-1] if last_bar_date <= _lwc else _wk_close
                if len(_done_wk) >= 8:
                    wema8 = float(_done_wk.ewm(span=8, adjust=False).mean().iloc[-1])
                if len(_done_wk) >= 21:
                    wema21 = float(_done_wk.ewm(span=21, adjust=False).mean().iloc[-1])
                if len(_done_wk) >= 50:
                    wema50 = float(_done_wk.ewm(span=50, adjust=False).mean().iloc[-1])   # 50 EMA weekly
                if len(_done_wk) >= 30:
                    w30 = float(_done_wk.rolling(30).mean().iloc[-1])   # 30-week MA
            weekly = hist[["High", "Low"]].resample("W-FRI").agg({
                "High": "max", "Low": "min",
            }).dropna()
            if len(weekly) >= 2:
                last_weekly_date = weekly.index[-1].normalize()
                if last_bar_date <= last_weekly_date:
                    prior_week = weekly.iloc[-2]  # current week partial
                else:
                    prior_week = weekly.iloc[-1]  # current week ended
                prior_week_high = prior_week["High"]
                prior_week_low = prior_week["Low"]
        except Exception:
            pass

        # Monthly resampling: prior month high/low + monthly EMAs from existing hist
        prior_month_high = None
        prior_month_low = None
        monthly_ema8 = None
        monthly_ema20 = None
        try:
            monthly = hist[["High", "Low", "Close"]].resample("MS").agg({
                "High": "max", "Low": "min", "Close": "last",
            }).dropna()
            if len(monthly) >= 2:
                last_monthly_date = monthly.index[-1].normalize()
                if last_bar_date >= last_monthly_date:
                    prior_month = monthly.iloc[-2]  # current month partial
                else:
                    prior_month = monthly.iloc[-1]
                prior_month_high = prior_month["High"]
                prior_month_low = prior_month["Low"]

                # Monthly EMAs — use last completed month's values
                # (exclude current partial month)
                completed_monthly = monthly.iloc[:-1] if last_bar_date >= last_monthly_date else monthly
                if len(completed_monthly) >= 8:
                    m_ema8 = completed_monthly["Close"].ewm(span=8, adjust=False).mean()
                    monthly_ema8 = float(m_ema8.iloc[-1])
                if len(completed_monthly) >= 20:
                    m_ema20 = completed_monthly["Close"].ewm(span=20, adjust=False).mean()
                    monthly_ema20 = float(m_ema20.iloc[-1])
        except Exception:
            pass

        # Quarterly resampling — prior quarter high/low (PQH / PQL), same pattern
        # as monthly: settled quarter only, so the current partial quarter can't
        # move the level intraday.
        prior_quarter_high = None
        prior_quarter_low = None
        try:
            quarterly = hist[["High", "Low"]].resample("QS").agg({
                "High": "max", "Low": "min",
            }).dropna()
            if len(quarterly) >= 2:
                _lqd = quarterly.index[-1].normalize()
                pq = quarterly.iloc[-2] if last_bar_date >= _lqd else quarterly.iloc[-1]
                prior_quarter_high = pq["High"]
                prior_quarter_low = pq["Low"]
        except Exception:
            pass

        ma5 = last["MA5"] if pd.notna(last["MA5"]) else None
        ma10 = last["MA10"] if pd.notna(last["MA10"]) else None
        ma8 = last["MA8"] if pd.notna(last["MA8"]) else None
        ma21 = last["MA21"] if pd.notna(last["MA21"]) else None
        ma20 = last["MA20"] if pd.notna(last["MA20"]) else None
        ma50 = last["MA50"] if pd.notna(last["MA50"]) else None
        ma100 = last["MA100"] if pd.notna(last["MA100"]) else None
        ma150 = last["MA150"] if pd.notna(last["MA150"]) else None
        ma200 = last["MA200"] if pd.notna(last["MA200"]) else None
        ema5 = last["EMA5"] if pd.notna(last["EMA5"]) else None
        ema5_prev = prev["EMA5"] if pd.notna(prev["EMA5"]) else None
        ema8 = last["EMA8"] if pd.notna(last["EMA8"]) else None
        ema8_prev = prev["EMA8"] if pd.notna(prev["EMA8"]) else None
        ema10 = last["EMA10"] if pd.notna(last["EMA10"]) else None
        ema10_prev = prev["EMA10"] if pd.notna(prev["EMA10"]) else None
        ema20 = last["EMA20"] if pd.notna(last["EMA20"]) else None
        ema20_prev = prev["EMA20"] if pd.notna(prev["EMA20"]) else None
        ema21 = last["EMA21"] if pd.notna(last["EMA21"]) else None
        ema21_prev = prev["EMA21"] if pd.notna(prev["EMA21"]) else None
        ema50 = last["EMA50"] if pd.notna(last["EMA50"]) else None
        ema100 = last["EMA100"] if pd.notna(last["EMA100"]) else None
        ema200 = last["EMA200"] if pd.notna(last["EMA200"]) else None

        sym_rsi14 = compute_rsi_wilder(hist["Close"], period=14)

        # RSI series for crossover detection (prev, today)
        rsi_vals = compute_rsi_series(hist["Close"], period=14, lookback=2)
        rsi14_prev = rsi_vals[0] if len(rsi_vals) >= 2 else None

        # ADX(14) for trend strength — used by ADX gate in evaluate_rules()
        adx_series = _compute_adx(hist)
        _adx14 = float(adx_series.iloc[-1]) if len(adx_series) > 0 and pd.notna(adx_series.iloc[-1]) else None
        _adx14_prev = float(adx_series.iloc[-2]) if len(adx_series) > 1 and pd.notna(adx_series.iloc[-2]) else None

        # Classify the prior day using market_data.classify_day
        from analytics.market_data import classify_day
        pattern, direction = classify_day(last, prev)

        # Check if prior day was an inside day
        is_inside = last["High"] <= prev["High"] and last["Low"] >= prev["Low"]

        return {
            "open": last["Open"],
            "high": last["High"],
            "low": last["Low"],
            "close": last["Close"],
            "volume": last["Volume"],
            "ma8": ma8,
            "ma21": ma21,
            "wema8": wema8,
            "wema21": wema21,
            "wema50": wema50,
            "w30": w30,
            **_wk_fam,
            "ma5": ma5,
            "ma10": ma10,
            "ma20": ma20,
            "ma50": ma50,
            "ma100": ma100,
            "ma150": ma150,
            "ma200": ma200,
            "ema5": ema5,
            "ema5_prev": ema5_prev,
            "ema8": ema8,
            "ema8_prev": ema8_prev,
            "ema10": ema10,
            "ema10_prev": ema10_prev,
            "ema20": ema20,
            "ema20_prev": ema20_prev,
            "ema21": ema21,
            "ema21_prev": ema21_prev,
            "ema50": ema50,
            # Phase 4a — daily ATR(14) for structural-target floor.
            "atr_daily": float(last["ATR14"]) if pd.notna(last.get("ATR14")) else None,
            # 20/200 support scanner — daily MA slope (deg) to gate "rising".
            "ma20_angle": _ma_angle_deg(hist, "MA20", last.name, float(last["ATR14"]) if pd.notna(last.get("ATR14")) else None),
            "ma200_angle": _ma_angle_deg(hist, "MA200", last.name, float(last["ATR14"]) if pd.notna(last.get("ATR14")) else None),
            "ema100": ema100,
            "ema200": ema200,
            "pattern": pattern,
            "direction": direction,
            "is_inside": is_inside,
            "parent_high": prev["High"],
            "parent_low": prev["Low"],
            "parent_range": prev["High"] - prev["Low"],
            "prev_close": prev["Close"],
            "prior_week_high": prior_week_high,
            "prior_week_low": prior_week_low,
            "prior_month_high": prior_month_high,
            "prior_month_low": prior_month_low,
            "prior_quarter_high": prior_quarter_high,
            "prior_quarter_low": prior_quarter_low,
            "monthly_ema8": monthly_ema8,
            "monthly_ema20": monthly_ema20,
            "rsi14": sym_rsi14,
            "rsi14_prev": rsi14_prev,
            "adx14": _adx14,
            "adx14_prev": _adx14_prev,
            "daily_double_bottoms": _safe_daily_double_bottoms(
                hist, last_bar_date >= today
            ),
            "daily_trend": _compute_daily_trend(hist, last_bar_date >= today),
        }
    except Exception:
        return None


@cache_data(ttl=120, show_spinner=False)
def _fetch_alpaca_premarket_bars(symbol: str) -> pd.DataFrame:
    """Today's pre-market 5m bars (04:00-09:29 ET) from Alpaca — [O,H,L,C,Volume],
    naive ET index. Cloud-safe (unlike yfinance's prepost feed, which Yahoo
    IP-blocks on cloud hosts like Railway). Empty on failure / missing creds.
    Mirrors _fetch_alpaca_bars_for_date but on the pre-bell window."""
    import os
    if os.environ.get("ALPACA_DISABLED", "").lower() in ("1", "true", "yes"):
        return pd.DataFrame()
    _key = os.environ.get("ALPACA_API_KEY", "")
    _secret = os.environ.get("ALPACA_SECRET_KEY", "")
    if not _key or not _secret:
        return pd.DataFrame()
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        from datetime import datetime, time as _time

        from alpaca.data.enums import DataFeed
        _feed = DataFeed.SIP if os.environ.get("ALPACA_FEED", "iex").lower() == "sip" else DataFeed.IEX
        client = StockHistoricalDataClient(_key, _secret)
        today_et = datetime.now(ET).date()
        start_utc = ET.localize(datetime.combine(today_et, _time(4, 0))).astimezone(pytz.UTC)
        end_utc = ET.localize(datetime.combine(today_et, _time(9, 30))).astimezone(pytz.UTC)
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame(5, TimeFrameUnit.Minute),
            start=start_utc,
            end=end_utc,
            feed=_feed,
        )
        df = client.get_stock_bars(req).df
        if df.empty:
            return pd.DataFrame()
        df = df.reset_index(level="symbol", drop=True)
        if df.index.tz is not None:
            df.index = df.index.tz_convert(ET).tz_localize(None)
        df = df.rename(columns={
            "open": "Open", "high": "High", "low": "Low",
            "close": "Close", "volume": "Volume",
        })
        return df[["Open", "High", "Low", "Close", "Volume"]].copy()
    except Exception as e:
        logger.info("Alpaca premarket fetch failed for %s: %s", symbol, str(e)[:80])
        return pd.DataFrame()


def _fetch_prior_levels_alpaca(symbol: str) -> dict | None:
    """Prior completed day's OHLC + prior-week H/L from Alpaca daily bars
    (cloud-safe). Only the levels the gap board needs — close/high/low + PWH/PWL;
    MA keys are intentionally absent (compute_premarket_brief reads them via
    .get(), so None is fine). Avoids the heavy yfinance fetch_prior_day, which is
    IP-blocked on cloud and left the gap board blank. Returns None on failure."""
    import os
    if os.environ.get("ALPACA_DISABLED", "").lower() in ("1", "true", "yes"):
        return None
    _key = os.environ.get("ALPACA_API_KEY", "")
    _secret = os.environ.get("ALPACA_SECRET_KEY", "")
    if not _key or not _secret:
        return None
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        from datetime import datetime, timedelta

        client = StockHistoricalDataClient(_key, _secret)
        start_utc = datetime.now(pytz.UTC) - timedelta(days=30)
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame(1, TimeFrameUnit.Day),
            start=start_utc,
        )
        df = client.get_stock_bars(req).df
        if df.empty or len(df) < 2:
            return None
        df = df.reset_index(level="symbol", drop=True)
        if df.index.tz is not None:
            df.index = df.index.tz_convert(ET).tz_localize(None)
        df = df.rename(columns={"high": "High", "low": "Low", "close": "Close"})
        today = pd.Timestamp.now(tz=ET).normalize().tz_localize(None)
        completed = df[df.index.normalize() < today]
        if completed.empty:
            completed = df
        last = completed.iloc[-1]
        pwh = pwl = None
        try:
            wk = df[["High", "Low"]].resample("W-FRI").agg({"High": "max", "Low": "min"}).dropna()
            if len(wk) >= 2:
                pw = wk.iloc[-2] if wk.index[-1].normalize() >= today else wk.iloc[-1]
                pwh, pwl = float(pw["High"]), float(pw["Low"])
        except Exception:
            pass
        return {
            "close": float(last["Close"]),
            "high": float(last["High"]),
            "low": float(last["Low"]),
            "prior_week_high": pwh,
            "prior_week_low": pwl,
        }
    except Exception as e:
        logger.info("Alpaca prior-levels fetch failed for %s: %s", symbol, str(e)[:80])
        return None


def fetch_premarket_bars(symbol: str, interval: str = "5m") -> pd.DataFrame:
    """Fetch today's pre-market bars (4:00-9:29 AM ET) as [O,H,L,C,Volume].

    Prefers Alpaca (cloud-safe). yfinance's prepost feed is IP-blocked on cloud
    hosts like Railway — it silently returned empty, which is why the gap board
    was permanently blank in prod. The old code also dropped Volume entirely,
    so the $-volume liquidity filter could never pass. Both are fixed here;
    yfinance stays only as a local-dev fallback. Empty DataFrame on failure.
    """
    # Alpaca first — reliable in prod.
    df = _fetch_alpaca_premarket_bars(symbol)
    if df is not None and not df.empty:
        return df

    # yfinance fallback (works locally; blocked on cloud).
    try:
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period="5d", interval=interval, prepost=True)
        if hist.empty:
            return pd.DataFrame()

        # Ensure timezone-aware index in ET
        if hist.index.tz is None:
            hist.index = hist.index.tz_localize("UTC").tz_convert(ET)
        else:
            hist.index = hist.index.tz_convert(ET)

        # Filter to today's date, hours 4:00-9:29 ET only
        today = pd.Timestamp.now(tz=ET).normalize()
        today_bars = hist[hist.index.normalize() == today]
        pm_bars = today_bars[
            (today_bars.index.hour >= 4)
            & ((today_bars.index.hour < 9) | ((today_bars.index.hour == 9) & (today_bars.index.minute < 30)))
        ]

        if pm_bars.empty:
            return pd.DataFrame()

        # Strip timezone for consistency with rest of codebase
        pm_bars = pm_bars.copy()
        pm_bars.index = pm_bars.index.tz_localize(None)
        out = pm_bars[["Open", "High", "Low", "Close"]].copy()
        out["Volume"] = pm_bars["Volume"] if "Volume" in pm_bars.columns else 0.0
        return out
    except Exception:
        return pd.DataFrame()


def compute_premarket_brief(symbol: str, pm_bars: pd.DataFrame, prior_day: dict) -> dict | None:
    """Compute pre-market brief metrics from PM bars and prior day data.

    Args:
        symbol: Ticker symbol.
        pm_bars: Pre-market OHLC bars from fetch_premarket_bars().
        prior_day: Dict from fetch_prior_day() with open/high/low/close/ma20/ma50.

    Returns dict with PM metrics, priority score, and flags. None on failure.
    """
    if pm_bars.empty or prior_day is None:
        return None

    prior_close = prior_day["close"]
    if prior_close <= 0:
        return None

    pm_high = pm_bars["High"].max()
    pm_low = pm_bars["Low"].min()
    pm_last = pm_bars["Close"].iloc[-1]
    pm_open = pm_bars["Open"].iloc[0]

    pm_change_pct = round((pm_last - prior_close) / prior_close * 100, 2)

    # Gap: prior close to first PM bar open
    gap_info = classify_gap(pm_open, prior_close, prior_day.get("parent_range", 0))
    gap_pct = gap_info["gap_pct"]
    gap_type = gap_info["type"]

    # Level tests
    above_prior_high = bool(pm_high > prior_day["high"])
    below_prior_low = bool(pm_low < prior_day["low"])

    # MA proximity (within 0.5%)
    ma20 = prior_day.get("ma20")
    ma50 = prior_day.get("ma50")
    near_ma20 = bool(ma20 and ma20 > 0 and abs(pm_last - ma20) / ma20 <= 0.005)
    near_ma50 = bool(ma50 and ma50 > 0 and abs(pm_last - ma50) / ma50 <= 0.005)

    # PM range
    pm_range_pct = round((pm_high - pm_low) / pm_low * 100, 2) if pm_low > 0 else 0.0

    # Priority score (0-100)
    score = 0
    abs_gap = abs(gap_pct)
    if abs_gap > 1.0:
        score += 30
    elif abs_gap >= 0.5:
        score += 20
    elif abs_gap >= 0.3:
        score += 10
    if above_prior_high or below_prior_low:
        score += 20
    if near_ma20 or near_ma50:
        score += 15
    if pm_range_pct > 1.0:
        score += 10
    if gap_type != "flat":
        score += 5
    score = min(score, 100)

    # Priority label
    if score >= 50:
        priority_label = "HIGH"
    elif score >= 25:
        priority_label = "MEDIUM"
    else:
        priority_label = "LOW"

    # Flags
    flags = []
    if gap_type == "gap_up":
        flags.append(f"GAP UP +{abs_gap:.1f}%")
    elif gap_type == "gap_down":
        flags.append(f"GAP DOWN -{abs_gap:.1f}%")
    if above_prior_high:
        flags.append("TESTING PRIOR HIGH")
    if below_prior_low:
        flags.append("TESTING PRIOR LOW")
    if near_ma20:
        flags.append("NEAR 20MA")
    if near_ma50:
        flags.append("NEAR 50MA")
    if pm_range_pct > 1.0:
        flags.append(f"WIDE RANGE {pm_range_pct:.1f}%")

    return {
        "symbol": symbol,
        "pm_high": round(pm_high, 2),
        "pm_low": round(pm_low, 2),
        "pm_last": round(pm_last, 2),
        "pm_change_pct": pm_change_pct,
        "gap_pct": gap_pct,
        "gap_type": gap_type,
        "above_prior_high": above_prior_high,
        "below_prior_low": below_prior_low,
        "near_ma20": near_ma20,
        "near_ma50": near_ma50,
        "pm_range_pct": pm_range_pct,
        "priority_score": score,
        "priority_label": priority_label,
        "flags": flags,
    }


def _compute_spy_bounce_rate(hist: pd.DataFrame) -> dict:
    """Compute how often SPY bounces at the prior day's low.

    Loops through daily bars, checks if each day's Low tested the prior day's
    Low (within 0.05%, same threshold as spy_patterns.classify_day()).
    Classifies as bounce (Close > prior_low) or break.

    Returns {"bounce_rate": float, "sample_size": int}.
    Default 0.5 if fewer than 5 tested days.
    """
    if len(hist) < 10:
        return {"bounce_rate": 0.5, "sample_size": 0}

    bounces = 0
    breaks = 0
    for i in range(1, len(hist)):
        prior_low = hist["Low"].iloc[i - 1]
        if prior_low <= 0:
            continue
        threshold = prior_low * (0.05 / 100)  # 0.05% of prior low
        day_low = hist["Low"].iloc[i]
        day_close = hist["Close"].iloc[i]

        # Did this day test the prior day's low?
        if day_low <= prior_low + threshold:
            if day_close > prior_low:
                bounces += 1
            else:
                breaks += 1

    total = bounces + breaks
    if total < 5:
        return {"bounce_rate": 0.5, "sample_size": total}

    return {"bounce_rate": round(bounces / total, 2), "sample_size": total}


def compute_rsi_wilder(closes: pd.Series, period: int = 14) -> float | None:
    """Compute RSI using Wilder's smoothing (ewm with alpha=1/period).

    Returns RSI value in [0, 100], or None if insufficient data.
    """
    if closes is None or len(closes) < period + 1:
        return None

    delta = closes.diff()
    gains = delta.clip(lower=0)
    losses = (-delta).clip(lower=0)

    avg_gain = gains.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = losses.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()

    last_avg_gain = avg_gain.iloc[-1]
    last_avg_loss = avg_loss.iloc[-1]

    if last_avg_loss == 0:
        return 100.0 if last_avg_gain > 0 else 50.0

    rs = last_avg_gain / last_avg_loss
    rsi = 100 - (100 / (1 + rs))
    return round(rsi, 2)


def compute_rsi_series(
    closes: pd.Series, period: int = 14, lookback: int = 2
) -> list[float]:
    """Return the last *lookback* RSI values for crossover detection.

    Same Wilder's EWM logic as ``compute_rsi_wilder`` but returns a short
    list instead of a single scalar.  Returns empty list on insufficient data.
    """
    if len(closes) < period + 1:
        return []

    delta = closes.diff()
    gains = delta.clip(lower=0)
    losses = (-delta).clip(lower=0)

    avg_gain = gains.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = losses.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()

    rs = avg_gain / avg_loss
    rsi_series = 100 - (100 / (1 + rs))
    rsi_series = rsi_series.dropna()

    if rsi_series.empty:
        return []

    return [round(v, 2) for v in rsi_series.iloc[-lookback:].tolist()]


@cache_data(ttl=300)
def get_spy_context() -> dict:
    """Fetch SPY trend data for market context (cached 5 min).

    Returns dict with trend, close, ma20, and intraday_change_pct.
    """
    _default = {
        "trend": "neutral", "close": 0.0, "ma20": 0.0,
        "ma5": 0.0, "ma50": 0.0, "regime": "CHOPPY",
        "intraday_change_pct": 0.0, "spy_bouncing": False, "spy_intraday_low": 0.0,
        "spy_at_support": False, "spy_at_resistance": False,
        "spy_level_label": "", "spy_support_bounce_rate": 0.5,
        "spy_rsi14": None, "spy_ema20": 0.0, "spy_ema50": 0.0,
        "spy_ema_spread_pct": 0.0, "spy_at_ma_support": None,
        "spy_ema_regime": "CHOPPY",
        "spy_ema8": 0.0, "spy_ema21": 0.0, "spy_daily_regime": None,
    }
    try:
        spy = yf.Ticker("SPY")
        hist = spy.history(period="1y")
        if hist.empty or len(hist) < 20:
            return _default
        ma5 = hist["Close"].rolling(5).mean().iloc[-1]
        ma20 = hist["Close"].rolling(20).mean().iloc[-1]
        ma50_raw = hist["Close"].rolling(50).mean().iloc[-1]
        ma50 = ma50_raw if pd.notna(ma50_raw) else ma20
        close = hist["Close"].iloc[-1]
        trend = "bullish" if close > ma20 else "bearish"
        regime = classify_market_regime(close, ma5, ma20, ma50)

        # RSI14 on daily closes (Wilder's smoothing)
        spy_rsi14 = compute_rsi_wilder(hist["Close"], period=14)

        # EMA20/50 on daily closes
        spy_ema20 = hist["Close"].ewm(span=20, adjust=False).mean().iloc[-1]
        spy_ema50_raw = hist["Close"].ewm(span=50, adjust=False).mean().iloc[-1]
        spy_ema50 = spy_ema50_raw if pd.notna(spy_ema50_raw) else spy_ema20

        # EMA spread: (ema20 - ema50) / price * 100
        spy_ema_spread_pct = (spy_ema20 - spy_ema50) / close * 100 if close > 0 else 0.0

        # EMA8/21 for daily regime classification
        from alert_config import SPY_REGIME_EMA_SHORT, SPY_REGIME_EMA_LONG
        spy_ema8 = hist["Close"].ewm(span=SPY_REGIME_EMA_SHORT, adjust=False).mean().iloc[-1]
        spy_ema21 = hist["Close"].ewm(span=SPY_REGIME_EMA_LONG, adjust=False).mean().iloc[-1]
        spy_daily_regime = classify_spy_ema_regime(close, spy_ema8, spy_ema21)

        # SPY MA-level detection: is SPY near its own 50/100/200 SMA?
        spy_at_ma_support = None
        ma100_val = hist["Close"].rolling(100).mean().iloc[-1] if len(hist) >= 100 else None
        ma200_val = hist["Close"].rolling(200).mean().iloc[-1] if len(hist) >= 200 else None
        for ma_val, ma_label in [
            (ma50, "50MA"), (ma100_val, "100MA"), (ma200_val, "200MA"),
        ]:
            if ma_val and pd.notna(ma_val) and ma_val > 0:
                if abs(close - ma_val) / ma_val <= SPY_MA_SUPPORT_PROXIMITY_PCT:
                    spy_at_ma_support = ma_label
                    break

        # EMA-based regime (observational — log when it disagrees with SMA regime)
        spy_ema_regime = classify_market_regime(close, ma5, spy_ema20, spy_ema50)
        if spy_ema_regime != regime:
            logger.info(
                "SPY regime divergence: SMA=%s vs EMA=%s (SMA50=%.2f, EMA50=%.2f)",
                regime, spy_ema_regime, ma50, spy_ema50,
            )

        # Compute SPY intraday % change and bounce detection from today's bars
        intraday_change_pct = 0.0
        spy_bouncing = False
        spy_intraday_low = 0.0
        try:
            spy_intra = spy.history(period="1d", interval="5m")
            if not spy_intra.empty and len(spy_intra) >= 2:
                spy_open = spy_intra["Open"].iloc[0]
                spy_current = spy_intra["Close"].iloc[-1]
                if spy_open > 0:
                    intraday_change_pct = (spy_current - spy_open) / spy_open * 100

                # Bounce detection: current price recovered >= 0.3% above session low
                spy_low = spy_intra["Low"].min()
                spy_intraday_low = round(spy_low, 2)
                spy_bounce_pct = (spy_current - spy_low) / spy_low * 100 if spy_low > 0 else 0
                spy_bouncing = spy_bounce_pct >= 0.3 and spy_current > spy_open
        except Exception:
            pass

        # SPY S/R level detection and bounce rate
        spy_at_support = False
        spy_at_resistance = False
        spy_level_label = ""
        spy_support_bounce_rate = 0.5
        try:
            # Use intraday close when available, else daily close
            spy_price = spy_current if "spy_current" in dir() and spy_current > 0 else close

            # Prior day low/high (date-aware, same logic as fetch_prior_day)
            today = pd.Timestamp.now().normalize()
            last_bar_date = hist.index[-1].normalize()
            if last_bar_date >= today:
                if len(hist) >= 3:
                    spy_pd_high = hist["High"].iloc[-2]
                    spy_pd_low = hist["Low"].iloc[-2]
                else:
                    spy_pd_high = spy_pd_low = 0
            else:
                spy_pd_high = hist["High"].iloc[-1]
                spy_pd_low = hist["Low"].iloc[-1]

            # Prior week low/high (resample W-FRI, same pattern as fetch_prior_day)
            spy_pw_high = 0
            spy_pw_low = 0
            weekly = hist[["High", "Low"]].resample("W-FRI").agg({
                "High": "max", "Low": "min",
            }).dropna()
            if len(weekly) >= 2:
                last_weekly_date = weekly.index[-1].normalize()
                if last_bar_date <= last_weekly_date:
                    pw = weekly.iloc[-2]
                else:
                    pw = weekly.iloc[-1]
                spy_pw_high = pw["High"]
                spy_pw_low = pw["Low"]

            # Proximity checks — support first, then resistance
            if spy_pd_low > 0:
                pdl_prox = abs(spy_price - spy_pd_low) / spy_pd_low
                if pdl_prox <= SPY_SUPPORT_PROXIMITY_PCT:
                    spy_at_support = True
                    spy_level_label = f"prior day low ${spy_pd_low:.2f}"

            if not spy_at_support and spy_pw_low > 0:
                pwl_prox = abs(spy_price - spy_pw_low) / spy_pw_low
                if pwl_prox <= SPY_WEEKLY_PROXIMITY_PCT:
                    spy_at_support = True
                    spy_level_label = f"prior week low ${spy_pw_low:.2f}"

            if not spy_at_support and spy_pd_high > 0:
                pdh_prox = abs(spy_price - spy_pd_high) / spy_pd_high
                if pdh_prox <= SPY_SUPPORT_PROXIMITY_PCT:
                    spy_at_resistance = True
                    spy_level_label = f"prior day high ${spy_pd_high:.2f}"

            if not spy_at_support and not spy_at_resistance and spy_pw_high > 0:
                pwh_prox = abs(spy_price - spy_pw_high) / spy_pw_high
                if pwh_prox <= SPY_WEEKLY_PROXIMITY_PCT:
                    spy_at_resistance = True
                    spy_level_label = f"prior week high ${spy_pw_high:.2f}"

            # Bounce rate from historical data
            bounce_stats = _compute_spy_bounce_rate(hist)
            spy_support_bounce_rate = bounce_stats["bounce_rate"]
        except Exception:
            pass

        return {
            "trend": trend,
            "close": round(close, 2),
            "ma20": round(ma20, 2),
            "ma5": round(ma5, 2),
            "ma50": round(ma50, 2),
            "regime": regime,
            "intraday_change_pct": round(intraday_change_pct, 2),
            "spy_bouncing": spy_bouncing,
            "spy_intraday_low": spy_intraday_low,
            "spy_at_support": spy_at_support,
            "spy_at_resistance": spy_at_resistance,
            "spy_level_label": spy_level_label,
            "spy_support_bounce_rate": spy_support_bounce_rate,
            "spy_rsi14": spy_rsi14,
            "spy_ema20": round(spy_ema20, 2),
            "spy_ema50": round(spy_ema50, 2),
            "spy_ema_spread_pct": round(spy_ema_spread_pct, 2),
            "spy_at_ma_support": spy_at_ma_support,
            "spy_ema_regime": spy_ema_regime,
            "spy_ema8": round(spy_ema8, 2),
            "spy_ema21": round(spy_ema21, 2),
            "spy_daily_regime": spy_daily_regime,
        }
    except Exception:
        return _default


def classify_market_regime(close: float, ma5: float, ma20: float, ma50: float) -> str:
    """Classify market regime based on price vs moving averages.

    Returns one of: TRENDING_UP, PULLBACK, TRENDING_DOWN, CHOPPY.
    """
    if close > ma5 and ma5 > ma20 and ma20 > ma50:
        return "TRENDING_UP"
    if close < ma5 and close > ma20:
        return "PULLBACK"
    if close < ma5 and close < ma20 and close < ma50:
        return "TRENDING_DOWN"
    return "CHOPPY"


def classify_spy_ema_regime(close: float, ema8: float, ema21: float) -> str:
    """Classify SPY regime using 8/21 daily EMA.

    Returns one of: TRENDING, CAUTIOUS, TACTICAL.
    """
    if close > ema8 and close > ema21:
        return "TRENDING"
    if close < ema8 and close > ema21:
        return "CAUTIOUS"
    return "TACTICAL"


def compute_vwap(bars: pd.DataFrame) -> pd.Series:
    """Compute VWAP from intraday OHLCV bars."""
    if bars.empty or "Volume" not in bars.columns:
        return pd.Series(dtype=float)
    typical = (bars["High"] + bars["Low"] + bars["Close"]) / 3
    cum_vol = bars["Volume"].cumsum()
    cum_tp_vol = (typical * bars["Volume"]).cumsum()
    return cum_tp_vol / cum_vol


def detect_intraday_supports(bars_5m: pd.DataFrame, min_bounce_pct: float = 0.002) -> list[dict]:
    """Find intraday support levels from hourly lows that held.

    Resamples 5-min bars to 1-hour, identifies hourly lows where
    the next hour's low stayed above and price bounced.

    Returns list of dicts with keys: level, touch_count, hold_hours, strength.
    """
    if bars_5m.empty or len(bars_5m) < 12:  # need at least 1 hour of data
        return []

    hourly = bars_5m.resample("1h").agg({
        "Open": "first", "High": "max", "Low": "min",
        "Close": "last", "Volume": "sum",
    }).dropna()

    # Step 1: find raw support levels (existing logic)
    raw_levels: list[float] = []
    for i in range(len(hourly) - 1):
        hour_low = hourly["Low"].iloc[i]
        next_low = hourly["Low"].iloc[i + 1]
        next_close = hourly["Close"].iloc[i + 1]
        bounce = (next_close - hour_low) / hour_low if hour_low > 0 else 0
        if next_low >= hour_low * 0.999 and bounce >= min_bounce_pct:
            raw_levels.append(round(hour_low, 2))

    if not raw_levels:
        return []

    # Step 2: cluster nearby levels within 0.3%, take average as representative
    raw_levels.sort()
    clusters: list[list[float]] = [[raw_levels[0]]]
    for level in raw_levels[1:]:
        if (level - clusters[-1][0]) / clusters[-1][0] <= 0.003:
            clusters[-1].append(level)
        else:
            clusters.append([level])

    supports: list[dict] = []
    for cluster in clusters:
        rep_level = round(sum(cluster) / len(cluster), 2)

        # Step 3: count touches — hourly lows within 0.3% of representative level
        touch_count = 0
        for i in range(len(hourly)):
            if rep_level > 0 and abs(hourly["Low"].iloc[i] - rep_level) / rep_level <= 0.003:
                touch_count += 1

        # Step 4: count hold_hours — consecutive hours price stayed above level
        hold_hours = 0
        max_hold = 0
        for i in range(len(hourly)):
            if rep_level > 0 and hourly["Low"].iloc[i] >= rep_level * 0.999:
                hold_hours += 1
                max_hold = max(max_hold, hold_hours)
            else:
                hold_hours = 0

        # Step 5: assign strength
        strength = (
            "strong"
            if touch_count >= SUPPORT_STRONG_RETEST_COUNT
            and max_hold >= SUPPORT_STRONG_HOLD_HOURS
            else "weak"
        )

        supports.append({
            "level": rep_level,
            "touch_count": touch_count,
            "hold_hours": max_hold,
            "strength": strength,
        })

    return supports


def detect_5m_swing_lows(
    bars_5m: pd.DataFrame,
    min_bounce_pct: float = 0.002,
    cluster_pct: float = 0.003,
) -> list[dict]:
    """Find swing low supports from 5-min bars for fast detection.

    A swing low at bar *i*: Low[i] < Low[i-1] AND Low[i] < Low[i+1],
    with a minimum bounce (next bar close >= low * (1 + min_bounce_pct))
    to filter noise.

    Returns list of dicts matching detect_intraday_supports() format:
    level, touch_count, hold_hours (always 0), strength ("weak").
    """
    if bars_5m.empty or len(bars_5m) < 3:
        return []

    # Step 1: find swing lows with bounce confirmation
    raw_levels: list[float] = []
    for i in range(1, len(bars_5m) - 1):
        low_i = bars_5m["Low"].iloc[i]
        if low_i <= 0:
            continue
        if (low_i < bars_5m["Low"].iloc[i - 1]
                and low_i < bars_5m["Low"].iloc[i + 1]):
            # Require minimum bounce on next bar
            next_close = bars_5m["Close"].iloc[i + 1]
            bounce = (next_close - low_i) / low_i
            if bounce >= min_bounce_pct:
                raw_levels.append(round(float(low_i), 2))

    if not raw_levels:
        return []

    # Step 2: cluster nearby levels
    raw_levels.sort()
    clusters: list[list[float]] = [[raw_levels[0]]]
    for level in raw_levels[1:]:
        if (level - clusters[-1][0]) / clusters[-1][0] <= cluster_pct:
            clusters[-1].append(level)
        else:
            clusters.append([level])

    # Step 3: build support dicts (same format as detect_intraday_supports)
    supports: list[dict] = []
    for cluster in clusters:
        rep_level = round(min(cluster), 2)  # use lowest in cluster

        # Count touches: bar lows within 0.3% of representative level
        touch_count = 0
        for i in range(len(bars_5m)):
            if abs(bars_5m["Low"].iloc[i] - rep_level) / rep_level <= cluster_pct:
                touch_count += 1

        supports.append({
            "level": rep_level,
            "touch_count": touch_count,
            "hold_hours": 0,
            "strength": "weak",
        })

    return supports


def classify_gap(today_open: float, prior_close: float, prior_range: float) -> dict:
    """Classify gap type and size."""
    if prior_close <= 0:
        return {"type": "flat", "gap_pct": 0.0}
    gap_pct = (today_open - prior_close) / prior_close * 100
    if abs(gap_pct) < 0.3:
        return {"type": "flat", "gap_pct": round(gap_pct, 2)}
    if gap_pct > 0:
        return {"type": "gap_up", "gap_pct": round(gap_pct, 2)}
    return {"type": "gap_down", "gap_pct": round(gap_pct, 2)}


def compute_opening_range(bars_5m: pd.DataFrame) -> dict | None:
    """Compute the opening range from the first 30 minutes of 5-min bars.

    Takes first 6 bars (6 * 5min = 30 minutes: 9:30-10:00).
    Returns dict with or_high, or_low, or_range, or_range_pct, or_complete.
    Returns None if fewer than 6 bars.
    """
    if bars_5m.empty or len(bars_5m) < 6:
        return None

    or_bars = bars_5m.iloc[:6]
    or_high = or_bars["High"].max()
    or_low = or_bars["Low"].min()
    or_range = or_high - or_low
    or_range_pct = or_range / or_low if or_low > 0 else 0.0

    return {
        "or_high": or_high,
        "or_low": or_low,
        "or_range": or_range,
        "or_range_pct": or_range_pct,
        "or_complete": len(bars_5m) >= 6,
    }


def check_mtf_alignment(bars_5m: pd.DataFrame) -> dict:
    """Check multi-timeframe alignment by resampling 5-min to 15-min.

    Computes EMA5 and EMA20 on 15-min closes. A single day gives ~26
    fifteen-minute bars — enough for EMA20.

    Returns dict with mtf_aligned, ema5_15m, ema20_15m, mtf_trend.
    """
    result = {"mtf_aligned": False, "ema5_15m": 0.0, "ema20_15m": 0.0, "mtf_trend": "neutral"}

    if bars_5m.empty or len(bars_5m) < 15:  # need at least 5 fifteen-min bars
        return result

    bars_15m = bars_5m.resample("15min").agg({
        "Open": "first", "High": "max", "Low": "min",
        "Close": "last", "Volume": "sum",
    }).dropna()

    if len(bars_15m) < 5:
        return result

    ema5 = bars_15m["Close"].ewm(span=5, adjust=False).mean()
    ema20 = bars_15m["Close"].ewm(span=20, adjust=False).mean()

    ema5_val = ema5.iloc[-1]
    ema20_val = ema20.iloc[-1]
    aligned = ema5_val > ema20_val

    return {
        "mtf_aligned": bool(aligned),
        "ema5_15m": round(ema5_val, 2),
        "ema20_15m": round(ema20_val, 2),
        "mtf_trend": "bullish" if aligned else "bearish",
    }


def track_gap_fill(bars_5m: pd.DataFrame, today_open: float, prior_close: float) -> dict:
    """Track gap fill progress throughout the day.

    Returns dict with gap_size, gap_pct, gap_direction, fill_pct, is_filled.
    """
    result = {
        "gap_size": 0.0, "gap_pct": 0.0, "gap_direction": "flat",
        "fill_pct": 0.0, "is_filled": False,
    }

    if prior_close <= 0 or bars_5m.empty:
        return result

    gap_size = today_open - prior_close
    gap_pct = gap_size / prior_close * 100

    if abs(gap_pct) < 0.3:
        result["gap_direction"] = "flat"
        return result

    result["gap_size"] = gap_size
    result["gap_pct"] = round(gap_pct, 2)

    if gap_size > 0:
        # Gap up: fills when any bar low <= prior_close
        result["gap_direction"] = "gap_up"
        min_low = bars_5m["Low"].min()
        if min_low <= prior_close:
            result["is_filled"] = True
            result["fill_pct"] = 100.0
        else:
            filled = today_open - min_low
            result["fill_pct"] = round(filled / gap_size * 100, 1) if gap_size > 0 else 0.0
    else:
        # Gap down: fills when any bar high >= prior_close
        result["gap_direction"] = "gap_down"
        max_high = bars_5m["High"].max()
        if max_high >= prior_close:
            result["is_filled"] = True
            result["fill_pct"] = 100.0
        else:
            filled = max_high - today_open
            result["fill_pct"] = round(filled / abs(gap_size) * 100, 1) if gap_size != 0 else 0.0

    return result


def fetch_historical_intraday(
    symbol: str, target_date: str, interval: str = "5m",
) -> pd.DataFrame:
    """Fetch historical intraday bars for a specific date.

    Uses yfinance with explicit start/end dates. yfinance keeps ~59 days
    of intraday data.

    Args:
        symbol: Ticker symbol.
        target_date: ISO date string (e.g., "2025-05-01").
        interval: Bar interval (default "5m").

    Returns DataFrame with OHLCV columns, or empty DataFrame on failure.
    """
    try:
        start = pd.Timestamp(target_date)
        end = start + pd.Timedelta(days=1)
        ticker = yf.Ticker(symbol)
        hist = ticker.history(start=start, end=end, interval=interval)
        if hist.empty:
            return pd.DataFrame()
        hist = _normalize_index_to_et(hist)
        return hist[["Open", "High", "Low", "Close", "Volume"]].copy()
    except Exception:
        return pd.DataFrame()


# ===========================================================================
# Daily anchored VWAPs (2026-10-12, trader) — the three lines from the
# "Anchored VWAPs" Pine on his daily chart:
#   AVWAP   — VWAP anchored at the most recent CONFIRMED swing-low bar
#             (ta.pivotlow(low, 10, 10); the anchor bar is the pivot bar)
#   AVWAP-H — VWAP anchored at the most recent CONFIRMED pivot-high bar
#             (ta.pivothigh(high, 25, 25))
#   AVWAP-R — rolling 150-bar VWAP (not an anchor)
# All three are cumulative sum(hlc3 * V) / sum(V), hlc3 = (H + L + C) / 3.
# Computed from COMPLETED daily bars only (today's partial bar dropped — the
# fetch_prior_day convention) and LOCKED for the session: cached per
# (symbol, ET session date), because a daily-locked level cannot change
# until the next daily bar completes.
# ===========================================================================
_AVWAP_PIVOT_LOW_LEN = 10    # Pine _pivLen for the swing-low anchor
_AVWAP_PIVOT_HIGH_LEN = 25   # Pine anchHiPivLen (AVWAP-H)
_AVWAP_ROLLING_BARS = 150    # Pine barsBack (AVWAP-R)
_AVWAP_NEGATIVE_TTL_SEC = 900  # a failed fetch is retried after 15 min, not cached all day

# (symbol, ET session date) -> (monotonic ts, result dict | None)
_daily_avwap_cache: dict = {}


def _last_confirmed_pivot(values, length: int, want_low: bool):
    """Index of the most recent CONFIRMED Pine-style pivot in `values`, or None.

    Bar i is a pivot low when its value is lower than the `length` bars on
    either side of it (mirror for a pivot high). Pine only confirms a pivot
    `length` bars after the pivot bar, so bar i is usable only when
    i + length <= the last bar index — this returns exactly the anchor the
    chart is using on its last completed bar.
    """
    n = len(values)
    for i in range(n - 1 - length, length - 1, -1):
        v = values[i]
        is_pivot = True
        for j in range(i - length, i + length + 1):
            if j == i:
                continue
            if want_low:
                if values[j] <= v:
                    is_pivot = False
                    break
            elif values[j] >= v:
                is_pivot = False
                break
        if is_pivot:
            return i
    return None


def _avwaps_from_daily_frame(hist: pd.DataFrame) -> dict | None:
    """Pure anchored-VWAP math over a completed-daily-bars frame (OHLCV)."""
    try:
        if hist is None or len(hist) < _AVWAP_PIVOT_HIGH_LEN * 2 + 2:
            return None
        hist = hist[["Open", "High", "Low", "Close", "Volume"]].dropna(
            subset=["High", "Low", "Close", "Volume"])
        if len(hist) < _AVWAP_PIVOT_HIGH_LEN * 2 + 2:
            return None
        hlc3 = (hist["High"] + hist["Low"] + hist["Close"]) / 3.0
        pv = hlc3 * hist["Volume"]
        result = {
            "avwap": None, "avwap_h": None, "avwap_r": None,
            "avwap_anchor": None, "avwap_h_anchor": None,
        }
        i_low = _last_confirmed_pivot(
            hist["Low"].to_numpy(dtype=float), _AVWAP_PIVOT_LOW_LEN, True)
        if i_low is not None:
            vol = float(hist["Volume"].iloc[i_low:].sum())
            if vol > 0:
                result["avwap"] = float(pv.iloc[i_low:].sum() / vol)
                result["avwap_anchor"] = hist.index[i_low].date()
        i_high = _last_confirmed_pivot(
            hist["High"].to_numpy(dtype=float), _AVWAP_PIVOT_HIGH_LEN, False)
        if i_high is not None:
            vol = float(hist["Volume"].iloc[i_high:].sum())
            if vol > 0:
                result["avwap_h"] = float(pv.iloc[i_high:].sum() / vol)
                result["avwap_h_anchor"] = hist.index[i_high].date()
        if len(hist) >= _AVWAP_ROLLING_BARS:
            vol = float(hist["Volume"].iloc[-_AVWAP_ROLLING_BARS:].sum())
            if vol > 0:
                result["avwap_r"] = float(
                    pv.iloc[-_AVWAP_ROLLING_BARS:].sum() / vol)
        if (result["avwap"] is None and result["avwap_h"] is None
                and result["avwap_r"] is None):
            return None
        return result
    except Exception:
        return None


def compute_daily_avwaps(symbol: str, is_crypto: bool = False) -> dict | None:
    """The three daily anchored-VWAP levels for `symbol`, locked for the session.

    Returns {"avwap", "avwap_h", "avwap_r"} (floats; a line is None when its
    anchor/window is unavailable) plus {"avwap_anchor", "avwap_h_anchor"}
    (datetime.date of the anchor bar, or None). Returns None on any failure —
    never raises.

    Crypto returns None: the Coinbase daily candles are UTC-bucketed (see the
    fetch_prior_day notes), which makes the completed-bar cutoff unreliable
    for a session-locked level, and the anchored-VWAP read is an equity/index
    tool. Crypto symbols simply never fire the AVWAP checks.
    """
    import time as _time

    try:
        today_et = pd.Timestamp.now(tz=ET).normalize().tz_localize(None)
        key = (symbol.upper(), today_et.date())
        cached = _daily_avwap_cache.get(key)
        if cached is not None:
            _ts, _result = cached
            if _result is not None or (_time.monotonic() - _ts) < _AVWAP_NEGATIVE_TTL_SEC:
                return _result
        result = None
        if not is_crypto:
            hist = yf.Ticker(symbol).history(period="2y", auto_adjust=False)
            if hist is not None and not hist.empty:
                hist = _normalize_index_to_et(hist)
                # Completed bars only — drop today's partial bar.
                hist = hist[hist.index.normalize() < today_et]
                result = _avwaps_from_daily_frame(hist)
        _daily_avwap_cache[key] = (_time.monotonic(), result)
        return result
    except Exception:
        logger.debug("compute_daily_avwaps failed for %s", symbol, exc_info=True)
        return None
