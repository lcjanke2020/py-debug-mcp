# Agent evals for py-debug-mcp: design and plan

Status: phase 0 is implemented (`tests/test_demo_walkthrough.py` and `tests/bp_markers.py`). Phase 1 is implemented: the runner, the scenario `conditional-and-watch`, its scorer and their tests are in `evals/`. Its run against the OpenAI API (`openai/gpt-6.1-terra`, 2026-12-09) passed three of three, with the same eight tool calls in each run. The prompt of that run did not yet say which reads count. A hosted model has not yet failed a run, so what withholds credit is shown by scripted runs and hand-written traces only. Phase 2 is implemented: the other five scenarios, their scorers and their tests, and one evaluation that runs all six. Phase 3 has begun: the baseline on the OpenAI API is recorded in `README.md`, with three of three runs passed for each of the six scenarios in two consecutive batches. The Anthropic API and the local models have not run yet, and everything from phase 4 on is still the plan. This document is the design reference of `evals/`.

## What the evals answer

The tests under `tests/` prove that the server does what its code says, without a model. They cannot answer a different question: **can a model read the tool descriptions, drive a debugging workflow over several turns, and report values that it observed through the debugger?** A change to a tool description, an error message or a response shape can break that while every unit test stays green.

Goals:

- Detect regressions in how well agents can use the tool surface.
- Compare models and clients (hosted APIs, local models, and later agent command-line clients).
- Keep one scenario cheap to run alone while editing a tool description.

Not goals:

- Measuring a model's general debugging skill.
- A gate on every pull request that costs money or depends on a model's mood.

## Two tiers

| | Tier 1: deterministic walkthrough | Tier 2: agent evals |
| --- | --- | --- |
| Question | Do the core workflows hold up across one long session? | Can a model use the tools? |
| Where | `tests/` | `evals/` |
| Runs | Every pull request | On demand, and before a release |
| Model | None | Yes |
| Cost | None | Paid, or local compute |

### Tier 1

One test that connects a real MCP client to a server subprocess and walks all ten stations of the bundled demo (`src/py_debug_mcp/demo/test_debugger_demo.py`) in a single session. It includes `set_variable`, `goto`, `pause`, logpoints, watches and breakpoints in two files, and it asserts on structured response fields, such as `verified` and `bound_line` for each breakpoint. It calls every tool that the server offers, and it fails when the server offers a tool that the walk does not call.

It needs a marker resolver for `# BP:<LABEL>` comments. The resolver uses `tokenize`, accepts only real comment tokens, and requires exactly one definition of each label in the file where the label is expected. A plain text search is not enough: the demo's docstring quotes marker text, so a deleted marker could still resolve, to the wrong file.

The demo is a pytest file, and pytest rewrites its `assert` statements when it imports the file. Phase 0 found that this does not get in the way: the breakpoints are verified, at the lines requested, on Python 3.14 and on 3.15. The session needs no `--assert=plain`.

### Tier 2

A small set of independent scenarios. Each one starts its own server and its own debug session against a small fixture, so no scenario can damage another, any scenario can run alone, and scenarios can run in parallel.

## Layout

```text
evals/
  DESIGN.md                this document
  README.md                how to run
  pyproject.toml           separate project: inspect-ai, mcp and provider SDKs
  debug_evals/             the code, as one importable package
    cli.py                 `python -m debug_evals`
    markers.py             `# BP:<LABEL>` comments to line numbers
    fixtures/<name>/       small target programs, one directory per scenario
    scenarios/<name>.py    inputs, prompt, expected values, evidence rules and mechanic checks
    scoring/               trace model, breakpoint state, evidence rules, the two scores
    runner/                server lifecycle, process check, Inspect task, report
  tests/                   scorer tests and whole-run tests, no model; the mutation check
