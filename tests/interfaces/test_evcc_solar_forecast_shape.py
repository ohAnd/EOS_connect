# pylint: disable=protected-access
"""EVCC publishes the solar forecast in two shapes; both must give the same forecast.

Up to now ``forecast.solar`` in ``/api/state`` is an object with the series under
``timeseries``. evcc-io/evcc#36875 makes ``forecast.solar`` the series itself and moves
``scale`` to ``forecast.solarDetails``. Reading only the old shape raised AttributeError,
which the retry wrapper swallowed: the EVCC forecast was silently replaced by the cache
and then the default PV curve.
"""

import datetime as real_datetime

import pytest

from src.interfaces import pv_interface
from src.interfaces.pv_interface import PvInterface, evcc_solar_forecast

SERIES = [[1796943600, 0], [1796944500, 120]]


@pytest.fixture(autouse=True)
def no_threads(monkeypatch):
    """PvInterface starts an update thread; tests must not."""

    class _NoThread:  # pylint: disable=too-few-public-methods
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            """Do nothing."""

        def is_alive(self):
            """Never alive."""
            return False

        def join(self, timeout=None):
            """Nothing to join."""

    monkeypatch.setattr(pv_interface.threading, "Thread", _NoThread)


def _old_shape(series, scale=0.8):
    return {
        "forecast": {
            "solar": {
                "scale": scale,
                "today": {"energy": 8400, "complete": True},
                "timeseries": series,
            }
        }
    }


def _new_shape(series, scale=0.8):
    return {
        "forecast": {
            "solar": series,
            "solarDetails": {
                "scale": scale,
                "days": [{"ts": 1796943600, "energy": 8400, "complete": True}],
            },
        }
    }


@pytest.mark.parametrize("shape", [_old_shape, _new_shape], ids=["object", "series"])
def test_both_shapes_give_series_and_scale(shape):
    """The series and EVCC's scale come out the same for either shape."""
    assert evcc_solar_forecast(shape(SERIES)) == (SERIES, 0.8)


@pytest.mark.parametrize(
    "state",
    [
        {"forecast": {"solar": SERIES}},  # new shape without details
        {"forecast": {"solar": {"timeseries": SERIES}}},  # old shape without scale
    ],
    ids=["series-no-details", "object-no-scale"],
)
def test_a_missing_scale_is_unknown(state):
    """Without a scale the series is still read; the scale resolves to neutral later."""
    assert evcc_solar_forecast(state) == (SERIES, "unknown")


@pytest.mark.parametrize(
    "state",
    [{}, None, {"forecast": None}, {"forecast": {}}, {"forecast": {"solar": None}}],
    ids=["empty", "none", "forecast-none", "no-solar", "solar-none"],
)
def test_no_solar_forecast_gives_an_empty_series(state):
    """EVCC without a solar forecast configured publishes no series."""
    assert evcc_solar_forecast(state) == ([], "unknown")


def _state_for_two_days(shape, scale):
    base = real_datetime.datetime.now(real_datetime.timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    series = [
        [int((base + real_datetime.timedelta(minutes=15 * i)).timestamp()), 40.0]
        for i in range(192)
    ]
    return shape(series, scale)


@pytest.mark.parametrize("shape", [_old_shape, _new_shape], ids=["object", "series"])
def test_the_forecast_is_read_through_the_request(monkeypatch, shape):
    """A real /api/state answer in either shape becomes the scaled hourly forecast."""
    state = _state_for_two_days(shape, scale=0.5)

    class _Response:
        def raise_for_status(self):
            """Answer is fine."""

        def json(self):
            """The /api/state document."""
            return state

    monkeypatch.setattr(pv_interface.requests, "get", lambda *a, **k: _Response())
    entry = {"name": "evcc_test", "lat": 50, "lon": 8, "power": 100}
    pv = PvInterface(
        {"source": "evcc"}, [entry], 3600, {"url": "http://dummy-evcc"}, timezone="UTC"
    )

    result = pv._PvInterface__get_pv_forecast_evcc_api(entry, hours=48)

    # 40 W over four 15-minute slots is 40 Wh per hour, halved by EVCC's 0.5 scale.
    # The default PV curve, which a parse error falls back to, is not flat.
    assert result == [20.0] * 48
