"""
dc_charge from the EVopt backends (external evopt and local_evopt) - issue #236.

With ``pv_battery_charge_control_enabled`` the flag caps the real PV charge power
(``calculate_tgt_dc_charge_power``). It used to be 1 only where the plan *charges*,
so every slot whose forecast load exceeded the forecast PV capped PV charging at
0 W: PV that came in higher than forecast went to the grid instead of the battery.
It is now 0 only where the plan sends PV to the grid and does not charge - the one
case where holding PV back is the optimizer's intent.

Two layers: the flag rule on hand-built arrays, then real local_evopt solves.
"""

# pylint: disable=protected-access

import logging
from datetime import datetime as _real_datetime
from unittest.mock import patch

import pytest
import pytz

from src.interfaces.base_control import calculate_tgt_dc_charge_power
from src.interfaces.optimization_backends.optimization_backend_local_evopt import (
    LocalEVOptBackend,
)

TZ = pytz.timezone("Europe/Berlin")
DATETIME_PATH = (
    "src.interfaces.optimization_backends.optimization_backend_evopt.datetime"
)
MAX_CHARGE_W = 5000
DAY_PV = (
    [0] * 6 + [100, 300, 600, 900, 1200, 1400, 1400, 1200, 900, 600, 300, 100] + [0] * 6
)


# ---------------------------------------------------------------------------
# The flag rule
# ---------------------------------------------------------------------------


def _flags(charging, export=None, grid_import=None, discharging=None):
    """Run _process_control_arrays on hand-built arrays."""
    n = len(charging)
    full = {
        "charging_power": charging,
        "discharging_power": discharging or [0.0] * n,
        "grid_import": grid_import or [0.0] * n,
    }
    if export is not None:
        full["grid_export"] = export
    backend = LocalEVOptBackend(time_frame_base=3600, time_zone=TZ)
    return backend._process_control_arrays(full, {"c_max": 5000, "d_max": 5000}, n)


def test_a_slot_without_charge_or_export_lets_pv_charge():
    """The #236 case: nothing planned either way, so nothing to protect."""
    assert _flags([0.0], export=[0.0])["dc_charge"] == [1.0]


def test_a_charging_slot_lets_pv_charge():
    assert _flags([1200.0], export=[0.0])["dc_charge"] == [1.0]


def test_a_charging_slot_with_export_still_lets_pv_charge():
    """Battery at its charge limit while the rest goes out - charging is planned."""
    assert _flags([5000.0], export=[800.0])["dc_charge"] == [1.0]


def test_export_without_charging_holds_pv_back():
    """The plan sends PV to the grid on purpose (battery full, or export pays more)."""
    assert _flags([0.0], export=[800.0])["dc_charge"] == [0.0]


def test_solver_noise_in_the_export_is_no_export():
    assert _flags([0.0], export=[1e-9])["dc_charge"] == [1.0]


def test_a_response_without_export_never_blocks():
    """An evopt server that omits grid_export cannot have asked for a block."""
    assert _flags([0.0, 300.0])["dc_charge"] == [1.0, 1.0]


def test_a_short_export_array_counts_as_no_export_past_its_end():
    assert _flags([0.0, 0.0, 0.0], export=[500.0])["dc_charge"] == [0.0, 1.0, 1.0]


def test_ac_charge_and_discharge_allowed_are_unchanged():
    """Only dc_charge changed meaning; the other two flags stay as they were."""
    result = _flags(
        charging=[0.0, 2500.0, 0.0],
        export=[0.0, 0.0, 600.0],
        grid_import=[300.0, 2500.0, 0.0],
        discharging=[400.0, 0.0, 0.0],
    )
    assert result["ac_charge"] == [0.0, 0.5, 0.0]
    assert result["discharge_allowed"] == [1, 0, 0]
    assert result["dc_charge"] == [1.0, 1.0, 0.0]


# ---------------------------------------------------------------------------
# Real local_evopt solves
# ---------------------------------------------------------------------------


class _Midnight(_real_datetime):
    """Pin "now" to local midnight so slot 0 is the first slot of the response."""

    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return tz.localize(_real_datetime(2026, 6, 1, 0, 0))
        return _real_datetime(2026, 6, 1, 0, 0)


