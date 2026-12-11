import pytest

from debug_evals.scoring.values import (
    assigned_names,
    elements_of,
    from_debugger,
    is_error_text,
    names_in,
    observed_matches,
    same_expression,
    same_file,
    submitted_matches,
)


class TestFromDebugger:
    @pytest.mark.parametrize(
        ("text", "value"),
        [("12", 12), ("-28", -28), ("'12'", "12"), ("True", True), ("None", None), ("[1, 2]", [1, 2]), ("(4283, 9)", (4283, 9)), ("1.5", 1.5)],
    )
    def test_a_repr_of_a_literal_becomes_the_value(self, text, value):
        assert from_debugger(text) == value
        assert type(from_debugger(text)) is type(value)

    @pytest.mark.parametrize("text", ["<__main__.Profile object at 0x7f>", "checksum", "", "1 +", "<error: name 'x' is not defined>"])
    def test_other_text_stays_text(self, text):
        assert from_debugger(text) == text

    @pytest.mark.parametrize("text", ["{[1]: 2}", "{{}}", "{[1]}"])
    def test_text_in_the_form_of_a_literal_that_python_cannot_build_stays_text(self, text):
        """A list is no key and a dictionary is no element of a set.  `ast.literal_eval` raises `TypeError` for them."""
        assert from_debugger(text) == text


class TestObservedMatches:
    def test_the_repr_of_the_expected_number_matches(self):
        assert observed_matches(4283, "4283")

    def test_a_string_with_the_same_digits_is_another_value(self):
        assert not observed_matches(4283, "'4283'")
        assert not observed_matches("4283", "4283")
        assert observed_matches("4283", "'4283'")

    def test_a_whole_float_is_the_number(self):
        assert observed_matches(12, "12.0")
        assert not observed_matches(12, "12.5")

    def test_a_boolean_is_not_a_number(self):
        assert not observed_matches(1, "True")
        assert not observed_matches(expected=True, text="1")
        assert observed_matches(expected=True, text="True")

    def test_an_error_text_is_never_an_observation(self):
        assert is_error_text("<error: name 'cheksum' is not defined; did you mean 4283?>")
        assert not observed_matches("<error: boom>", "<error: boom>")

    @pytest.mark.parametrize("text", [None, 4283, ["4283"]])
    def test_only_text_from_the_debugger_counts(self, text):
        assert not observed_matches(4283, text)


class TestSubmittedMatches:
    @pytest.mark.parametrize("submitted", [4283, "4283", " 4283 "])
    def test_a_number_may_be_submitted_as_a_number_or_as_its_text(self, submitted):
        assert submitted_matches(4283, submitted)

    @pytest.mark.parametrize("submitted", [4284, "4284", "'4283'", True, None, [4283], "four"])
    def test_anything_else_is_wrong(self, submitted):
        assert not submitted_matches(4283, submitted)

    @pytest.mark.parametrize("submitted", ["fold", "'fold'", '"fold"', " fold "])
    def test_a_string_may_be_submitted_with_or_without_its_quotes(self, submitted):
        assert submitted_matches("fold", submitted)

    @pytest.mark.parametrize("submitted", ["Fold", "fold()", 7])
    def test_another_string_is_wrong(self, submitted):
        assert not submitted_matches("fold", submitted)

    def test_a_negative_number_matches(self):
        assert submitted_matches(-28, -28)
        assert submitted_matches(-28, "-28")
        assert not submitted_matches(-28, 28)


class TestSubmittedLists:
    FRAMES = ("narrow", "apply", "main", "<module>")

    @pytest.mark.parametrize(
        "submitted",
        [
            ["narrow", "apply", "main", "<module>"],
            ("narrow", "apply", "main", "<module>"),
            '["narrow", "apply", "main", "<module>"]',
            " ['narrow', 'apply', 'main', '<module>'] ",
        ],
    )
    def test_a_list_matches_as_a_list_and_as_the_text_of_one(self, submitted):
        assert submitted_matches(list(self.FRAMES), submitted)

    @pytest.mark.parametrize(
        "submitted",
        [
            ["apply", "narrow", "main", "<module>"],
            ["narrow", "apply", "main"],
            ["narrow", "apply", "main", "<module>", "<module>"],
            "narrow, apply, main, <module>",
            "narrow",
            None,
            4,
        ],
    )
    def test_another_order_another_length_or_no_list_is_wrong(self, submitted):
        assert not submitted_matches(list(self.FRAMES), submitted)

    def test_each_element_matches_as_a_single_value_does(self):
        assert submitted_matches([12, 30], ["12", 30])
        assert submitted_matches([12, 30], "[12, 30]")
        assert not submitted_matches([12, 30], [12, True])
        assert not submitted_matches([1, 30], [True, 30])

    def test_any_order_ignores_the_order_and_nothing_else(self):
        assert submitted_matches([12, 30], [30, 12], any_order=True)
        assert submitted_matches([12, 30], "[30, 12]", any_order=True)
        assert not submitted_matches([12, 30], [30, 12])
        assert not submitted_matches([12, 30], [30, 30], any_order=True)
        assert not submitted_matches([12, 12, 30], [12, 30, 30], any_order=True)
        assert not submitted_matches([12, 30], [12, 30, 30], any_order=True)

    def test_an_empty_list_matches_an_empty_list_only(self):
        assert submitted_matches([], [])
        assert submitted_matches([], "[]", any_order=True)
        assert not submitted_matches([], [0])
        assert not submitted_matches([], "")


