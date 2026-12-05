"""
The wiring of the input check in eos_connect.py's optimization scheduler (#412).

eos_connect.py cannot be imported - doing so starts the whole application - so the
decisions live in `input_readiness` (tested there) and this file reads the scheduler
out of the source to check they are wired where they have to be:

- the check runs before the managed loads are offered, which hands placements back;
- a waiting run is retried after the short interval, not at the next scheduled run;
- the start no longer blocks on the PV forecast.
"""

import ast
import pathlib

from src.boot_state import STEPS
from src.interfaces.feed_in_price_interface import FeedInPriceInterface
from src.interfaces.price_interface import PriceInterface
from src.interfaces.pv_interface import PvInterface

SOURCE = pathlib.Path("src/eos_connect.py")
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))


def _method(name):
    """The scheduler method *name* (mangled names are matched by their tail)."""
    return next(
        node
        for node in ast.walk(TREE)
        if isinstance(node, ast.FunctionDef) and node.name.endswith(name)
    )


def _calls(func):
    """``(receiver, method, line)`` for every ``x.method()`` call inside *func*."""
    found = []
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            receiver = node.func.value
            name = receiver.id if isinstance(receiver, ast.Name) else ast.unparse(receiver)
            found.append((name, node.func.attr, node.lineno))
    return found


def test_the_check_runs_before_the_managed_loads_are_offered():
    calls = _calls(_method("__run_optimization_loop"))
    check = next(line for _, method, line in calls if method.endswith("__inputs_ready"))
    offer = next(
        line for name, method, line in calls
        if name == "load_manager" and method == "schedulable"
    )
    assert check < offer


def test_a_waiting_run_returns_false_before_building_a_request():
    func = _method("__run_optimization_loop")
    source = ast.unparse(func)
    assert "return False" in source
    assert source.index("return False") < source.index("load_manager.schedulable()")
    assert source.index("return False") < source.index("create_optimize_request(")


def test_a_waiting_run_is_retried_after_the_short_interval():
    source = ast.unparse(_method("__update_state_optimization_loop"))
    assert "ran = self." in source and "if ran is False:" in source
    assert "input_readiness.INPUT_RETRY_SECONDS" in source


def test_the_check_reads_the_getters_that_exist():
    calls = _calls(_method("__missing_inputs"))
    owners = {
        "price_interface": PriceInterface,
        "feed_in_price_interface": FeedInPriceInterface,
        "pv_interface": PvInterface,
    }
    used = [(name, method) for name, method, _ in calls if name in owners]
    assert used, "the check reads no input at all"
    for name, method in used:
        assert hasattr(owners[name], method), f"{name}.{method} does not exist"


def test_the_start_does_not_wait_for_the_pv_forecast():
    assert "pv_wait" not in dict(STEPS)
    assert '"pv_wait"' not in SOURCE.read_text(encoding="utf-8")
