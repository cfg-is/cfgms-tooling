#!/usr/bin/env python3
"""
Tests: slice-check (devcontainer/fsm/slice-check) and the stamp rule of
slice-submit.

The workspace is a small git repository whose Makefile has the targets of the
checks; `go` and `golangci-lint` are fakes on PATH that log what they were
called with and fail when a marker file says so. Each test fails when its rule
is undone:

  * all checks run, none stops at the first failure, a failing check prints its
    findings, and a clean run prints a few lines;
  * a Makefile without a target skips that check with a line;
  * a second call for the same tree is remembered (no check runs again);
  * the stamp is for one tree: an untracked file changes the id, an ignored
    file does not, and slice-submit sends NO request without a stamp (exit 2);
  * --unchecked is the way out (reason sent in request.json);
  * a docs-only slice skips the Go checks;
  * the id of slice-check and the id of slice-submit are the same;
  * the git index of the workspace is not changed;
  * the time budget ends a call with exit 3, and the next call goes on;
  * timing-tests: the added lines of a _test.go file that wait on real time with a
    short limit (a poll, a wait that fails the test, a wall-clock bound) are
    findings; comments, strings, moved lines, a limit of 30s or more, a limit that
    cannot be read and a line with `//timing:justified -- <reason>` are not.
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

FSM = Path(__file__).resolve().parents[2] / "devcontainer" / "fsm"
CHECK = FSM / "slice-check"
SUBMIT = FSM / "slice-submit"
GIT = shutil.which("git")

MAKEFILE = """\
%(targets)s
"""

FAKE_GO = r"""#!/bin/bash
# fake go: `go list` names packages; `go vet` logs and fails on a marker
echo "go $GOOS $*" >> "$FAKE_LOG"
echo "arch $1 $GOOS $GOARCH" >> "$FAKE_LOG"
case "$1" in
  list)
    [ -e "$FAKE_DIR/slow-list" ] && sleep 30
    if [ -e "$FAKE_DIR/fail-list" ]; then
      if [ -s "$FAKE_DIR/fail-list" ]; then cat "$FAKE_DIR/fail-list" >&2
      else echo "go: example.com/x@v1.0.0: Get \"https://proxy/x\": dial tcp: lookup proxy: no such host" >&2; fi
      exit 1
    fi
    last="${@: -1}"
    fmt=imp
    for a in "$@"; do case "$a" in *.Dir*) fmt=dir;; esac; done
    if [ "$last" = "./..." ]; then
      printf 'x/pkg/a\nx/pkg/b x/pkg/a\nx/pkg/c x/pkg/b\n'
      if [ -e "$FAKE_DIR/many-deps" ]; then for n in $(seq 1 45); do printf 'x/pkg/d%s x/pkg/a\n' $n; done; fi
    else
      for d in "$@"; do case "$d" in ./*|.)
        if [ $fmt = dir ]; then printf '%s/%s\n' "$PWD" "${d#./}"; else printf 'x/%s\n' "${d#./}"; fi;;
      esac; done
    fi ;;
  vet)
    [ -e "$FAKE_DIR/kill-vet" ] && kill -9 $$
    marker="$FAKE_DIR/fail-vet-$GOOS"
    if [ -e "$marker" ]; then echo "pkg/a/a.go:3:1: undefined: foo (GOOS=$GOOS)"; exit 1; fi ;;
esac
exit 0
"""

FAKE_LINT = r"""#!/bin/bash
echo "golangci-lint $GOOS $*" >> "$FAKE_LOG"
case "$1" in config) exit 0;; --version) echo "golangci-lint has version ${FAKE_LINT_VERSION:-2.16.0} built with go1.27"; exit 0;; esac
if [ -e "$FAKE_DIR/fail-lint" ]; then echo "pkg/a/a.go:9:2: ineffectual assignment (ineffassign)"; exit 1; fi
exit 0
"""

ALL_TARGETS = ("check-gosec-load-length", "complexity-check", "duplication-check",
               "lint-log-injection", "check-license-headers", "check-architecture")


def load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    exec(compile(path.read_text(), str(path), "exec"), mod.__dict__)
    return mod


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="slice-check-test-"))
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.fake / "log"
        self.log.write_text("")
        self.state = self.tmp / "state"
        self.out = self.tmp / "out"
        self.ctx = self.tmp / "ctx"
        for name, body in (("go", FAKE_GO), ("golangci-lint", FAKE_LINT)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.tmp), "FAKE_LOG": str(self.log),
            "FAKE_DIR": str(self.fake), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
            "CFGMS_FSM_WORKSPACE": str(self.ws), "CFGMS_SLICE_CHECK_DIR": str(self.state),
            "CFGMS_FSM_OUT": str(self.out), "CFGMS_FSM_CONTEXT": str(self.ctx),
        }
        self.git("init", "-q", "-b", "main")
        self.write_makefile(ALL_TARGETS)
        self.write("README.md", "base\n")
        self.write(".gitignore", "ignored/\n")
        self.git("add", "Makefile", "README.md", ".gitignore")
        self.git("commit", "-q", "-m", "base")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args):
        return subprocess.run([GIT, "-C", str(self.ws), *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def write(self, rel, text):
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def write_makefile(self, targets, failing=None):
        """Each target logs its name and prints a line; `failing` maps a target
        to the text it prints before it exits 1."""
        failing = failing or {}
        lines = []
        for t in targets:
            lines.append(f"{t}:")
            lines.append(f"\t@echo 'make {t}' >> '{self.log}'")
            if t in failing:
                texts = failing[t] if isinstance(failing[t], list) else [failing[t]]
                shown = "; ".join(f"printf '%s\\n' {json.dumps(x)}" for x in texts)
                lines.append(f"\t@{shown}; exit 1")
            else:
                lines.append(f"\t@echo 'ok {t}'")
        self.write("Makefile", "\n".join(lines) + "\n")

    def go_change(self):
        self.write("pkg/a/a.go", "package a\n")

    def run_check(self, *args, extra_env=None):
        env = dict(self.env, **(extra_env or {}))
        return subprocess.run([sys.executable, "-I", str(CHECK), *args], env=env,
                              capture_output=True, text=True, timeout=120)

    def calls(self):
        return self.log.read_text().splitlines()

    def stamps(self):
        d = self.state / "stamps"
        return sorted(p.name for p in d.iterdir()) if d.exists() else []

    def submit(self, *args, wait=1):
        return subprocess.run(
            [sys.executable, "-I", str(SUBMIT), "--slice", "1", "--claim", str(self.claim()),
             "--subject", "fsm: a thing", "--wait", str(wait), *args],
            env=self.env, capture_output=True, text=True, timeout=60)

    def claim(self):
        p = self.tmp / "claim.md"
        p.write_text("The slice delivers a thing.\n")
        return p

    def requests(self):
        d = self.out / "submit"
        return sorted(x.name for x in d.iterdir()) if d.exists() else []

    def submit_sends(self, *args):
        """True when slice-submit wrote a request (it is stopped once it did).
        Returns (sent, proc output)."""
        proc = subprocess.Popen(
            [sys.executable, "-I", str(SUBMIT), "--slice", "1", "--claim", str(self.claim()),
             "--subject", "fsm: a thing", "--wait", "60", *args], env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        end = time.time() + 15
        sent = False
        try:
            while time.time() < end:
                if self.requests():
                    sent = True
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
        finally:
            if proc.poll() is None:
                proc.terminate()
            out, err = proc.communicate(timeout=20)
        return sent, out + err, proc.returncode


class CheckRun(Case):
    def test_clean_run_runs_all_in_order_and_prints_a_few_lines(self):
        self.go_change()
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([c for c in self.calls() if c.startswith("make ")],
                         [f"make {t}" for t in ALL_TARGETS])
        self.assertLessEqual(len(r.stdout.splitlines()), 14, r.stdout)
        for name in ("gosec-load-length", "complexity", "duplication", "log-injection",
                     "license-headers", "architecture", "vet-windows", "vet-darwin", "lint"):
            self.assertRegex(r.stdout, rf"ok\s+{name} \d+s")
        self.assertEqual(len(self.stamps()), 1)
        self.assertIn("PASS", r.stdout)

    def test_vet_runs_for_both_systems_on_changed_packages_and_dependents(self):
        self.go_change()
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        vets = [c for c in self.calls() if c.startswith("go ") and " vet " in c]
        self.assertEqual(len(vets), 2, vets)
        win = [v for v in vets if v.startswith("go windows ")][0]
        dar = [v for v in vets if v.startswith("go darwin ")][0]
        for v in (win, dar):
            # changed package x/pkg/a, direct dependent x/pkg/b (x/pkg/c only of x/pkg/b)
            self.assertIn("x/pkg/a", v)
            self.assertIn("x/pkg/b", v)
            self.assertNotIn("x/pkg/c", v)

    def test_a_failing_check_does_not_stop_the_others_and_prints_its_findings(self):
        self.go_change()
        self.write_makefile(ALL_TARGETS, failing={
            "complexity-check": "pkg/a/a.go:10: function F complexity 31 exceeds 25"})
        (self.fake / "fail-vet-windows").write_text("")
        (self.fake / "fail-lint").write_text("")
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("pkg/a/a.go:10: function F complexity 31 exceeds 25", r.stdout)
        self.assertIn("undefined: foo (GOOS=windows)", r.stdout)
        self.assertIn("ineffectual assignment", r.stdout)
        self.assertRegex(r.stdout, r"FAIL complexity \d+s")
        # the checks after the first failure ran
        self.assertIn("make check-architecture", self.calls())
        self.assertRegex(r.stdout, r"ok\s+vet-darwin")
        self.assertEqual(self.stamps(), [])
        self.assertNotIn("ok complexity-check", r.stdout)   # the text of a passing check is not printed

    def test_a_missing_make_target_is_skipped_with_a_line(self):
        self.go_change()
        self.write_makefile([t for t in ALL_TARGETS if t != "duplication-check"])
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"skip duplication \d+s: the Makefile has no target duplication-check")
        self.assertEqual(len(self.stamps()), 1)

    def test_the_result_of_a_tree_is_remembered_and_force_runs_again(self):
        self.go_change()
        self.write_makefile(ALL_TARGETS, failing={"lint-log-injection": "pkg/a/a.go:1: bad log"})
        r1 = self.run_check()
        n = len(self.calls())
        r2 = self.run_check()
        self.assertEqual((r1.returncode, r2.returncode), (1, 1))
        self.assertEqual(len(self.calls()), n)                # nothing ran again
        self.assertIn("(remembered)", r2.stdout)
        self.assertIn("pkg/a/a.go:1: bad log", r2.stdout)    # the finding is shown again
        r3 = self.run_check("--force")
        self.assertGreater(len(self.calls()), n)
        self.assertEqual(r3.returncode, 1)

    def test_docs_only_slice_skips_the_go_checks(self):
        self.write("docs/x.md", "text\n")
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual([c for c in self.calls() if c.startswith("make ")],
                         ["make check-license-headers", "make check-architecture"])
        self.assertFalse([c for c in self.calls() if c.startswith(("go ", "golangci"))])
        self.assertRegex(r.stdout, r"skip complexity 0s: no Go change")
        self.assertEqual(len(self.stamps()), 1)

    def test_the_budget_ends_the_call_and_the_next_call_goes_on(self):
        self.go_change()
        r = self.run_check("--budget", "1")
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn("not run", r.stdout)
        self.assertEqual(self.stamps(), [])
        r2 = self.run_check()
        self.assertEqual(r2.returncode, 0, r2.stdout)
        self.assertEqual(len(self.stamps()), 1)

    def test_the_real_index_is_not_changed(self):
        self.go_change()
        before = (self.ws / ".git" / "index").read_bytes()
        self.run_check()
        self.assertEqual((self.ws / ".git" / "index").read_bytes(), before)
        self.assertEqual(self.git("status", "--porcelain").strip(), "?? pkg/")

    def test_the_checks_see_the_untracked_files_as_staged(self):
        """check-architecture reads `git diff --cached` through changed-files.sh:
        the checks run with a private index that holds the whole tree."""
        self.go_change()
        self.write_makefile(["check-architecture"])
        mk = (self.ws / "Makefile").read_text().replace(
            "@echo 'ok check-architecture'",
            "@git diff --cached --name-only >> '%s'" % self.log)
        (self.ws / "Makefile").write_text(mk)
        self.run_check()
        self.assertIn("pkg/a/a.go", self.calls())


class Repairs(Case):
    """The findings of the review of the first version."""

    def json_files(self, name):
        return list((self.state / "trees").glob(f"*/{name}.json"))

    def test_files_changed_while_the_checks_run_give_no_stamp(self):
        self.go_change()
        self.write_makefile(ALL_TARGETS)
        mk = (self.ws / "Makefile").read_text().replace(
            "@echo 'ok check-license-headers'", "@echo late > late.txt")
        (self.ws / "Makefile").write_text(mk)
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("changed while the checks ran", r.stdout)
        self.assertEqual(self.stamps(), [])

    def test_a_check_killed_at_its_time_is_not_remembered(self):
        self.go_change()
        self.write_makefile(ALL_TARGETS)
        mk = (self.ws / "Makefile").read_text().replace(
            "@echo 'ok complexity-check'", "@sleep 30")
        (self.ws / "Makefile").write_text(mk)
        fast = {"CFGMS_SLICE_CHECK_CAP_SECS": "2", "CFGMS_SLICE_CHECK_MIN_START_SECS": "1"}
        t0 = time.time()
        r = self.run_check(extra_env=fast)
        self.assertLess(time.time() - t0, 25)
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertEqual(self.json_files("complexity"), [])
        self.assertEqual(self.stamps(), [])
        self.write_makefile(ALL_TARGETS)
        r2 = self.run_check(extra_env=fast)
        self.assertEqual(r2.returncode, 0, r2.stdout)
        self.assertEqual(self.calls().count("make complexity-check"), 2)

    def test_the_go_list_calls_count_against_the_time(self):
        self.go_change()
        (self.fake / "slow-list").write_text("")
        t0 = time.time()
        r = self.run_check(extra_env={"CFGMS_SLICE_CHECK_CAP_SECS": "3",
                                      "CFGMS_SLICE_CHECK_MIN_START_SECS": "1"})
        self.assertLess(time.time() - t0, 25)
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertEqual(self.json_files("vet-windows"), [])

    def test_only_writes_no_stamp(self):
        self.go_change()
        r = self.run_check("--only", "complexity")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("No stamp", r.stdout)
        self.assertEqual(self.stamps(), [])
        self.assertEqual([c for c in self.calls() if c.startswith("make ")],
                         ["make complexity-check"])

    def test_a_kill_by_signal_is_not_remembered(self):
        self.go_change()
        (self.fake / "kill-vet").write_text("")
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("not a finding: the process was killed by signal 9", r.stdout)
        self.assertEqual(self.json_files("vet-windows"), [])
        (self.fake / "kill-vet").unlink()
        r2 = self.run_check()
        self.assertEqual(r2.returncode, 0, r2.stdout)

    def test_a_kill_or_a_network_error_in_the_log_is_not_remembered(self):
        self.go_change()
        self.write_makefile(ALL_TARGETS, failing={"complexity-check": "Killed",
                                                  "duplication-check": 'go: example.com/x@v1: Get "https://proxy/x": dial tcp: lookup proxy: no such host',
                                                  "lint-log-injection": "make: *** [Makefile:9: lint-log-injection] Error 137"})
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(r.stdout.count("not a finding"), 3, r.stdout)
        for n in ("complexity", "duplication", "log-injection"):
            self.assertEqual(self.json_files(n), [], n)
        self.write_makefile(ALL_TARGETS)
        self.assertEqual(self.run_check().returncode, 0)

    def test_go_list_that_cannot_run_is_not_remembered_and_not_a_pass(self):
        self.go_change()
        (self.fake / "fail-list").write_text("")
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertRegex(r.stdout, r"FAIL vet-windows")
        self.assertEqual(self.json_files("vet-windows"), [])
        self.assertEqual(self.stamps(), [])

    def test_a_remembered_failure_says_how_to_run_it_again(self):
        self.go_change()
        self.write_makefile(ALL_TARGETS, failing={"complexity-check": "pkg/a/a.go:1: too complex"})
        self.run_check()
        r = self.run_check()
        self.assertIn("remembered for these files; `slice-check --force` runs it again", r.stdout)

    def test_a_linter_of_another_version_is_not_checked_and_no_refusal(self):
        self.go_change()
        mk = (self.ws / "Makefile").read_text()
        (self.ws / "Makefile").write_text("GOLANGCI_LINT_VERSION ?= v9.9.9\n" + mk)
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"not checked: lint \(not checked: linter version: the Makefile "
                                   r"wants 9.9.9, found 2.16.0")
        self.assertFalse([c for c in self.calls() if c.startswith("golangci-lint run")])
        self.assertEqual(len(self.stamps()), 1)
        self.assertIn("not covered by slice-check: security-gosec", r.stdout)

    def test_the_linter_of_the_makefile_version_runs(self):
        self.go_change()
        mk = (self.ws / "Makefile").read_text()
        (self.ws / "Makefile").write_text("GOLANGCI_LINT_VERSION ?= v2.16.0\n" + mk)
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertTrue([c for c in self.calls() if c.startswith("golangci-lint ") and " run " in c])

    def test_lint_windows_runs_for_a_changed_package_with_a_windows_file(self):
        self.go_change()
        self.write("pkg/a/a_windows.go", "package a\n")
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        runs = [c for c in self.calls() if c.startswith("golangci-lint ") and " run " in c]
        self.assertEqual(len(runs), 2, runs)
        self.assertTrue(any(c.startswith("golangci-lint windows run") for c in runs), runs)
        (self.fake / "fail-lint").write_text("")
        r2 = self.run_check("--force")
        self.assertRegex(r2.stdout, r"FAIL lint-windows")

    def test_lint_windows_is_skipped_without_a_windows_file(self):
        self.go_change()
        r = self.run_check()
        self.assertRegex(r.stdout, r"skip lint-windows \d+s: no changed package has a _windows.go file")
        runs = [c for c in self.calls() if c.startswith("golangci-lint ") and " run " in c]
        self.assertEqual(len(runs), 1, runs)


