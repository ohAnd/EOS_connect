"""
REST API Blueprint — Flask Blueprint with all configuration endpoints.

Prefix: ``/api/config``

All routes are registered via a Flask Blueprint so that the main app
only needs one line: ``app.register_blueprint(config_bp)``.
"""

import json
import logging
import os
import re
from typing import Optional
from flask import Blueprint, jsonify, request as flask_request, Response

from .hot_reload import _coerce_bool
from .migration import _flatten_config
from .schema import (
    DATA_SOURCE_REQUIRED_SENSORS,
    LEGACY_SENSOR_PLACEHOLDERS,
    LIST_SECTIONS,
    LOCATION_BASED_PV_SOURCES,
    MANAGED_LOAD_COVER_TYPES,
    REMOTE_DATA_SOURCE_TYPES,
)
from .entity_probe import probe_entity
from .merger import DERIVED_SECRET_KEYS, central_connections

try:  # running from src/ as a script — src/ is on sys.path
    from interfaces.evcc_entities import (
        connection_for,
        ha_entity_connection,
    )
except ImportError:  # imported as src.config_web (tests)
    from ..interfaces.evcc_entities import (
        connection_for,
        ha_entity_connection,
    )
try:  # running from src/ - src/ is on sys.path
    from interfaces.ha_services import service_calls_error
    from loads.actions import setpoint_steps_error
    from loads.modulation import validate_modulation_text
    from loads.power_curve import validate_power_curve_text
except ImportError:  # imported as src.config_web (tests)
    from ..interfaces.ha_services import service_calls_error
    from ..loads.actions import setpoint_steps_error
    from ..loads.modulation import validate_modulation_text
    from ..loads.power_curve import validate_power_curve_text
from .timeseries_probe import probe

try:  # running from src/ as a script — src/ is on sys.path
    from loads.presets import presets_as_json
except ImportError:  # imported as src.config_web (tests)
    from ..loads.presets import presets_as_json

try:  # running from src/ as a script — src/ is on sys.path
    from restart import RESTART
except ImportError:  # imported as src.config_web (tests)
    from ..restart import RESTART

logger = logging.getLogger("__main__")

config_bp = Blueprint("config", __name__, url_prefix="/api/config")

# Top-level keys a full backup file uses for non-setting data.  They sit alongside the
# settings rather than in a nested envelope so that an older build, which resolves every
# top-level key against the schema and skips what it does not know, still restores the
# settings instead of silently importing nothing.  Listed here so the settings importer
# can tell "not a setting" apart from "unknown key".
_DATASET_KEYS = ("pv_yield_history",)

# These are set by ConfigWebModule.start() before any request is served
_store = None
_schema = None
_module = None  # back-reference to ConfigWebModule for get_config()


def init_api(store, schema, module):
    """Wire the store, schema, and module references into the blueprint."""
    global _store, _schema, _module  # pylint: disable=global-statement
    _store = store
    _schema = schema
    _module = module


# ------------------------------------------------------------------
# Schema
# ------------------------------------------------------------------


@config_bp.route("/schema", methods=["GET"])
def get_schema():
    """Return the full config schema as JSON, including section metadata and descriptions."""
    # Get current config to resolve dynamic descriptions
    current_config = _module.get_config()
    # Flatten config to dot-notation for description resolution
    flat_config = _flatten_config(current_config)

    sections_dict = _schema.section_meta()

    # Build fields with resolved descriptions and description_map for frontend
    fields = []
    for f in _schema.all_fields():
        resolved_desc = _schema.get_resolved_description(f.key, flat_config)
        field_obj = {
            "key": f.key,
            "type": f.field_type,
            "default": f.default,
            "section": f.section,
            "level": f.level,
            "description": resolved_desc,
            "labels": f.labels,
            "help_url": f.help_url,
            "validation": f.validation,
            "depends_on": f.depends_on,
            "hot_reload": f.hot_reload,
            "display_group": f.display_group,
        }
        # Anchors a "Test connection" panel in the UI; absent on ordinary fields.
        if f.timeseries_domain:
            field_obj["timeseries_domain"] = f.timeseries_domain
        # Include description_map for fields that have dynamic descriptions
        if f.description_map:
            field_obj["description_map"] = f.description_map
        # A note about the setup around the field; see FieldDef.notice_when.
        if f.notice_when:
            field_obj["notice_when"] = f.notice_when
        fields.append(field_obj)

    data = {
        "fields": fields,
        "sections": sections_dict,
        "section_order": list(sections_dict.keys()),  # Explicit order as array
        # Which PV sources need a pv_forecast installation. The frontend decides on
        # this in two places and used to keep its own copies, which drifted — one of
        # them listed "default" and the other did not, so the wizard rendered the
        # installation fields for a source it then refused to save them for.
        "location_based_pv_sources": list(LOCATION_BASED_PV_SOURCES),
        # What each managed-load type starts from. A field's default is the pool's -
        # one FieldDef serves every heated store - so without these the form seeded a
        # sauna with 28 C and a house with a pool's volume, and saved them.
        "managed_load_presets": presets_as_json(),
    }
    # Use json.dumps with sort_keys=False to preserve SECTION_META insertion order
    response = Response(
        json.dumps(data, sort_keys=False, ensure_ascii=False),
        mimetype="application/json",
    )
    return response


# ------------------------------------------------------------------
# Read config
# ------------------------------------------------------------------


@config_bp.route("/", methods=["GET"])
def get_config():
    """Return all current config values (passwords masked)."""
    config = _module.get_config()
    masked = _mask_passwords(config)
    return jsonify(masked)


@config_bp.route("/section/<section>", methods=["GET"])
def get_section(section):
    """Return config values for a single section."""
    valid_sections = _schema.sections()
    if section not in valid_sections:
        return jsonify({"error": f"Unknown section: {section}"}), 404

    config = _module.get_config()
    if section == "system":
        # System keys are top-level
        system_fields = _schema.get_section("system")
        result = {}
        for f in system_fields:
            result[f.key] = config.get(f.key, f.default)
        return jsonify(_mask_passwords_flat(result))

    if section in LIST_SECTIONS:
        # A list section holds one dict per entry, not a flat group of keys. Masking it
        # as a dict raised a 500 - which `pv_forecast` has done since it was added,
        # because nothing reads this route for it: the settings UI works from
        # ``GET /api/config``.
        entries = config.get(section, [])
        if not isinstance(entries, list):
            entries = []
        return jsonify(
            [
                _mask_passwords_flat(entry, section=section)
                for entry in entries
                if isinstance(entry, dict)
            ]
        )

    section_data = config.get(section, {})
    return jsonify(_mask_passwords_flat(section_data, section=section))


# ------------------------------------------------------------------
# Update config
# ------------------------------------------------------------------


def _classify_updates(data):
    """
    Coerce an incoming save and sort its keys into restart-required and hot-reloadable.

    Keys with no schema definition are dropped, which is what makes a payload carrying
    UI state safe to post.
    """
    updates = {}
    changed_keys = []
    restart_required = []
    hot_reloaded = []

    for key, value in data.items():
        field_def = _resolve_schema_key(key)
        if field_def is None:
            continue

        updates[key] = _coerce_value(field_def, value)
        changed_keys.append(key)

        if "restart_required" in field_def.labels:
            restart_required.append(key)
        elif field_def.hot_reload:
            hot_reloaded.append(key)

    return updates, changed_keys, restart_required, hot_reloaded


# Meta key on a save, carrying the new length of each list section the caller edited.
# Keys beginning with an underscore are already the convention for request metadata
# rather than configuration (see ``_restart_pending`` and ``_stale_keys``).
LIST_LENGTH_KEY = "_list_lengths"


