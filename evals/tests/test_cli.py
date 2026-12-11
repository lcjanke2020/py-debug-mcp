import os
import shutil
import sys
from pathlib import Path

import pytest

from debug_evals.cli import (
    EXIT_NOT_STARTED,
    REPOSITORY,
    SERVER_PYTHON_VARIABLE,
    absolute_python,
    check_server_python,
    default_server_python,
    main,
    parse_arguments,
)


def test_the_server_python_comes_from_the_variable_or_from_the_repository(monkeypatch):
    monkeypatch.delenv(SERVER_PYTHON_VARIABLE, raising=False)
    assert default_server_python() == str(REPOSITORY / ".venv" / "bin" / "python")
    assert (REPOSITORY / "pyproject.toml").read_text().count('name = "py-debug-mcp"') == 1

    monkeypatch.setenv(SERVER_PYTHON_VARIABLE, "/other/venv/bin/python")
    assert default_server_python() == "/other/venv/bin/python"
    assert parse_arguments(["--model", "mockllm/model"]).server_python == "/other/venv/bin/python"


def test_the_defaults_give_three_runs_of_every_scenario():
    options = parse_arguments(["--model", "mockllm/model"])
    assert (options.epochs, options.scenario, options.seed, options.retries) == (3, None, None, 2)


@pytest.mark.parametrize(
    ("argument", "value", "problem"),
    [
        ("--epochs", "0", "0 is less than 1"),
        ("--epochs", "-1", "-1 is less than 1"),
        ("--epochs", "three", "'three' is not a whole number"),
        ("--time-limit", "0", "0 is less than 1"),
        ("--message-limit", "0", "0 is less than 1"),
        ("--token-limit", "-5", "-5 is less than 1"),
        ("--retries", "-1", "-1 is less than 0"),
    ],
)
def test_a_number_that_gives_no_run_is_a_wrong_argument(capsys, argument, value, problem):
    with pytest.raises(SystemExit) as stopped:
        main(["--model", "mockllm/model", argument, value])
    assert stopped.value.code == EXIT_NOT_STARTED
    assert f"argument {argument}: {problem}" in capsys.readouterr().err


def test_no_retry_is_a_number_of_retries():
    assert parse_arguments(["--model", "mockllm/model", "--retries", "0"]).retries == 0


def test_a_relative_python_becomes_a_whole_path_and_stays_the_link_that_it_is(tmp_path, monkeypatch):
    """The interpreter of a virtual environment is a link.  Python finds the environment through it, so the link is not followed."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "python").symlink_to(sys.executable)
    monkeypatch.chdir(tmp_path)
    whole = os.path.join(os.getcwd(), "bin", "python")
    assert absolute_python("bin/python") == whole
    assert absolute_python("./bin/../bin/python") == whole
    assert absolute_python(whole) == whole
    assert os.path.islink(absolute_python("bin/python"))


def test_a_python_named_without_a_directory_is_looked_up_as_a_shell_does_it(tmp_path, monkeypatch):
    (tmp_path / "python-of-this-test").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', os.defpath)}")
    assert absolute_python("python-of-this-test") == str(tmp_path / "python-of-this-test")
    # Nothing is made up for a name that is not there.  The check then says that it cannot be run.
    assert absolute_python("no-python-of-this-test") == "no-python-of-this-test"
    assert "No such file" in (check_server_python(absolute_python("no-python-of-this-test")) or "")


def test_a_name_that_is_found_through_a_relative_entry_of_the_path_becomes_a_whole_path(tmp_path, monkeypatch):
    """`shutil.which` answers with the entry as it is written.  In the directory of a sample, a relative answer names another file."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "python-of-this-test").write_text("#!/bin/sh\n")
    (tmp_path / "bin" / "python-of-this-test").chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin" + os.pathsep + os.environ["PATH"])
    assert shutil.which("python-of-this-test") == "bin/python-of-this-test"
    assert absolute_python("python-of-this-test") == str(tmp_path / "bin" / "python-of-this-test")


def environment_with_python3_only(server_python: str, directory: Path) -> str:
    """Make a second door to the environment of the server: a directory that has `python3` and no `python`.  Return its interpreter."""
    environment = Path(server_python).parent.parent
    if not (environment / "pyvenv.cfg").is_file():
        pytest.skip("the interpreter of the server is not the one of a virtual environment")
    (directory / "bin").mkdir(parents=True)
    for name in ("lib", "pyvenv.cfg"):
        (directory / name).symlink_to(environment / name)
    (directory / "bin" / "python3").symlink_to(server_python)
    return str(directory / "bin" / "python3")


