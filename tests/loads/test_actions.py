"""
The Home Assistant service calls of a managed load.

What the automations they replace did, in one place: raise the thermostat with the
planned power, take the mode back once the tank has finished, give the appliance back when
nobody is deciding, and get a call through to an appliance whose gateway was away.
"""

import json

import pytest

from src.loads.actions import (
    RUN_OVER_SECONDS,
    RUN_WAIT_MAX_SECONDS,
    TICK_SECONDS,
    LoadActions,
    parse_setpoint_steps,
    setpoint_at,
    setpoint_steps_error,
)
from src.loads.instance import REASON_PV_BOOST

THERMOSTAT = "number.thermostat"
MODE = "select.mode"


def _set_temperature(value):
    return {
        "service": "number.set_value",
        "entity_id": THERMOSTAT,
        "data": {"value": value},
    }


def _set_mode(option):
    return {
        "service": "select.select_option",
        "entity_id": MODE,
        "data": {"option": option},
    }


HEATING = {
    "id": "house",
    "type": "space_heating",
    "temp_sensor": "sensor.room",
    "power_sensor": "sensor.power",
    "target_temp": 21.5,
    "deadband_k": 0.5,
    "living_area_m2": 150,
    "rated_power_w": 2800.0,
    "on_release": [_set_temperature("{{ setpoint }}"), _set_mode("manual")],
    "on_block": json.dumps([_set_temperature(19)]),
    "on_handback": [_set_mode("auto")],
    "setpoint_steps": "0:22, 900:22.5, 1500:23",
    "actions_repeat_minutes": 30,
}


class House:
    """A manager with one load whose release and planned power the test dictates."""

    def __init__(self, make_manager, installation, entry):
        self.sent = []
        self.accept = True
        self.seconds = 0.0
        self.installation = installation
        installation.sensors.update(
            {
                "sensor.room": 21.0,
                "sensor.power": 0.0,
                THERMOSTAT: "22.0",
                MODE: "manual",
                "button.start": "unknown",
                "switch.plug": "on",
            }
        )
        self.manager = make_manager([entry])
        self.manager.sources.run_service_calls = self._run
        self.manager.actions = LoadActions(self.manager, clock=lambda: self.seconds)
        self.manager.run_cycle()
        self.item = self.manager.instance(entry["id"])
        self.power = 0.0
        self.manager.planned_power_now_w = lambda _item: self.power

    def _run(self, steps, variables):
        self.sent.append((steps, variables))
        return self.accept

    def release(self, released, power=0.0):
        self.item.last_release = {"released": released, "reason": "test"}
        self.power = power

    def tick(self, seconds=TICK_SECONDS):
        """One look of the thread, and what it sent."""
        self.seconds += seconds
        self.sent.clear()
        self.manager.actions.tick()
        return [variables for _, variables in self.sent]

    def last_steps(self):
        return self.sent[-1][0]


@pytest.fixture(name="house")
def house_fixture(make_manager, installation):
    return House(make_manager, installation, HEATING)


# -- the setpoint steps ------------------------------------------------------------------


def test_the_highest_step_the_power_reaches_applies():
    steps = parse_setpoint_steps("900:22.5, 0:22, 1500 W:23")
    assert [setpoint_at(steps, power) for power in (0, 899, 900, 1499, 1500, 2800)] == [
        22.0,
        22.0,
        22.5,
        22.5,
        23.0,
        23.0,
    ]


def test_below_the_first_step_the_first_one_applies():
    assert setpoint_at(parse_setpoint_steps("500:22"), 100) == 22.0
    assert setpoint_at([], 100) is None


@pytest.mark.parametrize("text", ["900", "900:warm", "900:22, 900:23"])
def test_steps_that_cannot_be_read_are_named(text):
    assert setpoint_steps_error(text)


def test_no_steps_are_fine():
    assert setpoint_steps_error("") == ""


# -- release and block -------------------------------------------------------------------


def test_a_release_sends_the_setpoint_of_the_planned_power(house):
    house.release(True, 1600)
    assert house.tick() == [{"power": 1600, "setpoint": 23.0, "target_temp": 21.5}]
    assert house.last_steps() == HEATING["on_release"]


def test_an_unchanged_release_sends_nothing_more(house):
    house.release(True, 1600)
    house.tick()
    assert house.tick() == []


def test_a_new_step_is_sent_and_a_wobble_on_its_edge_is_not(house):
    house.release(True, 1000)
    house.tick()
    house.power = 1550
    assert [v["setpoint"] for v in house.tick()] == [23.0]
    house.power = 1480
    assert house.tick() == []
    house.power = 1400
    assert [v["setpoint"] for v in house.tick()] == [22.5]


def test_a_run_that_only_finishes_keeps_its_setpoint(house):
    """A minimum runtime holds the release past the plan: there is no power to go by."""
    house.release(True, 1600)
    house.tick()
    house.power = 0.0
    assert house.tick() == []
    assert house.manager.actions.status(house.item)["setpoint"] == 23.0


