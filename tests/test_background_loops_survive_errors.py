"""
The background loops of the scheduler must not die on an error.

Each runs in a thread of its own, and an exception the thread does not catch ends it
for good while the rest of the application goes on:

- the control loop is the only one that writes to the inverter. A Victron driver
  raised RuntimeError out of a mode change, and for a day the optimizer planned grid
  charges that nothing applied (#427).
- the optimization loop makes the plans. EOS 0.4 answered with start_solution null, a
  TypeError ended the thread, and no plan was made until a restart (#430).
- the data loop keeps the measurements and the MQTT topics current.

They caught RequestException, ValueError and KeyError only. eos_connect.py cannot be
imported (it starts the application), so the loops are read out of the source.
"""

import ast
import pathlib

import pytest

TREE = ast.parse(pathlib.Path("src/eos_connect.py").read_text(encoding="utf-8"))

# loop method, the call each pass makes, the LoopErrorLog attribute, the thread start
LOOPS = [
    (
        "__update_state_loop_control_loop",
        "__run_control_loop",
        "_control_loop_errors",
        "__start_update_service_control_loop",
    ),
    (
        "__update_state_optimization_loop",
        "__run_optimization_loop",
        "_optimization_loop_errors",
        "__start_update_service_optimization_loop",
    ),
    (
        "__update_state_loop_data_loop",
        "__run_data_loop",
        "_data_loop_errors",
        "__start_update_service_data_loop",
    ),
]
IDS = ["control", "optimization", "data"]


def _method(name):
    """The scheduler method *name* (mangled names are matched by their tail)."""
    return next(
        node
        for node in ast.walk(TREE)
        if isinstance(node, ast.FunctionDef) and node.name.endswith(name)
    )


def _guarding_try(loop, call):
    """The try block of *loop* whose body makes *call*."""
    for node in ast.walk(_method(loop)):
        if isinstance(node, ast.Try) and call in ast.unparse(node.body):
            return node
    raise AssertionError(f"{loop} no longer guards {call}")


@pytest.mark.parametrize("loop, call, errors, _start", LOOPS, ids=IDS)
def test_the_loop_catches_every_exception(loop, call, errors, _start):
    caught = [ast.unparse(h.type) for h in _guarding_try(loop, call).handlers]
    assert "Exception" in caught, f"an exception {loop} does not catch ends its thread"


@pytest.mark.parametrize("loop, call, errors, _start", LOOPS, ids=IDS)
def test_an_unexpected_error_goes_to_the_loop_error_log(loop, call, errors, _start):
    """LoopErrorLog logs it - with its traceback the first time (test_loop_error_log.py)."""
    handler = next(
        h
        for h in _guarding_try(loop, call).handlers
        if ast.unparse(h.type) == "Exception"
    )
    assert f"self.{errors}.failed(" in ast.unparse(handler)


@pytest.mark.parametrize("loop, call, errors, _start", LOOPS, ids=IDS)
def test_a_pass_that_goes_through_ends_a_run_of_failures(loop, call, errors, _start):
    body = ast.unparse(_guarding_try(loop, call).body)
    assert f"self.{errors}.succeeded()" in body


@pytest.mark.parametrize("_loop, _call, errors, start", LOOPS, ids=IDS)
def test_the_error_log_exists_before_its_thread_starts(_loop, _call, errors, start):
    """The thread's first failing pass would otherwise raise AttributeError."""
    init = next(
        node
        for node in ast.walk(TREE)
        if isinstance(node, ast.ClassDef) and node.name == "OptimizationScheduler"
    )
    init = next(
        n for n in init.body if isinstance(n, ast.FunctionDef) and n.name == "__init__"
    )
    lines = [ast.unparse(statement) for statement in init.body]
    created = next(i for i, line in enumerate(lines) if f"self.{errors} =" in line)
    started = next(i for i, line in enumerate(lines) if start in line)
    assert created < started
