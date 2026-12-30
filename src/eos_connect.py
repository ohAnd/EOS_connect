"""
This module fetches energy data from OpenHAB, processes it, and creates a load profile.
"""

import os
import sys
from datetime import datetime, timedelta
import time
import logging
import json
import signal
import threading
import pytz
import requests
from flask import (
    Flask,
    Response,
    request,
    send_from_directory,
)
from werkzeug.exceptions import NotFound
from version import __version__
from boot_state import BOOT
from boot_server import BootGate, build_boot_app
from restart import RESTART
from web_routes import register_log_routes, register_static_routes
from config import ConfigManager
from log_handler import MemoryLogHandler
import log_redaction
from startup_validator import StartupValidator
from interface_factory import InterfaceFactory
from constants import CURRENCY_SYMBOL_MAP, CURRENCY_MINOR_UNIT_MAP
from timeseries_grid import horizon_slots, local_midnight
import input_readiness
from loop_error_log import LoopErrorLog
from interfaces.base_control import (
    BaseControl,
    calculate_tgt_dc_charge_power,
    mode_uses_dc_charge_limit,
)
from interfaces.override_request import validate_mode_override
from interfaces.optimization_backends.optimization_backend_eos_genetic import (
    supports_genetic_optimize,
)
from interfaces.load_interface import LoadInterface
from interfaces.load_profiles import LoadProfiles, STANDARD, normalize_profiles
from interfaces.battery_interface import BatteryInterface
from interfaces.evcc_interface import EvccInterface
from interfaces.price_interface import PriceInterface
from interfaces.feed_in_price_interface import FeedInPriceInterface
from interfaces.mqtt_interface import MqttInterface
from interfaces.pv_interface import PvInterface, wants_temperature_forecast
from interfaces.port_interface import PortInterface
from interfaces.update_checker import UpdateChecker
from interfaces.inverters import VictronInverter, create_inverter
from interfaces.inverters.null_inverter import NullInverter
from interfaces.inverters.evcc_inverter import EvccInverter
from interfaces.pv_autoscaler import PvAutoscaler, TIMEFRAME_IDS, timeframe_bounds
from interfaces.load_profile_source import fetch_profile
from interfaces.state_source import (
    fetch_remote_state,
    fetch_remote_state_details,
    needs_access_token,
)
from interfaces.evcc_entities import (
    connection_for,
    connections_from_section,
    ha_entity_connection,
)
from interfaces.ha_services import run_service_calls
from loads import api as loads_api
from loads import mqtt_topics as managed_load_topics
from interfaces import mqtt_forecast_topics
from loads.manager import ManagedLoadManager, ManagedLoadSources
from config_web import ConfigWebModule
from config_web.schema import ConfigSchema

# Check Python version early
if sys.version_info < (3, 11):
    sys.stderr.write(
        f"ERROR: Python 3.11 or higher is required. "
        f"You are running Python {sys.version_info.major}.{sys.version_info.minor}\n"
    )
    sys.stderr.write("Please upgrade your Python installation.\n")
    sys.exit(1)

EOS_TGT_DURATION = 48


###################################################################################################
# Custom formatter to use the configured timezone
class TimezoneFormatter(logging.Formatter):
    """
    A custom logging formatter that formats log timestamps according to a specified timezone.
    """

    def __init__(self, fmt=None, datefmt=None, tz=None):
        super().__init__(fmt, datefmt)
        self.tz = tz

    def formatTime(self, record, datefmt=None):
        # Convert the record's timestamp to the configured timezone
        record_time = datetime.fromtimestamp(record.created, self.tz)
        return record_time.strftime(datefmt or self.default_time_format)


##################################################################################################
LOGLEVEL = logging.DEBUG  # start before reading the config file
logger = logging.getLogger(__name__)

# Basic formatter for startup logging (before config/timezone is available)
basic_formatter = logging.Formatter(
    "%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"
)
streamhandler = logging.StreamHandler(sys.stdout)
streamhandler.setFormatter(basic_formatter)
# Before the first line is written: the patterns apply from here on, the secret
# values join as soon as the configuration is read.
log_redactor = log_redaction.install([streamhandler])
logger.addHandler(streamhandler)
logger.setLevel(LOGLEVEL)
logger.info("[Main] Starting eos_connect - version: %s", __version__)

###################################################################################################
base_path = os.path.dirname(os.path.abspath(__file__))
# get param to set a specific path
if len(sys.argv) > 1:
    current_dir = sys.argv[1]
else:
    current_dir = base_path

###################################################################################################
config_manager = ConfigManager(current_dir)
time_zone = pytz.timezone(config_manager.config["time_zone"])

LOGLEVEL = config_manager.config["log_level"].upper()
logger.setLevel(LOGLEVEL)

# Now upgrade to timezone-aware formatter after config is loaded
timezone_formatter = TimezoneFormatter(
    "%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S", tz=time_zone
)
streamhandler.setFormatter(timezone_formatter)

memory_handler = MemoryLogHandler(
    max_records=50000,  # All log entries (mixed levels)
    max_alerts=2000,  # Dedicated alert buffer (WARNING/ERROR/CRITICAL only)
)
memory_handler.setFormatter(timezone_formatter)  # Use timezone formatter for web logs
log_redaction.install([memory_handler], log_redactor)
logger.addHandler(memory_handler)
logger.debug("[Main] Memory log handler initialized successfully")

logger.info(
    "[Main] set user defined time zone to %s and loglevel to %s",
    config_manager.config["time_zone"],
    LOGLEVEL,
)

_secret_schema = ConfigSchema()
log_redactor.add_secrets(*log_redaction.secret_values(config_manager.config, _secret_schema))

# Timestamp marker for startup-scoped alert filtering in the web UI.
STARTUP_ALERTS_SINCE = datetime.now(time_zone).isoformat()

# Phase 1: open the config DB and deep-update config_manager.config with any
# values the user changed via the web UI.  All interfaces constructed below
# will therefore receive the correct, authoritative values directly — no
# post-init re-sync is needed.
config_web = ConfigWebModule(config_manager)
try:
    with BOOT.step("config_db"):
        config_web.start_db()
except (OSError, RuntimeError):
    # Caught outside the step so the failure is recorded rather than swallowed:
    # the start continues on config.yaml values, but the boot status has to say
    # the settings database is not there, because every setting the user made in
    # the web UI is missing from this run.
    logger.exception(
        "[Main] Config database startup failed — continuing with config.yaml values. "
        "Check data directory permissions and disk space."
    )

# The settings database may hold tokens config.yaml does not; and a token
# changed in the web UI is masked from the moment it is saved.
log_redactor.add_secrets(*log_redaction.secret_values(config_manager.config, _secret_schema))
config_web.register_hot_reload_callback(
    log_redaction.config_change_callback(log_redactor, _secret_schema)
)

###################################################################################################
# Phase 1b: bind the web server, right here, before anything that can block.
#
# Everything below this line talks to the network: an unreachable MQTT broker
# costs a TCP timeout, a large recorder costs the load-profile build, and the
# interface settle is a hard sleep. Until this change the socket was bound after
# all of it, so a start that took a minute was a minute of "connection refused"
# — and a start that died on a bad setting took the configuration UI down with
# it, leaving no way to correct the setting that caused it (#349, #310, #83).
#
# The gate serves a small stand-in app until the real one is complete; see
# boot_server.py for why the real app cannot simply answer earlier.
HOST = "0.0.0.0"
# In HA addon mode the port is always 8081 (mapped via the addon's ports: config);
# elsewhere it is whatever the user configured.
desired_port = config_manager.config.get("eos_connect_web_port", 8081)

logger.info("[Main] Initializing EOS Connect web server...")
boot_gate = BootGate(
    build_boot_app(
        config_web=config_web,
        memory_handler=memory_handler,
        base_path=base_path,
        time_zone=time_zone,
        startup_alerts_since=STARTUP_ALERTS_SINCE,
        boot_state=BOOT,
    )
)
try:
    http_server, actual_port = PortInterface.create_web_server_with_port_check(
        HOST, desired_port, boot_gate, logger
    )
except RuntimeError as exc:
    # PortInterface has already logged the conflict and how to resolve it. There
    # is no rescue mode for this one: the UI that would let the user change the
    # port is the very thing that cannot bind.
    logger.error("[Main] %s", exc)
    logger.error("[Main] EOS Connect cannot start without its web interface.")
    sys.exit(1)
except (OSError, ImportError) as exc:
    logger.error("[Main] Unexpected error creating the web server: %s", exc)
    logger.error("[Main] EOS Connect cannot start. Please check the logs.")
    sys.exit(1)

threading.Thread(
    target=http_server.run_forever, daemon=True, name="WebServer"
).start()
logger.info(
    "[Main] Web interface available at: http://localhost:%s "
    "— startup progress is shown there while the rest comes up",
    actual_port,
)

#: Set to end the process. The main thread waits on this instead of serving,
#: now that waitress runs on its own thread: it is what Ctrl-C, SIGTERM and
#: rescue mode all come down to.
shutdown_event = threading.Event()

# A restart asked for over HTTP is a shutdown that comes back. It frees the main
# thread the same way a signal does; what happens next is decided where the wait
# ends, by asking RESTART.requested.
RESTART.on_request = shutdown_event.set


def _wait_for_shutdown():
    """Keep the main thread responsive to Ctrl-C on Windows with Python 3.13."""
    while not shutdown_event.wait(timeout=0.25):
        pass


def _request_shutdown(signum, _frame):
    """Wake the main thread so a signal gets the same teardown as Ctrl-C."""
    logger.info("[Main] Received %s — shutting down", signal.Signals(signum).name)
    shutdown_event.set()


# waitress installs no signal handlers of its own — there is not one
# `signal.signal` call in the package, and `run()` only catches what is raised
# inside its own loop (which is why Ctrl-C has always worked and SIGTERM never
# did). Without this, `docker stop` and an add-on stop kill the process
# outright: no inverter released, no MQTT goodbye, no clean database close.
# Installed here rather than in __main__ so that rescue mode, which never gets
# that far, is covered by it as well.
signal.signal(signal.SIGTERM, _request_shutdown)


def _enter_rescue_mode():
    """
    Stay up with a broken configuration, serving the UI that can mend it.

    Reached when a required interface could not be created. Before this, that
    ended the process — and under the HA add-on s6 then tore the container down,
    so the one tool that could fix the offending setting disappeared along with
    it (#349, #310, #83).

    This never returns. The module-level sequence below is abandoned
    deliberately rather than nursed along with stand-in objects: half of it
    reads from the interfaces that just failed, and a stand-in that quietly
    answers None for a battery SOC produces a dashboard that looks plausible and
    is wrong. The boot server keeps serving the configuration API, the logs and
    the startup-error panel, which is everything needed to find the problem,
    correct it and restart.
    """
    fatal = BOOT.fatal or {}
    logger.error(
        "[Main] Startup cannot complete: %s could not be created. "
        "Running in RESCUE MODE — the web interface stays available at "
        "http://localhost:%s so the configuration can be corrected. "
        "Optimization and inverter control are paused until the next restart.",
        fatal.get("component", "a required interface"),
        actual_port,
    )
    def _rescue_teardown():
        """The little there is to stop: nothing past the failure was started."""
        http_server.stop()
        config_web.stop()

    try:
        _wait_for_shutdown()
    except KeyboardInterrupt:
        logger.info("[Main] Shutting down EOS Connect (user requested)")
    else:
        if RESTART.requested:
            # The way out of rescue mode: the user corrected the setting in the
            # configuration UI the boot server kept serving, and pressed restart.
            RESTART.run(_rescue_teardown)  # never returns

    _rescue_teardown()
    logging.shutdown()
    sys.exit(0)

###################################################################################################
# Initialize startup validator to collect errors during initialization
startup_validator = StartupValidator()

# Initialize interface factory for centralized creation and error handling
interface_factory = InterfaceFactory(startup_validator)

#: How long the fast control loop keeps applying the last optimization result
#: after its slot has ended. The loop runs once a second; the optimizer runs on
#: `refresh_time`, configurable up to 60 minutes, so at quarter-hourly
#: resolution the two stored slots (30 minutes) can expire before the next run.
#: Holding the last decision is the right behaviour there - dropping control
#: because a run is late leaves the inverter on whatever it was last told.
CONTROL_DATA_GRACE_SECONDS = 3600

# Set global time frame base AFTER DB merge (so DB values are respected)
# with validation and fallback
time_frame_base = config_manager.config.get("eos", {}).get("time_frame", 3600)
eos_source = config_manager.config.get("eos", {}).get("source", "eos_server")

try:
    time_frame_base = int(time_frame_base)
except (TypeError, ValueError):
    logger.warning(
        "[Config] Invalid time_frame type (%r); defaulting to 3600", time_frame_base
    )
    time_frame_base = 3600

if time_frame_base not in (900, 3600):
    logger.warning(
        "[Config] Invalid time_frame (%s); defaulting to 3600", time_frame_base
    )
    time_frame_base = 3600
elif time_frame_base == 900 and eos_source not in ("evopt", "local_evopt"):
    # Whether the Akkudoktor EOS server can plan quarter-hourly depends on its
    # build, so it is asked rather than assumed (issue #353). The old
    # /optimize endpoint runs GENETIC0, whose interval is a computed constant
    # of 3600 s; only /v1/optimize accepts 900, and only recent builds have it.
    #
    # This has to happen here, before the optimization interface is built: the
    # answer decides the width of every series the run assembles, and that is
    # settled long before any backend exists.
    _eos_config = config_manager.config.get("eos", {})
    _eos_base_url = (
        f"http://{_eos_config.get('server', '192.168.1.1')}"
        f":{_eos_config.get('port', 8503)}"
    )
    if eos_source == "eos_server" and supports_genetic_optimize(_eos_base_url):
        logger.info(
            "[Config] EOS server at %s plans in 15-min slots - keeping time_frame 900",
            _eos_base_url,
        )
    else:
        logger.warning(
            "[Config] 15-min time_frame is not available with this Akkudoktor EOS "
            "server - its optimize endpoint plans in hourly slots only. Using 3600. "
            "A newer EOS build supports it; EVopt and Local EVopt always do."
        )
        time_frame_base = 3600

# PHASE 2: Initialize core interfaces (critical - stop on failure)
eos_interface = interface_factory.create_optimization_interface(
    config=config_manager.config["eos"],
    time_frame_base=time_frame_base,
    timezone=time_zone,
    critical=True,
    inverter_max_grid_charge_rate_w=config_manager.config["inverter"].get(
        "max_grid_charge_rate", 10000
    ),
    inverter_max_pv_charge_rate_w=config_manager.config["inverter"].get(
        "max_pv_charge_rate", 10000
    ),
)

with BOOT.step("base_control"):
    base_control = BaseControl(config_manager.config, time_zone, time_frame_base)

# PHASE 3: Initialize other interfaces using factory
# The Victron min_soc method restores the ESS minimum SoC to the battery's configured
# minimum. Taking it from config rather than reading it back off the inverter keeps a
# restart in the middle of "avoid discharge" from adopting the raised value for good.
inverter_interface = interface_factory.create_inverter_interface(
    {
        **config_manager.config["inverter"],
        "victron_load_config": config_manager.config.get("load", {}),
        "battery_min_soc_percentage": config_manager.config.get("battery", {}).get(
            "min_soc_percentage"
        ),
    },
    critical=True,
)

# Managed loads are built before the load interface because the interface needs to know
# which power sensors to strip out of the household base load: their predicted
# consumption is added back on top, and counting the same appliance twice is exactly
# what makes a heat pump in `additional_load_1` worse than not configuring it at all.
# Its forecast sources are attached further down, once the interfaces they read from
# exist.
load_manager = interface_factory.create_managed_load_manager(
    entries=config_manager.config.get("managed_loads", []),
    time_frame_base=time_frame_base,
    time_zone=time_zone,
    store=config_web.managed_load_store,
    cycle_seconds=config_manager.config.get("load", {}).get(
        "managed_loads_cycle_seconds", 300
    ),
    max_power_w=config_manager.config.get("load", {}).get(
        "managed_loads_max_power_w", 0
    ),
) or ManagedLoadManager([], time_frame_base, time_zone)

