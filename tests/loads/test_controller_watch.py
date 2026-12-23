"""
A stop by the heat pump's own controller is seen, recorded and planned from.

On a live install: heating released all evening, the plan at 0-0.5 kW, the pump at its
lowest speed sent the flow to 31.9 C against a target of 28 C (return 28.8 C) and
stopped the compressor at 18:34:48, 20:01:08 and 21:24:58, each time starting again on
its own 40-60 minutes later while the release stood. The solver saw a running machine
all along, so it never weighed a pause against those restarts.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src.loads.controller_watch import (
    CAUSE_FLOW,
    CAUSE_UNKNOWN,
    CONFIRM_SECONDS,
    START_GRACE_SECONDS,
    ControllerWatch,
    EVENT_RESUMED,
    EVENT_STOPPED,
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


class Journal:
    """Just enough of the store to read the decisions back."""

    def __init__(self):
        self.decisions = []

    def record_decision(self, load_id, moment, record):
        self.decisions.append((load_id, moment, record))
        return True

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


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
    "detect_controller_stop": True,
    "flow_temp_sensor": "sensor.flow",
    "flow_target_sensor": "sensor.flow_target",
    "return_temp_sensor": "sensor.return",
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


def make_manager(clock, heating=None, journal=None):
    readings = {
        "sensor.room": 22.0,
        "sensor.heat_power": 600.0,
        "sensor.outdoor": 4.0,
        "sensor.tank": 38.0,
        "sensor.tank_power": 0.0,
        "sensor.flow": 30.5,
        "sensor.flow_target": 28.0,
        "sensor.return": 28.6,
    }
    manager = ManagedLoadManager(
        [dict(HOT_WATER), dict(heating or HEATING)],
        time_frame_base=900,
        time_zone=BERLIN,
        cycle_seconds=300,
        horizon_hours=48,
        store=journal,
        sources=ManagedLoadSources(
            read_sensor=readings.get,
            price=lambda: [0.00038] * SLOTS,
            feed_in_price=lambda: [0.00008] * SLOTS,
            pv_forecast=lambda: [0.0] * SLOTS,
            base_load=lambda: [400.0] * SLOTS,
            temperature_forecast=lambda: [4.0] * 48,
        ),
        clock=clock,
    )
    manager.external_scheduler = True
    return manager, readings


def plan(slots, wh=700.0):
    series = [0.0] * SLOTS
    for slot in slots:
        series[slot] = wh
    return series


# 18:00 is slot 72. The evening's plan: heating on until 22:30 (slot 89).
EVENING = {"wp_heizen": plan(range(72, 90)), "wp_warmwasser": plan(range(90, 96))}
PAUSE = {"wp_heizen": plan(range(96, 136)), "wp_warmwasser": plan(range(90, 96))}


def heating(manager):
    return manager.instance("wp_heizen")


def evening_run(clock, **kwargs):
    """Heating released at 17:00 and running at 600 W."""
    manager, readings = make_manager(clock, **kwargs)
    clock.now = at(17, 0)
    manager.run_cycle()
    manager.adopt_schedules(
        {
            "wp_heizen": plan(range(68, 90)),
            "wp_warmwasser": plan(range(90, 96)),
        }
    )
    assert heating(manager).last_release["released"] is True
    return manager, readings


def stop_at_18_34(manager, readings, clock):
    """The controller stops at 18:34:48; the next two answers see it."""
    clock.now = at(18, 33)
    manager.adopt_schedules(EVENING)
    readings["sensor.heat_power"] = 0.0
    readings["sensor.flow"] = 31.9
    readings["sensor.return"] = 28.8
    clock.now = at(18, 36)
    manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is False  # one look is no stop
    clock.now = at(18, 39)
    manager.adopt_schedules(EVENING)


def test_a_stop_is_seen_after_two_looks_and_named_by_the_flow():
    clock = Clock(at(17, 0))
    manager, readings = evening_run(clock)
    stop_at_18_34(manager, readings, clock)
    load = heating(manager)
    assert load.controller_stopped() is True
    status = load.controller_watch.status()
    assert status["cause"] == CAUSE_FLOW
    assert status["at_stop"] == {
        "flow_c": 31.9,
        "flow_target_c": 28.0,
        "return_c": 28.8,
    }
    assert status["stopped_since"] == at(18, 36).isoformat()


def test_the_solver_sees_a_stopped_machine():
    clock = Clock(at(17, 0))
    manager, readings = evening_run(clock)
    record = {r["id"]: r for r in manager.schedulable()}["wp_heizen"]
    assert record["already_running"] is True
    stop_at_18_34(manager, readings, clock)
    record = {r["id"]: r for r in manager.schedulable()}["wp_heizen"]
    assert record["already_running"] is False
    assert record["committed_on_slots"] == 0


def test_a_plan_that_goes_on_keeps_the_release():
    """The solver may find the restart worth its start - then the release stands."""
    clock = Clock(at(17, 0))
    manager, readings = evening_run(clock)
    stop_at_18_34(manager, readings, clock)
    assert heating(manager).last_release["released"] is True


def fresh_release(clock):
    """Released by a plan at 18:00 (not taken over at startup), so 90 min hold it."""
    manager, readings = make_manager(clock)
    readings["sensor.heat_power"] = 0.0
    manager.run_cycle()
    manager.adopt_schedules(EVENING)
    release = heating(manager).last_release
    assert release["released"] is True
    assert release["released_since"] == at(18, 0).isoformat()
    readings["sensor.heat_power"] = 600.0
    return manager, readings


def test_a_pause_blocks_the_release_even_inside_the_minimum_runtime():
    """Released at 18:00, stopped by the controller - 90 min do not hold an idle machine."""
    clock = Clock(at(18, 0))
    manager, readings = fresh_release(clock)
    readings["sensor.heat_power"] = 0.0
    clock.now = at(18, 12)
    manager.adopt_schedules(EVENING)
    clock.now = at(18, 15)
    manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is True
    clock.now = at(18, 18)
    manager.adopt_schedules(PAUSE)
    assert heating(manager).last_release["released"] is False


def test_without_a_stop_the_minimum_runtime_still_holds():
    clock = Clock(at(18, 0))
    manager, _ = fresh_release(clock)
    for minute in (12, 15):
        clock.now = at(18, minute)
        manager.adopt_schedules(EVENING)
    clock.now = at(18, 18)
    manager.adopt_schedules(PAUSE)
    release = heating(manager).last_release
    assert release["released"] is True
    assert release["reason"] == "holding minimum runtime"


def test_the_compressor_coming_back_ends_the_stop():
    clock = Clock(at(17, 0))
    manager, readings = evening_run(clock)
    stop_at_18_34(manager, readings, clock)
    readings["sensor.heat_power"] = 650.0
    clock.now = at(19, 39)
    manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is False
    record = {r["id"]: r for r in manager.schedulable()}["wp_heizen"]
    assert record["already_running"] is True


def test_hot_water_having_the_compressor_is_no_stop():
    clock = Clock(at(17, 0))
    manager, readings = evening_run(clock)
    readings["sensor.heat_power"] = 0.0
    readings["sensor.tank_power"] = 2800.0
    for minute in (36, 39, 42, 45):
        clock.now = at(18, minute)
        manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is False


def test_the_first_minutes_of_a_release_are_no_stop():
    clock = Clock(at(18, 0))
    manager, readings = make_manager(clock)
    readings["sensor.heat_power"] = 0.0
    manager.run_cycle()
    manager.adopt_schedules(EVENING)
    for minute in (3, 6, 9):
        clock.now = at(18, minute)
        manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is False


def test_the_stop_is_journaled_with_flow_target_and_return():
    clock = Clock(at(17, 0))
    journal = Journal()
    manager, readings = evening_run(clock, journal=journal)
    stop_at_18_34(manager, readings, clock)
    rows = [r for (load, _, r) in journal.decisions if load == "wp_heizen"]
    last = rows[-1]["controller"]
    assert last["stopped"] is True
    assert last["cause"] == CAUSE_FLOW
    assert (last["flow_c"], last["flow_target_c"], last["return_c"]) == (
        31.9,
        28.0,
        28.8,
    )
    assert rows[0]["controller"]["stopped"] is False


def test_switched_off_nothing_changes():
    clock = Clock(at(17, 0))
    manager, readings = evening_run(
        clock, heating=dict(HEATING, detect_controller_stop=False)
    )
    stop_at_18_34(manager, readings, clock)
    assert heating(manager).controller_stopped() is False
    record = {r["id"]: r for r in manager.schedulable()}["wp_heizen"]
    assert record["already_running"] is True


# --- the watch on its own ------------------------------------------------------------


def test_watch_rules():
    watch = ControllerWatch("x")
    start = at(10, 0)
    released_since = start - timedelta(hours=2)
    assert watch.observe(start, True, released_since, 0.0, 50.0) is None
    early = start + timedelta(seconds=CONFIRM_SECONDS - 10)
    assert watch.observe(early, True, released_since, 0.0, 50.0) is None
    late = start + timedelta(seconds=CONFIRM_SECONDS)
    assert watch.observe(late, True, released_since, 0.0, 50.0) == EVENT_STOPPED
    assert watch.cause == CAUSE_UNKNOWN  # no temperatures known
    # A missing reading changes nothing.
    assert (
        watch.observe(late + timedelta(minutes=3), True, released_since, None, 50.0)
        is None
    )
    assert watch.stopped is True
    assert watch.observe(
        late + timedelta(minutes=6), True, released_since, 400.0, 50.0
    ) == (EVENT_RESUMED)
    assert watch.stopped is False
    # Blocked: whatever the meter says, nothing is stopped.
    watch.observe(late + timedelta(minutes=9), False, None, 0.0, 50.0)
    watch.observe(late + timedelta(minutes=15), False, None, 0.0, 50.0)
    assert watch.stopped is False
    # Inside the grace of a fresh release the meter may read nothing.
    fresh = late + timedelta(minutes=20)
    watch.observe(fresh + timedelta(minutes=3), True, fresh, 0.0, 50.0)
    watch.observe(
        fresh + timedelta(seconds=START_GRACE_SECONDS - 30), True, fresh, 0.0, 50.0
    )
    assert watch.stopped is False
    assert watch.stops_since(start) == 1


def test_the_rest_after_hot_water_is_no_stop():
    """A charge to 00:16, the controller rests, heating back at 00:43 on its own."""
    from src.loads.controller_watch import PARTNER_GRACE_SECONDS

    watch = ControllerWatch("x")
    since = at(0, 3)  # heating released at the hand-over
    watch.observe(at(0, 15), True, since, 0.0, 50.0, partner_busy=True)
    for minute in (18, 21, 24, 30, 40):
        assert watch.observe(at(0, minute), True, since, 0.0, 50.0) is None
    assert watch.stopped is False
    later = at(0, 15) + timedelta(seconds=PARTNER_GRACE_SECONDS)
    watch.observe(later, True, since, 0.0, 50.0)
    assert watch.observe(later + timedelta(minutes=3), True, since, 0.0, 50.0) == (
        EVENT_STOPPED
    )


# --- a bus outage is no stop ---------------------------------------------------------


def outage(readings, *sensors):
    """The bus drops out - its sensors unavailable, the meter template 0 W."""
    readings["sensor.heat_power"] = 0.0
    for sensor in sensors or ("sensor.flow", "sensor.flow_target", "sensor.return"):
        readings[sensor] = "unavailable"


def bus_back(readings, power=1045.0):
    readings.update(
        {
            "sensor.heat_power": power,
            "sensor.flow": 30.2,
            "sensor.flow_target": 29.0,
            "sensor.return": 26.4,
        }
    )


def test_a_bus_outage_is_no_stop():
    """Out for 4 and for 11 minutes: the compressor ran on at 1 kW."""
    clock = Clock(at(17, 0))
    manager, readings = evening_run(clock)
    outage(readings)
    for minute in (36, 39, 42, 45, 48):  # 11 minutes of looks, all blind
        clock.now = at(18, minute)
        manager.adopt_schedules(EVENING)
        assert heating(manager).controller_stopped() is False
    status = heating(manager).controller_watch.status()
    assert set(status["unseen"]) == {
        "sensor.flow",
        "sensor.flow_target",
        "sensor.return",
    }
    record = {r["id"]: r for r in manager.schedulable()}["wp_heizen"]
    assert record["already_running"] is True
    bus_back(readings)
    clock.now = at(18, 51)
    manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is False
    assert heating(manager).controller_watch.status()["unseen"] == []
    assert heating(manager).last_release["released"] is True


def test_one_unreadable_sensor_is_enough_to_wait():
    clock = Clock(at(17, 0))
    manager, readings = evening_run(clock)
    outage(readings, "sensor.return")
    for minute in (36, 39, 42):
        clock.now = at(18, minute)
        manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is False


def test_a_real_stop_needs_two_readable_looks_after_an_outage():
    """An idle look before the outage and one after it do not make a stop together."""
    clock = Clock(at(17, 0))
    manager, readings = evening_run(clock)
    readings["sensor.heat_power"] = 0.0
    clock.now = at(18, 36)
    manager.adopt_schedules(EVENING)  # readable, idle: the first look
    outage(readings)
    clock.now = at(18, 39)
    manager.adopt_schedules(EVENING)  # blind: starts the count over
    readings.update(
        {"sensor.flow": 31.9, "sensor.flow_target": 28.0, "sensor.return": 28.8}
    )
    clock.now = at(18, 42)
    manager.adopt_schedules(EVENING)  # readable, idle: first look again
    assert heating(manager).controller_stopped() is False
    clock.now = at(18, 45)
    manager.adopt_schedules(EVENING)  # second readable idle look: a stop
    load = heating(manager)
    assert load.controller_stopped() is True
    assert load.controller_watch.status()["stopped_since"] == at(18, 42).isoformat()
    assert load.controller_watch.status()["cause"] == CAUSE_FLOW


def test_an_outage_during_a_stop_keeps_it():
    clock = Clock(at(17, 0))
    manager, readings = evening_run(clock)
    stop_at_18_34(manager, readings, clock)
    outage(readings)
    clock.now = at(18, 45)
    manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is True


def test_the_compressor_sensor_overrides_an_idle_meter():
    clock = Clock(at(17, 0))
    manager, readings = evening_run(
        clock, heating=dict(HEATING, compressor_sensor="binary_sensor.compressor")
    )
    readings["binary_sensor.compressor"] = "on"
    readings["sensor.heat_power"] = 0.0  # a meter that fell to 0 W
    for minute in (36, 39, 42):
        clock.now = at(18, minute)
        manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is False
    assert heating(manager).controller_watch.status()["compressor_on"] is True
    readings["binary_sensor.compressor"] = "unavailable"
    for minute in (45, 48):
        clock.now = at(18, minute)
        manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is False
    assert heating(manager).controller_watch.status()["unseen"] == [
        "binary_sensor.compressor"
    ]
    readings["binary_sensor.compressor"] = "off"
    for minute in (51, 54):
        clock.now = at(18, minute)
        manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is True


def test_the_compressor_coming_on_ends_a_stop():
    clock = Clock(at(17, 0))
    manager, readings = evening_run(
        clock, heating=dict(HEATING, compressor_sensor="binary_sensor.compressor")
    )
    readings["binary_sensor.compressor"] = "off"
    stop_at_18_34(manager, readings, clock)
    assert heating(manager).controller_stopped() is True
    readings["binary_sensor.compressor"] = "on"
    clock.now = at(18, 42)
    manager.adopt_schedules(EVENING)
    assert heating(manager).controller_stopped() is False


def test_the_outage_is_journaled():
    clock = Clock(at(17, 0))
    journal = Journal()
    manager, readings = evening_run(clock, journal=journal)
    outage(readings)
    clock.now = at(18, 36)
    manager.adopt_schedules(EVENING)
    rows = [r for (load, _, r) in journal.decisions if load == "wp_heizen"]
    assert rows[-1]["controller"]["stopped"] is False
    assert "sensor.flow" in rows[-1]["controller"]["unseen"]


def test_watch_states():
    from src.loads.controller_watch import compressor_state

    assert compressor_state("on") is True and compressor_state("ON ") is True
    assert compressor_state("off") is False and compressor_state(False) is False
    for raw in (None, "unavailable", "unknown", ""):
        assert compressor_state(raw) is None
