#!/usr/bin/env python3
"""
Tests: scripts/pr_failure.py, `po-act.sh pr-failure <PR>` (cfgms-tooling #151).

A read-only report on why a cfgms pull request's checks are red: the failed
jobs, their failing tests and first error lines, whether the failing files are
in the diff, whether the same failure is on merge-queue / base-branch runs or on
other open pull requests, and a class (IN_SLICE, LIKELY_BASE_DEFECT,
TIMEOUT_BUDGET, UNKNOWN).

The job logs and GitHub answers are recorded fixtures
(scripts/tests/fixtures/pr_failure/README.md). The end-to-end cases run the real
command with fixtures/pr_failure/fake_gh.py as `gh` on PATH. No test calls
GitHub.

Run: python3 scripts/tests/test-pr-failure.py
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(SCRIPT_DIR)
FIX = os.path.join(SCRIPT_DIR, "fixtures", "pr_failure")
LOGS = os.path.join(FIX, "logs")
POACT = os.path.join(SCRIPTS, "po-act.sh")
TOOL = os.path.join(SCRIPTS, "pr_failure.py")

spec = importlib.util.spec_from_file_location("pr_failure", TOOL)
prf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prf)


def log_path(job_id):
    return os.path.join(LOGS, "repos_cfg_is_cfgms_actions_jobs_%d_logs.log" % job_id)


def parse(job_id):
    with open(log_path(job_id), encoding="utf-8", errors="replace") as f:
        return prf.parse_log(f)


def files_of(case, pr):
    with open(os.path.join(FIX, case, "repos_cfg_is_cfgms_pulls_%d_files_per_page_100_page_1.json" % pr)) as f:
        return json.load(f)


PANIC_6844 = 146675399282       # unit-tests-api, nil pointer panic in a goroutine
AGG_6844 = 146682237151         # unit-tests, the aggregate
WIN_6876 = 147271595389         # Windows controller leg, PR 6876
WIN_6875 = 147285894631         # the same leg and test, PR 6875
GATE_6876 = 147276665689        # Build Gate, PR 6876
MAC_6870 = 147226635675         # macOS cmd/steward shard 3 timeout, PR 6870
GATE_6870 = 147231775752        # Build Gate, PR 6870
WIN_TEST = "TestDispatcher_PinnedPrivilegeLookupFailure_IsRetriedNotEnded"
REST_6883 = 147441773413        # unit-tests-rest, PR 6883 (run 48056032739): SQLITE_BUSY in grant_lifecycle_test.go
REST_6882 = 147437875986        # unit-tests-rest, PR 6882: another test of that file, same SQLITE_BUSY
GRANT_FILE = "features/controller/dispatcher/grant_lifecycle_test.go"


class ParseRecordedLogs(unittest.TestCase):
    def test_failing_test_with_its_assertion_lines(self):
        f = parse(WIN_6876)
        self.assertEqual([t["name"] for t in f.tests], [WIN_TEST])
        details = "\n".join(f.tests[0]["details"])
        for want in ("Error:", "Not equal:", "expected: 1", "actual  : 0", "maintenance re-queues it"):
            self.assertIn(want, details)
        self.assertEqual(f.packages, ["features/controller/dispatcher"])
        self.assertIn("features/controller/dispatcher/dispatcher_pin_prepare_test.go", f.files)
        self.assertIsNone(f.timeout_kind())
        self.assertEqual(f.top_tests(), [WIN_TEST])

    def test_goroutine_panic_names_the_frames_in_this_repository(self):
        f = parse(PANIC_6844)
        self.assertEqual(f.tests, [])
        self.assertEqual(len(f.panics), 1)
        self.assertEqual(f.panics[0]["message"], "runtime error: invalid memory address or nil pointer dereference")
        funcs = [fr["func"] for fr in f.panics[0]["frames"]]
        self.assertEqual(funcs[0], "features/controller/api.(*AutomationRunStore).Get")
        self.assertIn("features/controller/api.(*grantFireStarter).endRun", funcs)
        self.assertIn({"func": "features/controller/api.(*grantFireStarter).endRun",
                       "file": "features/controller/api/trigger_grant_start.go", "line": 76},
                      f.panics[0]["frames"])
        self.assertEqual(f.panic_func(), "features/controller/api.(*AutomationRunStore).Get")
        self.assertIn("features/controller/api", f.dirs())
        self.assertTrue(any("shard 3: the features/controller/api test binary exited 2" in ln for ln in f.excerpt))
        self.assertIsNone(f.timeout_kind())
        # the stack ends at the first log line that other tests print after it
        self.assertTrue(any("trigger_grant_start.go:66" in ln for ln in f.excerpt))
        self.assertFalse(any("HMAC key is ephemeral" in ln for ln in f.excerpt), f.excerpt)

    def test_timeout_with_no_long_test_is_a_budget_timeout(self):
        f = parse(MAC_6870)
        self.assertEqual(f.timeout["after"], "6m0s")
        self.assertEqual([n for n, _ in f.timeout["running"]],
                         ["TestStoredIdentityReconnect_FallsBackToPreviousAddress",
                          "TestStoredIdentityReconnect_FallsBackToPreviousAddress/previous_address_reachable"])
        self.assertEqual([s for _, s in f.timeout["running"]], [0.0, 0.0])
        self.assertEqual(f.timeout_kind(), "budget")
        self.assertEqual(f.packages, ["cmd/steward"])
        self.assertEqual(f.budget, {"shard": "macos-cmd-steward-3", "sum": 359.5, "budget": 300.0})
        # the goroutine dump after the running-tests list is not a failing file
        self.assertEqual(f.files, [])
        self.assertIsNone(f.panic_func())
        self.assertEqual(f.top_tests(), [])

    def test_cgo_warnings_in_the_module_cache_are_not_failures(self):
        f = parse(MAC_6870)
        self.assertFalse(any("/pkg/mod/" in ln for ln in f.excerpt), f.excerpt)

    def test_aggregate_logs_have_no_signal_of_their_own(self):
        for job in (AGG_6844, GATE_6876, GATE_6870):
            f = parse(job)
            self.assertFalse(f.has_signal(), job)
        self.assertIn("##[error]macOS leg result 'failure' is not acceptable", parse(GATE_6870).excerpt)

    def test_a_steps_own_script_text_is_not_output(self):
        # the runner prints the step's script in cyan before it runs it
        f = parse(AGG_6844)
        self.assertFalse(any("echo" in ln for ln in f.excerpt), f.excerpt)


class ParseLines(unittest.TestCase):
    def test_prefixes_bom_crlf_and_ansi(self):
        lines = [
            "﻿2026-12-08T07:27:22.8968341Z --- FAIL: TestA (0.05s)\r\n",
            "job\tstep\t2026-12-08T07:27:22.9Z     a_test.go:12: \x1b[31mboom\x1b[0m\r\n",
            "2026-12-08T07:27:22.9061061Z FAIL\tgithub.com/cfgis/cfgms/pkg/x\t1.620s\n",
        ]
        f = prf.parse_log(lines)
        self.assertEqual([t["name"] for t in f.tests], ["TestA"])
        self.assertEqual(f.tests[0]["details"], ["    a_test.go:12: boom"])
        self.assertEqual(f.packages, ["pkg/x"])
        self.assertEqual(f.test_file_refs, ["a_test.go"])
        for ln in f.excerpt:
            self.assertNotIn("\x1b", ln)
            self.assertNotIn("\r", ln)

    def test_long_lines_are_capped_and_control_characters_removed(self):
        f = prf.parse_log(["--- FAIL: TestA (0.00s)\n", "    " + "x\x07\u202e" * 1000 + "\n"])
        d = f.tests[0]["details"][0]
        self.assertLessEqual(len(d), prf.LINE_CAP)
        self.assertNotIn("\x07", d)
        self.assertNotIn("\u202e", d)

    def test_unprintable_test_names_are_counted_not_reported(self):
        f = prf.parse_log(["--- FAIL: Test\u202eevil (0.00s)\n", "--- FAIL: TestOk/sub_case#01 (0.10s)\n"])
        self.assertEqual([t["name"] for t in f.tests], ["TestOk/sub_case#01"])
        self.assertEqual(f.unsafe_tests, 1)
        self.assertEqual(f.top_tests(), ["TestOk"])

    def test_a_test_running_long_at_the_alarm_hung(self):
        f = prf.parse_log([
            "panic: test timed out after 10m0s\n",
            "\trunning tests:\n",
            "\t\tTestSlow (9m58s)\n",
            "\n",
            "FAIL\tgithub.com/cfgis/cfgms/pkg/y\t600.1s\n",
        ])
        self.assertEqual(f.timeout_kind(), "hung")
        self.assertEqual(f.top_tests(), ["TestSlow"])
        self.assertEqual(f.timeout["running"], [["TestSlow", 598.0]])

    def test_job_time_limit(self):
        f = prf.parse_log(["##[error]The job running on runner X has exceeded the maximum execution time of 15 minutes.\n"])
        self.assertTrue(f.job_timeout)
        self.assertEqual(f.timeout_kind(), "budget")

    def test_compile_errors_name_their_files(self):
        f = prf.parse_log(["pkg/a/b.go:10:2: undefined: Foo\n",
                           "/home/runner/go/pkg/mod/x/y.go:1:1: warning: z\n"])
        self.assertEqual(f.files, ["pkg/a/b.go"])

    def test_c1_controls_and_line_separators_are_removed(self):
        s = prf.sanitize("a\x9b31mb\u2028c\u2029d\x85e")
        self.assertEqual(s, "a31mbcde")

    def test_unsafe_paths_and_panic_functions_are_dropped_and_counted(self):
        f = prf.parse_log([
            "FAIL\tgithub.com/cfgis/cfgms/pkg/\x1b[2Jevil\t0.1s\n",
            "panic: boom\n",
            "github.com/cfgis/cfgms/pkg/z.\u00c9vil(0x1)\n",
            "\t/home/runner/work/cfgms/cfgms/pkg/z/z.go:3 +0x1\n",
            "github.com/cfgis/cfgms/pkg/z.Other(0x1)\n",
            "\t/home/runner/work/cfgms/cfgms/pkg/z/\u202ez.go:5 +0x1\n",
            "github.com/cfgis/cfgms/pkg/z.Good(0x1)\n",
            "\t/home/runner/work/cfgms/cfgms/pkg/z/z.go:9 +0x1\n",
        ])
        self.assertEqual(f.packages, [])
        self.assertEqual(f.files, ["pkg/z/z.go"])
        self.assertEqual(f.unsafe_paths, 2)
        self.assertEqual(f.unsafe_funcs, 1)
        # the first function was dropped: its caller is not the panic's place
        self.assertIsNone(f.panic_func())
        self.assertEqual(f.panic_places(), [""])

    def test_created_by_frame_names_the_starting_function(self):
        f = parse(PANIC_6844)
        self.assertEqual(f.unsafe_funcs, 0)
        self.assertIn("features/controller/api.(*grantFireStarter).StartRun", [fr["func"] for fr in f.panics[0]["frames"]])

    def test_gate_finding_without_a_column_names_its_file(self):
        f = prf.parse_log(["features/x/y.go:12: rule 2: function too complex\n"])
        self.assertEqual(f.files, ["features/x/y.go"])
        self.assertTrue(f.has_signal())

    def test_excerpt_is_capped(self):
        f = prf.parse_log(["##[error]line %d\n" % i for i in range(500)])
        self.assertEqual(len(f.excerpt), prf.ERROR_LINES_PER_LEG)

    def test_go_durations(self):
        self.assertEqual(prf.go_duration("0s"), 0.0)
        self.assertEqual(prf.go_duration("1m30.5s"), 90.5)
        self.assertEqual(prf.go_duration("1h2m"), 3720.0)
        self.assertAlmostEqual(prf.go_duration("15ms"), 0.015)
        self.assertIsNone(prf.go_duration("soon"))


class InDiff(unittest.TestCase):
    def test_failing_file_outside_the_diff(self):
        d = prf.in_diff(parse(WIN_6876), files_of("pr6876", 6876))
        self.assertEqual(d["level"], "none")
        self.assertIn("features/controller/dispatcher/dispatcher_pin_prepare_test.go", d["files_not_in_diff"])

    def test_failing_file_in_the_diff(self):
        files = [{"filename": "features/controller/dispatcher/dispatcher_pin_prepare_test.go", "patch": ""}]
        d = prf.in_diff(parse(WIN_6876), files)
        self.assertEqual(d["level"], "file")
        self.assertEqual(d["files"], ["features/controller/dispatcher/dispatcher_pin_prepare_test.go"])

    def test_package_but_not_the_panic_files(self):
        # PR 6844 changed features/controller/api, but not the files of the panic
        d = prf.in_diff(parse(PANIC_6844), files_of("pr6844", 6844))
        self.assertEqual(d["level"], "package")
        self.assertEqual(d["packages"], ["features/controller/api"])
        self.assertEqual(d["files"], [])

    def test_failing_test_changed_in_the_patch(self):
        f = prf.parse_log(["--- FAIL: TestNew (0.00s)\n", "FAIL\tgithub.com/cfgis/cfgms/pkg/z\t0.1s\n"])
        hunk = {"filename": "pkg/q/q_test.go", "patch": "@@ -1,3 +1,4 @@ func TestNew(t *testing.T) {\n+\tx := 1\n"}
        added = {"filename": "pkg/q/r_test.go", "patch": "@@ -0,0 +1,3 @@\n+func TestNew(t *testing.T) {\n+}\n"}
        context_only = {"filename": "pkg/q/s_test.go", "patch": "@@ -1,3 +1,4 @@\n func TestNew(t *testing.T) {\n+\tx := 1\n"}
        # pkg/q is not the failed package (pkg/z): a test of the same name there is another test
        self.assertEqual(prf.in_diff(f, [hunk])["level"], "none")
        moved = [dict(x, filename=x["filename"].replace("pkg/q/", "pkg/z/")) for x in (hunk, added, context_only)]
        self.assertEqual(prf.in_diff(f, [moved[0]])["level"], "file")
        self.assertEqual(prf.in_diff(f, [moved[1]])["level"], "file")
        self.assertEqual(prf.in_diff(f, [moved[2]])["level"], "package")
        # only _test.go files hold tests
        not_test = dict(moved[1], filename="pkg/z/r.go")
        self.assertEqual(prf.in_diff(f, [not_test])["level"], "package")

    def test_bare_test_file_reference_resolves_to_the_failed_package(self):
        f = prf.parse_log(["--- FAIL: TestA (0.00s)\n", "    a_test.go:9: bad\n",
                           "FAIL\tgithub.com/cfgis/cfgms/pkg/w\t0.1s\n"])
        self.assertEqual(prf.in_diff(f, [{"filename": "pkg/w/a_test.go"}])["level"], "file")
        self.assertEqual(prf.in_diff(f, [{"filename": "pkg/v/a_test.go"}])["level"], "none")

    def test_renamed_file_counts_by_its_old_name(self):
        f = prf.parse_log(["pkg/a/old.go:1:1: undefined: X\n"])
        d = prf.in_diff(f, [{"filename": "pkg/a/new.go", "previous_filename": "pkg/a/old.go"}])
        self.assertEqual(d["level"], "file")

    def test_an_unsafe_diff_file_name_is_never_a_test_hit(self):
        # the diff's file names come from the PR author; the folder is a failed
        # package, but the name itself fails the path charset
        f = prf.parse_log(["--- FAIL: TestNew (0.00s)\n", "FAIL\tgithub.com/cfgis/cfgms/pkg/z\t0.1s\n"])
        evil = {"filename": "pkg/z/‮x_test.go", "patch": "@@ -0,0 +1,2 @@\n+func TestNew(t *testing.T) {\n"}
        d = prf.in_diff(f, [evil])
        self.assertEqual(d["tests"], [])
        self.assertEqual(d["level"], "package")

    def test_an_incomplete_diff_gives_unknown_unless_a_failing_file_is_in_it(self):
        f = parse(WIN_6876)
        self.assertEqual(prf.in_diff(f, [], complete=False)["level"], "unknown")
        self.assertEqual(prf.in_diff(f, [{"filename": "features/controller/dispatcher/x.go"}], complete=False)["level"],
                         "unknown")
        hit = [{"filename": "features/controller/dispatcher/dispatcher_pin_prepare_test.go"}]
        self.assertEqual(prf.in_diff(f, hit, complete=False)["level"], "file")


class SameFailure(unittest.TestCase):
    def test_same_test_on_another_pr(self):
        self.assertEqual(prf.same_failure(parse(WIN_6876), parse(WIN_6875)), ("same_test", [WIN_TEST]))

    def test_different_failures(self):
        self.assertEqual(prf.same_failure(parse(WIN_6876), parse(PANIC_6844))[0], "job_only")
        self.assertEqual(prf.same_failure(parse(WIN_6876), parse(MAC_6870))[0], "job_only")

    def test_same_panic_site(self):
        self.assertEqual(prf.same_failure(parse(PANIC_6844), parse(PANIC_6844)),
                         ("same_panic", ["features/controller/api.(*AutomationRunStore).Get"]))

    def test_both_budget_timeouts(self):
        self.assertEqual(prf.same_failure(parse(MAC_6870), parse(MAC_6870)), ("same_timeout", []))

    def test_two_tests_of_one_file_hit_the_same_flake(self):
        # 6883 and 6882 failed different tests of grant_lifecycle_test.go, both on
        # "database is locked (5) (SQLITE_BUSY)": a weak match, not job_only
        a, b = parse(REST_6883), parse(REST_6882)
        self.assertEqual(a.top_tests(), ["TestGrantLifecycle_ResendNeverRevivesOrStretchesTheGrant"])
        self.assertEqual(b.top_tests(), ["TestGrantLifecycle_CompletionEndsOnlyTheDevicesGrant"])
        self.assertEqual(prf.same_failure(a, b), ("same_file", [GRANT_FILE]))
        self.assertEqual(a.first_errors,
                         ["create execution grant: run store create grant: database is locked (#) (sqlite_busy)"])

    def test_same_error_text(self):
        a = prf.parse_log(["--- FAIL: TestA (0.00s)\n", "        Error:      Received unexpected error:\n",
                           "                    open db: database is locked (5) (SQLITE_BUSY)\n"])
        b = prf.parse_log(["--- FAIL: TestB (0.00s)\n", "        Error:      Received unexpected error:\n",
                           "                    open db: database is locked (6) (SQLITE_BUSY)\n"])
        self.assertEqual(prf.same_failure(a, b)[0], "same_error")

    def test_generic_error_text_is_not_a_match(self):
        a = prf.parse_log(["--- FAIL: TestA (0.00s)\n", "        Error:      Not equal:\n", "            expected: 1\n"])
        b = prf.parse_log(["--- FAIL: TestB (0.00s)\n", "        Error:      Not equal:\n", "            expected: 2\n"])
        self.assertEqual(a.first_errors, [])
        self.assertEqual(prf.same_failure(a, b)[0], "job_only")


def ref(match, facts=None):
    """A run with the same failure; a strong match has every failure of `facts`."""
    cov = prf.covers(facts, facts) if facts else prf.NO_COVER
    if match not in prf.STRONG:
        cov = dict(cov, tests=[], tests_exact=[])
    return {"match": match, "job_id": 1, "common": [], "covers": cov}


class Classify(unittest.TestCase):
    none = {"level": "none"}
    file = {"level": "file"}
    package = {"level": "package"}

    def test_budget_timeout(self):
        self.assertEqual(prf.classify_leg(parse(MAC_6870), self.file, [], [])[0], prf.TIMEOUT_BUDGET)

    def test_hung_test_is_not_a_budget_timeout(self):
        f = prf.parse_log(["panic: test timed out after 10m0s\n", "\trunning tests:\n", "\t\tTestSlow (9m58s)\n"])
        self.assertEqual(prf.classify_leg(f, self.none, [], [])[0], prf.UNKNOWN)
        self.assertEqual(prf.classify_leg(f, self.none, [], [ref("same_test", f)])[0], prf.LIKELY_BASE_DEFECT)

    def test_same_failure_on_base_or_queue_wins_over_the_diff(self):
        self.assertEqual(prf.classify_leg(parse(WIN_6876), self.file, [ref("same_test", parse(WIN_6876))], [])[0],
                         prf.LIKELY_BASE_DEFECT)

    def test_failing_file_in_the_diff(self):
        self.assertEqual(prf.classify_leg(parse(WIN_6876), self.file, [], [])[0], prf.IN_SLICE)
        # another open PR with the same failure does not outweigh the diff
        self.assertEqual(prf.classify_leg(parse(WIN_6876), self.file, [], [ref("same_test", parse(WIN_6876))])[0], prf.IN_SLICE)

    def test_same_failure_on_another_open_pr(self):
        self.assertEqual(prf.classify_leg(parse(WIN_6876), self.none, [], [ref("same_test", parse(WIN_6876))])[0],
                         prf.LIKELY_BASE_DEFECT)

    def test_job_only_matches_are_not_evidence(self):
        for refs in ([ref("job_only")], [ref("log_unreadable")], [ref("not_compared")]):
            self.assertEqual(prf.classify_leg(parse(WIN_6876), self.none, refs, refs)[0], prf.UNKNOWN)

    def test_weak_match_counts_only_after_the_diff_check(self):
        f = parse(REST_6883)
        for weak in ("same_file", "same_error"):
            self.assertEqual(prf.classify_leg(f, self.none, [], [ref(weak, f)])[0], prf.LIKELY_BASE_DEFECT)
            self.assertEqual(prf.classify_leg(f, self.none, [ref(weak, f)], [])[0], prf.LIKELY_BASE_DEFECT)
            self.assertEqual(prf.classify_leg(f, self.file, [ref(weak, f)], [ref(weak, f)])[0], prf.IN_SLICE)

    def test_job_time_limit_with_the_package_in_the_diff_is_unknown(self):
        f = prf.parse_log(["FAIL\tgithub.com/cfgis/cfgms/pkg/x\t1.0s\n",
                           "##[error]The job running on runner X has exceeded the maximum execution time of 15 minutes.\n"])
        c, reason = prf.classify_leg(f, self.package, [], [])
        self.assertEqual(c, prf.UNKNOWN)
        self.assertIn("time limit", reason)
        self.assertEqual(prf.classify_leg(f, self.none, [], [])[0], prf.TIMEOUT_BUDGET)
        # a Go test-binary timeout with no long test is the shard budget, diff or not
        self.assertEqual(prf.classify_leg(parse(MAC_6870), self.package, [], [])[0], prf.TIMEOUT_BUDGET)

    def test_package_only_is_unknown(self):
        c, reason = prf.classify_leg(parse(PANIC_6844), self.package, [], [])
        self.assertEqual(c, prf.UNKNOWN)
        self.assertIn("package", reason)

    def test_overall(self):
        self.assertEqual(prf.overall([]), prf.NONE)
        self.assertEqual(prf.overall([prf.TIMEOUT_BUDGET, prf.IN_SLICE]), prf.IN_SLICE)
        self.assertEqual(prf.overall([prf.TIMEOUT_BUDGET, prf.UNKNOWN, prf.LIKELY_BASE_DEFECT]), prf.UNKNOWN)
        self.assertEqual(prf.overall([prf.TIMEOUT_BUDGET, prf.LIKELY_BASE_DEFECT]), prf.LIKELY_BASE_DEFECT)
        self.assertEqual(prf.overall([prf.TIMEOUT_BUDGET]), prf.TIMEOUT_BUDGET)


class EndToEnd(unittest.TestCase):
    """The real command, through po-act.sh, with fake_gh.py as gh."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pr-failure-test-")
        cls.bin = os.path.join(cls.tmp, "bin")
        os.makedirs(cls.bin)
        with open(os.path.join(cls.bin, "gh"), "w") as f:
            f.write('#!/usr/bin/env bash\nexec python3 "%s" "$@"\n' % os.path.join(FIX, "fake_gh.py"))
        os.chmod(os.path.join(cls.bin, "gh"), 0o755)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_cmd(self, case, *args, via_poact=True):
        calls = os.path.join(self.tmp, "calls-%s-%d.log" % (case, len(os.listdir(self.tmp))))
        env = dict(os.environ)
        env.update({
            "PATH": self.bin + os.pathsep + env.get("PATH", ""),
            "FAKE_GH_DIR": os.path.join(FIX, case) + os.pathsep + LOGS,
            "FAKE_GH_LOG": calls,
            "FAKE_GH_RECORD": "",
            "CFGMS_NO_TSS_REEXEC": "1",
            "PO_CACHE_DIR": os.path.join(self.tmp, "po"),
            "CFGMS_BASE_BRANCH": "develop",
        })
        cmd = (["bash", POACT, "pr-failure"] if via_poact else ["python3", TOOL, "--repo", "cfg-is/cfgms",
                                                                "--base", "develop"]) + list(args)
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
        made = []
        if os.path.exists(calls):
            with open(calls) as f:
                made = [json.loads(ln) for ln in f if ln.strip()]
        return r, made

    def assert_read_only(self, calls):
        self.assertTrue(calls, "no gh call was made")
        for argv in calls:
            self.assertEqual(argv[0], "api", argv)
            for a in argv[2:]:
                self.assertEqual(a, "--allow-escape-sequences", argv)
            self.assertNotIn("-X", argv)

    def test_develop_race_panic_6844(self):
        r, calls = self.run_cmd("pr6844", "6844")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout
        self.assertIn("PR_FAILURE:6844:head=e7dbd7583810:failed=2:legs=1:aggregates=1:pending=0", out)
        self.assertIn("LEG:146675399282:run=47832656707:required=no:name=unit-tests-api", out)
        self.assertIn("  panic: features/controller/api.(*AutomationRunStore).Get "
                      "(features/controller/api/automation_run_binding.go:194)", out)
        self.assertIn("  in_diff: package (packages features/controller/api;", out)
        self.assertIn("AGGREGATE:146682237151:run=47832656707:required=yes:legs=146675399282:name=unit-tests", out)
        self.assertTrue(out.rstrip().endswith("CLASSIFICATION:6844:UNKNOWN"), out)
        self.assert_read_only(calls)

    def test_data_block_holds_the_log_text(self):
        r, _ = self.run_cmd("pr6844", "6844")
        lines = r.stdout.splitlines()
        begin = [i for i, ln in enumerate(lines) if ln.startswith("=== PR-FAILURE DATA ") and ln.endswith(" BEGIN ===")]
        end = [i for i, ln in enumerate(lines) if ln.startswith("=== PR-FAILURE DATA ") and ln.endswith(" END ===")]
        self.assertEqual(len(begin), 1)
        self.assertEqual(len(end), 1)
        self.assertEqual(lines[begin[0]].split()[3], lines[end[0]].split()[3])
        block = "\n".join(lines[begin[0] + 1:end[0]])
        self.assertIn("panic: runtime error: invalid memory address or nil pointer dereference", block)
        self.assertIn("trigger_grant_start.go:76", block)
        # log text never appears outside the block
        outside = "\n".join(lines[:begin[0]] + lines[end[0] + 1:])
        self.assertNotIn("goroutine", outside)
        self.assertLessEqual(len(block), prf.DATA_CAP + 200)

    def test_a_new_nonce_for_each_call(self):
        a, _ = self.run_cmd("pr6844", "6844")
        b, _ = self.run_cmd("pr6844", "6844")
        na = [ln for ln in a.stdout.splitlines() if ln.endswith(" BEGIN ===")][0]
        nb = [ln for ln in b.stdout.splitlines() if ln.endswith(" BEGIN ===")][0]
        self.assertNotEqual(na, nb)

    def test_same_failure_on_another_open_pr_6876(self):
        r, calls = self.run_cmd("pr6876", "6876")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout
        self.assertIn("LEG:147271595389:run=48005729758:required=no:"
                      "name=Windows Unit Tests (controller, cert, controlplane, sqlite)", out)
        self.assertIn("  tests: " + WIN_TEST, out)
        self.assertIn("  in_diff: none", out)
        self.assertIn("#6875 job 147285894631 same_test " + WIN_TEST, out)
        self.assertIn("AGGREGATE:147276665689:run=48005729758:required=yes:legs=147271595389:name=Build Gate", out)
        self.assertTrue(out.rstrip().endswith("CLASSIFICATION:6876:LIKELY_BASE_DEFECT"), out)
        self.assert_read_only(calls)

    def test_shard_timeout_6870_on_an_older_head(self):
        r, calls = self.run_cmd("pr6870", "--head", "6e2697d47a26dc6647d8608a1e3f2af56204159e", "6870")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout
        self.assertIn("note: --head is not the pull request's current head", out)
        self.assertIn("LEG:147226635675:run=47992056463:required=no:name=macOS Unit Tests (cmd/steward, shard 3/4)", out)
        self.assertIn("  timeout: after 6m0s, budget;", out)
        self.assertIn("  shard_budget: macos-cmd-steward-3 sum=359.5s budget=300s (over)", out)
        self.assertIn("AGGREGATE:147231775752:run=47992056463:required=yes:legs=147226635675:name=Build Gate", out)
        self.assertTrue(out.rstrip().endswith("CLASSIFICATION:6870:TIMEOUT_BUDGET"), out)
        # --head: the diff is the compare of the base with that head, not the PR's current files
        self.assertIn("note: diff: compare develop...6e2697d47a26 (the head given with --head)", out)
        self.assertIn(["api", "repos/cfg-is/cfgms/compare/develop...6e2697d47a26dc6647d8608a1e3f2af56204159e"], calls)
        self.assertFalse(any("/pulls/6870/files" in c[1] for c in calls))
        self.assert_read_only(calls)

    def test_shared_flake_6883_found_through_rerun_records(self):
        # PR 6883's unit-tests-rest failed a SQLITE_BUSY test. Other open PRs failed
        # the same test (#6887, #6888) and another test of the same file (#6882);
        # their later re-runs passed, so only filter=all still shows those failures.
        r, calls = self.run_cmd("pr6883", "--json", "--head", "c9ee766796736f2bdce89148414c1a429929b039", "6883")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rep = json.loads(r.stdout)
        leg = [j for j in rep["legs"] if j["job_id"] == REST_6883][0]
        self.assertEqual(leg["class"], "LIKELY_BASE_DEFECT")
        self.assertEqual(leg["diff"]["level"], "none")
        by_pr = {x["pr"]: x for x in leg["pr_refs"]}
        self.assertEqual(by_pr[6882]["match"], "same_file")
        self.assertEqual(by_pr[6882]["common"], [GRANT_FILE])
        self.assertEqual(by_pr[6882]["job_id"], REST_6882)
        self.assertEqual(by_pr[6887]["match"], "same_test")
        self.assertEqual(leg["prs_failed"], 0)
        # each open PR head's check runs are read once per report, with filter=all
        reads = [c[1] for c in calls if "/check-runs?filter=all" in c[1]]
        self.assertTrue(reads)
        self.assertEqual(len(reads), len(set(reads)))
        self.assertFalse(any("check_name=" in c[1] for c in calls))
        # the other failed leg (a Windows API test) keeps the PR class at UNKNOWN
        self.assertEqual(rep["classification"], "UNKNOWN")
        self.assert_read_only(calls)

    def test_green_head(self):
        r, calls = self.run_cmd("green6875", "6875")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["PR_FAILURE:6875:head=015bff64cc3e:no_failed_jobs:pending=0",
                                                 "CLASSIFICATION:6875:NONE"])
        self.assert_read_only(calls)

    def test_json(self):
        r, _ = self.run_cmd("pr6876", "--json", "6876")
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = json.loads(r.stdout)
        self.assertEqual(rep["classification"], "LIKELY_BASE_DEFECT")
        self.assertEqual(rep["head"], "383a7d896162f174af1fb0f8f231dab7069c421d")
        leg = rep["legs"][0]
        self.assertEqual(leg["job_id"], WIN_6876)
        self.assertEqual(leg["class"], "LIKELY_BASE_DEFECT")
        self.assertEqual([t["name"] for t in leg["log"]["tests"]], [WIN_TEST])
        self.assertEqual(leg["pr_refs"][0]["pr"], 6875)
        self.assertEqual(rep["aggregates"][0]["legs"], [WIN_6876])

    def test_unreadable_pull_request(self):
        r, _ = self.run_cmd("green6875", "999")
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stdout.startswith("PR_FAILURE_FAILED:999:pr_read "), r.stdout)

    def test_usage(self):
        for args in ([], ["abc"], ["0"], ["--head", "xyz", "6876"], ["6876", "6877"]):
            r, calls = self.run_cmd("pr6876", *args)
            self.assertEqual(r.returncode, 2, (args, r.stdout, r.stderr))
            self.assertEqual(calls, [], args)

    def test_direct_run_matches_poact(self):
        a, _ = self.run_cmd("pr6876", "--json", "6876")
        b, _ = self.run_cmd("pr6876", "--json", "6876", via_poact=False)
        self.assertEqual(json.loads(a.stdout), json.loads(b.stdout))

    def test_poact_help_lists_the_subcommand(self):
        r = subprocess.run(["bash", POACT, "help"], capture_output=True, text=True,
                           env=dict(os.environ, CFGMS_NO_TSS_REEXEC="1"), timeout=60)
        self.assertIn("pr-failure <PR_NUM>", r.stdout)


