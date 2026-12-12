"""
Unit tests for the OptimizationInterface class, which provides an abstraction layer for optimization
backends such as EOS and EVopt. These tests validate correct integration, response handling, and
configuration management for different backend sources.
Fixtures:
    - eos_server_config: Supplies a sample configuration dictionary for the EOS backend.
    - evopt_config: Supplies a sample configuration dictionary for the EVopt backend.
    - berlin_timezone: Provides a pytz timezone object for Europe/Berlin.
    - sample_eos_request: Supplies a representative optimization request payload in EOS format.
Test Cases:
    - test_eos_server_optimize: Verifies optimization with the EOS backend, ensuring the response
      structure and runtime value are as expected.
    - test_evopt_optimize: Verifies optimization with the EVopt backend, checking response
      structure and runtime value.
    - test_control_data_tracking: Checks the extraction and type correctness of control data from
      optimization responses.
    - test_get_eos_version: Ensures the EOS backend version retrieval returns the expected version
      string.
    - test_backend_selection_eos: Verifies that the correct backend is selected for the EOS server.
    - test_backend_selection_evcc: Verifies that the correct backend is selected for the EVopt.
    - test_backend_selection_unknown: Confirms that an error is raised for an unknown backend
        source.
Mocks:
    - Uses unittest.mock.patch to replace backend optimization and version retrieval methods,
      allowing isolated testing of the interface logic without requiring actual backend servers.
Usage:
    Run with pytest to execute all test cases and validate the OptimizationInterface integration
    with supported backends.

"""

from unittest.mock import patch
import time
from datetime import datetime, timedelta
import pytz
import logging

import pytest
from src.interfaces.optimization_interface import (
    ALIGNED_RUN_LEAD_SECONDS,
    OptimizationInterface,
)


@pytest.fixture(name="eos_server_config")
def fixture_eos_server_config():
    """
    Provides a sample EOS server configuration dictionary.
    Returns:
        dict: Configuration for EOS backend.
    """
    return {
        "source": "eos_server",
        "server": "localhost",
        "port": 8503,
    }


@pytest.fixture(name="evopt_config")
def fixture_evopt_config():
    """
    Provides a sample EVopt server configuration dictionary.
    Returns:
        dict: Configuration for EVopt backend.
    """
    return {
        "source": "evopt",
        "server": "localhost",
        "port": 7050,
    }


@pytest.fixture(name="time_frame_base")
def fixture_time_frame_base():
    """
    Provides a timezone object for Europe/Berlin.
    Returns:
        pytz.timezone: Timezone object.
    """

    return 3600


@pytest.fixture(name="berlin_timezone")
def fixture_berlin_timezone():
    """
    Provides a timezone object for Europe/Berlin.
    Returns:
        pytz.timezone: Timezone object.
    """

    return pytz.timezone("Europe/Berlin")


@pytest.fixture(name="sample_eos_request")
def fixture_sample_eos_request():
    """
    Provides a sample EOS-format optimization request.
    Returns:
        dict: Sample request payload.
    """
    return {
        "ems": {
            "pv_prognose_wh": [0.0] * 48,
            "strompreis_euro_pro_wh": [0.0003] * 48,
            "einspeiseverguetung_euro_pro_wh": [0.000075] * 48,
            "gesamtlast": [400.0] * 48,
        },
        "pv_akku": {
            "device_id": "battery1",
            "capacity_wh": 20000,
            "charging_efficiency": 0.9,
            "discharging_efficiency": 0.9,
            "max_charge_power_w": 10000,
            "initial_soc_percentage": 20,
            "min_soc_percentage": 5,
            "max_soc_percentage": 100,
        },
    }


def test_eos_server_optimize(
    eos_server_config, time_frame_base, berlin_timezone, sample_eos_request
):
    """
    Test optimization with EOS backend.
    Ensures the response is a dict and contains expected keys.
    """
    with patch(
        "src.interfaces.optimization_backends.optimization_backend_eos.EOSBackend.optimize"
    ) as mock_opt:
        mock_opt.return_value = (
            {
                "ac_charge": [0.1] * 48,
                "dc_charge": [0.2] * 48,
                "discharge_allowed": [1] * 48,
                "start_solution": [0] * 48,
            },
            1.0,
        )
        interface = OptimizationInterface(
            eos_server_config, time_frame_base, berlin_timezone
        )
        response, avg_runtime = interface.optimize(sample_eos_request)
        assert isinstance(response, dict)
        assert avg_runtime == 1.0
        assert "ac_charge" in response


