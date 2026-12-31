#!/usr/bin/env python3
"""Tests for the synthetic load driver. Run: python3 testcell/tests/driver_test.py"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "load"))
sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
sys.path.insert(2, str(Path(__file__).resolve().parent))

import cell  # noqa: E402
import driver  # noqa: E402
import realstewards  # noqa: E402
from alerts import AlertSink  # noqa: E402
from cellstate import DeployState, KillSwitch  # noqa: E402
from queries import load_catalog  # noqa: E402
from queries_test import PromServer  # noqa: E402

SID1, SID2 = "steward-1795-aaa", "steward-1795-bbb"
JOB = "b13b0aa9-2561-46f2-acd5-d1787acca0a8"


def composition(tmp, **load_over):
    # kill_switch is a required setting; the file does not exist, so the switch is released.
    load = {"revision_file": os.path.join(tmp, "rev"), "results_dir": os.path.join(tmp, "results"),
            "scenarios": ["api_reads", "config_push"], "kill_switch": os.path.join(tmp, "KILL")}
    load.update(load_over)
    return cell.validate({
        "image": "localhost/cfgms-vsteward:v1", "count": 2, "name_prefix": "vsteward-",
        "mac_prefix": "02:cf:00:00", "network": {"name": "vsteward", "mtu": 1500},
        "controller_url": "https://controller.example:9080",
        "controller_ca": "/etc/cfgms-testcell/controller-ca.crt",
        "token_secret": "cfgms-load-regtoken", "load_tenant": "load-synthetic",
        "tags": ["synthetic", "vsteward"], "controller_cli": ["cfg", "--authenticator", "load-admin"],
        "load": load,
    })


# cell.status() marks every member row "declared"; the target fence requires it.
ROWS = [
    {"name": "vsteward-002", "steward_id": SID2, "tenant_id": "load-synthetic", "declared": True},
    {"name": "vsteward-001", "steward_id": SID1, "tenant_id": "load-synthetic", "declared": True},
    {"name": "vsteward-003", "steward_id": None, "tenant_id": None, "pending_id": "pending-ab", "declared": True},
    {"name": "vsteward-004", "steward_id": "steward-1795-ccc", "tenant_id": "other", "declared": True},
]
# What the controller reports for each steward (cfg steward status id:... --json).
CONTROLLER = {SID1: "load-synthetic", SID2: "load-synthetic", "steward-1795-ccc": "other"}


def status_json(pairs):
    return json.dumps([{"success": True, "payload": {"data": {"id": s, "tenant_id": t}}} for s, t in pairs])


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def dna_json(entries):
    """"steward dna <selector> --json" output: one entry per (steward ID, attributes)."""
    return json.dumps([{"key": f"vsteward#{sid}", "success": True,
                        "payload": {"data": {"hostname": "vsteward", "attributes": attrs}}}
                       for sid, attrs in entries])


def uploaded_file_state(cfg):
    """The file attributes a steward reports in DNA once it applied an uploaded
    load config (the file module's observed state, flattened)."""
    line = [ln for ln in cfg.splitlines() if ln.strip().startswith("content:")][0]
    return {"content": json.loads(line.split(":", 1)[1]), "mode": "0644", "state": "present",
            "type": "file", "os": "linux"}


class FakeCLI:
    """Records argv and answers controller CLI calls from a table of handlers.
    Each call advances the clock by `cost` seconds. The target fence's
    confirmation (steward status id:<ids> --json) is answered from `controller`
    before the handler table; the keyword arguments every child gets (stdin, env)
    are recorded in `kwargs`. Without a ("steward", "dna") handler, a DNA read
    reports, for each named steward, the file state of the config last uploaded
    to it (a steward that applied it at once)."""

    def __init__(self, clock, handlers=None, cost=0.25, controller=None, dna_lag=False):
        self.calls, self.clock, self.handlers, self.cost = [], clock, handlers or {}, cost
        self.uploaded, self.kwargs = {}, []
        # dna_lag models the product's DNA after an apply: the state read before the
        # change, i.e. the config uploaded before the last one (cfgms executor caches
        # the pre-Set Get).
        self.dna_lag, self.previous = dna_lag, {}
        self.controller = CONTROLLER if controller is None else controller

    def __call__(self, argv, capture_output=True, text=True, timeout=None, **kw):
        self.calls.append(list(argv))
        self.kwargs.append(dict(kw, timeout=timeout))
        self.clock.t += self.cost
        args = argv[3:]  # drop "cfg --authenticator load-admin"
        if args[:2] == ["steward", "status"] and args[2].startswith("id:"):
            ids = args[2][3:].split(",")
            return subprocess.CompletedProcess(argv, 0, status_json(
                (s, self.controller[s]) for s in ids if s in self.controller), "")
        if args[:2] == ["config", "upload"]:
            if args[4] in self.uploaded:
                self.previous[args[4]] = self.uploaded[args[4]]
            with open(args[2]) as f:
                self.uploaded[args[4]] = f.read()
        for prefix, h in self.handlers.items():
            if tuple(args[:len(prefix)]) == prefix:
                return h(args) if callable(h) else h
        if args[:2] == ["steward", "dna"] and args[2].startswith("id:"):
            ids = args[2][3:].split(",")
            applied = self.previous if self.dna_lag else self.uploaded
            return subprocess.CompletedProcess(argv, 0, dna_json(
                (s, uploaded_file_state(applied[s]) if s in applied else {"os": "linux"})
                for s in ids), "")
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")


def done(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def job_handlers(statuses):
    seq = iter(statuses)
    return {
        ("job", "submit"): done(0, f"Job ID:       {JOB}\nStatus:       pending\nTarget count: 2\n"),
        ("job", "status"): lambda a: done(0, next(seq)),
    }


def results(tmp):
    return driver.read_results(os.path.join(tmp, "results"))[0]


def job_row(rows):
    return [r for r in rows if r["scenario"] == "config_push" and r["step"] == "job"][-1]


class SettingsTests(unittest.TestCase):
    def test_defaults_and_job_selector_from_last_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = driver.load_settings(composition(tmp))
        self.assertEqual(s["interval_seconds"], 300)
        self.assertEqual(s["job_selector"], "tag:vsteward")
        self.assertEqual(s["config_push"]["base_path"], "/var/lib")
        self.assertEqual(s["thresholds"]["min_samples"], 5)

    def test_rejects_bad_values(self):
        bad = [
            {"scenarios": ["live_query"]},
            {"scenarios": []},
            {"interval_seconds": 5},
            {"job_selector": "all"},
            {"job_selector": "tag:x; rm"},
            {"config_push": {"base_path": "relative"}},
            {"config_push": {"base_path": "/var/../etc"}},
            {"config_push": {"file_name": "../x"}},
            {"thresholds": {"max_p95_ratio": 0.5}},
            {"thresholds": {"min_p95_delta_ms": -1}},
            {"thresholds": {"min_p95_delta_ms": 2.5}},
            {"alert_sink": ""},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for over in bad:
                with self.subTest(over=over), self.assertRaises(cell.CompositionError):
                    driver.load_settings(composition(tmp, **over))

    def test_requires_load_section_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = composition(tmp)
            del c["load"]
            with self.assertRaises(cell.CompositionError):
                driver.load_settings(c)
            c = composition(tmp)
            c["controller_cli"] = []
            with self.assertRaises(cell.CompositionError):
                driver.load_settings(c)


class RevisionTests(unittest.TestCase):
    def test_reads_first_line_or_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "rev")
            self.assertEqual(driver.read_revision(p), "unknown")
            Path(p).write_text("7912ea409dd53bb603bfeedb5b02e5a2f82c29e1\nextra\n")
            self.assertEqual(driver.read_revision(p), "7912ea409dd53bb603bfeedb5b02e5a2f82c29e1")
            Path(p).write_text("bad value with spaces\n")
            self.assertEqual(driver.read_revision(p), "unknown")


class ConfigRenderTests(unittest.TestCase):
    def test_render_is_valid_and_quotes_values(self):
        text = driver.render_config(SID1, "/var/lib", "cfgms-load-marker", 'rev "x" cycle 3')
        self.assertIn(f'id: "{SID1}"', text)
        self.assertIn('path: "/var/lib/cfgms-load-marker"', text)
        self.assertIn('allowed_base_path: "/var/lib"', text)
        self.assertIn('content: "rev \\"x\\" cycle 3\\n"', text)
        self.assertIn("permissions: 420", text)


class CycleTests(unittest.TestCase):
    def run_cycle(self, tmp, handlers, rows=ROWS, cycle_no=0, **load_over):
        Path(tmp, "rev").write_text("abc1234\n")
        clock = FakeClock()
        cli = FakeCLI(clock, handlers)
        comp = composition(tmp, **load_over)
        driver.run_cycle(comp, driver.load_settings(comp), cycle_no, runner=cli, clock=clock,
                         sleep=clock.sleep, rows=rows)
        return cli, results(tmp)

    def test_full_cycle_records_every_step_on_the_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, rows = self.run_cycle(tmp, job_handlers(["Status:  running\n", "Status:  completed\n"]))
        steps = [(r["scenario"], r["step"]) for r in rows]
        self.assertEqual(steps, [
            ("api_reads", "steward_status_selector"), ("api_reads", "steward_list"),
            ("api_reads", "steward_dna"),
            ("config_push", "upload"), ("config_push", "upload"),
            ("config_push", "job_submit"), ("config_push", "job"),
            ("config_push", "converge"), ("config_push", "converge"),
        ])
        self.assertTrue(all(r["revision"] == "abc1234" for r in rows))
        self.assertTrue(all(r["ok"] for r in rows))
        job = job_row(rows)
        # Converged on the first DNA read after the job: timed from the job submit.
        self.assertTrue(all(r["ms"] >= job["ms"] for r in rows if r["step"] == "converge"))
        self.assertIn(["cfg", "--authenticator", "load-admin", "steward", "dna", f"id:{SID1},{SID2}", "--json"],
                      cli.calls)
        self.assertGreaterEqual(job["ms"], 10000)  # two 5 s polls plus CLI time
        # Only stewards enrolled in the load tenant, in name order; never the pending
        # one or the one in another tenant.
        self.assertEqual(sorted(cli.uploaded), [SID1, SID2])
        self.assertIn(["cfg", "--authenticator", "load-admin", "steward", "dna", f"id:{SID1}", "--json"], cli.calls)
        # The job and the status read name exactly the fenced stewards, never a tag.
        self.assertIn(["cfg", "--authenticator", "load-admin", "job", "submit", "--selector", f"id:{SID1},{SID2}",
                       "--batch-size", "5"], cli.calls)
        self.assertIn(["cfg", "--authenticator", "load-admin", "steward", "status", f"id:{SID1},{SID2}", "--json"],
                      cli.calls)

    def test_dna_read_rotates_over_stewards(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, _ = self.run_cycle(tmp, {}, cycle_no=1, scenarios=["api_reads"])
        self.assertIn(f"id:{SID2}", cli.calls[-1])

    def test_failed_job_records_failure_with_count(self):
        out = ("Status:  paused\n\nSTEP  STATUS  STEWARDS  FAILED IDS\n"
               f"0     failed  2         {SID1},{SID2}\n")
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_cycle(tmp, job_handlers([out]))
        job = job_row(rows)
        self.assertFalse(job["ok"])
        self.assertEqual(job["detail"], "job paused; failed stewards: 2")

    def test_job_timeout_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_cycle(tmp, job_handlers(["Status:  running\n"] * 1000),
                                     config_push={"timeout_seconds": 30})
        job = rows[-1]
        self.assertFalse(job["ok"])
        self.assertIn("not finished after 30s", job["detail"])
        # A job that never ended is not followed by a convergence check.
        self.assertNotIn("converge", [r["step"] for r in rows])

    def test_cli_failure_is_recorded_and_cycle_continues(self):
        handlers = dict(job_handlers(["Status:  completed\n"]))
        handlers[("steward", "list")] = done(1, "", "Error: 503 Service Unavailable\n")
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_cycle(tmp, handlers)
        lst = [r for r in rows if r["step"] == "steward_list"][0]
        self.assertFalse(lst["ok"])
        self.assertEqual(lst["detail"], "Error: 503 Service Unavailable")
        self.assertTrue(job_row(rows)["ok"])

    def test_raw_8bit_control_byte_from_a_scenario_call_is_withheld_not_a_crash(self):
        # steward list runs a real child that writes a raw 0x9B to stderr and exits
        # 1, decoded with the keyword arguments the driver passes; every other call
        # is the usual fake.
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp, "emit_steward_list.py")
            raw = list(b"Error: lost steward-9" + bytes([0x9B]) + b"1 q99-zzz\n")
            script.write_text(f"import sys\nsys.stderr.buffer.write(bytes({raw}))\nsys.exit(1)\n",
                              encoding="utf-8")
            clock = FakeClock()
            fake = FakeCLI(clock, dict(job_handlers(["Status:  completed\n"])))
            seen = {}

            def runner(argv, **kw):
                if argv[3:5] == ["steward", "list"]:
                    seen.update(kw)
                    env = dict(kw.pop("env") or {})
                    env.setdefault("SYSTEMROOT", os.environ.get("SYSTEMROOT", ""))
                    return subprocess.run([sys.executable, "-I", str(script)], env=env, **kw)
                return fake(argv, **kw)
            Path(tmp, "rev").write_text("abc1234\n")
            comp = composition(tmp)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                driver.run_cycle(comp, driver.load_settings(comp), 0, runner=runner, clock=clock,
                                 sleep=clock.sleep, rows=ROWS)
            rows = results(tmp)
        self.assertEqual((seen.get("encoding"), seen.get("errors")), ("utf-8", "replace"))
        lst = [r for r in rows if r["step"] == "steward_list"][0]
        self.assertFalse(lst["ok"])
        self.assertEqual(lst["detail"], realstewards.DETAIL_WITHHELD)
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn("99-zzz", json.dumps(rows))

    def test_scenario_exception_is_isolated(self):
        def boom(args):
            raise RuntimeError("kaput")
        handlers = dict(job_handlers(["Status:  completed\n"]))
        # steward status now carries the fenced id list, which FakeCLI answers as the
        # fence confirmation; steward list raises instead.
        handlers[("steward", "list")] = boom
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_cycle(tmp, handlers)
        self.assertIn(("api_reads", "error"), [(r["scenario"], r["step"]) for r in rows])
        self.assertTrue(job_row(rows)["ok"])

    def test_no_enrolled_stewards(self):
        # An empty fence means no action in any scenario, recorded once as cell/no_targets.
        with tempfile.TemporaryDirectory() as tmp:
            cli, rows = self.run_cycle(tmp, {}, rows=[], scenarios=["config_push"])
        self.assertEqual([(r["scenario"], r["step"], r["ok"]) for r in rows], [("cell", "no_targets", False)])
        self.assertEqual(cli.calls, [])

    def test_unknown_revision_when_file_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            comp = composition(tmp, scenarios=["api_reads"])
            driver.run_cycle(comp, driver.load_settings(comp), 0, runner=FakeCLI(clock), clock=clock,
                             sleep=clock.sleep, rows=ROWS)
            self.assertTrue(all(r["revision"] == "unknown" for r in results(tmp)))


def row(rev, step, ok, ms, ts):
    return {"revision": rev, "scenario": "api_reads", "step": step, "ok": ok, "ms": ms, "ts": ts}


TH = {"min_samples": 5, "max_p95_ratio": 1.5, "max_error_rate_increase": 0.05}


class CompareTests(unittest.TestCase):
    def series(self, rev, ms, ts, fails=0, n=10):
        return [row(rev, "steward_list", i >= fails, ms, ts) for i in range(n)]

    def test_summary_percentiles_and_error_rate(self):
        rows = [row("a", "steward_list", True, ms, "2026-11-29T00:00:00Z") for ms in range(100, 1100, 100)]
        rows.append(row("a", "steward_list", False, 0, "2026-11-29T00:00:01Z"))
        summary, last = driver.summarize(rows)
        b = summary["a"]["api_reads/steward_list"]
        # 10 latency samples: below 20 the largest (1000) is dropped from the p95.
        self.assertEqual((b["n"], b["errors"], b["p50_ms"], b["p95_ms"]), (11, 1, 500, 900))
        self.assertEqual((b["latency_n"], b["p95_rule"]), (10, "largest dropped"))
        self.assertEqual(last["a"], "2026-11-29T00:00:01Z")

    def test_no_regression(self):
        rows = self.series("a", 500, "2026-11-28T00:00:00Z") + self.series("b", 600, "2026-11-29T00:00:00Z")
        s, f = driver.summarize(rows)
        verdict, base, cand, regs, _ = driver.compare(s, f, TH)
        self.assertEqual((verdict, base, cand, regs), (driver.OK, "a", "b", []))

    def test_latency_and_error_regressions(self):
        rows = self.series("a", 500, "2026-11-28T00:00:00Z") + \
            self.series("b", 900, "2026-11-29T00:00:00Z", fails=2)
        s, f = driver.summarize(rows)
        verdict, _, _, regs, _ = driver.compare(s, f, TH)
        self.assertEqual(verdict, driver.REGRESSION)
        self.assertEqual(len(regs), 2)
        self.assertTrue(any("error rate 0.00% -> 20.00%" in r for r in regs))
        self.assertTrue(any("p95 500 ms -> 900 ms" in r for r in regs))

    def test_p95_absolute_floor(self):
        # The lab false alert: a 21 ms read went to 32 ms (1.52x, +11 ms).
        th = dict(TH, min_p95_delta_ms=25)
        rows = self.series("a", 21, "2026-11-28T00:00:00Z") + self.series("b", 32, "2026-11-29T00:00:00Z")
        s, f = driver.summarize(rows)
        verdict, _, _, regs, notes = driver.compare(s, f, th)
        self.assertEqual((verdict, regs), (driver.OK, []))
        self.assertTrue(any("p95 21 ms -> 32 ms" in n and n.endswith(", under the 25 ms floor")
                            for n in notes), notes)
        # A step that stays inside the ratio gets the plain line, without the floor.
        s2, f2 = driver.summarize(self.series("a", 21, "2026-11-28T00:00:00Z") +
                                  self.series("b", 22, "2026-11-29T00:00:00Z"))
        notes2 = driver.compare(s2, f2, th)[4]
        self.assertFalse(any("floor" in n for n in notes2), notes2)
        # Without the floor the same samples are the regression.
        self.assertEqual(driver.compare(s, f, TH)[0], driver.REGRESSION)
        # Exactly at the floor is not a regression; one ms past it is.
        s, f = driver.summarize(self.series("a", 21, "2026-11-28T00:00:00Z") +
                                self.series("b", 46, "2026-11-29T00:00:00Z"))
        self.assertEqual(driver.compare(s, f, th)[0], driver.OK)
        s, f = driver.summarize(self.series("a", 21, "2026-11-28T00:00:00Z") +
                                self.series("b", 47, "2026-11-29T00:00:00Z"))
        self.assertEqual(driver.compare(s, f, th)[0], driver.REGRESSION)
        # A slow step past the ratio is far past the floor: still a regression.
        s, f = driver.summarize(self.series("a", 500, "2026-11-28T00:00:00Z") +
                                self.series("b", 900, "2026-11-29T00:00:00Z"))
        self.assertEqual(driver.compare(s, f, th)[0], driver.REGRESSION)

    def test_default_floor_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            th = driver.load_settings(composition(tmp, thresholds={"max_p95_ratio": 2.0}))["thresholds"]
            self.assertEqual((th["min_p95_delta_ms"], th["max_p95_ratio"]), (25, 2.0))
            th = driver.load_settings(composition(tmp, thresholds={"min_p95_delta_ms": 0}))["thresholds"]
            self.assertEqual((th["min_p95_delta_ms"], th["max_p95_ratio"]), (0, 1.5))

    def drift(self, rev, ms, ts, n=10):
        return [{"revision": rev, "scenario": "drift", "step": "corrected", "ok": True, "ms": ms, "ts": ts}
                for _ in range(n)]

    def test_drift_corrected_ceiling(self):
        # The two lab false alerts: a 60 s interval, baseline landing early (34 s),
        # candidate later in the same window (56 s): over 1.5x, under 60 s + 30 s.
        settings = {"scenarios": ["config_push", "drift"], "config_push": {"converge_interval": "60s"}}
        ceil = driver.latency_ceilings(settings)
        self.assertEqual(ceil, {"drift/corrected": (90000, 30000)})
        s, f = driver.summarize(self.drift("a", 34000, "2026-11-28T00:00:00Z") +
                                self.drift("b", 56000, "2026-11-29T00:00:00Z"))
        verdict, _, _, regs, notes = driver.compare(s, f, TH, ceilings=ceil)
        self.assertEqual((verdict, regs), (driver.OK, []))
        self.assertTrue(any("within the 90000 ms schedule ceiling" in n for n in notes), notes)
        # Without the ceiling the same samples are the false regression.
        self.assertEqual(driver.compare(s, f, TH)[0], driver.REGRESSION)
        # Past the ceiling (and the ratio) it is still a regression.
        s, f = driver.summarize(self.drift("a", 34000, "2026-11-28T00:00:00Z") +
                                self.drift("b", 95000, "2026-11-29T00:00:00Z"))
        verdict, _, _, regs, _ = driver.compare(s, f, TH, ceilings=ceil)
        self.assertEqual(verdict, driver.REGRESSION)
        self.assertTrue(any(r.startswith("drift/corrected: p95 34000 ms -> 95000 ms") for r in regs), regs)

    def verdict(self, base_ms, cand_ms, ceil, extra=()):
        s, f = driver.summarize(self.drift("a", base_ms, "2026-11-28T00:00:00Z") +
                                self.drift("b", cand_ms, "2026-11-29T00:00:00Z") + list(extra))
        return driver.compare(s, f, TH, ceilings=ceil)

    def test_drift_ceiling_edges(self):
        ceil = driver.latency_ceilings({"scenarios": ["config_push", "drift"],
                                        "config_push": {"converge_interval": "60s"}})
        # A baseline faster than the schedule (5 s, under the 30 s floor) gets the
        # plain ratio: a fall back to schedule-only correction is flagged.
        v, _, _, regs, _ = self.verdict(5000, 85000, ceil)
        self.assertEqual(v, driver.REGRESSION)
        self.assertTrue(any(r.startswith("drift/corrected: p95 5000 ms -> 85000 ms") for r in regs), regs)
        # Exactly at the ceiling is still within it; one ms over is a regression.
        self.assertEqual(self.verdict(34000, 90000, ceil)[0], driver.OK)
        self.assertEqual(self.verdict(34000, 90001, ceil)[0], driver.REGRESSION)
        # Above the ceiling but under 1.5x the baseline: no regression (ratio rules).
        self.assertEqual(self.verdict(70000, 95000, ceil)[0], driver.OK)
        # The ceiling applies to drift/corrected only: another step still regresses.
        other = self.series("a", 500, "2026-11-28T00:00:00Z") + self.series("b", 900, "2026-11-29T00:00:00Z")
        v, _, _, regs, _ = self.verdict(34000, 56000, ceil, other)
        self.assertEqual(v, driver.REGRESSION)
        self.assertEqual([r.split(":")[0] for r in regs], ["api_reads/steward_list"])

    def test_latency_ceilings_only_with_drift_and_an_interval(self):
        self.assertEqual(driver.latency_ceilings({"scenarios": ["config_push"],
                                                  "config_push": {"converge_interval": "60s"}}), {})
        self.assertEqual(driver.latency_ceilings({"scenarios": ["config_push", "drift"],
                                                  "config_push": {"converge_interval": None}}), {})
        self.assertEqual(driver.latency_ceilings({"scenarios": ["config_push", "drift"],
                                                  "config_push": {"converge_interval": "2m"}}),
                         {"drift/corrected": (150000, 60000)})

    def test_baseline_skips_revisions_without_enough_samples(self):
        rows = self.series("a", 500, "2026-11-27T00:00:00Z") + \
            self.series("thin", 5000, "2026-11-28T00:00:00Z", n=2) + \
            self.series("b", 520, "2026-11-29T00:00:00Z")
        s, f = driver.summarize(rows)
        verdict, base, cand, regs, _ = driver.compare(s, f, TH)
        self.assertEqual((verdict, base, cand, regs), (driver.OK, "a", "b", []))

    def test_unknown_revision_is_never_a_candidate(self):
        rows = self.series("a", 500, "2026-11-28T00:00:00Z") + self.series("unknown", 900, "2026-11-30T00:00:00Z")
        s, f = driver.summarize(rows)
        verdict, _, cand, _, notes = driver.compare(s, f, TH)
        self.assertEqual((verdict, cand), (driver.INSUFFICIENT, "a"))
        self.assertIn("no baseline revision with enough samples", notes)

    def test_compare_cli_raises_one_alert_per_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            sink = os.path.join(tmp, "state", "alerts.jsonl")
            c = composition(tmp, alert_sink=sink, cell_name="lab")
            cpath = os.path.join(tmp, "cell.json")
            Path(cpath).write_text(json.dumps(c))
            os.makedirs(os.path.join(tmp, "results"))
            with open(os.path.join(tmp, "results", "load-20261129.jsonl"), "w") as f:
                for r in self.series("a", 500, "2026-11-28T00:00:00Z") + self.series("b", 2000, "2026-11-29T00:00:00Z"):
                    f.write(json.dumps(r) + "\n")
            out = io.StringIO()
            self.assertEqual(driver.main(["--composition", cpath, "compare", "--alert"], out=out), 3)
            self.assertIn("LOAD REGRESSION b vs a: api_reads/steward_list: p95 500 ms -> 2000 ms", out.getvalue())
            self.assertIn("(new)", out.getvalue())
            out2 = io.StringIO()
            driver.main(["--composition", cpath, "compare", "--alert"], out=out2)
            self.assertIn("(already open)", out2.getvalue())
            alerts = AlertSink(sink).alerts()
            self.assertEqual(len(alerts), 1)
            self.assertEqual((alerts[0].severity, alerts[0].source, alerts[0].revisions), ("warning", "load", ["a", "b"]))

    def test_compare_cli_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpath = os.path.join(tmp, "cell.json")
            Path(cpath).write_text(json.dumps(composition(tmp)))
            os.makedirs(os.path.join(tmp, "results"))
            with open(os.path.join(tmp, "results", "load-20261129.jsonl"), "w") as f:
                for r in self.series("a", 500, "2026-11-28T00:00:00Z") + self.series("b", 510, "2026-11-29T00:00:00Z"):
                    f.write(json.dumps(r) + "\n")
                f.write("{torn line\n")
            out = io.StringIO()
            self.assertEqual(driver.main(["--composition", cpath, "compare"], out=out), 0)
            self.assertIn("LOAD OK b vs a", out.getvalue())

    def test_report_has_no_raw_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpath = os.path.join(tmp, "cell.json")
            Path(cpath).write_text(json.dumps(composition(tmp)))
            os.makedirs(os.path.join(tmp, "results"))
            with open(os.path.join(tmp, "results", "load-20261129.jsonl"), "w") as f:
                for r in self.series("a", 500, "2026-11-28T00:00:00Z"):
                    f.write(json.dumps(r) + "\n")
            out = io.StringIO()
            self.assertEqual(driver.main(["--composition", cpath, "report"], out=out), 0)
        steps = json.loads(out.getvalue())["revisions"]["a"]
        self.assertTrue(steps)
        for step in steps.values():
            self.assertIn("p95_ms", step)
            self.assertNotIn("ms", step)


class TailP95Tests(unittest.TestCase):
    """One slow sample among fewer than 20 must not make a p95 regression."""

    def rows(self, rev, values, day):
        return [row(rev, "steward_list", True, ms, f"2026-11-{day}T00:00:00Z") for ms in values]

    def verdict(self, base_values, cand_values):
        s, last = driver.summarize(self.rows("a", base_values, 28) + self.rows("b", cand_values, 29))
        v, _, _, regs, notes = driver.compare(s, last, TH)
        return v, regs, notes, s

    BASE = [600, 610, 620, 630, 640, 650, 590, 605, 615, 625, 635, 645, 598, 608, 618, 628, 638, 650, 612]

    def test_live_shape_one_slow_sample_is_ok(self):
        # 18 samples in 559-632 ms plus one 1404 ms (19 samples: nearest-rank p95 is
        # the maximum), against a baseline near 650 ms.
        cand = [559 + 4 * i for i in range(18)] + [1404]
        v, regs, notes, s = self.verdict(self.BASE, cand)
        self.assertEqual((v, regs), (driver.OK, []))
        line = next(n for n in notes if n.startswith("api_reads/steward_list: p95"))
        self.assertIn("candidate n=19, largest dropped", line)
        self.assertIn("baseline n=19, largest dropped", line)

    def test_every_sample_slower_is_a_regression(self):
        v, regs, _, _ = self.verdict(self.BASE, [x * 2 for x in self.BASE])
        self.assertEqual(v, driver.REGRESSION)
        self.assertIn("largest dropped", regs[0])

    def test_two_slow_samples_among_14_can_be_chance(self):
        # Seen live: about 5% of these reads are slow on every build (45 of 875 on one),
        # and a build with 2 slow ones of 14 was flagged against one with 0 of 10.
        base = [176, 178, 180, 185, 190, 191, 192, 195, 197, 233]
        cand = [197, 179, 309, 183, 185, 186, 221, 324, 236, 189, 193, 213, 176, 195]
        v, regs, notes, s = self.verdict(base, cand)
        self.assertEqual((v, regs), (driver.OK, []))
        self.assertEqual(s["b"]["api_reads/steward_list"]["p95_ms"], 309)
        line = next(n for n in notes if "chance can explain" in n)
        self.assertIn("over 296 ms: 0 of 10 -> 2 of 14", line)

    def test_a_minority_of_slow_samples_past_chance_is_a_regression(self):
        base = [600 + i for i in range(100)]
        cand = [600 + i for i in range(70)] + [1400] * 10
        v, regs, _, _ = self.verdict(base, cand)
        self.assertEqual(v, driver.REGRESSION)
        self.assertIn("0 of 100 -> 10 of 80", regs[0])

    def test_all_slow_at_min_samples_is_a_regression(self):
        v, _, _, _ = self.verdict([600] * 5, [1400] * 5)
        self.assertEqual(v, driver.REGRESSION)

    def test_every_call_slower_is_a_regression_whatever_the_slow_count(self):
        ten = [600, 610, 620, 630, 640, 650, 590, 605, 615, 625]
        spread = [100, 110, 120, 130, 140, 150, 160, 170]
        for base, cand in ((ten, [x * 1.55 for x in ten]), (spread, [x * 2 for x in spread])):
            v, regs, _, s = self.verdict(base, cand)
            limit = s["a"]["api_reads/steward_list"]["p95_ms"] * TH["max_p95_ratio"]
            self.assertGreater(driver.slower_by_chance(0, len(base), sum(x > limit for x in cand), len(cand)),
                               driver.MAX_CHANCE, "the slow count alone must not decide this case")
            self.assertEqual(v, driver.REGRESSION)
            self.assertIn("median", regs[0])

    def test_four_successes_and_a_failure_ten_times_slower_is_a_regression(self):
        base, cand = [100, 101, 102, 103], [1000, 1010, 1020, 1030]
        rows = self.rows("a", base, 28) + self.rows("b", cand, 29)
        rows += [row(r, "steward_list", False, 5, f"2026-11-{d}T00:00:01Z") for r, d in (("a", 28), ("b", 29))]
        s, last = driver.summarize(rows)
        v, _, _, regs, _ = driver.compare(s, last, TH)
        self.assertEqual(v, driver.REGRESSION)
        self.assertIn("median", regs[0])

    def test_the_chance_limit_is_fixed_from_both_sides(self):
        base = [100 + i for i in range(10)]
        v, regs, notes, _ = self.verdict(base, [100 + i for i in range(8)] + [60000] * 6)
        self.assertEqual((v, regs), (driver.OK, []))
        self.assertTrue(any("0 of 10 -> 6 of 14, which chance can explain" in n for n in notes))
        v, regs, _, _ = self.verdict(base, [100 + i for i in range(7)] + [60000] * 7)
        self.assertEqual(v, driver.REGRESSION)
        self.assertIn("0 of 10 -> 7 of 14", regs[0])

    def test_slower_by_chance_matches_fishers_exact_test(self):
        self.assertAlmostEqual(driver.slower_by_chance(0, 5, 5, 5), 1 / 252)
        self.assertAlmostEqual(driver.slower_by_chance(1, 10, 3, 10), 0.29102167)
        self.assertEqual(driver.slower_by_chance(0, 10, 0, 10), 1.0)

    def test_below_three_samples_nothing_is_dropped(self):
        self.assertEqual(driver.tail_p95([100, 900]), (900, "nearest-rank"), "not the minimum")
        self.assertEqual(driver.tail_p95([100]), (100, "nearest-rank"))
        self.assertEqual(driver.tail_p95([100, 200, 900]), (200, "largest dropped"))

    def test_a_step_with_only_failed_rows_says_no_latency_samples(self):
        rows = self.rows("a", self.BASE, 28) + [row("b", "steward_list", False, 0, "2026-11-29T00:00:00Z")
                                                for _ in range(19)]
        s, last = driver.summarize(rows)
        _, _, _, regs, notes = driver.compare(s, last, TH)
        text = " ".join(regs + notes)
        self.assertIn("-> no latency samples (baseline n=19", text)
        self.assertNotIn("None", text)

    def test_from_20_samples_the_plain_nearest_rank_p95(self):
        base = [600 + i for i in range(25)]
        cand = [600 + i for i in range(17)] + [1400] * 7 + [1450]
        v, regs, _, s = self.verdict(base, cand)
        b = s["b"]["api_reads/steward_list"]
        self.assertEqual((b["p95_ms"], b["p95_rule"], b["latency_n"]), (1400, "nearest-rank", 25))
        self.assertEqual(v, driver.REGRESSION)
        self.assertIn("candidate n=25, nearest-rank", regs[0])


def write_results(tmp, rows, extra=""):
    os.makedirs(os.path.join(tmp, "results"), exist_ok=True)
    with open(os.path.join(tmp, "results", "load-20261129.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
        f.write(extra)


def compare_cli(tmp, *args):
    cpath = os.path.join(tmp, "cell.json")
    Path(cpath).write_text(json.dumps(composition(tmp, alert_sink=os.path.join(tmp, "alerts.jsonl"))))
    out = io.StringIO()
    rc = driver.main(["--composition", cpath, "compare", *args], out=out)
    return rc, out.getvalue()


class ReviewFindingTests(unittest.TestCase):
    """Cases from the PR #55 review."""

    def series(self, rev, ms, ts, fails=0, n=10, step="steward_list"):
        return [row(rev, step, i >= fails, ms, ts) for i in range(n)]

    def test_no_baseline_is_insufficient_not_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_results(tmp, self.series("a", 500, "2026-11-29T00:00:00Z"))
            rc, out = compare_cli(tmp, "--alert")
            self.assertEqual(rc, 4)
            self.assertIn("LOAD INSUFFICIENT a vs none", out)
            self.assertNotIn("LOAD OK", out)
            self.assertFalse(os.path.exists(os.path.join(tmp, "alerts.jsonl")))

    def test_hard_failing_candidate_with_few_samples_is_insufficient_not_ok(self):
        rows = self.series("a", 500, "2026-11-28T00:00:00Z") + \
            self.series("b", 0, "2026-11-29T00:00:00Z", fails=4, n=4)
        with tempfile.TemporaryDirectory() as tmp:
            write_results(tmp, rows)
            rc, out = compare_cli(tmp)
        self.assertEqual(rc, 4)
        self.assertIn("not enough candidate samples (4 of 5, error rate 100.00%)", out)
        self.assertNotIn("LOAD OK", out)

    def test_step_missing_from_candidate_is_a_regression(self):
        rows = self.series("a", 500, "2026-11-28T00:00:00Z") + \
            self.series("a", 900, "2026-11-28T00:00:00Z", step="steward_dna") + \
            self.series("b", 500, "2026-11-29T00:00:00Z")
        s, last = driver.summarize(rows)
        verdict, _, _, regs, _ = driver.compare(s, last, TH)
        self.assertEqual(verdict, driver.REGRESSION)
        self.assertEqual(regs, ["api_reads/steward_dna: ran 10 times on the baseline, never on the candidate"])

    def test_missing_step_mid_first_cycle_is_not_a_regression(self):
        rows = self.series("a", 500, "2026-11-28T00:00:00Z") + \
            self.series("a", 900, "2026-11-28T00:00:00Z", step="steward_dna") + \
            self.series("b", 500, "2026-11-29T00:00:00Z", n=1)
        s, last = driver.summarize(rows)
        verdict, _, _, regs, notes = driver.compare(s, last, TH)
        self.assertEqual((verdict, regs), (driver.INSUFFICIENT, []))
        self.assertIn("api_reads/steward_dna: not run on the candidate yet", notes)

    def test_failure_only_step_disappearing_is_not_a_regression(self):
        rows = self.series("a", 500, "2026-11-28T00:00:00Z") + \
            self.series("a", 0, "2026-11-28T00:00:00Z", fails=6, n=6, step="error") + \
            self.series("b", 500, "2026-11-29T00:00:00Z")
        s, last = driver.summarize(rows)
        verdict, _, _, regs, notes = driver.compare(s, last, TH)
        self.assertEqual((verdict, regs), (driver.OK, []))
        self.assertIn("api_reads/error: failed 6 times on the baseline, absent on the candidate", notes)

    def test_always_failing_real_step_vanishing_is_still_a_regression(self):
        rows = self.series("a", 500, "2026-11-28T00:00:00Z") + \
            self.series("a", 0, "2026-11-28T00:00:00Z", fails=6, n=6, step="job") + \
            self.series("b", 500, "2026-11-29T00:00:00Z")
        s, last = driver.summarize(rows)
        verdict, _, _, regs, _ = driver.compare(s, last, TH)
        self.assertEqual(verdict, driver.REGRESSION)
        self.assertEqual(regs, ["api_reads/job: ran 6 times on the baseline, never on the candidate"])

    def test_future_dated_row_cannot_become_the_candidate(self):
        rows = self.series("a", 500, "2026-11-28T00:00:00Z") + self.series("b", 500, "2026-11-29T00:00:00Z") + \
            [row("stray", "steward_list", True, 1, "2099-01-01T00:00:00Z")]
        now = datetime.datetime(2026, 11, 29, 1, 0, 0, tzinfo=datetime.timezone.utc)
        s, last = driver.summarize(rows, now=now)
        verdict, base, cand, _, _ = driver.compare(s, last, TH)
        self.assertEqual((verdict, base, cand), (driver.OK, "a", "b"))

    def test_rollback_makes_the_running_revision_the_candidate(self):
        rows = self.series("a", 500, "2026-11-27T00:00:00Z") + \
            self.series("b", 500, "2026-11-28T00:00:00Z") + \
            self.series("a", 500, "2026-11-29T00:00:00Z")
        s, last = driver.summarize(rows)
        verdict, base, cand, _, _ = driver.compare(s, last, TH)
        self.assertEqual((verdict, base, cand), (driver.OK, "b", "a"))

    def test_revision_flags_are_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, _ = compare_cli(tmp, "--candidate", "x y\nLOAD OK")
            self.assertEqual(rc, 2)
            rc, _ = compare_cli(tmp, "--baseline=-rf")
            self.assertEqual(rc, 2)

    def test_torn_line_is_isolated_and_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_results(tmp, self.series("a", 500, "2026-11-29T00:00:00Z", n=1), extra='{"revision": "a", "sce')
            now = datetime.datetime(2026, 11, 29, 1, 0, 0, tzinfo=datetime.timezone.utc)
            ctx = driver.Context({"controller_cli": ["cfg"]}, {}, None, None, None,
                                 driver.Recorder(os.path.join(tmp, "results"), now=lambda: now), "a")
            ctx.record("api_reads", "steward_list", True, 400)
            rows, problems = driver.read_results(os.path.join(tmp, "results"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(problems, ["load-20261129.jsonl:2: skipped a malformed line"])

    def test_undecodable_bytes_do_not_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_results(tmp, self.series("a", 500, "2026-11-29T00:00:00Z", n=1))
            with open(os.path.join(tmp, "results", "load-20261129.jsonl"), "ab") as f:
                f.write(b"\xff\xfe garbage\n")
            rows, problems = driver.read_results(os.path.join(tmp, "results"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(problems), 1)

    def test_status_poll_timeout_keeps_the_job_sample(self):
        calls = {"n": 0}

        def status(args):
            calls["n"] += 1
            if calls["n"] == 1:
                raise subprocess.TimeoutExpired(args, 120)
            return done(0, "Status:  completed\n")
        handlers = {("job", "submit"): done(0, f"Job ID: {JOB}\nTarget count: 2\n"), ("job", "status"): status}
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "rev").write_text("abc1234\n")
            clock = FakeClock()
            cli = FakeCLI(clock, handlers)
            comp = composition(tmp, scenarios=["config_push"])
            driver.run_cycle(comp, driver.load_settings(comp), 0, runner=cli, clock=clock,
                             sleep=clock.sleep, rows=ROWS)
            job = job_row(results(tmp))
        self.assertEqual((job["step"], job["ok"]), ("job", True))
        self.assertNotIn("error", [r["step"] for r in results(tmp)])

    def test_status_poll_timeout_is_bounded_by_the_job_deadline(self):
        seen = []

        def status(args):
            return done(0, "Status:  running\n")

        class Spy(FakeCLI):
            def __call__(self, argv, capture_output=True, text=True, timeout=None, **kw):
                if argv[3:5] == ["job", "status"]:
                    seen.append(timeout)
                return super().__call__(argv, capture_output, text, timeout, **kw)
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            comp = composition(tmp, scenarios=["config_push"], config_push={"timeout_seconds": 30})
            driver.run_cycle(comp, driver.load_settings(comp), 0, runner=Spy(clock, {
                ("job", "submit"): done(0, f"Job ID: {JOB}\nTarget count: 2\n"), ("job", "status"): status}),
                clock=clock, sleep=clock.sleep, rows=ROWS)
        self.assertTrue(seen and all(t <= 30 for t in seen))

    def test_unwritable_results_do_not_stop_the_run_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = os.path.join(tmp, "results")
            Path(blocker).write_text("a file where the results directory should be")
            cpath = os.path.join(tmp, "cell.json")
            Path(cpath).write_text(json.dumps(composition(tmp, scenarios=["api_reads"])))
            orig = cell.status
            cell.status = lambda comp, rt: {"virtual": ROWS}
            orig_podman = cell.Podman
            cell.Podman = lambda: None
            try:
                rc = driver.main(["--composition", cpath, "run", "--once"],
                                 runner=FakeCLI(FakeClock()), out=io.StringIO())
            finally:
                cell.status, cell.Podman = orig, orig_podman
        self.assertEqual(rc, 1)


class ConvergeTests(unittest.TestCase):
    """config_push/converge: after the job, each steward's DNA must show the pushed
    marker file (content, mode, present)."""

    def run_push(self, tmp, dna, converge_seconds=30, status="Status:  completed\n", **cp):
        Path(tmp, "rev").write_text("abc1234\n")
        clock = FakeClock()
        handlers = dict(job_handlers([status]))
        cli = FakeCLI(clock, handlers)
        if dna is not None:
            handlers[("steward", "dna")] = lambda args: dna(cli, args)
        comp = composition(tmp, scenarios=["config_push"],
                           config_push=dict({"converge_seconds": converge_seconds}, **cp))
        driver.run_cycle(comp, driver.load_settings(comp), 0, runner=cli, clock=clock,
                         sleep=clock.sleep, rows=ROWS)
        return cli, [r for r in results(tmp) if r["step"] == "converge"]

    def test_a_steward_that_never_shows_the_pushed_file_is_a_failed_row(self):
        def dna(cli, args):
            stale = dict(uploaded_file_state(cli.uploaded[SID2]), content="cfgms-load old\n", mode="0600")
            return done(0, dna_json([(SID1, uploaded_file_state(cli.uploaded[SID1])), (SID2, stale)]))
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_push(tmp, dna)
        self.assertEqual([r["ok"] for r in rows], [True, False])
        self.assertEqual(rows[1]["detail"],
                         f"{SID2} not converged after 30s: content differs, mode 0600 (want 0644)")
        self.assertGreaterEqual(rows[1]["ms"], 30000)

    def test_a_late_steward_converges_and_later_reads_name_only_pending_stewards(self):
        reads = []

        def dna(cli, args):
            reads.append(args[2])
            entries = [(SID1, uploaded_file_state(cli.uploaded[SID1]))]
            if len(reads) >= 3:
                entries.append((SID2, uploaded_file_state(cli.uploaded[SID2])))
            return done(0, dna_json(entries))
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_push(tmp, dna)
        self.assertEqual([r["ok"] for r in rows], [True, True])
        self.assertGreater(rows[1]["ms"], rows[0]["ms"] + 9000)   # two more 5 s polls
        self.assertEqual(reads, [f"id:{SID1},{SID2}", f"id:{SID2}", f"id:{SID2}"])

    def test_failed_dna_reads_are_retried_until_the_deadline(self):
        def dna(cli, args):
            return done(1, "", "Error: 503 Service Unavailable\n")
        with tempfile.TemporaryDirectory() as tmp:
            cli, rows = self.run_push(tmp, dna, converge_seconds=20)
        self.assertEqual([r["ok"] for r in rows], [False, False])
        self.assertTrue(all(r["detail"].endswith("not converged after 20s: no DNA read") for r in rows))
        reads = [c for c in cli.calls if c[3:5] == ["steward", "dna"]]
        self.assertGreaterEqual(len(reads), 4)
        self.assertLessEqual(len(reads), 5)

    def test_a_dna_read_timeout_is_not_a_result(self):
        calls = {"n": 0}

        def dna(cli, args):
            calls["n"] += 1
            if calls["n"] == 1:
                raise subprocess.TimeoutExpired(args, 30)
            return done(0, dna_json((s, uploaded_file_state(cli.uploaded[s])) for s in (SID1, SID2)))
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_push(tmp, dna)
        self.assertEqual([r["ok"] for r in rows], [True, True])

    def test_a_failed_job_is_still_checked(self):
        out = "Status:  failed\n\nSTEP  STATUS  STEWARDS  FAILED IDS\n0     failed  1         " + SID2 + "\n"

        def dna(cli, args):
            return done(0, dna_json([(SID1, uploaded_file_state(cli.uploaded[SID1])), (SID2, {"os": "linux"})]))
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_push(tmp, dna, status=out)
        self.assertEqual([r["ok"] for r in rows], [True, False])
        self.assertTrue(rows[1]["detail"].endswith("no file state in DNA"))

    def test_steward_reported_values_are_not_echoed(self):
        def dna(cli, args):
            bad = {"content": "secret-ish \x1b]0;title\x07 " + "x" * 5000, "mode": "\x1b[31m0644",
                   "state": "present"}
            return done(0, dna_json([(SID1, bad), (SID2, bad)]))
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_push(tmp, dna, converge_seconds=10)
        for r in rows:
            self.assertFalse(r["ok"])
            self.assertTrue(r["detail"].endswith("content differs, mode unreadable (want 0644)"), r["detail"])
            self.assertNotIn("secret-ish", r["detail"])

    def test_dna_attributes_keeps_only_requested_successful_entries(self):
        out = json.dumps([
            {"key": f"h#{SID1}", "success": True, "payload": {"data": {"attributes": {"state": "present"}}}},
            {"key": f"h#{SID2}", "success": False, "payload": {"data": {"attributes": {"state": "present"}}}},
            {"key": "h#steward-1795-zzz", "success": True, "payload": {"data": {"attributes": {}}}},
            {"key": f"h#{SID2}", "success": True, "payload": {"data": {"attributes": "not a map"}}},
            "junk",
        ])
        self.assertEqual(driver.dna_attributes(out, [SID1, SID2]), {SID1: {"state": "present"}})
        for bad in ("", "not json", "{}", None):
            self.assertEqual(driver.dna_attributes(bad, [SID1]), {})

    def test_marker_mismatch(self):
        want = "cfgms-load r cycle 1\n"
        ok = {"content": want, "mode": "0644", "state": "present"}
        self.assertEqual(driver.marker_mismatch(ok, want), "")
        self.assertEqual(driver.marker_mismatch(None, want), "no DNA read")
        self.assertEqual(driver.marker_mismatch({"os": "linux"}, want), "no file state in DNA")
        self.assertEqual(driver.marker_mismatch(dict(ok, state="absent"), want), "file not present")
        self.assertEqual(driver.marker_mismatch(dict(ok, mode="644"), want), "mode 644 (want 0644)")
        self.assertEqual(driver.marker_mismatch(dict(ok, mode=420), want), "mode unreadable (want 0644)")
        self.assertIn("permissions: 420\n", driver.render_config(SID1, "/var/lib", "m", "x"))
        self.assertEqual(driver.MARKER_MODE, "0644")

    def test_b2_a_non_zero_exit_still_counts_the_successful_entries(self):
        # cfg steward dna exits 1 when one steward's read fails but still prints
        # every entry; each entry's success field decides.
        def dna(cli, args):
            out = json.dumps([
                {"key": f"h#{SID1}", "success": True,
                 "payload": {"data": {"attributes": uploaded_file_state(cli.uploaded[SID1])}}},
                {"key": f"h#{SID2}", "success": False, "error": "steward not reachable"},
            ])
            return done(1, out, "Error: 1 of 2 stewards failed\n")
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_push(tmp, dna, converge_seconds=20)
        self.assertEqual([r["ok"] for r in rows], [True, False])
        self.assertTrue(rows[1]["detail"].startswith(f"{SID2} not converged after 20s: no DNA read"))

    def test_b2_unparsable_output_is_no_read_and_keeps_the_earlier_reason(self):
        calls = {"n": 0}

        def dna(cli, args):
            calls["n"] += 1
            if calls["n"] == 1:
                stale = dict(uploaded_file_state(cli.uploaded[SID1]), mode="0600")
                return done(0, dna_json([(SID1, stale), (SID2, stale)]))
            return done(1, "<html>bad gateway</html>")
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_push(tmp, dna, converge_seconds=20)
        self.assertEqual([r["ok"] for r in rows], [False, False])
        self.assertTrue(all(r["detail"].endswith("mode 0600 (want 0644); the latest DNA read failed")
                            for r in rows), [r["detail"] for r in rows])

    def test_a_known_gap_needs_the_latest_read_to_have_succeeded(self):
        # The first read shows only the earlier content; every later read fails (a
        # steward that stopped answering). With converge_known_gap set that is still a
        # failure, not a not_measured row (item 15).
        calls = {"n": 0}

        def dna(cli, args):
            calls["n"] += 1
            if calls["n"] == 1:
                stale = dict(uploaded_file_state(cli.uploaded[SID1]), content="older content")
                return done(0, dna_json([(SID1, stale), (SID2, stale)]))
            return done(1, json.dumps([{"key": f"h#{sid}", "success": False, "error": "steward not reachable"}
                                       for sid in (SID1, SID2)]))
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_push(tmp, dna, converge_seconds=20, converge_known_gap="cfg-is/cfgms#6620")
        self.assertEqual([r.get("state") for r in rows], [None, None], rows)
        self.assertEqual([r["ok"] for r in rows], [False, False])
        self.assertTrue(all("content differs; the latest DNA read failed" in r["detail"] for r in rows))

    def test_a_known_gap_with_a_successful_latest_read_is_not_measured(self):
        def dna(cli, args):
            stale = dict(uploaded_file_state(cli.uploaded[SID1]), content="older content")
            return done(0, dna_json([(SID1, stale), (SID2, stale)]))
        with tempfile.TemporaryDirectory() as tmp:
            _, rows = self.run_push(tmp, dna, converge_seconds=20, converge_known_gap="cfg-is/cfgms#6620")
        self.assertEqual([r.get("state") for r in rows], [driver.NOT_MEASURED] * 2, rows)

    def test_b1_lagging_dna_without_a_known_gap_is_a_failure_every_steward(self):
        # The product's DNA after an apply holds the pre-Set state: the content of
        # the previous push. Without converge_known_gap that is a failed row.
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "rev").write_text("abc1234\n")
            clock = FakeClock()
            cli = FakeCLI(clock, dict(job_handlers(["Status:  completed\n"] * 2)), dna_lag=True)
            comp = composition(tmp, scenarios=["config_push"], config_push={"converge_seconds": 20})
            for n in (0, 1):
                driver.run_cycle(comp, driver.load_settings(comp), n, runner=cli, clock=clock,
                                 sleep=clock.sleep, rows=ROWS)
            rows = [r for r in results(tmp) if r["step"] == "converge"]
        self.assertEqual(len(rows), 4)
        self.assertFalse(any(r["ok"] for r in rows))
        self.assertTrue(all("state" not in r for r in rows))
        self.assertTrue(all(r["detail"].endswith("content differs") for r in rows[2:]))   # previous marker
        self.assertTrue(all(r["detail"].endswith("no file state in DNA") for r in rows[:2]))  # nothing before

    def test_b1_lagging_dna_with_a_known_gap_is_not_measured_never_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "rev").write_text("abc1234\n")
            clock = FakeClock()
            cli = FakeCLI(clock, dict(job_handlers(["Status:  completed\n"] * 2)), dna_lag=True)
            comp = composition(tmp, scenarios=["config_push"],
                               config_push={"converge_seconds": 20, "converge_known_gap": "cfg-is/cfgms#1"})
            for n in (0, 1):
                driver.run_cycle(comp, driver.load_settings(comp), n, runner=cli, clock=clock,
                                 sleep=clock.sleep, rows=ROWS)
            all_rows = results(tmp)
        rows = [r for r in all_rows if r["step"] == "converge"]
        second = rows[2:]
        self.assertEqual([(r["ok"], r.get("state")) for r in second], [(False, "not_measured")] * 2)
        self.assertTrue(all(r["detail"].endswith("known gap cfg-is/cfgms#1") for r in second))
        # A first push has no file at all: that is a real failure, not the known gap.
        self.assertEqual([r.get("state") for r in rows[:2]], [None, None])
        summary, _ = driver.summarize(all_rows)
        b = summary["abc1234"]["config_push/converge"]
        self.assertEqual((b["n"], b["errors"], b["not_measured"], b["latency_n"]), (2, 2, 2, 0))

    def test_not_measured_rows_stay_out_of_samples_errors_and_latency(self):
        ts = "2026-01-01T00:00:00Z"
        rows = [{"revision": "r", "scenario": "config_push", "step": "converge", "ok": True, "ms": 1000, "ts": ts},
                {"revision": "r", "scenario": "config_push", "step": "converge", "ok": False, "ms": 999999,
                 "ts": ts, "state": "not_measured"}]
        summary, _ = driver.summarize(rows)
        b = summary["r"]["config_push/converge"]
        self.assertEqual((b["n"], b["errors"], b["error_rate"], b["not_measured"], b["p95_ms"]),
                         (1, 0, 0.0, 1, 1000))
        only, _ = driver.summarize(rows[1:])
        b = only["r"]["config_push/converge"]
        self.assertEqual((b["n"], b["errors"], b["error_rate"], b["not_measured"], b["p95_ms"]),
                         (0, 0, 0.0, 1, None))

    def test_a_wrong_mode_is_a_failure_even_with_a_known_gap(self):
        def dna(cli, args):
            bad = dict(uploaded_file_state(cli.uploaded[SID1]), content="old\n", mode="0600")
            return done(0, dna_json([(SID1, bad), (SID2, dict(bad, mode="0644"))]))
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "rev").write_text("abc1234\n")
            clock = FakeClock()
            handlers = dict(job_handlers(["Status:  completed\n"]))
            cli = FakeCLI(clock, handlers)
            handlers[("steward", "dna")] = lambda args: dna(cli, args)
            comp = composition(tmp, scenarios=["config_push"],
                               config_push={"converge_seconds": 10, "converge_known_gap": "#5"})
            driver.run_cycle(comp, driver.load_settings(comp), 0, runner=cli, clock=clock,
                             sleep=clock.sleep, rows=ROWS)
            rows = [r for r in results(tmp) if r["step"] == "converge"]
        self.assertEqual([r.get("state") for r in rows], [None, "not_measured"])
        self.assertTrue(rows[0]["detail"].endswith("content differs, mode 0600 (want 0644)"))

    def test_n3_the_marker_differs_between_runs_of_the_same_cycle_number(self):
        contents = []
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "rev").write_text("abc1234\n")
            clock = FakeClock()
            cli = FakeCLI(clock, dict(job_handlers(["Status:  completed\n"] * 2)))
            comp = composition(tmp, scenarios=["config_push"])
            for _ in range(2):
                driver.run_cycle(comp, driver.load_settings(comp), 0, runner=cli, clock=clock,
                                 sleep=clock.sleep, rows=ROWS)
                contents.append(uploaded_file_state(cli.uploaded[SID1])["content"])
        self.assertNotEqual(contents[0], contents[1])
        self.assertTrue(all(c.startswith("cfgms-load abc1234 cycle 0 ") for c in contents))

    def test_converge_known_gap_is_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(driver.load_settings(composition(tmp))["config_push"]["converge_known_gap"])
            for good in ("cfg-is/cfgms#6570", "#12"):
                driver.load_settings(composition(tmp, config_push={"converge_known_gap": good}))
            for bad in ("", "6570", "see issue", "a/b#", 12, "a/b#1 x"):
                with self.subTest(bad=bad), self.assertRaises(cell.CompositionError):
                    driver.load_settings(composition(tmp, config_push={"converge_known_gap": bad}))

    def test_converge_seconds_is_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(driver.load_settings(composition(tmp))["config_push"]["converge_seconds"], 120)
            for bad in (0, 9, 3601, "60", True, 1.5):
                with self.subTest(bad=bad), self.assertRaises(cell.CompositionError):
                    driver.load_settings(composition(tmp, config_push={"converge_seconds": bad}))


RA, RB = "a" * 40, "b" * 40


class FakePodman:
    """The container side of the drift check: the marker file's mode per container.
    After the drift chmod, the mode goes back to 644 once `correct_after` seconds
    have passed on the clock (the steward's scheduled pass); None never corrects.
    `labels` lists the labeled containers. `on_read(n)` runs before the n-th mode
    read and may raise or change state (a kill switch, a signal)."""

    def __init__(self, clock, correct_after=40, modes=None, labels=("vsteward-001", "vsteward-002"),
                 on_read=None, chmod_fails=False, on_chmod=None):
        self.clock, self.correct_after = clock, correct_after
        self.modes = dict(modes or {"vsteward-001": "644", "vsteward-002": "644"})
        self.labels, self.on_read, self.chmod_fails = set(labels), on_read, chmod_fails
        # on_chmod(mode) runs after a chmod took effect (a signal arriving during the exec).
        self.on_chmod, self.timeouts = on_chmod, []
        self.drifted_at, self.calls, self.reads = {}, [], 0

    def file_mode(self, name, path, timeout=30):
        self.calls.append(("stat", name, path))
        self.clock.t += 0.2
        self.reads += 1
        if self.on_read:
            self.on_read(self.reads)
        t = self.drifted_at.get(name)
        if t is not None and self.correct_after is not None and self.clock() - t >= self.correct_after:
            self.modes[name] = "644"
            del self.drifted_at[name]
        return self.modes.get(name)

    def chmod(self, name, mode, path, from_mode=None, timeout=30):
        self.calls.append(("chmod", name, mode, path, from_mode))
        self.clock.t += 0.2
        if name not in self.labels:
            raise cell.RuntimeFailure(f"refusing to touch {name}: no label")
        if self.chmod_fails:
            raise cell.RuntimeFailure("podman exec failed")
        if from_mode is not None and self.modes.get(name) != from_mode:
            # The same exception and text as cell.Podman.chmod when find matched nothing.
            raise cell.NothingChanged(f"chmod {mode}: {path} is not a regular file at mode {from_mode}; "
                                      "nothing changed")
        self.modes[name] = mode
        self.timeouts.append(timeout)
        if mode == driver.DRIFT_MODE:
            self.drifted_at[name] = self.clock()
        if self.on_chmod:
            self.on_chmod(mode)


class DriftTests(unittest.TestCase):
    """drift: after config_push, a hand-made chmod on one steward's marker file, then
    the time until the steward's scheduled pass puts the pushed mode back."""

    def run_drift(self, tmp, pod, cycle_no=0, correct_seconds=90, rows=ROWS, dna=None):
        Path(tmp, "rev").write_text("abc1234\n")
        comp = composition(tmp, scenarios=["config_push", "drift"], config_push={"converge_interval": "60s"},
                           drift={"correct_seconds": correct_seconds})
        clock = FakeClock()
        handlers = dict(job_handlers(["Status:  completed\n"]))
        cli = FakeCLI(clock, handlers)
        if dna is not None:
            handlers[("steward", "dna")] = lambda args: dna(cli, args)
        self.pod = pod(clock, tmp) if pod.__code__.co_argcount == 2 else pod(clock)
        driver.run_cycle(comp, driver.load_settings(comp), cycle_no, runner=cli, clock=clock, sleep=clock.sleep,
                         rows=rows, podman=self.pod)
        return [r for r in results(tmp) if r["scenario"] in ("drift", "cell")]

    def chmods(self):
        return [c for c in self.pod.calls if c[0] == "chmod"]

    def test_a_corrected_drift_records_inject_and_the_time_to_correct(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = self.run_drift(tmp, lambda c: FakePodman(c, correct_after=40))
        self.assertEqual([(r["step"], r["ok"]) for r in rows], [("inject", True), ("corrected", True)])
        self.assertGreaterEqual(rows[1]["ms"], 40000)
        self.assertLess(rows[1]["ms"], 50000)
        # cycle 0 takes the first fenced steward, SID1 in vsteward-001; the drift
        # changes the file only from the pushed mode.
        self.assertEqual(self.chmods(), [("chmod", "vsteward-001", "600", "/var/lib/cfgms-load-marker", "644")])

    def test_rotation_picks_the_next_steward_each_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_drift(tmp, lambda c: FakePodman(c), cycle_no=1)
        self.assertEqual({c[1] for c in self.chmods()}, {"vsteward-002"})

    def test_an_uncorrected_drift_is_a_failed_row_and_the_driver_restores_the_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = self.run_drift(tmp, lambda c: FakePodman(c, correct_after=None))
        self.assertEqual([(r["step"], r["ok"]) for r in rows], [("inject", True), ("corrected", False)])
        self.assertEqual(rows[1]["detail"], f"{SID1} still drifted after 90s (converge interval 60s); "
                                            "restored by the driver")
        self.assertGreaterEqual(rows[1]["ms"], 90000)
        self.assertEqual(self.pod.modes["vsteward-001"], "0644")
        self.assertEqual(self.chmods()[-1][2], "0644")

    def test_an_error_during_the_wait_still_restores_the_mode(self):
        def boom(n):
            if n == 3:
                raise OSError("podman went away")
        with tempfile.TemporaryDirectory() as tmp:
            rows = self.run_drift(tmp, lambda c: FakePodman(c, correct_after=None, on_read=boom))
        # One finding: the corrected row says why; no separate drift/error row.
        self.assertEqual([(r["step"], r["ok"]) for r in rows], [("inject", True), ("corrected", False)])
        self.assertEqual(rows[1]["detail"],
                         f"{SID1} interrupted by OSError: podman went away; restored by the driver")
        self.assertEqual(self.pod.modes["vsteward-001"], "0644")
        # The restore's podman calls use the short timeout (systemd SIGKILLs 90 s after SIGTERM).
        self.assertEqual(self.pod.timeouts[-1], driver.RESTORE_TIMEOUT_SECONDS)

    def drift_cycle(self, tmp, pod_kw):
        """config_push + drift through run_cycle with a BufferedRecorder; returns
        (pod, recorder, the exception run_cycle raised or None)."""
        Path(tmp, "rev").write_text("abc1234\n")
        comp = composition(tmp, scenarios=["config_push", "drift"],
                           config_push={"converge_interval": "60s"}, drift={"correct_seconds": 90})
        settings = driver.load_settings(comp)
        clock = FakeClock()
        cli = FakeCLI(clock, dict(job_handlers(["Status:  completed\n"])))
        pod = FakePodman(clock, **pod_kw)
        rec = driver.BufferedRecorder(settings["results_dir"])
        try:
            driver.run_cycle(comp, settings, 0, runner=cli, clock=clock, sleep=clock.sleep, rows=ROWS,
                             podman=pod, recorder=rec)
        except BaseException as e:  # noqa: BLE001
            return pod, rec, e
        return pod, rec, None

    @staticmethod
    def deliver_sigterm():
        """Run the SIGTERM handler installed right now, as the signal would."""
        import signal as sig
        handler = sig.getsignal(sig.SIGTERM)
        if not callable(handler):
            raise AssertionError(f"SIGTERM handler is {handler!r}, not a Python handler")
        handler(sig.SIGTERM, None)

    def drift_rows(self, rec):
        return [(r["step"], r["ok"], r["detail"]) for r in rec.rows if r["scenario"] == "drift"]

    def test_sigterm_during_the_inject_chmod_still_restores_the_mode(self):
        def term(mode):
            if mode == driver.DRIFT_MODE:   # the change took effect, then the signal arrived
                raise driver.Terminated("signal 15")
        with tempfile.TemporaryDirectory() as tmp:
            pod, rec, err = self.drift_cycle(tmp, dict(correct_after=None, on_chmod=term))
        self.assertIsInstance(err, driver.Terminated)
        self.assertEqual(pod.modes["vsteward-001"], "0644")
        # The inject never finished: one inject row says why, no corrected row.
        self.assertEqual(self.drift_rows(rec),
                         [("inject", False, f"{SID1}: interrupted by Terminated; restored by the driver")])

    def test_an_inject_chmod_timeout_restores_the_pushed_mode(self):
        def timed_out(mode):
            if mode == driver.DRIFT_MODE:   # chmod ran, then podman exec timed out
                raise cell.RuntimeFailure("podman exec timed out after 30s")
        with tempfile.TemporaryDirectory() as tmp:
            pod, rec, err = self.drift_cycle(tmp, dict(correct_after=None, on_chmod=timed_out))
        self.assertIsNone(err)
        self.assertEqual(pod.modes["vsteward-001"], "0644")
        self.assertEqual(self.drift_rows(rec),
                         [("inject", False, f"{SID1}: podman exec timed out after 30s; restored by the driver")])
        # The restore only acts on the mode our chmod set.
        self.assertEqual([c[4] for c in pod.calls if c[0] == "chmod"], ["644", driver.DRIFT_MODE])

    def test_a_refused_inject_leaves_a_changed_mode_alone(self):
        class Moved(FakePodman):
            def chmod(self, name, mode, path, from_mode=None, timeout=30):
                if mode == driver.DRIFT_MODE:
                    self.modes[name] = "640"   # changed by someone between the read and the chmod
                return super().chmod(name, mode, path, from_mode=from_mode, timeout=timeout)
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "rev").write_text("abc1234\n")
            comp = composition(tmp, scenarios=["config_push", "drift"],
                               config_push={"converge_interval": "60s"}, drift={"correct_seconds": 90})
            settings = driver.load_settings(comp)
            clock = FakeClock()
            cli = FakeCLI(clock, dict(job_handlers(["Status:  completed\n"])))
            pod = Moved(clock, correct_after=None)
            rec = driver.BufferedRecorder(settings["results_dir"])
            driver.run_cycle(comp, settings, 0, runner=cli, clock=clock, sleep=clock.sleep, rows=ROWS,
                             podman=pod, recorder=rec)
        self.assertEqual(pod.modes["vsteward-001"], "640")   # not overwritten to 644
        rows = self.drift_rows(rec)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][:2], ("inject", False))
        self.assertIn("at mode 644; nothing changed", rows[0][2])
        self.assertTrue(rows[0][2].endswith("the drift did not take effect; nothing to restore"), rows[0][2])

    def test_an_inject_that_timed_out_before_the_chmod_ran_has_nothing_to_restore(self):
        class NeverRan(FakePodman):
            def chmod(self, name, mode, path, from_mode=None, timeout=30):
                if mode == driver.DRIFT_MODE:
                    self.calls.append(("chmod", name, mode, path, from_mode))
                    raise cell.RuntimeFailure("podman exec timed out after 30s")   # find never ran
                return super().chmod(name, mode, path, from_mode=from_mode, timeout=timeout)
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "rev").write_text("abc1234\n")
            comp = composition(tmp, scenarios=["config_push", "drift"],
                               config_push={"converge_interval": "60s"}, drift={"correct_seconds": 90})
            settings = driver.load_settings(comp)
            clock = FakeClock()
            pod = NeverRan(clock, correct_after=None)
            rec = driver.BufferedRecorder(settings["results_dir"])
            driver.run_cycle(comp, settings, 0, runner=FakeCLI(clock, dict(job_handlers(["Status:  completed\n"]))),
                             clock=clock, sleep=clock.sleep, rows=ROWS, podman=pod, recorder=rec)
        self.assertEqual(pod.modes["vsteward-001"], "644")
        self.assertEqual(self.drift_rows(rec), [
            ("inject", False, f"{SID1}: podman exec timed out after 30s; "
                              "the drift did not take effect; nothing to restore")])

    def test_the_restore_after_a_successful_inject_is_unconditional(self):
        # After our chmod took effect the restore sets the pushed mode whatever the file
        # is at now (from_mode None): the drift may have been half-corrected meanwhile.
        with tempfile.TemporaryDirectory() as tmp:
            self.run_drift(tmp, lambda c: FakePodman(c, correct_after=None))
        self.assertEqual([c[4] for c in self.chmods()], ["644", None])

    def test_no_targets_means_no_action_and_no_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = composition(tmp, scenarios=["config_push", "drift"], config_push={"converge_interval": "60s"})
            rec = driver.BufferedRecorder(os.path.join(tmp, "results"))
            ctx = driver.Context(comp, driver.load_settings(comp), FakeCLI(FakeClock()), FakeClock(),
                                 lambda s: None, rec, "abc1234")
            ctx._podman = object()   # any podman call would fail loudly
            driver.scenario_drift(ctx, [], 0)
        self.assertEqual(rec.rows, [])

    def test_another_error_from_the_inject_chmod_is_one_inject_row(self):
        def broken(mode):
            if mode == driver.DRIFT_MODE:
                raise OSError("podman went away")
        with tempfile.TemporaryDirectory() as tmp:
            pod, rec, err = self.drift_cycle(tmp, dict(correct_after=None, on_chmod=broken))
        self.assertIsNone(err)
        self.assertEqual(pod.modes["vsteward-001"], "0644")
        self.assertEqual(self.drift_rows(rec),
                         [("inject", False, f"{SID1}: interrupted by OSError: podman went away; "
                                            "restored by the driver")])

    def test_a_sigterm_during_a_deadline_restore_ends_the_cycle_after_the_restore(self):
        def term_in_restore(mode):
            if mode == driver.MARKER_MODE:
                self.deliver_sigterm()
        with tempfile.TemporaryDirectory() as tmp:
            pod, rec, err = self.drift_cycle(tmp, dict(correct_after=None, on_chmod=term_in_restore))
        self.assertIsInstance(err, driver.Terminated)
        self.assertEqual(pod.modes["vsteward-001"], "0644")
        self.assertEqual(self.drift_rows(rec)[-1],
                         ("corrected", False, f"{SID1} still drifted after 90s (converge interval 60s); "
                                              "restored by the driver"))

    def test_a_second_sigterm_during_the_restore_does_not_abort_it(self):
        import signal as sig
        seen = []

        def term_in_wait(n):
            if n == 3:
                raise driver.Terminated("signal 15")

        def again(mode):
            if mode == driver.DRIFT_MODE:
                # The drift scenario's own handler is active during the change.
                seen.append(sig.getsignal(sig.SIGTERM) is driver._raise_terminated)
            else:
                self.deliver_sigterm()   # during the restore
        with tempfile.TemporaryDirectory() as tmp:
            pod, rec, err = self.drift_cycle(tmp, dict(correct_after=None, on_read=term_in_wait, on_chmod=again))
        self.assertIsInstance(err, driver.Terminated)
        self.assertEqual(seen, [True])
        self.assertEqual(pod.modes["vsteward-001"], "0644")
        self.assertEqual(self.drift_rows(rec)[-1],
                         ("corrected", False, f"{SID1} interrupted by Terminated; restored by the driver"))

    def test_the_restore_handler_is_undone_back_to_the_drift_handler(self):
        import signal as sig
        before = sig.getsignal(sig.SIGTERM)
        with driver.sigterm_raises():
            with driver.sigterm_deferred():
                self.assertNotEqual(sig.getsignal(sig.SIGTERM), driver._raise_terminated)
            self.assertIs(sig.getsignal(sig.SIGTERM), driver._raise_terminated)
        self.assertEqual(sig.getsignal(sig.SIGTERM), before)

    def test_signal_helpers_put_back_sig_dfl_when_the_old_handler_is_unknown(self):
        calls = []

        def fake_signal(signum, handler):
            calls.append(handler)
            return None   # signal.signal returns None for a handler not installed from Python
        orig = driver.signal.signal
        driver.signal.signal = fake_signal
        try:
            for helper in (driver.sigterm_raises, driver.sigterm_deferred):
                calls.clear()
                with helper():
                    pass
                self.assertEqual(calls[-1], driver.signal.SIG_DFL, helper.__name__)
        finally:
            driver.signal.signal = orig

    def test_run_once_exits_1_on_terminated_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpath = os.path.join(tmp, "cell.json")
            Path(cpath).write_text(json.dumps(composition(tmp, scenarios=["api_reads"])))

            def terminated(comp, settings, n, runner=None):
                raise driver.Terminated("signal 15")
            orig = driver.run_cycle
            driver.run_cycle = terminated
            try:
                out = io.StringIO()
                rc = driver.main(["--composition", cpath, "run", "--once"], out=out)
            finally:
                driver.run_cycle = orig
        self.assertEqual(rc, 1)
        self.assertIn("terminated (signal 15)", out.getvalue())

    def test_sigterm_during_the_wait_restores_the_mode_and_the_cycle_writes_the_finding(self):
        import signal as sig
        if not hasattr(sig, "SIGTERM") or not hasattr(os, "kill") or sys.platform == "win32":
            self.skipTest("needs POSIX signals")

        def term(n):
            if n == 3:
                os.kill(os.getpid(), sig.SIGTERM)
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "rev").write_text("abc1234\n")
            comp = composition(tmp, scenarios=["config_push", "drift"],
                               config_push={"converge_interval": "60s"}, drift={"correct_seconds": 90})
            settings = driver.load_settings(comp)
            clock = FakeClock()
            cli = FakeCLI(clock, dict(job_handlers(["Status:  completed\n"])))
            pod = FakePodman(clock, correct_after=None, on_read=term)
            rec = driver.BufferedRecorder(settings["results_dir"])
            with self.assertRaises(driver.Terminated):
                driver.run_cycle(comp, settings, 0, runner=cli, clock=clock, sleep=clock.sleep, rows=ROWS,
                                 podman=pod, recorder=rec)
            self.assertEqual(sig.getsignal(sig.SIGTERM), sig.SIG_DFL)   # the handler is put back
        self.assertEqual(pod.modes["vsteward-001"], "0644")
        corrected = [r for r in rec.rows if r["step"] == "corrected"]
        self.assertEqual(corrected[0]["detail"], f"{SID1} interrupted by Terminated; restored by the driver")

    def test_kill_switch_engaged_before_inject_changes_nothing(self):
        def pod(c, tmp):
            def engage(n):
                if n == 1:   # the read before the change
                    Path(tmp, "KILL").write_text("on\n")
            return FakePodman(c, on_read=engage)
        with tempfile.TemporaryDirectory() as tmp:
            rows = self.run_drift(tmp, pod)
        self.assertEqual(self.chmods(), [])
        self.assertEqual([(r["scenario"], r["step"]) for r in rows], [("cell", "kill_switch")])

    def test_kill_switch_engaged_before_restore_leaves_it_not_restored(self):
        def pod(c, tmp):
            def engage(n):
                if n == 3:   # during the wait
                    Path(tmp, "KILL").write_text("on\n")
            return FakePodman(c, correct_after=None, on_read=engage)
        with tempfile.TemporaryDirectory() as tmp:
            rows = self.run_drift(tmp, pod)
        self.assertEqual(len(self.chmods()), 1)   # the drift only
        detail = [r for r in rows if r["step"] == "corrected"][0]["detail"]
        self.assertTrue(detail.startswith(f"{SID1} still drifted after 90s (converge interval 60s); not restored:"),
                        detail)
        self.assertEqual(self.pod.modes["vsteward-001"], "600")

    def test_no_drift_without_the_pushed_mode_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = self.run_drift(tmp, lambda c: FakePodman(c, modes={"vsteward-001": None, "vsteward-002": "644"}))
        self.assertEqual([(r["step"], r["ok"]) for r in rows], [("inject", False)])
        self.assertEqual(rows[0]["detail"], f"{SID1}: marker file unreadable before the change (want 0644)")
        self.assertEqual(self.chmods(), [])

    def test_a_steward_whose_converge_failed_is_not_measured(self):
        def dna(cli, args):
            return done(0, dna_json([(SID1, {"os": "linux"}),
                                     (SID2, uploaded_file_state(cli.uploaded[SID2]))]))
        with tempfile.TemporaryDirectory() as tmp:
            # converge_seconds defaults to 120; the fake clock makes the wait instant.
            rows = self.run_drift(tmp, lambda c: FakePodman(c), dna=dna)
        self.assertEqual([(r["step"], r["ok"], r.get("state")) for r in rows], [("inject", False, "not_measured")])
        self.assertEqual(rows[0]["detail"], f"{SID1} not measured: its config_push/converge in this cycle was not ok")
        self.assertEqual(self.chmods(), [])

    def test_an_unlabeled_container_is_never_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = self.run_drift(tmp, lambda c: FakePodman(c, labels=()))
        self.assertEqual([(r["step"], r["ok"]) for r in rows], [("inject", False)])
        self.assertIn("no label", rows[0]["detail"])

    def test_container_rows_the_fence_would_not_accept_are_refused(self):
        cases = {
            "no name": [dict(r, name=None) if r.get("steward_id") == SID1 else r for r in ROWS],
            "no prefix": [dict(r, name="other-001") if r.get("steward_id") == SID1 else r for r in ROWS],
        }
        for label, rows_in in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                rows = self.run_drift(tmp, lambda c: FakePodman(c), rows=rows_in)
                self.assertEqual([(r["step"], r["ok"]) for r in rows], [("inject", False)])
                self.assertEqual(rows[0]["detail"], f"{SID1}: no container in the cell status")
                self.assertEqual(self.chmods(), [])

    def test_two_containers_reporting_the_same_steward_id_are_refused(self):
        # The fence keeps SID1 (one confirmed ID); drift must not pick either container.
        dup = ROWS + [{"name": "vsteward-005", "steward_id": SID1, "tenant_id": "load-synthetic", "declared": True}]
        with tempfile.TemporaryDirectory() as tmp:
            rows = self.run_drift(tmp, lambda c: FakePodman(c), rows=dup)
        self.assertEqual([(r["step"], r["ok"]) for r in rows], [("inject", False)])
        self.assertEqual(rows[0]["detail"], f"{SID1}: 2 containers report this steward ID")
        self.assertEqual(self.chmods(), [])

    def test_an_undeclared_or_other_tenant_row_with_the_id_is_ignored(self):
        extra = ROWS + [{"name": "vsteward-009", "steward_id": SID1, "tenant_id": "other", "declared": True},
                        {"name": "vsteward-010", "steward_id": SID1, "tenant_id": "load-synthetic",
                         "declared": False}]
        with tempfile.TemporaryDirectory() as tmp:
            self.run_drift(tmp, lambda c: FakePodman(c), rows=extra)
        self.assertEqual({c[1] for c in self.chmods()}, {"vsteward-001"})

    def test_a_container_mode_that_is_not_octal_is_never_quoted(self):
        def runner(argv, **kw):
            return subprocess.CompletedProcess(argv, 0, "\x1b]0;x\x07 644 secret\n", "")
        self.assertIsNone(cell.Podman(runner=runner).file_mode("vsteward-001", "/var/lib/m"))

    def test_podman_chmod_checks_the_label_the_modes_and_the_file_type(self):
        calls = []

        def unlabeled(argv, **kw):
            calls.append(argv[1:])
            return subprocess.CompletedProcess(argv, 0, "other\n" if argv[1] == "inspect" else "", "")
        with self.assertRaises(cell.RuntimeFailure):
            cell.Podman(runner=unlabeled).chmod("vsteward-001", "600", "/var/lib/m")
        self.assertFalse([c for c in calls if c[0] == "exec"])
        for bad in (("600; rm", None), ("600", "644 -o")):
            with self.assertRaises(cell.RuntimeFailure):
                cell.Podman(runner=unlabeled).chmod("vsteward-001", bad[0], "/var/lib/m", from_mode=bad[1])

        def labeled(printed):
            def run(argv, **kw):
                calls.append(argv[1:])
                out = cell.LABEL_VALUE + "\n" if argv[1] == "inspect" else printed
                return subprocess.CompletedProcess(argv, 0, out, "")
            return run
        calls.clear()
        timeouts = []

        def timed(argv, **kw):
            timeouts.append(kw.get("timeout"))
            return labeled("/var/lib/m\n")(argv, **kw)
        cell.Podman(runner=timed).chmod("vsteward-001", "644", "/var/lib/m", timeout=20)
        self.assertEqual(timeouts, [20, 20])   # the label check and the exec
        calls.clear()
        cell.Podman(runner=labeled("/var/lib/m\n")).chmod("vsteward-001", "600", "/var/lib/m", from_mode="644")
        self.assertEqual(calls[-1], ["exec", "vsteward-001", "find", "/var/lib/m", "-maxdepth", "0", "-type", "f",
                                     "-perm", "644", "-exec", "chmod", "600", "{}", ";", "-print"])
        # find printed nothing: not a regular file (or not at the from mode), so nothing changed.
        with self.assertRaises(cell.NothingChanged):
            cell.Podman(runner=labeled("")).chmod("vsteward-001", "600", "/var/lib/m", from_mode="644")

    def test_the_converge_interval_is_pushed_with_the_marker_config(self):
        text = driver.render_config(SID1, "/var/lib", "m", "x", "60s")
        self.assertIn('  converge_interval: "60s"\n', text)
        self.assertNotIn("converge_interval", driver.render_config(SID1, "/var/lib", "m", "x"))

    def test_the_unit_timeout_constant_matches_the_systemd_unit(self):
        unit = Path(__file__).resolve().parents[1] / "deploy" / "systemd" / "cfgms-testcell-load.service"
        line = [ln for ln in unit.read_text().splitlines() if ln.startswith("TimeoutStartSec=")][0]
        self.assertEqual(line, "TimeoutStartSec=20min")
        self.assertEqual(driver.UNIT_TIMEOUT_SECONDS, 20 * 60)

    def test_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok = driver.load_settings(composition(tmp, scenarios=["config_push", "drift"],
                                                  config_push={"converge_interval": "2m"},
                                                  drift={"correct_seconds": 135}))
            self.assertEqual(ok["drift"]["correct_seconds"], 135)
            self.assertEqual(driver.load_settings(composition(tmp))["config_push"]["converge_interval"], None)
            bad = [
                {"scenarios": ["drift"], "config_push": {"converge_interval": "60s"}},
                {"scenarios": ["drift", "config_push"], "config_push": {"converge_interval": "60s"}},
                {"scenarios": ["config_push", "drift"]},
                {"scenarios": ["config_push", "drift"], "config_push": {"converge_interval": "60s"},
                 "drift": {"correct_seconds": 70}},
                {"scenarios": ["config_push", "drift"], "config_push": {"converge_interval": "60s"},
                 "drift": {"correct_seconds": 300}},
                # the cycle budget: 600 + 120 + 200 + 300 >= the unit's 1200 s
                {"scenarios": ["config_push", "drift"], "interval_seconds": 900,
                 "config_push": {"converge_interval": "60s", "timeout_seconds": 600},
                 "drift": {"correct_seconds": 200}},
                {"config_push": {"converge_interval": "10s"}},
                {"config_push": {"converge_interval": "1h"}},
                {"config_push": {"converge_interval": "60"}},
                {"config_push": {"converge_interval": "60s\nx"}},
                {"config_push": {"converge_interval": "60s\n"}},
                # the drift section is checked even when drift is not enabled
                {"drift": {"correct_seconds": 5000}},
                {"drift": {"correct_seconds": "90"}},
                {"drift": {"correct_secs": 90}},
                {"drift": []},
            ]
            for over in bad:
                with self.subTest(over=over), self.assertRaises(cell.CompositionError):
                    driver.load_settings(composition(tmp, **over))
            # Just under the budget is accepted: 500 + 120 + 200 + 300 = 1120.
            driver.load_settings(composition(tmp, scenarios=["config_push", "drift"], interval_seconds=900,
                                             config_push={"converge_interval": "60s", "timeout_seconds": 500},
                                             drift={"correct_seconds": 200}))


