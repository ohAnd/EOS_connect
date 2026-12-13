"""
Browser test for the System Alerts panel's layout on a phone.

Alert messages carry long unbroken words: URLs, sensor ids, exception reprs like
``HTTPConnectionPool(host='192.168.1.125', port=8123)``. In a grid or flex cell such a
word sets the cell's minimum width, and the "Oldest/Newest Alert" pair at the top was a
fixed two-column grid: one long word there made the whole panel scroll sideways. It
depended on which alert happened to be oldest or newest, so it came and went.
"""

import json

import pytest

PHONE = {"width": 402, "height": 874}
SMALL_PHONE = {"width": 360, "height": 740}
DESKTOP = {"width": 1920, "height": 1080}

# The message that showed it, from a Home Assistant restart.
_HA_DOWN = (
    "[BATTERY-IF] HOMEASSISTANT - Error fetching battery SOC: "
    "HTTPConnectionPool(host='192.168.1.125', port=8123): Max retries exceeded with "
    "url: /api/states/sensor.byd_battery_box_premium_hv_ladezustand (Caused by "
    "NewConnectionError(\"HTTPConnection(host='192.168.1.125', port=8123): Failed to "
    "establish a new connection: [Errno 111] Connection refused\"))"
)
_URL = (
    "[PV-IF] Request failed: https://api.forecast.solar/estimate/watts/50.123456/"
    "8.123456/30/180/5.0?time=utc&damping_morning=0.0&damping_evening=0.0"
)

_ALERTS = {
    "alerts": [
        {
            "timestamp": "2026-12-13T03:46:44",
            "level": "WARNING",
            "logger": "__main__",
            "message": _HA_DOWN,
        },
        {
            "timestamp": "2026-12-13T07:26:57",
            "level": "ERROR",
            "logger": "__main__",
            "message": _URL,
        },
        {
            "timestamp": "2026-12-13T08:00:00",
            "level": "WARNING",
            "logger": "__main__",
            "message": "[BATTERY-PRICE] Timeout fetching pv_power "
            "(sensor.openhab_mqtt_pv_system_pv_leistung_gesamt) - analysing without it",
        },
    ]
}


def _open_alerts(page, viewport, alerts=None):
    body = json.dumps(_ALERTS if alerts is None else alerts)
    page.route(
        "**/logs/alerts*",
        lambda route: route.fulfill(status=200, content_type="application/json", body=body),
    )
    page.set_viewport_size(viewport)
    page.wait_for_function("typeof loggingManager !== 'undefined'")
    page.evaluate("() => loggingManager.showAlertsPanel()")
    page.wait_for_selector("#warning-alerts-container")


def _overflowing(page):
    return page.evaluate(
        """() => [document.documentElement, document.body,
                  ...document.getElementById('full_screen_content').querySelectorAll('*')]
              .filter(e => e.scrollWidth > e.clientWidth + 1
                           && getComputedStyle(e).overflowX !== 'hidden')
              .map(e => e.tagName + (e.id ? '#' + e.id : ''))"""
    )


@pytest.mark.parametrize(
    "viewport", [SMALL_PHONE, PHONE, DESKTOP], ids=["small-phone", "phone", "desktop"]
)
def test_long_alert_words_do_not_scroll_the_page_sideways(page, viewport):
    """No element in the panel, nor the page, gets wider than its box."""
    _open_alerts(page, viewport)
    assert _overflowing(page) == []


@pytest.mark.parametrize("viewport", [SMALL_PHONE, PHONE], ids=["small-phone", "phone"])
def test_the_panel_stays_inside_the_screen(page, viewport):
    """Every box ends within the viewport, so nothing hides off the right edge."""
    _open_alerts(page, viewport)
    widest = page.evaluate(
        """() => Math.max(...[...document.getElementById('full_screen_content')
                               .querySelectorAll('*')]
                          .map(e => e.getBoundingClientRect().right))"""
    )
    assert widest <= viewport["width"] + 1


def test_the_statistic_tiles_sit_two_to_a_row_on_a_phone(page):
    """They asked for 200 px each and stood one per row, four screens of scrolling."""
    _open_alerts(page, SMALL_PHONE, alerts={"alerts": []})
    tops = page.evaluate(
        """() => [...document.querySelector(
                     '#full_screen_content div[style*="grid-template-columns"]').children]
                 .map(e => Math.round(e.getBoundingClientRect().top))"""
    )
    assert len(tops) == 4
    assert len(set(tops)) == 2
    assert _overflowing(page) == []


def test_components_come_from_the_message_tag(page):
    """The logger is "__main__"; the component is the "[BATTERY-IF]" the message starts with."""
    _open_alerts(page, DESKTOP)
    text = page.inner_text("#full_screen_content")
    assert "Active Components (3)" in text
    assert "[Unknown]" not in text
    for component in ("BATTERY-IF", "PV-IF", "BATTERY-PRICE"):
        assert component in text
