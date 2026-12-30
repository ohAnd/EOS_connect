"""
The managed loads tile and its overlay.

Two things are checked here that only a browser can answer: that the tile does not cost
its four neighbours their layout, and that the header chip and the menu actually open
something. The first cut did neither -- the tile pushed every other tile below the width
its labels need, and the chip was styled as clickable while being wired to nothing.
"""

import json

import pytest

import tests.web.wizard_driver as wz  # noqa: F401  (keeps the shared skip behaviour)


# Widths users actually have, including the 4:3 case that scaled the font by height and
# so produced the largest text in the narrowest tiles.
VIEWPORTS = [
    ("1920x1080", 1920, 1080),
    ("1680x1200", 1680, 1200),
    ("1440x900", 1440, 900),
    ("1280x800", 1280, 800),
    ("phone-portrait", 390, 844),
]

TWO_LOADS = [
    {
        "id": "pool", "type": "pool_heatpump", "reason": "below target temperature",
        "energy_needed_wh": 18400, "planned_wh": 18400, "released": True,
        "next_release_start": "2026-09-06T13:00:00+02:00",
        "temperature_c": 24.2, "target_temperature_c": 28.0,
    },
    {
        "id": "sauna", "type": "sauna", "reason": "at target temperature",
        "energy_needed_wh": 0, "planned_wh": 0, "released": False,
        "next_release_start": None, "temperature_c": 88.5, "target_temperature_c": 90.0,
    },
]

# Line boxes a text node really occupies. Header height is no use — the notification
# chips live in there and inflate it.
LINE_BOXES = """
(sel) => {
    const lines = (el) => {
        let max = 0;
        for (const node of el.childNodes) {
            if (node.nodeType !== Node.TEXT_NODE || !node.textContent.trim()) { continue; }
            const r = document.createRange();
            r.selectNodeContents(node);
            const rects = [...r.getClientRects()].filter(x => x.width > 0.5);
            max = Math.max(max, new Set(rects.map(x => Math.round(x.top))).size);
        }
        return max;
    };
    const out = [];
    for (const box of document.querySelectorAll('.top-box')) {
        if (box.offsetParent === null) { continue; }
        for (const cell of box.querySelectorAll('.content td, .content th')) {
            const n = lines(cell);
            if (n > 1) { out.push((box.id || 'tile') + ': ' + cell.textContent.trim().slice(0, 30)); }
        }
    }
    return out;
}
"""


def _seed(page, loads):
    """Put loads on the dashboard and replace the markup's placeholder text.

    The placeholders ("... next charge time") never appear at runtime, and measuring
    them reports wrapping that no user ever sees.
    """
    page.evaluate(
        """(loads) => {
            controlsManager.updateManagedLoads(loads);
            for (const el of document.querySelectorAll('.top-box td, .top-box th, .header_notification')) {
                if (el.textContent.trim().startsWith('...')) { el.textContent = '13:00'; }
            }
        }""",
        loads,
    )
    page.wait_for_timeout(80)


@pytest.mark.parametrize("label,width,height", VIEWPORTS)
def test_no_tile_wraps_once_managed_loads_are_configured(page, label, width, height):
    """
    The regression this exists for: a fifth tile took every other one from 400px to
    316px at 1680x1200, and Statistics and Battery State started wrapping.
    """
    page.set_viewport_size({"width": width, "height": height})
    _seed(page, TWO_LOADS)

    wrapped = page.evaluate(LINE_BOXES, None)
    assert wrapped == [], f"{label}: wrapped labels {wrapped}"


@pytest.mark.parametrize("label,width,height", VIEWPORTS)
def test_the_baseline_stays_clean_too(page, label, width, height):
    """The same check with no managed loads, so a fix here cannot break what was fine."""
    page.set_viewport_size({"width": width, "height": height})
    _seed(page, [])

    wrapped = page.evaluate(LINE_BOXES, None)
    assert wrapped == [], f"{label}: wrapped labels {wrapped}"


# Every line box under the tiles, nested markup included. LINE_BOXES above only reads
# direct text nodes, which is how the italic hint in Battery State -- an <i> inside its
# cell -- stayed invisible to it while it wrapped.
ALL_LINE_BOXES = """
() => {
    const out = [];
    for (const box of document.querySelectorAll('.top-box')) {
        if (box.offsetParent === null) { continue; }
        for (const cell of box.querySelectorAll('.content td, .content th')) {
            const r = document.createRange();
            r.selectNodeContents(cell);
            const rects = [...r.getClientRects()].filter(x => x.width > 0.5);
            if (new Set(rects.map(x => Math.round(x.top))).size > 1) {
                out.push((box.id || 'tile') + ': ' + cell.textContent.trim().slice(0, 34));
            }
        }
    }
    return out;
}
"""


@pytest.mark.parametrize("label,width,height", VIEWPORTS)
def test_the_fifth_tile_wraps_nothing_that_four_did_not(page, label, width, height):
    """
    The tile takes an equal share of the row rather than a capped one, so the four others
    are narrower than they were. Whatever fitted on one line without it has to still fit
    with it -- the text is sized from each tile's own width, so a fifth share makes every
    tile's text smaller rather than pushing a neighbour's label into a second line.

    A delta, not an absolute: this compares the row against itself with and without the
    tile, and still measures the placeholder text the markup ships. Whether the row fits
    at all, against the values a running install shows, is test_tile_sizing_ui.py.
    """
    page.set_viewport_size({"width": width, "height": height})

    _seed(page, [])
    before = page.evaluate(ALL_LINE_BOXES, None)
    _seed(page, TWO_LOADS)
    after = page.evaluate(ALL_LINE_BOXES, None)

    added = [cell for cell in after if cell not in before]
    assert added == [], f"{label}: the fifth tile wrapped {added}"


def test_the_tile_is_hidden_until_something_is_configured(page):
    _seed(page, [])
    assert page.evaluate(
        "() => document.getElementById('managed_loads_box').offsetParent === null"
    )


def test_the_tile_appears_with_one_row_per_load(page):
    _seed(page, TWO_LOADS)
    names = page.evaluate(
        "() => [...document.querySelectorAll('#managed_loads_rows .managed-load-name')]"
        ".map(e => e.textContent.trim())"
    )
    assert names == ["pool", "sauna"]


def test_long_names_are_clipped_rather_than_wrapped(page):
    """A wrapped name doubles the tile's height for no information."""
    page.set_viewport_size({"width": 1680, "height": 1200})
    _seed(page, [dict(TWO_LOADS[0], id="pool_heat_pump_south_terrace_upper")])

    overflow = page.evaluate(
        """() => {
            const el = document.querySelector('#managed_loads_rows .managed-load-name');
            return {clipped: el.scrollWidth > el.clientWidth,
                    style: getComputedStyle(el).textOverflow};
        }"""
    )
    assert overflow["style"] == "ellipsis"
    assert page.evaluate(LINE_BOXES, None) == []


def test_more_than_four_loads_collapse_into_a_count(page):
    """Otherwise the tile grows taller than its neighbours."""
    many = [dict(TWO_LOADS[0], id=f"load{i}") for i in range(7)]
    _seed(page, many)

    rows = page.evaluate(
        "() => document.querySelectorAll('#managed_loads_rows tr').length"
    )
    more = page.evaluate(
        "() => (document.querySelector('.managed-load-more') || {}).textContent || ''"
    )
    assert rows == 5           # four loads plus the summary row
    assert "+3 more" in more


