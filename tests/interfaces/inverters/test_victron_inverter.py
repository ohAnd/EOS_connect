"""
Unit tests for VictronInverter.

The tests use simulated Modbus to check register reads, writes and encoding,
forced grid charging, and discharge prevention in External Control, min_soc,
and pv_priority modes. PV priority tests cover ESS mode switching and
restoration, dynamic per-phase setpoints, keepalive writes, and read-only dry runs.

Common interface compliance tests are inherited from BaseInverterTestSuite.
"""

# pylint: disable=import-error,redefined-outer-name,import-outside-toplevel,too-few-public-methods

from __future__ import annotations

import logging
import struct
import threading
import time
import pytest

import src.interfaces.inverters.victron as victron_mod
from src.interfaces.inverters import VictronInverter
from src.interfaces.inverters.ccgx_registers_all import RegisterDef, Reg, REGISTERS
from .base_inverter_tests import BaseInverterTestSuite


# =========================================================================
# Mock Objects
# =========================================================================


class DummyResponse:
    """Minimal pymodbus-like response stub."""

    def __init__(self, registers=None, error: bool = False):
        """Initialize dummy response with registers and error flag."""
        self.registers = registers or []
        self._error = error

    def isError(self):  # pylint: disable=invalid-name
        """Return whether response indicates an error."""
        return self._error


class DummyModbusTcpClient:
    """Fake for pymodbus.client.ModbusTcpClient."""

    def __init__(self, host, port=502):
        """Initialize dummy Modbus TCP client."""
        self.host = host
        self.port = port
        self.connected = False
        self.closed = False
        self.last_read = None
        self.last_write = None
        self.next_response = DummyResponse([500], error=False)

    def connect(self):
        """Simulate connection to Modbus device."""
        self.connected = True
        return True

    def close(self):
        """Simulate closing Modbus connection."""
        self.closed = True
        self.connected = False

    def read_holding_registers(self, address, count, device_id=None, unit=None):
        """Simulate reading Modbus holding registers."""
        slave = unit if unit is not None else device_id
        self.last_read = {
            "address": int(address),
            "count": int(count),
            "unit": int(slave),
        }
        return self.next_response

    def write_register(self, address, value, device_id=None, unit=None):
        """Simulate writing single Modbus register."""
        slave = unit if unit is not None else device_id
        self.last_write = {
            "address": int(address),
            "values": [int(value)],
            "unit": int(slave),
        }
        return True

    def write_registers(self, address, values, device_id=None, unit=None):
        """Simulate writing multiple Modbus registers."""
        slave = unit if unit is not None else device_id
        self.last_write = {
            "address": int(address),
            "values": [int(v) for v in values],
            "unit": int(slave),
        }
        return True


# =========================================================================
# Base Test Suite Extension
# =========================================================================


class TestVictronInverterBase(BaseInverterTestSuite):
    """Tests common BaseInverter interface compliance for VictronInverter."""

    inverter_class = VictronInverter  # type: ignore[assignment]
    minimal_config = {"address": "192.168.1.50", "type": "victron"}  # type: ignore[assignment]
    expected_extended_monitoring = False  # type: ignore[assignment]

    @classmethod
    def setup_mocks(cls, monkeypatch):
        """Set up ModbusTcpClient mock before instantiation."""
        monkeypatch.setattr(
            victron_mod, "ModbusTcpClient", DummyModbusTcpClient, raising=True
        )


# =========================================================================
# Victron-Specific Tests
# =========================================================================


@pytest.fixture
def victron_config():
    """Victron configuration with all options."""
    return {
        "address": "192.168.1.50",
        "max_pv_charge_rate": 15000,
        "max_grid_charge_rate": 10000,
        "type": "victron",
    }


@pytest.fixture
def victron_instance(monkeypatch, victron_config):
    """Create VictronInverter instance with mocked Modbus client."""
    monkeypatch.setattr(
        victron_mod, "ModbusTcpClient", DummyModbusTcpClient, raising=True
    )
    return VictronInverter(victron_config)


class TestVictronModbusInitialization:
    """Test Victron-specific initialization (Modbus client setup)."""

    def test_client_is_created_and_connected(self, victron_instance):
        """Verify Modbus client is created and connected during init."""
        assert isinstance(victron_instance.client, DummyModbusTcpClient)
        assert victron_instance.client.connected is True
        assert victron_instance.unit_id == 100
        assert victron_instance.port == 502


class TestVictronFetchInverterData:
    """Test fetch_inverter_data with Modbus operations."""

    def test_fetch_inverter_data_reads_registers(self, monkeypatch, victron_instance):
        """Verify fetch_inverter_data calls read_registers."""
        calls = []

        def fake_read_registers(*_args, **_kwargs):  # pylint: disable=unused-argument
            calls.append((_args, _kwargs))
            return DummyResponse([500], error=False)

        monkeypatch.setattr(
            victron_instance, "read_registers", fake_read_registers, raising=True
        )

        result = victron_instance.fetch_inverter_data()

        assert calls, "fetch_inverter_data() did not call read_registers()"
        assert any(kwargs.get("unit") in (None, 100) for _, kwargs in calls)
        assert result is None or isinstance(result, (int, float, str, dict))

    def test_fetch_inverter_data_logs_error_on_modbus_error(
        self, monkeypatch, victron_instance, caplog
    ):
        """Verify error logging when Modbus response indicates an error."""

        def fake_read_registers(*_args, **_kwargs):  # pylint: disable=unused-argument
            return DummyResponse([], error=True)

        monkeypatch.setattr(
            victron_instance, "read_registers", fake_read_registers, raising=True
        )

        caplog.set_level(logging.ERROR)
        _ = victron_instance.fetch_inverter_data()

        assert any(
            rec.levelno >= logging.ERROR for rec in caplog.records
        ), "Expected ERROR log when Modbus isError()==True"


class TestVictronWriteRegister:
    """Test write_register with specific registers."""

    def test_write_register_writes_correct_address_and_value(self, victron_instance):
        """Verify write_register writes to correct Modbus address."""
        # Act: ESS max discharge current (fractional) = 49%
        victron_instance.write_register(
            unit=100,
            reg=Reg.SETTINGS_Settings_Cgwacs_MaxDischargePercentage,
            value=49,
        )

        # Assert: Dummy client recorded the write
        assert victron_instance.client.last_write == {
            "address": 2702,
            "values": [49],
            "unit": 100,
        }


class TestVictronStubMethods:
    """Test methods that are still stubs (raise NotImplementedError)."""

    def test_set_battery_mode_raises_not_implemented(self, victron_instance):
        """set_battery_mode is not yet implemented for Victron."""
        with pytest.raises(NotImplementedError):
            victron_instance.set_battery_mode("normal")

    def test_get_battery_info_raises_not_implemented(self, victron_instance):
        """get_battery_info is not yet implemented for Victron."""
        with pytest.raises(NotImplementedError):
            victron_instance.get_battery_info()


