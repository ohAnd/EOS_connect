"""
The names an EVCC data source can read, and what they mean.

EVCC is addressed by *virtual entity* names that stand where a Home Assistant
entity id would: ``group:home`` for a whole metered group, ``group:consumer:Sauna``
for one series inside it, ``tariff:grid`` for the persisted price slots, and bare
keys like ``battery.soc`` or ``pvEnergy`` for its live state.

Four modules had to answer questions about those names - the load interface
before fetching, the merger before deciding a stored name is stale, the API
before choosing which connection to probe through, and the probe itself - and
each grew its own version. They drifted: two validated the group name, one
checked only the prefix, one additionally knew about ``sensor.``. This module is
the single answer, kept deliberately free of heavy imports so every one of them
can take it without pulling the interfaces' import graph along.

Two predicates, because two different questions are being asked:

``is_evcc_reference`` — "is this name EVCC's at all?" Shape only. A typo in the
group name still counts: the user clearly meant an EVCC series, and replacing
their typo with a default would hide it rather than fix it.

``is_evcc_history_entity`` — "can the history endpoint actually answer this?"
Validates the group and tariff names, which is what turns a typo into a message.
"""

from collections import namedtuple
from datetime import timezone

# Groups EVCC's energy history endpoint can answer with, verified against
# evcc-io/evcc core/metrics/collector.go. Each becomes a virtual entity
# "group:<name>" (whole group) or "group:<name>:<title>" (one series, e.g. one
# wallbox named by its loadpoint title).
EVCC_HISTORY_GROUPS = (
    "home",
    "grid",
    "pv",
    "battery",
    "loadpoint",
    "consumer",
    "meter",
    "forecast",
)

# Persisted tariff slots, "tariff:<name>". EVCC stores what its tariff source
# produced at the time - the price history the battery price calculation works
# from. Names are the usages EVCC persists (grid, feedin) per core/metrics/tariffs.go.
EVCC_TARIFF_NAMES = ("grid", "feedin")

_PREFIXES = ("group:", "tariff:")


def is_evcc_reference(name) -> bool:
    """Whether *name* is shaped like one of EVCC's own series.

    Prefix only - an unknown group name still answers True. The caller that
    fetches validates it properly; the callers that only need to tell an EVCC
    name from a Home Assistant entity id must not silently "correct" a typo.
    """
    if not name or not isinstance(name, str):
        return False
    return name.strip().startswith(_PREFIXES)


def is_evcc_history_entity(name) -> bool:
    """Whether *name* identifies a series the history endpoints can answer.

    ``group:<known>``, ``group:<known>:<title>`` or ``tariff:<known>``. Empty and
    None are the caller's business, handled the way a missing sensor name is.
    """
    if not name or not isinstance(name, str):
        return False
    parts = name.strip().split(":")
    if parts[0] == "tariff":
        return len(parts) == 2 and parts[1] in EVCC_TARIFF_NAMES
    if parts[0] != "group" or len(parts) not in (2, 3):
        return False
    return parts[1] in EVCC_HISTORY_GROUPS


def evcc_entity_parts(name):
    """Split a history reference into ``(group, title_or_None)``, or None.

    ``tariff:grid`` comes back as ``("tariff:grid", None)`` - the tariff slots
    are a separate endpoint, and carrying the whole prefix keeps the caller from
    having to re-derive which one it is.
    """
    if not is_evcc_history_entity(name):
        return None
    parts = str(name).strip().split(":")
    if parts[0] == "tariff":
        return f"tariff:{parts[1]}", None
    return parts[1], (parts[2] if len(parts) == 3 else None)


# Home Assistant entity ids and EVCC state keys are dotted in exactly the same
# way, so only the domain tells them apart: ``sensor.house_power`` is an entity
# id, ``battery.soc`` is a path into EVCC's state document.
#
# An entity id's domain is one of Home Assistant's own entity domains - its
# entity platforms plus the helpers and core domains that hold state.
# Integrations, custom ones included, put their entities *into* these domains
# rather than adding new ones, so this is Home Assistant's list, not one per
# installation. What can be missing is a domain Home Assistant adds later: until
# it is added here, a name in it is routed like an EVCC state key, and its Test
# says EVCC has no such key - visible, not silent.
#
# None of them may be a top-level key of EVCC's state document;
# test_no_domain_shadows_an_evcc_state_key pins that for the keys read here.
_HA_ENTITY_DOMAINS = frozenset(
    {
        # entity platforms
        "ai_task",
        "air_quality",
        "alarm_control_panel",
        "assist_satellite",
        "binary_sensor",
        "button",
        "calendar",
        "camera",
        "climate",
        "conversation",
        "cover",
        "date",
        "datetime",
        "device_tracker",
        "event",
        "fan",
        "geo_location",
        "humidifier",
        "image",
        "image_processing",
        "lawn_mower",
        "light",
        "lock",
        "media_player",
        "notify",
        "number",
        "remote",
        "scene",
        "select",
        "sensor",
        "siren",
        "stt",
        "switch",
        "text",
        "time",
        "todo",
        "tts",
        "update",
        "vacuum",
        "valve",
        "wake_word",
        "water_heater",
        "weather",
        # helpers and core domains that hold state
        "automation",
        "counter",
        "group",
        "input_boolean",
        "input_button",
        "input_datetime",
        "input_number",
        "input_select",
        "input_text",
        "person",
        "schedule",
        "script",
        "sun",
        "timer",
        "zone",
    }
)