load_interface = interface_factory.create_load_interface(
    config_manager.config.get("load", {}),
    time_frame_base,
    time_zone,
    request_timeout=config_manager.config.get("request_timeout", 10),
    critical=True,
    # Passed unbound: enabling or disabling a managed load is hot-reloadable, and a
    # disabled one stops contributing its forecast immediately. Capturing the list
    # here would leave its history subtracted from the base load until a restart,
    # which reads as a household that is lighter than it really is.
    extra_subtract_sensors=load_manager.subtract_sensors,
    # The Additional Load is handed to the optimizer as a shiftable appliance, so its
    # measured history leaves the base load - but only EOS places it. EVopt reads no
    # such device and returns a zero appliance array, so under it the subtraction had
    # nothing putting the energy back and the appliance simply vanished from the
    # forecast. A plain value, not a callable: `eos.source` needs a restart anyway.
    places_additional_load=eos_interface.places_home_appliance,
)

# The days a load profile is switched on are state, not settings: they are kept
# under an internal key, so they survive a restart but stay out of the settings page.
LOAD_PROFILE_DAYS_KEY = "_load_profile_days"
load_profiles = LoadProfiles(
    time_zone,
    config_manager.config.get("load", {}).get("profiles"),
    days=(
        config_web.store.get(LOAD_PROFILE_DAYS_KEY, {})
        if config_web.store is not None
        else {}
    ),
)

# Configured and ignored is the worst of the three states, so it gets said out loud
# once. The energy is no longer lost - it stays in the household forecast - but the
# shifting the setting promises does not happen, and nothing else on the page would
# tell anyone that.
if (
    config_manager.config.get("load", {}).get("additional_load_1_sensor", "")
    and not eos_interface.places_home_appliance
):
    startup_validator.add_error(
        "configuration",
        "additional_load",
        "warning",
        "Additional Load is not placed by this optimizer",
        "An Additional Load sensor is configured, but only the EOS Server backend "
        "schedules that appliance. Its consumption stays in the household load "
        "forecast at the times it ran historically, and no start time is published. "
        "Configure it as a Managed Load to have the optimizer choose when it runs.",
        action_required=False,
        config_link="#load",
    )

# Build the load profile now rather than inside the first optimizer run. It is derived
# from four finished historical days, so it changes only at midnight and the interface
# holds it until then - but the build itself reads the recorder, and on a large one
# that is the slowest thing in a run. Paying for it here keeps it out of the loop.
#
# Starting up matters more than starting up with a profile: the optimizer loop retries
# on its own, and the same failure there is caught and logged rather than fatal.
if load_interface is not None:
    try:
        with BOOT.step("load_profile"):
            load_interface.refresh_load_profile()
    except (requests.exceptions.RequestException, ValueError, KeyError) as e:
        logger.warning(
            "[Main] Could not build the load profile at startup (%s); "
            "the first optimization run will try again.",
            e,
        )

battery_config = dict(config_manager.config["battery"])
# price.feed_in_price is ct/kWh; BatteryPriceHandler.pv_cost_euro_per_kwh expects €/kWh
battery_config["feed_in_price"] = (
    config_manager.config.get("price", {}).get("feed_in_price", 0.0) / 100.0
)
# battery.price_ct_kwh_accu is ct/kWh (user-facing); BatteryInterface/
# BatteryPriceHandler expect price_euro_per_wh_accu in €/Wh internally
battery_config.pop("price_ct_kwh_accu", None)
battery_config["price_euro_per_wh_accu"] = (
    config_manager.config.get("battery", {}).get("price_ct_kwh_accu", 0.0) / 100000.0
)

battery_interface = interface_factory.create_battery_interface(
    battery_config,
    load_interface,
    time_zone,
    base_control,
    request_timeout=config_manager.config.get("request_timeout", 10),
    critical=True,
)

# All four interfaces the application cannot work without have now been
# attempted. The factory no longer raises on a critical failure, so this is the
# one place that decides what a failure means — and the last point at which
# nothing below has been touched yet.
if BOOT.fatal:
    _enter_rescue_mode()  # never returns

# Non-critical interfaces (startup continues if these fail)
mqtt_interface = interface_factory.create_mqtt_interface(
    config_manager.config["mqtt"], critical=False
) or MqttInterface(config_mqtt=config_manager.config["mqtt"], on_mqtt_command=None)

# EVCC interface must be created BEFORE price interface (for EVCC price source support)
# An inverter of its own means EOS Connect controls the battery directly - EVCC doing
# the same is then a conflict to warn about (#438). Through EVCC ("evcc") there is one
# controller, and "default" controls nothing.
evcc_interface = interface_factory.create_evcc_interface(
    config_manager.config.get("evcc", {}).get("url", ""),
    ext_bat_mode=config_manager.config["inverter"]["type"] == "evcc",
    critical=False,
    watch_battery_control=config_manager.config["inverter"]["type"]
    not in ("evcc", "default"),
) or EvccInterface(
    url="",
    ext_bat_mode=config_manager.config["inverter"]["type"] == "evcc",
    update_interval=10,
    on_charging_state_change=None,
)

# When EVCC is the data source for load and battery, it is not merely an optional
# integration any more - the load profile and the SOC both read it. An unreachable
# EVCC then degrades those inputs silently (default profile, 5% SOC), which is the
# situation the startup panel exists to make visible.
if config_manager.config.get("data_source", {}).get("type") == "evcc" and (
    not getattr(evcc_interface, "evcc_version", None)
):
    startup_validator.add_error(
        "connectivity",
        "evcc_data_source",
        "warning",
        "EVCC data source unreachable",
        "EVCC is selected as the data source but its state endpoint did not answer "
        "at startup. The load profile falls back to the built-in curve and the "
        "battery SOC to 5% until EVCC is reachable.",
        action_required=True,
        config_link="#evcc",
    )

price_interface = interface_factory.create_price_interface(
    config_manager.config["price"],
    time_frame_base,
    time_zone,
    evcc_interface,
    critical=False,
) or PriceInterface(
    config_manager.config["price"], time_frame_base, time_zone, evcc_interface
)

# Feed-in price interface (for dynamic export pricing)
# Defensive check: ensure price config is a dict before accessing it
price_config = config_manager.config.get("price", {})
if not isinstance(price_config, dict):
    logger.warning(
        "[Main] Price config section is not a dict (got %s), using empty defaults. "
        "This indicates a critical configuration loading issue.",
        type(price_config).__name__,
    )
    price_config = {}

feed_in_config = {
    "source": price_config.get("feed_in_source", "fixed"),
    "zone": price_config.get("feed_in_zone", "DK1"),
    "static_adder_ct_kwh": price_config.get(
        "feed_in_static_adder", 0.0
    ),  # ct/kWh (standard unit)
    "multiplier": price_config.get("feed_in_multiplier", 1.0),
    "fixed_price_ct_kwh": price_config.get("feed_in_price", 0.0),  # ct/kWh
    "negative_price_switch": price_config.get(
        "feed_in_negative_price_switch", False
    ),  # Clamp negative prices to 0 if enabled
    # Timeseries source connection; the merger has already resolved central-HA
    # mode into feed_in_data_url/feed_in_data_token.
    "data_url": price_config.get("feed_in_data_url", ""),
    "data_path": price_config.get("feed_in_data_path", "attributes.data"),
    "data_token": price_config.get("feed_in_data_token", ""),
    "value_unit": price_config.get("feed_in_value_unit", "EUR/kWh"),
    # Stromligning: 'supplierId' or 'supplierId/productId' (production agreement)
    "token": price_config.get("feed_in_token", ""),
}

feed_in_price_interface = interface_factory.create_feed_in_price_interface(
    feed_in_config, time_frame_base, time_zone, evcc_interface, critical=False
) or FeedInPriceInterface(feed_in_config, time_frame_base, time_zone, evcc_interface)


def site_location():
    """
    Coordinates for this installation, or None.

    Only the outside-temperature forecast needs them, and only when no PV installation
    already carries a pair - which is every PV source that is not location-based
    (EVCC, Solcast, Victron, timeseries). ``PvInterface`` prefers a PV entry, so this is
    a fallback rather than an override: an existing install keeps working untouched.
    """
    lat = config_manager.config.get("latitude", 0.0)
    lon = config_manager.config.get("longitude", 0.0)
    return (lat, lon)


# The optimizer is not the only consumer: an outdoor managed load needs the curve too,
# and the default backend does not ask for one.
temperature_forecast_enabled = wants_temperature_forecast(
    config_manager.config.get("eos", {}),
    also_needed=load_manager.needs_outdoor_temperature(),
)

pv_interface = interface_factory.create_pv_interface(
    config_manager.config["pv_forecast_source"],
    config_manager.config["pv_forecast"],
    time_frame_base,
    config_manager.config.get("evcc", {}),
    config_manager.config.get("data_source", {}),
    temperature_forecast_enabled,
    config_manager.config.get("time_zone", "UTC"),
    critical=False,
    site_location=site_location(),
) or PvInterface(
    config_manager.config["pv_forecast_source"],
    config_manager.config["pv_forecast"],
    time_frame_base,
    {
        "url": config_manager.config.get("evcc", {}).get("url", ""),
        "data_source": config_manager.config.get("data_source", {}),
    },
    temperature_forecast_enabled,
    config_manager.config.get("time_zone", "UTC"),
    site_location=site_location(),
)

# Initialize PV autoscaler and attach to PvInterface (best-effort)
pv_autoscaler = None
try:
    pv_autoscaler_cfg = config_manager.config.get("pv_autoscaling", {})

    # Central data source values are already applied by the merger (config_web.start_db)
    # when use_ha_central_data_source=True. Log for diagnostics.
    #
    # Only when auto-scaling is actually on. use_ha_central_data_source defaults to
    # True while enabled defaults to False, so every fresh install used to raise a
    # warning on the alerts panel about a missing token for a feature that was not
    # running — and named an empty URL while doing it.
    if not pv_autoscaler_cfg.get("enabled"):
        logger.info("[Main] PvAutoscaler is disabled — skipping data source checks")
    elif pv_autoscaler_cfg.get("use_ha_central_data_source"):
        # Only Home Assistant authenticates these reads. EVCC has no auth at
        # all and openHAB serves items without one, so an empty token there is
        # the correct configuration - not a 401 waiting to happen.
        src = pv_autoscaler_cfg.get("src", "homeassistant")
        wants_token = needs_access_token(src)
        if pv_autoscaler_cfg.get("access_token"):
            token_status = "SET"
        else:
            token_status = "NOT SET" if wants_token else "not needed"
        logger.info(
            "[Main] PvAutoscaler using CENTRAL data source: url=%s, src=%s, token=%s",
            pv_autoscaler_cfg.get("url", "(not set)"),
            src,
            token_status,
        )

        if wants_token and not pv_autoscaler_cfg.get("access_token"):
            logger.warning(
                "[Main] PvAutoscaler: access_token is EMPTY! Requests to %s will fail with 401.",
                pv_autoscaler_cfg.get("url", "(not set)"),
            )
    else:
        logger.info(
            "[Main] PvAutoscaler using MANUAL (non-central) data source: url=%s",
            pv_autoscaler_cfg.get("url", "(not set)"),
        )

    pv_autoscaler = interface_factory.create_pv_autoscaler(
        config=pv_autoscaler_cfg,
        pv_yield_store=config_web.pv_yield_store,
        timezone=time_zone,
        request_timeout=10,
        ssl_ignore=pv_autoscaler_cfg.get("ssl_ignore", False),
        critical=False,
    )
    if pv_autoscaler is not None:
        pv_interface.set_autoscaler(pv_autoscaler)
        # Wire reverse reference so autoscaler can read raw forecasts for comparison
        try:
            pv_autoscaler.set_pv_interface(pv_interface)
        except Exception:
            logger.exception("[Main] Failed to set pv_interface on pv_autoscaler")
        if pv_autoscaler_cfg.get("enabled", False):
            pv_autoscaler.start_update_service()
            # The PV update thread starts inside PvInterface.__init__, so its first fetch
            # already completed unscaled. Re-derive from the raw array it holds rather
            # than leaving the first EOS request uncorrected.
            pv_interface.refresh_scaled_forecast()
    logger.info(
        "[Main] PVAutoscaler initialized (enabled=%s)",
        bool(pv_autoscaler_cfg.get("enabled", False)),
    )
except Exception:
    logger.exception("[Main] Failed to initialize PvAutoscaler")
    pv_autoscaler = None


# Managed loads: sensor access, forecasts and the release publisher.
#
# Everything the manager needs arrives as a callable, which is what keeps the `loads`
# package free of imports from `interfaces` - it asks for "the price series" and does
# not care which interface produced it.
# Names already reported as needing the second connection. Once per name, not
# once per reading - a managed load is polled on every cycle.
_managed_load_unreachable = set()


def _managed_load_connection(sensor):
    """The connection that answers *sensor*, or None if none can.

    A managed load names a household appliance, and EVCC does not meter the
    dishwasher. Asking it anyway returned an empty reading rather than an
    error, so the load looked idle forever while the supplementary connection
    that could have answered sat unused in the same config section.
    """
    primary, supplementary = connections_from_section(
        config_manager.config.get("load", {})
    )
    conn = connection_for(sensor, primary, supplementary)
    if conn is None and sensor not in _managed_load_unreachable:
        _managed_load_unreachable.add(sensor)
        logger.warning(
            "[Main] managed load sensor '%s' is not something EVCC meters, so "
            "it needs the supplementary data source - configure one under "
            "Settings > Data Source, or name an EVCC series instead. The load "
            "reads as unavailable meanwhile. "
            "| Config: #data-source | ACTION REQUIRED",
            sensor,
        )
    return conn


def _managed_load_read_sensor(sensor):
    """Read one entity for a managed load, through the connection that has it."""
    conn = _managed_load_connection(sensor)
    if conn is None:
        return None
    return fetch_remote_state(
        source=conn.src,
        sensor=sensor,
        url=conn.url,
        access_token=conn.access_token,
        request_timeout=config_manager.config.get("request_timeout", 10),
        ssl_ignore=conn.ssl_ignore,
    )


def _managed_load_read_sensor_details(sensor):
    """Read one entity together with its unit, so a kWh counter can be spotted."""
    conn = _managed_load_connection(sensor)
    if conn is None:
        return None
    return fetch_remote_state_details(
        source=conn.src,
        sensor=sensor,
        url=conn.url,
        access_token=conn.access_token,
        request_timeout=config_manager.config.get("request_timeout", 10),
        ssl_ignore=conn.ssl_ignore,
    )


def _managed_load_run_service_calls(steps, variables):
    """Run a managed load's service calls against the Home Assistant it is read from."""
    conn = ha_entity_connection(
        *connections_from_section(config_manager.config.get("load", {}))
    )
    if conn is None or conn.src != "homeassistant":
        if "" not in _managed_load_unreachable:
            _managed_load_unreachable.add("")
            logger.warning(
                "[Main] a managed load has service calls configured, but no data source "
                "is a Home Assistant that could run them "
                "| Config: #data-source | ACTION REQUIRED"
            )
        return False
    return run_service_calls(
        conn.url, conn.access_token, steps, variables,
        ssl_ignore=conn.ssl_ignore, label="LOADS",
    )


