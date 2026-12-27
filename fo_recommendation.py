import os
import json
import time
import psycopg2
import requests
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

load_dotenv()
DB_URL            = os.getenv("DATABASE_URL")
WEBHOOK_PREMARKET = os.getenv("DISCORD_WEBHOOK_PREMARKET")
GEMINI_API_KEY    = os.getenv("GEMINI_API_KEY")

# Indices this engine can trade. SENSEX is left out on purpose: the OI engine
# can't fetch a SENSEX option chain (jugaad only covers NSE), so any SENSEX
# trade would have been built on strikes and premiums Gemini made up.
SUPPORTED_INDICES = ["NIFTY", "BANKNIFTY"]

# Exchange lot sizes. NSE revises these every few months, so they can be
# overridden from the environment (e.g. LOT_SIZE_NIFTY=65) without a code change.
# Defaults are NSE's revision effective 30 Dec 2025.
LOT_SIZES = {
    "NIFTY":     int(os.getenv("LOT_SIZE_NIFTY", "65")),
    "BANKNIFTY": int(os.getenv("LOT_SIZE_BANKNIFTY", "30")),
}

# Ignore OI snapshots older than this. Without it, a failed OI run meant this
# engine quietly recommended trades off yesterday's (or Friday's) chain.
MAX_OI_AGE_HOURS = float(os.getenv("FO_MAX_OI_AGE_HOURS", "12"))

# ── STRUCTURED OUTPUT SCHEMA ──────────────────────────────────────────────────
# Gemini now only PICKS the trade (direction, strikes, legs). Every premium,
# net debit/credit and max profit/loss is filled in by code from the real
# option chain, so none of those numbers is an AI estimate any more.
class OptionLeg(BaseModel):
    action:      str = Field(description="BUY or SELL")
    strike:      int = Field(description="Strike price — MUST be one of the strikes in the premium table")
    option_type: str = Field(description="CE or PE")

class FORecommendation(BaseModel):
    index:         str = Field(description="NIFTY or BANKNIFTY")
    bias:          str = Field(description="BULLISH, BEARISH, or NEUTRAL")
    strategy:      str = Field(description="Specific options strategy name e.g. Bear Put Spread, Iron Condor")
    legs:          list[OptionLeg] = Field(description="1 to 4 legs, every strike taken from the premium table")
    target_pts:    str = Field(description="Target in index points — e.g. '+120 pts'")
    stop_loss_pts: str = Field(description="Stop loss in index points — e.g. '-60 pts'")
    confidence:    int = Field(description="AI confidence in this trade 0-100")
    reasoning:     str = Field(description="2-3 sentences — why this trade, what OI/global data supports it")
    key_risk:      str = Field(description="One sentence — what would invalidate this trade")

class FOReport(BaseModel):
    recommendations: list[FORecommendation]

# ── DATA ──────────────────────────────────────────────────────────────────────
def fetch_latest_oi(cursor, symbol):
    """Pull the most recent OI snapshot for a symbol, if it's fresh enough."""
    cursor.execute("""
        SELECT spot, expiry, pcr, max_pain, total_ce_oi, total_pe_oi,
               top_ce_walls, top_pe_walls, ce_buildup, pe_buildup, oi_bias, oi_read,
               strike_premiums, timestamp
        FROM oi_snapshots
        WHERE symbol = %s
        ORDER BY timestamp DESC LIMIT 1
    """, (symbol,))
    row = cursor.fetchone()
    if not row:
        print(f"{symbol}: no OI snapshot in DB.")
        return None

    snap_time = row[13]
    # oi_snapshots.timestamp is a naive TIMESTAMP filled by NOW() on Neon (UTC).
    if snap_time.tzinfo is None:
        snap_time = snap_time.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - snap_time
    if age > timedelta(hours=MAX_OI_AGE_HOURS):
        print(f"{symbol}: latest OI snapshot is {age.total_seconds() / 3600:.1f}h old "
              f"(limit {MAX_OI_AGE_HOURS}h) — skipped.")
        return None

    premiums = row[12] or []
    if not premiums:
        print(f"{symbol}: snapshot has no premium data (needs the updated oi_engine.py) — skipped.")
        return None

    return {
        "symbol":          symbol,
        "spot":            float(row[0]),
        "expiry":          row[1],
        "pcr":             float(row[2]),
        "max_pain":        float(row[3]),
        "total_ce_oi":     row[4],
        "total_pe_oi":     row[5],
        "top_ce_walls":    row[6],
        "top_pe_walls":    row[7],
        "ce_buildup":      row[8],
        "pe_buildup":      row[9],
        "oi_bias":         row[10],
        "oi_read":         row[11],
        "strike_premiums": premiums,
        "snapshot_time":   snap_time,
    }

