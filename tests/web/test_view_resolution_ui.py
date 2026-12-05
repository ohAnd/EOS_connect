"""
The "15 min | 1 h" switches on the chart and the schedule (#374).

The chart can show one bar per clock hour, the schedule one row per quarter-hour; each
view keeps its own choice in the browser. The switches only appear at 15-minute slots,
and without a stored choice both views look as they always have.

The page runs in a browser pinned to UTC (conftest), so "HH:MM" is UTC here.
"""

import pytest

import tests.web.wizard_driver as wz  # noqa: F401  (keeps the shared skip behaviour)

from tests.web.test_optimization_chart_ui import _fixtures


def _visible(page, view):
    return page.evaluate(
        "(view) => !document.querySelector(`.view-resolution[data-view='${view}']`).hidden",
        view,
    )


def _active(page, view):
    return page.evaluate(
        """(view) => document.querySelector(
            `.view-resolution[data-view='${view}'] button.active`).dataset.resolution""",
        view,
    )


# --- the switches -----------------------------------------------------------------------

def test_without_a_choice_both_views_look_as_before(page):
    assert page.evaluate("ViewResolution.get('chart')") == "slot"
    assert page.evaluate("ViewResolution.get('schedule')") == "hour"


def test_the_switches_appear_only_at_quarter_hour_slots(page):
    page.evaluate("ViewResolution.sync(900)")
    assert _visible(page, "chart") and _visible(page, "schedule")
    page.evaluate("ViewResolution.sync(3600)")
    assert not _visible(page, "chart") and not _visible(page, "schedule")


def test_a_click_is_remembered_per_view_across_a_reload(page):
    page.evaluate("ViewResolution.sync(900)")
    page.click(".view-resolution[data-view='schedule'] button[data-resolution='slot']")
    page.evaluate("ViewResolution.sync(900)")
    assert _active(page, "schedule") == "slot"
    assert _active(page, "chart") == "slot"         # untouched: its own default
    page.reload(wait_until="domcontentloaded")
    assert page.evaluate("ViewResolution.get('schedule')") == "slot"
    assert page.evaluate("ViewResolution.get('chart')") == "slot"


def test_blocked_storage_falls_back_to_the_defaults(page):
    page.evaluate(
        """() => {
            Storage.prototype.getItem = () => { throw new Error('blocked'); };
            Storage.prototype.setItem = () => { throw new Error('blocked'); };
        }"""
    )
    page.evaluate("ViewResolution.set('chart', 'hour')")
    assert page.evaluate("ViewResolution.get('chart')") == "slot"
    assert page.evaluate("ViewResolution.get('schedule')") == "hour"


# --- the chart by the hour --------------------------------------------------------------

def _folded(page, request, response, controls, price_info=None):
    return page.evaluate(
        """([request, response, controls, priceInfo]) => {
            const slots = ChartManager.buildSlotSeries(request, response, controls, priceInfo);
            const hours = ChartManager.foldSeriesToHours(slots);
            const iso = s => ({...s, starts: s.starts.map(d => d.toISOString())});
            return {slots: iso(slots), hours: iso(hours)};
        }""",
        [request, response, controls, price_info],
    )


def _mid_hour_fixtures():
    """06:30, slot 26: the first hour holds only 06:30 and 06:45."""
    request, response, controls = _fixtures()
    response["timestamp"] = "2026-09-13T06:30:00+00:00"
    response["current_slot"] = 26
    response["anchor"] = "2026-09-13T00:00:00+00:00"
    for name, values in response["result"].items():
        response["result"][name] = values[26:]
    return request, response, controls


def test_an_hour_holds_the_energy_of_its_quarters(page):
    request, response, controls = _mid_hour_fixtures()
    request["ems"]["pv_prognose_wh"] = [float(i) for i in range(192)]
    result = _folded(page, request, response, controls)
    slots, hours = result["slots"], result["hours"]
    assert hours["starts"][:3] == [
        "2026-09-13T06:30:00.000Z", "2026-09-13T07:00:00.000Z", "2026-09-13T08:00:00.000Z"
    ]
    assert hours["pv"][0] == 26 + 27            # the two quarters left of 06:00
    assert hours["pv"][1] == 28 + 29 + 30 + 31  # 07:00-07:59
    for name in ("load", "pv", "grid", "acCharge"):
        assert sum(hours[name]) == pytest.approx(sum(slots[name])), name


def test_soc_and_price_are_averaged_and_flags_set_by_any_quarter(page):
    request, response, controls = _mid_hour_fixtures()
    response["result"]["akku_soc_pro_stunde"][2:6] = [40.0, 50.0, 60.0, 70.0]
    response["discharge_allowed"][30] = 1       # 07:30
    hours = _folded(page, request, response, controls)["hours"]
    assert hours["soc"][1] == 55.0
    assert hours["dischargeAllowed"][:3] == [0, 1, 0]


def test_the_forecast_starts_in_the_hour_it_starts_in(page):
    request, response, controls = _mid_hour_fixtures()
    hours = _folded(
        page, request, response, controls,
        {"forecast_start_index": 41, "forecast_type": "akkudoktor"},   # 10:15
    )["hours"]
    assert hours["forecastIndex"] == 4          # 06:30, 07, 08, 09, then 10:00


