#!/usr/bin/env python3
"""
Tests: an epic run that builds a private item (scripts/fsm/workkey.py,
scripts/fsm/publicguard.py, the private parts of scripts/fsm/epic.py).

The item is a project draft with no issue, its body starts with
`<!-- private-security-draft -->`, and the run is started as
`supervisor.py run epic <N> --private-token <T>` with N the internal number
of T. Everything it writes to GitHub must be plain: no issue number, no item
ID, no internal number, no item text, no WIP branch. A text that would name
the weakness is refused before it is published.

The supervisor runs as its real program against the fixture of fsm_testlib
(a real git repository and bare remote; fake container runtime and GitHub).

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-private.py
"""
import json
import os
import signal
import stat
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_testlib import ITEM, git  # noqa: E402
from fsm_epiclib import DONE, EpicRunCase, submit, write  # noqa: E402

import publicguard  # noqa: E402
import workkey  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TOKEN = "k7m2q7xa"
N = workkey.number_of(TOKEN)
TITLE = "Session entries vanish when a controller node restarts"
BODY = """<!-- private-security-draft -->
<!-- owner-flow -->

## Goal
Session entries are kept in the shared durable store, so a restart of one
controller node keeps every entry and every node reads the same list.

## Do not publish
- replay window
"""
BLOCKED = {"op": "out", "name": "blocked.md", "content": "stop\n"}


class PrivateCase(EpicRunCase):
    def setUp(self):
        super().setUp()
        self.private_item(BODY)

    def private_item(self, body, issue_num=None, title=TITLE, work_key=TOKEN):
        self.f.board_item.write_text(json.dumps({"item_id": ITEM, "title": title, "body": body,
                                                 "issue_num": issue_num,
                                                 "fields": {"WorkKey": work_key}}))

    def launch_private(self, token=TOKEN, number=N, env=None, extra=()):
        return self.launch("run", "epic", str(number), "--item-id", ITEM, "--private-token", token,
                           "--canon-dir", str(self.canon), "--memory-dir", str(self.memory),
                           *extra, env=env)

    def open_pr(self, n):
        for p in self.f.gh()["prs"]:
            if p["headRefName"] == f"feature/slice-{TOKEN}-{n}" and p["state"] == "OPEN":
                return p
        return None

    def everything_public(self):
        """The remote's text and every gh call's argv and sent texts. The
        local path after `--body-file` is not sent (its text is, in `texts`)."""
        sent = []
        for r in self.f.records("gh"):
            argv = r.get("argv", [])
            sent += [a for i, a in enumerate(argv) if i == 0 or argv[i - 1] != "--body-file"]
            sent += r.get("texts", [])
        return "\n".join([self.f.remote_all_text()] + sent +
                         [git(self.f.remote, "for-each-ref", "--format=%(refname)")])

    def assert_nothing_private_is_public(self):
        text = self.everything_public()
        for bad in (str(N), ITEM, "Issue #", "epic #", f"epic-{N}", "private-security-draft",
                    "owner-flow", "Session entries vanish", "shared durable store",
                    "replay window"):
            self.assertNotIn(bad, text)

    def wip_notes(self):
        return [r["wip_push"] for r in self.recs("note") if "wip_push" in r]


