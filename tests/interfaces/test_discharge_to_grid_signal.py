"""
The plan's battery feed-in, carried to the control data (#249).

``discharge_allowed`` can only let the inverter cover the house. Where the plan
discharges the battery while it feeds in, the response now says how much:
``discharge_to_grid`` (the battery's whole planned power) and
``discharge_to_grid_export`` (the part that goes to the grid), both as shares of
the discharge limit like ``ac_charge``. Responses without them - the EOS backends -
read as 0.
"""

# pylint: disable=protected-access

import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import pytz

from src.interfaces import mqtt_forecast_topics as ft
from src.interfaces.optimization_backends.optimization_backend_local_evopt import (
    LocalEVOptBackend,
)
from src.interfaces.optimization_interface import OptimizationInterface

TZ = pytz.timezone("Europe/Berlin")


# ---------------------------------------------------------------------------
# The rule, on hand-built solver arrays
# ---------------------------------------------------------------------------


def _signal(discharging, export, d_max=5000):
    n = len(discharging)
    backend = LocalEVOptBackend(time_frame_base=3600, time_zone=TZ)
    arrays = backend._process_control_arrays(
        {
            "charging_power": [0.0] * n,
            "discharging_power": discharging,
            "grid_import": [0.0] * n,
            "grid_export": export,
        },
        {"c_max": 5000, "d_max": d_max},
        n,
    )
    return arrays["discharge_to_grid"], arrays["discharge_to_grid_export"]


def test_discharging_while_feeding_in_is_battery_feed_in():
    # 3 kW from the battery, 2.7 kW of it to the grid, 300 W for the house.
    total, export = _signal([3000.0], [2700.0])
    assert total == [pytest.approx(0.6)]
    assert export == [pytest.approx(0.54)]


def test_discharging_for_the_house_alone_is_not():
    assert _signal([800.0], [0.0]) == ([0.0], [0.0])


def test_feeding_in_pv_without_discharging_is_not():
    assert _signal([0.0], [1500.0]) == ([0.0], [0.0])


def test_the_export_share_never_exceeds_the_discharge():
    # Export above the discharge means PV feeds in too; only the battery's part counts.
    total, export = _signal([1000.0], [2500.0])
    assert total == [pytest.approx(0.2)]
    assert export == [pytest.approx(0.2)]


def test_solver_noise_is_no_feed_in():
    assert _signal([1e-12], [1500.0]) == ([0.0], [0.0])
    assert _signal([1500.0], [1e-9]) == ([0.0], [0.0])


def test_shares_are_capped_at_the_limit():
    assert _signal([6000.0], [5800.0])[0] == [1.0]


# ---------------------------------------------------------------------------
# Into the control data
# ---------------------------------------------------------------------------


def _fixed_now(*clock):
    fixed = TZ.localize(datetime(2026, 11, 23, *clock))

    class _MockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz is not None else fixed

    return patch("src.interfaces.optimization_interface.datetime", _MockDatetime)


@pytest.fixture(name="interface")
def fixture_interface():
    with patch("src.interfaces.optimization_interface.EOSBackend"):
        return OptimizationInterface(
            {"source": "eos_server", "server": "localhost", "port": 1234}, 3600, TZ
        )


def _response(**extra):
    response = {
        "ac_charge": [0.0] * 48,
        "dc_charge": [0.0] * 48,
        "discharge_allowed": [1] * 48,
        "start_solution": [0, 0],
    }
    response.update(extra)
    return response


def test_the_current_and_next_slot_reach_the_control_data(interface):
    total = [0.0] * 48
    total[3], total[4] = 0.6, 0.8
    export = [0.0] * 48
    export[3], export[4] = 0.5, 0.7
    with _fixed_now(3, 10):
        interface.examine_response_to_control_data(
            _response(discharge_to_grid=total, discharge_to_grid_export=export)
        )
    current, upcoming = interface.get_last_control_data()
    assert current["discharge_to_grid_demand"] == 0.6
    assert current["discharge_to_grid_export_demand"] == 0.5
    assert upcoming["discharge_to_grid_demand"] == 0.8
    assert upcoming["discharge_to_grid_export_demand"] == 0.7


