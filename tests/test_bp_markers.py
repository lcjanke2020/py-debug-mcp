"""Tests for the marker resolver that the tests use to find breakpoint lines."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from py_debug_mcp.demo import demo_helpers
from tests.bp_markers import MARKER, MarkerError, find_markers, resolve_markers


DEMO_DIR = Path(demo_helpers.__file__).resolve().parent
REPOSITORY = Path(__file__).resolve().parent.parent

# The labels that the instructions for each demo file promise.
DEMO_LABELS = {
    "test_debugger_demo.py": {*(f"STATION_{number}" for number in range(1, 11)), "STATION_3_CALL", "COND_LOOP"},
    "demo_helpers.py": {"STEP_IN_TARGET", "STACK_DEPTH", "RISKY_RAISE"},
    "demo_plain_script.py": {"STATION_1", "STATION_2"},
    "add_two_numbers.py": {"MYSTERY_DONE"},
}

# The files whose instructions give a `grep` command that finds markers.
INSTRUCTIONS = [
    DEMO_DIR / "test_debugger_demo.py",
    DEMO_DIR / "demo_helpers.py",
    DEMO_DIR / "demo_plain_script.py",
    REPOSITORY / "skills" / "py-debug-mcp" / "references" / "demos.md",
    REPOSITORY / "docs" / "mystery_number_demo.md",
]

# Such a command: its options, its pattern in quotes, and the file that it
# searches, as a path from the root of the repository.
GREP_COMMAND = re.compile(r"""grep (-\w+) (["'])(# BP:.*?)\2 (\S+)""")


def _grep_lines() -> list[tuple[str, int, str]]:
    """Every line of the instructions that begins with `grep`: the file, the number of the line, the command.

    The lines are taken before they are read as commands, so that a
    command with a mistake in it fails its test and is not left out.
    """
    return [
        (document.name, number, line.strip())
        for document in INSTRUCTIONS
        for number, line in enumerate(document.read_text(encoding="utf-8").splitlines(), start=1)
        if line.strip().startswith("grep ")
    ]


def _source(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "target.py"
    path.write_text(text, encoding="utf-8")
    return path


class TestFindMarkers:
    def test_finds_a_marker_that_ends_a_comment(self, tmp_path: Path) -> None:
        path = _source(tmp_path, "x = 1  # BP:FIRST\n\ny = 2  # noqa: E501  # BP:SECOND_2\n")

        assert find_markers(path) == {"FIRST": 1, "SECOND_2": 3}

    def test_ignores_marker_text_in_a_docstring_and_in_a_string(self, tmp_path: Path) -> None:
        path = _source(
            tmp_path,
            '"""Set a breakpoint on the line that ends in\n\n    # BP:QUOTED\n"""\n\nhint = "# BP:QUOTED"\nx = 1  # BP:REAL\n',
        )

        assert find_markers(path) == {"REAL": 7}

    def test_ignores_a_comment_that_only_mentions_a_marker(self, tmp_path: Path) -> None:
        path = _source(tmp_path, "# BP:NOTE marks the line below\nx = 1  # BP:REAL\n")

        assert find_markers(path) == {"REAL": 2}

    def test_rejects_a_label_that_marks_two_lines(self, tmp_path: Path) -> None:
        path = _source(tmp_path, "x = 1  # BP:TWICE\ny = 2\nz = 3  # BP:TWICE\n")

        with pytest.raises(MarkerError, match="BP:TWICE marks line 1 and line 3"):
            find_markers(path)


class TestResolveMarkers:
    def test_returns_the_lines_of_the_labels_asked_for(self, tmp_path: Path) -> None:
        path = _source(tmp_path, "x = 1  # BP:ONE\ny = 2  # BP:TWO\nz = 3  # BP:THREE\n")

        assert resolve_markers(path, ["THREE", "ONE"]) == {"THREE": 3, "ONE": 1}

    def test_rejects_a_label_whose_marker_is_gone_while_the_instructions_still_quote_it(self, tmp_path: Path) -> None:
        path = _source(tmp_path, '"""Stop at the line marked\n\n    # BP:GONE\n"""\n\nx = 1  # BP:KEPT\n')

        with pytest.raises(MarkerError, match="no marker comment for BP:GONE"):
            resolve_markers(path, ["KEPT", "GONE"])

    def test_names_every_missing_label(self, tmp_path: Path) -> None:
        path = _source(tmp_path, "x = 1\n")

        with pytest.raises(MarkerError, match="no marker comment for BP:A, BP:B"):
            resolve_markers(path, ["A", "B"])


class TestDemoFiles:
    @pytest.mark.parametrize("name", sorted(DEMO_LABELS))
    def test_has_the_labels_that_its_instructions_promise(self, name: str) -> None:
        assert set(find_markers(DEMO_DIR / name)) == DEMO_LABELS[name]

    def test_every_demo_file_that_has_a_marker_is_listed(self) -> None:
        assert {path.name for path in DEMO_DIR.glob("*.py") if find_markers(path)} == set(DEMO_LABELS)

    @pytest.mark.parametrize("name", sorted(DEMO_LABELS))
    def test_no_other_line_ends_in_marker_text(self, name: str) -> None:
        """A search for lines that end in a marker finds the marker lines and no others.

        A line of a docstring that ends in marker text would be found
        too, and a breakpoint on it stops nowhere.
        """
        path = DEMO_DIR / name
        lines = path.read_text(encoding="utf-8").splitlines()
        found = {number for number, line in enumerate(lines, start=1) if MARKER.search(line)}

        assert found == set(find_markers(path).values())


class TestDocumentedCommands:
    @pytest.mark.parametrize("document", INSTRUCTIONS, ids=lambda path: path.name)
    def test_the_instructions_have_a_line_that_begins_with_grep(self, document: Path) -> None:
        """Otherwise the commands of *document* are written in a form that the next test does not find."""
        assert document.name in {name for name, _, _ in _grep_lines()}

    @pytest.mark.skipif(shutil.which("grep") is None, reason="runs the grep commands of the instructions")
    @pytest.mark.parametrize(("document", "number", "command"), _grep_lines(), ids=[f"{document}:{number}" for document, number, _ in _grep_lines()])
    def test_a_documented_grep_command_prints_its_marker_lines_and_no_others(self, document: str, number: int, command: str) -> None:
        """Run the command of line *number* of *document* as it is written, from the root of the repository.

        A pattern for all labels has to print every marker line of the
        file, and a pattern for one label the line of that label.
        Neither may print another line.
        """
        parsed = GREP_COMMAND.fullmatch(command)
        assert parsed, f"{document}:{number}: not a search for markers that this test can read: {command}"
        options, _, pattern, searched = parsed.groups()

        result = subprocess.run(["grep", options, pattern, searched], cwd=REPOSITORY, capture_output=True, text=True, check=False)

        assert result.returncode == 0, f"{document}:{number}: {result.stderr}"
        markers = find_markers(REPOSITORY / searched)
        one_label = pattern.removeprefix("# BP:").removesuffix("$")
        expected = set(markers.values()) if "[" in pattern else {markers.get(one_label)}
        assert {int(line.partition(":")[0]) for line in result.stdout.splitlines()} == expected
