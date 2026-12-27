"""
Heating past target on energy that is nearly free, and on nothing else.
"""

import pytest

from src.loads.instance import REASON_PV_BOOST

TANK = {
    "id": "tank",
    "type": "hot_water_tank",
    "temp_sensor": "sensor.tank",
    "power_sensor": "sensor.power",
    "target_temp": 50.0,
    "deadband_k": 5.0,
    "volume_m3": 0.3,
    "rated_power_w": 2000.0,
    "cop_nominal": 2.5,
    "cop_air_coeff": 0.0,
    "window_start": None,
    "window_end": None,
    "pv_boost_temp_c": 58.0,
    "min_runtime_minutes": 0,
}
WH_PER_K = 0.3 * 1163 / 2.5
SUNNY = [0.0] * 10 + [3000.0] * 4 + [0.0] * 34


@pytest.fixture(name="tank")
def tank_fixture(make_manager, installation):
    """The tank's demand at a temperature, its power, and what came before."""

    def _tank(tank_c, power_w=0.0, manager=None, pv=None, **entry):
        installation.pv = SUNNY if pv is None else pv
        installation.sensors.update({"sensor.tank": tank_c, "sensor.power": power_w})
        manager = manager or make_manager([dict(TANK, **entry)])
        manager.external_scheduler = True
        manager.run_cycle()
        return manager

    return _tank


def _demand(manager):
    return manager.instance("tank").last_demand


def test_inside_the_deadband_only_the_boost_is_offered(tank):
    demand = _demand(tank(48.0))
    assert demand.total_wh == 0.0
    assert demand.boost_wh == pytest.approx(10.0 * WH_PER_K, rel=0.01)
    assert demand.detail["pv_boost_only"] is True


def test_a_charge_that_is_due_carries_the_boost_on_top(tank):
    demand = _demand(tank(44.0))
    assert demand.total_wh > 0.0
    assert demand.boost_wh == pytest.approx(8.0 * WH_PER_K, rel=0.01)
    assert demand.detail["pv_boost_only"] is False


def test_a_boost_run_stays_one_while_it_runs(tank):
    """Taken for an ordinary charge, a cloud would buy the rest of it from the grid."""
    manager = tank(48.0)
    demand = _demand(tank(48.5, power_w=1800.0, manager=manager))
    assert demand.total_wh == 0.0
    assert demand.detail["pv_boost_only"] is True


def test_a_boost_run_outlasts_the_sun_as_one(tank):
    """The sun is gone from the forecast; the run is not a bought charge for that."""
    manager = tank(48.0)
    demand = _demand(tank(48.5, power_w=1800.0, manager=manager, pv=[0.0] * 48))
    assert demand.total_wh == 0.0
    assert demand.detail["pv_boost_only"] is True


@pytest.mark.parametrize("surplus", [0.0, 900.0])
def test_without_enough_sun_it_is_planned_as_if_there_were_no_boost(tank, surplus):
    """
    In December the demand must not vanish from the plan for a boost that never comes -
    nor for a little sun that cannot carry the appliance.
    """
    dark = [0.0] * 10 + [surplus] * 4 + [0.0] * 34
    plain = _demand(tank(48.0, pv=dark, pv_boost_temp_c=0))
    demand = _demand(tank(48.0, pv=dark))
    assert demand.boost_wh == 0.0
    assert demand.total_wh == pytest.approx(plain.total_wh) and plain.total_wh > 0.0


def test_a_tariff_that_pays_is_as_good_as_the_sun(tank, installation):
    installation.prices = [0.0003] * 12 + [-0.0001] * 2 + [0.0003] * 34
    assert _demand(tank(48.0, pv=[0.0] * 48)).detail["pv_boost_only"] is True


@pytest.mark.parametrize(
    "tank_c, entry",
    [
        (58.0, {}),
        (48.0, {"pv_boost_temp_c": 0}),
        (48.0, {"pv_boost_temp_c": 50.0}),
    ],
)
def test_there_is_no_boost(tank, tank_c, entry):
    assert _demand(tank(tank_c, **entry)).boost_wh == 0.0


def test_the_solver_is_told_and_the_release_says_why(tank):
    manager = tank(52.0)
    record = next(r for r in manager.schedulable() if r["id"] == "tank")
    assert record["boost_wh"] == pytest.approx(6.0 * WH_PER_K, rel=0.01)
    schedule = [0.0] * 48
    schedule[6] = 1000.0
    manager.adopt_schedules({"tank": schedule})
    release = manager.instance("tank").last_release
    assert release["released"] is True
    assert release["reason"] == REASON_PV_BOOST
