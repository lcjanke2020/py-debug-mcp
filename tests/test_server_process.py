"""Tests of the helpers that run the real server for other tests."""

from typing import TYPE_CHECKING

from tests.server_process import server_logs


if TYPE_CHECKING:
    import subprocess
    from pathlib import Path

    import pytest


def test_a_running_server_has_its_log_listed_for_the_report(server: tuple[subprocess.Popen[bytes], int], tmp_path: Path) -> None:
    """The list has the log of this test's server, and no log of an earlier test."""
    assert server_logs == [tmp_path / "server.log"]


def test_the_report_of_a_failed_test_shows_the_log_of_its_server(pytester: pytest.Pytester) -> None:
    """The first inner test passes, so the log of its server must be in no report."""
    pytester.makeconftest("from tests.conftest import pytest_runtest_makereport")
    pytester.makepyfile(
        """
        from tests.server_process import server_logs


        def start_server(directory, output):
            log = directory / "server.log"
            log.write_text(output, encoding="utf-8")
            server_logs.append(log)


        def test_that_passes(tmp_path):
            start_server(tmp_path, "the server of the test that passed")


        def test_that_fails(tmp_path):
            start_server(tmp_path, "the server of the test that failed")
            raise AssertionError
        """,
    )
    # The inner run needs no asyncio plugin, which warns without the settings of this project.
    result = pytester.runpytest("-p", "no:asyncio")
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["*Captured server log call*", "the server of the test that failed"])
    result.stdout.no_fnmatch_line("*the server of the test that passed*")
