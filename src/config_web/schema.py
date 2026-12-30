"""
Config Schema Registry — Single Source of Truth for all configuration field metadata.

Every configuration field in EOS Connect is defined here with its type, default value,
section, disclosure level, validation rules, and documentation. The web UI, REST API,
migration logic, and GitHub Pages documentation all consume this registry.
"""

from dataclasses import dataclass, field
from typing import Any, Optional

# Keys that stay in config.yaml / options.json (bootstrap) — NOT stored in SQLite.
# Includes both config.yaml names and HA addon options.json names.
BOOTSTRAP_KEYS = frozenset(
    {
        "eos_connect_web_port",
        "web_port",
        "time_zone",
        "log_level",
        "data_path",
    }
)


# Sensor names the schema used to ship as defaults. They were hints, never entities —
# "Load_Power" is not even a syntactically valid Home Assistant entity id — but the
# wizard stored them as if they were answers, so switching the data source to Home
# Assistant later turned them into /api/states/Load_Power: a 404 on every poll, with
# nothing in the UI connecting it to a config field. Every check that asks "has the
# user configured this sensor" has to reject them. Mirrors _EVCC_PLACEHOLDER_URL in
# api.py.
#
# config_web only. ``interfaces`` is a *sibling* top-level package at runtime (see
# tests/config_web/test_runtime_import_layout.py), so it cannot import this — and it
# does not need to: by the time a value reaches an interface it is either empty or a
# real entity name.
LEGACY_SENSOR_PLACEHOLDERS = frozenset(
    {
        "Load_Power",
        "battery_SOC",
        "Wallbox_Power",
        "additional_load_1_sensor",
    }
)

# data_source.type values that actually poll a remote instance. A plain list because
# it is serialized into ``depends_on`` and shipped to the browser.
REMOTE_DATA_SOURCE_TYPES = ["homeassistant", "openhab", "evcc"]

# The sensors load and battery cannot read anything without, once a remote data source
# is connected. Maps the config key to the Settings section that sets it.
DATA_SOURCE_REQUIRED_SENSORS = {
    "load.load_sensor": "Load",
    "battery.soc_sensor": "Battery",
}


# Section display metadata — single source of truth for icons and labels.
# Consumed by the web UI (config.js), the docs (configuration.html),
# and the JSON export script.
# Order reflects recommended user setup flow (for wizard and settings organization).
SECTION_META = {
    "eos": {"icon": "fa-server", "label": "Optimizer"},
    # Data Source before EVCC: picking EVCC here is what configures its address,
    # and the EVCC section then has nothing left to answer and drops out of the
    # nav. Asking for it first meant asking for the same URL twice.
    "data_source": {"icon": "fa-plug", "label": "Data Source"},
    "evcc": {"icon": "fa-car", "label": "EVCC"},
    "inverter": {"icon": "fa-microchip", "label": "Inverter"},
    "battery": {"icon": "fa-battery-full", "label": "Battery"},
    "load": {"icon": "fa-bolt", "label": "Load"},
    "managed_loads": {"icon": "fa-sliders", "label": "Managed Loads"},
    "price": {"icon": "fa-coins", "label": "Price"},
    "pv_forecast_source": {"icon": "fa-sun", "label": "PV Source"},
    "pv_forecast": {"icon": "fa-solar-panel", "label": "PV Installations"},
    "pv_autoscaling": {"icon": "fa-chart-line", "label": "PV Auto-Scaling"},
    "mqtt": {"icon": "fa-tower-broadcast", "label": "MQTT"},
    "system": {"icon": "fa-gears", "label": "System"},
}

# Outside-temperature providers. Mirrors ``interfaces.temperature_forecast
# .TEMPERATURE_PROVIDERS``; the schema cannot import it, so
# ``tests/interfaces/test_pv_interface_temperature.py`` pins the two together.
TEMPERATURE_SOURCES = ["openmeteo", "akkudoktor"]


# Location-based PV forecast sources that require pv_forecast array configuration
LOCATION_BASED_PV_SOURCES = [
    "akkudoktor",
    "openmeteo",
    "openmeteo_local",
    "forecast_solar",
]


# Sections stored as a *list of entries* rather than a flat group of keys. Their
# FieldDefs are the template for ONE entry; the store holds indexed keys
# (``managed_loads.0.type``) and the merger rebuilds the list. Everything that iterates
# sections has to skip these, so they are named once here rather than special-cased at
# each site - which is how ``pv_forecast`` ended up hardcoded in three places.
LIST_SECTIONS = frozenset({"pv_forecast", "managed_loads"})


# Managed-load appliance types. These mirror ``loads.presets.TYPES``; the schema cannot
# import that module (it must stay importable without the runtime package layout), so
# ``tests/loads/test_schema_presets_agree.py`` fails if the two ever drift.
#
# Four of them resolve to one thermal model and differ only in their starting values -
# which is what makes "add a sauna" a table entry rather than a new implementation.
MANAGED_LOAD_TYPES = [
    "pool_heatpump",
    "sauna",
    "hot_water_tank",
    "buffer_tank",
    "space_heating",
    "external_contingent",
    "external_profile",
]

# Types whose demand comes from stored heat, so the thermal fields apply.
MANAGED_LOAD_THERMAL_TYPES = [
    "pool_heatpump",
    "sauna",
    "hot_water_tank",
    "buffer_tank",
    "space_heating",
]

# Types whose physical starting values are derived from a description of the building
# (living area, construction, insulation) rather than entered directly.
MANAGED_LOAD_BUILDING_TYPES = ["space_heating"]
MANAGED_LOAD_CONSTRUCTIONS = ["massive", "light"]
MANAGED_LOAD_EMITTERS = ["floor", "radiators"]
MANAGED_LOAD_BUILDING_FORMS = ["detached", "semi_detached", "terraced", "apartment"]
MANAGED_LOAD_INSULATION = [
    "before_1979",
    "1979_1994",
    "1995_2015",
    "renovated",
    "new_build",
]

# Types the planner and the release gate apply to - everything except a pushed profile,
# whose timing the sender has already decided.
MANAGED_LOAD_CONTINGENT_TYPES = MANAGED_LOAD_THERMAL_TYPES + ["external_contingent"]

# Types fed by a push over REST or MQTT rather than by sensors.
MANAGED_LOAD_EXTERNAL_TYPES = ["external_contingent", "external_profile"]
# Where an external load profile gets its array. "push" waits to be handed one over
# HTTP or MQTT; "timeseries" names an entity EOS Connect fetches itself, the same way
# the price and PV sources do.
MANAGED_LOAD_PROFILE_SOURCES = ["push", "timeseries"]
# Units a fetched load array may be published in. Identical to the PV table, because a
# load series carries the same question: is this watts, or watt-hours in this slot?
MANAGED_LOAD_VALUE_UNITS = ["W", "kW", "Wh", "kWh"]

# Types for which a cover, and a swimming season, mean anything.
MANAGED_LOAD_COVER_TYPES = ["pool_heatpump"]

# One quarter's module 3 windows, e.g. "NT 00:00-06:00, HT 17:00-20:00", or empty.
# Same as interfaces.grid_fees.WINDOWS_PATTERN (pinned by test_grid_fee_settings).
GRID_FEE_WINDOWS_PATTERN = (
    r"^\s*$|^\s*(?:[HhNn][Tt]\s+\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})"
    r"(?:\s*,\s*[HhNn][Tt]\s+\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})*\s*$"
)

GRID_FEE_WINDOWS_MESSAGE = (
    "Windows like 'NT 00:00-06:00, HT 17:00-20:00' (HT or NT, start-end, comma-separated)"
    " - or empty"
)

# Placement strategies offered to the user.
MANAGED_LOAD_STRATEGIES = ["combined", "cheapest_slots", "pv_surplus"]

# Where a load's per-slot efficiency comes from. Mirrors ``loads.efficiency.SOURCES``.
MANAGED_LOAD_EFFICIENCY_SOURCES = ["off", "cop", "ambient", "pushed"]
MANAGED_LOAD_EFFICIENCY_REFERENCES = ["warmest", "coolest"]

# How a heated store is planned. Mirrors ``loads.models.thermal.PLANNING_MODES``.
MANAGED_LOAD_PLANNING_MODES = ["energy", "temperature"]


@dataclass
class FieldDef:
    """Definition of a single configuration field."""

    key: str  # dot-notation path, e.g. "battery.capacity_wh"
    field_type: str  # str, int, float, bool, select, password, sensor, array
    default: Any
    section: str  # top-level group: data_source, load, eos, price, battery, ...
    level: str  # getting_started, standard, expert
    description: str  # short inline help text
    labels: list = field(default_factory=list)  # experimental, deprecated, restart
    help_url: str = ""  # link to GitHub Pages docs anchor
    validation: dict = field(default_factory=dict)  # min, max, pattern, choices
    depends_on: Optional[dict] = None  # conditional visibility rules
    description_map: Optional[dict] = None
    # A note shown under the field while a condition holds, with a link to the
    # section that resolves it. Shaped {"when": <depends_on-shaped>, "text": str,
    # "link": <section>} - "when" is evaluated by the same code that decides
    # whether the field is visible at all, so the two cannot drift apart.
    notice_when: Optional[dict] = None  # dynamic descriptions with parent refs
    hot_reload: bool = False
    display_group: str = ""  # sub-grouping for UI layout
    # Set on a value_unit field to anchor a "Test connection" panel: names the
    # probe domain and lets the frontend derive the field prefix, instead of
    # sniffing key suffixes and hardcoding section->domain maps.
    timeseries_domain: str = ""


class ConfigSchema:
    """
    Registry of all configuration fields.

    Provides lookup by key, section, level, and export to JSON for the web UI.
    """

    def __init__(self):
        self._fields: dict[str, FieldDef] = {}
        self._register_all()

    def _register_all(self):
        """Register every configuration field."""
        for f in _ALL_FIELDS:
            self._fields[f.key] = f

    def get(self, key: str) -> Optional[FieldDef]:
        """Get a field definition by dot-notation key."""
        return self._fields.get(key)

    def get_section(self, section: str) -> list[FieldDef]:
        """Get all fields for a given section."""
        return [f for f in self._fields.values() if f.section == section]

    def get_by_level(self, level: str) -> list[FieldDef]:
        """Get all fields at or below a given disclosure level."""
        level_order = {"getting_started": 0, "standard": 1, "expert": 2}
        max_level = level_order.get(level, 2)
        return [
            f for f in self._fields.values() if level_order.get(f.level, 2) <= max_level
        ]

    def all_fields(self) -> list[FieldDef]:
        """Return all registered fields."""
        return list(self._fields.values())

    def get_resolved_description(self, field_key: str, current_config: dict) -> str:
        """
        Get the description for a field, resolving dynamic descriptions if applicable.

        Args:
            field_key: The field key (e.g., "price.feed_in_negative_price_switch")
            current_config: Current config dict (flattened with dot-notation keys)

        Returns:
            The static description, or resolved dynamic description based on config values.
        """
        field_def = self.get(field_key)
        if not field_def or not field_def.description_map:
            return field_def.description if field_def else ""

        # description_map: {"parent_key": {"parent_value": "desc"}}
        for parent_key, value_map in field_def.description_map.items():
            parent_value = current_config.get(parent_key)
            if parent_value in value_map:
                return value_map[parent_value]

        # Fall back to static description
        return field_def.description

    def sections(self) -> list[str]:
        """Return ordered list of unique section names."""
        seen = []
        for f in self._fields.values():
            if f.section not in seen:
                seen.append(f.section)
        return seen

    def to_json(self) -> list[dict]:
        """Export the full schema as a JSON-serializable list of dicts."""
        result = []
        for f in self._fields.values():
            field_obj = {
                "key": f.key,
                "type": f.field_type,
                "default": f.default,
                "section": f.section,
                "level": f.level,
                "description": f.description,
                "labels": f.labels,
                "help_url": f.help_url,
                "validation": f.validation,
                "depends_on": f.depends_on,
                "hot_reload": f.hot_reload,
                "display_group": f.display_group,
            }
            # Include description_map for fields that have dynamic descriptions
            if f.description_map:
                field_obj["description_map"] = f.description_map
            if f.notice_when:
                field_obj["notice_when"] = f.notice_when
            result.append(field_obj)
        return result

    @staticmethod
    def section_meta() -> dict:
        """Return section display metadata (icons and labels)."""
        return dict(SECTION_META)

    def defaults_dict(self) -> dict:
        """
        Build a nested dict of all defaults in the same shape as config_manager.config.

        Returns a dict like: {"load": {"source": "default", ...}, "battery": {...}, ...}
        Top-level keys (no dot) become top-level dict entries.

        Special handling: the sections in ``LIST_SECTIONS`` are lists built separately
        by the merger, so they are excluded from the flat defaults dict and seeded as
        empty lists instead.
        """
        result = {}
        for f in self._fields.values():
            parts = f.key.split(".", 1)
            if len(parts) == 1:
                result[parts[0]] = f.default
            else:
                section, subkey = parts
                if section in LIST_SECTIONS:
                    continue
                if section not in result:
                    result[section] = {}
                result[section][subkey] = f.default

        for section in LIST_SECTIONS:
            if section not in result:
                result[section] = []

        return result


# ---------------------------------------------------------------------------
# Field definitions — the SINGLE SOURCE OF TRUTH
# ---------------------------------------------------------------------------


def _timeseries_source_fields(
    section,
    key_prefix,
    source_key,
    domain,
    default_sensor,
    help_url,
    display_group,
    unit_choices,
    default_unit,
    unit_description,
):
    """
    The six connection fields every timeseries-capable domain needs.

    price, pv_forecast_source and the feed-in source are all generated from
    here. The managed loads keep their hand-written copy deliberately: their
    fields gate on the load's ``type`` with section-relative keys (they are
    list entries), default to the central HA connection, and carry prose
    written for that context — generating them would mean parameterizing
    every one of those differences away.

    Args:
        section: Schema section the fields belong to.
        key_prefix: Full key prefix including the trailing separator, e.g.
            ``"price.feed_in_"`` — fields become ``<prefix>data_url`` etc.
        source_key: The source-select key gating visibility.
        domain: Probe domain name, stamped on the value_unit field so the UI
            anchors a "Test connection" panel to this group.
        default_sensor: Suggested HA entity for central mode.
        help_url: Docs anchor for the whole group (hand-written prose).
        display_group: UI sub-grouping.
        unit_choices: Accepted value_unit spellings.
        default_unit: The unit the common sources deliver.
        unit_description: Prose for the unit field.
    """
    gate = {source_key: ["timeseries"]}
    return [
        FieldDef(
            key=f"{key_prefix}use_ha_central_data_source",
            field_type="bool",
            default=False,
            section=section,
            level="standard",
            description=(
                "Use the centrally configured Home Assistant instance (from Data "
                "Source) instead of manually specifying URL and token"
            ),
            help_url=help_url,
            depends_on=dict(gate),
            hot_reload=True,
            display_group=display_group,
        ),
        FieldDef(
            key=f"{key_prefix}ha_sensor_name",
            field_type="str",
            default=default_sensor,
            section=section,
            level="getting_started",
            description=(
                f"Home Assistant sensor entity containing the timeseries data "
                f"(e.g., {default_sensor})"
            ),
            help_url=help_url,
            notice_when={
                # The central connection is the data source, and on EVCC that
                # has no /api/states to read a named entity from. EVCC is
                # selectable as a source in its own right just above; this is
                # for a site that deliberately wants a Home Assistant entity.
                "when": {
                    "data_source.type": ["evcc"],
                    "data_source.supplementary_type": ["default", ""],
                },
                "text": (
                    "Reading a Home Assistant entity through the central data "
                    "source needs one that has entities - EVCC does not. Set up "
                    "a supplementary data source, or pick EVCC as this source "
                    "directly instead."
                ),
                "link": "data_source",
            },
            depends_on={
                **gate,
                f"{key_prefix}use_ha_central_data_source": [True],
            },
            hot_reload=True,
            display_group=display_group,
        ),
        FieldDef(
            key=f"{key_prefix}data_path",
            field_type="str",
            default="attributes.data",
            section=section,
            level="standard",
            description=(
                "JSON path to the timeseries array in the response. For HA "
                "sensors: 'attributes.data'. For custom HTTP servers: 'data', "
                "'values', etc."
            ),
            help_url=help_url,
            depends_on=dict(gate),
            hot_reload=True,
            display_group=display_group,
        ),
        FieldDef(
            key=f"{key_prefix}data_url",
            field_type="str",
            default=f"http://homeassistant.local:8123/api/states/{default_sensor}",
            section=section,
            level="getting_started",
            description=(
                "Data source URL. For Home Assistant: "
                "http://[HA_HOST]:[PORT]/api/states/[sensor_entity]. "
                "For HTTP servers: an endpoint returning a JSON array in EVCC's "
                "{start, end, value} format; 'end' is optional. The unit of "
                f"'value' is set by {key_prefix}value_unit."
            ),
            help_url=help_url,
            depends_on={
                **gate,
                f"{key_prefix}use_ha_central_data_source": [False],
            },
            validation={"pattern": r"^https?://.+"},
            hot_reload=True,
            display_group=display_group,
        ),
        FieldDef(
            key=f"{key_prefix}data_token",
            field_type="password",
            default="",
            section=section,
            level="standard",
            description=(
                "Optional bearer token for API authentication "
                "(used as Authorization: Bearer [token]). "
                "Leave empty for unauthenticated endpoints."
            ),
            help_url=help_url,
            depends_on={
                **gate,
                f"{key_prefix}use_ha_central_data_source": [False],
            },
            hot_reload=True,
            display_group=display_group,
        ),
        FieldDef(
            key=f"{key_prefix}value_unit",
            field_type="select",
            default=default_unit,
            section=section,
            level="getting_started",
            description=unit_description,
            help_url=help_url,
            validation={"choices": list(unit_choices)},
            depends_on=dict(gate),
            hot_reload=True,
            display_group=display_group,
            timeseries_domain=domain,
        ),
    ]


