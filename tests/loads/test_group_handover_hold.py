"""
A shared compressor changes hands in one step.

On a live install the heating had run for 24 h, the solver gave 22:30-24:00 to the hot
water tank (35 C). The quarter-hour optimizer run finished at 22:29:59 - still slot
89 - with a plan whose heating ended there and whose tank started in slot 90. The
heating was blocked at 22:29:59; the tank, not yet running, could only be released
once its slot had begun, which is the next optimizer answer at 22:33:03. The controller
had stopped the compressor at 22:30:48 and started it again at 22:36 for the charge:
a start that no plan contained.

Now a running load keeps running until the partner planned to take over has been
released, and stops on the answer after that.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src.loads.instance import (
    HANDOVER_HOLD_MAX_SECONDS,
    REASON_GROUP_HANDOVER,
)
from src.loads.manager import ManagedLoadManager, ManagedLoadSources

BERLIN = ZoneInfo("Europe/Berlin")
SLOTS = 192
DAY = datetime(2026, 12, 18, tzinfo=BERLIN)


def at(hour, minute, second=0):
    return DAY.replace(hour=hour, minute=minute, second=second)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


HEATING = {
    "id": "wp_heizen",
    "type": "space_heating",
    "enabled": True,
    "temp_sensor": "sensor.room",
    "power_sensor": "sensor.heat_power",
    "ambient_temp_sensor": "sensor.outdoor",
    "target_temp": 21.5,
    "deadband_k": 0.5,
    "living_area_m2": 170,
    "construction": "massive",
    "emitter": "floor",
    "insulation": "renovated",
    "building_form": "detached",
    "rated_power_w": 2800,
    "min_power_w": 300,
    "min_runtime_minutes": 90,
    "max_price_ct_kwh": 38,
    "start_wear_ct": 20,
    "start_loss_kwh": 0.3,
    "exclusive_group": "heat_pump",
}
HOT_WATER = {
    "id": "wp_warmwasser",
    "type": "hot_water_tank",
    "enabled": True,
    "temp_sensor": "sensor.tank",
    "power_sensor": "sensor.tank_power",
    "target_temp": 52,
    "deadband_k": 9,
    "volume_m3": 0.36,
    "surface_m2": 3.5,
    "rated_power_w": 2900,
    "min_runtime_minutes": 30,
    "max_price_ct_kwh": 38,
    "window_start": 21,
    "window_end": 17,
    "soft_limit_temp_c": 42,
    "soft_limit_hours": 24,
    "frost_protection_temp_c": 34,
    "start_wear_ct": 15,
    "start_loss_kwh": 0.3,
    "exclusive_group": "heat_pump",
    "stops_on_handover": True,
}


def make_manager(clock, tank_c=34.9, heating=None, hot_water=None):
    readings = {
        "sensor.room": 21.7,
        "sensor.heat_power": 600.0,
        "sensor.outdoor": 3.0,
        "sensor.tank": tank_c,
        "sensor.tank_power": 0.0,
    }
    manager = ManagedLoadManager(
        [dict(hot_water or HOT_WATER), dict(heating or HEATING)],
        time_frame_base=900,
        time_zone=BERLIN,
        cycle_seconds=300,
        horizon_hours=48,
        sources=ManagedLoadSources(
            read_sensor=readings.get,
            price=lambda: [0.00034] * SLOTS,
            feed_in_price=lambda: [0.00008] * SLOTS,
            pv_forecast=lambda: [0.0] * SLOTS,
            base_load=lambda: [400.0] * SLOTS,
            temperature_forecast=lambda: [3.0] * 48,
        ),
        clock=clock,
    )
    manager.external_scheduler = True
    return manager


def plan(slots, wh):
    series = [0.0] * SLOTS
    for slot in slots:
        series[slot] = wh
    return series


# 22:30 is slot 90: heating up to slot 89, the tank 90-95, heating again from 96.
HEATING_PLAN = plan(list(range(80, 90)) + list(range(96, 136)), 700.0)
HANDED_OVER = {
    "wp_heizen": plan(range(96, 136), 700.0),
    "wp_warmwasser": plan(range(90, 96), 700.0),
}


def release(manager, load_id):
    return manager.instance(load_id).last_release or {}


def running_heating(clock):
    """The evening's state: heating released for a long run, tank waiting."""
    manager = make_manager(clock)
    clock.now = at(22, 15, 0)
    manager.run_cycle()
    manager.adopt_schedules(
        {
            "wp_heizen": HEATING_PLAN,
            "wp_warmwasser": plan(range(90, 96), 700.0),
        }
    )
    assert release(manager, "wp_heizen")["released"] is True
    assert release(manager, "wp_warmwasser")["released"] is False
    return manager


def test_the_heating_runs_on_until_the_tank_is_released():
    clock = Clock(at(22, 15))
    manager = running_heating(clock)

    # 22:29:59: the quarter-hour run hands back the plan with the tank from slot 90.
    clock.now = at(22, 29, 59)
    manager.adopt_schedules(HANDED_OVER)
    heating = release(manager, "wp_heizen")
    assert heating["released"] is True
    assert heating["reason"] == REASON_GROUP_HANDOVER
    assert release(manager, "wp_warmwasser")["released"] is False

    # 22:33:03: the tank's slot has begun and it is released; the heating is still on
    # for this answer, so the machine switches over with the compressor running.
    clock.now = at(22, 33, 3)
    manager.adopt_schedules(HANDED_OVER)
    assert release(manager, "wp_warmwasser")["released"] is True
    assert release(manager, "wp_heizen")["released"] is True
    assert release(manager, "wp_heizen")["reason"] == REASON_GROUP_HANDOVER

    # 22:36:07: the tank is running, the heating stops.
    clock.now = at(22, 36, 7)
    manager.adopt_schedules(HANDED_OVER)
    assert release(manager, "wp_warmwasser")["released"] is True
    assert release(manager, "wp_heizen")["released"] is False


