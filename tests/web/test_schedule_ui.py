"""
The schedule table folds quarter-hours into clock hours (#374).

Two layouts reach it. The control arrays - ``ac_charge``, ``discharge_allowed``,
``dc_charge`` - start at local midnight; the ``result`` arrays start at the current
slot. Folding a midnight array the way a result array is folded shifts every row by the
quarters already gone in the current hour: at 17:39 the "05:00" row summed 04:30-05:30
and showed a charge the chart had ending at 05:00.
"""

import pytest

import tests.web.wizard_driver as wz  # noqa: F401  (keeps the shared skip behaviour)


# The folding itself is covered in test_slots_ui.py; these check that the table uses it.


# --- wired into the table ---------------------------------------------------------------

def _render(page, ac_charge):
    current_slot = 70                   # 17:30, read by a browser pinned to UTC
    remaining = 192 - current_slot
    payload = {
        "request": {"pv_akku": {"max_charge_power_w": 1000}},
        "response": {
            "timestamp": "2026-11-08T17:39:00+00:00",
            "current_slot": current_slot,
            "ac_charge": ac_charge,
            "dc_charge": [0] * 192,
            "discharge_allowed": [1] * 192,
            "result": {
                "Electricity_price": [0.0004] * remaining,
                "akku_soc_pro_stunde": [50.0] * remaining,
                "Kosten_Euro_pro_Stunde": [0.0] * remaining,
                "Einnahmen_Euro_pro_Stunde": [0.0] * remaining,
            },
        },
        "controls": {
            "used_time_frame_base": 900,
            "used_optimization_source": "evopt",
            "current_states": {"inverter_mode_num": 2, "override_active": False},
        },
    }
    return page.evaluate(
        """(p) => {
            new ScheduleManager().showSchedule(p.request, p.response, p.controls);
            const rows = {};
            document.querySelectorAll('#discharge_scheduler .table-body .table-row')
                .forEach(row => {
                    const cells = row.querySelectorAll('.table-cell');
                    if (cells.length > 1) {
                        rows[cells[0].textContent] = cells[1].textContent.trim();
                    }
                });
            return rows;
        }""",
        payload,
    )


def test_the_table_shows_the_charge_in_the_hour_the_chart_does(page):
    ac_charge = [0.0] * 192
    # Tomorrow's 04:30 and 04:45 - today's are behind a table that starts at 17:00.
    ac_charge[96 + 18] = 0.44
    ac_charge[96 + 19] = 0.44
    rows = _render(page, ac_charge)
    assert rows["04:00"] == "0.9 kWh"
    assert "kWh" not in rows["05:00"]
    assert "kWh" not in rows["03:00"]


# --- the rows, before they are drawn ----------------------------------------------------

def _rows(page, ac_charge, current_slot=70, base=900, source="eos"):
    slots = 192 if base == 900 else 48
    remaining = slots - current_slot
    payload = {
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
        "controls": {"used_time_frame_base": base, "used_optimization_source": source},
    }
    return page.evaluate(
        """(p) => ScheduleManager.buildRows(p.request, p.response, p.controls)
            .map(row => ({...row, at: row.at.toISOString()}))""",
        payload,
    )


def test_the_rows_are_the_next_24_clock_hours(page):
    rows = _rows(page, [0.0] * 192)
    assert len(rows) == 24
    assert [row["label"] for row in rows[:3]] == ["17:00", "18:00", "19:00"]


def test_the_first_row_only_counts_what_is_left_of_the_hour(page):
    rows = _rows(page, [0.0] * 192)
    assert rows[0]["expense"] == pytest.approx(0.02)   # 17:30 and 17:45
    assert rows[1]["expense"] == pytest.approx(0.04)


def test_a_charge_row_carries_its_energy_and_mode(page):
    ac_charge = [0.0] * 192
    ac_charge[96 + 18] = 0.44           # tomorrow 04:30
    rows = _rows(page, ac_charge)
    row = next(r for r in rows if r["label"] == "04:00")
    assert row["acChargeWh"] == pytest.approx(440.0)
    assert row["mode"] == 0
    assert all(r["mode"] == 2 for r in rows if r["label"] != "04:00")


