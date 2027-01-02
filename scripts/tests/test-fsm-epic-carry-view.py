#!/usr/bin/env python3
"""
Tests: a submit that stands on a carried slice, or is a new round of one, is
measured against the version of the parent that the owner's workspace holds,
and then put on the version the supervisor holds (fsm/epic.py `owner_view`,
`look_before_round`, `submit_one`; design section 4, "Carry").

The fake owner keeps SEPARATE branches in its workspace (git tags A1, B1, A2,
B2: the workspace of slice 1 round 1, of slice 2 on it, and so on), as an
owner with one worktree for each slice does. After the carry of slice 2 onto
round 2 of slice 1, the owner submits from a branch that does not hold round 2
(`stale`), or from one that does (`merged`):

  - slice 3 on the carried slice 2, and slice 2 again, are measured against
    what the workspace holds: what round 2 of slice 1 changed is not undone and
    is not taken as the change of slice 3 or of slice 2;
  - a file that round 2 deleted stays deleted, a hunk that it took back
    stays taken back; the same through SYNC after the squash merge of round 2;
  - a workspace that does not merge with round 2 is refused, with the files
    named, and uses no round.

The test sets a flag where the plan has to go on; nothing waits for a clock.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-carry-view.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fsm_testlib import git  # noqa: E402  (also puts scripts/fsm on sys.path)
from fsm_epiclib import DONE, EpicRunCase, submit, write  # noqa: E402


def lines(**changed):
    rows = [f"line {i}" for i in range(1, 21)]
    for k, v in changed.items():
        rows[int(k[1:]) - 1] = v
    return "package src\n" + "\n".join(rows) + "\n"


A1 = lines(l3="one", l15="fifteen")          # round 1 of slice 1: two hunks
A2 = lines(l3="one2")                         # round 2: takes the second back, changes the first
X = "package src\n// x: added by round 1, deleted by round 2\n"
B1 = "package src\n// b\n"
B1B = "package src\n// b, changed again\n"
C = "package src\n// c\n"


def commit(tag):
    return [EpicRunCase.g("add", "-A"),
            EpicRunCase.g("-c", "user.name=a", "-c", "user.email=a@a", "commit", "-qm", tag),
            EpicRunCase.g("tag", "-f", tag)]


def checkout(tag):
    return EpicRunCase.g("checkout", "-q", "-f", tag)


#: slice 1 round 1, slice 2 on it, then (after flag r2) round 2 of slice 1 from
#: its own branch, and (after flag carried) the owner has what it needs.
PREFIX = ([write("src/a.go", A1), write("src/x.go", X)] + commit("A1") + [submit(1)]
          + [write("src/b.go", B1)] + commit("B1") + [submit(2, builds_on=1)]
          + [{"op": "wait_flag", "name": "r2"}]
          + [checkout("A1"), write("src/a.go", A2), {"op": "delete", "path": "src/x.go"}]
          + commit("A2") + [submit(1)]
          + [{"op": "wait_flag", "name": "carried"}])


class TestCarryView(EpicRunCase):
    def wait_owner_caught_up(self, merged=None):
        def caught_up():
            if merged is not None and not any(
                    r["text"].startswith(f"slice {merged}: MERGED")
                    for r in self.recs("owner_event")):
                return False
            ends, starts = self.recs("owner_turn_end"), self.recs("owner_turn_start")
            if not ends or len(starts) != len(ends):
                return False
            # every event that wakes the owner was read; a silent note may wait
            evs = self.recs("owner_event")
            last = max([i + 1 for i, r in enumerate(evs) if r.get("wake", True)] or [0])
            return max(r["upto"] for r in ends) >= last
        return self.wait_for("the owner has had every event", caught_up)

    def run_to_carry(self, after, turns=None):
        """Slice 2 is carried onto round 2 of slice 1, then `after` is what the
        owner does in the same turn."""
        self.f.plan({"owner": [PREFIX + after] + (turns if turns is not None else [[], [], [DONE]])})
        self.launch()
        self.wait_state(2, "WAIT_PARENT")
        self.flag("r2")
        self.wait_for("the carry of slice 2", lambda: self.status(2).get("carries") == 1
                      and self.status(2).get("state") == "WAIT_PARENT")
        self.flag("carried")

    def cands(self, n):
        return [r for r in self.recs("slice_candidate") if r["slice"] == n]

    def owner_tree(self, cand):
        """The tree of the workspace as the owner had it: `own_tree`."""
        return cand["own_tree"]

    def repo(self, *args):
        return git(self.run_dir / "R", *args, check=False)

    def assert_only(self, cand, path, seen=1, a_go=A2):
        """The candidate changes `path` only, holds round 2 of slice 1
        as it is (a.go), and has no x.go. The snapshot, the scans and the
        checks saw `seen` changed files: 1, the owner's own change, when the
        workspace does not hold round 2; 3 when it does (the files of round 2
        are different from the version measured against, and merge clean)."""
        snap = [r for r in self.recs("snapshot") if r["tree"] == self.owner_tree(cand)]
        self.assertEqual([r["changed"] for r in snap], [seen])
        self.assertEqual(self.repo("diff", "--name-only", cand["parent"], cand["commit"]), path)
        self.assertEqual(self.repo("show", f"{cand['commit']}:src/a.go"), a_go.strip())
        self.assertEqual(self.repo("ls-tree", "--name-only", cand["commit"], "src/x.go"), "")

    # --- slice 3 on the carried slice 2 -------------------------------------------------
    def test_c_on_a_carried_b_from_a_workspace_without_round_2_through_sync(self):
        self.run_to_carry([checkout("B1"), write("src/c.go", C), submit(3, builds_on=2)])
        self.wait_state(3, "WAIT_PARENT")
        b, c = self.cands(2)[-1], self.cands(3)[-1]
        self.assertEqual(b.get("carry"), 1)
        self.assertEqual(c["parent"], b["snap_commit"])                  # on the carried slice 2
        self.assert_only(c, "src/c.go")
        self.assertEqual(self.repo("show", f"{c['commit']}:src/b.go"), B1.strip())
        # round 2 merges by squash: slices 2 and 3 go through SYNC
        self.wait_owner_caught_up()
        self.merge(self.wait_pr(1))
        self.wait_owner_caught_up(merged=1)
        pr2 = self.wait_pr(2)
        self.assertEqual(self.changed(self.f.remote_head("feature/epic-900-slice-2")), ["src/b.go"])
        self.merge(pr2)
        self.wait_owner_caught_up(merged=2)
        pr3 = self.wait_pr(3)
        head3 = self.f.remote_head("feature/epic-900-slice-3")
        self.assertEqual(self.changed(head3), ["src/c.go"])
        self.assertEqual(self.f.remote_show(head3, "src/a.go"), A2.strip())
        self.assertEqual(self.f.remote_show(head3, "src/x.go"), "")
        self.merge(pr3)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_c_on_a_carried_b_from_a_workspace_with_round_2(self):
        self.run_to_carry([checkout("A2"), write("src/b.go", B1)] + commit("B2")
                          + [write("src/c.go", C), submit(3, builds_on=2)])
        self.wait_state(3, "WAIT_PARENT")
        b, c = self.cands(2)[-1], self.cands(3)[-1]
        self.assertEqual(c["parent"], b["snap_commit"])
        self.assert_only(c, "src/c.go", seen=3)

    def test_a_workspace_that_does_not_merge_with_round_2_is_refused_and_uses_no_round(self):
        mine = lines(l3="mine", l15="fifteen")                          # line 3 again, in its own way
        self.run_to_carry([checkout("B1"), write("src/a.go", mine), write("src/c.go", C),
                           submit(3, builds_on=2, expect=1)],
                          turns=[[{"op": "out", "name": "blocked.md", "content": "stop\n"}]])
        self.wait_for("the refused submit", lambda: len(self.submits()) >= 4)
        out = self.submits()[3]["output"]
        self.assertIn("does not merge with slice 2 as the supervisor holds it now", out)
        self.assertIn("src/a.go", out)
        self.assertIn("This request used no round", out)
        self.assertEqual([r for r in self.recs("slice_transition") if r["slice"] == 3], [])
        self.assertEqual(self.status(2)["rounds_left"], 2)

    # --- slice 2 again ------------------------------------------------------------------
    def test_b_again_after_a_carry_from_a_workspace_without_round_2_through_sync(self):
        self.run_to_carry([checkout("B1"), write("src/b.go", B1B), submit(2, builds_on=1)])
        self.wait_for("round 2 of slice 2", lambda: self.status(2).get("round") == 2
                      and self.status(2).get("state") == "WAIT_PARENT")
        b = self.cands(2)[-1]
        a = self.cands(1)[-1]
        self.assertEqual((b["parent"], b.get("carry", 0)), (a["snap_commit"], 0))
        self.assert_only(b, "src/b.go")
        self.assertEqual(self.repo("show", f"{b['commit']}:src/b.go"), B1B.strip())
        self.assertEqual(self.status(2)["rounds_left"], 1)               # the owner's own round
        self.wait_owner_caught_up()
        self.merge(self.wait_pr(1))
        self.wait_owner_caught_up(merged=1)
        pr2 = self.wait_pr(2)
        head2 = self.f.remote_head("feature/epic-900-slice-2")
        self.assertEqual(self.changed(head2), ["src/b.go"])
        self.assertEqual(self.f.remote_show(head2, "src/a.go"), A2.strip())
        self.assertEqual(self.f.remote_show(head2, "src/x.go"), "")
        self.merge(pr2)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_b_again_after_a_carry_from_a_workspace_with_round_2(self):
        self.run_to_carry([checkout("A2"), write("src/b.go", B1B), submit(2, builds_on=1)])
        self.wait_for("round 2 of slice 2", lambda: self.status(2).get("round") == 2
                      and self.status(2).get("state") == "WAIT_PARENT")
        b = self.cands(2)[-1]
        self.assertEqual(b["parent"], self.cands(1)[-1]["snap_commit"])
        self.assert_only(b, "src/b.go", seen=3)

    # --- a second new version of slice 1: not carried ------------------------------------
    A3 = lines(l3="one")                      # round 3 takes back round 2's change of line 3

    def to_stale(self, after_stale, turns):
        """The owner merges round 2 into the branch of slice 2 (B2), then slice 1
        takes back a change of round 2 (round 3). Slice 2 stands on round 1 and
        has two newer versions: it is not carried, it is STALE."""
        step = ([checkout("A2"), write("src/b.go", B1)] + commit("B2")
                + [checkout("A2"), write("src/a.go", self.A3)] + commit("A3") + [submit(1)]
                + [{"op": "wait_flag", "name": "stale"}] + after_stale)
        self.run_to_carry(step, turns=turns)
        self.wait_state(2, "STALE")
        self.assertEqual(self.status(2)["reason"], "parent_versions")
        self.assertEqual(self.status(2)["carries"], 1)               # not carried a second time
        self.flag("stale")

    def test_the_taken_back_change_does_not_come_back_through_a_second_carry(self):
        self.to_stale([checkout("B2"), submit(3, builds_on=2, expect=1)],
                      [[checkout("A3"), write("src/b.go", B1)] + commit("B3") + [submit(2, builds_on=1)],
                       [DONE]])
        self.wait_for("the refused submit of slice 3", lambda: len(self.submits()) >= 5)
        out = self.submits()[4]["output"]
        self.assertIn("STALE", out)                                    # slice 2 is no parent
        self.assertIn("This request used no round", out)
        self.assertEqual([r for r in self.recs("slice_transition") if r["slice"] == 3], [])
        self.wait_for("round 2 of slice 2", lambda: self.status(2).get("round") == 2
                      and self.status(2).get("state") == "WAIT_PARENT")
        b, a = self.cands(2)[-1], self.cands(1)[-1]
        self.assertEqual((b["parent"], b.get("carry", 0)), (a["snap_commit"], 0))
        self.assertEqual(self.repo("diff", "--name-only", b["parent"], b["commit"]), "src/b.go")
        self.assertEqual(self.repo("show", f"{b['commit']}:src/a.go"), self.A3.strip())
        self.assertEqual(self.status(2)["rounds_left"], 1)             # one round of the owner's own

    def test_a_submit_of_a_stale_slice_is_refused_until_the_owner_has_read_the_event(self):
        self.to_stale([checkout("B2"), submit(2, builds_on=1, expect=1)],
                      [[checkout("A3"), write("src/b.go", B1)] + commit("B3") + [submit(2, builds_on=1)],
                       [DONE]])
        self.wait_for("the refused submit", lambda: len(self.submits()) >= 5)
        out = self.submits()[4]["output"]
        self.assertIn("has not reached you yet", out)
        self.assertIn("This request used no round", out)
        self.assertEqual(self.status(2).get("round"), 1)               # no round used
        self.wait_for("round 2 of slice 2", lambda: self.status(2).get("round") == 2
                      and self.status(2).get("state") == "WAIT_PARENT")
        self.assertEqual(self.status(2)["rounds_left"], 1)

    # --- a round that the snapshot refused has no candidate -----------------------------
    MARK = "package src\n<<<<<<< HEAD\n// b\n=======\n// bb\n>>>>>>> other\n"

    def refused_round_then_again(self, bad_file, bad_content):
        """After the carry the owner submits slice 2 from its old workspace; that
        round is refused at the snapshot, takes a round and has no candidate. The
        next submit must still be measured against the version the workspace
        stands on: round 2 of slice 1 is not undone."""
        fix = [] if bad_file == "src/b.go" else [{"op": "delete", "path": bad_file}]
        after = ([checkout("B1"), write(bad_file, bad_content), submit(2, builds_on=1, expect=1)]
                 + fix + [write("src/b.go", B1B), submit(2, builds_on=1)])
        self.run_to_carry(after, turns=[[{"op": "out", "name": "blocked.md", "content": "stop\n"}]])
        self.wait_for("round 3 of slice 2", lambda: self.status(2).get("round") == 3
                      and self.status(2).get("state") == "WAIT_PARENT")
        self.assertEqual(self.submits()[3]["exit"], 1)
        b = self.cands(2)[-1]
        self.assertEqual([r["round"] for r in self.cands(2) if not r.get("carry")], [1, 3])
        self.assertEqual(self.repo("diff", "--name-only", b["parent"], b["commit"]), "src/b.go")
        self.assertEqual(self.repo("show", f"{b['commit']}:src/a.go"), A2.strip())      # round 2 of slice 1 stays

    def test_a_round_refused_for_a_conflict_marker_does_not_undo_the_parents_new_round(self):
        self.refused_round_then_again("src/b.go", self.MARK)

    def test_a_round_refused_by_the_export_filter_does_not_undo_the_parents_new_round(self):
        self.refused_round_then_again("src/id_rsa", "x=1\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
