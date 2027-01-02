#!/usr/bin/env python3
"""pr_failure.py: why are a cfgms pull request's checks red? (cfgms-tooling #151)

Read only. It reads the pull request, the check runs and commit statuses of its
head, the job logs of the failed jobs, and the same jobs on recent merge-queue /
base-branch runs and on other open pull requests. It writes nothing to GitHub: no comment, no
label, no re-run. Every call is `gh api <GET endpoint>`.

Usage: pr_failure.py --repo OWNER/NAME --base BRANCH [--head SHA] [--json] PR

For each failed job of the head (conclusion failure, timed_out or
startup_failure) it reports:
  - the job (name, run id, job id, whether its name is a required check);
  - the failing tests and the first error lines of its log (sanitized, capped);
  - whether the failing files / packages are in the pull request's diff (with
    --head another than the PR's head: the compare of the base with that head);
  - whether the same job also failed on recent merge-queue or base-branch runs,
    or on other open pull requests (every attempt, filter=all, so a failure
    that a re-run turned green still counts), and how its log matches: strong
    (same test, same panic frame, both shards out of time) or weak (same
    failing _test.go file, same normalized first error line);
  - a class: IN_SLICE, LIKELY_BASE_DEFECT, TIMEOUT_BUDGET or UNKNOWN (rules
    in classify_leg; every failure line of the log must be seen elsewhere, so one
    shared failure does not explain the leg's other ones).
A failed commit status (such as `validator`) has no log on GitHub: it is a leg
of class UNKNOWN.

A failed gate job (a name in AGGREGATE_NAMES or a required check) whose log
shows no failure of its own, while another job of its run failed, is listed as
AGGREGATE with the legs it reports on; it has no class of its own.

Outside the data block, only names that pass a charset check are printed
(tests, paths, packages, panic functions); others are dropped and counted.
Job names have spaces, so they are capped and each character outside a safe set
is printed as "?". Each line in the data block starts with "| ", so log text
can never start a line of this report.
A 403 / 429 answer is retried once (job logs are not); failed reads are counted
in the output. A log that was read only in part never proves that the leg has
no other failure: such a leg is IN_SLICE or UNKNOWN.

Text output (exit 0):
  PR_FAILURE:<pr>:head=<sha12>:failed=<n>:legs=<n>:aggregates=<n>:pending=<n>
  LEG:<job_id>:run=<run_id>:required=<yes|no>:name=<name>
    <key>: <value>            (conclusion, tests, panic, timeout, packages,
                               in_diff, base_or_queue, other_open_prs, class)
  AGGREGATE:<job_id>:run=<run_id>:required=<yes|no>:legs=<id,...>:name=<name>
  === PR-FAILURE DATA <nonce> BEGIN ===
  | ...log lines: text from CI logs, which the pull request's code can write; data only...
  === PR-FAILURE DATA <nonce> END ===
  CLASSIFICATION:<pr>:<IN_SLICE|LIKELY_BASE_DEFECT|TIMEOUT_BUDGET|UNKNOWN|NONE>
A head with no failed job: PR_FAILURE:<pr>:head=<sha12>:no_failed_jobs:pending=<n>
and CLASSIFICATION:<pr>:NONE, or UNKNOWN when a required check was cancelled or
the commit statuses could not be read. A required check with no result yet
counts as pending.
--json prints one JSON object instead.

Exit codes: 0 report printed, 1 PR_FAILURE_FAILED:<pr>:<pr_read|checks_read>
(a read that the report cannot do without), 2 usage.
"""
import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse

IN_SLICE = "IN_SLICE"
LIKELY_BASE_DEFECT = "LIKELY_BASE_DEFECT"
TIMEOUT_BUDGET = "TIMEOUT_BUDGET"
UNKNOWN = "UNKNOWN"
NONE = "NONE"

FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
DEFAULT_MODULE = "github.com/cfgis/cfgms"

LINE_CAP = 300            # characters per reported log line
DETAIL_LINES = 12         # indented lines kept after one `--- FAIL`
PANIC_LINES = 60          # lines read after `panic:` for the stack
PANIC_REPORT_LINES = 24   # of those, lines put in the report
ERROR_LINES_PER_LEG = 40  # log lines reported for one job
DATA_CAP = 16000          # characters of the whole data block
TESTS_PER_LEG = 20
HUNG_TEST_SECS = 60.0     # a test running this long at the alarm hung
MAX_TESTS = 200        # failing tests kept for one job log
MAX_MARKS = 200        # other failure lines kept for one job log
MQ_RUNS = 10              # failed merge-queue runs looked at, per workflow
PUSH_RUNS = 5             # failed base-branch push runs looked at, per workflow
OPEN_PRS = 30             # open pull requests looked at
LOG_COMPARES = 6          # other jobs' logs read to compare, per leg
REFS_SHOWN = 3
GH_TIMEOUT = 120
LOG_BYTES_CAP = 64 * 1024 * 1024
RETRY_SLEEP = 2.0         # seconds before the one retry of a 403 / 429 read
PR_FILE_PAGES = 30        # pulls/N/files pages of 100 (GitHub lists at most 3000 files)
COMPARE_FILES = 300       # GitHub's compare answer lists at most 300 files
LOG_TIMEOUT = 300         # seconds one job log read may take

OVER_BUDGET = "shard over its budget"   # the mark of a SHARD_BUDGET line over its budget

# Failed jobs that only report the result of other jobs of their run. A job is
# an aggregate only when its name is here or is a required check of the base
# branch, its log shows no failure of its own, and another job of its run
# failed. Any other job is a leg, even with no failure signal found.
AGGREGATE_NAMES = {"unit-tests", "Build Gate", "integration-tests", "test-summary", "security-summary"}

_TS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Za-z0-9]|\[[0-9;]*m")
# Control characters, line breaks included (a job name is one line), and
# invisible / bidi format characters. A tab is made a space first.
_CTRL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u200b-\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069\ufeff]")
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_./-]{1,300}$")
_SAFE_FUNC = re.compile(r"^[A-Za-z0-9_./*()\[\]{},\-]{1,200}$")
_RETRYABLE = re.compile(r"\b(?:403|429)\b|rate limit", re.I)
_GENERIC_ERROR = re.compile(r":\s*$")
_FAIL_TEST = re.compile(r"^\s*--- FAIL: (\S+) \(([\d.]+)s\)")
# The same line glued to output that did not end with a line break.
_FAIL_TEST_GLUED = re.compile(r"^.*?--- FAIL: ((?:Test|Example|Fuzz|Benchmark)\S*) \(([\d.]+)s\)\s*$")
_FAIL_PKG_GLUED = re.compile(r"^.*?FAIL\t(\S+)\t(?:[\d.]+s|\[build failed\]|\[setup failed\])\s*$")
_OK_PKG = re.compile(r"^(?:ok|\?)\s+\S+\s")
_FAIL_PKG = re.compile(r"^FAIL\s+(\S+)\s+(?:[\d.]+s|\[build failed\]|\[setup failed\])")
_PANIC = re.compile(r"^(?:panic: |(?=fatal error: ))(.*)$")
# Failures of a test process that no `--- FAIL` or panic line names.
_PROCESS_FAIL = re.compile(r"^(?:testing: race detected outside of test execution|signal: |SIG[A-Z]+: |goroutine \d+ \[running\]:)")
_MAKE_FAIL = re.compile(r"^make(?:\[\d+\])?: \*\*\* \[")
_OWN_LINE = re.compile(r"^( *)\w+\.go:\d+:")
_ERROR_LINE = re.compile(r"^\s+(\w+\.go:\d+):\s*(.*)$")
# Assertion texts that unrelated tests share: they never match two failures.
_COMMON_ERROR = re.compile(
    r"^(?:expected|actual|should |condition |an error is expected|not equal|received unexpected|object |elements |"
    r"lengths |max difference|\"?#|context (?:deadline|canceled)|(?:i/o )?time(?:d )?out|eof$|unexpected eof|"
    r"connection re|test timed|race detected|error message not equal|target error|func )")
