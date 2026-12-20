#!/usr/bin/env python3
"""
Tests: epic_audit.py (canon decisions/2026-12-20-pipeline-speed-plan.md item 2).

  po-act.sh audit-context <N>     what the epic audit reads: the last owner
                                  run's owner-done.md, the judge verdicts of
                                  the epic, the previous audit marker and its
                                  gaps; `since` is that audit's base commit
  epic_audit.py fix-check <N> <run>
                                  the gate of `dispatch --epic <N> --audit-fix
                                  <run>`: a fix run with no founder start only
                                  after a trusted `verdict=INCOMPLETE scope=in`
                                  marker for the epic's last REPORT run

The stand-ins (gh, project-queue.sh, pipeline-helper.sh) and the run dirs are
the ones of test-audit-close.py; nothing reaches GitHub.

Run: python3 scripts/tests/test-epic-audit.py
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
EPIC_AUDIT = os.path.join(SCRIPT_DIR, "..", "epic_audit.py")
_spec = importlib.util.spec_from_file_location("audit_close_tests",
                                               os.path.join(SCRIPT_DIR, "test-audit-close.py"))
ac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ac)

RUN = ac.RUN
PREV = "epic-7-20261201T000000Z-000001"
BASE = "0123456789abcdef0123456789abcdef01234567"


def mk(run, verdict, extra="", gaps=""):
    return "<!-- cfgms-owner-epic-audit run=%s verdict=%s%s -->%s" % (
        run, verdict, extra, ("\n" + gaps) if gaps else "")


class EpicAudit(ac.AuditClose):
    # Only the tests below run here, not the inherited audit-close ones.
    def setUp(self):
        super().setUp()
        self.memory = self.root / "memory"
        self.work = self.root / "work"
        self.work.mkdir()

    def context(self, *args, expect_rc=0):
        for log in (self.gh_log, self.pq_log, self.ph_log):
            log.write_text("")
        r = subprocess.run([ac.BASH, ac.PO_ACT, "audit-context"] + list(args), capture_output=True,
                           text=True, env=self.env({"CFGMS_MEMORY_DIR": str(self.memory)}),
                           cwd=str(self.work), timeout=120)
        self.assertEqual(r.returncode, expect_rc, r.stdout + r.stderr)
        self.lines = r.stdout.splitlines()
        self.gh = [json.loads(l) for l in self.gh_log.read_text().splitlines()]
        return r

    def fix_check(self, *args, expect_rc=0):
        for log in (self.gh_log, self.pq_log, self.ph_log):
            log.write_text("")
        env = self.env({"AUDIT_CLOSE_PIPELINE_HELPER": str(self.root / "ph.sh")})
        r = subprocess.run([sys.executable, EPIC_AUDIT, "fix-check"] + list(args),
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, expect_rc, r.stdout + r.stderr)
        self.gh = [json.loads(l) for l in self.gh_log.read_text().splitlines()]
        return r.stdout.splitlines()

    def verdict(self, area, name, text):
        d = self.memory / "areas" / area / "epics" / "7" / "verdicts"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text)
        return d / name

    def done(self, text):
        (self.runs / RUN / "owner-done.md").write_text(text)

    # --- context ---------------------------------------------------------------

    def test_context_has_done_verdicts_and_the_previous_gaps(self):
        ac.write_run(self.runs, PREV, 7, ac.REPORT, age=90000)
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.done("Criterion 1: slice 3.\nCriterion 2: slice 4.\n")
        self.verdict("controller", "2026-12-18-scope-of-x.md",
                     "---\noutcome: decided\n---\n# Is the CLI verb in scope?\nAnswer: no.\n")
        self.verdict("web", "2026-12-19-page.md", "---\noutcome: held\n---\n# Page?\n")
        self.memory.joinpath("areas", "web", "epics", "8", "verdicts").mkdir(parents=True)
        self.memory.joinpath("areas", "web", "epics", "8", "verdicts", "other.md").write_text("epic 8")
        self.world(comments={"7": [
            {"author_association": "OWNER",
             "body": mk(PREV, "INCOMPLETE", " scope=in base=" + BASE,
                        "The CLI verb is missing.\nThe page lacks the filter.")},
            {"author_association": "NONE",
             "body": mk(PREV, "INCOMPLETE", " base=" + "f" * 40, "spoofed gap")},
        ]})
        self.context("7")
        path = self.work / ".pipeline-scratch" / "audit" / "context-7.md"
        self.assertEqual(self.lines, [
            "AUDIT_CONTEXT:7:%s:run=%s:since=%s:prev=%s:verdicts=2:done=yes" % (path, RUN, BASE, PREV)])
        text = path.read_text()
        nonce = re.search(r"EPIC-AUDIT DATA ([0-9a-f]{16}) BEGIN done\.md", text).group(1)
        self.assertIn("Criterion 2: slice 4.", text)
        self.assertIn("Answer: no.", text)
        self.assertIn("BEGIN verdict web/2026-12-19-page.md", text)
        self.assertNotIn("epic 8", text)
        self.assertIn("previous audit: run=%s verdict=INCOMPLETE scope=in base=%s" % (PREV, BASE), text)
        self.assertIn("=== EPIC-AUDIT DATA %s BEGIN previous gaps ===\nThe CLI verb is missing.\n"
                      "The page lacks the filter.\n=== EPIC-AUDIT DATA %s END previous gaps ===" % (nonce, nonce),
                      text)
        self.assertNotIn("spoofed", text)
        # verdicts newest name first
        self.assertLess(text.index("2026-12-19-page.md"), text.index("2026-12-18-scope-of-x.md"))
        self.assertTrue(all(c["argv"][:2] != ["api", "graphql"] for c in self.gh))
        # a second call has a new nonce
        self.context("7")
        self.assertNotIn(nonce, path.read_text())

    def test_context_with_no_previous_audit_is_a_full_audit(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world()
        self.context("7")
        path = self.work / ".pipeline-scratch" / "audit" / "context-7.md"
        self.assertEqual(self.lines, [
            "AUDIT_CONTEXT:7:%s:run=%s:since=none:prev=none:verdicts=0:done=no" % (path, RUN)])
        self.assertIn("- previous audit: none", path.read_text())

    def test_context_follows_no_link(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        secret = self.root / "outside.md"
        secret.write_text("outside text\n")
        os.symlink(str(secret), str(self.runs / RUN / "owner-done.md"))
        d = self.memory / "areas" / "web" / "epics" / "7" / "verdicts"
        d.mkdir(parents=True)
        os.symlink(str(secret), str(d / "2026-12-19-link.md"))
        other = self.root / "elsewhere"
        (other / "epics" / "7" / "verdicts").mkdir(parents=True)
        (other / "epics" / "7" / "verdicts" / "x.md").write_text("outside dir\n")
        os.symlink(str(other), str(self.memory / "areas" / "linked"))
        self.world()
        self.context("7")
        self.assertTrue(self.lines[0].endswith(":verdicts=0:done=no"), self.lines)
        text = (self.work / ".pipeline-scratch" / "audit" / "context-7.md").read_text()
        self.assertNotIn("outside", text)

    def test_context_an_old_marker_without_base_gives_no_since(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [{"author_association": "MEMBER",
                                    "body": mk(PREV, "INCOMPLETE", "", "gap one")}]})
        self.context("7")
        self.assertIn(":since=none:prev=%s:" % PREV, self.lines[0])

    def test_context_comment_read_failure(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(fail=[{"match": "comments", "err": "boom", "times": 5}])
        self.context("7", expect_rc=1)
        self.assertEqual(self.lines, ["AUDIT_CONTEXT_FAILED:7:comments_read"])

    def test_context_usage(self):
        self.world()
        self.context("x", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CONTEXT_REFUSED:usage"])

    # --- fix-check --------------------------------------------------------------

    def test_fix_check_ok_on_an_in_scope_marker(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        self.world(comments={"7": [{"author_association": "OWNER",
                                    "body": mk(RUN, "INCOMPLETE", " scope=in base=" + BASE, "gap")}]})
        self.assertEqual(self.fix_check("7", RUN), ["AUDIT_FIX_OK:epic-7:%s" % RUN])

    def test_fix_check_refusals(self):
        in_scope = [{"author_association": "OWNER", "body": mk(RUN, "INCOMPLETE", " scope=in", "gap")}]
        cases = [
            ("out of scope", {"comments": {"7": [{"author_association": "OWNER",
                                                   "body": mk(RUN, "INCOMPLETE", " scope=out", "g")}]}},
             "AUDIT_FIX_REFUSED:not_in_scope"),
            ("no scope (old marker)", {"comments": {"7": [{"author_association": "OWNER",
                                                           "body": mk(RUN, "INCOMPLETE", "", "g")}]}},
             "AUDIT_FIX_REFUSED:not_in_scope"),
            ("untrusted", {"comments": {"7": [{"author_association": "CONTRIBUTOR",
                                               "body": mk(RUN, "INCOMPLETE", " scope=in", "g")}]}},
             "AUDIT_FIX_REFUSED:not_audited"),
            ("another run", {"comments": {"7": [{"author_association": "OWNER",
                                                 "body": mk(PREV, "INCOMPLETE", " scope=in", "g")}]}},
             "AUDIT_FIX_REFUSED:not_audited"),
            ("complete too", {"comments": {"7": in_scope + [{"author_association": "OWNER",
                                                             "body": mk(RUN, "COMPLETE")}]}},
             "AUDIT_FIX_REFUSED:audited_as:COMPLETE"),
            ("closed", {"issues": {"7": {"state": "closed"}}, "comments": {"7": in_scope}},
             "AUDIT_FIX_REFUSED:epic_closed"),
            ("lease held", {"comments": {"7": in_scope},
                            "leases": {"epic-7": "HELD:epic-7:host-b:exp=99999999999:expired=false"}},
             "AUDIT_FIX_REFUSED:lease_held:host-b"),
            ("lease unknown", {"comments": {"7": in_scope}, "leases": {"epic-7": "garbage"}},
             "AUDIT_FIX_REFUSED:lease_unknown"),
        ]
        ac.write_run(self.runs, RUN, 7, ac.REPORT)
        for name, world, want in cases:
            self.world(**world)
            self.assertEqual(self.fix_check("7", RUN, expect_rc=3), [want], name)

    def test_fix_check_needs_the_last_run_to_be_the_audited_one(self):
        ac.write_run(self.runs, RUN, 7, ac.REPORT, age=90000)
        newer = "epic-7-20261209T000000Z-ffffff"
        ac.write_run(self.runs, newer, 7, ac.REPORT, age=100)
        self.world(comments={"7": [{"author_association": "OWNER",
                                    "body": mk(RUN, "INCOMPLETE", " scope=in", "gap")}]})
        self.assertEqual(self.fix_check("7", RUN, expect_rc=3),
                         ["AUDIT_FIX_REFUSED:not_last_run:%s" % newer])

    def test_fix_check_refuses_a_failed_or_live_run(self):
        ac.write_run(self.runs, RUN, 7, ac.FAILED)
        self.world(comments={"7": [{"author_association": "OWNER",
                                    "body": mk(RUN, "INCOMPLETE", " scope=in", "gap")}]})
        self.assertEqual(self.fix_check("7", RUN, expect_rc=3),
                         ["AUDIT_FIX_REFUSED:last_run_not_report:FAILED"])
        live = "epic-7-20261209T000000Z-ffffff"
        ac.write_run(self.runs, live, 7, ac.OWNER, done=False, age=5)
        self.assertEqual(self.fix_check("7", RUN, expect_rc=3),
                         ["AUDIT_FIX_REFUSED:run_live:%s:starting" % live])

    def test_fix_check_no_run_and_usage(self):
        self.world()
        self.assertEqual(self.fix_check("7", RUN, expect_rc=3), ["AUDIT_FIX_REFUSED:no_ended_run"])
        self.assertEqual(self.fix_check("7", "bad id", expect_rc=2), ["AUDIT_FIX_REFUSED:usage"])


def load_tests(loader, tests, pattern):
    # the audit-close tests that EpicAudit inherits run in their own file
    names = [n for n in loader.getTestCaseNames(EpicAudit) if n not in
             loader.getTestCaseNames(ac.AuditClose)]
    return unittest.TestSuite(EpicAudit(n) for n in names)


if __name__ == "__main__":
    unittest.main()
