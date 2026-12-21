"""Renders performance.Report sections into a PDF (one A4 page each) with
matplotlib - no browser or extra dependency needed. Percentages only: no
dollar amounts or addresses, since it's posted to a public channel."""

from __future__ import annotations

import io
from datetime import datetime

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.backends.backend_pdf import PdfPages  # noqa: E402
from matplotlib.patches import FancyBboxPatch  # noqa: E402

from src.performance import MonthRow, Report  # noqa: E402

INK = "#1f2328"
MUTED = "#656d76"
GRID = "#d8dee4"
TILE = "#f6f8fa"
POS = "#1a7f37"
NEG = "#cf222e"
LINE = "#0969da"

A4 = (8.27, 11.69)
def _pct(x: float, digits: int = 2) -> str:
    if round(x * 100, digits) == 0:
        return f"{0:.{digits}f}%"
    return f"{x * 100:+.{digits}f}%"


def _color(x: float) -> str:
    return POS if x >= 0 else NEG


def _date(ms: int) -> str:
    d = datetime.fromtimestamp(ms / 1000)
    return f"{d.day} {d:%b %Y}"


def _tile(fig, x: float, y: float, w: float, h: float, label: str, value: str, color: str, sub: str) -> None:
    fig.patches.append(
        FancyBboxPatch(
            (x, y), w, h, boxstyle="round,pad=0,rounding_size=0.008",
            transform=fig.transFigure, facecolor=TILE, edgecolor=GRID, linewidth=0.8,
        )
    )
    cx = x + w / 2
    fig.text(cx, y + h - 0.018, label, ha="center", va="top", fontsize=9, color=MUTED)
    fig.text(cx, y + h / 2 - 0.004, value, ha="center", va="center", fontsize=19, color=color, weight="bold")
    fig.text(cx, y + 0.012, sub, ha="center", va="bottom", fontsize=7.5, color=MUTED)


def _figures(report: Report) -> list:
    fig = plt.figure(figsize=A4)
    fig.text(0.07, 0.955, f"{report.title} — performance report", fontsize=18, weight="bold", color=INK)
    fig.text(
        0.07, 0.93,
        f"Trading since {_date(report.start)}  ·  figures up to {datetime.fromtimestamp(report.end / 1000):%-d %b %Y, %H:%M}",
        fontsize=9.5, color=MUTED,
    )

    # Headline tiles
    day = 86_400_000
    tiles = [
        ("Last 7 days", report.last_7d, f"{_date(max(report.end - 7 * day, report.start))} – today"),
        ("Last 30 days", report.last_30d, f"{_date(max(report.end - 30 * day, report.start))} – today"),
        ("Since start", report.since_start, f"{_date(report.start)} – today"),
        ("Max drawdown", report.drawdown, "account equity, since start" if report.title == "Perps" else "since start"),
    ]
    tw, gap, x0 = 0.2, 0.02, 0.07
    for i, (label, value, sub) in enumerate(tiles):
        color = NEG if label == "Max drawdown" and value < 0 else _color(value)
        _tile(fig, x0 + i * (tw + gap), 0.805, tw, 0.095, label, _pct(value), color, sub)

    # Cumulative return chart
    ax = fig.add_axes([0.1, 0.5, 0.83, 0.25])
    times = [datetime.fromtimestamp(t / 1000) for t in report.index.times]
    cum = [(v - 1) * 100 for v in report.index.values]
    # A closed-trades index holds its value until the next close, so it's
    # drawn as steps; a sampled equity index slopes between points.
    step = {"step": "post"} if report.index.step else {"interpolate": True}
    ax.plot(times, cum, color=LINE, linewidth=1.6, drawstyle="steps-post" if report.index.step else "default")
    ax.fill_between(times, cum, 0, where=[c >= 0 for c in cum], color=POS, alpha=0.12, linewidth=0, **step)
    ax.fill_between(times, cum, 0, where=[c < 0 for c in cum], color=NEG, alpha=0.12, linewidth=0, **step)
    ax.axhline(0, color=MUTED, linewidth=0.8)
    ax.set_title("Cumulative return from closed trades" if report.title == "Perps" else "Cumulative return since start", loc="left", fontsize=11, color=INK, weight="bold", pad=10)
    ax.yaxis.set_major_formatter(lambda v, _: "0%" if abs(v) < 1e-9 else f"{v:+g}%")
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=8))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%-d %b"))
    ax.grid(axis="y", color=GRID, linewidth=0.6)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=8)
    ax.set_xlim(times[0], times[-1])

    figs = [fig]
    _table(figs, report)
    return figs