def test_evopt_optimize(
    evopt_config, time_frame_base, berlin_timezone, sample_eos_request
):
    """
    Test optimization with EVopt backend.
    Ensures the response is a dict and contains expected keys.
    """
    with patch(
        "src.interfaces.optimization_backends.optimization_backend_evopt.EVOptBackend.optimize"
    ) as mock_opt:
        mock_opt.return_value = (
            {
                "ac_charge": [0.1] * 48,
                "dc_charge": [0.2] * 48,
                "discharge_allowed": [1] * 48,
                "start_solution": [0] * 48,
            },
            1.0,
        )
        interface = OptimizationInterface(
            evopt_config, time_frame_base, berlin_timezone
        )
        response, avg_runtime = interface.optimize(sample_eos_request)
        assert isinstance(response, dict)
        assert avg_runtime == 1.0
        assert "ac_charge" in response


def test_control_data_tracking(
    eos_server_config, time_frame_base, berlin_timezone, sample_eos_request
):
    """
    Test control data tracking and response examination.
    Ensures correct types for control values.
    """
    with patch(
        "src.interfaces.optimization_backends.optimization_backend_eos.EOSBackend.optimize"
    ) as mock_opt:
        mock_opt.return_value = (
            {
                "ac_charge": [0.1] * 48,
                "dc_charge": [0.2] * 48,
                "discharge_allowed": [1] * 48,
                "start_solution": [0] * 48,
            },
            1.0,
        )
        interface = OptimizationInterface(
            eos_server_config, time_frame_base, berlin_timezone
        )
        response, _ = interface.optimize(sample_eos_request)
        ac, dc, discharge, error, override_array = (
            interface.examine_response_to_control_data(response)
        )
        assert isinstance(ac, float)
        assert isinstance(dc, float)
        assert isinstance(discharge, bool)
        assert isinstance(error, bool) or isinstance(error, int)
        assert isinstance(override_array, list)


def test_get_eos_version(eos_server_config, time_frame_base, berlin_timezone):
    """
    Test EOS version retrieval from the backend.
    Ensures the correct version string is returned.
    """
    with patch(
        "src.interfaces.optimization_backends.optimization_backend_eos.EOSBackend.get_eos_version"
    ) as mock_ver:
        mock_ver.return_value = "2025-04-09"
        interface = OptimizationInterface(
            eos_server_config, time_frame_base, berlin_timezone
        )
        assert interface.get_eos_version() == "2025-04-09"


def test_backend_selection_eos(eos_server_config, time_frame_base, berlin_timezone):
    """
    Test that EOSBackend is selected for 'eos_server' source.
    """
    interface = OptimizationInterface(
        eos_server_config, time_frame_base, berlin_timezone
    )
    assert interface.backend_type == "eos_server"


def test_backend_selection_evcc(evopt_config, time_frame_base, berlin_timezone):
    """
    Test that EVCCOptBackend is selected for 'evopt' source.
    """
    interface = OptimizationInterface(evopt_config, time_frame_base, berlin_timezone)
    assert interface.backend_type == "evopt"


def test_backend_selection_unknown(time_frame_base, berlin_timezone):
    """
    Test that an unknown backend source raises an error or uses a default.
    """
    unknown_config = {"source": "unknown_backend", "server": "localhost", "port": 9999}
    with pytest.raises(Exception):
        OptimizationInterface(unknown_config, time_frame_base, berlin_timezone)


def test_interface_methods_exist(eos_server_config, time_frame_base, berlin_timezone):
    """
    Test that OptimizationInterface exposes required methods.
    """
    interface = OptimizationInterface(
        eos_server_config, time_frame_base, berlin_timezone
    )
    for method in [
        "optimize",
        "examine_response_to_control_data",
        "get_last_control_data",
        "get_last_start_solution",
        "get_home_appliance_released",
        "get_home_appliance_start_hour",
        "calculate_next_run_time",
        "get_eos_version",
    ]:
        assert hasattr(interface, method)


