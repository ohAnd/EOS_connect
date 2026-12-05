"""
What a user sees while the application is still starting.

The web server now answers about a second after launch, which means the browser
reaches a page whose data endpoints have nothing behind them yet.  Two things
have to be true for that to be an improvement rather than a confusing blank
spinner: the overlay has to say how far the start has got, and a start that has
failed has to say so and offer the way out — the configuration UI, which the
boot server keeps serving precisely for this.
"""

# pylint: disable=redefined-outer-name

import logging
import pathlib
import re
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from werkzeug.serving import make_server

from src.boot_server import build_boot_app
from src.boot_state import STEPS, BootState
from src.config_web.api import config_bp, init_api
from src.config_web.backup import backup_bp, init_backup
from src.config_web.migration import migrate_yaml_to_store
from src.config_web.schema import ConfigSchema
from src.config_web.store import ConfigStore
from src.version import __version__

from tests.config_web.test_api import _FakeModule, _sample_config
from tests.web.conftest import WEB_DIR, _open_page

SRC_DIR = WEB_DIR.rsplit("/web", 1)[0]


class _ConfigWeb:
    """Mirrors ConfigWebModule.start_api, so the real blueprints are mounted."""

    def __init__(self, store, schema, module):
        self._store, self._schema, self._module = store, schema, module

    def start_api(self, flask_app):
        init_api(self._store, self._schema, self._module)
        init_backup(self._store, self._schema, self._module)
        flask_app.register_blueprint(config_bp)
        flask_app.register_blueprint(backup_bp)


@pytest.fixture
def boot_server(tmp_path):
    """The real boot app on a throwaway database, with its BootState exposed."""
    schema = ConfigSchema()
    store = ConfigStore(str(tmp_path / "boot_ui.db"))
    store.open()
    config = _sample_config()
    migrate_yaml_to_store(config, store, schema)
    module = _FakeModule(config, store, schema)

    state = BootState()
    memory_handler = Mock()
    memory_handler.get_logs.return_value = []
    memory_handler.get_alerts.return_value = []
    memory_handler.get_buffer_stats.return_value = {}

    app = build_boot_app(
        config_web=_ConfigWeb(store, schema, module),
        memory_handler=memory_handler,
        base_path=SRC_DIR,
        time_zone=ZoneInfo("Europe/Berlin"),
        startup_alerts_since="2026-11-01T08:00:00+01:00",
        boot_state=state,
    )

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.02), daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


@pytest.mark.browser
def test_the_overlay_reports_which_step_is_running(browser, boot_server):
    url, state = boot_server
    state.begin("mqtt")

    page = _open_page(browser, url)
    try:
        page.wait_for_selector("#boot-progress", state="visible")
        label = page.text_content("#boot-progress-label")
        assert "MQTT broker" in label
        assert "Step" in label
        # The denominator is the whole catalogue, so the bar never grows its own scale.
        assert f"of {len(STEPS)}" in label
        assert page.text_content("#waiting_text").strip() == "Starting up ..."
    finally:
        page.context.close()


@pytest.mark.browser
def test_the_overlay_shows_the_running_version_during_boot(browser, boot_server):
    # The version only reached the page through /json/current_controls.json,
    # which the boot server answers without one: the overlay showed its
    # placeholder for the whole start, and for good in rescue mode.
    url, state = boot_server
    state.begin("mqtt")

    page = _open_page(browser, url)
    try:
        page.wait_for_selector("#boot-progress", state="visible")
        assert (
            page.text_content("#version_overlay").strip()
            == f"EOS connect version: {__version__}"
        )
    finally:
        page.context.close()


@pytest.mark.browser
def test_the_bar_advances_as_steps_complete(browser, boot_server):
    url, state = boot_server
    state.begin("config_db")

    page = _open_page(browser, url)
    try:
        page.wait_for_selector("#boot-progress", state="visible")
        first = page.eval_on_selector("#boot-progress-bar", "el => el.style.width")

        for step_id in ("config_db", "eos", "base_control", "inverter", "load"):
            state.finish(step_id)
        state.begin("battery")

        page.wait_for_function(
            "before => document.getElementById('boot-progress-bar').style.width !== before",
            arg=first,
        )
        assert "Battery" in page.text_content("#boot-progress-label")
    finally:
        page.context.close()


@pytest.mark.browser
def test_a_failed_start_names_the_component_and_offers_the_configuration(
    browser, boot_server
):
    """Issue #349: the one thing the user needs now is the settings UI."""
    url, state = boot_server
    state.set_fatal(
        "optimization_interface", "Failed to load optimizer configuration: 0"
    )

    page = _open_page(browser, url)
    try:
        page.wait_for_selector("#boot-fatal", state="visible")
        message = page.text_content("#boot-fatal-message")
        assert "optimization_interface" in message
        assert "Failed to load optimizer configuration" in message
        assert page.text_content("#waiting_text").strip() == "Startup stopped"
        # The progress bar gives way to the error: there is no more progress coming.
        assert not page.is_visible("#boot-progress")
        assert page.is_visible("#boot-fatal-config-btn")
    finally:
        page.context.close()


