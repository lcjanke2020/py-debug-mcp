"""Project-scoped breakpoint requests. Nothing here needs a running debugger."""

import json
import keyword
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, Self, TYPE_CHECKING
from uuid import uuid4

from pydantic import AfterValidator, BaseModel, Field, model_validator, ValidationError

from py_debug_mcp.dap_client import ExceptionTypes, validate_exception_types
from py_debug_mcp.server.project_identity import directory_id

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

type RequestedLines = dict[str, list[int]]
type BreakpointOptions = dict[str, dict[int, dict[str, str]]]


def validate_function_names(names: list[str]) -> list[str]:
    if any(not name.isidentifier() or keyword.iskeyword(name) for name in names):
        raise ValueError("Use bare Python function names, without a module, class or parentheses.")
    if len(set(names)) != len(names):
        raise ValueError("Specify each function name only once.")
    return names


def check_saved_exception_types(filters: list[str] | None, exception_types: ExceptionTypes) -> None:
    validate_exception_types(filters, exception_types)
    # At configurationDone the target's imports and even its sys.path
    # may not exist yet. debugpy can silently drop unresolved names.
    if any("." in name.removeprefix("builtins.") for name in exception_types):
        raise ValueError(
            "Only built-in exception types can be restored before startup. "
            "Clear application exceptions before saving, or call deselect_breakpoint_config before setting them.",
        )


class LoadedBreakpoints(NamedTuple):
    lines: RequestedLines
    options: BreakpointOptions
    exception_filters: list[str] | None
    function_names: list[str]
    exception_types: ExceptionTypes


class _Settings(BaseModel, extra="forbid"):
    # A legacy device/inode pair is readable but cannot authorize a launch.
    directory_id: str | tuple[int, int] | None
    # Keep only requested lines and the options supported by add_breakpoints.
    # A plain breakpoint has an empty options dict. Never persist DAP answers.
    files: dict[str, dict[int, dict[Literal["condition", "hitCondition", "logMessage"], str]]]
    exception_filters: list[str] | None
    function_names: Annotated[list[str], AfterValidator(validate_function_names)] = Field(default_factory=list)
    exception_types: ExceptionTypes = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_exceptions(self) -> Self:
        check_saved_exception_types(self.exception_filters, self.exception_types)
        return self


def _state_directory() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", ""))
        if not base.is_absolute():
            base = Path.home() / "AppData/Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", ""))
        if not base.is_absolute():
            base = Path.home() / ".local/state"
    return base / "py-debug-mcp"


def _project(cwd: str | None) -> Path:
    if not cwd or not cwd.strip():
        raise ValueError("Saved breakpoints require an explicit project cwd")
    return Path(cwd).resolve()


def _check_name(name: str) -> None:
    if not name.strip():
        raise ValueError("Breakpoint configuration name must not be blank")


@contextmanager
def _database(project: Path, *, mode: Literal["ro", "rw", "rwc"]) -> Iterator[sqlite3.Connection | None]:
    """One short transaction per operation, never across a DAP request."""
    directory = _state_directory()
    path = directory / "breakpoints.sqlite3"
    try:
        if directory.resolve().is_relative_to(project) or directory.is_symlink() or path.is_symlink():
            raise ValueError("Breakpoint storage needs a private directory outside the project")
        if mode == "rwc":
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            # Discovery, updates and deletion must never initialize the store.
            try:
                path.stat()
            except FileNotFoundError:
                yield None
                return
        if os.name == "posix" and (directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077):
            raise ValueError(f"Breakpoint storage directory must be private to the current user (0700): {directory}")
        if mode == "rwc" and not path.exists():
            path.touch(mode=0o600)
        with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=2)) as db, db:
            if mode == "rwc":
                db.execute("""CREATE TABLE IF NOT EXISTS configurations (
                    project TEXT NOT NULL, name TEXT NOT NULL,
                    revision TEXT NOT NULL, settings TEXT NOT NULL,
                    PRIMARY KEY (project, name)
                )""")
            yield db
    except (OSError, sqlite3.Error) as exc:
        raise RuntimeError(f"Cannot access breakpoint storage at {path}: {exc}") from exc


def list_configs(cwd: str) -> list[str]:
    project = _project(cwd)
    with _database(project, mode="ro") as db:
        if db is None:
            return []
        return [row[0] for row in db.execute("SELECT name FROM configurations WHERE project = ? ORDER BY name", (str(project),))]


def delete_config(cwd: str, name: str) -> None:
    project = _project(cwd)
    _check_name(name)
    with _database(project, mode="rw") as db:
        if db is None or not db.execute("DELETE FROM configurations WHERE project = ? AND name = ?", (str(project), name)).rowcount:
            raise ValueError(f"No breakpoint configuration {name!r} in {project}")


