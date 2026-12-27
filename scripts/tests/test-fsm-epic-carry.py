#!/usr/bin/env python3
"""
Tests: the carry of a slice onto a new round of the slice it builds on, and
the early look at the base branch (fsm/epic.py `do_slice_carry`,
`early_conflicts`; fsm/slices.py state CARRY; design section 4).

The supervisor object runs on a real git repository, a real slice book and
real run records. Nothing runs by the clock: every step is a call, and the
validators are the fake of test-fsm-epic-validators.py's kind (a job record
and a kill list). The runs of the real program with the fake owner are in
test-fsm-epic-carry-run.py and test-fsm-epic-carry-view.py.

  - the change fits: the slice is carried at once, uses no round, wakes no
    one, and is validated again; the owner reads one note in its next turn;
  - the change does not fit, is already there, or git fails: STALE, with the
    files named for the owner (the way before carry);
  - the parent gets its new round while the slice validates, while it waits,
    twice in a row, or while it is in a chain of three;
  - the owner's own submit wins against a carry that has not run;
  - one newer version of the parent only (a second round, a rejected round
    in between, a carry of the parent and a round); the waits of a REJECTED
    parent and their ends;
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

    def supervisor(self, round_budget=10):
        """A supervisor over the run's records: a restart builds one again."""
        s = object.__new__(epic.EpicSupervisor)
        s.run = self.run
        s.book = S.SliceBook(self.run, round_budget=round_budget)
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
        s._tag_resolver = lambda ref: False
        s.private, s.key_error = False, ""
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
        b.set_candidate(n, c, tree, parent, own_ver=list(b.get(builds_on).versions[-1]) if builds_on else None)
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
        self.assertIn("slice 2 round 1: carried onto round 2 of slice 1.", text)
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

    def test_a_slice_that_waits_in_carry_is_told_when_its_parent_is_refused(self):
        self.stack()
        self.sup.stake(1, "submitted")                             # a new round: 2 goes to CARRY
        self.assertEqual(self.sl(2).state, S.CARRY)
        self.assertEqual(self.events(), [])                        # slice 1 does not wait for the owner yet
        self.sup.stake(1, "violation", quiet=True)                 # the snapshot is refused
        self.assertEqual(self.sl(1).state, S.REJECTED)
        self.assertEqual([(tx, w) for tx, w in self.events()],
                         [("slice 2 round 1: waits for slice 1, which needs your submit first. "
                           "You need not submit slice 2 again: after your next round of slice 1 "
                           "the supervisor carries it onto that round, if its change still "
                           "applies. If it does not apply you get an event.", False)])

    def test_the_whole_chain_waiting_behind_a_refused_parent_is_told(self):
        self.stack()
        self.submit(3, {"src/c.go": "package src\n// c\n"}, builds_on=2)
        self.sup.stake(1, "submitted")
        self.assertEqual([self.sl(2).state, self.sl(3).state], [S.CARRY, S.CARRY])
        self.sup.stake(1, "violation", quiet=True)
        self.assertEqual(sorted(tx[:7] for tx, w in self.events()), ["slice 2", "slice 3"])
        self.assertEqual({w for _, w in self.events()}, {False})

    def test_a_reconcile_that_cannot_settle_stops_says_so_and_wakes_the_owner(self):
        self.stack()
        self.sl(1).ctx.carries = 1                                 # 2 never heard of a carry of 1
        bad = [S.Edge("always", S.VALIDATE, reason="parent_new_round")]   # a table that never lets it leave
        with mock.patch.dict(S.TABLE, {(S.VALIDATE, "parent_new_round"): bad}):
            out = self.sup.book.reconcile()
            for n, res in out:
                self.sup._after(n, res)
        self.assertEqual((self.sl(2).state, self.sl(2).reason), (S.STALE, "reconcile_limit"))
        self.assertEqual(self.sup.book.limited, [2])
        self.assertTrue(any("reconcile_limit" in str(r.get("warning", "")) for r in self.recs("note")))
        self.assertEqual([w for tx, w in self.events() if tx.startswith("slice 2 round 1: STALE")], [True])

    def published_parent_with_child_and_new_round(self):
        self.submit(1, {"src/a.go": a_with(3, "one")})
        self.sup.stake(1, "pass")
        self.sup.stake(1, "published")
        self.sup.book.set_pr(1, 41, "feature/epic-900-slice-1")
        self.submit(2, {"src/b.go": "package src\n// b\n"}, builds_on=1)
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.assertEqual(self.sl(2).state, S.CARRY)

    def test_a_slice_that_stood_on_the_round_that_merged_goes_on_to_sync(self):
        self.published_parent_with_child_and_new_round()
        self.sup.stake(1, "merged", info={"merge_commit": "c" * 40})
        self.assertEqual((self.sl(1).state, self.sl(1).reason), (S.MERGED, "earlier_round_merged"))
        self.assertEqual((self.sl(2).state, self.sl(2).ctx.parent_merged), (S.SYNC, True))
        self.assertEqual([w for tx, w in self.events() if tx.startswith("slice 2")], [])   # nothing for slice 2

    def test_a_carried_slice_is_stale_when_an_earlier_round_of_its_parent_merges(self):
        self.published_parent_with_child_and_new_round()
        self.carry(2)                                              # it stands on round 2 now
        self.assertEqual(self.sl(2).state, S.VALIDATE)
        self.sup.stake(1, "merged", info={"merge_commit": "c" * 40})
        self.assertEqual(self.sl(2).state, S.CARRY)
        s = self.carry(2)
        self.assertEqual((s.state, s.reason), (S.STALE, "parent_new_round"))

    # --- when the parent changes ---------------------------------------------------------
    def test_two_new_rounds_of_the_parent_in_a_row_are_not_carried(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # round 2
        self.submit(1, {"src/a.go": a_with(12, "twelve")})         # round 3, before any carry
        self.assertEqual(self.sl(2).state, S.CARRY)
        self.carry(2)
        self.assert_not_carried(2, 1, 3)
        self.assertEqual(self.sl(2).ctx.carries, 0)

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

    # --- one newer version only -----------------------------------------------------------------
    def assert_not_carried(self, n, parent, newest):
        """Slice `n` went to STALE for `parent_versions`, with no new candidate
        and no round used, and the owner heard which round to merge first."""
        s = self.sl(n)
        self.assertEqual((s.state, s.reason), (S.STALE, "parent_versions"))
        text, wake = self.events()[-1]
        self.assertTrue(wake)
        self.assertIn(f"round {newest} of slice {parent}", text)
        self.assertIn("more than one new version", text)

    def test_a_second_round_of_the_parent_makes_the_slice_stale_and_names_the_round(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # version 2 of the parent
        self.assertEqual(self.carry(2).ctx.carries, 1)
        before = self.cand(2)["commit"]
        self.submit(1, {"src/a.go": a_with(12, "twelve")})         # version 3
        self.assertEqual(self.sl(2).state, S.CARRY)
        self.carry(2)
        self.assert_not_carried(2, 1, 3)
        self.assertEqual(self.cand(2)["commit"], before)           # nothing was merged

    def test_a_rejected_round_in_between_counts_as_a_version(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # round 2
        self.sup.stake(1, "fail")                                  # rejected, never carried onto
        self.submit(1, {"src/a.go": a_with(12, "twelve")})         # round 3
        self.carry(2)
        self.assert_not_carried(2, 1, 3)

    def test_one_rejected_round_is_the_one_version(self):
        self.stack()
        self.sup.stake(1, "fail")                                  # round 1 rejected: the version it stands on
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # the one new version
        self.assertEqual(self.carry(2).state, S.VALIDATE)

    def test_a_carry_of_the_parent_and_a_round_of_it_are_two_versions(self):
        self.submit(1, {"src/a.go": a_with(3, "one")})
        self.submit(2, {"src/b.go": "package src\n// b\n"}, builds_on=1)
        self.submit(3, {"src/c.go": "package src\n// c\n"}, builds_on=2)
        self.submit(1, {"src/a.go": a_with(10, "ten")})            # slice 2 and 3 wait in CARRY
        self.assertEqual(self.carry(2).ctx.carries, 1)             # version (1, 1) of slice 2
        self.assertEqual(self.carry(3).state, S.VALIDATE)          # one version after its own: carried
        self.submit(2, {"src/b.go": "package src\n// b again\n"}, builds_on=1)   # round 2 of slice 2
        self.assertEqual(self.sl(3).state, S.CARRY)
        self.carry(3)
        self.assert_not_carried(3, 2, 2)

    def test_a_version_that_is_not_one_of_the_parents_is_not_carried(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.cand(2)["own_ver"] = [7, 7]                           # a record that names no version
        self.carry(2)
        self.assertEqual((self.sl(2).state, self.sl(2).reason), (S.STALE, "parent_versions"))

    def test_the_versions_survive_a_restart(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.carry(2)
        self.submit(1, {"src/a.go": a_with(12, "twelve")})
        self.restart()
        self.assertEqual(self.sl(1).versions, [(1, 0), (2, 0), (3, 0)])
        self.assertEqual(self.sl(2).versions, [(1, 0), (1, 1)])
        self.assertEqual(self.sl(2).candidates[1]["own_ver"], [1, 0])
        self.carry(2)
        self.assertEqual((self.sl(2).state, self.sl(2).reason), (S.STALE, "parent_versions"))

    def test_a_submit_on_a_stale_slice_is_measured_against_the_held_version(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.carry(2)
        self.submit(1, {"src/a.go": a_with(12, "twelve")})
        self.carry(2)
        self.assertEqual(self.sl(2).state, S.STALE)
        parent = S.Parent(self.cand(1)["snap_commit"], 1)
        view, own_ver = self.sup.owner_view(2, self.sl(2), parent)
        self.assertIsNone(view)                                    # the held version
        self.assertEqual(own_ver, [3, 0])

    def test_a_slice_that_waits_in_carry_is_measured_against_the_version_its_submit_stood_on(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})             # slice 2 waits, not carried yet
        self.assertEqual(self.sl(2).state, S.CARRY)
        old = self.sl(1).candidates[1]
        parent = S.Parent(self.cand(1)["snap_commit"], 1)
        view, own_ver = self.sup.owner_view(2, self.sl(2), parent)
        self.assertEqual(view, S.Parent(old["snap_commit"], 1))     # round 1 of the parent
        self.assertEqual(own_ver, [1, 0])

    def test_a_submit_is_refused_while_the_owner_has_not_read_the_event(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.carry(2)
        self.submit(1, {"src/a.go": a_with(12, "twelve")})
        self.carry(2)
        prefix = f"slice 2 round {self.sl(2).ctx.round}: STALE: "
        self.assertIs(self.sup.olog.last_event_read(prefix), False)
        self.sup.olog.delivered = len(self.sup.olog.events)
        self.assertIs(self.sup.olog.last_event_read(prefix), True)
        self.assertIsNone(self.sup.olog.last_event_read("slice 9 round 1: STALE: "))

    # --- the checks on the diff that is published ------------------------------------------------
    def test_a_carried_round_on_a_protected_path_is_refused_and_the_owner_is_told(self):
        self.submit(1, {"src/a.go": a_with(3, "one")})
        self.submit(2, {"Makefile": "all:\n"}, builds_on=1)       # the checks of the submit were skipped
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        before = self.cand(2)["commit"]
        self.carry(2)
        s = self.sl(2)
        self.assertEqual((s.state, s.reason), (S.STALE, "carry_refused"))
        self.assertEqual(self.cand(2)["commit"], before)
        self.assertTrue(self.events()[-1][1])
        self.assertIn("Makefile", (self.run.context_dir / "slices" / "2" / "rejected.md").read_text())

    def test_a_carried_round_with_a_conflict_marker_is_refused(self):
        self.submit(1, {"src/a.go": a_with(3, "one")})
        self.submit(2, {"src/b.go": "package src\n<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n"},
                    builds_on=1)
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.carry(2)
        self.assertEqual((self.sl(2).state, self.sl(2).reason), (S.STALE, "carry_refused"))
        self.assertIn("conflict marker", (self.run.context_dir / "slices" / "2" / "rejected.md").read_text())

    def test_a_carried_round_that_passes_the_checks_is_carried(self):
        self.stack()
        self.submit(1, {"src/a.go": a_with(10, "ten")})
        self.assertEqual(self.carry(2).state, S.VALIDATE)
        self.assertEqual(self.sup.gate_lines(2, self.cand(2)["parent"], self.cand(2)["tree"], "s", "c"), [])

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


class TestPureFile(CarryCase):
    """`reintroduced`: a file is "pure" (the text says: check it out) only when the
    workspace file is byte for byte a file of an old version of the merged slice, or
    the clean merge of exactly that file with the base branch."""

    D0 = "package src\n\nfunc Main() error {\n\tstart()\n\treturn nil\n}\n"
    HELPER = ("\nfunc helper() error {\n\tif err := run(); err != nil {\n\t\treturn err\n\t}\n"
              "\treturn nil\n}\n")
    #: the owner's own change: one more error check in Main, made of lines of the old helper
    OWN = ("package src\n\nfunc Main() error {\n\tstart()\n\tif err := run(); err != nil {\n"
           "\t\treturn err\n\t}\n\treturn nil\n}\n")

    def hits_for(self, ws_files, merged=None):
        """Slice 1 had HELPER in round 1 and took it out in round 2 (what merged);
        the workspace holds `ws_files`."""
        a0 = self.commit(self.develop, {"src/a.go": self.D0, "src/a2.go": "package src\n"})
        a1 = self.commit(self.develop, {"src/a.go": self.D0 + self.HELPER, "src/a2.go": "package src\n"})
        a2 = self.commit(self.develop, {"src/a.go": self.D0, "src/a2.go": "package src\n"})
        m = self.sup.book._slice(1)
        m.state = S.MERGED
        for rnd, c in ((1, a1), (2, a2)):
            m.ctx.round = rnd
            self.sup.book.set_candidate(1, c, self.repo.tree_of(c), a0)
        dev = self.develop_moves(merged or {"src/a.go": self.D0, "src/a2.go": "package src\n"})
        ws = self.commit(dev, ws_files)
        self.sup.workspace_tree = lambda base: self.repo.tree_of(ws)
        return self.sup.reintroduced(dev)

    def test_the_file_of_an_old_round_is_pure(self):
        hits = self.hits_for({"src/a.go": self.D0 + self.HELPER})
        self.assertEqual([(h[0], h[4]) for h in hits], [("src/a.go", True)])

    def test_a_file_with_own_work_made_of_the_old_lines_is_not_pure(self):
        hits = self.hits_for({"src/a.go": self.OWN + self.HELPER})
        self.assertEqual([(h[0], h[4]) for h in hits], [("src/a.go", False)])
        text = O.reintroduced_text(hits, "develop")
        self.assertIn("do NOT check it out", text)
        self.assertNotIn("git checkout origin/develop -- src/a.go", text)

    def test_the_clean_merge_of_an_old_round_with_the_base_is_pure(self):
        # the base moved in another part of the file after round 2: the old round,
        # merged with it, is what the workspace holds
        base = self.D0.replace("start()", "begin()")
        merged_old = base + self.HELPER
        hits = self.hits_for({"src/a.go": merged_old},
                             merged={"src/a.go": base, "src/a2.go": "package src\n"})
        self.assertEqual([(h[0], h[4]) for h in hits], [("src/a.go", True)])

    def test_the_old_lines_shown_are_lines_that_the_base_file_lacks(self):
        hits = self.hits_for({"src/a.go": self.OWN + self.HELPER})
        self.assertTrue(hits)
        base_lines = {" ".join(x.split()) for x in self.D0.split("\n")}
        for h in hits:
            self.assertTrue(h[5])
            self.assertFalse(set(h[5]) & base_lines, h[5])


if __name__ == "__main__":
    unittest.main(verbosity=2)
