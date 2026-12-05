"""
The dialog layer: showDialog / confirmDialog in ui.js.

A confirmation used to be rendered into the full-screen overlay, whose card fills
the screen: three lines and two buttons in the top-left corner of an empty grey
area, and - opened from inside Settings - a Cancel that closed Settings too,
because there was only the one overlay to render into. The dialog is its own
layer on top, sized to its content: a centred card on a desktop, a bottom sheet
on a phone in portrait.
"""

import json

import pytest

PHONE = {"width": 402, "height": 874}
PHONE_LANDSCAPE = {"width": 874, "height": 402}
DESKTOP = {"width": 1920, "height": 1080}

pytestmark = pytest.mark.browser


def _open_confirm(page, viewport):
    """Open a confirmDialog and keep its answer on window for the test to read."""
    page.set_viewport_size(viewport)
    page.evaluate(
        """() => {
            window.__answer = undefined;
            confirmDialog({
                title: 'Clear logs',
                message: 'All logs are removed. This cannot be undone.',
                confirmLabel: 'Clear logs',
                variant: 'danger',
            }).then(a => { window.__answer = a; });
        }"""
    )
    page.wait_for_selector("#dialog_overlay .dialog-card")


def _box(page, selector):
    return page.eval_on_selector(selector, "e => e.getBoundingClientRect().toJSON()")


def _action_boxes(page):
    return page.eval_on_selector_all(
        "#dialog_overlay .dialog-actions button",
        "els => els.map(e => ({text: e.innerText.trim(), ...e.getBoundingClientRect().toJSON()}))",
    )


def test_a_dialog_is_a_centred_card_on_a_desktop(page):
    _open_confirm(page, DESKTOP)

    card = _box(page, ".dialog-card")
    assert card["width"] <= 480
    # Centred both ways, not pinned to a corner.
    assert abs((card["left"] + card["width"] / 2) - DESKTOP["width"] / 2) < 2
    assert abs((card["top"] + card["height"] / 2) - DESKTOP["height"] / 2) < 2
    # Sized to its content rather than to the screen.
    assert card["height"] < DESKTOP["height"] / 2


def test_the_primary_action_is_last_in_the_desktop_row(page):
    _open_confirm(page, DESKTOP)

    cancel, confirm = _action_boxes(page)
    assert cancel["text"] == "Cancel"
    assert "Clear logs" in confirm["text"]
    assert cancel["top"] == pytest.approx(confirm["top"])
    assert confirm["left"] > cancel["left"]


def test_a_dialog_is_a_bottom_sheet_on_a_phone(page):
    _open_confirm(page, PHONE)

    card = _box(page, ".dialog-card")
    assert card["width"] >= PHONE["width"] - 16 - 1
    assert PHONE["height"] - (card["top"] + card["height"]) <= 8 + 1
    assert page.eval_on_selector(
        "#dialog_overlay", "e => e.scrollWidth <= e.clientWidth + 1"
    )


def test_phone_actions_are_stacked_with_the_primary_on_top(page):
    _open_confirm(page, PHONE)

    cancel, confirm = _action_boxes(page)
    assert confirm["top"] < cancel["top"]
    assert confirm["width"] == pytest.approx(cancel["width"])


def test_a_turned_phone_gets_the_centred_card_again(page):
    """Landscape is too short for a sheet; the media query keys on orientation."""
    _open_confirm(page, PHONE)
    page.set_viewport_size(PHONE_LANDSCAPE)

    card = _box(page, ".dialog-card")
    assert card["width"] <= 480
    assert abs((card["left"] + card["width"] / 2) - PHONE_LANDSCAPE["width"] / 2) < 2


@pytest.mark.parametrize(
    "dismiss, expected",
    [
        ("#dialog_overlay button:has-text('Clear logs')", True),
        ("#dialog_overlay button:has-text('Cancel')", False),
        ("#dialog_overlay .dialog-close", False),
    ],
    ids=["confirm", "cancel", "close-button"],
)
def test_confirm_dialog_resolves_with_the_answer(page, dismiss, expected):
    _open_confirm(page, DESKTOP)
    page.click(dismiss)

    page.wait_for_selector("#dialog_overlay", state="detached")
    page.wait_for_function("() => window.__answer !== undefined")
    assert page.evaluate("() => window.__answer") is expected


