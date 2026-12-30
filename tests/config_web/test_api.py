"""
Unit tests for the REST API Blueprint.
"""

import json
from unittest.mock import patch

import pytest
from flask import Flask
from src.config_web.store import ConfigStore
from src.config_web.schema import ConfigSchema
from src.config_web.api import config_bp, init_api
from src.config_web.migration import migrate_yaml_to_store
from src.config_web.merger import build_merged_config


def _sample_config():
    """Minimal config dict."""
    return {
        "load": {
            "source": "homeassistant", "url": "http://ha:8123",
            "access_token": "tok", "load_sensor": "sensor.power",
            "car_charge_load_sensor": "", "additional_load_1_sensor": "",
            "additional_load_1_runtime": 0, "additional_load_1_consumption": 0,
        },
        "eos": {
            "source": "eos_server", "server": "192.168.1.1", "port": 8503,
            "timeout": 180, "time_frame": 3600,
            "dyn_override_discharge_allowed_pv_greater_load": False,
            "pv_battery_charge_control_enabled": False,
        },
        "price": {
            "source": "default", "token": "tok", "fixed_price_adder_ct": 0,
            "relative_price_multiplier": 0, "feed_in_price": 0.0,
            "negative_price_switch": False, "energyforecast_enabled": False,
            "energyforecast_token": "demo", "energyforecast_market_zone": "DE-LU",
        },
        "battery": {
            "source": "homeassistant", "url": "http://ha:8123", "access_token": "tok",
            "soc_sensor": "sensor.soc", "capacity_wh": 10000,
            "charge_efficiency": 0.88, "discharge_efficiency": 0.88,
            "max_charge_power_w": 5000, "min_soc_percentage": 5,
            "max_soc_percentage": 100, "charging_curve_enabled": True,
            "sensor_battery_temperature": "", "price_ct_kwh_accu": 0.0,
            "price_euro_per_wh_sensor": "", "price_calculation_enabled": False,
            "price_update_interval": 900, "price_history_lookback_hours": 96,
            "battery_power_sensor": "", "pv_power_sensor": "", "grid_power_sensor": "",
            "load_power_sensor": "", "price_sensor": "",
            "charging_threshold_w": 50.0, "grid_charge_threshold_w": 100.0,
            "battery_price_include_feedin": False,
        },
        "pv_forecast_source": {"source": "akkudoktor", "api_key": ""},
        "pv_forecast": [{"name": "R", "lat": 48.0, "lon": 9.0, "azimuth": 90,
                         "tilt": 30, "power": 4600, "powerInverter": 5000,
                         "inverterEfficiency": 0.9, "horizon": "10", "resource_id": ""}],
        "inverter": {"type": "default", "address": "192.168.1.12",
                     "user": "c", "password": "p",
                     "max_grid_charge_rate": 5000, "max_pv_charge_rate": 5000},
        "evcc": {"url": "http://yourEVCCserver:7070"},
        "mqtt": {"enabled": False, "broker": "ha", "port": 1883,
                 "user": "u", "password": "p", "tls": False,
                 "ha_mqtt_auto_discovery": True,
                 "ha_mqtt_auto_discovery_prefix": "homeassistant"},
        "refresh_time": 3, "time_zone": "Europe/Berlin",
        "eos_connect_web_port": 8081, "log_level": "info", "request_timeout": 10,
    }


class _FakeModule:
    """Minimal stand-in for ConfigWebModule to satisfy API references."""

    def __init__(self, config, store, schema):
        self._config = config
        self._store = store
        self._schema = schema
        self.notified = []

    def get_config(self):
        """Return current merged config."""
        return build_merged_config(self._config, self._store, self._schema)

    def resolved_values(self):
        """Values the merge derives rather than stores, as the real module does."""
        resolved = {}
        build_merged_config(
            self._config, self._store, self._schema, resolved_out=resolved
        )
        return resolved

    def resolve_pending(self, pending):
        """What the merge would derive if *pending* were saved, as the real one does."""
        resolved = {}
        build_merged_config(
            self._config,
            self._store,
            self._schema,
            resolved_out=resolved,
            pending=pending,
        )
        return resolved

    def rebuild_config(self):
        """No-op for tests."""

    def notify_config_changed(self, key, old_value, new_value):
        """Record hot-reload notifications so tests can assert they were fired."""
        self.notified.append((key, old_value, new_value))


@pytest.fixture(name="client")
def client_fixture(tmp_path):
    """Create a Flask test client with the config blueprint."""
    app = Flask(__name__)
    app.config["TESTING"] = True

    schema = ConfigSchema()
    store = ConfigStore(str(tmp_path / "test.db"))
    store.open()

    config = _sample_config()
    migrate_yaml_to_store(config, store, schema)

    module = _FakeModule(config, store, schema)
    init_api(store, schema, module)
    app.register_blueprint(config_bp)

    with app.test_client() as c:
        # Handed to tests that need to inspect what the API did to the store or
        # which hot-reload notifications it fired.
        c.store = store
        c.module = module
        yield c

    store.close()


