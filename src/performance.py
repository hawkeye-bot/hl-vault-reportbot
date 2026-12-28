"""Performance figures for the weekly report: pure functions, no I/O.

Returns are time-weighted: each step's result is divided by the capital
at its start and the steps are chained. A deposit, withdrawal or USDC moved
into HYPE for staking changes the capital, not the result, so it never
counts as profit or loss - only the size of the base later returns are
measured against.

Perps counts closed positions only (closed_trades_index): a trade's result
(realized PnL net of fees, plus funding while it was open) is booked when
its position returns to flat, against the cash balance just before; open
positions don't count until they close. Its drawdown is the exception: it
has to show the risk actually taken, so it's measured on the whole
account's equity, open positions included (rebuild_equity + build_index on
Hyperliquid's perp pnlHistory). The cash balance history isn't
available from the API, so it's rebuilt backwards from today's balance
using the realized perp cash flows and every other USDC flow (usdc_flows).

The vault is measured on its own portfolio history instead (build_index:
`pnlHistory` steps over `accountValueHistory`), which includes open
positions - the vault's trades aren't fetched.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from datetime import datetime, timedelta

# Below this equity ($) a step's return is skipped: a near-empty account makes
# a percentage meaningless (and would blow up the chained index).
MIN_EQUITY = 100.0


@dataclass
class Point:
    t: int  # ms
    pnl: float  # cumulative PnL, relative to now (0 at the last point)
    equity: float


def stitch(series: list[list[tuple[int, float, float | None]]]) -> list[tuple[int, float, float | None]]:
    """Merge Hyperliquid's history series, coarse to fine (allTime, month,
    week, day), into one. Each series' PnL is cumulative from its own start,
    so it's re-based to "PnL relative to now" (its last value subtracted -
    every series ends at now); then each finer series replaces the coarser
    ones from its own first point on.
    """
    merged: list[tuple[int, float, float | None]] = []
    for s in series:
        if not s:
            continue
        last = s[-1][1]
        rebased = [(t, pnl - last, eq) for t, pnl, eq in s]
        merged = [p for p in merged if p[0] < rebased[0][0]] + rebased
    return merged


def portfolio_series(portfolio: list, keys: tuple[str, ...]) -> list[list[tuple[int, float, float | None]]]:
    """(t, pnl, accountValue) lists for the given portfolio period keys."""
    periods = dict(portfolio)
    out = []
    for k in keys:
        data = periods.get(k) or {}
        values = {t: float(v) for t, v in data.get("accountValueHistory") or []}
        out.append(
            [(t, float(p), values.get(t)) for t, p in data.get("pnlHistory") or []]
        )
    return out


def usdc_flows(ledger: list[dict], fills: list[dict], perp_coins: set[str], user: str) -> list[tuple[int, float]]:
    """Every change to the account's USDC balance that isn't perp trading,
    as (time, signed amount): money in or out of the account, the vault,
    lending, and spot trades (a HYPE buy is a negative flow). Perp PnL,
    fees and funding are left out - they're the performance itself.
    """
    user = user.lower()
    flows: list[tuple[int, float]] = []
    for u in ledger:
        d, t = u.get("delta") or {}, u["time"]
        kind = d.get("type")
        amount = None
        if kind == "deposit":
            amount = float(d.get("usdc", 0))
        elif kind == "withdraw":
            amount = -(float(d.get("usdc", 0)) + float(d.get("fee", 0) or 0))
        elif kind in ("vaultDeposit", "vaultCreate"):
            amount = -float(d.get("usdc", 0))
        elif kind == "vaultWithdraw":
            amount = float(d.get("netWithdrawnUsd", 0))
        elif kind == "vaultDistribution":
            amount = float(d.get("usdc", 0))
        elif kind == "borrowLend" and d.get("token") == "USDC":
            sign = {"supply": -1, "repay": -1, "withdraw": 1, "borrow": 1}.get(d.get("operation"), 0)
            amount = sign * float(d.get("amount", 0))
        elif kind in ("send", "spotTransfer", "internalTransfer", "subAccountTransfer"):
            if d.get("token", "USDC") == "USDC":
                value = float(d.get("usdc", d.get("amount", 0)) or 0)
                incoming = str(d.get("destination", "")).lower() == user
                amount = value if incoming else -value
        elif kind == "rewardsClaim":
            amount = float(d.get("amount", 0) or 0)
        if amount:
            flows.append((t, amount))
    for f in fills:
        coin = f.get("coin", "")
        if coin in perp_coins:
            continue
        fee = float(f.get("fee", 0) or 0) if f.get("feeToken") == "USDC" else 0.0
        if ":" in coin:  # a HIP-3 perp (e.g. xyz:NVDA): its realized PnL moves USDC
            flows.append((f["time"], float(f.get("closedPnl", 0) or 0) - fee))
        else:  # spot, quoted in USDC
            notional = float(f["px"]) * float(f["sz"])
            flows.append((f["time"], (-notional if f.get("side") == "B" else notional) - fee))
    return sorted(flows)


def rebuild_equity(
    pnl_series: list[tuple[int, float, float | None]],
    equity_now: float,
    flows: list[tuple[int, float]],
) -> list[Point]:
    """Equity (cash plus open positions' unrealized PnL) at every perp PnL
    point: today's equity plus the PnL relative to now (so minus the PnL
    made since) minus the net USDC flows since. For the risk measure
    (drawdown), which has to include open positions."""
    times = [t for t, _ in flows]
    suffix = [0.0] * (len(flows) + 1)
    for i in range(len(flows) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + flows[i][1]
    return [
        Point(t, pnl, equity_now + pnl - suffix[bisect.bisect_right(times, t)])
        for t, pnl, _ in pnl_series
    ]


def with_equity(pnl_series: list[tuple[int, float, float | None]]) -> list[Point]:
    """Points for a series that carries its own equity (the vault's)."""
    return [Point(t, pnl, eq) for t, pnl, eq in pnl_series if eq is not None]


@dataclass
class Index:
    """Chained growth of 1 unit: values[i] at times[i]."""

    times: list[int] = field(default_factory=list)
    values: list[float] = field(default_factory=list)
    # True for a closed-trades index, which only moves when a trade closes,
    # so between points it holds the last value. False for an equity-based
    # index (sampled history), which is interpolated linearly between points.
    step: bool = False

    def at(self, t: int) -> float:
        j = bisect.bisect_right(self.times, t)
        if self.step or j == 0 or j >= len(self.times):
            return self.values[min(max(j - 1, 0), len(self.values) - 1)]
        t0, t1 = self.times[j - 1], self.times[j]
        v0, v1 = self.values[j - 1], self.values[j]
        return v0 + (v1 - v0) * (t - t0) / (t1 - t0)

    @property
    def start(self) -> int:
        return self.times[0]

    @property
    def end(self) -> int:
        return self.times[-1]


def build_index(points: list[Point], start_ms: int) -> Index:
    pts = [p for p in points if p.t >= start_ms]
    idx = Index()
    if not pts:
        return idx
    value = 1.0
    idx.times.append(pts[0].t)
    idx.values.append(value)
    for prev, cur in zip(pts, pts[1:]):
        if prev.equity > MIN_EQUITY:
            value *= 1 + (cur.pnl - prev.pnl) / prev.equity
        idx.times.append(cur.t)
        idx.values.append(value)
    return idx


def period_return(idx: Index, a: int, b: int) -> float:
    a, b = max(a, idx.start), min(b, idx.end)
    return idx.at(b) / idx.at(a) - 1


def max_drawdown(idx: Index, a: int, b: int) -> float:
    """Deepest peak-to-trough fall within [a, b], as a negative fraction."""
    a, b = max(a, idx.start), min(b, idx.end)
    values = [idx.at(a)] + [v for t, v in zip(idx.times, idx.values) if a < t < b] + [idx.at(b)]
    peak, worst = values[0], 0.0
    for v in values:
        peak = max(peak, v)
        worst = min(worst, v / peak - 1)
    return worst


@dataclass
class Trade:
    close_t: int
    pnl: float


def _fee_usdc(f: dict) -> float:
    return float(f.get("fee", 0) or 0) if f.get("feeToken", "USDC") == "USDC" else 0.0


def realized_cash(fills: list[dict], funding: list[dict], coins: set[str]) -> list[tuple[int, float]]:
    """Every realized change to the cash balance from perp trading, as
    (time, amount): each fill's closedPnl net of its fee, and each funding
    payment."""
    events = [
        (f["time"], float(f.get("closedPnl", 0) or 0) - _fee_usdc(f))
        for f in fills
        if f.get("coin") in coins
    ]
    events += [
        (e["time"], float(e["delta"].get("usdc", 0) or 0))
        for e in funding
        if e["delta"].get("coin") in coins
    ]
    return sorted(events)


def closed_trades(fills: list[dict], funding: list[dict], coins: set[str]) -> list[Trade]:
    """One Trade per position cycle that closed back to flat, booked at its
    close: realized PnL net of fees (a DCA ladder's buys pay fees too) plus
    the funding paid or received while it was open."""
    events = [(f["time"], 0, f) for f in fills if f.get("coin") in coins]
    events += [(e["time"], 1, e) for e in funding if e["delta"].get("coin") in coins]
    running: dict[str, float] = {}
    trades = []
    for t, kind, e in sorted(events, key=lambda x: (x[0], x[1])):
        if kind == 1:
            coin = e["delta"]["coin"]
            running[coin] = running.get(coin, 0.0) + float(e["delta"].get("usdc", 0) or 0)
            continue
        coin = e["coin"]
        running[coin] = running.get(coin, 0.0) + float(e.get("closedPnl", 0) or 0) - _fee_usdc(e)
        size = float(e["sz"]) * (1 if e.get("side") == "B" else -1)
        if abs(float(e.get("startPosition", 0) or 0) + size) < 1e-9:
            trades.append(Trade(t, running.pop(coin)))
    return trades


def closed_trades_index(
    trades: list[Trade],
    cash_events: list[tuple[int, float]],
    flows: list[tuple[int, float]],
    cash_now: float,
    start_ms: int,
    now_ms: int,
) -> Index:
    """Chained return of closed trades only: each trade's result divided by
    the cash balance just before it was booked. Cash at any time is rebuilt
    backwards from today's balance: cash(t) = cash now - realized perp cash
    since t - other USDC flows since t (HYPE buys, withdrawals, ...)."""
    later = sorted(cash_events + flows)
    times = [t for t, _ in later]
    suffix = [0.0] * (len(later) + 1)
    for i in range(len(later) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + later[i][1]

    def cash(t: int) -> float:
        return cash_now - suffix[bisect.bisect_right(times, t)]

    idx = Index([start_ms], [1.0], step=True)
    value = 1.0
    for tr in trades:
        if tr.close_t < start_ms:
            continue
        base = cash(tr.close_t) - tr.pnl
        if base > MIN_EQUITY:
            value *= 1 + tr.pnl / base
        idx.times.append(tr.close_t)
        idx.values.append(value)
    idx.times.append(now_ms)
    idx.values.append(value)
    return idx


@dataclass
class MonthRow:
    """One row of the report's table: a calendar month, or (in `weeks`) one
    of its weeks."""

    label: str
    span: str  # e.g. "4-21 Dec" for a partial month, "" for a full one; a week's is always Monday-Sunday
    ret: float
    drawdown: float
    trades: int | None
    win_rate: float | None
    weeks: list["MonthRow"] = field(default_factory=list)
    hype_bought: float | None = None  # HYPE received from spot buys, Perps only


def _month_starts(a: int, b: int) -> list[datetime]:
    d = datetime.fromtimestamp(a / 1000)
    m = datetime(d.year, d.month, 1)
    out = []
    while m.timestamp() * 1000 < b:
        out.append(m)
        m = datetime(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return out


def _span(a: int, b: int) -> str:
    """Days covered by [a, b), e.g. "4-21 Dec", "28 Dec-3 Jan" or "7 Dec". b is exclusive
    (the next period's first moment when this one is complete), so step back
    1 ms to name the last day it covers."""
    da, db = datetime.fromtimestamp(a / 1000), datetime.fromtimestamp((b - 1) / 1000)
    if da.date() == db.date():
        return f"{db.day} {db:%b}"
    if (da.year, da.month) == (db.year, db.month):
        return f"{da.day}-{db.day} {db:%b}"
    return f"{da.day} {da:%b}-{db.day} {db:%b}"


def _in_period(t: int, a: int, b: int, end: int) -> bool:
    """t in [a, b) - the period ending now also takes an event at exactly now."""
    return a <= t < b or (b == end and t >= a)


def hype_bought(fills: list[dict], pair_name: str) -> list[tuple[int, float]]:
    """(time, HYPE received) per HYPE spot buy fill: its size minus the fee,
    which a spot buy pays in HYPE."""
    out = []
    for f in fills:
        if f.get("coin") == pair_name and f.get("side") == "B":
            fee = float(f.get("fee", 0) or 0) if f.get("feeToken") == "HYPE" else 0.0
            out.append((f["time"], float(f["sz"]) - fee))
    return out


def _row(
    idx: Index,
    risk: Index,
    trades: list[Trade] | None,
    label: str,
    span: str,
    a: int,
    b: int,
    hype: list[tuple[int, float]] | None = None,
) -> MonthRow:
    n = wins = None
    if trades is not None:
        # The period ending now also takes a trade closed at exactly now.
        in_period = [tr for tr in trades if _in_period(tr.close_t, a, b, idx.end)]
        n = len(in_period)
        wins = sum(tr.pnl > 0 for tr in in_period) / n if n else None
    bought = sum(x for t, x in hype if _in_period(t, a, b, idx.end)) if hype is not None else None
    return MonthRow(
        label, span, period_return(idx, a, b), max_drawdown(risk, a, b), n, wins, hype_bought=bought
    )


def _weeks(
    idx: Index,
    risk: Index,
    trades: list[Trade] | None,
    a: int,
    b: int,
    hype: list[tuple[int, float]] | None = None,
) -> list[MonthRow]:
    """The Monday-to-Sunday weeks listed under one month ([a, b), already
    clipped to the report's range): those whose Monday falls in it, plus,
    for the report's first month, the week the report starts in. Always
    whole weeks, never cut at a month's edge, so each week is listed once
    and its figures run on into the next month. The label also names the
    whole week, including days before the report's start or still to come."""
    rows = []
    d = datetime.fromtimestamp(a / 1000)
    monday = datetime(d.year, d.month, d.day) - timedelta(days=d.weekday())
    if int(monday.timestamp() * 1000) < a and a > idx.start:
        monday += timedelta(days=7)  # already listed under the previous month
    while int(monday.timestamp() * 1000) < b:
        nxt = monday + timedelta(days=7)
        ms, me = int(monday.timestamp() * 1000), int(nxt.timestamp() * 1000)
        wa, wb = max(ms, idx.start), min(me, idx.end)
        if wb > wa:
            rows.append(
                _row(idx, risk, trades, f"Week {monday.isocalendar()[1]}", _span(ms, me), wa, wb, hype)
            )
        monday = nxt
    return rows


def monthly(
    idx: Index,
    trades: list[Trade] | None,
    risk: Index | None = None,
    hype: list[tuple[int, float]] | None = None,
) -> list[MonthRow]:
    """Per calendar month, each with its weeks: return from `idx`, max
    drawdown from `risk` (defaults to `idx`)."""
    risk = risk or idx
    rows = []
    for m in _month_starts(idx.start, idx.end):
        nxt = datetime(m.year + (m.month == 12), m.month % 12 + 1, 1)
        ms, me = int(m.timestamp() * 1000), int(nxt.timestamp() * 1000)
        a, b = max(ms, idx.start), min(me, idx.end)
        row = _row(idx, risk, trades, f"{m:%b %Y}", _span(a, b) if a > ms or b < me else "", a, b, hype)
        row.weeks = _weeks(idx, risk, trades, a, b, hype)
        rows.append(row)
    return rows


@dataclass
class Report:
    title: str
    start: int
    end: int
    index: Index
    last_7d: float
    last_30d: float
    since_start: float
    drawdown: float
    months: list[MonthRow]
    trades: int | None
    win_rate: float | None
    hype_bought: float | None = None  # since start, Perps only


DAY_MS = 86_400_000


def summarize(
    title: str,
    idx: Index,
    trades: list[Trade] | None,
    risk: Index | None = None,
    hype: list[tuple[int, float]] | None = None,
) -> Report:
    """`idx` drives the returns; `risk` (default `idx`) the drawdowns. For
    Perps they differ: returns count closed trades only, but drawdown has to
    show the risk actually taken, so it's measured on the whole account's
    equity including open positions. `hype` (HYPE buys, see hype_bought)
    adds a HYPE-bought figure per period."""
    risk = risk or idx
    end = idx.end
    n = wins = None
    if trades is not None:
        in_range = [tr for tr in trades if tr.close_t >= idx.start]
        n = len(in_range)
        wins = sum(tr.pnl > 0 for tr in in_range) / n if n else None
    return Report(
        title=title,
        start=idx.start,
        end=end,
        index=idx,
        last_7d=period_return(idx, end - 7 * DAY_MS, end),
        last_30d=period_return(idx, end - 30 * DAY_MS, end),
        since_start=period_return(idx, idx.start, end),
        drawdown=max_drawdown(risk, idx.start, end),
        months=monthly(idx, trades, risk, hype),
        trades=n,
        win_rate=wins,
        hype_bought=sum(x for t, x in hype if t >= idx.start) if hype is not None else None,
    )