def test_the_order_of_the_loads_does_not_decide_the_overlap():
    """The tank listed after the heating must give the same hand-over."""
    clock = Clock(at(22, 15))
    manager = make_manager(clock)
    manager.instances.reverse()
    clock.now = at(22, 15, 0)
    manager.run_cycle()
    manager.adopt_schedules(
        {
            "wp_heizen": HEATING_PLAN,
            "wp_warmwasser": plan(range(90, 96), 700.0),
        }
    )
    clock.now = at(22, 29, 59)
    manager.adopt_schedules(HANDED_OVER)
    clock.now = at(22, 33, 3)
    manager.adopt_schedules(HANDED_OVER)
    assert release(manager, "wp_warmwasser")["released"] is True
    assert release(manager, "wp_heizen")["released"] is True
    clock.now = at(22, 36, 7)
    manager.adopt_schedules(HANDED_OVER)
    assert release(manager, "wp_heizen")["released"] is False


def test_a_load_that_is_not_running_is_never_started_by_it():
    clock = Clock(at(22, 15))
    manager = make_manager(clock)
    manager.run_cycle()
    manager.adopt_schedules(
        {
            "wp_heizen": plan(range(96, 136), 700.0),
            "wp_warmwasser": plan(range(90, 96), 700.0),
        }
    )
    assert release(manager, "wp_heizen")["released"] is False
    clock.now = at(22, 29, 59)
    manager.adopt_schedules(HANDED_OVER)
    assert release(manager, "wp_heizen")["released"] is False


def test_no_hold_after_a_load_whose_controller_stops_at_the_handover():
    """Tank -> heating: the Bosch stops after the charge anyway, holding buys nothing."""
    clock = Clock(at(23, 45))
    manager = make_manager(clock)
    manager.run_cycle()
    manager.adopt_schedules(
        {
            "wp_heizen": plan(range(96, 136), 700.0),
            "wp_warmwasser": plan(range(92, 96), 700.0),
        }
    )
    assert release(manager, "wp_warmwasser")["released"] is True
    # Past the tank's minimum runtime, the plan hands over at midnight.
    clock.now = at(23, 59, 59)
    manager.adopt_schedules(
        {
            "wp_heizen": plan(range(96, 136), 700.0),
            "wp_warmwasser": [0.0] * SLOTS,
        }
    )
    assert release(manager, "wp_warmwasser")["reason"] != REASON_GROUP_HANDOVER


def test_no_hold_for_a_partner_without_demand():
    """A tank above its start threshold takes nothing over - that is the group hold."""
    clock = Clock(at(22, 15))
    manager = make_manager(clock, tank_c=51.0)
    clock.now = at(22, 15, 0)
    manager.run_cycle()
    manager.adopt_schedules(
        {
            "wp_heizen": HEATING_PLAN,
            "wp_warmwasser": plan(range(90, 96), 700.0),
        }
    )
    clock.now = at(22, 29, 59)
    manager.adopt_schedules(HANDED_OVER)
    assert release(manager, "wp_heizen")["reason"] != REASON_GROUP_HANDOVER


def test_the_hold_is_bounded_when_the_partner_is_never_released():
    clock = Clock(at(22, 15))
    manager = running_heating(clock)
    tank = manager.instance("wp_warmwasser")
    # Something keeps the tank's gate shut (here: an override), so it never takes over.
    tank.set_override("block", 60, at(22, 20))
    start = at(22, 29, 59)
    clock.now = start
    manager.adopt_schedules(HANDED_OVER)
    assert release(manager, "wp_heizen")["reason"] == REASON_GROUP_HANDOVER
    clock.now = start + timedelta(seconds=HANDOVER_HOLD_MAX_SECONDS - 60)
    manager.adopt_schedules(HANDED_OVER)
    assert release(manager, "wp_heizen")["released"] is True
    clock.now = start + timedelta(seconds=HANDOVER_HOLD_MAX_SECONDS + 60)
    manager.adopt_schedules(HANDED_OVER)
    assert release(manager, "wp_heizen")["released"] is False


def test_without_a_group_nothing_changes():
    clock = Clock(at(22, 15))
    heating = dict(HEATING, exclusive_group="")
    hot_water = dict(HOT_WATER, exclusive_group="")
    manager = make_manager(clock, heating=heating, hot_water=hot_water)
    manager.run_cycle()
    manager.adopt_schedules(
        {
            "wp_heizen": HEATING_PLAN,
            "wp_warmwasser": plan(range(90, 96), 700.0),
        }
    )
    assert release(manager, "wp_heizen")["released"] is True
    clock.now = at(22, 29, 59)
    manager.adopt_schedules(HANDED_OVER)
    assert release(manager, "wp_heizen")["released"] is False
