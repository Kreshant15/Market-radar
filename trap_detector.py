import os
import psycopg2
import requests
import yfinance as yf
from datetime import datetime
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()
DB_URL            = os.getenv("DATABASE_URL")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_TRAP")

def get_live_metrics():
    try:
        nifty = yf.Ticker("^NSEI")
        vix   = yf.Ticker("^INDIAVIX")
        n = nifty.history(period="1d")
        v = vix.history(period="1d")
        return (
            float(round(n['Close'].iloc[-1].item(), 2)) if not n.empty else 0.0,
            float(round(v['Close'].iloc[-1].item(), 2)) if not v.empty else 0.0
        )
    except Exception:
        return 0.0, 0.0

def fetch_untested_events():
    conn    = psycopg2.connect(DB_URL)
    cursor  = conn.cursor()
    cursor.execute('''
        SELECT id, event, headline, nifty_direction, nifty_spot, vix_level, confidence
        FROM events
        WHERE timestamp <= NOW() - INTERVAL '30 minutes'
        AND   timestamp >= NOW() - INTERVAL '90 minutes'
        AND   (trap_checked IS NULL OR trap_checked = FALSE)
        AND   nifty_spot IS NOT NULL
        AND   event_type != 'IGNORE'
        AND   nifty_direction IN ('BULLISH', 'BEARISH')
    ''')
    return conn, cursor, cursor.fetchall()

def get_trap_severity(move_pts):
    """Score the trap severity based on how big the reversal was."""
    abs_move = abs(move_pts)
    if abs_move >= 150:
        return "🚨 CRITICAL", True   # ping @here
    elif abs_move >= 75:
        return "⚠️ HIGH", True       # ping @here
    elif abs_move >= 30:
        return "📋 MODERATE", False  # no ping, just alert
    return None, False               # below threshold, ignore

def analyze_and_alert_trap(conn, cursor, event_data, current_nifty, current_vix):
    event_id, event_name, headline, direction, entry_nifty, entry_vix, confidence = event_data
    direction    = (direction or "").upper()
    entry_nifty  = float(entry_nifty)
    entry_vix    = float(entry_vix) if entry_vix else current_vix
    confidence   = int(confidence or 50)

    nifty_change = current_nifty - entry_nifty
    vix_change   = current_vix - entry_vix

    is_trap     = False
    trap_type   = ""
    trap_detail = ""
    action      = ""

    if direction == "BULLISH" and nifty_change < -30 and vix_change > 0.2:
        is_trap     = True
        trap_type   = "BULL TRAP"
        trap_detail = "Market reversed DOWN against a bullish catalyst. Smart money is distributing."
        action      = (
            "If holding Bull Call Spread or Long Calls — **consider exiting** if SL not already hit.\n"
            "Do NOT add to bullish positions. Wait for VIX to stabilize before re-entry."
        )

    elif direction == "BEARISH" and nifty_change > 30:
        is_trap     = True
        trap_type   = "BEAR TRAP"
        trap_detail = "Market reversed UP against a bearish catalyst. Smart money is absorbing supply."
        action      = (
            "If holding Bear Put Spread — **consider exiting** if SL not already hit.\n"
            "Short squeeze in progress. Do NOT add to bearish positions."
        )

    if is_trap:
        severity, should_ping = get_trap_severity(nifty_change)

        if severity is None:
            # Move too small, mark as checked and skip
            cursor.execute('UPDATE events SET trap_checked = TRUE WHERE id = %s', (event_id,))
            conn.commit()
            return

        now_ist    = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %I:%M %p IST")
        move_arrow = "▼" if nifty_change < 0 else "▲"
        move_str   = f"{move_arrow} {abs(nifty_change):.1f} pts"

        # Confidence context — was this a high conviction call that got trapped?
        if confidence >= 75:
            conf_note = f"⚠️ High conviction call ({confidence}%) got trapped — significant signal reversal."
        elif confidence >= 55:
            conf_note = f"Moderate conviction ({confidence}%) call trapped."
        else:
            conf_note = f"Low conviction ({confidence}%) call — trap was somewhat expected."

        embed = {
            "title":       f"🚨 {severity} · {trap_type} DETECTED",
            "description": (
                f"**Event:** {event_name}\n"
                f"**Catalyst:** {headline[:150] + '…' if len(headline) > 150 else headline}"
            ),
            "color": 16711680,  # Red
            "fields": [
                {
                    "name":  "📊 Signal vs Reality",
                    "value": (
                        f"Predicted: **{direction}**\n"
                        # Added entry-spot context so "104 pts" has a clear reference
                        # point instead of leaving the reader to guess "from where?"
                        f"Actual Move: **{move_str}** (vs. entry ₹{entry_nifty:,.0f} → now ₹{current_nifty:,.0f})\n"
                        f"VIX Δ: **{vix_change:+.2f}**"
                    ),
                    "inline": True
                },
                {
                    "name":  "🧠 What Happened",
                    "value": trap_detail,
                    "inline": False
                },
                {
                    "name":  "⚡ Suggested Action",
                    "value": action,
                    "inline": False
                },
                {
                    "name":  "📌 Conviction Note",
                    "value": conf_note,
                    "inline": False
                },
            ],
            "footer": {"text": f"Bade Sahab · Trap Detector · {now_ist}"}
        }

        try:
            payload = {"embeds": [embed]}
            if should_ping:
                payload["content"] = "@here"
            requests.post(
                DISCORD_WEBHOOK_URL,
                data=__import__('json').dumps(payload),
                headers={"Content-Type": "application/json"},
                timeout=10
            )
            print(f"Trap alert sent: {trap_type} | {event_name} | Move: {move_str} | Severity: {severity}")
        except Exception as e:
            print(f"Discord send failed: {e}")

    cursor.execute('UPDATE events SET trap_checked = TRUE WHERE id = %s', (event_id,))
    conn.commit()

def main():
    ist = ZoneInfo("Asia/Kolkata")
    if datetime.now(ist).weekday() >= 5:
        print("Weekend — trap detector skipped.")
        return

    conn, cursor, events = fetch_untested_events()

    if not events:
        print("No events to check.")
        cursor.close()
        conn.close()
        return

    print(f"{len(events)} events to trap-check.")
    current_nifty, current_vix = get_live_metrics()

    if current_nifty == 0.0:
        print("Market data unavailable — aborting.")
        cursor.close()
        conn.close()
        return

    for event in events:
        analyze_and_alert_trap(conn, cursor, event, current_nifty, current_vix)

    cursor.close()
    conn.close()
    print("Trap check complete.")

if __name__ == "__main__":
    main()