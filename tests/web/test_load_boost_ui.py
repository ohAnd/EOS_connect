"""The Load Boost section of the override menu."""

import json

import tests.web.wizard_driver as wz  # noqa: F401  (keeps the shared skip behaviour)


def _open_menu(page, load_margin):
    page.evaluate(
        """(load_margin) => {
            data_controls = {current_states: {inverter_mode_num: 2}, load_margin};
            controlsManager.showOverrideMenuFullScreen(11, false);
        }""",
        load_margin,
    )
    page.wait_for_selector("#load_boost_0")


def test_the_menu_offers_the_boost_steps(page):
    _open_menu(page, {"percent": 0, "boost_percent": 0, "boost_end_time": None})
    labels = [
        page.text_content(f"#load_boost_{step}").strip() for step in (0, 10, 25, 50)
    ]
    assert labels == ["Off", "+10 %", "+25 %", "+50 %"]
    assert "until tomorrow midnight" in page.text_content("#load_boost_hint")
    assert "more consumption than usual" in page.text_content("#load_boost_help")


def test_an_active_boost_is_marked_with_its_end(page):
    _open_menu(
        page,
        {
            "percent": 0,
            "boost_percent": 25,
            "boost_end_time": "2026-12-06T00:00:00+01:00",
        },
    )
    assert page.text_content("#load_boost_hint").startswith("Active until")
    background = (
        "getComputedStyle(document.getElementById('load_boost_%d')).backgroundColor"
    )
    assert page.evaluate(background % 25) != page.evaluate(background % 10)


def test_a_click_posts_the_boost(page):
    posted = []

    def answer(route):
        posted.append(json.loads(route.request.post_data))
        route.fulfill(json={"status": "success"})

    page.route("**/controls/load_boost", answer)
    _open_menu(page, {"percent": 0, "boost_percent": 0, "boost_end_time": None})
    with page.expect_response("**/controls/load_boost"):
        page.click("#load_boost_50")
    assert posted == [{"percent": 50}]
