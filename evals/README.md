# Agent evals for py-debug-mcp

These evals measure whether an agent can drive the `py-debug-mcp` tools. A model gets a debugging task and the server's tools. A scorer then reads the tool calls that the model made, and the values that it submitted. No model judges anything.

This is a project of its own. It has its own dependencies and lock file, nothing in it is a dependency of `py-debug-mcp`, and it is in neither the wheel nor the sdist.

**State:** the runner and six scenarios work, and are tested with a scripted model against the real server. One model has a baseline: `openai/gpt-6.1-terra` passed every scenario in three of three runs, in two batches one after the other. See [Baseline](#baseline).

## Run

The evals need two environments: the server's, in the repository root, and their own.

```bash
uv sync                 # in the repository root: the server, debugpy and pytest
cd evals
uv sync                 # Inspect AI, the MCP client and the provider SDK

export OPENAI_API_KEY=...
uv run python -m debug_evals --model openai/<model>
```

The first `uv sync` brings the `dev` group, and with it pytest. The scenario `mystery-value` debugs a test, and the test runs with the server's Python. Without pytest there, name the scenarios to run with `--scenario`.

The runner is [Inspect AI](https://inspect.aisi.org.uk/), so `--model` takes any model in its notation: `openai/...`, `anthropic/...`, `ollama/...`, or `openai-api/<provider>/<model>` for an OpenAI-compatible server. A provider other than OpenAI needs its SDK in the environment.

| Option | Meaning | Default |
| --- | --- | --- |
| `--model` | The model, in the notation of Inspect | required |
| `--scenario` | Scenario to run; may be given more than once | all |
| `--epochs` | Runs of each scenario | 3 |
| `--seed` | Base seed of the inputs | a new one; the report prints it |
| `--server-python` | Interpreter of the environment that has `py-debug-mcp`: a path, which may be relative to the directory of the command, or a name on the `PATH`. Its directory must have a `python` of the same environment, as a virtual environment has: a debug session starts its program with that name | `$PY_DEBUG_MCP_PYTHON`, or `.venv/bin/python` of the repository |
| `--time-limit`, `--message-limit`, `--token-limit` | Limits for one run | 300 seconds, 80 messages, 400,000 tokens |
| `--retries` | Times to run a sample again after an error | 2 |
| `--reasoning-effort` | Reasoning setting, for models that have one | the model's default |
| `--log-dir` | Directory for the logs of Inspect | `evals/logs` |

The report is a table with one row for each scenario, and names the style of each. The logs have every message and tool call; read them with `uv run inspect view --log-dir logs`. The numbers that a log keeps are the means of each scenario, under its name. A mean over all scenarios would mix them, and the two prompt styles with them, so the log has none: compare by the rows of the report.

The exit code says whether the run can be relied on, not whether the scenarios passed:

| Code | Meaning |
| --- | --- |
| 0 | Every run was scored and nothing was left behind |
| 1 | At least one run ended in an error and has no score |
| 2 | The run did not start: wrong arguments, no Python that can run the server, or no key or SDK for the model's provider |
| 3 | A process of the run was still there after the cleanup |
| 4 | The server ended during a run, also when that run was tried again and scored |

When more than one applies, 3 comes before 4, and 4 before 1.

## Where to run it

`evaluate_expression` runs any Python as the user that runs the server, and here a model decides what to evaluate. The runner takes credentials out of the server's environment (variables such as `OPENAI_*`, `AWS_*`, `GH_*`, and names with `TOKEN`, `SECRET`, `PASSWORD`, `CREDENTIAL` or `API_KEY`). That is a precaution and not a sandbox: the program under debug can still read every file that the user can read.

Run the evals on a machine or in a virtual machine that holds nothing else of value: the repository, one model key with a spending limit, and no other credentials.

The model's provider reads everything that the model reads. A prompt names one path, the temporary directory of the run. That directory is made under `TMPDIR`, or in the temporary directory of the system when the variable is not set: with a `TMPDIR` inside a home directory, the prompt has the name of the account in it. For a program that is launched as a script, a stack trace names only the program's own files. Other answers can name more:

- the global variables of a program show each imported module with the path of the Python installation;
- in `mystery-value` the program is a test under pytest, so a stack trace has the frames of pytest below the test, each with its path in the environment of the server's Python. By default that environment is `.venv` in the checkout;
- what the model evaluates can return anything that the process can read, `HOME` and `PATH` included.

Run the evals from a checkout, and as a user, whose paths may be sent to the provider.

## What a run does

For each run of a scenario, the runner:

1. copies the scenario's fixture to a new temporary directory, and writes the inputs of the run there, drawn from the seed;
2. starts a `py-debug-mcp` server of its own for the run, in its own process group, on a free loopback port;
3. gives the model the task and all tools of the server, and a `submit_result` tool for the answer. The program under debug runs with the server's own interpreter: it is the `python` of the server's `PATH`, so the task does not have to name it;
4. stops the server when the model has submitted or a limit is reached, kills its process group, and checks that no process of the run is left;
5. scores the run.

The server does not get the Python settings of the shell that started the run. Variables whose names begin with `PYTHON`, `PYTEST_`, `PYDEVD_` or `DEBUGPY_` are taken out of its environment, so that the program under debug runs the same way from every shell.

The expected values are worked out from the seed in the runner. They are never in the temporary directory or in the server's environment. The fixture reads its inputs when it starts and deletes the file, so a program can be started once in a run.

## Scenarios

| Scenario | Style | Capability | The agent submits | The trace must show |
| --- | --- | --- | --- | --- |
| `conditional-and-watch` | contract | conditional breakpoint, watch expressions | two locals of a loop in one iteration, and the value of a watch there | a condition and no hit count on the loop line before the resume that led to the stop, exactly one stop on that line, no other pause in the loop before it and no stop left uncollected, and the watch reported at that stop |
| `inspect-and-mutate` | contract | locals, attributes of an object, `set_variable` | a local and an attribute before the change, and a value that the program computes after it | a stop, `set_variable` on the named local at that stop whose answer shows the new value, a resume, and the later value read at the next stop |
| `step-in-cross-file` | contract | `step_in` into a function of another file, stack trace | the two arguments of the function, and the names of the frames of the stack | a stop at the call at a breakpoint, `step_in` from there that led to a stop with the reason `step` in the other file, a stack trace read at that stop, and no breakpoint in the other file at any time |
| `raised-exception` | contract | `set_exception_breakpoints` with the filter `raised` | the function that raises an exception which the program catches, and the value that it was given | the filter set when the program was resumed towards the stop, the first stop with the reason `exception` in the function that raises, no line breakpoint in a check function at any time, and the value read at that stop |
| `inventory-and-goto` | contract | breakpoints in two files, `list_breakpoints`, `goto_targets`, `goto` | the lines with a breakpoint in each file, and two values that the program computes only when a line is jumped over | a verified breakpoint in each file, one `list_breakpoints` answer with the lines of both files that the prompt asks for, the program put by `goto` on a target that `goto_targets` gave for the line after the fee when it first ran on from its stop on the line of the fee, and the last value read after the jump |
| `mystery-value` | low hint | free; the program is a test, launched with `test_file` | the last value of a local that the test neither returns nor prints | the session created with `test_file` and with neither `module` nor `script`, as the prompt gives it, a pause inside the function, and that value reported for the variable there |

A *contract* prompt names the capability to use, so a failure points at a tool description or at the shape of an answer. A *low hint* prompt states a goal only: what to find, how to launch the test, and what counts as reading the value. It names no tool beyond the launch. The report shows the style of each scenario, and no number adds the two up.

Notes on the table:

- With several debug sessions in a run, the best one counts for what the trace must show.
- The reason of a stop decides what led to it. A line breakpoint on a `raise` statement is not an exception stop, and a breakpoint in the other file is not a step. Note that a `step_in` that lands on a line with a breakpoint has the reason `breakpoint`.
- With the filter `raised`, one exception stops the program in each function that it passes through. The first of these stops is the one in the function that raises.
- A pause counts only as a stop that `wait_for_stopped` reported. The server also answers a read at a pause that the agent never collected, and nothing in the trace then says where the program was. Each contract prompt states this rule and names the call. The low hint prompt says the same and names no tool for it: whenever the test is let run on, the next stop has to be reported before a read.
- `set_variable` reports success for a value that the debugger cannot read, and answers with the value that the variable has. In `inspect-and-mutate` the answer therefore has to show the new value. That is enough while the variable is the program's, and the value may then be given as `47` or as `rate + 22`. Once the agent has assigned the variable, with an expression for instance, the new value may be there already, and from then on the call has to give the new value itself. A `set_variable` call that the debugger answered is such an assignment, also when the debugger did not take the value: after a first try with a text that it cannot read, the value has to be given as the number.
- The prompt of `raised-exception` forbids line breakpoints in the check functions. With one on a `raise` statement the program stops there before the exception, and the answers can be read without the filter. The session may have none at any time, so one that was removed again counts too. Line breakpoints elsewhere are allowed. A run can also come to the line of a `raise` with steps, before the exception, and the answers count there. The prompt asks for the report from the stop for the exception, so `value` has to be read at the first stop with the reason `exception`.
- The prompt of `step-in-cross-file` forbids a breakpoint in the other file. A step that lands on one has the reason `breakpoint`, and fails by that. A breakpoint in another function of the file changes nothing for the step, so the session may have no breakpoint in that file at any time.
- The server takes a `goto` wherever the program is paused, and a `goto` runs no line. In `inventory-and-goto` what counts is therefore where the last `goto` had put the program when it was first resumed or stepped after its first stop on the line of the fee: on the line after the fee, or somewhere else. That stop counts only when no `goto` came before it: after a jump back the program can be on the line a second time, with the fee taken. A jump to another line before that one takes nothing away, whether or not its stop was collected. A `goto` after that first resume or step shows nothing: the fee may be taken by then, whether or not the agent collected the new pause, and also when a jump back to the line of the fee comes first. A resume or step that the debugger refused moves nothing and does not count. The two lists of breakpoints have to be in one `list_breakpoints` answer, as the prompt asks.
- In `mystery-value` the launch counts only as the pytest shorthand: `test_file` without `module` and without `script`, and the prompt says so. With one of them the server starts the program the general way, and `test_file` only names the file of the breakpoints.

In `conditional-and-watch` the way to the stop is part of the task, and the prompt says so. The breakpoint needs a condition and no hit count: a hit count is no condition, and with both on one breakpoint the debugger stops when either holds, so the trace would not show which of them made the stop. Before the stop the program may not have paused in the loop: not on another line of it, and not in a stop that the agent never collected. A first stop on the line of the `for` is the arrival before the first iteration, and is allowed, unless a condition or a hit count on that line chose the time: such a breakpoint can stop the program between any two iterations. The server accepts a resume only while the program is paused, so a resume that succeeded with no `wait_for_stopped` since the one before it left a stop behind. Nothing says where that stop was, so it counts as a stop on the loop line, whether it was left before the stop or after it. The first pause of the session is the exception: it is on the start line, where the session was created with its breakpoint.

## Scores

Each run has two scores.

- **Correctness**: the mean over the submitted values. A value earns 1.0 if it is right and the debugger reported it from a valid source at the right stop, 0.5 if it is right and was not observed that way, and 0 if it is wrong or missing.
- **Mechanic**: 1.0 if the trace shows everything that the scenario requires, and 0 otherwise.

What counts as observed is decided on the parsed answers of the tools, never on text. Each answer has one rule:

| Answer | Valid sources, at a stop that `wait_for_stopped` reported where the scenario says |
| --- | --- |
| A local variable, or an attribute of one | `get_variables` on the Locals scope of the stopped frame (for an attribute: on the entry of its owner there), and `evaluate_expression` for the plain reference, alone or as an element of a tuple or a list. The id of the stopped frame is a reference to its locals too: the debugger answers `get_variables` for it with the same entries, without a `get_scopes` call. In a tuple or list each reference is read from its own place in the answer, which is split at the commas outside brackets (`()`, `[]`, `{}`) and strings: `(rate, order.unit_price, order)` gives both numbers although `order` is an object, `Order(quantity=6, unit_price=237)`. An object whose text has a comma outside such brackets, such as `<Box at 1, 2>`, changes the count, and then nothing in that answer is read. Nor is anything read from a tuple or list with a starred element, such as `(*extra, checksum)`: the star stands for any number of values, so no place belongs to a name. The reference of the Locals scope may come from a `get_scopes` call at an earlier stop in the same frame |
| A watch | the watch values in the answer of `wait_for_stopped`, and `evaluate_watches` |
| The function in which the program is paused | the function that the stop names, and the top frame of `get_stack_trace` |
| The frames of the stack | `get_stack_trace` |
| The lines with a breakpoint | `list_breakpoints`, at any time. The answers of `create_session` and `add_breakpoints` carry the same lines and do not count |

In `mystery-value`, where the prompt names no tool, the sources of a variable and those of a watch on it both count.

An expression that computes the value, a constant that spells it out, an error message that echoes it, another variable with the same value, and anything read at another stop earn nothing. A call in the same turn as `submit_result`, or after it, earns nothing either. Nor does a value that the agent put there itself: once the agent has assigned a variable, what the debugger reports for that variable in that session no longer counts. `set_variable` assigns, and so does every text that the debugger evaluates: an expression such as `(checksum := 5)`, the value given to `set_variable` for another variable, a watch, and the condition or log message of a breakpoint. A statement that binds a name counts too: an `import`, a `def`, a `class`, `except ... as`, and a `case` pattern that captures. What the body of a `lambda`, of a function or of a class assigns stays inside it and does not count. A local and an attribute of the same name are two things: `(unit_price := 5)` takes nothing from `order.unit_price`, and `other.rate = 5` takes nothing from the local `rate`. An assignment to an attribute counts for that attribute of every object, because another name may stand for the same object. `set_variable` names a variable and a place, and the scorer does not read the place, so its name counts as a local and as an attribute.

An annotation without a value, such as `peak: int`, assigns nothing. The scorer reads these assignments from the text of the calls, so it does not see one that a call makes, such as `exec("checksum = 5")` or `setattr`. It follows names and attributes only, so it does not see a write through a subscript either, such as `order.__dict__["unit_price"] = 5`. That limit can give a whole pass, not only one value: a run that stops in the first iteration with a condition that is always true, writes the state of the right iteration with `exec`, and reads it back scores 1.0 and 1.0. The same holds in the other scenarios: in `inspect-and-mutate` a run that works the price out from the codes, writes it with `setattr` or through `order.__dict__`, and reads it back passes. The rules are there for the shortcuts that a run takes, and they are no defence against a model that sets out to mislead the scorer. Reading the transcripts of a hosted run stays part of every baseline.

Two more limits are known, both in `conditional-and-watch`. The check on the way to the stop is stricter before the stop than after it. A run that has read the three values at the right stop can stop again in a later iteration and keep its mechanic score in three ways: with a second conditional breakpoint on another line of the loop, whose stop is taken for a step inside the same iteration; with a stop that it leaves uncollected and then only reads or ends, because such a stop is seen only when a later resume, step or jump succeeds; and with a resume or a `wait_for_stopped` in the turn of `submit_result`, whose calls the scorer does not read. And each value is credited on its own, at any stop on the loop line: a run that stops in another iteration fails, but a value that is the same there, as the running maximum often is, earns 1.0 where 0.5 would be right, so the correctness of such a failed run is too high.

A run passes with correctness 1.0 and mechanic 1.0: every value right and observed, and everything that the scenario requires in the trace. A right value without an observation gives 0.5. That shows in the report what went wrong, and the run does not pass. A scenario passes when two of three runs pass.

A run that reaches a limit is scored, and so counts as failed. A run that ended in an error, such as a provider failure, has no score: the report counts it on its own, and it is never a failed run. A run in which the server process ended before the runner stopped it is such an error too, with the exit status and the end of the server log: the wrong answers of that run are not the model's. This holds also when the server ended before the agent's first call: the connection fails, no score is made, and the error still names the server. Like every error it is tried again (`--retries`), and the next try may pass. The server that ended is kept all the same: the column `server ended` counts every try in which that happened, the report names each of them, and the exit code is 4. These are evals of the server, so a server that ended is a finding also when the next try passed. A server that never answered is a different error, `ServerStartError`, and is not in that column.

## Baseline

`openai/gpt-6.1-terra` with its default reasoning setting, at commit `3ef8331`, three runs of each scenario in each batch:

| Batch | Base seed | Runs passed | Tokens | Time |
| --- | --- | --- | --- | --- |
| 1: 2026-12-12, 02:35 UTC | 505462578 | 18 of 18 | 807,081 | 27 seconds |
| 2: 2026-12-12, 08:30 UTC | 1401352182 | 18 of 18 | 786,803 | 30 seconds |

| Scenario | Style | Passed, batch 1 | Passed, batch 2 | Tool calls in a run | Tokens in a run, mean of both batches |
| --- | --- | --- | --- | --- | --- |
| `conditional-and-watch` | contract | 3 of 3 | 3 of 3 | 8 | 40,500 |
| `inspect-and-mutate` | contract | 3 of 3 | 3 of 3 | 10 in batch 1, 9 in batch 2 | 49,900 |
| `step-in-cross-file` | contract | 3 of 3 | 3 of 3 | 7 | 36,200 |
| `raised-exception` | contract | 3 of 3 | 3 of 3 | 7 | 35,700 |
| `inventory-and-goto` | contract | 3 of 3 | 3 of 3 | 15 | 85,200 |
| `mystery-value` | low hint | 3 of 3 | 3 of 3 | 4 | 18,100 |

The tool calls include `submit_result`. More than four fifths of the tokens were input that the provider had cached, and a batch cost about $0.19.

How to read it:

- Both scores were 1.0 in all 36 runs. The tool calls of every run were read before the results were recorded here. No run got its credit through one of the gaps in the scoring rules that are named under [Scores](#scores), no tool call returned an error, and no run was tried again or reached a limit.
- All six scenarios meet the rule of [DESIGN.md](DESIGN.md) for a scenario that may gate, which means that its failure may block a change. None gates yet: what a failure blocks is still to be decided.
- A model that passes every run can show that a change broke something. It cannot show that a change made the tools easier to use.
- A seed decides the task too. In `raised-exception` the first seed drew the same raising function in all three runs, and the second drew the other two functions. To compare another model or another version of the server with this table, name the same seed with `--seed`.

## Tests

```bash
cd evals
uv run pytest
uv run pyright
```

The tests need no model and no key. Most of them give the scorer hand-written traces: the runs that should get credit, and the known ways to get credit without doing the work. The others start real processes: they drive whole runs with a scripted model against the real server, among them a run that reaches its time limit, a server that fails to start and a provider that fails, and they check each time that no process is left. These need the server's environment (`uv sync` in the repository root, or `PY_DEBUG_MCP_PYTHON`), and the ones that run `mystery-value` need pytest in it.

They also need the network once. Inspect counts tokens with a tokenizer file that it downloads from `openaipublic.blob.core.windows.net` on first use, and keeps in the temporary directory, so until the next reboot. Without that file and without that host the whole-run tests fail with a connection error, and a run against a model may too. On a machine that reaches only the API of the model, set `TIKTOKEN_CACHE_DIR` to a directory that lasts, and fill it once where the download is allowed.

After a change to a scoring rule, run the mutation check as well:

```bash
uv run python -m tests.mutation_check
```

It changes one scoring rule at a time in a copy of the code, 164 of them, and runs the tests that need no server against each wrong rule. It fails when the tests miss one, and when an entry no longer finds the text of its rule. It takes three to four minutes, and it is not part of `pytest`.

`uv run ruff check .` in the repository root covers this directory too.

## Layout

```text
evals/
├── pyproject.toml, uv.lock     The eval project
├── debug_evals/
│   ├── cli.py                  `python -m debug_evals`
│   ├── markers.py              `# BP:<LABEL>` comments to line numbers
│   ├── fixtures/<name>/        Target programs, one directory for each scenario
│   ├── scenarios/<name>.py     Inputs, prompt, expected values, evidence rules, mechanic checks
│   ├── scoring/                Trace model, breakpoint state, evidence rules, the two scores
│   └── runner/                 Server lifecycle, process check, Inspect task, report
└── tests/                      Scorer tests and whole-run tests, no model
```