def test_external_evopt_with_custom_grid_limits(time_frame_base, berlin_timezone):
    """
    Test that external EVopt backend receives custom grid limits from config.
    This addresses issue #268 - ensure grid limits are configurable, not hardcoded to 10kW.
    """
    evopt_config_with_limits = {
        "source": "evopt",
        "server": "localhost",
        "port": 7050,
        "external_evopt_max_grid_import_w": 16000,
        "external_evopt_max_grid_export_w": 16000,
    }
    interface = OptimizationInterface(
        evopt_config_with_limits, time_frame_base, berlin_timezone
    )
    # Verify backend has received the custom grid limits
    assert interface.backend.max_grid_import_w == 16000
    assert interface.backend.max_grid_export_w == 16000


def test_external_evopt_default_grid_limits(time_frame_base, berlin_timezone):
    """
    Test that external EVopt backend uses inverter limits as smart defaults (5kW) when grid limits not configured.
    """
    evopt_config = {
        "source": "evopt",
        "server": "localhost",
        "port": 7050,
    }
    interface = OptimizationInterface(evopt_config, time_frame_base, berlin_timezone)
    # Verify backend defaults to inverter limits (5kW) when grid limits not configured
    assert interface.backend.max_grid_import_w == 5000
    assert interface.backend.max_grid_export_w == 5000


def test_external_evopt_zero_limit_defaults_to_inverter_limits(time_frame_base, berlin_timezone):
    """
    Test that external EVopt backend treats 0 (from config) as "use default" and falls back to inverter limits (5kW).
    This implements smart defaults: 0 = no explicit config value provided, use inverter limits instead.
    """
    evopt_config = {
        "source": "evopt",
        "server": "localhost",
        "port": 7050,
        "external_evopt_max_grid_import_w": 0,
        "external_evopt_max_grid_export_w": 0,
    }
    interface = OptimizationInterface(evopt_config, time_frame_base, berlin_timezone)
    # When user config is 0 (not set), should default to inverter limits (5kW)
    assert interface.backend.max_grid_import_w == 5000
    assert interface.backend.max_grid_export_w == 5000


class DummyBackend:
    """
    A dummy backend class for testing optimization interfaces.
    Attributes:
        base_url (str): The base URL for the backend.
        time_zone (str): The time zone associated with the backend.
        backend_type (str): The type of backend, set to "dummy".
    Methods:
        optimize(eos_request, timeout=180):
            Simulates an optimization process and returns dummy results.
    """

    def __init__(self, base_url, time_frame_base, time_zone):
        self.base_url = base_url
        self.time_frame_base = time_frame_base
        self.time_zone = time_zone
        self.backend_type = "dummy"

    def optimize(self, eos_request, timeout=180):
        """
        Optimizes the given EOS request and returns the optimization results.

        Args:
            eos_request: The request object containing EOS parameters for optimization.
            timeout (int, optional): Maximum time allowed for the optimization process
            in seconds. Defaults to 180.

        Returns:
            tuple: A tuple containing:
                - dict: Optimization results with key 'ac_charge' mapped to a list
                    of 48 float values.
                - float: The objective value of the optimization.
        """
        return {"ac_charge": [0.5] * 48}, 0.5


