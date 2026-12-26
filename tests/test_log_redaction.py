"""
Secrets stay out of the log.

The log is public in practice: the add-on log, ``GET /logs`` and the file from
``GET /logs/download`` all get pasted into bug reports.  Two layers keep tokens
out of it: the places that used to log them no longer do, and a filter on both
handlers masks whatever still slips through.
"""

# pylint: disable=redefined-outer-name,protected-access

import io
import logging
from unittest.mock import patch

import pytest
import pytz
import requests

from src.config_web.hot_reload import HotReloadAdapter
from src.config_web.schema import ConfigSchema
from src.interfaces.inverters.fronius_legacy import FroniusLegacy
from src.interfaces.inverters.fronius_v2 import FroniusV2
from src.interfaces.price_interface import PriceInterface
from src.log_handler import MemoryLogHandler
from src.log_redaction import (
    MASK,
    RedactingFilter,
    SecretRedactor,
    config_change_callback,
    install,
    password_keys,
    secret_values,
)

TOKEN = "tok_9f8e7d6c5b4a"
OTHER = "sk-live-0123456789abcdef"


@pytest.fixture
def redactor():
    """Two secrets the tests look for."""
    secrets = SecretRedactor()
    secrets.add_secrets([TOKEN, OTHER])
    return secrets


# ----------------------------------------------------------------------
# What gets masked
# ----------------------------------------------------------------------


def test_a_known_secret_is_masked_wherever_it_appears(redactor):
    """In a path, in an error text: the value is what counts."""
    text = f"GET https://api.example.com/{TOKEN}/estimate failed: {OTHER}"

    assert (
        redactor.redact(text) == "GET https://api.example.com/***/estimate failed: ***"
    )


def test_a_secret_containing_another_is_masked_whole():
    """Longest first, or a tail of the longer secret would be left."""
    secrets = SecretRedactor()
    secrets.add_secrets(["abcdefgh", "abcdefgh-ijkl"])

    assert secrets.redact("x abcdefgh-ijkl y") == "x *** y"


@pytest.mark.parametrize(
    "value",
    ["12345", "abc123", "password", "", None, 42],
    ids=["too-short", "default", "default-mqtt", "empty", "none", "not-a-string"],
)
def test_short_values_and_schema_defaults_are_not_masked_by_value(value):
    """A 4-digit PIN or ``password`` would otherwise blank out ordinary text."""
    secrets = SecretRedactor()
    secrets.add_secrets([value], ignore={"abc123", "password"})

    assert secrets.redact("password abc123 12345 42") == "password abc123 12345 42"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Authorization: Bearer eyJhbGciOi.J9x-_y", "Authorization: Bearer ***"),
        (
            "headers {'Authorization': 'Digest username=\"customer\", response=\"ab12\"'}",
            "headers {'Authorization': '***'}",
        ),
        (
            'Digest username="customer", nonce="n1", cnonce="c2", response="0123abcd"',
            'Digest username="customer", nonce="n1", cnonce="***", response="***"',
        ),
        (
            "400 Client Error for url: https://x.de/api/v1/predictions?token=AbC&vat=0",
            "400 Client Error for url: https://x.de/api/v1/predictions?token=***&vat=0",
        ),
        ("/q?zone=DE&api_key=k1&apikey=k2", "/q?zone=DE&api_key=***&apikey=***"),
        (
            "http://admin:s3cret@192.168.1.5:8123/api",
            "http://***:***@192.168.1.5:8123/api",
        ),
    ],
    ids=["bearer", "headers-dict", "digest", "query-token", "query-keys", "userinfo"],
)
def test_credential_shaped_text_is_masked_without_knowing_the_value(text, expected):
    """Catches what is no setting: user-typed URLs, headers, Digest hashes."""
    assert SecretRedactor().redact(text) == expected


@pytest.mark.parametrize(
    "line",
    [
        "[Inverter] Login -0- failed, Response: <Response [401]> | user=customer auth=SHA256",
        "[PRICE-IF] Energyforecast.de request failed (HTTPError, HTTP 401)",
        "[EVCC] loadpoint 2 skipped: chargerFeatureHeating",
        "[Main] Webserver started on http://0.0.0.0:8081",
        "[HotReload] Updated price.feed_in_price = 7.9 (was 8.1)",
    ],
)
def test_ordinary_lines_pass_unchanged(line):
    """Masking must not cost the log its usefulness."""
    assert SecretRedactor().redact(line) == line