def test_the_header_chip_sums_the_planned_energy(page):
    _seed(page, TWO_LOADS)
    text = page.evaluate(
        "() => document.getElementById('managed_loads_total').textContent.trim()"
    )
    assert text.startswith("18.4")


# ── The overlay ─────────────────────────────────────────────────────────────────

def test_the_header_chip_opens_the_overlay(page):
    """It was styled as clickable and wired to nothing."""
    _seed(page, TWO_LOADS)
    page.click("#managed_loads_total")
    page.wait_for_selector("#full_screen_overlay", state="visible")

    header = page.text_content("#full_screen_header")
    assert "Managed Loads" in header


def test_the_overlay_shows_every_configured_load(page):
    _seed(page, TWO_LOADS)
    page.click("#managed_loads_total")
    page.wait_for_selector("#full_screen_content")

    content = page.text_content("#full_screen_content")
    # Straight from the API, not from the tile — the overlay refetches for the detail.
    assert "pool" in content
    assert "Energy needed" in content


# ── The card ────────────────────────────────────────────────────────────────────

def test_the_energy_figure_is_split_into_why(page):
    """
    "Energy needed" alone was the most misread number here: for a pool it is dominated
    by two days of standing losses, so a 1.3 degree rise reads as 77 kWh and looks
    absurd until you are told what it is made of.
    """
    _open_overlay(page)
    content = page.text_content("#full_screen_content")
    assert "Energy needed" in content
    assert "to reach" in content
    assert "to hold it" in content


def test_coverage_says_whether_the_plan_is_enough(page):
    """Two numbers to compare became a state, because the comparison is the point."""
    _open_overlay(page)
    content = page.text_content("#full_screen_content")
    assert "covers" in content or "fully covered" in content


def test_a_shortfall_names_the_setting_behind_it(page):
    """
    It used to read "widen its window or raise the daily cap" whatever the cause. On a
    real install a 22 ct/kWh cap ruled out four fifths of the horizon while the window
    stood open from 06:00 to 23:00, so the page sent the user to the wrong setting.
    """
    _open_overlay(page)
    page.evaluate(
        """() => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 24000, planned_wh: 4800,
                plan: [], plan_reasons: [], model: {}, release: null, detail: {},
                plan_summary: {slots: 192, planned: 12, limited_by: 'above price cap',
                               limited_slots: 150, counts: {}}};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 900, 0);
        }"""
    )
    shown = page.text_content("#full_screen_content")
    assert "above price cap" in shown
    assert "150 of 192" in shown
    assert "raise or clear the price cap" in shown
    assert "widen the allowed window" not in shown


def test_each_limit_suggests_its_own_remedy(page):
    _open_overlay(page)
    for limit, remedy in [
        ("outside allowed hours", "widen the allowed window"),
        ("too cold to run", "lower the minimum outside temperature"),
        ("daily runtime cap", "raise the daily runtime cap"),
    ]:
        page.evaluate(
            """(limit) => {
                const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                    reason: 'below target', energy_needed_wh: 24000, planned_wh: 4800,
                    plan: [], plan_reasons: [], model: {}, release: null, detail: {},
                    plan_summary: {slots: 192, planned: 12, limited_by: limit,
                                   limited_slots: 100, counts: {}}};
                document.getElementById('full_screen_content').innerHTML =
                    controlsManager._managedLoadCard(load, 900, 0);
            }""",
            limit,
        )
        assert remedy in page.text_content("#full_screen_content")


def test_a_covered_plan_blames_nothing(page):
    _open_overlay(page)
    page.evaluate(
        """() => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'covering losses', energy_needed_wh: 5000, planned_wh: 5000,
                plan: [], plan_reasons: [], model: {}, release: null, detail: {},
                plan_summary: {slots: 192, planned: 40, limited_by: null,
                               limited_slots: 0, counts: {}}};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 900, 0);
        }"""
    )
    shown = page.text_content("#full_screen_content")
    assert "fully covered" in shown
    assert "Limited by" not in shown


def test_a_bar_says_why_it_is_empty(page):
    """The strip already had tooltips; they said "not planned" and nothing more."""
    _open_overlay(page)
    page.evaluate(
        """() => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 24000, planned_wh: 1600,
                plan: [1600, 0, 0, 0], plan_reasons: ['planned', 'above price cap',
                    'outside allowed hours', 'too cold to run'],
                model: {}, release: null, detail: {}};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 3600, 0);
        }"""
    )
    tips = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content div[data-slot-bar]')]
            .map(e => e.getAttribute('title'))"""
    )
    assert any("above price cap" in t for t in tips)
    assert any("too cold to run" in t for t in tips)


def _render_strip(page, plan, reasons):
    page.evaluate(
        """([plan, reasons]) => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 9000, planned_wh: 1600,
                plan: plan, plan_reasons: reasons, model: {}, release: null, detail: {}};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 3600, 0);
        }""",
        [plan, reasons],
    )


def _bar_colours(page):
    return page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content div[data-slot-bar]')]
            .map(e => getComputedStyle(e).backgroundColor)"""
    )


def _render_with_ambient(page, plan, reasons, ambient, water=None, detail=None):
    _open_overlay(page)
    page.evaluate(
        """([plan, reasons, ambient, water, detail]) => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 9000, planned_wh: 1600,
                plan: plan, plan_reasons: reasons, model: {}, release: null,
                detail: detail || {},
                ambient_series: ambient, water_series: water};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 3600, 0);
        }""",
        [plan, reasons, ambient, water, detail],
    )


AMBIENT = {
    "forecast_c": [13.0, 14.0, 16.0, 18.0],
    "adapted_c": [8.0, 10.5, 13.5, 16.5],
    "min_ambient_c": 12.0,
}


