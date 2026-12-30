"""
Unit tests for the EvccInterface class in src.interfaces.evcc_interface.

Focused on the loadpoint mode translation needed to support EVCC >= 0.316.0's
"smart" + "alwaysCharge" mode scheme alongside the legacy "pv"/"minpv" scheme
(see GitHub issue #307), and on the battery mode rename "hold" -> "holddischarge"
in EVCC 0.320.0 (see GitHub issue #405).
"""

from unittest.mock import MagicMock
import pytest
from src.interfaces import evcc_interface as evcc_module
from src.interfaces.evcc_interface import (
    EvccInterface,
    NEW_MODE_API_MIN_VERSION,
    evcc_battery_control,
    HOLDDISCHARGE_MIN_VERSION,
)

# Accessing protected members is fine in white-box tests.
# pylint: disable=protected-access

PLACEHOLDER_URL = "http://yourEVCCserver:7070"


@pytest.fixture
def evcc_interface():
    """
    Returns an EvccInterface instance without a live EVCC connection or background thread.
    """
    return EvccInterface(PLACEHOLDER_URL)


def _loadpoint(mode, **overrides):
    """
    Builds a minimal raw loadpoint dict as returned by EVCC's /api/state.
    """
    data = {"mode": mode, "connected": True, "charging": True}
    data.update(overrides)
    return data


def test_smart_mode_with_always_charge_on_translates_to_minpv(evcc_interface):
    """smart + alwaysCharge on maps to legacy minpv."""
    lp = _loadpoint("smart", alwaysCharge="on")
    assert evcc_interface._EvccInterface__translate_loadpoint_mode(lp) == "minpv"


def test_smart_mode_with_always_charge_off_translates_to_pv(evcc_interface):
    """smart + alwaysCharge off maps to legacy pv."""
    lp = _loadpoint("smart", alwaysCharge="off")
    assert evcc_interface._EvccInterface__translate_loadpoint_mode(lp) == "pv"


def test_smart_mode_without_always_charge_field_translates_to_pv(evcc_interface):
    """Missing alwaysCharge is treated as off."""
    lp = _loadpoint("smart")
    assert evcc_interface._EvccInterface__translate_loadpoint_mode(lp) == "pv"


def test_always_charge_boolean_true_is_treated_as_on(evcc_interface):
    """alwaysCharge may be a real bool instead of the string 'on'."""
    lp = _loadpoint("smart", alwaysCharge=True)
    assert evcc_interface._EvccInterface__translate_loadpoint_mode(lp) == "minpv"


@pytest.mark.parametrize("legacy_mode", ["off", "pv", "minpv", "now"])
def test_legacy_modes_pass_through_unchanged(evcc_interface, legacy_mode):
    """Older EVCC mode strings must not be altered."""
    lp = _loadpoint(legacy_mode)
    assert evcc_interface._EvccInterface__translate_loadpoint_mode(lp) == legacy_mode


def test_unknown_mode_falls_back_to_off_without_raising(evcc_interface):
    """A future/unexpected mode string must degrade safely instead of crashing."""
    lp = _loadpoint("totally_new_future_mode")
    assert evcc_interface._EvccInterface__translate_loadpoint_mode(lp) == "off"


def test_smart_mode_marks_uses_new_mode_labels(evcc_interface):
    """Observing a raw 'smart' mode flips the UI label style, regardless of version info."""
    assert evcc_interface.get_mode_style() == "legacy"
    evcc_interface._EvccInterface__translate_loadpoint_mode(
        _loadpoint("smart", alwaysCharge="on")
    )
    assert evcc_interface.get_mode_style() == "smart"


def test_normalize_loadpoints_translates_mode_and_preserves_other_fields(evcc_interface):
    """Normalization only rewrites 'mode' and leaves every other loadpoint field intact."""
    loadpoints = [_loadpoint("smart", alwaysCharge="on", title="Carport")]
    normalized = evcc_interface._EvccInterface__normalize_loadpoints(loadpoints)
    assert normalized[0]["mode"] == "minpv"
    assert normalized[0]["title"] == "Carport"
    assert loadpoints[0]["mode"] == "smart"  # original input left untouched


