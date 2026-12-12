"""
The override dialog offers "Discharge To Grid" where the inverter can do it (#249).

The button and its power input appear only when the controls report an inverter
that can force a discharge; choosing it posts mode 7 with ``discharge_power``.
"""

import json

import tests.web.wizard_driver as wz  # noqa: F401  (keeps the shared skip behaviour)


def _controls(supported):
    return {
        "current_states": {
            "inverter_mode_num": 2,
            "override_active": False,
            "inverter_supports_force_discharge": supported,
        },
        "battery": {"max_charge_power_dyn": 4000, "max_charge_power_fix": 6000},
    }


def _open_dialog(page, supported):
    page.evaluate(
        """(controls) => {
            data_controls = controls;
            window.__override = new ControlsManager();
            window.__override.showOverrideMenuFullScreen();
        }""",
        _controls(supported),
    )


def test_without_support_there_is_no_discharge_to_grid(page):
    _open_dialog(page, supported=False)
    page.wait_for_selector("#mode_0")
    assert page.query_selector("#mode_7") is None
    assert page.query_selector("#discharge-power-section") is None
    assert page.query_selector("#mode_2") is not None


def test_with_support_the_mode_and_its_power_are_offered(page):
    _open_dialog(page, supported=True)
    page.wait_for_selector("#mode_7")
    assert "Discharge To Grid" in page.text_content("#mode_7")
    # The battery's configured power, not today's derated charge limit.
    assert page.get_attribute("#discharge_power", "max") == "6.0"


def test_choosing_it_posts_mode_7_with_the_power(page):
    posted = []

    def capture(route):
        posted.append(json.loads(route.request.post_data))
        route.fulfill(json={"status": "success", "message": "Mode override applied"})

    page.route("**/controls/mode_override", capture)
    _open_dialog(page, supported=True)
    page.wait_for_selector("#discharge_power")
    page.fill("#discharge_power", "2.5")
    page.evaluate("window.__override.handleModeChangeFullScreen(7)")
    page.wait_for_timeout(300)
    assert posted, "no override was posted"
    assert posted[0]["mode"] == 7
    assert posted[0]["discharge_power"] == 2.5


def test_other_modes_post_no_discharge_power(page):
    posted = []

    def capture(route):
        posted.append(json.loads(route.request.post_data))
        route.fulfill(json={"status": "success", "message": "Mode override applied"})

    page.route("**/controls/mode_override", capture)
    _open_dialog(page, supported=True)
    page.wait_for_selector("#mode_1")
    page.evaluate("window.__override.handleModeChangeFullScreen(1)")
    page.wait_for_timeout(300)
    assert posted and posted[0]["mode"] == 1
    assert "discharge_power" not in posted[0]
