"""Recover a live pause on the same server or breakpoints on a fresh one."""

import asyncio
import sys
from contextlib import asynccontextmanager
from typing import Any, TYPE_CHECKING

import pytest
from mcp import ClientSession
from mcp.client.sse import sse_client

from tests.server_process import running_server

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


@pytest.mark.asyncio
async def test_restore_before_the_first_line_after_server_restart(tmp_path, isolated_state) -> None:
    project = tmp_path / "project"
    project.mkdir()
    script = project / "app.py"
    helper = project / "helper.py"
    removed = project / "removed.py"
    changed = project / "changed.py"
    script.write_text("import helper\nprint(helper.n)\nraise ValueError('end')\n", encoding="utf-8")
    helper.write_text("n = 42\nprint(n)\n", encoding="utf-8")
    removed.write_text("x = 1\n", encoding="utf-8")
    changed.write_text("x = 1\nx += 1\n", encoding="utf-8")
    launch = {"cwd": str(project), "script": script.name, "python_executable": sys.executable}

    with running_server(tmp_path) as (_, port):
        async with asyncio.timeout(60), _connect(port) as client:
            first = (await _call(client, "create_session", **launch, breakpoint_lines=[1, 2]))["session_id"]
            assert (await _call(client, "wait_for_stopped", session_id=first, timeout=15))["data"]["line"] == 1
            await _call(client, "save_breakpoint_config", session_id=first, name="imports")
            assert (await _call(client, "list_sessions"))["data"]["sessions"][0]["breakpoint_config"] == "imports"
            await _call(client, "remove_breakpoints", session_id=first, lines=[2])
            await _call(
                client,
                "add_breakpoints",
                session_id=first,
                file=helper.name,
                lines=[1, 2],
                conditions={"1": "__name__ == 'helper'"},
                hit_conditions={"1": "1"},
                log_messages={"2": "value={n}"},
            )
            await _call(client, "add_breakpoints", session_id=first, file=removed.name, lines=[1])
            await _call(client, "add_breakpoints", session_id=first, file=changed.name, lines=[2])
            await _call(client, "set_exception_breakpoints", session_id=first, filters=["uncaught"])
            await _call(client, "add_watch", session_id=first, expression="1 + 1")
            if sys.platform == "win32":
                await _call(client, "terminate_session", session_id=first)

    removed.unlink()
    changed.write_text("x = 1\n# moved\nx += 1\n", encoding="utf-8")
    with running_server(tmp_path) as (_, port):
        async with asyncio.timeout(60), _connect(port) as client:
            assert (await _call(client, "list_sessions", include_exited=True))["data"]["sessions"] == []
            assert (await _call(client, "list_breakpoint_configs", cwd=str(project)))["data"]["names"] == ["imports"]
            saved = (await _call(client, "get_breakpoint_config", cwd=str(project), name="imports"))["data"]
            assert saved["files"]["helper.py"]["1"] == {"condition": "__name__ == 'helper'", "hitCondition": "1"}
            assert saved["exception_filters"] == ["uncaught"]
            approval = {"breakpoint_confirmation": saved["confirmation"]} if saved["confirmation_required"] else {}
            created = await _call(client, "create_session", **launch, breakpoint_lines=[], breakpoint_config="imports", **approval)
            second = created["session_id"]
            assert second != first
            data = created["data"]
            assert data["breakpoint_config"] == "imports"
            assert (await _call(client, "list_sessions"))["data"]["sessions"][0]["breakpoint_config"] == "imports"
            assert data["breakpoints"] == {str(script): [1], str(helper): [1, 2], str(removed): [1], str(changed): [2]}
            answers = {(r["file"], r["line"]): r for r in data["results"]}
            assert answers[str(removed), 1]["verified"] is False
            assert answers[str(changed), 2]["bound_line"] == 1
            assert (await _call(client, "list_watches", session_id=second))["data"]["watches"] == []
            for file, line, reason in [(script, 1, "breakpoint"), (helper, 1, "breakpoint"), (script, 3, "exception")]:
                stop = (await _call(client, "wait_for_stopped", session_id=second, timeout=15))["data"]
                assert (stop["file"], stop["line"], stop["reason"]) == (str(file), line, reason)
                await _call(client, "continue_execution", session_id=second, thread_id=stop["thread_id"])
            assert (await _call(client, "wait_for_stopped", session_id=second, timeout=15))["data"]["status"] == "exited"
            assert "value=42" in (await _call(client, "get_status", session_id=second))["data"]["debugger_output"]
            await _call(client, "terminate_session", session_id=second)
            await _call(client, "delete_breakpoint_config", cwd=str(project), name="imports")
            assert (await _call(client, "list_breakpoint_configs", cwd=str(project)))["data"]["names"] == []


