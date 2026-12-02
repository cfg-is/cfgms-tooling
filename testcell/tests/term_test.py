#!/usr/bin/env python3
"""Tests for testcell/load/term.py: SIGTERM during a scenario's cleanup.

A signal is delivered by calling the SIGTERM handler installed at that moment, as the
interpreter would between bytecodes, so these tests run on every platform.
Stdlib only."""

import os
import signal
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "load"))

import term  # noqa: E402


def deliver_sigterm():
    handler = signal.getsignal(signal.SIGTERM)
    if not callable(handler):
        raise AssertionError(f"SIGTERM handler is {handler!r}, not a Python handler")
    handler(signal.SIGTERM, None)


class CleanupTests(unittest.TestCase):
    def test_a_sigterm_during_the_cleanup_is_raised_after_it(self):
        done = []

        def work():
            deliver_sigterm()          # noted, not raised: the cleanup goes on
            done.append("end")
        with term.sigterm_raises():
            with self.assertRaises(term.Terminated):
                term.cleanup(work, propagating=False)
        self.assertEqual(done, ["end"])

    def test_an_exception_already_ending_the_cycle_is_kept(self):
        # KeyboardInterrupt is propagating; a SIGTERM during the cleanup must not
        # replace it with Terminated.
        done = []

        def work():
            deliver_sigterm()
            done.append("end")
        with term.sigterm_raises():
            with self.assertRaises(KeyboardInterrupt) as cm:
                try:
                    raise KeyboardInterrupt
                finally:
                    term.cleanup(work, propagating=True)
        self.assertEqual(done, ["end"])
        self.assertIsNone(cm.exception.__context__)

    def test_a_sigterm_just_before_the_deferral_still_runs_the_cleanup(self):
        # The outer sigterm_raises handler fires after cleanup() was entered but before
        # its deferral is installed: the cleanup still runs, once, then Terminated.
        real = term.sigterm_deferred
        fired = []

        def early(*a, **kw):
            if not fired:
                fired.append(True)
                deliver_sigterm()      # still the raising handler here
            return real(*a, **kw)
        term.sigterm_deferred = early
        self.addCleanup(setattr, term, "sigterm_deferred", real)
        done = []
        with term.sigterm_raises():
            with self.assertRaises(term.Terminated):
                term.cleanup(lambda: done.append("end"), propagating=False)
        self.assertEqual(done, ["end"])

    def test_a_sigterm_handled_while_the_deferral_is_removed_is_not_lost(self):
        # The signal is pending when the deferral's handler is put back: the noting
        # handler runs during that signal.signal call, after work() returned. It must
        # still end the cycle with Terminated.
        real = term.signal.signal
        fired = []

        def restoring(signum, handler):
            current = signal.getsignal(signum)
            if not fired and getattr(current, "__name__", "") == "noted" and handler is not current:
                fired.append(True)
                current(signum, None)
            return real(signum, handler)
        term.signal.signal = restoring
        self.addCleanup(setattr, term.signal, "signal", real)
        done = []
        with term.sigterm_raises():
            with self.assertRaises(term.Terminated):
                term.cleanup(lambda: done.append("end"), propagating=False)
        self.assertEqual(done, ["end"])
        self.assertEqual(fired, [True])

    def test_a_noted_sigterm_survives_an_error_in_the_cleanup(self):
        # The row could not be written (OSError) after a SIGTERM was noted: the cycle
        # still ends with Terminated, the error chained as its cause.
        def work():
            deliver_sigterm()
            raise OSError("disk full")
        with term.sigterm_raises():
            with self.assertRaises(term.Terminated) as cm:
                term.cleanup(work, propagating=False)
        self.assertIsInstance(cm.exception.__cause__, OSError)

    def test_an_error_in_the_cleanup_without_a_sigterm_is_raised(self):
        def work():
            raise OSError("disk full")
        with term.sigterm_raises():
            with self.assertRaises(OSError):
                term.cleanup(work, propagating=False)

    def test_the_previous_handler_is_back_afterwards(self):
        with term.sigterm_raises():
            term.cleanup(lambda: None, propagating=False)
            self.assertIs(signal.getsignal(signal.SIGTERM), term._raise_terminated)


if __name__ == "__main__":
    unittest.main()
