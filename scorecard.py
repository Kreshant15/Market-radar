"""
Bade Sahab · Alert Scorecard

Checks every Fib Sniper and Trap Detector alert that was actually sent
(stored in `alert_log` by alert_store.py) against real 5-minute prices, then
posts a weekly report card to Discord.

How an alert is scored:
- WIN     price reached the alert's target before its stop.
- LOSS    price hit the stop first (if both fall inside one 5m candle we
          assume the stop came first, to stay honest).
- EXPIRED neither was touched while the alert was live. Scored by how far
          price had moved, in R (1R = the distance from entry to stop).

Fib alerts use the posted target (1:2) and the 78.6% stop. Trap alerts use
±1 unit of the trap detector's ATR-based move size.

Run:  python scorecard.py            → score open alerts + post the report
      python scorecard.py --no-post  → score only, print the report
"""
import os
import sys
import json
import psycopg2
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
import alert_store

load_dotenv()
DB_URL  = os.getenv("DATABASE_URL")
WEBHOOK = os.getenv("DISCORD_WEBHOOK_SCORECARD") or os.getenv("DISCORD_WEBHOOK_INTRADAY")

UTC = alert_store.UTC
IST = ZoneInfo("Asia/Kolkata")

# Yahoo only serves 5-minute candles for about the last 60 days.
MAX_LOOKBACK_DAYS = 58
KEEP_DAYS         = 120      # delete scored rows older than this
MIN_SAMPLE        = 5        # below this, a win rate is shown as "too few"

SIGNAL_LABELS = {
    "fib_15m":   "🎯 Fib Sniper 15m",
    "fib_5m":    "🎯 Fib Sniper 5m",
    "trap_bull": "🐂 Bull Trap calls",
    "trap_bear": "🐻 Bear Trap calls",
}


# ── Scoring ──────────────────────────────────────────────────────────────────
def score_alert(bars, direction, target, stop, max_bars):
    """
    bars: closed 5m candles starting right after the alert, oldest first.
    Returns (status, exit_price, resolved_at) or None when still live.
    """
    target, stop = float(target), float(stop)
    window = bars.iloc[:max_bars]
    for ts, bar in window.iterrows():
        high, low = float(bar["High"]), float(bar["Low"])
        if direction == "BULLISH":
            if low <= stop:
                return "LOSS", stop, ts
            if high >= target:
                return "WIN", target, ts
        else:
            if high >= stop:
                return "LOSS", stop, ts
            if low <= target:
                return "WIN", target, ts
    if len(window) >= max_bars and len(window) > 0:
        return "EXPIRED", float(window["Close"].iloc[-1]), window.index[-1]
    return None


def r_multiple(direction, entry, stop, exit_price):
    entry, stop, exit_price = float(entry), float(stop), float(exit_price)
    risk = abs(entry - stop)
    if risk == 0:
        return 0.0
    sign = 1 if direction == "BULLISH" else -1
    return sign * (exit_price - entry) / risk


def fetch_5m(ticker, start, end):
    df = yf.Ticker(ticker).history(start=start, end=end, interval="5m")
    if df.empty:
        return df
    if df.index.tz is None:
        df.index = df.index.tz_localize(UTC)
    # Drop a bar that hasn't closed yet.
    if df.index[-1] + pd.Timedelta(minutes=5) > pd.Timestamp.now(tz="UTC"):
        df = df.iloc[:-1]
    return df


def as_utc(ts):
    if ts is None:
        return None
    ts = pd.Timestamp(ts)
    return ts.tz_localize(UTC) if ts.tzinfo is None else ts.tz_convert(UTC)


