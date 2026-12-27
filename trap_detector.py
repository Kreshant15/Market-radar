import os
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
DB_URL              = os.getenv("DATABASE_URL")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_TRAP")

IST = ZoneInfo("Asia/Kolkata")

# The instrument the news calls are made on. Thresholds are no longer fixed
# Nifty points: they are multiples of the instrument's own recent 15-minute
# ATR (its normal 15-minute swing), so a 30-point move counts as a lot on a
# quiet day and as noise on a wild one. To trap-check another instrument,
# give it its own entry with its own fallback.
INSTRUMENT = {
    "ticker":   "^NSEI",
    "name":     "Nifty",
    "vix":      "^INDIAVIX",
    # Used only when the ATR can't be fetched: 0.12% of spot ≈ the old
    # 30-point threshold at Nifty ~25,000.
    "fallback_unit_pct": 0.0012,
    # Never let a dead-quiet session make 8-point wiggles look like traps.
    "min_unit_pct":      0.0008,
}

ATR_PERIOD = 14
# Severity in ATR units (≈ the old 30 / 75 / 150 points at a ~30-point ATR).
SEVERITY_LEVELS = [
    (5.0, "🚨 CRITICAL", True),   # ping @here
    (2.5, "⚠️ HIGH",     True),   # ping @here
    (1.0, "📋 MODERATE", False),  # no ping, just alert
]
# VIX has to move the way a real trap would push it: up for a bull trap
# (fear rising as longs get caught), down for a bear trap (fear draining in a
# squeeze). The bar is 1.5% of VIX, with a 0.15 floor (≈ the old 0.2 at VIX 13).
# Before, only bull traps needed VIX and bear traps needed nothing.
VIX_CONFIRM_PCT   = 0.015
VIX_CONFIRM_FLOOR = 0.15
# A HIGH or CRITICAL reversal alerts even without VIX confirmation: a move
# that size is a trap whatever VIX is doing (and VIX is sometimes missing).
VIX_OPTIONAL_FROM = 2.5

# Don't send the same trap type twice inside this window.
COOLDOWN_MINS = 60

# Scorecard: a trap call "wins" if price runs another 1 unit in the trap's
# direction before snapping back 1 unit. It stays live for the rest of the
# session (at least an hour of trading).
SCORE_MIN_BARS = 12


# ── Market data ──────────────────────────────────────────────────────────────
def get_live_metrics():
    try:
        n = yf.Ticker(INSTRUMENT["ticker"]).history(period="1d")
        v = yf.Ticker(INSTRUMENT["vix"]).history(period="1d")
        return (
            float(round(n['Close'].iloc[-1].item(), 2)) if not n.empty else 0.0,
            float(round(v['Close'].iloc[-1].item(), 2)) if not v.empty else 0.0
        )
    except Exception:
        return 0.0, 0.0


