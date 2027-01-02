"""Phase 5a (2026-04-25) — TradingView webhook ingest endpoint.

Accepts POST `/tv/webhook` from TradingView's alert webhook system. The body
is parsed by `analytics.tv_signal_adapter.payload_to_alert_signal`, then
pushed through the same pipeline as rule-engine alerts:

    1. (optional) IP allowlist for defense-in-depth
    2. Pydantic validation (returns 400 on bad payload — TV does not retry 4xx)
    3. Adapter conversion → AlertSignal
    4. HTF bias gate (Phase 2) — counter-trend LONG/SHORT suppressed
    5. Phase 4a structural targets (T1/T2 capped at PDH/weekly/EMA above entry)
    6. Level-based dedup (30-min window) against the alerts table
    7. Insert Alert row (per matching user) → notifier.notify() → Telegram

Response is 200 fast; TV retries on 5xx, so we swallow internal errors and
log them rather than letting them propagate. Body validation errors return
400 (TV does NOT retry on 4xx).

Behind env flag `TV_WEBHOOK_ENABLED` (default false). Endpoint returns
503 when disabled so a forgotten TV alert can't accidentally fire.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import date, datetime, timedelta
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from alert_config import (
    LEVEL_CONFLUENCE_PCT,
    LEVEL_CONFLUENCE_WINDOW_MIN,
    SYMBOL_SESSION_DEDUP,
    TV_WEBHOOK_ALLOWED_IPS,
    TV_WEBHOOK_ENABLED,
)
from analytics.intraday_rules import AlertType
from analytics.tv_signal_adapter import (
    TVAdapterError,
    payload_to_alert_signal,
)

logger = logging.getLogger("tv_webhook")
router = APIRouter()


# ---------------------------------------------------------------------------
# Confluence twin suppression — when today's open is at PDH/PDL, the
# open-line indicator (`open_reclaimed` / `open_lost`) and the levels-day-vwap
# indicator (`staged_pdh_break` / `staged_pdl_break`) fire on the same bar
# for the same setup. To avoid double-firing Telegram, we track recent fires
# per (symbol, session_date) in memory; whichever twin arrives second gets
# suppressed.
#
# In-memory state is fine here — both twins always arrive within seconds of
# each other (same bar close → same TV webhook batch). Process restart loses
# state, but the 60-min identity dedup on (user, symbol, direction, type)
# still prevents same-alert-type retriggers across restarts.
# ---------------------------------------------------------------------------

_CONFLUENCE_WINDOW = timedelta(minutes=5)
# Key: (symbol, session_date) -> list of (alert_type, fired_at, near_pdh, near_pdl)
_recent_confluence_fires: dict[tuple[str, str], list[tuple[str, datetime, bool, bool]]] = {}


def _prune_confluence(key: tuple[str, str]) -> list[tuple[str, datetime, bool, bool]]:
    """Drop entries older than the confluence window. Returns the live list."""
    now = datetime.utcnow()
    fires = _recent_confluence_fires.get(key, [])
    fires = [t for t in fires if now - t[1] < _CONFLUENCE_WINDOW]
    _recent_confluence_fires[key] = fires
    return fires


def _check_confluence_twin(
    symbol: str,
    session_date: str,
    alert_type: str,
    near_pdh: bool,
    near_pdl: bool,
) -> Optional[str]:
    """Return the twin alert_type if one fired recently and this one should
    be suppressed. None if this alert should proceed normally.

    Twin pairs (within 5 min, same symbol+session):
      • tv_open_reclaimed (near_pdh=true) ↔ tv_staged_pdh_break
      • tv_open_lost      (near_pdl=true) ↔ tv_staged_pdl_break
    """
    fires = _prune_confluence((symbol, session_date))
    if alert_type == "tv_open_reclaimed" and near_pdh:
        for at, _, _, _ in fires:
            if at == "tv_staged_pdh_break":
                return at
    elif alert_type == "tv_staged_pdh_break":
        for at, _, np, _ in fires:
            if at == "tv_open_reclaimed" and np:
                return at
    elif alert_type == "tv_open_lost" and near_pdl:
        for at, _, _, _ in fires:
            if at == "tv_staged_pdl_break":
                return at
    elif alert_type == "tv_staged_pdl_break":
        for at, _, _, npl in fires:
            if at == "tv_open_lost" and npl:
                return at
    return None


def _record_confluence_fire(
    symbol: str,
    session_date: str,
    alert_type: str,
    near_pdh: bool,
    near_pdl: bool,
) -> None:
    """Record this alert in the confluence tracker so a later twin can
    detect it. Only call for alerts that are confluence-eligible (the four
    twin types above). Other alerts can skip this."""
    if alert_type not in (
        "tv_open_reclaimed",
        "tv_open_lost",
        "tv_staged_pdh_break",
        "tv_staged_pdl_break",
    ):
        return
    key = (symbol, session_date)
    _recent_confluence_fires.setdefault(key, []).append(
        (alert_type, datetime.utcnow(), near_pdh, near_pdl)
    )


# ---------------------------------------------------------------------------
# Spec 58 — confluence annotation (2026-05-22)
# ---------------------------------------------------------------------------
# When an entry's support level clusters within CONFLUENCE_BAND_PCT % of
# another support (a second MA, a prior high/low, or a monthly AVWAP), we
# flag the confluence INLINE in the alert message — never as a second alert.
# Pure functions; no I/O. The Pine script passes `nearby_levels` in the
# webhook payload; this module checks them against the entry level.
# Validation examples (2026-05-22):
#   AVGO  — EMA 21 $413.02 confluent with PDL $410.50 (0.61% spread)
#   AAOI  — EMA 21 $171.47 confluent with weekly 21 EMA (~$171, sub-1%)
#   NVDA  — MTD $217.02 NOT confluent with PM $205.10 (5.6% spread, outside band)
# ---------------------------------------------------------------------------

CONFLUENCE_BAND_PCT = 1.0  # % distance within which two levels count as confluent


# ---------------------------------------------------------------------------
# Futures session-window filter (spec 2026-05-24)
# ---------------------------------------------------------------------------
# Globex (CME's electronic session) runs Sun 5pm CT → Fri 4pm CT — 23 hours
# a day. Most overnight fires are algorithmic noise; the actionable window
# for a discretionary trader is roughly European-mature → US RTH close.
#
# Window: 04:00 – 16:00 America/New_York, Monday-Friday only.
#   • 04:00 ET = European session is mature, US pre-market is starting
#   • 16:00 ET = US stock close + futures cool-down
#   • Mon-Fri = no Sunday-night/weekend chop (futures DO trade Sun 5pm CT
#     onwards, but we treat that as outside the practical attention window;
#     can expand later if it proves valuable)
#
# Stocks already self-gate to RTH via Pine alert config. Crypto is left
# 24/7 per user preference (could be added to this list if BTC/ETH overnight
# chop becomes intolerable post-Monday data).
FUTURES_SESSION_SYMBOLS: frozenset[str] = frozenset({
    "ES1!", "NQ1!", "MES1!", "MNQ1!",
})

# RTH gate (2026-08-26) — equities route only during 09:30-16:00 ET. Premarket and
# after-hours fires are persisted with suppressed_reason="outside_rth" and summarised
# in one digest at the open, instead of pinging through the pre/post session.
# SPY/QQQ are exempt: they're the tape every other name is read against, and their
# premarket levels are how the open gets planned. Editable via env (comma-separated).
RTH_EXEMPT_SYMBOLS: frozenset[str] = frozenset(
    s.strip().upper()
    for s in os.getenv("RTH_EXEMPT_SYMBOLS", "SPY,QQQ").split(",")
    if s.strip()
)

# Spec 61 — index/core allow-list EXEMPT from the SPY-below-PDL buy block.
# On a downtrend day (SPY < PDL) we still trust these liquid index levels and
# they're few alerts (vs 40 stocks), so their buys keep flowing while every
# other equity is suppressed. Editable via env (comma-separated).
INDEX_REGIME_ALLOWLIST: frozenset[str] = frozenset(
    s.strip().upper()
    for s in os.getenv("INDEX_REGIME_ALLOWLIST", "SPY,QQQ,IWM,DRAM").split(",")
    if s.strip()
)

# Swing book (2026-06-13) — the daily-close momentum/RSI alerts are SWING trades
# (multi-day holds), a different book from the intraday day-trade entries. The
# SPY-vs-PDL gate is a DAY-TRADE protection (intraday dips get knifed in a weak
# tape); it does NOT apply to a multi-day swing thesis (and gating the oversold
# bounce in a selloff would suppress it exactly when it's best). So these bypass
# the gate entirely — they fire regardless of SPY's intraday PDL state.
SWING_ALERT_TYPES: frozenset[str] = frozenset({
    "tv_rsi_70", "tv_ema_5_20_cross", "tv_rsi_oversold",
})


def _is_swing_alert(alert_type: Optional[str]) -> bool:
    """A SWING entry (multi-day hold) — EXEMPT from the SPY-vs-PDL day-trade gate.
    The daily RSI/EMA momentum rules, PLUS any SLOW-MA bounce — the 50 / 100 / 200,
    EMA *or* SMA (a bounce off any of those is a swing held for days; Burns's
    AMZN-style 200-day bounce → 50-day target). The MA set is 8/21/50/100/200, so
    "50"/"100"/"200" in a bounce type uniquely flags a slow MA (8/21 contain none).
    The fast EMA bounces (8/21) and all level entries stay day-trades and remain
    gated. (Same-bar EMA+SMA bounces on a level collapse to one alert upstream.)"""
    at = (alert_type or "")
    if at in SWING_ALERT_TYPES:
        return True
    if at.startswith("tv_ma_bounce_long_v3") and any(s in at for s in ("50", "100", "200")):
        return True
    return False


def _gate_bypass(alert_type: Optional[str]) -> bool:
    """Alert types that ALWAYS flow even when the SPY 8/21 gate is closed — the
    contrarian/position setups that hold up in a washed-out tape:
      • monthly_rc   — a MONTHLY-level reclaim (rare, major; the MU play)
      • cml_*        — CURRENT-month-low reclaim/held (monthly = long-term/position
                       interest, never gated — user call 2026-06-25)
      • rsi_oversold — the 30-RSI buy zone (deep oversold mean-reversion)
      • 200-MA bounce — a bounce off the 200 EMA/SMA (major moving support)
    Deliberately TIGHTER than _is_swing_alert: weekly_rc, the 50/100 bounces,
    ema_5_20 and rsi_70 are NOT here — a weekly level gets bitten and rarely
    holds in chop, and the rest are momentum that doesn't pay in a flat tape, so
    they stay gated like day-trades (user call 2026-06-24)."""
    at = (alert_type or "").replace("tv_", "")
    if at.startswith("monthly_rc") or at.startswith("monthly_box") or at.startswith("mobo_rch") or at.startswith("cml_") or at.startswith("pml_") or at.startswith("rsi_oversold") or at.startswith("swing_rsi") or at.startswith("weekly_10w") or at.startswith("weekly_30w"):
        return True
    if at.startswith("ma_bounce_long_v3") and ("ema200" in at or "sma200" in at):
        return True
    return False


async def _conviction_strong_buy(db) -> set:
    """Symbols on the latest conviction scan's STRONG-BUY list (analyst-backed),
    cached per-process (30 min). Used to flag alerts on high-conviction names: a
    Pine setup on a Strong-Buy name = strong fundamentals + timing in one signal."""
    from app.cache import cache_get, cache_set
    cached = cache_get("conviction_strong_buy")
    if cached is not None:
        return cached
    out: set = set()
    try:
        from app.models.screener import ScreenerSnapshot
        snap = (await db.execute(
            select(ScreenerSnapshot)
            .where(ScreenerSnapshot.kind == "conviction")
            .order_by(ScreenerSnapshot.captured_at.desc())
            .limit(1)
        )).scalar_one_or_none()
        if snap and snap.entries:
            out = {
                (e.get("symbol") or "").upper()
                for e in snap.entries
                if str(e.get("rec_key", "")).lower() == "strong_buy" and e.get("symbol")
            }
    except Exception:
        out = set()
    cache_set("conviction_strong_buy", out, 1800)
    return out


def spy_pdl_blocks_buy(
    spy_above_pdl: Optional[bool],
    direction: Optional[str],
    symbol: Optional[str],
    allowlist: frozenset = INDEX_REGIME_ALLOWLIST,
) -> bool:
    """Decide whether the SPY-below-PDL gate must SUPPRESS this alert.

    Pure + exhaustively tested so the rule is provable, not assumed. True ⇒
    suppress (don't deliver). The gate only bites when ALL hold:
      • spy_above_pdl is exactly False  — SPY confirmed under its PDL. None
        (field absent / legacy Pine) or True ⇒ never block (fail-open).
      • direction is BUY                — shorts/notices are unaffected.
      • symbol is NOT in the exempt allow-list (default SPY/QQQ/IWM/DRAM; the
        admin can edit it live from Settings, passed in as `allowlist`).
    """
    if spy_above_pdl is not False:
        return False
    if (direction or "").upper() != "BUY":
        return False
    if (symbol or "").upper() in allowlist:
        return False
    return True


def _spy_below_pdl_now() -> Optional[bool]:
    """Is SPY below its prior-day low RIGHT NOW — the BACKEND'S own reading,
    the exact same one that drives the regime banner (cache key 'spy_regime').

    Routing is the backend's decision: the Pine just fires the alert, WE decide
    where it goes — and we already know SPY's PDL state here. Reads the cached
    banner snapshot; computes it on a cache miss (same _compute_spy_regime).
    Returns True/False, or None if market data is unavailable (premarket /
    outage) → fail-open (never block on missing data).
    """
    from app.cache import cache_get, cache_set
    snap = cache_get("spy_regime")
    if snap is None:
        try:
            from api.app.routers.market import _compute_spy_regime
            snap = _compute_spy_regime()
            cache_set("spy_regime", snap, 30)
        except Exception:
            return None
    if not isinstance(snap, dict) or snap.get("status") != "ok":
        return None
    return bool(snap.get("below_pdl"))


def resolve_spy_above_pdl(
    backend_below: Optional[bool], pine_value: Optional[bool]
) -> Optional[bool]:
    """Backend's own below-PDL reading is AUTHORITATIVE for routing (we decide
    where alerts go); the Pine-stamped field is only a fallback when our market
    data is unavailable. Returns the resolved spy_above_pdl (True/False/None)."""
    if backend_below is not None:
        return not backend_below
    return pine_value


# ── SPY-trend long gate (2026-06-09) ──────────────────────────────────────
# When SPY is below EITHER its daily 8-EMA or 21-EMA the broad tape is no longer
# cleanly trending and day-trade longs are mostly traps. Block equity BUY alerts
# except a small exempt set (index + strongest names), editable from Settings.
# Back above BOTH the 8 AND 21 lets longs flow (agreed spec 2026-05-05). Crypto is
# unaffected (it doesn't follow SPY); fail-open on missing data.
SPY_TREND_EXEMPT_DEFAULT: frozenset[str] = frozenset(
    s.strip().upper()
    for s in os.getenv("SPY_TREND_EXEMPT", "SPY,QQQ,DRAM,NVDA").split(",")
    if s.strip()
)


def spy_trend_blocks(
    spy_below_8_21: Optional[bool],
    direction: Optional[str],
    symbol: Optional[str],
    exempt: frozenset = SPY_TREND_EXEMPT_DEFAULT,
    enabled: bool = True,
) -> bool:
    """Decide whether the SPY-trend gate must SUPPRESS this alert. Pure + tested.
    True ⇒ suppress. When SPY is below its 8 OR 21 EMA, the broad tape is
    chop and EVERY alert on a non-exempt symbol — long, short AND notice — is
    suppressed to prevent meaningless alerts in a non-trending market. Only the
    exempt set (default SPY/QQQ/DRAM/NVDA; editable) still alerts, in any form.
    Bites only when ALL hold:
      • enabled is True                 — gate switched on in Settings.
      • spy_below_8_21 is exactly True  — None (data unavailable) / False ⇒
        never block (fail-open).
      • symbol is NOT in the exempt set.
    `direction` is accepted for signature compatibility but NOT used — the gate
    is direction-agnostic (notices are gated too)."""
    if not enabled:
        return False
    if spy_below_8_21 is not True:
        return False
    if (symbol or "").upper() in exempt:
        return False
    return True


# Backward-compat alias — older imports/tests may reference the BUY-only name.
spy_trend_blocks_buy = spy_trend_blocks


def _spy_below_8_21_now() -> Optional[bool]:
    """Backend's SPY 8&21-EMA read (cached, same source as the regime banner).
    None if market data is unavailable → caller fails open."""
    try:
        from api.app.routers.market import _spy_below_8_and_21
        return _spy_below_8_and_21()
    except Exception:
        return None


# ── Crypto regime gate — BTC is the 'index', mirrors the SPY/equity gate ──
# 24/7 market, so it validates the whole gate flow before equity open: when BTC
# is below its prior-day low, ETH/alt buys route to Not-routed; BTC reclaims →
# they flow. BTC itself is EXEMPT (always sends) so you can still trade BTC
# bounces at key levels and monitor the market — same as SPY/QQQ for stocks.
CRYPTO_REGIME_ALLOWLIST: frozenset[str] = frozenset(
    s.strip().upper()
    for s in os.getenv("CRYPTO_REGIME_ALLOWLIST", "BTC-USD").split(",")
    if s.strip()
)


def _is_crypto_symbol(symbol: Optional[str]) -> bool:
    return (symbol or "").upper().endswith("-USD")


# Stock symbol allowlists — EMPTY BY DEFAULT (2026-06-20 beginner-safe cleanup):
# the shipped product carries NO hardcoded stock exceptions, so a new user gets
# nothing on stocks until they enable a type AND add symbols in Settings. Crypto
# is exempt from these gates (fires via its own path), so crypto is unaffected.
# Empty also = the safe fallback on a DB read failure (silence, never a flood).
RC4H_SHORT_DEFAULT: frozenset[str] = frozenset()
GAP_ALWAYS_DEFAULT: frozenset[str] = frozenset()
HTF_SR_DEFAULT: frozenset[str] = frozenset()
SHORT_SYMS_DEFAULT: frozenset[str] = frozenset()
MA_SYMS_DEFAULT: frozenset[str] = frozenset()
RC_SYMS_DEFAULT: frozenset[str] = frozenset()
# staged_orl_held (60m opening-range-low held) is NOISY — fires only for symbols on
# the user-editable orl_always_symbols allowlist (Settings; default index SPY/QQQ/IWM).
ORL_SYMS_DEFAULT: frozenset[str] = frozenset()
# ORB family (orb_break/held/retest/exit — 15m OR + PDH/PDL) is being TRIALED — fires
# only for symbols on the user-editable orb_symbols allowlist (Settings; default
# SPY,QQQ,SOXL,MU). Empty = read-fail fallback (silence, never a flood).
ORB_SYMS_DEFAULT: frozenset[str] = frozenset()

# SWING/LONG-TERM BROADCAST (2026-07-09) — these are rare, high-conviction POSITION setups. They go to
# EVERY user regardless of watchlist membership or per-user type toggle ("swing alerts should propagate
# to all users, even if they didn't enable them in Settings"). Day-trade types stay per-user/per-focus.
# Only the TV-fired swing/long-term rules here; the EOD swing_scan setups already broadcast themselves.
SWING_BROADCAST_TYPES: frozenset[str] = frozenset({
    "weekly_10w_held",       # 10-week MA wick & reclaim
    "weekly_30w_held",       # 30-week MA wick & reclaim
    "monthly_box",           # MoBO — monthly base breakout
})

# Master-universe OPT-IN broadcast (2026-07-17, user). pq_reclaim (a quarterly-level bounce/break) is
# RARE + high-value, so it scans the BROAD master watchlist (bind the PQ pine there) and delivers to
# ANY user who OPTED IN — i.e. enabled the type — REGARDLESS of their personal watchlist. The per-user
# type toggle IS the opt-in. Distinct from SWING_BROADCAST_TYPES: those bypass the toggle but stay
# watchlist-gated; these are the opposite — broadcast to opted-in users, not watchlist-gated.
# fourh_* REMOVED from MASTER_OPTIN 2026-07-26 — the user deleted SOL from their watchlist
# but still got SOL fourh shorts, because MASTER_OPTIN delivers by type-enable regardless of
# watchlist. Watchlist-gate them like normal types (user's standing rule: "if it's not on my
# watchlist, no alert"). They now route via _users_watching + per-user type pref — BTC/ETH stay
# (watched + enabled), SOL drops (not watched). The Pine still fires on the master watchlist.
#
# SWING types ADDED 2026-08-03 (user): "swing should run on the MASTER watchlist — my own watchlist
# is a small set, the master is well curated." The DAY-trade rule (watchlist-gated) is deliberately
# reversed for SWING: bind swing_reclaim.pine to the master watchlist in TV, and these deliver to any
# user who ENABLED the swing type, regardless of their small personal watchlist. Day trades stay
# per-user/per-watchlist; only these longer-hold swing setups broadcast across the curated universe.
_SWING_MASTER_TYPES: frozenset[str] = frozenset({
    # Condensed swing book (2026-08-05): 21 EMA weekly + 200 SMA daily + 30W MA + RSI-30 + 5/20 cross.
    # 50/100 SMA + all breakup/hold retired (too noisy). MASTER_OPTIN = deliver to opted-in users
    # regardless of personal watchlist.
    "swing_8ema_w_reclaim", "swing_21ema_w_reclaim", "swing_sma200_reclaim", "swing_ema200_reclaim", "swing_30w_reclaim", "swing_rsi_30", "ema_5_20_cross",
})
# 5/20 EMA cross — OPTIONAL admin restrictor, EMPTY by default (2026-08-13, user: "all swing fires on
# master"). ema_5_20_cross is a _SWING_MASTER_TYPES broadcast type, so it must reach every opted-in user
# via the master universe like the rest of the swing book — an EMPTY allowlist routes it everywhere (the
# per-user type toggle is the enable). Set EMA_5_20_SYMBOLS to a comma list ONLY to re-clamp it to
# specific liquid names if the choppy-name whipsaws return (same optional-restrictor pattern as
# short_symbols / ma_alert_symbols). Was mega-cap-only 2026-08-05 → 2026-08-13.
_EMA_5_20_SYMBOLS: frozenset[str] = frozenset(
    x.strip().upper() for x in os.getenv("EMA_5_20_SYMBOLS", "").split(",") if x.strip()
)
# Master-universe broadcast RESTORED for the swing book (2026-08-13, user: "all swing fires on master").
# Reverses the 2026-08-06 empty-set (which routed every type per-user watchlist): the longer-hold swing
# setups scan the curated master watchlist in TV and deliver to ANY user who ENABLED the type, regardless
# of their small personal watchlist (the per-user type toggle IS the opt-in). Day-trade types stay
# per-user/per-watchlist — only these swing types broadcast.
MASTER_OPTIN_TYPES: frozenset[str] = _SWING_MASTER_TYPES


def rc4_short_symbol_blocks(symbol: Optional[str], allowlist: frozenset) -> bool:
    """Decide whether the rc_4h SHORT (4h failed-break rejection) must be
    suppressed for this symbol. Pure + tested. True ⇒ suppress. The short is
    OPT-IN per symbol (Settings → 4h RC short; default SPY,DRAM). Unlike the
    multitouch notice, an EMPTY allowlist means NONE — block everything (a
    SHORT is opt-in, so a blank list must never deliver to the whole tape)."""
    if not allowlist:
        return True
    return (symbol or "").upper() not in allowlist


def crypto_pdl_blocks_buy(
    btc_above_pdl: Optional[bool],
    direction: Optional[str],
    symbol: Optional[str],
    allowlist: frozenset = CRYPTO_REGIME_ALLOWLIST,
) -> bool:
    """Crypto twin of spy_pdl_blocks_buy. True ⇒ suppress. Bites only when BTC
    is confirmed below its PDL, the alert is a crypto BUY, and the symbol isn't
    in the exempt allow-list (default BTC-USD; admin-editable). None/True ⇒
    fail-open."""
    if btc_above_pdl is not False:
        return False
    if (direction or "").upper() != "BUY":
        return False
    if not _is_crypto_symbol(symbol):
        return False
    if (symbol or "").upper() in allowlist:
        return False
    return True


def _parse_exempt_syms(s: Optional[str]) -> frozenset:
    """Parse a comma-separated exempt list into an upper-cased frozenset."""
    if not s:
        return frozenset()
    return frozenset(x.strip().upper() for x in s.split(",") if x.strip())


def _btc_below_pdl_now() -> Optional[bool]:
    """Is BTC below its prior-day low right now — same reading as the BTC banner
    (cache key 'btc_regime'), computed on a miss. None if data unavailable."""
    from app.cache import cache_get, cache_set
    snap = cache_get("btc_regime")
    if snap is None:
        try:
            from api.app.routers.market import _compute_btc_regime
            snap = _compute_btc_regime()
            cache_set("btc_regime", snap, 30)
        except Exception:
            return None
    if not isinstance(snap, dict) or snap.get("status") != "ok":
        return None
    return bool(snap.get("below_pdl"))


def _is_crypto_symbol(symbol: str) -> bool:
    """Crypto detection that survives TradingView's ticker format.

    config.CRYPTO_ALERT_SYMBOLS holds yfinance-style tickers ("BTC-USD"), but TV
    posts "BTCUSD" / "BINANCE:BTCUSDT". Matching only the config set would leave a
    24h market silenced by the RTH gate outside 09:30-16:00 — so normalise first
    (drop exchange prefix and separators) and also accept the quote-currency form.
    """
    sym = (symbol or "").upper()
    if not sym:
        return False
    try:
        from config import is_crypto_alert_symbol
        if is_crypto_alert_symbol(sym):
            return True
    except Exception:
        pass
    bare = sym.split(":")[-1].replace("-", "").replace("/", "").replace("_", "")
    try:
        from config import CRYPTO_ALERT_SYMBOLS
        bases = {c.split("-")[0].replace("-", "") for c in CRYPTO_ALERT_SYMBOLS}
    except Exception:
        bases = {"BTC", "ETH"}
    for quote in ("USDT", "USDC", "USD", "PERP"):
        if bare.endswith(quote) and bare[: -len(quote)] in bases:
            return True
    return False


def session_suppress_reason(
    symbol: str,
    now: Optional[datetime] = None,
    allow_premarket: bool = False,
    allow_afterhours: bool = False,
    exempt: Optional[frozenset[str]] = None,
) -> Optional[str]:
    """Why (if at all) this symbol's alert should be suppressed for the clock.

    Returns a suppression reason string, or None to let the alert route.

      • crypto              -> None, always. 24h market, no session to be outside of.
      • futures             -> "outside_session" outside 04:00-16:00 ET Mon-Fri (unchanged).
      • RTH_EXEMPT_SYMBOLS  -> None. SPY/QQQ keep firing pre/post market: they're the
                               tape everything else is read against, and their premarket
                               levels are how the open gets planned.
      • every other equity  -> "outside_rth" outside 09:30-16:00 ET Mon-Fri.

    Equities were meant to self-gate to RTH in the Pine alert config; in practice
    premarket fires still arrive, so the gate is enforced here where it can't be
    bypassed by a chart's extended-hours setting.

    `now` is optional for testability — defaults to current ET time.
    """
    sym = (symbol or "").upper()
    if _is_crypto_symbol(sym):
        return None
    try:
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
    except ImportError:
        return None
    if now is None:
        now = datetime.now(et)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=et)
    now_et = now.astimezone(et)
    weekend = now_et.weekday() >= 5
    if sym in FUTURES_SESSION_SYMBOLS:
        if weekend or now_et.hour < 4 or now_et.hour >= 16:
            return "outside_session"
        return None
    if sym in (RTH_EXEMPT_SYMBOLS if exempt is None else exempt):
        return None
    if weekend:
        return "outside_rth"
    mins = now_et.hour * 60 + now_et.minute
    if mins < 9 * 60 + 30:
        return None if allow_premarket else "outside_rth"
    if mins >= 16 * 60:
        return None if allow_afterhours else "outside_rth"
    return None


def is_outside_session_window(symbol: str, now: Optional[datetime] = None) -> bool:
    """Back-compat boolean wrapper around session_suppress_reason()."""
    return session_suppress_reason(symbol, now) is not None


def _legacy_futures_window(symbol: str, now: Optional[datetime] = None) -> bool:
    """The original futures-only window, kept for reference/tests."""
    if symbol not in FUTURES_SESSION_SYMBOLS:
        return False
    try:
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
    except ImportError:
        # Py < 3.9 fallback — unlikely in our env, but defensive
        return False
    if now is None:
        now = datetime.now(et)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=et)
    now_et = now.astimezone(et)
    # weekday(): Mon=0 … Sun=6
    if now_et.weekday() >= 5:  # Saturday or Sunday
        return True
    return now_et.hour < 4 or now_et.hour >= 16


# The 4h high break (rc_4h_hrec) means different things at different times of day,
# because of WHICH prior-4h-high it breaks. The pine's 4h bars are anchored to the
# RTH open (request.security(tickerid,"240",high[1]) → 09:30–13:30 and 13:30–16:00).
# So:
#   • A MORNING break (09:30–13:30) breaks the PRIOR-SESSION high (yesterday's last 4h)
#     → genuinely new ground, room above. REAL.
#   • An AFTERNOON break (13:30–16:00) only breaks THIS MORNING's high — and most of
#     the day's range is made in the morning, so it's a re-test of the day's likely
#     peak: little room, little follow-through. (Verified 2026-06-30: the 13:35 cluster
#     — every name poking the morning high with ~0% room — went nowhere; MFE <1%, several
#     closed red.) MUTE it.
# So we mute rc_4h_hrec once the morning 4h bar has CLOSED (09:30 + N hours; N=4 → 13:30
# ET, the real boundary). Equities only (crypto is 24/7, no RTH open). Tunable.
_MORNING_ONLY_TYPES: frozenset[str] = frozenset({"rc_4h_hrec"})


def _is_after_morning_window(symbol: str, alert_type_full: str, now: Optional[datetime] = None) -> bool:
    """True if a MORNING-ONLY type (the 4h high break) fires in the AFTERNOON 4h bar
    (at/after 09:30 + N hours; N=4 → 13:30 ET, the morning bar's close) — i.e. it's
    only re-testing the morning high, not breaking the prior session. Equities only;
    crypto + non-morning types return False (no window). Premarket is left alone."""
    base = alert_type_full[3:] if alert_type_full.startswith("tv_") else alert_type_full
    if base not in _MORNING_ONLY_TYPES or _is_crypto_symbol(symbol):
        return False
    try:
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
    except Exception:
        return False
    if now is None:
        now = datetime.now(et)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=et)
    now_et = now.astimezone(et)
    if now_et.weekday() >= 5:        # weekend — RTH window N/A, let other gates handle
        return False
    try:
        hours = float(_envf("V2_HREC_MORNING_HOURS", 4))
    except Exception:
        hours = 4.0
    mins_since_open = (now_et.hour * 60 + now_et.minute) - (9 * 60 + 30)
    return mins_since_open >= hours * 60   # in/after the afternoon 4h bar → mute


def is_basing_chop(
    stage: Optional[str],
    vwap_slope_pct: Optional[float],
) -> bool:
    """Spec 58 (2026-05-24) — pure basing/chop regime detection.

    Returns True iff BOTH signals agree the regime is "WAIT, no edge":
      • stage classifier contains 'BASING' (Pine's day-type machine)
      • |vwap_slope_pct| < 0.3 (VWAP essentially flat — no directional bias)

    Refined 2026-05-24: dropped the `inside_day` requirement after user
    observation that inside-day is too common a flag — many real PDL/PWL
    holds happen on inside days. Inside-day alone isn't noise; only when
    the stage AND the VWAP both say "no momentum" do we suppress.

    Originated from the BTC 2026-05-23 case: 12+ staged_pwl_held alerts
    fired in basing chop over 70 minutes because price kept wicking PWL
    by pennies. The payload already encoded the regime ('STAGE 1: BASING
    — inside range + VWAP flat — WAIT — sweeps only') — we just hadn't
    used it to gate.

    Missing data (Pine pre-spec-58 sending no stage / no vwap_slope) →
    returns False (let alert through, backward compat).
    """
    if not stage or "BASING" not in stage:
        return False
    if vwap_slope_pct is None:
        return False
    if abs(vwap_slope_pct) >= 0.3:
        return False
    return True


def is_uptrend_gate_rejected(
    alert_type: str,
    direction: Optional[str],
    uptrend_pass: Optional[bool],
) -> bool:
    """Spec 58 (FR-001 / FR-003, refined 2026-05-23) — uptrend gate predicate.

    Returns True iff the alert should be rejected for failing the gate.

    Only **MA-based BUY entries** (alert types prefixed `tv_ma_`) are gated
    by `uptrend_pass=False`. Level-based BUYs (PDH/PDL/PWH/PWL/PMH/PML
    reclaim or hold) pass through regardless of MA stack — per the
    refinement, downtrend stocks remain tradeable via levels with the
    overhead MAs acting as targets / resistance.

    Backward-compat: `uptrend_pass=None` (legacy Pine sending no field)
    is treated as "let through" so a Pine rollback doesn't kill delivery.
    """
    if uptrend_pass is not False:
        return False  # legacy (None) or explicit True → pass
    if not alert_type.startswith("tv_ma_"):
        return False  # level-based — refined FR-003, fires in any regime
    if (direction or "").upper() != "BUY":
        return False  # shorts / NOTICEs not in spec-58 scope
    if alert_type.endswith("_short_v3"):
        return False  # belt-and-suspenders against mis-tagged shorts
    return True


def find_confluences(
    entry_level: float, nearby_levels: list[dict]
) -> list[dict]:
    """Return the subset of nearby_levels within CONFLUENCE_BAND_PCT of
    entry_level. The entry's own level (exact value match) is filtered out
    so the EMA 21 alert doesn't list "confluent with EMA 21".

    Each input level is a dict with at least {"value": float, "label": str}
    (and typically "kind": str). The returned list preserves the input shape.
    """
    if not entry_level or not nearby_levels:
        return []
    band = abs(entry_level) * (CONFLUENCE_BAND_PCT / 100.0)
    out: list[dict] = []
    for lvl in nearby_levels:
        v = lvl.get("value") if isinstance(lvl, dict) else None
        if v is None:
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if v == float(entry_level):
            continue  # the entry's own level
        if abs(v - float(entry_level)) <= band:
            out.append(lvl)
    return out


def format_confluence_annotation(confluences: list[dict]) -> str:
    """Render the confluence list as a single-line annotation. Returns ""
    when empty (caller appends nothing). Example output:
        Confluence: PDL ($410.50), MTD AVWAP ($420.92)
    """
    if not confluences:
        return ""
    parts: list[str] = []
    for c in confluences:
        label = c.get("label") or c.get("kind") or "level"
        try:
            value = float(c.get("value"))
        except (TypeError, ValueError):
            continue
        parts.append(f"{label} (${value:.2f})")
    if not parts:
        return ""
    return "Confluence: " + ", ".join(parts)


# ---------------------------------------------------------------------------
# Cross-level confluence dedup (2026-05-16)
# ---------------------------------------------------------------------------
# When a level alert fires on a symbol, suppress any same-side level alert
# that arrives within LEVEL_CONFLUENCE_WINDOW_MIN minutes AND within
# LEVEL_CONFLUENCE_PCT % of the first alert's entry price.
#
# Side detection: alert_type containing _pdh_/_pwh_/_pmh_ → "high" (resistance
# events); _pdl_/_pwl_/_pml_ → "low" (support events). First-fires-wins.
#
# Key: (symbol, side) where side ∈ {"high", "low"}
# Value: list of (alert_type, entry_price, fired_at)
#
# Example (MSTR Friday): PDL $174.64 reclaim @ entry $175.28 fires first.
# 30 min later PWL $175.72 reclaim @ entry $176 arrives — within 1% of $175.28
# AND within 30 min — suppressed. EOD report still logs the suppression for
# audit ("PDL reclaim delivered · PWL reclaim stacked-suppressed").
# ---------------------------------------------------------------------------

_recent_level_fires: dict[
    tuple[str, str],
    list[tuple[str, float, datetime]],
] = {}


def _level_side(alert_type: str) -> Optional[str]:
    """Return 'high' for *h_break/rejection/failed_short, 'low' for
    *l_reclaim/break. None for non-level alerts (open-line, MA, VWAP,
    proximity NOTICEs, hold/wick_reclaim which fire per-level already)."""
    if not alert_type.startswith("tv_staged_"):
        return None
    # tv_staged_pdh_break / tv_staged_pwh_break / tv_staged_pmh_break / *_rejection / *_failed_short
    if "_pdh_" in alert_type or "_pwh_" in alert_type or "_pmh_" in alert_type:
        return "high"
    if "_pdl_" in alert_type or "_pwl_" in alert_type or "_pml_" in alert_type:
        return "low"
    return None


def _check_level_confluence(
    symbol: str,
    side: str,
    entry: float,
    alert_type: str,
) -> Optional[dict]:
    """If a prior same-side level alert fired on this symbol within the
    confluence window AND within the proximity %, return suppression info.
    None means this alert should proceed normally."""
    if entry is None or entry == 0:
        return None
    key = (symbol, side)
    now = datetime.utcnow()
    window = timedelta(minutes=LEVEL_CONFLUENCE_WINDOW_MIN)
    pct = LEVEL_CONFLUENCE_PCT / 100.0

    fires = _recent_level_fires.get(key, [])
    # Prune expired
    fires = [(at, ep, t) for (at, ep, t) in fires if now - t < window]
    _recent_level_fires[key] = fires

    for prior_type, prior_entry, prior_time in fires:
        if prior_entry == 0 or prior_type == alert_type:
            continue  # identity dedup handles same-type re-fires
        if abs(entry - prior_entry) / prior_entry > pct:
            continue  # too far apart price-wise
        return {
            "winner_type": prior_type,
            "winner_entry": prior_entry,
            "winner_time": prior_time,
            "spread_pct": abs(entry - prior_entry) / prior_entry * 100.0,
        }
    return None


def _record_level_fire(
    symbol: str,
    side: Optional[str],
    entry: float,
    alert_type: str,
) -> None:
    """Track this level-alert fire so later same-side alerts on the same
    symbol can dedup against it."""
    if side is None or entry is None or entry == 0:
        return
    key = (symbol, side)
    _recent_level_fires.setdefault(key, []).append(
        (alert_type, entry, datetime.utcnow())
    )


# ---------------------------------------------------------------------------
# Spec 60 — generic same-bar confluence collapser. Existing twin
# (_check_confluence_twin) handles open-line + level pairs; level confluence
# (_check_level_confluence) handles same-side level pairs. This NEW
# collapser handles the residual case: different rule families firing on
# the same symbol within 10 min (e.g., PDH break + VWAP reclaim + MA
# bounce all triggering on the same breakout candle). First-fires-wins;
# later alerts persisted unrouted with suppressed_reason=
# "confluence_collapsed:<prior_type>" so EOD review still shows them.
# Env-tunable. Default 10 min window matches Pine bar interval.
# ---------------------------------------------------------------------------

_same_bar_fires: dict[str, list[tuple[str, datetime]]] = {}  # symbol → [(type, time)]

# Info/NOTICE alert types are EXEMPT from the entry collapser. The collapser
# exists to fold ENTRY rules that fire on one breakout candle (PDH break + VWAP
# reclaim + MA bounce) into a single alert. The info alerts are context — a level
# cross, a gap fill, a weekly/4h reversal — not entries on a shared candle, so
# they must never be folded into (nor suppress) a staged entry. Without this,
# turning an info type ON makes it WORSE than OFF: ON it enters the routed
# pipeline and gets confluence_collapsed into a nearby entry → invisible.
_COLLAPSE_EXEMPT_BASE: frozenset[str] = frozenset({
    "gap_zone", "weekly_stage", "rc_4h",
    # PDL/PDH reclaim -- KEY structural levels the user must ALWAYS see (2026-07-24:
    # "pdl reclaim and pdh reclaim should never be deduped, these are key levels").
    # Never fold a daily-level reclaim into a same-bar MA/EMA bounce.
    "pdl_held", "pdh_held",
    # LAST-4H EXPERIMENT (2026-08-28) — the two-line read off yesterday's FINAL 4h candle. Kept out
    # of the collapser AND out of _FOURH_TYPES on purpose: folded into either one, its fires would be
    # absorbed by prior_4h_two_candles' six-level alerts on the same (symbol, direction) anchor and
    # the experiment would have no numbers of its own. Isolated = evaluable. The pine already fires
    # once per level per direction per day, so there's no self-spam to dedup.
    "last4h_long", "last4h_short",
})

# RC VALIDATION types (daily/weekly/monthly undercut-and-reclaim) are FULLY isolated from the
# entry pipeline (user 2026-07-24: "we don't want whatever is happening in day or swing to affect
# this RC signal"). They must neither be collapsed/deduped BY a day/swing alert nor suppress one —
# clean, standalone data for validation. So they're exempt from BOTH the same-bar collapser and the
# entry dedup below. The pine already fires each RC level once per day, so there's no self-spam.
_RC_VALIDATION_TYPES: frozenset[str] = frozenset({"daily_rc", "weekly_rc", "monthly_rc"})
# 4H day-trade method — same isolation as RC validation (collapse-exempt + entry-dedup None) so every
# 15m-close reaction is captured for analysis (2026-07-25). MASTER-optin; bind the pine on 15m.
_FOURH_TYPES: frozenset[str] = frozenset({"fourh_reclaim", "fourh_reject", "fourh_breakup", "fourh_breakdn", "fourh_ema_reclaim", "fourh_ema_reject", "fourh_ema_breakup", "fourh_ema_breakdn", "fourh_ma200_reclaim",
    # Structural-level day reclaims (weekly-low / monthly-low / prior-2-day-low) — 2026-08-05. They JOIN
    # the fourh DB-anchored day stream so a 4H reclaim + these compete as ONE (symbol,BUY) anchor: the
    # LOWEST entry wins, worse ones suppressed (user: "if we send a 4h reclaim the lowest entry takes
    # priority, others suppressed"). Long-only, so the fourh SHORT-cap branch never applies to them.
    "day_weekly_reclaim", "day_monthly_reclaim", "day_pdlow_reclaim"})


# TBA types — NEVER deduped (trader, 2026-10-27: "we should never suppress any
# TBA signals — these are the core of what we trade"). A TBA breakout is the core
# entry signal: a 30m close through a LOCKED daily base top. On 2026-10-26 the
# swing one-entry anchor folded TSLA's breakout @392.79 into the 200-EMA reclaim
# that fired ~15 min earlier @392.20 (suppressed_reason=dedup_confluence:392.2)
# and the trade never reached the user. TBA types are exempt from EVERY dedup in
# this module — the same-bar collapser, the entry-time dedup (swing anchor /
# confluence / cooldown / chase), anchor seeding, and the per-user identity
# dedup + daily fire cap — and they never seed an anchor that could suppress a
# later signal. The Pine fires once per bar-close cross, so there is no
# self-spam to dedup. Rule enablement still applies: the per-type toggle
# (_filter_users_by_type_pref) stays the sole on/off gate.
#
# SMA support types (swing_sma8/21/50_support) joined this set 2026-10-28
# (trader): the TBA Pine's support family is routed alongside the scanner's
# ma_bounce types for a head-to-head evaluation, and the eval runs with NO
# dedup so the comparison is clean — same treatment as TBA. The Pine fires
# once per support test (its test state must clear before re-firing), so
# there is no self-spam to dedup here either.
_TBA_TYPES: frozenset[str] = frozenset({"swing_tba_breakout", "swing_sma8_support", "swing_sma21_support", "swing_sma50_support", "swing_pdl_reclaim", "swing_pdh_breakout", "swing_pwl_reclaim", "swing_pwh_breakout", "swing_pwh_breakout_retest", "swing_pml_reclaim", "swing_pmh_breakout", "swing_pmh_breakout_retest", "swing_pdh_reclaim", "swing_pwh_reclaim", "swing_pmh_reclaim", "swing_pdh_failed_break", "swing_pdl_failed_break", "swing_pwh_failed_break", "swing_pwl_failed_break", "swing_pmh_failed_break", "swing_pml_failed_break", "swing_sma21_reclaim", "swing_sma50_reclaim", "swing_sma21_failed_break", "swing_sma50_failed_break"})

# Pine-target types (trader, 2027-01-01) — for these, the Pine script
# (TBA-2027 v2027.01.01.12+) computes its own targets: T1 = first
# structural level at or beyond 2R, T2 = the next level up. When the
# payload carries target_1, Phase 4a must NOT overwrite the pair just
# because target_2 is empty — the desk ladder produced fantasy targets
# (ETH entry 1617 → T1 2448) that buried the Pine's. Phase 4a still
# fills targets when the Pine sent none.
_PINE_TARGET_TYPES: frozenset[str] = frozenset({"swing_tba_breakout", "swing_former_tba_breakout", "swing_past_tba_breakout", "swing_inner_tba_breakout", "swing_sma21_support", "swing_sma50_support", "swing_sma21_reclaim", "swing_sma50_reclaim"})


def _is_tba_type(alert_type_full: str) -> bool:
    base = alert_type_full[3:] if alert_type_full.startswith("tv_") else alert_type_full
    return base in _TBA_TYPES


def _is_collapse_exempt(alert_type_full: str) -> bool:
    base = alert_type_full[3:] if alert_type_full.startswith("tv_") else alert_type_full
    # rc_4h split into rc_4h_long/short/hrec (2026-06-22) — all stay collapse-exempt.
    return base in _COLLAPSE_EXEMPT_BASE or base in _RC_VALIDATION_TYPES or base in _FOURH_TYPES or base in _TBA_TYPES or base.startswith("rc_4h")


def _check_same_bar_collapse(
    symbol: str, alert_type_full: str
) -> Optional[dict]:
    """Look for any OTHER rule that fired for this symbol within the
    collapse window. Returns prior fire info if found."""
    if os.environ.get("V2_SAME_BAR_COLLAPSE_ENABLED", "true").lower() in ("0", "false", "no"):
        return None
    # Info/NOTICE alerts are never collapsed — they're context, not entries.
    if _is_collapse_exempt(alert_type_full):
        return None
    try:
        win_min = int(_envf("V2_SAME_BAR_COLLAPSE_MIN", 10))
    except Exception:
        win_min = 10
    now = datetime.utcnow()
    window = timedelta(minutes=win_min)
    fires = _same_bar_fires.get(symbol, [])
    # Prune expired
    fires = [(t_at, t_time) for (t_at, t_time) in fires if now - t_time < window]
    _same_bar_fires[symbol] = fires
    for prior_type, prior_time in fires:
        if prior_type == alert_type_full:
            continue  # identity dedup handles same-type re-fires
        if _is_collapse_exempt(prior_type):
            continue  # an info alert never collapses an entry
        return {
            "prior_type": prior_type,
            "prior_time": prior_time,
            "minutes_ago": (now - prior_time).total_seconds() / 60.0,
        }
    return None


def _record_same_bar_fire(symbol: str, alert_type_full: str) -> None:
    """Track this fire for the generic same-bar collapser."""
    if _is_collapse_exempt(alert_type_full):
        return  # info alerts never participate in the entry collapser
    _same_bar_fires.setdefault(symbol, []).append(
        (alert_type_full, datetime.utcnow())
    )


# ---------------------------------------------------------------------------
# Spec 67 — PRICE-LEVEL + time dedup ("one alert per price level per name").
# The unit of an alert is a PRICE LEVEL, not a type. Two gates, ANDed, decide
# whether a candidate FIRES:
#   • TIME — ≥ 30 min since the last fire on this name (collapses the same-instant
#     burst: ALAB 407 + 396 + 396 at 9:35 → one, even at different prices).
#   • PRICE — a genuinely NEW lower level: entry must be > the band BELOW the
#     anchor (lowest price alerted today). At/above it = a chase or a same-price
#     twin → drop (INTC 125.50 folds into the 125.41 weekly).
# Drop if EITHER gate fails. In one line: "fire on a new lower level, at most
# once per 30 min." This lets a user enable EVERY alert type without flooding —
# alert count tracks distinct price LEVELS, not types × touches.
#
# PRICE-LEVEL types (weekly/monthly/daily level reclaims, MA-week, box) ALWAYS
# fire AND SEED the anchor — so a same-price day-trade twin folds into them
# (confluence, not a second card). MOMENTUM types (rsi/ema-cross) always fire and
# DON'T seed (a different signal axis, not a price level). Day-trade + MA are the
# only types that can be DROPPED. State is in-memory per (symbol, direction),
# reset per session. Suppressed rows are persisted with reason + the anchor they
# lost to (FR4/FR6/FR8 — label-forward, never overwrite).
# ---------------------------------------------------------------------------

# PRICE-LEVEL types — always fire, but SEED the price anchor (so a same-price
# day-trade twin folds into them as confluence rather than stacking a 2nd card).
_PRICE_LEVEL_TYPES: frozenset[str] = frozenset({
    # weekly_rc / monthly_rc REMOVED here 2026-07-24 — they're now the RC-VALIDATION types, fully
    # isolated (see _RC_VALIDATION_TYPES). Keeping them here would seed the shared anchor and let an
    # RC fire suppress a later day/swing entry, which the user explicitly does NOT want.
    "cml_held", "cml_reclaim", "pml_held",
    "staged_pwl_held", "staged_pml_held",
    "weekly_10w_held", "weekly_10w_reclaim", "weekly_30w_held", "weekly_30w_reclaim",
    "monthly_box", "mobo_rch",
})
# MOMENTUM types — always fire, do NOT seed the price anchor (not a price level).
_MOMENTUM_EXEMPT: frozenset[str] = frozenset({
    "rsi_oversold", "rsi_70", "swing_rsi_30", "ema_5_20_cross",
})
# NEVER-DEDUP levels -- the daily PDL/PDH reclaims are KEY structural levels the user
# must always be aware of (2026-07-24). Exempt from the cooldown/chase/confluence
# entry-time gates AND the same-bar collapser (see _COLLAPSE_EXEMPT_BASE). Unlike
# momentum they STILL seed the anchor, so a same-PRICE MA/day twin folds UNDER the
# level (confluence) instead of stacking a second card -- the level stays primary.
_NEVER_DEDUP_LEVELS: frozenset[str] = frozenset({"pdl_held", "pdh_held"})

# (symbol, direction) -> {"session": str, "best": float, "last": datetime}
_entry_dedup_state: dict[tuple[str, str, str], dict] = {}  # (symbol, direction, day|swing bucket)

# LEVEL-KEYED dedup for fourh (user 2026-07-27, option A) — key on the 4H LEVEL parsed from the
# alert note, NOT the entry price: chop at a level prints entries across a wide band (NBIS 182→188
# all reacting to 186.41), so a price band misses them; the level is the invariant. ONE alert per
# (symbol, direction, level) per V2_FOURH_LEVEL_COOLDOWN_MIN (120) — a long AND a short can each
# fire once per 2h at a level; subsequents are SUPPRESSED (dedup_level_2h) but still PERSISTED for
# later review. Levels are frozen per session, so an exact float key is stable.
# key = (symbol, DIRECTION, level) -> {"session": str, "at": datetime}
_level_dedup_state: dict[tuple[str, str, float], dict] = {}

# ── Day-boundary wipe ──────────────────────────────────────────────────────────
# _entry_dedup_state (+ the confluence tracker) is PROCESS-GLOBAL in-memory, and the
# webhook process runs for DAYS without restarting. The per-key soft reset only clears a
# key when a fire for THAT key reaches the record step, so a symbol that doesn't fire on a
# given day keeps yesterday's prices in memory — and a later reclaim gets suppressed
# against a stale/phantom anchor (confirmed 2026-07-02: SPY killed against a June-30 price,
# WLFC against its exact June-29 price, 9 names in one day). Hard-wipe the whole pile the
# first time we see a new session_date so the anchor set can NEVER span more than today.
_dedup_state_day: Optional[str] = None
# Per-symbol DAY position — the 60-min cooldown + direction lock (user 2026-08-06). Keyed (symbol,'day')
# -> {session, dir('long'|'short'), stop, last}. A stock can't be long AND short at once; price ranging
# at stacked 4h levels was firing both on one bar.
_day_pos: dict[tuple, dict] = {}
def _wipe_dedup_state_on_new_day(session_date: str) -> None:
    global _dedup_state_day
    if _dedup_state_day != session_date:
        _entry_dedup_state.clear()
        _day_pos.clear()
        _recent_confluence_fires.clear()
        _level_dedup_state.clear()
        _dedup_state_day = session_date
        logger.info("TV dedup: new session %s — cleared in-memory dedup/confluence anchor state", session_date)


def _dedup_base(alert_type_full: str) -> str:
    return alert_type_full[3:] if alert_type_full.startswith("tv_") else alert_type_full


def _is_price_level(alert_type_full: str) -> bool:
    return _dedup_base(alert_type_full) in _PRICE_LEVEL_TYPES


def _is_entry_dedupable(alert_type_full: str) -> bool:
    """True for the day-trade + MA-bounce entries that the gates can DROP. MA is
    explicitly IN (user: 'those ma alerts also same'); price-LEVEL and MOMENTUM
    types are not droppable (they always fire)."""
    base = _dedup_base(alert_type_full)
    if base.startswith("ma_bounce_long_v3"):
        return True
    # RC validation types are fully isolated — never dedupable, never seed the anchor.
    # TBA types likewise (trader, 2026-10-27; see _TBA_TYPES).
    return base not in _PRICE_LEVEL_TYPES and base not in _MOMENTUM_EXEMPT and base not in _RC_VALIDATION_TYPES and base not in _TBA_TYPES


def _seeds_anchor(alert_type_full: str) -> bool:
    """Participates in the price anchor: price-LEVEL types + droppable day-trade/MA.
    Momentum (rsi/ema-cross) does NOT seed — it's not a price level."""
    return _is_price_level(alert_type_full) or _is_entry_dedupable(alert_type_full)


_FOURH_LEVEL_RE = re.compile(r"(?:thru|at|of)\s+(-?[0-9]+(?:\.[0-9]+)?)")


def _parse_fourh_level(note: Optional[str]) -> Optional[float]:
    """The 4H level a reaction fired at, parsed from the pine note ('break-down thru 737.30',
    'reject at 742.16', 'reclaim of 737.30'). This — not the entry close — is the fourh dedup key:
    the level is frozen per session while the entry drifts across the chop."""
    if not note:
        return None
    m = _FOURH_LEVEL_RE.search(note)
    if not m:
        return None
    try:
        return round(float(m.group(1)), 4)
    except Exception:
        return None


def _dedup_style_bucket(alert_type_full: str) -> str:
    """Coarse DAY-vs-SWING bucket for the entry-dedup key so day-trade fires and swing fires never
    cross-suppress each other (user 2026-08-03: a 4h day reclaim was killing NBIS's 100-SMA SWING
    reclaim as 'chase' — "day signals shouldn't interfere with swing signals in suppress/cooldown").
    Day + Gap-and-go share the 'day' bucket; Swing + Long-hold share the 'swing' bucket. fourh reads
    its own DB anchor (already fourh-only), so this mainly isolates the shared in-memory anchor."""
    try:
        from analytics.exit_plan import trade_style as _ts
        return "day" if _ts(alert_type_full) in ("Day", "Gap-and-go") else "swing"
    except Exception:
        return "day"


def _record_day_pos(symbol: str, direction: str, entry: Optional[float], stop,
                    alert_type_full: str, session_date: str) -> None:
    """Record the active DAY position for the 60-min cooldown + direction lock (user 2026-08-06)."""
    if _dedup_style_bucket(alert_type_full) != "day":
        return
    _sym = (symbol or "").upper()
    _isL = (direction or "").upper() in ("BUY", "LONG")
    _st = None
    try:
        _st = float(stop) if stop is not None and str(stop) != "" else None
    except Exception:
        _st = None
    _day_pos[(_sym, "day")] = {"session": session_date, "dir": "long" if _isL else "short",
                               "stop": _st, "last": datetime.utcnow()}


def _short_has_confluence(entry: Optional[float], nearby_levels: Optional[str]) -> bool:
    """A day SHORT only fires at a STRUCTURAL level (user 2026-08-06): entry within a band of a
    PDH/PDL/PWH/PWL/PMH/PML from the pine's nearby_levels CSV ("kind|value|label,..."). No CSV or
    no structural level nearby -> not confluent -> the short is dropped."""
    if entry is None or entry <= 0 or not nearby_levels:
        return False
    try:
        band = float(_envf("V2_SHORT_CONFLUENCE_PCT", 0.6)) / 100.0
    except Exception:
        band = 0.006
    for part in str(nearby_levels).split(","):
        seg = part.split("|")
        if len(seg) >= 3 and seg[0].strip() == "day":
            lbl = seg[2].strip().upper()
            if any(k in lbl for k in ("PDH", "PDL", "PWH", "PWL", "PMH", "PML")):
                try:
                    lv = float(seg[1])
                    if lv > 0 and abs(entry - lv) / lv <= band:
                        return True
                except Exception:
                    pass
    return False


def _check_entry_time_dedup(
    symbol: str, direction: str, entry: Optional[float],
    alert_type_full: str, session_date: str, note: Optional[str] = None,
    db_state: Optional[dict] = None, nearby_levels: Optional[str] = None,
) -> Optional[dict]:
    """Suppression info, or None to fire. Three drop reasons:
      • `dedup_confluence` — SAME price as a level already alerted this session
        (within the band). Applies to ANY type (level OR day-trade) → one card per
        price (AMD PWL + Weekly @ 502.61 → one). The first fire at a price keeps
        the card; later same-price twins merge in.
      • `dedup_cooldown` — < 30 min since the last fire (same-instant burst).
      • `dedup_chase`    — not a new lower level (within/above the anchor band).
    MOMENTUM types always fire (no price level). Read-only — caller records a kept fire."""
    if os.environ.get("V2_ENTRY_DEDUP_ENABLED", "true").lower() in ("0", "false", "no"):
        return None
    # TBA breakouts always fire — never folded into the swing anchor, the day
    # maze, or any other gate in this function (trader, 2026-10-27; see _TBA_TYPES).
    if _is_tba_type(alert_type_full):
        return None
    base = _dedup_base(alert_type_full)
    # SWING = ONE entry per symbol+direction per SESSION: the LOWEST price. The first swing fires; a
    # later swing fires ONLY if strictly LOWER (a better entry) than the day's best; higher/same is
    # suppressed. NO time cooldown. ALL swing types share this ONE anchor (sma/fv/smz reclaims + rsi-30
    # + 5/20 cross), so a 200-SMA reclaim already sent kills a later 100-SMA / RSI / cross at a higher
    # price. Only a better/lower entry sends another. (user 2026-08-03) Handled here, before the
    # momentum-exempt / day-trade maze below (so momentum swings obey it too).
    # EXCEPTION: the 5/20 EMA cross is a NEW momentum trigger, not a worse re-entry of the same swing —
    # it stays always-fire (falls through to _MOMENTUM_EXEMPT), never gated by the reclaim anchor
    # (user 2026-08-03). Everything else in the swing bucket obeys the one-lowest-entry rule.
    if _dedup_style_bucket(alert_type_full) == "swing" and not base.startswith("ema_5_20"):
        if entry is None or entry <= 0:
            return None
        _sw = _entry_dedup_state.get((symbol, (direction or "").upper(), "swing"))
        if not _sw or _sw.get("session") != session_date:
            return None  # first swing of the session -> fire (the best entry so far)
        try:
            _band = float(_envf("V2_ENTRY_DEDUP_BAND_PCT", 0.3)) / 100.0
        except Exception:
            _band = 0.003
        for _lv in _sw.get("levels", []):
            if _lv > 0 and abs(entry - _lv) / _lv <= _band:
                return {"reason": "dedup_confluence", "anchor": _lv}
        _long = (direction or "").upper() in ("BUY", "LONG")
        _better = entry < _sw["best"] * (1.0 - _band) if _long else entry > _sw["best"] * (1.0 + _band)
        if not _better:
            return {"reason": "dedup_swing_worse", "anchor": _sw["best"]}
        return None
    # ── DAY-BUCKET direction awareness (user 2026-08-06) — before the per-direction anchor maze:
    #   (1) ONE alert per symbol per HOUR, any direction (kills the 09:45 same-bar long+short spam).
    #   (2) DIRECTION LOCK — the opposite side is blocked until the ACTIVE side's STOP is breached by
    #       price (a long stays THE trade until it fails; only then can a short fire).
    #   (3) SHORTS need STRUCTURAL confluence — the level must sit on a PDH/PDL/PWH/PWL/PMH/PML.
    if _dedup_style_bucket(alert_type_full) == "day":
        _sym = (symbol or "").upper()
        _isL = (direction or "").upper() in ("BUY", "LONG")
        if not _isL and base not in ("staged_pdl_break", "staged_pdh_rejection") and not _short_has_confluence(entry, nearby_levels):
            return {"reason": "short_no_confluence", "anchor": entry}  # staged_pdl/pdh ARE structural — exempt
        _pos = _day_pos.get((_sym, "day"))
        if _pos and _pos.get("session") == session_date:
            _now = datetime.utcnow()
            try:
                _cd = float(_envf("V2_DAY_SYMBOL_COOLDOWN_MIN", 60))
            except Exception:
                _cd = 60.0
            if _now - _pos["last"] < timedelta(minutes=_cd):
                return {"reason": "dedup_symbol_cooldown", "anchor": _pos.get("stop")}
            _activeL = _pos.get("dir") == "long"
            if _isL != _activeL:
                _st = _pos.get("stop")
                if _st is not None and entry is not None and entry > 0:
                    _breached = (entry <= _st) if _activeL else (entry >= _st)
                    if not _breached:
                        return {"reason": "dedup_dir_locked", "anchor": _st}
    if base in _MOMENTUM_EXEMPT:
        return None  # momentum: always fire, never merged (different signal axis)
    if base in _NEVER_DEDUP_LEVELS:
        return None  # PDL/PDH reclaim -- key structural level, always fire (user 2026-07-24)
    if base in _RC_VALIDATION_TYPES:
        return None  # RC validation: fully isolated from day/swing dedup — clean standalone data
    # fourh_* now go THROUGH entry-time dedup (2026-07-26, user: "not deduped so flooding") —
    # confluence-merge same price + 30min cooldown + chase gate stops the same-level repeats.
    is_level = _is_price_level(alert_type_full)
    if not (is_level or _is_entry_dedupable(alert_type_full)):
        return None  # safety — unknown/exempt type
    if entry is None or entry <= 0:
        return None  # no price to dedup on → let it through
    # fourh uses the SAME proven entry-based dedup as day/swing (user 2026-07-27, "the day/swing
    # dedup is solid"): confluence-merge + 2h cooldown + chase, keyed on ENTRY PRICE — which every
    # alert always sends. No note-parsing / level-keying (that depended on a `note` the stale alert
    # snapshots don't send, which is what broke it). Robust; no rebind dependency.
    # KEY includes the DAY/SWING bucket → a day-trade fire and a swing fire on the same symbol+dir
    # keep SEPARATE anchors and never cross-suppress (user 2026-08-03).
    key = (symbol, (direction or "").upper(), _dedup_style_bucket(alert_type_full))
    # fourh sources its anchor from the DB (restart-proof — see _db_dedup_state); other types keep
    # the in-memory dict. db_state is None when there's no prior delivered fourh alert = first fire.
    st = db_state if base in _FOURH_TYPES else _entry_dedup_state.get(key)
    if not st or st.get("session") != session_date:
        return None  # first fire this session → the card at this price
    # SHORT = up to N per symbol per day (user 2026-07-29, was 1 in #874). A genuinely better/later
    # short — e.g. a PDH-confluence reject hours after an early break-down — can still fire, but only
    # after passing the SAME confluence + 2h cooldown + chase gates below (so it's a distinct, higher
    # setup, not same-move noise). st["levels"] = today's DELIVERED shorts; cap the count at N.
    if base in _FOURH_TYPES and (direction or "").upper() in ("SHORT", "SELL"):
        # Only SPY (index allowlist) may get a 2nd short/day; every OTHER name is capped at 1
        # (user 2026-08-02: "only spy should get more than 1 short"). Before this, the cap of 2
        # applied to every symbol, so AVGO/PYPL/SNDK etc. each got 2 shorts on 07-31.
        _multi = frozenset(s.strip().upper() for s in _envf("V2_MULTI_SHORT_SYMS", "SPY").split(",") if s.strip())
        max_shorts = 2 if (symbol or "").upper() in _multi else 1
        if len(st.get("levels", [])) >= max_shorts:
            return {"reason": "dedup_short_cap", "anchor": st.get("best", 0.0)}
        # else fall through to confluence + cooldown + chase — the 2nd short must clear all three
    try:
        band = float(_envf("V2_ENTRY_DEDUP_BAND_PCT", 0.3)) / 100.0
    except Exception:
        band = 0.003
    # CONFLUENCE MERGE — same price as any already-alerted level (any type) → one card.
    # fourh_* INCLUDED again (2026-07-27): entry-based, same as day/swing — a same-price repeat
    # folds into the first card at that price.
    for lvl in st.get("levels", []):
        if lvl > 0 and abs(entry - lvl) / lvl <= band:
            return {"reason": "dedup_confluence", "anchor": lvl}
    # LEVEL exemption REMOVED 2026-07-18 (user, NVDA 07-17 review: SMA-100 bounce fired at
    # 199.24, then the weekly reclaim fired at 200.63 ten minutes later — a WORSE entry on
    # the same move). Levels now pass the same cooldown + chase gates as MA/day-trade:
    # only a same-price merge or a genuinely LOWER entry (for longs) fires.
    # DAY-TRADE / MA — the two gates
    is_long = (direction or "").upper() in ("BUY", "LONG")
    # fourh uses a 2h cooldown (a 4H structure takes ~half a candle to resolve — re-arm sooner and
    # you fire mid-move); other types keep 30 min. V2_FOURH_COOLDOWN_MIN tunes it.
    try:
        cooldown_min = float(_envf("V2_FOURH_COOLDOWN_MIN", 120)) if base in _FOURH_TYPES else float(_envf("V2_ENTRY_DEDUP_COOLDOWN_MIN", 30))
    except Exception:
        cooldown_min = 120.0 if base in _FOURH_TYPES else 30.0
    now = datetime.utcnow()
    if now - st["last"] < timedelta(minutes=cooldown_min):
        return {"reason": "dedup_cooldown", "anchor": st["best"]}
    # CHASE — fourh_* INCLUDED again (2026-07-27): a same-direction reaction that isn't a BETTER
    # entry than the anchor is the leg continuing (sequential short lower / long higher) → drop; a
    # short re-fires only HIGHER (retest after the level breaches), a long only LOWER.
    if is_long:
        new_level = entry < st["best"] * (1.0 - band)
    else:
        new_level = entry > st["best"] * (1.0 + band)
    if not new_level:
        return {"reason": "dedup_chase", "anchor": st["best"]}
    return None


def _record_entry_time_fire(
    symbol: str, direction: str, entry: Optional[float],
    alert_type_full: str, session_date: str, note: Optional[str] = None,
) -> None:
    """Record a KEPT fire — append the price to the session's level set, ratchet the
    anchor, reset the timer. Price-LEVEL + day-trade/MA seed; momentum never seeds."""
    # TBA fires never seed any anchor (trader, 2026-10-27; see _TBA_TYPES) — a
    # delivered breakout must not suppress a later swing entry at the same price.
    if _is_tba_type(alert_type_full):
        return
    # SWING seeds its OWN anchor for ANY swing fire (incl. momentum types that don't _seeds_anchor),
    # ratcheting to the LOWEST price for longs so the next swing chases DOWN from it (user 2026-08-03).
    if _dedup_style_bucket(alert_type_full) == "swing" and not _dedup_base(alert_type_full).startswith("ema_5_20"):
        if entry is None or entry <= 0:
            return
        _swk = (symbol, (direction or "").upper(), "swing")
        _swlong = (direction or "").upper() in ("BUY", "LONG")
        _swp = float(entry)
        _sws = _entry_dedup_state.get(_swk)
        if not _sws or _sws.get("session") != session_date:
            _entry_dedup_state[_swk] = {"session": session_date, "best": _swp, "last": datetime.utcnow(), "levels": [_swp]}
        else:
            _sws.setdefault("levels", []).append(_swp)
            _sws["best"] = min(_sws["best"], _swp) if _swlong else max(_sws["best"], _swp)
            _sws["last"] = datetime.utcnow()
        return
    if entry is None or entry <= 0 or not _seeds_anchor(alert_type_full):
        return
    key = (symbol, (direction or "").upper(), _dedup_style_bucket(alert_type_full))
    is_long = (direction or "").upper() in ("BUY", "LONG")
    now = datetime.utcnow()
    p = float(entry)
    st = _entry_dedup_state.get(key)
    if not st or st.get("session") != session_date:
        _entry_dedup_state[key] = {"session": session_date, "best": p, "last": now, "levels": [p]}
    else:
        st.setdefault("levels", []).append(p)
        st["best"] = min(st["best"], p) if is_long else max(st["best"], p)
        st["last"] = now


async def _db_dedup_state(symbol: str, direction: str, session_date: str):
    """Rebuild the entry-dedup anchor from PERSISTED (delivered) fourh alerts so it SURVIVES process
    restarts. The in-memory _entry_dedup_state dict is wiped on every deploy/restart, which let
    same-level shorts re-fire hours apart (user 2026-07-28: "not a single ETH dedup" — dedup worked
    within an uptime window, leaked across every restart). Returns {session,best,last,levels} over
    today's DELIVERED same-symbol+direction fourh + day-reclaim alerts, or None (→ first fire). created_at is naive
    UTC in the DB, matching datetime.utcnow(). On any DB error, returns None (falls back to firing)."""
    from app.database import async_session_factory
    from sqlalchemy import text as _t
    d = (direction or "").upper()
    dirs = ["SHORT", "SELL"] if d in ("SHORT", "SELL") else ["BUY", "LONG"]
    is_long = d in ("BUY", "LONG")
    try:
        async with async_session_factory() as _db:
            rows = (await _db.execute(_t(
                "SELECT entry, created_at FROM alerts "
                "WHERE symbol = :sym AND upper(direction) IN (:d1, :d2) "
                "AND (alert_type LIKE 'tv_fourh%' OR alert_type LIKE 'tv_day_%') AND suppressed_reason IS NULL "  # +day_* structural reclaims share the anchor (2026-08-05)
                "AND session_date = :sess AND entry IS NOT NULL"
            ), {"sym": symbol, "d1": dirs[0], "d2": dirs[1], "sess": session_date})).all()
    except Exception as e:  # noqa: BLE001
        logger.warning("db dedup state query failed (%s) — in-memory fallback", e)
        return None
    entries = [float(r[0]) for r in rows if r[0] is not None]
    if not entries:
        return None
    return {"session": session_date, "best": (min(entries) if is_long else max(entries)),
            "last": max(r[1] for r in rows), "levels": entries}


# ---------------------------------------------------------------------------
# Pydantic schema — matches the JSON template in pine_scripts/.
# ---------------------------------------------------------------------------


class TVWebhookPayload(BaseModel):
    """Schema TradingView Pine Script alerts must POST to /tv/webhook.

    Required: symbol, price, rule, direction.
    Optional: exchange, interval, high, low, volume, entry, stop,
              target_1, target_2, fired_at.
    """

    symbol: str = Field(..., min_length=1, max_length=30)
    price: str = Field(..., description="String per TV's payload format")
    rule: str = Field(..., min_length=1, max_length=80)
    direction: str = Field(default="NOTICE")
    exchange: Optional[str] = ""
    interval: Optional[str] = ""
    high: Optional[str] = None
    low: Optional[str] = None
    volume: Optional[str] = None
    entry: Optional[str] = None
    stop: Optional[str] = None
    target_1: Optional[str] = None
    target_2: Optional[str] = None
    target_1_label: Optional[str] = None
    target_2_label: Optional[str] = None
    fired_at: Optional[str] = None
    # Staged indicator extras — drive Telegram formatting for TV-native alerts
    stage: Optional[str] = None
    vwap: Optional[str] = None
    vwap_slope_pct: Optional[str] = None
    above_vwap: Optional[str] = None
    ma_tag: Optional[str] = None
    # v2 Pine order-flow extras (volume confirmation + CVD divergence)
    volume_ratio: Optional[str] = None
    cvd_delta: Optional[str] = None
    cvd_diverging: Optional[str] = None
    # 2026-05-05 Pine batch (C1 + C2): gap-and-go context + weekly levels.
    # Strings per TV's payload format. Telegram template work to surface
    # these is deferred — fields are accepted now so they're available
    # downstream when the formatter is updated.
    gap_context: Optional[str] = None
    pwh: Optional[str] = None
    pwl: Optional[str] = None
    # 2026-05-06: confluence_count = number of timeframe levels (PDH/PWH/PMH
    # or PDL/PWL/PML) stacked within 1% of the broken/reclaimed level.
    # 1 = single-level event, 2 = two stacked, 3 = full confluence.
    # Higher count = stronger institutional memory at that price = bigger
    # conviction for execution.
    confluence_count: Optional[str] = None
    # 2026-05-13: open-line confluence flags. `near_pdh` = today_open within
    # 0.3% of PDH (gap-up scenario where open_reclaimed and staged_pdh_break
    # fire on the same setup). `near_pdl` = today_open within 0.3% of PDL.
    # Used by twin-alert suppression — see _check_confluence_twin().
    near_pdh: Optional[str] = None
    near_pdl: Optional[str] = None
    # 2026-05-14: inside_day = today_open is between yesterday's PDH and PDL
    # (no gap). Inside days tend to range — triage agent uses this to
    # degrade conviction since directional setups have lower hit rate.
    inside_day: Optional[str] = None
    today_open: Optional[str] = None
    # 2026-07-18: nearby_levels — the pine's full S/R stack as a "kind|value|label,..."
    # CSV (PDH/PDL, PWH/PWL, PMH/PML + the daily EMA/SMA ladder). Feeds the Day-type
    # target picker (T1 = nearest clustered level/EMA in the trade direction — every
    # overhead MA/EMA and PDH/PDL IS the resistance a bounce trades into) and the
    # confluence check. Absent on older pine snapshots → picker skips, fallback targets.
    nearby_levels: Optional[str] = None
    # 2026-07-27: the pine's human note ("4H break-down thru 737.30 · invalid on ..."). Captured so
    # the LEVEL-keyed fourh dedup can parse which 4H level the reaction fired at (see _parse_fourh_level).
    note: Optional[str] = None


# ---------------------------------------------------------------------------
# Alert Quality v2 — pipeline-side gates (spec 60-alert-quality-v2)
# ---------------------------------------------------------------------------
# All thresholds env-tunable so we can iterate without redeploys. Defaults
# come straight from today's CSV analysis. The principle: every rule has
# a slope gate (threshold differs by trade thesis: positive for continuation,
# non-freefall for support reversal). Volume floors are asymmetric — tighter
# for continuation rules, looser for level-defense rules where structural
# stop limits downside.

def _envf(name: str, default: float) -> float:
    """Read a float env var with a default fallback."""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# Volume floors — alert_type suffix (after 'tv_') → minimum volume_ratio.
# Resistance-side and continuation rules require real participation.
# Support-side rules have lower floors because tight structural stop
# already limits loss.
def _volume_floor(alert_type_full: str) -> float:
    name = alert_type_full.replace("tv_", "", 1)
    # Continuation family — pullback, MA bounce. (FR-001, FR-017)
    if name == "pullback_long" or name.startswith("ma_bounce_long_v3"):
        return _envf("V2_VOL_FLOOR_PULLBACK", 1.2)
    # Resistance break (P2b — once Pine emits these). Already gated in Pine
    # logic; soft floor here as defense in depth.
    if name.startswith("staged_") and "_break" in name:
        return _envf("V2_VOL_FLOOR_BREAK", 2.0)
    # Gap-and-go (P2c — Pine work). Soft floor in pipeline.
    if name == "gap_up_continuation_long":
        return _envf("V2_VOL_FLOOR_GAP", 1.5)
    # AVWAP-family defense (P2.6, FR-013) — soft floor.
    if "_avwap_held" in name:
        return _envf("V2_VOL_FLOOR_AVWAP_HELD", 1.0)
    # Former-resistance defense from above (PDH/PWH/PMH held).
    if name in ("staged_pdh_held", "staged_pwh_held", "staged_pmh_held"):
        return _envf("V2_VOL_FLOOR_HIGH_HELD", 1.2)
    # Support defense from above (PDL/PWL/PML held). Lower floor — level
    # IS the risk control (FR-018).
    if name in ("staged_pdl_held", "staged_pwl_held", "staged_pml_held"):
        return _envf("V2_VOL_FLOOR_LOW_HELD", 0.8)
    # Proximity bounce — same family as low_held. Buyers stepped in BEFORE
    # the level test, so volume can be modest. Loose floor; let grade label it.
    if name in ("staged_pdl_proximity", "staged_pwl_proximity"):
        return _envf("V2_VOL_FLOOR_LOW_PROX", 0.3)
    # Support recovery (PDL/PWL/PML reclaim) — LOOSENED 2026-06-01 per
    # founder request: at support, both volume and VWAP slope can be weak
    # (the nature of a quiet bounce). Previously 1.0× floor was dropping
    # legitimate support bounces. Grading (A/B/C) still labels quality so
    # the user can triage in-feed without delivery being silently gated.
    # Env-overridable to re-tighten when noise becomes an issue.
    if name in ("staged_pdl_reclaim", "staged_pwl_reclaim", "staged_pml_reclaim"):
        return _envf("V2_VOL_FLOOR_LOW_RECLAIM", 0.3)
    # Prior-high reclaim (PDH/PWH/PMH) — 2026-06-01. Continuation setup:
    # gap above the high, retest, reclaim. Volume usually solid on these
    # because the gap-up days already have heat, so the floor is tighter
    # than the low-side reclaim. Tunable.
    if name in ("staged_pdh_reclaim", "staged_pwh_reclaim", "staged_pmh_reclaim"):
        return _envf("V2_VOL_FLOOR_HIGH_RECLAIM", 1.0)
    # Unknown / NOTICE — don't gate.
    return 0.0


# Slope thresholds — per trade thesis. Continuation = positive; reversal
# (low-side defense) = non-freefall floor. Master tuning knob.
def _slope_min(alert_type_full: str) -> Optional[float]:
    name = alert_type_full.replace("tv_", "", 1)
    # Continuation rules — slope must be positive.
    if name == "pullback_long" or name.startswith("ma_bounce_long_v3"):
        return _envf("V2_SLOPE_MIN_CONTINUATION", 0.05)
    if name.startswith("staged_") and "_break" in name:
        return _envf("V2_SLOPE_MIN_BREAK", 0.05)
    if name == "gap_up_continuation_long":
        return _envf("V2_SLOPE_MIN_GAP", 0.05)
    if "_avwap_held" in name:
        return _envf("V2_SLOPE_MIN_AVWAP", 0.05)
    if name in ("staged_pdh_held", "staged_pwh_held", "staged_pmh_held"):
        return _envf("V2_SLOPE_MIN_HIGH_HELD", 0.05)
    # Reversal — support defense. Inverted floor (slope can be negative,
    # just not freefall). (FR-018)
    if name in ("staged_pdl_held", "staged_pwl_held", "staged_pml_held"):
        return _envf("V2_SLOPE_MIN_LOW_HELD", -0.5)
    # Proximity bounce — slope can be very negative since the bounce starts
    # near the bottom of the pullback (VWAP hasn't turned yet).
    if name in ("staged_pdl_proximity", "staged_pwl_proximity"):
        return _envf("V2_SLOPE_MIN_LOW_PROX", -1.0)
    # Support recovery — LOOSENED 2026-06-01 per founder request. At
    # support, slope often weak even on legitimate bounces (buyers just
    # stepping in, momentum hasn't built yet). Previous -0.3 floor was
    # silently dropping reclaim alerts with mildly negative slope.
    # Env-overridable to re-tighten later if noise becomes an issue.
    if name in ("staged_pdl_reclaim", "staged_pwl_reclaim", "staged_pml_reclaim"):
        return _envf("V2_SLOPE_MIN_LOW_RECLAIM", -1.0)
    # Prior-high reclaim — continuation setup. After a gap-up retest,
    # slope is usually still positive going into the reclaim. Floor mirrors
    # the break family.
    if name in ("staged_pdh_reclaim", "staged_pwh_reclaim", "staged_pmh_reclaim"):
        return _envf("V2_SLOPE_MIN_HIGH_RECLAIM", 0.0)
    # Unknown — don't gate on slope.
    return None


def _v2_quality_suppress(sig, alert_type_full: str) -> bool:
    """Return True when the alert fails v2 quality gates and should be
    persisted-but-not-delivered. False if it passes (or if the rule type
    doesn't have v2 gates configured, or the necessary fields are absent
    in the payload — we fail OPEN so missing data doesn't kill legitimate
    fires while Pine catches up to emit new fields).

    Master kill switch: set V2_QUALITY_GATE_ENABLED=false to disable.
    """
    if os.environ.get("V2_QUALITY_GATE_ENABLED", "true").lower() in ("0", "false", "no"):
        return False

    # Volume gate
    vr = getattr(sig, "_tv_volume_ratio", None)
    floor_v = _volume_floor(alert_type_full)
    if vr is not None and floor_v > 0 and float(vr) < floor_v:
        return True

    # Slope gate — skip when the payload doesn't carry slope (e.g., today's
    # pullback_long is missing it until Pine update FR-005). Don't fail
    # closed in that case — let the volume floor do the work alone.
    slope = getattr(sig, "_tv_vwap_slope_pct", None)
    floor_s = _slope_min(alert_type_full)
    if slope is not None and floor_s is not None and float(slope) < floor_s:
        return True

    return False


# ---------------------------------------------------------------------------
# IP allowlist helper (off by default).
# ---------------------------------------------------------------------------


def _is_allowed_ip(client_ip: str) -> bool:
    """Return True when allowlist is empty (off) or client_ip is on it."""
    if not TV_WEBHOOK_ALLOWED_IPS:
        return True
    allowed = {ip.strip() for ip in TV_WEBHOOK_ALLOWED_IPS.split(",") if ip.strip()}
    return client_ip in allowed


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


@router.post("/webhook")
async def tv_webhook(
    payload: TVWebhookPayload,
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    """Ingest a TradingView alert and route it through the alerting pipeline.

    FAST RESPONSE (2026-05-20): TradingView times the webhook out at ~3s.
    The heavy pipeline — fetch_prior_day (yfinance), dedup, DB persist,
    Telegram notify — used to run synchronously here and routinely blew past
    3s under alert bursts, so TV marked deliveries "failed — timed out" and
    the alert was lost before reaching the backend. Now the handler only does
    the fast bits (validate, IP check, adapter parse) and hands the rest to a
    background task that runs AFTER the 200 is sent.

    Returns 200 on accepted, 400 on bad payload, 403 on disallowed IP,
    503 when feature is disabled.
    """
    if not TV_WEBHOOK_ENABLED:
        # 503 because the route is wired but not active. Differentiates from
        # a missing route (404) for easier debugging.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TV webhook ingest is disabled (set TV_WEBHOOK_ENABLED=true)",
        )

    client_ip = request.client.host if request.client else "unknown"
    if not _is_allowed_ip(client_ip):
        logger.warning("TV webhook: denied IP %s (allowlist active)", client_ip)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="source IP not allowed",
        )

    try:
        sig = payload_to_alert_signal(payload.model_dump())
    except TVAdapterError as e:
        logger.warning("TV webhook: bad payload from %s — %s", client_ip, e)
        raise HTTPException(status_code=400, detail=str(e)) from e

    logger.info(
        "TV webhook accepted: symbol=%s rule=%s direction=%s price=%.4f from=%s",
        sig.symbol, getattr(sig, "_tv_rule", "?"),
        sig.direction, float(sig.price), client_ip,
    )

    # Heavy pipeline runs AFTER the response is sent — keeps the webhook fast
    # so TradingView never times out. See _dispatch_background.
    background_tasks.add_task(_dispatch_background, sig)
    return {"accepted": True, "queued": True}


async def _dispatch_background(sig) -> None:
    """Background wrapper around _dispatch_signal. The HTTP 200 is already
    sent by the time this runs, so any error is logged, never raised — there
    is no response left to attach it to."""
    try:
        await _dispatch_signal(sig)
    except Exception as _e:
        logger.exception(
            "TV webhook: background dispatch failed for %s",
            getattr(sig, "symbol", "?"),
        )
        # DIAGNOSTIC (2026-07-09): the dispatcher swallows the error, so a routing bug (e.g. the
        # long-standing orb_reclaim silent drop) is invisible in prod. Persist symbol/rule/exception
        # + traceback to webhook_errors so it can be queried. Best-effort; never re-raises.
        try:
            import traceback as _tb
            from app.database import async_session_factory as _asf
            from sqlalchemy import text as _text
            async with _asf() as _edb:
                await _edb.execute(_text(
                    "CREATE TABLE IF NOT EXISTS webhook_errors (id serial primary key, symbol text, "
                    "rule text, err text, tb text, at timestamp default now())"))
                await _edb.execute(
                    _text("INSERT INTO webhook_errors (symbol, rule, err, tb) VALUES (:s,:r,:e,:t)"),
                    {"s": str(getattr(sig, "symbol", "?"))[:40],
                     "r": str(getattr(sig, "rule", None) or getattr(sig, "alert_type", "?"))[:60],
                     "e": str(_e)[:400], "t": _tb.format_exc()[:2500]})
                await _edb.commit()
        except Exception:
            pass


async def _dispatch_signal(sig) -> dict[str, Any]:
    """Apply HTF gate + structural targets + level dedup, then persist + notify.

    Pipeline mirrors api/app/background/monitor.py epilogue (Phase 1–4) but
    operates on a single signal from a single source rather than the full
    poll loop. Same DB tables, same notifier, same dedup semantics.
    """
    from app.database import async_session_factory  # local import to avoid cycle
    from app.models.alert import Alert
    from app.models.user import User
    from analytics.htf_bias import (
        HTFBias,
        compute_htf_bias,
        confluence_score,
    )
    from analytics.intraday_data import (
        fetch_intraday,
        fetch_intraday_crypto,
        fetch_prior_day,
    )
    from analytics.intraday_rules import _targets_for_long, _targets_for_short
    from config import is_crypto_alert_symbol

    is_crypto = is_crypto_alert_symbol(sig.symbol)

    # 1. Pull prior_day for structural target computation.
    # fetch_prior_day is a synchronous yfinance call (1-5s). Run it in a
    # worker thread so it doesn't block the event loop — otherwise one
    # background dispatch would stall every other webhook's response during
    # a burst and re-trip TradingView's timeout.
    try:
        prior_day = await asyncio.to_thread(
            fetch_prior_day, sig.symbol, is_crypto=is_crypto
        )
    except Exception:
        logger.exception("TV webhook: fetch_prior_day failed for %s", sig.symbol)
        prior_day = None

    # 2. HTF bias / confluence — RULE-ENGINE concept. Skipped for TV alerts:
    # the user is moving away from rule-engine logic. TV signals are driven
    # purely by what the Pine script emits (stage, VWAP slope). Adding HTF
    # confluence here would mix paradigms.
    bias = HTFBias()  # neutral default — passed through but not surfaced in Telegram

    direction = (sig.direction or "").upper()

    # 2b. Routing gate — A1 (SPY 8/21 long-bias suppresses non-SPY shorts) +
    # A2 (SPY shorts only ACTION on whitelist; others → NOTICE). LONG and
    # NOTICE alerts pass through unchanged.
    deliver, downgrade = await _route_alert(sig)
    if not deliver:
        logger.info(
            "TV routing: SUPPRESSED %s/%s rule=%s (long-bias mode, non-SPY short)",
            sig.symbol, sig.direction, getattr(sig, "_tv_rule", "?"),
        )
        return {"dispatched": False, "reason": "routing_suppressed_long_bias"}
    if downgrade:
        logger.info(
            "TV routing: DOWNGRADED %s/%s rule=%s → %s",
            sig.symbol, sig.direction, getattr(sig, "_tv_rule", "?"), downgrade,
        )
        sig.direction = downgrade
        direction = downgrade  # keep local var in sync for downstream branches

    # 3. Phase 4a structural targets if Pine Script didn't supply them.
    # Staged Pine always supplies entry/stop/T1/T2, so this only fills gaps
    # for older Pine scripts or non-staged rules.
    # DAY-style trades (reclaim_long, ORL/ORH plays, rc_4h, levels) target the nearest
    # LEVELS, not a daily-ATR floor — for a tight intraday stop the ATR floor shoves the
    # target past the real walls (SMH 630.80 → fantasy 665.92/701.05 = 5R/10R instead of
    # ORH/PWH). atr_floor=False keeps targets level-driven (1R/2R floors). Swing/Long/Gap
    # keep the ATR floor (a wide structural target is correct for a multi-day hold).
    from analytics.exit_plan import trade_style as _ts
    # NB: alert_type_full isn't computed until further down — use the bare rule off the
    # signal (trade_style strips "tv_" anyway, so Day/not-Day is identical). Referencing
    # alert_type_full here was an UnboundLocalError that threw on EVERY alert → silent
    # total ingestion outage (#469 regression, fixed 2026-06-26).
    _atr_floor = _ts(getattr(sig, "_tv_rule", "") or "") != "Day"
    _pine_targets = (getattr(sig, "_tv_rule", "") or "") in _PINE_TARGET_TYPES and bool(sig.target_1)
    if direction in ("BUY", "LONG") and sig.entry and not _pine_targets and not (sig.target_1 and sig.target_2):
        stop = sig.stop if sig.stop else round(sig.entry * 0.995, 2)
        sig.stop = stop
        t1, t2 = _targets_for_long(sig.entry, stop, prior_day, atr_floor=_atr_floor)
        sig.target_1, sig.target_2 = t1, t2
    elif direction == "SHORT" and sig.entry and not _pine_targets and not (sig.target_1 and sig.target_2):
        stop = sig.stop if sig.stop else round(sig.entry * 1.005, 2)
        sig.stop = stop
        t1, t2 = _targets_for_short(sig.entry, stop, prior_day, atr_floor=_atr_floor)
        sig.target_1, sig.target_2 = t1, t2

    # 4. Stamp confluence score (Phase 2) — kept for non-TV consumers, but
    # the Telegram formatter ignores it on TV alerts (see _format_tv_body).
    sig._confluence_score = confluence_score(direction, bias)

    # 5. Persist + notify per user. Mirrors api/app/background/monitor.py:857
    # — each user gets their own Alert row AND their own Telegram delivery
    # via user.telegram_chat_id. The broadcast `notify()` doesn't work
    # because TELEGRAM_CHAT_ID env var isn't set on Railway in favor of
    # per-user IDs in the DB.
    persisted = 0
    notified = 0
    session_date = date.today().isoformat()
    _wipe_dedup_state_on_new_day(session_date)   # kill yesterday's in-memory anchor pile
    # Identity dedup keys on (user, symbol, direction, alert_type) where
    # alert_type carries the MA tag. Default window 60 min (was 4hrs).
    #
    # Pine v3 state machine was stripped 2026-05-04 — all qualifying bars
    # now fire alert(). Backend dedup is the sole rate-limiter, so the
    # window has to balance "catch genuine multi-cross events" against
    # "don't spam on chop". 60 min lets a long bounce + short rejection
    # an hour apart both fire, while a same-direction repeat 30 min later
    # gets suppressed. Tune here without redeploying Pine.
    #
    # Per-alert-type overrides:
    #   tv_open_reclaimed → 90 min. Pine re-arms after fire so a true
    #   second lose-reclaim cycle later in the session can fire — 90-min
    #   window collapses chop while letting distinct legs through.

    # Build alert_type with MA-tag suffix so each MA is its own dedup key.
    # ma_tag "100E" -> "_ema100", "8E21E" -> "_ema8_ema21", "" -> "".
    # Computed once per signal — same across all subscribed users.
    rule_name = getattr(sig, "_tv_rule", "webhook")
    alert_type_full = f"tv_{rule_name}{_ma_tag_to_suffix(getattr(sig, '_tv_ma_tag', ''))}"[:100]

    # Legacy rc_4h → split remap (2026-06-22). The rc_4h pine split into
    # rc_4h_long/short/hrec, but pines still emitting the combined "rc_4h" rule (alert
    # not recreated yet) would be an unknown type. Map by direction + note so the user's
    # CURRENT pine routes under the split toggles — no re-paste needed.
    if alert_type_full == "tv_rc_4h":
        _dir = (sig.direction or "").upper()
        if _dir in ("SHORT", "SELL"):
            alert_type_full = "tv_rc_4h_short"
        elif "RC-H" in (sig.message or ""):
            alert_type_full = "tv_rc_4h_hrec"
        else:
            alert_type_full = "tv_rc_4h_long"

    # CML (current-month low) alerts RETIRED entirely (2026-07-02, user request): early in a
    # calendar month the current-month low collapses onto the prior-day low (redundant + shows
    # the same level twice), and the value is meaningless until the month has range. Drop
    # cml_reclaim / cml_held at the door — not recorded, not delivered. Pines may still emit
    # them harmlessly; the premarket engine no longer does.
    if _dedup_base(alert_type_full) in ("cml_reclaim", "cml_held"):
        return {"dispatched": False, "reason": "cml_retired"}

    # NOTE: the ORL 4h-cap pre-check that lived here (#379, 2026-06-21) referenced
    # `db` before it was assigned (the session opens further down) → UnboundLocalError
    # on EVERY tv_staged_orl_held, swallowed by _dispatch_background = a silent ORL
    # outage. Removed 2026-06-22 to restore the Thursday-06-18 behaviour: ORL now
    # flows through the normal per-user pipeline below, rate-limited by the identity
    # dedup + DAILY_FIRE_CAP (2/day). Re-add a 4h cap later INSIDE the loop (where
    # `db` is in scope) if needed.

    # ---------------------------------------------------------------
    # Per-type enablement (2026-05-21) — the alert_type_config table.
    # ---------------------------------------------------------------
    # The Pine scripts fire every alert they can; this table decides what
    # is actually delivered, so each type is enabled/tested independently
    # from Settings > Alert Types. A DB-read failure falls back to the
    # static allow-list so delivery never goes fully dark.
    # (index_exempt / crypto_exempt were consumed by the SPY/BTC below-PDL
    # gates, removed 2026-06-08. The RegimeConfig rows + Settings UI stay so
    # the lists survive for an easy gate revival, but nothing reads them now.)
    # Alert delivery is controlled by just two things now (2026-06-09 cleanup):
    #   • Alert Types (alert_type_config) — which types are on, below.
    #   • SPY trend gate (spy_trend_*) — mute equity longs in a weak market.
    # The old per-symbol master switch (alerts_all_symbols/alert_watchlist) and
    # the multitouch/gap info-symbol filter (alert_symbols) were removed — too
    # many overlapping symbol lists; the trend gate is the one switch.
    try:
        from app.models.alert_type_config import AlertTypeConfig, OBSOLETE_ALERT_TYPES
        from app.models.regime_config import RegimeConfig
        async with async_session_factory() as _cfg_db:
            _cfg_rows = (await _cfg_db.execute(
                select(AlertTypeConfig.alert_type, AlertTypeConfig.enabled)
            )).all()
            _rc_rows = (await _cfg_db.execute(
                select(RegimeConfig.key, RegimeConfig.value)
            )).all()
        enabled_types: Optional[set[str]] = {at for at, en in _cfg_rows if en}
        known_types: Optional[set[str]] = {at for at, _ in _cfg_rows}
        _rc = {k: v for k, v in _rc_rows}
        fourh_only = (_rc.get("fourh_only", "false") or "false").strip().lower() in ("1", "true", "yes", "on")
        spy_trend_exempt = _parse_exempt_syms(_rc.get("spy_trend_exempt")) or SPY_TREND_EXEMPT_DEFAULT
        # SPY-PDL gate OFF by default (2026-06-17) — alerts flow ungated; the
        # VOLUME GRADE is the conviction filter now. Gate code + predicates kept for
        # cheap revival; flip spy_trend_gate_enabled='true' in Settings to re-arm.
        spy_trend_gate_on = (_rc.get("spy_trend_gate_enabled", "false") or "false").strip().lower() not in ("false", "0", "no", "off")
        # 4h RC short allowlist — superseded by short_symbols (#278); kept read for
        # back-compat / no-op.
        rc_4h_short_symbols = (
            _parse_exempt_syms(_rc["rc_4h_short_symbols"])
            if "rc_4h_short_symbols" in _rc else RC4H_SHORT_DEFAULT
        )
        # ALL per-symbol allowlists below default to EMPTY (2026-06-23 — alert rules
        # apply to the whole WATCHLIST, no per-symbol exceptions; the *_DEFAULT consts
        # are frozenset()). An empty set bypasses the filter → routes every name. Kept
        # only as optional admin restrictors (set a key in regime_config to re-clamp).
        # NB: an EMPTY short_symbols does NOT block shorts — the guard below is
        # `if short_symbols and ...`, so blank skips the check and every short routes.
        # Use short_alerts_enabled for "no shorts"; the allowlist only narrows.
        shorts_enabled = (_rc.get("short_alerts_enabled", "true") or "true").strip().lower() not in ("false", "0", "no", "off")
        short_symbols = (
            _parse_exempt_syms(_rc["short_symbols"])
            if "short_symbols" in _rc else SHORT_SYMS_DEFAULT
        )
        ma_alert_symbols = (
            _parse_exempt_syms(_rc["ma_alert_symbols"])
            if "ma_alert_symbols" in _rc else MA_SYMS_DEFAULT
        )
        rc_symbols = (
            _parse_exempt_syms(_rc["rc_symbols"])
            if "rc_symbols" in _rc else RC_SYMS_DEFAULT
        )
        gap_always_symbols = (
            _parse_exempt_syms(_rc["gap_always_symbols"])
            if "gap_always_symbols" in _rc else GAP_ALWAYS_DEFAULT
        )
        htf_sr_symbols = (
            _parse_exempt_syms(_rc["htf_sr_symbols"])
            if "htf_sr_symbols" in _rc else HTF_SR_DEFAULT
        )
        orl_always_symbols = (
            _parse_exempt_syms(_rc["orl_always_symbols"])
            if "orl_always_symbols" in _rc else ORL_SYMS_DEFAULT
        )
        orb_default = (
            _parse_exempt_syms(_rc["orb_symbols"])
            if "orb_symbols" in _rc else ORB_SYMS_DEFAULT
        )
    except Exception:
        logger.exception("TV webhook: alert_type_config read failed — static fallback")
        enabled_types = None
        known_types = None
        spy_trend_exempt = SPY_TREND_EXEMPT_DEFAULT
        spy_trend_gate_on = False      # read failed → don't gate (fail-open)
        rc_4h_short_symbols = RC4H_SHORT_DEFAULT  # read failed → keep the short tight
        short_symbols = SHORT_SYMS_DEFAULT        # read failed → shorts only SPY,QQQ
        fourh_only = False                        # read failed → don't gate (fail-open)
        ma_alert_symbols = MA_SYMS_DEFAULT        # read failed → MA only the clean names
        rc_symbols = RC_SYMS_DEFAULT              # read failed → RC only the default set
        gap_always_symbols = GAP_ALWAYS_DEFAULT   # read failed → keep SPY,QQQ
        htf_sr_symbols = HTF_SR_DEFAULT           # read failed → keep SPY,QQQ
        orl_always_symbols = ORL_SYMS_DEFAULT     # read failed → ORL fires for nobody (safe)
        orb_default = ORB_SYMS_DEFAULT            # read failed → ORB fires for nobody (safe)

    # Gap-and-go for the always-deliver names (Settings → gap_always_symbols,
    # default SPY/QQQ) fires even if a user muted gap-and-go — an index doesn't gap
    # up without a strong macro reason, so it's the regime/tape signal that drives
    # every single-stock gap behind it. Exempt from the type-disabled mute.
    _idx_gap_exempt = (
        alert_type_full == "tv_gap_up_continuation_long"
        and (sig.symbol or "").upper() in gap_always_symbols
    )
    # Retired/cut types → DROP silently (NOT even Not-routed). A pine can keep
    # emitting a cut rule until it's re-pasted; OBSOLETE_ALERT_TYPES makes it vanish
    # everywhere — no feed, no Not-routed panel, no Settings toggle. (2026-06-23
    # cleanup: proximity/avwap/duplicate-reclaim/gap-fill·support etc.)
    _bare_rule = alert_type_full[3:] if alert_type_full.startswith("tv_") else alert_type_full
    if _bare_rule in OBSOLETE_ALERT_TYPES:
        logger.info("TV webhook: cut/obsolete type %s — dropped (%s)", alert_type_full, sig.symbol)
        return {"dispatched": False, "reason": "obsolete_type"}

    # 4H-ONLY FOCUS MODE (RegimeConfig fourh_only=true): drop every NON-fourh alert here, BEFORE
    # the same-bar collapse + entry-dedup — so the shared (symbol,direction) dedup anchor is only
    # ever seeded by 4h alerts and RC/Day/Swing fires can't affect the 4h feed. Recorded unrouted
    # (visible in Not-routed), not silently dropped. One switch, reversible (set fourh_only=false).
    # EXEMPT: gap_and_go — the user runs it ALONGSIDE the 4h focus (2026-07-27), so it survives here.
    if fourh_only and _bare_rule not in _FOURH_TYPES and _bare_rule != "gap_and_go":
        logger.info("TV webhook: 4H-only mode — %s dropped (%s)", alert_type_full, sig.symbol)
        return await _persist_unrouted(sig, alert_type_full, session_date, suppressed_reason="fourh_only_mode")

    # 5/20 EMA cross — OPTIONAL restrictor (2026-08-13: "all swing fires on master"). EMPTY allowlist
    # (the default) routes it everywhere via the master-optin swing path; set EMA_5_20_SYMBOLS ONLY to
    # re-clamp to specific names. Recorded unrouted (Not-routed), not silently dropped, when clamped.
    if _EMA_5_20_SYMBOLS and _bare_rule == "ema_5_20_cross" and (sig.symbol or "").upper().replace("-USD", "") not in _EMA_5_20_SYMBOLS:
        logger.info("TV webhook: 5/20 cross off-universe — %s dropped", sig.symbol)
        return await _persist_unrouted(sig, alert_type_full, session_date, suppressed_reason="ema_5_20_off_universe")
    # Delivery enable is PER-USER only (2026-07-24, user: "no gating if enabled").
    # The global AlertTypeConfig.enabled column is NO LONGER a delivery gate — it
    # was a second, hidden layer: Settings writes per-user prefs (UserAlertTypePref),
    # but this gate checked the GLOBAL column, which ships False for opt-in-off types
    # (e.g. staged_pdl_break) and is never written by Settings. Result: a user who
    # enabled a default-OFF type in Settings still got it recorded type_not_enabled,
    # because the global column said disabled first. Now a KNOWN type always flows to
    # the per-user filter (_filter_users_by_type_pref) below — the SOLE enable
    # authority — which records type_not_enabled only when NO watcher opted in.
    # This gate now drops ONLY genuinely UNKNOWN types (stale chart, typo, or a pine
    # emitting a rule mid-migration — e.g. an un-recreated "rc_4h" alert after the
    # rc_4h_long/short/hrec split).
    if not _is_allowed_alert_type(alert_type_full, known_types) and not _idx_gap_exempt and _bare_rule not in SWING_BROADCAST_TYPES:
        # RECORD it unrouted instead of dropping, so a pine/catalog mismatch can never
        # silently lose alerts. _persist_unrouted dedups per session, so junk can't flood.
        logger.info(
            "TV webhook: unknown type %s — recording unrouted for review (%s)",
            alert_type_full, sig.symbol,
        )
        return await _persist_unrouted(sig, alert_type_full, session_date, suppressed_reason="unknown_type")

    # 4h RC: per-symbol allowlist REMOVED (#289) — the Pine "4h RC alerts" checkbox +
    # the rc_4h type toggle ARE the enable. If it fired and the type is on, route it for
    # the whole watchlist; no second per-symbol gate to silently exclude names (ETH).
    # rc_4h stays exempt from the general short gate below so the RC short flows.

    # ──────────────────────────────────────────────────────────────────
    # SHORT alerts — OPTIONAL per-symbol allowlist. 2026-06-21: "whatever a user
    # enabled should send — users decide what's noise (via the type toggle)." So
    # short_symbols is now an OPTIONAL admin restrictor: EMPTY (the default) routes
    # every enabled SHORT; set it ONLY to clamp shorts to specific names.
    # ──────────────────────────────────────────────────────────────────
    # Kill switch (2026-08-27) — short_alerts_enabled=false suppresses EVERY short, of any
    # type, for every symbol. Checked BEFORE the allowlist and with no rc_4h exemption: a
    # switch called "disable shorts" that quietly let a family through would be a trap.
    if not shorts_enabled and (sig.direction or "").upper() in ("SHORT", "SELL"):
        logger.info("TV webhook: SHORT %s suppressed — shorts disabled (%s)", sig.symbol, alert_type_full)
        return await _persist_unrouted(sig, alert_type_full, session_date, suppressed_reason="shorts_disabled")

    if short_symbols and (sig.direction or "").upper() in ("SHORT", "SELL") and not alert_type_full.startswith("tv_rc_4h") and (sig.symbol or "").upper() not in short_symbols:
        logger.info("TV webhook: SHORT %s not in short_symbols allowlist — Not-routed (%s)", sig.symbol, alert_type_full)
        return await _persist_unrouted(sig, alert_type_full, session_date, suppressed_reason="short_symbol_filter")

    # ──────────────────────────────────────────────────────────────────
    # MA/EMA bounce allowlist — OPTIONAL (2026-06-21). ma_alert_symbols EMPTY
    # (default) routes every enabled MA alert; set it only to clamp MA/EMA alerts
    # to specific clean trending names. The user enables the type = they want it.
    # ──────────────────────────────────────────────────────────────────
    if (
        ma_alert_symbols
        and (alert_type_full.startswith("tv_ma_bounce_long_v3") or alert_type_full.startswith("tv_ma_rejection_short_v3"))
        and (sig.symbol or "").upper() not in ma_alert_symbols
    ):
        logger.info("TV webhook: MA alert %s %s not in ma_alert_symbols — Not-routed", alert_type_full, sig.symbol)
        return await _persist_unrouted(sig, alert_type_full, session_date, suppressed_reason="ma_symbol_filter")

    # ──────────────────────────────────────────────────────────────────
    # ORL-held allowlist (2026-06-27). staged_orl_held (60m opening-range-low held)
    # is NOISY by nature, so it's clamped to a user-editable symbol allowlist
    # (orl_always_symbols in Settings; default index SPY,QQQ,IWM — add whatever you
    # want). Symbols off the list → Not-routed. Empty list = no clamp (routes all,
    # like the other allowlists) but the alert type itself defaults OFF.
    # ──────────────────────────────────────────────────────────────────
    if (
        orl_always_symbols
        and alert_type_full == "tv_staged_orl_held"
        and (sig.symbol or "").upper() not in orl_always_symbols
    ):
        logger.info("TV webhook: staged_orl_held %s not in orl_always_symbols — Not-routed", sig.symbol)
        return await _persist_unrouted(sig, alert_type_full, session_date, suppressed_reason="orl_symbol_filter")

    # ORB routes like any other BUY alert (2026-07-10): the "ORB · 1h" type toggle +
    # watchlist binding are the enable, and it flows through the SAME entry/confluence
    # dedup as rc_4h. The old GLOBAL orb_symbol_filter suppression is gone. The per-user
    # orb_symbols list survives as an OPTIONAL noise clamp (empty = ORB for the whole
    # watchlist; set = restrict to those names), applied at delivery — not a special gate.

    # Multi-period S/R (htf_sr_*) — clustered weekly/monthly/daily S/R is clumpy on
    # busy names, so it's opt-in per symbol: delivers ONLY for htf_sr_symbols
    # (Settings → Multi-period S/R; default SPY,QQQ — indexes read cleanest).
    # Everything else records as not-routed so you can still review candidates.
    if (
        htf_sr_symbols
        and alert_type_full in ("tv_htf_sr_reject", "tv_htf_sr_bounce")
        and (sig.symbol or "").upper() not in htf_sr_symbols
    ):
        logger.info(
            "TV webhook: multi-period S/R not in symbol allowlist — suppressed for %s",
            sig.symbol,
        )
        return await _persist_unrouted(
            sig, alert_type_full, session_date,
            suppressed_reason="htf_sr_symbol_filter",
        )

    # ──────────────────────────────────────────────────────────────────
    # SPY 8/21-EMA trend gate (2026-06-24) — now PER-USER (opt-in, default OFF).
    # ──────────────────────────────────────────────────────────────────
    # The gate moved OUT of this global path and INTO the per-user fan-out
    # (_filter_users_by_market_gate): each user who turned the gate ON has their
    # DAY-TRADE LONGS suppressed while SPY is below its 8 or 21 EMA, except
    # their own exempt symbols + the always-flow bypass (monthly_rc / rsi_oversold
    # / 200-bounce). Shorts + crypto are never gated. Users with the gate OFF are
    # unaffected. So one user's gate never changes another's feed.

    # ──────────────────────────────────────────────────────────────────
    # Retired gates (history) — the SPY-trend gate is now per-user (fan-out).
    # ──────────────────────────────────────────────────────────────────
    # Removed and kept UNWIRED for easy revival (all pure + unit-tested):
    #   • SPY/BTC below-PDL hard block — spy_pdl_blocks_buy / crypto_pdl_blocks_buy
    #     / resolve_spy_above_pdl / *_below_pdl_now (#169, 2026-06-08).
    #   • Spec-58 uptrend gate + basing-chop filter — is_uptrend_gate_rejected /
    #     is_basing_chop (#173).
    #   • Alert Quality v2 (volume+slope) — disabled 2026-06-01.
    # The per-symbol master switch + info-symbol filter were deleted 2026-06-09.
    # Delivery now = Alert Types (below) + the SPY-trend gate.

    # ──────────────────────────────────────────────────────────────────
    # Alert Quality v2 — asymmetric volume + slope gates (spec 60)
    # ──────────────────────────────────────────────────────────────────
    # Pipeline-side filters based on today's 679-alert data analysis.
    # Each rule family has its own threshold reflecting its trade thesis:
    #   • Continuation rules need positive slope + volume floor
    #   • Reversal rules (PDL/PWL/PML *_held / *_reclaim) need
    #     non-freefall slope (≥ −0.5%) + lower volume floor
    # Every threshold is an env var so we tune from data without redeploys.
    # 2026-06-01 — v2 quality gate DISABLED per founder request. The gate
    # was blocking too much legitimate data while we're still in the
    # validation phase. Re-enable later once we've tuned thresholds from
    # observed data. The helper _v2_quality_suppress + _volume_floor +
    # _slope_min remain defined so re-enabling is one-line uncomment.
    # if _v2_quality_suppress(sig, alert_type_full):
    #     return await _persist_unrouted(
    #         sig, alert_type_full, session_date,
    #         suppressed_reason="v2_quality_gate",
    #     )

    # ──────────────────────────────────────────────────────────────────
    # Futures session-window filter (2026-05-24)
    # ──────────────────────────────────────────────────────────────────
    # /ES /NQ and their micros trade 23 hr/day. Suppress alerts outside
    # 04:00–16:00 ET Mon-Fri so overnight Asian/Sunday-night chop doesn't
    # blow up Telegram. Suppressed alerts still persist (unrouted), visible
    # in the 'Not routed' feed for review.
    # Settings-driven (regime_config): premarket / after-hours each toggle
    # independently, and the exempt list is editable live. Defaults keep equities
    # RTH-only with SPY/QQQ exempt.
    _allow_pre = (_rc.get("premarket_alerts_enabled", "false") or "false").strip().lower() in ("1", "true", "yes", "on")
    _allow_post = (_rc.get("afterhours_alerts_enabled", "false") or "false").strip().lower() in ("1", "true", "yes", "on")
    _rth_exempt = _parse_exempt_syms(_rc.get("rth_exempt_symbols")) or RTH_EXEMPT_SYMBOLS
    _sess_reason = session_suppress_reason(
        sig.symbol, allow_premarket=_allow_pre, allow_afterhours=_allow_post, exempt=_rth_exempt,
    )
    # 4H model is a 24h method (2026-11-23, trader trades the overnight session): the
    # prior-4H / RANGE break+fade types are explicitly judged on the 24h tape, so they
    # bypass the RTH session gate on EVERY symbol — otherwise an overnight equity signal
    # (e.g. NVDA break of the prior-4H low at 9pm ET) is suppressed as outside_rth and
    # never reaches Telegram. SPY/QQQ were already exempt; this extends 24h to the whole
    # 4H book without per-symbol rth_exempt maintenance.
    if _sess_reason and _bare_rule in _FOURH_TYPES:
        _sess_reason = None
    if _sess_reason:
        logger.info(
            "TV webhook: %s suppressed %s for %s",
            _sess_reason, alert_type_full, sig.symbol,
        )
        return await _persist_unrouted(
            sig, alert_type_full, session_date,
            suppressed_reason=_sess_reason,
        )

    # DEGENERATE-STOP BACKSTOP (2026-11-23) — a 4H signal whose stop sits within
    # FOURH_MIN_STOP_PCT of entry is a frame-roll artifact: right at a 4H roll the
    # forming candle (whose far extreme IS the stop) has ~no range, so stop ≈ entry
    # and the implied R is nonsense (e.g. MU 624.43 / stop 624.38 → 891R; AMZN
    # entry==stop → 0R). The pine now gates these at source (min-stop input); this is
    # the server backstop so a chart still running an older copy can't leak them.
    # Recorded as 'degenerate_stop' (visible in Not-routed), not silently dropped.
    if _bare_rule in _FOURH_TYPES:
        _min_stop_pct = float(_envf("FOURH_MIN_STOP_PCT", 0.10))
        try:
            _e = float(sig.entry) if sig.entry not in (None, "") else None
            _s = float(sig.stop) if sig.stop not in (None, "") else None
        except (TypeError, ValueError):
            _e = _s = None
        if _min_stop_pct > 0 and _e and _s and _e != 0:
            _stop_pct = abs(_e - _s) / abs(_e) * 100.0
            if _stop_pct < _min_stop_pct:
                logger.info(
                    "TV webhook: %s %s stop %.4f is %.4f%% from entry %.4f (<%.3f%%) — degenerate frame-roll signal, dropping",
                    alert_type_full, sig.symbol, _s, _stop_pct, _e, _min_stop_pct,
                )
                return await _persist_unrouted(
                    sig, alert_type_full, session_date,
                    suppressed_reason="degenerate_stop",
                )

    # Alert types that bypass SYMBOL_SESSION_DEDUP. These are either
    # genuinely-fresh signals on the same symbol (Pine re-arms internally)
    # or structural-level events whose meaning is independent of any
    # open-line alert that fired earlier in the session.
    #   • tv_open_reclaimed   → Pine re-arms; multi-leg reclaim days
    #   • tv_open_wick_reclaim → distinct signal from open_held (wick
    #                            actually crossed below); user wants both
    #   • tv_staged_p{d,w,m}h_break → structural level vs prior day/week/month
    #   • tv_staged_p{d,w,m}l_reclaim → same logic, structural reclaim
    #   • tv_p{w,m}{h,l}_held / wick_reclaim → HTF support holds (once per
    #                            SESSION per level; daily-reset cadence so
    #                            a level tested Mon + Wed both fire)
    SESSION_DEDUP_EXEMPT_TYPES = {
        "tv_open_reclaimed",
        "tv_open_wick_reclaim",
        "tv_staged_pdh_break",
        "tv_staged_pdl_reclaim",
        "tv_staged_pwh_break",
        "tv_staged_pwl_reclaim",
        "tv_staged_pmh_break",
        "tv_staged_pml_reclaim",
        "tv_pwh_held", "tv_pwh_wick_reclaim",
        "tv_pwl_held", "tv_pwl_wick_reclaim",
        "tv_pmh_held", "tv_pmh_wick_reclaim",
        "tv_pml_held", "tv_pml_wick_reclaim",
        # SPY SHORT structural rules — exempted so each type can fire once
        # per session independently (otherwise PDH rejection at 10:00 would
        # block PDL break at 14:00 via the symbol-direction-session check).
        # Identity dedup with a 16h window (see DEDUP_WINDOW_OVERRIDES) still
        # caps each individual type at once-per-session.
        # `tv_vwap_reject_short` removed 2026-05-19 — not in the PDH/PDL
        # allow-list, so it never reaches this code path.
        "tv_staged_pdh_rejection",
        "tv_staged_pdh_failed_short",
        "tv_staged_pdl_break",
        # Weekly + Monthly SHORT structural rules (S1 item 2, 2026-05-20).
        "tv_staged_pwh_rejection",
        "tv_staged_pwh_failed_short",
        "tv_staged_pwl_break",
        "tv_staged_pmh_rejection",
        "tv_staged_pmh_failed_short",
        "tv_staged_pml_break",
    }

    # Per-alert-type dedup windows. Defaults to 60 min.
    #   open_reclaimed: 90 min (Pine re-arms, multi-leg days)
    #   htf_proximity_*: 120 min (heads-up, less spammy)
    #   SPY SHORT structural rules: 16h (full session) — at most one alert
    #     per type per day, no matter how many times Pine re-triggers on chop.
    #
    # The open_* and htf_* / pwh-pml entries below are now dead code (the
    # allow-list drops them upstream) but kept here for clarity in case the
    # allow-list is widened later.
    DEDUP_WINDOW_OVERRIDES = {
        "tv_open_reclaimed":      timedelta(minutes=90),
        "tv_htf_proximity_pwh":   timedelta(minutes=120),
        "tv_htf_proximity_pwl":   timedelta(minutes=120),
        "tv_htf_proximity_pmh":   timedelta(minutes=120),
        "tv_htf_proximity_pml":   timedelta(minutes=120),
        "tv_staged_pdh_rejection":    timedelta(hours=16),
        "tv_staged_pdh_failed_short": timedelta(hours=16),
        "tv_staged_pdl_break":        timedelta(hours=16),
        "tv_staged_pwh_rejection":    timedelta(hours=16),
        "tv_staged_pwh_failed_short": timedelta(hours=16),
        "tv_staged_pwl_break":        timedelta(hours=16),
        "tv_staged_pmh_rejection":    timedelta(hours=16),
        "tv_staged_pmh_failed_short": timedelta(hours=16),
        "tv_staged_pml_break":        timedelta(hours=16),
    }
    dedup_window = DEDUP_WINDOW_OVERRIDES.get(alert_type_full, timedelta(minutes=90))

    # Daily fire cap per (symbol, alert_type) — user request 2026-05-26:
    # "2 fires max per symbol per day per alert type". Captures the legit
    # morning-test + afternoon-retest pattern; kills 3rd+ fires as chop.
    # pullback_long capped at 1 because user finds it too noisy already.
    DAILY_FIRE_CAP = 1 if alert_type_full == "tv_pullback_long" else 2

    # Confluence twin suppression — see _check_confluence_twin docstring.
    # Open-line + level alerts firing for the same setup get collapsed to one.
    near_pdh = bool(getattr(sig, "_tv_near_pdh", False))
    near_pdl = bool(getattr(sig, "_tv_near_pdl", False))
    twin = _check_confluence_twin(
        sig.symbol, session_date, alert_type_full, near_pdh, near_pdl
    )
    if twin:
        logger.info(
            "TV confluence twin suppressed: %s for %s — twin %s already fired in window",
            alert_type_full, sig.symbol, twin,
        )
        return {
            "dispatched": False,
            "reason": "confluence_twin_suppressed",
            "twin_type": twin,
        }
    _record_confluence_fire(
        sig.symbol, session_date, alert_type_full, near_pdh, near_pdl,
    )

    # Cross-level confluence dedup — see _check_level_confluence docstring.
    # If staged_pdl_reclaim fired and 30 min later staged_pwl_reclaim arrives
    # within 1% of the prior entry, suppress the second. First-fires-wins.
    side = _level_side(alert_type_full)
    if side is not None:
        level_conf = _check_level_confluence(
            sig.symbol, side, sig.entry, alert_type_full,
        )
        if level_conf:
            logger.info(
                "TV level-confluence suppressed: %s for %s @ %.4f — "
                "%s already fired @ %.4f (%.2f%% spread, %.1fmin ago)",
                alert_type_full, sig.symbol, sig.entry,
                level_conf["winner_type"], level_conf["winner_entry"],
                level_conf["spread_pct"],
                (datetime.utcnow() - level_conf["winner_time"]).total_seconds() / 60.0,
            )
            return {
                "dispatched": False,
                "reason": "level_confluence_suppressed",
                "winner_type": level_conf["winner_type"],
                "winner_entry": level_conf["winner_entry"],
                "spread_pct": round(level_conf["spread_pct"], 3),
            }
        _record_level_fire(sig.symbol, side, sig.entry, alert_type_full)

    # Spec 60 — generic same-bar collapser. Catches residual cross-family
    # confluence (e.g., staged_pdh_break + ma_bounce + pullback_long all
    # firing within 10 min on the same breakout candle). First-fires-wins.
    same_bar = _check_same_bar_collapse(sig.symbol, alert_type_full)
    if same_bar:
        logger.info(
            "TV same-bar collapse: %s for %s — %s fired %.1f min ago",
            alert_type_full, sig.symbol,
            same_bar["prior_type"], same_bar["minutes_ago"],
        )
        return await _persist_unrouted(
            sig, alert_type_full, session_date,
            suppressed_reason=f"confluence_collapsed:{same_bar['prior_type']}",
            anchor_type=same_bar['prior_type'],
        )
    # NOTE (2026-07-24): the same-bar + entry-time anchors are SEEDED POST-DELIVERY
    # (after the commit, guarded by `pairs`), NOT here. Seeding before the gates let a
    # GATED first-fire become a phantom anchor that suppressed every later setup on the
    # symbol -> 0 delivered ("not 1 NVDA alert got to me, all suppressed"). The CHECKS
    # stay here (they suppress followers against a REAL delivered anchor); only the
    # RECORD moves down.

    # Spec 67 — entry + time dedup. A day-trade / MA re-fire on the same symbol
    # within 30 min, or at a worse (higher-for-long) entry than already alerted
    # this session, collapses to the first/best entry. Weekly/monthly LEVEL
    # types are exempt (always fire). Runs BEFORE the type/SPY gates so the
    # collapsed count is accurate regardless of delivery; the kept fire updates
    # the anchor even if it's later gated. Suppressed rows keep the reason + the
    # anchor entry they lost to (for the feed's "+N collapsed" + offline tuning).
    # fourh: pull the dedup anchor from the DB (survives restarts) instead of the in-memory dict.
    _dd_base = _dedup_base(alert_type_full)
    _db_dd_state = await _db_dedup_state(sig.symbol, direction, session_date) if _dd_base in _FOURH_TYPES else None
    dd = _check_entry_time_dedup(
        sig.symbol, direction, getattr(sig, "entry", None),
        alert_type_full, session_date, getattr(sig, "note", None), _db_dd_state,
        getattr(sig, "nearby_levels", None),
    )
    if dd:
        logger.info(
            "TV entry-dedup %s: %s for %s @ %s — anchor %s",
            dd["reason"], alert_type_full, sig.symbol,
            getattr(sig, "entry", None), dd["anchor"],
        )
        return await _persist_unrouted(
            sig, alert_type_full, session_date,
            suppressed_reason=f"{dd['reason']}:{dd['anchor']}",
        )
    # (entry-time anchor SEEDED post-delivery -- see the NOTE above and the seed block
    # after db.commit(). A gated first-fire must never become the anchor.)

    # Morning-window gate — the 4h high break chases by the afternoon. Fire only in
    # the first ~3h of RTH (≤ 12:30 ET, equities); mute after, so users don't chase
    # into the close. Recorded + hidden from the feed (suppressed_reason=late_session).
    if _is_after_morning_window(sig.symbol, alert_type_full):
        logger.info("TV webhook: late-session mute %s for %s (past the morning window)",
                    alert_type_full, sig.symbol)
        return await _persist_unrouted(
            sig, alert_type_full, session_date, suppressed_reason="late_session",
        )

    # When this alert IS the confluence anchor (open_reclaimed/open_lost with
    # near flag set), prefix the message with a tag so the Telegram template
    # surfaces the confluence context.
    if alert_type_full == "tv_open_reclaimed" and near_pdh:
        sig.message = "✨ OPEN+PDH CONFLUENCE — " + (sig.message or "")
    elif alert_type_full == "tv_open_lost" and near_pdl:
        sig.message = "✨ OPEN+PDL CONFLUENCE — " + (sig.message or "")

    # Gap-down recovery context — staged_pdl_reclaim firing on a gap-down
    # day (opened below PDL) means price climbed back above. Tag so the
    # Telegram header reads "PDL reclaim — gap-down recovery ↑".
    gap_context = bool(getattr(sig, "_tv_gap_context", False))
    if alert_type_full == "tv_staged_pdl_reclaim" and gap_context:
        sig.message = "🔄 GAP-DOWN RECOVERY — " + (sig.message or "")

    # ──────────────────────────────────────────────────────────────────
    # Spec 58 — confluence annotation (FR-013)
    # ──────────────────────────────────────────────────────────────────
    # When the entry's support level clusters within 1% of another known
    # level (a second MA / a prior high or low / the monthly AVWAP), append
    # a "Confluence:" line to the message. Single alert covers both setups
    # — never fire a second alert for a confluent twin.
    # Prefer the pine's nearby_levels CSV (kind|value|label,...); legacy _tv_nearby_levels
    # attr kept as fallback for any non-webhook caller that stamps it directly.
    from analytics.target_picker import parse_nearby_levels as _parse_nl
    if getattr(sig, "nearby_levels", None):
        _nearby_levels = [{"label": _l, "value": _v} for _l, _v in _parse_nl(sig.nearby_levels)]
    else:
        _nearby_levels = getattr(sig, "_tv_nearby_levels", []) or []
    _entry_for_confluence = sig.entry if sig.entry not in (None, 0) else None
    if _nearby_levels and _entry_for_confluence:
        _confluences = find_confluences(float(_entry_for_confluence), _nearby_levels)
        _confluence_str = format_confluence_annotation(_confluences)
        if _confluence_str:
            sig.message = (sig.message or "").rstrip() + "\n" + _confluence_str

    # ──────────────────────────────────────────────────────────────────
    # Day-trade target = nearest NEIGHBOR level (2026-06-21, user request)
    # ──────────────────────────────────────────────────────────────────
    # Backend owns the target now — the Pine just triggers (project_exit_plan_backend).
    # For DAY setups the target is the nearest clustered level/EMA in the trade
    # direction (feedback_level_anchored_targets), picked from the same nearby_levels
    # the confluence check uses — NOT the Pine's raw T1. Swing/long/gap keep their
    # RSI-based targets (untouched). Falls back to the Pine target when there's no
    # level in that direction (blue sky / gap-and-go), so a target is never nulled.
    from analytics.exit_plan import trade_style as _trade_style
    if _trade_style(alert_type_full) == "Day" and _entry_for_confluence and _nearby_levels:
        from analytics.target_picker import pick_targets
        _cands = [(lvl.get("label"), lvl.get("value")) for lvl in _nearby_levels
                  if isinstance(lvl, dict) and lvl.get("value") is not None]
        # Structural LADDER: T1 = nearest level/EMA in the trade direction, T2 = the next
        # distinct wall up (PWH/PMH/round come in via nearby_levels too); blue-sky slots
        # fill with a measured move off risk, labeled honestly. Each carries its label.
        try:
            _stopf = float(sig.stop) if sig.stop not in (None, "", 0) else None
        except (TypeError, ValueError):
            _stopf = None
        _ladder = pick_targets(
            float(_entry_for_confluence), _cands,
            direction=sig.direction or "BUY", stop=_stopf, n=2,
        )
        if _ladder:
            sig.target_1 = _ladder[0]["value"]
            sig.target_1_label = _ladder[0]["label"]
            if len(_ladder) > 1:
                sig.target_2 = _ladder[1]["value"]
                sig.target_2_label = _ladder[1]["label"]

    pairs: list[tuple[Any, Alert]] = []

    async with async_session_factory() as db:
        # Fetch users whose watchlist contains this symbol.
        # SWING/LONG-TERM BROADCAST (2026-07-09): these rare, high-conviction position setups go to
        # EVERY user, bypassing BOTH the watchlist AND the per-user type toggle — "swing alerts should
        # propagate to all users even if they didn't enable them." Everything else stays per-user.
        # WATCHLIST-GATED for EVERYTHING (user 2026-07-14: "all alerts based on my watchlist — if it's
        # NOT on my watchlist, no alert"). Reverses the 2026-07-09 swing/trend broadcast-to-all: the
        # master watchlist is for the AGENTS (premarket / trends / monthly-breakout scans), not user
        # pushes. A user with an EMPTY watchlist still falls back to broadcast (onboarding) inside
        # _users_watching.
        if _bare_rule in MASTER_OPTIN_TYPES:
            # Master-universe OPT-IN broadcast (2026-07-17, user): the rare quarterly PQ signal reaches
            # every user who ENABLED it, regardless of their personal watchlist (the type toggle is the
            # opt-in). Bind the PQ pine to the master watchlist so it scans the broad universe.
            users = await _users_optedin_type(db, alert_type_full)
        else:
            users = await _users_watching(db, sig.symbol)
            if _bare_rule not in SWING_BROADCAST_TYPES:
                # Per-user type toggle (2026-06-20). The SWING_BROADCAST types still bypass the toggle
                # (deliver without opting in) but are now scoped to the user's watchlist, not broadcast.
                users = await _filter_users_by_type_pref(db, users, alert_type_full)
        # OPTIONAL ORB noise clamp: a user with an EMPTY orb_symbols gets ORB for their
        # whole watchlist (like rc_4h); a user who SET a non-empty orb_symbols gets ORB
        # only for those names. No global suppression — just a per-user delivery clamp.
        users = await _filter_users_by_orb_allowlist(db, users, sig, alert_type_full)
        # OPTIONAL per-user OPEN-BRACKET stock clamp (same semantics as ORB): empty=whole watchlist,
        # non-empty=only those names. Lets a user "start with fewer stocks" for the open-bracket day signal.
        users = await _filter_users_by_open_bracket_allowlist(db, users, sig, alert_type_full)
        if not users:
            # No watcher has this type ENABLED. Still RECORD it unrouted (not drop), so a
            # type the user disabled shows in the Not-routed panel for review — the
            # Settings promise "disabled types still fire and record silently". Was a
            # silent drop; bit "I disabled ORL but it doesn't even hit Not-routed" (2026-06-22).
            logger.info("TV webhook: no users enabled %s for %s — recording unrouted", alert_type_full, sig.symbol)
            return await _persist_unrouted(sig, alert_type_full, session_date, suppressed_reason="type_not_enabled")

        # Per-user SPY 8/21 market gate (opt-in, default OFF). Drop only the users
        # who turned the gate ON, for a day-trade long, while SPY is below its 8/21
        # and the symbol isn't on THEIR exempt list. Others are unaffected.
        kept = await _filter_users_by_market_gate(db, users, sig, alert_type_full)
        if not kept:
            logger.info("TV webhook: every watcher gated %s for %s (SPY 8/21) — unrouted", alert_type_full, sig.symbol)
            return await _persist_unrouted(sig, alert_type_full, session_date, suppressed_reason="spy_market_gate")
        users = kept

        # Per-user SHORT allowlist (2026-06-25) — a user's allowlist (market_gate_exempt)
        # is their symbol UNIVERSE: longs bypass the gate on those names (above), and
        # SHORTS only flow on those names. Drop a user from a short when their allowlist
        # is set and the symbol isn't on it. Empty allowlist = no restriction (all shorts).
        kept = await _filter_users_by_short_allowlist(db, users, sig, alert_type_full)
        if not kept:
            logger.info("TV webhook: short-allowlist excluded every watcher for %s %s — unrouted", alert_type_full, sig.symbol)
            return await _persist_unrouted(sig, alert_type_full, session_date, suppressed_reason="short_allowlist")
        users = kept

        # ⭐ CONVICTION — flag the alert when the symbol is on the latest conviction
        # scan's Strong-Buy list (analyst-backed). The Pine setup is the trigger;
        # conviction is the quality overlay — strong fundamentals + timing, one line.
        if (sig.symbol or "").upper() in await _conviction_strong_buy(db):
            sig.message = "⭐ CONVICTION — " + (sig.message or "")

        # DAY-TRADE delivery SCOPE (2026-06-29): a user is PUSHED a day-trade alert only
        # for their FOCUS symbols. Non-focus day-trade alerts are still RECORDED (shown in
        # the Day Trade feed, marked NOT SENT) — just not delivered. A user with NO focus
        # symbols set gets the whole watchlist (no dark feed). Swing/long-term are NEVER
        # focus-scoped (you want broad position coverage). This is a user-managed scope
        # (the Focus tab), not a hardcoded per-type allowlist.
        from app.models.alert_type_config import style_for as _style_for
        import re as _re_focus
        _alert_style = _style_for(alert_type_full)
        _normf = lambda s: _re_focus.sub(r"[^A-Z0-9]", "", (s or "").upper())  # noqa: E731
        _sig_norm = _normf(sig.symbol)
        _focus_by_user: dict[int, set[str]] = {}
        _focus_uids = [u.id for u in users if getattr(u, "daytrade_focus_only", False)]
        if _alert_style == "day_trade" and _focus_uids:
            from app.models.watchlist import WatchlistItem as _WI
            _frows = (await db.execute(
                select(_WI.user_id, _WI.symbol).where(
                    _WI.user_id.in_(_focus_uids), _WI.focus.is_(True))
            )).all()
            for _uid, _sym in _frows:
                _focus_by_user.setdefault(_uid, set()).add(_normf(_sym))

        # Persist all alerts in one transaction; collect (user, alert) pairs
        # for the notification fan-out which happens AFTER commit so we don't
        # hold the DB connection during network I/O to Telegram.
        for user in users:
            # ──────────────────────────────────────────────────────────
            # Time-based dedup (2026-05-26 redesign — user request)
            # ──────────────────────────────────────────────────────────
            # Replaces the old symbol-session dedup which was too coarse
            # (any BUY alert blocked ALL subsequent BUYs on same symbol
            # regardless of type — ma_bounce got collateral-damaged when
            # staged_pdl_held fired earlier in the day).
            #
            # Two simple rules now control noise:
            #   1. Identity dedup with 90-min window (was 60) — same
            #      (user, symbol, direction, alert_type) inside the window
            #      = chop, drop.
            #   2. Daily fire cap per (symbol, alert_type) — default 2,
            #      pullback_long capped at 1. Captures legit morning-test
            #      + afternoon-retest pattern; kills chop spam.
            #
            # Cross-type alerts on same symbol now fire independently:
            #   - staged_pdl_held @ 08:35 doesn't block ma_bounce @ 08:45
            #   - staged_mtd_avwap_held doesn't block staged_pdh_held
            # That's the design choice — each setup type is its own signal.
            if _is_tba_type(alert_type_full):
                # TBA same-level repeat guard (trader, 2027-01-01: "TBA
                # signal shouldnt repeat same level within an hour").
                # TBA types stay exempt from every other dedup and from
                # the daily fire cap (the 2026-10-27 never-suppress rule
                # stands); this one narrow check suppresses only a
                # re-fire of the SAME level — same (user, symbol,
                # direction, type) within 60 min AND within 1R of the
                # prior entry (the band check in _is_chop_refire). A
                # fire 1R+ away is a different level and still passes.
                if await _alert_already_fired(
                    db, user.id, sig.symbol, sig.direction,
                    alert_type_full, timedelta(minutes=60),
                    new_entry=sig.entry, new_stop=sig.stop,
                ):
                    logger.info(
                        "TV webhook: TBA same-level dedup suppressed %s/%s for user %d "
                        "(repeat within 60 min, within 1R of prior entry)",
                        sig.symbol, alert_type_full, user.id,
                    )
                    continue
            elif await _alert_already_fired(
                db, user.id, sig.symbol, sig.direction,
                alert_type_full, dedup_window,
                new_entry=sig.entry, new_stop=sig.stop,
            ):
                logger.info(
                    "TV webhook: identity dedup suppressed %s/%s for user %d "
                    "(within %d-min window)",
                    sig.symbol, alert_type_full, user.id,
                    int(dedup_window.total_seconds() / 60),
                )
                continue

            # Daily fire cap — drop if this type has already fired N times
            # on this symbol today (regardless of time gap).
            if not _is_tba_type(alert_type_full) and await _daily_fire_cap_exceeded(
                db, user.id, sig.symbol, alert_type_full, session_date, DAILY_FIRE_CAP,
            ):
                logger.info(
                    "TV webhook: daily fire cap (%d) hit for %s/%s/%s user %d",
                    DAILY_FIRE_CAP, sig.symbol, sig.direction, alert_type_full, user.id,
                )
                continue

            _vol_ratio = getattr(sig, "_tv_volume_ratio", None)
            _slope_pct = getattr(sig, "_tv_vwap_slope_pct", None)
            from analytics.alert_grade import compute_grade as _grade
            _alert_grade = _grade(_vol_ratio, _slope_pct)
            # Grade gate DISABLED (#284) — the selector was removed (#283) and grade
            # is moot (volume != quality). A stored min_alert_grade was silently
            # dropping alerts (rc_4h etc.) the user could no longer see or change.
            # Never suppress on grade; the badge stays for context only.
            _grade_ok = True  # was: _grade_passes(_alert_grade, user.min_alert_grade)
            # Spec 61 (2026-06-05) — the SPY-OPEN grade-down was REMOVED. Price
            # shops around the open line all day, so it was an unreliable signal.
            # PDL is now the ONLY SPY-regime gate (the hard block above); nothing
            # keys on the open anymore. Grades come purely from vol + slope.

            # Per-style exit plan (2026-06-21) — backend-owned (analytics/exit_plan.py),
            # replaces the fragile Pine target/classification logic. Day = next
            # resistance; gap = RSI 75 / morning-low stop; swing = RSI 70 / trail PDL;
            # long = RSI 70 / 5w-EMA trail. Uses the RSI the Pine now sends.
            from analytics.exit_plan import build_exit_plan
            _exit = build_exit_plan(
                alert_type_full, sig.direction or "", sig.entry, sig.stop,
                rsi=getattr(sig, "_tv_rsi", None),
                weekly_rsi=getattr(sig, "_tv_weekly_rsi", None),
                next_resistance=sig.target_1,
                morning_low=getattr(sig, "_tv_morning_low", None),
            )
            # Day-trade focus scope — OPT-IN (default OFF = whole watchlist, no change for
            # existing users). Only when the user turned ON daytrade_focus_only AND has a
            # Focus list that excludes this symbol → record-not-deliver. Whole-watchlist
            # users (the default) are unaffected.
            _not_focus = (
                _alert_style == "day_trade"
                and bool(getattr(user, "daytrade_focus_only", False))
                and bool(_focus_by_user.get(user.id))
                and _sig_norm not in _focus_by_user[user.id]
            )
            # Feed the Telegram trade-type tag — notify_user reads sig._trade_type.
            # Symbol HARDCODE (trader, 2026-10-29) - only SIGNAL_SYMBOL_HARDCODE
            # names may deliver from any producer. An off-list Pine alert is
            # recorded with suppressed_reason="symbol_not_in_hardcode" and never
            # pushed; the hardcode reason wins over focus/grade below.
            from alert_config import symbol_in_hardcode
            _not_hardcode = not symbol_in_hardcode(sig.symbol)
            setattr(sig, "_trade_type", _exit["style"])
            alert = Alert(
                user_id=user.id,
                symbol=sig.symbol,
                alert_type=alert_type_full,
                direction=sig.direction or "NOTICE",
                price=float(sig.price),
                entry=sig.entry,
                stop=_exit["stop"],
                target_1=sig.target_1,
                target_2=sig.target_2,
                target_1_label=getattr(sig, "target_1_label", None),
                target_2_label=getattr(sig, "target_2_label", None),
                entry_guidance=_exit["exit"],
                trade_type=_exit["style"],
                confidence=sig.confidence,
                message=sig.message,
                score=int(sig.score) if sig.score else 0,
                confluence_score=int(getattr(sig, "_confluence_score", 0)) or 0,
                session_date=session_date,
                volume_ratio=_vol_ratio,
                cvd_delta=getattr(sig, "_tv_cvd_delta", None),
                cvd_diverging=1 if getattr(sig, "_tv_cvd_diverging", False) else 0,
                stage=getattr(sig, "_tv_stage", None) or None,
                vwap_slope_pct=_slope_pct,
                inside_day=1 if getattr(sig, "_tv_inside_day", False) else 0,
                grade=_alert_grade,
                suppressed_reason=("symbol_not_in_hardcode" if _not_hardcode else ("not_focus" if _not_focus else (None if _grade_ok else "grade_below_min"))),
            )
            db.add(alert)
            if _grade_ok and not _not_focus and not _not_hardcode:
                pairs.append((user, alert))  # Telegram/email only for routed, in-focus alerts
            persisted += 1

        await db.commit()

    # Seed the dedup + same-bar anchors ONLY now that the alert actually delivered
    # (`pairs` = >=1 routed, in-focus, non-suppressed recipient). Seeding before the
    # gates (the old position) let a GATED first-fire become a phantom anchor that
    # suppressed every later setup on the symbol -> 0 delivered (user 2026-07-24:
    # "not 1 NVDA alert got to me, all suppressed"). Now a gated first-fire never
    # anchors; the next DELIVERABLE setup becomes the anchor and the followers dedup
    # against something the user actually received.
    if pairs:
        _record_same_bar_fire(sig.symbol, alert_type_full)
        _record_entry_time_fire(
            sig.symbol, direction, getattr(sig, "entry", None),
            alert_type_full, session_date, getattr(sig, "note", None),
        )
        _record_day_pos(sig.symbol, direction, getattr(sig, "entry", None),
                        getattr(sig, "stop", None), alert_type_full, session_date)

    # 6. Per-user Telegram + email delivery via notify_user (mirrors
    # monitor.py:857). Each user with telegram_enabled + telegram_chat_id
    # gets a dedicated Telegram message on their own chat.
    if pairs:
        try:
            from alerting.notifier import notify_user
            for user, alert in pairs:
                if not getattr(user, "telegram_chat_id", None):
                    logger.info("TV NOTIFY SKIP: user=%d — telegram_chat_id empty", user.id)
                    continue
                if not getattr(user, "telegram_enabled", True):
                    logger.info("TV NOTIFY SKIP: user=%d — telegram_enabled=False", user.id)
                    continue
                # Free tier → A-grade alerts only (the B/C firehose is a Pro perk).
                if _tier_grade_blocked(user, getattr(alert, "grade", None)):
                    logger.info(
                        "TV NOTIFY SKIP: user=%d — grade %s below free A-floor",
                        user.id, getattr(alert, "grade", None),
                    )
                    continue
                prefs = {
                    "telegram_enabled": True,
                    "telegram_chat_id": user.telegram_chat_id,
                    "email_enabled": getattr(user, "email_enabled", False),
                    "notification_email": getattr(user, "email", None),
                }
                try:
                    email_ok, tg_ok = notify_user(sig, prefs, alert_id=alert.id)
                    if tg_ok:
                        notified += 1
                    logger.info(
                        "TV NOTIFY: user=%d %s tg=%s email=%s",
                        user.id, sig.symbol, tg_ok, email_ok,
                    )
                except Exception:
                    logger.warning("TV notify_user FAILED for user=%d %s",
                                   user.id, sig.symbol, exc_info=True)

                # iOS APNs push (Capacitor app) — graceful no-op until env
                # vars are set. Sent alongside Telegram, not as a replacement.
                if getattr(user, "apns_enabled", False) and getattr(user, "apns_token", None):
                    try:
                        from app.services.apns import send_apns_push, build_alert_push
                        title, body = build_alert_push(
                            sig.symbol, alert_type_full, sig.direction or "BUY", sig.entry
                        )
                        apns_ok = await send_apns_push(
                            user.apns_token, title, body,
                            payload={"alert_id": alert.id, "symbol": sig.symbol},
                        )
                        if apns_ok:
                            logger.info("APNs NOTIFY: user=%d %s ok=True", user.id, sig.symbol)
                    except Exception:
                        logger.warning("APNs send failed user=%d", user.id, exc_info=True)
        except Exception:
            logger.exception("TV webhook: notify fan-out failed for %s", sig.symbol)

    logger.info(
        "TV webhook done: symbol=%s persisted=%d notified=%d "
        "direction=%s htf_4h=%s htf_1h=%s",
        sig.symbol, persisted, notified, sig.direction, bias.htf_4h, bias.htf_1h,
    )
    return {
        "dispatched": True,
        "persisted": persisted,
        "notified": notified,
        "htf_4h": bias.htf_4h,
        "htf_1h": bias.htf_1h,
        "confluence_score": getattr(sig, "_confluence_score", 0),
    }


async def _persist_unrouted(
    sig,
    alert_type_full: str,
    session_date: str,
    suppressed_reason: str = "type_not_enabled",
    anchor_type: Optional[str] = None,
) -> dict[str, Any]:
    """Record-only path for alerts that are suppressed before delivery.

    The alert is persisted (one row per user/symbol/type/direction/session)
    with `suppressed_reason` set, so it can be reviewed at EOD — but it gets
    no Telegram, is hidden from the live Signals feed, and never touches the
    twin/level dedup state of the routed pipeline.

    `suppressed_reason` defaults to `type_not_enabled` (the original use case —
    a toggled-OFF alert type). Spec 58 (2026-05-22) also uses this for
    `uptrend_gate_failed` (an entry on a downtrend stock) so the user can see
    in the EOD scorecard which alerts were correctly filtered.
    """
    from app.database import async_session_factory
    from app.models.alert import Alert
    from alert_config import symbol_in_hardcode

    # Symbol HARDCODE (trader, 2026-10-29): an off-list symbol's row is always
    # stamped symbol_not_in_hardcode and can never be anchor-rescued into a
    # delivered (suppressed_reason=NULL) row.
    _off_hardcode = not symbol_in_hardcode(sig.symbol)
    if _off_hardcode:
        suppressed_reason = "symbol_not_in_hardcode"
    
    direction = sig.direction or "NOTICE"
    recorded = 0
    async with async_session_factory() as db:
        users = await _users_watching(db, sig.symbol)
        # ANCHOR-AWARE RESCUE (2026-07-02): a cross-type collapse suppresses THIS alert (B)
        # into a prior anchor of type `anchor_type` (A). But a user who ENABLED B and DISABLED
        # A never received A — so B is their real signal and must NOT be silently eaten by a
        # type they turned off. For those users, record B as DELIVERED (suppressed_reason=NULL)
        # instead of suppressed. Fixes the MSFT→reclaim_long(off) / CRDO→ma_bounce(off) misses.
        rescued_ids: set[int] = set()
        if anchor_type and users and not _off_hardcode:
            from app.models.alert_type_pref import UserAlertTypePref
            _ids = [u.id for u in users]
            _prows = (await db.execute(
                select(UserAlertTypePref.user_id, UserAlertTypePref.alert_type).where(
                    UserAlertTypePref.user_id.in_(_ids),
                    UserAlertTypePref.enabled.is_(True),
                )
            )).all()
            _by_user: dict[int, set[str]] = {}
            for _uid, _at in _prows:
                _by_user.setdefault(_uid, set()).add(_at)
            for _u in users:
                _en = _by_user.get(_u.id, set())
                if (_is_allowed_alert_type(alert_type_full, _en)
                        and not _is_allowed_alert_type(anchor_type, _en)):
                    rescued_ids.add(_u.id)
        for user in users:
            already = (await db.execute(
                select(Alert.id).where(
                    Alert.user_id == user.id,
                    Alert.symbol == sig.symbol,
                    Alert.alert_type == alert_type_full,
                    Alert.direction == direction,
                    Alert.session_date == session_date,
                ).limit(1)
            )).first()
            if already:
                continue
            # Rescued users (enabled B, disabled the anchor A) get B DELIVERED, not suppressed.
            _row_reason = None if user.id in rescued_ids else suppressed_reason
            db.add(Alert(
                user_id=user.id,
                symbol=sig.symbol,
                alert_type=alert_type_full,
                direction=direction,
                price=float(sig.price),
                entry=sig.entry,
                stop=sig.stop,
                target_1=sig.target_1,
                target_2=sig.target_2,
                target_1_label=getattr(sig, "target_1_label", None),
                target_2_label=getattr(sig, "target_2_label", None),
                confidence=sig.confidence,
                message=sig.message,
                session_date=session_date,
                suppressed_reason=_row_reason,
                # Carry stage + slope + inside_day through to the unrouted
                # audit row so the 'Not routed' feed shows WHY each basing_chop
                # / uptrend_gate suppression fired — not just the reason code.
                stage=getattr(sig, "_tv_stage", None) or None,
                vwap_slope_pct=getattr(sig, "_tv_vwap_slope_pct", None),
                inside_day=1 if getattr(sig, "_tv_inside_day", False) else 0,
                volume_ratio=getattr(sig, "_tv_volume_ratio", None),
            ))
            recorded += 1
        await db.commit()
    logger.info(
        "TV webhook: recorded %d %s/%s rows for %s (review only; %d rescued past disabled anchor %s)",
        recorded, alert_type_full, suppressed_reason, sig.symbol, len(rescued_ids), anchor_type or "-",
    )
    return {"dispatched": False, "reason": suppressed_reason,
            "recorded": recorded, "rescued": len(rescued_ids)}


# ── Master Alerts — the canonical curated quality set ───────────────────────
# Users who opt into "Master Alerts" (Settings) receive the WHOLE master-watchlist
# deduped feed, gated by THIS set instead of their personal type toggles — so a
# brand-new user gets the platform's best signals with one tap (zero-config).
# Drafted from the admin's live curated config (2026-06-30): RC reclaims + weekly/
# monthly levels + staged level holds/breaks + gap-and-go + oversold/turn + the kept
# MA bounces. Excludes the noise the admin muted (intraday *_hrec/reclaim chasing,
# rsi_70 trim-zone, ema8, ORL/ORH). Admin-tunable later; a constant for v1.
async def _filter_users_by_type_pref(db, users, alert_type_full: str):
    """Keep only the users who enabled THIS alert type (per-user, default OFF).

    Per-user multi-tenancy fix (2026-06-20): the alert-type on/off is stored per
    user in user_alert_type_prefs, so one account's toggles never affect another.
    Reuses _is_allowed_alert_type so MA-family confluence matching is identical to
    the catalog gate. A user with no pref row for the type = OFF.

    (Master Alerts — the opt-in "receive the admin's whole curated feed" — was RETIRED
    2026-07-02: users decide their own trades; delivery is purely per-user watchlist.)
    """
    if not users:
        return users
    from app.models.alert_type_pref import UserAlertTypePref

    ids = [u.id for u in users]
    rows = (await db.execute(
        select(UserAlertTypePref.user_id, UserAlertTypePref.alert_type).where(
            UserAlertTypePref.user_id.in_(ids),
            UserAlertTypePref.enabled.is_(True),
        )
    )).all()
    by_user: dict[int, set[str]] = {}
    for uid, at in rows:
        by_user.setdefault(uid, set()).add(at)
    return [
        u for u in users
        if _is_allowed_alert_type(alert_type_full, by_user.get(u.id, set()))
    ]


async def _users_optedin_type(db, alert_type_full: str):
    """ALL users who ENABLED this alert type (per-user pref), regardless of watchlist. For
    MASTER_OPTIN_TYPES (pq_reclaim) — the quarterly scan runs on the broad master universe and the
    per-user type toggle is the opt-in. Excludes the master-watchlist account. No pref row = OFF."""
    from sqlalchemy.orm import selectinload
    from app.models.user import User
    from app.models.alert_type_pref import UserAlertTypePref
    from app.dependencies import MASTER_WATCHLIST_EMAIL

    rows = (await db.execute(
        select(UserAlertTypePref.user_id, UserAlertTypePref.alert_type).where(
            UserAlertTypePref.enabled.is_(True)
        )
    )).all()
    by_user: dict[int, set[str]] = {}
    for uid, at in rows:
        by_user.setdefault(uid, set()).add(at)
    opted = [uid for uid, types in by_user.items() if _is_allowed_alert_type(alert_type_full, types)]
    if not opted:
        return []
    result = await db.execute(
        select(User).options(selectinload(User.subscription))
        .where(User.id.in_(opted), User.email != MASTER_WATCHLIST_EMAIL)
    )
    return result.scalars().all()


async def _filter_users_by_market_gate(db, users, sig, alert_type_full: str):
    """Per-user SPY 8/21 gate (opt-in, default OFF). Drop the users who turned
    their gate ON, for a DAY-TRADE LONG, while SPY is below its 8 OR 21 EMA,
    when the symbol is NOT on THEIR exempt list. Everything else passes for
    everyone: shorts, crypto, the always-flow bypass (monthly_rc / rsi_oversold /
    200-bounce), and any user with the gate OFF. So one user's gate never affects
    another's feed. Fail-open: missing SPY data ⇒ no one is gated."""
    # SPY regime gate DISABLED (2026-07-24, user: "i dont care about spy gate, send me
    # all"). Delivery is NEVER suppressed by SPY's 8/21 position or a user's
    # market_gate_enabled flag — the whole gate is a no-op. Consistent with the standing
    # "no trend gate on day trades — the stop is the judge" stance. The opt-in logic below
    # is intact but unreachable; delete this early return to revive the gate.
    return users
    if not users:
        return users
    # Only DAY-TRADE LONG equity entries are gateable.
    if (sig.direction or "").upper() != "BUY":
        return users
    if _is_crypto_symbol(sig.symbol) or _gate_bypass(alert_type_full):
        return users
    # Is SPY below its 8 or 21? (one read for the whole fan-out)
    below = await asyncio.get_running_loop().run_in_executor(None, _spy_below_8_21_now)
    if below is not True:                      # trending (or no data) → gate open for all
        return users

    from app.models.user import User as _User
    sym = (sig.symbol or "").upper()
    ids = [u.id for u in users]
    rows = (await db.execute(
        select(_User.id, _User.market_gate_enabled, _User.market_gate_exempt)
        .where(_User.id.in_(ids))
    )).all()
    gated: set[int] = set()
    for uid, on, exempt in rows:
        if not on:
            continue
        ex = {s.strip().upper() for s in (exempt or "").split(",") if s.strip()}
        if sym not in ex:
            gated.add(uid)
    if gated:
        logger.info("TV webhook: market-gate dropped %d user(s) for %s %s (SPY 8/21)",
                    len(gated), alert_type_full, sym)
    return [u for u in users if u.id not in gated]


async def _filter_users_by_short_allowlist(db, users, sig, alert_type_full: str):
    """Per-user SHORT allowlist (dedicated short_symbols field). A SHORT/SELL only reaches a
    user when the symbol is on THEIR short_symbols list. Drop a user from a short when their allowlist is NON-EMPTY and the
    symbol isn't on it. Empty allowlist ⇒ no restriction (every short flows, the prior
    behaviour). Longs/notices are unaffected here — the SPY gate handles longs; this is
    shorts only. Applies to ALL short types incl. rc_4h (unlike the global short_symbols
    restrictor, which exempts rc_4h). One user's allowlist never affects another's feed."""
    # 2026-07-26 (user: "fire short for all items on my watchlists, no exceptions"):
    # the per-user short_symbols allowlist is DISABLED — a legacy clamp from the SPY/QQQ-only
    # short era. Enable a short type → it fires for every watched/opted-in symbol, with no
    # per-symbol short gate. Mirrors the market-gate no-op (#851). To re-restrict shorts,
    # restore the short_symbols check that lived here (see git history).
    return users


# ── ORB per-user allowlist ────────────────────────────────────────────────────
_ORB_UNION_CACHE: dict = {"val": None, "ts": 0.0}


async def _orb_allow_union(db, default_syms):
    """The ORB gate must let through any symbol on the admin default OR on ANY user's personal
    orb_symbols — else a user's added name would be pre-suppressed before per-user delivery.
    Cached 60s (the union changes only when a user edits their ORB list)."""
    import time as _t
    now = _t.time()
    c = _ORB_UNION_CACHE
    if c["val"] is not None and (now - c["ts"]) < 60:
        return c["val"] | default_syms
    try:
        from app.models.user import User as _User
        rows = (await db.execute(
            select(_User.orb_symbols).where(_User.orb_symbols.isnot(None), _User.orb_symbols != "")
        )).all()
        u: set = set()
        for (v,) in rows:
            u |= {x.strip().upper() for x in (v or "").split(",") if x.strip()}
        c["val"] = frozenset(u); c["ts"] = now
        return frozenset(u) | default_syms
    except Exception:
        return (c["val"] | default_syms) if c["val"] is not None else default_syms


async def _filter_users_by_orb_allowlist(db, users, sig, alert_type_full):
    """OPTIONAL per-user ORB noise clamp. Default (EMPTY orb_symbols) = the user gets ORB for
    their whole watchlist, exactly like rc_4h. If a user SETS a non-empty orb_symbols, ORB is
    clamped to just those names (for when it's noisy). Empty = no clamp; one user's list never
    affects another's. ORB types only, so nothing else is touched."""
    if not users:
        return users
    if not alert_type_full.replace("tv_", "", 1).startswith("orb_"):
        return users
    from app.models.user import User as _User
    sym = (sig.symbol or "").upper()
    ids = [u.id for u in users]
    rows = (await db.execute(select(_User.id, _User.orb_symbols).where(_User.id.in_(ids)))).all()
    dropped: set = set()
    for uid, allow in rows:
        al = {x.strip().upper() for x in (allow or "").split(",") if x.strip()}
        if al and sym not in al:   # clamp ONLY when the user set a non-empty list
            dropped.add(uid)
    return [u for u in users if u.id not in dropped]


async def _filter_users_by_open_bracket_allowlist(db, users, sig, alert_type_full):
    """OPTIONAL per-user OPEN-BRACKET stock clamp. Default (EMPTY open_bracket_symbols) = the user gets the
    open-bracket day signal for their whole watchlist. If a user SETS a non-empty list, it is clamped to
    just those names ("start with fewer stocks" — e.g. SPY/MU/SNDK). Empty = no clamp; one user's list
    never affects another's. open_bracket type only, so nothing else is touched."""
    if not users:
        return users
    if alert_type_full.replace("tv_", "", 1) != "open_bracket":
        return users
    from app.models.user import User as _User
    sym = (sig.symbol or "").upper()
    ids = [u.id for u in users]
    rows = (await db.execute(select(_User.id, _User.open_bracket_symbols, _User.open_bracket_all).where(_User.id.in_(ids)))).all()
    dropped: set = set()
    for uid, allow, all_wl in rows:
        if all_wl is True:
            continue   # master toggle ON = alert the WHOLE watchlist (list kept but ignored)
        al = {x.strip().upper() for x in (allow or "").split(",") if x.strip()}
        if al and sym not in al:   # clamp ONLY when a non-empty list is set (toggle OFF / legacy default)
            dropped.add(uid)
    return [u for u in users if u.id not in dropped]


async def _users_watching(db, symbol: str):
    """Return the users an alert for `symbol` should fan out to.

    DEFAULT (env PER_USER_WATCHLIST_ALERTS off) = EVERY active user — the
    2026-06-01 public-launch broadcast (everyone gets every alert; the admin's
    curated TV watchlist constrains the universe at source).

    MASTER-WATCHLIST MODE (PER_USER_WATCHLIST_ALERTS on) — rolled out to ALL
    users: each user WITH a watchlist gets ONLY their watchlist symbols; users
    with an EMPTY watchlist fall back to the full broadcast (no dark feeds while
    onboarding — they see alerts until they curate a list). NO Telegram
    requirement — the in-app feed is the channel; Telegram/push are bonuses for
    those who linked them. NO admin exemption. The TV master list is the UNION of
    all users' symbols (synced via /master-symbols) so the Pine fires for any of
    them; this maps each fired symbol back to its watchers. Matching is NORMALIZED
    (uppercase, strip non-alphanumerics) so ETH-USD == ETHUSD.

    FLAG-GATED for safe rollout: default off = NO behaviour change (broadcast).
    Flip PER_USER_WATCHLIST_ALERTS=true on Railway to enable; flip off to revert
    instantly, no redeploy. (#248 — reinstates the per-user filter that was
    removed 2026-06-01, behind the flag this time.)
    """
    import os
    import re
    from sqlalchemy import or_
    from sqlalchemy.orm import selectinload
    from app.models.user import User

    per_user = os.getenv("PER_USER_WATCHLIST_ALERTS", "false").strip().lower() in (
        "1", "true", "yes", "on",
    )

    from app.dependencies import MASTER_WATCHLIST_EMAIL

    if not per_user:
        _ = symbol  # broadcast — symbol unused
        result = await db.execute(select(User).options(selectinload(User.subscription))
                                  .where(User.email != MASTER_WATCHLIST_EMAIL))
        return result.scalars().all()

    # Per-user mode, rolled out to ALL users: deliver to users who watch this
    # symbol, PLUS users with an EMPTY watchlist (broadcast fallback — no dark
    # feeds while onboarding). No Telegram requirement (the in-app feed is the
    # channel), no admin exemption.
    from app.models.watchlist import WatchlistItem

    def _norm(s: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", (s or "").upper())

    target = _norm(symbol)
    rows = (await db.execute(select(WatchlistItem.user_id, WatchlistItem.symbol))).all()
    users_with_wl = {uid for uid, _sym in rows}                    # curated any list
    matching = {uid for uid, sym in rows if _norm(sym) == target}  # watch THIS symbol

    stmt = (
        select(User)
        .options(selectinload(User.subscription))
        # watches THIS symbol · OR empty-watchlist onboarding fallback
        .where(or_(User.id.in_(matching), User.id.notin_(users_with_wl)))
        .where(User.email != MASTER_WATCHLIST_EMAIL)   # universe holder, not a recipient
    )
    result = await db.execute(stmt)
    return result.scalars().all()


def _tier_grade_blocked(user, grade) -> bool:
    """Tier-floor gate — PERMANENTLY DISABLED 2026-06-01 per founder request.

    Public-access launch: every signed-up user receives every grade in
    Telegram + push. The only filters left in the routing path are:
      - alert_type_config global toggles (admin-curated catalog)
      - per-user Telegram chat-id linking (no chat-id → no Telegram DM)
      - per-user push subscription (no subscription → no push)

    Tier-based monetization will return later if/when paid plans exist;
    for now the founder wants every user fully exposed to the signal feed
    to drive engagement before deciding what to charge for.
    """
    _ = user, grade
    return False


_MA_TAG_SUFFIX_RE = __import__("re").compile(r"(\d+)([ES])")


def _ma_tag_to_suffix(raw_ma_tag: str) -> str:
    """Convert raw Pine ma_tag to an alert_type suffix.

    Examples:
        "100E"   -> "_ema100"
        "8E"     -> "_ema8"
        "8E21E"  -> "_ema8_ema21"   (confluence: multiple MAs same bar)
        "50S"    -> "_sma50"
        ""       -> ""              (rules without MAs — VWAP reclaim etc.)

    Suffix lets identity dedup distinguish EMA50 rejection from EMA100
    rejection without a price-band check (each MA is its own setup).
    """
    if not raw_ma_tag:
        return ""
    matches = _MA_TAG_SUFFIX_RE.findall(raw_ma_tag)
    if not matches:
        return ""
    parts = [f"{'ema' if kind == 'E' else 'sma'}{num}" for num, kind in matches]
    return "_" + "_".join(parts)


# ---------------------------------------------------------------------------
# Routing logic — SPY-only SHORT gate.
# User direction 2026-05-18: equity SHORTs are pure noise on chop days
# regardless of SPY regime. Hard-drop all non-SPY shorts. On SPY, only
# the 4 structural rules below fire (max 4 SPY SHORTs/day, one per type).
# ---------------------------------------------------------------------------


# Alert allow-list (2026-05-19) — only PDH/PDL exact types AND MA/EMA
# bounce/rejection prefix matches are delivered. Everything else (VWAP,
# open-line, weekly/monthly HTF, proximity NOTICEs, etc.) is dropped
# server-side regardless of what Pine fires.
#
# User directives:
#   • 2026-05-19a: "disable all alerts except pdh, pdl, that's it."
#   • 2026-05-19b: "also allow mas/ema alerts" — added MA prefixes below.
#
# Combined with the SHORT gate, the effective delivery matrix is:
#   • BUY  on any symbol  → tv_staged_pdh_break, tv_staged_pdl_reclaim,
#                           tv_ma_bounce_long_v3_<MA suffix>
#   • SHORT on SPY only   → tv_staged_pdh_rejection, tv_staged_pdh_failed_short,
#                           tv_staged_pdl_break
#                           (MA rejection SHORT NOT in SPY whitelist per
#                           prior "leave ema for nw could be noisy" guidance)
#   • SHORT on non-SPY    → all dropped
#   • Anything else       → dropped
_ALLOWED_ALERT_TYPES = {
    # Daily PDH/PDL staged events.
    "tv_staged_pdh_break",
    "tv_staged_pdh_rejection",
    "tv_staged_pdh_failed_short",
    "tv_staged_pdl_break",
    "tv_staged_pdl_reclaim",
    # Weekly + Monthly staged events (S1 item 2, 2026-05-20) — re-enabled
    # now that S0 position-relative direction is correct. W/M crossings are
    # low-frequency structural events, not noise.
    "tv_staged_pwh_break",
    "tv_staged_pwh_rejection",
    "tv_staged_pwh_failed_short",
    "tv_staged_pwl_break",
    "tv_staged_pwl_reclaim",
    "tv_staged_pmh_break",
    "tv_staged_pmh_rejection",
    "tv_staged_pmh_failed_short",
    "tv_staged_pml_break",
    "tv_staged_pml_reclaim",
    # S1 (2026-05-20) — collapsed HTF level alerts. The 8 per-level
    # hold/wick alerts fire as one tv_htf_support_held (BUY); the 4
    # per-level proximity NOTICEs fire as one tv_htf_proximity (NOTICE).
    "tv_htf_support_held",
    "tv_htf_proximity",
    # Uptrend pullback continuation (2026-05-20) — BUY, from ma-ema-daily.
    "tv_pullback_long",
    # Open-line alerts (2026-05-21) — re-enabled, gated per-type by the
    # alert_type_config table. Listed here only as the static fallback.
    "tv_open_reclaimed",
    "tv_open_held",
    "tv_open_wick_reclaim",
    "tv_open_lost",
}

# Prefix matches for the allow-list. Alert types with these prefixes
# (regardless of MA-tag suffix like `_ema50` or `_ema8_ema21`) are allowed.
# Proximity variants (2026-05-20) deliver as NOTICE — informational
# "price holding near an MA" heads-ups, no trade box.
_ALLOWED_ALERT_TYPE_PREFIXES = (
    "tv_ma_bounce_long_v3",
    "tv_ma_rejection_short_v3",
    "tv_ma_proximity_long_v3",
    "tv_ma_proximity_short_v3",
)

# Prefix families as base keys (no tv_ prefix) — mirrors PREFIX_FAMILIES in
# app/models/alert_type_config.py. Kept local so this module has no
# top-level app.* import (preserves test-import isolation).
_PREFIX_FAMILIES = (
    "ma_bounce_long_v3",
    "ma_rejection_short_v3",
    "ma_proximity_long_v3",
    "ma_proximity_short_v3",
)

# MA families split per moving average — each EMA has its own toggle, all SMAs
# share one. Mirrors MA_SPLIT_FAMILIES in app/models/alert_type_config.py.
_MA_SPLIT_FAMILIES = (
    "ma_bounce_long_v3",
    "ma_proximity_long_v3",
    "ma_rejection_short_v3",
)


def _ma_config_keys(base: str) -> Optional[list[str]]:
    """Map an MA-split-family alert base (no `tv_` prefix) to its
    alert_type_config keys — one per MA. Confluence alerts (e.g.
    `..._ema8_ema21`) carry several; each EMA maps to its own key, every SMA
    to the shared `<family>_sma` key. Returns None if `base` is not a
    split-family alert.
    """
    for fam in _MA_SPLIT_FAMILIES:
        if base == fam or base.startswith(fam + "_"):
            suffix = base[len(fam):].lstrip("_")  # "ema8" / "ema8_ema21" / "sma50"
            keys: list[str] = []
            for tok in (t for t in suffix.split("_") if t):
                if tok.startswith("sma"):
                    keys.append(fam + "_" + tok)  # #282: per-SMA toggle (sma50/sma200), not shared _sma
                elif tok.startswith("ema"):
                    keys.append(fam + "_" + tok)
            return keys or [fam]
    return None


def _is_allowed_alert_type(alert_type: str, enabled: set[str] | None = None) -> bool:
    """True if the alert_type should be delivered.

    When `enabled` is given (the set of enabled base keys from the
    alert_type_config table) it is authoritative — per-type toggles. MA
    families are matched per moving average; a confluence alert routes if
    ANY of its MAs is enabled. When `enabled` is None (a DB read failed)
    fall back to the static allow-list so delivery never goes fully dark.
    """
    if enabled is None:
        if alert_type in _ALLOWED_ALERT_TYPES:
            return True
        return any(alert_type.startswith(p) for p in _ALLOWED_ALERT_TYPE_PREFIXES)
    base = alert_type[3:] if alert_type.startswith("tv_") else alert_type
    ma_keys = _ma_config_keys(base)
    if ma_keys is not None:
        return any(k in enabled for k in ma_keys)
    if base in enabled:
        return True
    return any(base.startswith(p) and p in enabled for p in _PREFIX_FAMILIES)


# SPY SHORT structural whitelist — subset of _ALLOWED_ALERT_TYPES that are
# valid SHORT entries. Non-whitelisted SPY shorts are dropped (no NOTICE
# downgrade). VWAP reject was removed 2026-05-19 alongside the PDH/PDL-only
# allow-list switch.
# Weekly + Monthly SHORT structural rules added 2026-05-20 (S1 item 2) —
# "SPY shorts at any structural level" applies to W/M levels too, not just
# daily. Each fires once per session (16h dedup window, see below).
_SPY_SHORT_ACTION_RULES = {
    "tv_staged_pdh_rejection",
    "tv_staged_pdh_failed_short",
    "tv_staged_pdl_break",
    "tv_staged_pwh_rejection",
    "tv_staged_pwh_failed_short",
    "tv_staged_pwl_break",
    "tv_staged_pmh_rejection",
    "tv_staged_pmh_failed_short",
    "tv_staged_pml_break",
}

# Symbols allowed to fire SHORTs (spec 61, 2026-06-06). Was SPY-only; extended
# to the index set + BTC (24/7, so the short logic can be validated overnight).
# Normalized form (BTC-USD) — the adapter normalizes before routing. Env-editable.
INDEX_SHORT_ALLOWLIST: frozenset[str] = frozenset(
    s.strip().upper()
    for s in os.getenv("INDEX_SHORT_ALLOWLIST", "SPY,QQQ,IWM,BTC-USD").split(",")
    if s.strip()
)


async def _route_alert(sig) -> tuple[bool, Optional[str]]:
    """Decide whether to deliver an alert and whether to downgrade direction.

    Returns:
        (deliver, downgrade)
        - (True, None)   → deliver as-is (ACTION)
        - (False, None)  → suppress entirely (no DB row, no Telegram)

    Rules:
        - BUY / LONG / NOTICE                     → ACTION
        - SHORT, MA rejection (tv_ma_*short*)     → ACTION (any symbol)
        - SHORT, structural, index symbol, wl rule → ACTION
        - SHORT, structural, anything else        → DROP
    """
    direction = (sig.direction or "").upper()

    if direction not in ("SHORT", "SELL"):
        return True, None

    rule = (getattr(sig, "_tv_rule", "") or "").strip()
    rule_full = f"tv_{rule}" if rule and not rule.startswith("tv_") else rule

    # MA REJECTION shorts (ma_rejection_short_v3*) are first-class on ANY symbol
    # (re-enabled 2026-06-09 — an MA is resistance from below, the mirror of the
    # bounce long). Delivery is shaped downstream by the SPY-trend gate + dedup,
    # not by an index whitelist.
    if rule_full.startswith("tv_ma_") and "short" in rule_full:
        return True, None

    # 4h RC rejection SHORT — symbol-gated by its own Settings allowlist
    # (rc_4h_short_symbols, default SPY,DRAM), applied downstream, NOT by the
    # structural index whitelist. Let it pass here so the allowlist decides.
    if rule_full.startswith("tv_rc_4h"):
        return True, None

    # 4h day-trade shorts (fourh_reject / fourh_breakdn) — first-class on ANY symbol
    # (crypto + stocks). The 4h system is MASTER_OPTIN ("enable the type = deliver it"),
    # so it is NOT subject to the SPY-only structural index whitelist below. Without this
    # a crypto fourh SHORT was dropped here with no DB row even though the Pine fired it
    # and TV reported "delivered" (2026-07-26, user: "fire short for all items, no exceptions").
    if rule_full.startswith("tv_fourh"):
        return True, None

    # TBA failed-break shorts (trader, 2027-01-01: the failed break IS
    # the short entry — price pushes beyond a level/SMA, then closes
    # back through it). First-class on ANY symbol, like the fourh
    # shorts: the per-user type toggle is the enable authority, not
    # the structural index whitelist.
    if rule_full.startswith("tv_swing_") and "failed_break" in rule_full:
        return True, None

    # Structural shorts (PDL break / PDH rejection …) stay INDEX-only for now.
    if (sig.symbol or "").upper() not in INDEX_SHORT_ALLOWLIST:
        return False, None
    if rule_full in _SPY_SHORT_ACTION_RULES:
        return True, None
    return False, None


async def _symbol_session_already_fired(
    db,
    user_id: int,
    symbol: str,
    direction: str,
    session_date: str,
) -> bool:
    """True if ANY alert for (user, symbol, direction) already fired this
    session. Broader than _alert_already_fired — doesn't care about
    alert_type, so an MA bounce gets suppressed if a PDH break already
    fired (and vice versa) on the same symbol+direction same session.

    This is the primary chop-day noise reducer: ETH-USD bouncing off
    EMA5/EMA10/EMA21/EMA50/SMA50 across the day fires ONE alert, not 5–11.

    Opposite-direction alerts (BUY → SHORT) pass through — those represent
    a regime change worth signaling.
    """
    from app.models.alert import Alert

    stmt = select(Alert.id).where(
        Alert.user_id == user_id,
        Alert.symbol == symbol,
        Alert.direction == direction,
        Alert.session_date == session_date,
    ).limit(1)
    result = await db.execute(stmt)
    return result.scalar_one_or_none() is not None


# Level alert types that get the R-distance price-band check on identity dedup.
# When one of these re-fires within the time window, we ALSO check whether the
# new entry is more than 1R away from the prior entry (R = prior |entry-stop|).
# Inside 1R = same chop, suppress. Outside 1R = price genuinely moved, allow.
# Rationale (2026-05-18): NFLX PDH break fired 14:50 @ 89.68 and 20:00 @ 89.68
# (0% spread, 5h apart) — pure time dedup was too permissive. R-scaling means
# a $0.50 spread is huge on NFLX (R≈$0.32) but tiny on SPY (R≈$1.60).
_LEVEL_ALERT_TYPES_FOR_PRICE_BAND = {
    "tv_staged_pdh_break",
    "tv_staged_pdh_reclaim",
    "tv_staged_pdh_rejection",
    "tv_staged_pdh_failed_short",
    "tv_staged_pdl_break",
    "tv_staged_pdl_reclaim",
    "tv_staged_pwh_break",
    "tv_staged_pwh_reclaim",
    "tv_staged_pwl_reclaim",
    "tv_staged_pmh_break",
    "tv_staged_pmh_reclaim",
    "tv_staged_pml_reclaim",
    "tv_staged_pdl_proximity",
    "tv_staged_pwl_proximity",
    # TBA family (2027-01-01) — in the band set so the TBA same-level
    # repeat guard suppresses only within-1R re-fires, never a fresh
    # level 1R+ away.
    "tv_swing_tba_breakout",
    "tv_swing_sma8_support",
    "tv_swing_sma21_support",
    "tv_swing_sma50_support",
    "tv_swing_pdl_reclaim",
    "tv_swing_pdh_breakout",
    "tv_swing_pwl_reclaim",
    "tv_swing_pwh_breakout",
    "tv_swing_pwh_breakout_retest",
    "tv_swing_pml_reclaim",
    "tv_swing_pmh_breakout",
    "tv_swing_pmh_breakout_retest",
    "tv_swing_pdh_reclaim",
    "tv_swing_pwh_reclaim",
    "tv_swing_pmh_reclaim",
    "tv_swing_pdh_failed_break",
    "tv_swing_pdl_failed_break",
    "tv_swing_pwh_failed_break",
    "tv_swing_pwl_failed_break",
    "tv_swing_pmh_failed_break",
    "tv_swing_pml_failed_break",
    "tv_swing_sma21_reclaim",
    "tv_swing_sma50_reclaim",
    "tv_swing_sma21_failed_break",
    "tv_swing_sma50_failed_break",
}


def _is_chop_refire(
    alert_type: str,
    new_entry: Optional[float],
    prior_entry: Optional[float],
    prior_stop: Optional[float],
) -> bool:
    """Pure R-distance band check. Returns True if a re-fire should be
    suppressed as chop (within 1R of prior entry).

    Decision tree:
      • alert_type not in level scope → True  (defer to time dedup)
      • can't compute prior R (missing data or zero distance) → True
      • |new_entry - prior_entry| < prior_R → True  (chop, suppress)
      • >= prior_R → False  (price moved beyond 1R, allow re-fire)
    """
    if (
        alert_type not in _LEVEL_ALERT_TYPES_FOR_PRICE_BAND
        or new_entry is None
        or prior_entry is None
        or prior_stop is None
        or prior_entry == prior_stop
    ):
        return True
    prior_r = abs(prior_entry - prior_stop)
    return abs(new_entry - prior_entry) < prior_r


async def _daily_fire_cap_exceeded(
    db, user_id: int, symbol: str, alert_type: str, session_date: str, cap: int,
) -> bool:
    """True if this (symbol, alert_type) has already fired `cap` times today.

    Counts only delivered rows (suppressed_reason IS NULL) so cap = 2 means
    "at most 2 actual Telegram alerts per symbol per day per type". The 3rd+
    fires are treated as chop and dropped.
    """
    from app.models.alert import Alert
    from sqlalchemy import func as sa_func
    stmt = select(sa_func.count(Alert.id)).where(
        Alert.user_id == user_id,
        Alert.symbol == symbol,
        Alert.alert_type == alert_type,
        Alert.session_date == session_date,
        Alert.suppressed_reason.is_(None),
    )
    result = await db.execute(stmt)
    count = result.scalar_one() or 0
    return count >= cap


async def _alert_already_fired(
    db,
    user_id: int,
    symbol: str,
    direction: str,
    alert_type: str,
    window: timedelta,
    new_entry: Optional[float] = None,
    new_stop: Optional[float] = None,
) -> bool:
    """True if this exact (user, symbol, direction, alert_type) fired recently.

    Identity-based dedup with optional R-distance price-band check for
    level alerts (see _is_chop_refire): a re-fire within 1R of the prior
    entry is suppressed as chop; >= 1R away is treated as a fresh re-test
    and passes through.

    The alert_type carries the MA tag (e.g.,
    tv_ma_rejection_short_v3_ema100), so same MA + same direction = same
    setup. Different MAs (ema50 vs ema100) and opposite directions get
    different alert_types and fire independently.
    """
    from app.models.alert import Alert

    cutoff = datetime.utcnow() - window
    stmt = select(Alert.entry, Alert.stop).where(
        Alert.user_id == user_id,
        Alert.symbol == symbol,
        Alert.direction == direction,
        Alert.alert_type == alert_type,
        Alert.created_at >= cutoff,
    ).order_by(Alert.created_at.desc()).limit(1)
    result = await db.execute(stmt)
    row = result.first()
    if row is None:
        return False

    prior_entry, prior_stop = row
    return _is_chop_refire(alert_type, new_entry, prior_entry, prior_stop)


# Public exports for tests
__all__ = [
    "router",
    "TVWebhookPayload",
    "_is_allowed_ip",
    "_ma_tag_to_suffix",
    "_alert_already_fired",
    "_symbol_session_already_fired",
    "_route_alert",
    "_SPY_SHORT_ACTION_RULES",
    "_is_chop_refire",
    "_LEVEL_ALERT_TYPES_FOR_PRICE_BAND",
    "_ALLOWED_ALERT_TYPES",
    "_ALLOWED_ALERT_TYPE_PREFIXES",
    "_is_allowed_alert_type",
]
