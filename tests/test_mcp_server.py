"""Unit tests for the py-debug-mcp server tools.

Tests the MCP tool handlers using the SDK's in-memory transport
(``create_connected_server_and_client_session``).  The service layer
is mocked so no real debugpy or DAP connection is needed.

This validates that:
- Tool schemas are correctly defined
- Input validation works
- Tool handlers correctly translate between MCP and the service layer
- Structured results are returned properly
"""

import json
from unittest.mock import ANY, MagicMock

import httpx
import pytest

from mcp.shared.memory import create_connected_server_and_client_session
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Mount

from py_debug_mcp.server.mcp_app import _SingleSseResponse, create_mcp_server, resolve_port


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [True, False])
async def test_mounted_sse_stream_sends_only_one_response(finished: bool) -> None:
    async def stream_then_return(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        await send({"type": "http.response.body", "body": b"event: close\n\n", "more_body": not finished})
        await Response()(scope, receive, send)

    app = Starlette(routes=[Mount("/debug", app=_SingleSseResponse(stream_then_return, "/sse"))])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/debug/sse")).text == "event: close\n\n"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_manager() -> MagicMock:
    """Return a mock SessionManager for dependency injection."""
    return MagicMock()


@pytest.fixture
def mock_session() -> MagicMock:
    """Return a mock DebugSession with sensible defaults."""
    session = MagicMock()
    session.session_id = "abc123"
    session.get_status.return_value = {"alive": True, "session_id": "abc123"}
    session.wait_for_stopped.return_value = {
        "status": "stopped",
        "reason": "breakpoint",
        "thread_id": 1,
        "frame_id": 42,
        "primary_frame_id": 40,
        "file": "/path/to/helpers.py",
        "line": 7,
        "function": "helper",
    }
    session.startup_breakpoints.return_value = {
        "breakpoints": {"/path/to/test.py": [10, 20]},
        "results": [
            {"file": "/path/to/test.py", "line": 10, "verified": True, "bound_line": 10},
            {"file": "/path/to/test.py", "line": 20, "verified": True, "bound_line": 21},
        ],
    }
    session.get_page_state.return_value = {
        "url": "https://example.com",
        "title": "Example",
        "body_text": "Hello",
    }
    session.get_threads.return_value = {
        "body": {"threads": [{"id": 1, "name": "MainThread"}]},
    }
    session.get_stack_trace.return_value = {"body": {"stackFrames": []}}
    session.evaluate_expression.return_value = {"result": "'result_value'"}
    return session


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def _parse_tool_result(result: object) -> dict:
    """Extract the JSON content from an MCP CallToolResult."""
    assert not result.isError, f"Tool returned error: {result.content}"  # type: ignore[union-attr]
    text = result.content[0].text  # type: ignore[union-attr]
    return json.loads(text)


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


class TestHealthCheckTool:
    @pytest.mark.asyncio
    async def test_health_returns_ok(self, mock_manager: MagicMock) -> None:
        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool("health_check")
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["status"] == "running"


# ---------------------------------------------------------------------------
# Session creation
# ---------------------------------------------------------------------------


class TestCreateSessionTool:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["null", "[]", "{}"])
    async def test_breakpoint_config_is_a_literal_string(self, mock_manager, mock_session, name) -> None:
        mock_manager.create_session.return_value = mock_session
        async with create_connected_server_and_client_session(create_mcp_server(manager=mock_manager)) as client:
            result = await client.call_tool("create_session", {"cwd": "/project", "script": "app.py", "breakpoint_lines": [], "breakpoint_config": name})
            assert not result.isError
            assert mock_manager.create_session.call_args.kwargs["breakpoint_config"] == name

    @pytest.mark.asyncio
    async def test_null_config_arguments_are_omitted(self, mock_manager, mock_session) -> None:
        mock_manager.create_session.return_value = mock_session
        async with create_connected_server_and_client_session(create_mcp_server(manager=mock_manager)) as client:
            result = await client.call_tool(
                "create_session",
                {"script": "app.py", "breakpoint_lines": [1], "breakpoint_config": None, "breakpoint_confirmation": None},
            )
            assert not result.isError
            assert mock_manager.create_session.call_args.kwargs["breakpoint_config"] is None
            assert mock_manager.create_session.call_args.kwargs["breakpoint_confirmation"] is None

    @pytest.mark.asyncio
    async def test_empty_config_is_not_omission(self, mock_manager) -> None:
        async with create_connected_server_and_client_session(create_mcp_server(manager=mock_manager)) as client:
            result = await client.call_tool("create_session", {"cwd": "/project", "script": "app.py", "breakpoint_lines": [1], "breakpoint_config": ""})
            assert result.isError
            mock_manager.create_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_session_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.create_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "create_session",
                {
                    "test_file": "/tmp/test.py",
                    "breakpoint_lines": [10, 20],
                    "pytest_args": ["-s", "--headed"],
                },
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["session_id"] == "abc123"
            mock_manager.create_session.assert_called_once_with(
                test_file="/tmp/test.py",
                breakpoint_lines=[10, 20],
                pytest_args=["-s", "--headed"],
                primary_file=None,
                module=None,
                script=None,
                args=None,
                cwd=None,
                runner=None,
                env=None,
                env_file=None,
                python_executable=None,
                connect_timeout=None,
                breakpoint_config=None,
                breakpoint_confirmation=None,
            )

    @pytest.mark.asyncio
    async def test_create_session_no_args(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_session = MagicMock()
        mock_session.session_id = "abc123"
        mock_manager.create_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "create_session",
                {
                    "test_file": "/tmp/test.py",
                    "breakpoint_lines": [10, 20],
                },
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["session_id"] == "abc123"
            mock_manager.create_session.assert_called_once_with(
                test_file="/tmp/test.py",
                breakpoint_lines=[10, 20],
                pytest_args=None,
                primary_file=None,
                module=None,
                script=None,
                args=None,
                cwd=None,
                runner=None,
                env=None,
                env_file=None,
                python_executable=None,
                connect_timeout=None,
                breakpoint_config=None,
                breakpoint_confirmation=None,
            )

    @pytest.mark.asyncio
    async def test_create_session_requires_breakpoint_lines(
        self,
        mock_manager: MagicMock,
    ) -> None:
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "create_session",
                {
                    "test_file": "/tmp/test.py",
                },
            )

            assert result.isError
            mock_manager.create_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_session_with_script(
        self,
        mock_manager: MagicMock,
    ) -> None:
        """General-purpose script mode (non-pytest, non-Playwright)."""
        mock_session = MagicMock()
        mock_session.session_id = "scriptid"
        mock_manager.create_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "create_session",
                {
                    "script": "/tmp/myscript.py",
                    "breakpoint_lines": [5],
                    "args": ["--flag"],
                    "cwd": "/tmp",
                },
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["session_id"] == "scriptid"
            mock_manager.create_session.assert_called_once_with(
                test_file=None,
                breakpoint_lines=[5],
                pytest_args=None,
                primary_file=None,
                module=None,
                script="/tmp/myscript.py",
                args=["--flag"],
                cwd="/tmp",
                runner=None,
                env=None,
                env_file=None,
                python_executable=None,
                connect_timeout=None,
                breakpoint_config=None,
                breakpoint_confirmation=None,
            )

    @pytest.mark.asyncio
    async def test_create_session_with_module(
        self,
        mock_manager: MagicMock,
    ) -> None:
        """General-purpose module mode."""
        mock_session = MagicMock()
        mock_session.session_id = "modid"
        mock_manager.create_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "create_session",
                {
                    "module": "myapp",
                    "primary_file": "/tmp/myapp/handler.py",
                    "breakpoint_lines": [42],
                    "env": {"DEBUG": "1"},
                },
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["session_id"] == "modid"
            mock_manager.create_session.assert_called_once_with(
                test_file=None,
                breakpoint_lines=[42],
                pytest_args=None,
                primary_file="/tmp/myapp/handler.py",
                module="myapp",
                script=None,
                args=None,
                cwd=None,
                runner=None,
                env={"DEBUG": "1"},
                env_file=None,
                python_executable=None,
                connect_timeout=None,
                breakpoint_config=None,
                breakpoint_confirmation=None,
            )

    @pytest.mark.asyncio
    async def test_create_session_server_error(
        self,
        mock_manager: MagicMock,
    ) -> None:
        mock_manager.create_session.side_effect = RuntimeError("debugpy failed")
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "create_session",
                {
                    "test_file": "/tmp/test.py",
                    "breakpoint_lines": [10],
                },
            )
            assert result.isError


