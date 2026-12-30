"""
This module provides the `EvccInterface` class, which serves as an interface to interact
with the Electric Vehicle Charging Controller (EVCC) API. The class enables periodic
fetching of the charging state, charging mode, and detailed vehicle data, and triggers
a callback when either state or mode changes.

Classes:
    EvccInterface: A class to interact with the EVCC API, manage charging state, mode,
                   and detailed data updates, and handle state change callbacks.

Dependencies:
    - logging: For logging messages and errors.
    - threading: For managing background threads.
    - time: For implementing delays in the update loop.
    - requests: For making HTTP requests to the EVCC API.

Usage:
    Create an instance of the `EvccInterface` class by providing the EVCC API URL,
    an optional update interval, and a callback function to handle charging state or
    mode changes. The class will automatically start a background thread to periodically
    fetch the charging state, mode, and detailed data from the API.
"""

import logging
import threading
import time
import requests
from packaging.version import parse as parse_version, InvalidVersion

logger = logging.getLogger("__main__")
logger.info("[EVCC] loading module ")

# mapping of charging modes to their priorities:
# off: 0, pv: 1, pvmin: 2, now: 3
CHARGING_MODE_PRIORITY = {
    "off": 0,
    "pv": 1,
    "minpv": 2,
    "pv+now": 3,
    "minpv+now": 4,
    "pv+plan": 5,
    "minpv+plan": 6,
    "now": 7,
}

# EVCC >= this version replaced loadpoint modes "pv"/"minpv" with "smart" + "alwaysCharge"
NEW_MODE_API_MIN_VERSION = "0.316.0"

# EVCC >= this version renamed battery mode "hold" to "holddischarge" and rejects the old name
HOLDDISCHARGE_MIN_VERSION = "0.320.0"
BATTERY_HOLD_MODE_NEW = "holddischarge"
BATTERY_HOLD_MODE_LEGACY = "hold"

# raw loadpoint mode values understood without translation
LEGACY_MODES = ("off", "pv", "minpv", "now")

# EVCC battery modes that mean EVCC is holding or driving the battery right now.
# "normal" and "unknown" leave it to the inverter. Names as EVCC publishes them in
# /api/state (api.BatteryMode, lower-cased).
EVCC_BATTERY_CONTROL_MODES = ("holddischarge", "charge", "holdcharge", "discharge")


def evcc_battery_control(state):
    """What EVCC itself does with the home battery, read from its state document.

    EVCC can control a battery it has a Modbus or API connection to - a GEN24, a
    Victron - on its own: lock discharge while a vehicle (or a heat pump on its
    price limit) charges, or charge from the grid below a price limit. When EOS
    Connect controls the same battery through the inverter, the two overwrite
    each other, and which one wins is up to the inverter (#438).

    Returns:
        ``(mode, settings)``: the battery mode EVCC is applying right now, or None
        while it leaves the battery alone; and the EVCC settings that make it
        take control, as short labels - empty when none is on.
    """
    if not isinstance(state, dict):
        return None, ()

    mode = state.get("batteryMode")
    if mode not in EVCC_BATTERY_CONTROL_MODES:
        mode = None

    settings = []
    if state.get("batteryDischargeControl") is True:
        settings.append("discharge lock while charging")
    limit = state.get("batteryGridChargeLimit")
    if isinstance(limit, (int, float)) and not isinstance(limit, bool):
        settings.append(f"grid charging below {limit:g}")
    return mode, tuple(settings)