_UUID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b")
_TIMEOUT = re.compile(r"^test timed out after (\S+)")
_RUNNING = re.compile(r"^\s+(\S+) \(([0-9hmsµun.]+)\)$")
_ERROR_ANN = re.compile(r"^##\[error\](.*)$")
_BUDGET = re.compile(r"^SHARD_BUDGET (\S+) sum=([\d.]+)s budget=([\d.]+)s")
# `file.go:12:3: msg` (compiler, vet) or `file.go:12: msg` (gate findings)
_COMPILE = re.compile(r"^(?:\./)?([\w./-]+\.go):(\d+)(?::\d+)?: (.*)$")
_TEST_FILE_REF = re.compile(r"^\s+(\w+_test\.go):(\d+):")
_JOB_URL = re.compile(r"/actions/runs/(\d+)/job/(\d+)")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_./#=+,:\-\[\]]{1,200}$")
# A line of a Go panic stack: a frame's path line (indented), a call, a goroutine
# header, `created by`, `[signal ...]`, a blank line or `exit status N`.
_STACK_LINE = re.compile(r"^(?:\s|goroutine \d+ \[|created by |\[signal |exit status \d+$|$|[\w./*()\-\[\]{}]+\(.*\)$)")
_JOB_NAME_BAD = re.compile(r"[^A-Za-z0-9 _./()#=+,:\[\]-]")
_BUILD_FAILED = re.compile(r"\[(?:build|setup) failed\]")
_QUEUE_BASE = re.compile(r"/pr-\d+-([0-9a-f]{40})$")
_SCRIPT_ECHO = re.compile(r"^(?:\x1b)?\[36;1m")
_GO_DUR = re.compile(r"([\d.]+)(h|ms|µs|us|ns|m|s)")


class GhError(Exception):
    pass