@pytest.mark.browser
def test_the_configuration_ui_opens_from_the_failed_start(browser, boot_server):
    """Rescue mode is only worth anything if the button actually gets there."""
    url, state = boot_server
    state.set_fatal("optimization_interface", "KeyError: 0")

    page = _open_page(browser, url)
    try:
        page.wait_for_function("typeof showConfigurationMenu === 'function'")
        page.wait_for_selector("#boot-fatal-config-btn", state="visible")
        page.click("#boot-fatal-config-btn")
        # The settings panel reads the schema straight off the boot server.
        page.wait_for_selector("#full_screen_content", state="visible")
        page.wait_for_function(
            "!document.getElementById('full_screen_content').innerText"
            ".includes('Loading configuration')"
        )
        assert "Failed to load configuration" not in page.text_content(
            "#full_screen_content"
        )
    finally:
        page.context.close()


# --- After the start: waiting for input data, calculating the first plan (#412) ---

CONTROLS = pathlib.Path(SRC_DIR, "json", "test", "current_controls_no_evcc.test.json")


def _waiting(overdue=False, ready=("strompreis_euro_pro_wh",)):
    """A response shaped like input_readiness.waiting_response."""
    now = datetime.now(timezone.utc)
    inputs = [
        ("pv_prognose_wh", "PV forecast"),
        ("strompreis_euro_pro_wh", "electricity prices"),
    ]
    return {
        "status": "Waiting for input data",
        "message": "Not available yet: PV forecast.",
        "waiting_for": [key for key, _ in inputs if key not in ready],
        "inputs": [
            {"key": key, "label": label, "ready": key in ready} for key, label in inputs
        ],
        "retry_seconds": 15,
        "overdue": overdue,
        "waiting_since": (now - timedelta(seconds=320 if overdue else 20)).isoformat(),
        "next_check_at": (now + timedelta(seconds=12)).isoformat(),
    }


def _open_after_start(browser, boot_server, response):
    """The page once the start is done, its optimization response under the test's control."""
    url, state = boot_server
    state.set_ready()
    page = _open_page(browser, url)
    page.route(
        re.compile(r".*/json/current_controls\.json.*"),
        lambda route: route.fulfill(path=str(CONTROLS)),
    )
    page.route(
        re.compile(r".*/json/optimize_response\.json.*"),
        lambda route: route.fulfill(json=response["body"]),
    )
    page.reload()
    return page


@pytest.mark.browser
def test_the_wait_lists_each_input_and_counts_down_to_the_next_check(browser, boot_server):
    response = {"body": _waiting()}
    page = _open_after_start(browser, boot_server, response)
    try:
        page.wait_for_selector("#first-run", state="visible")
        assert page.text_content("#waiting_text").strip() == "Waiting for input data"
        # The startup's look, not the old yellow error line.
        assert page.text_content("#waiting_error_text").strip() == ""
        assert page.get_attribute(
            "li[data-key=pv_prognose_wh]", "class"
        ).endswith("--pending")
        assert page.get_attribute(
            "li[data-key=strompreis_euro_pro_wh]", "class"
        ).endswith("--ready")
        assert re.search(
            r"Next check in \d+ s · waiting for 0:2\d", page.text_content("#first-run-label")
        )
        width = page.eval_on_selector(
            "#first-run-bar", "el => parseFloat(getComputedStyle(el).width)"
        )
        page.wait_for_timeout(1200)
        assert page.eval_on_selector(
            "#first-run-bar", "el => parseFloat(getComputedStyle(el).width)"
        ) < width, "the bar runs down to the next check"
        assert page.is_hidden("#first-run-hint")
    finally:
        page.context.close()


@pytest.mark.browser
def test_a_long_wait_names_the_input_and_offers_the_configuration(browser, boot_server):
    response = {"body": _waiting(overdue=True)}
    page = _open_after_start(browser, boot_server, response)
    try:
        page.wait_for_selector("#first-run-hint", state="visible")
        hint = page.text_content("#first-run-hint-text")
        assert "Still no PV forecast after 5 minutes" in hint
        assert "electricity prices" not in hint
        assert page.is_visible("#first-run-config-btn")
    finally:
        page.context.close()


@pytest.mark.browser
def test_the_calculation_follows_the_wait_with_every_input_ticked(browser, boot_server):
    response = {"body": _waiting()}
    page = _open_after_start(browser, boot_server, response)
    try:
        page.wait_for_selector("li[data-key=pv_prognose_wh]")
        response["body"] = {"status": "starting up", "message": "sent"}
        page.wait_for_function(
            "document.getElementById('waiting_text').innerText.startsWith('Calculating')",
            timeout=10000,
        )
        assert page.get_attribute(
            "li[data-key=pv_prognose_wh]", "class"
        ).endswith("--ready")
        assert "first-run__track--busy" in page.get_attribute(
            ".first-run__track", "class"
        )
        assert "All input data is there" in page.text_content("#first-run-label")
    finally:
        page.context.close()


@pytest.mark.browser
def test_a_calculation_without_a_wait_shows_no_list(browser, boot_server):
    response = {"body": {"status": "starting up", "message": "sent"}}
    page = _open_after_start(browser, boot_server, response)
    try:
        page.wait_for_selector("#first-run", state="visible")
        assert page.text_content("#waiting_text").strip() == "Calculating the first plan ..."
        assert page.is_hidden("#first-run-inputs")
        assert page.text_content("#first-run-label").strip() == "The optimizer is at work."
    finally:
        page.context.close()


@pytest.mark.browser
def test_an_error_response_keeps_its_own_text(browser, boot_server):
    response = {"body": {"error": "Request timed out"}}
    page = _open_after_start(browser, boot_server, response)
    try:
        page.wait_for_function(
            "document.getElementById('waiting_text').innerText.includes('timed out')"
        )
        assert page.is_hidden("#first-run")
    finally:
        page.context.close()
