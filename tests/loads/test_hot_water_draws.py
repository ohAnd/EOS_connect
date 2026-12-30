"""
Hot water drawn from a tank: recognised, kept out of the loss fit, and planned for.

What these defend is the behaviour that motivated it. A tank's model knew its insulation
and its heater and not its tap, so a shower - a kilowatt-hour in ten minutes - had to go
somewhere in the fit. It went into a solar gain, which cancelled the tank's demand on a
sunny day (#440), and without that into the loss coefficient, spread evenly over a day
in which it is anything but.

The tank below is simulated the way a real one records: a 2 kW element, a sensor read
to a tenth of a kelvin every five minutes, a shower in the morning and the dishes at
night. A real tank's recording follows at the end: the one #440 came from.
"""

import csv
import gzip
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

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

# Released at night, as a plan does: a draw is never answered at once there.
NIGHT = (1, 2, 3)


def _drawing(moment, draws):
    """Thermal watts drawn at this moment."""
    minute_of_day = moment.hour * 60 + moment.minute
    for hour, minute, length, energy in draws:
        start = hour * 60 + minute
        if start <= minute_of_day < start + length:
            return energy / (length / 60.0)
    return 0.0


def _simulate_tank(days=10, draws=DRAWS, settling_k=0.0, step_minutes=5,
                   heat_hours=None, start_dip_k=0.0, unmetered_hours=(), cop=None,
                   loss=TRUE_K):
    """
    Roll a tank forward and emit what an install records.

    By default its own thermostat holds it between 47 and 50 C, so a draw often starts
    the heater. *heat_hours* lets it heat only in those hours of the day instead, up to
    50 C - a plan that releases it at night, where a draw is never answered at once.

    *settling_k* is how far the sensor reads above the tank's mean as the heater stops,
    decaying over half an hour: the layers mixing after a charge, which a single sensor
    sees as a fall with no tap open. *start_dip_k* is how far it reads below as the
    heater starts, decaying over a quarter of an hour: cold water stirred past a sensor
    part-way up. Heat put in during *unmetered_hours* is recorded at 0 W, as a heat
    pump's own anti-legionella run was in #440. *cop* gives the heat per Wh at a tank
    temperature, for a heat pump instead of an element. *loss* is the tank's true heat
    loss coefficient.
    """
    capacity = WH_PER_M3_PER_K * VOLUME
    step_h = step_minutes / 60.0
    moment, temp, heating = T0, 48.0, False
    since_stop_h = since_start_h = None
    samples = []
    for _ in range(int(days * 24 / step_h)):
        if heat_hours is not None:
            if moment.hour in heat_hours and temp < 50.0:
                if not heating:
                    since_start_h = 0.0
                heating = True
            elif heating and (temp >= 50.0 or moment.hour not in heat_hours):
                heating = False
                since_stop_h = 0.0
        elif temp < 47.0:
            if not heating:
                since_start_h = 0.0
            heating = True
        elif temp >= 50.0 and heating:
            heating = False
            since_stop_h = 0.0
        artefact = 0.0
        if since_stop_h is not None:
            artefact = settling_k * math.exp(-since_stop_h / 0.5)
        if heating and since_start_h is not None:
            artefact -= start_dip_k * math.exp(-since_start_h / 0.25)
        metered = heating and moment.hour not in unmetered_hours
        samples.append({
            "timestamp": moment,
            "medium_c": round(temp + artefact, 1),
            "ambient_c": AMBIENT,
            "power_w": HEATER_W if metered else 0.0,
            "solar_w": 0.0,
        })
        loss_w = loss * SURFACE * (temp - AMBIENT)
        heat_w = HEATER_W * (cop(temp) if cop else 1.0) if heating else 0.0
        temp += (heat_w - loss_w - _drawing(moment, draws)) * step_h / capacity
        if since_stop_h is not None:
            since_stop_h += step_h
        if since_start_h is not None:
            since_start_h += step_h
        moment += timedelta(minutes=step_minutes)
    return samples


def _tank_calibrator(learn_draws=True):
    """A guess three times too lossy, as a user's would be, and a heating element."""
    return ThermalCalibrator(VOLUME, SURFACE, 4.5, 1.0, learn_draws=learn_draws)


# --- the calibration -------------------------------------------------------------------

