import os
import requests
import yfinance as yf
import psycopg2
import pandas as pd
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()
DISCORD_WEBHOOK = os.getenv("DISCORD_WEBHOOK_INTRADAY")
DB_URL          = os.getenv("DATABASE_URL")

# "market": "INDIA" items only get checked during NSE/BSE trading hours.
# "market": "GLOBAL" items are checked on every single run, 24/7.
# "hours_per_day" sizes the swing lookback window correctly — an Indian index
# only accumulates ~6.25 trading hours/day, crypto trades a full 24, and gold
# futures trade close to 23 (with a short daily break).
WATCHLIST = [
    {"ticker": "^NSEI",    "name": "Nifty 50",  "currency": "₹", "market": "INDIA",  "hours_per_day": 6.25},
    {"ticker": "^NSEBANK", "name": "Bank Nifty", "currency": "₹", "market": "INDIA",  "hours_per_day": 6.25},
    {"ticker": "^BSESN",   "name": "Sensex",     "currency": "₹", "market": "INDIA",  "hours_per_day": 6.25},
    {"ticker": "GC=F",     "name": "Gold",       "currency": "$", "market": "GLOBAL", "hours_per_day": 23},
    {"ticker": "BTC-USD",  "name": "Bitcoin",    "currency": "$", "market": "GLOBAL", "hours_per_day": 24},
    {"ticker": "ETH-USD",  "name": "Ethereum",   "currency": "$", "market": "GLOBAL", "hours_per_day": 24},
]

TIMEFRAMES    = ["5m", "15m"]
EMA_PERIOD    = 200
COOLDOWN_MINS = 60

# A candle counts as "stale" when the newest CLOSED bar ended longer ago than
# this many intervals (with a 20-minute floor so a slightly delayed Yahoo feed
# doesn't silence real setups). This is what stops gold re-alerting all
# weekend and Indian indices re-alerting on NSE holidays: on those days the
# feed keeps returning Friday's / the last session's candles.
STALE_INTERVALS     = 2
STALE_FLOOR_MINUTES = 20

def is_india_market_hours():
    ist = ZoneInfo("Asia/Kolkata")
    now = datetime.now(ist)
    if now.weekday() >= 5:
        return False
    market_open  = now.replace(hour=9,  minute=15, second=0, microsecond=0)
    market_close = now.replace(hour=15, minute=30, second=0, microsecond=0)
    return market_open <= now <= market_close

def interval_minutes(interval):
    return int(interval.rstrip("m"))

def get_candles_per_day(interval, hours_per_day):
    minutes = interval_minutes(interval)
    return max(1, int((hours_per_day * 60) / minutes))

def drop_forming_candle(df, interval, now_utc=None):
    """
    yfinance returns the CURRENT, still-forming bar as the last row. Its
    high/low/close keep changing until the bar closes, so a setup seen on it
    can vanish a minute later. Drop it whenever its close time is in the future.
    """
    if df.empty:
        return df
    now_utc   = now_utc or pd.Timestamp.now(tz="UTC")
    bar_end   = df.index[-1] + pd.Timedelta(minutes=interval_minutes(interval))
    if bar_end > now_utc:
        return df.iloc[:-1]
    return df

def is_stale(df, interval, now_utc=None):
    """True when the newest closed candle is too old to trade from."""
    if df.empty:
        return True
    now_utc   = now_utc or pd.Timestamp.now(tz="UTC")
    minutes   = interval_minutes(interval)
    bar_end   = df.index[-1] + pd.Timedelta(minutes=minutes)
    max_age   = pd.Timedelta(minutes=max(minutes * STALE_INTERVALS, STALE_FLOOR_MINUTES))
    return (now_utc - bar_end) > max_age

