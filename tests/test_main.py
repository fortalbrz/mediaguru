"""``ensure_utf8_streams``: emoji must never crash a legacy-encoded stream."""

from __future__ import annotations

import io

from mediaguru.__main__ import ensure_utf8_streams


def make(encoding: str) -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(), encoding=encoding)


def test_legacy_stream_becomes_utf8() -> None:
    stream = make("cp1252")
    ensure_utf8_streams([stream])
    stream.write("alert \U0001f6a8")
    stream.flush()
    assert stream.encoding == "utf-8"
    assert "\U0001f6a8".encode() in stream.buffer.getvalue()  # type: ignore[attr-defined]


def test_utf8_stream_is_kept_and_made_lenient() -> None:
    stream = make("utf-8")
    ensure_utf8_streams([stream])
    assert stream.encoding == "utf-8"
    assert stream.errors == "replace"


def test_stream_without_reconfigure_is_ignored() -> None:
    class Bare:
        encoding = "cp1252"

    ensure_utf8_streams([Bare()])  # type: ignore[list-item]


def test_real_windows_console_is_left_alone() -> None:
    class _WindowsConsoleIO:
        pass

    class Buffer:
        raw = _WindowsConsoleIO()

    class Console:
        encoding = "cp1252"
        buffer = Buffer()

        def reconfigure(self, **_: str) -> None:
            raise AssertionError("must not reconfigure a real console")

    ensure_utf8_streams([Console()])  # type: ignore[list-item]
