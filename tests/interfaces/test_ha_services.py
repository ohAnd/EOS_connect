"""Reading, checking and running configured Home Assistant service calls."""

from unittest.mock import Mock, patch

import pytest

from src.interfaces.ha_services import (
    parse_service_calls,
    render_value,
    run_service_calls,
    service_calls_error,
)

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


@pytest.mark.parametrize("value", ["", None, [], "[]", [STEP], '[{"service": "a.b"}]'])
def test_a_usable_sequence_has_no_error(value):
    assert service_calls_error(value) == ""


@pytest.mark.parametrize(
    "value, named",
    [
        ("[{", "Not valid JSON"),
        ('{"service": "a.b"}', "list"),
        (["a.b"], "Step 1"),
        ([STEP, {"entity_id": "number.x"}], "Step 2"),
        ([{"service": "set_value"}], "Step 1"),
        ([{"service": "a.b", "data": [1]}], '"data"'),
    ],
)
def test_what_is_wrong_is_named(value, named):
    assert named in service_calls_error(value)


def test_a_lone_placeholder_keeps_its_type():
    assert render_value("{{ power }}", {"power": 900}) == 900
    assert render_value("{{ power }} W", {"power": 900}) == "900 W"
    assert render_value("{{ other }}", {"power": 900}) == "{{ other }}"
    assert render_value("{{power}}", {"power": 900}) == 900


@patch("src.interfaces.ha_services.requests.post")
def test_every_step_runs_even_after_one_failed(post):
    post.return_value = Mock()
    bad = {"service": "broken"}
    assert run_service_calls("http://ha", "t", [bad, STEP], {"power": 900}) is False
    assert post.call_args.args[0] == "http://ha/api/services/number/set_value"
    assert post.call_args.kwargs["json"] == {"entity_id": "number.x", "value": 900}


@patch("src.interfaces.ha_services.requests.post")
def test_a_step_with_empty_data_is_sent_without_any(post):
    post.return_value = Mock()
    step = {"service": "button.press", "entity_id": "button.x", "data": None}
    assert run_service_calls("http://ha", "t", [step], {"power": 900}) is True
    assert post.call_args.kwargs["json"] == {"entity_id": "button.x"}


def test_no_steps_is_not_a_success():
    assert run_service_calls("http://ha", "t", []) is False