def is_home_assistant_entity_id(name) -> bool:
    """Whether *name* is shaped like a Home Assistant entity id.

    ``<domain>.<object_id>`` with one of Home Assistant's entity domains - the
    shape that answers from ``/api/states`` rather than from inside EVCC's state
    document. The object id is not checked: a half-typed ``binary_sensor.`` is
    still meant for Home Assistant, and sending it to EVCC would only answer
    that EVCC has no such key.
    """
    if not name or not isinstance(name, str):
        return False
    domain, dot, _ = name.strip().partition(".")
    return bool(dot) and domain in _HA_ENTITY_DOMAINS


def is_evcc_state_key(name) -> bool:
    """Whether *name* addresses EVCC's live state document.

    ``battery.soc`` is dotted, ``pvEnergy`` is not - both are keys in the same
    document, so the dot cannot be the test. What it is *not* is a Home
    Assistant entity id, and an entity id opens with an integration domain:
    ``sensor.`` was only ever the one such prefix this knew, so a binary_sensor
    circuit gate was served to the EVCC connection - which has no such key in
    its state document - and read back as nothing at all, forever.

    Shape only, so an undotted openHAB item name answers True here as well;
    ``connection_for`` settles that one, because only it knows whether an
    openHAB connection is there to answer it.
    """
    if not name or not isinstance(name, str):
        return False
    stripped = name.strip()
    return (
        bool(stripped)
        and ":" not in stripped
        and not is_home_assistant_entity_id(stripped)
    )


def evcc_history_params(entity, start, end, aggregate="15m"):
    """Query parameters for one ``/api/history/energy`` request.

    Shared, because the entity probe and the load interface have to ask EVCC the
    *same* question. The probe exists to answer "will the interface read this?",
    and two hand-written parameter sets can agree today and drift tomorrow -
    they already had: the probe asked per entity and summed the series itself
    while the interface asked EVCC to sum them.

    ``grouped`` has to be sent explicitly for a whole group: EVCC's handler
    reads ``grouped := q.Get("grouped") == "true"``, so leaving it out asks for
    per-entity series instead of their sum.

    Args:
        entity: ``(group, title_or_None)`` as ``evcc_entity_parts`` returns it.
        start, end: timezone-aware bounds; sent as RFC3339 UTC.
        aggregate: EVCC bucket size. ``15m`` is its native slot.
    """
    group, title = entity
    params = {
        "from": start.astimezone(timezone.utc).isoformat(),
        "to": end.astimezone(timezone.utc).isoformat(),
        "aggregate": aggregate,
        # Narrows the query in EVCC instead of pulling every meter and
        # discarding most of it.
        "group": group,
    }
    if title:
        params["title"] = title
    else:
        params["grouped"] = "true"
    return params


class Connection(namedtuple("Connection", "src url access_token ssl_ignore")):
    """A resolved connection to one data source.

    The four things every reader needs and nothing more: which protocol
    answers, where, with what credential, and whether a self-signed certificate
    is acceptable.

    Trailing slashes are trimmed here rather than at each endpoint. A configured
    ``http://host/`` used to be joined into ``http://host//api/history/period/...``,
    and a doubled slash is a path Home Assistant does not route - so every
    history fetch came back 404 while the config UI's Test button, which reads
    through ``state_source`` and trims, reported the very same entity as
    working. Normalizing where the connection is built means a new endpoint
    cannot reintroduce that by forgetting.
    """

    __slots__ = ()

    def __new__(cls, src, url, access_token="", ssl_ignore=False):
        return super().__new__(
            cls, src, str(url or "").strip().rstrip("/"), access_token, ssl_ignore
        )


