"""Fixtures for the tests that start the real server."""

import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from debug_evals.cli import absolute_python, check_server_python, default_server_python


if TYPE_CHECKING:
    from collections.abc import Sequence


def _usable(python: str, needs: Sequence[str] = ()) -> str:
    """Return *python* if it can run the server and has the modules *needs*.

    Without such an interpreter the tests are skipped on a developer's
    machine.  In CI that would hide them, so there it is a failure.
    """
    problem = "it does not exist" if not Path(python).exists() else check_server_python(python, needs)
    if problem is None:
        return python
    wanted = " and ".join(["py-debug-mcp", *needs])
    message = f"no Python with {wanted} at {python}: {problem}. Run `uv sync` in the repository, or set PY_DEBUG_MCP_PYTHON."
    if os.environ.get("CI"):
        pytest.fail(message)
    pytest.skip(message)


@pytest.fixture(scope="session")
def server_python() -> str:
    """The interpreter of an environment that has `py-debug-mcp`."""
    return _usable(absolute_python(default_server_python()))


@pytest.fixture(scope="session")
def server_python_with_pytest(server_python: str) -> str:
    """The same interpreter, for the scenario that launches a test: its environment has to have pytest too."""
    return _usable(server_python, ["pytest"])