class Cleanup(Case):
    def test_sigterm_ends_the_children_and_removes_the_work_folder(self):
        self.go_change()
        self.write_makefile(ALL_TARGETS)
        pidfile = self.fake / "child.pid"
        mk = (self.ws / "Makefile").read_text().replace(
            "@echo 'ok complexity-check'", f"@echo $$$$ > '{pidfile}'; sleep 60")
        (self.ws / "Makefile").write_text(mk)
        proc = subprocess.Popen([sys.executable, "-I", str(CHECK)], env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        end = time.time() + 20
        while time.time() < end and not pidfile.exists():
            time.sleep(0.05)
        self.assertTrue(pidfile.exists())
        child = int(pidfile.read_text().strip())
        proc.terminate()
        proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 128 + 15)
        gone = False
        for _ in range(60):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                gone = True
                break
            time.sleep(0.05)
        self.assertTrue(gone, "the child of the check is still running")
        self.assertEqual(list(self.state.glob("run-*")), [])

    def test_old_work_folders_are_removed_and_a_live_one_is_kept(self):
        self.go_change()
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.state.mkdir(parents=True)
        for name, pid in (("run-old", dead.pid), ("run-live", os.getpid()),
                          ("run-nopid", None), ("run-young", None)):
            d = self.state / name
            d.mkdir()
            if pid:
                (d / "pid").write_text(str(pid))
        hour = time.time() - 3600
        os.utime(self.state / "run-nopid", (hour, hour))     # no pid file and old
        self.assertEqual(self.run_check().returncode, 0)
        # run-young has no pid file yet and is younger than 10 minutes: alive
        self.assertEqual(sorted(p.name for p in self.state.glob("run-*")),
                         ["run-live", "run-young"])


