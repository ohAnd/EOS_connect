"""
A hot water tank's soft and hard limit, planned by EOS rather than by automations.

The price limit keeps the tank from being heated at 45 ct; on a day when nothing is
cheaper it also kept it from being heated at all. Below the soft limit the charge
lands in the next allowed window whatever the price, in its cheapest slot; below the
hard limit it starts now, window or not.
"""

from datetime import datetime, timedelta

import pytest

from tests.loads.conftest import BERLIN, NOW

from src.loads.manager import UNCAPPED_VALUE_EUR_PER_WH
from src.loads.models.thermal import (
    REASON_FROST,
    REASON_NO_TEMPERATURE,
    REASON_SLOT_LIMIT,
    REASON_SLOT_WINDOW,
    REASON_SOFT_LIMIT,
)
from src.loads.presets import TYPE_HOT_WATER_TANK

# 06:30 in the fixtures; hourly slots from midnight.
NOW_SLOT = 6
DEAR = 0.00045

TANK = {
    "id": "ww",
    "type": TYPE_HOT_WATER_TANK,
    "temp_sensor": "sensor.ww",
    "power_sensor": "sensor.ww_power",
    "target_temp": 52.0,
    "deadband_k": 7.0,
    "volume_m3": 0.36,
    "rated_power_w": 2900.0,
    "cop_nominal": 2.7,
    "cop_air_coeff": 0.0,
    "window_start": 10,
    "window_end": 16,
    "max_price_ct_kwh": 38,
    "min_runtime_minutes": 30,
}
SOFT = dict(TANK, soft_limit_temp_c=42.0)
SOFT_AND_HARD = dict(SOFT, frost_protection_temp_c=32.0)


def _run(make_manager, installation, entry, tank_c, prices=None, external=False):
    installation.sensors.update({"sensor.ww": tank_c, "sensor.ww_power": 0.0})
    installation.prices = prices or [DEAR] * installation.slot_count
    manager = make_manager([entry])
    manager.external_scheduler = external
    manager.run_cycle()
    return manager, manager.instance("ww")


def _used(plan):
    return [index for index, value in enumerate(plan) if value > 0]


def _open_slots(demand):
    return [index for index, allowed in enumerate(demand.feasible) if allowed]


def test_without_a_soft_limit_a_dear_day_heats_nothing(make_manager, installation):
    """42-52 ct all day against a 38 ct limit."""
    _, item = _run(make_manager, installation, TANK, 40.0)
    assert sum(item.last_plan) == 0
    assert item.last_demand.uncapped is False


def test_below_the_soft_limit_the_charge_lands_in_todays_window(
    make_manager, installation
):
    prices = [DEAR] * 48
    prices[13] = DEAR - 0.00003
    _, item = _run(make_manager, installation, SOFT, 40.0, prices)

    demand = item.last_demand
    assert demand.reason == REASON_SOFT_LIMIT
    assert demand.uncapped is True
    assert _open_slots(demand) == list(range(10, 16))
    assert demand.feasible_reason[16] == REASON_SLOT_WINDOW
    assert demand.feasible_reason[34] == REASON_SLOT_LIMIT
    assert (
        demand.detail["charge_by"]
        == datetime(2026, 6, 1, 16, 0, tzinfo=BERLIN).isoformat()
    )
    # The cheapest hour of the window, past the price limit - and only the charge.
    assert _used(item.last_plan) == [13]
    assert sum(item.last_plan) == pytest.approx(demand.total_wh, rel=0.01)
    # 06:30 is outside the window: nothing runs yet.
    assert item.last_release["released"] is False


def test_above_the_soft_limit_the_price_limit_still_rules(make_manager, installation):
    _, item = _run(make_manager, installation, SOFT, 43.0)
    assert item.last_demand.uncapped is False
    assert sum(item.last_plan) == 0


def test_the_soft_limit_hours_pull_the_deadline_in(make_manager, installation):
    entry = dict(SOFT, soft_limit_hours=3)
    _, item = _run(make_manager, installation, entry, 40.0)
    # Three hours from 06:30 end before the window opens, so the charge's own length
    # from the window's start is what is left.
    slots = _open_slots(item.last_demand)
    assert slots[0] == 10
    assert slots[-1] < 15


def test_below_the_hard_limit_the_charge_starts_now_outside_the_window(
    make_manager, installation
):
    _, item = _run(make_manager, installation, SOFT_AND_HARD, 30.0)
    demand = item.last_demand

    assert demand.reason == REASON_FROST
    assert demand.urgent is True
    assert demand.feasible[NOW_SLOT] is True
    assert item.last_release["released"] is True
    assert item.last_plan[NOW_SLOT] > 0


def test_the_optimizer_is_handed_the_charge_and_not_the_whole_horizon(
    make_manager, installation
):
    manager, item = _run(make_manager, installation, SOFT_AND_HARD, 30.0, external=True)
    record = next(r for r in manager.schedulable() if r["id"] == "ww")
    _, unlimited = _run(make_manager, installation, TANK, 30.0)
    assert record["demand_wh"] == pytest.approx(item.last_demand.total_wh, abs=0.1)
    assert record["demand_wh"] < unlimited.last_demand.total_wh
    assert record["feasible"][NOW_SLOT] is True
    # Worth its price whatever that is, rather than a floor the solver cannot give up.
    assert record["value_eur_per_wh"] == UNCAPPED_VALUE_EUR_PER_WH
    assert record["urgent_wh"] == 0.0


