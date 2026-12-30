"""Tracks vault state between polls and formats fill notifications."""

import html
import math
import time
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class VaultState:
    seen_fill_hashes: set[str] = field(default_factory=set)
    liquidation_warned: bool = False
    sell_coverage_warned: bool = False
    sell_coverage_gap_streak: int = 0
    first_entry_price: dict[str, float] = field(default_factory=dict)
    order_numbers: dict[int, int] = field(default_factory=dict)
    # Mirrors first_entry_price/order_numbers/liquidation_warned/
    # sell_coverage_warned/sell_coverage_gap_streak, but for USER_ADDRESS's
    # own direct perp trading (not through the vault) - a separate trading
    # bot on the same account, tracked independently since it's an
    # unrelated position.
    account_first_entry_price: dict[str, float] = field(default_factory=dict)
    account_order_numbers: dict[int, int] = field(default_factory=dict)
    account_liquidation_warned: bool = False
    account_sell_coverage_warned: bool = False
    account_sell_coverage_gap_streak: int = 0
    single_buy_order_since: dict[str, float] = field(default_factory=dict)
    unstuck_episode_fills: dict[str, list[list[dict]]] = field(default_factory=dict)
    # Mirrors single_buy_order_since/unstuck_episode_fills - this account's
    # own perp trading bot runs the same auto-unstuck mechanism as the
    # vault's, on its own ladder/episodes.
    account_single_buy_order_since: dict[str, float] = field(default_factory=dict)
    account_unstuck_episode_fills: dict[str, list[list[dict]]] = field(default_factory=dict)
    # Running weighted-average-cost accumulator for the user's own HYPE spot
    # holding (see update_cost_basis) - cached in-process across /account
    # calls rather than replaying this depositor's full fill history every
    # time, since that history only grows over time.
    hype_spot_position: float = 0.0
    hype_spot_cost_basis: float = 0.0
    hype_spot_synced_until_ms: int = 0
    # Fill-history cursor for announcing HYPE spot buys (main.py's
    # _announce_hype_buys); set to "now" at startup so old buys aren't replayed.
    last_hype_buy_check_ms: int = 0
    # time.monotonic() of the last weekly performance report attempt
    # (main.py's _maybe_send_weekly_report), to space out retries.
    weekly_report_attempted_at: float = float("-inf")
    # time.monotonic() of the last HYPE buy alert evaluation
    # (main.py's _maybe_alert_hype_buy), to run it every few minutes only.
    hype_dca_checked_at: float = float("-inf")
    # time.monotonic() of the last delisting check (main.py's
    # _maybe_check_delistings), to run it every 15 minutes only.
    delisting_checked_at: float = float("-inf")
    # time.monotonic() of the last danger news check (main.py's
    # _maybe_alert_danger_news), to run it every few minutes only.
    danger_news_checked_at: float = float("-inf")
    # Same for the traded coins without a position (_watchlist_alerts).
    watchlist_checked_at: float = float("-inf")
    # Per coin, the headlines (danger.title_key) Claude last judged and its
    # verdict (ai_news.Verdict), so it's only asked again for a new headline.
    news_judged: dict[str, tuple] = field(default_factory=dict)
    # Consecutive failed AI news checks, the last error, and the kind of
    # problem last reported to the owner ("" = none).
    ai_news_failures: int = 0
    ai_news_error: Exception | None = None
    ai_news_reported: str = ""
    # What /news shows per coin in position: (time.time() of the scan, text).
    # Filled in the background (main.py's _refresh_news), never by /news.
    news_snapshots: dict[str, tuple[float, str]] = field(default_factory=dict)
    # time.monotonic() of the last scan attempt per coin, and its running task.
    news_scanned_at: dict[str, float] = field(default_factory=dict)
    news_refresh_task: object = None
    # Consecutive failed Google News reads, and whether that was reported.
    news_feed_failures: int = 0
    news_feed_reported: bool = False
    # time.monotonic() of the last daily AI login check.
    ai_login_checked_at: float = float("-inf")
    # The running _maybe_alert_danger_news task: it runs beside the poll loop,
    # since an AI answer can take up to a minute.
    danger_news_task: object = None
    # Likewise for _maybe_alert_watchlist_news, whose round over all coins
    # takes minutes and mustn't hold up the check on a large position.
    watchlist_task: object = None
    # Set by /config's "update vault/user address" button to "vault" or
    # "user" while awaiting the next plain-text message as the new address
    # (see main.py's handle_config_reply); None the rest of the time. Also
    # used for the other /config updates ("heartbeat", "heartbeat_fast",
    # "quiet_start", "quiet_end").
    pending_config_update: str | None = None
    # Holds the quiet-hours start value entered in the "quiet_start" step
    # while awaiting the matching "quiet_end" step (see handle_config_reply);
    # None the rest of the time.
    pending_quiet_hours_start: int | None = None
    # Fill-history cursors for the vault and for USER_ADDRESS's own perps -
    # reset to "now" whenever that side is (re)seeded, so re-enabling it or
    # switching addresses never replays fills from before.
    last_fill_time_ms: int = 0
    last_user_fill_time_ms: int = 0
    # True until the poll loop has run the side's startup seeding (first
    # entry prices, order numbers, cursor) for the current settings. Set
    # again whenever a /config change invalidates that seeding (address
    # change) or while the side is disabled, so it's redone fresh, in the
    # poll loop rather than a handler, before the side is next polled.
    vault_needs_seed: bool = True
    perps_needs_seed: bool = True

    def reset_vault(self) -> None:
        """Forget everything vault-side, ready for a fresh seed."""
        self.liquidation_warned = False
        self.sell_coverage_warned = False
        self.sell_coverage_gap_streak = 0
        self.first_entry_price = {}
        self.order_numbers = {}
        self.single_buy_order_since = {}
        self.unstuck_episode_fills = {}
        self.last_fill_time_ms = int(time.time() * 1000)

    def reset_perps(self) -> None:
        """Forget everything perps-side, ready for a fresh seed."""
        self.account_liquidation_warned = False
        self.account_sell_coverage_warned = False
        self.account_sell_coverage_gap_streak = 0
        self.account_first_entry_price = {}
        self.account_order_numbers = {}
        self.account_single_buy_order_since = {}
        self.account_unstuck_episode_fills = {}
        self.last_user_fill_time_ms = int(time.time() * 1000)

    def reset_hype_spot(self) -> None:
        """Drop the HYPE cost-basis cache (it belongs to the old user
        address), so the next /account rebuilds it from full history."""
        self.hype_spot_position = 0.0
        self.hype_spot_cost_basis = 0.0
        self.hype_spot_synced_until_ms = 0


def _pair(coin: str) -> str:
    return f"{coin}USDC"


# Hyperliquid perp prices allow at most 5 significant figures and at most
# 6 - szDecimals decimal places.
_PERP_MAX_DECIMALS = 6
_MAX_SIG_FIGS = 5

# coin -> number of decimals its price is quoted in on the exchange, set by
# main.py (set_price_decimals) from the exchange's meta. The one piece of
# module state here: it's reference data, read by _format_price so every
# format_* function doesn't need a decimals map threaded through it.
_price_decimals: dict[str, int] = {}


def price_decimals(sz_decimals: int, ref_price: float) -> int:
    """Decimal places a perp coin's price is quoted in, from its szDecimals
    and a current price: the tighter of the 5-significant-figure limit at
    that price and the 6 - szDecimals cap. Fixed per coin from one reference
    price (rather than recomputed per value), so every price of a coin in a
    table has the same number of decimals - e.g. ONDO at ~$0.18 is 5.
    """
    cap = max(_PERP_MAX_DECIMALS - sz_decimals, 0)
    if ref_price <= 0:
        return cap
    int_digits = math.floor(math.log10(ref_price)) + 1
    return max(0, min(cap, _MAX_SIG_FIGS - int_digits))


def set_price_decimals(decimals_by_coin: dict[str, int]) -> None:
    _price_decimals.clear()
    _price_decimals.update(decimals_by_coin)