class TestConfigAPI:
    """Tests for the config REST API."""

    def test_get_schema(self, client):
        """GET /api/config/schema should return schema JSON with fields and sections."""
        resp = client.get("/api/config/schema")
        assert resp.status_code == 200
        data = resp.get_json()
        assert isinstance(data, dict)
        assert "fields" in data
        assert "sections" in data
        assert len(data["fields"]) > 50
        assert isinstance(data["sections"], dict)
        assert "data_source" in data["sections"]

    def test_get_config(self, client):
        """GET /api/config/ should return current config."""
        resp = client.get("/api/config/")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "load" in data
        assert "battery" in data

    def test_get_section(self, client):
        """GET /api/config/section/eos should return EOS config."""
        resp = client.get("/api/config/section/eos")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "server" in data

    def test_get_section_unknown(self, client):
        """GET /api/config/section/nonexistent should return 404."""
        resp = client.get("/api/config/section/nonexistent")
        assert resp.status_code == 404

    def test_update_config(self, client):
        """PUT /api/config/ should update values and report hot_reloaded."""
        resp = client.put(
            "/api/config/",
            data=json.dumps({"price.feed_in_price": 0.12}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert "price.feed_in_price" in data["updated"]
        # feed_in_price has hot_reload=True and no restart_required label
        assert "price.feed_in_price" in data["hot_reloaded"]
        assert "price.feed_in_price" not in data.get("restart_required", [])

    def test_update_invalid_key(self, client):
        """PUT /api/config/ with unknown key should return 422."""
        resp = client.put(
            "/api/config/",
            data=json.dumps({"fake.key": "nope"}),
            content_type="application/json",
        )
        assert resp.status_code == 422

    def test_validate_valid(self, client):
        """POST /api/config/validate with valid data should return valid."""
        resp = client.post(
            "/api/config/validate",
            data=json.dumps({"battery.capacity_wh": 15000}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is True

    def test_validate_invalid_range(self, client):
        """POST /api/config/validate with out-of-range value should fail."""
        resp = client.post(
            "/api/config/validate",
            data=json.dumps({"battery.capacity_wh": -5}),
            content_type="application/json",
        )
        assert resp.status_code == 422
        data = resp.get_json()
        assert data["valid"] is False

    def test_export(self, client):
        """GET /api/config/export should return all store data."""
        resp = client.get("/api/config/export")
        assert resp.status_code == 200
        data = resp.get_json()
        assert isinstance(data, dict)
        assert len(data) > 0

    def test_import_config(self, client):
        """POST /api/config/import should import flat key/value pairs."""
        payload = {"battery.capacity_wh": 20000, "eos.port": 9999}
        resp = client.post(
            "/api/config/import",
            data=json.dumps(payload),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["imported"] == 2

        # Verify values were actually stored
        resp2 = client.get("/api/config/export")
        exported = resp2.get_json()
        assert exported["battery.capacity_wh"] == 20000
        assert exported["eos.port"] == 9999

    def test_import_invalid_body(self, client):
        """POST /api/config/import with non-dict body should return 400."""
        resp = client.post(
            "/api/config/import",
            data=json.dumps([1, 2, 3]),
            content_type="application/json",
        )
        assert resp.status_code == 400

    def test_password_masking_in_get_config(self, client):
        """GET /api/config/ should mask password fields."""
        # Set a password value first
        client.put(
            "/api/config/",
            data=json.dumps({"price.token": "my_secret_token"}),
            content_type="application/json",
        )
        resp = client.get("/api/config/")
        data = resp.get_json()
        assert data["price"]["token"] == "********"

    def test_password_masking_in_section(self, client):
        """GET /api/config/section/inverter should mask password fields."""
        client.put(
            "/api/config/",
            data=json.dumps({"inverter.password": "secret123"}),
            content_type="application/json",
        )
        resp = client.get("/api/config/section/inverter")
        data = resp.get_json()
        assert data["password"] == "********"

    def test_the_inverters_derived_token_is_masked(self, client):
        """A Home Assistant inverter gets the data source's token copied in by the
        merge. It has no field of its own, so the schema cannot mark it - and both
        read routes handed out the long-lived token in clear text."""
        resp = client.put(
            "/api/config/",
            data=json.dumps(
                {
                    "data_source.type": "homeassistant",
                    "data_source.url": "http://ha:8123",
                    "data_source.access_token": "ha_long_lived_token",
                    "inverter.type": "homeassistant",
                }
            ),
            content_type="application/json",
        )
        assert resp.status_code == 200
        section = client.get("/api/config/section/inverter").get_json()
        everything = client.get("/api/config/").get_json()
        assert section["token"] == "********"
        assert everything["inverter"]["token"] == "********"
        assert "ha_long_lived_token" not in json.dumps(everything)

    def test_a_managed_loads_token_is_masked_in_every_entry(self, client):
        """Lists used to pass through unmasked, so ``GET /api/config/`` handed out
        each managed load's data_token while the section route masked it."""
        client.store.set_batch(
            {
                "managed_loads.0.id": "pool",
                "managed_loads.0.name": "Pool",
                "managed_loads.0.type": "pool_heatpump",
                "managed_loads.0.data_token": "pool_load_secret",
                "managed_loads.1.id": "sauna",
                "managed_loads.1.name": "Sauna",
                "managed_loads.1.type": "sauna",
            }
        )

        loads = client.get("/api/config/").get_json()["managed_loads"]

        assert loads[0]["data_token"] == "********"
        assert loads[0]["name"] == "Pool"
        assert loads[1].get("data_token", "") == ""
        assert "pool_load_secret" not in json.dumps(loads)

    def test_the_settings_page_still_reads_the_real_token(self, client):
        """It loads from /export and saves what it read: a masked value there would be
        written back as the token. Only the read routes mask."""
        client.store.set("managed_loads.0.data_token", "pool_load_secret")

        exported = client.get("/api/config/export").get_json()

        assert exported["managed_loads.0.data_token"] == "pool_load_secret"

    def test_empty_password_not_masked(self, client):
        """Empty password should show as empty, not asterisks."""
        client.put(
            "/api/config/",
            data=json.dumps({"inverter.password": ""}),
            content_type="application/json",
        )
        resp = client.get("/api/config/section/inverter")
        data = resp.get_json()
        assert data["password"] == ""

    def test_restart_required_endpoint(self, client):
        """GET /api/config/restart-required should return fields list."""
        resp = client.get("/api/config/restart-required")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "fields" in data
        assert isinstance(data["fields"], list)

    def test_update_restart_required_field(self, client):
        """PUT with restart_required field should report it in response."""
        resp = client.put(
            "/api/config/",
            data=json.dumps({"mqtt.broker": "new-broker"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert "mqtt.broker" in data["restart_required"]
        assert "mqtt.broker" not in data["hot_reloaded"]

    def test_update_multiple_values(self, client):
        """PUT with multiple values should update all."""
        resp = client.put(
            "/api/config/",
            data=json.dumps({
                "battery.capacity_wh": 15000,
                "eos.port": 7050,
                "price.feed_in_price": 0.10,
            }),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data["updated"]) == 3

    def test_wizard_status(self, client):
        """GET /api/config/wizard-status should report wizard as completed after migration."""
        resp = client.get("/api/config/wizard-status")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["completed"] is True
        assert data["pending"] is False

    def test_timeseries_sensor_name_change_triggers_preflight(self, client, monkeypatch):
        """
        Test that changing sensor name on existing timeseries config triggers pre-flight validation.
        
        This validates the fix for the issue where changing sensor_name on an already-configured
        timeseries didn't trigger the pre-flight test, allowing invalid sensor names to be saved.
        """
        import requests

        # Mock successful response for valid sensor
        def mock_get_valid(*args, **kwargs):
            class MockResponse:
                status_code = 200
                def json(self):
                    from datetime import datetime, timedelta, timezone

                    midnight = datetime.now(timezone.utc).replace(
                        hour=12, minute=0, second=0, microsecond=0
                    )
                    return {
                        'state': 'available',
                        'attributes': {
                            'data': [
                                {
                                    'start': midnight.isoformat(),
                                    'end': (midnight + timedelta(hours=1)).isoformat(),
                                    'value': 0.25,
                                },
                                {
                                    'start': (midnight + timedelta(hours=1)).isoformat(),
                                    'end': (midnight + timedelta(hours=2)).isoformat(),
                                    'value': 0.30,
                                },
                            ]
                        }
                    }
                def raise_for_status(self):
                    pass
            return MockResponse()

        # Mock response for invalid sensor (404)
        def mock_get_invalid(*args, **kwargs):
            exc = requests.exceptions.HTTPError()
            exc.response = type('obj', (object,), {
                'status_code': 404,
                'reason': 'Not Found'
            })()
            raise exc

        # Step 1: Set up working timeseries config with valid sensor
        monkeypatch.setattr('requests.get', mock_get_valid)
        resp1 = client.put(
            "/api/config/",
            data=json.dumps({
                "price.source": "timeseries",
                "price.use_ha_central_data_source": True,
                "price.ha_sensor_name": "sensor.valid_prices",
                "data_source.url": "http://ha:8123",
                "data_source.access_token": "test_token",
            }),
            content_type="application/json",
        )
        assert resp1.status_code == 200, f"Setup failed: {resp1.get_json()}"

        # Step 2: Try to change sensor name to invalid one (should trigger pre-flight and fail)
        monkeypatch.setattr('requests.get', mock_get_invalid)
        resp2 = client.put(
            "/api/config/",
            data=json.dumps({
                "price.ha_sensor_name": "sensor.invalid_prices",
            }),
            content_type="application/json",
        )
        
        # Should get 422 error because pre-flight test failed
        assert resp2.status_code == 422, f"Expected 422, got {resp2.status_code}: {resp2.get_json()}"
        data = resp2.get_json()
        assert "errors" in data
        assert any("invalid_prices" in str(e.get("error", "")) for e in data["errors"]), \
            f"Error message should mention the invalid sensor name. Got: {data['errors']}"

        # Step 3: Verify the invalid config was NOT saved by changing back to valid sensor
        monkeypatch.setattr('requests.get', mock_get_valid)
        resp3 = client.put(
            "/api/config/",
            data=json.dumps({
                "price.ha_sensor_name": "sensor.valid_prices",
            }),
            content_type="application/json",
        )
        assert resp3.status_code == 200, f"Reverting to valid sensor failed: {resp3.get_json()}"
        
        # Get current config to verify valid sensor name is still set
        resp4 = client.get("/api/config/")
        current = resp4.get_json()
        assert current["price"]["ha_sensor_name"] == "sensor.valid_prices", \
            "Config should revert to valid sensor name"


def test_price_fixed_24h_array_validation_count(client):
    """Test that fixed_24h_array must contain exactly 24 values."""
    # Test: Too few values (12) should fail
    resp = client.put(
        "/api/config/",
        data=json.dumps({
            "price.source": "fixed_24h",
            "price.fixed_24h_array": "10,11,12,13,14,15,16,17,18,19,20,21",  # 12 values
        }),
        content_type="application/json",
    )
    assert resp.status_code == 422, "Should reject array with fewer than 24 values"
    errors = resp.get_json()["errors"]
    assert any("24" in e.get("error", "") for e in errors), \
        "Error should mention exactly 24 values"


def test_price_fixed_24h_array_validation_too_many(client):
    """Test that fixed_24h_array rejects more than 24 values."""
    # Test: Too many values (30) should fail
    resp = client.put(
        "/api/config/",
        data=json.dumps({
            "price.source": "fixed_24h",
            "price.fixed_24h_array": ",".join(str(10 + i * 0.5) for i in range(30)),  # 30 values
        }),
        content_type="application/json",
    )
    assert resp.status_code == 422, "Should reject array with more than 24 values"
    errors = resp.get_json()["errors"]
    assert any("24" in e.get("error", "") for e in errors), \
        "Error should mention exactly 24 values"


def test_price_fixed_24h_array_validation_exact(client):
    """Test that fixed_24h_array accepts exactly 24 values."""
    # Exactly 24 values should succeed
    valid_array = ",".join(str(10 + i * 0.5) for i in range(24))
    resp = client.put(
        "/api/config/",
        data=json.dumps({
            "price.source": "fixed_24h",
            "price.fixed_24h_array": valid_array,
        }),
        content_type="application/json",
    )
    assert resp.status_code == 200, f"Should accept 24 values: {resp.get_json()}"
    assert resp.get_json().get("success") is True, "Save should succeed"


def test_price_fixed_24h_array_non_numeric(client):
    """Test that fixed_24h_array must contain only numeric values."""
    # Non-numeric value should fail
    resp = client.put(
        "/api/config/",
        data=json.dumps({
            "price.source": "fixed_24h",
            "price.fixed_24h_array": "10,11,abc,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33",
        }),
        content_type="application/json",
    )
    assert resp.status_code == 422, "Should reject non-numeric values"
    errors = resp.get_json()["errors"]
    assert any("numeric" in e.get("error", "").lower() for e in errors), \
        "Error should mention numeric values"


def test_price_fixed_24h_array_required_when_source_fixed(client):
    """Test that fixed_24h_array is required when source is fixed_24h."""
    # Empty array should fail when source is fixed_24h
    resp = client.put(
        "/api/config/",
        data=json.dumps({
            "price.source": "fixed_24h",
            "price.fixed_24h_array": "",
        }),
        content_type="application/json",
    )
    assert resp.status_code == 422, "Should reject empty array when source is fixed_24h"
    errors = resp.get_json()["errors"]
    assert any("required" in e.get("error", "").lower() for e in errors), \
        "Error should indicate field is required"


def test_price_fixed_24h_array_not_required_other_source(client):
    """Test that fixed_24h_array is not validated when source is not fixed_24h."""
    # Should allow any value when source is not fixed_24h
    resp = client.put(
        "/api/config/",
        data=json.dumps({
            "price.source": "default",
            "price.fixed_24h_array": "10,20,30",  # Only 3 values, but not used
        }),
        content_type="application/json",
    )
    assert resp.status_code == 200, "Should accept array when source is not fixed_24h"


def test_price_fixed_24h_array_whitespace_handling(client):
    """Test that fixed_24h_array handles whitespace correctly."""
    # Whitespace in values should be trimmed
    resp = client.put(
        "/api/config/",
        data=json.dumps({
            "price.source": "fixed_24h",
            "price.fixed_24h_array": "10.5 , 11.2 , 12.3 , 13.1 , 14.2 , 15.3 , 16.1 , 17.2 , 18.3 , 19.1 , 20.2 , 21.3 , 22.1 , 23.2 , 24.3 , 25.1 , 26.2 , 27.3 , 28.1 , 29.2 , 30.3 , 31.1 , 32.2 , 33.3",  # 24 values with spaces
        }),
        content_type="application/json",
    )
    assert resp.status_code == 200, "Should accept 24 values with whitespace"


def test_price_fixed_24h_array_zero_and_negative(client):
    """Test that fixed_24h_array accepts zero and negative values."""
    # Zero and negative values should be valid (they affect grid discharge prices)
    valid_array = ",".join(["-5.2" if i % 3 == 0 else "0" if i % 3 == 1 else str(10 + i * 0.5) for i in range(24)])
    resp = client.put(
        "/api/config/",
        data=json.dumps({
            "price.source": "fixed_24h",
            "price.fixed_24h_array": valid_array,
        }),
        content_type="application/json",
    )
    assert resp.status_code == 200, "Should accept zero and negative numeric values"


@pytest.fixture(name="fresh_client")
def fresh_client_fixture(tmp_path):
    """Create a Flask test client with NO migration (fresh install)."""
    app = Flask(__name__)
    app.config["TESTING"] = True

    schema = ConfigSchema()
    store = ConfigStore(str(tmp_path / "fresh.db"))
    store.open()

    config = _sample_config()
    config["pv_forecast"] = []
    module = _FakeModule(config, store, schema)
    init_api(store, schema, module)
    app.register_blueprint(config_bp)

    with app.test_client() as c:
        # Same handles the configured ``client`` exposes, so tests can check what the
        # API actually did to the store.
        c.store = store
        c.module = module
        yield c

    store.close()


class TestWizardAPI:
    """Tests for the setup wizard endpoints."""

    def test_wizard_pending_on_fresh_install(self, fresh_client):
        """Fresh install (no migration, no wizard) should be pending."""
        resp = fresh_client.get("/api/config/wizard-status")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["pending"] is True
        assert data["completed"] is False
        assert data["migrated"] is False

    def test_wizard_not_pending_after_migration(self, client):
        """Migrated install should not be pending."""
        resp = client.get("/api/config/wizard-status")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["pending"] is False
        assert data["migrated"] is True

    def test_save_location_based_pv_installation_succeeds(self, fresh_client):
        """Saving a location-based PV source with an indexed pv_forecast entry should succeed."""
        payload = {
            "pv_forecast_source.source": "openmeteo",
            "pv_forecast.0.name": "Roof",
            "pv_forecast.0.lat": 48.0,
            "pv_forecast.0.lon": 9.0,
            "pv_forecast.0.azimuth": 90,
            "pv_forecast.0.tilt": 30,
            "pv_forecast.0.power": 4600,
            "pv_forecast.0.powerInverter": 5000,
            "pv_forecast.0.inverterEfficiency": 0.9,
            "pv_forecast.0.horizon": "10",
        }

        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert "pv_forecast.0.name" in data["updated"]

        resp2 = fresh_client.get("/api/config/")
        merged = resp2.get_json()
        assert isinstance(merged["pv_forecast"], list)
        assert len(merged["pv_forecast"]) == 1
        assert merged["pv_forecast"][0]["name"] == "Roof"

    def test_save_location_based_source_without_installations_blocks(self, fresh_client):
        """Saving a location-based source without PV installations should return unmet dependencies."""
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"pv_forecast_source.source": "openmeteo"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is False
        assert data["unmet_dependencies"]
        assert any(dep["field"] == "pv_forecast" for dep in data["unmet_dependencies"])

    def test_save_pv_installation_after_location_source_succeeds(self, fresh_client):
        """After saving a location-based source, adding a pv_forecast entry later should succeed."""
        resp1 = fresh_client.put(
            "/api/config/",
            data=json.dumps({"pv_forecast_source.source": "openmeteo"}),
            content_type="application/json",
        )
        assert resp1.status_code == 200
        assert resp1.get_json()["success"] is False

        resp2 = fresh_client.put(
            "/api/config/",
            data=json.dumps({
                "pv_forecast.0.name": "Roof",
                "pv_forecast.0.lat": 48.0,
                "pv_forecast.0.lon": 9.0,
                "pv_forecast.0.azimuth": 90,
                "pv_forecast.0.tilt": 30,
                "pv_forecast.0.power": 4600,
                "pv_forecast.0.powerInverter": 5000,
                "pv_forecast.0.inverterEfficiency": 0.9,
                "pv_forecast.0.horizon": "10",
            }),
            content_type="application/json",
        )
        assert resp2.status_code == 200
        assert resp2.get_json()["success"] is True

        resp3 = fresh_client.get("/api/config/")
        merged = resp3.get_json()
        assert len(merged["pv_forecast"]) == 1
        assert merged["pv_forecast"][0]["name"] == "Roof"

    def test_wizard_complete_marks_done(self, fresh_client):
        """POST /api/config/wizard-complete should mark wizard as completed."""
        resp = fresh_client.post("/api/config/wizard-complete")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["completed"] is True

        # Verify status is now completed and not pending
        resp2 = fresh_client.get("/api/config/wizard-status")
        data2 = resp2.get_json()
        assert data2["pending"] is False
        assert data2["completed"] is True

    def test_wizard_complete_idempotent(self, fresh_client):
        """Calling wizard-complete twice should succeed both times."""
        fresh_client.post("/api/config/wizard-complete")
        resp = fresh_client.post("/api/config/wizard-complete")
        assert resp.status_code == 200
        assert resp.get_json()["completed"] is True


class TestImportAppliesChanges:
    """
    Import must behave like a save, not a raw database write.

    ``ConfigStore.import_dict`` wrote straight to SQL, so an imported config never
    reached the running interfaces and never raised the restart banner.  These pin the
    behaviour that replaced it.
    """

    def test_import_fires_hot_reload_notifications(self, client):
        """Imported values must be replayed to the hot-reload callbacks."""
        client.module.notified.clear()
        resp = client.post(
            "/api/config/import",
            data=json.dumps({"price.feed_in_price": 0.42}),
            content_type="application/json",
        )
        assert resp.status_code == 200

        notified = dict((k, v) for k, _o, v in client.module.notified)
        assert notified.get("price.feed_in_price") == 0.42

    def test_import_skips_notification_for_unchanged_values(self, client):
        """A key already holding the imported value must not trigger a reload."""
        client.post(
            "/api/config/import",
            data=json.dumps({"price.feed_in_price": 0.42}),
            content_type="application/json",
        )
        client.module.notified.clear()
        client.post(
            "/api/config/import",
            data=json.dumps({"price.feed_in_price": 0.42}),
            content_type="application/json",
        )
        assert [k for k, _o, _n in client.module.notified] == []

    def test_import_records_restart_pending(self, client):
        """A restart_required field must raise the banner that survives a reload."""
        resp = client.post(
            "/api/config/import",
            data=json.dumps({"eos_connect_web_port": 8099}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert "eos_connect_web_port" in resp.get_json()["restart_required"]

        resp2 = client.get("/api/config/restart-required")
        assert "eos_connect_web_port" in resp2.get_json()["fields"]

    def test_import_reports_hot_reloaded_fields(self, client):
        """Hot-reloadable fields are reported separately from restart-required ones."""
        resp = client.post(
            "/api/config/import",
            data=json.dumps({"price.feed_in_price": 0.11}),
            content_type="application/json",
        )
        data = resp.get_json()
        assert "price.feed_in_price" in data["hot_reloaded"]
        assert data["restart_required"] == []

    def test_import_skips_invalid_values_without_aborting(self, client):
        """An out-of-range value is reported and skipped; the rest still imports."""
        resp = client.post(
            "/api/config/import",
            data=json.dumps(
                {"battery.min_soc_percentage": 9999, "battery.capacity_wh": 15000}
            ),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["imported"] == 1
        assert [e["key"] for e in data["invalid"]] == ["battery.min_soc_percentage"]

        exported = client.get("/api/config/export").get_json()
        assert exported["battery.capacity_wh"] == 15000
        assert exported["battery.min_soc_percentage"] != 9999

    def test_import_reports_a_value_that_cannot_be_coerced(self, client):
        """
        Validation and coercion are separate gates, and both must be survivable.

        A field with no validation rules skips the range checks entirely, so a value of
        the wrong shape only fails later when it is coerced to the column's type. That
        must be reported like any other rejected value, not raise a 500.
        """
        resp = client.post(
            "/api/config/import",
            data=json.dumps(
                {"price.feed_in_price": "not a number", "battery.capacity_wh": 14000}
            ),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["imported"] == 1
        assert [e["key"] for e in data["invalid"]] == ["price.feed_in_price"]
        assert data["invalid"][0]["error"] == "Expected a number"

    def test_import_does_not_echo_exception_text(self, client):
        """
        The rejection message must not carry the exception's own text.

        float("...") puts the offending value into its message, and returning that in an
        HTTP response is information exposure through an exception (CodeQL). The detail
        belongs in the log; the response gets a stable, actionable message.
        """
        resp = client.post(
            "/api/config/import",
            data=json.dumps({"price.feed_in_price": "sekrit-looking-value"}),
            content_type="application/json",
        )

        body = resp.get_data(as_text=True)
        assert "could not convert" not in body
        assert "sekrit-looking-value" not in body
        assert resp.get_json()["invalid"][0]["error"] == "Expected a number"

    def test_import_does_not_count_metadata_as_skipped(self, client):
        """Backup metadata is not a setting and not an unknown key either."""
        resp = client.post(
            "/api/config/import",
            data=json.dumps(
                {
                    "_format": "eos-connect-backup",
                    "_version": 1,
                    "battery.capacity_wh": 12345,
                }
            ),
            content_type="application/json",
        )
        data = resp.get_json()
        assert data["imported"] == 1
        assert data["skipped"] == 0

    def test_import_still_counts_unknown_keys(self, client):
        """Genuinely unrecognised keys remain reported as skipped."""
        resp = client.post(
            "/api/config/import",
            data=json.dumps({"there.is.no.such.key": 1, "battery.capacity_wh": 11000}),
            content_type="application/json",
        )
        data = resp.get_json()
        assert data["imported"] == 1
        assert data["skipped"] == 1

    def test_config_import_reports_but_ignores_yield_history(self, client):
        """A full backup dropped here restores settings and names what it left alone."""
        resp = client.post(
            "/api/config/import",
            data=json.dumps(
                {
                    "_format": "eos-connect-backup",
                    "battery.capacity_wh": 17000,
                    "pv_yield_history": [{"timestamp": "2026-08-19T06:00:00+00:00"}],
                }
            ),
            content_type="application/json",
        )
        data = resp.get_json()
        assert data["imported"] == 1
        assert data["skipped"] == 0
        assert data["ignored_datasets"] == ["pv_yield_history"]

    def test_config_import_is_merge_only(self, client):
        """The config-scoped endpoint never removes settings absent from the file."""
        resp = client.post(
            "/api/config/import",
            data=json.dumps({"battery.capacity_wh": 16000}),
            content_type="application/json",
        )
        assert resp.get_json()["removed"] == []
        exported = client.get("/api/config/export").get_json()
        assert exported["eos.port"] == 8503


class TestApplySettingsReplaceMode:
    """Replace mode is the exact inverse of export — no more, no less."""

    def _apply(self, client, data, mode):
        from src.config_web.api import apply_settings

        with client.application.test_request_context():
            return apply_settings(data, mode=mode)

    def test_replace_removes_stale_keys(self, client):
        """Settings absent from the file are removed, not left behind."""
        exported = client.get("/api/config/export").get_json()
        assert "eos.port" in exported

        payload = {k: v for k, v in exported.items() if k != "eos.port"}
        result = self._apply(client, payload, "replace")

        assert "eos.port" in result["removed"]
        assert "eos.port" not in client.get("/api/config/export").get_json()

    def test_replace_preserves_internal_keys(self, client):
        """Wiping _wizard_completed would pop the setup wizard after every restore."""
        client.post("/api/config/wizard-complete")
        assert client.get("/api/config/wizard-status").get_json()["completed"] is True

        self._apply(client, {"battery.capacity_wh": 20000}, "replace")

        assert client.get("/api/config/wizard-status").get_json()["completed"] is True

    def test_replace_leaves_unschemad_keys_alone(self, client):
        """The raw pv_forecast list is a merger fallback, not a stale setting."""
        client.store.set("pv_forecast", [{"name": "legacy"}])
        self._apply(client, {"battery.capacity_wh": 20000}, "replace")
        assert client.store.has_key("pv_forecast")

    def test_replace_drops_surplus_pv_installations(self, client):
        """Restoring a one-installation backup must remove the second installation."""
        client.store.set("pv_forecast.1.name", "second")
        exported = client.get("/api/config/export").get_json()
        assert "pv_forecast.1.name" in exported

        payload = {k: v for k, v in exported.items() if not k.startswith("pv_forecast.1.")}
        result = self._apply(client, payload, "replace")

        assert "pv_forecast.1.name" in result["removed"]

    def test_replace_notifies_removed_keys_with_default(self, client):
        """A removed key reverts to its schema default; interfaces must be told."""
        exported = client.get("/api/config/export").get_json()
        payload = {k: v for k, v in exported.items() if k != "price.feed_in_price"}

        client.module.notified.clear()
        self._apply(client, payload, "replace")

        notified = dict((k, v) for k, _o, v in client.module.notified)
        assert "price.feed_in_price" in notified
        assert notified["price.feed_in_price"] == 0.0

    def test_replace_round_trip_is_stable(self, client):
        """Exporting and replacing with the same file must change nothing."""
        exported = client.get("/api/config/export").get_json()
        result = self._apply(client, exported, "replace")

        assert result["removed"] == []
        assert result["invalid"] == []
        assert client.get("/api/config/export").get_json() == exported


class TestRefusedSavesWriteNothing:
    """
    A save the API refuses must leave the database alone.

    ``PUT /api/config/`` answers an unmet cross-field dependency with HTTP 200 and
    ``success: false`` — "cannot save". It used to write every value in the request
    first and check afterwards, so the caller was told the save had not happened while
    the database said it had. On a fresh install that meant a wizard run could half-land
    a configuration nobody had approved.
    """

    def test_a_refused_save_stores_none_of_the_request(self, fresh_client):
        """Not the field at fault, and not the unrelated ones alongside it."""
        before = dict(fresh_client.store.get_all())

        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({
                "pv_forecast_source.source": "solcast",  # needs a resource_id
                "battery.capacity_wh": 99999,            # innocent bystander
            }),
            content_type="application/json",
        )

        assert resp.status_code == 200
        assert resp.get_json()["success"] is False
        assert fresh_client.store.get_all() == before

    def test_the_refusal_names_the_field(self, fresh_client):
        """The caller has to be able to say what is missing."""
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"pv_forecast_source.source": "solcast"}),
            content_type="application/json",
        )

        unmet = resp.get_json()["unmet_dependencies"]
        assert [d["requires"] for d in unmet] == ["pv_forecast_source.resource_id"]

    def test_a_location_source_needs_an_installation(self, fresh_client):
        """A fresh install has none, so akkudoktor alone cannot be saved."""
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"pv_forecast_source.source": "akkudoktor"}),
            content_type="application/json",
        )

        assert resp.get_json()["success"] is False
        assert [d["field"] for d in resp.get_json()["unmet_dependencies"]] == ["pv_forecast"]

    def test_the_built_in_source_needs_no_installation(self, fresh_client):
        """
        The counterpart, and the path a click-through install takes: "default" is
        configuration-free by design, so it must save on its own. Blocking it here
        would leave the wizard's own preselected answer unsaveable.
        """
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"pv_forecast_source.source": "default"}),
            content_type="application/json",
        )

        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        assert not [
            k for k in fresh_client.store.get_all() if k.startswith("pv_forecast.")
        ]

    def test_an_installation_supplied_in_the_same_request_satisfies_it(self, fresh_client):
        """
        This is the case that forced the check to run after the write: installations
        arrive as indexed keys and only become a list once the merger rebuilds. The
        count is now derived from the request directly.
        """
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({
                "pv_forecast_source.source": "akkudoktor",
                "pv_forecast.0.name": "roof",
                "pv_forecast.0.lat": 47.5,
                "pv_forecast.0.lon": 8.5,
                "pv_forecast.0.azimuth": 0,
                "pv_forecast.0.tilt": 30,
                "pv_forecast.0.power": 4600,
            }),
            content_type="application/json",
        )

        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        assert fresh_client.store.get("pv_forecast.0.lat") == 47.5

    def test_an_already_stored_installation_still_counts(self, fresh_client):
        """A later request that does not mention installations must not read as zero."""
        fresh_client.put(
            "/api/config/",
            data=json.dumps({
                "pv_forecast_source.source": "akkudoktor",
                "pv_forecast.0.lat": 47.5, "pv_forecast.0.lon": 8.5,
                "pv_forecast.0.azimuth": 0, "pv_forecast.0.tilt": 30,
                "pv_forecast.0.power": 4600, "pv_forecast.0.name": "roof",
            }),
            content_type="application/json",
        )

        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"pv_forecast_source.source": "openmeteo"}),
            content_type="application/json",
        )

        assert resp.get_json()["success"] is True

    def test_an_accepted_save_still_writes(self, fresh_client):
        """The guard must not have made every save a no-op."""
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"battery.capacity_wh": 12345}),
            content_type="application/json",
        )

        assert resp.get_json()["success"] is True
        assert fresh_client.store.get("battery.capacity_wh") == 12345