def test_a_tank_without_limits_keeps_its_price_limit(make_manager, installation):
    manager, _ = _run(make_manager, installation, TANK, 44.0, external=True)
    for record in manager.schedulable():
        assert record["value_eur_per_wh"] == pytest.approx(0.00038)


# -- hysteresis and a dropping-out thermometer -------------------------------------------
#
# A tank on its limit reads 41.9 and 42.0 by turns, and the plan came and went with it; a
# gateway that drops the thermometer for a minute made the cycle report no demand at all.


def _cycle(manager, installation, tank_c):
    installation.sensors["sensor.ww"] = tank_c
    manager.run_cycle()
    return manager.instance("ww").last_demand


def _manager(make_manager, installation, entry, clock):
    installation.sensors.update({"sensor.ww_power": 0.0})
    installation.prices = [DEAR] * installation.slot_count
    return make_manager([entry], clock=lambda: clock["now"])


def test_a_tank_hovering_on_the_soft_limit_keeps_its_charge(make_manager, installation):
    clock = {"now": NOW}
    manager = _manager(make_manager, installation, SOFT, clock)

    assert _cycle(manager, installation, 41.9).uncapped is True
    for reading in (42.0, 41.9, 42.0, 42.2):
        demand = _cycle(manager, installation, reading)
        assert demand.uncapped is True, reading
        assert demand.reason == REASON_SOFT_LIMIT
        assert demand.detail["below_soft_limit"] is True
    # 0.3 K above, the price limit rules again.
    demand = _cycle(manager, installation, 42.3)
    assert demand.uncapped is False
    assert demand.detail["below_soft_limit"] is False
    # And from above, 42.0 is not under the limit: going under is what counts.
    assert _cycle(manager, installation, 42.0).uncapped is False


def test_the_hysteresis_is_configurable_and_can_be_off(make_manager, installation):
    clock = {"now": NOW}
    manager = _manager(
        make_manager, installation, dict(SOFT, limit_hysteresis_k=0), clock
    )
    assert _cycle(manager, installation, 41.9).uncapped is True
    assert _cycle(manager, installation, 42.0).uncapped is False


def test_the_hard_limit_holds_until_the_hysteresis_above(make_manager, installation):
    clock = {"now": NOW}
    manager = _manager(make_manager, installation, SOFT_AND_HARD, clock)

    assert _cycle(manager, installation, 32.0).urgent is True
    assert _cycle(manager, installation, 32.2).reason == REASON_FROST
    assert _cycle(manager, installation, 32.4).reason == REASON_SOFT_LIMIT


def test_a_short_sensor_dropout_keeps_the_plan(make_manager, installation):
    clock = {"now": NOW}
    manager = _manager(make_manager, installation, SOFT, clock)
    before = _cycle(manager, installation, 41.9)

    clock["now"] = NOW + timedelta(minutes=3)
    demand = _cycle(manager, installation, "unavailable")
    assert demand.reason == REASON_SOFT_LIMIT
    assert demand.total_wh == pytest.approx(before.total_wh, rel=0.02)
    assert demand.detail["temperature_c"] == 41.9
    assert demand.detail["temperature_held_s"] == 180

    clock["now"] = NOW + timedelta(minutes=4)
    demand = _cycle(manager, installation, 41.8)
    assert demand.detail["temperature_held_s"] is None


@pytest.mark.parametrize(
    "deadband_k, power_w, minutes",
    [
        # 7 K of 360 l at 7.8 kW of heat take 22 minutes.
        (7.0, 2900.0, 22),
        # A slow store holds for the ceiling...
        (7.0, 900.0, 30),
        # ...and one that heats 1 K in a few minutes only for those.
        (1.0, 2900.0, 3),
    ],
)
def test_the_last_reading_holds_until_the_store_could_have_moved_by_its_deadband(
    make_manager, installation, deadband_k, power_w, minutes
):
    clock = {"now": NOW}
    entry = dict(SOFT, deadband_k=deadband_k, rated_power_w=power_w)
    manager = _manager(make_manager, installation, entry, clock)
    _cycle(manager, installation, 41.9)

    clock["now"] = NOW + timedelta(minutes=minutes)
    assert _cycle(manager, installation, "unavailable").reason == REASON_SOFT_LIMIT

    clock["now"] = NOW + timedelta(minutes=minutes + 1)
    demand = _cycle(manager, installation, "unavailable")
    assert demand.reason == REASON_NO_TEMPERATURE
    assert demand.total_wh == 0


def test_without_any_reading_there_is_nothing_to_hold(make_manager, installation):
    clock = {"now": NOW}
    manager = _manager(make_manager, installation, SOFT, clock)
    assert _cycle(manager, installation, None).reason == REASON_NO_TEMPERATURE