@pytest.mark.parametrize(
    "version,expected_style",
    [
        ("0.315.0", "legacy"),
        ("0.316.0", "smart"),
        ("0.320.1", "smart"),
        (None, "legacy"),
        ("not-a-version", "legacy"),
    ],
)
def test_mode_style_from_version(evcc_interface, version, expected_style):
    """UI label style is derived from the EVCC version when available."""
    evcc_interface.evcc_version = version
    evcc_interface._EvccInterface__update_uses_new_mode_labels_from_version()
    assert evcc_interface.get_mode_style() == expected_style


def test_new_mode_api_min_version_constant_is_expected_value():
    """Guards against accidental changes to the documented threshold version."""
    assert NEW_MODE_API_MIN_VERSION == "0.316.0"


def test_end_to_end_smart_loadpoint_does_not_raise_and_normalizes(evcc_interface):
    """Full ingestion path (as used by the update loop) must not raise KeyError on 'smart'."""
    raw_loadpoints = [_loadpoint("smart", alwaysCharge="on", vehicleName="")]
    normalized = evcc_interface._EvccInterface__normalize_loadpoints(raw_loadpoints)

    evcc_interface._EvccInterface__get_states_of_loadpoints(normalized, {})
    sum_states = evcc_interface._EvccInterface__get_states_modes_of_connected_loadpoints(
        normalized
    )
    evcc_interface._EvccInterface__get_summerized_charging_state_n_mode(sum_states)

    assert evcc_interface.get_charging_mode() == "minpv"
    assert evcc_interface.get_current_detail_data()[0]["mode"] == "minpv"


# --- battery mode "hold" -> "holddischarge" (EVCC 0.320.0, issue #405) ---


@pytest.mark.parametrize(
    "version,expected_mode",
    [
        ("0.319.1", "hold"),
        ("0.320.0", "holddischarge"),
        ("0.321.2", "holddischarge"),
        (None, "holddischarge"),
        ("not-a-version", "holddischarge"),
    ],
)
def test_battery_hold_mode_from_version(evcc_interface, version, expected_mode):
    """The avoid-discharge mode name follows the EVCC version; unknown -> current EVCC."""
    evcc_interface.evcc_version = version
    evcc_interface._EvccInterface__update_battery_hold_mode_from_version()
    assert evcc_interface.battery_hold_mode == expected_mode


def test_holddischarge_min_version_constant_is_expected_value():
    """Guards against accidental changes to the threshold version."""
    assert HOLDDISCHARGE_MIN_VERSION == "0.320.0"


def _fake_post(accepted_modes):
    """requests.post stand-in: 200 for accepted battery modes, 400 otherwise."""

    def post(url, timeout=None):  # pylint: disable=unused-argument
        response = MagicMock()
        response.status_code = 200 if url.rsplit("/", 1)[-1] in accepted_modes else 400
        response.ok = response.status_code == 200
        if response.status_code == 400:
            response.raise_for_status.side_effect = evcc_module.requests.HTTPError(
                "400 Client Error"
            )
        return response

    return MagicMock(side_effect=post)


def _avoid_discharge(evcc_interface):
    evcc_interface._EvccInterface__set_external_battery_mode_avoid_discharge()


@pytest.mark.parametrize("start_mode", ["hold", "holddischarge"])
def test_avoid_discharge_uses_known_mode_with_single_request(
    evcc_interface, monkeypatch, start_mode
):
    """When the mode name already fits the server, exactly one request is sent."""
    post = _fake_post({start_mode})
    monkeypatch.setattr(evcc_module.requests, "post", post)
    evcc_interface.url = "http://evcc:7070"
    evcc_interface.battery_hold_mode = start_mode

    _avoid_discharge(evcc_interface)

    post.assert_called_once_with("http://evcc:7070/api/batterymode/" + start_mode, timeout=6)
    assert evcc_interface.battery_hold_mode == start_mode


