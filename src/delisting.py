"""Delisting watch for the coins the perps bot trades: pure functions, no I/O.

The trading bot has no idea of anything happening outside its own markets,
so a coin being delisted could leave it trading blindly into a forced
settlement. Hyperliquid signals this in two places:

* Its public announcements channel (https://t.me/s/hyperliquid_announcements,
  read through Telegram's public web preview, no login): "Validators will
  vote on whether to delist X around <time>" a few days ahead, weekly
  updates ("X perp was delisted"), and "max leverage was reduced to Nx for
  X, Y, ..." - leverage cuts made on the same methodology delistings are
  decided by, often a step before a vote.
* The API's perp `meta`: a market's `maxLeverage` dropping, and finally
  `isDelisted`.

Matching is per sentence, not per post: one weekly-update line can say
"PONS perps were listed; VINE perps were delisted", which must not flag PONS.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime

CHANNEL = "hyperliquid_announcements"
CHANNEL_URL = f"https://t.me/s/{CHANNEL}"


@dataclass
class Post:
    id: int
    time: str  # ISO 8601, UTC
    text: str

    @property
    def url(self) -> str:
        return f"https://t.me/{CHANNEL}/{self.id}"


def parse_posts(page: str) -> list[Post]:
    """Posts from the channel's public web preview HTML, oldest first."""
    posts = []
    for chunk in re.split(r'(?=<div class="tgme_widget_message_wrap)', page):
        post_id = re.search(rf'data-post="{CHANNEL}/(\d+)"', chunk)
        body = re.search(r'<div class="tgme_widget_message_text[^>]*>(.*?)</div>', chunk, re.S)
        if not (post_id and body):
            continue
        when = re.search(r'datetime="([^"]+)"', chunk)
        text = re.sub(r"<br\s*/?>", "\n", body.group(1))
        text = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
        posts.append(Post(int(post_id.group(1)), when.group(1) if when else "", text))
    return sorted(posts, key=lambda p: p.id)


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"\n|;|(?<=\.)\s", text) if s.strip()]


def _mentions(sentence: str, coin: str) -> bool:
    """Whole-word, case-sensitive: tickers are written in capitals, so e.g.
    NEAR doesn't match the word "near"."""
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(coin)}(?![A-Za-z0-9])", sentence) is not None


@dataclass
class Match:
    post: Post
    coin: str
    kind: str  # "delist" or "leverage"
    sentence: str


def find_matches(posts: list[Post], coins: set[str]) -> list[Match]:
    """Every sentence in `posts` naming one of `coins` together with a
    delisting or a leverage reduction."""
    matches = []
    for post in posts:
        for sentence in _sentences(post.text):
            # URLs out first: leverage-cut posts link to a "delisting_reco"
            # page, which isn't a delisting. Leverage wording is checked
            # before "delist" for the same reason.
            lower = re.sub(r"https?://\S+", "", sentence).lower()
            if "leverage" in lower and any(w in lower for w in ("reduc", "decreas", "lower")):
                kind = "leverage"
            elif "delist" in lower:
                kind = "delist"
            else:
                continue
            for coin in sorted(coins):
                if _mentions(sentence, coin):
                    matches.append(Match(post, coin, kind, sentence))
    return matches


@dataclass
class MetaChange:
    coin: str
    kind: str  # "delisted" or "leverage"
    old: int | None = None
    new: int | None = None


def meta_changes(
    universe: list[dict], coins: set[str], known_leverage: dict[str, int], known_delisted: set[str]
) -> list[MetaChange]:
    """For `coins`: newly delisted markets, and max leverage below the last
    value seen (a coin seen for the first time has nothing to compare to)."""
    changes = []
    for asset in universe:
        coin = asset.get("name")
        if coin not in coins:
            continue
        if asset.get("isDelisted") and coin not in known_delisted:
            changes.append(MetaChange(coin, "delisted"))
        lev = int(asset.get("maxLeverage", 0) or 0)
        old = known_leverage.get(coin)
        if old is not None and lev < old:
            changes.append(MetaChange(coin, "leverage", old, lev))
    return changes


LOWEST_LEVERAGE = 3  # Hyperliquid's lowest max-leverage tier


@dataclass
class Note:
    text: str
    url: str | None = None


def _day(iso: str) -> str:
    """ "2026-04-06T..." -> "6 Apr 2026"."""
    try:
        d = datetime.fromisoformat(iso)
    except ValueError:
        return iso[:10]
    return f"{d.day} {d:%b %Y}"


def risk_notes(coin: str, matches: list[Match], asset: dict | None) -> list[Note]:
    """Every current warning sign for one coin, for the risk overview:
    announcements naming it with a delisting or leverage cut (latest of
    each kind), and being delisted or at the lowest leverage tier."""
    notes = []
    if asset is None:
        notes.append(Note("no longer listed as a perp"))
    elif asset.get("isDelisted"):
        notes.append(Note("delisted"))
    elif int(asset.get("maxLeverage", 0) or 0) <= LOWEST_LEVERAGE:
        notes.append(Note(f"at the lowest max leverage tier ({asset['maxLeverage']}x)"))
    for kind, label in (("delist", "delisting mentioned"), ("leverage", "leverage cut announced")):
        mine = [m for m in matches if m.coin == coin and m.kind == kind]
        if mine:
            latest = max(mine, key=lambda m: m.post.id)
            notes.append(Note(f"{label} {_day(latest.post.time)}", latest.post.url))
    return notes
