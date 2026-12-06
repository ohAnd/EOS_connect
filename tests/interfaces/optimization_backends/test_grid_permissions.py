"""
What an EVopt plan may do with the grid (#249).

The request used to say ``charge_from_grid: True, discharge_to_grid: True`` for
every installation. With a dynamic feed-in tariff the built-in optimizer then sold
battery energy at night and bought it back at noon - but the control layer can
only allow discharge, never make the battery feed in, so the inverter covered the
house and the plan's revenue and state of charge never happened. Battery feed-in
is now off unless it is switched on and the inverter can force a discharge.

Three layers: the request, the gate in OptimizationInterface, and real local_evopt
solves on a day where selling at night pays.
"""

# pylint: disable=protected-access

import logging
from datetime import datetime as _real_datetime
from unittest.mock import MagicMock, patch

import pytest
import pytz

from src.interfaces.optimization_backends.optimization_backend_local_evopt import (
    LocalEVOptBackend,
)
from src.interfaces.optimization_interface import OptimizationInterface

TZ = pytz.timezone("Europe/Berlin")
DATETIME_PATH = (
    "src.interfaces.optimization_backends.optimization_backend_evopt.datetime"
)
DAY_PV = (
    [0] * 6 + [100, 300, 600, 900, 1200, 1400, 1400, 1200, 900, 600, 300, 100] + [0] * 6
)
# A dynamic tariff: feeding in pays at night, nothing at noon, buying is cheap at noon.
FEED_IN = [0.00014] * 6 + [0.00002] * 4 + [0.0] * 6 + [0.00004] * 2 + [0.00014] * 6
IMPORT = [0.00032] * 6 + [0.00020] * 4 + [0.00012] * 6 + [0.00025] * 2 + [0.00034] * 6


class _Midnight(_real_datetime):
    """Pin "now" to local midnight so slot 0 is the first slot of the response."""

    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return tz.localize(_real_datetime(2026, 6, 1, 0, 0))
        return _real_datetime(2026, 6, 1, 0, 0)


def _request(soc=90, pv=None):
    return {
        "ems": {
            "pv_prognose_wh": list(DAY_PV if pv is None else pv),
            "strompreis_euro_pro_wh": list(IMPORT),
            "einspeiseverguetung_euro_pro_wh": list(FEED_IN),
            "gesamtlast": [300] * 24,
            "preis_euro_pro_wh_akku": 0.0,
        },
        "pv_akku": {
            "device_id": "battery1",
            "capacity_wh": 10000,
            "charging_efficiency": 0.95,
            "discharging_efficiency": 0.95,
            "max_charge_power_w": 5000,
            "initial_soc_percentage": soc,
            "min_soc_percentage": 5,
            "max_soc_percentage": 100,
        },
    }


def _solve(charge_from_grid=True, discharge_to_grid=False, soc=90, pv=None):
    logging.disable(logging.CRITICAL)
    try:
        with patch(DATETIME_PATH, _Midnight):
            backend = LocalEVOptBackend(time_frame_base=3600, time_zone=TZ)
            backend.battery_charge_from_grid = charge_from_grid
            backend.battery_discharge_to_grid = discharge_to_grid
            result, _ = backend.optimize(_request(soc, pv), timeout=60)
    finally:
        logging.disable(logging.NOTSET)
    return result


def _battery_export_at_night(result):
    """Energy fed in while there is no PV - it can only come from the battery."""
    export = result["result"]["Netzeinspeisung_Wh_pro_Stunde"][:24]
    return sum(e for hour, e in enumerate(export) if DAY_PV[hour] == 0)


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------


def _battery_in_request(backend):
    with patch(DATETIME_PATH, _Midnight):
        evopt, _ = backend._transform_request_from_eos_to_evopt(_request())
    return evopt["batteries"][0]


def test_by_default_the_plan_may_charge_from_the_grid_but_not_feed_in():
    battery = _battery_in_request(LocalEVOptBackend(time_frame_base=3600, time_zone=TZ))
    assert battery["charge_from_grid"] is True
    assert battery["discharge_to_grid"] is False