class TestDependenciesOnlyBlockWhatTheRequestCaused:
    """
    A cross-field check judges the request, not the stored configuration.

    Judging the whole resulting config sounds stricter but is unusable on a fresh
    install: the default PV source is location-based and starts with no installations,
    so *every* save was refused — including the ones that would have configured the PV
    step. The user had to guess an order the UI never suggested.
    """

    def test_an_unrelated_save_is_not_blocked_by_incomplete_pv(self, fresh_client):
        """The state that blocked it is real, but this request did not cause it."""
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"battery.capacity_wh": 12345}),
            content_type="application/json",
        )

        assert resp.get_json()["success"] is True
        assert fresh_client.store.get("battery.capacity_wh") == 12345

    def test_choosing_the_incomplete_source_is_still_blocked(self, fresh_client):
        """Touching the field is what makes the request answerable for it."""
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"pv_forecast_source.source": "akkudoktor"}),
            content_type="application/json",
        )

        assert resp.get_json()["success"] is False

    def test_editing_an_installation_is_answerable_too(self, fresh_client):
        """Changing pv_forecast is as much a cause as changing the source."""
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"pv_forecast_source.source": "akkudoktor",
                             "pv_forecast.0.lat": 47.5, "pv_forecast.0.lon": 8.5,
                             "pv_forecast.0.azimuth": 0, "pv_forecast.0.tilt": 30,
                             "pv_forecast.0.power": 4600, "pv_forecast.0.name": "roof"}),
            content_type="application/json",
        )

        assert resp.get_json()["success"] is True