# ----------------------------------------------------------------------
# The filter on the real handlers
# ----------------------------------------------------------------------


@pytest.fixture
def log_setup(redactor):
    """The handler pair eos_connect.py builds, with the filter installed."""
    logger = logging.getLogger("test_log_redaction")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    stream = io.StringIO()
    stream_handler = logging.StreamHandler(stream)
    memory = MemoryLogHandler(max_records=100)
    install([stream_handler], redactor)
    install([memory], redactor)
    logger.addHandler(stream_handler)
    logger.addHandler(memory)
    yield logger, stream, memory
    logger.removeHandler(stream_handler)
    logger.removeHandler(memory)
    memory.close()


def test_both_handlers_write_the_masked_message(log_setup):
    """stdout is the add-on log; the memory buffer serves /logs and the download."""
    logger, stream, memory = log_setup

    logger.warning("[PRICE-IF] request failed: %s", f"url: /x?token={TOKEN}")

    assert TOKEN not in stream.getvalue()
    assert "token=***" in stream.getvalue()
    assert (
        memory.get_logs()[0]["message"]
        == "[PRICE-IF] request failed: url: /x?token=***"
    )


def test_a_traceback_is_masked_too(log_setup):
    """``logger.exception`` quotes the exception text, URLs included."""
    logger, stream, _ = log_setup

    try:
        raise requests.exceptions.ConnectionError(
            f"Max retries exceeded with url: /a/{OTHER}"
        )
    except requests.exceptions.ConnectionError:
        logger.exception("[Main] fetch failed")

    assert "Max retries exceeded with url: /a/***" in stream.getvalue()
    assert OTHER not in stream.getvalue()


def test_arguments_that_do_not_fit_the_format_still_get_logged_masked(log_setup):
    """A broken format string must not crash logging, nor leak."""
    logger, stream, _ = log_setup

    logger.info("[X] %s and %s", TOKEN)

    assert TOKEN not in stream.getvalue()
    assert MASK in stream.getvalue()


def test_a_record_without_secrets_keeps_its_arguments(redactor):
    """Nothing to mask, nothing rewritten."""
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "%d slots", (96,), None)

    RedactingFilter(redactor).filter(record)

    assert record.args == (96,)
    assert record.getMessage() == "96 slots"


# ----------------------------------------------------------------------
# Where the secret values come from
# ----------------------------------------------------------------------


def test_every_password_setting_is_a_source_of_secrets():
    """The schema decides; a new token field is covered without touching this."""
    keys = password_keys(ConfigSchema())

    assert {
        "price.token",
        "price.energyforecast_token",
        "inverter.password",
        "mqtt.password",
        "pv_autoscaling.access_token",
    } <= set(keys)


def test_values_are_read_from_the_nested_config():
    """config_manager.config is nested by section."""
    config = {
        "price": {"token": TOKEN},
        "mqtt": {"password": "password"},
        "inverter": {},
    }

    values, defaults = secret_values(config, ConfigSchema())

    assert TOKEN in values
    assert "password" in defaults  # mqtt's placeholder, never masked


def test_every_managed_load_brings_its_own_token():
    """managed_loads is a list; it crashed the start when read like a section."""
    config = {
        "managed_loads": [{"data_token": "load-one-token"}, {"data_token": ""}, "junk"]
    }

    values, _ = secret_values(config, ConfigSchema())

    assert "load-one-token" in values


def test_a_managed_load_token_saved_in_the_web_ui_is_masked():
    """The store fires the key with the entry index in it."""
    secrets = SecretRedactor()
    on_change = config_change_callback(secrets, ConfigSchema())

    on_change("managed_loads.3.data_token", "", "load-three-token")

    assert secrets.redact("load-three-token") == MASK


def test_a_token_saved_in_the_web_ui_is_masked_from_then_on():
    """Only password-type keys add a secret."""
    secrets = SecretRedactor()
    on_change = config_change_callback(secrets, ConfigSchema())

    on_change("pv_autoscaling.access_token", "", "ha-long-lived-token-xyz")
    on_change("pv_autoscaling.sensor_entity_id", "", "sensor.pv_energy_today")

    assert secrets.redact("ha-long-lived-token-xyz") == MASK
    assert secrets.redact("sensor.pv_energy_today") == "sensor.pv_energy_today"


