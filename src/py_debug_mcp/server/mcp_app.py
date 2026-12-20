"""py-debug-mcp server for DAP session management.

Exposes debugpy/DAP debugging sessions as structured MCP (Model Context
Protocol) tools so any MCP-compatible client or AI agent can drive a
Python debugger natively.

Uses SSE transport so that debug sessions survive independently of any
particular client connection.

The tool handlers are thin wrappers that validate input, call the shared
service layer, and return structured results.
"""

import atexit
import logging
import os
import signal
import sys
import threading
from typing import Annotated, Any, TYPE_CHECKING

from mcp.server.fastmcp import FastMCP
from pydantic import Field, StrictInt, WrapValidator

from py_debug_mcp.dap_client import DEFAULT_FRAME_COUNT, ExceptionTypes
from py_debug_mcp.server import DEFAULT_PORT
from py_debug_mcp.server import service
from py_debug_mcp.server.session_manager import SessionManager


if TYPE_CHECKING:
    from types import FrameType

    from starlette.applications import Starlette
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

# FastMCP pre-parses JSON strings for unions. Keep the underlying type
# str so "null" remains a name. Only omission and actual JSON null map
# to the internal empty default. An explicit empty string is invalid.
_NonemptyString = Annotated[str, Field(min_length=1)]
_ConfigArgument = Annotated[
    _NonemptyString,
    WrapValidator(lambda value, validate: "" if value is None else validate(value), json_schema_input_type=_NonemptyString | None),
]
_CONFIG_DEFAULT = Field(default_factory=str)


class _SingleSseResponse:
    """Keep FastMCP's empty return response off an already finished stream."""

    def __init__(self, app: ASGIApp, path: str) -> None:
        self.app = app
        self.path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Mounted Starlette apps can receive a local path, an explicit
        # route_path (0.34), or a full path prefixed by root_path.
        if scope["type"] != "http" or scope["method"] != "GET" or scope.get("route_path", scope["path"]) not in (
            self.path,
            scope.get("root_path", "") + self.path,
        ):
            await self.app(scope, receive, send)
            return

        # FastMCP 1.x streams directly through ASGI, then returns a blank
        # Starlette Response. On shutdown the client can still be connected
        # when Starlette tries to send that second response.
        started = False
        complete = False
        duplicate = False

        async def send_once(message: Message) -> None:
            nonlocal started, complete, duplicate
            if message["type"] == "http.response.start":
                if started and message["status"] == 200 and message.get("headers") == [(b"content-length", b"0")]:
                    duplicate = True
                    return
                started = True
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                # Older SSE transports leave the stream open on shutdown.
                # In that case the empty body finishes the first response.
                if complete and duplicate and not message.get("body"):
                    return
                complete = True
            await send(message)

        await self.app(scope, receive, send_once)


class _SseServer(FastMCP):
    def sse_app(self, mount_path: str | None = None) -> Starlette:
        app = super().sse_app(mount_path)
        app.add_middleware(_SingleSseResponse, path=self.settings.sse_path)
        return app