def _prune_list_entries(lengths):
    """
    Drop the rows of list entries the caller no longer has.

    The store is a flat key/value table and a save only ever upserted, so a removed
    entry had nowhere to be expressed: the client deleted its keys locally, sent only
    what remained, and the row survived. Removing the last installation therefore
    reported "no changes to save", and removing an earlier one re-indexed the
    survivors over the top while the highest index stayed behind - the list kept its
    length and its final entry became a duplicate of its neighbour.

    Declared rather than inferred. Treating any request carrying ``pv_forecast.*`` as
    the whole truth would let a one-field PATCH from a script delete every other
    entry; a caller that means to shorten the list says how long it now is.

    Returns the keys deleted.
    """
    removed = []
    if not isinstance(lengths, dict):
        return removed
    for section, length in lengths.items():
        if section not in LIST_SECTIONS:
            continue
        try:
            keep = max(0, int(length))
        except (TypeError, ValueError):
            continue
        pattern = re.compile(rf"^{re.escape(section)}\.(\d+)\.")
        for key in list(_store.get_all().keys()):
            match = pattern.match(key)
            if match and int(match.group(1)) >= keep:
                _store.delete(key)
                removed.append(key)
    return removed


def _notify_changes(before, updates):
    """Fire the hot-reload callbacks for the values that actually changed."""
    notify = getattr(_module, "notify_config_changed", None)
    for key, value in updates.items():
        old_value = before.get(key)
        if old_value == value:
            continue
        if notify is not None:
            notify(key, old_value, value)


@config_bp.route("/", methods=["PUT"])
def update_config():
    """
    Partial update — accepts a flat dict of dot-notation keys + values.

    Example body: ``{"price.feed_in_price": 0.08, "battery.min_soc_percentage": 10}``

    Returns:
    - If validation errors: status 422 with "errors"
    - If unmet *blocking* dependencies: status 200 with ``success: false`` and
      "unmet_dependencies"; nothing is written
    - If success: status 200 with "updated", "restart_required", "hot_reloaded", and
      "warnings" — advisory dependencies describing a configuration that saved fine
      but will run degraded
    """
    data = flask_request.get_json(silent=True)
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    # Metadata, not configuration: pulled out before validation so it cannot be
    # mistaken for an unknown key.
    list_lengths = data.pop(LIST_LENGTH_KEY, None)

    # Validate values
    errors = _validate_updates(data)
    if errors:
        return jsonify({"errors": errors}), 422

    # Check for timeseries configuration changes and run pre-flight validation if needed
    preflight_errors = _check_timeseries_preflight(data)
    if preflight_errors:
        return jsonify({"errors": preflight_errors}), 422

    # Validate price array configurations (fixed_24h_array format and counts)
    array_errors = _validate_price_arrays(data)
    if array_errors:
        return jsonify({"errors": array_errors}), 422

    # Cross-field dependencies are checked before anything is written. They used to be
    # checked afterwards, so a request refused with success:false had already stored
    # every value in it — the caller was told the save did not happen while the database
    # said otherwise. _check_dependencies reads the incoming values in preference to the
    # stored ones, so it sees the same picture either way.
    # Only the blocking ones refuse the write. Advisory entries describe a
    # configuration that runs in a degraded mode worth mentioning, and ride along with
    # the successful response instead.
    unmet_deps = _check_dependencies(data)
    blocking_deps = [d for d in unmet_deps if d.get("blocking", True)]
    advisories = [d for d in unmet_deps if not d.get("blocking", True)]
    if blocking_deps:
        return (
            jsonify(
                {
                    "success": False,
                    "unmet_dependencies": blocking_deps,
                    "message": "Cannot save: required dependencies not configured",
                }
            ),
            200,
        )

    before = _store.get_all()
    updates, changed_keys, restart_required, hot_reloaded = _classify_updates(data)

    # Write, rebuild, *then* notify - in that order, and the order is the whole point.
    #
    # ``ConfigStore.set`` fires the change callbacks the moment each row lands, and this
    # handler used to rebuild the merged config afterwards. ``get_config()`` serves a
    # cached dict, so any hot-reload handler that reads it rather than taking the value
    # from its callback argument was handed the values it was replacing. Managed loads
    # are exactly such a handler - deliberately, so it cannot drift out of step with
    # fields added later - so every one of their live-editable settings quietly needed a
    # restart: a price cap saved as "no cap" kept capping at the old figure.
    #
    # ``set_batch`` skips the callbacks and commits once, which also makes a multi-key
    # save all-or-nothing instead of partially applied. The import path has done it this
    # way all along; this is the same sequence.
    if updates:
        _store.set_batch(updates)
    # Before the rebuild, so the merged config is built from the shortened list rather
    # than from one the caller has already discarded.
    pruned = _prune_list_entries(list_lengths)
    _module.rebuild_config()

    _notify_changes(before, updates)
    if pruned:
        logger.info(
            "[CONFIG] removed %d stored key(s) for entries the caller dropped",
            len(pruned),
        )

    # Persist restart-required fields for banner across reloads
    if restart_required:
        existing = _store.get("_restart_pending", []) or []
        merged = list(set(existing + restart_required))
        _store.set("_restart_pending", merged)

    return jsonify(
        {
            "success": True,
            "updated": changed_keys,
            "restart_required": restart_required,
            "hot_reloaded": hot_reloaded,
            "removed": pruned,
            "warnings": advisories,
        }
    )


# ------------------------------------------------------------------
# Validate
# ------------------------------------------------------------------


@config_bp.route("/validate", methods=["POST"])
def validate_config():
    """Validate values without saving. Returns errors if any."""
    data = flask_request.get_json(silent=True)
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    errors = _validate_updates(data)
    if errors:
        return jsonify({"valid": False, "errors": errors}), 422
    return jsonify({"valid": True, "errors": []})


# ------------------------------------------------------------------
# Restart-required status
# ------------------------------------------------------------------


@config_bp.route("/restart-required", methods=["GET"])
def get_restart_required():
    """Return list of fields that have been changed and require a restart."""
    fields = _store.get("_restart_pending", []) or []
    return jsonify({"fields": fields})


@config_bp.route("/restart", methods=["POST"])
def restart_application():
    """
    Restart EOS Connect in place.

    Deliberately on this blueprint rather than on the application's own routes:
    ``config_bp`` is registered on the boot server too, so the restart is
    reachable while a slow start is still running and while the application sits
    in rescue mode after a failed one.  That is what closes the loop on #349 —
    correct the setting that broke the start, press restart, come back up.

    Answers immediately and tears down afterwards.  The response has to reach
    the browser over a socket the teardown is about to close, so the ordering is
    not a detail.

    Pressed while the application is still starting, the restart is honoured as
    soon as that start finishes rather than interrupting it halfway: the main
    thread is building the interfaces at that point, and tearing down a
    half-constructed application is not something worth getting right.
    """
    body = flask_request.get_json(silent=True) or {}
    reason = str(body.get("reason") or "requested from the web interface")[:200]

    if not RESTART.request(reason=reason, source="web interface"):
        return (
            jsonify(
                {
                    "status": "already_restarting",
                    "error": "A restart is already under way.",
                }
            ),
            409,
        )

    return (
        jsonify(
            {
                "status": "restarting",
                "pid": os.getpid(),
                # The page polls this to tell "it is coming back" from "it never
                # went away": the route only exists while a start is in progress.
                "poll": "/api/boot/status",
            }
        ),
        202,
    )


# ------------------------------------------------------------------
# Export / Import
# ------------------------------------------------------------------


def export_settings_dict() -> dict:
    """
    Every stored setting worth writing to a backup file, flat and dot-notated.

    Excludes internal keys (prefixed with ``_``) and raw array keys that are redundant
    with their indexed children (the ``pv_forecast`` list is already present as
    ``pv_forecast.0.azimuth`` and friends).  Shared with ``/api/backup`` so both files
    carry exactly the same settings, and so replace mode can be the precise inverse of
    what this writes.
    """
    return {
        k: v
        for k, v in _store.export_dict().items()
        if not k.startswith("_") and _resolve_schema_key(k) is not None
    }


