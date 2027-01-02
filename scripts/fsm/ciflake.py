#!/usr/bin/env python3
"""
ciflake: does the failure of the checks of a slice's head commit look like a
flake? (epic-mode design §4, LANDING; the supervisor reruns the failed jobs
once, before it wakes the owner.)

No model is involved. `judge()` reads what GitHub says about the check runs of
the head commit and, when it needs them, the logs of the failed jobs, the
files the slice changes and the open flake issues. It answers "rerun" only
when EVERY real failure is one of:

  - a failing Go test (`--- FAIL`, or a `fail` event of `go test -json`) in a
    package that the slice does not change, whatever `go test` printed;
  - a failing Go test that an open cfgms issue with the labels `flaky` and
    `internal` names (validator.flake_tests: one reading, not a copy of it);
  - a runner fault (the runner was lost, an action or archive could not be
    downloaded), found only on a line of the runner or of git.

It answers "wake the owner" (as before) when anything else is in the way: a
build or compile failure, a lint, CodeQL or another app's check, a schema or
policy check, a data race, a panic, a Go test timeout, a job that timed out,
a log that cannot be read or parsed, a failed job in which no failing test is
found, a diff that cannot be read, a change of a file that every package
depends on (go.mod, go.sum, the Makefile, .github/). The jobs that fail only
because others failed (AGGREGATORS: `Build Gate`, `unit-tests`) and cancelled
jobs are not looked at, but their workflow runs are rerun with the others.

Every input is text from CI or from GitHub. It is compared with fixed
patterns here, and nothing of it is executed or put into a prompt.
"""

import json
import os
import re

import cilog
import validator

#: Jobs that fail only because the jobs they need failed.
AGGREGATORS = frozenset({"Build Gate", "unit-tests"})
#: More names of such jobs, comma separated (tests, other repositories).
AGGREGATORS_ENV = "CFGMS_FSM_CI_RERUN_AGGREGATORS"
#: A check-run conclusion that is a failed job.
FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "startup_failure",
                                "action_required", "stale"})
#: A change of one of these files changes every package.
GLOBAL_FILES = frozenset({"go.mod", "go.sum", "go.work", "go.work.sum", "Makefile"})
GLOBAL_PREFIXES = (".github/",)
#: More failing tests than this in one head are not judged.
SEEN_TESTS_CAP = 5000

_TEST_FAIL_RE = re.compile(r"^\s*--- FAIL: (\S+)")
_PKG_RESULT_RE = re.compile(r"^FAIL\t(\S+)(.*)$")
_PKG_OK_RE = re.compile(r"^(ok|\?)\s")
_SHARD_EXIT_RE = re.compile(r"shard \d+: the features/controller/api test binary exited (\d+)")
_SHARD_NOSTATUS_RE = re.compile(r"shard \d+: no readable exit status")
#: A line that says something failed that is no test's failure. Test output is
#: indented (t.Log, the `--- FAIL` lines), so these start in the first column.
_OTHER_RE = re.compile(
    r"^(panic:|fatal error:|\S+\.go:\d+(:\d+)?: (?!warning)|signal: (killed|terminated)|Killed$)"
    r"|WARNING: DATA RACE|test timed out after|Test timed out")
#: A runner fault: an error annotation of the runner that ends its step or
#: job. A warning (`##[warning] ... Retrying`) is a fault that the runner got
#: over; a git or curl line in a step's output is a command's own failure.
_RUNNER_RE = re.compile(
    r"^##\[error\](?!.*Retry)"
    r".*(The runner has received a shutdown signal|lost communication with the server"
    r"|The hosted runner encountered an error|Received request to deprovision"
    r"|Failed to download (action|archive)|Unable to (download|resolve action))")
#: A step whose command failed, before or after a runner-fault line (a later
#: `if: always()` step may fail first): the runner fault does not explain it.
_STEP_EXIT_RE = re.compile(
    r"^##\[error\](Process completed with exit code [1-9]\d*"
    r"|The process '[^']*' failed with exit code [1-9]\d*)")


class CiRerunTimeout(Exception):
    """The reads of a rerun decision used up their deadline."""


def aggregators():
    extra = {x.strip() for x in os.environ.get(AGGREGATORS_ENV, "").split(",") if x.strip()}
    return AGGREGATORS | extra


class Verdict:
    """The answer of judge(). `rerun`: rerun the failed jobs; `why`: one line,
    for the notes; `runs`: the workflow run ids to rerun (failed jobs and
    their dependents); `pending`: those of them with a job still running
    (GitHub refuses to rerun a run that is in progress); `tests`:
    [(package, test, job name)]; `runner`: [(job name, line)]; `jobs`: the
    names of the failed jobs that were looked at."""

    def __init__(self, rerun, why, runs=(), pending=(), tests=(), runner=(), jobs=()):
        self.rerun, self.why = bool(rerun), why
        self.runs, self.pending = sorted(set(runs)), sorted(set(pending))
        self.tests, self.runner, self.jobs = list(tests), list(runner), list(jobs)

    def to_note(self):
        return {"why": self.why[:300], "runs": self.runs,
                "tests": [list(t) for t in self.tests][:50],
                "runner": [list(r) for r in self.runner][:10], "jobs": self.jobs[:20]}