def _format_price(price: float, coin: str | None = None) -> str:
    """Show a market price at the coin's exchange precision (trailing zeros
    kept, so 0.1836 shows as 0.18360 next to 0.18401). Without a known coin,
    full precision without rounding away small-token decimals.
    """
    decimals = _price_decimals.get(coin) if coin else None
    if decimals is not None:
        return f"{price:,.{decimals}f}"
    if price == 0:
        return "0"
    if abs(price) >= 1:
        return f"{price:,.2f}"
    return f"{price:.10f}".rstrip("0").rstrip(".")


def _fraction(vault_value: float | None, equity: float | None) -> float | None:
    """This user's share of the vault (their equity / total vault value)."""
    if not vault_value or equity is None:
        return None
    return equity / vault_value


def format_table(rows: list[tuple[str, str]], section_breaks: set[int] | None = None) -> str:
    """Render label/value rows as a monospace table (Telegram can't bold text
    inside a <pre> block, so this trades bold labels for column alignment).

    `section_breaks` is a set of row indices before which a horizontal rule
    is inserted, to visually group related rows (e.g. staking vs. vault vs.
    earn in format_account_summary) without splitting into separate tables -
    which would each compute their own label width and end up misaligned
    with each other.
    """
    label_width = max(len(label) for label, _ in rows)
    width = max(label_width + 1 + len(value) for label, value in rows)
    section_breaks = section_breaks or set()
    lines = []
    for i, (label, value) in enumerate(rows):
        if i in section_breaks:
            lines.append("-" * width)
        lines.append(f"{label.ljust(label_width)} {value}")
    return f"<pre>{chr(10).join(lines)}</pre>"


def format_grid(
    headers: list[str], rows: list[list[str]], footer: list[str] | None = None
) -> str:
    """Render a multi-column monospace table with a header row, for listing
    several items (as opposed to format_table's one label/value per row).

    `footer`, if given, is one extra row (e.g. a totals line) appended after
    its own separator, so it reads as a summary of the rows above rather
    than one more item in the list. Column widths account for it too, so it
    doesn't get clipped or misaligned if it's wider than every data row.
    """
    all_rows = rows + ([footer] if footer else [])
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in all_rows)) if all_rows else len(headers[i])
        for i in range(len(headers))
    ]

    def fmt(cells: list[str]) -> str:
        return "  ".join(c.ljust(w) for c, w in zip(cells, widths))

    lines = [fmt(headers), fmt(["-" * w for w in widths])]
    lines.extend(fmt(r) for r in rows)
    if footer:
        lines.append(fmt(["-" * w for w in widths]))
        lines.append(fmt(footer))
    return f"<pre>{chr(10).join(lines)}</pre>"


def position_after_fills(fills: list[dict]) -> float:
    """The signed position size after this list of chronological fills."""
    last = fills[-1]
    last_sz = float(last.get("sz", 0) or 0)
    start = float(last.get("startPosition", 0) or 0)
    return start + last_sz if last.get("side") == "B" else start - last_sz


def find_position_open_price(fills: list[dict], coin: str) -> float | None:
    """Find the price of the fill that most recently opened `coin`'s position
    from flat, using historical fill data (each fill records its own
    startPosition) rather than relying on having watched it happen live -
    important if the bot was offline when the position last opened.
    """
    coin_fills = sorted(
        (f for f in fills if f.get("coin") == coin), key=lambda f: f.get("time", 0)
    )
    opens = [
        f
        for f in coin_fills
        if f.get("side") == "B" and float(f.get("startPosition", 0) or 0) == 0
    ]
    return float(opens[-1]["px"]) if opens else None


def fills_since_position_opened(fills: list[dict], coin: str) -> list[dict]:
    """This coin's fills, chronological, from the point its current position
    was last opened from flat onward - same boundary as
    find_position_open_price. A coin's position can close and reopen more
    than once within a chart's lookback window, so raw `fills` alone would
    include fills from an earlier, already-closed cycle - this scopes them
    to the position that's actually still open, e.g. for the chart's "bought
    here" markers.
    """
    coin_fills = sorted(
        (f for f in fills if f.get("coin") == coin), key=lambda f: f.get("time", 0)
    )
    open_indices = [
        i
        for i, f in enumerate(coin_fills)
        if f.get("side") == "B" and float(f.get("startPosition", 0) or 0) == 0
    ]
    return coin_fills[open_indices[-1] :] if open_indices else coin_fills


def update_cost_basis(
    position: float, cost_basis: float, fills: list[dict]
) -> tuple[float, float]:
    """Apply `fills` (any order - sorted here by time) to a running
    weighted-average-cost accumulator: a buy adds to both position and cost
    basis; a sell removes proportionally from cost basis (weighted-average
    method - a sell doesn't change the average cost of what's left, it just
    scales both down together) and, if it empties the position, resets cost
    basis to 0 so the next buy starts a fresh average instead of carrying
    over floating-point dust. Designed to be called incrementally (only
    new fills since the last call) so a growing fill history doesn't have
    to be replayed from scratch every time - see VaultState's
    hype_spot_* fields and main.py's _update_hype_avg_buy_price.
    """
    for f in sorted(fills, key=lambda f: f.get("time", 0)):
        sz = float(f.get("sz", 0) or 0)
        px = float(f.get("px", 0) or 0)
        if f.get("side") == "B":
            position += sz
            cost_basis += sz * px
        else:
            if position > 0:
                cost_basis -= cost_basis * min(sz / position, 1.0)
            position -= sz
            if position <= 1e-9:
                position = 0.0
                cost_basis = 0.0
    return position, cost_basis


def historical_order_sizes(fills: list[dict], coin: str) -> list[float]:
    """Chronological sizes (summed per order id, so a partially-filled order
    counts once) of every buy order that filled for `coin` since its
    position was last opened from flat - same "since last flat" boundary as
    find_position_open_price. Used to calibrate a DCA ladder's size pattern
    for numbering currently-open orders, including rungs that already
    filled before the bot ever saw them (e.g. the very first rung, which
    can fill before the bot's first poll after a restart).
    """
    coin_fills = sorted(
        (f for f in fills if f.get("coin") == coin and f.get("side") == "B"),
        key=lambda f: f.get("time", 0),
    )
    open_indices = [
        i for i, f in enumerate(coin_fills) if float(f.get("startPosition", 0) or 0) == 0
    ]
    if not open_indices:
        return []
    since_open = coin_fills[open_indices[-1] :]

    sizes: dict[int, float] = {}
    order_seq: list[int] = []
    for f in since_open:
        oid = f.get("oid")
        if oid not in sizes:
            sizes[oid] = 0.0
            order_seq.append(oid)
        sizes[oid] += float(f.get("sz", 0) or 0)
    return [sizes[oid] for oid in order_seq]


def group_fills_by_order(fills: list[dict]) -> list[list[dict]]:
    """Group fills (already time-sorted) by order id, preserving first-seen order."""
    groups: dict[int, list[dict]] = {}
    order: list[int] = []
    for f in fills:
        oid = f.get("oid")
        if oid not in groups:
            groups[oid] = []
            order.append(oid)
        groups[oid].append(f)
    return [groups[oid] for oid in order]


def find_sell_coverage_gap(
    positions: list[dict], orders: list[dict], tolerance: float = 0.001
) -> dict | None:
    """Find a long position whose resting sell orders don't add up to its full
    size (e.g. a DCA fill grew the position but the old sell order was never
    resized). Returns details for the first gap found, or None if every long
    position is fully covered. Short positions aren't checked since this vault
    only takes long positions.
    """
    sell_size_by_coin: dict[str, float] = {}
    for o in orders:
        if o.get("side") == "A":
            coin = o.get("coin")
            sell_size_by_coin[coin] = sell_size_by_coin.get(coin, 0.0) + float(o.get("sz", 0) or 0)

    for ap in positions:
        pos = ap.get("position", {})
        coin = pos.get("coin")
        size = float(pos.get("szi", 0) or 0)
        if not coin or size <= 0:
            continue
        sell_size = sell_size_by_coin.get(coin, 0.0)
        if abs(sell_size - size) > max(size * tolerance, 1e-9):
            position_value = float(pos.get("positionValue", 0) or 0)
            price = position_value / size
            return {
                "coin": coin,
                "position_value": position_value,
                "sell_value": sell_size * price,
            }
    return None


