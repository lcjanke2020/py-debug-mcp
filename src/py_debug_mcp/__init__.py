"""py-debug-mcp — DAP debugger server exposed via MCP.

Architecture
------------
Server (``py_debug_mcp.server``)
    Manages debugpy/DAP sessions: it launches the debuggee, keeps the DAP
    connection alive, and relays debug-adapter commands.

    The server is exposed via the **Model Context Protocol** (MCP) and
    provides 27 tools for session management, breakpoints, stepping,
    variable inspection, expression evaluation, stack traces, and more.

Core modules
    ``dap_client``          Low-level DAP protocol over TCP.
    ``page_inspector``      Browser page state extraction via DAP evaluate.
"""