def test_the_temperature_panel_draws_both_readings(page):
    """
    Two lines, because the question is what the correction *did*: the forecast as it
    arrived and the figure the model actually planned against.
    """
    _render_with_ambient(page, [1600, 0, 0, 0],
                         ['planned', 'too cold to run', 'planned', 'planned'], AMBIENT)
    paths = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content svg path')]
            .map(p => ({d: p.getAttribute('d'),
                        dash: p.getAttribute('stroke-dasharray'),
                        stroke: p.getAttribute('stroke')}))"""
    )
    assert len(paths) == 2, paths
    solid = [p for p in paths if not p["dash"]]
    dashed = [p for p in paths if p["dash"]]
    assert len(solid) == 1 and len(dashed) == 1, paths
    # Identity is line style, not hue - the strip above already spends the palette.
    assert solid[0]["d"].count("L") == 3
    assert dashed[0]["d"].count("L") == 3


def test_the_panel_is_absent_without_an_outdoor_forecast(page):
    """Indoor loads have no forecast to correct, so there is nothing to show."""
    _open_overlay(page)
    _render_strip(page, [1600, 0, 0, 0], ['planned', 'not needed', 'planned', 'planned'])
    assert page.evaluate(
        "() => document.querySelectorAll('#full_screen_content svg path').length"
    ) == 0


def test_the_cut_off_is_drawn_and_named(page):
    """Colour alone never carries it: the line has a label and a legend entry."""
    _render_with_ambient(page, [1600, 0, 0, 0],
                         ['planned', 'too cold to run', 'planned', 'planned'], AMBIENT)
    text = page.evaluate("() => document.getElementById('full_screen_content').innerText")
    assert "Too cold below 12" in text
    assert "Outside" in text


WATER = {
    "history_c": [24.0, 24.2, None, None],
    "projected_c": [None, None, 25.1, 26.4],
    "target_c": 29.0,
}


def test_a_value_sits_with_its_chart_not_in_a_distant_row(page):
    """
    On a wide screen a label on the left and its value on the right are a hand-span
    apart, and the number only means anything beside the line it describes. Where a
    chart carries the figure, the row is not repeated above it.
    """
    _render_with_ambient(page, [1600, 0, 0, 0], ['planned'] * 4, AMBIENT, WATER,
                         detail={"temperature_c": 25.8, "target_temperature_c": 29.0,
                                 "ambient_now_c": 8.9})
    text = page.evaluate("() => document.getElementById('full_screen_content').innerText")
    assert "Water 25.8" in text, text
    assert "Outside 8.9" in text, text
    # ...and the standalone rows are gone, provenance included - it is a working.
    assert "Outside now" not in text, text
    assert "Where that came from" not in text, text


def test_a_number_with_no_chart_says_where_it_came_from(page):
    """
    The provenance rides with the number when nothing else can carry it. A sensor
    reading held flat across a two-day horizon is not a forecast, and the card is the
    only place that says so - the alternative is a figure that looks measured and is
    silently constant from here to tomorrow night.
    """
    _render_with_ambient(page, [1600, 0, 0, 0], ['planned'] * 4, None, None,
                         detail={"ambient_now_c": 20.7, "ambient_measured_c": 20.7,
                                 "ambient_source": "sensor"})
    text = page.evaluate("() => document.getElementById('full_screen_content').innerText")
    assert "held flat" in text, text
    assert "Latitude and Longitude under System" in text, text


def test_nothing_to_go_on_at_all_names_both_ways_out(page):
    """A fixed guess is not a measurement, and the card has to say what to do."""
    _render_with_ambient(page, [1600, 0, 0, 0], ['planned'] * 4, None, None,
                         detail={"ambient_now_c": 15.0, "ambient_source": "fallback"})
    text = page.evaluate("() => document.getElementById('full_screen_content').innerText")
    assert "fixed guess" in text
    assert "Latitude and Longitude under System" in text
    assert "ambient temperature sensor" in text


def test_a_value_with_no_chart_to_carry_it_keeps_its_row(page):
    """An indoor load, or one with no forecast, still has to show the number."""
    _render_with_ambient(page, [1600, 0, 0, 0], ['planned'] * 4, None, None,
                         detail={"temperature_c": 25.8, "target_temperature_c": 29.0,
                                 "ambient_now_c": 8.9})
    text = page.evaluate("() => document.getElementById('full_screen_content').innerText")
    assert "Outside now" in text, text
    assert "Temperature" in text, text


def test_the_slot_legend_sits_under_the_slots(page):
    """Each legend belongs to its own chart, not to the bottom of the card."""
    _render_with_ambient(page, [1600, 0, 0, 0],
                         ['planned', 'too cold to run', 'planned', 'planned'],
                         AMBIENT, WATER)
    order = page.evaluate(
        """() => {
            const t = document.getElementById('full_screen_content').innerText;
            return {will: t.indexOf('Will run'), temps: t.indexOf('Temperatures'),
                    target: t.indexOf('Target 29')};
        }"""
    )
    assert order["will"] > 0 and order["temps"] > 0
    assert order["will"] < order["temps"], "the slot legend must precede the next chart"
    assert order["temps"] < order["target"], "the target legend belongs to its own chart"


def test_water_and_air_are_both_drawn_and_told_apart(page):
    """
    Entity by colour, provenance by line style. Four lines, two of each - and the gap
    between water and air is the loss rate, which is the point of showing them together.
    """
    _render_with_ambient(page, [1600, 0, 0, 0],
                         ['planned'] * 4, AMBIENT, WATER)
    paths = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content svg path')]
            .map(p => ({dash: !!p.getAttribute('stroke-dasharray'),
                        stroke: p.getAttribute('stroke')}))"""
    )
    assert len(paths) == 4, paths
    water = [p for p in paths if p["stroke"] == "#c98500"]
    assert len(water) == 2, paths
    assert sorted(p["dash"] for p in water) == [False, True], "measured and projected"
    air = [p for p in paths if p["stroke"] != "#c98500"]
    assert sorted(p["dash"] for p in air) == [False, True]


def test_each_plot_explains_its_own_two_lines(page):
    """
    Solid against dashed is the only thing telling the two apart in each plot, and an
    unnamed dash pattern is a riddle. Both are in the legend, under their own chart.
    """
    _render_with_ambient(page, [1600, 0, 0, 0], ['planned'] * 4, AMBIENT, WATER)
    text = page.evaluate("() => document.getElementById('full_screen_content').innerText")
    for label in ("Measured", "Projected", "Corrected to your site", "As forecast"):
        assert label in text, f"{label!r} missing from the legends"
    # Solid first: the line the plan stands on, whatever order they are drawn in.
    assert text.index("Measured") < text.index("Projected")
    assert text.index("Corrected to your site") < text.index("As forecast")


def test_the_outside_hover_shows_both_readings_and_the_gap(page):
    """
    The deviation is the reason this plot has two lines, so the hover has to carry it.
    Showing only the corrected figure hid how far the model has learned the site sits
    from what the forecast says.
    """
    _render_with_ambient(page, [1600, 0, 0, 0], ['planned'] * 4, AMBIENT, WATER)
    tips = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content div[data-temp-cell]')]
            .map(e => e.getAttribute('title'))"""
    )
    outside = [t for t in tips if "forecast" in t and "model uses" in t]
    assert outside, tips[:4]
    # AMBIENT slot 0: forecast 13.0, adapted 8.0
    assert "forecast 13.0" in outside[0], outside[0]
    assert "model uses 8.0" in outside[0], outside[0]
    assert "5.0 K" in outside[0], outside[0]


def test_the_two_plots_no_longer_say_the_same_thing(page):
    """They shared one tooltip row, so hovering either gave the identical text."""
    _render_with_ambient(page, [1600, 0, 0, 0], ['planned'] * 4, AMBIENT, WATER)
    tips = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content div[data-temp-cell]')]
            .map(e => e.getAttribute('title'))"""
    )
    water = [t for t in tips if "water" in t]
    outside = [t for t in tips if "model uses" in t]
    assert water and outside
    assert not (set(water) & set(outside)), "the two plots still share a tooltip"


