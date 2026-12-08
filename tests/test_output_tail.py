"""Unit tests for OutputTail and the pipe drain that fills it."""

import os
import time

from py_debug_mcp.server.session_manager import _start_pipe_drain, OUTPUT_TAIL_BYTES, OutputTail


def _text_within(tail: OutputTail, expected: str, timeout: float = 5.0) -> str:
    """Poll *tail* until it holds *expected* or *timeout* passes; return what it holds."""
    deadline = time.monotonic() + timeout
    while tail.text() != expected and time.monotonic() < deadline:
        time.sleep(0.01)
    return tail.text()


class TestPipeDrain:
    def test_short_output_is_delivered_while_the_pipe_stays_open(self) -> None:
        """A few bytes must arrive without waiting for a full block or for
        end-of-file: after the debuggee exits, another process can still
        hold the write end of its output pipe.
        """
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb", buffering=0) as writer:
            tail = _start_pipe_drain(reader)
            writer.write(b"total=120\n")
            assert _text_within(tail, "total=120\n") == "total=120\n"

    def test_drain_stops_at_end_of_file(self) -> None:
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader:
            tail = _start_pipe_drain(reader)
            with os.fdopen(write_fd, "wb", buffering=0) as writer:
                writer.write(b"first ")
                writer.write(b"second")
            assert _text_within(tail, "first second") == "first second"


class TestOutputTail:
    def test_keeps_everything_below_the_limit(self) -> None:
        tail = OutputTail(max_bytes=64)
        tail.append(b"hello ")
        tail.append(b"world")
        assert tail.text() == "hello world"

    def test_discards_the_oldest_bytes_beyond_the_limit(self) -> None:
        tail = OutputTail(max_bytes=5)
        tail.append(b"hello")
        tail.append(b" world")
        assert tail.text() == "world"

    def test_a_chunk_larger_than_the_limit_keeps_its_end(self) -> None:
        tail = OutputTail(max_bytes=3)
        tail.append(b"abcdefgh")
        assert tail.text() == "fgh"

    def test_retained_size_stays_bounded_for_a_noisy_stream(self) -> None:
        tail = OutputTail()
        for _ in range(200):
            tail.append(b"x" * 65536)
        tail.append(b"END")
        text = tail.text()
        assert len(text) == OUTPUT_TAIL_BYTES
        assert text.endswith("xEND")

    def test_a_cut_through_a_multibyte_character_is_replaced(self) -> None:
        tail = OutputTail(max_bytes=3)
        tail.append("éé".encode())  # four bytes; the first one is cut off
        assert tail.text() == "�é"
