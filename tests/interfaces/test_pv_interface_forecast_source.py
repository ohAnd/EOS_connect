"""
`PvInterface.has_forecast_source`: "no PV configured" versus "not loaded yet".

Both leave the forecast empty. The optimization waits for the second (#412) and must
not wait for the first: without an installation, sources that sum installations stay
empty for good, and such an installation - battery-only arbitrage - plans with zero PV.
"""

import pytest

from src.interfaces.pv_interface import PvInterface

INSTALLATION = {
    "name": "roof",
    "lat": 52.5,
    "lon": 13.4,
    "azimuth": 0,
    "tilt": 30,
    "power": 5000,
    "powerInverter": 5000,
    "inverterEfficiency": 0.95,
    "horizon": "",
}


@pytest.fixture(autouse=True)
def no_threads(monkeypatch):
    monkeypatch.setattr(
        PvInterface, "_PvInterface__update_pv_state_loop", lambda self: None
    )

    class _Thread:  # pylint: disable=too-few-public-methods
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr("threading.Thread", _Thread)


def _pv(source, installations, special=None):
    return PvInterface(
        {"source": source}, installations, 3600, special or {}, timezone="UTC"
    )


@pytest.mark.parametrize("source", ["akkudoktor", "openmeteo", "openmeteo_local", "solcast"])
def test_a_summing_source_needs_an_installation(source):
    assert _pv(source, []).has_forecast_source() is False
    assert _pv(source, [dict(INSTALLATION)]).has_forecast_source() is True


@pytest.mark.parametrize("source", ["default", "timeseries"])
def test_sources_that_need_no_installation(source):
    assert _pv(source, []).has_forecast_source() is True


def test_evcc_needs_its_connection():
    assert _pv("evcc", [], special={"url": "http://evcc.local:7070"}).has_forecast_source()
    assert _pv("evcc", []).has_forecast_source() is False
