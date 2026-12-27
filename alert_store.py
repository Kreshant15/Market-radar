"""
Shared alert memory for Bade Sahab.

Every alert that actually reaches Discord gets one row in `alert_log` (Neon).
That single table does two jobs:

1. De-duplication — scripts ask "did we already send this (or something
   that looks just like it) recently?" before posting.
2. Scorecard — scorecard.py later checks each row against real prices and
   marks it WIN / LOSS / EXPIRED, so we can see which signals are worth
   trusting.

It also holds the fuzzy name matcher used to stop the news bot and the macro
radar from re-posting the same story under a slightly different name.
"""
import re
import difflib
from datetime import datetime, timedelta, timezone

UTC = timezone.utc

_TABLE_READY = False


def ensure_alert_log(cursor):
    """Create the table on first use. Cheap to call repeatedly."""
    global _TABLE_READY
    if _TABLE_READY:
        return
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS alert_log (
            id           SERIAL PRIMARY KEY,
            created_at   TIMESTAMPTZ DEFAULT NOW(),
            source       TEXT,          -- 'fib' | 'trap'
            signal       TEXT,          -- e.g. 'fib_15m', 'trap_bull'
            group_key    TEXT,          -- instruments that move together share a key
            ticker       TEXT,
            name         TEXT,
            direction    TEXT,          -- direction the alert expects price to go
            entry        NUMERIC,
            target       NUMERIC,
            stop         NUMERIC,
            zone_low     NUMERIC,
            zone_high    NUMERIC,
            signal_time  TIMESTAMPTZ,   -- close time of the candle the alert was based on
            max_bars     INTEGER,       -- how many 5-minute trading bars the alert stays live
            expires_at   TIMESTAMPTZ,   -- hard wall-clock cap, in case the feed has gaps
            status       TEXT DEFAULT 'OPEN',
            resolved_at  TIMESTAMPTZ,
            exit_price   NUMERIC,
            note         TEXT
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS alert_log_lookup ON alert_log (source, group_key, direction, created_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS alert_log_status ON alert_log (status)")
    _TABLE_READY = True


def record_alert(conn, cursor, *, source, signal, group_key, ticker, name, direction,
                 entry, target, stop, signal_time, max_bars, expires_at,
                 zone_low=None, zone_high=None, note=None):
    """Store one sent alert. Commit is done here so a later failure can't lose it."""
    ensure_alert_log(cursor)
    cursor.execute("""
        INSERT INTO alert_log (source, signal, group_key, ticker, name, direction,
                               entry, target, stop, zone_low, zone_high,
                               signal_time, max_bars, expires_at, note)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, (source, signal, group_key, ticker, name, direction,
          entry, target, stop, zone_low, zone_high,
          signal_time, max_bars, expires_at, note))
    conn.commit()


def recent_alerts(cursor, source, group_key, direction, within_minutes):
    """Rows (created_at, zone_low, zone_high) for this source/group/direction in the window."""
    ensure_alert_log(cursor)
    since = datetime.now(UTC) - timedelta(minutes=within_minutes)
    cursor.execute("""
        SELECT created_at, zone_low, zone_high FROM alert_log
        WHERE source = %s AND group_key = %s AND direction = %s AND created_at > %s
        ORDER BY created_at DESC
    """, (source, group_key, direction, since))
    return cursor.fetchall()


def zones_overlap(a_low, a_high, b_low, b_high):
    if None in (a_low, a_high, b_low, b_high):
        return False
    a_low, a_high = sorted((float(a_low), float(a_high)))
    b_low, b_high = sorted((float(b_low), float(b_high)))
    return a_low <= b_high and b_low <= a_high


# ── Fuzzy names ──────────────────────────────────────────────────────────────
_FILLER = {
    "the", "a", "an", "of", "on", "in", "for", "to", "and", "&", "by", "at",
    "data", "release", "released", "decision", "announcement", "meeting",
    "update", "news", "report", "print", "outcome", "event", "results",
    "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "sept",
    "oct", "nov", "dec", "january", "february", "march", "april", "june",
    "july", "august", "september", "october", "november", "december",
    "today", "tomorrow", "week", "weekly", "monthly", "this", "next",
}


def _tokens(name):
    text = re.sub(r"\(.*?\)", " ", (name or "").lower())
    text = re.sub(r"\b(19|20)\d\d\b", " ", text)
    words = re.findall(r"[a-z0-9]+", text)
    return [w for w in words if w not in _FILLER]


def names_match(a, b, ratio=0.78, overlap=0.6):
    """
    True when two event names are very likely the same story, e.g.
    'US CPI Data Release (Nov)' vs 'US CPI'. Exact matches always count.
    """
    if not a or not b:
        return False
    if a.strip().lower() == b.strip().lower():
        return True
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    if " ".join(ta) == " ".join(tb):
        return True
    if difflib.SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio() >= ratio:
        return True
    sa, sb = set(ta), set(tb)
    shared = sa & sb
    # Overlap measured against the shorter name, so 'US CPI' matches
    # 'US CPI inflation' but 'US jobs' doesn't match 'US CPI'.
    return len(shared) >= 2 and len(shared) / min(len(sa), len(sb)) >= overlap