# ----------------------------------------------------------------------
# The places that used to log a secret themselves
# ----------------------------------------------------------------------


def test_hot_reload_does_not_log_the_autoscaler_token(caplog):
    """It logged new and old token in clear text on every save."""

    class _Scaler:  # pylint: disable=too-few-public-methods
        access_token = "old-token-123456"

        def update_config(self, **kwargs):  # pylint: disable=missing-function-docstring
            self.__dict__.update(kwargs)

    class _Pv:  # pylint: disable=too-few-public-methods
        def get_autoscaler(self):  # pylint: disable=missing-function-docstring
            return scaler

    scaler = _Scaler()
    adapter = HotReloadAdapter(pv_interface=_Pv())

    with caplog.at_level(logging.INFO, logger="__main__"):
        adapter.on_config_changed(
            "pv_autoscaling.access_token", "old-token-123456", "new-token-654321"
        )

    assert scaler.access_token == "new-token-654321"
    assert "Updated pv_autoscaler.access_token" in caplog.text
    assert "new-token" not in caplog.text
    assert "old-token" not in caplog.text


def _energyforecast_interface():
    interface = PriceInterface.__new__(PriceInterface)
    interface.energyforecast_enabled = True
    interface.price_currency = "EUR"
    interface.time_frame_base = 3600
    interface.energyforecast_token = TOKEN
    interface.energyforecast_market_zone = "DE-LU"
    interface.time_zone = pytz.timezone("Europe/Berlin")
    interface._last_energyforecast_call_time = None
    interface._last_energyforecast_call_date = None
    interface._energyforecast_cache = []
    return interface


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.HTTPError(
            f"401 Client Error: Unauthorized for url: "
            f"https://www.energyforecast.de/api/v1/predictions/next_48_hours?token={TOKEN}"
        ),
        requests.exceptions.ConnectionError(
            f"Max retries exceeded with url: /api/v1/predictions/next_48_hours?token={TOKEN}"
        ),
    ],
    ids=["http-error", "connection-error"],
)
def test_energyforecast_failures_do_not_log_the_token(caplog, error):
    """requests quotes the URL in its error text, and the token is a query parameter."""
    interface = _energyforecast_interface()

    with patch.object(
        PriceInterface, "_should_call_energyforecast", return_value=True
    ), patch(
        "src.interfaces.price_interface.requests.get", side_effect=error
    ), caplog.at_level(
        logging.WARNING, logger="__main__"
    ):
        result = interface._fetch_adaptive_energyforecast_fallback(
            known_prices=[0.0003] * 24, num_missing_hours=24
        )

    assert result == []
    assert "Energyforecast.de request failed" in caplog.text
    assert TOKEN not in caplog.text


DIGEST = 'Digest username="customer", realm="Webinterface area", response="0123abcd"'


@pytest.mark.parametrize(
    "cls, module, method",
    [
        (FroniusV2, "fronius_v2", "_FroniusV2__send_one_http_request"),
        (FroniusLegacy, "fronius_legacy", "_FroniusLegacy__send_one_http_request"),
    ],
    ids=["v2", "legacy"],
)
def test_an_unreachable_fronius_does_not_quote_the_auth_header(cls, module, method):
    """The error text reaches the log and the startup error panel."""
    with patch(f"src.interfaces.inverters.{module}.requests.Session"), patch(
        f"src.interfaces.inverters.{module}.requests.request",
        side_effect=requests.exceptions.ConnectionError("Connection refused"),
    ), patch(f"src.interfaces.inverters.{module}.time.sleep"):
        inverter = cls({"address": "192.168.1.100", "type": "fronius_gen24"})
        inverter._startup_mode = True
        with patch.object(cls, "get_auth_header", return_value=DIGEST):
            with pytest.raises(RuntimeError) as raised:
                getattr(inverter, method)("/config/timeofuse", auth=True)

    assert "Digest" not in str(raised.value)
    assert "0123abcd" not in str(raised.value)
    assert "/config/timeofuse" in str(raised.value)