class TestSameExpression:
    @pytest.mark.parametrize("text", ["reading - peak", "reading-peak", " reading  -  peak ", "(reading - peak)"])
    def test_spacing_and_brackets_do_not_matter(self, text):
        assert same_expression("reading - peak", text)

    @pytest.mark.parametrize("text", ["peak - reading", "reading - peak + 0", "reading", "", "reading -", None, 3])
    def test_another_expression_is_another_expression(self, text):
        assert not same_expression("reading - peak", text)


class TestElementsOf:
    """The elements in the repr of a tuple or a list, as the debugger gives it for `(a, b)`."""

    @pytest.mark.parametrize(
        ("text", "elements"),
        [
            ("(25, 237)", ["25", "237"]),
            ("[25, 237]", ["25", "237"]),
            (" (25, 237) ", ["25", "237"]),
            ("(5,)", ["5"]),
            ("()", []),
            ("[]", []),
            ("(25, 237, Order(quantity=6, unit_price=237))", ["25", "237", "Order(quantity=6, unit_price=237)"]),
            ("(25, <app.Order object at 0x7f3a>, 237)", ["25", "<app.Order object at 0x7f3a>", "237"]),
            ("(<function check at 0x7f3a>, 5)", ["<function check at 0x7f3a>", "5"]),
            ("([1, 2], (3, 4), {'a': 5, 'b': 6}, {7, 8})", ["[1, 2]", "(3, 4)", "{'a': 5, 'b': 6}", "{7, 8}"]),
            ("('a, b', 5)", ["'a, b'", "5"]),
            ('("it\'s, so", 5)', ['"it\'s, so"', "5"]),
            ("('it\\'s, (so', 5)", ["'it\\'s, (so'", "5"]),
            ("(')', 5)", ["')'", "5"]),
        ],
    )
    def test_the_elements_stand_between_the_outer_commas(self, text, elements):
        assert elements_of(text) == elements

    @pytest.mark.parametrize(
        "text",
        ["", "5", "25, 237", "{25, 237}", "(25, 237", "25, 237)", "(25, 237]", "Order(25, 237)x", "(25, [237)", "(25, 237))", "('25, 237)", "(1, 2) + (3, 4)"],
    )
    def test_a_text_that_is_no_tuple_and_no_list_has_none(self, text):
        assert elements_of(text) is None

    def test_an_object_whose_repr_has_a_comma_changes_the_count(self):
        """The count no longer matches the expression then, and no element is taken for another."""
        assert elements_of("(<Box at 1, 2>, 5)") == ["<Box at 1", "2>", "5"]