def create_mcp_server(  # noqa: C901 — complexity from tool registrations in one closure
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    manager: SessionManager | None = None,
) -> FastMCP:
    """Build and return the MCP server with all tools registered.

    The *manager* parameter enables dependency injection: pass a mock
    SessionManager in tests, or omit it to get a real one in production.
    The manager instance is captured by closure — no global mutable state.
    """
    mgr = manager or SessionManager()

    mcp = _SseServer(
        name="py-debug-mcp",
        instructions=(
            "DAP session management for general-purpose Python debugging. "
            "Use these tools to launch any Python program (test files, scripts, "
            "or `python -m module` invocations) under debugpy, set breakpoints, "
            "step through code, evaluate expressions, and inspect runtime state. "
            "After a reconnect, use list_sessions and get_status to find an existing pause. "
            "Use save_breakpoint_config to reuse breakpoints on a fresh launch. "
            "When debugging a Playwright test, `get_page_state` additionally "
            "exposes the live browser page; for non-Playwright sessions it "
            "reports `available: false` and the other tools work the same."
        ),
        host=host,
        port=port,
    )

    # -----------------------------------------------------------------
    # Tool definitions — thin wrappers around the service layer
    # -----------------------------------------------------------------

    @mcp.tool()
    async def health_check() -> dict[str, Any]:
        """Check if the py-debug-mcp server is running and healthy."""
        return await service.health_check()

    @mcp.tool()
    async def check_environment(
        cwd: str | None = None,
        runner: list[str] | None = None,
        python_executable: str | None = None,
        env: dict[str, str] | None = None,
        env_file: str | None = None,
        connect_timeout: float | None = None,
    ) -> dict[str, Any]:
        """Check Python and debugpy using the same options as create_session.

        Runs the interpreter and any wrapper, and may build project dependencies.
        No target program or debug session is started. Returns python_executable,
        python_version, debugpy_version and temporary. A temporary interpreter
        path belongs only to this check. Omit it when creating the session.
        """
        return await service.check_environment(
            mgr,
            cwd=cwd,
            runner=runner,
            python_executable=python_executable,
            env=env,
            env_file=env_file,
            connect_timeout=connect_timeout,
        )

    @mcp.tool()
    async def create_session(
        breakpoint_lines: list[int],
        test_file: str | None = None,
        pytest_args: list[str] | None = None,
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
        breakpoint_config: _ConfigArgument = _CONFIG_DEFAULT,
        breakpoint_confirmation: _ConfigArgument = _CONFIG_DEFAULT,
    ) -> dict[str, Any]:
        """Create a new debug session.

        Launches a Python program under debugpy, connects the DAP client,
        and sets breakpoints at the specified line numbers.  Returns a
        session_id for use with all other tools, and under `data` the
        same `breakpoints` and `results` that `add_breakpoints` returns,
        including `breakpoint_id` when available. Match these IDs with
        `hit_breakpoint_ids` on a stop. Restoring function breakpoints
        also returns their new bindings in `data.function_results`.

        **Three calling styles are supported:**

        1. *General-purpose script*: pass `script="path/to/program.py"`
           (and optional `args`).  `primary_file` defaults to `script`.

        2. *General-purpose module*: pass `module="myapp"` and
           `primary_file="src/myapp/handler.py"` (the source file your
           breakpoints live in).  Use `args` for module arguments.

        3. *Pytest shorthand*: pass `test_file=` and optional
           `pytest_args=`.  Internally maps to `module="pytest"`.  If
           neither `module` nor `script` is set, this is the default.

        Other parameters:
          - `breakpoint_config`: restore a name from list_breakpoint_configs
            before execution starts. Pass the same project `cwd` and
            `breakpoint_lines=[]`. This can run saved conditions and log
            expressions. Only select a trusted configuration. Edits are
            saved to that name. Omit it for a session-only launch.
          - `breakpoint_confirmation`: if the project changed or its identity
            cannot be verified, inspect get_breakpoint_config first. Only
            pass its data.confirmation after the user approves these saved
            expressions for this project. Never retry automatically.
          - `cwd`: working directory for the launched process.  Relative
            `script`, `primary_file`, `test_file` and `env_file` paths,
            and relative `file` paths given to the breakpoint tools
            later, are taken from it.
          - `runner`: omit to use the project's existing .venv or let
            uv run --isolated prepare the target in cwd. Pass [] to use
            PATH (python or python3). Both use the server's debugpy.
            A custom prefix runs Python with -m debugpy and requires
            debugpy in that environment. On Linux and macOS a custom
            runner must exec Python or forward SIGTERM and wait for it
            to exit.
          - `python_executable`: select an interpreter directly, e.g.
            "/path/to/.venv/bin/python". With a custom runner this is
            the interpreter inside the runner (default "python").
          - `env`: extra environment variables (merged on top of os.environ)
          - `env_file`: path to a dotenv-format (`KEY=VALUE` per line)
            file whose entries are loaded into the debuggee's
            environment.  When both `env_file` and `env` are
            supplied, `env` overrides matching keys (so per-call
            overrides layer on top of the file).  The file must
            exist; missing files raise an error rather than being
            silently ignored.  Blank entries (`KEY` or `KEY=`) are
            ignored rather than used to shadow inherited environment
            variables with empty strings.
          - `connect_timeout`: seconds to wait for debugpy to start
            listening (default 30).  Raise it when the runner is slow to
            start, for example a first `uv run` that has to build the
            environment.
          - `pytest_args`: **deprecated**; use `args=` with `module="pytest"`

        Only the launched program is debugged.  A Python process that the
        program starts itself, through `subprocess` or `multiprocessing`
        for example, runs without the debugger.

        Note: passing `pytest_args` together with `module` or `script` is
        an error.  Passing both `test_file` and `script` is an error
        (use `primary_file` instead of `test_file` in script mode).
        """
        return await service.create_session(
            manager=mgr,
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
            breakpoint_config=breakpoint_config or None,
            breakpoint_confirmation=breakpoint_confirmation or None,
        )

    @mcp.tool()
    async def terminate_session(session_id: str) -> dict[str, Any]:
        """Terminate a debug session and clean up its subprocess.

        On Windows this ends the whole local process tree, including
        children left by a program that already exited. If cleanup fails,
        retry with the same session ID. If the retry says the original
        process list was unavailable, finish other sessions and restart
        the server.
        """
        return await service.terminate_session(
            manager=mgr,
            session_id=session_id,
        )

    @mcp.tool()
    async def list_sessions(include_exited: bool = False) -> dict[str, Any]:
        """Find live programs on this server, including after reconnecting.

        Each entry in `data.sessions` gives the session_id, status, cwd,
        script or module, primary_file and pid (null until debugpy reports
        it). The status values are the same as for get_status. Retry on
        "busy". Use get_status with the chosen session_id to inspect a stop.
        If present, breakpoint_config names the selected configuration.

        Pass include_exited=True to also find programs that ended before
        you reconnected. Read their output with get_status and remove them
        with terminate_session. Listing never launches or resumes a program.
        """
        return await service.list_sessions(mgr, include_exited=include_exited)

    @mcp.tool()
    async def get_status(session_id: str) -> dict[str, Any]:
        """Inspect the current state, including a stop already reported by wait_for_stopped.

        `data.status` is one of "running", "stopped", "exited", "busy",
        "partial" or "disconnected".

        Only "stopped" includes reason, file, line, function, thread_id,
        frame_id and primary_frame_id as in wait_for_stopped. It also
        includes hit_breakpoint_ids, exception_text and exception_description
        when available. Each exception field is at most 2,000 characters.
        Use get_exception_info with this thread_id for the traceback.
        Reading status leaves any pending stop available.
        It does not evaluate watches or disable Playwright timeouts.

        "busy" means another operation is in progress. Retry get_status.
        "partial" means only some threads resumed. "disconnected" means
        the server lost its debugger connection.

        `alive` reports subprocess health. Once the subprocess exits,
        the result includes return_code and any captured stdout and stderr.

        `debugger_output` holds the end of what the debugger itself
        reported, when there is any.  Logpoint messages arrive there and
        not in `stdout`.  It is returned while the program runs as well as
        after it has ended.
        """
        return await service.get_status(
            manager=mgr,
            session_id=session_id,
        )

    @mcp.tool()
    async def wait_for_stopped(
        session_id: str,
        timeout: float = 60.0,  # noqa: ASYNC109 — DAP poll timeout, not asyncio
    ) -> dict[str, Any]:
        """Wait until the program stops, ends, or the timeout passes.

        Long-polls the debugger.  `data.status` says what happened:

        - `"stopped"`: execution is paused.  `reason` is why (`breakpoint`,
          `step`, `exception`, `pause`, ...).  `thread_id` and `frame_id`
          identify where; `file`, `line` and `function` describe that
          frame.  Use `frame_id` with `evaluate_expression`, `get_scopes`
          and the other frame tools.  `primary_frame_id` is the frame in
          the session's primary file; it equals `frame_id` unless
          execution stopped in another file, and is the one to pass to
          `get_page_state`. Match `hit_breakpoint_ids` to the
          `breakpoint_id` values in effect when execution stopped.
          A queued stop keeps its original IDs across edits. If IDs
          are missing or no longer match, compare `file` and `line`
          with the results' `file` and `bound_line`. When several lines
          bind to one location, debugpy can omit the IDs and the exact
          request may be ambiguous.
          For exceptions, `exception_text` and `exception_description`
          usually give the type and message. An empty message can appear
          as `exception: no description`. Each field is limited to 2,000
          characters including a notice with the original length if cut.
          Use get_exception_info with this thread_id for the traceback.
        - `"exited"`: the program has ended.  `return_code` is its exit
          code, or null if the process had not finished yet; `get_status`
          has the output.  Every later call returns this at once.
        - `"timeout"`: the wait did not collect a stop or observe an exit
          before its deadline.
          Each stop is reported once. Use `get_status` to check for a
          pause that was already reported, including after reconnecting.
          If running, wait again or use `pause` to interrupt the program.

        A `timeout` of 0 checks for a pending stop or an exit without waiting.
        If another call is using the debugger connection, the check returns
        `"timeout"` and leaves any stop pending. Retry when that call finishes.

        Call this after every request that sets the program running again.
        When a thread resumes, the debugger discards that thread's
        uncollected stop. If another thread stays paused, you can still
        collect its stop.

        Collecting a stop evaluates configured watches in the stopped
        frame and includes their values under `watches`. It also disables
        Playwright timeouts for a page in the primary frame.
        """
        result = await service.wait_for_stopped(
            manager=mgr,
            session_id=session_id,
            timeout=timeout,
        )
        return result

    @mcp.tool()
    async def get_page_state(
        session_id: str,
        frame_id: int,
    ) -> dict[str, Any]:
        """Get browser page state when a Playwright page is available.

        For Playwright sessions, returns the page URL, title, and visible
        text content (with `available: True`).  For non-Playwright debug
        sessions (plain scripts, REST servers, etc.), returns
        `{"available": False, "message": "..."}` — the rest of the
        debugger still works normally.

        Pass the `primary_frame_id` from `get_status` or `wait_for_stopped`
        at the current pause. That is the test's frame, where `page` is in scope.
        """
        return await service.get_page_state(
            manager=mgr,
            session_id=session_id,
            frame_id=frame_id,
        )

    @mcp.tool()
    async def get_threads(session_id: str) -> dict[str, Any]:
        """Get the list of active threads in the debug session."""
        return await service.get_threads(
            manager=mgr,
            session_id=session_id,
        )

    @mcp.tool()
    async def get_stack_trace(
        session_id: str,
        thread_id: int,
        start_frame: Annotated[StrictInt, Field(ge=0)] = 0,
        frame_count: Annotated[StrictInt, Field(gt=0)] = DEFAULT_FRAME_COUNT,
    ) -> dict[str, Any]:
        """Read a page of a paused thread's stack, starting at frame zero by default.

        Request up to frame_count frames (default 20). Add the length of
        data.body.stackFrames to start_frame for the next page. Stop at
        data.body.totalFrames if supplied or when a page is empty. Use
        frame IDs with get_scopes and evaluate_expression at this pause.
        """
        return await service.get_stack_trace(
            manager=mgr,
            session_id=session_id,
            thread_id=thread_id,
            start_frame=start_frame,
            frame_count=frame_count,
        )

    @mcp.tool()
    async def continue_execution(
        session_id: str,
        thread_id: int,
    ) -> dict[str, Any]:
        """Continue execution of a paused program.

        Use the thread_id from a `"stopped"` result of `get_status` or
        `wait_for_stopped`. After a wait times out, check `get_status`.
        You can continue a stop that another client already collected.
        This call fails while the program is running or after it ends.

        Call `wait_for_stopped` afterwards for the next stop or the end of
        the program.
        """
        return await service.continue_execution(
            manager=mgr,
            session_id=session_id,
            thread_id=thread_id,
        )

    @mcp.tool()
    async def step_over(
        session_id: str,
        thread_id: int,
    ) -> dict[str, Any]:
        """Step over the current line (execute without entering functions).

        The program has to be paused, as for `continue_execution`.  Call
        `wait_for_stopped` afterwards for the new position.
        """
        return await service.step_over(
            manager=mgr,
            session_id=session_id,
            thread_id=thread_id,
        )

    @mcp.tool()
    async def get_step_in_targets(session_id: str, frame_id: int) -> dict[str, Any]:
        """List calls for a paused frame. Use the stop's frame_id.

        data.body.targets contains id, label and any source ranges.
        The list can be empty or include later lines. Use the latest
        list for this thread at this stop. IDs can start at zero.
        """
        return await service.get_step_in_targets(mgr, session_id, frame_id)

    @mcp.tool()
    async def step_in(
        session_id: str,
        thread_id: int,
        target_id: StrictInt | None = None,
    ) -> dict[str, Any]:
        """Step into the next call, or pass an id from get_step_in_targets.

        Use the same stopped thread. A rejected target never falls back
        to an ordinary step. Call wait_for_stopped after a successful step.
        """
        return await service.step_in(mgr, session_id, thread_id, target_id)

    @mcp.tool()
    async def step_out(
        session_id: str,
        thread_id: int,
    ) -> dict[str, Any]:
        """Step out of the current function.

        The program has to be paused, as for `continue_execution`.  Call
        `wait_for_stopped` afterwards for the new position.
        """
        return await service.step_out(
            manager=mgr,
            session_id=session_id,
            thread_id=thread_id,
        )

    @mcp.tool()
    async def evaluate_expression(
        session_id: str,
        expression: str,
        frame_id: int,
    ) -> dict[str, Any]:
        """Evaluate a Python expression in the debug frame context.

        Runs code in the target. Read data.result for the display string
        or evaluation error. The debugger may also supply data.type and
        data.variables_reference. Pass a positive reference to get_variables
        at this stop to inspect children without repeating the expression.
        Zero means there are no children. References obtained only through
        evaluation are read-only.
        """
        return await service.evaluate(
            manager=mgr,
            session_id=session_id,
            expression=expression,
            frame_id=frame_id,
        )

    # -----------------------------------------------------------------
    # Breakpoint management
    # -----------------------------------------------------------------

    @mcp.tool()
    async def save_breakpoint_config(session_id: str, name: str) -> dict[str, Any]:
        """Save the current breakpoints under a new name and select it.

        Requires an explicit project cwd at launch and source files inside it.
        Saves requested lines, conditions, hit conditions, log messages, function names and
        exception filters or built-in type selections. Further breakpoint edits
        update this name. An existing name is never overwritten.
        To restore on a new run, use
        create_session with the same cwd, breakpoint_config=name and
        breakpoint_lines=[].
        """
        return await service.save_breakpoint_config(mgr, session_id, name)

    @mcp.tool()
    async def deselect_breakpoint_config(session_id: str) -> dict[str, Any]:
        """Return to session-only edits. Keep live breakpoints, filters and any saved copy.

        Use this before setting breakpoints outside the project or after
        a saved name was deleted. Safe to call with no selection.
        """
        return await service.deselect_breakpoint_config(mgr, session_id)

    @mcp.tool()
    async def list_breakpoint_configs(cwd: str) -> dict[str, Any]:
        """List saved breakpoint configuration names for this project cwd in data.names."""
        return await service.list_breakpoint_configs(cwd)

    @mcp.tool()
    async def get_breakpoint_config(cwd: str, name: str) -> dict[str, Any]:
        """Inspect saved requests without running the program.

        data.files maps relative paths to requested lines and options.
        data.function_names lists saved function breakpoints.
        data.exception_filters and data.exception_types show the exception selection.
        If confirmation_required is true, review the project and saved requests
        with the user before passing data.confirmation as breakpoint_confirmation
        to create_session.
        A changed save or directory can invalidate the confirmation.
        """
        return await service.get_breakpoint_config(cwd, name)

    @mcp.tool()
    async def delete_breakpoint_config(cwd: str, name: str) -> dict[str, Any]:
        """Delete a saved name for this project cwd. Live breakpoints stay in place.

        Sessions still using that name cannot save further edits to it.
        Use deselect_breakpoint_config for session-only edits or
        save_breakpoint_config to select a new name.
        """
        return await service.delete_breakpoint_config(cwd, name)

    @mcp.tool()
    async def add_breakpoints(
        session_id: str,
        lines: list[int],
        conditions: dict[str, str] | None = None,
        hit_conditions: dict[str, str] | None = None,
        log_messages: dict[str, str] | None = None,
        file: str | None = None,
    ) -> dict[str, Any]:
        """Add breakpoints at the specified line numbers in an active session.

        Merges the new lines with existing breakpoints and updates debugpy.
        Returns:
        - breakpoints: the requested lines of every file, keyed by absolute
          file path.
        - results: debugpy's answer for each line of the file that was
          changed: `file`, `line` (as requested), `verified`, `bound_line`
          (where debugpy placed the breakpoint) and optional `message`
          and `breakpoint_id`. ID 0 is valid. Refresh IDs for the whole
          file after each edit, even for lines that stayed in place.
          debugpy moves a breakpoint on a blank or comment line to code
          nearby, so check `bound_line`.  `verified: false` means the
          breakpoint will not stop anything, for example because the file
          does not exist.

        Optional per-line parameters (keyed by line number as string):
        - conditions: Only stop when expression evaluates to true.
          Example: {"15": "x > 100"}
        - hit_conditions: Stop by hit count.  `"3"` stops on the third
          hit only, `">= 3"` on the third hit and on every later one,
          `"% 3"` on every third hit.  The count starts again whenever
          breakpoints of the same file are added or removed.
          Example: {"15": "3"}
        - log_messages: Log a message instead of stopping (logpoint).
          Use {expr} for interpolation. Example: {"15": "x = {x}"}
          Read the messages with `get_status` (`debugger_output`); they
          are not written to the program's stdout.

        Optional file parameter:
        - file: Path to the source file containing the breakpoints.
          Defaults to the session's primary file when omitted.  A relative
          path is taken from the session's `cwd`.
          Use this to set breakpoints in helper modules or other source files.
        """
        options: dict[int, dict[str, str]] = {}
        if conditions:
            for line_str, expr in conditions.items():
                options.setdefault(int(line_str), {})["condition"] = expr
        if hit_conditions:
            for line_str, expr in hit_conditions.items():
                options.setdefault(int(line_str), {})["hitCondition"] = expr
        if log_messages:
            for line_str, msg in log_messages.items():
                options.setdefault(int(line_str), {})["logMessage"] = msg

        return await service.add_breakpoints(
            manager=mgr,
            session_id=session_id,
            lines=lines,
            options=options or None,
            file=file,
        )

    @mcp.tool()
    async def remove_breakpoints(
        session_id: str,
        lines: list[int],
        file: str | None = None,
    ) -> dict[str, Any]:
        """Remove breakpoints at the specified line numbers from an active session.

        Removes the given lines from existing breakpoints and updates debugpy.
        Returns `breakpoints` and `results` as `add_breakpoints` does;
        `results` covers the lines that remain in the changed file.
        Use their new `breakpoint_id` values for subsequent stops.

        Optional file parameter:
        - file: Path to the source file. Defaults to the session's primary
          file when omitted.  A relative path is taken from the session's
          `cwd`.
        """
        return await service.remove_breakpoints(
            manager=mgr,
            session_id=session_id,
            lines=lines,
            file=file,
        )

    @mcp.tool()
    async def list_breakpoints(session_id: str, include_results: bool = False) -> dict[str, Any]:
        """List current source breakpoints for an active debug session.

        `data.breakpoints` lists requested lines by absolute file path.
        Pass `include_results=True` after reconnecting to recover the
        latest `data.results` for all files, including `breakpoint_id`
        when available. This leaves hit counts unchanged. Edits made
        during a pause can replace the IDs that triggered that stop.
        """
        return await service.list_breakpoints(
            manager=mgr,
            session_id=session_id,
            include_results=include_results,
        )

    @mcp.tool()
    async def set_function_breakpoints(session_id: str, names: list[str]) -> dict[str, Any]:
        """Replace all function breakpoints. Pass [] to clear only these breakpoints.

        Give distinct bare names such as ["parse", "save"]. debugpy matches
        Python calls by exact name across all modules and classes. Set them
        while paused before the calls, or restore a saved configuration.
        Each data.results entry has name, verified and optional breakpoint_id
        and message. Verification does not guarantee a matching call exists.
        """
        return await service.set_function_breakpoints(mgr, session_id, names)

    @mcp.tool()
    async def list_function_breakpoints(session_id: str) -> dict[str, Any]:
        """Read current function names and debugger answers in data.results without resetting them."""
        return await service.list_function_breakpoints(mgr, session_id)

    # -----------------------------------------------------------------
    # Exception breakpoints
    # -----------------------------------------------------------------

    @mcp.tool()
    async def get_exception_info(session_id: str, thread_id: int) -> dict[str, Any]:
        """Get the exception and traceback for a thread paused on an exception.

        Use the thread_id from wait_for_stopped or get_status when reason
        is "exception". Read data.body.exceptionId and data.body.breakMode.
        The adapter may also return description, details.stackTrace and
        details.innerException. Each text field is limited to 32,000
        characters. Long tracebacks keep both ends. The pause and any
        pending stop stay intact.

        The server sends no evaluate request, but debugpy can call the
        exception's __str__ again while formatting details. This can
        change program state. Use the stop's exception_description if
        you only need the message as first reported. Use get_stack_trace
        if formatting leaves the traceback empty or a very large message
        makes the lookup unsafe for debugpy.
        """
        return await service.get_exception_info(manager=mgr, session_id=session_id, thread_id=thread_id)

    @mcp.tool()
    async def set_exception_breakpoints(
        session_id: str,
        filters: list[str],
        exception_types: ExceptionTypes | None = None,
    ) -> dict[str, Any]:
        """Set exception breakpoint filters for an active debug session.

        Controls when the debugger breaks on exceptions. Common filters:
        - "raised": Break on ALL raised exceptions (including caught ones).
          The program stops where the exception is raised, and again in
          each calling function that the exception reaches, at the line
          of the call.
        - "uncaught": Break only on uncaught exceptions
        - "userUnhandled": Break on exceptions unhandled in user code

        Alternatively, pass filters=[] and exception_types={"KeyError": "always"}.
        Use built-ins or module-level names (module.Class). A nested class
        requires a module-level alias.
        The server checks all classes in the target with DAP evaluate before
        replacing the selection. Only built-in exceptions can be saved.
        Deselect a saved config before setting application exceptions,
        and wait for the module and its parent packages to finish importing.
        Modes are always (even if caught), unhandled (uncaught) and
        userUnhandled (unhandled by user code).
        For live edits, wait for a program breakpoint before enabling
        raised or always to avoid stops in debugger startup code.
        Each call replaces the whole selection. Pass filters=[] alone to clear it.
        """
        return await service.set_exception_breakpoints(
            manager=mgr,
            session_id=session_id,
            filters=filters,
            exception_types=exception_types,
        )

    # -----------------------------------------------------------------
    # Variable inspection
    # -----------------------------------------------------------------

    @mcp.tool()
    async def get_scopes(
        session_id: str,
        frame_id: int,
    ) -> dict[str, Any]:
        """Get the variable scopes for a stack frame.

        Use a frame_id from the current stop or get_stack_trace. Each
        scope includes a variablesReference ID that can be passed to
        get_variables to retrieve the variable names and values.
        """
        return await service.get_scopes(
            manager=mgr,
            session_id=session_id,
            frame_id=frame_id,
        )

    @mcp.tool()
    async def get_variables(
        session_id: str,
        variables_reference: int,
    ) -> dict[str, Any]:
        """Get variables within a scope or compound variable.

        Pass a positive data.variables_reference from evaluate_expression
        or a variablesReference from get_scopes or a previous get_variables
        call. Use references from the current pause only.
        """
        return await service.get_variables(
            manager=mgr,
            session_id=session_id,
            variables_reference=variables_reference,
        )

    @mcp.tool()
    async def set_variable(
        session_id: str,
        variables_reference: int,
        name: str,
        value: str,
    ) -> dict[str, Any]:
        """Set a variable's value at runtime in the debuggee.

        Modifies the value of a variable within the scope or container
        identified by variables_reference. The value is a string that
        will be parsed by the debugger (e.g., "42", "'hello'", "True").

        Evaluation-only references and their children are read-only.
        Use get_scopes and get_variables at this stop. Pass the exact
        name of an existing variable and its scope or container reference.
        An invalid value expression fails the call. On success, check
        data.body.value for the value the debugger reports after assignment.
        Get fresh references after resuming, stepping or jumping.
        """
        return await service.set_variable(
            manager=mgr,
            session_id=session_id,
            variables_reference=variables_reference,
            name=name,
            value=value,
        )

    # -----------------------------------------------------------------
    # Watch expressions
    # -----------------------------------------------------------------

    @mcp.tool()
    async def add_watch(
        session_id: str,
        expression: str,
    ) -> dict[str, Any]:
        """Add a watch expression to the debug session.

        Watch expressions are automatically evaluated each time execution
        stops (included in wait_for_stopped results). They persist across
        breakpoint hits until explicitly removed.
        """
        return await service.add_watch(
            manager=mgr,
            session_id=session_id,
            expression=expression,
        )

    @mcp.tool()
    async def remove_watch(
        session_id: str,
        expression: str,
    ) -> dict[str, Any]:
        """Remove a watch expression from the debug session."""
        return await service.remove_watch(
            manager=mgr,
            session_id=session_id,
            expression=expression,
        )

    @mcp.tool()
    async def list_watches(session_id: str) -> dict[str, Any]:
        """List all current watch expressions for a debug session."""
        return await service.list_watches(
            manager=mgr,
            session_id=session_id,
        )

    @mcp.tool()
    async def evaluate_watches(
        session_id: str,
        frame_id: int,
    ) -> dict[str, Any]:
        """Evaluate all watch expressions in the given frame.

        Returns each expression with its current value. Errors in individual
        expressions are captured as error strings, not propagated.

        This is also called automatically as part of wait_for_stopped when
        watch expressions are configured.
        """
        return await service.evaluate_watches(
            manager=mgr,
            session_id=session_id,
            frame_id=frame_id,
        )

    # -----------------------------------------------------------------
    # Execution control (pause / goto)
    # -----------------------------------------------------------------

    @mcp.tool()
    async def pause(
        session_id: str,
        thread_id: int,
    ) -> dict[str, Any]:
        """Pause a running thread (break into executing code).

        Use this when the debuggee is running (not stopped at a breakpoint)
        to interrupt execution and inspect the current state. After pausing,
        use wait_for_stopped to get the thread_id and frame_id.
        """
        return await service.pause(
            manager=mgr,
            session_id=session_id,
            thread_id=thread_id,
        )

    @mcp.tool()
    async def goto_targets(
        session_id: str,
        line: int,
        file: str | None = None,
    ) -> dict[str, Any]:
        """Get available goto targets for a line in a source file.

        Returns a list of targets that execution can jump to. Each target
        has an id that can be passed to the goto tool. Not all lines are
        valid goto targets — the debugger determines which are reachable.

        Optional file parameter:
        - file: Path to the source file. Defaults to the session's primary
          file when omitted.  A relative path is taken from the session's
          `cwd`.
        """
        return await service.goto_targets(
            manager=mgr,
            session_id=session_id,
            line=line,
            file=file,
        )

    @mcp.tool()
    async def goto(
        session_id: str,
        thread_id: int,
        target_id: int,
    ) -> dict[str, Any]:
        """Jump execution to a specific goto target.

        Use goto_targets first to get valid target IDs for a line.
        This allows skipping or re-executing code by moving the
        instruction pointer. Use with caution — it can cause unexpected
        behavior if the program state doesn't match the target location.

        Python can set unassigned locals to None during a jump. If the
        program treats that RuntimeWarning as an error, the tool refuses
        the jump and keeps the thread paused. Use get_status to inspect
        the pause and step through the code instead.

        The program has to be paused, as for `continue_execution`.  The
        thread stays paused at the target.  `wait_for_stopped` then
        reports the new position, with `reason` `goto`.
        """
        return await service.goto(
            manager=mgr,
            session_id=session_id,
            thread_id=thread_id,
            target_id=target_id,
        )

    return mcp


