#!/usr/bin/env python3
"""
Tests: a carry that does not fit, a submit on a slice that waits to be carried, and the early
look at the base branch, as the real supervisor program
with the fake owner (fsm/epic.py; design section 4). The unit-style tests of the
same rules are in test-fsm-epic-carry.py. The test waits only for states and
flags set by the test itself; no step waits for a clock.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-carry-conflict.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fsm_testlib import git  # noqa: E402,F401  (also puts scripts/fsm on sys.path)
from fsm_epiclib import DONE, EpicRunCase, submit, write  # noqa: E402


class TestCarryConflict(EpicRunCase):
    """The supervisor as its real program, with the fake owner and the real
    slice-submit. The test sets a flag when the run is where the plan has to go
    on; no step waits for a clock."""

    A1 = "package src\n// a one\n"
    A2 = "package src\n// a two\n"
    B1 = "package src\n// b\n"

    def test_a_change_that_does_not_fit_gives_stale_with_the_files_named(self):
        def u(n):
            return f"package src\n\nfunc U() int {{\n\treturn {n}\n}}\n"
        self.f.plan({"owner": [
            [write("src/util.go", u(5)), submit(1), write("src/util.go", u(6)),
             submit(2, builds_on=1), {"op": "wait_flag", "name": "r2"},
             write("src/util.go", u(7)), submit(1)],
            [write("src/util.go", u(7)), write("src/b.go", self.B1), submit(2, builds_on=1)],
            [],
            [DONE],
        ]})
        self.launch()
        self.wait_state(2, "WAIT_PARENT")
        self.flag("r2")
        self.wait_for("the owner's second turn", lambda: len(self.turns()) >= 2)
        text = self.turns()[1]["text"]
        self.assertIn("slice 2 round 1: STALE: it does not apply on the new round of slice 1 "
                      "(src/util.go)", text)
        self.assertIn("/fsm/context/slices/2/rejected.md", text)
        self.assertEqual(self.status(1)["round"], 2)
        self.wait_for("round 2 of slice 2", lambda: self.status(2).get("round") == 2)
        self.assertEqual(self.status(2)["rounds_left"], 1)                   # the owner's own round
        self.assertIn((1, "parent_new_round", "CARRY"),
                      [(r["round"], r["event"], r["to"]) for r in self.recs("slice_transition")
                       if r["slice"] == 2])
        self.merge(self.wait_pr(1))
        self.merge(self.wait_pr(2))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_an_early_conflict_in_a_file_of_the_slice_is_refused_and_uses_no_round(self):
        base0 = self.f.remote_head("develop")
        self.f.plan({"owner": [
            [{"op": "wait_flag", "name": "go"}, write("src/a.go", self.A1), submit(1, base=base0),
             write("src/util.go", self.U_MINE), submit(2, base=base0, builds_on=1, expect=1)],
            [{"op": "out", "name": "blocked.md", "content": "stop\n"}],
        ]})
        self.develop_moves_before_turn_1()
        self.wait_for("two submits", lambda: len(self.submits()) == 2)
        out = self.submits()[1]["output"]
        self.assertIn("does not apply on the develop commit", out)
        self.assertIn("src/util.go", out)
        self.assertIn("This request used no round", out)
        # nothing of slice 2 was recorded: no round, no state, no validator
        self.assertEqual([r for r in self.recs("slice_transition") if r["slice"] == 2], [])
        self.assertEqual([r for r in self.recs("validate_start") if r["slice"] == 2], [])
        self.assertFalse((self.run_dir / "context" / "slices" / "2" / "rejected.md").exists())

    def test_a_submit_on_a_slice_that_waits_to_be_carried_uses_no_round(self):
        self.f.plan({"owner": [
            [write("src/a.go", self.A1), submit(1), write("src/b.go", self.B1),
             submit(2, builds_on=1), {"op": "wait_flag", "name": "r2"},
             write("src/m.go", "<<<<<<< a\n=======\n>>>>>>> b\n"), submit(1, expect=1),
             write("src/c.go", "package src\n// c\n"), submit(3, builds_on=2, expect=1)],
            [{"op": "out", "name": "blocked.md", "content": "stop\n"}],
        ]})
        self.launch()
        self.wait_state(2, "WAIT_PARENT")
        self.flag("r2")
        self.wait_for("three answered submits after the first two", lambda: len(self.submits()) >= 4)
        self.assertEqual(self.status(1)["state"], "REJECTED")      # the refused round
        self.assertEqual(self.status(2)["state"], "CARRY")         # it waits, with no wake
        out = self.submits()[3]["output"]
        self.assertIn("waits to be carried", out)
        self.assertIn("This request used no round", out)
        self.assertEqual([r for r in self.recs("slice_transition") if r["slice"] == 3], [])
        # the owner is told that slice 2 waits, though slice 2 went to CARRY
        # before the round of slice 1 was refused
        self.wait_for("the second turn", lambda: len(self.turns()) >= 2)
        self.assertIn("slice 2 round 1: waits for slice 1", self.turns()[1]["text"])

    def test_an_early_conflict_in_a_file_of_the_parent_alone_is_left_to_the_parent(self):
        base0 = self.f.remote_head("develop")
        self.f.plan({"owner": [
            [{"op": "wait_flag", "name": "go"}, write("src/util.go", self.U_MINE),
             submit(1, base=base0), write("src/b.go", self.B1), submit(2, base=base0, builds_on=1)],
            [{"op": "wait_flag", "name": "seen"},
             {"op": "out", "name": "blocked.md", "content": "stop\n"}],
        ]})
        self.develop_moves_before_turn_1()
        self.wait_state(2, "WAIT_PARENT")                                    # accepted and validated
        self.assertEqual(self.status(1)["state"], "REJECTED")                # the parent's own conflict
        self.assertEqual([s["exit"] for s in self.submits()], [0, 0])
        self.assertEqual(len([r for r in self.recs("validate_start") if r["slice"] == 2]), 1)
        self.flag("seen")


if __name__ == "__main__":
    unittest.main(verbosity=2)
