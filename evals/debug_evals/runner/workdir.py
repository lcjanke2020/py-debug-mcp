"""The directory of one sample: a copy of the fixture with the inputs of the run."""

import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from debug_evals.scenarios.base import FIXTURES, INPUTS_FILE


if TYPE_CHECKING:
    from debug_evals.scenarios.base import Scenario


@dataclass(frozen=True)
class SampleDirectory:
    root: Path
    # The copy of the fixture.  The server and the program under debug run here.
    program: Path
    # Outside the copy, so that the program under debug does not find it next to itself.
    server_log: Path

    def remove(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def prepare(scenario: Scenario, seed: int) -> SampleDirectory:
    """Copy the fixture of a scenario to a new directory and write the inputs of the seed into it.

    The paths have no symbolic links in them, so that they are the paths
    that the debugger reports.
    """
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="debug-evals-")))
    program = root / "program"
    shutil.copytree(FIXTURES / scenario.fixture, program, ignore=shutil.ignore_patterns("__pycache__"))
    (program / INPUTS_FILE).write_text(json.dumps(scenario.inputs(seed)), encoding="utf-8")
    return SampleDirectory(root=root, program=program, server_log=root / "server.log")
