"""
Does every module under ``src/`` import the way the container runs it?

The add-on starts ``python src/eos_connect.py``: ``src/`` is on ``sys.path`` and
``interfaces``, ``persistence`` … are top-level packages.  The rest of the suite
imports ``src.interfaces…`` from the repository root, where ``src`` is a package
too — so a ``from ..persistence import x`` inside ``interfaces/`` passes every
other test and still kills the container on boot with "attempted relative import
beyond top-level package".

This test imports each module in a fresh interpreter with only ``src/`` on the
path, so that class of mistake fails here instead of on a user's machine.
"""

import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"

# Executed with cwd=src/ via ``python -c``: sys.path[0] is src/, the repo root is not
# on the path — the same view the container has.
PROBE = r"""
import importlib, pathlib, sys, traceback

root = pathlib.Path.cwd()
failures = []
for path in sorted(root.rglob("*.py")):
    rel = path.relative_to(root)
    if "__pycache__" in rel.parts or rel.name == "eos_connect.py":
        continue
    module = ".".join(rel.with_suffix("").parts).removesuffix(".__init__")
    try:
        importlib.import_module(module)
    except BaseException:  # pylint: disable=broad-exception-caught
        failures.append(module + "\n" + traceback.format_exc(limit=-3))
print("\n---\n".join(failures))
sys.exit(1 if failures else 0)
"""


def _run_in_src(code):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=SRC,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_every_src_module_imports_with_only_src_on_sys_path():
    """Each module imports as a top-level module, the way eos_connect.py sees it."""
    result = _run_in_src(PROBE)
    assert result.returncode == 0, (
        "Modules that fail to import when src/ is the top level "
        "(as in the container):\n" + result.stdout + result.stderr
    )


# eos_connect.py does real work at module level (config, threads), so it cannot be
# imported.  Execute just its top-level import statements — the crash this file
# guards against surfaced exactly there.
ENTRY_PROBE = r"""
import ast, pathlib
tree = ast.parse(pathlib.Path("eos_connect.py").read_text(encoding="utf-8"))
imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
assert imports, "no top-level imports found in eos_connect.py"
exec(compile(ast.Module(body=imports, type_ignores=[]), "eos_connect.py", "exec"), {})
"""


def test_eos_connect_top_level_imports_resolve():
    """The entry point's own imports resolve with only src/ on sys.path."""
    result = _run_in_src(ENTRY_PROBE)
    assert result.returncode == 0, result.stdout + result.stderr
