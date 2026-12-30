"""The perps bot's coin list, from its passivbot config on a wiki page: pure."""

from __future__ import annotations

import html
import json
import re


def parse_approved_coins(page: str) -> set[str]:
    """Every coin in the config's live.approved_coins (long and short). The
    config is the page's <pre> block. Raises ValueError if there's none."""
    for block in re.findall(r"<pre[^>]*>(.*?)</pre>", page, re.S):
        try:
            approved = json.loads(html.unescape(block))["live"]["approved_coins"]
        except (ValueError, KeyError, TypeError):
            continue
        sides = approved.values() if isinstance(approved, dict) else [approved]
        coins = {c for side in sides if isinstance(side, list) for c in side if isinstance(c, str)}
        if coins:
            return coins
    raise ValueError("no live.approved_coins found on the page")


def to_perp_names(coins: set[str], perp_coins: set[str]) -> tuple[set[str], set[str]]:
    """The coins under Hyperliquid's names (PEPE is kPEPE there), and the
    ones it doesn't list."""
    named, unknown = set(), set()
    for coin in coins:
        match = next((n for n in (coin, f"k{coin}") if n in perp_coins), None)
        named.add(match) if match else unknown.add(coin)
    return named, unknown
