"""Fixtures shared by the test modules."""

from typing import TYPE_CHECKING

import pytest

from tests.server_process import running_server


if TYPE_CHECKING:
    import subprocess
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """A real server process, as `(process, port)`."""
    with running_server(tmp_path) as started:
        yield started