class TestEvccPlaceholderIsNeverAConfiguredUrl:
    """
    ``http://yourEVCCserver:7070`` is the hint the schema ships, not an EVCC instance.

    The inverter and price checks rejected it; the PV source check only tested for
    empty. So selecting EVCC as the PV source with the placeholder still in place saved
    cleanly and then failed at runtime, with nothing in the UI to explain why.
    """

    PLACEHOLDER = "http://yourEVCCserver:7070"

    @pytest.mark.parametrize(
        "field", ["pv_forecast_source.source", "inverter.type", "price.source"]
    )
    def test_the_placeholder_blocks_every_evcc_selection(self, fresh_client, field):
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({field: "evcc", "evcc.url": self.PLACEHOLDER}),
            content_type="application/json",
        )

        assert resp.get_json()["success"] is False
        assert [d["requires"] for d in resp.get_json()["unmet_dependencies"]] == ["evcc.url"]

    @pytest.mark.parametrize(
        "field", ["pv_forecast_source.source", "inverter.type", "price.source"]
    )
    def test_a_real_url_is_accepted_everywhere(self, fresh_client, field):
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({field: "evcc", "evcc.url": "http://evcc.local:7070"}),
            content_type="application/json",
        )

        assert resp.get_json()["success"] is True

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_urls_are_rejected_too(self, fresh_client, blank):
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"price.source": "evcc", "evcc.url": blank}),
            content_type="application/json",
        )

        assert resp.get_json()["success"] is False


