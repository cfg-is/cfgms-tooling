#!/usr/bin/env python3
"""Tests for the unattended load cycle (driver.py cycle), results retention
(driver.py prune-results) and the deploy marker (testcell deploy begin/end).
Run: python3 testcell/tests/unattended_test.py"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "load"))
sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
sys.path.insert(2, str(Path(__file__).resolve().parent))

import cell  # noqa: E402
import driver  # noqa: E402
import testcell  # noqa: E402
from cellstate import DeployMarker, DeployState, KillSwitch, atomic_write_json  # noqa: E402
from driver_test import ROWS, FakeClock, FakeCLI, composition  # noqa: E402

RA, RB = "a" * 40, "b" * 40


def stamp(seconds_ago):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class CycleBase(unittest.TestCase):
    """A cell whose testcell state dir is <tmp>/state, with the load kill switch on
    the same KILL file, revision_file <tmp>/rev and the api_reads scenario only."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = Path(self.tmp, "state")
        self.state.mkdir()
        self.tc_cfg = os.path.join(self.tmp, "testcell.json")
        Path(self.tc_cfg).write_text(json.dumps({
            "cell": "lab", "repo": "acme-corp/product", "required_contexts": ["Post-merge build check"],
            "prometheus_url": "http://127.0.0.1:9", "state_dir": str(self.state), "mode": "measure",
            "query_params": {"job": "j", "window": "15m", "min_stewards": 1}}))
        self.rev = Path(self.tmp, "rev")
        self.comp = composition(self.tmp, scenarios=["api_reads"], testcell_config=self.tc_cfg,
                                alert_sink=str(self.state / "alerts.jsonl"),
                                kill_switch=str(self.state / "KILL"))
        self.settings = driver.load_settings(self.comp)
        self.deploy_state = DeployState(self.state / "state.json")
        self.marker = DeployMarker(self.state / "DEPLOYING")
        self.deployed(RA)
        orig_status, orig_podman = cell.status, cell.Podman
        cell.status = lambda comp, rt: {"virtual": ROWS}
        cell.Podman = lambda: None

        def restore():
            cell.status, cell.Podman = orig_status, orig_podman
        self.addCleanup(restore)

    def deployed(self, rev, since=None):
        """A finished deploy of rev: the running revision stamped and revision_file written."""
        def f(s):
            s["running"]["controller"] = {"revision": rev, "since": since or stamp(60)}
        self.deploy_state.update(f)
        self.rev.write_text(rev + "\n")

    def cycle(self, runner=None):
        runner = runner or FakeCLI(FakeClock())
        out = io.StringIO()
        rc = driver.unattended_cycle(self.comp, self.settings, out, runner=runner)
        return rc, out.getvalue(), runner

    def results(self):
        return driver.read_results(self.settings["results_dir"])[0]


class KillSwitchTests(CycleBase):
    def test_engaged_switch_is_a_clean_no_op(self):
        KillSwitch(self.state / "KILL").engage("op", "investigating")
        rc, out, cli = self.cycle()
        self.assertEqual(rc, 0)
        self.assertEqual(cli.calls, [])          # no controller (or podman) call
        self.assertEqual(self.results(), [])     # nothing recorded
        self.assertIn("skipped: kill switch engaged", out)
        self.assertNotIn("LOAD", out)            # no compare, no alert
        self.assertFalse((self.state / "alerts.jsonl").exists())
        self.assertEqual(out.count("\n"), 1)     # one logged line

    def test_testcell_switch_counts_when_the_load_switch_is_another_file(self):
        self.comp = composition(self.tmp, scenarios=["api_reads"], testcell_config=self.tc_cfg,
                                alert_sink=str(self.state / "alerts.jsonl"),
                                kill_switch=os.path.join(self.tmp, "other-KILL"))
        self.settings = driver.load_settings(self.comp)
        KillSwitch(self.state / "KILL").engage("op", "now")
        rc, out, cli = self.cycle()
        self.assertEqual((rc, cli.calls, self.results()), (0, [], []))
        self.assertIn(str(self.state / "KILL"), out)

    def test_switch_engaged_after_the_run_keeps_the_rows_and_skips_compare(self):
        cli = FakeCLI(FakeClock())
        inner = cli.__call__

        def engage_on_dna(argv, **kw):
            if "dna" in argv:
                KillSwitch(self.state / "KILL").engage("op", "mid-cycle")
            return inner(argv, **kw)
        rc, out, _ = self.cycle(engage_on_dna)
        self.assertEqual(rc, 0)
        self.assertIn("compare skipped: kill switch engaged", out)
        self.assertNotIn("LOAD", out)
        self.assertEqual({r["revision"] for r in self.results()}, {RA})