_ALL_FIELDS: list[FieldDef] = [
    # ===== DATA SOURCE (unified HA/OpenHAB connection) =====
    FieldDef(
        key="data_source.type",
        field_type="select",
        default="default",
        section="data_source",
        level="getting_started",
        description="Primary data source for load and battery data",
        labels=["restart_required"],
        help_url="config-data.html#data-source",
        validation={"choices": ["homeassistant", "openhab", "evcc", "default"]},
        display_group="Connection",
    ),
    FieldDef(
        key="data_source.url",
        field_type="str",
        default="http://homeassistant:8123",
        section="data_source",
        level="getting_started",
        description="URL of your Home Assistant, OpenHAB or EVCC instance",
        labels=["restart_required"],
        help_url="config-data.html#data-source",
        validation={"pattern": r"^https?://.+"},
        depends_on={"data_source.type": ["homeassistant", "openhab", "evcc"]},
        display_group="Connection",
        description_map={
            "data_source.type": {
                "evcc": (
                    "URL of your EVCC instance — the only place the address is "
                    "configured when EVCC reads the consumption"
                ),
                "homeassistant": "URL of your Home Assistant instance",
                "openhab": "URL of your OpenHAB instance",
            }
        },
    ),
    FieldDef(
        key="data_source.access_token",
        field_type="password",
        default="",
        section="data_source",
        level="getting_started",
        description="Long-lived access token for Home Assistant",
        labels=["restart_required"],
        help_url="config-data.html#data-source",
        depends_on={"data_source.type": ["homeassistant"]},
        display_group="Connection",
    ),
    FieldDef(
        key="data_source.ssl_ignore",
        field_type="bool",
        default=False,
        section="data_source",
        level="expert",
        description="Disable SSL certificate verification (use with private/self-signed CA)",
        labels=["restart_required"],
        help_url="config-data.html#data-source",
        depends_on={"data_source.type": ["homeassistant", "openhab", "evcc"]},
        display_group="Connection",
    ),
    FieldDef(
        key="data_source.supplementary_type",
        field_type="select",
        default="default",
        section="data_source",
        level="standard",
        description=(
            "A second connection, for what EVCC does not carry: the battery "
            "temperature, an inverter controlled through Home Assistant, the "
            "sensors behind managed loads, and any forecast set to read a Home "
            "Assistant entity. Leave it off unless one of those applies"
        ),
        labels=["restart_required"],
        help_url="config-data.html#data-source-evcc",
        validation={"choices": ["homeassistant", "openhab", "default"]},
        depends_on={"data_source.type": ["evcc"]},
        display_group="Supplementary Data Source",
    ),
    FieldDef(
        key="data_source.supplementary_url",
        field_type="str",
        default="http://homeassistant:8123",
        section="data_source",
        level="standard",
        description="URL of that second instance (Home Assistant or openHAB)",
        labels=["restart_required"],
        help_url="config-data.html#data-source-evcc",
        validation={"pattern": r"^https?://.+"},
        depends_on={
            "data_source.type": ["evcc"],
            "data_source.supplementary_type": ["homeassistant", "openhab"],
        },
        display_group="Supplementary Data Source",
    ),
    FieldDef(
        key="data_source.supplementary_access_token",
        field_type="password",
        default="",
        section="data_source",
        level="standard",
        description="Access token of that instance (Home Assistant only)",
        labels=["restart_required"],
        help_url="config-data.html#data-source-evcc",
        depends_on={
            "data_source.type": ["evcc"],
            "data_source.supplementary_type": ["homeassistant"],
        },
        display_group="Supplementary Data Source",
    ),
    FieldDef(
        key="data_source.supplementary_ssl_ignore",
        field_type="bool",
        default=False,
        section="data_source",
        level="expert",
        description="Disable SSL verification for the supplementary connection",
        labels=["restart_required"],
        help_url="config-data.html#data-source-evcc",
        depends_on={
            "data_source.type": ["evcc"],
            "data_source.supplementary_type": ["homeassistant", "openhab"],
        },
        display_group="Supplementary Data Source",
    ),
    # ===== LOAD =====
    FieldDef(
        key="load.source",
        field_type="select",
        default="default",
        section="load",
        level="expert",
        description="Override data source for load (uses global data source if empty)",
        labels=["deprecated", "restart_required"],
        validation={"choices": ["homeassistant", "openhab", "evcc", "default", ""]},
        display_group="Connection Override",
        help_url="config-data.html#load",
    ),
    FieldDef(
        key="load.url",
        field_type="str",
        default="http://homeassistant:8123",
        section="load",
        level="expert",
        description="Override URL for load interface (uses global data source URL if empty)",
        labels=["deprecated", "restart_required"],
        display_group="Connection Override",
        help_url="config-data.html#load",
    ),
    FieldDef(
        key="load.access_token",
        field_type="password",
        default="abc123",
        section="load",
        level="expert",
        description="Override access token for load interface",
        labels=["deprecated", "restart_required"],
        display_group="Connection Override",
        help_url="config-data.html#load",
    ),
    FieldDef(
        key="load.load_sensor",
        field_type="sensor",
        default="",
        section="load",
        level="getting_started",
        description=(
            "Entity/item reporting household load power in watts — e.g. "
            "sensor.house_power (Home Assistant), Load_Power (openHAB) or "
            "group:home (EVCC fills this in: the household meter it measures)"
        ),
        labels=["restart_required", "evcc_managed"],
        help_url="config-data.html#load",
        depends_on={"data_source.type": REMOTE_DATA_SOURCE_TYPES},
        display_group="Sensors",
    ),
    FieldDef(
        key="load.car_charge_load_sensor",
        field_type="sensor",
        default="",
        section="load",
        level="standard",
        description=(
            "Entity/item for wallbox power data in watts — e.g. "
            "sensor.wallbox_power (leave empty if not used). Not offered with an "
            "EVCC data source: its household meter already excludes every "
            "charging point, so there is nothing left to subtract"
        ),
        labels=["restart_required"],
        help_url="config-data.html#load",
        # Home Assistant and openHAB only. EVCC's ``group:home`` is a residual
        # that already has the loadpoints taken out, so subtracting them a second
        # time would remove charging energy the base load never carried.
        depends_on={"data_source.type": ["homeassistant", "openhab"]},
        display_group="Sensors",
    ),
    FieldDef(
        key="load.additional_load_1_sensor",
        field_type="sensor",
        default="",
        section="load",
        level="standard",
        description=(
            "Entity/item for additional load power in watts — e.g. "
            "sensor.heatpump_power (Home Assistant) or group:consumer:HeatPump "
            "(EVCC, naming one of its metered appliances by its EVCC title). "
            "Leave empty if not used"
        ),
        labels=["restart_required"],
        help_url="config-data.html#load",
        depends_on={"data_source.type": REMOTE_DATA_SOURCE_TYPES},
        display_group="Additional Load",
        notice_when={
            "when": {
                "data_source.type": ["evcc"],
                "data_source.supplementary_type": ["default", ""],
            },
            "text": (
                "EVCC only meters what it meters. To name a Home Assistant or "
                "openHAB entity here instead of an EVCC series "
                "(group:consumer:<title>), set up a supplementary data source."
            ),
            "link": "data_source",
        },
    ),
    FieldDef(
        key="load.additional_load_1_runtime",
        field_type="int",
        default=0,
        section="load",
        level="standard",
        description="Runtime for additional load 1 in hours (0 = not used)",
        labels=["restart_required"],
        help_url="config-data.html#load",
        validation={"min": 0},
        depends_on={"load.additional_load_1_sensor": "!empty"},
        display_group="Additional Load",
    ),
    FieldDef(
        key="load.additional_load_1_consumption",
        field_type="int",
        default=0,
        section="load",
        level="standard",
        description="Consumption for additional load 1 in Wh for one hour (0 = not used)",
        labels=["restart_required"],
        help_url="config-data.html#load",
        validation={"min": 0},
        depends_on={"load.additional_load_1_sensor": "!empty"},
        display_group="Additional Load",
    ),
    FieldDef(
        key="load.managed_loads_max_power_w",
        field_type="int",
        default=0,
        section="load",
        level="standard",
        description=(
            "Total power all managed loads together may be planned for, in watts "
            "(0 = no limit). Stops a pool pump and a sauna both being scheduled into "
            "the same cheap hour and forecasting a peak the house cannot draw"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"min": 0, "max": 100000},
        display_group="Managed Loads",
    ),
    FieldDef(
        key="load.profiles",
        field_type="json",
        default=[
            {"name": "Home office", "blocks": [0] * 4 + [300] * 5 + [0] * 3},
            {"name": "Guests evening", "blocks": [0] * 9 + [500] * 3},
            {"name": "Visitors all day", "blocks": [0] * 4 + [200] * 8},
        ],
        section="load",
        level="expert",
        description=(
            "Named load profiles: up to 8, each 12 blocks of 2 h with an extra "
            "average power in W, from 00-02 to 22-24. A profile is switched on for "
            "a day in the dashboard or over MQTT and raises that day's household "
            "load forecast; managed loads are not raised. Easiest to edit in the "
            "dashboard's Load Profile overlay"
        ),
        hot_reload=True,
        help_url="config-data.html#load",
        display_group="Load Profiles",
    ),
    FieldDef(
        key="load.managed_loads_cycle_seconds",
        field_type="int",
        default=300,
        section="load",
        level="expert",
        description=(
            "How often managed loads are re-planned and their sensors read, in seconds"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"min": 30, "max": 3600},
        display_group="Managed Loads",
    ),
    # ===== EOS =====
    FieldDef(
        key="eos.source",
        field_type="select",
        default="local_evopt",
        section="eos",
        level="getting_started",
        description="Optimization backend — Local (built-in), EOS Server, or EVopt (external)",
        labels=["restart_required"],
        help_url="config-optimizer.html#optimizer-choice",
        validation={"choices": ["local_evopt", "eos_server", "evopt"]},
        display_group="Backend",
    ),
    FieldDef(
        key="eos.server",
        field_type="str",
        default="192.168.100.100",
        section="eos",
        level="getting_started",
        description="EOS or EVopt server address",
        labels=["restart_required"],
        help_url="config-optimizer.html#optimizer-choice",
        depends_on={"eos.source": ["eos_server", "evopt"]},
        display_group="External Server",
    ),
    FieldDef(
        key="eos.port",
        field_type="int",
        default=8503,
        section="eos",
        level="getting_started",
        description="Port for EOS server (8503) or EVopt server (7050)",
        labels=["restart_required"],
        help_url="config-optimizer.html#optimizer-choice",
        validation={"min": 1, "max": 65535},
        depends_on={"eos.source": ["eos_server", "evopt"]},
        display_group="External Server",
    ),
    FieldDef(
        key="eos.time_frame",
        field_type="select",
        default=3600,
        section="eos",
        level="standard",
        description="Time frame for optimization requests in seconds",
        labels=["restart_required"],
        help_url="config-optimizer.html#time-slot-config",
        validation={"choices": [900, 3600]},
        display_group="Optimization",
        notice_when={
            # Whether the Akkudoktor EOS server can plan quarter-hourly depends
            # on its build: the deprecated /optimize endpoint runs GENETIC0,
            # whose interval_sec is a computed constant of 3600, and only recent
            # builds add /v1/optimize, which accepts 900 (issue #353). EOS
            # Connect asks the server at startup rather than making the user
            # find this out, so the notice describes the condition, not a ban.
            "when": {"eos.source": ["eos_server"]},
            "text": (
                "Quarter-hourly planning needs a recent Akkudoktor EOS build - "
                "older ones run an optimizer fixed to hourly slots. EOS Connect "
                "asks your server when it starts and falls back to hourly if it "
                "cannot, saying so in the log. EVopt and the built-in Local "
                "EVopt always support it."
            ),
            "link": "eos",
        },
    ),
    FieldDef(
        key="eos.timeout",
        field_type="int",
        default=180,
        section="eos",
        level="standard",
        description=(
            "Timeout for optimization requests in seconds. The built-in optimizer "
            "spends at most 80 % of it solving, and never more than a quarter of "
            "the optimization interval"
        ),
        labels=[],
        help_url="config-optimizer.html#eos",
        validation={"min": 10, "max": 600},
        display_group="Optimization",
        hot_reload=True,
    ),
    FieldDef(
        key="eos.temperature_forecast_enabled",
        field_type="bool",
        default=True,
        section="eos",
        level="standard",
        description="Fetch the outside temperature forecast (Akkudoktor) and send it to"
        + " EOS - improves model accuracy; when off a static 15 °C curve is sent",
        labels=[],
        help_url="config-solar.html#temperature-forecast",
        depends_on={"eos.source": "eos_server"},
        display_group="Optimization",
        hot_reload=True,
    ),
    # --- What the EVopt plans may do with the grid (#249) ---
    FieldDef(
        key="eos.battery_charge_from_grid",
        field_type="bool",
        default=True,
        section="eos",
        level="standard",
        description=(
            "Let the plan charge the battery from the grid when power is cheap."
            " Off keeps the battery on PV only, for example to keep battery"
            " feed-in eligible for the feed-in tariff"
        ),
        labels=[],
        help_url="config-optimizer.html#grid-permissions",
        depends_on={"eos.source": ["evopt", "local_evopt"]},
        display_group="Optimization",
        hot_reload=True,
    ),
    FieldDef(
        key="eos.battery_discharge_to_grid",
        field_type="bool",
        default=False,
        section="eos",
        level="standard",
        description=(
            "Let the plan discharge the battery into the grid when feeding in pays."
            " Needs an inverter that can force a discharge - and with the EOS"
            " server a build that plans battery feed-in"
        ),
        labels=[],
        help_url="config-optimizer.html#grid-permissions",
        depends_on={"eos.source": ["eos_server", "evopt", "local_evopt"]},
        display_group="Optimization",
        hot_reload=True,
        notice_when={
            # The plan only sells battery energy where the inverter can be made to
            # deliver it (OptimizationInterface.apply_grid_permissions).
            "when": {
                "eos.battery_discharge_to_grid": [True],
                "inverter.type": [
                    "fronius_gen24_legacy",
                    "evcc",
                    "default",
                ],
            },
            "text": (
                "This inverter cannot force a discharge, so the setting has no"
                " effect: the plan keeps the battery for the house. With Home"
                " Assistant it needs a discharge_to_grid sequence."
            ),
            "link": "inverter",
        },
    ),
    FieldDef(
        key="eos.dyn_override_discharge_allowed_pv_greater_load",
        field_type="bool",
        default=False,
        section="eos",
        level="standard",
        description="Allow discharge when PV forecast exceeds load (incl. scheduled managed loads), even if optimizer says avoid",
        labels=[],
        help_url="config-optimizer.html#dyn-override",
        display_group="Advanced",
        hot_reload=True,
    ),
    FieldDef(
        key="eos.pv_battery_charge_control_enabled",
        field_type="bool",
        default=False,
        section="eos",
        level="expert",
        description="Enable PV-to-battery charge control from optimizer dc_charge signal"
        + " (Fronius Gen24 only)",
        labels=["experimental"],
        help_url="config-optimizer.html#eos",
        display_group="Advanced",
        hot_reload=True,
    ),
    # --- Local EVopt (built-in optimizer) settings ---
    FieldDef(
        key="eos.local_evopt_charging_strategy",
        field_type="select",
        default="charge_before_export",
        section="eos",
        level="standard",
        description="Charging strategy for the built-in optimizer",
        help_url="config-optimizer.html#local-evopt",
        validation={
            "choices": [
                "charge_before_export",
                "discharge_before_import",
                "maximize_self_consumption",
                "attenuate_grid_peaks",
                "none",
            ]
        },
        depends_on={"eos.source": "local_evopt"},
        display_group="Local Optimizer",
        hot_reload=True,
    ),
    FieldDef(
        key="eos.local_evopt_discharging_strategy",
        field_type="select",
        default="discharge_before_import",
        section="eos",
        level="standard",
        description="Discharging strategy for the built-in optimizer",
        help_url="config-optimizer.html#local-evopt",
        validation={
            "choices": [
                "discharge_before_import",
                "emergency_reserve",
                "none",
            ]
        },
        depends_on={"eos.source": "local_evopt"},
        display_group="Local Optimizer",
        hot_reload=True,
    ),
    FieldDef(
        key="eos.local_evopt_emergency_reserve_pct",
        field_type="int",
        default=0,
        section="eos",
        level="standard",
        description="Minimum battery SOC to maintain at end-of-horizon "
        "(% of capacity, 0 = disabled)",
        help_url="config-optimizer.html#local-evopt",
        validation={"min": 0, "max": 80},
        depends_on={"eos.local_evopt_discharging_strategy": "emergency_reserve"},
        display_group="Local Optimizer",
        hot_reload=True,
    ),
    FieldDef(
        key="eos.local_evopt_terminal_soc_value",
        field_type="select",
        default="cheapest_ahead",
        section="eos",
        level="standard",
        description="How charge left in the battery at the end of the planning "
        "horizon is priced",
        help_url="config-optimizer.html#local-evopt",
        validation={
            "choices": [
                "cheapest_ahead",
                "stored_price",
            ]
        },
        depends_on={"eos.source": "local_evopt"},
        display_group="Local Optimizer",
        hot_reload=True,
    ),
    FieldDef(
        key="eos.local_evopt_plan_stability_scope",
        field_type="select",
        default="managed_loads",
        section="eos",
        level="expert",
        description="Which decisions are kept close to the previous run's plan, so "
        "near-equal options do not flip from one cycle to the next",
        help_url="config-optimizer.html#plan-stability",
        validation={
            "choices": [
                "off",
                "managed_loads",
                "managed_loads_and_battery",
            ]
        },
        depends_on={"eos.source": "local_evopt"},
        display_group="Local Optimizer",
        hot_reload=True,
    ),
    FieldDef(
        key="eos.local_evopt_plan_stability_weight",
        field_type="float",
        default=0.25,
        section="eos",
        level="expert",
        description="Cost of changing the plan, as a fraction of the mean import "
        "price per kWh moved (0 = off)",
        help_url="config-optimizer.html#plan-stability",
        validation={"min": 0, "max": 2},
        depends_on={"eos.source": "local_evopt"},
        display_group="Local Optimizer",
        hot_reload=True,
    ),
    FieldDef(
        key="eos.local_evopt_max_grid_import_w",
        field_type="int",
        default=0,
        section="eos",
        level="expert",
        description="Maximum grid import power in W, for a limited grid connection "
        "(0 = no limit). Grid charging is capped separately by "
        "inverter.max_grid_charge_rate.",
        help_url="config-optimizer.html#eos",
        validation={"min": 0, "max": 100000},
        depends_on={"eos.source": "local_evopt"},
        display_group="Local Optimizer",
        labels=["restart_required"],
    ),
    FieldDef(
        key="eos.local_evopt_max_grid_export_w",
        field_type="int",
        default=0,
        section="eos",
        level="expert",
        description="Maximum grid export power (0 = no limit, uses discharge max). "
        "Use for grid feed-in limits.",
        help_url="config-optimizer.html#eos",
        validation={"min": 0, "max": 100000},
        depends_on={"eos.source": "local_evopt"},
        display_group="Local Optimizer",
        labels=["restart_required"],
    ),
    FieldDef(
        key="eos.local_evopt_num_threads",
        field_type="int",
        default=0,
        section="eos",
        level="expert",
        description="CBC solver thread count for built-in optimizer (0 = auto)",
        help_url="config-optimizer.html#eos",
        validation={"min": 0, "max": 32},
        depends_on={"eos.source": "local_evopt"},
        display_group="Local Optimizer",
        labels=["restart_required"],
    ),
    FieldDef(
        key="eos.local_evopt_time_limit",
        field_type="int",
        default=0,
        section="eos",
        level="expert",
        description=(
            "CBC solver time limit in seconds for built-in optimizer, all solver runs "
            "of one optimization together (0 = 80 % of the timeout). Never more than "
            "a quarter of the optimization interval"
        ),
        help_url="config-optimizer.html#eos",
        validation={"min": 0, "max": 600},
        depends_on={"eos.source": "local_evopt"},
        display_group="Local Optimizer",
        labels=["restart_required"],
    ),
    FieldDef(
        key="eos.external_evopt_terminal_soc_value",
        field_type="select",
        default="cheapest_ahead",
        section="eos",
        level="standard",
        description="How charge left in the battery at the end of the planning "
        "horizon is priced",
        help_url="config-optimizer.html#local-evopt",
        validation={
            "choices": [
                "cheapest_ahead",
                "stored_price",
            ]
        },
        depends_on={"eos.source": "evopt"},
        display_group="External Optimizer",
        hot_reload=True,
    ),
    FieldDef(
        key="eos.external_evopt_max_grid_import_w",
        field_type="int",
        default=10000,
        section="eos",
        level="expert",
        description="Maximum grid import power for external EVopt (0 = no limit). "
        "Use for grid connection limits.",
        help_url="config-optimizer.html#eos",
        validation={"min": 0, "max": 100000},
        depends_on={"eos.source": "evopt"},
        display_group="External Optimizer",
        labels=["restart_required"],
    ),
    FieldDef(
        key="eos.external_evopt_max_grid_export_w",
        field_type="int",
        default=10000,
        section="eos",
        level="expert",
        description="Maximum grid export power for external EVopt (0 = no limit). "
        "Use for grid feed-in limits.",
        help_url="config-optimizer.html#eos",
        validation={"min": 0, "max": 100000},
        depends_on={"eos.source": "evopt"},
        display_group="External Optimizer",
        labels=["restart_required"],
    ),
    # ===== PRICE =====
    FieldDef(
        key="price.source",
        field_type="select",
        default="default",
        section="price",
        level="getting_started",
        description="Data source for electricity prices",
        hot_reload=True,
        help_url="config-price.html#price",
        validation={
            "choices": [
                "tibber",
                "smartenergy_at",
                "stromligning",
                "fixed_24h",
                "timeseries",
                "evcc",
                "default",
            ]
        },
        display_group="Grid Price Provider",
    ),
    FieldDef(
        key="price.token",
        field_type="password",
        default="tibberBearerToken",
        section="price",
        level="getting_started",
        description="API token for price provider (bearer token / supplier ID)",
        labels=["restart_required"],
        help_url="config-price.html#price",
        depends_on={"price.source": ["tibber", "stromligning"]},
        display_group="Grid Price Provider",
    ),
    FieldDef(
        key="price.fixed_price_adder_ct",
        field_type="float",
        default=0.0,
        section="price",
        level="standard",
        description="Fixed cost addition in ct per kWh",
        help_url="config-price.html#price",
        hot_reload=True,
        display_group="Grid Price - Adjustments",
    ),
    FieldDef(
        key="price.relative_price_multiplier",
        field_type="float",
        default=0.0,
        section="price",
        level="standard",
        description="Relative cost multiplier applied to (base + fixed adder). E.g. 0.05 = 5%",
        help_url="config-price.html#price",
        hot_reload=True,
        display_group="Grid Price - Adjustments",
    ),
    # --- Time-variable grid fees, §14a EnWG module 3 (#51) ---
    FieldDef(
        key="price.grid_fee_schedule_enabled",
        field_type="bool",
        default=False,
        section="price",
        level="standard",
        description=(
            "Apply your grid operator's module 3 windows (§14a EnWG) to the price:"
            " in an HT or NT window the standard grid fee is swapped for the window's."
            " Leave off if your price already includes them"
        ),
        labels=[],
        help_url="config-price.html#grid-fees",
        hot_reload=True,
        display_group="Grid Fees (§14a Module 3)",
    ),
    FieldDef(
        key="price.grid_fee_standard_ct",
        field_type="float",
        default=0.0,
        section="price",
        level="standard",
        description="Standard grid fee (ST) in ct/kWh, net as on the price sheet",
        labels=[],
        help_url="config-price.html#grid-fees",
        validation={"min": 0},
        depends_on={"price.grid_fee_schedule_enabled": [True]},
        hot_reload=True,
        display_group="Grid Fees (§14a Module 3)",
    ),
    FieldDef(
        key="price.grid_fee_high_ct",
        field_type="float",
        default=0.0,
        section="price",
        level="standard",
        description="High-load grid fee (HT) in ct/kWh, net as on the price sheet",
        labels=[],
        help_url="config-price.html#grid-fees",
        validation={"min": 0},
        depends_on={"price.grid_fee_schedule_enabled": [True]},
        hot_reload=True,
        display_group="Grid Fees (§14a Module 3)",
    ),
    FieldDef(
        key="price.grid_fee_low_ct",
        field_type="float",
        default=0.0,
        section="price",
        level="standard",
        description="Low-load grid fee (NT) in ct/kWh, net as on the price sheet",
        labels=[],
        help_url="config-price.html#grid-fees",
        validation={"min": 0},
        depends_on={"price.grid_fee_schedule_enabled": [True]},
        hot_reload=True,
        display_group="Grid Fees (§14a Module 3)",
    ),
    FieldDef(
        key="price.grid_fee_vat_pct",
        field_type="float",
        default=19.0,
        section="price",
        level="standard",
        description="VAT in percent, applied to the difference between the fees",
        labels=[],
        help_url="config-price.html#grid-fees",
        validation={"min": 0, "max": 100},
        depends_on={"price.grid_fee_schedule_enabled": [True]},
        hot_reload=True,
        display_group="Grid Fees (§14a Module 3)",
    ),
    # The pattern is grid_fees.WINDOWS_PATTERN - copied, as this module imports
    # nothing cross-package; test_grid_fee_settings pins the two equal.
    FieldDef(
        key="price.grid_fee_windows_q1",
        field_type="str",
        default="",
        section="price",
        level="standard",
        description=(
            "Q1 windows, e.g. 'NT 00:00-06:00, HT 17:00-20:00'. Empty: no module 3"
            " in this quarter"
        ),
        labels=[],
        help_url="config-price.html#grid-fees",
        validation={
            "pattern": GRID_FEE_WINDOWS_PATTERN,
            "pattern_message": GRID_FEE_WINDOWS_MESSAGE,
        },
        depends_on={"price.grid_fee_schedule_enabled": [True]},
        hot_reload=True,
        display_group="Grid Fees (§14a Module 3)",
    ),
    FieldDef(
        key="price.grid_fee_windows_q2",
        field_type="str",
        default="",
        section="price",
        level="standard",
        description=(
            "Q2 windows, e.g. 'NT 00:00-06:00, HT 17:00-20:00'. Empty: no module 3"
            " in this quarter"
        ),
        labels=[],
        help_url="config-price.html#grid-fees",
        validation={
            "pattern": GRID_FEE_WINDOWS_PATTERN,
            "pattern_message": GRID_FEE_WINDOWS_MESSAGE,
        },
        depends_on={"price.grid_fee_schedule_enabled": [True]},
        hot_reload=True,
        display_group="Grid Fees (§14a Module 3)",
    ),
    FieldDef(
        key="price.grid_fee_windows_q3",
        field_type="str",
        default="",
        section="price",
        level="standard",
        description=(
            "Q3 windows, e.g. 'NT 00:00-06:00, HT 17:00-20:00'. Empty: no module 3"
            " in this quarter"
        ),
        labels=[],
        help_url="config-price.html#grid-fees",
        validation={
            "pattern": GRID_FEE_WINDOWS_PATTERN,
            "pattern_message": GRID_FEE_WINDOWS_MESSAGE,
        },
        depends_on={"price.grid_fee_schedule_enabled": [True]},
        hot_reload=True,
        display_group="Grid Fees (§14a Module 3)",
    ),
    FieldDef(
        key="price.grid_fee_windows_q4",
        field_type="str",
        default="",
        section="price",
        level="standard",
        description=(
            "Q4 windows, e.g. 'NT 00:00-06:00, HT 17:00-20:00'. Empty: no module 3"
            " in this quarter"
        ),
        labels=[],
        help_url="config-price.html#grid-fees",
        validation={
            "pattern": GRID_FEE_WINDOWS_PATTERN,
            "pattern_message": GRID_FEE_WINDOWS_MESSAGE,
        },
        depends_on={"price.grid_fee_schedule_enabled": [True]},
        hot_reload=True,
        display_group="Grid Fees (§14a Module 3)",
    ),
    FieldDef(
        key="price.fixed_24h_array",
        field_type="str",
        default="10.1,10.1,10.1,10.1,10.1,23,28.23,28.23,28.23,28.23,28.23,"
        "23.52,23.52,23.52,23.52,28.17,28.17,34.28,34.28,34.28,34.28,34.28,28,23",
        section="price",
        level="standard",
        description="Exactly 24 comma-separated prices in ct/kWh (one per hour, 00:00-23:00). Automatically expanded to 48 or 192 slots based on time frame setting.",
        labels=["restart_required"],
        help_url="config-price.html#price",
        depends_on={"price.source": ["fixed_24h"]},
        display_group="Grid Price Provider",
    ),
    # ===== ENERGY PRICE FORECAST (Grid Price Subsection) =====
    FieldDef(
        key="price.energyforecast_enabled",
        field_type="bool",
        default=False,
        section="price",
        level="standard",
        description="Enable smart price prediction via energyforecast.de",
        labels=["restart_required"],
        help_url="config-price.html#energyforecast",
        display_group="Grid Price - Forecast (Advanced)",
    ),
    FieldDef(
        key="price.energyforecast_token",
        field_type="password",
        default="demo_token",
        section="price",
        level="standard",
        description="API token from energyforecast.de",
        labels=["restart_required"],
        help_url="config-price.html#energyforecast",
        depends_on={"price.energyforecast_enabled": [True]},
        display_group="Grid Price - Forecast (Advanced)",
    ),
    FieldDef(
        key="price.energyforecast_market_zone",
        field_type="select",
        default="DE-LU",
        section="price",
        level="standard",
        description="Market zone for energy price forecast",
        labels=["restart_required"],
        help_url="config-price.html#energyforecast",
        validation={"choices": ["DE-LU", "AT", "FR", "NL", "BE", "PL", "DK1", "DK2"]},
        depends_on={"price.energyforecast_enabled": [True]},
        display_group="Grid Price - Forecast (Advanced)",
    ),
    # ===== UNIFIED HTTP/HA DATA SOURCE (PRICES) =====
    *_timeseries_source_fields(
        section="price",
        key_prefix="price.",
        source_key="price.source",
        domain="price",
        default_sensor="sensor.grid_prices",
        help_url="config-price.html#price-sources",
        display_group="Grid Price Provider",
        unit_choices=["EUR/kWh", "ct/kWh", "EUR/Wh"],
        default_unit="EUR/kWh",
        unit_description=(
            "Unit of the 'value' field in the timeseries. Default matches EVCC's "
            "/api/tariff/grid and the common Home Assistant price integrations "
            "(EUR/kWh). Pick EUR/Wh only for a source that already delivers the "
            "internal unit."
        ),
    ),
    # ===== DYNAMIC FEED-IN PRICING ====="
    FieldDef(
        key="price.feed_in_source",
        field_type="select",
        default="fixed",
        section="price",
        level="standard",
        description="Source for feed-in (export) prices",
        help_url="config-price.html#price",
        validation={
            "choices": [
                "fixed",
                "elpris_dk",
                "epex_spot",
                "evcc",
                "timeseries",
                "stromligning",
            ]
        },
        hot_reload=True,
        display_group="Feed-In Price",
    ),
    FieldDef(
        key="price.feed_in_price",
        field_type="float",
        default=0.0,
        section="price",
        level="getting_started",
        description="Fixed feed-in price for the grid in ct/kWh",
        help_url="config-price.html#price",
        depends_on={"price.feed_in_source": ["fixed"]},
        hot_reload=True,
        display_group="Feed-In Price",
    ),
    FieldDef(
        key="price.feed_in_zone",
        field_type="select",
        default="DK1",
        section="price",
        level="standard",
        description="Stromzone for Elpris (DK1 or DK2)",
        help_url="config-price.html#price",
        validation={"choices": ["DK1", "DK2"]},
        depends_on={"price.feed_in_source": ["elpris_dk"]},
        hot_reload=True,
        display_group="Feed-In Price",
    ),
    FieldDef(
        key="price.feed_in_token",
        field_type="str",
        default="",
        section="price",
        level="standard",
        description=(
            "Stromligning grid supplier ID, optionally followed by a production "
            "agreement's product ID (supplierId or supplierId/productId)"
        ),
        help_url="config-price.html#price",
        depends_on={"price.feed_in_source": ["stromligning"]},
        hot_reload=True,
        display_group="Feed-In Price",
    ),
    FieldDef(
        key="price.feed_in_static_adder",
        field_type="float",
        default=0.0,
        section="price",
        level="standard",
        description="Static adjustment to feed-in price in ct/kWh (e.g., +3.5 for transport costs)",
        help_url="config-price.html#price",
        validation={"min": -10.0, "max": 10.0},
        description_map={
            "price.feed_in_source": {
                "fixed": "Static adjustment to the fixed feed-in price in ct/kWh",
                "elpris_dk": "Static adjustment to the Elpris DK price in ct/kWh (e.g., +3.5 for transport costs)",
                "epex_spot": "Static adjustment to the EPEX Spot price in ct/kWh (e.g., +3.5 for transport costs)",
                "evcc": "Static adjustment to the EVCC feed-in rate in ct/kWh",
                "timeseries": "Static adjustment to the sourced feed-in price in ct/kWh",
                "stromligning": "Static adjustment to the Stromligning sale price in øre/kWh",
            }
        },
        # Every feed-in source applies (price + adder) * multiplier, so the
        # fields have to be visible for every one of them. Listing only two
        # meant the value was applied to evcc and timeseries but could neither
        # be seen nor edited there.
        depends_on={
            "price.feed_in_source": [
                "fixed",
                "elpris_dk",
                "epex_spot",
                "evcc",
                "timeseries",
                "stromligning",
            ]
        },
        hot_reload=True,
        display_group="Feed-In Price",
    ),
    FieldDef(
        key="price.feed_in_multiplier",
        field_type="float",
        default=1.0,
        section="price",
        level="expert",
        description="Relative multiplier for feed-in price (1.0 = no change, 1.05 = +5%)",
        help_url="config-price.html#price",
        validation={"min": 0.5, "max": 1.5},
        description_map={
            "price.feed_in_source": {
                "fixed": "Multiplier on the fixed feed-in price (1.0 = no change)",
                "elpris_dk": "Multiplier on the Elpris DK price (1.0 = no change, 1.05 = +5%)",
                "epex_spot": "Multiplier on the EPEX Spot price (1.0 = no change, 1.05 = +5%)",
                "evcc": "Multiplier on the EVCC feed-in rate (1.0 = no change)",
                "timeseries": "Multiplier on the sourced feed-in price (1.0 = no change)",
                "stromligning": "Multiplier on the Stromligning sale price (1.0 = no change)",
            }
        },
        depends_on={
            "price.feed_in_source": [
                "fixed",
                "elpris_dk",
                "epex_spot",
                "evcc",
                "timeseries",
                "stromligning",
            ]
        },
        hot_reload=True,
        display_group="Feed-In Price",
    ),
    FieldDef(
        key="price.feed_in_negative_price_switch",
        field_type="bool",
        default=False,
        section="price",
        level="standard",
        description="Clamp negative market prices to feed-in price of 0",
        help_url="config-price.html#price",
        description_map={
            "price.feed_in_source": {
                "fixed": "Clamp to 0 when market price (Akkudoktor reference) goes negative",
                "elpris_dk": "Clamp to 0 when market price (Elpris DK) goes negative",
                "epex_spot": "Clamp to 0 when market price (EPEX Spot) goes negative",
                "evcc": "Clamp to 0 when the EVCC feed-in rate goes negative",
                "timeseries": "Clamp to 0 when the sourced feed-in price goes negative",
                "stromligning": "Clamp to 0 when the Stromligning sale price goes negative",
            }
        },
        depends_on={
            "price.feed_in_source": [
                "fixed",
                "elpris_dk",
                "epex_spot",
                "evcc",
                "timeseries",
                "stromligning",
            ]
        },
        hot_reload=True,
        display_group="Feed-In Price",
    ),
    *_timeseries_source_fields(
        section="price",
        key_prefix="price.feed_in_",
        source_key="price.feed_in_source",
        domain="feed_in",
        default_sensor="sensor.feed_in_prices",
        help_url="config-price.html#feed-in-timeseries",
        display_group="Feed-In Price Provider",
        unit_choices=["EUR/kWh", "ct/kWh", "EUR/Wh"],
        default_unit="EUR/kWh",
        unit_description=(
            "Unit of the 'value' field in the feed-in timeseries. Default "
            "matches EVCC and the common Home Assistant price integrations "
            "(EUR/kWh)."
        ),
    ),
    # ===== BATTERY =====
    FieldDef(
        key="battery.source",
        field_type="select",
        default="default",
        section="battery",
        level="expert",
        description="Override data source for battery (uses global data source if empty)",
        labels=["deprecated", "restart_required"],
        validation={"choices": ["homeassistant", "openhab", "evcc", "default", ""]},
        display_group="Connection Override",
        help_url="config-battery.html#battery",
    ),
    FieldDef(
        key="battery.url",
        field_type="str",
        default="http://homeassistant:8123",
        section="battery",
        level="expert",
        description="Override URL for battery interface",
        labels=["deprecated", "restart_required"],
        display_group="Connection Override",
        help_url="config-battery.html#battery",
    ),
    FieldDef(
        key="battery.access_token",
        field_type="password",
        default="abc123",
        section="battery",
        level="expert",
        description="Override access token for battery interface",
        labels=["deprecated", "restart_required"],
        display_group="Connection Override",
        help_url="config-battery.html#battery",
    ),
    FieldDef(
        key="battery.soc_sensor",
        field_type="sensor",
        default="",
        section="battery",
        level="getting_started",
        description=(
            "Entity/item for battery state of charge — e.g. sensor.battery_soc "
            "(Home Assistant); EVCC fills this in from its live battery state"
        ),
        labels=["restart_required", "evcc_managed"],
        help_url="config-battery.html#battery",
        depends_on={"data_source.type": REMOTE_DATA_SOURCE_TYPES},
        display_group="Core",
    ),
    FieldDef(
        key="battery.capacity_wh",
        field_type="int",
        default=11059,
        section="battery",
        level="getting_started",
        description=(
            "Battery capacity in Wh. EVCC fills this in from its battery meter "
            "when EVCC reads the data"
        ),
        labels=["restart_required", "evcc_managed"],
        help_url="config-battery.html#battery",
        validation={"min": 100, "max": 1000000},
        display_group="Core",
    ),
    FieldDef(
        key="battery.charge_efficiency",
        field_type="float",
        default=0.88,
        section="battery",
        level="standard",
        description="Charging efficiency (0.0 to 1.0)",
        labels=["restart_required"],
        help_url="config-battery.html#battery",
        validation={"min": 0.1, "max": 1.0},
        display_group="Core",
    ),
    FieldDef(
        key="battery.discharge_efficiency",
        field_type="float",
        default=0.88,
        section="battery",
        level="standard",
        description="Discharging efficiency (0.0 to 1.0)",
        labels=["restart_required"],
        help_url="config-battery.html#battery",
        validation={"min": 0.1, "max": 1.0},
        display_group="Core",
    ),
    FieldDef(
        key="battery.max_charge_power_w",
        field_type="int",
        default=5000,
        section="battery",
        level="standard",
        description="Maximum charging power in watts",
        labels=["restart_required"],
        help_url="config-battery.html#battery",
        validation={"min": 100, "max": 100000},
        display_group="Core",
    ),
    FieldDef(
        key="battery.min_soc_percentage",
        field_type="int",
        default=5,
        section="battery",
        level="getting_started",
        description=(
            "Minimum battery SOC in percent — your battery's physical operating "
            "range. Filled in from EVCC where the battery reports its own "
            "limits; EVCC's site-level buffer/priority SOC are charging "
            "behaviour, not this, and are never used for it"
        ),
        labels=["evcc_managed"],
        help_url="config-battery.html#battery",
        validation={"min": 0, "max": 100},
        hot_reload=True,
        display_group="SOC Limits",
    ),
    FieldDef(
        key="battery.max_soc_percentage",
        field_type="int",
        default=100,
        section="battery",
        level="getting_started",
        description=(
            "Maximum battery SOC in percent — your battery's physical operating "
            "range. Filled in from EVCC where the battery reports its own "
            "limits; EVCC's site-level buffer/priority SOC are charging "
            "behaviour, not this, and are never used for it"
        ),
        labels=["evcc_managed"],
        help_url="config-battery.html#battery",
        validation={"min": 0, "max": 100},
        hot_reload=True,
        display_group="SOC Limits",
    ),
    FieldDef(
        key="battery.charging_curve_enabled",
        field_type="bool",
        default=True,
        section="battery",
        level="standard",
        description=(
            "Reduce the charge power as the battery fills, by SOC and battery "
            "temperature. Always limits real charging; the built-in optimizer "
            "(local_evopt) also plans with it. Never limits discharging"
        ),
        labels=["restart_required"],
        help_url="config-battery.html#battery",
        display_group="Charging",
    ),
    FieldDef(
        key="battery.sensor_battery_temperature",
        field_type="sensor",
        default="",
        section="battery",
        level="standard",
        description=(
            "Sensor for battery temperature in °C (leave empty if not available). "
            "On an EVCC data source this reads through the supplementary Home "
            "Assistant connection — EVCC has no temperature of its own"
        ),
        labels=["restart_required"],
        help_url="config-battery.html#battery",
        depends_on={"data_source.type": REMOTE_DATA_SOURCE_TYPES},
        display_group="Sensors",
        notice_when={
            "when": {
                "data_source.type": ["evcc"],
                "data_source.supplementary_type": ["default", ""],
            },
            "text": (
                "EVCC does not report a battery temperature at all. To use "
                "one, set up a supplementary data source."
            ),
            "link": "data_source",
        },
    ),
    FieldDef(
        key="battery.price_ct_kwh_accu",
        field_type="float",
        default=0.0,
        section="battery",
        level="standard",
        description="Static battery price in ct/kWh (0 = use dynamic or ignore)",
        labels=["restart_required"],
        help_url="config-battery.html#battery",
        validation={"min": 0.0},
        display_group="Battery Price",
    ),
    FieldDef(
        key="battery.price_euro_per_wh_sensor",
        field_type="sensor",
        default="",
        section="battery",
        level="expert",
        description="Sensor/item providing battery energy cost in €/Wh",
        labels=["restart_required"],
        help_url="config-battery.html#battery",
        display_group="Battery Price",
    ),
    FieldDef(
        key="battery.price_calculation_enabled",
        field_type="bool",
        default=False,
        section="battery",
        level="standard",
        description="Enable dynamic battery price calculation based on history",
        labels=["restart_required"],
        help_url="config-battery.html#battery-price",
        display_group="Battery Price",
    ),
    FieldDef(
        key="battery.price_update_interval",
        field_type="int",
        default=900,
        section="battery",
        level="expert",
        description="Interval for price update in seconds",
        labels=["restart_required"],
        help_url="config-battery.html#battery-price",
        validation={"min": 60, "max": 86400},
        depends_on={"battery.price_calculation_enabled": [True]},
        display_group="Battery Price",
    ),
    FieldDef(
        key="battery.price_history_lookback_hours",
        field_type="int",
        default=96,
        section="battery",
        level="expert",
        description="Hours of history to analyze for price calculation",
        labels=["restart_required"],
        help_url="config-battery.html#battery-price",
        validation={"min": 1, "max": 720},
        depends_on={"battery.price_calculation_enabled": [True]},
        display_group="Battery Price",
    ),
    FieldDef(
        key="battery.battery_power_sensor",
        field_type="sensor",
        default="",
        section="battery",
        level="standard",
        description=(
            "Sensor for battery power in W, positive = charging. EVCC supplies "
            "its battery history directly, charged and discharged separately"
        ),
        labels=["restart_required", "evcc_managed"],
        help_url="config-battery.html#battery-price",
        depends_on={"battery.price_calculation_enabled": [True]},
        display_group="Battery Price Sensors",
    ),
    FieldDef(
        key="battery.pv_power_sensor",
        field_type="sensor",
        default="",
        section="battery",
        level="standard",
        description="Sensor for PV power in W. EVCC supplies its PV meter history",
        labels=["restart_required", "evcc_managed"],
        help_url="config-battery.html#battery-price",
        depends_on={"battery.price_calculation_enabled": [True]},
        display_group="Battery Price Sensors",
    ),
    FieldDef(
        key="battery.grid_power_sensor",
        field_type="sensor",
        default="",
        section="battery",
        level="standard",
        description="Sensor for grid power in W, positive = import. EVCC supplies its grid meter history",
        labels=["restart_required", "evcc_managed"],
        help_url="config-battery.html#battery-price",
        depends_on={"battery.price_calculation_enabled": [True]},
        display_group="Battery Price Sensors",
    ),
    FieldDef(
        key="battery.load_power_sensor",
        field_type="sensor",
        default="",
        section="battery",
        level="standard",
        description=(
            "Sensor for total household load in W, wallbox and managed loads "
            "included — the same balance point PV and grid are measured at. "
            "EVCC supplies its household history"
        ),
        labels=["restart_required", "evcc_managed"],
        help_url="config-battery.html#battery-price",
        depends_on={"battery.price_calculation_enabled": [True]},
        display_group="Battery Price Sensors",
    ),
    FieldDef(
        key="battery.price_sensor",
        field_type="sensor",
        default="",
        section="battery",
        level="standard",
        description=(
            "Sensor for the current grid import price, not a forecast. EVCC "
            "supplies its persisted tariff slots"
        ),
        labels=["restart_required", "evcc_managed"],
        help_url="config-battery.html#battery-price",
        depends_on={"battery.price_calculation_enabled": [True]},
        display_group="Battery Price Sensors",
    ),
    FieldDef(
        key="battery.charging_threshold_w",
        field_type="float",
        default=50.0,
        section="battery",
        level="expert",
        description="Minimum battery power to consider as charging (W)",
        help_url="config-battery.html#battery-price",
        validation={"min": 0.0},
        hot_reload=True,
        depends_on={"battery.price_calculation_enabled": [True]},
        display_group="Battery Price Thresholds",
    ),
    FieldDef(
        key="battery.grid_charge_threshold_w",
        field_type="float",
        default=100.0,
        section="battery",
        level="expert",
        description="Minimum grid surplus to consider as grid charging (W)",
        help_url="config-battery.html#battery-price",
        validation={"min": 0.0},
        hot_reload=True,
        depends_on={"battery.price_calculation_enabled": [True]},
        display_group="Battery Price Thresholds",
    ),
    FieldDef(
        key="battery.battery_price_include_feedin",
        field_type="bool",
        default=False,
        section="battery",
        level="expert",
        description="Include feed-in price as opportunity cost for PV-sourced energy",
        help_url="config-battery.html#battery-price",
        hot_reload=True,
        depends_on={"battery.price_calculation_enabled": [True]},
        display_group="Battery Price",
    ),
    # ===== PV FORECAST SOURCE =====
    FieldDef(
        key="pv_forecast_source.source",
        field_type="select",
        default="default",
        section="pv_forecast_source",
        level="getting_started",
        description=(
            "Solar forecast data provider. 'default' needs no setup at all - it "
            "serves a fixed demo curve for a typical 4 kW array so a new install "
            "runs straight away. Switch to a real provider when you are ready."
        ),
        hot_reload=True,
        help_url="config-solar.html#pv-forecast-sources",
        validation={
            "choices": [
                "akkudoktor",
                "openmeteo",
                "openmeteo_local",
                "forecast_solar",
                "evcc",
                "solcast",
                "victron",
                "timeseries",
                "default",
            ]
        },
        display_group="Provider",
    ),
    FieldDef(
        key="pv_forecast_source.api_key",
        field_type="password",
        default="",
        section="pv_forecast_source",
        level="getting_started",
        description="API key for the forecast provider",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast-sources",
        # Forecast.Solar is the odd one out: it works without a key on the public tier,
        # so the key is offered but never required.  Solcast and Victron cannot fetch
        # anything without one.
        description_map={
            "pv_forecast_source.source": {
                "solcast": "Solcast API key (required)",
                "victron": "Victron VRM API token (required)",
                "forecast_solar": (
                    "Forecast.Solar API key (optional) - the public tier allows 12 "
                    "requests/hour per IP address; a Personal or Professional key "
                    "raises that quota and meters it against the key instead"
                ),
            }
        },
        depends_on={
            "pv_forecast_source.source": ["solcast", "victron", "forecast_solar"]
        },
        display_group="Provider",
    ),
    FieldDef(
        key="pv_forecast_source.resource_id",
        field_type="str",
        default="",
        section="pv_forecast_source",
        # getting_started, so the setup wizard shows it: a Solcast or Victron install
        # cannot be saved without one (_check_dependencies refuses it), and while this
        # was "standard" the wizard never offered the field, so those users reached the
        # end and were told to fill in something they had not been asked for.
        level="getting_started",
        description="Resource ID / Installation ID (Solcast: comma-separated list; "
        "Victron: single VRM ID)",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast-sources",
        depends_on={"pv_forecast_source.source": ["solcast", "victron"]},
        display_group="Provider",
        validation={"max_length": 1000, "required": True},
    ),
    # Use real data correction for EVCC PV forecast (source-level)
    FieldDef(
        key="pv_forecast_source.use_real_data_correction",
        field_type="bool",
        default=True,
        section="pv_forecast_source",
        level="standard",
        description="Apply scaling factor from EVCC forecast API to correct PV forecast values "
        "using real measured data. If disabled, no scaling applied (scale = 1.0).",
        help_url="config-solar.html#pv-forecast-evcc",
        depends_on={"pv_forecast_source.source": ["evcc"]},
        display_group="Provider",
    ),
    # ===== UNIFIED HTTP/HA DATA SOURCE (PV) =====
    *_timeseries_source_fields(
        section="pv_forecast_source",
        key_prefix="pv_forecast_source.",
        source_key="pv_forecast_source.source",
        domain="pv",
        default_sensor="sensor.pv_forecast",
        help_url="config-solar.html#pv-forecast-sources",
        display_group="Provider",
        unit_choices=["W", "kW", "Wh", "kWh"],
        default_unit="W",
        unit_description=(
            "Unit of the 'value' field in the timeseries. Default matches EVCC's "
            "solar forecast and the usual Home Assistant PV sensors, which report "
            "power (W) per slot. Pick Wh/kWh for a source that reports energy per "
            "slot instead."
        ),
    ),
    # ===== PV FORECAST (array of installations) ====="
    # Note: pv_forecast is a list — handled specially by merger/migration.
    # The schema defines the template for ONE pv_forecast entry.
    # This section is only shown for location-based sources
    # (not for solcast, victron, evcc, timeseries).
    FieldDef(
        key="pv_forecast_source.temperature_source",
        field_type="select",
        default="openmeteo",
        section="pv_forecast_source",
        level="standard",
        description=(
            "Where the outside-temperature forecast comes from. Open-Meteo needs no key "
            "and publishes the temperature directly. Akkudoktor derives it from a PV "
            "forecast query and relays its upstream provider's rate limit, which refuses "
            "everyone at once when it triggers. One curve is fetched and shared by the "
            "optimizer and by any outdoor managed load"
        ),
        hot_reload=True,
        help_url="config-solar.html#temperature-forecast",
        validation={"choices": TEMPERATURE_SOURCES},
        display_group="Temperature",
    ),
    FieldDef(
        key="pv_forecast.name",
        field_type="str",
        default="myPvInstallation1",
        section="pv_forecast",
        level="getting_started",
        description="User-defined name for this PV installation (must be unique)",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast",
        depends_on={
            "pv_forecast_source.source": LOCATION_BASED_PV_SOURCES,
        },
        display_group="Installation",
    ),
    FieldDef(
        key="pv_forecast.lat",
        field_type="float",
        default=47.5,
        section="pv_forecast",
        level="getting_started",
        description="Latitude of the PV installation",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast",
        validation={"min": -90, "max": 90},
        depends_on={
            "pv_forecast_source.source": LOCATION_BASED_PV_SOURCES,
        },
        display_group="Installation",
    ),
    FieldDef(
        key="pv_forecast.lon",
        field_type="float",
        default=8.5,
        section="pv_forecast",
        level="getting_started",
        description="Longitude of the PV installation",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast",
        validation={"min": -180, "max": 180},
        depends_on={
            "pv_forecast_source.source": LOCATION_BASED_PV_SOURCES,
        },
        display_group="Installation",
    ),
    FieldDef(
        key="pv_forecast.azimuth",
        field_type="float",
        default=90.0,
        section="pv_forecast",
        level="getting_started",
        description="Panel azimuth angle (-180 to 180, 0=south, 90=west, -90=east)",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast",
        validation={"min": -180, "max": 180},
        depends_on={
            "pv_forecast_source.source": LOCATION_BASED_PV_SOURCES,
        },
        display_group="Installation",
    ),
    FieldDef(
        key="pv_forecast.tilt",
        field_type="float",
        default=30.0,
        section="pv_forecast",
        level="getting_started",
        description="Panel tilt angle (0=flat, 90=vertical)",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast",
        validation={"min": 0, "max": 90},
        depends_on={
            "pv_forecast_source.source": LOCATION_BASED_PV_SOURCES,
        },
        display_group="Installation",
    ),
    FieldDef(
        key="pv_forecast.power",
        field_type="int",
        default=4600,
        section="pv_forecast",
        level="getting_started",
        description="Peak power of PV system in Wp",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast",
        validation={"min": 1},
        depends_on={
            "pv_forecast_source.source": LOCATION_BASED_PV_SOURCES,
        },
        display_group="Installation",
    ),
    FieldDef(
        key="pv_forecast.powerInverter",
        field_type="int",
        default=5000,
        section="pv_forecast",
        level="standard",
        description="Inverter power in W",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast",
        validation={"min": 1},
        depends_on={
            "pv_forecast_source.source": LOCATION_BASED_PV_SOURCES,
        },
        display_group="Installation",
    ),
    FieldDef(
        key="pv_forecast.inverterEfficiency",
        field_type="float",
        default=0.9,
        section="pv_forecast",
        level="standard",
        description="Inverter efficiency (0.0 to 1.0)",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast",
        validation={"min": 0.1, "max": 1.0},
        depends_on={
            "pv_forecast_source.source": LOCATION_BASED_PV_SOURCES,
        },
        display_group="Installation",
    ),
    FieldDef(
        key="pv_forecast.horizon",
        field_type="str",
        default="10,20,10,15",
        section="pv_forecast",
        level="standard",
        description="Comma-separated horizon values for shading calculation",
        hot_reload=True,
        help_url="config-solar.html#pv-forecast",
        depends_on={
            "pv_forecast_source.source": LOCATION_BASED_PV_SOURCES,
        },
        display_group="Installation",
    ),
    # ===== PV AUTOSCALING =====
    FieldDef(
        key="pv_autoscaling.enabled",
        field_type="bool",
        default=False,
        section="pv_autoscaling",
        level="getting_started",
        description="Enable automatic scaling of PV forecasts based on historical measured yields",
        labels=["experimental"],
        help_url="config-solar.html#pv-autoscaling",
        hot_reload=True,
        display_group="Auto-Scaling",
    ),
    FieldDef(
        key="pv_autoscaling.use_ha_central_data_source",
        field_type="bool",
        default=True,
        section="pv_autoscaling",
        level="getting_started",
        description="Use centrally configured Data Source for sensor access instead of manual URL/token",
        help_url="config-solar.html#pv-autoscaling",
        depends_on={"pv_autoscaling.enabled": [True]},
        hot_reload=True,
        display_group="Auto-Scaling",
    ),
    FieldDef(
        key="pv_autoscaling.sensor_entity_id",
        field_type="sensor",
        default="",
        section="pv_autoscaling",
        level="getting_started",
        description=(
            "Entity/item for the cumulative PV generation counter (kWh) - "
            "REQUIRED for autoscaling to work. EVCC fills this in with "
            "pvEnergy, the site total from its live state"
        ),
        labels=["evcc_managed"],
        help_url="config-solar.html#pv-autoscaling",
        depends_on={"pv_autoscaling.enabled": [True]},
        validation={"required": True},
        hot_reload=True,
        display_group="Sensors",
    ),
    FieldDef(
        key="pv_autoscaling.src",
        field_type="select",
        default="homeassistant",
        section="pv_autoscaling",
        level="standard",
        description=(
            "Data source type for reading the PV counter (Home Assistant, "
            "OpenHAB, or EVCC - which publishes the site total as pvEnergy)"
        ),
        help_url="config-solar.html#pv-autoscaling",
        validation={"choices": ["homeassistant", "openhab", "evcc"]},
        depends_on={
            "pv_autoscaling.enabled": [True],
            "pv_autoscaling.use_ha_central_data_source": [False],
        },
        hot_reload=True,
        display_group="Connection",
    ),
    FieldDef(
        key="pv_autoscaling.url",
        field_type="str",
        default="http://homeassistant:8123",
        section="pv_autoscaling",
        level="standard",
        description="Override URL for data source (used when not reusing central Data Source)",
        help_url="config-solar.html#pv-autoscaling",
        depends_on={
            "pv_autoscaling.enabled": [True],
            "pv_autoscaling.use_ha_central_data_source": [False],
        },
        hot_reload=True,
        display_group="Connection",
    ),
    FieldDef(
        key="pv_autoscaling.access_token",
        field_type="password",
        default="",
        section="pv_autoscaling",
        level="standard",
        description="Bearer token for manual data source access (only when not using central data source)",
        help_url="config-solar.html#pv-autoscaling",
        depends_on={
            "pv_autoscaling.enabled": [True],
            "pv_autoscaling.use_ha_central_data_source": [False],
        },
        hot_reload=True,
        display_group="Connection",
    ),
    FieldDef(
        key="pv_autoscaling.ssl_ignore",
        field_type="bool",
        default=False,
        section="pv_autoscaling",
        level="expert",
        description="Skip TLS certificate verification for the manual data source (self-signed certificates)",
        help_url="config-solar.html#pv-autoscaling",
        depends_on={
            "pv_autoscaling.enabled": [True],
            "pv_autoscaling.use_ha_central_data_source": [False],
        },
        hot_reload=True,
        display_group="Connection",
    ),
    FieldDef(
        key="pv_autoscaling.retention_days",
        field_type="int",
        default=7,
        section="pv_autoscaling",
        level="standard",
        description="How many complete past days of measured PV yield to keep for scaling, in addition to today (1-14 days)",
        help_url="config-solar.html#pv-autoscaling",
        validation={"min": 1, "max": 14},
        depends_on={"pv_autoscaling.enabled": [True]},
        hot_reload=True,
        display_group="Storage",
    ),
    FieldDef(
        key="pv_autoscaling.min_scale_factor",
        field_type="float",
        default=0.2,
        section="pv_autoscaling",
        level="expert",
        description="Minimum scaling multiplier to prevent collapse (e.g., 0.2)",
        help_url="config-solar.html#pv-autoscaling",
        depends_on={"pv_autoscaling.enabled": [True]},
        hot_reload=True,
        validation={"min": 0.0, "max": 10.0},
        display_group="Limits",
    ),
    FieldDef(
        key="pv_autoscaling.max_scale_factor",
        field_type="float",
        default=2.5,
        section="pv_autoscaling",
        level="expert",
        description="Maximum scaling multiplier to prevent runaway (e.g., 2.5)",
        help_url="config-solar.html#pv-autoscaling",
        depends_on={"pv_autoscaling.enabled": [True]},
        hot_reload=True,
        validation={"min": 1.0, "max": 20.0},
        display_group="Limits",
    ),
    FieldDef(
        key="pv_autoscaling.min_data_hours_required",
        field_type="int",
        default=24,
        section="pv_autoscaling",
        level="expert",
        description="Minimum recorded hours required before scaling is applied",
        help_url="config-solar.html#pv-autoscaling",
        depends_on={"pv_autoscaling.enabled": [True]},
        validation={"min": 1, "max": 168},
        hot_reload=True,
        display_group="Limits",
    ),
    # ===== INVERTER =====
    FieldDef(
        key="inverter.type",
        field_type="select",
        default="default",
        section="inverter",
        level="getting_started",
        description="Inverter type for battery control (default = display only, no control)",
        labels=["restart_required"],
        help_url="config-battery.html#inverter",
        validation={
            "choices": [
                "fronius_gen24",
                "fronius_gen24_legacy",
                "victron",
                "evcc",
                "homeassistant",
                "default",
            ]
        },
        # No depends_on: only one of these six choices has anything to do with the
        # Home Assistant data source.  Gating the whole select on
        # data_source.type == "homeassistant" hid it from everyone else, which on a
        # fresh install (type "default") meant the wizard's Inverter step rendered
        # nothing at all.  The HA-specific fields below carry the dependency instead.
        display_group="Hardware",
        notice_when={
            # The selected type is part of the condition. Without it the note
            # stood on the page for every inverter - a Fronius owner was told
            # about Home Assistant service calls they will never make.
            "when": {
                "inverter.type": ["homeassistant"],
                "data_source.type": ["evcc"],
                "data_source.supplementary_type": ["default", ""],
            },
            "text": (
                "A Home Assistant inverter is driven through HA's own service "
                "calls, which EVCC cannot make. This needs a supplementary "
                "Home Assistant connection."
            ),
            "link": "data_source",
        },
    ),
    FieldDef(
        key="inverter.address",
        field_type="str",
        default="192.168.1.12",
        section="inverter",
        level="getting_started",
        description="IP address of the inverter",
        labels=["restart_required"],
        help_url="config-battery.html#inverter",
        depends_on={
            "inverter.type": ["fronius_gen24", "fronius_gen24_legacy", "victron"]
        },
        display_group="Hardware",
    ),
    FieldDef(
        key="inverter.victron_write_lock",
        field_type="bool",
        default=False,
        section="inverter",
        level="expert",
        description=(
            "Block all Victron Modbus register writes, including VE.Bus setpoints, "
            "ESS mode and shutdown restoration. Monitoring stays available."
        ),
        labels=["restart_required"],
        help_url="config-battery.html#victron-write-lock",
        depends_on={"inverter.type": ["victron"]},
        display_group="Hardware",
    ),
    FieldDef(
        key="inverter.victron_avoid_discharge_method",
        field_type="select",
        default="external_control",
        section="inverter",
        level="standard",
        description=(
            "How Victron holds the battery in 'avoid discharge': external_control "
            "writes a 0 W AC setpoint (suits AC-coupled PV); min_soc keeps ESS "
            "running and raises its minimum SoC; pv_priority adjusts setpoints "
            "in External Control and restores the previous ESS mode after the hold, using live "
            "household load and DC PV power measured by the GX"
        ),
        labels=["restart_required"],
        help_url="config-battery.html#victron-avoid-discharge",
        validation={"choices": ["external_control", "min_soc", "pv_priority"]},
        depends_on={"inverter.type": ["victron"]},
        display_group="Hardware",
    ),
    FieldDef(
        key="inverter.victron_pv_priority_dry_run",
        field_type="bool",
        default=False,
        section="inverter",
        level="expert",
        description=(
            "Run Victron PV priority continuously for testing with live DC PV "
            "from GX register 850. Log live load, measured PV, "
            "and calculated phase setpoints. Disable all Victron "
            "register writes while this option is enabled."
        ),
        labels=["restart_required", "experimental"],
        help_url="config-battery.html#victron-pv-priority",
        depends_on={
            "inverter.type": ["victron"],
            "inverter.victron_avoid_discharge_method": ["pv_priority"],
        },
        display_group="Hardware",
    ),
    FieldDef(
        key="inverter.victron_house_load_min_w",
        field_type="int",
        default=0,
        section="inverter",
        level="standard",
        description="Minimum plausible live household load in watts for Victron PV priority.",
        labels=["restart_required", "experimental"],
        help_url="config-battery.html#victron-pv-priority",
        validation={"min": 0},
        depends_on={
            "inverter.type": ["victron"],
            "inverter.victron_avoid_discharge_method": ["pv_priority"],
        },
        display_group="Hardware",
    ),
    FieldDef(
        key="inverter.victron_house_load_max_w",
        field_type="int",
        default=30000,
        section="inverter",
        level="standard",
        description=(
            "Maximum plausible live household load in watts for Victron PV priority. "
            "Must be greater than the minimum. Out-of-range samples are discarded."
        ),
        labels=["restart_required", "experimental"],
        help_url="config-battery.html#victron-pv-priority",
        validation={"min": 1},
        depends_on={
            "inverter.type": ["victron"],
            "inverter.victron_avoid_discharge_method": ["pv_priority"],
        },
        display_group="Hardware",
    ),
    FieldDef(
        key="inverter.user",
        field_type="str",
        default="customer",
        section="inverter",
        level="getting_started",
        description="Username for inverter login (Fronius only)",
        labels=["restart_required"],
        help_url="config-battery.html#inverter",
        depends_on={"inverter.type": ["fronius_gen24", "fronius_gen24_legacy"]},
        display_group="Hardware",
    ),
    FieldDef(
        key="inverter.password",
        field_type="password",
        default="abc123",
        section="inverter",
        level="getting_started",
        description="Password for inverter login (Fronius only)",
        labels=["restart_required"],
        help_url="config-battery.html#inverter",
        depends_on={"inverter.type": ["fronius_gen24", "fronius_gen24_legacy"]},
        display_group="Hardware",
    ),
    FieldDef(
        key="inverter.max_grid_charge_rate",
        field_type="int",
        default=5000,
        section="inverter",
        level="standard",
        description=(
            "Maximum inverter grid charge rate in W — caps grid charging in the "
            "plan (local_evopt, EOS server) and at the inverter; PV can charge on "
            "top up to the battery limit. Not exposed by EVCC even when EVCC "
            "controls the battery, so this stays manual"
        ),
        labels=["restart_required"],
        help_url="config-battery.html#inverter",
        validation={"min": 0, "max": 100000},
        display_group="Power Limits",
    ),
    FieldDef(
        key="inverter.max_pv_charge_rate",
        field_type="int",
        default=5000,
        section="inverter",
        level="standard",
        description=(
            "Maximum inverter PV charge rate in W — not exposed by EVCC even "
            "when EVCC controls the battery, so this stays manual"
        ),
        labels=["restart_required"],
        help_url="config-battery.html#inverter",
        validation={"min": 0, "max": 100000},
        display_group="Power Limits",
    ),
    FieldDef(
        key="inverter.charge_from_grid",
        field_type="json",
        default=[],
        section="inverter",
        level="standard",
        description="Array of Home Assistant service calls for force-charge mode",
        labels=["restart_required"],
        help_url="config-battery.html#inverter",
        depends_on={"inverter.type": ["homeassistant"]},
        display_group="Home Assistant Service Calls",
    ),
    FieldDef(
        key="inverter.avoid_discharge",
        field_type="json",
        default=[],
        section="inverter",
        level="standard",
        description="Array of Home Assistant service calls for avoid-discharge mode",
        labels=["restart_required"],
        help_url="config-battery.html#inverter",
        depends_on={"inverter.type": ["homeassistant"]},
        display_group="Home Assistant Service Calls",
    ),
    FieldDef(
        key="inverter.discharge_allowed",
        field_type="json",
        default=[],
        section="inverter",
        level="standard",
        description="Array of Home Assistant service calls for discharge-allowed mode",
        labels=["restart_required"],
        help_url="config-battery.html#inverter",
        depends_on={"inverter.type": ["homeassistant"]},
        display_group="Home Assistant Service Calls",
    ),
    FieldDef(
        key="inverter.discharge_to_grid",
        field_type="json",
        default=[],
        section="inverter",
        level="standard",
        description=(
            "Optional array of Home Assistant service calls that make the inverter"
            " discharge the battery into the grid; {{ power }} is the battery's"
            " planned discharge power in W, {{ export_power }} the part of it for"
            " the grid. Needed for 'discharge battery to grid'"
        ),
        labels=["restart_required"],
        help_url="config-battery.html#inverter",
        depends_on={"inverter.type": ["homeassistant"]},
        display_group="Home Assistant Service Calls",
    ),
    # ===== EVCC =====
    FieldDef(
        key="evcc.url",
        field_type="str",
        default="http://yourEVCCserver:7070",
        section="evcc",
        level="getting_started",
        description=(
            "URL to your EVCC installation (leave default or empty if not used; "
            "configured under Data Source when EVCC reads the consumption)"
        ),
        labels=["restart_required"],
        help_url="config-system.html#evcc",
        # One input, not two: with EVCC as the data source the address is typed
        # on the Data Source page and this field stands down. The merge resolves
        # it from there for every role that reads the evcc section, so there is
        # nothing to keep in sync - and nothing written back here either, which
        # is what once made the address impossible to change.
        depends_on={"data_source.type": "!evcc"},
        display_group="Connection",
    ),
    # ===== MQTT =====
    FieldDef(
        key="mqtt.enabled",
        field_type="bool",
        default=False,
        section="mqtt",
        level="standard",
        description="Enable MQTT integration",
        labels=["restart_required"],
        help_url="config-system.html#mqtt",
        display_group="Connection",
    ),
    FieldDef(
        key="mqtt.broker",
        field_type="str",
        default="homeassistant",
        section="mqtt",
        level="standard",
        description="MQTT broker hostname or IP",
        labels=["restart_required"],
        help_url="config-system.html#mqtt",
        depends_on={"mqtt.enabled": [True, "enabled"]},
        display_group="Connection",
    ),
    FieldDef(
        key="mqtt.port",
        field_type="int",
        default=1883,
        section="mqtt",
        level="standard",
        description="MQTT broker port",
        labels=["restart_required"],
        help_url="config-system.html#mqtt",
        validation={"min": 1, "max": 65535},
        depends_on={"mqtt.enabled": [True, "enabled"]},
        display_group="Connection",
    ),
    FieldDef(
        key="mqtt.user",
        field_type="str",
        default="username",
        section="mqtt",
        level="standard",
        description="MQTT username",
        labels=["restart_required"],
        help_url="config-system.html#mqtt",
        depends_on={"mqtt.enabled": [True, "enabled"]},
        display_group="Authentication",
    ),
    FieldDef(
        key="mqtt.password",
        field_type="password",
        default="password",
        section="mqtt",
        level="standard",
        description="MQTT password",
        labels=["restart_required"],
        help_url="config-system.html#mqtt",
        depends_on={"mqtt.enabled": [True, "enabled"]},
        display_group="Authentication",
    ),
    FieldDef(
        key="mqtt.tls",
        field_type="bool",
        default=False,
        section="mqtt",
        level="expert",
        description="Use TLS for MQTT connection",
        labels=["restart_required"],
        help_url="config-system.html#mqtt",
        depends_on={"mqtt.enabled": [True, "enabled"]},
        display_group="Connection",
    ),
    FieldDef(
        key="mqtt.ha_mqtt_auto_discovery",
        field_type="bool",
        default=True,
        section="mqtt",
        level="standard",
        description="Enable Home Assistant MQTT auto-discovery",
        labels=["restart_required"],
        help_url="config-system.html#mqtt",
        depends_on={"mqtt.enabled": [True, "enabled"]},
        display_group="Home Assistant",
    ),
    FieldDef(
        key="mqtt.ha_mqtt_auto_discovery_prefix",
        field_type="str",
        default="homeassistant",
        section="mqtt",
        level="expert",
        description="Prefix for HA MQTT auto-discovery topics",
        labels=["restart_required"],
        help_url="config-system.html#mqtt",
        depends_on={
            "mqtt.enabled": [True, "enabled"],
            "mqtt.ha_mqtt_auto_discovery": [True],
        },
        display_group="Home Assistant",
    ),
    FieldDef(
        key="mqtt.publish_forecast_series",
        field_type="bool",
        default=False,
        section="mqtt",
        level="expert",
        description=(
            "Publish the plan as time series (SOC, grid, load, PV, control, cost)"
            " - one retained JSON message per series under eos_connect/forecast/"
        ),
        labels=["restart_required"],
        help_url="config-system.html#mqtt",
        depends_on={"mqtt.enabled": [True, "enabled"]},
        display_group="Home Assistant",
    ),
    # ===== SYSTEM (top-level settings) =====
    FieldDef(
        key="refresh_time",
        field_type="int",
        default=3,
        section="system",
        level="standard",
        description="EOS Connect refresh time in minutes",
        help_url="config-system.html#system",
        validation={"min": 1, "max": 60},
        labels=["restart_required"],
        display_group="General",
    ),
    FieldDef(
        key="time_zone",
        field_type="str",
        default="Europe/Berlin",
        section="system",
        level="getting_started",
        description="Time zone for the application (e.g. Europe/Berlin, US/Eastern)",
        labels=["restart_required"],
        help_url="config-system.html#system",
        display_group="General",
    ),
    FieldDef(
        key="eos_connect_web_port",
        field_type="int",
        default=8081,
        section="system",
        level="standard",
        description="Web server port for EOS Connect",
        labels=["restart_required"],
        help_url="config-system.html#system",
        validation={"min": 1024, "max": 65535},
        display_group="General",
    ),
    FieldDef(
        key="log_level",
        field_type="select",
        default="info",
        section="system",
        level="standard",
        description="Application log level",
        help_url="config-system.html#system",
        validation={"choices": ["debug", "info", "warning", "error"]},
        labels=["restart_required"],
        display_group="General",
    ),
    FieldDef(
        key="latitude",
        field_type="float",
        default=0.0,
        section="system",
        level="standard",
        description=(
            "Latitude of this installation. Only needed for the outside-temperature "
            "forecast when no PV installation supplies coordinates - a pool heat pump "
            "uses it to predict its losses. Leave both at 0 if you do not need it"
        ),
        hot_reload=True,
        help_url="config-system.html#system",
        validation={"min": -90, "max": 90},
        display_group="Location",
    ),
    FieldDef(
        key="longitude",
        field_type="float",
        default=0.0,
        section="system",
        level="standard",
        description="Longitude of this installation. See Latitude",
        hot_reload=True,
        help_url="config-system.html#system",
        validation={"min": -180, "max": 180},
        display_group="Location",
    ),
    FieldDef(
        key="request_timeout",
        field_type="int",
        default=10,
        section="system",
        level="expert",
        description="Timeout for Home Assistant / OpenHAB API calls in seconds",
        labels=["restart_required"],
        help_url="config-system.html#system",
        validation={"min": 5, "max": 120},
        display_group="General",
    ),
    # ===== MANAGED LOADS =====
    # A list section, like pv_forecast: these FieldDefs are the template for ONE entry
    # and the store holds indexed keys (``managed_loads.0.type``). The merger rebuilds
    # the list; ``loads.presets`` supplies the per-type defaults at runtime, so the
    # defaults here exist for the UI and mirror the pool preset.
    #
    # ``depends_on`` keys without a dot are resolved *within the entry* - "type" means
    # this entry's type, not a top-level key. pv_forecast never needed that because its
    # entries are homogeneous.
    FieldDef(
        key="managed_loads.id",
        field_type="str",
        default="",
        section="managed_loads",
        level="getting_started",
        description=(
            "Short name for this load - becomes its MQTT topic and API path "
            "(lower case letters, digits and underscores)"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads",
        validation={"pattern": "^[a-z0-9_]{1,32}$"},
        display_group="Identity",
    ),
    FieldDef(
        key="managed_loads.type",
        field_type="select",
        default="pool_heatpump",
        section="managed_loads",
        level="getting_started",
        description=(
            "What kind of load this is - it decides which settings apply. "
            "Pool heat pump, sauna, hot water tank, buffer tank and space heating are "
            "heated stores that EOS Connect schedules and releases itself - for space "
            "heating the store is the house. "
            "External energy budget takes a "
            '"needs X Wh by then" push and schedules it. '
            "External load profile takes a ready-made profile and injects it as given, "
            "with no release signal - use it for air conditioning or anything planned "
            "elsewhere"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-load-profiles",
        validation={"choices": MANAGED_LOAD_TYPES},
        display_group="Identity",
    ),
    FieldDef(
        key="managed_loads.enabled",
        field_type="bool",
        default=True,
        section="managed_loads",
        level="getting_started",
        description="Include this load in the forecast and control it",
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads",
        display_group="Identity",
    ),
    FieldDef(
        key="managed_loads.power_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="getting_started",
        description=(
            "Entity/item for this load's power draw in watts (W), like every other "
            "sensor in EOS Connect. It answers two questions a meter reading cannot: "
            "is the appliance running right now, and how fast is it heating - which is "
            "what the efficiency is measured from. Its history also leaves the "
            "household base load, so the appliance is never counted twice. If you only "
            "have a kWh meter, add a derivative helper in Home Assistant and point "
            "this at that. On an EVCC data source the name is one of EVCC's own "
            "metered series, e.g. group:consumer:Sauna"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-sensor",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Identity",
        notice_when={
            "when": {
                "data_source.type": ["evcc"],
                "data_source.supplementary_type": ["default", ""],
            },
            "text": (
                "EVCC only meters what it meters. To name a Home Assistant or "
                "openHAB entity here instead of an EVCC series "
                "(group:consumer:<title>), set up a supplementary data source."
            ),
            "link": "data_source",
        },
    ),
    FieldDef(
        key="managed_loads.heat_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="standard",
        description=(
            "Optional heat meter: entity/item counting the heat the heat pump has "
            "delivered, in kWh (a running total, as most heat pumps report it). With it "
            "the efficiency (COP) is measured - heat out over electricity in - instead "
            "of assumed. Leave empty if you have none; the efficiency then stays at "
            "its starting value"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-cop",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Identity",
    ),
    FieldDef(
        key="managed_loads.replaces_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="standard",
        description=(
            "The meter this load's forecast stands in for, in watts (W). Set it only "
            "when what you send is the appliance's WHOLE consumption: its measured "
            "history then leaves the household base load, so the same appliance is not "
            "counted twice. Leave it empty when you send only the extra bit - a "
            "heating-versus-cooling difference, say - because that extra is added on "
            "top of a base load which already contains the rest"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-replaces-sensor",
        depends_on={"type": MANAGED_LOAD_EXTERNAL_TYPES},
        display_group="Identity",
    ),
    FieldDef(
        key="managed_loads.subtract_from_base_load",
        field_type="bool",
        default=True,
        section="managed_loads",
        level="expert",
        description=(
            "Remove this load's measured history from the household base load. Leave on "
            "unless the sensor named above overlaps another one already being "
            "subtracted - turning it off then makes the forecast count this appliance "
            "twice. An EVCC loadpoint series (group:loadpoint:...) is always already "
            "outside the group:home meter, so it is never subtracted regardless"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-sensor",
        display_group="Identity",
    ),
    FieldDef(
        key="managed_loads.priority",
        field_type="int",
        default=100,
        section="managed_loads",
        level="expert",
        description=(
            "Lower numbers are planned first and get the cheapest slots when several "
            "managed loads compete for the same shared power budget. Applies when this "
            "module places the loads itself; the built-in optimizer places them "
            "together against one objective, so there is no queue and the per-load "
            "price limit is the lever instead"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"min": 1, "max": 999},
        display_group="Identity",
    ),
    # --- building (space heating) ---
    FieldDef(
        key="managed_loads.living_area_m2",
        field_type="float",
        default=150.0,
        section="managed_loads",
        level="getting_started",
        description=(
            "Heated living area in square metres. Together with the settings below it "
            "gives the house's starting values - how much heat it stores and how fast "
            "it loses it - which are then measured and corrected automatically"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-building",
        validation={"min": 10, "max": 2000},
        depends_on={"type": MANAGED_LOAD_BUILDING_TYPES},
        display_group="Building",
    ),
    FieldDef(
        key="managed_loads.insulation",
        field_type="select",
        default="renovated",
        section="managed_loads",
        level="getting_started",
        description=(
            "How well the house is insulated: by the year it was built, or "
            "'renovated' for an older house with insulated walls, roof and new "
            "windows. Only the starting value of the losses depends on it"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-building",
        validation={"choices": MANAGED_LOAD_INSULATION},
        depends_on={"type": MANAGED_LOAD_BUILDING_TYPES},
        display_group="Building",
    ),
    FieldDef(
        key="managed_loads.emitter",
        field_type="select",
        default="floor",
        section="managed_loads",
        level="getting_started",
        description=(
            "How the heat reaches the rooms: floor heating (low flow temperature, "
            "efficient, slow) or radiators (higher flow temperature). Sets the starting "
            "efficiency, and floor heating adds the screed to the stored heat"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-building",
        validation={"choices": MANAGED_LOAD_EMITTERS},
        depends_on={"type": MANAGED_LOAD_BUILDING_TYPES},
        display_group="Building",
    ),
    FieldDef(
        key="managed_loads.construction",
        field_type="select",
        default="massive",
        section="managed_loads",
        level="standard",
        description=(
            "Masonry or concrete ('massive') stores about twice the heat of a timber "
            "frame ('light'). When in doubt choose massive: guessing the house heavier "
            "than it is costs far less than guessing it lighter"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-building",
        validation={"choices": MANAGED_LOAD_CONSTRUCTIONS},
        depends_on={"type": MANAGED_LOAD_BUILDING_TYPES},
        display_group="Building",
    ),
    FieldDef(
        key="managed_loads.building_form",
        field_type="select",
        default="detached",
        section="managed_loads",
        level="standard",
        description=(
            "How much of the house faces outside: a detached house on all sides, a "
            "terraced house on two, a flat often on one. Sets the starting value of "
            "the surface that loses heat"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-building",
        validation={"choices": MANAGED_LOAD_BUILDING_FORMS},
        depends_on={"type": MANAGED_LOAD_BUILDING_TYPES},
        display_group="Building",
    ),
    # --- thermal ---
    FieldDef(
        key="managed_loads.temp_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="getting_started",
        description="Entity/item for the stored medium's temperature in degrees Celsius",
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-load-profiles",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.target_temp",
        field_type="float",
        default=28.0,
        section="managed_loads",
        level="getting_started",
        description="Target temperature in degrees Celsius",
        hot_reload=True,
        help_url="config-managed-loads.html#managed-load-profiles",
        validation={"min": 0, "max": 120},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.target_temp_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="standard",
        description=(
            "Optional entity/item holding the target temperature, when it is set "
            "elsewhere - a number helper, a thermostat, or the appliance itself. "
            "Overrides the fixed value above whenever it can be read"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-load-profiles",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.deadband_k",
        field_type="float",
        default=0.5,
        section="managed_loads",
        level="standard",
        description=(
            "How far below target the medium must fall before heating starts, in kelvin "
            "- stops the appliance hunting around its setpoint"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-load-profiles",
        validation={"min": 0.1, "max": 20},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.ambient_temp_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="standard",
        description=(
            "Entity/item for the surrounding air temperature. A pool uses the outdoor "
            "forecast when this is empty; an indoor tank falls back to a fixed value"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-ambient",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.cop_air_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="expert",
        description=(
            "Outdoor air the heat pump draws its heat from, where that is not the "
            "store's surroundings - a hot water tank indoors heated by an air-source "
            "heat pump. The efficiency (COP) then follows the outdoor forecast, matched "
            "to this sensor hour by hour, while the losses still go to the surroundings. "
            "Leave empty where it is the same air (pool, house)"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-cop-air",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.circuit_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="expert",
        description=(
            "Entity/item reporting whether the heat pump's own controller has the "
            "circuit switched on - e.g. its operating state, which reads 'off' in the "
            "summer shutdown. While it reads one of the off states nothing is planned "
            "or released, and the reason says so. Unavailable readings keep the last "
            "state for 30 minutes. Leave empty to ignore"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-circuit",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.circuit_off_states",
        field_type="str",
        default="off",
        section="managed_loads",
        level="expert",
        description=(
            "Comma-separated states of the circuit sensor that mean 'switched off' "
            "(case does not matter)"
        ),
        help_url="config-managed-loads.html#managed-loads-circuit",
        hot_reload=True,
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.detect_controller_stop",
        field_type="bool",
        default=False,
        section="managed_loads",
        level="expert",
        description=(
            "Notice when the heat pump's own controller stops a run EOS has released - "
            "the power meter reads nothing for minutes while no group partner has the "
            "compressor (e.g. the flow got too hot at the lowest speed). The load then "
            "counts as stopped: the next plan weighs a restart as a start against a "
            "pause, and a pause blocks the release so the controller cannot start it "
            "again by itself. Needs the power sensor; the flow, target, return and "
            "compressor sensors, where set, must be readable for a stop to count. "
            "Never starts anything"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-circuit",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.flow_temp_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="expert",
        description=(
            "Flow temperature of the heat pump's circuit. Recorded with each "
            "controller stop and in the decision journal, so they say why it stopped; "
            "while it cannot be read no stop is judged (a bus outage, not a stop). "
            "Leave empty to ignore"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-circuit",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.flow_target_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="expert",
        description=(
            "The flow temperature the controller aims for (its heating curve). Recorded "
            "like the flow temperature; a stop with the flow at least 1 K above it is "
            "named 'flow above target'. Leave empty to ignore"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-circuit",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.return_temp_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="expert",
        description=(
            "Return temperature of the heat pump's circuit. Recorded like the flow "
            "temperature. Leave empty to ignore"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-circuit",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.compressor_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="expert",
        description=(
            "Whether the heat pump's compressor runs (on/off), for the controller stop "
            "detection: 'on' is a running machine whatever the power meter reads, and "
            "while it (or the flow, target or return sensor) cannot be read no stop is "
            "judged - a bus outage is not a stop. Leave empty to go by the power meter"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-circuit",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Temperature",
    ),
    FieldDef(
        key="managed_loads.volume_m3",
        field_type="float",
        default=30.0,
        section="managed_loads",
        level="standard",
        description=(
            "Stored volume in cubic metres. For a sauna this is a water-equivalent "
            "that reproduces its heat-up time - the calibration corrects it over time. "
            "For space heating it is the house's water-equivalent, derived from the "
            "living area - leave it empty unless you know better"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-load-profiles",
        validation={"min": 0.01, "max": 1000},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.surface_m2",
        field_type="float",
        default=32.0,
        section="managed_loads",
        level="standard",
        description=(
            "Surface losing heat, in square metres. For space heating it is derived "
            "from the living area and building form - leave it empty unless you know "
            "the envelope area, e.g. from an energy certificate"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-load-profiles",
        validation={"min": 0.1, "max": 1000},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.heat_loss_w_per_m2_k",
        field_type="float",
        default=25.0,
        section="managed_loads",
        level="expert",
        description=(
            "Starting guess for the heat loss coefficient in W/(m2 K). It is measured "
            "from the observed cooling rate and refined automatically"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-calibration",
        validation={"min": 0.1, "max": 200},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.rated_power_w",
        field_type="float",
        default=2500.0,
        section="managed_loads",
        level="getting_started",
        description=(
            "Electrical power the appliance draws while running, in watts. For a load "
            "whose profile is fetched or pushed it is not used to plan anything - it is "
            "the reference the incoming values are sanity-checked against, which is what "
            "catches a source publishing watts where watt-hours were expected"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-load-profiles",
        validation={"min": 1, "max": 100000},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.min_power_w",
        field_type="float",
        default=0,
        section="managed_loads",
        level="expert",
        description=(
            "For a modulating appliance such as an inverter heat pump: the least it "
            "draws while running, in watts. Rated power is then the most it draws. Its "
            "own controller picks the power in between, so the plan only switches it on "
            "or off and counts each slot at the Power Curve's figure - published as "
            "Planned Power. 0 = it runs at rated power only"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-modulation",
        validation={"min": 0, "max": 100000},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.power_curve",
        field_type="str",
        default="",
        section="managed_loads",
        level="expert",
        description=(
            "What a modulating heat pump draws while running, as 'name:value' terms of "
            "P = base + air * T_air + store * (T_store - ref), held between Minimum and "
            "Rated Power - e.g. 'base:1810, air:-109, store:-880, ref:21' (W at 0 C "
            "outside with the house at 21 C; 109 W more per kelvin colder; 880 W less "
            "per kelvin warmer inside). The starting point: with Power Curve Learning "
            "the recorded runs refine it. Empty with a minimum power = start at rated "
            "power and learn"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-modulation",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.power_curve_learning",
        field_type="bool",
        default=True,
        section="managed_loads",
        level="expert",
        description=(
            "Refine the Power Curve from the power sensor: every settled running sample "
            "(metered power, air and store temperature) of the last two weeks, with the "
            "configured curve counting as a dozen measurements spread across the weather. "
            "Off = use the configured curve as it is"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-modulation",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.modulation_cop",
        field_type="str",
        default="",
        section="managed_loads",
        level="expert",
        description=(
            "How the efficiency changes with the power drawn, as 'W:factor' points on "
            "the COP the model works out from the air temperature - e.g. "
            "'400:1.0, 800:1.0, 1200:0.93, 1500:0.81, 1700:0.74'. Linear in between, "
            "flat below. Each slot's COP is scaled by the factor at the power the Power "
            "Curve gives it. Empty = the same COP at every power"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-modulation",
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.standby_threshold_w",
        field_type="float",
        default=0,
        section="managed_loads",
        level="standard",
        description=(
            "Watts this appliance's own systems draw permanently even when it is not "
            "running - circulation pumps, controls, standby electronics. Measured "
            "power at or below this counts as that permanent draw: it stays in the "
            "household load forecast and stays out of the appliance's calibration and "
            "planning; anything above it is the appliance actually running. Leave 0 "
            "when the sensor output falls to nearly nothing when off"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-standby",
        validation={"min": 0, "max": 2000},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.cop_nominal",
        field_type="float",
        default=5.0,
        section="managed_loads",
        level="standard",
        description=(
            "Coefficient of performance at 26 C ambient. Use 1.0 for a resistive "
            "heater such as a sauna. Refined automatically from measured operation"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-load-profiles",
        validation={"min": 0.8, "max": 8},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.cop_air_coeff",
        field_type="float",
        default=0.03,
        section="managed_loads",
        level="expert",
        description=(
            "How much the COP rises per kelvin of warmer ambient air, as a fraction "
            "of the nominal value - never negative. Refined automatically"
        ),
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-calibration",
        validation={"min": 0.0, "max": 0.06},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.cover_sensor",
        field_type="sensor",
        default="",
        section="managed_loads",
        level="standard",
        description="Optional entity/item that is on when the cover is closed",
        labels=["restart_required"],
        help_url="config-managed-loads.html#managed-loads-cover",
        depends_on={"type": MANAGED_LOAD_COVER_TYPES},
        display_group="Physical",
    ),
    FieldDef(
        key="managed_loads.cover_loss_factor",
        field_type="float",
        default=0.35,
        section="managed_loads",
        level="standard",
        description=(
            "Fraction of the heat loss that remains while the cover is closed. A "
            "starting point only: once the store has been seen both covered and "
            "uncovered, this is measured from its own cooling and the measured value "
            "is what the forecast uses. The calibration panel says which it is on."
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-cover",
        validation={"min": 0.05, "max": 1.0},
        depends_on={"type": MANAGED_LOAD_COVER_TYPES},
        display_group="Physical",
    ),
    # --- when it may run ---
    FieldDef(
        key="managed_loads.strategy",
        field_type="select",
        default="combined",
        section="managed_loads",
        level="standard",
        description=(
            "How the cheapest slots are chosen. "
            "Combined uses the grid price but values PV surplus at the feed-in tariff, "
            "so your own solar wins over cheap grid energy - recommended. "
            "Cheapest slots looks at the grid price only. "
            "PV surplus takes the sunniest slots first and falls back to price when "
            "there is no surplus"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"choices": MANAGED_LOAD_STRATEGIES},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.planning_mode",
        field_type="select",
        default="energy",
        section="managed_loads",
        level="standard",
        description=(
            "How the store is planned. Energy works out an amount for the next two days "
            "and places it in the cheapest hours. Temperature hands the store itself to "
            "the built-in optimizer, which follows its temperature hour by hour inside "
            "the band from target minus deadband to target plus storage headroom - so it "
            "can heat ahead on cheap power, bank PV surplus and wait for a warmer hour "
            "on its own. Temperature needs the built-in optimizer; with any other "
            "backend the store is planned by energy"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-temperature",
        validation={"choices": MANAGED_LOAD_PLANNING_MODES},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.storage_headroom_k",
        field_type="float",
        default=1.0,
        section="managed_loads",
        level="standard",
        description=(
            "When planned by temperature: how far above target the store may be heated "
            "to bank cheap or free energy, in kelvin"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-temperature",
        validation={"min": 0, "max": 30},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.exclusive_group",
        field_type="str",
        default="",
        section="managed_loads",
        level="standard",
        description=(
            "Loads that share one machine and cannot run at the same time - a heat pump "
            "that heats the house and makes hot water. Give them the same name here and "
            "they are never planned into the same slot. Leave empty for a load with an "
            "appliance of its own"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-exclusive",
        validation={"pattern": "^[a-z0-9_]{0,32}$"},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.stops_on_handover",
        field_type="bool",
        default=False,
        section="managed_loads",
        level="expert",
        description=(
            "With an exclusive group: the heat pump's own controller stops the compressor "
            "when this load is done and the group partner takes over (a Bosch heat pump "
            "after a hot water charge). The partner's run that follows is then planned as "
            "a start with its wear and start loss, so the plan prefers to put this load at "
            "the end of the partner's run. Off = going over to the partner is no start"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-exclusive",
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.efficiency_source",
        field_type="select",
        default="off",
        section="managed_loads",
        level="standard",
        description=(
            "Whether some hours do more with the same energy - a heat pump needs less "
            "electricity when it is warmer outside. Off treats every hour alike. Cop "
            "uses the load's own efficiency at each hour's air temperature (heated "
            "stores). Ambient derives it from the outdoor forecast alone, for a load "
            "with no model of its own. Pushed takes the 'efficiency' array sent with an "
            "external energy budget"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-efficiency",
        validation={"choices": MANAGED_LOAD_EFFICIENCY_SOURCES},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.efficiency_per_k",
        field_type="float",
        default=0.02,
        section="managed_loads",
        level="expert",
        description=(
            "For the ambient source: the share of efficiency lost per kelvin away from "
            "the best hour. 0.02 is about what an air-source heat pump loses per kelvin "
            "colder"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-efficiency",
        validation={"min": 0, "max": 0.2},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.efficiency_reference",
        field_type="select",
        default="warmest",
        section="managed_loads",
        level="expert",
        description=(
            "For the ambient source: which hour is best. Warmest for heating, coolest "
            "for cooling"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-efficiency",
        validation={"choices": MANAGED_LOAD_EFFICIENCY_REFERENCES},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.min_runtime_minutes",
        field_type="int",
        default=30,
        section="managed_loads",
        level="standard",
        description=(
            "Shortest time the appliance stays released once started - protects the "
            "compressor from being cycled every time the plan is recalculated"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"min": 0, "max": 720},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.start_wear_ct",
        field_type="float",
        default=0,
        section="managed_loads",
        level="expert",
        description=(
            "What one start costs in wear, in ct (0 = not priced). The built-in "
            "optimizer then splits a run only where the pause saves more than a start "
            "costs, and counts the wear in the plan's cost. Setting this or the start "
            "loss replaces the small built-in tie-breaker"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-start-cost",
        validation={"min": 0, "max": 500},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.start_loss_kwh",
        field_type="float",
        default=0,
        section="managed_loads",
        level="expert",
        description=(
            "Electricity one start draws without delivering anything, in kWh (0 = "
            "none) - compressor and circuit coming up to temperature. The built-in "
            "optimizer buys it in the slot the run begins, at that slot's price, from "
            "the battery or from surplus PV"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-start-cost",
        validation={"min": 0, "max": 10},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.max_runtime_hours_per_day",
        field_type="int",
        default=12,
        section="managed_loads",
        level="standard",
        description="Cap on released hours per day (0 = no cap)",
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-runtime",
        validation={"min": 0, "max": 24},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.window_start",
        field_type="int",
        default=8,
        section="managed_loads",
        level="standard",
        description="First hour of the day the appliance may run (leave equal to end for no limit)",
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-runtime",
        validation={"min": 0, "max": 23},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.window_end",
        field_type="int",
        default=20,
        section="managed_loads",
        level="standard",
        description="Hour of the day after which the appliance may no longer run",
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-runtime",
        validation={"min": 0, "max": 23},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.deadline_hours",
        field_type="int",
        default=0,
        section="managed_loads",
        level="standard",
        description=(
            "Hours from now by which the target must be reached (0 = anywhere in the "
            "next two days). A sauna wanted this evening sets it; a pool does not"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"min": 0, "max": 48},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.max_price_ct_kwh",
        field_type="float",
        default=0,
        section="managed_loads",
        level="expert",
        description=(
            "Never pay more than this per kWh for this load's energy, in ct/kWh "
            "(0 = no limit). With the built-in optimizer the load is scheduled against "
            "this figure directly, so it runs whenever the energy actually costs less; "
            "with an external optimizer it is a simpler rule that skips any hour above "
            "it. Ignored when frost protection is active and for the charge a soft limit "
            "calls for"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-price-limit",
        validation={"min": 0, "max": 200},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.min_ambient_temp_c",
        field_type="float",
        default=12.0,
        section="managed_loads",
        level="standard",
        description=(
            "Never run below this ambient temperature - an air source heat pump barely "
            "works in the cold and its heat exchanger can freeze"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-runtime",
        validation={"min": -30, "max": 40},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.frost_protection_temp_c",
        field_type="float",
        default=4.0,
        section="managed_loads",
        level="standard",
        description=(
            "Hard limit: run immediately regardless of price, window and season when "
            "the medium falls to this temperature"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"min": -20, "max": 60},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.soft_limit_temp_c",
        field_type="float",
        default=0,
        section="managed_loads",
        level="standard",
        description=(
            "Soft limit (0 = off): below this temperature one charge back to target is "
            "planned in the next allowed window whatever the price limit says - in its "
            "cheapest slots. A hot water tank at 42 C on a dear day, for instance"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"min": 0, "max": 90},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.pv_boost_temp_c",
        field_type="float",
        default=0,
        section="managed_loads",
        level="standard",
        description=(
            "PV boost (0 = off): up to this temperature, above the target, the store "
            "takes energy that is nearly free - PV that would otherwise be exported once "
            "the battery is full, or a negative tariff - and never bought energy. Inside "
            "the deadband it may start for that alone; the release then says 'pv boost'. "
            "Built-in optimizer only, store planned by energy"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"min": 0, "max": 90},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.plan_next_charge",
        field_type="bool",
        default=False,
        section="managed_loads",
        level="expert",
        description=(
            "Hot water tank planned by energy: plan one charge at a time, from the slot "
            "the tank will be below target minus deadband - where the heat pump's own "
            "controller starts one - until its limits are due. The tank is followed there "
            "by its heat loss and learned draws, from about two days of samples on. "
            "Off = the energy of the whole horizon, placed by price"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-draws",
        depends_on={"type": ["hot_water_tank"]},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.soft_limit_hours",
        field_type="float",
        default=0,
        section="managed_loads",
        level="expert",
        description=(
            "Hours from now within which a soft-limit charge has to be done (0 = by the "
            "end of the next allowed window). Never shorter than the charge itself "
            "from the window's start"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"min": 0, "max": 48},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.limit_hysteresis_k",
        field_type="float",
        default=0.3,
        section="managed_loads",
        level="expert",
        description=(
            "Hysteresis of the soft and hard limit, in K: once under a limit the store "
            "counts as under it until it reads this much above, so a tank hovering on "
            "the limit keeps its planned charge"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"min": 0, "max": 5},
        depends_on={"type": MANAGED_LOAD_THERMAL_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.season_start",
        field_type="str",
        default="04-15",
        section="managed_loads",
        level="standard",
        description="First day of the season, as MM-DD (leave empty for all year)",
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"pattern": "^$|^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$"},
        depends_on={"type": MANAGED_LOAD_COVER_TYPES},
        display_group="Operation",
    ),
    FieldDef(
        key="managed_loads.season_end",
        field_type="str",
        default="09-30",
        section="managed_loads",
        level="standard",
        description="Last day of the season, as MM-DD",
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-operation",
        validation={"pattern": "^$|^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$"},
        depends_on={"type": MANAGED_LOAD_COVER_TYPES},
        display_group="Operation",
    ),
    # --- pushed data ---
    FieldDef(
        key="managed_loads.ttl_minutes",
        field_type="int",
        default=1440,
        section="managed_loads",
        level="standard",
        description=(
            "How long pushed data stays valid. After this the load stops being counted, "
            "so a sender that goes quiet cannot hold a stale forecast forever"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-external",
        validation={"min": 1, "max": 10080},
        depends_on={"type": MANAGED_LOAD_EXTERNAL_TYPES},
        display_group="Pushed data",
    ),
    # --- fetched profile ---
    FieldDef(
        key="managed_loads.profile_source",
        field_type="select",
        default="push",
        section="managed_loads",
        level="getting_started",
        description=(
            "Where this load's profile comes from. 'push' waits for an external system "
            "to hand one over; 'timeseries' names an entity EOS Connect reads itself, "
            "the same way the price and PV sources do"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-external",
        validation={"choices": MANAGED_LOAD_PROFILE_SOURCES},
        depends_on={"type": ["external_profile"]},
        display_group="Profile source",
    ),
    FieldDef(
        key="managed_loads.use_ha_central_data_source",
        field_type="bool",
        default=True,
        section="managed_loads",
        level="standard",
        description=(
            "Read the profile through the Home Assistant connection already configured "
            "under Data Source, instead of repeating a URL and a token here"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-fetch",
        depends_on={
            "type": ["external_profile"],
            "profile_source": ["timeseries"],
        },
        display_group="Profile source",
    ),
    FieldDef(
        key="managed_loads.ha_sensor_name",
        field_type="str",
        default="",
        section="managed_loads",
        level="getting_started",
        description=(
            "Entity holding the load forecast, for example "
            "sensor.heat_pump_forecast. The array itself lives in one of its "
            "attributes - a Home Assistant state is capped at 255 characters and a "
            "96-value series does not fit"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-fetch",
        depends_on={
            "type": ["external_profile"],
            "profile_source": ["timeseries"],
            "use_ha_central_data_source": [True],
        },
        display_group="Profile source",
    ),
    FieldDef(
        key="managed_loads.data_path",
        field_type="str",
        default="attributes.data",
        section="managed_loads",
        level="getting_started",
        description=(
            "Where the array sits inside the entity, in dot notation - "
            "'attributes.data' for the usual template sensor, 'attributes.forecast' "
            "when you named it that"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-fetch",
        depends_on={
            "type": ["external_profile"],
            "profile_source": ["timeseries"],
        },
        display_group="Profile source",
    ),
    FieldDef(
        key="managed_loads.data_url",
        field_type="str",
        default="",
        section="managed_loads",
        level="standard",
        description=(
            "Endpoint returning the forecast, when it does not come from the central "
            "Home Assistant connection"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-fetch",
        depends_on={
            "type": ["external_profile"],
            "profile_source": ["timeseries"],
            "use_ha_central_data_source": [False],
        },
        display_group="Profile source",
    ),
    FieldDef(
        key="managed_loads.data_token",
        field_type="password",
        default="",
        section="managed_loads",
        level="standard",
        description="Bearer token for that endpoint, if it needs one",
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-fetch",
        depends_on={
            "type": ["external_profile"],
            "profile_source": ["timeseries"],
            "use_ha_central_data_source": [False],
        },
        display_group="Profile source",
    ),
    FieldDef(
        key="managed_loads.value_unit",
        field_type="select",
        default="W",
        section="managed_loads",
        level="getting_started",
        description=(
            "What the fetched values are measured in. 'W' and 'kW' are average power "
            "over each entry; 'Wh' and 'kWh' are energy within it. Getting this wrong "
            "is a factor of four on quarter-hourly data, so it is checked against the "
            "rated power above"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-fetch",
        validation={"choices": MANAGED_LOAD_VALUE_UNITS},
        depends_on={
            "type": ["external_profile"],
            "profile_source": ["timeseries"],
        },
        display_group="Profile source",
    ),
    FieldDef(
        key="managed_loads.on_release",
        field_type="json",
        default=[],
        section="managed_loads",
        level="standard",
        description=(
            "Array of Home Assistant service calls to run when the load is released, so "
            "no automation is needed for it. {{ power }} is the planned power in W, "
            "{{ setpoint }} the value the setpoint steps give for it, {{ target_temp }} "
            "the target temperature. Sent again when one of them changes. Leave empty "
            "to act on the release sensor yourself"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-actions",
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Home Assistant Service Calls",
    ),
    FieldDef(
        key="managed_loads.on_block",
        field_type="json",
        default=[],
        section="managed_loads",
        level="standard",
        description=(
            "Array of Home Assistant service calls to run when the load is blocked - "
            "e.g. a setpoint low enough that the heat pump does not start"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-actions",
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Home Assistant Service Calls",
    ),
    FieldDef(
        key="managed_loads.on_handback",
        field_type="json",
        default=[],
        section="managed_loads",
        level="standard",
        description=(
            "Array of Home Assistant service calls that give the appliance back to its "
            "own control. Run when the load is switched off here or its temperature "
            "cannot be read - not when EOS Connect stops: it cannot act then"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-actions",
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Home Assistant Service Calls",
    ),
    FieldDef(
        key="managed_loads.setpoint_steps",
        field_type="str",
        default="",
        section="managed_loads",
        level="expert",
        description=(
            "What {{ setpoint }} is at which planned power, as 'W:value' steps - "
            "'0:22, 900:22.5, 1500:23' raises a thermostat with the power the plan "
            "wants. The highest step the planned power reaches applies"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-actions",
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Home Assistant Service Calls",
    ),
    FieldDef(
        key="managed_loads.block_waits_for_run",
        field_type="bool",
        default=False,
        section="managed_loads",
        level="expert",
        description=(
            "Run the block calls only once the appliance has been idle for 10 minutes. "
            "For an appliance that ends its run by itself, like a tank whose controller "
            "tops up the last kelvin after the plan's energy is in. Needs the power "
            "sensor"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-actions",
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Home Assistant Service Calls",
    ),
    FieldDef(
        key="managed_loads.actions_repeat_minutes",
        field_type="int",
        default=30,
        section="managed_loads",
        level="expert",
        description=(
            "Send the current calls again after this many minutes, and when an entity "
            "comes back after being unavailable - an appliance can lose a setting. "
            "0 = once per change, for calls that must not be repeated, like pressing a "
            "start button"
        ),
        hot_reload=True,
        help_url="config-managed-loads.html#managed-loads-actions",
        validation={"min": 0, "max": 1440},
        depends_on={"type": MANAGED_LOAD_CONTINGENT_TYPES},
        display_group="Home Assistant Service Calls",
    ),
]