class EvccInterface:
    """
    EvccInterface is a class that provides an interface to interact with the EVCC
    (Electric Vehicle Charging Controller) API.
    It periodically fetches the charging state and mode, and triggers a callback when
    either the state or mode changes.

    Attributes:
        last_known_charging_state (bool): The last known charging state.
        last_known_charging_mode (str): The last known charging mode.
        on_charging_state_change (callable): A callback function to be called when
                                             the charging state or mode changes.
        _update_thread (threading.Thread):   The background thread for updating
                                             the charging state and mode.
        _stop_event (threading.Event):       An event to signal the thread to stop.

    Methods:
        __init__(url, update_interval=15, on_charging_state_change=None):
        get_charging_state():
        get_charging_mode():
        start_update_service():
        shutdown():
        _update_charging_state_loop():
        __request_charging_state():
            Fetches the EVCC state from the API and updates the charging state and mode.
        fetch_evcc_state_via_api():
    """

    def __init__(
        self,
        url,
        ext_bat_mode=False,
        update_interval=15,
        on_charging_state_change=None,
        watch_battery_control=False,
    ):
        """
        Initializes the EVCC interface and starts the update service.

        Args:
            url (str): The base URL for the EVCC API.
            ext_bat_mode (bool, optional): Enables external battery mode. Defaults to False.
            update_interval (int, optional): The interval (in seconds) for updating
            the charging state. Defaults to 15.
            on_charging_state_change (callable, optional): A callback function to be called
            when the charging state or mode changes. Defaults to None.
            watch_battery_control (bool, optional): EOS Connect controls the battery
            through an inverter of its own, so EVCC controlling it as well is a
            conflict worth a warning. Defaults to False.
        """
        self.url = url
        self.last_known_charging_state = False
        # off, pv, pvmin, now
        self.last_known_charging_mode = None
        self.current_detail_data_list = [
            {
                "connected": False,
                "charging": False,
                "mode": "off",
                "chargeDuration": 0,
                "chargeRemainingDuration": 0,
                "chargedEnergy": 0,
                "chargeRemainingEnergy": 0,
                "sessionEnergy": 0,
                "vehicleSoc": 0,
                "vehicleRange": 0,
                "vehicleOdometer": 0,
                "vehicleName": "",
                "smartCostActive": False,
                "planActive": False,
            }
        ]
        self.external_battery_mode_en = ext_bat_mode
        self.external_battery_mode = "off"  # Default mode
        self.watch_battery_control = watch_battery_control
        self._battery_control_reported = (None, ())  # last (mode, settings) logged

        # Initialize with safe defaults
        self.last_known_charging_state = False
        self.last_known_charging_mode = "off"
        self.current_detail_data_list = self.__get_default_detail_data()

        self.evcc_version = None  # Placeholder for EVCC version if needed
        self.uses_new_mode_labels = False  # True once smart/alwaysCharge scheme is detected
        self._unknown_modes_warned = set()  # avoid log spam for unrecognized mode values
        self._heating_loadpoints_logged = set()  # titles of skipped heating loadpoints
        # battery mode name for "avoid discharge"; unknown version -> assume current EVCC
        self.battery_hold_mode = BATTERY_HOLD_MODE_NEW

        self.update_interval = update_interval
        self.on_charging_state_change = on_charging_state_change  # Store the callback
        self._update_thread = None
        self._stop_event = threading.Event()

        check_result = self.__check_config()
        if check_result is False:
            logger.error("[EVCC] Invalid configuration. Update service not started.")
            return
        elif check_result == 2:
            logger.info("[EVCC] Not configured. Update service not started.")
            return
        self.start_update_service()

    def __check_config(self):
        """
        Checks if the configuration is valid.
        """
        if not self.url or self.url == "http://yourEVCCserver:7070":
            logger.info("[EVCC] URL is not set. Assuming no evcc connection is needed.")
            if self.external_battery_mode_en:
                logger.error(
                    "[EVCC] External battery mode is enabled, but no EVCC URL is set."
                )
                return False
            return 2
        # check reachability of the EVCC server
        try:
            response = requests.get(self.url, timeout=5)
            if response.status_code != 200:
                logger.error(
                    "[EVCC] Unable to reach EVCC server at %s. Status code: %s",
                    self.url,
                    response.status_code,
                )
                return False
            response_api = requests.get(self.url + "/api/state", timeout=5)
            # check if the first entry in JSON is "result"
            if response_api.status_code == 200:
                if "result" in response_api.json():
                    self.evcc_version = (
                        response_api.json().get("result", {}).get("version", None)
                    )
                    logger.info(
                        "[EVCC] Successfully connected to EVCC server at %s. Old API Version: %s",
                        self.url,
                        self.evcc_version,
                    )
                else:  # assume new API version
                    self.evcc_version = response_api.json().get("version", None)
                    logger.info(
                        "[EVCC] Successfully connected to EVCC server at %s. New API Version: %s",
                        self.url,
                        self.evcc_version,
                    )
                self.__update_uses_new_mode_labels_from_version()
                self.__update_battery_hold_mode_from_version()
            return True
        except requests.exceptions.ConnectionError as e:
            logger.error(
                "[EVCC] Connection error while checking EVCC server reachability: %s"
                + "\n[EVCC] anyway ... starting loop and retrying...",
                e,
            )
            return True
        except requests.exceptions.Timeout as e:
            logger.error(
                "[EVCC] Timeout while checking EVCC server reachability: %s", e
            )
            return False
        except requests.exceptions.HTTPError as e:
            logger.error(
                "[EVCC] HTTP error while checking EVCC server reachability: %s", e
            )
            return False
        except requests.exceptions.RequestException as e:
            logger.error(
                "[EVCC] Unexpected error while checking EVCC server reachability: %s", e
            )
            return False

    def __update_uses_new_mode_labels_from_version(self):
        """
        Updates uses_new_mode_labels by comparing evcc_version to NEW_MODE_API_MIN_VERSION.
        """
        if not self.evcc_version:
            return
        try:
            if parse_version(self.evcc_version) >= parse_version(NEW_MODE_API_MIN_VERSION):
                self.uses_new_mode_labels = True
        except InvalidVersion:
            logger.warning(
                "[EVCC] Unable to parse EVCC version '%s' for mode-scheme detection.",
                self.evcc_version,
            )

    def __update_battery_hold_mode_from_version(self):
        """
        Picks the battery mode name for "avoid discharge" by comparing evcc_version to
        HOLDDISCHARGE_MIN_VERSION. Unknown or unparsable versions keep the current choice;
        a 400 from EVCC switches it at runtime.
        """
        if not self.evcc_version:
            return
        try:
            if parse_version(self.evcc_version) >= parse_version(HOLDDISCHARGE_MIN_VERSION):
                self.battery_hold_mode = BATTERY_HOLD_MODE_NEW
            else:
                self.battery_hold_mode = BATTERY_HOLD_MODE_LEGACY
        except InvalidVersion:
            logger.warning(
                "[EVCC] Unable to parse EVCC version '%s' for battery mode detection.",
                self.evcc_version,
            )

    def __translate_loadpoint_mode(self, loadpoint):
        """
        Translates a raw loadpoint mode into the legacy vocabulary used internally.

        EVCC >= 0.316.0 reports "smart" instead of "pv"/"minpv", using the additional
        "alwaysCharge" flag to distinguish between them:
            - mode "smart" + alwaysCharge on  -> legacy "minpv"
            - mode "smart" + alwaysCharge off -> legacy "pv"
        Older EVCC versions ("off", "pv", "minpv", "now") pass through unchanged.
        """
        raw_mode = loadpoint.get("mode", "off")
        if raw_mode == "smart":
            self.uses_new_mode_labels = True  # confirmed from live data, regardless of version
            always_charge = loadpoint.get("alwaysCharge", False)
            if isinstance(always_charge, str):
                always_charge = always_charge.strip().lower() == "on"
            return "minpv" if always_charge else "pv"
        if raw_mode in LEGACY_MODES:
            return raw_mode
        if raw_mode not in self._unknown_modes_warned:
            self._unknown_modes_warned.add(raw_mode)
            logger.warning(
                "[EVCC] Unrecognized loadpoint mode '%s'. Falling back to 'off'.", raw_mode
            )
        return "off"

    def __drop_heating_loadpoints(self, loadpoints):
        """
        Returns the loadpoints without heating devices (heat pumps, heating rods).

        EVCC runs heaters as loadpoints flagged with "chargerFeatureHeating". They are
        always connected and draw power whenever they heat, so counting them would make
        EOS Connect see a car charging - "fast" while a smart price limit boosts them -
        and lock the home battery for it.
        """
        kept = []
        for loadpoint in loadpoints:
            if loadpoint.get("chargerFeatureHeating", False) is True:
                title = loadpoint.get("title", "")
                if title not in self._heating_loadpoints_logged:
                    self._heating_loadpoints_logged.add(title)
                    logger.info(
                        "[EVCC] Ignoring heating loadpoint '%s' - not a vehicle", title
                    )
                continue
            kept.append(loadpoint)
        return kept

    def __normalize_loadpoints(self, loadpoints):
        """
        Returns a copy of loadpoints with each "mode" translated to the legacy vocabulary.
        """
        return [
            {**loadpoint, "mode": self.__translate_loadpoint_mode(loadpoint)}
            for loadpoint in loadpoints
        ]

    def get_mode_style(self):
        """
        Returns "smart" if the connected EVCC instance uses the new mode scheme, else "legacy".
        """
        return "smart" if self.uses_new_mode_labels else "legacy"

    def __get_default_detail_data(self):
        """
        Returns default detail data when EVCC is unreachable.
        """
        return [
            {
                "connected": False,
                "charging": False,
                "mode": "off",
                "chargeDuration": 0,
                "chargeRemainingDuration": 0,
                "chargedEnergy": 0,
                "chargeRemainingEnergy": 0,
                "sessionEnergy": 0,
                "vehicleSoc": 0,
                "vehicleRange": 0,
                "vehicleOdometer": 0,
                "vehicleName": "",
                "smartCostActive": False,
                "planActive": False,
            }
        ]

    def get_charging_state(self):
        """
        Returns the last known charging state.
        """
        return self.last_known_charging_state

    def get_charging_mode(self):
        """
        Returns the last known charging mode.
        """
        return self.last_known_charging_mode

    def get_current_detail_data(self):
        """
        Returns the current detail data of the EVCC.
        """
        return self.current_detail_data_list

    def start_update_service(self):
        """
        Starts the background thread to periodically update the charging state.
        """
        if self._update_thread is None or not self._update_thread.is_alive():
            self._stop_event.clear()
            self._update_thread = threading.Thread(
                target=self._update_charging_state_loop, daemon=True
            )
            self._update_thread.start()
            logger.info("[EVCC] Update service started.")

    def shutdown(self):
        """
        Stops the background thread and shuts down the update service.
        """
        if self.external_battery_mode_en:
            self.__disable_external_battery_mode()
        if self._update_thread and self._update_thread.is_alive():
            self._stop_event.set()
            self._update_thread.join()
            logger.info("[EVCC] Update service stopped.")

    def _update_charging_state_loop(self):
        """
        The loop that runs in the background thread to update the charging state.
        """
        while not self._stop_event.is_set():
            try:
                data = self.__fetch_evcc_state_via_api()
                if data and self.watch_battery_control:
                    self.check_battery_control(data)
                result = self.__get_evcc_loadpoints_vehicles(data)
                if result is None:
                    # EVCC server unreachable, use last known values and continue
                    logger.warning("[EVCC] Server unreachable, using last known values")
                    # Skip this iteration but don't break the loop
                    sleep_interval = self.update_interval
                    while sleep_interval > 0:
                        if self._stop_event.wait(min(1, sleep_interval)):
                            return
                        sleep_interval -= 1
                    continue

                loadpoints, vehicles = result
                loadpoints = self.__normalize_loadpoints(
                    self.__drop_heating_loadpoints(loadpoints)
                )
                self.__get_states_of_loadpoints(loadpoints, vehicles)

                sum_states = self.__get_states_modes_of_connected_loadpoints(loadpoints)
                self.__get_summerized_charging_state_n_mode(sum_states)

                if (
                    self.external_battery_mode_en
                    and self.external_battery_mode != "off"
                ):
                    # Set the external battery mode if it is set
                    self.__set_external_battery_mode_loop()
            except (
                requests.exceptions.RequestException,
                ValueError,
                KeyError,
                TypeError,
            ) as e:
                logger.error(
                    "[EVCC] Error while updating charging state: %s."
                    + " Continuing with last known values",
                    e,
                )
            # Wait in one-second chunks so a stop is acted on at once: Event.wait()
            # returns the moment the event is set, where the time.sleep() this used
            # to call could not be woken and held the thread for the rest of it.
            sleep_interval = self.update_interval
            while sleep_interval > 0:
                if self._stop_event.wait(min(1, sleep_interval)):
                    return  # Exit immediately if stop event is set
                sleep_interval -= 1

    def __get_evcc_loadpoints_vehicles(self, data):
        if not data or not isinstance(data.get("loadpoints"), list):
            logger.error("[EVCC] Invalid or missing loadpoints in the response.")
            return None

        # keep an empty list (instead of None) so downstream loops stay safe
        loadpoints = data.get("loadpoints") or []

        vehicles = data.get("vehicles")
        if not isinstance(vehicles, dict):
            vehicles = {}

        return loadpoints, vehicles

    def __get_states_modes_of_connected_loadpoints(self, loadpoints):
        # check if there are more than one loadpoints
        collected_states_modes = []
        if len(loadpoints) > 0:
            # check for connected loadpoints
            for lp in loadpoints:
                if lp.get("connected", False):
                    # logger.info("[EVCC] Using connected loadpoint: %s", lp.get("title"))
                    collected_states_modes.append(
                        {
                            "charging": lp.get("charging", False),
                            "mode": lp.get("mode", "off"),
                            "smartCostActive": lp.get("smartCostActive", False),
                            "planActive": lp.get("planActive", False),
                        }
                    )
        # logger.debug(
        #     "[EVCC] Collected states and modes from connected loadpoints: %s",
        #     collected_states_modes,
        # )
        return collected_states_modes

    def __get_summerized_charging_state_n_mode(self, collected_states_modes):

        sum_mode_priority = 0
        sum_charging_mode = "off"
        sum_charging_state = False
        for entry in collected_states_modes:
            if entry["charging"]:
                mode = entry["mode"]
                sum_charging_state = True
                if mode in ("pv", "minpv") and entry.get("smartCostActive", False):
                    mode = mode + "+now"
                if mode in ("pv", "minpv") and entry.get("planActive", False):
                    mode = mode + "+plan"
                if sum_mode_priority < CHARGING_MODE_PRIORITY[mode]:
                    sum_mode_priority = CHARGING_MODE_PRIORITY[mode]
                    sum_charging_mode = mode
        # if no loadpoints are charging, set charging mode to the first one
        if sum_charging_state is False:
            sum_charging_mode = (
                collected_states_modes[0]["mode"] if collected_states_modes else "off"
            )
            if sum_charging_mode in ("pv", "minpv") and collected_states_modes[0].get(
                "smartCostActive", False
            ):
                sum_charging_mode = sum_charging_mode + "+now"
            if sum_charging_mode in ("pv", "minpv") and collected_states_modes[0].get(
                "planActive", False
            ):
                sum_charging_mode = sum_charging_mode + "+plan"

            # logger.debug(
            #     "[EVCC] No charging loadpoints found."
            #     + " Setting charging mode to first connected loadpoint."
            # )

        # Check if the charging state has changed
        if sum_charging_state != self.last_known_charging_state:
            logger.info("[EVCC] SUM Charging state changed to: %s", sum_charging_state)
            self.last_known_charging_state = sum_charging_state
            # Trigger the callback if provided
            if self.on_charging_state_change:
                self.on_charging_state_change(sum_charging_state)

        # logger.debug(
        #     "[EVCC] SUM Charging state: %s - Charging mode: %s - SmartCostActive: %s",
        #     sum_charging_state,
        #     sum_charging_mode,
        #     sum_smart_cost_active,
        # )
        # Check if the charging state has changed
        if sum_charging_mode != self.last_known_charging_mode:
            logger.info("[EVCC] SUM Charging mode changed to: %s", sum_charging_mode)
            self.last_known_charging_mode = sum_charging_mode
            # Trigger the callback if provided
            if self.on_charging_state_change:
                self.on_charging_state_change(sum_charging_state)

        return sum_charging_state, sum_charging_mode

    def __get_states_of_loadpoints(self, loadpoints, vehicles):
        """
        Fetches the EVCC state from the API and updates the charging state and mode.
        """
        self.current_detail_data_list = []
        if not loadpoints:
            # Preserve a safe default when EVCC returns no loadpoints
            self.current_detail_data_list = self.__get_default_detail_data()
            return False
        for loadpoint in loadpoints:
            vehicle_name = vehicles.get(loadpoint.get("vehicleName", ""), {}).get(
                "title", ""
            )
            mode = loadpoint.get("mode", "off")
            if mode in ("pv", "minpv") and loadpoint.get("smartCostActive", False):
                mode = mode + "+now"
            if mode in ("pv", "minpv") and loadpoint.get("planActive", False):
                mode = mode + "+plan"
            detail_data = {
                "connected": loadpoint.get("connected", False),
                "charging": loadpoint.get("charging", False),
                "mode": mode,
                "chargeDuration": loadpoint.get("chargeDuration", 0),
                "chargeRemainingDuration": loadpoint.get("chargeRemainingDuration", 0),
                "chargedEnergy": loadpoint.get("chargedEnergy", 0),
                "chargeRemainingEnergy": loadpoint.get("chargeRemainingEnergy", 0),
                "sessionEnergy": loadpoint.get("sessionEnergy", 0),
                "vehicleSoc": loadpoint.get("vehicleSoc", 0),
                "vehicleRange": loadpoint.get("vehicleRange", 0),
                "vehicleOdometer": loadpoint.get("vehicleOdometer", 0),
                "vehicleName": vehicle_name,
                "smartCostActive": loadpoint.get("smartCostActive", False),
                "planActive": loadpoint.get("planActive", False),
            }
            self.current_detail_data_list.append(detail_data)
        return True

    def __fetch_evcc_state_via_api(self):
        """
        Fetches the state of the EVCC (Electric Vehicle Charging Controller) via its API.

        This method sends a GET request to the EVCC API endpoint to retrieve the current state.
        If the request is successful, the response is parsed as JSON and returned.
        In case of a timeout or other request-related errors, the method logs the error and
        returns None.

        Returns:
            dict: The JSON response from the EVCC API containing the state information,
                  or None if the request fails or times out.
        """
        evcc_url = self.url + "/api/state"
        # logger.debug("[EVCC] fetching evcc state with url: %s", evcc_url)
        try:
            response = requests.get(evcc_url, timeout=6)
            response.raise_for_status()

            if "result" in response.json():
                data = response.json()["result"]
            else:
                data = response.json()
            # logger.debug("[EVCC] successfully fetched EVCC state")
            return data
        except requests.exceptions.Timeout:
            logger.error("[EVCC] Request timed out while fetching EVCC state.")
            return None  # Default SOC value in case of timeout
        except requests.exceptions.RequestException as e:
            logger.error(
                "[EVCC] Request failed while fetching EVCC state. Error: %s.", e
            )
            return None  # Default SOC value in case of request failure

    def check_battery_control(self, state):
        """Warn once when EVCC starts controlling the battery EOS Connect controls.

        Logged on a change only - the state is polled every few seconds, and a
        warning that repeats at that rate buries everything else in the alerts
        panel. A setting switched on in EVCC warns even while it is idle: it is
        what takes the battery over the next time a car or heat pump charges,
        and that is when nobody is looking.
        """
        mode, settings = evcc_battery_control(state)
        if (mode, settings) == self._battery_control_reported:
            return
        self._battery_control_reported = (mode, settings)

        if mode is None and not settings:
            logger.info("[EVCC] EVCC no longer controls the home battery.")
            return

        what = []
        if mode is not None:
            what.append(f"battery mode '{mode}' active")
        if settings:
            what.append("enabled in EVCC: " + ", ".join(settings))
        logger.warning(
            "[EVCC] EVCC controls the home battery too (%s). EOS Connect controls it "
            "through the inverter, and the two override each other - turn EVCC's "
            "battery control off so only one system manages the battery. "
            "| ACTION REQUIRED",
            "; ".join(what),
        )

    def set_external_battery_mode(self, mode):
        """
        Sets the external battery mode in the EVCC.

        Args:
            mode (str): The external battery mode to set. Can be one of:
                        "avoid_discharge", "discharge_allowed", "force_charge".
        """
        if mode not in ["avoid_discharge", "discharge_allowed", "force_charge", "off"]:
            logger.error(
                "[EVCC] Invalid external battery mode: %s. "
                + "Expected one of ['avoid_discharge', 'discharge_allowed',"
                + " 'force_charge', 'off'].",
                mode,
            )
        elif mode == "off":
            self.__disable_external_battery_mode()
            logger.info("[EVCC] External battery mode disabled.")
        else:
            self.external_battery_mode = mode

    def get_current_external_battery_mode(self):
        """
        Retrieves the current external battery mode from the EVCC.
        """
        return self.external_battery_mode

    def __disable_external_battery_mode(self):
        """
        Disables the external battery mode in the EVCC.
        """
        evcc_url = self.url + "/api/batterymode"
        try:
            response = requests.delete(evcc_url, timeout=6)
            response.raise_for_status()
            logger.info("[EVCC] External battery mode disabled. response: %s", response)
        except requests.exceptions.RequestException as e:
            logger.error(
                "[EVCC] Request failed while disabling external battery mode. Error: %s.",
                e,
            )

    def __set_external_battery_mode_loop(self):
        """
        Sets the external battery mode in a loop until the mode is set successfully.

        Args:
            mode (str): The external battery mode to set. Can be one of:
                        "avoid_discharge", "discharge_allowed", "force_charge".
        """
        if self.external_battery_mode == "avoid_discharge":
            self.__set_external_battery_mode_avoid_discharge()
        elif self.external_battery_mode == "discharge_allowed":
            self.__set_external_battery_mode_discharge_allowed()
        elif self.external_battery_mode == "force_charge":
            self.__set_external_battery_mode_force_charge()
        else:
            logger.error(
                "[EVCC] Invalid external battery mode: %s. "
                + "Expected one of ['avoid_discharge', 'discharge_allowed', 'force_charge'].",
                self.external_battery_mode,
            )

    def __set_external_battery_mode_avoid_discharge(self):
        """
        Enables the external battery mode with AVOID DISCHARGE in the EVCC.
        """
        try:
            response = requests.post(
                self.url + "/api/batterymode/" + self.battery_hold_mode, timeout=6
            )
            if response.status_code == 400:
                # EVCC renamed "hold" to "holddischarge" in 0.320.0 - try the other name
                other_mode = (
                    BATTERY_HOLD_MODE_LEGACY
                    if self.battery_hold_mode == BATTERY_HOLD_MODE_NEW
                    else BATTERY_HOLD_MODE_NEW
                )
                retry = requests.post(
                    self.url + "/api/batterymode/" + other_mode, timeout=6
                )
                if retry.ok:
                    logger.info(
                        "[EVCC] Battery mode '%s' rejected, using '%s' from now on.",
                        self.battery_hold_mode,
                        other_mode,
                    )
                    self.battery_hold_mode = other_mode
                    response = retry
            response.raise_for_status()
            logger.debug(
                "[EVCC] External battery mode set AVOID DISCHARGE. response: %s",
                response,
            )
        except requests.exceptions.RequestException as e:
            logger.error(
                "[EVCC] Request failed while enabling external battery mode. Error: %s.",
                e,
            )

    def __set_external_battery_mode_discharge_allowed(self):
        """
        Enables the external battery mode with DISCHARGE ALLOWED in the EVCC.
        """
        evcc_url = self.url + "/api/batterymode/normal"
        try:
            response = requests.post(evcc_url, timeout=6)
            response.raise_for_status()
            logger.debug(
                "[EVCC] External battery mode set DISCHARGE ALLOWED. response: %s",
                response,
            )
        except requests.exceptions.RequestException as e:
            logger.error(
                "[EVCC] Request failed while enabling external battery mode. Error: %s.",
                e,
            )

    def __set_external_battery_mode_force_charge(self):
        """
        Enables the external battery mode with FORCE CHARGE in the EVCC.
        """
        evcc_url = self.url + "/api/batterymode/charge"
        try:
            response = requests.post(evcc_url, timeout=6)
            response.raise_for_status()
            logger.debug(
                "[EVCC] External battery mode set FORCE CHARGE. response: %s", response
            )
        except requests.exceptions.RequestException as e:
            logger.error(
                "[EVCC] Request failed while enabling external battery mode. Error: %s.",
                e,
            )