TABLE_BOTTOM = 0.05  # below this a row moves to a continuation page
ROW_H = 0.024


def _table(figs: list, report: Report) -> None:
    """The per-month table, each month followed by its weeks (newest first),
    then a "Since start" row. Starts below the chart on the first page and
    continues on extra pages (appended to `figs`) when it runs long."""
    show_trades = report.trades is not None
    show_hype = report.hype_bought is not None
    headers = (
        ["Period", "Return", "Max drawdown"]
        + (["Closed trades", "Win rate"] if show_trades else [])
        + (["HYPE bought"] if show_hype else [])
    )
    cols = {
        (True, True): [0.07, 0.43, 0.56, 0.69, 0.80, 0.93],
        (True, False): [0.07, 0.48, 0.63, 0.79, 0.93],
        (False, False): [0.07, 0.6, 0.8],
    }[(show_trades, show_hype)]

    def header(fig, y: float) -> float:
        for i, h in enumerate(headers):
            fig.text(cols[i], y, h, fontsize=8.5, color=MUTED, ha="left" if i == 0 else "right")
        fig.add_artist(plt.Line2D([0.07, 0.93], [y - 0.008] * 2, color=GRID, linewidth=0.8, transform=fig.transFigure))
        return y - 0.006

    fig = figs[-1]
    fig.text(0.07, 0.43, "Per month and week", fontsize=11, weight="bold", color=INK)
    y = header(fig, 0.40)

    def next_row() -> tuple:
        nonlocal fig, y
        if y - ROW_H < TABLE_BOTTOM:
            fig = plt.figure(figsize=A4)
            figs.append(fig)
            fig.text(0.07, 0.955, f"{report.title} — performance report (continued)", fontsize=14, weight="bold", color=INK)
            y = header(fig, 0.91)
        y -= ROW_H
        return fig, y

    def values(fig, y: float, r, size: float, weight: str) -> None:
        fig.text(cols[1], y, _pct(r.ret), fontsize=size, color=_color(r.ret), ha="right", weight="bold")
        fig.text(cols[2], y, _pct(r.drawdown), fontsize=size, color=INK if r.drawdown == 0 else NEG, ha="right", weight=weight)
        if show_trades:
            fig.text(cols[3], y, str(r.trades), fontsize=size, color=INK, ha="right", weight=weight)
            fig.text(cols[4], y, f"{r.win_rate * 100:.0f}%" if r.win_rate is not None else "–",
                     fontsize=size, color=INK, ha="right", weight=weight)
        if show_hype:
            fig.text(cols[-1], y, f"{r.hype_bought:,.2f}" if r.hype_bought else "–",
                     fontsize=size, color=INK, ha="right", weight=weight)

    for month in reversed(report.months):
        fig, y = next_row()
        fig.patches.append(
            plt.Rectangle((0.07, y - 0.008), 0.86, ROW_H, transform=fig.transFigure,
                          facecolor=TILE, edgecolor="none")
        )
        fig.text(cols[0] + 0.005, y, month.label, fontsize=9.5, color=INK, weight="bold")
        if month.span:
            fig.text(cols[0] + 0.12, y, f"({month.span})", fontsize=8, color=MUTED)
        values(fig, y, month, 9.5, "bold")
        for week in reversed(month.weeks):
            fig, y = next_row()
            fig.text(cols[0] + 0.025, y, week.label, fontsize=8.5, color=INK)
            fig.text(cols[0] + 0.12, y, week.span, fontsize=8, color=MUTED)
            values(fig, y, week, 8.5, "normal")

    fig, y = next_row()
    fig.add_artist(plt.Line2D([0.07, 0.93], [y + ROW_H - 0.008] * 2, color=GRID, linewidth=0.8, transform=fig.transFigure))
    fig.text(cols[0] + 0.005, y, "Since start", fontsize=9.5, color=INK, weight="bold")
    fig.text(cols[0] + 0.12, y, f"({_date(report.start)})", fontsize=8, color=MUTED)
    since = MonthRow(
        "Since start", "", report.since_start, report.drawdown, report.trades, report.win_rate,
        hype_bought=report.hype_bought,
    )
    values(fig, y, since, 9.5, "bold")


def render(reports: list[Report]) -> bytes:
    buf = io.BytesIO()
    with PdfPages(buf, metadata={"Title": "Performance report"}) as pdf:
        for report in reports:
            for fig in _figures(report):
                pdf.savefig(fig)
                plt.close(fig)
    return buf.getvalue()
