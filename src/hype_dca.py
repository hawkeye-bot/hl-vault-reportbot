"""Daily HYPE buy alert: when, and how much. Pure functions, no I/O.

Trading profit is split: a share stays in the perps wallet to grow it, the
rest can be taken out to buy HYPE. The count restarts at every HYPE buy -
with a 50/50 split, taking out $40 means the next $40 needs another $80 of
profit. It follows a price ladder, once a day, at a moment that's opportune
on two counts: HYPE isn't near its daily high, and the perps account isn't
in a meaningful drawdown (ideally flat). The bot only notifies - the buy
itself is placed by hand.
"""

from __future__ import annotations

from dataclasses import dataclass


def tier_amount(price: float, max_price: float, step: float, base_amount: float) -> float:
    """Daily USD amount for `price` on the ladder: `base_amount` within
    `step` below `max_price`, doubling for every further `step` down (e.g.
    $10 at 85-95, $20 at 75-85, $40 at 65-75, ...). 0 at or above `max_price`."""
    if price >= max_price:
        return 0.0
    tier = int((max_price - price) // step)
    return base_amount * 2**tier


def tier_range(price: float, max_price: float, step: float) -> tuple[float, float]:
    """The ladder band `price` is in, e.g. (65, 75)."""
    tier = int((max_price - price) // step)
    top = max_price - tier * step
    return top - step, top


def available(
    profit_since_buy: float, unrealized: float, keep_share: float, cash: float, base: float
) -> float:
    """USDC that can go into HYPE now: the spend share (1 - keep_share) of
    the profit made since the last HYPE buy, after any loss still sitting on
    open positions (an open profit doesn't count until it's taken). Each buy
    resets the count, so whatever isn't taken out stays in the wallet for
    good. `cash` excludes unrealized PnL. Never more than the cash above `base` (the initial investment)."""
    open_loss = min(unrealized, 0.0)
    share = (1 - keep_share) * (profit_since_buy + open_loss)
    return max(0.0, min(share, cash + open_loss - base))


@dataclass
class PerpsCheck:
    ok: bool
    flat: bool
    reason: str  # short status for the alert, e.g. "flat" or "ONDO -$15.96 (-0.10%)"
    blocked: str = ""  # why it isn't ok yet, e.g. "position open, waits until 18:00"


def check_perps(
    positions: list[dict],
    equity: float | None,
    over_extended: bool,
    max_drawdown: float,
    fallback_hour: int,
    hour: int,
) -> PerpsCheck:
    """Whether the perps account is in a good state to take USDC out.
    Flat is always fine. With a position open, only from `fallback_hour`
    on, and only if its unrealized loss is within `max_drawdown` of equity
    and the ladder isn't over-extended (see state_tracker.needs_fast_heartbeat)."""
    open_positions = [
        ap["position"] for ap in positions if float(ap.get("position", {}).get("szi", 0) or 0) != 0
    ]
    if not open_positions:
        return PerpsCheck(True, True, "flat")
    pnl = sum(float(p.get("unrealizedPnl", 0) or 0) for p in open_positions)
    pct = pnl / equity if equity else 0.0
    coins = ", ".join(p["coin"] for p in open_positions)
    sign = "+" if pnl >= 0 else "-"
    reason = f"{coins} {sign}${abs(pnl):,.2f} ({pct * 100:+.2f}%)"
    if over_extended:
        blocked = "position over-extended (no buy orders left)"
    elif pct < -max_drawdown:
        blocked = f"open loss beyond -{max_drawdown * 100:g}%"
    elif hour < fallback_hour:
        blocked = f"position open, waits until {fallback_hour}:00 or flat"
    else:
        blocked = ""
    return PerpsCheck(not blocked, False, reason, blocked)


def below_daily_average(price: float, candles: list[dict]) -> tuple[bool, float, float, float]:
    """Whether `price` is under the average close of the given (24h of
    hourly) candles - i.e. not near the day's high. Also returns that
    average and the range's low and high, for the alert."""
    closes = [float(c["c"]) for c in candles]
    avg = sum(closes) / len(closes)
    low = min(float(c["l"]) for c in candles)
    high = max(float(c["h"]) for c in candles)
    return price < avg, avg, low, high


@dataclass
class Status:
    """Everything the HYPE buy alert and /hype show, with each condition."""

    price: float
    tier: float  # ladder amount for today, 0 at or above the max price
    band: tuple[float, float]
    avg: float
    low: float
    high: float
    perps: PerpsCheck
    bought_today: bool
    profit: float  # realized since the last HYPE buy
    open_loss: float  # <= 0
    last_buy_ms: int
    available: float
    min_order: float
    max_price: float

    @property
    def buy(self) -> float:
        return min(self.tier, self.available)

    @property
    def conditions(self) -> list[tuple[bool, str]]:
        return [
            (self.tier > 0, f"HYPE under ${self.max_price:,.0f}"),
            (self.price < self.avg, "HYPE below its 24h average"),
            (self.perps.ok, "Perps " + ("flat" if self.perps.flat else self.perps.blocked or "within limits")),
            (not self.bought_today, "No HYPE bought yet today"),
            (self.buy >= self.min_order, self._take_out_label()),
        ]

    def _take_out_label(self) -> str:
        """Today's buy (the ladder level, or less when the profit split caps
        it), with the minimum order named when it falls short of that."""
        amount = f"${self.buy:,.0f}" if self.buy == int(self.buy) else f"${self.buy:,.2f}"
        if self.buy < self.min_order:
            return f"{amount} available to take out (min ${self.min_order:,.0f})"
        return f"{amount} available to take out" + ("" if self.buy == self.tier else " (capped)")

    @property
    def ready(self) -> bool:
        return all(ok for ok, _ in self.conditions)
