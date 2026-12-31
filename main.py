import asyncio
import html
import logging
import math
import os
import re
import socket
import sys
import json
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import find_dotenv, set_key
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.error import NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from src import performance
from src.config import (
    AI_NEWS_MODEL,
    APPROVED_COINS_URL,
    HYPE_DCA_BASE_AMOUNT,
    HYPE_DCA_MAX_DRAWDOWN,
    HYPE_DCA_MAX_PRICE,
    HYPE_DCA_STEP,
    LIQUIDATION_WARN_THRESHOLD,
    PERFORMANCE_START_DATE,
    POLL_INTERVAL_SECONDS,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TRAILING_TP_EXPOSURE_LIMIT,
    TRAILING_TP_GRID_RATIO,
    TRAILING_TP_RETRACEMENT,
    TRAILING_TP_THRESHOLD,
    settings,
)
from src.chart import render_candles
from src.hl_client import HyperliquidClient
from src import ai_news, coin_list, danger, delisting, hype_dca, news, trailing
from src.notifier import TelegramNotifier, _in_quiet_hours
from src.report_pdf import render as render_report_pdf
from src.state_tracker import (
    VaultState,
    assign_order_numbers,
    buy_order_counts,
    fills_since_position_opened,
    find_position_open_price,
    find_sell_coverage_gap,
    format_account_position_status,
    format_coin_news,
    format_danger_alert,
    format_danger_headlines,
    format_watchlist_alert,
    format_fill,
    format_hype_buy,
    format_delisting_alert,
    format_delisting_overview,
    format_hype_buy_alert,
    hype_buy_usdc_spent,
    format_open_orders,
    format_account_summary,
    format_combined_summary,
    format_pnl_glance_line,
    format_position_status,
    format_sell_coverage_gap,
    format_table,
    format_unstuck_episode,
    group_fills_by_order,
    needs_fast_heartbeat,
    pnl_glance,
    historical_order_sizes,
    is_loss_realizing_sell,
    needs_fresh_numbering,
    position_after_fills,
    price_decimals,
    set_price_decimals,
    summary_rows,
    trailing_tp_row,
    update_cost_basis,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)
# httpx logs every request URL at INFO, and Telegram's Bot API puts the bot
# token in the URL path - keep it out of the journal.
logging.getLogger("httpx").setLevel(logging.WARNING)

def _bot_keyboard() -> ReplyKeyboardMarkup:
    """The persistent reply keyboard: live status (/vault, /perps, /hype),
    then /account and /report each with its channel-posting counterpart
    (/post_account, /post_report - only while a report chat is set) to its
    right, then /news, /delisting and /config. /vault and /perps
    only appear while their tracking is enabled and /hype while the HYPE
    buy alert is configured. Built fresh for every message, since these can
    change at runtime."""
    status_row = [
        cmd
        for cmd, shown in (
            ("/vault", settings.vault_tracking_enabled),
            ("/perps", settings.perps_tracking_enabled),
            ("/hype", bool(settings.hype_base_usdc)),
        )
        if shown
    ]
    post = settings.reports_separate
    rows = [
        status_row,
        ["/account"] + (["/post_account"] if post else []),
        ["/report"] + (["/post_report"] if post else []),
        ["/news", "/delisting", "/config"],
    ]
    return ReplyKeyboardMarkup([r for r in rows if r], resize_keyboard=True, is_persistent=True)


FIRST_ENTRY_LOOKBACK_MS = 30 * 24 * 60 * 60 * 1000  # 30 days
SELL_COVERAGE_GAP_STREAK_THRESHOLD = 3  # consecutive cycles before warning
CHART_INTERVAL = "15m"
CHART_LOOKBACK_MS = 12 * 60 * 60 * 1000  # 12 hours of 15m candles on buy fill charts
EUR_RATE_TIMEOUT_SECONDS = 10
HYPE_BUY_SETTLE_MS = 60 * 1000  # wait this long after an order's last fill before announcing it
WEEKLY_REPORT_WEEKDAY = 0  # Monday
WEEKLY_REPORT_HOUR = 8  # local time
WEEKLY_REPORT_RETRY_SECONDS = 15 * 60  # after a failed attempt
# Small persistent state that must survive a restart (gitignored): the ISO
# week the weekly report last went out and the day the HYPE buy alert last
# went out, so neither is sent twice.
REPORT_STATE_FILE = Path(__file__).parent / "report_state.json"
DELISTING_CHECK_SECONDS = 15 * 60  # how often announcements and perp meta are checked
ANNOUNCEMENTS_TIMEOUT_SECONDS = 15
NEWS_TIMEOUT_SECONDS = 15
NEWS_MAX_ITEMS = 5  # headlines per coin in /news
NEWS_MAX_AGE = timedelta(days=7)  # older news isn't shown anywhere
COIN_LIST_TIMEOUT_SECONDS = 15
NEWS_REFRESH_SECONDS = 5 * 60  # background scan of the coins in position, for /news
# Active danger news alert (_maybe_alert_danger_news, src/danger.py)
DANGER_CHECK_SECONDS = 3 * 60
DANGER_MIN_EXPOSURE = 0.62  # of equity (perps) or the whole vault's value
DANGER_WINDOW = timedelta(minutes=15)  # headlines this close together...
DANGER_MIN_OUTLETS = 2  # ...from this many different outlets
# How far back a burst still counts: covers articles Google lists late, and
# news that broke just before the position got this large.
DANGER_LOOKBACK = timedelta(hours=1)
DANGER_COOLDOWN = timedelta(hours=3)  # per coin; must exceed the lookback
AI_NEWS_LOOKBACK = timedelta(hours=24)  # headlines Claude gets to see
# Traded coins without a position: slower, and one warning per coin per week
WATCHLIST_CHECK_SECONDS = 15 * 60
WATCHLIST_COOLDOWN = timedelta(days=7)
WATCHLIST_PAUSE_SECONDS = 5  # between coins, to stay under Google's rate limit
NEWS_RATE_LIMIT_RETRY_SECONDS = 20
NEWS_FEED_FAILURES_REPORTED = 10  # consecutive failed reads before the owner is told
AI_NEWS_FAILURES_REPORTED = 3  # consecutive unexplained failures before the owner is told
AI_LOGIN_CHECK_SECONDS = 24 * 60 * 60
HYPE_DCA_CHECK_SECONDS = 5 * 60  # how often the HYPE buy conditions are evaluated
PRICE_DECIMALS_REFRESH_SECONDS = 60 * 60  # a coin's tick only shifts when its price crosses a power of 10
_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _refresh_price_decimals(client: HyperliquidClient) -> None:
    """Update the per-coin price precision prices are displayed in. On
    failure, keeps the previous map (or the full-precision fallback)."""
    try:
        refs = client.get_perp_price_refs()
    except Exception as exc:
        log.warning("Could not refresh price decimals: %s", exc)
        return
    set_price_decimals({coin: price_decimals(sz, ref) for coin, (sz, ref) in refs.items()})


def _sd_notify(message: str) -> None:
    """Minimal systemd sd_notify client (no extra dependency). No-op outside
    a systemd unit with Type=notify and a watchdog configured - see
    hl-vault-reportbot.service. Used to signal readiness and to kick the
    watchdog every poll cycle, so systemd force-restarts the process if the
    event loop ever wedges (e.g. a hung network connection) instead of it
    silently going unresponsive forever.
    """
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.connect(addr)
        sock.sendall(message.encode())


def _vault_value(margin: dict) -> float | None:
    account_value = margin.get("accountValue")
    return float(account_value) if account_value else None


def _margin_buffer(maintenance_margin: float, account_value: float | None) -> float | None:
    """Share of equity still above the maintenance-margin floor: 1.0 with
    no positions, 0.0 at the point of liquidation. Hyperliquid's API has no
    ready-made margin-ratio field (its UI's "margin ratio" is the inverse,
    maintenance / equity, liquidating at 100%), so this is derived from
    `crossMaintenanceMarginUsed`; lower = closer to liquidation, matching
    LIQUIDATION_WARN_THRESHOLD's "warn below" semantics."""
    if not account_value or account_value <= 0:
        return None
    return 1 - maintenance_margin / account_value


def _user_equity(details: dict) -> float | None:
    equity_str = (details.get("followerState") or {}).get("vaultEquity")
    return float(equity_str) if equity_str is not None else None


def _vault_all_time_pnl(details: dict) -> float | None:
    """This depositor's cumulative profit in the vault since joining it -
    "allTimePnl" in followerState, not to be confused with "pnl" (a more
    recent-window figure the API also returns alongside it).
    """
    pnl_str = (details.get("followerState") or {}).get("allTimePnl")
    return float(pnl_str) if pnl_str is not None else None


def _update_order_numbers(
    client: HyperliquidClient, state: VaultState, orders: list[dict], positions: list[dict]
) -> None:
    """Keep state.order_numbers current, fetching fill history to calibrate
    a fresh assignment only when some order isn't numbered yet (rare - see
    needs_fresh_numbering) rather than every cycle.

    A coin with no open position right now (flat) gets an empty history
    even if it has a resting order - passivbot places a fresh re-entry
    order the moment a position closes, and fill history alone can't tell
    "flat now, about to start a new cycle" from "still mid-cycle", since
    both just look like fills since the last startPosition==0 fill. Without
    this, a flat coin's brand-new re-entry order would inherit the *previous*,
    already-closed cycle's history and get numbered as a continuation of it
    (e.g. #8) instead of starting the new cycle at #1.
    """
    historical_sizes = {}
    if needs_fresh_numbering(orders, state.order_numbers):
        active_coins = set(_active_coins(positions))
        lookback_fills = client.get_fills_since(int(time.time() * 1000) - FIRST_ENTRY_LOOKBACK_MS)
        coins = {
            o.get("coin") for o in orders if o.get("side") == "B" and not o.get("reduceOnly")
        }
        historical_sizes = {
            coin: historical_order_sizes(lookback_fills, coin) if coin in active_coins else []
            for coin in coins
        }
    state.order_numbers = assign_order_numbers(orders, state.order_numbers, historical_sizes)


def _update_account_order_numbers(
    client: HyperliquidClient,
    state: VaultState,
    perp_coin_names: set[str],
    orders: list[dict],
    positions: list[dict],
) -> None:
    """Same as _update_order_numbers, but for USER_ADDRESS's own direct perp
    trading ("Perps") - its own order numbers (state.account_order_numbers),
    calibrated from this account's own fill history (get_user_fills_since,
    filtered to perp_coin_names to exclude spot activity) rather than the
    vault's. The trading bot on this account runs a DCA ladder closely
    resembling the vault's, so the same calibration logic applies as-is.
    """
    historical_sizes = {}
    if needs_fresh_numbering(orders, state.account_order_numbers):
        active_coins = set(_active_coins(positions))
        lookback_fills = [
            f
            for f in client.get_user_fills_since(
                int(time.time() * 1000) - FIRST_ENTRY_LOOKBACK_MS
            )
            if f.get("coin") in perp_coin_names
        ]
        coins = {
            o.get("coin") for o in orders if o.get("side") == "B" and not o.get("reduceOnly")
        }
        historical_sizes = {
            coin: historical_order_sizes(lookback_fills, coin) if coin in active_coins else []
            for coin in coins
        }
    state.account_order_numbers = assign_order_numbers(
        orders, state.account_order_numbers, historical_sizes
    )


def _entry_price_by_coin(positions: list[dict]) -> dict[str, float]:
    return {
        ap["position"]["coin"]: float(ap["position"].get("entryPx", 0) or 0)
        for ap in positions
        if ap.get("position", {}).get("coin")
    }


def _update_single_buy_order_tracking(state: VaultState, orders: list[dict]) -> None:
    """Track, per coin, how long its DCA ladder has been down to exactly one
    resting buy order - the state a coin is in right before passivbot's
    auto-unstuck mechanism would act on an over-extended position. Consulted
    by format_fill when a loss-realizing sell fill comes in, to show how long
    the ladder had been stalled beforehand.
    """
    counts = buy_order_counts(orders)
    now = time.monotonic()
    for coin in list(state.single_buy_order_since):
        if counts.get(coin) != 1:
            state.single_buy_order_since.pop(coin, None)
    for coin, count in counts.items():
        if count == 1:
            state.single_buy_order_since.setdefault(coin, now)


def _update_account_single_buy_order_tracking(state: VaultState, orders: list[dict]) -> None:
    """Same as _update_single_buy_order_tracking, but for USER_ADDRESS's own
    direct perp trading ("Perps") - its own auto-unstuck mechanism applies
    to this account's ladder too, so the same "how long down to one rung"
    tracking (state.account_single_buy_order_since) feeds format_fill's
    `stuck_hours` for this account's loss-realizing sells as well.
    """
    counts = buy_order_counts(orders)
    now = time.monotonic()
    for coin in list(state.account_single_buy_order_since):
        if counts.get(coin) != 1:
            state.account_single_buy_order_since.pop(coin, None)
    for coin, count in counts.items():
        if count == 1:
            state.account_single_buy_order_since.setdefault(coin, now)


def _sell_price_by_coin(orders: list[dict]) -> dict[str, float]:
    """The nearest-to-market resting sell price per coin (lowest, since a
    sell fills as price rises toward it), for the position status message.
    """
    prices: dict[str, float] = {}
    for o in orders:
        if o.get("side") != "A":
            continue
        coin = o.get("coin")
        price = float(o.get("limitPx", 0) or 0)
        if coin and (coin not in prices or price < prices[coin]):
            prices[coin] = price
    return prices


# How far back to look for the last fill of a position. Passivbot falls back
# to about the same when it finds none.
TRAILING_TP_LOOKBACK_MS = 7 * 86_400_000