def _top(name):
    return name.split("/", 1)[0]


def parse_job_log(data):
    """What one failed job's log says: {"tests": {(package, test)}, "runner":
    [line], "other": [line]}. `tests`: the failing Go tests (the top-level
    name; the package is module-relative), from plain `go test` output and
    from `go test -json` lines. `other`: lines that show a failure that no
    test explains, or a failure that could not be attributed to a package;
    only an empty list lets the caller trust `tests`."""
    tests, runner, other = set(), [], []
    step_failed = False
    section = set()                 # plain output: failing tests since the last package result
    json_failed = {}                # json: package -> failing tests
    for raw in cilog.clean_lines(data):
        line = raw
        if _RUNNER_RE.match(raw):
            runner.append(raw[:200])
            continue
        if _STEP_EXIT_RE.match(raw):
            step_failed = True
        if line.startswith("##[error]"):
            line = line[len("##[error]"):]
        s = line.strip()
        if s.startswith("{") and ('"Action"' in s or '"ImportPath"' in s):
            try:
                obj = json.loads(s)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                _json_event(obj, tests, json_failed, other)
                continue
        m = _TEST_FAIL_RE.match(line)
        if m:
            section.add(_top(m.group(1)))
            continue
        m = _SHARD_EXIT_RE.search(line)
        if m:
            # the sharded api.test run of the Makefile: no `FAIL<tab>package`
            # line; the shard line is the result (the mark before it is
            # often damaged by the log's code page, so it is not matched)
            if m.group(1) != "1" or not section:
                other.append(line[:200])
            else:
                tests |= {(validator.API_SHARD_PKG, t) for t in section}
            section = set()
            continue
        if _SHARD_NOSTATUS_RE.search(line):
            other.append(line[:200])
            continue
        m = _PKG_RESULT_RE.match(line)
        if m:
            pkg = validator.norm_pkg(m.group(1))
            if "[build failed]" in m.group(2) or "[setup failed]" in m.group(2) or not pkg:
                other.append(line[:200])
            elif not section:
                other.append(f"package {pkg} failed with no failing test"[:200])
            else:
                tests |= {(pkg, t) for t in section}
            section = set()
            continue
        if section and _PKG_OK_RE.match(line):
            other.append("a failing test with no failing package result")
            section = set()
            continue
        if _OTHER_RE.search(line):
            other.append(line[:200])
    if section:
        other.append("a failing test with no package result: " + sorted(section)[0][:100])
    for pkg, names in json_failed.items():
        tests |= {(pkg, t) for t in names}
    if step_failed:
        runner = []                 # a command failed: a runner line does not explain the job
    return {"tests": tests, "runner": runner, "other": other}


def _json_event(obj, tests, failed, other):
    """One `go test -json` (or `go build -json`) event."""
    action = obj.get("Action")
    pkg = validator.norm_pkg(str(obj.get("Package") or ""))
    if obj.get("ImportPath") is not None:
        # go build -json, as `go test -json` prints it: the text of a compiler
        # message is an error unless it is a warning of the C compiler
        out = str(obj.get("Output") or "")
        if action == "build-fail" or any(_OTHER_RE.search(ln) for ln in out.splitlines()):
            other.append(("build failure: " + out.strip()).strip()[:200])
        return
    if action == "output":
        for ln in str(obj.get("Output") or "").splitlines():
            if _OTHER_RE.search(ln):
                other.append(ln[:200])
        return
    if action != "fail":
        return
    if obj.get("FailedBuild"):
        other.append(f"build failed: {str(obj.get('FailedBuild'))[:150]}")
    elif obj.get("Test"):
        if pkg:
            failed.setdefault(pkg, set()).add(_top(str(obj["Test"])))
        else:
            other.append("a failing test with no package")
    elif not pkg or not failed.get(pkg):
        other.append(f"package {pkg or '?'} failed with no failing test")


def package_of(path):
    """The package a changed file belongs to: its directory, or the one above
    a `testdata` directory ("." for the module root)."""
    parts = [p for p in str(path).split("/") if p]
    if "testdata" in parts[:-1]:
        parts = parts[:parts.index("testdata")]
    else:
        parts = parts[:-1]
    return "/".join(parts) or "."


def changes(files):
    """(set of changed packages, True when a file that every package depends
    on changed) for a list of changed paths."""
    pkgs, universal = set(), False
    for f in files:
        f = str(f)
        if f in GLOBAL_FILES or f.startswith(GLOBAL_PREFIXES):
            universal = True
        pkgs.add(package_of(f))
    return pkgs, universal


