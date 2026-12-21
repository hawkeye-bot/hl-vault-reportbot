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

from src.performance import Report  # noqa: E402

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


def _figure(report: Report):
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
    # Steps: the value holds until the next point (for Perps, the next
    # closed trade), rather than sloping between points.
    ax.plot(times, cum, color=LINE, linewidth=1.6, drawstyle="steps-post")
    ax.fill_between(times, cum, 0, where=[c >= 0 for c in cum], color=POS, alpha=0.12, step="post", linewidth=0)
    ax.fill_between(times, cum, 0, where=[c < 0 for c in cum], color=NEG, alpha=0.12, step="post", linewidth=0)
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

    # Monthly table
    show_trades = report.trades is not None
    headers = ["Month", "Return", "Max drawdown"] + (["Closed trades", "Win rate"] if show_trades else [])
    cols = [0.07, 0.48, 0.63, 0.79, 0.93] if show_trades else [0.07, 0.6, 0.8]
    top = 0.43
    fig.text(0.07, top, "Per month", fontsize=11, weight="bold", color=INK)
    y = top - 0.03
    for i, h in enumerate(headers):
        fig.text(cols[i], y, h, fontsize=8.5, color=MUTED, ha="left" if i == 0 else "right")
    fig.add_artist(plt.Line2D([0.07, 0.93], [y - 0.008, y - 0.008], color=GRID, linewidth=0.8, transform=fig.transFigure))
    row_h = 0.026
    rows = list(reversed(report.months))[:12]
    for r in rows:
        y -= row_h
        fig.text(cols[0], y, r.label, fontsize=9.5, color=INK)
        if r.span:
            fig.text(cols[0] + 0.155, y, f"({r.span})", fontsize=8, color=MUTED)
        fig.text(cols[1], y, _pct(r.ret), fontsize=9.5, color=_color(r.ret), ha="right", weight="bold")
        fig.text(cols[2], y, _pct(r.drawdown), fontsize=9.5, color=INK if r.drawdown == 0 else NEG, ha="right")
        if show_trades:
            fig.text(cols[3], y, str(r.trades), fontsize=9.5, color=INK, ha="right")
            fig.text(cols[4], y, f"{r.win_rate * 100:.0f}%" if r.win_rate is not None else "–",
                     fontsize=9.5, color=INK, ha="right")
    if show_trades:
        y -= row_h
        fig.add_artist(plt.Line2D([0.07, 0.93], [y + row_h - 0.008] * 2, color=GRID, linewidth=0.8, transform=fig.transFigure))
        fig.text(cols[0], y, "Since start", fontsize=9.5, color=INK, weight="bold")
        fig.text(cols[1], y, _pct(report.since_start), fontsize=9.5, color=_color(report.since_start), ha="right", weight="bold")
        fig.text(cols[2], y, _pct(report.drawdown), fontsize=9.5, color=NEG if report.drawdown < 0 else INK, ha="right")
        fig.text(cols[3], y, str(report.trades), fontsize=9.5, color=INK, ha="right", weight="bold")
        fig.text(cols[4], y, f"{report.win_rate * 100:.0f}%" if report.win_rate is not None else "–",
                 fontsize=9.5, color=INK, ha="right", weight="bold")

    return fig


def render(reports: list[Report]) -> bytes:
    buf = io.BytesIO()
    with PdfPages(buf, metadata={"Title": "Performance report"}) as pdf:
        for report in reports:
            fig = _figure(report)
            pdf.savefig(fig)
            plt.close(fig)
    return buf.getvalue()