class TestVictronEncodeWords:
    """Test encode_words static method for various data types."""

    def test_uint16_no_scale(self):
        """Verify uint16 encoding with no scale applied."""
        reg = RegisterDef(address=1, count=1, type="uint16", scale=1.0)
        assert VictronInverter.encode_words(reg, 50) == [50]

    def test_int16_negative(self):
        """Verify int16 negative value encoding as two's complement."""
        reg = RegisterDef(address=1, count=1, type="int16", scale=1.0)
        assert VictronInverter.encode_words(reg, -1) == [0xFFFF]

    def test_uint32_big_endian(self):
        """Verify uint32 big-endian encoding across two words."""
        reg = RegisterDef(address=1, count=2, type="uint32", scale=1.0)
        assert VictronInverter.encode_words(reg, 0x11223344) == [
            0x1122,
            0x3344,
        ]

    def test_int32_negative_one(self):
        """Verify int32 negative value as two's complement across two words."""
        reg = RegisterDef(address=1, count=2, type="int32", scale=1.0)
        assert VictronInverter.encode_words(reg, -1) == [
            0xFFFF,
            0xFFFF,
        ]

    def test_float32_encoding(self):
        """Verify float32 IEEE 754 encoding across two words."""
        reg = RegisterDef(address=1, count=2, type="float32", scale=1.0)
        value = 12.5

        b = struct.pack(">f", float(value))
        expected = [int.from_bytes(b[0:2], "big"), int.from_bytes(b[2:4], "big")]

        assert VictronInverter.encode_words(reg, value) == expected

    def test_string_padded_to_word_count(self):
        """Verify string encoding padded to full word count with null bytes."""
        reg = RegisterDef(address=1, count=4, type="string[7]", scale=1.0)
        # 4 words => 8 bytes: "ABC" -> 41 42 43 00 00 00 00 00
        assert VictronInverter.encode_words(reg, "ABC") == [
            0x4142,
            0x4300,
            0x0000,
            0x0000,
        ]

    def test_inverse_scale_applied(self):
        """Verify inverse scale factor is applied during encoding."""
        reg = RegisterDef(address=1, count=1, type="uint16", scale=10.0)
        # decode multiplies by 10 => write must divide by 10
        assert VictronInverter.encode_words(reg, 50) == [5]

    @pytest.mark.parametrize(
        "type_name,value,expected",
        [
            ("uint64", 0x0102030405060708, [0x0102, 0x0304, 0x0506, 0x0708]),
            ("int64", -1, [0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF]),
        ],
    )
    def test_64bit_types(self, type_name, value, expected):
        """Verify uint64 and int64 encoding across four words."""
        reg = RegisterDef(address=1, count=4, type=type_name, scale=1.0)
        assert VictronInverter.encode_words(reg, value) == expected


class TestVictronForceCharge:
    """Test set_mode_force_charge with power-to-current calculation."""

    def test_set_mode_force_charge_sets_percentage_and_current(
        self, monkeypatch, victron_instance
    ):
        """Verify force charge writes VE.Bus setpoints."""
        # Track all register writes
        writes = []
        orig_write_register = victron_instance.client.write_register

        def spy_write_register(address, value, device_id=None, unit=None):
            slave = unit if unit is not None else device_id
            writes.append(
                {"address": int(address), "values": [int(value)], "unit": int(slave)}
            )
            return orig_write_register(address, value, device_id=device_id, unit=unit)

        monkeypatch.setattr(
            victron_instance.client, "write_register", spy_write_register, raising=True
        )

        # Mock write_register_verified to skip verification
        def fake_write_register_verified(reg, value, retries=0, delay_s=0.0):
            victron_instance.write_register(
                unit=victron_instance.unit_id, reg=reg, value=value
            )
            return True

        monkeypatch.setattr(
            victron_instance,
            "write_register_verified",
            fake_write_register_verified,
            raising=True,
        )

        # Act: Request force charge (500W distributed across 3 phases)
        victron_instance.set_mode_force_charge(500)

        # Assert: VE.Bus setpoints were written (addresses 37, 40, 41 on unit 227)
        # with value 167W (500W / 3 per phase ≈ 167W)
        assert {"address": 37, "values": [167], "unit": 227} in writes
        assert {"address": 40, "values": [167], "unit": 227} in writes
        assert {"address": 41, "values": [167], "unit": 227} in writes


class TestVictronAvoidDischargeExternalControl:
    """Test set_mode_avoid_discharge() with External Control + VE.Bus keepalive."""

    def test_set_mode_avoid_discharge_sets_hub4mode_and_starts_keepalive(
        self, monkeypatch, victron_instance
    ):
        """Verify avoid discharge mode sets Hub4Mode and starts VE.Bus keepalive."""
        calls_write_verified = []
        calls_write_holding = []
        calls_keepalive = []

        # --- spies ---
        def fake_write_register_verified(reg, value, retries=0, delay_s=0.0):
            calls_write_verified.append(
                {"reg": reg, "value": value, "retries": retries, "delay_s": delay_s}
            )
            return True

        def fake_write_holding_registers(unit, address, values):
            calls_write_holding.append(
                {"unit": int(unit), "address": int(address), "values": int(values)}
            )
            return True

        def fake_start_vebus_keepalive(targets, interval_s=0.5, unit=227):
            calls_keepalive.append(
                {
                    "targets": dict(targets),
                    "interval_s": float(interval_s),
                    "unit": int(unit),
                }
            )
            return True

        monkeypatch.setattr(
            victron_instance,
            "write_register_verified",
            fake_write_register_verified,
            raising=True,
        )
        monkeypatch.setattr(
            victron_instance,
            "write_holding_registers",
            fake_write_holding_registers,
            raising=True,
        )
        monkeypatch.setattr(
            victron_instance,
            "start_vebus_keepalive",
            fake_start_vebus_keepalive,
            raising=True,
        )

        # --- act ---
        victron_instance.set_mode_avoid_discharge()

        # --- assert: Hub4Mode set to external control (3) ---
        assert calls_write_verified, "Expected write_register_verified to be called"
        assert calls_write_verified[0]["reg"] == Reg.SETTINGS_Settings_Cgwacs_Hub4Mode
        assert calls_write_verified[0]["value"] == 3

        # --- assert: initial writes for the 3 VE.Bus phase setpoints ---
        expected_regs = [
            Reg.VEBUS_Hub4_L1_AcPowerSetpoint_37,
            Reg.VEBUS_Hub4_L2_AcPowerSetpoint_40,
            Reg.VEBUS_Hub4_L3_AcPowerSetpoint_41,
        ]
        expected_addrs = sorted([REGISTERS[r].address for r in expected_regs])

        assert len(calls_write_holding) == 3, "Expected exactly 3 initial VE.Bus writes"
        got_addrs = sorted([c["address"] for c in calls_write_holding])
        assert got_addrs == expected_addrs

        for c in calls_write_holding:
            assert c["unit"] == 227
            assert c["values"] == 0

        # --- assert: keepalive started once with correct params ---
        assert (
            len(calls_keepalive) == 1
        ), "Expected start_vebus_keepalive to be called once"
        ka = calls_keepalive[0]
        assert ka["unit"] == 227
        assert ka["interval_s"] == 1.0

        assert ka["targets"][Reg.VEBUS_Hub4_L1_AcPowerSetpoint_37] == 0
        assert ka["targets"][Reg.VEBUS_Hub4_L2_AcPowerSetpoint_40] == 0
        assert ka["targets"][Reg.VEBUS_Hub4_L3_AcPowerSetpoint_41] == 0


# =========================================================================
# Avoid discharge via ESS minimum SoC (issue #344)
# =========================================================================

ADDR_SOC = REGISTERS[Reg.SYSTEM_Dc_Battery_Soc].address  # 843
ADDR_BL_STATE = REGISTERS[Reg.SETTINGS_Settings_CGwacs_BatteryLife_State].address
ADDR_MIN_SOC = REGISTERS[
    Reg.SETTINGS_Settings_CGwacs_BatteryLife_MinimumSocLimit
].address  # 2901
ADDR_HUB4MODE = REGISTERS[Reg.SETTINGS_Settings_Cgwacs_Hub4Mode].address  # 2902


