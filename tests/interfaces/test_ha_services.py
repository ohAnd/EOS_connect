"""Reading and running configured Home Assistant service calls."""

from unittest.mock import Mock, patch

import pytest

from src.interfaces.ha_services import call_service, parse_service_calls, render_value

STEP = {
    "service": "number.set_value",
    "entity_id": "number.x",
    "data": {"value": "{{ power }}"},
}


def test_a_sequence_is_read_from_json_or_taken_as_it_is():
    assert parse_service_calls('[{"service": "a.b"}]') == [{"service": "a.b"}]
    assert parse_service_calls([STEP]) == [STEP]


@pytest.mark.parametrize("value", ["", None, "{", '{"service": "a.b"}', 5])
def test_anything_else_is_an_empty_sequence(value):
    assert parse_service_calls(value) == []


def test_a_lone_placeholder_keeps_its_type():
    assert render_value("{{ power }}", {"power": 900}) == 900
    assert render_value("{{ power }} W", {"power": 900}) == "900 W"
    assert render_value("{{ other }}", {"power": 900}) == "{{ other }}"
    assert render_value("{{power}}", {"power": 900}) == 900


@patch("src.interfaces.ha_services.requests.post")
def test_a_step_goes_to_its_service_with_the_values_filled_in(post):
    post.return_value = Mock()
    assert call_service("http://ha", "t", STEP, {"power": 900}) is True
    assert post.call_args.args[0] == "http://ha/api/services/number/set_value"
    assert post.call_args.kwargs["json"] == {"entity_id": "number.x", "value": 900}


def test_a_step_without_a_service_is_refused():
    assert call_service("http://ha", "t", {"service": "broken"}) is False