@config_bp.route("/export", methods=["GET"])
def export_config():
    """Export current config as a flat JSON dict (for backup)."""
    return jsonify(export_settings_dict())


@config_bp.route("/resolved", methods=["GET"])
def resolved_config():
    """Values the merge derives rather than stores (EVCC data source only).

    Separate from ``/export`` on purpose: that one is the store, and doubles as
    the backup payload. A derived value written into a backup comes back as a
    user setting on restore and stops being derived.
    """
    return jsonify(_module.resolved_values())


@config_bp.route("/resolved", methods=["POST"])
def resolve_pending_config():
    """The same answer, for a configuration that has not been saved yet.

    The settings page edits a saved installation, so GET suffices there. The
    setup wizard holds every answer until one final save: ask before that and
    the store still describes the previous installation, so a field the wizard
    should present as "EVCC provides this" looks unmanaged, and one it should
    keep asking for looks managed.

    Which of the two it is cannot be decided in the frontend. EVCC reports a
    battery's SoC limits through a capability not every integration
    implements - it is a fact about the site, readable only from the address
    the user has just typed. So the question goes where the rule already
    lives, rather than being reimplemented next to the caller.

    Body: flat dot-keyed values, coerced through the schema and otherwise
    treated exactly as a save would treat them - except that nothing is saved.
    """
    data = flask_request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "expected an object of setting values"}), 400

    pending = {}
    for key, value in data.items():
        field_def = _resolve_schema_key(key)
        if field_def is None:
            # Unknown keys are dropped rather than refused, the way a save
            # drops them: a frontend may carry UI state alongside the answers.
            continue
        pending[key] = _coerce_value(field_def, value)

    return jsonify(_module.resolve_pending(pending))


@config_bp.route("/import", methods=["POST"])
def import_config():
    """Import a flat JSON dict of settings (from backup).

    Config-scoped: any non-setting payload a full backup carries (e.g.
    ``pv_yield_history``) is reported back but not restored here — that is what
    ``/api/backup/import`` is for.
    """
    data = flask_request.get_json(silent=True)
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    result = apply_settings(data, mode="merge")
    result["ignored_datasets"] = [k for k in _DATASET_KEYS if k in data]
    return jsonify(result)


def _classify_settings(data: dict) -> tuple[dict, list[dict], int]:
    """
    Split an incoming payload into writable values, rejects and unknown keys.

    A single out-of-range value in an old backup must not abort the restore, so
    offenders are reported and skipped individually rather than failing the request.

    Returns ``(valid_data, invalid, skipped)``.
    """
    valid_data = {}
    invalid = []
    skipped = 0
    for key, value in data.items():
        # Internal bookkeeping keys and file metadata are not settings, and are not
        # "unknown keys" either — counting them as skipped makes re-importing your own
        # export look like it lost something.
        if key.startswith("_") or key in _DATASET_KEYS:
            continue
        field_def = _resolve_schema_key(key)
        if field_def is None:
            skipped += 1
            continue
        err = _validate_single(field_def, value)
        if err:
            invalid.append({"key": key, "error": err})
            continue
        try:
            valid_data[key] = _coerce_value(field_def, value)
        except (TypeError, ValueError) as exc:
            logger.warning("[ConfigWeb] Rejected imported value for '%s': %s", key, exc)
            invalid.append({"key": key, "error": _type_error_message(field_def)})
    return valid_data, invalid, skipped


def plan_settings(data: dict, mode: str = "merge") -> dict:
    """
    Report what ``apply_settings`` would do, without touching the store.

    Restoring a whole install is not something to discover the consequences of
    afterwards, so the restore dialog previews this first — above all the list of
    settings replace mode would remove.  Shares its classification with the real thing
    so the preview and the write cannot disagree.
    """
    before = _store.get_all()
    valid_data, invalid, skipped = _classify_settings(data)
    removed = _stale_keys(before, valid_data) if mode == "replace" else []
    changed = [k for k, v in valid_data.items() if k not in before or before[k] != v]

    restart_required = []
    hot_reloaded = []
    for key in changed + removed:
        field_def = _resolve_schema_key(key)
        if field_def is None:
            continue
        if "restart_required" in field_def.labels:
            restart_required.append(key)
        elif field_def.hot_reload:
            hot_reloaded.append(key)

    return {
        "imported": len(valid_data),
        "changed": len(changed),
        "removed": removed,
        "skipped": skipped,
        "invalid": invalid,
        "restart_required": restart_required,
        "hot_reloaded": hot_reloaded,
        "warnings": _check_dependencies(valid_data) if valid_data else [],
    }


def apply_settings(data: dict, mode: str = "merge") -> dict:
    """
    Write a flat dict of settings to the store the same way a normal save does.

    ``ConfigStore.import_dict`` writes SQL directly, which skips validation, the
    hot-reload callbacks and the restart-required bookkeeping that ``PUT /api/config/``
    performs.  An import that bypasses those leaves the database updated while the
    running interfaces keep their old values, with no restart banner to say so.  Both
    import endpoints go through here instead.

    Args:
        data: Flat dot-notation key/value pairs.  Unknown and ``_``-prefixed keys are
            ignored; a whole-backup payload can be passed unfiltered.
        mode: ``"merge"`` keeps settings absent from *data*.  ``"replace"`` removes
            them, so the stored config ends up matching the file exactly.

    Returns:
        Counts and per-key detail: ``imported``, ``removed``, ``skipped``, ``invalid``,
        ``restart_required``, ``hot_reloaded``, ``warnings``.
    """
    before = _store.get_all()
    valid_data, invalid, skipped = _classify_settings(data)

    removed = _remove_stale_keys(before, valid_data) if mode == "replace" else []

    count = _store.set_batch(valid_data) if valid_data else 0
    _module.rebuild_config()

    restart_required, hot_reloaded, changed = _replay_changes(
        before, valid_data, removed
    )

    # Persist restart-required fields so the banner survives a page reload, matching
    # what update_config() does after a normal save.
    if restart_required:
        existing = _store.get("_restart_pending", []) or []
        _store.set("_restart_pending", list(set(existing + restart_required)))

    # Reported, never blocking: a restore is applied as a whole, and refusing it
    # because one cross-field dependency is unmet would leave the user with nothing.
    warnings = _check_dependencies(valid_data) if valid_data else []

    logger.info(
        "[ConfigWeb] Imported %d setting(s), removed %d, skipped %d, invalid %d (mode=%s)",
        count,
        len(removed),
        skipped,
        len(invalid),
        mode,
    )

    return {
        "imported": count,
        "changed": changed,
        "removed": removed,
        "skipped": skipped,
        "invalid": invalid,
        "restart_required": restart_required,
        "hot_reloaded": hot_reloaded,
        "warnings": warnings,
    }


def _stale_keys(before: dict, valid_data: dict) -> list[str]:
    """
    Stored settings that the imported file does not contain.

    Only keys ``export_config()`` would have written are eligible, which makes replace
    the exact inverse of export.  Two kinds of key are therefore left alone:

    - ``_``-prefixed internals.  Wiping ``_wizard_completed`` would pop the setup
      wizard after every restore, and ``_restart_pending`` carries the banner state.
    - Keys with no schema definition, such as the raw ``pv_forecast`` list kept as a
      migration fallback by the merger.  The indexed ``pv_forecast.0.*`` keys take
      precedence over it, so it is inert rather than stale.
    """
    return [
        key
        for key in before
        if not key.startswith("_")
        and key not in valid_data
        and _resolve_schema_key(key) is not None
    ]