class PrometheusCompareTests(unittest.TestCase):
    """driver.py compare is the one load compare: driver steps and the Prometheus
    load queries in one verdict and one exit-code contract."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp))
        self.srv = PromServer()
        self.addCleanup(self.srv.close)
        self.tc_dir = os.path.join(self.tmp, "tc")
        os.makedirs(self.tc_dir)
        self.tc_cfg = os.path.join(self.tc_dir, "cell.json")
        self.write_tc(self.srv.url)
        self.sink = os.path.join(self.tmp, "alerts.jsonl")
        self.cpath = os.path.join(self.tmp, "composition.json")
        # enforce is refused at load until cfgms-tooling #109; its code path stays
        # tested here so it works when #109 turns it back on.
        driver.ENFORCE_AVAILABLE = True
        self.addCleanup(setattr, driver, "ENFORCE_AVAILABLE", False)
        self.set_mode("enforce")
        self.loads = [q for q in load_catalog().values() if q.kind == "load"]
        self.rows = []

    def set_mode(self, mode):
        extra = {} if mode is None else {"prometheus_compare": mode}
        Path(self.cpath).write_text(json.dumps(composition(
            self.tmp, alert_sink=self.sink, cell_name="lab", testcell_config=self.tc_cfg, **extra)))

    def write_tc(self, url):
        Path(self.tc_cfg).write_text(json.dumps({
            "cell": "lab", "repo": "acme-corp/product", "required_contexts": ["Post-merge build check"],
            "prometheus_url": url, "state_dir": self.tc_dir, "mode": "measure",
            "query_params": {"job": "j", "window": "15m", "min_stewards": 1}}))

    def answer(self, value):
        """Every load series answers value (None: empty result)."""
        for q in self.loads:
            for b in q.bindings():
                rendered = q.render({"job": "j", "window": "15m", "revision": RA, **b})
                if value is None:
                    self.srv.vector(rendered)
                else:
                    self.srv.vector(rendered, value)

    def deploy(self, rev, ms, day, since_ago=3600):
        """rev runs since since_ago seconds (None: no start time); 15m window."""
        def started(s):
            s["running"]["controller"] = {"revision": rev}
            if since_ago is not None:
                t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=since_ago)
                s["running"]["controller"]["since"] = t.strftime("%Y-%m-%dT%H:%M:%SZ")
        DeployState(os.path.join(self.tc_dir, "state.json")).update(started)
        self.rows += [row(rev, "steward_list", True, ms, f"2026-11-{day}T00:00:00Z") for _ in range(10)]
        write_results(self.tmp, self.rows)

    def compare(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = driver.main(["--composition", self.cpath, "compare", *args], out=out)
        return rc, out.getvalue(), err.getvalue()

    def baseline_then(self, value, ms=500):
        self.deploy(RA, 500, 28)
        self.answer(10)
        rc, out, _ = self.compare()
        self.assertEqual(rc, 4, out)  # one revision: nothing to compare yet
        self.deploy(RB, ms, 29)
        self.answer(value)

    def test_ok_only_when_both_parts_compared(self):
        self.baseline_then(10)
        rc, out, _ = self.compare()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"LOAD OK {RB} vs {RA}", out)
        self.assertIn("LOAD SERIES ok load.config_convergence_p95@", out)

    def test_series_regression_fails_the_compare_while_steps_pass(self):
        self.baseline_then(1000)
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 3, out)
        self.assertIn(f"LOAD REGRESSION {RB} vs {RA}: load.config_convergence_p95@", out)
        self.assertNotIn("LOAD OK", out)
        [a] = AlertSink(self.sink).alerts()
        self.assertEqual((a.key, a.severity, a.source), (f"load-regression:{RB}:{RA}", "warning", "load"))

    def test_step_and_series_regressions_of_one_pair_share_one_alert(self):
        self.baseline_then(1000, ms=5000)
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 3, out)
        [a] = AlertSink(self.sink).alerts()
        self.assertTrue(any(f.startswith("api_reads/steward_list") for f in a.evidence["findings"]))
        self.assertTrue(any(f.startswith("load.") for f in a.evidence["findings"]))
        self.assertIn("(already open)", self.compare("--alert")[1])

    def test_every_series_empty_is_insufficient_even_when_steps_pass(self):
        self.deploy(RA, 500, 28)
        self.answer(None)
        self.compare()
        self.deploy(RB, 500, 29)
        rc, out, _ = self.compare()
        self.assertEqual(rc, 4, out)
        self.assertIn("prometheus: no series could be compared", out)
        self.assertNotIn("LOAD OK", out)

    def test_unreachable_prometheus_is_insufficient(self):
        self.baseline_then(10)
        self.write_tc("http://127.0.0.1:1")
        rc, out, _ = self.compare()
        self.assertEqual(rc, 4, out)
        self.assertIn("prometheus: query failed", out)

    def test_step_regression_wins_over_an_insufficient_prometheus_part(self):
        self.baseline_then(10, ms=5000)
        self.write_tc("http://127.0.0.1:1")
        rc, out, _ = self.compare()
        self.assertEqual(rc, 3, out)
        self.assertIn("prometheus: query failed", out)
        self.assertNotIn("LOAD INSUFFICIENT", out)

    def test_damaged_baseline_line_is_insufficient(self):
        self.baseline_then(1000)
        store = os.path.join(self.tc_dir, "baselines.jsonl")
        Path(store).write_text("{torn\n")
        rc, out, _ = self.compare()
        self.assertEqual(rc, 4, out)
        self.assertIn("damaged line", out)

    def test_lost_series_warns_and_is_insufficient(self):
        self.baseline_then(10)
        q = next(q for q in self.loads if q.name == "load.config_convergence_p95")
        self.srv.vector(q.render({"job": "j", "window": "15m"}))
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 4, out)
        self.assertIn(f"no data any more at {RB} for load.config_convergence_p95@", out)
        self.assertIn(f"(last value at {RA})", out)
        [a] = AlertSink(self.sink).alerts()
        self.assertEqual(a.key, f"load-data-lost:{RB}:{RA}")

    def test_data_lost_on_the_same_revision_names_the_same_pair_as_its_alert(self):
        self.baseline_then(10)
        self.compare()  # RB has values now
        q = next(q for q in self.loads if q.name == "load.config_convergence_p95")
        self.srv.vector(q.render({"job": "j", "window": "15m"}))
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 4, out)
        self.assertIn(f"(last value at {RB})", out)
        [a] = AlertSink(self.sink).alerts()
        self.assertEqual(a.key, f"load-data-lost:{RB}:{RB}")

    # -- the Prometheus part never takes the step verdict down (review 3, F1/F2) --

    def corrupt_state(self):
        Path(os.path.join(self.tc_dir, "state.json")).write_text("{not json")

    def test_measure_survives_any_prometheus_failure(self):
        self.set_mode("measure")
        self.baseline_then(10, ms=5000)
        self.corrupt_state()
        rc, out, err = self.compare("--alert")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("the Prometheus part failed (JSONDecodeError)", out)
        self.assertNotIn("Traceback", err)
        [a] = AlertSink(self.sink).alerts()
        self.assertTrue(a.evidence["findings"][0].startswith("api_reads/steward_list"))

    def test_measure_failure_leaves_an_ok_step_verdict_ok(self):
        self.set_mode("measure")
        self.baseline_then(10)
        os.remove(os.path.join(self.tc_dir, "baselines.jsonl"))
        os.makedirs(os.path.join(self.tc_dir, "baselines.jsonl"))
        rc, out, _ = self.compare()
        self.assertEqual(rc, 0, out)
        self.assertIn("(IsADirectoryError)", out)

    def test_enforce_failure_is_insufficient_and_a_step_regression_still_wins(self):
        self.baseline_then(10)
        self.corrupt_state()
        rc, out, _ = self.compare()
        self.assertEqual(rc, 4, out)
        self.assertIn("prometheus: the Prometheus part failed (JSONDecodeError)", out)
        # The candidate's steps are now slow too.
        self.rows += [row(RB, "steward_list", True, 9000, "2026-11-29T00:00:01Z") for _ in range(10)]
        write_results(self.tmp, self.rows)
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 3, out)
        [a] = AlertSink(self.sink).alerts()
        self.assertEqual(a.key, f"load-regression:{RB}:{RA}")

    def test_enforce_testcell_config_errors_found_while_running_are_insufficient(self):
        self.baseline_then(10, ms=5000)
        os.remove(self.tc_cfg)
        rc, out, err = self.compare("--alert")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("prometheus: testcell: no cell config", out)
        self.assertEqual(len(AlertSink(self.sink).alerts()), 1)

    def test_data_lost_bound_comes_from_the_composition(self):
        Path(self.cpath).write_text(json.dumps(composition(
            self.tmp, alert_sink=self.sink, testcell_config=self.tc_cfg, prometheus_compare="enforce",
            data_lost_revisions=1)))
        self.baseline_then(10)
        q = next(q for q in self.loads if q.name == "load.config_convergence_p95")
        self.srv.vector(q.render({"job": "j", "window": "15m"}))
        self.assertIn("LOAD SERIES data_lost load.config_convergence_p95@", self.compare()[1])
        # RB is now the only revision within the bound of 1, and it has no value.
        self.assertIn("LOAD SERIES no_data load.config_convergence_p95@", self.compare()[1])
        with self.assertRaises(cell.CompositionError):
            driver.load_settings(composition(self.tmp, data_lost_revisions=0))
        self.assertEqual(driver.load_settings(composition(self.tmp))["data_lost_revisions"], 3)

    # -- maturity: the query window must hold only the running revision's traffic --

    def store_revisions(self):
        p = os.path.join(self.tc_dir, "baselines.jsonl")
        return [json.loads(ln)["revision"] for ln in Path(p).read_text().splitlines()] if os.path.exists(p) else []

    def test_just_after_a_deploy_nothing_is_recorded_and_enforce_is_4(self):
        self.deploy(RA, 500, 28)
        self.answer(10)
        self.compare()
        self.deploy(RB, 500, 29, since_ago=60)  # 15m window, deployed a minute ago
        self.answer(1000)
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 4, out)
        self.assertIn("not mature", out)
        self.assertIn("s left", out)
        self.assertNotIn(RB, self.store_revisions(), "nothing recorded for the new revision")
        self.assertEqual(AlertSink(self.sink).alerts(), [])
        self.deploy(RB, 500, 29, since_ago=901)  # same revision, the window has passed
        self.rows = self.rows[:-10]
        write_results(self.tmp, self.rows)
        rc, out, _ = self.compare()
        self.assertEqual(rc, 3, out)
        self.assertIn(RB, self.store_revisions())

    def test_missing_start_time_is_not_mature(self):
        self.deploy(RA, 500, 28)
        self.answer(10)
        self.compare()
        self.deploy(RB, 500, 29, since_ago=None)
        rc, out, _ = self.compare()
        self.assertEqual(rc, 4, out)
        self.assertIn("no usable start time", out)

    def test_measure_just_after_a_deploy_is_a_note(self):
        self.set_mode("measure")
        self.deploy(RA, 500, 28)
        self.answer(10)
        self.compare()
        self.deploy(RB, 500, 29, since_ago=60)
        rc, out, _ = self.compare()
        self.assertEqual(rc, 0, out)
        self.assertIn("(measure, not part of the verdict) not mature", out)

    # -- inputs the driver must pass to the baseline compare --

    def test_the_composition_kill_switch_counts_in_the_prometheus_part(self):
        self.baseline_then(1000)
        KillSwitch(os.path.join(self.tmp, "KILL")).engage("ops", "maintenance")  # load.kill_switch
        rc, out, _ = self.compare()
        self.assertEqual(rc, 4, out)
        self.assertIn("kill switch engaged", out)

    def test_series_line_gives_the_allowance_noise_parts_and_median_note(self):
        self.deploy(RA, 500, 27)
        for v in (10, 12, 11):           # three records of RA: the reference is their median
            self.answer(v)
            self.compare()
        with open(os.path.join(self.tc_dir, "baselines.jsonl"), encoding="utf-8") as f:
            records = [json.loads(line) for line in f]
        newest_ts = [r for r in records if r["query"] == "load.config_convergence_p95@3"][-1]["ts"]
        self.deploy(RB, 500, 28)
        self.answer(11)
        rc, out, _ = self.compare()
        line = next(ln for ln in out.splitlines()
                    if ln.startswith("LOAD SERIES ok load.config_convergence_p95@3 "))
        # The note is baseline.reference_note's text, not a copy kept in the driver.
        self.assertIn(f"previous=11@{RA} (median of 3 values; newest record {newest_ts})", line)
        # config_convergence: 2 x MAD 2 / IQR 1 -> spread 2; the bucket (10, 30] is 20
        # wide, capped at 0.5 x 11 = 5.5; noise 5.5 < cap 9.9; allowance 5.5.
        self.assertIn("allowance=5.5 (noise spread=2, bucket=5.5)", line)
        self.assertEqual(rc, 0, out)
        # The driver calls baseline.reference_note rather than formatting its own.
        orig = driver.baseline.reference_note
        driver.baseline.reference_note = lambda c: " <reference note>"
        try:
            _, out, _ = self.compare()
        finally:
            driver.baseline.reference_note = orig
        self.assertIn(f"previous=11@{RA} <reference note>", out)

    def test_no_retry_revisions_are_never_the_reference(self):
        rc_ = "c" * 40
        self.deploy(RA, 500, 27)
        self.answer(10)
        self.compare()
        self.deploy(RB, 500, 28)
        self.answer(5)  # better, so RB is a usable reference
        self.compare()
        DeployState(os.path.join(self.tc_dir, "state.json")).mark_no_retry(RB, "rolled back")
        self.deploy(rc_, 500, 29)
        self.answer(9)  # vs RB (5): a regression; vs RA (10): ok
        rc, out, _ = self.compare()
        self.assertIn(f"LOAD SERIES ok load.config_convergence_p95@3 value=9 previous=10@{RA}", out)
        self.assertEqual(rc, 0, out)

    def test_a_candidate_prefix_shorter_than_7_is_not_the_running_revision(self):
        self.baseline_then(10)
        rc, out, _ = self.compare("--candidate", RB[:6])
        self.assertIn(f"not the candidate {RB[:6]}", out)
        self.assertEqual(rc, 4)
        self.assertNotIn(f"not the candidate {RB[:7]}", self.compare("--candidate", RB[:7])[1])

    def test_cell_identity_failures_gone_on_the_candidate_is_not_a_regression(self):
        # main's cell/identity row is failure-only, like the other cell/* rows.
        self.rows += [{"revision": RA, "scenario": "cell", "step": "identity", "ok": False, "ms": 0,
                       "ts": "2026-11-28T00:00:00Z"} for _ in range(6)]
        self.baseline_then(10)
        rc, out, _ = self.compare()
        self.assertEqual(rc, 0, out)
        self.assertIn("cell/identity: failed 6 times on the baseline, absent on the candidate", out)

    # -- a sink that cannot be written never changes the verdict --

    def test_unwritable_sink_in_measure_with_a_step_regression_keeps_exit_3(self):
        self.set_mode("measure")
        os.makedirs(self.sink)  # a directory where the sink file should be
        self.baseline_then(10, ms=5000)
        rc, out, err = self.compare("--alert")
        self.assertEqual(rc, 3, out + err)
        self.assertIn(f"LOAD NOTE alert sink {self.sink} not written (IsADirectoryError)", out)
        self.assertNotIn("Traceback", err)

    def test_unwritable_sink_in_enforce_with_a_series_regression_keeps_exit_3(self):
        os.makedirs(self.sink)
        self.baseline_then(1000)
        rc, out, err = self.compare("--alert")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("not written (IsADirectoryError)", out)

    def test_sink_failing_halfway_reports_what_was_written(self):
        class FailsOnSecondWrite(AlertSink):
            calls = 0

            def raise_alert(self, **kw):
                FailsOnSecondWrite.calls += 1
                if FailsOnSecondWrite.calls == 2:
                    raise OSError("disk full")
                return super().raise_alert(**kw)

        real = driver.AlertSink
        driver.AlertSink = FailsOnSecondWrite
        self.addCleanup(setattr, driver, "AlertSink", real)
        self.baseline_then(10, ms=5000)  # a step regression ...
        q = next(q for q in self.loads if q.name == "load.config_convergence_p95")
        self.srv.vector(q.render({"job": "j", "window": "15m"}))  # ... and one lost series
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 3, out)
        self.assertIn(f"load-regression:{RB}:{RA} (new)", out, "the written alert is printed")
        self.assertIn("not written (OSError); 1 finding(s) not alerted", out)
        [a] = AlertSink(self.sink).alerts()
        self.assertEqual(a.key, f"load-regression:{RB}:{RA}")

    def test_unwritable_sink_with_a_lost_series_keeps_exit_4(self):
        os.makedirs(self.sink)
        self.baseline_then(10)
        q = next(q for q in self.loads if q.name == "load.config_convergence_p95")
        self.srv.vector(q.render({"job": "j", "window": "15m"}))
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 4, out)
        self.assertIn("not written", out)

    def test_data_lost_time_bound_comes_from_the_composition(self):
        self.deploy(RA, 500, 28)
        self.answer(10)
        self.compare()
        store = Path(os.path.join(self.tc_dir, "baselines.jsonl"))
        two_days_ago = time.time() - 2 * 86400
        recs = [json.loads(ln) for ln in store.read_text().splitlines()]
        store.write_text("".join(json.dumps({**r, "at": two_days_ago}) + "\n" for r in recs))
        self.deploy(RB, 500, 29)
        q = next(q for q in self.loads if q.name == "load.config_convergence_p95")
        self.srv.vector(q.render({"job": "j", "window": "15m"}))
        self.assertIn("LOAD SERIES data_lost load.config_convergence_p95@", self.compare()[1], "within 7 days")
        Path(self.cpath).write_text(json.dumps(composition(
            self.tmp, alert_sink=self.sink, testcell_config=self.tc_cfg, prometheus_compare="enforce",
            data_lost_days=1)))
        store.write_text("".join(json.dumps({**r, "at": two_days_ago}) + "\n" for r in recs))
        self.assertIn("LOAD SERIES no_data load.config_convergence_p95@", self.compare()[1], "older than 1 day")
        for bad in (0, 91):
            with self.assertRaises(cell.CompositionError):
                driver.load_settings(composition(self.tmp, data_lost_days=bad))
        self.assertEqual(driver.load_settings(composition(self.tmp))["data_lost_days"], 7)

    def test_alert_without_a_sink_is_refused_at_load_time(self):
        Path(self.cpath).write_text(json.dumps(composition(
            self.tmp, testcell_config=self.tc_cfg, prometheus_compare="enforce")))
        self.deploy(RA, 500, 28)
        rc, out, err = self.compare("--alert")
        self.assertEqual(rc, 2)
        self.assertIn("needs load.alert_sink", err)
        self.assertEqual(out, "", "nothing compared")

    def test_candidate_other_than_the_running_revision_is_insufficient(self):
        self.baseline_then(10)
        rc, out, _ = self.compare("--candidate", RA, "--baseline", RB)
        self.assertEqual(rc, 4, out)
        self.assertIn(f"not the candidate {RA}", out)

    def test_kill_switch_is_insufficient_and_raises_nothing(self):
        self.baseline_then(1000)
        KillSwitch(os.path.join(self.tc_dir, "KILL")).engage("ops", "maintenance")
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 4, out)
        self.assertIn("kill switch engaged", out)
        self.assertEqual(AlertSink(self.sink).alerts(), [])

    def test_prometheus_url_with_a_password_is_refused_without_echo(self):
        self.write_tc("http://user:S3CRETTOKEN@127.0.0.1")
        self.deploy(RA, 500, 28)
        rc, out, err = self.compare()
        self.assertEqual(rc, 4, "found while running: insufficient, not a load-time exit 2")
        self.assertIn("must not contain a user name or password", out)
        self.assertNotIn("S3CRETTOKEN", out + err)

    # -- load.prometheus_compare modes --

    def test_off_is_the_default_and_never_queries(self):
        self.set_mode(None)
        self.baseline_then(1000)
        seen = len(self.srv.seen)
        rc, out, _ = self.compare()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.srv.seen), seen, "Prometheus was not queried")
        self.assertIn("prometheus_compare is off", out)
        self.assertNotIn("LOAD SERIES", out)

    def test_measure_reports_and_records_but_never_changes_the_verdict(self):
        self.set_mode("measure")
        self.baseline_then(1000)
        store = os.path.join(self.tc_dir, "baselines.jsonl")
        before = len(Path(store).read_text().splitlines())
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 0, out)
        self.assertIn("LOAD SERIES regression load.config_convergence_p95@", out)
        self.assertIn("(measure) regression", out)
        self.assertIn(f"LOAD OK {RB} vs {RA}", out)
        self.assertGreater(len(Path(store).read_text().splitlines()), before, "values recorded")
        self.assertEqual(AlertSink(self.sink).alerts(), [], "measure raises no alerts")
        self.assertNotIn("LOAD ALERT", out)

    def test_measure_lost_series_raises_no_alert(self):
        self.set_mode("measure")
        self.baseline_then(10)
        q = next(q for q in self.loads if q.name == "load.config_convergence_p95")
        self.srv.vector(q.render({"job": "j", "window": "15m"}))
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 0, out)
        self.assertIn("LOAD SERIES data_lost load.config_convergence_p95@", out)
        self.assertEqual(AlertSink(self.sink).alerts(), [])

    def test_measure_keeps_step_alerts(self):
        self.set_mode("measure")
        self.baseline_then(1000, ms=5000)
        rc, out, _ = self.compare("--alert")
        self.assertEqual(rc, 3, out)
        [a] = AlertSink(self.sink).alerts()
        self.assertTrue(all(f.startswith("api_reads/") for f in a.evidence["findings"]), a.evidence)

    def test_measure_with_every_series_empty_keeps_the_client_side_verdict(self):
        self.set_mode("measure")
        self.deploy(RA, 500, 28)
        self.answer(None)
        self.compare()
        self.deploy(RB, 500, 29)
        rc, out, _ = self.compare()
        self.assertEqual(rc, 0, out)
        self.assertIn("(measure, not part of the verdict) no series could be compared", out)
        self.write_tc("http://127.0.0.1:1")
        self.assertEqual(self.compare()[0], 0, "unreachable Prometheus changes nothing in measure")

    def test_measure_with_a_broken_testcell_config_keeps_the_verdict(self):
        self.set_mode("measure")
        self.baseline_then(10)
        self.write_tc("http://user:S3CRETTOKEN@127.0.0.1")
        rc, out, err = self.compare()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("S3CRETTOKEN", out + err)

    def test_enforce_with_every_series_empty_is_4(self):
        # test_every_series_empty_is_insufficient_even_when_steps_pass runs in enforce;
        # this names the case.
        self.deploy(RA, 500, 28)
        self.answer(None)
        self.compare()
        self.deploy(RB, 500, 29)
        self.assertEqual(self.compare()[0], 4)

    def test_enforce_is_refused_until_109_and_measure_still_loads(self):
        driver.ENFORCE_AVAILABLE = False      # the shipped value
        with self.assertRaises(cell.CompositionError) as cm:
            driver.load_settings(composition(self.tmp, prometheus_compare="enforce", testcell_config=self.tc_cfg))
        self.assertIn("enforce is not available until series regressions must persist across windows, "
                      "cfgms-tooling #109", str(cm.exception))
        self.assertEqual(driver.load_settings(composition(
            self.tmp, prometheus_compare="measure", testcell_config=self.tc_cfg))["prometheus_compare"], "measure")
        # The compare command refuses it with the same message, as a composition error.
        self.set_mode("enforce")
        rc, out, err = self.compare()
        self.assertEqual(rc, 2, out + err)
        self.assertIn("cfgms-tooling #109", out + err)

    def test_mode_is_validated_and_needs_the_testcell_config(self):
        with self.assertRaises(cell.CompositionError):
            driver.load_settings(composition(self.tmp, prometheus_compare="on", testcell_config=self.tc_cfg))
        with self.assertRaises(cell.CompositionError):
            driver.load_settings(composition(self.tmp, prometheus_compare="enforce"))
        self.assertEqual(driver.load_settings(composition(self.tmp))["prometheus_compare"], "off")

    def test_testcell_config_must_be_an_absolute_path(self):
        with self.assertRaises(cell.CompositionError):
            driver.load_settings(composition(self.tmp, testcell_config="relative/cell.json"))


class OnceCycleNumberTests(unittest.TestCase):
    def test_once_derives_cycle_number_from_the_clock(self):
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            cpath = os.path.join(tmp, "cell.json")
            Path(cpath).write_text(json.dumps(composition(tmp, scenarios=["api_reads"], interval_seconds=300)))
            orig_cycle, orig_time = driver.run_cycle, driver.time.time
            driver.run_cycle = lambda comp, settings, n, runner=None: seen.append(n) or "rev"
            try:
                for t in (3000.0, 3299.0, 3300.0):
                    driver.time.time = lambda t=t: t
                    driver.main(["--composition", cpath, "run", "--once"], out=io.StringIO())
            finally:
                driver.run_cycle, driver.time.time = orig_cycle, orig_time
        self.assertEqual(seen, [10, 10, 11])


class RecorderTests(unittest.TestCase):
    def test_one_file_per_utc_day_and_clipped_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = datetime.datetime(2026, 11, 29, 23, 59, 59, tzinfo=datetime.timezone.utc)
            rec = driver.Recorder(tmp, now=lambda: now)
            ctx = driver.Context({"controller_cli": ["cfg"]}, {}, None, None, None, rec, "abc1234")
            ctx.record("s", "x", False, 12, "line one\nline two " + "y" * 500)
            [r] = driver.read_results(tmp)[0]
            self.assertTrue(os.path.exists(os.path.join(tmp, "load-20261129.jsonl")))
            self.assertEqual(r["ts"], "2026-11-29T23:59:59Z")
            self.assertTrue(r["detail"].startswith("line one line two y"))
            self.assertEqual(len(r["detail"]), driver.DETAIL_MAX)


if __name__ == "__main__":
    unittest.main()
