"""Which news headlines point at lasting damage to a coin: pure, no I/O.

The perps bot buys dips, so an ordinary fall is its normal business. What it
can't handle is a coin that drops and doesn't come back: a hack, a delisting,
insolvency, fraud, a halted chain. A headline counts only if it names the
coin itself *and* reports one of those; good news, price predictions,
explainers and small moves don't.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

FEED_URL = "https://news.google.com/rss/search"
# A second search on these words, so the feed's 100-article cap can't push a
# warning out of the results for a much-covered coin.
DANGER_TERMS = (
    "(hack OR exploit OR breach OR stolen OR delisting OR insolvent OR bankruptcy "
    "OR fraud OR arrested OR halted OR crash)"
)

_HALT = r"(?:halt|paus|suspend|freez|froze|stop)\w*"
_DOWN = (
    r"(?:crash|plung|plummet|tumbl|sink|sank|tank|collaps|drop|fall|fell|los[et]|slump|dump|"
    r"div|slid|nosediv|wip)\w*"
)

# Checked in order; the first match names the reason.
_REASONS = [
    ("hack/exploit", r"\bhack(?:s|ed|ers?|ing)?\b|\bexploit(?:s|ed|er|ers)?\b|\bdrain(?:s|ed)\b|"
                     r"\bstolen\b|\bbreach(?:es|ed)?\b|\bcompromised\b|\bcounterfeit\w*|"
                     r"\bunauthorized (?:mint|transfer)\w*|\b(?:infinite|unlimited) mint\w*|"
                     r"\b(?:critical|security) (?:bug|flaw|vulnerability|incident)\b|\bvulnerability\b"),
    ("delisting", r"\bdelist(?:s|ed|ing|ings)?\b"),
    ("insolvency", r"\binsolven\w+|\bbankrupt\w*|\bchapter 11\b|"
                   rf"\b{_HALT} (?:\w+ )?(?:withdrawals?|redemptions?)\b|"
                   rf"\b(?:withdrawals?|redemptions?) (?:\w+ )?{_HALT}"),
    ("fraud/legal", r"\brug[- ]?pull\w*|\brugged\b|\bfraud\w*|\bponzi\b|\bexit scam\b|\barrest(?:s|ed)\b|"
                    r"\bindict\w*|\bcharged with\b|\bsec (?:sues|charges)\b|\binsider (?:dump|sell)\w*"),
    ("chain halted", rf"\b(?:network|chain|blockchain|mainnet)\b.{{0,20}}\b(?:{_HALT}|outage|offline)\b|"
                     r"\bdepeg\w*|\blos\w+ (?:its )?(?:dollar )?peg\b"),
    ("shutdown", r"\bshut(?:s|ting)? down\b|\bshutdown\b|\bwind(?:s|ing) down\b|\bceas\w+ operations\b"),
]
MIN_CRASH_PCT = 15  # a fall this big in a headline counts by itself
_CRASH = rf"\b{_DOWN}\b[^.;:]{{0,40}}?(\d+(?:\.\d+)?)\s?%"

# Headlines about something other than a new problem.
_NOT_NEWS = re.compile(
    r"\bprice prediction\b|\bwhat is\b|\bhow to\b|\bexplained\b|\bguide\b|\breview\b|\bnot (?:a )?hack|"
    r"\brecover(?:s|ed|y)?\b|\brebound\w*|\brall(?:y|ies|ied)\b|\bsurg(?:e|es|ed|ing)\b|\bsoar\w*|\bjump\w*|"
    r"\bafter (?:last|previous)\b|\bprevent\w*|\bprotect\w*|\bbug bounty\b|"
    # The coin only as a means of payment: ransoms, mining malware, laundering
    r"\bdemand\w*|\bransom\w*|\bmalware\b|\bcryptojack\w*|\blaunder\w*",
    re.I,
)
_REASONS = [(label, re.compile(pattern, re.I)) for label, pattern in _REASONS]


@dataclass
class Article:
    title: str
    source: str
    time: datetime  # aware, UTC
    url: str


def parse_feed(feed: str) -> list[Article]:
    """Articles in a Google News RSS search result."""
    articles = []
    for item in feed.split("<item>")[1:]:
        def tag(name: str) -> str:
            m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", item, re.S)
            return html.unescape(m.group(1)).strip() if m else ""
        title, source, when = tag("title"), tag("source"), tag("pubDate")
        if title and when:
            articles.append(
                Article(title.removesuffix(f" - {source}"), source, parsedate_to_datetime(when), tag("link"))
            )
    return articles


def short_name(name: str) -> str:
    """The name headlines use: "Lido DAO" -> "Lido", "Pyth Network" -> "Pyth"."""
    return re.sub(r" (?:Protocol|Network|Token|DAO|Finance|Coin)$", "", name)


def _coin_pattern(ticker: str, name: str) -> str:
    """The coin in a headline: its ticker as a whole word in capitals (so
    NEAR isn't "near"), or its (short) name, capitalised as given."""
    words = "|".join(re.escape(w) for w in (ticker, name) if w)
    return rf"(?<![A-Za-z0-9])(?:{words})(?![A-Za-z0-9])"


def title_key(title: str) -> str:
    """Equal for one headline syndicated by several outlets."""
    return re.sub(r"\W+", "", title).lower()


def about_coin(articles: list[Article], ticker: str, name: str) -> list[Article]:
    """The articles naming the coin, newest first, each headline once."""
    pattern = re.compile(_coin_pattern(ticker, name))
    unique: dict[str, Article] = {}
    for a in sorted(articles, key=lambda a: a.time):
        if pattern.search(a.title):
            unique.setdefault(title_key(a.title), a)
    return list(unique.values())[::-1]


def danger_reason(title: str, ticker: str, name: str) -> str | None:
    """What kind of lasting damage to this coin a headline reports, or None."""
    coin = _coin_pattern(ticker, name)
    if not re.search(coin, title) or _NOT_NEWS.search(title):
        return None
    for label, pattern in _REASONS:
        if pattern.search(title):
            return label
    # The coin itself must be what fell: "ONDO Token Crashes 19%", not
    # "NEAR Outperforms Bitcoin as BTC Plunges 24%".
    fell = rf"{coin}(?: \(\w+\))?(?i:(?: price| token| coin| crypto)?(?: \w+)? {_CRASH})"
    if any(float(pct) >= MIN_CRASH_PCT for pct in re.findall(fell, title)):
        return "crash"
    return None


def find_danger(articles: list[Article], ticker: str, name: str) -> list[tuple[Article, str]]:
    """The dangerous articles with their reason, newest first."""
    return [
        (a, reason)
        for a in about_coin(articles, ticker, name)
        if (reason := danger_reason(a.title, ticker, name))
    ]


def has_burst(found: list[tuple[Article, str]], window: timedelta, min_outlets: int) -> bool:
    """Whether at least `min_outlets` different outlets published a dangerous
    headline within `window` of each other. One outlet alone may be wrong."""
    return any(
        len({b.source for b, _ in found if timedelta(0) <= b.time - a.time <= window}) >= min_outlets
        for a, _ in found
    )