# The undotted keys of EVCC's state document that EOS Connect reads or fills in:
# ``pvEnergy`` is the PV auto-scaling counter the merger sets, ``pvPower`` and
# ``homePower`` are what state_source reads for ``group:pv`` and ``group:home``.
# An openHAB item name is undotted too, so beside an openHAB connection these are
# the only undotted names EVCC keeps; see is_openhab_item_name.
_EVCC_UNDOTTED_STATE_KEYS = frozenset({"pvEnergy", "pvPower", "homePower"})


def is_openhab_item_name(name) -> bool:
    """Whether *name*, on an EVCC site with openHAB beside it, is an openHAB item.

    openHAB item names are letters, digits and underscores - never a dot, never
    a colon - so a dotted name is EVCC's or Home Assistant's and a colon makes
    it an EVCC reference. What is left is undotted, and EVCC's own undotted keys
    look exactly the same: those listed in ``_EVCC_UNDOTTED_STATE_KEYS`` stay
    with EVCC, every other one is an item. A key EVCC has but the list lacks
    goes to openHAB then, and its Test says openHAB has no such item - visible,
    not silent.
    """
    if not name or not isinstance(name, str):
        return False
    stripped = name.strip()
    return (
        bool(stripped)
        and "." not in stripped
        and ":" not in stripped
        and stripped not in _EVCC_UNDOTTED_STATE_KEYS
    )


def evcc_serves_live(name) -> bool:
    """Whether EVCC itself answers *name* in a live read.

    Either shape works live: a series it meters, or a key in its state
    document. Both are EVCC's; only a Home Assistant entity id is not.
    """
    return is_evcc_reference(name) or is_evcc_state_key(name)


def connection_for(name, primary, supplementary, evcc_serves=evcc_serves_live):
    """The connection that can answer *name*, or None if neither can.

    One data source answers everything it is asked - except EVCC, which answers
    only what it meters. An appliance EVCC does not know still has a Home
    Assistant entity behind it, and that entity is readable: just not there. So
    on an EVCC source the *name* decides; everywhere else there is one
    connection and nothing to decide.

    This is the rule itself, held in one place because it had been written four
    times and the copies disagreed - one knew about live state keys and one did
    not, one required the supplementary URL and one did not, and the config UI's
    Test button once probed a host nothing read from.

    With openHAB as the second connection the shape alone cannot decide an
    undotted name - ``pvEnergy`` and ``Heatpump_Power`` look alike - so
    ``is_openhab_item_name`` does, before EVCC is asked.

    Args:
        name: The entity as configured - an EVCC reference, a live state key, a
            Home Assistant entity id or an openHAB item name.
        primary: The configured data source connection.
        supplementary: The second connection, or None when none is configured.
        evcc_serves: Which names EVCC answers in this context. Live reads take
            the default; a history fetch passes ``is_evcc_reference``, because
            a state key has no history series behind it.
    """
    if getattr(primary, "src", "") != "evcc":
        return primary
    if getattr(supplementary, "src", "") == "openhab" and is_openhab_item_name(name):
        return supplementary
    if evcc_serves(name):
        return primary
    return supplementary


def ha_entity_connection(primary, supplementary):
    """The connection that answers plain Home Assistant entity ids.

    The config UI's "use the central data source" mode addresses entities by
    ``sensor.``-style id and reads them from ``/api/states/<id>`` - the one
    shape EVCC never serves, whatever the id says. So the question is not which
    name was configured but which connection speaks that protocol at all, and
    the answer is the supplementary one on an EVCC site.

    Decided on the source rather than by asking ``connection_for`` about a
    made-up ``sensor.`` name: that kept this answer hostage to how generous the
    entity-id shape test happened to be.
    """
    if getattr(primary, "src", "") == "evcc":
        return supplementary
    return primary


def connections_from_section(section):
    """The primary and supplementary connections a merged section carries.

    ``load`` and ``battery`` both arrive in this shape - the merge resolves the
    ``data_source`` section into them and emits none of its own.

    A supplementary type with no URL behind it is treated as absent. It cannot
    answer anything, and saying so lets the caller report "configure one"
    instead of issuing a request against an empty host.

    Returns:
        ``(primary, supplementary_or_None)``.
    """
    section = section or {}

    def text(key):
        return str(section.get(key, "") or "").strip()

    primary = Connection(
        text("source"),
        text("url"),
        text("access_token"),
        bool(section.get("ssl_ignore", False)),
    )
    supp_src = text("supplementary_type")
    supp_url = text("supplementary_url")
    supplementary = (
        Connection(
            supp_src,
            supp_url,
            text("supplementary_access_token"),
            bool(section.get("supplementary_ssl_ignore", False)),
        )
        if supp_src in ("homeassistant", "openhab") and supp_url
        else None
    )
    return primary, supplementary