def resolve_port(port: int | None) -> int:
    """Return the port to listen on.

    An explicit *port* wins, including 0, which asks the operating system
    for a free port.  Otherwise the ``PY_DEBUG_MCP_PORT`` environment
    variable is used, and the default port when that is not set.
    """
    if port is not None:
        return port
    return int(os.environ.get("PY_DEBUG_MCP_PORT", str(DEFAULT_PORT)))


_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)
if sys.platform == "win32":
    _STOP_SIGNALS += (signal.SIGBREAK,)


def terminate_sessions_undisturbed(manager: SessionManager) -> None:
    """Terminate all sessions without interruption by a second stop signal.

    Terminating a session can take seconds.  A signal in that time would
    otherwise end the process, or raise `KeyboardInterrupt`, before the
    remaining sessions are done.  Stop signals are therefore ignored from
    here on; the caller is about to end the process anyway.
    """
    if threading.current_thread() is threading.main_thread():
        # A worker may still be spawning a runner. exec resets a caught
        # signal, but an inherited SIG_IGN can disable the runner's traps.
        for signum in _STOP_SIGNALS:
            signal.signal(signum, lambda _signum, _frame: None)
    manager.terminate_all()


def terminate_sessions_on_signal(manager: SessionManager) -> None:
    """Cancel pending launches before the event loop joins its workers.

    Uvicorn restores these handlers and replays the signal after closing
    the transport. Waiting for atexit on Ctrl+C would let a slow launch
    finish first. The default SIGTERM and Ctrl+Break handlers skip atexit.

    Signal handlers can only be set from the main thread.  From any other
    thread this function does nothing, as the web server does with its
    own handlers, so that `run_server` still works there.
    """
    if threading.current_thread() is not threading.main_thread():
        return

    def handle(signum: int, _frame: FrameType | None) -> None:
        if sys.platform == "win32":
            # A console event can arrive before Uvicorn takes over. Don't
            # continue startup with a manager that has stopped accepting work.
            terminate_sessions_undisturbed(manager)
            raise SystemExit(0)
        try:
            terminate_sessions_undisturbed(manager)
        finally:
            # Preserve the exit status expected by POSIX service managers.
            signal.signal(signum, signal.SIG_DFL)
            signal.raise_signal(signum)

    for signum in _STOP_SIGNALS:
        signal.signal(signum, handle)


def run_server(
    port: int | None = None,
    host: str = "127.0.0.1",
) -> None:
    """Start the py-debug-mcp server over SSE transport."""
    port = resolve_port(port)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [py-debug-mcp] %(message)s",
    )

    manager = SessionManager()
    atexit.register(terminate_sessions_undisturbed, manager)
    terminate_sessions_on_signal(manager)
    server = create_mcp_server(host=host, port=port, manager=manager)

    logger.info(
        "py-debug-mcp server starting on http://%s:%s (SSE transport)",
        host,
        port,
    )
    server.run(transport="sse")
