"""The Load Boost section of the override menu."""

import json

import tests.web.wizard_driver as wz  # noqa: F401  (keeps the shared skip behaviour)

BACKGROUND = (
    "getComputedStyle(document.getElementById('load_boost_%d')).backgroundColor"
)


def _open_menu(page, today=0, tomorrow=0):
    page.evaluate(
        """(load_margin) => {
            data_controls = {current_states: {inverter_mode_num: 2}, load_margin};
            controlsManager.showOverrideMenuFullScreen(11, false);
        }""",
        {
            "percent": 0,
            "boost_today_percent": today,
            "boost_tomorrow_percent": tomorrow,
        },
    )
    page.wait_for_selector("#load_boost_0")


def _marked(page):
    """The one step drawn differently from the others, if any."""
    colors = {step: page.evaluate(BACKGROUND % step) for step in (0, 10, 25, 50)}
    values = list(colors.values())
    odd = [step for step, color in colors.items() if values.count(color) == 1]
    return odd[0] if odd else None


def test_the_menu_offers_the_boost_steps(page):
    _open_menu(page)
    labels = [
        page.text_content(f"#load_boost_{step}").strip() for step in (0, 10, 25, 50)
    ]
    assert labels == ["Off", "+10 %", "+25 %", "+50 %"]
    assert page.text_content("#load_boost_hint") == "Raises tomorrow's load forecast"
    assert "more consumption than usual" in page.text_content("#load_boost_help")
    assert _marked(page) == 0


def test_the_boost_for_tomorrow_is_marked(page):
    _open_menu(page, tomorrow=25)
    assert _marked(page) == 25


def test_a_running_boost_is_named_and_leaves_tomorrow_open(page):
    _open_menu(page, today=25)
    assert page.text_content("#load_boost_hint").endswith("Today: +25 %")
    assert _marked(page) is None


def test_a_click_posts_the_boost(page):
    posted = []

    def answer(route):
        posted.append(json.loads(route.request.post_data))
        route.fulfill(json={"status": "success"})

    page.route("**/controls/load_boost", answer)
    _open_menu(page)
    with page.expect_response("**/controls/load_boost"):
        page.click("#load_boost_50")
    assert posted == [{"percent": 50}]