class DeployHoldTests(CycleBase):
    def test_deploy_marker_skips_the_cycle(self):
        self.marker.begin(RB, "deploy-agent")
        rc, out, cli = self.cycle()
        self.assertEqual((rc, cli.calls, self.results()), (0, [], []))
        self.assertIn("skipped: a deploy is in progress", out)
        self.assertIn(RB, out)

    def test_stale_deploy_marker_fails_the_unit(self):
        atomic_write_json(self.marker.path, {"revision": RB, "by": "deploy-agent", "since": stamp(7300)})
        rc, out, cli = self.cycle()
        self.assertEqual((rc, cli.calls, self.results()), (1, [], []))
        self.assertIn("older than load.deploy_max_seconds (7200 s)", out)

    def test_marker_without_a_start_time_fails_the_unit(self):
        self.marker.path.write_text("not json")
        rc, out, cli = self.cycle()
        self.assertEqual((rc, cli.calls), (1, []))
        self.assertIn("no usable start time", out)

    def test_revision_file_behind_the_running_revision_skips(self):
        # The running revision is stamped; revision_file is written only at the end
        # of the deploy (steward rollout still running).
        def f(s):
            s["running"]["controller"] = {"revision": RB, "since": stamp(30)}
        self.deploy_state.update(f)
        rc, out, cli = self.cycle()
        self.assertEqual((rc, cli.calls, self.results()), (0, [], []))
        self.assertIn("a deploy has not finished", out)

    def test_revision_mismatch_older_than_the_bound_fails_the_unit(self):
        def f(s):
            s["running"]["controller"] = {"revision": RB, "since": stamp(8000)}
        self.deploy_state.update(f)
        rc, out, cli = self.cycle()
        self.assertEqual((rc, cli.calls), (1, []))
        self.assertIn("did not finish writing revision_file", out)

    def test_short_revision_file_matches_the_full_running_revision(self):
        self.rev.write_text(RA[:12] + "\n")
        rc, out, cli = self.cycle()
        self.assertNotIn("skipped", out)
        self.assertTrue(cli.calls)

    def test_no_running_revision_fails_the_unit(self):
        self.deploy_state.path.unlink()
        rc, out, cli = self.cycle()
        self.assertEqual((rc, cli.calls), (1, []))
        self.assertIn("no running controller revision", out)

    def test_unreadable_deploy_state_fails_the_unit(self):
        self.deploy_state.path.write_text("{torn")
        rc, out, cli = self.cycle()
        self.assertEqual((rc, cli.calls), (1, []))
        self.assertIn("deploy state cannot be read", out)

    def test_missing_revision_file_fails_the_unit(self):
        self.rev.unlink()
        rc, out, cli = self.cycle()
        self.assertEqual((rc, cli.calls), (1, []))
        self.assertIn("holds no revision", out)


