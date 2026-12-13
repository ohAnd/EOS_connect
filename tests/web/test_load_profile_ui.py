"""The Load Profile overlay, its link in the override menu, and its band in the chart."""

import json

import pytest

import tests.web.wizard_driver as wz  # noqa: F401  (keeps the shared skip behaviour)
from tests.web.test_optimization_chart_ui import _fixtures

OFFICE = [0] * 4 + [300] * 5 + [0] * 3
GUESTS = [0] * 9 + [500] * 3
STATE = {
    "profiles": [
        {"name": "Office", "blocks": OFFICE},
        {"name": "Guests", "blocks": GUESTS},
    ],
    "today": None,
    "tomorrow": "Guests",
    "days": {"2026-12-13": "Guests"},
    "max_profiles": 8,
    "max_days": 7,
    "max_watt": 10000,
    "typical": {"today": [400] * 12, "tomorrow": [200] * 6 + [800] * 6},
}
SELECTED = "rgba(211, 211, 211, 0.2)"


def _open(page, state=None):
    page.evaluate(
        """(state) => {
            loadProfilesManager.state = state;
            loadProfilesManager.start = 'tomorrow';
            loadProfilesManager.days = 1;
            loadProfilesManager.open();
        }""",
        state or STATE,
    )
    page.wait_for_selector("#load_profile_pick_standard")


def _background(page, selector):
    return page.evaluate(
        "(s) => getComputedStyle(document.querySelector(s)).backgroundColor", selector
    )


def _capture(page, url):
    """Answer POSTs to *url* with the state they would produce; returns the bodies."""
    posted = []

    def answer(route):
        body = json.loads(route.request.post_data)
        posted.append(body)
        state = dict(STATE)
        if "profiles" in body:
            state["profiles"] = body["profiles"]
        route.fulfill(json={"status": "success", **state})

    page.route(f"**/{url}", answer)
    return posted


# --- the override menu -------------------------------------------------------------------


def test_the_override_menu_names_the_profiles_and_links_to_the_overlay(page):
    page.evaluate(
        """(load_profiles) => {
            data_controls = {current_states: {inverter_mode_num: 2}, load_profiles};
            controlsManager.showOverrideMenuFullScreen(11, false);
        }""",
        STATE,
    )
    page.wait_for_selector("#override_load_profile_open")
    state = page.text_content("#override_load_profile_state")
    assert state == "Today: Standard · Tomorrow: Guests"
    page.click("#override_load_profile_open")
    page.wait_for_selector("#load_profile_pick_standard")


# --- choosing ----------------------------------------------------------------------------


def test_the_chooser_offers_standard_and_every_profile(page):
    _open(page)
    assert page.text_content("#load_profile_pick_standard").split() == [
        "Standard",
        "learned",
        "forecast",
        "only",
    ]
    assert " ".join(page.text_content("#load_profile_pick_0").split()) == (
        "Office 08–18 · +3.0 kWh"
    )
    assert " ".join(page.text_content("#load_profile_pick_1").split()) == (
        "Guests 18–24 · +3.0 kWh"
    )


def test_the_profile_of_the_chosen_day_is_marked(page):
    _open(page)
    assert _background(page, "#load_profile_pick_1") == SELECTED
    assert _background(page, "#load_profile_pick_standard") != SELECTED
    page.click("#load_profile_start_today")
    assert _background(page, "#load_profile_pick_standard") == SELECTED
    assert _background(page, "#load_profile_pick_1") != SELECTED
    assert page.text_content("#load_profile_active").strip() == "Today: Standard"


def test_a_click_switches_the_profile_on_for_the_chosen_days(page):
    posted = _capture(page, "controls/load_profile")
    _open(page)
    page.click("#load_profile_start_today")
    page.select_option("#load_profile_days", "3")
    with page.expect_response("**/controls/load_profile"):
        page.click("#load_profile_pick_0")
    assert posted == [{"profile": "Office", "start": "today", "days": 3}]


def test_standard_switches_the_day_back(page):
    posted = _capture(page, "controls/load_profile")
    _open(page)
    with page.expect_response("**/controls/load_profile"):
        page.click("#load_profile_pick_standard")
    assert posted == [{"profile": "Standard", "start": "tomorrow", "days": 1}]


