"""What the whole-run tests share: one run of a scenario with a scripted model, and the check that nothing is left."""

from pathlib import Path

import psutil

from debug_evals.cli import run_eval
from debug_evals.runner.processes import marked_processes
from debug_evals.runner.task import SCORER_NAME, STORE_KEY


SEED = 4242


def run_scenario(model, server_python, tmp_path, scenario: str, **options):
    """Run one scenario once, unless *options* say otherwise."""
    settings = {"epochs": 1, "seed": SEED, "scenario_names": [scenario], **options}
    return run_eval(model, server_python=server_python, log_dir=str(tmp_path / "logs"), display="none", **settings)


def samples(outcome):
    return sorted(outcome.log.samples or [], key=lambda sample: (str(sample.id), sample.epoch))


def score_of(sample):
    return sample.scores[SCORER_NAME]


def saved_means(outcome) -> dict[str, dict[str, float]]:
    """Return the metrics that the log keeps: for each value of the score, the mean of each scenario by its name."""
    results = outcome.log.results
    assert results is not None
    return {score.name: {metric.name: metric.value for metric in score.metrics.values()} for score in results.scores}


def processes_of_the_run(outcome) -> list[psutil.Process]:
    """Return every process that carries a marker of this run.  Another run on the machine has another id, and its processes are not ours to count."""
    return marked_processes(f"{(outcome.log.eval.metadata or {})['run_id']}/", prefix=True)


def assert_nothing_is_left(outcome) -> None:
    assert outcome.leftovers == []
    assert processes_of_the_run(outcome) == []
    assert psutil.Process().children(recursive=True) == []
    for sample in outcome.log.samples or []:
        record = sample.store.get(STORE_KEY)
        if record is not None:
            assert not Path(record["directory"]).parent.exists()
