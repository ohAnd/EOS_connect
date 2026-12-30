# pylint: disable=protected-access
"""Sign conventions of the battery and grid sensors, decided on every analysis.

One analysis on an incomplete history - Home Assistant had just restarted and
answered some sensors only from its own start - fixed "charging is negative" for a
charge-power sensor that is never negative. Every later analysis found no charging
at all, and the battery overview stayed empty until EOS Connect was restarted.
"""

import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest

from src.interfaces.battery_price_handler import BatteryPriceHandler

T0 = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)


def _series(values, start=T0):
    return [
        {"timestamp": start + timedelta(minutes=i), "value": float(v)}
        for i, v in enumerate(values)
    ]


def _history(pv, grid, bat, load):
    return {
        "pv_power": _series(pv),
        "grid_power": _series(grid),
        "battery_power": _series(bat),
        "load_power": _series(load),
    }


def _night_charge_then_discharge(charge=180, discharge=60):
    """Grid charging at night, then the battery carries the load.

    Battery positive while charging, negative while discharging (two-way sensor);
    grid positive on import. One sample per minute.
    """
    pv = [0] * (charge + discharge)
    grid = [1500] * charge + [0] * discharge
    bat = [1000] * charge + [-800] * discharge
    load = [500] * charge + [800] * discharge
    return _history(pv, grid, bat, load)


def test_a_complete_history_gives_the_right_signs():
    """The baseline the other cases are measured against."""
    handler = BatteryPriceHandler({}, None)
    conventions = handler._detect_sensor_conventions(_night_charge_then_discharge())
    assert conventions == ("positive_charging", "positive_import")
    assert handler._detection_settled


def test_a_history_that_starts_after_a_restart_does_not_flip_the_battery():
    """Grid and load answered only from Home Assistant's restart on.

    The restart falls into the discharge. The aligner used to stand the first
    discharge values (no import, 800 W load) in for the three hours of night
    charging before it, and that charging then balanced best with the battery sign
    inverted.
    """
    history = _night_charge_then_discharge(charge=180, discharge=120)
    restart = T0 + timedelta(minutes=200)
    for key in ("grid_power", "load_power"):
        history[key] = [p for p in history[key] if p["timestamp"] >= restart]

    handler = BatteryPriceHandler({}, None)
    battery_conv, _ = handler._detect_sensor_conventions(history)

    assert battery_conv == "positive_charging"


def test_a_charge_only_sensor_is_read_as_charging_positive():
    """A charge-power sensor never goes negative, so charging can only be positive.

    The balance alone is fooled here: the load meter counts the battery charge in,
    which fits the inverted sign perfectly.
    """
    n = 120
    history = _history(pv=[0] * n, grid=[1500] * n, bat=[1000] * n, load=[1500 + 1000] * n)
    handler = BatteryPriceHandler({}, None)
    assert handler._detect_sensor_conventions(history)[0] == "negative_charging"

    events = handler._identify_charging_periods(history)

    assert handler.battery_power_convention == "positive_charging"
    assert len(events) == 1


def test_a_wrong_sign_from_an_earlier_analysis_is_corrected():
    """Nothing is pinned for the life of the process any more."""
    handler = BatteryPriceHandler({}, None)
    handler.battery_power_convention = "negative_charging"
    handler.grid_power_convention = "negative_import"

    events = handler._identify_charging_periods(_night_charge_then_discharge())

    assert (handler.battery_power_convention, handler.grid_power_convention) == (
        "positive_charging",
        "positive_import",
    )
    assert len(events) == 1


def test_a_guess_does_not_replace_an_earlier_answer():
    """Too few samples to decide: the earlier answer stays."""
    handler = BatteryPriceHandler({}, None)
    handler.battery_power_convention = "negative_charging"
    handler.grid_power_convention = "negative_import"
    history = _history(pv=[0] * 10, grid=[-1500] * 10, bat=[-1000, 800] * 5, load=[500] * 10)

    handler._identify_charging_periods(history)

    assert not handler._detection_settled
    assert (handler.battery_power_convention, handler.grid_power_convention) == (
        "negative_charging",
        "negative_import",
    )