def buy_order_counts(orders: list[dict]) -> dict[str, int]:
    """Count of resting (non-reduce-only) buy orders per coin."""
    counts: dict[str, int] = {}
    for o in orders:
        if o.get("side") == "B" and not o.get("reduceOnly"):
            coin = o.get("coin")
            counts[coin] = counts.get(coin, 0) + 1
    return counts


def needs_fast_heartbeat(
    asset_positions: list[dict], orders: list[dict], exposure_base: float | None
) -> bool:
    """True if any open position has run its DCA ladder dry (no resting
    non-reduce-only buy orders left at all) *and* its exposure is above 100%
    of `exposure_base` (the whole vault's value for the vault, account equity
    for perps) - so the poll loop can switch to a faster heartbeat while
    that's the case. Only coins with an open position count: a flat coin's
    lone re-entry order isn't a ladder running out.
    """
    if not exposure_base:
        return False
    counts = buy_order_counts(orders)
    for ap in asset_positions:
        pos = ap.get("position", {})
        coin = pos.get("coin")
        if not coin or float(pos.get("szi", 0) or 0) == 0:
            continue
        notional = float(pos.get("positionValue", 0) or 0)
        if counts.get(coin, 0) == 0 and notional / exposure_base > 1.0:
            return True
    return False


def trailing_tp_row(tp, coin: str) -> tuple[str, str]:
    """The one table row for a trailing take-profit (src/trailing.py's
    TrailingTp): the price it starts trailing at, or once it has started,
    the price a drop to which makes it sell. The % is the distance from the
    position's average entry price.
    """
    if tp.triggered:
        return ("Trail sell", "Triggered")
    label, price = (
        ("Trail start", tp.start_price)
        if tp.sell_price is None
        else ("Trail sell", tp.sell_price)
    )
    distance = f" ({(price / tp.entry_price - 1) * 100:+.2f}%)" if tp.entry_price else ""
    return (label, f"${_format_price(price, coin)}{distance}")


def format_sell_coverage_gap(gap: dict, trailing_row: tuple[str, str] | None = None) -> str:
    rows = [
        ("Symbol", _pair(gap["coin"])),
        ("Position value", f"${gap['position_value']:,.2f}"),
        ("Sell orders value", f"${gap['sell_value']:,.2f}"),
    ]
    if trailing_row:
        rows.append(trailing_row)
    return format_table(rows)


def is_loss_realizing_sell(fills: list[dict]) -> bool:
    """True if this fill group is a sell that realized a net loss - never a
    normal take-profit for a strategy whose closes only fire above a profit
    threshold, so it's the on-chain signature of a loss-cutting mechanism
    (e.g. passivbot's auto-unstuck) rather than an ordinary close.
    """
    if fills[0].get("side") == "B":
        return False
    return sum(float(f.get("closedPnl") or 0) for f in fills) < 0


def format_fill(
    fills: list[dict],
    vault_value: float | None,
    equity: float | None,
    entry_price: float | None = None,
    first_entry_price: float | None = None,
    stuck_hours: float | None = None,
    source: str | None = None,
    trailing_row: tuple[str, str] | None = None,
) -> str:
    """Format one or more partial fills of the same order as a single message.

    `source`, if given (e.g. "Vault"/"Perps"), is prepended to the bold
    header - this function is shared by the vault's passivbot-driven fills
    and USER_ADDRESS's own direct perp trading, which are otherwise
    unrelated positions reported in separate messages, so the header is the
    one place that needs to say which this is.

    Exposure % is relative to the whole vault; the dollar PnL is scaled down to
    this user's share of it, since the vault pools multiple followers.

    Buys report exposure added/now plus Distance (from the price that first
    opened the position, not the blended average, which shifts with every
    DCA) and a fill count. Sells instead report either that the
    position was closed (plus the resulting equity)
    or, for a partial sell, the exposure still remaining - "exposure added"
    reads oddly negative for a sell - and omit Distance/Fills as noise once
    a position is being unwound.

    A sell that realizes a loss is never a normal take-profit for this
    strategy (it only closes above its threshold), so it's flagged in the
    header and, if `stuck_hours` is passed (how long the coin's buy ladder
    had been down to its last resting rung beforehand - see
    VaultState.single_buy_order_since), that context is shown too: this is
    the on-chain signature of passivbot's auto-unstuck mechanism realizing a
    loss on an over-extended position rather than an ordinary close.
    """
    first, last = fills[0], fills[-1]
    coin = first.get("coin", "?")
    is_buy = first.get("side") == "B"
    action = "Buy" if is_buy else "Sell"

    total_sz = sum(float(f.get("sz", 0)) for f in fills)
    vwap = (
        sum(float(f.get("px", 0)) * float(f.get("sz", 0)) for f in fills) / total_sz
        if total_sz
        else 0
    )

    start_pos = float(first.get("startPosition", 0))
    end_pos = position_after_fills(fills)
    closed = not is_buy and end_pos == 0

    fraction = _fraction(vault_value, equity)
    raw_pnl = sum(float(f.get("closedPnl") or 0) for f in fills)
    is_loss = is_loss_realizing_sell(fills)

    rows = []
    if fraction is not None:
        pnl = raw_pnl * fraction
        if abs(pnl) > 1e-9:
            sign = "+" if pnl >= 0 else "-"
            pct_str = f" ({pnl / equity * 100:+.2f}%)" if equity else ""
            rows.append(("PnL", f"{sign}${abs(pnl):,.2f}{pct_str}"))
    if is_loss and stuck_hours:
        rows.append(("Stuck", f"{stuck_hours:.1f}h before this"))

    if is_buy:
        if vault_value:
            before_pct = abs(start_pos) * vwap / vault_value * 100
            after_pct = abs(end_pos) * vwap / vault_value * 100

            added_str = f"{after_pct - before_pct:+.2f}%"
            now_str = f"{after_pct:.2f}%"
            if fraction is not None:
                before_value = abs(start_pos) * vwap * fraction
                after_value = abs(end_pos) * vwap * fraction
                added_value = after_value - before_value
                added_sign = "+" if added_value >= 0 else "-"
                added_str += f" ({added_sign}${abs(added_value):,.2f})"
                now_str += f" (${after_value:,.2f})"

            rows.append(("Exposure added", added_str))
            rows.append(("Exposure now", now_str))
    elif closed:
        rows.append(("Position", "Closed"))
    elif vault_value:
        after_pct = abs(end_pos) * vwap / vault_value * 100
        now_str = f"{after_pct:.2f}%"
        if fraction is not None:
            after_value = abs(end_pos) * vwap * fraction
            now_str += f" (${after_value:,.2f})"
        rows.append(("Exposure remaining", now_str))

    if closed and equity is not None:
        rows.append(("Equity", f"${equity:,.2f}"))

    rows.append(("Symbol", f"{_pair(coin)} {action}"))
    rows.append(("Price", f"${_format_price(vwap, coin)}"))
    if entry_price:
        rows.append(("Entry price", f"${_format_price(entry_price, coin)}"))
    if trailing_row:
        rows.append(trailing_row)

    if is_buy:
        if first_entry_price:
            rows.append(
                ("Distance", f"{(vwap - first_entry_price) / first_entry_price * 100:+.2f}%")
            )
        if len(fills) > 1:
            rows.append(("Fills", str(len(fills))))

    table = format_table(rows)
    if is_buy:
        header = "Buy order filled"
    elif is_loss:
        header = "Sell order filled (loss)"
    else:
        header = "Sell order filled"
    if source:
        header = f"{source} — {header}"
    return f"<b>{header}</b>\n{table}"