def _real_sleep(seconds: float) -> None:
    """Sleep for real - the min_soc fixture patches time.sleep to a no-op."""
    threading.Event().wait(seconds)


class StatefulModbusClient(DummyModbusTcpClient):
    """Modbus fake that remembers written registers, so readback works."""

    def __init__(self, host, port=502):
        """Start from a GX device in normal ESS with a 10 % minimum SoC."""
        super().__init__(host, port)
        self.store: dict[int, int] = {
            ADDR_SOC: 62,
            ADDR_BL_STATE: 10,
            ADDR_MIN_SOC: 100,  # raw: 10.0 %
            ADDR_HUB4MODE: 1,
        }
        self.writes: list[tuple[int, int]] = []

    def read_holding_registers(self, address, count, device_id=None, unit=None):
        """Return the stored word for the address (0 if never set)."""
        return DummyResponse([self.store.get(int(address), 0)] * int(count))

    def write_register(self, address, value, device_id=None, unit=None):
        """Store the word and log the write."""
        self.store[int(address)] = int(value)
        self.writes.append((int(address), int(value)))
        return True


@pytest.fixture
def make_min_soc_victron(monkeypatch):
    """Factory for a VictronInverter on the stateful fake, sleeps disabled."""
    monkeypatch.setattr(
        victron_mod, "ModbusTcpClient", StatefulModbusClient, raising=True
    )
    monkeypatch.setattr(victron_mod.time, "sleep", lambda _s: None)
    victron_mod.logger.setLevel(logging.INFO)

    made = []

    def _make(**extra):
        config = {
            "address": "192.168.1.50",
            "type": "victron",
            "victron_avoid_discharge_method": "min_soc",
            "battery_min_soc_percentage": 15,
        }
        config.update(extra)
        inv = VictronInverter(config)
        made.append(inv)
        return inv

    yield _make

    # A hold leaves a refresh thread running; a test that never allows discharge
    # again would hand it to the next one.
    for inv in made:
        inv._stop_min_soc_refresh()  # pylint: disable=protected-access


class TestVictronAvoidDischargeMinSoc:
    """Avoid discharge via the ESS minimum SoC instead of a 0 W setpoint."""

    def test_default_method_is_external_control(self, victron_instance):
        """Without the option, the tested 0 W external-control path stays."""
        assert victron_instance.avoid_discharge_method == "external_control"

    def test_unknown_method_falls_back_to_external_control(
        self, make_min_soc_victron, caplog
    ):
        """A typo must not silently enable an untested path."""
        with caplog.at_level(logging.WARNING):
            inv = make_min_soc_victron(victron_avoid_discharge_method="minsoc")
        assert inv.avoid_discharge_method == "external_control"
        assert "Unknown victron_avoid_discharge_method" in caplog.text

    def test_avoid_discharge_raises_min_soc_to_current_soc(
        self, make_min_soc_victron, monkeypatch
    ):
        """SoC 62 % -> reg 2901 raw 620; ESS mode untouched, no keepalive."""
        inv = make_min_soc_victron()
        client = inv.client
        keepalive_calls = []
        monkeypatch.setattr(
            inv, "start_vebus_keepalive", lambda *a, **k: keepalive_calls.append(a)
        )

        inv.set_mode_avoid_discharge()

        assert client.store[ADDR_MIN_SOC] == 620
        assert client.store[ADDR_HUB4MODE] == 1
        assert ADDR_HUB4MODE not in [addr for addr, _ in client.writes]
        assert not keepalive_calls
        assert inv._min_soc_override_active  # pylint: disable=protected-access

    def test_min_soc_never_below_restore_target(self, make_min_soc_victron):
        """At a SoC under the battery minimum, the minimum itself is held."""
        inv = make_min_soc_victron()
        inv.client.store[ADDR_SOC] = 8

        inv.set_mode_avoid_discharge()

        assert inv.client.store[ADDR_MIN_SOC] == 150

    def test_allow_discharge_restores_battery_min_soc(self, make_min_soc_victron):
        """Discharge allowed puts reg 2901 back to battery.min_soc_percentage."""
        inv = make_min_soc_victron()
        inv.set_mode_avoid_discharge()

        inv.set_mode_allow_discharge()

        assert inv.client.store[ADDR_MIN_SOC] == 150
        assert not inv._min_soc_override_active  # pylint: disable=protected-access

    def test_allow_discharge_after_restart_resets_raised_min_soc(
        self, make_min_soc_victron
    ):
        """A raised minimum left over from before a restart is reset, too."""
        inv = make_min_soc_victron()
        inv.client.store[ADDR_MIN_SOC] = 630  # override survived a restart

        inv.set_mode_allow_discharge()

        assert inv.client.store[ADDR_MIN_SOC] == 150

    def test_allow_discharge_skips_write_when_already_restored(
        self, make_min_soc_victron
    ):
        """No needless settings write when 2901 already holds the target."""
        inv = make_min_soc_victron()
        inv.client.store[ADDR_MIN_SOC] = 150

        inv.set_mode_allow_discharge()

        assert ADDR_MIN_SOC not in [addr for addr, _ in inv.client.writes]

    def test_avoid_discharge_after_force_charge_leaves_external_control(
        self, make_min_soc_victron
    ):
        """From force charge, ESS returns to normal mode before the hold."""
        inv = make_min_soc_victron()
        inv.set_mode_force_charge(3000)
        assert inv.client.store[ADDR_HUB4MODE] == 3

        inv.set_mode_avoid_discharge()
        inv.stop_vebus_keepalive(write_zero=False)

        assert inv.client.store[ADDR_HUB4MODE] == 1
        assert inv.client.store[ADDR_MIN_SOC] == 620
        hub4_write = max(
            i
            for i, (addr, val) in enumerate(inv.client.writes)
            if addr == ADDR_HUB4MODE and val == 1
        )
        min_soc_write = max(
            i for i, (addr, _) in enumerate(inv.client.writes) if addr == ADDR_MIN_SOC
        )
        assert hub4_write < min_soc_write

    def test_force_charge_releases_min_soc_hold(self, make_min_soc_victron):
        """Switching to grid charging does not leave the raised minimum behind."""
        inv = make_min_soc_victron()
        inv.set_mode_avoid_discharge()

        inv.set_mode_force_charge(3000)
        inv.stop_vebus_keepalive(write_zero=False)

        assert inv.client.store[ADDR_MIN_SOC] == 150

    def test_shutdown_restores_min_soc(self, make_min_soc_victron):
        """Shutdown resets reg 2901 before restoring the ESS mode."""
        inv = make_min_soc_victron()
        inv.set_mode_avoid_discharge()

        inv.shutdown()

        assert inv.client.store[ADDR_MIN_SOC] == 150
        assert inv.client.closed

    def test_min_soc_readback_compares_raw_words(self, make_min_soc_victron):
        """Reg 2901 is verified as raw tenths of a percent, not via decode().

        RegisterDef.decode() multiplies by the scalefactor, which would turn raw
        620 into 6200 and fail every verification.
        """
        inv = make_min_soc_victron()
        rdef = REGISTERS[Reg.SETTINGS_Settings_CGwacs_BatteryLife_MinimumSocLimit]
        assert rdef.decode([620]) != 62  # the trap this path avoids

        inv._write_min_soc_pct(62)  # pylint: disable=protected-access

        assert inv.client.store[ADDR_MIN_SOC] == 620
        assert inv._read_min_soc_pct() == 62  # pylint: disable=protected-access

    def test_missing_battery_min_soc_uses_default(self, make_min_soc_victron):
        """Without a battery minimum the restore target falls back to 5 %."""
        inv = make_min_soc_victron(battery_min_soc_percentage=None)
        assert inv.restore_min_soc_pct == 5.0

    def test_min_soc_follows_a_battery_that_charges_during_the_hold(
        self, make_min_soc_victron
    ):
        """DC-coupled PV charges on; the minimum has to come along.

        ESS allows discharge again a few percent above its minimum, so a minimum
        left at the SoC the hold started from ends the hold by itself.
        """
        inv = make_min_soc_victron()
        inv.set_mode_avoid_discharge()
        assert inv.client.store[ADDR_MIN_SOC] == 620

        inv.client.store[ADDR_SOC] = 70
        inv._raise_min_soc_to_soc()  # pylint: disable=protected-access

        assert inv.client.store[ADDR_MIN_SOC] == 700

    def test_a_dip_in_soc_does_not_lower_the_hold(self, make_min_soc_victron):
        """Ratchet up only - following the battery down would release it."""
        inv = make_min_soc_victron()
        inv.set_mode_avoid_discharge()

        inv.client.store[ADDR_SOC] = 58
        inv._raise_min_soc_to_soc()  # pylint: disable=protected-access

        assert inv.client.store[ADDR_MIN_SOC] == 620

    def test_a_standing_soc_writes_nothing(self, make_min_soc_victron):
        """Reg 2901 is a stored setting; an unchanged target must not rewrite it."""
        inv = make_min_soc_victron()
        inv.set_mode_avoid_discharge()
        writes_before = len(inv.client.writes)

        inv._raise_min_soc_to_soc()  # pylint: disable=protected-access

        assert len(inv.client.writes) == writes_before

    def test_the_refresh_loop_raises_the_minimum_on_its_own(
        self, make_min_soc_victron, monkeypatch
    ):
        """The hold keeps itself current without another mode change.

        raising=False on purpose: without the refresh this test is left stating
        the behaviour an implementation that never raises the minimum fails on,
        rather than erroring on a name it does not have. A renamed constant still
        fails it - the loop then ticks once a minute and the assert stands.
        """
        monkeypatch.setattr(
            victron_mod, "_MIN_SOC_REFRESH_INTERVAL_S", 0.01, raising=False
        )
        inv = make_min_soc_victron()
        inv.set_mode_avoid_discharge()

        inv.client.store[ADDR_SOC] = 75
        deadline = time.time() + 5.0
        while time.time() < deadline and inv.client.store[ADDR_MIN_SOC] != 750:
            _real_sleep(0.01)

        assert inv.client.store[ADDR_MIN_SOC] == 750

    def test_allow_discharge_stops_the_refresh(self, make_min_soc_victron, monkeypatch):
        """No tick may write the hold back onto a released device."""
        monkeypatch.setattr(victron_mod, "_MIN_SOC_REFRESH_INTERVAL_S", 0.01)
        inv = make_min_soc_victron()
        inv.set_mode_avoid_discharge()

        inv.set_mode_allow_discharge()
        assert inv._min_soc_refresh_thread is None  # pylint: disable=protected-access

        inv.client.store[ADDR_SOC] = 80
        _real_sleep(0.1)

        assert inv.client.store[ADDR_MIN_SOC] == 150

    def test_a_fresh_hold_starts_from_the_current_soc(self, make_min_soc_victron):
        """A hold ratcheted to 75 % must not pin the next one up there."""
        inv = make_min_soc_victron()
        inv.set_mode_avoid_discharge()
        inv.client.store[ADDR_SOC] = 75
        inv._raise_min_soc_to_soc()  # pylint: disable=protected-access
        inv.set_mode_allow_discharge()

        inv.client.store[ADDR_SOC] = 40
        inv.set_mode_avoid_discharge()

        assert inv.client.store[ADDR_MIN_SOC] == 400

    def test_a_failing_tick_leaves_the_hold_standing(
        self, make_min_soc_victron, monkeypatch, caplog
    ):
        """A modbus hiccup must not end the hold - the device keeps the minimum."""
        monkeypatch.setattr(victron_mod, "_MIN_SOC_REFRESH_INTERVAL_S", 0.01)
        inv = make_min_soc_victron()
        inv.set_mode_avoid_discharge()

        def _boom():
            raise RuntimeError("read error for SYSTEM_Dc_Battery_Soc")

        with caplog.at_level(logging.WARNING):
            monkeypatch.setattr(inv, "_raise_min_soc_to_soc", _boom)
            _real_sleep(0.1)

        assert inv.client.store[ADDR_MIN_SOC] == 620
        # pylint: disable-next=protected-access
        assert inv._min_soc_refresh_thread.is_alive()
        assert "Could not refresh ESS minimum SoC" in caplog.text


