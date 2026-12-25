#!/usr/bin/env python3
"""
Tests: one `epic` run from launch to its end state (scripts/fsm/epic.py).

The supervisor runs as its real program (`supervisor.py run epic <N>`) against
a real git repository and bare remote. The container runtime, GitHub and the
board are the fakes in scripts/tests/fsm_fakes. The fake owner turn runs the
real `slice-submit` command, so each test covers the whole path of a slice:
request, snapshot, answer, validator, sync, push, pull request, merge, event.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic.py
"""
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_testlib import ITEM, CLAUDE_TOKEN, GH_TOKEN, TOOLING, git  # noqa: E402,F401
from fsm_epiclib import EpicCase, EpicRunCase, DONE, EPIC_BODY, PRIVATE, submit, write  # noqa: E402,F401
import fsm_epiclib  # noqa: E402

import epic  # noqa: E402,F401
import owner as O  # noqa: E402,F401
import snapshot  # noqa: E402
import supervisor  # noqa: E402
import workflow_pins  # noqa: E402
import workkey  # noqa: E402

#: The refusal of a new workflow file: no unlock lets a run add one.
NEW_WORKFLOW = workflow_pins.violation_reason(["a new CI file"])

#: A story-shaped issue (create-story, create-fix-issue, a pin issue): its
#: files are under Files In Scope, and it has no Protected Paths section.
#: Files In Scope unlocks only the root dependency manifests: `Makefile` and
#: `.claude/settings.json` listed here stay refused.
STORY_BODY = """## Summary
Bump a dependency pin.

## Files In Scope
- `go.mod`
- `go.sum`
- `src/a.go`
- `Makefile`
- `.claude/settings.json`
"""

#: Protected paths that are not dependency manifests: Files In Scope never
#: unlocks them; only `## Protected Paths` does.
RULE_PATHS = (".claude/settings.json", ".claude/agents/owner.md", ".claude/hooks/x.sh",
              ".github/workflows/ci.yml", "Makefile", "scripts/complexity/manifest.json")
#: The root dependency manifests: Files In Scope unlocks exactly these.
MANIFESTS = ("go.mod", "go.sum", "web/package.json", "web/package-lock.json")


def _section(name, paths):
    return f"## {name}\n" + "".join(f"- `{p}`\n" for p in paths)


def approved_allowlist(tooling_root, body, extra_protected=()):
    """epic.protected_allowlist for issue 900 after a person approved the
    body's `## Protected Paths` section (a record in a temp directory)."""
    import tempfile
    import protected_approval as PA
    d = tempfile.mkdtemp(prefix="pp-approval-")
    try:
        pf = supervisor._load_preflight(str(tooling_root))
        sec = PA.section_text(body, pf)
        paths = pf.extract_scope_paths(sec) if sec is not None else []
        if paths:
            PA.write_record(900, "t", body, pf, paths, os.path.join(d, "a"), repo=supervisor.REPO)
        return epic.protected_allowlist(str(tooling_root), body, extra_protected=extra_protected,
                                        issue=900, title="t", approval_dir=os.path.join(d, "a"))
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def _added(path):
    return snapshot.Entry("000000", "100644", "0" * 40, "3" * 40, "A", path)