```

`evals/` is a separate project with its own lock file. Nothing in it is a dependency of `py-debug-mcp`, and it is in neither the wheel nor the sdist.

The two projects do not share an environment either. The eval project resolves `mcp` 2.x, and the server needs `mcp<2`. The runner never imports the server: it takes the path of the interpreter of the server's environment, and starts the server with it. The program under debug runs with that interpreter too (see "Launch contract").

`markers.py` repeats the resolver of `tests/bp_markers.py`, because the two projects share no code.

Lint and types: the repository's `ruff check .` covers `evals/` with the root rules, because ruff needs no installed dependencies. The root pyright run excludes `evals/`, whose imports are not installed in the root environment; the eval project runs pyright and its own unit tests in a separate CI job that uses no model and no key.

## Runner: Inspect AI

The runner is [Inspect AI](https://inspect.aisi.org.uk/) (MIT licence). It was chosen over a harness of our own because it already provides the parts that are expensive to write and to maintain:

| Need | Inspect feature |
| --- | --- |
| Connect to the server | `mcp_server_sse(url=...)`, and `mcp_server_http` once the server offers streamable HTTP. Inspect marks the SSE client as deprecated, so the eval project pins the Inspect version. The `mcp` package must be installed next to `inspect-ai`. |
| Hide tools from the model | `mcp_tools(server, tools=[...])` |
| Agent loop | `react(tools=[...])` with `submit_result` as its submit tool |
| Hosted and local models | `openai/...`, `anthropic/...`, `ollama/...`, and `openai-api/<provider>/<model>` for any OpenAI-compatible server |
| Limits | time, tokens, turns, messages and cost for each sample |
| Trials | epochs |
| Traces | one log file for each run, and a viewer (`inspect view`) |
| One scenario alone | `--sample-id` in Inspect. The command line here has `--scenario`, which can be given more than once, and passes Inspect only the chosen scenarios. |

The server's port is known only after the server of a sample has started. The MCP connection is therefore created inside a solver for each sample, not when the task is defined.

Alternatives considered:

- **A harness of our own over the provider SDKs.** It would have to maintain provider adapters, retries, traces and cost accounting, which is most of the code of such a harness. It was the fallback in case the spike of phase 1 failed, and the spike held.
- **Pydantic Evals with Pydantic AI.** It can do the job. Tool calls reach an evaluator through OpenTelemetry spans, which is one more layer between the scorer and the evidence.
- **Promptfoo.** A Node tool configured in YAML. The scorers here are Python, and the project is Python.

What phase 1 settled, with Inspect 0.3.296:

- **The scorers read transcript events.** A `ToolEvent` has the arguments of a call, its result, its error, and the id of the assistant message that issued it. `state.messages` is not needed.
- **Inspect executes every call of a turn that has `submit_result` in it**, those before the submission and those after it. The first draft expected them not to run. None of them can have informed the submission, because the model issued them before it saw any answer of that turn. The scorer therefore drops every call of the turn of the first successful `submit_result`, and every later call.
- **The tools of an MCP server run one at a time**, in the order in which the model gave them, also when a turn has several calls. The order of the trace is the order of execution.
- **`Task(cleanup=...)` is not a reliable place to detect leftovers.** In the first review, a cleanup callback that raised an exception left the run's status at success. The runner stops the server in the solver, in a `finally` block that is shielded from the cancellation of a time limit, and the proof that nothing is left comes from outside Inspect (see "Server and safety").
- **A run that reaches a limit is scored; a run that ends in an error is not.** After a time or message limit the scorer runs, and the run counts as failed. After an error (the provider, the server) the sample has an error and no score, and the mean over the epochs leaves it out. The report counts such runs in a column of their own.

## A scenario

A scenario is one Python file that declares:

- **Fixture**: a directory under `fixtures/`. The runner copies it to a temporary directory for each sample.
- **Seed**: the runner draws input values from a seeded random generator and writes them to a file in that temporary directory. The seed is recorded, so a run can be repeated. Where the scorer tells by the answers where the program stopped, the draw has to give answers that name the place: in `conditional-and-watch`, about one draw in 150,000 gave another iteration the same three values as the target, and such a seed now takes its next draw.
- **Prompt**: the task. The agent has no tool that reads files, so the prompt carries the fixture source with line numbers. Marker comments are resolved to line numbers by the runner. The prompt also gives the launch arguments that the fixture needs (see "Launch contract").
- **Expected values**: computed by the runner from the seed. They never enter the temporary directory or the server's environment.
- **Evidence rules**: for each answer, where a valid observation comes from.
- **Mechanic checks**: what the trace must show.
- **Answer**: the agent calls a `submit_result` tool with named values. That ends the sample.

### Inputs are not answers

`evaluate_expression` runs any Python in the program under debug, and the prompt shows how the fixture gets its input. An agent could read the input file directly and never debug anything. Three rules close that:

1. A small bootstrap in each fixture reads the seed file and deletes it before the code under study runs. Seeds are not passed in environment variables. A consequence that phase 1 found: the program can be started only once in a run, so an agent that launches it without the breakpoint has no second try. Every prompt says so. The rule stays (decided on 2026-12-09), although the evidence rules alone would keep unobserved values from passing: they score 0.5, with or without the deletion.
2. Every answer is a value that the program derives at run time (loop state at a given iteration, a value after a mutation, the argument of a call), not a raw input.
3. An observation counts only when it comes from the source that the answer's evidence rule names, at the stop that the rule names. Reading an input by another route earns nothing, and a scorer test covers exactly that case.

### Launch contract

`create_session` uses `["uv", "run", "--"]` as its default runner. A fixture copied to a temporary directory has no project file, so the default would fail or start resolving an environment. Each prompt therefore states `cwd` and `runner=[]`. Launch friction in the first turn is not what these scenarios measure.

A prompt does not name an interpreter. `create_session` launches with `python` when it is given none, and the runner puts the directory of the server's own Python first on the server's `PATH`, so that `python` is an interpreter that has `debugpy`. The first version of phase 1 named the interpreter's path in the prompt. That path is inside the checkout by default, and the provider of the model reads every prompt.

`create_session` takes breakpoint lines without conditions. A scenario about a conditional breakpoint therefore has a line before the loop for the first stop.

### Prompt styles

Every scenario states one of two styles, and a report never mixes them into one number:

- **Contract**: the prompt names the capability to use ("stop only on the iteration where ..."). A failure points at a tool description or a response shape. The prompt also says which reads count: the variables of the frame, the name alone, or a tuple of names. The scorer has that rule, and the first prompts did not state it: a dictionary of two values, read at the right stop with the mechanic whole, failed the run.
- **Low hint**: the prompt states a goal only. A failure may be the model's.

A low hint prompt still says three things: what to find, how to launch the program (the launch contract above), and what counts as reading the value. It names no tool beyond the launch, and the scorer asks for that launch, because a launch by another route would hide a fault of the one that the prompt gives. The third point is there because the scorer has a rule, and a model that was never told the rule would fail by it without a reason that the trace could show: with a logpoint, or with an expression that computes the value.

The log that Inspect writes follows the same rule. It keeps the means of each scenario under the name of the scenario, and no mean over all of them: that number would mix the scenarios and the two styles, and a reader of the viewer could take it for a result. A comparison uses the rows of the report.

## First scenarios

| Scenario | Style | Capability | The agent submits | The trace must show |
| --- | --- | --- | --- | --- |
| `inspect-and-mutate` | contract | locals, object attributes, `set_variable` | a local and an attribute before the change, and a later value that depends on it | a stop, then `set_variable` on the named variable in the Locals scope of the stopped frame, whose answer shows the new value, then a resume, then the later value read at the next stop |
| `step-in-cross-file` | contract | `step_in` into another module, stack trace | the callee's arguments and the names of the frames | a breakpoint at the call site, a stop there, `step_in`, then a stop with reason `step` in the helper file, then a stack trace whose top frame is in the helper file, and no breakpoint in the helper file at any time in that session |
| `conditional-and-watch` | contract | conditional breakpoint, watch expressions | loop state at the target iteration and the watch value | a condition and no hit count on the target line when the program was resumed towards the stop, exactly one stop on that line and at a breakpoint, no other pause in the loop before it and no stop left uncollected, and the watch reported at that stop |
| `raised-exception` | contract | `set_exception_breakpoints(["raised"])` | the offending input and the raising function | the filter set, and not cleared again, when the program was resumed towards the stop, the first stop with reason `exception` in the raising function, no line breakpoint in a check function at any time in that session, and the value read at that stop |
| `inventory-and-goto` | contract | breakpoints in two files, `list_breakpoints`, `goto_targets`, `goto` | the lines with a breakpoint in each file, and two values that only the jump can produce | breakpoints verified in both files, one successful `list_breakpoints` call that returns the lines of both files that the prompt asks for, the program put by `goto` on a target that `goto_targets` returned for the line after the line to skip, when it was first resumed or stepped after its first stop on that line, and the last value read at a stop after the jump |
| `mystery-value` | low hint | free; the program is a test, launched with `test_file`, the pytest shorthand | the last value of a local that the test neither returns nor prints | the session created with `test_file` and with neither `module` nor `script`, a pause inside the function, and at least one valid observation of that value there |

Notes on the table:

- **Watch value.** `wait_for_stopped` returns the values of configured watches in `data.watches`. Both routes are valid: a watch added before the resume and read from the stop response, or `evaluate_watches` after the stop. The same text given to `evaluate_expression` is not a watch.
- **Condition.** "Before the resume" is judged on the state of the breakpoints when the resume was called, replayed from the breakpoint calls of the session as the server applies them. A condition that was removed again, or set on the same line number of another file, is not there. A hit count is not a condition, and the prompt says so: the description of `hit_conditions` ("stops on the third hit only") reads much like the task, and a run must not fail by a rule that it was not told. A breakpoint that has a hit count beside its condition fails the check too. With both, the debugger stops when either holds: in a review, the condition `False` with the hit count of the iteration stopped there once and had full marks. The trace cannot show which of the two made a stop, so the loop line may have no hit count when the program is resumed. The scorer does not read what the condition says. The values decide: the state of the loop on that line differs from one iteration to the next, and a value that the agent assigned itself does not count.
- **The way to the stop.** The prompt of `conditional-and-watch` forbids a stop in another iteration, so the check on the stop also looks at how the program came there. Before the stop, no collected stop of the session may be on a line of the loop. A first one on the line of the `for` is taken to be the one before the first iteration, where the program is once, and is allowed: a run may step there, or stop there with a plain breakpoint, and set its condition from there. It is not allowed when the line had a condition or a hit count at the resume before that stop. Such a breakpoint chooses the time: in a review, a hit count on that line stopped the program just before the right iteration, and the loop line then needed only the condition `True`. And no stop may have been left uncollected. The server accepts a call that sets the program running only while the program is paused, and it drops a stop that was never collected when the next such call comes. A resume that succeeded with no `wait_for_stopped` since the one before it therefore left a stop behind, which the trace does not have: in a review, a run that went through the first iterations that way and collected only the last stop had full marks. Nothing says where such a stop was, so it counts as a stop in the loop, and the prompt tells the agent to collect the stop after every resume and every step. One of them is known: the first pause of a session that was created with the breakpoint on the start line is on that line. After `goto` the program is paused where the jump put it, so a resume from there leaves no stop behind. After the stop, a second stop on the loop line fails the check, and so does a stop that was left uncollected: it counts as one on that line. With a condition that holds once, the program runs to its end after the stop and the server refuses every further resume, so a run that keeps the rules leaves no such stop. A collected stop on another line after the stop, such as a step to the next line, is still in the same iteration and costs nothing.
- **Sessions.** The mechanic checks are about one course of events: a stop, what was done there, and where the program stopped next. They are therefore judged within one session, and with several sessions in a run the best one counts. The evidence for an answer is looked for in every session. The inputs are deleted at the first start, so a second session cannot show the values, and a breakpoint inventory counts from whichever session listed it.
- **Inventory.** `add_breakpoints` already returns the inventory. Listing is the capability under test, so the `list_breakpoints` call is required. The prompt asks for both lists from one answer, so one answer has to have the lines of both files: in a review, a run listed one file, added a breakpoint to it, listed again, and submitted the first list of the one file with the second list of the other.
- **Stop reasons.** A line breakpoint inside the raising function, or a breakpoint in the helper followed by a `step_in` that does nothing, must not satisfy the exception and step scenarios. The reason field of the stop decides.
- **One exception, several stops.** With the `raised` filter, an exception stops the program in every function that it passes through: where it is raised, and then at the call in each caller, up to the one that handles it. All of these stops have the reason `exception`. The scenario asks for the first one, whose top frame is the raising function, and the scorer does not count the later ones as further exceptions.
- **`set_variable` is judged by its answer.** The debugger answers success, with the old value in `data.body.value`, when it cannot evaluate the value text, and it answers success for a name that does not exist. The check therefore reads the value that the answer reports. The answer proves the change while the variable is the program's: the debugger evaluates the value text, so `47` and `rate + 22` are the same change. Once the agent has assigned the variable, the answer proves nothing: a review reproduced a pass in which the run changed the local through `evaluate_expression("(rate := 9)")` and then called `set_variable` with the text `rate +`, which the debugger cannot evaluate, and the answer showed the value that the expression had put there. From the first assignment on, the call therefore has to give the new value itself. A `set_variable` call that the debugger answered counts as an assignment, whether the value was taken or not. An earlier form of the rule asked for the new value as the argument in every case, and a review showed that a run which gave `rate + 22` to an untouched variable failed by it. A change through an expression alone reaches the local too; it gives the later value and not the mechanic.
- **A step onto a breakpoint.** A `step_in` that lands on a line with a breakpoint stops with the reason `breakpoint`. The prompt of `step-in-cross-file` therefore forbids a breakpoint in the helper file. The reason of the stop shows only a breakpoint that the step lands on. In a review, a breakpoint in one of the three functions of the helper passed the two runs of three that called another function. The mechanic therefore asks that the session never had a breakpoint in the helper file.
- **Where the values of `raised-exception` count.** On the line of the `raise` statement, whatever stopped the program there: it is on that line only when the check fails. The mechanic is what asks for the filter and for the exception stop, so line breakpoints on the `raise` statements give right, observed values and do not pass. That holds also when the filter is set beside them or after them, and the program then stops for the exception as well: the prompt forbids line breakpoints in the check functions, and the mechanic asks that the session never had one, from the `def` of a check to the end of its body, removed again or not. In a review, a run read both answers at such a breakpoint, set the filter only then, resumed into the exception stop on the same line, and had full marks. Line breakpoints outside the checks are allowed. A run can also come to the line of the `raise` with no breakpoint in a check: in a review, a run stopped at the call with a conditional breakpoint, stepped in and over, read both answers at the stop of the step, set the filter only then, and had full marks. The prompt asks for the report from the stop for the exception, so the mechanic asks that `value` was read at the first stop with the reason `exception`.
- **The stop of a jump.** After `goto`, `wait_for_stopped` reports a stop with the reason `goto`, and the program can also be resumed at once without it. The scorer asks that the value was read at a stop after the jump, and not for a stop that reports the jump. It does ask where the program was when it ran on: a `goto` back from the last line goes to the same target, runs the rest again with the fee taken, and skips nothing. The program stops first on the line of the fee, and from that stop only a `goto` moves it without running a line. The server takes a `goto` wherever the program is paused. What counts is therefore where the last `goto` had put the program when it was first resumed or stepped after that stop: on a target for the line after the fee, or somewhere else. A `goto` that comes after that resume or step shows nothing, because the fee may be taken by then. In reviews, a run stepped over the line of the fee, did not collect that stop, jumped from the next line to itself, put the fee back with an assignment, and passed; another collected the stop of the step, jumped back to the line of the fee and over it, and kept the mechanic. A jump to another line before the right one runs nothing and takes nothing away, whether or not its stop was collected: an earlier form of the rule took the stop of such a jump for the place of the next one, and failed that run. A resume or step that the debugger refused moves nothing and does not count. The first stop on the line of the fee is the stop before the fee only when no `goto` came before it: after a jump back the program can be on that line a second time, by the jump itself or at its breakpoint, with the fee taken. A `goto` to a target id that `goto_targets` did not return is refused by the debugger. A `goto_targets` call with no `file`, or with an empty one, is for the first file of the session, which is the program here, and the scorer reads the call as the server does. A `goto` from a stop where a local variable of the function is not assigned yet makes Python warn. In a program that treats warnings as errors that jump fails, with an empty error message, and the program ends. The runner keeps `PYTHONWARNINGS` out of the server's environment (see "Server and safety"), so a fixture runs with the default filter.
- **A pause is a stop that was reported.** The scorer knows where the program is paused only from the answer of `wait_for_stopped`. The server answers a read at a pause that the agent never collected all the same: after a resume, a read with the frame id of the stop before, or with one from `get_stack_trace`. Such a read earns nothing and the mechanic does not see the pause, in every scenario. A model must not fail by a rule that it was not told, so each contract prompt of phase 2 states it in the same sentence and names `wait_for_stopped`, as the prompt of `conditional-and-watch` does in its own words. The prompt of `mystery-value` says it without a tool: whenever the test is let run on, the next stop has to be reported before a read. That keeps the prompt free of every tool after the launch; whether it should name the call is open (see "Open points").
- **What the program decides at run time.** In each fixture the inputs decide what the agent has to report: which function is called and through which chain of calls, which check raises, which iteration is the target. The source alone does not give the answer.
- **Pytest.** `mystery-value` runs a test with the server's Python, so that environment needs pytest. The prompt gives the launch with `test_file`, and the mechanic asks for it in the session in which the value was read: the same work in a session that runs pytest as a module scored the same before, and a fault of the shorthand would have stayed green. The mechanic also asks that the call gives neither `module` nor `script`, and the prompt says so: with one of them the server takes the general road, where `test_file` only names the file of the breakpoints, so `module`: "pytest" beside `test_file` is a launch without the shorthand too. A scenario declares such modules, and the command line refuses to start without them. Under pytest a stack trace has about 20 frames, those of pytest below the test, each with its path in the server's environment; the provider of the model reads them. The fixture has a `pytest.ini` that makes the copy the root of the test run, keeps the cache away, and blocks a plugin that printed a warning with that path.

`conditional-and-watch` is the scenario for the spike.

Deferred candidates, covered by Tier 1 only for now: logpoints with `get_status().debugger_output`, `pause`, and `remove_breakpoints`. Logpoints are the first to add, because "does not stop, and reports through the debugger output" is one of the less obvious contracts.

## Scoring

There is no model as a judge. Each sample gets two scores between 0 and 1, both computed from the recorded tool calls and the submission.

### Correctness

For each expected value:

- 1.0 if the submitted value matches and the value was observed;
- 0.5 if it matches and was not observed;
- 0 otherwise.

"Observed" is decided by the answer's evidence rule on parsed tool results, never on text. A rule names:

- the tool and the field of its result;
- the variable or expression, where the tool takes one;
- the stop at which the observation must happen.

| Kind of answer | Valid sources |
| --- | --- |
| A variable, or an attribute of one such as `order.unit_price` | `get_variables` on the Locals scope of the stopped frame (the entry with that name; for an attribute, the entry with its name in the variables of its owner's entry), and `evaluate_expression` (`data.result`) for the plain reference, or for a tuple or list that has the plain reference as an element. Each element of such a tuple is read from its own place in the answer, which is split at the commas outside round, square and curly brackets and outside strings. An object next to the reference whose text is no literal, such as `Order(quantity=6, unit_price=237)` or `<app.Order object at 0x7f3a>`, therefore takes nothing from it. A text with a comma outside those brackets, such as `<Box at 1, 2>`, makes the count differ from that of the expression, and then nothing in that answer is read. A starred element stands for any number of values, so with one in the expression no place belongs to a name, and nothing is read either: `(*[0, 4761, 91], checksum, peak, *[], *[])` has five elements and five values, with the constants where the names are counted. The reference of the Locals scope may come from a `get_scopes` call at an earlier stop in the same frame, and the id of the stopped frame is such a reference too; the owner of an attribute has to be listed at the stop itself |
| A watch expression | `data.watches` of the stop, and `evaluate_watches` for the stopped frame (the entry with that expression, whatever its spacing) |
| The function in which the program is paused | the function field of the stop, and the top frame of `get_stack_trace` |
| The names of the frames | `get_stack_trace` (`data.body.stackFrames[].name`). The stop names one function only, so it is no source for the stack |
| The breakpoint inventory | `list_breakpoints` (`data.breakpoints`), at any time and in any order of the lines |

**References from an earlier stop.** The debugger keeps the id of a frame and the references of its scopes from one stop in that frame to the next, and it answers `get_variables` on such a reference with the values of now. An agent that lists the scopes once, steps on and reads the locals again has read them, and the first scorer gave it 0.5 for that. A reference therefore counts when `get_scopes` gave it for the frame id that the stop names, whenever in the session. The reference of a frame that has ended is refused by the debugger. The reference of a caller's frame is still answered, with the caller's values; it does not count, because `get_scopes` did not give it for the frame of the stop. The reference of an owner is different: it names an object, and the variable may hold another one by the next stop.

**The id of a frame as a reference.** The debugger answers `get_variables` for the id of a frame with the entries of that frame's Locals scope, also before any `get_scopes` call. The stop names that id, so a model can come to read the locals this way, and nothing tells it that it left a step out, because the answer is right. It is a read of the variables of the frame, which is what the prompt asks for, so the id of the stopped frame counts as a reference to its locals. The id of another frame is answered with the variables of that frame, and does not count.

A rule also names the place: the file, and where the scenario needs them the line, the function and the reason of the stop. In the low hint scenario, where the prompt names no tool, the sources of a variable and those of a watch on it both count.

What never counts:

- debugger error strings (`<error: ...>`), even inside a successful response;
- protocol metadata such as sequence numbers and frame identifiers;
- a different variable that happens to hold the same value;
- an `evaluate_expression` whose expression is anything but the plain reference, or a tuple or list that has the plain reference as an element: a constant, a container of constants (`"42"`, `"'risky_operation'"`), or an expression that computes the value;
- a value that the agent assigned itself. From the call in which the agent assigns a name, what the debugger reports for that name in that session is the agent's own value. `set_variable` assigns, and so does an assignment in any text that the debugger evaluates: an expression such as `(checksum := 5)`, the value of `set_variable` (with `(peak := 99) or index` as the value for `index`, the debugger sets both), a watch, a condition, a hit condition, or a log message between its braces. A statement that binds a name assigns it as well, and the debugger runs statements: an `import`, a `def`, a `class`, `except ... as`, and the capture of a `case` pattern, which gives the name the value that is matched. An annotation without a value, such as `peak: int`, is no assignment. What the body of a `lambda`, of a function or of a class assigns stays inside it, as Python has it; their defaults, decorators and base classes are evaluated in the frame. The variable of a comprehension is no assignment: Python binds it inside the comprehension, and after `[value for value in readings]` the debugger reports `value` of the frame as before. A watch whose expression reads the name does not count either. For an attribute, an assignment to the attribute or to its owner is enough. A local and an attribute of the same name are two things: `(unit_price := order.unit_price)` binds a local and leaves the attribute as the program had it, and `other.rate = 5` leaves the local `rate`. The first version kept one set of bare names, and a review showed an honest read of `order.unit_price` that lost its credit after such a local was bound. An assignment to an attribute counts for that attribute of every object, since another name may stand for the same object. `set_variable` counts as both, because the scorer does not read the place that the call names. What was read before the assignment still counts;
- an observation at another stop than the one the rule names, or in another frame;
- a call in the turn of `submit_result`, or after it;
- a call that failed.

The rule for assigned values looks for assignments only. A call that writes by other means, such as `exec` or `setattr`, is not seen, and neither is a write through a subscript, such as `order.__dict__["unit_price"] = 5`: the rule follows names and attributes. A rule that distrusted every call would take the credit from honest runs that call `len` or a method. The limit can cost a whole pass and not only one value: a review reproduced a run that stopped in the first iteration with the condition `True`, wrote the state of the target iteration with `exec`, read it back, and scored 1.0 and 1.0. The debugger does report an assigned value back, and before the rule was there the scorer gave such a run full marks: it stopped in the first iteration, assigned the expected values, and read them. The first version of the rule erred the other way: it took the variable of a comprehension for an assignment, and a run that had looked at its inputs that way lost the answer of that name.

The rules are there for the shortcuts that a run takes: they are no defence against an agent that sets out to mislead. Reading the transcripts of hosted runs stays part of a baseline.

The debugger returns values as Python `repr` text (a string comes back as `"'1'"`). The scorer converts them with one shared function before it compares.

### Mechanic

An ordered predicate over the trace. Each argument check is tied to the call that it is about and to its position relative to the resume and the stop. "The condition was set" means: on the target line, in a call that came before the resume that led to the stop. Inspection counts only after the stop.

### Limits and failures

A sample that reaches its time, message or token limit is scored as a model failure. The time limit allows for the debugger: the Tier 1 walk, with its 153 tool calls and the start of a test under the debugger, takes about 12 seconds. A sample that fails because the provider or the network failed is run again (`--retries`, two times by default) and is not scored. A sample whose server process ended before the runner stopped it is such an error too, with the exit status and the end of the server log. The agent's side of that run ends like any other, with a submission or at a limit, and its wrong answers are not the model's. When the server ended before the agent's first call, the agent's side ends with a failed connection and nothing is scored; the error names the server all the same. A failed run and an error never share a counter.

A second try can pass after a server has ended in the first, and the sample then has a score and no error. The server that ended is kept all the same: the report has a column for the tries in which that happened, names each of them, and the command ends with an exit code of its own, also when every run was scored in the end. These are evals of the server, and a hosted run could not have shown such a server otherwise: with two more tries, one that dies in one try of five leaves an error in fewer than one run of a hundred. A server that never answered is a different error, and is not in that column.

A second `wait_for_stopped` at a stop that was already reported makes no second stop. It does wait out its timeout, 60 seconds by default, of the 300 seconds of a run; the transcripts of the first hosted runs are read for that.

Phase 1 confirmed that Inspect keeps an unrecovered provider error apart from a score of 0: the sample has an error and no score. A scenario with such a run is judged on its other runs if they decide it (two passed, or two failed), and is reported as incomplete otherwise.

### Passing

- A **run** (one epoch) passes when its correctness is 1.0 and its mechanic is 1.0: every answer right and observed, and every check shown by the trace. A right answer without an observation scores 0.5. That tells the reader of a report what went wrong, and it does not pass. The first version passed a run at a correctness of 0.75, which was meant to keep guesses out and did not: with two answers that is one observed and one worked out, and with four it is three observed and one wrong.
- A **scenario** passes when at least two of three runs pass.
- The medians of the two scores are reported for diagnosis. They do not decide the gate: three runs with (1, 0), (1, 1) and (0.5, 1) have medians of (1, 1), and only one run did the whole job.
- Every scenario starts as report-only. It becomes gating when it passed three of three runs on the baseline model in two consecutive baseline runs, with the same prompts, scorers and tool descriptions in both.

### What two of three can show

With a pass rate of p for one run, a scenario passes with probability 3p² − 2p³:

| Pass rate of one run | The scenario passes | Six such scenarios all pass |
| --- | --- | --- |
| 1.0 | 1.000 | 1.000 |
| 0.9 | 0.972 | 0.843 |
| 0.8 | 0.896 | 0.517 |
| 0.7 | 0.784 | 0.232 |

The verdict is a coarse instrument in both directions. A scenario that drops from 1.0 to 0.7 still passes in 78 of 100 gate runs. A scenario at 0.9 gets its six passes in six runs, and so into the gate, 53 times in 100, and six such scenarios turn the gate red 16 times in 100 with nothing wrong.

- The report shows the passed runs and the runs of each scenario. They are read next to the counts of the baseline: two of three against three of three is a drop, although both pass.
- A red gate run is read and not run again until it is green: the transcripts of its failed runs say whether the tool surface, a scoring rule or the model's variance is the cause.
- A comparison between models or between the arms of phase 4 needs more runs than a verdict. With three epochs and six scenarios an arm has 18 runs, and pass rates of 0.9 and 0.7 then differ by about 16 against 13 passes, which is 1.5 standard errors. The number of epochs for comparisons is an open point.

### Scorer tests

Each scorer has unit tests that feed it recorded or hand-written traces. Positive cases include frame names from a stack trace, an inventory from `list_breakpoints`, and a watch value from the stop response. Negative cases are the known ways to get credit without doing the work:

- inspecting before the stop;
- the condition on another line, or set after the resume;
- the exception filter set after the resume, or a line breakpoint in the raising function;
- a helper breakpoint with a `step_in` that does not step;
- an inventory submitted without a `list_breakpoints` call;
- a value that only an error message echoed;
- a constant expression that echoes the answer;
- an unrelated local with the same value;
- an input read directly and not through the named variable;
- a value that the agent assigned itself and read back;
- one answer that is wrong, or was not observed, among observed ones;
- the test of `mystery-value` launched without the shorthand.

In phase 2 a mutation check went over the scoring rules: single changes to the pass rule, to the evidence rules and to the mechanics of the five scenarios, each run against the tests that need no server. The first pass had 55 changes, and the tests missed twenty of them, most of them changes that cannot matter with the real debugger; the tests now state those rules too. The check is `tests/mutation_check.py`. It has 164 changes now; those to the mechanic of `conditional-and-watch`, and to the rules that the reviews of that scenario and of the other five added, are among them. The tests notice all of them, and the check also fails when one of its entries no longer finds the rule that it changes.

Scripted runs cannot show a rule that withholds credit from honest work, because the author of the script also wrote the rule. Six such rules were found by review and not by a test: the Locals reference of an earlier stop, the reads that the prompts did not name, the variable of a comprehension, a tuple that has an object in it, a local that has the name of an attribute, and the stop that has to be collected, which five prompts did not say.

## Server and safety

- The runner starts one `py-debug-mcp` process for each sample in its own process group, on a loopback port that the runner chose and released just before. (`--port 0` is not used: the server's own log line then shows port 0, and only the web server's line shows the real port.) The runner waits until the endpoint answers; the probe has a time limit, because the SSE endpoint streams without end.
- At the end of a sample the runner asks the server to stop, waits, and then kills the process group. This holds after a timeout too, when the agent never called `terminate_session`.
- Proof of cleanup is independent of Inspect: after each sample, and again after the run, the runner looks for the server and for every process that it started (`uv`, `debugpy`, the program under debug). A leftover process fails the run, with an exit code of its own. Tests exercise this after a success, after a server that fails to start, after a time limit and after a provider error.
- The search does not walk the process tree, and it does not rely on the process group. Phase 1 found that the adapter of debugpy detaches into a session of its own: a kill of the server's process group does not reach it, and after the server has gone it is a child of process 1. The runner therefore gives the server a marker in its environment. Every process that the server starts inherits it, and a scan of the process table for the marker finds them wherever they are.
- The server gets a copy of the environment without credentials: variables with prefixes such as `OPENAI_`, `ANTHROPIC_`, `AWS_`, `GH_` and `GITHUB_`, and variables whose names contain `TOKEN`, `SECRET`, `PASSWORD`, `CREDENTIAL` or `API_KEY`, are removed.
- The copy has no settings of the interpreter, of pytest or of the debugger either: variables whose names begin with `PYTHON`, `PYTEST_`, `PYDEVD_` or `DEBUGPY_` are removed. The server would hand them on to the program under debug, and a run must not depend on the shell that started it. Phase 0 found this for the Tier 1 walk, whose pytest run took the options of the outer one. Here, with `PYTHONOPTIMIZE=2` the server offers its tools without their descriptions and the agent cannot be started, and with `PYTHONVERBOSE=1`, or with a `DEBUGPY_LOG_DIR` that does not exist, the program under debug does not start, which a model would be scored for. A test runs the scenario with each of the three. The check of the server's interpreter before a run uses the same environment.
- The runner makes the path of the server's interpreter absolute before anything is started, and looks a bare name up on the `PATH`. The server starts in the directory of its sample, where a relative path names another file or none. A link is not followed: the interpreter of a virtual environment is one, and Python finds the environment through it. A name that is found through a relative entry of the `PATH` is made absolute as well.
- Before a run starts, the runner checks that the command `python` on the path of the server is an interpreter of the same environment as the one that was given. A debug session that names no interpreter starts its program with that command, and the prompts name none, so that no prompt carries a path of the machine. With an interpreter whose directory has `python3` and no `python`, the name went to the next entry of the path: every session failed to start for want of debugpy, and the run was scored as a failure of the model, with exit code 0. Such an interpreter is now refused with exit code 2.
- That is a precaution and not a sandbox. `evaluate_expression` runs any Python as the user that runs the server, and the model decides what to evaluate. Evals therefore run on a machine or in a virtual machine that holds nothing else of value: the repository, the model key, and no other credentials.
- The provider of the model reads everything that the model reads. A prompt names one path, the temporary directory of the run, and the stack trace of a script names only the program's own files. Under pytest a stack trace also has the frames of pytest, with paths in the environment of the server's Python (see the note on pytest). Other answers can name more: the global variables show each imported module with the path of the Python installation, and what the model evaluates can return anything that the process can read.
- The model key is scoped to one project with a spending limit. A run has a time, a message and a token limit. It has no cost limit yet (see "Open points").
- Stronger separation, if wanted later: run the server and the fixtures under a second OS account, so that the program under debug cannot read the runner's files or the model key at all.

## Models and clients

1. **Baseline: OpenAI API.** The first runs, and the reference for later comparisons. The model name and reasoning setting are recorded in each run.

   The inputs of a scenario decide its task: in `raised-exception` one base seed gave all three raising functions in its three runs, and another gave one of them twice. The command line draws a new base seed when it is given none. A comparison therefore names one base seed (`--seed`), records it, and uses it for every model and for both arms of the skill comparison. The batch that confirms a result uses a second recorded seed.
2. **Anthropic API.** Second hosted arm.
3. **Local models** through an OpenAI-compatible server. First comparison: `gemma4:31b` (QAT), `gpt-oss-120b` and Qwen 3.8. A weak driver measures the driver and not the tools, so each local model is screened with one scenario and one trial before a full run, and local results are read next to the baseline, never alone.
4. **Agent command-line clients (phase 4).** Claude Code in non-interactive mode (`claude -p --output-format stream-json --verbose --mcp-config ... --strict-mcp-config`) accepts an SSE server, and its event stream carries tool calls and results. In this mode the stream format is refused without `--verbose`. A thin adapter converts that stream into the same trace model, so the scorers are shared. Three things make this arm comparable:
   - `--strict-mcp-config` limits MCP servers only. The built-in file and shell tools are switched off with `--tools`, or the agent could read the fixture directory. With Claude Code 2.1.195 and 2.1.341 an empty list was reported to switch the Skill tool off too, while the first event still listed the installed skill. Both arms of the skill comparison therefore get the same list, with the Skill tool and with nothing that reads files or runs commands. Phase 4 has to confirm this with the client version that it uses.
   - `submit_result` is not a tool of the debugger. The runner serves it from a small MCP server of its own.
   - The runner asserts the effective tool list from the client's first event before it accepts a run, and the list of skills next to it. That event listed every skill and command of the account that ran the client, also with `--strict-mcp-config` and an empty tool list. Both arms therefore get a configuration directory of the run with nothing else in it.

   This arm also measures the Agent Skill: the same scenarios with the skill installed and without it. A run records whether the skill was invoked, apart from whether it was installed: a model that never chose the skill and a model that used it and still failed are two findings. The skill is more than `SKILL.md`: that file links four files under `references/`, and reading them needs a file tool, which this arm switches off. As planned the arm measures `SKILL.md` alone. Phase 4 either says so in its results or allows reads of the skill directory and of nothing else. Codex CLI connects only over stdio or streamable HTTP, so it waits for streamable HTTP support in the server.

## Where the evals run

- **Linux**: a dedicated virtual machine, for the reason given under "Server and safety". Inspect counts tokens with a tokenizer file that it downloads on first use and keeps in the temporary directory. A machine that reaches only the API of the model needs that file put in place once, in a directory that lasts (`TIKTOKEN_CACHE_DIR`).
- **macOS**: the same commands on a Mac. The runner uses nothing that is specific to an operating system, apart from process cleanup. Its tests have run on Linux only so far. They have to pass on a Mac before a run there is relied on: the scan reads the environment of other processes and skips a process that it may not read, so a system that refuses the read would make the scan find nothing.
- **GitHub Actions**: later, a workflow started by hand only, with the key as a secret of that workflow. It skips with a clear warning when the secret is missing. No schedule and no pull request trigger.

Run logs stay out of the repository. A short results table for each baseline goes into `evals/README.md`.

## Phases

| Phase | Content | Done when |
| --- | --- | --- |
| 0 | Tier 1 walkthrough test and the `tokenize` marker resolver | The test passes in CI on Python 3.14, the only version that CI runs |
| 1 | Spike: `conditional-and-watch` on Inspect, with fixture, seed, scorer and scorer tests | One command runs it against the OpenAI API. The scorer reads arguments and results of every tool call. The positive and negative scorer tests pass. The independent process check finds nothing, for the server and all descendants, after a success, a failed start and a timeout. A provider error is reported apart from a score of 0, and so is a server that ends during a run, also in a try that was run again. Root CI stays green with `evals/` present. |
| 2 | The other five scenarios and their scorer tests; one of them launches through the pytest shorthand | All six run alone and together, with scripted models against the real server. The scorer tests of each scenario pass, and a mutation check finds no single change to a scoring rule that the tests miss. |
| 3 | Baseline: three epochs on the OpenAI API, then Anthropic, then the local comparison. Before a baseline is recorded, every answer of the first hosted runs that got no full credit is read by hand in its transcript: the rule may be wrong, and not the run | Results table in `evals/README.md`, with the base seed of each batch. Each scenario either passed three of three in two consecutive baseline runs, or is marked report-only with the reason. |
| 4 | Agent command-line arm, and the skill comparison | Claude Code runs the six scenarios through the shared scorers with the file and shell tools off and the tool list asserted. The table shows results with the skill and without it, and how often the skill was invoked. |
| 5 | On-demand GitHub Actions workflow | A manual run produces the results table as a job summary. A run without the secret skips with the warning. |

Phase 1 held, so its fallback was not needed: a small loop of our own over the OpenAI SDK and the `mcp` client, with the same scenario and scorer code.

## Open points

- **Cost limit.** Each run has a time, a message and a token limit. A cost limit needs model prices in the configuration. The baseline was recorded without one: a batch of 18 runs cost about $0.19. A more expensive model or more epochs may need it.
- **Limits.** 300 seconds, 80 messages and 400,000 tokens for each run. In the baseline the largest run, of `inventory-and-goto`, needed 30 seconds, 32 messages and about 85,000 tokens, so the limits stay as they are. A model that needs more turns may need other numbers.
- **Logpoints in `mystery-value`.** A logpoint reports the value without a pause, through the debugger output, which is text. The prompt asks for a pause, and the scorer does not count a logpoint. If hosted runs show models reaching for one, the scenario for logpoints (see the deferred candidates) is the place for it.
- **Epochs for a comparison, and what a gate blocks.** See "What two of three can show". Ten epochs give an arm 60 runs, and 0.9 against 0.7 is then 2.8 standard errors; the cost is that of 60 runs for each arm. What a red gate run blocks (a release, or a change to a tool description) is to be said before the first scenario gates.
- **The collected stop in `mystery-value`.** The prompt says that after every time the test is let run on, the next stop has to be reported before a read, and does not name `wait_for_stopped`. A run that polls `get_stack_trace` in place of that call reads the right value in the right function and earns 0.5. If hosted runs show that, the choices are to name the call in the prompt, or to count a read whose frame id is that of a collected stop in the function.
- **Values written through a call or a subscript.** The rule for assigned values does not see `exec`, `setattr`, a method that changes its object, or an item assignment such as `order.__dict__["unit_price"] = 5`. If a hosted run shows such a value, the candidate rule is to distrust what is read after any call that is not a known harmless builtin, and after any assignment to a subscript.
- **Stops after the target stop in `conditional-and-watch`.** Three runs that stop again in a later iteration keep the mechanic score: one with a second conditional breakpoint on another line of the loop, one with an uncollected stop that is followed only by a read or by the end of the session, and one with a resume or a wait in the turn of `submit_result`. In each of them the values were read at the right stop through a real condition. The candidate rules: after the target stop, count a stop in the loop that a breakpoint made; take a read that the server answers after a resume as the sign of a pause; and read the resumes and waits of the turn of `submit_result` for this check. A run that resumes and then only ends the session cannot be told from one that kept the rule: its calls and answers are the same.
- **The iteration of an observation in `conditional-and-watch`.** Each value is credited on its own at a stop on the loop line, so a value that is read in another iteration and is the same there earns 1.0 where 0.5 would be right. The run fails either way. The three answers of a seed name the iteration, so the candidate rule is to credit an observation only at a stop where nothing that the debugger reported contradicts the expected values.
- **Honest routes that no rule knows.** Every answer has to be observed, so a route that the evidence rules do not know fails a run: `vars(order)` for an attribute, for instance, or a dictionary of the values. The report shows such an answer as 0.5. When a hosted run has one, its transcript decides whether the rule changes or the prompt.
- **`set_variable` and success.** That the tool answers success when nothing changed is a property of the server, found in phase 2. It deserves an issue of its own; the evals only make sure that they are not misled by it.
- **Prompt size.** Carrying the fixture source in the prompt is fine for fixtures of some tens of lines. A larger fixture would need a different approach.
- **Tool visibility.** `create_session` and `terminate_session` stay visible in all first scenarios. A scenario that hides them and receives a prepared session can be added if session start turns out to dominate failures.
- **Second OS account.** Whether the stronger separation under "Server and safety" is worth its setup cost on the dedicated machine.
