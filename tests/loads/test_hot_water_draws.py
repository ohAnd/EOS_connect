"""
Hot water drawn from a tank: recognised, kept out of the loss fit, and planned for.

What these defend is the behaviour that motivated it. A tank's model knew its insulation
and its heater and not its tap, so a shower - a kilowatt-hour in ten minutes - had to go
somewhere in the fit. It went into a solar gain, which cancelled the tank's demand on a
sunny day (#440), and without that into the loss coefficient, spread evenly over a day
in which it is anything but.

The tank below is simulated the way a real one records: a thermostat cycling a 2 kW
element, a sensor read to a tenth of a kelvin every five minutes, a shower in the
morning and the dishes at night.
"""

import math
from datetime import datetime, timedelta, timezone

import pytest

from src.loads.models.base import DemandContext
from src.loads.models.calibration import ThermalCalibrator
from src.loads.models.draw_habit import DrawHabit
from src.loads.models.thermal_physics import WH_PER_M3_PER_K
from src.loads.presets import THERMAL_TYPES, TYPE_HOT_WATER_TANK, build_model

VOLUME = 0.3
SURFACE = 3.5
TRUE_K = 1.5
AMBIENT = 18.0
HEATER_W = 2000.0
T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)

# (hour, minute, minutes long, thermal Wh): a shower at seven, the dishes at half past
# seven in the evening.
DRAWS = ((7, 0, 10, 1100.0), (19, 30, 15, 1500.0))


def _drawing(moment, draws):
    """Thermal watts drawn at this moment."""
    minute_of_day = moment.hour * 60 + moment.minute
    for hour, minute, length, energy in draws:
        start = hour * 60 + minute
        if start <= minute_of_day < start + length:
            return energy / (length / 60.0)
    return 0.0


def _simulate_tank(days=10, draws=DRAWS, settling_k=0.0, step_minutes=5,
                   heat_hours=None):
    """
    Roll a tank forward and emit what an install records.

    By default its own thermostat holds it between 47 and 50 C, so a draw often starts
    the heater. *heat_hours* lets it heat only in those hours of the day instead, up to
    50 C - a plan that releases it at night, where a draw is never answered at once.

    *settling_k* is how far the sensor reads above the tank's mean as the heater stops,
    decaying over half an hour: the layers mixing after a charge, which a single sensor
    sees as a fall with no tap open.
    """
    capacity = WH_PER_M3_PER_K * VOLUME
    step_h = step_minutes / 60.0
    moment, temp, heating = T0, 48.0, False
    since_stop_h = None
    samples = []
    for _ in range(int(days * 24 / step_h)):
        if heat_hours is not None:
            if moment.hour in heat_hours and temp < 50.0:
                heating = True
            elif heating and (temp >= 50.0 or moment.hour not in heat_hours):
                heating = False
                since_stop_h = 0.0
        elif temp < 47.0:
            heating = True
        elif temp >= 50.0 and heating:
            heating = False
            since_stop_h = 0.0
        artefact = 0.0
        if since_stop_h is not None:
            artefact = settling_k * math.exp(-since_stop_h / 0.5)
        samples.append({
            "timestamp": moment,
            "medium_c": round(temp + artefact, 1),
            "ambient_c": AMBIENT,
            "power_w": HEATER_W if heating else 0.0,
            "solar_w": 0.0,
        })
        loss_w = TRUE_K * SURFACE * (temp - AMBIENT)
        heat_w = HEATER_W if heating else 0.0
        temp += (heat_w - loss_w - _drawing(moment, draws)) * step_h / capacity
        if since_stop_h is not None:
            since_stop_h += step_h
        moment += timedelta(minutes=step_minutes)
    return samples


def _tank_calibrator(learn_draws=True):
    """A guess three times too lossy, as a user's would be, and a heating element."""
    return ThermalCalibrator(VOLUME, SURFACE, 4.5, 1.0, learn_draws=learn_draws)


# --- the calibration -------------------------------------------------------------------

def test_the_draws_stay_out_of_the_fit():
    """
    The point of it: the insulation and the heater are measured as themselves again.

    Where a draw lands depends on what the heater does about it. A tank on its own
    thermostat answers it at once, and the draw was read as a heater delivering less.
    """
    blind = _tank_calibrator(learn_draws=False)
    blind.observe_series(_simulate_tank())
    seeing = _tank_calibrator()
    seeing.observe_series(_simulate_tank())

    assert seeing.loss_coefficient == pytest.approx(TRUE_K, rel=0.15)
    assert seeing.cop_nominal == pytest.approx(1.0, rel=0.05)
    assert blind.cop_nominal < 0.9, "the draws used to land here"


def test_a_tank_heated_only_at_night_measures_its_insulation():
    """
    Heated by a plan rather than its thermostat, a draw is never answered at once and
    the tank simply falls - into the loss coefficient, which is where #440 left it.
    """
    blind = _tank_calibrator(learn_draws=False)
    blind.observe_series(_simulate_tank(heat_hours=(1, 2, 3)))
    seeing = _tank_calibrator()
    seeing.observe_series(_simulate_tank(heat_hours=(1, 2, 3)))

    assert seeing.loss_coefficient == pytest.approx(TRUE_K, rel=0.15)
    assert blind.loss_coefficient > 2 * TRUE_K, "the draws used to land here"
    assert seeing.draws.mean_w(7) == pytest.approx(1100.0, rel=0.15)
    assert seeing.draws.mean_w(19) == pytest.approx(1500.0, rel=0.15)