def fetch_overnight_events(cursor):
    """Pull high-impact events from last 24h for context."""
    cursor.execute("""
        SELECT event, nifty_direction, impact_score, suggested_strategy
        FROM events
        WHERE timestamp >= NOW() - INTERVAL '24 hours'
        AND impact_score >= 50
        ORDER BY impact_score DESC
        LIMIT 5
    """)
    return cursor.fetchall()

# ── PROMPT ────────────────────────────────────────────────────────────────────
def build_prompt(oi_data_list, events):
    """Constructs the Gemini prompt from OI + real premiums + overnight events."""
    today = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%A, %d %B %Y")

    oi_block = ""
    for d in oi_data_list:
        ce_walls = ", ".join([f"{int(s):,} ({int(o):,} OI)" for s, o in d["top_ce_walls"]])
        pe_walls = ", ".join([f"{int(s):,} ({int(o):,} OI)" for s, o in d["top_pe_walls"]])
        premium_rows = "\n".join(
            f"    {int(p['strike'])}: CE {float(p['ce_ltp']):.2f} | PE {float(p['pe_ltp']):.2f}"
            for p in d["strike_premiums"]
        )
        oi_block += f"""
{d['symbol']} (lot size {LOT_SIZES[d['symbol']]}):
  Spot: {d['spot']:,.2f} | Expiry: {d['expiry']} | PCR: {d['pcr']}
  Max Pain: {int(d['max_pain']):,} | OI Bias: {d['oi_bias']}
  CE Walls (Resistance): {ce_walls}
  PE Walls (Support): {pe_walls}
  OI Read: {d['oi_read']}
  Premium table (strike: CE last price | PE last price):
{premium_rows}
"""

    events_block = ""
    if events:
        for ev in events:
            events_block += f"- {ev[0]} → {ev[1]} (Impact: {ev[2]}/100)\n"
    else:
        events_block = "No major overnight events.\n"

    index_list = ", ".join(d["symbol"] for d in oi_data_list)

    return f"""You are an Elite F&O Options Strategist for an Indian trading desk.
Today is {today}.

LIVE OI DATA (from the NSE option chain):
{oi_block}

OVERNIGHT MACRO EVENTS (last 24h, sorted by impact):
{events_block}

Based on the OI structure and overnight events, generate ONE specific F&O trade recommendation
for EACH of the following and nothing else: {index_list}.

Rules:
- Use the expiry shown for that index only
- Every leg's strike MUST be a strike listed in that index's premium table. Never invent strikes.
- Do NOT state premiums, debits, credits, max profit or max loss — those are calculated separately.
- Recommend spread strategies (Bull Call Spread, Bear Put Spread, Iron Condor) over naked options
- Strike selection must be near the CE/PE walls from OI data — not random
- If PCR > 1.3 → lean BULLISH. If PCR < 0.7 → lean BEARISH. Between → NEUTRAL/Iron Condor
- Max pain acts as a magnet — price tends to drift toward it by expiry
- Keep reasoning tight — 2-3 sentences max
- key_risk must be ONE specific price level that invalidates the trade
- NEVER recommend naked short options, short strangles or short straddles — unlimited loss risk for retail traders
- Every SELL leg must be covered by a BUY leg of the same option type (defined risk only)
"""

def generate_fo_recommendations(oi_data_list, events):
    # Cap each try so a hung call can't run past the 10-minute job limit.
    client = genai.Client(http_options=types.HttpOptions(timeout=100_000))
    prompt = build_prompt(oi_data_list, events)

    delays = [5, 10, 0]   # 3 tries, about 5 minutes at most
    for attempt, delay in enumerate(delays):
        try:
            response = client.models.generate_content(
                model="gemini-3.1-flash-lite",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=FOReport,
                    temperature=0.2,
                ),
            )
            return json.loads(response.text)
        except Exception as e:
            if attempt == len(delays) - 1:
                print(f"F&O rec generation failed: {e}")
                return None
            print(f"Retrying in {delay}s... ({e})")
            time.sleep(delay)