@pytest.mark.asyncio
async def test_confirm_restore_for_a_replacement_project(tmp_path, isolated_state) -> None:
    project = tmp_path / "project"
    project.mkdir()
    script = project / "app.py"
    script.write_text("x = 1\nprint(x)\n", encoding="utf-8")
    launch = {"cwd": str(project), "script": script.name, "python_executable": sys.executable}
    with running_server(tmp_path) as (_, port):
        async with asyncio.timeout(60), _connect(port) as client:
            session = (await _call(client, "create_session", **launch, breakpoint_lines=[1]))["session_id"]
            await _call(client, "wait_for_stopped", session_id=session, timeout=15)
            await _call(client, "add_breakpoints", session_id=session, lines=[2], conditions={"2": "x == 42"})
            await _call(client, "remove_breakpoints", session_id=session, lines=[1])
            await _call(client, "save_breakpoint_config", session_id=session, name="conditional")
            previous = (await _call(client, "get_breakpoint_config", cwd=str(project), name="conditional"))["data"]
            await _call(client, "terminate_session", session_id=session)

            project.rename(tmp_path / "original")
            project.mkdir()
            script.write_text("x = 42\nprint(x)\n", encoding="utf-8")
            restore = {**launch, "breakpoint_lines": [], "breakpoint_config": "conditional"}
            for options in (restore, {**restore, "breakpoint_confirmation": previous["confirmation"]}):
                denied = await client.call_tool("create_session", options)
                assert denied.isError
                assert "get_breakpoint_config" in getattr(denied.content[0], "text", "")
            assert (await _call(client, "list_sessions", include_exited=True))["data"]["sessions"] == []
            saved = (await _call(client, "get_breakpoint_config", cwd=str(project), name="conditional"))["data"]
            assert saved["confirmation_required"]
            assert saved["files"] == {"app.py": {"2": {"condition": "x == 42"}}}
            created = await _call(client, "create_session", **restore, breakpoint_confirmation=saved["confirmation"])
            restored = created["session_id"]
            assert (await _call(client, "wait_for_stopped", session_id=restored, timeout=15))["data"]["line"] == 2
            await _call(client, "delete_breakpoint_config", cwd=str(project), name="conditional")
            await _call(client, "deselect_breakpoint_config", session_id=restored)
            assert "breakpoint_config" not in (await _call(client, "list_sessions"))["data"]["sessions"][0]
            library = tmp_path / "library.py"
            library.write_text("n = 1\n", encoding="utf-8")
            edited = await _call(client, "add_breakpoints", session_id=restored, file=str(library), lines=[1])
            assert edited["data"]["breakpoints"] == {str(script): [2], str(library): [1]}
            assert edited["data"]["results"][0]["verified"]
            assert (await _call(client, "list_breakpoint_configs", cwd=str(project)))["data"]["names"] == []
            await _call(client, "terminate_session", session_id=restored)


