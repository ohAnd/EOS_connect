"""
The plan as MQTT time series - issue #106.

One retained topic per series, the whole series in one JSON message shaped like
EVCC's MQTT forecasts: ``[[start, end, value], ...]`` with unix seconds. Covered
here: the slot arithmetic for both array layouts, the series contents, the Home
Assistant templates (rendered with Jinja2), the payload size, and a real
local_evopt run end to end.
"""

# pylint: disable=protected-access

import json
import logging
import threading
from datetime import datetime as _real_datetime
from datetime import timedelta
from unittest.mock import patch

import jinja2
import pytest
import pytz

from src.interfaces import mqtt_forecast_topics as ft
from src.interfaces.mqtt_interface import MqttInterface
from src.interfaces.optimization_backends.optimization_backend_local_evopt import (
    LocalEVOptBackend,
)

TZ = pytz.timezone("Europe/Berlin")
ANCHOR = TZ.localize(_real_datetime(2026, 6, 1, 0, 0))
ANCHOR_TS = int(ANCHOR.timestamp())
HOUR = 3600


def _response(current_slot=2, **overrides):
    """A stored response in EOS shape, run in ``current_slot``."""
    response = {
        "anchor": ANCHOR.isoformat(),
        "current_slot": current_slot,
        "ac_charge": [0.0, 0.0, 0.0, 0.5, 0.0, 0.0],
        "discharge_allowed": [1, 1, 0, 0, 1, 0],
        "result": {
            "akku_soc_pro_stunde": [50.04, 55.0, 60.0, 58.0],
            "Netzbezug_Wh_pro_Stunde": [0.0, 2500.0, 0.0, 100.0],
            "Netzeinspeisung_Wh_pro_Stunde": [300.0, 0.0, 0.0, 0.0],
            "Kosten_Euro_pro_Stunde": [0.0, 0.75, 0.0, 0.03],
            "Einnahmen_Euro_pro_Stunde": [0.024, 0.0, 0.0, 0.0],
        },
    }
    response.update(overrides)
    return response


def _request():
    return {
        "ems": {
            "gesamtlast": [400.0, 410.0, 420.0, 430.0, 440.0, 450.0],
            "pv_prognose_wh": [0.0, 0.0, 700.0, 800.0, 900.0, 0.0],
        }
    }


def _decode(values):
    return {topic: json.loads(entry["value"]) for topic, entry in values.items()}


# ---------------------------------------------------------------------------
# Topics
# ---------------------------------------------------------------------------


def test_every_series_is_a_sensor_with_the_forecast_attribute():
    topics = ft.build_topics("EUR")
    assert set(topics) == {f"forecast/{k}" for k in ft._SERIES}
    for definition in topics.values():
        assert definition["type"] == "sensor"
        assert definition["value_template"] == ft._VALUE_TEMPLATE
        assert definition["json_attributes_template"] == ft._ATTRIBUTES_TEMPLATE
        assert "command_topic" not in definition


def test_money_series_carry_the_price_currency():
    topics = ft.build_topics("DKK")
    assert topics["forecast/cost"]["unit"] == "DKK"
    assert topics["forecast/revenue"]["unit"] == "DKK"
    assert topics["forecast/soc"]["unit"] == "%"
    assert topics["forecast/grid_import"]["unit"] == "Wh"


# ---------------------------------------------------------------------------
# Values: slot arithmetic
# ---------------------------------------------------------------------------


def test_result_series_start_at_the_run_slot():
    """result[0] is the slot the run happened in, not midnight."""
    soc = _decode(ft.build_values(_response(), _request(), HOUR))["forecast/soc"]
    first = ANCHOR_TS + 2 * HOUR
    assert soc[0] == [first, first + HOUR, 50.0]
    assert [entry[2] for entry in soc] == [50.0, 55.0, 60.0, 58.0]
    assert [entry[0] for entry in soc] == [first + i * HOUR for i in range(4)]


def test_midnight_series_drop_the_slots_already_past():
    """ems and control arrays count from midnight; the series begin now."""
    load = _decode(ft.build_values(_response(), _request(), HOUR))["forecast/load"]
    assert load[0] == [ANCHOR_TS + 2 * HOUR, ANCHOR_TS + 3 * HOUR, 420.0]
    assert [entry[2] for entry in load] == [420.0, 430.0, 440.0, 450.0]


def test_both_layouts_line_up_on_the_same_instants():
    values = _decode(ft.build_values(_response(), _request(), HOUR))
    soc_starts = [entry[0] for entry in values["forecast/soc"]]
    load_starts = [entry[0] for entry in values["forecast/load"]]
    assert soc_starts == load_starts[: len(soc_starts)]


