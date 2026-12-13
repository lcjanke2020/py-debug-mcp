"""Bounded output capture for long-running debug sessions and environment probes."""

import logging
import threading
from typing import Any


logger = logging.getLogger(__name__)

# How much of each debuggee output stream a session keeps for status and
# error reports.
OUTPUT_TAIL_BYTES = 64 * 1024


class OutputTail:
    """Thread-safe buffer that keeps only the most recent bytes of a stream.

    A debuggee can run for a long time and print without limit, while
    status and error reports only show the end of its output.
    """

    def __init__(self, max_bytes: int = OUTPUT_TAIL_BYTES) -> None:
        self._max_bytes = max_bytes
        self._data = bytearray()
        self.drained = threading.Event()
        self._lock = threading.Lock()

    def append(self, chunk: bytes) -> None:
        """Add *chunk*, discarding the oldest bytes beyond the limit."""
        with self._lock:
            self._data += chunk
            excess = len(self._data) - self._max_bytes
            if excess > 0:
                del self._data[:excess]

    def text(self) -> str:
        """Return the retained output decoded as UTF-8; undecodable bytes are replaced."""
        with self._lock:
            data = bytes(self._data)
        return data.decode("utf-8", errors="replace")


def start_pipe_drain(pipe: Any, buffer: OutputTail | None = None) -> OutputTail:
    """Drain a subprocess pipe in a background thread to prevent buffer deadlock.

    On macOS the OS pipe buffer is typically 64 KB.  When the child process
    writes more than that without a reader, it blocks on the write and can
    no longer service DAP requests, which deadlocks the debug session.
    Continuously reading keeps the pipe empty; only the tail of what was
    read is retained.
    """
    buffer = buffer or OutputTail()

    def _drain() -> None:
        try:
            read = getattr(pipe, "read1", pipe.read)
            while True:
                # read1() returns as soon as any data is available.  read()
                # would wait for a full 4096 bytes or end-of-file, and
                # end-of-file does not come when the debuggee exits: the
                # debugpy adapter process it started still holds the pipe
                # open, so a short final output would never be delivered.
                chunk = read(4096)
                if not chunk:
                    break
                buffer.append(chunk)
        except (ValueError, OSError) as e:
            logger.debug("Pipe drain ended: %s", e)
        finally:
            buffer.drained.set()

    threading.Thread(target=_drain, daemon=True).start()
    return buffer
