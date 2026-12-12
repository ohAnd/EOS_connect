"""
The control loop skips a failed run by a truth test on the stored error flag.

The flag was stored as ``int(True)``; ``error is not True`` let 1 through, and a failed
run was applied as 0/0/False - avoid discharge - until the next good one.
eos_connect.py cannot be imported (it starts the application), so the loop is read
out of the source.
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


def test_the_control_loop_tests_the_error_flag_for_truth():
    func = _method("__run_control_loop")
    for node in ast.walk(func):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name):
            if node.left.id == "error":
                assert not any(isinstance(op, ast.IsNot) for op in node.ops), (
                    "`error is not True` lets the stored flag through when it is 1"
                )
    assert "if not error:" in ast.unparse(func)
