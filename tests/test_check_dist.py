"""Unit tests for scripts/check_dist.py, the release-artifact content check.

The archives are built by hand in a temporary directory and the git
queries are replaced, so these tests need neither a build nor a repository.
"""

import importlib.util
import io
import tarfile
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest


if TYPE_CHECKING:
    from types import ModuleType

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_dist.py"

# Repository path -> committed content.
COMMITTED = {
    ".github/workflows/ci.yml": b"on: push\n",
    ".gitignore": b"dist/\n",
    "LICENSE": b"license text\n",
    "README.md": b"# readme\n",
    "pyproject.toml": b"[project]\n",
    "src/py_debug_mcp/__init__.py": b"",
    "src/py_debug_mcp/entry.py": b"def main(): ...\n",
    "tests/test_service.py": b"def test_x(): ...\n",
}
# The committed pyproject.toml, parsed.  The sdist is limited to two directories.
PROJECT = {
    "project": {
        "name": "py-debug-mcp",
        "version": "0.1.0",
        "readme": "README.md",
        "license-files": ["LICENSE"],
        "scripts": {"py-debug-mcp": "py_debug_mcp.entry:main"},
    },
    "tool": {"hatch": {"build": {"targets": {"sdist": {"only-include": ["src", "tests"]}}}}},
}
# Committed files that the build leaves out of the sdist.
NOT_IN_SDIST = {".github/workflows/ci.yml"}
METADATA = b"Name: py-debug-mcp\nVersion: 0.1.0\n"
SDIST = "py_debug_mcp-0.1.0.tar.gz"
WHEEL = "py_debug_mcp-0.1.0-py3-none-any.whl"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_dist", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_dist = _load_script()


def _object_ids() -> dict[str, str]:
    return {path: check_dist.blob_id(data, "0" * 40) for path, data in COMMITTED.items()}


def _sdist_files(**changes: bytes) -> dict[str, bytes]:
    """Members of a correct sdist (repository path -> content), with *changes* applied."""
    packaged = {path: data for path, data in COMMITTED.items() if path not in NOT_IN_SDIST}
    return {**packaged, "PKG-INFO": METADATA, **changes}


def _sdist_members(files: dict[str, bytes] | None = None) -> dict[str, bytes | None]:
    """Member name -> content, as `check_dist.sdist_members` reads an sdist."""
    return {f"py_debug_mcp-0.1.0/{name}": data for name, data in (files if files is not None else _sdist_files()).items()}


def _without(files: dict[str, bytes], *names: str) -> dict[str, bytes]:
    return {name: data for name, data in files.items() if name not in names}


def _sdist_required() -> set[str]:
    return check_dist.sdist_required(PROJECT, _object_ids())


def _wheel_required() -> set[str]:
    return check_dist.wheel_required(PROJECT, _object_ids())


def _wheel_files(**changes: bytes) -> dict[str, bytes]:
    """Members of a correct wheel (member name -> content), with *changes* applied."""
    return {
        "py_debug_mcp/__init__.py": COMMITTED["src/py_debug_mcp/__init__.py"],
        "py_debug_mcp/entry.py": COMMITTED["src/py_debug_mcp/entry.py"],
        "py_debug_mcp-0.1.0.dist-info/METADATA": METADATA,
        "py_debug_mcp-0.1.0.dist-info/WHEEL": b"Wheel-Version: 1.0\n",
        "py_debug_mcp-0.1.0.dist-info/entry_points.txt": b"[console_scripts]\n",
        "py_debug_mcp-0.1.0.dist-info/licenses/LICENSE": COMMITTED["LICENSE"],
        "py_debug_mcp-0.1.0.dist-info/RECORD": b"",
        **changes,
    }