# ── PRICING (every number comes from the real chain) ──────────────────────────
def price_trade(rec, oi):
    """
    Look every leg up in the snapshot's premium table and work out the net
    premium and the max profit / max loss at expiry for one lot.
    Returns None (with a printed reason) if the trade can't be priced honestly.
    """
    legs = rec.get("legs") or []
    if not 1 <= len(legs) <= 4:
        print(f"{oi['symbol']}: {len(legs)} legs — rejected.")
        return None

    table  = {int(p["strike"]): p for p in oi["strike_premiums"]}
    lot    = LOT_SIZES[oi["symbol"]]
    priced = []
    net    = 0.0   # positive = net credit received, negative = net debit paid

    for leg in legs:
        try:
            strike = int(leg.get("strike", 0))
        except (TypeError, ValueError):
            strike = 0
        otype  = str(leg.get("option_type", "")).upper().strip()
        action = str(leg.get("action", "")).upper().strip()
        row    = table.get(strike)
        if row is None or otype not in ("CE", "PE") or action not in ("BUY", "SELL"):
            print(f"{oi['symbol']}: leg {action} {strike} {otype} not in the live chain — trade rejected.")
            return None
        premium = float(row["ce_ltp"] if otype == "CE" else row["pe_ltp"])
        if premium <= 0:
            print(f"{oi['symbol']}: {strike} {otype} has no traded price — trade rejected.")
            return None
        net += premium if action == "SELL" else -premium
        priced.append({"action": action, "strike": strike, "type": otype, "premium": premium})

    # Defined risk only: every sold option must be covered by a bought one of the same type.
    for otype in ("CE", "PE"):
        sold   = sum(1 for p in priced if p["type"] == otype and p["action"] == "SELL")
        bought = sum(1 for p in priced if p["type"] == otype and p["action"] == "BUY")
        if sold > bought:
            print(f"{oi['symbol']}: uncovered short {otype} — trade rejected.")
            return None

    def payoff(price):
        total = net
        for p in priced:
            intrinsic = max(0.0, price - p["strike"]) if p["type"] == "CE" else max(0.0, p["strike"] - price)
            total += intrinsic if p["action"] == "BUY" else -intrinsic
        return total * lot

    # Payoff at expiry is piecewise-linear with kinks only at the leg strikes,
    # so its max and min sit on a leg strike or at the ends (0 and far above).
    leg_strikes = sorted({p["strike"] for p in priced})
    grid        = [0.0] + leg_strikes + [leg_strikes[-1] * 3]
    values      = [payoff(x) for x in grid]

    # More long calls than short calls means profit keeps growing with price.
    long_ce  = sum(1 for p in priced if p["type"] == "CE" and p["action"] == "BUY")
    short_ce = sum(1 for p in priced if p["type"] == "CE" and p["action"] == "SELL")
    unlimited_upside = long_ce > short_ce

    return {
        "legs":       priced,
        "net":        net,
        "lot":        lot,
        "max_profit": None if unlimited_upside else max(values),
        "max_loss":   min(values),
    }

def fmt_inr(value):
    if value is None:
        return "Unlimited"
    sign = "-" if value < 0 else ""
    return f"{sign}₹{abs(value):,.0f}"

# ── DISCORD ───────────────────────────────────────────────────────────────────
def build_fo_embed(rec, oi, pricing):
    """Builds a single Discord embed for one F&O recommendation."""
    bias  = str(rec.get("bias", "NEUTRAL")).upper()
    icon  = "🟢" if bias == "BULLISH" else "🔴" if bias == "BEARISH" else "⚪"
    color = 5763719 if bias == "BULLISH" else 15548997 if bias == "BEARISH" else 8421504

    conf = int(rec.get("confidence", 50))
    if conf >= 75:
        conf_badge = f"🔥 {conf}% confidence"
    elif conf >= 55:
        conf_badge = f"⚡ {conf}% confidence"
    else:
        conf_badge = f"🌫️ {conf}% confidence"

    legs_str = "\n".join(
        f"`{p['action'].title()} {p['strike']} {p['type']} @ ₹{p['premium']:,.2f}`"
        for p in pricing["legs"]
    )
    net     = pricing["net"] * pricing["lot"]
    net_str = f"Credit {fmt_inr(net)}" if net >= 0 else f"Debit {fmt_inr(-net)}"

    snap_ist = oi["snapshot_time"].astimezone(ZoneInfo("Asia/Kolkata")).strftime("%I:%M %p IST, %d %b")

    fields = [
        {"name": "📌 Legs",        "value": legs_str,                                 "inline": False},
        {"name": "💵 Net (1 lot)", "value": f"{net_str} · lot {pricing['lot']}",     "inline": True},
        {"name": "💰 Max Profit",  "value": fmt_inr(pricing["max_profit"]),           "inline": True},
        {"name": "💸 Max Loss",    "value": fmt_inr(pricing["max_loss"]),             "inline": True},
        {"name": "🎯 Target",      "value": rec.get("target_pts") or "N/A",           "inline": True},
        {"name": "🛑 Stop Loss",   "value": rec.get("stop_loss_pts") or "N/A",        "inline": True},
        {"name": "🧠 Reasoning",   "value": (rec.get("reasoning") or "N/A")[:1000],   "inline": False},
        {"name": "⚠️ Key Risk",    "value": (rec.get("key_risk") or "N/A")[:1000],    "inline": False},
    ]

    now_ist = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %I:%M %p IST")

    return {
        "title": f"{icon} {oi['symbol']} F&O Play · {rec.get('strategy')}"[:256],
        "description": (
            f"{bias} · {conf_badge}\n"
            f"Expiry: **{oi['expiry']}** · Spot ₹{oi['spot']:,.2f}\n"
            f"*Premiums are last traded prices from the option chain at {snap_ist}.*"
        ),
        "color": color,
        "fields": fields,
        "footer": {"text": f"Bade Sahab · F&O Desk · {now_ist}"}
    }