def judge(checks, read_log, read_diff, read_flakes):
    """Decide for the failed check runs of one head commit.

    checks      [{"id", "name", "status", "conclusion", "app", "run"}], every
                check run of the commit, complete (the caller wakes the owner
                when it could not list them all)
    read_log    read_log(job id) -> the job log (bytes or text), or None
    read_diff   read_diff() -> the paths the slice changes, or None
    read_flakes read_flakes() -> {(package, test): [issue numbers]}; may raise
                (nothing is then known as flaky)
    """
    agg = aggregators()
    failed = [c for c in checks if c.get("status") == "completed"
              and str(c.get("conclusion") or "") in FAILED_CONCLUSIONS]
    if not failed:
        return Verdict(False, "no failed check run is listed for this commit")
    runs, real = [], []
    for c in failed:
        name = str(c.get("name") or "")
        if c.get("run") is None:
            return Verdict(False, f"the workflow run of {name[:80]} is not known")
        runs.append(c["run"])
        if name in agg or c["conclusion"] == "cancelled":
            continue
        if c["conclusion"] != "failure":
            return Verdict(False, f"{name[:80]} ended with {c['conclusion']}")
        real.append(c)
    if not real:
        return Verdict(False, "only jobs that fail because others failed, or were cancelled, failed")
    tests, runner, names = [], [], []
    for c in real:
        name = str(c.get("name") or "")[:100]
        data = read_log(c["id"])
        if data is None:
            return Verdict(False, f"the log of {name} cannot be read")
        parsed = parse_job_log(data)
        if parsed["other"]:
            return Verdict(False, f"{name}: {parsed['other'][0]}")
        if not parsed["tests"] and not parsed["runner"]:
            return Verdict(False, f"{name}: no failing test and no runner fault in its log")
        names.append(name)
        tests += [(p, t, name) for p, t in sorted(parsed["tests"])]
        runner += [(name, r) for r in parsed["runner"][:3]]
    if len(tests) > SEEN_TESTS_CAP:
        return Verdict(False, "too many failing tests")
    if tests:
        files = read_diff()
        if files is None:
            return Verdict(False, "the files of the slice cannot be read")
        pkgs, universal = changes(files)
        mine = [t for t in tests if universal or t[0] in pkgs]
        if mine:
            try:
                known = validator.flake_tests(read_flakes())
            except CiRerunTimeout:
                raise
            except Exception:
                known = {}
            for p, t, name in mine:
                if (p, t) not in known:
                    return Verdict(False, f"{t} in {p} fails, and the slice changes that package"
                                   if not universal else
                                   f"{t} in {p} fails, and the slice changes a file all packages use")
    pending = {c["run"] for c in checks if c.get("run") in set(runs) and c.get("status") != "completed"}
    return Verdict(True, "every failure is a flaky-looking test or a runner fault", runs=runs,
                   pending=pending, tests=tests, runner=runner, jobs=names)


def compare_tests(before, after):
    """({failed both times}, {only the first time}, {only the second time}) of
    two lists of (package, test) pairs."""
    a, b = {(p, t) for p, t, *_ in before}, {(p, t) for p, t, *_ in after}
    return a & b, a - b, b - a


#: What the notes at the top of checks.log say for each end of a rerun.
_END_TEXT = {
    "failed_again": "The rerun ended, and the checks failed again.",
    "refused": "GitHub refused the rerun, so it did not happen.",
    "not_started": "GitHub did not start the rerun in time.",
    "timed_out": "The rerun did not end in time.",
    "passed": "The rerun passed.",
    "requested": "The rerun was asked for; its end is not known.",
}


def rerun_notes(rec, second):
    """The lines for the top of checks.log when the supervisor ran the failed
    jobs of this head again once (no model, no wake, no round), or [] when it
    did not. `rec` is the record of the head (phase, tests, runner, ...);
    `second` the (package, test) pairs that fail now, or None when the new
    logs could not be read."""
    if not isinstance(rec, dict) or rec.get("phase") not in _END_TEXT:
        return []
    first = [tuple(t[:2]) for t in rec.get("tests") or [] if isinstance(t, (list, tuple)) and len(t) >= 2]
    out = ["The supervisor ran the failed jobs of this commit again once, before it woke you. "
           + _END_TEXT[rec["phase"]]]
    if rec.get("phase") == "failed_again" or rec.get("phase") == "passed":
        if second is None:
            out.append("The tests of the second run could not be read, so they are not compared.")
        elif first or second:
            both, only1, only2 = compare_tests(first, [(p, t) for p, t in second])
            for label, items in (("Failed both times", both), ("Failed only the first time", only1),
                                 ("Failed only the second time", only2)):
                if items:
                    out.append(f"{label}: " + ", ".join(f"{p} {t}" for p, t in sorted(items)[:20]))
    elif first:
        out.append("Failed the first time: " + ", ".join(f"{p} {t}" for p, t in sorted(first)[:20]))
    if rec.get("runner"):
        out.append("Runner faults the first time: " + "; ".join(
            f"{j}: {ln}"[:160] for j, ln in rec["runner"][:3]))
    return out
