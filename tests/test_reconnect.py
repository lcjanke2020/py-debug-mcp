"""A fresh MCP connection can recover a live pause on the same server."""

import asyncio
import sys
from contextlib import asynccontextmanager
from typing import Any, TYPE_CHECKING

import pytest
from mcp import ClientSession
from mcp.client.sse import sse_client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@asynccontextmanager
async def _connect(port: int) -> AsyncIterator[ClientSession]:
    async with sse_client(f"http://127.0.0.1:{port}/sse") as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        yield client


async def _call(client: ClientSession, tool: str, **options: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, options)
    assert not result.isError, result.content
    assert result.structuredContent is not None
    assert result.structuredContent["ok"]
    return result.structuredContent


async def _read_pause(client: ClientSession, session_id: str, frame_id: int) -> tuple[int, str, dict[str, Any]]:
    async def evaluate(expression: str) -> str:
        answer = await _call(client, "evaluate_expression", session_id=session_id, frame_id=frame_id, expression=expression)
        return answer["data"]["result"]

    breakpoints = await _call(client, "list_breakpoints", session_id=session_id)
    return int(await evaluate("os.getpid()")), await evaluate("answer"), breakpoints["data"]["breakpoints"]


@pytest.mark.asyncio
@pytest.mark.parametrize("collected", [False, True])
async def test_reconnect_before_or_after_collecting_a_stop(server, tmp_path, collected) -> None:
    _, port = server
    script = tmp_path / "answer.py"
    script.write_text("import os\ndef main():\n    answer = 6 * 7\n    print(answer)\nmain()\n", encoding="utf-8")
    # In one case the launcher has a different PID from the program.
    wrapper = [sys.executable, "-c", "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))"]
    async with asyncio.timeout(60), _connect(port) as first:
        created = await _call(
            first,
            "create_session",
            cwd=str(tmp_path),
            script=script.name,
            python_executable=sys.executable,
            runner=wrapper if collected else [],
            breakpoint_lines=[4],
            args=["private argument"],
            env={"EXAMPLE": "private value"},
        )
        original = created["session_id"]
        if collected:
            stop = (await _call(first, "wait_for_stopped", session_id=original, timeout=20))["data"]
        else:
            # Observe the pause without taking the event from the queue.
            stop = (await _call(first, "get_status", session_id=original))["data"]
            while stop["status"] == "running":
                await asyncio.sleep(0.05)
                stop = (await _call(first, "get_status", session_id=original))["data"]
        assert stop["status"] == "stopped"
        before = await _read_pause(first, original, stop["frame_id"])
        assert before[1:] == ("42", {str(script): [4]})

    async with asyncio.timeout(60), _connect(port) as second:
        [summary] = (await _call(second, "list_sessions"))["data"]["sessions"]
        assert summary == {
            "session_id": original,
            "pid": before[0],
            "status": "stopped",
            "cwd": str(tmp_path),
            "script": str(script),
            "module": None,
            "primary_file": str(script),
        }
        session_id = summary["session_id"]
        recovered = (await _call(second, "get_status", session_id=session_id))["data"]
        assert recovered["alive"] is True
        assert (recovered["status"], recovered["reason"], recovered["line"], recovered["function"]) == ("stopped", "breakpoint", 4, "main")
        assert recovered["file"] == str(script)
        assert recovered["thread_id"] == stop["thread_id"]
        assert recovered["primary_frame_id"] == recovered["frame_id"]
        assert await _read_pause(second, session_id, recovered["frame_id"]) == before
        pending = (await _call(second, "wait_for_stopped", session_id=session_id, timeout=0))["data"]
        if collected:
            assert pending == {"status": "timeout"}
        else:
            assert pending["status"] == "stopped"
            assert pending["frame_id"] == recovered["frame_id"]
        assert (await _call(second, "get_status", session_id=session_id))["data"] == recovered
        await _call(second, "continue_execution", session_id=session_id, thread_id=recovered["thread_id"])
        assert (await _call(second, "wait_for_stopped", session_id=session_id, timeout=20))["data"] == {"status": "exited", "return_code": 0}
        ended = (await _call(second, "get_status", session_id=session_id))["data"]
        assert ended["status"] == "exited"
        assert "frame_id" not in ended
        assert (await _call(second, "list_sessions"))["data"]["sessions"] == []
        [finished] = (await _call(second, "list_sessions", include_exited=True))["data"]["sessions"]
        assert finished == {**summary, "status": "exited"}
        await _call(second, "terminate_session", session_id=session_id)
        assert (await _call(second, "list_sessions", include_exited=True))["data"]["sessions"] == []


@pytest.mark.asyncio
async def test_expired_wait_leaves_the_next_stop_for_another_client(server, tmp_path) -> None:
    _, port = server
    script = tmp_path / "app.py"
    script.write_text("import time\ntime.sleep(0.4)\nprint('done')\n", encoding="utf-8")
    async with asyncio.timeout(60), _connect(port) as first, _connect(port) as second:
        created = await _call(first, "create_session", script=str(script), breakpoint_lines=[2, 3], python_executable=sys.executable)
        session_id = created["session_id"]
        stop = (await _call(first, "wait_for_stopped", session_id=session_id, timeout=10))["data"]
        await _call(first, "continue_execution", session_id=session_id, thread_id=stop["thread_id"])

        # debugpy holds the stack request until the sleeping thread stops.
        wait = asyncio.create_task(_call(first, "wait_for_stopped", session_id=session_id, timeout=0.15))
        await asyncio.sleep(0.06)
        await _call(second, "get_stack_trace", session_id=session_id, thread_id=stop["thread_id"])
        assert (await wait)["data"] == {"status": "timeout"}
        later = (await _call(second, "wait_for_stopped", session_id=session_id, timeout=2))["data"]
        assert later["line"] == 3
        await _call(second, "terminate_session", session_id=session_id)
