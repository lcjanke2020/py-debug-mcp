"""Check that built distributions hold exactly what is committed.

The build backend packages every file under the included directories that
git does not ignore, whether or not the file is tracked, and it packages
the files as they are in the working tree at build time.  A build from a
tree that holds local notes, tool configuration or uncommitted edits would
ship them.  Run this after building into an empty directory and before
uploading anything::

    rm -rf dist
    uv build
    uv run python scripts/check_dist.py dist

The check fails when:

- the directory does not hold exactly one sdist and one wheel named for
  the committed project name and version (so an archive left over from an
  earlier build is caught);
- an archive has a member that is neither a committed file nor metadata
  that the build generates for the committed project name and version;
- an archive has a copy of a committed file that the build does not put
  there, such as a file outside the sdist's ``only-include`` paths;
- a packaged file differs from the committed file;
- a committed file that belongs in an archive is missing from it (so an
  archive built before the latest commit is caught);
- an archive lacks its metadata, or the wheel's metadata differs from the
  sdist's;
- tracked files have uncommitted changes.
"""

import hashlib
import re
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
# Directory whose contents become the top level of the wheel.
WHEEL_SOURCE_ROOT = "src"
SDIST_METADATA = "PKG-INFO"
# Files at the project root that the build adds to every sdist when they
# exist, whatever ``only-include`` says.
SDIST_BUILD_ADDED = ("pyproject.toml", "hatch.toml", "hatch_build.py", ".gitignore", ".hgignore")
WHEEL_METADATA = "METADATA"
WHEEL_ENTRY_POINTS = "entry_points.txt"
# Files the build writes into the wheel's ``*.dist-info`` directory.
WHEEL_GENERATED = frozenset({WHEEL_METADATA, "WHEEL", "RECORD", WHEEL_ENTRY_POINTS})
# ``[project]`` tables that make the build write ``entry_points.txt``.
ENTRY_POINT_TABLES = ("scripts", "gui-scripts", "entry-points")
# ``*.dist-info`` subdirectory that holds copies of the project's license files.
WHEEL_LICENSE_DIR = "licenses"


def committed_files(repo: Path) -> dict[str, str]:
    """Map the path of every file in the HEAD commit to its git object id."""
    out = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "-z", "HEAD"], check=True, capture_output=True).stdout
    files: dict[str, str] = {}
    for entry in out.decode("utf-8").split("\0"):
        if not entry:
            continue
        meta, _, path = entry.partition("\t")
        _mode, kind, object_id = meta.split()
        if kind == "blob":
            files[path] = object_id
    return files


def uncommitted_changes(repo: Path) -> list[str]:
    """Return `git status` lines for tracked files that differ from HEAD."""
    out = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"],
        check=True,
        capture_output=True,
    ).stdout
    return [line for line in out.decode("utf-8").splitlines() if line.strip()]


def committed_project(repo: Path) -> dict[str, Any]:
    """Return the parsed ``pyproject.toml`` of the HEAD commit."""
    out = subprocess.run(["git", "-C", str(repo), "show", "HEAD:pyproject.toml"], check=True, capture_output=True).stdout
    return tomllib.loads(out.decode("utf-8"))


def archive_prefix(project: dict[str, Any]) -> str:
    """Return the ``<name>-<version>`` prefix of archives built from *project*."""
    metadata = project["project"]
    name = re.sub(r"[-_.]+", "_", metadata["name"]).lower()
    return f"{name}-{metadata['version']}"


def _license_files(project: dict[str, Any], committed: dict[str, str]) -> set[str]:
    """Return the committed files that match the project's ``license-files`` patterns."""
    patterns = project["project"].get("license-files", [])
    return {path for path in committed for pattern in patterns if PurePosixPath(path).full_match(pattern)}


