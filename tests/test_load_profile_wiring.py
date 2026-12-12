"""
Are the load profiles wired into the request and carried to the chart?

eos_connect.py cannot be imported, so this reads the source, in the manner of
``test_managed_load_forecast_wiring.py``.
"""

import ast
import pathlib

import pytest

SOURCE = pathlib.Path("src/eos_connect.py")
CHART = pathlib.Path("src/web/js/chart.js")
INDEX = pathlib.Path("src/web/index.html")
KEY = "load_profile_forecast"


@pytest.fixture(name="ems", scope="module")
def ems_fixture():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "get_ems_data":
            return node
    raise AssertionError(f"get_ems_data() is gone from {SOURCE}")


def _line_of_call(ems, name):
    lines = [
        node.lineno
        for node in ast.walk(ems)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == name
    ]
    assert len(lines) == 1, f"{name} is called {len(lines)} times"
    return lines[0]


def test_the_profile_is_applied_before_the_managed_loads_join(ems):
    assert _line_of_call(ems, "load_profiles.raise_profile") < _line_of_call(
        ems, "load_manager.apply"
    )


def test_the_typical_load_is_read_before_the_profile_raises_it(ems):
    assert _line_of_call(ems, "load_profiles.block_averages") < _line_of_call(
        ems, "load_profiles.raise_profile"
    )


def test_the_profile_is_discounted_for_the_partial_slot(ems):
    loops = [
        ast.unparse(node.iter)
        for node in ast.walk(ems)
        if isinstance(node, ast.For) and "gesamtlast" in ast.unparse(node.iter)
    ]
    assert loops and "profile_wh" in loops[0]


def test_the_response_and_the_chart_agree_on_the_key():
    assert f'optimized_response["{KEY}"]' in SOURCE.read_text(encoding="utf-8")
    assert f'"{KEY}"' in CHART.read_text(encoding="utf-8")


def test_controls_payload_routes_hot_reload_and_mqtt_are_wired():
    source = SOURCE.read_text(encoding="utf-8")
    assert "load_profiles=load_profiles," in source
    assert (
        '"load_profiles": {**load_profiles.state(), "typical": last_load_typical}'
        in source
    )
    assert '@app.route("/controls/load_profile", methods=["POST"])' in source
    assert '@app.route("/controls/load_profiles", methods=["POST"])' in source
    assert "load_profiles.on_change = load_profiles_changed" in source
    assert "**load_profile_topics()," in source


def test_the_overlay_script_is_loaded_after_the_controls():
    index = INDEX.read_text(encoding="utf-8")
    assert index.index("js/controls.js") < index.index("js/load_profiles.js")