class FindingsAreNotTransient(Case):
    """A line of source or of a finding that holds a word of a network error is
    a finding of the candidate, remembered and not 'not a finding'."""

    def fail_with(self, texts, target="complexity-check"):
        self.go_change()
        self.write_makefile(ALL_TARGETS, failing={target: texts})
        return self.run_check()

    def remembered(self, name="complexity"):
        return list((self.state / "trees").glob(f"*/{name}.json"))

    def test_a_lint_source_line_with_a_network_word_is_a_finding(self):
        r = self.fail_with(["pkg/a/a.go:5:2: error return is not checked (errcheck)",
                            '    return errors.New("connection refused")'])
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertNotIn("not a finding", r.stdout)
        self.assertTrue(self.remembered())

    def test_a_dial_call_with_a_comment_is_a_finding(self):
        r = self.fail_with(['    net.Dial("tcp", addr) // dial tcp to the controller'])
        self.assertNotIn("not a finding", r.stdout)
        self.assertTrue(self.remembered())

    def test_a_failed_test_name_with_a_timeout_is_a_finding(self):
        r = self.fail_with(["FAIL: TestX i/o timeout in handler"])
        self.assertNotIn("not a finding", r.stdout)
        self.assertTrue(self.remembered())

    def test_a_kill_line_next_to_a_finding_is_a_finding(self):
        r = self.fail_with(["pkg/a/a.go:3: complexity 40 exceeds 25", "Killed"])
        self.assertNotIn("not a finding", r.stdout)
        self.assertTrue(self.remembered())

    def test_a_word_killed_inside_a_test_name_is_a_finding(self):
        r = self.fail_with(["--- FAIL: TestWorkerKilled (0.00s)"])
        self.assertNotIn("not a finding", r.stdout)
        self.assertTrue(self.remembered())

    def test_a_missing_go_sum_entry_is_a_finding_and_is_named(self):
        r = self.fail_with(["pkg/a/a.go:3:2: missing go.sum entry for module providing package x"])
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("its go.mod or go.sum needs a change", r.stdout)
        self.assertNotIn("not a finding", r.stdout)
        self.assertTrue(self.remembered())

    def test_a_go_mod_that_needs_an_update_without_a_file_line_is_a_finding(self):
        r = self.fail_with(["go: updates to go.mod needed; to update it:", "\tgo mod tidy"])
        self.assertIn("its go.mod or go.sum needs a change", r.stdout)
        self.assertTrue(self.remembered())

    def test_go_list_that_says_missing_go_sum_is_a_finding_and_remembered(self):
        self.go_change()
        (self.fake / "fail-list").write_text("go: x: missing go.sum entry for go.mod file\n")
        r = self.run_check()
        self.assertIn("its go.mod or go.sum needs a change", r.stdout)
        self.assertNotIn("not a finding", r.stdout)
        self.assertTrue(self.remembered("vet-windows"))

    def test_the_end_line_of_the_tool_is_still_transient(self):
        r = self.fail_with(["Killed"])
        self.assertIn("not a finding", r.stdout)
        self.assertFalse(self.remembered())

    def test_kills_and_downloads_that_go_and_make_report_are_not_remembered(self):
        for line in ("/usr/lib/go/pkg/tool/linux_amd64/compile: signal: killed",
                     "make[1]: *** [Makefile:9: x] Killed",
                     "pkg/a/a.go:5:2: example.com/x@v1.2.3: Get \"https://proxy.example.com/x\": dial tcp: i/o timeout"):
            with self.subTest(line):
                r = self.fail_with([line])
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("not a finding", r.stdout)
                self.assertFalse(self.remembered())

    def test_a_download_error_next_to_a_finding_is_a_finding(self):
        r = self.fail_with(["pkg/a/a.go:5:2: example.com/x@v1.2.3: Get \"https://p.example.com\": dial tcp: i/o timeout",
                            "pkg/a/a.go:9:1: undefined: y"])
        self.assertNotIn("not a finding", r.stdout)
        self.assertTrue(self.remembered())

    def test_the_help_text_starts_with_the_timeout(self):
        r = subprocess.run([sys.executable, "-I", str(CHECK), "--help"], capture_output=True,
                           text=True, env=self.env)
        head = r.stdout.split("\n\n", 2)[1] if r.returncode == 0 else ""
        self.assertIn("timeout: 3300000", r.stdout[:400], r.stdout[:400])

    def test_the_prompt_says_the_timeout(self):
        text = (FSM / "prompts" / "epic.md").read_text()
        self.assertIn("slice-check", text)
        self.assertIn("`timeout: 3300000`", text)

    def test_not_covered_says_which_packages_lint_windows_reads(self):
        self.go_change()
        r = self.run_check()
        self.assertIn("lint-windows only lints changed packages with a _windows.go file", r.stdout)


