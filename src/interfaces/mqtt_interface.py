"""
parts of my contributiuon to from
https://github.com/muexxl/batcontrol/blob/main/src/batcontrol/mqtt_api.py

This module provides an MQTT interface for Home Assistant Auto Discovery and MQTT communication.
It includes functionalities for connecting to an MQTT broker, subscribing to topics, publishing
messages, and handling Home Assistant MQTT Auto Discovery configuration.
"""

import logging
import json
from typing import Optional
from typing import Any, Dict
from pathlib import Path
import sys
import threading
import paho.mqtt.client as mqtt

sys.path.append(str(Path(__file__).resolve().parent.parent))
from version import __version__


logger = logging.getLogger("__main__")
logger.info("[MQTT] Loading module")


class MqttInterface:
    """
    MQTT Interface for Home Assistant Auto Discovery and MQTT communication.
    This class handles the connection to the MQTT broker, subscribes to topics,
    and publishes messages.
    """

    def __init__(self, config_mqtt: Dict[str, Any], on_mqtt_command=None):
        """
        Initialize the MQTT client.

        :param broker: MQTT broker address
        :param port: MQTT broker port (default: 1883)
        :param username: Username for authentication (optional)
        :param password: Password for authentication (optional)
        :param tls: Use TLS for secure connection (default: False)
        :param will_topic: Topic for the Last Will and Testament (optional)
        :param will_message: Message for the Last Will and Testament (default: "offline")
        """
        self.enable_mqtt = config_mqtt.get("enabled", False)
        self.mqtt_config_enabled = self.enable_mqtt  # Store original config value
        self.mqtt_connection_failed = False  # Track connection failures
        # Guards topics_publish / topics_publish_last. The paho network thread
        # (__on_connect, __on_message) and every loop thread that calls
        # update_publish_topics read and change them at the same time.
        self._registry_lock = threading.Lock()
        if not self.enable_mqtt:
            logger.info("[MQTT] MQTT is disabled, skipping initialization.")
            return

        self.client = mqtt.Client()
        self.broker = config_mqtt.get("broker", "localhost")
        self.port = config_mqtt.get("port", 1883)
        username = config_mqtt.get("user", "")
        password = config_mqtt.get("password", "")
        self.tls = config_mqtt.get("tls", False)
        self.base_topic = "eos_connect"
        self.ha_auto_discovery = config_mqtt.get("ha_mqtt_auto_discovery", True)
        self.auto_discover_topic = config_mqtt.get(
            "ha_mqtt_auto_discovery_prefix", "homeassistant"
        )

        # Set authentication if provided
        if username and password:
            self.client.username_pw_set(username, password)

        # Set TLS if enabled
        if self.tls:
            self.client.tls_set()

        self.topics_publish = {
            "status": {
                "value": "offline",
                "name": "Status",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "sensor",
                "device_class": None,
                "icon": "mdi:state-machine",
                "entity_category": "diagnostic",
            },
            "control/overall_state": {
                "value": None,
                "set_value": None,
                "command_topic": "control/overall_state/set",
                "name": "Current State",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "select",
                "device_class": None,
                "icon": "mdi:state-machine",
                "value_template": (
                    "{% set v = value|int %}"
                    "{% if v == -2 %}Auto"
                    "{% elif v == -1 %}StartUp"
                    "{% elif v == 0 %}Charge from Grid"
                    "{% elif v == 1 %}Avoid Discharge"
                    "{% elif v == 2 %}Discharge Allowed"
                    "{% elif v == 3 %}Avoid Discharge EVCC FAST"
                    "{% elif v == 4 %}Discharge Allowed EVCC PV"
                    "{% elif v == 5 %}Discharge Allowed EVCC MIN+PV"
                    "{% elif v == 6 %}Charge from Grid EVCC FAST"
                    "{% elif v == 7 %}Discharge to Grid"
                    "{% else %}Unknown{% endif %}"
                ),
                "command_template": (
                    "{% set labels = {"
                    "'Auto': -2, "
                    "'StartUp': -2, "
                    "'Charge from Grid': 0, "
                    "'Avoid Discharge': 1, "
                    "'Discharge Allowed': 2, "
                    "'Avoid Discharge EVCC FAST': -2, "
                    "'Discharge Allowed EVCC PV': 4, "
                    "'Discharge Allowed EVCC MIN+PV': 5, "
                    "'Charge from Grid EVCC FAST': -2, "
                    "'Discharge to Grid': 7"
                    "} %}"
                    "{% if value is not none and (value|int(0)|string) == (value|string) %}{{ value|int(0) }}{% elif value in labels %}{{ labels[value] }}{% else %}-2{% endif %}"
                ),
                "options": [
                    "Auto",
                    "StartUp",
                    "Charge from Grid",
                    "Avoid Discharge",
                    "Discharge Allowed",
                    "Avoid Discharge EVCC FAST",
                    "Discharge Allowed EVCC PV",
                    "Discharge Allowed EVCC MIN+PV",
                    "Charge from Grid EVCC FAST",
                    "Discharge to Grid",
                ],
            },
            "control/eos_ac_charge_demand": {
                "value": None,
                "name": "EOS AC Charge Demand",
                "qos": 0,
                "retain": True,
                "unit": "W",
                "type": "sensor",
                "device_class": "power",
                "icon": "mdi:state-machine",
                "entity_category": "diagnostic",
            },
            "control/eos_dc_charge_demand": {
                "value": None,
                "name": "EOS DC Charge Demand",
                "qos": 0,
                "retain": True,
                "unit": "W",
                "type": "sensor",
                "device_class": "power",
                "icon": "mdi:state-machine",
                "entity_category": "diagnostic",
            },
            "control/eos_discharge_allowed": {
                "value": None,
                "name": "EOS Discharge Allowed",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "binary_sensor",
                "device_class": None,
                "value_template": "{{ 'OFF' if 'False' in value else 'ON'}}",
                "icon": "mdi:state-machine",
                "entity_category": "diagnostic",
            },
            "control/eos_discharge_to_grid_demand": {
                "value": None,
                "name": "EOS Discharge To Grid Demand",
                "qos": 0,
                "retain": True,
                "unit": "W",
                "type": "sensor",
                "device_class": "power",
                "icon": "mdi:home-export-outline",
                "entity_category": "diagnostic",
            },
            "control/eos_homeappliance_released": {
                "value": None,
                "name": "EOS Home Appliance Released",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "binary_sensor",
                "device_class": None,
                "value_template": "{{ 'OFF' if 'False' in value else 'ON'}}",
                "icon": "mdi:heat-pump-outline",
            },
            "control/eos_homeappliance_start_hour": {
                "value": None,
                "name": "EOS Home Appliance Start Hour",
                "qos": 0,
                "retain": True,
                "unit": "hour",
                "type": "sensor",
                "device_class": None,
                "icon": "mdi:clock-start",
            },
            "control/eos_homeappliance_start_time": {
                "value": None,
                "name": "EOS Home Appliance Start Time",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "sensor",
                # The companion to start_hour, which is 0-23 and therefore
                # cannot say whether the slot is today or tomorrow.
                "device_class": "timestamp",
                "icon": "mdi:clock-start",
            },
            "control/override_remain_time": {
                "value": None,
                "set_value": None,
                "command_topic": "control/override_remain_time/set",
                "name": "Override Remain Time (HH:MM)",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "select",
                "device_class": None,
                "icon": "mdi:clock-end",
                "options": [
                    "00:30",
                    "01:00",
                    "01:30",
                    "02:00",
                    "02:30",
                    "03:00",
                    "03:30",
                    "04:00",
                    "04:30",
                    "05:00",
                    "05:30",
                    "06:00",
                    "06:30",
                    "07:00",
                    "07:30",
                    "08:00",
                    "08:30",
                    "09:00",
                    "09:30",
                    "10:00",
                    "10:30",
                    "11:00",
                    "11:30",
                    "12:00",
                ],
            },
            "control/override_charge_power": {
                "value": None,
                "set_value": None,
                "command_topic": "control/override_charge_power/set",
                "name": "Override Charge Power",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "number",
                "min": 0,
                "max": 10000,
                "step": 100,
                "device_class": "power",
                "icon": "mdi:power-plug-battery-outline",
                "value_template": "{{ value|int }}",  # Ensures integer display in HA
            },
            "control/override_discharge_power": {
                "value": None,
                "set_value": None,
                "command_topic": "control/override_discharge_power/set",
                "name": "Override Discharge Power",
                "qos": 0,
                "retain": True,
                "unit": "W",
                "type": "number",
                "min": 0,
                "max": 20000,
                "step": 100,
                "device_class": "power",
                "icon": "mdi:home-export-outline",
                "value_template": "{{ value|int }}",
            },
            "control/override_active": {
                "value": None,
                "name": "Override Active",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "binary_sensor",
                "device_class": None,
                "value_template": "{{ 'OFF' if 'False' in value else 'ON'}}",
                "icon": "mdi:autorenew-off",
            },
            "control/override_end_time": {
                "value": None,
                "name": "Override End Time",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "sensor",
                "device_class": "timestamp",
                "icon": "mdi:clock-end",
            },
            "optimization/last_run": {
                "value": None,
                "name": "Last Run",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "sensor",
                "device_class": "timestamp",
                "icon": "mdi:timer-check-outline",
            },
            "optimization/next_run": {
                "value": None,
                "name": "Next Run",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "sensor",
                "device_class": "timestamp",
                "icon": "mdi:timer-play-outline",
            },
            "optimization/state": {
                "value": None,
                "name": "Optimization State",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "sensor",
                "device_class": None,
                "icon": "mdi:state-machine",
            },
            "inverter/special/temperature_inverter": {
                "value": None,
                "name": "Inverter Temperature",
                "qos": 0,
                "retain": True,
                "unit": "°C",
                "type": "sensor",
                "device_class": "temperature",
                "icon": "mdi:thermometer",
                "entity_category": "diagnostic",
            },
            "inverter/special/temperature_ac_module": {
                "value": None,
                "name": "AC Module Temperature",
                "qos": 0,
                "retain": True,
                "unit": "°C",
                "type": "sensor",
                "device_class": "temperature",
                "icon": "mdi:thermometer",
                "entity_category": "diagnostic",
            },
            "inverter/special/temperature_dc_module": {
                "value": None,
                "name": "DC Module Temperature",
                "qos": 0,
                "retain": True,
                "unit": "°C",
                "type": "sensor",
                "device_class": "temperature",
                "icon": "mdi:thermometer",
                "entity_category": "diagnostic",
            },
            "inverter/special/temperature_battery_module": {
                "value": None,
                "name": "Battery Module Temperature",
                "qos": 0,
                "retain": True,
                "unit": "°C",
                "type": "sensor",
                "device_class": "temperature",
                "icon": "mdi:thermometer",
                "entity_category": "diagnostic",
            },
            "inverter/special/fan_control_01": {
                "value": None,
                "name": "Inverter Fan Control 01",
                "qos": 0,
                "retain": True,
                "unit": "%",
                "type": "sensor",
                "device_class": None,
                "icon": "mdi:fan",
                "entity_category": "diagnostic",
            },
            "inverter/special/fan_control_02": {
                "value": None,
                "name": "Inverter Fan Control 02",
                "qos": 0,
                "retain": True,
                "unit": "%",
                "type": "sensor",
                "device_class": None,
                "icon": "mdi:fan",
                "entity_category": "diagnostic",
            },
            "battery/soc": {
                "value": None,
                "name": "State of Charge",
                "qos": 0,
                "retain": True,
                "unit": "%",
                "type": "sensor",
                "device_class": "battery",
                "icon": "mdi:battery",
            },
            "battery/remaining_energy": {
                "value": None,
                "name": "Remaining Energy",
                "qos": 0,
                "retain": True,
                "unit": "Wh",
                "type": "sensor",
                "device_class": "energy",
                "icon": "mdi:home-battery-outline",
            },
            "battery/dyn_max_charge_power": {
                "value": None,
                "name": "Dyn Max Charge Power",
                "qos": 0,
                "retain": True,
                "unit": "W",
                "type": "sensor",
                "device_class": "power",
                "icon": None,
                "entity_category": "diagnostic",
            },
            "battery/stored_energy_price": {
                "value": None,
                "name": "Stored Energy Price",
                "qos": 0,
                "retain": True,
                "unit": "ct/kWh",
                "type": "sensor",
                "device_class": None,
                "icon": "mdi:cash",
            },
            "battery/pv_share": {
                "value": None,
                "name": "PV Share",
                "qos": 0,
                "retain": True,
                "unit": "%",
                "type": "sensor",
                "device_class": None,
                "icon": "mdi:solar-power",
            },
            "battery/soc_min": {
                "value": None,
                "set_value": None,
                "command_topic": "battery/soc_min/set",
                "name": "Battery min SOC",
                "qos": 0,
                "retain": True,
                "unit": "%",
                "type": "number",
                "min": 0,
                "max": 100,
                "step": 1,
                "device_class": None,
                "icon": "mdi:battery-minus-outline",
                "entity_category": "diagnostic",
            },
            "battery/soc_max": {
                "value": None,
                "set_value": None,
                "command_topic": "battery/soc_max/set",
                "name": "Battery max SOC",
                "qos": 0,
                "retain": True,
                "unit": "%",
                "type": "number",
                "min": 0,
                "max": 100,
                "step": 1,
                "device_class": None,
                "icon": "mdi:battery-plus-outline",
                "entity_category": "diagnostic",
            },
            # The options are the profile names, set by update_options() once the
            # profiles are known and again whenever they change.
            "load/profile_today": {
                "value": None,
                "set_value": None,
                "command_topic": "load/profile_today/set",
                "name": "Load Profile Today",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "select",
                "device_class": None,
                "icon": "mdi:home-lightning-bolt-outline",
                "options": ["Standard"],
            },
            "load/profile_tomorrow": {
                "value": None,
                "set_value": None,
                "command_topic": "load/profile_tomorrow/set",
                "name": "Load Profile Tomorrow",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "select",
                "device_class": None,
                "icon": "mdi:home-lightning-bolt",
                "options": ["Standard"],
            },
            "system/update_available": {
                "value": None,
                "name": "Update Available",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "binary_sensor",
                "device_class": "update",
                "icon": "mdi:update",
                "entity_category": "diagnostic",
                "value_template": "{{ 'ON' if value == 'true' else 'OFF' }}",
            },
            "system/current_version": {
                "value": None,
                "name": "Current Version",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "sensor",
                "device_class": None,
                "icon": "mdi:information-outline",
                "entity_category": "diagnostic",
            },
            "system/latest_version": {
                "value": None,
                "name": "Latest Version",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "sensor",
                "device_class": None,
                "icon": "mdi:update",
                "entity_category": "diagnostic",
            },
            "system/update_check_enabled": {
                "value": None,
                "name": "Update Check Enabled",
                "qos": 0,
                "retain": True,
                "unit": None,
                "type": "binary_sensor",
                "device_class": None,
                "icon": "mdi:check-network",
                "entity_category": "diagnostic",
                "value_template": "{{ 'ON' if value == 'true' else 'OFF' }}",
            },
        }

        self.topics_publish_last = {
            key: value.copy() if isinstance(value, dict) else value
            for key, value in self.topics_publish.items()
        }

        # Set Last Will and Testament (LWT)
        self.client.will_set(self.base_topic + "/status", "offline", qos=1, retain=True)

        # Attach event callbacks
        self.on_mqtt_command = on_mqtt_command  # Store the callback
        self.client.on_connect = self.__on_connect
        self.client.on_message = self.__on_message
        self.client.on_disconnect = self.__on_disconnect
        self.client.on_subscribe = self.__on_subscribe

        # start the client loop
        if not self.__connect():
            logger.error("[MQTT] Failed to connect to MQTT broker, disabling MQTT.")
            self.enable_mqtt = False
            self.mqtt_connection_failed = True  # Mark as connection failure
            return
        self.client.loop_start()
        logger.info("[MQTT] Successfully connected to MQTT broker.")

    def __registry_items(self):
        """
        Copy of the topic registry, taken under the registry lock.

        ``register_topics`` adds the managed-load topics on the main thread while
        ``__on_connect`` may be walking the registry on the paho network thread.
        Iterating the dict itself then raises ``RuntimeError: dictionary changed size
        during iteration``, which ends the network thread for good. The entries are
        copied too, so a value changed by another thread cannot change under the
        caller. A topic added after the copy is subscribed and announced by
        ``register_topics`` itself. The lock is released before anything is sent.
        """
        with self._registry_lock:
            return [
                (topic, dict(entry)) for topic, entry in self.topics_publish.items()
            ]

    def __subscribe_needed_topics(self):
        """
        Subscribe to the necessary topics for the MQTT client.
        """
        if self.base_topic:
            for topic, value in self.__registry_items():
                if "command_topic" in value and value["command_topic"]:
                    self.__subscribe(self.base_topic + "/" + value["command_topic"])

    def __on_connect(self, client, userdata, flags, rc):
        """
        Callback for when the client connects to the broker.
        """
        if rc == 0:
            logger.info(
                "[MQTT] Connected to MQTT broker: %s:%d", self.broker, self.port
            )
            self.__subscribe_needed_topics()
            if self.ha_auto_discovery:
                logger.info(
                    "[MQTT] Home Assistant Auto Discovery enabled, sending discovery messages."
                )
                # Publish all offered mqtt discovery config messages
                self.__send_mqtt_discovery_messages()
        else:
            # Handle specific return codes
            if rc == 1:
                logger.error("[MQTT] Connection refused: Incorrect protocol version.")
            elif rc == 2:
                logger.error("[MQTT] Connection refused: Invalid client identifier.")
            elif rc == 3:
                logger.error("[MQTT] Connection refused: Server unavailable.")
            elif rc == 4:
                logger.error("[MQTT] Connection refused: Bad username or password.")
            elif rc == 5:
                logger.error(
                    "[MQTT] Connection refused: Not authorized."
                    " Check username/password or permissions."
                )
            else:
                logger.error(
                    "[MQTT] Connection refused: Unknown error (return code: %d).", rc
                )

    def __on_disconnect(self, client, userdata, rc):
        """
        Callback for when the client disconnects from the broker.
        """
        if rc == 0:
            logger.info("[MQTT] Disconnected from MQTT broker.")
        else:
            logger.warning(
                "[MQTT] Unexpected disconnection from MQTT broker, return code: %d", rc
            )

    def __on_subscribe(self, client, userdata, mid, granted_qos):
        """
        Callback method triggered when the client successfully subscribes to a topic.
        """
        logger.debug("[MQTT] Subscribed to topic with QoS: %s", granted_qos)

    def __on_message(self, client, userdata, msg):
        """
        Callback for when a message is received on a subscribed topic.
        """
        logger.debug(
            "[MQTT] Received message on topic '%s': %s", msg.topic, msg.payload.decode()
        )
        topic = msg.topic.replace(self.base_topic + "/", "", 1).removesuffix("/set")
        definition = self.topics_publish.get(topic, {})

        # Retained messages are re-delivered on every MQTT reconnect and would silently
        # override config values (e.g. soc_min, soc_max) with stale values from a
        # previous session, so they are skipped by default.  Live commands from HA /
        # automations arrive with retain=False and are always processed normally.
        #
        # A topic can opt in: a pushed load forecast is not a config value, and losing
        # it on restart would mean the optimizer plans without it until the sender next
        # publishes - which may be hours.
        if msg.retain and not definition.get("accept_retained"):
            logger.info(
                "[MQTT] Skipping retained message on topic '%s' (value: %s) "
                "- config.yaml takes priority on reconnect.",
                msg.topic,
                msg.payload.decode(),
            )
            return
        if topic in self.topics_publish:
            payload = msg.payload.decode()
            try:
                with self._registry_lock:
                    self.topics_publish[topic]["set_value"] = payload
                logger.info(
                    "[MQTT] message received - set value for topic '%s': %s",
                    topic,
                    payload,
                )
            except KeyError as e:
                logger.error(
                    "[MQTT] KeyError while updating publish topic => %s: %s",
                    topic,
                    e,
                )
            except (TypeError, ValueError) as e:
                logger.error("[MQTT] Error while updating publish topics: %s", e)
            # Map topics to command keys for simplified handling
            topic_command_map = {
                "control/overall_state": "mode",
                "control/override_remain_time": "duration",
                "control/override_charge_power": "charge_power",
                "control/override_discharge_power": "discharge_power",
                "battery/soc_min": "soc_min",
                "battery/soc_max": "soc_max",
                "load/profile_today": "load_profile_today",
                "load/profile_tomorrow": "load_profile_tomorrow",
            }
            if self.on_mqtt_command and topic in topic_command_map:
                self.on_mqtt_command({topic_command_map[topic]: payload})

            handler = definition.get("on_command")
            if handler:
                try:
                    handler(payload)
                except Exception:  # pylint: disable=broad-except
                    # A published message has nowhere to return an error to, and this
                    # runs on the paho network thread - an escaping exception there
                    # takes the client loop down with it.
                    logger.exception(
                        "[MQTT] handler for topic '%s' failed", topic
                    )

    def __connect(self):
        """
        Connect to the MQTT broker.
        """
        try:
            self.client.connect(self.broker, self.port)
            return True
        except mqtt.socket.error as e:
            logger.error(
                "[MQTT] Network error while" + " connecting to MQTT broker %s:%d - %s",
                self.broker,
                self.port,
                e,
            )
            self.enable_mqtt = False
            self.mqtt_connection_failed = True  # Mark as connection failure
        except mqtt.ssl.SSLError as e:
            logger.error(
                "[MQTT] SSL error while" + " connecting to MQTT broker %s:%d - %s",
                self.broker,
                self.port,
                e,
            )
            self.enable_mqtt = False
            self.mqtt_connection_failed = True  # Mark as connection failure
        except Exception as e:
            logger.error(
                "[MQTT] Failed to connect" + " to MQTT broker %s:%d - %s",
                self.broker,
                self.port,
                e,
            )
            self.enable_mqtt = False
            self.mqtt_connection_failed = True  # Mark as connection failure
        return False

    def __publish(self, topic, payload, qos=0, retain=False):
        """
        Publish a message to a topic.

        :param topic: Topic to publish to
        :param payload: Message payload
        :param qos: Quality of Service level (default: 0)
        :param retain: Retain the message (default: False)
        """
        # logger.debug("[MQTT] Publishing message to topic '%s': %s", topic, payload)
        self.client.publish(topic, payload, qos=qos, retain=retain)

    def __subscribe(self, topic, qos=0):
        """
        Subscribe to a topic.

        :param topic: Topic to subscribe to
        :param qos: Quality of Service level (default: 0)
        """
        logger.info("[MQTT] Subscribing to topic '%s' with QoS %d", topic, qos)
        self.client.subscribe(topic, qos=qos)

    def loop_forever(self):
        """
        Start the MQTT client loop to process network traffic and dispatch callbacks.
        """
        logger.info("[MQTT] Starting MQTT client loop.")
        self.client.loop_forever()

    def loop_start(self):
        """
        Start the MQTT client loop in a separate thread.
        """
        logger.info("[MQTT] Starting MQTT client loop in a separate thread.")
        self.client.loop_start()

    def shutdown(self):
        """
        Stop the MQTT client loop.

        Returns quietly when MQTT is disabled: ``__init__`` bails out before it
        creates ``self.client`` in that case, so this used to raise
        ``AttributeError`` and abort the rest of the application's teardown.
        It stayed hidden because the only path that reached it was Ctrl-C —
        ``docker stop`` killed the process outright until SIGTERM was handled.
        """
        if not self.enable_mqtt:
            return
        logger.info("[MQTT] Stopping MQTT client loop.")
        self.client.loop_stop()

    def __publish_topics_on_change(self):
        """
        Publish topics if they have changed since the last publish.

        The caller holds the registry lock, so comparing, publishing and remembering
        happen as one step. Two threads doing this at once could otherwise send an
        older value last while ``topics_publish_last`` already holds the newer one,
        which is then never sent. Publishing under the lock cannot deadlock against
        the network thread: with ``loop_start`` running, ``client.publish`` only
        queues the message (it may briefly take paho's callback mutex), and paho
        >= 2.1 releases that mutex before it runs ``__on_connect`` or
        ``__on_message``, the only callbacks that take the registry lock.
        """
        for topic, value in self.topics_publish.items():
            # Check if the topic is in the last published topics and if the value has changed
            if self.topics_publish_last[topic]["value"] != value["value"]:
                # logger.debug("[MQTT] Topic '%s' has changed, publishing new value: %s",
                # topic, value["value"])
                self.__publish(
                    self.base_topic + "/" + topic,
                    value["value"],
                    value["qos"],
                    value["retain"],
                )
                self.topics_publish_last[topic]["value"] = value["value"]

    def register_topics(self, topics):
        """
        Add topics to the registry after construction.

        The built-in registry is fixed at start-up, but managed loads are configured by
        the user: their ids are only known once the configuration has been read, and
        each one needs its own release, state and temperature entities. Registering them
        here means subscription, change detection and Home Assistant discovery all keep
        working the way they do for the built-in topics, including across a reconnect -
        ``__on_connect`` re-reads the whole registry.

        Each definition is a dict in the same shape as the built-in entries. Two extra
        keys are understood:

        - ``accept_retained``: process retained messages on this topic instead of
          skipping them. Off by default, because a retained value silently overriding a
          configuration setting on every reconnect is the reason retained messages are
          skipped at all - but a pushed load forecast *should* survive a restart.
        - ``on_command``: a callable invoked with the payload string. Managed-load
          commands have nothing to do with the battery control state, so they bypass the
          ``on_mqtt_command`` route entirely.

        Existing topics are never overwritten. Returns the topics actually added.
        """
        if not self.enable_mqtt:
            # With MQTT disabled ``__init__`` returns before the registry is built, so
            # there is nothing to add to and nothing that would ever be published. The
            # caller registers topics unconditionally on purpose - whether MQTT is on
            # is this interface's business, not the caller's.
            return {}

        added = {}
        with self._registry_lock:
            for topic, definition in (topics or {}).items():
                if topic in self.topics_publish:
                    logger.warning(
                        "[MQTT] topic '%s' is already registered"
                        " - ignoring the duplicate",
                        topic,
                    )
                    continue
                entry = {
                    "value": None,
                    "qos": 0,
                    "retain": True,
                    "unit": None,
                    "type": "sensor",
                    "device_class": None,
                    "icon": None,
                    "name": topic,
                }
                entry.update(definition)
                self.topics_publish[topic] = entry
                self.topics_publish_last[topic] = entry.copy()
                added[topic] = dict(entry)
        if not added:
            return added

        logger.info("[MQTT] registered %d additional topic(s)", len(added))
        for topic, entry in added.items():
            if entry.get("command_topic"):
                self.__subscribe(self.base_topic + "/" + entry["command_topic"])
            if self.ha_auto_discovery:
                self.__publish_discovery_for(topic, entry)
        return added

    def update_options(self, topic, options):
        """
        Replace the choices of a registered select and tell Home Assistant.

        A select's options are part of its discovery message, so a list that changes
        at runtime - the load profile names - has to send that message again.
        """
        if not self.enable_mqtt:
            return
        with self._registry_lock:
            entry = self.topics_publish.get(topic)
            if entry is None or entry.get("options") == list(options):
                return
            entry["options"] = list(options)
            entry = dict(entry)
        if self.ha_auto_discovery:
            self.__publish_discovery_for(topic, entry)

    def update_publish_topics(self, topics):
        """
        Update the publish topics with new values.

        :param topics: Dictionary of topics and their new values
        """
        if not self.enable_mqtt:
            # if not self.mqtt_config_enabled:
                # logger.debug(
                #     "[MQTT] MQTT is disabled in configuration, skipping publish."
                # )
            if self.mqtt_connection_failed:
                logger.warning(
                    "[MQTT] MQTT connection to broker %s:%d failed during initialization,"
                    + " skipping publish. Check broker availability and credentials.",
                    self.broker,
                    self.port,
                )
            return
        with self._registry_lock:
            for topic, value in topics.items():
                if topic in self.topics_publish:
                    try:
                        self.topics_publish[topic]["value"] = value["value"]
                    except KeyError as e:
                        logger.error(
                            "[MQTT] KeyError while updating publish topic => %s: %s",
                            topic,
                            e,
                        )
                    except (TypeError, ValueError) as e:
                        logger.error(
                            "[MQTT] Error while updating publish topics: %s", e
                        )
            self.__publish_topics_on_change()

    def __send_mqtt_discovery_messages(self) -> None:
        """Publish all offered mqtt discovery config messages"""
        for topic, value in self.__registry_items():
            self.__publish_discovery_for(topic, value)

    def __publish_discovery_for(self, topic, value) -> None:
        """Publish the Home Assistant discovery message for one registered topic."""
        self.__publish_mqtt_discovery_message(
            value["name"],
            "eos_connect_" + topic.replace("/", "_"),
            value["type"],
            value["device_class"],
            value["unit"],
            self.base_topic + "/" + topic,
            icon=value.get("icon") and value["icon"],
            command_topic=value.get("command_topic")
            and self.base_topic + "/" + value["command_topic"],
            entity_category=value.get("entity_category")
            and value["entity_category"],
            min_value=value.get("min") and value["min"],
            max_value=value.get("max") and value["max"],
            step_value=value.get("step") and value["step"],
            value_template=value.get("value_template") and value["value_template"],
            command_template=value.get("command_template")
            and value["command_template"],
            options=value.get("options") and value["options"],
            json_attributes_template=value.get("json_attributes_template"),
        )

    def __publish_mqtt_discovery_message(
        self,
        name: str,
        unique_id: str,
        item_type: str,
        device_class: str,
        unit_of_measurement: str,
        state_topic: str,
        icon: Optional[str] = None,
        command_topic: Optional[str] = None,
        entity_category: Optional[str] = None,
        min_value=None,
        max_value=None,
        step_value=None,
        initial_value=None,
        options: Optional[str] = None,
        value_template: Optional[str] = None,
        command_template: Optional[str] = None,
        json_attributes_template: Optional[str] = None,
    ) -> None:
        """
        Publish Home Assistant MQTT Auto Discovery message

        Home Assistant MQTT Auto Discovery
        https://www.home-assistant.io/docs/mqtt/discovery/
        item_type = sensor, switch, binary_sensor, select
        device_class = battery, power, energy, temperature, humidity,
                        timestamp, signal_strength, problem, connectivity

        """
        if self.client.is_connected():
            payload = {}
            payload["name"] = name
            payload["unique_id"] = unique_id
            payload["state_topic"] = state_topic
            if value_template:
                payload["value_template"] = value_template
            if json_attributes_template:
                # Attributes from the state topic itself: one message carries both.
                payload["json_attributes_topic"] = state_topic
                payload["json_attributes_template"] = json_attributes_template
            if command_topic:
                payload["command_topic"] = command_topic
            if command_template:
                payload["command_template"] = command_template
            if device_class:
                payload["device_class"] = device_class
            if unit_of_measurement:
                payload["unit_of_measurement"] = unit_of_measurement
            if icon:
                payload["icon"] = icon
            if item_type == "number":
                payload["min"] = min_value
                payload["max"] = max_value
                if step_value:
                    payload["step"] = step_value
                payload["mode"] = "box"
            if entity_category:
                payload["entity_category"] = entity_category
            if initial_value:
                payload["initial"] = initial_value
            if options:
                payload["options"] = options
            device = {
                "identifiers": "EOS_connect",
                "name": "EOS Connect",
                "manufacturer": "ohAnd",
                "model": "EOS_connect",
                "sw_version": __version__,
                "configuration_url": "https://github.com/ohAnd/EOS_connect",
            }
            payload["device"] = device
            logger.debug(
                "[MQTT] Sending HA AD config message for %s",
                self.auto_discover_topic
                + "/"
                + item_type
                + "/"
                + unique_id
                + "/config",
            )
            self.client.publish(
                self.auto_discover_topic
                + "/"
                + item_type
                + "/eos_connect/"
                + unique_id
                + "/config",
                json.dumps(payload),
                retain=True,
            )
