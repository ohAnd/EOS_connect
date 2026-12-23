"""
A gateway that drops out must not teach the model that the heat pump stood still.

The power meter and the heat meter often hang off the same bus. When it drops out, the
power reads 0 W or nothing at all and the heat counter cannot be read, while the
compressor runs on. The counter keeps counting, so the heat of the gap is known once it
is back; the electrical power of the gap is not.
"""

from datetime import datetime, timedelta, timezone

import pytest

from src.loads.models.calibration import ThermalCalibrator
from src.loads.presets import build_model

START = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)


def _sample(minute, power_w, counter=100.0, medium_c=21.0):
    return {
        "timestamp": START + timedelta(minutes=minute),
        "medium_c": medium_c,
        "ambient_c": 5.0,
        "power_w": power_w,
        "heat_counter_kwh": counter,
    }


def test_an_unreadable_power_does_not_end_the_run():
    """Read as 0 W it closed the window, and the next reading opened another."""
    calibrator = ThermalCalibrator(
        volume_m3=20.0, surface_m2=300.0, loss_coefficient=0.3, cop_nominal=4.0
    )
    for minute in range(0, 30, 5):
        calibrator.observe(_sample(minute, None if minute == 15 else 1500.0))
    # pylint: disable=protected-access
    assert len(calibrator._window) == 5
    assert all(entry["power_w"] == 1500.0 for entry in calibrator._window)


HOUSE = {
    "id": "house",
    "type": "space_heating",
    "living_area_m2": 170,
    "power_sensor": "sensor.p",
    "heat_sensor": "sensor.h",
}


def _window_powers(samples):
    model = build_model(dict(HOUSE))
    for sample in samples:
        model.observe(sample)
    # pylint: disable=protected-access
    return [entry["power_w"] for entry in model.calibrator._window]


def test_a_power_beside_a_silent_heat_meter_is_not_believed():
    powers = _window_powers(
        [
            _sample(0, 1500.0),
            _sample(5, 1500.0, 100.4),
            _sample(10, 0.0, None),
            _sample(15, 1500.0, 101.1),
        ]
    )
    assert powers == [1500.0] * 3


def test_a_heat_meter_that_never_read_says_nothing_about_the_power():
    assert (
        _window_powers([_sample(0, 1500.0, None), _sample(5, 1500.0, None)])
        == [1500.0] * 2
    )


def test_a_heat_meter_gone_for_good_does_not_stop_the_learning():
    powers = _window_powers(
        [
            _sample(0, 1500.0),
            _sample(61, 1500.0, None),
            _sample(66, 1500.0, None),
        ]
    )
    assert powers == [1500.0] * 3


@pytest.mark.parametrize(
    "reading, recorded",
    [
        (1500.0, 1500.0),
        ("unavailable", None),
        (None, None),
    ],
)
def test_the_manager_records_what_it_could_not_read_as_unknown(
    make_manager, installation, reading, recorded
):
    installation.sensors.update({"sensor.room": 21.0, "sensor.p": reading})
    manager = make_manager([dict(HOUSE, temp_sensor="sensor.room")])
    item = manager.instance("house")
    seen = []
    item.observe = lambda sample: seen.append(sample) or False
    manager.run_cycle()
    assert seen[0]["power_w"] == recorded


def test_without_a_power_sensor_the_power_is_zero(make_manager, installation):
    installation.sensors["sensor.room"] = 21.0
    entry = {k: v for k, v in HOUSE.items() if k != "power_sensor"}
    manager = make_manager([dict(entry, temp_sensor="sensor.room")])
    seen = []
    manager.instance("house").observe = lambda sample: seen.append(sample) or False
    manager.run_cycle()
    assert seen[0]["power_w"] == 0.0
