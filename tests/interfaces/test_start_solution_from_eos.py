"""
EOS 0.4 answers /v1/optimize with ``"start_solution": null``.

The key is there, the value is not. Checking only for the key called len(None), the
TypeError left the optimization thread, and no plan was made again until a restart
(#430, #429).
"""

from datetime import datetime
from unittest.mock import patch

import pytest
import pytz

from src.interfaces.optimization_interface import OptimizationInterface

BERLIN = pytz.timezone("Europe/Berlin")
PREVIOUS = [0.5] * 48


@pytest.fixture(name="interface")
def fixture_interface():
    """An EOS-server interface holding the start solution of an earlier run."""
    with patch("src.interfaces.optimization_interface.EOSBackend"):
        interface = OptimizationInterface(
            {"source": "eos_server", "server": "localhost", "port": 1234},
            3600,
            BERLIN,
        )
    interface.set_last_start_solution(list(PREVIOUS))
    return interface


def _examine(interface, drop=(), **extra):
    response = {
        "ac_charge": [0.0] * 48,
        "dc_charge": [1.0] * 48,
        "discharge_allowed": [1] * 48,
        **extra,
    }
    for key in drop:
        del response[key]
    fixed_now = BERLIN.localize(datetime(2026, 12, 11, 12, 30))

    class _MockDatetime(datetime):
        """Datetime subclass that returns a fixed 'now'."""

        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz is not None else fixed_now

    with patch("src.interfaces.optimization_interface.datetime", _MockDatetime):
        return interface.examine_response_to_control_data(response)


def test_a_null_start_solution_is_read_as_none_given(interface):
    """The plan is applied; the warm start of the earlier run stays."""
    ac_charge, dc_charge, discharge, _, _ = _examine(interface, start_solution=None)

    assert (ac_charge, dc_charge, discharge) == (0.0, 1.0, True)
    assert interface.get_last_start_solution() == PREVIOUS


@pytest.mark.parametrize("given", [[], [0.7]])
def test_a_start_solution_too_short_to_use_is_not_kept(interface, given):
    _examine(interface, start_solution=given)
    assert interface.get_last_start_solution() == PREVIOUS


def test_without_the_key_the_earlier_start_solution_stays(interface):
    _examine(interface)
    assert interface.get_last_start_solution() == PREVIOUS


def test_a_start_solution_is_kept_for_the_next_run(interface):
    _examine(interface, start_solution=[0.1, 0.2, 0.3])
    assert interface.get_last_start_solution() == [0.1, 0.2, 0.3]


def test_a_plan_without_start_solution_is_applied(interface):
    """The control loop skips a run flagged as an error.

    start_solution was what told a good run from a failed one. EOS 0.4 sends a good
    plan with start_solution null; flagged on that, every run would have been skipped.
    """
    _, _, _, response_error, _ = _examine(interface, start_solution=None)

    assert response_error is False
    for entry in interface.get_last_control_data():
        assert entry["error"] is False


@pytest.mark.parametrize("missing", ["ac_charge", "dc_charge", "discharge_allowed"])
def test_a_response_without_a_control_array_is_still_an_error(interface, missing):
    result = _examine(interface, drop=[missing], start_solution=[0] * 48)
    assert result[3] is True
