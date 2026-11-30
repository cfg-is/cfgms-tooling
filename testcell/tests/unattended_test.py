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


def result_line(rev, ts):
    return json.dumps({"revision": rev, "scenario": "api_reads", "step": "steward_list",
                       "ok": True, "ms": 5, "detail": "", "ts": ts}) + "\n"


class PruneResultsTests(unittest.TestCase):
    TODAY = datetime.date(2026, 11, 30)

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, day, *revs):
        name = f"load-{day.strftime('%Y%m%d')}.jsonl"
        with open(os.path.join(self.dir, name), "w") as f:
            for rev in revs:
                f.write(result_line(rev, day.strftime("%Y-%m-%dT12:00:00Z")))
        return name

    def days_ago(self, n):
        return self.TODAY - datetime.timedelta(days=n)

    def test_removes_old_files_and_keeps_the_window(self):
        old = self.write(self.days_ago(40), RA)
        older = self.write(self.days_ago(41), RA)
        edge = self.write(self.days_ago(30), RB)
        new = self.write(self.days_ago(1), RB)
        Path(self.dir, "notes.txt").write_text("not a results file")
        # RA is the second newest revision and has no row in the window: its files
        # are compare's default baseline and stay.
        removed, kept, problems = driver.prune_results(self.dir, 30, self.TODAY)
        self.assertEqual((removed, sorted(kept), problems), ([], sorted([old, older]), []))
        self.assertTrue(Path(self.dir, edge).exists() and Path(self.dir, new).exists())

    def test_files_of_older_revisions_go(self):
        a = self.write(self.days_ago(50), "c" * 40)
        b = self.write(self.days_ago(45), RA)
        self.write(self.days_ago(2), RB)
        removed, kept, _ = driver.prune_results(self.dir, 30, self.TODAY)
        self.assertEqual((removed, kept), ([a], [b]))
        self.assertFalse(Path(self.dir, a).exists())

    def test_old_rows_of_revisions_inside_the_window_go(self):
        a = self.write(self.days_ago(60), RA)
        b = self.write(self.days_ago(40), RB)
        self.write(self.days_ago(3), RA, RB)
        removed, kept, _ = driver.prune_results(self.dir, 30, self.TODAY)
        self.assertEqual((sorted(removed), kept), (sorted([a, b]), []))

    def test_missing_directory_is_nothing_to_do(self):
        self.assertEqual(driver.prune_results(os.path.join(self.dir, "none"), 30, self.TODAY), ([], [], []))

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
        removed, _, problems = driver.prune_results(self.dir, 30, self.TODAY)
        self.assertEqual(removed, [])
        self.assertTrue(link.is_symlink() and target.exists())
        self.assertTrue(any("not a regular file" in p for p in problems))

    def test_command_skips_while_the_kill_switch_is_engaged(self):
        old = self.write(self.days_ago(50), "c" * 40)
        self.write(self.days_ago(45), RA)
        self.write(self.days_ago(2), RB)
        kill = os.path.join(self.dir, "KILL")
        settings = {"kill_switch": kill, "results_dir": self.dir}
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

    def test_unreadable_marker_is_still_present(self):
        self.state.mkdir()
        (self.state / "DEPLOYING").write_text("[1, 2]")
        self.assertEqual(DeployMarker(self.state / "DEPLOYING").probe(), {})


if __name__ == "__main__":
    unittest.main()