def _managed_load_base_load():
    """
    The household base load, for working out the PV surplus in each slot.

    This is the profile *without* managed loads - they were subtracted from the history
    when it was built - which is exactly what "surplus available to a managed load"
    should be measured against.
    """
    slots = EOS_TGT_DURATION * (3600 // time_frame_base)
    return load_interface.get_load_profile(slots)


def _managed_load_pv_counter():
    """
    The household's cumulative PV meter, in kWh, for the solar term in the calibration.

    Borrowed from the auto-scaler rather than configured again: it is the same
    household fact, and a site that has told us once should not have to tell us twice.
    Differencing it across a calibration window gives the exact mean irradiance over
    exactly that window - a passing cloud integrated rather than sampled. None when
    auto-scaling is off or no counter is set, and the calibration then falls back to
    the PV forecast.
    """
    cfg = config_manager.config.get("pv_autoscaling", {}) or {}
    sensor = str(cfg.get("sensor_entity_id", "") or "").strip()
    if not sensor:
        return None
    raw = _managed_load_read_sensor(sensor)
    if raw is None:
        return None
    try:
        return float(str(raw).strip().split()[0])
    except (ValueError, IndexError):
        return None


def _managed_load_temperature_forecast():
    """
    The outdoor forecast, but only when there really is one.

    `get_current_temp_forecast` falls back to a static 15 degree curve, which is
    indistinguishable from a real one and outranked a user's own outdoor sensor. Handing
    back nothing instead lets the manager fall through to that sensor, which is a real
    measurement even if it cannot see into tomorrow.
    """
    if not pv_interface.has_real_temperature_forecast():
        return []
    return pv_interface.get_current_temp_forecast()


def _managed_load_read_profile(entry):
    """
    Fetch one managed load's forecast from the source configured for it.

    The manager owns *when* this happens; all this does is answer. Raising is how a
    failure is reported - the manager keeps the previous profile and warns once, rather
    than blanking the forecast because Home Assistant happened to be restarting.
    """
    # The load section, because that is where the merge puts the central
    # connection: it resolves data_source into load and battery and emits no
    # data_source section of its own. Asking for one returned an empty dict on
    # every database-configured install, which is every install since the
    # settings moved out of config.yaml.
    load_config = config_manager.config.get("load", {})
    return fetch_profile(
        entry,
        connection=load_config,
        time_zone=time_zone,
        ssl_ignore=bool(load_config.get("ssl_ignore", False)),
    )


def publish_managed_load_release(load_id, release):
    """Publish one managed load's release decision when it changes."""
    logger.info(
        "[MAIN] Managed load '%s' is %s (%s)",
        load_id,
        "RELEASED" if release.get("released") else "BLOCKED",
        release.get("reason"),
    )
    mqtt_interface.update_publish_topics(managed_load_topics.build_values(load_manager))


load_manager.sources = ManagedLoadSources(
    read_sensor=_managed_load_read_sensor,
    read_sensor_details=_managed_load_read_sensor_details,
    price=price_interface.get_current_prices,
    feed_in_price=feed_in_price_interface.get_current_feedin_prices,
    pv_forecast=pv_interface.get_current_pv_forecast,
    base_load=_managed_load_base_load,
    temperature_forecast=_managed_load_temperature_forecast,
    pv_counter_kwh=_managed_load_pv_counter,
    read_profile=_managed_load_read_profile,
    run_service_calls=_managed_load_run_service_calls,
)
load_manager.on_release_change = publish_managed_load_release
# The built-in optimizer places contingent loads itself, which means this module must
# stop putting them into the household profile and start handing them over instead.
load_manager.external_scheduler = getattr(
    eos_interface, "schedules_managed_loads", False
)

if load_manager.enabled_ids():
    with BOOT.step("load_sensors"):
        mqtt_interface.register_topics(
            managed_load_topics.build_topics(load_manager)
        )
        load_manager.check_power_sensors()
        load_manager.backfill()
        load_manager.start()
    logger.info(
        "[MAIN] Managed loads active: %s", ", ".join(load_manager.enabled_ids())
    )
else:
    BOOT.skip("load_sensors", "no managed loads configured")

# The plan as time series (#106): opt-in, a few kilobytes per series and run.
PUBLISH_FORECAST_SERIES = bool(
    config_manager.config["mqtt"].get("publish_forecast_series", False)
)
if PUBLISH_FORECAST_SERIES:
    mqtt_interface.register_topics(
        mqtt_forecast_topics.build_topics(price_interface.get_price_currency())
    )


# Callback functions for event handling
def charging_state_callback(new_state):
    """
    Callback function that gets triggered when the charging state changes.
    """
    # update the base control with the new charging state
    base_control.set_current_evcc_charging_state(evcc_interface.get_charging_state())
    base_control.set_current_evcc_charging_mode(evcc_interface.get_charging_mode())
    logger.info("[MAIN] EVCC Event - Charging state changed to: %s", new_state)
    change_control_state()


def battery_state_callback():
    """
    Callback function that gets triggered when the battery state changes.
    """
    logger.debug(
        "[MAIN] Battery Event - State of charge changed to: %s",
        battery_interface.get_current_soc(),
    )
    # update the base control with the new battery state of charge
    change_control_state()


LOAD_PROFILE_SELECTS = {"load/profile_today": "today", "load/profile_tomorrow": "tomorrow"}


def load_profile_topics():
    """The load profiles active today and tomorrow as MQTT topic values."""
    state = load_profiles.state()
    return {
        topic: {"value": state[day] or STANDARD}
        for topic, day in LOAD_PROFILE_SELECTS.items()
    }


def load_profiles_changed(what):
    """
    Keeps the rest in step with the load profiles. New days are stored, published
    and planned with; new profiles change the MQTT choices - the hot reload that
    brought them plans again on its own.
    """
    if what == "days":
        if config_web.store is not None:
            config_web.store.set(LOAD_PROFILE_DAYS_KEY, load_profiles.stored_days())
        optimization_scheduler.request_immediate_run()
    else:
        for topic in LOAD_PROFILE_SELECTS:
            mqtt_interface.update_options(topic, [STANDARD, *load_profiles.names()])
    mqtt_interface.update_publish_topics(load_profile_topics())


def mqtt_control_callback(mqtt_cmd):
    """
    Handles MQTT control commands by parsing the command dictionary and updating the system's state.

    Args:
        mqtt_cmd (dict): Contains "duration" (str, "HH:MM"), "mode" (str/int),
        and "grid_charge_power" (str/int).

    Side Effects:
        - Updates base control mode override.
        - Publishes updated control topics to MQTT.
        - Logs the event and triggers a control state change.
    """
    logger.info("[MAIN] MQTT Event - control command received: %s", mqtt_cmd)

    if "charge_power" in mqtt_cmd:
        # Default to 0 if empty or None
        charge_power = mqtt_cmd.get("charge_power", 0) or 0
        charge_power = int(charge_power) / 1000  # convert to kW
        base_control.set_override_charge_rate(charge_power)
        # update mqtt topics
        mqtt_interface.update_publish_topics(
            {
                "control/override_charge_power": {"value": charge_power * 1000},
            }
        )
        logger.info(
            "[MAIN] MQTT Event - charge_power command to: %s", mqtt_cmd["charge_power"]
        )

    if "discharge_power" in mqtt_cmd:
        discharge_power = int(mqtt_cmd.get("discharge_power", 0) or 0) / 1000  # kW
        base_control.set_override_discharge_rate(discharge_power)
        mqtt_interface.update_publish_topics(
            {"control/override_discharge_power": {"value": discharge_power * 1000}}
        )
        logger.info(
            "[MAIN] MQTT Event - discharge_power command to: %s",
            mqtt_cmd["discharge_power"],
        )

    if "duration" in mqtt_cmd:
        # Default to "02:00" if empty or None
        duration_string = mqtt_cmd.get("duration", "02:00") or "02:00"
        duration_hh = duration_string.split(":")[0]
        duration_mm = duration_string.split(":")[1]
        duration = int(duration_hh) * 60 + int(duration_mm)

        # update the base control with the new charging state
        base_control.set_override_duration(duration)
        # update mqtt topics
        mqtt_interface.update_publish_topics(
            {
                "control/override_end_time": {
                    "value": (
                        datetime.fromtimestamp(
                            base_control.get_override_active_and_endtime()[1], time_zone
                        )
                    ).isoformat()
                },
            }
        )
        logger.info("[MAIN] MQTT Event - duration command to: %s", mqtt_cmd["duration"])

    if "mode" in mqtt_cmd:
        # mode
        mode_value = mqtt_cmd.get("mode")
        if mode_value is None:
            mode_value = base_control.get_current_overall_state_number()
        if int(mode_value) == 7 and not getattr(
            inverter_interface, "supports_force_discharge", False
        ):
            logger.warning(
                "[MAIN] MQTT Event - discharge to grid ignored: this inverter cannot"
                " force a discharge"
            )
            return
        if int(mode_value) == 7 and base_control.get_override_discharge_rate() <= 0:
            # No power chosen yet: the battery's own limit, as the dialog offers.
            base_control.set_override_discharge_rate(
                config_manager.config["battery"]["max_charge_power_w"] / 1000
            )
        # update the base control with the new charging state
        base_control.set_mode_override(int(mode_value))
        # update mqtt topics
        mqtt_interface.update_publish_topics(
            {
                "control/override_charge_power": {
                    "value": base_control.get_override_charge_rate() * 1000
                },
                "control/override_active": {
                    "value": base_control.get_override_active_and_endtime()[0]
                },
                "control/override_end_time": {
                    "value": (
                        datetime.fromtimestamp(
                            base_control.get_override_active_and_endtime()[1], time_zone
                        )
                    ).isoformat()
                },
            }
        )
        logger.info("[MAIN] MQTT Event - control command to: %s", mqtt_cmd["mode"])
        change_control_state()
    # Check for battery SOC limit keys
    if "soc_min" in mqtt_cmd:
        soc_min = int(mqtt_cmd.get("soc_min", battery_interface.get_min_soc()))
        battery_interface.set_min_soc(soc_min)

        mqtt_interface.update_publish_topics(
            {
                "battery/soc_min": {"value": battery_interface.get_min_soc()},
            }
        )
        logger.info("[MAIN] MQTT Event - battery soc limit command: %s", mqtt_cmd)
    if "soc_max" in mqtt_cmd:
        soc_max = int(mqtt_cmd.get("soc_max", battery_interface.get_max_soc()))
        battery_interface.set_max_soc(soc_max)

        mqtt_interface.update_publish_topics(
            {
                "battery/soc_max": {"value": battery_interface.get_max_soc()},
            }
        )
        logger.info("[MAIN] MQTT Event - battery soc limit command: %s", mqtt_cmd)

    for topic, start in LOAD_PROFILE_SELECTS.items():
        key = topic.replace("/", "_")
        if key in mqtt_cmd:
            try:
                load_profiles.activate(mqtt_cmd[key], start)
                logger.info("[MAIN] MQTT Event - %s: %s", key, mqtt_cmd[key])
            except (TypeError, ValueError) as exc:
                logger.warning("[MAIN] MQTT Event - %s: %s", key, exc)


# wait for the interfaces to initialize - depend on entries for pv_forecast
init_time = 3 + 1 * len(config_manager.config["pv_forecast"])
logger.info("[Main] Waiting %s seconds for interfaces to initialize", init_time)
with BOOT.step("settle", f"{init_time} s"):
    time.sleep(init_time)

# The PV forecast is not waited for here: its first fetch can take longer than any
# fixed wait, and holding the start back kept the dashboard and the control loop
# waiting with it. The optimization waits for its inputs itself (input_readiness),
# and the dashboard says what it is waiting for.

# Perform initial battery price calculation if enabled (blocking, synchronous)
# This ensures the first optimization run has the correct battery price
try:
    with BOOT.step("battery_price"):
        battery_interface.perform_initial_price_calculation()
except (OSError, RuntimeError, ValueError, TypeError) as e:
    startup_validator.add_error(
        "configuration",
        "battery_price_calculation",
        "warning",
        "Battery price calculation failed",
        f"Initial battery price calculation error: {str(e)}. System continues with default prices.",
        action_required=False,
    )
    logger.warning("[Main] Battery price calculation failed: %s", str(e))


# Callback for update status changes (publishes to MQTT)
def on_update_status_change(status):
    """Called when update status changes (update becomes available or unavailable)."""
    try:
        mqtt_interface.update_publish_topics(
            {
                "system/update_available": {
                    "value": str(status["update_available"]).lower()
                },
                "system/current_version": {"value": status["current_version"]},
                "system/latest_version": {"value": status.get("latest_version") or ""},
                "system/update_check_enabled": {
                    "value": str(status["enabled"]).lower()
                },
            }
        )
        logger.info("[UPDATE-CHECK] Published status change to MQTT")
    except (KeyError, TypeError, ValueError) as e:
        logger.error("[UPDATE-CHECK] Error publishing to MQTT: %s", e)


# Initialize update checker (checks for Docker image updates)
# Automatically disabled for Home Assistant Add-on users
with BOOT.step("update_checker"):
    update_checker = UpdateChecker(
        current_version=__version__,
        check_interval=43200,
        on_status_change=on_update_status_change,
    )

# Publish initial update status to MQTT
try:
    initial_status = update_checker.get_update_status()
    on_update_status_change(initial_status)
except (KeyError, TypeError, ValueError) as e:
    logger.error("[UPDATE-CHECK] Error publishing initial status to MQTT: %s", e)

# pv_interface.test_output()
# sys.exit(0)  # exit if the interfaces are not initialized correctly


def _deferred_inverter_initialization():
    """
    Initialize the inverter interface in a background thread after web server starts.

    This prevents the app from hanging if the inverter is unreachable during startup.
    If initialization fails, the app falls back to NullInverter for display-only mode.
    """
    global inverter_interface  # pylint: disable=global-statement

    logger.info("[Main] Starting deferred inverter initialization in background...")

    # Attempt initialization with timeout
    success = interface_factory.initialize_inverter_deferred(
        inverter_interface, timeout_seconds=30
    )

    if not success:
        logger.error(
            "[Main] Inverter initialization failed; switching to NullInverter (display-only mode)"
        )
        # Fall back to NullInverter for display-only mode
        inverter_interface = NullInverter(config_manager.config["inverter"])
        logger.info("[Main] Switched to NullInverter; inverter control is disabled")
    else:
        logger.info("[Main] Inverter is ready for control")


# What the managed loads contributed to the last request, per load, in the same
# midnight-anchored slot space as `gesamtlast` and discounted for the partial slot the
# same way. The chart draws it as its own band and takes it back out of the Load bar;
# without it a forecast load is in the Load bar with nothing to say so, which is what
# issue #362 reported. Set on every run of `create_optimize_request`.
last_managed_forecast = {}

# What the load profiles added to the last request, in Wh per slot, and the
# household forecast they were added to, as average W per profile block.
last_load_profile = []
last_load_typical = {}


# summarize all date
def create_optimize_request(run_now=None):
    """
    Creates an optimization request payload for energy management systems.

    Args:
        run_now (datetime): The instant the run is asked for. The backend counts
            the run's slots from the same instant, so the in-progress slot
            discounted here is the one it plans first.

    Returns:
        dict: A dictionary containing the payload for the optimization request.
    """

    def get_dst_change_in_next_48(tz, start_dt=None):
        """
        Returns:
            0 if no DST change in next 48 hours,
            +N if DST fallback (extra hour) at Nth hour from now,
            -N if DST spring forward (missing hour) at Nth hour from now.
        """
        if start_dt is None:
            start_dt = datetime.now(tz)
        if start_dt.tzinfo is None:
            start_dt = tz.localize(start_dt)
        prev_offset = start_dt.utcoffset()
        for i in range(1, 49):
            check_dt = tz.normalize(start_dt + timedelta(hours=i))
            offset = check_dt.utcoffset()
            if offset != prev_offset:
                # DST change detected
                if offset > prev_offset:
                    logger.debug("[DST] Spring forward detected at hour %s: -%s", i, i)
                    return -i  # hour lost
                logger.debug("[DST] Fall back detected at hour %s: +%s", i, i)
                return i  # hour gained
            prev_offset = offset
        logger.debug("[DST] No DST change detected in next 48 hours (0)")
        return 0

    def get_ems_data():

        pv_prognose_wh = pv_interface.get_current_pv_forecast()
        if not pv_prognose_wh and not pv_interface.has_forecast_source():
            # No PV configured: plan with none, rather than send an empty series no
            # backend accepts. A source that has simply not delivered yet never
            # gets here - the run loop waits for it (input_readiness).
            pv_prognose_wh = [0.0] * horizon_slots(time_frame_base)
        strompreis_euro_pro_wh = price_interface.get_current_prices()
        # Use dynamic feed-in prices from FeedInPriceInterface instead of
        # constant PriceInterface value
        einspeiseverguetung_euro_pro_wh = (
            feed_in_price_interface.get_current_feedin_prices()
        )
        feed_in_price_interface.check_currency_match(
            price_interface.src, price_interface.get_price_currency()
        )
        slots_per_hour = 3600 // time_frame_base
        gesamtlast = load_interface.get_load_profile(EOS_TGT_DURATION * slots_per_hour)
        typical = load_profiles.block_averages(gesamtlast, time_frame_base, run_now)
        gesamtlast, profile_wh = load_profiles.raise_profile(
            gesamtlast, time_frame_base, run_now
        )
        # Managed loads join the household profile here, and nowhere else. Applied
        # before the partial-slot scaling below so the in-progress slot is discounted
        # once, consistently, for base load and contributions alike.
        gesamtlast, managed_forecast = load_manager.apply(
            gesamtlast, time_frame_base, per_load=True
        )

        eos_source_for_scale = config_manager.config.get("eos", {}).get(
            "source", "eos_server"
        )
        if eos_source_for_scale in ("evopt", "local_evopt"):
            now = run_now or datetime.now(time_zone)
            # Absolute seconds since true local midnight: the arrays indexed
            # below are midnight-anchored, and the wall clock sits one slot off
            # against them for ~21 hours after each DST transition. The modulo
            # phase is identical either way (DST shifts whole hours), but it
            # has to share the index's anchor.
            seconds_since_midnight = int(
                (now - local_midnight(time_zone, now)).total_seconds()
            )
            scale_factor = (
                time_frame_base - (seconds_since_midnight % time_frame_base)
            ) / time_frame_base

            current_slot = seconds_since_midnight // time_frame_base

            # Discount our own copies. Both series are backed by a cache on the
            # interface that produced them, and scaling a slot in place accumulated
            # into that cache: the in-progress slot was discounted again on every
            # optimizer run, decaying towards zero until the next provider fetch.
            pv_prognose_wh = list(pv_prognose_wh)
            gesamtlast = list(gesamtlast)
            for ts in (pv_prognose_wh, gesamtlast, profile_wh):
                if ts and len(ts) > current_slot:
                    ts[current_slot] *= scale_factor
                    logger.debug(
                        "[EOS_Request] Adjusted forecast for slot %d to %.2f Wh "
                        + "due to partial slot",
                        current_slot + 1,
                        ts[current_slot],
                    )
            # The contributions ride along: they are part of the figure that was just
            # discounted, and a band the chart subtracts from the Load bar has to have
            # had the same arithmetic done to it or the current slot goes negative.
            for series in managed_forecast.values():
                if series and len(series) > current_slot:
                    series[current_slot] *= scale_factor

        global last_managed_forecast, last_load_profile, last_load_typical  # pylint: disable=global-statement
        last_managed_forecast = managed_forecast
        last_load_profile = profile_wh
        last_load_typical = typical

        return {
            "pv_prognose_wh": pv_prognose_wh,
            "strompreis_euro_pro_wh": strompreis_euro_pro_wh,
            "einspeiseverguetung_euro_pro_wh": einspeiseverguetung_euro_pro_wh,
            "preis_euro_pro_wh_akku": battery_interface.get_price_euro_per_wh(),
            "gesamtlast": gesamtlast,
        }

    def get_pv_akku_data():
        # Every optimizer gets the fixed limit, never the charging curve's current value.
        # EOS and EVopt take one scalar for all 48 hours, and both use it as the
        # discharge limit as well: the curve's value at a nearly full battery (0.05 C)
        # capped the planned discharge at a few hundred watts (#355). The curve still
        # limits real charging - the control loop caps every setpoint with
        # get_max_charge_power() - and local_evopt applies it slot by slot in its plan
        # (see OptimizationInterface.optimize).
        max_charge_power = config_manager.config["battery"]["max_charge_power_w"]

        logger.info(
            "[CHARGE_DEMAND] Optimizer request preparation: max_charge_power=%s W "
            "(fixed; current charging curve value=%s W, charging_curve_enabled=%s)",
            max_charge_power,
            battery_interface.get_max_charge_power(),
            config_manager.config["battery"].get("charging_curve_enabled", True),
        )

        # Store this value in base_control so it can use the same value when
        # converting relative charge demands back to absolute values
        # This prevents sawtooth patterns caused by mismatched max_charge_power values
        base_control.optimization_max_charge_power_w = max_charge_power

        current_soc = round(battery_interface.get_current_soc())
        if isinstance(inverter_interface, VictronInverter):
            battery_interface.set_inverter_min_soc(
                inverter_interface.get_planning_min_soc(battery_interface.min_soc_set)
            )

        akku_object = {
            "capacity_wh": config_manager.config["battery"]["capacity_wh"],
            "charging_efficiency": config_manager.config["battery"][
                "charge_efficiency"
            ],
            "discharging_efficiency": config_manager.config["battery"][
                "discharge_efficiency"
            ],
            "max_charge_power_w": max_charge_power,
            "initial_soc_percentage": current_soc,
            "min_soc_percentage": battery_interface.get_min_soc(),
            "max_soc_percentage": battery_interface.get_max_soc(),
        }
        if eos_interface.is_eos_version_at_least("0.0.2"):
            akku_object = {"device_id": "battery1", **akku_object}
        return akku_object

    def get_wechselrichter_data():
        wechselrichter_object = {
            "max_power_wh": config_manager.config["inverter"]["max_pv_charge_rate"],
        }
        # The grid charge rate caps the planned grid charge on its own, apart from the
        # battery's limit, which still holds for PV charging (#390). Left out at 0:
        # EOS reads 0 as "no AC charging at all". The EOS backend drops the key for a
        # server that does not know it.
        max_grid_charge_rate = config_manager.config["inverter"].get(
            "max_grid_charge_rate", 0
        )
        if max_grid_charge_rate and max_grid_charge_rate > 0:
            wechselrichter_object["max_ac_charge_power_w"] = max_grid_charge_rate
        if eos_interface.is_eos_version_at_least("0.0.2"):
            wechselrichter_object = {
                "device_id": "inverter1",
                **wechselrichter_object,
            }  # at top
            wechselrichter_object["battery_id"] = "battery1"  # at the bottom
        return wechselrichter_object

    def get_eauto_data():
        eauto_object = {
            "capacity_wh": 27000,
            "charging_efficiency": 0.90,
            "discharging_efficiency": 0.95,
            "max_charge_power_w": 7360,
            "initial_soc_percentage": 50,
            "min_soc_percentage": 5,
            "max_soc_percentage": 100,
        }
        if eos_interface.is_eos_version_at_least("0.0.2"):
            eauto_object = {"device_id": "ev1", **eauto_object}
        return eauto_object

    def get_dishwasher_data():
        consumption_wh = config_manager.config["load"].get(
            "additional_load_1_consumption", 1
        )
        if not consumption_wh or consumption_wh == 0:
            consumption_wh = 1
        duration_h = config_manager.config["load"].get("additional_load_1_runtime", 1)
        if not duration_h or duration_h == 0:
            duration_h = 1
        dishwasher_object = {
            "consumption_wh": consumption_wh,
            "duration_h": duration_h,
        }
        if eos_interface.is_eos_version_at_least("0.0.2"):
            dishwasher_object = {"device_id": "additional_load_1", **dishwasher_object}
        # if eos_interface.get_eos_version() == "0.1.0+dev":
        #     time_windows = [{"duration": "2", "start_time": "10:00"}]
        #     dishwasher_object = {"time_windows": time_windows, **dishwasher_object}
        return dishwasher_object

    dst_change_detected = get_dst_change_in_next_48(time_zone)

    temperature_forecast = pv_interface.get_current_temp_forecast()
    if dst_change_detected != 0:
        logger.info(
            "[Main] DST change detected: in %s hours there will be a shift with %s - please check"
            + " https://github.com/ohAnd/EOS_connect/issues/130#issuecomment-3444749335"
            + " for details.",
            abs(dst_change_detected),
            "1 hour plus" if dst_change_detected > 0 else "1 hour minus",
        )
    #     temperature_forecast = adjust_forecast_array_for_dst(
    #         temperature_forecast, dst_change_detected
    #     )

    payload = {
        "ems": get_ems_data(),
        "pv_akku": get_pv_akku_data(),
        "inverter": get_wechselrichter_data(),
        "eauto": get_eauto_data(),
        "dishwasher": get_dishwasher_data(),
        "temperature_forecast": temperature_forecast,
        "start_solution": eos_interface.get_last_start_solution(),
    }
    logger.debug(
        "[Main] optimize request payload - startsolution: %s", payload["start_solution"]
    )
    return payload


def appliance_start_datetime():
    """The absolute instant washingstart names, or None when there is none.

    washingstart is a slot index into the 48-hour midnight-anchored arrays, so
    it reaches 47 - anything from 24 up is TOMORROW. It counts from the midnight
    of the response it came with, not from today's: between midnight and the
    next run that is yesterday, and counting from today put the start a day late.
    """
    slot = eos_interface.get_home_appliance_start_hour()
    if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
        return None
    anchor = eos_interface.get_plan_anchor() or local_midnight(time_zone)
    # astimezone() re-normalizes the pytz offset across a DST transition.
    return (anchor + timedelta(hours=slot)).astimezone(time_zone)


def appliance_start_clock_hour():
    """washingstart as an hour of the clock, for the MQTT/HA boundary.

    Internally washingstart is a slot index into the midnight-anchored arrays;
    the published value keeps its documented hour-of-day meaning so existing
    Home Assistant templates go on working.

    It is 0-23, so it cannot say WHICH day: a wash scheduled for 06:00 tomorrow
    publishes the same 6 as one scheduled for 06:00 today. The companion topic
    control/eos_homeappliance_start_time carries the full timestamp for anyone
    who needs to tell them apart.
    """
    slot = eos_interface.get_home_appliance_start_hour()
    if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
        return slot
    start = appliance_start_datetime()
    return start.hour if start is not None else slot


def appliance_start_timestamp():
    """washingstart as an ISO8601 instant, for the new companion topic."""
    start = appliance_start_datetime()
    return start.isoformat() if start is not None else None


last_control_data = {
    "current_soc": None,
    "ac_charge_demand": None,
    "dc_charge_demand": None,
    "discharge_allowed": None,
}


def setting_control_data(
    ac_charge_demand_rel,
    dc_charge_demand_rel,
    discharge_allowed,
    dyn_override_active=None,
    control_entry=None,
):
    """
    Process the optimized response from EOS and update the load interface.

    Args:
        ac_charge_demand_rel (float): The relative AC charge demand.
        dc_charge_demand_rel (float): The relative DC charge demand.
        discharge_allowed (bool): Whether discharge is allowed (True/False).
        dyn_override_active (bool | None): Dynamic PV>Load override state of the
            control entry the values were taken from. None falls back to the
            current slot's entry.
        control_entry (dict | None): The control entry the values were taken from,
            for the battery feed-in it carries. None falls back to the current
            slot's entry.
    """
    # Safety check: Prevent AC charging if battery SoC exceeds maximum
    current_soc = battery_interface.get_current_soc()
    max_soc = config_manager.config["battery"]["max_soc_percentage"]

    if (
        last_control_data["current_soc"] is not None
        and last_control_data["ac_charge_demand"] is not None
    ):
        if (
            current_soc >= max_soc
            and ac_charge_demand_rel > 0
            and last_control_data["current_soc"] != current_soc
            and last_control_data["ac_charge_demand"] != ac_charge_demand_rel
        ):
            logger.warning(
                "[Main] EOS requested AC charging (%s) but battery SoC (%s%%)"
                + " at/above maximum (%s%%) - overriding to 0",
                ac_charge_demand_rel,
                current_soc,
                max_soc,
            )
            ac_charge_demand_rel = 0  # Override EOS decision for safety

    # The state of charge and its floor first: whether the battery may feed in
    # is decided from them as soon as the feed-in demand is set.
    base_control.set_current_battery_soc(current_soc)
    base_control.set_min_soc_floor(battery_interface.get_min_soc())
    if control_entry is None:
        control_entry = eos_interface.get_last_control_data()[0]
    base_control.set_current_ac_charge_demand(ac_charge_demand_rel)
    base_control.set_current_dc_charge_demand(dc_charge_demand_rel)
    base_control.set_current_discharge_allowed(bool(discharge_allowed))
    base_control.set_current_discharge_to_grid_demand(
        control_entry.get("discharge_to_grid_demand", 0),
        control_entry.get("discharge_to_grid_export_demand", 0),
    )

    # Set the dynamic override discharge allowed active flag from latest optimization data
    if dyn_override_active is None:
        dyn_override_active = eos_interface.get_last_control_data()[0].get(
            "dyn_override_active", False
        )
    base_control.set_dyn_override_discharge_allowed_active(dyn_override_active)

    # set the current battery state of charge
    base_control.set_current_battery_soc(battery_interface.get_current_soc())
    # getting the current charging state from evcc
    base_control.set_current_evcc_charging_state(evcc_interface.get_charging_state())
    base_control.set_current_evcc_charging_mode(evcc_interface.get_charging_mode())

    # Publish MQTT after all states are set to reflect the final combined state
    ac_power_for_mqtt = base_control.get_needed_ac_charge_power()
    # Only log MQTT publish on change (logging happens in get_needed_ac_charge_power)
    mqtt_interface.update_publish_topics(
        {
            "control/eos_ac_charge_demand": {"value": ac_power_for_mqtt},
            "control/eos_dc_charge_demand": {
                "value": base_control.get_current_dc_charge_demand()
            },
            "control/eos_discharge_allowed": {
                "value": base_control.get_effective_discharge_allowed()
            },
            "control/eos_discharge_to_grid_demand": {
                "value": base_control.get_current_discharge_to_grid_power()
            },
        }
    )

    last_control_data["current_soc"] = current_soc
    last_control_data["ac_charge_demand"] = ac_charge_demand_rel
    last_control_data["dc_charge_demand"] = dc_charge_demand_rel
    last_control_data["discharge_allowed"] = discharge_allowed


class OptimizationScheduler:
    """
    A scheduler class that manages the periodic execution of an optimization process
    in a background thread. The class is responsible for starting, stopping, and
    managing the lifecycle of the optimization service.
    Attributes:
        update_interval (int): The interval in seconds between optimization runs.
        _update_thread_optimization_loop (threading.Thread): The background thread
            running the optimization loop.
        _stop_event (threading.Event): An event used to signal the thread to stop.
    Methods:
        __start_update_service_optimization_loop():
        shutdown():
        _update_state_loop():
        __run_optimization_loop():
    """

    #: What the dashboard shows until the first optimization response arrives.
    FIRST_RUN_PLACEHOLDER = {
        "status": "starting up",
        "message": (
            "The first request has been sent to EOS and is now waiting for "
            "the completion of the first optimization run."
        ),
    }

    def __init__(self, update_interval):
        self.update_interval = update_interval
        # The managed-load records ride alongside the request they were sent with.
        # Without them a captured request cannot be replayed: the record carries the
        # gate state and the commitment, and those are what change between two solves
        # that see an identical request.
        self.last_managed_loads = json.dumps(
            {"status": "Awaiting first optimization run"}, indent=4
        )
        self.last_request_response = {
            "request": json.dumps(
                {
                    "status": "Awaiting first optimization run",
                },
                indent=4,
            ),
            "response": json.dumps(self.FIRST_RUN_PLACEHOLDER, indent=4),
        }
        self.current_state = {
            "request_state": None,
            "last_request_timestamp": None,
            # initialize with startup time stamp to avoid confusion in gui
            "last_response_timestamp": datetime.now(time_zone).isoformat(),
            "next_run": None,
        }
        self._update_thread_optimization_loop = None
        # The wait for input series (see __inputs_ready): since when, whether it has
        # been reported as a warning, and which short series were last reported.
        self._input_wait = {
            "since": None,
            "warned": False,
            "short": frozenset(),
            "checked": (),
        }
        self._stop_event = threading.Event()
        self._immediate_run_event = threading.Event()
        self._last_avg_runtime = 120  # Initialize with a default value
        self._last_dyn_override_array = []  # Initialize override array for chart
        self._optimization_loop_errors = LoopErrorLog(
            logger, "[OPTIMIZATION]", "optimization loop"
        )
        self.__start_update_service_optimization_loop()
        self._update_thread_control_loop = None
        self._stop_event_control_loop = threading.Event()
        self._control_loop_errors = LoopErrorLog(
            logger, "[OPTIMIZATION]", "control loop"
        )
        self.__start_update_service_control_loop()
        self._update_thread_data_loop = None
        self._stop_event_data_loop = threading.Event()
        self._data_loop_errors = LoopErrorLog(logger, "[OPTIMIZATION]", "data loop")
        self.__start_update_service_data_loop()

    def get_last_managed_loads(self):
        """The managed-load records sent with the last request, as JSON text."""
        return self.last_managed_loads

    def get_last_request_response(self):
        """
        Returns the last request response.
        """
        return self.last_request_response

    def get_current_state(self):
        """
        Returns the current state of the optimization scheduler.
        """
        return self.current_state

    def get_last_dyn_override_array(self):
        """
        Returns the last dynamic override array for all time slots.
        """
        return self._last_dyn_override_array

    def __set_state_request(self):
        """
        Sets the current state of the optimization scheduler.
        """
        self.current_state["request_state"] = "request send"
        self.current_state["last_request_timestamp"] = datetime.now(
            time_zone
        ).isoformat()

    def __set_state_response(self):
        """
        Sets the current state of the optimization scheduler.
        """
        self.current_state["request_state"] = "response received"
        self.current_state["last_response_timestamp"] = datetime.now(
            time_zone
        ).isoformat()

    def __set_state_next_run(self, next_run_time):
        """
        Sets the current state of the optimization scheduler.
        """
        self.current_state["next_run"] = next_run_time

    def request_immediate_run(self):
        """
        Request that the optimization loop skips its current sleep and runs immediately.

        Safe to call from any thread (e.g. a hot-reload callback).  If the loop is
        currently sleeping it will wake within 1 second; if it is already running
        the event is consumed at the start of the next sleep, causing that sleep to
        be skipped as well.
        """
        logger.info(
            "[OPTIMIZATION] Immediate run requested via request_immediate_run()"
        )
        self._immediate_run_event.set()

    def __start_update_service_optimization_loop(self):
        """
        Starts the background thread to periodically update the state.
        """
        if (
            self._update_thread_optimization_loop is None
            or not self._update_thread_optimization_loop.is_alive()
        ):
            self._stop_event.clear()
            self._update_thread_optimization_loop = threading.Thread(
                target=self.__update_state_optimization_loop, daemon=True
            )
            self._update_thread_optimization_loop.start()
            logger.info("[OPTIMIZATION] Update service Optimization Run started.")

    def __update_state_optimization_loop(self):
        """
        The loop that runs in the background thread to update the state.
        """
        while not self._stop_event.is_set():
            try:
                ran = self.__run_optimization_loop()
                self._optimization_loop_errors.succeeded()

                loop_now = datetime.now(time_zone)
                if ran is False:
                    # Waiting for an input: check again soon rather than at the next
                    # scheduled run, which can be a whole refresh interval away.
                    actual_sleep_interval = input_readiness.INPUT_RETRY_SECONDS
                    next_eval = loop_now + timedelta(seconds=actual_sleep_interval)
                else:
                    # Calculate actual sleep time based on smart scheduling
                    next_eval = eos_interface.calculate_next_run_time(
                        loop_now,
                        getattr(self, "_last_avg_runtime", 120),
                        self.update_interval,
                    )
                    actual_sleep_interval = max(
                        10, (next_eval - loop_now).total_seconds()
                    )
                self.__set_state_next_run(next_eval.astimezone(time_zone).isoformat())
                mqtt_interface.update_publish_topics(
                    {
                        "optimization/last_run": {
                            "value": self.get_current_state()["last_response_timestamp"]
                        },
                        "optimization/next_run": {
                            "value": self.get_current_state()["next_run"]
                        },
                    }
                )
                minutes, seconds = divmod(actual_sleep_interval, 60)
                logger.info(
                    "[Main] Next optimization at %s (based on average runtime of %.0f seconds)."
                    + " Sleeping for %d min %.0f seconds\n",
                    next_eval.strftime("%H:%M:%S"),
                    getattr(self, "_last_avg_runtime", 120),
                    minutes,
                    seconds,
                )

            except (requests.exceptions.RequestException, ValueError, KeyError) as e:
                logger.error("[OPTIMIZATION] Error while updating state: %s", e)
                actual_sleep_interval = self.update_interval  # Fallback on error
            except Exception as e:  # pylint: disable=broad-exception-caught
                # Like the control loop: an error this thread does not catch ends
                # it, and no plan is made again until a restart. EOS 0.4 answering
                # start_solution null did that (#430).
                self._optimization_loop_errors.failed(e)
                actual_sleep_interval = self.update_interval  # Fallback on error

            # Use the calculated sleep interval instead of fixed interval
            self._immediate_run_event.clear()
            while actual_sleep_interval > 0:
                if self._stop_event.is_set():
                    return  # Exit immediately if stop event is set
                if self._immediate_run_event.is_set():
                    logger.info(
                        "[OPTIMIZATION] Immediate run requested — skipping remaining sleep"
                    )
                    break  # Skip the rest of the wait and run now
                # Waiting on the event rather than sleeping is what makes both exits
                # immediate: time.sleep() cannot be woken, so a shutdown or a "run now"
                # arriving mid-second was not noticed until the second had elapsed.
                # ``shutdown()`` sets this event too, so a stop wakes the wait here and
                # the ``_stop_event`` check at the top of the loop returns.
                self._immediate_run_event.wait(min(1, actual_sleep_interval))
                actual_sleep_interval -= 1

        # self.__start_update_service_optimization_loop()

    def __inputs_ready(self):
        """
        Whether every input series is there; reports the wait when one is not.
        """
        missing = self.__missing_inputs()
        if missing:
            self.__wait_for_inputs(missing)
            return False
        if self._input_wait["since"] is not None:
            logger.info(
                "[OPTIMIZATION] Input data complete after %.0f s - optimizing",
                (datetime.now(time_zone) - self._input_wait["since"]).total_seconds(),
            )
            if self.current_state["last_request_timestamp"] is None:
                # The first request goes out now; the dashboard stops saying it waits.
                self.last_request_response["response"] = json.dumps(
                    self.FIRST_RUN_PLACEHOLDER, indent=4
                )
        self._input_wait["since"] = None
        self._input_wait["warned"] = False
        return True

    def __missing_inputs(self):
        """
        The input series the optimization cannot run without, still empty.

        Load and temperature always have a default and are not asked. The PV
        forecast is asked only where a source can produce one; without PV the
        request carries zeros (see get_ems_data). A series that is there but
        shorter than the horizon is reported once and does not hold the run back.
        """
        series = {
            "strompreis_euro_pro_wh": price_interface.get_current_prices(),
            "einspeiseverguetung_euro_pro_wh": (
                feed_in_price_interface.get_current_feedin_prices()
            ),
        }
        if pv_interface.has_forecast_source():
            series = {"pv_prognose_wh": pv_interface.get_current_pv_forecast(), **series}
        self._input_wait["checked"] = tuple(series)
        gaps = input_readiness.find_input_gaps(series, horizon_slots(time_frame_base))

        short = frozenset(gap for gap in gaps if not gap.missing)
        if short and short != self._input_wait["short"]:
            logger.warning(
                "[OPTIMIZATION] Shorter than the %d-slot horizon: %s",
                horizon_slots(time_frame_base),
                ", ".join(f"{gap.label} ({gap.have})" for gap in sorted(
                    short, key=lambda gap: gap.key
                )),
            )
        self._input_wait["short"] = short
        return input_readiness.missing_inputs(gaps)

    def __wait_for_inputs(self, missing):
        """
        Skip this run: report what is missing, to the log, MQTT and the dashboard.

        No request is built and the control data stays as it is, so a waiting
        run changes nothing the control loop acts on. Until the first request has
        gone out, the response placeholder the dashboard overlay shows says what
        the optimization is waiting for.
        """
        now = datetime.now(time_zone)
        if self._input_wait["since"] is None:
            self._input_wait["since"] = now
        waited = (now - self._input_wait["since"]).total_seconds()
        names = input_readiness.describe(missing)
        if waited >= input_readiness.INPUT_WAIT_WARNING_SECONDS:
            if not self._input_wait["warned"]:
                logger.warning(
                    "[OPTIMIZATION] Still no %s after %d min - no optimization until"
                    " it is there; check the source's configuration and the log",
                    names,
                    waited // 60,
                )
                self._input_wait["warned"] = True
        else:
            logger.info(
                "[OPTIMIZATION] Waiting for input data (%s) - next check in %d s",
                names,
                input_readiness.INPUT_RETRY_SECONDS,
            )
        self.current_state["request_state"] = input_readiness.STATE_WAITING
        if self.current_state["last_request_timestamp"] is None:
            self.last_request_response["response"] = json.dumps(
                input_readiness.waiting_response(
                    missing,
                    checked=self._input_wait["checked"],
                    since=self._input_wait["since"],
                    now=now,
                ),
                indent=4,
            )
        mqtt_interface.update_publish_topics(
            {"optimization/state": {"value": input_readiness.STATE_WAITING}}
        )

    def __run_optimization_loop(self):
        """
        Executes the optimization process by creating an optimization request,
        sending it to the EOS interface, processing the response, and scheduling
        the next optimization run.
        The method performs the following steps:
        1. Logs the start of a new optimization run.
        2. Creates an optimization request in JSON format and saves it to a file.
        3. Sends the optimization request to the EOS interface and retrieves the response.
        4. Adds a timestamp to the response and saves it to a file.
        5. Extracts control data from the response and, if no error is detected,
           applies the control settings and updates the control state.
        6. Calculates the time for the next optimization run and logs the sleep duration.
        Returns False, before any of that, while an input series is still empty - the
        caller then checks again after input_readiness.INPUT_RETRY_SECONDS - and True
        once the run is done.
        Raises:
            Any exceptions raised during file operations, JSON serialization,
            or EOS interface communication will propagate to the caller.
        Notes:
            - The method assumes the presence of global variables or objects such as
              `logger`, `base_path`, `eos_interface`, `config_manager`, and `time_zone`.
            - The `config_manager.config` dictionary is expected to contain the
              necessary configuration values for "eos.timeout" and "refresh_time".
        """
        # Before anything with a side effect - offering the managed loads below hands
        # placements back. A source that has not delivered yet leaves its series
        # empty, and no backend can plan with an empty series (#412).
        if not self.__inputs_ready():
            return False
        logger.info("[Main] start new run")

        # Contingent loads reach a solver that can place them as something to schedule,
        # beside the request rather than inside it: that dict is posted verbatim to an
        # EOS server, which validates what it is sent, and no other backend could use
        # them anyway.
        #
        # Asked *before* the request is built, and that order is load-bearing: a load
        # the fallback planner had taken over gives its placement back as it is
        # offered, and the household profile below must be assembled after that, or it
        # carries the energy the solver is about to place a second time.
        managed_records = None
        if getattr(eos_interface, "schedules_managed_loads", False):
            managed_records = load_manager.schedulable()

        # One instant for the whole run: the request is built for it and the backend
        # counts its slots from it. The answer comes back later - often in the next
        # slot, once a night on the next day - and rebase_response moves it there.
        run_now = datetime.now(time_zone)
        json_optimize_input = create_optimize_request(run_now)
        self.__set_state_request()

        with open(
            base_path + "/json/optimize_request.json", "w", encoding="utf-8"
        ) as file:
            json.dump(json_optimize_input, file, indent=4)

        mqtt_interface.update_publish_topics(
            {"optimization/state": {"value": self.get_current_state()["request_state"]}}
        )
        # The charging curve at today's battery temperature; None when it is disabled.
        # Only the built-in optimizer uses it - see get_pv_akku_data for the others.
        charge_curve = battery_interface.charge_curve_for_planning()
        # Asked on every run: the display-only fallback can replace the inverter.
        eos_interface.inverter_supports_force_discharge = bool(
            getattr(inverter_interface, "supports_force_discharge", False)
        )
        if managed_records is not None:
            optimized_response, avg_runtime = eos_interface.optimize(
                json_optimize_input,
                managed_loads=managed_records,
                managed_load_budget_w=load_manager.max_power_w,
                charge_power_limit=charge_curve,
                run_now=run_now,
            )
        else:
            optimized_response, avg_runtime = eos_interface.optimize(
                json_optimize_input, charge_power_limit=charge_curve, run_now=run_now
            )
        # Store the runtime for use in sleep calculation (defensive against None)
        try:
            if avg_runtime is None:
                # keep previous value or default if not present
                self._last_avg_runtime = getattr(self, "_last_avg_runtime", 120)
                logger.warning(
                    "[Main] optimize() returned no avg_runtime; keeping previous value: %s",
                    self._last_avg_runtime,
                )
            else:
                self._last_avg_runtime = avg_runtime
        except (TypeError, AttributeError) as e:
            # fallback to a sensible default and log the specific error
            logger.warning(
                "[Main] Error processing avg_runtime (%s): %s. Falling back to default.",
                type(avg_runtime).__name__ if "avg_runtime" in locals() else "Unknown",
                e,
            )
            self._last_avg_runtime = 120
        # A schedule only arrives when a run ends, so how long runs take is part of
        # the gap between two schedules the load manager has to tolerate.
        load_manager.scheduler_runtime = self._last_avg_runtime

        # Put the response on the grid of now before anything reads it: it was
        # planned for run_now, which is often a slot - or a day - behind. This also
        # stamps `anchor` and `current_slot`, which the UI and MQTT align with.
        response_now = datetime.now(time_zone)
        eos_interface.rebase_response(optimized_response, response_now)
        # Read the control data before anything is serialized: when a run ends just
        # before the slot it was planned from, this writes the kept values back into
        # the response, so the stored JSON, the chart and MQTT show what is applied.
        (
            ac_charge_demand,
            dc_charge_demand,
            discharge_allowed,
            error,
            dyn_override_array,
        ) = eos_interface.examine_response_to_control_data(optimized_response)

        # When the request was built for, not when the answer arrived.
        json_optimize_input["timestamp"] = run_now.isoformat()
        self.last_request_response["request"] = json.dumps(
            json_optimize_input, indent=4
        )
        optimized_response["timestamp"] = response_now.isoformat()
        # The managed loads that are part of `gesamtlast` rather than something the
        # solver placed. Attached here, after the request went out, because it is ours
        # alone: an EOS server validates what it is posted and would reject the key.
        optimized_response["managed_load_forecast"] = last_managed_forecast
        optimized_response["load_profile_forecast"] = last_load_profile
        self.last_request_response["response"] = json.dumps(
            optimized_response, indent=4
        )
        self.last_managed_loads = json.dumps(
            {
                "timestamp": json_optimize_input["timestamp"],
                "budget_w": load_manager.max_power_w,
                "records": managed_records if managed_records is not None else [],
            },
            indent=4,
            default=str,
        )
        self.__set_state_response()

        with open(
            base_path + "/json/optimize_response.json", "w", encoding="utf-8"
        ) as file:
            json.dump(optimized_response, file, indent=4)
        # Settle each load's gate on what the optimizer decided, before anything else
        # acts on the response. A load the optimizer did not answer for keeps the plan
        # the managed-load module worked out on its own - which is why this runs
        # whenever loads were offered at all, not only when something came back: "the
        # run is over" is news even for a run that placed nothing, and a load that was
        # handed out and left unanswered has no placement anywhere until it is told.
        if managed_records is not None:
            load_manager.adopt_schedules(
                optimized_response.get("managed_loads") or {},
                cost=optimized_response.get("managed_loads_cost"),
                anchor=eos_interface.get_plan_anchor(),
            )

        if error is not True:
            setting_control_data(ac_charge_demand, dc_charge_demand, discharge_allowed)
            # Store the override array for API response
            self._last_dyn_override_array = dyn_override_array
            if PUBLISH_FORECAST_SERIES:
                mqtt_interface.update_publish_topics(
                    mqtt_forecast_topics.build_values(
                        optimized_response,
                        json_optimize_input,
                        time_frame_base,
                        dyn_override_array,
                    )
                )
            # get recent evcc states
            base_control.set_current_evcc_charging_state(
                evcc_interface.get_charging_state()
            )
            base_control.set_current_evcc_charging_mode(
                evcc_interface.get_charging_mode()
            )
            # change_control_state() # -> moved to __run_control_loop
        return True

    def __start_update_service_control_loop(self):
        """
        Starts the background thread to periodically update the state.
        """
        if (
            self._update_thread_control_loop is None
            or not self._update_thread_control_loop.is_alive()
        ):
            self._stop_event_control_loop.clear()
            self._update_thread_control_loop = threading.Thread(
                target=self.__update_state_loop_control_loop, daemon=True
            )
            self._update_thread_control_loop.start()
            logger.info("[OPTIMIZATION] Update service Control started.")

    def __update_state_loop_control_loop(self):
        """
        The loop that runs in the background thread to update the state.
        """
        while not self._stop_event_control_loop.is_set():
            try:
                self.__run_control_loop()
                self._control_loop_errors.succeeded()
            except (requests.exceptions.RequestException, ValueError, KeyError) as e:
                logger.error("[OPTIMIZATION] Error while running control loop: %s", e)
            except Exception as e:  # pylint: disable=broad-exception-caught
                # This thread is the only one that writes to the inverter. Anything
                # it does not catch ends it for good while the optimizer goes on
                # planning, and every later charge or discharge decision is then
                # computed, logged and never applied. An inverter driver raising
                # RuntimeError did exactly that, so a failed pass is logged - in
                # full the first time, see LoopErrorLog - and the next one runs a
                # second later.
                self._control_loop_errors.failed(e)
            # Wait in one-second chunks so a stop is acted on at once: Event.wait()
            # returns the moment the event is set, where the time.sleep() this used
            # to call could not be woken and held the thread for the rest of it.
            sleep_interval = 1
            while sleep_interval > 0:
                if self._stop_event_control_loop.wait(min(1, sleep_interval)):
                    return  # Exit immediately if stop event is set
                sleep_interval -= 1
        self.__start_update_service_control_loop()

    def __run_control_loop(self):
        now = datetime.now(time_zone)
        control_data = eos_interface.get_last_control_data()

        # Match on the instants the entries describe, not on their slot numbers.
        # A slot number only means anything against the midnight it was counted
        # from, so the pair stored at 23:40 (slots 23 and 24) matched nothing
        # once the loop started counting from the next midnight - one warning
        # per second until the following optimization run, with correct data
        # sitting in entry 1 the whole time.
        if control_data[0].get("valid_from") is None:
            # Still starting up: no optimization response yet.
            return

        last_control_selected_entry = None
        for index, entry in enumerate(control_data):
            if entry["valid_from"] <= now < entry["valid_until"]:
                last_control_selected_entry = index
                break

        if last_control_selected_entry is None:
            # Outside both slots. The optimizer may simply be between runs -
            # refresh_time is configurable up to an hour, while two slots are
            # only 30 minutes at quarter-hourly resolution - so hold the last
            # entry for as long as a run could plausibly take, and only then
            # stop acting on data that has gone stale.
            latest = max(control_data, key=lambda entry: entry["valid_until"])
            grace = timedelta(
                seconds=max(CONTROL_DATA_GRACE_SECONDS, 2 * time_frame_base)
            )
            if latest["valid_until"] <= now < latest["valid_until"] + grace:
                last_control_selected_entry = control_data.index(latest)
            else:
                logger.warning(
                    "[Main] check current tgt ctrl - no control data covers %s "
                    "(last slot ended %s) - skip",
                    now.isoformat(timespec="seconds"),
                    latest["valid_until"].isoformat(timespec="seconds"),
                )
                return

        ac_charge_demand = eos_interface.get_last_control_data()[
            last_control_selected_entry
        ]["ac_charge_demand"]
        dc_charge_demand = eos_interface.get_last_control_data()[
            last_control_selected_entry
        ]["dc_charge_demand"]
        discharge_allowed = eos_interface.get_last_control_data()[
            last_control_selected_entry
        ]["discharge_allowed"]
        error = eos_interface.get_last_control_data()[last_control_selected_entry][
            "error"
        ]

        if (
            ac_charge_demand is None
            or dc_charge_demand is None
            or discharge_allowed is None
        ):
            logger.warning(
                "[Main] check current tgt ctrl - missing data for fast control - skip"
            )
            return

        if ac_charge_demand < 0 or dc_charge_demand < 0:
            logger.warning(
                "[Main] check current tgt ctrl - invalid data for fast control - skip"
            )
            return

        if not error:
            # logger.debug(
            #     "[Main] Optimization fast control loop - current state: %s (Num: %s) "+
            #     "-> ac_charge_demand: %s, dc_charge_demand: %s, discharge_allowed: %s",
            #     base_control.get_current_overall_state(),
            #     base_control.get_current_overall_state_number(),
            #     ac_charge_demand,
            #     dc_charge_demand,
            #     discharge_allowed,
            # )
            setting_control_data(
                ac_charge_demand,
                dc_charge_demand,
                discharge_allowed,
                eos_interface.get_last_control_data()[last_control_selected_entry].get(
                    "dyn_override_active", False
                ),
                eos_interface.get_last_control_data()[last_control_selected_entry],
            )
            # get recent evcc states
            base_control.set_current_evcc_charging_state(
                evcc_interface.get_charging_state()
            )
            base_control.set_current_evcc_charging_mode(
                evcc_interface.get_charging_mode()
            )
            change_control_state()
        # logger.debug(
        #     "[Main] Optimization control loop - secondly check - current state: %s (Num: %s)",
        #     base_control.get_current_overall_state(),
        #     base_control.get_current_overall_state_number(),
        # )

    def __start_update_service_data_loop(self):
        """
        Starts the background thread to periodically update the state.
        """
        if (
            self._update_thread_data_loop is None
            or not self._update_thread_data_loop.is_alive()
        ):
            self._stop_event_data_loop.clear()
            self._update_thread_data_loop = threading.Thread(
                target=self.__update_state_loop_data_loop, daemon=True
            )
            self._update_thread_data_loop.start()
            logger.info("[OPTIMIZATION] Update service Data started.")

    def __update_state_loop_data_loop(self):
        """
        The loop that runs in the background thread to update the state.
        """
        while not self._stop_event_data_loop.is_set():
            try:
                self.__run_data_loop()
                self._data_loop_errors.succeeded()
            except (requests.exceptions.RequestException, ValueError, KeyError) as e:
                logger.error(
                    "[OPTIMIZATION] Error while running data control loop: %s", e
                )
            except Exception as e:  # pylint: disable=broad-exception-caught
                # Like the control loop: an error this thread does not catch ends it.
                self._data_loop_errors.failed(e)
            # Wait in one-second chunks so a stop is acted on at once: Event.wait()
            # returns the moment the event is set, where the time.sleep() this used
            # to call could not be woken and held the thread for the rest of it.
            sleep_interval = 15
            while sleep_interval > 0:
                if self._stop_event_data_loop.wait(min(1, sleep_interval)):
                    return  # Exit immediately if stop event is set
                sleep_interval -= 1
        self.__start_update_service_data_loop()

    def __run_data_loop(self):
        if (
            inverter_interface is not None
            and inverter_interface.supports_extended_monitoring
        ):
            inverter_interface.fetch_inverter_data()
            mqtt_interface.update_publish_topics(
                {
                    "inverter/special/temperature_inverter": {
                        "value": inverter_interface.get_inverter_current_data()[
                            "DEVICE_TEMPERATURE_AMBIENTEMEAN_F32"
                        ]
                    },
                    "inverter/special/temperature_ac_module": {
                        "value": inverter_interface.get_inverter_current_data()[
                            "MODULE_TEMPERATURE_MEAN_01_F32"
                        ]
                    },
                    "inverter/special/temperature_dc_module": {
                        "value": inverter_interface.get_inverter_current_data()[
                            "MODULE_TEMPERATURE_MEAN_03_F32"
                        ]
                    },
                    "inverter/special/temperature_battery_module": {
                        "value": inverter_interface.get_inverter_current_data()[
                            "MODULE_TEMPERATURE_MEAN_04_F32"
                        ]
                    },
                    "inverter/special/fan_control_01": {
                        "value": inverter_interface.get_inverter_current_data()[
                            "FANCONTROL_PERCENT_01_F32"
                        ]
                    },
                    "inverter/special/fan_control_02": {
                        "value": inverter_interface.get_inverter_current_data()[
                            "FANCONTROL_PERCENT_02_F32"
                        ]
                    },
                }
            )
            # logger.debug(
            #     "[Main] Inverter data fetched - %s",
            #     inverter_interface.get_inverter_current_data(),
            # )

    def shutdown(self):
        """
        Stops the background thread and shuts down the update service.
        """
        if (
            self._update_thread_optimization_loop
            and self._update_thread_optimization_loop.is_alive()
        ):
            self._stop_event.set()
            # The optimization loop waits on the immediate-run event between cycles;
            # setting it too wakes that wait at once instead of after up to a second.
            self._immediate_run_event.set()
            self._update_thread_optimization_loop.join()
            logger.info("[OPTIMIZATION] Update service Optimization Loop stopped.")
        if (
            self._update_thread_control_loop
            and self._update_thread_control_loop.is_alive()
        ):
            self._stop_event_control_loop.set()
            self._update_thread_control_loop.join()
            logger.info("[OPTIMIZATION] Update service Control Loop stopped.")
        if self._update_thread_data_loop and self._update_thread_data_loop.is_alive():
            self._stop_event_data_loop.set()
            self._update_thread_data_loop.join()
            logger.info("[OPTIMIZATION] Update service Data Loop stopped.")


with BOOT.step("scheduler"):
    optimization_scheduler = OptimizationScheduler(
        config_manager.config["refresh_time"] * 60  # convert to seconds
    )
    # The managed-load manager judges "no schedule for a while" against the cadence
    # the schedule actually arrives at, not against its own poll cycle: a fixed guess
    # shorter than the optimizer's cadence had the fallback planner publishing into
    # the household forecast on top of a solver that was merely about to run.
    load_manager.scheduler_interval = optimization_scheduler.update_interval
    # The built-in solver keeps its runs to a share of the same cadence: a plan that
    # takes longer than the interval arrives stale and leaves loads unscheduled.
    eos_interface.set_scheduler_interval(optimization_scheduler.update_interval)


def change_control_state():
    """
    Adjusts the control state of the inverter based on the current overall state.

    This function checks the current overall state of the inverter and performs
    the corresponding action. The possible states and their actions are:
    - MODE_CHARGE_FROM_GRID (state 0): Sets the inverter to charge from the grid
      with the specified AC charge demand.
    - MODE_AVOID_DISCHARGE (state 1): Sets the inverter to avoid discharge.
    - MODE_DISCHARGE_ALLOWED (state 2): Sets the inverter to allow discharge.
    - MODE_DISCHARGE_TO_GRID (state 7): Makes the inverter discharge the battery at
      the planned power, feeding what the house does not use into the grid. EVCC's
      battery API has no such mode; there it allows discharge.
    - Uninitialized state (state < 0): Logs a warning indicating that the inverter
      mode is not initialized yet.

    Returns:
        bool: True if the state was changed recently and an action was performed,
              False otherwise.
    """
    inverter_fronius_en = False
    inverter_evcc_en = False
    inverter_display_only_mode = False
    # Check if we have an active inverter (Fronius) or if EVCC/display-only mode is enabled
    if inverter_interface is not None:
        if isinstance(inverter_interface, EvccInverter):
            inverter_evcc_en = True
        elif isinstance(inverter_interface, NullInverter):
            inverter_display_only_mode = True
        else:
            # Real inverter (Fronius, Victron, etc.)
            inverter_fronius_en = True

    mqtt_interface.update_publish_topics(
        {
            "control/overall_state": {
                "value": base_control.get_current_overall_state_number()
            },
            "optimization/state": {
                "value": optimization_scheduler.get_current_state()["request_state"]
            },
            # "control/override_remain_time": {"value": "01:00"},
            # "control/override_charge_power": {
            #     "value": base_control.get_current_ac_charge_demand()
            # },
            "control/override_active": {
                "value": base_control.get_override_active_and_endtime()[0]
            },
            "control/override_end_time": {
                "value": (
                    datetime.fromtimestamp(
                        base_control.get_override_active_and_endtime()[1], time_zone
                    )
                ).isoformat()
            },
            "control/eos_homeappliance_released": {
                "value": eos_interface.get_home_appliance_released()
            },
            "control/eos_homeappliance_start_hour": {
                # Published as an hour of the clock for HA templates; internally
                # washingstart is a slot index into the midnight-anchored arrays.
                "value": appliance_start_clock_hour()
            },
            "control/eos_homeappliance_start_time": {
                # The same decision as a full timestamp. start_hour is 0-23 and
                # so cannot distinguish 06:00 today from 06:00 tomorrow, which
                # the 48-hour horizon makes a real case; it stays as it is for
                # existing templates and this carries the unambiguous answer.
                "value": appliance_start_timestamp()
            },
            "battery/soc": {"value": battery_interface.get_current_soc()},
            "battery/remaining_energy": {
                "value": battery_interface.get_current_usable_capacity()
            },
            "battery/dyn_max_charge_power": {
                "value": battery_interface.get_max_charge_power()
            },
            "battery/stored_energy_price": {
                "value": battery_interface.get_price_ct_per_kwh()
            },
            "battery/pv_share": {"value": battery_interface.get_pv_share()},
            "battery/soc_min": {"value": battery_interface.get_min_soc()},
            "battery/soc_max": {"value": battery_interface.get_max_soc()},
            **load_profile_topics(),
            "status": {"value": "online"},
        }
    )

    # get the current ac/dc charge demand and for setting to inverter according
    # to the max dynamic charge power of the battery based on SOC
    tgt_ac_charge_power = min(
        base_control.get_needed_ac_charge_power(),
        round(battery_interface.get_max_charge_power()),
        config_manager.config["inverter"]["max_grid_charge_rate"],
    )
    # When pv_battery_charge_control_enabled is False, ignore optimizer dc_charge
    # demand, but still respect battery and inverter hard caps.
    _pv_charge_ctrl_enabled = eos_interface.pv_battery_charge_control_enabled
    tgt_dc_charge_power = calculate_tgt_dc_charge_power(
        current_dc_charge_demand_w=base_control.get_current_dc_charge_demand(),
        battery_max_charge_w=round(battery_interface.get_max_charge_power()),
        inverter_max_pv_charge_rate_w=config_manager.config["inverter"][
            "max_pv_charge_rate"
        ],
        pv_battery_charge_control_enabled=_pv_charge_ctrl_enabled,
    )

    # Update current battery max to actual capability (after SOC/temp derating)
    # This allows get_needed_ac_charge_power() to properly cap calculated demand
    base_control.set_current_bat_charge_max(
        round(battery_interface.get_max_charge_power())
    )

    # Check if the overall state of the inverter was changed recently and consume the event
    # Consume the change flag BEFORE reading the state. The optimization thread can
    # change the state at any moment; read the other way round, a change landing in
    # between was consumed together with the old one and the stale state was written
    # to the inverter, which then stayed there with nothing left to correct it.
    if isinstance(inverter_interface, VictronInverter):
        inverter_interface.retry_pv_priority_restore()
    state_changed = base_control.was_overall_state_changed_recently(consume=True)
    current_overall_state = base_control.get_current_overall_state_number()
    current_overall_state_text = base_control.get_current_overall_state()
    if state_changed:
        logger.debug("[Main] Overall state changed recently")
        if inverter_fronius_en and mode_uses_dc_charge_limit(current_overall_state):
            inverter_interface.api_set_max_pv_charge_rate(tgt_dc_charge_power)

        # MODE_CHARGE_FROM_GRID
        if current_overall_state == 0:
            if inverter_fronius_en:
                inverter_interface.set_mode_force_charge(tgt_ac_charge_power)
            elif inverter_evcc_en:
                evcc_interface.set_external_battery_mode("force_charge")
            logger.info(
                "[Main] Inverter mode set to %s with %s W (_____|||||_____)",
                current_overall_state_text,
                tgt_ac_charge_power,
            )
        # MODE_AVOID_DISCHARGE
        elif current_overall_state == 1:
            if inverter_fronius_en:
                inverter_interface.set_mode_avoid_discharge()
            elif inverter_evcc_en:
                evcc_interface.set_external_battery_mode("avoid_discharge")
            logger.info(
                "[Main] Inverter mode set to %s, PV charge rate: %s W (_____-----_____)",
                current_overall_state_text,
                tgt_dc_charge_power,
            )
        # MODE_DISCHARGE_ALLOWED
        elif current_overall_state == 2:
            if inverter_fronius_en:
                inverter_interface.set_mode_allow_discharge()
            elif inverter_evcc_en:
                evcc_interface.set_external_battery_mode("discharge_allowed")
            logger.info(
                "[Main] Inverter mode set to %s, PV charge rate: %s W (_____+++++_____)",
                current_overall_state_text,
                tgt_dc_charge_power,
            )
        # MODE_AVOID_DISCHARGE_EVCC_FAST
        elif current_overall_state == 3:
            if inverter_fronius_en:
                inverter_interface.set_mode_avoid_discharge()
            elif inverter_evcc_en:
                evcc_interface.set_external_battery_mode("avoid_discharge")
            logger.info(
                "[Main] Inverter mode set to %s, PV charge rate: %s W (_____+---+_____)",
                current_overall_state_text,
                tgt_dc_charge_power,
            )
        # MODE_DISCHARGE_ALLOWED_EVCC_PV
        elif current_overall_state == 4:
            if inverter_fronius_en:
                inverter_interface.set_mode_allow_discharge()
            elif inverter_evcc_en:
                evcc_interface.set_external_battery_mode("discharge_allowed")
            logger.info(
                "[Main] Inverter mode set to %s, PV charge rate: %s W (_____-+++-_____)",
                current_overall_state_text,
                tgt_dc_charge_power,
            )
        # MODE_DISCHARGE_ALLOWED_EVCC_MIN_PV
        elif current_overall_state == 5:
            if inverter_fronius_en:
                inverter_interface.set_mode_allow_discharge()
            elif inverter_evcc_en:
                evcc_interface.set_external_battery_mode("discharge_allowed")
            logger.info(
                "[Main] Inverter mode set to %s, PV charge rate: %s W (_____+-+-+_____)",
                current_overall_state_text,
                tgt_dc_charge_power,
            )
        # MODE_CHARGE_FROM_GRID_EVCC_FAST
        elif current_overall_state == 6:
            if inverter_fronius_en:
                inverter_interface.set_mode_force_charge(tgt_ac_charge_power)
            elif inverter_evcc_en:
                evcc_interface.set_external_battery_mode("force_charge")
            logger.info(
                "[Main] Inverter mode set to %s with %s W (_____|---|_____)",
                current_overall_state_text,
                tgt_ac_charge_power,
            )
        # MODE_DISCHARGE_TO_GRID
        elif current_overall_state == 7:
            battery_max_w = config_manager.config["battery"]["max_charge_power_w"]
            tgt_discharge_power = min(
                base_control.get_current_discharge_to_grid_power(), battery_max_w
            )
            tgt_grid_export_power = min(
                base_control.get_current_grid_export_power(), tgt_discharge_power
            )
            if inverter_fronius_en:
                inverter_interface.set_mode_force_discharge(
                    tgt_discharge_power, tgt_grid_export_power
                )
            elif inverter_evcc_en:
                evcc_interface.set_external_battery_mode("discharge_allowed")
            logger.info(
                "[Main] Inverter mode set to %s with %s W, %s W of it to the grid"
                " (_____vvvvv_____)",
                current_overall_state_text,
                tgt_discharge_power,
                tgt_grid_export_power,
            )
        elif current_overall_state < 0:
            # Only warn if we have an active inverter that needs initialization
            # Display-only mode (NullInverter) doesn't require initialization
            if not inverter_display_only_mode:
                logger.warning("[Main] Inverter mode not initialized yet")

        return True

    # Log the current state if no recent changes were made
    if datetime.now().minute % 5 == 0 and datetime.now().second == 0:
        logger.info(
            "[Main] Overall state not changed recently"
            + " - remaining in current state: %s  (_____OOOOO_____)",
            current_overall_state_text,
        )
    return False


# setting the callbacks for the interfaces
battery_interface.on_bat_max_changed = battery_state_callback
evcc_interface.on_charging_state_change = charging_state_callback
mqtt_interface.on_mqtt_command = mqtt_control_callback
load_profiles.on_change = load_profiles_changed
load_profiles_changed("profiles")  # the MQTT choices carry the profile names

# web server
#
# Note what is NOT happening here: this app is not bound to a socket. The port
# has been served since right after the config database opened, by the boot app
# in boot_server.py. This one only takes over once every route below has been
# registered — Flask refuses to register a route on an app that has already
# answered a request, so letting a page load in before this point would turn
# the next @app.route into an AssertionError.
BOOT.begin("routes")
app = Flask(__name__)

# Ensure JSON responses preserve dict insertion order (SECTION_META order)
app.config["JSON_SORT_KEYS"] = False

# Phase 2: register the Flask REST API now that app exists.
try:
    config_web.start_api(app)
except (ValueError, RuntimeError):
    logger.exception(
        "[Main] Config web API registration failed — config UI unavailable"
    )

# Managed loads REST API. Registered even with nothing configured, so a caller gets a
# 404 with an explanation rather than a bare Flask 404 that says nothing.
try:
    loads_api.init_api(load_manager)
    app.register_blueprint(loads_api.loads_bp)
except (ValueError, RuntimeError):
    logger.exception("[Main] Managed loads API registration failed")

# Register hot-reload: live config changes are applied without restart
from config_web.hot_reload import (
    HotReloadAdapter,
)  # pylint: disable=wrong-import-position

hot_reload_adapter = HotReloadAdapter(
    price_interface=price_interface,
    battery_interface=battery_interface,
    pv_interface=pv_interface,
    optimization_interface=eos_interface,
    feed_in_price_interface=feed_in_price_interface,
    load_manager=load_manager,
    load_profiles=load_profiles,
    config_provider=config_web.get_config,
)
# Wire the run trigger so hot-reload changes that affect optimizer behaviour
# (e.g. local_evopt strategies) immediately kick off a new optimization run.
hot_reload_adapter.on_run_trigger = optimization_scheduler.request_immediate_run
config_web.register_hot_reload_callback(hot_reload_adapter.on_config_changed)

# The page, its JavaScript and its stylesheets are served from web_routes.py,
# because the boot server has to serve exactly the same ones: index.html already
# carries the startup overlay and the error panel a user needs while waiting.
register_static_routes(app, base_path)


@app.route("/json/optimize_request.json", methods=["GET"])
def get_optimize_request():
    """
    Retrieves the last optimization request and returns it as a JSON response.
    """
    return Response(
        optimization_scheduler.get_last_request_response()["request"],
        content_type="application/json",
    )


@app.route("/json/optimize_response.json", methods=["GET"])
def get_optimize_response():
    """
    Retrieves the last optimization response and returns it as a JSON response.
    """
    return Response(
        optimization_scheduler.get_last_request_response()["response"],
        content_type="application/json",
    )


@app.route("/json/managed_loads_request.json", methods=["GET"])
def get_managed_loads_request():
    """
    The managed-load records sent with the last optimization request.

    Diagnostic. A captured request alone cannot be replayed - the record carries the
    gate state, the commitment and the demand, and those are what differ between two
    solves that see an identical request.
    """
    return Response(
        optimization_scheduler.get_last_managed_loads(),
        content_type="application/json",
    )


@app.route("/json/optimize_request.test.json", methods=["GET"])
def get_optimize_request_test():
    """
    Retrieves the last optimization request and returns it as a JSON response.
    """
    with open(
        base_path + "/json/optimize_request.test.json", "r", encoding="utf-8"
    ) as file:
        return Response(
            file.read(),
            content_type="application/json",
        )


@app.route("/json/optimize_response.test.json", methods=["GET"])
def get_optimize_response_test():
    """
    Retrieves the last optimization response and returns it as a JSON response.
    """
    with open(
        base_path + "/json/optimize_response.test.json", "r", encoding="utf-8"
    ) as file:
        return Response(
            file.read(),
            content_type="application/json",
        )


@app.route("/json/current_controls.json", methods=["GET"])
def get_controls():
    """
    Returns the current demands for AC and DC charging as a JSON response.
    Includes startup errors to help users troubleshoot issues.
    """
    current_ac_charge_demand = base_control.get_current_ac_charge_demand()
    current_dc_charge_demand = base_control.get_current_dc_charge_demand()
    # Use effective discharge allowed state (reflects final state after EVCC/manual overrides)
    current_discharge_allowed = base_control.get_effective_discharge_allowed()
    current_battery_soc = battery_interface.get_current_soc()
    base_control.set_current_battery_soc(current_battery_soc)
    current_inverter_mode = base_control.get_current_overall_state()
    current_inverter_mode_num = base_control.get_current_overall_state_number()

    # Get current actual power (logging handled in get_needed_ac_charge_power with change tracking)
    actual_power = base_control.get_needed_ac_charge_power()

    currency = price_interface.get_price_currency()
    currency_symbol = CURRENCY_SYMBOL_MAP.get(currency, currency)
    currency_minor_unit = CURRENCY_MINOR_UNIT_MAP.get(currency, f"{currency}")

    # Degrades to nulls rather than a 500: the header falls back to its own sum, and the
    # rest of the dashboard does not go dark over a forecast summary.
    try:
        pv_forecast_totals = pv_interface.get_forecast_day_totals()
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("[Web] Could not summarize the PV forecast for the header")
        pv_forecast_totals = {"today_wh": None, "tomorrow_wh": None}

    response_data = {
        "current_states": {
            "current_ac_charge_demand": current_ac_charge_demand,
            "current_ac_charge_power": actual_power,  # Power in W, not energy
            "current_dc_charge_demand": current_dc_charge_demand,
            "current_discharge_allowed": current_discharge_allowed,
            "inverter_mode": current_inverter_mode,
            "inverter_mode_num": current_inverter_mode_num,
            "override_active": base_control.get_override_active_and_endtime()[0],
            "override_end_time": base_control.get_override_active_and_endtime()[1],
            "dyn_override_discharge_allowed_enabled": eos_interface.dyn_override_discharge_allowed,
            "pv_battery_charge_control_enabled": eos_interface.pv_battery_charge_control_enabled,
            # Battery feed-in (#249): the planned power now, whether it is switched
            # on, and whether this inverter can deliver it.
            "current_discharge_to_grid_power": (
                base_control.get_current_discharge_to_grid_power()
            ),
            "battery_discharge_to_grid_enabled": bool(
                getattr(eos_interface, "battery_discharge_to_grid", False)
            ),
            "inverter_supports_force_discharge": bool(
                getattr(inverter_interface, "supports_force_discharge", False)
            ),
            "dyn_override_discharge_allowed_active": eos_interface.get_last_control_data()[
                0
            ].get(
                "dyn_override_active", False
            ),
            "dyn_override_discharge_allowed_array": (
                optimization_scheduler.get_last_dyn_override_array()
            ),
        },
        "evcc": {
            "charging_state": base_control.get_current_evcc_charging_state(),
            "charging_mode": base_control.get_current_evcc_charging_mode(),
            "current_sessions": evcc_interface.get_current_detail_data(),
            "mode_style": evcc_interface.get_mode_style(),
        },
        "battery": {
            "soc": current_battery_soc,
            "capacity_wh": config_manager.config["battery"].get("capacity_wh", 0),
            "usable_capacity": battery_interface.get_current_usable_capacity(),
            "max_charge_power_dyn": battery_interface.get_max_charge_power(),
            "max_charge_power_fix": config_manager.config["battery"].get(
                "max_charge_power_w", 0
            ),
            "charging_curve_enabled": config_manager.config["battery"].get(
                "charging_curve_enabled", True
            ),
            "temperature": battery_interface.current_temp,
            "max_grid_charge_rate": config_manager.config["inverter"][
                "max_grid_charge_rate"
            ],
            "stored_energy": battery_interface.get_stored_energy_info(),
        },
        "inverter": {
            "inverter_special_data": (
                inverter_interface.get_inverter_current_data()
                if inverter_interface is not None
                and inverter_interface.supports_extended_monitoring
                else None
            )
        },
        "localization": {
            "currency": currency,
            "currency_symbol": currency_symbol,
            "currency_minor_unit": currency_minor_unit,
        },
        "state": optimization_scheduler.get_current_state(),
        "load_profiles": {**load_profiles.state(), "typical": last_load_typical},
        # Live day totals, so the header agrees with the PV auto-scaling overlay instead
        # of trailing it by up to one optimizer run.
        "pv_forecast": pv_forecast_totals,
        "used_optimization_source": config_manager.config.get("eos", {}).get(
            "source", "eos_server"
        ),
        "used_time_frame_base": time_frame_base,
        # The authoritative "now" on the forecast grid: absolute slot index and
        # the midnight anchor it counts from. The dashboard reads these instead
        # of deriving a slot from getHours(), which runs in the browser's zone
        # and misses DST days.
        "current_slot": int(
            (datetime.now(time_zone) - local_midnight(time_zone)).total_seconds()
        )
        // time_frame_base,
        "anchor": local_midnight(time_zone).isoformat(),
        # A compact summary per managed load. The full plan and the calibration state
        # live behind /api/managed_loads; this is what the dashboard card needs.
        "managed_loads": [
            {
                "id": item.id,
                "type": item.type,
                "reason": item.last_demand.reason if item.last_demand else None,
                "energy_needed_wh": (
                    round(item.last_demand.total_wh, 1) if item.last_demand else 0.0
                ),
                "planned_wh": round(sum(item.last_plan), 1) if item.last_plan else 0.0,
                "released": (
                    item.last_release.get("released") if item.last_release else None
                ),
                "next_release_start": (
                    item.last_release.get("next_release_start")
                    if item.last_release
                    else None
                ),
                "temperature_c": (
                    (item.last_demand.detail or {}).get("temperature_c")
                    if item.last_demand
                    else None
                ),
                "target_temperature_c": (
                    (item.last_demand.detail or {}).get("target_temperature_c")
                    if item.last_demand
                    else None
                ),
            }
            for item in load_manager.instances
            if item.enabled
        ],
        "eos_connect_version": __version__,
        "timestamp": datetime.now(time_zone).isoformat(),
        "api_version": "0.0.6",
    }
    return Response(
        json.dumps(response_data, indent=4), content_type="application/json"
    )


@app.route("/json/price_info.json", methods=["GET"])
def get_price_info():
    """
    Returns price forecast metadata for UI visualization.

    Provides information about whether prices are real data, simple repetition,
    or smart forecasted, to help distinguish in charts and tables.
    """
    forecast_metadata = price_interface.get_forecast_metadata()

    response_data = {
        "forecast_start_index": forecast_metadata.get("forecast_start_index"),
        "forecast_type": forecast_metadata.get("forecast_type"),
        "forecast_source": forecast_metadata.get("forecast_source"),
        # Per-domain variant; feed-in grew its own metadata with its
        # timeseries source. The top-level triple stays for the chart code
        # that reads it today.
        "feed_in": feed_in_price_interface.get_forecast_metadata(),
        "timestamp": datetime.now(time_zone).isoformat(),
        "api_version": "0.0.1",
    }
    response = Response(
        json.dumps(response_data, indent=4), content_type="application/json"
    )
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.route("/json/test/<filename>")
def serve_test_json_files(filename):
    """
    Dynamically serve test JSON files from the json directory.
    This allows adding new test JSON files without modifying the server code.
    Supports all test files like current_controls.test.json, optimize_request.test.json, etc.
    """
    try:
        # Test files are in the json/test/ subdirectory
        json_test_directory = os.path.join(os.path.dirname(__file__), "json", "test")

        # Security check: only allow .json files
        if not filename.endswith(".json"):
            logger.warning("[Web] Blocked attempt to serve non-JSON file: %s", filename)
            return Response(
                '{"error": "Invalid file type"}',
                status=400,
                content_type="application/json",
            )

        # Additional security: only allow files with .test.json ending
        # (all test files must follow this naming convention)
        if not filename.endswith(".test.json"):
            logger.warning(
                "[Web] Blocked attempt to serve non-test JSON file: %s", filename
            )
            return Response(
                '{"error": "Access denied - not a test file"}',
                status=403,
                content_type="application/json",
            )

        # The missing-file case is left to send_from_directory, which answers it
        # with NotFound.  Joining the path here to stat it first was the only
        # place filename reached a path expression without passing through
        # safe_join (CodeQL py/path-injection) — see _serve_asset in
        # web_routes.py, which this mirrors.
        try:
            return send_from_directory(
                json_test_directory, filename, mimetype="application/json"
            )
        except NotFound:
            logger.warning("[Web] Test JSON file not found: %s", filename)
            logger.debug("[Web] Looked in directory: %s", json_test_directory)
            return Response(
                '{"error": "Test file not found"}',
                status=404,
                content_type="application/json",
            )

    except (OSError, IOError, ValueError) as e:
        logger.error("[Web] Error serving test JSON file %s: %s", filename, e)
        return Response(
            '{"error": "Server error"}', status=500, content_type="application/json"
        )


@app.route("/controls/mode_override", methods=["POST"])
def handle_mode_override():
    """
    Handles a POST request to override the inverter mode.

    Expects a JSON payload with all three keys present:
    {
        "mode": <int>,             # -2 clears the override and returns control to the
                                   # optimizer; 0 = charge from grid, 1 = avoid
                                   # discharge, 2 = discharge allowed (4/5: the EVCC
                                   # discharge modes, as the MQTT state select offers;
                                   # 7 = discharge to grid, with discharge_power)
        "duration": "<HH:MM>",     # how long the override holds, 00:01 to 12:00
        "grid_charge_power": <float>, # kW, > 0 for mode 0; capped at the inverter's
                                      # and the battery's limits when applied
        "discharge_power": <float>    # optional; kW, > 0 for mode 7, capped at the
                                      # battery's limit; mode 7 needs an inverter
                                      # that can force a discharge
    }
    The rules live in interfaces/override_request.py.

    Returns:
        {"status": "success", "message": "Mode override applied"} on success,
        {"error": <reason>} with status 400 otherwise.
    """
    try:
        override, error = validate_mode_override(
            request.get_json(silent=True),
            supports_force_discharge=bool(
                getattr(inverter_interface, "supports_force_discharge", False)
            ),
        )
        if error:
            return Response(
                json.dumps({"error": error}),
                status=400,
                content_type="application/json",
            )
        mode = override["mode"]
        duration = override["duration"]
        grid_charge_power = override["grid_charge_power"]

        # Apply the override
        base_control.set_override_discharge_rate(override["discharge_power"])
        base_control.set_override_charge_rate(grid_charge_power)
        base_control.set_override_duration(duration)
        base_control.set_mode_override(mode)
        change_control_state()
        if mode == -2:
            logger.info("[Main] Mode override deactivated")
        else:
            logger.info(
                "[Main] Mode override applied: mode=%s, duration=%d minutes",
                base_control.get_state_mapping(mode),
                duration,
            )

        return Response(
            json.dumps({"status": "success", "message": "Mode override applied"}),
            content_type="application/json",
        )
    except ValueError as e:
        logger.error("[Main] Value error in mode override: %s", e)
        return Response(
            json.dumps({"error": "Invalid input"}),
            status=400,
            content_type="application/json",
        )
    except TypeError as e:
        logger.error("[Main] Type error in mode override: %s", e)
        return Response(
            json.dumps({"error": "Invalid data type"}),
            status=400,
            content_type="application/json",
        )
    except KeyError as e:
        logger.error("[Main] Key error in mode override: %s", e)
        return Response(
            json.dumps({"error": "Missing or invalid key in input data"}),
            status=400,
            content_type="application/json",
        )


def _json_answer(payload, status=200):
    return Response(
        json.dumps(payload), status=status, content_type="application/json"
    )


@app.route("/controls/load_profile", methods=["POST"])
def handle_load_profile():
    """
    Switches a load profile on: {"profile": <name>, "start": "today"|"tomorrow",
    "days": <1-7>}. An empty profile or "Standard" switches those days back.
    """
    payload = request.get_json(silent=True) or {}
    try:
        load_profiles.activate(
            payload.get("profile"),
            payload.get("start", "today"),
            payload.get("days", 1),
        )
    except (TypeError, ValueError) as exc:
        logger.warning("[MAIN] Load profile not switched: %s", exc)
        return _json_answer({"error": "Invalid load profile request"}, 400)
    return _json_answer({"status": "success", **load_profiles.state()})


@app.route("/controls/load_profiles", methods=["POST"])
def handle_load_profiles():
    """
    Saves the load profiles: {"profiles": [{"name": str, "blocks": [12 x W]}]}.
    They are stored as the load.profiles setting, whose hot reload applies them.
    """
    try:
        profiles = normalize_profiles((request.get_json(silent=True) or {})["profiles"])
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("[MAIN] Load profiles not saved: %s", exc)
        return _json_answer({"error": "Invalid load profiles"}, 400)
    if config_web.store is not None:
        config_web.store.set("load.profiles", profiles)
        config_web.rebuild_config()
    else:
        load_profiles.set_profiles(profiles)
        optimization_scheduler.request_immediate_run()
    return _json_answer({"status": "success", **load_profiles.state()})


# The /logs family lives in web_routes.py so the boot server can serve it too:
# while a start is slow or has failed, the log viewer is the main thing the user
# has to work with.
register_log_routes(app, memory_handler, time_zone, STARTUP_ALERTS_SINCE)


@app.route("/api/update/status", methods=["GET"])
def get_update_status():
    """
    Get update checker status.

    Returns information about available updates for Docker image users.
    For Home Assistant Add-on users, this will indicate that update checking
    is handled by Home Assistant.

    Returns:
        JSON response with update status including:
        - enabled: Whether update checking is active
        - is_ha_addon: Whether running as HA Add-on
        - current_version: Current EOS Connect version
        - is_develop_branch: Whether on develop or stable branch
        - update_available: Whether an update is available
        - latest_version: Latest available version (if any)
        - last_check_time: Unix timestamp of last check
        - last_check_success: Whether last check succeeded
        - last_error: Error message from last check (if any)
        - next_check_in_seconds: Seconds until next automatic check
    """
    try:
        status = update_checker.get_update_status()

        response_data = {
            "update_status": status,
            "timestamp": datetime.now(time_zone).isoformat(),
            "api_version": "0.0.1",
        }

        response = Response(
            json.dumps(response_data, indent=2), content_type="application/json"
        )
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    except (ValueError, TypeError, KeyError, AttributeError) as e:
        logger.error("[Web] Error retrieving update status: %s", e)
        return Response(
            json.dumps({"error": "Failed to retrieve update status"}),
            status=500,
            content_type="application/json",
        )


@app.route("/api/pv_autoscaling/status", methods=["GET"])
def get_pv_autoscaling_status():
    """Return PV autoscaler status and metrics."""
    try:
        # Every field has a usable default so a failure in any one section degrades to a
        # partial response instead of taking the whole statistics overlay down with a 500.
        status = {"enabled": False}
        computed_factors = {str(tf): 1.0 for tf in TIMEFRAME_IDS}
        aggregated = {"days": [], "summary_by_timeframe": {}}
        todays_partial = {}

        # The autoscaler owns the aggregation, so the numbers shown here are the ones the
        # scale factors were actually derived from.
        autoscaler = pv_autoscaler
        if (
            autoscaler is None
            and getattr(config_web, "pv_yield_store", None) is not None
        ):
            # Not running (feature disabled): build a throwaway instance so the page can
            # still show what the factors would be.
            try:
                autoscaler = PvAutoscaler(
                    config_manager.config.get("pv_autoscaling", {}),
                    config_web.pv_yield_store,
                    timezone=time_zone,
                    auto_start=False,
                )
            except Exception:
                logger.exception("[Web] Could not build pv autoscaler for status")

        if autoscaler is not None:
            try:
                status = autoscaler.get_status()
            except Exception:
                logger.exception("[Web] Error reading pv autoscaler status")
            try:
                computed = autoscaler.compute_timeframe_scaling_factors()
                computed_factors = {str(k): v for k, v in computed.items()}
            except Exception:
                logger.exception("[Web] Error computing pv autoscaler factors")
            try:
                aggregated = autoscaler.get_aggregated_history()
            except Exception:
                logger.exception("[Web] Error aggregating pv yield history")
            try:
                todays_partial = autoscaler.get_todays_partial_data()
            except Exception:
                logger.exception("[Web] Error reading today's partial pv yield data")

        # Current PV forecast snapshot, so the UI can show before/after scaling.
        current_forecast_array = None
        current_forecast_array_raw = None
        try:
            getter = getattr(pv_interface, "get_current_pv_forecast", None)
            if callable(getter):
                current = getter()
                raw = getter(scale=False)
                if isinstance(current, list):
                    # This is the same array used by get_ems_data() for the EOS request.
                    current_forecast_array = [round(float(x), 3) for x in current]
                if isinstance(raw, list):
                    current_forecast_array_raw = [round(float(x), 3) for x in raw]
        except Exception:
            logger.exception("[Web] Error fetching current PV forecast snapshot")

        # Build response merging runtime status with computed and aggregated data
        response_data = {
            "pv_autoscaling": {
                **status,
                "computed_scale_factors": computed_factors,
                "todays_partial_data": todays_partial,
                "aggregated_history": aggregated,
                # The partitioning is defined once, in the autoscaler. Serving it here
                # keeps the UI from hardcoding a second copy of the block boundaries.
                "timeframe_bounds": timeframe_bounds(),
                "current_forecast_array_scaled": current_forecast_array,
                "current_forecast_array_raw": current_forecast_array_raw,
                "current_forecast_array_unit": "Wh per forecast slot",
                "used_time_frame_base": getattr(pv_interface, "time_frame_base", 3600),
            },
            "timestamp": datetime.now(time_zone).isoformat(),
            "api_version": "0.0.1",
        }

        response = Response(
            json.dumps(response_data, indent=2), content_type="application/json"
        )
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    except Exception as exc:
        logger.exception("[Web] Error retrieving pv_autoscaling status: %s", exc)
        return Response(
            json.dumps({"error": "Failed to retrieve pv_autoscaling status"}),
            status=500,
            content_type="application/json",
        )


# Every route is registered: hand the port over from the boot app to this one.
# The socket, the listening thread and the port are untouched by the swap — the
# gate is what waitress has been serving all along (see boot_server.BootGate).
BOOT.finish("routes")
boot_gate.target = app
BOOT.set_ready()
logger.info(
    "[Main] Startup complete in %.1f s — serving the application on port %s",
    BOOT.snapshot()["elapsed_s"],
    actual_port,
)


def _shutdown_all():
    """
    Stop everything that is running, in the order the components depend on.

    Lifted out of the ``except KeyboardInterrupt`` block it used to live in so
    that every way out of the process — Ctrl-C, SIGTERM, and the restart in the
    next step — goes through the same sequence instead of three near-copies.
    """
    optimization_scheduler.shutdown()
    base_control.shutdown()
    load_manager.shutdown()
    if http_server:
        http_server.stop()
        logger.info("[Main] HTTP server stopped")

    # Shutdown real inverter if it exists (not NullInverter/display-only or EvccInverter)
    if inverter_interface is not None and not isinstance(
        inverter_interface, (NullInverter, EvccInverter)
    ):
        inverter_interface.shutdown()
    pv_interface.shutdown()
    if pv_autoscaler is not None:
        try:
            pv_autoscaler.stop_update_service()
        except Exception:
            logger.exception("[Main] Error stopping pv_autoscaler update service")
    price_interface.shutdown()
    # Was missing from the original sequence: it owns a polling thread like the
    # rest, and only the fact that every worker is a daemon hid the omission.
    # Its stop method is named stop(), not shutdown() like its neighbours.
    feed_in_price_interface.stop()
    mqtt_interface.shutdown()
    evcc_interface.shutdown()
    battery_interface.shutdown()
    update_checker.shutdown()
    config_web.stop()
    logger.info("[Main] Server stopped gracefully")


if __name__ == "__main__":
    # Start deferred inverter initialization in background thread
    # This prevents hang if inverter is unreachable
    inverter_init_thread = threading.Thread(
        target=_deferred_inverter_initialization,
        daemon=True,
        name="InverterInit",
    )
    inverter_init_thread.start()
    logger.info("[Main] Inverter initialization thread started (runs in background)")

    exit_code = 0
    try:
        # The web server has its own thread now; the main thread's job is to stay
        # available for signals and to run the teardown once.
        _wait_for_shutdown()
    except KeyboardInterrupt:
        logger.info("[Main] Shutting down EOS Connect (user requested)")
    else:
        if RESTART.requested:
            # Same teardown as every other way out, but under a deadline and
            # followed by execv instead of exit: the process is replaced in
            # place, so the container never stops. See src/restart.py.
            RESTART.run(_shutdown_all)  # never returns

    try:
        _shutdown_all()
    except Exception:  # pylint: disable=broad-except
        logger.exception("[Main] Error during shutdown")
        exit_code = 1
    logging.shutdown()  # This will call close() on all handlers
    logger.info("[Main] Cleanup complete. Goodbye!")
    sys.exit(exit_code)