# ---------------------------------------------------------------------------
# Session termination
# ---------------------------------------------------------------------------


class TestTerminateSessionTool:
    @pytest.mark.asyncio
    async def test_terminate_session(self, mock_manager: MagicMock) -> None:
        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "terminate_session",
                {"session_id": "abc123"},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            mock_manager.terminate_session.assert_called_once_with("abc123")


# ---------------------------------------------------------------------------
# Session status
# ---------------------------------------------------------------------------


class TestGetStatusTool:
    @pytest.mark.asyncio
    async def test_status_found(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "get_status",
                {"session_id": "abc123"},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["alive"] is True

    @pytest.mark.asyncio
    async def test_status_not_found(self, mock_manager: MagicMock) -> None:
        mock_manager.get_session.return_value = None
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "get_status",
                {"session_id": "nonexistent"},
            )
            assert result.isError


# ---------------------------------------------------------------------------
# Wait for stopped
# ---------------------------------------------------------------------------


class TestWaitForStoppedTool:
    @pytest.mark.asyncio
    async def test_wait_stopped_returns_breakpoint(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "wait_for_stopped",
                {"session_id": "abc123", "timeout": 5.0},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["status"] == "stopped"
            assert data["data"]["thread_id"] == 1
            assert data["data"]["frame_id"] == 42
            assert data["data"]["primary_frame_id"] == 40

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", [{"status": "timeout"}, {"status": "exited", "return_code": 0}])
    async def test_wait_stopped_passes_timeout_and_exit_through(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
        outcome: dict[str, object],
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.wait_for_stopped.return_value = dict(outcome)
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "wait_for_stopped",
                {"session_id": "abc123", "timeout": 5.0},
            )
            assert _parse_tool_result(result) == {"ok": True, "data": outcome}

    @pytest.mark.asyncio
    async def test_wait_stopped_default_timeout(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "wait_for_stopped",
                {"session_id": "abc123"},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            mock_session.wait_for_stopped.assert_called_once_with(timeout=60.0, cancel=ANY)


# ---------------------------------------------------------------------------
# Page state
# ---------------------------------------------------------------------------


class TestGetPageStateTool:
    @pytest.mark.asyncio
    async def test_page_state_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "get_page_state",
                {"session_id": "abc123", "frame_id": 42},
            )
            data = _parse_tool_result(result)
            assert data["data"]["url"] == "https://example.com"
            assert data["data"]["title"] == "Example"


# ---------------------------------------------------------------------------
# Continue / Step operations
# ---------------------------------------------------------------------------


class TestContinueExecutionTool:
    @pytest.mark.asyncio
    async def test_continue_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "continue_execution",
                {"session_id": "abc123", "thread_id": 1},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            mock_session.continue_execution.assert_called_once_with(1)


class TestStepOverTool:
    @pytest.mark.asyncio
    async def test_step_over_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "step_over",
                {"session_id": "abc123", "thread_id": 1},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            mock_session.step_over.assert_called_once_with(1)


class TestStepInTool:
    @pytest.mark.asyncio
    async def test_step_in_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "step_in",
                {"session_id": "abc123", "thread_id": 1},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            mock_session.step_in.assert_called_once_with(1, None)


class TestStepOutTool:
    @pytest.mark.asyncio
    async def test_step_out_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "step_out",
                {"session_id": "abc123", "thread_id": 1},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            mock_session.step_out.assert_called_once_with(1)


# ---------------------------------------------------------------------------
# Evaluate expression
# ---------------------------------------------------------------------------


class TestEvaluateExpressionTool:
    @pytest.mark.asyncio
    async def test_evaluate_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        server = create_mcp_server(manager=mock_manager)

        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "evaluate_expression",
                {
                    "session_id": "abc123",
                    "expression": "page.url",
                    "frame_id": 42,
                },
            )
            data = _parse_tool_result(result)
            assert data["data"] == {"result": "'result_value'"}
            mock_session.evaluate_expression.assert_called_once_with("page.url", 42)