class TestConnectingADataSourceWithoutSensors:
    """
    Connecting Home Assistant is allowed with the sensors still unset — but it says so.

    Blocking would be wrong twice over. An empty sensor is a supported state (the
    interfaces fall back to the built-in profile), and the sensor fields only become
    visible once ``data_source.type`` names a remote source — so refusing that save
    would leave the user unable to reach the fields the refusal demands.
    """

    CONNECT = {
        "data_source.type": "homeassistant",
        "data_source.url": "http://homeassistant.local:8123",
        "data_source.access_token": "ha-token",
    }

    @pytest.fixture(autouse=True)
    def _no_sensors(self, fresh_client):
        """
        A real fresh install has no load/battery sections in config.yaml at all, so
        both sensors resolve to the schema's empty default. The shared sample config
        is a legacy full config and ships real names, which would mask the whole case.
        """
        fresh_client.module._config.get("load", {}).pop("load_sensor", None)
        fresh_client.module._config.get("battery", {}).pop("soc_sensor", None)

    def _advisories(self, resp):
        return {w["field"] for w in resp.get_json().get("warnings", [])}

    def test_the_save_goes_through_and_warns_about_both_sensors(self, fresh_client):
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps(self.CONNECT),
            content_type="application/json",
        )
        body = resp.get_json()

        assert body["success"] is True
        assert self._advisories(resp) == {"load.load_sensor", "battery.soc_sensor"}
        # Advisory means advisory: the values really were written.
        assert fresh_client.store.get("data_source.type") == "homeassistant"

    def test_a_sensor_the_request_sets_is_not_warned_about(self, fresh_client):
        """An answer is an answer — the wizard posts both in the same request."""
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({**self.CONNECT, "load.load_sensor": "sensor.house_power"}),
            content_type="application/json",
        )

        assert self._advisories(resp) == {"battery.soc_sensor"}

    def test_a_legacy_placeholder_still_counts_as_unconfigured(self, fresh_client):
        """``Load_Power`` was a hint the wizard stored, never an entity."""
        fresh_client.store.set("load.load_sensor", "Load_Power")
        fresh_client.store.set("battery.soc_sensor", "sensor.battery_soc")

        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps(self.CONNECT),
            content_type="application/json",
        )

        assert self._advisories(resp) == {"load.load_sensor"}

    def test_a_configured_pair_produces_no_advisory(self, fresh_client):
        fresh_client.store.set("load.load_sensor", "sensor.house_power")
        fresh_client.store.set("battery.soc_sensor", "sensor.battery_soc")

        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps(self.CONNECT),
            content_type="application/json",
        )

        assert self._advisories(resp) == set()

    def test_an_unrelated_save_is_never_decorated(self, fresh_client):
        """The touches() gate — the state is real, but this request did not cause it."""
        fresh_client.store.set("data_source.type", "homeassistant")
        fresh_client.store.set("data_source.url", "http://ha.local:8123")

        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"battery.capacity_wh": 12345}),
            content_type="application/json",
        )

        assert resp.get_json()["success"] is True
        assert self._advisories(resp) == set()

    def test_a_default_data_source_needs_no_sensors(self, fresh_client):
        """Nothing reads a sensor when nothing is connected."""
        resp = fresh_client.put(
            "/api/config/",
            data=json.dumps({"data_source.type": "default"}),
            content_type="application/json",
        )

        assert self._advisories(resp) == set()


