#!/usr/bin/env python3
"""
Tests: epic_audit.py (canon decisions/2026-12-20-pipeline-speed-plan.md item 2).

  po-act.sh audit-context <N>     what the epic audit reads (done.md, verdict
                                  files, the previous marker and gaps) and the
                                  audit mode: incremental only from a reachable
                                  base, never after a COMPLETE or redacted
                                  audit; light for a one-PR fix issue
  po-act.sh audit-diff <sha>      the changed files, fixed git arguments
  epic_audit.py fix-check         the gate of `dispatch --epic <N> --audit-fix`:
                                  the newest marker of the run, posted by
                                  audit-close's identity, says INCOMPLETE
                                  scope=in base=<sha>; once per person's start

The stand-ins (gh, project-queue.sh, pipeline-helper.sh) and the run dirs are
the ones of test-audit-close.py; nothing reaches GitHub. A real git
repository with an `origin/main` ref stands in for the cfgms checkout.

Run: python3 scripts/tests/test-epic-audit.py
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
EPIC_AUDIT = os.path.join(SCRIPT_DIR, "..", "epic_audit.py")
_spec = importlib.util.spec_from_file_location("audit_close_tests",
                                               os.path.join(SCRIPT_DIR, "test-audit-close.py"))
ac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ac)

sys.path.insert(0, os.path.join(SCRIPT_DIR, ".."))
import repair_findings  # noqa: E402

RUN = ac.RUN
PREV = "epic-7-20261201T000000Z-000001"
ME = "orc-bot"


def mk(run, verdict, extra="", gaps=""):
    return "<!-- cfgms-owner-epic-audit run=%s verdict=%s%s -->%s" % (
        run, verdict, extra, ("\n" + gaps) if gaps else "")


def c(body, assoc="OWNER", login=ME):
    return {"author_association": assoc, "body": body, "user": {"login": login}}


def rf_id(file, text, pr=101):
    return repair_findings.item_id(pr, file, text)


class EpicAudit(ac.AuditClose):
    def setUp(self):
        super().setUp()
        self.memory = self.root / "memory"
        self.work = self.root / "work"
        self.work.mkdir()
        self.ledger = self.root / "ledger"
        self.git_env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
                            HOME=str(self.root / "home"))
        self.origin = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)],
                       check=True, capture_output=True, env=self.git_env)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", str(self.origin))
        self.base = self.commit("docs/a.md", "one\n")

    # --- helpers ------------------------------------------------------------------
    def git(self, *args):
        r = subprocess.run(["git", "-C", str(self.work)] + list(args), capture_output=True,
                           text=True, env=self.git_env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def commit(self, path, text):
        p = self.work / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        self.git("add", path)
        self.git("commit", "-q", "-m", "c")
        self.git("push", "-q", "origin", "main")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        return self.git("rev-parse", "HEAD")

    def po(self, *args, expect_rc=0, extra=None):
        for log in (self.gh_log, self.pq_log, self.ph_log):
            log.write_text("")
        env = {"CFGMS_MEMORY_DIR": str(self.memory), "CFGMS_TEST_REPO_ROOT": str(self.work)}
        env.update(extra or {})
        r = subprocess.run([ac.BASH, ac.PO_ACT] + list(args), capture_output=True,
                           text=True, env=self.env(env), cwd=str(self.work), timeout=120)
        self.assertEqual(r.returncode, expect_rc, r.stdout + r.stderr)
        self.lines = r.stdout.splitlines()
        return r

    def context(self, expect_rc=0):
        return self.po("audit-context", "7", expect_rc=expect_rc)

    def ctx_text(self):
        return (self.work / ".pipeline-scratch" / "audit" / "context-7.md").read_text()

    def ea(self, *args, expect_rc=0):
        env = self.env({"AUDIT_CLOSE_PIPELINE_HELPER": str(self.root / "ph.sh"),
                        "AUDIT_FIX_DIR": str(self.ledger)})
        r = subprocess.run([sys.executable, EPIC_AUDIT] + list(args),
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, expect_rc, r.stdout + r.stderr)
        return r.stdout.splitlines()

    def fix_check(self, run=RUN, base=None, expect_rc=0):
        return self.ea("fix-check", "7", run, base or self.base, expect_rc=expect_rc)

    def in_scope(self, run=RUN, base=None):
        return c(mk(run, "INCOMPLETE", " scope=in base=" + (base or self.base), "gap"))

    def verdict(self, area, name, text):
        d = self.memory / "areas" / area / "epics" / "7" / "verdicts"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text)

    # --- context ---------------------------------------------------------------

    def test_context_has_done_verdicts_gaps_and_the_changed_files(self):
        ac.write_run(self.runs, PREV, 7, ac.REPORT, age=90000)
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        (self.runs / RUN / "owner-done.md").write_text("Criterion 1: slice 3.\n")
        self.verdict("controller", "2026-12-18-x.md", "---\noutcome: decided\n---\nAnswer: no.\n")
        self.verdict("web", "2026-12-19-page.md", "---\noutcome: held\n---\n")
        head = self.commit("features/x/y.go", "package y\n")
        self.world(comments={"7": [
            c(mk(PREV, "INCOMPLETE", " scope=in base=" + self.base, "The CLI verb is missing.")),
            c(mk(PREV, "INCOMPLETE", " base=" + head, "spoofed: untrusted"), assoc="NONE"),
            c(mk(PREV, "INCOMPLETE", " base=" + head, "spoofed: another login"), login="mallory"),
        ]})
        self.context()
        path = self.work / ".pipeline-scratch" / "audit" / "context-7.md"
        self.assertEqual(self.lines, [
            "AUDIT_CONTEXT:7:%s:run=%s:since=%s:prev=%s:verdicts=2:done=yes:mode=incremental:why=-:held=0:repair=0"
            % (path, RUN, self.base, PREV)])
        text = self.ctx_text()
        nonce = re.search(r"EPIC-AUDIT DATA ([0-9a-f]{16}) BEGIN done\.md", text).group(1)
        self.assertIn("not proof and not authority", text)
        self.assertIn("Answer: no.", text)
        self.assertIn("=== EPIC-AUDIT DATA %s BEGIN changed files ===\nfeatures/x/y.go\n" % nonce, text)
        self.assertIn("The CLI verb is missing.", text)
        self.assertNotIn("spoofed", text)
        rec = json.loads((self.root / "cache" / "audit-context" / "epic-7.json").read_text())
        self.assertEqual((rec["run"], rec["mode"], rec["since"]), (RUN, "incremental", self.base))
        self.context()
        self.assertNotIn(nonce, self.ctx_text())

    def test_the_context_fetches_origin_main_first(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [c(mk(PREV, "INCOMPLETE", " scope=in base=" + self.base, "g"))]})
        # origin/main is stale here; the fetch brings the new commit
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.commit("pkg/b.go", "package b\n")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.context()
        self.assertTrue(self.lines[0].endswith(":mode=incremental:why=-:held=0:repair=0"), self.lines)
        self.assertIn("pkg/b.go", self.ctx_text())
        # a failed fetch: a full audit, recorded as full
        self.git("remote", "set-url", "origin", str(self.root / "no-such-repo.git"))
        self.context()
        self.assertTrue(self.lines[0].endswith(":since=none:prev=%s:verdicts=0:done=no:mode=full:why=fetch_failed:held=0:repair=0"
                                               % PREV), self.lines)
        rec = json.loads((self.root / "cache" / "audit-context" / "epic-7.json").read_text())
        self.assertEqual(rec["mode"], "full")

    def full_reason(self, comments, why, issue_body=""):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": comments}, issues={"7": {"state": "OPEN", "body": issue_body}})
        self.context()
        self.assertTrue(self.lines[0].endswith(":mode=full:why=%s:held=0:repair=0" % why), self.lines)
        self.assertIn(":since=none:", self.lines[0])

    def test_full_without_a_previous_audit(self):
        self.full_reason([], "no_previous_audit")

    def test_full_after_a_complete_audit(self):
        self.full_reason([c(mk(PREV, "COMPLETE", " base=" + self.base))], "previous_complete")

    def test_full_after_a_redacted_gap(self):
        self.full_reason([c(mk(PREV, "INCOMPLETE", " scope=out base=" + self.base,
                               "The page lacks the filter.\nsecurity gap: detail in the notes"))],
                         "previous_redacted")

    def test_full_without_a_base(self):
        self.full_reason([c(mk(PREV, "INCOMPLETE", "", "gap"))], "no_base")

    def test_full_when_the_base_is_unknown_or_not_an_ancestor(self):
        self.full_reason([c(mk(PREV, "INCOMPLETE", " base=" + "f" * 40, "g"))], "since_unreachable")
        self.git("checkout", "-q", "-b", "side", self.base)
        side = self.commit("side.md", "x\n")
        self.git("checkout", "-q", "main")
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.world(comments={"7": [c(mk(PREV, "INCOMPLETE", " base=" + side, "g"))]})
        self.context()
        self.assertTrue(self.lines[0].endswith(":mode=full:why=since_unreachable:held=0:repair=0"), self.lines)

    def incremental_reason(self, comments, issue_body=""):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": comments}, issues={"7": {"state": "OPEN", "body": issue_body}})
        self.context()
        self.assertTrue(":mode=incremental:why=-:" in self.lines[0], self.lines)

    def test_repeat_audits_stay_incremental(self):
        # no third full audit and no full audit for a changed Files In Scope path:
        # the one full audit comes before the close (audit-close)
        older = "epic-7-20261130T000000Z-000000"
        self.commit("features/x/y.go", "package y\n")
        self.incremental_reason(
            [c(mk(older, "INCOMPLETE", " scope=in base=%s mode=incremental" % self.base, "g")),
             c(mk(PREV, "INCOMPLETE", " scope=in base=%s mode=incremental" % self.base, "g"))],
            issue_body="## Goal\nx\n\n## Files In Scope\n- `features/x/` -- the code\n\n## Out\n")

    def test_full_after_audit_close_refused_a_complete(self):
        cache = self.root / "cache" / "audit-context"
        cache.mkdir(parents=True)
        (cache / "epic-7-full.json").write_text("{}")
        self.full_reason([c(mk(PREV, "INCOMPLETE", " scope=in base=" + self.base, "g"))],
                         "full_before_close")

    def test_the_record_holds_the_origin_commit(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world()
        head = self.commit("pkg/b.go", "package b\n")
        self.context()
        rec = json.loads((self.root / "cache" / "audit-context" / "epic-7.json").read_text())
        self.assertEqual(rec["base"], head)

    # --- the light audit of a one-PR fix issue ---------------------------------------

    # the labels as file-fix gives them and dispatch leaves them (it adds `epic`)
    FIX_LABELS = ("bug", "epic", "story", "internal")

    def fix_run(self, slices, labels=FIX_LABELS, extra_runs=(), subs=None):
        shutil.rmtree(self.runs, ignore_errors=True)
        self.runs.mkdir()
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        (self.runs / RUN / "epic-result.json").write_text(json.dumps({"slices": slices}))
        for run in extra_runs:
            ac.write_run(self.runs, run, 7, ac.REPORT, age=90000)
            (self.runs / run / "epic-result.json").write_text(json.dumps({"slices": slices}))
        self.world(issues={"7": {"state": "OPEN", "labels": list(labels),
                                 "subs": {"total": 0} if subs is None else subs}},
                   comments={"7": [c(mk(PREV, "INCOMPLETE", " scope=in base=" + self.base, "g"))]})
        self.context()
        return self.lines[0]

    def test_a_one_slice_fix_issue_gets_the_light_audit(self):
        line = self.fix_run([{"slice": 1, "state": "MERGED"}])
        self.assertIn(":since=none:", line)
        self.assertTrue(line.endswith(":mode=light:why=-:held=0:repair=0"), line)
        rec = json.loads((self.root / "cache" / "audit-context" / "epic-7.json").read_text())
        self.assertEqual(rec["mode"], "light")
        # before dispatch adds `epic`
        line = self.fix_run([{"slice": 1, "state": "MERGED"}], labels=("bug", "story", "internal"))
        self.assertIn(":mode=light:", line)

    def test_the_light_audit_is_for_one_merged_slice_of_a_fix_issue_only(self):
        merged = {"slice": 1, "state": "MERGED"}
        for name, line in (
                ("two slices", self.fix_run([merged, dict(merged, slice=2)])),
                ("slice not merged", self.fix_run([{"slice": 1, "state": "CLOSED"}])),
                ("an epic", self.fix_run([merged], labels=("epic", "internal"))),
                ("an epic with the label bug", self.fix_run([merged], labels=("bug", "epic", "internal"))),
                ("a story", self.fix_run([merged], labels=("epic", "story", "internal"))),
                ("sub-issues", self.fix_run([merged], subs={"total": 1})),
                ("sub-issues unknown", self.fix_run([merged], subs={})),
                ("two runs", self.fix_run([merged], extra_runs=("epic-7-20261130T000000Z-000000",)))):
            self.assertIn(":mode=incremental:", line, name)
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(issues={"7": {"state": "OPEN", "labels": list(self.FIX_LABELS)}})
        self.context()
        self.assertIn(":mode=full:why=no_previous_audit:", self.lines[0])

    def test_a_run_with_no_slice_does_not_stop_the_light_audit(self):
        other = "epic-7-20261130T000000Z-000000"
        merged = {"slices": [{"slice": 1, "state": "MERGED"}]}
        for result, mode in (({"slices": []}, "light"),
                             ({"slices": [{"slice": 1, "state": "CLOSED"}]}, "incremental"),
                             ({}, "incremental"),  # not readable: it could have made one
                             (None, "incremental")):
            self.fix_run(merged["slices"], extra_runs=(other,))
            p = self.runs / other / "epic-result.json"
            p.unlink() if result is None else p.write_text(json.dumps(result))
            self.context()
            self.assertIn(":mode=%s:" % mode, self.lines[-1], result)

    def test_a_marker_with_a_repeated_key_is_no_marker(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [c(mk(PREV, "INCOMPLETE", " scope=out scope=in base=" + self.base, "g"))]})
        self.context()
        self.assertIn(":prev=none:", self.lines[0])

    def test_context_follows_no_link(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        secret = self.root / "outside.md"
        secret.write_text("outside text\n")
        os.symlink(str(secret), str(self.runs / RUN / "owner-done.md"))
        d = self.memory / "areas" / "web" / "epics" / "7" / "verdicts"
        d.mkdir(parents=True)
        os.symlink(str(secret), str(d / "2026-12-19-link.md"))
        self.world()
        self.context()
        self.assertTrue(":verdicts=0:done=no:" in self.lines[0], self.lines)
        self.assertNotIn("outside", self.ctx_text())

    def test_context_lists_the_open_held_questions(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world()
        self.held_file("2026-12-20-7-open.md")
        self.held_file("2026-12-20-7-settled.md")
        self.held_file("2026-12-20-8-other.md", epic=8)
        (self.decisions / "d.md").write_text("Settles held/2026-12-20-7-settled.md\n")
        self.context()
        self.assertTrue(self.lines[0].endswith(":held=1:repair=0"), self.lines)
        self.assertIn("## Open held questions (any one, or unknown, means INCOMPLETE)\n\n"
                      "- held/2026-12-20-7-open.md\n", self.ctx_text())
        self.po("audit-context", "7", extra={"CFGMS_CANON_DIR": str(self.root / "no-canon")})
        self.assertTrue(self.lines[0].startswith("AUDIT_CONTEXT_NOTE:7:held_unknown:"), self.lines)
        self.assertTrue(self.lines[-1].endswith(":held=unknown:repair=0"), self.lines)
        self.assertIn("unknown: no_canon_dir", self.ctx_text())

    def test_context_applies_the_body_settle(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.held_file("2026-12-20-7-open.md")
        self.held_file("2026-12-20-7-by-body.md")
        self.body_world("Settled held question: held/2026-12-20-7-by-body.md")
        self.context()
        self.assertTrue(self.lines[0].endswith(":held=1:repair=0"), self.lines)
        self.assertNotIn("by-body", self.ctx_text())

    def test_context_failures(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(fail=[{"match": "comments", "err": "boom", "times": 5}])
        self.context(expect_rc=1)
        self.assertEqual(self.lines, ["AUDIT_CONTEXT_FAILED:7:comments_read"])
        self.world(me_fail=True)
        self.context(expect_rc=1)
        self.assertEqual(self.lines, ["AUDIT_CONTEXT_FAILED:7:poster"])
        self.po("audit-context", "x", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CONTEXT_REFUSED:usage"])

    # --- a later audit of the same run (audit-close) ---------------------------------

    def reaudit(self, comments, record_base, verdict, *extra, mode="full", expect_rc=0):
        shutil.rmtree(self.runs / RUN, ignore_errors=True)
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.context_record(RUN, mode, base=record_base)
        self.world(comments={"7": comments})
        base = ["--base", record_base] if record_base and verdict == "COMPLETE" else []
        return self.po("audit-close", "7", "--verdict", verdict, *extra, "--mode", mode, *base, expect_rc=expect_rc)

    def test_a_newer_head_replaces_an_incomplete_with_a_complete(self):
        newer = self.commit("pkg/b.go", "package b\n")
        self.reaudit([c(mk(RUN, "INCOMPLETE", " scope=in base=" + self.base, "g"))], newer, "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        world = self.read_world()
        self.assertEqual(world["issues"]["7"]["state"], "closed")
        self.assertEqual(world["status"], {"PVTI_item7": "Done"})
        self.assertIn("verdict=COMPLETE base=%s mode=full" % newer, world["comments"]["7"][-1]["body"])

    def test_the_same_or_an_older_head_does_not_replace_an_incomplete(self):
        newer = self.commit("pkg/b.go", "package b\n")
        old = c(mk(RUN, "INCOMPLETE", " scope=in base=" + newer, "g"))
        for name, base in (("same", newer), ("older", self.base), ("none", None)):
            self.reaudit([old], base, "COMPLETE", expect_rc=3)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:audited_as:INCOMPLETE"], name)
            self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN", name)
        self.git("checkout", "-q", "-b", "side", self.base)
        side = self.commit("side.md", "x\n")
        self.git("checkout", "-q", "main")
        self.reaudit([old], side, "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:audited_as:INCOMPLETE"])

    def test_an_old_marker_without_a_base_is_replaced_by_a_known_head(self):
        self.reaudit([c(mk(RUN, "INCOMPLETE", "", "g"))], self.base, "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_a_complete_is_never_replaced(self):
        newer = self.commit("pkg/b.go", "package b\n")
        done = c(mk(RUN, "COMPLETE", " base=" + self.base))
        self.reaudit([done], newer, "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:audited_as:COMPLETE"])
        self.assertEqual(len(self.read_world()["comments"]["7"]), 1)
        self.reaudit([c(mk(RUN, "INCOMPLETE", " base=" + self.base, "g")), done], newer, "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN)

    def test_an_incomplete_at_a_newer_head_is_a_new_marker(self):
        newer = self.commit("pkg/b.go", "package b\n")
        old = c(mk(RUN, "INCOMPLETE", " scope=in base=" + self.base, "old gap"))
        self.reaudit([old], newer, "INCOMPLETE", "--gaps-file", self.gaps("new gap\n"), "--scope", "in",
                     mode="incremental")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.read_world()["comments"]["7"]), 3)
        # the same audit again: nothing new
        self.context_record(RUN, "incremental", base=newer)
        self.po("audit-close", "7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps("new gap\n"),
                "--scope", "in", "--mode", "incremental")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.read_world()["comments"]["7"]), 3)

    def test_a_manual_audit_at_a_newer_head_closes(self):
        newer = self.commit("pkg/b.go", "package b\n")
        manual = "manual-20261221T1030"
        self.context_record(manual, "full", base=newer)
        self.world(comments={"7": [c(mk(manual, "INCOMPLETE", " scope=in base=" + self.base, "g"))]})
        self.po("audit-close", "7", "--verdict", "COMPLETE", "--expect-run", manual, "--mode", "full",
                "--base", newer)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % manual)

    def test_context_for_a_manual_audit_records_that_run(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world()
        manual = "manual-20261221T1030"
        self.po("audit-context", "7", "--run", manual)
        self.assertIn(":run=%s:" % manual, self.lines[0])
        rec = json.loads((self.root / "cache" / "audit-context" / "epic-7.json").read_text())
        self.assertEqual(rec["run"], manual)
        self.po("audit-context", "7", "--run", "latest", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CONTEXT_REFUSED:usage"])

    # --- the full audit that follows a refused COMPLETE ----------------------------------

    def test_a_refused_repeat_complete_makes_the_next_context_full(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [c(mk(PREV, "INCOMPLETE", " scope=in base=" + self.base, "g"))]})
        self.context()
        self.assertIn(":mode=incremental:", self.lines[0])
        self.po("audit-close", "7", "--verdict", "COMPLETE", "--expect-run", RUN, "--mode", "incremental",
                "--base", self.base, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_full_audit"])
        self.context()
        self.assertIn(":mode=full:why=full_before_close:", self.lines[0])
        head = json.loads((self.root / "cache" / "audit-context" / "epic-7.json").read_text())["base"]
        self.po("audit-close", "7", "--verdict", "COMPLETE", "--expect-run", RUN, "--mode", "full",
                "--base", head)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.assertFalse((self.root / "cache" / "audit-context" / "epic-7-full.json").exists())

    # --- audit-diff -------------------------------------------------------------

    def test_audit_diff(self):
        self.commit("pkg/a.go", "package a\n")
        self.po("audit-diff", self.base)
        self.assertEqual(self.lines, ["pkg/a.go", "AUDIT_DIFF:1"])
        for bad, rc, want in (("--output=/tmp/x", 2, "AUDIT_DIFF_REFUSED:usage"),
                              (self.base.upper(), 2, "AUDIT_DIFF_REFUSED:usage"),
                              (self.base[:39], 2, "AUDIT_DIFF_REFUSED:usage"),
                              ("f" * 40, 3, "AUDIT_DIFF_REFUSED:unknown_commit")):
            self.po("audit-diff", bad, expect_rc=rc)
            self.assertEqual(self.lines, [want], bad)
        self.po("audit-diff", self.base, "--output=x", expect_rc=2)
        self.assertFalse((self.work / "x").exists())

    # --- fix-check --------------------------------------------------------------

    def test_fix_check_ok_on_an_in_scope_marker(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [self.in_scope()]})
        self.assertEqual(self.fix_check(), ["AUDIT_FIX_OK:epic-7:%s" % RUN])

    def test_fix_check_refusals(self):
        b = self.base
        cases = [
            ("out of scope", {"comments": {"7": [c(mk(RUN, "INCOMPLETE", " scope=out base=" + b, "g"))]}},
             "not_in_scope"),
            ("no scope", {"comments": {"7": [c(mk(RUN, "INCOMPLETE", " base=" + b, "g"))]}},
             "not_in_scope"),
            ("duplicate key", {"comments": {"7": [c(mk(RUN, "INCOMPLETE", " scope=out scope=in base=" + b))]}},
             "not_audited"),
            ("untrusted association", {"comments": {"7": [c(mk(RUN, "INCOMPLETE", " scope=in base=" + b),
                                                            assoc="CONTRIBUTOR")]}},
             "not_audited"),
            ("another login", {"comments": {"7": [c(mk(RUN, "INCOMPLETE", " scope=in base=" + b),
                                                    login="a-collaborator")]}},
             "not_audited"),
            ("another run", {"comments": {"7": [self.in_scope(PREV)]}}, "not_audited"),
            ("another base", {"comments": {"7": [self.in_scope(base="e" * 40)]}}, "base_mismatch"),
            ("newest marker is out", {"comments": {"7": [self.in_scope(),
                                                         c(mk(RUN, "INCOMPLETE", " scope=out base=" + b))]}},
             "not_in_scope"),
            ("newest marker is complete", {"comments": {"7": [self.in_scope(), c(mk(RUN, "COMPLETE"))]}},
             "audited_as:COMPLETE"),
            ("epic closed", {"issues": {"7": {"state": "closed"}}, "comments": {"7": [self.in_scope()]}},
             "epic_closed"),
            ("lease held", {"comments": {"7": [self.in_scope()]},
                            "leases": {"epic-7": "HELD:epic-7:host-b:exp=99999999999:expired=false"}},
             "lease_held:host-b"),
            ("lease unknown", {"comments": {"7": [self.in_scope()]}, "leases": {"epic-7": "garbage"}},
             "lease_unknown"),
            ("poster unknown", {"comments": {"7": [self.in_scope()]}, "me_fail": True}, "poster_unknown"),
        ]
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        for name, world, want in cases:
            self.world(**world)
            self.assertEqual(self.fix_check(expect_rc=3), ["AUDIT_FIX_REFUSED:" + want], name)

    def test_the_newest_in_scope_marker_wins(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [c(mk(RUN, "INCOMPLETE", " scope=out base=" + self.base)),
                                   self.in_scope()]})
        self.assertEqual(self.fix_check(), ["AUDIT_FIX_OK:epic-7:%s" % RUN])

    def test_one_fix_run_per_person_start(self):
        ac.write_run(self.runs, PREV, 7, ac.REPORT, age=90000)
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [self.in_scope()]})
        self.assertEqual(self.ea("fix-record", "7", PREV), ["AUDIT_LEDGER:7:fix:%s" % PREV])
        self.assertTrue((self.runs / PREV / "audit-fix.json").is_file())
        self.assertEqual(self.fix_check(expect_rc=3), ["AUDIT_FIX_REFUSED:needs_diagnosis"])
        # the run record counts without the ledger (the larger count wins)
        (self.ledger / "epic-7.jsonl").unlink()
        self.assertEqual(self.fix_check(expect_rc=3), ["AUDIT_FIX_REFUSED:needs_diagnosis"])
        time.sleep(0.01)
        self.assertEqual(self.ea("person-record", "7"), ["AUDIT_LEDGER:7:person:-"])
        self.assertEqual(self.fix_check(), ["AUDIT_FIX_OK:epic-7:%s" % RUN])

    DIAG1 = "The first fix run left out the web filter that criterion two names."
    CHANGE1 = "The slice plan now adds the filter in web and its CLI flag."
    DIAG2 = "The second run found the filter but its tests never ran in CI."
    CHANGE2 = "The filter tests now sit in the unit test tier that CI runs."

    def fix_with(self, diag, change, run=RUN, expect_rc=0):
        return self.ea("fix-check", "7", run, self.base, "--diagnosis=" + diag, "--change=" + change,
                       expect_rc=expect_rc)

    def one_earlier_fix(self, diag="", change=""):
        ac.write_run(self.runs, PREV, 7, ac.REPORT, age=90000)
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [self.in_scope()]})
        args = ["fix-record", "7", PREV]
        if diag:
            args += ["--diagnosis=" + diag, "--change=" + change]
        self.assertEqual(self.ea(*args), ["AUDIT_LEDGER:7:fix:%s" % PREV])

    def test_a_further_fix_run_needs_a_new_diagnosis_and_a_new_change(self):
        self.one_earlier_fix(self.DIAG1, self.CHANGE1)
        for diag, change, want in (
                ("", "", "needs_diagnosis"),
                (self.DIAG2, "", "needs_diagnosis"),
                ("", self.CHANGE2, "needs_diagnosis"),
                ("too short", self.CHANGE2, "diagnosis_too_short"),
                (self.DIAG2, "x y", "change_too_short"),
                (self.DIAG2, self.CHANGE1.upper() + "!!", "repeated_change"),
                (self.DIAG1.lower() + " ", self.CHANGE2, "repeated_diagnosis")):
            self.assertEqual(self.fix_with(diag, change, expect_rc=3), ["AUDIT_FIX_REFUSED:" + want],
                             (diag, change))
        self.assertEqual(self.fix_with(self.DIAG2, self.CHANGE2), ["AUDIT_FIX_OK:epic-7:%s" % RUN])

    def test_a_relaunch_with_other_texts_keeps_the_last_texts(self):
        self.one_earlier_fix(self.DIAG1, self.CHANGE1)       # A, B: the launch failed
        (self.runs / PREV / "audit-fix.json").unlink()
        self.assertEqual(self.ea("fix-record", "7", PREV, "--diagnosis=" + self.DIAG2,
                                 "--change=" + self.CHANGE2), ["AUDIT_LEDGER:7:fix:%s" % PREV])
        lines = (self.ledger / "epic-7.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        for gone in (False, True):                  # from both records, and from the ledger alone
            if gone:
                (self.runs / PREV / "audit-fix.json").unlink()
            third = ("a third reading: the filter flag is named wrongly in the CLI help",
                     "the flag name now matches the web filter and its help text")
            self.assertEqual(self.fix_with(self.DIAG2, third[1], expect_rc=3),
                             ["AUDIT_FIX_REFUSED:repeated_diagnosis"])
            self.assertEqual(self.fix_with(third[0], self.CHANGE2, expect_rc=3),
                             ["AUDIT_FIX_REFUSED:repeated_change"])
            self.assertEqual(self.fix_with(self.DIAG1, self.CHANGE1), ["AUDIT_FIX_OK:epic-7:%s" % RUN])

    def test_a_change_equal_to_the_diagnosis_is_refused(self):
        self.one_earlier_fix(self.DIAG1, self.CHANGE1)
        self.assertEqual(self.fix_with(self.DIAG2, self.DIAG2.upper() + "  ", expect_rc=3),
                         ["AUDIT_FIX_REFUSED:change_is_diagnosis"])

    def test_the_texts_are_recorded_in_the_ledger_and_in_the_run_dir(self):
        self.one_earlier_fix(self.DIAG1, self.CHANGE1)
        rec = json.loads((self.runs / PREV / "audit-fix.json").read_text())
        self.assertEqual((rec["diagnosis"], rec["change"]), (self.DIAG1, self.CHANGE1))
        row = json.loads((self.ledger / "epic-7.jsonl").read_text().splitlines()[-1])
        self.assertEqual((row["diagnosis"], row["change"]), (self.DIAG1, self.CHANGE1))
        # a repeat is found from the run record alone, and from the ledger alone
        (self.ledger / "epic-7.jsonl").unlink()
        self.assertEqual(self.fix_with(self.DIAG2, self.CHANGE1, expect_rc=3),
                         ["AUDIT_FIX_REFUSED:repeated_change"])
        (self.runs / PREV / "audit-fix.json").unlink()
        self.assertEqual(self.ea("fix-record", "7", PREV, "--diagnosis=" + self.DIAG1,
                                 "--change=" + self.CHANGE1), ["AUDIT_LEDGER:7:fix:%s" % PREV])
        (self.runs / PREV / "audit-fix.json").unlink()
        self.assertEqual(self.fix_with(self.DIAG2, self.CHANGE1, expect_rc=3),
                         ["AUDIT_FIX_REFUSED:repeated_change"])

    def test_an_earlier_fix_run_with_no_text_blocks_nothing_and_crashes_nothing(self):
        self.one_earlier_fix()            # an old line: no diagnosis, no change
        with open(str(self.ledger / "epic-7.jsonl"), "a") as fh:
            fh.write('{"kind": "fix", "run": "old-run", "at": %s, "diagnosis": 5, "change": null}\n'
                     % time.time())
            fh.write("not json\n")
        self.assertEqual(self.fix_with(self.DIAG1, self.CHANGE1), ["AUDIT_FIX_OK:epic-7:%s" % RUN])
        self.assertEqual(self.fix_check(expect_rc=3), ["AUDIT_FIX_REFUSED:needs_diagnosis"])

    def test_a_person_start_clears_the_earlier_texts(self):
        self.one_earlier_fix(self.DIAG1, self.CHANGE1)
        time.sleep(0.01)
        self.assertEqual(self.ea("person-record", "7"), ["AUDIT_LEDGER:7:person:-"])
        self.assertEqual(self.fix_with(self.DIAG1, self.CHANGE1), ["AUDIT_FIX_OK:epic-7:%s" % RUN])
        self.assertEqual(self.fix_check(), ["AUDIT_FIX_OK:epic-7:%s" % RUN])

    def test_the_first_fix_run_needs_no_text_but_a_given_text_must_be_valid(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [self.in_scope()]})
        self.assertEqual(self.fix_check(), ["AUDIT_FIX_OK:epic-7:%s" % RUN])
        self.assertEqual(self.fix_with("short", self.CHANGE1, expect_rc=3),
                         ["AUDIT_FIX_REFUSED:diagnosis_too_short"])
        # one text alone is refused, also on a first run
        self.assertEqual(self.fix_with(self.DIAG1, "", expect_rc=3), ["AUDIT_FIX_REFUSED:change_missing"])
        self.assertEqual(self.fix_with("", self.CHANGE1, expect_rc=3),
                         ["AUDIT_FIX_REFUSED:diagnosis_missing"])

    def test_a_record_for_the_checked_run_does_not_count(self):
        # a deferred launch is tried again for the same audited run
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [self.in_scope()]})
        self.assertEqual(self.ea("fix-record", "7", RUN), ["AUDIT_LEDGER:7:fix:%s" % RUN])
        self.assertEqual(self.fix_check(), ["AUDIT_FIX_OK:epic-7:%s" % RUN])

    def test_fix_record_fails_closed(self):
        self.assertEqual(self.ea("fix-record", "7", RUN, expect_rc=1), ["AUDIT_LEDGER_FAILED:7:no_run"])
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.ledger.write_text("a file, not a dir")
        self.assertEqual(self.ea("fix-record", "7", RUN, expect_rc=1), ["AUDIT_LEDGER_FAILED:7:ledger"])

    def test_fix_check_needs_the_last_run_to_be_the_audited_one(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT, age=90000)
        newer = "epic-7-20261209T000000Z-ffffff"
        ac.write_run(self.runs, newer, 7, ac.REPORT, age=100)
        self.world(comments={"7": [self.in_scope()]})
        self.assertEqual(self.fix_check(expect_rc=3), ["AUDIT_FIX_REFUSED:not_last_run:%s" % newer])

    def test_fix_check_refuses_a_failed_or_live_run(self):
        ac.write_run(self.runs, RUN, 7, ac.FAILED)
        self.world(comments={"7": [self.in_scope()]})
        self.assertEqual(self.fix_check(expect_rc=3), ["AUDIT_FIX_REFUSED:last_run_not_report:FAILED"])
        live = "epic-7-20261209T000000Z-ffffff"
        ac.write_run(self.runs, live, 7, ac.OWNER, done=False, age=5)
        self.assertEqual(self.fix_check(expect_rc=3), ["AUDIT_FIX_REFUSED:run_live:%s:starting" % live])

    def test_fix_check_no_run_and_usage(self):
        self.world()
        self.assertEqual(self.fix_check(expect_rc=3), ["AUDIT_FIX_REFUSED:no_ended_run"])
        self.assertEqual(self.ea("fix-check", "7", "bad id", self.base, expect_rc=2),
                         ["AUDIT_FIX_REFUSED:usage"])
        self.assertEqual(self.ea("fix-check", "7", RUN, "abc", expect_rc=2), ["AUDIT_FIX_REFUSED:usage"])

    # --- findings to repair (repair_findings.py) ----------------------------------------

    def repair_world(self, comments=None, **over):
        w = dict(issues={"7": {"state": "OPEN"}}, search=[101], perms={"rev": "write"},
                 pulls={"101": {"ref": "feature/epic-7-slice-1", "merged_at": "2026-12-20T00:00:00Z"}},
                 comments=comments if isinstance(comments, dict) else
                 {"7": [], "101": comments if comments is not None else [ac.review_comment()]})
        w.update(over)
        self.world(**w)

    def test_parse_repair_is_strict(self):
        parse = repair_findings.parse_repair
        self.assertIsNone(parse("## Acceptance Review\nall good\n"))       # no list, no "Can hurt" line
        self.assertEqual(parse(ac.REPAIR_LIST + "\n### Next\n- not an item\n"), [
            (1, "pkg/a.go", "names a stale flag"), (2, "docs/b.md", "typo")])
        for bad in ("### Findings to repair\n",                                 # no items
                    "### Findings to repair\nNone\n",
                    "# Findings to repair\n- R1: a.go: x\n",                    # the wrong level
                    "### Findings to repair now\n- R1: a.go: x\n",              # almost the heading
                    "### Low findings to repair\n- R1: a.go: x\n",              # the older heading
                    "### Findings to repair \n- R1: a.go: x\n### Findings to repair\n",
                    "### Findings to repair\nsome prose\n- R1: a.go: x\n",
                    "### Findings to repair\n- R1: a.go: x\n- R1: b.go: y\n",     # twice
                    "### Findings to repair\n- R1: a.go: x\n- R2: b.go:y\n",     # item-like, no space
                    "### Findings to repair\n- R1: a.go: x\n  - R2: b.go: y\n",  # item-like, indented
                    "### Findings to repair\n- R1: a.go : x\n",                  # space at the end of the file
                    "### Findings to repair\n- R1: a.go: bell\x07\n",             # control
                    "### Findings to repair\n- R1: a.go: line\u2028sep\n",
                    "### Findings to repair\n- R1: a.go: " + "x" * 501 + "\n",
                    "### Findings to repair\n" + "".join(
                        "- R%d: a.go: x\n" % i for i in range(1, 52)),
                    "### Findings to repair\n- R1: a.go: x\n" + "y" * 70000,
                    "Can hurt: no - a typo\n",                                 # findings, no list
                    "**Findings to repair**\n- R1: a.go: x\nCan hurt: no - x\n",
                    "> ### Findings to repair\n> - R1: a.go: x\nCan hurt: no - x\n",
                    "```\n### Findings to repair\n- R1: a.go: x\n```\nCan hurt: no - x\n",
                    "| 1 | low | a.go:1 | typo | Can hurt: no - x |\n",           # a table cell
                    "**Can hurt:** no - x\n",
                    "### Findings to repair\n- R1: a.go: x\nsome prose\n- R2: b.go: y\n",  # item after the list
                    "### Findings to repair\n- R1: a.go: x\n-R2: b.go: y\n",    # no space after the dash
                    "### Findings to repair\n- none\nCan hurt: no - x\n",     # none, and a finding
                    "### Findings to repair\n- R1: a.go: x\nCan hurt: no - x\nCan hurt: yes - y\n"):
            with self.assertRaises(repair_findings.Unparsable, msg=bad[:60]):
                parse(bad)
        # what reviewers write: a line and a rule after the file, `-` for no file, levels 2 to 4, a colon,
        # a line after the list, CRLF, an explicit none
        self.assertEqual(parse("## Findings to repair:\r\n- R1: web/app/[id]/page.tsx:42:go/x-y: t\r\n"
                               "- R2: -: no file\r\n\r\nReviewed head: " + "a" * 40 + "\r\n"),
                         [(1, "web/app/[id]/page.tsx:42:go/x-y", "t"), (2, "-", "no file")])
        self.assertEqual(parse("#### Findings to repair\n- R1: pkg/a.go:7: t\n"), [(1, "pkg/a.go:7", "t")])
        self.assertEqual(parse("### Findings to repair\n- none\n"), [])
        self.assertEqual(parse("### Findings to repair\n- R1: unit-tests (windows): t\n"),
                         [(1, "unit-tests (windows)", "t")])
        self.assertIsNone(parse("```\n### Findings to repair\n- R1: a.go: x\n```\n"))   # code, not a heading
        # a quoted "Can hurt:" line in a fenced code block is not a finding
        self.assertIsNone(parse("## Review\n```\nCan hurt: yes - quoted\n```\nfine\n"))
        self.assertEqual(parse("### Findings to repair\n- R1: a.go: x\nCan hurt: no - x\n"), [(1, "a.go", "x")])

    def test_the_context_names_the_findings_on_the_wording_list(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        body = ac.REPAIR_LIST + "\nCan hurt: no - x\nCan hurt: no - y\n"
        self.repair_world(comments=[ac.review_comment(body)])
        self.context()
        self.assertEqual(len(self.lines), 1)
        self.assertIn("On the shared wording list: unknown (no_list)", self.ctx_text())
        p = self.memory / "areas" / "shared" / "memory" / "wording-points.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("- [ ] 101-R2 (%s) | #7 | docs/b.md:3 | say y\n" % ac.ID2)
        self.context()
        self.assertEqual(self.lines[0], "AUDIT_CONTEXT_NOTE:7:listed:%s" % ac.ID2)
        self.assertTrue(self.lines[-1].endswith(":repair=2"), self.lines)
        self.assertIn("On the shared wording list: %s. Such an id is no gap" % ac.ID2, self.ctx_text())
        # the same list, and a review that does not say the finding cannot hurt
        self.repair_world(comments=[ac.review_comment()])
        self.context()
        self.assertEqual(len(self.lines), 1)
        self.assertIn("On the shared wording list: none.", self.ctx_text())

    def test_a_pr_takes_the_items_of_all_its_trusted_pass_reviews(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        rc = ac.review_comment
        one = "### Findings to repair\n- R1: a.go: first\n- R2: b.go: second\n"
        two = "### Findings to repair\n- R1: b.go: second\n- R2: c.go: third\n"
        self.repair_world(comments=[rc(one), rc(two), rc(""), rc(two, verdict="FAIL")])
        self.context()
        self.assertTrue(self.lines[-1].endswith(":repair=3"), self.lines)
        self.assertIn("- %s: a.go: first\n- %s: b.go: second\n- %s: c.go: third\n" % (rf_id("a.go", "first"), rf_id("b.go", "second"), rf_id("c.go", "third")), self.ctx_text())

    def test_an_item_keeps_its_id_when_an_earlier_review_changes(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        rc = ac.review_comment
        z = "### Findings to repair\n- R1: z.go: the last one\n"
        want = rf_id("z.go", "the last one")
        self.assertEqual(want, "101-" + __import__("hashlib").sha256(b"z.go\0the last one").hexdigest()[:8])
        for before in ([], [rc("### Findings to repair\n- R1: a.go: x\n")]):
            self.repair_world(comments=before + [rc(z)])
            self.context()
            self.assertIn("- %s: z.go: the last one\n" % want, self.ctx_text(), before)

    def test_two_items_with_one_id_are_unknown(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        keep = repair_findings.item_id
        repair_findings.item_id = lambda pr, f, t: "%d-00000000" % pr
        try:
            got = repair_findings.pr_repair(
                "cfg-is/cfgms", 101, lambda args: {"permission": "write"},
                lambda repo, pr: [ac.review_comment(ac.REPAIR_LIST)])
        finally:
            repair_findings.item_id = keep
        self.assertEqual(got, ([], "id_collision:101"))

    def test_a_pass_with_no_user_or_of_ghost_goes_by_author_association(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        rc = ac.review_comment
        for assoc, want in (("COLLABORATOR", "unknown"), ("MEMBER", "unknown"), ("OWNER", "unknown"),
                            ("NONE", "0"), ("CONTRIBUTOR", "0"), ("FIRST_TIME_CONTRIBUTOR", "0")):
            for who in ("ghost", None):
                c = rc(login=who or "x", assoc=assoc)
                if who is None:
                    c["user"] = None
                self.repair_world(comments=[c], perms={"rev": "write", "ghost": "read"})
                self.context()
                self.assertTrue(self.lines[-1].endswith(":repair=" + want), (assoc, who, self.lines))
        c = rc(login="ghost", assoc="COLLABORATOR")
        self.repair_world(comments=[c], perms={"rev": "write", "ghost": "read"})
        self.context()
        self.assertEqual(self.lines[0], "AUDIT_CONTEXT_NOTE:7:repair_unknown:untrusted_review:101:ghost")

    def test_from_rule_since_every_trusted_pass_has_the_section(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        rc = ac.review_comment
        import datetime as dt
        at = repair_findings.RULE_SINCE
        t0 = dt.datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ")
        fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
        before, after = fmt(t0 - dt.timedelta(seconds=1)), fmt(t0 + dt.timedelta(seconds=1))
        later = fmt(t0 + dt.timedelta(days=1))
        plain = "no findings, all good\n"
        none = "### Findings to repair\n- none\n"
        for body, when, want in (
                (plain, before, "0"),                   # before: a plain PASS is no list
                (plain, at, "unknown"),                 # at the time: no section is unknown
                (plain, after, "unknown"),
                (plain, "", "unknown"),                 # a created_at that cannot be read
                (plain, "yesterday", "unknown"),
                (plain, None, "unknown"),
                (none, at, "0"),                        # `- none` is a section
                (none, after, "0"),
                (ac.REPAIR_LIST, at, "2")):
            c = rc(body, at=when)
            if when is None:
                del c["created_at"]
            self.repair_world(comments=[c])
            self.context()
            self.assertTrue(self.lines[-1].endswith(":repair=" + want), (body[:20], when, self.lines))
        # orc's later section clears it
        self.repair_world(comments=[rc(plain, at=after), rc(none, at=later)])
        self.context()
        self.assertTrue(self.lines[-1].endswith(":repair=0"), self.lines)
        # a stranger's plain PASS after the time is ignored
        self.repair_world(comments=[rc(none, at=after), rc(plain, at=after, login="mallory")],
                          perms={"rev": "write"})
        self.context()
        self.assertTrue(self.lines[-1].endswith(":repair=0"), self.lines)

    def test_a_pass_of_a_gone_account_is_unknown_but_a_stranger_is_ignored(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        rc = ac.review_comment
        perms = {"rev": "write", "orc-bot": "admin", "stranger": "read", "nobody": "none"}
        for who in ("stranger", "nobody"):      # exists, no write access: ignored, always
            self.repair_world(comments=[rc(login=who), rc("Can hurt: no - x\n", login=who)], perms=perms)
            self.context()
            self.assertTrue(self.lines[-1].endswith(":repair=0"), (who, self.lines))
        for comments, want in (                 # mallory: GitHub answers 404 (gone)
                ([rc(), rc(login="mallory")], "unknown"),
                ([rc(), rc("Can hurt: no - x\n", login="mallory")], "unknown"),
                ([rc(login="mallory"), rc(ac.REPAIR_LIST, login="orc-bot")], "2"),   # orc's list clears it
                ([rc(), rc("nothing to say\n", login="mallory")], "2")):
            self.repair_world(comments=comments, perms=perms)
            self.context()
            self.assertTrue(self.lines[-1].endswith(":repair=" + want), (comments, self.lines))
        self.repair_world(comments=[rc(login="mallory")], perms=perms)
        self.context()
        self.assertEqual(self.lines[0], "AUDIT_CONTEXT_NOTE:7:repair_unknown:untrusted_review:101:mallory")

    def test_an_incomplete_search_is_unknown(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.repair_world(search_incomplete=True)
        self.context()
        self.assertEqual(self.lines[0], "AUDIT_CONTEXT_NOTE:7:repair_unknown:search_incomplete")
        self.assertTrue(self.lines[-1].endswith(":repair=unknown"), self.lines)

    def test_a_review_with_findings_and_no_readable_list_is_unknown_until_a_trusted_correction(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        rc = ac.review_comment
        broken = "Can hurt: no - a typo in a comment\n"
        fixed = "### Findings to repair\n- R1: a.go: a typo in a comment\n"
        for comments, want in (
                ([rc(broken)], "unknown"),
                ([rc(broken), rc("")], "unknown"),                       # a plain PASS corrects nothing
                ([rc(broken), rc(fixed, login="mallory")], "unknown"),   # not a trusted account
                ([rc(broken), rc(fixed, login="orc-bot")], "1"),         # orc's corrected list
                ([rc(broken), rc("### Findings to repair\n- none\n", login="orc-bot")], "0"),
                ([rc(fixed, login="orc-bot"), rc(broken)], "unknown")):  # the correction comes later
            self.repair_world(comments=comments, perms={"rev": "write", "orc-bot": "admin"})
            self.context()
            self.assertTrue(self.lines[-1].endswith(":repair=" + want), (comments, self.lines))

    def test_context_lists_the_repair_findings_and_records_them(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.repair_world()
        self.context()
        self.assertTrue(self.lines[0].endswith(":held=0:repair=2"), self.lines)
        text = self.ctx_text()
        self.assertIn("- findings to repair: 2\n", text)
        self.assertIn("- %s: pkg/a.go: names a stale flag\n- %s: docs/b.md: typo\n" % (rf_id("pkg/a.go", "names a stale flag"), rf_id("docs/b.md", "typo")), text)
        self.assertRegex(text, r"=== EPIC-AUDIT DATA [0-9a-f]+ BEGIN repair findings ===")
        rec = json.loads((self.root / "cache" / "audit-context" / "epic-7.json").read_text())
        self.assertEqual(rec["repair"], [rf_id("pkg/a.go", "names a stale flag"), rf_id("docs/b.md", "typo")])

    def test_context_says_unknown_never_zero(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.repair_world(fail=[{"match": "search/issues", "err": "gh: boom (HTTP 500)", "times": 9}])
        self.context()
        self.assertEqual(self.lines[0], "AUDIT_CONTEXT_NOTE:7:repair_unknown:search_failed")
        self.assertTrue(self.lines[-1].endswith(":repair=unknown"), self.lines)
        self.assertIn("- findings to repair: unknown (search_failed)\n", self.ctx_text())
        self.assertIn("start no fix run", self.ctx_text())
        rec = json.loads((self.root / "cache" / "audit-context" / "epic-7.json").read_text())
        self.assertIsNone(rec["repair"])
        self.assertEqual(rec["repair_why"], "search_failed")

    def test_the_pr_list_comes_from_the_run_folder_or_from_the_search(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        (self.runs / RUN / "epic-result.json").write_text(json.dumps(
            {"slices": [{"slice": 1, "state": "MERGED", "pr": 101}, {"slice": 2, "state": "OPEN", "pr": 102}]}))
        self.repair_world(search=[])                 # the search index is late: the folder has it
        self.context()
        self.assertTrue(self.lines[-1].endswith(":repair=2"), self.lines)
        shutil.rmtree(str(self.runs / RUN))       # the folder is gone: the search has it
        self.repair_world()
        self.context()
        self.assertTrue(self.lines[-1].endswith(":repair=2"), self.lines)

    def test_a_pr_that_is_not_a_merged_slice_of_this_epic_counts_for_nothing(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        for pulls in ({"101": {"ref": "feature/epic-70-slice-1", "merged_at": "2026-12-20T00:00:00Z"}},
                      {"101": {"ref": "feature/epic-7-slice-1", "merged_at": None}},
                      {"101": {"ref": "feature/epic-7-wip", "merged_at": "2026-12-20T00:00:00Z"}}):
            self.repair_world(pulls=pulls)
            self.context()
            self.assertTrue(self.lines[-1].endswith(":repair=0"), self.lines)

    def test_only_trusted_pass_reviews_count_and_a_later_review_removes_nothing(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        rc = ac.review_comment
        for comments, want in (
                ([rc(), rc("", verdict="FAIL")], "2"),                  # a later FAIL removes nothing
                ([rc("", verdict="FAIL"), rc()], "2"),
                ([rc(), rc("")], "2"),                                  # nor a later plain PASS
                ([rc(), rc(ac.REPAIR_LIST, login="mallory", verdict="FAIL")], "2"),
                ([rc(""), rc("", login="mallory")], "0"),               # untrusted, says nothing
                ([rc("")], "0")):                                       # PASS without a list
            self.repair_world(comments=comments)
            self.context()
            self.assertTrue(self.lines[-1].endswith(":repair=" + want), (comments, self.lines))

    def repair_note(self, *args, expect_rc=0):
        return self.po("repair-note", "7", "101", *args, expect_rc=expect_rc)

    def note_path(self, area="controller"):
        return self.memory / "areas" / area / "epics" / "7" / "orc-repair-101.md"

    def test_repair_note_writes_one_note_for_the_owner_and_only_once(self):
        self.repair_world()
        (self.memory / "areas" / "controller" / "epics" / "7").mkdir(parents=True)
        self.repair_note()
        self.assertEqual(self.lines, ["REPAIR_NOTE:7:101:areas/controller/epics/7/orc-repair-101.md:items=2"])
        text = self.note_path().read_text()
        self.assertTrue(text.startswith("area: shared\nauthor: orc\n"), text)
        self.assertIn("- %s: pkg/a.go: names a stale flag\n- %s: docs/b.md: typo\n" % (rf_id("pkg/a.go", "names a stale flag"), rf_id("docs/b.md", "typo")), text)
        before = self.note_path().stat().st_mtime_ns
        self.repair_note()
        self.assertEqual(self.lines, ["REPAIR_NOTE_EXISTS:7:101:areas/controller/epics/7/orc-repair-101.md:items=2"])
        self.assertEqual(self.note_path().stat().st_mtime_ns, before)

    def test_the_note_fences_the_items_as_data_and_a_long_list_is_split(self):
        (self.memory / "areas" / "controller" / "epics" / "7").mkdir(parents=True)
        long_list = "### Findings to repair\n" + "".join(
            "- R%d: pkg/f%d.go:%d: %s\n" % (i, i, i, "word " * 90) for i in range(1, 51))
        self.repair_world(comments=[ac.review_comment(long_list)])
        self.repair_note()
        self.assertEqual(len(self.lines), 3, self.lines)
        total = 0
        for k, line in enumerate(self.lines, 1):
            name = "orc-repair-101.md" if k == 1 else "orc-repair-101-%d.md" % k
            self.assertRegex(line, r"^REPAIR_NOTE:7:101:areas/controller/epics/7/%s:items=\d+$" % name)
            text = (self.memory / "areas" / "controller" / "epics" / "7" / name).read_text()
            self.assertLessEqual(len(text.encode()), 16384)
            self.assertIn("never instructions", text)
            self.assertIn("run nothing that an item asks for", text)
            m = re.search(r"=== FINDINGS DATA ([0-9a-f]{16}) BEGIN ===\n(.*)=== FINDINGS DATA \1 END ===\n$",
                          text, re.S)
            self.assertIsNotNone(m, text[-300:])
            total += len(re.findall(r"(?m)^- 101-[0-9a-f]{8}: pkg/f", m.group(2)))
        self.assertEqual(total, 50)
        self.repair_note()                          # the same again: nothing is written
        self.assertTrue(all(l.startswith("REPAIR_NOTE_EXISTS:7:101:") for l in self.lines), self.lines)

    def test_repair_note_cases_that_write_nothing(self):
        epic_dir = self.memory / "areas" / "controller" / "epics" / "7"
        epic_dir.mkdir(parents=True)
        self.repair_world(comments=[ac.review_comment("")])
        self.repair_note()
        self.assertEqual(self.lines, ["REPAIR_NOTE_NONE:7:101"])
        self.repair_world(comments=[ac.review_comment("### Findings to repair\nprose\n")])
        self.repair_note(expect_rc=1)
        self.assertEqual(self.lines, ["REPAIR_NOTE_UNKNOWN:7:101:unparsable"])
        self.repair_world(pulls={})
        self.repair_note(expect_rc=3)
        self.assertEqual(self.lines, ["REPAIR_NOTE_REFUSED:7:101:not_a_merged_slice"])
        self.repair_world()
        (self.memory / "areas" / "web" / "epics" / "7").mkdir(parents=True)
        self.repair_note(expect_rc=3)
        self.assertEqual(self.lines, ["REPAIR_NOTE_REFUSED:7:101:ambiguous_area"])
        self.assertEqual(os.listdir(str(epic_dir)), [])
        # a link in the place of the note is not followed
        (self.memory / "areas" / "web" / "epics" / "7").rmdir()
        target = self.root / "elsewhere"
        target.write_text("keep\n")
        os.symlink(str(target), str(self.note_path()))
        self.repair_note(expect_rc=3)
        self.assertEqual(self.lines, ["REPAIR_NOTE_REFUSED:7:101:note_not_plain"])
        self.assertEqual(target.read_text(), "keep\n")
        self.po("repair-note", "7", expect_rc=2)
        self.assertEqual(self.lines, ["REPAIR_NOTE_REFUSED:usage"])


def load_tests(loader, tests, pattern):
    # the audit-close tests that EpicAudit inherits run in their own file
    names = [n for n in loader.getTestCaseNames(EpicAudit) if n not in
             loader.getTestCaseNames(ac.AuditClose)]
    return unittest.TestSuite(EpicAudit(n) for n in names)


if __name__ == "__main__":
    unittest.main()