def test_pv_priority_updates_hold_targets(make_min_soc_victron, monkeypatch):
    """Use live PV and load, then increase import on discharge."""
    inv = make_min_soc_victron(
        victron_avoid_discharge_method="pv_priority",
        victron_house_load_min_w=100,
        victron_house_load_max_w=2000,
        victron_load_config={"load_sensor": "sensor.house_power"},
    )
    sample = {"state": "0.8", "unit": "kW"}
    monkeypatch.setattr(
        victron_mod, "fetch_remote_state_details", lambda *args, **kwargs: sample
    )
    phases = [0, 100, 700]
    inv.client.store[850] = 500
    monkeypatch.setattr(inv, "_read_gx_ac_out_loads", lambda: phases)
    keepalive = {}

    def capture(targets, **kwargs):
        keepalive.update(kwargs, targets=targets)

    monkeypatch.setattr(inv, "start_vebus_keepalive", capture)
    inv.set_mode_avoid_discharge()

    reader = keepalive["target_reader"]
    assert inv.client.store[ADDR_HUB4MODE] == 3
    assert inv.client.store[ADDR_MIN_SOC] == 100
    assert list(reader().values()) == [-167, -67, 533]
    inv.write_holding_registers(227, 37, -167)
    assert inv.client.store[37] == (-167) & 0xFFFF

    sample.update(state="1.1")
    phases[-1] = 1000
    assert list(reader().values()) == [-167, -67, 833]
    inv.client.store[842] = (-120) & 0xFFFF
    assert list(reader().values()) == [-157, -57, 843]

    inv.client.store[842] = 0
    for invalid_state in ("0.05", "2.01", "nan", "inf"):
        sample.update(state=invalid_state)
        with pytest.raises(ValueError, match="outside the configured"):
            reader()
    sample.update(state="1.1")
    assert list(reader().values()) == [-157, -57, 843]
    inv.client.store[850] = 200
    assert list(reader().values()) == [-57, 43, 943]
    inv.client.store[850] = 0xFFFF
    with pytest.raises(ValueError, match="GX DC PV power is unavailable"):
        reader()

    sample.update(unit="kWh")
    with pytest.raises(ValueError, match="live power"):
        reader()
    inv.set_mode_allow_discharge()
    assert inv.client.store[ADDR_HUB4MODE] == 1
    assert ADDR_MIN_SOC not in [address for address, _ in inv.client.writes]
    assert [value for address, value in inv.client.writes if address == ADDR_HUB4MODE] == [3, 1]


