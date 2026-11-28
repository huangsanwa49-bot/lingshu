"""服务端算好柱状图的几何，模板只负责画。

规格：柱宽不超过 24px、顶端 4px 圆角、底端方角；1px 实线网格；单一系列不加图例，
标题说明画的是什么；每根柱有悬停提示，另附表格视图。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Bar:
    x: float
    y: float
    w: float
    h: float
    path: str
    slot_x: float
    slot_w: float
    label: str
    value: int


@dataclass(frozen=True)
class Tick:
    y: float
    label: str


@dataclass(frozen=True)
class XLabel:
    x: float
    label: str


@dataclass(frozen=True)
class BarChart:
    width: int
    height: int
    plot_top: float
    plot_bottom: float
    plot_left: float
    plot_right: float
    bars: list[Bar]
    ticks: list[Tick]
    xlabels: list[XLabel]
    total: int
    peak: int


def nice_max(v: int) -> int:
    """纵轴上限 = 4 × 整齐的刻度间隔，四条刻度线都落在整数上。"""
    step_needed = max(1, math.ceil(v / 4))
    mag = 10 ** math.floor(math.log10(step_needed))
    for m in (1, 2, 2.5, 5, 10):
        step = m * mag
        if step >= step_needed and step == int(step):
            return int(4 * step)
    return int(40 * mag)


def compact(n: float) -> str:
    if n >= 1000:
        s = f"{n / 1000:.1f}".rstrip("0").rstrip(".")
        return f"{s}K"
    return str(int(n))


def _rounded_top(x: float, y: float, w: float, h: float, r: float = 4.0) -> str:
    r = min(r, w / 2, h)
    return (
        f"M{x:.1f},{y + h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f}"
        f" H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} V{y + h:.1f} Z"
    )


def hourly_bars(series: list[tuple[datetime, int]], fmt_hour, *, width: int = 720, height: int = 180) -> BarChart:  # type: ignore[no-untyped-def]
    left, right, top, bottom = 36.0, width - 8.0, 10.0, height - 24.0
    n = max(len(series), 1)
    slot = (right - left) / n
    bar_w = min(24.0, slot * 0.62)
    peak = max((v for _, v in series), default=0)
    ymax = nice_max(peak)
    plot_h = bottom - top

    bars = []
    for i, (hour, value) in enumerate(series):
        h = plot_h * value / ymax if value else 0.0
        if value and h < 2:
            h = 2.0  # 非零值至少看得见
        x = left + i * slot + (slot - bar_w) / 2
        y = bottom - h
        label = fmt_hour(hour)
        bars.append(Bar(x, y, bar_w, h, _rounded_top(x, y, bar_w, h) if h else "", left + i * slot, slot, label, value))

    ticks = [Tick(bottom - plot_h * k / 4, compact(ymax * k / 4)) for k in range(5)]
    xlabels = [XLabel(b.slot_x + b.slot_w / 2, b.label) for i, b in enumerate(bars) if i % 6 == 0 or i == n - 1]
    return BarChart(width, height, top, bottom, left, right, bars, ticks, xlabels, sum(v for _, v in series), peak)
