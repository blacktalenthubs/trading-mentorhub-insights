#!/usr/bin/env python3
"""Today's Focus — the trigger board, AUTO-POPULATED FROM SETUP READINESS.

Victor's ruling (2026-11-29): Today's Focus is NOT fed by research. The Fundamental
Scans editions and the Saturday-picks analysis are weekly-review material; a name must
never land here just because a research list liked it (his examples: DAC, LEGH, MKTX).
Focus is built ONLY from the desk scanner's own actionable setups — boards whose rows
carry a concrete setup, a trigger/level, and a stop — ranked by how READY each setup
is to trigger. A research name can still appear, but only when the SCANNER itself has
an actionable setup on it (LEGH qualifies exactly that way — its own rising-MA bounce
row — never because a screen picked it).

TWO READINESS SHAPES (Victor's LEGH example, 2026-11-29: "ready when it breaks that
31 area on volume. Or buy near 8sma if any pullback"):
  1. BREAKOUT-READY — price coiling just under (or just through) a defined trigger.
     Source: breakout_setups rows the scanner flags `actionable`. Entry = the trigger
     (buy_point); the card states the trigger level plainly, with volume as the stated
     quality condition. Ranked by distance to the trigger — nearest first, so names
     at/through it lead.
  2. PULLBACK-READY — an uptrend name pulled back to a key rising line; the buy zone
     is the line itself and the stop is a close back under the line. Sources:
       • support rows bouncing at a rising 20/50 MA or the 200 SMA (the row's own
         bounce = the bar wicked to the line and closed back above it), and
       • weekly_vp rows HOLDING a weekly POC/VWAP/VAL as support (the week opened
         above it) or with a FRESH reclaim (the prior day's first close above it).
     Ranked by distance ABOVE the line — closest to the line first.
     Support rows that fire only on RSI triggers carry no line and no stop, so they
     do NOT qualify. Weekly-value names merely TESTING a level from below (the week
     opened under it) are pressing into resistance, not holding support — excluded.

Ranking is ONE readiness axis across both shapes: the % the price still has to travel
to reach its action point (0 = there now), the source scanner's score as tiebreak.
Capped at the Top 3 and at FOCUS_MAX_DIST from the action point — never padded; a
thin day shows fewer. Inputs are the latest market_reports boards (breakout_setups /
support / weekly_vp), each at most STALE_DAYS old.

The stored body keeps the long-standing shape ({date, market_ok, swing, daytrade,
picks}) so the Today cards and the focus push are untouched: every pick rides in
`swing` (the frontend derives the card target as entry + 2R off the stop, as it always
has for swing picks) and `daytrade` is empty — the old daytrade engine (RSI-30
reclaims + gap-and-go over the prior-day high) is GONE; gap-and-go is not a focus
source. SPY above its daily 8 & 21 EMA still sets the size tag (Full / Half).

    DATABASE_URL=postgresql://... python3 analytics/morning_leaders.py --top 3 [--persist|--publish]
"""
from __future__ import annotations
import argparse, json, os, re, sys
from datetime import datetime, timedelta

STALE_DAYS = 5          # a source board older than this is not a focus input
TOP_CAP = 3             # the board IS the Top 3 Spotlights — never more
FOCUS_MAX_DIST = 4.0    # % from the action point; matches the page's spotlight window
STOP_UNDER = 0.99       # pullback/hold stop: 1% under the line ("a close back under it")

_PATTERN_LABEL = {
    "cup_handle": "Cup & Handle", "flat_base": "Flat Base",
    "ascending_triangle": "Asc. Triangle", "bull_flag": "Bull Flag",
    "horizontal_tba": "TBA breakout", "trendline_break": "Trendline break",
}
_LEVEL_RE = re.compile(r"^(20MA|50MA|200MA|POC|VAL|HVN|VWAP)\s+([\d.]+)$")


def _fresh(session_date: str, today: str) -> bool:
    """A board is a focus input only if it is at most STALE_DAYS old."""
    try:
        d = datetime.strptime(session_date, "%Y-%m-%d").date()
        t = datetime.strptime(today, "%Y-%m-%d").date()
    except Exception:
        return False
    return 0 <= (t - d).days <= STALE_DAYS