class TestPrivateRun(PrivateCase):
    def test_one_slice_is_published_plain_and_merged(self):
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n\n// Hello greets.\nfunc Hello() string { return \"hello\" }\n"),
             submit(1, subject="src: say hello", claim="Adds Hello().\n")],
            [DONE],
        ]})
        self.launch_private()
        pr = self.wait_pr(1)
        head = self.f.remote_head(f"feature/slice-{TOKEN}-1")
        self.assertTrue(head)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())

        # the title and body are the fixed form the host makes, not the owner's words
        self.assertEqual(pr["title"], "src: update src")
        self.assertNotIn("Adds Hello().", pr["body"])
        self.assertNotIn("say hello", pr["body"])
        self.assertTrue(pr["body"].startswith("Packages changed: `src`.\nFiles changed: 1.\n"), pr["body"])
        self.assertTrue(pr["body"].rstrip().endswith("Slice 1."), pr["body"])
        public_rid = f"w-{TOKEN}-{self.run_dir.name.split('-', 2)[2]}"
        self.assertIn(f"FSM run: `{public_rid}.s1r1`", pr["body"])
        msg = git(self.f.remote, "log", "-1", "--format=%B", head)
        self.assertIn(f"FSM-Run: {public_rid}.s1r1", msg)
        self.assertTrue(msg.startswith("src: update src\n"), msg)
        self.assertNotIn("say hello", msg)
        # no WIP branch, no epic label, no issue call
        heads = git(self.f.remote, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()
        self.assertEqual(sorted(heads), sorted(["develop", f"feature/slice-{TOKEN}-1"]))
        self.assertTrue(self.wip_notes())
        self.assertEqual({(n["result"], n["reason"]) for n in self.wip_notes()}, {("skipped", "private")})
        self.assertEqual([r["epic_label"] for r in self.recs("note") if "epic_label" in r], ["private"])
        for r in self.f.records("gh"):
            joined = " ".join(r["argv"])
            self.assertNotIn("issues/", joined)
            self.assertNotIn("issue ", joined)
        self.assert_nothing_private_is_public()
        # the owner is told the run is private; the guard data is private to the host
        session = json.loads((self.run_dir / "context" / "session.json").read_text())
        self.assertIs(session["private"], True)
        gfile = self.run_dir / publicguard.FILE_NAME
        self.assertEqual(stat.S_IMODE(os.stat(gfile).st_mode), 0o600)
        self.assertNotIn("durable store", gfile.read_text())
        self.assertEqual(self.board_writes(), ["In Progress"])

    def test_submit_refuses_text_that_names_the_weakness_then_takes_a_plain_fix(self):
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n\n// A is plain.\nfunc A2() int { return 2 }\n"),
             submit(1, subject="src: stop an attacker", expect=1),
             submit(1, subject="src: add A2", claim="Closes the replay window.\n", expect=1),
             write("src/a.go", f"package src\n\nconst ReplayWindow = 5\n"),
             submit(1, subject="src: add A2", expect=1),
             write("src/a.go", f"package src\n\nvar epicNumber = {N}\n"),
             submit(1, subject="src: add A2", expect=1),
             # honest plain code: Go keyword-like words and test names that are no hit
             write("src/a.go", "package src\n\n// do not forget to close it; the private key stays\n"
                               "func A2() int { return 2 }\n"),
             write("src/a_test.go", "package src\n\nfunc TestNoGoroutineLeakAfterClose(t *testing.T) {}\n"),
             submit(1, subject="src: add A2", claim="Adds A2 with a dependency injection seam.\n")],
            [DONE],
        ]})
        # the default budget of 3 rounds: a refusal by the public-text
        # check alone uses no round
        self.launch_private()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        exits = [s["exit"] for s in self.submits()]
        self.assertEqual(exits, [1, 1, 1, 1, 0])
        last = [r for r in self.recs("slice_transition") if r["slice"] == 1][-1]["ctx"]
        self.assertEqual(last["round_budget"], 2)        # only the first submit took a round
        self.assertEqual(last["free_bases"], ["guard:1", "guard:2", "guard:3", "guard:4"])
        self.assertEqual(pr["title"], "src: update src")
        notes = [r["public_text_refused"] for r in self.recs("note") if "public_text_refused" in r]
        kinds = [sorted({h["kind"] for h in n}) for n in notes]
        self.assertEqual(kinds, [["deny_word"], ["item_term"], ["item_term"], ["number"]])
        # the term is in no note, only in the owner's rejected.md
        self.assertNotIn("attacker", json.dumps(notes))
        self.assert_nothing_private_is_public()
        self.assertNotIn("attacker", self.everything_public())

    def test_a_marked_claim_is_refused_before_the_push(self):
        mark = "<!-- private-security-draft -->"
        self.f.plan({"owner": [
            [write("src/m.go", "package src\n\n// M is plain.\nfunc M() int { return 1 }\n"),
             submit(1, subject="src: add M", claim="Adds M.\n" + mark + "\n", expect=1),
             submit(1, subject="src: add M", claim="Adds M.\n")],
            [DONE],
        ]})
        self.launch_private()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        self.assertEqual([s["exit"] for s in self.submits()], [1, 0])
        self.assertNotIn(mark, pr["body"])
        self.assertNotIn(mark, self.everything_public())
        # one push only: the refused round pushed nothing
        pushes = [r for r in self.recs("slice_transition")
                  if r["slice"] == 1 and r.get("reason") == "public_text_refused"]
        self.assertEqual(len(pushes), 1, self.debug())

    def test_free_refusals_end_after_five_for_a_slice(self):
        steps = [write("src/a.go", "package src\n\nfunc A2() int { return 2 }\n")]
        steps += [submit(1, subject=f"src: stop an attacker {i}", expect=1) for i in range(8)]
        steps += [submit(1, subject="src: add A2", expect=1)]
        self.f.plan({"owner": [steps, [BLOCKED]]})
        self.launch_private()
        rc, out = self.finish()
        self.assertNotEqual(rc, 0, out)
        subs = self.submits()
        self.assertEqual([x["exit"] for x in subs], [1] * 9)
        self.assertIn("has no round left", subs[-1]["output"])
        ctx = [r for r in self.recs("slice_transition") if r["slice"] == 1][-1]["ctx"]
        self.assertEqual(len([b for b in ctx["free_bases"] if b.startswith("guard:")]), 5)
        self.assertEqual(self.f.gh()["prs"], [])
        self.assert_nothing_private_is_public()

    def test_followups_are_filed_private_or_kept(self):
        fups = json.dumps([{"title": "store: a second store", "body": "The second store has the same gap.\n"}])
        self.f.plan({"owner": [[{"op": "out", "name": "followups.json", "content": fups}, BLOCKED]]})
        self.launch_private()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        calls = [r["argv"] for r in self.f.records("pipeline-helper") if r["argv"][0] != "lease-status"]
        self.assertEqual([c[0] for c in calls], ["file-private-fix"])
        self.assertFalse(any(c[0].startswith("create-") for c in calls))
        note = [r for r in self.recs("note") if "followup" in r][-1]
        self.assertIs(note["filed"], False)          # the fake helper does not know the verb
        kept = Path(note["kept"])
        self.assertTrue(kept.read_text().startswith("<!-- private-security-draft -->\n\n"))
        # orc reads the kept ones from epic-result.json: the path only
        result = json.loads((self.run_dir / "epic-result.json").read_text())
        self.assertEqual(result["followups_kept"], [{"path": str(kept), "half_made": False}])
        self.assertNotIn("second store", json.dumps(result))

    def test_a_half_made_private_draft_is_not_filed_again_on_resume(self):
        fups = json.dumps([{"title": "store: first", "body": "First.\n"},
                           {"title": "store: second", "body": "Second.\n"}])
        self.f.plan({"owner": [[{"op": "out", "name": "followups.json", "content": fups}, BLOCKED]]})
        # every filing makes a draft without a status; the 2nd call kills the supervisor
        self.launch_private(env={"FSM_FAKE_PRIVATE_FIX": "half", "FSM_FAKE_HELPER_KILL_ON": "2"})
        rc, out = self.finish()
        self.assertEqual(rc, -9, out)
        self.assertEqual(self.recs("terminal_done"), [])
        notes = [r for r in self.recs("note") if "followup" in r and "filed" in r]
        self.assertEqual([(n["followup"], n["filed"], n["half_draft"]) for n in notes],
                         [(0, False, "PVTI_fakehalf")])
        self.launch("resume", self.run_dir.name, env={"FSM_FAKE_PRIVATE_FIX": "half"})
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        calls = [r["argv"][1] for r in self.f.records("pipeline-helper")
                 if r["argv"][0] == "file-private-fix"]
        # call 2 was the crash; the resume files the second only, never the first again
        self.assertEqual(calls, ["store: first", "store: second", "store: second"])
        result = json.loads((self.run_dir / "epic-result.json").read_text())
        self.assertEqual([k["half_made"] for k in result["followups_kept"]], [True, True])
        self.assertNotIn("PVTI_fakehalf", json.dumps(result))

    def test_followup_filed_through_the_private_verb(self):
        fups = json.dumps([{"title": "store: a second store", "body": "The second store.\n"}])
        self.f.plan({"owner": [[{"op": "out", "name": "followups.json", "content": fups}, BLOCKED]]})
        self.launch_private(env={"FSM_FAKE_PRIVATE_FIX": "ok"})
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        note = [r for r in self.recs("note") if "followup" in r][-1]
        self.assertEqual((note["filed"], note["private"]), (True, True))


