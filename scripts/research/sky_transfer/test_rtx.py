import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import rtx


class Capture:
    def synchronized_projection(self, request, *, compact=False):
        return request, compact


class Managed(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name)
        self.process = Mock()
        self.process.poll.return_value = None
        self.pilot = SimpleNamespace(B=self.out, ADAPTER="gpt-oss-20b",
            BINARY=Path(sys.executable).resolve(), study=SimpleNamespace(Capture=Capture), main=Mock())
        self.registry = Mock(MODEL="gpt-oss-20b")
        self.repl = Mock()
        self.repl.parse_args.return_value = SimpleNamespace(codex_bin=self.pilot.BINARY)
        self.repl.run.side_effect = lambda args: self.registry.run_daily(args, self.out, self.process)
        self.record = Mock()
        self.orig = Capture.synchronized_projection
        self.callback = self.registry.run_daily

    def run_batch(self):
        with patch.dict(os.environ), patch.dict(sys.modules, {"pilot": self.pilot}):
            return rtx.launch(self.repl, self.registry, self.out,
                              [("one", "A"), ("two", "B")], self.record)

    def test_isolated(self):
        calls = []
        def trial(argv, *, managed_rtx):
            i = len(calls)
            self.assertIs(managed_rtx, self.process)
            self.assertEqual(argv[1], f"r{i:02}")
            self.assertIn("--rehearsal", argv)
            self.assertEqual(argv[-1], "shadow_capture")
            self.assertEqual(Path(os.environ["UAEA_RUNTIME_BASE"]), self.out)
            self.assertFalse(Path(os.environ["UAEA_WEB_ENV_FILE"]).exists())
            q = {"input": []}
            obj = Capture()
            self.assertEqual(obj.synchronized_projection(q, compact=True), (q, True))
            projected, _ = obj.synchronized_projection(q)
            self.assertEqual(q["input"], [])
            self.assertEqual(projected["input"][0]["role"], "developer")
            calls.append((Path(argv[4]).read_text(), projected["input"][0]["content"][0]["text"]))
        self.pilot.main.side_effect = trial
        self.assertEqual(self.run_batch(), 0)
        self.assertEqual(calls, [("one", "A"), ("two", "B")])
        self.assertEqual(self.record.call_count, 2)
        self.repl.run.assert_called_once()
        self.assertEqual(self.repl.parse_args.call_args.args[0][:6], rtx.PROFILE)
        self.assertIs(self.registry.run_daily, self.callback)
        self.assertIs(Capture.synchronized_projection, self.orig)

    def test_dead(self):
        self.process.poll.return_value = 1
        with self.assertRaises(RuntimeError):
            self.run_batch()
        self.pilot.main.assert_not_called()

    def test_nonzero(self):
        self.pilot.main.return_value = 2
        with self.assertRaises(RuntimeError):
            self.run_batch()
        self.record.assert_not_called()
        self.assertIs(Capture.synchronized_projection, self.orig)
        self.assertIs(self.registry.run_daily, self.callback)

    def test_record_error(self):
        self.pilot.main.return_value = 0
        self.record.side_effect = ValueError
        with self.assertRaises(ValueError):
            self.run_batch()
        self.assertEqual(self.pilot.main.call_count, 1)


if __name__ == "__main__":
    unittest.main()
