#!/usr/bin/env python3
"""Synthetic load driver for one test cell (cfg-is/cfgms#5981, criteria 2, 5 and 6).

Runs workload scenarios against the controller through the controller CLI, the way an
operator or an automation agent does, and appends one result row per step to a
results file keyed by the controller revision that was deployed at the time. The
same file feeds "report" and "compare", which flag regressions between revisions.

Configuration lives in the cell composition (see cell.py) under "load":

  "load": {
    "revision_file": "/var/lib/cfgms-testcell/deployed-revision",
    "results_dir": "/var/lib/cfgms-testcell/results",
    "interval_seconds": 300,
    "scenarios": ["api_reads", "config_push"],
    "job_selector": "tag:vsteward",
    "config_push": {"base_path": "/var/lib", "file_name": "cfgms-load-marker",
                    "batch_size": 5, "timeout_seconds": 300},
    "thresholds": {"min_samples": 5, "max_p95_ratio": 1.5, "max_error_rate_increase": 0.05},
    "alert_sink": "/var/lib/cfgms-testcell/state/alerts.jsonl",
    "cell_name": "lab"
  }

revision_file holds the deployed controller revision on its first line; the deploy
pipeline writes it. The driver only reads it.

Scenarios:
  api_reads    steward status by selector, steward list, one steward's DNA
  config_push  upload a small file resource to every enrolled virtual steward, then a
               rolling batch job over job_selector; the job step records whether every
               steward applied the configuration and how long the job took

Every step is one controller CLI call. With "controller_cli" naming a software
authenticator, each call is one passkey login; that is how agent automation uses the
CLI today. Live fleet queries are deliberately not part of the mix.

Commands:
  run      run scenarios forever every interval_seconds (or once with --once). Errors
           are recorded and the loop continues, so a controller deploy shows up as
           failed steps for that window rather than stopping the driver; a restart
           resumes with no state to recover (results are append-only)
  report   per revision, scenario and step: samples, error rate, p50 and p95 latency
  compare  candidate revision against a baseline (default: the latest revision with
           results against the latest earlier one with enough samples); prints one
           "LOAD REGRESSION" line per regressed step, exit 3 if any. With --alert, a
           regression also raises one warning in the cell's alert sink (testcell
           alerts.py), keyed by the revision pair so a repeated compare does not
           duplicate it while it is open

Exit codes: 0 ok, 1 a run-time failure, 2 usage or composition error, 3 regression.
"""

import argparse
import datetime
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(1, os.path.dirname(_HERE))
import cell  # noqa: E402  (same directory; shares composition loading)
from alerts import AlertSink  # noqa: E402  (testcell's append-only alert sink)

