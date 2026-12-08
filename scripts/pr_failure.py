#!/usr/bin/env python3
"""pr_failure.py: why are a cfgms pull request's checks red? (cfgms-tooling #151)

Read only. It reads the pull request, the check runs of its head, the job logs
of the failed jobs, and the same jobs on recent merge-queue / base-branch runs
and on other open pull requests. It writes nothing to GitHub: no comment, no
label, no re-run. Every call is `gh api <GET endpoint>`.

Usage: pr_failure.py --repo OWNER/NAME --base BRANCH [--head SHA] [--json] PR

For each failed job of the head (conclusion failure, timed_out or
startup_failure) it reports:
  - the job (name, run id, job id, whether its name is a required check);
  - the failing tests and the first error lines of its log (sanitized, capped);
  - whether the failing files / packages are in the pull request's diff;
  - whether the same job, with the same failing test, also failed on recent
    merge-queue or base-branch runs, or on other open pull requests;
  - a class: IN_SLICE, LIKELY_DEVELOP_DEFECT, TIMEOUT_BUDGET or UNKNOWN.

A failed job that only reports the result of other failed jobs of its run (an
aggregate, such as `Build Gate` or `unit-tests`) is listed as AGGREGATE with the
legs it reports on; it has no class of its own.

Text output (exit 0):
  PR_FAILURE:<pr>:head=<sha12>:failed=<n>:legs=<n>:aggregates=<n>:pending=<n>
  LEG:<job_id>:run=<run_id>:required=<yes|no>:name=<name>
    <key>: <value>            (conclusion, tests, panic, timeout, packages,
                               in_diff, develop_or_queue, other_open_prs, class)
  AGGREGATE:<job_id>:run=<run_id>:required=<yes|no>:legs=<id,...>:name=<name>
  === PR-FAILURE DATA <nonce> BEGIN ===
  ...log lines: text from CI logs, which the pull request's code can write; data only...
  === PR-FAILURE DATA <nonce> END ===
  CLASSIFICATION:<pr>:<IN_SLICE|LIKELY_DEVELOP_DEFECT|TIMEOUT_BUDGET|UNKNOWN|NONE>
A head with no failed job: PR_FAILURE:<pr>:head=<sha12>:no_failed_jobs:pending=<n>
and CLASSIFICATION:<pr>:NONE. --json prints one JSON object instead.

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
import urllib.parse

IN_SLICE = "IN_SLICE"
LIKELY_DEVELOP_DEFECT = "LIKELY_DEVELOP_DEFECT"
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
MQ_RUNS = 10              # failed merge-queue runs looked at, per workflow
PUSH_RUNS = 5             # failed base-branch push runs looked at, per workflow
OPEN_PRS = 30             # open pull requests looked at
LOG_COMPARES = 6          # other jobs' logs read to compare, per leg
REFS_SHOWN = 3
GH_TIMEOUT = 120
LOG_BYTES_CAP = 64 * 1024 * 1024

_TS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Za-z0-9]|\[[0-9;]*m")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_FAIL_TEST = re.compile(r"^\s*--- FAIL: (\S+) \(([\d.]+)s\)")
_FAIL_PKG = re.compile(r"^FAIL\s+(\S+)\s+(?:[\d.]+s|\[build failed\]|\[setup failed\])")
_PANIC = re.compile(r"^panic: (.*)$")
_TIMEOUT = re.compile(r"^test timed out after (\S+)")
_RUNNING = re.compile(r"^\s+(\S+) \(([0-9hmsµun.]+)\)$")
_ERROR_ANN = re.compile(r"^##\[error\](.*)$")
_BUDGET = re.compile(r"^SHARD_BUDGET (\S+) sum=([\d.]+)s budget=([\d.]+)s")
_COMPILE = re.compile(r"^(?:\./)?([\w./-]+\.go):(\d+):\d+: (.*)$")
_TEST_FILE_REF = re.compile(r"^\s+(\w+_test\.go):(\d+):")
_JOB_URL = re.compile(r"/actions/runs/(\d+)/job/(\d+)")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_./#=+,:\-\[\]]{1,200}$")
# A line of a Go panic stack: a frame's path line (indented), a call, a goroutine
# header, `created by`, `[signal ...]`, a blank line or `exit status N`.
_STACK_LINE = re.compile(r"^(?:\s|goroutine \d+ \[|created by |\[signal |exit status \d+$|$|[\w./*()\-\[\]{}]+\(.*\)$)")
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

    def lines(self, endpoint):
        """The text lines of a job log, read as a stream (a log can be many MB)."""
        try:
            p = subprocess.Popen(["gh", "api", endpoint, "--allow-escape-sequences"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            raise GhError(type(e).__name__)
        read = 0
        try:
            for raw in p.stdout:
                read += len(raw)
                if read > LOG_BYTES_CAP:
                    break
                yield raw.decode("utf-8", "replace")
        finally:
            if p.poll() is None:
                p.kill()
            p.stdout.close()
            rc = p.wait()
        if rc not in (0, -9) and read == 0:
            raise GhError("log read exit %d" % rc)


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


def top_test(name):
    return name.split("/", 1)[0]


class LogFacts:
    def __init__(self):
        self.tests = []          # [{name, secs, details: [line]}]
        self.unsafe_tests = 0
        self.panics = []         # [{message, frames: [{func, file, line}]}]
        self.timeout = None      # {after, running: [[name, secs]]}
        self.packages = []       # failed packages, repo-relative dirs
        self.files = []          # repo-relative files named in failures
        self.test_file_refs = []  # bare `x_test.go` names
        self.budget = None       # {shard, sum, budget}
        self.job_timeout = False
        self.excerpt = []        # sanitized lines for the report
        self.read_error = None

    def top_tests(self):
        names = [top_test(t["name"]) for t in self.tests]
        if self.timeout_kind() == "hung":
            names += [top_test(n) for n, s in self.timeout["running"] if s is not None and s >= HUNG_TEST_SECS]
        out = []
        for n in names:
            if n not in out:
                out.append(n)
        return out

    def panic_func(self):
        for p in self.panics:
            if p.get("timeout"):
                continue
            for fr in p["frames"]:
                return fr["func"]
        return None

    def timeout_kind(self):
        """None, "budget" (the shard ran out of time) or "hung" (one test ran long)."""
        if self.timeout is not None:
            secs = [s for _, s in self.timeout["running"] if s is not None]
            if secs and max(secs) >= HUNG_TEST_SECS:
                return "hung"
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
        return bool(self.tests or self.panics or self.timeout or self.files or self.job_timeout)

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
            "read_error": self.read_error,
        }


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
        if path not in facts.files:
            facts.files.append(path)

    def pkg_dir(pkg):
        if pkg == module:
            return "."
        if pkg.startswith(mod_prefix):
            return pkg[len(mod_prefix):]
        return None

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
                    and not line.lstrip().startswith(("=== ", "--- ")):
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
                        nm = safe_name(m.group(1))
                        if nm:
                            facts.timeout["running"].append([nm, go_duration(m.group(2))])
                        state = ("panic", p, n + 1, line, True)
                        continue
                    running = False
                if line.strip() == "running tests:" and p.get("timeout"):
                    state = ("panic", p, n + 1, line, True)
                    continue
                m = repo_path.search(line)
                if m and line[:1] in (" ", "\t"):
                    fn = prev.strip()
                    if fn.endswith(")") and "(" in fn:
                        fn = fn[:fn.rfind("(")]
                    if fn.startswith(mod_prefix):
                        fn = fn[len(mod_prefix):]
                    fr = {"func": sanitize(fn, 160), "file": m.group(1).replace("\\", "/"), "line": int(m.group(2))}
                    if len(p["frames"]) < 20:
                        p["frames"].append(fr)
                    add_file(fr["file"])
                state = ("panic", p, n + 1, line, running)
                continue
        m = _FAIL_TEST.match(line)
        if m:
            name = safe_name(m.group(1))
            if name is None:
                facts.unsafe_tests += 1
                add_excerpt(line)
                continue
            t = {"name": name, "secs": float(m.group(2)), "details": []}
            if len(facts.tests) < 200:
                facts.tests.append(t)
            add_excerpt(line)
            state = ("test", t, 0)
            continue
        m = _PANIC.match(line)
        if m:
            p = {"message": sanitize(m.group(1), 200), "frames": []}
            tm = _TIMEOUT.match(m.group(1))
            if tm:
                p["timeout"] = True
                if facts.timeout is None:
                    facts.timeout = {"after": sanitize(tm.group(1), 20), "running": []}
            facts.panics.append(p)
            add_excerpt(line)
            state = ("panic", p, 0, line, False)
            continue
        m = _FAIL_PKG.match(line)
        if m:
            d = pkg_dir(m.group(1))
            if d and d not in facts.packages:
                facts.packages.append(d)
            add_excerpt(line)
            continue
        m = _BUDGET.match(line)
        if m:
            facts.budget = {"shard": sanitize(m.group(1), 80), "sum": float(m.group(2)), "budget": float(m.group(3))}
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
                add_excerpt(line)
            continue
        if "\u274c" in line:
            add_excerpt(line)
            continue
        m = _COMPILE.match(line)
        if m and "/pkg/mod/" not in m.group(1) and not m.group(1).startswith("/"):
            add_file(m.group(1))
            add_excerpt(line)
            continue
    return facts


# --- diff -----------------------------------------------------------------

def in_diff(facts, files):
    """Where the failure meets the diff: level "file", "package" or "none"."""
    names = set()
    for f in files:
        if f.get("filename"):
            names.add(f["filename"])
        if f.get("previous_filename"):
            names.add(f["previous_filename"])
    diff_dirs = {os.path.dirname(n) or "." for n in names}
    hits = [f for f in facts.files if f in names]
    for base in facts.test_file_refs:
        for d in facts.dirs():
            cand = base if d == "." else d + "/" + base
            if cand in names and cand not in hits:
                hits.append(cand)
    test_hits = []
    for t in facts.top_tests():
        pat = re.compile(r"^(?:[+-]|@@.*@@).*\bfunc %s\(" % re.escape(t), re.M)
        for f in files:
            if f.get("patch") and pat.search(f["patch"]):
                test_hits.append({"test": t, "file": f["filename"]})
                break
    pkg_hits = [d for d in facts.dirs() if d in diff_dirs]
    outside = [f for f in facts.files if f not in names]
    level = "file" if (hits or test_hits) else ("package" if pkg_hits else "none")
    return {"level": level, "files": hits, "tests": test_hits, "packages": pkg_hits,
            "files_not_in_diff": outside[:10]}


# --- compare --------------------------------------------------------------

def same_failure(a, b):
    """How job log b's failure matches job log a's."""
    ta, tb = set(a.top_tests()), set(b.top_tests())
    common = sorted(ta & tb)
    if common:
        return "same_test", common
    pa, pb = a.panic_func(), b.panic_func()
    if pa and pa == pb:
        return "same_panic", [pa]
    if a.timeout_kind() == "budget" and b.timeout_kind() == "budget":
        return "same_timeout", []
    return "job_only", []


# --- classify -------------------------------------------------------------

MATCHES = ("same_test", "same_panic", "same_timeout")


def _matched(refs):
    """Refs whose log shows the same failure (not only the same job failing)."""
    return [r for r in refs if r["match"] in MATCHES]


def classify_leg(facts, diff, develop_refs, pr_refs):
    """(class, reason) for one failed leg."""
    named = bool(facts.tests) or (facts.panic_func() is not None) or facts.timeout_kind() == "hung"
    if facts.timeout_kind() == "budget" and not facts.tests and facts.panic_func() is None:
        return TIMEOUT_BUDGET, "the job ran out of time with no test running long"
    if _matched(develop_refs):
        return LIKELY_DEVELOP_DEFECT, "the same failure is on a merge-queue or base-branch run"
    if diff["level"] == "file":
        return IN_SLICE, "a failing file or test is in the diff"
    if _matched(pr_refs):
        return LIKELY_DEVELOP_DEFECT, "the same failure is on another open pull request, and no failing file is in the diff"
    if facts.read_error:
        return UNKNOWN, "the job log could not be read"
    if diff["level"] == "package":
        return UNKNOWN, "a failing package has files in the diff, but no failing file is in it, and the failure is not seen elsewhere"
    if not named and not facts.has_signal():
        return UNKNOWN, "no failing test, panic or file found in the log"
    return UNKNOWN, "no failing file in the diff, and the failure is not seen elsewhere"


def overall(classes):
    if not classes:
        return NONE
    for c in (IN_SLICE, UNKNOWN, LIKELY_DEVELOP_DEFECT, TIMEOUT_BUDGET):
        if c in classes:
            return c
    return UNKNOWN


# --- GitHub reads ---------------------------------------------------------

class Report:
    def __init__(self, gh, repo, base, pr, head=None, module=DEFAULT_MODULE):
        self.gh = gh
        self.repo = repo
        self.base = base
        self.pr = pr
        self.head = head
        self.module = module
        self.repo_name = repo.split("/", 1)[1]
        self.notes = []
        self._logs = {}
        self._run_jobs = {}
        self._open_prs = None

    def api(self, path):
        return "repos/%s/%s" % (self.repo, path)

    def log_facts(self, job_id):
        if job_id not in self._logs:
            try:
                facts = parse_log(self.gh.lines(self.api("actions/jobs/%d/logs" % job_id)),
                                  self.repo_name, self.module)
            except GhError as e:
                facts = LogFacts()
                facts.read_error = str(e)
            self._logs[job_id] = facts
        return self._logs[job_id]

    def paged(self, path, key=None, cap_pages=10):
        out = []
        sep = "&" if "?" in path else "?"
        for page in range(1, cap_pages + 1):
            data = self.gh.json(self.api("%s%sper_page=100&page=%d" % (path, sep, page)))
            items = data.get(key, []) if key else data
            if not isinstance(items, list):
                break
            out.extend(items)
            if len(items) < 100:
                break
        return out

    def required_contexts(self):
        try:
            rules = self.gh.json(self.api("rules/branches/%s" % urllib.parse.quote(self.base, safe="")))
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
        if run_id not in self._run_jobs:
            try:
                data = self.gh.json(self.api("actions/runs/%d/jobs?filter=latest&per_page=100" % run_id))
                self._run_jobs[run_id] = data.get("jobs") or []
            except GhError:
                self._run_jobs[run_id] = None
        return self._run_jobs[run_id]

    def compare(self, leg_facts, job_id):
        other = self.log_facts(job_id)
        if other.read_error:
            return "log_unreadable", []
        return same_failure(leg_facts, other)

    def develop_refs(self, name, run_id, facts):
        """Failed merge-queue and base-branch runs of the leg's workflow with the same job failed."""
        refs, checked = [], 0
        try:
            run = self.gh.json(self.api("actions/runs/%d" % run_id))
            wid = int(run["workflow_id"])
        except (GhError, KeyError, TypeError, ValueError):
            self.notes.append("workflow of run %d unreadable" % run_id)
            return refs, None
        runs = []
        own = "/pr-%d-" % self.pr
        try:
            mq = self.gh.json(self.api("actions/workflows/%d/runs?event=merge_group&status=failure&per_page=%d" % (wid, MQ_RUNS)))
            for r in (mq.get("workflow_runs") or [])[:MQ_RUNS]:
                if own not in (r.get("head_branch") or ""):
                    runs.append(("merge_queue", r))
        except GhError as e:
            self.notes.append("merge-queue runs unreadable: %s" % e)
        try:
            push = self.gh.json(self.api("actions/workflows/%d/runs?branch=%s&event=push&status=failure&per_page=%d"
                                         % (wid, urllib.parse.quote(self.base, safe=""), PUSH_RUNS)))
            for r in (push.get("workflow_runs") or [])[:PUSH_RUNS]:
                runs.append(("base_push", r))
        except GhError as e:
            self.notes.append("base-branch runs unreadable: %s" % e)
        compares = 0
        for kind, r in runs:
            jobs = self.run_jobs(int(r["id"]))
            checked += 1
            if not jobs:
                continue
            for j in jobs:
                if j.get("name") == name and (j.get("conclusion") or "").lower() in FAILED_CONCLUSIONS:
                    if compares < LOG_COMPARES:
                        match, common = self.compare(facts, int(j["id"]))
                        compares += 1
                    else:
                        match, common = "not_compared", []
                    m = re.search(r"/pr-(\d+)-", r.get("head_branch") or "")
                    refs.append({"kind": kind, "run_id": int(r["id"]), "job_id": int(j["id"]),
                                 "pr": int(m.group(1)) if m else None, "match": match, "common": common,
                                 "created_at": r.get("created_at")})
        return refs, checked

    def open_prs(self):
        if self._open_prs is None:
            try:
                data = self.gh.json(self.api("pulls?state=open&base=%s&per_page=%d&sort=updated&direction=desc"
                                             % (urllib.parse.quote(self.base, safe=""), OPEN_PRS)))
                self._open_prs = [p for p in data if p.get("number") != self.pr][:OPEN_PRS]
            except GhError as e:
                self.notes.append("open pull requests unreadable: %s" % e)
                self._open_prs = []
        return self._open_prs

    def pr_refs(self, name, facts):
        refs, compares = [], 0
        prs = self.open_prs()
        for p in prs:
            sha = (p.get("head") or {}).get("sha")
            if not sha:
                continue
            try:
                data = self.gh.json(self.api("commits/%s/check-runs?check_name=%s&per_page=10"
                                             % (sha, urllib.parse.quote(name, safe=""))))
            except GhError:
                continue
            for c in data.get("check_runs") or []:
                if c.get("name") != name or (c.get("conclusion") or "").lower() not in FAILED_CONCLUSIONS:
                    continue
                m = _JOB_URL.search(c.get("details_url") or "")
                if not m:
                    continue
                if compares < LOG_COMPARES:
                    match, common = self.compare(facts, int(m.group(2)))
                    compares += 1
                else:
                    match, common = "not_compared", []
                refs.append({"pr": p.get("number"), "run_id": int(m.group(1)), "job_id": int(m.group(2)),
                             "match": match, "common": common})
                break
        return refs, len(prs)

    def build(self):
        try:
            pr = self.gh.json(self.api("pulls/%d" % self.pr))
            head = self.head or pr["head"]["sha"]
        except (GhError, KeyError, TypeError) as e:
            raise ReportFailed("pr_read", str(e))
        try:
            checks = self.paged("commits/%s/check-runs" % head, key="check_runs")
        except GhError as e:
            raise ReportFailed("checks_read", str(e))
        try:
            files = self.paged("pulls/%d/files" % self.pr, cap_pages=30)
        except GhError as e:
            files = []
            self.notes.append("diff unreadable: %s" % e)
        required = self.required_contexts()

        pending = sum(1 for c in checks if c.get("status") != "completed")
        failed = [c for c in checks if (c.get("conclusion") or "").lower() in FAILED_CONCLUSIONS]
        jobs = []
        for c in failed:
            m = _JOB_URL.search(c.get("details_url") or "")
            actions = ((c.get("app") or {}).get("slug") == "github-actions") and m
            jobs.append({
                "job_id": int(m.group(2)) if actions else int(c.get("id") or 0),
                "run_id": int(m.group(1)) if actions else None,
                "name": sanitize(c.get("name") or "", 200),
                "raw_name": c.get("name") or "",
                "conclusion": c.get("conclusion"),
                "required": (c.get("name") or "") in required,
                "actions": bool(actions),
            })
        for j in jobs:
            j["facts"] = self.log_facts(j["job_id"]) if j["actions"] else None

        legs, aggregates = [], []
        for j in jobs:
            (aggregates if _is_aggregate_like(j, jobs) else legs).append(j)
        for j in list(aggregates):
            j["legs"] = [o["job_id"] for o in legs if o["run_id"] == j["run_id"]]
            if not j["legs"]:
                # no failed job of its run has a signal either: report it as a leg
                aggregates.remove(j)
                legs.append(j)

        for j in legs:
            f = j["facts"]
            if f is None:
                j["diff"] = {"level": "none", "files": [], "tests": [], "packages": [], "files_not_in_diff": []}
                j["develop_refs"], j["develop_checked"] = [], 0
                j["pr_refs"], j["prs_checked"] = [], 0
                j["class"], j["reason"] = UNKNOWN, "not a GitHub Actions job: no log to read"
                continue
            j["diff"] = in_diff(f, files)
            j["develop_refs"], j["develop_checked"] = self.develop_refs(j["raw_name"], j["run_id"], f)
            j["pr_refs"], j["prs_checked"] = self.pr_refs(j["raw_name"], f)
            j["class"], j["reason"] = classify_leg(f, j["diff"], j["develop_refs"], j["pr_refs"])
        return {
            "pr": self.pr,
            "head": head,
            "head_is_pr_head": head == (pr.get("head") or {}).get("sha"),
            "state": pr.get("state"),
            "failed": len(jobs),
            "pending": pending,
            "legs": legs,
            "aggregates": aggregates,
            "classification": overall([j["class"] for j in legs]) if jobs else NONE,
            "notes": self.notes,
        }


