import os
import sys
import json
import time
import feedparser
import psycopg2
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
import alert_store
from news_fetcher import fetch_feed

load_dotenv()
DISCORD_WEBHOOK_MACRO = os.getenv("DISCORD_WEBHOOK_MACRO")
DB_URL                = os.getenv("DATABASE_URL")

class MacroEvent(BaseModel):
    event_name:         str = Field(description="Name of the event e.g. US Fed Rate Decision, India CPI, RBI Repo Rate")
    days_away:          str = Field(description="When it happens e.g. 'In 2 Days', 'Tomorrow'")
    outcome_prob_1:     str = Field(description="Primary outcome and probability e.g. 'Rate Cut: 70%'")
    outcome_prob_2:     str = Field(description="Secondary outcome and probability e.g. 'Hold/Pause: 20%'")
    outcome_prob_3:     str = Field(description="Tertiary outcome and probability e.g. 'Rate Hike: 10%'")
    historical_bullish: str = Field(description="% chance market reacts bullishly based on past years")
    historical_bearish: str = Field(description="% chance market reacts bearishly based on past years")
    nifty_impact:       str = Field(description="Expected Nifty 50 move in points for each scenario e.g. 'Strong print → -150 to -200 pts gap down. Weak print → +100 to +150 pts relief rally.'")
    pre_event_strategy: str = Field(description="Specific F&O strategy to consider BEFORE the event e.g. 'Buy Nifty straddle at 24000 strike, expiry this week. Avoid directional bets.'")
    is_expiry_day:      bool = Field(description="True if this event falls on an F&O expiry day: NSE expires on Tuesday, BSE/Sensex on Thursday")
    fii_dii_context:    str = Field(description="Brief note on FII/DII or global whale positioning")
    analysis:           str = Field(description="1-2 sentences on what to expect")

class MacroReport(BaseModel):
    major_events_found: bool           = Field(description="True ONLY if major macro event in next 1-4 days")
    events:             list[MacroEvent]

# ── DEDUP ─────────────────────────────────────────────────────────────────────
# Neon closes a connection that sits idle for a few minutes, and the Gemini call
# can take several minutes. So the radar only opens the database AFTER Gemini
# has answered, keeps the connection short, and reconnects once if Neon drops
# it mid-run.
DB_CONNECT_ATTEMPTS = 3
DB_RETRY_WAIT_SECS  = [5, 15]

class MacroDB:
    def __init__(self):
        self.conn   = None
        self.cursor = None

    def connect(self):
        """Open a fresh connection. Returns True when the database is usable."""
        self.close()
        for attempt in range(DB_CONNECT_ATTEMPTS):
            try:
                self.conn   = psycopg2.connect(DB_URL, connect_timeout=20)
                self.cursor = self.conn.cursor()
                self.cursor.execute("""
                    CREATE TABLE IF NOT EXISTS macro_alerts (
                        id         SERIAL PRIMARY KEY,
                        event_name TEXT,
                        timestamp  TIMESTAMP DEFAULT NOW()
                    )
                """)
                self.conn.commit()
                return True
            except psycopg2.Error as e:
                print(f"Database connect failed (try {attempt + 1}/{DB_CONNECT_ATTEMPTS}): {e}")
                self.close()
                if attempt < len(DB_RETRY_WAIT_SECS):
                    time.sleep(DB_RETRY_WAIT_SECS[attempt])
        return False

    def run(self, fn, *args):
        """Run fn(conn, cursor, *args). If Neon dropped the connection,
        reconnect once and try again."""
        try:
            return fn(self.conn, self.cursor, *args)
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            print(f"Database connection lost ({e}), reconnecting...")
            if not self.connect():
                raise
            return fn(self.conn, self.cursor, *args)

    def close(self):
        for thing in (self.cursor, self.conn):
            try:
                if thing is not None:
                    thing.close()
            except Exception:
                pass
        self.conn = self.cursor = None

# The radar looks 1–4 days ahead, so the same event shows up on several
# daily runs, and Gemini names it a little differently each time
# ("US CPI Data (Nov)" / "US CPI Inflation Release"). Remember each event for
# 4 days and match names loosely, so it's announced once, not every day.
MACRO_MEMORY_HOURS = 96

def was_recently_alerted(conn, cursor, event_name):
    cutoff = datetime.now() - timedelta(hours=MACRO_MEMORY_HOURS)
    cursor.execute(
        "SELECT event_name FROM macro_alerts WHERE timestamp > %s",
        (cutoff,)
    )
    return any(alert_store.names_match(event_name, old) for (old,) in cursor.fetchall())

def log_macro_alert(conn, cursor, event_name):
    cursor.execute(
        "INSERT INTO macro_alerts (event_name) VALUES (%s)", (event_name,)
    )
    cursor.execute("""
        DELETE FROM macro_alerts WHERE id IN (
            SELECT id FROM macro_alerts ORDER BY timestamp DESC OFFSET 100
        )
    """)
    conn.commit()