REVISION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,79}$")
SELECTOR_RE = re.compile(r"^tag:[a-z0-9]+(-[a-z0-9]+)*$")
FILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
JOB_ID_RE = re.compile(r"Job ID:\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
JOB_STATUS_RE = re.compile(r"^Status:\s*(\S+)", re.M)
JOB_DONE = {"completed", "failed", "paused", "cancelled", "canceled", "rolled_back"}
SCENARIOS = ("api_reads", "config_push")
DETAIL_MAX = 200

DEFAULTS = {
    "interval_seconds": 300,
    "scenarios": list(SCENARIOS),
    "config_push": {"base_path": "/var/lib", "file_name": "cfgms-load-marker",
                    "batch_size": 5, "timeout_seconds": 300},
    "thresholds": {"min_samples": 5, "max_p95_ratio": 1.5, "max_error_rate_increase": 0.05},
}


def _int_in(v, lo, hi):
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def _num_in(v, lo, hi):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi


def load_settings(comp):
    """Validated "load" section with defaults applied."""
    raw = comp.get("load")
    if not isinstance(raw, dict):
        raise cell.CompositionError("composition has no \"load\" section")
    for k in ("revision_file", "results_dir"):
        if not isinstance(raw.get(k), str) or not raw[k] or "\n" in raw[k]:
            raise cell.CompositionError(f"load.{k} must be a path")
    s = {"revision_file": raw["revision_file"], "results_dir": raw["results_dir"]}
    s["interval_seconds"] = raw.get("interval_seconds", DEFAULTS["interval_seconds"])
    if not _int_in(s["interval_seconds"], 30, 86400):
        raise cell.CompositionError("load.interval_seconds must be an integer from 30 to 86400")
    s["scenarios"] = raw.get("scenarios", DEFAULTS["scenarios"])
    if not isinstance(s["scenarios"], list) or not s["scenarios"] or \
            not all(x in SCENARIOS for x in s["scenarios"]):
        raise cell.CompositionError(f"load.scenarios must be a non-empty list of {', '.join(SCENARIOS)}")
    tags = comp.get("tags") or []
    s["job_selector"] = raw.get("job_selector", f"tag:{tags[-1]}" if tags else "")
    if not SELECTOR_RE.match(s["job_selector"] or ""):
        raise cell.CompositionError("load.job_selector must be a single tag selector, e.g. tag:vsteward")
    cp = dict(DEFAULTS["config_push"], **(raw.get("config_push") or {}))
    if not isinstance(cp["base_path"], str) or not cp["base_path"].startswith("/") or \
            any(c.isspace() for c in cp["base_path"]) or ".." in cp["base_path"].split("/"):
        raise cell.CompositionError("load.config_push.base_path must be an absolute path without '..' or whitespace")
    if not isinstance(cp["file_name"], str) or not FILE_NAME_RE.match(cp["file_name"]):
        raise cell.CompositionError("load.config_push.file_name must be a plain file name")
    if not _int_in(cp["batch_size"], 1, 1000):
        raise cell.CompositionError("load.config_push.batch_size must be an integer from 1 to 1000")
    if not _int_in(cp["timeout_seconds"], 10, 3600):
        raise cell.CompositionError("load.config_push.timeout_seconds must be an integer from 10 to 3600")
    s["config_push"] = cp
    th = dict(DEFAULTS["thresholds"], **(raw.get("thresholds") or {}))
    if not _int_in(th["min_samples"], 1, 100000) or not _num_in(th["max_p95_ratio"], 1.0, 100.0) or \
            not _num_in(th["max_error_rate_increase"], 0.0, 1.0):
        raise cell.CompositionError("load.thresholds are out of range")
    s["thresholds"] = th
    s["alert_sink"] = raw.get("alert_sink")
    if s["alert_sink"] is not None and (not isinstance(s["alert_sink"], str) or not s["alert_sink"]):
        raise cell.CompositionError("load.alert_sink must be a path to the cell's alerts.jsonl")
    s["cell_name"] = raw.get("cell_name", "")
    if not isinstance(s["cell_name"], str) or len(s["cell_name"]) > 64:
        raise cell.CompositionError("load.cell_name must be a short string")
    if not comp.get("controller_cli"):
        raise cell.CompositionError("controller_cli is required to drive load")
    return s


def read_revision(path):
    """The deployed controller revision, or "unknown" when the file is missing or malformed."""
    try:
        with open(path) as f:
            rev = f.readline().strip()
    except OSError:
        return "unknown"
    return rev if REVISION_RE.match(rev) else "unknown"


def _clip(text):
    text = " ".join(str(text or "").split())
    return text[:DETAIL_MAX]


class Recorder:
    """Appends result rows as JSON lines to one file per UTC day."""

    def __init__(self, results_dir, now=None):
        self.dir = results_dir
        self.now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))

    def path(self):
        return os.path.join(self.dir, f"load-{self.now().strftime('%Y%m%d')}.jsonl")

    def add(self, row):
        os.makedirs(self.dir, exist_ok=True)
        row = dict(row, ts=self.now().strftime("%Y-%m-%dT%H:%M:%SZ"))
        with open(self.path(), "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
        return row


class Context:
    def __init__(self, comp, settings, runner, clock, sleep, recorder, revision):
        self.comp, self.settings = comp, settings
        self.runner, self.clock, self.sleep = runner, clock, sleep
        self.recorder, self.revision = recorder, revision

    def cli(self, scenario, step, args, timeout=120):
        """Run one controller CLI call, record it, and return (ok, stdout)."""
        argv = list(self.comp["controller_cli"]) + list(args)
        t0 = self.clock()
        try:
            r = self.runner(argv, capture_output=True, text=True, timeout=timeout)
            ok, out, err = r.returncode == 0, r.stdout or "", r.stderr or ""
        except subprocess.TimeoutExpired:
            ok, out, err = False, "", f"timed out after {timeout}s"
        except OSError as e:
            ok, out, err = False, "", f"cannot run controller CLI: {e.strerror or e}"
        ms = int((self.clock() - t0) * 1000)
        self.record(scenario, step, ok, ms, "" if ok else (err or out))
        return ok, out

    def record(self, scenario, step, ok, ms, detail=""):
        return self.recorder.add({"revision": self.revision, "scenario": scenario, "step": step,
                                  "ok": bool(ok), "ms": int(ms), "detail": _clip(detail)})


def enrolled_stewards(rows, load_tenant):
    """Steward IDs of virtual stewards enrolled in the load tenant, in name order."""
    return [r["steward_id"] for r in sorted(rows, key=lambda r: r["name"])
            if r.get("steward_id") and r.get("tenant_id") == load_tenant]


def scenario_api_reads(ctx, stewards, cycle_no):
    ctx.cli("api_reads", "steward_status_selector", ["steward", "status", ctx.settings["job_selector"], "--json"])
    ctx.cli("api_reads", "steward_list", ["steward", "list"])
    if stewards:
        sid = stewards[cycle_no % len(stewards)]
        ctx.cli("api_reads", "steward_dna", ["steward", "dna", f"id:{sid}", "--json"])


def render_config(steward_id, base_path, file_name, marker):
    """A steward config with one file resource whose content changes every run."""
    path = base_path.rstrip("/") + "/" + file_name
    return (
        "steward:\n"
        f"  id: {json.dumps(steward_id)}\n"
        "\n"
        "resources:\n"
        "  - name: \"load-marker\"\n"
        "    module: \"file\"\n"
        "    config:\n"
        f"      path: {json.dumps(path)}\n"
        f"      allowed_base_path: {json.dumps(base_path)}\n"
        "      state: \"present\"\n"
        f"      content: {json.dumps(marker + chr(10))}\n"
        "      permissions: 420\n"
    )


def scenario_config_push(ctx, stewards, cycle_no):
    cp = ctx.settings["config_push"]
    if not stewards:
        ctx.record("config_push", "upload", False, 0, "no enrolled virtual stewards")
        return
    marker = f"cfgms-load {ctx.revision} cycle {cycle_no}"
    with tempfile.TemporaryDirectory(prefix="cfgms-load-") as d:
        for sid in stewards:
            path = os.path.join(d, f"{sid}.cfg")
            with open(path, "w") as f:
                f.write(render_config(sid, cp["base_path"], cp["file_name"], marker))
            ctx.cli("config_push", "upload", ["config", "upload", path, "--steward", sid, "--json"])
    t0 = ctx.clock()
    ok, out = ctx.cli("config_push", "job_submit",
                      ["job", "submit", "--selector", ctx.settings["job_selector"],
                       "--batch-size", str(cp["batch_size"])])
    m = JOB_ID_RE.search(out) if ok else None
    if not m:
        if ok:
            ctx.record("config_push", "job", False, 0, "job submit printed no job ID")
        return
    job_id, status, out = m.group(1), "", ""
    deadline = t0 + cp["timeout_seconds"]
    while ctx.clock() < deadline:
        ctx.sleep(5)
        r = ctx.runner(list(ctx.comp["controller_cli"]) + ["job", "status", job_id],
                       capture_output=True, text=True, timeout=120)
        out = r.stdout or ""
        sm = JOB_STATUS_RE.search(out)
        status = sm.group(1).lower() if (r.returncode == 0 and sm) else status
        if status in JOB_DONE:
            break
    ms = int((ctx.clock() - t0) * 1000)
    if status == "completed":
        ctx.record("config_push", "job", True, ms)
    elif status in JOB_DONE:
        failed = re.findall(r"steward-[A-Za-z0-9-]+", out)
        ctx.record("config_push", "job", False, ms, f"job {status}; failed stewards: {len(set(failed))}")
    else:
        ctx.record("config_push", "job", False, ms, f"job not finished after {cp['timeout_seconds']}s (last status {status or 'unknown'})")


RUNNERS = {"api_reads": scenario_api_reads, "config_push": scenario_config_push}


def run_cycle(comp, settings, cycle_no, runner=subprocess.run, clock=time.monotonic,
              sleep=time.sleep, recorder=None, rows=None):
    """One pass over the enabled scenarios. A scenario that raises is recorded as a
    failed "error" step and the next scenario still runs."""
    recorder = recorder or Recorder(settings["results_dir"])
    ctx = Context(comp, settings, runner, clock, sleep, recorder, read_revision(settings["revision_file"]))
    if rows is None:
        try:
            rows = cell.status(comp, cell.Podman())["virtual"]
        except Exception as e:  # noqa: BLE001  (podman unavailable is recorded, not fatal)
            ctx.record("cell", "status", False, 0, f"cannot read the cell: {e}")
            rows = []
    stewards = enrolled_stewards(rows, comp["load_tenant"])
    for name in settings["scenarios"]:
        try:
            RUNNERS[name](ctx, stewards, cycle_no)
        except Exception as e:  # noqa: BLE001
            ctx.record(name, "error", False, 0, f"{type(e).__name__}: {e}")
    return ctx.revision


def read_results(results_dir):
    rows = []
    try:
        names = sorted(n for n in os.listdir(results_dir) if n.startswith("load-") and n.endswith(".jsonl"))
    except OSError:
        return rows
    for n in names:
        with open(os.path.join(results_dir, n)) as f:
            for line in f:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict) and {"revision", "scenario", "step", "ok", "ms", "ts"} <= row.keys():
                    rows.append(row)
    return rows