def test_the_history_and_the_projection_do_not_join_across_the_gap(page):
    """
    History stops at now and the projection starts there. Bridging the two would draw
    a line through slots neither of them speaks for.
    """
    _render_with_ambient(page, [1600, 0, 0, 0], ['planned'] * 4, AMBIENT, WATER)
    ds = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content svg path')]
            .filter(p => p.getAttribute('stroke') === '#c98500')
            .map(p => p.getAttribute('d'))"""
    )
    for d in ds:
        assert d.count("M") == 1, d          # one unbroken run each, no bridging
    assert sum(d.count("L") for d in ds) == 2


def test_the_target_is_drawn_and_named(page):
    _render_with_ambient(page, [1600, 0, 0, 0], ['planned'] * 4, AMBIENT, WATER)
    text = page.evaluate("() => document.getElementById('full_screen_content').innerText")
    assert "Target 29" in text
    assert "Water" in text


def test_a_load_with_no_outdoor_forecast_still_shows_its_own_temperature(page):
    """A hot-water tank indoors has no forecast to correct, but it still has a store."""
    _render_with_ambient(page, [1600, 0, 0, 0], ['planned'] * 4, None, WATER)
    paths = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content svg path')]
            .map(p => p.getAttribute('stroke'))"""
    )
    assert paths and all(p == "#c98500" for p in paths), paths


def test_a_colder_reading_sits_below_the_forecast_on_the_panel(page):
    """
    The whole point of the picture. Lower temperature must draw lower, so the shape
    tells the reader which way the correction went without reading a number.
    """
    _render_with_ambient(page, [1600, 0, 0, 0],
                         ['planned', 'planned', 'planned', 'planned'], AMBIENT)
    ys = page.evaluate(
        """() => {
            const paths = [...document.querySelectorAll('#full_screen_content svg path')];
            const first = p => parseFloat(p.getAttribute('d').split(',')[1]);
            const solid = paths.find(p => !p.getAttribute('stroke-dasharray'));
            const dashed = paths.find(p => p.getAttribute('stroke-dasharray'));
            return {adapted: first(solid), forecast: first(dashed)};
        }"""
    )
    # y grows downward in the viewBox, so the colder adapted line has the larger y.
    assert ys["adapted"] > ys["forecast"], ys


def test_every_slot_of_the_panel_is_hoverable(page):
    _render_with_ambient(page, [1600, 0, 0, 0],
                         ['planned', 'planned', 'planned', 'planned'], AMBIENT)
    tips = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content div[data-temp-cell]')]
            .map(e => e.getAttribute('title')).filter(t => t.includes('model uses'))"""
    )
    assert len(tips) == 4, tips
    assert "below the 12.0" in tips[0], tips[0]


def test_the_strip_colours_a_capped_slot_differently_from_a_disallowed_one(page):
    """
    Blue says it will run. A slot that could have run but was rationed, and one that
    was never allowed to, are different problems with different remedies -- so they
    cannot look the same as each other or as an empty one.
    """
    _open_overlay(page)
    _render_strip(page,
                  [1600, 0, 0, 0],
                  ['planned', 'above price cap', 'too cold to run', 'not needed'])

    colours = _bar_colours(page)
    assert len(set(colours)) == 4, colours


def test_every_capped_reason_shares_one_colour(page):
    """Three hues is the safe limit when any two states can sit side by side."""
    _open_overlay(page)
    _render_strip(page,
                  [0, 0, 0],
                  ['above price cap', 'daily runtime cap', 'shared power budget'])
    assert len(set(_bar_colours(page))) == 1


def test_every_not_allowed_reason_shares_one_colour(page):
    _open_overlay(page)
    _render_strip(page,
                  [0, 0, 0, 0],
                  ['outside allowed hours', 'out of season', 'too cold to run',
                   'after deadline'])
    assert len(set(_bar_colours(page))) == 1


def test_only_the_running_bars_carry_height(page):
    """A colour must never be readable as a quantity; only the blue bars are."""
    _open_overlay(page)
    _render_strip(page, [1600, 800, 0, 0],
                  ['planned', 'planned', 'above price cap', 'too cold to run'])

    heights = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content div[data-slot-bar]')]
            .map(e => e.getBoundingClientRect().height)"""
    )
    assert heights[0] > heights[1] > heights[2]      # energy orders the blue bars
    assert abs(heights[2] - heights[3]) < 1.0        # both blocked bands, same height


def test_the_strip_names_the_states_it_shows(page):
    """Identity is never colour alone."""
    _open_overlay(page)
    _render_strip(page, [1600, 0, 0],
                  ['planned', 'above price cap', 'too cold to run'])

    shown = page.text_content("#full_screen_content")
    assert "Will run" in shown
    assert "Capped" in shown
    assert "Not allowed then" in shown


def test_a_state_that_is_absent_is_not_in_the_legend(page):
    _open_overlay(page)
    _render_strip(page, [1600, 0], ['planned', 'above price cap'])
    shown = page.text_content("#full_screen_content")
    assert "Capped" in shown
    assert "Not allowed then" not in shown


def test_the_ambient_input_and_its_provenance_are_shown(page):
    """
    A prediction standing on a guessed constant looks exactly like one standing on a
    forecast. That is how the placeholder-ambient bug stayed invisible.
    """
    _open_overlay(page)
    content = page.text_content("#full_screen_content")
    assert "Outside now" in content
    assert ("weather forecast" in content
            or "your sensor" in content
            or "fixed guess" in content)


def test_a_disagreement_between_sensor_and_forecast_is_shown(page):
    """
    "Outside now" promises a measurement. Showing a regional forecast under that label
    while the thermometer at the site reads 3 K lower hides a quarter of the pool's
    standing loss.
    """
    _open_overlay(page)
    content = page.text_content("#full_screen_content")
    # The harness has no ambient sensor, so it shows the single figure and its source.
    assert "Outside now" in content

    # With a sensor that disagrees, both numbers appear.
    page.evaluate(
        """() => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 1000, planned_wh: 1000,
                plan: [], model: {}, release: null,
                detail: {ambient_now_c: 17.9, ambient_measured_c: 14.9,
                         ambient_source: 'forecast_corrected'}};
            const html = controlsManager._managedLoadCard(load, 3600, 0);
            document.getElementById('full_screen_content').innerHTML = html;
        }"""
    )
    shown = page.text_content("#full_screen_content")
    assert "14.9" in shown and "measured" in shown
    assert "17.9" in shown and "model using" in shown
    assert "corrected to your sensor" in shown


def test_agreeing_values_are_not_shown_twice(page):
    _open_overlay(page)
    page.evaluate(
        """() => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 1000, planned_wh: 1000,
                plan: [], model: {}, release: null,
                detail: {ambient_now_c: 15.0, ambient_measured_c: 15.1,
                         ambient_source: 'forecast_corrected'}};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 3600, 0);
        }"""
    )
    assert "model using" not in page.text_content("#full_screen_content")


def test_the_rating_is_given_in_both_currencies(page):
    """It is electrical; everything above it on the card is derived from heat."""
    _open_overlay(page)
    content = page.text_content("#full_screen_content")
    assert "W electrical" in content
    assert "of heat" in content


def test_calibration_offers_a_reset(page):
    _open_overlay(page)
    assert page.query_selector("#full_screen_content button") is not None
    assert "Calibration" in page.text_content("#full_screen_content")


