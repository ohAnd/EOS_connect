"""
Tests for the MQTT topic registry when it grows while it is being walked.

``MqttInterface`` starts the paho network thread in ``__init__``. When the broker
accepts the connection, ``__on_connect`` runs on that thread and walks the whole
registry to subscribe and send the discovery messages. The managed-load topics are
added later by ``register_topics`` on the main thread, so the two can overlap. Each
test below lets ``register_topics`` land in the middle of one of those walks, the
way the main thread does when the timing is unlucky.
"""

import json
import threading
from unittest.mock import patch

from src.interfaces.mqtt_interface import MqttInterface

LATE_TOPICS = {
    "managed_load/pool/released": {"name": "Pool Released"},
    "managed_load/pool/set": {
        "name": "Pool Set",
        "command_topic": "managed_load/pool/set/set",
    },
}


class _InterleavingClient:
    """
    Stand-in for the paho client that runs the queued callbacks from inside the
    first ``subscribe`` or ``publish`` - the point where the registry is being walked.
    """

    def __init__(self, hook_on):
        self.hook_on = hook_on
        self.interleave = []
        self.subscribed = []
        self.published = []

    def _run_interleaved(self, method):
        if method == self.hook_on:
            pending, self.interleave = self.interleave, []
            for callback in pending:
                callback()

    def subscribe(self, topic, qos=0):
        """Record the subscription, then let the other thread in."""
        self.subscribed.append((topic, qos))
        self._run_interleaved("subscribe")

    def publish(self, topic, payload, qos=0, retain=False):
        """Record the message, then let the other thread in."""
        self.published.append((topic, payload, qos, retain))
        self._run_interleaved("publish")

    def is_connected(self):
        """Discovery messages are only sent while connected."""
        return True

    def subscribed_topics(self):
        """Topics subscribed so far."""
        return [topic for topic, _ in self.subscribed]

    def published_payloads(self):
        """Last payload per topic."""
        return {topic: payload for topic, payload, _, _ in self.published}


def _builtin(name, item_type, command_topic, unit=None):
    return {
        "name": name,
        "type": item_type,
        "unit": unit,
        "device_class": None,
        "command_topic": command_topic,
        "value": None,
        "qos": 0,
        "retain": True,
    }


def _interface(hook_on, ha_auto_discovery=False):
    """An interface with two built-in topics and no broker behind it."""
    interface = MqttInterface.__new__(MqttInterface)
    interface.enable_mqtt = True
    interface._registry_lock = threading.Lock()  # pylint: disable=protected-access
    interface.ha_auto_discovery = ha_auto_discovery
    interface.auto_discover_topic = "homeassistant"
    interface.base_topic = "eos_connect"
    interface.broker = "localhost"
    interface.port = 1883
    interface.topics_publish = {
        "control/overall_state": _builtin(
            "Current State", "select", "control/overall_state/set"
        ),
        "battery/soc_max": _builtin(
            "Battery max SOC", "number", "battery/soc_max/set", unit="%"
        ),
    }
    interface.topics_publish_last = {
        topic: entry.copy() for topic, entry in interface.topics_publish.items()
    }
    interface.client = _InterleavingClient(hook_on)
    interface.client.interleave.append(lambda: interface.register_topics(LATE_TOPICS))
    return interface


def _on_connect(interface):
    interface._MqttInterface__on_connect(  # pylint: disable=protected-access
        interface.client, None, {}, 0
    )


def test_registering_while_on_connect_subscribes_keeps_the_network_thread_alive():
    """
    The case from the field: the main thread registered the managed-load topics while
    ``__on_connect`` was subscribing. Before the fix this raised
    ``RuntimeError: dictionary changed size during iteration`` on the paho thread,
    which ended it - no message was received or sent until the next restart.
    """
    interface = _interface(hook_on="subscribe")

    _on_connect(interface)

    # Nothing is lost: the built-in command topics come from __on_connect, the late
    # one from register_topics itself.
    subscribed = interface.client.subscribed_topics()
    assert "eos_connect/control/overall_state/set" in subscribed
    assert "eos_connect/battery/soc_max/set" in subscribed
    assert "eos_connect/managed_load/pool/set/set" in subscribed
    assert set(LATE_TOPICS) <= set(interface.topics_publish)