# ── FETCH ─────────────────────────────────────────────────────────────────────
def fetch_macro_previews():
    queries = [
        ("Upcoming (RBI OR Repo Rate OR India CPI OR India GDP) (expectations OR preview OR poll) when:48h",
         "en-IN&gl=IN&ceid=IN:en"),
        ("Upcoming (US Fed OR FOMC OR US CPI OR NFP OR Non-Farm Payrolls OR Crude Oil) (expectations OR preview) when:48h",
         "en-US&gl=US&ceid=US:en"),
        ("Upcoming (Bitcoin OR Crypto OR Ethereum) (expectations OR forecast OR options expiry) when:48h",
         "en-US&gl=US&ceid=US:en"),
    ]

    headlines = []
    for query, region in queries:
        try:
            url  = f"https://news.google.com/rss/search?q={query.replace(' ', '+')}&hl={region}"
            feed = fetch_feed(url)
            headlines.extend([e.title for e in feed.entries[:6]])
        except Exception as e:
            print(f"Feed error: {e}")

    try:
        coindesk = fetch_feed("https://www.coindesk.com/arc/outboundfeeds/rss/")
        headlines.extend([e.title for e in coindesk.entries[:4]])
    except Exception:
        pass

    return "\n".join(list(set(headlines)))

# ── EXPIRY CALENDAR ───────────────────────────────────────────────────────────
NSE_EXPIRY_WEEKDAY = 1   # Tuesday  (NSE, since 1 Sep 2025)
BSE_EXPIRY_WEEKDAY = 3   # Thursday (BSE, since 1 Sep 2025)

def next_expiry_dates(now_ist):
    """Return (next NSE expiry date, next BSE expiry date), today included."""
    nse_days = (NSE_EXPIRY_WEEKDAY - now_ist.weekday()) % 7
    bse_days = (BSE_EXPIRY_WEEKDAY - now_ist.weekday()) % 7
    return now_ist + timedelta(days=nse_days), now_ist + timedelta(days=bse_days)

# ── GENERATE ──────────────────────────────────────────────────────────────────
GEMINI_TIMEOUT_MS      = 100_000   # 100 seconds per try
GEMINI_RETRY_WAIT_SECS = [5, 10]   # 3 tries in all, about 5 minutes at most
def generate_macro_probabilities(headlines_text):
    if not headlines_text:
        return None

    client  = genai.Client(http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))
    now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))

    # Figure out this week's expiry days for context.
    # Since 1 Sep 2025: NSE (Nifty weekly + all NSE monthlies) expires on
    # TUESDAY, BSE (Sensex weekly) expires on THURSDAY. Bank Nifty has no
    # weekly contract any more — only the monthly (last Tuesday of the month).
    # If the expiry day is an exchange holiday, expiry moves to the previous
    # trading day.
    nse_expiry, bse_expiry = next_expiry_dates(now_ist)
    nse_date = nse_expiry.strftime("%A %d %b")
    bse_date = bse_expiry.strftime("%A %d %b")

    prompt = (
        f"You are an Elite Quantitative Macro Analyst for an Indian Hedge Fund.\n"
        f"Today is {now_ist.strftime('%A, %d %B %Y')}.\n"
        f"Next NSE expiry (Nifty weekly) is {nse_date}. Next BSE expiry (Sensex weekly) is {bse_date}. "
        f"Bank Nifty only has a monthly expiry (last Tuesday of the month). "
        f"If an exchange holiday falls on an expiry day, that expiry moves to the previous trading day.\n\n"
        f"Review these headlines:\n{headlines_text}\n\n"
        "Identify MAJOR macroeconomic events in the next 1-4 days "
        "(US Fed, RBI, CPI, NFP, GDP, Crude Oil, FII data, Geopolitics, major Crypto events).\n\n"
        "For each event you find:\n"
        "1. Estimate exact outcome probabilities from market consensus\n"
        "2. Calculate historical Bullish/Bearish win rate for Indian markets\n"
        "3. Give specific Nifty 50 point move expectation for each scenario\n"
        "4. Suggest a specific pre-event F&O strategy (straddle/strangle before event, "
        "or avoid trading, or specific spread)\n"
        "5. Flag if the event falls on expiry day — extra volatility expected\n"
        "6. Be specific with event names — no vague names like 'Market Event'\n"
        "7. If event is on expiry day, the pre_event_strategy MUST warn: avoid holding directional "
"long options (calls/puts) through expiry — theta decay will kill premium even if direction "
"is right. Prefer spreads or exit before 2 PM.\n"
    )

    # A hung Gemini call used to sit for 7+ minutes. Cap each try so the run
    # finishes well inside the workflow's 10-minute limit.
    for attempt, wait in enumerate(GEMINI_RETRY_WAIT_SECS + [None]):
        try:
            response = client.models.generate_content(
                model="gemini-3.1-flash-lite",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=MacroReport,
                    temperature=0.1,
                ),
            )
            return json.loads(response.text)
        except Exception as e:
            if wait is None:
                print(f"Gemini error: {e}")
                return None
            print(f"Gemini try {attempt + 1} failed ({e}), retrying in {wait}s...")
            time.sleep(wait)