def _hype_fee(fills: list[dict], token: str) -> float:
    return sum(float(f.get("fee", 0) or 0) for f in fills if f.get("feeToken") == token)


def hype_buy_usdc_spent(fills: list[dict]) -> float:
    """USDC paid for one HYPE buy order's fills: the order's cost, plus its
    fee if that was charged in USDC (a spot buy's fee normally comes out of
    the HYPE received instead, see format_hype_buy)."""
    cost = sum(float(f.get("px", 0) or 0) * float(f.get("sz", 0) or 0) for f in fills)
    return cost + _hype_fee(fills, "USDC")


def _format_token_amount(amount: float) -> str:
    """Up to 8 decimals (a fee can be a few hundred-thousandths), trailing
    zeros dropped but at least 2 kept."""
    whole, _, frac = f"{amount:,.8f}".partition(".")
    frac = frac.rstrip("0").ljust(2, "0")
    return f"{whole}.{frac}"


def format_hype_buy(fills: list[dict], usdc_after: float | None = None) -> str:
    """Announcement for a HYPE spot buy on USER_ADDRESS (one order's fills).
    USDC is periodically swapped into HYPE to be staked, which takes it out
    of the equity figures the other messages show - this says so explicitly,
    so the drop isn't read as a trading loss. `usdc_after` is the spot USDC
    balance right after this order; "before" is that plus what it cost.

    "Bought" is the order size; a spot buy's fee is taken out of the HYPE
    received, so "Received" (bought minus the HYPE fee) is what actually
    lands in the wallet. Price is per HYPE ordered, before fees.
    """
    total_sz = sum(float(f.get("sz", 0) or 0) for f in fills)
    cost = sum(float(f.get("px", 0) or 0) * float(f.get("sz", 0) or 0) for f in fills)
    vwap = cost / total_sz if total_sz else 0
    hype_fee = _hype_fee(fills, "HYPE")
    spent = hype_buy_usdc_spent(fills)
    rows = [("Bought", f"{_format_token_amount(total_sz)} HYPE")]
    if hype_fee:
        rows.append(("Fee", f"{_format_token_amount(hype_fee)} HYPE"))
        rows.append(("Received", f"{_format_token_amount(total_sz - hype_fee)} HYPE"))
    rows.append(("Price", f"${_format_price(vwap, 'HYPE')}"))
    rows.append(("USDC spent", f"${spent:,.2f}"))
    if usdc_after is not None:
        rows.append(("USDC before", f"${usdc_after + spent:,.2f}"))
        rows.append(("USDC after", f"${usdc_after:,.2f}"))
    return (
        "<b>HYPE bought for staking</b>\n"
        f"{format_table(rows)}"
    )


def format_hype_buy_alert(status, keep_share: float) -> str:
    """The HYPE buy message, from a hype_dca.Status - the same for the daily
    alert (main.py's _maybe_alert_hype_buy) and the /hype reply. Leads with
    today's buy - always the full ladder amount, never less when the profit
    split (`status.available`) doesn't cover it - then whether now is a
    good moment and which conditions hold, then the detail: the ladder, the
    timing context and the profit made since the last HYPE buy, less any
    open loss. The split
    figures themselves aren't shown (asked for: not relevant), except in the
    checklist when they fall short. `keep_share` is unused since then."""
    s = status
    since = datetime.fromtimestamp(s.last_buy_ms / 1000)
    lo, hi = s.band
    net = s.profit + s.open_loss
    rows = [
        ("Price", f"${_format_price(s.price, 'HYPE')}"),
        ("Ladder", f"${lo:,.0f}-{hi:,.0f}: ${s.tier:,.0f}/day" if s.tier else f"none at ${s.max_price:,.0f}+"),
        ("24h avg", f"${_format_price(s.avg, 'HYPE')}"),
        ("24h range", f"${_format_price(s.low, 'HYPE')}-{_format_price(s.high, 'HYPE')}"),
        ("Perps", s.perps.reason),
        ("Last buy", f"{since.day} {since:%b %H:%M}"),
        # Realized since the last HYPE buy, minus any loss still open (an
        # open profit isn't counted until taken) - the base the buy is split
        # from (hype_dca.available).
        ("Profit since", f"{'-' if net < 0 else ''}${abs(net):,.2f}"),
    ]
    # One title combining the day's buy (the ladder amount) with whether to
    # act on it now, so the message can't say two conflicting things.
    if not s.tier:
        title = "No HYPE buy today"
    elif s.ready:
        title = f"Buy ${s.tier:,.0f} HYPE now"
    else:
        title = f"Wait: ${s.tier:,.0f} HYPE today"
    checks = "\n".join(f"{'✅' if ok else '❌'} {label}" for ok, label in s.conditions)
    return (
        f"<b>{title}</b>\n{checks}\n"
        f"{format_table(rows)}"
    )


def _exposure_rows(coin: str, positions: list[dict], orders: list[dict]) -> list[tuple[str, str]]:
    rows = []
    for ap in positions:
        pos = ap.get("position", {})
        if pos.get("coin") == coin and float(pos.get("szi", 0) or 0):
            pnl = float(pos.get("unrealizedPnl", 0) or 0)
            side = "Long" if float(pos["szi"]) > 0 else "Short"
            rows.append(("Position", f"{side} ${float(pos.get('positionValue', 0) or 0):,.2f}"))
            rows.append(("PnL", f"{'+' if pnl >= 0 else '-'}${abs(pnl):,.2f}"))
    if not rows:
        rows.append(("Position", "none"))
    rows.append(("Open orders", str(sum(1 for o in orders if o.get("coin") == coin))))
    return rows


def format_delisting_alert(
    coin: str, kind: str, positions: list[dict], orders: list[dict], match=None, change=None
) -> str:
    """Alert that a coin the trading bot has traded could get delisted
    (main.py's _delisting_alerts), so it can be taken out of the bot's coin
    list in time: a delisting announcement or vote (`match`, kind "delist"),
    a leverage cut announced (`match`, kind "leverage") or seen in the API
    (`change`, kind "leverage"), or the market delisted (`change`, kind
    "delisted"). The bot's current exposure to the coin comes last."""
    if kind == "delisted":
        title = f"🚨 {coin} has been delisted on Hyperliquid"
        advice = f"Remove {coin} from the bot's coin list."
    elif kind == "delist":
        title = f"🚨 Delisting announced: {coin}"
        advice = (
            f"Consider removing {coin} from the bot's coin list now. If validators vote "
            "to delist, positions are settled and open orders canceled."
        )
    else:
        cut = f" {change.old}x → {change.new}x" if change else ""
        title = f"⚠️ Max leverage cut: {coin}{cut}"
        advice = (
            "Hyperliquid cuts leverage on coins its delisting criteria rate poorly - often "
            f"a step before a delisting vote. Consider removing {coin} from the bot's coin list."
        )
    text = f"<b>{html.escape(title)}</b>\n{html.escape(advice)}"
    if match is not None:
        text += f"\n<blockquote>{html.escape(match.post.text[:800])}</blockquote>\n{match.post.url}"
    return text + f"\n{format_table(_exposure_rows(coin, positions, orders))}"


def format_delisting_overview(title: str, rows: list[tuple[str, int | None, list]]) -> str:
    """Every warning sign for each coin (main.py's _delisting_overview):
    rows are (coin, current max leverage, delisting.Note list). Coins with
    signs first, each sign on its own line with a link where there's a
    source; the rest summed up on one line."""
    flagged = [r for r in rows if r[2]]
    clean = [coin for coin, _, notes in rows if not notes]
    lines = [f"<b>{html.escape(title)}</b>"]
    if flagged:
        lines.append("")
        for coin, lev, notes in flagged:
            lines.append(f"⚠️ <b>{html.escape(coin)}</b>" + (f" ({lev}x max)" if lev else ""))
            for n in notes:
                text = html.escape(n.text)
                lines.append(f"   • <a href=\"{html.escape(n.url)}\">{text}</a>" if n.url else f"   • {text}")
    if clean:
        lines.append("")
        lines.append(f"✅ No warning signs: {html.escape(', '.join(clean))}")
    return "\n".join(lines)


