#!/usr/bin/env python3
"""
Tests: epic_audit.py (canon decisions/2026-12-20-pipeline-speed-plan.md item 2).

  po-act.sh audit-context <N>     what the epic audit reads (done.md, verdict
                                  files, the previous marker and gaps) and the
                                  audit mode: incremental only from a reachable
                                  base, never after a COMPLETE or redacted
                                  audit, never three times in a row, never when
                                  a Files In Scope path changed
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

RUN = ac.RUN
PREV = "epic-7-20261201T000000Z-000001"
ME = "orc-bot"


def mk(run, verdict, extra="", gaps=""):
    return "<!-- cfgms-owner-epic-audit run=%s verdict=%s%s -->%s" % (
        run, verdict, extra, ("\n" + gaps) if gaps else "")


def c(body, assoc="OWNER", login=ME):
    return {"author_association": assoc, "body": body, "user": {"login": login}}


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
            "AUDIT_CONTEXT:7:%s:run=%s:since=%s:prev=%s:verdicts=2:done=yes:mode=incremental:why=-:held=0"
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
        self.assertTrue(self.lines[0].endswith(":mode=incremental:why=-:held=0"), self.lines)
        self.assertIn("pkg/b.go", self.ctx_text())
        # a failed fetch: a full audit, recorded as full
        self.git("remote", "set-url", "origin", str(self.root / "no-such-repo.git"))
        self.context()
        self.assertTrue(self.lines[0].endswith(":since=none:prev=%s:verdicts=0:done=no:mode=full:why=fetch_failed:held=0"
                                               % PREV), self.lines)
        rec = json.loads((self.root / "cache" / "audit-context" / "epic-7.json").read_text())
        self.assertEqual(rec["mode"], "full")

    def full_reason(self, comments, why, issue_body=""):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": comments}, issues={"7": {"state": "OPEN", "body": issue_body}})
        self.context()
        self.assertTrue(self.lines[0].endswith(":mode=full:why=%s:held=0" % why), self.lines)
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

    def test_full_every_third_audit(self):
        older = "epic-7-20261130T000000Z-000000"
        self.full_reason([c(mk(older, "INCOMPLETE", " scope=in base=%s mode=incremental" % self.base, "g")),
                          c(mk(PREV, "INCOMPLETE", " scope=in base=%s mode=incremental" % self.base, "g"))],
                         "every_third")

    def test_full_when_the_base_is_unknown_or_not_an_ancestor(self):
        self.full_reason([c(mk(PREV, "INCOMPLETE", " base=" + "f" * 40, "g"))], "since_unreachable")
        self.git("checkout", "-q", "-b", "side", self.base)
        side = self.commit("side.md", "x\n")
        self.git("checkout", "-q", "main")
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.world(comments={"7": [c(mk(PREV, "INCOMPLETE", " base=" + side, "g"))]})
        self.context()
        self.assertTrue(self.lines[0].endswith(":mode=full:why=since_unreachable:held=0"), self.lines)

    def test_full_when_a_files_in_scope_path_changed(self):
        self.commit("features/x/y.go", "package y\n")
        self.full_reason([c(mk(PREV, "INCOMPLETE", " base=" + self.base, "g"))],
                         "files_in_scope_changed",
                         issue_body="## Goal\nx\n\n## Files In Scope\n- `features/x/` — the code\n\n## Out\n")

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
        self.assertTrue(self.lines[0].endswith(":held=1"), self.lines)
        self.assertIn("## Open held questions (any one, or unknown, means INCOMPLETE)\n\n"
                      "- held/2026-12-20-7-open.md\n", self.ctx_text())
        self.po("audit-context", "7", extra={"CFGMS_CANON_DIR": str(self.root / "no-canon")})
        self.assertTrue(self.lines[0].endswith(":held=unknown"), self.lines)
        self.assertIn("unknown: no_canon_dir", self.ctx_text())

    def test_context_applies_the_body_settle(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.held_file("2026-12-20-7-open.md")
        self.held_file("2026-12-20-7-by-body.md")
        self.body_world("Settled held question: held/2026-12-20-7-by-body.md")
        self.context()
        self.assertTrue(self.lines[0].endswith(":held=1"), self.lines)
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
        self.assertEqual(self.fix_check(expect_rc=3), ["AUDIT_FIX_REFUSED:audit_fix_used"])
        # the run record counts without the ledger (the larger count wins)
        (self.ledger / "epic-7.jsonl").unlink()
        self.assertEqual(self.fix_check(expect_rc=3), ["AUDIT_FIX_REFUSED:audit_fix_used"])
        time.sleep(0.01)
        self.assertEqual(self.ea("person-record", "7"), ["AUDIT_LEDGER:7:person:-"])
        self.assertEqual(self.fix_check(), ["AUDIT_FIX_OK:epic-7:%s" % RUN])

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


def load_tests(loader, tests, pattern):
    # the audit-close tests that EpicAudit inherits run in their own file
    names = [n for n in loader.getTestCaseNames(EpicAudit) if n not in
             loader.getTestCaseNames(ac.AuditClose)]
    return unittest.TestSuite(EpicAudit(n) for n in names)


if __name__ == "__main__":
    unittest.main()