# --- editing -----------------------------------------------------------------------------


def _edit(page, index=0):
    _open(page)
    page.click("#load_profile_edit")
    if index:
        page.click(f"#load_profile_tab_{index}")
    page.wait_for_selector("#load_profile_block_11")


def _slide(page, block, watt):
    page.evaluate(
        """([block, watt]) => {
            const slider = document.getElementById('load_profile_block_' + block);
            slider.value = watt;
            slider.dispatchEvent(new Event('input'));
        }""",
        [block, watt],
    )


def _rect(page, selector):
    return page.evaluate(
        """(s) => {
            const r = document.querySelector(s).getBoundingClientRect();
            return {left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                    width: r.width, height: r.height};
        }""",
        selector,
    )


def test_the_editor_shows_twelve_sliders_over_the_forecast(page):
    _edit(page)
    values = [page.input_value(f"#load_profile_block_{block}") for block in range(12)]
    assert values == [str(watt) for watt in OFFICE]
    night, evening = (_rect(page, f"#load_profile_typical_{block}") for block in (0, 11))
    # Tomorrow's forecast, 200 W at night and 800 W in the evening.
    assert evening["height"] == pytest.approx(4 * night["height"], abs=0.5)
    # The slider starts where the forecast bar ends.
    for block, typical in ((0, night), (11, evening)):
        slider = _rect(page, f"#load_profile_block_{block}")
        assert slider["bottom"] == pytest.approx(typical["top"], abs=0.5)
        assert slider["height"] > slider["width"]
    assert page.text_content("#load_profile_sum") == "+3.0 kWh per day"


def test_a_slider_changes_value_bar_and_sum(page):
    _edit(page)
    _slide(page, 10, 1000)
    assert page.text_content("#load_profile_value_10") == "+1000"
    assert page.text_content("#load_profile_sum") == "+5.0 kWh per day"
    assert page.evaluate(
        "document.getElementById('load_profile_bar_10').offsetHeight"
    ) > page.evaluate("document.getElementById('load_profile_bar_4').offsetHeight")


def test_save_posts_every_profile_with_the_edit(page):
    posted = _capture(page, "controls/load_profiles")
    _edit(page, 1)
    _slide(page, 8, 250)
    page.fill("#load_profile_name", "Party")
    with page.expect_response("**/controls/load_profiles"):
        page.click("#load_profile_save")
    assert posted == [
        {
            "profiles": [
                {"name": "Office", "blocks": OFFICE},
                {"name": "Party", "blocks": [0] * 8 + [250] + [500] * 3},
            ]
        }
    ]
    page.wait_for_function(
        "document.getElementById('load_profile_tab_1')?.textContent.trim() === 'Party'"
    )


@pytest.mark.parametrize("name", ["", "office", "Standard"])
def test_a_missing_or_taken_name_is_not_saved(page, name):
    posted = _capture(page, "controls/load_profiles")
    _edit(page, 1)
    page.fill("#load_profile_name", name)
    page.click("#load_profile_save")
    assert page.text_content("#load_profile_error") != ""
    assert posted == []


def test_a_new_profile_is_added_at_the_end(page):
    posted = _capture(page, "controls/load_profiles")
    _edit(page)
    page.click("#load_profile_new")
    assert page.is_hidden("#load_profile_delete")
    page.fill("#load_profile_name", "Sauna")
    _slide(page, 9, 3000)
    with page.expect_response("**/controls/load_profiles"):
        page.click("#load_profile_save")
    assert posted[0]["profiles"][2] == {
        "name": "Sauna",
        "blocks": [0] * 9 + [3000] + [0] * 2,
    }


def test_no_new_profile_beyond_the_limit(page):
    state = dict(STATE, max_profiles=2)
    _open(page, state)
    page.click("#load_profile_edit")
    page.wait_for_selector("#load_profile_block_0")
    assert page.query_selector("#load_profile_new") is None


def test_delete_posts_the_others(page):
    posted = _capture(page, "controls/load_profiles")
    _edit(page)
    with page.expect_response("**/controls/load_profiles"):
        page.click("#load_profile_delete")
    assert posted == [{"profiles": [{"name": "Guests", "blocks": GUESTS}]}]