NEWS_TITLE_MAX_CHARS = 200


def format_coin_news(coin: str, news, max_items: int) -> str:
    """/news: the latest headlines of one coin (src/news.py's CoinNews, None
    if CryptoPanic doesn't know it), each with when it was posted (local
    time) and linked to its CryptoPanic page."""
    if news is None:
        return f"<b>{html.escape(coin)} news</b>\nCryptoPanic has no page for this coin."
    lines = [f"<b>{html.escape(news.name or coin)} news</b>"]
    if not news.headlines:
        lines.append("No messages in the last 7 days.")
    for h in news.headlines[:max_items]:
        title = h.title
        if len(title) > NEWS_TITLE_MAX_CHARS:
            title = title[: NEWS_TITLE_MAX_CHARS - 1].rstrip() + "…"
        posted = h.time.astimezone()
        lines.append(
            f"\n<i>{posted.day} {posted:%b %Y, %H:%M}</i>\n"
            f'<a href="{html.escape(h.url)}">{html.escape(title)}</a>'
        )
    return "\n".join(lines)


def format_danger_headlines(found: list, max_items: int) -> str:
    """Headlines as (article, reason) pairs, newest first, each with its time
    (local), outlet and what the keyword filter flagged it for, if anything."""
    lines = []
    for a, reason in found[:max_items]:
        posted = a.time.astimezone()
        lines.append(
            f"\n<i>{posted.day} {posted:%b, %H:%M} · {html.escape(a.source)}{f" · {html.escape(reason)}" if reason else ""}</i>\n"
            f'<a href="{html.escape(a.url)}">{html.escape(a.title[:NEWS_TITLE_MAX_CHARS])}</a>'
        )
    if len(found) > max_items:
        lines.append(f"\n…and {len(found) - max_items} more")
    return "\n".join(lines)


def format_danger_alert(
    coin: str,
    side: str,
    exposure: float,
    found: list,
    max_items: int,
    positions: list[dict],
    orders: list[dict],
    ai_reason: str | None = None,
) -> str:
    """Active warning: the news reports something that could sink the coin for
    good while a position this large is open in it. `ai_reason` is Claude's
    explanation; None if the keyword filter raised it."""
    why = (
        f"{html.escape(ai_reason)}\n\n<i>AI judgement of the headlines, it can be wrong.</i>"
        if ai_reason
        else "Several outlets report trouble (keyword filter, the AI check wasn't available)."
    )
    rows = [("Exposure", f"{exposure:.1%}"), *_exposure_rows(coin, positions, orders)]
    return (
        f"<b>🚨 {html.escape(coin)}: something may be wrong</b>\n"
        f"{why}\nThe {side} position is large: check whether to step in.\n"
        f"{format_danger_headlines(found, max_items)}\n\n{format_table(rows)}"
    )


def format_watchlist_alert(coin: str, found: list, max_items: int, ai_reason: str | None = None) -> str:
    """Early warning: dangerous news about a coin the bot trades but has no
    position in, so it can be taken off the bot's coin list in time."""
    why = (
        f"{html.escape(ai_reason)}\n\n<i>AI judgement of the headlines, it can be wrong.</i>"
        if ai_reason
        else "Several outlets report trouble (keyword filter, the AI check wasn't available)."
    )
    return (
        f"<b>⚠️ Dangerous news: {html.escape(coin)}</b>\n{why}\n"
        f"The bot has no position in {html.escape(coin)} now: consider removing it from the bot's "
        f"coin list before it opens one.\n{format_danger_headlines(found, max_items)}"
    )


UNSTUCK_EPISODE_MAX_ROWS = 6


def format_unstuck_episode(episode: list[list[dict]], max_rows: int = UNSTUCK_EPISODE_MAX_ROWS) -> str:
    """"Since unstuck began" section: a heading plus a table of the most
    recent fill groups for a coin since its first loss-realizing sell (see
    is_loss_realizing_sell), for context on how the episode played out -
    e.g. whether it was one trim followed by a normal profitable close, or a
    longer string of reductions.

    Only the last `max_rows` groups are listed (the heading says how many of
    how many), with a Total footer of the realized PnL across the whole
    episode: an unstuck episode can run for many hours and dozens of fills,
    and listing them all pushed fill messages past Telegram's 1024-char photo
    caption limit, so every fill message failed to send.
    """
    rows = []
    total_pnl = 0.0
    for group in episode:
        first = group[0]
        side = "Buy" if first.get("side") == "B" else "Sell"
        total_sz = sum(float(f.get("sz", 0)) for f in group)
        vwap = (
            sum(float(f.get("px", 0)) * float(f.get("sz", 0)) for f in group) / total_sz
            if total_sz
            else 0
        )
        pnl = sum(float(f.get("closedPnl") or 0) for f in group)
        total_pnl += pnl
        when = datetime.fromtimestamp(first.get("time", 0) / 1000).strftime(
            "%H:%M"
        )
        rows.append([when, side, f"${_format_price(vwap, first.get('coin'))}", _format_price(total_sz), _signed_usd(pnl)])
    heading = "<b>Since unstuck began</b>"
    if len(rows) > max_rows:
        heading = f"<b>Since unstuck began</b> (last {max_rows} of {len(rows)})"
        rows = rows[-max_rows:]
    footer = ["Total", "", "", "", _signed_usd(total_pnl)]
    return f"{heading}\n{format_grid(['Time', 'Side', 'Price', 'Size', 'PnL'], rows, footer)}"


def _signed_usd(amount: float) -> str:
    """"+$1.23" / "-$1.23", or blank for zero (a buy realizes no PnL)."""
    return f"{'+' if amount >= 0 else '-'}${abs(amount):,.2f}" if amount else ""