class TestManagedLoadsSeasonsValidation:
    """Cross-field validation for managed loads seasons.
    
    Issue #322: Season fields should only be used with pool_heatpump type.
    """

    @staticmethod
    def _add_managed_load(store, idx=0, name="test_load", load_type="pool_heatpump",
                          season_start="04-15", season_end="09-30"):
        """Helper to add a managed load entry to the store."""
        batch = {
            f"managed_loads.{idx}.id": f"load_{idx}",
            f"managed_loads.{idx}.name": name,
            f"managed_loads.{idx}.type": load_type,
        }
        if season_start is not None:
            batch[f"managed_loads.{idx}.season_start"] = season_start
        if season_end is not None:
            batch[f"managed_loads.{idx}.season_end"] = season_end
        store.set_batch(batch)

    def test_pool_heatpump_with_seasons_is_allowed(self, client):
        """Pool heatpump can have season values — this is the normal case."""
        self._add_managed_load(client.store, idx=0, load_type="pool_heatpump",
                               season_start="04-15", season_end="09-30")
        
        resp = client.put(
            "/api/config/",
            data=json.dumps({"managed_loads.0.season_start": "05-01"}),
            content_type="application/json",
        )
        
        assert resp.get_json()["success"] is True
        assert client.store.get("managed_loads.0.season_start") == "05-01"

    def test_sauna_with_empty_seasons_is_allowed(self, client):
        """Sauna without seasons is fine."""
        self._add_managed_load(client.store, idx=0, load_type="sauna",
                               season_start=None, season_end=None)
        
        resp = client.put(
            "/api/config/",
            data=json.dumps({"managed_loads.0.type": "sauna"}),
            content_type="application/json",
        )
        
        assert resp.get_json()["success"] is True

    def test_sauna_with_season_start_is_rejected(self, client):
        """Sauna with season_start should be rejected (blocking dependency)."""
        self._add_managed_load(client.store, idx=0, load_type="sauna",
                               season_start="04-15", season_end="")
        
        resp = client.put(
            "/api/config/",
            data=json.dumps({"managed_loads.0.type": "sauna"}),
            content_type="application/json",
        )
        
        body = resp.get_json()
        assert body["success"] is False
        assert len(body.get("unmet_dependencies", [])) > 0
        # Check that the error mentions the sauna type
        assert any("sauna" in str(d) for d in body.get("unmet_dependencies", []))

    def test_sauna_with_season_end_is_rejected(self, client):
        """Sauna with season_end should be rejected."""
        self._add_managed_load(client.store, idx=0, load_type="sauna",
                               season_start="", season_end="09-30")
        
        resp = client.put(
            "/api/config/",
            data=json.dumps({"managed_loads.0.type": "sauna"}),
            content_type="application/json",
        )
        
        body = resp.get_json()
        assert body["success"] is False
        assert len(body.get("unmet_dependencies", [])) > 0

    def test_hot_water_tank_with_seasons_is_rejected(self, client):
        """Hot water tank with seasons should be rejected."""
        self._add_managed_load(client.store, idx=0, load_type="hot_water_tank",
                               season_start="04-15", season_end="09-30")
        
        resp = client.put(
            "/api/config/",
            data=json.dumps({"managed_loads.0.type": "hot_water_tank"}),
            content_type="application/json",
        )
        
        body = resp.get_json()
        assert body["success"] is False

    def test_buffer_tank_with_seasons_is_rejected(self, client):
        """Buffer tank with seasons should be rejected."""
        self._add_managed_load(client.store, idx=0, load_type="buffer_tank",
                               season_start="04-15", season_end="09-30")
        
        resp = client.put(
            "/api/config/",
            data=json.dumps({"managed_loads.0.type": "buffer_tank"}),
            content_type="application/json",
        )
        
        body = resp.get_json()
        assert body["success"] is False

    def test_multiple_loads_validated_independently(self, client):
        """Each load entry is validated independently."""
        # Load 0: sauna with seasons (invalid)
        self._add_managed_load(client.store, idx=0, load_type="sauna",
                               season_start="04-15", season_end="09-30")
        # Load 1: pool_heatpump with seasons (valid)
        self._add_managed_load(client.store, idx=1, load_type="pool_heatpump",
                               season_start="05-01", season_end="08-31")
        
        resp = client.put(
            "/api/config/",
            data=json.dumps({"managed_loads.0.type": "sauna"}),
            content_type="application/json",
        )
        
        # Should be rejected because load 0 has seasons with sauna type
        body = resp.get_json()
        assert body["success"] is False

    def test_external_contingent_with_seasons_is_rejected(self, client):
        """External contingent type doesn't support seasons."""
        self._add_managed_load(client.store, idx=0, load_type="external_contingent",
                               season_start="04-15", season_end="09-30")
        
        resp = client.put(
            "/api/config/",
            data=json.dumps({"managed_loads.0.type": "external_contingent"}),
            content_type="application/json",
        )
        
        body = resp.get_json()
        assert body["success"] is False

    def test_external_profile_with_seasons_is_rejected(self, client):
        """External profile type doesn't support seasons."""
        self._add_managed_load(client.store, idx=0, load_type="external_profile",
                               season_start="04-15", season_end="09-30")
        
        resp = client.put(
            "/api/config/",
            data=json.dumps({"managed_loads.0.type": "external_profile"}),
            content_type="application/json",
        )
        
        body = resp.get_json()
        assert body["success"] is False

    def test_changing_from_pool_to_sauna_with_existing_seasons_is_rejected(self, client):
        """Changing type from pool_heatpump to sauna while seasons exist should be rejected."""
        self._add_managed_load(client.store, idx=0, load_type="pool_heatpump",
                               season_start="04-15", season_end="09-30")
        
        # Try to change to sauna (seasons still in request/database)
        resp = client.put(
            "/api/config/",
            data=json.dumps({"managed_loads.0.type": "sauna"}),
            content_type="application/json",
        )
        
        # Should be rejected
        body = resp.get_json()
        assert body["success"] is False

    def test_changing_from_pool_to_sauna_and_clearing_seasons_is_allowed(self, client):
        """Changing type from pool to sauna AND clearing seasons should succeed."""
        self._add_managed_load(client.store, idx=0, load_type="pool_heatpump",
                               season_start="04-15", season_end="09-30")
        
        # Change type AND clear seasons
        resp = client.put(
            "/api/config/",
            data=json.dumps({
                "managed_loads.0.type": "sauna",
                "managed_loads.0.season_start": "",
                "managed_loads.0.season_end": "",
            }),
            content_type="application/json",
        )
        
        # Should succeed
        body = resp.get_json()
        assert body["success"] is True
        assert client.store.get("managed_loads.0.type") == "sauna"
        assert client.store.get("managed_loads.0.season_start") is None or \
               client.store.get("managed_loads.0.season_start") == ""


