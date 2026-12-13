from __future__ import annotations

import io
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from phase2.terminal_input import _Utf8LineState, _read_raw_utf8_line, _redraw, _wrapped_rows


class TerminalInputTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "raw tty input requires termios")
    def test_daily_prompt_separator_printed_only_once_during_editing(self):
        for prompt in ("\n你> ", "\n你 [联网可用]> ", "\n联网查询> ", "[USER] "):
            keys = "a中\x7f文\x15重试\r".encode()
            with self.subTest(prompt=prompt), redirect_stdout(io.StringIO()) as screen, \
                    patch("sys.stdin"), patch("tty.setraw"), patch("termios.tcgetattr"), \
                    patch("termios.tcsetattr"), patch("os.read", side_effect=[bytes([b]) for b in keys]):
                self.assertEqual(_read_raw_utf8_line(prompt), "重试")
                edit = screen.getvalue()[len(prompt):-2]
                self.assertTrue(screen.getvalue().startswith(prompt + "a中"))
                self.assertTrue(screen.getvalue().endswith("重试\r\n"))
                self.assertNotIn("\n", edit)
                self.assertEqual(edit.count(prompt.lstrip("\n")), 2)

    def test_wrapped_text_echoes_only_the_new_character_and_clears_its_own_rows(self):
        self.assertEqual(_wrapped_rows("你> abcd", 8), 0)
        self.assertEqual(_wrapped_rows("你> abc中", 8), 1)
        with patch("shutil.get_terminal_size", return_value=(8, 24)), redirect_stdout(io.StringIO()) as screen:
            _redraw("你> ", "abc", "abc中")
            self.assertEqual(screen.getvalue(), "中")
            _redraw("你> ", "abc中", "abc")
            self.assertEqual(screen.getvalue(), "中\r\x1b[2K\x1b[A\x1b[2K你> abc")

    def test_backspace_removes_one_complete_chinese_character(self):
        state = _Utf8LineState()

        for byte in "中文".encode("utf-8"):
            state.feed(bytes([byte]))
        state.feed(b"\x7f")
        action = state.feed(b"\n")

        self.assertEqual(action, "submit")
        self.assertEqual(state.text(), "中")

    def test_backspace_after_chinese_character_allows_clean_ascii_continuation(self):
        state = _Utf8LineState()

        for byte in "查".encode("utf-8"):
            state.feed(bytes([byte]))
        state.feed(b"\x7f")
        state.feed(b"a")
        state.feed(b"\n")

        self.assertEqual(state.text(), "a")

    def test_ctrl_u_clears_current_line(self):
        state = _Utf8LineState()

        for byte in "查询LoRA".encode("utf-8"):
            state.feed(bytes([byte]))
        state.feed(b"\x15")
        for byte in "LoRA".encode("utf-8"):
            state.feed(bytes([byte]))
        state.feed(b"\n")

        self.assertEqual(state.text(), "LoRA")

    def test_arrow_escape_sequence_is_not_inserted_into_input(self):
        state = _Utf8LineState()

        state.feed(b"a")
        state.feed(b"\x1b")
        state.feed(b"[")
        state.feed(b"D")
        state.feed(b"b")
        state.feed(b"\n")

        self.assertEqual(state.text(), "ab")


if __name__ == "__main__":
    unittest.main()