def test_dummy_backend_integration(monkeypatch, time_frame_base, berlin_timezone):
    """
    Test that a new backend can be integrated without breaking the interface.
    """
    config = {"source": "dummy", "server": "localhost", "port": 1234}
    # Monkeypatch the OptimizationInterface to use DummyBackend for 'dummy'

    orig_init = OptimizationInterface.__init__

    def patched_init(self, config, time_frame_base, timezone):
        self.eos_source = config.get("source", "eos_server")
        self.base_url = (
            f"http://{config.get('server', 'localhost')}:{config.get('port', 8503)}"
        )
        self.time_frame_base = time_frame_base
        self.time_zone = timezone
        self.config = config
        self.timeout = config.get("timeout", 180)
        self.dyn_override_discharge_allowed = config.get(
            "dyn_override_discharge_allowed_pv_greater_load", False
        )
        self.pv_battery_charge_control_enabled = config.get(
            "pv_battery_charge_control_enabled", False
        )
        
        if self.eos_source == "dummy":
            self.backend = DummyBackend(
                self.base_url, self.time_frame_base, self.time_zone
            )
            self.backend_type = "dummy"
        else:
            orig_init(self, config, time_frame_base, timezone)
        
        self.last_start_solution = None
        self.home_appliance_released = False
        self.home_appliance_start_hour = None
        self.last_eos_request = None
        self.last_control_data = [
            {
                "ac_charge_demand": 0,
                "dc_charge_demand": 0,
                "discharge_allowed": False,
                "dyn_override_active": False,
                "error": 0,
                "hour": -1,
            },
            {
                "ac_charge_demand": 0,
                "dc_charge_demand": 0,
                "discharge_allowed": False,
                "dyn_override_active": False,
                "error": 0,
                "hour": -1,
            },
        ]

    monkeypatch.setattr(OptimizationInterface, "__init__", patched_init)
    interface = OptimizationInterface(config, time_frame_base, berlin_timezone)
    response, avg_runtime = interface.optimize({})
    assert response["ac_charge"][0] == 0.5
    assert avg_runtime == 0.5


def test_backend_error_handling(eos_server_config, time_frame_base, berlin_timezone):
    """
    Test that backend errors are handled and do not crash the interface.
    """
    with patch(
        "src.interfaces.optimization_backends.optimization_backend_eos.EOSBackend.optimize"
    ) as mock_opt:
        mock_opt.side_effect = Exception("Backend error")
        interface = OptimizationInterface(
            eos_server_config, time_frame_base, berlin_timezone
        )
        with pytest.raises(Exception):
            interface.optimize({})


# @pytest.mark.parametrize(
#     "current_time",
#     [
#         datetime(2025, 1, 1, 0, 0),
#         datetime(2025, 1, 1, 0, 5),
#         datetime(2025, 1, 1, 0, 7),
#         datetime(2025, 1, 1, 0, 10),
#         datetime(2025, 1, 1, 0, 14),
#         datetime(2025, 1, 1, 0, 15),
#         datetime(2025, 1, 1, 0, 16),
#         datetime(2025, 1, 1, 0, 18),
#         datetime(2025, 1, 1, 0, 22),
#         datetime(2025, 1, 1, 0, 25),
#         datetime(2025, 1, 1, 0, 27, 30),
#         datetime(2025, 1, 1, 0, 29),
#         datetime(2025, 1, 1, 0, 30),
#         datetime(2025, 1, 1, 0, 31),
#         datetime(2025, 1, 1, 0, 36),
#         datetime(2025, 1, 1, 0, 45),
#         datetime(2025, 1, 1, 23, 59),
#         datetime(2025, 1, 1, 13, 14, 58),  # specific real-world edge case
#     ],
# )
# @pytest.mark.parametrize(
#     "avg_runtime", [60, 87, 90, 300, 600, 900]  # in seconds - added 87s from real logs
# )
# @pytest.mark.parametrize("update_interval", [60, 300, 600, 899, 900, 1200])
# @pytest.mark.parametrize("is_first_run", [True, False])
# def test_calculate_next_run_time_combinations(
#     current_time, avg_runtime, update_interval, is_first_run
# ):
#     """
#     Test the algorithm's actual behavior without trying to predict the exact timing.
#     Just validate that the output is reasonable and consistent.
#     """
#     config = {"source": "eos_server", "server": "localhost", "port": 1234}
#     ei = OptimizationInterface(config, None)

#     ei.is_first_run = is_first_run

#     # Start profiling
#     start = time.perf_counter()
#     next_run = ei.calculate_next_run_time(current_time, avg_runtime, update_interval)
#     duration = time.perf_counter() - start
#     print(
#         f"[PROFILE] calculate_next_run_time: "
#         f"current_time={current_time}, avg_runtime={avg_runtime}, "
#         f"update_interval={update_interval}, is_first_run={is_first_run} "
#         f"-> duration={duration:.6f}s"
#     )

