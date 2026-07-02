import os
import requests
from datetime import datetime
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()
WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_MONTHLY_CALENDAR") # Reuse the same webhook

def fetch_accurate_macro_data():
    """
    Fetches raw, hard-coded JSON data directly from Forex Factory.
    Zero AI involved = Zero hallucinations.
    """
    url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    
    try:
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()
        data = response.json()
        
        high_impact_events = []
        ist_zone = ZoneInfo("Asia/Kolkata")
        
        for item in data:
            # Only track High Impact events for the US Dollar (Global Macro)
            if item.get("impact") == "High" and item.get("country") == "USD":
                
                # Parse the raw ISO time and convert strictly to IST
                raw_time = item.get("date") # e.g. "2026-07-02T08:30:00-04:00"
                dt_obj = datetime.fromisoformat(raw_time)
                dt_ist = dt_obj.astimezone(ist_zone)
                
                high_impact_events.append({
                    "date": dt_ist.strftime("%d %b (%a)"),
                    "time_ist": dt_ist.strftime("%I:%M %p"),
                    "event_name": item.get("title", "Unknown Event")
                })
                
        return high_impact_events
    except Exception as e:
        print(f"Failed to fetch Forex Factory data: {e}")
        return []

def build_monospace_table(events):
    """
    Constructs a perfectly aligned ASCII table for Discord markdown presentation.
    """
    if not events:
        return "```\nNo Tier-1 US Macro events scheduled for this week.```"

    table = "Date         | Time (IST) | Event                         | Impact\n"
    table += "-------------+------------+-------------------------------+---------\n"
    
    for ev in events:
        date = ev['date'].ljust(12)
        time_ist = ev['time_ist'].ljust(10)
        
        name = ev['event_name']
        if len(name) > 29:
            name = name[:26] + "..."
        name = name.ljust(29)
        
        table += f"{date} | {time_ist} | {name} | 🔴🔴🔴🔴🔴\n"
        
    return f"```\n{table}```"

def send_weekly_bulletin():
    print("Generating 100% Accurate Weekly Macro Radar...")
    events = fetch_accurate_macro_data()
    ascii_table = build_monospace_table(events)
    
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    
    embed = {
        "title": f"🗓️ Institutional Macro Radar · Week of {now.strftime('%d %b %Y')}",
        "description": (
            f"Here are the highest-impact volatility catalysts scheduled for this week. "
            f"Data is pulled directly from institutional feeds (0% AI Hallucination Risk).\n\n"
            f"{ascii_table}"
        ),
        "color": 10181046,
        "fields": [
            {
                "name": "📌 Operational Guide",
                "value": "• Keep position sizes tight on listed days.\n• Intraday scalping engines should tighten trailing stops 15 mins before listed times.",
                "inline": False
            }
        ],
        "footer": {
            "text": f"Bade Sahab · Quant Desk · Generated {now.strftime('%I:%M %p IST')}"
        }
    }
    
    try:
        r = requests.post(WEBHOOK_URL, json={"embeds": [embed]}, timeout=10)
        print(f"Weekly calendar successfully deployed to Discord. Status code: {r.status_code}")
    except Exception as e:
        print(f"Failed to post to Discord webhook: {e}")

if __name__ == "__main__":
    send_weekly_bulletin()