def resolve_open_alerts(conn, cursor, now=None):
    now = as_utc(now or datetime.now(UTC))
    cursor.execute("""
        SELECT id, ticker, direction, entry, target, stop, signal_time, max_bars, expires_at
        FROM alert_log WHERE status = 'OPEN'
    """)
    rows = cursor.fetchall()
    if not rows:
        print("No open alerts to score.")
        return 0

    by_ticker = {}
    for row in rows:
        by_ticker.setdefault(row[1], []).append(row)

    oldest_allowed = now - pd.Timedelta(days=MAX_LOOKBACK_DAYS)
    resolved = 0
    for ticker, alerts in by_ticker.items():
        starts = [as_utc(a[6]) for a in alerts if a[6] is not None]
        start  = max(min(starts), oldest_allowed) - pd.Timedelta(minutes=10) if starts else oldest_allowed
        try:
            df = fetch_5m(ticker, start.to_pydatetime(), (now + pd.Timedelta(minutes=5)).to_pydatetime())
        except Exception as e:
            print(f"{ticker}: price fetch failed ({e}) — will retry next run.")
            continue

        for alert_id, _, direction, entry, target, stop, signal_time, max_bars, expires_at in alerts:
            signal_time = as_utc(signal_time)
            expires_at  = as_utc(expires_at)
            result = None
            if signal_time is None or signal_time < oldest_allowed:
                result = ("EXPIRED", None, now, "too old to check — Yahoo keeps only ~60 days of 5m data")
            else:
                bars = df[df.index >= signal_time] if not df.empty else df
                scored = score_alert(bars, direction, target, stop, int(max_bars or 48)) if len(bars) else None
                if scored:
                    result = (*scored, None)
                elif expires_at is not None and now > expires_at:
                    exit_price = float(bars["Close"].iloc[-1]) if len(bars) else None
                    result = ("EXPIRED", exit_price, now, "hit the time cap before enough candles printed")
            if result is None:
                continue
            status, exit_price, resolved_at, note = result
            cursor.execute("""
                UPDATE alert_log
                SET status = %s, exit_price = %s, resolved_at = %s,
                    note = CASE WHEN %s IS NULL THEN note
                                ELSE COALESCE(note || ' · ', '') || %s END
                WHERE id = %s
            """, (status, exit_price, as_utc(resolved_at).to_pydatetime(), note, note, alert_id))
            resolved += 1
    conn.commit()
    print(f"Scored {resolved} of {len(rows)} open alerts.")
    return resolved


# ── Report ───────────────────────────────────────────────────────────────────
def summarize(rows):
    """rows: (signal, name, direction, entry, stop, status, exit_price)"""
    out = {"sent": len(rows), "WIN": 0, "LOSS": 0, "EXPIRED": 0, "OPEN": 0, "r": []}
    for signal, name, direction, entry, stop, status, exit_price in rows:
        out[status] = out.get(status, 0) + 1
        if status in ("WIN", "LOSS", "EXPIRED") and exit_price is not None and stop is not None:
            out["r"].append(r_multiple(direction, entry, stop, exit_price))
    decided = out["WIN"] + out["LOSS"]
    out["win_rate"] = (out["WIN"] / decided) if decided else None
    out["avg_r"]    = (sum(out["r"]) / len(out["r"])) if out["r"] else None
    return out


def line_for(s):
    if s["sent"] == 0:
        return "No alerts."
    parts = [f"**{s['sent']}** sent · ✅ {s['WIN']} · ❌ {s['LOSS']} · ⏳ {s['EXPIRED']}"]
    if s["OPEN"]:
        parts[0] += f" · 🔄 {s['OPEN']} live"
    decided = s["WIN"] + s["LOSS"]
    if decided >= MIN_SAMPLE:
        parts.append(f"Hit rate **{s['win_rate'] * 100:.0f}%**")
    elif decided:
        parts.append(f"Hit rate {s['win_rate'] * 100:.0f}% (only {decided} decided — too few to trust)")
    if s["avg_r"] is not None:
        parts.append(f"Avg result **{s['avg_r']:+.2f}R**")
    return "\n".join(parts)


def fetch_rows(cursor, days):
    since = datetime.now(UTC) - timedelta(days=days)
    cursor.execute("""
        SELECT signal, name, direction, entry, stop, status, exit_price
        FROM alert_log WHERE created_at > %s
    """, (since,))
    return cursor.fetchall()