def compute_atr(df, period=ATR_PERIOD):
    """Average True Range over the last `period` closed bars."""
    if df is None or len(df) < period + 1:
        return None
    high, low, close = df["High"], df["Low"], df["Close"]
    prev_close = close.shift(1)
    tr = pd.concat([(high - low), (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    atr = float(tr.iloc[-period:].mean())
    return atr if atr > 0 else None


def get_trap_unit(spot):
    """
    One 'unit' of normal movement for the instrument right now: its 15-minute
    ATR from closed candles, floored at min_unit_pct of spot.
    """
    floor = spot * INSTRUMENT["min_unit_pct"]
    try:
        df = yf.Ticker(INSTRUMENT["ticker"]).history(period="5d", interval="15m")
        if not df.empty and df.index[-1] + pd.Timedelta(minutes=15) > pd.Timestamp.now(tz="UTC"):
            df = df.iloc[:-1]   # drop the bar that is still forming
        atr = compute_atr(df)
        if atr:
            return max(atr, floor), "15m ATR"
    except Exception as e:
        print(f"ATR fetch failed: {e}")
    return max(spot * INSTRUMENT["fallback_unit_pct"], floor), "fallback"


# ── DB ───────────────────────────────────────────────────────────────────────
def fetch_untested_events():
    conn    = psycopg2.connect(DB_URL)
    cursor  = conn.cursor()
    # main.py flags the news calls that actually reached Discord. Only those
    # get trap-checked: a "trap" on a call nobody saw is just noise.
    cursor.execute("ALTER TABLE events ADD COLUMN IF NOT EXISTS alert_sent BOOLEAN DEFAULT FALSE")
    conn.commit()
    cursor.execute('''
        SELECT id, event, headline, nifty_direction, nifty_spot, vix_level, confidence
        FROM events
        WHERE timestamp <= NOW() - INTERVAL '30 minutes'
        AND   timestamp >= NOW() - INTERVAL '90 minutes'
        AND   (trap_checked IS NULL OR trap_checked = FALSE)
        AND   alert_sent = TRUE
        AND   nifty_spot IS NOT NULL
        AND   event_type != 'IGNORE'
        AND   nifty_direction IN ('BULLISH', 'BEARISH')
    ''')
    return conn, cursor, cursor.fetchall()


def mark_checked(conn, cursor, event_ids):
    if event_ids:
        cursor.execute('UPDATE events SET trap_checked = TRUE WHERE id = ANY(%s)', (list(event_ids),))
        conn.commit()


# ── Logic ────────────────────────────────────────────────────────────────────
def get_trap_severity(move_pts, unit):
    """Score the trap severity by how big the reversal was, in ATR units."""
    units = abs(move_pts) / unit if unit else 0
    for level, label, ping in SEVERITY_LEVELS:
        if units >= level:
            return label, ping, units
    return None, False, units


def evaluate_event(event_data, current_spot, current_vix, unit):
    """Returns a trap dict, or None when this call wasn't trapped."""
    event_id, event_name, headline, direction, entry_spot, entry_vix, confidence = event_data
    direction  = (direction or "").upper()
    entry_spot = float(entry_spot)
    vix_known  = bool(entry_vix) and current_vix > 0
    entry_vix  = float(entry_vix) if entry_vix else current_vix
    confidence = int(confidence or 50)

    move       = current_spot - entry_spot
    vix_change = current_vix - entry_vix
    vix_bar    = max(VIX_CONFIRM_FLOOR, entry_vix * VIX_CONFIRM_PCT)

    if direction == "BULLISH" and move < 0:
        trap_type, vix_ok = "BULL TRAP", vix_known and vix_change >= vix_bar
    elif direction == "BEARISH" and move > 0:
        trap_type, vix_ok = "BEAR TRAP", vix_known and vix_change <= -vix_bar
    else:
        return None

    severity, should_ping, units = get_trap_severity(move, unit)
    if severity is None:
        return None
    if not vix_ok and units < VIX_OPTIONAL_FROM:
        return None

    return {
        "id": event_id, "event": event_name or "Unknown", "headline": headline or "",
        "direction": direction, "entry": entry_spot, "move": move, "units": units,
        "vix_change": vix_change, "vix_ok": vix_ok, "vix_known": vix_known,
        "confidence": confidence, "trap_type": trap_type,
        "severity": severity, "ping": should_ping,
    }


def build_embed(trap_type, traps, current_spot, unit, unit_src):
    """One alert per trap type, even when several news calls got caught together."""
    lead     = max(traps, key=lambda t: t["units"])
    now_ist  = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
    arrow    = "▼" if lead["move"] < 0 else "▲"
    move_str = f"{arrow} {abs(lead['move']):.1f} pts ({lead['units']:.1f}× normal 15m swing)"

    if trap_type == "BULL TRAP":
        detail = "Market reversed DOWN against a bullish catalyst. Smart money is distributing."
        action = ("If holding Bull Call Spread or Long Calls — **consider exiting** if SL not already hit.\n"
                  "Do NOT add to bullish positions. Wait for VIX to stabilize before re-entry.")
    else:
        detail = "Market reversed UP against a bearish catalyst. Smart money is absorbing supply."
        action = ("If holding Bear Put Spread — **consider exiting** if SL not already hit.\n"
                  "Short squeeze in progress. Do NOT add to bearish positions.")

    conf = lead["confidence"]
    if conf >= 75:
        conf_note = f"⚠️ High conviction call ({conf}%) got trapped — significant signal reversal."
    elif conf >= 55:
        conf_note = f"Moderate conviction ({conf}%) call trapped."
    else:
        conf_note = f"Low conviction ({conf}%) call — trap was somewhat expected."

    if not lead["vix_known"]:
        vix_line = "VIX Δ: **n/a** (move big enough on its own)"
    elif lead["vix_ok"]:
        vix_line = f"VIX Δ: **{lead['vix_change']:+.2f}** · ✅ confirms"
    else:
        vix_line = f"VIX Δ: **{lead['vix_change']:+.2f}** · ➖ not confirming (move big enough on its own)"

    headline = lead["headline"]
    catalyst = headline[:150] + "…" if len(headline) > 150 else headline
    description = f"**Event:** {lead['event']}\n**Catalyst:** {catalyst}"
    others = [t for t in traps if t is not lead]
    if others:
        names = "; ".join(t["event"] for t in others[:3])
        more  = f" (+{len(others) - 3} more)" if len(others) > 3 else ""
        description += f"\n**Also caught:** {names}{more}"

    embed = {
        "title":       f"🚨 {lead['severity']} · {trap_type} DETECTED",
        "description": description,
        "color":       16711680,
        "fields": [
            {
                "name":  "📊 Signal vs Reality",
                "value": (
                    f"Predicted: **{lead['direction']}**\n"
                    f"Actual Move: **{move_str}** (vs. entry ₹{lead['entry']:,.0f} → now ₹{current_spot:,.0f})\n"
                    f"{vix_line}"
                ),
                "inline": False
            },
            {"name": "🧠 What Happened",   "value": detail,    "inline": False},
            {"name": "⚡ Suggested Action", "value": action,    "inline": False},
            {"name": "📌 Conviction Note",  "value": conf_note, "inline": False},
        ],
        "footer": {"text": f"Bade Sahab · Trap Detector · 1 unit = {unit:,.1f} pts ({unit_src}) · {now_ist}"}
    }
    return embed, lead


def send_embed(embed, ping):
    payload = {"embeds": [embed]}
    if ping:
        payload["content"] = "@here"
    try:
        r = requests.post(DISCORD_WEBHOOK_URL, data=json.dumps(payload),
                          headers={"Content-Type": "application/json"}, timeout=10)
        if r.status_code in (200, 204):
            return True
        print(f"Discord error {r.status_code}: {r.text[:300]}")
    except Exception as e:
        print(f"Discord send failed: {e}")
    return False


def expected_direction(trap_type):
    return "BEARISH" if trap_type == "BULL TRAP" else "BULLISH"


def recently_sent(cursor, trap_type):
    return bool(alert_store.recent_alerts(
        cursor, "trap", INSTRUMENT["ticker"], expected_direction(trap_type), COOLDOWN_MINS))


def bars_left_in_session(now_utc=None):
    now = (now_utc or datetime.now(alert_store.UTC)).astimezone(IST)
    close = now.replace(hour=15, minute=30, second=0, microsecond=0)
    minutes = max(0, (close - now).total_seconds() / 60)
    return max(SCORE_MIN_BARS, int(minutes // 5))


def record_trap(conn, cursor, trap_type, lead, current_spot, unit):
    expected = expected_direction(trap_type)
    sign     = -1 if expected == "BEARISH" else 1
    now      = datetime.now(alert_store.UTC)
    try:
        alert_store.record_alert(
            conn, cursor,
            source="trap", signal="trap_bull" if trap_type == "BULL TRAP" else "trap_bear",
            group_key=INSTRUMENT["ticker"], ticker=INSTRUMENT["ticker"], name=INSTRUMENT["name"],
            direction=expected, entry=current_spot,
            target=current_spot + sign * unit, stop=current_spot - sign * unit,
            signal_time=now, max_bars=bars_left_in_session(now),
            expires_at=now + timedelta(days=4),
            note=f"{lead['severity']} · {lead['event'][:80]}",
        )
    except Exception as e:
        conn.rollback()
        print(f"Could not record trap for scorecard: {e}")


def main():
    if datetime.now(IST).weekday() >= 5:
        print("Weekend — trap detector skipped.")
        return

    conn, cursor, events = fetch_untested_events()

    if not events:
        print("No events to check.")
        cursor.close()
        conn.close()
        return

    print(f"{len(events)} events to trap-check.")
    current_spot, current_vix = get_live_metrics()

    if current_spot == 0.0:
        print("Market data unavailable — aborting.")
        cursor.close()
        conn.close()
        return

    unit, unit_src = get_trap_unit(current_spot)
    print(f"Trap unit: {unit:.1f} pts ({unit_src})")

    grouped = {}
    for event in events:
        trap = evaluate_event(event, current_spot, current_vix, unit)
        if trap:
            grouped.setdefault(trap["trap_type"], []).append(trap)

    alert_store.ensure_alert_log(cursor)
    conn.commit()

    retry_ids = set()
    for trap_type, traps in grouped.items():
        if recently_sent(cursor, trap_type):
            print(f"{trap_type}: already alerted in the last {COOLDOWN_MINS} min — skipped {len(traps)} call(s).")
            continue
        embed, lead = build_embed(trap_type, traps, current_spot, unit, unit_src)
        if send_embed(embed, lead["ping"]):
            print(f"Trap alert sent: {trap_type} | {len(traps)} call(s) | {lead['severity']}")
            record_trap(conn, cursor, trap_type, lead, current_spot, unit)
        else:
            # Discord didn't take it: leave these unchecked so the next run
            # (still inside the 30–90 min window) tries again.
            retry_ids.update(t["id"] for t in traps)

    mark_checked(conn, cursor, [e[0] for e in events if e[0] not in retry_ids])

    cursor.close()
    conn.close()
    print("Trap check complete.")


if __name__ == "__main__":
    main()
