"""The loudness map: every file as a dot on one loudness scale, now and after
Normalize, so you can see at a glance how far apart they are and how close
together they'll end up.

    now     where each file is, colored like its row
    after   where each will land, joined to where it is by a faint line
    │       the target, with the band lossless steps can land in shaded around it

Hover a dot to see its name and numbers; click it to select its row (Ctrl+click
to add it to the selection).
"""

from __future__ import annotations

import math
import tkinter as tk
from dataclasses import dataclass
from typing import Callable


@dataclass
class Point:
    key: str                # the row it belongs to
    now: float
    will_be: float | None   # None: it won't change
    color: str
    label: str              # shown on hover
    selected: bool = False


class LoudnessMap(tk.Canvas):
    HEIGHT = 150            # at 100% display scaling

    def __init__(self, master, *, bg: str, fg: str, muted: str, accent: str, band: str,
                 link: str, good: str, scale: float, on_pick: Callable[[str, bool], None]):
        self.k = scale
        super().__init__(master, height=int(self.HEIGHT * scale), bg=bg,
                         highlightthickness=0, bd=0)
        self.fg, self.muted, self.accent, self.band_color, self.link = fg, muted, accent, band, link
        self.good = good
        self.on_pick = on_pick
        self.points: list[Point] = []
        self.target = 0.0
        self.band = 0.75
        self.unit = "dB"
        self.title = ""
        self.placed: list[tuple[float, float, Point]] = []
        self.tip: tk.Toplevel | None = None
        self.small = ("Segoe UI", 8)
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<Motion>", self._hover)
        self.bind("<Leave>", lambda e: self._hide())
        self.bind("<Button-1>", lambda e: self._click(e, add=False))
        self.bind("<Control-Button-1>", lambda e: self._click(e, add=True))

    def show(self, points: list[Point], target: float, unit: str, band: float, title: str):
        self.points, self.target, self.unit, self.band, self.title = points, target, unit, band, title
        self.redraw()

    # --- Drawing ---

    def redraw(self):
        self.delete("all")
        self.placed = []
        k = self.k
        width, height = self.winfo_width(), self.winfo_height()
        if width < 80:
            return
        left, right = int(54 * k), width - int(18 * k)
        title_y, now_y, after_y = int(11 * k), int(50 * k), int(104 * k)
        reach = int(19 * k)                 # how far dots may stack above and below a strip
        axis_y = height - int(18 * k)
        dot = max(3, round(3.5 * k))

        self.create_text(int(10 * k), title_y, text=self.title or "Loudness map",
                         fill=self.muted, anchor="w", font=self.small)
        if not self.points:
            self.create_text(width // 2, (now_y + after_y) // 2,
                             text="Analyze to see every file on one loudness scale",
                             fill=self.muted, font=("Segoe UI", 9))
            return

        values = [p.now for p in self.points] + [p.will_be for p in self.points
                                                  if p.will_be is not None] + [self.target]
        middle = (min(values) + max(values)) / 2
        span = max(max(values) - min(values), 10.0) * 1.1   # never tighter than 10 dB
        low, high = middle - span / 2, middle + span / 2

        def x(v):
            return left + (v - low) / (high - low) * (right - left)

        # Target and its band, through both strips
        top, bottom = now_y - reach - dot, after_y + reach + dot
        self.create_rectangle(x(self.target - self.band), top, x(self.target + self.band),
                              bottom, fill=self.band_color, width=0)
        self.create_line(x(self.target), top, x(self.target), bottom, fill=self.accent,
                         width=max(1, round(1.5 * k)))
        self.create_text(x(self.target), top - int(2 * k), text=f"target {self.target:g}",
                         fill=self.accent, anchor="s", font=(self.small[0], 8, "bold"))
        for label, y in (("now", now_y), ("after", after_y)):
            self.create_text(int(10 * k), y, text=label, fill=self.muted, anchor="w",
                             font=self.small)

        # Axis
        self.create_line(left, axis_y, right, axis_y, fill=self.link)
        step = 1 if span <= 8 else 3 if span <= 24 else 6
        tick = math.ceil(low / step) * step
        while tick <= high:
            self.create_line(x(tick), axis_y, x(tick), axis_y + int(3 * k), fill=self.muted)
            self.create_text(x(tick), axis_y + int(4 * k), text=f"{tick:g}", fill=self.muted,
                             anchor="n", font=self.small)
            tick += step
        self.create_text(right, axis_y + int(4 * k), text=self.unit, fill=self.muted,
                         anchor="ne", font=self.small)

        # Dots: stacked above and below each strip's line where they'd overlap
        now_at = self._swarm([(p, p.now) for p in self.points], x, now_y, dot, reach)
        after_at = self._swarm([(p, p.will_be if p.will_be is not None else p.now)
                                for p in self.points], x, after_y, dot, reach)
        for point in self.points:      # links first, under the dots
            (ax, ay), (bx, by) = now_at[id(point)], after_at[id(point)]
            self.create_line(ax, ay, bx, by, fill=self.accent if point.selected else self.link)
        for point in sorted(self.points, key=lambda p: p.selected):
            landed = point.will_be is not None and                 abs(point.will_be - self.target) <= self.band + 0.01
            for (px, py), hollow, color in (
                    (now_at[id(point)], False, point.color),
                    (after_at[id(point)], point.will_be is None,
                     self.good if landed else point.color)):
                r = dot + (2 if point.selected else 0)
                self.create_oval(px - r, py - r, px + r, py + r, fill="" if hollow else color,
                                 outline=self.fg if point.selected else color,
                                 width=2 if point.selected else 1)
                self.placed.append((px, py, point))

    @staticmethod
    def _swarm(items, x, center: int, dot: int, reach: int) -> dict[int, tuple[float, float]]:
        """Place dots along a line, moving each up or down just enough to clear the
        ones already placed near it, but never further than reach. Where it's that
        crowded, a dot overlaps the fewest others it can."""
        placed: list[tuple[float, float]] = []
        result = {}
        gap = 2 * dot + 1
        slots = [0]
        for n in range(1, reach // gap + 1):
            slots += [-n * gap, n * gap]
        for point, value in sorted(items, key=lambda pv: pv[1]):
            px = x(value)
            near = [(qx, qy) for qx, qy in placed if abs(qx - px) < gap]

            def crowding(offset):
                return sum((qx - px) ** 2 + (qy - center - offset) ** 2 < gap ** 2
                           for qx, qy in near)
            best = min(slots, key=lambda o: (crowding(o), abs(o)))
            placed.append((px, center + best))
            result[id(point)] = (px, center + best)
        return result

    # --- Pointing ---

    def _nearest(self, event) -> Point | None:
        best, distance = None, (8 * self.k) ** 2
        for px, py, point in self.placed:
            d = (px - event.x) ** 2 + (py - event.y) ** 2
            if d <= distance:
                best, distance = point, d
        return best

    def _hover(self, event):
        point = self._nearest(event)
        self._hide()
        if point:
            self.tip = tk.Toplevel(self)
            self.tip.wm_overrideredirect(True)
            self.tip.wm_geometry(f"+{event.x_root + 14}+{event.y_root + 10}")
            tk.Label(self.tip, text=point.label, bg="#111214", fg=self.fg, justify="left",
                     padx=8, pady=5, font=("Segoe UI", 9)).pack()
            self.configure(cursor="hand2")
        else:
            self.configure(cursor="")

    def _hide(self):
        if self.tip:
            self.tip.destroy()
            self.tip = None

    def _click(self, event, add: bool):
        point = self._nearest(event)
        if point:
            self.on_pick(point.key, add)