class TestEpicRun(EpicRunCase):
    def test_a_marked_subject_is_refused_before_the_branch_is_pushed(self):
        # The private-security-draft marker in a text for GitHub: refused at
        # PUBLISH before the push, not by GhCLI after it (where it would be
        # read as a network failure and tried again).
        mark = "<!-- private-security-draft -->"
        self.f.plan({"owner": [
            [write("src/m.go", "package src\n\nfunc M() int { return 1 }\n"),
             submit(1, subject="src: add M " + mark, claim="Adds M.\n")],
            # woken by the refusal: a new round with a plain subject
            [write("src/m.go", "package src\n\nfunc M() int { return 2 }\n"),
             submit(1, subject="src: add M", claim="Adds M.\n")],
            [DONE],
        ]})
        self.launch()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        refused = [r for r in self.recs("slice_transition")
                   if r["slice"] == 1 and r.get("reason") == "public_text_refused"]
        self.assertEqual([(r["frm"], r["info"]) for r in refused], [("PUBLISH", {"kinds": ["marker"]})])
        self.assertEqual(refused[0]["ctx"]["published"], False)
        self.assertNotIn(mark, pr["body"])
        self.assertEqual(pr["title"], "src: add M (Issue #900)")   # the round that opened it
        for r in self.f.records("gh"):
            self.assertNotIn(mark, json.dumps(r))

    def test_one_slice_from_submit_to_merge_then_report(self):
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n\nfunc Hello() string { return \"hello\" }\n"),
             submit(1, subject="src: say hello", claim="Adds Hello().\n"),
             {"op": "memory", "name": "state.md", "content": "slice 1 submitted\n"}],
            [DONE],
        ]})
        self.launch()
        pr = self.wait_pr(1)
        base = self.f.remote_head("develop")
        head = self.f.remote_head("feature/epic-900-slice-1")
        self.assertEqual(self.changed(head), ["src/hello.go"])
        merged = self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

        # the pull request: one commit on develop, the claim, no closing keyword
        self.assertEqual(pr["title"], "src: say hello (Issue #900)")
        self.assertIn("Adds Hello().", pr["body"])
        self.assertIn("Part of epic #900 (slice 1).", pr["body"])
        self.assertNotIn("Fixes #", pr["body"])
        self.assertEqual(git(self.f.remote, "rev-parse", f"{head}^"), base)
        v = [r for r in self.recs("slice_validated")]
        self.assertEqual([(r["slice"], r["round"], r["cache_hit"]) for r in v],
                         [(1, 1, False)])      # SYNC (up to date), then one VALIDATE
        self.assertEqual(self.f.remote_tree(head), v[-1]["tree"])
        self.assertEqual(self.f.records("docker-validate")[0]["validated_tree"], v[0]["tree"])
        # a Go change: the validator runs the Go race groups
        self.assertEqual([r["skip_go_race"] for r in self.recs("validate_start")], [False])
        self.assertNotIn("CFGMS_VALIDATOR_SKIP_GO_RACE=1", self.f.records("docker-validate")[0]["env"])
        # the validator status on the slice head, posted once (publish step `status`)
        self.assertEqual([(s["sha"], s["state"], s["context"]) for s in self.f.gh().get("statuses", [])],
                         [(head, "success", "validator")])
        st = [r for r in self.recs("publish_step") if r["step"] == "status"]
        self.assertEqual([(r["sha"], r["scope"]) for r in st], [(head, "s1r1")])

        # the owner: two turns; the second one carries the merge event
        t = self.turns()
        self.assertEqual([x["turn"] for x in t], [1, 2])
        self.assertEqual(t[0]["text"], "")
        self.assertIn(f"slice 1: MERGED (merged as {merged})", t[1]["text"])
        self.assertTrue(t[0]["has_git"])
        self.assertEqual([s["exit"] for s in self.submits()], [0])
        self.assertIn("snapshot taken", self.submits()[0]["output"])
        self.assertEqual((self.memory / "state.md").read_text(), "slice 1 submitted\n")

        # the run: phases, result file, container gone, no GitHub credential near a container
        self.assertEqual(self.f.path_states(self.run_dir.name),
                         [("PREPARE", "gates_ok", "OWNER"), ("OWNER", "done", "REPORT")])
        # the board: In Progress when the owner starts; REPORT writes nothing
        # (the epic audit sets Done or Blocked)
        self.assertEqual(self.board_writes(), ["In Progress"])
        self.assertEqual([(r["board_status"], r["ok"]) for r in self.recs("note") if "board_status" in r],
                         [("In Progress", True)])
        res = json.loads((self.run_dir / "epic-result.json").read_text())
        self.assertEqual((res["final_state"], res["turns"], [s["state"] for s in res["slices"]]),
                         ("REPORT", 2, ["MERGED"]))
        start = self.f.records("docker-owner-start")
        self.assertEqual(len(start), 1)
        self.assertEqual(start[0]["mounts"]["/canon"], str(self.canon))
        self.assertIn("CLAUDE_CODE_SUBAGENT_MODEL=sonnet", start[0]["env"])
        calls = self.f.records("docker")
        self.assertTrue(all(not c["gh_env"] for c in calls))
        self.assertFalse(any(GH_TOKEN in " ".join(c["argv"]) or CLAUDE_TOKEN in " ".join(c["argv"])
                             for c in calls))
        self.assertTrue(any(c["argv"][:2] == ["rm", "-f"] and c["argv"][-1] == "cfg-owner-900"
                            for c in calls[-6:]))
        self.assertEqual(self.status(1)["state"], "MERGED")
        self.assertEqual((self.run_dir / "owner-done.md").read_text().strip(),
                         "Every criterion is delivered.")
        self.assertNotIn(PRIVATE[:30], self.f.remote_all_text())

    def test_a_slice_with_no_go_change_asks_the_validator_to_skip_the_go_race_groups(self):
        self.f.plan({"owner": [
            [write("web/src/hello.ts", "export const hello = 1;\n"), submit(1, subject="web: say hello")],
            [DONE],
        ]})
        self.launch()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual([r["skip_go_race"] for r in self.recs("validate_start")], [True])
        self.assertIn("CFGMS_VALIDATOR_SKIP_GO_RACE=1", self.f.records("docker-validate")[0]["env"])

    #: make's log when a go test binary was OOM-killed: no --- FAIL line
    OOM_LOG = ("signal: killed\nFAIL\tgithub.com/x/api\t40.1s\n"
               "make[1]: *** [Makefile:613: test-go-group-rest] Error 1\n")

    def test_an_oom_kill_gets_one_free_retry_on_the_same_head(self):
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n"), submit(1)],
            [DONE],
        ], "validate": [2, 0], "validate_logs": [self.OOM_LOG]})
        self.launch()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        v = [(r["verdict"], r.get("infra_kind")) for r in self.recs("validate")]
        self.assertEqual(v, [("infra_error", "killed"), ("pass", "")])
        self.assertEqual(self.status(1)["round"], 1)       # no round charged
        self.assertEqual(len(self.turns()), 2)              # the owner never heard of it

    def test_an_oom_kill_repeated_on_the_same_head_goes_back_to_the_owner(self):
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n"), submit(1)],
            [write("src/hello.go", "package src\n// no leak\n"), submit(1)],
            [DONE],
        ], "validate": [2, 2], "validate_logs": [self.OOM_LOG, self.OOM_LOG]})
        self.launch()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        path = [(r["event"], r["to"]) for r in self.recs("slice_transition")
                if r["slice"] == 1 and r["round"] == 1]
        self.assertIn(("infra_error", "VALIDATE"), path)
        self.assertEqual(path[-1], ("fail", "REJECTED"))
        t = self.turns()
        self.assertIn("slice 1 round 1: REJECTED: the validator failed.", t[1]["text"])
        log = (self.run_dir / "context" / "slices" / "1" / "validate.log").read_text()
        self.assertIn("OOM/timeout repeated on the same head; likely the candidate", log)
        self.assertIn("signal: killed", log)
        self.assertEqual(self.status(1)["round"], 2)        # the owner's new round
        self.assertEqual(self.status(1)["state"], "MERGED")

    def test_an_oom_kill_then_a_docker_error_on_the_same_head_still_ends_the_run(self):
        # only two kills in a row go back to the owner; a docker error on the
        # retry keeps today's behaviour
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n"), submit(1)],
            [DONE],
        ], "validate": [2, 125], "validate_logs": [self.OOM_LOG]})
        self.launch()
        rc, out = self.finish()
        self.assertNotEqual(rc, 0, out)
        self.assertEqual([(r["verdict"], r.get("infra_kind")) for r in self.recs("validate")],
                         [("infra_error", "killed"), ("infra_error", "docker")])
        self.assertEqual(self.status(1)["state"], "FAILED")

    def test_a_docker_error_repeated_on_the_same_head_still_ends_the_run(self):
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n"), submit(1)],
            [DONE],
        ], "validate": [125, 125]})
        self.launch()
        rc, out = self.finish()
        self.assertNotEqual(rc, 0, out)
        self.assertEqual([(r["verdict"], r.get("infra_kind")) for r in self.recs("validate")],
                         [("infra_error", "docker"), ("infra_error", "docker")])
        self.assertEqual(self.status(1)["state"], "FAILED")

    def test_failed_validation_goes_back_to_the_owner_who_repairs_it(self):
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n// FAIL_VALIDATION\n"), submit(1)],
            [write("src/hello.go", "package src\n// repaired\n"), submit(1)],
            [DONE],
        ]})
        self.launch()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        t = self.turns()
        self.assertEqual(len(t), 3)
        self.assertIn("slice 1 round 1: REJECTED: the validator failed. "
                      "Read /fsm/context/slices/1/validate.log.", t[1]["text"])
        log = (self.run_dir / "context" / "slices" / "1" / "validate.log").read_text()
        self.assertIn("FAIL: marker in src/hello.go", log)
        head = self.f.remote_head("feature/epic-900-slice-1")
        self.assertIn("repaired", self.f.remote_show(head, "src/hello.go"))
        # round 1 was never pushed to the slice or the base branch; only the
        # owner's work-in-progress branch (push_wip) keeps the unvalidated tree
        published = git(self.f.remote, "log", "-p", "--format=%B", "refs/heads/develop",
                        "refs/heads/feature/epic-900-slice-1")
        self.assertNotIn("FAIL_VALIDATION", published)
        self.assertIn("FAIL_VALIDATION", git(self.f.remote, "log", "-p", "--format=%B",
                                             "refs/heads/feature/epic-900-wip"))
        self.assertEqual(self.status(1)["round"], 2)
        self.assertEqual(len(self.f.gh()["prs"]), 1)

    def test_develop_moved_before_the_submit_and_the_validator_runs_once_on_the_synced_tree(self):
        # The slice is built on the develop commit of the launch. develop gets
        # a commit of another author before the submit. SYNC comes first: one
        # validator run, on the tree that is published.
        base0 = self.f.remote_head("develop")
        self.f.plan({"owner": [
            [{"op": "wait_flag", "name": "go"},
             write("src/b.go", "package src\n// b\n"), submit(1, base=base0)],
            [DONE],
        ]})
        dev = self.develop_moves_before_turn_1()
        pr = self.wait_pr(1)
        head = self.f.remote_head("feature/epic-900-slice-1")
        self.assertEqual(git(self.f.remote, "rev-parse", f"{head}^"), dev)
        self.assertEqual(self.changed(head), ["src/b.go"])
        path = [(r["event"], r["to"]) for r in self.recs("slice_transition")
                if r["slice"] == 1 and r["round"] == 1]
        self.assertEqual(path, [("submitted", "SNAPSHOT"), ("ok", "SYNC"), ("rebased", "VALIDATE"),
                                ("pass", "PUBLISH"), ("published", "LANDING")])
        v = [r for r in self.recs("slice_validated") if r["slice"] == 1]
        self.assertEqual([(r["cache_hit"], r["base"], r["tree"]) for r in v],
                         [(False, dev, self.f.remote_tree(head))])
        self.assertEqual(len(self.recs("validate_start")), 1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_the_synced_tree_submitted_again_after_a_merge_of_develop_uses_no_round(self):
        # SYNC moved slice 1 onto the new develop commit and it is published.
        # The owner merges develop: the workspace is the published tree.
        base0 = self.f.remote_head("develop")
        self.f.plan({"owner": [
            [{"op": "wait_flag", "name": "go"},
             write("src/a.go", "package src\n// a\n"), submit(1, base=base0),
             {"op": "wait_pr", "slice": 1}, {"op": "wait_flag", "name": "landed"},
             write("src/new_on_develop.go", "package src\n// new\n"),
             submit(1, expect=1)],                          # base: the develop tip
            [DONE],
        ]})
        self.develop_moves_before_turn_1({"src/new_on_develop.go": "package src\n// new\n"})
        pr = self.wait_pr(1)
        head = self.f.remote_head("feature/epic-900-slice-1")
        self.flag("landed")
        self.wait_for("two submits", lambda: len(self.submits()) == 2)
        self.assertIn("no change since this slice's last snapshot. Round 1 goes on.",
                      self.submits()[1]["output"])
        self.assertEqual((self.status(1)["round"], self.status(1)["rounds_left"]), (1, 2))
        self.assertEqual(self.f.remote_head("feature/epic-900-slice-1"), head)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_a_rejected_slice_on_a_new_develop_commit_with_the_old_tree_gets_a_new_round(self):
        # The validator fails. develop takes a commit and takes it back: a new
        # commit with the tree of the old base. The owner submits again with
        # that commit as the base, as rejected.md says. That is a new round.
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n// FAIL_VALIDATION\n"), submit(1)],
            [{"op": "wait_flag", "name": "back"}, submit(1)],
            [{"op": "out", "name": "blocked.md", "content": "stop\n"}],
        ]})
        base0 = self.f.commit_on("develop", {"docs/first.md": "first\n"})
        self.launch()
        self.wait_state(1, "REJECTED")
        self.f.commit_on("develop", {"src/util.go": self.UTIL1})
        util0 = subprocess.run(["git", "-C", str(self.f.remote), "show", f"{base0}:src/util.go"],
                               capture_output=True, check=True).stdout.decode()
        back = self.f.commit_on("develop", {"src/util.go": util0}, message="take it back")
        self.assertEqual(self.f.remote_tree(back), self.f.remote_tree(base0))
        self.flag("back")
        self.finish()
        self.assertEqual([s["exit"] for s in self.submits()], [0, 0])
        self.assertIn((2, "submitted", "SNAPSHOT"), self.path_of(1))
        self.assertEqual(len(self.recs("validate_start")), 2)

    def test_a_rejected_slice_gets_a_new_round_when_the_owner_merges_the_new_develop(self):
        # The round was validated on a develop commit and failed. develop
        # moves (it repaired what failed). The same workspace, not merged, is
        # the tree the round used: no round. The owner merges develop: that is
        # another develop commit under the slice, so it is a new round.
        base0 = self.f.remote_head("develop")
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n// FAIL_VALIDATION\n"), submit(1)],
            [{"op": "wait_flag", "name": "moved"},
             submit(1, base=base0, flag_base="tip", expect=1),
             write("src/new_on_develop.go", self.NEW), submit(1)],
            [{"op": "out", "name": "blocked.md", "content": "stop\n"}],
        ]})
        self.launch()
        self.wait_state(1, "REJECTED")
        self.f.commit_on("develop", {"src/new_on_develop.go": self.NEW})
        self.flag("moved")
        self.finish()
        self.assertEqual([s["exit"] for s in self.submits()], [0, 1, 0])
        self.assertIn("Slice 1 stays REJECTED: round 1 used this tree on this develop commit. "
                      "Change the workspace, or merge a newer origin/develop (commit the merge), "
                      "and submit again.", self.submits()[1]["output"])
        self.assertIn((2, "up_to_date", "VALIDATE"), self.path_of(1))
        self.assertEqual(len(self.recs("validate_start")), 2)

    def test_a_round_with_no_snapshot_does_not_make_the_next_submit_a_repeat(self):
        # Round 1 is published. Round 2 is refused at the snapshot (a
        # protected path). The owner takes the file out: the workspace is the
        # tree of round 1 again. Round 2 took no snapshot, so this is round 3
        # and not "no change": the slice must not stay REJECTED for ever.
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n// a\n"), submit(1), {"op": "wait_pr", "slice": 1},
             write(".github/workflows/x.yml", "on: push\n"), submit(1, expect=1),
             {"op": "delete", "path": ".github/workflows/x.yml"}, submit(1)],
            [],
            [DONE],
        ]})
        self.launch()
        self.wait_for("three submits", lambda: len(self.submits()) == 3)
        self.assertEqual([s["exit"] for s in self.submits()], [0, 1, 0])
        self.wait_state(1, "LANDING")
        self.assertEqual(self.status(1)["round"], 3)
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_the_same_submit_after_sync_moved_the_slice_uses_no_round(self):
        # develop moved, so SYNC rebased round 1. The validator fails. The same
        # workspace on the same base is "no change": no round, no validator.
        base0 = self.f.remote_head("develop")
        again = submit(1, base=base0, expect=1)
        self.f.plan({"owner": [
            [{"op": "wait_flag", "name": "go"},
             write("src/a.go", "package src\n// FAIL_VALIDATION\n"), submit(1, base=base0)],
            [again, again],
            [{"op": "out", "name": "blocked.md", "content": "stop\n"}],
        ]})
        self.develop_moves_before_turn_1()
        self.finish()
        self.assertEqual(self.path_of(1), [(1, "submitted", "SNAPSHOT"), (1, "ok", "SYNC"),
                                           (1, "rebased", "VALIDATE"), (1, "fail", "REJECTED")])
        out = [s["output"] for s in self.submits()]
        self.assertEqual(len(out), 3)
        for text in out[1:]:
            self.assertIn("no change since this slice's last snapshot", text)
        self.assertEqual(self.status(1)["rounds_left"], 2)
        self.assertEqual(len(self.recs("validate_start")), 1)

    def test_a_conflict_with_develop_is_found_before_the_validator_runs(self):
        base0 = self.f.remote_head("develop")
        self.f.plan({"owner": [
            [{"op": "wait_flag", "name": "go"},
             write("src/util.go", "package src\n\nfunc U() int {\n\treturn 7\n}\n"),
             submit(1, base=base0)],
            [{"op": "out", "name": "blocked.md", "content": "stop\n"}],
        ]})
        self.develop_moves_before_turn_1()
        self.finish()
        self.assertEqual(self.path_of(1), [(1, "submitted", "SNAPSHOT"), (1, "ok", "SYNC"),
                                           (1, "conflict", "REJECTED")])
        self.assertEqual(self.recs("validate_start"), [])
        rejected = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("src/util.go", rejected)
        self.assertIn("slice 1 round 1: REJECTED", self.turns()[1]["text"])

    def test_develop_moves_during_the_validation_and_the_slice_is_published_as_validated(self):
        self.f.plan({"owner": [[write("src/a.go", "package src\n// a\n"), submit(1)], [DONE]],
                     "validate_hooks": {"0": [{"path": "README.md", "content": "# moved\n"}]}})
        base0 = self.f.remote_head("develop")
        self.launch()
        pr = self.wait_pr(1)
        head = self.f.remote_head("feature/epic-900-slice-1")
        self.assertNotEqual(self.f.remote_head("develop"), base0)       # develop did move
        self.assertEqual(git(self.f.remote, "rev-parse", f"{head}^"), base0)
        self.assertEqual(self.path_of(1), [(1, "submitted", "SNAPSHOT"), (1, "ok", "SYNC"),
                                           (1, "up_to_date", "VALIDATE"), (1, "pass", "PUBLISH"),
                                           (1, "published", "LANDING")])
        v = self.recs("slice_validated")
        self.assertEqual([(r["cache_hit"], r["tree"]) for r in v], [(False, self.f.remote_tree(head))])
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_a_new_round_of_a_published_slice_is_one_more_commit_on_its_pull_request(self):
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n// v1\n"), submit(1, subject="src: first"),
             {"op": "wait_pr", "slice": 1},
             write("src/a.go", "package src\n// v2\n"), submit(1, subject="src: second round")],
            [DONE],
        ]})
        self.launch()
        self.wait_for("round 2 on the pull request",
                      lambda: len(self.recs("slice_published")) == 2 and self.open_pr(1))
        pub = self.recs("slice_published")
        head = self.f.remote_head("feature/epic-900-slice-1")
        self.assertEqual(head, pub[1]["sha"])
        self.assertEqual(git(self.f.remote, "rev-parse", f"{head}^"), pub[0]["sha"])   # no force push
        self.assertIn("v2", self.f.remote_show(head, "src/a.go"))
        prs = self.f.gh()["prs"]
        self.assertEqual(len(prs), 1)
        self.assertEqual(prs[0]["title"], "src: first (Issue #900)")       # the first subject stays
        # a public run is unchanged: the owner's claim is the body, round 2 leaves it as it is
        self.assertTrue(prs[0]["body"].startswith("Slice 1 delivers its part.\n\n## Validation (supervisor)\n"),
                        prs[0]["body"])
        self.assertTrue(prs[0]["body"].endswith("Part of epic #900 (slice 1).\n"), prs[0]["body"])
        self.assertNotIn("Packages changed", prs[0]["body"])
        self.assertIn("Slice 1 delivers its part.", prs[0]["comments"][0]["body"])
        self.assertFalse([r for r in self.f.records("gh") if "PATCH" in r.get("argv", [])])
        self.assertEqual(len(prs[0]["comments"]), 1)
        self.assertIn("## Slice round 2", prs[0]["comments"][0]["body"])
        self.assertIn("src: second round (Issue #900)",
                      git(self.f.remote, "log", "-1", "--format=%s", head))
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)