def test_resetting_the_calibration_reaches_the_backend(page):
    _open_overlay(page)
    # The calibration lives behind the fold now, which is also the real path a user
    # takes to it: the summary names it, and opening is the first click.
    page.click("#full_screen_content summary:has-text('How this was worked out')")
    before = page.text_content("#full_screen_content")
    assert "running on the values from your configuration form" in before

    page.click("#full_screen_content button:has-text('Reset')")
    page.wait_for_timeout(400)

    # The overlay reopens against the API, so a stale card would be a failure here.
    # A reset puts it back to nothing observed, which is the one case where
    # waiting really is the answer - so it says so with a count, not a percentage.
    after = page.text_content("#full_screen_content")
    assert "learning (0 of 30 observations)" in after, after


def test_the_fold_stays_open_when_the_card_is_rebuilt(page):
    """
    Reset lives inside the fold and reopens the overlay, so without this the section
    would shut the moment you acted in it.
    """
    _open_overlay(page)
    page.click("#full_screen_content summary:has-text('How this was worked out')")
    page.click("#full_screen_content button:has-text('Reset')")
    page.wait_for_timeout(400)

    still_open = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content details')]
            .some(d => d.open)"""
    )
    assert still_open, "the fold closed under the reader"


def test_what_the_reader_came_for_is_never_folded(page):
    """
    The fold is for workings. What it will do, when, and whether it can get there stay
    where a first glance lands.
    """
    _open_overlay(page)
    shown = page.evaluate(
        """() => {
            const root = document.getElementById('full_screen_content');
            const folded = [...root.querySelectorAll('details')]
                .map(d => d.textContent).join(' ');
            return {all: root.textContent, folded: folded};
        }"""
    )
    for visible in ("Energy needed", "Planned slots", "Temperature"):
        assert visible in shown["all"]
        assert visible not in shown["folded"], f"{visible} must not be behind the fold"


def test_the_menu_offers_managed_loads_only_once_configured(page):
    _seed(page, [])
    page.evaluate("() => showMainMenu('v', 'b', 'g')")
    assert "Managed Loads" not in page.text_content("#main-dropdown-menu")
    page.evaluate("() => closeDropdownMenu()")

    _seed(page, TWO_LOADS)
    page.evaluate("() => showMainMenu('v', 'b', 'g')")
    assert "Managed Loads" in page.text_content("#main-dropdown-menu")


def _menu_entries(page):
    page.evaluate("() => showMainMenu('v', 'b', 'g')")
    entries = page.evaluate(
        r"""() => [...document.querySelectorAll('#main-dropdown-menu > div')]
            .map(d => d.textContent.replace(/\s+/g, ' ').trim())"""
    )
    page.evaluate("() => closeDropdownMenu()")
    return entries


def test_the_menu_groups_managed_loads_with_override_controls(page):
    """
    Both are "what is being done to a load right now", so they belong together at the
    top. Managed Loads was below Alarms, which is where diagnostics live.
    """
    _seed(page, TWO_LOADS)
    entries = _menu_entries(page)

    at = entries.index("Override Controls")
    assert entries[at + 1:at + 3] == ["Managed Loads", "PV Auto-Scaling"]


def test_pv_autoscaling_is_offered_even_with_no_managed_loads(page):
    """It is not conditional on anything: its overlay is how a user checks it is running."""
    _seed(page, [])
    entries = _menu_entries(page)

    at = entries.index("Override Controls")
    assert entries[at + 1] == "PV Auto-Scaling"


# ── The tile in its row ────────────────────────────────────────────────────────

@pytest.mark.parametrize("label,width,height", VIEWPORTS)
def test_the_tile_is_as_wide_as_its_neighbours(page, label, width, height):
    """
    It was capped narrower than the four full tiles to protect their labels, and a short
    fifth tile in a row of four equal ones read as unfinished. The labels are protected
    by the row's font size now, so every tile takes the same share.
    """
    page.set_viewport_size({"width": width, "height": height})
    _seed(page, TWO_LOADS)

    widths = page.evaluate(
        """() => [...document.querySelectorAll('.top-box')]
            .filter(b => b.offsetParent !== null)
            .map(b => [b.id || 'tile', Math.round(b.getBoundingClientRect().width)])"""
    )
    measured = [w for _, w in widths]
    assert max(measured) - min(measured) <= 1, f"{label}: uneven tiles {widths}"


@pytest.mark.parametrize("label,width,height", VIEWPORTS)
def test_the_chip_sits_where_every_other_tile_puts_its_own(page, label, width, height):
    """
    The chip was laid out in flow next to the title, so it floated in the middle of the
    header while every other tile's sits against the right edge.
    """
    page.set_viewport_size({"width": width, "height": height})
    _seed(page, TWO_LOADS)

    insets = page.evaluate(
        """() => [...document.querySelectorAll('.top-box')]
            .filter(b => b.offsetParent !== null)
            .map(b => {
                const header = b.querySelector('.header');
                const chips = [...header.querySelectorAll('.header_notification')];
                const right = chips[chips.length - 1].getBoundingClientRect().right;
                return [b.id || 'tile',
                        Math.round(header.getBoundingClientRect().right - right)];
            })"""
    )
    measured = [inset for _, inset in insets]
    assert max(measured) - min(measured) <= 1, f"{label}: chips misaligned {insets}"


def test_the_header_title_never_sits_under_its_chip(page):
    """
    "Managed Loads" plus an energy value is the longest title-and-chip pairing on the
    row, and with the chip positioned over the end of the header the two met: "38.4 kWh"
    landed on top of the title. Padding wide enough to clear it wraps the title instead,
    so this header is a grid: an icon column, the centred title, and the chip.
    """
    for _, width, height in VIEWPORTS:
        page.set_viewport_size({"width": width, "height": height})
        _seed(page, TWO_LOADS)
        overlap = page.evaluate(
            """() => {
                const h = document.querySelector('#managed_loads_box > .header');
                const t = h.querySelector('.header-title').getBoundingClientRect();
                const c = h.querySelector('.header_notification').getBoundingClientRect();
                const x = Math.min(t.right, c.right) - Math.max(t.left, c.left);
                const y = Math.min(t.bottom, c.bottom) - Math.max(t.top, c.top);
                return (x > 0.5 && y > 0.5) ? Math.round(x) : 0;
            }"""
        )
        assert overlap == 0, f"{width}x{height}: title and chip overlap by {overlap}px"


def test_the_header_title_stays_on_one_line(page):
    for _, width, height in VIEWPORTS:
        page.set_viewport_size({"width": width, "height": height})
        _seed(page, TWO_LOADS)
        lines = page.evaluate(
            """() => {
                const el = document.querySelector('#managed_loads_box .header-title');
                const r = document.createRange();
                r.selectNodeContents(el);
                const rects = [...r.getClientRects()].filter(x => x.width > 0.5);
                return new Set(rects.map(x => Math.round(x.top))).size;
            }"""
        )
        assert lines == 1, f"{width}x{height}: header title wraps to {lines} lines"


# ── The plan strip ──────────────────────────────────────────────────────────────

def _open_overlay(page):
    _seed(page, TWO_LOADS)
    page.click("#managed_loads_total")
    page.wait_for_selector("#full_screen_content")


def test_the_plan_strip_is_labelled_with_the_time_of_day(page):
    """Bars alone say roughly when; the axis says exactly when."""
    _open_overlay(page)
    ticks = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content span')]
            .map(e => e.textContent.trim())
            .filter(t => /^[0-2][0-9]$/.test(t))"""
    )
    # Every six hours across a two-day horizon, starting at the plan's midnight as
    # the browser's clock reads it: this harness runs the server in Berlin and the
    # browser in UTC, so that midnight is labelled 23.
    first = page.evaluate(
        """async () => {
            const data = await (await fetch('api/managed_loads/')).json();
            return String(new Date(data.loads[0].plan_anchor).getHours()).padStart(2, '0');
        }"""
    )
    hours = [int(t) for t in ticks]
    assert ticks[0] == first
    assert all((b - a) % 24 == 6 for a, b in zip(hours, hours[1:4]))
    assert len(ticks) >= 8