def build_report(rows_7, rows_30):
    now_ist = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
    fields = []

    signals = [s for s in SIGNAL_LABELS if any(r[0] == s for r in rows_30)]
    signals += sorted({r[0] for r in rows_30} - set(signals))
    for sig in signals:
        week  = summarize([r for r in rows_7 if r[0] == sig])
        month = summarize([r for r in rows_30 if r[0] == sig])
        fields.append({
            "name":   SIGNAL_LABELS.get(sig, sig),
            "value":  f"__Last 7 days__\n{line_for(week)}\n__Last 30 days__\n{line_for(month)}",
            "inline": False,
        })

    # Which Fib instruments carry the signal (30 days, decided alerts only).
    fib_rows = [r for r in rows_30 if r[0].startswith("fib_")]
    by_name = {}
    for r in fib_rows:
        by_name.setdefault(r[1], []).append(r)
    inst_lines = []
    for name, rows in sorted(by_name.items(), key=lambda kv: -len(kv[1])):
        s = summarize(rows)
        decided = s["WIN"] + s["LOSS"]
        rate = f"{s['win_rate'] * 100:.0f}%" if decided else "—"
        avg  = f"{s['avg_r']:+.2f}R" if s["avg_r"] is not None else "—"
        inst_lines.append(f"**{name}**: {s['sent']} sent · {s['WIN']}W/{s['LOSS']}L · {rate} · {avg}")
    if inst_lines:
        fields.append({"name": "📊 Fib Sniper by instrument (30 days)",
                       "value": "\n".join(inst_lines[:10]), "inline": False})

    fields.append({
        "name":  "📖 How to read this",
        "value": ("✅ target hit first · ❌ stop hit first · ⏳ expired untouched.\n"
                  "Hit rate = ✅ ÷ (✅ + ❌). Fib targets are 1:2, so above ~34% is profitable "
                  "before costs. R = result ÷ risk to the stop."),
        "inline": False,
    })

    if not rows_30:
        description = "No Fib or Trap alerts were sent in the last 30 days, so there's nothing to score yet."
        fields = fields[-1:]
    else:
        description = "How the alerts actually played out against real prices."

    return {
        "title":       "📋 Bade Sahab · Weekly Alert Scorecard",
        "description": description,
        "color":       3447003,
        "fields":      fields,
        "footer":      {"text": f"Bade Sahab · Scorecard · {now_ist}"},
    }


def post(embed):
    if not WEBHOOK:
        print("No webhook configured — report not posted.")
        return False
    try:
        r = requests.post(WEBHOOK, data=json.dumps({"embeds": [embed]}),
                          headers={"Content-Type": "application/json"}, timeout=10)
        if r.status_code in (200, 204):
            print("Scorecard posted.")
            return True
        print(f"Discord error {r.status_code}: {r.text[:300]}")
    except Exception as e:
        print(f"Discord send failed: {e}")
    return False


def cleanup(conn, cursor):
    cursor.execute("DELETE FROM alert_log WHERE status <> 'OPEN' AND created_at < %s",
                   (datetime.now(UTC) - timedelta(days=KEEP_DAYS),))
    conn.commit()


def main():
    no_post = "--no-post" in sys.argv
    conn   = psycopg2.connect(DB_URL)
    cursor = conn.cursor()
    alert_store.ensure_alert_log(cursor)
    conn.commit()

    resolve_open_alerts(conn, cursor)
    cleanup(conn, cursor)

    embed = build_report(fetch_rows(cursor, 7), fetch_rows(cursor, 30))
    cursor.close()
    conn.close()

    if no_post:
        print(json.dumps(embed, indent=2, ensure_ascii=False))
        return
    if not post(embed):
        # Fail the workflow run so a broken report is visible in Actions.
        sys.exit(1)


if __name__ == "__main__":
    main()
