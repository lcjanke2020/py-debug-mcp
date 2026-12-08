# py-debug-mcp Demos

Use this reference when a user wants to run, rehearse, or present a
`py-debug-mcp` demo. The main `SKILL.md` keeps only a pointer here so
the core workflow stays concise.

All checked-in demos live under `src/py_debug_mcp/demo/` in the
`py-debug-mcp` repository.

## Demo catalog

| Demo file | Mode | Purpose |
|-----------|------|---------|
| `test_debugger_demo.py` (with `demo_helpers.py`) | pytest (pure Python, no Playwright required) | 10-station walkthrough exercising the debugger API across variable inspection/mutation, expression evaluation, conditional breakpoints, exception breakpoints, watches, step-in/out, stack traces, goto, and cross-file breakpoints. Read the file header first; it has `# BP:<LABEL>` markers and station-by-station instructions. |
| `demo_plain_script.py` | plain script (no pytest or Playwright) | Minimal non-pytest target proving the general-purpose script-mode path works against arbitrary Python. |
| `add_two_numbers.py` | plain script (no pytest or Playwright) | Mystery-number demo target paired with `docs/mystery_number_demo.md`. |

## Pytest walkthrough demo

Run these from a checkout of `py-debug-mcp`:

```bash
cd /path/to/py-debug-mcp
grep -nE '# BP:[A-Z0-9_]+$' src/py_debug_mcp/demo/test_debugger_demo.py
grep -nE '# BP:[A-Z0-9_]+$' src/py_debug_mcp/demo/demo_helpers.py
```

The pattern prints the marker lines alone. A plain `grep "# BP:"` also
prints lines of the file header that mention a marker, and a breakpoint
on one of those does not stop where the demo expects.

Then call `create_session` with the resolved breakpoint lines from
`test_debugger_demo.py`:

```python
create_session(
    module="pytest",
    primary_file="src/py_debug_mcp/demo/test_debugger_demo.py",
    args=["src/py_debug_mcp/demo/test_debugger_demo.py"],
    cwd="/path/to/py-debug-mcp",
    breakpoint_lines=[<line>],
)
```

For cross-file breakpoints in `demo_helpers.py` (`BP:STEP_IN_TARGET`,
`BP:STACK_DEPTH`, `BP:RISKY_RAISE`), add them after creating the session:

```python
add_breakpoints(
    session_id="<session_id>",
    file="src/py_debug_mcp/demo/demo_helpers.py",
    lines=[<line>],
)
```

The docstring at the top of `src/py_debug_mcp/demo/test_debugger_demo.py`
contains the full station-by-station script. Prefer those in-file
instructions over duplicating the walkthrough here.

## Plain-script demo

Use this to demonstrate that `py-debug-mcp` is not pytest- or
Playwright-specific:

```bash
cd /path/to/py-debug-mcp
grep -nE '# BP:[A-Z0-9_]+$' src/py_debug_mcp/demo/demo_plain_script.py
```

Then call `create_session`:

```python
create_session(
    script="src/py_debug_mcp/demo/demo_plain_script.py",
    cwd="/path/to/py-debug-mcp",
    breakpoint_lines=[<line>],
)
```

For code outside this repository, point `cwd` and `script` / `module` at
that project. If you do not want the default `["uv", "run", "--"]`
wrapper, pass `runner=[]` plus `python_executable=` pointing at an
interpreter that can import `debugpy`.

## Mystery-number demo

For a short presentation showing runtime introspection that normal
agent filesystem permissions cannot provide, follow:

```text
docs/mystery_number_demo.md
```

That demo uses `src/py_debug_mcp/demo/add_two_numbers.py`, blocks the
agent from reading the mystery input files directly, and has the agent
recover the local variables through `py-debug-mcp` / DAP instead.
