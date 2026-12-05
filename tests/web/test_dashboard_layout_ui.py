"""
How the dashboard's boxes share the screen.

Side by side, the page is laid out to fit the window exactly, so a few pixels too many
show as a scrollbar for the whole page. The bottom row sits on the columns of the tile
row above it: Schedule is as wide as one tile of four, Optimization spans the other
three, and a fifth tile does not change that. Stacked on a phone, the chart has a height
of its own, so it looks the same whether the page was loaded upright or turned.
"""

import pytest

import tests.web.wizard_driver as wz  # noqa: F401  (keeps the shared skip behaviour)


def _box(page, selector):
    return page.evaluate(
        """(selector) => { const b = document.querySelector(selector).getBoundingClientRect();
            return {left: b.left, right: b.right, width: b.width, height: b.height}; }""",
        selector,
    )


def _tiles(page):
    return page.evaluate(
        """() => [...document.querySelectorAll('.top-box')].filter(e => e.offsetParent)
            .map(e => { const b = e.getBoundingClientRect(); return {left: b.left, right: b.right}; })"""
    )


@pytest.mark.parametrize("width, height", [(1280, 720), (1600, 900), (1920, 1080), (1024, 768)])
def test_the_page_fits_the_window_without_scrolling(page, width, height):
    page.set_viewport_size({"width": width, "height": height})
    scroll = page.evaluate(
        "[document.documentElement.scrollHeight, document.documentElement.scrollWidth]"
    )
    assert scroll == [height, width]


@pytest.mark.parametrize("width", [1280, 1600, 1920])
def test_schedule_is_one_tile_wide_and_optimization_three(page, width):
    page.set_viewport_size({"width": width, "height": 900})
    tiles = _tiles(page)
    assert len(tiles) == 4
    schedule, chart = _box(page, ".right-box"), _box(page, ".left-box")
    assert schedule["left"] == pytest.approx(tiles[3]["left"], abs=1)
    assert schedule["right"] == pytest.approx(tiles[3]["right"], abs=1)
    assert chart["left"] == pytest.approx(tiles[0]["left"], abs=1)
    assert chart["right"] == pytest.approx(tiles[2]["right"], abs=1)


def test_a_fifth_tile_leaves_schedule_its_width(page):
    page.set_viewport_size({"width": 1600, "height": 900})
    four = _box(page, ".right-box")
    page.evaluate("document.getElementById('managed_loads_box').style.display = ''")
    tiles = _tiles(page)
    assert len(tiles) == 5
    widths = [t["right"] - t["left"] for t in tiles]
    assert max(widths) - min(widths) < 1
    assert _box(page, ".right-box") == four


def test_a_turned_phone_draws_the_chart_area_as_a_fresh_load_does(page):
    page.set_viewport_size({"width": 390, "height": 844})
    fresh = _box(page, ".left-box > .content")
    page.set_viewport_size({"width": 844, "height": 390})
    page.set_viewport_size({"width": 390, "height": 844})
    turned = _box(page, ".left-box > .content")
    assert turned == fresh
    assert fresh["height"] >= 200
