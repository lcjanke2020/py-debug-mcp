"""Exercise the real store with a debugger that records the order of requests."""

import ctypes
import json
import os
import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import call, MagicMock, patch

import pytest

from py_debug_mcp.server import breakpoint_store, project_identity
from py_debug_mcp.server.session_manager import DebugSession, SessionManager

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setattr(breakpoint_store, "_state_directory", lambda: tmp_path / "state")
    # Exercise the known-directory case even on filesystems without IDs.
    # The unknown case is covered separately below.
    if project_identity.directory_id(root).persistent is None:
        monkeypatch.setattr(project_identity, "_persistent_id", lambda path, info: f"fixture:{info.st_ino}")
    return root


@pytest.fixture
def dap(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    client.set_breakpoints.return_value = {"body": {"breakpoints": [{"line": 2, "verified": True, "id": 0}]}}
    monkeypatch.setattr(DebugSession, "_launch", lambda self: None)
    monkeypatch.setattr(DebugSession, "_connect_dap", lambda self: setattr(self, "dap", client))
    return client


@pytest.fixture
def session(project: Path, dap: MagicMock) -> DebugSession:
    return SessionManager().create_session(
        cwd=str(project),
        script="app.py",
        breakpoint_lines=[3],
        args=["private argument"],
        env={"PRIVATE": "private value"},
    )


def _restore(project: Path, name: str = "example") -> DebugSession:
    return SessionManager().create_session(cwd=str(project), script="app.py", breakpoint_lines=[], breakpoint_config=name)


def test_restore_order_and_options(session: DebugSession, project: Path, dap: MagicMock) -> None:
    app, helper = str(project / "app.py"), str(project / "helper.py")
    session.add_breakpoints([4], {4: {"condition": "flag", "hitCondition": "3"}})
    session.set_exception_breakpoints(["raised"])
    session.save_breakpoint_config("example")
    session.add_breakpoints([8], {8: {"logMessage": "n={n}"}}, file="helper.py")
    session.set_exception_breakpoints(["uncaught"])
    dap.reset_mock()

    restored = _restore(project)
    assert dap.method_calls == [
        call.initialize(),
        call.begin_attach(),
        call.set_breakpoints(app, [3, 4], breakpoint_options={4: {"condition": "flag", "hitCondition": "3"}}),
        call.set_breakpoints(helper, [8], breakpoint_options={8: {"logMessage": "n={n}"}}),
        call.set_exception_breakpoints(["uncaught"], {}),
        call.configuration_done(),
    ]
    restored.remove_breakpoints([3, 4])
    restored.remove_breakpoints([8], file="helper.py")
    restored.set_exception_breakpoints([])
    assert restored.startup_breakpoints()["breakpoints"] == {app: [3, 4], helper: [8]}
    dap.reset_mock()
    assert _restore(project).list_breakpoints() == {}
    dap.set_exception_breakpoints.assert_called_once_with([], {})
    dap.set_breakpoints.assert_not_called()


def test_only_restore_quiets_startup_before_enabling_raised(session, project, dap) -> None:
    session.set_exception_breakpoints(["raised", "uncaught"])
    session.save_breakpoint_config("example")
    dap.quiet_debugpy_startup.assert_not_called()
    dap.reset_mock()

    _restore(project)
    assert dap.method_calls[-3:] == [
        call.quiet_debugpy_startup(),
        call.set_exception_breakpoints(["raised", "uncaught"], {}),
        call.configuration_done(),
    ]


def test_restore_quiets_startup_once_before_function_and_exception_breakpoints(session, project, dap) -> None:
    dap.set_function_breakpoints.return_value = {"body": {"breakpoints": [{"verified": True}]}}
    session.set_function_breakpoints(["parse"])
    session.set_exception_breakpoints(["raised"])
    session.save_breakpoint_config("example")
    dap.quiet_debugpy_startup.assert_not_called()
    dap.reset_mock()

    _restore(project)
    dap.quiet_debugpy_startup.assert_called_once_with()
    assert dap.method_calls[-4:] == [
        call.quiet_debugpy_startup(),
        call.set_function_breakpoints(["parse"]),
        call.set_exception_breakpoints(["raised"], {}),
        call.configuration_done(),
    ]


def test_only_breakpoint_requests_reach_storage(session: DebugSession, project: Path, tmp_path: Path) -> None:
    session.add_watch("private expression")
    edited = session.add_breakpoints([4], {4: {"condition": "flag"}})
    assert edited["results"][0]["breakpoint_id"] == 0
    assert not (tmp_path / "state").exists()
    session.save_breakpoint_config("example")
    database = tmp_path / "state/breakpoints.sqlite3"
    assert not list(project.iterdir())
    if os.name == "posix":
        assert database.stat().st_mode & 0o077 == database.parent.stat().st_mode & 0o077 == 0
    with closing(sqlite3.connect(database)) as db:
        [(root, name, revision, settings)] = db.execute("SELECT * FROM configurations")
    assert (root, name) == (str(project), "example")
    assert revision != session.session_id
    assert json.loads(settings) == {
        "directory_id": project_identity.directory_id(project).persistent,
        "files": {"app.py": {"3": {}, "4": {"condition": "flag"}}},
        "exception_filters": None,
    }


def test_project_and_name_isolation(session: DebugSession, project: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    session.save_breakpoint_config("old")
    session.save_breakpoint_config("example")
    session.add_breakpoints([6])
    with pytest.raises(ValueError, match="already exists"):
        session.save_breakpoint_config("old")
    session.remove_breakpoints([3])
    assert _restore(project, "old").list_breakpoints() == {str(project / "app.py"): [3]}
    assert _restore(project).list_breakpoints() == {str(project / "app.py"): [6]}
    assert breakpoint_store.list_configs(str(project)) == ["example", "old"]
    assert breakpoint_store.list_configs(str(other)) == []
    with patch.object(DebugSession, "_launch") as launch, pytest.raises(ValueError, match="No breakpoint configuration"):
        _restore(other)
    launch.assert_not_called()
    another = SessionManager().create_session(cwd=str(other), script="app.py", breakpoint_lines=[99])
    another.save_breakpoint_config("example")
    breakpoint_store.delete_config(str(project), "example")
    assert _restore(other).list_breakpoints() == {str(other / "app.py"): [99]}
    with pytest.raises(ValueError, match="No breakpoint configuration"):
        _restore(project)


def test_require_explicit_project_and_selection(session: DebugSession, project: Path) -> None:
    with pytest.raises(ValueError, match="blank"):
        session.save_breakpoint_config(" ")
    session.save_breakpoint_config("example")
    manager = SessionManager()
    with pytest.raises(ValueError, match="explicit project cwd"):
        manager.create_session(script="app.py", breakpoint_lines=[], breakpoint_config="example")
    with pytest.raises(ValueError, match=r"breakpoint_config.*blank.*omit"):
        manager.create_session(cwd=str(project), script="app.py", breakpoint_lines=[4], breakpoint_config="")
    with pytest.raises(ValueError, match="breakpoint_lines"):
        manager.create_session(cwd=str(project), script="app.py", breakpoint_lines=[4], breakpoint_config="example")
    with pytest.raises(ValueError, match="requires a breakpoint_config"):
        manager.create_session(cwd=str(project), script="app.py", breakpoint_lines=[], breakpoint_confirmation="unused")
    temporary = manager.create_session(cwd=str(project), script="app.py", breakpoint_lines=[])
    temporary.add_breakpoints([5])
    assert temporary.list_breakpoints() == {str(project / "app.py"): [5]}
    assert _restore(project).list_breakpoints() == {str(project / "app.py"): [3]}


def test_outside_source_rejected_before_sending_or_saving(session: DebugSession, project: Path, dap: MagicMock) -> None:
    session.add_breakpoints([5], file="../other.py")
    with pytest.raises(ValueError, match="inside the project"):
        session.save_breakpoint_config("example")
    session.remove_breakpoints([5], file="../other.py")
    session.save_breakpoint_config("example")
    dap.reset_mock()
    with pytest.raises(ValueError, match="inside the project"):
        session.add_breakpoints([7], file="../other.py")
    with pytest.raises(ValueError, match="inside the project"):
        SessionManager().create_session(cwd=str(project), script="../other.py", primary_file="app.py", breakpoint_lines=[], breakpoint_config="example")
    assert dap.method_calls == []


@pytest.mark.skipif(os.name != "posix", reason="requires symlinks")
def test_default_primary_edits_still_reach_the_linked_script_after_deselect(session, project, dap) -> None:
    link = project / "link.py"
    link.symlink_to(project / "app.py")
    session.add_breakpoints([2])
    session.save_breakpoint_config("example")
    restored = SessionManager().create_session(
        cwd=str(project),
        script="link.py",
        primary_file="app.py",
        breakpoint_lines=[],
        breakpoint_config="example",
    )
    restored.deselect_breakpoint_config()
    restored.remove_breakpoints([2])
    dap.set_breakpoints.assert_called_with(str(link), [3], breakpoint_options=None)


@pytest.mark.skipif(os.name != "posix", reason="requires symlinks")
def test_changed_link_cannot_forward_expressions(session: DebugSession, project: Path, tmp_path: Path, dap: MagicMock) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(project)
    linked = SessionManager().create_session(cwd=str(alias), script="app.py", breakpoint_lines=[1])
    linked.save_breakpoint_config("example")
    linked.remove_breakpoints([1])
    assert linked.list_breakpoints() == {}
    linked.add_breakpoints([2], {2: {"condition": "flag"}}, file="helper.py")
    assert _restore(project).list_breakpoints() == {str(project / "helper.py"): [2]}
    alias.unlink()
    alias.symlink_to(tmp_path)
    with pytest.raises(ValueError, match="cwd has changed"):
        linked.save_breakpoint_config("copy")
    (project / "helper.py").symlink_to(tmp_path / "other.py")
    dap.reset_mock()
    with pytest.raises(ValueError, match="inside the project"):
        _restore(project)
    assert dap.method_calls == []


def test_replaced_project_cannot_replay_saved_conditions(session: DebugSession, project: Path, dap: MagicMock) -> None:
    session.add_breakpoints([7], {7: {"condition": "flag"}})
    session.save_breakpoint_config("example")
    project.rename(project.with_name("old"))
    project.mkdir()
    dap.reset_mock()
    with pytest.raises(ValueError, match="get_breakpoint_config"):
        _restore(project)
    with pytest.raises(ValueError, match="cwd has changed"):
        session.save_breakpoint_config("copy")
    assert dap.method_calls == []
    breakpoint_store.delete_config(str(project), "example")


def test_reused_inode_requires_review_for_this_directory_and_revision(session, project, dap, monkeypatch) -> None:
    session.add_breakpoints([7], {7: {"condition": "flag"}})
    session.save_breakpoint_config("example")
    # Keep device and inode constant, as on immediate ext4 inode reuse.
    monkeypatch.setattr(project_identity, "_persistent_id", lambda path, info: "replacement")
    dap.reset_mock()
    with patch.object(DebugSession, "_launch") as launch, pytest.raises(ValueError, match="breakpoint_confirmation"):
        _restore(project)
    launch.assert_not_called()
    review = breakpoint_store.BreakpointConfig(str(project), "example").inspect()
    assert review["confirmation_required"]
    assert review["files"] == {"app.py": {"3": {}, "7": {"condition": "flag"}}}
    assert dap.method_calls == []

    def confirmed():
        return SessionManager().create_session(
            cwd=str(project),
            script="app.py",
            breakpoint_lines=[],
            breakpoint_config="example",
            breakpoint_confirmation=review["confirmation"],
        )

    with patch.object(project_identity, "_persistent_id", return_value="another replacement"), pytest.raises(ValueError, match="stale"):
        confirmed()
    restored = confirmed()
    dap.set_breakpoints.assert_called_once_with(str(project / "app.py"), [3, 7], breakpoint_options={7: {"condition": "flag"}})
    restored.remove_breakpoints([7])
    with pytest.raises(ValueError, match="stale"):
        confirmed()
    assert _restore(project).list_breakpoints() == {str(project / "app.py"): [3]}


def test_uncertain_directory_requires_confirmation_even_when_both_ids_are_missing(project, dap, monkeypatch) -> None:
    monkeypatch.setattr(project_identity, "_persistent_id", lambda path, info: None)
    config = breakpoint_store.BreakpointConfig(str(project), "example")
    config.save({}, {}, ["uncaught"])
    with pytest.raises(ValueError, match="uncertain"):
        _restore(project)
    review = config.inspect()
    assert review["confirmation_required"]
    assert review["exception_filters"] == ["uncaught"]
    assert dap.method_calls == []
    restored = config.load(confirmation=review["confirmation"])
    assert restored.lines == restored.options == {}
    assert restored.exception_filters == ["uncaught"]
    assert restored.function_names == []
    assert restored.exception_types == {}
    config.save({}, {}, [])
    assert config.inspect()["confirmation_required"]


def test_new_device_number_alone_does_not_require_confirmation(session, project, monkeypatch) -> None:
    session.save_breakpoint_config("example")
    stat = os.stat
    original = project_identity.directory_id(project)
    monkeypatch.setattr(project_identity, "_persistent_id", lambda path, info: original.persistent)

    def remounted(path, *args, **kwargs):
        info = stat(path, *args, **kwargs)
        if os.fspath(path) == str(project):
            return os.stat_result((*info[:2], info.st_dev + 1, *info[3:]))
        return info

    monkeypatch.setattr(os, "stat", remounted)
    assert _restore(project).list_breakpoints() == {str(project / "app.py"): [3]}


def test_delete_and_recreate_directory_cannot_silently_replay(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(breakpoint_store, "_state_directory", lambda: tmp_path / "state")
    root = tmp_path / "checkout"
    root.mkdir()
    script = root / "app.py"
    script.write_text("print(1)", encoding="utf-8")
    original = breakpoint_store.BreakpointConfig(str(root), "saved")
    original.save({str(script): [1]}, {str(script): {1: {"logMessage": "old"}}}, None)
    # Use native metadata here, without the project fixture's fallback.
    current = breakpoint_store.BreakpointConfig(str(root), "saved")
    review = current.inspect()
    info = root.stat()
    if info.st_ino and getattr(info, "st_birthtime", None):
        assert not review["confirmation_required"]
    if not review["confirmation_required"]:
        assert current.load()[1] == {str(script): {1: {"logMessage": "old"}}}
    script.unlink()
    root.rmdir()
    root.mkdir()
    script.write_text("print(2)", encoding="utf-8")
    replacement = breakpoint_store.BreakpointConfig(str(root), "saved")
    assert replacement.inspect()["confirmation_required"]
    with pytest.raises(ValueError, match="get_breakpoint_config"):
        replacement.load()
    if original.directory_id != replacement.directory_id:
        with pytest.raises(ValueError, match="stale"):
            replacement.load(confirmation=review["confirmation"])


def test_old_device_and_inode_pair_requires_confirmation(session, project, tmp_path) -> None:
    session.save_breakpoint_config("example")
    with closing(sqlite3.connect(tmp_path / "state/breakpoints.sqlite3")) as db, db:
        settings = json.loads(db.execute("SELECT settings FROM configurations").fetchone()[0])
        settings["directory_id"] = [project.stat().st_dev, project.stat().st_ino]
        db.execute("UPDATE configurations SET settings = ?", (json.dumps(settings),))
    with pytest.raises(ValueError, match="get_breakpoint_config"):
        _restore(project)
    assert breakpoint_store.BreakpointConfig(str(project), "example").inspect()["confirmation_required"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux file handles")
@pytest.mark.parametrize("fallback", [0, -1])
def test_linux_directory_identity_without_handle_fid(tmp_path, monkeypatch, fallback) -> None:
    identify = MagicMock(side_effect=[-1, fallback])
    monkeypatch.setattr(ctypes, "CDLL", lambda _: SimpleNamespace(name_to_handle_at=identify))
    monkeypatch.setattr(os, "statvfs", lambda _: SimpleNamespace(f_fsid=123))
    result = project_identity.directory_id(tmp_path)
    # Both attempts follow symlinks. The second omits AT_HANDLE_FID.
    assert [request.args[-1] for request in identify.call_args_list] == [0x600, 0x400]
    assert (result.persistent is not None) == (fallback == 0)


@pytest.mark.parametrize(
    ("platform", "field", "first", "second"),
    [("darwin", "st_birthtime", 100.25, 100.5), ("win32", "st_birthtime_ns", 100000000001, 100000000002)],
)
def test_creation_time_distinguishes_reused_file_id(tmp_path, monkeypatch, platform, field, first, second) -> None:
    monkeypatch.setattr(sys, "platform", platform)

    def identity(birth):
        info = SimpleNamespace(st_ino=123, st_dev=42, **{field: birth})
        with patch.object(os, "stat", return_value=info):
            return project_identity.directory_id(tmp_path).persistent

    assert identity(first) is not None
    assert identity(first) != identity(second)
    assert identity(None) is None


@pytest.mark.skipif(os.name != "posix", reason="requires symlinks")
def test_link_changed_during_launch_aborts_setup(session: DebugSession, project: Path, tmp_path: Path, dap: MagicMock) -> None:
    session.add_breakpoints([7], {7: {"condition": "flag"}}, file="helper.py")
    session.save_breakpoint_config("example")
    dap.reset_mock()
    dap.initialize.side_effect = lambda: (project / "helper.py").symlink_to(tmp_path / "other.py")
    with pytest.raises(ValueError, match="inside the project"):
        _restore(project)
    dap.set_breakpoints.assert_not_called()
    dap.configuration_done.assert_not_called()
    dap.disconnect.assert_called_once()


@pytest.mark.skipif(os.name != "posix", reason="requires symlinks")
@pytest.mark.parametrize("file", ["script.py", "primary.py"])
@pytest.mark.parametrize("during", ["initialize", "set_exception_breakpoints"])
def test_recheck_launch_sources_without_line_breakpoints(session, project, tmp_path, dap, file, during) -> None:
    session.remove_breakpoints([3])
    session.set_exception_breakpoints(["uncaught"])
    session.save_breakpoint_config("exceptions")
    dap.reset_mock()
    getattr(dap, during).side_effect = lambda *_: (project / file).symlink_to(tmp_path / "other.py")
    with pytest.raises(ValueError, match="inside the project"):
        SessionManager().create_session(
            cwd=str(project),
            script="script.py",
            primary_file="primary.py",
            breakpoint_lines=[],
            breakpoint_config="exceptions",
        )
    if during == "initialize":
        dap.set_exception_breakpoints.assert_not_called()
    dap.configuration_done.assert_not_called()
    dap.disconnect.assert_called_once()


def test_missing_config_does_not_create_storage(project, tmp_path) -> None:
    assert breakpoint_store.list_configs(str(project)) == []
    with pytest.raises(ValueError, match="No breakpoint configuration"):
        breakpoint_store.delete_config(str(project), "missing")
    with pytest.raises(ValueError, match="No breakpoint configuration"):
        _restore(project)
    assert not (tmp_path / "state").exists()


def test_invalid_saved_data_stops_before_launch(session: DebugSession, project: Path, tmp_path: Path) -> None:
    session.save_breakpoint_config("example")
    with closing(sqlite3.connect(tmp_path / "state/breakpoints.sqlite3")) as db, db:
        db.execute("UPDATE configurations SET settings = ?", ("invalid data",))
    with patch.object(DebugSession, "_launch") as launch, pytest.raises(ValueError, match="Invalid saved breakpoint"):
        _restore(project)
    launch.assert_not_called()
    breakpoint_store.delete_config(str(project), "example")


def test_rejected_dap_edits_never_reach_storage(session: DebugSession, project: Path, dap: MagicMock) -> None:
    session.set_exception_breakpoints(["uncaught"])
    session.save_breakpoint_config("example")
    dap.set_breakpoints.side_effect = dap.set_exception_breakpoints.side_effect = RuntimeError("rejected")
    with pytest.raises(RuntimeError, match="rejected"):
        session.remove_breakpoints([3])
    with pytest.raises(RuntimeError, match="rejected"):
        session.set_exception_breakpoints([])
    dap.reset_mock(side_effect=True)
    session.add_breakpoints([7])
    assert _restore(project).list_breakpoints() == {str(project / "app.py"): [3, 7]}
    dap.set_exception_breakpoints.assert_called_once_with(["uncaught"], {})


def test_conflicting_edit_and_deletion_never_overwrite_newer_saves(session: DebugSession, project: Path) -> None:
    session.save_breakpoint_config("example")
    stale = _restore(project)
    session.add_breakpoints([4])
    with pytest.raises(RuntimeError, match=r"not saved.*changed"):
        stale.add_breakpoints([8])
    assert _restore(project).list_breakpoints() == {str(project / "app.py"): [3, 4]}
    breakpoint_store.delete_config(str(project), "example")
    with pytest.raises(RuntimeError, match=r"not saved.*deleted"):
        session.remove_breakpoints([4])
    assert breakpoint_store.list_configs(str(project)) == []
    stale.save_breakpoint_config("example")
    with pytest.raises(RuntimeError, match=r"not saved.*changed"):
        session.set_exception_breakpoints(["raised"])
    assert _restore(project).list_breakpoints() == {str(project / "app.py"): [3, 8]}


def test_deselect_keeps_live_state_and_stops_saving_edits(session, project, dap) -> None:
    session.add_breakpoints([7], {7: {"condition": "flag"}})
    session.set_exception_breakpoints(["uncaught"])
    session.save_breakpoint_config("example")
    dap.reset_mock()
    session.deselect_breakpoint_config()
    session.deselect_breakpoint_config()
    assert dap.method_calls == []
    assert session.list_breakpoints() == {str(project / "app.py"): [3, 7]}
    session.remove_breakpoints([3])
    dap.set_breakpoints.assert_called_once_with(str(project / "app.py"), [7], breakpoint_options={7: {"condition": "flag"}})
    session.save_breakpoint_config("copy")
    assert breakpoint_store.BreakpointConfig(str(project), "copy").inspect()["exception_filters"] == ["uncaught"]
    session.deselect_breakpoint_config()
    session.add_breakpoints([1], file="../library.py")
    session.set_exception_breakpoints([])
    assert _restore(project).list_breakpoints() == {str(project / "app.py"): [3, 7]}
    assert _restore(project, "copy").list_breakpoints() == {str(project / "app.py"): [7]}
    dap.set_exception_breakpoints.assert_called_with(["uncaught"], {})


def test_storage_failure_distinguishes_live_and_saved_state(session: DebugSession, project: Path) -> None:
    session.save_breakpoint_config("example")
    with patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("read-only")):
        with pytest.raises(RuntimeError, match=r"debugger applied.*not saved.*read-only"):
            session.add_breakpoints([5])
        assert session.list_breakpoints() == {str(project / "app.py"): [3, 5]}
        with patch.object(DebugSession, "_launch") as launch, pytest.raises(RuntimeError, match="read-only"):
            _restore(project)
        launch.assert_not_called()
    assert _restore(project).list_breakpoints() == {str(project / "app.py"): [3]}
    session.add_breakpoints([6])
    assert _restore(project).list_breakpoints() == {str(project / "app.py"): [3, 5, 6]}


@pytest.mark.parametrize("local_app_data", ["", "relative"])
def test_windows_state_directory_never_falls_back_to_cwd(tmp_path, monkeypatch, local_app_data) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", local_app_data)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(tmp_path)
    breakpoint_store.BreakpointConfig(str(root), "example").save({}, {}, None)
    assert (tmp_path / "AppData/Local/py-debug-mcp/breakpoints.sqlite3").is_file()


def test_store_inside_project_is_refused(session: DebugSession, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(breakpoint_store, "_state_directory", lambda: project / "state")
    with pytest.raises(ValueError, match="outside the project"):
        session.save_breakpoint_config("example")
    assert not list(project.iterdir())


def test_only_builtin_types_can_be_saved_before_imports(session, project, dap) -> None:
    session.save_breakpoint_config("example")
    with pytest.raises(ValueError, match="filters="):
        session.set_exception_breakpoints(["raised"], {"myapp.BadInput": "always"})
    with pytest.raises(ValueError, match="deselect_breakpoint_config"):
        session.set_exception_breakpoints([], {"myapp.BadInput": "always"})
    dap.set_exception_breakpoints.assert_not_called()
    session.deselect_breakpoint_config()
    session.set_exception_breakpoints([], {"__main__.BadInput": "always"})
    with pytest.raises(ValueError, match=r"^Only built-in"):
        session.save_breakpoint_config("copy")
    assert breakpoint_store.list_configs(str(project)) == ["example"]


def test_exception_types_survive_line_edits_and_rejected_replacement(session, project, dap) -> None:
    session.set_exception_breakpoints(["uncaught"])
    session.save_breakpoint_config("example")
    selected = {"KeyError": "always", "ValueError": "unhandled"}
    session.set_exception_breakpoints([], selected)
    selected.clear()
    dap.set_exception_breakpoints.side_effect = RuntimeError("rejected")
    with pytest.raises(RuntimeError, match="rejected"):
        session.set_exception_breakpoints([], {"IndexError": "always"})
    session.add_breakpoints([5])
    dap.reset_mock(side_effect=True)
    restored = _restore(project)
    dap.set_exception_breakpoints.assert_called_once_with([], {"KeyError": "always", "ValueError": "unhandled"})
    assert dap.method_calls[-1] == call.configuration_done()
    restored.set_exception_breakpoints(["raised"])
    review = breakpoint_store.BreakpointConfig(str(project), "example").inspect()
    assert review["exception_filters"] == ["raised"]
    assert review["exception_types"] == {}
