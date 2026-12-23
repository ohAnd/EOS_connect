"""
One charge at a time for a hot water tank that knows its draws.

The plan follows the tank to where its heat pump would start a charge, and offers the
slots from there to where a limit is due. What it must not do is hold the compressor for
a charge that cannot start yet, or pull a running charge apart for a cheaper hour.
"""

from datetime import timedelta

import pytest

from tests.loads.conftest import NOW

from src.loads.models.charge_heat import ChargeHeat
from src.loads.models.thermal import REASON_SLOT_CHARGE

NOW_SLOT = 6
ROOM_C = 18.0
# What the sensor sees of a charge, and what the volume says a kelvin holds.
CAPACITY = 500.0
VOLUME_CAPACITY = 1163.0 * 0.36
SURFACE = 3.5
LOSS = 1.0
# Kelvin lost per hour for every kelvin above the room.
COOLING = LOSS * SURFACE / VOLUME_CAPACITY

TANK = {
    "id": "tank",
    "type": "hot_water_tank",
    "temp_sensor": "sensor.tank",
    "power_sensor": "sensor.power",
    "target_temp": 52.0,
    "deadband_k": 9.0,
    "volume_m3": 0.36,
    "surface_m2": SURFACE,
    "heat_loss_w_per_m2_k": LOSS,
    "rated_power_w": 2900.0,
    "cop_nominal": 2.7,
    "cop_air_coeff": 0.0,
    "window_start": None,
    "window_end": None,
    "ambient_temp_sensor": "sensor.cellar",
    "plan_next_charge": True,
}


@pytest.fixture(name="plan")
def plan_fixture(make_manager, installation):
    """The demand of a tank at a temperature, its draws given."""

    def _plan(tank_c, power_w=0.0, draws=None, prices=None, hours_known=24, **entry):
        installation.sensors.update(
            {
                "sensor.tank": tank_c,
                "sensor.power": power_w,
                "sensor.cellar": ROOM_C,
            }
        )
        if prices:
            installation.prices = prices
        manager = make_manager([dict(TANK, **entry)])
        item = manager.instance("tank")
        habit = item.model.calibrator.draws
        habit.hours_known = lambda: hours_known
        # The habit keeps UTC hours, the tests speak local ones: Berlin in June.
        habit.mean_w = lambda hour: (
            (draws or {}).get((hour + 2) % 24, 0.0) * VOLUME_CAPACITY
        )
        item.model.charge_heat.wh_per_k = lambda: CAPACITY
        manager.run_cycle()
        return item

    return _plan


def _open(item):
    return [index for index, ok in enumerate(item.last_demand.feasible) if ok]


def _coasted(start_c, hours, draws=None):
    temperature = start_c
    for index in range(hours):
        hour = (NOW_SLOT + index) % 24
        temperature -= COOLING * (temperature - ROOM_C) + (draws or {}).get(hour, 0.0)
    return temperature


def test_a_warm_tank_asks_for_nothing(plan):
    item = plan(52.0, deadband_k=20.0)
    assert item.last_demand.total_wh == 0.0
    assert item.last_demand.detail["next_charge"] is None


def test_the_charge_opens_where_the_tank_is_below_its_threshold(plan):
    draws = {19: 6.0}
    item = plan(50.0, draws=draws)
    first = _open(item)[0]
    assert _coasted(50.0, first - NOW_SLOT, draws) < 43.0
    assert _coasted(50.0, first - NOW_SLOT - 1, draws) >= 43.0
    assert item.last_demand.feasible_reason[first - 1] == REASON_SLOT_CHARGE


def test_it_is_asked_for_the_heat_from_there_to_target(plan):
    item = plan(42.0)
    detail = item.last_demand.detail["next_charge"]
    assert detail["heat_wh"] == pytest.approx(
        (52.0 - detail["expected_c"]) * CAPACITY, rel=0.01
    )
    assert item.last_demand.total_wh == pytest.approx(detail["heat_wh"] / 2.7, rel=0.02)


def test_it_ends_before_the_hard_limit(plan):
    item = plan(42.0, frost_protection_temp_c=36.0)
    last = _open(item)[-1]
    assert _coasted(42.0, last - NOW_SLOT) > 36.0
    assert _coasted(42.0, last - NOW_SLOT + 1) <= 36.0


def test_it_is_due_in_the_window_of_the_soft_limit(plan):
    item = plan(43.5, window_start=10, window_end=16, soft_limit_temp_c=42.0)
    assert _open(item) == list(range(10, 16))
    assert item.last_demand.uncapped is True


def test_the_price_limit_does_not_cancel_a_charge_that_is_due(plan):
    item = plan(42.0, prices=[0.0005] * 48, max_price_ct_kwh=30.0)
    assert sum(item.last_plan) == pytest.approx(item.last_demand.total_wh, rel=0.01)