def _remove_stale_keys(before: dict, valid_data: dict) -> list[str]:
    """Delete the stale keys and return them."""
    stale = _stale_keys(before, valid_data)
    for key in stale:
        _store.delete(key)
    return stale


def _replay_changes(
    before: dict, valid_data: dict, removed: list[str]
) -> tuple[list[str], list[str], int]:
    """
    Fire hot-reload callbacks for everything the import actually changed.

    ``set_batch()`` and ``delete()`` skip the store's own change callbacks so the write
    stays a single transaction; without this replay the restored values would never
    reach the running interfaces.  Returns the keys needing a restart, those applied
    live — classified exactly as ``update_config()`` does — and how many values changed
    in total.
    """
    changes = [
        (key, before.get(key), value)
        for key, value in valid_data.items()
        if key not in before or before[key] != value
    ]
    # A removed key falls back to its schema default, which is the value the interfaces
    # now need to see.
    for key in removed:
        field_def = _resolve_schema_key(key)
        changes.append((key, before.get(key), field_def.default if field_def else None))

    restart_required = []
    hot_reloaded = []
    notify = getattr(_module, "notify_config_changed", None)
    for key, old_value, new_value in changes:
        field_def = _resolve_schema_key(key)
        if field_def is not None:
            if "restart_required" in field_def.labels:
                restart_required.append(key)
            elif field_def.hot_reload:
                hot_reloaded.append(key)
        if notify is not None:
            notify(key, old_value, new_value)

    return restart_required, hot_reloaded, len(changes)


# ------------------------------------------------------------------
# Wizard status
# ------------------------------------------------------------------


@config_bp.route("/wizard-status", methods=["GET"])
def wizard_status():
    """Return wizard completion state."""
    completed = _store.get("_wizard_completed", False)
    migrated = _store.get("_migrated_from_yaml", False)
    return jsonify(
        {
            "pending": not completed and not migrated,
            "completed": bool(completed),
            "migrated": bool(migrated),
        }
    )


@config_bp.route("/wizard-complete", methods=["POST"])
def wizard_complete():
    """Mark the wizard as completed."""
    _store.set("_wizard_completed", True)
    return jsonify({"completed": True})


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def _resolve_schema_key(key: str):
    """Resolve a key to its schema definition, handling PV array indexed keys.

    PV forecast keys are stored as ``pv_forecast.0.name``, ``pv_forecast.1.azimuth``,
    etc., but the schema defines them as ``pv_forecast.name``, ``pv_forecast.azimuth``.
    """
    field_def = _schema.get(key)
    if field_def is not None:
        return field_def
    # Try stripping array index: pv_forecast.0.name → pv_forecast.name
    m = re.match(r"^(\w+)\.\d+\.(.+)$", key)
    if m:
        template_key = f"{m.group(1)}.{m.group(2)}"
        return _schema.get(template_key)
    return None


# The URL the schema ships as a hint. It is not a configured EVCC instance, so every
# check that requires one has to reject it.
_EVCC_PLACEHOLDER_URL = "http://yourEVCCserver:7070"


def _evcc_url_unconfigured(url) -> bool:
    """Whether *url* is empty, blank, or still the schema's placeholder."""
    if not url or not isinstance(url, str):
        return True
    stripped = url.strip()
    return not stripped or stripped == _EVCC_PLACEHOLDER_URL


def _sensor_unconfigured(value) -> bool:
    """Whether *value* is empty, blank, or still one of the schema's old placeholders."""
    if not value or not isinstance(value, str):
        return True
    stripped = value.strip()
    return not stripped or stripped in LEGACY_SENSOR_PLACEHOLDERS


def _pending_pv_installation_count(data: dict, current_config: dict) -> int:
    """
    How many PV installations there will be once *data* is applied.

    Installations are stored as indexed keys (``pv_forecast.0.lat``) and only become a
    list once the merger rebuilds the config. This counts them without that rebuild, so
    the dependency check can run before anything is written rather than after.

    Indices from the request and from the store are unioned: a partial update that only
    touches installation 0 must not read as "there is one installation" when the store
    already holds two.
    """

    def _indices(keys):
        found = set()
        for key in keys:
            parts = key.split(".")
            if len(parts) >= 3 and parts[0] == "pv_forecast" and parts[1].isdigit():
                found.add(parts[1])
        return found

    indexed = _indices(data) | _indices(_store.get_all())
    if indexed:
        return len(indexed)

    # A whole list can also arrive under the bare key, and the merged config always
    # exposes one.
    listed = (
        data["pv_forecast"]
        if "pv_forecast" in data
        else current_config.get("pv_forecast")
    )
    return len(listed or [])


def _get_managed_loads_entries(data: dict, current_config: dict) -> list[dict]:
    """
    Extract managed_loads entries from incoming data and current config.

    Returns a list of dicts, one per managed load entry, merging incoming changes
    with stored values so the dependency check sees the full picture.
    """
    entries = []

    # Collect indices from both data and current config
    indices = set()
    for key in data:
        parts = key.split(".")
        if len(parts) >= 3 and parts[0] == "managed_loads" and parts[1].isdigit():
            indices.add(int(parts[1]))

    current_loads = current_config.get("managed_loads", [])
    if isinstance(current_loads, list):
        for idx in range(len(current_loads)):
            indices.add(idx)

    # Build merged entries
    for idx in sorted(indices):
        entry = {}

        # Start with current config value if it exists
        if isinstance(current_loads, list) and idx < len(current_loads):
            entry.update(current_loads[idx])

        # Override with incoming data
        for key in data:
            parts = key.split(".")
            if len(parts) == 3 and parts[0] == "managed_loads" and parts[1] == str(idx):
                entry[parts[2]] = data[key]

        if entry:
            entries.append(entry)

    return entries