# ── SEND ──────────────────────────────────────────────────────────────────────
def send_macro_alert(event):
    now_ist      = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %I:%M %p IST")
    is_expiry    = event.get("is_expiry_day", False)
    expiry_badge = "⚡ **EXPIRY DAY EVENT — Extra volatility expected**\n\n" if is_expiry else ""

    # Validate all field values — Discord rejects empty strings
    def safe(val, fallback="N/A"):
        v = event.get(val, fallback)
        return v if v and str(v).strip() else fallback

    fields = [
        {
            "name":  "📊 Outcome Probabilities",
            "value": (
                f"1️⃣ {safe('outcome_prob_1')}\n"
                f"2️⃣ {safe('outcome_prob_2')}\n"
                f"3️⃣ {safe('outcome_prob_3')}"
            ),
            "inline": False
        },
        {
            "name":  "📈 Historical Market Reaction",
            "value": (
                f"🟩 **Bullish:** {safe('historical_bullish')}\n"
                f"🟥 **Bearish:** {safe('historical_bearish')}"
            ),
            "inline": False
        },
        {
            "name":  "🇮🇳 Nifty Impact Scenarios",
            "value": safe("nifty_impact"),
            "inline": False
        },
        {
            "name":  "⚡ Pre-Event F&O Strategy",
            "value": safe("pre_event_strategy"),
            "inline": False
        },
        {
            "name":  "💼 Whales / FII Positioning",
            "value": safe("fii_dii_context"),
            "inline": False
        },
        {
            "name":  "🧠 AI Quant Analysis",
            "value": safe("analysis"),
            "inline": False
        },
    ]

    embed = {
        "title":       f"🔮 Advance Warning · {safe('event_name', 'Unknown Event')}",
        "description": f"{expiry_badge}**Timing:** {safe('days_away')}\n*Institutional predictive model activated.*",
        "color":       10181046,
        "fields":      fields,
        "footer":      {"text": f"Bade Sahab · Quant Desk · {now_ist}"}
    }

    try:
        r = requests.post(
            DISCORD_WEBHOOK_MACRO,
            data=json.dumps({"embeds": [embed]}),
            headers={"Content-Type": "application/json"},
            timeout=10
        )
        if r.status_code in (200, 204):
            print(f"Macro alert sent: {safe('event_name')}")
            return True
        print(f"Discord error {r.status_code}: {r.text}")
    except Exception as e:
        print(f"Discord send failed: {e}")
    return False

# ── MAIN ──────────────────────────────────────────────────────────────────────
def main():
    print("Macro Advance Radar starting...")

    headlines = fetch_macro_previews()
    if not headlines:
        print("No macro headlines found.")
        return

    report = generate_macro_probabilities(headlines)
    if not report:
        print("Gemini parse failed.")
        return

    if not report.get("major_events_found"):
        print("No major macro events in next 1-4 days — staying silent.")
        return

    events = report.get("events", [])
    print(f"Found {len(events)} events.")
    if not events:
        return

    # Only now open the database, so the connection is fresh.
    db = MacroDB()
    if not db.connect():
        # Without the memory table every run would re-announce the same
        # events, so post nothing and fail the run loudly instead.
        print("Database unavailable — no macro warnings posted this run.")
        sys.exit(1)

    fired = 0
    db_errors = 0
    try:
        for event in events:
            name = event.get("event_name", "Unknown")
            try:
                if db.run(was_recently_alerted, name):
                    print(f"Skipped (already announced in the last {MACRO_MEMORY_HOURS}h): {name}")
                    continue
            except psycopg2.Error as e:
                print(f"Couldn't check memory for '{name}', not posting it: {e}")
                db_errors += 1
                continue
            # Only remember it when Discord accepted it, so a failed post retries
            # on the next run instead of being silenced for days.
            if send_macro_alert(event):
                fired += 1
                try:
                    db.run(log_macro_alert, name)
                except psycopg2.Error as e:
                    print(f"Posted '{name}' but couldn't save it to memory: {e}")
                    db_errors += 1
    finally:
        db.close()

    print(f"Sent {fired} new macro warnings.")
    if db_errors:
        print(f"{db_errors} database error(s) this run.")
        sys.exit(1)

if __name__ == "__main__":
    main()