def test_the_permissions_reach_the_request():
    backend = LocalEVOptBackend(time_frame_base=3600, time_zone=TZ)
    backend.battery_charge_from_grid = False
    backend.battery_discharge_to_grid = True
    battery = _battery_in_request(backend)
    assert battery["charge_from_grid"] is False
    assert battery["discharge_to_grid"] is True


# ---------------------------------------------------------------------------
# The gate: battery feed-in only where the inverter can deliver it
# ---------------------------------------------------------------------------


def _interface(wanted, supported, backend=None):
    interface = OptimizationInterface.__new__(OptimizationInterface)
    interface.backend = backend or LocalEVOptBackend(time_frame_base=3600, time_zone=TZ)
    interface.battery_charge_from_grid = True
    interface.battery_discharge_to_grid = wanted
    interface.inverter_supports_force_discharge = supported
    interface._discharge_gate_warned = False
    return interface


@pytest.mark.parametrize(
    "wanted, supported, planned",
    [(False, False, False), (False, True, False), (True, False, False), (True, True, True)],
)
def test_feed_in_reaches_the_plan_only_when_wanted_and_supported(wanted, supported, planned):
    interface = _interface(wanted, supported)
    interface.apply_grid_permissions()
    assert interface.backend.battery_discharge_to_grid is planned


def test_a_setting_without_effect_is_reported_once(caplog):
    interface = _interface(wanted=True, supported=False)
    with caplog.at_level(logging.WARNING):
        interface.apply_grid_permissions()
        interface.apply_grid_permissions()
    assert sum("cannot force a discharge" in r.message for r in caplog.records) == 1


def test_charge_from_grid_is_passed_on():
    interface = _interface(wanted=False, supported=False)
    interface.battery_charge_from_grid = False
    interface.apply_grid_permissions()
    assert interface.backend.battery_charge_from_grid is False


def test_a_backend_without_the_permissions_is_left_alone():
    eos_backend = MagicMock(spec=["optimize"])
    interface = _interface(wanted=True, supported=True, backend=eos_backend)
    interface.apply_grid_permissions()
    assert not hasattr(eos_backend, "battery_discharge_to_grid")


def test_the_interface_reads_both_settings():
    interface = OptimizationInterface(
        {
            "source": "local_evopt",
            "battery_charge_from_grid": False,
            "battery_discharge_to_grid": True,
        },
        3600,
        TZ,
    )
    assert interface.battery_charge_from_grid is False
    assert interface.battery_discharge_to_grid is True
    assert interface.inverter_supports_force_discharge is False


# ---------------------------------------------------------------------------
# Real solves on a day where selling at night pays
# ---------------------------------------------------------------------------


def test_without_feed_in_the_plan_keeps_the_battery_for_the_house():
    result = _solve(discharge_to_grid=False)
    assert _battery_export_at_night(result) == pytest.approx(0.0, abs=1.0)


def test_with_feed_in_the_plan_sells_at_night():
    # The case the setting is for - and what every plan did before it existed.
    assert _battery_export_at_night(_solve(discharge_to_grid=True)) > 1000


def test_without_grid_charging_the_plan_never_charges_from_the_grid():
    result = _solve(charge_from_grid=False, soc=10, pv=[0] * 24)
    assert max(result["ac_charge"]) == pytest.approx(0.0, abs=1e-9)


def test_grid_charging_is_still_planned_by_default_when_it_pays():
    # No sun, a nearly empty battery, noon import at 12 ct against 34 ct at night.
    assert max(_solve(soc=10, pv=[0] * 24)["ac_charge"]) > 0


def test_a_plan_that_sells_says_so_to_the_control_layer():
    # Without the signal the inverter would only be told "discharge allowed".
    selling = _solve(discharge_to_grid=True)
    night = [selling["discharge_to_grid"][h] for h in range(24) if DAY_PV[h] == 0]
    assert max(night) > 0
    assert max(_solve(discharge_to_grid=False)["discharge_to_grid"]) == 0