@pytest.mark.asyncio
async def test_expand_an_evaluated_value_after_reconnect_without_running_the_expression_again(server, tmp_path) -> None:
    _, port = server
    script = tmp_path / "values.py"
    script.write_text("items = [[1, 2], [3, 4]]\nprint(items)\nprint('done')\n", encoding="utf-8")
    async with asyncio.timeout(60), _connect(port) as first:
        created = await _call(first, "create_session", script=str(script), breakpoint_lines=[2, 3], python_executable=sys.executable)
        session_id = created["session_id"]
        stop = (await _call(first, "wait_for_stopped", session_id=session_id, timeout=15))["data"]
        frame = {"session_id": session_id, "frame_id": stop["frame_id"]}
        popped = (await _call(first, "evaluate_expression", **frame, expression="items.pop()"))["data"]
        assert (popped["result"], popped["type"]) == ("[3, 4]", "list")
        reference = popped["variables_reference"]
        assert reference > 0

    async with asyncio.timeout(60), _connect(port) as second:

        async def children(ref: int) -> dict[str, Any]:
            answer = await _call(second, "get_variables", session_id=session_id, variables_reference=ref)
            return {v["name"]: v for v in answer["data"]["body"]["variables"]}

        values = await children(reference)
        assert [values[key]["value"] for key in ("0", "1")] == ["3", "4"]
        write = await second.call_tool("set_variable", {"session_id": session_id, "variables_reference": reference, "name": "0", "value": "99"})
        assert write.isError
        assert "read-only" in getattr(write.content[0], "text", "")
        assert (await children(reference))["0"]["value"] == "3"
        count = await _call(second, "evaluate_expression", **frame, expression="len(items)")
        assert count["data"] == {"result": "1", "type": "int", "variables_reference": 0}

        remaining = await _call(second, "evaluate_expression", **frame, expression="items")
        outer = await children(remaining["data"]["variables_reference"])
        nested = outer["0"]["variablesReference"]
        inner = await children(nested)
        assert [inner[key]["value"] for key in ("0", "1")] == ["1", "2"]
        failed = await _call(second, "evaluate_expression", **frame, expression="1 / 0")
        assert failed["data"]["result"].startswith("<error:")
        assert "variables_reference" not in failed["data"]

        # debugpy can reuse the same number for items at the next stop.
        # A text-only watch must not silently make that number usable again.
        await _call(second, "add_watch", session_id=session_id, expression="items")
        await _call(second, "continue_execution", session_id=session_id, thread_id=stop["thread_id"])
        later = (await _call(second, "wait_for_stopped", session_id=session_id, timeout=15))["data"]
        assert later["line"] == 3
        assert later["watches"] == [{"expression": "items", "result": "[[1, 2]]"}]
        for old in (reference, remaining["data"]["variables_reference"], nested):
            stale = await second.call_tool("get_variables", {"session_id": session_id, "variables_reference": old})
            assert stale.isError
            assert "variables_reference" in getattr(stale.content[0], "text", "")
        await _call(second, "terminate_session", session_id=session_id)


async def _read_pause(client: ClientSession, session_id: str, frame_id: int) -> tuple[int, str, dict[str, Any]]:
    async def evaluate(expression: str) -> str:
        answer = await _call(client, "evaluate_expression", session_id=session_id, frame_id=frame_id, expression=expression)
        return answer["data"]["result"]

    breakpoints = await _call(client, "list_breakpoints", session_id=session_id)
    return int(await evaluate("os.getpid()")), await evaluate("answer"), breakpoints["data"]["breakpoints"]


