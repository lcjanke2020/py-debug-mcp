"""Fixtures shared by the test modules."""

import sys
from contextlib import suppress
from typing import TYPE_CHECKING

import pytest

from tests.server_process import running_server, server_logs


if TYPE_CHECKING:
    import subprocess
    from collections.abc import Generator, Iterator
    from pathlib import Path


# For the test of the hook below, which runs pytest on a test of its own.
pytest_plugins = ["pytester"]


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport() -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Show the logs of a test's servers in the report when the test fails.

    A server writes to a file in the directory of its test, and nobody
    reads that file after a run in CI.  A test that takes its server from
    a fixture fails while the server still runs, so the log can lack the
    server's last lines.
    """
    report = yield
    if report.failed:
        for log in dict.fromkeys(server_logs):
            # A log that cannot be read must not hide the failure of the test.
            with suppress(OSError):
                report.sections.append((f"Captured server log {report.when}", log.read_text(encoding="utf-8", errors="replace")))
    if report.when == "teardown":
        server_logs.clear()
    return report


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