def format_account_summary(
    portfolio: list,
    staked_hype: float | None = None,
    staked_value: float | None = None,
    vault_equity: float | None = None,
    earn_value: float | None = None,
    spot_balances: list[dict] | None = None,
    spot_prices: dict[str, float] | None = None,
    spot_min_value: float = 3.0,
    hype_price: float | None = None,
    vault_all_time_pnl: float | None = None,
    btc_price: float | None = None,
    eur_rate: float | None = None,
    hype_avg_buy_price: float | None = None,
) -> str:
    """Render an account-wide summary: current account equity (plus its EUR
    equivalent just below, if `eur_rate` is available), amount staked (in
    HYPE, its equity, then HYPE's current price, this depositor's average
    HYPE spot buy price, and BTC's current price below), this depositor's
    equity and cumulative all-time profit in the
    vault the rest of the bot watches, net value in Hyperliquid's lending
    ("Earn") product, non-dust spot balances (just their $ value, one row
    per coin), then PnL per period (day/week/month/allTime - no volume,
    that's not the point here - with the all-time PnL's EUR equivalent
    shown just below it, same `eur_rate` treatment as account equity).
    `portfolio` is the raw list of (period, data) tuples from
    HyperliquidClient.get_portfolio. Only the combined (spot+perp+vault)
    periods are shown - the "perpX" variants are skipped since this account
    trades through a vault rather than directly on its
    own perp book, so they'd read as ~$0 and just be noise.
    """
    periods = {period: data for period, data in portfolio}
    period_labels = [("day", "Day"), ("week", "Week"), ("month", "Month"), ("allTime", "All time")]

    latest = periods.get("day") or periods.get("allTime") or {}
    latest_history = latest.get("accountValueHistory") or []
    account_value = float(latest_history[-1][1]) if latest_history else None

    # Built as separate groups (account, staking, vault, earn, spot) rather
    # than one flat list, so a rule can be drawn between them below - only
    # between groups that actually have rows, so e.g. no stray rule shows up
    # when there are no spot holdings to separate from Earn.
    account_rows = []
    if account_value is not None:
        account_rows.append(("Account equity", f"${account_value:,.2f}"))
        if eur_rate is not None:
            account_rows.append(("", f"€{account_value * eur_rate:,.2f}"))

    staking_rows = []
    if staked_hype is not None:
        staking_rows.append(("Staked", f"{staked_hype:,.2f} HYPE"))
    if staked_value is not None:
        staking_rows.append(("Staked equity", f"${staked_value:,.2f}"))
    if hype_price is not None:
        staking_rows.append(("HYPE price", f"${_format_price(hype_price, 'HYPE')}"))
    if hype_avg_buy_price is not None:
        staking_rows.append(("HYPE avg buy", f"${_format_price(hype_avg_buy_price, 'HYPE')}"))
    if btc_price is not None:
        staking_rows.append(("BTC price", f"${_format_price(btc_price, 'BTC')}"))

    vault_rows = []
    if vault_equity is not None:
        vault_rows.append(("Vault equity", f"${vault_equity:,.2f}"))
    if vault_all_time_pnl is not None:
        sign = "+" if vault_all_time_pnl >= 0 else "-"
        vault_rows.append(("Vault profit", f"{sign}${abs(vault_all_time_pnl):,.2f}"))

    earn_rows = []
    if earn_value is not None:
        earn_rows.append(("Earn", f"${earn_value:,.2f}"))

    # Dust and untradeable/no-price tokens are dropped so a wallet with
    # many near-zero balances doesn't clutter the summary; the rest are
    # sorted by value, highest first.
    spot_prices = spot_prices or {}
    spot_holdings = []
    for b in spot_balances or []:
        coin = b.get("coin")
        total = float(b.get("total", 0) or 0)
        price = spot_prices.get(coin)
        if not coin or total <= 0 or price is None:
            continue
        value = total * price
        if value < spot_min_value:
            continue
        spot_holdings.append((coin, value))
    spot_holdings.sort(key=lambda h: -h[1])
    spot_rows = [(coin, f"${value:,.2f}") for coin, value in spot_holdings]

    header_rows = []
    section_breaks = set()
    for section in (account_rows, staking_rows, vault_rows, earn_rows, spot_rows):
        if not section:
            continue
        if header_rows:
            section_breaks.add(len(header_rows))
        header_rows.extend(section)

    header = format_table(header_rows, section_breaks) if header_rows else ""

    grid_rows = []
    for key, label in period_labels:
        data = periods.get(key)
        pnl_history = (data or {}).get("pnlHistory") or []
        if not pnl_history:
            continue
        pnl = float(pnl_history[-1][1])
        value_history = data.get("accountValueHistory") or []
        start_value = float(value_history[0][1]) if value_history else 0
        pct_str = f" ({pnl / start_value * 100:+.2f}%)" if start_value > 1e-9 else ""
        sign = "+" if pnl >= 0 else "-"
        grid_rows.append([label, f"{sign}${abs(pnl):,.2f}{pct_str}"])
        # All-time PnL also gets its EUR equivalent right below, as an
        # unlabeled row - same treatment as Account equity's EUR row above.
        if key == "allTime" and eur_rate is not None:
            eur_sign = "+" if pnl >= 0 else "-"
            grid_rows.append(["", f"{eur_sign}€{abs(pnl) * eur_rate:,.2f}"])
    grid = format_grid(["Period", "PnL"], grid_rows) if grid_rows else ""

    return "\n\n".join(part for part in (header, grid) if part)


def format_position_status(
    asset_positions: list[dict],
    vault_value: float | None,
    equity: float | None,
    sell_price_by_coin: dict[str, float] | None = None,
    pending_entry_coin: str | None = None,
) -> str:
    """List open positions: exposure % is relative to the whole vault, dollar
    value, PnL, and funding are scaled down to this user's share of it.
    Funding is cumulative since the position was last opened from flat, same
    scope as the entry price it's shown alongside. The API's cumFunding is a
    cost accumulator (positive = paid), the opposite of PnL's sign
    convention, so it's negated here to display like PnL (positive = gained).

    "Vault equity" (right below Exposure) is `vault_value` itself (the
    whole vault's total value, pooling every follower's capital) - not to
    be confused with "Equity" above it, which is just this depositor's own
    scaled share. Confusingly, /account has its own "Vault equity" row
    that's a *different* figure - this depositor's share (see main.py's
    _user_equity), not the vault total shown here - the same label means
    something different depending on which message it's in.

    With no open position at all, the flat fallback below normally leaves
    Symbol blank - but a coin can be flat and still have a single resting
    re-entry order on the exchange (passivbot places one the moment a
    position closes; see main.py's _pending_entry_coin). `pending_entry_coin`
    fills that Symbol row with it when so, since it's otherwise not named
    anywhere in the message even though format_open_orders lists its order.
    """
    fraction = _fraction(vault_value, equity)
    sell_price_by_coin = sell_price_by_coin or {}
    tables = []
    for ap in asset_positions:
        pos = ap.get("position", {})
        coin = pos.get("coin")
        size = float(pos.get("szi", 0) or 0)
        if not coin or size == 0:
            continue
        side = "Long" if size > 0 else "Short"
        notional = float(pos.get("positionValue", 0) or 0)
        exposure_pct = f" ({notional / vault_value * 100:.2f}%)" if vault_value else ""
        value_str = f"${notional * fraction:,.2f}" if fraction is not None else "n/a"

        rows = []
        if fraction is not None:
            pnl = float(pos.get("unrealizedPnl", 0) or 0) * fraction
            sign = "+" if pnl >= 0 else "-"
            pct_str = f" ({pnl / equity * 100:+.2f}%)" if equity else ""
            rows.append(("PnL", f"{sign}${abs(pnl):,.2f}{pct_str}"))
        if equity is not None:
            rows.append(("Equity", f"${equity:,.2f}"))
        rows.append(("Exposure", f"{value_str}{exposure_pct}"))
        if vault_value is not None:
            rows.append(("Vault equity", f"${vault_value:,.2f}"))
        if fraction is not None:
            funding = -float((pos.get("cumFunding") or {}).get("sinceOpen", 0) or 0) * fraction
            funding_sign = "+" if funding >= 0 else "-"
            funding_pct_str = f" ({funding / equity * 100:+.2f}%)" if equity else ""
            rows.append(("Funding", f"{funding_sign}${abs(funding):,.2f}{funding_pct_str}"))

        current_price = notional / abs(size) if size else 0
        entry_price = float(pos.get("entryPx", 0) or 0)
        rows.append(("Symbol", f"{_pair(coin)} {side}"))
        sell_price = sell_price_by_coin.get(coin)
        if sell_price:
            rows.append(("Sell price", f"${_format_price(sell_price, coin)}"))
        rows.append(("Current price", f"${_format_price(current_price, coin)}"))
        rows.append(("Entry price", f"${_format_price(entry_price, coin)}"))

        tables.append(format_table(rows))

    if tables:
        return "\n\n".join(tables)

    rows = []
    if fraction is not None:
        rows.append(("PnL", "$0.00 (0.00%)"))
    if equity is not None:
        rows.append(("Equity", f"${equity:,.2f}"))
    rows.append(("Exposure", "$0.00 (0.00%)" if vault_value else "$0.00"))
    if vault_value is not None:
        rows.append(("Vault equity", f"${vault_value:,.2f}"))
    if fraction is not None:
        rows.append(("Funding", "$0.00 (0.00%)"))
    rows.append(("Symbol", _pair(pending_entry_coin) if pending_entry_coin else ""))
    rows.append(("Current price", ""))
    rows.append(("Entry price", ""))
    return format_table(rows)


