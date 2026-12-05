"""
A failed optimization run is stored with a bool error flag, so the control loop skips it.
"""

from unittest.mock import patch
from zoneinfo import ZoneInfo

from src.interfaces.optimization_interface import OptimizationInterface

BERLIN = ZoneInfo("Europe/Berlin")
SLOTS = 48


class TestFailedRunErrorFlag:
    """
    The control loop tests the stored flag with a truth test. It was stored as
    ``int(True)``, which the old ``error is not True`` let through: a failed run was
    applied as 0/0/False - avoid discharge - until the next good one.
    """

    def _examine(self, response):
        with patch(
            "src.interfaces.optimization_backends.optimization_backend_eos."
            "EOSBackend.optimize"
        ):
            interface = OptimizationInterface(
                {"source": "eos_server", "server": "localhost", "port": 8503},
                3600,
                BERLIN,
            )
        result = interface.examine_response_to_control_data(response)
        return interface, result

    def test_a_response_without_control_data_is_flagged_as_a_bool(self):
        interface, result = self._examine({"error": "missing input data: PV forecast"})
        assert result[3] is True
        for entry in interface.get_last_control_data():
            assert entry["error"] is True

    def test_a_good_response_clears_the_flag_as_a_bool(self):
        interface, result = self._examine(
            {
                "ac_charge": [0.0] * SLOTS,
                "dc_charge": [1.0] * SLOTS,
                "discharge_allowed": [1] * SLOTS,
                "start_solution": [0] * SLOTS,
            }
        )
        assert result[3] is False
        for entry in interface.get_last_control_data():
            assert entry["error"] is False

    def test_the_initial_flag_is_a_bool(self):
        with patch(
            "src.interfaces.optimization_backends.optimization_backend_eos."
            "EOSBackend.optimize"
        ):
            interface = OptimizationInterface(
                {"source": "eos_server", "server": "localhost", "port": 8503},
                3600,
                BERLIN,
            )
        for entry in interface.get_last_control_data():
            assert entry["error"] is False
