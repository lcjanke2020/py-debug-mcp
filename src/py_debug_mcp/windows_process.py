"""Own the complete local process tree of one Windows launch or probe.

Assign the job in CreateProcessW, before any user code can spawn children.
Only the server owns the job handle. Closing it also ends the tree if the
server dies without calling terminate().
"""

import ctypes as ct
import math
import os
import subprocess
import sys
import time
import weakref
from contextlib import ExitStack, contextmanager, suppress
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID, WORD
from functools import cmp_to_key
from threading import Lock
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterator

if sys.platform != "win32":
    raise ImportError("Windows process jobs require Windows")

import msvcrt


class _StartupInfoEx(ct.Structure):
    _fields_ = [
        ("cb", DWORD),
        ("reserved", LPVOID),
        ("desktop", LPVOID),
        ("title", LPVOID),
        ("x", DWORD),
        ("y", DWORD),
        ("width", DWORD),
        ("height", DWORD),
        ("columns", DWORD),
        ("rows", DWORD),
        ("fill", DWORD),
        ("flags", DWORD),
        ("show", WORD),
        ("reserved_size", WORD),
        ("reserved_data", LPVOID),
        ("stdin", HANDLE),
        ("stdout", HANDLE),
        ("stderr", HANDLE),
        ("attributes", LPVOID),
    ]


class _ProcessInfo(ct.Structure):
    _fields_ = [("process", HANDLE), ("thread", HANDLE), ("pid", DWORD), ("tid", DWORD)]


class _BasicLimits(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_int64),
        ("job_time", ct.c_int64),
        ("flags", DWORD),
        ("minimum", ct.c_size_t),
        ("maximum", ct.c_size_t),
        ("active", DWORD),
        ("affinity", ct.c_size_t),
        ("priority", DWORD),
        ("scheduling", DWORD),
    ]


class _ExtendedLimits(ct.Structure):
    _fields_ = [("basic", _BasicLimits), ("io", ct.c_uint64 * 6), ("memory", ct.c_size_t * 4)]


_kernel = ct.WinDLL("kernel32", use_last_error=True)


def _api(name, result, *args):
    function = getattr(_kernel, name)
    function.argtypes = args
    function.restype = result
    return function


_compare = _api("CompareStringOrdinal", ct.c_int, LPCWSTR, ct.c_int, LPCWSTR, ct.c_int, BOOL)
_create_job = _api("CreateJobObjectW", HANDLE, LPVOID, LPCWSTR)
_set_job = _api("SetInformationJobObject", BOOL, HANDLE, DWORD, LPVOID, DWORD)
_query_job = _api("QueryInformationJobObject", BOOL, HANDLE, DWORD, LPVOID, DWORD, LPVOID)
_end_job = _api("TerminateJobObject", BOOL, HANDLE, DWORD)
_in_job = _api("IsProcessInJob", BOOL, HANDLE, HANDLE, LPVOID)
_init = _api("InitializeProcThreadAttributeList", BOOL, LPVOID, DWORD, DWORD, LPVOID)
_update = _api("UpdateProcThreadAttribute", BOOL, LPVOID, DWORD, ct.c_size_t, LPVOID, ct.c_size_t, LPVOID, LPVOID)
_delete = _api("DeleteProcThreadAttributeList", None, LPVOID)
_create = _api("CreateProcessW", BOOL, LPCWSTR, LPVOID, LPVOID, LPVOID, BOOL, DWORD, LPVOID, LPCWSTR, LPVOID, LPVOID)
_open = _api("OpenProcess", HANDLE, DWORD, BOOL, DWORD)
_wait = _api("WaitForSingleObject", DWORD, HANDLE, DWORD)
_exit_code = _api("GetExitCodeProcess", BOOL, HANDLE, LPVOID)
_close = _api("CloseHandle", BOOL, HANDLE)

_JOB_LIST = 0x0002000D
_HANDLE_LIST = 0x00020002
_KILL_ON_JOB_CLOSE = 0x2000
_LIMIT_ACTIVE_PROCESS = 0x8
_EXTENDED_LIMIT_INFORMATION = 9
_BASIC_PROCESS_ID_LIST = 3
_STARTF_USESTDHANDLES = 0x100
_EXTENDED_STARTUPINFO_PRESENT = 0x80000
_CREATE_UNICODE_ENVIRONMENT = 0x400
_WAIT_TIMEOUT = 258
_ERROR_MORE_DATA = 234
_ERROR_INVALID_PARAMETER = 87
_SYNCHRONIZE = 0x100000
_QUERY_LIMITED_INFORMATION = 0x1000


def _check(result: int) -> int:
    if not result:
        raise ct.WinError(ct.get_last_error())
    return result


