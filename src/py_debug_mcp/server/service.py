"""Transport-independent service layer for py-debug-mcp debug session management.

Contains the core logic for managing debug sessions, kept apart from the
MCP tool handlers.  These are plain async functions that can be tested
directly without an MCP transport.

The blocking DAP operations in SessionManager/DebugSession are offloaded
to a threadpool via ``asyncio.to_thread()``.
"""

import asyncio
import logging
import threading
from typing import Any, TYPE_CHECKING

from py_debug_mcp.dap_client import DEFAULT_FRAME_COUNT
from py_debug_mcp.server import breakpoint_store

if TYPE_CHECKING:
    from py_debug_mcp.dap_client import ExceptionTypes
    from py_debug_mcp.server.session_manager import DebugSession, SessionManager

logger = logging.getLogger(__name__)


class SessionNotFoundError(Exception):
    """Raised when a session ID does not correspond to an active session."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(f"Session {session_id!r} not found")


def _require_session(manager: SessionManager, session_id: str) -> DebugSession:
    """Look up a session by ID, raising SessionNotFoundError if not found."""
    session = manager.get_session(session_id)
    if session is None:
        raise SessionNotFoundError(session_id)
    return session


async def health_check() -> dict[str, Any]:
    """Return server health status."""
    return {"ok": True, "status": "running"}


async def check_environment(manager: SessionManager, **options: Any) -> dict[str, Any]:
    """Report the chosen Python and debugger without opening a session."""
    # Cancelling the asyncio task leaves its worker running. Wake it even
    # when only this request is cancelled and the server keeps running.
    cancel = threading.Event()
    try:
        data = await asyncio.to_thread(manager.check_environment, cancel=cancel, **options)
    finally:
        cancel.set()
    return {"ok": True, "data": data}


async def create_session(
    manager: SessionManager,
    breakpoint_lines: list[int],
    test_file: str | None = None,
    pytest_args: list[str] | None = None,
    *,
    primary_file: str | None = None,
    module: str | None = None,
    script: str | None = None,
    args: list[str] | None = None,
    cwd: str | None = None,
    runner: list[str] | None = None,
    env: dict[str, str] | None = None,
    env_file: str | None = None,
    python_executable: str | None = None,
    connect_timeout: float | None = None,
    breakpoint_config: str | None = None,
    breakpoint_confirmation: str | None = None,
) -> dict[str, Any]:
    """Create a new debug session (launches debugpy, connects DAP, sets breakpoints).

    Supports three calling styles (see `SessionManager.create_session`
    for full details):

    1. **Generalized**: pass *script* or *module* (with *primary_file*)
       and optional *args*, *cwd*, *runner*, *env*, *env_file*,
       *python_executable*.
    2. **Pytest shorthand**: pass *test_file* and *pytest_args*.
       Internally maps to ``module="pytest"``.
    3. **Default-to-pytest**: pass only *test_file* +
       *breakpoint_lines*, which defaults to running pytest.

    *pytest_args* is deprecated in favor of *args* + *module="pytest"*.
    """
    if pytest_args is not None:
        logger.warning(
            'create_session: `pytest_args` is deprecated; prefer `module="pytest"` with `args=[...]`',
        )
    session = await asyncio.to_thread(
        manager.create_session,
        test_file=test_file,
        breakpoint_lines=breakpoint_lines,
        pytest_args=pytest_args,
        primary_file=primary_file,
        module=module,
        script=script,
        args=args,
        cwd=cwd,
        runner=runner,
        env=env,
        env_file=env_file,
        python_executable=python_executable,
        connect_timeout=connect_timeout,
        breakpoint_config=breakpoint_config,
        breakpoint_confirmation=breakpoint_confirmation,
    )
    return {"ok": True, "session_id": session.session_id, "data": session.startup_breakpoints()}


async def terminate_session(
    manager: SessionManager,
    session_id: str,
) -> dict[str, Any]:
    """Terminate a debug session and clean up its subprocess."""
    if not await asyncio.to_thread(manager.terminate_session, session_id):
        raise SessionNotFoundError(session_id)
    return {"ok": True}


async def list_sessions(manager: SessionManager, *, include_exited: bool = False) -> dict[str, Any]:
    """Find sessions on this server across client connections."""
    sessions = await asyncio.to_thread(manager.list_sessions, include_exited=include_exited)
    return {"ok": True, "data": {"sessions": sessions}}


async def get_status(
    manager: SessionManager,
    session_id: str,
) -> dict[str, Any]:
    """Read the current state without collecting a pending stop."""
    session = _require_session(manager, session_id)
    status = await asyncio.to_thread(session.get_status)
    return {"ok": True, "data": status}


async def wait_for_stopped(
    manager: SessionManager,
    session_id: str,
    timeout: float = 60.0,  # noqa: ASYNC109 — DAP poll timeout, not asyncio
    auto_evaluate_watches: bool = True,
) -> dict[str, Any]:
    """Wait until the debuggee stops, its program ends, or *timeout* passes.

    The data field always has a ``status``: ``"stopped"`` (with
    ``reason``, ``thread_id``, ``frame_id``, ``primary_frame_id``,
    ``file``, ``line``, ``function`` and optional breakpoint IDs or
    exception details), ``"exited"`` (with
    ``return_code``) or ``"timeout"``.  See
    `DebugSession.wait_for_stopped`.

    When *auto_evaluate_watches* is True (default), the session has
    watch expressions configured and the debuggee stopped, they are
    evaluated in the frame where execution stopped and included under
    ``data["watches"]``.
    """
    session = _require_session(manager, session_id)
    # A cancelled client must not leave a worker collecting future stops.
    cancel = threading.Event()
    try:
        result = await asyncio.to_thread(session.wait_for_stopped, timeout=timeout, cancel=cancel)
    finally:
        cancel.set()
    if auto_evaluate_watches and result["status"] == "stopped" and session.list_watches():
        result["watches"] = await asyncio.to_thread(session.evaluate_watches, result["frame_id"])
    return {"ok": True, "data": result}


async def get_page_state(
    manager: SessionManager,
    session_id: str,
    frame_id: int,
) -> dict[str, Any]:
    """Get current page state.

    For Playwright sessions, returns ``url``, ``title``, and a snippet
    of visible body text (with ``available: True``).  For non-Playwright
    sessions (plain Python scripts, REST servers, etc.), returns
    ``{"available": False, "message": "..."}``.
    """
    session = _require_session(manager, session_id)
    state = await asyncio.to_thread(session.get_page_state, frame_id)
    return {"ok": True, "data": state}


async def get_threads(
    manager: SessionManager,
    session_id: str,
) -> dict[str, Any]:
    """Get the list of active threads in the debug session."""
    session = _require_session(manager, session_id)
    threads_data = await asyncio.to_thread(session.get_threads)
    return {"ok": True, "data": threads_data}


async def get_stack_trace(
    manager: SessionManager,
    session_id: str,
    thread_id: int,
    start_frame: int = 0,
    frame_count: int = DEFAULT_FRAME_COUNT,
) -> dict[str, Any]:
    """Get the current stack trace for a specific thread."""
    session = _require_session(manager, session_id)
    trace = await asyncio.to_thread(session.get_stack_trace, thread_id, start_frame, frame_count)
    return {"ok": True, "data": trace}


async def continue_execution(
    manager: SessionManager,
    session_id: str,
    thread_id: int,
) -> dict[str, Any]:
    """Continue test execution past the current breakpoint."""
    session = _require_session(manager, session_id)
    await asyncio.to_thread(session.continue_execution, thread_id)
    return {"ok": True}


async def step_over(
    manager: SessionManager,
    session_id: str,
    thread_id: int,
) -> dict[str, Any]:
    """Step over the current line (execute without entering functions)."""
    session = _require_session(manager, session_id)
    await asyncio.to_thread(session.step_over, thread_id)
    return {"ok": True}


async def get_step_in_targets(manager: SessionManager, session_id: str, frame_id: int) -> dict[str, Any]:
    session = _require_session(manager, session_id)
    return {"ok": True, "data": await asyncio.to_thread(session.get_step_in_targets, frame_id)}


async def step_in(
    manager: SessionManager,
    session_id: str,
    thread_id: int,
    target_id: int | None = None,
) -> dict[str, Any]:
    """Step into the next call or a selected target."""
    session = _require_session(manager, session_id)
    await asyncio.to_thread(session.step_in, thread_id, target_id)
    return {"ok": True}


async def step_out(
    manager: SessionManager,
    session_id: str,
    thread_id: int,
) -> dict[str, Any]:
    """Step out of the current function."""
    session = _require_session(manager, session_id)
    await asyncio.to_thread(session.step_out, thread_id)
    return {"ok": True}


async def evaluate(
    manager: SessionManager,
    session_id: str,
    expression: str,
    frame_id: int,
) -> dict[str, Any]:
    """Evaluate a Python expression in the debug frame context."""
    session = _require_session(manager, session_id)
    result = await asyncio.to_thread(session.evaluate_expression, expression, frame_id)
    return {"ok": True, "data": result}


# ---------------------------------------------------------------------------
# Breakpoint management
# ---------------------------------------------------------------------------


async def save_breakpoint_config(manager: SessionManager, session_id: str, name: str) -> dict[str, Any]:
    """Create a named configuration from this session and select it."""
    session = _require_session(manager, session_id)
    await asyncio.to_thread(session.save_breakpoint_config, name)
    return {"ok": True, "data": {"breakpoint_config": name}}


async def deselect_breakpoint_config(manager: SessionManager, session_id: str) -> dict[str, Any]:
    """Stop saving edits in this session without changing the saved configuration."""
    session = _require_session(manager, session_id)
    await asyncio.to_thread(session.deselect_breakpoint_config)
    return {"ok": True}


async def list_breakpoint_configs(cwd: str) -> dict[str, Any]:
    """List configuration names without reading their expressions."""
    names = await asyncio.to_thread(breakpoint_store.list_configs, cwd)
    return {"ok": True, "data": {"names": names}}


async def get_breakpoint_config(cwd: str, name: str) -> dict[str, Any]:
    """Read a named configuration and check its project identity."""

    def inspect() -> dict[str, Any]:
        return breakpoint_store.BreakpointConfig(cwd, name).inspect()

    return {"ok": True, "data": await asyncio.to_thread(inspect)}


async def delete_breakpoint_config(cwd: str, name: str) -> dict[str, Any]:
    """Delete a saved configuration without changing any running program."""
    await asyncio.to_thread(breakpoint_store.delete_config, cwd, name)
    return {"ok": True}


async def add_breakpoints(
    manager: SessionManager,
    session_id: str,
    lines: list[int],
    options: dict[int, dict[str, str]] | None = None,
    file: str | None = None,
) -> dict[str, Any]:
    """Add breakpoints at the given lines.

    The data holds ``breakpoints`` (the requested lines of every file)
    and ``results`` (debugpy's answer for each line of the changed file).

    *options* maps line numbers to DAP breakpoint properties:
    ``condition``, ``hitCondition``, ``logMessage``.

    *file* defaults to the session's primary file.
    """
    session = _require_session(manager, session_id)
    updated = await asyncio.to_thread(session.add_breakpoints, lines, options, file)
    return {"ok": True, "data": updated}


async def remove_breakpoints(
    manager: SessionManager,
    session_id: str,
    lines: list[int],
    file: str | None = None,
) -> dict[str, Any]:
    """Remove breakpoints at the given lines.

    The data holds ``breakpoints`` and ``results`` as for `add_breakpoints`.

    *file* defaults to the session's primary file.
    """
    session = _require_session(manager, session_id)
    updated = await asyncio.to_thread(session.remove_breakpoints, lines, file)
    return {"ok": True, "data": updated}


async def list_breakpoints(
    manager: SessionManager,
    session_id: str,
    *,
    include_results: bool = False,
) -> dict[str, Any]:
    """List requested lines and optionally the latest debugger answers for all files."""
    session = _require_session(manager, session_id)
    return {"ok": True, "data": session.breakpoint_snapshot(include_results=include_results)}


async def set_function_breakpoints(manager: SessionManager, session_id: str, names: list[str]) -> dict[str, Any]:
    session = _require_session(manager, session_id)
    return {"ok": True, "data": await asyncio.to_thread(session.set_function_breakpoints, names)}


async def list_function_breakpoints(manager: SessionManager, session_id: str) -> dict[str, Any]:
    return {"ok": True, "data": _require_session(manager, session_id).list_function_breakpoints()}


# ---------------------------------------------------------------------------
# Exception breakpoints
# ---------------------------------------------------------------------------


async def get_exception_info(
    manager: SessionManager,
    session_id: str,
    thread_id: int,
) -> dict[str, Any]:
    """Get the exception and traceback without collecting the stop."""
    session = _require_session(manager, session_id)
    result = await asyncio.to_thread(session.get_exception_info, thread_id)
    return {"ok": True, "data": result}


async def set_exception_breakpoints(
    manager: SessionManager,
    session_id: str,
    filters: list[str],
    exception_types: ExceptionTypes | None = None,
) -> dict[str, Any]:
    """Replace the filters or class-specific break modes."""
    session = _require_session(manager, session_id)
    result = await asyncio.to_thread(session.set_exception_breakpoints, filters, exception_types)
    return {"ok": True, "data": result}


# ---------------------------------------------------------------------------
# Variable inspection
# ---------------------------------------------------------------------------


async def get_scopes(
    manager: SessionManager,
    session_id: str,
    frame_id: int,
) -> dict[str, Any]:
    """Get the scopes (locals, globals, etc.) for a stack frame."""
    session = _require_session(manager, session_id)
    result = await asyncio.to_thread(session.get_scopes, frame_id)
    return {"ok": True, "data": result}


async def get_variables(
    manager: SessionManager,
    session_id: str,
    variables_reference: int,
) -> dict[str, Any]:
    """Get variables for a scope or compound variable.

    Use a positive reference from evaluate_expression, get_scopes or
    a previous get_variables call to drill into nested objects.
    """
    session = _require_session(manager, session_id)
    result = await asyncio.to_thread(session.get_variables, variables_reference)
    return {"ok": True, "data": result}


async def set_variable(
    manager: SessionManager,
    session_id: str,
    variables_reference: int,
    name: str,
    value: str,
) -> dict[str, Any]:
    """Set a variable's value in the given scope or container."""
    session = _require_session(manager, session_id)
    result = await asyncio.to_thread(
        session.set_variable,
        variables_reference,
        name,
        value,
    )
    return {"ok": True, "data": result}


# ---------------------------------------------------------------------------
# Watch expressions
# ---------------------------------------------------------------------------


async def add_watch(
    manager: SessionManager,
    session_id: str,
    expression: str,
) -> dict[str, Any]:
    """Add a watch expression. Returns the updated watch list."""
    session = _require_session(manager, session_id)
    watches = session.add_watch(expression)
    return {"ok": True, "data": {"watches": watches}}


async def remove_watch(
    manager: SessionManager,
    session_id: str,
    expression: str,
) -> dict[str, Any]:
    """Remove a watch expression. Returns the updated watch list."""
    session = _require_session(manager, session_id)
    watches = session.remove_watch(expression)
    return {"ok": True, "data": {"watches": watches}}


async def list_watches(
    manager: SessionManager,
    session_id: str,
) -> dict[str, Any]:
    """List all current watch expressions."""
    session = _require_session(manager, session_id)
    watches = session.list_watches()
    return {"ok": True, "data": {"watches": watches}}


async def evaluate_watches(
    manager: SessionManager,
    session_id: str,
    frame_id: int,
) -> dict[str, Any]:
    """Evaluate all watch expressions in the given frame."""
    session = _require_session(manager, session_id)
    results = await asyncio.to_thread(session.evaluate_watches, frame_id)
    return {"ok": True, "data": {"results": results}}


# ---------------------------------------------------------------------------
# Execution control (pause / goto)
# ---------------------------------------------------------------------------


async def pause(
    manager: SessionManager,
    session_id: str,
    thread_id: int,
) -> dict[str, Any]:
    """Pause (break into) a running thread."""
    session = _require_session(manager, session_id)
    await asyncio.to_thread(session.pause, thread_id)
    return {"ok": True}


async def goto_targets(
    manager: SessionManager,
    session_id: str,
    line: int,
    file: str | None = None,
) -> dict[str, Any]:
    """Get available goto targets for a line in a file.

    *file* defaults to the session's primary file.
    """
    session = _require_session(manager, session_id)
    result = await asyncio.to_thread(session.goto_targets, line, file)
    return {"ok": True, "data": result}


async def goto(
    manager: SessionManager,
    session_id: str,
    thread_id: int,
    target_id: int,
) -> dict[str, Any]:
    """Jump execution to a goto target."""
    session = _require_session(manager, session_id)
    await asyncio.to_thread(session.goto, thread_id, target_id)
    return {"ok": True}