def test_back_returns_to_the_chooser(page):
    _edit(page)
    page.click("#load_profile_back")
    page.wait_for_selector("#load_profile_pick_standard")


# --- the band in the chart ---------------------------------------------------------------


# Chart.js comes from a CDN the test browser does not reach. This stands in for the
# part of it the band relies on: per-dataset visibility, the legend's default click
# (toggle and update) and its label filter.
CHART_STUB = """
    window.Chart = class {
        constructor(ctx, config) {
            this.data = config.data;
            this.options = config.options;
            this.hiddenSets = new Set();
            this.legend = {chart: this, legendItems: []};
            this.update();
        }
        isDatasetVisible(index) { return !this.hiddenSets.has(index); }
        setDatasetVisibility(index, visible) {
            visible ? this.hiddenSets.delete(index) : this.hiddenSets.add(index);
        }
        update() {
            const filter = this.options.plugins.legend.labels.filter;
            this.legend.legendItems = this.data.datasets
                .map((set, datasetIndex) => ({text: set.label, datasetIndex}))
                .filter(item => filter(item));
        }
    };
    Chart.defaults = {plugins: {legend: {onClick(event, item, legend) {
        const index = item.datasetIndex;
        legend.chart.setDatasetVisibility(index, !legend.chart.isDatasetVisible(index));
        legend.chart.update();
    }}}};
"""


def _chart(page, today=None, tomorrow="Guests", stored=None):
    """A chart on the dashboard canvas, with the given profiles switched on."""
    request, response, controls = _fixtures(profile=[40.0] * 192)
    controls["load_profiles"] = dict(STATE, today=today, tomorrow=tomorrow)
    page.evaluate(CHART_STUB)
    page.evaluate(
        """([request, response, controls, stored]) => {
            if (stored === null) {
                localStorage.removeItem(LOAD_PROFILE_BAND_HIDDEN);
            } else {
                localStorage.setItem(LOAD_PROFILE_BAND_HIDDEN, stored);
            }
            window.bandTest = {manager: new ChartManager(), request, response, controls};
            bandTest.manager.createChart(request, response, controls, null);
        }""",
        [request, response, controls, stored],
    )


def _switch(page, today, tomorrow):
    page.evaluate(
        """([today, tomorrow]) => {
            const {manager, request, response, controls} = bandTest;
            controls.load_profiles = {...controls.load_profiles, today, tomorrow};
            manager.updateChart(request, response, controls, null);
        }""",
        [today, tomorrow],
    )


def _band_visible(page):
    return page.evaluate("bandTest.manager.chartInstance.isDatasetVisible(14)")


def _hide_band_by_legend(page):
    page.evaluate(
        """() => {
            const chart = bandTest.manager.chartInstance;
            const item = chart.legend.legendItems.find(i => i.datasetIndex === 14);
            chart.options.plugins.legend.onClick(null, item, chart.legend);
        }"""
    )


def _legend_names(page):
    return page.evaluate(
        "bandTest.manager.chartInstance.legend.legendItems.map(i => i.text)"
    )


def test_an_active_profile_shows_the_band(page):
    _chart(page)
    assert _band_visible(page)
    assert "Load Profile" in _legend_names(page)


def test_without_a_profile_the_legend_leaves_the_band_out(page):
    _chart(page, today=None, tomorrow=None)
    assert "Load Profile" not in _legend_names(page)


def test_a_band_the_user_hid_stays_hidden(page):
    _chart(page)
    _hide_band_by_legend(page)
    assert not _band_visible(page)
    _switch(page, None, "Guests")
    assert not _band_visible(page)
    # Midnight: tomorrow's profile becomes today's. Not a switch.
    _switch(page, "Guests", None)
    assert not _band_visible(page)


def test_a_band_the_user_hid_stays_hidden_after_a_reload(page):
    _chart(page)
    _hide_band_by_legend(page)
    _chart(page, stored=page.evaluate("localStorage.getItem(LOAD_PROFILE_BAND_HIDDEN)"))
    assert not _band_visible(page)


