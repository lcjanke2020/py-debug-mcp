"""Find the lines that `# BP:<LABEL>` comments mark in a fixture.

A prompt names lines by number, and a scorer compares line numbers.  Both
take them from the marker comments in the fixture, so an edit to a fixture
cannot leave a stale number behind.  The search reads comment tokens only:
a marker that a docstring or a string quotes is not a marker.
"""

import re
import tokenize
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

MARKER = re.compile(r"# BP:([A-Z0-9_]+)$")


class MarkerError(Exception):
    """A marker is missing, or a label is defined more than once."""


def find_markers(path: Path) -> dict[str, int]:
    """Return the line of every marker comment in *path*, by label."""
    lines: dict[str, int] = {}
    with tokenize.open(path) as source:
        for token in tokenize.generate_tokens(source.readline):
            if token.type != tokenize.COMMENT:
                continue
            match = MARKER.search(token.string)
            if match is None:
                continue
            label, line = match.group(1), token.start[0]
            if label in lines:
                raise MarkerError(f"{path}: BP:{label} marks line {lines[label]} and line {line}")
            lines[label] = line
    return lines


def resolve_markers(path: Path, labels: Iterable[str]) -> dict[str, int]:
    """Return the lines of the given labels in *path*; every label must have a marker."""
    wanted = list(labels)
    found = find_markers(path)
    missing = [label for label in wanted if label not in found]
    if missing:
        raise MarkerError(f"{path}: no marker comment for {', '.join(f'BP:{label}' for label in missing)}")
    return {label: found[label] for label in wanted}
