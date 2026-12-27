#!/usr/bin/env python3
"""
Tests: the carry of a slice and the early look, as the real supervisor program
with the fake owner (fsm/epic.py; design section 4). The unit-style tests of the
same rules are in test-fsm-epic-carry.py. The test waits only for states and
flags set by the test itself; no step waits for a clock.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-carry-run.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fsm_testlib import git  # noqa: E402,F401  (also puts scripts/fsm on sys.path)
from fsm_epiclib import DONE, EpicRunCase, submit, write  # noqa: E402


class TestCarryRun(EpicRunCase):
    """The supervisor as its real program, with the fake owner and the real
    slice-submit. The test sets a flag when the run is where the plan has to go
    on; no step waits for a clock."""

    A1 = "package src\n// a one\n"
    A2 = "package src\n// a two\n"
    B1 = "package src\n// b\n"

    def stacked(self, after_carry):
        """Turn 1: slice 1, slice 2 on it, then (after flag r2) a new round of
        slice 1 with the file of slice 2 put away, then `after_carry`."""
        self.f.plan({"owner": [
            [write("src/a.go", self.A1), submit(1), write("src/b.go", self.B1),
             submit(2, builds_on=1), {"op": "wait_flag", "name": "r2"},
             {"op": "delete", "path": "src/b.go"}, write("src/a.go", self.A2), submit(1),
             write("src/b.go", self.B1), {"op": "wait_flag", "name": "carried"}] + after_carry,
            [],
            [DONE],
        ]})
        self.launch()
        self.wait_state(2, "WAIT_PARENT")
        self.flag("r2")
        self.wait_for("the carry of slice 2", lambda: self.status(2).get("carries") == 1
                      and self.status(2).get("state") == "WAIT_PARENT")

    def test_a_carried_slice_lands_with_its_own_change_only_and_the_owner_was_not_woken(self):
        self.stacked([])
        self.assertEqual(len(self.recs("owner_turn_start")), 1)             # no wake for the carry
        self.assertEqual((self.status(2)["round"], self.status(2)["rounds_left"]), (1, 2))
        starts = [r for r in self.recs("validate_start") if r["slice"] == 2]
        self.assertEqual(len(starts), 2)                                   # validated in full again
        self.assertNotEqual(starts[0]["tree"], starts[1]["tree"])
        c2 = [r for r in self.recs("slice_candidate") if r["slice"] == 2]
        self.assertEqual([r.get("carry", 0) for r in c2], [0, 1])
        c1 = [r for r in self.recs("slice_candidate") if r["slice"] == 1]
        self.assertEqual(c2[1]["parent"], c1[-1]["snap_commit"])           # on round 2 of slice 1
        self.flag("carried")
        self.merge(self.wait_pr(1))
        pr2 = self.wait_pr(2)
        head2 = self.f.remote_head("feature/epic-900-slice-2")
        self.assertEqual(self.changed(head2), ["src/b.go"])                # the parent's change is not
        self.assertEqual(self.f.remote_show(head2, "src/a.go"), self.A2.strip())   # undone, not ours
        # the owner reads the note in the turn that the merge started
        text = self.turns()[1]["text"]
        self.assertIn("slice 2 round 1: carried onto round 2 of slice 1 (carry 1)", text)
        self.assertIn("Your workspace does not hold this merge", text)
        self.assertNotIn("carried", self.turns()[0]["text"])
        self.merge(pr2)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_the_owners_new_round_of_a_carried_slice_wins_and_undoes_nothing(self):
        b2 = "package src\n// b by the owner\n"
        self.stacked([write("src/b.go", b2), submit(2, builds_on=1)])
        self.flag("carried")                                       # the owner goes on: round 2 of slice 2
        self.wait_for("round 2 of slice 2", lambda: self.status(2).get("round") == 2
                      and self.status(2).get("state") == "WAIT_PARENT")
        self.assertEqual((self.status(2)["carries"], self.status(2)["rounds_left"]), (0, 1))
        self.merge(self.wait_pr(1))
        pr2 = self.wait_pr(2)
        head2 = self.f.remote_head("feature/epic-900-slice-2")
        self.assertEqual(self.changed(head2), ["src/b.go"])
        self.assertEqual(self.f.remote_show(head2, "src/b.go"), b2.strip())
        self.assertEqual(self.f.remote_show(head2, "src/a.go"), self.A2.strip())
        self.merge(pr2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