@pytest.mark.parametrize(
    "switches",
    [
        [(None, "Office")],  # another profile
        [(None, None), (None, "Guests")],  # off, then the same one again
    ],
)
def test_the_next_switch_to_a_profile_shows_the_band_again(page, switches):
    _chart(page)
    _hide_band_by_legend(page)
    for today, tomorrow in switches:
        _switch(page, today, tomorrow)
    assert _band_visible(page)


def test_switching_the_same_profile_on_in_the_overlay_shows_the_band_again(page):
    _chart(page)
    _hide_band_by_legend(page)
    page.evaluate("chartManager = bandTest.manager")
    _capture(page, "controls/load_profile")
    _open(page)
    with page.expect_response("**/controls/load_profile"):
        page.click("#load_profile_pick_1")
    _switch(page, None, "Guests")
    assert _band_visible(page)


# --- on a phone --------------------------------------------------------------------------


@pytest.fixture
def phone(page):
    page.set_viewport_size({"width": 440, "height": 956})
    yield page


def test_on_a_phone_the_blocks_are_rows(phone):
    _edit(phone)
    rows = [_rect(phone, f"#load_profile_track_{block}") for block in range(12)]
    assert all(a["bottom"] <= b["top"] + 0.5 for a, b in zip(rows, rows[1:]))
    assert len({round(row["left"]) for row in rows}) == 1
    # Rows a finger can hit, with the hours spelled out.
    assert all(
        _rect(phone, f"#load_profile_track_{b}")["height"] >= 30 for b in range(12)
    )
    assert phone.evaluate(
        "document.querySelectorAll('.lp-hour')[4].innerText"
    ).replace("\n", "") == "08–10"


def test_on_a_phone_the_slider_lies_on_top_of_the_forecast(phone):
    _edit(phone)
    for block in (0, 11):
        slider = _rect(phone, f"#load_profile_block_{block}")
        typical = _rect(phone, f"#load_profile_typical_{block}")
        assert slider["width"] > slider["height"]
        assert slider["left"] == pytest.approx(typical["right"], abs=0.5)
    night, evening = (_rect(phone, f"#load_profile_typical_{b}") for b in (0, 11))
    assert evening["width"] == pytest.approx(4 * night["width"], abs=0.5)


def test_on_a_phone_a_slider_widens_the_bar(phone):
    _edit(phone)
    before = _rect(phone, "#load_profile_bar_10")["width"]
    _slide(phone, 10, 1500)
    after = _rect(phone, "#load_profile_bar_10")
    assert after["width"] > before
    assert after["right"] == pytest.approx(
        _rect(phone, "#load_profile_block_10")["left"]
        + _rect(phone, "#load_profile_block_10")["width"] / 2,
        abs=0.5,
    )


def test_on_a_phone_the_profiles_are_one_swipeable_line(phone):
    state = dict(
        STATE,
        profiles=[{"name": f"Profile {i}", "blocks": OFFICE} for i in range(6)],
    )
    _open(phone, state)
    phone.click("#load_profile_edit")
    phone.wait_for_selector("#load_profile_block_0")
    tops = {round(_rect(phone, f"#load_profile_tab_{i}")["top"]) for i in range(6)}
    assert len(tops) == 1
    assert phone.evaluate(
        "(() => { const t = document.querySelector('.lp-tabs'); "
        "return t.scrollWidth > t.clientWidth; })()"
    )


def test_on_a_phone_save_stays_in_reach(phone):
    phone.set_viewport_size({"width": 440, "height": 700})
    _edit(phone)
    # The rows run past the bottom of the overlay ...
    assert phone.evaluate(
        "(() => { const c = document.getElementById('full_screen_content'); "
        "return c.scrollHeight > c.clientHeight; })()"
    )
    # ... and Save sits at its bottom edge all the same.
    save = _rect(phone, "#load_profile_save")
    content = _rect(phone, "#full_screen_content")
    assert save["bottom"] <= content["bottom"] + 0.5
    assert save["top"] >= content["top"]


def test_on_a_phone_the_profiles_to_choose_take_the_full_width(phone):
    _open(phone)
    widths = {round(_rect(phone, f"#load_profile_pick_{i}")["width"]) for i in (0, 1)}
    standard = round(_rect(phone, "#load_profile_pick_standard")["width"])
    assert widths == {standard}
    assert standard > 300
