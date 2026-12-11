import pytest

from debug_evals.markers import MarkerError, find_markers, resolve_markers
from debug_evals.scenarios.base import FIXTURES


def write(tmp_path, text):
    path = tmp_path / "program.py"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_marker_is_a_comment_at_the_end_of_a_line(tmp_path):
    path = write(tmp_path, 'x = 1\ny = 2  # BP:HERE\n"""Use # BP:DOCSTRING here."""\ntext = "# BP:STRING"\n# BP:ALONE\n# see BP:MENTION for more\n')
    assert find_markers(path) == {"HERE": 2, "ALONE": 5}


def test_a_label_on_two_lines_is_an_error(tmp_path):
    path = write(tmp_path, "x = 1  # BP:TWICE\ny = 2  # BP:TWICE\n")
    with pytest.raises(MarkerError, match="line 1 and line 2"):
        find_markers(path)


def test_every_requested_label_must_have_a_marker(tmp_path):
    path = write(tmp_path, "x = 1  # BP:ONE\n")
    assert resolve_markers(path, ["ONE"]) == {"ONE": 1}
    with pytest.raises(MarkerError, match="BP:TWO, BP:THREE"):
        resolve_markers(path, ["ONE", "TWO", "THREE"])


def test_the_fixture_of_the_first_scenario_has_its_two_markers():
    assert set(find_markers(FIXTURES / "conditional_and_watch" / "app.py")) == {"START", "LOOP"}