def test_its_span_is_never_shorter_than_the_charge(plan):
    """
    Due within the hour the window opens, the charge had one slot and a minimum run of
    two: it could not be placed at all, and the battery never heard of it.
    """
    item = plan(
        41.0,
        window_start=21,
        window_end=17,
        soft_limit_temp_c=42.0,
        soft_limit_hours=1,
        min_runtime_minutes=120,
    )
    assert _open(item) == [NOW_SLOT, NOW_SLOT + 1]
    item = plan(
        41.0,
        window_start=10,
        window_end=17,
        soft_limit_temp_c=42.0,
        soft_limit_hours=1,
        min_runtime_minutes=120,
    )
    assert _open(item) == [10, 11]


# -- with a PV boost ---------------------------------------------------------------------


def _due_at(item):
    return item.last_demand.detail["next_charge"]


def test_a_charge_after_the_sun_waits_for_it(plan, installation):
    installation.pv = [0.0] * 11 + [4000.0] * 3 + [0.0] * 34
    demand = plan(50.0, draws={19: 8.0}, pv_boost_temp_c=60.0).last_demand
    assert demand.detail["pv_boost_only"] is True and demand.total_wh == 0.0
    assert demand.feasible[12] is True, "the surplus is what it waits for"


def test_a_charge_due_before_the_sun_is_planned(plan, installation):
    """A boost configured used to take every charge ahead out of the plan."""
    installation.pv = [0.0] * 35 + [4000.0] * 3 + [0.0] * 10
    item = plan(50.0, draws={19: 8.0}, pv_boost_temp_c=60.0)
    assert _due_at(item) is not None
    assert item.last_demand.total_wh > 0.0
    assert item.last_demand.detail["pv_boost_only"] is False


# -- a charge under way ------------------------------------------------------------------


def test_a_running_charge_keeps_to_the_slots_its_rest_needs(plan):
    """A cheaper hour in the afternoon used to pull the rest over there."""
    prices = [0.0003] * 48
    prices[14] = 0.00005
    item = plan(48.0, power_w=2500.0, prices=prices)
    # 4 K at 500 Wh/K are a quarter of an hour's heat; the running slot is partly gone.
    assert _open(item) == [NOW_SLOT, NOW_SLOT + 1]
    assert item.last_plan[14] == 0.0


def test_a_long_rest_gets_as_many_slots_as_it_takes(plan):
    item = plan(30.0, power_w=700.0, rated_power_w=700.0)
    needed = (52.0 - 30.0) * CAPACITY / (700.0 * 2.7)
    assert len(_open(item)) == int(needed) + 2


def test_a_running_charge_past_its_window_waits_for_the_next_one(plan):
    item = plan(48.0, power_w=2500.0, window_start=10, window_end=16)
    assert NOW.hour == NOW_SLOT
    assert _open(item)[0] == 10


def test_a_finished_charge_is_not_a_running_one(plan):
    item = plan(52.5, power_w=2500.0)
    assert NOW_SLOT not in _open(item)


# -- switched off, or not known yet ------------------------------------------------------


def test_it_is_off_unless_asked_for(plan):
    demand = plan(50.0, plan_next_charge=False).last_demand
    assert demand.detail["plans_charges"] is False
    assert demand.total_wh > 0.0


def test_a_day_not_watched_yet_plans_as_before(plan):
    assert plan(42.0, hours_known=12).last_demand.detail["plans_charges"] is False


# -- the heat a kelvin takes -------------------------------------------------------------


def _charge(heat, start, start_kwh, lost_counter=False):
    """A charge from 42 to 52 C over an hour, 5 kWh of heat, then an hour at rest."""
    for minute in range(0, 121, 5):
        done = min(1.0, max(0, minute - 5) / 55.0)
        kwh = start_kwh + 5.0 * done
        heat.observe(
            {
                "timestamp": start + timedelta(minutes=minute),
                "medium_c": 42.0 + 10.0 * done,
                "heat_counter_kwh": None if lost_counter and minute else kwh,
            },
            running=5 <= minute <= 60,
        )


def test_the_heat_per_kelvin_is_read_from_metered_charges():
    heat = ChargeHeat()
    _charge(heat, NOW, 100.0)
    assert heat.wh_per_k() is None, "one charge is not a measurement yet"
    _charge(heat, NOW + timedelta(days=1), 105.0)
    assert heat.wh_per_k() == pytest.approx(500.0, rel=0.02)


def test_a_charge_without_its_counter_says_nothing():
    heat = ChargeHeat()
    for day in range(3):
        _charge(heat, NOW + timedelta(days=day), 100.0, lost_counter=True)
    assert heat.wh_per_k() is None