class TestRefusals(EpicCase):
    def test_protected_path_is_refused_at_submit_and_an_idle_owner_ends_the_run(self):
        self.f.plan({"owner": [
            [write("Makefile", "all:\n\t@echo owned\n"), write("go.mod", "module example.com/y\n"),
             submit(1, expect=1)],
            [],
        ]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        self.assertIn("REFUSED: the snapshot was refused. Read /fsm/context/slices/1/rejected.md",
                      self.submits()[0]["output"])
        rej = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("`Makefile`", rej)
        self.assertNotIn("go.mod", rej)                     # listed under Protected Paths
        t = self.turns()
        self.assertEqual(len(t), 2)                          # one nudge, then the run ends
        self.assertIn("Nothing is in flight", t[1]["text"])
        self.assertEqual(self.f.path_states(self.run_dir.name)[-1], ("OWNER", "failed", "FAILED"))
        self.assertEqual(self.recs("transition")[-1]["reason"], "owner_idle")
        self.assertEqual(self.f.gh()["prs"], [])
        self.assertEqual(self.f.remote_head("feature/epic-900-slice-1"), "")

    def test_an_approved_workflow_path_changes_only_on_pin_lines(self):
        """An approval record unlocks `.github/workflows/ci.yml` as a whole
        file; the snapshot still refuses every line that is not a pin."""
        wf = ".github/workflows/ci.yml"
        base = ("on: push\nenv:\n  GO_VERSION: '1.27.5'\njobs:\n  t:\n    runs-on: ubuntu-latest\n"
                "    steps:\n      - uses: actions/checkout@v4\n")
        self.f.commit_on("develop", {wf: base})
        body = f"## Goal\nBump the Go pin.\n\n## Protected Paths\n- `{wf}` -- pin bump\n"
        self.f.add_issue(900, "ci: bump the Go pin", body)
        self.f.approve_protected(900, body)
        st = self.f.gh()
        st["issues"]["900"]["labels"] = ["internal"]
        # the tag the owner names resolves, through the supervisor's gh, to
        # another commit than the SHA it pins (a commit only in a fork)
        tag_sha, fork = "b" * 40, "e" * 40
        st["git_tags"] = {"repos/actions/checkout/git/ref/tags/v4.2.0": {
            "ref": "refs/tags/v4.2.0", "object": {"type": "commit", "sha": tag_sha}}}
        self.f.gh(st)
        new = (base.replace("1.27.5", "1.27.6")
               .replace("actions/checkout@v4", f"actions/checkout@{fork} # v4.2.0"))
        self.f.plan({"owner": [
            [write(wf, new.replace("on: push\n", "on: push\nrun-name: x\n")),
             submit(1, expect=1)],
            [],
        ]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        session = json.loads((self.run_dir / "context" / "session.json").read_text())
        self.assertEqual(session["protected_paths"], [wf])            # the record unlocked it
        rej = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn(f"`{wf}`: line 2: 1 added line(s) with no pair; "
                      f"line 9: tag v4.2.0 of actions/checkout is {tag_sha}, not {fork}", rej)
        self.assertIn(workflow_pins.INTERACTIVE, rej)
        self.assertEqual(self.f.gh()["prs"], [])

    def test_files_in_scope_of_a_story_shaped_issue_allows_its_protected_paths(self):
        """Owner run epic-6512 (a pin issue) was refused for go.mod and go.sum,
        which its body listed under Files In Scope, not Protected Paths."""
        self.f.add_issue(900, "deps: bump a pin", STORY_BODY)
        st = self.f.gh()
        st["issues"]["900"]["labels"] = ["internal"]
        self.f.gh(st)
        self.f.plan({"owner": [
            [write("go.mod", "module example.com/y\n"), write("go.sum", "example.com/z v1 h1:x\n"),
             write("Makefile", "all:\n\t@echo owned\n"),
             write(".claude/settings.json", "{}\n"), submit(1, expect=1)],
            [],
        ]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        # only the protected paths the run unlocked: not src/a.go (not
        # protected), not Makefile or .claude/settings.json (listed, but Files
        # In Scope unlocks only the dependency manifests)
        session = json.loads((self.run_dir / "context" / "session.json").read_text())
        self.assertEqual(session["protected_paths"], ["go.mod", "go.sum"])
        rej = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("`Makefile`: " + epic.PROTECTED_REASON, rej)
        self.assertIn("`.claude/settings.json`: " + epic.PROTECTED_REASON, rej)
        self.assertNotIn("go.mod", rej)                             # a manifest: allowed
        self.assertNotIn("go.sum", rej)

    def test_a_pin_slice_listed_in_files_in_scope_is_published(self):
        self.f.add_issue(900, "deps: bump a pin", STORY_BODY)
        st = self.f.gh()
        st["issues"]["900"]["labels"] = ["internal"]
        self.f.gh(st)
        self.f.plan({"owner": [
            [write("go.mod", "module example.com/y\n"), write("go.sum", "example.com/z v1 h1:x\n"),
             submit(1)],
            [DONE],
        ]})
        self.launch()
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        head = self.recs("slice_published")[-1]["sha"]
        self.assertIn("example.com/y", self.f.remote_show(head, "go.mod"))
        self.assertIn("h1:x", self.f.remote_show(head, "go.sum"))

    def test_a_refused_login_ends_the_run_after_one_turn(self):
        self.f.plan({"owner": [[], []], "owner_login_refused": [0]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(self.turns()), 1)               # no second turn
        self.assertEqual(self.recs("transition")[-1]["reason"], "claude_login_failed")
        end = self.recs("owner_turn_end")
        self.assertEqual([(r["ok"], r["login_failed"]) for r in end], [(False, True)])
        self.assertIn("Claude Code refused the login",
                      (self.run_dir / "logs" / "supervisor.log").read_text())
        self.assertEqual(json.loads((self.run_dir / "epic-result.json").read_text())["reason"],
                         "claude_login_failed")

    def test_a_failed_turn_with_no_login_error_gets_its_second_turn(self):
        # the same exit code, another last line: the two-failed-turns rule
        self.f.plan({"owner": [[{"op": "exit", "code": 1}], [{"op": "exit", "code": 1}]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(self.turns()), 2)
        self.assertEqual(self.recs("transition")[-1]["reason"], "owner_turn_failed")
        self.assertEqual([r["login_failed"] for r in self.recs("owner_turn_end")], [False, False])

    def credentials_file(self):
        d = self.f.home / ".claude"
        d.mkdir(exist_ok=True)
        (d / ".credentials.json").write_text("{}")

    def test_a_token_that_cannot_be_read_refuses_the_launch(self):
        # the token file is there (fixture) and the decrypt gives nothing; the
        # credentials file is there too and is not taken
        self.credentials_file()
        self.f.plan({"owner": [[]]})
        self.launch(env={"FSM_FAKE_CLAUDE_TOKEN": ""})
        rc, out = self.finish()
        self.assertNotEqual(rc, 0, out)
        self.assertIn("FSM_REFUSED:epic-900:claude_token_decrypt_failed", out)
        self.assertIn("cannot read it (decrypt_failed)", out)
        self.assertEqual(self.recs("transition")[-1]["to"], "REFUSED")
        self.assertEqual(self.recs("owner_container"), [])   # no container was started
        self.assertEqual(self.turns(), [])

    def test_a_token_read_that_times_out_is_tried_again_and_then_deferred(self):
        # a token program that cannot be run gives the reason "timeout"
        self.credentials_file()
        self.f.plan({"owner": [[]]})
        self.launch(env={"CFGMS_SYSTEMD_CREDS_BIN": "/nonexistent/systemd-creds",
                         "CFGMS_FSM_EPIC_TOKEN_RETRY_SECS": "0.05"})
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCH_DEFERRED:epic-900:claude_token_timeout", out)
        self.assertEqual(self.recs("owner_container"), [])

    def test_the_credentials_file_is_used_only_when_the_host_says_so_or_has_no_token(self):
        for env in ({"FSM_FAKE_CLAUDE_TOKEN": "", "CFGMS_FSM_ALLOW_CREDENTIALS_FILE": "1"},
                    {"FSM_FAKE_CLAUDE_TOKEN": "", "CFGMS_AGENT_TOKEN_CRED": "/nonexistent/token.cred"}):
            with self.subTest(env=sorted(env)):
                self.setUp()
                self.credentials_file()
                self.f.plan({"owner": [[], []]})
                self.launch(env=env)
                rc, out = self.finish()
                self.assertEqual(rc, 1, out)
                self.assertEqual(self.recs("transition")[-1]["reason"], "owner_idle")
                self.assertEqual([r["ok"] for r in self.recs("owner_container")], [True])
                self.assertTrue(any("using credentials file mount" in (r.get("warning") or "")
                                    for r in self.recs("note")))
                self.tearDown()

    def test_private_text_copied_into_the_workspace_is_refused(self):
        self.f.plan({"owner": [
            [{"op": "copy_private", "from": "canon", "name": "principles.md", "path": "docs/notes.md"},
             {"op": "memory", "name": "plan.md", "content": "A private plan. " * 10},
             {"op": "copy_private", "from": "memory", "name": "plan.md", "path": "docs/plan.md"},
             submit(1, expect=1)],
            [{"op": "out", "name": "blocked.md", "content": "I cannot continue.\n"}],
        ]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        rej = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("`docs/notes.md`: the content is the same as a file in /canon or /memory", rej)
        self.assertIn("`docs/plan.md`", rej)
        self.assertEqual(self.recs("transition")[-1]["reason"], "owner_blocked")
        # the board: a run that ends FAILED after the gates sets Blocked, and
        # posts nothing on the issue
        self.assertEqual(self.board_writes(), ["In Progress", "Blocked"])
        # The fake gh logs one record for each call: {"tool": "gh", "argv": [...]}.
        # A post is `gh issue|pr comment ...` or a `gh api .../comments` with a field.
        gh_calls = self.f.records("gh")
        self.assertTrue(gh_calls, "the fake gh log is empty: the check below would prove nothing")
        writes = ("-f", "-F", "--field", "--raw-field", "--input", "-X", "--method")
        posts = [r["argv"] for r in gh_calls
                 if r["argv"][1:2] == ["comment"]
                 or (r["argv"][:1] == ["api"] and any(a.endswith("/comments") for a in r["argv"])
                     and any(a in writes for a in r["argv"]))]
        self.assertEqual(posts, [])
        self.assertNotIn(PRIVATE[:30], self.f.remote_all_text())
        self.assertEqual((self.run_dir / "owner-blocked.md").read_text().strip(), "I cannot continue.")

    def test_private_text_in_the_claim_or_with_other_line_ends_is_refused(self):
        note = "".join(f"private line {i} of a canon note\r\n" for i in range(6))
        (self.canon / "crlf.md").write_bytes(note.encode())
        self.f.plan({"owner": [
            [{"op": "copy_private", "from": "canon", "name": "crlf.md", "path": "docs/crlf.md"},
             submit(1, expect=1),
             {"op": "delete", "path": "docs/crlf.md"},
             write("src/a.go", "package src\n"),
             submit(2, claim="What I did:\n\n" + PRIVATE + "\n", expect=1),
             write("src/a.go", "package src\n// {SECRET}\n"), submit(3, expect=1)],
            [{"op": "out", "name": "blocked.md", "content": "stop\n"}],
        ]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        rej = [(self.run_dir / "context" / "slices" / str(n) / "rejected.md").read_text() for n in (1, 2, 3)]
        self.assertIn("`docs/crlf.md`: the content is the same as a file in /canon or /memory", rej[0])
        self.assertIn("the claim: it holds the content of a file in /canon or /memory", rej[1])
        self.assertIn("- secret:", rej[2])
        everything = self.f.remote_all_text() + self.f.published_texts()
        for private in (PRIVATE[:30], "private line 3 of a canon note", CLAUDE_TOKEN):
            self.assertNotIn(private, everything)
        self.assertEqual(self.f.gh()["prs"], [])

    def test_a_slice_number_whose_branch_is_on_github_is_refused_at_submit(self):
        self.f.commit_on("feature/epic-900-slice-1", {"old.txt": "an earlier run\n"})
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n"), submit(1, expect=1), submit(2)],
            [DONE],
        ]})
        self.launch()
        pr = self.wait_pr(2)
        self.assertIn("is already on GitHub", self.submits()[0]["output"])
        self.assertIsNone(self.status(1).get("state"))            # no round was used
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.f.records("docker-validate")), 1)   # nothing was validated for slice 1

    def test_a_base_that_is_not_on_develop_and_an_unchanged_workspace(self):
        self.f.plan({"owner": [
            # slice-submit reads the base from git, so only a request that
            # was not written by it can name such a base
            [write("src/a.go", "package src\n"),
             {"op": "raw_submit", "slice": 1, "base": "f" * 40},
             submit(1), submit(1, expect=1)],
            [DONE],
        ]})
        self.launch()
        pr = self.wait_pr(1)
        self.assertEqual((self.status(1)["round"], self.status(1)["state"]), (2, "LANDING"))
        # the same submit again is answered while the slice is still
        # LANDING: the merge waits for its answer (a merge first makes the
        # answer "slice 1 is MERGED")
        self.wait_submits(3)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        outs = [s["output"] for s in self.submits()]
        self.assertIn("is not a commit on origin/develop", outs[0])
        self.assertIn("snapshot taken", outs[1])
        self.assertIn("no change since this slice's last snapshot. Round 2 goes on.", outs[2])
        self.assertEqual([r["outcome"] for r in self.recs("submit_request")],
                         ["bad_request", "accepted", "no_change"])

    def test_gates(self):
        self.launch("run", "epic", "900", "--item-id", ITEM, "--canon-dir",
                    str(self.f.root / "nowhere"), "--memory-dir", str(self.memory))
        rc, out = self.finish()
        self.assertEqual(rc, 3, out)
        self.assertIn("FSM_REFUSED:epic-900:no_canon_dir", out)
        self.assertEqual(self.f.records("docker-owner-start"), [])
        self.assertEqual(self.board_writes(), [])       # refused at a gate: the item stays Ready
        # the run index learns that it was not a deferral (preflight owner_attention)
        self.assertEqual([r["refused_deferred"] for r in self.recs("note") if "refused_deferred" in r],
                         [False])

    def launch_with_lease(self, env, how="--lease-handoff"):
        """As po-act.sh starts a run: the lease is handed to it. With
        how="--acquire-lease" the run takes the lease itself."""
        self.launch("run", "epic", "900", "--item-id", ITEM, "--canon-dir", str(self.canon),
                    "--memory-dir", str(self.memory), "--lease-key", "epic-900", how,
                    env=env)

    def script_calls(self):
        """The subcommands of the pipeline-helper.sh and project-queue.sh
        calls the run made (a fake logs each call before it hangs)."""
        return [r["argv"][0] for r in self.f.records()
                if r.get("tool") in ("pipeline-helper", "project-queue") and r.get("argv")]

    def assert_deferred(self, reason):
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"DISPATCH_DEFERRED:epic-900:{reason}", out)
        self.assertEqual(self.f.path_states(self.run_dir.name), [("PREPARE", "gate_refused", "REFUSED")])
        self.assertEqual(self.f.records("docker-owner-start"), [])
        self.assertEqual(self.board_writes(), [])       # deferred: the item stays Ready
        self.assertIn(["lease-release", "epic-900"],
                      [r["argv"] for r in self.f.records("pipeline-helper")])
        self.assertEqual([r["refused_deferred"] for r in self.recs("note") if "refused_deferred" in r],
                         [True])

    def test_transient_causes_before_the_gates_are_deferred_and_release_the_lease(self):
        """A fetch that cannot reach the remote, and a lease or project item
        call that does not answer in time, can work at the next cycle: the
        run is deferred, writes nothing to the board and releases the lease."""
        # 1 s, the least the setting takes: the hung call sleeps 30 s, so a
        # run that ends at once proves the call was stopped
        slow = {"CFGMS_FSM_SCRIPT_TIMEOUT_SECS": "1"}
        cases = [
            # nothing listens on port 1: "Failed to connect to 127.0.0.1 port 1"
            ("base_branch_fetch_failed", {"CFGMS_FSM_REMOTE_URL": "https://127.0.0.1:1/cfgms.git"},
             "--lease-handoff"),
            ("github_timeout", dict(slow, FSM_FAKE_HANG="get-item"), "--lease-handoff"),
            ("github_timeout", dict(slow, FSM_FAKE_HANG="lease-renew"), "--lease-handoff"),
            # the acquire ran out of time: the lease can be ours, so it is released
            ("github_timeout", dict(slow, FSM_FAKE_HANG="lease-acquire"), "--acquire-lease"),
        ]
        for reason, env, how in cases:
            with self.subTest(reason=reason, hang=env.get("FSM_FAKE_HANG")):
                self.setUp()
                t0 = time.time()
                self.launch_with_lease(env, how)
                self.assert_deferred(reason)
                self.assertLess(time.time() - t0, 25)   # the hung call was stopped, not waited for
                if env.get("FSM_FAKE_HANG"):
                    # the run reached the call that hangs: no earlier call
                    # ran out of the short time first
                    self.assertIn(env["FSM_FAKE_HANG"], self.script_calls())
                self.tearDown()

    def test_a_lease_that_another_host_holds_is_not_released(self):
        """--acquire-lease and the lease is held: deferred lease_held, and
        the run does not release the lease of the other holder."""
        self.launch_with_lease({"FSM_FAKE_ACQUIRE": "held"}, how="--acquire-lease")
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCH_DEFERRED:epic-900:lease_held", out)
        argv = [r["argv"] for r in self.f.records("pipeline-helper")]
        self.assertIn(["lease-acquire", "epic-900"], [a[:2] for a in argv])
        self.assertNotIn("lease-release", [a[0] for a in argv])

    def test_a_lease_status_that_does_not_answer_is_deferred_and_the_run_ends(self):
        """The lease cannot be read, also not at the end: the run is deferred
        and ends; the lease is not released (it ends at its TTL)."""
        t0 = time.time()
        self.launch_with_lease({"FSM_FAKE_HANG": "lease-status", "CFGMS_FSM_SCRIPT_TIMEOUT_SECS": "1"})
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCH_DEFERRED:epic-900:github_timeout", out)
        self.assertLess(time.time() - t0, 25)
        self.assertIn("lease-status", self.script_calls())     # the hung call was reached
        self.assertEqual(self.board_writes(), [])
        self.assertIn("timeout", [r.get("lease_not_released") for r in self.recs("note")])
        self.assertNotIn(["lease-release", "epic-900"],
                         [r["argv"] for r in self.f.records("pipeline-helper")])
        self.assertEqual(len(self.recs("terminal_done")), 1)

    def test_a_base_branch_that_the_remote_lacks_is_refused_not_deferred(self):
        self.launch_with_lease({"CFGMS_FSM_BASE_BRANCH": "no-such-branch"})
        rc, out = self.finish()
        self.assertEqual(rc, 3, out)
        self.assertIn("FSM_REFUSED:epic-900:base_branch_missing", out)
        self.assertEqual(self.board_writes(), [])

    def test_a_fetch_error_that_is_not_the_network_is_a_failure(self):
        """A repository that is not there (or a login that fails) does not
        come back at the next cycle: FAILED(prepare_error), Blocked."""
        self.launch_with_lease({"CFGMS_FSM_REMOTE_URL": str(self.f.root / "no-remote.git")})
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.recs("transition")[-1]["reason"], "prepare_error")
        self.assertEqual(self.board_writes(), ["Blocked"])

    def test_a_failure_before_the_gates_sets_blocked(self):
        """FAILED(prepare_error) sets the item Blocked: at Ready, the next
        cycle would start the same run again, each cycle."""
        self.f.board_item.write_text("[1]")             # not an item: an error in PREPARE
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.f.path_states(self.run_dir.name), [("PREPARE", "error", "FAILED")])
        self.assertEqual(self.recs("transition")[-1]["reason"], "prepare_error")
        self.assertTrue(any("AttributeError" in (r.get("error") or "") for r in self.recs("note")))
        self.assertEqual(self.f.records("docker-owner-start"), [])
        self.assertEqual(self.board_writes(), ["Blocked"])

    def test_an_in_progress_write_that_fails_defers_the_run(self):
        """An item that stays Ready would get a second owner later: the write
        is the last gate. No owner, the lease is released, nothing else is
        written."""
        self.launch_with_lease({"FSM_FAKE_PQ_UPDATE_FAIL": "In Progress"})
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCH_DEFERRED:epic-900:board_write_failed", out)
        self.assertEqual(self.f.path_states(self.run_dir.name), [("PREPARE", "gate_refused", "REFUSED")])
        self.assertEqual(self.f.records("docker-owner-start"), [])
        self.assertEqual(self.board_writes(), ["In Progress"])           # the one try, which failed
        self.assertEqual([(r["board_status"], r["ok"]) for r in self.recs("note") if "board_status" in r],
                         [("In Progress", False)])
        self.assertIn(["lease-release", "epic-900"], [r["argv"] for r in self.f.records("pipeline-helper")])
        self.assertEqual([r.get("error") for r in self.recs("note") if "board_status" in r],
                         ["update-field exited 1: GraphQL: API rate limit already exceeded for user ID 1."])
        log = (self.run_dir / "logs" / "supervisor.log").read_text()
        self.assertIn("set it by hand (update-field exited 1: GraphQL: API rate limit already exceeded", log)

    # --- the `epic` label gate: a plain issue can get an owner -----------------
    def label_posts(self):
        return [r["argv"] for r in self.f.records("gh")
                if r["argv"][:1] == ["api"] and "--method" in r["argv"] and r["argv"][-1].startswith("labels[]=")]

    def epic_label_notes(self):
        return [r["epic_label"] for r in self.recs("note") if "epic_label" in r]

    def test_a_plain_issue_gets_the_epic_label_at_the_gates(self):
        """The fixture issue has no label (a feature or a bug fix filed as a
        plain issue). The gate adds `epic` before the In Progress write; the
        board write fails here so the run stops right after the two gates."""
        self.launch_with_lease({"FSM_FAKE_PQ_UPDATE_FAIL": "In Progress"})
        rc, out = self.finish()
        self.assertIn("DISPATCH_DEFERRED:epic-900:board_write_failed", out)
        self.assertEqual(self.label_posts(), [["api", "--method", "POST", "repos/cfg-is/cfgms/issues/900/labels",
                                               "-f", "labels[]=epic"]])
        self.assertEqual(self.f.gh()["issues"]["900"]["labels"], ["internal", "epic"])
        self.assertEqual(self.epic_label_notes(), ["added"])

    def test_an_epic_label_that_is_there_is_kept_and_not_written(self):
        st = self.f.gh()
        st["issues"]["900"]["labels"] = ["Epic", "cap:web"]          # an epic: no `internal` needed
        self.f.gh(st)
        self.launch_with_lease({"FSM_FAKE_PQ_UPDATE_FAIL": "In Progress"})
        rc, out = self.finish()
        self.assertIn("DISPATCH_DEFERRED:epic-900:board_write_failed", out)
        self.assertEqual(self.label_posts(), [])
        self.assertEqual(self.epic_label_notes(), ["present"])

    def test_a_label_that_cannot_be_added_defers_the_run_with_no_owner(self):
        for fail in ("label-add", "label-read"):
            with self.subTest(fail=fail):
                self.f.log.write_text("") if self.f.log.exists() else None
                self.launch_with_lease({"FSM_FAKE_GH_FAIL": fail})
                rc, out = self.finish()
                self.assertEqual(rc, 0, out)
                self.assertIn("DISPATCH_DEFERRED:epic-900:label_write_failed", out)
                self.assertEqual(self.f.path_states(self.run_dir.name)[-1:], [("PREPARE", "gate_refused", "REFUSED")])
                self.assertEqual(self.f.records("docker-owner-start"), [])
                self.assertEqual(self.board_writes(), [])        # the item stays Ready: tried again
                self.assertEqual(self.epic_label_notes(), ["failed"])
                self.assertNotIn("epic", self.f.gh()["issues"]["900"]["labels"])

    def test_a_plain_issue_without_internal_is_refused_and_never_labelled(self):
        """An outside party cannot set a label: a plain issue with no
        `internal` (a community issue) never gets an owner."""
        for labels in ([], ["community"], ["bug"]):
            with self.subTest(labels=labels):
                for d in list(self.f.runs.iterdir()) if self.f.runs.exists() else []:
                    if d.name.startswith("epic-"):
                        import shutil
                        shutil.rmtree(d)
                self.f.log.write_text("") if self.f.log.exists() else None
                st = self.f.gh()
                st["issues"]["900"]["labels"] = list(labels)
                self.f.gh(st)
                self.launch_with_lease({})
                rc, out = self.finish()
                self.assertEqual(rc, 3, out)                      # a refusal, not a deferral
                self.assertIn("FSM_REFUSED:epic-900:not_internal", out)
                self.assertEqual(self.f.path_states(self.run_dir.name)[-1:], [("PREPARE", "gate_refused", "REFUSED")])
                self.assertEqual(self.label_posts(), [])
                self.assertEqual(self.f.gh()["issues"]["900"]["labels"], list(labels))
                self.assertEqual(self.f.records("docker-owner-start"), [])
                self.assertEqual(self.board_writes(), [])
                self.assertFalse(any(r.get("refused_deferred") for r in self.recs("note")))

    # --- a story run on the same issue: the owner does not start beside it ----
    def assert_story_in_flight(self, out, why):
        self.assertIn("DISPATCH_DEFERRED:epic-900:story_work_in_flight", out)
        self.assertEqual(self.f.records("docker-owner-start"), [])
        self.assertEqual(self.board_writes(), [])
        self.assertEqual(self.label_posts(), [])
        self.assertEqual([r["story_work_in_flight"] for r in self.recs("note") if "story_work_in_flight" in r],
                         [why])

    def test_a_live_story_lease_defers_the_owner(self):
        self.launch_with_lease({"FSM_FAKE_STORY_LEASE": "held"})
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assert_story_in_flight(out, f"{workkey.item_lease_key('story', ITEM)} lease")

    def test_a_live_story_lease_of_the_old_form_defers_the_owner(self):
        # only `story-<ITEM_ID>` is held: a story start of a host with an
        # older tooling copy
        self.launch_with_lease({"FSM_FAKE_STORY_LEASE": "old_held"})
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assert_story_in_flight(out, f"story-{ITEM} lease")

    def test_a_story_lease_that_cannot_be_read_defers_the_owner(self):
        self.launch_with_lease({"FSM_FAKE_STORY_LEASE": "error"})
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assert_story_in_flight(out, "unknown")

    def test_an_unfinished_story_run_for_the_issue_or_item_defers_the_owner(self):
        import state as statemod
        for name, params in (("story-900-x", {"issue": 900}), ("story-77-x", {"issue": 77, "item_id": ITEM})):
            with self.subTest(run=name):
                import shutil
                for d in list(self.f.runs.iterdir()) if self.f.runs.exists() else []:
                    shutil.rmtree(d)
                self.f.log.write_text("") if self.f.log.exists() else None
                self.f.runs.mkdir(parents=True, exist_ok=True)
                statemod.RunDir(name, base=self.f.runs).create(
                    dict({"mode": "implement", "target": name, "key": name}, **params))
                self.launch_with_lease({})
                rc, out = self.finish()
                self.assertEqual(rc, 0, out)
                self.assert_story_in_flight(out, f"run {name}")

    # --- ## Dependencies: the launch gate holds as the preflight does --------
    def with_dependencies(self, deps, issues=None, prs=None):
        """Issue 900 (the spec the run reads from its project item) gets a
        `## Dependencies` section of `deps`; `issues` / `prs` are other
        fixture issues and PRs: {number: (state, body)}."""
        self.f.add_issue(900, "Epic: hello", EPIC_BODY + f"\n## Dependencies\n{deps}\n")
        st = self.f.gh()
        st["issues"]["900"]["labels"] = ["internal"]
        for n, (state, body) in (issues or {}).items():
            st["issues"][str(n)] = {"title": f"issue {n}", "body": body, "state": state}
        for n, state in (prs or {}).items():
            st["prs"].append({"number": n, "headRefName": f"feature/x-{n}", "title": f"pr {n}",
                              "body": "", "state": state, "author": {"login": "dev"}, "comments": []})
        self.f.gh(st)

    def assert_dependency_hold(self, out, reason, blocked_by, cycle=None):
        self.assertIn(f"DISPATCH_DEFERRED:epic-900:{reason}", out)
        self.assertEqual(self.f.path_states(self.run_dir.name), [("PREPARE", "gate_refused", "REFUSED")])
        self.assertEqual(self.f.records("docker-owner-start"), [])
        self.assertEqual(self.board_writes(), [])        # the item stays Ready: tried again
        self.assertEqual(self.label_posts(), [])
        (hold,) = [r["dependency_hold"] for r in self.recs("note") if "dependency_hold" in r]
        self.assertEqual((hold["reason"], hold["blocked_by"], hold.get("cycle")), (reason, blocked_by, cycle))
        self.assertTrue(any(r.get("refused_deferred") for r in self.recs("note")))

    def test_an_open_dependency_defers_the_owner(self):
        self.with_dependencies("- #901", issues={901: ("OPEN", "")})
        self.launch_with_lease({})
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assert_dependency_hold(out, "dependency_open", [901])

    def test_a_number_in_a_negated_sentence_holds_as_in_the_story_flow(self):
        self.with_dependencies("#901 is a sibling, not a dependency.", issues={901: ("OPEN", "")})
        self.launch_with_lease({})
        rc, out = self.finish()
        self.assert_dependency_hold(out, "dependency_open", [901])

    def test_a_closed_issue_and_a_merged_pull_request_pass_the_gate(self):
        """The gate lets the run go on: it stops at the board write (made to
        fail here) after the dependency gate and the label gate."""
        self.with_dependencies("- #901 (merged PR #950)", issues={901: ("CLOSED", "")}, prs={950: "MERGED"})
        self.launch_with_lease({"FSM_FAKE_PQ_UPDATE_FAIL": "In Progress"})
        rc, out = self.finish()
        self.assertIn("DISPATCH_DEFERRED:epic-900:board_write_failed", out)
        self.assertEqual([r for r in self.recs("note") if "dependency_hold" in r], [])

    def test_an_open_file_conflict_dependency_does_not_defer_the_owner(self):
        """`- #901 — file-conflict: ...` while 901 is open: no hold, a
        `file_overlap_with` note. The run stops at the board write (made to
        fail here), after the dependency and label gates."""
        self.with_dependencies("- #901 — file-conflict: both edit `src/a.go`", issues={901: ("OPEN", "")})
        self.launch_with_lease({"FSM_FAKE_PQ_UPDATE_FAIL": "In Progress"})
        rc, out = self.finish()
        self.assertIn("DISPATCH_DEFERRED:epic-900:board_write_failed", out)
        self.assertEqual([r for r in self.recs("note") if "dependency_hold" in r], [])
        self.assertEqual([r["file_overlap_with"] for r in self.recs("note") if "file_overlap_with" in r],
                         [[901]])
        # the same number without the marker holds
        import shutil
        for d in list(self.f.runs.iterdir()):
            shutil.rmtree(d)
        self.f.log.write_text("")
        self.with_dependencies("- #901 is not a file-conflict; it builds the API", issues={901: ("OPEN", "")})
        self.launch_with_lease({})
        rc, out = self.finish()
        self.assert_dependency_hold(out, "dependency_open", [901])

    def _reset_runs(self):
        import shutil
        for d in list(self.f.runs.iterdir()) if self.f.runs.exists() else []:
            shutil.rmtree(d)
        self.f.log.write_text("") if self.f.log.exists() else None

    def test_a_file_conflict_dependency_whose_state_cannot_be_read_does_not_defer_the_owner(self):
        for env, issues in (({}, {}),                                       # no such issue or PR
                            ({"FSM_FAKE_GH_FAIL": "issue-batch"}, {905: ("OPEN", "")})):
            with self.subTest(env=env):
                self._reset_runs()
                self.with_dependencies("- #905 — file-conflict: both edit `src/a.go`", issues=issues)
                self.launch_with_lease(dict(env, FSM_FAKE_PQ_UPDATE_FAIL="In Progress"))
                rc, out = self.finish()
                self.assertIn("DISPATCH_DEFERRED:epic-900:board_write_failed", out)
                self.assertEqual([r for r in self.recs("note") if "dependency_hold" in r], [])
                self.assertEqual([r["file_overlap_with"] for r in self.recs("note") if "file_overlap_with" in r],
                                 [[905]])

    def test_a_mix_holds_on_the_ordering_dependency_and_still_notes_the_overlap(self):
        self.with_dependencies("- #901 — file-conflict: both edit `src/a.go`\n- #902",
                               issues={901: ("OPEN", ""), 902: ("OPEN", "")})
        self.launch_with_lease({})
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assert_dependency_hold(out, "dependency_open", [902])
        self.assertEqual([r["file_overlap_with"] for r in self.recs("note") if "file_overlap_with" in r],
                         [[901]])

    def test_a_marked_line_that_repeats_its_number_does_not_defer_the_owner(self):
        """cfg-is/cfgms issue 6548's line form (cfgms-tooling issue 78), a
        repeat in backticks and in parentheses, and the number on two
        marked lines: no hold,
        a `file_overlap_with` note."""
        for deps in ("- #901 — file-conflict: both stories edit `src/a.go` (and #901 also edits `b_test.go`)",
                     "- #901 — file-conflict: see `#901`",
                     "- #901 — file-conflict: a.go (#901 also edits b.go)",
                     "- #901 — file-conflict: a.go\n- #901 — file-conflict: b.go"):
            with self.subTest(deps=deps):
                self._reset_runs()
                self.with_dependencies(deps, issues={901: ("OPEN", "")})
                self.launch_with_lease({"FSM_FAKE_PQ_UPDATE_FAIL": "In Progress"})
                rc, out = self.finish()
                self.assertIn("DISPATCH_DEFERRED:epic-900:board_write_failed", out)
                self.assertEqual([r for r in self.recs("note") if "dependency_hold" in r], [])
                self.assertEqual([r["file_overlap_with"] for r in self.recs("note") if "file_overlap_with" in r],
                                 [[901]])

    def test_a_different_number_on_a_marked_line_defers_on_that_number(self):
        for deps, blocked in (("- #901 — file-conflict: overlaps #902", [902]),
                              # 902 also has its own marked line: still held
                              ("- #901 — file-conflict: overlaps #902\n- #902 — file-conflict: b.go", [902]),
                              ("- #901 — file-conflict: a.go\n- #901 — needs the API", [901]),
                              # the marked number as a cross-repo reference: held
                              ("- #901 — file-conflict: see cfg-is/cfgms-tooling#901", [901])):
            with self.subTest(deps=deps):
                self._reset_runs()
                self.with_dependencies(deps, issues={901: ("OPEN", ""), 902: ("OPEN", "")})
                self.launch_with_lease({})
                rc, out = self.finish()
                self.assertEqual(rc, 0, out)
                self.assert_dependency_hold(out, "dependency_open", blocked)
                overlap = [r["file_overlap_with"] for r in self.recs("note") if "file_overlap_with" in r]
                self.assertEqual(overlap, [[901]] if blocked == [902] else [])

    def test_a_dependency_state_that_cannot_be_read_defers_the_owner(self):
        for env, deps, issues in (({}, "- #905", {}),                      # no such issue or PR
                                  ({"FSM_FAKE_GH_FAIL": "issue-batch"}, "- #901", {901: ("CLOSED", "")})):
            with self.subTest(env=env):
                import shutil
                for d in list(self.f.runs.iterdir()) if self.f.runs.exists() else []:
                    shutil.rmtree(d)
                self.f.log.write_text("") if self.f.log.exists() else None
                self.with_dependencies(deps, issues=issues)
                self.launch_with_lease(env)
                rc, out = self.finish()
                self.assertEqual(rc, 0, out)
                self.assert_dependency_hold(out, "dependency_unknown", [int(deps[3:])])

    def test_a_dependency_cycle_or_a_dependency_on_itself_defers_the_owner(self):
        for deps, issues, blocked, cycle in (
                ("- #901", {901: ("OPEN", "## Dependencies\n- #900\n")}, [901], [900, 901, 900]),
                ("- #900", {}, [900], [900, 900])):
            with self.subTest(deps=deps):
                import shutil
                for d in list(self.f.runs.iterdir()) if self.f.runs.exists() else []:
                    shutil.rmtree(d)
                self.f.log.write_text("") if self.f.log.exists() else None
                self.with_dependencies(deps, issues=issues)
                self.launch_with_lease({})
                rc, out = self.finish()
                self.assertEqual(rc, 0, out)
                self.assert_dependency_hold(out, "dependency_cycle", blocked, cycle)

    def test_a_dependency_check_that_fails_is_dependency_unknown(self):
        """The check cannot run (here: the preflight cannot be loaded): the
        gate holds, it never lets the owner start."""
        from types import SimpleNamespace
        logged = []
        me = SimpleNamespace(epic=900, log=logged.append,
                             svc=SimpleNamespace(tooling_root=str(self.f.root / "no-tooling"),
                                                 board=SimpleNamespace(get_item=lambda i: None)))
        hold = epic.EpicSupervisor.dependency_hold(me, "## Dependencies\n- #901\n")
        self.assertEqual(hold["reason"], "dependency_unknown")
        self.assertTrue(any(line.startswith("dependencies: ") for line in logged))

    def test_a_blocked_write_that_fails_does_not_change_the_end_of_the_run(self):
        self.f.plan({"owner": [[{"op": "out", "name": "blocked.md", "content": "stop\n"}]]})
        self.launch(env={"FSM_FAKE_PQ_UPDATE_FAIL": "Blocked"})
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.f.path_states(self.run_dir.name),
                         [("PREPARE", "gates_ok", "OWNER"), ("OWNER", "failed", "FAILED")])
        self.assertEqual(self.recs("transition")[-1]["reason"], "owner_blocked")
        self.assertEqual([(r["board_status"], r["ok"]) for r in self.recs("note") if "board_status" in r],
                         [("In Progress", True), ("Blocked", False)])
        log = (self.run_dir / "logs" / "supervisor.log").read_text()
        self.assertIn("board: the epic item was not set to Blocked; set it by hand", log)
        # The GitHub error text reaches the log and the note (orc 2026-12-03:
        # without it a rate limit and a real fault look the same).
        self.assertIn("GraphQL: API rate limit already exceeded", log)
        self.assertEqual([r.get("error") for r in self.recs("note") if r.get("board_status") == "Blocked"],
                         ["update-field exited 1: GraphQL: API rate limit already exceeded for user ID 1."])

    def test_a_lost_lease_writes_no_blocked(self):
        """FAILED(lease_lost): another holder can own the item now."""
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)], [DONE]]})
        # lease-status: held at the gate, free when the slice is published
        self.launch_with_lease({"FSM_FAKE_LEASE_HELD_CALLS": "1"})
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.recs("transition")[-1]["reason"], "lease_lost")
        self.assertEqual(self.board_writes(), ["In Progress"])

    def test_a_memory_folder_with_a_git_entry_and_no_notes_setup_is_refused(self):
        """Agents write the memory folder: a `.git` in it is never trusted.
        With no trusted git directory of the notes (notes-setup not done)
        the run is refused."""
        os.symlink(self.f.root / "nowhere", self.memory / ".git")
        self.launch(env={"CFGMS_MEMORY_GIT_DIR": str(self.f.root / "no-notes-git")})
        rc, out = self.finish()
        self.assertEqual(rc, 3, out)
        self.assertIn("FSM_REFUSED:epic-900:memory_dir_has_git", out)
        self.assertEqual(self.f.records("docker-owner-start"), [])
        self.assertTrue(os.path.lexists(self.memory / ".git"))

    def test_a_state_dir_that_overlaps_the_memory_folder_is_refused(self):
        self.launch(env={"CFGMS_MEMORY_STATE_DIR": str(self.memory / "st")})
        rc, out = self.finish()
        self.assertEqual(rc, 3, out)
        self.assertIn("FSM_REFUSED:epic-900:state_dir_in_folder", out)
        self.assertEqual(self.f.records("docker-owner-start"), [])

    def test_a_git_entry_in_the_memory_folder_is_moved_away_and_the_run_goes_on(self):
        """With the notes set up, PREPARE moves the entry into the
        quarantine of notes-sync and the run starts its owner; when the move
        fails, the run is refused."""
        notes_git = self.f.root / "notes-git"
        subprocess.run(["git", "init", "-q", "--bare", str(notes_git)], check=True)
        state = self.f.root / "notes-state"
        (self.memory / ".git").write_text("gitdir: /x\n")
        self.f.plan({"owner": [[{"op": "out", "name": "blocked.md", "content": "stop\n"}]]})
        env = {"CFGMS_MEMORY_GIT_DIR": str(notes_git), "CFGMS_MEMORY_STATE_DIR": str(state)}
        self.launch(env=env)
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)                      # owner_blocked: the owner ran
        self.assertEqual(len(self.f.records("docker-owner-start")), 1)
        self.assertFalse(os.path.lexists(self.memory / ".git"))
        moved = [r["memory_git_quarantined"] for r in self.recs("note") if "memory_git_quarantined" in r]
        self.assertEqual(len(moved), 1)
        self.assertTrue(moved[0].startswith(str(state / "quarantine" / "git-")), moved)
        self.tearDown()
        self.setUp()
        (self.memory / ".git").write_text("gitdir: /x\n")
        (state / "quarantine").chmod(0o500)
        self.addCleanup((state / "quarantine").chmod, 0o700)
        self.launch(env=env)
        rc, out = self.finish()
        self.assertEqual(rc, 3, out)
        self.assertIn("FSM_REFUSED:epic-900:memory_dir_git_not_movable", out)
        self.assertEqual(self.f.records("docker-owner-start"), [])
        self.assertTrue(os.path.lexists(self.memory / ".git"))