def test_a_tank_heated_only_at_night_measures_its_insulation():
    """
    The point of it: the insulation and the heater are measured as themselves again.

    Heated by a plan rather than its thermostat, a draw is never answered at once and
    the tank simply falls - into the loss coefficient, which is where #440 left it.
    """
    blind = _tank_calibrator(learn_draws=False)
    blind.observe_series(_simulate_tank(heat_hours=NIGHT))
    seeing = _tank_calibrator()
    seeing.observe_series(_simulate_tank(heat_hours=NIGHT))

    assert seeing.loss_coefficient == pytest.approx(TRUE_K, rel=0.15)
    assert seeing.cop_nominal == pytest.approx(1.0, rel=0.05)
    assert blind.loss_coefficient > 2 * TRUE_K, "the draws used to land here"


def test_the_draws_are_learned_at_the_hour_they_happen():
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank(heat_hours=NIGHT))

    assert cal.draws.mean_w(7) == pytest.approx(1100.0, rel=0.15)
    assert cal.draws.mean_w(19) == pytest.approx(1500.0, rel=0.15)
    assert cal.draws.mean_w(3) == pytest.approx(0.0, abs=50.0)
    assert cal.draws.kwh_per_day() == pytest.approx(2.6, rel=0.15)


def test_a_draw_the_thermostat_answers_is_left_where_it_was():
    """
    A tank on its own thermostat starts heating as a draw begins, and what the sensor
    does after a charge starts is not the tank's mean (see the recorded tank below).
    Such a draw is not learned; it stays in the fit, as it was before draws were
    learned at all, and nothing is invented in its place.
    """
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank())

    assert cal.loss_coefficient == pytest.approx(TRUE_K, rel=0.15)
    assert cal.draws.mean_w(7) <= 1100.0
    assert cal.draws.mean_w(3) == pytest.approx(0.0, abs=50.0)


def test_a_long_draw_is_judged_as_a_whole():
    """
    A bath over fifty minutes takes a few tenths per reading. Each window on its own
    stays under the bar, and the draw used to end up in the losses.
    """
    bath = ((18, 0, 50, 2000.0),)
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank(draws=bath, heat_hours=NIGHT))

    assert cal.draws.mean_w(18) == pytest.approx(2000.0, rel=0.2)
    assert cal.draws.kwh_per_day() == pytest.approx(2.0, rel=0.2)
    assert cal.loss_coefficient == pytest.approx(TRUE_K, rel=0.1)


def test_a_guess_far_too_low_does_not_turn_cooling_into_a_draw():
    """
    Windows are added up only when they fall faster than the tank's own quiet hours, so
    a night of cooling stays cooling however wrong the configured loss is.
    """
    cal = ThermalCalibrator(VOLUME, SURFACE, 1.0, 1.0, learn_draws=True)
    cal.observe_series(_simulate_tank(draws=(), heat_hours=NIGHT))

    assert cal.draws.kwh_per_day() == pytest.approx(0.0, abs=0.05)


def test_the_drop_of_a_starting_charge_read_at_no_power_is_not_a_draw():
    """The power reading can lag the start of a charge by one sample."""
    samples = _simulate_tank(draws=(), heat_hours=NIGHT, start_dip_k=4.0)
    for sample, following in zip(samples[1:], samples[2:]):
        if following["power_w"] > 0 and sample["power_w"] <= 0:
            sample["medium_c"] -= 3.0
    cal = _tank_calibrator()
    cal.observe_series(samples)

    assert cal.draws.kwh_per_day() == pytest.approx(0.0, abs=0.05)


def test_a_heat_pump_tiring_as_the_tank_warms_is_not_a_loss():
    """
    Its COP falls while it charges, which looks like a loss growing with the tank's
    temperature. The hours at rest know better, and there are far more of them.
    """
    cal = ThermalCalibrator(VOLUME, SURFACE, 4.5, 3.0, learn_draws=True)
    cal.observe_series(_simulate_tank(
        heat_hours=NIGHT, cop=lambda tank_c: 3.0 - 0.1 * (tank_c - 40.0),
    ))

    assert cal.loss_coefficient == pytest.approx(TRUE_K, rel=0.1)
    assert cal.state()["loss_identified"] is True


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


def test_the_sensor_dipping_as_a_charge_starts_is_not_a_draw():
    """
    A sensor part-way up a coil-heated tank drops by kelvins as a charge begins. Read as
    a draw, it would be learned at the hour the charge was planned for, and pull the
    next charge ahead of it.
    """
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank(draws=(), heat_hours=NIGHT, start_dip_k=4.0))

    assert cal.draws.kwh_per_day() == pytest.approx(0.0, abs=0.05)