def test_a_pv_boost_raises_the_target_it_is_heated_to(make_manager, installation):
    entry = dict(
        HEATING,
        pv_boost_temp_c=23.0,
        on_release=[_set_temperature("{{ target_temp }}")],
    )
    house = House(make_manager, installation, entry)
    house.release(True, 1000)
    assert house.tick()[0]["target_temp"] == 21.5
    house.item.last_release["reason"] = REASON_PV_BOOST
    assert house.tick()[0]["target_temp"] == 23.0


def test_a_block_sends_its_own_calls(house):
    house.release(True, 1000)
    house.tick()
    house.release(False)
    house.tick()
    assert house.last_steps() == [_set_temperature(19)]


def test_a_load_without_calls_is_left_alone(make_manager, installation):
    plain = {k: v for k, v in HEATING.items() if not k.startswith("on_")}
    house = House(make_manager, installation, plain)
    house.release(True, 1000)
    assert house.tick() == []
    assert "actions" not in house.manager.status()["loads"][0]


# -- repeating, failing and entities that are away ---------------------------------------


def test_the_calls_are_repeated_in_case_a_setting_got_lost(house):
    house.release(True, 1000)
    house.tick()
    assert house.tick(29 * 60) == []
    assert len(house.tick()) == 1


def test_a_failed_call_is_tried_again_at_the_next_look(house):
    house.accept = False
    house.release(True, 1000)
    assert len(house.tick()) == 1
    assert house.manager.actions.status(house.item)["failed"] is True
    house.accept = True
    assert len(house.tick()) == 1
    assert house.tick() == []


def test_a_call_waits_for_an_entity_that_is_away(house):
    """Home Assistant accepts the call and drops it, so sending it proves nothing."""
    house.installation.sensors[MODE] = "unavailable"
    house.release(True, 1000)
    assert house.tick() == []
    assert house.manager.actions.status(house.item)["unavailable"] is True
    house.installation.sensors[MODE] = "auto"
    assert len(house.tick()) == 1


def test_home_assistant_going_away_is_waited_out(house, caplog):
    """Its entities cannot be read then. That is one line in the log, not a traceback
    a minute."""
    read = house.manager.sources.read_sensor

    def _gone(_name):
        raise ConnectionError("no route to host")

    house.release(True, 1000)
    house.manager.sources.read_sensor = _gone
    with caplog.at_level("WARNING"):
        assert house.tick() == [] and house.tick() == []
    assert len(caplog.records) == 1 and "cannot be read" in caplog.text
    house.manager.sources.read_sensor = read
    assert len(house.tick()) == 1


def test_an_entity_that_comes_back_is_told_again(house):
    house.release(True, 1000)
    house.tick()
    house.installation.sensors[THERMOSTAT] = "unavailable"
    assert house.tick() == []
    house.installation.sensors[THERMOSTAT] = "20.0"
    assert len(house.tick()) == 1


# -- calls that must run once ------------------------------------------------------------

DISHWASHER = {
    "id": "dishwasher",
    "type": "external_contingent",
    "power_sensor": "sensor.power",
    "on_release": [{"service": "button.press", "entity_id": "button.start"}],
}


def test_a_start_button_is_pressed_once(make_manager, installation):
    house = House(make_manager, installation, DISHWASHER)
    house.release(True, 2000)
    assert len(house.tick()) == 1
    installation.sensors["button.start"] = "unavailable"
    house.tick()
    installation.sensors["button.start"] = "2026-06-01T06:30:00"
    assert house.tick(3600) == []


def test_a_restart_during_the_run_does_not_press_it_again(make_manager, installation):
    house = House(make_manager, installation, DISHWASHER)
    installation.sensors["sensor.power"] = 1900.0
    house.release(True, 2000)
    assert house.tick() == []


def test_a_restart_during_the_run_keeps_the_power_deadband(make_manager, installation):
    """A run taken over after a restart counts as sent at its power, deadband included."""
    entry = dict(
        HEATING, actions_repeat_minutes=0, on_release=[_set_temperature("{{ power }}")]
    )
    house = House(make_manager, installation, entry)
    installation.sensors["sensor.power"] = 2000.0
    house.release(True, 1000.0)
    assert house.tick() == []
    house.release(True, 1040.0)
    assert house.tick() == [], "within the deadband"
    house.release(True, 1500.0)
    assert len(house.tick()) == 1, "beyond it"


def _pushed(house, wh=950.0):
    house.manager.push("dishwasher", {"total_wh": wh, "ttl_minutes": 1440})


def test_a_plan_that_moves_the_rest_does_not_press_it_again(make_manager, installation):
    """
    The budget pushed for a program does not shrink while it runs. The plan goes on
    placing it, and the slots it finds next are not a second program.
    """
    house = House(make_manager, installation, DISHWASHER)
    _pushed(house)
    house.release(True, 2000)
    assert len(house.tick()) == 1
    installation.sensors["sensor.power"] = 1900.0
    house.tick()
    house.release(False)
    house.tick()
    house.release(True, 2000)
    assert house.tick() == [], "still running"
    house.release(False)
    house.tick()
    installation.sensors["sensor.power"] = 0.0
    house.release(True, 2000)
    assert house.tick() == [], "finished"

    house.release(False)
    house.tick()
    _pushed(house)
    house.release(True, 2000)
    assert len(house.tick()) == 1, "loaded again"


