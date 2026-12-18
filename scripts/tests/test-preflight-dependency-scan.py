#!/usr/bin/env python3
"""
Tests: the preflight reports whether develop's dependency scans are red on an
advisory (cfg-is/cfgms-tooling#165).

`develop_dependency_scan` reads the newest completed schedule or
workflow_dispatch run of security-scan.yml, docker-security.yml and
dependency-pin-check.yml on develop, classifies each scan job as `findings`,
`infrastructure`, `green` or `no_run`, and lists the open advisories. A scan
that is red for an infrastructure reason goes to `degraded_reasons` and never
sets `advisory_red`.

Every REST answer here is recorded (shapes from runs 48410301142 and
48674199500, job 148683731460 and alert 1675); no test calls GitHub.

Run: python3 scripts/tests/test-preflight-dependency-scan.py
"""
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PREFLIGHT_PATH = os.path.join(SCRIPT_DIR, "..", "po-cycle-preflight.py")
# The base branch the scan reads (CFGMS_BASE_BRANCH, default main).
BASE = os.environ.get("CFGMS_BASE_BRANCH") or "main"
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)


def _load_preflight():
    spec = importlib.util.spec_from_file_location("preflight", PREFLIGHT_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


REPO = "repos/cfg-is/cfgms"
ESC = "\x1b"

# Run ids per workflow file (recorded ids, for the degraded_reasons lines).
RUN_IDS = {
    "security-scan.yml": 48410301142,
    "docker-security.yml": 48674199500,
    "dependency-pin-check.yml": 48434751471,
}

# Every job of each workflow's run that the tests use, with the steps of each.
STEPS = {
    "trivy-scan (scan)": ["Set up job", "Install Trivy", "Run Trivy Scan",
                          "Upload SARIF", "Fail on security findings"],
    "trivy-scan (schedule)": ["Set up job", "Check scan result"],
    "nancy-scan": ["Set up job", "Set up Go", "Run Nancy Scan"],
    "secret-scan": ["Set up job", "Run gitleaks"],
    "Scan Controller Image": ["Set up job", "Build image", "Run Trivy vulnerability scanner",
                              "Upload Trivy results to GitHub Security tab"],
    "Scan Steward Image": ["Set up job", "Build image", "Run Trivy vulnerability scanner",
                           "Upload Trivy results to GitHub Security tab"],
    "Container Security Summary": ["Set up job", "Summary"],
    "Weekly Dependency CVE Scan": ["Set up job", "Set up Go",
                                   "Scan dependency graph for known vulnerabilities"],
}

WORKFLOW_JOBS = {
    "security-scan.yml": ["trivy-scan (scan)", "trivy-scan (schedule)", "nancy-scan", "secret-scan"],
    "docker-security.yml": ["Scan Controller Image", "Scan Steward Image",
                            "Container Security Summary"],
    "dependency-pin-check.yml": ["Weekly Dependency CVE Scan"],
}

JOB_IDS = {name: 148683700000 + i for i, name in enumerate(STEPS)}


def _job(name, conclusion="success", failed=(), job_id=None):
    """A job object as `actions/runs/<id>/jobs` returns it (fields used)."""
    steps = []
    for n, step in enumerate(STEPS[name], start=1):
        c = "failure" if step in failed else "success"
        steps.append({"name": step, "status": "completed", "conclusion": c, "number": n})
    return {"id": job_id or JOB_IDS[name], "name": name, "status": "completed",
            "conclusion": conclusion, "steps": steps}


def _run(run_id, event="schedule", created="2026-12-10T23:37:45Z", sha="693bd48e" * 5,
         conclusion="success"):
    return {"id": run_id, "event": event, "status": "completed", "conclusion": conclusion,
            "head_branch": BASE, "head_sha": sha, "created_at": created}


def _trivy_image_log(fatal=False):
    lines = [
        "2026-12-10T23:40:39.1152565Z 2026-12-10T23:40:39Z\tINFO\t[vulndb] Need to update DB",
        "2026-12-10T23:40:39.1152933Z 2026-12-10T23:40:39Z\tINFO\t[vulndb] Downloading vulnerability DB...",
    ]
    if fatal:
        lines.append("2026-12-10T23:40:43.4372154Z 2026-12-10T23:40:43Z\tFATAL\tFatal error\t"
                     "init error: DB error: failed to download vulnerability DB: "
                     "database download error: OCI repository error")
    else:
        lines += [
            "2026-12-10T23:40:45.4440736Z 2026-12-10T23:40:45Z\tINFO\tDetected OS\tfamily=\"alpine\"",
            "2026-12-10T23:40:45.4451037Z 2026-12-10T23:40:45Z\tINFO\t[gobinary] Detecting vulnerabilities...",
            "2026-12-10T23:40:46.0000000Z usr/local/bin/controller (gobinary)",
            "2026-12-10T23:40:46.0000001Z Total: 3 (UNKNOWN: 3, LOW: 0, MEDIUM: 0, HIGH: 0, CRITICAL: 0)",
        ]
    return "\n".join(lines) + "\n"


def _nancy_table(vulnerable):
    # Nancy v2.1.1 colours the count (seen on job 148683731460).
    return "\n".join([
        "2026-12-09T21:32:53.0392993Z ┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓",
        "2026-12-09T21:32:53.0401660Z ┃ Summary                       ┃",
        "2026-12-09T21:32:53.0402070Z ┣━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━┫",
        "2026-12-09T21:32:53.0402353Z ┃ Audited Dependencies    ┃ 114 ┃",
        "2026-12-09T21:32:53.0402643Z ┣━━━━━━━━━━━━━━━━━━━━━━━━━╋━━━━━┫",
        f"2026-12-09T21:32:53.0402908Z ┃ Vulnerable Dependencies ┃ {ESC}[1;31m{vulnerable}{ESC}[0m   ┃",
        "2026-12-09T21:32:53.0403193Z ┣━━━━━━━━━━━━━━━━━━━━━━━━━╋━━━━━┫",
        f"2026-12-09T21:32:53.0403447Z ┃ Ignored Vulnerabilities ┃ {ESC}[1;33m1{ESC}[0m   ┃",
        "2026-12-09T21:32:53.0403723Z ┗━━━━━━━━━━━━━━━━━━━━━━━━━┻━━━━━┛",
    ]) + "\n"


def _nancy_vulnerable(ts, coordinate, title):
    """One vulnerable package as Nancy v2.1.1 prints it (auditlogtextformatter.go
    logVulnerablePackage): the coordinate alone in bold red, the count line in
    red (with its trailing space), then a bold table per vulnerability."""
    return [
        f"{ts}1Z {ESC}[1;31m{coordinate}{ESC}[0m",
        f"{ts}2Z {ESC}[31m1 known vulnerabilities affecting installed version{ESC}[0m ",
        f"{ts}3Z ┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓",
        f"{ts}4Z ┃ {ESC}[31m{title}{ESC}[0m ┃",
        f"{ts}5Z ┣━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┫",
        f"{ts}6Z ┃ Description        ┃ A crafted input can exhaust memory.                         ┃",
        f"{ts}7Z ┣━━━━━━━━━━━━━━━━━━━━╋━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┫",
        f"{ts}8Z ┃ OSS Index ID       ┃ CVE-2026-1111                                               ┃",
        f"{ts}9Z ┗━━━━━━━━━━━━━━━━━━━━┻━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┛",
    ]


def _nancy_findings_log():
    lines = [
        # Non-vulnerable packages (logPackage): bare coordinates in bold green
        # with no count line after them; not advisories.
        f"2026-12-09T21:32:51.0000001Z {ESC}[1;32mpkg:golang/github.com/google/uuid@v1.6.0{ESC}[0m",
        f"2026-12-09T21:32:51.0000002Z {ESC}[1;32mpkg:golang/gopkg.in/yaml.v3@v3.0.1{ESC}[0m",
        "2026-12-09T21:32:51.0000003Z ",
        "2026-12-09T21:32:51.0000004Z 112 Non Vulnerable Packages",
        "2026-12-09T21:32:51.0000005Z ",
    ]
    lines += _nancy_vulnerable("2026-12-09T21:32:52.000000", "pkg:golang/golang.org/x/net@v0.47.0",
                               "[CVE-2026-1111] Uncontrolled Resource Consumption")
    # A vulnerability title row that quotes a coordinate: not an advisory.
    lines += _nancy_vulnerable("2026-12-09T21:32:52.100000", "pkg:golang/github.com/quic-go/quic-go@v0.57.1",
                               "[CVE-2026-2222] Bypass when used with pkg:golang/evil.example/forged@v9.9.9")
    lines += ["2026-12-09T21:32:52.9000000Z ", "2026-12-09T21:32:52.9000001Z 2 Vulnerable Packages",
              "2026-12-09T21:32:52.9000002Z "]
    return "\n".join(lines) + "\n" + _nancy_table(2)


def _nancy_token_log():
    return ("2026-12-09T21:32:42.0558257Z   GUIDE_TOKEN: ***\n"
            "2026-12-09T21:32:43.0000000Z ❌ Error: GUIDE_TOKEN is not configured. "
            "make security-deps needs a Sonatype Guide bearer token.\n"
            "2026-12-09T21:32:43.0000001Z make: *** [Makefile:812: security-deps] Error 1\n"
            "2026-12-09T21:32:43.0000002Z ##[error]Process completed with exit code 2.\n")


def _alert(number, category, text):
    return {"number": number, "state": "open", "tool": {"name": "Trivy"},
            "rule": {"id": "CVE-2026-97053"},
            "most_recent_instance": {"ref": f"refs/heads/{BASE}", "category": category,
                                     "message": {"text": text}}}


STDLIB_TEXT = ("Package: stdlib\nInstalled Version: v1.27.4\nVulnerability CVE-2026-97053\n"
               "Severity: UNKNOWN\nFixed Version: 1.26.12, 1.27.5\n"
               "Link: [CVE-2026-97053](https://avd.aquasec.com/nvd/cve-2026-97053)")
MISCONFIG_TEXT = ("Artifact: cmd/steward/Dockerfile\nType: dockerfile\n"
                  "Vulnerability DS-0026\nSeverity: LOW\nMessage: Add HEALTHCHECK instruction")


class FakeGh:
    """Answers the REST calls of the dependency-scan reader from recorded data.

    `runs[file]` is the run list of a workflow file (default: one schedule
    run); `jobs[file]` the jobs of its run (default: every job green);
    `logs[job_id]` a job log; `alerts` the open Trivy alerts (pages of 100).
    `fail` maps a path fragment to what that call gives: an Exception (gh
    failed) or a value (for example a non-JSON string).
    """

    def __init__(self, runs=None, jobs=None, logs=None, alerts=None, fail=None, seconds_per_call=0):
        self.runs = runs or {}
        self.jobs = jobs or {}
        self.logs = logs or {}
        self.alerts = alerts or []
        self.fail = fail or {}
        self.calls = []
        self.argv = []  # every call's full argument list
        # A fake clock: each call takes `seconds_per_call` (the reader's deadline).
        self.now = 0.0
        self.seconds_per_call = seconds_per_call

    def __call__(self, *args, check=True):
        path = next(a for a in args if str(a).startswith("repos/"))
        self.calls.append(path)
        self.argv.append(args)
        self.now += self.seconds_per_call
        for frag, ans in self.fail.items():
            if frag in path:
                if isinstance(ans, Exception):
                    if check:
                        raise ans
                    return None
                return ans
        if "graphql" in args:
            raise AssertionError("dependency scan must use REST only")
        for wf in RUN_IDS:
            if path.startswith(f"{REPO}/actions/workflows/{wf}/runs"):
                # A run is red when one of its jobs is (as GitHub reports it).
                red = any(j["conclusion"] != "success" for j in self.jobs.get(wf, []))
                runs = self.runs.get(wf, [_run(RUN_IDS[wf], conclusion="failure" if red else "success")])
                return {"total_count": len(runs), "workflow_runs": runs}
        for wf, run_id in RUN_IDS.items():
            if path.startswith(f"{REPO}/actions/runs/{run_id}/jobs"):
                jobs = self.jobs.get(wf, [_job(n) for n in WORKFLOW_JOBS[wf]])
                return {"total_count": len(jobs), "jobs": jobs}
        if path.startswith(f"{REPO}/actions/jobs/") and path.endswith("/logs"):
            job_id = int(path.split("/")[-2])
            if job_id not in self.logs:
                raise AssertionError(f"unexpected log read for job {job_id}")
            return self.logs[job_id]
        if path.startswith(f"{REPO}/code-scanning/alerts"):
            page = 1
            for part in path.split("?", 1)[1].split("&"):
                if part.startswith("page="):
                    page = int(part[5:])
            return self.alerts[(page - 1) * 100:page * 100]
        raise AssertionError(f"unexpected gh call: {args}")


def _security_jobs(**over):
    """security-scan.yml jobs, every one green unless named in `over`."""
    return [over.get(n) or _job(n) for n in WORKFLOW_JOBS["security-scan.yml"]]


def _docker_jobs(**over):
    return [over.get(n) or _job(n) for n in WORKFLOW_JOBS["docker-security.yml"]]


class DependencyScanTest(unittest.TestCase):
    def setUp(self):
        self.pf = _load_preflight()
        # Each test has its own empty cache directory (cache_dir() honours it).
        self.cache = tempfile.mkdtemp(prefix="pf-depscan-")
        self._old_cache_env = os.environ.get("PO_CACHE_DIR")
        os.environ["PO_CACHE_DIR"] = self.cache

    def tearDown(self):
        if self._old_cache_env is None:
            os.environ.pop("PO_CACHE_DIR", None)
        else:
            os.environ["PO_CACHE_DIR"] = self._old_cache_env
        shutil.rmtree(self.cache, ignore_errors=True)

    def _cache_file(self):
        return os.path.join(self.cache, "develop-dependency-scan.json")

    def _spoil_cache(self):
        with open(self._cache_file(), "w", encoding="utf-8") as f:
            f.write("{not json")

    def _set_read_at(self, minutes_ago):
        """Set the cache file's read_at to `minutes_ago` (negative: ahead)."""
        with open(self._cache_file(), encoding="utf-8") as f:
            data = json.load(f)
        at = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        data["read_at"] = at.strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(self._cache_file(), "w", encoding="utf-8") as f:
            json.dump(data, f)

    def _scan(self, fake):
        self.pf.gh = fake
        self.pf._depscan_now = lambda: fake.now
        out, degraded = {}, []
        self.pf.apply_develop_dependency_scan(out, degraded)
        return out["develop_dependency_scan"], degraded

    @staticmethod
    def _verdicts(key):
        return {e["job"]: e["verdict"] for e in key["jobs"]}

    def _depscan_lines(self, degraded):
        return [d for d in degraded if "dependency scan" in d]

    def test_reads_the_base_branch(self):
        """The run lists and the alert pages name the base branch, not a
        literal develop; develop is read only when set explicitly."""
        for env, want in ((None, "main"), ("main", "main"), ("develop", "develop")):
            old = os.environ.pop("CFGMS_BASE_BRANCH", None)
            if env is not None:
                os.environ["CFGMS_BASE_BRANCH"] = env
            try:
                shutil.rmtree(self.cache, ignore_errors=True)
                os.makedirs(self.cache)
                fake = FakeGh(runs={wf: [dict(_run(RUN_IDS[wf]), head_branch=want)] for wf in RUN_IDS})
                key, _ = self._scan(fake)
            finally:
                os.environ.pop("CFGMS_BASE_BRANCH", None)
                if old is not None:
                    os.environ["CFGMS_BASE_BRANCH"] = old
            runs = [c for c in fake.calls if "/actions/workflows/" in c]
            alerts = [c for c in fake.calls if "/code-scanning/alerts" in c]
            self.assertTrue(runs and alerts, env)
            self.assertTrue(all(f"?branch={want}&" in c for c in runs), (env, runs))
            self.assertTrue(all(f"ref=refs/heads/{want}&" in c for c in alerts), (env, alerts))
            self.assertNotIn("no_run", self._verdicts(key).values(), env)

    def test_trivy_fs_findings(self):
        job = _job("trivy-scan (scan)", "failure", failed=["Fail on security findings"])
        gate = _job("trivy-scan (schedule)", "failure", failed=["Check scan result"])
        fake = FakeGh(jobs={"security-scan.yml": _security_jobs(
            **{"trivy-scan (scan)": job, "trivy-scan (schedule)": gate})},
            logs={job["id"]: _trivy_image_log(fatal=False)},
            alerts=[_alert(1700, "trivy-vulnerabilities", STDLIB_TEXT)])
        key, degraded = self._scan(fake)
        self.assertEqual(self.pf.classify_dependency_scan_job(
            "trivy-scan (scan)", job, _trivy_image_log(fatal=False)), "findings")
        self.assertEqual(self._verdicts(key)["trivy-scan (scan)"], "findings")
        self.assertIs(key["advisory_red"], True)
        self.assertEqual(self._depscan_lines(degraded), [])

    def test_trivy_fs_fatal_is_infrastructure(self):
        # Run Trivy Scan runs Trivy a second time inside an `if`: a Trivy
        # error there also ends in `Fail on security findings`.
        job = _job("trivy-scan (scan)", "failure", failed=["Fail on security findings"])
        fake = FakeGh(jobs={"security-scan.yml": _security_jobs(**{"trivy-scan (scan)": job})},
                      logs={job["id"]: _trivy_image_log(fatal=True)},
                      alerts=[_alert(1700, "trivy-vulnerabilities", STDLIB_TEXT)])
        key, degraded = self._scan(fake)
        self.assertEqual(self._verdicts(key)["trivy-scan (scan)"], "infrastructure")
        self.assertIs(key["advisory_red"], False)
        self.assertEqual(len(self._depscan_lines(degraded)), 1)
        self.assertEqual(self.pf.classify_dependency_scan_job("trivy-scan (scan)", job), "infrastructure")

    def test_trivy_findings_without_advisory_in_category(self):
        # The image scan failed on findings, but its category holds only a
        # misconfiguration alert: the verdict is still findings (the four
        # verdicts of #165), with no advisory from that category.
        job = _job("Scan Controller Image", "failure", failed=["Run Trivy vulnerability scanner"])
        fake = FakeGh(jobs={"docker-security.yml": _docker_jobs(**{"Scan Controller Image": job})},
                      logs={job["id"]: _trivy_image_log()},
                      alerts=[_alert(1397, "container-controller", MISCONFIG_TEXT),
                              _alert(1676, "container-steward", STDLIB_TEXT)])
        key, degraded = self._scan(fake)
        self.assertEqual(self._verdicts(key)["Scan Controller Image"], "findings")
        self.assertIs(key["advisory_red"], True)
        self.assertEqual(self._depscan_lines(degraded), [])
        self.assertFalse([a for a in key["advisories"] if "container-controller" in a["categories"]])
        out = {"cycle_generated_at": "x", "degraded": False, "degraded_reasons": [],
               "develop_dependency_scan": key}
        self.assertEqual(self.pf.build_summary(out, "/nonexistent")["develop_dependency_scan"],
                         {"advisory_red": True, "red_jobs": ["Scan Controller Image"]})

    def test_trivy_findings_stand_when_alerts_unread(self):
        job = _job("Scan Controller Image", "failure", failed=["Run Trivy vulnerability scanner"])
        fake = FakeGh(jobs={"docker-security.yml": _docker_jobs(**{"Scan Controller Image": job})},
                      logs={job["id"]: _trivy_image_log()},
                      fail={"code-scanning/alerts": RuntimeError("gh api failed (rc=1): HTTP 502")})
        key, degraded = self._scan(fake)
        self.assertEqual(self._verdicts(key)["Scan Controller Image"], "findings")
        self.assertIs(key["advisory_red"], True)
        self.assertEqual(key["advisories"], [])
        lines = self._depscan_lines(degraded)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("code-scanning/alerts", lines[0])

    def test_deadline_overrun(self):
        # Each read takes 50 s against a 120 s budget: the trivy findings job's
        # log is read at 150 s, so the reads after it are skipped.
        job = _job("trivy-scan (scan)", "failure", failed=["Fail on security findings"])
        nancy = _job("Weekly Dependency CVE Scan", "failure",
                     failed=["Scan dependency graph for known vulnerabilities"])
        fake = FakeGh(jobs={"security-scan.yml": _security_jobs(**{"trivy-scan (scan)": job}),
                            "dependency-pin-check.yml": [nancy]},
                      logs={job["id"]: _trivy_image_log(), nancy["id"]: _nancy_findings_log()},
                      alerts=[_alert(1700, "trivy-vulnerabilities", STDLIB_TEXT)],
                      seconds_per_call=50)
        key, degraded = self._scan(fake)
        self.assertIs(key["advisory_red"], False)
        self.assertTrue(any("budget" in d for d in degraded), degraded)
        self.assertLessEqual(len(fake.calls), 4, fake.calls)

    def test_nancy_pairs_capped(self):
        rows = "\n".join(
            f"2026-12-09T21:32:52.0Z {ESC}[1;31mpkg:golang/example.com/m{i}@v1.0.{i}{ESC}[0m\n"
            f"2026-12-09T21:32:52.1Z {ESC}[31m1 known vulnerabilities affecting installed version{ESC}[0m "
            for i in range(1, 251))
        job = _job("nancy-scan", "failure", failed=["Run Nancy Scan"])
        fake = FakeGh(jobs={"security-scan.yml": _security_jobs(**{"nancy-scan": job})},
                      logs={job["id"]: rows + "\n" + _nancy_table(250)})
        key, degraded = self._scan(fake)
        self.assertEqual(len(key["advisories"]), self.pf.DEPSCAN_NANCY_MAX_PAIRS)
        self.assertTrue(any("cut to" in d for d in degraded), degraded)

    def test_trivy_fs_infrastructure(self):
        job = _job("trivy-scan (scan)", "failure", failed=["Run Trivy Scan"])
        fake = FakeGh(jobs={"security-scan.yml": _security_jobs(**{"trivy-scan (scan)": job})})
        key, degraded = self._scan(fake)
        self.assertEqual(self._verdicts(key)["trivy-scan (scan)"], "infrastructure")
        self.assertIs(key["advisory_red"], False)
        lines = self._depscan_lines(degraded)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("security-scan.yml", lines[0])
        self.assertIn("trivy-scan (scan)", lines[0])
        self.assertIn(str(RUN_IDS["security-scan.yml"]), lines[0])

    def test_image_scan_findings(self):
        job = _job("Scan Controller Image", "failure", failed=["Run Trivy vulnerability scanner"])
        fake = FakeGh(jobs={"docker-security.yml": _docker_jobs(**{"Scan Controller Image": job})},
                      logs={job["id"]: _trivy_image_log(fatal=False)},
                      alerts=[_alert(1675, "container-controller", STDLIB_TEXT)])
        key, _ = self._scan(fake)
        self.assertEqual(self.pf.classify_dependency_scan_job(
            "Scan Controller Image", job, _trivy_image_log(fatal=False)), "findings")
        self.assertEqual(self._verdicts(key)["Scan Controller Image"], "findings")
        self.assertIs(key["advisory_red"], True)

    def test_image_scan_db_error(self):
        job = _job("Scan Controller Image", "failure",
                   failed=["Run Trivy vulnerability scanner",
                           "Upload Trivy results to GitHub Security tab"])
        fake = FakeGh(jobs={"docker-security.yml": _docker_jobs(**{"Scan Controller Image": job})},
                      logs={job["id"]: _trivy_image_log(fatal=True)})
        key, degraded = self._scan(fake)
        self.assertEqual(self._verdicts(key)["Scan Controller Image"], "infrastructure")
        self.assertIs(key["advisory_red"], False)
        # A FATAL line alone is infrastructure, even with one failed step.
        one_step = _job("Scan Controller Image", "failure", failed=["Run Trivy vulnerability scanner"])
        self.assertEqual(self.pf.classify_dependency_scan_job(
            "Scan Controller Image", one_step, _trivy_image_log(fatal=True)), "infrastructure")
        self.assertEqual(len(self._depscan_lines(degraded)), 1)

    def test_nancy_findings(self):
        job = _job("nancy-scan", "failure", failed=["Run Nancy Scan"])
        fake = FakeGh(jobs={"security-scan.yml": _security_jobs(**{"nancy-scan": job})},
                      logs={job["id"]: _nancy_findings_log()})
        key, _ = self._scan(fake)
        self.assertEqual(self._verdicts(key)["nancy-scan"], "findings")
        self.assertIs(key["advisory_red"], True)
        nancy = [a for a in key["advisories"] if a["categories"] == ["nancy"]]
        self.assertEqual(sorted((a["package"], a["installed"]) for a in nancy), [
            ("github.com/quic-go/quic-go", "v0.57.1"), ("golang.org/x/net", "v0.47.0")])
        for a in nancy:
            self.assertIsNone(a["id"])
            self.assertIsNone(a["fixed"])
            self.assertIsNone(a["severity"])

    def test_nancy_token_error(self):
        job = _job("Weekly Dependency CVE Scan", "failure",
                   failed=["Scan dependency graph for known vulnerabilities"])
        fake = FakeGh(jobs={"dependency-pin-check.yml": [job]}, logs={job["id"]: _nancy_token_log()})
        key, degraded = self._scan(fake)
        self.assertEqual(self._verdicts(key)["Weekly Dependency CVE Scan"], "infrastructure")
        self.assertIs(key["advisory_red"], False)
        self.assertEqual(key["advisories"], [])
        # A completed scan with 0 vulnerable dependencies and a failed step is
        # not a finding either.
        self.assertEqual(self.pf.classify_dependency_scan_job(
            "Weekly Dependency CVE Scan", job, _nancy_table(0)), "infrastructure")
        lines = self._depscan_lines(degraded)
        self.assertEqual(len(lines), 1)
        self.assertIn("dependency-pin-check.yml", lines[0])

    def test_green(self):
        fake = FakeGh()
        key, degraded = self._scan(fake)
        self.assertEqual(len(key["jobs"]), 5)
        self.assertEqual(set(self._verdicts(key).values()), {"green"})
        self.assertIs(key["advisory_red"], False)
        self.assertEqual(self._depscan_lines(degraded), [])
        for e in key["jobs"]:
            self.assertEqual(e["conclusion"], "success")
            self.assertEqual(e["run_id"], RUN_IDS[e["workflow"]])
            self.assertTrue(e["head_sha"])
            self.assertTrue(e["created_at"])
        # A green job needs no log read.
        self.assertFalse([c for c in fake.calls if c.endswith("/logs")])

    def test_call_budget(self):
        # All-green develop: the three run lists and one alerts page, nothing else.
        fake = FakeGh()
        self._scan(fake)
        self.assertEqual(len(fake.calls), 4, fake.calls)
        self.assertEqual(sum("/runs?" in c for c in fake.calls), 3)
        self.assertEqual(sum("code-scanning/alerts" in c for c in fake.calls), 1)
        # One red image scan: one jobs read (its run only) and one log read
        # (the failed job only). The first read wrote the cache file; without
        # it this is a fresh read again.
        os.remove(self._cache_file())
        ctrl = _job("Scan Controller Image", "failure", failed=["Run Trivy vulnerability scanner"])
        fake = FakeGh(jobs={"docker-security.yml": _docker_jobs(**{"Scan Controller Image": ctrl})},
                      logs={ctrl["id"]: _trivy_image_log()})
        self._scan(fake)
        self.assertEqual([c for c in fake.calls if "/jobs" in c], [
            f"{REPO}/actions/runs/{RUN_IDS['docker-security.yml']}/jobs?per_page=100",
            f"{REPO}/actions/jobs/{ctrl['id']}/logs"])
        self.assertEqual(len(fake.calls), 6, fake.calls)

    def test_no_run(self):
        pr_run = _run(99, event="pull_request", created="2026-12-11T09:00:00Z")
        fake = FakeGh(runs={"docker-security.yml": [pr_run]})
        key, degraded = self._scan(fake)
        docker = [e for e in key["jobs"] if e["workflow"] == "docker-security.yml"]
        self.assertEqual(len(docker), 2)
        for e in docker:
            self.assertIsNone(e["run_id"])
            self.assertIsNone(e["head_sha"])
            self.assertIsNone(e["created_at"])
            self.assertIsNone(e["conclusion"])
            self.assertEqual(e["verdict"], "no_run")
        lines = self._depscan_lines(degraded)
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(all("docker-security.yml" in ln for ln in lines))
        self.assertFalse([c for c in fake.calls if "/runs/99/" in c])

    def test_newest_schedule_or_dispatch_run_is_picked(self):
        old = _run(RUN_IDS["docker-security.yml"], created="2026-12-10T23:37:45Z")
        newer_pr = _run(99, event="pull_request", created="2026-12-11T09:00:00Z")
        older = _run(77, created="2026-12-09T21:51:41Z")
        fake = FakeGh(runs={"docker-security.yml": [newer_pr, older, old]})
        key, _ = self._scan(fake)
        docker = [e for e in key["jobs"] if e["workflow"] == "docker-security.yml"]
        self.assertTrue(all(e["run_id"] == RUN_IDS["docker-security.yml"] for e in docker))

    def test_gate_job_ignored(self):
        gate = _job("trivy-scan (schedule)", "failure", failed=["Check scan result"])
        fake = FakeGh(jobs={"security-scan.yml": _security_jobs(**{"trivy-scan (schedule)": gate})})
        key, degraded = self._scan(fake)
        self.assertNotIn("trivy-scan (schedule)", self._verdicts(key))
        self.assertEqual(self._verdicts(key)["trivy-scan (scan)"], "green")
        self.assertIs(key["advisory_red"], False)
        self.assertEqual(self._depscan_lines(degraded), [])

    def test_advisories_from_alerts(self):
        alerts = [_alert(1675, "container-controller", STDLIB_TEXT),
                  _alert(1676, "container-steward", STDLIB_TEXT),
                  _alert(1397, "trivy-vulnerabilities", MISCONFIG_TEXT)]
        key, _ = self._scan(FakeGh(alerts=alerts))
        self.assertEqual(key["advisories"], [{
            "id": "CVE-2026-97053", "package": "stdlib", "installed": "v1.27.4",
            "fixed": "1.26.12, 1.27.5", "severity": "UNKNOWN",
            "categories": ["container-controller", "container-steward"],
        }])

    def test_alerts_read_every_page(self):
        filler = [_alert(2000 + i, "container-steward",
                         STDLIB_TEXT.replace("v1.27.4", f"v1.0.{i}")) for i in range(100)]
        last = [_alert(1675, "container-controller", STDLIB_TEXT)]
        key, _ = self._scan(FakeGh(alerts=filler + last))
        self.assertEqual(len(key["advisories"]), 101)

    def test_rest_failure(self):
        nancy = _job("nancy-scan", "failure", failed=["Run Nancy Scan"])
        fake = FakeGh(
            jobs={"security-scan.yml": _security_jobs(**{"nancy-scan": nancy})},
            fail={"workflows/docker-security.yml/runs": "<html>not json</html>",
                  "code-scanning/alerts": RuntimeError("gh api failed (rc=1): HTTP 502"),
                  f"actions/jobs/{nancy['id']}/logs": RuntimeError("gh api failed (rc=1): HTTP 500")})
        key, degraded = self._scan(fake)
        self.assertIs(key["advisory_red"], False)
        self.assertEqual(self._verdicts(key)["nancy-scan"], "infrastructure")
        lines = self._depscan_lines(degraded)
        self.assertTrue(any("docker-security.yml" in ln and "runs" in ln for ln in lines), lines)
        self.assertTrue(any("code-scanning/alerts" in ln for ln in lines), lines)
        self.assertTrue(any(f"actions/jobs/{nancy['id']}/logs" in ln for ln in lines), lines)

    def test_summary(self):
        trivy = _job("trivy-scan (scan)", "failure", failed=["Fail on security findings"])
        ctrl = _job("Scan Controller Image", "failure", failed=["Run Trivy vulnerability scanner"])
        fake = FakeGh(
            jobs={"security-scan.yml": _security_jobs(**{"trivy-scan (scan)": trivy}),
                  "docker-security.yml": _docker_jobs(**{"Scan Controller Image": ctrl})},
            logs={ctrl["id"]: _trivy_image_log(), trivy["id"]: _trivy_image_log()},
            alerts=[_alert(1675, "container-controller", STDLIB_TEXT),
                    _alert(1700, "trivy-vulnerabilities", STDLIB_TEXT)])
        self.pf.gh = fake
        self.pf._depscan_now = lambda: fake.now
        out = {"cycle_generated_at": "2026-12-11T00:00:00Z", "degraded": False,
               "degraded_reasons": []}
        self.pf.apply_develop_dependency_scan(out, out["degraded_reasons"])
        summary = self.pf.build_summary(out, "/nonexistent/preflight.json")
        self.assertEqual(summary["develop_dependency_scan"], {
            "advisory_red": True, "red_jobs": ["trivy-scan (scan)", "Scan Controller Image"]})
        green = self.pf.build_summary(
            {"cycle_generated_at": "x", "degraded": False, "degraded_reasons": [],
             "develop_dependency_scan": {"jobs": [], "advisory_red": False, "advisories": []}},
            "/nonexistent/preflight.json")
        self.assertEqual(green["develop_dependency_scan"], {"advisory_red": False, "red_jobs": []})

    # --- the cache: at most one read an hour (founder decision A, 2026-12-16) ---

    def test_cache_reuse(self):
        first, _ = self._scan(FakeGh())
        self.assertIs(first["from_cache"], False)
        self.assertTrue(first["read_at"])
        self.assertTrue(os.path.exists(self._cache_file()))

        # 10 minutes old: reused, no gh call at all.
        self._set_read_at(10)
        fake = FakeGh()
        key, _ = self._scan(fake)
        self.assertEqual(fake.calls, [])
        self.assertIs(key["from_cache"], True)
        self.assertEqual(key["jobs"], first["jobs"])
        self.assertEqual(key["advisory_red"], first["advisory_red"])
        self.assertEqual(key["advisories"], first["advisories"])

        # 61 minutes old, a read_at in the future, and a file that is not
        # JSON: each leads to a fresh read (3 run lists and 1 alerts page).
        for label, spoil in (("61 min old", lambda: self._set_read_at(61)),
                             ("future read_at", lambda: self._set_read_at(-5)),
                             ("not JSON", self._spoil_cache)):
            with self.subTest(label):
                spoil()
                fake = FakeGh()
                key, _ = self._scan(fake)
                self.assertEqual(len(fake.calls), 4, fake.calls)
                self.assertIs(key["from_cache"], False)
                with open(self._cache_file(), encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["read_at"], key["read_at"])

        # A fresh read in which a REST call failed writes no cache file.
        os.remove(self._cache_file())
        fake = FakeGh(fail={"code-scanning/alerts": RuntimeError("gh api failed (rc=1): HTTP 502")})
        key, degraded = self._scan(fake)
        self.assertIs(key["from_cache"], False)
        self.assertTrue(any("code-scanning/alerts" in d for d in degraded), degraded)
        self.assertFalse(os.path.exists(self._cache_file()))
        # ... and a run list that is not JSON does not either.
        fake = FakeGh(fail={"workflows/docker-security.yml/runs": "<html>not json</html>"})
        self._scan(fake)
        self.assertFalse(os.path.exists(self._cache_file()))

    def _scan_on(self, fake, base):
        old = os.environ.get("CFGMS_BASE_BRANCH")
        os.environ["CFGMS_BASE_BRANCH"] = base
        try:
            return self._scan(fake)
        finally:
            if old is None:
                os.environ.pop("CFGMS_BASE_BRANCH", None)
            else:
                os.environ["CFGMS_BASE_BRANCH"] = old

    def test_cache_is_per_base_branch(self):
        """A cache written for develop is not reused when the base is main,
        nor is a file with no base; the fresh read is written for main."""
        first, _ = self._scan_on(FakeGh(), "develop")
        self.assertIs(first["from_cache"], False)
        with open(self._cache_file(), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["base"], "develop")
        self._set_read_at(10)
        again, _ = self._scan_on(FakeGh(), "develop")
        self.assertIs(again["from_cache"], True)

        fake = FakeGh()
        key, _ = self._scan_on(fake, "main")
        self.assertIs(key["from_cache"], False)
        self.assertEqual(len(fake.calls), 4, fake.calls)
        self.assertTrue(all("develop" not in c for c in fake.calls), fake.calls)
        with open(self._cache_file(), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["base"], "main")

        # a file with no base (written before the base was recorded): stale
        with open(self._cache_file(), encoding="utf-8") as f:
            data = json.load(f)
        del data["base"]
        with open(self._cache_file(), "w", encoding="utf-8") as f:
            json.dump(data, f)
        self._set_read_at(10)
        fake = FakeGh()
        key, _ = self._scan_on(fake, "main")
        self.assertIs(key["from_cache"], False)
        self.assertEqual(len(fake.calls), 4, fake.calls)

    def test_cache_write_failure_leaves_no_temp_file(self):
        # A directory where the cache file goes: os.replace fails.
        os.mkdir(self._cache_file())
        key, degraded = self._scan(FakeGh())
        self.assertIs(key["from_cache"], False)
        self.assertTrue(any("cache file not written" in d for d in degraded), degraded)
        self.assertEqual(sorted(os.listdir(self.cache)), ["develop-dependency-scan.json"])

    def test_cache_reuse_keeps_degraded(self):
        trivy = _job("trivy-scan (scan)", "failure", failed=["Run Trivy Scan"])
        pr_run = _run(99, event="pull_request", created="2026-12-11T09:00:00Z")
        fake = FakeGh(jobs={"security-scan.yml": _security_jobs(**{"trivy-scan (scan)": trivy})},
                      runs={"docker-security.yml": [pr_run]})
        key, degraded = self._scan(fake)
        written = self._depscan_lines(degraded)
        self.assertEqual(len(written), 3, written)  # 1 infrastructure + 2 no_run
        self.assertIs(key["from_cache"], False)
        self.assertTrue(os.path.exists(self._cache_file()))

        def no_gh(*args, check=True):
            raise AssertionError(f"a fresh cache makes no gh call: {args}")
        self.pf.gh = no_gh
        out, again = {}, []
        self.pf.apply_develop_dependency_scan(out, again)
        self.assertIs(out["develop_dependency_scan"]["from_cache"], True)
        self.assertEqual(self._depscan_lines(again), written)
        self.assertEqual(self._verdicts(out["develop_dependency_scan"])["trivy-scan (scan)"],
                         "infrastructure")

    def test_log_read_flags(self):
        job = _job("nancy-scan", "failure", failed=["Run Nancy Scan"])
        log = _nancy_findings_log()
        # The recorded Nancy row colours the count with escape sequences.
        self.assertIn(f"┃ {ESC}[1;31m2{ESC}[0m", log)
        fake = FakeGh(jobs={"security-scan.yml": _security_jobs(**{"nancy-scan": job})},
                      logs={job["id"]: log})

        def gh_like(*args, check=True):
            # gh api refuses a log with escape sequences (exit 1) unless it is
            # given --allow-escape-sequences.
            if str(args[-1]).endswith("/logs") and "--allow-escape-sequences" not in args:
                raise RuntimeError("gh api failed (rc=1): response contains terminal escape sequences")
            return fake(*args, check=check)
        self.pf._depscan_now = lambda: fake.now
        self.pf.gh = gh_like
        out, degraded = {}, []
        self.pf.apply_develop_dependency_scan(out, degraded)
        key = out["develop_dependency_scan"]
        log_reads = [a for a in fake.argv if str(a[-1]).endswith("/logs")]
        self.assertEqual(len(log_reads), 1, fake.argv)
        self.assertIn("--allow-escape-sequences", log_reads[0])
        self.assertEqual(self._verdicts(key)["nancy-scan"], "findings")
        self.assertIs(key["advisory_red"], True)
        self.assertEqual(self._depscan_lines(degraded), [])
        # The row is matched with escape sequences around the count.
        self.assertEqual(self.pf.classify_dependency_scan_job("nancy-scan", job, _nancy_table(2)),
                         "findings")


if __name__ == "__main__":
    unittest.main(verbosity=2)
