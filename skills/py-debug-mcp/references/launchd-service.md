# macOS: Install as a Persistent Service (launchd)

You can register `py-debug-mcp` as a macOS Launch Agent so it starts
automatically on login and survives reboots. This uses `launchd`, the
native macOS service manager.

## Table of Contents

- [1. Create the plist file](#1-create-the-plist-file)
- [2. Load and start the service](#2-load-and-start-the-service)
- [3. Verify the service is running](#3-verify-the-service-is-running)
- [4. View logs](#4-view-logs)
- [5. Stop the service](#5-stop-the-service)
- [6. Unload or uninstall the service](#6-unload-or-uninstall-the-service)
- [7. Upgrade the service](#7-upgrade-the-service)
- [Quick Reference](#quick-reference)
- [Troubleshooting](#troubleshooting)
- [Source Checkout Plist Variant](#source-checkout-plist-variant)

## 1. Create the plist file

Run the following to generate the plist with your paths filled in
automatically:

The block runs in a subshell (the outer parentheses), so that a failed
check stops the block and leaves your terminal open.

```bash
(
PY_DEBUG_MCP_BIN="$(command -v py-debug-mcp)"
if [ -z "$PY_DEBUG_MCP_BIN" ]; then
  echo "Error: py-debug-mcp not found in PATH. Install it first with: uv tool install py-debug-mcp" >&2
  exit 1
fi
UV_BIN="$(command -v uv)"
if [ -z "$UV_BIN" ]; then
  echo "Error: uv not found in PATH. Install it first with: brew install uv" >&2
  exit 1
fi
# A plist is XML: write the XML special characters of a path as entities.
xml_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
X_BIN="$(xml_escape "$PY_DEBUG_MCP_BIN")"
X_UVDIR="$(xml_escape "$(dirname "$UV_BIN")")"
X_HOME="$(xml_escape "$HOME")"
mkdir -p ~/Library/Logs/py-debug-mcp ~/Library/LaunchAgents
cat > ~/Library/LaunchAgents/io.github.lcjanke2020.py-debug-mcp.plist <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>io.github.lcjanke2020.py-debug-mcp</string>
  <key>ProgramArguments</key>
  <array>
    <string>${X_BIN}</string>
    <string>--port</string>
    <string>9718</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${X_HOME}/Library/Logs/py-debug-mcp/server.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${X_HOME}/Library/Logs/py-debug-mcp/server.stderr.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${X_UVDIR}:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin</string>
  </dict>
</dict>
</plist>
PLIST
)
```

> **Recommended for most users.** This plist runs the `py-debug-mcp`
> binary installed by `uv tool install`. `PATH` is set so that debug
> sessions using the default `["uv", "run", "--"]` runner work from any
> working directory. Point `create_session` at any Python project by
> providing `cwd` and, if needed, `runner` / `python_executable`.
>
> **Manual alternative:** Create
> `~/Library/LaunchAgents/io.github.lcjanke2020.py-debug-mcp.plist` by
> hand using the same XML above. Replace `${X_BIN}` with the output of
> `command -v py-debug-mcp`, `${X_UVDIR}` with the output of
> `dirname "$(command -v uv)"`, and `${X_HOME}` with your home directory
> (for example `/Users/yourname`). Write `&`, `<` and `>` in a path as
> `&amp;`, `&lt;` and `&gt;`.
>
> **Developing `py-debug-mcp` from source?** If you installed via
> `uv sync` instead of `uv tool install`, see the
> [source checkout plist variant](#source-checkout-plist-variant) at the
> bottom of this document.

## 2. Load and start the service

```bash
launchctl load ~/Library/LaunchAgents/io.github.lcjanke2020.py-debug-mcp.plist
```

> **Note:** `launchctl load` / `unload` is the legacy subcommand API. On
> macOS 10.15+ the modern equivalents are
> `launchctl bootstrap gui/$UID ~/Library/LaunchAgents/io.github.lcjanke2020.py-debug-mcp.plist`
> and `launchctl bootout gui/$UID/io.github.lcjanke2020.py-debug-mcp`.
> The legacy commands still work; use whichever you prefer.

The server starts immediately (`RunAtLoad`) and will restart
automatically if it crashes (`KeepAlive`). It also starts on every
login / reboot.

## 3. Verify the service is running

```bash
# Check launchd knows about it
launchctl list | grep py-debug-mcp

# Confirm the port is listening
lsof -i :9718

# Or probe the SSE transport. The stream never ends by itself, so
# --max-time closes it after 3 seconds, and curl then reports a timeout
# even when the server is up. "|| :" discards that status, so the
# result depends on the response alone, also under "set -o pipefail".
# In a script, leave out the two echo commands: the exit status is then
# 0 for a server that answers and 1 otherwise.
(curl -sN --max-time 3 http://127.0.0.1:9718/sse || :) | grep -q '^event: endpoint' && echo up || echo down
```

> **Note:** `health_check` is an MCP tool, not an HTTP endpoint. There is
> no `/health` route. To call `health_check`, invoke it from your MCP
> agent as described in the [Sanity-check](../SKILL.md#4-sanity-check-the-server)
> section of the main skill doc.

## 4. View logs

Logs are written under your user Library:

```bash
tail -f ~/Library/Logs/py-debug-mcp/server.stdout.log
tail -f ~/Library/Logs/py-debug-mcp/server.stderr.log
```

## 5. Stop the service

```bash
launchctl stop io.github.lcjanke2020.py-debug-mcp
```

> **Caveat:** Because `KeepAlive` is `true`, launchd will restart the
> process immediately after stopping it. To truly stop the service,
> **unload** the plist instead (see step 6 below).
>
> **Note:** After a `launchctl stop`, running `launchctl list | grep py-debug-mcp`
> may show a non-zero status: **143** for the source-checkout variant,
> or the signal number (**-15**, SIGTERM) for the installed command.
> This is normal: it means the previous process was terminated by the
> stop signal. The service has already been respawned by `KeepAlive`
> with a new PID.
>
> **Open sessions:** From 0.1.1 on, the server terminates its open
> sessions when it receives the stop signal. Calling `terminate_session`
> for every active session before you stop, restart or unload the
> service is still the tidy way, and with 0.1.0 it is necessary: there
> the server exits first, launchd then sends SIGTERM to the other
> processes of the job, which include the programs under debug, and a
> program that catches or ignores SIGTERM keeps running without a
> server (see [Full cleanup](troubleshooting.md#full-cleanup)).
>
> launchd kills a job that has not exited some seconds after the stop
> signal. The time is the `ExitTimeOut` key of the plist, and the
> default depends on the system. Terminating a stuck session can take
> 10 seconds. If the server is killed before it has finished, add
> `<key>ExitTimeOut</key><integer>60</integer>` to the plist. This key
> has not been tested with the plists in this guide.

## 6. Unload or uninstall the service

```bash
# Stop and deregister
launchctl unload ~/Library/LaunchAgents/io.github.lcjanke2020.py-debug-mcp.plist

# Optionally delete the plist and the logs
rm ~/Library/LaunchAgents/io.github.lcjanke2020.py-debug-mcp.plist
rm -r ~/Library/Logs/py-debug-mcp
```

> Or with the modern API:
> `launchctl bootout gui/$UID/io.github.lcjanke2020.py-debug-mcp`

## 7. Upgrade the service

```bash
uv tool upgrade py-debug-mcp
launchctl stop io.github.lcjanke2020.py-debug-mcp
```

The `KeepAlive` directive restarts the service with the new version
automatically. Then **restart your MCP client** (for example Copilot
CLI) so it re-establishes the MCP handshake with the new server process
(see [MCP tools fail after server restart](troubleshooting.md#mcp-tools-fail-after-server-restart)).

> **Pinning a version:** If you need to roll back, run
> `uv tool install py-debug-mcp==<version> --force`, then
> `launchctl stop io.github.lcjanke2020.py-debug-mcp`.
>
> **Source checkout installs:** If you run from a local checkout via
> `uv sync`, upgrade with `git pull && uv sync --dev` from the
> repository root instead.

## Quick Reference

| Task | Command |
|---|---|
| **Status** | `launchctl list \| grep py-debug-mcp` |
| **Port check** | `lsof -i :9718` |
| **Restart** (KeepAlive respawn) | `launchctl stop io.github.lcjanke2020.py-debug-mcp` |
| **Stop completely** | `launchctl unload ~/Library/LaunchAgents/io.github.lcjanke2020.py-debug-mcp.plist` |
| **Start** | `launchctl load ~/Library/LaunchAgents/io.github.lcjanke2020.py-debug-mcp.plist` |
| **Logs** | `tail -f ~/Library/Logs/py-debug-mcp/server.stderr.log` |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `launchctl load` prints `Load failed: 5: Input/output error` (the agent is already loaded; older macOS versions say "service already loaded") | Run `launchctl unload ...` first, then `load` again (or `launchctl bootout gui/$UID/io.github.lcjanke2020.py-debug-mcp` then `bootstrap`). launchd prints the same text for a plist it cannot read; if unloading does not help, check the file with `plutil -lint <plist>` |
| Server not starting after reboot | Verify the plist is in `~/Library/LaunchAgents/` (not `LaunchDaemons`). Agents run per-user on login |
| `uv: command not found` in logs or `create_session` | The plist generated above includes `PATH` automatically. If you hand-authored the plist without it, add an `EnvironmentVariables` -> `PATH` entry that includes `uv`'s directory (for example `~/.local/bin`) |
| `No module named debugpy` during `create_session` | The debuggee interpreter selected by `runner` / `python_executable` cannot import `debugpy`. Install `debugpy` in the target venv/project, or pass `runner=[]` with a `python_executable` that already has it |
| Port conflict after restart | Another process grabbed port 9718. Find it with `lsof -i tcp:9718 -sTCP:LISTEN` and look at it with `ps -o pid=,args= -p <PID>`. If it is an old `py-debug-mcp` server that you started by hand, stop it with `kill -INT <PID>`. If it is another program, leave it and change the port in the plist |
| Permission denied | Ensure the plist file is owned by your user: `chown $(whoami) ~/Library/LaunchAgents/io.github.lcjanke2020.py-debug-mcp.plist` |

For general `py-debug-mcp` troubleshooting (not launchd-specific), see
[troubleshooting.md](troubleshooting.md).

---

## Source Checkout Plist Variant

Use this variant if you are **developing `py-debug-mcp` from source**
and installed dependencies via `uv sync` rather than `uv tool install`.
It runs `uv run py-debug-mcp` with `WorkingDirectory` pointing at your
checkout so the server picks up local source changes. Run this from your
**repository root**:

```bash
(
REPO_ROOT="$(pwd)"
UV_PATH="$(command -v uv)"
if [ -z "$UV_PATH" ]; then
  echo "Error: uv not found in PATH. Install it first (e.g., brew install uv)." >&2
  exit 1
fi
# A plist is XML: write the XML special characters of a path as entities.
xml_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
X_UV="$(xml_escape "$UV_PATH")"
X_UVDIR="$(xml_escape "$(dirname "$UV_PATH")")"
X_REPO="$(xml_escape "$REPO_ROOT")"
X_HOME="$(xml_escape "$HOME")"
mkdir -p ~/Library/Logs/py-debug-mcp ~/Library/LaunchAgents
cat > ~/Library/LaunchAgents/io.github.lcjanke2020.py-debug-mcp.plist <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>io.github.lcjanke2020.py-debug-mcp</string>
  <key>ProgramArguments</key>
  <array>
    <string>${X_UV}</string>
    <string>run</string>
    <string>py-debug-mcp</string>
    <string>--port</string>
    <string>9718</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${X_REPO}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${X_HOME}/Library/Logs/py-debug-mcp/server.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${X_HOME}/Library/Logs/py-debug-mcp/server.stderr.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${X_UVDIR}:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin</string>
  </dict>
</dict>
</plist>
PLIST
)
```

> **Upgrade (source checkout variant):** Run `git pull && uv sync --dev`
> from the repository root, then
> `launchctl stop io.github.lcjanke2020.py-debug-mcp` (`KeepAlive` will
> respawn with the new code).