def _pct(values, p):
    """Nearest-rank percentile: the smallest value with at least p% of samples at or below it."""
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(p / 100.0 * len(s)) - 1))
    return s[k]


def summarize(rows):
    """{revision: {"scenario/step": {...}}} plus each revision's first-seen time."""
    out, first = {}, {}
    for r in rows:
        rev, key = r["revision"], f"{r['scenario']}/{r['step']}"
        first[rev] = min(first.get(rev, r["ts"]), r["ts"])
        b = out.setdefault(rev, {}).setdefault(key, {"n": 0, "errors": 0, "ms": []})
        b["n"] += 1
        if r["ok"]:
            b["ms"].append(r["ms"])
        else:
            b["errors"] += 1
    for rev in out.values():
        for b in rev.values():
            b["error_rate"] = round(b["errors"] / b["n"], 4)
            b["p50_ms"], b["p95_ms"] = _pct(b["ms"], 50), _pct(b["ms"], 95)
            del b["ms"]
    return out, first


def compare(summary, first, thresholds, baseline=None, candidate=None):
    """(baseline, candidate, regressions, notes). A step regresses when its error rate
    rises by more than max_error_rate_increase, or its p95 latency grows by more than
    max_p95_ratio, with at least min_samples on both sides."""
    revs = sorted((r for r in summary if r != "unknown"), key=lambda r: first[r])
    candidate = candidate or (revs[-1] if revs else None)
    if candidate not in summary:
        return baseline, candidate, [], ["no results for the candidate revision"]
    mins = thresholds["min_samples"]

    def enough(rev):
        return any(b["n"] >= mins for b in summary[rev].values())

    if baseline is None:
        earlier = [r for r in revs if first[r] < first[candidate] and enough(r)]
        baseline = earlier[-1] if earlier else None
    if baseline not in summary:
        return baseline, candidate, [], ["no baseline revision with enough samples"]
    regressions, notes = [], []
    for key, c in sorted(summary[candidate].items()):
        b = summary[baseline].get(key)
        if not b or b["n"] < mins or c["n"] < mins:
            notes.append(f"{key}: not enough samples")
            continue
        if c["error_rate"] - b["error_rate"] > thresholds["max_error_rate_increase"]:
            regressions.append(f"{key}: error rate {b['error_rate']:.2%} -> {c['error_rate']:.2%}")
        if b["p95_ms"] and c["p95_ms"] and c["p95_ms"] > b["p95_ms"] * thresholds["max_p95_ratio"]:
            regressions.append(f"{key}: p95 {b['p95_ms']} ms -> {c['p95_ms']} ms")
    return baseline, candidate, regressions, notes


