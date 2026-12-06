"""
Validation of a manual mode override (``POST /controls/mode_override``).

The route's checks were written with ``and`` where they needed ``or``: every mode,
a duration of 0 and any charge power got through.
"""

import pytest

from src.interfaces.override_request import parse_duration, validate_mode_override


def _request(**overrides):
    data = {"mode": 1, "duration": "02:00", "grid_charge_power": 0.5}
    data.update(overrides)
    return data


@pytest.mark.parametrize("mode", [0, 1, 2, 4, 5, -2])
def test_the_overridable_modes_pass(mode):
    override, error = validate_mode_override(_request(mode=mode, grid_charge_power=2.0))
    assert error is None
    assert override["mode"] == mode


@pytest.mark.parametrize("mode", [-1, 3, 6, 99])
def test_other_modes_are_refused(mode):
    assert validate_mode_override(_request(mode=mode)) == (None, "Invalid mode value")


@pytest.mark.parametrize("duration", ["00:00", "12:01", "24:00"])
def test_a_duration_outside_one_minute_to_twelve_hours_is_refused(duration):
    override, error = validate_mode_override(_request(duration=duration))
    assert override is None
    assert error.startswith("Duration")


def test_back_to_auto_needs_no_duration():
    override, error = validate_mode_override(_request(mode=-2, duration="00:00"))
    assert error is None
    assert override == {
        "mode": -2,
        "duration": 0,
        "grid_charge_power": 0.5,
        "discharge_power": 0.0,
    }


def test_twelve_hours_is_the_longest_override():
    override, _ = validate_mode_override(_request(duration="12:00"))
    assert override["duration"] == 720


def test_charging_from_the_grid_needs_a_power():
    _, error = validate_mode_override(_request(mode=0, grid_charge_power=0))
    assert error == "Grid charge power must be greater than 0"


def test_the_power_is_not_checked_against_a_limit():
    # The dialog offers up to the battery's power; the inverter's grid charge
    # limit caps it when it is applied (change_control_state).
    override, error = validate_mode_override(_request(mode=0, grid_charge_power=11.0))
    assert error is None
    assert override["grid_charge_power"] == 11.0


def test_other_modes_ignore_the_power_but_refuse_a_negative_one():
    assert validate_mode_override(_request(mode=1, grid_charge_power=0))[1] is None
    assert validate_mode_override(_request(mode=1, grid_charge_power=-1))[1] == (
        "Grid charge power must not be negative"
    )


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {"mode": 1, "duration": "02:00"},
        _request(mode="x"),
        _request(duration="2h"),
        _request(duration="01:75"),
        _request(grid_charge_power="lots"),
        _request(grid_charge_power=float("nan")),
    ],
)
def test_malformed_requests_are_refused(data):
    override, error = validate_mode_override(data)
    assert override is None
    assert error


def test_parse_duration():
    assert parse_duration("00:30") == 30
    assert parse_duration("1:05") == 65
    with pytest.raises(ValueError):
        parse_duration("01:60")


# ---------------------------------------------------------------------------
# Discharging into the grid (mode 7, #249)
# ---------------------------------------------------------------------------


def test_discharging_into_the_grid_takes_its_power():
    override, error = validate_mode_override(
        _request(mode=7, discharge_power=2.5), supports_force_discharge=True
    )
    assert error is None
    assert override["mode"] == 7
    assert override["discharge_power"] == 2.5


def test_discharging_into_the_grid_needs_an_inverter_that_can():
    _, error = validate_mode_override(
        _request(mode=7, discharge_power=2.5), supports_force_discharge=False
    )
    assert error == "This inverter cannot discharge the battery into the grid"


@pytest.mark.parametrize("power", [None, 0, -1, float("nan")])
def test_discharging_into_the_grid_needs_a_power(power):
    data = _request(mode=7)
    if power is not None:
        data["discharge_power"] = power
    _, error = validate_mode_override(data, supports_force_discharge=True)
    assert error == "Discharge power must be greater than 0"


def test_other_modes_ignore_the_discharge_power():
    override, error = validate_mode_override(_request(mode=2, discharge_power=-3))
    assert error is None
    assert override["mode"] == 2