def _check_dependencies(data: dict) -> list[dict]:
    """
    Cross-field dependencies that *this request* would leave unsatisfied.

    Each check is gated on the request actually touching one of the fields involved.
    Judging the whole resulting config instead would refuse an unrelated save whenever
    the stored configuration was already incomplete — and a fresh install always is,
    because the default PV source is location-based and has no installations yet. That
    made every single save through this endpoint impossible until the PV step was done,
    in whatever order the user happened to work.

    Each entry is ``{"field", "reason", "requires", "blocking"}``. ``blocking`` false
    means "save it, but tell the user" — a configuration that runs, in a degraded mode
    they should know about, rather than one that cannot be written.
    """
    dependencies = []
    current_config = _module.get_config()

    def get_value(key):
        """The value this request would end up with: its own, else what is stored."""
        if key in data:
            return data[key]
        parts = key.split(".")
        val = current_config
        for part in parts:
            if isinstance(val, dict):
                val = val.get(part)
            else:
                return None
        return val

    def touches(*keys):
        """Whether the request sets any of *keys* — including indexed pv_forecast and managed_loads."""
        for key in keys:
            if key in data:
                return True
            # Special handling for list-based sections that use indexed keys
            if key == "pv_forecast" and any(k.startswith("pv_forecast.") for k in data):
                return True
            if key == "managed_loads" and any(
                k.startswith("managed_loads.") for k in data
            ):
                return True
        return False

    # EVCC is the data source for three different things, and each needs a real URL.
    # The placeholder counts as unconfigured for all of them — it used to pass for the
    # PV source only, so that one save went through and then failed at runtime.
    for field, label in (
        ("pv_forecast_source.source", "PV source"),
        ("inverter.type", "inverter controller"),
        ("price.source", "price source"),
        ("data_source.type", "data source"),
    ):
        if get_value(field) == "evcc" and touches(field, "evcc.url"):
            if _evcc_url_unconfigured(get_value("evcc.url")):
                dependencies.append(
                    {
                        "field": field,
                        "reason": f"EVCC selected as {label} but EVCC URL is not configured",
                        "requires": "evcc.url",
                        "blocking": True,
                    }
                )

    pv_source = get_value("pv_forecast_source.source")

    # Solcast and Victron identify the installation by id rather than coordinates.
    if pv_source in ("solcast", "victron") and touches(
        "pv_forecast_source.source", "pv_forecast_source.resource_id"
    ):
        resource_id = get_value("pv_forecast_source.resource_id")
        if not resource_id or (
            isinstance(resource_id, str) and not resource_id.strip()
        ):
            dependencies.append(
                {
                    "field": "pv_forecast_source.resource_id",
                    "reason": (
                        f"{pv_source.capitalize()} selected as PV source but "
                        "Resource ID/Installation ID is not configured"
                    ),
                    "requires": "pv_forecast_source.resource_id",
                    "blocking": True,
                }
            )

    # Location-based sources forecast from coordinates, so they need an installation.
    if pv_source in LOCATION_BASED_PV_SOURCES and touches(
        "pv_forecast_source.source", "pv_forecast"
    ):
        if _pending_pv_installation_count(data, current_config) == 0:
            dependencies.append(
                {
                    "field": "pv_forecast",
                    "reason": "Location-based PV source selected but no PV installations configured",
                    "requires": "pv_forecast.0.lat",  # Indicate at least one entry needed
                    "blocking": True,
                }
            )

    # A remote data source with nothing to read from it. Deliberately advisory: an
    # empty sensor is a *supported* state — the interfaces fall back to the built-in
    # profile — so refusing the write would be wrong on the merits. It would also
    # deadlock the user, because these sensor fields only become visible once
    # data_source.type is set to a remote source, which is the very save being judged.
    if get_value("data_source.type") in REMOTE_DATA_SOURCE_TYPES and touches(
        "data_source.type", "data_source.url", "data_source.access_token"
    ):
        for key, label in DATA_SOURCE_REQUIRED_SENSORS.items():
            # A key the request answers is an answer, whatever it says. The wizard
            # posts both sensors alongside data_source.type, and warning about one it
            # just set would be noise the user cannot act on.
            if key in data:
                continue
            if _sensor_unconfigured(get_value(key)):
                dependencies.append(
                    {
                        "field": key,
                        "reason": (
                            f"{get_value('data_source.type')} selected as data source, but "
                            f"the {label.lower()} sensor is not set — that data stays on "
                            f"the built-in fallback until you set it under Settings > {label}"
                        ),
                        "requires": key,
                        "blocking": False,
                    }
                )

    # Managed loads season validation: season fields only apply to pool_heatpump type
    if touches("managed_loads"):
        managed_loads = _get_managed_loads_entries(data, current_config)
        for idx, entry in enumerate(managed_loads):
            load_type = entry.get("type")
            season_start = entry.get("season_start", "")
            season_end = entry.get("season_end", "")

            # Only validate if this load has non-empty season values
            if (
                season_start or season_end
            ) and load_type not in MANAGED_LOAD_COVER_TYPES:
                dependencies.append(
                    {
                        "field": f"managed_loads.{idx}.season_start",
                        "reason": (
                            f"Load '{entry.get('name', f'#{idx}')}' (type: {load_type}) does not support seasons. "
                            "Seasons only apply to pool heatpump loads."
                        ),
                        "requires": f"managed_loads.{idx}.type",
                        "blocking": True,
                    }
                )

    return dependencies


# Config keys that make a timeseries probe worthwhile. Saving anything else must not
# trigger a network round-trip, so an unrelated setting change stays fast and cannot be
# blocked by a momentarily unreachable endpoint.
def _timeseries_keys(section, prefix):
    """The seven config keys a timeseries domain is wired through."""
    return {
        f"{section}.{prefix}{suffix}"
        for suffix in (
            "source",
            "data_url",
            "data_path",
            "data_token",
            "value_unit",
            "use_ha_central_data_source",
            "ha_sensor_name",
        )
    }


_TIMESERIES_PROBE_TRIGGERS = {
    "price": _timeseries_keys("price", ""),
    "pv": _timeseries_keys("pv_forecast_source", ""),
    "feed_in": _timeseries_keys("price", "feed_in_"),
}

# The shared data source only feeds a domain that opted into central mode, so it may
# only trigger that domain's probe. Listing it unconditionally would let an unreachable
# PV endpoint block an unrelated edit of the Home Assistant URL.
_CENTRAL_DATA_SOURCE_TRIGGERS = {"data_source.url", "data_source.access_token"}

# domain -> (section, key prefix within the section, default sensor, default unit).
# The feed-in fields live in the price section under a feed_in_ prefix, which is
# why the prefix is part of the spec rather than an assumption.
_TIMESERIES_DOMAIN_SECTIONS = {
    "price": ("price", "", "sensor.grid_prices", "EUR/kWh"),
    "pv": ("pv_forecast_source", "", "sensor.pv_forecast", "W"),
    "feed_in": ("price", "feed_in_", "sensor.feed_in_prices", "EUR/kWh"),
}


def _effective_value_getter(data: dict):
    """
    Build a resolver for "value after this update would be applied".

    Resolution order is update body → store → merged config. The store has to come
    before the merged config: ``merger._apply_central_ha_data_source`` overwrites
    ``<section>.data_url`` / ``data_token`` with values derived from the central data
    source, so reading the merged config would hand back a derived HA URL even for a
    request that is switching central mode off. The store still holds what the user
    actually entered. The merged config remains the last resort so schema defaults are
    picked up for keys never written.
    """
    current_config = _module.get_config()

    def get_value(key):
        if key in data:
            return data[key]
        store_val = _store.get(key)
        if store_val is not None:
            return store_val
        parts = key.split(".")
        val = current_config
        for part in parts:
            if isinstance(val, dict):
                val = val.get(part)
            else:
                return None
        return val

    return get_value


def _raw_value_getter(data: dict):
    """
    Resolve a key without consulting the merged config.

    ``merger._apply_central_ha_data_source`` overwrites ``<section>.data_url`` and
    ``data_token`` with values derived from the shared data source. For a request that
    turns central mode off, the merged config would therefore hand back the derived HA
    URL rather than the user's own — and the probe would happily green-light a config
    that 401s at runtime. Falling back to the schema default instead keeps this
    resolution honest for exactly those two keys.
    """

    def get_raw(key):
        if key in data:
            return data[key]
        store_val = _store.get(key)
        if store_val is not None:
            return store_val
        field_def = _schema.get(key)
        return field_def.default if field_def else None

    return get_raw


def _resolve_timeseries_config(domain: str, data: dict, get_value) -> dict:
    """
    Resolve the connection details a timeseries probe needs for one domain.

    Mirrors merger._apply_central_ha_data_source: in central mode the URL is built
    from the shared data_source plus the sensor entity, so the probe tests exactly
    what the interface will later fetch.
    """
    section, prefix, default_sensor, default_unit = _TIMESERIES_DOMAIN_SECTIONS[domain]
    base = f"{section}.{prefix}"
    get_raw = _raw_value_getter(data)

    def merger_style(key, default):
        """Default only on absence, as the merger's dict.get(key, default) does."""
        value = get_value(key)
        return default if value is None else value

    # Coerced, not truthiness-tested: pre-flight runs before _coerce_value, so a REST
    # client sending the string "false" would otherwise take the central-HA branch.
    # Resolved exactly as merger._apply_central_ha_data_source resolves it —
    # including the EVCC detour, the absence of rstrip and the empty-string
    # passthrough — so the probe can never pass on a URL the running interface
    # would fetch differently. It did exactly that once: the merger learnt to
    # send EVCC sites to the supplementary connection and this mirror was left
    # behind, so the Test button reported on an address nothing reads from.
    # (The duplication itself is the next commit.)
    central = _coerce_bool(get_value(f"{base}use_ha_central_data_source"))
    ds_url, ds_token = "", ""
    if central:
        conn = ha_entity_connection(*_central_connections(get_value))
        if conn is None:
            # The merger warns and moves on without touching the domain's own
            # fields, so central mode is effectively off here.
            central = False
        else:
            ds_url, ds_token = conn.url, conn.access_token

    if central:
        sensor = merger_style(f"{base}ha_sensor_name", default_sensor)
        data_url = f"{ds_url}/api/states/{sensor}" if ds_url else ""
        data_token = ds_token
        sensor_field = f"{base}ha_sensor_name"
        resource_label = sensor or f"{base}ha_sensor_name"
    else:
        data_url = get_raw(f"{base}data_url") or ""
        data_token = get_raw(f"{base}data_token") or ""
        sensor_field = f"{base}data_url"
        resource_label = data_url

    return {
        "data_url": data_url,
        "data_path": get_value(f"{base}data_path") or "attributes.data",
        "data_token": data_token,
        "value_unit": get_value(f"{base}value_unit") or default_unit,
        "sensor_field": sensor_field,
        "resource_label": resource_label,
    }


