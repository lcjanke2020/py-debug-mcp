"""Fixtures shared by the test modules."""

import sys
from typing import TYPE_CHECKING

import pytest

from tests.server_process import running_server


if TYPE_CHECKING:
    import subprocess
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def forwarding_runner() -> list[str]:
    """Pass the command and its exit code through without shell quoting."""
    return [sys.executable, "-c", "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))"]


@pytest.fixture
def isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the real server's breakpoint database out of the user's profile."""
    for variable in ("HOME", "LOCALAPPDATA", "XDG_STATE_HOME"):
        monkeypatch.setenv(variable, str(tmp_path))


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """A real server process, as `(process, port)`."""
    with running_server(tmp_path) as started:
        yield started
