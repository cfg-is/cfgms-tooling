#!/usr/bin/env python3
"""Tests for `testcell deploy running set|show` (the convergence guard on the running
revision) and `testcell deploy stewards` (the real-steward check, cfgms-tooling#53).
Run: python3 testcell/tests/deploy_test.py"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS.parent))
sys.path.insert(1, str(_TESTS))

import testcell  # noqa: E402
from alerts import AlertSink  # noqa: E402
from cell_test import BASE  # noqa: E402  (a valid example composition)
from cellstate import DeployState  # noqa: E402
from queries import load_catalog  # noqa: E402
from queries_test import PromServer  # noqa: E402  (a real HTTP server with canned answers)

REV = "0123456789abcdef0123456789abcdef01234567"
OLD = "fedcba9876543210fedcba9876543210fedcba98"
A, B, C = "steward-101-aaa", "steward-102-bbb", "steward-103-ccc"
UNDECLARED = "steward-999-zzz"
NOW = datetime.now(timezone.utc)


def iso(age_s):
    return (NOW - timedelta(seconds=age_s)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


def entry(sid, connection="connected", status="active", age=5, host="vhost-1"):
    return {"key": f"{host}#{sid}", "success": True,
            "payload": {"success": True, "data": {
                "id": sid, "status": status, "connection_state": connection,
                "last_seen": iso(age) if age is not None else "0001-01-01T00:00:00Z",
                "version": "v0.0.0", "active_sessions": 1 if connection == "connected" else 0}}}


class Base(unittest.TestCase):
    MODE = "measure"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.d = Path(self.dir.name)
        self.srv = PromServer()
        self.cfg = self.d / "cell.json"
        self.write_config(self.MODE)
        self.state = DeployState(self.d / "state" / "state.json")

    def tearDown(self):
        self.srv.close()
        self.dir.cleanup()

    def write_config(self, mode, prom=None):
        self.cfg.write_text(json.dumps({
            "cell": "t", "repo": "o/r", "required_contexts": ["unit-tests"],
            "prometheus_url": prom or self.srv.url, "state_dir": str(self.d / "state"),
            "mode": mode,
            "query_params": {"job": "j", "window": "5m", "min_stewards": 1,
                             "expected_controllers": 3}}), encoding="utf-8")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = testcell.main(["--config", str(self.cfg), *argv])
        return rc, out.getvalue(), err.getvalue()

    def kill(self):
        rc, _, _ = self.run_cli("kill", "on", "--by", "ops-owner", "--reason", "test")
        self.assertEqual(rc, 0)


class RunningSetTest(Base):
    def converged_query(self, rev=REV):
        q = load_catalog()[testcell.CONVERGED_QUERY]
        return q.render({"job": "j", "window": "5m", "min_stewards": 1,
                         "expected_controllers": 3, "revision": rev})

    def set_running(self, rev=REV):
        return self.run_cli("deploy", "running", "set", "--component", "controller", "--revision", rev)

    def test_converged_revision_is_stamped_with_since(self):
        self.srv.vector(self.converged_query(), 0)
        before = datetime.now(timezone.utc).replace(microsecond=0)
        rc, out, err = self.set_running()
        self.assertEqual(rc, 0, err)
        running = self.state.load()["running"]["controller"]
        self.assertEqual(running["revision"], REV)
        since = datetime.strptime(running["since"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(since, before)
        self.assertIn(REV, out)
        self.assertEqual(len(self.srv.seen), 1)
        self.assertIn(f'revision="{REV}"', self.srv.seen[0]["query"][0],
                      "the gate is evaluated for exactly this revision")
        rc, out, _ = self.run_cli("deploy", "running", "show", "--json")
        self.assertEqual(json.loads(out)["controller"]["revision"], REV)
        rc, out, _ = self.run_cli("deploy", "running", "show")
        self.assertIn(REV, out)
        self.assertIn(running["since"], out)

    def test_one_node_off_the_revision_is_refused_and_state_unchanged(self):
        self.state.set_running("controller", OLD)
        before = self.state.load()
        self.srv.vector(self.converged_query(), 1)  # one node still reports the old revision
        rc, _, err = self.set_running()
        self.assertEqual(rc, 1)
        self.assertEqual(self.state.load(), before, "nothing is stamped")
        self.assertIn("not converged", err)
        self.assertIn("off the revision", err)

    def test_short_count_of_nodes_is_refused(self):
        # 2 of 3 expected nodes report the revision, none reports another: value 1.
        self.srv.vector(self.converged_query(), 1)
        rc, _, err = self.set_running()
        self.assertEqual(rc, 1)
        self.assertEqual(self.state.load()["running"], {})
        self.assertIn("expected_controllers=3", err)

    def test_prometheus_error_is_refused(self):
        # No canned answer: the server answers 400 bad_data.
        rc, _, err = self.set_running()
        self.assertEqual(rc, 1)
        self.assertEqual(self.state.load()["running"], {})
        self.assertIn("Prometheus could not be read", err)

    def test_unreachable_prometheus_is_refused(self):
        self.write_config("measure", prom="http://127.0.0.1:1")
        rc, _, err = self.set_running()
        self.assertEqual(rc, 1)
        self.assertEqual(self.state.load()["running"], {})
        self.assertIn("Prometheus could not be read", err)

    def test_enforce_mode_refuses_the_same_way(self):
        self.write_config("enforce")
        self.srv.vector(self.converged_query(), 2)
        rc, _, _ = self.set_running()
        self.assertEqual(rc, 1)
        self.assertEqual(self.state.load()["running"], {})

    def test_kill_switch_exits_3_without_reading_prometheus(self):
        self.srv.vector(self.converged_query(), 0)
        self.kill()
        rc, _, err = self.set_running()
        self.assertEqual(rc, 3)
        self.assertEqual(self.srv.seen, [])
        self.assertEqual(self.state.load()["running"], {})
        self.assertIn("kill switch", err)

    def test_bad_revision_exits_2(self):
        for bad in (REV[:12], REV.upper(), REV + "0", "g" * 40, "main", REV[:-1] + "\n"):
            with self.subTest(bad=bad):
                rc, _, _ = self.set_running(bad)
                self.assertEqual(rc, 2)
        self.assertEqual(self.srv.seen, [])
        self.assertEqual(self.state.load()["running"], {})

    def test_show_with_nothing_recorded(self):
        rc, out, _ = self.run_cli("deploy", "running", "show")
        self.assertEqual(rc, 0)
        self.assertIn("No running revision recorded.", out)


class FakeController:
    """A controller CLI runner: records each call and answers with a canned result."""

    def __init__(self, stdout="", rc=0, stderr="", exc=None):
        self.stdout, self.rc, self.stderr, self.exc = stdout, rc, stderr, exc
        self.calls = []

    @classmethod
    def entries(cls, *rows, **kw):
        return cls(stdout=json.dumps(list(rows)), **kw)

    def __call__(self, args, **kw):
        self.calls.append((args, kw))
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(args, self.rc, self.stdout, self.stderr)


class StewardsTest(Base):
    def setUp(self):
        super().setUp()
        self.orig_runner = testcell.CLI_RUNNER
        self.comp = self.d / "composition.json"
        self.write_comp([A, B])

    def tearDown(self):
        testcell.CLI_RUNNER = self.orig_runner
        super().tearDown()

    def write_comp(self, real):
        self.comp.write_text(json.dumps(dict(BASE, real_stewards=real)), encoding="utf-8")

    def check(self, controller, *extra):
        testcell.CLI_RUNNER = controller
        rc, out, err = self.run_cli("deploy", "stewards", "--composition", str(self.comp),
                                    "--revision", REV, "--json", *extra)
        return rc, (json.loads(out) if out else None), err

    def check_text(self, controller, *extra):
        testcell.CLI_RUNNER = controller
        return self.run_cli("deploy", "stewards", "--composition", str(self.comp),
                            "--revision", REV, *extra)

    def down(self, report):
        return {d["steward_id"]: d for d in report["down"]}

    def test_all_connected_passes_with_one_fenced_call(self):
        ctl = FakeController.entries(entry(A), entry(B))
        rc, rep, _ = self.check(ctl)
        self.assertEqual(rc, 0)
        self.assertTrue(rep["passed"])
        self.assertEqual(rep["down"], [])
        self.assertEqual(len(ctl.calls), 1)
        self.assertEqual(ctl.calls[0][0], ["cfg", "--authenticator", "load-admin",
                                           "steward", "status", f"id:{A},{B}", "--json"])
        rc, out, _ = self.check_text(FakeController.entries(entry(A), entry(B)))
        self.assertTrue(out.startswith("PASS"))
        self.assertNotIn("%", out)

    def test_child_gets_no_authenticator_from_the_environment(self):
        ctl = FakeController.entries(entry(A), entry(B))
        os.environ["CFGMS_AUTHENTICATOR"] = "someone-else"
        try:
            self.check(ctl)
        finally:
            del os.environ["CFGMS_AUTHENTICATOR"]
        kw = ctl.calls[0][1]
        self.assertNotIn("CFGMS_AUTHENTICATOR", {k.upper() for k in kw["env"]})
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)
        self.assertIn("timeout", kw)

    def test_one_down_is_named_with_heartbeat_age_and_state(self):
        ctl = FakeController.entries(entry(A), entry(B, connection="disconnected", status="lost", age=600))
        rc, rep, _ = self.check(ctl)
        self.assertEqual(rc, 0, "measure never blocks")
        self.assertFalse(rep["passed"])
        self.assertEqual(list(self.down(rep)), [B])
        d = self.down(rep)[B]
        self.assertEqual((d["status"], d["connection_state"], d["reason"]), ("lost", "disconnected", "not connected"))
        self.assertGreaterEqual(d["heartbeat_age_s"], 600)
        rc, out, _ = self.check_text(FakeController.entries(
            entry(A), entry(B, connection="disconnected", status="lost", age=600)))
        down_lines = [ln for ln in out.splitlines() if ln.startswith("DOWN")]
        self.assertEqual(len(down_lines), 1)
        self.assertIn(B, down_lines[0])
        self.assertIn("status=lost", down_lines[0])
        self.assertIn("last heartbeat 6", down_lines[0])
        self.assertNotIn(A, "\n".join(down_lines))
        self.assertNotIn("%", out)

    def test_active_steward_on_another_node_with_a_fresh_heartbeat_is_connected(self):
        # The answering node has no session with B (per-node registry), but its last
        # heartbeat is recent and its status is active.
        ctl = FakeController.entries(entry(A), entry(B, connection="disconnected", age=40))
        rc, rep, _ = self.check(ctl)
        self.assertTrue(rep["passed"])
        stale = FakeController.entries(entry(A), entry(B, connection="disconnected", age=400))
        rc, rep, _ = self.check(stale)
        self.assertEqual(list(self.down(rep)), [B])
        rc, rep, _ = self.check(FakeController.entries(entry(A), entry(B, connection="disconnected", age=40)),
                                "--max-heartbeat-age", "30")
        self.assertEqual(list(self.down(rep)), [B], "the age bound is the flag's")

    def test_never_seen_steward_is_down(self):
        ctl = FakeController.entries(entry(A), entry(B, connection="disconnected", status="registered", age=None))
        rc, rep, _ = self.check(ctl)
        self.assertIsNone(self.down(rep)[B]["heartbeat_age_s"])
        rc, out, _ = self.check_text(FakeController.entries(
            entry(A), entry(B, connection="disconnected", status="registered", age=None)))
        self.assertIn("no heartbeat recorded", out)

    def test_steward_unknown_to_the_controller_is_down(self):
        rc, rep, _ = self.check(FakeController.entries(entry(A)))
        self.assertFalse(rep["passed"])
        self.assertEqual(list(self.down(rep)), [B])
        self.assertIn("unknown to the controller", self.down(rep)[B]["reason"])

    def test_matched_no_stewards_means_every_declared_steward_is_unknown(self):
        ctl = FakeController(rc=1, stderr=f'Error: selector "id:{A},{B}" matched no stewards\n')
        rc, rep, _ = self.check(ctl)
        self.assertEqual(sorted(self.down(rep)), [A, B])
        self.assertTrue(all("unknown" in d["reason"] for d in rep["down"]))

    def test_controller_unreachable_fails_closed(self):
        ctl = FakeController(rc=1, stderr="Error: failed to create API client: dial tcp: connection refused")
        rc, rep, _ = self.check(ctl)
        self.assertFalse(rep["passed"])
        self.assertIn("connection refused", rep["error"])
        self.assertEqual(sorted(self.down(rep)), [A, B])
        self.assertTrue(all(d["reason"].startswith("state cannot be read") for d in rep["down"]))
        rc, out, _ = self.check_text(FakeController(rc=1, stderr="Error: connection refused"))
        self.assertNotIn("PASS", out)
        self.assertNotIn("all up", out.lower())

    def test_controller_timeout_fails_closed(self):
        ctl = FakeController(exc=subprocess.TimeoutExpired(["cfg"], 180))
        rc, rep, _ = self.check(ctl)
        self.assertFalse(rep["passed"])
        self.assertIn("timed out", rep["error"])
        self.assertEqual(sorted(self.down(rep)), [A, B])

    def test_controller_cli_missing_fails_closed(self):
        rc, rep, _ = self.check(FakeController(exc=FileNotFoundError("cfg")))
        self.assertFalse(rep["passed"])
        self.assertIn("could not be run", rep["error"])

    def test_malformed_or_empty_output_fails_closed(self):
        for stdout in ("{not json", "", "[]", "{}", '"x"', "[1, 2]", "null"):
            with self.subTest(stdout=stdout):
                rc, rep, _ = self.check(FakeController(stdout=stdout))
                self.assertFalse(rep["passed"])
                self.assertIsNotNone(rep["error"])
                self.assertEqual(sorted(self.down(rep)), [A, B])

    def test_entry_without_steward_data_is_unreadable(self):
        broken = {"key": f"vhost-1#{B}", "success": True, "payload": {"data": {"status": "active"}}}
        rc, rep, _ = self.check(FakeController.entries(entry(A), broken))
        self.assertTrue(self.down(rep)[B]["reason"].startswith("state cannot be read"))

    def test_partial_failure_names_the_steward_and_fails_on_the_exit_code(self):
        failed = {"key": f"vhost-2#{B}", "success": False, "error": f"steward {B} not found"}
        ctl = FakeController.entries(entry(A), failed, rc=1, stderr="Error: one or more steward actions failed")
        rc, rep, _ = self.check(ctl)
        self.assertFalse(rep["passed"])
        self.assertEqual(list(self.down(rep)), [B])
        self.assertIn("not found", self.down(rep)[B]["reason"])
        self.assertIn("exited 1", rep["error"])

    def test_nonzero_exit_fails_even_when_every_row_reads_connected(self):
        rc, rep, _ = self.check(FakeController.entries(entry(A), entry(B), rc=1, stderr="Error: x"))
        self.assertFalse(rep["passed"])
        self.assertEqual(rep["down"], [])
        self.assertIn("exited 1", rep["error"])
        rc, out, _ = self.check_text(FakeController.entries(entry(A), entry(B), rc=1, stderr="Error: x"))
        self.assertTrue(out.startswith("FAIL"))

    def test_listed_twice_with_different_states_is_ambiguous(self):
        ctl = FakeController.entries(entry(A), entry(B, host="vhost-1"),
                                     entry(B, connection="disconnected", status="lost", age=900, host="vhost-2"))
        rc, rep, _ = self.check(ctl)
        self.assertEqual(list(self.down(rep)), [B])
        self.assertTrue(self.down(rep)[B]["ambiguous"])
        self.assertIn("listed 2 times", self.down(rep)[B]["reason"])

    def test_listed_twice_with_the_same_state_is_not_ambiguous(self):
        rc, rep, _ = self.check(FakeController.entries(entry(A), entry(B), entry(B, age=7)))
        self.assertTrue(rep["passed"])

    def test_undeclared_row_is_ignored_and_never_named(self):
        ctl = FakeController.entries(entry(A), entry(UNDECLARED, connection="disconnected", status="lost"),
                                     entry(B), rc=1, stderr=f"Error: {UNDECLARED}: denied")
        testcell.CLI_RUNNER = ctl
        rc, out, err = self.run_cli("deploy", "stewards", "--composition", str(self.comp),
                                    "--revision", REV, "--alert")
        self.assertNotIn(UNDECLARED, out + err)
        rc, rep, _ = self.check(FakeController.entries(entry(A), entry(UNDECLARED, connection="disconnected"),
                                                       entry(B)))
        self.assertTrue(rep["passed"])
        self.assertNotIn(UNDECLARED, json.dumps(rep))
        for a in AlertSink(self.d / "state" / "alerts.jsonl").alerts():
            self.assertNotIn(UNDECLARED, json.dumps(a.to_dict()))

    def test_kill_switch_exits_3_without_a_controller_call(self):
        self.kill()
        ctl = FakeController.entries(entry(A), entry(B))
        rc, _, err = self.check(ctl)
        self.assertEqual(rc, 3)
        self.assertEqual(ctl.calls, [])
        self.assertIn("kill switch", err)

    def test_measure_never_blocks_enforce_blocks(self):
        down = FakeController.entries(entry(A), entry(B, connection="disconnected", status="lost", age=600))
        rc, rep, _ = self.check(down)
        self.assertEqual((rc, rep["blocking"]), (0, False))
        self.write_config("enforce")
        rc, rep, _ = self.check(FakeController.entries(entry(A), entry(B, connection="disconnected",
                                                                       status="lost", age=600)))
        self.assertEqual((rc, rep["blocking"]), (1, True))
        rc, out, _ = self.check_text(FakeController(rc=1, stderr="Error: connection refused"))
        self.assertEqual(rc, 1)
        self.assertTrue(out.startswith("BLOCK"))
        rc, rep, _ = self.check(FakeController.entries(entry(A), entry(B)))
        self.assertEqual(rc, 0, "enforce passes when every real steward is back")

    def test_alert_names_the_stewards_and_the_revision(self):
        ctl = FakeController.entries(entry(A, connection="disconnected", status="lost", age=600))
        self.check(ctl, "--alert")
        alerts = AlertSink(self.d / "state" / "alerts.jsonl").alerts()
        self.assertEqual(len(alerts), 1)
        a = alerts[0]
        self.assertEqual(a.severity, "warning", "measure caps at warning")
        self.assertEqual(a.revisions, [REV])
        self.assertIn(A, a.title)
        self.assertIn(B, a.title)
        self.assertEqual(sorted(d["steward_id"] for d in a.evidence["down"]), [A, B])
        self.assertEqual(a.evidence["revision"], REV)
        self.assertEqual(a.source, "check:deploy.real_stewards")
        self.assertNotIn("%", a.title)

    def test_enforce_alert_may_page(self):
        self.write_config("enforce")
        self.check(FakeController(rc=1, stderr="Error: connection refused"), "--alert")
        a = AlertSink(self.d / "state" / "alerts.jsonl").alerts()[0]
        self.assertEqual(a.severity, "page")
        self.assertIn(A, a.title)

    def test_no_alert_when_every_steward_is_back(self):
        self.check(FakeController.entries(entry(A), entry(B)), "--alert")
        self.assertEqual(AlertSink(self.d / "state" / "alerts.jsonl").alerts(), [])

    def test_revision_defaults_to_the_running_controller_revision(self):
        self.state.set_running("controller", OLD)
        testcell.CLI_RUNNER = FakeController.entries(entry(A))
        rc, out, _ = self.run_cli("deploy", "stewards", "--composition", str(self.comp), "--json", "--alert")
        self.assertEqual(json.loads(out)["revision"], OLD)
        self.assertEqual(AlertSink(self.d / "state" / "alerts.jsonl").alerts()[0].revisions, [OLD])

    def test_no_real_stewards_declared_passes_without_a_call(self):
        self.write_comp([])
        ctl = FakeController()
        rc, rep, _ = self.check(ctl)
        self.assertEqual(rc, 0)
        self.assertTrue(rep["passed"])
        self.assertEqual(ctl.calls, [])
        rc, out, _ = self.check_text(ctl)
        self.assertIn("no real stewards are declared", out)

    def test_usage_errors_exit_2(self):
        testcell.CLI_RUNNER = FakeController.entries(entry(A), entry(B))
        rc, _, _ = self.run_cli("deploy", "stewards", "--composition", str(self.comp), "--revision", "abc")
        self.assertEqual(rc, 2)
        rc, _, _ = self.run_cli("deploy", "stewards", "--composition", str(self.d / "missing.json"))
        self.assertEqual(rc, 2)
        self.comp.write_text(json.dumps(dict(BASE, real_stewards=[A], controller_cli=[])), encoding="utf-8")
        rc, _, err = self.run_cli("deploy", "stewards", "--composition", str(self.comp))
        self.assertEqual(rc, 2)
        self.assertIn("controller_cli", err)
        self.comp.write_text(json.dumps(dict(BASE, real_stewards=["steward-a,steward-b"])), encoding="utf-8")
        rc, _, _ = self.run_cli("deploy", "stewards", "--composition", str(self.comp))
        self.assertEqual(rc, 2, "an ID that would widen the selector is refused at load")


if __name__ == "__main__":
    unittest.main()
