"""
Inverter logging: the global log level reaches the inverter modules, and a
rejected Fronius login logs enough to diagnose it (#398).
"""

# pylint: disable=import-error,protected-access

import importlib
import logging
from unittest.mock import MagicMock, patch

import pytest

from src.interfaces.inverters.fronius_v2 import FroniusV2

INVERTER_MODULES = [
    "src.interfaces.base_inverter",
    "src.interfaces.inverters.fronius_v2",
    "src.interfaces.inverters.fronius_legacy",
    "src.interfaces.inverters.victron",
    "src.interfaces.inverters.victron_old",
    "src.interfaces.inverters.inverter_ha",
]

CHALLENGE = (
    'Digest realm="Webinterface area", qop="auth", algorithm="SHA256", '
    'nonce="abc123", stale="false"'
)
PASSWORD = "s3cret-pw"


@pytest.mark.parametrize("module_name", INVERTER_MODULES)
def test_inverter_logger_follows_global_level(module_name):
    """No module pins its own level, so the configured log level applies."""
    module = importlib.import_module(module_name)
    main_logger = logging.getLogger("__main__")
    previous = main_logger.level
    try:
        assert module.logger.level == logging.NOTSET
        main_logger.setLevel(logging.DEBUG)
        assert module.logger.isEnabledFor(logging.DEBUG)
        main_logger.setLevel(logging.WARNING)
        assert not module.logger.isEnabledFor(logging.INFO)
    finally:
        main_logger.setLevel(previous)


def _rejecting_inverter(algorithm):
    inverter = FroniusV2(
        {
            "address": "192.168.1.102",
            "type": "fronius_gen24",
            "user": "customer",
            "password": PASSWORD,
        }
    )
    inverter.api_praefix = "/api"
    inverter.algorithm = algorithm
    response = MagicMock(status_code=401)
    response.headers = {"X-WWW-Authenticate": CHALLENGE}
    return inverter, response


def test_rejected_login_logs_challenge_and_password_hint(caplog):
    """Three 401s: each attempt shows the challenge, then the reset hint."""
    inverter, response = _rejecting_inverter("SHA256")
    caplog.set_level(logging.INFO, logger="__main__")
    with patch(
        "src.interfaces.inverters.fronius_v2.requests.request", return_value=response
    ):
        with pytest.raises(RuntimeError, match="Login failed repeatedly"):
            inverter.login()

    failed = [r.getMessage() for r in caplog.records if "Login -" in r.getMessage()]
    assert len(failed) == 3
    assert all('algorithm="SHA256"' in m and "user=customer" in m for m in failed)
    hint = [r.getMessage() for r in caplog.records if "MD5 format" in r.getMessage()]
    assert len(hint) == 1 and "Settings > User Management" in hint[0]
    assert PASSWORD not in caplog.text


def test_md5_firmware_gets_no_password_format_hint(caplog):
    """The MD5 hint only makes sense where EOS Connect hashes with SHA256."""
    inverter, response = _rejecting_inverter("MD5")
    caplog.set_level(logging.INFO, logger="__main__")
    with patch(
        "src.interfaces.inverters.fronius_v2.requests.request", return_value=response
    ):
        with pytest.raises(RuntimeError):
            inverter.login()

    assert "MD5 format" not in caplog.text
