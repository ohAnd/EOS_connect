"""
The COP line is held to what the heat meter counted in total.

The windows it is fitted from are the calm stretches of a run; a defrost takes heat back
between them. The meter's total over a week cannot miss that.
"""

from datetime import datetime, timedelta, timezone

import pytest

from src.loads.models.calibration import (
    BALANCE_FACTOR_MIN,
    BALANCE_MIN_HOURS,
    ThermalCalibrator,
)

START = datetime(2026, 11, 10, tzinfo=timezone.utc)
POWER_W = 1000.0


def _calibrator():
    return ThermalCalibrator(
        volume_m3=20.0,
        surface_m2=300.0,
        loss_coefficient=0.3,
        cop_nominal=4.0,
        heat_balance=True,
    )


def _run(calibrator, hours, cop, start=START, step_min=5, counter=100.0):
    """A run of *hours* at 1 kW whose heat meter counts *cop* times that."""
    for index in range(int(hours * 60 / step_min) + 1):
        calibrator.observe(
            {
                "timestamp": start + timedelta(minutes=index * step_min),
                "medium_c": 21.0,
                "ambient_c": 5.0,
                "power_w": POWER_W,
                "heat_counter_kwh": counter + cop * index * step_min / 60.0,
            },
            refit=False,
        )


def _factor(calibrator, line_cop=4.0):
    return calibrator._balance_factor(line_cop, 0.0)  # pylint: disable=protected-access


def test_the_line_is_scaled_to_the_heat_that_was_counted():
    calibrator = _calibrator()
    _run(calibrator, 24, cop=3.6)
    assert _factor(calibrator) == pytest.approx(0.9, abs=0.005)
    assert calibrator.cop_balance["reason"] == "applied"
    assert calibrator.cop_balance["measured_cop"] == pytest.approx(3.6, abs=0.02)


def test_a_line_that_is_right_stays():
    calibrator = _calibrator()
    _run(calibrator, 24, cop=4.0)
    assert _factor(calibrator) == pytest.approx(1.0, abs=0.005)


def test_a_few_hours_are_not_enough():
    calibrator = _calibrator()
    _run(calibrator, BALANCE_MIN_HOURS - 2, cop=3.0)
    assert _factor(calibrator) == 1.0
    assert calibrator.cop_balance["reason"] == "too little steady running yet"


def test_the_factor_is_bounded():
    calibrator = _calibrator()
    _run(calibrator, 24, cop=1.0)
    assert _factor(calibrator) == BALANCE_FACTOR_MIN
    assert calibrator.cop_balance["reason"] == "applied, limited"


def test_the_first_half_hour_of_a_run_is_left_out():
    """The plan prices a start on its own; counted here it would be paid twice."""
    calibrator = _calibrator()
    for day in range(30):
        _run(calibrator, 0.5, cop=0.0, start=START + timedelta(hours=2 * day))
    assert _factor(calibrator) == 1.0
    assert calibrator.cop_balance is None


def test_only_the_last_week_counts():
    calibrator = _calibrator()
    _run(calibrator, 24, cop=2.0)
    _run(calibrator, 24, cop=4.0, start=START + timedelta(days=9), counter=500.0)
    assert _factor(calibrator) == pytest.approx(1.0, abs=0.005)


def test_without_the_balance_nothing_is_collected():
    calibrator = ThermalCalibrator(
        volume_m3=20.0, surface_m2=300.0, loss_coefficient=0.3, cop_nominal=4.0
    )
    _run(calibrator, 24, cop=2.0)
    assert _factor(calibrator) == 1.0
    assert "cop_balance" not in calibrator.state()