def _trailing_tps(
    client: HyperliquidClient,
    positions: list[dict],
    orders: list[dict],
    account_value: float | None,
) -> dict[str, trailing.TrailingTp]:
    """Per coin, the state of the perps bot's trailing take-profit, for positions large enough that it uses one (src/trailing.py).
    Only fetches anything for such a position. Never raises: it's an
    extra, so a failed fetch just leaves it out of the message and chart.
    """
    tps: dict[str, trailing.TrailingTp] = {}
    try:
        open_positions = [ap.get("position", {}) for ap in positions]
        fills = None
        for pos in open_positions:
            coin = pos.get("coin")
            size = float(pos.get("szi", 0) or 0)
            entry_price = float(pos.get("entryPx", 0) or 0)
            resting_sell_size = sum(
                float(o.get("sz", 0) or 0)
                for o in orders
                if o.get("coin") == coin and o.get("side") == "A"
            )
            if not trailing.in_trailing_zone(
                size, entry_price, account_value, resting_sell_size,
                TRAILING_TP_GRID_RATIO, TRAILING_TP_EXPOSURE_LIMIT,
            ):
                continue
            lookback_start = int(time.time() * 1000) - TRAILING_TP_LOOKBACK_MS
            if fills is None:
                fills = client.get_user_fills_paginated(lookback_start)
            last_fill_ms = max(
                (f["time"] for f in fills if f.get("coin") == coin), default=lookback_start
            )
            # From the next whole minute, so the candle the fill happened in
            # doesn't count a high from before it.
            candles = client.get_candles_since(coin, (last_fill_ms // 60_000 + 1) * 60_000)
            candles = [c for c in candles if c["t"] > last_fill_ms]
            tps[coin] = trailing.trailing_tp(
                entry_price, candles, TRAILING_TP_THRESHOLD, TRAILING_TP_RETRACEMENT
            )
    except Exception as exc:
        log.warning("Trailing TP price failed: %s", exc)
    return tps


def _trailing_rows(tps: dict[str, trailing.TrailingTp]) -> dict[str, tuple[str, str]]:
    return {coin: trailing_tp_row(tp, coin) for coin, tp in tps.items()}


REPLY_RETRY_DELAY_SECONDS = 3


async def _reply_with_retry(send) -> None:
    """Run a command reply (`send`: a no-arg coroutine function wrapping
    reply_text/reply_photo), retrying once on a network error. The Pi's
    connection drops out briefly now and then; without this, a /perps or
    /vault reply that hit one was silently lost. TimedOut is not retried:
    the request may have reached Telegram, and a retry could duplicate it.
    """
    try:
        await send()
    except TimedOut:
        raise
    except NetworkError as exc:
        log.warning("Reply failed (%s), retrying in %ss", exc, REPLY_RETRY_DELAY_SECONDS)
        await asyncio.sleep(REPLY_RETRY_DELAY_SECONDS)
        await send()


def _active_coins(positions: list[dict]) -> list[str]:
    coins = []
    for ap in positions:
        pos = ap.get("position", {})
        coin = pos.get("coin")
        if coin and float(pos.get("szi", 0) or 0) != 0:
            coins.append(coin)
    return coins


def _pending_entry_coin(positions: list[dict], orders: list[dict]) -> str | None:
    """The coin of a resting, non-reduce-only buy order for a coin with no
    open position right now - the lone re-entry attempt passivbot places
    the moment a position closes. In practice at most one such order/coin
    exists at a time (this vault only ever trades one coin at once), so the
    first match is enough - used to fill format_position_status's Symbol
    row when otherwise blank.
    """
    active = set(_active_coins(positions))
    for o in orders:
        if o.get("side") == "B" and not o.get("reduceOnly") and o.get("coin") not in active:
            return o.get("coin")
    return None


async def _render_chart(
    client: HyperliquidClient,
    coin: str,
    orders: list[dict],
    order_numbers: dict[int, int],
    entry_price_by_coin: dict[str, float] | None = None,
) -> bytes | None:
    """Chart for `coin` with fills (both sides), resting buy rungs, resting
    sell(s), and the position's entry price overlaid - see render_candles.
    Fills are limited to the chart's own lookback window, matching what's
    actually visible on it - and further scoped to the position that's
    still open (fills_since_position_opened), since a coin can close and
    reopen more than once within that window and only the fills from the
    current, still-open cycle should get a marker.
    """
    try:
        candles = client.get_candles(coin, CHART_INTERVAL, CHART_LOOKBACK_MS)
        recent_fills = client.get_fills_since(int(time.time() * 1000) - CHART_LOOKBACK_MS)
        current_cycle_fills = fills_since_position_opened(recent_fills, coin)
        buy_fills = [f for f in current_cycle_fills if f.get("side") == "B"]
        sell_fills = [f for f in current_cycle_fills if f.get("side") == "A"]
        open_buy_prices = {
            order_numbers[o.get("oid")]: float(o.get("limitPx", 0) or 0)
            for o in orders
            if o.get("coin") == coin
            and o.get("side") == "B"
            and not o.get("reduceOnly")
            and o.get("oid") in order_numbers
        }
        open_sell_prices = [
            float(o.get("limitPx", 0) or 0)
            for o in orders
            if o.get("coin") == coin and o.get("side") == "A"
        ]
        # A sell fill that just closed the position out can leave a stale
        # zero-size entry in `entry_price_by_coin` (entryPx reads 0 once
        # flat) - skip drawing an "Entry" line at $0 in that case.
        entry_price = (entry_price_by_coin or {}).get(coin) or None
        return render_candles(
            candles,
            coin,
            CHART_INTERVAL,
            buy_fills,
            open_buy_prices,
            open_sell_prices,
            entry_price,
            sell_fills,
        )
    except Exception as exc:
        log.warning("Chart render failed for %s: %s", coin, exc)
        return None


async def _render_spot_chart(client: HyperliquidClient, token_name: str) -> bytes | None:
    """Candlestick+volume chart (render_candles) for a spot token's USDC
    market, with this depositor's own spot buy fills overlaid as triangles -
    same look as every other chart in this bot, just without the resting
    order lines/entry-price line those have, since this isn't about a
    position the vault holds - it's the user's own spot account. Spot
    markets aren't addressable by the token's own symbol in candleSnapshot,
    only by their internal pair name (get_spot_pair_name), which is why this
    can't just reuse _render_chart directly - that ties one `coin` to both
    the candle-fetch identifier and the chart's title, which don't match
    here ("@107" vs "HYPE"); it also always sources fills from the vault
    (get_fills_since), whereas this needs the user's own account
    (get_user_fills_since) - a spot buy here is this depositor's personal
    DCA, unrelated to the vault the rest of the bot watches.
    """
    try:
        pair_name = client.get_spot_pair_name(token_name)
        if not pair_name:
            return None
        candles = client.get_candles(pair_name, CHART_INTERVAL, CHART_LOOKBACK_MS)
        recent_fills = client.get_user_fills_since(int(time.time() * 1000) - CHART_LOOKBACK_MS)
        buy_fills = [
            f for f in recent_fills if f.get("coin") == pair_name and f.get("side") == "B"
        ]
        return render_candles(candles, token_name, CHART_INTERVAL, buy_fills)
    except Exception as exc:
        log.warning("Spot chart render failed for %s: %s", token_name, exc)
        return None


async def _render_account_chart(
    client: HyperliquidClient,
    coin: str,
    orders: list[dict],
    order_numbers: dict[int, int],
    entry_price_by_coin: dict[str, float] | None = None,
    trailing_tp: trailing.TrailingTp | None = None,
) -> bytes | None:
    """Chart for one of USER_ADDRESS's own direct perp positions ("Perps" -
    a separate trading bot on this account, not the vault, but running a
    DCA ladder closely resembling it). Identical to _render_chart's fills +
    resting-order-lines + entry-price overlay, just sourced from this
    account's own history (get_user_fills_since/`orders`/`order_numbers`
    passed in by the caller - see _update_account_order_numbers) rather
    than the vault's.
    """
    try:
        candles = client.get_candles(coin, CHART_INTERVAL, CHART_LOOKBACK_MS)
        recent_fills = client.get_user_fills_since(int(time.time() * 1000) - CHART_LOOKBACK_MS)
        current_cycle_fills = fills_since_position_opened(recent_fills, coin)
        buy_fills = [f for f in current_cycle_fills if f.get("side") == "B"]
        sell_fills = [f for f in current_cycle_fills if f.get("side") == "A"]
        open_buy_prices = {
            order_numbers[o.get("oid")]: float(o.get("limitPx", 0) or 0)
            for o in orders
            if o.get("coin") == coin
            and o.get("side") == "B"
            and not o.get("reduceOnly")
            and o.get("oid") in order_numbers
        }
        open_sell_prices = [
            float(o.get("limitPx", 0) or 0)
            for o in orders
            if o.get("coin") == coin and o.get("side") == "A"
        ]
        entry_price = (entry_price_by_coin or {}).get(coin) or None
        # Purple line until the trailing take-profit starts, then the red one.
        # Once triggered it's a real sell order, already drawn as "TP".
        trail_start = trail_sell = None
        if trailing_tp and not trailing_tp.triggered:
            trail_sell = trailing_tp.sell_price
            trail_start = trailing_tp.start_price if trail_sell is None else None
        return render_candles(
            candles,
            coin,
            CHART_INTERVAL,
            buy_fills,
            open_buy_prices,
            open_sell_prices,
            entry_price,
            sell_fills,
            trail_start,
            trail_sell,
        )
    except Exception as exc:
        log.warning("Perps chart render failed for %s: %s", coin, exc)
        return None


# Telegram caps photo captions at 1024 characters.
TELEGRAM_CAPTION_LIMIT = 1024


async def _send_fill(notifier: TelegramNotifier, msg: str, chart: bytes | None) -> None:
    """Send one fill message: the chart with the text as its caption, or the
    text alone when there's no chart or the text is over Telegram's 1024-char
    caption limit. Never raises: a failed send used to abort the rest of the
    poll cycle, skipping the remaining fills and the flat-position cleanup
    after this one, so a single too-long message blocked every later fill
    notification. The fill is already marked seen, so it isn't retried.
    """
    try:
        if chart and len(msg) <= TELEGRAM_CAPTION_LIMIT:
            await notifier.send_photo(chart, caption=msg, force=True, caption_above=True)
        else:
            await notifier.send(msg, force=True)
    except Exception:
        log.exception("Fill message failed to send")


async def _send_status(
    client: HyperliquidClient,
    text: str,
    positions: list[dict],
    orders: list[dict],
    order_numbers: dict[int, int],
    send_text,
    send_photo,
) -> None:
    """Send a status/heartbeat-style message. If there's an open position,
    its chart is attached to the *same* message (as the photo's caption,
    matching how buy fills work) rather than as a trailing separate
    message; falls back to text-only if there's no position or the chart
    fails to render. Any further positions beyond the first each get their
    own, caption-less follow-up chart, since only one photo can carry the
    caption in a single message.
    """
    coins = _active_coins(positions)
    entry_price_by_coin = _entry_price_by_coin(positions)
    chart = (
        await _render_chart(client, coins[0], orders, order_numbers, entry_price_by_coin)
        if coins
        else None
    )
    if chart:
        await send_photo(chart, text)
    else:
        await send_text(text)
    for coin in coins[1:]:
        extra = await _render_chart(client, coin, orders, order_numbers, entry_price_by_coin)
        if extra:
            await send_photo(extra, "")


def _status_message(
    title: str, client: HyperliquidClient, state: VaultState
) -> tuple[str, list[dict], list[dict]]:
    vault_value = _vault_value(client.get_margin_summary())
    equity = _user_equity(client.get_vault_details())
    positions = client.get_open_positions()
    orders = client.get_open_orders()
    _update_order_numbers(client, state, orders, positions)
    text = (
        f"<b>{title}</b>\n"
        f"{format_position_status(positions, vault_value, equity, _sell_price_by_coin(orders), _pending_entry_coin(positions, orders))}\n\n"
        f"<b>Open orders</b>\n"
        f"{format_open_orders(orders, state.first_entry_price, vault_value, equity)}"
    )
    return text, positions, orders


async def _send_account_status(
    client: HyperliquidClient,
    text: str,
    positions: list[dict],
    orders: list[dict],
    order_numbers: dict[int, int],
    send_text,
    send_photo,
    trailing_tps: dict[str, trailing.TrailingTp],
) -> None:
    """Same shape as _send_status, but for USER_ADDRESS's own direct perp
    positions ("Perps") rather than the vault's.
    """
    coins = _active_coins(positions)
    entry_price_by_coin = _entry_price_by_coin(positions)
    chart = (
        await _render_account_chart(
            client, coins[0], orders, order_numbers, entry_price_by_coin, trailing_tps.get(coins[0])
        )
        if coins
        else None
    )
    if chart:
        await send_photo(chart, text)
    else:
        await send_text(text)
    for coin in coins[1:]:
        extra = await _render_account_chart(
            client, coin, orders, order_numbers, entry_price_by_coin, trailing_tps.get(coin)
        )
        if extra:
            await send_photo(extra, "")


def _account_status_message(
    title: str, client: HyperliquidClient, state: VaultState
) -> tuple[str, list[dict], list[dict], dict[str, trailing.TrailingTp]]:
    account_value = client.get_user_account_equity()
    positions = client.get_user_open_positions()
    perp_coin_names = client.get_perp_coin_names()
    orders = [o for o in client.get_user_open_orders() if o.get("coin") in perp_coin_names]
    _update_account_order_numbers(client, state, perp_coin_names, orders, positions)
    trailing_tps = _trailing_tps(client, positions, orders, account_value)
    text = (
        f"<b>{title}</b>\n"
        f"{format_account_position_status(positions, account_value, _sell_price_by_coin(orders), _pending_entry_coin(positions, orders), _trailing_rows(trailing_tps))}\n\n"
        f"<b>Open orders</b>\n"
        f"{format_open_orders(orders, state.account_first_entry_price, account_value, account_value)}"
    )
    return text, positions, orders, trailing_tps


async def handle_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not settings.vault_tracking_enabled:
        await update.message.reply_text(
            "Vault tracking is disabled - enable it via /config.", reply_markup=_bot_keyboard()
        )
        return
    client: HyperliquidClient = context.bot_data["client"]
    state: VaultState = context.bot_data["state"]
    text, positions, orders = _status_message("Vault Status", client, state)

    async def send_text(t: str) -> None:
        await _reply_with_retry(
            lambda: update.message.reply_text(t, parse_mode="HTML", reply_markup=_bot_keyboard())
        )

    async def send_photo(photo: bytes, caption: str) -> None:
        await _reply_with_retry(
            lambda: update.message.reply_photo(
                photo,
                caption=caption,
                parse_mode="HTML",
                reply_markup=_bot_keyboard(),
                show_caption_above_media=True,
            )
        )

    await _send_status(
        client, text, positions, orders, state.order_numbers, send_text, send_photo
    )


async def handle_perp_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Status for USER_ADDRESS's own direct perp trading ("Perps") - the
    counterpart to /vault, which is about the vault. A separate command/
    button rather than folding into /vault, since these are two unrelated
    positions and the user wants to be able to request either on its own.
    """
    if not settings.perps_tracking_enabled:
        await update.message.reply_text(
            "Perps tracking is disabled - enable it via /config.", reply_markup=_bot_keyboard()
        )
        return
    client: HyperliquidClient = context.bot_data["client"]
    state: VaultState = context.bot_data["state"]
    text, positions, orders, trailing_tps = _account_status_message("Perps Status", client, state)

    async def send_text(t: str) -> None:
        await _reply_with_retry(
            lambda: update.message.reply_text(t, parse_mode="HTML", reply_markup=_bot_keyboard())
        )

    async def send_photo(photo: bytes, caption: str) -> None:
        await _reply_with_retry(
            lambda: update.message.reply_photo(
                photo,
                caption=caption,
                parse_mode="HTML",
                reply_markup=_bot_keyboard(),
                show_caption_above_media=True,
            )
        )

    await _send_account_status(
        client, text, positions, orders, state.account_order_numbers, send_text, send_photo,
        trailing_tps,
    )


def _usd_to_eur_rate() -> float | None:
    """Current USD->EUR rate (ECB reference rate via the free, no-key-needed
    Frankfurter API). Hyperliquid itself has no usable EUR feed - its "EUR"
    spot token is listed but has no trading pairs - so converting the
    account equity to EUR needs an external forex source. Returns None
    (letting the caller skip that row) rather than raising, so a forex-API
    hiccup doesn't take down the rest of the account summary.
    """
    try:
        resp = requests.get(
            "https://api.frankfurter.dev/v1/latest",
            params={"base": "USD", "symbols": "EUR"},
            timeout=EUR_RATE_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return float(resp.json()["rates"]["EUR"])
    except Exception as exc:
        log.warning("USD/EUR rate fetch failed: %s", exc)
        return None


def _update_hype_avg_buy_price(client: HyperliquidClient, state: VaultState, pair_name: str) -> None:
    """Keep state.hype_spot_position/hype_spot_cost_basis current by
    applying only the fills since the last call (hype_spot_synced_until_ms)
    to update_cost_basis - this depositor's full HYPE spot history only
    grows over time, so this avoids re-fetching and replaying all of it on
    every /account call. The first call ever (synced_until_ms starts at 0)
    does fetch the whole history once, to seed the running total.
    """
    new_fills = client.get_user_fills_since(state.hype_spot_synced_until_ms)
    hype_fills = [f for f in new_fills if f.get("coin") == pair_name]
    state.hype_spot_position, state.hype_spot_cost_basis = update_cost_basis(
        state.hype_spot_position, state.hype_spot_cost_basis, hype_fills
    )
    state.hype_spot_synced_until_ms = int(time.time() * 1000)


async def _announce_hype_buys(
    client: HyperliquidClient, notifier: TelegramNotifier, state: VaultState
) -> None:
    """Send a "HYPE bought for staking" message for every new HYPE spot buy
    order on USER_ADDRESS, so a USDC-to-HYPE swap isn't mistaken for a loss.
    Independent of the vault/perps tracking toggles (account-level, like
    /account). Forced past quiet hours like fills, since a held message is
    dropped rather than queued.
    """
    pair_name = client.get_spot_pair_name("HYPE")
    if not pair_name:
        return
    new_fills = client.get_user_fills_since(state.last_hype_buy_check_ms)
    buys = sorted(
        (
            f
            for f in new_fills
            if f.get("coin") == pair_name
            and f.get("side") == "B"
            and f.get("hash") not in state.seen_fill_hashes
        ),
        key=lambda f: f.get("time", 0),
    )
    # An order can fill in pieces seconds apart; only announce one once its
    # latest fill is HYPE_BUY_SETTLE_MS old, so it isn't split across cycles.
    settled_before = int(time.time() * 1000) - HYPE_BUY_SETTLE_MS
    pending = []
    settled = []
    for group in group_fills_by_order(buys):
        if max(f.get("time", 0) for f in group) >= settled_before:
            pending.extend(group)
        else:
            settled.append(group)
    if settled:
        # The balance now is the one after the latest settled order (fills
        # still settling aside); walk back from it so each order's "after" is
        # the next one's "before".
        try:
            usdc_after = client.get_user_usdc_balance()
        except Exception as exc:
            log.warning("Could not fetch USDC balance for HYPE buy: %s", exc)
            usdc_after = None
        if usdc_after is not None:
            # Buys still settling are newer and already taken off the balance
            usdc_after += hype_buy_usdc_spent(pending)
        afters = []
        for group in reversed(settled):
            afters.append(usdc_after)
            if usdc_after is not None:
                usdc_after += hype_buy_usdc_spent(group)
        for group, after in zip(settled, reversed(afters)):
            msg = format_hype_buy(group, after)
            log.info("HYPE buy: %s", msg)
            await notifier.send(msg, force=True)
            for fill in group:
                state.seen_fill_hashes.add(fill.get("hash"))
    # Advance the cursor past everything handled, but not past a fill still
    # waiting to settle; seen_fill_hashes covers the overlap either way.
    if pending:
        state.last_hype_buy_check_ms = max(
            state.last_hype_buy_check_ms, min(f.get("time", 0) for f in pending)
        )
    elif new_fills:
        state.last_hype_buy_check_ms = max(
            state.last_hype_buy_check_ms, max(f.get("time", 0) for f in new_fills)
        )


async def _account_message(
    client: HyperliquidClient, state: VaultState
) -> tuple[str, bytes | None]:
    """The /account message: its text and the HYPE/USDC chart (None if it
    failed to render). Account-wide summary (spot + perp + every vault this address is in),
    not scoped to the one vault the rest of this bot watches: account
    equity (plus its EUR equivalent), HYPE staked (its equity, current
    price, and this depositor's average spot buy price) and BTC's current
    price, this depositor's equity and all-time profit in the watched
    vault, net Hyperliquid "Earn" (lending) value, non-dust spot balances
    (each just their $ value), and PnL per period - plus a HYPE/USDC spot
    chart attached as the message's photo, text above per the same
    convention /vault and the heartbeat use (unlike a buy fill's chart,
    this isn't the point of the message, just context).
    """
    portfolio = client.get_portfolio()
    staked_hype = float(client.get_staking_summary().get("delegated", 0) or 0)
    mid_prices = client.get_mid_prices()
    hype_price = float(mid_prices.get("HYPE", 0) or 0)
    btc_price = float(mid_prices.get("BTC", 0) or 0)
    staked_value = staked_hype * hype_price if hype_price else None
    # Vault rows are left out entirely while vault tracking is disabled.
    vault_equity = vault_all_time_pnl = None
    if settings.vault_tracking_enabled:
        vault_details = client.get_vault_details()
        vault_equity = _user_equity(vault_details)
        vault_all_time_pnl = _vault_all_time_pnl(vault_details)
    earn_value = client.get_earn_value()
    eur_rate = _usd_to_eur_rate()
    hype_pair_name = client.get_spot_pair_name("HYPE")
    if hype_pair_name:
        _update_hype_avg_buy_price(client, state, hype_pair_name)
    hype_avg_buy_price = (
        state.hype_spot_cost_basis / state.hype_spot_position
        if state.hype_spot_position > 0
        else None
    )
    summary = format_account_summary(
        portfolio,
        staked_hype,
        staked_value,
        vault_equity,
        earn_value,
        client.get_spot_balances(),
        client.get_spot_prices(),
        hype_price=hype_price,
        vault_all_time_pnl=vault_all_time_pnl,
        btc_price=btc_price,
        eur_rate=eur_rate,
        hype_avg_buy_price=hype_avg_buy_price,
    )
    text = f"<b>Account</b>\n{summary}"
    chart = await _render_spot_chart(client, "HYPE")
    return text, chart


async def handle_account_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text, chart = await _account_message(context.bot_data["client"], context.bot_data["state"])
    if chart:
        await _reply_with_retry(
            lambda: update.message.reply_photo(
                chart,
                caption=text,
                parse_mode="HTML",
                reply_markup=_bot_keyboard(),
                show_caption_above_media=True,
            )
        )
    else:
        await _reply_with_retry(
            lambda: update.message.reply_text(
                text, parse_mode="HTML", reply_markup=_bot_keyboard()
            )
        )


def _performance_start_ms() -> int:
    """When the perps strategy started: PERFORMANCE_START_DATE, else 90 days
    back (only trades that closed with real capital behind them count, see
    performance.MIN_EQUITY, so an earlier near-empty stretch adds nothing)."""
    if PERFORMANCE_START_DATE:
        return int(datetime.strptime(PERFORMANCE_START_DATE, "%Y-%m-%d").timestamp() * 1000)
    return int(time.time() * 1000) - 90 * 86_400_000


def _performance_reports(client: HyperliquidClient) -> list[performance.Report]:
    """One Report per tracked side: Perps (USER_ADDRESS's own perp trading)
    and, only while vault tracking is enabled, the Vault. See
    src/performance.py for the method."""
    reports = []
    if settings.perps_tracking_enabled:
        start = _performance_start_ms()
        # Fetched from a month before the start, so a position already open
        # at the start still gets its whole cycle's fees and funding.
        since = start - 30 * 86_400_000
        perp_coins = client.get_perp_coin_names()
        fills = client.get_user_fills_paginated(since)
        funding = client.get_user_funding_since(since)
        flows = performance.usdc_flows(
            client.get_user_ledger_since(since), fills, perp_coins, settings.user_address
        )
        cash_now = client.get_user_cash_balance()
        if cash_now is None:
            raise RuntimeError("could not read the account's USDC balance")
        trades = performance.closed_trades(fills, funding, perp_coins)
        index = performance.closed_trades_index(
            trades,
            performance.realized_cash(fills, funding, perp_coins),
            flows,
            cash_now,
            start,
            int(time.time() * 1000),
        )
        # Drawdown: the whole account's equity, open positions included.
        equity_now = client.get_user_account_equity()
        if equity_now is None:
            raise RuntimeError("could not read the account's equity")
        risk = performance.build_index(
            performance.rebuild_equity(
                performance.stitch(
                    performance.portfolio_series(
                        client.get_portfolio(), ("perpAllTime", "perpMonth", "perpWeek", "perpDay")
                    )
                ),
                equity_now,
                flows,
            ),
            start,
        )
        pair_name = client.get_spot_pair_name("HYPE")
        hype = performance.hype_bought(fills, pair_name) if pair_name else None
        reports.append(performance.summarize("Perps", index, trades, risk, hype))
    if settings.vault_tracking_enabled:
        details = client.get_vault_details()
        points = performance.with_equity(
            performance.stitch(
                performance.portfolio_series(
                    details.get("portfolio") or [], ("allTime", "month", "week", "day")
                )
            )
        )
        start = next(p.t for p in points if p.equity > performance.MIN_EQUITY)
        reports.append(
            performance.summarize("Vault", performance.build_index(points, start), None)
        )
    return reports


async def _performance_report(
    client: HyperliquidClient, weekly: bool = False
) -> tuple[bytes, str, str] | None:
    """The report PDF, its filename and a short caption (the headline
    figures, so they read in a notification preview without opening the
    file). None when both sides are disabled."""
    reports = await asyncio.to_thread(_performance_reports, client)
    if not reports:
        return None
    pdf = await asyncio.to_thread(render_report_pdf, reports)
    title = "Weekly performance report" if weekly else "Performance report"
    lines = [f"<b>{title}</b>"] + [
        f"{r.title}: 7d {r.last_7d * 100:+.2f}% | 30d {r.last_30d * 100:+.2f}%"
        for r in reports
    ]
    filename = f"performance-report-{datetime.now():%Y-%m-%d}.pdf"
    return pdf, filename, "\n".join(lines)


async def handle_report_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/report: the performance report PDF, here in the private chat."""
    try:
        result = await _performance_report(context.bot_data["client"])
    except Exception as exc:
        log.error("Building performance report failed: %s", exc)
        result, error = None, f"Building the report failed: {exc}"
    else:
        error = "Vault and perps tracking are both disabled - nothing to report."
    if result is None:
        await _reply_with_retry(
            lambda: update.message.reply_text(error, reply_markup=_bot_keyboard())
        )
        return
    pdf, filename, caption = result
    await _reply_with_retry(
        lambda: update.message.reply_document(
            pdf, filename=filename, caption=caption, parse_mode="HTML",
            reply_markup=_bot_keyboard(),
        )
    )


async def handle_post_report_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/post_report: posts the performance report to the report chat only,
    then confirms here - the /post_account counterpart."""
    if not settings.reports_separate:
        await update.message.reply_text(
            "No separate report channel is set (see /config) - use /report.",
            reply_markup=_bot_keyboard(),
        )
        return
    notifier: TelegramNotifier = context.bot_data["notifier"]
    try:
        result = await _performance_report(context.bot_data["client"])
        if result is None:
            reply = "Vault and perps tracking are both disabled - nothing to report."
        else:
            pdf, filename, caption = result
            sent = await notifier.send_document(pdf, filename, caption=caption, force=True, to="report")
            reply = "Report posted to the report channel." if sent else (
                "Posting to the report channel timed out - it may or may not have arrived."
            )
    except Exception as exc:
        log.error("Posting performance report failed: %s", exc)
        reply = f"Posting the report failed: {exc}"
    await _reply_with_retry(
        lambda: update.message.reply_text(reply, reply_markup=_bot_keyboard())
    )


def _bot_state() -> dict:
    try:
        return json.loads(REPORT_STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _save_bot_state(key: str, value) -> None:
    REPORT_STATE_FILE.write_text(json.dumps({**_bot_state(), key: value}))


def _last_weekly_report_week() -> str | None:
    return _bot_state().get("last_weekly_report")


async def _maybe_send_weekly_report(
    client: HyperliquidClient, notifier: TelegramNotifier, state: VaultState
) -> None:
    """Every Monday from 08:00 (local), once per ISO week: the performance
    report to both chats. A failed attempt is retried after
    WEEKLY_REPORT_RETRY_SECONDS, still only on that Monday."""
    now = datetime.now()
    if now.weekday() != WEEKLY_REPORT_WEEKDAY or now.hour < WEEKLY_REPORT_HOUR:
        return
    year, week, _ = now.isocalendar()
    key = f"{year}-W{week:02d}"
    if _last_weekly_report_week() == key:
        return
    if time.monotonic() - state.weekly_report_attempted_at < WEEKLY_REPORT_RETRY_SECONDS:
        return
    state.weekly_report_attempted_at = time.monotonic()
    result = await _performance_report(client, weekly=True)
    if result is not None:
        pdf, filename, caption = result
        if not await notifier.send_document(pdf, filename, caption=caption, force=True):
            raise RuntimeError("the report wasn't delivered to any chat")
        log.info("Weekly performance report sent")
    _save_bot_state("last_weekly_report", key)


def _profit_since_last_hype_buy(
    client: HyperliquidClient, perp_coins: set[str]
) -> tuple[float, int]:
    """Realized perps result (closed PnL after fees, plus funding) since the
    most recent HYPE spot buy, and that buy's time - the profit the next
    buy is split from. Without a buy in the fetched history, counts from
    the performance report's start."""
    start = _performance_start_ms()
    since = start - 30 * 86_400_000
    fills = client.get_user_fills_paginated(since)
    pair_name = client.get_spot_pair_name("HYPE")
    buys = [f["time"] for f in fills if f.get("coin") == pair_name and f.get("side") == "B"]
    last_buy = max(buys) if buys else start
    realized = performance.realized_cash(fills, client.get_user_funding_since(last_buy), perp_coins)
    return sum(amount for t, amount in realized if t > last_buy), last_buy


def _hype_buy_status(client: HyperliquidClient, perp_coins: set[str]) -> hype_dca.Status:
    """Everything the HYPE buy alert and /hype need, from live data (see
    src/hype_dca.py)."""
    now = datetime.now()
    price = float(client.get_mid_prices()["HYPE"])
    _, avg, low, high = hype_dca.below_daily_average(
        price, client.get_candles("HYPE", "1h", 24 * 3_600_000)
    )
    positions = client.get_user_open_positions()
    equity = client.get_user_account_equity()
    orders = [o for o in client.get_user_open_orders() if o.get("coin") in perp_coins]
    perps = hype_dca.check_perps(
        positions,
        equity,
        needs_fast_heartbeat(positions, orders, equity),
        HYPE_DCA_MAX_DRAWDOWN,
    )
    profit, last_buy = _profit_since_last_hype_buy(client, perp_coins)
    midnight = int(datetime(now.year, now.month, now.day).timestamp() * 1000)
    cash = client.get_user_cash_balance() or 0.0
    unrealized = sum(
        float(ap.get("position", {}).get("unrealizedPnl", 0) or 0) for ap in positions
    )
    return hype_dca.Status(
        price=price,
        tier=hype_dca.tier_amount(price, HYPE_DCA_MAX_PRICE, HYPE_DCA_STEP, HYPE_DCA_BASE_AMOUNT),
        band=hype_dca.tier_range(price, HYPE_DCA_MAX_PRICE, HYPE_DCA_STEP),
        avg=avg,
        low=low,
        high=high,
        perps=perps,
        bought_today=last_buy >= midnight,
        profit=profit,
        open_loss=min(unrealized, 0.0),
        last_buy_ms=last_buy,
        available=hype_dca.available(
            profit, unrealized, settings.hype_take_out_pct / 100, cash, settings.hype_base_usdc
        ),
        max_price=HYPE_DCA_MAX_PRICE,
    )


async def _maybe_alert_hype_buy(
    client: HyperliquidClient, notifier: TelegramNotifier, state: VaultState, perp_coins: set[str]
) -> None:
    """Once a day, to the private chat: a nudge to buy HYPE when every
    condition in hype_dca.Status.conditions holds - HYPE under the ladder's
    max price and below its 24h average, the perps account flat (or
    within the allowed drawdown and not over-extended), no
    HYPE bought yet today, and the full ladder amount available."""
    if not settings.hype_base_usdc or _in_quiet_hours():
        return
    if time.monotonic() - state.hype_dca_checked_at < HYPE_DCA_CHECK_SECONDS:
        return
    state.hype_dca_checked_at = time.monotonic()
    today = datetime.now().date().isoformat()
    if _bot_state().get("hype_buy_alert_date") == today:
        return
    status = await asyncio.to_thread(_hype_buy_status, client, perp_coins)
    if status.bought_today:
        _save_bot_state("hype_buy_alert_date", today)
        return
    if not status.ready:
        return
    msg = format_hype_buy_alert(status)
    log.info("HYPE buy alert: %s", msg)
    if await notifier.send(msg, to="private"):
        _save_bot_state("hype_buy_alert_date", today)


def _approved_coins(perp_coins: set[str]) -> set[str] | None:
    """The perps bot's own coin list (APPROVED_COINS_URL), or None if it
    isn't configured or can't be read."""
    if not APPROVED_COINS_URL:
        return None
    try:
        resp = requests.get(APPROVED_COINS_URL, timeout=COIN_LIST_TIMEOUT_SECONDS)
        resp.raise_for_status()
        coins, unknown = coin_list.to_perp_names(
            coin_list.parse_approved_coins(resp.content.decode("utf-8")), perp_coins
        )
    except Exception as exc:
        log.warning("Could not read the bot's coin list, using the last one: %s", exc)
        return None
    if unknown:
        log.warning("Approved coins not on Hyperliquid: %s", ", ".join(sorted(unknown)))
    return coins or None


def _traded_coins(
    client: HyperliquidClient,
    perp_coins: set[str],
    state: dict,
    positions: list[dict],
    orders: list[dict],
) -> tuple[set[str], set[str], dict]:
    """The coins the trading bot may trade: its approved coins from the wiki
    (_approved_coins), plus anything open or with resting orders now. If the
    wiki can't be read, the last list stands (traded_coins in
    REPORT_STATE_FILE). Without a configured wiki page: every perp coin ever
    traded on USER_ADDRESS, topped up from new fills since
    traded_coins_until_ms.
    Returns all coins, the ones not seen before (all of them on the first
    run), and the state updates to save. `positions`/`orders` are the
    current ones (orders already filtered to perps), passed in since the
    caller needs them anyway."""
    known = state.get("traded_coins")
    since = state.get("traded_coins_until_ms", 0)
    now_ms = int(time.time() * 1000)
    coins = set(known or [])
    approved = _approved_coins(perp_coins)
    from_fills = not APPROVED_COINS_URL or (approved is None and known is None)
    if approved is not None:
        coins = approved
    if from_fills:
        coins |= {f["coin"] for f in client.get_user_fills_paginated(since) if f.get("coin") in perp_coins}
    coins |= {ap["position"]["coin"] for ap in positions if float(ap["position"].get("szi", 0) or 0)}
    coins |= {o["coin"] for o in orders}
    new = coins - set(known) if known is not None else set(coins)
    # A few minutes' overlap, so a fill reported late isn't skipped.
    updates = {"traded_coins": sorted(coins)}
    if from_fills:
        updates["traded_coins_until_ms"] = now_ms - 5 * 60_000
    return coins, new, updates


def _fetch_announcements(query: str | None = None) -> list[delisting.Post]:
    """Recent posts of Hyperliquid's announcements channel, or with `query`
    the channel's search results for it."""
    resp = requests.get(
        delisting.CHANNEL_URL,
        params={"q": query} if query else None,
        timeout=ANNOUNCEMENTS_TIMEOUT_SECONDS,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    resp.raise_for_status()
    posts = delisting.parse_posts(resp.text)
    if not posts and not query:
        raise RuntimeError("no posts found - the announcements page layout may have changed")
    return posts


def _delisting_overview(client: HyperliquidClient, coins: set[str], title: str) -> str:
    """Every current warning sign for `coins` - past announcements (the
    channel's search, per coin), leverage tier and delisted status (perp
    meta) - for /delisting, the first run, and a
    coin the bot trades for the first time."""
    universe = {a["name"]: a for a in client.info.meta()["universe"]}
    rows = []
    for coin in sorted(coins):
        try:
            since = (datetime.now(timezone.utc) - NEWS_MAX_AGE).isoformat()
            posts = [p for p in _fetch_announcements(coin) if p.time >= since]
            matches = delisting.find_matches(posts, {coin})
        except Exception as exc:
            log.warning("Could not search announcements for %s: %s", coin, exc)
            matches = []
        asset = universe.get(coin)
        notes = delisting.risk_notes(coin, matches, asset)
        rows.append((coin, int(asset["maxLeverage"]) if asset else None, notes))
    return format_delisting_overview(title, rows)


def _delisting_alerts(client: HyperliquidClient, perp_coins: set[str]) -> tuple[list[str], dict]:
    """Messages for every new delisting signal on a coin the bot has ever
    traded, plus the state to remember once they're sent (REPORT_STATE_FILE)
    - saved by the caller only after sending, so a failed send is retried
    next check. A coin seen for the first time (every coin on the first run)
    gets a risk overview instead, and only has its current state recorded,
    so old posts and existing levels don't raise alerts. See
    src/delisting.py."""
    state = _bot_state()
    positions = client.get_user_open_positions()
    orders = [o for o in client.get_user_open_orders() if o.get("coin") in perp_coins]
    coins, new_coins, updates = _traded_coins(client, perp_coins, state, positions, orders)
    watched = coins - new_coins
    messages: list[str] = []

    if new_coins:
        first_run = state.get("traded_coins") is None
        title = (
            "Delisting risk overview"
            if first_run
            else f"New on the bot's coin list: {', '.join(sorted(new_coins))} - delisting risk check"
        )
        messages.append(_delisting_overview(client, new_coins, title))

    # Announcements channel - a failure here mustn't block the other checks
    try:
        posts = _fetch_announcements()
    except Exception as exc:
        log.warning("Could not read Hyperliquid announcements: %s", exc)
    else:
        last_seen = state.get("announcements_last_post")
        if last_seen is not None:
            new_posts = [p for p in posts if p.id > last_seen]
            for m in delisting.find_matches(new_posts, watched):
                messages.append(format_delisting_alert(m.coin, m.kind, positions, orders, match=m))
        updates["announcements_last_post"] = max(p.id for p in posts)

    # Perp meta: leverage cuts and delisted markets
    universe = client.info.meta()["universe"]
    known_leverage = state.get("max_leverage", {})
    known_delisted = set(state.get("delisted_seen", []))
    for change in delisting.meta_changes(universe, watched, known_leverage, known_delisted):
        messages.append(format_delisting_alert(change.coin, change.kind, positions, orders, change=change))
    traded = [a for a in universe if a.get("name") in coins]
    updates["max_leverage"] = {
        **known_leverage,
        **{a["name"]: int(a.get("maxLeverage", 0) or 0) for a in traded},
    }
    updates["delisted_seen"] = sorted(known_delisted | {a["name"] for a in traded if a.get("isDelisted")})

    return messages, updates


async def _maybe_check_delistings(
    client: HyperliquidClient, notifier: TelegramNotifier, state: VaultState, perp_coins: set[str]
) -> None:
    """Every DELISTING_CHECK_SECONDS: alert the private chat, past quiet
    hours, about any sign a coin the trading bot has traded could get
    delisted, so it can be taken out of the bot's coin list in time."""
    if time.monotonic() - state.delisting_checked_at < DELISTING_CHECK_SECONDS:
        return
    state.delisting_checked_at = time.monotonic()
    messages, updates = await asyncio.to_thread(_delisting_alerts, client, perp_coins)
    for msg in messages:
        log.warning("Delisting alert: %s", msg)
        if not await notifier.send(msg, force=True, to="private"):
            return  # not remembered, so it's raised again next check
    for key, value in updates.items():
        _save_bot_state(key, value)


async def handle_delisting_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/delisting: the delisting risk overview for every coin the trading
    bot has traded, on demand."""
    client = context.bot_data["client"]
    try:
        def build() -> str:
            perp_coins = client.get_perp_coin_names()
            orders = [o for o in client.get_user_open_orders() if o.get("coin") in perp_coins]
            coins, _, _ = _traded_coins(
                client, perp_coins, _bot_state(), client.get_user_open_positions(), orders
            )
            return _delisting_overview(client, coins, "Delisting risk overview")
        text = await asyncio.to_thread(build)
    except Exception as exc:
        log.error("Delisting overview failed: %s", exc)
        text = f"Couldn't build the delisting overview: {exc}"
    await _reply_with_retry(
        lambda: update.message.reply_text(
            text, parse_mode="HTML", reply_markup=_bot_keyboard(), disable_web_page_preview=True
        )
    )


def _fetch_coin_news(coin: str) -> news.CoinNews | None:
    resp = requests.get(
        news.page_url(coin), timeout=NEWS_TIMEOUT_SECONDS, headers={"User-Agent": "Mozilla/5.0"}
    )
    resp.raise_for_status()
    return news.parse_page(resp.text)


_coin_names: dict[str, str] = {}


def _coin_name(coin: str) -> str:
    """The coin's name as headlines write it, from its CryptoPanic page
    (cached), or news.HEADLINE_NAMES. Empty if unavailable; the ticker alone
    is then searched."""
    if known := news.HEADLINE_NAMES.get(news.plain_ticker(coin)):
        return known
    if coin not in _coin_names:
        try:
            page = _fetch_coin_news(coin)
        except Exception as exc:
            log.warning("Could not look up the name of %s: %s", coin, exc)
            return ""
        _coin_names[coin] = danger.short_name(page.name.split(" $")[0]) if page else ""
    return _coin_names[coin]


def _coin_articles(
    coin: str, lookback: timedelta, danger_terms_only: bool = False
) -> list[danger.Article]:
    """Google News articles naming `coin` within `lookback`, newest first.
    `danger_terms_only` does just the search on danger.DANGER_TERMS."""
    ticker = news.plain_ticker(coin)
    name = _coin_name(coin)
    who = f'("{name}" OR "{ticker}")' if name and name != ticker else f'"{ticker}"'
    hours = math.ceil(lookback / timedelta(hours=1)) + 1
    articles = []
    for terms in ("", f" {danger.DANGER_TERMS}")[1 if danger_terms_only else 0 :]:
        for attempt in range(2):
            resp = requests.get(
                danger.FEED_URL,
                params={"q": f"{who} crypto{terms} when:{hours}h", "hl": "en-US", "gl": "US", "ceid": "US:en"},
                timeout=NEWS_TIMEOUT_SECONDS,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            if resp.status_code != 429 or attempt:
                break
            time.sleep(NEWS_RATE_LIMIT_RETRY_SECONDS)
        resp.raise_for_status()
        articles += danger.parse_feed(resp.text)
    since = datetime.now(timezone.utc) - lookback
    return danger.about_coin([a for a in articles if a.time >= since], ticker, name)


def _find_danger(coin: str, articles: list[danger.Article]) -> list[tuple[danger.Article, str]]:
    return danger.find_danger(articles, news.plain_ticker(coin), _coin_name(coin))


def _ai_verdict(
    coin: str, articles: list[danger.Article], keys: set[str], state: VaultState
) -> ai_news.Verdict | None:
    """Claude's verdict on `articles`: the last one if it already covered the
    headlines in `keys`, else a new one. None if Claude can't be asked."""
    judged, verdict = state.news_judged.get(coin, (set(), None))
    if verdict is not None and keys <= judged:
        return verdict
    try:
        verdict = ai_news.assess(news.plain_ticker(coin), _coin_name(coin), articles, AI_NEWS_MODEL)
    except Exception as exc:
        log.error("AI news check for %s failed: %s", coin, exc)
        state.ai_news_failures += 1
        state.ai_news_error = exc
        return None
    log.info("AI news check for %s: %s - %s", coin, verdict.level, verdict.reason)
    state.ai_news_failures = 0
    state.ai_news_error = None
    state.news_judged[coin] = (keys, verdict)
    return verdict


def _judge_news(
    coin: str, state: VaultState, watchlist: bool = False
) -> tuple[list[tuple[danger.Article, str]], str | None] | None:
    """Whether the news about `coin` is dangerous: None if not, else the
    headlines to show and Claude's reason. Claude judges the last day's
    headlines whenever there's a new one, else its last verdict stands; if it
    can't, the keyword filter decides instead (a burst of dangerous
    headlines, reason None). For a `watchlist` coin (no position) Claude is
    only asked about headlines the keyword filter flags, to spare the plan's
    usage limit."""
    articles = _coin_articles(coin, AI_NEWS_LOOKBACK, danger_terms_only=watchlist)
    found = _find_danger(coin, articles)
    relevant = [a for a, _ in found] if watchlist else articles
    if not relevant:
        return None
    if AI_NEWS_MODEL:
        keys = {danger.title_key(a.title) for a in relevant}
        verdict = _ai_verdict(coin, articles, keys, state)
        if verdict:
            if verdict.level != "dangerous":
                return None
            return found or [(a, "") for a in articles], verdict.reason
    since = datetime.now(timezone.utc) - DANGER_LOOKBACK
    recent = [(a, reason) for a, reason in found if a.time >= since]
    return (recent, None) if danger.has_burst(recent, DANGER_WINDOW, DANGER_MIN_OUTLETS) else None


def _large_positions(client: HyperliquidClient) -> list[tuple[str, str, float, list[dict], list[dict]]]:
    """(coin, side, exposure, positions, orders) for every open position on a
    tracked side with exposure above DANGER_MIN_EXPOSURE."""
    sides = []
    if settings.vault_tracking_enabled:
        base = _vault_value(client.get_margin_summary())
        sides.append(("Vault", client.get_open_positions(), base, client.get_open_orders))
    if settings.perps_tracking_enabled:
        base = client.get_user_account_equity()
        sides.append(("Perps", client.get_user_open_positions(), base, client.get_user_open_orders))
    large = []
    for side, positions, base, get_orders in sides:
        for ap in positions:
            pos = ap.get("position", {})
            if not base or float(pos.get("szi", 0) or 0) == 0:
                continue
            exposure = float(pos.get("positionValue", 0) or 0) / base
            if exposure > DANGER_MIN_EXPOSURE:
                large.append((pos["coin"], side, exposure, positions, get_orders()))
    return large


def _danger_alerts(client: HyperliquidClient, state: VaultState) -> list[tuple[str, str]]:
    """(coin, message) for every large position with dangerous news. Within
    DANGER_COOLDOWN of a coin's last alert it's left out, and after that it
    needs a headline newer than that alert."""
    alerted = _bot_state().get("danger_alerted", {})
    alerts = []
    for coin, side, exposure, positions, orders in _large_positions(client):
        last = alerted.get(coin, 0)
        if time.time() - last < DANGER_COOLDOWN.total_seconds():
            continue
        try:
            judged = _judge_news(coin, state)
        except Exception as exc:
            log.error("Danger news for %s failed: %s", coin, exc)
            state.news_feed_failures += 1
            continue
        state.news_feed_failures = 0
        if judged and judged[0][0][0].time.timestamp() > last:
            found, reason = judged
            alerts.append(
                (
                    coin,
                    format_danger_alert(
                        coin, side, exposure, found, NEWS_MAX_ITEMS, positions, orders, reason
                    ),
                )
            )
    return alerts


def _watchlist_alerts(client: HyperliquidClient, state: VaultState) -> Iterator[tuple[str, str]]:
    """(coin, message) for every coin the perps bot trades (the delisting
    watch's list) but has no position in, with dangerous news. A coin in
    position is left to _danger_alerts, so it stays silent while small."""
    saved = _bot_state()
    alerted = saved.get("watchlist_alerted", {})
    in_position = set(_active_coins(client.get_user_open_positions()))
    for coin in saved.get("traded_coins", []):
        if coin in in_position:
            continue
        if time.time() - alerted.get(coin, 0) < WATCHLIST_COOLDOWN.total_seconds():
            continue
        time.sleep(WATCHLIST_PAUSE_SECONDS)
        try:
            judged = _judge_news(coin, state, watchlist=True)
        except Exception as exc:
            log.error("Danger news for %s failed: %s", coin, exc)
            state.news_feed_failures += 1
            continue
        state.news_feed_failures = 0
        if judged:
            yield coin, format_watchlist_alert(coin, judged[0], NEWS_MAX_ITEMS, judged[1])


async def _send_danger_alert(notifier: TelegramNotifier, key: str, coin: str, msg: str) -> None:
    """Send to the private chat, past quiet hours, and remember when under
    `key` in REPORT_STATE_FILE. If it fails it's raised again next check."""
    log.warning("Danger news alert: %s", msg)
    try:
        sent = await notifier.send(msg, force=True, to="private")
    except Exception as exc:
        log.error("Danger news alert for %s wasn't sent: %s", coin, exc)
        return
    if sent:
        _save_bot_state(key, {**_bot_state().get(key, {}), coin: time.time()})


async def _maybe_alert_danger_news(
    client: HyperliquidClient, notifier: TelegramNotifier, state: VaultState
) -> None:
    """Every DANGER_CHECK_SECONDS: warn about news that could sink a coin for
    good while a large position is open in it."""
    if time.monotonic() - state.danger_news_checked_at < DANGER_CHECK_SECONDS:
        return
    state.danger_news_checked_at = time.monotonic()
    for coin, msg in await asyncio.to_thread(_danger_alerts, client, state):
        await _send_danger_alert(notifier, "danger_alerted", coin, msg)


async def _maybe_alert_watchlist_news(
    client: HyperliquidClient, notifier: TelegramNotifier, state: VaultState
) -> None:
    """Every WATCHLIST_CHECK_SECONDS: the same for the perps bot's other
    coins, without a position."""
    if not settings.perps_tracking_enabled:
        return
    if time.monotonic() - state.watchlist_checked_at < WATCHLIST_CHECK_SECONDS:
        return
    state.watchlist_checked_at = time.monotonic()
    # One coin per step, so a warning goes out as soon as it's found.
    alerts = _watchlist_alerts(client, state)
    while (alert := await asyncio.to_thread(next, alerts, None)) is not None:
        await _send_danger_alert(notifier, "watchlist_alerted", *alert)


async def _run_watchlist_check(
    client: HyperliquidClient, notifier: TelegramNotifier, state: VaultState
) -> None:
    try:
        await _maybe_alert_watchlist_news(client, notifier, state)
    except Exception as exc:
        log.error("Watchlist news check error: %s", exc)


async def _report_feed_problem(notifier: TelegramNotifier, state: VaultState) -> None:
    """Tell the private chat once when Google News stays unreadable: without
    it neither Claude nor the keyword filter sees any news."""
    if state.news_feed_failures == 0:
        state.news_feed_reported = False
    elif state.news_feed_failures >= NEWS_FEED_FAILURES_REPORTED and not state.news_feed_reported:
        state.news_feed_reported = await notifier.send(
            "<b>⚠️ News watch isn't working</b>\nGoogle News can't be read, so there are no danger "
            "alerts from the news for now. It keeps trying.",
            to="private",
        )


async def _report_ai_problem(notifier: TelegramNotifier, state: VaultState) -> None:
    """Tell the private chat, once per problem, that the AI news check
    stopped working and why, and once when it works again. A login or usage
    limit problem is reported at once, anything else (e.g. a network hiccup)
    only when it persists. Held during quiet hours, then sent."""
    exc = state.ai_news_error
    if exc is None:
        if state.ai_news_reported and await notifier.send(
            "<b>AI news check works again</b>", to="private"
        ):
            state.ai_news_reported = ""
        return
    if isinstance(exc, ai_news.LoginError):
        kind, text = "login", (
            "Claude rejects the bot's login: the token is wrong, expired or revoked. Run "
            "<code>claude setup-token</code> on the Pi, put the new token in .env as "
            "CLAUDE_CODE_OAUTH_TOKEN and restart the bot."
        )
    elif isinstance(exc, ai_news.LimitError):
        kind, text = "limit", (
            "Your Claude plan's usage limit is reached. It works again by itself once the limit resets."
        )
    elif state.ai_news_failures >= AI_NEWS_FAILURES_REPORTED:
        kind, text = "other", "It keeps failing."
    else:
        return
    if kind == state.ai_news_reported:
        return
    if await notifier.send(
        f"<b>⚠️ AI news check isn't working</b>\n{text}\n"
        f"Until then the keyword filter watches the news.\n\n<i>{html.escape(str(exc))}</i>",
        to="private",
    ):
        state.ai_news_reported = kind


async def _check_ai_login(state: VaultState) -> None:
    """At startup, then daily (hourly while something's wrong): whether
    Claude still answers, so an expired token shows up before it's needed."""
    interval = 3600 if state.ai_news_error else AI_LOGIN_CHECK_SECONDS
    if not AI_NEWS_MODEL or time.monotonic() - state.ai_login_checked_at < interval:
        return
    state.ai_login_checked_at = time.monotonic()
    try:
        await asyncio.to_thread(ai_news.check_login)
    except Exception as exc:
        log.error("AI login check failed: %s", exc)
        state.ai_news_failures += 1
        state.ai_news_error = exc
    else:
        log.info("AI login check: OK")
        state.ai_news_failures = 0
        state.ai_news_error = None


async def _run_danger_news_check(
    client: HyperliquidClient, notifier: TelegramNotifier, state: VaultState
) -> None:
    try:
        await _maybe_alert_danger_news(client, notifier, state)
    except Exception as exc:
        log.error("Danger news check error: %s", exc)
    try:
        await _check_ai_login(state)
        await _report_ai_problem(notifier, state)
        await _report_feed_problem(notifier, state)
    except Exception as exc:
        log.error("AI login check error: %s", exc)


def _news_check_section(coin: str, state: VaultState) -> str:
    """/news' first part: Claude's verdict on the last 24 hours, and the
    headlines the keyword filter flagged."""
    articles = _coin_articles(coin, AI_NEWS_LOOKBACK)
    found = _find_danger(coin, articles)
    title = f"<b>{html.escape(coin)} news check, last 24 hours</b>\n"
    flagged = format_danger_headlines(found, NEWS_MAX_ITEMS) if found else ""
    if not articles:
        return f"✅ {title}No news about this coin."
    if AI_NEWS_MODEL:
        verdict = _ai_verdict(coin, articles, {danger.title_key(a.title) for a in articles}, state)
        if verdict is None:
            title += "<i>The AI check isn't available, this is the keyword filter.</i>\n"
        else:
            icon, label = {
                "dangerous": ("🚨", "Dangerous"),
                "watch": ("⚠️", "Worth watching"),
                "harmless": ("✅", "Harmless"),
            }[verdict.level]
            text = f"{icon} {title}{label}: {html.escape(verdict.reason)}"
            return f"{text}\n{flagged}" if flagged and verdict.level != "harmless" else text
    if found:
        return f"🚨 {title}{flagged}"
    return f"✅ {title}No headlines about hacks, delistings, insolvency or the like."


def _coins_in_position(client: HyperliquidClient) -> list[str]:
    """Every coin with an open position on a tracked side."""
    coins: list[str] = []
    if settings.vault_tracking_enabled:
        coins += _active_coins(client.get_open_positions())
    if settings.perps_tracking_enabled:
        coins += _active_coins(client.get_user_open_positions())
    return list(dict.fromkeys(coins))


def _refresh_news(client: HyperliquidClient, state: VaultState) -> None:
    """Scan the news of every coin in position whose last scan is older than
    NEWS_REFRESH_SECONDS, for /news to show. If a source can't be read, the
    previous scan is kept, with its own time."""
    coins = _coins_in_position(client)
    for gone in set(state.news_scanned_at) - set(coins):
        del state.news_scanned_at[gone]
        state.news_snapshots.pop(gone, None)
    for coin in coins:
        if time.monotonic() - state.news_scanned_at.get(coin, float("-inf")) < NEWS_REFRESH_SECONDS:
            continue
        state.news_scanned_at[coin] = time.monotonic()
        parts, failed = [], False
        try:
            parts.append(_news_check_section(coin, state))
        except Exception as exc:
            log.error("Danger news for %s failed: %s", coin, exc)
            parts.append(f"<b>{html.escape(coin)} news check</b>\nCouldn't read Google News.")
            failed = True
        try:
            page = _fetch_coin_news(coin)
            if page:
                since = datetime.now(timezone.utc) - NEWS_MAX_AGE
                page.headlines = [h for h in page.headlines if h.time >= since]
            parts.append(format_coin_news(coin, page, NEWS_MAX_ITEMS))
        except Exception as exc:
            log.error("Fetching news for %s failed: %s", coin, exc)
            parts.append(f"<b>{html.escape(coin)} news</b>\nCouldn't read CryptoPanic.")
            failed = True
        if not failed or coin not in state.news_snapshots:
            state.news_snapshots[coin] = (time.time(), "\n\n".join(parts))


async def _run_news_refresh(client: HyperliquidClient, state: VaultState) -> None:
    try:
        await asyncio.to_thread(_refresh_news, client, state)
    except Exception as exc:
        log.error("News refresh error: %s", exc)


def _news_message(client: HyperliquidClient, state: VaultState) -> str:
    """/news from the last background scan; only the open positions are
    looked up now."""
    coins = _coins_in_position(client)
    if not coins:
        return "There's no open position."
    parts = []
    for coin in coins:
        snapshot = state.news_snapshots.get(coin)
        if snapshot is None:
            parts.append(
                f"<b>{html.escape(coin)} news</b>\nThe first scan is still running, "
                "try again in a minute."
            )
            continue
        scanned, text = snapshot
        minutes = int((time.time() - scanned) // 60)
        age = "just now" if minutes < 1 else f"{minutes} min ago"
        parts.append(f"{text}\n\n<i>Scanned {age}. CryptoPanic's free page runs a day or more behind.</i>")
    return "\n\n".join(parts)


async def handle_news_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/news: the last background scan of the news about the coin in
    position: Claude's verdict and the latest CryptoPanic headlines."""
    try:
        text = await asyncio.to_thread(
            _news_message, context.bot_data["client"], context.bot_data["state"]
        )
    except Exception as exc:
        log.error("News failed: %s", exc)
        text = "Couldn't get the open positions, try again in a moment."
    await _reply_with_retry(
        lambda: update.message.reply_text(
            text, parse_mode="HTML", reply_markup=_bot_keyboard(), disable_web_page_preview=True
        )
    )


async def handle_hype_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/hype: the HYPE buy figures on demand - what can be taken out, today's
    ladder amount, and which of the alert's conditions hold right now."""
    if not settings.hype_base_usdc:
        text = "The HYPE buy alert is off (no initial investment set, see /config)."
    else:
        try:
            status = await asyncio.to_thread(
                _hype_buy_status, context.bot_data["client"], context.bot_data["client"].get_perp_coin_names()
            )
            text = format_hype_buy_alert(status)
        except Exception as exc:
            log.error("HYPE buy status failed: %s", exc)
            text = f"Couldn't work out the HYPE buy figures: {exc}"
    await _reply_with_retry(
        lambda: update.message.reply_text(text, parse_mode="HTML", reply_markup=_bot_keyboard())
    )


async def handle_post_account_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """/post_account: posts the /account message to the report chat
    (settings.report_chat_id, e.g. a channel) instead of replying here, then
    confirms in this chat. Forced past quiet hours, since it was asked for."""
    if not settings.reports_separate:
        await update.message.reply_text(
            "No separate report channel is set (see /config) - use /account.",
            reply_markup=_bot_keyboard(),
        )
        return
    notifier: TelegramNotifier = context.bot_data["notifier"]
    try:
        text, chart = await _account_message(context.bot_data["client"], context.bot_data["state"])
        if chart:
            sent = await notifier.send_photo(
                chart, caption=text, force=True, caption_above=True, to="report"
            )
        else:
            sent = await notifier.send(text, force=True, to="report")
        reply = "Account posted to the report channel." if sent else (
            "Posting to the report channel timed out - it may or may not have arrived."
        )
    except Exception as exc:
        log.error("Posting account to report chat failed: %s", exc)
        reply = f"Posting to the report channel failed: {exc}"
    await _reply_with_retry(
        lambda: update.message.reply_text(reply, reply_markup=_bot_keyboard())
    )


def _is_authorized(update: Update) -> bool:
    """CallbackQueryHandler and the plain-text reply handler both process
    every incoming update regardless of chat - unlike CommandHandler, they
    don't take a `filters=` argument to scope that at registration time -
    so each callback checks this itself instead, matching every other
    handler's `filters.Chat(int(TELEGRAM_CHAT_ID))` restriction.
    """
    chat = update.effective_chat
    return chat is not None and chat.id == int(TELEGRAM_CHAT_ID)


def _config_menu_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Restart bot", callback_data="config:restart")],
            [InlineKeyboardButton("Show vault address", callback_data="config:show_vault")],
            [InlineKeyboardButton("Update vault address", callback_data="config:vault")],
            [InlineKeyboardButton("Show user address", callback_data="config:show_user")],
            [InlineKeyboardButton("Update user address", callback_data="config:user")],
            [InlineKeyboardButton("Show report channel", callback_data="config:show_report")],
            [InlineKeyboardButton("Update report channel", callback_data="config:report")],
            [InlineKeyboardButton("Show heartbeat interval", callback_data="config:show_heartbeat")],
            [InlineKeyboardButton("Update heartbeat interval", callback_data="config:heartbeat")],
            [
                InlineKeyboardButton(
                    "Show fast heartbeat interval", callback_data="config:show_heartbeat_fast"
                )
            ],
            [
                InlineKeyboardButton(
                    "Update fast heartbeat interval", callback_data="config:heartbeat_fast"
                )
            ],
            [InlineKeyboardButton("Show quiet hours", callback_data="config:show_quiet_hours")],
            [InlineKeyboardButton("Update quiet hours", callback_data="config:quiet_start")],
            [InlineKeyboardButton("Show HYPE take-out %", callback_data="config:show_hype_pct")],
            [InlineKeyboardButton("Update HYPE take-out %", callback_data="config:hype_pct")],
            [InlineKeyboardButton("Show initial investment", callback_data="config:show_hype_base")],
            [InlineKeyboardButton("Update initial investment", callback_data="config:hype_base")],
            [
                InlineKeyboardButton(
                    f"Vault tracking: {'ON' if settings.vault_tracking_enabled else 'OFF'} (tap to "
                    f"{'disable' if settings.vault_tracking_enabled else 'enable'})",
                    callback_data="config:toggle_vault",
                )
            ],
            [
                InlineKeyboardButton(
                    f"Perps tracking: {'ON' if settings.perps_tracking_enabled else 'OFF'} (tap to "
                    f"{'disable' if settings.perps_tracking_enabled else 'enable'})",
                    callback_data="config:toggle_perps",
                )
            ],
        ]
    )


def _update_setting(
    context: ContextTypes.DEFAULT_TYPE, attr: str, env_key: str, value, env_value: str
) -> None:
    """Apply a /config change live (the shared `settings` object), persist it
    to .env so it survives a restart, and wake the poll loop so anything
    that depends on it (address, tracking toggle) is applied right away."""
    setattr(settings, attr, value)
    set_key(find_dotenv(), env_key, env_value)
    log.info("Config: %s set to %s", env_key, env_value)
    context.bot_data["wake_event"].set()


async def handle_config_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Entry point for the configuration submenu: an inline keyboard (not
    the persistent reply keyboard, since these are one-off actions rather
    than something to keep on hand) offering a restart, read-only lookups
    of the vault/user address, heartbeat intervals, and quiet-hours window
    currently in effect, updates to any of those, and vault/perps tracking
    toggles. Every update takes effect live, without a restart: it's
    written to the shared `settings` object (read on every use) and to
    .env (set_key, so the rest of the file is left untouched) so it
    survives the next restart. Changes that invalidate tracking state (an
    address, a tracking toggle) are applied by the poll loop's
    _apply_config_changes between cycles, woken right away via wake_event.
    """
    await update.message.reply_text(
        "<b>Configuration</b>",
        parse_mode="HTML",
        reply_markup=_config_menu_markup(),
    )


async def handle_config_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if not _is_authorized(update):
        return
    state: VaultState = context.bot_data["state"]
    action = query.data.split(":", 1)[1]

    if action == "restart":
        await query.edit_message_text("🔄 Restarting bot...")
        context.bot_data["shutdown_event"].set()
        context.bot_data["wake_event"].set()
    elif action in ("show_vault", "show_user"):
        label = "Vault" if action == "show_vault" else "User"
        address = settings.vault_address if action == "show_vault" else settings.user_address
        await query.edit_message_text(
            f"{label} monitored:\n<code>{address}</code>",
            parse_mode="HTML",
            reply_markup=_config_menu_markup(),
        )
    elif action in ("vault", "user"):
        state.pending_config_update = action
        label = "vault" if action == "vault" else "user"
        await query.edit_message_text(
            f"Send the new {label} address (0x...).",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Cancel", callback_data="config:cancel")]]
            ),
        )
    elif action == "show_report":
        current = (
            f"<code>{settings.report_chat_id}</code>"
            if settings.reports_separate
            else "this chat (no separate channel)"
        )
        await query.edit_message_text(
            f"Reports are posted to: {current}",
            parse_mode="HTML",
            reply_markup=_config_menu_markup(),
        )
    elif action == "report":
        state.pending_config_update = action
        await query.edit_message_text(
            "Send the report channel's chat ID (-100...) or @username. The bot must be an "
            "admin there with permission to post - a test message is posted to check.\n"
            "Send <code>off</code> to post reports in this chat again.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Cancel", callback_data="config:cancel")]]
            ),
        )
    elif action == "show_heartbeat":
        await query.edit_message_text(
            f"Heartbeat interval: <code>{settings.heartbeat_interval_seconds}</code> seconds",
            parse_mode="HTML",
            reply_markup=_config_menu_markup(),
        )
    elif action == "show_heartbeat_fast":
        await query.edit_message_text(
            f"Fast heartbeat interval: <code>{settings.heartbeat_fast_interval_seconds}</code> seconds",
            parse_mode="HTML",
            reply_markup=_config_menu_markup(),
        )
    elif action == "show_quiet_hours":
        await query.edit_message_text(
            f"Quiet hours: <code>{settings.quiet_hours_start:02d}:00-{settings.quiet_hours_end:02d}:00</code> local time",
            parse_mode="HTML",
            reply_markup=_config_menu_markup(),
        )
    elif action == "show_hype_pct":
        await query.edit_message_text(
            f"HYPE take-out: <code>{settings.hype_take_out_pct}%</code> of the profit since the last HYPE buy",
            parse_mode="HTML",
            reply_markup=_config_menu_markup(),
        )
    elif action == "hype_pct":
        state.pending_config_update = action
        await query.edit_message_text(
            "Send the percentage (1-100) of the profit since the last HYPE buy that can be "
            "taken out to buy HYPE. The rest stays in the perps wallet.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Cancel", callback_data="config:cancel")]]
            ),
        )
    elif action == "show_hype_base":
        current = (
            f"<code>${settings.hype_base_usdc:,.2f}</code>"
            if settings.hype_base_usdc
            else "not set (HYPE buy alert is off)"
        )
        await query.edit_message_text(
            f"Initial investment, never used for HYPE buys: {current}",
            parse_mode="HTML",
            reply_markup=_config_menu_markup(),
        )
    elif action == "hype_base":
        state.pending_config_update = action
        await query.edit_message_text(
            "Send the new initial investment in USDC, e.g. 19100. HYPE buys never take the "
            "wallet below it.\nSend <code>off</code> to turn the HYPE buy alert off.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Cancel", callback_data="config:cancel")]]
            ),
        )
    elif action in ("heartbeat", "heartbeat_fast"):
        state.pending_config_update = action
        label = "normal" if action == "heartbeat" else "fast"
        await query.edit_message_text(
            f"Send the new {label} heartbeat interval in seconds.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Cancel", callback_data="config:cancel")]]
            ),
        )
    elif action == "quiet_start":
        state.pending_config_update = action
        await query.edit_message_text(
            "Send the quiet-hours start hour (0-23, local time).",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Cancel", callback_data="config:cancel")]]
            ),
        )
    elif action in ("toggle_vault", "toggle_perps"):
        # Applied live: the poll loop's _apply_config_changes reseeds a
        # re-enabled side from scratch (fill cursor at "now"), so nothing
        # that happened while it was off gets replayed.
        attr, label, key = (
            ("vault_tracking_enabled", "Vault", "VAULT_TRACKING_ENABLED")
            if action == "toggle_vault"
            else ("perps_tracking_enabled", "Perps", "PERPS_TRACKING_ENABLED")
        )
        enabled = not getattr(settings, attr)
        _update_setting(context, attr, key, enabled, "true" if enabled else "false")
        # Redraw the menu so the button shows the new state.
        await query.edit_message_text(
            "<b>Configuration</b>", parse_mode="HTML", reply_markup=_config_menu_markup()
        )
        # A separate message, since only a new message (not an edit) can
        # carry the reply keyboard, whose /vault or /perps button follows
        # the toggle.
        await query.message.reply_text(
            f"{label} tracking {'enabled' if enabled else 'disabled'}.",
            reply_markup=_bot_keyboard(),
        )
    elif action == "cancel":
        state.pending_config_update = None
        state.pending_quiet_hours_start = None
        await query.edit_message_text("Cancelled.")


async def handle_config_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catches the plain-text value a user sends after tapping one of
    /config's "Update ..." buttons (vault/user address, either heartbeat
    interval, HYPE take-out %, initial investment, or the quiet-hours window) - an ad-hoc pending-flag flow
    (state.pending_config_update) rather than a full ConversationHandler,
    since this bot only ever talks to one chat and doesn't need
    general-purpose multi-step conversation tracking. Quiet hours needs two
    values, so "quiet_start" transitions straight to "quiet_end" instead of
    applying after the first reply - state.pending_quiet_hours_start holds
    the start value in between. A no-op whenever nothing is pending, so it
    doesn't interfere with any other message.
    """
    if not _is_authorized(update):
        return
    state: VaultState = context.bot_data["state"]
    pending = state.pending_config_update
    if not pending:
        return

    text = (update.message.text or "").strip()
    cancel_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Cancel", callback_data="config:cancel")]]
    )

    if pending in ("vault", "user"):
        if not _ADDRESS_RE.match(text):
            await update.message.reply_text(
                "That doesn't look like a valid address (expected 0x followed by 40 hex characters)."
                " Send it again, or tap Cancel above."
            )
            return
        attr, key = (
            ("vault_address", "VAULT_ADDRESS")
            if pending == "vault"
            else ("user_address", "USER_ADDRESS")
        )
        _update_setting(context, attr, key, text, text)
        state.pending_config_update = None
        await update.message.reply_text(
            f"{key} updated - tracking switches over now.", reply_markup=_bot_keyboard()
        )
        return

    if pending == "report":
        if text.lower() in ("off", "none", "-"):
            chat_id = ""
        else:
            # Resolve (an @username to its numeric id) and post a test
            # message before saving, so a wrong id or missing admin rights
            # shows up here rather than as silently lost reports.
            try:
                chat = await context.bot.get_chat(text)
                await context.bot.send_message(
                    chat_id=chat.id, text="✅ Vault bot reports will be posted here."
                )
            except Exception as exc:
                await update.message.reply_text(
                    f"Couldn't post to that chat ({exc}). Check the ID and that the bot is an "
                    "admin with permission to post, then send it again, or tap Cancel above."
                )
                return
            chat_id = "" if str(chat.id) == TELEGRAM_CHAT_ID else str(chat.id)
        _update_setting(context, "report_chat_id", "TELEGRAM_REPORT_CHAT_ID", chat_id, chat_id)
        state.pending_config_update = None
        await update.message.reply_text(
            f"Reports now go to {chat_id or 'this chat'}.", reply_markup=_bot_keyboard()
        )
        return

    if pending in ("heartbeat", "heartbeat_fast"):
        if not text.isdigit() or int(text) <= 0:
            await update.message.reply_text(
                "That doesn't look like a valid number of seconds (expected a positive integer)."
                " Send it again, or tap Cancel above."
            )
            return
        attr, key = (
            ("heartbeat_interval_seconds", "HEARTBEAT_INTERVAL_SECONDS")
            if pending == "heartbeat"
            else ("heartbeat_fast_interval_seconds", "HEARTBEAT_FAST_INTERVAL_SECONDS")
        )
        _update_setting(context, attr, key, int(text), text)
        state.pending_config_update = None
        await update.message.reply_text(f"{key} updated.", reply_markup=_bot_keyboard())
        return

    if pending == "hype_pct":
        number = text.removesuffix("%").strip()
        if not re.fullmatch(r"[0-9]{1,3}", number) or not 1 <= int(number) <= 100:
            await update.message.reply_text(
                "That doesn't look like a valid percentage (expected a whole number from 1 to 100)."
                " Send it again, or tap Cancel above."
            )
            return
        pct = int(number)
        _update_setting(context, "hype_take_out_pct", "HYPE_DCA_TAKE_OUT_PCT", pct, str(pct))
        state.pending_config_update = None
        await update.message.reply_text(
            f"HYPE take-out updated to {pct}% of the profit.", reply_markup=_bot_keyboard()
        )
        return

    if pending == "hype_base":
        number = "0" if text.lower() == "off" else text.removeprefix("$").strip()
        # Commas only as thousands separators, so "19,1" isn't read as 191.
        if not re.fullmatch(r"([0-9]{1,9}|[0-9]{1,3}(,[0-9]{3}){1,2})(\.[0-9]{1,2})?", number) or (
            float(number.replace(",", "")) == 0 and text.lower() != "off"
        ):
            await update.message.reply_text(
                "That doesn't look like a valid amount (expected a number above 0, like 19100)."
                " Send it again, or tap Cancel above."
            )
            return
        number = number.replace(",", "")
        amount = float(number)
        _update_setting(context, "hype_base_usdc", "HYPE_DCA_BASE_USDC", amount, number)
        state.pending_config_update = None
        # The fresh keyboard gains or loses /hype with it.
        await update.message.reply_text(
            f"Initial investment updated to ${amount:,.2f}."
            if amount
            else "HYPE buy alert turned off.",
            reply_markup=_bot_keyboard(),
        )
        return

    if pending in ("quiet_start", "quiet_end"):
        if not text.lstrip("-").isdigit() or not (0 <= int(text) <= 23):
            await update.message.reply_text(
                "That doesn't look like a valid hour (expected an integer from 0 to 23)."
                " Send it again, or tap Cancel above."
            )
            return
        hour = int(text)
        if pending == "quiet_start":
            state.pending_quiet_hours_start = hour
            state.pending_config_update = "quiet_end"
            await update.message.reply_text(
                "Send the quiet-hours end hour (0-23, local time).", reply_markup=cancel_markup
            )
            return
        start = state.pending_quiet_hours_start
        _update_setting(context, "quiet_hours_start", "QUIET_HOURS_START", start, str(start))
        _update_setting(context, "quiet_hours_end", "QUIET_HOURS_END", hour, str(hour))
        state.pending_config_update = None
        state.pending_quiet_hours_start = None
        await update.message.reply_text(
            f"Quiet hours updated to {start:02d}:00-{hour:02d}:00.", reply_markup=_bot_keyboard()
        )
        return


async def _seed_vault(
    client: HyperliquidClient, notifier: TelegramNotifier, state: VaultState
) -> None:
    """(Re)start vault tracking: seed first-entry prices and order numbers
    from fill history and send the "Vault monitor started" summary. Run by
    the poll loop at startup and again whenever /config re-enables vault
    tracking or changes an address (after state.reset_vault())."""
    startup_positions = client.get_open_positions()
    startup_vault_value = _vault_value(client.get_margin_summary())
    startup_equity = _user_equity(client.get_vault_details())

    # Seed the true first-fill price for positions already open when the bot
    # starts (e.g. after downtime) from fill history, so "Distance" is right
    # even though we didn't watch this position open live. Falls back to the
    # current blended entry price if the opening fill is older than the
    # lookback window.
    lookback_fills = client.get_fills_since(int(time.time() * 1000) - FIRST_ENTRY_LOOKBACK_MS)
    for ap in startup_positions:
        pos = ap.get("position", {})
        coin = pos.get("coin")
        if not coin or float(pos.get("szi", 0) or 0) == 0:
            continue
        open_price = find_position_open_price(lookback_fills, coin)
        state.first_entry_price[coin] = (
            open_price if open_price is not None else float(pos.get("entryPx", 0) or 0)
        )

    tracking_table = format_table([("Tracking", client.vault_address), ("User", client.user_address)])
    startup_open_orders = client.get_open_orders()
    # Reuses the lookback_fills already fetched above for first_entry_price,
    # rather than _update_order_numbers's own fetch, to avoid a duplicate
    # API call at startup.
    startup_coins = {
        o.get("coin")
        for o in startup_open_orders
        if o.get("side") == "B" and not o.get("reduceOnly")
    }
    startup_active_coins = set(_active_coins(startup_positions))
    startup_historical_sizes = {
        coin: historical_order_sizes(lookback_fills, coin) if coin in startup_active_coins else []
        for coin in startup_coins
    }
    state.order_numbers = assign_order_numbers(
        startup_open_orders, state.order_numbers, startup_historical_sizes
    )
    startup_orders = format_open_orders(
        startup_open_orders,
        state.first_entry_price,
        startup_vault_value,
        startup_equity,
    )
    await notifier.send(
        f"<b>Vault monitor started</b>\n{tracking_table}\n\n"
        f"{format_position_status(startup_positions, startup_vault_value, startup_equity, _sell_price_by_coin(startup_open_orders), _pending_entry_coin(startup_positions, startup_open_orders))}\n\n"
        f"<b>Open orders</b>\n{startup_orders}",
        reply_markup=_bot_keyboard(),
        to="private",
    )


async def _seed_perps(
    client: HyperliquidClient,
    notifier: TelegramNotifier,
    state: VaultState,
    perp_coin_names: set[str],
) -> None:
    """Perps counterpart of _seed_vault, for USER_ADDRESS's own perps."""
    # Same startup seeding as above, but for USER_ADDRESS's own direct perp
    # positions ("Perps") - a separate trading bot on this account, running
    # a DCA ladder closely resembling the vault's, unrelated to the vault
    # itself. user_fills_by_time returns both perp and spot fills with no
    # asset-class field, so this is filtered to perp_coin_names to exclude
    # spot fills (e.g. HYPE DCA).
    startup_account_positions = client.get_user_open_positions()
    startup_account_value = client.get_user_account_equity()
    lookback_user_fills = [
        f for f in client.get_user_fills_since(int(time.time() * 1000) - FIRST_ENTRY_LOOKBACK_MS)
        if f.get("coin") in perp_coin_names
    ]
    for ap in startup_account_positions:
        pos = ap.get("position", {})
        coin = pos.get("coin")
        if not coin or float(pos.get("szi", 0) or 0) == 0:
            continue
        open_price = find_position_open_price(lookback_user_fills, coin)
        state.account_first_entry_price[coin] = (
            open_price if open_price is not None else float(pos.get("entryPx", 0) or 0)
        )

    startup_account_open_orders = [
        o for o in client.get_user_open_orders() if o.get("coin") in perp_coin_names
    ]
    startup_account_coins = {
        o.get("coin")
        for o in startup_account_open_orders
        if o.get("side") == "B" and not o.get("reduceOnly")
    }
    startup_account_active_coins = set(_active_coins(startup_account_positions))
    startup_account_historical_sizes = {
        coin: historical_order_sizes(lookback_user_fills, coin)
        if coin in startup_account_active_coins
        else []
        for coin in startup_account_coins
    }
    state.account_order_numbers = assign_order_numbers(
        startup_account_open_orders, state.account_order_numbers, startup_account_historical_sizes
    )
    startup_account_orders = format_open_orders(
        startup_account_open_orders,
        state.account_first_entry_price,
        startup_account_value,
        startup_account_value,
    )
    await notifier.send(
        f"<b>Perps monitor started</b>\n"
        f"{format_table([('Tracking', client.user_address)])}\n\n"
        f"{format_account_position_status(startup_account_positions, startup_account_value, _sell_price_by_coin(startup_account_open_orders), _pending_entry_coin(startup_account_positions, startup_account_open_orders), _trailing_rows(_trailing_tps(client, startup_account_positions, startup_account_open_orders, startup_account_value)))}\n\n"
        f"<b>Open orders</b>\n{startup_account_orders}",
        reply_markup=_bot_keyboard(),
        to="private",
    )


async def _apply_config_changes(
    client: HyperliquidClient,
    notifier: TelegramNotifier,
    state: VaultState,
    perp_coin_names: set[str],
) -> None:
    """Bring the client and tracking state in line with `settings`, run at
    the top of every poll cycle (and once at startup). /config handlers only
    ever change `settings`; this is the one place their effects are applied,
    between cycles, so a cycle never runs half on old and half on new
    addresses/state. A changed address points the client at it and marks
    the affected side(s) for reseeding; a disabled side is kept marked so
    that re-enabling it starts fresh (cursor at "now", no replay of fills
    that happened while it was off) rather than resuming stale state.
    """
    if client.vault_address != settings.vault_address:
        client.vault_address = settings.vault_address
        state.vault_needs_seed = True
    if client.user_address != settings.user_address:
        client.user_address = settings.user_address
        # The vault side reports this user's share of the vault, so it
        # depends on the user address too.
        state.vault_needs_seed = True
        state.perps_needs_seed = True
        state.reset_hype_spot()

    if not settings.vault_tracking_enabled:
        state.vault_needs_seed = True
    elif state.vault_needs_seed:
        state.reset_vault()
        await _seed_vault(client, notifier, state)
        state.vault_needs_seed = False

    if not settings.perps_tracking_enabled:
        state.perps_needs_seed = True
    elif state.perps_needs_seed:
        state.reset_perps()
        await _seed_perps(client, notifier, state, perp_coin_names)
        state.perps_needs_seed = False


async def poll_loop(
    client: HyperliquidClient,
    notifier: TelegramNotifier,
    state: VaultState,
    shutdown_event: asyncio.Event,
    wake_event: asyncio.Event,
) -> None:
    perp_coin_names = client.get_perp_coin_names()
    _refresh_price_decimals(client)
    price_decimals_refreshed_at = time.monotonic()
    state.last_hype_buy_check_ms = int(time.time() * 1000)

    log.info("Starting vault monitor for %s", settings.vault_address)
    try:
        await _apply_config_changes(client, notifier, state, perp_coin_names)
    except Exception as exc:
        # Retried at the top of the next cycle (the needs_seed flags stay set)
        log.error("Startup seeding error: %s", exc)
    if not settings.vault_tracking_enabled and not settings.perps_tracking_enabled:
        # Neither startup message went out - still confirm the start and
        # push the trimmed reply keyboard.
        await notifier.send(
            "<b>Monitor started</b>\n<i>Vault and perps tracking are both disabled - "
            "enable either via /config.</i>",
            reply_markup=_bot_keyboard(),
            to="private",
        )
    _sd_notify("READY=1")

    while not shutdown_event.is_set():
        try:
            # Apply any /config change made since the last cycle, then fix
            # which sides run for the rest of this cycle - a handler that
            # toggles a side mid-cycle (at one of the awaits below) only
            # takes effect from the next one, so a cycle never sees a side
            # flip halfway through.
            if time.monotonic() - price_decimals_refreshed_at >= PRICE_DECIMALS_REFRESH_SECONDS:
                _refresh_price_decimals(client)
                price_decimals_refreshed_at = time.monotonic()
            await _apply_config_changes(client, notifier, state, perp_coin_names)
            try:
                await _announce_hype_buys(client, notifier, state)
            except Exception as exc:
                # Its own try, so a failure here doesn't skip the rest of the cycle
                log.error("HYPE buy check error: %s", exc)
            try:
                await _maybe_send_weekly_report(client, notifier, state)
            except Exception as exc:
                log.error("Weekly report error: %s", exc)
            try:
                await _maybe_alert_hype_buy(client, notifier, state, perp_coin_names)
            except Exception as exc:
                log.error("HYPE buy alert error: %s", exc)
            try:
                await _maybe_check_delistings(client, notifier, state, perp_coin_names)
            except Exception as exc:
                log.error("Delisting check error: %s", exc)
            if state.danger_news_task is None or state.danger_news_task.done():
                state.danger_news_task = asyncio.create_task(
                    _run_danger_news_check(client, notifier, state)
                )
            if state.news_refresh_task is None or state.news_refresh_task.done():
                state.news_refresh_task = asyncio.create_task(_run_news_refresh(client, state))
            if state.watchlist_task is None or state.watchlist_task.done():
                state.watchlist_task = asyncio.create_task(
                    _run_watchlist_check(client, notifier, state)
                )
            vault_active = settings.vault_tracking_enabled and not state.vault_needs_seed
            perps_active = settings.perps_tracking_enabled and not state.perps_needs_seed

            if vault_active:
                margin = client.get_margin_summary()
                vault_value = _vault_value(margin)
                equity = _user_equity(client.get_vault_details())
                orders = client.get_open_orders()
                positions = client.get_open_positions()
                _update_order_numbers(client, state, orders, positions)
                _update_single_buy_order_tracking(state, orders)

                # Liquidation warning
                ratio = _margin_buffer(client.get_maintenance_margin(), vault_value)
                if ratio is not None:
                    if ratio < LIQUIDATION_WARN_THRESHOLD and not state.liquidation_warned:
                        rows = [
                            ("Margin buffer", f"{ratio:.1%}"),
                            ("Threshold", f"{LIQUIDATION_WARN_THRESHOLD:.1%}"),
                        ]
                        if equity is not None:
                            rows.append(("Equity", f"${equity:,.2f}"))
                        await notifier.send(
                            f"<b>Vault Liquidation warning</b>\n{format_table(rows)}", force=True
                        )
                        state.liquidation_warned = True
                    elif ratio >= LIQUIDATION_WARN_THRESHOLD:
                        state.liquidation_warned = False

                # New fills, oldest first so a burst between polls posts in order;
                # partial fills of the same order are grouped into one message
                entry_price_by_coin = _entry_price_by_coin(positions)
                new_fills = client.get_fills_since(state.last_fill_time_ms)
                unseen = [f for f in new_fills if f.get("hash") not in state.seen_fill_hashes]
                unseen.sort(key=lambda f: f.get("time", 0))
                for group in group_fills_by_order(unseen):
                    for fill in group:
                        state.seen_fill_hashes.add(fill.get("hash"))
                    coin = group[0].get("coin")

                    # Remember the price that opened this position from flat, so a
                    # buy's "Distance" can reference the original entry rather than
                    # the blended average that shifts with every DCA
                    if group[0].get("side") == "B" and float(group[0].get("startPosition", 0) or 0) == 0:
                        state.first_entry_price[coin] = float(group[0].get("px", 0) or 0)

                    stuck_since = state.single_buy_order_since.get(coin)
                    stuck_hours = (time.monotonic() - stuck_since) / 3600 if stuck_since else None

                    # Once a coin's first loss-realizing sell shows up, keep every
                    # fill since (any side) so later messages can show the full
                    # episode, not just this one fill
                    if is_loss_realizing_sell(group) and coin not in state.unstuck_episode_fills:
                        state.unstuck_episode_fills[coin] = []
                    if coin in state.unstuck_episode_fills:
                        state.unstuck_episode_fills[coin].append(group)

                    msg = format_fill(
                        group,
                        vault_value,
                        equity,
                        entry_price_by_coin.get(coin),
                        state.first_entry_price.get(coin),
                        stuck_hours,
                        source="Vault",
                    )
                    episode = state.unstuck_episode_fills.get(coin)
                    if episode and len(episode) > 1:
                        msg += f"\n\n{format_unstuck_episode(episode)}"

                    # Buy fills also get the same "Open orders" table shown in
                    # /vault/heartbeat, so it's clear what's still left in the
                    # ladder right after one of its rungs just filled - `orders`
                    # already reflects the post-fill state (fetched fresh this
                    # cycle, after the fill happened on the exchange).
                    if group[0].get("side") == "B":
                        msg += (
                            f"\n\n<b>Open orders</b>\n"
                            f"{format_open_orders(orders, state.first_entry_price, vault_value, equity)}"
                        )

                    # A chart gives a feel for what the market's been doing
                    # without opening a separate app, for both sides now - a
                    # sell fill's chart still shows the position's earlier buy
                    # fills (scoped to this cycle), so it reads as the trade's
                    # full buy-and-sell history, not just this one exit.
                    chart = await _render_chart(
                        client, coin, orders, state.order_numbers, entry_price_by_coin
                    )

                    log.info("Fill: %s", msg)
                    await _send_fill(notifier, msg, chart)

                    if position_after_fills(group) == 0:
                        state.first_entry_price.pop(coin, None)
                        state.unstuck_episode_fills.pop(coin, None)
                if unseen:
                    state.last_fill_time_ms = int(time.time() * 1000)

            if perps_active:
                # Same fill handling, but for USER_ADDRESS's own direct perp
                # trading ("Perps") - a separate trading bot on this account,
                # running a DCA ladder closely resembling the vault's, reported
                # in its own messages (format_fill's `source` marker) rather
                # than mixed in with the vault's.
                # Equity from the unified-account USDC pool, not the perp
                # margin summary's accountValue - see get_user_account_equity.
                account_value = client.get_user_account_equity()

                # Same liquidation warning as the vault's, scoped to this
                # account's own maintenance margin and equity.
                account_ratio = _margin_buffer(client.get_user_maintenance_margin(), account_value)
                if account_ratio is not None:
                    if account_ratio < LIQUIDATION_WARN_THRESHOLD and not state.account_liquidation_warned:
                        rows = [
                            ("Margin buffer", f"{account_ratio:.1%}"),
                            ("Threshold", f"{LIQUIDATION_WARN_THRESHOLD:.1%}"),
                        ]
                        if account_value is not None:
                            rows.append(("Equity", f"${account_value:,.2f}"))
                        await notifier.send(
                            f"<b>Perps Liquidation warning</b>\n{format_table(rows)}", force=True
                        )
                        state.account_liquidation_warned = True
                    elif account_ratio >= LIQUIDATION_WARN_THRESHOLD:
                        state.account_liquidation_warned = False

                account_orders = [
                    o for o in client.get_user_open_orders() if o.get("coin") in perp_coin_names
                ]
                account_positions = client.get_user_open_positions()
                _update_account_order_numbers(
                    client, state, perp_coin_names, account_orders, account_positions
                )
                _update_account_single_buy_order_tracking(state, account_orders)
                account_entry_price_by_coin = _entry_price_by_coin(account_positions)
                new_user_fills = [
                    f
                    for f in client.get_user_fills_since(state.last_user_fill_time_ms)
                    if f.get("coin") in perp_coin_names
                ]
                unseen_user = [
                    f for f in new_user_fills if f.get("hash") not in state.seen_fill_hashes
                ]
                unseen_user.sort(key=lambda f: f.get("time", 0))
                account_trailing_tps = (
                    _trailing_tps(client, account_positions, account_orders, account_value)
                    if unseen_user
                    else {}
                )
                account_sizes = {
                    ap["position"]["coin"]: float(ap["position"].get("szi", 0) or 0)
                    for ap in account_positions
                }
                for group in group_fills_by_order(unseen_user):
                    for fill in group:
                        state.seen_fill_hashes.add(fill.get("hash"))
                    coin = group[0].get("coin")

                    if group[0].get("side") == "B" and float(group[0].get("startPosition", 0) or 0) == 0:
                        state.account_first_entry_price[coin] = float(group[0].get("px", 0) or 0)

                    account_stuck_since = state.account_single_buy_order_since.get(coin)
                    account_stuck_hours = (
                        (time.monotonic() - account_stuck_since) / 3600
                        if account_stuck_since
                        else None
                    )

                    # Same auto-unstuck episode tracking as the vault's - this
                    # account's own bot runs the same mechanism.
                    if (
                        is_loss_realizing_sell(group)
                        and coin not in state.account_unstuck_episode_fills
                    ):
                        state.account_unstuck_episode_fills[coin] = []
                    if coin in state.account_unstuck_episode_fills:
                        state.account_unstuck_episode_fills[coin].append(group)

                    # Only on the fill that left the position as it is now: the
                    # trailing price belongs to the current average entry.
                    trailing_tp = (
                        account_trailing_tps.get(coin)
                        if math.isclose(
                            position_after_fills(group), account_sizes.get(coin, 0), rel_tol=1e-6
                        )
                        else None
                    )
                    msg = format_fill(
                        group,
                        account_value,
                        account_value,
                        account_entry_price_by_coin.get(coin),
                        state.account_first_entry_price.get(coin),
                        stuck_hours=account_stuck_hours,
                        source="Perps",
                        trailing_row=trailing_tp_row(trailing_tp, coin) if trailing_tp else None,
                    )
                    account_episode = state.account_unstuck_episode_fills.get(coin)
                    if account_episode and len(account_episode) > 1:
                        msg += f"\n\n{format_unstuck_episode(account_episode)}"

                    if group[0].get("side") == "B":
                        msg += (
                            f"\n\n<b>Open orders</b>\n"
                            f"{format_open_orders(account_orders, state.account_first_entry_price, account_value, account_value)}"
                        )

                    chart = await _render_account_chart(
                        client, coin, account_orders, state.account_order_numbers,
                        account_entry_price_by_coin, trailing_tp,
                    )

                    log.info("Perps fill: %s", msg)
                    await _send_fill(notifier, msg, chart)

                    if position_after_fills(group) == 0:
                        state.account_first_entry_price.pop(coin, None)
                        state.account_unstuck_episode_fills.pop(coin, None)
                if unseen_user:
                    state.last_user_fill_time_ms = int(time.time() * 1000)

            if vault_active:
                # A long position whose resting sell orders don't add up to its full
                # size can mean the vault's trading bot is offline or stuck (e.g. a
                # DCA fill grew the position but the old sell order was never
                # resized); skip for the cycle any fill (buy or sell) happens, since
                # the trading bot needs a moment to resize/replace its sell order
                # after moving the position, and the positions/orders endpoints can
                # also be transiently out of sync with each other right after a fill.
                # Beyond that, require the gap to persist for several consecutive
                # cycles before warning, since it's often resolved by the next
                # cycle on its own.
                gap = find_sell_coverage_gap(positions, orders)
                should_warn = gap is not None and not unseen
                if should_warn:
                    state.sell_coverage_gap_streak += 1
                else:
                    state.sell_coverage_gap_streak = 0
                    state.sell_coverage_warned = False

                if (
                    should_warn
                    and state.sell_coverage_gap_streak >= SELL_COVERAGE_GAP_STREAK_THRESHOLD
                    and not state.sell_coverage_warned
                ):
                    await notifier.send(
                        f"🚨 <b>Vault Sell order mismatch</b>\n{format_sell_coverage_gap(gap)}",
                        force=True,
                    )
                    state.sell_coverage_warned = True

            if perps_active:
                # Same sell-coverage-gap check as the vault's, scoped to this
                # account's own positions/orders - skipped for a cycle in which
                # any of this account's own fills just happened, for the same
                # reason as the vault's (the trading bot needs a moment to
                # resize orders after a fill).
                account_gap = find_sell_coverage_gap(account_positions, account_orders)
                account_should_warn = account_gap is not None and not unseen_user
                if account_should_warn:
                    state.account_sell_coverage_gap_streak += 1
                else:
                    state.account_sell_coverage_gap_streak = 0
                    state.account_sell_coverage_warned = False

                if (
                    account_should_warn
                    and state.account_sell_coverage_gap_streak >= SELL_COVERAGE_GAP_STREAK_THRESHOLD
                    and not state.account_sell_coverage_warned
                ):
                    gap_trailing_row = _trailing_rows(
                        _trailing_tps(client, account_positions, account_orders, account_value)
                    ).get(account_gap["coin"])
                    await notifier.send(
                        f"🚨 <b>Perps Sell order mismatch</b>\n{format_sell_coverage_gap(account_gap, gap_trailing_row)}",
                        force=True,
                    )
                    state.account_sell_coverage_warned = True

            # Heartbeat: prove we're still alive if nothing else has posted in a
            # while. Runs on a shorter interval whenever some open position
            # (vault or perps) has no resting buy orders left at all and its
            # exposure is above 100%, for closer monitoring once a ladder has
            # run dry while over-extended. One combined summary of both the
            # vault and perps, chart-less when both are tracked - /vault and
            # /perps are there for the full tables and charts.
            # A side whose tracking is disabled in /config is left out
            # entirely - neither its section nor its PnL glance, nor can it
            # trigger the fast interval.
            fast = (
                vault_active and needs_fast_heartbeat(positions, orders, vault_value)
            ) or (
                perps_active
                and needs_fast_heartbeat(account_positions, account_orders, account_value)
            )
            heartbeat_interval = (
                settings.heartbeat_fast_interval_seconds if fast else settings.heartbeat_interval_seconds
            )
            silence = time.monotonic() - notifier.last_sent_at
            if silence >= heartbeat_interval:
                header = "⚡ <b>Heartbeat</b>" if fast else "<b>Heartbeat</b>"
                if vault_active or perps_active:
                    vault_rows = vault_pnl = None
                    if vault_active:
                        vault_fraction = (
                            equity / vault_value if vault_value and equity is not None else None
                        )
                        vault_rows = summary_rows(
                            positions, orders, equity, vault_value, vault_fraction
                        )
                        vault_pnl = pnl_glance(positions, vault_fraction)
                    perps_rows = perps_pnl = None
                    heartbeat_trailing_tps = {}
                    if perps_active:
                        heartbeat_trailing_tps = _trailing_tps(
                            client, account_positions, account_orders, account_value
                        )
                        perps_rows = summary_rows(
                            account_positions, account_orders, account_value, account_value,
                            trailing_rows=_trailing_rows(heartbeat_trailing_tps),
                        )
                        perps_pnl = pnl_glance(account_positions)
                    # PnL of the tracked side(s) first, as one short
                    # plain-text line, so it's readable in a watch
                    # notification preview without the table below.
                    glance = format_pnl_glance_line(vault_pnl, perps_pnl)
                    summary = format_combined_summary(vault_rows, perps_rows)
                    text = f"{glance}\n{header}\n{summary}"
                else:
                    text = f"{header}\n<i>Vault and perps tracking are both disabled.</i>"

                async def send_text(t: str) -> None:
                    await notifier.send(t, reply_markup=_bot_keyboard())

                async def send_photo(photo: bytes, caption: str) -> None:
                    await notifier.send_photo(
                        photo, caption=caption, reply_markup=_bot_keyboard(), caption_above=True
                    )

                # With exactly one side tracked, the heartbeat is about a
                # single position again, so it gets that side's chart (text
                # as caption, same as /vault or /perps). With both tracked it
                # stays chart-less - one photo can't cover two positions.
                # Telegram caps captions at 1024 chars; fall back to text.
                if len(text) > TELEGRAM_CAPTION_LIMIT or vault_active == perps_active:
                    await send_text(text)
                elif vault_active:
                    await _send_status(
                        client, text, positions, orders, state.order_numbers,
                        send_text, send_photo,
                    )
                else:
                    await _send_account_status(
                        client, text, account_positions, account_orders,
                        state.account_order_numbers, send_text, send_photo,
                        heartbeat_trailing_tps,
                    )

        except Exception as exc:
            log.error("Poll error: %s", exc)

        # Reaching here means the cycle above didn't hang - a hard freeze
        # (e.g. a wedged network connection) means no kick, so systemd's
        # watchdog eventually force-restarts the process.
        _sd_notify("WATCHDOG=1")
        # Waits for the usual poll interval, but wakes immediately (rather
        # than finishing out the interval) when /config sets wake_event -
        # for a restart, or so a settings change (address, tracking toggle)
        # is applied by _apply_config_changes right away.
        try:
            await asyncio.wait_for(wake_event.wait(), timeout=POLL_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass
        wake_event.clear()


async def run() -> None:
    client = HyperliquidClient(settings.vault_address, settings.user_address)
    # Automatic reports go to the report chat (a channel, if configured);
    # commands below stay scoped to TELEGRAM_CHAT_ID.
    notifier = TelegramNotifier(TELEGRAM_BOT_TOKEN)
    state = VaultState()
    # Set by the /config "Restart bot" button to end poll_loop's while loop
    # and fall through to shutdown below, after which main() exits non-zero
    # so systemd's Restart=on-failure starts a fresh process. Settings
    # changes don't need this - they apply live (see _apply_config_changes).
    shutdown_event = asyncio.Event()
    # Set by /config (restart or any settings change) to cut poll_loop's
    # sleep short, so the change is applied right away rather than at the
    # end of the current poll interval.
    wake_event = asyncio.Event()

    application = Application.builder().bot(notifier.bot).build()
    application.bot_data["client"] = client
    application.bot_data["state"] = state
    application.bot_data["notifier"] = notifier
    application.bot_data["shutdown_event"] = shutdown_event
    application.bot_data["wake_event"] = wake_event
    application.add_handler(
        CommandHandler(
            "vault", handle_status_command, filters=filters.Chat(int(TELEGRAM_CHAT_ID))
        )
    )
    application.add_handler(
        CommandHandler(
            "perps",
            handle_perp_status_command,
            filters=filters.Chat(int(TELEGRAM_CHAT_ID)),
        )
    )
    application.add_handler(
        CommandHandler(
            "account", handle_account_command, filters=filters.Chat(int(TELEGRAM_CHAT_ID))
        )
    )
    application.add_handler(
        CommandHandler(
            "post_account",
            handle_post_account_command,
            filters=filters.Chat(int(TELEGRAM_CHAT_ID)),
        )
    )
    application.add_handler(
        CommandHandler(
            "delisting", handle_delisting_command, filters=filters.Chat(int(TELEGRAM_CHAT_ID))
        )
    )
    application.add_handler(
        CommandHandler(
            "news", handle_news_command, filters=filters.Chat(int(TELEGRAM_CHAT_ID))
        )
    )
    application.add_handler(
        CommandHandler(
            "hype", handle_hype_command, filters=filters.Chat(int(TELEGRAM_CHAT_ID))
        )
    )
    application.add_handler(
        CommandHandler(
            "report", handle_report_command, filters=filters.Chat(int(TELEGRAM_CHAT_ID))
        )
    )
    application.add_handler(
        CommandHandler(
            "post_report",
            handle_post_report_command,
            filters=filters.Chat(int(TELEGRAM_CHAT_ID)),
        )
    )
    application.add_handler(
        CommandHandler(
            "config", handle_config_command, filters=filters.Chat(int(TELEGRAM_CHAT_ID))
        )
    )
    application.add_handler(CallbackQueryHandler(handle_config_callback, pattern=r"^config:"))
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.Chat(int(TELEGRAM_CHAT_ID)),
            handle_config_reply,
        )
    )

    await application.initialize()
    await application.start()
    await application.updater.start_polling(drop_pending_updates=True)
    try:
        await poll_loop(client, notifier, state, shutdown_event, wake_event)
    finally:
        await application.updater.stop()
        await application.stop()
        await application.shutdown()


def main() -> None:
    asyncio.run(run())
    # run() only returns (rather than the process being killed/crashing)
    # when a restart was explicitly requested via /config - exiting
    # non-zero here is what makes systemd's Restart=on-failure actually
    # start the next process, picking up whatever changed in .env. Logged
    # explicitly so this shows up as an intentional restart in journalctl,
    # not just a bare "exited, status=1/FAILURE" that looks like a crash.
    log.info("Restart requested via /config - exiting so systemd restarts the process")
    _sd_notify("STOPPING=1")
    sys.exit(1)


if __name__ == "__main__":
    main()