def raise_regression_alert(settings, baseline, candidate, regressions, notes, summary):
    """One warning per candidate/baseline pair in the cell's alert sink. Load alerts
    are measure-only, so they are never raised above warning; while one is open for
    the same pair, raising it again returns the open alert."""
    if not settings.get("alert_sink"):
        raise cell.CompositionError("compare --alert needs load.alert_sink")
    sink = AlertSink(settings["alert_sink"])
    return sink.raise_alert(
        key=f"load-regression:{candidate}:{baseline}", cell=settings.get("cell_name", ""),
        severity="warning", source="load",
        title=f"Load regression on {candidate} against {baseline}: {len(regressions)} step(s)",
        revisions=[r for r in (baseline, candidate) if r],
        evidence={"regressions": regressions, "notes": notes, "thresholds": settings["thresholds"],
                  "baseline": summary.get(baseline, {}), "candidate": summary.get(candidate, {})})


def main(argv=None, runner=subprocess.run, out=sys.stdout):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--composition", required=True)
    sub = ap.add_subparsers(dest="command", required=True)
    rp = sub.add_parser("run")
    rp.add_argument("--once", action="store_true")
    sub.add_parser("report")
    cp = sub.add_parser("compare")
    cp.add_argument("--baseline")
    cp.add_argument("--candidate")
    cp.add_argument("--alert", action="store_true",
                    help="raise one warning in load.alert_sink when a step regressed")
    args = ap.parse_args(argv)
    try:
        comp = cell.load_composition(args.composition)
        settings = load_settings(comp)
        if args.command == "run":
            cycle_no = 0
            while True:
                started = time.monotonic()
                rev = run_cycle(comp, settings, cycle_no, runner=runner)
                print(f"load: cycle {cycle_no} done on revision {rev}", file=out, flush=True)
                if args.once:
                    return 0
                cycle_no += 1
                time.sleep(max(0, settings["interval_seconds"] - (time.monotonic() - started)))
        summary, first = summarize(read_results(settings["results_dir"]))
        if args.command == "report":
            json.dump(summary, out, indent=2, sort_keys=True)
            print(file=out)
            return 0
        base, cand, regs, notes = compare(summary, first, settings["thresholds"], args.baseline, args.candidate)
        for r in regs:
            print(f"LOAD REGRESSION {cand} vs {base}: {r}", file=out)
        for n in notes:
            print(f"LOAD NOTE {n}", file=out)
        if not regs:
            print(f"LOAD OK {cand} vs {base}", file=out)
        if regs and args.alert:
            alert, created = raise_regression_alert(settings, base, cand, regs, notes, summary)
            print(f"LOAD ALERT {alert.id} ({'new' if created else 'already open'})", file=out)
        return 3 if regs else 0
    except cell.CompositionError as e:
        print(f"load: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
