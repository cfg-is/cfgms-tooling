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
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_testlib import FSM, ITEM, git  # noqa: E402  (also puts scripts/fsm on sys.path)
from fsm_epiclib import DONE, EpicRunCase, submit, write  # noqa: E402
import fsm_epiclib  # noqa: E402

import epic  # noqa: E402
import gitops  # noqa: E402
import slices as S  # noqa: E402
import state  # noqa: E402

A = "package src\n// a\n"
BLOCKED = {"op": "out", "name": "blocked.md", "content": "stop\n"}

#: The real supervisor program, with EpicSupervisor.stake wrapped: right
#: after a free `submitted` transition (free_resubmit has read the workspace)
#: it writes one more file into the workspace, before the real snapshot.
LATE_WRITE_SUPERVISOR = '''\
import os, runpy, sys
fsm = os.environ["FSM_TEST_FSM_DIR"]
sys.path.insert(0, fsm)
import epic
_stake = epic.EpicSupervisor.stake
def stake(self, n, event, info=None, quiet=False, **kw):
    res = _stake(self, n, event, info, quiet, **kw)
    if event == "submitted" and kw.get("free_base"):
        with open(os.path.join(str(self.run.workspace), "src", "late.go"), "w") as fh:
            fh.write("package src\\n// written after the free-round check\\n")
    return res
epic.EpicSupervisor.stake = stake
sys.argv = [os.path.join(fsm, "supervisor.py")] + sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
'''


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
        self.assertRegex(pids[1], r"^verbatim:[0-9a-f]{40}$")
        self.assertEqual(pids[2], pids[1])
        free = [r for r in self.recs("slice_transition")
                if r["slice"] == 1 and r["round"] == 2 and r["event"] == "submitted"][0]
        self.assertEqual(free["ctx"]["free_bases"], [dev])
        self.assertEqual(free["info"]["free_request"]["base"], dev)
        self.merge(self.open_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_a_workspace_that_changes_after_the_free_round_check_is_rejected(self):
        # The free round was granted for the tree free_resubmit read. The
        # workspace changes before the real snapshot: REJECTED
        # (changed_during_submit). The round used was the free one: the
        # budget is as before, and this base has had its free round.
        wrapper = self.f.root / "late-write-supervisor.py"
        wrapper.write_text(LATE_WRITE_SUPERVISOR)
        self.addCleanup(setattr, fsm_epiclib, "SUPERVISOR", fsm_epiclib.SUPERVISOR)
        fsm_epiclib.SUPERVISOR = wrapper
        self.f.plan({"owner": [
            [write("src/a.go", A), submit(1), {"op": "wait_pr", "slice": 1},
             {"op": "wait_flag", "name": "moved"},
             write("src/new_on_develop.go", self.NEW), submit(1, expect=1)],
            [BLOCKED],
        ]})
        # run from this checkout: a run-dir copy of the tooling would be
        # started with execv and would not have the wrapped stake
        self.launch("run", "epic", "900", "--item-id", ITEM, "--canon-dir", str(self.canon),
                    "--memory-dir", str(self.memory), "--no-snapshot-tooling",
                    env={"FSM_TEST_FSM_DIR": str(FSM)})
        self.wait_pr(1)
        dev = self.f.commit_on("develop", {"src/new_on_develop.go": self.NEW})
        self.flag("moved")
        self.finish()
        self.assertEqual([s["exit"] for s in self.submits()], [0, 1])
        self.assertIn("the workspace changed during the submit", self.submits()[1]["output"])
        self.assertEqual(self.path_of(1)[-2:], [(2, "submitted", "SNAPSHOT"),
                                                (2, "bad_request", "REJECTED")])
        self.assertEqual(self.submitted(1), [(1, "round_left"), (2, "free_resubmit")])
        last = [r for r in self.recs("slice_transition") if r["slice"] == 1][-1]
        self.assertEqual(last["reason"], "changed_during_submit")
        self.assertEqual(last["ctx"]["free_bases"], [dev])
        st = self.status(1)
        self.assertEqual((st["state"], st["round"], st["rounds_left"]), ("REJECTED", 2, 2))
        self.assertNotIn(2, self.snap_patch_ids(1))          # no candidate for round 2
        self.assertEqual(len(self.recs("validate_start")), 1)
        rejected = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("the workspace changed while the supervisor took the snapshot", rejected)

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

    def test_the_same_patch_on_the_same_base_gets_no_free_round(self):
        # The same patch on the same base is the same tree: refused as "no
        # change" before any round is taken, free or not, and no validator.
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n// FAIL_VALIDATION\n"), submit(1)],
            [submit(1, expect=1)],
            [BLOCKED],
        ]})
        self.launch()
        self.finish()
        self.assertEqual([s["exit"] for s in self.submits()], [0, 1])
        self.assertIn("no change since this slice's last snapshot", self.submits()[1]["output"])
        self.assertEqual(self.submitted(1), [(1, "round_left")])
        self.assertEqual(self.status(1)["rounds_left"], 2)
        self.assertEqual(len(self.recs("validate_start")), 1)

    def white_space_change_on_a_moved_base(self, before, after):
        self.f.plan({"owner": [
            [write("src/a.go", before), submit(1), {"op": "wait_pr", "slice": 1},
             {"op": "wait_flag", "name": "moved"},
             write("src/new_on_develop.go", self.NEW), write("src/a.go", after), submit(1)],
            [DONE],
        ]})
        self.launch()
        self.wait_pr(1)
        self.f.commit_on("develop", {"src/new_on_develop.go": self.NEW})
        self.flag("moved")
        self.wait_for("round 2 published", lambda: len(self.recs("slice_published")) == 2)
        self.assertEqual(self.submitted(1), [(1, "round_left"), (2, "round_left")])
        self.assertEqual(self.status(1)["rounds_left"], 1)
        pids = self.snap_patch_ids(1)
        self.assertNotEqual(pids[2], pids[1])
        self.merge(self.open_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_a_dedent_on_a_moved_base_uses_a_round(self):
        # one line moves out of the block by its indent only (as in Python)
        self.white_space_change_on_a_moved_base(
            "def a(x):\n    if x:\n        b()\n        c()\n",
            "def a(x):\n    if x:\n        b()\n    c()\n")

    def test_tabs_for_spaces_on_a_moved_base_uses_a_round(self):
        self.white_space_change_on_a_moved_base("package src\n\nvar A = 1\n\nfunc B() {\n    C()\n}\n",
                                                "package src\n\nvar A = 1\n\nfunc B() {\n\tC()\n}\n")

    def test_a_base_that_is_not_the_tip_uses_a_round(self):
        # develop moved twice; the owner merges only the first commit. The
        # diff is unchanged, but only a submit on the tip is free: stepping
        # one commit at a time would give a free round for each.
        d1 = {"src/new_on_develop.go": self.NEW}
        self.f.plan({"owner": [
            [write("src/a.go", A), submit(1), {"op": "wait_pr", "slice": 1},
             {"op": "wait_flag", "name": "moved"},
             write("src/new_on_develop.go", self.NEW), submit(1, base="develop~1")],
            [DONE],
        ]})
        self.launch()
        self.wait_pr(1)
        self.f.commit_on("develop", d1)
        self.f.commit_on("develop", {"docs/later.md": "later\n"})
        self.flag("moved")
        self.wait_for("round 2 published", lambda: len(self.recs("slice_published")) == 2)
        self.assertEqual(self.submitted(1), [(1, "round_left"), (2, "round_left")])
        self.assertEqual(self.status(1)["rounds_left"], 1)
        pids = self.snap_patch_ids(1)
        self.assertEqual(pids[2], pids[1])              # the same patch: the tip rule decided
        self.merge(self.open_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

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


class _Probe:
    """EpicSupervisor's real `patch_id` and `free_resubmit` on a real git
    repository and a real SliceBook. Only the workspace snapshot is given:
    `workspace_tree` returns a tree built in the repository with git."""
    patch_id = epic.EpicSupervisor.patch_id
    free_resubmit = epic.EpicSupervisor.free_resubmit

    def __init__(self, repo, book, ws_tree, tip):
        self.repo, self.book, self.ws_tree, self.logs = repo, book, ws_tree, []
        self.x = {"develop": tip}                  # the base branch tip, as fetch_develop sets it

    def workspace_tree(self, parent_commit):
        return self.ws_tree

    def log(self, msg):
        self.logs.append(msg)


class TestOldRecordFallback(unittest.TestCase):
    """A snapshot record written before snap_patch_id existed (such as the
    last submit of a run that started on older tooling): the supervisor
    computes the earlier patch-id from the record's snap_parent and
    snap_tree. When git cannot resolve them, the submit takes a round."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fsm-free-round-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        w = self.tmp / "w"
        w.mkdir()
        git(w, "init", "-q", "-b", "develop")
        (w / "util.go").write_text("package src\n\nfunc U() int {\n\treturn 1\n}\n")
        git(w, "add", "-A")
        git(w, "commit", "-qm", "base0")
        self.base0 = git(w, "rev-parse", "HEAD")
        (w / "new_on_develop.go").write_text("package src\n// new\n")
        git(w, "add", "-A")
        git(w, "commit", "-qm", "d1")
        self.d1 = git(w, "rev-parse", "HEAD")
        # the slice: a.go, on base0 (the old round) and on d1 (the merge)
        git(w, "checkout", "-q", "-b", "slice", self.base0)
        (w / "a.go").write_text("package src\n// a\n")
        git(w, "add", "-A")
        git(w, "commit", "-qm", "slice on base0")
        self.t0 = git(w, "rev-parse", "HEAD^{tree}")
        git(w, "merge", "-q", "--no-edit", self.d1)
        self.t1 = git(w, "rev-parse", "HEAD^{tree}")
        (self.tmp / "gitconfig").write_text("")
        self.repo = gitops.Repo(w / ".git", self.tmp, self.tmp / "gitconfig")

    def old_round(self, run_id, snap_tree, snap_parent, **extra):
        """Round 1 of slice 1, validated and failed, with a candidate record
        of an older supervisor (no snap_ values; no snap_patch_id unless
        `extra` gives one). Returns the book as a restarted supervisor reads
        it."""
        run = state.RunDir(run_id, base=self.tmp / "runs")
        run.create({"mode": "epic"})
        book = S.SliceBook(run)
        book.take(1, "submitted")
        book.take(1, "ok")
        run.append("slice_candidate", slice=1, round=1, commit="c" * 40, tree=snap_tree,
                   parent=snap_parent, **extra)
        book.take(1, "up_to_date")
        book.take(1, "fail")
        return S.SliceBook(run)

    def test_an_old_record_and_an_unchanged_diff_on_a_moved_base_is_free(self):
        # no snap_patch_id, and one of another mode (`--stable`, no prefix):
        # both are computed again from snap_parent and snap_tree
        for i, extra in enumerate(({}, {"snap_patch_id": "0" * 40})):
            with self.subTest(extra=extra):
                book = self.old_round(f"epic-900-old{i}", self.t0, self.base0, **extra)
                probe = _Probe(self.repo, book, self.t1, self.d1)
                free = probe.free_resubmit(1, S.Parent(self.d1, 0))
                self.assertIsNotNone(free, probe.logs)
                self.assertEqual((free["base"], free["previous_base"], free["tree"]),
                                 (self.d1, self.base0, self.t1))
                self.assertEqual(free["patch_id"], probe.patch_id(self.base0, self.t0))
                self.assertRegex(free["patch_id"], r"^verbatim:[0-9a-f]{40}$")
                res = book.take(1, "submitted", free_base=free["base"])
                c = book.get(1).ctx
                self.assertEqual((res.consume, c.round, c.round_budget),
                                 ("free_round", 2, S.DEFAULT_ROUND_BUDGET - 1))

    def test_a_base_that_is_not_the_tip_is_not_free(self):
        book = self.old_round("epic-900-notip", self.t0, self.base0)
        probe = _Probe(self.repo, book, self.t1, "f" * 40)
        self.assertIsNone(probe.free_resubmit(1, S.Parent(self.d1, 0)))
        probe = _Probe(self.repo, book, self.t1, "")
        self.assertIsNone(probe.free_resubmit(1, S.Parent(self.d1, 0)))

    def test_patch_id_keeps_white_space_and_ignores_line_numbers(self):
        probe = _Probe(self.repo, None, "", "")
        self.assertEqual(probe.patch_id(self.base0, self.t0), probe.patch_id(self.d1, self.t1))
        self.assertEqual(probe.patch_id(self.base0, self.base0 + "^{tree}"), "")   # empty diff
        self.assertEqual(probe.patch_id(self.base0, "e" * 40), "")                 # git fails

    def test_an_old_record_that_git_cannot_resolve_takes_a_round(self):
        missing = "e" * 40
        for i, (snap_tree, snap_parent) in enumerate(((missing, self.base0), (self.t0, missing))):
            with self.subTest(snap_tree=snap_tree, snap_parent=snap_parent):
                book = self.old_round(f"epic-900-bad{i}", snap_tree, snap_parent)
                probe = _Probe(self.repo, book, self.t1, self.d1)
                self.assertIsNone(probe.free_resubmit(1, S.Parent(self.d1, 0)))
                res = book.take(1, "submitted")
                c = book.get(1).ctx
                self.assertEqual((res.consume, c.round, c.round_budget),
                                 ("round", 2, S.DEFAULT_ROUND_BUDGET - 2))


if __name__ == "__main__":
    unittest.main()