def send_fo_report(embeds):
    if not embeds:
        print("No F&O recommendations to send.")
        return
    now_ist = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y")
    try:
        requests.post(
            WEBHOOK_PREMARKET,
            json={"content": f"📊 **F&O Trade Recommendations — {now_ist}**\n*Based on live OI data + overnight macro events*"},
            timeout=10
        )
        time.sleep(1)
        r = requests.post(
            WEBHOOK_PREMARKET,
            json={"embeds": embeds},
            timeout=10
        )
        if r.status_code in [200, 204]:
            print(f"F&O report sent — {len(embeds)} trades.")
        else:
            print(f"Discord error: {r.status_code} — {r.text}")
    except Exception as e:
        print(f"F&O send failed: {e}")

def ensure_tables(cursor, conn):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS oi_snapshots (
            id SERIAL PRIMARY KEY,
            symbol TEXT,
            spot NUMERIC,
            expiry TEXT,
            pcr NUMERIC,
            max_pain NUMERIC,
            total_ce_oi BIGINT,
            total_pe_oi BIGINT,
            top_ce_walls JSONB,
            top_pe_walls JSONB,
            ce_buildup JSONB,
            pe_buildup JSONB,
            oi_bias TEXT,
            oi_read TEXT,
            timestamp TIMESTAMP DEFAULT NOW()
        )
    """)
    cursor.execute("ALTER TABLE oi_snapshots ADD COLUMN IF NOT EXISTS strike_premiums JSONB")
    conn.commit()

def main():
    ist = ZoneInfo("Asia/Kolkata")
    now = datetime.now(ist)

    if now.weekday() >= 5:
        print("Weekend — F&O rec engine skipped.")
        return

    print(f"F&O Recommendation Engine starting — {now.strftime('%H:%M IST')}")
    conn   = psycopg2.connect(DB_URL)
    cursor = conn.cursor()

    ensure_tables(cursor, conn)

    available = [d for d in (fetch_latest_oi(cursor, s) for s in SUPPORTED_INDICES) if d]
    if not available:
        print("No fresh OI data with premiums in DB — run oi_engine.py first.")
        cursor.close()
        conn.close()
        return

    events = fetch_overnight_events(cursor)
    cursor.close()
    conn.close()

    print(f"OI data loaded for: {[d['symbol'] for d in available]}")
    print(f"Overnight events: {len(events)}")

    report = generate_fo_recommendations(available, events)
    if not report:
        print("Gemini returned no recommendations.")
        return

    by_symbol = {d["symbol"]: d for d in available}
    embeds = []
    for rec in report.get("recommendations", []):
        symbol = str(rec.get("index", "")).upper().replace(" ", "")
        oi = by_symbol.get(symbol)
        if not oi:
            print(f"Skipping recommendation for {symbol}: no fresh OI data for it.")
            continue
        pricing = price_trade(rec, oi)
        if not pricing:
            continue
        embeds.append(build_fo_embed(rec, oi, pricing))

    send_fo_report(embeds)
    print("F&O Engine complete.")

if __name__ == "__main__":
    main()
