"""
Mode 7, "discharge to grid": the battery discharges at the planned power and what
the house does not use goes into the grid (#249).

"Discharge allowed" only ever lets the inverter cover the house. Where the plan
feeds battery energy in, BaseControl now picks mode 7 and the inverter is asked to
discharge at the planned power - an inverter that cannot falls back to allowing
discharge. Neither a Fronius minimum discharge nor a Victron grid setpoint knows
the minimum state of charge EOS Connect plans with, so the floor is kept here.
"""

# pylint: disable=redefined-outer-name,protected-access

import ast
import pathlib
from unittest.mock import MagicMock, patch

import jinja2
import pytest
import pytz

from src.interfaces.base_control import (
    MODE_AVOID_DISCHARGE,
    MODE_CHARGE_FROM_GRID,
    MODE_DISCHARGE_ALLOWED,
    MODE_DISCHARGE_ALLOWED_EVCC_PV,
    MODE_DISCHARGE_TO_GRID,
    MODE_AVOID_DISCHARGE_EVCC_FAST,
    BaseControl,
    mode_uses_dc_charge_limit,
)
from src.interfaces.inverters.null_inverter import NullInverter
from src.interfaces.mqtt_interface import MqttInterface

TZ = pytz.timezone("Europe/Berlin")
CONFIG = {
    "battery": {"max_charge_power_w": 5000},
    "inverter": {"type": "default", "max_grid_charge_rate": 5000, "max_pv_charge_rate": 5000},
}


@pytest.fixture
def control():
    base_control = BaseControl(CONFIG, TZ, 3600)
    yield base_control
    base_control.shutdown()


def _plan(control, ac=0.0, discharge=True, to_grid=0.0, export=None, soc=80, floor=10):
    control.set_current_battery_soc(soc)
    control.set_min_soc_floor(floor)
    control.set_current_ac_charge_demand(ac)
    control.set_current_discharge_allowed(discharge)
    control.set_current_discharge_to_grid_demand(to_grid, export)


# ---------------------------------------------------------------------------
# Which mode
# ---------------------------------------------------------------------------


def test_planned_feed_in_selects_mode_7(control):
    _plan(control, to_grid=0.6, export=0.5)
    assert control.get_current_overall_state_number() == MODE_DISCHARGE_TO_GRID
    assert control.get_current_discharge_to_grid_power() == 3000
    assert control.get_current_grid_export_power() == 2500


def test_without_feed_in_discharge_allowed_stays_mode_2(control):
    _plan(control, to_grid=0.0)
    assert control.get_current_overall_state_number() == MODE_DISCHARGE_ALLOWED


def test_grid_charging_wins(control):
    _plan(control, ac=0.4, to_grid=0.6)
    assert control.get_current_overall_state_number() == MODE_CHARGE_FROM_GRID


def test_feed_in_wins_over_a_blocked_discharge(control):
    # The plan's feed-in slots always allow discharge; the demand decides anyway.
    _plan(control, discharge=False, to_grid=0.6)
    assert control.get_current_overall_state_number() == MODE_DISCHARGE_TO_GRID


@pytest.mark.parametrize(
    "evcc_mode, expected",
    [("pv", MODE_DISCHARGE_ALLOWED_EVCC_PV), ("now", MODE_AVOID_DISCHARGE_EVCC_FAST)],
)
def test_a_charging_car_wins(control, evcc_mode, expected):
    # A forced discharge would read as surplus, and the car would take it.
    control.set_current_evcc_charging_state(True)
    control.set_current_evcc_charging_mode(evcc_mode)
    _plan(control, to_grid=0.6)
    assert control.get_current_overall_state_number() == expected


def test_the_export_share_never_exceeds_the_discharge(control):
    _plan(control, to_grid=0.2, export=0.5)
    assert control.get_current_grid_export_power() == 1000


def test_the_power_is_rounded_to_ten_watts(control):
    _plan(control, to_grid=0.60123)
    assert control.get_current_discharge_to_grid_power() == 3010