def sdist_required(project: dict[str, Any], committed: dict[str, str]) -> set[str]:
    """Return the names of the members that an sdist of the HEAD commit has to contain.

    These are the committed files under the paths that ``only-include``
    names, the files the build adds on its own account (``pyproject.toml``,
    ``.gitignore``, the readme and the license files) and the generated
    metadata.  Without ``only-include`` the build takes every committed
    file.
    """
    target = project.get("tool", {}).get("hatch", {}).get("build", {}).get("targets", {}).get("sdist", {})
    roots = target.get("only-include")
    if roots is None:
        paths = set(committed)
    else:
        paths = {path for path in committed if any(path == root or path.startswith(f"{root}/") for root in roots)}
        paths |= {name for name in SDIST_BUILD_ADDED if name in committed}
        readme = project["project"].get("readme")
        if isinstance(readme, str):
            paths.add(readme)
        paths |= _license_files(project, committed)
    prefix = archive_prefix(project)
    return {f"{prefix}/{path}" for path in (*paths, SDIST_METADATA)}


def wheel_required(project: dict[str, Any], committed: dict[str, str]) -> set[str]:
    """Return the names of the members that a wheel of the HEAD commit has to contain.

    These are the committed files under ``src/``, the metadata that the
    build generates and the copies of the license files.
    """
    source_root = f"{WHEEL_SOURCE_ROOT}/"
    members = {path.removeprefix(source_root) for path in committed if path.startswith(source_root)}
    dist_info = f"{archive_prefix(project)}.dist-info"
    generated = WHEEL_GENERATED - {WHEEL_ENTRY_POINTS}
    if any(project["project"].get(table) for table in ENTRY_POINT_TABLES):
        generated |= {WHEEL_ENTRY_POINTS}
    members |= {f"{dist_info}/{name}" for name in generated}
    members |= {f"{dist_info}/{WHEEL_LICENSE_DIR}/{path}" for path in _license_files(project, committed)}
    return members


