"""Launch configuration for py-debug-mcp debug sessions.

A `LaunchConfig` describes *what* Python program to debug (module vs
script, args, cwd, env) and builds the debugpy command line for it.
Starting and supervising the process is the session manager's job, so
the command-building logic here has no pytest-specific coupling.

The `(test_file, pytest_args)` shorthand is supported via the
`LaunchConfig.for_pytest()` factory, which produces a config that yields
a `-m pytest` target.
"""

import os
from typing import Self

from pydantic import Field, model_validator

from py_debug_mcp.launch_environment import LaunchEnvironment


def _resolve_path(path: str, *, anchor: str) -> str:
    """Return a normalized absolute path, resolving relative paths against *anchor*."""
    return os.path.abspath(path) if os.path.isabs(path) else os.path.abspath(os.path.join(anchor, path))


def _reject_blank(owner: str, name: str, value: str | None) -> None:
    """Raise if *value* was given but is empty or only whitespace.

    A blank string is never a usable module, file or interpreter.  Left
    alone, a blank file path would resolve to the working directory
    itself and a blank module would be launched as ``-m ""``.
    """
    if value is not None and not value.strip():
        raise ValueError(f"{owner}: `{name}` must not be empty or blank")


def resolve_launch_path(path: str, cwd: str | None) -> str:
    """Return *path* as a normalized absolute path for a launch that runs in *cwd*.

    A relative path is taken from *cwd*, the debuggee's working directory.
    When *cwd* is None the debuggee inherits the server's working
    directory, so that is used.  Every path a caller gives for a session
    (script, primary file, breakpoint files, env file) goes through here
    so that they all name the same files the debuggee sees.
    """
    anchor = os.path.abspath(cwd) if cwd is not None else os.getcwd()
    return _resolve_path(path, anchor=anchor)


class LaunchConfig(LaunchEnvironment):
    """Describes how to launch a Python program under debugpy.

    Exactly one of *module* or *script* must be set.

    *primary_file* is the source file the session treats as "the program
    being debugged".  It identifies the initial breakpoint target and is
    preferred when selecting a stack frame in `DebugSession._primary_frame_id`.  In
    script mode it defaults to *script*; in module mode it must be
    provided explicitly (since `python -m foo` may have no obvious
    primary source file).

    The inherited launch environment chooses the interpreter and debugger.
    A custom runner supplies its own options, including any separator.

    Note: in module mode the primary file is **not** auto-appended to
    *args* — callers append it themselves where the runner expects it.
    The `for_pytest()` factory does this for the pytest shorthand.
    """

    module: str | None = None
    script: str | None = None
    primary_file: str | None = None
    args: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _normalize_and_validate(self) -> Self:
        # Compare against None, as `build_argv` does, so that a
        # blank string counts as a selector here too and is rejected below
        # instead of being launched as `-m ""`.
        if self.module is not None and self.script is not None:
            raise ValueError(
                "LaunchConfig: exactly one of `module` or `script` must be set, not both",
            )
        if self.module is None and self.script is None:
            raise ValueError(
                "LaunchConfig: exactly one of `module` or `script` must be set, neither was provided",
            )
        for name in ("module", "script", "primary_file"):
            _reject_blank("LaunchConfig", name, getattr(self, name))
        # Resolve the launch-anchored base directory.  When the caller
        # specifies *cwd*, relative *script* and *primary_file* paths
        # must be resolved against that *cwd* — not the server's own
        # working directory — so debugpy reports the same absolute path
        # that the breakpoint table is keyed on.
        if self.script is not None:
            self.script = resolve_launch_path(self.script, self.cwd)
        if self.primary_file is None and self.script is not None:
            self.primary_file = self.script
        if self.primary_file is None:
            raise ValueError(
                "LaunchConfig: `primary_file` is required in module mode "
                "(it identifies the source file used for breakpoint targeting "
                "and stack-frame selection).",
            )
        self.primary_file = resolve_launch_path(self.primary_file, self.cwd)
        return self

    @classmethod
    def for_pytest(
        cls,
        test_file: str,
        pytest_args: list[str] | None = None,
        *,
        cwd: str | None = None,
        runner: list[str] | None = None,
        env: dict[str, str] | None = None,
        python_executable: str | None = None,
    ) -> LaunchConfig:
        """Factory for a pytest LaunchConfig.

        Maps the `(test_file, pytest_args)` calling convention to a
        `LaunchConfig` whose `build_argv()` produces::

            ... -m pytest *pytest_args test_file
        """
        _reject_blank("LaunchConfig", "test_file", test_file)
        primary_file = resolve_launch_path(test_file, cwd)
        merged_args: list[str] = [*(pytest_args or []), primary_file]
        return cls(
            module="pytest",
            primary_file=primary_file,
            args=merged_args,
            cwd=cwd,
            runner=runner,
            env=dict(env) if env is not None else {},
            python_executable=python_executable,
        )

    def build_argv(self, *, dap_host: str, dap_port: int) -> list[str]:
        """Construct the full command for a debug session."""
        return [*self.python_argv(), *self._debugger_args(dap_host=dap_host, dap_port=dap_port)]

    def build_target_argv(self, *, dap_host: str, dap_port: int) -> list[str]:
        """Return only the Python invocation, without the runner and its options."""
        return [self.python_argv()[-1], *self._debugger_args(dap_host=dap_host, dap_port=dap_port)]

    def _debugger_args(self, *, dap_host: str, dap_port: int) -> list[str]:
        """Options and target to pass to either debugpy entry point."""
        prefix = [
            *self.debugger_argv(),
            "--listen",
            f"{dap_host}:{dap_port}",
            "--wait-for-client",
            # By default debugpy also loads itself into every Python process
            # that the debuggee starts, and each of those waits for a debug
            # connection of its own.  This client holds one connection, so
            # such a child would never run.  Child processes run without
            # the debugger.
            "--configure-subProcess",
            "False",
        ]
        if self.module is not None:
            return [*prefix, "-m", self.module, *self.args]
        # script mode — guaranteed by the model validator
        assert self.script is not None
        return [*prefix, self.script, *self.args]