def test_a_guess_is_used_when_there_is_no_earlier_answer():
    """The first analysis has to work with something."""
    handler = BatteryPriceHandler({}, None)
    history = _history(pv=[0] * 10, grid=[1500] * 10, bat=[1000, -800] * 5, load=[500] * 10)

    handler._identify_charging_periods(history)

    assert handler.battery_power_convention is not None
    assert handler.grid_power_convention is not None


def test_a_change_is_logged_once(caplog):
    """Detection runs on every analysis; only a change is worth a line."""
    handler = BatteryPriceHandler({}, None)
    with caplog.at_level(logging.INFO, logger="__main__"):
        for _ in range(3):
            handler._identify_charging_periods(_night_charge_then_discharge())
    lines = [r for r in caplog.records if "Sensor conventions" in r.getMessage()]
    assert len(lines) == 1


def test_an_ambiguous_fit_warns_once(caplog):
    """The warning is for the user, not for every 15-minute analysis."""
    n = 100
    history = _history(
        pv=[0] * n, grid=[500] * 50 + [-500] * 50, bat=[-450] * n, load=[50] * n
    )
    handler = BatteryPriceHandler({}, None)
    with caplog.at_level(logging.WARNING, logger="__main__"):
        for _ in range(3):
            handler._detect_sensor_conventions(history)
    warnings = [r for r in caplog.records if "ambiguous" in r.getMessage()]
    assert len(warnings) == 1
    assert not handler._detection_settled


def test_evcc_keeps_its_fixed_conventions():
    """EVCC's columns separate charge and discharge; nothing is detected there."""
    handler = BatteryPriceHandler({"source": "evcc"}, None)
    n = 120
    history = _history(pv=[0] * n, grid=[1500] * n, bat=[1000] * n, load=[2500] * n)

    handler._identify_charging_periods(history)

    assert (handler.battery_power_convention, handler.grid_power_convention) == (
        "positive_charging",
        "positive_import",
    )


class _SlowPvLoadInterface:  # pylint: disable=too-few-public-methods
    """Answers every sensor at once except PV, which waits for *release*."""

    def __init__(self):
        self.release = threading.Event()

    def fetch_historical_energy_data(  # pylint: disable=unused-argument
        self, entity_id, start_time, end_time
    ):
        """One HA-shaped sample per sensor; PV only once released."""
        if entity_id == "sensor.pv":
            self.release.wait(5)
        return [{"state": "100", "last_updated": start_time.isoformat()}]


def test_a_late_sensor_is_named_and_cannot_change_the_analysis(monkeypatch, caplog):
    """The timeout says which sensor, and its late answer stays out of the data."""
    load_interface = _SlowPvLoadInterface()
    handler = BatteryPriceHandler(
        {
            "battery_power_sensor": "sensor.bat",
            "pv_power_sensor": "sensor.pv",
            "grid_power_sensor": "sensor.grid",
            "load_power_sensor": "sensor.load",
            "price_sensor": "sensor.price",
        },
        load_interface,
    )
    monkeypatch.setattr(handler, "SENSOR_FETCH_TIMEOUT_S", 0.2)

    with caplog.at_level(logging.WARNING, logger="__main__"):
        results = handler._fetch_via_load_interface(T0, T0 + timedelta(hours=1))
    load_interface.release.set()
    threading.Event().wait(0.3)  # let the PV fetch finish behind the analysis

    assert any(
        "pv_power" in r.getMessage() and "sensor.pv" in r.getMessage()
        for r in caplog.records
    )
    assert "pv_power" not in results
    assert results["battery_power"]


@pytest.mark.parametrize(
    "values, expected",
    [
        ([0, 10, 900, 1200], "positive"),
        ([0, -10, -900], "negative"),
        ([0, 900, -900], None),
        ([0, 20, -20], None),  # noise only
        ([], None),
    ],
)
def test_one_sided(values, expected):
    """Noise within the threshold does not count as a sign."""
    assert BatteryPriceHandler._one_sided(_series(values), 50.0) == expected
