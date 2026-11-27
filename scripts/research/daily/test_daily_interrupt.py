"""Interrupt active work, but keep the terminal record and publication boundary intact."""
import signal
import unittest

import pilot


class InterruptTests(unittest.TestCase):
    def test_cancel_then_repeat_during_seal(self):
        prior = signal.getsignal(signal.SIGINT)
        published = []
        with self.assertRaises(SystemExit) as exit_status:
            with pilot.TurnInterrupt() as control:
                with self.assertRaises(KeyboardInterrupt):
                    signal.raise_signal(signal.SIGINT)
                control.begin_finalization()
                signal.raise_signal(signal.SIGINT)
                published.append("sealed")
        self.assertEqual(exit_status.exception.code, 130)
        self.assertEqual(published, ["sealed"])
        self.assertEqual(signal.getsignal(signal.SIGINT), prior)

    def test_first_interrupt_during_seal_preserves_real_failure(self):
        with self.assertRaisesRegex(OSError, "seal failed"):
            with pilot.TurnInterrupt() as control:
                control.begin_finalization()
                signal.raise_signal(signal.SIGINT)
                raise OSError("seal failed")