def test_the_plan_strip_names_both_days(page):
    _open_overlay(page)
    content = page.text_content("#full_screen_content")
    today = page.evaluate(
        """() => new Date().toLocaleDateString(navigator.language,
            {weekday: 'short', day: 'numeric', month: 'short'})"""
    )
    assert today in content


def test_hovering_a_bar_gives_the_time_the_energy_and_the_running_total(page):
    _open_overlay(page)
    tips = page.evaluate(
        """() => [...document.querySelectorAll('#full_screen_content div[data-slot-bar]')]
            .map(e => e.getAttribute('title'))"""
    )
    planned = [t for t in tips if "planned" in t and "not planned" not in t]
    assert planned, "no planned slot carried a tooltip"
    assert "Wh planned" in planned[0]
    assert "cumulative" in planned[0]
    # A time range, not just an index.
    assert "\u2013" in planned[0] or "-" in planned[0] or ":" in planned[0]

    # An idle slot names why it is idle. It used to say only "not planned", which is
    # the one thing the reader could already see from the bar being empty.
    idle = [t for t in tips if "Wh planned" not in t]
    assert idle, "idle slots should carry a tooltip too"
    assert all(t.count("\u00b7") >= 1 for t in idle), idle[:3]


def test_the_current_slot_is_marked_once_per_load(page):
    _open_overlay(page)
    marked, strips = page.evaluate(
        """() => {
            const tips = [...document.querySelectorAll('#full_screen_content div[data-slot-bar]')]
                .map(e => e.getAttribute('title'))
                .filter(t => t.includes('happening now'));
            // The label itself, not every ancestor that contains it.
            const strips = [...document.querySelectorAll('#full_screen_content div')]
                .filter(e => e.children.length === 0
                    && e.textContent.trim().startsWith('Planned slots')).length;
            return [tips.length, strips];
        }"""
    )
    assert strips > 0
    assert marked == strips, "every plan strip marks exactly one current slot"


def test_the_menu_entry_opens_the_same_overlay(page):
    _seed(page, TWO_LOADS)
    page.evaluate("() => showManagedLoadsMenu()")
    page.wait_for_selector("#full_screen_overlay", state="visible")
    assert "Managed Loads" in page.text_content("#full_screen_header")


def test_a_wholly_blocked_plan_still_draws_its_strip(page):
    """
    The strip used to be skipped whenever nothing was planned -- hiding it in the one
    case where it explains the most: a price cap that ruled out the entire horizon.
    """
    _open_overlay(page)
    _render_strip(page, [0, 0, 0, 0],
                  ['above price cap'] * 4)

    assert len(_bar_colours(page)) == 4
    assert "Capped" in page.text_content("#full_screen_content")


def test_a_plan_with_nothing_to_say_draws_no_strip(page):
    """An idle, satisfied load should not sprout an empty chart."""
    _open_overlay(page)
    _render_strip(page, [0, 0, 0], ['not needed', 'past', 'not needed'])
    assert _bar_colours(page) == []


def test_an_undersized_appliance_is_not_blamed_on_a_setting(page):
    """
    When nothing can close the gap, naming the biggest blocker is true and useless:
    the user raises the price cap and the pool still never reaches target.
    """
    _open_overlay(page)
    page.evaluate(
        """() => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 36600, planned_wh: 12400,
                plan: [], plan_reasons: [], model: {}, release: null, detail: {},
                plan_summary: {slots: 192, planned: 31, limited_by: 'above price cap',
                               limited_slots: 43, counts: {}, over_committed: true,
                               reachable_wh: 29600, shortfall_wh: 24200}};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 900, 0);
        }"""
    )
    # Normalised: the sentence wraps across source lines in the template.
    shown = " ".join(page.text_content("#full_screen_content").split())
    assert "29.6 kWh" in shown
    assert "No setting closes that gap" in shown
    assert "raise or clear the price cap" not in shown


def test_a_measured_cover_is_told_apart_from_an_assumed_one(page):
    """
    The cover factor is now an output, not a setting, and the card must say which:
    "it cuts losses by 65%" and "we still assume it cuts losses by 65%" are different
    claims, and only one of them is evidence.
    """
    _open_overlay(page)
    for identified, expected in [
        (True, "measures out at 65% off"),
        (False, "still assumed to cut the heat loss by 65%"),
    ]:
        page.evaluate(
            """(identified) => {
                const model = {confidence: 0.8, loss_samples: 40, cop_samples: 20,
                               fit_quality: 0.9, cover_loss_factor: 0.35,
                               cover_identified: identified};
                document.getElementById('full_screen_content').innerHTML =
                    controlsManager._managedLoadCalibration({id: 'pool'}, model);
            }""",
            identified,
        )
        shown = " ".join(page.text_content("#full_screen_content").split())
        assert expected in shown


def test_a_store_with_no_cover_says_nothing_about_one(page):
    _open_overlay(page)
    page.evaluate(
        """() => {
            const model = {confidence: 0.8, loss_samples: 40, cop_samples: 20,
                           fit_quality: 0.9, cover_loss_factor: 1.0};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCalibration({id: 'tank'}, model);
        }"""
    )
    assert "cover" not in page.text_content("#full_screen_content").lower()


def _card_with(page, summary_extra):
    page.evaluate(
        """(extra) => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 20000, planned_wh: 20000,
                plan: [], plan_reasons: [], model: {}, release: null,
                detail: {mean_cop: 4.0},
                plan_summary: Object.assign(
                    {slots: 192, planned: 40, limited_by: null, limited_slots: 0,
                     counts: {}}, extra)};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 900, 0);
        }""",
        summary_extra,
    )
    return " ".join(page.text_content("#full_screen_content").split())


def test_the_card_says_what_the_plan_costs(page):
    """Whatever the figure is, it reaches the card from the plan summary."""
    _open_overlay(page)
    assert "21.4 ct/kWh" in _card_with(page, {"avg_price_ct_kwh": 21.4})


def test_a_plan_with_no_price_information_says_nothing_about_one(page):
    _open_overlay(page)
    assert "Averages" not in _card_with(page, {"avg_price_ct_kwh": None})



def _price_line(page, price, scheduled, measured=False, shared=False):
    page.evaluate(
        """([price, scheduled, measured, shared]) => {
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadPlanPrice(
                    {plan_summary: {avg_price_ct_kwh: price,
                                    price_is_measured: measured,
                                    price_is_shared: shared}}, scheduled);
        }""",
        [price, scheduled, measured, shared],
    )
    return " ".join(page.text_content("#full_screen_content").split())