class Coverage(Case):
    def test_vet_lists_and_vets_darwin_with_one_architecture(self):
        self.go_change()
        self.run_check()
        arch = [c.split() for c in self.calls() if c.startswith("arch ") and len(c.split()) == 4]
        darwin = {a[3] for a in arch if a[2] == "darwin"}
        windows = {a[3] for a in arch if a[2] == "windows"}
        self.assertEqual(darwin, {"arm64"})
        self.assertEqual(windows, {"amd64"})

    def test_more_than_the_cap_of_dependents_is_said(self):
        self.go_change()
        (self.fake / "many-deps").write_text("")
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"not covered by slice-check: .*windows vet: 46 direct dependents, "
                                   r"the first 40 vetted")

    def test_importers_of_a_deleted_package_folder_are_said(self):
        self.write("pkg/old/o.go", "package old\n")
        self.git("add", "pkg/old/o.go")
        self.git("commit", "-q", "-m", "old")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        (self.ws / "pkg/old/o.go").unlink()
        (self.ws / "pkg/old").rmdir()
        self.go_change()
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"importers of the deleted package folder\(s\) pkg/old are not checked")


class StampRule(Case):
    def test_submit_sends_nothing_without_a_stamp(self):
        self.go_change()
        r = self.submit()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("slice-check", r.stderr)
        self.assertIn("No request was sent", r.stderr)
        self.assertEqual(self.requests(), [])

    def test_submit_sends_with_the_stamp_of_the_same_tree(self):
        self.go_change()
        self.assertEqual(self.run_check().returncode, 0)
        sent, out, _ = self.submit_sends()
        self.assertTrue(sent, out)

    def test_a_stamp_for_another_tree_is_refused(self):
        self.go_change()
        self.assertEqual(self.run_check().returncode, 0)
        self.write("pkg/a/a.go", "package a\n\nvar X = 1\n")    # a tracked-or-not file changes
        r = self.submit()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.requests(), [])

    def test_an_untracked_file_changes_the_id_and_an_ignored_file_does_not(self):
        self.go_change()
        a, b = load(CHECK, "sc_a"), load(SUBMIT, "ss_a")
        idx = str(self.tmp / "i1")
        t0 = a.tree_id(str(self.ws), idx)
        self.write("ignored/junk.txt", "x\n")
        self.assertEqual(a.tree_id(str(self.ws), idx), t0)
        self.write("pkg/a/new_untracked.go", "package a\n")
        t1 = a.tree_id(str(self.ws), idx)
        self.assertNotEqual(t1, t0)
        # slice-check and slice-submit give the same id for the same files
        env_ws = b.WORKSPACE
        b.WORKSPACE = str(self.ws)
        try:
            self.assertEqual(b.tree_id(str(self.tmp / "i2")), t1)
        finally:
            b.WORKSPACE = env_ws
        # a deleted tracked file changes it too; .claude/tooling does not count
        (self.ws / "README.md").unlink()
        t2 = a.tree_id(str(self.ws), idx)
        self.assertRegex(t2 or "", r"^[0-9a-f]{40}$")
        self.assertNotEqual(t2, t1)

    def test_the_tooling_directory_does_not_change_the_id(self):
        a = load(CHECK, "sc_b")
        idx = str(self.tmp / "i1")
        t0 = a.tree_id(str(self.ws), idx)
        self.write(".claude/tooling/x.txt", "x\n")
        self.assertEqual(a.tree_id(str(self.ws), idx), t0)

    def test_the_way_out_sends_the_reason(self):
        self.go_change()
        sent, out, _ = self.submit_sends("--unchecked", "lint is broken on main since the pin bump")
        self.assertTrue(sent, out)
        self.assertIn("--unchecked: lint is broken on main", out)
        req = self.out / "submit" / self.requests()[0] / "request.json"
        self.assertEqual(json.loads(req.read_text())["unchecked"],
                         "lint is broken on main since the pin bump")

    def test_a_request_with_a_stamp_has_an_empty_unchecked(self):
        self.go_change()
        self.run_check()
        sent, out, _ = self.submit_sends()
        self.assertTrue(sent, out)
        req = self.out / "submit" / self.requests()[0] / "request.json"
        self.assertEqual(json.loads(req.read_text())["unchecked"], "")

    def test_the_way_out_needs_a_real_reason(self):
        self.go_change()
        for bad in ("x", "   ", "a" * 301, "café is not a real reason at all"):
            r = self.submit("--unchecked", bad)
            self.assertEqual(r.returncode, 2, (bad, r.stderr))
        self.assertEqual(self.requests(), [])

    def test_the_new_command_is_in_the_image(self):
        df = (FSM.parent / "Dockerfile").read_text()
        self.assertIn("COPY .claude/tooling/devcontainer/fsm/slice-check /usr/local/bin/slice-check",
                      df)
        self.assertIn("/usr/local/bin/slice-check", df.split("slice-submit /usr/local/bin/slice-submit", 1)[1])
        self.assertTrue(os.access(CHECK, os.X_OK))