# ---------------------------------------------------------------------------
# Tool listing
# ---------------------------------------------------------------------------


class TestToolListing:
    @pytest.mark.asyncio
    async def test_all_tools_registered(self, mock_manager: MagicMock) -> None:
        """Verify all expected tools are registered on the MCP server."""
        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            tools_result = await client.list_tools()
            tool_names = {t.name for t in tools_result.tools}

            expected_tools = {
                "health_check",
                "check_environment",
                "create_session",
                "terminate_session",
                "list_sessions",
                "get_status",
                "wait_for_stopped",
                "get_page_state",
                "get_threads",
                "get_stack_trace",
                "continue_execution",
                "step_over",
                "get_step_in_targets",
                "step_in",
                "step_out",
                "evaluate_expression",
                "add_breakpoints",
                "remove_breakpoints",
                "list_breakpoints",
                "set_function_breakpoints",
                "list_function_breakpoints",
                "save_breakpoint_config",
                "deselect_breakpoint_config",
                "list_breakpoint_configs",
                "get_breakpoint_config",
                "delete_breakpoint_config",
                "set_exception_breakpoints",
                "get_exception_info",
                "get_scopes",
                "get_variables",
                "set_variable",
                "add_watch",
                "remove_watch",
                "list_watches",
                "evaluate_watches",
                "pause",
                "goto_targets",
                "goto",
            }

            assert expected_tools == tool_names, f"Missing tools: {expected_tools - tool_names}, Extra tools: {tool_names - expected_tools}"

    @pytest.mark.asyncio
    async def test_all_tools_have_descriptions(
        self,
        mock_manager: MagicMock,
    ) -> None:
        """Verify all tools have non-empty descriptions for the LLM."""
        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            tools_result = await client.list_tools()
            for tool in tools_result.tools:
                assert tool.description, f"Tool {tool.name!r} has no description"


