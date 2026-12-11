"""Find the `# BP:<LABEL>` markers of the demo files.

The demos mark breakpoint lines with a comment that ends in
`# BP:<LABEL>`, so that tests and agents do not depend on line numbers.
A text search is not enough for a test: the demo docstrings quote marker
text, so a search can still find a label after its marker has been
deleted, or find it in the wrong file.  This module reads a file as
Python tokens and takes markers from comments only.
"""

import re
import tokenize
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

# The pattern of the `grep` command in the demo instructions: the marker
# ends the line.
MARKER = re.compile(r"# BP:([A-Z0-9_]+)$")


class MarkerError(Exception):
    """A marker is missing, or a label is defined more than once."""


def find_markers(path: Path) -> dict[str, int]:
    """Return the line number of every marker comment in *path*, by label.

    A label that marks more than one line is an error: a breakpoint set
    from it could be on either.
    """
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
    """Return the line numbers of *labels* in *path*.

    Every label has to be defined in this file, exactly once.
    """
    wanted = list(labels)
    found = find_markers(path)
    missing = [label for label in wanted if label not in found]
    if missing:
        raise MarkerError(f"{path}: no marker comment for {', '.join(f'BP:{label}' for label in missing)}")
    return {label: found[label] for label in wanted}