#     # Basic validation
#     assert isinstance(next_run, datetime)
#     assert next_run > current_time

#     finish_time = next_run + timedelta(seconds=avg_runtime)
#     time_until_start = (next_run - current_time).total_seconds()

#     # Test 1: Not scheduled too soon (minimum 30 seconds)
#     assert (
#         time_until_start >= 25
#     ), f"Scheduled too soon: {time_until_start}s from {current_time}"

#     # Test 2: Not scheduled unreasonably far in future
#     max_reasonable_wait = max(3600, update_interval * 3)  # 1 hour or 3x interval
#     assert (
#         time_until_start <= max_reasonable_wait
#     ), f"Scheduled too far: {time_until_start}s > {max_reasonable_wait}s"

#     # Test 3: If it claims to be quarter-aligned, verify it actually is
#     is_quarter_aligned = finish_time.minute % 15 == 0 and finish_time.second == 0
#     if is_quarter_aligned:
#         # If quarter-aligned, the finish time should be exactly on a quarter-hour
#         assert finish_time.minute in [
#             0,
#             15,
#             30,
#             45,
#         ], f"Claims quarter-aligned but finishes at {finish_time.strftime('%H:%M:%S')}"

#     # Test 4: Performance check
#     assert duration < 0.1, f"Calculation too slow: {duration}s"

#     # Test 5: Consistency check - running again immediately should give same or later time
#     start2 = time.perf_counter()
#     next_run_2 = ei.calculate_next_run_time(current_time, avg_runtime, update_interval)
#     duration2 = time.perf_counter() - start2
#     print(f"[PROFILE] calculate_next_run_time (repeat): " f"duration={duration2:.6f}s")
#     time_diff = abs((next_run_2 - next_run).total_seconds())
#     assert (
#         time_diff < 1
#     ), f"Inconsistent results: {next_run} vs {next_run_2} (diff: {time_diff}s)"


def _is_aligned_finish(finish):
    """Whether a run finishing at *finish* is a quarter-aligned one."""
    boundary = finish + timedelta(seconds=ALIGNED_RUN_LEAD_SECONDS)
    return boundary.minute % 15 == 0 and boundary.second == 0


@pytest.mark.parametrize(
    "scenario",
    [
        # (current_time, update_interval, avg_runtime, expected_pattern)
        (datetime(2025, 1, 1, 0, 0), 300, 60, "mixed"),
        (datetime(2025, 1, 1, 0, 13), 300, 60, "mixed"),
        (datetime(2025, 1, 1, 0, 0), 900, 60, "quarter_heavy"),
        (datetime(2025, 1, 1, 0, 0), 60, 60, "gap_fill_heavy"),
    ],
)
def test_calculate_next_run_time_patterns(scenario):
    """
    Test patterns over multiple runs without being too prescriptive about exact behavior.
    """
    current_time, update_interval, avg_runtime, expected_pattern = scenario

    config = {"source": "eos_server", "server": "localhost", "port": 1234}
    ei = OptimizationInterface(config, 3600, None)

    # Simulate multiple runs to see the pattern
    runs = []
    sim_time = current_time

    for _ in range(8):
        next_run = ei.calculate_next_run_time(sim_time, avg_runtime, update_interval)
        finish_time = next_run + timedelta(seconds=avg_runtime)

        # Determine run type
        is_quarter = _is_aligned_finish(finish_time)

        # Check if it's a gap-fill (approximately update_interval from last finish)
        if runs:
            time_since_last = (next_run - runs[-1]["finish"]).total_seconds()
            is_gap_fill = abs(time_since_last - update_interval) < 120  # More tolerance
        else:
            is_gap_fill = False

        runs.append(
            {
                "start": next_run,
                "finish": finish_time,
                "is_quarter": is_quarter,
                "is_gap_fill": is_gap_fill,
            }
        )
        sim_time = finish_time + timedelta(seconds=1)  # Move just past the finish

    # Count patterns
    quarter_count = sum(1 for r in runs if r["is_quarter"])
    gap_fill_count = sum(1 for r in runs if r["is_gap_fill"])

    # Validate patterns with relaxed expectations
    if expected_pattern == "quarter_heavy":
        assert (
            quarter_count >= 4
        ), f"Expected many quarter-aligned runs, got {quarter_count}/8"

    elif expected_pattern == "gap_fill_heavy":
        assert (
            gap_fill_count >= 4
        ), f"Expected many gap-fill runs, got {gap_fill_count}/8"

    elif expected_pattern == "mixed":
        # Just ensure we get some reasonable mix and no crazy gaps
        total_time = (runs[-1]["finish"] - runs[0]["start"]).total_seconds()
        avg_gap = total_time / (len(runs) - 1) if len(runs) > 1 else 0
        assert (
            avg_gap < update_interval * 2
        ), f"Average gap too large: {avg_gap}s (update_interval: {update_interval}s)"

    # Universal checks: no run should be scheduled unreasonably
    for i, run in enumerate(runs):
        if i > 0:
            gap = (run["start"] - runs[i - 1]["finish"]).total_seconds()
            assert gap >= 0, f"Overlapping runs at index {i}: gap={gap}s"
            assert gap < 3600, f"Gap too large at index {i}: {gap}s"


