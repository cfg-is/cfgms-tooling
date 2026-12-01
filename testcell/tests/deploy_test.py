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
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_TESTS.parent))
sys.path.insert(1, str(_TESTS))

import testcell  # noqa: E402  (first: it puts load/ on the path)
import realstewards  # noqa: E402
from alerts import AlertSink  # noqa: E402
from cell_test import BASE  # noqa: E402  (a valid example composition)
from cellstate import DeployState, KillSwitch  # noqa: E402
from queries import load_catalog  # noqa: E402
from queries_test import PromServer  # noqa: E402  (a real HTTP server with canned answers)

REV = "0123456789abcdef0123456789abcdef01234567"
OLD = "fedcba9876543210fedcba9876543210fedcba98"
A, B, C = "steward-101-aaa", "steward-102-bbb", "steward-103-ccc"
UNDECLARED = "steward-999-zzz"
NOW = datetime.now(timezone.utc)


def iso(age_s):
    # Whole seconds, one second earlier, then a fixed fraction: the stamp is never
    # later than now - age_s, so the age the check computes is never below age_s
    # (strftime drops microseconds, and the fraction alone could add up to 0.9 s).
    t = (datetime.now(timezone.utc) - timedelta(seconds=age_s + 1)).replace(microsecond=0)
    return t.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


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

    def test_no_data_is_refused_and_state_unchanged(self):
        self.state.set_running("controller", OLD)
        before = self.state.load()
        self.srv.vector(self.converged_query())  # a successful answer with no series
        rc, _, err = self.set_running()
        self.assertEqual(rc, 1)
        self.assertEqual(self.state.load(), before)
        self.assertIn("no data", err)

    def test_expected_controllers_below_one_exits_2(self):
        for value in (0, "0", -1, "x", None):
            with self.subTest(value=value):
                cfg = json.loads(self.cfg.read_text(encoding="utf-8"))
                if value is None:
                    del cfg["query_params"]["expected_controllers"]
                else:
                    cfg["query_params"]["expected_controllers"] = value
                self.cfg.write_text(json.dumps(cfg), encoding="utf-8")
                rc, _, err = self.set_running()
                self.assertEqual(rc, 2)
                self.assertIn("expected_controllers", err)
        self.assertEqual(self.srv.seen, [], "nothing is asked of Prometheus")
        self.assertEqual(self.state.load()["running"], {})

    def test_kill_switch_engaged_during_the_convergence_check_stops_the_write(self):
        self.srv.vector(self.converged_query(), 0)
        switch = KillSwitch(self.d / "state" / "KILL")
        real = testcell.Prometheus

        class EngagingProm(real):
            def query_value(self, promql, at=None):
                value = super().query_value(promql, at=at)
                switch.engage("ops-owner", "engaged while Prometheus was read")
                return value
        testcell.Prometheus = EngagingProm
        try:
            rc, _, err = self.set_running()
        finally:
            testcell.Prometheus = real
        self.assertEqual(len(self.srv.seen), 1, "the convergence check ran")
        self.assertEqual(rc, 3)
        self.assertEqual(self.state.load()["running"], {})
        self.assertIn("kill switch", err)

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

    def future(self, seconds, sid=B):
        e = entry(sid)
        t = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        e["payload"]["data"]["last_seen"] = t.strftime("%Y-%m-%dT%H:%M:%SZ")
        return e

    def test_heartbeat_from_the_future_is_down(self):
        year_9999 = entry(B)
        year_9999["payload"]["data"]["last_seen"] = "9999-12-31T23:59:59Z"
        for name, row in (("+1 year", self.future(365 * 86400)), ("year 9999", year_9999),
                          ("just past the tolerance", self.future(realstewards.FUTURE_SKEW_TOLERANCE_S + 15))):
            with self.subTest(name):
                # connection_state is "connected": the future time alone makes it down.
                rc, rep, _ = self.check(FakeController.entries(entry(A), row))
                self.assertFalse(rep["passed"])
                self.assertEqual(list(self.down(rep)), [B])
                self.assertIn("in the future", self.down(rep)[B]["reason"])
                self.assertIsNone(self.down(rep)[B]["heartbeat_age_s"])

    def test_heartbeat_slightly_ahead_is_still_connected(self):
        rc, rep, _ = self.check(FakeController.entries(entry(A), self.future(10)))
        self.assertTrue(rep["passed"])
        # Not connected on this node, active, 10 s ahead: within the tolerance, counts as fresh.
        ahead = self.future(10)
        ahead["payload"]["data"]["connection_state"] = "disconnected"
        rc, rep, _ = self.check(FakeController.entries(entry(A), ahead))
        self.assertTrue(rep["passed"])

    def test_future_check_is_not_a_no_op(self):
        # Active but disconnected on this node with a far-future heartbeat: without the
        # future check its age would clamp to 0 and it would read as fresh.
        far = self.future(365 * 86400)
        far["payload"]["data"]["connection_state"] = "disconnected"
        rc, rep, _ = self.check(FakeController.entries(entry(A), far))
        self.assertEqual(list(self.down(rep)), [B])
        self.assertTrue(self.down(rep)[B]["unreadable"])

    def test_max_heartbeat_age_must_be_finite_and_capped(self):
        testcell.CLI_RUNNER = ctl = FakeController.entries(entry(A), entry(B))
        for bad in ("inf", "nan", "1e12", "3601", "0", "-5"):
            with self.subTest(bad=bad):
                rc, _, err = self.run_cli("deploy", "stewards", "--composition", str(self.comp),
                                          "--max-heartbeat-age", bad)
                self.assertEqual(rc, 2)
                self.assertIn("--max-heartbeat-age", err)
        self.assertEqual(ctl.calls, [])
        rc, _, _ = self.run_cli("deploy", "stewards", "--composition", str(self.comp),
                                "--max-heartbeat-age", "3600")
        self.assertEqual(rc, 0)

    def test_controller_text_is_cleaned_in_the_report_and_absent_from_the_alert(self):
        stderr = ("\x1b[31mError:\x1b[0m tenant root/msp-a/client-1 host vhost-secret-1 "
                  f"{UNDECLARED} \x07bell\x00nul " + "x" * 400)
        ctl = FakeController(rc=1, stderr=stderr)
        testcell.CLI_RUNNER = ctl
        rc, out, err = self.run_cli("deploy", "stewards", "--composition", str(self.comp),
                                    "--revision", REV, "--alert")
        said = [ln for ln in out.splitlines() if ln.startswith("controller said: ")]
        self.assertEqual(len(said), 1)
        detail = said[0][len("controller said: "):]
        self.assertLessEqual(len(detail), realstewards.DETAIL_MAX)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("[31m", out)
        self.assertFalse(any(ord(c) < 32 or 0x7f <= ord(c) <= 0x9f for c in out if c != "\n"))
        self.assertNotIn(UNDECLARED, out)
        alert = AlertSink(self.d / "state" / "alerts.jsonl").alerts()[0]
        blob = json.dumps(alert.to_dict())
        for leaked in ("msp-a", "vhost-secret", "Error", "bell", "xxxx", UNDECLARED):
            self.assertNotIn(leaked, blob)
        self.assertEqual(alert.evidence["error"], "controller status call failed (exit 1)")

    def test_per_entry_error_text_is_absent_from_the_alert(self):
        failed = {"key": f"vhost-secret-2#{B}", "success": False,
                  "error": "API request failed: 500 tenant root/msp-a \x1b[1m"}   # a colour: removed, text kept
        testcell.CLI_RUNNER = FakeController.entries(entry(A), failed, rc=1, stderr="Error: x")
        rc, out, _ = self.run_cli("deploy", "stewards", "--composition", str(self.comp),
                                  "--revision", REV, "--alert")
        self.assertIn("msp-a", out, "the human report keeps the cleaned controller text")
        self.assertNotIn("\x1b", out)
        blob = json.dumps(AlertSink(self.d / "state" / "alerts.jsonl").alerts()[0].to_dict())
        self.assertNotIn("msp-a", blob)
        self.assertNotIn("vhost-secret", blob)
        self.assertIn(B, blob)

    def test_unexpected_status_text_is_not_passed_through(self):
        odd = entry(B, connection="disconnected", status="lost\x1b[2J root/msp-a", age=600)
        rc, rep, _ = self.check(FakeController.entries(entry(A), odd))
        self.assertEqual(self.down(rep)[B]["status"], "unrecognized")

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

    def byte_controller(self, name, stdout=b"", stderr=b"", rc=1):
        """A runner that starts a real child process writing these raw bytes, called
        with the same keyword arguments run_cli passes (so the decoding is real).
        Each controller has its own script file, named by name, so building a
        second one does not overwrite the first."""
        script = self.d / f"emit_{name}.py"
        script.write_text(
            "import sys\n"
            f"sys.stdout.buffer.write(bytes({list(stdout)}))\n"
            f"sys.stderr.buffer.write(bytes({list(stderr)}))\n"
            f"sys.exit({rc})\n", encoding="utf-8")

        def run(args, **kw):
            env = dict(kw.pop("env") or {})
            env.setdefault("SYSTEMROOT", os.environ.get("SYSTEMROOT", ""))   # Windows needs it to start Python
            return subprocess.run([sys.executable, "-I", str(script)], env=env, **kw)
        return run

    def test_raw_8bit_control_byte_from_the_cli_is_withheld_not_a_crash(self):
        raw = b"Error: lost steward-9" + bytes([0x9B]) + b"1 q99-zzz\n"
        for name, ctl in (
                ("stderr", self.byte_controller("stderr", stderr=raw)),
                ("per-entry error in stdout", self.byte_controller(
                    "stdout", stdout=b'[{"key": "h#' + B.encode() + b'", "success": false, "error": "x '
                           + bytes([0x9B]) + b'1 q99-zzz"}]', stderr=b"Error: x\n"))):
            with self.subTest(name):
                testcell.CLI_RUNNER = ctl
                rc, out, err = self.run_cli("deploy", "stewards", "--composition", str(self.comp),
                                            "--revision", REV)
                self.assertEqual(rc, 0, err)      # measure: a clean FAIL report, no traceback
                self.assertNotIn("Traceback", out + err)
                self.assertTrue(out.startswith("FAIL"), out)
                self.assertIn(realstewards.DETAIL_WITHHELD, out)
                self.assertNotIn("99-zzz", out)

    def test_controller_unreachable_fails_closed(self):
        ctl = FakeController(rc=1, stderr="Error: failed to create API client: dial tcp: connection refused")
        rc, rep, _ = self.check(ctl)
        self.assertFalse(rep["passed"])
        self.assertEqual(rep["error"], "controller status call failed (exit 1)")
        self.assertIn("connection refused", rep["detail"])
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
        self.assertEqual(self.down(rep)[B]["reason"],
                         "state cannot be read: the controller reported a failed read")
        self.assertIn("not found", self.down(rep)[B]["detail"])
        self.assertEqual(rep["error"], "controller status call failed (exit 1)")

    def test_nonzero_exit_fails_even_when_every_row_reads_connected(self):
        rc, rep, _ = self.check(FakeController.entries(entry(A), entry(B), rc=1, stderr="Error: x"))
        self.assertFalse(rep["passed"])
        self.assertEqual(rep["down"], [])
        self.assertEqual(rep["error"], "controller status call failed (exit 1)")
        self.assertEqual(rep["detail"], "Error: x", "the cleaned stderr is kept for the human report")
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



