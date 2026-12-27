#!/usr/bin/env python3
"""
Tests: the carry of a slice onto a new round of the slice it builds on, and
the early look at the base branch (fsm/epic.py `do_slice_carry`,
`early_conflicts`; fsm/slices.py state CARRY; design section 4).

The supervisor object runs on a real git repository, a real slice book and
real run records. Nothing runs by the clock: every step is a call, and the
validators are the fake of test-fsm-epic-validators.py's kind (a job record
and a kill list). Part two of the file (TestCarryRun) runs the supervisor as
its real program with the fake owner; it waits only for states and flags.

  - the change fits: the slice is carried at once, uses no round, wakes no
    one, and is validated again; the owner reads one note in its next turn;
  - the change does not fit, is already there, or git fails: STALE, with the
    files named for the owner (the way before carry);
  - the parent gets its new round while the slice validates, while it waits,
    twice in a row, or while it is in a chain of three;
  - the owner's own submit wins against a carry that has not run;
  - the limit for each round; the waits of a REJECTED parent and their ends;
  - a restart between any two records goes on correctly;
  - the early look: a conflict in a file of the slice is rejected at once,
    a conflict of the parent alone is left to the parent.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-carry.py
"""
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fsm_testlib import git  # noqa: E402  (also puts scripts/fsm on sys.path)

from fsm_epiclib import DONE, EpicRunCase, submit, write  # noqa: E402

import epic  # noqa: E402
import gitops  # noqa: E402
import owner as O  # noqa: E402
import slices as S  # noqa: E402
import state  # noqa: E402

RUN_ID = "epic-900-20261221T000000Z-aaaaaa"
A0 = "".join(f"line {i}\n" for i in range(1, 21))
BASE = {"src/a.go": A0, "src/util.go": "package src\n\nfunc U() int {\n\treturn 1\n}\n",
        "README.md": "# x\n"}


def a_with(line, text):
    """src/a.go with one line changed."""
    rows = A0.splitlines()
    rows[line - 1] = text
    return "\n".join(rows) + "\n"


def util(n):
    return f"package src\n\nfunc U() int {{\n\treturn {n}\n}}\n"


class FakeDocker:
    def __init__(self):
        self.killed = []

    def kill(self, name):
        self.killed.append(name)


class Dead:
    def is_alive(self):
        return False


class CarryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fsm-carry-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.w = self.tmp / "w"
        self.w.mkdir()
        git(self.w, "init", "-q", "-b", "develop")
        for path, content in BASE.items():
            p = self.w / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        git(self.w, "add", "-A")
        git(self.w, "commit", "-qm", "base")
        self.develop = git(self.w, "rev-parse", "HEAD")
        home = self.tmp / "home"
        home.mkdir()
        (self.tmp / "gitconfig").write_text("")
        self.repo = gitops.Repo(self.w / ".git", home, self.tmp / "gitconfig")
        self.run = state.RunDir(RUN_ID, base=self.tmp / "runs")
        self.run.create({"mode": "epic"})
        self.docker = FakeDocker()
        self.sup = self.supervisor()

    def supervisor(self, carry_limit=S.DEFAULT_CARRY_LIMIT, round_budget=10):
        """A supervisor over the run's records: a restart builds one again."""
        s = object.__new__(epic.EpicSupervisor)
        s.run = self.run
        s.book = S.SliceBook(self.run, round_budget=round_budget, carry_limit=carry_limit)
        s.repo = self.repo
        s.x = {"develop": self.develop}
        s.epic = 900
        s.params = {"base_branch": "develop"}
        s.svc = types.SimpleNamespace(docker=self.docker)
        s.olog = O.OwnerLog(self.run)
        s.log = lambda msg: None
        s._vals, s.validated = {}, {}
        s._noted = set()
        s._net_tries, s._net_due = {}, {}
        return s

    # --- building the history ----------------------------------------------------
    def commit(self, parent, files, msg="c"):
        git(self.w, "checkout", "-q", "--detach", parent)
        for path, content in files.items():
            p = self.w / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        git(self.w, "add", "-A")
        git(self.w, "commit", "-qm", msg)
        return git(self.w, "rev-parse", "HEAD")

    def develop_moves(self, files):
        self.develop = self.commit(self.develop, files, "develop moves")
        self.sup.x["develop"] = self.develop
        return self.develop

    def submit(self, n, files, builds_on=0, up=True):
        """What an accepted submit does (epic.submit_one): a new round, the
        snapshot as a commit on the parent, a candidate, `ok`."""
        b = self.sup.book
        if builds_on:
            p = b.get(builds_on)
            parent = p.candidates[p.ctx.round]["snap_commit"]
        else:
            parent = self.develop
        self.sup.stake(n, "submitted", builds_on=builds_on)
        c = self.commit(parent, files, f"slice {n} round {b.get(n).ctx.round}")
        tree = self.repo.tree_of(c)
        b.set_candidate(n, c, tree, parent)
        self.sup.stake(n, "ok", info={"tree": tree})
        if up and b.get(n).state == S.SYNC:
            self.sup.stake(n, "up_to_date")
        return c

    def carry(self, n):
        self.sup.do_slice_carry(self.sup.book.get(n))
        return self.sup.book.get(n)

    def sl(self, n):
        return self.sup.book.get(n)

    def cand(self, n):
        s = self.sl(n)
        return s.candidates[s.ctx.round]

    def changed(self, a, b):
        return sorted(git(self.w, "diff", "--name-only", a, b).split())

    def show(self, commit, path):
        return git(self.w, "show", f"{commit}:{path}")

    def recs(self, rtype):
        return [r for r in self.run.records() if r.get("type") == rtype]

    def events(self):
        return [(e["text"], e.get("wake", True)) for e in self.sup.olog.events]

    def restart(self, **kw):
        self.sup = self.supervisor(**kw)
        for n, res in self.sup.book.reconcile():
            self.sup._after(n, res)
        return self.sup

    def stack(self):
        """Slice 1 (a.go line 3) and slice 2 on it (new file src/b.go), 2 in VALIDATE."""
        self.submit(1, {"src/a.go": a_with(3, "one")})
        self.submit(2, {"src/b.go": "package src\n// b\n"}, builds_on=1)
        self.assertEqual((self.sl(1).state, self.sl(2).state), (S.VALIDATE, S.VALIDATE))

    # --- the change fits ------------------------------------------------------------
    def test_the_slice_is_carried_onto_the_new_round_and_validated_again(self):
        self.stack()
        old = self.cand(2)
        budget = self.sl(2).ctx.round_budget
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # round 2 of the parent
        self.assertEqual(self.sl(2).state, S.CARRY)
        self.assertEqual(self.events(), [])                        # no wake, no note yet
        s = self.carry(2)
        self.assertEqual((s.state, s.ctx.round, s.ctx.round_budget, s.ctx.carries),
                         (S.VALIDATE, 1, budget, 1))
        new, p2 = self.cand(2), self.cand(1)
        self.assertNotEqual(new["tree"], old["tree"])
        self.assertEqual(new["parent"], p2["snap_commit"])         # on the parent's new candidate
        self.assertEqual(self.changed(new["parent"], new["commit"]), ["src/b.go"])
        self.assertEqual(self.show(new["commit"], "src/a.go"), a_with(10, "ten").strip())
        # what the parent changed is neither undone nor the slice's own change
        self.assertEqual((s.ctx.parent_round, s.ctx.parent_carries), (2, 0))
        # a measure for a slice on this one, and the record of how it came
        self.assertEqual((new["snap_commit"], new["snap_parent"]), (new["commit"], p2["snap_commit"]))
        rec = self.recs("slice_candidate")[-1]
        self.assertEqual((rec["slice"], rec["round"], rec["carry"]), (2, 1, 1))
        self.assertTrue(self.repo.has_object(self.repo.rev("refs/fsm/slices/2/r1c1")))
        t = [r for r in self.recs("slice_transition") if r["slice"] == 2][-1]
        self.assertEqual((t["event"], t["to"], t["wake"], t["info"]["parent_round"]),
                         ("carried", S.VALIDATE, False, 2))

    def test_the_owner_reads_a_note_and_it_wakes_no_one(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.carry(2)
        (text, wake), = self.events()
        self.assertFalse(wake)
        self.assertIn("slice 2 round 1: carried onto round 2 of slice 1 (carry 1)", text)
        self.assertIn("Your workspace does not hold this merge", text)
        f = self.sup.olog.facts(self.sup.book, done=False, blocked=False)
        self.assertEqual(f.pending, 0)

    def test_a_result_of_the_old_tree_never_counts_for_the_new_one(self):
        self.stack()
        old = self.cand(2)
        job = {"slice": 2, "round": 1, "tree": old["tree"], "base": old["parent"], "name": "cfg-validate-1",
               "seq": 1, "vdir": self.tmp / "v1", "tmp": None, "thread": Dead(),
               "result": {"verdict": "pass", "exit_code": 0, "timed_out": False,
                          "duration_seconds": 1, "log_tail": ""}}
        self.sup._vals[1] = job
        self.assertTrue(self.sup._job_current(job))
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # the parent's new round
        self.assertEqual(self.docker.killed, ["cfg-validate-1"])   # cancelled at once, in CARRY
        self.carry(2)
        self.assertFalse(self.sup._job_current(job))
        del self.sup._vals[1]
        self.sup._collect_one(job)                                 # its result arrives late
        self.assertEqual([r["discarded"] for r in self.recs("validate")], [True])
        self.assertEqual(self.sl(2).state, S.VALIDATE)             # not moved by it
        self.assertEqual(self.sup.validated, {})
        # the new tree has to pass for itself
        new = self.cand(2)
        self.sup._validated(2, 1, new["parent"], new["tree"], {"validator": "v", "validate_seq": 2})
        self.assertEqual(self.sl(2).state, S.WAIT_PARENT)
        self.assertEqual(self.sup.validated[(2, 1)]["tree"], new["tree"])
        self.assertNotEqual(self.sup.validated[(2, 1)]["tree"], old["tree"])

    def test_a_slice_that_waits_for_its_parent_is_validated_again_on_the_carry(self):
        self.stack()
        old = self.cand(2)
        self.sup._validated(2, 1, old["parent"], old["tree"], {"validator": "v", "validate_seq": 1})
        self.assertEqual(self.sl(2).state, S.WAIT_PARENT)
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.assertEqual(self.sl(2).state, S.CARRY)
        self.carry(2)
        self.assertEqual(self.sl(2).state, S.VALIDATE)             # not WAIT_PARENT: a full run
        new = self.cand(2)
        self.assertNotEqual((self.sup.validated[(2, 1)]["base"], self.sup.validated[(2, 1)]["tree"]),
                            (new["parent"], new["tree"]))          # what publish compares

    # --- it does not fit ----------------------------------------------------------------
    def test_a_conflict_is_stale_and_the_owner_is_told_the_files(self):
        self.submit(1, {"src/util.go": util(1).replace("return 1", "return 1 // p1")})
        self.submit(2, {"src/util.go": util(1).replace("return 1", "return 2")}, builds_on=1)
        self.submit(1, {"src/util.go": util(1).replace("return 1", "return 3")})
        budget = self.sl(2).ctx.round_budget
        s = self.carry(2)
        self.assertEqual((s.state, s.reason), (S.STALE, "carry_conflict"))
        self.assertEqual(s.ctx.round_budget, budget)               # no round used by the carry
        (text, wake), = self.events()
        self.assertTrue(wake)
        self.assertIn("slice 2 round 1: STALE: it does not apply on the new round of slice 1 "
                      "(src/util.go)", text)
        self.assertIn("/fsm/context/slices/2/rejected.md", text)
        md = (self.run.context_dir / "slices" / "2" / "rejected.md").read_text()
        self.assertIn("- `src/util.go`", md)
        self.assertEqual(len(self.recs("slice_candidate")), 3)    # the old candidate stays

    def test_a_change_that_is_already_in_the_new_round_is_stale(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten"), "src/b.go": "package src\n// b\n"})
        s = self.carry(2)
        self.assertEqual((s.state, s.reason), (S.STALE, "parent_new_round"))
        self.assertIn("Already in the new round of slice 1",
                      (self.run.context_dir / "slices" / "2" / "rejected.md").read_text())

    def test_a_git_error_is_stale_and_never_a_loop(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        with mock.patch.object(self.sup, "merge_onto", side_effect=RuntimeError("merge-tree failed (128)")):
            s = self.carry(2)
        self.assertEqual((s.state, s.reason), (S.STALE, "parent_new_round"))
        self.assertEqual([w for _, w in self.events()], [True])

    def test_a_parent_whose_earlier_round_merged_ends_the_wait_with_stale(self):
        self.submit(1, {"src/a.go": a_with(3, "one")})
        self.sup.stake(1, "pass")
        self.sup.stake(1, "published")
        self.sup.book.set_pr(1, 41, "feature/epic-900-slice-1")
        self.submit(2, {"src/b.go": "package src\n// b\n"}, builds_on=1)
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.assertEqual(self.sl(2).state, S.CARRY)
        self.sup.stake(1, "merged", info={"merge_commit": "c" * 40})
        self.assertEqual((self.sl(1).state, self.sl(1).reason), (S.MERGED, "earlier_round_merged"))
        s = self.carry(2)
        self.assertEqual((s.state, s.reason), (S.STALE, "parent_new_round"))

    # --- when the parent changes ---------------------------------------------------------
    def test_two_new_rounds_of_the_parent_in_a_row_give_one_carry_onto_the_last(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # round 2
        self.submit(1, {"src/a.go": a_with(12, "twelve")})         # round 3, before any carry
        self.assertEqual(self.sl(2).state, S.CARRY)
        s = self.carry(2)
        self.assertEqual((s.state, s.ctx.carries, s.ctx.parent_round), (S.VALIDATE, 1, 3))
        self.assertEqual(self.cand(2)["parent"], self.cand(1)["snap_commit"])
        self.assertEqual(self.changed(self.cand(2)["parent"], self.cand(2)["commit"]), ["src/b.go"])
        self.assertIn("twelve", self.show(self.cand(2)["commit"], "src/a.go"))
        self.assertNotIn("ten", self.show(self.cand(2)["commit"], "src/a.go"))

    def test_the_slice_waits_while_the_parent_has_no_candidate_yet(self):
        self.stack()
        self.sup.stake(1, "submitted")                             # round 2, in SNAPSHOT
        before = len(self.run.records())
        self.carry(2)
        self.assertEqual(len(self.run.records()), before)          # waits: no record, no wake
        self.assertEqual(self.sl(2).state, S.CARRY)
        c = self.commit(self.develop, {"src/a.go": a_with(10, "ten")})
        self.sup.book.set_candidate(1, c, self.repo.tree_of(c), self.develop)
        self.sup.stake(1, "ok")
        self.sup.stake(1, "up_to_date")
        self.assertEqual(self.carry(2).state, S.VALIDATE)

    def test_a_chain_of_three_is_carried_in_order(self):
        self.stack()
        self.submit(3, {"src/c.go": "package src\n// c\n"}, builds_on=2)
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.assertEqual([self.sl(n).state for n in (2, 3)], [S.CARRY, S.CARRY])
        before = len(self.run.records())
        self.carry(3)                                              # its parent is not carried yet
        self.assertEqual(len(self.run.records()), before)
        self.carry(2)
        self.assertEqual(self.sl(3).state, S.CARRY)                # still: 2 has changed once more
        self.carry(3)
        self.assertEqual([self.sl(n).state for n in (2, 3)], [S.VALIDATE, S.VALIDATE])
        c3 = self.cand(3)
        self.assertEqual(c3["parent"], self.cand(2)["snap_commit"])
        self.assertEqual(self.changed(c3["parent"], c3["commit"]), ["src/c.go"])
        self.assertEqual(self.changed(self.cand(2)["parent"], self.cand(2)["commit"]), ["src/b.go"])
        t3 = self.show(c3["commit"], "src/a.go")
        self.assertIn("ten", t3)
        self.assertEqual((self.sl(3).ctx.parent_round, self.sl(3).ctx.parent_carries), (1, 1))
        self.assertEqual(sorted(w for _, w in self.events()), [False, False])

    def test_a_slice_in_a_chain_is_stale_when_the_one_before_does_not_fit(self):
        self.submit(1, {"src/util.go": util(5)})
        self.submit(2, {"src/util.go": util(6)}, builds_on=1)
        self.submit(3, {"src/c.go": "package src\n// c\n"}, builds_on=2)
        self.submit(1, {"src/util.go": util(7)})
        self.assertEqual(self.carry(2).state, S.STALE)
        self.assertEqual(self.sl(3).state, S.CARRY)                # it waits for slice 2's new round
        self.assertEqual(self.carry(3).state, S.CARRY)
        self.assertEqual([w for _, w in self.events()], [True])    # one wake, for slice 2

    # --- the owner's own submit -------------------------------------------------------------
    def test_the_owners_submit_wins_against_a_carry_that_has_not_run(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.assertEqual(self.sl(2).state, S.CARRY)
        budget = self.sl(2).ctx.round_budget
        c = self.submit(2, {"src/b.go": "package src\n// b by the owner\n"}, builds_on=1)
        s = self.sl(2)
        self.assertEqual((s.state, s.ctx.round, s.ctx.round_budget, s.ctx.carries),
                         (S.VALIDATE, 2, budget - 1, 0))
        self.assertEqual(self.cand(2)["parent"], self.cand(1)["snap_commit"])
        self.assertEqual(self.changed(self.cand(2)["parent"], c), ["src/b.go"])
        self.assertIn("by the owner", self.show(c, "src/b.go"))
        self.assertEqual(self.events(), [])

    def test_the_owners_submit_wins_over_a_carried_round(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.carry(2)
        carried = self.cand(2)["commit"]
        self.submit(2, {"src/b.go": "package src\n// b again\n"}, builds_on=1)
        s = self.sl(2)
        self.assertEqual((s.ctx.round, s.ctx.carries), (2, 0))
        self.assertNotEqual(self.cand(2)["commit"], carried)
        self.assertEqual(self.changed(self.cand(2)["parent"], self.cand(2)["commit"]), ["src/b.go"])
        self.assertIn("ten", self.show(self.cand(2)["commit"], "src/a.go"))   # the parent's change stays

    def test_a_validation_running_for_a_carried_round_is_cancelled_by_the_owners_submit(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.carry(2)
        new = self.cand(2)
        job = {"slice": 2, "round": 1, "tree": new["tree"], "base": new["parent"], "name": "cfg-validate-2",
               "seq": 2, "vdir": self.tmp / "v2", "tmp": None, "thread": Dead(), "result": None}
        self.sup._vals[2] = job
        self.assertTrue(self.sup._job_current(job))
        self.sup.stake(2, "submitted", builds_on=1)
        self.assertEqual(self.docker.killed, ["cfg-validate-2"])

    # --- the limit -----------------------------------------------------------------------------
    def test_after_the_limit_the_slice_is_stale_as_before(self):
        self.stack()
        for k in range(1, S.DEFAULT_CARRY_LIMIT + 1):
            self.submit(1, {"src/a.go": a_with(10 + k, f"v{k}")})
            self.assertEqual(self.carry(2).ctx.carries, k)
        self.submit(1, {"src/a.go": a_with(18, "last")})
        s = self.sl(2)
        self.assertEqual((s.state, s.reason), (S.STALE, "parent_new_round"))
        self.assertEqual([w for _, w in self.events()][-1], True)
        self.assertEqual(sum(1 for _, w in self.events() if not w), S.DEFAULT_CARRY_LIMIT)

    def test_a_limit_of_one_for_a_supervisor_that_is_told_so(self):
        self.sup = self.supervisor(carry_limit=1)
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.assertEqual(self.carry(2).ctx.carries, 1)
        self.submit(1, {"src/a.go": a_with(12, "twelve")})
        self.assertEqual(self.sl(2).state, S.STALE)

    # --- a parent that waits for the owner -------------------------------------------------------
    def test_a_rejected_parent_makes_the_slice_wait_without_a_wake_and_a_new_round_carries_it(self):
        self.stack()
        self.sup.stake(1, "fail")
        self.assertEqual((self.sl(2).state, self.sl(2).reason), (S.CARRY, "parent_rejected"))
        # the owner is woken for the parent; the slice has a note
        self.assertEqual([w for _, w in self.events()], [True, False])
        self.assertIn("waits for slice 1", self.events()[1][0])
        before = len(self.run.records())
        self.carry(2)
        self.assertEqual(len(self.run.records()), before)
        facts = self.sup.olog.facts(self.sup.book, done=False, blocked=False)
        self.assertEqual(facts.states, ())                         # both could be given up
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # the owner repairs the parent
        self.assertEqual(self.sl(2).state, S.CARRY)
        self.assertEqual(self.carry(2).state, S.VALIDATE)          # no submit of slice 2
        self.assertEqual(self.sl(2).ctx.round, 1)

    def test_the_wait_survives_a_restart(self):
        self.stack()
        self.sup.stake(1, "fail")
        self.restart()
        self.assertEqual(self.sl(2).state, S.CARRY)
        self.assertEqual(self.sup.book.reconcile(), [])
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.assertEqual(self.carry(2).state, S.VALIDATE)

    def test_a_parent_that_closes_ends_the_wait(self):
        self.submit(1, {"src/a.go": a_with(3, "one")})
        self.sup.stake(1, "pass")
        self.sup.stake(1, "published")
        self.sup.book.set_pr(1, 41, "feature/epic-900-slice-1")
        self.submit(2, {"src/b.go": "package src\n// b\n"}, builds_on=1)
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # round 2: S waits in CARRY
        self.sup.stake(1, "fail")                                  # and round 2 is REJECTED
        self.assertEqual(self.sl(2).state, S.CARRY)
        self.sup.stake(1, "closed")                                # the pull request of round 1
        self.assertEqual((self.sl(2).state, self.sl(2).reason), (S.STALE, "parent_closed"))

    # --- a restart between the steps ----------------------------------------------------------------
    def test_a_restart_after_the_candidate_and_before_the_transition(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        real = self.sup.stake

        def crash(n, event, *a, **k):
            if event == "carried":
                raise KeyboardInterrupt("the process died")
            return real(n, event, *a, **k)
        with mock.patch.object(self.sup, "stake", crash):
            with self.assertRaises(KeyboardInterrupt):
                self.carry(2)
        self.assertEqual(self.sl(2).state, S.CARRY)
        cand = self.cand(2)
        self.assertEqual(cand["snap_parent"], self.cand(1)["snap_commit"])   # the candidate is there
        records = len(self.recs("slice_candidate"))
        self.restart()
        self.assertEqual(self.cand(2), cand)
        s = self.carry(2)
        self.assertEqual((s.state, s.ctx.carries), (S.VALIDATE, 1))
        self.assertEqual(len(self.recs("slice_candidate")), records)         # nothing merged twice
        self.assertEqual(self.cand(2)["commit"], cand["commit"])

    def test_a_restart_between_the_records_of_a_new_round_and_the_slice_on_it(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        lines = self.run.state_file.read_text().splitlines(keepends=True)
        cut = max(i for i, ln in enumerate(lines)
                  if json.loads(ln).get("slice") == 1 and json.loads(ln).get("event") == "submitted")
        self.run.state_file.write_text("".join(lines[:cut + 1]))             # no record for slice 2
        self.sup = self.supervisor()
        self.assertEqual(self.sl(2).state, S.VALIDATE)
        for n, res in self.sup.book.reconcile():
            self.sup._after(n, res)
        self.assertEqual(self.sl(2).state, S.CARRY)

    def test_a_restart_after_a_carry_that_the_slice_on_it_never_heard_of(self):
        self.stack()
        self.submit(3, {"src/c.go": "package src\n// c\n"}, builds_on=2)
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        lines = self.run.state_file.read_text().splitlines(keepends=True)
        # slice 2 went to CARRY, and slice 3 never heard of it
        cut = max(i for i, ln in enumerate(lines)
                  if json.loads(ln).get("slice") == 2 and json.loads(ln).get("to") == S.CARRY)
        self.run.state_file.write_text("".join(lines[:cut + 1]))
        self.restart()
        self.assertEqual([self.sl(n).state for n in (2, 3)], [S.CARRY, S.CARRY])
        c = self.commit(self.develop, {"src/a.go": a_with(10, "ten")})      # round 2 of slice 1 again
        self.sup.book.set_candidate(1, c, self.repo.tree_of(c), self.develop)
        self.sup.stake(1, "ok")
        self.sup.stake(1, "up_to_date")
        self.carry(2)
        self.carry(3)
        self.assertEqual([self.sl(n).state for n in (2, 3)], [S.VALIDATE, S.VALIDATE])
        self.assertEqual(self.cand(3)["parent"], self.cand(2)["snap_commit"])

    # --- the early look at the base branch ---------------------------------------------------------------
    def test_a_conflict_in_a_file_of_the_slice_is_found_before_its_validator(self):
        self.submit(1, {"src/a.go": a_with(3, "one")})
        c = self.submit(2, {"src/util.go": util(2)}, builds_on=1)
        dev = self.develop_moves({"src/util.go": util(9)})
        got = self.sup.early_conflicts(self.cand(2))
        self.assertEqual(got, (dev, ["src/util.go"]))
        # the same text as the conflict at SYNC
        self.assertEqual(O.sync_conflict_rejected(1, dev, ["src/util.go"], "develop")[0],
                         "Conflicts with develop")
        self.assertEqual(self.cand(2)["commit"], c)

    def test_a_conflict_only_in_a_file_of_the_parent_is_left_to_the_parent(self):
        self.submit(1, {"src/util.go": util(2)})
        self.submit(2, {"src/b.go": "package src\n// b\n"}, builds_on=1)
        self.develop_moves({"src/util.go": util(9)})
        self.assertEqual(self.sup.early_conflicts(self.cand(2)), (self.develop, []))
        # and nothing went wrong in the look: the parent's conflict ended it
        self.assertFalse(any("early look" in str(r.get("warning", "")) for r in self.recs("note")))

    def test_a_clean_trial_changes_nothing(self):
        self.stack()
        self.develop_moves({"README.md": "# moved\n"})
        self.assertEqual(self.sup.early_conflicts(self.cand(2)), (self.develop, []))
        self.assertEqual(self.sl(2).state, S.VALIDATE)

    def test_no_look_when_the_base_branch_has_nothing_new(self):
        self.stack()
        with mock.patch.object(self.sup, "merge_onto", side_effect=AssertionError("no merge")):
            self.assertEqual(self.sup.early_conflicts(self.cand(2)), (self.develop, []))

    def test_a_git_error_in_the_look_gives_no_conflict(self):
        self.stack()
        self.develop_moves({"README.md": "# moved\n"})
        with mock.patch.object(self.sup, "merge_onto", side_effect=RuntimeError("merge-tree failed (2)")):
            self.assertEqual(self.sup.early_conflicts(self.cand(2)), (self.develop, []))
        self.assertTrue(any("early look" in str(r.get("warning", "")) for r in self.recs("note")))

    def test_a_carried_slice_with_a_conflict_in_its_own_file_is_rejected_at_once(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.develop_moves({"src/b.go": "package src\n// develop wrote b\n"})
        s = self.carry(2)
        self.assertEqual((s.state, s.reason), (S.REJECTED, "conflict"))
        (text, wake), = self.events()
        self.assertTrue(wake)
        self.assertIn("slice 2 round 1: REJECTED: it does not apply on the current develop", text)
        md = (self.run.context_dir / "slices" / "2" / "rejected.md").read_text()
        self.assertIn("- `src/b.go`", md)
        self.assertIn("Fetch origin/develop, merge it in the workspace", md)

    def test_a_carried_slice_with_a_conflict_only_in_the_parents_file_is_carried(self):
        self.stack()
        self.develop_moves({"src/a.go": a_with(10, "develop ten")})
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # the parent conflicts with develop
        self.assertEqual(self.carry(2).state, S.VALIDATE)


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
        self.wait_for("round 2 of slice 2", lambda: self.status(2).get("round") == 2
                      and self.status(2).get("state") == "WAIT_PARENT")
        self.flag("carried")
        self.assertEqual((self.status(2)["carries"], self.status(2)["rounds_left"]), (0, 1))
        self.merge(self.wait_pr(1))
        pr2 = self.wait_pr(2)
        head2 = self.f.remote_head("feature/epic-900-slice-2")
        self.assertEqual(self.changed(head2), ["src/b.go"])
        self.assertEqual(self.f.remote_show(head2, "src/b.go"), b2.strip())
        self.assertEqual(self.f.remote_show(head2, "src/a.go"), self.A2.strip())
        self.merge(pr2)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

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

    def test_an_early_conflict_in_a_file_of_the_slice_is_rejected_before_the_validator(self):
        base0 = self.f.remote_head("develop")
        self.f.plan({"owner": [
            [{"op": "wait_flag", "name": "go"}, write("src/a.go", self.A1), submit(1, base=base0),
             write("src/util.go", self.U_MINE), submit(2, base=base0, builds_on=1, expect=1)],
            [{"op": "out", "name": "blocked.md", "content": "stop\n"}],
        ]})
        self.develop_moves_before_turn_1()
        self.wait_for("two submits", lambda: len(self.submits()) == 2)
        self.assertIn("the round does not apply on the current develop", self.submits()[1]["output"])
        s2 = self.status(2)
        self.assertEqual((s2["state"], s2["reason"], s2["round"]), ("REJECTED", "conflict", 1))
        md = (self.run_dir / "context" / "slices" / "2" / "rejected.md").read_text()
        self.assertIn("# Conflicts with develop", md)
        self.assertIn("- `src/util.go`", md)
        self.assertEqual([r for r in self.recs("validate_start") if r["slice"] == 2], [])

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