def _latest_reports(dsn: str, today: str) -> dict:
    """{kind: (session_date, doc)} — the latest board of each focus source kind with
    session_date <= today, dropped when stale or unparseable."""
    import psycopg2
    out = {}
    conn = psycopg2.connect(dsn, connect_timeout=15)
    try:
        cur = conn.cursor()
        for kind in ("breakout_setups", "support", "weekly_vp"):
            cur.execute(
                "SELECT session_date, body FROM market_reports WHERE kind=%s "
                "AND session_date<=%s ORDER BY session_date DESC LIMIT 1", (kind, today))
            row = cur.fetchone()
            if not row or not _fresh(row[0], today):
                continue
            try:
                doc = json.loads(row[1])
            except Exception:
                continue
            if isinstance(doc, dict):
                out[kind] = (row[0], doc)
        cur.close()
    finally:
        conn.close()
    return out


def _score(dist: float, src_score: float) -> float:
    """Readiness encoded as a score so the frontend's score sort preserves this order:
    distance dominates (0.1% of distance = 1 pt), the scanner's own score (0–100)
    contributes at most 1 pt as the tiebreak."""
    return round(1000.0 - dist * 10.0 + (src_score or 0.0) * 0.01, 2)


def _breakout_candidates(doc: dict) -> list:
    """Shape 1 — BREAKOUT-READY: scanner-actionable breakout rows only. Entry is the
    trigger (buy_point); distance is |pct_to_buy| — how far price sits from the
    trigger, either side (at/through ≈ 0 leads)."""
    out = []
    for r in doc.get("rows") or []:
        try:
            if not r.get("actionable"):
                continue
            bp = float(r["buy_point"]); px = float(r["last_close"])
            stop = float(r["suggested_stop"])
            pct = r.get("pct_to_buy")
            pct = float(pct) if pct is not None else (bp - px) / px * 100.0
            if px <= 0 or bp <= 0 or stop <= 0 or stop >= bp:
                continue
            dist = abs(pct)
            if dist > FOCUS_MAX_DIST:
                continue
            label = _PATTERN_LABEL.get(r.get("pattern") or "", r.get("pattern") or "Breakout")
            vol = (f"volume confirmed ({r.get('rvol')}x) — the break has its volume"
                   if r.get("volume_ok") else
                   f"volume light ({r.get('rvol')}x) — the break needs volume to count")
            reasons = [r.get("reason") or f"{label} — trigger ${bp:.2f}", vol]
            out.append({
                "symbol": r["ticker"].upper(), "pattern": label, "price": round(px, 2),
                "buy_point": round(bp, 2), "buy_range": [round(bp, 2), round(bp, 2)],
                "stop": round(stop, 2),
                "state": "breaking" if pct <= 0 else "coiling",
                "reasons": reasons, "_dist": dist, "_src": float(r.get("score") or 0),
            })
        except Exception:
            continue
    return out


def _support_candidates(doc: dict) -> list:
    """Shape 2a — PULLBACK-READY from At Support: rows whose bar wicked to a rising
    20/50 MA (or the 200 SMA) and closed back above it. The buy zone is the line
    itself (the highest fired MA — the first line a pullback meets); the stop sits
    just under the lowest fired level (the bounce structure's floor) — a close back
    under the line kills it. RSI-only rows carry no line and never qualify."""
    out = []
    for r in doc.get("rows") or []:
        try:
            if not r.get("at_support"):
                continue
            triggers = r.get("triggers") or []
            levels = {}
            for lv in r.get("levels") or []:
                m = _LEVEL_RE.match(str(lv).strip())
                if m:
                    levels[m.group(1)] = float(m.group(2))
            ma_lines = {}
            if "Rising 20/50 MA" in triggers:
                for k in ("20MA", "50MA"):
                    if k in levels:
                        ma_lines[k] = levels[k]
            if "200 SMA" in triggers and "200MA" in levels:
                ma_lines["200MA"] = levels["200MA"]
            if not ma_lines:
                continue                        # no MA line → not the pullback shape
            px = float(r["price"])
            line_key = max(ma_lines, key=lambda k: ma_lines[k])   # nearest line under price
            line = ma_lines[line_key]
            if px <= 0 or line <= 0:
                continue
            dist = max(0.0, (px - line) / line * 100.0)           # distance ABOVE the line
            if dist > FOCUS_MAX_DIST:
                continue
            floor = min(levels.values()) if levels else line
            stop = round(min(line, floor) * STOP_UNDER, 2)
            if stop >= line:
                stop = round(line * STOP_UNDER, 2)
            label = {"20MA": "rising 20MA", "50MA": "rising 50MA", "200MA": "200 SMA"}[line_key]
            others = [f"{k} ${v:.2f}" for k, v in sorted(levels.items()) if k != line_key]
            r1 = f"Bounced at the {label} ${line:.2f} — the buy zone is the line itself"
            if others:
                r1 += f" · also fired: {', '.join(others)}"
            out.append({
                "symbol": r["sym"].upper(), "pattern": f"Pullback · {label}",
                "price": round(px, 2), "buy_point": round(line, 2),
                "buy_range": [round(line, 2), round(line, 2)], "stop": stop,
                "state": "at the line",
                "reasons": [r1, f"stop — a close back under the line (${stop:.2f})"],
                "_dist": dist, "_src": 50.0,
            })
        except Exception:
            continue
    return out