# ---------------------------------------------------------------------------
# Breakpoint management
# ---------------------------------------------------------------------------


class TestAddBreakpointsTool:
    @pytest.mark.asyncio
    async def test_add_breakpoints_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.add_breakpoints.return_value = {"breakpoints": {"/path/to/test.py": [5, 10, 15]}, "results": []}

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "add_breakpoints",
                {"session_id": "abc123", "lines": [15]},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["breakpoints"] == {"/path/to/test.py": [5, 10, 15]}


class TestRemoveBreakpointsTool:
    @pytest.mark.asyncio
    async def test_remove_breakpoints_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.remove_breakpoints.return_value = {"breakpoints": {"/path/to/test.py": [5, 15]}, "results": []}

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "remove_breakpoints",
                {"session_id": "abc123", "lines": [10]},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["breakpoints"] == {"/path/to/test.py": [5, 15]}


class TestListBreakpointsTool:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("options", [{}, {"include_results": True}], ids=["default", "with-results"])
    async def test_list_breakpoints_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
        options: dict[str, bool],
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        snapshot: dict[str, object] = {"breakpoints": {"/path/to/test.py": [5]}}
        if options.get("include_results"):
            snapshot["results"] = [{"file": "/path/to/test.py", "line": 5, "verified": True, "bound_line": 5, "breakpoint_id": 0}]
        mock_session.breakpoint_snapshot.return_value = snapshot

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool("list_breakpoints", {"session_id": "abc123", **options})
            data = _parse_tool_result(result)
            mock_session.breakpoint_snapshot.assert_called_once_with(include_results=options.get("include_results", False))
            assert data == {"ok": True, "data": snapshot}


# ---------------------------------------------------------------------------
# Variable inspection
# ---------------------------------------------------------------------------


