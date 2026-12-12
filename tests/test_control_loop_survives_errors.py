"""
The control loop is the only thread that writes to the inverter, so it must not die.

It caught RequestException, ValueError and KeyError. A Victron driver raised
RuntimeError out of a mode change, the thread ended, and for a day the optimizer went
on planning grid charges that nothing applied. eos_connect.py cannot be imported (it
starts the application), so the loop is read out of the source.
"""

import ast
import pathlib

TREE = ast.parse(pathlib.Path("src/eos_connect.py").read_text(encoding="utf-8"))


def _method(name):
    """The scheduler method *name* (mangled names are matched by their tail)."""
    return next(
        node
        for node in ast.walk(TREE)
        if isinstance(node, ast.FunctionDef) and node.name.endswith(name)
    )


def _handlers_around_the_control_pass():
    """The except clauses of the try block that calls __run_control_loop."""
    loop = _method("__update_state_loop_control_loop")
    for node in ast.walk(loop):
        if isinstance(node, ast.Try) and "__run_control_loop" in ast.unparse(node.body):
            return node.handlers
    raise AssertionError("the control loop no longer guards __run_control_loop")


def test_the_control_loop_catches_every_exception():
    caught = [ast.unparse(h.type) for h in _handlers_around_the_control_pass()]
    assert "Exception" in caught, (
        "an exception the loop does not catch ends the only thread that"
        " commands the inverter"
    )


def test_an_unexpected_error_goes_to_the_loop_error_log():
    """LoopErrorLog logs it - with its traceback the first time (test_loop_error_log.py)."""
    handler = next(
        h
        for h in _handlers_around_the_control_pass()
        if ast.unparse(h.type) == "Exception"
    )
    assert "self._control_loop_errors.failed(" in ast.unparse(handler)


def test_a_pass_that_goes_through_ends_a_run_of_failures():
    loop = _method("__update_state_loop_control_loop")
    for node in ast.walk(loop):
        if isinstance(node, ast.Try) and "__run_control_loop" in ast.unparse(node.body):
            assert "self._control_loop_errors.succeeded()" in ast.unparse(node.body)
            return
    raise AssertionError("the control loop no longer guards __run_control_loop")