class TestPrivatePublishCheck(PrivateCase):
    """The check at publish, after the submit's check passed (#245 review)."""

    def assert_nothing_published(self):
        self.assertEqual(self.f.gh()["prs"], [])
        heads = git(self.f.remote, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()
        self.assertEqual(heads, ["develop"])

    def slice_reasons(self):
        return [r.get("reason") for r in self.recs("slice_transition") if r["slice"] == 1]

    def test_a_guard_file_removed_after_the_submit_publishes_nothing(self):
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n\nfunc Hello() string { return \"hello\" }\n"),
             submit(1, subject="src: say hello", claim="Adds Hello().\n")],
            [BLOCKED],
        ], "validate_hooks": {"0": [{"guard": "remove"}]}})
        self.launch_private()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out + self.debug())
        self.assert_nothing_published()
        self.assertIn("guard_unavailable", self.slice_reasons())
        rejected = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("Public-text check unavailable", rejected)
        self.assertNotIn("plain text", rejected)        # not the owner's words at fault
        self.assert_nothing_private_is_public()

    def test_a_check_that_cannot_run_at_submit_is_guard_unavailable(self):
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n\nfunc Hello() string { return \"hello\" }\n"),
             {"op": "guard", "guard": "remove"},
             submit(1, subject="src: say hello", claim="Adds Hello().\n", expect=1),
             BLOCKED],
        ]})
        self.launch_private()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out + self.debug())
        self.assert_nothing_published()
        self.assertEqual(self.slice_reasons()[-1], "guard_unavailable")
        self.assertNotIn("public_text_refused", self.slice_reasons())
        rejected = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("could not run on the host", rejected)
        self.assertIn("do not reword it", rejected)
        self.assertNotIn("submit again later", rejected)
        self.assert_nothing_private_is_public()

    def test_a_deny_word_in_a_name_public_on_develop_does_not_count(self):
        self.f.commit_on("develop", {"src/unauthorized_handler.go":
                                     "package src\n\n// Reject unauthorized callers.\nvar A = 1\n"})
        self.f.plan({"owner": [
            [write("src/unauthorized_handler.go",
                   "package src\n\nvar A = 2\n\n// Reject unauthorized callers.\n"),
             submit(1, subject="src: set A to 2", claim="Sets A to 2.\n")],
            [DONE],
        ]})
        self.launch_private()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        self.assertNotIn("public_text_refused", self.slice_reasons())
        self.assert_nothing_private_is_public()

    def test_the_same_tree_is_checked_again_after_the_guard_is_repaired(self):
        # the guard file goes away while the slice is validated: the publish
        # check cannot run (guard_unavailable, the round has a snapshot)
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n\nfunc Hello() string { return \"hello\" }\n"),
             submit(1, subject="src: say hello", claim="Adds Hello().\n")],
            # a person repaired the file; the same tree, the same words:
            # a new round, not "no change"
            [{"op": "guard", "guard": "restore"},
             submit(1, subject="src: say hello", claim="Adds Hello().\n")],
            [DONE],
        ], "validate_hooks": {"0": [{"guard": "remove"}]}})
        self.launch_private()
        pr = self.wait_pr(1)
        self.assertIn("guard_unavailable", self.slice_reasons())
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        self.assert_nothing_private_is_public()

    def test_a_binary_file_is_checked_and_published(self):
        png = "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        self.f.plan({"owner": [
            [{"op": "write_hex", "path": "web/icon.png", "hex": png},
             submit(1, subject="web: add an icon", claim="Adds the icon.\n")],
            [DONE],
        ]})
        self.launch_private()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        self.assertNotIn("diff_unreadable", self.slice_reasons())
        self.assert_nothing_private_is_public()

    def test_a_hit_that_appears_only_at_publish_in_every_package_name_is_refused(self):
        # the term is added to the check data while the slice is validated:
        # the submit's check passed, the publish check refuses the only package
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n\nfunc Hello() string { return \"hello\" }\n"),
             submit(1, subject="src: add a greeting", claim="Adds Hello().\n")],
            [BLOCKED],
        ], "validate_hooks": {"0": [{"guard": "term", "term": "src"}]}})
        self.launch_private()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out + self.debug())
        self.assertIn("public_text_refused", self.slice_reasons())
        self.assert_nothing_published()
        rejected = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("src", rejected)
        # the term is in rejected.md only: not in the state, not in the log
        notes = [r["public_text_refused"] for r in self.recs("note") if "public_text_refused" in r]
        self.assertEqual([sorted({h["kind"] for h in n}) for n in notes], [["item_term"]])
        self.assertNotIn('"term"', (self.run_dir / "state.jsonl").read_text())
        self.assert_nothing_private_is_public()

    def test_a_package_name_that_hits_is_left_out_and_the_others_are_shown(self):
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n\nfunc Hello() string { return \"hello\" }\n"),
             write("lib/x.go", "package lib\n\nfunc X() int { return 1 }\n"),
             submit(1, subject="src: add a greeting", claim="Adds Hello().\n")],
            [DONE],
        ], "validate_hooks": {"0": [{"guard": "term", "term": "src"}]}})
        self.launch_private()
        pr = self.wait_pr(1)
        self.assertEqual(pr["title"], "lib: update lib and 1 more")
        self.assertIn("Packages changed: `lib` and 1 more.", pr["body"])
        self.assertIn("Files changed: 2.", pr["body"])
        self.assertNotIn("src", pr["body"])
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())

    def test_a_judge_verdict_file_name_in_the_claim_is_refused(self):
        vdir = self.memory / "areas" / "steward" / "epics" / str(N) / "verdicts"
        vdir.mkdir(parents=True)
        (vdir / "2026-12-20-keep-entries-in-store.md").write_text("decided\n")
        self.f.plan({"owner": [
            [write("src/hello.go", "package src\n\nfunc Hello() string { return \"hello\" }\n"),
             submit(1, subject="src: say hello",
                    claim="## Judge verdicts used\n- keep-entries-in-store\n", expect=1),
             submit(1, subject="src: say hello", claim="## Judge verdicts used\n1\n")],
            [DONE],
        ]})
        self.launch_private()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        self.assertIn("item_term", self.submits()[0]["output"] + json.dumps(
            [r for r in self.recs("note") if "public_text_refused" in r]))
        self.assertNotIn("keep-entries-in-store", self.everything_public())