def test_the_card_says_what_the_plan_costs_per_kwh(page):
    _open_overlay(page)
    assert "21.4 ct/kWh" in _price_line(page, 21.4, False)


def test_an_unmeasured_price_is_not_called_a_cost(page):
    """
    The tariff of the occupied hours cannot see where the energy came from, so it reads
    *dearer* on a sunny day than a dark one. Calling it "costs" would point the user at
    the wrong number on exactly the day they look.
    """
    _open_overlay(page)
    shown = _price_line(page, 34.9, True, measured=False)
    assert "Runs in hours averaging 34.9 ct/kWh on the tariff" in shown
    assert "Costs" not in shown


def test_a_measured_price_is_stated_as_the_extra_spending_it_is(page):
    _open_overlay(page)
    shown = _price_line(page, 18.4, True, measured=True)
    assert "Costs 18.4 ct/kWh of extra household spending" in shown


def test_a_shared_measurement_says_it_is_shared(page):
    """With several loads the split is an allocation, not a measurement of each."""
    _open_overlay(page)
    shown = _price_line(page, 18.7, True, measured=True, shared=True)
    assert "shared with the other scheduled loads by energy" in shown
    assert "shared" not in _price_line(page, 18.4, True, measured=True)


def test_no_price_means_no_claim_at_all(page):
    """Number(null) is 0, which would have this report a plan costing nothing."""
    _open_overlay(page)
    assert _price_line(page, None, False) == ""
    assert _price_line(page, None, True) == ""


def test_a_slot_the_optimizer_skipped_colours_as_rationing(page):
    """
    "Costs more than it is worth" is a price decision like any other limit the user
    set, not an hour the load is forbidden - so it shares the amber band.
    """
    _open_overlay(page)
    _render_strip(page, [0, 0], ["costs more than it is worth", "above price cap"])
    assert len(set(_bar_colours(page))) == 1


def test_the_skipped_reason_suggests_raising_the_limit(page):
    _open_overlay(page)
    page.evaluate(
        """() => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 40000, planned_wh: 4000,
                plan: [], plan_reasons: [], model: {}, release: null, detail: {},
                plan_summary: {slots: 192, planned: 10,
                               limited_by: 'costs more than it is worth',
                               limited_slots: 100, counts: {}}};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 900, 0);
        }"""
    )
    shown = " ".join(page.text_content("#full_screen_content").split())
    assert "raise the price limit" in shown


def _sun_note(page, model, counter):
    page.evaluate(
        """([model, counter]) => {
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadSunNote(model, counter);
        }""",
        [model, counter],
    )
    return " ".join(page.text_content("#full_screen_content").split())


def test_a_measured_sun_is_reported_as_measured(page):
    _open_overlay(page)
    shown = _sun_note(page, {"solar_gain": 0.4, "solar_identified": True}, False)
    assert "has been measured" in shown


def test_an_unseparated_sun_says_what_it_needs(page):
    """Both bright and dark days, not more days."""
    _open_overlay(page)
    shown = _sun_note(page, {"solar_gain": 0.0, "solar_identified": False}, True)
    assert "both bright and dark days" in shown
    assert "PV Auto-Scaling" not in shown, "no point suggesting what is already set"


def test_a_site_without_a_meter_is_pointed_at_one(page):
    """
    A hint, not a warning: the forecast works. A meter differenced across a window
    measures exactly that window, which is simply sharper.
    """
    _open_overlay(page)
    shown = _sun_note(page, {"solar_gain": 0.0, "solar_identified": False}, False)
    assert "PV Auto-Scaling" in shown
    assert "generation counter" in shown


def test_a_store_with_no_solar_term_says_nothing_about_the_sun(page):
    _open_overlay(page)
    assert _sun_note(page, {}, False) == ""


def _draw_note(page, model):
    page.evaluate(
        """(model) => {
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadDrawNote(model);
        }""",
        model,
    )
    return " ".join(page.text_content("#full_screen_content").split())


def test_a_tank_reports_the_hot_water_it_learned(page):
    _open_overlay(page)
    shown = _draw_note(page, {"draws": {"hours_known": 24, "kwh_per_day": 2.64}})
    assert "about 2.6 kWh of heat a day" in shown
    assert "so far" not in shown


def test_a_tank_still_learning_says_how_far_it_got(page):
    _open_overlay(page)
    shown = _draw_note(page, {"draws": {"hours_known": 9, "kwh_per_day": 1.1}})
    assert "learned for 9 of 24 hours so far" in shown


def test_a_new_tank_says_it_is_learning_rather_than_reporting_no_use(page):
    """An unwatched hour plans nothing, which must not read as "nobody uses water"."""
    _open_overlay(page)
    shown = _draw_note(page, {"draws": {"hours_known": 0, "kwh_per_day": 0.0}})
    assert "not learned yet" in shown
    assert "two days" in shown


def test_a_store_without_a_tap_says_nothing_about_hot_water(page):
    _open_overlay(page)
    assert _draw_note(page, {"draws": None}) == ""
    assert _draw_note(page, {}) == ""


def test_the_energy_figure_names_the_hot_water_apart_from_the_losses(page):
    """It is not lost through the insulation, and it is the part an owner recognises."""
    _open_overlay(page)
    page.evaluate(
        """() => {
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadEnergy(
                    {energy_needed_wh: 6000, planned_wh: 6000},
                    {mean_cop: 1.0, heat_up_wh_thermal: 300,
                     standing_losses_wh_thermal: 700, draws_wh_thermal: 5000,
                     horizon_hours: 42, temperature_c: 49, target_temperature_c: 50});
        }"""
    )
    shown = " ".join(page.text_content("#full_screen_content").split())
    assert "0.7 kWh to hold it" in shown
    assert "5.0 kWh for the hot water you usually use" in shown


def test_a_store_indoors_says_nothing_about_the_sun(page):
    """
    No sunshine reaches a tank in the house, so it never learns the sun. "Not yet
    separated" and a hint at a PV counter would promise something that never comes.
    """
    _open_overlay(page)
    model = {"solar_gain": 0.0, "solar_identified": False, "learn_solar": False}
    assert _sun_note(page, model, False) == ""


# ----------------------------------------------------------------------
# Calibration: a state, not a percentage
# ----------------------------------------------------------------------

def _calibration_text(page, model):
    return page.evaluate(
        """([model]) => controlsManager._managedLoadCalibration(
               {id: 'pool'}, model, false)""",
        [model],
    )


def test_nothing_observed_yet_says_so_with_a_count(page):
    """Here waiting really is the answer, and a count says how long."""
    _open_overlay(page)
    html = _calibration_text(page, {"confidence": 0.0, "loss_samples": 0,
                                    "cop_samples": 4, "fit_quality": 1.0})
    assert "learning (4 of 30 observations)" in html
    assert "configuration form" in html


