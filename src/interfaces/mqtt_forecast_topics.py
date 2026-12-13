"""
MQTT topics carrying the plan as time series (issue #106).

One retained topic per series under ``forecast/``, each holding the whole series as a
single JSON message in EVCC's MQTT shape: ``[[start, end, value], ...]`` with start
and end in unix seconds. One message per series rather than one topic per slot -
the reason EVCC moved to the same shape - and sent only when a new plan arrives.

Home Assistant discovers each topic as a sensor: the state is the current slot's
value, the whole series sits in the ``forecast`` attribute for charts. Opt-in via
``mqtt.publish_forecast_series``; the payloads are a few kilobytes each.

Like ``loads.mqtt_topics`` this module only describes topics and builds values;
nothing here talks to a broker.
"""

import json
import logging
from datetime import datetime

logger = logging.getLogger("__main__")

PREFIX = "forecast"

# value_json is the list itself; HA wants a dict for attributes.
_VALUE_TEMPLATE = "{{ value_json[0][2] if value_json else none }}"
_ATTRIBUTES_TEMPLATE = '{{ {"forecast": value_json} | tojson }}'

# topic -> (name, unit, device_class, icon)
_SERIES = {
    "soc": ("Forecast SOC", "%", None, "mdi:battery-clock"),
    "grid_import": (
        "Forecast Grid Import",
        "Wh",
        None,
        "mdi:transmission-tower-import",
    ),
    "grid_export": (
        "Forecast Grid Export",
        "Wh",
        None,
        "mdi:transmission-tower-export",
    ),
    "load": ("Forecast Load", "Wh", None, "mdi:home-lightning-bolt"),
    "pv": ("Forecast PV", "Wh", None, "mdi:solar-power"),
    "charge_from_grid": (
        "Forecast Charge From Grid",
        None,
        None,
        "mdi:battery-charging",
    ),
    "discharge_allowed": (
        "Forecast Discharge Allowed",
        None,
        None,
        "mdi:battery-arrow-down",
    ),
    "discharge_to_grid": (
        "Forecast Discharge To Grid",
        "W",
        "power",
        "mdi:home-export-outline",
    ),
    "cost": ("Forecast Cost", "CURRENCY", None, "mdi:cash-minus"),
    "revenue": ("Forecast Revenue", "CURRENCY", None, "mdi:cash-plus"),
}


def build_topics(currency="EUR"):
    """Describe every series topic, ready for `MqttInterface.register_topics`."""
    topics = {}
    for key, (name, unit, device_class, icon) in _SERIES.items():
        topics[f"{PREFIX}/{key}"] = {
            "name": name,
            "unit": currency if unit == "CURRENCY" else unit,
            "type": "sensor",
            "device_class": device_class,
            "icon": icon,
            "value_template": _VALUE_TEMPLATE,
            "json_attributes_template": _ATTRIBUTES_TEMPLATE,
        }
    return topics


def _series(values, start_index, grid, digits):
    """
    ``[[start, end, value], ...]`` from ``values``, beginning at the current slot.

    ``start_index`` is the absolute slot of ``values[0]``: 0 for the
    midnight-anchored arrays, the run's slot for the ``result`` series.
    ``grid`` is ``(current_slot, anchor_ts, time_frame_base)``.
    """
    first_slot, anchor_ts, time_frame_base = grid
    out = []
    for offset, value in enumerate(values or []):
        slot = start_index + offset
        if slot < first_slot or value is None:
            continue
        start = anchor_ts + slot * time_frame_base
        out.append([start, start + time_frame_base, round(float(value), digits)])
    return out


def _control_flags(response, dyn_override):
    """
    The two control arrays as 0/1, midnight-anchored like the response's own.

    Discharge is what the inverter is told, not only what the solver planned: the
    PV>Load override lifts the block slot by slot when it is on.
    """
    charge_from_grid = [
        1 if (value or 0) > 0 else 0 for value in response.get("ac_charge") or []
    ]
    discharge = [int(bool(v)) for v in response.get("discharge_allowed") or []]
    for i, lifted in enumerate(dyn_override or []):
        if lifted and i < len(discharge):
            discharge[i] = 1
    return charge_from_grid, discharge


def build_values(response, request, time_frame_base, dyn_override=None):
    """
    Current values for every series topic, for `update_publish_topics`.

    ``response`` is the stored optimizer response (EOS shape, every backend),
    ``request`` the EOS-shaped request it answered. Returns ``{}`` when the response
    carries no grid anchor - nothing could be placed in time.
    """
    try:
        anchor_ts = int(datetime.fromisoformat(response["anchor"]).timestamp())
        current = int(response["current_slot"])
    except (KeyError, TypeError, ValueError):
        logger.debug("[MQTT] forecast series skipped: response has no anchor")
        return {}

    result = response.get("result") or {}
    ems = (request or {}).get("ems") or {}

    charge_from_grid, discharge = _control_flags(response, dyn_override)
    # The battery's planned discharge power where it feeds in, in W. The response
    # holds each slot's energy as a share of an hour at the battery's limit (the
    # ac_charge convention), so a quarter-hour slot is scaled up by four.
    pv_akku = (request or {}).get("pv_akku") or {}
    watts_per_share = (
        float(pv_akku.get("max_charge_power_w") or 0) * 3600 / time_frame_base
    )
    discharge_to_grid = [
        (value or 0) * watts_per_share for value in response.get("discharge_to_grid") or []
    ]

    grid = (current, anchor_ts, time_frame_base)

    def midnight(values, digits):
        return _series(values, 0, grid, digits)

    def from_run(values, digits):
        return _series(values, current, grid, digits)

    series = {
        "soc": from_run(result.get("akku_soc_pro_stunde"), 1),
        "grid_import": from_run(result.get("Netzbezug_Wh_pro_Stunde"), 1),
        "grid_export": from_run(result.get("Netzeinspeisung_Wh_pro_Stunde"), 1),
        "load": midnight(ems.get("gesamtlast"), 1),
        "pv": midnight(ems.get("pv_prognose_wh"), 1),
        "charge_from_grid": midnight(charge_from_grid, 0),
        "discharge_allowed": midnight(discharge, 0),
        "discharge_to_grid": midnight(discharge_to_grid, 0),
        "cost": from_run(result.get("Kosten_Euro_pro_Stunde"), 4),
        "revenue": from_run(result.get("Einnahmen_Euro_pro_Stunde"), 4),
    }
    return {
        f"{PREFIX}/{key}": {"value": json.dumps(values, separators=(",", ":"))}
        for key, values in series.items()
    }