def test_the_draws_are_still_learned_past_the_dip():
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank(heat_hours=NIGHT, start_dip_k=4.0))

    assert cal.draws.mean_w(7) == pytest.approx(1100.0, rel=0.15)
    assert cal.draws.mean_w(1) == pytest.approx(0.0, abs=50.0)


def test_heat_the_power_reading_missed_is_not_a_draw():
    """
    An anti-legionella run the power sensor does not see: the start drops the sensor,
    then the tank climbs at 0 W. Water drawn does not come back, so this was no draw.
    """
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank(
        draws=(), heat_hours=(1, 2, 3, 12), start_dip_k=4.0, unmetered_hours=(12,),
    ))

    assert cal.draws.mean_w(12) == pytest.approx(0.0, abs=50.0)


def test_a_store_without_a_tap_reports_no_draws():
    cal = ThermalCalibrator(VOLUME, SURFACE, 4.5, 1.0)
    cal.observe_series(_simulate_tank())

    assert cal.learn_draws is False
    assert cal.state()["draws"] is None


def test_the_state_carries_the_learned_habit():
    cal = _tank_calibrator()
    cal.observe_series(_simulate_tank(heat_hours=NIGHT))
    draws = cal.draws.state()

    assert cal.state()["draws"] == draws
    assert draws["hours_known"] == 24
    assert draws["kwh_per_day"] == pytest.approx(2.6, rel=0.15)
    assert len(draws["mean_w_by_hour"]) == 24


# --- the habit ---------------------------------------------------------------------------

def test_an_hour_watched_once_does_not_speak_yet():
    habit = DrawHabit()
    habit.observe(T0.replace(hour=7))
    habit.observe(T0.replace(hour=7, minute=50))
    habit.record(T0.replace(hour=7, minute=50), 1000.0)

    assert habit.mean_w(7) is None, "one morning is an event, not a habit"
    assert habit.hours_known() == 0


def test_a_morning_is_the_same_hour_live_and_replayed():
    """
    Live, a sample is stamped in local time; replayed at startup, in UTC. The habit
    must file the same moment under the same hour either way.
    """
    berlin = timezone(timedelta(hours=1))
    live, replayed = DrawHabit(), DrawHabit()
    for minute in range(0, 6 * 24 * 60, 5):
        moment = T0 + timedelta(minutes=minute)
        live.observe(moment.astimezone(berlin))
        replayed.observe(moment)
        if moment.hour == 6 and moment.minute == 30:
            live.record(moment.astimezone(berlin), 1000.0)
            replayed.record(moment, 1000.0)

    assert live.state() == replayed.state()
    assert live.mean_w(6) > 0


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
        model.calibrator.observe_series(_simulate_tank(heat_hours=NIGHT))
    return model


# A 300 l tank of energy class B: about 2.2 W/K over its 3.5 m2.
WELL_INSULATED_K = 0.63


def test_a_well_insulated_tank_is_measured_below_the_pool_s_floor():
    """The floor of 1.0 is a pool's; a tank of class B sits at 0.63 (#440)."""
    tank = build_model({
        "id": "dhw", "type": TYPE_HOT_WATER_TANK, "temp_sensor": "sensor.dhw",
        "volume_m3": VOLUME, "surface_m2": SURFACE, "heat_loss_w_per_m2_k": 1.5,
        "cop_nominal": 1.0, "cop_air_coeff": 0.0, "target_temp": 50.0,
    })
    tank.calibrator.observe_series(
        _simulate_tank(heat_hours=NIGHT, loss=WELL_INSULATED_K)
    )
    assert tank.calibrator.loss_coefficient == pytest.approx(WELL_INSULATED_K, rel=0.15)


@pytest.mark.parametrize("type_name", ["hot_water_tank", "buffer_tank"])
def test_a_tank_keeps_a_low_loss_typed_in(type_name):
    """A value the settings accept is not raised to 1.0 without a word."""
    tank = build_model({"id": "x", "type": type_name, "heat_loss_w_per_m2_k": 0.6})
    assert tank.calibrator.loss_coefficient == pytest.approx(0.6)


@pytest.mark.parametrize("type_name", ["pool_heatpump", "sauna"])
def test_the_other_stores_keep_their_floor(type_name):
    store = build_model({"id": "x", "type": type_name, "heat_loss_w_per_m2_k": 0.6})
    assert store.calibrator.loss_coefficient == pytest.approx(1.0)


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
    assert drawn == pytest.approx(2 * 2600.0, rel=0.2), "two days of the habit"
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


