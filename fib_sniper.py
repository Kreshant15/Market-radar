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

WATCHLIST = [
    {"ticker": "^NSEI",    "name": "Nifty 50",         "currency": "₹"},
    {"ticker": "^NSEBANK", "name": "Bank Nifty",        "currency": "₹"},
    {"ticker": "BTC-USD",  "name": "Bitcoin",           "currency": "$"},
]

EMA_PERIOD    = 200
COOLDOWN_MINS = 60

def was_recently_alerted(cursor, ticker, direction):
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
        (ticker, direction, cutoff)
    )
    return cursor.fetchone() is not None

def log_alert(conn, cursor, ticker, direction):
    cursor.execute(
        "INSERT INTO fib_alerts (ticker, direction) VALUES (%s, %s)",
        (ticker, direction)
    )
    cursor.execute("""
        DELETE FROM fib_alerts WHERE id IN (
            SELECT id FROM fib_alerts WHERE ticker = %s
            ORDER BY timestamp DESC OFFSET 50
        )
    """, (ticker,))
    conn.commit()

def detect_smc_metrics(df, direction, swing_high, swing_low):
    """
    Computes real-time SMC indicators based on the last few candles.
    """
    if len(df) < 5:
        return "None Detected", "None Detected", "None Detected"

    # 1. FAIR VALUE GAP (FVG) DETECTION (3-candle imbalance pattern)
    # Bullish FVG: Low of candle[i] > High of candle[i-2]
    # Bearish FVG: High of candle[i] < Low of candle[i-2]
    fvg_status = "No Active FVG Imbalance"
    c0 = df.iloc[-3] # Candle 1
    c1 = df.iloc[-2] # Candle 2 (The gap/aggressive candle)
    c2 = df.iloc[-1] # Candle 3
    
    if direction == "BULLISH" and float(c2["Low"]) > float(c0["High"]):
        fvg_status = f"🟢 Bullish FVG Open ({float(c0['High']):,.2f} - {float(c2['Low']):,.2f})"
    elif direction == "BEARISH" and float(c2["High"]) < float(c0["Low"]):
        fvg_status = f"🔴 Bearish FVG Open ({float(c2['High']):,.2f} - {float(c0['Low']):,.2f})"

    # 2. LIQUIDITY SWEEP DETECTION (Wick pierces major swing level but candle closes back inside)
    sweep_status = "No Clean Sweep Detected"
    recent_candles = df.tail(5)
    
    if direction == "BULLISH":
        # Did any recent candle wick below the major swing low but close above it?
        for _, candle in recent_candles.iterrows():
            if float(candle["Low"]) < swing_low and float(candle["Close"]) > swing_low:
                sweep_status = f"✅ Liquidity Swept below swing low ({swing_low:,.2f})"
                break
    elif direction == "BEARISH":
        # Did any recent candle wick above the major swing high but close below it?
        for _, candle in recent_candles.iterrows():
            if float(candle["High"]) > swing_high and float(candle["Close"]) < swing_high:
                sweep_status = f"✅ Liquidity Swept above swing high ({swing_high:,.2f})"
                break

    # 3. BREAK OF STRUCTURE (BOS) DETECTION (Body closure breaking recent intermediate micro high/low)
    bos_status = "Structure Intact"
    micro_df = df.tail(15) # look at recent micro structure
    
    if direction == "BULLISH":
        recent_minor_high = micro_df.iloc[:-2]["High"].max()
        if float(c2["Close"]) > recent_minor_high:
            bos_status = f"🔥 BOS Confirmed! Body closed above high ({recent_minor_high:,.2f})"
    elif direction == "BEARISH":
        recent_minor_low = micro_df.iloc[:-2]["Low"].min()
        if float(c2["Close"]) < recent_minor_low:
            bos_status = f"🔥 BOS Confirmed! Body closed below low ({recent_minor_low:,.2f})"

    return fvg_status, sweep_status, bos_status

def calculate_setup(ticker):
    try:
        df = yf.Ticker(ticker).history(period="15d", interval="15m")
        if df.empty or len(df) < EMA_PERIOD:
            return None

        df["EMA_200"] = df["Close"].ewm(span=EMA_PERIOD, adjust=False).mean()

        candles_per_day = 26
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
        print(f"Fib calc error ({ticker}): {e}")
        return None

def send_alert(item, setup):
    c  = item["currency"]
    now_ist = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %I:%M %p IST")

    entry_mid = (setup["zone_low"] + setup["zone_high"]) / 2
    sl_dist   = abs(entry_mid - setup["sl"])
    target    = entry_mid + (sl_dist * 2) if setup["direction"] == "BULLISH" else entry_mid - (sl_dist * 2)

    embed = {
        "title":       f"🎯 Fib Sniper · {item['name']}",
        "description": (
            f"**{setup['action']}** · 0.618–0.68 Golden Pocket + 200 EMA confluence\n"
            f"Spot: **{c}{setup['spot']:,.2f}** · 200 EMA: **{c}{setup['ema']:,.2f}**"
        ),
        "color": setup["color"],
        "fields": [
            {"name": "🟡 Entry Zone",       "value": f"{c}{setup['zone_low']:,.2f} – {c}{setup['zone_high']:,.2f}", "inline": True},
            {"name": "🎯 Target (1:2 R:R)", "value": f"{c}{target:,.2f}",   "inline": True},
            {"name": "🛑 Stop Loss",        "value": f"{c}{setup['sl']:,.2f} (78.6% level)", "inline": True},
            
            # 👇 NEW SMC/ICT BLOCK CONTEXT FIELDS
            {"name": "🛡️ SMC Order Flow",   "value": f"**Liquidity Sweep:** {setup['sweep']}\n**Break of Structure:** {setup['bos']}", "inline": False},
            {"name": "📊 Fair Value Gap",   "value": setup["fvg"], "inline": False},
            
            {"name": "📐 Swing Range",      "value": f"H: {c}{setup['swing_high']:,.2f}  ·  L: {c}{setup['swing_low']:,.2f}", "inline": False},
            {"name": "📌 Logic",           "value": "Price pulled into the 61.8–68% value area. Cross-referencing SMC validation metrics above before market execution.", "inline": False},
        ],
        "footer": {"text": f"Bade Sahab · Fib Sniper · {now_ist}"}
    }

    try:
        requests.post(DISCORD_WEBHOOK, json={"embeds": [embed]}, timeout=10)
        print(f"Fib alert sent with SMC parameters: {item['name']}")
    except Exception as e:
        print(f"Discord send failed: {e}")

def main():
    ist = ZoneInfo("Asia/Kolkata")
    if datetime.now(ist).weekday() >= 5:
        print("Weekend — Fib Sniper skipped.")
        return

    conn   = psycopg2.connect(DB_URL)
    cursor = conn.cursor()

    for item in WATCHLIST:
        ticker = item["ticker"]
        setup  = calculate_setup(ticker)

        if setup:
            if was_recently_alerted(cursor, ticker, setup["direction"]):
                print(f"{item['name']}: {setup['direction']} Golden Pocket active but cooldown in effect.")
                continue
            send_alert(item, setup)
            log_alert(conn, cursor, ticker, setup["direction"])
        else:
            print(f"{item['name']}: No Golden Pocket setup currently.")

    cursor.close()
    conn.close()

if __name__ == "__main__":
    main()