class TestResolvedValues:
    """``GET /api/config/resolved`` — what the merge derives, not what it stores."""

    def test_it_is_empty_without_an_evcc_data_source(self, client):
        """Nothing is derived for Home Assistant or openHAB."""
        res = client.get("/api/config/resolved")
        assert res.status_code == 200
        assert res.get_json() == {}

    def test_an_evcc_setup_gets_its_entity_names(self, client):
        """The names the settings page renders read-only come from here.

        They are deliberately not in ``/export``: that is the store, and the
        backup file is the same payload - a derived value restored from a backup
        would stop being derived.
        """
        client.store.set_batch(
            {
                "data_source.type": "evcc",
                "data_source.url": "http://evcc.local:7070",
                # The sample config pins load.source, which the merger honours
                # as an expert override; clear it so the section inherits.
                "load.source": "default",
                "load.load_sensor": "sensor.left_over_from_home_assistant",
            }
        )
        with patch(
            "src.interfaces.evcc_parameters.fetch_evcc_parameters", return_value=None
        ):
            resolved = client.get("/api/config/resolved").get_json()
            exported = client.get("/api/config/export").get_json()

        assert resolved["load.load_sensor"] == "group:home"
        assert resolved["data_source.url"] == "http://evcc.local:7070"
        # The store still holds what the user actually set.
        assert exported["load.load_sensor"] == "sensor.left_over_from_home_assistant"


