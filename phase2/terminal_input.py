from __future__ import annotations

import codecs
import os
import shutil
import sys
import time
import unicodedata
from typing import Callable


def read_user_input(prompt: str, *, on_idle: Callable[[], None] | None = None,
                    timeout: float | None = None) -> str:
    """Read one REPL line using the terminal's native editor by default."""

    mode = os.environ.get("UAEA_REPL_INPUT_MODE", "basic").strip().lower()
    if mode in {"raw", "utf8-raw"}:
        if os.name == "posix" and sys.stdin.isatty() and sys.stdout.isatty():
            return _read_raw_utf8_line(prompt, on_idle=on_idle, timeout=timeout)
        if on_idle is not None or timeout is not None:
            return _read_polled_line(prompt, on_idle, timeout)
        return input(prompt)
    if on_idle is not None or timeout is not None:
        return _read_polled_line(prompt, on_idle, timeout)
    _enable_readline_if_available()
    return input(prompt)


def _enable_readline_if_available() -> None:
    if os.name != "posix":
        return
    try:
        import readline  # noqa: F401
    except ImportError:
        return


def _wait_readable(fd, deadline, on_idle):
    import select
    while True:
        if on_idle:
            on_idle()
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise TimeoutError("User input timed out")
        if select.select([fd], [], [], min(0.2, remaining) if remaining is not None else 0.2)[0]:
            return


def _read_polled_line(prompt, on_idle, timeout):
    sys.stdout.write(prompt)
    sys.stdout.flush()
    deadline = None if timeout is None else time.monotonic() + timeout
    _wait_readable(sys.stdin.fileno(), deadline, on_idle)
    value = sys.stdin.readline()
    if not value:
        raise EOFError
    return value.rstrip("\r\n")


def _read_raw_utf8_line(prompt: str, *, on_idle=None, timeout=None) -> str:
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    state = _Utf8LineState()
    deadline = None if timeout is None else time.monotonic() + timeout
    # Daily's leading newline separates turns; it is not part of the editable row.
    edit_prompt = prompt.rpartition("\n")[2]
    displayed = ""
    sys.stdout.write(prompt)
    sys.stdout.flush()
    try:
        tty.setraw(fd)
        while True:
            if on_idle is not None or timeout is not None:
                _wait_readable(fd, deadline, on_idle)
            data = os.read(fd, 1)
            action = state.feed(data)
            if action == "submit":
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return state.text()
            if action == "interrupt":
                raise KeyboardInterrupt
            if action == "eof":
                raise EOFError
            if action == "redraw":
                value = state.text()
                _redraw(edit_prompt, displayed, value)
                displayed = value
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def _redraw(prompt: str, previous: str, value: str) -> None:
    if value.startswith(previous):
        # Let the terminal wrap newly typed text exactly once.
        sys.stdout.write(value[len(previous):])
    else:
        columns, lines = shutil.get_terminal_size()
        wraps = _wrapped_rows(prompt + previous, columns)
        clear = "\r\x1b[2K" + "\x1b[A\x1b[2K" * min(wraps, lines - 1)
        sys.stdout.write(clear + prompt + value)
    sys.stdout.flush()


def _wrapped_rows(text: str, columns: int) -> int:
    rows = column = 0
    for char in text:
        if unicodedata.combining(char):
            continue
        width = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        # A full row wraps only when the next character arrives.
        if column + width > columns:
            rows += 1
            column = 0
        column += width
    return rows


class _Utf8LineState:
    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._chars: list[str] = []
        self._escape_bytes_to_ignore = 0

    def text(self) -> str:
        return "".join(self._chars)

    def feed(self, data: bytes) -> str:
        if self._escape_bytes_to_ignore > 0:
            self._escape_bytes_to_ignore -= 1
            return "redraw"
        if data in {b"\r", b"\n"}:
            self._flush_decoder()
            return "submit"
        if data == b"\x03":
            return "interrupt"
        if data == b"\x04":
            return "eof" if not self._chars else "submit"
        if data == b"\x15":
            self._decoder.reset()
            self._chars.clear()
            return "redraw"
        if data in {b"\x7f", b"\b"}:
            self._decoder.reset()
            if self._chars:
                self._chars.pop()
            return "redraw"
        if data == b"\x1b":
            self._decoder.reset()
            self._escape_bytes_to_ignore = 2
            return "redraw"

        decoded = self._decoder.decode(data, final=False)
        for char in decoded:
            if char == "\t":
                self._chars.append(" ")
            elif char >= " " and not 0xD800 <= ord(char) <= 0xDFFF:
                self._chars.append(char)
        return "redraw" if decoded else "continue"

    def _flush_decoder(self) -> None:
        decoded = self._decoder.decode(b"", final=True)
        for char in decoded:
            if char >= " " and not 0xD800 <= ord(char) <= 0xDFFF:
                self._chars.append(char)
        self._decoder.reset()
