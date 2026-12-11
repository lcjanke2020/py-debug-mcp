"""Values as the debugger reports them, and as an agent submits them.

The debugger answers with the `repr` of a value: the integer 12 comes
back as `"12"` and the string `"12"` as `"'12'"`.  A value that could not
be read comes back as text that starts with `<error:`, inside an answer
that is otherwise a success.  Every comparison in the scorers goes
through this module, so that there is one rule for all of them.
"""

import ast
import os
from itertools import pairwise
from typing import Any, TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterator


ERROR_PREFIX = "<error:"

# What `ast` raises for text that it cannot read, or will not read.  A
# `TypeError` is what `literal_eval` has for `{[1]: 2}`: text in the form of
# a literal that Python cannot build.
UNREADABLE = (ValueError, SyntaxError, TypeError, MemoryError, RecursionError)


def is_error_text(text: object) -> bool:
    """Tell whether *text* is the debugger's report of a failed evaluation."""
    return isinstance(text, str) and text.lstrip().startswith(ERROR_PREFIX)


def from_debugger(text: str) -> Any:
    """Return the Python value that the debugger's `repr` text stands for.

    Text that is not a Python literal, such as the `repr` of an object,
    stays as it is.
    """
    try:
        return ast.literal_eval(text)
    except UNREADABLE:
        return text


def same_value(expected: Any, value: Any) -> bool:
    """Compare two Python values as answers.

    `True == 1` in Python.  As answers, a boolean and a number are two
    different things.
    """
    if isinstance(expected, bool) or isinstance(value, bool):
        return isinstance(expected, bool) and isinstance(value, bool) and expected == value
    return expected == value


def observed_matches(expected: Any, text: object) -> bool:
    """Tell whether *text*, as the debugger reported it, is the expected value."""
    if not isinstance(text, str) or is_error_text(text):
        return False
    return same_value(expected, from_debugger(text))


def submitted_matches(expected: Any, submitted: Any, *, any_order: bool = False) -> bool:
    """Tell whether a submitted value is the expected value.

    An agent may submit the number 12 as `12` or as `"12"`, and a string
    with or without the quotes of its `repr`.  The same holds for each
    element of a list, and a list may arrive as the text of one.  With
    *any_order* the order of the elements of a list does not matter.
    """
    if isinstance(expected, (list, tuple)):
        return _list_matches(list(expected), submitted, any_order=any_order)
    if not isinstance(submitted, str):
        return same_value(expected, submitted)
    text = submitted.strip()
    literal = from_debugger(text)
    if isinstance(expected, str):
        return text == expected or (isinstance(literal, str) and literal == expected)
    return same_value(expected, literal)


def _list_matches(expected: list[Any], submitted: Any, *, any_order: bool) -> bool:
    values = from_debugger(submitted.strip()) if isinstance(submitted, str) else submitted
    if not isinstance(values, (list, tuple)) or len(values) != len(expected):
        return False
    if not any_order:
        return all(submitted_matches(wanted, value) for wanted, value in zip(expected, values, strict=True))
    left = list(values)
    for wanted in expected:
        found = next((position for position, value in enumerate(left) if submitted_matches(wanted, value)), None)
        if found is None:
            return False
        del left[found]
    return True


def same_expression(expected: str, text: object) -> bool:
    """Tell whether *text* is the expression *expected*, whatever its spacing and brackets."""
    if not isinstance(text, str):
        return False
    try:
        return ast.dump(ast.parse(expected.strip(), mode="eval")) == ast.dump(ast.parse(text.strip(), mode="eval"))
    except UNREADABLE:
        return expected.strip() == text.strip()


def elements_of(text: str) -> list[str] | None:
    """Return the texts of the elements in the repr of a tuple or a list, or None when *text* is neither.

    `(25, 237, Order(quantity=6, unit_price=237))` has three, and so has
    `(25, <app.Order object at 0x7f>, 237)`.  The repr of an object need
    not be a literal, so the whole is not read as one: one such element
    would take the others with it.  The elements are what stands between
    the commas of the outermost brackets, with nested brackets and
    strings left whole.
    """
    text = text.strip()
    if len(text) < 2 or (text[0], text[-1]) not in (("(", ")"), ("[", "]")):
        return None
    inside = text[1:-1]
    commas = _outer_commas(inside)
    if commas is None:
        return None
    parts = [inside[first + 1 : last].strip() for first, last in pairwise([-1, *commas, len(inside)])]
    # `(5,)` has one element and `()` has none.
    return parts if parts[-1] else parts[:-1]