def test_the_draws_are_learned_at_the_hour_they_happen():
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank())

    assert cal.draws.mean_w(7) == pytest.approx(1100.0, rel=0.25)
    assert cal.draws.mean_w(19) == pytest.approx(1500.0, rel=0.25)
    assert cal.draws.mean_w(3) == pytest.approx(0.0, abs=50.0)
    assert cal.draws.kwh_per_day() == pytest.approx(2.6, rel=0.25)


def test_a_tank_nobody_draws_from_learns_no_draws():
    """Cooling and heating alone must never read as a tap: that would understate it."""
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank(draws=()))

    assert cal.draws.kwh_per_day() == pytest.approx(0.0, abs=0.05)
    assert cal.loss_coefficient == pytest.approx(TRUE_K, rel=0.3)


def test_the_layers_settling_after_a_charge_are_not_a_draw():
    """A sensor reading a kelvin high as the heater stops falls with no tap open."""
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank(draws=(), settling_k=1.0))

    assert cal.draws.kwh_per_day() == pytest.approx(0.0, abs=0.05)


def test_a_store_without_a_tap_reports_no_draws():
    cal = ThermalCalibrator(VOLUME, SURFACE, 4.5, 1.0)
    cal.observe_series(_simulate_tank())

    assert cal.learn_draws is False
    assert cal.state()["draws"] is None


def test_the_state_carries_the_learned_habit():
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank())
    draws = cal.draws.state()

    assert cal.state()["draws"] == draws
    assert draws["hours_known"] == 24
    assert draws["kwh_per_day"] == pytest.approx(2.6, rel=0.25)
    assert len(draws["mean_w_by_hour"]) == 24


# --- the habit ---------------------------------------------------------------------------

def test_an_hour_watched_once_does_not_speak_yet():
    habit = DrawHabit()
    habit.observe(T0.replace(hour=7))
    habit.observe(T0.replace(hour=7, minute=50))
    habit.record(T0.replace(hour=7, minute=50), 1000.0)

    assert habit.mean_w(7) is None, "one morning is an event, not a habit"
    assert habit.hours_known() == 0


def test_an_outage_is_not_an_hour_watched():
    habit = DrawHabit()
    habit.observe(T0.replace(hour=1))
    habit.observe(T0.replace(hour=9))

    assert habit.hours_known() == 0


def test_old_mornings_count_for_less():
    """A household that stops showering at seven should see the plan follow."""
    habit = DrawHabit()
    moment = T0
    for day in range(28):
        for minute in range(0, 61, 5):
            habit.observe(moment + timedelta(days=day, hours=7, minutes=minute))
        if day < 14:
            habit.record(moment + timedelta(days=day, hours=7, minutes=55), 1000.0)

    assert habit.mean_w(7) < 300.0


# --- the plan ------------------------------------------------------------------------------

ANCHOR = datetime(2026, 12, 20, tzinfo=timezone.utc)
SLOTS = 48


def _ctx(current_slot=0):
    return DemandContext(
        now=ANCHOR + timedelta(hours=current_slot),
        anchor=ANCHOR,
        slot_count=SLOTS,
        time_frame_base=3600,
        current_slot=current_slot,
        ambient_temp_c=[AMBIENT] * SLOTS,
        price_eur_per_wh=[0.0003] * SLOTS,
        feed_in_eur_per_wh=[0.00008] * SLOTS,
        pv_surplus_wh=[0.0] * SLOTS,
        readings={"temp_sensor": "49.0"},
    )


def _tank(learned=True):
    model = build_model({
        "id": "dhw", "type": TYPE_HOT_WATER_TANK, "temp_sensor": "sensor.dhw",
        "volume_m3": VOLUME, "surface_m2": SURFACE, "heat_loss_w_per_m2_k": TRUE_K,
        "cop_nominal": 1.0, "cop_air_coeff": 0.0, "target_temp": 50.0,
        "planning_mode": "temperature",
    })
    if learned:
        model.calibrator.observe_series(_simulate_tank())
    return model


def test_only_a_hot_water_tank_learns_draws():
    for type_name in THERMAL_TYPES:
        model = build_model({"id": "x", "type": type_name})
        assert model.calibrator.learn_draws is (type_name == TYPE_HOT_WATER_TANK)
        model.reset_calibration()
        assert model.calibrator.learn_draws is (type_name == TYPE_HOT_WATER_TANK)


def test_the_demand_carries_the_expected_draws():
    tank = _tank()
    demand = tank.demand(_ctx())

    drawn = demand.detail["draws_wh_thermal"]
    assert drawn == pytest.approx(2 * 2600.0, rel=0.3), "two days of the habit"
    assert demand.total_wh > drawn


def test_a_tank_without_a_habit_plans_no_draws():
    demand = _tank(learned=False).demand(_ctx())
    assert demand.detail["draws_wh_thermal"] == 0.0


def test_the_projection_falls_at_the_draw_hour():
    tank = _tank()
    line = tank.project_medium(_ctx(), [0.0] * SLOTS, 49.0)

    standing = line[5] - line[6]
    shower = line[6] - line[7]
    assert shower > 2.0 + standing, "the morning shower takes kelvins, not tenths"


def test_the_store_hands_the_draws_to_the_solver_as_lost_heat():
    tank = _tank()
    store = tank.demand(_ctx()).store

    assert store["gain_wh"][7] < -800.0
    assert store["gain_wh"][3] == pytest.approx(0.0, abs=50.0)
