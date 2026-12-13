"""
Unit tests for FroniusV2 inverter implementation.

Tests Fronius V2-specific functionality:
- SHA256 authentication attributes
- hash_utf8_md5/hash_utf8_sha256 and strip_dict utility functions
- User lowercase conversion
- Inverter data structure
- Configuration paths

Common interface compliance tests are inherited from BaseInverterTestSuite.
"""

# pylint: disable=import-error,redefined-outer-name,import-outside-toplevel,duplicate-code,too-few-public-methods

from unittest.mock import patch, MagicMock
import pytest
from src.interfaces.inverters.fronius_v2 import FroniusV2
from .base_inverter_tests import BaseInverterTestSuite
from .fronius_tests import FroniusInverterDataTestSuite, FroniusTimeOfUseTestSuite


# =========================================================================
# Test Configuration
# =========================================================================


class TestFroniusV2Base(BaseInverterTestSuite):
    """
    Base test suite for FroniusV2.
    Inherits common interface compliance tests from BaseInverterTestSuite.
    """

    inverter_class = FroniusV2  # type: ignore[assignment]
    minimal_config = {  # type: ignore[assignment]
        "address": "192.168.1.102",
        "type": "fronius_gen24",
        "user": "customer",
        "password": "test_password",
    }
    expected_extended_monitoring = True  # type: ignore[assignment]

    @classmethod
    def setup_mocks(cls, monkeypatch):
        """Set up mocks for FroniusV2 (requests.Session)."""
        monkeypatch.setattr(
            "src.interfaces.inverters.fronius_v2.requests.Session", lambda: None
        )


# =========================================================================
# Fronius V2-Specific Tests
# =========================================================================


class TestFroniusV2Authentication:
    """Tests for Fronius V2 SHA256 authentication attributes."""

    @pytest.fixture
    def fronius_instance(self):
        """Create FroniusV2 instance for testing."""
        config = {
            "address": "192.168.1.102",
            "user": "customer",
            "password": "test_password",
            "type": "fronius_gen24",
        }
        with patch("src.interfaces.inverters.fronius_v2.requests.Session"):
            return FroniusV2(config)

    def test_auth_attributes_initialized(self, fronius_instance):
        """Test that authentication-related attributes are initialized."""
        assert fronius_instance.subsequent_login is False
        assert fronius_instance.ncvalue_num == 1
        assert fronius_instance.algorithm == "SHA256"
        assert fronius_instance.login_attempts == 0

    def test_user_is_converted_to_lowercase(self):
        """Test that user field is always converted to lowercase."""
        config = {
            "address": "192.168.1.1",
            "user": "CUSTOMER",
            "password": "test",
            "type": "fronius_gen24",
        }
        with patch("src.interfaces.inverters.fronius_v2.requests.Session"):
            instance = FroniusV2(config)
            assert instance.user == "customer"


class TestFroniusV2InverterData(FroniusInverterDataTestSuite):
    """Tests for Fronius V2 inverter data structure."""

    @pytest.fixture
    def fronius_instance(self):
        """Create FroniusV2 instance for testing."""
        config = {"address": "192.168.1.102", "type": "fronius_gen24"}
        with patch("src.interfaces.inverters.fronius_v2.requests.Session"):
            return FroniusV2(config)


class TestFroniusV2HashingFunctions:
    """Tests for Fronius V2 hashing utility functions (MD5 and SHA256)."""

    def test_hash_utf8_md5_with_string(self):
        """Test hash_utf8_md5 function with string input."""
        from src.interfaces.inverters.fronius_v2 import hash_utf8_md5

        result = hash_utf8_md5("test")
        assert isinstance(result, str)
        assert len(result) == 32  # MD5 hash length

    def test_hash_utf8_md5_with_bytes(self):
        """Test hash_utf8_md5 function with bytes input."""
        from src.interfaces.inverters.fronius_v2 import hash_utf8_md5

        result = hash_utf8_md5(b"test")
        assert isinstance(result, str)
        assert len(result) == 32

    def test_hash_utf8_sha256_with_string(self):
        """Test hash_utf8_sha256 function with string input."""
        from src.interfaces.inverters.fronius_v2 import hash_utf8_sha256

        result = hash_utf8_sha256("test")
        assert isinstance(result, str)
        assert len(result) == 64  # SHA256 hash length

    def test_hash_utf8_sha256_with_bytes(self):
        """Test hash_utf8_sha256 function with bytes input."""
        from src.interfaces.inverters.fronius_v2 import hash_utf8_sha256

        result = hash_utf8_sha256(b"test")
        assert isinstance(result, str)
        assert len(result) == 64


class TestFroniusV2UtilityFunctions:
    """Tests for Fronius V2 utility functions (strip_dict)."""

    def test_strip_dict_removes_underscore_keys(self):
        """Test strip_dict removes keys starting with underscore."""
        from src.interfaces.inverters.fronius_v2 import strip_dict

        test_dict = {"key": "value", "_private": "hidden", "public": "visible"}
        result = strip_dict(test_dict)
        assert "key" in result
        assert "public" in result
        assert "_private" not in result

    def test_strip_dict_handles_non_dict_input(self):
        """Test strip_dict returns non-dict input unchanged."""
        from src.interfaces.inverters.fronius_v2 import strip_dict

        assert strip_dict("string") == "string"
        assert strip_dict(123) == 123
        assert strip_dict(None) is None