def test_an_hourly_install_is_not_folded(page):
    rows = _rows(page, [0.0] * 48, current_slot=17, base=3600)
    assert len(rows) == 24
    assert rows[0]["label"] == "17:00"
    assert rows[0]["expense"] == pytest.approx(0.01)


@pytest.mark.parametrize("source", ["evopt", "local_evopt"])
def test_under_either_evopt_the_first_row_shows_the_time_of_the_run(page, source):
    """Both start their horizon now, as the chart already shows; the rest stay on the hour."""
    rows = _rows(page, [0.0] * 192, source=source)
    assert [row["label"] for row in rows[:2]] == ["17:39", "18:00"]


def test_under_eos_the_first_row_is_the_full_hour(page):
    assert _rows(page, [0.0] * 192)[0]["label"] == "17:00"


# --- discharging into the grid (#249) ----------------------------------------------------

def test_a_feed_in_row_shows_mode_7_and_its_energy(page):
    # discharge_to_grid follows ac_charge's convention: slot energy against an hour
    # at the battery limit, so four full quarter-hours at 1000 W are 1 kWh.
    payload_rows = page.evaluate(
        """() => {
            const slots = 192, current = 70, remaining = slots - current;
            const toGrid = new Array(slots).fill(0);
            for (let i = 96 + 8; i < 96 + 12; i++) toGrid[i] = 0.25;   // tomorrow 02:00
            const response = {
                timestamp: "2026-11-08T17:39:00+00:00", current_slot: current,
                anchor: "2026-11-08T00:00:00+00:00",
                ac_charge: new Array(slots).fill(0), dc_charge: new Array(slots).fill(0),
                discharge_allowed: new Array(slots).fill(1), discharge_to_grid: toGrid,
                result: {
                    Electricity_price: new Array(remaining).fill(0.0004),
                    akku_soc_pro_stunde: new Array(remaining).fill(50),
                    Kosten_Euro_pro_Stunde: new Array(remaining).fill(0),
                    Einnahmen_Euro_pro_Stunde: new Array(remaining).fill(0),
                },
            };
            return ScheduleManager.buildRows(
                {pv_akku: {max_charge_power_w: 1000}}, response,
                {used_time_frame_base: 900, used_optimization_source: "evopt"},
            ).map(row => ({label: row.label, mode: row.mode, wh: row.dischargeToGridWh}));
        }"""
    )
    row = next(r for r in payload_rows if r["label"] == "02:00")
    assert row["mode"] == 7
    assert row["wh"] == pytest.approx(1000.0)
    assert next(r for r in payload_rows if r["label"] == "03:00")["mode"] == 2


def test_an_eos_response_without_feed_in_keeps_its_modes(page):
    rows = _rows(page, [0.0] * 192)
    assert {row["mode"] for row in rows} == {2}
    assert all(row["dischargeToGridWh"] == 0 for row in rows)


def test_mode_7_in_the_first_row_is_not_taken_for_an_evcc_mode(page):
    # The first row shows EVCC's two icons for modes 3-6; 7 has its own icon.
    html = page.evaluate(
        """() => {
            const slots = 48, current = 17, remaining = slots - current;
            const response = {
                timestamp: "2026-11-08T17:10:00+00:00", current_slot: current,
                anchor: "2026-11-08T00:00:00+00:00",
                ac_charge: new Array(slots).fill(0), dc_charge: new Array(slots).fill(0),
                discharge_allowed: new Array(slots).fill(1),
                discharge_to_grid: new Array(slots).fill(0.5),
                result: {
                    Electricity_price: new Array(remaining).fill(0.0004),
                    akku_soc_pro_stunde: new Array(remaining).fill(50),
                    Kosten_Euro_pro_Stunde: new Array(remaining).fill(0),
                    Einnahmen_Euro_pro_Stunde: new Array(remaining).fill(0),
                },
            };
            new ScheduleManager().showSchedule(
                {pv_akku: {max_charge_power_w: 1000}}, response,
                {used_time_frame_base: 3600, used_optimization_source: "evopt",
                 current_states: {inverter_mode_num: 7, override_active: false}},
            );
            const first = document.querySelector('#discharge_scheduler .table-body .table-row');
            return first.querySelectorAll('.table-cell')[1].innerHTML;
        }"""
    )
    assert html.count("fa-arrow-right-from-bracket") == 1
    assert "fa-charging-station" not in html