def test_quarter_hour_slots_are_900_seconds_wide():
    response = _response(current_slot=8)
    pv = _decode(
        ft.build_values(response, {"ems": {"pv_prognose_wh": [1.0] * 12}}, 900)
    )["forecast/pv"]
    assert pv[0][:2] == [ANCHOR_TS + 8 * 900, ANCHOR_TS + 9 * 900]
    assert len(pv) == 4


# ---------------------------------------------------------------------------
# Values: contents
# ---------------------------------------------------------------------------


def test_grid_and_money_series_come_from_the_result():
    values = _decode(ft.build_values(_response(), _request(), HOUR))
    assert [e[2] for e in values["forecast/grid_import"]] == [0.0, 2500.0, 0.0, 100.0]
    assert [e[2] for e in values["forecast/grid_export"]] == [300.0, 0.0, 0.0, 0.0]
    assert [e[2] for e in values["forecast/cost"]] == [0.0, 0.75, 0.0, 0.03]
    assert [e[2] for e in values["forecast/revenue"]] == [0.024, 0.0, 0.0, 0.0]


def test_grid_charging_is_a_flag_not_a_fraction():
    values = _decode(ft.build_values(_response(), _request(), HOUR))
    assert [e[2] for e in values["forecast/charge_from_grid"]] == [0, 1, 0, 0]


def test_discharge_shows_what_the_inverter_is_told():
    """The PV>Load override lifts the planned block where it is on."""
    plain = _decode(ft.build_values(_response(), _request(), HOUR))
    lifted = _decode(
        ft.build_values(_response(), _request(), HOUR, dyn_override=[0, 0, 0, 1, 0, 0])
    )
    assert [e[2] for e in plain["forecast/discharge_allowed"]] == [0, 0, 1, 0]
    assert [e[2] for e in lifted["forecast/discharge_allowed"]] == [0, 1, 1, 0]


def test_null_values_are_left_out_rather_than_sent_as_zero():
    response = _response()
    response["result"]["akku_soc_pro_stunde"] = [50.0, None, 60.0]
    soc = _decode(ft.build_values(response, _request(), HOUR))["forecast/soc"]
    assert [e[2] for e in soc] == [50.0, 60.0]


def test_a_response_without_anchor_publishes_nothing():
    response = _response()
    del response["anchor"]
    assert ft.build_values(response, _request(), HOUR) == {}


def test_a_missing_series_publishes_an_empty_list():
    values = _decode(ft.build_values(_response(result={}), {}, HOUR))
    assert values["forecast/soc"] == []
    assert values["forecast/load"] == []


def test_payloads_are_compact_json():
    raw = ft.build_values(_response(), _request(), HOUR)["forecast/soc"]["value"]
    assert " " not in raw
    assert raw.startswith("[[")


def test_two_days_of_quarter_hours_stay_well_below_the_recorder_limit():
    """HA's recorder drops attributes above 16 KB; the largest series is far off."""
    n = 192
    response = _response(
        current_slot=0,
        ac_charge=[0.25] * n,
        discharge_allowed=[1] * n,
        result={
            key: [123456.7891] * n
            for key in (
                "akku_soc_pro_stunde",
                "Netzbezug_Wh_pro_Stunde",
                "Netzeinspeisung_Wh_pro_Stunde",
                "Kosten_Euro_pro_Stunde",
                "Einnahmen_Euro_pro_Stunde",
            )
        },
    )
    request = {"ems": {"gesamtlast": [123456.7] * n, "pv_prognose_wh": [123456.7] * n}}
    for topic, entry in ft.build_values(response, request, 900).items():
        assert len(entry["value"]) < 8 * 1024, topic


# ---------------------------------------------------------------------------
# Home Assistant templates, rendered the way HA renders them (Jinja2)
# ---------------------------------------------------------------------------


def _render(template, payload):
    env = jinja2.Environment()
    return env.from_string(template).render(value_json=json.loads(payload))


def test_the_state_is_the_current_slot_value():
    raw = ft.build_values(_response(), _request(), HOUR)["forecast/soc"]["value"]
    assert _render(ft._VALUE_TEMPLATE, raw) == "50.0"


def test_an_empty_series_renders_no_state():
    assert _render(ft._VALUE_TEMPLATE, "[]") == "None"


def test_the_attributes_template_wraps_the_series_in_a_dict():
    raw = ft.build_values(_response(), _request(), HOUR)["forecast/soc"]["value"]
    attributes = json.loads(_render(ft._ATTRIBUTES_TEMPLATE, raw))
    assert attributes == {"forecast": json.loads(raw)}


# ---------------------------------------------------------------------------
# Through the MQTT interface: discovery and publish
# ---------------------------------------------------------------------------


class _Client:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, retain))

    def subscribe(self, topic, qos=0):
        pass

    def is_connected(self):
        return True