MARK1 = "Zk41 unique marker sentence about round one."
MARK2 = "Zk42 unique marker sentence about round two."
SUBJ1 = "src: zqsubjectone"
SUBJ2 = "lib: zqsubjecttwo"


class TestNeutralText(PrivateCase):
    """What the owner writes in a claim or a subject of a private run goes to
    the reviewer only. GitHub gets a fixed form made by the host."""

    def sent_to_github(self):
        text = self.everything_public()
        for r in self.f.records("gh"):
            text += "\n" + json.dumps(r)
        return text

    def assert_no_marker(self, *marks):
        text = self.sent_to_github()
        for mark in marks:
            self.assertNotIn(mark, text)
            self.assertNotIn(mark.lower(), text.lower())

    def two_rounds(self, env=None):
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n\nvar A = 1\n"),
             submit(1, subject=SUBJ1, claim=MARK1 + "\n"),
             {"op": "wait_pr", "slice": 1},
             write("lib/b.go", "package lib\n\nvar B = 2\n"),
             submit(1, subject=SUBJ2, claim=MARK2 + "\n")],
            [DONE],
        ]})
        self.launch_private(env=env)

    def test_round_one_sends_no_word_of_the_claim_or_the_subject(self):
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n\nvar A = 1\n"),
             submit(1, subject=SUBJ1, claim=MARK1 + "\n")],
            [DONE],
        ]})
        self.launch_private()
        pr = self.wait_pr(1)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        self.assert_no_marker(MARK1, "zqsubjectone")
        head = self.f.remote_head(f"feature/slice-{TOKEN}-1")
        msg = git(self.f.remote, "log", "-1", "--format=%B", head)
        self.assertTrue(msg.startswith("src: update src\n"), msg)
        self.assertEqual(pr["title"], "src: update src")
        self.assertNotIn(MARK1, pr["body"])

    def test_round_two_replaces_the_body_and_the_title_with_the_new_fixed_form(self):
        self.two_rounds()
        self.wait_for("round 2 on the pull request",
                      lambda: len(self.recs("slice_published")) == 2 and self.open_pr(1))
        pr = self.open_pr(1)
        self.assertEqual(pr["title"], "lib: update lib, src")
        self.assertTrue(pr["body"].startswith("Packages changed: `lib`, `src`.\nFiles changed: 2.\n"),
                        pr["body"])
        self.assertTrue(pr["body"].rstrip().endswith("Slice 1."), pr["body"])
        self.assertEqual(len(pr["comments"]), 1)
        comment = pr["comments"][0]["body"]
        self.assertIn("## Slice round 2", comment)
        self.assertIn("Files changed: 2.", comment)
        head = self.f.remote_head(f"feature/slice-{TOKEN}-1")
        self.assertTrue(git(self.f.remote, "log", "-1", "--format=%B", head).startswith(
            "lib: update lib, src\n"))
        self.assert_no_marker(MARK1, MARK2, "zqsubjectone", "zqsubjecttwo")
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        self.assert_no_marker(MARK1, MARK2, "zqsubjectone", "zqsubjecttwo")

    def test_a_publish_that_crashed_between_the_title_and_the_body_is_finished_once(self):
        self.two_rounds(env={"FSM_FAKE_GH_KILL_ON": "pr-title-after"})
        rc, out = self.finish()
        self.assertEqual(rc, -9, out)
        pr = [p for p in self.f.gh()["prs"] if p["state"] == "OPEN"][0]
        self.assertEqual(pr["title"], "lib: update lib, src")      # replaced, then the crash
        self.assertNotIn("`lib`", pr["body"])                       # the body is still round 1
        self.launch("resume", self.run_dir.name)
        self.wait_for("the replaced body", lambda: "`lib`, `src`" in self.open_pr(1)["body"])
        self.wait_for("round 2 recorded", lambda: len(self.recs("slice_published")) == 2)
        pr = self.open_pr(1)
        self.assertEqual(pr["title"], "lib: update lib, src")
        self.assertEqual(len(pr["comments"]), 1)
        self.assertIn("## Slice round 2", pr["comments"][0]["body"])
        self.assert_no_marker(MARK1, MARK2, "zqsubjectone", "zqsubjecttwo")
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())

    def test_a_directory_that_exists_in_the_base_may_have_a_deny_word_in_its_name(self):
        # the name is public already (in the base): the owner cannot reword it
        self.f.commit_on("develop", {"unauthorized/base.go": "package unauthorized\n"})
        self.f.plan({"owner": [
            [write("unauthorized/base.go", "package unauthorized\n\nvar X = 1\n"),
             submit(1, subject="src: change base")],
            [DONE],
        ]})
        self.launch_private()
        pr = self.wait_pr(1)
        self.assertEqual(pr["title"], "unauthorized: update unauthorized")
        self.assertIn("`unauthorized`", pr["body"])
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())

    def test_names_that_hit_together_fall_back_to_the_generic_form(self):
        # each name is plain alone; the title that joins them hits the check
        # data (a term made of two directory names)
        self.f.plan({"owner": [
            [write("alpha/a.go", "package alpha\n\nvar A = 1\n"),
             write("omega/b.go", "package omega\n\nvar B = 1\n"),
             submit(1, subject="alpha: add a")],
            [DONE],
        ], "validate_hooks": {"0": [{"guard": "term", "term": "update alpha omega"}]}})
        self.launch_private()
        pr = self.wait_pr(1)
        self.assertEqual(pr["title"], "repo: update files")
        self.assertNotIn("alpha", pr["body"])
        self.assertIn("Files changed: 2.", pr["body"])
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())

    def test_a_publish_that_crashed_after_the_body_still_posts_the_round_comment_once(self):
        # the body of the pull request already holds this round's run line, so a
        # retry must not take the pull request for one that this publish created
        self.two_rounds(env={"FSM_FAKE_GH_KILL_ON": "pr-body-after"})
        rc, out = self.finish()
        self.assertEqual(rc, -9, out)
        pr = [p for p in self.f.gh()["prs"] if p["state"] == "OPEN"][0]
        self.assertIn("`lib`, `src`", pr["body"])
        self.assertEqual(pr["comments"], [])
        self.launch("resume", self.run_dir.name)
        self.wait_for("the round comment", lambda: self.open_pr(1) and self.open_pr(1)["comments"])
        self.wait_for("round 2 recorded", lambda: len(self.recs("slice_published")) == 2)
        pr = self.open_pr(1)
        self.assertEqual(len(pr["comments"]), 1)
        self.assertIn("## Slice round 2", pr["comments"][0]["body"])
        self.assert_no_marker(MARK1, MARK2, "zqsubjectone", "zqsubjecttwo")
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())

    def test_a_comment_that_tells_what_the_code_did_before_is_refused_at_submit(self):
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n\n// Until now the value was global; it is per call.\nvar A = 1\n"),
             submit(1, subject="src: add a", expect=1),
             write("src/a.go", "package src\n\n// The value is per call.\nvar A = 1\n"),
             submit(1, subject="src: add a")],
            [DONE],
        ]})
        self.launch_private()
        pr = self.wait_pr(1)
        rejected = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("say only what the code does now", rejected)
        self.assertIn("src/a.go line 3", rejected)
        notes = [r["public_text_refused"] for r in self.recs("note") if "public_text_refused" in r]
        self.assertEqual([sorted({h["kind"] for h in n}) for n in notes], [["old_behaviour"]])
        self.assertNotIn("Until now", json.dumps(notes))
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        self.assertEqual([x["exit"] for x in self.submits()], [1, 0])

    def test_the_reviewer_gets_the_claim_through_the_private_file(self):
        self.two_rounds()
        self.wait_for("round 2 on the pull request",
                      lambda: len(self.recs("slice_published")) == 2 and self.open_pr(1))
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out + self.debug())
        import private_review
        saved = os.environ.get("CFGMS_FSM_RUNS_DIR")
        os.environ["CFGMS_FSM_RUNS_DIR"] = str(self.run_dir.parent)
        try:
            first = [r for r in self.recs("slice_published") if r.get("round") == 1][0]
            second = [r for r in self.recs("slice_published") if r.get("round") == 2][0]
            res1 = private_review.write_claim_file(TOKEN, ITEM, "1", first["sha"])
            self.assertNotIn(MARK2, Path(res1[5:]).read_text())
            res = private_review.write_claim_file(TOKEN, ITEM, "1", second["sha"])
        finally:
            if saved is None:
                os.environ.pop("CFGMS_FSM_RUNS_DIR")
            else:
                os.environ["CFGMS_FSM_RUNS_DIR"] = saved
        self.assertTrue(res.startswith("file:"), res)
        text = Path(res[5:]).read_text()
        self.assertIn(MARK1, text)
        self.assertIn(MARK2, text)
        self.assertIn(SUBJ1, text)
        self.assertIn(SUBJ2, text)
        self.assertLess(text.index(MARK1), text.index(MARK2))


