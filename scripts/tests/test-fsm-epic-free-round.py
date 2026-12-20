#!/usr/bin/env python3
"""
Tests: a resubmit whose slice diff is unchanged on a moved base uses no round
(scripts/fsm/epic.py free_resubmit, scripts/fsm/slices.py free_round).

Canon decision 2026-12-09 ("develop-merge-with-unchanged-slice-diff-costs-
no-round", choice A): a resubmit that only merges the base branch (or
resolves a conflict) and leaves the slice's own diff unchanged uses no round.
"The same diff" is `git patch-id --stable` of the snapshot's diff, each on its
own base, computed by the supervisor. Free only when the base moved forward,
once per base; anything missing or different takes a round. The validator
still runs on the new tree.

The supervisor runs as its real program against the fixture of fsm_testlib
(a real git repository and bare remote; fake container runtime and GitHub).

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-free-round.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_epiclib import DONE, EpicRunCase, submit, write  # noqa: E402

A = "package src\n// a\n"
BLOCKED = {"op": "out", "name": "blocked.md", "content": "stop\n"}


class TestFreeRound(EpicRunCase):
    def submitted(self, n):
        """(round, guard) of every `submitted` transition of slice n."""
        return [(r["round"], r["guard"]) for r in self.recs("slice_transition")
                if r["slice"] == n and r["event"] == "submitted"]

    def snap_patch_ids(self, n):
        """round -> snap_patch_id of the snapshot record of each round."""
        out = {}
        for r in self.recs("slice_candidate"):
            if r["slice"] == n and r["round"] not in out:
                out[r["round"]] = r.get("snap_patch_id", "")
        return out

    def test_an_unchanged_diff_on_a_moved_base_uses_no_round_even_at_zero_rounds(self):
        self.f.plan({"owner": [
            [write("src/a.go", A), submit(1), {"op": "wait_pr", "slice": 1},
             {"op": "wait_flag", "name": "moved"},
             write("src/new_on_develop.go", self.NEW), submit(1)],    # merged develop
            [DONE],
        ]})
        self.launch(env={"CFGMS_FSM_SLICE_ROUND_BUDGET": "1"})
        self.wait_pr(1)
        self.assertEqual(self.status(1)["rounds_left"], 0)
        dev = self.f.commit_on("develop", {"src/new_on_develop.go": self.NEW})
        self.flag("moved")
        self.wait_for("round 2 published", lambda: len(self.recs("slice_published")) == 2)
        self.wait_state(1, "LANDING")
        self.assertEqual([s["exit"] for s in self.submits()], [0, 0])
        self.assertEqual((self.status(1)["round"], self.status(1)["rounds_left"]), (2, 0))
        self.assertEqual(self.submitted(1), [(1, "round_left"), (2, "free_resubmit")])
        # the full validation ran again, on the new tree
        self.assertEqual(len(self.recs("validate_start")), 2)
        pids = self.snap_patch_ids(1)
        self.assertRegex(pids[1], r"^[0-9a-f]{40}$")
        self.assertEqual(pids[2], pids[1])
        free = [r for r in self.recs("slice_transition")
                if r["slice"] == 1 and r["round"] == 2 and r["event"] == "submitted"][0]
        self.assertEqual(free["ctx"]["free_bases"], [dev])
        self.assertEqual(free["info"]["free_request"]["base"], dev)
        self.merge(self.open_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_a_changed_diff_on_a_moved_base_uses_a_round(self):
        self.f.plan({"owner": [
            [write("src/a.go", A), submit(1), {"op": "wait_pr", "slice": 1},
             {"op": "wait_flag", "name": "moved"},
             write("src/new_on_develop.go", self.NEW),
             write("src/a.go", "package src\n// a, second version\n"), submit(1)],
            [DONE],
        ]})
        self.launch()
        self.wait_pr(1)
        self.f.commit_on("develop", {"src/new_on_develop.go": self.NEW})
        self.flag("moved")
        self.wait_for("round 2 published", lambda: len(self.recs("slice_published")) == 2)
        self.wait_state(1, "LANDING")
        self.assertEqual((self.status(1)["round"], self.status(1)["rounds_left"]), (2, 1))
        self.assertEqual(self.submitted(1), [(1, "round_left"), (2, "round_left")])
        pids = self.snap_patch_ids(1)
        self.assertNotEqual(pids[2], pids[1])
        self.merge(self.open_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_the_same_patch_on_the_same_base_uses_a_round(self):
        # Only white space differs: the same patch-id. The base did not move,
        # so the resubmit is a fix attempt and takes a round.
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n// FAIL_VALIDATION\n"), submit(1)],
            [write("src/a.go", "package src\n//   FAIL_VALIDATION\n"), submit(1)],
            [BLOCKED],
        ]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual([s["exit"] for s in self.submits()], [0, 0])
        self.assertEqual(self.submitted(1), [(1, "round_left"), (2, "round_left")])
        pids = self.snap_patch_ids(1)
        self.assertRegex(pids[1], r"^[0-9a-f]{40}$")
        self.assertEqual(pids[2], pids[1])
        self.assertEqual(self.status(1)["rounds_left"], 1)

    def test_no_earlier_snapshot_uses_a_round(self):
        # Round 1 is refused at the snapshot (a protected path): no snapshot
        # record. The owner takes the file out and merges develop: nothing to
        # compare with, so a round.
        self.f.plan({"owner": [
            [write("src/a.go", A), write(".github/workflows/x.yml", "on: push\n"),
             submit(1, expect=1)],
            [{"op": "wait_flag", "name": "moved"},
             {"op": "delete", "path": ".github/workflows/x.yml"},
             write("src/new_on_develop.go", self.NEW), submit(1)],
            [BLOCKED],
        ]})
        self.launch()
        self.wait_state(1, "REJECTED")
        self.f.commit_on("develop", {"src/new_on_develop.go": self.NEW})
        self.flag("moved")
        self.wait_for("round 2 published", lambda: self.recs("slice_published"))
        self.assertEqual(self.submitted(1), [(1, "round_left"), (2, "round_left")])
        self.assertEqual(self.status(1)["rounds_left"], 1)
        self.merge(self.open_pr(1))
        self.finish()

    def test_a_conflict_resolution_that_changes_the_slices_own_lines_uses_a_round(self):
        base0 = self.f.remote_head("develop")
        self.f.plan({"owner": [
            [{"op": "wait_flag", "name": "go"}, write("src/util.go", self.U_MINE),
             submit(1, base=base0)],
            # the conflict resolved: develop's comment and the slice's value
            [write("src/util.go", self.U_BOTH), write("src/new_on_develop.go", self.NEW),
             submit(1)],
            [BLOCKED],
        ]})
        self.develop_moves_before_turn_1()
        self.wait_for("round 2", lambda: len(self.submitted(1)) == 2)
        self.assertEqual(self.path_of(1)[:3], [(1, "submitted", "SNAPSHOT"), (1, "ok", "SYNC"),
                                               (1, "conflict", "REJECTED")])
        self.assertEqual(self.submitted(1), [(1, "round_left"), (2, "round_left")])
        self.wait_for("round 2 published", lambda: self.recs("slice_published"))
        self.assertEqual(self.status(1)["rounds_left"], 1)
        pids = self.snap_patch_ids(1)
        self.assertNotEqual(pids[2], pids[1])
        self.merge(self.open_pr(1))
        self.finish()


if __name__ == "__main__":
    unittest.main()
