"""Entry point for the py-debug-mcp server."""

import sys


def main_server() -> None:
    """Start the py-debug-mcp server (SSE transport).

    Flags:
        --port PORT  Server port (default: 9718, or PY_DEBUG_MCP_PORT env).
        --host HOST  Bind address (default: 127.0.0.1).
    """
    from py_debug_mcp.server.mcp_app import run_server  # noqa: PLC0415

    args = sys.argv[1:]
    port = None
    host = "127.0.0.1"

    i = 0
    while i < len(args):
        if args[i] == "--port" and i + 1 < len(args) and not args[i + 1].startswith("-"):
            try:
                port = int(args[i + 1])
            except ValueError:
                print(f"Error: --port requires a numeric value, got {args[i + 1]!r}", file=sys.stderr)
                sys.exit(2)
            i += 2
        elif args[i] == "--host" and i + 1 < len(args) and not args[i + 1].startswith("-"):
            host = args[i + 1]
            i += 2
        elif args[i] in ("--help", "-h"):
            print(
                "Usage: py-debug-mcp [--port PORT] [--host HOST] [--help]\n"
                "\n"
                "Start the py-debug-mcp server (SSE transport).\n"
                "\n"
                "Options:\n"
                "  --port PORT  Server port (default: 9718, or PY_DEBUG_MCP_PORT env)\n"
                "  --host HOST  Bind address (default: 127.0.0.1)\n"
                "  -h, --help   Show this help message and exit",
            )
            sys.exit(0)
        else:
            print(
                f"Error: unknown or malformed argument {args[i]!r}. Usage: py-debug-mcp [--port PORT] [--host HOST] [--help]. Run with --help for details.",
                file=sys.stderr,
            )
            sys.exit(1)

    run_server(port=port, host=host)