class BreakpointConfig:
    """A session's selection. A stale session cannot overwrite or recreate a save."""

    def __init__(self, cwd: str | None, name: str) -> None:
        _check_name(name)
        self.project = _project(cwd)
        assert cwd is not None  # Required by _project.
        self._cwd = cwd
        if not self.project.is_dir():
            raise ValueError("The project cwd must be a directory")
        self.directory_id = directory_id(self.project)
        self.name = name
        self._revision: str | None = None
        # debugpy replaces breakpoints by the original source spelling.
        # Keep that spelling separate from the canonical key used on disk.
        self._sources: dict[str, str] = {}

    def source(self, path: str) -> str:
        """Check each file again on restore in case a link now leads elsewhere."""
        resolved = Path(os.path.realpath(path, strict=os.path.ALLOW_MISSING))
        if not resolved.is_relative_to(self.project):
            raise ValueError(f"Saved breakpoints require source files inside the project {self.project}: {path}")
        target = str(resolved)
        if self._sources.setdefault(path, target) != target:
            raise ValueError(f"Breakpoint path has changed: {path}")
        return target

    def check_paths(self, files: Iterable[str]) -> None:
        """A launch or a pause may have given the project time to change."""
        if _project(self._cwd) != self.project or directory_id(self.project) != self.directory_id:
            raise ValueError("The project directory has been replaced")
        for file in files:
            self.source(file)

    def _read(self) -> tuple[str, _Settings]:
        with _database(self.project, mode="ro") as db:
            row = None
            if db is not None:
                row = db.execute(
                    "SELECT revision, settings FROM configurations WHERE project = ? AND name = ?",
                    (str(self.project), self.name),
                ).fetchone()
        if row is None:
            raise ValueError(f"No breakpoint configuration {self.name!r} in {self.project}")
        try:
            return row[0], _Settings.model_validate_json(row[1])
        except ValidationError:
            raise ValueError(f"Invalid saved breakpoint configuration {self.name!r}") from None

    def _confirmation(self, revision: str, settings: _Settings) -> str:
        # Bind a review to the destination and the exact requests seen by
        # the client, including a delete and re-create under the same name.
        reviewed = [str(self.project), self.directory_id, self.name, revision, settings.model_dump(mode="json", exclude_defaults=True)]
        return sha256(json.dumps(reviewed).encode()).hexdigest()

    def _requires_confirmation(self, settings: _Settings) -> bool:
        return self.directory_id.persistent is None or settings.directory_id != self.directory_id.persistent

    def inspect(self) -> dict[str, Any]:
        """Show the requests without launching Python or evaluating expressions."""
        revision, settings = self._read()
        return {
            **settings.model_dump(mode="json", exclude={"directory_id"}),
            "confirmation_required": self._requires_confirmation(settings),
            "confirmation": self._confirmation(revision, settings),
        }

    def load(
        self,
        *,
        primary_file: str | None = None,
        script: str | None = None,
        confirmation: str | None = None,
    ) -> LoadedBreakpoints:
        revision, settings = self._read()
        if (confirmation is not None or self._requires_confirmation(settings)) and confirmation != self._confirmation(revision, settings):
            raise ValueError(
                "The project directory has changed, its identity is uncertain, or the confirmation is stale. "
                "Review get_breakpoint_config(cwd, name) and only if approved for this project, "
                "retry with breakpoint_confirmation=data.confirmation.",
            )
        lines: RequestedLines = {}
        options: BreakpointOptions = {}
        launch_paths = {self.source(path): path for path in (primary_file, script) if path}
        for relative, requests in settings.files.items():
            target = self.source(str(self.project / relative))
            if relative != str(Path(target).relative_to(self.project)):
                raise ValueError(f"Saved breakpoint path has changed: {relative}")
            file = launch_paths.get(target, os.path.abspath(os.path.join(self._cwd, relative)))
            if self.source(file) != target:
                raise ValueError(f"Saved breakpoint path has changed: {relative}")
            lines[file] = list(requests)
            options[file] = {line: dict[str, str](opts.items()) for line, opts in requests.items() if opts}
        self._revision = revision
        return LoadedBreakpoints(lines, options, settings.exception_filters, settings.function_names, settings.exception_types)

    def save(
        self,
        lines: RequestedLines,
        options: BreakpointOptions,
        exception_filters: list[str] | None,
        *,
        function_names: list[str] | None = None,
        exception_types: ExceptionTypes | None = None,
    ) -> None:
        check_saved_exception_types(exception_filters, exception_types or {})
        self.check_paths(lines)
        files = {}
        for file, requested in lines.items():
            if requested:
                relative = str(Path(self._sources[file]).relative_to(self.project))
                if relative in files:
                    raise ValueError("Multiple breakpoint paths refer to the same source file")
                files[relative] = {line: options.get(file, {}).get(line, {}) for line in requested}
        # Keep plain configurations readable by older servers.
        settings = _Settings(
            directory_id=self.directory_id.persistent,
            files=files,
            exception_filters=exception_filters,
            function_names=function_names or [],
            exception_types=exception_types or {},
        ).model_dump_json(exclude_defaults=True)
        revision = uuid4().hex
        key = (str(self.project), self.name)
        with _database(self.project, mode="rwc" if self._revision is None else "rw") as db:
            if db is None:
                raise ValueError("Breakpoint storage was removed. Save under a new name.")
            if self._revision is None:
                result = db.execute("INSERT OR IGNORE INTO configurations VALUES (?, ?, ?, ?)", (*key, revision, settings))
                if not result.rowcount:
                    raise ValueError(f"Breakpoint configuration {self.name!r} already exists. Choose a new name.")
            else:
                result = db.execute(
                    "UPDATE configurations SET revision = ?, settings = ? WHERE project = ? AND name = ? AND revision = ?",
                    (revision, settings, *key, self._revision),
                )
                if not result.rowcount:
                    raise ValueError(f"Breakpoint configuration {self.name!r} changed or was deleted. Save under a new name.")
        self._revision = revision
