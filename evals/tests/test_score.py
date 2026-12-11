"""The rule by which a run passes."""

import pytest

from debug_evals.scoring.score import Check, RunScore


def run(correctness: float, mechanic: float) -> RunScore:
    return RunScore(correctness=correctness, mechanic=mechanic, answers={}, checks=[Check("a check", mechanic == 1.0)], submitted=True)


class TestPassing:
    def test_every_answer_observed_and_every_check_shown(self):
        assert run(1.0, 1.0).passed

    @pytest.mark.parametrize("correctness", [0.0, 0.5, 0.75, 5 / 6, 0.95, 0.999])
    def test_one_answer_that_is_wrong_or_was_not_observed_is_enough_to_fail(self, correctness):
        """5/6 is one unobserved answer among three, and 0.95 one among ten."""
        assert not run(correctness, 1.0).passed

    def test_a_check_that_the_trace_does_not_show_is_enough_to_fail(self):
        assert not run(1.0, 0.0).passed
