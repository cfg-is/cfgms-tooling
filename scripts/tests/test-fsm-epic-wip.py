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
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_testlib import git  # noqa: E402
from fsm_epiclib import DONE, EPIC_BODY, EpicRunCase, submit, write  # noqa: E402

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

    def assert_refused(self, ops, env=None):
        self.f.plan({"owner": [[write("src/ok.go", "package src\n")] + ops + [BLOCKED]]})
        self.launch(env=env)
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        self.assertEqual(self.f.remote_head(WIP), "")
        self.assertTrue(self.wip_notes())
        self.assertEqual({n["result"] for n in self.wip_notes()}, {"refused"}, self.wip_notes())
        return self.wip_notes()

    def test_protected_path_is_never_pushed(self):
        # a workflow file on a pushed branch could run with the repository's secrets
        self.assert_refused([write(".github/workflows/x.yml", "on: push\n")])

    def test_github_change_is_refused_even_when_protected_paths_unlock_it(self):
        body = EPIC_BODY + "- `.github/workflows/x.yml`\n"
        self.f.add_issue(900, "Epic: hello", body)
        self.f.approve_protected(900, body)
        st = self.f.gh()
        st["issues"]["900"]["labels"] = ["internal"]
        self.f.gh(st)
        notes = self.assert_refused([write(".github/workflows/x.yml", "on: push\n")])
        self.assertEqual(notes[0]["github"], [".github/workflows/x.yml"], notes)
        unlocked = [r for r in self.recs("note") if "protected_paths_unapproved" in r]
        self.assertEqual(unlocked, [])                   # the section was approved

    def test_secret_is_never_pushed(self):
        self.assert_refused([write("src/key.go", "package src\nconst K = \"{SECRET}\"\n")])

    def test_private_copy_is_never_pushed(self):
        self.assert_refused([{"op": "copy_private", "from": "canon", "name": "principles.md",
                              "path": "docs/p.md"}])

    def test_credential_like_file_name_is_never_pushed(self):
        notes = self.assert_refused([write("src/id_rsa", "not a key\n")])
        self.assertIn("src/id_rsa", notes[0]["violations"])

    def test_symlink_that_leaves_the_repository_is_never_pushed(self):
        notes = self.assert_refused([{"op": "symlink", "path": "src/l", "target": "/etc/passwd"}])
        self.assertIn("src/l", notes[0]["violations"])

    def test_changed_bytes_cap_refuses_the_push(self):
        self.assert_refused([write("src/big.go", "x" * 400)],
                            env={"CFGMS_FSM_MAX_CHANGED_BYTES": "200"})

    def test_too_large_workspace_refuses_the_push(self):
        notes = self.assert_refused([], env={"CFGMS_FSM_SNAPSHOT_MAX_FILES": "3"})
        self.assertIn("more than 3 files", notes[0]["error"])

    def test_oversize_file_is_left_out_and_the_rest_is_pushed(self):
        self.f.plan({"owner": [[write("src/ok.go", "package src\n"),
                                {"op": "bytes", "path": "src/big.bin", "size": 4000}, BLOCKED]]})
        self.launch(env={"CFGMS_FSM_SNAPSHOT_MAX_FILE_BYTES": "2000"})
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        head = self.f.remote_head(WIP)
        self.assertTrue(head, self.wip_notes())
        self.assertIn("src/ok.go", self.files_of(head))
        self.assertNotIn("src/big.bin", self.files_of(head))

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

    def test_report_keeps_the_wip_branches(self):
        """REPORT is not the epic's close: an INCOMPLETE audit can send a
        follow-up run, which needs the branches."""
        self.f.commit_on(WIP, {"src/old.go": "package src\n// old\n"})
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n// hello\n"), submit(1)],
            [DONE],
        ]})
        self.launch()
        pr = self.wait_pr(1)
        self.wait_for("a WIP push", lambda: any(
            n["result"] == "pushed" for n in self.wip_notes()))
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.f.path_states(self.run_dir.name)[-1][-1], "REPORT")
        self.assertTrue(self.f.remote_head(WIP))
        self.assertTrue(self.f.remote_head(f"{WIP}-{self.run_dir.name}"))

    def test_a_failed_run_keeps_its_wip_branch(self):
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        self.assertTrue(self.f.remote_head(WIP))
        self.assertFalse([r for r in self.recs("note") if "wip_deleted" in r])

    def test_a_retry_never_hides_an_earlier_runs_work(self):
        """Run 1 left src/old.go on the shared branch and crashed; this run
        does not fetch it and writes only src/a.go. The shared tip keeps
        old.go, this run pushes to a branch of its own, and a third run is
        told of both."""
        earlier = self.f.commit_on(WIP, {"src/old.go": "package src\n// old\n"},
                                   message="WIP of an earlier run")
        self.f.plan({"owner": [[write("src/a.go", "package src\n// a\n")],
                               [write("src/b.go", "package src\n// b\n"), BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        first = self.turns()[0]["text"]
        self.assertIn(WIP, first)
        self.assertIn(earlier[:12], first)
        # the shared tip is untouched: old.go survives
        self.assertEqual(self.f.remote_head(WIP), earlier)
        self.assertIn("src/old.go", self.files_of(earlier))
        own = f"{WIP}-{self.run_dir.name}"
        head = self.f.remote_head(own)
        self.assertTrue(head, self.wip_notes())
        self.assertIn("src/a.go", self.files_of(head))
        self.assertIn("src/b.go", self.files_of(head))   # turn 2 stays on the run's branch
        pushed = [n for n in self.wip_notes() if n["result"] == "pushed"]
        self.assertEqual([n["branch"] for n in pushed], [own, own])
        self.assertEqual(pushed[0]["kept_files"], ["src/old.go"])
        # never forced: the earlier commit is in the run branch's history
        self.assertEqual(git(self.f.remote, "rev-parse", f"{pushed[0]['sha']}^"), earlier)

        # a third run is told of both branches
        self.tearDown()
        first_run = self.run_dir.name
        before = len(self.turns())
        shutil.rmtree(self.run_dir)
        self.f.plan({"owner": [[BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        self.assertNotEqual(self.run_dir.name, first_run)
        found = [r["wip_found"] for r in self.recs("note") if "wip_found" in r]
        self.assertEqual([[h["branch"] for h in f] for f in found], [[WIP, own]], found)
        texts = [t["text"] for t in self.turns()[before:]]
        self.assertTrue(any(WIP in x and own in x for x in texts), texts)

    def assert_kept(self, files, ops, kept):
        """An earlier run's tip (`files` on the base) is kept when this run's
        workspace, changed by `ops`, does not carry it; the run pushes to a
        branch of its own."""
        earlier = self.f.commit_on(WIP, files, message="WIP of an earlier run")
        self.f.plan({"owner": [ops + [BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        self.assertEqual(self.f.remote_head(WIP), earlier)
        pushed = [n for n in self.wip_notes() if n["result"] == "pushed"]
        self.assertEqual([n["branch"] for n in pushed], [f"{WIP}-{self.run_dir.name}"],
                         self.wip_notes())
        self.assertEqual(pushed[0]["kept_files"], kept)
        return earlier

    def test_an_earlier_edit_of_an_existing_file_is_kept(self):
        earlier = self.assert_kept({"src/util.go": self.UTIL1},
                                   [write("src/a.go", "package src\n")], ["src/util.go"])
        self.assertIn("develop moved", self.f.remote_show(earlier, "src/util.go"))

    def test_an_earlier_delete_of_an_existing_file_is_kept(self):
        s = self.f.seed
        git(s, "fetch", "-q", "origin")
        git(s, "checkout", "-q", "-B", WIP, "origin/develop")
        git(s, "rm", "-q", "src/app.go")
        git(s, "commit", "-qm", "WIP of an earlier run")
        git(s, "push", "-q", "origin", f"{WIP}:{WIP}")
        earlier = git(s, "rev-parse", "HEAD")
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        self.assertEqual(self.f.remote_head(WIP), earlier)
        pushed = [n for n in self.wip_notes() if n["result"] == "pushed"]
        self.assertEqual([(n["branch"], n["kept_files"]) for n in pushed],
                         [(f"{WIP}-{self.run_dir.name}", ["src/app.go"])], self.wip_notes())

    def test_this_runs_own_change_to_the_same_file_is_no_loss(self):
        """The earlier run edited src/util.go; this run edits it in its own
        way. That is this run's work: the shared branch moves on."""
        earlier = self.f.commit_on(WIP, {"src/util.go": self.UTIL1})
        self.f.plan({"owner": [[write("src/util.go", self.U_MINE), BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        head = self.f.remote_head(WIP)
        self.assertEqual(git(self.f.remote, "rev-parse", f"{head}^"), earlier)
        pushed = [n for n in self.wip_notes() if n["result"] == "pushed"]
        self.assertEqual([n["branch"] for n in pushed], [WIP], self.wip_notes())

    def test_a_moved_base_is_not_an_earlier_runs_work(self):
        """Run 1 added src/old.go on the old base; the base then changed
        src/util.go. Run 2, on the new base, carries old.go: the base's own
        change is no loss, and the shared branch moves on."""
        earlier = self.f.commit_on(WIP, {"src/old.go": "package src\n// old\n"},
                                   message="WIP of an earlier run")
        self.f.commit_on("develop", {"src/util.go": self.UTIL1}, message="base moved")
        self.f.plan({"owner": [[write("src/old.go", "package src\n// old\n"),
                                write("src/a.go", "package src\n"), BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        pushed = [n for n in self.wip_notes() if n["result"] == "pushed"]
        self.assertEqual([n["branch"] for n in pushed], [WIP], self.wip_notes())
        self.assertNotIn("kept_files", pushed[0])
        head = self.f.remote_head(WIP)
        self.assertEqual(git(self.f.remote, "rev-parse", f"{head}^"), earlier)
        self.assertIn("develop moved", self.f.remote_show(head, "src/util.go"))
        self.assertEqual(self.f.remote_head(f"{WIP}-{self.run_dir.name}"), "")

    def test_an_earlier_edit_of_a_file_the_base_changed_too_is_kept(self):
        """Run 1 edited src/util.go; the base then changed src/util.go as
        well. Run 2, on the new base, does not touch it: its tree has the new
        base's util.go, and run 1's edit would be hidden. It is kept."""
        mine = "package src\n\n// run 1\nfunc U() int {\n\treturn 9\n}\n"
        earlier = self.f.commit_on(WIP, {"src/util.go": mine}, message="WIP of an earlier run")
        self.f.commit_on("develop", {"src/util.go": self.UTIL1}, message="base moved")
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked
        self.assertEqual(self.f.remote_head(WIP), earlier)
        pushed = [n for n in self.wip_notes() if n["result"] == "pushed"]
        self.assertEqual([(n["branch"], n["kept_files"]) for n in pushed],
                         [(f"{WIP}-{self.run_dir.name}", ["src/util.go"])], self.wip_notes())

    def test_wip_branch_names(self):
        rid = "epic-900-20261220T131346Z-8eaf1c"
        self.assertTrue(epic.is_wip_branch(900, WIP))
        self.assertTrue(epic.is_wip_branch(900, epic.run_wip_branch(900, rid)))
        for name in (f"{WIP}-notes", f"{WIP}-epic-900-old", f"{WIP}-epic-901-20261220T131346Z-8eaf1c",
                     f"{WIP}-{rid}x", f"{WIP}/x", "feature/epic-9000-wip", "feature/epic-90-wip"):
            self.assertFalse(epic.is_wip_branch(900, name), name)

    def test_this_runs_own_tip_is_replaced_by_its_next_turn(self):
        """A file the owner removes in a later turn of the same run does not
        move the run to a branch of its own: the shared tip is its own."""
        self.f.plan({"owner": [[write("src/a.go", "package src\n// a\n")],
                               [{"op": "delete", "path": "src/a.go"},
                                write("src/b.go", "package src\n// b\n"), BLOCKED]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        pushed = [n for n in self.wip_notes() if n["result"] == "pushed"]
        self.assertEqual([n["branch"] for n in pushed], [WIP, WIP])
        self.assertEqual(self.files_of(self.f.remote_head(WIP)).count("src/a.go"), 0)


if __name__ == "__main__":
    unittest.main()