def test_a_new_power_is_a_change_for_the_inverter(control):
    _plan(control, to_grid=0.6)
    control.was_overall_state_changed_recently(consume=True)
    control.set_current_discharge_to_grid_demand(0.4)
    assert control.was_overall_state_changed_recently(consume=True)
    assert control.get_current_discharge_to_grid_power() == 2000


# ---------------------------------------------------------------------------
# The state-of-charge floor
# ---------------------------------------------------------------------------


def test_at_the_floor_the_battery_only_covers_the_house(control):
    _plan(control, to_grid=0.6, soc=10, floor=10)
    assert control.get_current_overall_state_number() == MODE_DISCHARGE_ALLOWED


def test_starting_needs_a_margin_above_the_floor(control):
    _plan(control, to_grid=0.6, soc=10.5, floor=10)
    assert control.get_current_overall_state_number() == MODE_DISCHARGE_ALLOWED


def test_once_feeding_in_it_continues_down_to_the_floor(control):
    _plan(control, to_grid=0.6, soc=30, floor=10)
    assert control.get_current_overall_state_number() == MODE_DISCHARGE_TO_GRID
    control.set_current_battery_soc(10.5)
    control.set_current_discharge_to_grid_demand(0.5)  # re-evaluates
    assert control.get_current_overall_state_number() == MODE_DISCHARGE_TO_GRID
    control.set_current_battery_soc(10)
    control.set_current_discharge_to_grid_demand(0.4)
    assert control.get_current_overall_state_number() == MODE_DISCHARGE_ALLOWED


def test_a_blocked_discharge_at_the_floor_stays_blocked(control):
    _plan(control, discharge=False, to_grid=0.6, soc=10, floor=10)
    assert control.get_current_overall_state_number() == MODE_AVOID_DISCHARGE


def test_an_unknown_floor_does_not_block(control):
    control.set_current_battery_soc(50)
    control.set_current_discharge_allowed(True)
    control.set_current_discharge_to_grid_demand(0.6)
    assert control.get_current_overall_state_number() == MODE_DISCHARGE_TO_GRID


# ---------------------------------------------------------------------------
# What mode 7 means elsewhere
# ---------------------------------------------------------------------------


def test_mode_7_counts_as_discharge_allowed(control):
    _plan(control, to_grid=0.6)
    assert control.get_effective_discharge_allowed() is True


def test_mode_7_does_not_cap_pv_charging():
    # The battery is discharging; a PV charge rule would only be noise on Fronius.
    assert mode_uses_dc_charge_limit(MODE_DISCHARGE_TO_GRID) is False


def test_an_inverter_that_cannot_force_a_discharge_allows_discharge():
    inverter = NullInverter({"type": "default"})
    inverter.set_mode_allow_discharge = MagicMock(return_value=True)
    assert inverter.supports_force_discharge is False
    assert inverter.set_mode_force_discharge(3000, 2500) is True
    inverter.set_mode_allow_discharge.assert_called_once_with()


# ---------------------------------------------------------------------------
# MQTT and the dispatch
# ---------------------------------------------------------------------------


def _state_select():
    with patch("src.interfaces.mqtt_interface.mqtt.Client", MagicMock()):
        interface = MqttInterface({"enabled": True})
    return interface.topics_publish


def test_mqtt_shows_mode_7_and_publishes_the_demand():
    topics = _state_select()
    select = topics["control/overall_state"]
    env = jinja2.Environment()
    assert env.from_string(select["value_template"]).render(value="7") == "Discharge to Grid"
    assert "Discharge to Grid" in select["options"]
    # Choosing the label sets the override (needs a capable inverter, see C7 tests).
    assert env.from_string(select["command_template"]).render(value="Discharge to Grid") == "7"
    demand = topics["control/eos_discharge_to_grid_demand"]
    assert demand["unit"] == "W" and demand["device_class"] == "power"