def blob_id(data: bytes, like: str) -> str:
    """Return the git object id of a file with content *data*.

    *like* is an object id from the repository; its length selects the hash
    (SHA-1 or SHA-256) that the repository uses.
    """
    algorithm = "sha1" if len(like) == 40 else "sha256"  # a SHA-1 id has 40 hex digits
    return hashlib.new(algorithm, b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def sdist_members(archive: Path) -> dict[str, bytes | None]:
    """Map each sdist member to its content, or to None if it is not a regular file."""
    members: dict[str, bytes | None] = {}
    with tarfile.open(archive) as tar:
        for member in tar.getmembers():
            if member.isdir():
                continue
            extracted = tar.extractfile(member) if member.isfile() else None
            members[member.name] = extracted.read() if extracted is not None else None
    return members


def wheel_members(archive: Path) -> dict[str, bytes | None]:
    """Map each wheel member to its content."""
    with zipfile.ZipFile(archive) as wheel:
        return {name: wheel.read(name) for name in wheel.namelist() if not name.endswith("/")}


def _compare(member: str, data: bytes | None, repo_path: str, committed: dict[str, str]) -> str | None:
    """Return a problem with *member*, which should be a copy of the committed *repo_path*."""
    if data is None:
        return f"not a regular file: {member}"
    if repo_path not in committed:
        return f"not tracked by git: {member}"
    if blob_id(data, committed[repo_path]) != committed[repo_path]:
        return f"differs from the committed {repo_path}: {member}"
    return None


def _missing(required: set[str], members: dict[str, bytes | None], kind: str) -> list[str]:
    """Return a problem for each name in *required* that is not a member of the archive."""
    return [f"missing from the {kind}: {name}" for name in sorted(required - members.keys())]


def sdist_problems(members: dict[str, bytes | None], committed: dict[str, str], required: set[str]) -> list[str]:
    """Return what is wrong with the members of an sdist.

    Every sdist member sits under a single ``<name>-<version>/`` directory
    and is either a copy of a committed file or generated metadata.  The
    members have to be exactly the names in *required*: a committed file
    that the build leaves out does not belong in the archive either.
    """
    problems = []
    for member, data in members.items():
        _, _, relative = member.partition("/")
        if member not in required:
            problem = _compare(member, data, relative, committed) or f"committed, but not part of the sdist: {member}"
        elif relative == SDIST_METADATA:
            # Written by the build, so there is no committed file to compare it with.
            problem = f"not a regular file: {member}" if data is None else None
        else:
            problem = _compare(member, data, relative, committed)
        if problem:
            problems.append(problem)
    return problems + _missing(required, members, "sdist")


def wheel_problems(members: dict[str, bytes | None], committed: dict[str, str], required: set[str]) -> list[str]:
    """Return what is wrong with the members of a wheel.

    Package files are copies of ``src/<member>``.  The project's
    ``*.dist-info`` directory holds metadata written by the build and
    copies of the project's license files.  Every name in *required* has to
    be a member, and a ``*.dist-info`` member has to be one of those names:
    the content of generated metadata is compared with nothing, so it is
    accepted only where the build puts it.
    """
    problems = []
    for member, data in members.items():
        top_level, _, rest = member.partition("/")
        if not top_level.endswith(".dist-info"):
            problem = _compare(member, data, f"{WHEEL_SOURCE_ROOT}/{member}", committed)
        elif member not in required:
            problem = f"unexpected file in the wheel metadata: {member}"
        elif rest.startswith(f"{WHEEL_LICENSE_DIR}/"):
            problem = _compare(member, data, rest.removeprefix(f"{WHEEL_LICENSE_DIR}/"), committed)
        else:
            problem = None
        if problem:
            problems.append(problem)
    return problems + _missing(required, members, "wheel")


def _one_archive(archives: list[Path], kind: str, expected: str) -> list[str]:
    """Return what is wrong with the set of *kind* archives found in the directory."""
    if not archives:
        return [f"no {kind} found; expected {expected}"]
    return [f"unexpected {kind} {archive.name}; expected only {expected}" for archive in archives if not _matches(archive.name, expected)]


def _matches(name: str, expected: str) -> bool:
    """Whether archive *name* fits *expected*, where ``*`` stands for the wheel's tags."""
    head, _, tail = expected.partition("*")
    return name.startswith(head) and name.endswith(tail) and len(name) >= len(head) + len(tail)


def main(argv: list[str]) -> int:
    dist_dir = Path(argv[0]) if argv else REPO_ROOT / "dist"
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    wheels = sorted(dist_dir.glob("*.whl"))
    if not sdists and not wheels:
        print(f"check_dist: no *.tar.gz or *.whl archives in {dist_dir}", file=sys.stderr)
        return 2

    problems: list[str] = [f"uncommitted change to a tracked file: {line}" for line in uncommitted_changes(REPO_ROOT)]
    project = committed_project(REPO_ROOT)
    prefix = archive_prefix(project)
    expected_sdist, expected_wheel = f"{prefix}.tar.gz", f"{prefix}-*.whl"
    problems += _one_archive(sdists, "sdist", expected_sdist)
    problems += _one_archive(wheels, "wheel", expected_wheel)
    if len(sdists) > 1 or len(wheels) > 1:
        problems.append(f"{dist_dir} holds more than one sdist or wheel; build into an empty directory")

    # An archive of another version is already reported above; its members
    # are not compared with this commit.
    committed = committed_files(REPO_ROOT)
    metadata: dict[str, set[bytes | None]] = {"sdist": set(), "wheel": set()}
    for archive in sdists:
        if not _matches(archive.name, expected_sdist):
            continue
        members = sdist_members(archive)
        problems += [f"{archive.name}: {problem}" for problem in sdist_problems(members, committed, sdist_required(project, committed))]
        metadata["sdist"] |= {data for member, data in members.items() if member.partition("/")[2] == SDIST_METADATA}
    for archive in wheels:
        if not _matches(archive.name, expected_wheel):
            continue
        members = wheel_members(archive)
        problems += [f"{archive.name}: {problem}" for problem in wheel_problems(members, committed, wheel_required(project, committed))]
        metadata["wheel"] |= {data for member, data in members.items() if member.endswith(f".dist-info/{WHEEL_METADATA}")}
    # Missing metadata is reported with the members above.
    if metadata["sdist"] and metadata["wheel"] and metadata["sdist"] != metadata["wheel"]:
        problems.append(f"the wheel's {WHEEL_METADATA} differs from the sdist's {SDIST_METADATA}; build both from the same commit")

    if problems:
        print("check_dist: do not publish these archives", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1
    print(f"check_dist: {sdists[0].name} and {wheels[0].name} match the committed files")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
