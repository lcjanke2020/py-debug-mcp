"""Page state inspection via DAP evaluate.

Extracts current page URL, title, and visible text content at each
debugger breakpoint when the debuggee has a Playwright ``page`` object
in scope.  When ``page`` is **not** present (for example, debugging a
plain Python script with no Playwright dependency), the inspector
gracefully reports unavailability instead of returning per-field error
strings — see `inspect()` and `is_available()`.
"""

from contextlib import suppress
from typing import Any, TYPE_CHECKING


if TYPE_CHECKING:
    from py_debug_mcp.dap_client import DAPClient

# Sentinel marker used to distinguish "page is undefined" from any other
# evaluation failure.  Any DAP response that contains this marker means
# the debuggee has no Playwright page object in scope.
_NAME_ERROR_MARKERS = ("NameError", "name 'page' is not defined")


class PageInspector:
    def __init__(self, dap_client: DAPClient) -> None:
        self.dap = dap_client

    def is_available(self, frame_id: int) -> bool:
        """Probe whether a Playwright ``page`` object is in scope.

        Returns True only when ``page`` exists *and* exposes a Playwright
        Page-shaped API (a ``locator`` callable).  This avoids
        misclassifying unrelated variables that happen to be named
        ``page`` (e.g. an integer counter or a dict in plain script
        debugging).

        DAP runtime/transport exceptions are treated as *available*
        unless they contain a page-name-error marker, so real debugger
        failures surface in `inspect()` rather than being silently
        masked as "no Playwright".
        """
        try:
            result: dict[str, Any] = self.dap.evaluate(
                "callable(getattr(page, 'locator', None))",
                frame_id,
                track_reference=False,
            )
        except (RuntimeError, ConnectionError, TimeoutError) as e:
            message = str(e)
            return not any(marker in message for marker in _NAME_ERROR_MARKERS)
        body = result.get("body", {})
        rendered = str(body.get("result", "")).strip()
        if any(marker in rendered for marker in _NAME_ERROR_MARKERS):
            return False
        # debugpy renders booleans as the strings "True"/"False"
        return rendered == "True"

    def disable_timeouts(self, frame_id: int) -> None:
        """Disable the timeouts of the Playwright page in scope, so a paused session does not trip them.

        The settings belong to one page object.  A test session creates a
        new page for each test, so this runs at every stop and not once
        for the session.
        """
        # Non-fatal — timeouts may fire during long pauses
        with suppress(Exception):
            self.dap.evaluate("(page.set_default_timeout(0), page.set_default_navigation_timeout(0))", frame_id, track_reference=False)

    def inspect(self, frame_id: int) -> dict[str, Any]:
        """Extract page state at the current breakpoint.

        Returns ``{"available": False, "message": "..."}`` when no
        Playwright ``page`` object is in scope (e.g. when debugging a
        plain Python script).  Otherwise returns a dict with ``url``,
        ``title``, and ``body_text`` (and ``available: True``).
        """
        if not self.is_available(frame_id):
            return {
                "available": False,
                "message": (
                    "No Playwright `page` object is in scope at the current "
                    "frame.  This is expected for non-Playwright debug "
                    "sessions (plain Python scripts, REST servers, etc.)."
                ),
            }
        return {
            "available": True,
            "url": self._eval(frame_id, "page.url"),
            "title": self._eval(frame_id, "page.title()"),
            "body_text": self._eval(frame_id, "page.locator('body').inner_text()[:1500]"),
        }

    def _eval(self, frame_id: int, expr: str) -> str:
        """Evaluate an expression via DAP and return the result string."""
        try:
            result: dict[str, Any] = self.dap.evaluate(expr, frame_id, track_reference=False)
            return str(result["body"]["result"])
        except (RuntimeError, ConnectionError, TimeoutError, KeyError) as e:
            return f"<error: {e}>"
