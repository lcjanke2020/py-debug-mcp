# Design decisions

## 2026-12-16 · Cancel pending launches when the server stops

A launch worker owns its program until registration. If shutdown wins that
race, the worker stops the launch and the session never becomes visible.
This lets a slow environment setup have a long connection timeout without
making the server wait that long to exit.

We kept the existing process groups on Linux and macOS so programs retain
terminal access and a status check cannot kill a background process.
Custom runners there must use `exec` or forward SIGTERM and wait for Python.
Windows keeps its existing Job Object for each launch.

[Compare the four approaches](docs/pending-launch-shutdown.md) · [Issue #9](https://github.com/lcjanke2020/py-debug-mcp/issues/9)
