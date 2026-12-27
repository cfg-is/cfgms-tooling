#!/usr/bin/env python3
"""
Tests: the lines that count for the brought-back rule: lines the base has, and common lines
(fsm/epic.py `reintroduced`, `real_line`). A first submit that brings back
content that a merged slice took out is refused with no round, unless the owner
gives a reason; only lines with real content count.

The cases and the helpers are those of test-fsm-epic-carry-merged.py.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-brings-back-lines.py
"""
import importlib.util
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
_spec = importlib.util.spec_from_file_location("carry_merged", HERE / "test-fsm-epic-carry-merged.py")
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)
from fsm_epiclib import DONE, submit, write  # noqa: E402
import epic  # noqa: E402

checkout, prefix, PREFIX, C, A2, X, B1B = M.checkout, M.prefix, M.PREFIX, M.C, M.A2, M.X, M.B1B


class TestLinesTheBaseHas(M.Helpers):
    # --- lines that the base has ---------------------------------------------------------
    REPEATED = "// a repeated line of real content"

    def repeated(self, **at):
        """a.go with the same real line in 3 places: the base has it often."""
        return M.lines(l3="one", l5=self.REPEATED, l9=self.REPEATED, l12=self.REPEATED, **at)

    def test_one_line_that_the_base_has_often_is_not_brought_back(self):
        a = self.repeated()
        self.run_to_the_first_submit_of_slice_3(
            prefix("package src\n" + self.REPEATED + "\n", a1=a, a2=a), [
                checkout("A1"), write("src/c.go", C), submit(3)])
        self.pr_or_say(3)
        self.assertEqual(self.status(3)["round"], 1)

    def test_two_lines_that_the_base_has_often_are_brought_back_only_with_the_flag(self):
        a = self.repeated()
        two = "package src\n" + self.REPEATED + "\n// a second repeated line of real content\n"
        self.run_to_the_first_submit_of_slice_3(prefix(two, a1=a, a2=a), [
            checkout("A1"), write("src/c.go", C), submit(3, expect=1)])
        out = self.submit_said(3)["output"]
        self.assertIn("`src/x.go`", out)
        self.assertIn("This request used no round", out)

    def repeated_n(self, n):
        """a.go with the same real line in `n` places."""
        spots = ("l5", "l9", "l12")[:n]
        return M.lines(l3="one", **{k: self.REPEATED for k in spots})

    def test_a_line_that_the_base_has_twice_is_still_rare_and_is_brought_back_only_with_the_flag(self):
        a = self.repeated_n(2)
        self.run_to_the_first_submit_of_slice_3(
            prefix("package src\n" + self.REPEATED + "\n", a1=a, a2=a), [
                checkout("A1"), write("src/c.go", C), submit(3, expect=1)])
        out = self.submit_said(3)["output"]
        self.assertIn("`src/x.go`", out)
        self.assertIn("This request used no round", out)

    def test_a_line_that_the_base_has_three_times_is_not_rare(self):
        a = self.repeated_n(3)
        self.run_to_the_first_submit_of_slice_3(
            prefix("package src\n" + self.REPEATED + "\n", a1=a, a2=a), [
                checkout("A1"), write("src/c.go", C), submit(3)])
        self.pr_or_say(3)
        self.assertEqual(self.status(3)["round"], 1)

    def test_a_line_that_the_same_base_file_has_elsewhere_is_not_brought_back(self):
        # the old line 15 of a.go is the line 5 of the base file
        keep = "fifteen is a line of real content"
        a2 = M.lines(l3="one", l5=keep)
        a1 = M.lines(l3="one", l5=keep, l15=keep)
        noise = "package src\n\nfunc y() {\n}\n"
        self.run_to_the_first_submit_of_slice_3(prefix(noise, a1=a1, a2=a2), [
            checkout("A1"), write("src/c.go", C), submit(3)])
        self.pr_or_say(3)
        self.assertEqual(self.status(3)["round"], 1)


if __name__ == "__main__":
    unittest.main()