def test_pv_priority_keepalive_writes_setpoints(make_min_soc_victron, monkeypatch):
    """Run the keepalive and verify the Modbus setpoint written for each phase."""
    inv = make_min_soc_victron(
        victron_avoid_discharge_method="pv_priority",
        victron_load_config={"load_sensor": "sensor.house_power"},
    )
    inv.client.store[850] = 500
    monkeypatch.setattr(inv, "_read_gx_ac_out_loads", lambda: [0, 100, 700])
    monkeypatch.setattr(
        victron_mod,
        "fetch_remote_state_details",
        lambda *args, **kwargs: {"state": "800", "unit": "W"},
    )
    all_phases_written = threading.Event()
    write_register = inv.client.write_register
    expected = {37: (-167) & 0xFFFF, 40: (-67) & 0xFFFF, 41: 533}

    def track_write(address, value, device_id=None, unit=None):
        response = write_register(address, value, device_id, unit)
        if all(register in inv.client.store for register in expected):
            all_phases_written.set()
        return response

    monkeypatch.setattr(inv.client, "write_register", track_write)
    try:
        inv.set_mode_avoid_discharge()
        assert all_phases_written.wait(2)
        assert {register: inv.client.store[register] for register in expected} == expected
    finally:
        inv.set_mode_allow_discharge()


@pytest.mark.parametrize("failure", ["sample", "write"])
def test_pv_priority_stops_after_consecutive_failed_cycles(
    make_min_soc_victron, monkeypatch, caplog, failure
):
    """Abort after three bad cycles and restore the GX mode on the control loop."""
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")
    inv.client.store[850] = 500
    monkeypatch.setattr(inv, "_read_gx_ac_out_loads", lambda: [0, 100, 700])
    samples = []

    def read_load(*args, **kwargs):
        samples.append(None)
        return {"state": "unavailable" if failure == "sample" else "800", "unit": "W"}

    monkeypatch.setattr(victron_mod, "fetch_remote_state_details", read_load)
    if failure == "write":
        write_register = inv.client.write_register

        def reject_l2(address, value, device_id=None, unit=None):
            if address == 40 and len(samples) != 3:
                return DummyResponse([], error=True)
            return write_register(address, value, device_id, unit)

        monkeypatch.setattr(inv.client, "write_register", reject_l2)

    start = inv.start_vebus_keepalive
    monkeypatch.setattr(
        inv, "start_vebus_keepalive",
        lambda targets, **kwargs: start(targets, interval_s=0.01, **kwargs),
    )
    try:
        inv.set_mode_avoid_discharge()
        inv._vebus_keepalive_thread.join(timeout=2)
        assert not inv._vebus_keepalive_thread.is_alive()
        assert len(samples) == (3 if failure == "sample" else 6)
        assert "PV priority stopped after three failed cycles" in caplog.text
        inv.retry_pv_priority_restore()
        assert inv.client.store[ADDR_HUB4MODE] == 1
    finally:
        inv.set_mode_allow_discharge()


def test_pv_priority_leaves_existing_external_control(make_min_soc_victron, monkeypatch):
    """Start the keepalive in existing External Control and preserve that ESS mode."""
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")
    inv.client.store[ADDR_HUB4MODE] = 3
    keepalive = []
    monkeypatch.setattr(
        inv, "start_vebus_keepalive", lambda targets, **kwargs: keepalive.append(targets)
    )

    inv.set_mode_avoid_discharge()
    inv.set_mode_allow_discharge()

    assert len(keepalive) == 1
    assert inv.client.store[ADDR_HUB4MODE] == 3
    assert not inv.client.writes


@pytest.mark.parametrize("failure", ["save_ess_state", "write_register_verified"])
def test_pv_priority_aborts_failed_takeover(
    make_min_soc_victron, monkeypatch, caplog, failure
):
    """Warn and skip the keepalive if saving or switching the ESS mode fails."""
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")

    def fail(*args, **kwargs):
        raise RuntimeError("GX unavailable")

    def unexpected_keepalive(*args, **kwargs):
        pytest.fail("Keepalive started without a successful ESS takeover")

    monkeypatch.setattr(inv, failure, fail)
    monkeypatch.setattr(inv, "start_vebus_keepalive", unexpected_keepalive)

    inv.set_mode_avoid_discharge()

    assert "PV priority cannot hold: GX unavailable" in caplog.text
    assert inv.client.store[ADDR_HUB4MODE] == 1
    assert not inv.client.writes


def test_pv_priority_restores_unconfirmed_takeover(make_min_soc_victron, monkeypatch):
    """Retry restoring the ESS mode after a successful write loses its readback."""
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")
    read_raw_word = inv._read_raw_word
    verify = inv.write_register_verified

    def lose_readback(reg, value):
        inv.client.store[ADDR_HUB4MODE] = value
        monkeypatch.setattr(inv, "_read_raw_word", offline)
        raise RuntimeError("GX disconnected after the write")

    def offline(reg):
        raise RuntimeError("GX disconnected")

    monkeypatch.setattr(inv, "write_register_verified", lose_readback)
    inv.set_mode_avoid_discharge()
    assert inv.client.store[ADDR_HUB4MODE] == 3
    assert inv._vebus_keepalive_thread is None

    monkeypatch.setattr(inv, "_read_raw_word", read_raw_word)
    monkeypatch.setattr(inv, "write_register_verified", verify)
    inv.retry_pv_priority_restore()
    assert inv.client.store[ADDR_HUB4MODE] == 1
    assert not inv._pv_priority_restore_pending


@pytest.mark.parametrize("failure", ["_read_raw_word", "write_register_verified"])
def test_pv_priority_retries_restore_after_release(
    make_min_soc_victron, monkeypatch, caplog, failure
):
    """Release the hold even when reading or restoring the GX mode fails."""
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")

    def offline(*args, **kwargs):
        raise RuntimeError("GX unavailable")

    try:
        inv.set_mode_avoid_discharge()
        assert inv.client.store[ADDR_HUB4MODE] == 3
        assert inv._vebus_keepalive_thread is not None
        with monkeypatch.context() as unavailable:
            unavailable.setattr(inv, failure, offline)
            inv.set_mode_allow_discharge()
            assert inv._vebus_keepalive_thread is None
            assert inv._pv_priority_restore_pending
            assert inv.client.store[ADDR_HUB4MODE] == 3
            assert "PV priority ESS restore pending: GX unavailable" in caplog.text

        inv.retry_pv_priority_restore()
        assert inv.client.store[ADDR_HUB4MODE] == 1
        assert not inv._pv_priority_restore_pending
    finally:
        inv.set_mode_allow_discharge()


def test_pv_priority_rejects_reversed_load_limits(make_min_soc_victron, caplog):
    """Reject invalid limits without writing, and without raising into the
    control loop: an exception there would end change_control_state()."""
    inv = make_min_soc_victron(
        victron_avoid_discharge_method="pv_priority",
        victron_house_load_min_w=2000,
        victron_house_load_max_w=1000,
    )
    with caplog.at_level(logging.ERROR):
        inv.set_mode_avoid_discharge()
        inv.set_mode_avoid_discharge()
    assert not inv.client.writes
    assert inv._vebus_keepalive_thread is None  # pylint: disable=protected-access
    holds = [r for r in caplog.records if "PV priority cannot hold" in r.getMessage()]
    assert len(holds) == 2
    assert "0 <= min < max" in holds[0].getMessage()