class TestGetScopesTool:
    @pytest.mark.asyncio
    async def test_get_scopes_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.get_scopes.return_value = {
            "body": {
                "scopes": [
                    {"name": "Locals", "variablesReference": 100, "expensive": False},
                    {"name": "Globals", "variablesReference": 200, "expensive": True},
                ],
            },
        }

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "get_scopes",
                {"session_id": "abc123", "frame_id": 42},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            scopes = data["data"]["body"]["scopes"]
            assert len(scopes) == 2
            assert scopes[0]["name"] == "Locals"
            assert scopes[0]["variablesReference"] == 100


class TestGetVariablesTool:
    @pytest.mark.asyncio
    async def test_get_variables_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.get_variables.return_value = {
            "body": {
                "variables": [
                    {"name": "page", "value": "<Page>", "type": "Page", "variablesReference": 301},
                    {"name": "x", "value": "42", "type": "int", "variablesReference": 0},
                ],
            },
        }

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "get_variables",
                {"session_id": "abc123", "variables_reference": 100},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            variables = data["data"]["body"]["variables"]
            assert len(variables) == 2
            assert variables[1]["name"] == "x"
            assert variables[1]["value"] == "42"


# ---------------------------------------------------------------------------
# Conditional breakpoints (add_breakpoints with options)
# ---------------------------------------------------------------------------