def _weekly_value_candidates(doc: dict) -> list:
    """Shape 2b — PULLBACK/HOLD from Weekly Value: names HOLDING a weekly POC/VWAP/VAL
    as support (the week opened above it) or with a FRESH reclaim (the prior day's
    first close above it). The level is the buy zone; the stop is a close back under
    it. Names merely testing a level from below are excluded (resistance, not support)."""
    out = []
    for r in doc.get("rows") or []:
        try:
            if not (r.get("held") or r.get("fresh")):
                continue
            at = r.get("at")
            if at not in ("POC", "VWAP", "VAL"):
                continue
            level = float(r[{"POC": "poc", "VWAP": "vwap", "VAL": "val"}[at]])
            px = float(r["price"])
            d = r.get({"POC": "d_poc", "VWAP": "d_vwap", "VAL": "d_val"}[at])
            dist = abs(float(d)) if d is not None else abs(px - level) / px * 100.0
            if px <= 0 or level <= 0 or dist > FOCUS_MAX_DIST:
                continue
            stop = round(level * STOP_UNDER, 2)
            fresh = bool(r.get("fresh"))
            r1 = (f"Fresh reclaim — first close above the weekly {at} ${level:.2f}, now holding it as support"
                  if fresh else
                  f"Holding the weekly {at} ${level:.2f} as support (week opened above it)")
            out.append({
                "symbol": r["sym"].upper(),
                "pattern": f"Weekly value · {at}" + (" reclaim" if fresh else " hold"),
                "price": round(px, 2), "buy_point": round(level, 2),
                "buy_range": [round(level, 2), round(level, 2)], "stop": stop,
                "state": "at the line",
                "reasons": [r1, f"stop — a close back under the level (${stop:.2f})"],
                "_dist": dist, "_src": 50.0,
            })
        except Exception:
            continue
    return out


def build_focus(reports: dict, top: int = 3) -> list:
    """Merge the three sources into ONE readiness ranking: distance to the action
    point ascending, scanner score as tiebreak, one card per symbol (the readier
    setup wins), capped at the Top 3."""
    cands = []
    if "breakout_setups" in reports:
        cands += _breakout_candidates(reports["breakout_setups"][1])
    if "support" in reports:
        cands += _support_candidates(reports["support"][1])
    if "weekly_vp" in reports:
        cands += _weekly_value_candidates(reports["weekly_vp"][1])
    cands.sort(key=lambda c: (c["_dist"], -c["_src"], c["symbol"]))
    picks, seen = [], set()
    for c in cands:
        if c["symbol"] in seen:
            continue
        seen.add(c["symbol"])
        c = dict(c)
        c["score"] = _score(c.pop("_dist"), c.pop("_src"))
        c["type"] = "SWING"
        picks.append(c)
        if len(picks) >= max(1, min(top, TOP_CAP)):
            break
    return picks


def _market_ok() -> bool:
    """SPY above its daily 8 AND 21 EMA = healthy tape. Modulates SIZE only (the
    'weak — half size' tag), never the picks. Fetch failure → weak (the safe tag)."""
    try:
        import yfinance as yf
        spy = yf.download("SPY", period="3mo", interval="1d", progress=False, auto_adjust=False)
        close = spy["Close"].dropna()
        close = close.iloc[:, 0] if hasattr(close, "columns") else close
        return bool(close.iloc[-1] > close.ewm(span=8).mean().iloc[-1]
                    and close.iloc[-1] > close.ewm(span=21).mean().iloc[-1])
    except Exception:
        return False