@pytest.mark.parametrize(
    "limits",
    [
        {"victron_house_load_min_w": 2000, "victron_house_load_max_w": 1000},
        {"victron_house_load_min_w": 500, "victron_house_load_max_w": 500},
        {"victron_house_load_min_w": -1},
        {"victron_house_load_max_w": "lots"},
    ],
)
def test_pv_priority_dry_run_with_bad_limits_still_starts(
    make_min_soc_victron, caplog, limits
):
    """A bad setting used to stop the inverter from being created at all."""
    with caplog.at_level(logging.ERROR):
        inv = make_min_soc_victron(
            victron_avoid_discharge_method="pv_priority",
            victron_pv_priority_dry_run=True,
            **limits,
        )
    assert inv._vebus_keepalive_thread is None  # pylint: disable=protected-access
    assert "PV priority dry run not started" in caplog.text
    assert not inv.client.writes


def test_load_limits_are_not_checked_for_other_methods(make_min_soc_victron, caplog):
    """min_soc users never see the pv_priority fields; their values do not matter."""
    with caplog.at_level(logging.ERROR):
        make_min_soc_victron(
            victron_house_load_min_w=2000, victron_house_load_max_w=1000
        )
    assert "PV priority" not in caplog.text


def test_victron_planning_uses_gx_minimum_read_only(make_min_soc_victron):
    """Use the higher of the GX and configured SoC floors under the write lock."""
    inv = make_min_soc_victron(victron_write_lock=True)
    inv.client.store[ADDR_MIN_SOC] = 750
    assert inv.get_planning_min_soc(15) == 75
    assert inv.get_planning_min_soc(80) == 80
    assert not inv.client.writes


def test_planning_ignores_our_own_min_soc_hold(make_min_soc_victron):
    """The hold lifts 2901 to the SoC; planning with that would never end it."""
    inv = make_min_soc_victron()
    inv.client.store[ADDR_SOC] = 62
    inv.set_mode_avoid_discharge()
    assert inv.client.store[ADDR_MIN_SOC] == 620  # the hold is in force

    assert inv.get_planning_min_soc(10) == 15  # restore target, not 62

    inv.set_mode_allow_discharge()
    assert inv.get_planning_min_soc(10) == 15  # read back from the GX


def test_planning_falls_back_to_the_last_gx_minimum(make_min_soc_victron):
    """An unreadable 2901 must not pin the floor to the current SoC."""
    inv = make_min_soc_victron(victron_write_lock=True)
    inv.client.store[ADDR_MIN_SOC] = 300
    assert inv.get_planning_min_soc(15) == 30

    inv.client.store[ADDR_MIN_SOC] = 0xFFFF
    assert inv.get_planning_min_soc(15) == 30


def test_planning_uses_the_eos_minimum_without_any_gx_reading(make_min_soc_victron):
    """With no GX value seen yet, the EOS minimum is the floor."""
    inv = make_min_soc_victron(victron_write_lock=True)
    inv.client.store[ADDR_MIN_SOC] = 0xFFFF
    assert inv.get_planning_min_soc(15) == 15


def test_pv_priority_dry_run_logs_without_writing(
    make_min_soc_victron, monkeypatch, caplog
):
    """The live preview runs from startup and leaves the Modbus device read-only."""
    sampled = threading.Event()

    class DryRunClient(StatefulModbusClient):
        """Report 500 W live PV before the preview thread starts."""

        def __init__(self, host, port=502):
            super().__init__(host, port)
            self.store[850] = 500
            self.store[842] = (-60) & 0xFFFF
            self.store[ADDR_MIN_SOC] = 750

        def read_holding_registers(self, address, count, device_id=None, unit=None):
            if address == 878 and count == 6:
                return DummyResponse([0, 100, 0, 200, 0, 97])
            if address == 12 and count == 3 and device_id == 227:
                return DummyResponse([9, 20, 6])
            if address == 23 and count == 3 and device_id == 227:
                return DummyResponse([10, 20, 10])
            return super().read_holding_registers(address, count, device_id, unit)

    def read_load(*args, **kwargs):
        sampled.set()
        return {"state": "800", "unit": "W"}

    monkeypatch.setattr(victron_mod, "fetch_remote_state_details", read_load)
    monkeypatch.setattr(victron_mod, "ModbusTcpClient", DryRunClient)
    inv = make_min_soc_victron(
        victron_avoid_discharge_method="pv_priority",
        victron_pv_priority_dry_run=True,
    )
    try:
        assert sampled.wait(2)
        inv.set_mode_avoid_discharge()
        inv.set_mode_avoid_discharge()
        inv.set_mode_allow_discharge()
        inv.set_mode_force_charge(3000)
        with pytest.raises(RuntimeError, match="register writes are disabled"):
            inv.write_holding_registers(227, 37, 100)
    finally:
        inv.shutdown()

    assert "live DC PV=500 W, house load=800 W" in caplog.text
    for register, phase, watts in ((37, "L1", -62), (40, "L2", 38), (41, "L3", -65)):
        assert f"register {register} ({phase})={watts} W" in caplog.text
    assert "DC contribution target=161.7 W per phase" in caplog.text
    assert "Preview only, nothing sent" in caplog.text
    assert caplog.text.count("Discharge not allowed. Would save") == 1
    assert "switch register 2902 to External Control (3)" in caplog.text
    assert "Discharge allowed. Would stop sending setpoints and restore" in caplog.text
    assert inv.client.store[ADDR_HUB4MODE] == 1
    assert "GX ESS minimum SoC=75%" in caplog.text
    assert "GX ESS mode=1 (GX control)" in caplog.text
    assert "DC supplies about 50 W to the critical loads" in caplog.text
    assert "GX AC-Out total=397 W" in caplog.text
    assert "VE.Bus AC-In=350 W, AC-Out=400 W, AC-Out minus AC-In=+50 W" in caplog.text
    assert "battery discharge 60 W exceeds 50 W" in caplog.text
    assert "Reading unit" not in caplog.text
    assert not inv.client.writes
    assert inv.client.closed


def test_victron_write_lock_is_independent_of_dry_run(make_min_soc_victron):
    """Allow Modbus reads while blocking writes even with dry run disabled."""
    inv = make_min_soc_victron(victron_write_lock=True)
    assert inv.read_registers(ADDR_SOC).registers == [62]
    inv.set_mode_avoid_discharge()
    inv.set_mode_force_charge(3000)
    inv.set_mode_allow_discharge()
    with pytest.raises(RuntimeError, match="register writes are disabled"):
        inv.write_holding_registers_new(100, ADDR_MIN_SOC, 200)
    inv.shutdown()
    assert not inv.client.writes
    assert inv.client.closed


def test_pv_priority_warns_on_every_hold_it_cannot_enforce(
    make_min_soc_victron, monkeypatch, caplog
):
    """Warn once per hold if the GX leaves External Control."""
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")
    keepalive = {}
    monkeypatch.setattr(
        inv,
        "start_vebus_keepalive",
        lambda targets, **kwargs: keepalive.update(kwargs),
    )
    inv.client.store[ADDR_HUB4MODE] = 1

    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            inv.client.store[ADDR_HUB4MODE] = 3
            inv.set_mode_avoid_discharge()
            inv.client.store[ADDR_HUB4MODE] = 1
            reader = keepalive["target_reader"]
            assert reader() == {}
            assert reader() == {}  # repeated samples stay quiet

    warnings = [
        r for r in caplog.records if "PV priority cannot hold" in r.getMessage()
    ]
    assert len(warnings) == 2
    assert all(r.levelno == logging.WARNING for r in warnings)
    assert not inv.client.writes