def _limits(job: int, *, stopping: bool = False) -> None:
    limits = _ExtendedLimits()
    limits.basic.flags = _KILL_ON_JOB_CLOSE
    if stopping:
        # Disallow new members between enumerating the job and ending it.
        limits.basic.flags |= _LIMIT_ACTIVE_PROCESS
        limits.basic.active = 0
    _check(_set_job(job, _EXTENDED_LIMIT_INFORMATION, ct.byref(limits), ct.sizeof(limits)))


@contextmanager
def _attributes(job: int, handles: list[int]) -> Iterator[ct.Array]:
    size = ct.c_size_t()
    _init(None, 2, 0, ct.byref(size))
    attributes = ct.create_string_buffer(size.value)
    _check(_init(attributes, 2, 0, ct.byref(size)))
    try:
        jobs = (HANDLE * 1)(job)
        streams = (HANDLE * len(handles))(*handles)
        _check(_update(attributes, 0, _JOB_LIST, jobs, ct.sizeof(jobs), None, None))
        _check(_update(attributes, 0, _HANDLE_LIST, streams, ct.sizeof(streams), None, None))
        yield attributes
    finally:
        _delete(attributes)


def _compare_keys(left: str, right: str) -> int:
    # CompareStringOrdinal returns 1, 2 or 3 for less, equal or greater.
    return _check(_compare(left, -1, right, -1, 1)) - 2


def merge_environment(base: dict[str, str], overrides: dict[str, str]) -> dict[str, str]:
    """Keep the last value for each Windows name, in environment block order."""
    # A dict update would keep an inherited key in its original position,
    # ahead of a differently spelled override. Sort both layers together.
    entries = [*base.items(), *overrides.items()]
    if any(not key or "\0" in key + value or "=" in key[1:] for key, value in entries):
        raise ValueError("Invalid environment for Windows process")
    ordinal = cmp_to_key(_compare_keys)
    merged: dict[str, str] = {}
    previous = None
    for name, value in sorted(entries, key=lambda pair: ordinal(pair[0])):
        # os.get_exec_path looks up this exact spelling during discovery.
        key = "PATH" if _compare_keys(name, "PATH") == 0 else name
        if previous is not None and _compare_keys(previous, key) == 0:
            del merged[previous]
        merged[key] = value
        previous = key
    return merged


def _start(job: int, command: list[str], cwd: str | None, env: dict[str, str], streams: list[int]) -> _ProcessInfo:
    # CreateProcessW can modify the command line.
    if any("\0" in part for part in [*command, cwd or ""]):
        raise ValueError("Invalid command for Windows process")
    argv = ct.create_unicode_buffer(subprocess.list2cmdline(command))
    # LaunchEnvironment.prepare supplies the sorted, case-insensitive merge.
    # create_unicode_buffer adds the final NUL.
    block = ct.create_unicode_buffer("".join(f"{key}={value}\0" for key, value in env.items()) or "\0")
    info = _ProcessInfo()
    startup = _StartupInfoEx()
    startup.cb = ct.sizeof(startup)
    startup.flags = _STARTF_USESTDHANDLES
    startup.stdin, startup.stdout, startup.stderr = streams
    flags = _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT | subprocess.CREATE_NO_WINDOW
    with _attributes(job, streams) as attributes:
        startup.attributes = ct.addressof(attributes)
        _check(_create(None, argv, None, None, 1, flags, block, cwd, ct.byref(startup), ct.byref(info)))
    _close(info.thread)
    return info


def _members(job: int, deadline: float) -> list[int]:
    # JOBOBJECT_BASIC_PROCESS_ID_LIST starts with two DWORD counts, then
    # a variable number of pointer-sized process IDs.
    capacity = 16
    while time.monotonic() < deadline:
        data = ct.create_string_buffer(8 + capacity * ct.sizeof(ct.c_size_t))
        counts = (DWORD * 2).from_buffer(data)
        if _query_job(job, _BASIC_PROCESS_ID_LIST, data, len(data), None):
            if counts[0] == counts[1]:
                return list((ct.c_size_t * counts[1]).from_buffer(data, 8))
        elif ct.get_last_error() != _ERROR_MORE_DATA:
            raise ct.WinError(ct.get_last_error())
        if counts[0] > capacity:
            capacity = counts[0]
        elif counts[1] == capacity:
            capacity *= 2
        else:
            # A process may have exited during the query.
            time.sleep(0.01)
    raise TimeoutError("Could not enumerate Windows processes during job cleanup")


def _signaled(handle: int, timeout: float | None) -> bool:
    milliseconds = 0xFFFFFFFF if timeout is None else max(0, math.ceil(timeout * 1000))
    result = _wait(handle, milliseconds)
    if result == _WAIT_TIMEOUT:
        return False
    if result:
        raise ct.WinError(ct.get_last_error())
    return True


