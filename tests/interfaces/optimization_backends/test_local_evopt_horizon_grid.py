"""
Hourly steps beyond the first day: smaller to solve, same answer per slot.

The solver sees fewer steps, everything around it still sees slots. So a series has to
keep its energy, a limit has to hold in every slot of a step, and what comes back has to
have one value per slot again.
"""

from datetime import datetime
from unittest.mock import patch

import pytest
import pytz

pulp = pytest.importorskip("pulp")

from src.interfaces.optimization_backends.local_evopt.horizon_grid import (  # noqa: E402
    HorizonGrid,
)
from src.interfaces.optimization_backends.local_evopt.optimizer import (  # noqa: E402
    ManagedLoadConfig,
    ThermalStoreConfig,
)
from src.interfaces.optimization_backends.optimization_backend_local_evopt import (  # noqa: E402
    LocalEVOptBackend,
)

BERLIN = pytz.timezone("Europe/Berlin")


def _grid(n_slots=12, fine=4, **kwargs):
    return HorizonGrid(
        n_slots=n_slots, slot_seconds=900, fine_seconds=fine * 900, **kwargs
    )


def test_the_first_hours_stay_in_slots_and_the_rest_is_merged():
    grid = _grid()
    assert grid.n_steps == 4 + 2
    assert grid.seconds() == [900] * 4 + [3600] * 2


def test_the_steps_start_on_the_clock_hour():
    """From 10:15 the fine part runs on to 11:15's next full hour."""
    grid = _grid(n_slots=13, first_slot_of_day=41)
    assert grid.fine_slots == 7
    assert (41 + grid.fine_slots) % 4 == 0


def test_a_run_that_is_held_keeps_its_slots():
    assert _grid(fine=2, min_fine_slots=6).fine_slots == 8


@pytest.mark.parametrize(
    "grid",
    [
        _grid(fine=0),
        _grid(fine=48),
        _grid(coarse_seconds=900),
        HorizonGrid(n_slots=48, slot_seconds=3600, fine_seconds=24 * 3600),
    ],
)
def test_where_there_is_nothing_to_merge_nothing_changes(grid):
    assert grid.identity
    request = {"time_series": {"gt": [1.0] * grid.n_slots}}
    assert grid.compress_request(request) is request


def test_energies_add_up_prices_average_and_masks_stay_closed():
    grid = _grid(n_slots=8)
    assert grid.sum([1.0] * 8) == [1.0] * 4 + [4.0]
    assert grid.mean([0.0] * 4 + [1.0, 2.0, 3.0, 4.0]) == [0.0] * 4 + [2.5]
    assert grid.every([True] * 7 + [False]) == [True] * 4 + [False]
    assert grid.minimum([9.0] * 5 + [3.0, 9.0, 9.0]) == [9.0] * 4 + [3.0]


def test_what_goes_in_as_slots_comes_back_as_slots():
    grid = _grid(n_slots=8)
    assert grid.split([1.0] * 4 + [4.0]) == [1.0] * 8
    assert grid.repeat([1, 1, 1, 1, 0]) == [1] * 4 + [0] * 4
    assert grid.first_slot_only([0, 0, 0, 0, 1]) == [0] * 4 + [1, 0, 0, 0]
    assert grid.interpolate([20.0] * 4 + [22.0], 20.0)[4:] == [20.5, 21.0, 21.5, 22.0]


def test_a_request_is_merged_without_touching_the_original():
    grid = _grid(n_slots=8)
    request = {
        "time_series": {
            "dt": [900] * 8,
            "gt": [100.0] * 8,
            "ft": [0.0] * 8,
            "p_N": [0.0003] * 8,
            "p_E": [0.00008] * 8,
        },
        "batteries": [{"s_goal": [0.0] * 7 + [500.0]}],
    }
    merged = grid.compress_request(request)
    assert merged["time_series"]["dt"] == [900.0] * 4 + [3600.0]
    assert sum(merged["time_series"]["gt"]) == pytest.approx(800.0)
    assert merged["time_series"]["p_N"][-1] == pytest.approx(0.0003)
    assert merged["batteries"][0]["s_goal"] == [0.0] * 4 + [500.0]
    assert len(request["time_series"]["gt"]) == 8


def test_a_load_is_merged_with_its_store_and_its_runtime_in_time():
    load = ManagedLoadConfig(
        id="house",
        max_power_w=2000.0,
        min_runtime_slots=6,
        feasible=[True] * 8,
        efficiency=[1.0] * 7 + [0.0],
        store=ThermalStoreConfig(
            capacity_wh_per_k=1000.0,
            t_initial=21.0,
            t_min=20.0,
            t_target=21.0,
            t_max=22.0,
            loss_w_per_k=[50.0] * 8,
            ambient_c=[0.0] * 8,
            cop=[4.0] * 8,
            gain_wh=[10.0] * 8,
        ),
    )
    merged = _grid(n_slots=8).compress_load(load)
    assert merged.min_runtime_s == 6 * 900
    assert merged.feasible == [True] * 5
    # One blocked slot closes the whole step.
    assert merged.efficiency == [1.0] * 4 + [0.0]
    assert merged.store.gain_wh == [10.0] * 4 + [40.0]
    assert merged.store.loss_w_per_k == [50.0] * 5


def test_a_series_shorter_than_the_horizon_is_carried_on():
    """The request is longer than a load's own series by the synthetic morning slots."""
    load = ManagedLoadConfig(id="pool", max_power_w=1000.0, feasible=[True] * 6)
    assert _grid(n_slots=8).compress_load(load).feasible == [True] * 4 + [False]


# -- through the backend -----------------------------------------------------------------


def _plan(fine_hours):
    backend = LocalEVOptBackend(time_frame_base=900, time_zone=BERLIN)
    backend.fine_horizon_hours = fine_hours
    slots = 192
    prices = [0.00030] * slots
    # Two hours tomorrow evening, well into the hourly part.
    for slot in range(168, 176):
        prices[slot] = 0.00010
    request = {
        "ems": {
            "pv_prognose_wh": [0.0] * slots,
            "strompreis_euro_pro_wh": prices,
            "einspeiseverguetung_euro_pro_wh": [0.00008] * slots,
            "preis_euro_pro_wh_akku": 0.0,
            "gesamtlast": [100.0] * slots,
        },
        "pv_akku": {
            "capacity_wh": 10000,
            "charging_efficiency": 0.95,
            "discharging_efficiency": 0.95,
            "max_charge_power_w": 5000,
            "initial_soc_percentage": 5,
            "min_soc_percentage": 5,
            "max_soc_percentage": 100,
            "device_id": "battery1",
        },
        "inverter": {"max_power_wh": 10000},
    }
    loads = [
        {
            "id": "pool",
            "demand_wh": 2000.0,
            "max_power_w": 1000.0,
            "value_eur_per_wh": 0.01,
            "feasible": [True] * slots,
            "min_runtime_slots": 2,
        }
    ]
    moment = BERLIN.localize(datetime(2026, 11, 19, 0, 0, 30))

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment

    with patch(
        "src.interfaces.optimization_backends.optimization_backend_evopt.datetime",
        _Clock,
    ):
        response, _ = backend.optimize(request, timeout=60, managed_loads=loads)
    return response["managed_loads"]["pool"]


def test_the_plan_still_has_a_value_per_slot_and_finds_the_same_hours():
    merged, slots = _plan(24), _plan(0)
    assert len(merged) == len(slots) == 192
    assert sum(merged) == pytest.approx(sum(slots), rel=0.01)
    assert sum(merged[168:176]) == pytest.approx(sum(merged), rel=0.01)