def _interface():
    interface = MqttInterface.__new__(MqttInterface)
    interface.enable_mqtt = True
    interface._registry_lock = threading.Lock()
    interface.ha_auto_discovery = True
    interface.auto_discover_topic = "homeassistant"
    interface.base_topic = "eos_connect"
    interface.broker = "localhost"
    interface.port = 1883
    interface.topics_publish = {}
    interface.topics_publish_last = {}
    interface.client = _Client()
    return interface


def test_discovery_reads_the_attributes_from_the_series_topic():
    interface = _interface()
    interface.register_topics(ft.build_topics("EUR"))
    interface._MqttInterface__on_connect(interface.client, None, {}, 0)

    configs = {
        topic: json.loads(payload)
        for topic, payload, _ in interface.client.published
        if topic.endswith("/config")
    }
    soc = configs["homeassistant/sensor/eos_connect/eos_connect_forecast_soc/config"]
    assert soc["state_topic"] == "eos_connect/forecast/soc"
    assert soc["json_attributes_topic"] == "eos_connect/forecast/soc"
    assert soc["json_attributes_template"] == ft._ATTRIBUTES_TEMPLATE
    assert soc["value_template"] == ft._VALUE_TEMPLATE
    assert soc["unit_of_measurement"] == "%"


def test_built_in_sensors_get_no_attributes_topic():
    """The extension stays opt-in per topic."""
    interface = _interface()
    interface.register_topics({"battery/soc": {"name": "SOC", "type": "sensor"}})
    interface._MqttInterface__on_connect(interface.client, None, {}, 0)
    payloads = [
        json.loads(p) for t, p, _ in interface.client.published if t.endswith("/config")
    ]
    assert all("json_attributes_topic" not in p for p in payloads)


def test_a_new_plan_goes_out_retained_once():
    interface = _interface()
    interface.register_topics(ft.build_topics("EUR"))
    values = ft.build_values(_response(), _request(), HOUR)

    interface.update_publish_topics(values)
    interface.update_publish_topics(values)  # same plan again

    sent = [
        (t, p, r)
        for t, p, r in interface.client.published
        if t == "eos_connect/forecast/soc"
    ]
    assert len(sent) == 1
    assert sent[0][2] is True
    assert json.loads(sent[0][1])[0][2] == 50.0


# ---------------------------------------------------------------------------
# A real local_evopt run
# ---------------------------------------------------------------------------


class _AtTen(_real_datetime):
    """Ten o'clock, so the run slot is not zero and both layouts differ."""

    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return tz.localize(_real_datetime(2026, 6, 1, 10, 0))
        return _real_datetime(2026, 6, 1, 10, 0)


def test_a_real_run_publishes_aligned_series():
    day_pv = (
        [0] * 6
        + [100, 300, 600, 900, 1200, 1400, 1400, 1200, 900, 600, 300, 100]
        + [0] * 6
    )
    request = {
        "ems": {
            "pv_prognose_wh": [float(v) for v in day_pv * 2],
            "strompreis_euro_pro_wh": [0.0003] * 48,
            "einspeiseverguetung_euro_pro_wh": [0.00008] * 48,
            "gesamtlast": [400.0] * 48,
            "preis_euro_pro_wh_akku": 0.0002,
        },
        "pv_akku": {
            "device_id": "battery1",
            "capacity_wh": 10000,
            "charging_efficiency": 0.95,
            "discharging_efficiency": 0.95,
            "max_charge_power_w": 5000,
            "initial_soc_percentage": 50,
            "min_soc_percentage": 5,
            "max_soc_percentage": 100,
        },
    }
    logging.disable(logging.CRITICAL)
    try:
        with patch(
            "src.interfaces.optimization_backends.optimization_backend_evopt.datetime",
            _AtTen,
        ):
            response, _ = LocalEVOptBackend(
                time_frame_base=HOUR, time_zone=TZ
            ).optimize(request, timeout=60)
    finally:
        logging.disable(logging.NOTSET)
    # What eos_connect stamps onto the stored response.
    response["anchor"] = ANCHOR.isoformat()
    response["current_slot"] = 10

    values = _decode(ft.build_values(response, request, HOUR))

    run_start = ANCHOR_TS + 10 * HOUR
    for topic, series in values.items():
        assert series, topic
        assert series[0][0] == run_start, topic
        starts = [entry[0] for entry in series]
        assert starts == sorted(starts) and len(set(starts)) == len(starts), topic
        assert all(entry[1] - entry[0] == HOUR for entry in series), topic

    assert [e[2] for e in values["forecast/pv"]][:4] == [1200.0, 1400.0, 1400.0, 1200.0]
    assert len(values["forecast/soc"]) == len(response["result"]["akku_soc_pro_stunde"])
    assert all(0.0 <= e[2] <= 100.0 for e in values["forecast/soc"])
    assert set(e[2] for e in values["forecast/discharge_allowed"]) <= {0, 1}