def _write_sdist(path: Path, files: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(f"py_debug_mcp-0.1.0/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


def _write_wheel(path: Path, files: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as wheel:
        for name, data in files.items():
            wheel.writestr(name, data)


def _write_pair(directory: Path, sdist: dict[str, bytes] | None = None, wheel: dict[str, bytes] | None = None) -> None:
    _write_sdist(directory / SDIST, sdist if sdist is not None else _sdist_files())
    _write_wheel(directory / WHEEL, wheel if wheel is not None else _wheel_files())


@pytest.fixture
def clean_repo(monkeypatch) -> None:
    """Stand in for a repository whose HEAD holds COMMITTED and that has no local changes."""
    monkeypatch.setattr(check_dist, "committed_files", lambda _repo: _object_ids())
    monkeypatch.setattr(check_dist, "uncommitted_changes", lambda _repo: [])
    monkeypatch.setattr(check_dist, "committed_project", lambda _repo: PROJECT)


class TestBlobId:
    def test_matches_git_for_sha1_and_sha256_repositories(self) -> None:
        # `printf 'hello\n' | git hash-object --stdin`, for each object format.
        assert check_dist.blob_id(b"hello\n", "0" * 40) == "ce013625030ba8dba906f756967f9e9ca394464a"
        assert len(check_dist.blob_id(b"hello\n", "0" * 64)) == 64


class TestRequiredMembers:
    def test_archive_prefix_uses_the_normalized_name_and_the_version(self) -> None:
        assert check_dist.archive_prefix({"project": {"name": "My.Tool-Kit", "version": "2.0"}}) == "my_tool_kit-2.0"

    def test_sdist_needs_the_included_paths_the_project_files_and_its_metadata(self) -> None:
        assert _sdist_required() == {
            "py_debug_mcp-0.1.0/.gitignore",
            "py_debug_mcp-0.1.0/LICENSE",
            "py_debug_mcp-0.1.0/PKG-INFO",
            "py_debug_mcp-0.1.0/README.md",
            "py_debug_mcp-0.1.0/pyproject.toml",
            "py_debug_mcp-0.1.0/src/py_debug_mcp/__init__.py",
            "py_debug_mcp-0.1.0/src/py_debug_mcp/entry.py",
            "py_debug_mcp-0.1.0/tests/test_service.py",
        }

    def test_sdist_needs_the_files_the_build_adds_only_when_they_are_committed(self) -> None:
        """The build adds its own configuration and the ignore file to every sdist, if they exist."""
        committed = {**_object_ids(), "hatch_build.py": "0" * 40}

        required = check_dist.sdist_required(PROJECT, committed)

        assert "py_debug_mcp-0.1.0/hatch_build.py" in required
        assert "py_debug_mcp-0.1.0/hatch.toml" not in required
        assert "py_debug_mcp-0.1.0/.hgignore" not in required

    def test_sdist_without_only_include_needs_every_committed_file(self) -> None:
        project = {"project": PROJECT["project"]}
        required = check_dist.sdist_required(project, _object_ids())
        assert required == {f"py_debug_mcp-0.1.0/{path}" for path in (*COMMITTED, "PKG-INFO")}

    def test_wheel_needs_the_package_files_the_generated_metadata_and_the_license(self) -> None:
        assert _wheel_required() == set(_wheel_files())

    def test_wheel_needs_no_entry_points_file_when_the_project_declares_none(self) -> None:
        project = {"project": _without(PROJECT["project"], "scripts")}
        assert "py_debug_mcp-0.1.0.dist-info/entry_points.txt" not in check_dist.wheel_required(project, _object_ids())


class TestMemberChecks:
    def test_sdist_of_committed_files_and_generated_metadata_is_clean(self) -> None:
        assert check_dist.sdist_problems(_sdist_members(), _object_ids(), _sdist_required()) == []

    def test_sdist_reports_untracked_files(self) -> None:
        extra = {"NOTES-private.md": b"x", ".tool/settings.local.json": b"{}", "src/py_debug_mcp/local_probe.py": b"x"}
        members = _sdist_members(_sdist_files(**extra))
        assert check_dist.sdist_problems(members, _object_ids(), _sdist_required()) == [f"not tracked by git: py_debug_mcp-0.1.0/{name}" for name in extra]

    def test_sdist_reports_a_file_that_differs_from_the_commit(self) -> None:
        members = _sdist_members(_sdist_files(**{"README.md": b"# edited\n"}))
        assert check_dist.sdist_problems(members, _object_ids(), _sdist_required()) == ["differs from the committed README.md: py_debug_mcp-0.1.0/README.md"]

    def test_sdist_reports_a_member_that_is_not_a_regular_file(self) -> None:
        members = {**_sdist_members(), "py_debug_mcp-0.1.0/README.md": None, "py_debug_mcp-0.1.0/PKG-INFO": None}
        assert check_dist.sdist_problems(members, _object_ids(), _sdist_required()) == [
            "not a regular file: py_debug_mcp-0.1.0/README.md",
            "not a regular file: py_debug_mcp-0.1.0/PKG-INFO",
        ]

    def test_sdist_reports_a_committed_file_that_the_build_leaves_out(self) -> None:
        """Every byte is committed, but the build of this commit does not put the file there."""
        workflow = ".github/workflows/ci.yml"
        members = _sdist_members(_sdist_files(**{workflow: COMMITTED[workflow]}))
        assert check_dist.sdist_problems(members, _object_ids(), _sdist_required()) == [f"committed, but not part of the sdist: py_debug_mcp-0.1.0/{workflow}"]

    def test_sdist_reports_members_outside_its_own_directory(self) -> None:
        members = {**_sdist_members(), "other-9.9/README.md": COMMITTED["README.md"], "other-9.9/PKG-INFO": METADATA}
        assert check_dist.sdist_problems(members, _object_ids(), _sdist_required()) == [
            "committed, but not part of the sdist: other-9.9/README.md",
            "not tracked by git: other-9.9/PKG-INFO",
        ]

    def test_sdist_reports_a_committed_file_that_it_does_not_contain(self) -> None:
        """An sdist built before a module was committed passes every per-member check."""
        members = _sdist_members(_without(_sdist_files(), "src/py_debug_mcp/entry.py"))
        assert check_dist.sdist_problems(members, _object_ids(), _sdist_required()) == ["missing from the sdist: py_debug_mcp-0.1.0/src/py_debug_mcp/entry.py"]

    def test_sdist_reports_missing_metadata(self) -> None:
        members = _sdist_members(_without(_sdist_files(), "PKG-INFO"))
        assert check_dist.sdist_problems(members, _object_ids(), _sdist_required()) == ["missing from the sdist: py_debug_mcp-0.1.0/PKG-INFO"]

    def test_wheel_of_committed_modules_and_generated_metadata_is_clean(self) -> None:
        assert check_dist.wheel_problems(_wheel_files(), _object_ids(), _wheel_required()) == []

    def test_wheel_reports_untracked_modules(self) -> None:
        members = _wheel_files(**{"py_debug_mcp/local_probe.py": b"x"})
        assert check_dist.wheel_problems(members, _object_ids(), _wheel_required()) == ["not tracked by git: py_debug_mcp/local_probe.py"]

    def test_wheel_reports_a_module_that_differs_from_the_commit(self) -> None:
        members = _wheel_files(**{"py_debug_mcp/entry.py": b"def main(): ...\n# edited after the commit\n"})
        assert check_dist.wheel_problems(members, _object_ids(), _wheel_required()) == [
            "differs from the committed src/py_debug_mcp/entry.py: py_debug_mcp/entry.py"
        ]

    def test_wheel_reports_a_license_that_differs_from_the_commit(self) -> None:
        members = _wheel_files(**{"py_debug_mcp-0.1.0.dist-info/licenses/LICENSE": b"other terms\n"})
        assert check_dist.wheel_problems(members, _object_ids(), _wheel_required()) == [
            "differs from the committed LICENSE: py_debug_mcp-0.1.0.dist-info/licenses/LICENSE",
        ]

    def test_wheel_reports_an_unknown_metadata_file(self) -> None:
        members = _wheel_files(**{"py_debug_mcp-0.1.0.dist-info/notes.txt": b"x"})
        assert check_dist.wheel_problems(members, _object_ids(), _wheel_required()) == [
            "unexpected file in the wheel metadata: py_debug_mcp-0.1.0.dist-info/notes.txt",
        ]

    @pytest.mark.parametrize(
        "member",
        [
            # Metadata of another version or of another project.
            "py_debug_mcp-0.0.9.dist-info/entry_points.txt",
            "other-1.0.dist-info/RECORD",
            # A copy of a committed file that is not one of the project's license files.
            "py_debug_mcp-0.1.0.dist-info/licenses/README.md",
        ],
    )
    def test_wheel_reports_metadata_where_the_build_does_not_put_it(self, member) -> None:
        """The content of generated metadata is compared with nothing, so only its exact paths are accepted."""
        members = _wheel_files(**{member: COMMITTED["README.md"]})
        assert check_dist.wheel_problems(members, _object_ids(), _wheel_required()) == [f"unexpected file in the wheel metadata: {member}"]

    def test_wheel_reports_an_entry_points_file_when_the_project_declares_none(self) -> None:
        project = {**PROJECT, "project": {key: value for key, value in PROJECT["project"].items() if key != "scripts"}}
        required = check_dist.wheel_required(project, _object_ids())
        assert check_dist.wheel_problems(_wheel_files(), _object_ids(), required) == [
            "unexpected file in the wheel metadata: py_debug_mcp-0.1.0.dist-info/entry_points.txt",
        ]

    def test_wheel_reports_a_committed_module_that_it_does_not_contain(self) -> None:
        """The entry-point declaration is still there, but the module it names is not."""
        members = _without(_wheel_files(), "py_debug_mcp/entry.py")
        assert check_dist.wheel_problems(members, _object_ids(), _wheel_required()) == ["missing from the wheel: py_debug_mcp/entry.py"]

    @pytest.mark.parametrize("name", ["METADATA", "WHEEL", "RECORD", "entry_points.txt", "licenses/LICENSE"])
    def test_wheel_reports_a_missing_metadata_file(self, name) -> None:
        members = _without(_wheel_files(), f"py_debug_mcp-0.1.0.dist-info/{name}")
        assert check_dist.wheel_problems(members, _object_ids(), _wheel_required()) == [f"missing from the wheel: py_debug_mcp-0.1.0.dist-info/{name}"]


@pytest.mark.usefixtures("clean_repo")
class TestMain:
    def test_passes_for_one_sdist_and_one_wheel_that_match_the_commit(self, tmp_path, capsys) -> None:
        _write_pair(tmp_path)
        assert check_dist.main([str(tmp_path)]) == 0
        assert f"{SDIST} and {WHEEL} match the committed files" in capsys.readouterr().out

    def test_fails_and_names_an_untracked_file_in_the_sdist(self, tmp_path, capsys) -> None:
        _write_pair(tmp_path, sdist=_sdist_files(**{"NOTES-private.md": b"x"}))
        assert check_dist.main([str(tmp_path)]) == 1
        assert "py_debug_mcp-0.1.0/NOTES-private.md" in capsys.readouterr().err

    def test_fails_and_names_an_untracked_module_in_the_wheel(self, tmp_path, capsys) -> None:
        _write_pair(tmp_path, wheel=_wheel_files(**{"py_debug_mcp/local_probe.py": b"x"}))
        assert check_dist.main([str(tmp_path)]) == 1
        assert "py_debug_mcp/local_probe.py" in capsys.readouterr().err

    def test_fails_when_a_packaged_file_was_edited_after_the_commit(self, tmp_path, capsys) -> None:
        """The working tree is clean now, but the wheel was built while a tracked file had an edit."""
        _write_pair(tmp_path, wheel=_wheel_files(**{"py_debug_mcp/entry.py": b"def main(): ...\n# edited\n"}))
        assert check_dist.main([str(tmp_path)]) == 1
        assert "differs from the committed src/py_debug_mcp/entry.py" in capsys.readouterr().err

    def test_fails_when_the_wheel_is_missing(self, tmp_path, capsys) -> None:
        _write_sdist(tmp_path / SDIST, _sdist_files())
        assert check_dist.main([str(tmp_path)]) == 1
        assert "no wheel found" in capsys.readouterr().err

    def test_fails_when_the_sdist_is_missing(self, tmp_path, capsys) -> None:
        _write_wheel(tmp_path / WHEEL, _wheel_files())
        assert check_dist.main([str(tmp_path)]) == 1
        assert "no sdist found" in capsys.readouterr().err

    def test_fails_when_an_archive_from_another_version_is_left_in_the_directory(self, tmp_path, capsys) -> None:
        _write_pair(tmp_path)
        _write_sdist(tmp_path / "py_debug_mcp-0.0.9.tar.gz", _sdist_files())
        assert check_dist.main([str(tmp_path)]) == 1
        err = capsys.readouterr().err
        assert "unexpected sdist py_debug_mcp-0.0.9.tar.gz" in err
        assert "build into an empty directory" in err

    def test_fails_for_archives_built_before_a_module_was_committed(self, tmp_path, monkeypatch, capsys) -> None:
        """Both archives are older than HEAD: everything in them matches, and a new module is absent."""
        _write_pair(tmp_path)
        newer = {**_object_ids(), "src/py_debug_mcp/new_module.py": check_dist.blob_id(b"", "0" * 40)}
        monkeypatch.setattr(check_dist, "committed_files", lambda _repo: newer)
        assert check_dist.main([str(tmp_path)]) == 1
        err = capsys.readouterr().err
        assert f"{SDIST}: missing from the sdist: py_debug_mcp-0.1.0/src/py_debug_mcp/new_module.py" in err
        assert f"{WHEEL}: missing from the wheel: py_debug_mcp/new_module.py" in err

    def test_fails_for_archives_that_hold_more_than_the_build_puts_there(self, tmp_path, capsys) -> None:
        """Every extra member is a copy of a committed file, or metadata under another name."""
        workflow = ".github/workflows/ci.yml"
        _write_pair(
            tmp_path,
            sdist=_sdist_files(**{workflow: COMMITTED[workflow]}),
            wheel=_wheel_files(**{"py_debug_mcp-0.0.9.dist-info/entry_points.txt": b"[console_scripts]\n"}),
        )
        assert check_dist.main([str(tmp_path)]) == 1
        err = capsys.readouterr().err
        assert f"{SDIST}: committed, but not part of the sdist: py_debug_mcp-0.1.0/{workflow}" in err
        assert f"{WHEEL}: unexpected file in the wheel metadata: py_debug_mcp-0.0.9.dist-info/entry_points.txt" in err

    def test_fails_when_neither_archive_has_metadata(self, tmp_path, capsys) -> None:
        _write_pair(
            tmp_path,
            sdist=_without(_sdist_files(), "PKG-INFO"),
            wheel=_without(_wheel_files(), "py_debug_mcp-0.1.0.dist-info/METADATA"),
        )
        assert check_dist.main([str(tmp_path)]) == 1
        err = capsys.readouterr().err
        assert "missing from the sdist: py_debug_mcp-0.1.0/PKG-INFO" in err
        assert "missing from the wheel: py_debug_mcp-0.1.0.dist-info/METADATA" in err

    def test_an_archive_of_another_version_is_reported_once_and_not_member_by_member(self, tmp_path, capsys) -> None:
        _write_pair(tmp_path)
        _write_sdist(tmp_path / "py_debug_mcp-0.0.9.tar.gz", {"NOTES-private.md": b"x"})
        assert check_dist.main([str(tmp_path)]) == 1
        err = capsys.readouterr().err
        assert "unexpected sdist py_debug_mcp-0.0.9.tar.gz" in err
        assert "py_debug_mcp-0.0.9.tar.gz:" not in err

    def test_fails_when_the_wheel_metadata_differs_from_the_sdist_metadata(self, tmp_path, capsys) -> None:
        _write_pair(tmp_path, wheel=_wheel_files(**{"py_debug_mcp-0.1.0.dist-info/METADATA": METADATA + b"\nstale readme\n"}))
        assert check_dist.main([str(tmp_path)]) == 1
        assert "METADATA differs from the sdist's PKG-INFO" in capsys.readouterr().err

    def test_fails_when_tracked_files_have_uncommitted_changes(self, tmp_path, monkeypatch, capsys) -> None:
        monkeypatch.setattr(check_dist, "uncommitted_changes", lambda _repo: [" M pyproject.toml"])
        _write_pair(tmp_path)
        assert check_dist.main([str(tmp_path)]) == 1
        assert "pyproject.toml" in capsys.readouterr().err

    def test_fails_when_there_is_nothing_to_check(self, tmp_path) -> None:
        assert check_dist.main([str(tmp_path)]) == 2