class Gh:
    """GET-only reads through `gh api`."""

    def json(self, endpoint):
        try:
            r = subprocess.run(["gh", "api", endpoint], capture_output=True, timeout=GH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise GhError(type(e).__name__)
        if r.returncode != 0:
            raise GhError(_first_line(r.stderr.decode("utf-8", "replace")) or "exit %d" % r.returncode)
        try:
            return json.loads(r.stdout.decode("utf-8", "replace"))
        except ValueError:
            raise GhError("not json")

    def lines(self, endpoint, status=None):
        """The text lines of a job log, read as a stream (a log can be many MB).

        status (a dict), when given, gets "truncated" (the read stopped at
        LOG_BYTES_CAP or after LOG_TIMEOUT seconds) and "partial" (gh exited
        non-zero after some output).
        """
        status = status if status is not None else {}
        try:
            p = subprocess.Popen(["gh", "api", endpoint, "--allow-escape-sequences"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            raise GhError(type(e).__name__)
        timed_out = threading.Event()

        def stop():
            timed_out.set()
            p.kill()

        timer = threading.Timer(LOG_TIMEOUT, stop)
        timer.daemon = True
        timer.start()
        read = 0
        cut = False
        try:
            for raw in p.stdout:
                read += len(raw)
                if read > LOG_BYTES_CAP:
                    cut = True
                    break
                yield raw.decode("utf-8", "replace")
        finally:
            timer.cancel()
            if p.poll() is None:
                p.kill()
            p.stdout.close()
            rc = p.wait()
        if timed_out.is_set():
            if read == 0:
                raise GhError("log read timed out after %ds" % LOG_TIMEOUT)
            status["truncated"] = "log read stopped after %ds" % LOG_TIMEOUT
        elif cut:
            status["truncated"] = "log read stopped at the %d-byte cap" % LOG_BYTES_CAP
        elif rc != 0:
            if read == 0:
                raise GhError("log read exit %d" % rc)
            status["partial"] = "log read ended with exit %d after %d bytes" % (rc, read)


def _first_line(s):
    for ln in s.splitlines():
        ln = ln.strip()
        if ln:
            return sanitize(ln, 160)
    return ""


def sanitize(text, cap=LINE_CAP):
    text = _ANSI.sub("", text)
    text = text.replace("\t", " ")
    text = _CTRL.sub("", text)
    text = text.rstrip()
    if len(text) > cap:
        text = text[:cap - 3] + "..."
    return text


def strip_prefix(line):
    """A log line without its BOM, its `<job>\\t<step>\\t` prefix (gh run view) and its time stamp."""
    line = line.rstrip("\r\n").lstrip("\ufeff")
    parts = line.split("\t", 2)
    if len(parts) == 3 and _TS.match(parts[2]):
        line = parts[2]
    return _TS.sub("", line, count=1)


def go_duration(s):
    total, found = 0.0, False
    for num, unit in _GO_DUR.findall(s):
        found = True
        n = float(num)
        total += {"h": 3600, "m": 60, "s": 1, "ms": 1e-3, "µs": 1e-6, "us": 1e-6, "ns": 1e-9}[unit] * n
    return total if found else None


def safe_name(name):
    return name if _SAFE_NAME.match(name or "") else None


def job_name(raw):
    """A job name for the report: free text, so a safe character set and a cap."""
    return _JOB_NAME_BAD.sub("?", sanitize(raw, 120))


def top_test(name):
    return name.split("/", 1)[0]


class LogFacts:
    def __init__(self):
        self.tests = []          # [{name, secs, details: [line], pkg, own}]
        self.unsafe_tests = 0
        self.panics = []         # [{message, frames: [{func, file, line}]}]
        self.timeout = None      # {after, running: [[name, secs]]}
        self.packages = []       # failed packages, repo-relative dirs
        self.build_failed = []   # of those, the ones that did not build or start
        self.files = []          # repo-relative files named in failures
        self.compile_files = []  # of those, the files of compiler / vet / gate lines
        self.test_file_refs = []  # bare `x_test.go` names
        self.budget = None       # {shard, sum, budget}
        self.job_timeout = False
        self.excerpt = []        # sanitized lines for the report
        self.first_errors = []   # normalized first error line of each failing test / panic
        self.marks = []          # other failure lines, normalized (gate lines, annotations, ...)
        self.hard_marks = []     # of those, the ones that are a failure of a test process or a budget
        self.marks_cut = False   # more than MAX_MARKS of them
        self.unsafe_paths = 0    # file or package names outside _SAFE_PATH, dropped
        self.unsafe_funcs = 0    # panic frame functions outside _SAFE_FUNC, dropped
        self.read_error = None
        self.read_note = None    # the log was read only in part

    def test_files(self):
        """Failing `_test.go` files, repo-relative (bare names resolved in the failed packages)."""
        out = [f for f in self.files if f.endswith("_test.go")]
        for base in self.test_file_refs:
            for d in self.packages:
                cand = base if d == "." else d + "/" + base
                if cand not in out:
                    out.append(cand)
        return out

    def failed_names(self):
        names = [t["name"] for t in self.tests]
        if self.timeout_kind() == "hung":
            names += [n for n, s in self.timeout["running"]
                      if n != "?" and s is not None and s >= HUNG_TEST_SECS]
        return list(dict.fromkeys(names))

    def test_items(self):
        """The failing tests to compare: [{name, pkg, error, own}].

        The leaves, and a parent test that also logged lines of its own
        (own=True): its failure may be more than its subtest's. pkg is None when
        the log does not show it. error is the normalized first error text,
        "hung" for a test that ran until the alarm, or None.
        """
        items = [{"name": t["name"], "pkg": t["pkg"], "error": test_error(t), "own": t["own"]} for t in self.tests]
        if self.timeout_kind() == "hung":
            items += [{"name": n, "pkg": self.timeout.get("pkg"), "error": "hung", "own": False}
                      for n, s in self.timeout["running"] if n != "?" and s is not None and s >= HUNG_TEST_SECS]
        parents = {(x["pkg"], x["name"][:i]) for x in items for i, c in enumerate(x["name"]) if c == "/"}
        out = []
        for x in items:
            parent = (x["pkg"], x["name"]) in parents
            if not parent or x["own"]:
                out.append(dict(x, own=parent))
        return out

    def top_tests(self):
        return list(dict.fromkeys(top_test(n) for n in self.failed_names()))

    def leaf_tests(self):
        """The failures themselves: a parent fails only because its subtest did,
        so two runs with one parent in common may have different failures."""
        names = self.failed_names()
        parents = {n[:i] for n in names for i, c in enumerate(n) if c == "/"}
        return [n for n in names if n not in parents]

    def one_test_failure(self):
        """One failing test (or one panic) and nothing else, its own package aside."""
        return (len(self.leaf_tests()) + len(self.panic_places()) == 1
                and self.timeout_kind() in (None, "hung")
                and len(self.packages) <= 1
                and not (self.compile_files or self.build_failed or self.unsafe_tests or self.unsafe_paths
                         or self.hard_marks or self.marks_cut))

    def panic_func(self):
        return next((f for f in self.panic_places() if f), None)

    def panic_places(self):
        """For each panic that is not a timeout: its first function in this
        repository, or "" when the log shows none or its name was dropped (the
        caller of a dropped function is not the place)."""
        return [(p["frames"][0]["func"] or "") if p["frames"] else ""
                for p in self.panics if not p.get("timeout")]

    def panic_frame(self):
        for p in self.panics:
            if p.get("timeout"):
                continue
            for fr in p["frames"]:
                if fr["func"]:
                    return fr
        return None

    def timeout_kind(self):
        """None, "budget" (the shard ran out of time), "hung" (one test ran long) or
        "unknown" (the log stopped before its list of running tests)."""
        if self.timeout is not None:
            secs = [s for _, s in self.timeout["running"] if s is not None]
            if secs and max(secs) >= HUNG_TEST_SECS:
                return "hung"
            if not self.timeout["running"] and self.read_note:
                return "unknown"
            return "budget"
        if self.job_timeout:
            return "budget"
        return None

    def dirs(self):
        out = list(self.packages)
        for f in self.files:
            d = os.path.dirname(f) or "."
            if d not in out:
                out.append(d)
        return out

    def has_signal(self):
        return bool(self.tests or self.panics or self.timeout or self.files or self.job_timeout
                    or self.unsafe_tests or self.packages or self.hard_marks)

    def as_dict(self):
        return {
            "tests": [{"name": t["name"], "secs": t["secs"]} for t in self.tests],
            "unsafe_test_names": self.unsafe_tests,
            "panics": [{"message": p["message"], "frames": p["frames"][:5]} for p in self.panics],
            "timeout": self.timeout,
            "timeout_kind": self.timeout_kind(),
            "packages": self.packages,
            "files": self.files,
            "budget": self.budget,
            "excerpt": self.excerpt,
            "first_errors": self.first_errors,
            "other_failure_lines": self.marks,
            "unsafe_paths": self.unsafe_paths,
            "unsafe_funcs": self.unsafe_funcs,
            "read_error": self.read_error,
            "read_note": self.read_note,
        }


def normalize_error(text):
    """An error line in a form that two runs of the same failure share."""
    t = sanitize(text, 400).strip().lower()
    t = re.sub(r"^error:\s*", "", t)
    t = _UUID.sub("#", t)
    t = re.sub(r"0x[0-9a-f]+", "#", t)
    t = re.sub(r"\d+", "#", t)
    t = re.sub(r"\s+", " ", t)
    return t[:200]


def first_error(details):
    """The first error text of a failing test's indented lines (testify layout)."""
    for i, d in enumerate(details):
        s = d.strip()
        if s.startswith("Error:"):
            rest = s[len("Error:"):].strip()
            if rest and not _GENERIC_ERROR.search(rest):
                return rest
            for nxt in details[i + 1:i + 3]:
                n = nxt.strip()
                if n and not n.startswith(("Test:", "Messages:", "Error Trace:")):
                    return n
            return rest or None
    return None


def test_error(t):
    """What failed in one test, in a form that two runs share, or None.

    A text that many assertions share gets the line of the assertion too.
    """
    first = next((m for m in map(_ERROR_LINE.match, t["details"]) if m), None)
    text = first_error(t["details"]) or (first.group(2).strip() if first else "")
    key = normalize_error(text) if text else ""
    if not key:
        return first.group(1) if first else None
    if (len(key) < 20 or _COMMON_ERROR.match(key)) and first:
        return "%s %s" % (first.group(1), key)
    return key


def parse_log(lines, repo_name="cfgms", module=DEFAULT_MODULE):
    """Facts from one job log. `lines` is any iterable of text lines."""
    facts = LogFacts()
    repo_path = re.compile(r"[/\\]%s[/\\]%s[/\\]([^\s:]+?\.go):(\d+)" % (re.escape(repo_name), re.escape(repo_name)))
    mod_prefix = module.rstrip("/") + "/"

    def add_excerpt(text):
        if len(facts.excerpt) < ERROR_LINES_PER_LEG:
            s = sanitize(text)
            if s:
                facts.excerpt.append(s)

    def add_file(path):
        path = path.replace("\\", "/")
        if not _SAFE_PATH.match(path):
            facts.unsafe_paths += 1
            return
        if path not in facts.files:
            facts.files.append(path)

    def pkg_dir(pkg):
        if pkg == module:
            return "."
        if pkg.startswith(mod_prefix):
            d = pkg[len(mod_prefix):]
            if _SAFE_PATH.match(d):
                return d
            facts.unsafe_paths += 1
        return None

    def add_mark(text, hard=False):
        """A failure line that is no test, panic, package or file: two runs have
        the same failures only when both have it."""
        key = normalize_error(text)
        if key in facts.marks:
            return
        if len(facts.marks) >= MAX_MARKS:
            facts.marks_cut = True
            return
        facts.marks.append(key)
        if hard:
            facts.hard_marks.append(key)

    waiting = []   # tests (and the timeout) whose package line has not come yet
    traced = False  # a panic line of this package's process was seen: its goroutines are known
    state = None   # None | ("test", t, n) | ("panic", p, n, prev, running_mode)
    for raw in lines:
        line = strip_prefix(raw)
        if _SCRIPT_ECHO.match(line):
            # A step's own script, which the runner prints (in cyan) before it
            # runs it: source text such as `echo "❌ ..."`, not output.
            continue
        if state and state[0] == "test":
            t = state[1]
            if line.strip() and line[:1] in (" ", "\t") and not _FAIL_TEST.match(line) \
                    and not _FAIL_TEST_GLUED.match(line) \
                    and not line.lstrip().startswith(("=== ", "--- ")):
                m = _OWN_LINE.match(line)
                if m:
                    # A subtest's lines are 4 columns deeper than its parent's:
                    # a line of less depth is the parent's own.
                    up = t["name"].split("/")[:max(1, len(m.group(1)) // 4)]
                    for o in reversed(waiting):
                        if o.get("name") == "/".join(up):
                            o["own"] = True
                            break
                if len(t["details"]) < DETAIL_LINES:
                    t["details"].append(sanitize(line))
                    add_excerpt(line)
                for m in repo_path.finditer(line):
                    add_file(m.group(1))
                m = _TEST_FILE_REF.match(line)
                if m and m.group(1) not in facts.test_file_refs:
                    facts.test_file_refs.append(m.group(1))
                continue
            state = None
        if state and state[0] == "panic":
            p, n, prev, running = state[1], state[2], state[3], state[4]
            if n >= PANIC_LINES or _FAIL_PKG.match(line) or line.startswith(("=== RUN", "--- ", "ok ", "PASS")) \
                    or (not p.get("timeout") and not _STACK_LINE.match(line)):
                # the stack ended: other output (a log line) is not part of it
                state = None
            elif p.get("timeout") and not running and line.strip() != "running tests:":
                # After the running-tests list a timeout prints every goroutine:
                # those frames say where tests waited, not what failed.
                state = ("panic", p, n + 1, line, False)
                continue
            else:
                if n < PANIC_REPORT_LINES:
                    add_excerpt(line)
                if running:
                    m = _RUNNING.match(line)
                    if m:
                        nm, secs = safe_name(m.group(1)), go_duration(m.group(2))
                        facts.timeout["running"].append([nm or "?", secs])
                        if nm is None and secs is not None and secs >= HUNG_TEST_SECS:
                            facts.unsafe_tests += 1
                        state = ("panic", p, n + 1, line, True)
                        continue
                    running = False
                if line.strip() == "running tests:" and p.get("timeout"):
                    state = ("panic", p, n + 1, line, True)
                    continue
                m = repo_path.search(line)
                if m and line[:1] in (" ", "\t"):
                    fn = prev.strip()
                    # `created by pkg.F in goroutine 7` names the function that started it
                    fn = re.sub(r"^created by (\S+) in goroutine \d+$", r"\1", fn)
                    if fn.startswith("created by "):
                        fn = fn[len("created by "):]
                    if fn.endswith(")") and "(" in fn:
                        fn = fn[:fn.rfind("(")]
                    if fn.startswith(mod_prefix):
                        fn = fn[len(mod_prefix):]
                    if not _SAFE_FUNC.match(fn):
                        facts.unsafe_funcs += 1
                        fn = None
                    path = m.group(1).replace("\\", "/")
                    if _SAFE_PATH.match(path):
                        if len(p["frames"]) < 20:
                            p["frames"].append({"func": fn, "file": path, "line": int(m.group(2))})
                    add_file(path)
                state = ("panic", p, n + 1, line, running)
                continue
        m = _FAIL_TEST.match(line) or _FAIL_TEST_GLUED.match(line)
        if m:
            name = safe_name(m.group(1))
            if name is None:
                facts.unsafe_tests += 1
                add_excerpt(line)
                continue
            t = {"name": name, "secs": float(m.group(2)), "details": [], "pkg": None, "own": False}
            if len(facts.tests) < MAX_TESTS:
                facts.tests.append(t)
                waiting.append(t)
            add_excerpt(line)
            state = ("test", t, 0)
            continue
        m = _PANIC.match(line)
        if m:
            traced = True
            p = {"message": sanitize(m.group(1), 200), "frames": []}
            tm = _TIMEOUT.match(m.group(1))
            if tm:
                p["timeout"] = True
                if facts.timeout is None:
                    facts.timeout = {"after": sanitize(tm.group(1), 20), "running": [], "pkg": None}
                    waiting.append(facts.timeout)
            facts.panics.append(p)
            add_excerpt(line)
            state = ("panic", p, 0, line, False)
            continue
        if _OK_PKG.match(line):
            waiting, traced = [], False
            continue
        m = _FAIL_PKG.match(line) or _FAIL_PKG_GLUED.match(line)
        if m:
            d = pkg_dir(m.group(1))
            for o in waiting:
                o["pkg"] = d or "?"
            waiting, traced = [], False
            if d is None:
                # a package of another module, or one whose name was dropped
                add_mark("FAIL " + m.group(1), hard=True)
            if d and d not in facts.packages:
                facts.packages.append(d)
            if d and _BUILD_FAILED.search(line) and d not in facts.build_failed:
                facts.build_failed.append(d)
            add_excerpt(line)
            continue
        m = _BUDGET.match(line)
        if m:
            facts.budget = {"shard": sanitize(m.group(1), 80), "sum": float(m.group(2)), "budget": float(m.group(3))}
            if facts.budget["sum"] > facts.budget["budget"]:
                add_mark(OVER_BUDGET, hard=True)
            add_excerpt(line)
            continue
        m = _ERROR_ANN.match(line)
        if m:
            body = m.group(1)
            if "has exceeded the maximum execution time" in body:
                facts.job_timeout = True
                add_excerpt(line)
            elif body.startswith("Process completed with exit code") or "/pkg/mod/" in body:
                pass
            else:
                add_mark(line)
                add_excerpt(line)
            continue
        if "\u274c" in line or _MAKE_FAIL.match(line):
            add_mark(line)
            add_excerpt(line)
            continue
        if _PROCESS_FAIL.match(line) and not (traced and line.startswith("goroutine ")):
            add_mark(line, hard=True)
            add_excerpt(line)
            continue
        m = _COMPILE.match(line)
        if m and "/pkg/mod/" not in m.group(1) and not m.group(1).startswith("/"):
            add_file(m.group(1))
            if m.group(1) in facts.files and m.group(1) not in facts.compile_files:
                facts.compile_files.append(m.group(1))
            add_excerpt(line)
            continue
    # Error text, for the weak `same_error` match. A short or generic line
    # (`expected: #`) says too little; a panic is matched by its frame instead.
    for t in facts.tests:
        fe = first_error(t["details"])
        if fe:
            key = normalize_error(fe)
            if len(key) >= 20 and not _COMMON_ERROR.match(key) and key not in facts.first_errors:
                facts.first_errors.append(key)
    return facts


# --- diff -----------------------------------------------------------------

def in_diff(facts, files, complete=True):
    """Where the failure meets the diff: level "file", "package", "none" or
    "unknown".

    complete is False when the diff could not be read or its list may be cut
    at GitHub's cap. Then a failing file found in the list is still "file",
    but no other level can be known: the result is "unknown".
    """
    names = set()
    for f in files:
        if f.get("filename"):
            names.add(f["filename"])
        if f.get("previous_filename"):
            names.add(f["previous_filename"])
    diff_dirs = {os.path.dirname(n) or "." for n in names}
    fail_dirs = facts.dirs()
    hits = [f for f in facts.files if f in names]
    for base in facts.test_file_refs:
        for d in fail_dirs:
            cand = base if d == "." else d + "/" + base
            if cand in names and cand not in hits:
                hits.append(cand)
    # A failing test whose `func` line is changed (or heads a changed hunk) in a
    # _test.go file of a failed package. A test of the same name in another
    # package is another test.
    test_hits = []
    for t in facts.top_tests():
        pat = re.compile(r"^(?:[+-]|@@.*@@).*\bfunc %s\(" % re.escape(t), re.M)
        for f in files:
            fn = f.get("filename") or ""
            if not fn.endswith("_test.go") or (os.path.dirname(fn) or ".") not in fail_dirs:
                continue
            if f.get("patch") and pat.search(f["patch"]) and _SAFE_PATH.match(fn):
                test_hits.append({"test": t, "file": fn})
                break
    pkg_hits = [d for d in fail_dirs if d in diff_dirs]
    outside = [f for f in facts.files if f not in names]
    if hits or test_hits:
        level = "file"
    elif not complete:
        level = "unknown"
    else:
        level = "package" if pkg_hits else "none"
    return {"level": level, "files": hits, "tests": test_hits, "packages": pkg_hits,
            "files_not_in_diff": outside[:10]}


# --- compare --------------------------------------------------------------

STRONG = ("same_test", "same_panic", "same_timeout")
WEAK = ("same_file", "same_error")


def same_failure(a, b):
    """How job log b's failure matches job log a's.

    Strong: same_test (a failing test, or subtest, in common), same_panic (same first frame
    in this repository), same_timeout (both shards ran out of time). Weak:
    same_file (a failing _test.go file in common, such as two tests of one file
    that hit the same shared-state flake), same_error (the same normalized
    first error line). Else job_only.
    """
    common = sorted(set(a.leaf_tests()) & set(b.leaf_tests()))
    if common:
        return "same_test", common
    pa, pb = a.panic_func(), b.panic_func()
    if pa and pa == pb:
        return "same_panic", [pa]
    if a.timeout_kind() == "budget" and b.timeout_kind() == "budget":
        return "same_timeout", []
    files = sorted(set(a.test_files()) & set(b.test_files()))
    if files:
        return "same_file", files
    errors = [e for e in a.first_errors if e in b.first_errors]
    if errors:
        return "same_error", errors[:1]
    return "job_only", []


NO_COVER = {"tests": [], "tests_exact": [], "panics": [], "panics_exact": [], "timeout": False,
            "files": [], "packages": [], "builds": [], "marks": []}


def _item_key(x):
    return x["name"] + (" (own lines)" if x["own"] else "") + (" in " + x["pkg"] if x["pkg"] else "")


def _panic_keys(facts, exact):
    """One key for each panic that is not a timeout; "" for one with no known place."""
    msgs = [normalize_error(p["message"]) for p in facts.panics if not p.get("timeout")]
    return [(f + (" " + m if exact else "")) if f else "" for f, m in zip(facts.panic_places(), msgs)]


def covers(a, b):
    """What of job log a's failures is also in job log b.

    A test of the same name in another package is another test. The `exact`
    lists hold the failures that are the same in package and error text too.
    """
    def both(x, y):
        return sorted(set(x) & set(y))
    tests, exact = [], []
    theirs = b.test_items()
    for x in a.test_items():
        same = [y for y in theirs if y["name"] == x["name"] and y["own"] == x["own"]]
        if any(None in (x["pkg"], y["pkg"]) or x["pkg"] == y["pkg"] for y in same):
            tests.append(_item_key(x))
        if x["pkg"] and x["error"] and any((x["pkg"], x["error"]) == (y["pkg"], y["error"]) for y in same):
            exact.append(_item_key(x))
    return {"tests": tests, "tests_exact": exact,
            "panics": both(filter(None, _panic_keys(a, False)), _panic_keys(b, False)),
            "panics_exact": both(filter(None, _panic_keys(a, True)), _panic_keys(b, True)),
            "timeout": a.timeout_kind() == "budget" and b.timeout_kind() == "budget",
            "files": both(a.compile_files, b.compile_files),
            "packages": both(a.packages, b.packages),
            "builds": both(a.build_failed, b.build_failed),
            "marks": both(a.marks, b.marks)}


# --- classify -------------------------------------------------------------

def _matched(refs, levels=STRONG):
    """Refs whose log shows the same failure (not only the same job failing)."""
    return [r for r in refs if r["match"] in levels]


def _marks_left(facts, refs):
    seen = {x for r in refs for x in r["covers"]["marks"]}
    return [x for x in facts.marks if x not in seen]


def unexplained(facts, refs, exact=False):
    """The leg's failures that no strong match in refs has.

    Every failure line of the log counts, not only the tests: a shared flake
    does not explain another test, a panic, a shard out of time or over its
    budget, a compile error, a failed package, a gate or error line, or a name
    that was dropped. exact=True (the diff touches the failing package) also
    asks for the same package and the same error text.
    """
    strong = _matched(refs)
    got = [r["covers"] for r in strong]

    def left(mine, key):
        seen = {x for c in got for x in c[key]}
        return [x for x in mine if x not in seen]
    out = left([_item_key(x) for x in facts.test_items()], "tests_exact" if exact else "tests")
    if left(_panic_keys(facts, exact), "panics_exact" if exact else "panics"):
        out.append("panic")
    if facts.timeout_kind() == "budget" and not any(c["timeout"] for c in got):
        out.append("timeout")
    out += left(facts.compile_files, "files")
    out += ["build of " + d for d in left(facts.build_failed, "builds")]
    out += ["package " + d for d in left(facts.packages, "packages") if d not in facts.build_failed]
    marks = _marks_left(facts, strong)
    if marks or facts.marks_cut:
        # log prose: its text is in the data block only
        out.append("%d other failure lines" % max(1, len(marks)))
    if facts.unsafe_tests:
        out.append("unprintable tests")
    if facts.unsafe_paths:
        out.append("unprintable paths")
    if len(facts.tests) >= MAX_TESTS:
        out.append("tests after the first %d" % MAX_TESTS)
    return out


def classify_leg(facts, diff, base_refs, pr_refs):
    """(class, reason) for one failed leg.

    In order: a log read only in part (IN_SLICE when a failing file is in the
    diff, else UNKNOWN); a shard that ran out of time; a compile error in a
    file of the diff; strong matches on merge-queue or base-branch runs that
    explain every failure of the leg; a failing file or test in the diff; a
    diff that could not be read in full (UNKNOWN); strong matches anywhere
    that explain every failure; a weak match of a leg whose only failure is
    one test, when the diff does not touch the failing package; else UNKNOWN.
    When the diff touches the failing package (or may), a match must have the
    same error text: the slice can break a test that is also flaky.
    """
    exact = diff["level"] != "none"
    kind = facts.timeout_kind()
    unknown_diff = diff["level"] == "unknown"
    if facts.read_error:
        return UNKNOWN, "the job log could not be read"
    if facts.read_note:
        if diff["level"] == "file":
            return IN_SLICE, "a failing file or test is in the diff"
        return UNKNOWN, "the job log was read only in part, so it may have other failures"
    if kind == "budget" and not facts.tests and not facts.unsafe_tests and not facts.panic_places() \
            and not (facts.compile_files or facts.build_failed or set(facts.hard_marks) - {OVER_BUDGET}):
        if facts.timeout is None and unknown_diff:
            return UNKNOWN, "the job hit its time limit, and the diff could not be read in full"
        if facts.timeout is None and diff["level"] != "none":
            return UNKNOWN, ("the job hit its time limit, and a failing file or package is in the diff: "
                             "the slice may have made it slower")
        return TIMEOUT_BUDGET, "the job ran out of time with no test running long"
    if any(f in facts.compile_files for f in diff.get("files", [])):
        return IN_SLICE, "a compile or check error is in a file of the diff"
    if _matched(base_refs) and not unexplained(facts, base_refs, exact):
        return LIKELY_BASE_DEFECT, "the same failure is on a merge-queue or base-branch run"
    if diff["level"] == "file":
        return IN_SLICE, "a failing file or test is in the diff"
    if unknown_diff:
        return UNKNOWN, "the diff could not be read in full, so a failing file may be in it"
    refs = base_refs + pr_refs
    left = unexplained(facts, refs, exact)
    if _matched(refs) and not left:
        return LIKELY_BASE_DEFECT, "the same failure is on another open pull request, and no failing file is in the diff"
    weak = _matched(refs, WEAK)
    if weak and not exact and facts.one_test_failure() and not _marks_left(facts, weak):
        return LIKELY_BASE_DEFECT, ("a failure in the same test file or with the same error is on another run (%s), "
                                    "and no failing file is in the diff" % weak[0]["match"])
    if _matched(refs) or weak:
        return UNKNOWN, ("only a part of the failures is seen elsewhere; not seen%s: %s"
                         % (" with the same error" if exact else "", ", ".join(left[:5]) or "the same test"))
    if diff["level"] == "package":
        return UNKNOWN, "a failing package has files in the diff, but no failing file is in it, and the failure is not seen elsewhere"
    if not facts.has_signal():
        return UNKNOWN, "no failing test, panic or file found in the log"
    return UNKNOWN, "no failing file in the diff, and the failure is not seen elsewhere"


def overall(classes):
    if not classes:
        return NONE
    for c in (IN_SLICE, UNKNOWN, LIKELY_BASE_DEFECT, TIMEOUT_BUDGET):
        if c in classes:
            return c
    return UNKNOWN


# --- GitHub reads ---------------------------------------------------------

class Report:
    def __init__(self, gh, repo, base, pr, head=None, module=DEFAULT_MODULE, retry_sleep=None):
        self.gh = gh
        self.repo = repo
        self.base = base
        self.pr = pr
        self.head = head
        self.module = module
        self.repo_name = repo.split("/", 1)[1]
        self.retry_sleep = RETRY_SLEEP if retry_sleep is None else retry_sleep
        self.notes = []
        self._logs = {}
        self._run_jobs = {}
        self._head_checks = {}
        self._open_prs = None
        self._own_commits = None
        self._independent = {}

    def api(self, path):
        return "repos/%s/%s" % (self.repo, path)

    def read_json(self, endpoint):
        """gh.json, with one retry when the answer is a 403 / 429 (rate limit)."""
        try:
            return self.gh.json(endpoint)
        except GhError as e:
            if not _RETRYABLE.search(str(e)):
                raise
        time.sleep(self.retry_sleep)
        return self.gh.json(endpoint)

    def log_facts(self, job_id):
        if job_id not in self._logs:
            status = {}
            try:
                facts = parse_log(self.gh.lines(self.api("actions/jobs/%d/logs" % job_id), status),
                                  self.repo_name, self.module)
                facts.read_note = status.get("truncated") or status.get("partial")
                if facts.read_note and not facts.has_signal():
                    # gh prints an HTTP error body on stdout too, so text with
                    # no failure in it is not a log that shows no failure
                    facts.read_error = facts.read_note
            except GhError as e:
                facts = LogFacts()
                facts.read_error = str(e)
            self._logs[job_id] = facts
        return self._logs[job_id]

    def paged(self, path, key=None, cap_pages=10):
        out = []
        sep = "&" if "?" in path else "?"
        for page in range(1, cap_pages + 1):
            data = self.read_json(self.api("%s%sper_page=100&page=%d" % (path, sep, page)))
            items = data.get(key, []) if key else data
            if not isinstance(items, list):
                break
            out.extend(items)
            if len(items) < 100:
                break
        return out

    def required_contexts(self):
        try:
            rules = self.read_json(self.api("rules/branches/%s" % urllib.parse.quote(self.base, safe="")))
        except GhError as e:
            self.notes.append("required checks unreadable: %s" % e)
            return set()
        out = set()
        for r in rules if isinstance(rules, list) else []:
            if r.get("type") == "required_status_checks":
                for c in (r.get("parameters") or {}).get("required_status_checks") or []:
                    if c.get("context"):
                        out.add(c["context"])
        return out

    def run_jobs(self, run_id):
        """Every attempt's jobs of a run (filter=all), or None when the read failed."""
        if run_id not in self._run_jobs:
            try:
                data = self.read_json(self.api("actions/runs/%d/jobs?filter=all&per_page=100" % run_id))
                self._run_jobs[run_id] = data.get("jobs") or []
            except GhError:
                self._run_jobs[run_id] = None
        return self._run_jobs[run_id]

    def head_checks_all(self, sha):
        """Every attempt's check runs of a commit (filter=all), read once per report; None when the read failed."""
        if sha not in self._head_checks:
            try:
                self._head_checks[sha] = self.paged("commits/%s/check-runs?filter=all" % sha, key="check_runs", cap_pages=5)
            except GhError:
                self._head_checks[sha] = None
        return self._head_checks[sha]

    def compare(self, leg_facts, job_id):
        other = self.log_facts(job_id)
        if other.read_error:
            return "log_unreadable", [], NO_COVER
        return same_failure(leg_facts, other) + (covers(leg_facts, other),)

    def base_refs(self, name, run_id, facts):
        """Failed merge-queue and base-branch runs of the leg's workflow with the same job failed.

        Returns (refs, runs read, reads failed); runs read is None when the
        workflow itself could not be read.
        """
        refs, read, failed = [], 0, 0
        try:
            run = self.read_json(self.api("actions/runs/%d" % run_id))
            wid = int(run["workflow_id"])
        except (GhError, KeyError, TypeError, ValueError):
            self.notes.append("workflow of run %d unreadable" % run_id)
            return refs, None, 1
        runs = []
        own = "/pr-%d-" % self.pr
        try:
            mq = self.read_json(self.api("actions/workflows/%d/runs?event=merge_group&status=failure&per_page=%d" % (wid, MQ_RUNS)))
            # A queue entry stands on the entry before it: its branch name ends
            # with that commit. An entry on top of this PR's own entry holds this
            # PR's change, so its failure says nothing about the base branch.
            # That entry may have passed or been cancelled, so the runs of every
            # result are read to find it.
            listed = (mq.get("workflow_runs") or [])[:MQ_RUNS]
            every = list(listed)
            if listed:
                late = self.read_json(self.api("actions/workflows/%d/runs?event=merge_group&per_page=100" % wid))
                every += late.get("workflow_runs") or []
            mine = {r.get("head_sha") for r in every if own in (r.get("head_branch") or "") and r.get("head_sha")}
            grew = True
            while grew:
                grew = False
                for r in every:
                    m = _QUEUE_BASE.search(r.get("head_branch") or "")
                    if m and m.group(1) in mine and r.get("head_sha") not in mine:
                        mine.add(r.get("head_sha"))
                        grew = True
            for r in listed:
                if own not in (r.get("head_branch") or "") and (not r.get("head_sha") or r["head_sha"] not in mine):
                    runs.append(("merge_queue", r))
        except GhError as e:
            failed += 1
            self.notes.append("merge-queue runs unreadable: %s" % e)
        try:
            push = self.read_json(self.api("actions/workflows/%d/runs?branch=%s&event=push&status=failure&per_page=%d"
                                           % (wid, urllib.parse.quote(self.base, safe=""), PUSH_RUNS)))
            for r in (push.get("workflow_runs") or [])[:PUSH_RUNS]:
                runs.append(("base_push", r))
        except GhError as e:
            failed += 1
            self.notes.append("base-branch runs unreadable: %s" % e)
        compares = 0
        for kind, r in runs:
            jobs = self.run_jobs(int(r["id"]))
            if jobs is None:
                failed += 1
                continue
            read += 1
            hits = [j for j in jobs if j.get("name") == name
                    and (j.get("conclusion") or "").lower() in FAILED_CONCLUSIONS]
            if not hits:
                continue
            j = max(hits, key=lambda x: int(x.get("id") or 0))
            if compares < LOG_COMPARES:
                match, common, cov = self.compare(facts, int(j["id"]))
                compares += 1
            else:
                match, common, cov = "not_compared", [], NO_COVER
            m = re.search(r"/pr-(\d+)-", r.get("head_branch") or "")
            refs.append({"kind": kind, "run_id": int(r["id"]), "job_id": int(j["id"]),
                         "pr": int(m.group(1)) if m else None, "match": match, "common": common, "covers": cov,
                         "created_at": r.get("created_at")})
        return refs, read, failed

    def open_prs(self):
        if self._open_prs is None:
            try:
                data = self.read_json(self.api("pulls?state=open&base=%s&per_page=%d&sort=updated&direction=desc"
                                               % (urllib.parse.quote(self.base, safe=""), OPEN_PRS)))
                self._open_prs = [p for p in data if p.get("number") != self.pr][:OPEN_PRS]
            except GhError as e:
                self.notes.append("open pull requests unreadable: %s" % e)
                self._open_prs = []
        return self._open_prs

    def independent(self, sha):
        """True when another pull request's head holds none of this pull request's
        commits, False when it does (one stands on the other), None when unreadable."""
        if sha not in self._independent:
            try:
                if self._own_commits is None:
                    self._own_commits = {c.get("sha") for c in self.paged("pulls/%d/commits" % self.pr, cap_pages=3)}
                data = self.read_json(self.api("compare/%s...%s?per_page=1" % (self.head, sha)))
                base = (data.get("merge_base_commit") or {}).get("sha")
                self._independent[sha] = (base not in self._own_commits and base != self.head) if base else None
            except (GhError, AttributeError):
                self._independent[sha] = None
        return self._independent[sha]

    def pr_refs(self, name, facts):
        """Open pull requests whose head has a failed attempt of the same job.

        The check runs of each head are read with filter=all, so a failure that
        a later re-run turned green still counts. Returns (refs, heads read,
        reads failed).
        """
        refs, compares, read, failed = [], 0, 0, 0
        for p in self.open_prs():
            sha = (p.get("head") or {}).get("sha")
            if not sha:
                continue
            checks = self.head_checks_all(sha)
            if checks is None:
                failed += 1
                continue
            read += 1
            hits = []
            for c in checks:
                if c.get("name") != name or (c.get("conclusion") or "").lower() not in FAILED_CONCLUSIONS:
                    continue
                m = _JOB_URL.search(c.get("details_url") or "")
                if m:
                    hits.append((int(m.group(2)), int(m.group(1))))
            if not hits:
                continue
            job_id, run_id = max(hits)
            if compares < LOG_COMPARES:
                match, common, cov = self.compare(facts, job_id)
                compares += 1
            else:
                match, common, cov = "not_compared", [], NO_COVER
            if match in STRONG + WEAK:
                free = self.independent(sha)
                if not free:
                    failed += free is None
                    match, common, cov = ("stacked" if free is False else "stack_unreadable"), [], NO_COVER
            refs.append({"pr": p.get("number"), "run_id": run_id, "job_id": job_id,
                         "match": match, "common": common, "covers": cov})
        return refs, read, failed

    def diff_files(self, pr, head):
        """(files, complete): the PR's files, or for another head (--head) the
        compare of base...head. complete is False when the list may be cut
        (GitHub lists at most 3000 PR files and 300 compare files)."""
        if head == (pr.get("head") or {}).get("sha"):
            files = self.paged("pulls/%d/files" % self.pr, cap_pages=PR_FILE_PAGES)
            if len(files) >= PR_FILE_PAGES * 100:
                self.notes.append("diff: the files list stops at %d files" % (PR_FILE_PAGES * 100))
                return files, False
            return files, True
        base_ref = (pr.get("base") or {}).get("ref") or self.base
        data = self.read_json(self.api("compare/%s...%s" % (urllib.parse.quote(base_ref, safe=""), head)))
        self.notes.append("diff: compare %s...%s (the head given with --head)" % (sanitize(base_ref, 100), head[:12]))
        files = data.get("files") or []
        if len(files) >= COMPARE_FILES:
            self.notes.append("diff: the compare answer lists at most %d files" % COMPARE_FILES)
            return files, False
        return files, True

    def build(self):
        try:
            pr = self.read_json(self.api("pulls/%d" % self.pr))
            head = self.head = self.head or pr["head"]["sha"]
        except (GhError, KeyError, TypeError) as e:
            raise ReportFailed("pr_read", str(e))
        try:
            checks = self.paged("commits/%s/check-runs" % head, key="check_runs")
        except GhError as e:
            raise ReportFailed("checks_read", str(e))
        statuses_read = True
        try:
            # the newest status of each context; a required check can be one
            statuses = self.paged("commits/%s/status" % head, key="statuses")
        except GhError as e:
            statuses, statuses_read = [], False
            self.notes.append("commit statuses unreadable: %s" % e)
        try:
            files, diff_complete = self.diff_files(pr, head)
        except GhError as e:
            files, diff_complete = [], False
            self.notes.append("diff unreadable: %s" % e)
        required = self.required_contexts()

        pending = (sum(1 for c in checks if c.get("status") != "completed")
                   + sum(1 for c in statuses if c.get("state") == "pending"))
        absent = sorted(required - {c.get("name") for c in checks} - {c.get("context") for c in statuses})
        pending += len(absent)
        for n in absent:
            self.notes.append("required check has no result on this head: %s" % job_name(n))
        failed = [c for c in checks if (c.get("conclusion") or "").lower() in FAILED_CONCLUSIONS]
        # A cancelled required check blocks the merge too, and it has no failure
        # to report. Another run of the same check that ended well replaces it.
        ended_well = {c.get("name") for c in checks if c.get("conclusion") in ("success", "skipped", "neutral")}
        cancelled = sorted({c.get("name") or "" for c in checks
                            if c.get("conclusion") == "cancelled" and c.get("name") in required} - ended_well)
        for n in cancelled:
            self.notes.append("required check cancelled: %s" % job_name(n))
        jobs = []
        for c in failed:
            m = _JOB_URL.search(c.get("details_url") or "")
            actions = ((c.get("app") or {}).get("slug") == "github-actions") and m
            raw = c.get("name") or ""
            jobs.append({
                "job_id": int(m.group(2)) if actions else int(c.get("id") or 0),
                "run_id": int(m.group(1)) if actions else None,
                "name": job_name(raw),
                "raw_name": raw,
                "conclusion": c.get("conclusion"),
                "required": raw in required,
                "gate_name": raw in required or raw in AGGREGATE_NAMES,
                "actions": bool(actions),
            })
        for c in statuses:
            if c.get("state") not in ("failure", "error"):
                continue
            raw = c.get("context") or ""
            jobs.append({"job_id": int(c.get("id") or 0), "run_id": None, "name": job_name(raw), "raw_name": raw,
                         "conclusion": "commit status " + c["state"], "required": raw in required,
                         "gate_name": False, "actions": False, "status": True})
        for j in jobs:
            j["facts"] = self.log_facts(j["job_id"]) if j["actions"] else None

        legs, aggregates = [], []
        for j in jobs:
            (aggregates if _is_aggregate_like(j, jobs) else legs).append(j)
        for j in list(aggregates):
            j["legs"] = [o["job_id"] for o in legs if o["run_id"] == j["run_id"]]
            if not j["legs"]:
                # no failed job of its run is a leg: report it as a leg
                aggregates.remove(j)
                legs.append(j)

        read_failures = 0
        for j in legs:
            f = j["facts"]
            if f is None:
                j["diff"] = {"level": "none", "files": [], "tests": [], "packages": [], "files_not_in_diff": []}
                j["base_refs"], j["base_checked"], j["base_failed"] = [], 0, 0
                j["pr_refs"], j["prs_checked"], j["prs_failed"] = [], 0, 0
                j["class"] = UNKNOWN
                j["reason"] = ("a failed commit status: its log is not on GitHub" if j.get("status")
                               else "not a GitHub Actions job: no log to read")
                continue
            j["diff"] = in_diff(f, files, complete=diff_complete)
            j["base_refs"], j["base_checked"], j["base_failed"] = self.base_refs(j["raw_name"], j["run_id"], f)
            j["pr_refs"], j["prs_checked"], j["prs_failed"] = self.pr_refs(j["raw_name"], f)
            read_failures += j["base_failed"] + j["prs_failed"]
            j["class"], j["reason"] = classify_leg(f, j["diff"], j["base_refs"], j["pr_refs"])
        if read_failures:
            self.notes.append("%d reads failed while looking for the same failure elsewhere" % read_failures)
        return {
            "pr": self.pr,
            "head": head,
            "head_is_pr_head": head == (pr.get("head") or {}).get("sha"),
            "state": pr.get("state"),
            "failed": len(jobs),
            "pending": pending,
            "legs": legs,
            "aggregates": aggregates,
            "classification": (overall([j["class"] for j in legs]) if jobs
                               else UNKNOWN if cancelled or not statuses_read else NONE),
            "notes": self.notes,
        }


def _is_aggregate_like(job, jobs):
    """True when job is a gate (AGGREGATE_NAMES or a required check) that reports
    only on other failed jobs of its run: no failure signal of its own."""
    f = job["facts"]
    others = [o for o in jobs if o is not job and o["run_id"] is not None and o["run_id"] == job["run_id"]]
    return bool(job["actions"] and job.get("gate_name") and others and f is not None
                and not f.has_signal() and not f.read_error)


class ReportFailed(Exception):
    def __init__(self, step, detail):
        super().__init__(step)
        self.step = step
        self.detail = detail


# --- output ---------------------------------------------------------------

def _refs_text(refs, checked, failed, what):
    if checked is None:
        return "unreadable"
    matched = _matched(refs, STRONG) or _matched(refs, WEAK)
    head = "%d with this job failed, of %d %s read" % (len(refs), checked, what)
    if failed:
        head += " (%d reads failed)" % failed
    if not refs:
        return head
    shown = []
    for r in (matched or refs)[:REFS_SHOWN]:
        where = ("#%d " % r["pr"]) if r.get("pr") else ""
        # test names, frame functions and file paths passed a charset check;
        # same_error's text is log prose, so it stays in the data block only
        common = (" " + ",".join(r["common"][:3])) if r.get("common") and r["match"] != "same_error" else ""
        shown.append("%sjob %d %s%s" % (where, r["job_id"], r["match"], common))
    return head + ": " + "; ".join(shown)


def render_text(rep):
    out = []
    pr, head = rep["pr"], rep["head"]
    if not rep["failed"]:
        out.append("PR_FAILURE:%d:head=%s:no_failed_jobs:pending=%d" % (pr, head[:12], rep["pending"]))
        for n in rep["notes"]:
            out.append("  note: %s" % sanitize(n, 200))
        out.append("CLASSIFICATION:%d:%s" % (pr, rep["classification"]))
        return "\n".join(out) + "\n"
    out.append("PR_FAILURE:%d:head=%s:failed=%d:legs=%d:aggregates=%d:pending=%d"
               % (pr, head[:12], rep["failed"], len(rep["legs"]), len(rep["aggregates"]), rep["pending"]))
    if not rep["head_is_pr_head"]:
        out.append("  note: --head is not the pull request's current head")
    for j in rep["legs"]:
        out.append("LEG:%d:run=%s:required=%s:name=%s" % (j["job_id"], j["run_id"] if j["run_id"] else "-",
                                                         "yes" if j["required"] else "no", j["name"]))
        out.append("  conclusion: %s" % sanitize(str(j["conclusion"]), 40))
        f = j["facts"]
        if f is not None:
            if f.read_error:
                out.append("  log: unreadable (%s)" % sanitize(f.read_error, 120))
            elif f.read_note:
                out.append("  log: partial (%s)" % sanitize(f.read_note, 120))
            tests = [t["name"] for t in f.tests][:TESTS_PER_LEG]
            out.append("  tests: %s" % (", ".join(tests) if tests else "none named"))
            if f.unsafe_tests:
                out.append("  tests_unprintable: %d" % f.unsafe_tests)
            fr = f.panic_frame()
            if fr:
                out.append("  panic: %s (%s:%d)" % (fr["func"], fr["file"], fr["line"]))
            elif any(not p.get("timeout") for p in f.panics):
                out.append("  panic: yes (no printable frame in this repository)")
            if f.timeout is not None:
                run = ", ".join("%s (%s)" % (n, _secs(s)) for n, s in f.timeout["running"][:5]) or "none listed"
                after = f.timeout["after"] if re.fullmatch(r"[0-9hmsµun.]{1,20}", f.timeout["after"]) else "?"
                out.append("  timeout: after %s, %s; running: %s" % (after, f.timeout_kind(), run))
            elif f.job_timeout:
                out.append("  timeout: the job exceeded its time limit")
            if f.hard_marks:
                out.append("  other_failures: %d (a stopped or racing test process, another module, or the shard budget)"
                           % len(f.hard_marks))
            if f.budget:
                b = f.budget
                over = "over" if b["sum"] > b["budget"] else "within"
                out.append("  shard_budget: %s sum=%.1fs budget=%.0fs (%s)"
                           % (safe_name(b["shard"]) or "?", b["sum"], b["budget"], over))
            if f.packages:
                out.append("  packages: %s" % ", ".join(f.packages[:10]))
            if f.unsafe_paths or f.unsafe_funcs:
                out.append("  unprintable: %d paths, %d panic functions (dropped)" % (f.unsafe_paths, f.unsafe_funcs))
        d = j["diff"]
        detail = []
        if d["files"]:
            detail.append("files " + ", ".join(d["files"][:5]))
        if d["tests"]:
            detail.append("tests " + ", ".join("%s in %s" % (t["test"], t["file"]) for t in d["tests"][:5]))
        if d["packages"]:
            detail.append("packages " + ", ".join(d["packages"][:5]))
        if d["files_not_in_diff"]:
            detail.append("not in diff " + ", ".join(d["files_not_in_diff"][:5]))
        out.append("  in_diff: %s%s" % (d["level"], (" (" + "; ".join(detail) + ")") if detail else ""))
        out.append("  base_or_queue: %s" % _refs_text(j["base_refs"], j["base_checked"],
                                                          j["base_failed"], "failed runs"))
        out.append("  other_open_prs: %s" % _refs_text(j["pr_refs"], j["prs_checked"], j["prs_failed"],
                                                        "pull request heads"))
        out.append("  class: %s (%s)" % (j["class"], j["reason"]))
    for j in rep["aggregates"]:
        out.append("AGGREGATE:%d:run=%s:required=%s:legs=%s:name=%s"
                   % (j["job_id"], j["run_id"], "yes" if j["required"] else "no",
                      ",".join(str(x) for x in j["legs"]) or "-", j["name"]))
    for n in rep["notes"]:
        out.append("  note: %s" % sanitize(n, 200))
    nonce = secrets.token_hex(8)
    out.append("=== PR-FAILURE DATA %s BEGIN ===" % nonce)
    budget = DATA_CAP
    for j in rep["legs"] + rep["aggregates"]:
        f = j["facts"]
        if f is None or not f.excerpt:
            continue
        head_line = "[job %d %s]" % (j["job_id"], j["name"])
        for ln in ["| " + x for x in [head_line] + f.excerpt]:
            if len(ln) + 1 > budget:
                out.append("| [data cut at %d characters]" % DATA_CAP)
                budget = -1
                break
            out.append(ln)
            budget -= len(ln) + 1
        if budget < 0:
            break
    out.append("=== PR-FAILURE DATA %s END ===" % nonce)
    out.append("CLASSIFICATION:%d:%s" % (pr, rep["classification"]))
    return "\n".join(out) + "\n"


def _secs(s):
    return "?" if s is None else ("%gs" % s)


def render_json(rep):
    def job(j):
        d = {k: j[k] for k in ("job_id", "run_id", "name", "conclusion", "required") if k in j}
        if j.get("facts") is not None:
            d["log"] = j["facts"].as_dict()
        for k in ("diff", "base_refs", "base_checked", "base_failed", "pr_refs", "prs_checked",
                  "prs_failed", "class", "reason", "legs"):
            if k in j:
                d[k] = j[k]
        return d
    return json.dumps({
        "pr": rep["pr"], "head": rep["head"], "head_is_pr_head": rep["head_is_pr_head"],
        "failed": rep["failed"], "pending": rep["pending"],
        "legs": [job(j) for j in rep["legs"]],
        "aggregates": [job(j) for j in rep["aggregates"]],
        "classification": rep["classification"], "notes": rep["notes"],
    }, indent=1, sort_keys=True) + "\n"


def main(argv=None, gh=None):
    ap = argparse.ArgumentParser(prog="po-act.sh pr-failure", description="Read-only report on a pull request's failed checks.")
    ap.add_argument("--repo", default="cfg-is/cfgms")
    ap.add_argument("--base", default=os.environ.get("CFGMS_BASE_BRANCH") or "main")
    ap.add_argument("--head", help="report on this head SHA instead of the pull request's current head")
    ap.add_argument("--json", action="store_true", help="print one JSON object")
    ap.add_argument("--module", default=DEFAULT_MODULE, help=argparse.SUPPRESS)
    ap.add_argument("pr")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[1-9][0-9]{0,6}", args.pr):
        ap.error("PR must be a pull request number")
    if args.head is not None and not re.fullmatch(r"[0-9a-f]{40}", args.head):
        ap.error("--head must be a full 40-character commit SHA")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        ap.error("--repo must be OWNER/NAME")
    if not re.fullmatch(r"[A-Za-z0-9_./-]{1,100}", args.base):
        ap.error("--base is not a branch name")
    pr = int(args.pr)
    try:
        rep = Report(gh or Gh(), args.repo, args.base, pr, head=args.head, module=args.module).build()
    except ReportFailed as e:
        print("PR_FAILURE_FAILED:%d:%s %s" % (pr, e.step, sanitize(e.detail, 160)))
        return 1
    sys.stdout.write(render_json(rep) if args.json else render_text(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