class TestAddBreakpointsWithConditionsTool:
    @pytest.mark.asyncio
    async def test_add_with_conditions(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.add_breakpoints.return_value = {"breakpoints": {"/path/to/test.py": [10, 15]}, "results": []}

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "add_breakpoints",
                {
                    "session_id": "abc123",
                    "lines": [15],
                    "conditions": {"15": "x > 100"},
                },
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["breakpoints"] == {"/path/to/test.py": [10, 15]}

    @pytest.mark.asyncio
    async def test_add_with_log_message(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.add_breakpoints.return_value = {"breakpoints": {"/path/to/test.py": [10]}, "results": []}

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "add_breakpoints",
                {
                    "session_id": "abc123",
                    "lines": [10],
                    "log_messages": {"10": "x = {x}"},
                },
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True


# ---------------------------------------------------------------------------
# Exception breakpoints
# ---------------------------------------------------------------------------


class TestGetExceptionInfoTool:
    @pytest.mark.asyncio
    async def test_details_and_adapter_error(self, mock_manager: MagicMock, mock_session: MagicMock) -> None:
        mock_manager.get_session.return_value = mock_session
        details = {"stackTrace": "in fail", "innerException": [{"typeName": "KeyError"}]}
        response = {"body": {"exceptionId": "ValueError", "breakMode": "always", "details": details}}
        mock_session.get_exception_info.side_effect = [response, RuntimeError("Thread 5 is not paused on an exception")]
        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            args = {"session_id": "abc123", "thread_id": 5}
            result = await client.call_tool("get_exception_info", args)
            assert _parse_tool_result(result) == {"ok": True, "data": response}
            mock_session.get_exception_info.assert_called_once_with(5)
            failed = await client.call_tool("get_exception_info", args)
            assert failed.isError
            assert "Thread 5 is not paused" in str(failed.content)


class TestSetExceptionBreakpointsTool:
    @pytest.mark.asyncio
    async def test_set_exception_breakpoints_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.set_exception_breakpoints.return_value = {
            "body": {"breakpoints": []},
        }

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "set_exception_breakpoints",
                {"session_id": "abc123", "filters": ["raised", "uncaught"]},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True


# ---------------------------------------------------------------------------
# Set variable
# ---------------------------------------------------------------------------


class TestSetVariableTool:
    @pytest.mark.asyncio
    async def test_set_variable_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.set_variable.return_value = {
            "body": {"value": "99", "type": "int"},
        }

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "set_variable",
                {
                    "session_id": "abc123",
                    "variables_reference": 100,
                    "name": "x",
                    "value": "99",
                },
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["body"]["value"] == "99"


# ---------------------------------------------------------------------------
# Watch expressions
# ---------------------------------------------------------------------------


class TestAddWatchTool:
    @pytest.mark.asyncio
    async def test_add_watch_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.add_watch.return_value = ["x", "page.url"]

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "add_watch",
                {"session_id": "abc123", "expression": "page.url"},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["watches"] == ["x", "page.url"]


class TestRemoveWatchTool:
    @pytest.mark.asyncio
    async def test_remove_watch_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.remove_watch.return_value = ["x"]

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "remove_watch",
                {"session_id": "abc123", "expression": "page.url"},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["watches"] == ["x"]


class TestListWatchesTool:
    @pytest.mark.asyncio
    async def test_list_watches_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.list_watches.return_value = ["x", "y"]

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "list_watches",
                {"session_id": "abc123"},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["watches"] == ["x", "y"]


class TestEvaluateWatchesTool:
    @pytest.mark.asyncio
    async def test_evaluate_watches_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.evaluate_watches.return_value = [
            {"expression": "x", "result": "42"},
        ]

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "evaluate_watches",
                {"session_id": "abc123", "frame_id": 42},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert len(data["data"]["results"]) == 1
            assert data["data"]["results"][0]["expression"] == "x"


class TestWaitForStoppedWithWatchesTool:
    @pytest.mark.asyncio
    async def test_wait_stopped_includes_watches(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.wait_for_stopped.return_value = {
            "status": "stopped",
            "thread_id": 1,
            "frame_id": 42,
        }
        mock_session.list_watches.return_value = ["x"]
        mock_session.evaluate_watches.return_value = [
            {"expression": "x", "result": "42"},
        ]

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "wait_for_stopped",
                {"session_id": "abc123"},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["thread_id"] == 1
            assert "watches" in data["data"]
            assert data["data"]["watches"][0]["expression"] == "x"

    @pytest.mark.asyncio
    async def test_wait_stopped_no_watches_configured(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.wait_for_stopped.return_value = {
            "status": "stopped",
            "thread_id": 1,
            "frame_id": 42,
        }
        mock_session.list_watches.return_value = []

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "wait_for_stopped",
                {"session_id": "abc123"},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert "watches" not in data["data"]


# ---------------------------------------------------------------------------
# Pause / Goto
# ---------------------------------------------------------------------------


class TestPauseTool:
    @pytest.mark.asyncio
    async def test_pause_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "pause",
                {"session_id": "abc123", "thread_id": 1},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            mock_session.pause.assert_called_once_with(1)


class TestGotoTargetsTool:
    @pytest.mark.asyncio
    async def test_goto_targets_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session
        mock_session.goto_targets.return_value = {
            "body": {"targets": [{"id": 1, "label": "line 15", "line": 15}]},
        }

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "goto_targets",
                {"session_id": "abc123", "line": 15},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            assert data["data"]["body"]["targets"][0]["line"] == 15


class TestGotoTool:
    @pytest.mark.asyncio
    async def test_goto_success(
        self,
        mock_manager: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        mock_manager.get_session.return_value = mock_session

        server = create_mcp_server(manager=mock_manager)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool(
                "goto",
                {"session_id": "abc123", "thread_id": 1, "target_id": 5},
            )
            data = _parse_tool_result(result)
            assert data["ok"] is True
            mock_session.goto.assert_called_once_with(1, 5)


class TestResolvePort:
    def test_explicit_port_wins_over_the_environment(self, monkeypatch) -> None:
        monkeypatch.setenv("PY_DEBUG_MCP_PORT", "7001")
        assert resolve_port(7002) == 7002

    def test_port_zero_is_honored(self, monkeypatch) -> None:
        """0 asks the operating system for a free port; it does not mean "not given"."""
        monkeypatch.setenv("PY_DEBUG_MCP_PORT", "7001")
        assert resolve_port(0) == 0

    def test_environment_is_used_when_no_port_is_given(self, monkeypatch) -> None:
        monkeypatch.setenv("PY_DEBUG_MCP_PORT", "7001")
        assert resolve_port(None) == 7001

    def test_default_port_when_nothing_is_set(self, monkeypatch) -> None:
        monkeypatch.delenv("PY_DEBUG_MCP_PORT", raising=False)
        assert resolve_port(None) == 9718


@pytest.mark.asyncio
async def test_function_breakpoint_tools(mock_manager, mock_session) -> None:
    mock_manager.get_session.return_value = mock_session
    data = {"results": [{"name": "second", "verified": True, "breakpoint_id": 0}]}
    mock_session.set_function_breakpoints.return_value = mock_session.list_function_breakpoints.return_value = data
    async with create_connected_server_and_client_session(create_mcp_server(manager=mock_manager)) as client:
        for tool, args in (("set_function_breakpoints", {"names": ["second"]}), ("list_function_breakpoints", {})):
            result = await client.call_tool(tool, {"session_id": "abc123", **args})
            assert _parse_tool_result(result) == {"ok": True, "data": data}
        mock_session.set_function_breakpoints.assert_called_once_with(["second"])
        mock_session.list_function_breakpoints.assert_called_once_with()


@pytest.mark.asyncio
async def test_targeted_step_tools(mock_manager, mock_session) -> None:
    mock_manager.get_session.return_value = mock_session
    data = {"body": {"targets": [{"id": 0, "label": "first(n)", "column": 5}]}}
    mock_session.get_step_in_targets.return_value = data
    async with create_connected_server_and_client_session(create_mcp_server(manager=mock_manager)) as client:
        result = await client.call_tool("get_step_in_targets", {"session_id": "abc123", "frame_id": 12})
        assert _parse_tool_result(result) == {"ok": True, "data": data}
        mock_session.get_step_in_targets.assert_called_once_with(12)
        args = {"session_id": "abc123", "thread_id": 1}
        assert (await client.call_tool("step_in", {**args, "target_id": False})).isError
        result = await client.call_tool("step_in", {**args, "target_id": 0})
        assert _parse_tool_result(result) == {"ok": True}
        mock_session.step_in.assert_called_once_with(1, 0)


@pytest.mark.asyncio
async def test_exception_type_modes(mock_manager, mock_session) -> None:
    mock_manager.get_session.return_value = mock_session
    mock_session.set_exception_breakpoints.return_value = {"success": True}
    args = {"session_id": "abc123", "filters": []}
    async with create_connected_server_and_client_session(create_mcp_server(manager=mock_manager)) as client:
        schema = next(tool.inputSchema for tool in (await client.list_tools()).tools if tool.name == "set_exception_breakpoints")
        assert "$defs" not in schema
        for mode in ("raised", "uncaught", "sometimes"):
            assert (await client.call_tool("set_exception_breakpoints", {**args, "exception_types": {"KeyError": mode}})).isError
        selected = {"KeyError": "always", "ValueError": "unhandled"}
        result = await client.call_tool("set_exception_breakpoints", {**args, "exception_types": selected})
        assert _parse_tool_result(result) == {"ok": True, "data": {"success": True}}
        mock_session.set_exception_breakpoints.assert_called_once_with([], selected)


@pytest.mark.asyncio
async def test_stack_pages(mock_manager, mock_session) -> None:
    mock_manager.get_session.return_value = mock_session
    data = {"body": {"stackFrames": [{"id": 42}], "totalFrames": 21}}
    mock_session.get_stack_trace.return_value = data
    args = {"session_id": "abc123", "thread_id": 1}
    async with create_connected_server_and_client_session(create_mcp_server(manager=mock_manager)) as client:
        for page in ({"start_frame": -1}, {"frame_count": 0}, {"frame_count": True}, {"start_frame": 1.5}):
            assert (await client.call_tool("get_stack_trace", {**args, **page})).isError
        mock_session.get_stack_trace.assert_not_called()
        await client.call_tool("get_stack_trace", args)
        mock_session.get_stack_trace.assert_called_once_with(1, 0, 20)
        result = await client.call_tool("get_stack_trace", {**args, "start_frame": 20, "frame_count": 5})
        assert _parse_tool_result(result) == {"ok": True, "data": data}
        mock_session.get_stack_trace.assert_called_with(1, 20, 5)