def _effective_time_frame_base(get_value) -> int:
    """
    The slot length the interfaces will actually run at.

    Mirrors the coercion in eos_connect.py: 15-minute slots are only honoured for the
    EVopt backends and otherwise fall back to hourly. Using the stored value verbatim
    would make the probe reject an hourly source for a system that in fact runs
    hourly.
    """
    try:
        time_frame_base = int(get_value("eos.time_frame") or 3600)
    except (TypeError, ValueError):
        return 3600

    if time_frame_base not in (900, 3600):
        return 3600
    if time_frame_base == 900 and get_value("eos.source") not in (
        "evopt",
        "local_evopt",
    ):
        return 3600
    return time_frame_base


def _installed_pv_power_w(config: dict) -> float:
    """Total configured array power, or 0 when no PV installations are defined."""
    total = 0.0
    for entry in config.get("pv_forecast") or []:
        if isinstance(entry, dict):
            try:
                total += float(entry.get("power", 0) or 0)
            except (TypeError, ValueError):
                continue
    return total


def _probe_timeseries_domain(domain: str, data: dict, get_value) -> dict:
    """Run the probe for one domain using the effective (post-update) config."""
    resolved = _resolve_timeseries_config(domain, data, get_value)
    config = _module.get_config() or {}
    time_zone = config.get("time_zone", "UTC")
    time_frame_base = _effective_time_frame_base(get_value)
    try:
        result = probe(
            domain,
            resolved["data_url"],
            resolved["data_path"],
            resolved["data_token"],
            resolved["value_unit"],
            time_zone,
            resource_label=resolved["resource_label"],
            time_frame_base=time_frame_base,
            installed_power_w=_installed_pv_power_w(config),
        )
    except Exception:  # pylint: disable=broad-exception-caught
        # The endpoint promises HTTP 200 with a finding in both directions, and
        # served errors must not carry exception text - that goes to the log.
        logger.exception("[CONFIG-API] timeseries probe failed unexpectedly")
        return {
            "ok": False,
            "error": (
                "The test failed unexpectedly - the EOS Connect log has the " "details."
            ),
        }
    # In central-HA mode the actionable field is the sensor name, not the derived URL.
    if not result.get("ok") and result.get("field", "").endswith(".data_url"):
        result["field"] = resolved["sensor_field"]
    return result


def _check_timeseries_preflight(data: dict) -> list[dict]:
    """
    Validate timeseries sources before saving.

    Covers price and PV, and both connection modes. Beyond reachability this also
    resolves the configured data_path and parses the payload, so a format or unit
    mistake is reported against the field that caused it instead of surfacing hours
    later as an implausible schedule. Warnings (e.g. an odd price level) never block
    the save — only hard failures do.
    """
    errors = []
    get_value = _effective_value_getter(data)

    for domain, (
        section,
        prefix,
        _sensor,
        _unit,
    ) in _TIMESERIES_DOMAIN_SECTIONS.items():
        if get_value(f"{section}.{prefix}source") != "timeseries":
            continue

        own_keys_touched = bool(_TIMESERIES_PROBE_TRIGGERS[domain] & data.keys())
        central_touched = bool(
            _CENTRAL_DATA_SOURCE_TRIGGERS & data.keys()
        ) and _coerce_bool(get_value(f"{section}.{prefix}use_ha_central_data_source"))
        if not (own_keys_touched or central_touched):
            continue

        result = _probe_timeseries_domain(domain, data, get_value)
        if result.get("ok"):
            continue

        if not own_keys_touched:
            # Only the shared data source changed. The user is not editing this
            # domain, so a failure here is collateral — a deleted PV sensor must not
            # make it impossible to rotate the Home Assistant token.
            logger.info(
                "[ConfigAPI] Timeseries pre-flight for the %s source failed while "
                "the shared data source changed: %s",
                domain,
                result.get("error"),
            )
            continue

        if result.get("transport"):
            # The endpoint did not answer at all. That is not necessarily a bad
            # configuration — it is also what a source being briefly down looks like,
            # and what switching `source` to timeseries before filling in the URL
            # looks like. Blocking the whole PUT on it would hold every other key in
            # the request hostage to a 10s timeout, so record it and let the save
            # proceed; the running interface reports it on the next cycle.
            logger.info(
                "[ConfigAPI] Timeseries pre-flight could not reach the %s source: %s",
                domain,
                result.get("error"),
            )
            continue

        if result.get("stale"):
            # The source answered and parsed, but its series does not reach the
            # optimization window. That is a data problem, not a configuration
            # one — the window is judged against local midnight TODAY, so an
            # untouched config that saved yesterday would start failing this
            # morning and the user could not edit their way out of it. The
            # tester still shows it red and the interface still falls back.
            logger.info(
                "[ConfigAPI] Timeseries pre-flight: the %s series misses the "
                "current window: %s",
                domain,
                result.get("error"),
            )
            continue

        errors.append(
            {
                # Fall back to the DOMAIN's own URL field, not the section's:
                # for feed-in that is price.feed_in_data_url, and reporting
                # against price.data_url pointed the user at the grid-price
                # field instead.
                "key": result.get("field", f"{section}.{prefix}data_url"),
                "error": result.get("error", "Timeseries check failed."),
            }
        )

    return errors


@config_bp.route("/test-timeseries", methods=["POST"])
def test_timeseries():
    """
    Probe a timeseries data source and report what it yields.

    Body: optional flat dot-notation keys (as for PUT /), so the UI can test values
    the user has typed but not yet saved. Anything absent falls back to the stored
    config. ``domain`` selects "price" (default), "pv" or "feed_in".

    Returns 200 with the probe result in both the success and the failure case — a
    source that does not answer is a finding, not a server error.
    """
    data = flask_request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    domain = data.pop("domain", "price")
    if domain not in _TIMESERIES_DOMAIN_SECTIONS:
        return (
            jsonify(
                {
                    "error": "domain must be one of: "
                    + ", ".join(sorted(_TIMESERIES_DOMAIN_SECTIONS))
                }
            ),
            400,
        )

    get_value = _effective_value_getter(data)
    return jsonify(_probe_timeseries_domain(domain, data, get_value)), 200


@config_bp.route("/test-entity", methods=["POST"])
def test_entity():
    """
    Read one sensor entity/item and report whether it is usable.

    Body: optional flat dot-notation keys (as for PUT /), so the UI can test a name
    the user has typed but not yet saved, plus ``key`` naming the sensor field to
    test. Anything absent falls back to the stored config.

    Returns 200 in both the success and the failure case — an entity that does not
    answer is a finding to show the user, not a server error.
    """
    data = flask_request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    key = data.pop("key", "")
    if not key or _resolve_schema_key(key) is None:
        return jsonify({"error": "key must name a sensor field"}), 400

    get_value = _effective_value_getter(data)
    source, url, token, ssl_ignore = _entity_probe_connection(key, get_value, data)
    result = probe_entity(
        source,
        get_value(key),
        url,
        access_token=token,
        ssl_ignore=ssl_ignore,
    )
    return jsonify(result), 200


