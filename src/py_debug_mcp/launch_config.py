"""Launch configuration for py-debug-mcp debug sessions.

A `LaunchConfig` describes *what* Python program to debug (module vs
script, args, cwd, env) and builds the debugpy command line for it.
Starting and supervising the process is the session manager's job, so
the command-building logic here has no pytest-specific coupling.

The `(test_file, pytest_args)` shorthand is supported via the
`LaunchConfig.for_pytest()` factory, which produces a config that yields
a standard `python -m debugpy ... -m pytest` argv.
"""

import os
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


def _default_runner() -> list[str]:
    """Default subprocess runner.

    The trailing ``"--"`` is `uv`'s "end of `uv` options" separator; it
    is part of the *runner* contract (not part of the python invocation)
    so that callers using a different runner (e.g. a wrapper script)
    don't get a stray ``--`` injected into their command line.

    To bypass uv entirely, pass ``runner=[]`` (and optionally point
    *python_executable* at the interpreter you want — e.g.
    ``"/path/to/.venv/bin/python"`` or ``"python3.12"``).
    """
    return ["uv", "run", "--"]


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


class LaunchConfig(BaseModel):
    """Describes how to launch a Python program under debugpy.

    Exactly one of *module* or *script* must be set.

    *primary_file* is the source file the session treats as "the program
    being debugged".  It identifies the initial breakpoint target and is
    preferred when selecting a stack frame in `DebugSession._primary_frame_id`.  In
    script mode it defaults to *script*; in module mode it must be
    provided explicitly (since `python -m foo` may have no obvious
    primary source file).

    *runner* is the prefix command used to wrap the python invocation
    (default: ``["uv", "run", "--"]``).  Pass ``runner=[]`` to skip the
    prefix entirely and invoke *python_executable* directly.

    *python_executable* is the interpreter token used to invoke debugpy
    (default: ``"python"`` — looked up on PATH inside the runner's
    environment).  Set this to a venv-anchored path (e.g.
    ``"/path/to/.venv/bin/python"``) or a versioned name (e.g.
    ``"python3.12"``) when bypassing uv.

    The full argv is built by `build_argv(dap_host, dap_port)`:

    - module mode::

        [*runner, python_executable, "-m", "debugpy", "--listen",
         host:port, "--wait-for-client", "--configure-subProcess", "False",
         "-m", module, *args]

    - script mode::

        [*runner, python_executable, "-m", "debugpy", "--listen",
         host:port, "--wait-for-client", "--configure-subProcess", "False",
         script, *args]

    Note: in module mode the primary file is **not** auto-appended to
    *args* — callers append it themselves where the runner expects it.
    The `for_pytest()` factory does this for the pytest shorthand.
    """

    model_config = ConfigDict(extra="forbid")

    module: str | None = None
    script: str | None = None
    primary_file: str | None = None
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    runner: list[str] = Field(default_factory=_default_runner)
    env: dict[str, str] = Field(default_factory=dict)
    python_executable: str = "python"

    @model_validator(mode="after")
    def _normalize_and_validate(self) -> Self:
        # Compare against None, as `build_target_argv` does, so that a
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
        for name in ("module", "script", "primary_file", "python_executable", "cwd"):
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
            runner=list(runner) if runner is not None else _default_runner(),
            env=dict(env) if env is not None else {},
            python_executable=python_executable if python_executable is not None else "python",
        )

    def build_argv(self, *, dap_host: str, dap_port: int) -> list[str]:
        """Construct the full subprocess argv (runner + python + debugpy + target)."""
        return [*self.runner, *self.build_target_argv(dap_host=dap_host, dap_port=dap_port)]

    def build_target_argv(self, *, dap_host: str, dap_port: int) -> list[str]:
        """Construct the post-runner argv (``python -m debugpy ... target``).

        Returned separately from `build_argv()` so the caller can resolve
        the runner binary to an absolute path independently and then
        prepend it.

        Note: this method does **not** include any runner-end separator
        (e.g. uv's ``--``).  Such separators belong in `runner` itself
        (the default `runner` is ``["uv", "run", "--"]`` for that
        reason); callers using a different runner won't get a stray
        ``--`` injected into their command.
        """
        prefix: list[str] = [
            self.python_executable,
            "-m",
            "debugpy",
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