def test_an_appliance_that_was_switched_off_is_switched_on_again(
    make_manager, installation
):
    entry = dict(
        DISHWASHER,
        on_release=[{"service": "switch.turn_on", "entity_id": "switch.plug"}],
        on_block=[{"service": "switch.turn_off", "entity_id": "switch.plug"}],
    )
    house = House(make_manager, installation, entry)
    _pushed(house)
    installation.sensors["sensor.power"] = 1900.0
    house.release(False)
    assert len(house.tick()) == 1
    house.release(True, 2000)
    assert len(house.tick()) == 1


def test_a_setpoint_nobody_configured_is_not_sent(make_manager, installation):
    """Home Assistant would be handed a null, every minute."""
    house = House(make_manager, installation, dict(HEATING, setpoint_steps=""))
    house.release(True, 1000)
    assert house.tick() == []
    assert house.manager.actions.status(house.item)["failed"] is True


# -- waiting for the appliance to finish -------------------------------------------------


@pytest.fixture(name="tank")
def tank_fixture(make_manager, installation):
    tank = House(
        make_manager,
        installation,
        {
            "id": "tank",
            "type": "hot_water_tank",
            "temp_sensor": "sensor.room",
            "power_sensor": "sensor.power",
            "target_temp": 52.0,
            "on_release": [_set_mode("eco+")],
            "on_block": [_set_mode("auto")],
            "block_waits_for_run": True,
        },
    )
    tank.release(True, 2000)
    tank.tick()
    installation.sensors["sensor.power"] = 2000.0
    tank.release(False)
    return tank


def test_the_block_waits_until_the_appliance_has_finished(tank):
    assert tank.tick() == []
    assert tank.manager.actions.status(tank.item)["waiting_for_run"] is True
    tank.installation.sensors["sensor.power"] = 3.0
    assert tank.tick() == []
    assert tank.tick(RUN_OVER_SECONDS - 60) == []
    assert len(tank.tick()) == 1
    assert tank.last_steps() == [_set_mode("auto")]


def test_a_pause_of_the_compressor_is_not_the_end(tank):
    tank.installation.sensors["sensor.power"] = 3.0
    tank.tick()
    tank.installation.sensors["sensor.power"] = 2000.0
    tank.tick(RUN_OVER_SECONDS)
    tank.installation.sensors["sensor.power"] = 3.0
    assert tank.tick() == []


def test_a_dead_power_sensor_does_not_keep_it_switched_on(tank):
    tank.installation.sensors["sensor.power"] = "unavailable"
    tank.tick()
    assert tank.tick(RUN_WAIT_MAX_SECONDS - 60) == []
    assert len(tank.tick()) == 1


def test_a_new_release_ends_the_wait(tank):
    tank.tick()
    tank.release(True, 2000)
    assert tank.tick() == []
    assert tank.manager.actions.status(tank.item)["waiting_for_run"] is False


# -- handing back ------------------------------------------------------------------------


def test_a_load_switched_off_is_handed_back(house):
    house.release(True, 1000)
    house.tick()
    house.item.enabled = False
    house.tick()
    assert house.last_steps() == [_set_mode("auto")]
    assert house.tick(3600) == [], "its owner may have set it by hand since"


def test_a_load_that_was_never_taken_over_is_not_handed_back(house):
    house.item.enabled = False
    assert house.tick() == []


def test_without_a_temperature_the_appliance_decides_for_itself(house):
    house.release(True, 1000)
    house.tick()
    house.installation.sensors["sensor.room"] = "unavailable"
    # Past the time the last reading may stand in for.
    house.item.model._temperature.value = None  # pylint: disable=protected-access
    house.manager.run_cycle()
    house.tick()
    assert house.last_steps() == [_set_mode("auto")]


def test_one_load_failing_does_not_stop_the_next(make_manager, installation):
    second = dict(HEATING, id="second", priority=200)
    house = House(make_manager, installation, HEATING)
    house.manager = make_manager([HEATING, second])
    house.manager.sources.run_service_calls = (
        house._run
    )  # pylint: disable=protected-access
    house.manager.actions = LoadActions(house.manager, clock=lambda: house.seconds)
    house.manager.run_cycle()
    broken = house.manager.instance("house")
    broken.config = None
    assert len(house.tick()) == 1


def test_the_thread_only_starts_where_calls_can_be_run(make_manager):
    manager = make_manager([HEATING])
    manager.actions.start()
    assert manager.actions._thread is None  # pylint: disable=protected-access


def test_the_thread_sends_on_wake_and_ends_on_shutdown(house):
    house.release(True, 1000)
    house.manager.actions.start()
    house.manager.actions.wake()
    for _ in range(200):
        if house.sent:
            break
        house.manager._stop.wait(0.01)  # pylint: disable=protected-access
    house.manager.actions.shutdown()
    assert len(house.sent) == 1