def test_the_hourly_chart_names_whole_hours(page):
    """Driven through updateChart with the stored choice, as the dashboard does."""
    request, response, controls = _mid_hour_fixtures()
    result = page.evaluate(
        """([request, response, controls]) => {
            ViewResolution.set('chart', 'hour');
            const manager = new ChartManager();
            manager.chartInstance = {
                data: {labels: [], datasets: Array.from({length: 14}, () => ({data: []}))},
                options: {plugins: {legend: {}}, scales: Object.fromEntries(
                    ['x', 'y', 'y1', 'y2', 'y3'].map(n => [n, {title: {}, ticks: {}}]))},
                update: () => {},
            };
            manager.updateChart(request, response, controls, null);
            return {labels: manager.chartInstance.data.labels, titles: manager.tooltipTitles,
                    load: manager.chartInstance.data.datasets[0].data};
        }""",
        [request, response, controls],
    )
    assert result["labels"][:3] == ["06:30", "07:00", "08:00"]
    assert result["titles"][:2] == ["06:30–06:59", "07:00–07:59"]
    assert len(result["load"]) == len(result["labels"]) == 42   # 06:30 to midnight +1 day


def test_an_hourly_install_is_never_folded(page):
    request, response, controls = _fixtures(slots=48, base=3600)
    result = _folded(page, request, response, controls)
    assert result["hours"]["pv"] == result["slots"]["pv"]
    assert "hourly" not in result["hours"]


# --- the schedule by the quarter-hour ---------------------------------------------------

def _schedule_payload(current_slot=70, base=900):
    slots = 192 if base == 900 else 48
    remaining = slots - current_slot
    ac_charge = [0.0] * slots
    if base == 900:
        ac_charge[96 + 18] = 0.44               # tomorrow 04:30
    return {
        "request": {"pv_akku": {"max_charge_power_w": 1000}},
        "response": {
            "timestamp": "2026-11-08T17:39:00+00:00",
            "current_slot": current_slot,
            "anchor": "2026-11-08T00:00:00+00:00",
            "ac_charge": ac_charge,
            "dc_charge": [0] * slots,
            "discharge_allowed": [1] * slots,
            "result": {
                "Electricity_price": [0.0004] * remaining,
                "akku_soc_pro_stunde": [50.0] * remaining,
                "Kosten_Euro_pro_Stunde": [0.01] * remaining,
                "Einnahmen_Euro_pro_Stunde": [0.0] * remaining,
            },
        },
        "controls": {
            "used_time_frame_base": base,
            "used_optimization_source": "eos",
            "current_states": {"inverter_mode_num": 2, "override_active": False},
        },
    }


def _quarter_rows(page, payload):
    return page.evaluate(
        """(p) => ScheduleManager.buildRows(p.request, p.response, p.controls, null, 'slot')
            .map(row => ({...row, at: row.at.toISOString()}))""",
        payload,
    )


def test_the_quarter_hour_table_covers_the_next_24_hours(page):
    rows = _quarter_rows(page, _schedule_payload())
    assert len(rows) == 96
    assert [row["label"] for row in rows[:4]] == ["17:30", "17:45", "18:00", "18:15"]
    assert [row["startsHour"] for row in rows[:4]] == [False, False, True, False]
    assert rows[0]["expense"] == pytest.approx(0.01)


def test_a_charge_sits_in_its_own_quarter(page):
    rows = _quarter_rows(page, _schedule_payload())
    charged = [row["label"] for row in rows if row["acChargeWh"]]
    assert charged == ["04:30"]
    assert next(r for r in rows if r["label"] == "04:30")["mode"] == 0


def _render(page, payload, stored=None):
    return page.evaluate(
        """([p, stored]) => {
            if (stored) ViewResolution.set('schedule', stored);
            new ScheduleManager().showSchedule(p.request, p.response, p.controls);
            const rows = [];
            document.querySelectorAll('#discharge_scheduler .table-body .table-row')
                .forEach(row => {
                    const cells = row.querySelectorAll('.table-cell');
                    if (cells.length > 1) {
                        rows.push([cells[0].textContent, cells[1].textContent.trim()]);
                    }
                });
            return rows;
        }""",
        [payload, stored],
    )


def test_the_stored_choice_draws_quarter_hour_rows(page):
    rows = _render(page, _schedule_payload(), stored="slot")
    assert len(rows) == 96
    assert ["04:30", "0.4 kWh"] in rows


def test_an_hourly_install_ignores_a_stored_quarter_hour_choice(page):
    rows = _render(page, _schedule_payload(current_slot=17, base=3600), stored="slot")
    assert len(rows) == 24
    assert rows[0][0] == "17:00"


def test_on_a_phone_the_switch_is_one_badge_that_a_tap_flips(page):
    """Portrait phones keep the header to one line: only the current choice shows."""
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("ViewResolution.sync(900)")
    visible = page.evaluate(
        """() => [...document.querySelectorAll(".view-resolution[data-view='chart'] button")]
            .filter(b => getComputedStyle(b).display !== 'none').map(b => b.innerText)"""
    )
    assert visible == ["15m"]
    assert page.evaluate(
        "getComputedStyle(document.getElementById('timestamp_last_run')).display"
    ) == "none"
    page.click(".view-resolution[data-view='chart'] button.active")
    assert page.evaluate("ViewResolution.get('chart')") == "hour"


def test_on_a_desktop_a_click_on_the_active_half_changes_nothing(page):
    page.evaluate("ViewResolution.sync(900)")
    page.click(".view-resolution[data-view='chart'] button[data-resolution='slot']")
    assert page.evaluate("ViewResolution.get('chart')") == "slot"