# --- a recorded tank -----------------------------------------------------------------------

# Twelve days of the 300 l tank #440 came from, shared on #442: a heat pump charging
# through one coil, the sensor two thirds up. Its own schedule charged it until 16 Dec,
# EOS Connect since, some of it at night; on 14-16 Dec a firmware update kept some of
# the releases from reaching the heat pump. On both Saturdays (12 and 19 Dec) at noon
# its anti-legionella run heated the tank to 65 C at 0 W, and it starts with the sensor
# dropping by about 4 K - as every charge does, by 2 to 5 K. Not a clean recording, and
# kept as it is on purpose: these are the cases the recognition must not mistake for
# hot water drawn.
RECORDED = Path(__file__).parent / "data" / "hot_water_tank_440.csv.gz"


def _recorded_samples():
    with gzip.open(RECORDED, "rt", newline="") as handle:
        return [
            {
                "timestamp": datetime.fromisoformat(row["timestamp"]),
                "medium_c": float(row["medium_c"]),
                "ambient_c": float(row["ambient_c"]),
                "power_w": float(row["power_w"]),
                "solar_w": 0.0,
            }
            for row in csv.DictReader(handle)
        ]


def _charge_starts(samples):
    return [
        current["timestamp"]
        for previous, current in zip(samples, samples[1:])
        if previous["power_w"] <= 0 < current["power_w"]
    ]


@pytest.fixture(name="recorded")
def _recorded(monkeypatch):
    """The recorded tank replayed as its install would, with every draw booked."""
    booked = []
    record = DrawHabit.record

    def spy(self, timestamp, drawn_wh):
        booked.append(timestamp)
        return record(self, timestamp, drawn_wh)

    monkeypatch.setattr(DrawHabit, "record", spy)
    samples = _recorded_samples()
    model = build_model({
        "id": "warmwasser", "type": TYPE_HOT_WATER_TANK,
        "volume_m3": 0.3, "surface_m2": 3.5, "rated_power_w": 2300.0,
    })
    model.calibrator.observe_series(samples)
    return model.calibrator, samples, booked


def test_a_real_tank_learns_no_draw_where_a_charge_started(recorded):
    """Every charge start drops this sensor by kelvins, and none of them was a draw."""
    _, samples, booked = recorded
    starts = _charge_starts(samples)

    assert len(starts) >= 10
    for moment in booked:
        assert all(abs(moment - start) > timedelta(minutes=15) for start in starts)


def test_a_real_tank_plans_no_draws_at_night(recorded):
    """
    It was charged at 03:00 and 05:00 local time. Learned as draws there, the plan
    would charge ahead of them, and learn them again. The one thing learned at night is
    1 K drawn on 18 Dec at 04:05, most of an hour before that night's charge.
    """
    cal, _, booked = recorded
    at_night = {moment.date().day for moment in booked
                if moment.hour >= 17 or moment.hour < 5}
    assert at_night <= {18}
    for utc_hour in (*range(17, 24), *range(0, 5)):
        assert cal.draws.mean_w(utc_hour) < 50.0


def test_a_real_anti_legionella_run_is_not_a_draw(recorded):
    """Saturday noon: the sensor drops, then the tank climbs 25 K at 0 W."""
    _, _, booked = recorded
    noon_saturdays = [moment for moment in booked
                      if moment.weekday() == 5 and 10 <= moment.hour <= 12]
    assert not noon_saturdays


def test_a_real_tank_keeps_what_it_learned_small(recorded):
    """
    Its household draws a little at a time, mostly below what the tank can tell from
    cooling. What is learned is the few clear falls at rest - nothing to plan around.
    """
    cal, _, booked = recorded
    assert len({(moment.date(), moment.hour) for moment in booked}) <= 7
    assert cal.draws.kwh_per_day() < 0.5


def test_the_plan_reads_the_habit_at_the_slot_s_own_hour():
    """A plan anchored at local midnight still finds the shower at 07:00 UTC."""
    tank = _tank()
    berlin = timezone(timedelta(hours=1))
    ctx = _ctx()
    ctx.anchor = ANCHOR.astimezone(berlin) - timedelta(hours=1)   # 00:00 local
    ctx.now = ctx.anchor
    gains = tank.demand(ctx).store["gain_wh"]

    assert gains[8] < -800.0, "08:00 local is 07:00 UTC"
    assert gains[7] == pytest.approx(0.0, abs=50.0)
