"""
Two loads on one compressor: what a hand-over costs, and when it is a start after all.

A heat pump that goes from the house to the tank keeps its compressor turning, so the
tank's run is no start. Some controllers stop it on the way back; the run that follows is
one then, with its wear, and the plan has to know.
"""

import pytest

pulp = pytest.importorskip("pulp")

from src.interfaces.optimization_backends.local_evopt.optimizer import (  # noqa: E402
    GridConfig,
    ManagedLoadConfig,
    Optimizer,
    OptimizationStrategy,
    OptimizerSettings,
    TimeSeriesData,
)

T = 8
DT = 3600
FLAT = 0.0003
WEAR = 0.20


def _solve(loads, prices=None, pv=None):
    series = TimeSeriesData(
        dt=[DT] * T,
        gt=[0.0] * T,
        ft=list(pv or [0.0] * T),
        p_N=list(prices or [FLAT] * T),
        p_E=[0.00008] * T,
    )
    result = Optimizer(
        strategy=OptimizationStrategy(),
        grid=GridConfig(p_max_imp=20000, p_max_exp=20000),
        batteries=[],
        time_series=series,
        optimizer_settings=OptimizerSettings(time_limit=60),
        M=60000,
        managed_loads=loads,
    ).solve()
    assert result["status"] == "Optimal"
    return result


def _load(load_id, hours, slots, **kwargs):
    return ManagedLoadConfig(
        id=load_id,
        demand_wh=hours * 1000.0,
        value_eur_per_wh=0.01,
        max_power_w=1000.0,
        feasible=[t in slots for t in range(T)],
        start_wear_eur=WEAR,
        exclusive_group="heat_pump",
        **kwargs,
    )


def _starts(result):
    return {
        entry["id"]: sum(round(value) for value in entry["starts"])
        for entry in result["managed_loads"]
    }


def _slots(result, load_id):
    entry = next(e for e in result["managed_loads"] if e["id"] == load_id)
    return [t for t, energy in enumerate(entry["energy"]) if energy > 1]


def test_taking_over_the_running_compressor_is_no_start():
    result = _solve([_load("house", 3, range(0, 3)), _load("tank", 2, range(3, 5))])
    assert _starts(result) == {"house": 1, "tank": 0}


def test_a_gap_between_the_two_is_a_start():
    result = _solve([_load("house", 3, range(0, 3)), _load("tank", 2, range(4, 6))])
    assert _starts(result) == {"house": 1, "tank": 1}


def test_after_a_load_that_stops_the_compressor_the_partner_starts_it():
    result = _solve(
        [
            _load("tank", 2, range(0, 2), stops_on_handover=True),
            _load("house", 3, range(2, 5)),
        ]
    )
    assert _starts(result) == {"tank": 1, "house": 1}


def test_the_other_way_round_stays_a_hand_over():
    result = _solve(
        [
            _load("house", 3, range(0, 3)),
            _load("tank", 2, range(3, 5), stops_on_handover=True),
        ]
    )
    assert _starts(result) == {"house": 1, "tank": 0}


def test_the_tank_goes_to_the_end_of_the_heating_run():
    """In the middle it would cost a second start, in front of it as well."""
    result = _solve(
        [
            _load("house", 4, range(T)),
            _load("tank", 2, range(T), stops_on_handover=True),
        ]
    )
    assert _starts(result) == {"house": 1, "tank": 0}
    assert min(_slots(result, "tank")) == max(_slots(result, "house")) + 1
