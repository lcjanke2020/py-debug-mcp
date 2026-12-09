# Linux: Install as a Persistent Service (systemd)

You can register `py-debug-mcp` as a systemd user service so it starts
automatically on login (or at boot with lingering) and survives reboots.
This uses `systemctl --user`, the native Linux service manager for
per-user services.

## Table of Contents

- [1. Enable lingering](#1-enable-lingering)
- [2. Create the unit file](#2-create-the-unit-file)
- [3. Enable and start the service](#3-enable-and-start-the-service)
- [4. Verify the service is running](#4-verify-the-service-is-running)
- [5. View logs](#5-view-logs)
- [6. Stop the service](#6-stop-the-service)
- [7. Disable or uninstall the service](#7-disable-or-uninstall-the-service)
- [8. Upgrade the service](#8-upgrade-the-service)
- [Quick Reference](#quick-reference)
- [Troubleshooting](#troubleshooting)
- [Source Checkout Unit File Variant](#source-checkout-unit-file-variant)

## 1. Enable lingering

By default, systemd user services only start when you log in
interactively; after a reboot, the service will not come back until you
open a terminal. **Lingering** tells systemd to start your user services
at boot regardless:

```bash
sudo loginctl enable-linger $USER
```

> **Note:** You only need to run this once per machine. To check whether
> lingering is already enabled:
> `loginctl show-user $USER --property=Linger`

## 2. Create the unit file

Run the following to generate the unit file with your paths filled in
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
  echo "Error: uv not found in PATH. Install it first: https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi
UV_DIR="$(dirname "$UV_BIN")"
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/py-debug-mcp.service << EOF
[Unit]
Description=py-debug-mcp DAP debug server (SSE on port 9718)

[Service]
Type=simple
ExecStart="${PY_DEBUG_MCP_BIN}" --port 9718
Restart=on-failure
RestartSec=5
Environment="PATH=${UV_DIR}:/usr/local/bin:/usr/bin:/bin"

[Install]
WantedBy=default.target
EOF
)
```

> **Recommended for most users.** This unit file runs the `py-debug-mcp`
> binary installed by `uv tool install`. `PATH` is set so that debug
> sessions using the default `["uv", "run", "--"]` runner work from any
> working directory. Point `create_session` at any Python project by
> providing `cwd` and, if needed, `runner` / `python_executable`.
>
> **Manual alternative:** Create
> `~/.config/systemd/user/py-debug-mcp.service` by hand using the same
> INI content above. Replace the `ExecStart` path with the output of
> `command -v py-debug-mcp` and the `PATH` value with the output of
> `dirname "$(command -v uv)"` followed by `:/usr/local/bin:/usr/bin:/bin`.
> Keep the double quotes: without them a space in a path splits the
> line.
>
> **Developing `py-debug-mcp` from source?** If you installed via
> `uv sync` instead of `uv tool install`, see the
> [source checkout unit file variant](#source-checkout-unit-file-variant)
> at the bottom of this document.

## 3. Enable and start the service

```bash
systemctl --user daemon-reload
systemctl --user enable py-debug-mcp.service
systemctl --user start py-debug-mcp.service
```

## 4. Verify the service is running

```bash
# Check systemd status
systemctl --user status py-debug-mcp.service

# Confirm the port is listening
ss -Hltnp 'sport = :9718'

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

## 5. View logs

systemd journals user service output automatically:

```bash
# Follow live logs
journalctl --user -u py-debug-mcp.service -f

# Last 50 lines
journalctl --user -u py-debug-mcp.service -n 50
```

## 6. Stop the service

```bash
systemctl --user stop py-debug-mcp.service
```

> **Note:** After `systemctl --user stop`, the service status may show
> that the main process ended with signal `TERM`, or with exit code
> **143** in the source-checkout variant. Both are normal: the process
> was terminated by the stop signal. systemd also ends the programs
> under debug, because they belong to the service's control group.
>
> Unlike launchd's `KeepAlive`, `Restart=on-failure` does **not** respawn
> after a clean stop (`SIGTERM` is not a failure). The service stays
> stopped until you explicitly start it again.

## 7. Disable or uninstall the service

```bash
# Stop and prevent auto-start
systemctl --user stop py-debug-mcp.service
systemctl --user disable py-debug-mcp.service

# Remove the unit file
rm ~/.config/systemd/user/py-debug-mcp.service
systemctl --user daemon-reload
```

## 8. Upgrade the service

```bash
uv tool upgrade py-debug-mcp
systemctl --user restart py-debug-mcp.service
```

Verify the restarted service actually owns the port. Find the process
that listens on it, then ask which user unit that process belongs to:

```bash
ss -Hltnp 'sport = :9718'     # pid=<PID> is the listener
ps -o uunit= -p <PID>             # the user unit of that process
```

The filter `'sport = :9718'` matches that port alone. A plain
`grep 9718` would also print a listener on port 19718, or a row whose
PID holds those digits.

When the second command prints `py-debug-mcp.service`, the service owns
the port. Do not compare the listener with the service's `MainPID`: in
the source-checkout variant `MainPID` is `uv`, and the listener is its
child process.

If it prints anything else, another process holds the port and the
service is silently restart-looping. Look at that process before you
do anything to it:

```bash
ps -o pid=,args= -p <PID>
```

When it is an older `py-debug-mcp` server (a **rogue process** from a
previous manual start or local-checkout run), stop it and let systemd
take over. When it is another program that uses the port on purpose,
leave it alone and change the port in the unit file instead.

```bash
# -INT is the signal of Ctrl+C. It also ends the programs of sessions
# that the old server still has open. A plain kill leaves them running
# when the old server is version 0.1.0.
kill -INT <rogue-PID>
# Confirm systemd recovered
systemctl --user status py-debug-mcp.service
```

> **Diagnostic clue:** `journalctl --user -u py-debug-mcp.service -n 20`
> will show repeated `address already in use` errors and a climbing
> restart counter when this happens.

Then **restart your MCP client** (for example Copilot CLI) so it
re-establishes the MCP handshake with the new server process (see
[MCP tools fail after server restart](troubleshooting.md#mcp-tools-fail-after-server-restart)).
If you already restarted your MCP client while the rogue process was
still serving, restart it **again**: the first restart connected to the
old server and picked up stale tool schemas.

> **Pinning a version:** If you need to roll back, run
> `uv tool install py-debug-mcp==<version> --force`, then
> `systemctl --user restart py-debug-mcp.service`.
>
> **Source checkout installs:** If you run from a local checkout via
> `uv sync`, upgrade with `git pull && uv sync --dev` from the
> repository root instead.

## Quick Reference

| Task | Command |
|---|---|
| **Status** | `systemctl --user status py-debug-mcp.service` |
| **Port check** | `ss -Hltnp 'sport = :9718'` |
| **Start** | `systemctl --user start py-debug-mcp.service` |
| **Stop** | `systemctl --user stop py-debug-mcp.service` |
| **Restart** | `systemctl --user restart py-debug-mcp.service` |
| **Logs (follow)** | `journalctl --user -u py-debug-mcp.service -f` |
| **Logs (last 50)** | `journalctl --user -u py-debug-mcp.service -n 50` |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `py-debug-mcp: not found` on start | The `ExecStart` path is wrong. Run `command -v py-debug-mcp` and update the unit file, or ensure `~/.local/bin` is on `PATH` |
| Service starts then stops immediately | Port 9718 is already in use, often by a leftover non-systemd process after an upgrade. Find the listener with `ss -Hltnp 'sport = :9718'` and check its unit with `ps -o uunit= -p <PID>`. If that is not `py-debug-mcp.service`, follow [Upgrade the service](#8-upgrade-the-service), or change the port in the unit file. |
| Service not starting after reboot | Lingering is not enabled. Run `sudo loginctl enable-linger $USER` (see [step 1](#1-enable-lingering)) |
| `Failed to connect to bus` over SSH | `XDG_RUNTIME_DIR` is not set. Run `export XDG_RUNTIME_DIR=/run/user/$(id -u)` before using `systemctl --user` |
| Signal `TERM` or exit code 143 after stop | Normal: the stop signal ended the process |
| `No module named debugpy` during `create_session` | The debuggee interpreter selected by `runner` / `python_executable` cannot import `debugpy`. Install `debugpy` in the target venv/project, or pass `runner=[]` with a `python_executable` that already has it |
| Permission denied on unit file | Ensure the file is owned by your user: `chown $(whoami) ~/.config/systemd/user/py-debug-mcp.service` |

For general `py-debug-mcp` troubleshooting (not systemd-specific), see
[troubleshooting.md](troubleshooting.md).

---

## Source Checkout Unit File Variant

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
  echo "Error: uv not found in PATH. Install it first: https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi
UV_DIR="$(dirname "$UV_PATH")"
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/py-debug-mcp.service << EOF
[Unit]
Description=py-debug-mcp DAP debug server (SSE on port 9718)

[Service]
Type=simple
WorkingDirectory=${REPO_ROOT}
ExecStart="${UV_PATH}" run py-debug-mcp --port 9718
Restart=on-failure
RestartSec=5
Environment="PATH=${UV_DIR}:/usr/local/bin:/usr/bin:/bin"

[Install]
WantedBy=default.target
EOF
)
```

> **Upgrade (source checkout variant):** Run `git pull && uv sync --dev`
> from the repository root, then `systemctl --user restart py-debug-mcp.service`.