def _central_connections(get_value):
    """The two data source connections, read through *get_value*.

    ``central_connections`` takes a settings mapping; the API resolves values one
    key at a time so a pending request body can win over the store. This bridges
    the two without either side growing its own copy of the rule.
    """
    return central_connections(
        {
            f"data_source.{name}": get_value(f"data_source.{name}")
            for name in (
                "type",
                "url",
                "access_token",
                "ssl_ignore",
                "supplementary_type",
                "supplementary_url",
                "supplementary_access_token",
                "supplementary_ssl_ignore",
            )
        }
    )


def _entity_probe_connection(key: str, get_value, data: Optional[dict] = None):
    """
    The connection the interface behind *key* actually reads through.

    Load and battery always inherit the central data source (``merger.
    _apply_data_source_inheritance``), but ``pv_autoscaling`` can opt out of it and
    carry its own host and token. Probing ``data_source.*`` for that one would test a
    connection it never uses, and report a working entity as missing — or the reverse.

    When EVCC is the data source, a field whose value is an ordinary entity id
    (``sensor.*`` — the battery temperature is the recurring case) reads through
    the supplementary connection instead: EVCC has no /api/states endpoint, so
    probing it with an HA entity id would report a working sensor as missing.
    Everything else goes to EVCC, at the address the merge resolved rather than
    whichever of the two copies the store happens to hold.

    Returns ``(source, url, access_token, ssl_ignore)``.
    """
    section = key.split(".")[0]

    if section == "pv_autoscaling" and not get_value(
        "pv_autoscaling.use_ha_central_data_source"
    ):
        return (
            get_value("pv_autoscaling.src"),
            get_value("pv_autoscaling.url"),
            get_value("pv_autoscaling.access_token"),
            bool(get_value("pv_autoscaling.ssl_ignore")),
        )

    ds_type = get_value("data_source.type")
    if ds_type == "evcc":
        sensor_name = str(get_value(key) or "").strip()
        # Which connection answers this name is evcc_entities.connection_for -
        # the same rule the interfaces follow, so "the test passed" keeps
        # meaning "the interface will read the same value".
        conn = connection_for(sensor_name, *_central_connections(get_value))
        if conn is not None and conn.src != "evcc":
            return (conn.src, conn.url, conn.access_token, conn.ssl_ignore)
        if conn is not None:
            # A URL in the request body is the one being tried out; otherwise
            # the resolved address, because the stored data_source.url may be a
            # leftover default while the evcc section carries the real one.
            typed = str((data or {}).get("data_source.url", "") or "").strip()
            resolved = _module.resolved_values().get("data_source.url", "")
            return (
                "evcc",
                typed or resolved or get_value("data_source.url"),
                "",
                bool(get_value("data_source.ssl_ignore")),
            )

    return (
        get_value("data_source.type"),
        get_value("data_source.url"),
        get_value("data_source.access_token"),
        bool(get_value("data_source.ssl_ignore")),
    )


def _validate_price_arrays(data: dict) -> list[dict]:
    """
    Validate price array configurations at save time.

    Checks:
    - price.fixed_24h_array: must contain exactly 24 comma-separated numeric values
      (only validated if price.source="fixed_24h")
    - price.source="fixed_24h" requires fixed_24h_array to be populated

    Args:
        data: Configuration update dict

    Returns:
        list: Error dicts if validation fails, empty list otherwise
    """
    errors = []
    current_config = _module.get_config()

    # Determine effective price.source
    price_source = (
        data.get("price.source")
        if "price.source" in data
        else current_config.get("price", {}).get("source")
    )

    # Only validate fixed_24h_array if the source is or will be "fixed_24h"
    if price_source == "fixed_24h":
        # Check price.fixed_24h_array if being updated or already set
        fixed_24h_array = (
            data.get("price.fixed_24h_array")
            if "price.fixed_24h_array" in data
            else current_config.get("price", {}).get("fixed_24h_array")
        )

        # If not provided or empty, that's an error
        if not fixed_24h_array or (
            isinstance(fixed_24h_array, str) and not fixed_24h_array.strip()
        ):
            errors.append(
                {
                    "key": "price.fixed_24h_array",
                    "error": (
                        "fixed_24h_array is required when price source is 'fixed_24h'"
                    ),
                }
            )
            return errors  # Return early to avoid redundant errors

        # Validate format only if we have data
        if isinstance(fixed_24h_array, str) and fixed_24h_array.strip():
            try:
                # Split by comma and filter out empty strings
                values = [v.strip() for v in fixed_24h_array.split(",") if v.strip()]
                # Try to convert each value to float to catch non-numeric entries
                for v in values:
                    float(v)
                # Check count
                if len(values) != 24:
                    errors.append(
                        {
                            "key": "price.fixed_24h_array",
                            "error": (
                                f"Must contain exactly 24 comma-separated values, "
                                f"got {len(values)}"
                            ),
                        }
                    )
            except ValueError as exc:
                logger.debug("[ConfigWeb] fixed_24h_array is not parseable: %s", exc)
                errors.append(
                    {
                        "key": "price.fixed_24h_array",
                        "error": "Array must contain numeric values only",
                    }
                )

    return errors


_ENTRY_PREFIX_RE = re.compile(r"^(\w+)\.(\d+)\.")


def _entry_prefix(key: str):
    """``"managed_loads.0.temp_sensor"`` → ``("managed_loads", 0)``, else None."""
    match = _ENTRY_PREFIX_RE.match(key or "")
    if not match:
        return None
    return match.group(1), int(match.group(2))


def _dependency_value(dep_key: str, key: str, data: dict, current_config: dict):
    """
    Resolve the value a ``depends_on`` entry is checked against.

    A dotted key is absolute, as it always was. A key *without* a dot is resolved
    **within the same list entry**: in ``managed_loads``, "type" means this entry's
    type, because whether a heat-loss coefficient applies depends on the appliance the
    user picked in that card, not on anything top-level. ``pv_forecast`` never needed
    this - its entries are homogeneous.
    """
    if "." in dep_key:
        if dep_key in data:
            return data[dep_key]
        current = current_config
        for part in dep_key.split("."):
            current = current.get(part) if isinstance(current, dict) else None
        return current

    entry = _entry_prefix(key)
    if entry is None:
        # A relative dependency on a field that is not part of a list entry cannot be
        # resolved. Treat it as unknown rather than guessing at a top-level key.
        return None

    section, index = entry
    scoped_key = f"{section}.{index}.{dep_key}"
    if scoped_key in data:
        return data[scoped_key]

    entries = current_config.get(section)
    if isinstance(entries, list) and 0 <= index < len(entries):
        stored = entries[index]
        if isinstance(stored, dict):
            return stored.get(dep_key)
    return None


def _dependency_met(field_def, data: dict, current_config: dict, key: str = "") -> bool:
    """
    Whether *field_def* applies at all, given the values this request would leave.

    Mirrors ``_isDependencyMet`` in the frontend: a ``depends_on`` entry is satisfied
    when the governing key holds one of the listed values, or — for ``"!empty"`` — any
    value at all, or — for a ``"!"``-prefixed value — anything but that value.
    *key* is the concrete key being validated, which is what lets a
    relative dependency find the entry it belongs to.
    """
    if not field_def.depends_on:
        return True
    return _conditions_met(field_def.depends_on, data, current_config, key)