def format_account_position_status(
    asset_positions: list[dict],
    account_value: float | None,
    sell_price_by_coin: dict[str, float] | None = None,
    pending_entry_coin: str | None = None,
    trailing_rows: dict[str, tuple[str, str]] | None = None,
) -> str:
    """List open positions on USER_ADDRESS's own perp account directly (not
    the vault) - a separate trading bot on this same account, which runs a
    DCA ladder closely resembling the vault's. Unlike format_position_status,
    there's no depositor/pool split to scale down (this is the account's own
    capital, not shared with other followers), so `account_value` alone is
    both the exposure-% denominator and the dollar PnL/funding figures shown
    - no `fraction` multiplication needed, and no separate "vault equity"
    row, since it'd just repeat "Equity" with a different label.
    """
    sell_price_by_coin = sell_price_by_coin or {}
    tables = []
    for ap in asset_positions:
        pos = ap.get("position", {})
        coin = pos.get("coin")
        size = float(pos.get("szi", 0) or 0)
        if not coin or size == 0:
            continue
        side = "Long" if size > 0 else "Short"
        notional = float(pos.get("positionValue", 0) or 0)
        exposure_pct = f" ({notional / account_value * 100:.2f}%)" if account_value else ""

        rows = []
        pnl = float(pos.get("unrealizedPnl", 0) or 0)
        sign = "+" if pnl >= 0 else "-"
        pct_str = f" ({pnl / account_value * 100:+.2f}%)" if account_value else ""
        rows.append(("PnL", f"{sign}${abs(pnl):,.2f}{pct_str}"))
        if account_value is not None:
            rows.append(("Equity", f"${account_value:,.2f}"))
        rows.append(("Exposure", f"${notional:,.2f}{exposure_pct}"))
        funding = -float((pos.get("cumFunding") or {}).get("sinceOpen", 0) or 0)
        funding_sign = "+" if funding >= 0 else "-"
        funding_pct_str = f" ({funding / account_value * 100:+.2f}%)" if account_value else ""
        rows.append(("Funding", f"{funding_sign}${abs(funding):,.2f}{funding_pct_str}"))

        current_price = notional / abs(size) if size else 0
        entry_price = float(pos.get("entryPx", 0) or 0)
        rows.append(("Symbol", f"{_pair(coin)} {side}"))
        sell_price = sell_price_by_coin.get(coin)
        if sell_price:
            rows.append(("Sell price", f"${_format_price(sell_price, coin)}"))
        if coin in (trailing_rows or {}):
            rows.append(trailing_rows[coin])
        rows.append(("Current price", f"${_format_price(current_price, coin)}"))
        rows.append(("Entry price", f"${_format_price(entry_price, coin)}"))

        tables.append(format_table(rows))

    if tables:
        return "\n\n".join(tables)

    rows = [("PnL", "$0.00 (0.00%)" if account_value else "$0.00")]
    if account_value is not None:
        rows.append(("Equity", f"${account_value:,.2f}"))
    rows.append(("Exposure", "$0.00 (0.00%)" if account_value else "$0.00"))
    rows.append(("Funding", "$0.00 (0.00%)" if account_value else "$0.00"))
    rows.append(("Symbol", _pair(pending_entry_coin) if pending_entry_coin else ""))
    rows.append(("Current price", ""))
    rows.append(("Entry price", ""))
    return format_table(rows)


