"""
The module 3 grid fee settings (#51): schema, validation on save, hot reload.
"""

# pylint: disable=unused-import,redefined-outer-name

import json
import re
from unittest.mock import MagicMock

import pytest
import pytz

from src.config_web.hot_reload import HotReloadAdapter
from src.config_web.schema import GRID_FEE_WINDOWS_PATTERN, ConfigSchema
from src.interfaces.grid_fees import WINDOWS_PATTERN
from src.interfaces.price_interface import PriceInterface
from tests.config_web.test_api import client_fixture  # noqa: F401 - the "client" fixture

KEYS = [
    "price.grid_fee_schedule_enabled",
    "price.grid_fee_standard_ct",
    "price.grid_fee_high_ct",
    "price.grid_fee_low_ct",
    "price.grid_fee_vat_pct",
    "price.grid_fee_windows_q1",
    "price.grid_fee_windows_q2",
    "price.grid_fee_windows_q3",
    "price.grid_fee_windows_q4",
]


def _fields():
    schema = ConfigSchema()
    return {f.key: f for f in schema.all_fields() if f.key in KEYS}


def test_the_schema_pattern_is_the_parsers():
    """Copied because schema.py imports nothing cross-package - pinned here."""
    assert GRID_FEE_WINDOWS_PATTERN == WINDOWS_PATTERN


def test_every_setting_is_there_and_hot_reloads():
    fields = _fields()
    assert sorted(fields) == sorted(KEYS)
    assert all(f.hot_reload for f in fields.values())
    assert fields["price.grid_fee_schedule_enabled"].default is False
    assert fields["price.grid_fee_vat_pct"].default == 19.0


def test_the_details_show_only_while_it_is_on():
    for key, field in _fields().items():
        if key != "price.grid_fee_schedule_enabled":
            assert field.depends_on == {"price.grid_fee_schedule_enabled": [True]}, key


def test_the_windows_use_the_pattern():
    for quarter in (1, 2, 3, 4):
        field = _fields()[f"price.grid_fee_windows_q{quarter}"]
        assert field.validation["pattern"] == GRID_FEE_WINDOWS_PATTERN
        assert re.match(field.validation["pattern"], field.default)


@pytest.mark.parametrize(
    "value, status", [("NT 00:00-06:00, HT 17:00-20:00", 200), ("HT 17-20", 422)]
)
def test_malformed_windows_are_refused_on_save(client, value, status):
    resp = client.put(
        "/api/config/",
        data=json.dumps({"price.grid_fee_windows_q1": value}),
        content_type="application/json",
    )
    assert resp.status_code == status, resp.get_json()


# ----------------------------------------------------------------------
# Hot reload
# ----------------------------------------------------------------------

BERLIN = pytz.timezone("Europe/Berlin")


def _price_section(**overrides):
    section = {
        "source": "fixed_24h",
        "fixed_24h_array": ",".join(["30"] * 24),
        "grid_fee_schedule_enabled": True,
        "grid_fee_standard_ct": 10.0,
        "grid_fee_high_ct": 20.0,
        "grid_fee_low_ct": 4.0,
        "grid_fee_vat_pct": 0.0,
        "grid_fee_windows_q1": "HT 17:00-20:00",
    }
    section.update(overrides)
    return section


@pytest.fixture
def price(monkeypatch):
    monkeypatch.setattr(
        "src.interfaces.price_interface.PriceInterface._PriceInterface__start_update_service",
        lambda self: None,
    )
    iface = PriceInterface(
        {"source": "fixed_24h", "fixed_24h_array": ",".join(["30"] * 24)},
        time_frame_base=3600,
        timezone=BERLIN,
    )
    from datetime import datetime  # pylint: disable=import-outside-toplevel

    iface.update_prices(24, BERLIN.localize(datetime(2026, 1, 15)))
    return iface


@pytest.mark.parametrize("key", KEYS)
def test_any_setting_serves_the_new_prices_and_replans(price, key):
    trigger = MagicMock()
    config = {"price": _price_section()}
    adapter = HotReloadAdapter(
        price_interface=price, config_provider=lambda: config, on_run_trigger=trigger
    )
    adapter.on_config_changed(key, None, None)
    assert price.get_current_prices()[18] == pytest.approx(0.0003 + 10 / 100000)
    assert key in adapter.last_applied
    trigger.assert_called_once()


def test_turning_it_off_restores_the_source_prices(price):
    config = {"price": _price_section()}
    adapter = HotReloadAdapter(price_interface=price, config_provider=lambda: config)
    adapter.on_config_changed("price.grid_fee_schedule_enabled", False, True)
    config["price"]["grid_fee_schedule_enabled"] = False
    adapter.on_config_changed("price.grid_fee_schedule_enabled", True, False)
    assert price.get_current_prices() == [0.0003] * 24


def test_without_a_price_interface_nothing_happens():
    adapter = HotReloadAdapter(config_provider=lambda: {"price": _price_section()})
    adapter.on_config_changed("price.grid_fee_high_ct", 20.0, 25.0)
    assert not adapter.last_applied


def test_a_refused_window_says_what_is_expected(client):
    resp = client.put(
        "/api/config/",
        data=json.dumps({"price.grid_fee_windows_q2": "HT 17-20"}),
        content_type="application/json",
    )
    message = resp.get_json()["errors"][0]["error"]
    assert "NT 00:00-06:00, HT 17:00-20:00" in message
    assert "\\d" not in message, "no regex in front of the user"