class CleanDetailTest(unittest.TestCase):
    def test_an_undeclared_id_split_by_a_control_character_is_redacted_whole(self):
        # (A lone ESC inside an ID withholds the whole text instead; see
        # test_control_sequences_other_than_colours_withhold_the_text.)
        for raw in ("failed for steward-\nzzz-secret",
                    "failed for steward-999\x00-zzz", f"failed for {UNDECLARED}"):
            out = realstewards.clean_detail(raw, {A})
            self.assertNotIn("zzz", out, raw)
            self.assertIn("steward-<undeclared>", out, raw)

    # Characters that end an ID match if they survive, built with chr() so the
    # source holds no invisible characters: Cf, line/paragraph separators,
    # non-ASCII spaces, Mn, Me, Hangul fillers, So, Cn, Co, Cs, Pd, and the ASCII
    # punctuation that is not an ID character.
    SPLITTERS = {
        "U+200B zero-width space": chr(0x200B), "U+2060 word joiner": chr(0x2060),
        "U+FEFF BOM": chr(0xFEFF), "U+202E bidi override": chr(0x202E),
        "U+2028 line separator": chr(0x2028), "U+2029 paragraph separator": chr(0x2029),
        "U+00A0 no-break space": chr(0xA0), "U+3000 ideographic space": chr(0x3000),
        "U+034F combining grapheme joiner": chr(0x034F), "U+FE0F variation selector": chr(0xFE0F),
        "U+E0100 variation selector supplement": chr(0xE0100),
        "U+180B Mongolian variation selector": chr(0x180B), "U+17B4 Khmer vowel": chr(0x17B4),
        "U+0301 combining acute": chr(0x0301), "U+20DD combining circle": chr(0x20DD),
        "U+3164 Hangul filler": chr(0x3164), "U+115F Hangul choseong filler": chr(0x115F),
        "U+FFA0 halfwidth Hangul filler": chr(0xFFA0), "U+2800 braille blank": chr(0x2800),
        "U+FFFC object replacement": chr(0xFFFC), "U+0378 unassigned (Cn)": chr(0x0378),
        "U+E000 private use (Co)": chr(0xE000), "U+D800 lone surrogate (Cs)": chr(0xD800),
        "U+2010 hyphen": chr(0x2010), "U+2011 non-breaking hyphen": chr(0x2011),
        "newline": chr(10), "tab": chr(9), "underscore": "_", "full stop": ".", "plus": "+",
        "slash": "/", "colon": ":", "at sign": "@",
    }

    def test_an_undeclared_id_split_by_any_character_is_redacted_whole(self):
        for name, ch in self.SPLITTERS.items():
            with self.subTest(name):
                out = realstewards.clean_detail(f"failed for steward-9{ch}99-zzz", {A})
                self.assertEqual(out, "failed for steward-<undeclared>")
                out.encode("ascii")   # nothing outside printable ASCII is left

    def test_a_long_declared_id_glued_to_an_undeclared_one_leaks_nothing(self):
        long_id = "steward-" + "a" * 112
        for name, sep in (("no-break space", chr(0xA0)), ("zero-width space", chr(0x200B)),
                          ("line separator", chr(0x2028)), ("newline", chr(10))):
            with self.subTest(name):
                out = realstewards.clean_detail(f"lost {long_id}{sep}steward-999-zzz", {long_id})
                self.assertEqual(out, "lost steward-<undeclared>")
        # Separated by a plain space, the declared ID stays intact.
        self.assertEqual(realstewards.clean_detail(f"lost {long_id} steward-999-zzz", {long_id}),
                         f"lost {long_id} steward-<undeclared>")

    def test_an_id_of_any_length_is_redacted_whole(self):
        glued = "steward-" + "x" * 112 + chr(0x200B) + "steward-999-zzz"
        self.assertEqual(realstewards.clean_detail(glued, set()), "steward-<undeclared>")
        longer = "steward-" + "x" * 150 + "-zzz"
        self.assertEqual(realstewards.clean_detail(f"lost {longer} now", set()),
                         "lost steward-<undeclared> now")

    def test_declared_ids_joined_by_punctuation_stay_and_an_undeclared_one_goes(self):
        text = f'selector "id:{A},{B}" matched no stewards'
        self.assertEqual(realstewards.clean_detail(text, {A, B}), text)
        self.assertEqual(realstewards.clean_detail(f"id:{A},{UNDECLARED},{B}", {A, B}),
                         f"id:{A},steward-<undeclared>")

    def test_lone_surrogate_is_removed_and_the_report_prints(self):
        out = realstewards.clean_detail("bad " + chr(0xD800) + " text", set())
        self.assertEqual(out, "bad text")
        out.encode("utf-8")

    def test_control_sequences_other_than_colours_withhold_the_text(self):
        esc, bel = chr(27), chr(7)
        cases = {
            # an eager CSI parse would take the "s" of "steward-" as its final byte
            "CSI before the prefix": esc + "[steward-999-zzz",
            "CSI with parameters before the prefix": "err " + esc + "[1;steward-999-zzz",
            "OSC with BEL inside the ID": esc + "]0;steward-" + bel + "999-zzz",
            # leaving the sequence's visible part would put a space inside the ID
            "CSI with an intermediate space": "steward-" + esc + "[ m999-zzz",
            "OSC title with a space": "steward-" + esc + "]0;a b" + bel + "999-zzz",
            "unterminated OSC": "steward-" + esc + "]0;a b999-zzz",
            "lone ESC inside the ID": "failed for steward-9" + esc + "99-zzz",
            "cursor movement": "moved " + esc + "[2Aup",
            # U+FFFD: what run_cli decodes a raw non-UTF-8 byte (0x9B) to
            "replacement character": "steward-9" + chr(0xFFFD) + "1 q99-zzz",
            # 8-bit C1 introducers: no ESC at all
            "8-bit CSI with a space": "steward-9" + chr(0x9B) + "1 q99-zzz",
            "8-bit OSC title with a space, ST": "steward-9" + chr(0x9D) + "0;a b" + chr(0x9C) + "99-zzz",
            "lone C1 control (NEL)": "steward-9" + chr(0x85) + "99-zzz",
        }
        for name, raw in cases.items():
            with self.subTest(name):
                out = realstewards.clean_detail(raw, {A})
                self.assertEqual(out, realstewards.DETAIL_WITHHELD)
                self.assertNotIn("999", out)
                self.assertNotIn("zzz", out)
        self.assertLessEqual(len(realstewards.DETAIL_WITHHELD), realstewards.DETAIL_MAX)

    def test_nested_colour_sequences_are_removed_until_none_is_left(self):
        esc = chr(27)
        # Removing the inner ESC[0m completes the outer ESC[m around it.
        out = realstewards.clean_detail("ste" + esc + "[" + esc + "[0mmward-999-zzz", set())
        self.assertEqual(out, "steward-<undeclared>")
        def nested(depth):   # depth SGR sequences, each completed by removing the one inside it
            return "ste" + (esc + "[") * depth + "0m" + "m" * (depth - 1) + "ward-999-zzz"
        deep = nested(realstewards.SGR_PASSES)
        self.assertEqual(realstewards.clean_detail(deep, set()), "steward-<undeclared>")
        # Deeper than SGR_PASSES: an ESC is left, so the text is withheld, never shown half-cleaned.
        too_deep = nested(realstewards.SGR_PASSES + 1)
        self.assertEqual(realstewards.clean_detail(too_deep, set()), realstewards.DETAIL_WITHHELD)

    def test_colour_sequences_are_still_removed(self):
        esc = chr(27)
        self.assertEqual(realstewards.clean_detail(esc + "[1;31mfailed" + esc + "[0m now", set()), "failed now")
        self.assertEqual(realstewards.clean_detail("steward-9" + esc + "[0m99-zzz", set()), "steward-<undeclared>")

    def test_a_declared_id_followed_by_more_id_characters_is_not_kept(self):
        # Pins the unbounded ID pattern: with a 120-character bound the match would
        # stop at the declared ID and "-999-zzz" would stay in the text.
        declared = "steward-" + "b" * 120
        self.assertEqual(realstewards.clean_detail(f"lost {declared}-999-zzz", {declared}),
                         "lost steward-<undeclared>")

    def test_an_id_split_by_a_newline_is_not_left_half_visible(self):
        # Newline is deleted, not turned into a space: a space would leave
        # "steward-" and "999-zzz" as two words and only the first is an ID.
        out = realstewards.clean_detail("steward-" + chr(10) + "999-zzz", set())
        self.assertNotIn("999-zzz", out)
        self.assertEqual(out, "steward-<undeclared>")

    def test_a_megabyte_of_declared_ids_is_cleaned_quickly(self):
        text = "steward-a," * 100_000          # 1 MB in one word, every ID declared
        self.assertEqual(len(text), 1_000_000)
        out = realstewards.clean_detail(text, {"steward-a"})
        self.assertLessEqual(len(out), realstewards.DETAIL_MAX)
        self.assertTrue(out.startswith("steward-a,steward-a,"), out[:40])
        # The scan itself is linear, not only bounded by the input clip. No
        # wall-clock limit (a loaded runner would flake): 16x the input (4 MB
        # against 250 kB) must take under 32x the time. Linear is about 16x; a
        # word re-sliced on every ID (quadratic) is about 256x. Small and large
        # runs alternate, so a burst of load hits both sizes, and the fastest
        # of 7 runs of each counts.
        small_word, large_word = "steward-a," * 25_000, "steward-a," * 400_000

        def timed(word):
            t0 = time.perf_counter()
            self.assertEqual(realstewards._redact_word(word, {"steward-a"}), word)
            return time.perf_counter() - t0
        small = large = float("inf")
        for _ in range(7):
            small = min(small, timed(small_word))
            large = min(large, timed(large_word))
        self.assertLess(large, 32 * small, f"{small:.4f}s for 250 kB, {large:.4f}s for 4 MB")

    def test_input_is_clipped_before_cleaning(self):
        self.assertEqual(realstewards.INPUT_MAX, 64 * 1024)
        # Past the input clip nothing is read: an undeclared ID there cannot change
        # the detail, which is the first DETAIL_MAX characters of the clipped input.
        head = "x" * realstewards.INPUT_MAX
        self.assertEqual(realstewards.clean_detail(head + " steward-999-zzz", set()),
                         "x" * realstewards.DETAIL_MAX)
        # Pins the clip itself: only spaces survive it, so the detail is empty.
        self.assertEqual(realstewards.clean_detail(" " * realstewards.INPUT_MAX + "tail", set()), "")

    def test_a_declared_id_and_plain_text_pass_through(self):
        self.assertEqual(realstewards.clean_detail(f"lost {A} now", {A}), f"lost {A} now")
        # A control character between a declared ID and the next word joins them; the
        # joined token is not declared, so it is redacted (the safe side).
        self.assertEqual(realstewards.clean_detail(f"lost {A}\tnow", {A}), "lost steward-<undeclared>")


