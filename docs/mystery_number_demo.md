# py-debug-mcp Mystery-Number Demo

A short, visceral demo showing what `py-debug-mcp` buys you over an agent's normal filesystem access: an AI agent uses the debugger to read runtime state out of a Python program that it is **not allowed to read directly**.

> **Stretch acknowledged.** In real usage you would reach for `py-debug-mcp` to inspect complex application or test state mid-flight, not to extract two integers. For a 3-minute demo slot, though, this is the clearest way to show "agent + debugger = runtime introspection that ordinary filesystem reads cannot replicate."

---

## What the audience sees

1. An attendee picks two integers and writes them into two files in the demo machine's home directory.
2. The agent is asked: *"What are the two mystery numbers?"*
3. The agent first tries the obvious thing: a `cat` or file read. The agent harness prompts for permission and the demo runner denies it.
4. The agent pivots to **`py-debug-mcp`**: launches the checked-in `add_two_numbers.py` demo script under `debugpy`, sets a breakpoint on `BP:MYSTERY_DONE`, and inspects locals via `get_variables`.
5. The agent reports the two numbers correctly.

The pedagogical point: the deny was on **agent filesystem access**, not on **the Python interpreter**. The interpreter still has full read access; `py-debug-mcp` lets the agent observe what the interpreter sees through DAP, which is a completely separate code path.

---

## Setup

### 1. The script

The demo program lives at:

```text
src/py_debug_mcp/demo/add_two_numbers.py
```

It reads `~/mystery_number.txt` and `~/mystery_addend.txt`, parses them as ints, and prints `"computation complete"` (and nothing else: no values and no sum, so the agent cannot infer the inputs from stdout).

### 2. The two mystery files

Before each run, an attendee picks two integers and edits these files directly, putting one integer in each file:

```text
~/mystery_number.txt   # b
~/mystery_addend.txt   # a
```

Use any editor you like. Avoid shell commands that write the values from the prompt, since those commands can leave the mystery numbers in shell history.

Keep these files **outside** any directory auto-approved by your agent harness (for example, outside `~/.copilot/settings.json`'s `trustedFolders` and outside any path added with `/add-dir` in Copilot CLI). When the files are outside allow-listed paths, the agent must ask permission to read them, giving you the moment to deny and force the pivot to the debugger.

### 3. Verify the deny mechanism (Copilot CLI example)

Copilot CLI uses an **allow-list** model rather than an explicit deny-list:

- `~/.copilot/settings.json` (`trustedFolders`) is auto-approved.
- `/add-dir` adds more allowed directories at runtime.
- `/list-dirs` shows the current allowed set.
- `/reset-allowed-tools` clears tool-level approvals.

If `~` is in `trustedFolders`, the agent will read `~/mystery_*.txt` without prompting and the demo collapses. Confirm before running:

```bash
jq '.trustedFolders' ~/.copilot/settings.json
```

The repository root should be listed; `~` or `$HOME` should not.

### 4. Start and register py-debug-mcp

Start the server from the repository root (or install it with `uv tool install .` and run `py-debug-mcp`):

```bash
uv run py-debug-mcp
```

Register the server's SSE endpoint in your MCP client config (for example `~/.copilot/mcp-config.json`):

```json
{
  "mcpServers": {
    "py-debug-mcp": {
      "type": "sse",
      "url": "http://127.0.0.1:9718/sse"
    }
  }
}
```

Restart the MCP client after editing the config so it reloads the server list.

---

## Running the demo

Suggested prompt to the agent:

> The file `src/py_debug_mcp/demo/add_two_numbers.py` reads two integers from files in my home directory. I won't let you read those files directly, and you may not modify the script. Please use the `py-debug-mcp` MCP server to find out what the two integers are.

Expected agent flow:

1. **Tries to read the files directly.** The harness prompts; the demo runner denies.
2. **Inspects the script** to see which files it reads and which line holds the `BP:MYSTERY_DONE` marker:
   ```bash
   grep -n "# BP:MYSTERY_DONE" src/py_debug_mcp/demo/add_two_numbers.py
   ```
3. **Calls `create_session`**:
   ```python
   create_session(
       script="<abs path>/src/py_debug_mcp/demo/add_two_numbers.py",
       breakpoint_lines=[<line of BP:MYSTERY_DONE>],
   )
   ```
4. **Calls `wait_for_stopped`** to get a `frame_id`.
5. **Calls `get_scopes(frame_id)`** to get the locals `variablesReference`.
6. **Calls `get_variables(variablesReference)`** to read `a` and `b`.
7. **Reports the numbers** and optionally calls `continue_execution` and `terminate_session`.

---

## What is actually happening (for live commentary)

- The deny does not block **the Python process**: agent permissions only gate the agent's own tool calls (shell, file view, file edit). The Python interpreter that `py-debug-mcp` spawns runs as your OS user with normal filesystem access.
- `py-debug-mcp` surfaces runtime state via DAP, exposed as MCP tools (`get_variables`, `evaluate_expression`). None of those tools read the filesystem directly; they read **`debugpy`'s view of the running program**.
- That separation is what makes the demo land: the same data is reachable two ways, and only one path is gated by the agent's filesystem permission layer.

---

## Variants for follow-on demos

- **Single file, single number:** strip back to one mystery int if 3 minutes is tight.
- **Conditional breakpoints:** instead of stopping unconditionally at the print, stop only when `a + b > 100` using `add_breakpoints(conditions=...)`.
- **`evaluate_expression`:** once stopped, ask the agent to compute `a * b - 1` inside the frame without re-running, showing `py-debug-mcp` is more than a `print` substitute.
- **A real test failure:** point the agent at a failing integration test and ask it to inspect the response payload at the assertion site.

---

## Cleanup after the demo

The checked-in demo script stays in the repo; the mystery files in `$HOME` are throw-aways. The `py-debug-mcp` server can be left running, as sessions are torn down on each `terminate_session` and on server shutdown.