def test_a_python_whose_directory_has_no_python_is_refused(server_python, tmp_path, monkeypatch):
    """A debug session starts its program with `python`.  Without one beside the interpreter, the path of the shell decides which Python that is."""
    python3 = environment_with_python3_only(server_python, tmp_path / "environment")
    # The interpreter itself can run the server.  What `python` is on the rest of the path, if anything, is another matter.
    problem = check_server_python(python3)
    assert problem is not None
    assert problem.startswith("a debug session starts its program with the command `python`, and on the path of the server that is ")
    assert "not this interpreter" in problem

    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert "that is nothing, not this interpreter" in (check_server_python(python3) or "")


def test_a_python_beside_the_interpreter_makes_it_one_that_sessions_can_use(server_python, tmp_path):
    python3 = environment_with_python3_only(server_python, tmp_path / "environment")
    (tmp_path / "environment" / "bin" / "python").symlink_to(server_python)
    assert check_server_python(python3) is None


def test_the_command_ends_before_any_run_when_sessions_would_start_another_python(server_python, capsys, tmp_path):
    python3 = environment_with_python3_only(server_python, tmp_path / "environment")
    with pytest.raises(SystemExit) as stopped:
        main(["--model", "mockllm/model", "--server-python", python3, "--scenario", "conditional-and-watch", "--log-dir", str(tmp_path / "logs")])
    assert stopped.value.code == EXIT_NOT_STARTED
    assert (
        f"{python3} cannot run the server and the programs of the scenarios: a debug session starts its program with the command `python`"
        in capsys.readouterr().err
    )
    assert not (tmp_path / "logs").exists()


def test_a_python_that_can_run_the_server_has_no_problem(server_python):
    assert check_server_python(server_python) is None


def test_a_python_without_a_module_that_a_scenario_needs_is_named_with_its_problem(server_python):
    assert "No module named 'no_such_module_of_a_scenario'" in (check_server_python(server_python, ["no_such_module_of_a_scenario"]) or "")
    assert check_server_python(server_python, ["json"]) is None


def test_a_python_without_the_server_is_named_with_its_problem(tmp_path):
    """The eval environment has neither `debugpy` nor `py-debug-mcp`."""
    assert "No module named" in (check_server_python(sys.executable) or "")
    assert "No such file" in (check_server_python(str(tmp_path / "no-python")) or "")


def test_a_program_that_fails_and_says_nothing_is_named_with_its_status():
    """The check reads the last line of what the interpreter says.  A program that is no Python may say nothing."""
    silent = shutil.which("false")
    if silent is None:
        pytest.skip("this machine has no `false` command")
    assert check_server_python(silent) == "it ended with status 1 and said nothing"


def test_the_check_runs_the_python_as_the_server_is_run_and_not_with_the_path_of_the_shell(tmp_path, monkeypatch):
    """The server does not get `PYTHONPATH`, so a module that only that path has does not count."""
    for module in ("debugpy", "py_debug_mcp"):
        (tmp_path / f"{module}.py").write_text("", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    assert "No module named" in (check_server_python(sys.executable) or "")


def test_the_command_ends_before_any_run_when_no_python_can_run_the_server(capsys, tmp_path):
    with pytest.raises(SystemExit) as stopped:
        main(["--model", "mockllm/model", "--server-python", sys.executable, "--log-dir", str(tmp_path / "logs")])
    assert stopped.value.code == EXIT_NOT_STARTED
    assert f"{sys.executable} cannot run the server and the programs of the scenarios: " in capsys.readouterr().err
    assert not (tmp_path / "logs").exists()


def test_the_command_names_a_relative_python_by_its_whole_path(capsys, tmp_path):
    relative = os.path.relpath(sys.executable)
    assert not os.path.isabs(relative)
    with pytest.raises(SystemExit) as stopped:
        main(["--model", "mockllm/model", "--server-python", relative, "--log-dir", str(tmp_path / "logs")])
    assert stopped.value.code == EXIT_NOT_STARTED
    assert f"{os.path.abspath(relative)} cannot run the server and the programs of the scenarios: " in capsys.readouterr().err


def test_an_unknown_scenario_is_a_wrong_argument(capsys):
    with pytest.raises(SystemExit) as stopped:
        main(["--model", "mockllm/model", "--scenario", "nope"])
    assert stopped.value.code == EXIT_NOT_STARTED
    assert "invalid choice: 'nope'" in capsys.readouterr().err


def test_the_command_ends_before_any_run_when_the_provider_has_no_key(server_python, capsys, monkeypatch, tmp_path):
    """Inspect refuses to make a client for OpenAI without a key.  Nothing is sent anywhere."""
    for name in ("OPENAI_API_KEY", "AZUREAI_OPENAI_API_KEY", "AZURE_CLIENT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    with pytest.raises(SystemExit) as stopped:
        main(
            [
                "--model",
                "openai/no-such-model",
                "--server-python",
                server_python,
                "--scenario",
                "conditional-and-watch",
                "--epochs",
                "1",
                "--log-dir",
                str(tmp_path / "logs"),
            ]
        )
    assert stopped.value.code == EXIT_NOT_STARTED
    assert "OPENAI_API_KEY" in capsys.readouterr().err
