"""Draw the Actor's 512x512 Store icon with Pillow only (no fonts, no downloads).

A document page with a heading, text lines and a small table, and a dark badge with the Markdown mark
(the "M" and down arrow of github.com/dcurtis/markdown-mark, which is dedicated to the public domain).
Everything is drawn at 4x and scaled down, so the result is the same on every run.

    python assets/make_icon.py            # writes assets/icon.png next to this script
    python assets/make_icon.py out.png    # writes somewhere else
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw

SIZE = 512
SCALE = 4  # supersampling factor
BACKGROUND_TOP = (67, 56, 202)  # indigo
BACKGROUND_BOTTOM = (124, 58, 237)  # violet
PAGE = (255, 255, 255)
FOLD = (199, 210, 254)
HEADING = (67, 56, 202)
TEXT = (203, 213, 225)
GRID = (148, 163, 184)
TABLE_HEAD = (224, 231, 255)
BADGE = (15, 23, 42)
MARK = (255, 255, 255)

# Markdown mark glyphs in its 208 x 128 box: the "M" and the down arrow.
MARK_BOX = (208, 128)
MARK_M = [(30, 98), (30, 30), (50, 30), (70, 55), (90, 30), (110, 30), (110, 98), (90, 98), (90, 59), (70, 84),
          (50, 59), (50, 98)]
MARK_ARROW = [(155, 98), (125, 65), (145, 65), (145, 30), (165, 30), (165, 65), (185, 65)]


def _px(value: float) -> int:
    return round(value * SCALE)


def _box(x0: float, y0: float, x1: float, y1: float) -> tuple[int, int, int, int]:
    return _px(x0), _px(y0), _px(x1), _px(y1)


def _background() -> Image.Image:
    big = SIZE * SCALE
    gradient = Image.new("RGB", (1, big))
    for y in range(big):
        t = y / (big - 1)
        gradient.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(BACKGROUND_TOP, BACKGROUND_BOTTOM)))
    gradient = gradient.resize((big, big))
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle(_box(0, 0, SIZE, SIZE), radius=_px(112), fill=255)
    canvas = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    canvas.paste(gradient, (0, 0), mask)
    return canvas


def draw_icon() -> Image.Image:
    canvas = _background()
    draw = ImageDraw.Draw(canvas)

    # The page, with its top-right corner cut off and folded over.
    x0, y0, x1, y1, fold = 84, 64, 336, 404, 64
    page = Image.new("L", canvas.size, 0)
    page_draw = ImageDraw.Draw(page)
    page_draw.rounded_rectangle(_box(x0, y0, x1, y1), radius=_px(22), fill=255)
    page_draw.polygon([(_px(x1 - fold), _px(y0)), (_px(x1), _px(y0)), (_px(x1), _px(y0 + fold))], fill=0)
    canvas.paste((*PAGE, 255), (0, 0, *canvas.size), page)
    draw.polygon([(_px(x1 - fold), _px(y0)), (_px(x1 - fold), _px(y0 + fold)), (_px(x1), _px(y0 + fold))], fill=FOLD)

    # A heading and two lines of text.
    draw.rounded_rectangle(_box(116, 104, 242, 124), radius=_px(10), fill=HEADING)
    draw.rounded_rectangle(_box(116, 150, 304, 162), radius=_px(6), fill=TEXT)
    draw.rounded_rectangle(_box(116, 178, 276, 190), radius=_px(6), fill=TEXT)

    # A small table: a shaded header row and a 3 x 3 grid.
    tx0, ty0, tx1, ty1 = 116, 214, 304, 300
    rows, cols = 3, 3
    row_h = (ty1 - ty0) / rows
    draw.rectangle(_box(tx0, ty0, tx1, ty0 + row_h), fill=TABLE_HEAD)
    line = _px(4)
    for r in range(rows + 1):
        y = ty0 + r * row_h
        draw.line([(_px(tx0), _px(y)), (_px(tx1), _px(y))], fill=GRID, width=line)
    for c in range(cols + 1):
        x = tx0 + c * (tx1 - tx0) / cols
        draw.line([(_px(x), _px(ty0)), (_px(x), _px(ty1))], fill=GRID, width=line)

    # The Markdown badge over the lower right of the page.
    bx0, by0, bx1, by1 = 192, 300, 432, 448
    draw.rounded_rectangle(_box(bx0, by0, bx1, by1), radius=_px(26), fill=BADGE)
    scale = min((bx1 - bx0) / MARK_BOX[0], (by1 - by0) / MARK_BOX[1])
    ox = bx0 + ((bx1 - bx0) - MARK_BOX[0] * scale) / 2
    oy = by0 + ((by1 - by0) - MARK_BOX[1] * scale) / 2
    for shape in (MARK_M, MARK_ARROW):
        draw.polygon([(_px(ox + x * scale), _px(oy + y * scale)) for x, y in shape], fill=MARK)

    return canvas.resize((SIZE, SIZE), Image.Resampling.LANCZOS)


def main(argv: list[str]) -> Path:
    out = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent / "icon.png"
    draw_icon().save(out, format="PNG", optimize=True)
    return out


if __name__ == "__main__":
    print(main(sys.argv))
