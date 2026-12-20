"""The loudness map draws every file twice (now and after), and picks rows."""

from __future__ import annotations

import tkinter as tk

import pytest

from leveler.loudmap import LoudnessMap, Point


@pytest.fixture
def root():
    try:
        window = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    window.geometry("900x300")
    yield window
    window.destroy()


def test_draws_now_and_after_and_picks(root):
    picked = []
    canvas = LoudnessMap(root, bg="#000", fg="#fff", muted="#888", accent="#55f", band="#030",
                         link="#333", good="#0f0", scale=1.0,
                         on_pick=lambda key, add: picked.append((key, add)))
    canvas.pack(fill="both", expand=True)
    points = [Point(f"row{n}", -24 + n, -18.0 if n % 3 else None, "#fa0", f"file {n}")
              for n in range(20)]
    points += [Point("same", -18.0, -18.0, "#0f0", "crowd") for _ in range(30)]
    canvas.show(points, -18.0, "LUFS", 0.75, "Loudness map")
    root.update()
    assert len(canvas.placed) == 2 * len(points)
    x, y, point = canvas.placed[0]

    class Click:
        pass
    event = Click()
    event.x, event.y = int(x), int(y)
    canvas._click(event, add=False)
    assert picked and picked[0][1] is False
    # Crowded dots stay within their strip instead of spilling over the axis
    ys = [y for _, y, p in canvas.placed if p.key == "same"]
    assert max(ys) < canvas.winfo_height() - 18


def test_empty(root):
    canvas = LoudnessMap(root, bg="#000", fg="#fff", muted="#888", accent="#55f", band="#030",
                         link="#333", good="#0f0", scale=1.0, on_pick=lambda *a: None)
    canvas.pack(fill="both", expand=True)
    canvas.show([], -18.0, "LUFS", 0.75, "")
    root.update()
    assert canvas.placed == []
