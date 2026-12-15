"""Unit tests for LaunchConfig and resolve_launch_config.

Covers the generalized-launch surface: LaunchConfig validation, the
pytest shorthand factory, build_argv() / build_target_argv()
output for module and script modes, and the dispatch logic that maps
SessionManager.create_session kwargs to a LaunchConfig.
"""

import os
from pathlib import Path

import debugpy  # noqa: T100 - compare the launched debugger with the installed package
import pytest

from py_debug_mcp.launch_config import LaunchConfig
from py_debug_mcp.server.session_manager import resolve_launch_config


# ---------------------------------------------------------------------------
# LaunchConfig validation
# ---------------------------------------------------------------------------


class TestLaunchConfigValidation:
    def test_requires_one_of_module_or_script(self) -> None:
        with pytest.raises(ValueError, match="neither was provided"):
            LaunchConfig(primary_file="/tmp/x.py")

    def test_rejects_both_module_and_script(self) -> None:
        with pytest.raises(ValueError, match="not both"):
            LaunchConfig(module="pytest", script="/tmp/x.py", primary_file="/tmp/x.py")

    def test_rejects_empty_module_alongside_script(self) -> None:
        """An empty `module` is still a selector: it must not pass validation
        and then win over `script` when the argv is built.
        """
        with pytest.raises(ValueError, match="not both"):
            LaunchConfig(module="", script="/tmp/x.py")

    @pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
    def test_rejects_blank_module(self, blank: str) -> None:
        with pytest.raises(ValueError, match="`module` must not be empty or blank"):
            LaunchConfig(module=blank, primary_file="/tmp/x.py")

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_rejects_blank_script(self, blank: str) -> None:
        with pytest.raises(ValueError, match="`script` must not be empty or blank"):
            LaunchConfig(script=blank)

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_rejects_blank_primary_file(self, blank: str, tmp_path) -> None:
        """A blank primary file used to resolve to the working directory itself."""
        with pytest.raises(ValueError, match="`primary_file` must not be empty or blank"):
            LaunchConfig(module="pytest", primary_file=blank, cwd=str(tmp_path))

    @pytest.mark.parametrize("blank", ["", "  "])
    def test_rejects_blank_cwd(self, blank: str) -> None:
        with pytest.raises(ValueError, match="`cwd` must not be empty or blank"):
            LaunchConfig(script="/tmp/x.py", cwd=blank)

    def test_rejects_blank_python_executable(self) -> None:
        with pytest.raises(ValueError, match="`python_executable` must not be empty or blank"):
            LaunchConfig(script="/tmp/x.py", python_executable="")

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_pytest_shorthand_rejects_blank_test_file(self, blank: str, tmp_path) -> None:
        """A blank test file used to run pytest on the whole working directory."""
        with pytest.raises(ValueError, match="`test_file` must not be empty or blank"):
            LaunchConfig.for_pytest(test_file=blank, cwd=str(tmp_path))

    def test_module_mode_requires_primary_file(self) -> None:
        with pytest.raises(ValueError, match="primary_file"):
            LaunchConfig(module="pytest")

    def test_script_mode_defaults_primary_file_to_script(self, tmp_path: Path) -> None:
        script = str(tmp_path / "myscript.py")
        cfg = LaunchConfig(script=script)
        assert cfg.primary_file == script

    def test_primary_file_is_made_absolute(self) -> None:
        cfg = LaunchConfig(module="pytest", primary_file="rel/path.py")
        assert cfg.primary_file == str(Path.cwd() / "rel" / "path.py")

    def test_relative_script_resolved_against_cwd(self, tmp_path: Path) -> None:
        """When *cwd* is set, a relative *script* must resolve against it,
        not against the server's own working directory.  Otherwise debugpy
        loads ``/cwd/myscript.py`` while the breakpoint table is keyed
        on ``/server-cwd/myscript.py`` — silent breakpoint mis-binding.
        """
        cfg = LaunchConfig(script="myscript.py", cwd=str(tmp_path))
        assert cfg.script == str(tmp_path / "myscript.py")
        assert cfg.primary_file == str(tmp_path / "myscript.py")

    def test_relative_primary_file_resolved_against_cwd(self, tmp_path: Path) -> None:
        cfg = LaunchConfig(
            module="pytest",
            primary_file="tests/test_x.py",
            cwd=str(tmp_path),
        )
        assert cfg.primary_file == str(tmp_path / "tests" / "test_x.py")

    def test_absolute_paths_unaffected_by_cwd(self, tmp_path: Path) -> None:
        work = tmp_path / "work"
        work.mkdir()
        script = str(tmp_path / "path.py")
        cfg = LaunchConfig(script=script, cwd=str(work))
        assert cfg.script == script
        assert cfg.primary_file == script

    def test_absolute_paths_are_normalized(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        # Path would remove the "." before LaunchConfig gets to see it.
        cfg = LaunchConfig(script=str(project / ".." / "project" / "app.py"), primary_file=os.path.join(project, ".", "app.py"))
        assert cfg.script == str(project / "app.py")
        assert cfg.primary_file == str(project / "app.py")

    def test_pytest_factory_normalizes_absolute_test_file(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        cfg = LaunchConfig.for_pytest(test_file=str(project / ".." / "project" / "tests" / "test_x.py"))
        expected = str(project / "tests" / "test_x.py")
        assert cfg.primary_file == expected
        assert cfg.args[-1] == expected


# ---------------------------------------------------------------------------
# LaunchConfig.build_argv
# ---------------------------------------------------------------------------


DEBUGGER = str(Path(debugpy.__file__).parent)


class TestBuildArgv:
    def test_pytest_mode_argv_layout(self, tmp_path: Path) -> None:
        """The pytest factory produces the expected debugpy argv layout."""
        test_file = str(tmp_path / "tests" / "test_x.py")
        cfg = LaunchConfig.for_pytest(
            test_file=test_file,
            pytest_args=["-s", "--headed"],
            cwd=str(tmp_path),
        )
        argv = cfg.build_argv(dap_host="127.0.0.1", dap_port=5678)
        assert argv == [
            "uv",
            "run",
            "--isolated",
            "--",
            "python",
            DEBUGGER,
            "--listen",
            "127.0.0.1:5678",
            "--wait-for-client",
            "--configure-subProcess",
            "False",
            "-m",
            "pytest",
            "-s",
            "--headed",
            test_file,
        ]

    def test_pytest_mode_relative_test_file_uses_resolved_primary_file(self, tmp_path) -> None:
        """The pytest argv receives an absolute test file."""
        cfg = LaunchConfig.for_pytest(
            test_file="tests/test_x.py",
            pytest_args=["-s"],
            cwd=str(tmp_path),
        )

        expected_primary_file = str(tmp_path / "tests" / "test_x.py")
        assert cfg.primary_file == expected_primary_file
        assert cfg.args == ["-s", expected_primary_file]

    def test_module_mode_argv(self, tmp_path: Path) -> None:
        cfg = LaunchConfig(
            module="myapp",
            primary_file="/tmp/myapp/handler.py",
            args=["--port", "8080"],
            cwd=str(tmp_path),
        )
        argv = cfg.build_argv(dap_host="127.0.0.1", dap_port=5000)
        assert argv == [
            "uv",
            "run",
            "--isolated",
            "--",
            "python",
            DEBUGGER,
            "--listen",
            "127.0.0.1:5000",
            "--wait-for-client",
            "--configure-subProcess",
            "False",
            "-m",
            "myapp",
            "--port",
            "8080",
        ]

    def test_script_mode_argv(self, tmp_path: Path) -> None:
        script = str(tmp_path / "src" / "myscript.py")
        cfg = LaunchConfig(
            script=script,
            args=["--flag", "value"],
            cwd=str(tmp_path),
        )
        argv = cfg.build_argv(dap_host="127.0.0.1", dap_port=6000)
        assert argv == [
            "uv",
            "run",
            "--isolated",
            "--",
            "python",
            DEBUGGER,
            "--listen",
            "127.0.0.1:6000",
            "--wait-for-client",
            "--configure-subProcess",
            "False",
            script,
            "--flag",
            "value",
        ]

    def test_custom_runner_excludes_uv_separator(self) -> None:
        """A non-uv runner should not get a stray ``--`` injected."""
        cfg = LaunchConfig(
            script="/tmp/myscript.py",
            runner=["my-wrapper"],
        )
        argv = cfg.build_argv(dap_host="127.0.0.1", dap_port=7000)
        # First three tokens: the wrapper, then directly into the python
        # invocation — no ``--`` token in between.
        assert argv[:3] == ["my-wrapper", "python", "-m"]
        assert "--" not in argv

    def test_empty_runner_invokes_python_executable_directly(self) -> None:
        """``runner=[]`` should produce a command that starts with python_executable."""
        cfg = LaunchConfig(
            script="/tmp/myscript.py",
            runner=[],
            python_executable="python3.12",
        )
        argv = cfg.build_argv(dap_host="127.0.0.1", dap_port=7100)
        assert argv[:3] == ["python3.12", DEBUGGER, "--listen"]
        assert "--" not in argv

    def test_explicit_interpreter_bypasses_uv(self) -> None:
        cfg = LaunchConfig(script="/tmp/x.py", python_executable="/opt/my project/bin/python")
        argv = cfg.build_argv(dap_host="127.0.0.1", dap_port=5556)
        assert argv[:3] == ["/opt/my project/bin/python", DEBUGGER, "--listen"]

    def test_custom_runner_uses_its_own_debugpy(self) -> None:
        cfg = LaunchConfig(script="/tmp/x.py", runner=["wrapper", "--"], python_executable="python3.12")
        argv = cfg.build_argv(dap_host="127.0.0.1", dap_port=5555)
        assert argv[:6] == ["wrapper", "--", "python3.12", "-m", "debugpy", "--listen"]
        assert cfg.build_target_argv(dap_host="127.0.0.1", dap_port=5555) == argv[2:]


# ---------------------------------------------------------------------------
# resolve_launch_config
# ---------------------------------------------------------------------------


class TestResolveLaunchConfig:
    def test_test_file_only_defaults_to_pytest(self) -> None:
        cfg = resolve_launch_config(
            test_file="/tmp/test.py",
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
            config=None,
        )
        assert cfg.module == "pytest"
        assert cfg.primary_file is not None
        assert cfg.primary_file.endswith("test.py")
        # pytest factory appends test_file to args
        assert cfg.args[-1].endswith("test.py")

    def test_pytest_args_passes_through(self) -> None:
        cfg = resolve_launch_config(
            test_file="/tmp/test.py",
            pytest_args=["-s"],
            primary_file=None,
            module=None,
            script=None,
            args=None,
            cwd=None,
            runner=None,
            env=None,
            env_file=None,
            python_executable=None,
            config=None,
        )
        assert cfg.module == "pytest"
        assert "-s" in cfg.args

    def test_primary_file_requires_explicit_module_or_script(self) -> None:
        with pytest.raises(ValueError, match=r"primary_file.*requires explicit"):
            resolve_launch_config(
                test_file="/tmp/test.py",
                pytest_args=None,
                primary_file="/tmp/other.py",
                module=None,
                script=None,
                args=None,
                cwd=None,
                runner=None,
                env=None,
                env_file=None,
                python_executable=None,
                config=None,
            )

    def test_general_script_mode(self, tmp_path: Path) -> None:
        script = str(tmp_path / "src" / "myscript.py")
        cfg = resolve_launch_config(
            test_file=None,
            pytest_args=None,
            primary_file=None,
            module=None,
            script=script,
            args=["--flag"],
            cwd=str(tmp_path),
            runner=None,
            env=None,
            env_file=None,
            python_executable=None,
            config=None,
        )
        assert cfg.script == script
        assert cfg.module is None
        assert cfg.args == ["--flag"]
        assert cfg.cwd == str(tmp_path)

    def test_general_module_mode(self) -> None:
        cfg = resolve_launch_config(
            test_file=None,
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
            config=None,
        )
        assert cfg.module == "myapp"
        assert cfg.env == {"DEBUG": "1"}

    def test_pytest_args_with_module_is_error(self) -> None:
        with pytest.raises(ValueError, match="cannot be combined with"):
            resolve_launch_config(
                test_file=None,
                pytest_args=["-s"],
                primary_file=None,
                module="myapp",
                script=None,
                args=None,
                cwd=None,
                runner=None,
                env=None,
                env_file=None,
                python_executable=None,
                config=None,
            )

    def test_config_with_other_kwargs_is_error(self) -> None:
        cfg_in = LaunchConfig(script="/tmp/x.py")
        with pytest.raises(ValueError, match="cannot combine `config`"):
            resolve_launch_config(
                test_file="/tmp/x.py",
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
                config=cfg_in,
            )

    def test_no_module_no_script_no_test_file_is_error(self) -> None:
        with pytest.raises(ValueError, match="must provide one of"):
            resolve_launch_config(
                test_file=None,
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
                config=None,
            )

    def test_test_file_with_module_uses_test_file_as_primary_fallback(self) -> None:
        """When module is set but primary_file isn't, test_file fills in."""
        cfg = resolve_launch_config(
            test_file="/tmp/test.py",
            pytest_args=None,
            primary_file=None,
            module="myapp",
            script=None,
            args=None,
            cwd=None,
            runner=None,
            env=None,
            env_file=None,
            python_executable=None,
            config=None,
        )
        assert cfg.module == "myapp"
        assert cfg.primary_file is not None
        assert cfg.primary_file.endswith("test.py")

    def test_test_file_with_script_is_error(self) -> None:
        """Mixing `test_file` with `script` is rejected — silent
        target/breakpoint divergence is exactly the bug we want to prevent.
        """
        with pytest.raises(ValueError, match="cannot combine `test_file` with `script`"):
            resolve_launch_config(
                test_file="/tmp/test.py",
                pytest_args=None,
                primary_file=None,
                module=None,
                script="/tmp/script.py",
                args=None,
                cwd=None,
                runner=None,
                env=None,
                env_file=None,
                python_executable=None,
                config=None,
            )

    def test_args_with_default_pytest_path_is_error(self) -> None:
        """Passing `args` without `module`/`script` is rejected — the
        default-to-pytest path uses `pytest_args` instead, and
        silently appending `args` to a pytest invocation would surprise
        callers (it'd land *after* the test file in argv).
        """
        with pytest.raises(ValueError, match="`args` requires explicit `module` or `script`"):
            resolve_launch_config(
                test_file="/tmp/test.py",
                pytest_args=None,
                primary_file=None,
                module=None,
                script=None,
                args=["--extra"],
                cwd=None,
                runner=None,
                env=None,
                env_file=None,
                python_executable=None,
                config=None,
            )


# ---------------------------------------------------------------------------
# env_file
# ---------------------------------------------------------------------------


class TestEnvFile:
    def test_env_file_loads_into_launch_config_env(self, tmp_path) -> None:
        env_path = tmp_path / "test.env"
        env_path.write_text("FOO=bar\nBAZ=qux\n")
        cfg = resolve_launch_config(
            test_file=None,
            pytest_args=None,
            primary_file=None,
            module=None,
            script="/tmp/x.py",
            args=None,
            cwd=None,
            runner=None,
            env=None,
            env_file=str(env_path),
            python_executable=None,
            config=None,
        )
        assert cfg.env == {"FOO": "bar", "BAZ": "qux"}

    def test_explicit_env_overrides_env_file_entries(self, tmp_path) -> None:
        env_path = tmp_path / "base.env"
        env_path.write_text("FOO=from_file\nBAZ=keep_me\n")
        cfg = resolve_launch_config(
            test_file=None,
            pytest_args=None,
            primary_file=None,
            module=None,
            script="/tmp/x.py",
            args=None,
            cwd=None,
            runner=None,
            env={"FOO": "from_kwarg"},
            env_file=str(env_path),
            python_executable=None,
            config=None,
        )
        # env wins on conflict; non-conflicting file entries pass through.
        assert cfg.env == {"FOO": "from_kwarg", "BAZ": "keep_me"}

    def test_missing_env_file_raises(self) -> None:
        with pytest.raises(FileNotFoundError, match="env_file does not exist"):
            resolve_launch_config(
                test_file=None,
                pytest_args=None,
                primary_file=None,
                module=None,
                script="/tmp/x.py",
                args=None,
                cwd=None,
                runner=None,
                env=None,
                env_file="/no/such/path.env",
                python_executable=None,
                config=None,
            )

    def test_env_file_works_with_pytest_shorthand(self, tmp_path) -> None:
        env_path = tmp_path / "p.env"
        env_path.write_text("PYTEST_VAR=1\n")
        cfg = resolve_launch_config(
            test_file="/tmp/test_x.py",
            pytest_args=None,
            primary_file=None,
            module=None,
            script=None,
            args=None,
            cwd=None,
            runner=None,
            env=None,
            env_file=str(env_path),
            python_executable=None,
            config=None,
        )
        assert cfg.module == "pytest"
        assert cfg.env == {"PYTEST_VAR": "1"}

    def test_env_file_with_config_is_error(self, tmp_path) -> None:
        env_path = tmp_path / "x.env"
        env_path.write_text("A=1\n")
        cfg_in = LaunchConfig(script="/tmp/x.py")
        with pytest.raises(ValueError, match="cannot combine `config`"):
            resolve_launch_config(
                test_file=None,
                pytest_args=None,
                primary_file=None,
                module=None,
                script=None,
                args=None,
                cwd=None,
                runner=None,
                env=None,
                env_file=str(env_path),
                python_executable=None,
                config=cfg_in,
            )

    def test_env_file_blank_value_dropped(self, tmp_path) -> None:
        """``KEY=`` lines have no value and shouldn't shadow inherited env."""
        env_path = tmp_path / "blank.env"
        env_path.write_text("KEEP=yes\nDROPME=\n")
        cfg = resolve_launch_config(
            test_file=None,
            pytest_args=None,
            primary_file=None,
            module=None,
            script="/tmp/x.py",
            args=None,
            cwd=None,
            runner=None,
            env=None,
            env_file=str(env_path),
            python_executable=None,
            config=None,
        )
        assert cfg.env == {"KEEP": "yes"}

    def test_relative_env_file_is_taken_from_the_session_cwd(self, tmp_path, monkeypatch) -> None:
        """The server's own working directory must not decide which file is loaded."""
        project = tmp_path / "project"
        server_cwd = tmp_path / "server"
        project.mkdir()
        server_cwd.mkdir()
        (project / ".env").write_text("FROM=project\n")
        (server_cwd / ".env").write_text("FROM=server\n")
        monkeypatch.chdir(server_cwd)
        cfg = resolve_launch_config(
            test_file=None,
            pytest_args=None,
            primary_file=None,
            module=None,
            script="app.py",
            args=None,
            cwd=str(project),
            runner=None,
            env=None,
            env_file=".env",
            python_executable=None,
            config=None,
        )
        assert cfg.env == {"FROM": "project"}

    def test_relative_env_file_without_cwd_is_taken_from_the_server_cwd(self, tmp_path, monkeypatch) -> None:
        (tmp_path / "dev.env").write_text("FROM=here\n")
        monkeypatch.chdir(tmp_path)
        cfg = resolve_launch_config(
            test_file=None,
            pytest_args=None,
            primary_file=None,
            module=None,
            script="app.py",
            args=None,
            cwd=None,
            runner=None,
            env=None,
            env_file="dev.env",
            python_executable=None,
            config=None,
        )
        assert cfg.env == {"FROM": "here"}


class TestBlankCreateSessionArguments:
    """`create_session` names the blank argument before anything is launched."""

    @pytest.mark.parametrize(
        ("name", "others"),
        [
            ("test_file", {}),
            ("primary_file", {"module": "pytest"}),
            ("module", {"primary_file": "/tmp/x.py"}),
            ("script", {}),
            ("python_executable", {"script": "/tmp/x.py"}),
            ("cwd", {"script": "/tmp/x.py"}),
            ("env_file", {"script": "/tmp/x.py"}),
        ],
    )
    @pytest.mark.parametrize("blank", ["", "  "])
    def test_blank_argument_is_rejected_by_name(self, name: str, others: dict[str, str], blank: str) -> None:
        kwargs: dict[str, str | None] = dict.fromkeys(("test_file", "primary_file", "module", "script", "python_executable", "cwd", "env_file"))
        kwargs.update(others)
        kwargs[name] = blank
        with pytest.raises(ValueError, match=f"create_session: `{name}` must not be empty or blank"):
            resolve_launch_config(pytest_args=None, args=None, runner=None, env=None, config=None, **kwargs)  # type: ignore[arg-type]
