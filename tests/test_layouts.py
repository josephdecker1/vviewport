import itertools

import pytest

from vviewport.layouts import LAYOUTS, tiles

COUNTS = {n: n for n in range(1, 17)}


@pytest.mark.parametrize("n", range(1, 17))
def test_tile_count_matches_layout_number(n):
    assert len(LAYOUTS[n]) == COUNTS[n]


@pytest.mark.parametrize("n", range(1, 17))
def test_tiles_cover_screen_without_overlap(n):
    rects = LAYOUTS[n]
    area = sum(w * h for _, _, w, h in rects)
    assert area == pytest.approx(1.0)
    for a, b in itertools.combinations(rects, 2):
        ox = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
        oy = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
        assert ox <= 1e-9 or oy <= 1e-9, (n, a, b)


def test_pixel_tiles():
    t = tiles(4, 1920, 1080)
    assert [(x.x, x.y, x.w, x.h) for x in t] == [(0, 0, 960, 540), (960, 0, 960, 540), (0, 540, 960, 540), (960, 540, 960, 540)]