def test_simulation_over_time():
    """
    Show how the algorithm behaves over several consecutive runs.
    """
    config = {"source": "eos_server", "server": "localhost", "port": 1234}
    ei = OptimizationInterface(config, 3600, None)

    scenarios = [
        ("1min", 60),
        ("5min", 300),
        ("10min", 600),
        ("15min", 900),
    ]

    for interval_name, update_interval in scenarios:
        print(f"\n=== {interval_name} interval simulation ===")

        sim_time = datetime(2025, 1, 1, 0, 0)
        avg_runtime = 75

        run_count = 0
        quarter_count = 0

        # Run simulation for 12 iterations or until we see a clear pattern
        while run_count < 12:
            next_run = ei.calculate_next_run_time(
                sim_time, avg_runtime, update_interval
            )
            finish_time = next_run + timedelta(seconds=avg_runtime)

            is_quarter = _is_aligned_finish(finish_time)
            if is_quarter:
                quarter_count += 1

            wait_time = (next_run - sim_time).total_seconds()
            run_type = "Q" if is_quarter else "G"  # Q=Quarter, G=Gap-fill

            print(
                f"Run {run_count+1:2d}: {sim_time.strftime('%H:%M:%S')} → "
                f"{next_run.strftime('%H:%M:%S')} → "
                f"{finish_time.strftime('%H:%M:%S')} "
                f"({run_type}, wait: {wait_time:3.0f}s)"
            )

            # Move to just after the finish time for next iteration
            sim_time = finish_time + timedelta(seconds=1)
            run_count += 1

        print(
            f"Summary: {quarter_count}/{run_count} quarter-aligned runs "
            f"({quarter_count/run_count*100:.1f}%)"
        )

    assert True  # Always pass - this is for documentation


@pytest.fixture(name="scheduler")
def fixture_scheduler():
    """OptimizationInterface used only for calculate_next_run_time()."""
    with patch("src.interfaces.optimization_interface.EOSBackend"):
        yield OptimizationInterface(
            {"source": "eos_server", "server": "localhost", "port": 1234}, 900, None
        )


@pytest.mark.parametrize(
    "now, avg_runtime, expected_start",
    [
        # Real cases from a quarter-hour setup (update_interval 180 s): the
        # quarter-aligned run finished a few seconds before the boundary.
        # Before the fix the next run was the following quarter-aligned one,
        # i.e. no optimization for a full slot (12:59:58 and 12:29:55).
        (datetime(2026, 10, 24, 12, 44, 58), 1, datetime(2026, 10, 24, 12, 47, 58)),
        (datetime(2026, 10, 24, 12, 14, 54), 4, datetime(2026, 10, 24, 12, 17, 54)),
    ],
)
def test_next_run_gap_fill_after_quarter_too_close(
    scheduler, now, avg_runtime, expected_start
):
    """A run that ends shortly before a boundary is followed by a gap-fill run."""
    assert scheduler.calculate_next_run_time(now, avg_runtime, 180) == expected_start