class Steps:
    """Answers given one per call, in order (the last one repeats)."""

    def __init__(self, *steps):
        self.steps = list(steps)

    def next(self):
        return self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]


class GhLogStream(unittest.TestCase):
    """Gh.lines with a gh that stops early: the read is reported as partial."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pr-failure-gh-")
        with open(os.path.join(self.tmp, "gh"), "w") as f:
            f.write('#!/usr/bin/env bash\nprintf -- "--- FAIL: TestX (0.00s)\\n"\n'
                    '[ -n "${FAKE_SLEEP:-}" ] && exec sleep "$FAKE_SLEEP"\nexit "${FAKE_EXIT:-0}"\n')
        os.chmod(os.path.join(self.tmp, "gh"), 0o755)
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = self.tmp + os.pathsep + self.old_path

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        os.environ.pop("FAKE_EXIT", None)
        os.environ.pop("FAKE_SLEEP", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_non_zero_exit_after_output_is_partial(self):
        os.environ["FAKE_EXIT"] = "3"
        status = {}
        lines = list(prf.Gh().lines("repos/o/cfgms/actions/jobs/1/logs", status))
        self.assertEqual(lines, ["--- FAIL: TestX (0.00s)\n"])
        self.assertEqual(status, {"partial": "log read ended with exit 3 after 24 bytes"})

    def test_clean_read(self):
        status = {}
        self.assertEqual(len(list(prf.Gh().lines("x/logs", status))), 1)
        self.assertEqual(status, {})

    def test_read_cap(self):
        old = prf.LOG_BYTES_CAP
        prf.LOG_BYTES_CAP = 5
        try:
            status = {}
            self.assertEqual(list(prf.Gh().lines("x/logs", status)), [])
            self.assertEqual(status, {"truncated": "log read stopped at the 5-byte cap"})
        finally:
            prf.LOG_BYTES_CAP = old

    def test_a_log_read_that_hangs_stops_at_the_time_limit(self):
        os.environ["FAKE_SLEEP"] = "60"
        old = prf.LOG_TIMEOUT
        prf.LOG_TIMEOUT = 1
        try:
            status = {}
            start = time.monotonic()
            self.assertEqual(list(prf.Gh().lines("x/logs", status)), ["--- FAIL: TestX (0.00s)\n"])
            self.assertLess(time.monotonic() - start, 30)
            self.assertEqual(status, {"truncated": "log read stopped after 1s"})
        finally:
            prf.LOG_TIMEOUT = old


class ReadErrors(unittest.TestCase):
    """Reads that fail after the head is known are noted, not fatal."""

    class Gh:
        def __init__(self, answers, logs):
            self.answers, self.logs = answers, logs

        """Answers by endpoint. An answer that is a list of steps is played in
        order, one step per call; a GhError step is raised."""

        def __init__(self, answers, logs, log_status=None):
            self.answers, self.logs, self.log_status = answers, logs, log_status or {}
            self.calls = []

        def json(self, endpoint):
            self.calls.append(endpoint)
            a = self.answers.get(endpoint)
            if isinstance(a, Steps):
                a = a.next()
            if isinstance(a, prf.GhError):
                raise a
            if a is None:
                raise prf.GhError("HTTP 404")
            return a

        def lines(self, endpoint, status=None):
            if endpoint not in self.logs:
                raise prf.GhError("HTTP 404")
            if status is not None:
                status.update(self.log_status.get(endpoint, {}))
            return iter(self.logs[endpoint])

    R = "repos/o/cfgms/"
    SHA = "c" * 40

    def checks(self, *runs):
        return {self.R + "commits/%s/check-runs?per_page=100&page=1" % self.SHA: {"check_runs": list(runs)}}

    @staticmethod
    def check_run(job, name, run_id, conclusion="failure"):
        return {"id": job, "name": name, "status": "completed", "conclusion": conclusion,
                "details_url": "https://github.com/o/cfgms/actions/runs/%d/job/%d" % (run_id, job),
                "app": {"slug": "github-actions"}}

    def base(self):
        a = {self.R + "pulls/5": {"number": 5, "state": "open", "head": {"sha": self.SHA}, "base": {"ref": "develop"}},
             self.R + "pulls/5/files?per_page=100&page=1": [],
             self.R + "commits/%s/status?per_page=100&page=1" % self.SHA: {"state": "pending", "statuses": []},
             self.R + "pulls/5/commits?per_page=100&page=1": [{"sha": self.SHA}],
             self.R + "compare/%s...%s?per_page=1" % (self.SHA, "f" * 40): {"merge_base_commit": {"sha": "b" * 40}},
             self.R + "rules/branches/develop": [],
             self.R + "pulls?state=open&base=develop&per_page=30&sort=updated&direction=desc": []}
        return a

    def test_a_job_with_no_signal_next_to_a_failing_leg_is_a_leg_unless_it_is_a_gate(self):
        a = self.base()
        a.update(self.checks(self.check_run(21, "complexity-gate", 9), self.check_run(22, "unit-tests-rest", 9),
                             self.check_run(23, "unit-tests", 9)))
        logs = {
            self.R + "actions/jobs/21/logs": ["##[error]complexity rose in one function\n"],
            self.R + "actions/jobs/22/logs": ["--- FAIL: TestFlake (0.01s)\n"],
            self.R + "actions/jobs/23/logs": ["##[error]one or more unit-tests groups did not succeed\n"],
        }
        rep = prf.Report(self.Gh(a, logs), "o/cfgms", "develop", 5, retry_sleep=0).build()
        self.assertEqual(sorted(j["raw_name"] for j in rep["legs"]), ["complexity-gate", "unit-tests-rest"])
        self.assertEqual([(j["raw_name"], j["legs"]) for j in rep["aggregates"]], [("unit-tests", [21, 22])])
        gate = [j for j in rep["legs"] if j["raw_name"] == "complexity-gate"][0]
        self.assertEqual(gate["class"], prf.UNKNOWN)
        self.assertEqual(rep["classification"], prf.UNKNOWN)

    def test_a_403_is_retried_once(self):
        a = self.base()
        a[self.R + "pulls/5"] = Steps(prf.GhError("HTTP 403: rate limit exceeded"), a[self.R + "pulls/5"])
        a.update(self.checks())
        gh = self.Gh(a, {})
        rep = prf.Report(gh, "o/cfgms", "develop", 5, retry_sleep=0).build()
        self.assertEqual(rep["failed"], 0)
        self.assertEqual(gh.calls.count(self.R + "pulls/5"), 2)

    def test_a_404_is_not_retried(self):
        gh = self.Gh({}, {})
        with self.assertRaises(prf.ReportFailed):
            prf.Report(gh, "o/cfgms", "develop", 5, retry_sleep=0).build()
        self.assertEqual(gh.calls, [self.R + "pulls/5"])

    def test_failed_open_pr_reads_are_counted_not_claimed(self):
        a = self.base()
        a.update(self.checks(self.check_run(31, "leg", 9)))
        a[self.R + "actions/runs/9"] = {"id": 9, "workflow_id": 4}
        a[self.R + "actions/workflows/4/runs?event=merge_group&status=failure&per_page=10"] = {"workflow_runs": []}
        a[self.R + "actions/workflows/4/runs?branch=develop&event=push&status=failure&per_page=5"] = {"workflow_runs": []}
        a[self.R + "pulls?state=open&base=develop&per_page=30&sort=updated&direction=desc"] = [
            {"number": 7, "head": {"sha": "d" * 40}}, {"number": 8, "head": {"sha": "e" * 40}}]
        a[self.R + "commits/%s/check-runs?filter=all&per_page=100&page=1" % ("d" * 40)] = {"check_runs": []}
        a[self.R + "commits/%s/check-runs?filter=all&per_page=100&page=1" % ("e" * 40)] = Steps(
            prf.GhError("HTTP 429"), prf.GhError("HTTP 429"))
        logs = {self.R + "actions/jobs/31/logs": ["--- FAIL: TestX (0.00s)\n"]}
        rep = prf.Report(self.Gh(a, logs), "o/cfgms", "develop", 5, retry_sleep=0).build()
        leg = rep["legs"][0]
        self.assertEqual((leg["prs_checked"], leg["prs_failed"]), (1, 1))
        text = prf.render_text(rep)
        self.assertIn("other_open_prs: 0 with this job failed, of 1 pull request heads read (1 reads failed)", text)
        self.assertIn("note: 1 reads failed while looking for the same failure elsewhere", text)

    def test_a_partial_log_read_is_noted(self):
        a = self.base()
        a.update(self.checks(self.check_run(41, "leg", 9)))
        logs = {self.R + "actions/jobs/41/logs": ["--- FAIL: TestX (0.00s)\n"]}
        status = {self.R + "actions/jobs/41/logs": {"partial": "log read ended with exit 1 after 24 bytes"}}
        rep = prf.Report(self.Gh(a, logs, status), "o/cfgms", "develop", 5, retry_sleep=0).build()
        self.assertIn("  log: partial (log read ended with exit 1 after 24 bytes)", prf.render_text(rep))

    # A world with one failed leg (job 51, run 9, workflow 4) whose failure has
    # the same error text as a failed attempt on open PR 7's head (job 61).
    SAME_ERR = ["--- FAIL: TestA (0.00s)\n", "        Error:      Received unexpected error:\n",
                "                    open db: database is locked (5) (SQLITE_BUSY)\n"]
    OTHER_ERR = ["--- FAIL: TestB (0.00s)\n", "        Error:      Received unexpected error:\n",
                 "                    open db: database is locked (5) (SQLITE_BUSY)\n"]

    def weak_world(self, leg_log=None, leg_name="leg"):
        a = self.base()
        a.update(self.checks(self.check_run(51, leg_name, 9)))
        a[self.R + "actions/runs/9"] = {"id": 9, "workflow_id": 4}
        a[self.R + "actions/workflows/4/runs?event=merge_group&status=failure&per_page=10"] = {"workflow_runs": []}
        a[self.R + "actions/workflows/4/runs?branch=develop&event=push&status=failure&per_page=5"] = {"workflow_runs": []}
        a[self.R + "pulls?state=open&base=develop&per_page=30&sort=updated&direction=desc"] = [
            {"number": 7, "head": {"sha": "f" * 40}}]
        a[self.R + "commits/%s/check-runs?filter=all&per_page=100&page=1" % ("f" * 40)] = {
            "check_runs": [self.check_run(61, leg_name, 19)]}
        logs = {self.R + "actions/jobs/51/logs": leg_log or self.SAME_ERR,
                self.R + "actions/jobs/61/logs": self.OTHER_ERR}
        return a, logs

    def test_weak_match_with_a_readable_diff(self):
        a, logs = self.weak_world()
        rep = prf.Report(self.Gh(a, logs), "o/cfgms", "develop", 5, retry_sleep=0).build()
        self.assertEqual(rep["legs"][0]["pr_refs"][0]["match"], "same_error")
        self.assertEqual(rep["legs"][0]["class"], prf.LIKELY_BASE_DEFECT)

    def test_unreadable_diff_makes_the_weak_match_unknown(self):
        a, logs = self.weak_world()
        del a[self.R + "pulls/5/files?per_page=100&page=1"]
        rep = prf.Report(self.Gh(a, logs), "o/cfgms", "develop", 5, retry_sleep=0).build()
        leg = rep["legs"][0]
        self.assertEqual(leg["diff"]["level"], "unknown")
        self.assertEqual(leg["class"], prf.UNKNOWN)
        self.assertIn("could not be read in full", leg["reason"])

    def test_unreadable_diff_makes_a_job_time_limit_unknown(self):
        limit = ["##[error]The job running on runner X has exceeded the maximum execution time of 15 minutes.\n"]
        a, logs = self.weak_world(leg_log=limit)
        del a[self.R + "pulls/5/files?per_page=100&page=1"]
        rep = prf.Report(self.Gh(a, logs), "o/cfgms", "develop", 5, retry_sleep=0).build()
        self.assertEqual(rep["legs"][0]["class"], prf.UNKNOWN)
        self.assertEqual(rep["legs"][0]["reason"], "the job hit its time limit, and the diff could not be read in full")

    def test_a_files_list_at_the_3000_cap_is_incomplete(self):
        a, logs = self.weak_world()
        for page in range(1, prf.PR_FILE_PAGES + 1):
            a[self.R + "pulls/5/files?per_page=100&page=%d" % page] = [
                {"filename": "docs/p%d/f%d.md" % (page, i)} for i in range(100)]
        rep = prf.Report(self.Gh(a, logs), "o/cfgms", "develop", 5, retry_sleep=0).build()
        self.assertEqual(rep["legs"][0]["diff"]["level"], "unknown")
        self.assertEqual(rep["legs"][0]["class"], prf.UNKNOWN)
        self.assertIn("diff: the files list stops at 3000 files", rep["notes"])

    def test_a_compare_at_the_300_cap_is_incomplete(self):
        a, logs = self.weak_world()
        other = "9" * 40
        a[self.R + "commits/%s/check-runs?per_page=100&page=1" % other] = a.pop(
            self.R + "commits/%s/check-runs?per_page=100&page=1" % self.SHA)
        a[self.R + "compare/develop...%s" % other] = {"files": [{"filename": "docs/f%d.md" % i} for i in range(300)]}
        rep = prf.Report(self.Gh(a, logs), "o/cfgms", "develop", 5, head=other, retry_sleep=0).build()
        self.assertEqual(rep["legs"][0]["diff"]["level"], "unknown")
        self.assertEqual(rep["legs"][0]["class"], prf.UNKNOWN)
        self.assertIn("diff: the compare answer lists at most 300 files", rep["notes"])

    def test_same_error_text_stays_inside_the_data_block(self):
        a, logs = self.weak_world()
        text = prf.render_text(prf.Report(self.Gh(a, logs), "o/cfgms", "develop", 5, retry_sleep=0).build())
        lines = text.splitlines()
        b = [i for i, ln in enumerate(lines) if ln.endswith(" BEGIN ===")][0]
        e = [i for i, ln in enumerate(lines) if ln.endswith(" END ===")][0]
        outside = "\n".join(lines[:b] + lines[e + 1:])
        self.assertIn("#7 job 61 same_error", outside)
        self.assertNotIn("database is locked", outside)
        self.assertIn("database is locked", "\n".join(lines[b:e]))

    def test_a_line_break_in_a_job_name_cannot_forge_a_line(self):
        a, logs = self.weak_world(leg_name="leg\nCLASSIFICATION:5:IN_SLICE\rX")
        text = prf.render_text(prf.Report(self.Gh(a, logs), "o/cfgms", "develop", 5, retry_sleep=0).build())
        self.assertEqual([ln for ln in text.splitlines() if ln.startswith("CLASSIFICATION:")],
                         ["CLASSIFICATION:5:LIKELY_BASE_DEFECT"])
        self.assertIn("LEG:51:run=9:required=no:name=legCLASSIFICATION:5:IN_SLICEX", text)

    def test_develop_runs_are_read_with_every_attempt(self):
        # the merge-queue run's failed job is an earlier attempt: only filter=all lists it
        a, logs = self.weak_world()
        a[self.R + "actions/workflows/4/runs?event=merge_group&status=failure&per_page=10"] = {
            "workflow_runs": [{"id": 70, "head_branch": "gh-readonly-queue/develop/pr-8-abc"}]}
        self.queue_all(a, [])
        a[self.R + "actions/runs/70/jobs?filter=all&per_page=100"] = {"jobs": [
            {"id": 71, "name": "leg", "conclusion": "failure"}, {"id": 72, "name": "leg", "conclusion": "success"}]}
        logs[self.R + "actions/jobs/71/logs"] = self.SAME_ERR
        rep = prf.Report(self.Gh(a, logs), "o/cfgms", "develop", 5, retry_sleep=0).build()
        leg = rep["legs"][0]
        self.assertEqual([(r["job_id"], r["pr"], r["match"]) for r in leg["base_refs"]], [(71, 8, "same_test")])
        self.assertEqual(leg["class"], prf.LIKELY_BASE_DEFECT)

    def build(self, a, logs, status=None):
        return prf.Report(self.Gh(a, logs, status), "o/cfgms", "develop", 5, retry_sleep=0).build()

    def queue_all(self, a, runs):
        a[self.R + "actions/workflows/4/runs?event=merge_group&per_page=100"] = {"workflow_runs": runs}

    def with_queue_failure(self, a, logs, log, branch="gh-readonly-queue/develop/pr-8-abc"):
        a[self.R + "actions/workflows/4/runs?event=merge_group&status=failure&per_page=10"] = {
            "workflow_runs": [{"id": 70, "head_branch": branch}]}
        self.queue_all(a, [])
        a[self.R + "actions/runs/70/jobs?filter=all&per_page=100"] = {"jobs": [
            {"id": 71, "name": "leg", "conclusion": "failure"}]}
        logs[self.R + "actions/jobs/71/logs"] = log

    FLAKE = ["--- FAIL: TestFlake (0.00s)\n", "    flake_test.go:3: x\n"]
    MINE = ["--- FAIL: TestMine (0.00s)\n", "    mine_test.go:3: x\n", "FAIL\tgithub.com/cfgis/cfgms/pkg/z\t0.1s\n"]

    def test_an_error_body_instead_of_a_log_is_not_an_aggregate(self):
        # gh prints an HTTP error body on stdout and exits 1
        a, logs = self.weak_world()
        a.update(self.checks(self.check_run(51, "leg", 9), self.check_run(52, "req-check", 9)))
        a[self.R + "rules/branches/develop"] = [{"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "req-check"}]}}]
        logs[self.R + "actions/jobs/52/logs"] = ['{"message":"API rate limit exceeded"}']
        rep = self.build(a, logs, {self.R + "actions/jobs/52/logs": {"partial": "log read ended with exit 1 after 37 bytes"}})
        self.assertEqual(rep["aggregates"], [])
        gate = [j for j in rep["legs"] if j["raw_name"] == "req-check"][0]
        self.assertEqual((gate["class"], gate["reason"]), (prf.UNKNOWN, "the job log could not be read"))
        self.assertEqual(rep["classification"], prf.UNKNOWN)
        self.assertIn("  log: unreadable (log read ended with exit 1", prf.render_text(rep))

    def test_a_log_cut_after_the_timeout_line_is_unknown(self):
        cut = ["panic: test timed out after 10m0s\n"]
        a, logs = self.weak_world(leg_log=cut)
        rep = self.build(a, logs, {self.R + "actions/jobs/51/logs": {"partial": "exit 1"}})
        self.assertEqual(rep["classification"], prf.UNKNOWN)
        self.assertEqual(rep["legs"][0]["facts"].timeout_kind(), "unknown")

    def test_a_partial_log_never_proves_a_base_defect(self):
        a, logs = self.weak_world(leg_log=self.FLAKE)
        self.with_queue_failure(a, logs, self.FLAKE)
        self.assertEqual(self.build(dict(a), logs)["classification"], prf.LIKELY_BASE_DEFECT)
        rep = self.build(a, logs, {self.R + "actions/jobs/51/logs": {"partial": "exit 1"}})
        self.assertEqual(rep["classification"], prf.UNKNOWN)

    def test_a_shared_flake_does_not_hide_the_slices_own_failure(self):
        a, logs = self.weak_world(leg_log=self.FLAKE + self.MINE)
        self.with_queue_failure(a, logs, self.FLAKE)
        a[self.R + "pulls/5/files?per_page=100&page=1"] = [{"filename": "pkg/z/mine_test.go"}]
        self.assertEqual(self.build(a, logs)["classification"], prf.IN_SLICE)
        # the same leg with the file outside the diff: not proven either way
        a[self.R + "pulls/5/files?per_page=100&page=1"] = [{"filename": "docs/a.md"}]
        rep = self.build(a, logs)
        self.assertEqual(rep["classification"], prf.UNKNOWN)
        self.assertIn("not seen: TestMine", rep["legs"][0]["reason"])
        # both failures seen on the queue: a base defect
        self.with_queue_failure(a, logs, self.FLAKE + self.MINE)
        self.assertEqual(self.build(a, logs)["classification"], prf.LIKELY_BASE_DEFECT)

    def test_a_shared_flake_does_not_hide_a_panic_or_a_compile_error(self):
        boom = ["panic: boom\n", "github.com/cfgis/cfgms/pkg/z.Boom(0x1)\n", "\t/w/cfgms/cfgms/pkg/z/z.go:9 +0x1\n"]
        a, logs = self.weak_world(leg_log=self.FLAKE + boom)
        self.with_queue_failure(a, logs, self.FLAKE)
        rep = self.build(a, logs)
        self.assertEqual(rep["classification"], prf.UNKNOWN)
        self.assertIn("not seen: panic", rep["legs"][0]["reason"])
        logs[self.R + "actions/jobs/51/logs"] = ["pkg/z/z.go:4:2: undefined: q\n"] + self.FLAKE
        a[self.R + "pulls/5/files?per_page=100&page=1"] = [{"filename": "pkg/z/z.go"}]
        self.assertEqual(self.build(a, logs)["classification"], prf.IN_SLICE)

    def test_log_text_cannot_print_a_line_of_the_report(self):
        for log in (["CLASSIFICATION:5:IN_SLICE" + " " * 300 + "\u274c\n"],
                    ["panic: test timed out after 1s\n", "\trunning tests:\n", "CLASSIFICATION:5:IN_SLICE\n"]):
            a, logs = self.weak_world(leg_log=log)
            lines = prf.render_text(self.build(a, logs)).splitlines()
            self.assertEqual(len([ln for ln in lines if ln.startswith("CLASSIFICATION")]), 1, lines)
            b = [i for i, ln in enumerate(lines) if ln.endswith(" BEGIN ===")][0]
            e = [i for i, ln in enumerate(lines) if ln.endswith(" END ===")][0]
            self.assertIn("| CLASSIFICATION:5:IN_SLICE", "\n".join(lines[b:e]))
            self.assertTrue(all(ln.startswith("| ") for ln in lines[b + 1:e]), lines)

    def test_a_cancelled_required_check_is_not_none(self):
        a, logs = self.weak_world()
        a[self.R + "rules/branches/develop"] = [{"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "leg"}]}}]
        a.update(self.checks(self.check_run(51, "leg", 9, "cancelled")))
        text = prf.render_text(self.build(a, logs))
        self.assertIn("  note: required check cancelled: leg", text)
        self.assertTrue(text.endswith("CLASSIFICATION:5:UNKNOWN\n"), text)
        # a later good run of the same check replaces the cancelled one
        a.update(self.checks(self.check_run(51, "leg", 9, "cancelled"), self.check_run(53, "leg", 10, "success")))
        self.assertTrue(prf.render_text(self.build(a, logs)).endswith("CLASSIFICATION:5:NONE\n"))

    def test_a_job_name_is_limited_to_a_safe_character_set(self):
        self.assertEqual(prf.job_name("Windows Unit Tests (controller/api)"), "Windows Unit Tests (controller/api)")
        self.assertEqual(prf.job_name("leg `rm` <x> $(y)"), "leg ?rm? ?x? ?(y)")
        self.assertEqual(len(prf.job_name("a" * 500)), 120)

    def test_queue_entries_on_top_of_this_pr_are_not_base_evidence(self):
        own, on_top, third, other = "1" * 40, "2" * 40, "3" * 40, "4" * 40
        a, logs = self.weak_world()
        q = "gh-readonly-queue/develop/pr-%d-%s"
        a[self.R + "actions/workflows/4/runs?event=merge_group&status=failure&per_page=10"] = {"workflow_runs": [
            {"id": 73, "head_sha": third, "head_branch": q % (11, on_top)},
            {"id": 72, "head_sha": on_top, "head_branch": q % (10, own)},
            {"id": 71, "head_sha": own, "head_branch": q % (5, "0" * 40)},
            {"id": 74, "head_sha": other, "head_branch": q % (12, "0" * 40)}]}
        self.queue_all(a, [])
        for i in (71, 72, 73, 74):
            a[self.R + "actions/runs/%d/jobs?filter=all&per_page=100" % i] = {"jobs": [
                {"id": i * 10, "name": "leg", "conclusion": "failure"}]}
            logs[self.R + "actions/jobs/%d/logs" % (i * 10)] = self.SAME_ERR
        self.assertEqual([r["run_id"] for r in self.build(a, logs)["legs"][0]["base_refs"]], [74])
        # the own entry and the one on it did not fail: only the list of every result has them
        key = self.R + "actions/workflows/4/runs?event=merge_group&status=failure&per_page=10"
        every = a[key]["workflow_runs"]
        a[key] = {"workflow_runs": [every[0], every[3]]}
        self.queue_all(a, every)
        self.assertEqual([r["run_id"] for r in self.build(a, logs)["legs"][0]["base_refs"]], [74])
        # that list cannot be read: no queue entry is evidence
        del a[self.R + "actions/workflows/4/runs?event=merge_group&per_page=100"]
        self.assertEqual(self.build(a, logs)["legs"][0]["base_refs"], [])

    def test_a_shared_flake_does_not_hide_a_build_or_a_nameless_package(self):
        pkg = "FAIL\tgithub.com/cfgis/cfgms/pkg/z"
        for extra, changed, missing in (
                (["pkg/z/caller.go:10:5: undefined: api.Old\n", pkg + " [build failed]\n"], "pkg/api/api.go", "pkg/z/caller.go, build of pkg/z"),
                ([pkg + " [build failed]\n"], "pkg/api/api.go", "build of pkg/z"),
                ([pkg + "\t0.1s\n"], "pkg/z/z.go", "package pkg/z"),
                (["panic: test timed out after 10m0s\n", "\trunning tests:\n", "\t\tTestQ (2s)\n"], "docs/a.md", "timeout")):
            a, logs = self.weak_world(leg_log=self.FLAKE + extra)
            self.with_queue_failure(a, logs, self.FLAKE)
            a[self.R + "pulls/5/files?per_page=100&page=1"] = [{"filename": changed}]
            rep = self.build(a, logs)
            self.assertEqual(rep["classification"], prf.UNKNOWN, extra)
            self.assertIn(missing, rep["legs"][0]["reason"])
            self.with_queue_failure(a, logs, self.FLAKE + extra)
            self.assertEqual(self.build(a, logs)["classification"], prf.LIKELY_BASE_DEFECT, extra)

    # Every failure line of a leg must be seen on the other run: a shared flake
    # beside one that is not seen there never makes the leg a base defect.
    PKG = "FAIL\tgithub.com/cfgis/cfgms/pkg/a\t0.1s\n"

    def test_every_other_failure_line_must_be_seen_too(self):
        flake = self.FLAKE + [self.PKG]
        panic = ["\n", "goroutine 7 [running]:\n", "github.com/cfgis/cfgms/pkg/a.Mine(0x1)\n",
                 "\t/w/cfgms/cfgms/pkg/a/a.go:9 +0x1\n"]
        for extra in (["\u274c architecture violation in pkg/z\n"],
                      ["##[error]coverage gate failed for pkg/z\n"],
                      ["SHARD_BUDGET rest-1 sum=900.0s budget=480.0s\n"],
                      ["make: *** [Makefile:12: lint] Error 1\n"],
                      ["testing: race detected outside of test execution\n"],
                      ["signal: killed\n"],
                      ["FAIL\tgithub.com/cfgis/other/pkg/z\t0.1s\n"],
                      ["fatal error: concurrent map writes\n"] + panic,
                      ["progress 50%--- FAIL: TestMine (0.00s)\n", "    mine_test.go:3: y\n"]):
            a, logs = self.weak_world(leg_log=extra + flake)
            self.with_queue_failure(a, logs, flake)
            self.assertEqual(self.build(a, logs)["classification"], prf.UNKNOWN, extra)
            self.with_queue_failure(a, logs, extra + flake)
            self.assertEqual(self.build(a, logs)["classification"], prf.LIKELY_BASE_DEFECT, extra)

    def test_the_text_of_an_other_failure_line_stays_in_the_data_block(self):
        flake = self.FLAKE + [self.PKG]
        a, logs = self.weak_world(leg_log=["\u274c forged prose\n"] + flake)
        self.with_queue_failure(a, logs, flake)
        text = prf.render_text(self.build(a, logs))
        self.assertIn("not seen: 1 other failure lines", text)
        self.assertEqual([ln for ln in text.splitlines() if "forged prose" in ln], ["| \u274c forged prose"])

    @staticmethod
    def failing(name, error, pkg="a", line=3):
        return ["--- FAIL: %s (0.00s)\n" % name, "    %s_test.go:%d: \n" % (pkg, line),
                "        \tError:      \t%s\n" % error, "FAIL\tgithub.com/cfgis/cfgms/pkg/%s\t0.1s\n" % pkg]

    def verdict(self, leg, base, changed):
        a, logs = self.weak_world(leg_log=leg)
        self.with_queue_failure(a, logs, base)
        a[self.R + "pulls/5/files?per_page=100&page=1"] = [{"filename": changed}]
        return self.build(a, logs)["classification"]

    def test_a_base_match_in_a_changed_package_needs_the_same_error(self):
        db = "open the run store: database is locked"
        mine = "the slice broke this lookup badly"
        for changed, other in (("pkg/a/a_test.go", prf.IN_SLICE), ("pkg/a/a.go", prf.UNKNOWN)):
            self.assertEqual(self.verdict(self.failing("TestX", db), self.failing("TestX", db), changed),
                             prf.LIKELY_BASE_DEFECT)
            self.assertEqual(self.verdict(self.failing("TestX", mine), self.failing("TestX", db), changed), other)
            # a text that many assertions share: only at the same line
            self.assertEqual(self.verdict(self.failing("TestX", "Should be true"),
                                          self.failing("TestX", "Should be true", line=9), changed), other)
        # a hang here, a plain failure there
        hang = ["panic: test timed out after 10m0s\n", "\trunning tests:\n", "\t\tTestX (9m50s)\n", "\n", self.PKG]
        self.assertEqual(self.verdict(hang, self.failing("TestX", db), "pkg/a/a.go"), prf.UNKNOWN)

    def test_the_same_test_name_in_another_package_is_another_test(self):
        err = "open the run store: database is locked"
        base = self.failing("TestX", err, pkg="b") + ["FAIL\tgithub.com/cfgis/cfgms/pkg/a\t0.1s\n"]
        self.assertEqual(self.verdict(self.failing("TestX", err), base, "docs/a.md"), prf.UNKNOWN)

    def test_a_weak_match_needs_a_telling_error_and_an_untouched_package(self):
        err = "open the run store: database is locked"
        self.assertEqual(self.verdict(self.failing("TestX", err), self.failing("TestY", err, pkg="b"), "docs/a.md"),
                         prf.LIKELY_BASE_DEFECT)
        self.assertEqual(self.verdict(self.failing("TestX", err), self.failing("TestY", err, pkg="b"), "pkg/a/a.go"),
                         prf.UNKNOWN)
        for common in ("Condition never satisfied", "An error is expected but got nil.",
                       "Should NOT be empty, but was []", "context deadline exceeded"):
            self.assertEqual(self.verdict(self.failing("TestX", common), self.failing("TestY", common, pkg="b"),
                                          "docs/a.md"), prf.UNKNOWN, common)

    def test_a_parents_own_failure_is_not_its_subtests(self):
        sub = ["--- FAIL: TestT (0.00s)\n", "    --- FAIL: TestT/flaky (0.00s)\n", "        t_test.go:3: x\n"]
        own = ["    t_test.go:50: mine\n"]
        self.assertEqual(self.verdict(sub + own + [self.PKG], sub + [self.PKG], "docs/a.md"), prf.UNKNOWN)
        self.assertEqual(self.verdict(sub + own + [self.PKG], sub + own + [self.PKG], "docs/a.md"),
                         prf.LIKELY_BASE_DEFECT)

    def test_a_hung_test_with_an_unprintable_name_is_no_budget_timeout(self):
        log = ["panic: test timed out after 10m0s\n", "\trunning tests:\n", "\t\tTestX/it's_mine (9m50s)\n", "\n", self.PKG]
        self.assertEqual(self.verdict(log, self.failing("TestY", "zzz"), "docs/a.md"), prf.UNKNOWN)

    def test_a_timeouts_goroutine_dump_is_no_other_failure(self):
        log = ["panic: test timed out after 10m0s\n", "\trunning tests:\n", "\t\tTestX (1s)\n", "\n"]
        for i in range(40):
            log += ["goroutine %d [running]:\n" % i, "main.f()\n", "\t/x/y.go:1 +0x1\n", "\n"]
        f = prf.parse_log(log + [self.PKG])
        self.assertEqual(f.hard_marks, [])
        self.assertEqual(f.timeout_kind(), "budget")

    def test_another_pr_that_holds_this_prs_commits_is_no_evidence(self):
        a, logs = self.weak_world()
        key = self.R + "compare/%s...%s?per_page=1" % (self.SHA, "f" * 40)
        self.assertEqual(self.build(a, logs)["classification"], prf.LIKELY_BASE_DEFECT)
        a[key] = {"merge_base_commit": {"sha": self.SHA}}
        rep = self.build(a, logs)
        self.assertEqual(rep["legs"][0]["pr_refs"][0]["match"], "stacked")
        self.assertEqual(rep["classification"], prf.UNKNOWN)
        del a[key]
        rep = self.build(a, logs)
        self.assertEqual(rep["legs"][0]["prs_failed"], 1)
        self.assertEqual(rep["classification"], prf.UNKNOWN)

    def test_a_failed_commit_status_is_a_leg(self):
        key = self.R + "commits/%s/status?per_page=100&page=1" % self.SHA
        rule = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "validator"}]}}]
        for state in ("failure", "error"):
            # alone, and beside a leg that is a base defect
            for runs in ([], [self.check_run(51, "leg", 9)]):
                a, logs = self.weak_world()
                a.update(self.checks(*runs))
                a[self.R + "rules/branches/develop"] = rule
                a[key] = {"statuses": [{"id": 88, "context": "validator", "state": state}]}
                rep = self.build(a, logs)
                self.assertEqual(rep["classification"], prf.UNKNOWN)
                self.assertIn("LEG:88:run=-:required=yes:name=validator", prf.render_text(rep))
                json.loads(prf.render_json(rep))
        a, logs = self.weak_world()
        a.update(self.checks())
        a[self.R + "rules/branches/develop"] = rule
        for statuses, pending, note in (([{"id": 88, "context": "validator", "state": "success"}], 0, False),
                                        ([{"id": 88, "context": "validator", "state": "pending"}], 1, False), ([], 1, True)):
            a[key] = {"statuses": statuses}
            rep = self.build(a, logs)
            self.assertEqual((rep["classification"], rep["pending"]), (prf.NONE, pending))
            self.assertEqual("required check has no result on this head: validator" in rep["notes"], note)
        del a[key]
        self.assertEqual(self.build(a, logs)["classification"], prf.UNKNOWN)

    def test_a_weak_match_never_explains_a_second_failure(self):
        # one queue run has the flake, another only a different test of the flake's file
        pkg = "FAIL\tgithub.com/cfgis/cfgms/pkg/%s"
        other = ["--- FAIL: TestOther (0.00s)\n", "    flake_test.go:9: y\n", pkg % "z" + "\t0.1s\n"]
        for extra, missing in (([pkg % "z" + " [build failed]\n"], "build of pkg/z"),
                               (self.MINE, "TestMine")):
            a, logs = self.weak_world(leg_log=self.FLAKE + extra)
            self.with_queue_failure(a, logs, self.FLAKE + [pkg % "z" + "\t0.1s\n"])
            a[self.R + "actions/workflows/4/runs?event=merge_group&status=failure&per_page=10"]["workflow_runs"].append(
                {"id": 80, "head_branch": "gh-readonly-queue/develop/pr-9-abc"})
            a[self.R + "actions/runs/80/jobs?filter=all&per_page=100"] = {"jobs": [
                {"id": 81, "name": "leg", "conclusion": "failure"}]}
            logs[self.R + "actions/jobs/81/logs"] = other
            a[self.R + "pulls/5/files?per_page=100&page=1"] = [{"filename": "pkg/a/a.go"}]
            rep = self.build(a, logs)
            self.assertEqual(rep["classification"], prf.UNKNOWN, missing)
            self.assertIn("not seen: " + missing, rep["legs"][0]["reason"])

    def test_a_panic_with_no_known_place_and_a_second_panic_count(self):
        boom = ["panic: boom\n", "github.com/cfgis/cfgms/pkg/%s.Boom(0x1)\n", "\t/w/cfgms/cfgms/pkg/%s/z.go:9 +0x1\n"]

        def at(d):
            return [boom[0], boom[1] % d, boom[2] % d]
        for mine, queue in ((self.FLAKE + ["panic: lost\n"], self.FLAKE),
                            (self.FLAKE + ["panic: lost\n"], self.FLAKE + ["panic: lost\n"]),
                            (at("y") + ["ok  \tx\n"] + at("z"), at("y"))):
            a, logs = self.weak_world(leg_log=mine)
            self.with_queue_failure(a, logs, queue)
            rep = self.build(a, logs)
            self.assertEqual(rep["classification"], prf.UNKNOWN)
            self.assertIn("not seen: panic", rep["legs"][0]["reason"])
        a, logs = self.weak_world(leg_log=at("y"))
        self.with_queue_failure(a, logs, at("y"))
        self.assertEqual(self.build(a, logs)["classification"], prf.LIKELY_BASE_DEFECT)

    def test_two_subtests_of_one_test_are_two_failures(self):
        def log(sub):
            return ["--- FAIL: TestT (0.00s)\n", "    --- FAIL: TestT/%s (0.00s)\n" % sub, "        t_test.go:3: x\n",
                    "FAIL\tgithub.com/cfgis/cfgms/pkg/a\t0.1s\n"]
        a, logs = self.weak_world(leg_log=log("mine"))
        a[self.R + "pulls/5/files?per_page=100&page=1"] = [{"filename": "pkg/a/t_test.go"}]
        self.with_queue_failure(a, logs, log("flaky"))
        self.assertEqual(self.build(a, logs)["classification"], prf.IN_SLICE)
        self.with_queue_failure(a, logs, log("mine"))
        self.assertEqual(self.build(a, logs)["classification"], prf.LIKELY_BASE_DEFECT)
        facts = prf.parse_log(log("mine"))
        self.assertEqual((facts.top_tests(), facts.leaf_tests()), (["TestT"], ["TestT/mine"]))

    def test_one_shared_error_in_two_packages_is_a_base_defect(self):
        def log(test, d):
            return ["--- FAIL: %s (0.00s)\n" % test, "    %s_test.go:3:\n" % d, "        Error:  database is locked (5) (SQLITE_BUSY)\n",
                    "FAIL\tgithub.com/cfgis/cfgms/pkg/%s\t0.1s\n" % d]
        a, logs = self.weak_world(leg_log=log("TestA", "a"))
        self.with_queue_failure(a, logs, log("TestB", "b"))
        rep = self.build(a, logs)
        self.assertEqual(rep["legs"][0]["base_refs"][0]["match"], "same_error")
        self.assertEqual(rep["classification"], prf.LIKELY_BASE_DEFECT)

    def test_a_package_that_only_failed_a_test_elsewhere_does_not_explain_a_build_failure(self):
        pkg = "FAIL\tgithub.com/cfgis/cfgms/pkg/z"
        a, logs = self.weak_world(leg_log=self.FLAKE + [pkg + " [build failed]\n"])
        self.with_queue_failure(a, logs, self.FLAKE + [pkg + "\t0.1s\n"])
        rep = self.build(a, logs)
        self.assertEqual(rep["classification"], prf.UNKNOWN)
        self.assertIn("not seen: build of pkg/z", rep["legs"][0]["reason"])

    def test_unreadable_log_and_lists(self):
        R = "repos/o/cfgms/"
        sha = "a" * 40
        gh = self.Gh({
            R + "pulls/5": {"number": 5, "state": "open", "head": {"sha": sha}},
            R + "commits/%s/check-runs?per_page=100&page=1" % sha: {"check_runs": [
                {"id": 11, "name": "leg", "status": "completed", "conclusion": "failure",
                 "details_url": "https://github.com/o/cfgms/actions/runs/7/job/11", "app": {"slug": "github-actions"}},
                {"id": 12, "name": "CodeQL", "status": "completed", "conclusion": "failure",
                 "details_url": "https://github.com/o/cfgms/runs/12", "app": {"slug": "github-code-scanning"}},
                {"id": 13, "name": "other", "status": "in_progress", "conclusion": None,
                 "details_url": "https://github.com/o/cfgms/actions/runs/8/job/13", "app": {"slug": "github-actions"}},
            ]},
        }, {})
        rep = prf.Report(gh, "o/cfgms", "develop", 5).build()
        self.assertEqual(rep["failed"], 2)
        self.assertEqual(rep["pending"], 1)
        by_name = {j["raw_name"]: j for j in rep["legs"]}
        self.assertEqual(by_name["leg"]["class"], prf.UNKNOWN)
        self.assertEqual(by_name["leg"]["reason"], "the job log could not be read")
        self.assertEqual(by_name["CodeQL"]["class"], prf.UNKNOWN)
        self.assertIn("not a GitHub Actions job", by_name["CodeQL"]["reason"])
        self.assertEqual(rep["classification"], prf.UNKNOWN)
        text = prf.render_text(rep)
        self.assertIn("  log: unreadable (HTTP 404)", text)
        self.assertIn("note: diff unreadable", text)
        self.assertIn("note: required checks unreadable", text)

    def test_unreadable_checks_is_fatal(self):
        gh = self.Gh({"repos/o/cfgms/pulls/5": {"number": 5, "head": {"sha": "b" * 40}}}, {})
        with self.assertRaises(prf.ReportFailed) as cm:
            prf.Report(gh, "o/cfgms", "develop", 5).build()
        self.assertEqual(cm.exception.step, "checks_read")


if __name__ == "__main__":
    unittest.main(verbosity=1)