GO_HEAD = 'package a\n\nimport (\n\t"testing"\n\t"time"\n)\n\n'


def go_test(body):
    return GO_HEAD + "func TestX(t *testing.T) {\n" + body + "}\n"


class TimingRules(unittest.TestCase):
    """timing_findings: the rules on Go text (every line counts as added)."""

    @classmethod
    def setUpClass(cls):
        cls.sc = load(CHECK, "sc_timing")

    def scan(self, body, only=None):
        src = go_test(body)
        n = len(src.splitlines())
        found, hints = self.sc.timing_findings(src, set(only) if only else set(range(1, n + 1)))
        return [(r, t) for _, r, t in found], hints

    def rules(self, body):
        return [r for r, _ in self.scan(body)[0]]

    # --- a poll -----------------------------------------------------------------
    def test_a_short_poll_is_a_finding_with_the_way_out_and_why(self):
        found, _ = self.scan("\trequire.Eventually(t, ready, 5*time.Second, 10*time.Millisecond)\n")
        self.assertEqual([r for r, _ in found], ["short-poll"])
        text = found[0][1]
        self.assertIn("5s", text)
        self.assertIn("30s or more", text)
        self.assertIn("costs nothing when the test passes", text)
        self.assertIn("//timing:justified -- <reason>", text)

    def test_the_units_of_a_limit_are_read(self):
        for limit in ("2*time.Second", "time.Second * 5", "500 * time.Millisecond",
                      "(2) * time.Second", "10*time.Second", "0.5*time.Second"):
            self.assertEqual(self.rules(f"\trequire.Eventually(t, ready, {limit}, time.Millisecond)\n"),
                             ["short-poll"], limit)

    def test_a_limit_of_30s_or_more_is_not_a_finding(self):
        for limit in ("30*time.Second", "time.Minute", "2*time.Minute", "90 * time.Second"):
            found, hints = self.scan(f"\trequire.Eventually(t, ready, {limit}, time.Millisecond)\n")
            self.assertEqual((found, hints), ([], []), limit)

    def test_a_limit_that_cannot_be_read_gives_no_finding(self):
        for limit in ("waitLimit", "limit*time.Second", "time.Duration(n)*time.Second", "cfg.Timeout",
                      "5*time.Second+time.Second", "5"):
            found, _ = self.scan(f"\trequire.Eventually(t, ready, {limit}, time.Millisecond)\n")
            self.assertEqual(found, [], limit)

    def test_a_poll_over_several_lines_is_read_whole(self):
        body = ("\trequire.Eventually(t, func() bool {\n\t\treturn a(1, 2) && b()\n"
                "\t}, 5*time.Second, 10*time.Millisecond, \"message, with commas\")\n")
        self.assertEqual(self.rules(body), ["short-poll"])

    def test_the_other_forms_of_a_poll(self):
        for call in ("assert.Eventually", "s.Require().Eventually", "assert.EventuallyWithT",
                     "require.Eventuallyf"):
            self.assertEqual(self.rules(f"\t{call}(t, ready, 2*time.Second, time.Millisecond)\n"),
                             ["short-poll"], call)

    def test_a_poll_of_the_clock_itself_is_no_finding(self):
        body = "\trequire.Eventually(t, func() bool { return time.Now().After(at) }, 5*time.Second, time.Millisecond)\n"
        self.assertEqual(self.scan(body), ([], []))

    def test_a_poll_of_10_to_30s_is_a_hint_not_a_finding(self):
        found, hints = self.scan("\trequire.Eventually(t, ready, 20*time.Second, time.Millisecond)\n")
        self.assertEqual(found, [])
        self.assertEqual(len(hints), 1)
        self.assertIn("20s", hints[0][1])

    # --- a wait that fails the test ----------------------------------------------
    def test_a_short_wait_that_fails_the_test_is_a_finding(self):
        body = ("\tselect {\n\tcase <-done:\n\tcase <-time.After(5 * time.Second):\n"
                "\t\tt.Fatal(\"never done\")\n\t}\n")
        found, _ = self.scan(body)
        self.assertEqual([r for r, _ in found], ["short-guard"])
        self.assertIn("5s", found[0][1])
        self.assertIn("costs nothing when the test passes", found[0][1])

    def test_a_short_wait_that_does_not_fail_the_test_is_no_finding(self):
        # waiting a short time to see that nothing arrives, and a timer that is no case
        for body in ("\tselect {\n\tcase <-ch:\n\t\tt.Fatal(\"unexpected\")\n\tcase <-time.After(100 * time.Millisecond):\n\t}\n",
                     "\tdeadline := time.After(5 * time.Second)\n\t_ = deadline\n\tt.Fatal(\"x\")\n"):
            self.assertEqual(self.scan(body)[0], [], body)

    def test_a_guard_of_30s_is_no_finding(self):
        body = "\tselect {\n\tcase <-done:\n\tcase <-time.After(30 * time.Second):\n\t\tt.Fatal(\"x\")\n\t}\n"
        self.assertEqual(self.scan(body)[0], [])

    # --- real time compared with a bound -----------------------------------------
    def test_a_wall_clock_bound_is_a_finding(self):
        found, _ = self.scan("\tassert.Less(t, time.Since(start), 5*time.Second, \"at once\")\n")
        self.assertEqual([r for r, _ in found], ["wall-bound"])
        self.assertIn("fake clock", found[0][1])
        self.assertIn("testing/synctest", found[0][1])

    def test_a_wall_clock_bound_of_10s_or_a_value_that_is_no_elapsed_time_is_no_finding(self):
        self.assertEqual(self.scan("\tassert.Less(t, time.Since(start), 10*time.Second)\n")[0], [])
        self.assertEqual(self.scan("\tassert.Less(t, count, 5*time.Second)\n")[0], [])

    # --- sleeps are a hint -------------------------------------------------------
    def test_a_sleep_is_a_hint_only_from_100ms(self):
        found, hints = self.scan("\ttime.Sleep(200 * time.Millisecond)\n")
        self.assertEqual(found, [])
        self.assertEqual(len(hints), 1)
        self.assertIn("wait for an event", hints[0][1])
        self.assertEqual(self.scan("\ttime.Sleep(5 * time.Millisecond)\n"), ([], []))

    # --- text that is no code ----------------------------------------------------
    def test_comments_and_strings_do_not_count(self):
        for body in ("\t// require.Eventually(t, ready, 2*time.Second, time.Millisecond)\n",
                     "\t/* require.Eventually(t, ready, 2*time.Second, time.Millisecond)\n\t   more */\n",
                     "\tmsg := \"require.Eventually(t, ready, 2*time.Second, time.Millisecond)\"\n\t_ = msg\n",
                     "\tmsg := `require.Eventually(t, ready,\n\t2*time.Second, time.Millisecond)`\n\t_ = msg\n",
                     "\tc := '\"'\n\t// \" closes nothing\n\t_ = c\n"):
            self.assertEqual(self.scan(body), ([], []), body)

    def test_code_after_a_comment_or_a_string_still_counts(self):
        body = ("\tmsg := \"a // not a comment\"; require.Eventually(t, ready, 2*time.Second, time.Millisecond)\n"
                "\t_ = msg /* x */\n")
        self.assertEqual(self.rules(body), ["short-poll"])

    # --- the way out -------------------------------------------------------------
    def test_a_line_with_a_written_reason_is_let_through(self):
        body = ("\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond) //timing:justified -- the fake store answers in-process\n")
        self.assertEqual(self.scan(body), ([], []))
        body = ("\trequire.Eventually(t, ready,\n\t\t2*time.Second, time.Millisecond) //timing:justified -- same\n")
        self.assertEqual(self.scan(body)[0], [])

    def test_an_empty_or_missing_reason_does_not_count(self):
        for note in ("//timing:justified --", "//timing:justified -- ", "//timing:justified", "//timing:justified reason",
                     "// timing: it is fine"):
            body = f"\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond) {note}\n"
            self.assertEqual(self.rules(body), ["short-poll"], note)

    def test_a_reason_on_another_line_does_not_count(self):
        body = ("\t//timing:justified -- a reason\n\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond)\n")
        self.assertEqual(self.rules(body), ["short-poll"])

    def test_the_way_out_works_for_every_rule(self):
        for body in ("\tassert.Less(t, time.Since(s), 2*time.Second) //timing:justified -- a reason\n",
                     "\tselect {\n\tcase <-time.After(2 * time.Second): //timing:justified -- a reason\n\t\tt.Fatal(\"x\")\n\t}\n",
                     "\ttime.Sleep(300 * time.Millisecond) //timing:justified -- a reason\n"):
            self.assertEqual(self.scan(body), ([], []), body)

    # --- only the lines that the slice adds --------------------------------------
    def test_only_added_lines_count(self):
        body = ("\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond)\n"
                "\trequire.Eventually(t, other, 3*time.Second, time.Millisecond)\n")
        src = go_test(body)
        first = next(i for i, x in enumerate(src.splitlines(), 1) if "ready" in x)
        found, _ = self.sc.timing_findings(src, {first + 1})
        self.assertEqual([n for n, _, _ in found], [first + 1])
        self.assertEqual(self.sc.timing_findings(src, set())[0], [])

    def test_a_poll_counts_when_only_its_limit_line_is_added(self):
        body = "\trequire.Eventually(t, ready,\n\t\t2*time.Second, time.Millisecond)\n"
        src = go_test(body)
        limit_line = next(i for i, x in enumerate(src.splitlines(), 1) if "2*time" in x)
        self.assertEqual(len(self.sc.timing_findings(src, {limit_line})[0]), 1)


    # --- the shape of a poll call ------------------------------------------------
    def test_a_method_form_poll_has_its_limit_in_the_second_argument(self):
        # r := require.New(t); r.Eventually(f, waitFor, tick): the second argument is the tick
        self.assertEqual(self.scan("\tr.Eventually(func() bool { return ok() }, 60*time.Second, 10*time.Millisecond)\n"),
                         ([], []))
        self.assertEqual(self.rules("\tr.Eventually(func() bool { return ok() }, 5*time.Second, 10*time.Millisecond)\n"),
                         ["short-poll"])

    def test_a_poll_whose_shape_is_not_clear_gives_no_finding(self):
        for body in ("\tr.Eventually(cond, 5*time.Second, 10*time.Millisecond)\n",
                     "\tx.Eventually(a, b, 2*time.Second, time.Millisecond)\n"):
            self.assertEqual(self.scan(body), ([], []), body)

    # --- the body of a guard case ------------------------------------------------
    def test_only_the_body_of_the_timer_case_counts(self):
        # "nothing must happen": the timer case is empty, the failure is in another case
        body = ("\tselect {\n\tcase <-time.After(100 * time.Millisecond):\n"
                "\tcase <-ch:\n\t\tt.Fatal(\"unexpected\")\n\t}\n")
        self.assertEqual(self.scan(body)[0], [])
        body = ("\tselect {\n\tcase <-time.After(5 * time.Second):\n"
                "\t\tt.Fatal(\"never\")\n\tcase <-ch:\n\t}\n")
        self.assertEqual(self.rules(body), ["short-guard"])

    def test_the_timer_case_is_read_to_its_end_with_nested_blocks(self):
        body = ("\tselect {\n\tcase <-done:\n\tcase <-time.After(5 * time.Second):\n"
                "\t\tif bad() {\n\t\t\tt.Error(\"x\")\n\t\t}\n\tdefault:\n\t}\n")
        self.assertEqual(self.rules(body), ["short-guard"])
        body = ("\tselect {\n\tcase <-time.After(5 * time.Second):\n\t\tlog()\n"
                "\tdefault:\n\t\tt.Fatal(\"x\")\n\t}\n")
        self.assertEqual(self.scan(body)[0], [])

    # --- work cap -----------------------------------------------------------------
    def test_a_file_that_takes_too_much_work_is_given_up_fast(self):
        src = go_test("\t" + "Eventually(" * 20000 + "\n")
        start = time.monotonic()
        with self.assertRaises(self.sc.TimingBudgetExceeded):
            self.sc.timing_findings(src, set(range(1, len(src.splitlines()) + 1)))
        self.assertLess(time.monotonic() - start, 20)

    # --- the end of a block comment -------------------------------------------------
    def test_code_after_the_end_of_a_block_comment_counts(self):
        poll = "require.Eventually(t, ready, 2*time.Second, time.Millisecond)"
        for body in (f"\t/* a */ {poll}\n", f"\t/**/ {poll}\n", f"\t/* a **/ {poll}\n",
                     f"\t/* a\n\t b */ {poll}\n", f"\t/* a */ /* b */ {poll}\n"):
            self.assertEqual(self.rules(body), ["short-poll"], body)
        self.assertEqual(self.scan(f"\t/* a {poll} */\n\t_ = 1\n"), ([], []))

    # --- the way out names the form ---------------------------------------------------
    def test_the_message_for_a_guard_and_a_bound_names_promptness(self):
        guard = self.scan("\tselect {\n\tcase <-time.After(5 * time.Second):\n\t\tt.Fatal(\"x\")\n\t}\n")[0]
        bound = self.scan("\tassert.LessOrEqual(t, time.Since(s), 5*time.Second)\n")[0]
        poll = self.scan("\trequire.Eventually(t, ready, 5*time.Second, time.Millisecond)\n")[0]
        for _, text in guard + bound:
            self.assertIn("promptness on purpose", text)
        self.assertNotIn("promptness", poll[0][1])
        self.assertIn("//timing:justified -- <reason>", poll[0][1])
        self.assertEqual(self.rules("\tassert.Lessf(t, time.Since(s), 5*time.Second, \"m\")\n"), ["wall-bound"])