async def _paused_status(client: ClientSession, session_id: str) -> dict[str, Any]:
    """Observe a pause within the caller's timeout, leaving the event queued."""
    while True:
        status = (await _call(client, "get_status", session_id=session_id))["data"]
        if status["status"] != "running":
            assert status["status"] == "stopped"
            return status
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("collected", [False, True])
async def test_reconnect_before_or_after_collecting_a_stop(server, tmp_path, collected, forwarding_runner) -> None:
    _, port = server
    script = tmp_path / "answer.py"
    script.write_text("import os\ndef main():\n    answer = 6 * 7\n    print(answer)\nmain()\n", encoding="utf-8")
    async with asyncio.timeout(60), _connect(port) as first:
        created = await _call(
            first,
            "create_session",
            cwd=str(tmp_path),
            script=script.name,
            python_executable=sys.executable,
            # In one case the launcher has a different PID from the program.
            runner=forwarding_runner if collected else [],
            breakpoint_lines=[4],
            args=["private argument"],
            env={"EXAMPLE": "private value"},
        )
        original = created["session_id"]
        if collected:
            stop = (await _call(first, "wait_for_stopped", session_id=original, timeout=20))["data"]
        else:
            stop = await _paused_status(first, original)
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
        bindings = (await _call(second, "list_breakpoints", session_id=session_id, include_results=True))["data"]
        assert bindings == created["data"]
        assert recovered.get("hit_breakpoint_ids") == stop.get("hit_breakpoint_ids")
        if "hit_breakpoint_ids" in recovered:
            assert recovered["hit_breakpoint_ids"] == [bindings["results"][0]["breakpoint_id"]]
        assert await _read_pause(second, session_id, recovered["frame_id"]) == before
        pending = (await _call(second, "wait_for_stopped", session_id=session_id, timeout=0))["data"]
        if collected:
            assert pending == {"status": "timeout"}
        else:
            assert pending["status"] == "stopped"
            assert pending["frame_id"] == recovered["frame_id"]
            assert pending.get("hit_breakpoint_ids") == recovered.get("hit_breakpoint_ids")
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
@pytest.mark.parametrize(
    ("message", "expected"),
    [("caught me", "caught me"), ("bad-\udcff café 🐍", r"bad-\udcff café 🐍")],
    ids=["plain", "surrogate"],
)
async def test_reconnect_to_an_exception_then_hit_an_edited_breakpoint(server, tmp_path, message, expected) -> None:
    _, port = server
    script = tmp_path / "app.py"
    script.write_text(f"x = 1\ntry:\n    raise ValueError({message!a})\nexcept ValueError:\n    pass\nprint(x)\n", encoding="utf-8")
    async with asyncio.timeout(60), _connect(port) as first:
        created = await _call(first, "create_session", script=str(script), breakpoint_lines=[1], python_executable=sys.executable)
        session_id = created["session_id"]
        initial = await _paused_status(first, session_id)
        await _call(first, "add_breakpoints", session_id=session_id, lines=[6])
        edited = (await _call(first, "remove_breakpoints", session_id=session_id, lines=[1]))["data"]
        # The queued stop still refers to the removed breakpoint.
        queued = (await _call(first, "wait_for_stopped", session_id=session_id, timeout=0))["data"]
        assert (queued["reason"], queued["line"]) == ("breakpoint", 1)
        assert queued.get("hit_breakpoint_ids") == initial.get("hit_breakpoint_ids")
        assert (await _paused_status(first, session_id)).get("hit_breakpoint_ids") == initial.get("hit_breakpoint_ids")
        await _call(first, "set_exception_breakpoints", session_id=session_id, filters=["raised"])
        await _call(first, "continue_execution", session_id=session_id, thread_id=initial["thread_id"])
        before = await _paused_status(first, session_id)

    async with asyncio.timeout(60), _connect(port) as second:
        assert (await _call(second, "list_breakpoints", session_id=session_id, include_results=True))["data"] == edited
        recovered = await _paused_status(second, session_id)
        info = (await _call(second, "get_exception_info", session_id=session_id, thread_id=recovered["thread_id"]))["data"]["body"]
        assert (info["exceptionId"], info["breakMode"], info["description"]) == ("ValueError", "always", expected)
        assert expected in info["details"]["stackTrace"]
        pending = (await _call(second, "wait_for_stopped", session_id=session_id, timeout=0))["data"]
        after = await _paused_status(second, session_id)
        for stop in (before, recovered, pending, after):
            assert (stop["reason"], stop["exception_text"], stop["exception_description"]) == ("exception", "ValueError", expected)
            assert "hit_breakpoint_ids" not in stop
        await _call(second, "continue_execution", session_id=session_id, thread_id=pending["thread_id"])
        final = (await _call(second, "wait_for_stopped", session_id=session_id, timeout=15))["data"]
        assert (final["reason"], final["line"]) == ("breakpoint", 6)
        if "hit_breakpoint_ids" in initial:
            assert final["hit_breakpoint_ids"] == [edited["results"][0]["breakpoint_id"]]
        for stop in (final, await _paused_status(second, session_id)):
            assert "exception_text" not in stop
            assert "exception_description" not in stop
        stale = await second.call_tool("get_exception_info", {"session_id": session_id, "thread_id": pending["thread_id"]})
        assert stale.isError
        assert "not paused on an exception" in str(stale.content)
        await _call(second, "terminate_session", session_id=session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("caught", [False, True], ids=["uncaught", "handler"])
async def test_exception_info_at_the_original_frame_survives_reconnect(server, tmp_path, caught) -> None:
    if caught:
        pytest.importorskip("debugpy", minversion="1.8.22", reason="trigger_exception_handler requires debugpy 1.8.22+")
    _, port = server
    script = tmp_path / "failure.py"
    caller = "try:\n    fail()\nexcept ValueError:\n    debugpy.trigger_exception_handler()\n" if caught else "fail()\n"
    script.write_text('import debugpy\n\ndef fail():\n    value = 42\n    raise ValueError("caught me")\n\n' + caller, encoding="utf-8")
    async with asyncio.timeout(60), _connect(port) as first:
        created = await _call(first, "create_session", script=str(script), breakpoint_lines=[1], python_executable=sys.executable)
        session_id = created["session_id"]
        initial = (await _call(first, "wait_for_stopped", session_id=session_id, timeout=15))["data"]
        await _call(first, "set_exception_breakpoints", session_id=session_id, filters=["uncaught"])
        await _call(first, "continue_execution", session_id=session_id, thread_id=initial["thread_id"])
        stop = (await _call(first, "wait_for_stopped", session_id=session_id, timeout=15))["data"]
        assert (stop["reason"], stop["function"], stop["line"]) == ("exception", "fail", 5)

    async with asyncio.timeout(60), _connect(port) as second:
        args = {"session_id": session_id, "thread_id": stop["thread_id"]}
        failed = await second.call_tool("get_exception_info", {**args, "thread_id": 999999})
        assert failed.isError
        assert "999999" in str(failed.content)
        info = (await _call(second, "get_exception_info", **args))["data"]["body"]
        assert (info["exceptionId"], info["breakMode"], info["description"]) == ("ValueError", "unhandled", "caught me")
        assert "in fail" in info["details"]["stackTrace"]
        assert "ValueError: caught me" in info["details"]["stackTrace"]
        assert (await _paused_status(second, session_id))["frame_id"] == stop["frame_id"]
        scopes = (await _call(second, "get_scopes", session_id=session_id, frame_id=stop["frame_id"]))["data"]["body"]["scopes"]
        local = next(scope for scope in scopes if scope["name"] == "Locals")
        variables = await _call(second, "get_variables", session_id=session_id, variables_reference=local["variablesReference"])
        assert any(v["name"] == "value" and v["value"] == "42" for v in variables["data"]["body"]["variables"])
        assert (await _call(second, "wait_for_stopped", session_id=session_id, timeout=0))["data"] == {"status": "timeout"}
        await _call(second, "continue_execution", **args)
        end = (await _call(second, "wait_for_stopped", session_id=session_id, timeout=15))["data"]
        assert end == {"status": "exited", "return_code": 0 if caught else 1}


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