def _live_overlay(symbols: list) -> dict:
    """Premarket/last 1m print per symbol, so the card's 'now' price is fresh at the
    8:55 run (the source boards carry scan-time prices). Best-effort — {} on failure."""
    out = {}
    if not symbols:
        return out
    try:
        import yfinance as yf
        ld = yf.download(symbols, period="1d", interval="1m", prepost=True,
                         progress=False, auto_adjust=False, group_by="ticker", threads=True)
        for s in symbols:
            try:
                col = (ld[s]["Close"] if len(symbols) > 1 else ld["Close"]).dropna()
                if len(col):
                    out[s] = float(col.iloc[-1])
            except Exception:
                pass
    except Exception:
        pass
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=3)
    ap.add_argument("--persist", action="store_true", help="write the report straight to market_reports (DB, offline)")
    ap.add_argument("--publish", action="store_true", help="POST to the API → persist + PUSH to all users (uses API_BASE/API_TOKEN)")
    args = ap.parse_args()

    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        sys.exit("Set DATABASE_URL.")

    today = datetime.utcnow().strftime("%Y-%m-%d")
    reports = _latest_reports(dsn, today)
    picks = build_focus(reports, top=args.top)

    market_ok = _market_ok()
    pos = "Full" if market_ok else "Half"
    live = _live_overlay([p["symbol"] for p in picks])
    for p in picks:
        p["position"] = pos
        if p["symbol"] in live:
            p["price"] = round(live[p["symbol"]], 2)

    L = [f"# Today's Focus — {today}", ""]
    L.append(f"Market: {'🟢 healthy (SPY above 8 & 21 EMA)' if market_ok else '🔴 weak — half size'}")
    L.append("")
    L.append("## Ready to trigger — scanner setups only (no research lists)")
    if not picks:
        L.append("_No scanner setup is at its trigger or its line today — nothing to chase. Patience._")
    for p in picks:
        L.append(f"### {p['symbol']} — {p['pattern']} · entry ${p['buy_point']} · {p['position']} size")
        for r in p["reasons"]:
            L.append(f"- {r}")
        L.append(f"- stop ${p['stop']} · price now ${p['price']}")
        L.append("")
    report = "\n".join(L)
    print(report)
    print("\n---JSON---")
    print(json.dumps({"market_ok": market_ok,
                      "sources": {k: v[0] for k, v in reports.items()},
                      "swing": picks, "daytrade": []}))

    # STORED body = structured JSON so the app renders rich cards (clickable → Trading).
    # All picks ride in `swing`; `picks` mirrors it for older readers; `daytrade` is
    # empty by design (the gap-and-go / RSI-reclaim daytrade engine was retired from
    # this board on 2026-11-29 — see the module docstring).
    body_json = json.dumps({"date": today, "market_ok": market_ok,
                            "swing": picks, "daytrade": [], "picks": picks})

    if args.publish:
        import urllib.request
        base = os.getenv("API_BASE", "https://tradesignalwithai.com").rstrip("/")
        tok = os.getenv("API_TOKEN")
        if not tok:
            sys.exit("--publish needs API_TOKEN (and optional API_BASE).")
        syms = ", ".join(p["symbol"] for p in picks)
        push_title = ("📋 Today's focus: " + syms) if syms else "📋 No setups in focus today"
        push_body = "Scanner setups at their trigger — tap for the plan." if syms else "Nothing to chase. Patience."
        data = json.dumps({"kind": "morning_focus", "body": body_json, "session_date": today,
                           "push_title": push_title, "push_body": push_body}).encode()
        req = urllib.request.Request(base + "/api/v1/intel/reports/publish", data=data,
                                     headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                print("[published]", json.load(r))
        except Exception as e:
            sys.exit(f"publish failed: {str(e)[:160]}")
    elif args.persist:
        import psycopg2
        conn = psycopg2.connect(dsn, connect_timeout=15)
        try:
            cur = conn.cursor()
            cur.execute("INSERT INTO market_reports (kind, session_date, body, created_at) "
                        "VALUES ('morning_focus', %s, %s, NOW()) "
                        "ON CONFLICT (kind, session_date) DO UPDATE SET body=EXCLUDED.body, created_at=NOW()",
                        (today, body_json))
            conn.commit(); cur.close()
            print(f"[persisted to market_reports kind=morning_focus session_date={today}]")
        finally:
            conn.close()


if __name__ == "__main__":
    main()
