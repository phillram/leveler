"""Draw Leveler's icon: uneven meter bars brought to one level line, in the
app's accent blue.

Run this only to change the icon; the result is committed.

    python tools/make_icon.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "assets" / "leveler.ico"
SIZES = (256, 128, 64, 48, 32, 16)
N = 1024  # draw big, downscale smooth

BG = (43, 45, 49, 255)
ACCENT = (88, 101, 242, 255)
DIM = (88, 101, 242, 90)
LIGHT = (230, 230, 230, 255)


def main() -> int:
    image = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    d = ImageDraw.Draw(image)
    d.rounded_rectangle((32, 32, N - 32, N - 32), radius=200, fill=BG)
    bottom, level = N * 0.80, N * 0.40
    width, gap = N * 0.11, N * 0.045
    left = (N - (5 * width + 4 * gap)) / 2
    # What each bar was before: faint, uneven. What it is now: solid, level.
    for n, before in enumerate((0.62, 0.22, 0.50, 0.30, 0.68)):
        x = left + n * (width + gap)
        d.rounded_rectangle((x, N * before, x + width, bottom), radius=N * 0.02, fill=DIM)
        d.rounded_rectangle((x, level, x + width, bottom), radius=N * 0.02, fill=ACCENT)
    d.rounded_rectangle((N * 0.16, level - N * 0.05, N * 0.84, level - N * 0.02),
                        radius=N * 0.015, fill=LIGHT)
    OUT.parent.mkdir(exist_ok=True)
    image.resize((256, 256), Image.LANCZOS).save(OUT, sizes=[(s, s) for s in SIZES])
    print(f"Wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