@pytest.mark.parametrize(
    "start_mode,server_mode", [("hold", "holddischarge"), ("holddischarge", "hold")]
)
def test_avoid_discharge_switches_mode_name_on_400(
    evcc_interface, monkeypatch, start_mode, server_mode
):
    """A 400 for one name retries with the other and remembers the one that works."""
    post = _fake_post({server_mode})
    monkeypatch.setattr(evcc_module.requests, "post", post)
    evcc_interface.url = "http://evcc:7070"
    evcc_interface.battery_hold_mode = start_mode

    _avoid_discharge(evcc_interface)
    assert [c.args[0].rsplit("/", 1)[-1] for c in post.call_args_list] == [
        start_mode,
        server_mode,
    ]
    assert evcc_interface.battery_hold_mode == server_mode

    post.reset_mock()
    _avoid_discharge(evcc_interface)
    post.assert_called_once_with("http://evcc:7070/api/batterymode/" + server_mode, timeout=6)


def test_avoid_discharge_keeps_mode_name_when_both_rejected(evcc_interface, monkeypatch):
    """If EVCC rejects both names, nothing is switched and no exception escapes."""
    post = _fake_post(set())
    monkeypatch.setattr(evcc_module.requests, "post", post)
    evcc_interface.url = "http://evcc:7070"

    _avoid_discharge(evcc_interface)

    assert post.call_count == 2
    assert evcc_interface.battery_hold_mode == "holddischarge"


# --- heating loadpoints (heat pump / heating rod) are not vehicles (issue #438) ---


def _ingest(evcc_interface, raw_loadpoints):
    """Runs the update loop's ingestion steps on raw /api/state loadpoints."""
    loadpoints = evcc_interface._EvccInterface__normalize_loadpoints(
        evcc_interface._EvccInterface__drop_heating_loadpoints(raw_loadpoints)
    )
    evcc_interface._EvccInterface__get_states_of_loadpoints(loadpoints, {})
    sum_states = evcc_interface._EvccInterface__get_states_modes_of_connected_loadpoints(
        loadpoints
    )
    return evcc_interface._EvccInterface__get_summerized_charging_state_n_mode(sum_states)


def _heat_pump(**overrides):
    """A heat pump in smart mode, boosted by its price limit, as in issue #438."""
    return _loadpoint(
        "smart",
        title="Wärmepumpe",
        chargerFeatureHeating=True,
        smartCostActive=True,
        chargedEnergy=1500,
        **overrides,
    )


def test_boosting_heat_pump_alone_is_not_a_fast_charging_car(evcc_interface):
    """A heat pump boosting on its price limit must not report EVCC fast charging."""
    assert _ingest(evcc_interface, [_heat_pump()]) == (False, "off")


def test_heat_pump_does_not_override_the_wallbox_state(evcc_interface):
    """With a heat pump next to an idle wallbox, the wallbox alone decides."""
    wallbox = _loadpoint("smart", title="Wallbox", charging=False)

    assert _ingest(evcc_interface, [wallbox, _heat_pump()]) == (False, "pv")
    details = evcc_interface.get_current_detail_data()
    assert len(details) == 1
    assert details[0]["chargedEnergy"] == 0


def test_car_charging_next_to_heat_pump_still_counts(evcc_interface):
    """Filtering the heater must leave a real fast-charging car untouched."""
    wallbox = _loadpoint("now", title="Wallbox")

    assert _ingest(evcc_interface, [_heat_pump(), wallbox]) == (True, "now")


@pytest.mark.parametrize("flag", [False, None, "true"])
def test_loadpoint_without_a_true_heating_flag_is_kept(evcc_interface, flag):
    """Only an explicit boolean true marks a heater; anything else stays a vehicle."""
    lp = _loadpoint("now", chargerFeatureHeating=flag)
    assert evcc_interface._EvccInterface__drop_heating_loadpoints([lp]) == [lp]


def test_only_heating_loadpoints_fall_back_to_the_safe_default(evcc_interface):
    """If EVCC has nothing but heaters, the vehicle display keeps its default entry."""
    _ingest(evcc_interface, [_heat_pump()])
    details = evcc_interface.get_current_detail_data()
    assert len(details) == 1
    assert details[0]["connected"] is False


# --- EVCC controlling the battery EOS Connect controls (#438) -------------------

