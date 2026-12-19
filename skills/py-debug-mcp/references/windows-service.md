# Run py-debug-mcp at Windows 11 sign-in

Task Scheduler can start the SSE server in the background when you sign in.
While you stay signed in, you can close PowerShell or disconnect your MCP
client and reconnect to the same paused program. Save your work and end
sessions before signing out or restarting the server. After a reboot,
sign in again to start a fresh server.

> **Use only on a trusted computer.** The server has no authentication.
> Any local user or process that can reach it can run Python as your account
> and control all sessions. Keep the listener on `127.0.0.1`, use normal
> privileges and keep the installation, launcher and log private. No firewall
> change is needed.

On Windows 11 x64 with PowerShell 7, Python 3.14 and uv 0.11.16, we
verified on-demand start, stop and restart, then automatic startup at
sign-in after a reboot. We haven't tested signing out and back in without
rebooting or switching to battery power. Verify the trigger at your next
sign-in.

[Setup](#1-identify-the-account-and-installation) ·
[Verify](#5-verify-the-listener-and-the-mcp-connection) ·
[Stop, update or remove](#6-stop-update-or-remove) ·
[Troubleshooting](#troubleshooting)

## 1. Identify the account and installation

Use a regular PowerShell 7 window as the user who will run the debugger.
Run the blocks in order in the same window. If a command fails, fix it
before continuing. To manage the task later, rerun just this first block
with the same port.

```powershell
$ErrorActionPreference = 'Stop'
Import-Module "$env:SystemRoot\System32\WindowsPowerShell\v1.0\Modules\ScheduledTasks\ScheduledTasks.psd1"
$account = [Security.Principal.WindowsIdentity]::GetCurrent()
$taskName = "py-debug-mcp-$($account.User.Value)"
$port = 9718
$serviceDir = Join-Path $env:LOCALAPPDATA 'py-debug-mcp\service'
$launcher = Join-Path $serviceDir 'serve.py'
$log = Join-Path $serviceDir 'server.log'
```

Use [uv](https://docs.astral.sh/uv/). Windows process tree cleanup requires
py-debug-mcp 0.1.3 or later. Earlier releases can leave child processes
running when the task stops.
For a fresh install, run `uv tool install --python 3.14 "py-debug-mcp>=0.1.5"`
or run `uv tool install --python 3.14 .` from a trusted checkout with
[Windows Job Object cleanup](https://github.com/lcjanke2020/py-debug-mcp/pull/21).
If you already have the tool installed, check it below before replacing anything.

Locate uv and the server environment. The task needs stable, absolute paths.
It won't run your PowerShell profile or activate the terminal's environment.

```powershell
$uv = (Get-Command uv.exe -CommandType Application | Select-Object -First 1).Source
$uvDir = Split-Path -Parent $uv
$toolDir = & $uv tool dir
if ($LASTEXITCODE -ne 0) { throw 'Cannot locate the uv tool directory' }
$serverEnv = Join-Path $toolDir 'py-debug-mcp'
```

For development with `uv sync --dev`, replace the last assignment with
`$serverEnv = (Get-Item -LiteralPath '.\.venv').FullName` from the checkout
root. The task will run that checkout's code. Stop it before switching branches.

Check the interpreter and cleanup implementation. If either import fails,
stop here. If you already registered a task, follow the
[upgrade instructions](#6-stop-update-or-remove). Otherwise, stop any
running server before replacing an older tool. For PyPI, run
`uv tool install --python 3.14 "py-debug-mcp>=0.1.5"`. This also replaces
an older pin. For a source install, run `uv tool install --reinstall --python 3.14 .`
in the updated checkout. Then repeat the checks below.

```powershell
$pythonw = (Get-Item -LiteralPath (Join-Path $serverEnv 'Scripts\pythonw.exe')).FullName
$python = (Get-Item -LiteralPath (Join-Path $serverEnv 'Scripts\python.exe')).FullName
& $python -I -c "from py_debug_mcp.entry import main_server; from py_debug_mcp.windows_process import WindowsProcess"
if ($LASTEXITCODE -ne 0) { throw 'Check the server installation' }
```

## 2. Prepare the windowless launcher

`pythonw.exe` starts without a console. [Python can leave the output streams
unset](https://docs.python.org/3.14/library/sys.html#sys.__stderr__), which can
prevent Uvicorn from starting. The launcher opens both streams on a log in
`%LOCALAPPDATA%\py-debug-mcp\service` **before** importing the server. It puts
uv on `PATH` for projects without a virtual environment and calls the server
directly so the scheduled action stays alive.

```powershell
if (Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue) {
    throw "Task already exists. Inspect $taskName before changing it."
}
if (Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq $port) {
    throw "Inspect the listener on port $port or choose another port."
}
New-Item -ItemType Directory -Path $serviceDir -Force | Out-Null
@'
import os
import sys
from pathlib import Path

base = Path(__file__).resolve().parent
sys.stdout = sys.stderr = (base / "server.log").open("a", encoding="utf-8", buffering=1)
os.environ["PATH"] = sys.argv.pop(1) + os.pathsep + os.environ["PATH"]
print(f"Starting py-debug-mcp PID {os.getpid()}")

from py_debug_mcp.entry import main_server

main_server()
'@ | Out-File -LiteralPath $launcher -Encoding utf8 -NoClobber
```

If the task or launcher already exists, stop here and inspect it before
reusing it. If the [port is busy](troubleshooting.md#port-already-in-use),
leave other programs alone and choose a different port in step 1 and in
your client.

## 3. Preview the task

This builds the task in memory. If a task with this name already exists,
the preview shows its saved action and settings first. The trigger and principal
use the same account. The [interactive logon type](https://learn.microsoft.com/en-us/windows/win32/taskschd/principal-logontype)
uses your existing sign-in without storing a password in the launcher.

```powershell
$arguments = '-I "{0}" "{1}" --host 127.0.0.1 --port {2}' -f $launcher,$uvDir,$port
$action = New-ScheduledTaskAction -Execute $pythonw -WorkingDirectory $serviceDir -Argument $arguments
$principal = New-ScheduledTaskPrincipal -UserId $account.Name -LogonType Interactive -RunLevel Limited
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $account.Name
$options = @{
    Priority = 4
    ExecutionTimeLimit = [TimeSpan]::Zero
    MultipleInstances = 'IgnoreNew'
    AllowStartIfOnBatteries = $true
    DontStopIfGoingOnBatteries = $true
    RestartCount = 3
    RestartInterval = New-TimeSpan -Minutes 1
}
$settings = New-ScheduledTaskSettingsSet @options
$definition = New-ScheduledTask -Action $action -Principal $principal -Trigger $trigger -Settings $settings
$fields = 'Priority', 'ExecutionTimeLimit', 'MultipleInstances', 'RunOnlyIfIdle',
    'DisallowStartIfOnBatteries', 'StopIfGoingOnBatteries', 'RestartCount', 'RestartInterval'
$existing = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue
if ($existing) {
    'Registered task'
    $existing.Actions | Format-List Execute,Arguments,WorkingDirectory
    $existing.Settings | Format-List -Property $fields
}
'Proposed task'
$definition.Actions | Format-List Execute,Arguments,WorkingDirectory
$definition.Settings | Format-List -Property $fields
$definition.Principal | Format-List UserId,LogonType,RunLevel
$definition.Triggers | Format-List UserId,Enabled
```

Confirm the executable, quoted paths, port and account. Look for `Interactive`
and `Limited`. [Task priority 4](https://learn.microsoft.com/en-us/windows/win32/taskschd/taskschedulerschema-priority-settingstype-element)
gives the server normal CPU, I/O and memory priority. At the default of 7,
the server and the programs it launches can run below normal priority.

An [execution time limit](https://learn.microsoft.com/en-us/windows/win32/taskschd/tasksettings-executiontimelimit)
of `PT0S` removes the default 72-hour cutoff. The
[other settings](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasksettingsset)
allow starting and continuing on battery without waiting for idle time.
`IgnoreNew` ignores duplicate starts while running. The task requests up to
three [retries](https://learn.microsoft.com/en-us/windows/win32/taskschd/taskschedulerschema-restartonfailure-settingstype-element)
a minute apart. Check the listener after a failure. In a test on Windows 11,
a manually started task without a trigger returned exit code 1 and stayed
stopped past the retry interval.

## 4. Enable sign-in startup and start now

**This step enables automatic startup for your account.** Register once,
then start the task manually so you can check it before signing out.

```powershell
Register-ScheduledTask -TaskPath '\' -TaskName $taskName -InputObject $definition
Start-ScheduledTask -TaskPath '\' -TaskName $taskName
```

## 5. Verify the listener and the MCP connection

Wait a few seconds. Expect `Running`. Find the live listener's process ID
in the log and check its command line for your launcher and port. Each
launch attempt writes a PID, including `--help`, so the last entry can
belong to another process. The virtual environment can start a second
`pythonw.exe`, so the listener may be a child of the task's action process.

```powershell
Get-ScheduledTask -TaskName $taskName -TaskPath '\' | Format-List TaskName,State
Get-ScheduledTaskInfo -TaskName $taskName -TaskPath '\' | Format-List LastRunTime,LastTaskResult
$listener = Get-NetTCPConnection -State Listen -LocalAddress '127.0.0.1' -LocalPort $port
Select-String -LiteralPath $log -Pattern "^Starting py-debug-mcp PID $($listener.OwningProcess)$" |
    Select-Object -Last 1 -ExpandProperty Line
Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)" |
    Format-List ProcessId,ExecutablePath,CommandLine
"http://127.0.0.1:$port/sse"
```

If the PID is missing or the command line differs, check the task and log
before connecting. Once you've verified the listener, connect your MCP client to the URL
printed above. Call the MCP tool `health_check` and expect `{"ok": true, "status": "running"}`.
There is no HTTP `/health` route.

For a [first session](https://github.com/lcjanke2020/py-debug-mcp#first-session),
pass the same absolute project `cwd` to `check_environment` and `create_session`,
for example `C:/work/example`. The task starts in the service directory.
A relative script path resolves against the supplied `cwd`. To recover a pause
after reconnecting, call `list_sessions` and then `get_status` with the session ID.

**At your next sign-in**, repeat these checks before manually starting
anything. That verifies the trigger as well as the action.

## 6. Stop, update or remove

End each session with `terminate_session` first. The task has no console
to receive Ctrl+C. [Task Scheduler can force termination](https://learn.microsoft.com/en-us/windows/win32/api/taskschd/nf-taskschd-itasksettings-put_allowhardterminate).
When the server exits, Windows closes its last handle to each
[Job Object](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_basic_limit_information)
and ends the remaining local processes in that job. Python cleanup handlers
may never run and unsaved work can be lost. Start programs that need to
outlive a session separately.

```powershell
Stop-ScheduledTask -TaskPath '\' -TaskName $taskName
Get-ScheduledTask -TaskPath '\' -TaskName $taskName | Format-List State
Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq $port |
    Format-Table LocalAddress,LocalPort,OwningProcess
```

Wait for the task to leave `Running` and for **its own** listener to
disappear. Repeat the last two commands as needed. If another program owns
the port, leave it running and [change the task's port](#change-the-port).
Stopping leaves the sign-in trigger in place.

- **Restart** with `Start-ScheduledTask -TaskPath '\' -TaskName $taskName`.
  Repeat step 5 and reconnect the client. Launch new sessions.
- **Rotate the log** while stopped. Rename `server.log` in the service
  directory. The next start creates a fresh file. Logs can contain file
  paths and connection identifiers. Keep only what you need.
- **Upgrade** while stopped. For a tool installed from source, run
  `uv tool install --reinstall --python 3.14 .` in the updated checkout.
  For PyPI, `uv tool upgrade py-debug-mcp` respects the original version
  constraints. To replace a pin below 0.1.5, run
  `uv tool install --python 3.14 "py-debug-mcp>=0.1.5"` instead.
  For a development environment rerun `uv sync --dev`.
  Repeat [step 1](#1-identify-the-account-and-installation)
  with the same port, then [preview the task](#3-preview-the-task).
  Compare `Execute` (the path to `pythonw.exe`), `Arguments` (including
  the uv directory), `WorkingDirectory` and the task settings in both
  sections. [Starting a task](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/start-scheduledtask)
  uses its registered definition. If the action and settings already match,
  restart the task. To apply a change, **even just a new `Priority`**, review
  the launcher, unregister the stopped task below and repeat steps 4–5.
- **Suspend startup** with `Disable-ScheduledTask -TaskPath '\' -TaskName $taskName`.
  Use `Enable-ScheduledTask` with the same arguments to restore it.
- **Remove startup** by unregistering the stopped task. Review the confirmation.

```powershell
Unregister-ScheduledTask -TaskPath '\' -TaskName $taskName
```

Unregistering leaves the installation, launcher and logs in place. Review the
service directory before deleting files. Keep
`%LOCALAPPDATA%\py-debug-mcp\breakpoints.sqlite3` to preserve saved breakpoints.

## Troubleshooting

| Symptom | Check |
|---|---|
| The task exits before writing a log | Inspect the action path, working directory and last task result. While stopped, run `& $python -I $launcher $uvDir --help` with the step 1 variables and check the log. |
| The task stays stopped after a failure | Correct the cause, run `Start-ScheduledTask -TaskPath '\' -TaskName $taskName` and repeat step 5. |
| The task starts but no listener appears | Run `Get-Content -LiteralPath $log -Tail 30`. Check for an import error or a port conflict. |
| The port is busy or the client connects to the wrong process | Check the listener against the log in step 5. If another program owns the port, [change the port](#change-the-port). |
| A project with no virtual environment fails | Recheck the directory containing `uv.exe` in the task arguments. Pass the target `cwd` explicitly. |
| Tools fail after a server restart | Verify the listener again, then [restart your MCP client](troubleshooting.md#mcp-tools-fail-after-server-restart). |
| A project remains locked | Check the server build and the remaining processes for that project. Avoid stopping all Python processes by name. |

### Change the port

Task Scheduler stores the port in the action's arguments. Changing `$port`
in PowerShell alone leaves a registered task on its old port.

1. Confirm the other listener's identity using its PID and command line.
   Leave it running. Stop the debugger task if running and unregister it
   using [step 6](#6-stop-update-or-remove). Keep `serve.py`.
2. Repeat [step 1](#1-identify-the-account-and-installation) with a free
   port. Check that the existing `serve.py` matches the launcher in
   [step 2](#2-prepare-the-windowless-launcher) and reuse it without rewriting it.
3. Repeat [steps 3–5](#3-preview-the-task) to build the new action, register
   it and verify the listener. Update the MCP client with the printed URL
   and reconnect.