class TestRetryRun(EpicCase):
    """Orc's retry after a FAILED run (canon 2026-12-05-retry-with-a-reason-
    not-by-count): run.json keeps the `retry` record, the supervisor copies
    the note into the run dir, and the owner gets the diagnosis, the change
    and the note in its first turn."""

    NOTE = ("# Retry note\n\nThe last run failed: slice 1 edited `Makefile`, a protected path.\n"
            "Do not touch `Makefile`. Put the build step in `scripts/build.sh` instead.\n")

    def retry_argv(self, *extra):
        return ("run", "epic", "900", "--item-id", ITEM, "--canon-dir", str(self.canon),
                "--memory-dir", str(self.memory), "--retry-prior-run", "epic-900-20261205T000000Z-aaaaaa",
                *extra)

    def test_a_diagnosed_retry_gives_the_owner_its_note(self):
        note = self.f.root / "retry-note.md"
        note.write_text(self.NOTE)
        self.f.plan({"owner": [[], []]})          # a turn that ends, then the nudge: owner_idle
        self.launch(*self.retry_argv(
            "--retry-kind", "diagnosed",
            "--retry-diagnosis", "the owner edited Makefile, which is a protected path",
            "--retry-change", "a retry note that names the protected path and the way around it",
            "--retry-note-file", str(note),
            "--retry-note-sha", hashlib.sha256(self.NOTE.encode()).hexdigest()))
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        rec = json.loads((self.run_dir / "run.json").read_text())["retry"]
        self.assertEqual(rec, {
            "kind": "diagnosed", "prior_run_id": "epic-900-20261205T000000Z-aaaaaa",
            "diagnosis": "the owner edited Makefile, which is a protected path",
            "change": "a retry note that names the protected path and the way around it",
            "note_sha256": hashlib.sha256(self.NOTE.encode()).hexdigest()})
        self.assertEqual((self.run_dir / "retry-note.md").read_text(), self.NOTE)
        self.assertEqual((self.run_dir / "context" / "retry-note.md").read_text(), self.NOTE)
        first = self.turns()[0]["text"]
        self.assertIn("This run is a retry after the failed run epic-900-20261205T000000Z-aaaaaa", first)
        self.assertIn("Diagnosis: the owner edited Makefile", first)
        self.assertIn("Change: a retry note that names the protected path", first)
        self.assertIn("/fsm/context/retry-note.md", first)
        self.assertIn("Put the build step in `scripts/build.sh` instead.", first)
        self.assertNotIn("This run is a retry", self.turns()[1]["text"])   # given once
        self.assertEqual([(r.get("retry_delivered"), r.get("retry_note")) for r in self.recs("note")
                          if "retry_delivered" in r], [("diagnosed", True)])

    def test_a_flake_retry_tells_the_owner_and_has_no_note(self):
        self.f.plan({"owner": [[{"op": "exit", "code": 1}], [{"op": "exit", "code": 1}]]})
        self.launch(*self.retry_argv(
            "--retry-kind", "flake",
            "--retry-diagnosis", "a registry timeout during go mod download, no code signal"))
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        rec = json.loads((self.run_dir / "run.json").read_text())["retry"]
        self.assertEqual((rec["kind"], rec["change"], rec["note_sha256"]), ("flake", "", ""))
        self.assertFalse((self.run_dir / "retry-note.md").exists())
        self.assertIn("Orc judged that failure a rare flake", self.turns()[0]["text"])

    def test_a_person_start_has_no_retry_record_and_no_retry_event(self):
        self.f.plan({"owner": [[{"op": "exit", "code": 1}], [{"op": "exit", "code": 1}]]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        self.assertNotIn("retry", json.loads((self.run_dir / "run.json").read_text()))
        self.assertNotIn("This run is a retry", self.turns()[0]["text"])

    def test_a_retry_request_that_check_request_would_refuse_never_creates_a_run(self):
        for extra in (("--retry-kind", "diagnosed", "--retry-diagnosis", "short",
                       "--retry-change", "a change made before the retry run"),
                      ("--retry-kind", "diagnosed",
                       "--retry-diagnosis", "the owner edited a protected path again"),
                      ("--retry-kind", "flake", "--retry-diagnosis", "a registry timeout, no code signal",
                       "--retry-change", "a change is not allowed with a flake retry")):
            self.launch(*self.retry_argv(*extra))
            rc, out = self.finish()
            self.assertNotEqual(rc, 0, out)
            self.assertIn("retry:", out)
        runs = list(self.f.runs.iterdir()) if self.f.runs.exists() else []
        self.assertFalse(any(d.name.startswith("epic-") for d in runs))


class TestRetryNoteDelivery(unittest.TestCase):
    """epic.EpicSupervisor.deliver_retry_note on a real run dir and owner
    log: a PREPARE that runs again (in the same process, or after a restart
    that replays state.jsonl) queues the retry event once."""

    NOTE = b"# Retry note\n\nBuild the proto package first.\n"

    def setUp(self):
        import tempfile
        import types
        import retry_rule
        import state as statemod
        self.rr = retry_rule
        self.tmp = Path(tempfile.mkdtemp(prefix="retry-deliver-"))
        self.run = statemod.RunDir("epic-900-x", base=self.tmp / "runs")
        rec = retry_rule.build_record("diagnosed", "the owner built before the proto package existed",
                                      "a retry note that orders the proto build first",
                                      "epic-900-a", self.NOTE)
        self.run.create({"mode": "epic", "epic": 900, "key": "epic-900", "target": "epic-900",
                         "retry": rec})
        (self.run.path / retry_rule.NOTE_FILE).write_bytes(self.NOTE)
        self.cdir = self.run.context_dir
        self.stub = lambda: types.SimpleNamespace(params=self.run.params(), run=self.run,
                                                  olog=O.OwnerLog(self.run))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def events(self):
        return [r for r in self.run.records() if r.get("type") == "owner_event"]

    def test_a_prepare_that_runs_again_queues_the_event_once(self):
        sup = self.stub()
        epic.EpicSupervisor.deliver_retry_note(sup, self.cdir)
        epic.EpicSupervisor.deliver_retry_note(sup, self.cdir)          # same process
        epic.EpicSupervisor.deliver_retry_note(self.stub(), self.cdir)  # after a restart
        evs = self.events()
        self.assertEqual(len(evs), 1)
        self.assertTrue(evs[0]["text"].startswith(self.rr.EVENT_PREFIX))
        self.assertIn("Build the proto package first.", evs[0]["text"])
        self.assertEqual((self.cdir / self.rr.NOTE_FILE).read_bytes(), self.NOTE)

    def test_a_note_whose_hash_changed_is_left_out(self):
        (self.run.path / self.rr.NOTE_FILE).write_bytes(b"# another note\n")
        epic.EpicSupervisor.deliver_retry_note(self.stub(), self.cdir)
        (ev,) = self.events()
        self.assertNotIn("another note", ev["text"])
        self.assertFalse((self.cdir / self.rr.NOTE_FILE).exists())
        self.assertIn({"type": "note", "retry_note_error": "hash_mismatch"},
                      [{k: v for k, v in r.items() if k in ("type", "retry_note_error")}
                       for r in self.run.records() if r.get("retry_note_error")])


class TestParts(unittest.TestCase):
    def test_fetch_errors_by_kind(self):
        """Real git texts (LC_ALL=C). Only the network ones are deferred."""
        cases = {
            b"fatal: unable to access 'https://github.com/x/y.git/': Could not resolve host: github.com":
                "network",
            b"fatal: unable to access 'https://h/x/': Failed to connect to h port 443 after 3 ms: "
            b"Couldn't connect to server": "network",
            b"fatal: unable to access 'https://h/x/': Connection timed out after 300000 milliseconds":
                "network",
            b"ssh: connect to host h port 22: Connection refused": "network",
            b"fatal: unable to access 'https://h/x/': Operation timed out after 1 ms": "network",
            b"connect to host h port 22: Network is unreachable": "network",
            b"fatal: couldn't find remote ref refs/heads/develop": "missing_ref",
            b"remote: Invalid username or password.\nfatal: Authentication failed for 'https://h/x/'": None,
            b"remote: Repository not found.\nfatal: repository 'https://h/x/' not found": None,
            b"fatal: '/x/no-remote.git' does not appear to be a git repository": None,
            b"fatal: unable to access 'https://h/x/': The requested URL returned error: 403": None,
            b"": None,
        }
        for text, kind in cases.items():
            self.assertEqual(epic.fetch_error_kind(text), kind, text)
        self.assertIsNone(epic.fetch_error_kind(None))

    def test_a_token_read_that_timed_out_is_read_again_and_no_other_reason_is(self):
        import types
        saved = epic.TOKEN_RETRY_SECS
        epic.TOKEN_RETRY_SECS = 0
        self.addCleanup(setattr, epic, "TOKEN_RETRY_SECS", saved)

        def read(answers):
            calls = []

            def claude_token():
                calls.append(1)
                return answers[min(len(calls), len(answers)) - 1]
            me = types.SimpleNamespace(svc=types.SimpleNamespace(claude_token=claude_token))
            return epic.EpicSupervisor.read_token(me), len(calls)

        self.assertEqual(read([(None, "timeout"), (None, "timeout"), ("tok", "ok")]), (("tok", "ok"), 3))
        self.assertEqual(read([(None, "timeout")]), ((None, "timeout"), 1 + epic.TOKEN_TIMEOUT_RETRIES))
        self.assertEqual(read([(None, "decrypt_failed"), ("tok", "ok")]), ((None, "decrypt_failed"), 1))
        self.assertEqual(read([(None, "absent")]), ((None, "absent"), 1))
        self.assertEqual(read([("tok", "ok")]), (("tok", "ok"), 1))
        self.assertGreaterEqual(epic.TOKEN_TIMEOUT_RETRIES, 1)

    def test_the_protected_allowance_is_both_sections_parsed_as_the_story_flow_does(self):
        def allow(body):
            return approved_allowlist(str(TOOLING), body)
        self.assertEqual(allow("## Goal\nx\n\n## Protected Paths\n- `go.mod`\n"), ["go.mod"])
        self.assertEqual(allow(STORY_BODY), ["go.mod", "go.sum"])
        both = ("## Protected Paths\n- `go.mod`\n- `Makefile`\n\n"
                "## Files In Scope\n- `go.sum`\n- `./go.mod`\n- `.github/workflows/ci.yml`\n")
        self.assertEqual(allow(both), ["Makefile", "go.mod", "go.sum"])   # each path once
        self.assertEqual(allow("## Goal\nnothing protected\n"), [])
        self.assertEqual(allow(""), [])
        # the Files In Scope half is the story flow's own parse, cut to the manifests
        for body in (STORY_BODY, both):
            story = supervisor.scope_allowlist(str(TOOLING), body)
            self.assertTrue(story)
            for path in story:
                norm = snapshot.normalize_allow_path(path)
                if norm in MANIFESTS:
                    self.assertIn(norm, allow(body))
        # unprotected paths are not listed: the list is what the run unlocked
        self.assertEqual(allow("## Protected Paths\n- `src/a.go`\n- `go.mod`\n"), ["go.mod"])

    def test_files_in_scope_unlocks_only_the_root_dependency_manifests(self):
        self.assertEqual(tuple(snapshot.FILES_IN_SCOPE_UNLOCKS), MANIFESTS)
        body = _section("Files In Scope", RULE_PATHS + MANIFESTS)
        # the parser reads every one of them: the limit, not the parser, refuses
        self.assertEqual(sorted(supervisor.scope_allowlist(str(TOOLING), body)),
                         sorted(RULE_PATHS + MANIFESTS))
        allow = approved_allowlist(str(TOOLING), body)
        self.assertEqual(sorted(allow), sorted(MANIFESTS))
        got = {v.path: v.reason for v in snapshot.filter_entries(
            None, [_added(p) for p in RULE_PATHS + MANIFESTS], allow,
            protected_reason=epic.PROTECTED_REASON)}
        self.assertEqual(got, {p: (NEW_WORKFLOW if workflow_pins.is_ci_path(p)
                                   else epic.PROTECTED_REASON) for p in RULE_PATHS})
        # `./go.mod` is go.mod; a go.mod in another directory is not protected
        # at all (PROTECTED_GLOBS names the root one), so it is not listed
        self.assertEqual(approved_allowlist(
            str(TOOLING), _section("Files In Scope", ["./go.mod", "./web/package.json", "sub/go.mod"])),
            ["go.mod", "web/package.json"])
        self.assertFalse(snapshot.is_protected("sub/go.mod", snapshot.PROTECTED_GLOBS))
        # a gate script is unlocked by Protected Paths only
        gate = ["scripts/check-x.sh"]
        self.assertEqual(approved_allowlist(
            str(TOOLING), _section("Files In Scope", gate), extra_protected=gate), [])
        self.assertEqual(approved_allowlist(
            str(TOOLING), _section("Protected Paths", gate), extra_protected=gate), gate)

    def test_protected_paths_still_unlocks_every_listed_protected_path(self):
        body = _section("Protected Paths", RULE_PATHS + MANIFESTS)
        allow = approved_allowlist(str(TOOLING), body)
        self.assertEqual(sorted(allow), sorted(RULE_PATHS + MANIFESTS))
        # ... except that a workflow file changes only on pin lines, whatever
        # unlocks it (workflow_pins): a new one is refused
        got = {v.path: v.reason for v in snapshot.filter_entries(
            None, [_added(p) for p in RULE_PATHS + MANIFESTS], allow,
            protected_reason=epic.PROTECTED_REASON)}
        self.assertEqual(got, {".github/workflows/ci.yml": NEW_WORKFLOW})

    def test_some_protected_paths_can_never_be_unlocked_and_a_bare_root_path_is_not_read(self):
        never = (".gitignore", ".gitattributes", ".gitmodules", "CODEOWNERS", "docs/CODEOWNERS")
        for name in ("Protected Paths", "Files In Scope"):
            self.assertEqual(approved_allowlist(str(TOOLING), _section(name, never)), [])
            # without backticks a root file name is not read
            self.assertEqual(approved_allowlist(
                str(TOOLING), f"## {name}\n- go.mod\n- go.sum\n"), [])

    def test_an_owner_followup_body_unlocks_nothing_through_protected_paths(self):
        rules = _section("Protected Paths", RULE_PATHS + MANIFESTS)
        scope = _section("Files In Scope", ["go.mod", "Makefile"])
        for first in ("<!-- owner-followup -->", "<!--OWNER-FOLLOWUP-->", "  <!--  Owner-Followup -->",
                      "\ufeff<!-- owner-followup -->"):
            with self.subTest(first=first):
                body = f"{first}\n\n{rules}\n{scope}"
                self.assertTrue(epic.is_owner_followup_body(body))
                self.assertEqual(approved_allowlist(str(TOOLING), body), ["go.mod"])
                self.assertEqual(approved_allowlist(
                    str(TOOLING), f"\n\n{body}"), ["go.mod"])            # blank lines first
        # the same sections without the marker as line 1: Protected Paths works
        for body in (f"{rules}\n{scope}", f"A note.\n<!-- owner-followup -->\n\n{rules}"):
            with self.subTest(body=body[:30]):
                self.assertFalse(epic.is_owner_followup_body(body))
                self.assertEqual(sorted(approved_allowlist(str(TOOLING), body)),
                                 sorted(RULE_PATHS + MANIFESTS))

    def test_the_refusal_names_the_section_that_unlocks(self):
        self.assertEqual(epic.PROTECTED_REASON,
                         "protected path not unlocked: only `## Protected Paths` unlocks it "
                         "(`## Files In Scope` unlocks only the root dependency manifests)")

    def test_files_in_scope_cannot_allow_a_glob_a_directory_git_a_gitlink_or_a_credential(self):
        body = ("## Files In Scope\n- `.github/**`\n- `.github/workflows/`\n"
                "- `.git/hooks/pre-push.sh`\n- `.claude/tooling`\n- `.netrc`\n- `deploy/id_rsa`\n")
        self.assertEqual(approved_allowlist(str(TOOLING), body), [])
        # ... and an allowlist that named every listed path still gives no way
        # past the separate checks: they run before the allowlist.
        allow = [".github/**", ".github/workflows/", ".git/hooks/pre-push.sh", ".claude/tooling",
                 ".netrc", "deploy/id_rsa"]
        entries = [_added(".github/workflows/ci.yml"), _added(".git/hooks/pre-push.sh"),
                   snapshot.Entry("160000", "160000", "1" * 40, "2" * 40, "M", ".claude/tooling"),
                   _added(".netrc"), _added("deploy/id_rsa")]
        got = {v.path: v.reason for v in snapshot.filter_entries(
            None, entries, allow, protected_reason=epic.PROTECTED_REASON)}
        self.assertEqual(got, {
            ".github/workflows/ci.yml": NEW_WORKFLOW,            # refused before the allowlist
            ".git/hooks/pre-push.sh": "path under .git/",
            ".claude/tooling": "gitlink (submodule) change",
            ".netrc": "credential-like file name",
            "deploy/id_rsa": "credential-like file name",
        })

    def test_agent_definition(self):
        d = epic.parse_agent_definition(
            "---\nname: judge\ndescription: Judges a slice\nmodel: opus\ntools: Read, Grep\n---\n"
            "You are the judge.\n\nBe strict.\n")
        self.assertEqual(d, {"description": "Judges a slice", "model": "opus",
                             "tools": ["Read", "Grep"], "prompt": "You are the judge.\n\nBe strict.\n"})
        self.assertIsNone(epic.parse_agent_definition("no front matter\n"))
        self.assertIsNone(epic.parse_agent_definition("---\nname: x\nnever closed\n"))

    def test_private_text_does_not_follow_links_and_skips_small_files(self):
        import shutil
        import tempfile
        tmp = Path(tempfile.mkdtemp(prefix="fsm-epic-private-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "m").mkdir()
        (tmp / "outside.md").write_text("x" * 200)
        (tmp / "m" / "big.md").write_text("line one of a private note\n" * 8)
        (tmp / "m" / "small.md").write_text("tiny\n")
        (tmp / "m" / "link.md").symlink_to(tmp / "outside.md")
        os.mkfifo(tmp / "m" / "pipe")
        (tmp / "m" / ".git").mkdir()
        (tmp / "m" / ".git" / "packed").write_text("z" * 200)
        p = epic.PrivateText(tmp / "m")
        self.assertEqual((len(p.digests), p.truncated), (1, False))
        note = b"line one of a private note\n" * 8
        self.assertTrue(p.is_copy(note))
        self.assertTrue(p.is_copy(note.replace(b"\n", b"\r\n")))       # other line ends
        self.assertTrue(p.is_copy(b"\n" + note + b"\n\n"))             # white space at the ends
        self.assertTrue(p.is_copy(b"\xef\xbb\xbf" + note))             # a byte-order mark
        self.assertTrue(p.is_copy(note.replace(b"\n", b"  \t\n")))     # white space at line ends
        self.assertFalse(p.is_copy(note[:-30]))                          # a part is not found
        for other in (b"x" * 200, b"z" * 200, b"tiny\n"):
            self.assertFalse(p.is_copy(other))
        self.assertTrue(p.holds_copy("My claim.\r\n\r\n" + note.decode().replace("\n", "\r\n")))
        self.assertFalse(p.holds_copy("My claim, in my own words.\n"))

    def test_private_text_says_when_it_did_not_read_everything(self):
        import shutil
        import tempfile
        tmp = Path(tempfile.mkdtemp(prefix="fsm-epic-private-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        for i in range(5):
            (tmp / f"f{i}.md").write_text(f"{i}" * 100)
        old = epic.PRIVATE_MAX_FILES
        epic.PRIVATE_MAX_FILES = 3
        try:
            p = epic.PrivateText(tmp)
        finally:
            epic.PRIVATE_MAX_FILES = old
        self.assertEqual((len(p.digests), p.truncated), (2, True))   # the directory counts as one

    def test_private_text_says_when_a_file_is_too_large_to_compare(self):
        import shutil
        import tempfile
        tmp = Path(tempfile.mkdtemp(prefix="fsm-epic-private-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "big.md").write_text("x" * 5000)
        (tmp / "ok.md").write_text("y" * 100)
        old = epic.PRIVATE_MAX_BYTES
        epic.PRIVATE_MAX_BYTES = 1000
        try:
            p = epic.PrivateText(tmp)
        finally:
            epic.PRIVATE_MAX_BYTES = old
        self.assertEqual((len(p.digests), p.truncated), (1, True))

    def test_a_failed_network_step_is_tried_again_with_a_longer_wait_and_not_for_ever(self):
        class Run:
            def __init__(self):
                self.notes = []

            def append(self, kind, **fields):
                self.notes.append(fields)

        class Stub:
            net_wait = epic.EpicSupervisor.net_wait
            net_failed = epic.EpicSupervisor.net_failed

            def __init__(self):
                self._net_due, self._net_tries, self.run = {}, {}, Run()

        s = Stub()
        self.assertFalse(s.net_wait(3))
        waits = []
        for i in range(1, epic.NET_RETRIES + 1):
            again = s.net_failed(3, RuntimeError("no route"), "fetch")
            self.assertEqual(again, i < epic.NET_RETRIES, i)
            self.assertTrue(s.net_wait(3))                    # no busy loop: a wait after every try
            self.assertFalse(s.net_wait(4))                   # another slice is not held up
            waits.append(s._net_due[3] - time.time())
        self.assertLess(waits[0], epic.NET_RETRY_SECS + 1)
        self.assertGreater(waits[1], waits[0])
        self.assertLessEqual(max(waits), epic.NET_RETRY_MAX_SECS + 1)
        self.assertEqual(len(s.run.notes), epic.NET_RETRIES)

    def test_public_claim(self):
        text = epic.public_claim("Adds x.\n\nFixes #12 [skip ci] and [CI SKIP]\n"
                                 "- FSM run: `epic-900-x.s1r2`\n<!-- cfgms-fsm-round:x -->\n")
        self.assertIn("Adds x.", text)
        for bad in ("[skip ci]", "[CI SKIP]", "FSM run: `", "<!--", "Fixes #12"):
            self.assertNotIn(bad, text)


class TestFixtureSweep(unittest.TestCase):
    """fsm_epiclib.sweep_old_fixtures: a fixture left in /dev/shm is removed
    once it is old; a fixture of a suite that runs now and another user's
    fixture are kept."""

    def test_only_an_old_fixture_of_this_user_is_removed(self):
        import shutil
        import tempfile
        base = Path(tempfile.mkdtemp(prefix="sweep-"))
        self.addCleanup(shutil.rmtree, base, True)
        now = time.time()
        old = now - fsm_epiclib.FIXTURE_MAX_AGE_SECS - 60
        dirs = {}
        for name in ("old", "fresh", "other"):
            d = base / f"{fsm_epiclib.FIXTURE_PREFIX}{name}"
            (d / "runs").mkdir(parents=True)
            (d / "fake.log").write_text("{}\n")
            dirs[name] = d
        unrelated = base / "something-else"
        unrelated.mkdir()
        os.utime(dirs["old"], (old, old))
        os.utime(unrelated, (old, old))
        # as old as "old", but owned by another user
        os.utime(dirs["other"], (old, old))
        removed = fsm_epiclib.sweep_old_fixtures(str(base), now=now,
                                                 uid=os.getuid() + 1)
        self.assertEqual(removed, [])
        self.assertTrue(dirs["other"].is_dir())
        removed = fsm_epiclib.sweep_old_fixtures(str(base), now=now)
        self.assertEqual(sorted(removed), sorted([str(dirs["old"]), str(dirs["other"])]))
        self.assertFalse(dirs["old"].exists())
        self.assertTrue(dirs["fresh"].is_dir())         # a suite that runs now keeps it
        self.assertTrue(unrelated.is_dir())             # not an epic fixture


class TestSliceSubmitPoll(unittest.TestCase):
    """devcontainer/fsm/slice-submit reads its answer every ANSWER_POLL_SECS
    (cfgms-tooling #158): the owner's turn goes on only when the command
    returns, and every submit of these suites waits for it."""

    def test_the_answer_is_read_every_tenth_of_a_second(self):
        import importlib.machinery
        import importlib.util
        path = TOOLING / "devcontainer" / "fsm" / "slice-submit"
        loader = importlib.machinery.SourceFileLoader("slice_submit_poll", str(path))
        spec = importlib.util.spec_from_loader("slice_submit_poll", loader)
        mod = importlib.util.module_from_spec(spec)
        # no __pycache__ in the source tree
        exec(compile(path.read_text(), str(path), "exec"), mod.__dict__)
        self.assertGreater(mod.ANSWER_POLL_SECS, 0)
        self.assertLessEqual(mod.ANSWER_POLL_SECS, 0.1)
        # the wait loop sleeps the poll interval; the withdraw grace keeps its 1 s steps
        src = path.read_text()
        loop = src.split("deadline = time.monotonic() + max(1, args.wait)", 1)[1]
        loop, grace = loop.split("# Withdraw", 1)
        self.assertIn("time.sleep(ANSWER_POLL_SECS)", loop)
        self.assertNotIn("time.sleep(1)", loop)
        self.assertIn("time.sleep(1)", grace)
        self.assertEqual(mod.WITHDRAW_GRACE_SECS, 10)

if __name__ == "__main__":
    unittest.main(verbosity=2)
