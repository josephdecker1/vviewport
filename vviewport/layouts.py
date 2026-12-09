"""The 16 fixed Viewport layouts.

Protect sends a layout number (1 to 16) and a list of slots. Slot N goes into tile N of the layout.
Shapes are read from the ASCII drawings in Silvenga/unifi-viewport-sdk spec/viewport-layout.md.
Each tile is (x, y, w, h) as fractions of the screen.
"""

from __future__ import annotations

from dataclasses import dataclass

Rect = tuple[float, float, float, float]


def _grid(cols: int, rows: int, cells: list[tuple[int, int, int, int]]) -> list[Rect]:
    return [(x / cols, y / rows, w / cols, h / rows) for x, y, w, h in cells]


def _row(cols: int, y: int, x0: int, n: int) -> list[tuple[int, int, int, int]]:
    return [(x0 + i, y, 1, 1) for i in range(n)]


def _even(cols: int, rows: int) -> list[Rect]:
    return _grid(cols, rows, [(c, r, 1, 1) for r in range(rows) for c in range(cols)])


def _sub(x: float, y: float, w: float, h: float, cols: int, rows: int) -> list[Rect]:
    return [(x + c * w / cols, y + r * h / rows, w / cols, h / rows) for r in range(rows) for c in range(cols)]


LAYOUTS: dict[int, list[Rect]] = {
    1: _even(1, 1),
    2: _even(2, 1),
    3: _grid(2, 2, [(0, 0, 1, 2), (1, 0, 1, 1), (1, 1, 1, 1)]),
    4: _even(2, 2),
    5: _grid(4, 2, [(0, 0, 2, 2), (2, 0, 1, 1), (3, 0, 1, 1), (2, 1, 1, 1), (3, 1, 1, 1)]),
    6: _grid(3, 3, [(0, 0, 2, 2), (2, 0, 1, 1), (2, 1, 1, 1)] + _row(3, 2, 0, 3)),
    7: _grid(4, 4, [(0, 0, 2, 2), (2, 0, 2, 2), (0, 2, 2, 2), (2, 2, 1, 1), (3, 2, 1, 1), (2, 3, 1, 1), (3, 3, 1, 1)]),
    8: _grid(5, 4, [(0, 0, 2, 2), (2, 0, 2, 2), (4, 0, 1, 1), (4, 1, 1, 1),
                    (0, 2, 2, 2), (2, 2, 2, 2), (4, 2, 1, 1), (4, 3, 1, 1)]),
    9: _even(3, 3),
    10: _grid(4, 4, [(0, 0, 2, 2), (2, 0, 1, 1), (3, 0, 1, 1), (2, 1, 1, 1), (3, 1, 1, 1),
                     (0, 2, 2, 2), (2, 2, 1, 1), (3, 2, 1, 1), (2, 3, 1, 1), (3, 3, 1, 1)]),
    11: _grid(5, 4, [(0, 0, 2, 2), (2, 0, 2, 2), (4, 0, 1, 1), (4, 1, 1, 1), (0, 2, 2, 2)]
              + _row(5, 2, 2, 3) + _row(5, 3, 2, 3)),
    12: _grid(6, 6, [(0, 0, 3, 3), (3, 0, 3, 3), (0, 3, 3, 3)]
              + _row(6, 3, 3, 3) + _row(6, 4, 3, 3) + _row(6, 5, 3, 3)),
    13: _grid(4, 4, [(0, 0, 2, 2), (2, 0, 1, 1), (3, 0, 1, 1), (2, 1, 1, 1), (3, 1, 1, 1)]
              + _row(4, 2, 0, 4) + _row(4, 3, 0, 4)),
    14: _grid(5, 4, [(0, 0, 2, 2)] + _row(5, 0, 2, 3) + _row(5, 1, 2, 3) + [(0, 2, 2, 2)]
              + _row(5, 2, 2, 3) + _row(5, 3, 2, 3)),
    # Layout 15 is the odd one: two halves on top, a 2x2 block and a 3x3 block below.
    15: [(0.0, 0.0, 0.5, 0.5), (0.5, 0.0, 0.5, 0.5)] + _sub(0.0, 0.5, 0.5, 0.5, 2, 2) + _sub(0.5, 0.5, 0.5, 0.5, 3, 3),
    16: _even(4, 4),
}

# Tiles where the real device forces the High channel (spec: "preferHq").
PREFER_HQ = {(1, 0), (6, 0)}


@dataclass(frozen=True)
class Tile:
    index: int
    x: int
    y: int
    w: int
    h: int


def tiles(layout: int, width: int, height: int, gap: int = 0) -> list[Tile]:
    """Pixel rectangles for a layout. Unknown layouts fall back to the smallest even grid that fits."""
    rects = LAYOUTS.get(layout)
    if rects is None:
        n = max(1, layout)
        side = 1
        while side * side < n:
            side += 1
        rects = _even(side, side)
    out = []
    half = gap // 2
    for i, (fx, fy, fw, fh) in enumerate(rects):
        x0, y0 = round(fx * width), round(fy * height)
        x1, y1 = round((fx + fw) * width), round((fy + fh) * height)
        out.append(Tile(i, x0 + half, y0 + half, max(1, x1 - x0 - gap), max(1, y1 - y0 - gap)))
    return out