class WindowsProcess:
    """Poll and wait on the launcher, but terminate the entire job."""

    def __init__(self, command: list[str], cwd: str | None, env: dict[str, str]) -> None:
        self.args = command
        self.returncode: int | None = None
        self._stop_lock = Lock()
        self._pending: dict[int, int] = {}
        self._unverified: set[int] | None = None
        self._snapshot_lost = False
        self._stop_deadline: float | None = None
        with ExitStack() as resources, ExitStack() as child:
            stdin = child.enter_context(open(os.devnull, "rb"))
            streams = [msvcrt.get_osfhandle(stdin.fileno())]
            pipes = []
            for _ in range(2):
                reader, writer = os.pipe()
                child.callback(os.close, writer)
                pipes.append(resources.enter_context(os.fdopen(reader, "rb", buffering=0)))
                streams.append(msvcrt.get_osfhandle(writer))
            self.stdout, self.stderr = pipes
            # ExitStack unwinds in reverse. Close the job before the readers
            # so a blocked pipe read cannot wait on a still-running child.
            self._job = _check(_create_job(None, None))
            job_handles = resources.enter_context(ExitStack())
            job_handles.callback(_close, self._job)
            _limits(self._job)
            for handle in streams:
                os.set_handle_inheritable(handle, True)  # noqa: FBT003 - positional-only
            info = _start(self._job, command, cwd, env, streams)
            self.pid = info.pid
            self._process = info.process
            resources.callback(_close, self._process)
            self._job_handles = job_handles
            # A concurrent status request may still be waiting on the
            # launcher after termination. Keep its handle until the last user.
            # During interpreter shutdown the manager still needs these
            # handles. Windows closes any leftovers on process exit.
            weakref.finalize(self, resources.pop_all().close).atexit = False

    def poll(self) -> int | None:
        if self.returncode is None and _signaled(self._process, 0):
            self.wait()
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            if not _signaled(self._process, timeout):
                raise subprocess.TimeoutExpired(self.args, timeout or 0)
            code = DWORD()
            _check(_exit_code(self._process, ct.byref(code)))
            self.returncode = code.value
        return self.returncode

    def _track_members(self, deadline: float) -> None:
        if self._snapshot_lost:
            raise OSError(
                "Windows cannot verify child exits because the original process list was unavailable. Finish other sessions, then restart the server."
            )
        if self._unverified is None:
            # Freeze membership before DAP can tell the program to exit.
            # After a forced stop, a fresh list could already be empty.
            _limits(self._job, stopping=True)
            self._unverified = set(_members(self._job, deadline))
            self._unverified.discard(self.pid)
        for pid in tuple(self._unverified):
            if time.monotonic() >= deadline:
                raise TimeoutError("Could not collect Windows process handles during job cleanup")
            self._track_member(pid)
            self._unverified.remove(pid)

    def _track_member(self, pid: int) -> None:
        handle = _open(_SYNCHRONIZE | _QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle and ct.get_last_error() == _ERROR_INVALID_PARAMETER:
            return  # Already exited.
        _check(handle)
        # Never wait on a different process that reused this PID.
        member = BOOL()
        try:
            _check(_in_job(handle, self._job, ct.byref(member)))
        except OSError:
            _close(handle)
            raise
        if member.value:
            self._job_handles.callback(_close, handle)
            self._pending[pid] = handle
        else:
            _close(handle)

    def _prepare_stop(self) -> float:
        deadline = time.monotonic() + 5
        try:
            self._track_members(deadline)
        except OSError as error:
            # Still request termination. With a complete snapshot we can
            # retry missing handles. Without one, the original set of
            # children cannot be reconstructed after the stop request.
            if self._unverified is None:
                self._snapshot_lost = True
            if not _end_job(self._job, 1):
                error.add_note(f"Stopping the job also failed: {ct.WinError(ct.get_last_error())}")
            raise
        return deadline

    def prepare_stop(self) -> None:
        """Capture child handles before disconnecting the debugger."""
        with self._stop_lock:
            if self._job:
                self._stop_deadline = self._prepare_stop()

    def terminate(self) -> None:
        with self._stop_lock:
            if not self._job:
                return
            # Probes have no DAP connection and enter here directly.
            deadline = self._stop_deadline or self._prepare_stop()
            self._stop_deadline = None
            with suppress(subprocess.TimeoutExpired):
                self.wait(timeout=max(0, min(0.1, deadline - time.monotonic())))
            _check(_end_job(self._job, 1))
            # The job can report zero active members before their handles
            # signal. Keep the handles for another attempt on timeout.
            for pid, handle in [(self.pid, self._process), *self._pending.items()]:
                if not _signaled(handle, deadline - time.monotonic()):
                    raise TimeoutError(f"Windows process {pid} did not exit during job cleanup")
            self.wait()
            self.close_job()

    kill = terminate

    def close_job(self) -> None:
        """Last resort for a failed launch or probe with no owner to retry."""
        self._job_handles.close()
        self._job = 0
        self._pending.clear()
        self._unverified = None