class TestResolvingAConfigurationThatIsNotSavedYet:
    """
    The setup wizard holds every answer until one final save.

    Ask ``GET /resolved`` during it and the store still describes the previous
    installation: a field the wizard should present as "EVCC provides this"
    looks unmanaged, and one it should keep asking for looks managed. Which of
    the two it is cannot be decided in the frontend - EVCC reports a battery's
    SoC limits through a capability not every integration implements, so it is
    a fact about the site, readable only from the address just typed.
    """

    PENDING = {
        "data_source.type": "evcc",
        "data_source.url": "http://evcc.local:7070",
    }

    @pytest.fixture(name="wizard_client")
    def wizard_client_fixture(self, tmp_path):
        """A store still describing a Home Assistant installation."""
        app = Flask(__name__)
        app.config["TESTING"] = True
        schema = ConfigSchema()
        store = ConfigStore(str(tmp_path / "pending.db"))
        store.open()
        config = _sample_config()
        migrate_yaml_to_store(config, store, schema)
        store.set_batch(
            {
                "data_source.type": "homeassistant",
                "data_source.url": "http://ha.local:8123",
                # The sample pins these per section, which outranks the data
                # source; a fresh install leaves them to it.
                "load.source": "",
                "load.url": "",
                "battery.source": "",
                "battery.url": "",
            }
        )
        init_api(store, schema, _FakeModule(config, store, schema))
        app.register_blueprint(config_bp)
        with app.test_client() as client:
            client.store = store
            yield client
        store.close()

    def _post(self, client, body, evcc_reports):
        with patch(
            "src.interfaces.evcc_parameters.fetch_evcc_parameters",
            return_value=evcc_reports,
        ):
            return client.post("/api/config/resolved", json=body)

    def test_the_saved_configuration_still_derives_nothing(self, wizard_client):
        """The store says Home Assistant, and that is what GET answers for."""
        assert wizard_client.get("/api/config/resolved").get_json() == {}

    def test_the_pending_one_derives_what_evcc_names(self, wizard_client):
        resp = self._post(wizard_client, self.PENDING, {"capacity_wh": 22000})

        assert resp.status_code == 200
        resolved = resp.get_json()
        assert resolved["load.load_sensor"] == "group:home"
        assert resolved["battery.soc_sensor"] == "battery.soc"
        assert resolved["battery.capacity_wh"] == 22000

    def test_soc_limits_appear_only_where_evcc_reports_them(self, wizard_client):
        """
        The distinction the wizard cannot make for itself. A battery whose
        integration implements no SoC limiter leaves these as questions.
        """
        without = self._post(
            wizard_client, self.PENDING, {"capacity_wh": 22000}
        ).get_json()
        assert "battery.min_soc_percentage" not in without
        assert "battery.max_soc_percentage" not in without

        with_limits = self._post(
            wizard_client,
            self.PENDING,
            {"capacity_wh": 22000, "min_soc_percentage": 7, "max_soc_percentage": 95},
        ).get_json()
        assert with_limits["battery.min_soc_percentage"] == 7
        assert with_limits["battery.max_soc_percentage"] == 95

    def test_nothing_is_written(self, wizard_client):
        """
        It answers for a configuration, it does not adopt one. The wizard asks
        this on every step it reaches, including ones the user then walks back.
        """
        before = dict(wizard_client.store.get_all())

        self._post(wizard_client, self.PENDING, {"capacity_wh": 22000})

        assert wizard_client.store.get_all() == before

    def test_keys_the_schema_does_not_know_are_dropped(self, wizard_client):
        """A frontend may carry its own state alongside the answers."""
        resp = self._post(
            wizard_client,
            {**self.PENDING, "wizardUiState": {"step": 4}},
            {"capacity_wh": 22000},
        )

        assert resp.status_code == 200
        assert resp.get_json()["load.load_sensor"] == "group:home"

    def test_an_empty_body_is_the_saved_answer(self, wizard_client):
        assert wizard_client.post("/api/config/resolved", json={}).get_json() == {}


class TestManagedLoadContent:
    """Fields of a managed load that are a small language of their own."""

    @pytest.mark.parametrize("field, good, bad", [
        ("setpoint_steps", "0:22, 900:22.5", "900"),
        ("modulation_cop", "400:1.0, 1200:0.9", "400:9"),
        ("power_curve", "base:1810, air:-109", "slope:3"),
        ("on_release", '[{"service": "button.press", "entity_id": "button.x"}]',
         '{"service": "button.press"}'),
        ("on_block", [{"service": "switch.turn_off"}], '[{"entity_id": "switch.x"}]'),
        ("on_handback", "[]", "[{"),
    ])
    def test_what_cannot_be_read_is_refused_on_save(self, client, field, good, bad):
        key = f"managed_loads.0.{field}"
        assert client.put(
            "/api/config/", data=json.dumps({key: good}), content_type="application/json"
        ).status_code == 200
        response = client.put(
            "/api/config/", data=json.dumps({key: bad}), content_type="application/json"
        )
        assert response.status_code == 422
        assert response.get_json()["errors"][0]["key"] == key
