#!/usr/bin/env python3
"""
Tests: scripts/fsm/ciflake.py, the judgement whether the failed checks of a
head commit look like a flake (the supervisor then runs the failed jobs again
once, before it wakes the owner), and the GitHub reads it needs
(GhCLI.head_checks, run_info, rerun_failed_jobs, compare_files).

Each rule has a test that fails when the rule is undone. The supervisor's own
behaviour (one rerun for each head, no wake, restart, time limits) is in
test-fsm-epic-ci-rerun.py.

Run: python3 .claude/tooling/scripts/tests/test-fsm-ci-flake.py
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fsm"))

import adapters  # noqa: E402
import cilog  # noqa: E402
import ciflake  # noqa: E402

FAKE_GH = Path(__file__).resolve().parent / "fsm_fakes" / "gh"
MOD = "github.com/cfgis/cfgms"


def plain_fail(pkg, *tests, extra=""):
    """What `go test` prints for a package with failing tests."""
    body = "".join(f"--- FAIL: {t} (0.10s)\n    x_test.go:9: Condition never satisfied\n" for t in tests)
    return f"{extra}{body}FAIL\nFAIL\t{MOD}/{pkg}\t1.5s\n"


def stamped(text):
    """The text as a job log serves it: a BOM, then a timestamp on every line."""
    return "﻿" + "".join(f"2026-12-16T02:00:0{i % 10}.1234567Z {ln}\n"
                              for i, ln in enumerate(text.splitlines()))


def json_event(action, pkg, test=None, **kw):
    d = {"Time": "2026-12-15T00:10:58Z", "Action": action, "Package": f"{MOD}/{pkg}"}
    if test:
        d["Test"] = test
    d.update(kw)
    return json.dumps(d)


class TestParse(unittest.TestCase):
    def found_in(self, text):
        p = ciflake.parse_job_log(text)
        self.assertEqual(p["other"], [], p)
        return p["tests"]

    def test_a_failing_test_is_attributed_to_the_package_that_follows_it(self):
        log = "ok  \t" + MOD + "/pkg/a\t0.3s\n" + plain_fail("pkg/b", "TestOne", "TestTwo")
        self.assertEqual(self.found_in(stamped(log)), {("pkg/b", "TestOne"), ("pkg/b", "TestTwo")})

    def test_a_subtest_counts_as_its_top_level_test(self):
        log = ("--- FAIL: TestTop (0.2s)\n    --- FAIL: TestTop/sub_a (0.1s)\n"
               f"FAIL\nFAIL\t{MOD}/pkg/b\t1s\n")
        self.assertEqual(self.found_in(log), {("pkg/b", "TestTop")})

    def test_two_packages_each_get_their_own_tests(self):
        log = plain_fail("pkg/a", "TestA") + plain_fail("pkg/b", "TestB")
        self.assertEqual(self.found_in(log), {("pkg/a", "TestA"), ("pkg/b", "TestB")})

    def test_go_test_json_lines_are_read_the_same_way(self):
        log = "\n".join([
            json_event("run", "cmd/x", "TestJ"),
            json_event("output", "cmd/x", "TestJ", Output="--- FAIL: TestJ (0.1s)\n"),
            json_event("fail", "cmd/x", "TestJ/sub", Elapsed=0.1),
            json_event("fail", "cmd/x", "TestJ", Elapsed=0.1),
            json_event("fail", "cmd/x", Elapsed=0.4)])
        self.assertEqual(self.found_in(stamped(log)), {("cmd/x", "TestJ")})

    def test_json_package_failure_with_no_failing_test_is_something_else(self):
        p = ciflake.parse_job_log(json_event("fail", "cmd/x", Elapsed=0.4))
        self.assertTrue(p["other"])

    def test_json_failed_build_is_something_else(self):
        p = ciflake.parse_job_log(json_event("fail", "cmd/x", Elapsed=0, FailedBuild=f"{MOD}/pkg/y"))
        self.assertTrue(p["other"])

    def test_an_annotation_prefix_does_not_hide_a_json_line(self):
        log = "##[error]" + json_event("fail", "cmd/x", "TestJ") + "\n" + \
              "##[error]" + json_event("fail", "cmd/x", Elapsed=1)
        self.assertEqual(self.found_in(log), {("cmd/x", "TestJ")})

    def test_a_data_race_is_something_else(self):
        log = plain_fail("pkg/b", "TestRace", extra="WARNING: DATA RACE\nWrite at 0x00c0001 by goroutine 8:\n")
        self.assertTrue(ciflake.parse_job_log(log)["other"])

    def test_a_panic_and_a_runtime_fatal_error_are_something_else(self):
        for line in ("panic: assignment to entry in nil map", "fatal error: all goroutines are asleep",
                     "panic: test timed out after 10m0s", "signal: killed"):
            self.assertTrue(ciflake.parse_job_log(plain_fail("pkg/b", "TestP", extra=line + "\n"))["other"], line)

    def test_a_test_that_prints_panic_in_its_indented_log_is_still_a_test_failure(self):
        log = ("--- FAIL: TestP (0.1s)\n    p_test.go:3: recovered: panic: boom\n"
               f"FAIL\nFAIL\t{MOD}/pkg/b\t1s\n")
        self.assertEqual(self.found_in(log), {("pkg/b", "TestP")})

    def test_build_and_setup_failures_are_something_else(self):
        for tail in ("[build failed]", "[setup failed]"):
            log = f"# {MOD}/pkg/b\npkg/b/x.go:4:2: undefined: z\nFAIL\t{MOD}/pkg/b {tail}\n"
            self.assertTrue(ciflake.parse_job_log(log)["other"], tail)

    def test_a_compile_error_line_is_something_else_and_a_compiler_warning_is_not(self):
        self.assertTrue(ciflake.parse_job_log("pkg\\storage\\x.go:452:10: undefined: inImmediateTx\n")["other"])
        warn = "../../../go/pkg/mod/a/cpu.go:75:17: warning: variable length array folded\n"
        self.assertEqual(self.found_in(warn + plain_fail("pkg/b", "TestW")), {("pkg/b", "TestW")})

    def test_a_package_that_fails_with_no_failing_test_is_something_else(self):
        self.assertTrue(ciflake.parse_job_log(f"FAIL\t{MOD}/pkg/b\t1s\n")["other"])

    def test_a_failing_test_with_no_package_result_is_something_else(self):
        self.assertTrue(ciflake.parse_job_log("--- FAIL: TestLost (0.1s)\n")["other"])
        self.assertTrue(ciflake.parse_job_log("--- FAIL: TestLost (0.1s)\nok  \t" + MOD + "/pkg/c\t1s\n")["other"])

    def test_a_sharded_api_run_names_the_api_package(self):
        # the log's code page damages the mark in front of the line: it is not matched
        log = ("--- FAIL: TestApiShard (8.9s)\nFAIL\n"
               "âŒ shard 2: the features/controller/api test binary exited 1\n")
        self.assertEqual(self.found_in(log), {("features/controller/api", "TestApiShard")})

    def test_a_shard_that_exited_by_a_signal_or_without_status_is_something_else(self):
        log = "--- FAIL: TestApiShard (8.9s)\nshard 2: the features/controller/api test binary exited 137\n"
        self.assertTrue(ciflake.parse_job_log(log)["other"])
        self.assertTrue(ciflake.parse_job_log("shard 3: no readable exit status\n")["other"])

    def test_a_runner_fault_counts_only_on_a_line_of_the_runner(self):
        fault = "##[error]The runner has received a shutdown signal. This can happen when the runner service is stopped."
        p = ciflake.parse_job_log(stamped(fault))
        self.assertEqual((p["tests"], p["other"], len(p["runner"])), (set(), [], 1))
        line = "##[error]Failed to download action 'https://api.github.com/repos/a/b/tarball/c'"
        self.assertEqual(len(ciflake.parse_job_log(line)["runner"]), 1, line)
        # a git or curl line is a command's own failure: not judged as a runner fault
        for line in ("fatal: unable to access 'https://github.com/x/y/': Could not resolve host: github.com",
                     "error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502"):
            self.assertEqual(len(ciflake.parse_job_log(line)["runner"]), 0, line)
        # a warning that the runner got over (a retry) is no fault
        warn = "##[warning]Failed to download action 'https://x'. Error: boom. Retrying in 13 seconds"
        self.assertEqual(ciflake.parse_job_log(warn)["runner"], [])
        # a step that then ends with the exit code of a real command is not explained by it
        both = ("##[error]Failed to download action 'https://x'\n"
                "##[error]Process completed with exit code 2.\n")
        self.assertEqual(ciflake.parse_job_log(both)["runner"], [])
        # also when the failed step comes first (a later `if: always()` step reports the fault)
        after = ("##[error]Process completed with exit code 1.\n"
                 "##[error]The runner has received a shutdown signal.\n")
        self.assertEqual(ciflake.parse_job_log(after)["runner"], [])
        action = ("##[error]The process '/usr/bin/git' failed with exit code 128\n"
                  "##[error]The runner has received a shutdown signal.\n")
        self.assertEqual(ciflake.parse_job_log(action)["runner"], [])
        zero = ("##[error]Process completed with exit code 0.\n"
                "##[error]The runner has received a shutdown signal.\n")
        self.assertEqual(len(ciflake.parse_job_log(zero)["runner"]), 1)
        # the same words inside a test's own output are no runner fault
        log = ("[WARN] Received request to deprovision: the device is gone\n"
               "    net_test.go:5: Could not resolve host: unreachable.test\n" + plain_fail("pkg/b", "TestN"))
        p = ciflake.parse_job_log(log)
        self.assertEqual((p["runner"], p["tests"]), ([], {("pkg/b", "TestN")}))

    def test_a_log_that_says_nothing_has_no_tests_no_runner_fault_and_nothing_else(self):
        p = ciflake.parse_job_log("lint: 3 issues\n##[error]Process completed with exit code 1.\n")
        self.assertEqual((p["tests"], p["runner"], p["other"]), (set(), [], []))


class TestChanges(unittest.TestCase):
    def test_a_file_belongs_to_the_package_of_its_directory(self):
        self.assertEqual(ciflake.package_of("pkg/a/b.go"), "pkg/a")
        self.assertEqual(ciflake.package_of("main.go"), ".")
        self.assertEqual(ciflake.package_of("pkg/a/testdata/x/y.json"), "pkg/a")

    def test_files_that_every_package_uses_make_the_change_universal(self):
        for f in ("go.mod", "go.sum", "Makefile", ".github/workflows/x.yml"):
            self.assertTrue(ciflake.changes([f])[1], f)
        self.assertEqual(ciflake.changes(["pkg/a/b.go", "docs/x.md"]), ({"pkg/a", "docs"}, False))


def check(i, name, conclusion="failure", run=None, app="github-actions", status="completed"):
    return {"id": i, "name": name, "status": status, "conclusion": conclusion, "app": app,
            "run": 7000 + i if run is None else run}


def flake_issue(number, title, body="", actor="trusted"):
    return {"number": number, "title": title, "body": body, "state": "OPEN", "labels": ["flaky", "internal"],
            "label_events": [{"at": "2026-12-01T00:00:00Z", "actor": actor, "label": "flaky"}],
            "renames": [], "edits": [], "edits_complete": True}


class Judge:
    """judge() with fixed answers and a record of what it read."""

    def __init__(self, logs, files=("src/a.go",), flakes=None, flakes_raise=False):
        self.logs, self.files, self.flakes, self.flakes_raise = logs, files, flakes, flakes_raise
        self.read = []

    def __call__(self, checks):
        def log(i):
            self.read.append(("log", i))
            return self.logs.get(i)

        def diff():
            self.read.append(("diff",))
            return None if self.files is None else list(self.files)

        def flakes():
            self.read.append(("flakes",))
            if self.flakes_raise:
                raise RuntimeError("no issues")
            return self.flakes or {"trusted": "trusted", "issues": []}
        return ciflake.judge(checks, log, diff, flakes)


GOOD = plain_fail("pkg/other", "TestSlow")


class TestJudge(unittest.TestCase):
    def test_a_failing_test_in_a_package_the_slice_does_not_change_is_rerun(self):
        j = Judge({1: GOOD})
        v = j([check(1, "Windows Unit Tests (steward)", run=70), check(2, "Build Gate", run=71)])
        self.assertTrue(v.rerun, v.why)
        self.assertEqual(v.tests, [("pkg/other", "TestSlow", "Windows Unit Tests (steward)")])
        self.assertEqual(v.runs, [70, 71])           # the aggregator's run is rerun with the rest
        self.assertEqual(v.pending, [])
        self.assertNotIn(("flakes",), j.read)         # not asked: no package of the slice is involved

    def test_the_aggregator_jobs_are_not_read_and_decide_nothing(self):
        j = Judge({1: GOOD})
        j([check(1, "job"), check(2, "Build Gate"), check(3, "unit-tests")])
        self.assertEqual([r for r in j.read if r[0] == "log"], [("log", 1)])

    def test_only_aggregators_or_cancelled_jobs_is_not_a_flake(self):
        j = Judge({})
        self.assertFalse(j([check(2, "Build Gate")]).rerun)
        self.assertFalse(j([check(2, "Build Gate"), check(3, "job", "cancelled")]).rerun)

    def test_a_cancelled_job_is_ignored_but_its_run_is_rerun(self):
        v = Judge({1: GOOD})([check(1, "job", run=70), check(5, "sibling", "cancelled", run=72)])
        self.assertTrue(v.rerun)
        self.assertEqual(v.runs, [70, 72])

    def test_the_time_limit_of_the_reads_passes_through_judge(self):
        def late():
            raise ciflake.CiRerunTimeout()
        logs = {1: plain_fail("pkg/other", "TestSlow")}
        with self.assertRaises(ciflake.CiRerunTimeout):
            ciflake.judge([check(1, "job")], logs.get, lambda: ["pkg/other/x.go"], late)
        # any other failure of the flake read is "no known flakes"
        v = Judge(logs, files=["pkg/other/x.go"], flakes_raise=True)([check(1, "job")])
        self.assertFalse(v.rerun)

    def test_more_failing_tests_than_the_cap_are_not_judged(self):
        logs = {1: plain_fail("pkg/other", "TestA", "TestB")}
        with mock.patch.object(ciflake, "SEEN_TESTS_CAP", 1):
            v = Judge(logs)([check(1, "job")])
        self.assertFalse(v.rerun)
        self.assertIn("too many", v.why)
        self.assertTrue(Judge(logs)([check(1, "job")]).rerun)      # under the cap

    def test_a_check_of_another_app_or_a_timed_out_job_is_not_a_flake(self):
        for odd in (check(9, "CodeQL", app="github-advanced-security", run=0),
                    check(9, "slow", "timed_out"), check(9, "wf", "startup_failure")):
            self.assertFalse(Judge({1: GOOD})([check(1, "job"), odd]).rerun, odd)

    def test_a_job_whose_workflow_run_is_unknown_is_not_a_flake(self):
        c = check(1, "job")
        c["run"] = None
        self.assertFalse(Judge({1: GOOD})([c]).rerun)

    def test_an_unreadable_log_is_not_a_flake(self):
        self.assertFalse(Judge({})([check(1, "job")]).rerun)
        self.assertFalse(Judge({1: GOOD})([check(1, "job"), check(2, "other job")]).rerun)

    def test_a_log_with_a_build_error_a_race_or_no_failing_test_is_not_a_flake(self):
        for log in ("pkg/a/x.go:4:2: undefined: z\nFAIL\t" + MOD + "/pkg/other [build failed]\n",
                    plain_fail("pkg/other", "TestSlow", extra="WARNING: DATA RACE\n"),
                    "lint: 3 issues\n##[error]Process completed with exit code 1.\n",
                    GOOD + "panic: boom\n"):
            self.assertFalse(Judge({1: log})([check(1, "job")]).rerun, log[:40])

    def test_one_bad_job_among_good_ones_decides_for_the_head(self):
        v = Judge({1: GOOD, 2: "pkg/a/x.go:4:2: undefined: z\n"})([check(1, "good"), check(2, "bad")])
        self.assertFalse(v.rerun)
        self.assertIn("bad", v.why)

    def test_a_test_in_a_package_the_slice_changes_is_not_a_flake(self):
        v = Judge({1: GOOD}, files=["pkg/other/x.go"])([check(1, "job")])
        self.assertFalse(v.rerun)
        self.assertIn("pkg/other", v.why)

    def test_a_test_file_or_test_data_of_the_package_counts_as_a_change_of_it(self):
        for f in ("pkg/other/x_test.go", "pkg/other/testdata/a/b.json", "pkg/other/README.md"):
            self.assertFalse(Judge({1: GOOD}, files=[f])([check(1, "job")]).rerun, f)

    def test_a_change_in_a_subdirectory_is_not_a_change_of_the_package(self):
        self.assertTrue(Judge({1: GOOD}, files=["pkg/other/sub/x.go"])([check(1, "job")]).rerun)

    def test_a_change_of_go_mod_the_makefile_or_a_workflow_is_a_change_of_every_package(self):
        for f in ("go.mod", "go.sum", "Makefile", ".github/workflows/x.yml"):
            v = Judge({1: GOOD}, files=[f])([check(1, "job")])
            self.assertFalse(v.rerun, f)

    def test_an_unreadable_diff_is_not_a_flake(self):
        self.assertFalse(Judge({1: GOOD}, files=None)([check(1, "job")]).rerun)

    def test_the_diff_is_not_read_for_a_runner_fault(self):
        fault = "##[error]The hosted runner lost communication with the server.\n"
        j = Judge({1: fault})
        v = j([check(1, "job")])
        self.assertTrue(v.rerun, v.why)
        self.assertEqual(v.runner[0][0], "job")
        self.assertNotIn(("diff",), j.read)

    def test_an_open_flake_issue_lets_a_test_of_a_changed_package_be_rerun(self):
        issues = {"trusted": "trusted", "issues": [
            flake_issue(77, "pkg/other: TestSlow fails on a slow runner")]}
        j = Judge({1: GOOD}, files=["pkg/other/x.go"], flakes=issues)
        self.assertTrue(j([check(1, "job")]).rerun)
        # a flake issue for another test, or one the trusted identity did not label, does not
        other = {"trusted": "trusted", "issues": [flake_issue(78, "pkg/other: TestOther fails")]}
        self.assertFalse(Judge({1: GOOD}, files=["pkg/other/x.go"], flakes=other)([check(1, "job")]).rerun)
        forged = {"trusted": "trusted", "issues": [
            flake_issue(79, "pkg/other: TestSlow fails", actor="stranger")]}
        self.assertFalse(Judge({1: GOOD}, files=["pkg/other/x.go"], flakes=forged)([check(1, "job")]).rerun)

    def test_flake_issues_that_cannot_be_read_make_no_test_flaky(self):
        j = Judge({1: GOOD}, files=["pkg/other/x.go"], flakes_raise=True)
        self.assertFalse(j([check(1, "job")]).rerun)

    def test_a_flake_issue_also_works_when_a_universal_file_changed(self):
        issues = {"trusted": "trusted", "issues": [flake_issue(77, "pkg/other: TestSlow fails")]}
        self.assertTrue(Judge({1: GOOD}, files=["go.sum"], flakes=issues)([check(1, "job")]).rerun)

    def test_a_run_with_a_job_still_running_is_listed_as_pending(self):
        v = Judge({1: GOOD})([check(1, "job", run=70), check(2, "other job", "", run=70, status="in_progress")])
        self.assertTrue(v.rerun)
        self.assertEqual(v.pending, [70])

    def test_no_failed_check_is_not_a_flake(self):
        self.assertFalse(Judge({})([check(1, "job", "success")]).rerun)
        self.assertFalse(Judge({})([check(1, "job", "", status="in_progress")]).rerun)

    def test_more_aggregator_names_can_come_from_the_environment(self):
        with mock.patch.dict(os.environ, {ciflake.AGGREGATORS_ENV: "gate-two, other"}):
            v = Judge({1: GOOD})([check(1, "job"), check(2, "gate-two")])
        self.assertEqual(v.runs, [7001, 7002])
        self.assertTrue(v.rerun)
        # without the setting the second job is a job of its own, with no log to read
        self.assertFalse(Judge({1: GOOD})([check(1, "job"), check(2, "gate-two")]).rerun)

    def test_the_verdict_note_is_small_data(self):
        v = Judge({1: GOOD})([check(1, "job", run=70)])
        note = v.to_note()
        self.assertEqual(note["tests"], [["pkg/other", "TestSlow", "job"]])
        json.dumps(note)


class TestNotes(unittest.TestCase):
    REC = {"phase": "failed_again", "tests": [["pkg/a", "TestBoth", "job"], ["pkg/a", "TestFirst", "job"]],
           "runner": []}

    def test_failed_both_times_and_only_once_are_told_apart(self):
        text = "\n".join(ciflake.rerun_notes(self.REC, [("pkg/a", "TestBoth"), ("pkg/b", "TestSecond")]))
        self.assertIn("ran the failed jobs of this commit again once", text)
        self.assertIn("Failed both times: pkg/a TestBoth", text)
        self.assertIn("Failed only the first time: pkg/a TestFirst", text)
        self.assertIn("Failed only the second time: pkg/b TestSecond", text)

    def test_a_head_that_was_not_rerun_has_no_note(self):
        self.assertEqual(ciflake.rerun_notes(None, []), [])
        self.assertEqual(ciflake.rerun_notes({"phase": "skipped"}, []), [])
        self.assertEqual(ciflake.rerun_notes({"phase": "waiting"}, []), [])

    def test_unreadable_second_logs_are_said(self):
        self.assertIn("could not be read", "\n".join(ciflake.rerun_notes(self.REC, None)))

    def test_a_refused_or_late_rerun_is_said(self):
        for phase, word in (("refused", "refused"), ("not_started", "did not start"),
                            ("timed_out", "did not end")):
            self.assertIn(word, "\n".join(ciflake.rerun_notes({"phase": phase, "tests": []}, None)))

    def test_notes_go_to_the_top_of_checks_log_and_are_cleaned(self):
        text = cilog.build(1, 1, 5, "a" * 40, [], notes=["ran again once\x1b[31m", "second line"])
        lines = text.splitlines()
        self.assertEqual(lines[3:5], ["ran again once", "second line"])
        self.assertEqual(cilog.build(1, 1, 5, "a" * 40, []).count("ran again"), 0)


class TestGhReads(unittest.TestCase):
    """GhCLI.head_checks, run_info, rerun_failed_jobs and compare_files against
    the fake gh, which answers like the GitHub API."""

    SHA = "a" * 40

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "gh.json"
        self.write(check_runs={self.SHA: [
            {"id": 11, "name": "job", "conclusion": "failure", "run": 900},
            {"id": 12, "name": "queued job", "conclusion": None, "status": "queued", "run": 900},
            {"id": 13, "name": "CodeQL", "conclusion": "failure", "app": "github-advanced-security"}]},
            runs={"900": {"attempt": 1, "status": "completed", "conclusion": "failure"},
                  "901": {"attempt": 2, "status": "in_progress"}},
            compare={self.SHA: [f"f{i}.go" for i in range(130)]})
        env = mock.patch.dict(os.environ, {"FSM_FAKE_GH_STATE": str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.gh = adapters.GhCLI("cfg-is/cfgms", token="t", binary=str(FAKE_GH))

    def write(self, **extra):
        st = {"prs": [], "issues": {}, "permissions": {}, "next": 1}
        st.update(extra)
        self.state.write_text(json.dumps(st))

    def test_head_checks_names_the_workflow_run_and_the_status_of_each_job(self):
        checks, complete = self.gh.head_checks(self.SHA)
        self.assertTrue(complete)
        self.assertEqual([(c["id"], c["status"], c["run"], c["app"]) for c in checks],
                         [(11, "completed", 900, "github-actions"), (12, "queued", 900, "github-actions"),
                          (13, "completed", None, "github-advanced-security")])

    def test_head_checks_says_when_the_list_is_not_complete_or_not_read(self):
        with mock.patch.object(adapters.GhCLI, "CHECK_RUN_PAGES", 0):
            self.assertIsNone(self.gh.head_checks(self.SHA))
        with mock.patch.dict(os.environ, {"FSM_FAKE_GH_FAIL": "check-runs"}):
            self.assertIsNone(self.gh.head_checks(self.SHA))

    def test_head_checks_is_not_complete_when_github_counts_more_than_it_lists(self):
        with mock.patch.dict(os.environ, {"FSM_FAKE_GH_CHECK_TOTAL_EXTRA": "3"}):
            checks, complete = self.gh.head_checks(self.SHA)
        self.assertEqual(len(checks), 3)
        self.assertFalse(complete)

    def test_run_info_reads_attempt_status_and_conclusion(self):
        self.assertEqual(self.gh.run_info(900), {"attempt": 1, "status": "completed", "conclusion": "failure"})
        self.assertIsNone(self.gh.run_info(999))

    def test_rerun_posts_to_the_run_and_github_refuses_a_run_in_progress(self):
        ok, why = self.gh.rerun_failed_jobs(900)
        self.assertTrue(ok, why)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["reruns"], ["900"])
        self.assertEqual(st["runs"]["900"]["attempt"], 2)
        ok, why = self.gh.rerun_failed_jobs(900)           # in progress now
        self.assertFalse(ok)
        self.assertIn("still in progress", why)
        self.assertFalse(self.gh.rerun_failed_jobs(901)[0])

    def test_compare_files_gives_both_paths_of_a_renamed_file(self):
        self.write(compare={self.SHA: ["a.go", {"filename": "new/b.go", "previous_filename": "old/b.go"}]})
        self.assertEqual(self.gh.compare_files("develop", self.SHA), ["a.go", "new/b.go", "old/b.go"])

    def test_a_refusal_of_github_is_told_from_a_call_with_no_answer(self):
        self.assertTrue(adapters.rerun_refused("gh: Cannot rerun a workflow run that is still in progress (HTTP 403)"))
        self.assertTrue(adapters.rerun_refused("HTTP 409: conflict"))
        self.assertFalse(adapters.rerun_refused("timeout"))
        self.assertFalse(adapters.rerun_refused("gh: connection reset by peer"))
        self.assertFalse(adapters.rerun_refused("gh: HTTP 502 Bad Gateway"))
        self.assertFalse(adapters.rerun_refused(""))

    def test_compare_files_stops_when_the_deadline_passes_between_pages(self):
        now, calls = [0.0], []
        real = adapters.GhCLI._gh

        def slow(inner, *a, **k):
            calls.append(1)
            out = real(inner, *a, **k)
            now[0] = 10 ** 6                    # page 1 was read; the deadline passes after it
            return out
        with mock.patch.object(adapters.time, "monotonic", lambda: now[0]), \
                mock.patch.object(adapters.GhCLI, "_gh", slow):
            self.assertIsNone(self.gh.compare_files("develop", self.SHA, deadline=100.0))
        self.assertEqual(len(calls), 1)         # page 2 was not asked for

    def test_compare_files_gives_up_when_its_deadline_has_passed(self):
        calls = []
        real = adapters.GhCLI._gh
        with mock.patch.object(adapters.GhCLI, "_gh", lambda inner, *a, **k: calls.append(1) or real(inner, *a, **k)):
            self.assertIsNone(self.gh.compare_files("develop", self.SHA, deadline=time.monotonic() - 1))
        self.assertEqual(calls, [])             # nothing was asked for

    def test_compare_files_reads_every_page(self):
        files = self.gh.compare_files("develop", self.SHA)
        self.assertEqual(files, [f"f{i}.go" for i in range(130)])
        self.assertIsNone(self.gh.compare_files("develop", "b" * 40))
        with mock.patch.object(adapters.GhCLI, "COMPARE_PAGES", 1):
            self.assertIsNone(self.gh.compare_files("develop", self.SHA))     # more than it may read


if __name__ == "__main__":
    unittest.main()