class TimingCheck(Case):
    """The timing-tests check of slice-check on a workspace with a base commit."""

    BASE = go_test("\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond)\n")

    def with_base_test(self, text=None):
        self.write("pkg/a/a_test.go", text if text is not None else self.BASE)
        self.write("pkg/a/a.go", "package a\n")
        self.git("add", "pkg/a/a_test.go", "pkg/a/a.go")
        self.git("commit", "-q", "-m", "tests")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def test_an_old_short_poll_that_the_slice_does_not_touch_is_no_finding(self):
        self.with_base_test()
        self.write("pkg/a/a.go", "package a\n\nvar x = 1\n")
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"ok\s+timing-tests \d+s")

    def test_an_added_short_poll_fails_with_file_line_and_what_to_do(self):
        self.with_base_test()
        self.write("pkg/a/a_test.go", self.BASE + "\nfunc TestY(t *testing.T) {\n"
                   "\trequire.Eventually(t, ready, 5*time.Second, time.Millisecond)\n}\n")
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)
        line = len((self.BASE + "\nfunc TestY(t *testing.T) {\n").splitlines()) + 1
        self.assertRegex(r.stdout, r"FAIL timing-tests")
        self.assertIn(f"pkg/a/a_test.go:{line}: short-poll", r.stdout)
        self.assertIn("30s or more", r.stdout)
        self.assertIn("//timing:justified -- <reason>", r.stdout)
        self.assertEqual(self.stamps(), [], "no stamp while a finding stands")
        self.assertNotIn("pkg/a/a_test.go:9:", r.stdout, "the old line is not named")

    def test_a_new_test_file_counts_in_full(self):
        self.go_change()
        self.write("pkg/a/new_test.go", go_test("\tassert.Less(t, time.Since(s), 3*time.Second)\n"))
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("pkg/a/new_test.go:", r.stdout)
        self.assertIn("wall-bound", r.stdout)

    def test_a_line_that_the_diff_only_moves_is_no_finding(self):
        poll = "\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond)\n"
        self.with_base_test(go_test(poll + "\tother()\n"))
        self.write("pkg/a/a_test.go", go_test("\tother()\n" + poll))
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_a_written_reason_lets_the_line_through_and_a_missing_one_does_not(self):
        self.go_change()
        poll = "\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond)"
        self.write("pkg/a/new_test.go", go_test(poll + " //timing:justified -- in-process fake\n"))
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.write("pkg/a/new_test.go", go_test(poll + " //timing:justified --\n"))
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)

    def test_hints_are_printed_and_do_not_fail(self):
        self.go_change()
        self.write("pkg/a/new_test.go", go_test("\ttime.Sleep(300 * time.Millisecond)\n"))
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"hint pkg/a/new_test.go:\d+: time.Sleep of 0.3s")
        self.assertEqual(len(self.stamps()), 1)

    def test_a_docs_slice_skips_the_check(self):
        self.write("docs.md", "x\n")
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"skip timing-tests 0s: no Go change")

    def test_the_finding_is_remembered_like_the_others(self):
        self.go_change()
        self.write("pkg/a/new_test.go", go_test("\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond)\n"))
        self.assertEqual(self.run_check().returncode, 1)
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("remembered", r.stdout)
        self.write("pkg/a/new_test.go", go_test("\trequire.Eventually(t, ready, 40*time.Second, time.Millisecond)\n"))
        self.assertEqual(self.run_check().returncode, 0)


    def test_a_renamed_test_file_does_not_make_its_old_lines_new(self):
        self.with_base_test()
        self.git("mv", "pkg/a/a_test.go", "pkg/a/b_test.go")
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"ok\s+timing-tests")

    def test_a_poll_moved_from_a_deleted_file_to_a_new_one_is_not_new(self):
        self.with_base_test()
        self.git("rm", "-q", "pkg/a/a_test.go")
        self.write("pkg/a/c_test.go", self.BASE)
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_a_vendor_folder_is_not_read(self):
        self.go_change()
        self.write("vendor/x/x_test.go", go_test("\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond)\n"))
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_no_more_than_five_hints_are_printed(self):
        self.go_change()
        self.write("pkg/a/new_test.go", go_test("\ttime.Sleep(300 * time.Millisecond)\n" * 8))
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(r.stdout.count("hint pkg/a/new_test.go"), 5, r.stdout)
        self.assertIn("... 3 more hints", r.stdout)

    def test_the_line_numbers_follow_the_newlines_of_git(self):
        # a form feed and a line separator in a string do not start a line for git
        self.go_change()
        body = "\tmsg := \"a\\x0cb\x0c c\"\n\t_ = msg\n\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond)\n"
        self.write("pkg/a/new_test.go", go_test(body))
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)
        want = go_test(body).split("\n").index("\trequire.Eventually(t, ready, 2*time.Second, time.Millisecond)") + 1
        self.assertIn(f"pkg/a/new_test.go:{want}: short-poll", r.stdout)

    def test_a_file_that_takes_too_much_work_is_said_and_does_not_fail(self):
        self.go_change()
        self.write("pkg/a/new_test.go", go_test("\t" + "Eventually(" * 20000 + "\n"))
        start = time.monotonic()
        r = self.run_check()
        self.assertLess(time.monotonic() - start, 40)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("not checked: pkg/a/new_test.go", r.stdout)


    def test_the_moved_line_filter_uses_the_lines_that_git_counts(self):
        # a form feed inside a line must not shift the line numbers against the diff
        self.with_base_test()
        self.git("rm", "-q", "pkg/a/a_test.go")
        self.write("pkg/a/c_test.go", "// a\x0cb\x0c\x0c\n" + self.BASE.replace("2*time", "3*time"))
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("pkg/a/c_test.go:", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
