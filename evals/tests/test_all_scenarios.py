"""Every scenario in one evaluation, as `python -m debug_evals` runs them when no scenario is named."""

from debug_evals.cli import EXIT_OK, run_eval
from debug_evals.runner.report import PASS, format_report
from debug_evals.scenarios import SCENARIOS
from debug_evals.scenarios.base import AT_A_REPORTED_STOP, HOW_TO_READ
from tests import test_inspect_and_mutate, test_inventory_and_goto, test_mystery_value, test_raised_exception, test_step_in_cross_file
from tests.scripted import Task, call, scenario_of, scripted_model, stop_in_the_iteration
from tests.whole_runs import SEED, assert_nothing_is_left, samples, saved_means, score_of


# For each scenario: a script that does what the scenario asks for, and what turns the prompt into its argument.
GOOD_RUNS = {
    "conditional-and-watch": (stop_in_the_iteration, Task.from_prompt),
    "inspect-and-mutate": (test_inspect_and_mutate.change_and_read, test_inspect_and_mutate.task_of),
    "step-in-cross-file": (test_step_in_cross_file.step_in_and_read, test_step_in_cross_file.task_of),
    "raised-exception": (test_raised_exception.stop_on_the_raised_exception, test_raised_exception.task_of),
    "inventory-and-goto": (test_inventory_and_goto.list_and_jump, test_inventory_and_goto.task_of),
    "mystery-value": (test_mystery_value.break_at_the_return, test_mystery_value.task_of),
}


def do_the_work(prompt: str):
    """Play the script of the scenario that the prompt belongs to."""
    script, read = GOOD_RUNS[scenario_of(prompt)]
    return script(read(prompt))


def test_there_is_a_script_for_every_scenario():
    assert set(GOOD_RUNS) == set(SCENARIOS)


def test_a_prompt_names_its_scenario_by_the_program_that_it_lists(tmp_path):
    for name, scenario in SCENARIOS.items():
        assert scenario_of(scenario.instance(SEED, tmp_path).prompt) == name


def test_every_contract_prompt_says_which_reads_count(tmp_path):
    """The scorer has the rule.  A model that was never told it would fail by it, with a dictionary of the values for instance."""
    prompts = {name: scenario.instance(SEED, tmp_path).prompt for name, scenario in SCENARIOS.items()}
    for name, scenario in SCENARIOS.items():
        assert (HOW_TO_READ in prompts[name]) == (scenario.style == "contract"), name
        # Each contract prompt says that a stop has to be collected, in the
        # shared words or in its own.  The low hint prompt names no tool for it.
        assert ("`wait_for_stopped`" in prompts[name]) == (scenario.style == "contract"), name
        assert (AT_A_REPORTED_STOP in prompts[name]) == (scenario.style == "contract" and name != "conditional-and-watch"), name
    assert "For the attribute, the name is `order.unit_price`, and the variables are those of `order`." in prompts["inspect-and-mutate"]
    # The low hint prompt says it in its own words, and names no tool.
    assert "The value counts only if the debugger reported it to you" in prompts["mystery-value"]


def test_every_scenario_passes_in_one_evaluation_and_nothing_is_left(server_python_with_pytest, tmp_path):
    outcome = run_eval(
        scripted_model(do_the_work, read=str), server_python=server_python_with_pytest, seed=SEED, log_dir=str(tmp_path / "logs"), display="none"
    )

    assert outcome.log.status == "success"
    assert len(samples(outcome)) == 3 * len(SCENARIOS)
    for sample in samples(outcome):
        assert sample.error is None, sample.id
        assert score_of(sample).value == {"correctness": 1.0, "mechanic": 1.0, "passed": 1.0}, sample.id

    assert [result.scenario for result in outcome.results] == list(SCENARIOS)
    assert {result.verdict for result in outcome.results} == {PASS}
    assert outcome.exit_code == EXIT_OK
    assert saved_means(outcome) == {value: dict.fromkeys(SCENARIOS, 1.0) for value in ("correctness", "mechanic", "passed")}

    rows = format_report(outcome.results, outcome.leftovers).splitlines()[1 : 1 + len(SCENARIOS)]
    assert [row.split()[0] for row in rows] == list(SCENARIOS)
    assert [" ".join(row.split()[1:3]) == "low hint" for row in rows] == [name == "mystery-value" for name in SCENARIOS]
    assert_nothing_is_left(outcome)


def guess(prompt: str):
    """Submit a value without a single call to the debugger."""
    yield call("submit_result", signature=-1)


def work_for_one_and_a_guess_for_the_other(prompt: str):
    """Do the work of `inspect-and-mutate`, and guess in `mystery-value`."""
    return (guess if scenario_of(prompt) == "mystery-value" else do_the_work)(prompt)


def test_the_log_keeps_the_means_of_each_scenario_and_no_mean_over_both(server_python_with_pytest, tmp_path):
    """One contract scenario passes and the low hint one fails.  A mean of 0.5 over the two would be the result of neither."""
    outcome = run_eval(
        scripted_model(work_for_one_and_a_guess_for_the_other, read=str),
        server_python=server_python_with_pytest,
        scenario_names=["inspect-and-mutate", "mystery-value"],
        epochs=1,
        seed=SEED,
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    assert [(result.scenario, SCENARIOS[result.scenario].style, result.passed, result.failed) for result in outcome.results] == [
        ("inspect-and-mutate", "contract", 1, 0),
        ("mystery-value", "low hint", 0, 1),
    ]
    assert saved_means(outcome) == {
        "correctness": {"inspect-and-mutate": 1.0, "mystery-value": 0.0},
        "mechanic": {"inspect-and-mutate": 1.0, "mystery-value": 0.0},
        "passed": {"inspect-and-mutate": 1.0, "mystery-value": 0.0},
    }
    assert_nothing_is_left(outcome)