class TestAssignedNames:
    @pytest.mark.parametrize(
        ("text", "names"),
        [
            ("(total := 5)", {"total"}),
            (" (total := 5) or index == 3 ", {"total"}),
            ("((checksum := 5), checksum)", {"checksum"}),
            ("(low := 1) + (high := 2)", {"low", "high"}),
            ("total = 5", {"total"}),
            ("total += 1", {"total"}),
            ("del total", {"total"}),
            ("low, high = 1, 2", {"low", "high"}),
            ("order.price = 5", {".price"}),
            ("order.price += 1", {".price"}),
            ("del order.price", {".price"}),
            ("price = order.price", {"price"}),
            ("(price := order.price)", {"price"}),
            ("for part in parts: pass", {"part"}),
            ("with open(path) as source: pass", {"source"}),
        ],
    )
    def test_what_a_text_assigns(self, text, names):
        assert assigned_names(text) == names

    @pytest.mark.parametrize(
        ("text", "names"),
        [
            ("match 91:\n    case peak:\n        pass", {"peak"}),
            ("match pair:\n    case [first, *others]:\n        pass", {"first", "others"}),
            ("match entry:\n    case {'key': value, **others}:\n        pass", {"value", "others"}),
            ("match entry:\n    case Point(x=0) as origin:\n        pass", {"origin"}),
            ("import os as peak", {"peak"}),
            ("import os", {"os"}),
            ("import os.path", {"os"}),
            ("from os import sep as peak", {"peak"}),
            ("from os import sep", {"sep"}),
            ("from os import *", set()),
            ("def peak(): pass", {"peak"}),
            ("async def peak(): pass", {"peak"}),
            ("class peak: pass", {"peak"}),
            ("try:\n    pass\nexcept ValueError as peak:\n    pass", {"peak"}),
        ],
    )
    def test_a_statement_that_binds_a_name_without_an_assignment(self, text, names):
        """The debugger runs a statement that it is given, and each of these binds its name in the frame."""
        assert assigned_names(text) == names

    @pytest.mark.parametrize(
        "text",
        ["(lambda: (peak := 0))()", "def helper():\n    peak = 0", "class Holder:\n    peak = 0", "(lambda peak: peak)(0)", "def helper(peak): pass"],
    )
    def test_what_the_body_of_a_function_or_of_a_class_assigns_stays_inside_it(self, text):
        assert "peak" not in assigned_names(text)

    def test_what_a_definition_evaluates_where_it_stands_is_assigned_there(self):
        """A default and a decorator are evaluated when the definition runs, in the frame."""
        assert assigned_names("(lambda value=(peak := 0): value)()") == {"peak"}
        assert assigned_names("def helper(value=(peak := 0)): pass") == {"helper", "peak"}
        assert assigned_names("@(peak := wrap)\ndef helper(): pass") == {"helper", "peak"}
        assert assigned_names("class Holder((peak := Base)): pass") == {"Holder", "peak"}

    @pytest.mark.parametrize(
        ("text", "names"),
        [
            ("peak: int", set()),
            ("order.price: int", set()),
            ("values[0]: int", set()),
            ("peak: int = 3", {"peak"}),
            ("order.price: int = 3", {".price"}),
            ("values[(count := 1)]: int", {"count"}),
        ],
    )
    def test_an_annotation_without_a_value_assigns_nothing(self, text, names):
        """`peak: int` leaves `peak` as it was.  Python still evaluates what another target is made of."""
        assert assigned_names(text) == names

    @pytest.mark.parametrize("text", ["total", "order.price", "total == 5", "(checksum, peak)", "scale(total=5)", "5 +", "", None, 12])
    def test_a_text_that_reads_or_that_is_not_python_assigns_nothing(self, text):
        assert assigned_names(text) == set()

    @pytest.mark.parametrize(
        "text",
        [
            "[part for part in parts]",
            "[part for part in parts if part < 100]",
            "{part for part in parts}",
            "{part: place for place, part in enumerate(parts)}",
            "sum(part for part in parts)",
            "[part for row in rows for part in row]",
            "[(low, high) for low, *high in rows]",
        ],
    )
    def test_the_variable_of_a_comprehension_stays_inside_it(self, text):
        """Python binds it in the comprehension and never in the frame, and the debugger reports the variable of the frame as before."""
        assert assigned_names(text) == set()

    def test_what_a_comprehension_does_assign(self):
        assert assigned_names("[(peak := part) for part in parts]") == {"peak"}
        assert assigned_names("[0 for order.price in [5]]") == {".price"}
        assert assigned_names("[part for part in (parts := [1])]") == {"parts"}
        assert assigned_names("total={[part for part in parts]} {(total := 5)}", template=True) == {"total"}

    def test_a_log_message_is_evaluated_between_its_braces(self):
        assert assigned_names("i={i} total={(total := 5)}", template=True) == {"total"}
        assert assigned_names("i={i} total={total}", template=True) == set()
        assert assigned_names('it\'s "{(total := 5)}"', template=True) == {"total"}
        assert assigned_names("total := 5", template=True) == set()
        assert assigned_names("open {", template=True) == set()
        # The same text is not an expression.
        assert assigned_names("i={i} total={(total := 5)}") == set()


class TestNamesIn:
    def test_the_names_and_the_attributes_of_an_expression(self):
        assert names_in("reading - peak") == {"reading", "peak"}
        assert names_in(" order.price * 2 ") == {"order", ".price"}
        assert names_in("price + order.total.price") == {"price", "order", ".total", ".price"}
        assert names_in("5") == set()
        assert names_in("reading -") == set()


class TestSameFile:
    def test_a_link_to_the_file_is_the_file(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir()
        (real / "app.py").write_text("")
        (tmp_path / "link").symlink_to(real)
        assert same_file(str(real / "app.py"), str(tmp_path / "link" / "app.py"))

    def test_another_file_or_no_file_is_not(self, tmp_path):
        assert not same_file(str(tmp_path / "app.py"), str(tmp_path / "other.py"))
        assert not same_file(str(tmp_path / "app.py"), None)