@pytest.mark.parametrize(
    "blocking", [{"victron_write_lock": True}, {"victron_pv_priority_dry_run": True}]
)
def test_discharge_to_grid_writes_nothing_while_writes_are_blocked(
    make_min_soc_victron, blocking
):
    """The write lock and the dry run cover discharging into the grid too.

    Without the guard the verified ESS-mode write raised "register writes are
    disabled" on every switch to discharge to grid.
    """
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority", **blocking)
    assert inv.set_mode_force_discharge(3000) is False
    inv.set_mode_allow_discharge()
    assert not inv.client.writes


def test_dry_run_discharge_to_grid_ends_the_previewed_hold(
    make_min_soc_victron, caplog
):
    """Like grid charging, a discharge to grid ends the hold the dry run previews."""
    inv = make_min_soc_victron(
        victron_avoid_discharge_method="pv_priority", victron_pv_priority_dry_run=True
    )
    inv.set_mode_avoid_discharge()
    with caplog.at_level(logging.INFO, logger=victron_mod.logger.name):
        inv.set_mode_force_discharge(3000)
    assert "DRY RUN: Discharge to grid requested" in caplog.text
    # pylint: disable-next=protected-access
    assert not inv._dry_run_hold


def test_discharge_to_grid_waits_for_a_pending_pv_priority_restore(
    make_min_soc_victron,
):
    """While the previous ESS mode is not back, nothing new is switched on."""
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")
    # pylint: disable-next=protected-access
    inv._pv_priority_restore_pending = True
    assert inv.set_mode_force_discharge(3000) is False
    assert ADDR_HUB4MODE not in [address for address, _ in inv.client.writes]


def test_discharge_to_grid_stops_the_pv_priority_hold_first(
    make_min_soc_victron, monkeypatch
):
    """The hold's live setpoints must not run on next to the discharge setpoint."""
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")
    calls = []
    # pylint: disable-next=protected-access
    inv._vebus_target_reader = lambda: {}
    monkeypatch.setattr(
        inv,
        "stop_vebus_keepalive",
        lambda **kwargs: calls.append(("stop", kwargs.get("write_zero"))),
    )
    monkeypatch.setattr(
        inv, "start_vebus_keepalive", lambda *args, **kwargs: calls.append(("start",))
    )
    inv.set_mode_force_discharge(3000)
    assert calls == [("stop", False), ("start",)]


class TestVictronForceDischarge:
    """
    Discharging into the grid (#249): ESS external control with a negative VE.Bus
    setpoint per phase, kept alive like the forced charge.

    The setpoint sits at the Multi's AC input, so it takes the export share. The
    registers are int16 and go out as their two's complement.
    """

    PHASES = [
        Reg.VEBUS_Hub4_L1_AcPowerSetpoint_37,
        Reg.VEBUS_Hub4_L2_AcPowerSetpoint_40,
        Reg.VEBUS_Hub4_L3_AcPowerSetpoint_41,
    ]

    @pytest.fixture
    def spies(self, monkeypatch, victron_instance):
        calls = {"verified": [], "holding": [], "keepalive": [], "save": 0}

        def fake_verified(reg, value, retries=0, delay_s=0.0):
            calls["verified"].append((reg, value))
            return True

        def fake_holding(unit, address, values):
            calls["holding"].append((int(unit), int(address), int(values)))
            return True

        def fake_keepalive(targets, interval_s=0.5, unit=227):
            calls["keepalive"].append((dict(targets), float(interval_s), int(unit)))
            return True

        def fake_save(unit=100, overwrite=False):
            calls["save"] += 1

        monkeypatch.setattr(victron_instance, "write_register_verified", fake_verified)
        monkeypatch.setattr(victron_instance, "write_holding_registers", fake_holding)
        monkeypatch.setattr(victron_instance, "start_vebus_keepalive", fake_keepalive)
        monkeypatch.setattr(victron_instance, "save_ess_state", fake_save)
        return calls

    @staticmethod
    def _signed(word):
        return word - 0x10000 if word & 0x8000 else word

    def test_the_multi_can_force_a_discharge(self, victron_instance):
        assert victron_instance.supports_force_discharge is True

    def test_external_control_with_a_negative_setpoint_per_phase(
        self, victron_instance, spies
    ):
        victron_instance.set_mode_force_discharge(3000, 2400)

        assert spies["save"] == 1
        assert spies["verified"] == [(Reg.SETTINGS_Settings_Cgwacs_Hub4Mode, 3)]
        addresses = sorted(REGISTERS[r].address for r in self.PHASES)
        assert sorted(a for _, a, _ in spies["holding"]) == addresses
        assert {self._signed(v) for _, _, v in spies["holding"]} == {-800}
        assert all(unit == 227 for unit, _, _ in spies["holding"])

    def test_the_setpoint_is_kept_alive(self, victron_instance, spies):
        victron_instance.set_mode_force_discharge(3000, 2400)

        (targets, interval, unit), = spies["keepalive"]
        assert set(targets) == set(self.PHASES)
        assert {self._signed(v) for v in targets.values()} == {-800}
        assert all(0 <= v <= 0xFFFF for v in targets.values()), "a Modbus word"
        assert (interval, unit) == (1.0, 227)

    def test_without_an_export_share_the_battery_power_is_used(
        self, victron_instance, spies
    ):
        victron_instance.set_mode_force_discharge(1500)
        assert {self._signed(v) for _, _, v in spies["holding"]} == {-500}

    def test_nothing_to_export_allows_discharge(self, monkeypatch, victron_instance, spies):
        allowed = []
        monkeypatch.setattr(
            victron_instance, "set_mode_allow_discharge", lambda: allowed.append(1)
        )
        victron_instance.set_mode_force_discharge(3000, 0)
        assert allowed == [1]
        assert not spies["holding"]

    def test_a_min_soc_hold_is_released_first(self, monkeypatch, victron_instance, spies):
        released = []
        victron_instance._min_soc_override_active = True
        monkeypatch.setattr(victron_instance, "_restore_min_soc", lambda: released.append(1))
        victron_instance.set_mode_force_discharge(3000, 2400)
        assert released == [1]

    def test_shutdown_stops_the_keepalive_before_restoring(
        self, monkeypatch, victron_instance
    ):
        order = []
        monkeypatch.setattr(
            victron_instance,
            "stop_vebus_keepalive",
            lambda write_zero=True: order.append(("stop", write_zero)),
        )
        monkeypatch.setattr(
            victron_instance,
            "restore_ess_state",
            lambda **kwargs: order.append(("restore",)),
        )
        monkeypatch.setattr(victron_instance, "disconnect", lambda: None)
        victron_instance.shutdown()
        assert order[:2] == [("stop", True), ("restore",)]


class GxBatteryLifeClient(StatefulModbusClient):
    """A GX device that runs the BatteryLife state machine itself.

    With BatteryLife disabled it shows 10 while the battery is above the minimum
    SoC and 11 at it, whatever was written - which is what a real system did to a
    restored 11 after a night of charging.
    """

    battery_above_minimum = True

    def write_register(self, address, value, device_id=None, unit=None):
        """Store the write, then let the state machine have the last word."""
        super().write_register(address, value, device_id=device_id, unit=unit)
        if int(address) == ADDR_BL_STATE and int(value) in (10, 11, 12):
            self.store[ADDR_BL_STATE] = 10 if self.battery_above_minimum else 11
        return True


