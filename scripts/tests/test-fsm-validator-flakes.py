#!/usr/bin/env python3
"""
Tests: the validator reruns a run whose only failures are known flakes
(canon 2026-12-20 pipeline speed plan, item 4).

  - validator.flake_tests reads the Go test names of open `flaky` issues:
    every test name in the title, and `Flaky test: <name>` body lines.
  - validator.failing_tests names the failing top-level tests only when every
    failure in the log is a `--- FAIL` test failure; a kill, a timeout, a
    race, a build failure or a failure with no test (lint) gives None.
  - run_validator reruns the same container once when every failing test is
    named in an open flake issue: a passing rerun is a pass with a note; a
    rerun whose failures are again known flakes stays a fail and is recorded
    for quarantine; any other failure, an unreadable flake list or no flake
    source means no rerun.

Run: python3 .claude/tooling/scripts/tests/test-fsm-validator-flakes.py
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib as L  # noqa: E402,F401  (puts scripts/fsm on sys.path)

import validator  # noqa: E402
import preflight_testenv  # noqa: E402,F401  (no host validator home)

MAKE_FAIL = ["make[1]: *** [Makefile:613: test-go-group-rest] Error 1",
             "make: *** [Makefile:1776: test-commit] Error 2"]


def fail_log(*tests, pkg="github.com/cfgis/cfgms/pkg/x"):
    lines = []
    for t in tests:
        lines += [f"--- FAIL: {t} (0.20s)", "    x_test.go:9: timed out waiting"]
    lines += ["FAIL", f"FAIL\t{pkg}\t3.1s"]
    return "\n".join(["ok  \tgithub.com/cfgis/cfgms/pkg/a\t1.0s"] + lines + MAKE_FAIL)


FLAKE_ISSUES = [
    {"number": 6407, "title": "cmd/steward: the alarm link sometimes never registers in "
                              "TestRepair_BakedHost bad_signature on Windows", "body": ""},
    {"number": 7001, "title": "pkg/x: two timing flakes",
     "body": "Seen on queue runs.\nFlaky test: TestSlowLease\nFlaky test: `TestOther`\n"
             "Not a flake: TestNotListed is mentioned only in prose.\n"},
]


class FakeDocker:
    """Each `docker run -d` takes the next (exit code, log) pair."""

    def __init__(self, runs):
        self.runs = list(runs)
        self.argvs = []
        self.cur = None

    def rm_force(self, n): pass

    def run_detached(self, argv):
        self.argvs.append(list(argv))
        self.cur = self.runs.pop(0)

    def wait(self, n, t): return self.cur[0]

    def kill(self, n): pass

    def logs_tail(self, n, lines): return self.cur[1]


class TestFlakeTests(unittest.TestCase):
    def test_names_from_title_and_flaky_test_lines(self):
        got = validator.flake_tests(FLAKE_ISSUES)
        self.assertEqual(got, {"TestRepair_BakedHost": [6407], "TestSlowLease": [7001],
                               "TestOther": [7001]})

    def test_a_closed_issue_or_test_main_names_nothing(self):
        got = validator.flake_tests([
            {"number": 1, "title": "TestClosed flakes", "state": "CLOSED", "body": ""},
            {"number": 2, "title": "TestMain leaks a server; Testing is not a test", "body": ""},
        ])
        self.assertEqual(got, {})

    def test_two_issues_naming_one_test(self):
        got = validator.flake_tests([{"number": 9, "title": "TestA flakes", "body": ""},
                                     {"number": 3, "title": "TestA again", "body": ""}])
        self.assertEqual(got, {"TestA": [3, 9]})


class TestFailingTests(unittest.TestCase):
    def test_package_failures_name_top_level_tests(self):
        log = "\n".join(["--- FAIL: TestA (0.1s)", "    --- FAIL: TestA/sub (0.0s)", "FAIL",
                         "FAIL\tgithub.com/x/a\t1.0s", "ok  \tgithub.com/x/b\t1.0s",
                         "--- FAIL: TestB (0.1s)", "FAIL", "FAIL\tgithub.com/x/c\t1.0s"]
                        + MAKE_FAIL)
        self.assertEqual(validator.failing_tests(log), {"TestA", "TestB"})

    def test_api_shard_failures_name_their_tests(self):
        log = "\n".join(["  Compiling the features/controller/api test binary once...",
                         "--- FAIL: TestApiFlake (2.0s)", "FAIL",
                         "❌ shard 1: the features/controller/api test binary exited 1"]
                        + MAKE_FAIL)
        self.assertEqual(validator.failing_tests(log), {"TestApiFlake"})

    def test_failures_that_are_not_only_test_failures_give_none(self):
        cases = {
            "lint": ["ok  \tgithub.com/x/a\t1.0s",
                     "pkg/x/a.go:9:2: ineffectual assignment to err (ineffassign)"],
            "build failed": ["# github.com/x/a", "a.go:3:1: syntax error",
                             "FAIL\tgithub.com/x/a [build failed]"],
            "package fail, no test": ["panic: boom", "FAIL\tgithub.com/x/a\t0.2s"],
            "race": ["WARNING: DATA RACE", "--- FAIL: TestA (0.1s)", "FAIL",
                     "FAIL\tgithub.com/x/a\t1.0s"],
            "killed": ["--- FAIL: TestA (0.1s)", "signal: killed", "FAIL\tgithub.com/x/a\t40s"],
            "timeout": ["--- FAIL: TestA (0.1s)", "panic: test timed out after 10m0s",
                        "FAIL\tgithub.com/x/a\t600s"],
            "shard no status": ["  Compiling the features/controller/api test binary once...",
                                "--- FAIL: TestA (0.1s)", "❌ shard 1: no readable exit status"],
            "shard exit without a test": [
                "  Compiling the features/controller/api test binary once...", "FAIL",
                "❌ shard 3: the features/controller/api test binary exited 1"],
            "recipe killed": ["--- FAIL: TestA (0.1s)", "FAIL", "FAIL\tgithub.com/x/a\t1.0s",
                              "make[1]: *** [Makefile:613: test-go-group-rest] Killed"],
            "fail line with no package result": ["--- FAIL: TestA (0.1s)", "FAIL"],
        }
        for name, lines in cases.items():
            with self.subTest(name):
                self.assertIsNone(validator.failing_tests("\n".join(lines + MAKE_FAIL)))

    def test_a_kill_line_in_a_passing_package_is_not_held_against_a_later_failure(self):
        log = "\n".join(["    stop_test.go:9: child exited: signal: killed",
                         "ok  \tgithub.com/x/a\t1.0s", "--- FAIL: TestA (0.1s)", "FAIL",
                         "FAIL\tgithub.com/x/b\t1.0s"] + MAKE_FAIL)
        self.assertEqual(validator.failing_tests(log), {"TestA"})


class TestFlakeRerun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        old = os.environ.get("CFGMS_VALIDATOR_HOME")
        os.environ["CFGMS_VALIDATOR_HOME"] = str(self.home)
        self.addCleanup(lambda: os.environ.__setitem__("CFGMS_VALIDATOR_HOME", old)
                        if old is not None else os.environ.pop("CFGMS_VALIDATOR_HOME", None))
        self.log = Path(self.tmp.name) / "v.log"
        self.calls = 0

    def flakes(self, issues=FLAKE_ISSUES):
        def fetch():
            self.calls += 1
            return issues
        return fetch

    def run_v(self, runs, flakes=None):
        d = FakeDocker(runs)
        argv = ["run", "-d", "--memory=4g", "--cpus=4", "--entrypoint", "x", "img"]
        r = validator.run_validator(d, argv, "cfg-validate-1", 1, self.log, flakes=flakes)
        return r, d

    def repeats(self):
        p = self.home / "flakes" / "repeats.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def test_only_known_flakes_failed_and_the_rerun_passes(self):
        r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], self.flakes())
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(r["exit_code"], 0)
        self.assertEqual(len(d.argvs), 2)
        self.assertEqual(d.argvs[0], d.argvs[1], "the rerun uses the same argv and limits")
        self.assertEqual(r["flake_rerun"]["outcome"], "pass")
        self.assertEqual(r["flake_rerun"]["issues"], [7001])
        self.assertEqual(r["flake_rerun"]["first_exit_code"], 2)
        self.assertIn("#7001", r["log_tail"])
        text = self.log.read_text()
        self.assertIn("--- FAIL: TestSlowLease", text)
        self.assertIn("=== flake rerun ===", text)
        self.assertEqual(self.repeats(), [])

    def test_a_subtest_and_two_issues(self):
        log = "\n".join(["--- FAIL: TestRepair_BakedHost (5.0s)",
                         "    --- FAIL: TestRepair_BakedHost/bad_signature (5.0s)", "FAIL",
                         "FAIL\tgithub.com/cfgis/cfgms/cmd/steward\t9s",
                         "--- FAIL: TestOther (0.1s)", "FAIL",
                         "FAIL\tgithub.com/cfgis/cfgms/pkg/x\t1s"] + MAKE_FAIL)
        r, _ = self.run_v([(2, log), (0, "ok")], self.flakes())
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(r["flake_rerun"]["issues"], [6407, 7001])

    def test_a_failure_not_in_a_flake_issue_is_a_fail_with_no_rerun(self):
        r, d = self.run_v([(2, fail_log("TestSlowLease", "TestReal")), (0, "ok")], self.flakes())
        self.assertEqual(r["verdict"], "fail")
        self.assertEqual(len(d.argvs), 1)
        self.assertNotIn("flake_rerun", r)

    def test_no_flake_source_means_no_rerun(self):
        r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], None)
        self.assertEqual((r["verdict"], len(d.argvs)), ("fail", 1))

    def test_a_flake_list_that_cannot_be_read_means_no_rerun(self):
        def broken():
            raise RuntimeError("gh issue list exited 1")
        r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], broken)
        self.assertEqual((r["verdict"], len(d.argvs)), ("fail", 1))
        self.assertIn("flake list could not be read", r["log_tail"])
        for bad in (None, "x", [{"number": "7"}]):
            with self.subTest(bad=bad):
                r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], lambda: bad)
                self.assertEqual((r["verdict"], len(d.argvs)), ("fail", 1))

    def test_the_flake_list_is_read_only_for_a_failed_run(self):
        r, _ = self.run_v([(0, "ok")], self.flakes())
        self.assertEqual((r["verdict"], self.calls), ("pass", 0))
        r, _ = self.run_v([(2, "pkg/x/a.go:9:2: lint error\n" + "\n".join(MAKE_FAIL))],
                          self.flakes())
        self.assertEqual((r["verdict"], self.calls), ("fail", 0))

    def test_an_infra_error_is_never_rerun_as_a_flake(self):
        r, d = self.run_v([(137, fail_log("TestSlowLease"))], self.flakes())
        self.assertEqual((r["verdict"], len(d.argvs)), ("infra_error", 1))

    def test_the_same_flake_failing_again_stays_a_fail_and_is_recorded(self):
        r, d = self.run_v([(2, fail_log("TestSlowLease")), (2, fail_log("TestSlowLease"))],
                          self.flakes())
        self.assertEqual(r["verdict"], "fail")
        self.assertEqual(len(d.argvs), 2)
        self.assertEqual(r["flake_rerun"]["outcome"], "repeat")
        self.assertEqual(r["flake_rerun"]["repeated"], ["TestSlowLease"])
        self.assertIn("quarantine", r["log_tail"])
        self.assertIn("#7001", r["log_tail"])
        rec = self.repeats()
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]["tests"], {"TestSlowLease": [7001]})
        self.assertEqual(rec[0]["validator"], "cfg-validate-1")

    def test_a_real_failure_on_the_rerun_is_a_plain_fail(self):
        r, _ = self.run_v([(2, fail_log("TestSlowLease")), (2, fail_log("TestReal"))],
                          self.flakes())
        self.assertEqual(r["verdict"], "fail")
        self.assertEqual(r["flake_rerun"]["outcome"], "fail")
        self.assertIn("--- FAIL: TestReal", r["log_tail"])
        self.assertEqual(self.repeats(), [])

    def test_an_infra_error_on_the_rerun_keeps_the_first_fail(self):
        r, _ = self.run_v([(2, fail_log("TestSlowLease")), (137, "Killed")], self.flakes())
        self.assertEqual(r["verdict"], "fail")
        self.assertEqual(r["exit_code"], 2)
        self.assertEqual(r["flake_rerun"]["outcome"], "rerun_infra_error")
        self.assertIn("--- FAIL: TestSlowLease", r["log_tail"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
