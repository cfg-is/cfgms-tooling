#!/usr/bin/env python3
"""
Tests: the validator reruns a run whose only failures are known flakes
(canon 2026-12-20 pipeline speed plan, item 4).

  - validator.flake_tests reads (package, test) of open `flaky` + `internal`
    issues whose flaky label the trusted identity applied last: the title
    scope's package with each test name in the title, and
    `Flaky test: <package> <name>` body lines when no one else edited the
    body after the label.
  - validator.failing_tests names the failing (package, top-level test)
    only when every failure in the log is a `--- FAIL` test failure; a kill,
    a timeout, a race, a panic, a fatal error, a build or lint failure, or
    any other failure line gives None.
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
import types
import unittest
from pathlib import Path
from unittest import mock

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


FLAKY = [{"name": "bug"}, {"name": "internal"}, {"name": "flaky"}]
TRUSTED = "cfgms-pipeline"
LABELLED_AT = "2026-12-20T10:00:00Z"


def issue(number, title, body="", labels=FLAKY, state="OPEN", label_events=None,
          renames=(), edits=(), edits_complete=True):
    if label_events is None:
        label_events = [{"at": LABELLED_AT, "actor": TRUSTED, "label": "flaky"}]
    return {"number": number, "title": title, "body": body, "labels": labels, "state": state,
            "label_events": list(label_events), "renames": list(renames), "edits": list(edits),
            "edits_complete": edits_complete}


def listing(*issues):
    return {"trusted": TRUSTED, "issues": list(issues)}


FLAKE_ISSUES = listing(
    issue(6407, "cmd/steward: the alarm link sometimes never registers in "
                "TestRepair_BakedHost bad_signature on Windows"),
    issue(7001, "two timing flakes",
          "Seen on queue runs.\nFlaky test: pkg/x TestSlowLease\n"
          "Flaky test: `github.com/cfgis/cfgms/pkg/x` `TestOther`\n"
          "Flaky test: TestNoPackage\n"
          "Not a flake: TestNotListed is mentioned only in prose.\n"),
)
X = "pkg/x"


class AdmitGate:
    """A rerun gate that admits; records that it was asked and released."""

    def __init__(self, admit=True):
        self.admit, self.asked, self.released = admit, 0, 0

    def __call__(self):
        self.asked += 1
        if not self.admit:
            return None, "CAPACITY_FULL:count:slots=0"
        gate = self

        class Held:
            def release(self):
                gate.released += 1
        return Held(), ""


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
    def test_package_and_name_from_title_scope_and_flaky_test_lines(self):
        got = validator.flake_tests(FLAKE_ISSUES)
        self.assertEqual(got, {("cmd/steward", "TestRepair_BakedHost"): [6407],
                               (X, "TestOther"): [7001], (X, "TestSlowLease"): [7001]})

    def test_a_name_without_a_package_never_counts(self):
        got = validator.flake_tests(listing(
            issue(1, "controller/api tests: TestNoScopePackage flakes"),   # scope is no package
            issue(2, "TestBare flakes", "Flaky test: TestNoPkg\nFlaky test: pkg/... TestPattern"),
        ))
        self.assertEqual(got, {})

    def test_a_closed_issue_or_test_main_names_nothing(self):
        got = validator.flake_tests(listing(
            issue(1, "pkg/x: TestClosed flakes", state="CLOSED"),
            issue(2, "pkg/x: TestMain leaks a server; Testing is not a test"),
        ))
        self.assertEqual(got, {})

    def test_only_open_issues_with_the_flaky_and_internal_labels_count(self):
        got = validator.flake_tests(listing(
            issue(1, "pkg/x: TestNoFlaky", "Flaky test: pkg/x TestBodyOnly",
                  labels=[{"name": "bug"}, {"name": "internal"}]),
            issue(2, "pkg/x: TestNoInternal", labels=["flaky"]),
            issue(3, "pkg/x: TestNoLabels", labels=[]),
            dict(issue(4, "pkg/x: TestStateMissing"), state=None),
            issue(5, "pkg/x: TestPlainNames", labels=["flaky", "internal"]),
        ))
        self.assertEqual(got, {(X, "TestPlainNames"): [5]})

    def test_the_label_must_come_last_from_the_trusted_identity(self):
        got = validator.flake_tests(listing(
            issue(1, "pkg/x: TestOwnerLabelled",
                  label_events=[{"at": LABELLED_AT, "actor": "owner-bot", "label": "flaky"}]),
            issue(2, "pkg/x: TestRelabelled", label_events=[
                {"at": LABELLED_AT, "actor": TRUSTED, "label": "flaky"},
                {"at": "2026-12-20T11:00:00Z", "actor": "owner-bot", "label": "flaky"}]),
            issue(3, "pkg/x: TestNoEvent", label_events=[
                {"at": LABELLED_AT, "actor": TRUSTED, "label": "internal"}]),
            issue(4, "pkg/x: TestTrustedLast", label_events=[
                {"at": LABELLED_AT, "actor": "owner-bot", "label": "flaky"},
                {"at": "2026-12-20T11:00:00Z", "actor": TRUSTED, "label": "flaky"}]),
        ))
        self.assertEqual(got, {(X, "TestTrustedLast"): [4]})

    def test_a_rename_or_body_edit_after_the_label_by_someone_else(self):
        later = "2026-12-20T12:00:00Z"
        got = validator.flake_tests(listing(
            issue(1, "pkg/x: TestRenamed", renames=[{"at": later, "actor": "owner-bot"}]),
            issue(2, "pkg/x: TestTitleKept", "Flaky test: pkg/x TestBodyEdited",
                  edits=[{"at": later, "editor": "owner-bot"}]),
            issue(3, "pkg/y: TestTrustedEdit", "Flaky test: pkg/y TestBodyTrusted",
                  edits=[{"at": "2026-12-20T09:00:00Z", "editor": "owner-bot"},
                         {"at": later, "editor": TRUSTED}],
                  renames=[{"at": later, "actor": TRUSTED}]),
            issue(4, "pkg/z: TestEditsCut", "Flaky test: pkg/z TestBodyCut", edits_complete=False),
        ))
        self.assertEqual(got, {(X, "TestTitleKept"): [2], ("pkg/y", "TestBodyTrusted"): [3],
                               ("pkg/y", "TestTrustedEdit"): [3], ("pkg/z", "TestEditsCut"): [4]})

    def test_an_untrusted_edit_or_rename_at_the_label_time_counts_against_it(self):
        got = validator.flake_tests(listing(
            issue(1, "pkg/x: TestTitleKept", "Flaky test: pkg/x TestBodySameSecond",
                  edits=[{"at": LABELLED_AT, "editor": "owner-bot"}]),
            issue(2, "pkg/y: TestRenamedSameSecond",
                  renames=[{"at": LABELLED_AT, "actor": "owner-bot"}]),
            issue(3, "pkg/z: TestTrustedSameSecond", "Flaky test: pkg/z TestBodyTrusted",
                  edits=[{"at": LABELLED_AT, "editor": TRUSTED}]),
        ))
        self.assertEqual(got, {(X, "TestTitleKept"): [1], ("pkg/z", "TestBodyTrusted"): [3],
                               ("pkg/z", "TestTrustedSameSecond"): [3]})

    def test_a_malformed_list_or_timeline_raises(self):
        for bad in (None, [], {"issues": []}, {"trusted": "", "issues": []},
                    listing({"number": "7"}),
                    listing(dict(issue(1, "pkg/x: TestA"), label_events=None)),
                    listing(dict(issue(1, "pkg/x: TestA"), edits=[{"editor": "x"}]))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validator.flake_tests(bad)

    def test_two_issues_naming_one_test(self):
        got = validator.flake_tests(listing(issue(9, "pkg/x: TestA flakes"),
                                            issue(3, "pkg/x: TestA again")))
        self.assertEqual(got, {(X, "TestA"): [3, 9]})


class TestFailingTests(unittest.TestCase):
    def test_package_failures_name_top_level_tests(self):
        log = "\n".join(["--- FAIL: TestA (0.1s)", "    --- FAIL: TestA/sub (0.0s)", "FAIL",
                         "FAIL\tgithub.com/x/a\t1.0s", "ok  \tgithub.com/x/b\t1.0s",
                         "--- FAIL: TestB (0.1s)", "FAIL", "FAIL\tgithub.com/x/c\t1.0s"]
                        + MAKE_FAIL)
        self.assertEqual(validator.failing_tests(log),
                         {("github.com/x/a", "TestA"), ("github.com/x/c", "TestB")})

    def test_the_package_comes_from_the_fail_line_in_module_relative_form(self):
        log = "\n".join(["--- FAIL: TestA (0.1s)", "FAIL",
                         "FAIL\tgithub.com/cfgis/cfgms/pkg/x\t1.0s",
                         "--- FAIL: TestA (0.1s)", "FAIL",
                         "FAIL\tgithub.com/cfgis/cfgms/pkg/y\t1.0s"] + MAKE_FAIL)
        self.assertEqual(validator.failing_tests(log), {("pkg/x", "TestA"), ("pkg/y", "TestA")})

    def test_api_shard_failures_name_their_tests(self):
        log = "\n".join(["  Compiling the features/controller/api test binary once...",
                         "--- FAIL: TestApiFlake (2.0s)", "FAIL",
                         "❌ shard 1: the features/controller/api test binary exited 1"]
                        + MAKE_FAIL)
        self.assertEqual(validator.failing_tests(log),
                         {("features/controller/api", "TestApiFlake")})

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
            "fatal error with a test failure": [
                "--- FAIL: TestA (0.1s)", "fatal error: concurrent map writes",
                "goroutine 7 [running]:", "FAIL\tgithub.com/x/a\t1.0s"],
            "panic with a test failure": [
                "--- FAIL: TestA (0.1s)", "panic: boom [recovered]", "FAIL\tgithub.com/x/a\t1.0s"],
            "test failure then a lint error": [
                "--- FAIL: TestA (0.1s)", "FAIL", "FAIL\tgithub.com/x/a\t1.0s",
                "pkg/x/a.go:9:2: ineffectual assignment to err (ineffassign)"],
            "test failure then a tool error line": [
                "--- FAIL: TestA (0.1s)", "FAIL", "FAIL\tgithub.com/x/a\t1.0s",
                "level=error msg=\"lint failed\""],
            "test failure then a Makefile error mark": [
                "--- FAIL: TestA (0.1s)", "FAIL", "FAIL\tgithub.com/x/a\t1.0s",
                "❌ check-architecture failed"],
            "test failure then other output before make's error": [
                "--- FAIL: TestA (0.1s)", "FAIL", "FAIL\tgithub.com/x/a\t1.0s",
                "running scripts/check.sh", "check found 2 problems"],
            "package path is a pattern": ["--- FAIL: TestA (0.1s)", "FAIL", "FAIL\t./pkg/...\t1s"],
        }
        for name, lines in cases.items():
            with self.subTest(name):
                self.assertIsNone(validator.failing_tests("\n".join(lines + MAKE_FAIL)))

    def test_make_errors_must_be_one_group_at_the_end(self):
        mid = "\n".join(["make[1]: *** [Makefile:9: lint] Error 1", "--- FAIL: TestA (0.1s)",
                         "FAIL", "FAIL\tgithub.com/x/a\t1.0s"] + MAKE_FAIL)
        self.assertIsNone(validator.failing_tests(mid))
        none = "\n".join(["--- FAIL: TestA (0.1s)", "FAIL", "FAIL\tgithub.com/x/a\t1.0s"])
        self.assertIsNone(validator.failing_tests(none))
        after = "\n".join(["--- FAIL: TestA (0.1s)", "FAIL", "FAIL\tgithub.com/x/a\t1.0s"]
                          + MAKE_FAIL + ["lint: 3 issues"])
        self.assertIsNone(validator.failing_tests(after))
        trailer = "\n".join(["--- FAIL: TestA (0.1s)", "FAIL", "FAIL\tgithub.com/x/a\t1.0s", ""]
                            + MAKE_FAIL + ["make: Target 'test-agent-complete' not remade "
                                           "because of errors."])
        self.assertEqual(validator.failing_tests(trailer), {("github.com/x/a", "TestA")})

    def test_a_kill_line_in_a_passing_package_is_not_held_against_a_later_failure(self):
        log = "\n".join(["    stop_test.go:9: child exited: signal: killed",
                         "ok  \tgithub.com/x/a\t1.0s", "--- FAIL: TestA (0.1s)", "FAIL",
                         "FAIL\tgithub.com/x/b\t1.0s"] + MAKE_FAIL)
        self.assertEqual(validator.failing_tests(log), {("github.com/x/b", "TestA")})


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

    def run_v(self, runs, flakes=None, gate=None, before_rerun=None):
        d = FakeDocker(runs)
        self.gate = gate or AdmitGate()
        argv = ["run", "-d", "--memory=4g", "--cpus=4", "--entrypoint", "x", "img"]
        r = validator.run_validator(d, argv, "cfg-validate-1", 1, self.log, flakes=flakes,
                                    rerun_gate=self.gate, before_rerun=before_rerun)
        return r, d

    def test_the_same_name_in_another_package_starts_no_rerun(self):
        r, d = self.run_v([(2, fail_log("TestSlowLease", pkg="github.com/cfgis/cfgms/pkg/y")),
                           (0, "ok")], self.flakes())
        self.assertEqual((r["verdict"], len(d.argvs)), ("fail", 1))
        r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], self.flakes())
        self.assertEqual((r["verdict"], len(d.argvs)), ("pass", 2))

    def test_the_lease_is_renewed_before_the_capacity_wait(self):
        order = []
        gate = AdmitGate()

        def gate_call():
            order.append("gate")
            return gate()

        def renew():
            order.append("renew")
            return True
        r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], self.flakes(),
                          gate=gate_call, before_rerun=renew)
        self.assertEqual((r["verdict"], order), ("pass", ["renew", "gate"]))

    def test_a_lease_that_cannot_be_renewed_keeps_the_first_fail(self):
        def boom():
            raise RuntimeError("helper")
        for renew in (lambda: False, boom):
            with self.subTest(renew=renew):
                r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], self.flakes(),
                                  before_rerun=renew)
                self.assertEqual((r["verdict"], r["exit_code"], len(d.argvs), self.gate.asked),
                                 ("fail", 2, 1, 0))
                self.assertEqual(r["flake_rerun"]["outcome"], "rerun_no_lease")

    def test_the_rerun_goes_through_the_capacity_gate(self):
        r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], self.flakes())
        self.assertEqual((r["verdict"], self.gate.asked), ("pass", 1))
        self.assertGreaterEqual(self.gate.released, 1)

    def test_a_rerun_at_its_time_limit_may_go_on_after_a_lease_renewal(self):
        def case(answers):
            """The rerun's first wait runs into the limit; its second one,
            if any, passes. `answers`: what each lease renewal says."""
            waits, answers = [], list(answers)

            class D(FakeDocker):
                def wait(self, n, t):
                    waits.append(t)
                    return None if len(waits) == 2 else self.cur[0]
            d = D([(2, fail_log("TestSlowLease")), (0, "ok")])
            with mock.patch.dict(os.environ, {validator.EXTEND_MIN_ENV: "30"}), \
                 mock.patch.object(validator, "host_overloaded", lambda: True):
                r = validator.run_validator(d, ["run", "-d"], "cfg-validate-1", 75, self.log,
                                            flakes=self.flakes(), rerun_gate=AdmitGate(),
                                            before_rerun=lambda: answers.pop(0))
            return r["verdict"], waits, answers
        self.assertEqual(case([True, True]), ("pass", [4500, 4500, 1800], []))
        self.assertEqual(case([True, False]), ("fail", [4500, 4500], []))

    def test_no_capacity_keeps_the_first_fail_and_starts_no_rerun(self):
        r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], self.flakes(),
                          gate=AdmitGate(admit=False))
        self.assertEqual((r["verdict"], r["exit_code"], len(d.argvs)), ("fail", 2, 1))
        self.assertEqual(r["flake_rerun"]["outcome"], "rerun_no_capacity")
        self.assertIn("did not start: no capacity", r["log_tail"])
        self.assertIn("--- FAIL: TestSlowLease", r["log_tail"])

    def test_a_gate_that_raises_keeps_the_first_fail(self):
        def boom():
            raise RuntimeError("probe")
        r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], self.flakes(), gate=boom)
        self.assertEqual((r["verdict"], len(d.argvs)), ("fail", 1))

    def test_a_body_name_in_an_issue_without_the_label_starts_no_rerun(self):
        unlabelled = listing(issue(7001, "pkg/x: flakes", "Flaky test: pkg/x TestSlowLease",
                                   labels=[{"name": "bug"}, {"name": "internal"}]))
        r, d = self.run_v([(2, fail_log("TestSlowLease")), (0, "ok")], self.flakes(unlabelled))
        self.assertEqual((r["verdict"], len(d.argvs), self.gate.asked), ("fail", 1, 0))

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

    def test_the_entrypoint_time_lines_do_not_stop_a_flake_rerun(self):
        # devcontainer/fsm-validate-entrypoint.sh prints time lines on stderr,
        # also after make's error lines; the log tail ends with them
        lines = fail_log("TestSlowLease").splitlines()
        lines.insert(-1, "fsm-validate: 2026-12-21T00:00:09Z target test-commit ended after 9s; "
                         "target test-fast starts")
        lines.append("fsm-validate: 2026-12-21T00:00:10Z target test-commit ended after 10s; "
                     "make test-agent-complete exited 2 after 10s")
        r, d = self.run_v([(2, "\n".join(lines)), (0, "ok")], self.flakes())
        self.assertEqual((r["verdict"], len(d.argvs)), ("pass", 2))
        self.assertIn("fsm-validate: ", self.log.read_text(), "the log keeps them")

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
        self.assertEqual(r["flake_rerun"]["repeated"], ["pkg/x.TestSlowLease"])
        self.assertIn("quarantine", r["log_tail"])
        # the owner's validate.log holds only the last lines of the tail
        # (epic.py VALIDATE_LOG_LINES): the note must be at its end too
        last = "\n".join(r["log_tail"].splitlines()[-3:])
        self.assertIn("KNOWN FLAKES, NOT THIS CHANGE", last)
        self.assertIn("pkg/x.TestSlowLease (#7001)", last)
        self.assertIn("pkg/x.TestSlowLease (#7001)", r["log_tail"][:2000])
        self.assertIn("KNOWN FLAKES, NOT THIS CHANGE", self.log.read_text())
        self.assertLessEqual(len(r["log_tail"]), 20000)
        rec = self.repeats()
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]["tests"],
                         [{"package": "pkg/x", "test": "TestSlowLease", "issues": [7001]}])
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


class TestOpenFlakeIssues(unittest.TestCase):
    """GhCLI.open_flake_issues: one GraphQL read, normalised for flake_tests."""

    def gh(self, data):
        import adapters
        gh = adapters.GhCLI("cfg-is/cfgms", token="t")
        self.calls = []

        def fake_json(args, timeout=None):
            self.calls.append(args)
            return data
        gh._json = fake_json
        return gh

    NODE = {"number": 6407, "title": "cmd/steward: TestRepair_BakedHost flakes", "body": "b",
            "state": "OPEN", "labels": {"nodes": [{"name": "flaky"}, {"name": "internal"}]},
            "timelineItems": {"nodes": [
                {"__typename": "LabeledEvent", "createdAt": LABELLED_AT,
                 "actor": {"login": TRUSTED}, "label": {"name": "flaky"}},
                {"__typename": "RenamedTitleEvent", "createdAt": "2026-12-20T11:00:00Z",
                 "actor": {"login": "someone"}}]},
            "userContentEdits": {"totalCount": 1, "nodes": [
                {"editedAt": "2026-12-20T09:00:00Z", "editor": {"login": TRUSTED}}]}}

    def wrap(self, nodes, total=None):
        return {"data": {"repository": {"issues": {
            "totalCount": len(nodes) if total is None else total, "nodes": nodes}}}}

    def test_normalised_issues_and_the_trusted_login(self):
        got = self.gh(self.wrap([self.NODE])).open_flake_issues(poster=lambda: TRUSTED)
        self.assertEqual(got["trusted"], TRUSTED)
        (it,) = got["issues"]
        self.assertEqual(it["labels"], ["flaky", "internal"])
        self.assertEqual(it["label_events"], [{"at": LABELLED_AT, "actor": TRUSTED,
                                               "label": "flaky"}])
        self.assertEqual(it["renames"], [{"at": "2026-12-20T11:00:00Z", "actor": "someone"}])
        self.assertEqual(it["edits"], [{"at": "2026-12-20T09:00:00Z", "editor": TRUSTED}])
        self.assertTrue(it["edits_complete"])
        self.assertIn("graphql", self.calls[0])
        # the rename by someone else after the label: the issue does not count
        self.assertEqual(validator.flake_tests(got), {})

    def test_fails_closed(self):
        for data, poster in ((self.wrap([self.NODE]), lambda: ""),
                             (self.wrap([self.NODE], total=101), lambda: TRUSTED),
                             ({"data": {}}, lambda: TRUSTED),
                             (self.wrap([dict(self.NODE, timelineItems=None)]), lambda: TRUSTED)):
            with self.subTest(data=str(data)[:60]), self.assertRaises(RuntimeError):
                self.gh(data).open_flake_issues(poster=poster)

    def test_more_body_edits_than_read_marks_the_edit_list_incomplete(self):
        node = dict(self.NODE, userContentEdits={"totalCount": 150, "nodes": []})
        (it,) = self.gh(self.wrap([node])).open_flake_issues(poster=lambda: TRUSTED)["issues"]
        self.assertFalse(it["edits_complete"])


class TestPrValidatorLeaseForRerun(unittest.TestCase):
    """prvalidate.renew_for_rerun renews val-<target> and the owner record
    before a flake rerun; owner_live counts the renewal."""

    def setUp(self):
        import prvalidate
        import validatorowners
        self.pv, self.vo = prvalidate, validatorowners
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = prvalidate.Home(Path(self.tmp.name) / "home")
        self.t = types.SimpleNamespace(name="pr-5", lease_key="val-pr-5")
        self.renewals = []
        test = self

        class Helper:
            answer = "renewed"

            def lease_renew(self, key, ttl):
                test.renewals.append((key, ttl))
                return self.answer, ""
        self.helper = Helper()
        self.svc = types.SimpleNamespace(helper=self.helper)

    def test_renews_the_lease_for_a_full_ttl_and_marks_the_owner_record(self):
        self.home.set_owner("pr-5", {"token": "tok", "started_epoch": 1.0, "pid": os.getpid()})
        self.assertTrue(self.pv.renew_for_rerun(self.home, self.svc, self.t, "tok"))
        self.assertEqual(self.renewals, [("val-pr-5", self.vo.lease_ttl_secs())])
        self.assertGreater(self.vo.lease_ttl_secs(), validator.RERUN_GATE_WAIT_SECS)
        rec = self.home.owner("pr-5")
        self.assertGreater(rec["renewed_epoch"], 1.0)
        # started long ago, renewed now: alive
        self.assertTrue(self.vo.owner_live(rec))
        self.assertFalse(self.vo.owner_live(dict(rec, renewed_epoch=None)))

    def test_no_renewal_no_rerun(self):
        self.home.set_owner("pr-5", {"token": "tok", "started_epoch": 1.0})
        self.helper.answer = "not_holder"
        self.assertFalse(self.pv.renew_for_rerun(self.home, self.svc, self.t, "tok"))
        self.helper.answer = "renewed"
        self.assertFalse(self.pv.renew_for_rerun(self.home, self.svc, self.t, "other-token"))
        self.assertNotIn("renewed_epoch", self.home.owner("pr-5"))


class TestCapacityRerunGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lock_path = Path(self.tmp.name) / "capacity.lock"
        self.now = [0.0]
        self.sleeps = []

    def gate(self, answers, wait=60, poll=15):
        answers = list(answers)

        def capacity():
            return answers.pop(0) if answers else (False, "CAPACITY_FULL")

        def sleep(s):
            self.sleeps.append(s)
            self.now[0] += s
        return validator.capacity_rerun_gate(
            wait=wait, poll=poll, capacity=capacity,
            lock_factory=lambda: validator.CapacityLock(self.lock_path),
            sleep=sleep, clock=lambda: self.now[0])

    def test_admitted_returns_the_held_lock(self):
        held, why = self.gate([(True, "CAPACITY_OK")])
        self.assertEqual(why, "")
        self.assertTrue(held.held)
        self.assertFalse(validator.CapacityLock(self.lock_path).try_acquire())
        held.release()
        self.assertTrue(validator.CapacityLock(self.lock_path).try_acquire())

    def test_admitted_after_a_refusal(self):
        held, _ = self.gate([(False, "CAPACITY_FULL"), (True, "CAPACITY_OK")])
        self.assertIsNotNone(held)
        self.assertEqual(self.sleeps, [15])
        held.release()

    def test_never_admitted_gives_up_after_the_wait_and_releases_the_lock(self):
        held, why = self.gate([], wait=60, poll=15)
        self.assertIsNone(held)
        self.assertEqual(why, "CAPACITY_FULL")
        self.assertEqual(sum(self.sleeps), 60)
        self.assertTrue(validator.CapacityLock(self.lock_path).try_acquire())

    def test_a_busy_lock_is_waited_out_then_refused(self):
        other = validator.CapacityLock(self.lock_path)
        self.assertTrue(other.try_acquire())
        self.addCleanup(other.release)
        held, why = self.gate([(True, "CAPACITY_OK")], wait=30, poll=15)
        self.assertIsNone(held)
        self.assertEqual(why, "capacity lock busy")


if __name__ == "__main__":
    unittest.main(verbosity=2)
