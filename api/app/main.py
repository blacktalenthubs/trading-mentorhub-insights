"""FastAPI application factory."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.config import get_settings
from app.rate_limit import limiter

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown lifecycle hook — creates tables + starts monitor."""
    settings = get_settings()

    from app.database import Base, engine
    # Import all models so Base.metadata knows about them.
    # MUST use `as` aliases: the bare `import app.models` form binds the name
    # `app` as a LOCAL in this function, shadowing the `app: FastAPI` parameter —
    # which made `app.state.… = …` below throw AttributeError and silently kill
    # the entire scheduler (candle pings, EOD cleanup, swing scan). Aliasing
    # binds the alias, not `app`, so the FastAPI instance stays in scope.
    import app.models as _m_models  # noqa: F401
    import app.models.journal as _m_journal  # noqa: F401
    import app.models.screener as _m_screener  # noqa: F401  # spec 62 — screener_universe + screener_snapshot
    import app.models.regime_config as _m_regime  # noqa: F401  # spec 61 — gate exempt allow-lists
    import app.models.daily_target as _m_daily  # noqa: F401  # Daily Target self-report

    # Auto-create new tables (usage_limits etc.) and add missing columns
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Seed the alert-type enablement catalogue (idempotent — never
        # overwrites existing rows, so user toggles persist).
        try:
            from app.models.alert_type_config import seed_alert_type_config
            await seed_alert_type_config(conn)
            logger.info("Alert type config seeded/verified")
        except Exception as e:
            logger.warning("Alert type config seed skipped: %s", e)

        # Seed the regime-gate exempt allow-lists (idempotent — admin edits persist).
        try:
            from app.models.regime_config import seed_regime_config
            await seed_regime_config(conn)
            logger.info("Regime config seeded/verified")
        except Exception as e:
            logger.warning("Regime config seed skipped: %s", e)

        # Spec 58 (2026-05-23) — retirement is now handled by
        # OBSOLETE_ALERT_TYPES in alert_type_config.py, which DELETES
        # retired rows during seed_alert_type_config() above. The earlier
        # soft-disable migration here had a tv_ prefix bug AND was
        # superseded by the cleaner DELETE approach. Block removed.
        # Migration: add trial_ends_at column if missing (idempotent)
        from sqlalchemy import text
        try:
            await conn.execute(text(
                "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS trial_ends_at TIMESTAMP"
            ))
            logger.info("Migration: trial_ends_at column ensured")
        except Exception as e:
            logger.warning("Migration ALTER TABLE trial_ends_at: %s", e)

        # Migration (May 2026): add watchlist.group_id FK for sector groups.
        # create_all() doesn't ALTER existing tables, so this is needed for
        # databases that pre-date the watchlist_group feature.
        try:
            await conn.execute(text(
                "ALTER TABLE watchlist ADD COLUMN IF NOT EXISTS group_id INTEGER "
                "REFERENCES watchlist_group(id) ON DELETE SET NULL"
            ))
            logger.info("Migration: watchlist.group_id column ensured")
        except Exception as e:
            logger.warning("Migration ALTER TABLE watchlist.group_id: %s", e)

        # Focus TIER (2026-10-01): 1 = A (core → Telegram), 2 = B (watch → app feed only).
        # Backfill every EXISTING focus name to A so delivery is unchanged until the trader
        # deliberately demotes names to B; new focus stars default to B in the API.
        try:
            await conn.execute(text(
                "ALTER TABLE watchlist ADD COLUMN IF NOT EXISTS focus_tier SMALLINT"
            ))
            await conn.execute(text(
                "UPDATE watchlist SET focus_tier = 1 WHERE focus = TRUE AND focus_tier IS NULL"
            ))
            logger.info("Migration: watchlist.focus_tier column ensured + existing focus→A")
        except Exception as e:
            logger.warning("Migration ALTER TABLE watchlist.focus_tier: %s", e)

        # Give existing free users a 3-day trial (one-time migration)
        try:
            result = await conn.execute(text(
                "UPDATE subscriptions SET trial_ends_at = NOW() + INTERVAL '3 days' "
                "WHERE tier = 'free' AND status = 'active' AND trial_ends_at IS NULL"
            ))
            if result.rowcount and result.rowcount > 0:
                logger.info("Migration: gave %d free users a 3-day trial", result.rowcount)
        except Exception:
            pass  # SQLite uses different syntax; fine for dev

        # Migration: add referral_code to users if missing
        try:
            await conn.execute(text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_code VARCHAR(20)"
            ))
        except Exception:
            pass

        # Migration: add user_id to real_trades if missing (V1 table didn't have it)
        try:
            await conn.execute(text(
                "ALTER TABLE real_trades ADD COLUMN IF NOT EXISTS user_id INTEGER"
            ))
        except Exception:
            pass

        # Migration: add auto_analysis_enabled to users
        try:
            await conn.execute(text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS auto_analysis_enabled INTEGER DEFAULT 0"
            ))
        except Exception:
            pass

        # (Master Alerts opt-in RETIRED 2026-07-02 — feature removed; delivery is purely
        # per-user watchlist. The users.master_alerts column is left dormant, not dropped.)

        # Migration: chart_levels columns — a prod table predating user_id (and
        # label/color/created_at) 500s every /charts/levels query (create_all
        # never ALTERs existing tables). user_id was the actual missing column.
        for col_def in [
            "ALTER TABLE chart_levels ADD COLUMN IF NOT EXISTS user_id INTEGER",
            "ALTER TABLE chart_levels ADD COLUMN IF NOT EXISTS label VARCHAR(100) DEFAULT ''",
            "ALTER TABLE chart_levels ADD COLUMN IF NOT EXISTS color VARCHAR(20) DEFAULT '#3498db'",
            "ALTER TABLE chart_levels ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT NOW()",
            "CREATE INDEX IF NOT EXISTS ix_chart_levels_user_id ON chart_levels(user_id)",
        ]:
            try:
                await conn.execute(text(col_def))
            except Exception:
                pass

        # Migration: broker-import provenance on daily_trades. The Robinhood
        # daily job upserts by external_id, so the unique index is what makes a
        # re-run a no-op instead of a duplicate row on the Daily Target page.
        for col_def in [
            "ALTER TABLE daily_trades ADD COLUMN IF NOT EXISTS external_id VARCHAR(120)",
            "ALTER TABLE daily_trades ADD COLUMN IF NOT EXISTS source VARCHAR(20) DEFAULT 'manual'",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_trades_external "
            "ON daily_trades(user_id, external_id)",
        ]:
            try:
                await conn.execute(text(col_def))
            except Exception:
                pass

        # Migration: structured AI brief + extra metrics on symbol_fundamentals
        for col_def in [
            "ALTER TABLE symbol_fundamentals ADD COLUMN IF NOT EXISTS ai_brief TEXT",
            "ALTER TABLE symbol_fundamentals ADD COLUMN IF NOT EXISTS ai_generated_at TIMESTAMP",
            "ALTER TABLE symbol_fundamentals ADD COLUMN IF NOT EXISTS metrics_json TEXT",
        ]:
            try:
                await conn.execute(text(col_def))
            except Exception:
                pass

        # Migration: first-touch UTM attribution on site_visits — so admin can see
        # which posts (Twitter/TikTok/campaigns) actually drive traffic, not just signups.
        for col_def in [
            "ALTER TABLE site_visits ADD COLUMN IF NOT EXISTS utm_source VARCHAR(80)",
            "ALTER TABLE site_visits ADD COLUMN IF NOT EXISTS utm_medium VARCHAR(80)",
            "ALTER TABLE site_visits ADD COLUMN IF NOT EXISTS utm_campaign VARCHAR(120)",
            "CREATE INDEX IF NOT EXISTS ix_site_visits_utm_source ON site_visits(utm_source)",
        ]:
            try:
                await conn.execute(text(col_def))
            except Exception:
                pass

        # Migration: per-user SHORT allowlist.
        for col_def in [
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS short_symbols VARCHAR(2000) DEFAULT ''",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS orb_symbols VARCHAR(2000) DEFAULT ''",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS open_bracket_symbols VARCHAR(2000) DEFAULT ''",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS open_bracket_all BOOLEAN",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS daily_target REAL DEFAULT 4000",
            "ALTER TABLE daily_trades ADD COLUMN IF NOT EXISTS quantity REAL",
            "ALTER TABLE daily_trades ADD COLUMN IF NOT EXISTS position_size REAL",
            "ALTER TABLE daily_trades ADD COLUMN IF NOT EXISTS trade_type VARCHAR(10) DEFAULT 'day'",
            "ALTER TABLE daily_trades ADD COLUMN IF NOT EXISTS chart_image TEXT",
            "ALTER TABLE daily_trades ADD COLUMN IF NOT EXISTS is_open BOOLEAN DEFAULT FALSE",
            "ALTER TABLE daily_trades ADD COLUMN IF NOT EXISTS target VARCHAR(60)",
            "ALTER TABLE daily_trades ADD COLUMN IF NOT EXISTS stop VARCHAR(60)",
            "ALTER TABLE daily_trades ALTER COLUMN note TYPE TEXT",
        ]:
            try:
                await conn.execute(text(col_def))
            except Exception:
                pass

        # Migration: swing alert refresh columns
        for col_def in [
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS setup_level REAL",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS setup_condition TEXT",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS refreshed_entry REAL",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS refreshed_stop REAL",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS refreshed_at TIMESTAMP",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS gap_invalidated INTEGER DEFAULT 0",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS gap_pct REAL",
            "ALTER TABLE swing_trades ADD COLUMN IF NOT EXISTS setup_level REAL",
            "ALTER TABLE swing_trades ADD COLUMN IF NOT EXISTS setup_condition TEXT",
            "ALTER TABLE swing_trades ADD COLUMN IF NOT EXISTS refreshed_entry REAL",
            # Premium features: confluence, entry guidance, trade journal
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS confluence_score INTEGER DEFAULT 0",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS confluence_label TEXT",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS outcome VARCHAR(20)",
            # User-supplied exit price → real R-multiple per Took alert (Trades page)
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS exit_price REAL",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS entry_guidance TEXT",
            # P3: record suppressed_reason for tagged signals (noise, stale, overhead MA)
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS suppressed_reason VARCHAR(200)",
            # TV alert lifecycle notifications: stamped when T1/T2/stop hit and Telegram fired
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS t1_notified_at TIMESTAMP",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS t2_notified_at TIMESTAMP",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS stop_notified_at TIMESTAMP",
            # TV v2 Pine: order-flow payload fields. Numeric values stored so
            # the alert tuner can correlate exact thresholds to outcomes.
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS volume_ratio REAL",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS cvd_delta REAL",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS cvd_diverging INTEGER DEFAULT 0",
            # Spec 58 (2026-05-24) — surface day-type stage + VWAP slope on the
            # Telegram message. Stored numerically so the EOD analytics can
            # correlate stage/slope thresholds with outcomes.
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS stage TEXT",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS vwap_slope_pct REAL",
            # Inside-day flag (today_open between PDH and PDL) — surfaces on
            # Telegram so the trader knows the day is structurally range-bound,
            # which means scalp levels rather than chase breakouts.
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS inside_day INTEGER DEFAULT 0",
            # Setup grade — A/B/C from vol+slope. Spec 61 follow-up. Default 'C'
            # for legacy rows; the startup backfill below recomputes from existing
            # vol_ratio + vwap_slope_pct so historical fires aren't all stuck at C.
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS grade VARCHAR(1) DEFAULT 'C'",
            # User-level minimum grade filter (A/B/C). 'C' = no filter.
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS min_alert_grade VARCHAR(1) DEFAULT 'C'",
            # Real outcome backfill columns — Feature 2. Computed nightly from
            # post-fire Alpaca intraday bars; NOT the synthetic fixed-% T1/T2.
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS real_outcome VARCHAR(20)",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS mfe_r REAL",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS mae_r REAL",
            # Timing of the post-signal excursion (when the high/low landed + minutes to peak).
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS mfe_at TIMESTAMP",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS mae_at TIMESTAMP",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS minutes_to_mfe INTEGER",
            # Delivery channel for focus tiers: 'telegram' (tier-A) | 'app' (tier-B, feed-only).
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS channel VARCHAR(10)",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS outcome_computed_at TIMESTAMP",
            # Strategy Analysis — real close-to-close forward returns (EOD + EOW).
            # Computed by analytics/forward_returns.py; baseline is the fire price.
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS ret_eod_pct REAL",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS ret_eow_pct REAL",
            "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS fwd_returns_computed_at TIMESTAMP",
            # Spec 62 — screener snapshot kind (in_play | swing)
            "ALTER TABLE screener_snapshot ADD COLUMN IF NOT EXISTS kind VARCHAR(16) DEFAULT 'in_play'",
            # iOS APNs push notifications (Capacitor mobile app) — 2026-05-26
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS apns_token VARCHAR(200)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS apns_enabled BOOLEAN DEFAULT FALSE",
            # Per-user SPY 8/21 market gate (opt-in, default OFF)
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS market_gate_enabled BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS market_gate_exempt VARCHAR(2000) DEFAULT ''",
            # Coach message history persistence
            """CREATE TABLE IF NOT EXISTS coach_messages (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                symbol VARCHAR(20),
                role VARCHAR(10) NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT NOW()
            )""",
            # Attribution columns — track signup source
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS attribution_source VARCHAR(100)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS attribution_medium VARCHAR(100)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS attribution_campaign VARCHAR(200)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS attribution_referrer VARCHAR(500)",
            # AI Alert Filters (Spec 36)
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS min_conviction VARCHAR(10) DEFAULT 'medium'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS wait_alerts_enabled BOOLEAN DEFAULT TRUE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS alert_directions VARCHAR(100) DEFAULT 'LONG,SHORT,RESISTANCE,EXIT'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS default_portfolio_size REAL DEFAULT 50000",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS default_risk_pct REAL DEFAULT 1.0",
            # Spec 38 — swing alerts opt-in (default ON)
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS swing_alerts_enabled BOOLEAN DEFAULT TRUE",
            # Per-alert-type channel routing (JSON blob) — NULL = legacy telegram-only behavior
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS notification_routing VARCHAR(500)",
            # Per-symbol Telegram override for AI Updates (default SPY)
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS telegram_update_symbols VARCHAR(500) DEFAULT 'SPY'",
            # OAuth (Google / Apple) — nullable so password-only accounts still validate
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS oauth_provider VARCHAR(16)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS oauth_sub VARCHAR(255)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_url VARCHAR(500)",
            "ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL",
            "CREATE INDEX IF NOT EXISTS ix_users_oauth_sub ON users (oauth_sub)",
            # Activation tracking — bumped on /auth/me (called by React Query
            # on every page load), so DAU/WAU and the day-30 active-user
            # target are queryable in plain SQL.
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMP",
            # Table to track one-shot data migrations so they don't re-run
            """CREATE TABLE IF NOT EXISTS migration_flags (
                flag_name VARCHAR(200) PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT NOW()
            )""",
            # Spec 35 — bump auto-trade setup_type column (AI returns long descriptions)
            "ALTER TABLE ai_auto_trades ALTER COLUMN setup_type TYPE VARCHAR(500)",
        ]:
            try:
                await conn.execute(text(col_def))
            except Exception as _e:
                logger.warning("Migration step skipped: %s — %s", col_def[:80], _e)

        # Backfill alerts.grade — VOLUME-ONLY (2026-06-17), matching
        # analytics/alert_grade.compute_grade. The old vwap-slope gate scored
        # support entries backwards, so it's dropped. Idempotent; re-runs every
        # deploy so historical rows re-grade to the volume tiers too.
        try:
            await conn.execute(text("""
                UPDATE alerts SET grade = CASE
                    WHEN COALESCE(volume_ratio, 0) >= 2.0 THEN 'A'
                    WHEN COALESCE(volume_ratio, 0) >= 1.5 THEN 'B'
                    ELSE 'C'
                END
            """))
            logger.info("Migration: alerts.grade backfilled (volume-only)")
        except Exception as e:
            logger.warning("Migration grade backfill skipped: %s", e)

        # Fix: auto_analysis_enabled may exist as INTEGER on prod from older schema.
        # Must drop default first, then alter type, then set new default.
        # Run separately with explicit logging so we know if it succeeded.
        try:
            # Check current type
            _type_check = await conn.execute(text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = 'users' AND column_name = 'auto_analysis_enabled'"
            ))
            _row = _type_check.fetchone()
            _current_type = _row[0] if _row else None
            logger.info("Migration: auto_analysis_enabled current type=%s", _current_type)
            if _current_type and _current_type.lower() in ("integer", "smallint", "bigint"):
                logger.info("Migration: converting auto_analysis_enabled INTEGER → BOOLEAN")
                await conn.execute(text(
                    "ALTER TABLE users ALTER COLUMN auto_analysis_enabled DROP DEFAULT"
                ))
                await conn.execute(text(
                    "ALTER TABLE users ALTER COLUMN auto_analysis_enabled TYPE BOOLEAN "
                    "USING (CASE WHEN auto_analysis_enabled = 0 THEN FALSE ELSE TRUE END)"
                ))
                await conn.execute(text(
                    "ALTER TABLE users ALTER COLUMN auto_analysis_enabled SET DEFAULT FALSE"
                ))
                logger.info("Migration: auto_analysis_enabled converted to BOOLEAN successfully")
        except Exception as _e:
            logger.error("Migration FAILED for auto_analysis_enabled type fix: %s", _e, exc_info=True)

        # Migration: sync V1 telegram_chat_id to V2 users table
        # Users who linked Telegram before the V2 sync fix have chat_id in
        # user_notification_prefs but not in users.telegram_chat_id
        try:
            result = await conn.execute(text(
                "UPDATE users SET telegram_chat_id = n.telegram_chat_id "
                "FROM user_notification_prefs n "
                "WHERE users.id = n.user_id "
                "AND n.telegram_chat_id IS NOT NULL "
                "AND n.telegram_chat_id != '' "
                "AND (users.telegram_chat_id IS NULL OR users.telegram_chat_id = '')"
            ))
            if result.rowcount and result.rowcount > 0:
                logger.info("Migration: synced %d telegram_chat_ids from V1 to V2", result.rowcount)
        except Exception:
            pass  # V1 table may not exist in fresh installs

        # One-shot backfill (Spec 36): the first rollout defaulted
        # wait_alerts_enabled=FALSE for everyone. That silently muted existing
        # users' AI Updates. Flip to TRUE — one time only — so existing users
        # aren't surprised. New users keep the TRUE default; anyone who has
        # explicitly set it (after this flag runs) won't be disturbed.
        try:
            flag = await conn.execute(text(
                "SELECT 1 FROM migration_flags WHERE flag_name = 'spec36_wait_default_true'"
            ))
            if not flag.fetchone():
                upd = await conn.execute(text(
                    "UPDATE users SET wait_alerts_enabled = TRUE WHERE wait_alerts_enabled = FALSE"
                ))
                await conn.execute(text(
                    "INSERT INTO migration_flags (flag_name) VALUES ('spec36_wait_default_true') "
                    "ON CONFLICT (flag_name) DO NOTHING"
                ))
                if upd.rowcount:
                    logger.info("Migration: flipped wait_alerts_enabled=TRUE for %d users", upd.rowcount)
        except Exception:
            logger.debug("Spec 36 backfill skipped", exc_info=True)

    logger.info("Database tables created/verified")

    # Background monitor — runs for both SQLite (dev) and Postgres (prod)
    scheduler = None
    sync_engine = None
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from app.background.monitor import poll_all_users

        if settings.DATABASE_URL.startswith("sqlite"):
            # SQLite: use sync engine directly (strip async driver)
            sync_url = settings.DATABASE_URL.replace("+aiosqlite", "")
            sync_engine = create_engine(sync_url, pool_pre_ping=True)
        else:
            # Postgres sync engine for the scheduler/poll. FORCE the psycopg2 driver: bare
            # postgresql:// now resolves to psycopg (v3) in current SQLAlchemy, which ISN'T
            # installed (only psycopg2-binary is) → create_engine threw ModuleNotFoundError,
            # aborting the WHOLE scheduler block (alert_monitor + all report jobs). 2026-09-30.
            sync_url = settings.DATABASE_URL
            for suffix in ("+asyncpg", "+psycopg2", "+psycopg"):
                sync_url = sync_url.replace(suffix, "")
            if sync_url.startswith("postgresql://"):
                sync_url = sync_url.replace("postgresql://", "postgresql+psycopg2://", 1)
            elif sync_url.startswith("postgres://"):
                sync_url = sync_url.replace("postgres://", "postgresql+psycopg2://", 1)
            sync_engine = create_engine(sync_url, pool_pre_ping=True)

        sync_session_factory = sessionmaker(bind=sync_engine)
        # Expose to routers (e.g. the manual /swing/scan trigger).
        app.state.sync_session_factory = sync_session_factory

        scheduler = BackgroundScheduler()
        # Start the scheduler + capture the main loop IMMEDIATELY, before any job
        # registration. The whole block below is one big try/except, so a single
        # unguarded throw used to skip scheduler.start() entirely → NO scheduled
        # jobs fired (in-play interval, swing cron, social cron all dead, while
        # manual background-task endpoints kept working). BackgroundScheduler
        # accepts add_job() after start(), so starting first is safe and makes
        # job registration failures non-fatal to the scheduler.
        try:
            import asyncio as _asyncio_early
            from app.services.screener_service import set_main_loop as _set_main_loop_early
            _set_main_loop_early(_asyncio_early.get_running_loop())
        except Exception:
            logger.exception("Failed to capture main loop for scheduler")
        scheduler.start()
        logger.info("Scheduler started (jobs register below; failures are non-fatal)")

        # Feature flag: RULE_ENGINE_ENABLED (default True). Set to "false"/"0" on Railway
        # to disable rule-based alerting and run AI-scan-only. No redeploy needed.
        import os as _os
        _rule_env = _os.environ.get("RULE_ENGINE_ENABLED", "true").strip().lower()
        RULE_ENGINE_ENABLED = _rule_env not in ("false", "0", "no", "off")
        try:
            from app.background import monitor as _mon_hb
            _mon_hb._HEARTBEAT["rule_engine"] = bool(RULE_ENGINE_ENABLED)
        except Exception:
            pass

        if RULE_ENGINE_ENABLED:
            logger.info("Rule engine ENABLED — rule-based alerts will fire alongside AI scan")
            # ROLLBACK 2026-09-29 — restored to the EXACT registration that ran for months
            # (direct poll_all_users; no watchdog/tick wrapper, no extra add_job kwargs). The
            # 09-28 watchdog refactor and its follow-ups broke this in prod; reverted wholesale.
            from app.background.monitor import poll_all_users as _poll
            scheduler.add_job(
                _poll, "interval", minutes=3, args=[sync_session_factory],
                id="alert_monitor", replace_existing=True,
            )
            # Also run immediately on startup so we don't wait 3 min
            scheduler.add_job(
                _poll, args=[sync_session_factory], id="alert_monitor_initial",
            )
            logger.info("alert_monitor registered (3-min poll) [rolled back to months-working form]")
        else:
            logger.warning(
                "Rule engine DISABLED (RULE_ENGINE_ENABLED=false). "
                "AI scan is the only source of alerts."
            )
        # SWING DISABLED — focus on day trade entries first.

        # Global Bottom-Watch level alerts (2026-06-26) — push to ALL users when a
        # notable name reclaims 30 RSI / goes oversold / taps its 200-MA. TWICE a day
        # (a daily-RSI signal doesn't need more): ~10:00 ET (morning, after the open
        # settles) and ~15:30 ET (before the close). Deduped once/symbol/event/day.
        # Own try/except so it can never break startup.
        try:
            from app.services.bottom_watch_alerts import scan_bottom_watch
            from apscheduler.triggers.cron import CronTrigger as _Cron
            from zoneinfo import ZoneInfo as _ZI
            _et = _ZI("America/New_York")
            scheduler.add_job(
                scan_bottom_watch, _Cron(hour=10, minute=0, day_of_week="mon-fri", timezone=_et),
                args=[sync_session_factory], id="bottom_watch_am", replace_existing=True,
            )
            scheduler.add_job(
                scan_bottom_watch, _Cron(hour=15, minute=30, day_of_week="mon-fri", timezone=_et),
                args=[sync_session_factory], id="bottom_watch_pm", replace_existing=True,
            )
            logger.info("Bottom-watch level-alert scan scheduled (10:00 ET + 15:30 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register bottom-watch scan job")

        # Nightly fundamentals refresh (2026-07-12) — keep the leaders-universe research fresh (EPS /
        # growth / margins / analyst recs / metrics for every watchlist symbol, incl. the ~183 curated
        # leaders now on the master list). with_ai=False so it's cheap — AI briefs stay on-demand (one
        # LLM call each). Runs in the app context where the models + session work. Self-contained imports.
        try:
            from analytics.fundamentals_refresh import refresh_all as _refresh_fund_all
            from apscheduler.triggers.cron import CronTrigger as _CronF
            from zoneinfo import ZoneInfo as _ZIF
            _etf = _ZIF("America/New_York")

            def _run_fundamentals_refresh():
                try:
                    _refresh_fund_all(sync_session_factory, with_ai=False)
                except Exception:
                    logger.exception("nightly fundamentals refresh failed")

            scheduler.add_job(
                _run_fundamentals_refresh, _CronF(hour=2, minute=0, timezone=_etf),
                id="fundamentals_refresh_nightly", replace_existing=True,
            )
            logger.info("Fundamentals refresh scheduled (02:00 ET nightly, with_ai=False)")
        except Exception:
            logger.exception("Failed to register fundamentals refresh job")

        # Minervini premarket scan (2026-09-13, user) — screen the master watchlist for
        # the 8-rule Trend Template + VCP base and post the qualifier digest to Telegram
        # before the open. Heavy (fetches ~150 daily histories via yfinance), so it runs
        # in the scheduler's thread, not the event loop. Self-contained + defensive: a
        # miss just logs and skips, never breaks startup or other jobs.
        try:
            from apscheduler.triggers.cron import CronTrigger as _CronM
            from zoneinfo import ZoneInfo as _ZIM
            _etm = _ZIM("America/New_York")

            def _run_minervini_scan():
                try:
                    import os as _os
                    import datetime as _dt
                    from analytics.minervini_scan import (
                        build_report as _mv_build, _fetch as _mv_fetch,
                        _format_telegram as _mv_fmt, _send_to_telegram as _mv_send,
                    )
                    from analytics.swing_setups_report import _watchlist as _mv_watchlist
                    _dsn = _os.environ.get("DATABASE_URL")
                    _syms = _mv_watchlist(_dsn) if _dsn else []
                    _bench = _mv_fetch("SPY")
                    if _bench is None or _bench.empty or not _syms:
                        logger.warning("minervini premarket scan skipped (no watchlist / bench)")
                        return
                    _rep = _mv_build(_syms, _mv_fetch, _bench["Close"].astype(float))
                    _mv_send(_mv_fmt(_rep, _dt.date.today().isoformat()))
                    logger.info("Minervini premarket scan posted (%d qualifiers)",
                                _rep["counts"]["qualified_8of8"])
                except Exception:
                    logger.exception("minervini premarket scan failed")

            scheduler.add_job(
                _run_minervini_scan, _CronM(hour=8, minute=47, day_of_week="mon-fri", timezone=_etm),
                id="minervini_premarket_scan", replace_existing=True,
            )
            logger.info("Minervini premarket scan scheduled (08:47 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register minervini scan job")

        # Gap scan (2026-09-13) — big (>=4%) gaps + the 3-2-1 setup. Publishes to
        # market_reports (Today tab) and posts a Telegram digest. Runs just after the
        # open + 10 min so the opening-range break is populated (Setup 1), and again
        # premarket for the 3-2-1 book. Self-contained + defensive.
        try:
            from apscheduler.triggers.cron import CronTrigger as _CronG
            from zoneinfo import ZoneInfo as _ZIG
            _etg = _ZIG("America/New_York")

            def _run_gap_scan(send_telegram: bool = True):
                try:
                    import os as _os
                    import datetime as _dt
                    from analytics.gap_scanner import scan as _g_scan, publish as _g_pub, _telegram as _g_tg
                    from analytics.minervini_scan import _send_to_telegram as _g_send
                    from analytics.swing_setups_report import _watchlist as _g_wl
                    _dsn = _os.environ.get("DATABASE_URL")
                    _syms = _g_wl(_dsn) if _dsn else []
                    if not _syms:
                        logger.warning("gap scan skipped (no watchlist)")
                        return
                    _rep = _g_scan(_syms, want_intraday=True)
                    _date = _dt.date.today().isoformat()
                    _g_pub(_rep, _date)          # always refresh the Today dashboard
                    # Telegram: deliver to the admin account(s) via the SAME per-user
                    # path the live alerts use (User.telegram_chat_id) — NOT the global
                    # TELEGRAM_CHAT_ID, which isn't set on this worker. Only send when
                    # there's something to report (skip the empty premarket ping).
                    _sent = 0
                    # SIGNALS-ONLY (2026-11-23): mute the gap-scan Telegram push when
                    # FOURH_ONLY_DELIVERY is on (default) — the Today dashboard still
                    # refreshes (_g_pub above); only the Telegram ping is suppressed.
                    _signals_only = os.environ.get("FOURH_ONLY_DELIVERY", "true").lower() == "true"
                    if send_telegram and not _signals_only and (_rep["gaps"] or _rep["setups"]):
                        _msg = _g_tg(_rep, _date)
                        try:
                            from sqlalchemy import select as _sel
                            from app.models.user import User as _User
                            from app.dependencies import ADMIN_EMAILS as _ADMINS
                            from alerting.notifier import _send_telegram_to as _tg1
                            with sync_session_factory() as _s:
                                _admins = _s.execute(
                                    _sel(_User).where(_User.email.in_(list(_ADMINS)))
                                ).scalars().all()
                            for _u in _admins:
                                if _u.telegram_enabled and _u.telegram_chat_id:
                                    _tg1(_msg, _u.telegram_chat_id, parse_mode="HTML")
                                    _sent += 1
                        except Exception:
                            logger.exception("gap telegram (admin per-user) failed")
                        if _sent == 0:
                            _g_send(_msg)   # fallback: global TELEGRAM_CHAT_ID if set
                    logger.info("Gap scan posted (%d gaps, %d 3-2-1, telegram=%s, admin_chats=%d)",
                                len(_rep["gaps"]), len(_rep["setups"]), send_telegram, _sent)
                except Exception:
                    logger.exception("gap scan failed")

            # Refresh through the day so the Today dashboard stays current: premarket
            # (3-2-1 book), open+11m (OR settled), late morning, midday, and into the
            # close. Telegram posts on the premarket + open runs; the intraday refreshes
            # publish only (no repeated pings). (h, m, telegram?)
            _gap_times = [(8, 43, True), (9, 41, True), (11, 15, False), (13, 30, False), (15, 20, False)]
            for _gi, (_gh, _gm, _gtg) in enumerate(_gap_times):
                def _mk(send):
                    def _job():
                        _run_gap_scan(send)
                    return _job
                scheduler.add_job(_mk(_gtg), _CronG(hour=_gh, minute=_gm, day_of_week="mon-fri", timezone=_etg),
                                  id=f"gap_scan_{_gi}", replace_existing=True)
            logger.info("Gap scan scheduled (08:43/09:41/11:15/13:30/15:20 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register gap scan job")

        # Daily-structural scan (2026-09-14, user) — RSI-30 + 150/200 reclaim over the
        # FULL master watchlist (daily data, cheap). The intraday scanner's curated 52
        # can't cover all ~150; these fire ~once/day off the daily close, so a daily-wide
        # pass is the right tool. After the close = the definitive read; a premarket recap
        # publishes (no repeat ping). Self-contained + defensive.
        try:
            from apscheduler.triggers.cron import CronTrigger as _CronD
            from zoneinfo import ZoneInfo as _ZID
            _etd = _ZID("America/New_York")

            def _run_daily_structural(send_telegram: bool = True):
                try:
                    import os as _os
                    import datetime as _dt
                    from analytics.daily_structural_scan import scan as _ds_scan, publish as _ds_pub, _telegram as _ds_tg
                    from analytics.minervini_scan import _send_to_telegram as _ds_send
                    from analytics.swing_setups_report import _watchlist as _ds_wl
                    _dsn = _os.environ.get("DATABASE_URL")
                    _syms = _ds_wl(_dsn) if _dsn else []
                    if not _syms:
                        logger.warning("daily-structural scan skipped (no watchlist)")
                        return
                    _rep = _ds_scan(_syms)
                    _date = _dt.date.today().isoformat()
                    _ds_pub(_rep, _date)
                    if send_telegram:
                        _ds_send(_ds_tg(_rep, _date))
                    logger.info("Daily-structural scan posted (%d setups, telegram=%s)", len(_rep["rows"]), send_telegram)
                except Exception:
                    logger.exception("daily-structural scan failed")

            scheduler.add_job(lambda: _run_daily_structural(True), _CronD(hour=16, minute=12, day_of_week="mon-fri", timezone=_etd),
                              id="daily_structural_close", replace_existing=True)
            scheduler.add_job(lambda: _run_daily_structural(False), _CronD(hour=8, minute=41, day_of_week="mon-fri", timezone=_etd),
                              id="daily_structural_premkt", replace_existing=True)
            logger.info("Daily-structural scan scheduled (16:12 + 08:41 ET, mon-fri)")

            def _run_volume_signals(send_telegram: bool = True):
                try:
                    import os as _os
                    import datetime as _dt
                    from analytics.volume_signal_scan import scan as _vs_scan, publish as _vs_pub, _telegram as _vs_tg
                    from analytics.minervini_scan import _send_to_telegram as _vs_send
                    from analytics.swing_setups_report import _watchlist as _vs_wl
                    _dsn = _os.environ.get("DATABASE_URL")
                    _syms = _vs_wl(_dsn) if _dsn else []
                    if not _syms:
                        logger.warning("volume-signal scan skipped (no watchlist)")
                        return
                    _rep = _vs_scan(_syms)
                    _date = _dt.date.today().isoformat()
                    _vs_pub(_rep, _date)
                    if send_telegram:
                        _vs_send(_vs_tg(_rep, _date))
                    logger.info("Volume-signal scan posted (%d setups, telegram=%s)", len(_rep["rows"]), send_telegram)
                except Exception:
                    logger.exception("volume-signal scan failed")

            scheduler.add_job(lambda: _run_volume_signals(True), _CronD(hour=16, minute=18, day_of_week="mon-fri", timezone=_etd),
                              id="volume_signals_close", replace_existing=True)
            scheduler.add_job(lambda: _run_volume_signals(False), _CronD(hour=8, minute=43, day_of_week="mon-fri", timezone=_etd),
                              id="volume_signals_premkt", replace_existing=True)
            logger.info("Volume-signal scan scheduled (16:18 + 08:43 ET, mon-fri)")

            # 20-MA setups + Put-sell signals — previously had NO schedule (only ran when the
            # trader clicked Run in the UI), so the Today sections went stale for weeks. Schedule
            # them premarket + close like the others. Behind env toggles (default on).
            import os as _os_reports
            def _en_report(k):
                return _os_reports.environ.get(k, "true").strip().lower() not in ("false", "0", "no", "off")

            def _run_ma20():
                try:
                    import datetime as _dt
                    from analytics.ma20_scan_report import build_ma20_report, publish as _m20_pub, _fetch as _m20_fetch
                    from analytics.swing_setups_report import _watchlist as _m20_wl
                    _syms = _m20_wl(_os_reports.environ.get("DATABASE_URL")) if _os_reports.environ.get("DATABASE_URL") else []
                    if not _syms:
                        logger.warning("ma20 scan skipped (no watchlist)"); return
                    _date = _dt.date.today().isoformat()
                    _m20_pub(build_ma20_report(_syms, _m20_fetch, _date), _date)
                    logger.info("ma20 scan posted")
                except Exception:
                    logger.exception("ma20 scan failed")

            def _run_putsell():
                try:
                    import datetime as _dt
                    from analytics.putsell_scan import scan as _ps_scan, publish as _ps_pub
                    from analytics.swing_setups_report import _watchlist as _ps_wl
                    _syms = _ps_wl(_os_reports.environ.get("DATABASE_URL")) if _os_reports.environ.get("DATABASE_URL") else []
                    if not _syms:
                        logger.warning("putsell scan skipped (no watchlist)"); return
                    _date = _dt.date.today().isoformat()
                    _ps_pub(_ps_scan(_syms), _date)
                    logger.info("putsell scan posted")
                except Exception:
                    logger.exception("putsell scan failed")

            def _run_weekly_ma20():
                try:
                    import datetime as _dt
                    from analytics.weekly_ma20_scan import scan as _w20_scan, publish as _w20_pub
                    from analytics.swing_setups_report import _watchlist as _w20_wl
                    _syms = _w20_wl(_os_reports.environ.get("DATABASE_URL")) if _os_reports.environ.get("DATABASE_URL") else []
                    if not _syms:
                        logger.warning("weekly-20SMA scan skipped (no watchlist)"); return
                    _date = _dt.date.today().isoformat()
                    _w20_pub(_w20_scan(_syms), _date)
                    logger.info("weekly-20SMA scan posted")
                except Exception:
                    logger.exception("weekly-20SMA scan failed")

            try:
                if _en_report("MA20_SCAN_ENABLED"):
                    scheduler.add_job(_run_ma20, _CronD(hour=16, minute=22, day_of_week="mon-fri", timezone=_etd), id="ma20_close", replace_existing=True)
                    scheduler.add_job(_run_ma20, _CronD(hour=8, minute=45, day_of_week="mon-fri", timezone=_etd), id="ma20_premkt", replace_existing=True)
                    logger.info("ma20 scan scheduled (16:22 + 08:45 ET, mon-fri)")
                if _en_report("PUTSELL_SCAN_ENABLED"):
                    scheduler.add_job(_run_putsell, _CronD(hour=16, minute=24, day_of_week="mon-fri", timezone=_etd), id="putsell_close", replace_existing=True)
                    scheduler.add_job(_run_putsell, _CronD(hour=8, minute=47, day_of_week="mon-fri", timezone=_etd), id="putsell_premkt", replace_existing=True)
                    logger.info("putsell scan scheduled (16:24 + 08:47 ET, mon-fri)")
                if _en_report("WEEKLY_MA20_SCAN_ENABLED"):
                    scheduler.add_job(_run_weekly_ma20, _CronD(hour=16, minute=26, day_of_week="mon-fri", timezone=_etd), id="weekly_ma20_close", replace_existing=True)
                    scheduler.add_job(_run_weekly_ma20, _CronD(hour=8, minute=49, day_of_week="mon-fri", timezone=_etd), id="weekly_ma20_premkt", replace_existing=True)
                    logger.info("weekly-20SMA scan scheduled (16:26 + 08:49 ET, mon-fri)")
            except Exception:
                logger.exception("Failed to register ma20/putsell/weekly-20SMA scan jobs")

            # Support/Oversold scan (the Today "At Support · Oversold" board) — rising 20/50
            # & 200 SMA, VWAP/POC/VAL, daily/weekly RSI reclaims, each with the put strike.
            # Refreshes through the day so the board stays current; Telegram digest on the
            # premarket + close runs only (intraday refreshes publish, no repeat ping).
            def _run_support(send_telegram: bool = False):
                try:
                    import os as _os
                    import datetime as _dt
                    from analytics.support_scan import scan as _sp_scan, publish as _sp_pub, _telegram as _sp_tg
                    from analytics.minervini_scan import _send_to_telegram as _sp_send
                    from analytics.swing_setups_report import _watchlist as _sp_wl
                    _dsn = _os.environ.get("DATABASE_URL")
                    _syms = _sp_wl(_dsn) if _dsn else []
                    if not _syms:
                        logger.warning("support scan skipped (no watchlist)")
                        return
                    _rep = _sp_scan(_syms)
                    _date = _dt.date.today().isoformat()
                    _sp_pub(_rep, _date)
                    if send_telegram:
                        _sp_send(_sp_tg(_rep, _date))
                    _at = sum(1 for r in _rep["rows"] if r.get("at_support"))
                    logger.info("Support scan posted (%d at support / %d rows, telegram=%s)", _at, len(_rep["rows"]), send_telegram)
                except Exception:
                    logger.exception("support scan failed")

            # (h, m, telegram?) — premarket + close ping; midday refreshes publish only.
            _sup_times = [(8, 45, True), (10, 15, False), (12, 15, False), (14, 15, False), (15, 50, True)]
            for _si, (_sh, _sm, _stg) in enumerate(_sup_times):
                def _mks(send):
                    def _job():
                        _run_support(send)
                    return _job
                scheduler.add_job(_mks(_stg), _CronD(hour=_sh, minute=_sm, day_of_week="mon-fri", timezone=_etd),
                                  id=f"support_scan_{_si}", replace_existing=True)
            logger.info("Support scan scheduled (08:45/10:15/12:15/14:15/15:50 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register daily-structural scan job")

        # Morning Focus push (server-side, NO session token) — the local morning-leaders
        # agent persists today's report (kind=morning_focus); this detects it and blasts an
        # APNs teaser to all users pre-open. Runs twice so a slightly-late agent is caught;
        # the cache guard pushes once/day. Self-contained imports (never assume the
        # bottom-watch block's locals exist).
        try:
            from app.services.morning_focus_push import push_morning_focus
            from apscheduler.triggers.cron import CronTrigger as _Cron2
            from zoneinfo import ZoneInfo as _ZI2
            _et2 = _ZI2("America/New_York")
            for _h, _m, _jid in [(8, 50, "morning_focus_push_am"), (9, 10, "morning_focus_push_am2")]:
                scheduler.add_job(
                    push_morning_focus, _Cron2(hour=_h, minute=_m, day_of_week="mon-fri", timezone=_et2),
                    args=[sync_session_factory], id=_jid, replace_existing=True,
                )
            logger.info("Morning-focus push scheduled (8:50 + 9:10 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register morning-focus push job")

        # Robinhood daily trade import + evaluation. Runs at 16:45 ET so the
        # 16:00 close and any late fills have settled into the order feed.
        # Both halves are inert unless ROBINHOOD_IMPORT_ENABLED is true, so
        # registering the job unconditionally costs a no-op tick per weekday.
        try:
            from apscheduler.triggers.cron import CronTrigger as _CronRH
            from zoneinfo import ZoneInfo as _ZIRH
            _etrh = _ZIRH("America/New_York")

            def _run_robinhood_daily():
                from analytics.daily_trade_eval import send_daily_eval
                from brokers.robinhood import ROBINHOOD_ACCOUNT_LABEL, ROBINHOOD_USER_ID
                from brokers.robinhood_sync import sync_robinhood_fills

                result = sync_robinhood_fills()
                if result.skipped:
                    logger.debug("Robinhood import skipped: %s", result.skipped)
                    return
                if result.error:
                    # Fail loudly — a silent import failure looks identical to a
                    # day with no trades, and would go unnoticed for weeks.
                    logger.error("Robinhood import FAILED: %s", result.error)
                    try:
                        from alerting.notifier import _send_telegram
                        _send_telegram(f"Robinhood import failed: {result.error}")
                    except Exception:
                        logger.exception("Could not report Robinhood import failure")
                    return
                logger.info(
                    "Robinhood import: %d fills imported, $%.2f realized",
                    result.fills_imported, result.realized_pnl,
                )
                send_daily_eval(ROBINHOOD_USER_ID, session_date=result.session_date,
                                account=ROBINHOOD_ACCOUNT_LABEL)

            scheduler.add_job(
                _run_robinhood_daily,
                _CronRH(hour=16, minute=45, day_of_week="mon-fri", timezone=_etrh),
                id="robinhood_daily_import", replace_existing=True,
            )
            logger.info("Robinhood daily import + evaluation scheduled (16:45 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register Robinhood daily import job")

        # Premium Desk — daily IV snapshot (Spec S1). Records each leveraged-ETF's
        # ATM ~30-DTE implied vol at a CONSISTENT time so the 1-year IV-rank range
        # accumulates. Clock-sensitive: the rank is only as good as the history, so
        # this must run every weekday from now. 15:55 ET — chains are liquid and
        # settled, before the close skews the last prints. READ-ONLY (no orders).
        # Toggle off with PREMIUM_IV_SNAPSHOT_ENABLED=false.
        try:
            _iv_env = os.environ.get("PREMIUM_IV_SNAPSHOT_ENABLED", "true").strip().lower()
            if _iv_env not in ("false", "0", "no", "off"):
                from apscheduler.triggers.cron import CronTrigger as _CronIV
                from zoneinfo import ZoneInfo as _ZIIV
                _etiv = _ZIIV("America/New_York")

                def _run_iv_snapshot():
                    try:
                        from analytics.iv_snapshot import run as _iv_run
                        rep = _iv_run(publish=True)
                        logger.info("IV snapshot: %d/%d captured for %s",
                                    rep.get("count", 0), len(rep.get("rows", [])) or 0, rep.get("date"))
                    except Exception:
                        logger.exception("IV snapshot job failed")

                scheduler.add_job(
                    _run_iv_snapshot,
                    _CronIV(hour=15, minute=55, day_of_week="mon-fri", timezone=_etiv),
                    id="premium_iv_snapshot", replace_existing=True,
                )
                logger.info("Premium Desk IV snapshot scheduled (15:55 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register Premium Desk IV snapshot job")

        # Premium Desk scan (Spec S2) — score + rank the leveraged-ETF universe
        # (IV rank + RSI + MA reclaims → risk tier) and publish the feed to
        # market_reports[premium_desk] for the S3 UI. Reads the freshest iv_history
        # row (today's 15:55 snapshot once written, else prior session). Refreshes
        # through the day; the last pass at 15:57 follows the IV snapshot. NO orders.
        # Toggle off with PREMIUM_DESK_ENABLED=false.
        try:
            _pd_env = os.environ.get("PREMIUM_DESK_ENABLED", "true").strip().lower()
            if _pd_env not in ("false", "0", "no", "off"):
                from apscheduler.triggers.cron import CronTrigger as _CronPD
                from zoneinfo import ZoneInfo as _ZIPD
                _etpd = _ZIPD("America/New_York")

                def _run_premium_desk():
                    try:
                        import datetime as _dt
                        from analytics.premium_desk_scan import scan as _pd_scan, publish as _pd_pub
                        rep = _pd_scan()
                        _pd_pub(rep, _dt.date.today().isoformat())
                        t = rep.get("tiers", {})
                        logger.info("Premium Desk scan posted (%d rows: %d low / %d med / %d high)",
                                    len(rep.get("rows", [])), t.get("low", 0), t.get("med", 0), t.get("high", 0))
                    except Exception:
                        logger.exception("Premium Desk scan failed")

                # Intraday refreshes + an EOD pass (16:15) so the desk is populated all
                # evening for next-day planning — prices don't move after close, so the
                # last scan IS tomorrow's starting map.
                for _pi, (_ph, _pm) in enumerate([(9, 40), (11, 0), (13, 0), (14, 30), (15, 57), (16, 15)]):
                    scheduler.add_job(
                        _run_premium_desk,
                        _CronPD(hour=_ph, minute=_pm, day_of_week="mon-fri", timezone=_etpd),
                        id=f"premium_desk_scan_{_pi}", replace_existing=True,
                    )
                logger.info("Premium Desk scan scheduled (09:40/11:00/13:00/14:30/15:57/16:15 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register Premium Desk scan job")

        # LEAP Desk scan — hunt deep-oversold entries on strong companies (+ index ETFs) for
        # long-dated calls. Quality-gated, RSI trigger scales with quality (elite ~35, else ≤30).
        # Publishes market_reports(kind='leap_desk') for the LEAP tab. Same cadence as the Premium
        # Desk so the list is ready pre-open and refreshes intraday. Toggle: LEAP_DESK_ENABLED.
        try:
            _leap_env = os.environ.get("LEAP_DESK_ENABLED", "true").strip().lower()
            if _leap_env not in ("false", "0", "no", "off"):
                from apscheduler.triggers.cron import CronTrigger as _CronLD
                from zoneinfo import ZoneInfo as _ZILD
                _etld = _ZILD("America/New_York")

                def _run_leap_desk():
                    try:
                        import datetime as _dt
                        from analytics.leap_scan import scan as _ld_scan, publish as _ld_pub
                        rep = _ld_scan()
                        _ld_pub(rep, _dt.date.today().isoformat())
                        t = rep.get("tiers", {})
                        logger.info("LEAP Desk scan posted (%d rows: %d prime / %d strong / %d watch)",
                                    len(rep.get("rows", [])), t.get("prime", 0), t.get("strong", 0), t.get("watch", 0))
                    except Exception:
                        logger.exception("LEAP Desk scan failed")

                for _li, (_lh, _lm) in enumerate([(9, 40), (11, 0), (13, 0), (14, 30), (15, 57), (16, 15)]):
                    scheduler.add_job(
                        _run_leap_desk,
                        _CronLD(hour=_lh, minute=_lm, day_of_week="mon-fri", timezone=_etld),
                        id=f"leap_desk_scan_{_li}", replace_existing=True,
                    )
                logger.info("LEAP Desk scan scheduled (09:40/11:00/13:00/14:30/15:57/16:15 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register LEAP Desk scan job")

        # Breakout pattern scanner — Zanger-style momentum patterns (cup&handle, flat base,
        # ascending triangle, bull flag, TBA/horizontal break, descending-trendline break) over
        # the master watchlist → Today tab. Nightly after the close (prices are set for the next
        # session's plan). Earnings filter ON (no holding through binary events). BREAKOUT_SCAN_ENABLED.
        try:
            _bo_env = os.environ.get("BREAKOUT_SCAN_ENABLED", "true").strip().lower()
            if _bo_env not in ("false", "0", "no", "off"):
                from apscheduler.triggers.cron import CronTrigger as _CronBO
                from zoneinfo import ZoneInfo as _ZIBO
                _etbo = _ZIBO("America/New_York")

                def _run_breakout_scan():
                    try:
                        import datetime as _dt
                        from analytics.swing_setups_report import _watchlist
                        from patterns.screener import scan as _bo_scan
                        from patterns.writer import publish as _bo_pub
                        syms = _watchlist(os.environ["DATABASE_URL"])
                        # earnings_filter OFF (2026-09-26, trader): trade INTO earnings weeks;
                        # not holding through the announcement is an exit rule, not a scanner gate.
                        rep = _bo_scan(syms, earnings_filter=False)
                        _bo_pub(rep, _dt.date.today().isoformat())
                        logger.info("Breakout scan posted (%d setups over %d names)", len(rep["rows"]), rep["scanned"])
                    except Exception:
                        logger.exception("Breakout scan failed")

                scheduler.add_job(
                    _run_breakout_scan,
                    _CronBO(hour=16, minute=40, day_of_week="mon-fri", timezone=_etbo),
                    id="breakout_scan", replace_existing=True,
                )
                logger.info("Breakout scan scheduled (16:40 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register Breakout scan job")

        # Live breakout ALERTS — fires when a pattern's price crosses its TBA during the session
        # (daily chart). Standalone job (not the protected monitor); sends Telegram + records a
        # Breakout-feed alert for user 3. Intraday cadence. BREAKOUT_ALERTS_ENABLED.
        try:
            _ba_env = os.environ.get("BREAKOUT_ALERTS_ENABLED", "true").strip().lower()
            if _ba_env not in ("false", "0", "no", "off"):
                from apscheduler.triggers.cron import CronTrigger as _CronBA
                from zoneinfo import ZoneInfo as _ZIBA
                _etba = _ZIBA("America/New_York")

                def _run_breakout_alerts():
                    try:
                        from analytics.breakout_alerts import run as _ba_run
                        rep = _ba_run()
                        if rep.get("fired"):
                            logger.info("Breakout alerts fired: %d", rep["fired"])
                    except Exception:
                        logger.exception("Breakout alerts failed")

                scheduler.add_job(
                    _run_breakout_alerts,
                    _CronBA(minute="0,30", hour="10-15", day_of_week="mon-fri", timezone=_etba),
                    id="breakout_alerts", replace_existing=True,
                )
                logger.info("Breakout alerts scheduled (:00/:30, 10:00-15:30 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register Breakout alerts job")

        # Weekly Value board (Today tab) — daily job. Names AT their WEEKLY volume-profile
        # POC/VWAP/VAL (Robinhood data, matches the chart), top 10, FRESH reclaims first
        # (prior day's first close above the level). Runs once pre-market so it's ready for
        # the day. Behind WEEKLY_VP_ENABLED. Needs DATABASE_URL (watchlist + publish) +
        # a Robinhood session (SESSION_B64 on Railway). Read-only.
        try:
            _wvp_env = os.environ.get("WEEKLY_VP_ENABLED", "true").strip().lower()
            if _wvp_env not in ("false", "0", "no", "off"):
                from apscheduler.triggers.cron import CronTrigger as _CronWV
                from zoneinfo import ZoneInfo as _ZIWV
                _etwv = _ZIWV("America/New_York")
                _wvp_weeks = int(os.environ.get("WEEKLY_VP_WEEKS", "156"))

                def _run_weekly_vp():
                    try:
                        import datetime as _dt
                        import os as _os
                        from analytics.weekly_vp_scan import run_daily, publish as _wv_pub
                        from analytics.swing_setups_report import _watchlist as _wv_wl
                        _dsn = _os.environ.get("DATABASE_URL")
                        _syms = _wv_wl(_dsn) if _dsn else []
                        if not _syms:
                            logger.warning("weekly-vp scan skipped (no watchlist)")
                            return
                        _date = _dt.date.today().isoformat()
                        rep = run_daily(_syms, _date, weeks=_wvp_weeks, tol=0.02)   # scans + caches levels
                        _wv_pub(rep, _date)
                        logger.info("Weekly Value board posted (%d at level / %d fresh)",
                                    rep.get("at", 0), rep.get("fresh", 0))
                    except Exception:
                        logger.exception("weekly-vp scan failed")

                scheduler.add_job(
                    _run_weekly_vp,
                    _CronWV(hour=8, minute=35, day_of_week="mon-fri", timezone=_etwv),
                    id="weekly_vp_scan", replace_existing=True,
                )
                logger.info("Weekly Value board scheduled (08:35 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register Weekly Value board job")

        # Weekly VP alerts — live Telegram alerts on the cached weekly POC/VWAP/VAL:
        # support hold / fresh reclaim / loss, once per symbol-level-week (deduped). Reads
        # the daily levels cache, checks the live price, sends to WEEKLY_VP_ALERT_EMAIL's
        # chat. Runs every 30m during market hours (after the 08:35 levels cache). Full
        # watchlist, but most names sit far from weekly value so it stays quiet. Read-only.
        try:
            _wva_env = os.environ.get("WEEKLY_VP_ALERTS_ENABLED", "true").strip().lower()
            # SIGNALS-ONLY (2026-11-23): skip the weekly-value Telegram job entirely while
            # FOURH_ONLY_DELIVERY is on (default) — only the prior-4H signals should deliver.
            _wva_signals_only = os.environ.get("FOURH_ONLY_DELIVERY", "true").lower() == "true"
            if _wva_env not in ("false", "0", "no", "off") and not _wva_signals_only:
                from apscheduler.triggers.cron import CronTrigger as _CronWA
                from zoneinfo import ZoneInfo as _ZIWA
                _etwa = _ZIWA("America/New_York")

                def _run_weekly_vp_alerts():
                    try:
                        from analytics.weekly_vp_alerts import run as _wva_run
                        res = _wva_run()
                        if res.get("sent"):
                            logger.info("Weekly VP alerts: %d sent (%d events)", res.get("sent", 0), res.get("events", 0))
                    except Exception:
                        logger.exception("weekly-vp alerts failed")

                scheduler.add_job(
                    _run_weekly_vp_alerts,
                    _CronWA(minute="0,30", hour="10-15", day_of_week="mon-fri", timezone=_etwa),
                    id="weekly_vp_alerts", replace_existing=True,
                )
                logger.info("Weekly VP alerts scheduled (:00/:30, 10:00-15:30 ET, mon-fri)")
        except Exception:
            logger.exception("Failed to register Weekly VP alerts job")

        # AI Day Trade Scanner (Spec 27) — specialized entry detection
        # Also runs exit management scan (Spec 34 Phase 3) for open positions
        # Split cadence: SPY on SPY_FAST_SCAN_MIN (default 5), others on
        # AI_DAY_SCAN_MIN (default 15). Set SPY_FAST_SCAN_MIN=0 to disable
        # the fast SPY pass and scan SPY with everything else.
        _fast_scan_min = int(os.environ.get("SPY_FAST_SCAN_MIN", "5"))
        _day_scan_min = int(os.environ.get("AI_DAY_SCAN_MIN", "15"))
        _fast_scan_enabled = _fast_scan_min > 0

        # Master switch for all AI-powered scheduled scans (day, swing, auto-trade).
        # Set AI_SCAN_ENABLED=false to run rule-based alerts only (zero Anthropic cost).
        # On-demand AI endpoints (best setups, position advisor, etc.) still work.
        _ai_scan_env = os.environ.get("AI_SCAN_ENABLED", "true").strip().lower()
        _ai_scan_enabled = _ai_scan_env not in ("false", "0", "no", "off")

        if _ai_scan_enabled:
            def _resolve_priority_symbols() -> set[str]:
                """Union of all users' telegram_update_symbols — these get the fast cadence."""
                try:
                    with sync_session_factory() as sess:
                        from app.models.user import User as _U
                        rows = sess.query(_U.telegram_update_symbols).filter(
                            _U.telegram_update_symbols.isnot(None),
                            _U.telegram_update_symbols != "",
                        ).all()
                        syms: set[str] = set()
                        for (raw,) in rows:
                            for s in (raw or "").split(","):
                                s = s.strip().upper()
                                if s:
                                    syms.add(s)
                        return syms or {"SPY"}
                except Exception:
                    logger.debug("Failed to resolve priority symbols, defaulting to SPY", exc_info=True)
                    return {"SPY"}

            def _ai_day_scan():
                try:
                    from analytics.ai_day_scanner import day_scan_cycle, exit_scan_cycle
                    _exclude = _resolve_priority_symbols() if _fast_scan_enabled else None
                    entries = day_scan_cycle(sync_session_factory, exclude_symbols=_exclude)
                    exits = exit_scan_cycle(sync_session_factory)
                    logger.info("AI scan cycle: %d entries, %d exit signals", entries, exits)
                except Exception:
                    logger.exception("AI day scan cycle failed")

            def _ai_priority_fast_scan():
                try:
                    from analytics.ai_day_scanner import day_scan_cycle
                    _syms = _resolve_priority_symbols()
                    entries = day_scan_cycle(sync_session_factory, symbols_filter=_syms)
                    logger.info("AI priority fast scan (%s): %d entries", ",".join(sorted(_syms)), entries)
                except Exception:
                    logger.exception("AI priority fast scan failed")

            # Spec 35 Phase 2 — AI Auto-Pilot paper trade monitor (1 min cadence)
            def _auto_trade_monitor():
                try:
                    from analytics.ai_day_scanner import auto_trade_monitor_cycle
                    closed = auto_trade_monitor_cycle(sync_session_factory)
                    if closed:
                        logger.info("Auto-pilot monitor: closed %d trades", closed)
                except Exception:
                    logger.exception("Auto-trade monitor cycle failed")

            scheduler.add_job(
                _auto_trade_monitor,
                "interval",
                minutes=1,
                id="auto_trade_monitor",
                replace_existing=True,
            )

            # EOD cleanup at 4:05 PM ET (20:05 UTC during EST, 21:05 UTC during EDT)
            def _auto_trade_eod():
                try:
                    from analytics.ai_day_scanner import auto_trade_eod_cleanup
                    closed = auto_trade_eod_cleanup(sync_session_factory)
                    if closed:
                        logger.info("Auto-pilot EOD: closed %d equity trades", closed)
                except Exception:
                    logger.exception("Auto-trade EOD cleanup failed")

            scheduler.add_job(
                _auto_trade_eod,
                "cron",
                hour=20, minute=5,  # 4:05 PM ET (EDT — runs 1hr earlier on EST, fine for our use)
                id="auto_trade_eod",
                replace_existing=True,
            )

            scheduler.add_job(
                _ai_day_scan,
                "interval",
                minutes=_day_scan_min,
                id="ai_day_scan",
                replace_existing=True,
            )
            scheduler.add_job(
                _ai_day_scan,
                id="ai_day_scan_initial",
            )

            if _fast_scan_enabled:
                scheduler.add_job(
                    _ai_priority_fast_scan,
                    "interval",
                    minutes=_fast_scan_min,
                    id="ai_priority_fast_scan",
                    replace_existing=True,
                )
                scheduler.add_job(
                    _ai_priority_fast_scan,
                    id="ai_priority_fast_scan_initial",
                )
                logger.info(
                    "AI day scan split: priority symbols every %d min, others every %d min",
                    _fast_scan_min, _day_scan_min,
                )
            else:
                logger.info(
                    "AI day scan: all symbols every %d min (SPY_FAST_SCAN_MIN=0)",
                    _day_scan_min,
                )

            # Swing Scanner (spec 56) — deterministic, runs on a 15-min interval
            # during market hours. Not an AI/LLM scan; pure math on daily bars.
            def _swing_scan():
                try:
                    from analytics.swing_scanner import swing_scan_cycle
                    fired = swing_scan_cycle(sync_session_factory)
                    logger.info("Swing scan: %d deliveries", fired)
                except Exception:
                    logger.exception("Swing scan failed")

            scheduler.add_job(
                _swing_scan,
                "interval",
                minutes=15,
                id="swing_scan",
                replace_existing=True,
            )

            # Daily EOD swing scan — 4:10 PM ET Mon-Fri, after the daily bar
            # has closed so the qualifier sees a finalized close. force=True
            # bypasses the in-cycle market-hours gate. Pairs with the 15-min
            # intraday scan: intraday catches setups as they form, EOD gives
            # the final-close confirmation pass for the next-day game plan.
            # Set SWING_SCAN_SCHEDULED=0 in Railway to disable.
            if os.environ.get("SWING_SCAN_SCHEDULED", "true").lower() not in ("0", "false", "no"):
                from apscheduler.triggers.cron import CronTrigger
                import pytz as _pytz
                et_tz = _pytz.timezone("America/New_York")

                def _swing_scan_eod():
                    try:
                        from analytics.swing_scanner import swing_scan_cycle
                        fired = swing_scan_cycle(sync_session_factory, force=True)
                        logger.info("Swing EOD scan: %d deliveries", fired)
                    except Exception:
                        logger.exception("Swing EOD scan failed")

                scheduler.add_job(
                    _swing_scan_eod,
                    CronTrigger(day_of_week="mon-fri", hour=16, minute=10, timezone=et_tz),
                    id="swing_scan_eod",
                    misfire_grace_time=300,
                    replace_existing=True,
                )
                logger.info("Registered daily swing scan cron: 16:10 ET, Mon-Fri")

            # Real-outcome backfill (spec 61 follow-up Feature 2) — runs at
            # 4:30 PM ET Mon-Fri after the session closes. Walks every long
            # alert from today's session, pulls 5m bars from Alpaca, computes
            # MFE / MAE in R-multiples + worked/failed/inconclusive label.
            # Powers the AI Friday retro + truthful Performance numbers.
            # Set REAL_OUTCOMES_ENABLED=0 in Railway to disable.
            if os.environ.get("REAL_OUTCOMES_ENABLED", "true").lower() not in ("0", "false", "no"):
                from apscheduler.triggers.cron import CronTrigger as _CT_OUT
                import pytz as _pytz_out
                _et_out = _pytz_out.timezone("America/New_York")

                def _real_outcomes_eod():
                    try:
                        from analytics.alert_outcomes import compute_outcomes_for_session
                        from datetime import date as _date, timedelta as _td
                        # Backfill the last ~10 trading days (idempotent — only fills NULLs) so a
                        # gap (deploy, Alpaca-key outage) self-heals instead of permanently missing
                        # days. The fetch falls back to yfinance, so it works without Alpaca.
                        today = _date.today()
                        total = 0
                        for _back in range(0, 14):
                            d = today - _td(days=_back)
                            if d.weekday() >= 5:  # skip weekends
                                continue
                            s = compute_outcomes_for_session(sync_session_factory, d)
                            total += s.get("alerts_updated", 0)
                        logger.info("Real outcomes EOD: backfilled %d alerts across last 14d", total)
                    except Exception:
                        logger.exception("Real outcomes EOD failed")

                scheduler.add_job(
                    _real_outcomes_eod,
                    _CT_OUT(day_of_week="mon-fri", hour=16, minute=30, timezone=_et_out),
                    id="real_outcomes_eod",
                    misfire_grace_time=600,
                    replace_existing=True,
                )
                logger.info("Registered real-outcomes cron: 16:30 ET, Mon-Fri")

            # Forward-returns backfill (Strategy Analysis) — runs at 4:45 PM ET
            # Mon-Fri, just after the real-outcomes job. Computes the REAL
            # close-to-close forward return (EOD + end-of-week) per long alert,
            # the truthful signal for which patterns to keep/stop. Each run
            # fills today's EOD and backfills any now-matured EOW from the prior
            # week. Set FORWARD_RETURNS_ENABLED=0 in Railway to disable.
            if os.environ.get("FORWARD_RETURNS_ENABLED", "true").lower() not in ("0", "false", "no"):
                from apscheduler.triggers.cron import CronTrigger as _CT_FWD
                import pytz as _pytz_fwd
                _et_fwd = _pytz_fwd.timezone("America/New_York")

                def _forward_returns_eod():
                    try:
                        from analytics.forward_returns import compute_forward_returns
                        summary = compute_forward_returns(sync_session_factory)
                        logger.info("Forward returns EOD: %s", summary)
                    except Exception:
                        logger.exception("Forward returns EOD failed")

                scheduler.add_job(
                    _forward_returns_eod,
                    _CT_FWD(day_of_week="mon-fri", hour=16, minute=45, timezone=_et_fwd),
                    id="forward_returns_eod",
                    misfire_grace_time=600,
                    replace_existing=True,
                )
                logger.info("Registered forward-returns cron: 16:45 ET, Mon-Fri")

            # AI Friday Retrospective (Feature 5 of the spec 61 follow-up).
            # Reads the week's alerts + real outcomes (Feature 2 must have run
            # by now — the outcomes cron is 16:30, this is 17:00, so today's
            # alerts are graded). Sends one personalized Telegram lessons
            # message per user per Friday. Idempotent on (user, today, retro).
            # Set WEEKLY_RETRO_ENABLED=0 in Railway to disable.
            if os.environ.get("WEEKLY_RETRO_ENABLED", "true").lower() not in ("0", "false", "no"):
                from apscheduler.triggers.cron import CronTrigger as _CT_RETRO
                import pytz as _pytz_retro
                _et_retro = _pytz_retro.timezone("America/New_York")

                def _weekly_retro():
                    try:
                        from analytics.ai_weekly_retro import send_weekly_retros
                        summary = send_weekly_retros(sync_session_factory)
                        logger.info("Weekly retro summary: %s", summary)
                    except Exception:
                        logger.exception("Weekly retro failed")

                scheduler.add_job(
                    _weekly_retro,
                    _CT_RETRO(day_of_week="fri", hour=17, minute=0, timezone=_et_retro),
                    id="weekly_retro",
                    misfire_grace_time=3600,
                    replace_existing=True,
                )
                logger.info("Registered AI Friday retrospective cron: 17:00 ET Fri")

            # Earnings refresh (spec 61) — nightly @ 04:00 ET, every day
            # including weekends so Monday's tab is fresh. Pulls Finnhub
            # calendar + history for every watchlist symbol, upserts both
            # tables, and fires T-7 notifications for any symbol whose
            # earnings is exactly 7 days out. Set EARNINGS_REFRESH_ENABLED=0
            # in Railway to disable.
            if os.environ.get("EARNINGS_REFRESH_ENABLED", "true").lower() not in ("0", "false", "no"):
                from apscheduler.triggers.cron import CronTrigger as _CronTrigger
                import pytz as _pytz2
                _et = _pytz2.timezone("America/New_York")

                def _earnings_refresh():
                    try:
                        from analytics.earnings_refresh import refresh_earnings
                        summary = refresh_earnings(sync_session_factory)
                        logger.info("Earnings refresh summary: %s", summary)
                    except Exception:
                        logger.exception("Earnings refresh failed")

                scheduler.add_job(
                    _earnings_refresh,
                    _CronTrigger(hour=4, minute=0, timezone=_et),
                    id="earnings_refresh",
                    misfire_grace_time=3600,
                    replace_existing=True,
                )
                logger.info("Registered nightly earnings refresh cron: 04:00 ET")
        else:
            logger.info(
                "AI scans DISABLED (AI_SCAN_ENABLED=false) — rule-based alerts only"
            )

        # Cost control (2026-04-16): game_plan, premarket_brief, daily_review
        # are AI-backed scheduled jobs that burn Anthropic tokens daily without
        # clear value in current usage. Gated behind AI_SCHEDULED_JOBS_ENABLED
        # (default "false"). Set to "true" to restore.
        _ai_jobs_on = os.environ.get("AI_SCHEDULED_JOBS_ENABLED", "false").lower() == "true"

        if _ai_jobs_on:
            # Alert Sniper: Game Plan — 9:05 AM ET weekdays
            def _game_plan():
                try:
                    from analytics.game_plan import send_game_plans
                    count = send_game_plans(sync_session_factory)
                    logger.info("Game plans sent: %d users", count)
                except Exception:
                    logger.exception("Game plan generation failed")

            scheduler.add_job(
                _game_plan,
                "cron",
                hour=9, minute=5,
                timezone="America/New_York",
                day_of_week="mon-fri",
                id="game_plan",
                replace_existing=True,
            )

        else:
            logger.info(
                "Scheduled AI jobs disabled (AI_SCHEDULED_JOBS_ENABLED=false): "
                "game_plan, daily_review"
            )

        # =============================================================
        # Premarket sector heat brief — REMOVED 2026-05-09.
        # The triage-agent service now owns the morning brief at 8:30 ET
        # (richer: LLM polish, top picks with composite score, EOD recap).
        # The legacy app/services/sector_brief.py remains for the manual
        # test endpoint at routers/market.py:fire_sector_brief_test, but
        # is no longer scheduled.
        # =============================================================

        # =============================================================
        # TV alert lifecycle watcher — fires Telegram for T1/T2/stop hits
        # on alerts the user pressed Took. One notification per outcome.
        # Set TV_LIFECYCLE_ALERTS_ENABLED=false to disable.
        # =============================================================
        def _lifecycle_watcher_job():
            try:
                from app.background.lifecycle_watcher import check_lifecycle_outcomes
                fired = check_lifecycle_outcomes(sync_session_factory)
                if fired:
                    logger.info("Lifecycle watcher: fired %d notifications", fired)
            except Exception:
                logger.exception("Lifecycle watcher failed")

        # Run 24/7 — crypto trades on weekends and outside US market hours,
        # so gating to mon-fri 9-16 ET caused missed T1/T2/STOP notifications
        # for ETH/BTC trades that hit targets off-hours.
        # Cost is bounded: watcher only polls symbols with TOOK alerts in the
        # last 5 days; no-op when none.
        scheduler.add_job(
            _lifecycle_watcher_job,
            "cron",
            minute="*/5",
            id="lifecycle_watcher",
            replace_existing=True,
        )
        logger.info("Lifecycle watcher cron registered: every 5 min, 24/7 (crypto-friendly)")

        # =============================================================
        # Candle close heads-ups (NOT gated by AI/rule flags — these are
        # plain Telegram pings to remind the trader to review charts at
        # candle boundaries, useful even when V1 polling is disabled).
        #
        # Originally added in monitor.py but Railway only deploys
        # api/app/main.py via Procfile, so they were dead code there.
        # =============================================================
        try:
            import sys as _sys
            from pathlib import Path as _Path
            _root = str(_Path(__file__).resolve().parents[2])
            if _root not in _sys.path:
                _sys.path.insert(0, _root)

            from alert_config import (
                CANDLE_65_NOTIFICATIONS_ENABLED,
                ETH_CANDLE_NOTIFICATIONS_ENABLED,
            )
            from alerting.notifier import _send_telegram, _send_telegram_to
            from analytics.market_hours import is_market_hours
            from apscheduler.triggers.cron import CronTrigger
            import pytz as _pytz

            logger.info(
                "Candle pings config: CANDLE_65=%s ETH_CANDLE=%s",
                CANDLE_65_NOTIFICATIONS_ENABLED, ETH_CANDLE_NOTIFICATIONS_ENABLED,
            )

            # Broadcast helper — queries users table for all chat_ids and
            # sends to each (mirrors how the TV webhook fans out). Falls
            # back to legacy TELEGRAM_CHAT_ID broadcast if DB query yields
            # nothing. Logs aggressively so Railway logs show exactly
            # what's happening at each step.
            def _broadcast_telegram(body: str, label: str, pref=None) -> int:
                logger.info("CANDLE PING FIRE: %s — broadcasting to %s", label, (pref + " opt-ins") if pref else "ALL Telegram-linked users")
                sent = 0
                tried = 0
                try:
                    from sqlalchemy import text
                    with sync_session_factory() as db:
                        if pref is None:
                            # BROADCAST (no opt-in): every user who has linked Telegram. Used by the 4H
                            # candle-close ping (user 2026-12-03: "send to telegrams" / all linked).
                            rows = db.execute(text(
                                "SELECT u.telegram_chat_id FROM users u "
                                "WHERE u.telegram_chat_id IS NOT NULL AND u.telegram_chat_id != ''"
                            )).fetchall()
                        else:
                            # OPT-IN (2026-08-02): only users who enabled THIS pref (equity/crypto) in Settings.
                            rows = db.execute(text(
                                "SELECT u.telegram_chat_id FROM users u "
                                "JOIN user_alert_type_prefs p ON p.user_id = u.id "
                                "WHERE p.alert_type = :pref AND p.enabled = true "
                                "AND u.telegram_chat_id IS NOT NULL AND u.telegram_chat_id != ''"
                            ), {"pref": pref}).fetchall()
                    chat_ids = [r[0] for r in rows]
                    logger.info("CANDLE PING %s: %d recipient chat_ids", label, len(chat_ids))
                    for cid in chat_ids:
                        tried += 1
                        ok = _send_telegram_to(body, cid)
                        if ok:
                            sent += 1
                        else:
                            logger.warning("CANDLE PING %s: send to chat_id=%s failed", label, cid)
                    logger.info("CANDLE PING %s: sent=%d/%d", label, sent, tried)
                except Exception:
                    logger.exception("CANDLE PING %s: broadcast exception", label)
                return sent

            # 2h RTH equity candle pings (2026-08-02, user: "in-app + Telegram, 4/session — revived").
            # US RTH opens 09:30 ET, so 2h bars close at 11:30, 13:30, 15:30, and the 4th (15:30-16:00
            # stub) at the 16:00 session close = 4 pings. Delivered THREE ways: Telegram broadcast,
            # APNs push (in-app, mobile), and a market_reports row (in-app history). Gated on a NEW
            # env var (default ON) so a stale Railway CANDLE_65=false override can't keep it dark.
            # Tuple: (idx, hour, minute, is_final)
            _CANDLE_2H_SCHEDULE = [
                (1, 10, 30, False),
                (2, 11, 30, False),
                (3, 12, 30, False),
                (4, 13, 30, False),
                (5, 14, 30, False),
                (6, 15, 30, False),
                (7, 16, 0,  True),   # 7th 1h bar — session close (16:00 ET)
            ]

            def _broadcast_push(title: str, body: str, label: str, pref: str) -> int:
                sent = 0
                try:
                    from app.services.push_service import send_push_sync
                    from sqlalchemy import text
                    with sync_session_factory() as db:
                        rows = db.execute(text(
                            "SELECT u.apns_token FROM users u "
                            "JOIN user_alert_type_prefs p ON p.user_id = u.id "
                            "WHERE p.alert_type = :pref AND p.enabled = true "
                            "AND u.apns_enabled = true AND u.apns_token IS NOT NULL AND u.apns_token <> ''"
                        ), {"pref": pref}).fetchall()
                    tokens = [r[0] for r in rows]
                    logger.info("CANDLE PING %s: %d opted-in apns tokens", label, len(tokens))
                    if tokens:
                        sent = send_push_sync(tokens, title, body, data={"type": "candle_ping"})
                    logger.info("CANDLE PING %s: push sent=%d", label, sent)
                except Exception:
                    logger.exception("CANDLE PING %s: push exception", label)
                return sent

            def _write_candle_report(body: str, label: str) -> None:
                try:
                    from sqlalchemy import text
                    from datetime import datetime as _dt
                    _sd = _dt.now(_pytz.timezone("America/New_York")).strftime("%Y-%m-%d")
                    with sync_session_factory() as db:
                        # One row per (kind, session_date) — that's the PK. Seven pings fire in a
                        # session, so a plain INSERT succeeds for candle 1 and raises UniqueViolation
                        # for 2..7: the day's row froze at the FIRST ping's body while the later,
                        # more current ones were lost to the except below. Upsert, same idiom as
                        # intel.py's writer against this table — the latest ping is the report.
                        db.execute(text(
                            "INSERT INTO market_reports (kind, session_date, body, created_at) "
                            "VALUES ('candle_ping', :sd, :body, now()) "
                            "ON CONFLICT (kind, session_date) DO UPDATE SET "
                            "body = EXCLUDED.body, created_at = now()"
                        ), {"sd": _sd, "body": body})
                        db.commit()
                except Exception:
                    logger.exception("CANDLE PING %s: market_report write failed", label)

            def _notify_candle_close(idx: int, hour: int, minute: int, is_final: bool) -> None:
                # The 16:00 ping fires AT the close, when is_market_hours() is already False — so guard
                # only the intraday bars; always let the final (session-close) ping through.
                if not is_final and not is_market_hours():
                    logger.info("CANDLE PING SKIP: 2h #%d outside market hours", idx)
                    return
                if is_final:
                    title = "1h candle 7 closed — session close"
                    body = (
                        "<b>1h candle 7 of 7 closed — session close (16:00 ET)</b>\n"
                        "Final 1h bar of the day. Review your charts + mark tomorrow's levels."
                    )
                else:
                    title = f"1h candle {idx} closed"
                    body = (
                        f"<b>1h candle {idx} of 7 closed</b>\n"
                        f"Time: {hour:02d}:{minute:02d} ET\n"
                        f"Check your charts."
                    )
                # NOTE: the SPY levels read is delivered by its OWN hourly job (below), NOT folded
                # in here — the equity candle ping is gated behind CANDLE_2H_NOTIFICATIONS_ENABLED,
                # which is OFF on Railway, so folding levels in here silently killed them (2026-08-05).
                _broadcast_telegram(body, f"2h#{idx}", "candle_ping_equity")
                _broadcast_push(title, body.replace("<b>", "").replace("</b>", ""), f"2h#{idx}", "candle_ping_equity")
                _write_candle_report(body, f"2h#{idx}")

            _candle2h_on = os.getenv("CANDLE_2H_NOTIFICATIONS_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
            logger.info("Candle 2h equity pings enabled: %s", _candle2h_on)
            if _candle2h_on:
                _et_tz = _pytz.timezone("America/New_York")
                for idx, hour, minute, is_final in _CANDLE_2H_SCHEDULE:
                    scheduler.add_job(
                        _notify_candle_close,
                        CronTrigger(day_of_week="mon-fri", hour=hour, minute=minute, timezone=_et_tz),
                        args=[idx, hour, minute, is_final],
                        id=f"candle_2h_close_{idx}",
                        misfire_grace_time=60,
                        replace_existing=True,
                    )
                logger.info("Registered 7 cron jobs for 1h equity candle pings")

            # 4H candle-close pings on the 24h (UTC) session (user 2026-12-03: "make it 4h since I
            # trade each 4h candle ... send to telegrams"). A 4H candle anchored to 00:00 UTC closes
            # at 04:00 / 08:00 / 12:00 / 16:00 / 20:00 / 24:00 UTC → 6 pings/day, 24/7. Firing AT an
            # even-4 UTC hour h means the (h-4 → h) candle just closed (h=0 → the 20:00→00:00 one).
            # This is the SAME grid as the 4h-candle-close pine's "24h (UTC)" mode, so chart + Telegram
            # agree. BROADCAST to every Telegram-linked user (pref=None), not opt-in gated — per the
            # user's choice (2026-12-03). Supersedes the old hourly "crypto" candle stream.
            def _notify_4h_candle(hour: int) -> None:
                title = f"4H candle closed — {hour:02d}:00 UTC"
                body = (
                    f"<b>⏰ 4H candle closed — {hour:02d}:00 UTC</b>\n"
                    f"Trade the new 4H candle — review your charts."
                )
                _broadcast_telegram(body, f"4h24h#{hour:02d}", None)
                _write_candle_report(body, f"4h24h#{hour:02d}")

            # Own env gate (default ON) so a stale CANDLE_2H_CRYPTO_ENABLED=false override on Railway
            # — set long ago to kill the old hourly crypto spam — can't keep the 4H stream dark.
            _candle4h_on = os.getenv("CANDLE_4H_24H_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
            logger.info("Candle 4H (24h/UTC) pings enabled: %s", _candle4h_on)
            if _candle4h_on:
                _utc_tz = _pytz.utc
                for _ch in range(0, 24, 4):
                    scheduler.add_job(
                        _notify_4h_candle,
                        CronTrigger(hour=_ch, minute=0, timezone=_utc_tz),
                        args=[_ch],
                        id=f"candle_4h_24h_{_ch:02d}",
                        misfire_grace_time=60,
                        replace_existing=True,
                    )
                logger.info("Registered 6 cron jobs for 4H candle pings (24/7 UTC, broadcast)")

            # ── 4H LEVEL SCANNER (user 2026-12-04: "lets also try the scanner approach and tomorrow
            # we see if its accurate") — a server-side re-implementation of the 4h-candle-close pine's
            # break/reclaim/reject signals (analytics/fourh_level_scan.py), run as a PARALLEL trial
            # against the TV-native alert binding. Delivered on its OWN tagged stream (🧪 SCANNER) to
            # the FOUNDER ONLY (not broadcast), fully independent of /tv/webhook so both streams fire
            # freely and can be compared bar-for-bar. Gated by FOURH_SCAN_ENABLED (default ON);
            # FOURH_SCAN_SYMBOLS defaults to SPY,QQQ,SMH,NVDA,MU,SNDK. Polls every 3 min.
            try:
                from analytics import fourh_level_scan as _fls

                if _fls._enabled():
                    def _fls_send(body: str, label: str) -> None:
                        try:
                            from sqlalchemy import select as _sel
                            from app.models.user import User as _User
                            from app.dependencies import ADMIN_EMAILS as _ADMINS
                            from alerting.notifier import _send_telegram_to as _tg1
                            with sync_session_factory() as _s:
                                _admins = _s.execute(
                                    _sel(_User).where(_User.email.in_(list(_ADMINS)))
                                ).scalars().all()
                            _n = 0
                            for _u in _admins:
                                if _u.telegram_enabled and _u.telegram_chat_id:
                                    _tg1(body, _u.telegram_chat_id, parse_mode="HTML")
                                    _n += 1
                            logger.info("FOURH SCAN DELIVER: %s -> %d founder chat(s)", label, _n)
                        except Exception:
                            logger.exception("FOURH SCAN deliver failed: %s", label)

                    scheduler.add_job(
                        lambda: _fls.run(_fls_send),
                        "interval",
                        minutes=3,
                        id="fourh_level_scan",
                        misfire_grace_time=60,
                        max_instances=1,
                        coalesce=True,
                        replace_existing=True,
                    )
                    logger.info(
                        "4H level scanner registered (3-min poll, founder-only, symbols=%s)",
                        ",".join(_fls._symbols()),
                    )
                else:
                    logger.info("4H level scanner disabled (FOURH_SCAN_ENABLED=false)")
            except Exception:
                logger.exception("Failed to register 4H level scanner job")

            # ── 2H REGULAR-SESSION candle-close pings (user 2026-12-04: "send me a 2h candle closure
            # for a regular sessions ... every two hours close candle from 8:30 cst ... run it for today
            # as well (backfill)"). 8:30 CST = 09:30 ET RTH open, so the TradingView 120-min RTH bars
            # close at 11:30 / 13:30 / 15:30 ET and the final 30-min stub (15:30-16:00) at 16:00 ET —
            # 4 pings/session. BROADCAST to every Telegram-linked user (pref=None), matching the user's
            # standing candle-ping choice ("All Telegram-linked users"). Distinct from the OLD hourly
            # CANDLE_2H_NOTIFICATIONS block (mislabeled 2h, opt-in, off in prod) — this is the true 2H.
            # Own gate CANDLE_2H_RTH_ENABLED (default ON). Per-close idempotency via a market_reports
            # claim row so a redeploy near a close never double-sends; the SAME claim also lets the
            # startup BACKFILL (founder-only, for today's already-passed closes) coexist with the live
            # cron without duplicates.
            _C2H_RTH_SCHEDULE = [
                # (idx, et_hour, et_min, cst_label, range_et, is_final)
                (1, 11, 30, "10:30 CST", "9:30-11:30", False),
                (2, 13, 30, "12:30 CST", "11:30-13:30", False),
                (3, 15, 30, "14:30 CST", "13:30-15:30", False),
                (4, 16, 0,  "15:00 CST", "15:30-16:00", True),
            ]

            def _c2h_rth_body(idx: int, et_h: int, et_m: int, cst: str, rng: str, is_final: bool,
                              backfill: bool = False, spy_ctx: str = "") -> str:
                head = ("2H candle 4 of 4 — session close (16:00 ET)" if is_final
                        else f"2H candle {idx} of 4 closed")
                pre = "🧪 (backfill) " if backfill else "⏰ "
                ctx_line = f"{spy_ctx}\n" if spy_ctx else ""
                return (
                    f"<b>{pre}{head}</b>\n"
                    f"{et_h:02d}:{et_m:02d} ET ({cst}) · regular session\n"
                    f"Candle {idx}: {rng} ET\n"
                    f"{ctx_line}"
                    f"Trade the new 2H candle — review your charts."
                )

            def _spy_2h_ctx(et_h: int, et_m: int, sd: str) -> str:
                """SPY 2H structure line as of this candle's close (sd = YYYY-MM-DD)."""
                try:
                    from datetime import datetime as _dt3
                    from analytics.spy_2h_context import context_line
                    as_of = _dt3.strptime(sd, "%Y-%m-%d").replace(hour=et_h, minute=et_m)
                    return context_line(as_of)
                except Exception:
                    logger.exception("2H RTH: SPY context failed")
                    return ""

            def _c2h_rth_claim(tag: str, sd: str) -> bool:
                """Claim (kind=c2h_rth_<tag>, session_date) once per day; True if WE claimed it."""
                try:
                    from sqlalchemy import text
                    with sync_session_factory() as db:
                        # Claim prefix carries a content version ("ctx") so adding the SPY
                        # context re-fires today's backfill once with the new content instead
                        # of being blocked by the plain-ping rows from the prior deploy.
                        res = db.execute(text(
                            "INSERT INTO market_reports (kind, session_date, body, created_at) "
                            "VALUES (:k, :sd, '', now()) ON CONFLICT (kind, session_date) DO NOTHING"
                        ), {"k": f"c2h_rth_ctx_{tag}", "sd": sd})
                        db.commit()
                        return res.rowcount == 1
                except Exception:
                    logger.exception("2H RTH claim failed for %s", tag)
                    return True  # fail-open: a rare duplicate beats a silently dropped ping

            def _notify_2h_rth(idx: int, et_h: int, et_m: int, cst: str, rng: str, is_final: bool) -> None:
                from datetime import datetime as _dt2
                sd = _dt2.now(_pytz.timezone("America/New_York")).strftime("%Y-%m-%d")
                tag = f"{et_h:02d}{et_m:02d}"
                if not _c2h_rth_claim(tag, sd):
                    logger.info("2H RTH %s already sent today — skip", tag)
                    return
                body = _c2h_rth_body(idx, et_h, et_m, cst, rng, is_final,
                                     spy_ctx=_spy_2h_ctx(et_h, et_m, sd))
                _broadcast_telegram(body, f"2hRTH#{idx}", None)

            def _send_2h_rth_founder(body: str, label: str) -> int:
                try:
                    from sqlalchemy import select as _sel
                    from app.models.user import User as _User
                    from app.dependencies import ADMIN_EMAILS as _ADMINS
                    from alerting.notifier import _send_telegram_to as _tg1
                    with sync_session_factory() as _s:
                        _admins = _s.execute(
                            _sel(_User).where(_User.email.in_(list(_ADMINS)))
                        ).scalars().all()
                    _n = 0
                    for _u in _admins:
                        if _u.telegram_enabled and _u.telegram_chat_id:
                            _tg1(body, _u.telegram_chat_id, parse_mode="HTML")
                            _n += 1
                    logger.info("2H RTH backfill %s -> %d founder chat(s)", label, _n)
                    return _n
                except Exception:
                    logger.exception("2H RTH backfill send failed: %s", label)
                    return 0

            def _backfill_2h_rth() -> None:
                from datetime import datetime as _dt2
                now = _dt2.now(_pytz.timezone("America/New_York"))
                if now.weekday() >= 5:  # weekend — nothing to backfill
                    return
                sd = now.strftime("%Y-%m-%d")
                now_min = now.hour * 60 + now.minute
                for idx, et_h, et_m, cst, rng, is_final in _C2H_RTH_SCHEDULE:
                    if now_min <= (et_h * 60 + et_m):
                        continue  # not closed yet — the live cron will handle it
                    tag = f"{et_h:02d}{et_m:02d}"
                    if not _c2h_rth_claim(tag, sd):
                        continue  # live cron already sent it
                    body = _c2h_rth_body(idx, et_h, et_m, cst, rng, is_final, backfill=True,
                                         spy_ctx=_spy_2h_ctx(et_h, et_m, sd))
                    _send_2h_rth_founder(body, f"2hRTH-bf#{idx}")

            _candle2h_rth_on = os.getenv("CANDLE_2H_RTH_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
            logger.info("Candle 2H RTH pings enabled: %s", _candle2h_rth_on)
            if _candle2h_rth_on:
                _et_rth_tz = _pytz.timezone("America/New_York")
                for idx, et_h, et_m, cst, rng, is_final in _C2H_RTH_SCHEDULE:
                    scheduler.add_job(
                        _notify_2h_rth,
                        CronTrigger(day_of_week="mon-fri", hour=et_h, minute=et_m, timezone=_et_rth_tz),
                        args=[idx, et_h, et_m, cst, rng, is_final],
                        id=f"candle_2h_rth_{idx}",
                        misfire_grace_time=120,
                        replace_existing=True,
                    )
                logger.info("Registered 4 cron jobs for 2H RTH candle pings (11:30/13:30/15:30/16:00 ET, broadcast)")
                try:
                    _backfill_2h_rth()  # one-shot: today's already-passed closes, founder-only
                except Exception:
                    logger.exception("2H RTH backfill run failed")

            # ── Hourly LEVELS agent (user 2026-08-02) — AI read of WHERE SPY sits vs its FULL structural
            # stack: PDH/PDL, PWH/PWL, PMH/PML, PQH/PQL, the last two 4H candle H/L, and the MA stack.
            # SPY ONLY, during RTH (user 2026-08-03: dropped the BTC weekend test). Opt-in via the
            # 'levels_hourly' toggle (only the founder is enabled for now). Telegram + push.
            _levels_last: dict = {}  # symbol -> structural key; skip an hourly repeat when nothing changed
            def _push_levels(symbol: str, is_crypto: bool, label: str, mkt_guard: bool) -> None:
                if mkt_guard and not is_market_hours():
                    return
                try:
                    from analytics.spy_levels_agent import compute_levels, narrate
                    from datetime import datetime as _dtl
                    lv = compute_levels(symbol, is_crypto)
                    if not lv:
                        logger.info("LEVELS %s: no data", symbol)
                        return
                    _tl = _dtl.now(_pytz.timezone("America/New_York")).strftime("%H:%M ET")
                    lv["session_time"] = _tl
                    from analytics.spy_levels_agent import _det_bias as _db, _bracket as _bk
                    _su, _re = _bk(lv)
                    _key = f"{_db(lv)}|{(_su[0] + ':' + str(round(_su[1], 2))) if _su else '-'}|{(_re[0] + ':' + str(round(_re[1], 2))) if _re else '-'}|{lv.get('h1_trend')}"
                    if _levels_last.get(symbol) == _key:
                        logger.info("LEVELS %s: unchanged since last hour — skip repeat", symbol)
                        return
                    _levels_last[symbol] = _key
                    read = narrate(lv, symbol=label)
                    body = f"<b>📊 {label} levels · {_tl}</b>\n{read}"
                    _broadcast_telegram(body, f"levels:{label}", "levels_hourly")
                    _broadcast_push(f"{label} levels · {_tl}", read, f"levels:{label}", "levels_hourly")
                except Exception:
                    logger.exception("LEVELS push failed for %s", symbol)

            # Hourly LEVELS push — RESTORED 2026-08-05. It had been folded into the equity candle
            # ping, but that ping is gated behind CANDLE_2H_NOTIFICATIONS_ENABLED (OFF on Railway), so
            # the fold-in went dark and the founder's hourly levels notifications stopped. Levels are
            # their own reliable job again: hourly at :00 during RTH, one push per symbol in
            # HOURLY_LEVELS_SYMBOLS, gated per-user by the 'levels_hourly' pref. Own env gate (default
            # ON) so the candle-ping override can never silence it.
            _levels_on = os.getenv("LEVELS_HOURLY_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
            logger.info("Hourly levels push enabled: %s", _levels_on)
            if _levels_on:
                _lv_syms = [x.strip().upper() for x in os.getenv("HOURLY_LEVELS_SYMBOLS", "SPY,QQQ,NVDA,AAPL").split(",") if x.strip()]
                def _push_levels_all():
                    for _s in _lv_syms:
                        _push_levels(_s, False, _s, True)
                _et_lv = _pytz.timezone("America/New_York")
                for _lh in (10, 11, 12, 13, 14, 15):
                    scheduler.add_job(
                        _push_levels_all,
                        CronTrigger(day_of_week="mon-fri", hour=_lh, minute=0, timezone=_et_lv),
                        id=f"levels_hourly_{_lh}",
                        misfire_grace_time=120,
                        replace_existing=True,
                    )
                logger.info("Registered 6 hourly levels-push jobs (RTH, per-symbol: %s)", _lv_syms)

            # ETH 4h candle closes (UTC, 24/7): 6/day at 00, 04, 08, 12, 16, 20.
            # No "final candle" framing since crypto trades continuously.
            # Plus a startup fire on every Railway redeploy as a sanity check
            # that the pipeline is healthy.
            # ETH 4h candle pings REMOVED 2026-08-02 — superseded by the crypto 2h opt-in schedule above
            # (candle_ping_crypto). The old ETH_CANDLE_NOTIFICATIONS_ENABLED gate is now unused.
        except Exception:
            logger.exception("Failed to register candle-close notification jobs")

        # EOD cleanup — close stale active entries at 4:30 PM ET
        def _eod_cleanup():
            try:
                from datetime import date as _date
                with sync_session_factory() as db:
                    from app.models.alert import ActiveEntry
                    today = _date.today().isoformat()
                    db.execute(
                        ActiveEntry.__table__.update()
                        .where(ActiveEntry.session_date == today, ActiveEntry.status == "active")
                        .values(status="closed")
                    )
                    db.commit()
                    logger.info("EOD cleanup: closed stale active entries")
            except Exception:
                logger.exception("EOD cleanup failed")

        scheduler.add_job(
            _eod_cleanup,
            "cron",
            hour=16, minute=30,
            timezone="America/New_York",
            day_of_week="mon-fri",
            id="eod_cleanup",
            replace_existing=True,
        )

        # Daily EOD review — 4:35 PM ET weekdays (after EOD cleanup)
        # Gated behind AI_SCHEDULED_JOBS_ENABLED (default false) — AI call.
        if _ai_jobs_on:
            def _daily_review():
                try:
                    from analytics.weekly_review import send_daily_reviews
                    count = send_daily_reviews()
                    logger.info("Daily EOD reviews sent: %d", count)
                except Exception:
                    logger.exception("Daily EOD review failed")

            scheduler.add_job(
                _daily_review,
                "cron",
                hour=16, minute=35,
                timezone="America/New_York",
                day_of_week="mon-fri",
                id="daily_review",
                replace_existing=True,
            )

        # Trade Replay + Auto-Journal — 4:40 PM ET weekdays. Calls Anthropic
        # for journal narrative — gated behind AI_SCAN_ENABLED so the TV-only
        # shutdown path doesn't keep burning tokens here.
        if _ai_scan_enabled:
            def _trade_replay():
                try:
                    from analytics.trade_replay import generate_replays
                    count = generate_replays(sync_session_factory)
                    logger.info("Trade replay: %d journal entries created", count)
                except Exception:
                    logger.exception("Trade replay failed")

            scheduler.add_job(
                _trade_replay,
                "cron",
                hour=16, minute=40,
                timezone="America/New_York",
                day_of_week="mon-fri",
                id="trade_replay",
                replace_existing=True,
            )

            # Weekly coaching review — Friday 5 PM ET. Anthropic-backed.
            def _weekly_review():
                try:
                    from analytics.weekly_review import send_weekly_reviews
                    count = send_weekly_reviews()
                    logger.info("Weekly reviews sent: %d", count)
                except Exception:
                    logger.exception("Weekly review failed")

            scheduler.add_job(
                _weekly_review,
                "cron",
                hour=17, minute=0,
                timezone="America/New_York",
                day_of_week="fri",
                id="weekly_review",
                replace_existing=True,
            )

        # In-Play Volume Screener (spec 62): weekly universe rebuild + market-hours
        # refresh. Sync wrappers drive the async DB via asyncio.run. Market-hours
        # gating is inside the job; the interval fires year-round but no-ops when closed.
        try:
            from app.services.screener_service import refresh_in_play_job, rebuild_universe_job
            _scr_min = int(settings.SCREENER_REFRESH_MINUTES)
            scheduler.add_job(
                rebuild_universe_job, "cron", hour=6, minute=0,
                timezone="America/New_York", day_of_week="sun",
                id="screener_universe_rebuild", replace_existing=True,
            )
            scheduler.add_job(
                refresh_in_play_job, "interval", minutes=_scr_min,
                id="screener_in_play_refresh", replace_existing=True,
            )
            # Swing screener: daily-bar scan, NOT market-gated (valid all week).
            # Two scheduled runs — anticipate in the morning (yesterday's settled
            # bar), confirm into the close (today's near-final bar, 30 min before
            # the bell — the "trade the close" read). Plus on-demand.
            from app.services.screener_service import (
                refresh_swing_job, refresh_swing_small_job,
                refresh_swing_close_job, refresh_swing_small_close_job,
                refresh_weekly_stage_job, refresh_conviction_job, bootstrap_job,
                refresh_emerging_job, refresh_growth_job,
            )
            scheduler.add_job(
                refresh_swing_job, "cron", hour=7, minute=30,
                timezone="America/New_York",
                id="screener_swing_refresh", replace_existing=True,
            )
            scheduler.add_job(
                refresh_swing_small_job, "cron", hour=7, minute=40,
                timezone="America/New_York",
                id="screener_swing_small_refresh", replace_existing=True,
            )
            # Close runs — 30 min before the 4 PM ET close, market days only.
            scheduler.add_job(
                refresh_swing_close_job, "cron", day_of_week="mon-fri", hour=15, minute=30,
                timezone="America/New_York",
                id="screener_swing_close", replace_existing=True,
            )
            scheduler.add_job(
                refresh_swing_small_close_job, "cron", day_of_week="mon-fri", hour=15, minute=35,
                timezone="America/New_York",
                id="screener_swing_small_close", replace_existing=True,
            )
            # Weekly Stage (Weinstein 30wMA) — weekly bars change weekly, so scan
            # once a week (Monday ~08:00 ET). Read-only discovery; no alerts.
            scheduler.add_job(
                refresh_weekly_stage_job, "cron", day_of_week="mon", hour=8, minute=0,
                timezone="America/New_York",
                id="screener_weekly_stage", replace_existing=True,
            )
            # Conviction screener — analyst/trend data on daily bars, not market-
            # gated. Refresh once each morning so the Today tab's conviction source
            # stays current (bootstrap_job seeds an initial snapshot on deploy).
            scheduler.add_job(
                refresh_conviction_job, "cron", hour=7, minute=45,
                timezone="America/New_York",
                id="screener_conviction_refresh", replace_existing=True,
            )
            # Emerging Leaders (#64-O) — themed discovery scout. The Stage signal is a
            # weekly-bar event, but volume/sector can shift sooner, so scan DAILY
            # (mon-fri ~08:10 ET) — it's cheap (pure math). The PUSH is event-driven:
            # refresh_emerging only notifies when a NEW name enters the board, so a
            # daily scan never spams. Read-only discovery.
            scheduler.add_job(
                refresh_emerging_job, "cron", day_of_week="mon-fri", hour=8, minute=10,
                timezone="America/New_York",
                id="screener_emerging_refresh", replace_existing=True,
            )
            # Growth Leaders (Long-term Core) — analyst/fundamentals on daily bars, not
            # market-gated. Daily morning refresh (~07:50 ET) so the board stays fresh
            # like conviction/emerging (was manual/on-demand only → went stale).
            scheduler.add_job(
                refresh_growth_job, "cron", day_of_week="mon-fri", hour=7, minute=50,
                timezone="America/New_York",
                id="screener_growth_refresh", replace_existing=True,
            )
            # Scheduler jobs run on worker threads but the async DB engine is bound
            # to this (the app's main) loop — hand it to the service so jobs submit
            # their coroutines back to it instead of a dead asyncio.run() loop.
            import asyncio as _asyncio
            from app.services.screener_service import set_main_loop
            set_main_loop(_asyncio.get_running_loop())
            # One-shot on startup: build universe if empty + initial swing scan,
            # so both screeners self-populate on deploy (idempotent across restarts).
            scheduler.add_job(bootstrap_job, id="screener_bootstrap", replace_existing=True)
            logger.info("Screener jobs registered (weekly rebuild + %d-min in-play + daily swing + bootstrap)", _scr_min)
        except Exception:
            logger.exception("Failed to register screener jobs")

        # Social Buzz — RETIRED 2026-07-03. The social-feed feature is gone, but these
        # jobs (hourly buzz refresh, Social+Grade-A push, and the per-user watchlist-buzz
        # "X is trending · most-talked-about · N mentions" push) were still registering and
        # notifying users. Now OFF BY DEFAULT — set SOCIAL_BUZZ_ENABLED=1 only to revive.
        if os.environ.get("SOCIAL_BUZZ_ENABLED", "false").lower() in ("1", "true", "yes"):
            try:
                def _social_buzz_refresh():
                    try:
                        from analytics.social_buzz import refresh_social_buzz
                        summary = refresh_social_buzz(sync_session_factory)
                        logger.info("Social buzz refresh: %s", summary)
                    except Exception:
                        logger.exception("Social buzz refresh failed")

                def _social_buzz_cleanup():
                    try:
                        from analytics.social_buzz import cleanup_old_snapshots
                        cleanup_old_snapshots(sync_session_factory, keep_days=7)
                    except Exception:
                        logger.exception("Social buzz cleanup failed")

                scheduler.add_job(
                    _social_buzz_refresh, "interval", minutes=60,
                    id="social_buzz_refresh", replace_existing=True,
                )
                # Self-populate on startup so the tab isn't empty until 4am ET tomorrow.
                scheduler.add_job(_social_buzz_refresh, id="social_buzz_initial")

                # Social + Grade-A cross-detect — every 5 min during market hours,
                # scan the top trending symbols for intraday Grade A. When detected,
                # fire a push notification (once per (symbol, day)) to all users
                # with push enabled. The "🔥 Social + Grade A" moment — symbols
                # the user might NOT have on their TV setup but that just lined
                # up across both signals.
                def _social_grade_a_check():
                    try:
                        from analytics.social_grade_a_watch import check_social_grade_a
                        summary = check_social_grade_a(sync_session_factory)
                        logger.info("Social+A check: %s", summary)
                    except Exception:
                        logger.exception("Social+A check failed")

                scheduler.add_job(
                    _social_grade_a_check, "interval", minutes=5,
                    id="social_grade_a_check", replace_existing=True,
                )

                # Per-user watchlist-buzz push — hourly (the snapshot only
                # changes hourly). Pings a user when one of THEIR watchlist
                # names enters the trending list or spikes in mentions. Deduped
                # per (user, symbol, day). Set WATCHLIST_BUZZ_ALERTS_ENABLED=0
                # to disable.
                if os.environ.get("WATCHLIST_BUZZ_ALERTS_ENABLED", "true").lower() not in ("0", "false", "no"):
                    def _watchlist_buzz_check():
                        try:
                            from analytics.social_watchlist_alert import check_watchlist_buzz
                            summary = check_watchlist_buzz(sync_session_factory)
                            logger.info("Watchlist buzz check: %s", summary)
                        except Exception:
                            logger.exception("Watchlist buzz check failed")

                    scheduler.add_job(
                        _watchlist_buzz_check, "interval", minutes=60,
                        id="watchlist_buzz_check", replace_existing=True,
                    )

                # Weekly cleanup of stale snapshots.
                scheduler.add_job(
                    _social_buzz_cleanup, "cron", day_of_week="sun", hour=3, minute=0,
                    timezone="America/New_York",
                    id="social_buzz_cleanup", replace_existing=True,
                )
                logger.info("Registered Social Buzz cron: hourly refresh + Sun 3am cleanup")
            except Exception:
                logger.exception("Failed to register Social Buzz cron")

        # Outside-RTH digest — equity alerts that fired premarket or after-hours are
        # persisted with suppressed_reason="outside_rth" instead of pinging through the
        # pre/post session (SPY/QQQ are exempt and route live). One summary at 9:35 ET
        # gives the gap information back without the individual interruptions.
        # Set OUTSIDE_RTH_DIGEST_ENABLED=0 to disable.
        if os.environ.get("OUTSIDE_RTH_DIGEST_ENABLED", "true").lower() not in ("0", "false", "no"):
            try:
                from apscheduler.triggers.cron import CronTrigger as _CT_ORD
                import pytz as _pytz_ord
                _et_ord = _pytz_ord.timezone("America/New_York")

                def _outside_rth_digest():
                    try:
                        from datetime import datetime as _dt, timedelta as _td
                        from sqlalchemy import select as _select
                        from api.app.models.alert import Alert as _Alert
                        from alerting.notifier import _send_telegram as _tg

                        _since = _dt.utcnow() - _td(hours=18)
                        with sync_session_factory() as _s:
                            _rows = _s.execute(
                                _select(_Alert.symbol, _Alert.alert_type, _Alert.direction, _Alert.price)
                                .where(_Alert.suppressed_reason == "outside_rth")
                                .where(_Alert.created_at >= _since)
                            ).all()
                        if not _rows:
                            logger.info("Outside-RTH digest: nothing suppressed overnight")
                            return
                        # collapse to one line per symbol+direction — the same name firing
                        # five times premarket is one fact, not five
                        _seen: dict[tuple[str, str], dict] = {}
                        for _sym, _at, _dir, _px in _rows:
                            _k = (_sym, (_dir or "").upper())
                            _e = _seen.get(_k)
                            if _e is None:
                                _seen[_k] = {"n": 1, "types": {_at}, "px": _px}
                            else:
                                _e["n"] += 1
                                _e["types"].add(_at)
                        _lines = []
                        for (_sym, _dir), _e in sorted(_seen.items(), key=lambda kv: -kv[1]["n"]):
                            _arrow = "▲" if _dir == "BUY" else "▼" if _dir == "SHORT" else "•"
                            _extra = f" ×{_e['n']}" if _e["n"] > 1 else ""
                            _lines.append(f"{_arrow} {_sym}{_extra} — {', '.join(sorted(_e['types']))[:60]}")
                        _body = (
                            "🌙 <b>Outside-RTH digest</b>\n"
                            f"{len(_rows)} alert(s) fired pre/post market and were held back.\n\n"
                            + "\n".join(_lines[:25])
                            + ("\n…" if len(_lines) > 25 else "")
                        )
                        _tg(_body)
                        logger.info("Outside-RTH digest sent: %d rows, %d symbols", len(_rows), len(_seen))
                    except Exception:
                        logger.exception("Outside-RTH digest failed")

                scheduler.add_job(
                    _outside_rth_digest,
                    _CT_ORD(day_of_week="mon-fri", hour=9, minute=35, timezone=_et_ord),
                    id="outside_rth_digest", misfire_grace_time=600, replace_existing=True,
                )
                logger.info("Registered Outside-RTH digest cron: 9:35 ET Mon-Fri")
            except Exception:
                logger.exception("Outside-RTH digest cron registration failed")

        # Premarket Gap Board — scan watchlist ∪ universe for premarket gappers
        # every 15 min during the premarket window (7:00-9:45 ET, Mon-Fri) so the
        # board is ready before the open. Set PREMARKET_GAPS_ENABLED=0 to disable.
        if os.environ.get("PREMARKET_GAPS_ENABLED", "true").lower() not in ("0", "false", "no"):
            try:
                from apscheduler.triggers.cron import CronTrigger as _CT_PMG
                import pytz as _pytz_pmg
                _et_pmg = _pytz_pmg.timezone("America/New_York")

                def _premarket_gaps_refresh():
                    try:
                        from analytics.premarket_gaps import refresh_premarket_gaps
                        summary = refresh_premarket_gaps(sync_session_factory)
                        logger.info("Premarket gaps refresh: %s", summary)
                    except Exception:
                        logger.exception("Premarket gaps refresh failed")

                scheduler.add_job(
                    _premarket_gaps_refresh,
                    _CT_PMG(day_of_week="mon-fri", hour="7-9", minute="0,15,30,45", timezone=_et_pmg),
                    id="premarket_gaps_refresh", misfire_grace_time=300, replace_existing=True,
                )
                logger.info("Registered Premarket Gaps cron: every 15m, 7:00-9:45 ET Mon-Fri")
            except Exception:
                logger.exception("Failed to register Premarket Gaps cron")

        # SPY support/resistance monitor (user 2026-07-28) — every 30 min during RTH, write a
        # spy_levels market_report + push once on a fresh support/resistance touch. SPY_LEVELS_ENABLED=0 disables.
        if os.environ.get("SPY_LEVELS_ENABLED", "true").lower() not in ("0", "false", "no"):
            try:
                from apscheduler.triggers.cron import CronTrigger as _CT_SPY
                import pytz as _pytz_spy
                _et_spy = _pytz_spy.timezone("America/New_York")

                def _spy_levels_refresh():
                    try:
                        from analytics.spy_levels_monitor import refresh_spy_levels
                        body = refresh_spy_levels(sync_session_factory)
                        logger.info("SPY levels refresh: %s", body.get("status") if isinstance(body, dict) else body)
                    except Exception:
                        logger.exception("SPY levels refresh failed")

                scheduler.add_job(
                    _spy_levels_refresh,
                    _CT_SPY(day_of_week="mon-fri", hour="9-16", minute="0,30", timezone=_et_spy),
                    id="spy_levels_refresh", misfire_grace_time=300, replace_existing=True,
                )
                logger.info("Registered SPY levels cron: every 30m, 9:30-16:00 ET Mon-Fri")
            except Exception:
                logger.exception("Failed to register SPY levels cron")

        # scheduler already started at the top of this block (start-early so a
        # late registration failure can't kill all scheduled jobs).
        logger.info("Background monitor jobs registered (3-min poll + EOD/premarket/weekly jobs)")
    except Exception:
        import traceback as _tbo
        try:
            from app.background import monitor as _mon_oe
            _mon_oe._HEARTBEAT["outer_error"] = _tbo.format_exc()[-400:]
        except Exception:
            pass
        logger.exception("Failed to register some background jobs (scheduler still running)")

    # Start Telegram bot — webhook on Railway, polling for local dev
    import os as _os
    import sys
    from pathlib import Path
    _scripts = str(Path(__file__).resolve().parents[2] / "scripts")
    if _scripts not in sys.path:
        sys.path.insert(0, _scripts)

    _use_webhook = bool(_os.environ.get("DATABASE_URL"))  # Railway has DATABASE_URL
    logger.info("Telegram bot: mode=%s", "webhook" if _use_webhook else "polling")

    if _use_webhook:
        # Production: webhook mode — no 409 conflicts
        # Use Railway's direct domain — custom domains' CDN blocks Telegram POSTs
        _webhook_base = "https://worker-production-f56f.up.railway.app"
        logger.info("Telegram bot: webhook_base=%s", _webhook_base)
        try:
            from telegram_bot import setup_webhook
            if await setup_webhook(_webhook_base):
                logger.info("Telegram bot started (webhook mode)")
            else:
                logger.warning("Telegram webhook setup failed")
        except Exception:
            logger.exception("Telegram webhook setup exception")
    else:
        # Local dev: polling (no public URL)
        try:
            from telegram_bot import start_bot_thread
            if start_bot_thread():
                logger.info("Telegram bot started (polling mode)")
            else:
                logger.warning("Telegram bot not started (token missing)")
        except Exception:
            logger.exception("Telegram polling setup exception")

    yield

    # Shutdown — do NOT delete webhook (new instance already registered it)
    if scheduler:
        scheduler.shutdown(wait=False)
    if sync_engine:
        sync_engine.dispose()
    logger.info("Shutdown complete")


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title=settings.APP_NAME,
        version="0.1.0",
        lifespan=lifespan,
    )

    # Rate limiting
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Redirect any prior/retired domain → the current brand domain.
    # Requirements for a redirect to fire: the old domain must still be owned,
    # have DNS pointed at this Railway service, and be added as a Railway custom
    # domain (so TLS terminates and the request reaches this app).
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import RedirectResponse

    CANONICAL_DOMAIN = "https://www.busytradersdesk.com"

    # Web-only legacy domains — safe to 301 immediately (no app loads its UI here).
    LEGACY_DOMAINS = (
        "tradesignalwithai.com",
        "aicopilottrader.com",
        # NOTE: do NOT add "tradingwithai.ai" until the rebranded iOS build is live
        # in the App Store. Installed Capacitor apps load their UI from
        # www.tradingwithai.ai; redirecting that host to a different origin can
        # break the native bridge. Keep it serving the app directly for now, then
        # add it here once App Store adoption is high.
    )

    class DomainRedirectMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            host = request.headers.get("host", "")
            path = request.url.path
            # Exclude /api/ + /telegram/ + health so installed mobile apps and
            # webhooks that still call the old host keep working.
            if (
                any(d in host for d in LEGACY_DOMAINS)
                and not path.startswith(("/api/", "/telegram/"))
                and path != "/healthz"
            ):
                new_url = f"{CANONICAL_DOMAIN}{path}"
                if request.url.query:
                    new_url += f"?{request.url.query}"
                return RedirectResponse(new_url, status_code=301)
            return await call_next(request)

    app.add_middleware(DomainRedirectMiddleware)

    # --- Health check ---
    @app.get("/healthz")
    async def health():
        # Read-only liveness: cycles climbs each poll; last_poll_age_sec small = scanner firing.
        import time as _t
        try:
            from app.background.monitor import poll_heartbeat
            hb = poll_heartbeat()
            started = float(hb.get("started_at", 0.0) or 0.0)
            return {"status": "ok", "alert_loop": {
                "cycles": int(hb.get("cycles", 0)),
                "last_poll_age_sec": round(_t.time() - started, 1) if started > 0 else None,
                "rule_engine": hb.get("rule_engine"),      # was the RULE_ENGINE block entered?
                "outer_error": hb.get("outer_error"),      # did the scheduler block throw before it?
            }}
        except Exception:
            return {"status": "ok"}

    # --- Router registration ---
    from app.routers import (
        auth, watchlist, scanner, market, alerts,
        trades, charts, real_trades, paper_trading, backtest,
        push, settings, swing, intel, learn, billing, admin, referral,
        performance, coach_history, auto_trades,
        tv_webhook,  # Phase 5a — TradingView alert ingest
        public,      # Public (unauth) EOD report endpoints
        focus_list,  # Persisted daily focus list from AI Best Setups
        alert_config,  # Per-alert-type enable/disable toggles
        regime_config,  # Spec 61 — market-gate exempt allow-lists
        earnings,    # Spec 61 — Watchlist earnings calendar + T-7 notifications
        screener,    # Spec 62 — In-Play Volume Screener
        fundamentals,  # Watchlist Details tab — fundamentals + analyst ratings + AI views
        daily,  # Daily Target self-reporting page (gated to one account)
        robinhood,  # Admin: UI-triggered fill import + read-only options greeks
        rumi_signals,  # 2026-11-27 — agent lane signals logged for review
    )
    app.include_router(auth.router, prefix="/api/v1/auth", tags=["auth"])
    app.include_router(watchlist.router, prefix="/api/v1/watchlist", tags=["watchlist"])
    app.include_router(scanner.router, prefix="/api/v1/scanner", tags=["scanner"])
    app.include_router(market.router, prefix="/api/v1/market", tags=["market"])
    app.include_router(alerts.router, prefix="/api/v1/alerts", tags=["alerts"])
    app.include_router(rumi_signals.router, prefix="/api/v1/rumi", tags=["rumi"])
    app.include_router(trades.router, prefix="/api/v1/trades", tags=["trades"])
    app.include_router(charts.router, prefix="/api/v1/charts", tags=["charts"])
    app.include_router(real_trades.router, prefix="/api/v1/real-trades", tags=["real-trades"])
    app.include_router(paper_trading.router, prefix="/api/v1/paper-trading", tags=["paper-trading"])
    app.include_router(backtest.router, prefix="/api/v1/backtest", tags=["backtest"])
    app.include_router(push.router, prefix="/api/v1/push", tags=["push"])
    app.include_router(settings.router, prefix="/api/v1/settings", tags=["settings"])
    app.include_router(swing.router, prefix="/api/v1/swing", tags=["swing"])
    app.include_router(intel.router, prefix="/api/v1/intel", tags=["intel"])
    app.include_router(learn.router, prefix="/api/v1/learn", tags=["learn"])
    app.include_router(billing.router, prefix="/api/v1/billing", tags=["billing"])
    app.include_router(admin.router, prefix="/api/v1/admin", tags=["admin"])
    app.include_router(referral.router, prefix="/api/v1/referral", tags=["referral"])
    app.include_router(performance.router, prefix="/api/v1/performance", tags=["performance"])
    app.include_router(screener.router, prefix="/api/v1/screener", tags=["screener"])
    app.include_router(coach_history.router, prefix="/api/v1", tags=["coach"])
    app.include_router(auto_trades.router, prefix="/api/v1/auto-trades", tags=["auto-trades"])
    app.include_router(focus_list.router, prefix="/api/v1/ai", tags=["focus-list"])
    app.include_router(alert_config.router, prefix="/api/v1/alert-config", tags=["alert-config"])
    app.include_router(regime_config.router, prefix="/api/v1/regime-config", tags=["regime-config"])
    app.include_router(earnings.router, prefix="/api/v1/earnings", tags=["earnings"])
    app.include_router(fundamentals.router, prefix="/api/v1/fundamentals", tags=["fundamentals"])
    app.include_router(daily.router, prefix="/api/v1/daily", tags=["daily"])
    app.include_router(robinhood.router, prefix="/api/v1/robinhood", tags=["robinhood"])
    # Phase 5a — TradingView webhook ingest at /tv/webhook (no /api/v1 prefix
    # so the URL traders paste into Pine Script is short and stable).
    app.include_router(tv_webhook.router, prefix="/tv", tags=["tradingview"])
    # Public (unauthenticated) EOD report — shareable links for marketing.
    app.include_router(public.router, prefix="/api/v1/public", tags=["public"])

    # --- Telegram webhook route (must be before SPA catch-all) ---
    import sys as _sys
    from pathlib import Path as _Path
    _scripts_dir = str(_Path(__file__).resolve().parents[2] / "scripts")
    if _scripts_dir not in _sys.path:
        _sys.path.insert(0, _scripts_dir)
    try:
        from telegram_bot import get_webhook_path, process_webhook_update
        _tg_path = get_webhook_path()

        @app.post(_tg_path, include_in_schema=False)
        async def telegram_webhook(request: Request):
            data = await request.json()
            await process_webhook_update(data)
            return JSONResponse({"ok": True})

        logger.info("Telegram webhook route: POST %s", _tg_path)
    except Exception:
        logger.exception("Could not register Telegram webhook route")

    # --- Serve React frontend (production) ---
    import os
    from pathlib import Path
    from fastapi.staticfiles import StaticFiles
    from fastapi.responses import FileResponse

    dist_dir = Path(__file__).resolve().parents[2] / "web" / "dist"
    if dist_dir.exists():
        # Serve static assets (JS, CSS, images)
        app.mount("/assets", StaticFiles(directory=str(dist_dir / "assets")), name="static")

        from fastapi.responses import RedirectResponse, JSONResponse

        # Short-link redirects for social sharing — expand to full UTM URL.
        # Usage: share tradingwithai.ai/tw (clean) → 302 redirect to /?utm_source=twitter&utm_medium=bio
        SHORT_LINKS = {
            # Platform bios
            "tw":  "utm_source=twitter&utm_medium=bio",
            "tt":  "utm_source=tiktok&utm_medium=bio",
            "ig":  "utm_source=instagram&utm_medium=bio",
            "yt":  "utm_source=youtube&utm_medium=bio",
            "li":  "utm_source=linkedin&utm_medium=bio",
            # Personal sharing
            "dm":  "utm_source=friend&utm_medium=dm",
            "fr":  "utm_source=friend&utm_medium=share",
            # Campaigns — add more as needed
            "launch": "utm_source=direct&utm_medium=campaign&utm_campaign=launch",
        }

        # Catch-all: serve index.html for any non-API route (SPA client-side routing).
        # Also handles short-link redirects inline to avoid route conflicts.
        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str):
            # Never intercept API routes — let FastAPI handle 404s
            if full_path.startswith("api/"):
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            # Short-link redirect (only matches if path is a single segment with no file extension)
            if full_path in SHORT_LINKS:
                return RedirectResponse(url=f"/?{SHORT_LINKS[full_path]}", status_code=302)
            # If it's a file that exists in dist, serve it
            file_path = dist_dir / full_path
            if file_path.is_file():
                # Assets have hashed filenames — cache forever
                headers = {"Cache-Control": "public, max-age=31536000, immutable"} if "assets/" in full_path else {}
                return FileResponse(str(file_path), headers=headers)
            # index.html — never cache (so users always get latest build)
            return FileResponse(str(dist_dir / "index.html"), headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

    return app


app = create_app()