class MidCycleTests(CycleBase):
    def runner_that(self, action):
        """A FakeCLI that runs action() when the cycle reaches its "steward list" call."""
        cli = FakeCLI(FakeClock())
        inner = cli.__call__

        def run(argv, **kw):
            if "list" in argv:
                action()
            return inner(argv, **kw)
        run.calls = cli.calls
        return run

    def test_revision_change_mid_cycle_records_against_neither_revision(self):
        rc, out, cli = self.cycle(self.runner_that(lambda: self.deployed(RB)))
        self.assertEqual(rc, 0)
        self.assertTrue(cli.calls)
        self.assertEqual(self.results(), [])     # not under RA, not under RB
        self.assertIn("discarded 3 result row(s), recorded against no revision", out)
        self.assertIn("the running revision changed during the cycle", out)
        self.assertNotIn("LOAD", out)            # no compare on a discarded cycle

    def test_restamp_of_the_same_revision_mid_cycle_discards(self):
        rc, out, _ = self.cycle(self.runner_that(lambda: self.deployed(RA, since=stamp(1))))
        self.assertEqual((rc, self.results()), (0, []))
        self.assertIn("discarded", out)

    def test_deploy_starting_mid_cycle_discards(self):
        rc, out, _ = self.cycle(self.runner_that(lambda: self.marker.begin(RB, "deploy-agent")))
        self.assertEqual((rc, self.results()), (0, []))
        self.assertIn("discarded 3 result row(s)", out)
        self.assertIn("a deploy is in progress", out)

    def test_deploy_that_begins_and_ends_inside_the_cycle_discards(self):
        # begin, a failed rollout and a rollback, end: the marker is gone again and
        # the running revision is unchanged by the second check, but the deploy
        # generation moved.
        def deploy_and_roll_back():
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(testcell.main(["--config", self.tc_cfg, "deploy", "begin",
                                                "--revision", RB, "--by", "deploy-agent"]), 0)
                self.assertEqual(testcell.main(["--config", self.tc_cfg, "deploy", "end"]), 0)
        rc, out, _ = self.cycle(self.runner_that(deploy_and_roll_back))
        self.assertEqual((rc, self.results()), (0, []))
        self.assertIn("discarded 3 result row(s)", out)
        self.assertIn("the running revision changed during the cycle", out)
        self.assertIsNone(self.marker.probe())

    def test_stale_hold_found_on_the_second_check_fails_the_unit(self):
        def stale_marker():
            atomic_write_json(self.marker.path, {"revision": RB, "by": "deploy-agent", "since": stamp(8000)})
        rc, out, _ = self.cycle(self.runner_that(stale_marker))
        self.assertEqual((rc, self.results()), (1, []))
        self.assertIn("discarded 3 result row(s)", out)
        self.assertIn("older than load.deploy_max_seconds", out)

    def test_change_after_the_flush_skips_the_compare(self):
        test = self

        class DeployOnFlush(driver.BufferedRecorder):
            def flush(self):
                n = super().flush()
                test.deployed(RB)
                return n
        out = io.StringIO()
        rc = driver.unattended_cycle(self.comp, self.settings, out, runner=FakeCLI(FakeClock()),
                                     recorder=DeployOnFlush(self.settings["results_dir"]))
        self.assertEqual(rc, 0)
        self.assertEqual({r["revision"] for r in self.results()}, {RA})   # taken while stable
        self.assertIn("compare skipped: the running revision changed after the rows were written",
                      out.getvalue())
        self.assertNotIn("LOAD", out.getvalue())

    def test_compare_after_the_flush_names_the_flushed_revision(self):
        # Another writer appends rows of some other revision, with a later ts, between
        # the flush and the compare. The compare must still judge the cycle's own
        # revision (RA) against the baseline, not that writer's revision, which by
        # recency alone would become the default candidate.
        rc_rev = "c" * 40
        test = self

        class OtherWriterOnFlush(driver.BufferedRecorder):
            def flush(self):
                rows = list(self.rows)
                n = super().flush()
                old = driver.Recorder(test.settings["results_dir"],
                                      now=lambda: datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))
                for i in range(5):   # min_samples of every step: RC is a usable baseline
                    for r in rows:
                        old.write(dict(r, revision=rc_rev, ts=f"2026-01-01T00:00:0{i}Z"))
                # The concurrent writer: the newest rows, one sample each, two minutes
                # ahead (inside summarize()'s 10-minute future-clock tolerance).
                later = (datetime.datetime.now(datetime.timezone.utc)
                         + datetime.timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
                for r in rows:
                    self.write(dict(r, revision=RB, ts=later))
                return n
        out = io.StringIO()
        rc = driver.unattended_cycle(self.comp, self.settings, out, runner=FakeCLI(FakeClock()),
                                     recorder=OtherWriterOnFlush(self.settings["results_dir"]))
        text = out.getvalue()
        self.assertIn(f"recorded 3 result row(s) on revision {RA}", text)
        verdicts = [line for line in text.splitlines()
                    if line.startswith(("LOAD OK", "LOAD REGRESSION", "LOAD INSUFFICIENT"))]
        self.assertTrue(verdicts, text)
        for line in verdicts:
            self.assertIn(RA, line)
            self.assertNotIn(RB, line)
        self.assertIn(f"{RA} vs {rc_rev}", verdicts[-1])
        self.assertEqual(rc, 4, text)   # one cycle: too few candidate samples, but the right pair

    def test_a_failed_converge_row_is_printed_as_a_load_finding(self):
        rec = driver.BufferedRecorder(self.settings["results_dir"])
        rec.add({"revision": RA, "scenario": "config_push", "step": "converge", "ok": False, "ms": 120000,
                 "detail": "steward-1795-bbb not converged after 120s: content differs"})
        rec.add({"revision": RA, "scenario": "config_push", "step": "converge", "ok": True, "ms": 9000,
                 "detail": ""})
        out = io.StringIO()
        driver.unattended_cycle(self.comp, self.settings, out, runner=FakeCLI(FakeClock()), recorder=rec)
        lines = [ln for ln in out.getvalue().splitlines() if ln.startswith("LOAD FINDING")]
        self.assertEqual(lines, [f"LOAD FINDING config_push/converge on {RA}: "
                                 "steward-1795-bbb not converged after 120s: content differs"])

    def test_failed_drift_rows_are_printed_as_load_findings(self):
        rec = driver.BufferedRecorder(self.settings["results_dir"])
        rec.add({"revision": RA, "scenario": "drift", "step": "inject", "ok": True, "ms": 300, "detail": ""})
        rec.add({"revision": RA, "scenario": "drift", "step": "corrected", "ok": False, "ms": 150000,
                 "detail": "steward-1795-bbb still drifted after 150s; restored by the driver"})
        rec.add({"revision": RA, "scenario": "drift", "step": "error", "ok": False, "ms": 0,
                 "detail": "OSError: podman went away"})
        out = io.StringIO()
        driver.unattended_cycle(self.comp, self.settings, out, runner=FakeCLI(FakeClock()), recorder=rec)
        lines = [ln for ln in out.getvalue().splitlines() if ln.startswith("LOAD FINDING")]
        self.assertEqual(lines, [f"LOAD FINDING drift/corrected on {RA}: "
                                 "steward-1795-bbb still drifted after 150s; restored by the driver",
                                 f"LOAD FINDING drift/error on {RA}: OSError: podman went away"])

    def test_sigterm_during_drift_still_writes_the_rows_and_prints_the_finding(self):
        detail = "steward-1795-bbb interrupted by Terminated; restored by the driver"

        def terminated_cycle(comp, settings, cycle_no, runner=None, recorder=None, **kw):
            recorder.add({"revision": RA, "scenario": "drift", "step": "inject", "ok": True, "ms": 300,
                          "detail": ""})
            recorder.add({"revision": RA, "scenario": "drift", "step": "corrected", "ok": False, "ms": 20000,
                          "detail": detail})
            raise driver.Terminated("signal 15")
        orig, driver.run_cycle = driver.run_cycle, terminated_cycle
        try:
            out = io.StringIO()
            rc = driver.unattended_cycle(self.comp, self.settings, out, runner=FakeCLI(FakeClock()))
        finally:
            driver.run_cycle = orig
        text = out.getvalue()
        self.assertEqual(rc, 1, text)
        self.assertIn(f"recorded 2 result row(s) on revision {RA}", text)
        self.assertIn(f"LOAD FINDING drift/corrected on {RA}: {detail}", text)
        self.assertIn("terminated (signal 15); compare skipped", text)
        self.assertNotIn("LOAD OK", text)
        steps = [(r["scenario"], r["step"]) for r in self.results()]
        self.assertIn(("drift", "corrected"), steps)

    def test_not_measured_drift_rows_are_load_notes_naming_the_step(self):
        rec = driver.BufferedRecorder(self.settings["results_dir"])
        rec.add({"revision": RA, "scenario": "drift", "step": "inject", "ok": False, "ms": 0,
                 "detail": "steward-1795-aaa not measured: its config_push/converge in this cycle was not ok",
                 "state": "not_measured"})
        out = io.StringIO()
        driver.unattended_cycle(self.comp, self.settings, out, runner=FakeCLI(FakeClock()), recorder=rec)
        text = out.getvalue()
        self.assertNotIn("LOAD FINDING", text)
        self.assertNotIn("known gap", text)
        self.assertIn(f"LOAD NOTE drift/inject on {RA}: steward-1795-aaa not measured: its config_push/converge "
                      "in this cycle was not ok", text)

    def test_not_measured_converge_rows_are_one_load_note_not_a_finding(self):
        self.comp["load"]["config_push"] = {"converge_known_gap": "cfg-is/cfgms#1"}
        self.settings = driver.load_settings(self.comp)
        rec = driver.BufferedRecorder(self.settings["results_dir"])
        for sid in ("steward-1795-aaa", "steward-1795-bbb"):
            rec.add({"revision": RA, "scenario": "config_push", "step": "converge", "ok": False, "ms": 120000,
                     "detail": f"{sid} not measured: known gap cfg-is/cfgms#1", "state": "not_measured"})
        out = io.StringIO()
        driver.unattended_cycle(self.comp, self.settings, out, runner=FakeCLI(FakeClock()), recorder=rec)
        text = out.getvalue()
        self.assertNotIn("LOAD FINDING", text)
        self.assertIn(f"LOAD NOTE config_push/converge on {RA}: 2 steward(s) not measured, "
                      "known gap cfg-is/cfgms#1", text)

    def test_stable_cycle_records_then_compares(self):
        rc, out, _ = self.cycle()
        rows = self.results()
        self.assertEqual(len(rows), 3)
        self.assertEqual({r["revision"] for r in rows}, {RA})
        self.assertIn(f"recorded 3 result row(s) on revision {RA}", out)
        # One revision only: compare runs and has no baseline yet.
        self.assertIn("LOAD INSUFFICIENT", out)
        self.assertEqual(rc, 4)

    def test_rows_keep_the_time_they_were_taken(self):
        rec = driver.BufferedRecorder(self.settings["results_dir"],
                                      now=lambda: datetime.datetime(2026, 11, 29, 23, 59, 59,
                                                                    tzinfo=datetime.timezone.utc))
        rec.add({"revision": RA, "scenario": "s", "step": "x", "ok": True, "ms": 1, "detail": ""})
        self.assertEqual(self.results(), [])
        rec.now = lambda: datetime.datetime(2026, 11, 30, 0, 0, 5, tzinfo=datetime.timezone.utc)
        self.assertEqual(rec.flush(), 1)
        [r] = self.results()
        self.assertEqual(r["ts"], "2026-11-29T23:59:59Z")
        self.assertEqual(rec.discard(), 0)


class CycleCommandTests(unittest.TestCase):
    def main(self, comp):
        with tempfile.TemporaryDirectory() as tmp:
            cpath = os.path.join(tmp, "cell.json")
            Path(cpath).write_text(json.dumps(comp))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = driver.main(["--composition", cpath, "cycle"], out=io.StringIO())
        return rc, err.getvalue()

    def test_cycle_needs_the_testcell_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, err = self.main(composition(tmp, alert_sink=os.path.join(tmp, "a.jsonl")))
        self.assertEqual(rc, 2)
        self.assertIn("load.testcell_config", err)

    def test_cycle_needs_the_alert_sink(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, err = self.main(composition(tmp, testcell_config=os.path.join(tmp, "tc.json")))
        self.assertEqual(rc, 2)
        self.assertIn("load.alert_sink", err)

    def test_deploy_max_seconds_is_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in (10, 100000, "1h", True):
                with self.assertRaises(cell.CompositionError):
                    driver.load_settings(composition(tmp, deploy_max_seconds=bad))
            self.assertEqual(driver.load_settings(composition(tmp))["deploy_max_seconds"], 7200)


def result_line(rev, ts, ms=5):
    return json.dumps({"revision": rev, "scenario": "api_reads", "step": "steward_list",
                       "ok": True, "ms": ms, "detail": "", "ts": ts}) + "\n"


THRESHOLDS = driver.DEFAULTS["thresholds"]   # min_samples 5


class PruneResultsTests(unittest.TestCase):
    TODAY = datetime.date(2026, 11, 30)

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, day, rows):
        """rows: [(revision, count, "HH:MM")]; appended to that day's file."""
        name = f"load-{day.strftime('%Y%m%d')}.jsonl"
        with open(os.path.join(self.dir, name), "a") as f:
            for rev, count, hhmm in rows:
                for i in range(count):
                    f.write(result_line(rev, day.strftime(f"%Y-%m-%dT{hhmm}:{i % 60:02d}Z")))
        return name

    def days_ago(self, n, today=None):
        return (today or self.TODAY) - datetime.timedelta(days=n)

    def prune(self, keep_days=30, today=None):
        return driver.prune_results(self.dir, keep_days, today or self.TODAY, THRESHOLDS)

    def verdict(self):
        summary, last = driver.summarize(driver.read_results(self.dir)[0])
        verdict, base, cand, _, _ = driver.compare(summary, last, THRESHOLDS)
        return verdict, base, cand

    def test_a_sparse_last_baseline_day_keeps_the_whole_baseline(self):
        # A ran Oct 1-3 (51 rows, only 3 on Oct 3); B was deployed on Oct 3 and runs
        # since. On Nov 2 the Oct 1 and Oct 2 files are outside a 30-day window, but
        # they hold most of A's samples: removing them leaves A below min_samples
        # and compare without a baseline for good.
        today = datetime.date(2026, 11, 2)
        oct1, oct2, oct3 = (datetime.date(2026, 10, d) for d in (1, 2, 3))
        a1 = self.write(oct1, [(RA, 24, "10:00")])
        a2 = self.write(oct2, [(RA, 24, "10:00")])
        self.write(oct3, [(RA, 3, "00:00"), (RB, 10, "12:00")])
        d = oct3
        while d < today:
            d += datetime.timedelta(days=1)
            self.write(d, [(RB, 10, "12:00")])
        self.assertEqual(self.verdict(), (driver.OK, RA, RB))
        removed, kept, problems = self.prune(30, today)
        self.assertEqual((removed, sorted(kept), problems), ([], sorted([a1, a2]), []))
        self.assertEqual(self.verdict(), (driver.OK, RA, RB))

    def test_files_of_revisions_compare_does_not_use_go(self):
        c = self.write(self.days_ago(60), [("c" * 40, 10, "10:00")])
        a = self.write(self.days_ago(45), [(RA, 10, "10:00")])
        b_old = self.write(self.days_ago(35), [(RB, 10, "10:00")])
        self.write(self.days_ago(1), [(RB, 10, "10:00")])
        before = self.verdict()
        self.assertEqual(before[1:], (RA, RB))
        removed, kept, _ = self.prune()
        # C is neither baseline nor candidate; A (baseline) and B (candidate) stay.
        self.assertEqual((removed, sorted(kept)), ([c], sorted([a, b_old])))
        self.assertFalse(Path(self.dir, c).exists())
        self.assertEqual(self.verdict(), before)

    def test_a_revision_below_min_samples_is_not_the_baseline_and_goes(self):
        # compare skips a revision without min_samples when it picks the baseline,
        # so the files of one with fewer rows are not what it compares against.
        a = self.write(self.days_ago(50), [(RA, 10, "10:00")])
        thin = self.write(self.days_ago(40), [("c" * 40, 2, "10:00")])
        self.write(self.days_ago(2), [(RB, 10, "10:00")])
        self.assertEqual(self.verdict()[1:], (RA, RB))
        removed, kept, _ = self.prune()
        self.assertEqual((removed, kept), ([thin], [a]))

    def test_missing_directory_is_nothing_to_do(self):
        self.assertEqual(driver.prune_results(os.path.join(self.dir, "none"), 30, self.TODAY, THRESHOLDS),
                         ([], [], []))

    def test_symlink_is_never_followed_or_removed(self):
        target = Path(self.dir, "elsewhere")
        target.write_text(result_line("c" * 40, "2026-01-01T00:00:00Z"))
        link = Path(self.dir, f"load-{self.days_ago(90).strftime('%Y%m%d')}.jsonl")
        try:
            link.symlink_to(target)
        except OSError:
            # Windows without the symlink privilege cannot create the fixture; the
            # Linux CI run (the harness platform) exercises it.
            self.skipTest("symlinks need a privilege this account does not hold")
        removed, _, problems = self.prune()
        self.assertEqual(removed, [])
        self.assertTrue(link.is_symlink() and target.exists())
        self.assertTrue(any("not a regular file" in p for p in problems))

    def test_command_skips_while_the_kill_switch_is_engaged(self):
        old = self.write(self.days_ago(50), [("c" * 40, 10, "10:00")])
        self.write(self.days_ago(45), [(RA, 10, "10:00")])
        self.write(self.days_ago(2), [(RB, 10, "10:00")])
        kill = os.path.join(self.dir, "KILL")
        settings = {"kill_switch": kill, "results_dir": self.dir, "thresholds": THRESHOLDS}
        KillSwitch(kill).engage("op", "freeze")
        out = io.StringIO()
        self.assertEqual(driver.prune_command(settings, 30, out, today=self.TODAY), 0)
        self.assertIn("results not pruned: kill switch engaged", out.getvalue())
        self.assertTrue(Path(self.dir, old).exists())
        KillSwitch(kill).release()
        out = io.StringIO()
        self.assertEqual(driver.prune_command(settings, 30, out, today=self.TODAY), 0)
        self.assertFalse(Path(self.dir, old).exists())
        self.assertIn("pruned 1 results file(s)", out.getvalue())

    def test_keep_days_is_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpath = os.path.join(tmp, "cell.json")
            Path(cpath).write_text(json.dumps(composition(tmp)))
            for bad in ("0", "4000"):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    rc = driver.main(["--composition", cpath, "prune-results", "--keep-days", bad],
                                     out=io.StringIO())
                self.assertEqual(rc, 2)
                self.assertIn("--keep-days", err.getvalue())


class DeployMarkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = Path(self.tmp, "state")
        self.cfg = os.path.join(self.tmp, "testcell.json")
        Path(self.cfg).write_text(json.dumps({
            "cell": "lab", "repo": "acme-corp/product", "required_contexts": ["Post-merge build check"],
            "prometheus_url": "http://127.0.0.1:9", "state_dir": str(self.state), "mode": "measure"}))

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = testcell.main(["--config", self.cfg, *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_begin_and_end(self):
        rc, out, _ = self.cli("deploy", "begin", "--revision", RA, "--by", "deploy-agent")
        self.assertEqual(rc, 0)
        data = DeployMarker(self.state / "DEPLOYING").probe()
        self.assertEqual((data["revision"], data["by"]), (RA, "deploy-agent"))
        self.assertLess(abs(driver._epoch(data["since"]) - time.time()), 60)
        rc, out, _ = self.cli("deploy", "end")
        self.assertEqual(rc, 0)
        self.assertIn("deploy marker removed", out)
        self.assertIsNone(DeployMarker(self.state / "DEPLOYING").probe())
        rc, out, _ = self.cli("deploy", "end")
        self.assertEqual(rc, 0)
        self.assertIn("no deploy marker was set", out)

    def test_begin_needs_a_full_revision(self):
        rc, _, err = self.cli("deploy", "begin", "--revision", "abc1234", "--by", "x")
        self.assertEqual(rc, 2)
        self.assertIn("full 40-character", err)
        self.assertIsNone(DeployMarker(self.state / "DEPLOYING").probe())

    def test_generation_counts_every_begin_and_end_never_resets_it(self):
        state = DeployState(self.state / "state.json")
        for want in (1, 2):
            self.cli("deploy", "begin", "--revision", RA, "--by", "deploy-agent")
            self.assertEqual(state.load()["deploy_generation"], want)
            self.assertEqual(DeployMarker(self.state / "DEPLOYING").probe()["generation"], want)
            self.cli("deploy", "end")
            self.assertEqual(state.load()["deploy_generation"], want)

    def test_fifo_marker_is_present_and_never_blocks(self):
        if not hasattr(os, "mkfifo"):
            # Windows has no FIFOs in the file system; the Linux CI run covers it.
            self.skipTest("os.mkfifo is not available on this platform")
        self.state.mkdir()
        os.mkfifo(self.state / "DEPLOYING")
        # probe() runs in a daemon thread: if a regression makes it block on the FIFO,
        # this test fails after 5 s instead of hanging the suite (the thread is left
        # behind and dies with the process).
        result = {}

        def probe():
            result["value"] = DeployMarker(self.state / "DEPLOYING").probe()

        worker = threading.Thread(target=probe, daemon=True)
        worker.start()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive(), "DeployMarker.probe() blocked on a FIFO marker")
        self.assertEqual(result.get("value"), {})

    def test_symlinked_marker_is_present_and_not_followed(self):
        self.state.mkdir()
        target = Path(self.tmp, "elsewhere.json")
        target.write_text(json.dumps({"revision": RA, "by": "x", "since": stamp(10)}))
        try:
            (self.state / "DEPLOYING").symlink_to(target)
        except OSError:
            # Windows without the symlink privilege cannot create the fixture; the
            # Linux CI run covers it.
            self.skipTest("symlinks need a privilege this account does not hold")
        self.assertEqual(DeployMarker(self.state / "DEPLOYING").probe(), {})

    def test_oversized_marker_is_present_but_unreadable(self):
        self.state.mkdir()
        (self.state / "DEPLOYING").write_text(json.dumps({"by": "x" * 5000}))
        self.assertEqual(DeployMarker(self.state / "DEPLOYING").probe(), {})

    def test_unreadable_marker_is_still_present(self):
        self.state.mkdir()
        (self.state / "DEPLOYING").write_text("[1, 2]")
        self.assertEqual(DeployMarker(self.state / "DEPLOYING").probe(), {})


if __name__ == "__main__":
    unittest.main()