# What EVCC reported on the site in #438: a heat pump boosting on its price limit
# made EVCC lock the GEN24's discharge, and a forgotten price limit let it charge
# the battery from the grid - both while EOS Connect drove the same battery.
STATE_438 = {
    "batteryMode": "holddischarge",
    "batteryDischargeControl": True,
    "batteryGridChargeLimit": 0.25,
    "loadpoints": [],
}


@pytest.mark.parametrize(
    "state, expected",
    [
        (
            STATE_438,
            (
                "holddischarge",
                ("discharge lock while charging", "grid charging below 0.25"),
            ),
        ),
        ({"batteryMode": "charge"}, ("charge", ())),
        ({"batteryMode": "normal", "batteryDischargeControl": True},
         (None, ("discharge lock while charging",))),
        ({"batteryMode": "normal", "batteryGridChargeLimit": None}, (None, ())),
        ({"batteryMode": "unknown", "batteryDischargeControl": False}, (None, ())),
        ({"batteryMode": "somethingnew"}, (None, ())),
        ({"batteryGridChargeLimit": True}, (None, ())),
        ({}, (None, ())),
        (None, (None, ())),
    ],
)
def test_what_evcc_does_with_the_battery(state, expected):
    assert evcc_battery_control(state) == expected


def _warnings(caplog):
    return [r for r in caplog.records if r.levelname == "WARNING"]


def test_evcc_taking_the_battery_is_warned_about_once(evcc_interface, caplog):
    """Polled every few seconds - the alert must not repeat at that rate."""
    with caplog.at_level("INFO"):
        for _ in range(3):
            evcc_interface.check_battery_control(STATE_438)

    warnings = _warnings(caplog)
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "holddischarge" in message
    assert "discharge lock while charging" in message
    assert "grid charging below 0.25" in message
    # The alerts panel marks it as needing the user's hand.
    assert "| ACTION REQUIRED" in message


def test_a_setting_switched_on_warns_while_idle(evcc_interface, caplog):
    """The forgotten price limit in #438 bit only at night - say so by day."""
    with caplog.at_level("INFO"):
        evcc_interface.check_battery_control(
            {"batteryMode": "normal", "batteryGridChargeLimit": 0.25}
        )
    assert len(_warnings(caplog)) == 1


def test_a_change_warns_again_and_the_end_is_logged(evcc_interface, caplog):
    with caplog.at_level("INFO"):
        evcc_interface.check_battery_control({"batteryMode": "holddischarge"})
        evcc_interface.check_battery_control({"batteryMode": "charge"})
        evcc_interface.check_battery_control({"batteryMode": "normal"})

    assert len(_warnings(caplog)) == 2
    assert any(
        "no longer controls" in r.getMessage()
        for r in caplog.records
        if r.levelname == "INFO"
    )


def test_a_clean_evcc_says_nothing(evcc_interface, caplog):
    with caplog.at_level("INFO"):
        evcc_interface.check_battery_control({"batteryMode": "normal"})
    assert not [r for r in caplog.records if "[EVCC] EVCC" in r.getMessage()]


def _run_one_poll(interface, monkeypatch, state):
    """One pass of the polling loop against *state*, then stop."""
    interface.update_interval = 0

    def fetch():
        interface._stop_event.set()
        return state

    monkeypatch.setattr(interface, "_EvccInterface__fetch_evcc_state_via_api", fetch)
    interface._update_charging_state_loop()


def test_the_poll_checks_the_battery_when_eos_controls_it(monkeypatch, caplog):
    interface = EvccInterface(PLACEHOLDER_URL, watch_battery_control=True)
    with caplog.at_level("INFO"):
        _run_one_poll(interface, monkeypatch, STATE_438)
    assert len(_warnings(caplog)) == 1


def test_the_poll_leaves_it_alone_when_evcc_is_the_controller(monkeypatch, caplog):
    """Inverter type evcc or display only: one controller, nothing to warn about."""
    interface = EvccInterface(PLACEHOLDER_URL)
    with caplog.at_level("INFO"):
        _run_one_poll(interface, monkeypatch, STATE_438)
    assert not _warnings(caplog)