_DEPTH = {"(": 1, "[": 1, "{": 1, ")": -1, "]": -1, "}": -1}


def _outer_commas(text: str) -> list[int] | None:
    """Return where the commas outside every bracket and every string of *text* are, or None when a bracket or a string does not close."""
    commas: list[int] = []
    depth, quote, escaped = 0, "", False
    for position, character in enumerate(text):
        if escaped:
            escaped = False
        elif quote:
            escaped = character == "\\"
            quote = "" if character == quote else quote
        elif character in "'\"":
            quote = character
        elif character == "," and depth == 0:
            commas.append(position)
        else:
            depth += _DEPTH.get(character, 0)
            if depth < 0:
                return None
    return None if quote or depth else commas


def assigned_names(text: object, *, template: bool = False) -> set[str]:
    """Return the names that a text assigns when the debugger evaluates it.

    `(total := 5)` assigns `total`, and so does `total = 5`.
    `order.price = 5` assigns an attribute, which is written `.price`
    here: it is the `price` of some object, and not a local `price`.
    A statement that binds a name
    assigns it too: `import os as total`, `def total(): ...`,
    `class total: ...`, `except Error as total`, and a pattern such as
    `case total:`, which gives `total` the value that is matched.  An
    annotation without a value, `total: int`, assigns nothing.  With
    *template* the text is a log message, which the debugger evaluates
    between its braces.  Text that is not Python assigns nothing.

    What Python binds in a scope of its own does not reach the frame:

    - the variable of a comprehension, so `[value for value in readings]`
      leaves `value` as it was.  An assignment expression in a
      comprehension does reach the frame, and so does an attribute as its
      variable;
    - what the body of a `lambda`, of a function or of a class assigns,
      so `(lambda: (total := 0))()` leaves `total` as it was.  Their
      defaults, decorators and base classes are evaluated in the frame.
    """
    if not isinstance(text, str):
        return set()
    try:
        tree = ast.parse(f"f{text!r}" if template else text.strip())
    except UNREADABLE:
        return set()
    bindings = _Bindings()
    bindings.visit(tree)
    return bindings.names


class _Bindings(ast.NodeVisitor):
    """Collect the names that a syntax tree binds in the frame in which it is evaluated."""

    def __init__(self) -> None:
        self.names: set[str] = set()
        # The name nodes that are the variable of a comprehension.
        self._inside: set[int] = set()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)) and id(node) not in self._inside:
            self.names.add(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.names.add(f".{node.attr}")
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self.generic_visit(node)
            return
        # `total: int` gives `total` no value.  Python still evaluates what
        # another target is made of, such as the index in `values[(n := 1)]: int`.
        for part in (*ast.iter_child_nodes(node.target), node.annotation):
            self.visit(part)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        self._inside.update(id(name) for name in _loop_variables(node.target))
        self.generic_visit(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.visit(node.args)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.names.add(node.name)
        for part in (*node.decorator_list, node.args, node.returns):
            if part is not None:
                self.visit(part)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.names.add(node.name)
        for part in (*node.decorator_list, *node.bases, *node.keywords):
            self.visit(part)

    def visit_alias(self, node: ast.alias) -> None:
        # `import a.b` binds `a`, and `from a import *` names nothing that this can read.
        if node.name != "*":
            self.names.add(node.asname or node.name.partition(".")[0])

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name is not None:
            self.names.add(node.name)
        self.generic_visit(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name is not None:
            self.names.add(node.name)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name is not None:
            self.names.add(node.name)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest is not None:
            self.names.add(node.rest)
        self.generic_visit(node)


def _loop_variables(target: ast.expr) -> Iterator[ast.Name]:
    """Yield the names that the variable of a loop binds: `a`, or those of `(a, *b)`.  An attribute or an element as the variable binds no name."""
    if isinstance(target, ast.Name):
        yield target
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _loop_variables(element)
    elif isinstance(target, ast.Starred):
        yield from _loop_variables(target.value)


def names_in(expression: str) -> set[str]:
    """Return the names that an expression reads, and its attributes in the form of `assigned_names`: `order.price - peak` has `order`, `.price` and `peak`."""
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except UNREADABLE:
        return set()
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} | {f".{node.attr}" for node in ast.walk(tree) if isinstance(node, ast.Attribute)}


def same_file(expected: str, path: object) -> bool:
    """Tell whether *path* names the file *expected*, links resolved."""
    return isinstance(path, str) and os.path.realpath(path) == os.path.realpath(expected)
