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
                    "batch_size": 5, "timeout_seconds": 300, "converge_seconds": 120},
    "thresholds": {"min_samples": 5, "max_p95_ratio": 1.5, "min_p95_delta_ms": 25,
                   "max_error_rate_increase": 0.05},
    "alert_sink": "/var/lib/cfgms-testcell/state/alerts.jsonl",
    "cell_name": "lab",
    "kill_switch": "/var/lib/cfgms-testcell/state/KILL",
    "grant": {"api_url": "https://<controller-api>:<port>",
              "credential": {"windows_target": "cfgms-load-grant"}},
    "api_read": {"operations": ["stewards", "steward", "steward_dna"]},
    "web_session": {"authenticator": "<second software authenticator>"},
    "workflow_run": {"workflow": "<workflow name>", "version": "<exact approved version>",
                     "timeout_seconds": 120},
    "testcell_config": "/etc/cfgms-testcell/<testcell cell config>.json",
    "prometheus_compare": "off",
    "deploy_max_seconds": 7200
  }

revision_file holds the deployed controller revision on its first line; the deploy
pipeline writes it. The driver only reads it. kill_switch is the cell's kill switch
file (testcell kill on); it is required. grant is required by api_read and
workflow_run, web_session by the web_session scenario. testcell_config is the
testcell cell config (testcell/config.py: prometheus_url, query_params, state_dir).
prometheus_compare (default "off") sets the Prometheus part of compare: "off" not
queried; "measure" queried, reported and recorded only (no alert, never part of
the verdict);
"enforce" part of the verdict, but refused at load until series regressions
must persist across windows (cfgms-tooling #109). measure and enforce need
testcell_config.
deploy_max_seconds (default 7200, 300 to 86400) is the longest a deploy may hold
the unattended cycle: a deploy marker, or a revision_file that disagrees with the
deploy state, held for longer is reported as a failure (cycle exits 1). job_selector is still
validated so existing compositions load, but no scenario targets by it any more:
every selector is the fenced id list (fence.target_selector).

Scenarios (default: api_reads, config_push):
  api_reads    steward status of the target stewards, steward list, one steward's DNA
  config_push  upload a small file resource to every target steward, then a rolling
               batch job over exactly those stewards; the job step records whether every
               steward applied the configuration and how long the job took. Once the
               job ends, the converge step reads the stewards' DNA until each one
               reports the pushed file (content, mode, present): one row per steward,
               timed from the job submit (an upper bound: polling starts only once
               the job ends), or a failed row naming what differs after
               converge_seconds (printed as a LOAD FINDING line by "cycle"). With
               config_push.converge_known_gap set, a steward whose DNA still shows
               an earlier content is a "not_measured" row instead: never ok, never a
               latency sample (see check_convergence)
  drift        never a default. After config_push in the same cycle, changes the
               marker file's mode by hand inside one virtual steward's container
               (one steward per cycle, by rotation) and reads the file's mode from
               the container until the steward puts it back (drift/inject,
               drift/corrected; a failure is a LOAD FINDING line and the driver
               restores the mode). The file module has no monitor, so correction
               comes from the steward's scheduled convergence pass: drift needs
               config_push.converge_interval (pushed with the marker config, 30s to
               10m) and drift.correct_seconds (default 150, at least that interval
               plus 15 s, less than interval_seconds). See scenario_drift
  api_read, web_session, workflow_run
               automation grant reads, a second web session, and a grant workflow
               run (scenarios.py). workflow_run is never a default: an operator
               creates and approves the load workflow once (README.md)

The CLI scenarios make one controller CLI call per step. With "controller_cli"
naming a software authenticator, each call is one passkey login; that is how agent
automation uses the CLI today. Live fleet queries are deliberately not part of the mix.

Safety (fence.py, grant.py): every scenario gets its targets from the target fence
only, which replaces any selection of its own; every selector names exactly the
fenced steward IDs, and an empty fence means no action at all (recorded once as
cell/no_targets). The kill switch is checked before
every controller call; an engaged or unreadable switch ends the cycle, recorded once
as cell/kill_switch. Every controller CLI child runs without stdin, with a timeout
and without the TLS-skip environment switches. The grant credential is read from the
OS credential store into memory only (testcell/credstore.py) and is never in argv, a
result row or an error message.

Commands:
  run      run scenarios forever every interval_seconds (or once with --once). Errors
           are recorded and the loop continues, so a controller deploy shows up as
           failed steps for that window rather than stopping the driver; a restart
           resumes with no state to recover (results are append-only)
  report   per revision, scenario and step: samples, error rate, p50 and p95 latency
  compare  the one load compare of the cell. Steps: candidate revision against a
           baseline (default: the revision with the most recent result, which is
           the one running now even after a rollback, against the other revision
           with enough samples whose results are most recent). Below 20 latency
           samples a side's p95 is taken with its largest sample dropped, so one
           slow sample cannot make a regression. With prometheus_compare
           measure or enforce, also the Prometheus load queries for the running
           controller revision (testcell baseline.py: values recorded per
           revision, compared with the previous revision's; only once the
           query window lies after the revision's start); measure only
           reports them. One verdict: "LOAD REGRESSION" lines and exit 3 when a
           step (or, in enforce, a series) regressed; "LOAD INSUFFICIENT" and
           exit 4 when no step could be compared or, in enforce, the Prometheus
           part could not be judged (Prometheus unreachable, a query failed,
           every series empty, a series lost its data, a damaged baseline line,
           the kill switch engaged); never reported as OK; "LOAD OK" and exit 0
           otherwise. A step that ran on the baseline and never on the
           candidate is a regression. With
           --alert, every step regression and, in enforce only, every series
           regression and lost series raises a warning in
           the cell's alert sink (testcell alerts.py), one per kind and revision
           pair (baseline.alert_key), so a repeated compare does not duplicate it
           while it is open
  cycle    one unattended cycle (the systemd unit's command): skip cleanly while
           either kill switch is engaged or a deploy holds the cell (the testcell
           deploy marker, or revision_file not naming the deploy state's running
           controller revision); otherwise "run --once" with its rows held in
           memory, check again, write them only when the running revision did not
           change and no deploy started, then "compare --alert". Needs
           load.testcell_config and load.alert_sink
  prune-results --keep-days N
           remove results files older than N days, but keep every file holding
           rows of the revisions compare takes as its baseline and candidate.
           Skips while load.kill_switch is engaged

Exit codes: 0 ok (for cycle also: skipped, or results discarded, with a logged
reason), 1 a run-time failure (for cycle also: a deploy marker or a revision
mismatch older than deploy_max_seconds, an unreadable deploy state, no revision),
2 usage or composition error, 3 regression, 4 insufficient data to compare.
"""

import argparse
import datetime
import json
import math
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(1, os.path.dirname(_HERE))
import baseline  # noqa: E402  (testcell: Prometheus load baselines)
import cell  # noqa: E402  (same directory; shares composition loading)
import fence  # noqa: E402  (kill switch and target fence)
import scenarios  # noqa: E402  (grant and web-session scenarios)
import term  # noqa: E402  (SIGTERM handling shared with the scenarios)
from term import Terminated, _raise_terminated, sigterm_deferred, sigterm_raises  # noqa: E402,F401
import credstore  # noqa: E402  (testcell's OS credential store loader)
import realstewards  # noqa: E402  (testcell: terminal-safe controller text)
from alerts import AlertSink  # noqa: E402  (testcell's append-only alert sink)
from cellstate import DeployMarker, DeployState, KillSwitch  # noqa: E402
from config import ConfigError  # noqa: E402
from config import load_config as load_testcell_config  # noqa: E402
from prom import Prometheus  # noqa: E402
from queries import CatalogError, load_catalog  # noqa: E402
from grant import redact  # noqa: E402

REVISION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,79}$")
SELECTOR_RE = re.compile(r"^tag:[a-z0-9]+(-[a-z0-9]+)*$")
FILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
JOB_ID_RE = re.compile(r"Job ID:\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
JOB_STATUS_RE = re.compile(r"^Status:\s*(\S+)", re.M)
JOB_TARGET_LINE_RE = re.compile(r"^Target count:.*$", re.M)   # cmd/cfg/cmd/job.go prints it once
JOB_TARGET_COUNT_RE = re.compile(r"^Target count:[ \t]*(\d+)[ \t]*$")


def job_target_count(out):
    """The job's target count from "job submit" output, or None unless there is
    exactly one "Target count:" line and it holds only a decimal number."""
    lines = JOB_TARGET_LINE_RE.findall(out or "")
    if len(lines) != 1:
        return None
    m = JOB_TARGET_COUNT_RE.match(lines[0].rstrip("\r"))
    return int(m.group(1)) if m else None
JOB_DONE = {"completed", "failed", "paused", "cancelled", "canceled", "rolled_back"}
PROMETHEUS_COMPARE_MODES = ("off", "measure", "enforce")
# "enforce" is refused at load until series regressions must persist across
# windows (cfgms-tooling #109): one 15-minute window can flag noise (a two-level
# series is the known case). Set to True when #109 lands; the enforce code path
# stays in place and tested meanwhile.
ENFORCE_AVAILABLE = False
ENFORCE_REFUSED = ("load.prometheus_compare enforce is not available until series regressions "
                   "must persist across windows, cfgms-tooling #109; use measure")
SCENARIOS = ("api_reads", "config_push", "drift", "api_read", "web_session", "workflow_run")
DETAIL_MAX = 200

DEFAULTS = {
    "interval_seconds": 300,
    "scenarios": ["api_reads", "config_push"],
    "config_push": {"base_path": "/var/lib", "file_name": "cfgms-load-marker",
                    "batch_size": 5, "timeout_seconds": 300, "converge_seconds": 120,
                    "converge_known_gap": None, "converge_interval": None},
    "drift": {"correct_seconds": 150},
    "thresholds": {"min_samples": 5, "max_p95_ratio": 1.5, "min_p95_delta_ms": 25,
                   "max_error_rate_increase": 0.05},
}
# An issue reference: owner/repo#N or #N.
KNOWN_GAP_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]{0,38}/[A-Za-z0-9._-]{1,100})?#[0-9]{1,7}$")
NOT_MEASURED = "not_measured"
# A steward converge interval the cell may push: whole seconds or minutes.
INTERVAL_RE = re.compile(r"^([1-9][0-9]{0,3})([sm])$")
# Failed rows of these steps are printed as LOAD FINDING lines by "cycle".
FINDING_STEPS = (("config_push", "converge"), ("drift", "inject"), ("drift", "corrected"), ("drift", "error"),
                 ("workflow_run", "start"), ("workflow_run", "completed"))
# The mode the drift check sets by hand on the marker file.
DRIFT_MODE = "600"
# deploy/systemd/cfgms-testcell-load.service TimeoutStartSec (20min); a test pins
# the two together. cycle_budget adds every enabled scenario's longest wait;
# CYCLE_MARGIN_SECONDS is a rough allowance for the rest (API reads, uploads, the
# cell status read), not a measured bound.
UNIT_TIMEOUT_SECONDS = 1200
CYCLE_MARGIN_SECONDS = 300


def interval_seconds(v):
    """Seconds of a converge interval string ("60s", "2m"), else None."""
    m = INTERVAL_RE.fullmatch(v) if isinstance(v, str) else None
    if not m:
        return None
    return int(m.group(1)) * (60 if m.group(2) == "m" else 1)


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
            not all(x in SCENARIOS for x in s["scenarios"]) or len(set(s["scenarios"])) != len(s["scenarios"]):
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
    if not _int_in(cp["converge_seconds"], 10, 3600):
        raise cell.CompositionError("load.config_push.converge_seconds must be an integer from 10 to 3600")
    if cp["converge_known_gap"] is not None and not (
            isinstance(cp["converge_known_gap"], str) and KNOWN_GAP_RE.match(cp["converge_known_gap"])):
        raise cell.CompositionError("load.config_push.converge_known_gap must be an issue reference "
                                    "such as cfg-is/cfgms#1234, or null")
    if cp["converge_interval"] is not None:
        secs = interval_seconds(cp["converge_interval"])
        if secs is None or not 30 <= secs <= 600:
            raise cell.CompositionError("load.config_push.converge_interval must be a duration from 30s to 10m "
                                        "such as \"60s\" or \"2m\", or null")
    s["config_push"] = cp
    raw_drift = raw.get("drift")
    raw_drift = {} if raw_drift is None else raw_drift
    if not isinstance(raw_drift, dict) or set(raw_drift) - set(DEFAULTS["drift"]):
        raise cell.CompositionError("load.drift takes only correct_seconds")
    dr = dict(DEFAULTS["drift"], **raw_drift)
    if not _int_in(dr["correct_seconds"], 45, 1800):
        raise cell.CompositionError("load.drift.correct_seconds must be an integer from 45 to 1800")
    if "drift" in s["scenarios"]:
        # The file module has no monitor: only the steward's scheduled convergence pass
        # corrects a hand-made change, so the cell must push a short converge interval,
        # and the marker file exists only once config_push ran earlier in the cycle.
        if "config_push" not in s["scenarios"] or \
                s["scenarios"].index("config_push") > s["scenarios"].index("drift"):
            raise cell.CompositionError("load.scenarios: drift needs config_push earlier in the list")
        if cp["converge_interval"] is None:
            raise cell.CompositionError("load.scenarios: drift needs load.config_push.converge_interval")
        lo = interval_seconds(cp["converge_interval"]) + 15
        if not _int_in(dr["correct_seconds"], lo, min(1800, s["interval_seconds"] - 1)):
            raise cell.CompositionError(
                f"load.drift.correct_seconds must be an integer of at least the converge interval plus 15 s "
                f"({lo}) and less than load.interval_seconds")
    s["drift"] = dr
    th = dict(DEFAULTS["thresholds"], **(raw.get("thresholds") or {}))
    if not _int_in(th["min_samples"], 1, 100000) or not _num_in(th["max_p95_ratio"], 1.0, 100.0) or \
            not _int_in(th["min_p95_delta_ms"], 0, 3600000) or \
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
    s["kill_switch"] = scenarios.abs_path(raw.get("kill_switch"), "load.kill_switch (the cell's kill switch file)")
    s["testcell_config"] = (scenarios.abs_path(raw["testcell_config"], "load.testcell_config")
                            if raw.get("testcell_config") is not None else None)
    s["prometheus_compare"] = raw.get("prometheus_compare", "off")
    if s["prometheus_compare"] not in PROMETHEUS_COMPARE_MODES:
        raise cell.CompositionError(
            f"load.prometheus_compare must be one of {', '.join(PROMETHEUS_COMPARE_MODES)}")
    if s["prometheus_compare"] == "enforce" and not ENFORCE_AVAILABLE:
        raise cell.CompositionError(ENFORCE_REFUSED)
    if s["prometheus_compare"] != "off" and not s["testcell_config"]:
        raise cell.CompositionError("load.prometheus_compare measure or enforce needs load.testcell_config")
    s["data_lost_revisions"] = raw.get("data_lost_revisions", 3)
    if not _int_in(s["data_lost_revisions"], 1, 100):
        raise cell.CompositionError("load.data_lost_revisions must be an integer from 1 to 100")
    s["data_lost_days"] = raw.get("data_lost_days", 7)
    if not _int_in(s["data_lost_days"], 1, 90):
        raise cell.CompositionError("load.data_lost_days must be an integer from 1 to 90")
    s["deploy_max_seconds"] = raw.get("deploy_max_seconds", 7200)
    if not _int_in(s["deploy_max_seconds"], 300, 86400):
        raise cell.CompositionError("load.deploy_max_seconds must be an integer from 300 to 86400")
    s.update(scenarios.load_settings(raw, comp, s["scenarios"]))
    budget, parts = cycle_budget(s)
    if budget >= UNIT_TIMEOUT_SECONDS:
        raise cell.CompositionError(
            f"the enabled scenarios' longest waits ({' + '.join(parts)} + {CYCLE_MARGIN_SECONDS} s margin "
            f"= {budget} s) must stay below the load unit's TimeoutStartSec ({UNIT_TIMEOUT_SECONDS} s)")
    return s


def cycle_budget(s):
    """(seconds, parts): the worst case of one cycle, the sum of every enabled
    scenario's bounded waits plus CYCLE_MARGIN_SECONDS. The whole cycle must end
    inside the unit's TimeoutStartSec, or the unit stops it with SIGTERM mid-poll.
    Scenarios with no long wait (api_reads, api_read, web_session) are covered by
    the margin."""
    on, parts, total = s["scenarios"], [], CYCLE_MARGIN_SECONDS

    def add(name, secs):
        nonlocal total
        parts.append(f"{name} {secs} s")
        total += secs
    if "config_push" in on:
        add("load.config_push.timeout_seconds", s["config_push"]["timeout_seconds"])
        add("load.config_push.converge_seconds", s["config_push"]["converge_seconds"])
    if "drift" in on:
        add("load.drift.correct_seconds", s["drift"]["correct_seconds"])
    if scenarios.WORKFLOW_RUN in on:
        add("load.workflow_run.timeout_seconds", s[scenarios.WORKFLOW_RUN]["timeout_seconds"])
    return total, parts or ["no long waits"]


def read_revision(path):
    """The deployed controller revision, or "unknown" when the file is missing or malformed."""
    try:
        with open(path) as f:
            rev = f.readline().strip()
    except OSError:
        return "unknown"
    return rev if REVISION_RE.match(rev) else "unknown"


def _clip(text):
    """Controller CLI output for a result row or report: through the same
    terminal-safe step as the real-steward check's detail (realstewards
    terminal_safe: colours removed, any other control sequence, C1 control or
    undecodable byte withholds the whole text, then printable ASCII only), then
    clipped. No steward ID redaction: the load tenant's IDs are its own, so
    ASCII line breaks and tabs become spaces first (terminal_safe would delete
    them and glue the lines' words together; only C0 whitespace is mapped, so a
    C1 control still withholds)."""
    if text is None:
        return ""
    return realstewards.terminal_safe(str(text).translate(_ASCII_WHITESPACE_TO_SPACE))[:DETAIL_MAX]


_ASCII_WHITESPACE_TO_SPACE = {9: 32, 10: 32, 11: 32, 12: 32, 13: 32}


class Recorder:
    """Appends result rows as JSON lines to one file per UTC day."""

    def __init__(self, results_dir, now=None):
        self.dir = results_dir
        self.now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))

    def path(self):
        return os.path.join(self.dir, f"load-{self.now().strftime('%Y%m%d')}.jsonl")

    def stamp(self):
        return self.now().strftime("%Y-%m-%dT%H:%M:%SZ")

    def add(self, row):
        return self.write(dict(row, ts=self.stamp()))

    def write(self, row):
        """Append one row that already has its ts."""
        os.makedirs(self.dir, exist_ok=True)
        line = json.dumps(row, sort_keys=True) + "\n"
        path = self.path()
        # A line torn by a crash has no newline; start a fresh line so this row is
        # not glued onto it (the torn line alone is then skipped on read).
        if os.path.exists(path) and os.path.getsize(path) > 0:
            with open(path, "rb") as f:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    line = "\n" + line
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
        return row


class BufferedRecorder(Recorder):
    """Holds a cycle's rows in memory, each stamped when it was taken. flush()
    writes them, discard() drops them. The unattended cycle writes its rows only
    once it has checked that the running revision did not change while they were
    taken."""

    def __init__(self, results_dir, now=None):
        super().__init__(results_dir, now)
        self.rows = []

    def add(self, row):
        row = dict(row, ts=self.stamp())
        self.rows.append(row)
        return row

    def flush(self):
        rows, self.rows = self.rows, []
        for r in rows:
            self.write(r)
        return len(rows)

    def discard(self):
        n, self.rows = len(self.rows), []
        return n


class Context:
    def __init__(self, comp, settings, runner, clock, sleep, recorder, revision, kill=None, transport=None,
                 podman=None):
        self.comp, self.settings = comp, settings
        self.runner, self.clock, self.sleep = runner, clock, sleep
        self.recorder, self.revision = recorder, revision
        self.kill, self.transport = kill, transport
        self._podman = podman
        self.rows = None   # the cell's status rows (cell.status()["virtual"]), set by run_cycle
        self.converged = {}   # steward ID -> True once this cycle's config_push/converge row was ok

    @property
    def podman(self):
        if self._podman is None:
            self._podman = cell.Podman()
        return self._podman

    def check_kill(self, what):
        """Raise fence.Stopped unless the kill switch is confirmed released. Without a
        kill switch nothing is sent (fail closed)."""
        if self.kill is None:
            raise fence.Stopped(f"no kill switch configured; stopped before {what}")
        self.kill.check(what)

    def child(self, argv, timeout, what):
        """Run one controller CLI child after the kill switch check: no stdin, a
        timeout, no TLS-skip environment switches. Output is decoded as UTF-8 with
        undecodable bytes replaced by U+FFFD (as cell.run_cli does), so a raw
        byte such as 0x9B cannot raise; _clip then withholds a detail holding it."""
        self.check_kill(what)
        return self.runner(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, stdin=subprocess.DEVNULL, env=cell.cli_env())

    def guarded_runner(self, what):
        """A runner for cell.py helpers (which add the same child settings through
        cell.run_cli) that checks the kill switch first."""
        def run(argv, **kw):
            self.check_kill(what)
            return self.runner(argv, **kw)
        return run

    def cli(self, scenario, step, args, timeout=120, prefix=None):
        """Run one controller CLI call, record it, and return (ok, stdout)."""
        argv = list(prefix or self.comp["controller_cli"]) + list(args)
        t0 = self.clock()
        try:
            r = self.child(argv, timeout, what=f"{scenario}/{step}")
            ok, out, err = r.returncode == 0, r.stdout or "", r.stderr or ""
        except subprocess.TimeoutExpired:
            ok, out, err = False, "", f"timed out after {timeout}s"
        except OSError as e:
            ok, out, err = False, "", f"cannot run controller CLI: {e.strerror or e}"
        ms = int((self.clock() - t0) * 1000)
        self.record(scenario, step, ok, ms, "" if ok else (err or out))
        return ok, out

    def record(self, scenario, step, ok, ms, detail="", state=None):
        row = {"revision": self.revision, "scenario": scenario, "step": step,
               "ok": bool(ok), "ms": int(ms), "detail": _clip(redact(detail))}
        if state is not None:
            # NOT_MEASURED: kept out of a step's samples, errors and latency (summarize).
            row["state"] = state
        return self.recorder.add(row)


def scenario_api_reads(ctx, stewards, cycle_no):
    if not stewards:
        return
    ctx.cli("api_reads", "steward_status_selector", ["steward", "status", fence.target_selector(stewards), "--json"])
    ctx.cli("api_reads", "steward_list", ["steward", "list"])
    sid = stewards[cycle_no % len(stewards)]
    ctx.cli("api_reads", "steward_dna", ["steward", "dna", f"id:{sid}", "--json"])


def render_config(steward_id, base_path, file_name, marker, converge_interval=None):
    """A steward config with one file resource whose content changes every run.
    converge_interval, when set, is the steward's scheduled convergence interval
    (the drift scenario needs a short one)."""
    path = base_path.rstrip("/") + "/" + file_name
    interval = f"  converge_interval: {json.dumps(converge_interval)}\n" if converge_interval else ""
    return (
        "steward:\n"
        f"  id: {json.dumps(steward_id)}\n"
        f"{interval}"
        "\n"
        "resources:\n"
        "  - name: \"load-marker\"\n"
        "    module: \"file\"\n"
        "    config:\n"
        f"      path: {json.dumps(path)}\n"
        f"      allowed_base_path: {json.dumps(base_path)}\n"
        "      state: \"present\"\n"
        f"      content: {json.dumps(marker + chr(10))}\n"
        f"      permissions: {MARKER_PERMISSIONS}\n"
    )


# The marker file's mode: 420 is 0644. The file module reports the mode it
# observes as a four-digit octal string ("0644") in the steward's DNA attributes.
MARKER_PERMISSIONS = 420
MARKER_MODE = format(MARKER_PERMISSIONS, "04o")
OCTAL_MODE_RE = re.compile(r"^[0-7]{3,4}$")


def dna_attributes(out, stewards):
    """{steward_id: attributes} from "steward dna <id selector> --json" output. The
    CLI prints a list of {"key": "<hostname>#<steward id>", "success", "payload":
    {"data": {"attributes": {...}}}} (the DNA API's DNAInfo). Only the requested
    stewards are kept; an entry that failed or has no attributes is left out, so it
    reads as not converged yet."""
    try:
        doc = json.loads(out or "")
    except ValueError:
        return {}
    if not isinstance(doc, list):
        return {}
    wanted, found = set(stewards), {}
    for e in doc:
        if not isinstance(e, dict) or e.get("success") is not True or not isinstance(e.get("key"), str):
            continue
        sid = e["key"].rpartition("#")[2]
        payload = e.get("payload")
        data = payload.get("data") if isinstance(payload, dict) else None
        attrs = data.get("attributes") if isinstance(data, dict) else None
        if sid in wanted and isinstance(attrs, dict):
            found[sid] = attrs
    return found


def marker_mismatch(attrs, content):
    """"" when the DNA attributes show the pushed marker file, else a short reason.
    The file module's observed state is flattened into the attributes as content,
    mode and state. Observed values are steward-reported: only a mode that is a
    plain octal string is quoted back, never the content."""
    if attrs is None:
        return "no DNA read"
    if "content" not in attrs and "state" not in attrs:
        return "no file state in DNA"
    why = []
    if attrs.get("state") != "present":
        why.append("file not present")
    if attrs.get("content") != content:
        why.append("content differs")
    mode = attrs.get("mode")
    if mode != MARKER_MODE:
        shown = mode if isinstance(mode, str) and OCTAL_MODE_RE.match(mode) else "unreadable"
        why.append(f"mode {shown} (want {MARKER_MODE})")
    return ", ".join(why)


def check_convergence(ctx, stewards, content, t0):
    """Poll the stewards' DNA until each reports the pushed marker file or
    converge_seconds pass. Records one config_push/converge row per steward: ok with
    the time from the job submit (t0) to the read that first showed it, or failed
    with the steward ID and what still differs. The time is an upper bound: polling
    starts once the job has ended, after the job's own status polls.

    The CLI prints every steward's entry even when it exits non-zero because one
    steward's read failed, so the output is parsed whatever the exit code and each
    entry's own success field decides; unparsable output is no read. A DNA read
    that cannot run or times out is not a result either; polling continues until
    the deadline. Each read names only the stewards still pending
    (fence.target_selector), never a tag.

    Known product gap: after a sync_config apply the steward's module DNA holds the
    state read before the change (the executor caches the pre-Set Get), so the
    pushed content appears only after a later full convergence pass. With
    config_push.converge_known_gap set to the issue that tracks it, a steward whose
    only difference is the content gets a NOT_MEASURED row naming that issue
    instead of a failure: never ok, never a latency sample. A wrong mode, a missing
    file or no DNA read stays a failure."""
    cp = ctx.settings["config_push"]
    pending, last, latest_read = list(stewards), {}, {}
    deadline = ctx.clock() + cp["converge_seconds"]
    first = True
    while pending:
        if not first:
            ctx.sleep(5)
        first = False
        remaining = deadline - ctx.clock()
        if remaining <= 0:
            break
        try:
            r = ctx.child(list(ctx.comp["controller_cli"]) +
                          ["steward", "dna", fence.target_selector(pending), "--json"],
                          max(1, min(120, int(remaining))), "config_push/converge")
        except (subprocess.TimeoutExpired, OSError):
            for sid in pending:
                latest_read[sid] = False
            continue
        seen = dna_attributes(r.stdout, pending)
        now_ms = int((ctx.clock() - t0) * 1000)
        for sid in list(pending):
            why = marker_mismatch(seen.get(sid), content)
            latest_read[sid] = sid in seen
            if sid in seen or sid not in last:
                # A failed entry in this read keeps the reason an earlier read gave.
                last[sid] = why
            if not why:
                ctx.record("config_push", "converge", True, now_ms)
                ctx.converged[sid] = True
                pending.remove(sid)
    ms = int((ctx.clock() - t0) * 1000)
    gap = cp.get("converge_known_gap")
    for sid in pending:
        why = last.get(sid) or "no DNA read"
        if why != "no DNA read" and not latest_read.get(sid):
            # Only a steward whose latest read succeeded and still showed an earlier
            # content is the known gap below; one that stopped answering stays a
            # failure, and its reason says so.
            why += "; the latest DNA read failed"
        if gap and why == "content differs":
            ctx.record("config_push", "converge", False, ms,
                       f"{sid} not measured: DNA still showed an earlier content after "
                       f"{cp['converge_seconds']}s, known gap {gap}", state=NOT_MEASURED)
        else:
            ctx.record("config_push", "converge", False, ms,
                       f"{sid} not converged after {cp['converge_seconds']}s: {why}")


def scenario_config_push(ctx, stewards, cycle_no):
    cp = ctx.settings["config_push"]
    if not stewards:
        ctx.record("config_push", "upload", False, 0, "no target stewards confirmed in the load tenant")
        return
    # A content no earlier push had: a DNA read can only match it once this push is
    # applied. The cycle number alone repeats ("run" restarts at 0 on the same
    # revision), so the UTC time and a random nonce are added.
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    marker = f"cfgms-load {ctx.revision} cycle {cycle_no} {stamp} {secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory(prefix="cfgms-load-") as d:
        for sid in stewards:
            path = os.path.join(d, f"{sid}.cfg")
            with open(path, "w") as f:
                f.write(render_config(sid, cp["base_path"], cp["file_name"], marker, cp["converge_interval"]))
            ctx.cli("config_push", "upload", ["config", "upload", path, "--steward", sid, "--json"])
    t0 = ctx.clock()
    ok, out = ctx.cli("config_push", "job_submit",
                      ["job", "submit", "--selector", fence.target_selector(stewards),
                       "--batch-size", str(cp["batch_size"])])
    m = JOB_ID_RE.search(out) if ok else None
    if not m:
        if ok:
            ctx.record("config_push", "job", False, 0, "job submit printed no job ID")
        return
    count = job_target_count(out)
    if count != len(stewards):
        # The id selector names exactly the fenced stewards. A missing, unreadable or
        # different count means the job cannot be shown to match the fence, so it is
        # not followed or counted as a sample (fail closed). The submitted job is not
        # cancelled: the product has no cancel for batch jobs.
        seen = "an unreadable target count" if count is None else f"{count} stewards"
        ctx.record("config_push", "job", False, 0,
                   f"job targets {seen}, the fence confirmed {len(stewards)}")
        return
    job_id, status, out, last_err = m.group(1), "", "", ""
    deadline = t0 + cp["timeout_seconds"]
    while ctx.clock() < deadline:
        ctx.sleep(5)
        remaining = deadline - ctx.clock()
        if remaining <= 0:
            break
        # A status poll that times out or cannot run is not the job's result: keep
        # polling until the job's own deadline, and never past it.
        try:
            r = ctx.child(list(ctx.comp["controller_cli"]) + ["job", "status", job_id],
                          max(1, min(120, int(remaining))), "config_push/job_status")
        except subprocess.TimeoutExpired:
            last_err = "a status poll timed out"
            continue
        except OSError as e:
            last_err = f"cannot run controller CLI: {e.strerror or e}"
            continue
        sm = JOB_STATUS_RE.search(r.stdout or "")
        if r.returncode == 0 and sm:
            out, status = r.stdout, sm.group(1).lower()
        else:
            last_err = _clip(r.stderr or r.stdout or f"status poll exit {r.returncode}")
        if status in JOB_DONE:
            break
    ms = int((ctx.clock() - t0) * 1000)
    if status == "completed":
        ctx.record("config_push", "job", True, ms)
    elif status in JOB_DONE:
        failed = re.findall(r"steward-[A-Za-z0-9-]+", out)
        ctx.record("config_push", "job", False, ms, f"job {status}; failed stewards: {len(set(failed))}")
    else:
        why = f"; last poll error: {last_err}" if last_err else ""
        ctx.record("config_push", "job", False, ms,
                   f"job not finished after {cp['timeout_seconds']}s (last status {status or 'unknown'}){why}")
        # A job still running is not checked: some stewards may not have been sent
        # the sync yet, and the cycle has already spent its job budget.
        return
    # The job ended (completed or not): check what each steward actually applied.
    check_convergence(ctx, stewards, marker + "\n", t0)


def drift_container(ctx, sid):
    """(container name, None) for the steward's own container, or (None, reason).
    Only a row the target fence would accept counts (declared, the load tenant, a
    name with the cell's prefix), and exactly one such row may report the ID."""
    rows = [r for r in ctx.rows or [] if r.get("steward_id") == sid and r.get("declared") is True
            and r.get("tenant_id") == ctx.comp["load_tenant"] and isinstance(r.get("name"), str)
            and r["name"].startswith(ctx.comp["name_prefix"])]
    if not rows:
        return None, f"{sid}: no container in the cell status"
    if len(rows) > 1:
        return None, f"{sid}: {len(rows)} containers report this steward ID"
    return rows[0]["name"], None


# The restore's podman calls (label check, then the exec) must end well inside the
# unit's TimeoutStopSec (90 s) after a SIGTERM.
RESTORE_TIMEOUT_SECONDS = 20


def scenario_drift(ctx, stewards, cycle_no):
    """Hand-made drift on one steward per cycle, then time its correction.

    The steward is chosen by rotation (cycle number), its container from the cell's
    own status rows (drift_container; the label is checked again before each
    change). A steward whose config_push/converge row in this cycle was not ok is
    skipped: one drift/inject row in the not_measured state, nothing changed, since
    the pushed file is not shown to be in place. The drift is a chmod of the
    config_push marker file from the pushed mode to DRIFT_MODE inside the container
    (cell.Podman.chmod); the content is not touched. drift/inject records the
    change (failed when the file is not at the pushed mode beforehand).
    drift/corrected then reads the file's mode from the container every 5 s until
    it is back at the pushed mode: ok with the time from the change, or failed after
    drift.correct_seconds.

    Whatever ends the wait other than a correction (the deadline, an error, SIGTERM
    from the unit), the finally sets the pushed mode back after a kill switch
    check, and records a failed drift/corrected row saying why and whether the
    restore worked. The kill switch is checked before each chmod, not before the
    stat reads.

    The evidence is the file inside the container, not a steward-reported value,
    and only an octal mode is ever quoted. The file module has no monitor, so the
    correction comes from the steward's scheduled convergence pass
    (config_push.converge_interval, pushed with the marker config). Detection on the
    controller side is not measured: the controller's drift and compliance views
    (GET /api/v1/stewards/{id}/compliance) have no controller CLI command."""
    cp, dr = ctx.settings["config_push"], ctx.settings["drift"]
    if not stewards:
        return   # the fence contract: no targets, no action and no row (as api_reads)
    sid = stewards[cycle_no % len(stewards)]
    if ctx.converged.get(sid) is not True:
        ctx.record("drift", "inject", False, 0,
                   f"{sid} not measured: its config_push/converge in this cycle was not ok", state=NOT_MEASURED)
        return
    name, why = drift_container(ctx, sid)
    if why:
        ctx.record("drift", "inject", False, 0, why)
        return
    path = cp["base_path"].rstrip("/") + "/" + cp["file_name"]
    rt = ctx.podman
    with sigterm_raises():
        t0 = ctx.clock()
        try:
            before = rt.file_mode(name, path)
            if before is None or before.lstrip("0") != MARKER_MODE.lstrip("0"):
                ctx.record("drift", "inject", False, int((ctx.clock() - t0) * 1000),
                           f"{sid}: marker file {'unreadable' if before is None else 'mode ' + before} before "
                           f"the change (want {MARKER_MODE})")
                return
            ctx.check_kill("drift/inject")
        except cell.RuntimeFailure as e:
            ctx.record("drift", "inject", False, int((ctx.clock() - t0) * 1000), f"{sid}: {e}")
            return
        # From the chmod on, whatever ends this block other than a correction restores
        # the mode in the finally. A failed inject chmod restores too: it may have
        # timed out after changing the mode, and the read before it showed the pushed
        # mode, so setting that back is safe.
        ended, t1, injected, propagating = "interrupted", t0, False, False
        try:
            try:
                rt.chmod(name, DRIFT_MODE, path, from_mode=MARKER_MODE.lstrip("0"))
            except cell.RuntimeFailure as e:
                ended = str(e)
                return
            t1 = ctx.clock()
            ctx.record("drift", "inject", True, int((t1 - t0) * 1000))
            injected = True
            deadline = t1 + dr["correct_seconds"]
            while True:
                ctx.sleep(5)
                if ctx.clock() >= deadline:
                    ended = f"still drifted after {dr['correct_seconds']}s (converge interval {cp['converge_interval']})"
                    break
                try:
                    mode = rt.file_mode(name, path, timeout=max(1, min(30, int(deadline - ctx.clock()))))
                except cell.RuntimeFailure:
                    continue
                if mode is not None and mode.lstrip("0") == MARKER_MODE.lstrip("0"):
                    ended = None
                    ctx.record("drift", "corrected", True, int((ctx.clock() - t1) * 1000))
                    return
        except Exception as e:  # noqa: BLE001  (one finding: the corrected row below says why)
            ended = f"interrupted by {type(e).__name__}: {e}"
        except BaseException as e:   # Terminated, KeyboardInterrupt: restore, then let it end the cycle
            ended, propagating = f"interrupted by {type(e).__name__}", True
            raise
        finally:
            if ended is not None:
                def restore():
                    try:
                        ctx.check_kill("drift/restore")
                        # After a failed inject, set the mode back only if our chmod took
                        # effect (the file is at DRIFT_MODE): a refused inject (the file was
                        # not at 644 by then) changed nothing, and stays as it is.
                        rt.chmod(name, MARKER_MODE, path, timeout=RESTORE_TIMEOUT_SECONDS,
                                 from_mode=None if injected else DRIFT_MODE)
                        restored = "restored by the driver"
                    except cell.NothingChanged as e:
                        restored = (f"not restored: {e}" if injected else
                                    "the drift did not take effect; nothing to restore")
                    except (cell.RuntimeFailure, fence.Stopped, OSError, subprocess.SubprocessError) as e:
                        restored = f"not restored: {e}"
                    if injected:
                        ctx.record("drift", "corrected", False, int((ctx.clock() - t1) * 1000),
                                   f"{sid} {ended}; {restored}")
                    else:
                        # The inject itself failed or was interrupted: one inject row, no corrected row.
                        ctx.record("drift", "inject", False, int((ctx.clock() - t0) * 1000),
                                   f"{sid}: {ended}; {restored}")
                # SIGTERM cannot abort the restore; one noted during it still ends the
                # cycle afterwards (term.cleanup), now that the mode is back.
                term.cleanup(restore, propagating)

RUNNERS = {"api_reads": scenario_api_reads, "config_push": scenario_config_push, "drift": scenario_drift,
           **scenarios.RUNNERS}


def fenced_targets(ctx, rows):
    """The target fence (fence.confirmed_targets) with the controller's view read in
    one CLI call for exactly the candidate IDs. A failed confirmation is recorded as
    cell/targets and gives no targets."""
    def confirm(ids):
        return cell.controller_stewards(ctx.comp, fence.target_selector(ids), ctx.guarded_runner("cell/targets"))
    targets, err = fence.confirmed_targets(ctx.comp, rows, confirm)
    if err:
        ctx.record("cell", "targets", False, 0, err)
    return targets


def run_cycle(comp, settings, cycle_no, runner=subprocess.run, clock=time.monotonic,
              sleep=time.sleep, recorder=None, rows=None, transport=None, podman=None):
    """One pass over the enabled scenarios. A scenario that raises is recorded as a
    failed "error" step and the next scenario still runs. An engaged or unreadable
    kill switch ends the cycle, recorded once as cell/kill_switch."""
    recorder = recorder or Recorder(settings["results_dir"])
    ctx = Context(comp, settings, runner, clock, sleep, recorder, read_revision(settings["revision_file"]),
                  kill=fence.KillGuard(settings["kill_switch"]), transport=transport, podman=podman)
    try:
        ctx.check_kill("the cycle")
        # The identity controller_cli names must still be usable (a --bundle file can
        # disappear after load, and cfg would then fall back to default bundle paths).
        problem = cell.identity_problem(comp["controller_cli"])
        if problem:
            ctx.record("cell", "identity", False, 0, problem)
            return ctx.revision
        if rows is None:
            try:
                rows = cell.status(comp, ctx.podman)["virtual"]
            except Exception as e:  # noqa: BLE001  (podman unavailable is recorded, not fatal)
                ctx.record("cell", "status", False, 0, f"cannot read the cell: {e}")
                rows = []
        ctx.rows = rows
        stewards = fenced_targets(ctx, rows)
        if not stewards:
            # An empty fence means no action at all, in every scenario.
            ctx.record("cell", "no_targets", False, 0, "no target stewards confirmed in the load tenant")
            return ctx.revision
        # SIGTERM (the unit's stop or TimeoutStartSec) raises Terminated in any
        # scenario, so its cleanup runs (the drift restore, the grant run's end) and
        # the caller still writes the cycle's rows.
        with sigterm_raises():
            for name in settings["scenarios"]:
                try:
                    RUNNERS[name](ctx, stewards, cycle_no)
                except fence.Stopped:
                    raise
                except Exception as e:  # noqa: BLE001
                    # If the results file itself cannot be written, this raises OSError out of
                    # the cycle; run() reports it and keeps looping.
                    ctx.record(name, "error", False, 0, f"{type(e).__name__}: {e}")
    except fence.Stopped as e:
        ctx.record("cell", "kill_switch", False, 0, str(e))
    return ctx.revision


RESULT_KEYS = {"revision", "scenario", "step", "ok", "ms", "ts"}


def read_results(results_dir):
    """(rows, problems): every well-formed row, and one message per skipped line or
    unreadable file. A torn or undecodable line is skipped, never fatal."""
    rows, problems = [], []
    try:
        names = sorted(n for n in os.listdir(results_dir) if n.startswith("load-") and n.endswith(".jsonl"))
    except OSError:
        return rows, problems
    for n in names:
        try:
            with open(os.path.join(results_dir, n), encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f, 1):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        problems.append(f"{n}:{i}: skipped a malformed line")
                        continue
                    if isinstance(row, dict) and RESULT_KEYS <= row.keys():
                        rows.append(row)
                    else:
                        problems.append(f"{n}:{i}: skipped a line without the result fields")
        except OSError as e:
            problems.append(f"{n}: unreadable ({e.strerror or e})")
    return rows, problems


def _pct(values, p):
    """Nearest-rank percentile: the smallest value with at least p% of samples at or below it."""
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(p / 100.0 * len(s)) - 1))
    return s[k]


# Below this many latency samples, nearest-rank p95 is the maximum, so one slow
# sample would move it. Once-per-cycle steps have about 12 to 20 samples per build.
SMALL_SAMPLE = 20
P95_NEAREST_RANK, P95_LARGEST_DROPPED = "nearest-rank", "largest dropped"


def tail_p95(values):
    """(p95, rule). From SMALL_SAMPLE samples up: the nearest-rank p95. Below that:
    the nearest-rank p95 with the single largest sample dropped, so it takes two
    slow samples to move it. Below 3 samples it stays the plain nearest-rank p95
    (dropping one of two would report the minimum)."""
    if len(values) >= SMALL_SAMPLE or len(values) < 3:
        return _pct(values, 95), P95_NEAREST_RANK
    return _pct(sorted(values)[:-1], 95), P95_LARGEST_DROPPED


# How unlikely the share of slow samples must be by chance before a p95 growth is a
# regression. The check runs each cycle on some 30 steps, so 5% would be too weak.
MAX_CHANCE = 0.01


def slower_by_chance(base_slow, base_n, cand_slow, cand_n):
    """Fisher's exact test, one-sided: the probability that the candidate has cand_slow
    or more of all slow samples when both sides have the same share of them."""
    slow, total = base_slow + cand_slow, base_n + cand_n
    hits = sum(math.comb(cand_n, k) * math.comb(base_n, slow - k)
               for k in range(cand_slow, min(slow, cand_n) + 1))
    return hits / math.comb(total, slow)


def _ms(v):
    return "no latency samples" if v is None else f"{v} ms"


def _tail(b):
    return f"n={b.get('latency_n', 0)}, {b.get('p95_rule', P95_NEAREST_RANK)}"


def summarize(rows, now=None):
    """{revision: {"scenario/step": {...}}} plus each revision's last-seen time. Rows
    stamped more than 10 minutes in the future (a host clock gone wrong) are ignored,
    so one of them cannot become the candidate."""
    limit = ((now or datetime.datetime.now(datetime.timezone.utc))
             + datetime.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out, last = {}, {}
    for r in rows:
        if str(r["ts"]) > limit:
            continue
        rev, key = r["revision"], f"{r['scenario']}/{r['step']}"
        last[rev] = max(last.get(rev, r["ts"]), r["ts"])
        b = out.setdefault(rev, {}).setdefault(key, {"n": 0, "errors": 0, "ms": [], "not_measured": 0})
        if r.get("state") == NOT_MEASURED:
            # Counted, but never a sample, an error or a latency (check_convergence).
            b["not_measured"] += 1
            continue
        b["n"] += 1
        if r["ok"]:
            b["ms"].append(r["ms"])
        else:
            b["errors"] += 1
    for rev in out.values():
        for b in rev.values():
            b["error_rate"] = round(b["errors"] / b["n"], 4) if b["n"] else 0.0
            b["p50_ms"] = _pct(b["ms"], 50)
            b["p95_ms"], b["p95_rule"] = tail_p95(b["ms"])
            b["latency_n"] = len(b["ms"])
    return out, last


OK, REGRESSION, INSUFFICIENT = "ok", "regression", "insufficient"
# Steps the driver records only on failure (besides every "<scenario>/error").
FAILURE_ONLY_STEPS = {"cell/status", "cell/targets", "cell/kill_switch", "cell/no_targets", "cell/identity"}


# drift/corrected waits for the steward's next scheduled convergence pass, so its
# time is spread over 0 to converge_interval plus the pass itself and the 5 s poll.
# Two samples of that window differ by up to the whole interval whatever the code
# does: a p95 ratio against a baseline that happened to land early flagged a
# docs-only change twice (39 s -> 62 s, 34 s -> 56 s on a 60 s interval). The
# step regresses on latency only past interval + this slack.
DRIFT_CEILING_SLACK_S = 30


def latency_ceilings(settings):
    """{step key: (ceiling ms, baseline floor ms)} for steps whose latency is set by
    a schedule, not by the code under test. When the baseline p95 is at or above the
    floor (the baseline itself is schedule-bound: half the interval or more), a
    candidate p95 at or under the ceiling is not a latency regression. A baseline
    under the floor (correction got faster than the schedule, e.g. event-driven)
    gets the plain max_p95_ratio test, so a fall back to schedule-only correction is
    still flagged. Above the ceiling the ratio test always applies.

    The interval is today's setting; result rows do not record it, so a baseline
    measured under a different interval is judged against the current one. With
    drift.correct_seconds at or under the ceiling, every successful sample is under
    it and only a failed correction (the error rate) can flag the step."""
    secs = interval_seconds((settings.get("config_push") or {}).get("converge_interval"))
    if "drift" not in settings.get("scenarios", ()) or secs is None:
        return {}
    return {"drift/corrected": ((secs + DRIFT_CEILING_SLACK_S) * 1000, secs * 500)}


def compare(summary, last, thresholds, baseline=None, candidate=None, ceilings=None):
    """(verdict, baseline, candidate, regressions, notes); verdict is OK, REGRESSION or
    INSUFFICIENT.

    The default candidate is the revision with the most recent result (the one running
    now, also after a rollback), and the default baseline is the other revision with
    enough samples whose most recent result is the latest. A step regresses when its
    error rate rises by more than max_error_rate_increase, its p95 latency grows by more
    than max_p95_ratio and by more than min_p95_delta_ms milliseconds (a few ms of
    jitter on a fast step is not a regression) and either its median breaches the same
    two limits or it has more slow samples than chance explains (MAX_CHANCE), or it ran on the baseline and is
    missing on the candidate, with
    at least min_samples on the baseline side and, except for a missing step, on the
    candidate side. A step named in ceilings (latency_ceilings) whose baseline p95 is
    at or above the floor is a latency regression only when its candidate p95 is also
    above the ceiling. When no step
    could be compared at all, the verdict is INSUFFICIENT, never OK."""
    mins = thresholds["min_samples"]
    ceilings = ceilings or {}
    revs = sorted((r for r in summary if r != "unknown"), key=lambda r: last[r])
    candidate = candidate or (revs[-1] if revs else None)
    if candidate not in summary:
        return INSUFFICIENT, baseline, candidate, [], ["no results for the candidate revision"]

    def enough(rev):
        return any(b["n"] >= mins for b in summary[rev].values())

    if baseline is None:
        others = [r for r in revs if r != candidate and enough(r)]
        baseline = others[-1] if others else None
    if baseline not in summary or baseline == candidate:
        return INSUFFICIENT, baseline, candidate, [], ["no baseline revision with enough samples"]
    regressions, notes, compared = [], [], 0
    # A step missing on the candidate only counts once the candidate has run long
    # enough to have min_samples of some step; before that it may simply not have
    # reached the step yet (mid first cycle after a deploy).
    candidate_mature = enough(candidate)
    for key in sorted(set(summary[candidate]) | set(summary[baseline])):
        b, c = summary[baseline].get(key), summary[candidate].get(key)
        if b is None or b["n"] < mins:
            notes.append(f"{key}: not enough baseline samples")
            continue
        if c is None:
            if key in FAILURE_ONLY_STEPS or key.endswith("/error"):
                # Steps that are only ever recorded as failures (a scenario's "error"
                # step, cell/status) disappearing is an improvement. A real step that
                # always failed on the baseline and vanished is still a regression.
                notes.append(f"{key}: failed {b['n']} times on the baseline, absent on the candidate")
            elif not candidate_mature:
                notes.append(f"{key}: not run on the candidate yet")
            else:
                regressions.append(f"{key}: ran {b['n']} times on the baseline, never on the candidate")
                compared += 1
            continue
        if c["n"] < mins:
            nm = f", {c['not_measured']} not measured" if c.get("not_measured") else ""
            notes.append(f"{key}: not enough candidate samples ({c['n']} of {mins}, "
                         f"error rate {c['error_rate']:.2%}{nm})")
            continue
        compared += 1
        if c["error_rate"] - b["error_rate"] > thresholds["max_error_rate_increase"]:
            regressions.append(f"{key}: error rate {b['error_rate']:.2%} -> {c['error_rate']:.2%}")
        tail = f"p95 {_ms(b['p95_ms'])} -> {_ms(c['p95_ms'])} (baseline {_tail(b)}; candidate {_tail(c)})"
        ceiling, floor = ceilings.get(key, (None, None))
        delta_floor = thresholds.get("min_p95_delta_ms", 0)
        ratio_breach = bool(b["p95_ms"] and c["p95_ms"]
                            and c["p95_ms"] > b["p95_ms"] * thresholds["max_p95_ratio"])
        if ratio_breach and c["p95_ms"] - b["p95_ms"] <= delta_floor:
            notes.append(f"{key}: {tail}, under the {_ms(delta_floor)} floor")
        elif ratio_breach:
            if ceiling is not None and b["p95_ms"] >= floor and c["p95_ms"] <= ceiling:
                notes.append(f"{key}: {tail}, within the {_ms(ceiling)} schedule ceiling")
                continue
            limit = max(b["p95_ms"] * thresholds["max_p95_ratio"], b["p95_ms"] + delta_floor)
            b_slow, c_slow = (sum(ms > limit for ms in side["ms"]) for side in (b, c))
            tail += f"; over {limit:.0f} ms: {b_slow} of {len(b['ms'])} -> {c_slow} of {len(c['ms'])}"
            # A slower median is a step that is slow on most calls. The slow count alone
            # misses it: its limit sits above the baseline's tail, not above its typical call.
            median_breach = (c["p50_ms"] > b["p50_ms"] * thresholds["max_p95_ratio"]
                             and c["p50_ms"] - b["p50_ms"] > delta_floor)
            if median_breach:
                regressions.append(f"{key}: {tail}; median {_ms(b['p50_ms'])} -> {_ms(c['p50_ms'])}")
            elif slower_by_chance(b_slow, len(b["ms"]), c_slow, len(c["ms"])) > MAX_CHANCE:
                notes.append(f"{key}: {tail}, which chance can explain")
            else:
                regressions.append(f"{key}: {tail}")
        else:
            notes.append(f"{key}: {tail}")
    if regressions:
        return REGRESSION, baseline, candidate, regressions, notes
    if compared == 0:
        return INSUFFICIENT, baseline, candidate, [], notes + ["no step had enough samples on both revisions"]
    return OK, baseline, candidate, [], notes


def _same_revision(candidate, running):
    """True when the step candidate names the running revision: equal, or an
    abbreviation of it (at least 7 characters)."""
    return candidate == running or (len(candidate) >= 7 and running.startswith(candidate))


def _epoch(stamp):
    """Epoch seconds of a deploy-state time ("2026-11-30T12:00:00Z"), or None
    when it is missing or malformed (then nothing is mature)."""
    try:
        return datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def prometheus_compare(settings, candidate, prom=None, at=None):
    """The Prometheus half of compare: (verdict, reasons, findings, run). It
    measures the running controller revision from the testcell deploy state, so
    it is not run (INSUFFICIENT) when the step candidate is another revision."""
    cfg = load_testcell_config(settings["testcell_config"])
    state = DeployState(cfg.state_path).load()
    running = state["running"].get("controller", {}).get("revision")
    if not running:
        return INSUFFICIENT, ["no running controller revision in the testcell deploy state"], [], None
    if candidate and not _same_revision(candidate, running):
        return INSUFFICIENT, [f"Prometheus measures the running revision {running}, "
                              f"not the candidate {candidate}"], [], None
    # Either switch file engaged (or unreadable) flags the values and judges nothing.
    killed = any(KillSwitch(path).probe() is not None
                 for path in sorted({str(cfg.kill_switch_path), settings["kill_switch"]}))
    queries = [q for q in load_catalog().values() if q.kind == "load"]
    run = baseline.compare(queries, prom or Prometheus(cfg.prometheus_url), dict(cfg.query_params),
                           revision=running, store=baseline.BaselineStore(cfg.baselines_path),
                           cell=cfg.cell, excluded=set(state["no_retry"]), kill_switch=killed, at=at,
                           lost_within=settings["data_lost_revisions"],
                           lost_days=settings["data_lost_days"],
                           running_since=_epoch(state["running"].get("controller", {}).get("since")))
    verdict, reasons = baseline.verdict(run)
    return verdict, reasons, baseline.findings(run), run


def prometheus_failure(e):
    """The insufficient reason for a Prometheus part that failed while running.
    testcell's own configuration and catalog errors are written not to echo
    secrets (prom.url_problem); anything else is named by its type only."""
    if isinstance(e, (ConfigError, CatalogError)):
        return f"testcell: {e}"
    return f"the Prometheus part failed ({type(e).__name__})"


def fold(*verdicts):
    """One verdict for both parts: any regression, else any insufficient, else ok."""
    if REGRESSION in verdicts:
        return REGRESSION
    return INSUFFICIENT if INSUFFICIENT in verdicts else OK


def step_findings(settings, baseline_rev, candidate, regressions):
    return [{"kind": "regression", "candidate": candidate, "baseline": baseline_rev, "text": r,
             "detail": {"source": "steps", "thresholds": settings["thresholds"]}} for r in regressions]


def _fmt(v):
    return "no data" if v is None else f"{v:g}"


# -- unattended cycle ---------------------------------------------------------------

# Seconds a marker's start time may lie in the future (clock skew between the
# host that runs the deploy and this one) before it reads as broken.
MARKER_FUTURE_SLACK = 300


class Hold:
    """Why the unattended cycle must not run or record now. failure is True when
    it should show as a unit failure (exit 1): a hold older than deploy_max_seconds
    or a state that cannot be read; otherwise it is a normal skip (exit 0)."""

    def __init__(self, reason, failure=False):
        self.reason, self.failure = reason, failure


def deploy_hold(settings, cfg, now):
    """(fingerprint, hold). fingerprint is (revision_file revision, running
    controller revision, its start time, deploy generation); hold is None when the
    cell is stable. The generation is counted up by every "testcell deploy begin"
    and never reset, so a deploy that begins and ends between the two checks of one
    cycle still changes the fingerprint.

    The cell is stable when no deploy marker is present (testcell deploy begin/end),
    the deploy state names a running controller revision, and revision_file names
    the same revision. A deploy path writes the marker before it changes anything,
    stamps the running revision (testcell deploy running set) once every controller
    node runs it, writes revision_file, and removes the marker. A path that writes
    no marker is still seen when a cycle spans the stamp or the revision_file write:
    the fingerprint then differs between the two checks."""
    max_age = settings["deploy_max_seconds"]
    marker = DeployMarker(cfg.deploy_marker_path).probe()
    if marker is not None:
        if "error" in marker:
            return None, Hold(f"{marker['error']} ({cfg.deploy_marker_path})", failure=True)
        since = _epoch(marker.get("since"))
        what = (f"deploy marker {cfg.deploy_marker_path} (revision {marker.get('revision') or 'unknown'}, "
                f"by {marker.get('by') or 'unknown'}, since {marker.get('since') or 'unknown'})")
        if since is None or since > now + MARKER_FUTURE_SLACK:
            return None, Hold(f"{what} has no usable start time; remove it with 'testcell deploy end' "
                              "once no deploy is running", failure=True)
        if now - since > max_age:
            return None, Hold(f"{what} is older than load.deploy_max_seconds ({max_age} s); a deploy that "
                              "stopped without 'testcell deploy end' leaves it behind", failure=True)
        return None, Hold(f"a deploy is in progress: {what}")
    try:
        state = DeployState(cfg.state_path).load()
    except (OSError, ValueError) as e:
        return None, Hold(f"the deploy state cannot be read ({type(e).__name__})", failure=True)
    running = state["running"].get("controller") or {}
    rev = running.get("revision")
    if not isinstance(rev, str) or not rev:
        return None, Hold("no running controller revision in the deploy state "
                          "(testcell deploy running set)", failure=True)
    deployed = read_revision(settings["revision_file"])
    if deployed == "unknown":
        return None, Hold(f"load.revision_file {settings['revision_file']} holds no revision", failure=True)
    if not (_same_revision(deployed, rev) or _same_revision(rev, deployed)):
        what = (f"revision_file names {deployed} but the deploy state runs {rev} "
                f"(since {running.get('since') or 'unknown'})")
        since = _epoch(running.get("since"))
        if since is not None and now - since > max_age:
            return None, Hold(f"{what} for longer than load.deploy_max_seconds ({max_age} s); "
                              "the deploy path did not finish writing revision_file", failure=True)
        return None, Hold(f"a deploy has not finished: {what}")
    return (deployed, rev, running.get("since"), state.get("deploy_generation", 0)), None


def _killed(settings, cfg):
    """(path, reason) of the first engaged kill switch among load.kill_switch and
    the testcell state_dir/KILL (normally the same file), or None."""
    for path in sorted({settings["kill_switch"], str(cfg.kill_switch_path)}):
        why = KillSwitch(path).probe()
        if why is not None:
            return path, why
    return None


def unattended_cycle(comp, settings, out, runner=subprocess.run, now=time.time, recorder=None):
    """One unattended cycle; returns the exit code. Every outcome prints one
    "load: cycle ..." line."""
    cfg = load_testcell_config(settings["testcell_config"])
    cycle_no = int(now() // settings["interval_seconds"])
    killed = _killed(settings, cfg)
    if killed:
        print(f"load: cycle {cycle_no} skipped: {killed[1]} ({killed[0]}); no controller call, "
              "nothing recorded or compared", file=out, flush=True)
        return 0
    fingerprint, hold = deploy_hold(settings, cfg, now())
    if hold:
        print(f"load: cycle {cycle_no} skipped: {hold.reason}", file=out, flush=True)
        return 1 if hold.failure else 0
    rec = recorder or BufferedRecorder(settings["results_dir"])
    terminated = None
    try:
        rev = run_cycle(comp, settings, cycle_no, runner=runner, recorder=rec)
    except Terminated as e:
        # SIGTERM during a scenario: its cleanup has run (the drift restore, the grant
        # run's end) and recorded why. The rows taken so far are written (after the same deploy
        # check) so the finding is not lost; there is no compare.
        terminated = e
        rev = next((r["revision"] for r in getattr(rec, "rows", [])), read_revision(settings["revision_file"]))
    except Exception as e:  # noqa: BLE001
        rec.discard()
        print(f"load: cycle {cycle_no} failed: {type(e).__name__}: {e}", file=out, flush=True)
        return 1
    # Check again before anything is written or compared.
    after, hold = deploy_hold(settings, cfg, now())
    if hold or after != fingerprint:
        n = rec.discard()
        why = hold.reason if hold else (f"the running revision changed during the cycle "
                                         f"({' '.join(map(str, fingerprint))} -> {' '.join(map(str, after))})")
        print(f"load: cycle {cycle_no} discarded {n} result row(s), recorded against no revision: {why}",
              file=out, flush=True)
        return 1 if hold and hold.failure else 0
    failed = [r for r in getattr(rec, "rows", []) if (r.get("scenario"), r.get("step")) in FINDING_STEPS
              and not r.get("ok")]
    findings = [r for r in failed if r.get("state") != NOT_MEASURED]
    gap_rows = [r for r in failed if r.get("state") == NOT_MEASURED and r["scenario"] == "config_push"]
    other_notes = [r for r in failed if r.get("state") == NOT_MEASURED and r["scenario"] != "config_push"]
    try:
        n = rec.flush()
    except OSError as e:
        print(f"load: cycle {cycle_no} failed: results not written: {type(e).__name__}: {e}",
              file=out, flush=True)
        return 1
    print(f"load: cycle {cycle_no} recorded {n} result row(s) on revision {rev}", file=out, flush=True)
    for r in findings:
        # The detail went through _clip when the row was recorded.
        print(f"LOAD FINDING {r['scenario']}/{r['step']} on {rev}: {r['detail']}", file=out, flush=True)
    if gap_rows:
        print(f"LOAD NOTE config_push/converge on {rev}: {len(gap_rows)} steward(s) not measured, "
              f"known gap {settings['config_push']['converge_known_gap']}", file=out, flush=True)
    for r in other_notes:
        print(f"LOAD NOTE {r['scenario']}/{r['step']} on {rev}: {r['detail']}", file=out, flush=True)
    if terminated is not None:
        print(f"load: cycle {cycle_no} terminated ({terminated}); compare skipped", file=out, flush=True)
        return 1
    killed = _killed(settings, cfg)
    if killed:
        print(f"load: cycle {cycle_no} compare skipped: {killed[1]} ({killed[0]})", file=out, flush=True)
        return 0
    # The rows were taken on a stable revision; a deploy that starts now must not
    # have its first moments judged. Compare names the flushed revision, so a row
    # another writer adds meanwhile cannot change the candidate.
    later, hold = deploy_hold(settings, cfg, now())
    if hold or later != fingerprint:
        why = hold.reason if hold else "the running revision changed after the rows were written"
        print(f"load: cycle {cycle_no} compare skipped: {why}", file=out, flush=True)
        return 1 if hold and hold.failure else 0
    return run_compare(settings, out, alert=True, candidate=rev)


# -- results retention --------------------------------------------------------------

RESULT_FILE_RE = re.compile(r"^load-(\d{8})\.jsonl$")


def _file_revisions(path):
    """{revision: last ts} of one results file; malformed lines are ignored."""
    revs = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and RESULT_KEYS <= row.keys() and row["revision"] != "unknown":
                rev, ts = str(row["revision"]), str(row["ts"])
                revs[rev] = max(revs.get(rev, ts), ts)
    return revs


def _file_date(name):
    try:
        return datetime.datetime.strptime(RESULT_FILE_RE.match(name).group(1), "%Y%m%d").date()
    except ValueError:
        return None


def compare_revisions(results_dir, thresholds):
    """{baseline, candidate}: the revisions compare takes by default from these
    results (the same selection, compare()), without the ones it cannot name."""
    rows, _ = read_results(results_dir)
    summary, last = summarize(rows)
    _, base, cand, _, _ = compare(summary, last, thresholds)
    return {r for r in (base, cand) if r}


def prune_results(results_dir, keep_days, today, thresholds):
    """(removed, kept, problems). A file is old when its date is more than keep_days
    before today (a datetime.date, UTC). Old files are removed, except every file
    that holds a row of the revision compare takes as its baseline or as its
    candidate (compare_revisions, the selection compare itself makes): pruning never
    changes what compare compares. Only regular files named load-YYYYMMDD.jsonl are
    touched; a symlink or an unreadable file is reported and kept."""
    cutoff = today - datetime.timedelta(days=keep_days)
    removed, kept, problems = [], [], []
    try:
        names = sorted(n for n in os.listdir(results_dir) if RESULT_FILE_RE.match(n))
    except FileNotFoundError:
        return removed, kept, problems
    protect = compare_revisions(results_dir, thresholds)
    for n in names:
        d = _file_date(n)
        if d is None or d >= cutoff:
            continue
        path = os.path.join(results_dir, n)
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                problems.append(f"{n}: not a regular file, kept")
                continue
            revs = _file_revisions(path)
        except OSError as e:
            problems.append(f"{n}: unreadable ({e.strerror or e}), kept")
            continue
        if protect & set(revs):
            kept.append(n)
            continue
        try:
            os.unlink(path)
            removed.append(n)
        except OSError as e:
            problems.append(f"{n}: not removed ({e.strerror or e})")
    return removed, kept, problems


def prune_command(settings, keep_days, out, today=None):
    """prune-results; returns the exit code (1 when a file could not be removed)."""
    why = KillSwitch(settings["kill_switch"]).probe()
    if why is not None:
        print(f"load: results not pruned: {why} ({settings['kill_switch']})", file=out)
        return 0
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    removed, kept, problems = prune_results(settings["results_dir"], keep_days, today, settings["thresholds"])
    for p in problems:
        print(f"load: prune: {p}", file=out)
    for n in kept:
        print(f"load: prune: kept {n}: it holds rows of the revision compare takes as its baseline "
              "or candidate", file=out)
    print(f"load: pruned {len(removed)} results file(s) older than {keep_days} day(s) from "
          f"{settings['results_dir']}", file=out)
    return 1 if any("not removed" in p for p in problems) else 0


def run_compare(settings, out, alert=False, baseline_rev=None, candidate=None):
    """The one load compare ("compare", and the last step of "cycle"): prints the
    verdict lines and returns the exit code (0 ok, 3 regression, 4 insufficient)."""
    rows, problems = read_results(settings["results_dir"])
    summary, last = summarize(rows)
    verdict, base, cand, regs, notes = compare(summary, last, settings["thresholds"],
                                                baseline_rev, candidate, latency_ceilings(settings))
    for p in problems:
        print(f"LOAD NOTE {p}", file=out)
    for r in regs:
        print(f"LOAD REGRESSION {cand} vs {base}: {r}", file=out)
    for n in notes:
        print(f"LOAD NOTE {n}", file=out)
    why = ["steps: nothing could be compared"] if verdict == INSUFFICIENT else []
    found = step_findings(settings, base, cand, regs) if verdict == REGRESSION else []
    pverdict, pmode = OK, settings["prometheus_compare"]
    if pmode == "off":
        print("LOAD NOTE prometheus load queries not run (load.prometheus_compare is off)", file=out)
    else:
        try:
            pverdict, reasons, pfound, run = prometheus_compare(settings, cand)
        except Exception as e:  # noqa: BLE001
            # The Prometheus part never takes the step verdict or the step
            # alert down with it. Found while running (not at load time), any
            # failure makes it insufficient; only the type is shown for an
            # unexpected one, whose message could hold a URL or file content.
            pverdict, reasons, pfound, run = INSUFFICIENT, [prometheus_failure(e)], [], None
        if pmode == "measure":
            reasons = [f"(measure, not part of the verdict) {r}" for r in reasons]
        for c in (run.comparisons if run else []):
            prev = "-" if c.previous_revision is None else f"{_fmt(c.previous_value)}@{c.previous_revision}"
            if c.previous_revision is not None:
                prev += baseline.reference_note(c)
            if c.allowed is not None:
                prev += (f" allowance={_fmt(c.allowed)} (noise spread={_fmt(c.noise_spread or 0)}, "
                         f"bucket={_fmt(c.noise_bucket or 0)})")
            err = f" error: {c.error}" if c.error else ""
            print(f"LOAD SERIES {c.status} {c.name} value={_fmt(c.value)} previous={prev}{err}", file=out)
        label = "LOAD REGRESSION" if pmode == "enforce" else "LOAD NOTE prometheus: (measure) regression"
        for f in pfound:
            if f["kind"] == "regression":
                print(f"{label} {f['candidate']} vs {f['baseline']}: {f['text']}", file=out)
        for r in reasons:
            print(f"LOAD NOTE prometheus: {r}", file=out)
        if pmode == "measure":
            pverdict = OK  # printed and recorded only: never the verdict, never an alert
        else:
            if pverdict == INSUFFICIENT:
                why += [f"prometheus: {r}" for r in reasons]
            found += pfound
    final = fold(verdict, pverdict)
    if alert and found:
        raised, failure = [], None
        try:
            baseline.raise_load_alerts(AlertSink(settings["alert_sink"]), settings.get("cell_name", ""),
                                       found, out=raised)
        except Exception as e:  # noqa: BLE001
            # The verdict stands whatever the sink does: a sink that cannot
            # be written is reported, never turned into exit 1 or 0.
            failure = e
        for key, aid, created in raised:
            print(f"LOAD ALERT {aid} {key} ({'new' if created else 'already open'})", file=out)
        if failure is not None:
            written = {key for key, _, _ in raised}
            missed = [f for f in found
                      if baseline.alert_key(f["kind"], f["candidate"], f["baseline"]) not in written]
            print(f"LOAD NOTE alert sink {settings['alert_sink']} not written ({type(failure).__name__}); "
                  f"{len(missed)} finding(s) not alerted", file=out)
    if final == OK:
        print(f"LOAD OK {cand} vs {base}", file=out)
        return 0
    if final == INSUFFICIENT:
        print(f"LOAD INSUFFICIENT {cand} vs {base or 'none'}: {'; '.join(why)}", file=out)
        return 4
    return 3


def main(argv=None, runner=subprocess.run, out=sys.stdout):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--composition", required=True)
    sub = ap.add_subparsers(dest="command", required=True)
    rp = sub.add_parser("run")
    rp.add_argument("--once", action="store_true")
    sub.add_parser("cycle", help="one unattended cycle: skip while killed or during a deploy, "
                                 "run once, record only on a stable revision, then compare --alert")
    pr = sub.add_parser("prune-results", help="remove results files older than --keep-days")
    pr.add_argument("--keep-days", type=int, required=True)
    sub.add_parser("report")
    cp = sub.add_parser("compare")
    cp.add_argument("--baseline")
    cp.add_argument("--candidate")
    cp.add_argument("--alert", action="store_true",
                    help="raise warnings in load.alert_sink: step regressions always; with "
                         "load.prometheus_compare enforce also series regressions and lost series "
                         "(data-lost); measure raises none for series")
    args = ap.parse_args(argv)
    credstore.disable_core_dumps()   # the grant credential is held in memory
    try:
        for flag in ("baseline", "candidate"):
            v = getattr(args, flag, None)
            if v is not None and not REVISION_RE.match(v):
                raise cell.CompositionError(f"--{flag} must be a revision (letters, digits, '.', '_', '+', '-')")
        comp = cell.load_composition(args.composition)
        settings = load_settings(comp)
        if args.command == "cycle":
            # The unattended cycle reads the deploy state and the deploy marker from
            # the testcell state dir, and always alerts.
            if not settings["testcell_config"]:
                raise cell.CompositionError("cycle needs load.testcell_config (the deploy state, the deploy "
                                            "marker and the cell's kill switch)")
            if not settings.get("alert_sink"):
                raise cell.CompositionError("cycle needs load.alert_sink (it runs compare --alert)")
        if args.command == "prune-results" and not _int_in(args.keep_days, 1, 3650):
            raise cell.CompositionError("--keep-days must be an integer from 1 to 3650")
        if getattr(args, "alert", False) and not settings.get("alert_sink"):
            # Checked at load time, before anything is compared, so it can never
            # hide a regression found in the same run.
            raise cell.CompositionError("compare --alert needs load.alert_sink")
        if args.command == "run":
            # A scheduler that starts "run --once" every interval gets a fresh process
            # each time, so the cycle number comes from the clock: rotating steps (the
            # DNA read) still move across stewards from one scheduled run to the next.
            cycle_no = int(time.time() // settings["interval_seconds"]) if args.once else 0
            while True:
                started = time.monotonic()
                try:
                    rev = run_cycle(comp, settings, cycle_no, runner=runner)
                    print(f"load: cycle {cycle_no} done on revision {rev}", file=out, flush=True)
                except Terminated as e:
                    # The drift scenario restored its change; rows already written stay.
                    print(f"load: cycle {cycle_no} terminated ({e})", file=out, flush=True)
                    return 1
                except Exception as e:  # noqa: BLE001  (the loop never stops on a cycle failure)
                    print(f"load: cycle {cycle_no} failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                    if args.once:
                        return 1
                if args.once:
                    return 0
                cycle_no += 1
                time.sleep(max(0, settings["interval_seconds"] - (time.monotonic() - started)))
        if args.command == "cycle":
            return unattended_cycle(comp, settings, out, runner=runner)
        if args.command == "prune-results":
            return prune_command(settings, args.keep_days, out)
        if args.command == "report":
            rows, problems = read_results(settings["results_dir"])
            summary, last = summarize(rows)
            for steps in summary.values():
                for step in steps.values():
                    step.pop("ms", None)   # compare needs the raw samples; a report does not
            json.dump({"revisions": summary, "skipped": problems}, out, indent=2, sort_keys=True)
            print(file=out)
            return 0
        return run_compare(settings, out, args.alert, args.baseline, args.candidate)
    except (ConfigError, CatalogError) as e:
        print(f"load: testcell: {e}", file=sys.stderr)
        return 2
    except cell.CompositionError as e:
        print(f"load: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
