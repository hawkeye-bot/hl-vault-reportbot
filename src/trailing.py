"""Where the perps bot's (passivbot) trailing take-profit starts and sells.

Pure functions, no I/O. Above a certain exposure passivbot replaces its
resting take-profit order with a trailing one that isn't on the exchange
until it triggers, so its prices have to be worked out from the strategy's
own parameters (TRAILING_TP_* in src/config.py). Long positions only, and
only the "grid first" setup (a negative close_trailing_grid_ratio).
"""

from dataclasses import dataclass


@dataclass
class TrailingTp:
    entry_price: float
    start_price: float  # the peak must get above this before trailing starts
    sell_price: float | None = None  # once started: a drop to here triggers the sell
    triggered: bool = False


def in_trailing_zone(
    size: float,
    entry_price: float,
    balance: float | None,
    resting_sell_size: float,
    grid_ratio: float,
    exposure_limit: float,
) -> bool:
    """True if the next close is a trailing one: the position's cost is at
    least (1 + grid_ratio) of the exposure limit. `balance` includes
    unrealized PnL: the bot's own balance does too on a unified account. A resting sell order for the whole
    position means the bot is still on its normal take-profit, whatever the
    ratio says (its balance can differ slightly from ours near the limit).
    """
    if size <= 0 or not balance or balance <= 0 or grid_ratio >= 0 or exposure_limit <= 0:
        return False
    if resting_sell_size >= size * 0.999:
        return False
    return size * entry_price / balance / exposure_limit >= 1 + grid_ratio


def trailing_tp(
    entry_price: float, candles: list[dict], threshold: float, retracement: float
) -> TrailingTp:
    """State of the trailing take-profit, from the candles since the
    position last changed (passivbot restarts its tracking at every fill).
    Trailing starts once the peak is above entry * (1 + threshold), then
    sells once the low since that peak is below peak * (1 - retracement).
    """
    result = TrailingTp(entry_price, entry_price * (1 + threshold))
    peak = low_since_peak = 0.0
    for c in candles:
        if float(c["h"]) > peak:
            peak, low_since_peak = float(c["h"]), float(c["c"])
        else:
            low_since_peak = min(low_since_peak, float(c["l"]))
    if peak > result.start_price:
        result.sell_price = peak * (1 - retracement)
        result.triggered = low_since_peak < result.sell_price
    return result