class TestPrivateGates(PrivateCase):
    def refused(self, *args, **kw):
        self.launch_private(*args, **kw)
        rc, out = self.finish()
        reasons = [r["reason"] for r in self.recs("transition") if r["to"] == "REFUSED"]
        return rc, out, reasons

    def test_private_run_on_an_item_without_the_marker_is_refused(self):
        self.private_item(BODY.replace("<!-- private-security-draft -->\n", ""))
        rc, out, reasons = self.refused()
        self.assertEqual(reasons, ["private_run_unmarked_item"], out)
        self.assertEqual(self.f.gh()["prs"], [])

    def test_public_run_on_a_marked_item_is_refused(self):
        self.private_item(BODY, issue_num=900)
        self.launch()
        rc, out = self.finish()
        reasons = [r["reason"] for r in self.recs("transition") if r["to"] == "REFUSED"]
        self.assertEqual(reasons, ["private_item_public_run"], out)

    def test_private_item_with_an_issue_is_refused(self):
        self.private_item(BODY, issue_num=N)
        rc, out, reasons = self.refused()
        self.assertEqual(reasons, ["private_item_has_issue"], out)

    def test_a_board_work_key_that_is_not_the_token_is_refused(self):
        for value in ("", "abcdefgh"):
            with self.subTest(value=value):
                self.private_item(BODY, work_key=value)
                rc, out, reasons = self.refused()
                self.assertEqual(reasons[-1:], ["private_work_key_mismatch"], out)
                self.assertEqual(self.f.gh()["prs"], [])

    def test_protected_paths_section_is_refused(self):
        self.private_item(BODY + "\n## Protected Paths\n- `go.mod`\n")
        rc, out, reasons = self.refused()
        self.assertEqual(reasons, ["private_protected_paths"], out)

    def test_a_lease_other_than_the_token_lease_is_refused(self):
        rc, out, reasons = self.refused(extra=("--lease-key", f"epic-{N}"))
        self.assertEqual(reasons, ["private_lease_key"], out)

    def test_command_line_refuses_a_private_number_without_its_token(self):
        rc, out, run_id = self.f.cli("run", "epic", str(N), "--item-id", ITEM,
                                     "--canon-dir", str(self.canon), "--memory-dir", str(self.memory))
        self.assertNotEqual(rc, 0)
        self.assertIn("needs --private-token", out)
        self.assertIsNone(run_id)

    def test_command_line_refuses_a_token_of_another_number(self):
        rc, out, run_id = self.f.cli("run", "epic", "900", "--item-id", ITEM, "--private-token", TOKEN,
                                     "--canon-dir", str(self.canon), "--memory-dir", str(self.memory))
        self.assertNotEqual(rc, 0)
        self.assertIn("does not give this epic number", out)
        self.assertIsNone(run_id)



