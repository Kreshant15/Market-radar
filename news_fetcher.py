import feedparser
import json
import requests

# feedparser.parse(url) has no timeout, so one slow feed could hang a whole
# run until GitHub killed it at 10 minutes. Download with requests (hard
# timeout) and let feedparser only parse the text.
FEED_TIMEOUT_SECS = 15
# Same User-Agent feedparser sent before, so the feeds see no change.
FEED_HEADERS = {"User-Agent": feedparser.USER_AGENT}

def fetch_feed(url):
    """Return the parsed feed, or an empty one if the site is slow or down."""
    try:
        r = requests.get(url, headers=FEED_HEADERS, timeout=FEED_TIMEOUT_SECS)
        r.raise_for_status()
        return feedparser.parse(r.content)
    except Exception as e:
        print(f"Feed error ({url[:50]}): {e}")
        return feedparser.FeedParserDict(entries=[])

def fetch_top_headlines():
    rss_urls = [
        # 1. Indian Macro & Institutional Flow
        "https://news.google.com/rss/search?q=Nifty+OR+BankNifty+OR+RBI+Policy+OR+India+CPI+Inflation+OR+India+GDP+OR+FII+DII+buying+selling+when:2h&hl=en-IN&gl=IN&ceid=IN:en",

        # 2. Global Macro & US Triggers
        "https://news.google.com/rss/search?q=US+Fed+Interest+Rate+OR+US+CPI+Inflation+OR+Non-Farm+Payrolls+NFP+OR+Crude+Oil+when:2h&hl=en-US&gl=US&ceid=US:en",

        # 3. ⚡ GEOPOLITICAL WIRE — expanded keywords, 6h window so nothing slips
        "https://news.google.com/rss/search?q=war+OR+airstrike+OR+missile+OR+attack+OR+bombing+OR+sanctions+OR+invasion+OR+conflict+OR+military+strike+OR+nuclear+when:6h&hl=en-US&gl=US&ceid=US:en",

        # 4. Iran/Middle East/Russia/China specific — the high-impact zones
        "https://news.google.com/rss/search?q=(Iran+OR+Israel+OR+Russia+OR+China+OR+Pakistan+OR+Taiwan)+AND+(attack+OR+strike+OR+war+OR+sanctions+OR+troops+OR+military)+when:6h&hl=en-US&gl=US&ceid=US:en",

        # 5. Market Heavyweights
        "https://news.google.com/rss/search?q=Reliance+Industries+OR+HDFC+Bank+news+when:2h&hl=en-IN&gl=IN&ceid=IN:en",

        # 6. Livemint Markets
        "https://www.livemint.com/rss/markets",

        # 7. Yahoo Finance Global
        "https://finance.yahoo.com/news/rssindex",

        # 8. Reuters world news, via Google News — feeds.reuters.com was shut down
        # by Reuters back in 2020 and was returning nothing. This routes the
        # same Reuters-sourced content through Google News' RSS instead.
        "https://news.google.com/rss/search?q=when:6h+allinurl:reuters.com&hl=en-US&gl=US&ceid=US:en",

        # 9. BBC News World — backup geopolitical wire
        "http://feeds.bbci.co.uk/news/world/rss.xml",

        # Note: CoinDesk/crypto feed removed — Bade Sahab is India F&O focused
        # (Nifty/BankNifty/Sensex only), crypto headlines were out of scope.
    ]

    headlines = []
    for url in rss_urls:
        try:
            feed = fetch_feed(url)
            # Geo/Reuters/BBC feeds get top 5, others get top 3
            limit = 5 if any(x in url for x in ["reuters", "bbc", "Iran", "Russia"]) else 3
            for entry in feed.entries[:limit]:
                if entry.title not in headlines:
                    headlines.append(entry.title)
        except Exception as e:
            print(f"Feed error ({url[:50]}): {e}")

    return headlines

if __name__ == "__main__":
    top_news = fetch_top_headlines()
    print(json.dumps(top_news, indent=1))