@pytest.mark.parametrize(
    "now, avg_runtime, update_interval, expected_start",
    [
        # Quarter start already in the past -> gap-fill (unchanged).
        (
            datetime(2026, 10, 24, 16, 59, 59),
            2,
            180,
            datetime(2026, 10, 24, 17, 2, 59),
        ),
        # Not enough time for a gap-fill before the next quarter (unchanged,
        # finishing ALIGNED_RUN_LEAD_SECONDS before it).
        (
            datetime(2026, 10, 24, 12, 39, 3),
            2,
            180,
            datetime(2026, 10, 24, 12, 44, 58)
            - timedelta(seconds=ALIGNED_RUN_LEAD_SECONDS),
        ),
        # Quarter too close but update interval too long for a gap-fill:
        # still the following quarter-aligned run (unchanged, likewise).
        (
            datetime(2026, 10, 24, 12, 44, 58),
            1,
            900,
            datetime(2026, 10, 24, 12, 59, 59)
            - timedelta(seconds=ALIGNED_RUN_LEAD_SECONDS),
        ),
    ],
)
def test_next_run_unchanged_cases(
    scheduler, now, avg_runtime, update_interval, expected_start
):
    """Scheduling outside the too-close case behaves as before."""
    assert (
        scheduler.calculate_next_run_time(now, avg_runtime, update_interval)
        == expected_start
    )


@pytest.mark.parametrize(
    "base",
    [
        datetime(2026, 10, 24, 12, 0, 0),
        datetime(2026, 10, 24, 23, 45, 0),  # crosses midnight
    ],
)
@pytest.mark.parametrize("update_interval", [60, 180, 300, 900])
@pytest.mark.parametrize("avg_runtime", [1, 2, 4, 7])
def test_no_full_slot_without_run(scheduler, base, update_interval, avg_runtime):
    """Idle time after any run never reaches a full slot, for every end second."""
    for offset in range(0, 1800, 1):
        finish = base + timedelta(seconds=offset)
        next_run = scheduler.calculate_next_run_time(
            finish, avg_runtime, update_interval
        )
        idle = (next_run - finish).total_seconds()
        assert 0 < idle <= 2 * update_interval, (
            f"finish {finish:%H:%M:%S}, avg {avg_runtime}s, "
            f"interval {update_interval}s: next run {next_run:%H:%M:%S} "
            f"({idle:.0f}s idle)"
        )


