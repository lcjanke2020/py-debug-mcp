"""Read the tool calls of a sample from the transcript of Inspect."""

from typing import TYPE_CHECKING

from inspect_ai.event import ToolEvent
from inspect_ai.model import ContentText

from debug_evals.scoring.trace import ToolCall, parse_answer


if TYPE_CHECKING:
    from collections.abc import Iterable

ERROR_LENGTH = 500


def calls_from_events(events: Iterable[object]) -> list[ToolCall]:
    """Return the tool calls among the events of a sample, in the order in which they were made.

    The turn of a call is the id of the assistant message that issued it.
    """
    calls: list[ToolCall] = []
    for event in events:
        if not isinstance(event, ToolEvent):
            continue
        text = _text(event.result)
        if event.error is not None:
            answer, error = None, event.error.message
        else:
            answer = parse_answer(text)
            error = None if answer is not None else text[:ERROR_LENGTH]
        calls.append(ToolCall(tool=event.function, arguments=dict(event.arguments), answer=answer, error=error, turn=event.call_message_id))
    return calls


def _text(result: object) -> str:
    """Return the text of a tool result.  A tool of an MCP server answers with a list of content parts."""
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        return "".join(part.text for part in result if isinstance(part, ContentText))
    return ""