class HeartbeatAgeEdgeTest(unittest.TestCase):
    """The max-heartbeat-age bound at its edge, with a fixed clock: iso() above
    stamps 1-2 s older than asked, so the StewardsTest cases stay clear of the edge."""

    NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)

    def at(self, sid, age_s, connection="disconnected"):
        e = entry(sid, connection=connection)
        t = self.NOW - timedelta(seconds=age_s)
        e["payload"]["data"]["last_seen"] = t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        return e

    def check(self, *rows, max_age=realstewards.DEFAULT_MAX_HEARTBEAT_AGE_S):
        comp = dict(BASE, real_stewards=[r["payload"]["data"]["id"] for r in rows])
        return realstewards.check(comp, FakeController.entries(*rows), now=self.NOW, max_age=max_age)

    def test_iso_helper_stamps_one_to_two_seconds_older_than_asked(self):
        before = datetime.now(timezone.utc)
        t = realstewards.parse_time(iso(90))
        age = (before - t).total_seconds()
        self.assertGreaterEqual(age, 90.0)
        self.assertLess(age, 92.5)

    def test_active_disconnected_steward_at_the_default_bound(self):
        cases = ((0, True), (89, True), (90, True), (90.9, True),   # int(age) <= 90
                 (91, False), (300, False))
        for age, connected in cases:
            with self.subTest(age=age):
                rep = self.check(self.at(A, age))
                self.assertEqual(rep["passed"], connected, rep)
                if not connected:
                    [d] = rep["down"]
                    self.assertEqual((d["steward_id"], d["heartbeat_age_s"]), (A, int(age)))

    def test_flag_bound_edge_and_the_cap(self):
        self.assertTrue(self.check(self.at(A, 30), max_age=30)["passed"])
        self.assertFalse(self.check(self.at(A, 31), max_age=30)["passed"])
        cap = realstewards.MAX_HEARTBEAT_AGE_CAP_S
        self.assertTrue(self.check(self.at(A, cap), max_age=cap)["passed"])
        self.assertFalse(self.check(self.at(A, cap + 1), max_age=cap)["passed"])
        with self.assertRaises(ValueError):
            self.check(self.at(A, 1), max_age=cap + 1)

    def test_connected_on_this_node_ignores_the_age(self):
        self.assertTrue(self.check(self.at(A, 5000, connection="connected"))["passed"])

    def test_future_tolerance_edge(self):
        # Literal values, not the constant: widening the tolerance must fail here.
        self.assertEqual(realstewards.FUTURE_SKEW_TOLERANCE_S, 30)
        self.assertTrue(self.check(self.at(A, -30))["passed"])         # exactly at the tolerance
        rep = self.check(self.at(A, -31))
        self.assertFalse(rep["passed"])
        self.assertTrue(rep["down"][0]["unreadable"])
        self.assertIsNone(rep["down"][0]["heartbeat_age_s"])

    def test_heartbeat_ahead_within_the_tolerance_reads_as_age_zero(self):
        # A lost steward is down whatever its age, so its row shows the age the
        # check computed: a heartbeat 30 s or 10 s ahead is "just now" (0), never
        # a negative age.
        for ahead in (30, 10, 1):
            with self.subTest(ahead=ahead):
                row = self.at(A, -ahead)
                row["payload"]["data"]["status"] = "lost"
                [d] = self.check(row)["down"]
                self.assertEqual(d["heartbeat_age_s"], 0)
                self.assertFalse(d.get("unreadable"), d)