def _is_aggregate_like(job, jobs):
    """True when job reports only on other failed jobs of its run (no signal of its own)."""
    f = job["facts"]
    others = [o for o in jobs if o is not job and o["run_id"] is not None and o["run_id"] == job["run_id"]]
    return bool(job["actions"] and others and f is not None and not f.has_signal() and not f.read_error)


class ReportFailed(Exception):
    def __init__(self, step, detail):
        super().__init__(step)
        self.step = step
        self.detail = detail


# --- output ---------------------------------------------------------------

def _refs_text(refs, checked, what):
    if checked is None:
        return "unreadable"
    matched = _matched(refs)
    parts = ["%d with this job failed, of %d %s read" % (len(refs), checked, what)]
    if refs:
        shown = []
        for r in (matched or refs)[:REFS_SHOWN]:
            where = ("#%d " % r["pr"]) if r.get("pr") else ""
            common = (" " + ",".join(r["common"][:3])) if r.get("common") else ""
            shown.append("%sjob %d %s%s" % (where, r["job_id"], r["match"], common))
        parts.append("; ".join(shown))
    return ": ".join(parts) if len(parts) > 1 else parts[0]


def render_text(rep):
    out = []
    pr, head = rep["pr"], rep["head"]
    if not rep["failed"]:
        out.append("PR_FAILURE:%d:head=%s:no_failed_jobs:pending=%d" % (pr, head[:12], rep["pending"]))
        for n in rep["notes"]:
            out.append("  note: %s" % sanitize(n, 200))
        out.append("CLASSIFICATION:%d:%s" % (pr, NONE))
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
            tests = [t["name"] for t in f.tests][:TESTS_PER_LEG]
            out.append("  tests: %s" % (", ".join(tests) if tests else "none named"))
            if f.unsafe_tests:
                out.append("  tests_unprintable: %d" % f.unsafe_tests)
            pf = f.panic_func()
            if pf:
                fr = next(fr for p in f.panics if not p.get("timeout") for fr in p["frames"])
                out.append("  panic: %s (%s:%d)" % (pf, fr["file"], fr["line"]))
            elif any(not p.get("timeout") for p in f.panics):
                out.append("  panic: yes (no frame in this repository)")
            if f.timeout is not None:
                run = ", ".join("%s (%s)" % (n, _secs(s)) for n, s in f.timeout["running"][:5]) or "none listed"
                out.append("  timeout: after %s, %s; running: %s" % (f.timeout["after"], f.timeout_kind(), run))
            elif f.job_timeout:
                out.append("  timeout: the job exceeded its time limit")
            if f.budget:
                b = f.budget
                over = "over" if b["sum"] > b["budget"] else "within"
                out.append("  shard_budget: %s sum=%.1fs budget=%.0fs (%s)" % (b["shard"], b["sum"], b["budget"], over))
            if f.packages:
                out.append("  packages: %s" % ", ".join(f.packages[:10]))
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
        out.append("  develop_or_queue: %s" % _refs_text(j["develop_refs"], j["develop_checked"], "failed runs"))
        out.append("  other_open_prs: %s" % _refs_text(j["pr_refs"], j["prs_checked"], "pull requests"))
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
        for ln in [head_line] + f.excerpt:
            if len(ln) + 1 > budget:
                out.append("[data cut at %d characters]" % DATA_CAP)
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
        for k in ("diff", "develop_refs", "develop_checked", "pr_refs", "prs_checked", "class", "reason", "legs"):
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
    ap.add_argument("--base", default=os.environ.get("CFGMS_BASE_BRANCH") or "develop")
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