def test_escape_answers_no(page):
    _open_confirm(page, DESKTOP)
    page.keyboard.press("Escape")

    page.wait_for_selector("#dialog_overlay", state="detached")
    page.wait_for_function("() => window.__answer !== undefined")
    assert page.evaluate("() => window.__answer") is False


def test_escape_closes_only_the_dialog_over_settings(page):
    """One key press, one layer: Settings underneath stay open."""
    page.set_viewport_size(DESKTOP)
    page.evaluate("() => showConfigurationMenu()")
    page.wait_for_selector(".config-field")
    page.evaluate("() => configurationManager.restartNow('test')")
    page.wait_for_selector("#cfg-restart-confirm", state="visible")

    page.keyboard.press("Escape")

    page.wait_for_selector("#dialog_overlay", state="detached")
    assert page.is_visible(".config-field")
    assert page.evaluate("() => document.body.style.overflow") == "hidden"


def test_closing_a_dialog_on_the_dashboard_unlocks_scrolling(page):
    _open_confirm(page, DESKTOP)
    page.click("#dialog_overlay button:has-text('Cancel')")

    page.wait_for_selector("#dialog_overlay", state="detached")
    assert page.evaluate("() => document.body.style.overflow") == ""


def test_the_message_is_text_not_markup(page):
    page.evaluate(
        # Braces: returning the promise would make evaluate wait for an answer.
        "() => { confirmDialog({title: '<b>t</b>', message: '<img src=x onerror=window.__xss=1>'}); }"
    )
    page.wait_for_selector("#dialog_overlay .dialog-card")

    assert "<img" in page.inner_text("#dialog_overlay .dialog-body")
    assert "<b>t</b>" in page.inner_text("#dialog_title")
    assert page.evaluate("() => window.__xss") is None


# ----------------------------------------------------------------------
# Logs and alerts: the last two native confirm() calls
# ----------------------------------------------------------------------


# One entry: an empty list renders no filter row, which is what the helper waits for.
_LOGS = {
    "logs": [
        {
            "timestamp": "2026-09-05T10:44:54",
            "level": "INFO",
            "component": "Main",
            "message": "Memory logging initialised",
        }
    ]
}


def _open_logs(page):
    page.route(
        "**/logs?*",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(_LOGS)
        ),
    )
    for endpoint in ("**/logs/stats", "**/logs/alerts"):
        page.route(
            endpoint,
            lambda route: route.fulfill(status=200, content_type="application/json", body="{}"),
        )
    page.set_viewport_size(DESKTOP)
    page.wait_for_function("typeof showLogsMenu === 'function'")
    page.evaluate("() => showLogsMenu()")
    page.wait_for_selector("#text-filter-input")


@pytest.mark.parametrize(
    "method, endpoint, label",
    [
        ("clearLogsWithConfirm", "**/logs/clear", "Clear logs"),
        ("clearAlertsWithConfirm", "**/logs/alerts/clear", "Clear alerts"),
    ],
    ids=["logs", "alerts"],
)
def test_clearing_asks_in_the_dialog_not_the_browser(page, method, endpoint, label):
    native = []
    page.on("dialog", lambda d: (native.append(d.message), d.dismiss()))
    cleared = []
    page.route(
        endpoint,
        lambda route: (
            cleared.append(route.request.url),
            route.fulfill(status=200, content_type="application/json", body="{}"),
        ),
    )
    _open_logs(page)

    page.evaluate(f"() => {{ loggingManager.{method}(); }}")
    page.wait_for_selector("#dialog_overlay .config-btn-danger")
    assert cleared == []

    with page.expect_response(endpoint):
        page.click(f"#dialog_overlay button:has-text('{label}')")
    assert native == []
    assert len(cleared) == 1


def test_cancelling_a_clear_sends_nothing(page):
    cleared = []
    page.route("**/logs/clear", lambda route: (cleared.append(1), route.abort()))
    _open_logs(page)

    page.evaluate("() => { loggingManager.clearLogsWithConfirm(); }")
    page.wait_for_selector("#dialog_overlay .config-btn-danger")
    page.click("#dialog_overlay button:has-text('Cancel')")

    page.wait_for_selector("#dialog_overlay", state="detached")
    assert cleared == []
    assert page.is_visible("#text-filter-input")