def test_once_measured_it_stops_counting_toward_anything(page):
    """
    No percentage past the sampling phase. The old figure was
    coverage x variety x fit_quality, and fit quality can never reach 1 - rain, wind,
    swimmers, a straight-line COP - so the bar could not fill and a reader waited for
    a 100% that was never coming.
    """
    _open_overlay(page)
    html = _calibration_text(page, {"confidence": 0.33, "loss_samples": 17,
                                    "cop_samples": 31, "fit_quality": 0.33})
    assert "measured" in html
    assert "17 cooling" in html and "31 heating" in html
    assert "%" not in html, html


def test_a_poor_fit_no_longer_tells_the_reader_to_wait(page):
    """
    The case that prompted this: every observation gathered, blocked only on never
    having been seen uncovered, and the card said "still learning" - the one thing
    that could not help.
    """
    _open_overlay(page)
    html = _calibration_text(page, {"confidence": 0.33, "loss_samples": 17,
                                    "cop_samples": 31, "fit_quality": 0.33,
                                    "cover_identified": False})
    assert "learning" not in html.lower()
    assert "Only part of this store" in html


def test_a_good_fit_carries_no_warning(page):
    _open_overlay(page)
    html = _calibration_text(page, {"confidence": 0.8, "loss_samples": 40,
                                    "cop_samples": 20, "fit_quality": 0.9})
    assert "Only part of this store" not in html
    assert "measured" in html


def test_a_house_that_learned_itself_does_not_read_as_configured(page):
    """Its windows explain nothing, and the values in use do not come from them."""
    _open_overlay(page)
    html = _calibration_text(page, {"confidence": 0.1, "loss_samples": 40,
                                    "cop_samples": 20, "fit_quality": 0.1,
                                    "loss_identified": False,
                                    "cop_source": "heat_meter",
                                    "house": {"capacity_wh_per_k": 21000}})
    assert "forecast the last days" in html and "heat meter" in html
    assert "still the" not in html and "Only part of this store" not in html


# ── What the overlay says these loads are (issue #362) ───────────────────────────

def _headline(page, loads, total_wh):
    return page.evaluate(
        """([loads, total]) => controlsManager._managedLoadsHeadline(loads, total)""",
        [loads, total_wh],
    )


def test_a_forecast_load_is_described_as_forecast(page):
    """
    The flag it used to read said only that the optimizer *can* place loads, so on an
    install running the built-in solver a pushed profile was announced as "scheduled by
    the optimizer" - and the one true line about it, that it is in the load forecast,
    was the one suppressed.
    """
    _open_overlay(page)
    text = _headline(page, [{"id": "heating", "scheduled_by_optimizer": False}], 1410)

    assert "1.4 kWh" in text
    assert "added to the load forecast" in text
    assert "scheduled by the optimizer" not in text


def test_a_placed_load_is_still_described_as_placed(page):
    _open_overlay(page)
    text = _headline(page, [{"id": "pool", "scheduled_by_optimizer": True}], 0)

    assert "scheduled by the optimizer" in text
    assert "added to the load forecast" not in text


def test_a_mixed_install_gets_told_about_both(page):
    """One pool the solver times and one profile it does not - both are true at once."""
    _open_overlay(page)
    text = _headline(page, [
        {"id": "pool", "scheduled_by_optimizer": True},
        {"id": "heating", "scheduled_by_optimizer": False},
    ], 1410)

    assert "1 scheduled by the optimizer" in text
    assert "1.4 kWh" in text
    assert "added to the load forecast" in text


def test_a_forecast_load_reports_a_forecast_not_a_demand(page):
    """
    "Energy needed 0.0 kWh" over a strip full of bars is what sent issue #362. Nothing
    worked out what this load ought to use; something told us what it will.
    """
    _open_overlay(page)
    page.evaluate(
        """() => {
            const load = {id: 'heating', type: 'external_profile', enabled: true,
                reason: 'pushed by an external system', energy_needed_wh: 0,
                planned_wh: 1410, plan: [], plan_reasons: [], model: {},
                release: null, detail: {}, scheduled_by_optimizer: false};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 900, 0, false);
        }"""
    )
    shown = page.text_content("#full_screen_content")

    assert "Energy forecast" in shown
    assert "1.4 kWh" in shown
    assert "Energy needed" not in shown


def test_a_load_with_a_real_demand_still_says_needed(page):
    _open_overlay(page)
    page.evaluate(
        """() => {
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 5000, planned_wh: 5000,
                plan: [], plan_reasons: [], model: {}, release: null, detail: {},
                plan_summary: {slots: 192, planned: 40, limited_by: null,
                               limited_slots: 0, counts: {}}};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 900, 0, true);
        }"""
    )
    shown = page.text_content("#full_screen_content")

    assert "Energy needed" in shown
    assert "Energy forecast" not in shown


def test_a_plan_from_before_midnight_is_drawn_on_its_own_day(page):
    """
    Planned on the 5th, looked at on the 6th at 00:xx before the next cycle.

    The plan's slot 24 is today's 00:00. Counted from today's midnight instead, the
    "now" marker sat on the 5th's 00:00 and every bar was a day late.
    """
    _open_overlay(page)
    now_bar = page.evaluate(
        """() => {
            data_controls = Object.assign({}, data_controls || {}, {
                anchor: '2026-09-06T00:00:00+02:00', current_slot: 0});
            const plan = new Array(48).fill(0);
            plan[24] = 500;
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 500, planned_wh: 500,
                plan: plan, plan_anchor: '2026-09-05T00:00:00+02:00',
                plan_reasons: [], model: {}, release: null, detail: {}};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 3600, 0);
            const bars = [...document.querySelectorAll(
                '#full_screen_content div[data-slot-bar]')];
            return bars.findIndex(e => e.getAttribute('title').includes('happening now'));
        }"""
    )
    assert now_bar == 24


def test_a_plan_without_an_anchor_still_counts_from_today(page):
    """An older server sends no plan_anchor; nothing changes for it."""
    _open_overlay(page)
    now_bar = page.evaluate(
        """() => {
            data_controls = Object.assign({}, data_controls || {}, {
                anchor: '2026-09-06T00:00:00+02:00', current_slot: 3});
            const plan = new Array(48).fill(0);
            plan[3] = 500;
            const load = {id: 'pool', type: 'pool_heatpump', enabled: true,
                reason: 'below target', energy_needed_wh: 500, planned_wh: 500,
                plan: plan, plan_reasons: [], model: {}, release: null, detail: {}};
            document.getElementById('full_screen_content').innerHTML =
                controlsManager._managedLoadCard(load, 3600, 3);
            const bars = [...document.querySelectorAll(
                '#full_screen_content div[data-slot-bar]')];
            return bars.findIndex(e => e.getAttribute('title').includes('happening now'));
        }"""
    )
    assert now_bar == 3


def test_the_fold_shows_an_arrow_that_turns_when_opened(page):
    """
    The summary line hides the browser's own marker, so without a chevron of its own
    it reads as plain text and nobody finds what is behind it (#452).
    """
    _open_overlay(page)
    rotation = """() => getComputedStyle(
        document.querySelector('#full_screen_content details.ml-workings > summary'),
        '::before').transform"""
    shut = page.evaluate(rotation)
    assert shut not in ("none", ""), shut

    page.click("#full_screen_content summary:has-text('How this was worked out')")
    page.wait_for_timeout(300)
    assert page.evaluate(rotation) != shut