def _request(pv, load, soc=50, feed_in=0.00008):
    n = len(pv)
    return {
        "ems": {
            "pv_prognose_wh": pv,
            "strompreis_euro_pro_wh": [0.0003] * n,
            "einspeiseverguetung_euro_pro_wh": [feed_in] * n,
            "gesamtlast": load,
            "preis_euro_pro_wh_akku": 0.0002,
        },
        "pv_akku": {
            "device_id": "battery1",
            "capacity_wh": 10000,
            "charging_efficiency": 0.95,
            "discharging_efficiency": 0.95,
            "max_charge_power_w": MAX_CHARGE_W,
            "initial_soc_percentage": soc,
            "min_soc_percentage": 5,
            "max_soc_percentage": 100,
        },
    }


def _solve(request, time_frame_base=3600):
    logging.disable(logging.CRITICAL)
    try:
        with patch(DATETIME_PATH, _Midnight):
            backend = LocalEVOptBackend(time_frame_base=time_frame_base, time_zone=TZ)
            result, _ = backend.optimize(request, timeout=60)
    finally:
        logging.disable(logging.NOTSET)
    return result


def test_load_above_pv_all_day_leaves_pv_charging_open():
    """Paul's mornings: forecast load > PV everywhere. Used to be all zeros."""
    result = _solve(_request([200.0] * 48, [600.0] * 48))
    assert result["dc_charge"] == [1.0] * 48


def test_load_above_pv_all_day_reaches_the_inverter_as_full_charge_power():
    """End to end: the command to the inverter is the hard cap, not 0 W."""
    result = _solve(_request([200.0] * 48, [600.0] * 48))
    target = calculate_tgt_dc_charge_power(
        current_dc_charge_demand_w=result["dc_charge"][7] * MAX_CHARGE_W,
        battery_max_charge_w=MAX_CHARGE_W,
        inverter_max_pv_charge_rate_w=4000,
        pv_battery_charge_control_enabled=True,
    )
    assert target == 4000


def test_morning_and_evening_ramps_leave_pv_charging_open():
    """Hours where PV < load sat between charging hours and were blocked."""
    result = _solve(_request(DAY_PV * 2, [400.0] * 48))
    for hour in (6, 7, 16, 17):  # PV 100/300/600/300 Wh against 400 Wh load
        assert result["dc_charge"][hour] == 1.0, hour


def test_a_full_battery_holds_pv_back_only_where_it_exports():
    result = _solve(_request(DAY_PV * 2, [400.0] * 48, soc=100))
    export = result["result"]["Netzeinspeisung_Wh_pro_Stunde"]
    blocked = [h for h, flag in enumerate(result["dc_charge"]) if flag == 0.0]
    assert blocked, "a full battery under midday PV must export somewhere"
    assert all(export[h] > 0 for h in blocked)


@pytest.mark.parametrize(
    "scenario",
    [
        _request([200.0] * 48, [600.0] * 48),
        _request(DAY_PV * 2, [400.0] * 48),
        _request(DAY_PV * 2, [400.0] * 48, soc=100),
        _request(DAY_PV * 2, [400.0] * 48, feed_in=0.0005),
        _request(DAY_PV * 2, [400.0] * 48, soc=5),
    ],
    ids=["load>pv", "normal-day", "battery-full", "export-pays-more", "battery-empty"],
)
def test_pv_is_held_back_only_in_slots_that_export(scenario):
    """The invariant over every slot: no planned export, no block."""
    result = _solve(scenario)
    export = result["result"]["Netzeinspeisung_Wh_pro_Stunde"]
    for slot, flag in enumerate(result["dc_charge"][: len(export)]):
        if export[slot] <= 1e-6:
            assert flag == 1.0, f"slot {slot} blocked without planned export"


def test_quarter_hourly_load_above_pv_leaves_pv_charging_open():
    result = _solve(_request([50.0] * 192, [150.0] * 192), time_frame_base=900)
    assert len(result["dc_charge"]) == 192
    assert set(result["dc_charge"]) == {1.0}