def _conditions_met(
    conditions: dict, data: dict, current_config: dict, key: str = ""
) -> bool:
    """Whether every entry of a depends_on-shaped condition holds.

    Shared with ``notice_when``: a notice that decided its own conditions would
    drift away from the rule that governs whether the field is shown at all.
    ``config.js:_conditionsMet`` and ``wizard.js:_conditionsMet`` are the other
    two implementations of these same three cases.
    """
    for dep_key, allowed in (conditions or {}).items():
        current = _dependency_value(dep_key, key, data, current_config)

        if allowed == "!empty":
            if not current:
                return False
        elif isinstance(allowed, str) and allowed.startswith("!") and len(allowed) > 1:
            # Negative match: "the field applies while the governing key does not
            # hold this value" — how evcc.url steps aside once data_source.type
            # already points at EVCC and the Data Source page carries the input.
            if str(current) == allowed[1:]:
                return False
        elif isinstance(allowed, list):
            if not any(str(a) == str(current) for a in allowed):
                return False
        elif str(allowed) != str(current):
            return False

    return True


def _validate_updates(data: dict) -> list[dict]:
    """Validate a dict of {key: value} against the schema. Returns list of error dicts."""
    errors = []
    current_config = _module.get_config()

    for key, value in data.items():
        field_def = _resolve_schema_key(key)
        if field_def is None:
            errors.append({"key": key, "error": "Unknown configuration key"})
            continue

        # A field the configuration does not reach cannot be missing a value. Marking
        # one required, or giving it a pattern no empty string matches, otherwise
        # rejects the whole request over a field the user was never shown — which is
        # how a fresh install could not complete the setup wizard: an empty
        # data_source.url that only applies to Home Assistant and OpenHAB, and
        # pv_autoscaling.sensor_entity_id, required but only when auto-scaling is on.
        if _is_empty(value) and not _dependency_met(
            field_def, data, current_config, key
        ):
            continue

        err = _validate_single(field_def, value)
        if not err and field_def.key in _CONTENT_VALIDATORS:
            err = _CONTENT_VALIDATORS[field_def.key](value)
        if err:
            errors.append({"key": key, "error": err})

    return errors


# Fields whose value is a small language of its own: checked for content after the
# schema checks pass. Keyed by schema key; each takes the value and returns what is
# wrong with it, or ''.
_CONTENT_VALIDATORS = {
    "managed_loads.power_curve": validate_power_curve_text,
    "managed_loads.modulation_cop": validate_modulation_text,
    "managed_loads.setpoint_steps": setpoint_steps_error,
    "managed_loads.on_release": service_calls_error,
    "managed_loads.on_block": service_calls_error,
    "managed_loads.on_handback": service_calls_error,
}


def _is_empty(value) -> bool:
    """Whether *value* carries no content — ``None``, or a blank string."""
    return value is None or (isinstance(value, str) and not value.strip())


def _validate_single(field_def, value) -> str:
    """Validate a single value against its field definition. Returns error string or ''."""
    # --- Global checks applied before schema-specific validation ---

    # Max string length (defence against absurdly long values)
    if isinstance(value, str) and len(value) > 2000:
        return f"Value too long ({len(value)} chars, max 2000)"

    # HTML/script injection (str and sensor fields only — passwords may contain symbols)
    if field_def.field_type in ("str", "sensor") and isinstance(value, str):
        if re.search(r"<[a-zA-Z/!]", value):
            return "HTML tags are not allowed in this field"

    # Password/token fields must be ASCII-safe for use in HTTP headers
    if field_def.field_type == "password" and isinstance(value, str) and value:
        try:
            value.encode("latin-1")
        except UnicodeEncodeError:
            return "Token/password must contain only ASCII characters (HTTP header restriction)"

    v = field_def.validation
    if not v:
        return ""

    # Type coercion for comparison
    try:
        value = _coerce_value(field_def, value)
    except (TypeError, ValueError) as exc:
        logger.debug(
            "[ConfigWeb] Value for '%s' will not coerce: %s", field_def.key, exc
        )
        return _type_error_message(field_def)

    # Choices
    if "choices" in v:
        if value not in v["choices"]:
            return f"Must be one of: {v['choices']}"

    # Min/Max
    if "min" in v and isinstance(value, (int, float)):
        if value < v["min"]:
            return f"Must be >= {v['min']}"
    if "max" in v and isinstance(value, (int, float)):
        if value > v["max"]:
            return f"Must be <= {v['max']}"

    # Pattern
    if "pattern" in v and isinstance(value, str):
        if not re.match(v["pattern"], value):
            # A regex says little to someone typing a value; a field may name the
            # format in words instead.
            return v.get("pattern_message") or f"Must match pattern: {v['pattern']}"

    # Required (empty check for fields marked required)
    if v.get("required") and (value is None or value == ""):
        return "This field is required"

    return ""


def _type_error_message(field_def) -> str:
    """
    A stable message for a value that will not coerce to the field's type.

    Deliberately excludes the exception text.  ``int("abc")`` puts the offending value
    into its own message, and interpolating that into an HTTP response is information
    exposure through an exception — CodeQL flags it, and it reads as developer noise to
    the person who has to act on it.  The detail is logged instead.
    """
    expected = {
        "int": "a whole number",
        "float": "a number",
        "bool": "true or false",
        "select": "one of the allowed choices",
    }.get(field_def.field_type, f"a valid {field_def.field_type} value")
    return f"Expected {expected}"


def _coerce_value(field_def, value):
    """Coerce a value to the expected type based on field definition."""
    if value is None:
        return value

    ft = field_def.field_type
    if ft == "int":
        return int(value)
    if ft == "float":
        return float(value)
    if ft == "bool":
        if isinstance(value, str):
            return value.lower() in ("true", "1", "yes", "enabled")
        return bool(value)
    if ft == "select" and isinstance(value, str):
        # The browser always sends strings; coerce to match the type of the
        # choices list so that e.g. "3600" matches int choice 3600.
        choices = (field_def.validation or {}).get("choices", [])
        if choices and isinstance(choices[0], int):
            try:
                return int(value)
            except (TypeError, ValueError):
                pass
        if choices and isinstance(choices[0], float):
            try:
                return float(value)
            except (TypeError, ValueError):
                pass
    # str, password, sensor — keep as-is
    return value


def _is_secret(full_key: str) -> bool:
    """Whether the merged config's *full_key* holds a credential the API must not show.

    A schema field of type ``password``, or one of the keys the merge derives from
    such a field (``inverter.token`` is the data source's access token).
    """
    if full_key in DERIVED_SECRET_KEYS:
        return True
    field_def = _schema.get(full_key)
    return bool(field_def and field_def.field_type == "password")


def _mask_passwords(config: dict, prefix: str = "") -> dict:
    """Recursively mask password fields in a nested config dict."""
    result = {}
    for key, value in config.items():
        full_key = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            result[key] = _mask_passwords(value, full_key)
        elif isinstance(value, list):
            # A list section holds one dict per entry, and its schema keys carry no
            # index: managed_loads.0.data_token is the field managed_loads.data_token.
            # Nothing that saves reads this route - the settings page and the wizard
            # load from /export - so a masked entry never travels back into the store.
            result[key] = [
                _mask_passwords(entry, full_key) if isinstance(entry, dict) else entry
                for entry in value
            ]
        elif _is_secret(full_key):
            result[key] = "********" if value else ""
        else:
            result[key] = value
    return result


def _mask_passwords_flat(data: dict, section: str = "") -> dict:
    """Mask password fields in a flat dict.

    Args:
        data: Flat dict of config values.
        section: Optional section prefix for schema lookup when keys
            lack dot-notation (e.g. section='inverter' + key='password'
            looks up 'inverter.password' in schema).
    """
    result = {}
    for key, value in data.items():
        lookup_key = key if "." in key else f"{section}.{key}" if section else key
        if _is_secret(lookup_key):
            result[key] = "********" if value else ""
        else:
            result[key] = value
    return result