SOURCE = ast.parse(pathlib.Path("src/eos_connect.py").read_text(encoding="utf-8"))


def _function(name):
    return next(
        node for node in ast.walk(SOURCE)
        if isinstance(node, ast.FunctionDef) and node.name == name
    )


def test_mode_7_asks_the_inverter_to_force_a_discharge():
    dispatch = ast.unparse(_function("change_control_state"))
    branch = dispatch[dispatch.index("current_overall_state == 7"):]
    branch = branch[: branch.index("elif current_overall_state < 0")]
    assert "inverter_interface.set_mode_force_discharge(" in branch
    assert "set_external_battery_mode('discharge_allowed')" in branch


def test_the_control_data_carry_the_feed_in_to_base_control():
    setting = ast.unparse(_function("setting_control_data"))
    assert "set_current_discharge_to_grid_demand(" in setting
    assert "set_min_soc_floor(" in setting
    # The floor and the state of charge are set before the demand that reads them.
    assert setting.index("set_min_soc_floor(") < setting.index(
        "set_current_discharge_to_grid_demand("
    )



# ---------------------------------------------------------------------------
# The manual override
# ---------------------------------------------------------------------------


def test_an_override_discharges_at_its_own_power(control):
    _plan(control, to_grid=0.2, export=0.1)
    control.set_override_duration(30)
    control.set_override_discharge_rate(2.5)
    control.set_mode_override(MODE_DISCHARGE_TO_GRID)
    assert control.get_current_overall_state_number() == MODE_DISCHARGE_TO_GRID
    assert control.get_current_discharge_to_grid_power() == 2500
    assert control.get_current_grid_export_power() == 2500


def test_the_plan_keeps_its_power_for_after_the_override(control):
    _plan(control, to_grid=0.2, export=0.1)
    control.set_override_duration(30)
    control.set_override_discharge_rate(2.5)
    control.set_mode_override(MODE_DISCHARGE_TO_GRID)
    control.set_current_discharge_to_grid_demand(0.4, 0.3)  # a new plan meanwhile
    assert control.get_current_discharge_to_grid_power() == 2500
    control.clear_mode_override()
    assert control.get_current_discharge_to_grid_power() == 2000
    assert control.get_current_grid_export_power() == 1500


def test_reaching_the_floor_ends_the_override(control):
    _plan(control, to_grid=0.0, soc=30, floor=10)
    control.set_override_duration(30)
    control.set_override_discharge_rate(2.0)
    control.set_mode_override(MODE_DISCHARGE_TO_GRID)
    assert control.get_override_active_and_endtime()[0] is True
    control.set_current_battery_soc(10)
    control.set_current_discharge_allowed(False)  # re-evaluates
    assert control.get_override_active_and_endtime()[0] is False
    assert control.get_current_overall_state_number() == MODE_AVOID_DISCHARGE


def test_mqtt_offers_the_override_power():
    topics = _state_select()
    power = topics["control/override_discharge_power"]
    assert power["command_topic"] == "control/override_discharge_power/set"
    assert power["unit"] == "W"


def test_the_mqtt_override_needs_a_capable_inverter():
    callback = ast.unparse(_function("mqtt_control_callback"))
    assert "supports_force_discharge" in callback
    assert "set_override_discharge_rate(" in callback


def test_a_quarter_hour_share_is_turned_into_watts():
    # 0.25 is a full-power quarter hour (slot energy against an hour at the
    # limit, as for ac_charge): the inverter must be told 5000 W, not 1250 W.
    base_control = BaseControl(CONFIG, TZ, 900)
    try:
        base_control.set_current_battery_soc(80)
        base_control.set_current_discharge_allowed(True)
        base_control.set_current_discharge_to_grid_demand(0.25, 0.2)
        assert base_control.get_current_discharge_to_grid_power() == 5000
        assert base_control.get_current_grid_export_power() == 4000
    finally:
        base_control.shutdown()