def test_registering_while_on_connect_sends_discovery_keeps_the_network_thread_alive():
    """The same overlap during the discovery pass that follows the subscriptions."""
    interface = _interface(hook_on="publish", ha_auto_discovery=True)

    _on_connect(interface)

    sent = list(interface.client.published_payloads())
    for unique_id in (
        "eos_connect_control_overall_state",
        "eos_connect_battery_soc_max",
        "eos_connect_managed_load_pool_released",
        "eos_connect_managed_load_pool_set",
    ):
        assert any(unique_id in topic for topic in sent), unique_id


def test_registering_while_publishing_changes_does_not_break_the_publish():
    """``__publish_topics_on_change`` walks the same registry from the scheduler."""
    interface = _interface(hook_on="publish")
    # The other thread really is another thread here: it has to wait for the lock
    # the publish pass holds, instead of running inside it.
    late = threading.Thread(target=interface.register_topics, args=(LATE_TOPICS,))
    interface.client.interleave = [late.start]

    interface.update_publish_topics(
        {"control/overall_state": {"value": "1"}, "battery/soc_max": {"value": 95}}
    )

    published = interface.client.published_payloads()
    assert published["eos_connect/control/overall_state"] == "1"
    assert published["eos_connect/battery/soc_max"] == 95
    late.join(timeout=5)
    assert not late.is_alive()
    assert set(LATE_TOPICS) <= set(interface.topics_publish)


def test_battery_overview_values_are_offered_as_sensors():
    """Stored energy price and PV share reach HA like the other battery sensors."""
    with patch("src.interfaces.mqtt_interface.mqtt.Client"):
        interface = MqttInterface({"enabled": True, "broker": "localhost"})

    price = interface.topics_publish["battery/stored_energy_price"]
    share = interface.topics_publish["battery/pv_share"]
    assert (price["type"], price["unit"], price["retain"]) == ("sensor", "ct/kWh", True)
    assert (share["type"], share["unit"], share["retain"]) == ("sensor", "%", True)
    assert "command_topic" not in price and "command_topic" not in share


def test_load_profiles_today_and_tomorrow_are_selects():
    """Both arrive as commands, and a retained one is skipped like any setting."""
    received = []
    with patch("src.interfaces.mqtt_interface.mqtt.Client"):
        interface = MqttInterface(
            {"enabled": True, "broker": "localhost"}, on_mqtt_command=received.append
        )

    for topic, key in (
        ("load/profile_today", "load_profile_today"),
        ("load/profile_tomorrow", "load_profile_tomorrow"),
    ):
        entry = interface.topics_publish[topic]
        assert (entry["type"], entry["options"]) == ("select", ["Standard"])
        assert entry["command_topic"] == topic + "/set"
        for retain in (False, True):
            message = type("Message", (), {})()
            message.topic = f"{interface.base_topic}/{topic}/set"
            message.payload = b"Home office"
            message.retain = retain
            interface._MqttInterface__on_message(  # pylint: disable=protected-access
                None, None, message
            )
        assert received.pop() == {key: "Home office"}
        assert not received


def test_update_options_resends_the_discovery_message_once():
    with patch("src.interfaces.mqtt_interface.mqtt.Client"):
        interface = MqttInterface({"enabled": True, "broker": "localhost"})
    client = interface.client
    client.is_connected.return_value = True
    client.publish.reset_mock()

    options = ["Standard", "Home office", "Guests evening"]
    interface.update_options("load/profile_today", options)
    interface.update_options("load/profile_today", options)
    interface.update_options("no/such_topic", options)

    assert interface.topics_publish["load/profile_today"]["options"] == options
    (call,) = client.publish.call_args_list
    assert call.args[0].endswith(
        "/select/eos_connect/eos_connect_load_profile_today/config"
    )
    assert json.loads(call.args[1])["options"] == options


def test_update_options_without_mqtt_does_nothing():
    interface = MqttInterface({"enabled": False})
    interface.update_options("load/profile_today", ["Standard"])
