#!/usr/bin/env python3
"""
Tests: the owner's work in progress is pushed to GitHub at the end of each
owner turn (scripts/fsm/epic.py push_wip, wip_branch).

A retry run starts with a fresh /workspace, so what an earlier run had not
submitted as a slice was gone with its container (cfgms-memory note
2026-12-11-retry-run-workspace-is-fresh-clone-local-commits-lost). The
supervisor now snapshots the workspace after each turn, with the filters and
scans of a submit, and pushes it as one commit to feature/epic-<N>-wip,
never with force. A new run of the epic is told where that branch is.

The supervisor runs as its real program against the fixture of fsm_testlib
(a real git repository and bare remote; fake container runtime and GitHub).

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-wip.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_testlib import git  # noqa: E402
from fsm_epiclib import EpicRunCase, write  # noqa: E402

import epic  # noqa: E402

WIP = "feature/epic-900-wip"
BLOCKED = {"op": "out", "name": "blocked.md", "content": "I need a decision.\n"}


class TestWipPush(EpicRunCase):
    def wip_notes(self):
        return [r["wip_push"] for r in self.recs("note") if "wip_push" in r]

    def files_of(self, sha):
        return sorted(git(self.f.remote, "ls-tree", "-r", "--name-only", sha).split())

    def test_branch_name(self):
        self.assertEqual(epic.wip_branch(900), WIP)

    def test_each_turn_pushes_committed_and_uncommitted_work(self):
        self.f.plan({"owner": [
            # turn 1: one file committed by the owner, one left uncommitted
            [write("src/a.go", "package src\n// a\n"), self.g("add", "src/a.go"),
             self.g("commit", "-qm", "owner commit"),
             write("src/loose.go", "package src\n// loose\n")],
            # turn 2 (a nudge): more work, then the owner gives up
            [write("src/b.go", "package src\n// b\n"), BLOCKED],
        ]})
        develop = self.f.remote_head("develop")
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        self.assertEqual([t["turn"] for t in self.turns()], [1, 2])

        pushed = [n for n in self.wip_notes() if n["result"] == "pushed"]
        self.assertEqual([n["why"] for n in pushed], ["turn 1", "turn 2"], self.wip_notes())
        first, second = pushed[0]["sha"], pushed[1]["sha"]
        head = self.f.remote_head(WIP)
        self.assertEqual(head, second)
        # a chain of fast-forwards: develop, then one commit per turn
        self.assertEqual(git(self.f.remote, "rev-parse", f"{first}^"), develop)
        self.assertEqual(git(self.f.remote, "rev-parse", f"{second}^"), first)
        self.assertIn("src/a.go", self.files_of(first))
        self.assertIn("src/loose.go", self.files_of(first))
        self.assertNotIn("src/b.go", self.files_of(first))
        self.assertIn("src/b.go", self.files_of(second))
        self.assertEqual(self.f.remote_show(second, "src/loose.go"), "package src\n// loose")
        msg = git(self.f.remote, "log", "-1", "--format=%an%n%B", second)
        self.assertIn("cfg-agent", msg)
        self.assertIn(f"FSM-Run: {self.run_dir.name}", msg)
        self.assertNotIn("#900", msg)      # no cross-reference on the epic per turn
        # the run's end found nothing new: no third commit
        self.assertEqual(self.wip_notes()[-1]["result"], "unchanged")
        # no pull request for the WIP branch
        self.assertFalse([p for p in self.f.gh()["prs"] if p["headRefName"] == WIP])

    def test_no_push_without_change(self):
        self.f.plan({"owner": [[BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        self.assertEqual(self.f.remote_head(WIP), "")
        self.assertTrue(self.wip_notes())
        self.assertEqual({n["result"] for n in self.wip_notes()}, {"no_change"})

    def assert_refused(self, ops):
        self.f.plan({"owner": [[write("src/ok.go", "package src\n")] + ops + [BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        self.assertEqual(self.f.remote_head(WIP), "")
        self.assertTrue(self.wip_notes())
        self.assertEqual({n["result"] for n in self.wip_notes()}, {"refused"}, self.wip_notes())

    def test_protected_path_is_never_pushed(self):
        # a workflow file on a pushed branch could run with the repository's secrets
        self.assert_refused([write(".github/workflows/x.yml", "on: push\n")])

    def test_secret_is_never_pushed(self):
        self.assert_refused([write("src/key.go", "package src\nconst K = \"{SECRET}\"\n")])

    def test_private_copy_is_never_pushed(self):
        self.assert_refused([{"op": "copy_private", "from": "canon", "name": "principles.md",
                              "path": "docs/p.md"}])

    def test_rejected_push_is_noted_and_the_run_goes_on(self):
        # a ref below the branch name: GitHub (here the bare remote) refuses
        # to create the branch
        self.f.commit_on(f"{WIP}/other", {"x.txt": "x\n"})
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n// a\n")],
            [write("src/b.go", "package src\n// b\n"), BLOCKED],
        ]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        self.assertEqual([t["turn"] for t in self.turns()], [1, 2])
        self.assertEqual(self.f.remote_head(WIP), "")
        results = [n["result"] for n in self.wip_notes()]
        self.assertIn("push_failed", results, self.wip_notes())
        self.assertNotIn("pushed", results)

    def test_new_run_builds_on_and_names_an_earlier_wip(self):
        earlier = self.f.commit_on(WIP, {"src/old.go": "package src\n// old\n"},
                                   message="WIP of an earlier run")
        self.f.plan({"owner": [[write("src/a.go", "package src\n// a\n"), BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        first = self.turns()[0]["text"]
        self.assertIn(WIP, first)
        self.assertIn(earlier[:12], first)
        head = self.f.remote_head(WIP)
        self.assertNotEqual(head, earlier)
        # never forced: the earlier run's commit stays in the history
        self.assertEqual(git(self.f.remote, "rev-parse", f"{head}^"), earlier)
        self.assertIn("src/a.go", self.files_of(head))


if __name__ == "__main__":
    unittest.main()
