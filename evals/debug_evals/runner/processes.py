"""Find the processes that a run started, whoever their parent is now.

The server of a sample is started with a marker in its environment.
Every process that it starts inherits the marker: the launcher, the
program under debug, and the adapter of debugpy, which detaches into a
session of its own and survives a kill of the server's process group.
A scan of the process table for the marker therefore finds all of them,
also after the server has gone and its children have a new parent.

The scan is the proof that a sample left nothing behind.  It does not
depend on the eval framework, and it runs again after the whole run.
"""

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import psutil


if TYPE_CHECKING:
    from collections.abc import Callable


MARKER_VARIABLE = "DEBUG_EVALS_PROCESS_MARKER"

COMMAND_LENGTH = 200


@dataclass(frozen=True)
class Leftover:
    """A process that was still there after its sample had been cleaned up."""

    pid: int
    marker: str
    command: str
    # Whether the process ended when the runner killed it.
    killed: bool

    def __str__(self) -> str:
        state = "killed by the runner" if self.killed else "STILL RUNNING"
        return f"pid {self.pid} ({state}), marker {self.marker}: {self.command}"


def _read[T](read: Callable[[], T]) -> T:
    """Read the environment or the command of a process that may exit during the read.

    psutil 7.2.2 on macOS can then raise `SystemError`, which is no
    `psutil.Error`.  A second read says that the process has gone, or
    reads one that is still there.  Leaving the process out after the
    first error could hide a leftover.  A psutil release with
    https://github.com/giampaolo/psutil/pull/2854 will not need this.
    """
    try:
        return read()
    except SystemError:
        return read()


def process_marker(process: psutil.Process) -> str | None:
    """Read the sample marker of a process, if it has one."""
    return _read(process.environ).get(MARKER_VARIABLE)


def marked_processes(marker: str, *, prefix: bool = False) -> list[psutil.Process]:
    """Return the live processes whose environment carries the marker.

    With *prefix*, a marker that starts with the given text counts: the
    markers of all samples of a run start with the id of the run.
    """
    found: list[psutil.Process] = []
    for process in psutil.process_iter():
        try:
            value = process_marker(process)
            if value is None or process.status() == psutil.STATUS_ZOMBIE:
                continue
        except psutil.Error:
            # Gone in the meantime, or the process of another user.
            continue
        if value == marker or (prefix and value.startswith(marker)):
            found.append(process)
    return found


def wait_until_gone(marker: str, timeout: float, *, prefix: bool = False) -> list[psutil.Process]:
    """Wait until no process carries the marker.  Return the ones that are left when the time is up."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = marked_processes(marker, prefix=prefix)
        if not remaining or time.monotonic() >= deadline:
            return remaining
        time.sleep(0.1)


def kill_leftovers(processes: list[psutil.Process], timeout: float = 5.0) -> list[Leftover]:
    """Kill the given processes and describe each of them."""
    described: list[tuple[psutil.Process, str, str]] = []
    for process in processes:
        try:
            marker = process_marker(process) or ""
            command = " ".join(_read(process.cmdline))[:COMMAND_LENGTH] or _read(process.name)
            process.kill()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as error:
            marker, command = "", f"(could not be read or killed: {error})"
        described.append((process, marker, command))
    _, alive = psutil.wait_procs([process for process, _, _ in described], timeout=timeout)
    still_running = {process.pid for process in alive}
    return [Leftover(pid=process.pid, marker=marker, command=command, killed=process.pid not in still_running) for process, marker, command in described]
