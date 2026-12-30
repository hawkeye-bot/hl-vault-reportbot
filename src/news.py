"""CryptoPanic headlines for one coin: pure functions, no I/O.

Read from the coin's public page (https://cryptopanic.com/news/<ticker>/,
which redirects to the coin's own slug), whose HTML carries the latest ~24
headlines. That free page runs well behind: measured on 30 Dec 2026, its
newest headlines were about 35 hours old, for BTC and ETH alike. So it's fit
for background reading, not for spotting news as it breaks; CryptoPanic's
real-time feed is only in its paid API.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone

BASE_URL = "https://cryptopanic.com"

# Tickers whose CryptoPanic page is another project's (SOL is an Australian
# stock there, ARB "ARB oration"): the right page.
PAGE_SLUGS = {"SOL": "solana", "ARB": "arbitrum"}
# The name headlines use, where the page's own title isn't it.
HEADLINE_NAMES = {
    "SOL": "Solana",
    "ARB": "Arbitrum",
    "AERO": "Aerodrome",
    "ATOM": "Cosmos",
    "FET": "Fetch.ai",
    "GRAM": "Toncoin",
    "POL": "Polygon",
}


@dataclass
class Headline:
    title: str
    time: datetime  # aware, UTC
    url: str


@dataclass
class CoinNews:
    name: str  # as CryptoPanic titles the page, e.g. "Ondo $ONDO"
    headlines: list[Headline]  # newest first


def plain_ticker(coin: str) -> str:
    """Hyperliquid's "k" coins (kPEPE = 1000 PEPE) as the news knows them."""
    return coin[1:] if re.fullmatch(r"k[A-Z0-9]+", coin) else coin


def page_url(coin: str) -> str:
    ticker = plain_ticker(coin)
    return f"{BASE_URL}/news/{PAGE_SLUGS.get(ticker, ticker)}/"


def parse_page(page: str) -> CoinNews | None:
    """The coin's name and headlines, or None if the page isn't a coin's:
    an unknown ticker gets a generic page without a headline list."""
    if 'class="ssr-feed__list"' not in page:
        return None
    heading = re.search(r'<h1 class="ssr-feed__title">(.*?)</h1>', page, re.S)
    name = html.unescape(heading.group(1)).strip() if heading else ""
    name = name.removesuffix("Real-time News").strip()
    headlines = []
    for item in re.split(r'<li class="ssr-feed__item">', page)[1:]:
        link = re.search(r'<a class="ssr-feed__link" href="([^"]+)">(.*?)</a>', item, re.S)
        when = re.search(r'datetime="([^"]+)"', item)
        if not (link and when):
            continue
        title = " ".join(html.unescape(re.sub(r"<[^>]+>", "", link.group(2))).split())
        posted = datetime.fromisoformat(when.group(1))
        if posted.tzinfo is None:
            posted = posted.replace(tzinfo=timezone.utc)
        headlines.append(Headline(title, posted, BASE_URL + html.unescape(link.group(1))))
    headlines.sort(key=lambda h: h.time, reverse=True)
    return CoinNews(name, headlines)