class TestRunEndingBeforeItsPlannedSlot:
    """A run planned from the next hour that ends a few seconds before it."""

    BERLIN = pytz.timezone("Europe/Berlin")

    @pytest.fixture(name="interface")
    def fixture_interface(self):
        """Interface whose current entry covers 03:00-04:00 with ac_charge 0.8."""
        with patch("src.interfaces.optimization_interface.EOSBackend"):
            interface = OptimizationInterface(
                {"source": "eos_server", "server": "localhost", "port": 1234},
                3600,
                self.BERLIN,
            )
        slot_start = self.BERLIN.localize(datetime(2026, 11, 23, 3, 0, 0))
        interface.last_control_data[0].update(
            {
                "ac_charge_demand": 0.8,
                "dc_charge_demand": 0.0,
                "discharge_allowed": False,
                "slot": 3,
                "hour": 3,
                "valid_from": slot_start,
                "valid_until": slot_start + timedelta(hours=1),
            }
        )
        return interface

    @staticmethod
    def _response():
        """Planned from 04:00: EOS zeroes everything before start_hour."""
        ac_charge = [0.0] * 48
        ac_charge[4] = 0.5
        return {
            "ac_charge": ac_charge,
            "dc_charge": [0.0] * 48,
            "discharge_allowed": [0] * 48,
            "start_solution": [0, 0],
            "plan_start": "2026-11-23T04:00:00+01:00",
        }

    def _examine_at(self, interface, *clock, response=None):
        fixed_now = self.BERLIN.localize(datetime(2026, 11, 23, *clock))
        response = self._response() if response is None else response

        class _MockDatetime(datetime):
            """Datetime subclass that returns a fixed 'now'."""

            @classmethod
            def now(cls, tz=None):
                """Return the fixed time, optionally converted to *tz*."""
                return fixed_now.astimezone(tz) if tz is not None else fixed_now

        with patch("src.interfaces.optimization_interface.datetime", _MockDatetime):
            return interface.examine_response_to_control_data(response)

    def test_running_slot_keeps_the_previous_decision(self, interface):
        """Ended at 03:59:58: 03:00 keeps 0.8, 04:00 takes the new plan."""
        ac, _, discharge, _, _ = self._examine_at(interface, 3, 59, 58)
        current, upcoming = interface.get_last_control_data()

        assert ac == 0.8 and discharge is False
        assert current["ac_charge_demand"] == 0.8 and current["slot"] == 3
        assert upcoming["ac_charge_demand"] == 0.5 and upcoming["slot"] == 4
        assert upcoming["valid_from"] == current["valid_until"]

    def test_run_ending_after_the_boundary_takes_its_plan(self, interface):
        """Ended at 04:00:01: the plan covers the running slot."""
        ac, _, _, _, _ = self._examine_at(interface, 4, 0, 1)

        assert ac == 0.5
        assert interface.get_last_control_data()[0]["slot"] == 4

    def test_nothing_to_keep_without_a_current_entry(self, interface):
        """At startup there is no previous decision to keep."""
        interface.last_control_data[0].update({"valid_from": None, "valid_until": None})

        ac, _, _, _, _ = self._examine_at(interface, 3, 59, 58)

        assert ac == 0.0
        assert interface.get_last_control_data()[0]["slot"] == 3

    def test_kept_values_reach_the_response_arrays(self, interface):
        """
        The chart, the MQTT plan series and optimize_response.json are built from
        the response. Left as EOS sent it, they show "nothing to do" for 03:00
        while the control loop keeps charging.
        """
        response = self._response()
        self._examine_at(interface, 3, 59, 58, response=response)

        assert response["ac_charge"][3] == 0.8
        assert response["dc_charge"][3] == 0.0
        assert response["discharge_allowed"][3] == 0
        # The new plan's own slots are untouched.
        assert response["ac_charge"][4] == 0.5

    def test_response_is_untouched_when_nothing_is_kept(self, interface):
        """A run ending after the boundary is applied exactly as EOS sent it."""
        response = self._response()
        self._examine_at(interface, 4, 0, 1, response=response)

        assert response["ac_charge"] == self._response()["ac_charge"]

    def test_the_log_names_what_is_kept_and_what_is_new(self, interface, caplog):
        """The extraction logs 0.000 for 03:00 first; this line has to correct it."""
        with caplog.at_level(logging.INFO, logger="__main__"):
            self._examine_at(interface, 3, 59, 58)

        line = next(
            r.getMessage() for r in caplog.records if "Run ended before" in r.getMessage()
        )
        assert "03:00 keeps ac=0.800" in line
        assert "04:00 from this plan ac=0.500" in line


class TestAlignedRunEndsBeforeTheBoundary:
    """The quarter-aligned run is timed to finish before the boundary, not on it."""

    # From the #411 log: the previous run finished at 03:56:50, the aligned run
    # started 03:59:01 with a 59 s average and its answer came at 04:00:01.
    FINISHED = datetime(2026, 11, 23, 3, 56, 50)

    def test_it_finishes_twenty_seconds_before_the_hour(self, scheduler):
        """Finishing on the boundary meant usually finishing just after it."""
        start = scheduler.calculate_next_run_time(self.FINISHED, 59, 180)

        assert start == datetime(2026, 11, 23, 3, 58, 41)
        assert start + timedelta(seconds=59) == datetime(2026, 11, 23, 3, 59, 40)

    def test_the_log_names_the_planned_finish(self, scheduler, caplog):
        """The log line says when the run is planned to finish."""
        with caplog.at_level(logging.INFO, logger="__main__"):
            scheduler.calculate_next_run_time(self.FINISHED, 59, 180)

        assert any(
            "start 03:58:41, finish at 03:59:40" in r.getMessage()
            for r in caplog.records
        )