def summary_rows(
    asset_positions: list[dict],
    orders: list[dict],
    equity: float | None,
    exposure_base: float | None,
    fraction: float | None = 1.0,
    trailing_rows: dict[str, tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    """Compact at-a-glance rows for one side (vault or perps) of the combined
    heartbeat - just enough to tell whether anything needs attention, with
    /vault and /perps as the place to go for full detail.

    `exposure_base` is the exposure-% denominator (the whole vault's value
    for the vault, the account's own equity for perps) and `fraction` scales
    dollar figures down to this depositor's share (1.0 for perps, where it's
    all the account's own capital) - same conventions as
    format_position_status/format_account_position_status.

    Per open position: PnL, exposure, funding since open, current price,
    average entry price,
    the take-profit sell price, the next DCA buy price, and how many DCA buy
    rungs are left. Flat: just "Flat", plus the resting re-entry order if any.
    """
    rows: list[tuple[str, str]] = []
    if equity is not None:
        rows.append(("Equity", f"${equity:,.2f}"))

    buys_by_coin: dict[str, list[float]] = {}
    sells_by_coin: dict[str, list[float]] = {}
    for o in orders:
        coin = o.get("coin")
        price = float(o.get("limitPx", 0) or 0)
        if o.get("side") == "B" and not o.get("reduceOnly"):
            buys_by_coin.setdefault(coin, []).append(price)
        elif o.get("side") == "A":
            sells_by_coin.setdefault(coin, []).append(price)

    open_coins = set()
    for ap in asset_positions:
        pos = ap.get("position", {})
        coin = pos.get("coin")
        size = float(pos.get("szi", 0) or 0)
        if not coin or size == 0:
            continue
        open_coins.add(coin)
        side = "Long" if size > 0 else "Short"
        notional = float(pos.get("positionValue", 0) or 0)
        current_price = notional / abs(size)

        rows.append(("Position", f"{coin} {side}"))
        if fraction is not None:
            pnl = float(pos.get("unrealizedPnl", 0) or 0) * fraction
            sign = "+" if pnl >= 0 else "-"
            rows.append(("PnL", f"{sign}${abs(pnl):,.2f}"))
            exposure_pct = f" ({notional / exposure_base * 100:.1f}%)" if exposure_base else ""
            rows.append(("Exposure", f"${notional * fraction:,.0f}{exposure_pct}"))
            # Same figure as /vault's and /perps' Funding row: cumulative
            # since the position opened, negated so positive = received.
            funding = -float((pos.get("cumFunding") or {}).get("sinceOpen", 0) or 0) * fraction
            funding_sign = "+" if funding >= 0 else "-"
            funding_pct = f" ({funding / equity * 100:+.2f}%)" if equity else ""
            rows.append(("Funding", f"{funding_sign}${abs(funding):,.2f}{funding_pct}"))
        rows.append(("Price", f"${_format_price(current_price, coin)}"))
        entry_price = float(pos.get("entryPx", 0) or 0)
        if entry_price:
            rows.append(("Entry price", f"${_format_price(entry_price, coin)}"))

        sells = sells_by_coin.get(coin)
        if sells:
            rows.append(("Sell price", f"${_format_price(min(sells), coin)}"))
        if coin in (trailing_rows or {}):
            rows.append(trailing_rows[coin])
        buys = buys_by_coin.get(coin, [])
        if buys:
            rows.append(("Next buy", f"${_format_price(max(buys), coin)}"))
            rows.append(("DCAs left", str(len(buys))))
        else:
            rows.append(("DCAs left", "0"))

    if not open_coins:
        rows.append(("Position", "Flat"))
        for coin, buys in buys_by_coin.items():
            if coin not in open_coins:
                rows.append(("Re-entry", f"{coin} @ ${_format_price(max(buys), coin)}"))
                break
    return rows


def pnl_glance(asset_positions: list[dict], fraction: float | None = 1.0) -> str:
    """Total unrealized PnL across one side's open positions, scaled by
    `fraction` (same convention as summary_rows), as a short "+$1.23" -
    or "Flat" with no open position, "?" if the share can't be computed.
    Feeds the heartbeat's one-line glance header (format_pnl_glance_line).
    """
    open_positions = [
        ap.get("position", {})
        for ap in asset_positions
        if float(ap.get("position", {}).get("szi", 0) or 0) != 0
    ]
    if not open_positions:
        return "Flat"
    if fraction is None:
        return "?"
    pnl = sum(float(p.get("unrealizedPnl", 0) or 0) for p in open_positions) * fraction
    sign = "+" if pnl >= 0 else "-"
    return f"{sign}${abs(pnl):,.2f}"


def format_pnl_glance_line(vault_pnl: str | None, perps_pnl: str | None) -> str:
    """One short plain-text line with each tracked side's PnL, placed at the
    very top of the heartbeat so it fits a smartwatch notification preview.
    A side passed as None (tracking disabled) is left out."""
    parts = []
    if vault_pnl is not None:
        parts.append(f"Vault {vault_pnl}")
    if perps_pnl is not None:
        parts.append(f"Perps {perps_pnl}")
    return " | ".join(parts)


def format_combined_summary(
    vault_rows: list[tuple[str, str]] | None, perps_rows: list[tuple[str, str]] | None
) -> str:
    """One table holding both summary_rows sections, so their columns line
    up, with a blank line between the two. A side passed as None (tracking
    disabled) is left out, along with its section header.
    """
    sections = []
    if vault_rows is not None:
        sections.append([("VAULT", "")] + vault_rows)
    if perps_rows is not None:
        sections.append([("PERPS", "")] + perps_rows)
    rows: list[tuple[str, str]] = []
    for i, section in enumerate(sections):
        if i:
            rows.append(("", ""))
        rows += section
    return format_table(rows)


def needs_fresh_numbering(orders: list[dict], remembered: dict[int, int]) -> bool:
    """True if some resting buy order isn't in `remembered` yet, meaning
    assign_order_numbers will need historical order sizes to calibrate a
    fresh assignment - so the caller knows it's worth fetching fill history
    for (an expensive, rarely-needed call) rather than doing it every cycle.
    """
    return any(
        o.get("side") == "B" and not o.get("reduceOnly") and o.get("oid") not in remembered
        for o in orders
    )


def _multiplier(sizes: list[float]) -> float | None:
    """Median ratio between consecutive sizes - robust to a single outlier
    pair, which matters because the deepest (last) rung in a DCA ladder is
    excluded by the caller before this is used, but earlier rungs could
    still be missing/uneven."""
    ratios = [sizes[i + 1] / sizes[i] for i in range(len(sizes) - 1) if sizes[i] > 0]
    if not ratios:
        return None
    ratios.sort()
    mid = len(ratios) // 2
    return ratios[mid] if len(ratios) % 2 else (ratios[mid - 1] + ratios[mid]) / 2


def assign_order_numbers(
    orders: list[dict],
    remembered: dict[int, int],
    historical_sizes_by_coin: dict[str, list[float]] | None = None,
) -> dict[int, int]:
    """Number each coin's resting buy orders 1 (closest to market) through N
    (deepest), fixed for as long as an order stays open - so when the
    nearest-to-market order fills, survivors keep their existing numbers
    instead of shifting down. Sell/reduce-only orders aren't numbered.

    Numbers are only assigned once, the first time a given set of oids is
    seen together, then carried forward unchanged via `remembered` (pass
    the previous call's return value, e.g. `state.order_numbers`) - a plain
    positional re-sort every cycle would renumber survivors every time the
    nearest order fills, since that's the end orders are removed from.
    Reassigned from scratch only when a new, not-yet-numbered order shows
    up alongside a coin's existing ones (e.g. the ladder got replaced).

    A fresh assignment is calibrated from `historical_sizes_by_coin`
    (chronological order sizes since the position last opened from flat -
    see historical_order_sizes), so a rung that already filled before the
    bot ever saw it (e.g. the very first rung, which can fill before the
    bot's first poll) still occupies its true number instead of the
    remaining orders starting back at 1. Order sizes in a DCA ladder like
    this one scale by a consistent multiplier per rung (~2.3x observed);
    the deepest rung is typically capped to whatever capital remains rather
    than continuing that multiplier, so rather than fitting it to the
    pattern it simply gets the number after the previous rung.
    """
    historical_sizes_by_coin = historical_sizes_by_coin or {}
    groups: dict[str, list[dict]] = {}
    for o in orders:
        if o.get("side") == "B" and not o.get("reduceOnly"):
            groups.setdefault(o.get("coin"), []).append(o)

    numbers: dict[int, int] = {}
    for coin, group in groups.items():
        oids = [o.get("oid") for o in group]
        if all(oid in remembered for oid in oids):
            for oid in oids:
                numbers[oid] = remembered[oid]
            continue

        # Closest to market first (highest price for a buy) - the order
        # rungs are expected to fill in, shallowest (next to fill) to
        # deepest (last resort).
        ranked = sorted(group, key=lambda o: float(o.get("limitPx", 0) or 0), reverse=True)
        history = historical_sizes_by_coin.get(coin, [])
        full_sequence = history + [float(o.get("sz", 0) or 0) for o in ranked]

        multiplier = _multiplier(full_sequence[:-1])
        base_size = full_sequence[0] if full_sequence else None

        levels: list[int] = []
        for i, size in enumerate(full_sequence):
            floor = (levels[-1] if levels else 0) + 1
            if i == len(full_sequence) - 1 or not base_size or not multiplier:
                level = floor
            else:
                # The very first fill (the entry that opened the position)
                # is rarely sized to fit the ladder's multiplier - its own
                # ratio-to-itself is always 1, so without a floor it can
                # round down onto the same level as the rung right after it.
                level = max(round(math.log(size / base_size, multiplier)) + 1, floor)
            levels.append(level)

        for o, level in zip(ranked, levels[len(history) :]):
            numbers[o.get("oid")] = level
    return numbers


def format_open_orders(
    orders: list[dict],
    first_entry_price_by_coin: dict[str, float] | None = None,
    vault_value: float | None = None,
    equity: float | None = None,
) -> str:
    """List resting buy orders (the DCA ladder) - sell orders are shown via
    format_position_status's "Sell price" row instead. Distance is measured
    from the fill that first opened the position (mirrors format_fill's
    convention). Not numbered - rung numbers (still used for the chart's
    order-line labels, see assign_order_numbers) were too often off to be
    worth showing in the table.

    Includes a coin with no open position right now if it has a resting
    order - passivbot places a fresh re-entry order the moment a position
    closes, so a "flat" coin can still have exactly one order sitting on
    the exchange. Distance is blank for it (no first_entry_price yet, since
    nothing's opened).

    A single table, no coin column: this vault only ever has orders for one
    coin at a time - either a full ladder for an open position, or (while
    flat) at most one pending re-entry order - so nothing here needs
    disambiguating; that coin's symbol is shown in format_position_status's
    Symbol row instead (see its `pending_entry_coin` param for the flat case).

    No "Side" column - every row here is a buy (sells are shown via
    format_position_status's "Sell price" row, not repeated here either).
    "Exposure" is relative to the **whole vault** (`vault_value`), same
    convention as everywhere else that word is used, while "Value" is
    scaled to this depositor's share (`fraction = equity / vault_value`) -
    what a resting order is actually worth to this user if it fills, not
    the whole vault's order size. A "Total" footer row sums both across
    every order, so it's clear what filling the *entire* remaining ladder
    would mean, not just one rung at a time.
    """
    buy_orders = [o for o in orders if o.get("side") == "B"]
    if not buy_orders:
        return "No open orders"
    first_entry_price_by_coin = first_entry_price_by_coin or {}
    fraction = _fraction(vault_value, equity)

    rows = []
    total_notional = 0.0
    for o in sorted(buy_orders, key=lambda o: float(o.get("limitPx", 0) or 0), reverse=True):
        price = float(o.get("limitPx", 0) or 0)
        notional = price * float(o.get("sz", 0) or 0)
        total_notional += notional
        exposure_str = f"{notional / vault_value * 100:.2f}%" if vault_value else ""
        value_str = f"${notional * fraction:,.0f}" if fraction is not None else "n/a"

        distance_ref = first_entry_price_by_coin.get(o.get("coin"))
        distance = (
            f"{(price - distance_ref) / distance_ref * 100:+.2f}%" if distance_ref else ""
        )

        rows.append(
            [
                f"${_format_price(price, o.get('coin'))}",
                value_str,
                exposure_str,
                distance,
            ]
        )

    total_exposure_str = f"{total_notional / vault_value * 100:.2f}%" if vault_value else ""
    total_value_str = f"${total_notional * fraction:,.0f}" if fraction is not None else "n/a"
    footer = ["", total_value_str, total_exposure_str, ""]

    return format_grid(["Price", "Val", "Exp", "Dist."], rows, footer)