def was_recently_alerted(cursor, cooldown_key, direction):
    cutoff = datetime.now() - timedelta(minutes=COOLDOWN_MINS)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS fib_alerts (
            id SERIAL PRIMARY KEY,
            ticker TEXT,
            direction TEXT,
            timestamp TIMESTAMP DEFAULT NOW()
        )
    """)
    cursor.execute(
        "SELECT 1 FROM fib_alerts WHERE ticker = %s AND direction = %s AND timestamp > %s",
        (cooldown_key, direction, cutoff)
    )
    return cursor.fetchone() is not None

def log_alert(conn, cursor, cooldown_key, direction):
    cursor.execute(
        "INSERT INTO fib_alerts (ticker, direction) VALUES (%s, %s)",
        (cooldown_key, direction)
    )
    cursor.execute("""
        DELETE FROM fib_alerts WHERE id IN (
            SELECT id FROM fib_alerts WHERE ticker = %s
            ORDER BY timestamp DESC OFFSET 50
        )
    """, (cooldown_key,))
    conn.commit()

def detect_smc_metrics(df, direction, swing_high, swing_low):
    """
    Computes real-time SMC indicators based on the last few candles.
    """
    if len(df) < 5:
        return "None Detected", "None Detected", "None Detected"

    fvg_status = "No Active FVG Imbalance"
    c0 = df.iloc[-3]
    c1 = df.iloc[-2]
    c2 = df.iloc[-1]

    if direction == "BULLISH" and float(c2["Low"]) > float(c0["High"]):
        fvg_status = f"🟢 Bullish FVG Open ({float(c0['High']):,.2f} - {float(c2['Low']):,.2f})"
    elif direction == "BEARISH" and float(c2["High"]) < float(c0["Low"]):
        fvg_status = f"🔴 Bearish FVG Open ({float(c2['High']):,.2f} - {float(c0['Low']):,.2f})"

    sweep_status = "No Clean Sweep Detected"
    recent_candles = df.tail(5)

    if direction == "BULLISH":
        for _, candle in recent_candles.iterrows():
            if float(candle["Low"]) < swing_low and float(candle["Close"]) > swing_low:
                sweep_status = f"✅ Liquidity Swept below swing low ({swing_low:,.2f})"
                break
    elif direction == "BEARISH":
        for _, candle in recent_candles.iterrows():
            if float(candle["High"]) > swing_high and float(candle["Close"]) < swing_high:
                sweep_status = f"✅ Liquidity Swept above swing high ({swing_high:,.2f})"
                break

    bos_status = "Structure Intact"
    micro_df = df.tail(15)

    if direction == "BULLISH":
        recent_minor_high = micro_df.iloc[:-2]["High"].max()
        if float(c2["Close"]) > recent_minor_high:
            bos_status = f"🔥 BOS Confirmed! Body closed above high ({recent_minor_high:,.2f})"
    elif direction == "BEARISH":
        recent_minor_low = micro_df.iloc[:-2]["Low"].min()
        if float(c2["Close"]) < recent_minor_low:
            bos_status = f"🔥 BOS Confirmed! Body closed below low ({recent_minor_low:,.2f})"

    return fvg_status, sweep_status, bos_status

def calculate_setup(ticker, interval, hours_per_day):
    try:
        df = yf.Ticker(ticker).history(period="15d", interval=interval)
        if df.empty:
            return None

        # Work on CLOSED candles only, and refuse to alert on old data.
        df = drop_forming_candle(df, interval)
        if is_stale(df, interval):
            print(f"{ticker} ({interval}): latest closed candle is stale "
                  f"({df.index[-1] if not df.empty else 'no data'}) — skipped.")
            return None
        if len(df) < EMA_PERIOD:
            return None

        df["EMA_200"] = df["Close"].ewm(span=EMA_PERIOD, adjust=False).mean()

        candles_per_day = get_candles_per_day(interval, hours_per_day)
        recent_df   = df.tail(candles_per_day * 3)
        swing_high  = float(recent_df["High"].max())
        swing_low   = float(recent_df["Low"].min())
        diff        = swing_high - swing_low

        if diff == 0:
            return None

        current     = df.iloc[-1]
        close       = float(current["Close"])
        low         = float(current["Low"])
        high        = float(current["High"])
        ema_200     = float(current["EMA_200"])

        setup = None

        if close > ema_200:
            fib_618  = swing_high - (diff * 0.618)
            fib_680  = swing_high - (diff * 0.680)
            fib_786  = swing_high - (diff * 0.786)
            if fib_680 <= low <= fib_618:
                fvg, sweep, bos = detect_smc_metrics(df, "BULLISH", swing_high, swing_low)
                setup = {
                    "direction":   "BULLISH",
                    "action":      "Buy the Dip",
                    "color":       5763719,
                    "zone_low":    fib_680,
                    "zone_high":   fib_618,
                    "sl":          fib_786,
                    "spot":        close,
                    "ema":         ema_200,
                    "swing_high":  swing_high,
                    "swing_low":   swing_low,
                    "fvg":         fvg,
                    "sweep":       sweep,
                    "bos":         bos
                }

        elif close < ema_200:
            fib_618  = swing_low + (diff * 0.618)
            fib_680  = swing_low + (diff * 0.680)
            fib_786  = swing_low + (diff * 0.786)
            if fib_618 <= high <= fib_680:
                fvg, sweep, bos = detect_smc_metrics(df, "BEARISH", swing_high, swing_low)
                setup = {
                    "direction":   "BEARISH",
                    "action":      "Sell the Rally",
                    "color":       15548997,
                    "zone_low":    fib_618,
                    "zone_high":   fib_680,
                    "sl":          fib_786,
                    "spot":        close,
                    "ema":         ema_200,
                    "swing_high":  swing_high,
                    "swing_low":   swing_low,
                    "fvg":         fvg,
                    "sweep":       sweep,
                    "bos":         bos
                }

        return setup

    except Exception as e:
        print(f"Fib calc error ({ticker}, {interval}): {e}")
        return None

def send_alert(item, setup, interval):
    c  = item["currency"]
    now_ist = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %I:%M %p IST")

    entry_mid = (setup["zone_low"] + setup["zone_high"]) / 2
    sl_dist   = abs(entry_mid - setup["sl"])
    target    = entry_mid + (sl_dist * 2) if setup["direction"] == "BULLISH" else entry_mid - (sl_dist * 2)

    embed = {
        "title":       f"🎯 Fib Sniper · {item['name']} ({interval})",
        "description": (
            f"**{setup['action']}** · 0.618–0.68 Golden Pocket + 200 EMA confluence\n"
            f"Spot: **{c}{setup['spot']:,.2f}** · 200 EMA: **{c}{setup['ema']:,.2f}**"
        ),
        "color": setup["color"],
        "fields": [
            {"name": "🟡 Entry Zone",       "value": f"{c}{setup['zone_low']:,.2f} – {c}{setup['zone_high']:,.2f}", "inline": True},
            {"name": "🎯 Target (1:2 R:R)", "value": f"{c}{target:,.2f}",   "inline": True},
            {"name": "🛑 Stop Loss",        "value": f"{c}{setup['sl']:,.2f} (78.6% level)", "inline": True},
            {"name": "🛡️ SMC Order Flow",   "value": f"**Liquidity Sweep:** {setup['sweep']}\n**Break of Structure:** {setup['bos']}", "inline": False},
            {"name": "📊 Fair Value Gap",   "value": setup["fvg"], "inline": False},
            {"name": "📐 Swing Range",      "value": f"H: {c}{setup['swing_high']:,.2f}  ·  L: {c}{setup['swing_low']:,.2f}", "inline": False},
            {"name": "📌 Logic",           "value": f"Price pulled into the 61.8–68% value area on the {interval} chart. Cross-referencing SMC validation metrics above before market execution.", "inline": False},
        ],
        "footer": {"text": f"Bade Sahab · Fib Sniper · {now_ist}"}
    }

    try:
        r = requests.post(DISCORD_WEBHOOK, json={"embeds": [embed]}, timeout=10)
        if r.status_code in (200, 204):
            print(f"Fib alert sent: {item['name']} ({interval})")
            return True
        print(f"Discord error {r.status_code}: {r.text[:300]}")
    except Exception as e:
        print(f"Discord send failed: {e}")
    return False

def main():
    india_open = is_india_market_hours()

    # Compute every setup first — no DB connection yet. Most runs find nothing
    # (see your own logs: mostly "No Golden Pocket setup"), so we skip touching
    # Neon entirely on those. Connecting to Neon every 5 minutes around the
    # clock was very likely preventing its compute from ever fully
    # auto-suspending, which is what actually burns CU-hours — not table count.
    hits = []
    for item in WATCHLIST:
        if item["market"] == "INDIA" and not india_open:
            print(f"{item['name']}: Indian market closed — skipped.")
            continue

        for interval in TIMEFRAMES:
            ticker = item["ticker"]
            setup  = calculate_setup(ticker, interval, item["hours_per_day"])
            if setup:
                hits.append((item, interval, setup))
            else:
                print(f"{item['name']} ({interval}): No Golden Pocket setup currently.")

    if not hits:
        print("No setups this run — DB connection skipped.")
        return

    conn   = psycopg2.connect(DB_URL)
    cursor = conn.cursor()

    for item, interval, setup in hits:
        ticker       = item["ticker"]
        cooldown_key = f"{ticker}_{interval}"

        if was_recently_alerted(cursor, cooldown_key, setup["direction"]):
            print(f"{item['name']} ({interval}): {setup['direction']} Golden Pocket active but cooldown in effect.")
            continue
        # Only start the cooldown when Discord actually accepted the alert,
        # otherwise a failed post would silence the setup for an hour.
        if send_alert(item, setup, interval):
            log_alert(conn, cursor, cooldown_key, setup["direction"])

    cursor.close()
    conn.close()

if __name__ == "__main__":
    main()