class TestPrivateResume(PrivateCase):
    def test_a_resumed_run_whose_run_json_lost_the_private_flag_stops(self):
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)], [DONE]]})
        self.launch_private()
        self.wait_pr(1)
        self.wait_for("the end of turn 1", lambda: self.recs("owner_turn_end"))
        self.proc.send_signal(signal.SIGTERM)
        rc, out = self.finish()
        self.assertEqual(rc, 75, out)
        run_id = self.run_dir.name
        rj = self.run_dir / "run.json"
        params = json.loads(rj.read_text())
        params.pop("private")
        params.pop("public_token")
        rj.write_text(json.dumps(params))
        prs_before = json.dumps(self.f.gh()["prs"], sort_keys=True)
        self.launch("resume", run_id)
        rc, out = self.finish()
        self.assertNotEqual(rc, 0, out)
        last = self.recs("transition")[-1]
        self.assertEqual((last["to"], last["reason"]), ("FAILED", "private_key_mismatch"))
        self.assertEqual(json.dumps(self.f.gh()["prs"], sort_keys=True), prs_before)
        heads = git(self.f.remote, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()
        self.assertEqual(sorted(heads), sorted(["develop", f"feature/slice-{TOKEN}-1"]))
        self.assert_nothing_private_is_public()


if __name__ == "__main__":
    unittest.main()
