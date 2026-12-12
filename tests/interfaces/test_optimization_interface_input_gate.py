"""
The facade never hands a backend an empty series, whichever backend it holds (#412).

`OptimizationInterface.optimize` is the one place every backend is called from. Each
backend failed differently on ``pv_prognose_wh: []`` - the EOS server with a 422, EVopt
and local_evopt by planning with zero PV - so the check sits in front of all of them.
"""

from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from src.interfaces.optimization_interface import OptimizationInterface

BERLIN = ZoneInfo("Europe/Berlin")
SLOTS = 48


def _interface(source):
    """An interface with its backend swapped out, so no solver or network is needed."""
    interface = OptimizationInterface.__new__(OptimizationInterface)
    interface.eos_source = source
    interface.time_frame_base = 3600
    interface.time_zone = BERLIN
    interface.timeout = 60
    interface.last_eos_request = None
    interface.backend = MagicMock()
    interface.backend.optimize.return_value = ({"ac_charge": [0.0] * SLOTS}, 1.0)
    return interface


def _request(**overrides):
    ems = {
        "pv_prognose_wh": [100.0] * SLOTS,
        "strompreis_euro_pro_wh": [0.0003] * SLOTS,
        "einspeiseverguetung_euro_pro_wh": [0.00008] * SLOTS,
        "gesamtlast": [400.0] * SLOTS,
        "preis_euro_pro_wh_akku": 0.0001,
    }
    ems.update(overrides)
    return {"ems": ems, "pv_akku": {}, "temperature_forecast": [15.0] * SLOTS}


@pytest.mark.parametrize("source", ["eos_server", "evopt", "local_evopt"])
def test_an_empty_pv_forecast_never_reaches_the_backend(source):
    interface = _interface(source)

    response, avg_runtime = interface.optimize(_request(pv_prognose_wh=[]))

    interface.backend.optimize.assert_not_called()
    assert response == {"error": "missing input data: PV forecast"}
    assert avg_runtime is None
    # Not remembered as the last request: the dynamic override reads it.
    assert interface.last_eos_request is None


@pytest.mark.parametrize(
    "key, label",
    [
        ("strompreis_euro_pro_wh", "electricity prices"),
        ("einspeiseverguetung_euro_pro_wh", "feed-in prices"),
        ("gesamtlast", "load profile"),
    ],
)
def test_any_empty_required_series_is_caught(key, label):
    interface = _interface("eos_server")

    response, _ = interface.optimize(_request(**{key: []}))

    interface.backend.optimize.assert_not_called()
    assert label in response["error"]


@pytest.mark.parametrize("source", ["eos_server", "evopt", "local_evopt"])
def test_a_complete_request_is_passed_on_unchanged(source):
    interface = _interface(source)
    request = _request()

    response, avg_runtime = interface.optimize(request)

    interface.backend.optimize.assert_called_once()
    assert interface.backend.optimize.call_args.args[0] is request
    assert avg_runtime == 1.0
    assert "error" not in response


def test_zero_pv_is_a_forecast_not_a_gap():
    # Night, or an installation without PV: zeros are data.
    interface = _interface("evopt")
    interface.optimize(_request(pv_prognose_wh=[0.0] * SLOTS))
    interface.backend.optimize.assert_called_once()