def test_a_response_without_the_series_reads_as_none(interface):
    interface.last_control_data[0]["discharge_to_grid_demand"] = 0.9
    with _fixed_now(3, 10):
        interface.examine_response_to_control_data(_response())
    current, upcoming = interface.get_last_control_data()
    assert current["discharge_to_grid_demand"] == 0
    assert upcoming["discharge_to_grid_export_demand"] == 0


def test_a_run_ending_early_keeps_the_running_slots_feed_in(interface):
    # Planned from 04:00, finished at 03:59:58: 03:00 keeps what the last run decided.
    slot_start = TZ.localize(datetime(2026, 11, 23, 3, 0, 0))
    interface.last_control_data[0].update(
        {
            "discharge_to_grid_demand": 0.6,
            "discharge_to_grid_export_demand": 0.5,
            "slot": 3,
            "hour": 3,
            "valid_from": slot_start,
            "valid_until": slot_start + timedelta(hours=1),
        }
    )
    response = _response(
        discharge_to_grid=[0.0] * 48,
        discharge_to_grid_export=[0.0] * 48,
        plan_start="2026-11-23T04:00:00+01:00",
    )
    with _fixed_now(3, 59, 58):
        interface.examine_response_to_control_data(response)
    assert interface.get_last_control_data()[0]["discharge_to_grid_demand"] == 0.6
    assert response["discharge_to_grid"][3] == 0.6
    assert response["discharge_to_grid_export"][3] == 0.5


def test_after_midnight_the_series_move_with_the_others(interface):
    total = [0.0] * 48
    total[24] = 0.6
    response = _response(
        discharge_to_grid=total,
        discharge_to_grid_export=list(total),
        result={"Last_Wh_pro_Stunde": list(range(23, 48))},
        plan_anchor=TZ.localize(datetime(2026, 9, 4)).isoformat(),
        plan_slot=23,
    )
    interface.rebase_response(response, TZ.localize(datetime(2026, 9, 5, 0, 0, 1)))
    assert response["discharge_to_grid"][0] == 0.6
    assert response["discharge_to_grid_export"][0] == 0.6


# ---------------------------------------------------------------------------
# MQTT plan series
# ---------------------------------------------------------------------------


def test_the_plan_series_carries_the_feed_in_power_in_watts():
    anchor = TZ.localize(datetime(2026, 6, 1))
    response = {
        "anchor": anchor.isoformat(),
        "current_slot": 1,
        "discharge_to_grid": [0.0, 0.0, 0.6, 0.0],
        "result": {},
    }
    request = {"ems": {}, "pv_akku": {"max_charge_power_w": 5000}}
    values = ft.build_values(response, request, 3600)
    series = json.loads(values["forecast/discharge_to_grid"]["value"])
    assert [entry[2] for entry in series] == [0.0, 3000.0, 0.0]


def test_the_plan_series_is_a_power_sensor():
    topic = ft.build_topics()["forecast/discharge_to_grid"]
    assert topic["unit"] == "W"
    assert topic["device_class"] == "power"


def test_a_quarter_hour_series_is_scaled_to_watts():
    # The response holds slot energy against an hour at the limit (ac_charge's
    # convention): a full-power quarter hour reads 0.25 and means 5000 W.
    anchor = TZ.localize(datetime(2026, 6, 1))
    response = {
        "anchor": anchor.isoformat(),
        "current_slot": 0,
        "discharge_to_grid": [0.25, 0.125],
        "result": {},
    }
    request = {"ems": {}, "pv_akku": {"max_charge_power_w": 5000}}
    values = ft.build_values(response, request, 900)
    series = json.loads(values["forecast/discharge_to_grid"]["value"])
    assert [entry[2] for entry in series] == [5000.0, 2500.0]
