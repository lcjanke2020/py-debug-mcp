"""Unit tests for PageInspector graceful Playwright degradation."""

from unittest.mock import call, MagicMock

import pytest

from py_debug_mcp.page_inspector import PageInspector


def _make_inspector(probe_response: object) -> PageInspector:
    """Create a PageInspector whose dap.evaluate() returns *probe_response*.

    *probe_response* may be either a dict (used as-is) or an Exception
    instance (raised from .evaluate()).
    """
    dap = MagicMock()
    if isinstance(probe_response, BaseException):
        dap.evaluate.side_effect = probe_response
    else:
        dap.evaluate.return_value = probe_response
    return PageInspector(dap)


class TestIsAvailable:
    def test_true_when_probe_evaluates_to_true(self) -> None:
        # Playwright's Page exposes a callable .locator attribute.
        inspector = _make_inspector({"body": {"result": "True"}})
        assert inspector.is_available(frame_id=1) is True

    def test_false_when_probe_evaluates_to_false(self) -> None:
        # `page` exists but isn't a Playwright Page (e.g. an int counter
        # or a dict named 'page' in a plain Python script) — no
        # `.locator` callable, so the probe returns False.
        inspector = _make_inspector({"body": {"result": "False"}})
        assert inspector.is_available(frame_id=1) is False

    def test_false_when_evaluator_returns_name_error_text(self) -> None:
        inspector = _make_inspector(
            {
                "body": {"result": "NameError: name 'page' is not defined"},
            }
        )
        assert inspector.is_available(frame_id=1) is False

    def test_false_when_evaluator_raises_name_error(self) -> None:
        inspector = _make_inspector(RuntimeError("NameError: name 'page' is not defined"))
        assert inspector.is_available(frame_id=1) is False

    def test_true_when_evaluator_raises_unrelated_error(self) -> None:
        # Some other transient DAP error — still report available so
        # the real failure surfaces in inspect() rather than being
        # silently masked as "no Playwright".
        inspector = _make_inspector(TimeoutError("DAP timeout"))
        assert inspector.is_available(frame_id=1) is True

    def test_unexpected_probe_exception_propagates(self) -> None:
        inspector = _make_inspector(ValueError("unexpected payload"))
        with pytest.raises(ValueError, match="unexpected payload"):
            inspector.is_available(frame_id=1)


class TestInspect:
    def test_returns_unavailable_for_non_playwright_session(self) -> None:
        inspector = _make_inspector(
            {
                "body": {"result": "NameError: name 'page' is not defined"},
            }
        )
        result = inspector.inspect(frame_id=1)
        assert result["available"] is False
        assert "message" in result

    def test_returns_unavailable_when_page_is_not_playwright_shaped(self) -> None:
        # A non-Playwright variable named `page` (e.g. an int) — the
        # probe returns "False" from `callable(getattr(page, 'locator', None))`
        # and inspect() should treat it as unavailable rather than
        # surfacing garbage URL/title fields.
        inspector = _make_inspector({"body": {"result": "False"}})
        result = inspector.inspect(frame_id=1)
        assert result["available"] is False

    def test_returns_full_state_for_playwright_session(self) -> None:
        # First evaluate() is the is_available() probe; subsequent
        # evaluates feed the URL / title / body_text fields.
        dap = MagicMock()
        dap.evaluate.side_effect = [
            {"body": {"result": "True"}},  # is_available probe
            {"body": {"result": "https://example.com"}},  # page.url
            {"body": {"result": "Example"}},  # page.title()
            {"body": {"result": "Hello world"}},  # body text
        ]
        inspector = PageInspector(dap)
        result = inspector.inspect(frame_id=1)
        assert result["available"] is True
        assert result["url"] == "https://example.com"
        assert result["title"] == "Example"
        assert result["body_text"] == "Hello world"


class TestDisableTimeouts:
    _OVERRIDES = "(page.set_default_timeout(0), page.set_default_navigation_timeout(0))"

    def test_the_overrides_are_applied_at_every_stop(self) -> None:
        """Each test of a session has its own page, so one application per session is not enough."""
        dap = MagicMock()
        inspector = PageInspector(dap)

        inspector.disable_timeouts(frame_id=1)
        inspector.disable_timeouts(frame_id=7)

        assert dap.evaluate.call_args_list == [call(self._OVERRIDES, 1, track_reference=False), call(self._OVERRIDES, 7, track_reference=False)]

    def test_a_failure_is_ignored(self) -> None:
        inspector = _make_inspector(RuntimeError("NameError: name 'page' is not defined"))
        inspector.disable_timeouts(frame_id=1)