class TestFroniusV2Configuration:
    """Tests for Fronius V2 configuration handling."""

    def test_config_paths_are_set(self):
        """Test that configuration file paths are set."""
        from src.interfaces.inverters.fronius_v2 import (
            TIMEOFUSE_CONFIG_FILENAME,
            BATTERY_CONFIG_FILENAME,
        )

        assert "timeofuse_config.json" in TIMEOFUSE_CONFIG_FILENAME
        assert "battery_config.json" in BATTERY_CONFIG_FILENAME

    def test_initialization_with_minimal_config(self):
        """Test initialization with minimal configuration."""
        minimal_config = {"address": "192.168.1.1", "type": "fronius_gen24"}
        with patch("src.interfaces.inverters.fronius_v2.requests.Session"):
            instance = FroniusV2(minimal_config)
            assert instance.address == "192.168.1.1"
            assert instance.user == "customer"  # Default
            assert instance.min_soc == 5  # Default value

    def test_initialization_with_custom_user(self):
        """Test initialization with custom user that gets lowercased."""
        config = {
            "address": "192.168.1.1",
            "user": "MyUser",
            "type": "fronius_gen24",
        }
        with patch("src.interfaces.inverters.fronius_v2.requests.Session"):
            instance = FroniusV2(config)
            assert instance.user == "myuser"


class TestFroniusV2Algorithms:
    """Tests for Fronius V2 algorithm selection."""

    @pytest.fixture
    def fronius_instance(self):
        """Create FroniusV2 instance for testing."""
        config = {"address": "192.168.1.102", "type": "fronius_gen24"}
        with patch("src.interfaces.inverters.fronius_v2.requests.Session"):
            return FroniusV2(config)

    def test_algorithm_defaults_to_sha256(self, fronius_instance):
        """Test that algorithm defaults to SHA256."""
        assert fronius_instance.algorithm == "SHA256"


class TestFroniusV2TimeOfUseModes(FroniusTimeOfUseTestSuite):
    """
    Tests for the Time-of-Use (TOU) inverter mode methods.

    Verifies that set_mode_avoid_discharge() and set_mode_allow_discharge()
    send the correct TOU schedule entries to the Gen24 for every optimizer
    state combination (dc_charge / discharge_allowed).
    """

    @pytest.fixture
    def fronius(self):
        """Return a FroniusV2 instance with set_time_of_use mocked out."""
        config = {
            "address": "192.168.1.102",
            "type": "fronius_gen24",
            "max_pv_charge_rate": 5000,
            "max_grid_charge_rate": 3000,
        }
        with patch("src.interfaces.inverters.fronius_v2.requests.Session"):
            instance = FroniusV2(config)
        instance.set_time_of_use = MagicMock(return_value=True)
        return instance


class TestFroniusV2ForceDischarge:
    """
    Discharging into the grid (#249): one DISCHARGE_MIN rule at the planned power.

    The rule sits on the battery side, so it takes the battery's whole planned
    power - house and export - and a house drawing more is still covered.
    """

    @pytest.fixture
    def fronius(self):
        config = {
            "address": "192.168.1.102",
            "type": "fronius_gen24",
            "max_pv_charge_rate": 5000,
            "max_grid_charge_rate": 3000,
        }
        with patch("src.interfaces.inverters.fronius_v2.requests.Session"):
            instance = FroniusV2(config)
        instance.set_time_of_use = MagicMock(return_value=True)
        return instance

    def test_the_gen24_can_force_a_discharge(self, fronius):
        assert fronius.supports_force_discharge is True

    def test_one_discharge_min_rule_at_the_battery_power(self, fronius):
        fronius.set_mode_force_discharge(3000, 2700)

        fronius.set_time_of_use.assert_called_once()
        rules = fronius.set_time_of_use.call_args[0][0]
        assert len(rules) == 1
        assert rules[0]["ScheduleType"] == "DISCHARGE_MIN"
        assert rules[0]["Power"] == 3000
        assert rules[0]["Active"] is True
        assert rules[0]["TimeTable"] == {"Start": "00:00", "End": "23:59"}
        assert all(rules[0]["Weekdays"].values())

    def test_no_rule_of_another_mode_survives(self, fronius):
        # The list replaces every rule: no DISCHARGE_MAX 0 or CHARGE_MIN left over.
        fronius.set_mode_force_discharge(1500)
        types = {rule["ScheduleType"] for rule in fronius.set_time_of_use.call_args[0][0]}
        assert types == {"DISCHARGE_MIN"}

    def test_without_a_power_discharge_is_simply_allowed(self, fronius):
        fronius.set_mode_force_discharge(0)
        rules = fronius.set_time_of_use.call_args[0][0]
        assert [rule["ScheduleType"] for rule in rules] == ["CHARGE_MAX"]