class TestVictronRestoreBatteryLifeState:
    """Restoring the ESS baseline must survive the GX device moving the state."""

    @pytest.fixture
    def gx_victron(self, monkeypatch):
        """A VictronInverter on the state-machine fake, sleeps disabled."""
        monkeypatch.setattr(
            victron_mod, "ModbusTcpClient", GxBatteryLifeClient, raising=True
        )
        monkeypatch.setattr(victron_mod.time, "sleep", lambda _s: None)
        inv = VictronInverter({"address": "192.168.1.50", "type": "victron"})
        yield inv
        inv.stop_vebus_keepalive(write_zero=False)

    def test_a_state_saved_at_minimum_soc_restores_after_charging(self, gx_victron):
        """Saved 11 at an empty battery, restored into a charged one: reads 10."""
        gx_victron.client.store[ADDR_BL_STATE] = 11
        gx_victron.set_mode_force_charge(3000)
        assert gx_victron.client.store[ADDR_HUB4MODE] == 3

        gx_victron.set_mode_allow_discharge()

        assert gx_victron.client.store[ADDR_HUB4MODE] == 1
        assert gx_victron.client.store[ADDR_BL_STATE] == 10

    def test_the_group_is_written_by_its_first_member(self, gx_victron):
        """12 is a state the device reports, 10 is the one it takes as a write."""
        gx_victron.client.store[ADDR_BL_STATE] = 12
        gx_victron.save_ess_state()
        gx_victron.client.writes.clear()

        gx_victron.restore_ess_state()

        assert (ADDR_BL_STATE, 10) in gx_victron.client.writes
        assert (ADDR_BL_STATE, 12) not in gx_victron.client.writes

    def test_a_restore_into_a_still_empty_battery_is_accepted(self, gx_victron):
        """Saved 10, battery at the minimum on restore: 11 is the same setting."""
        gx_victron.save_ess_state()
        gx_victron.client.battery_above_minimum = False

        gx_victron.restore_ess_state()

        assert gx_victron.client.store[ADDR_BL_STATE] == 11

    def test_batterylife_enabled_is_restored_as_enabled(self, gx_victron):
        """A state from the BatteryLife group goes back as 1, not as 10."""
        gx_victron.client.store[ADDR_BL_STATE] = 4
        gx_victron.save_ess_state()

        gx_victron.restore_ess_state()

        assert gx_victron.client.store[ADDR_BL_STATE] == 1

    def test_an_unexpected_readback_is_logged_and_not_raised(
        self, gx_victron, monkeypatch, caplog
    ):
        """Hub4Mode is back already; a stray BatteryLife state must not raise."""
        gx_victron.save_ess_state()
        monkeypatch.setattr(
            gx_victron.client,
            "write_register",
            lambda address, value, device_id=None, unit=None: True,
        )
        gx_victron.client.store[ADDR_BL_STATE] = 9

        with caplog.at_level(logging.WARNING, logger=victron_mod.logger.name):
            gx_victron.restore_ess_state()

        assert "leaving it as the GX device set it" in caplog.text

    @pytest.mark.parametrize("shown", [0, 10, 11, 12])
    def test_a_gx_showing_any_disabled_state_is_restored_without_a_warning(
        self, gx_victron, shown, caplog
    ):
        """0 ("unused, BatteryLife disabled") belongs with 10-12: written as 10, read as any."""
        gx_victron.client.store[ADDR_BL_STATE] = 10
        gx_victron.save_ess_state()
        gx_victron.client.battery_above_minimum = True
        original = GxBatteryLifeClient.write_register

        def show(client, address, value, device_id=None, unit=None):
            original(client, address, value, device_id=device_id, unit=unit)
            if int(address) == ADDR_BL_STATE:
                client.store[ADDR_BL_STATE] = shown
            return True

        gx_victron.client.write_register = show.__get__(gx_victron.client)

        with caplog.at_level(logging.WARNING, logger=victron_mod.logger.name):
            gx_victron.restore_ess_state()

        assert (ADDR_BL_STATE, 10) in gx_victron.client.writes
        assert "leaving it as the GX device set it" not in caplog.text

    def test_a_saved_0_is_restored_as_10(self, gx_victron):
        """0 is for reading only; the group's value to write is 10."""
        gx_victron.client.store[ADDR_BL_STATE] = 0
        gx_victron.save_ess_state()
        gx_victron.client.writes.clear()

        gx_victron.restore_ess_state()

        assert (ADDR_BL_STATE, 10) in gx_victron.client.writes
        assert (ADDR_BL_STATE, 0) not in gx_victron.client.writes


def _restore_pending_after_a_hold(inv, monkeypatch):
    """A PV priority hold released while the GX does not answer: restore pending."""

    def offline(*args, **kwargs):
        raise RuntimeError("GX unavailable")

    inv.set_mode_avoid_discharge()
    with monkeypatch.context() as unavailable:
        unavailable.setattr(inv, "write_register_verified", offline)
        inv.set_mode_allow_discharge()
    # pylint: disable-next=protected-access
    assert inv._pv_priority_restore_pending


def _spy(inv, monkeypatch, name):
    calls = []
    original = getattr(inv, name)

    def spy(*args):
        calls.append(args)
        return original(*args)

    monkeypatch.setattr(inv, name, spy)
    return calls


def test_a_charge_turned_away_by_a_pending_restore_follows_it(
    make_min_soc_victron, monkeypatch
):
    """A short Modbus outage at the start of a night window must not cost the window.

    The charge used to be dropped while the previous ESS mode was still to be
    restored, and nothing sent it again until the next state change.
    """
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")
    try:
        _restore_pending_after_a_hold(inv, monkeypatch)
        charges = _spy(inv, monkeypatch, "set_mode_force_charge")

        inv.set_mode_force_charge(5000)
        assert inv.client.store[ADDR_HUB4MODE] == 3  # still the hold's mode
        assert charges == [(5000,)]

        inv.retry_pv_priority_restore()
        # pylint: disable-next=protected-access
        assert not inv._pv_priority_restore_pending
        assert charges == [(5000,), (5000,)]
        assert inv._vebus_keepalive_thread is not None  # charging setpoints run

        inv.retry_pv_priority_restore()
        assert len(charges) == 2  # replayed once, not on every pass
    finally:
        inv.set_mode_allow_discharge()


def test_a_later_allow_discharge_drops_the_waiting_charge(
    make_min_soc_victron, monkeypatch
):
    """Only the latest command counts - the plan has moved on."""
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")
    try:
        _restore_pending_after_a_hold(inv, monkeypatch)
        charges = _spy(inv, monkeypatch, "set_mode_force_charge")

        inv.set_mode_force_charge(5000)
        inv.set_mode_allow_discharge()  # restore goes through here

        assert charges == [(5000,)]
        assert inv.client.store[ADDR_HUB4MODE] == 1
        assert inv._vebus_keepalive_thread is None
    finally:
        inv.set_mode_allow_discharge()


def test_a_discharge_to_grid_turned_away_follows_the_restore(
    make_min_soc_victron, monkeypatch
):
    inv = make_min_soc_victron(victron_avoid_discharge_method="pv_priority")
    try:
        _restore_pending_after_a_hold(inv, monkeypatch)
        discharges = _spy(inv, monkeypatch, "set_mode_force_discharge")

        assert inv.set_mode_force_discharge(3000, 2000) is False
        inv.retry_pv_priority_restore()

        assert discharges == [(3000, 2000), (3000, 2000)]
    finally:
        inv.set_mode_allow_discharge()