class MatchedNoStewardsPastTheClipTest(unittest.TestCase):
    def test_phrase_after_a_long_selector_is_still_a_clean_answer(self):
        ids = [f"steward-{100 + i}-abc" for i in range(20)]
        selector = "id:" + ",".join(ids)
        stderr = f'Error: selector "{selector}"\n  matched no stewards\n'
        self.assertGreater(stderr.index("matched"), realstewards.DETAIL_MAX)
        rep = realstewards.check(dict(BASE, real_stewards=ids), FakeController(rc=1, stderr=stderr))
        self.assertIsNone(rep["error"])
        self.assertEqual(sorted(d["steward_id"] for d in rep["down"]), sorted(ids))
        for d in rep["down"]:
            self.assertIn("unknown to the controller", d["reason"])
            self.assertFalse(d.get("unreadable"), d)

    def test_other_failure_text_past_the_clip_stays_a_failure(self):
        ids = [f"steward-{100 + i}-abc" for i in range(20)]
        stderr = f'Error: selector "id:{",".join(ids)}" failed: connection refused\n'
        rep = realstewards.check(dict(BASE, real_stewards=ids), FakeController(rc=1, stderr=stderr))
        self.assertIn("controller status call failed", rep["error"])
        self.assertTrue(all(d["unreadable"] for d in rep["down"]))
        self.assertLessEqual(len(rep["detail"]), realstewards.DETAIL_MAX)


if __name__ == "__main__":
    unittest.main()
