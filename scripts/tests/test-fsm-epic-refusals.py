#!/usr/bin/env python3
"""
Tests: what an `epic` run refuses (scripts/fsm/epic.py): a slice at submit,
and a run at launch.

Same harness as test-fsm-epic.py (fsm_epiclib.py). The class was in that file;
the two together went over the time limit of one suite on a slow CI machine.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-refusals.py
"""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_testlib import CLAUDE_TOKEN, ITEM  # noqa: E402
from fsm_epiclib import EpicCase, DONE, EPIC_BODY, PRIVATE, STORY_BODY, submit, write  # noqa: E402

import epic  # noqa: E402
import workflow_pins  # noqa: E402
import workkey  # noqa: E402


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

    def test_slice_submit_without_a_slice_check_stamp_exits_2_and_a_round_is_not_used(self):
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n\nfunc A() int { return 1 }\n"),
             submit(1, checked=True, expect=2),
             submit(1)],
            [DONE],
        ]})
        self.launch()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        subs = self.submits()
        self.assertEqual([x["exit"] for x in subs], [2, 0])
        self.assertIn("slice-check", subs[0]["output"])
        self.assertIn("No request was sent", subs[0]["output"])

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
