#!/usr/bin/env python3
"""
Tests: orc ends a live epic run cleanly (`po-act.sh stop-run`,
scripts/fsm/stop_request.py, epic.py stop_requested).

  * a run that waits for its slice pull request: a stop request ends it as
    FAILED(stopped_by_orc). The reason is recorded once as a note with an
    `error` text, the project item is set Blocked after In Progress, and the
    lease is released;
  * a run whose owner turn is still running ends the same way, without
    waiting for the turn;
  * stop_request.py's own checks: the reason rule, the request file, and a
    request file that is not a plain readable request.

The po-act.sh side (refusals, the wait) is in po_act_stop_run.test.sh.
Same harness as test-fsm-epic.py (fsm_epiclib.py).

Run: python3 .claude/tooling/scripts/tests/test-fsm-stop-request.py
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_testlib import FSM  # noqa: E402
from fsm_epiclib import EpicCase, ITEM, submit, write  # noqa: E402

import stop_request  # noqa: E402

STOP = FSM / "stop_request.py"
REASON = "Slice PR 6883 conflicts with develop and the founder holds it, so the run cannot move."


class StopCase(EpicCase):
    def launch_with_lease(self):
        self.launch("run", "epic", "900", "--item-id", ITEM, "--canon-dir", str(self.canon),
                    "--memory-dir", str(self.memory), "--lease-key", "epic-900", "--lease-handoff")

    def request(self, reason=REASON):
        p = subprocess.run([sys.executable, str(STOP), "request", "--run-id", self.run_dir.name,
                            "--run-dir", str(self.run_dir), "--reason", reason],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout.strip()),
                         (0, f"FSM_STOP_QUEUED:{self.run_dir.name}"), p.stderr)

    def assert_stopped(self, rc, out):
        self.assertEqual(rc, 1, out)
        last = self.recs("transition")[-1]
        self.assertEqual((last["to"], last["reason"]), ("FAILED", "stopped_by_orc"), self.debug())
        notes = [r for r in self.recs("note") if "stopped_by_orc" in r]
        self.assertEqual(len(notes), 1, notes)
        self.assertEqual(notes[0]["stopped_by_orc"], REASON)
        self.assertEqual(notes[0]["error"], f"orc ended the run: {REASON}")
        self.assertEqual(self.board_writes(), ["In Progress", "Blocked"])
        self.assertIn(["lease-release", "epic-900"],
                      [r["argv"] for r in self.f.records("pipeline-helper")])
        self.assertEqual([r["state"] for r in self.recs("terminal_done")], ["FAILED"])
        # the owner container is removed
        self.assertIn(["rm", "-f", "cfg-owner-900"],
                      [r["argv"][:3] for r in self.f.records("docker")])


class TestStopALiveRun(StopCase):
    def test_a_waiting_run_ends_failed_stopped_by_orc(self):
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)]]})
        self.launch_with_lease()
        self.wait_pr(1)
        # the owner's turn has ended; the run waits for the pull request
        self.wait_for("the turn to end",
                      lambda: len(self.recs("owner_turn_end")) == len(self.recs("owner_turn_start")) >= 1)
        self.request()
        self.assert_stopped(*self.finish())

    def test_a_running_turn_does_not_hold_the_stop(self):
        self.f.plan({"owner": [[{"op": "sleep", "secs": 600}]]})
        self.launch_with_lease()
        self.wait_for("the first turn to start", lambda: len(self.recs("owner_turn_start")) == 1)
        t0 = time.time()
        self.request()
        rc, out = self.finish(timeout=120)
        self.assertLess(time.time() - t0, 100, "the stop waited for the turn")
        self.assert_stopped(rc, out)


class TestSupervisorAge(unittest.TestCase):
    """supports_stop: stop_request.py next to supervisor.py, older than the
    process. This test process stands in for the supervisor."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)], check=False))
        self.script = self.tmp / "scripts" / "fsm" / "supervisor.py"
        self.script.parent.mkdir(parents=True)
        self.script.write_text("")

    def test_no_stop_request_py_is_too_old(self):
        self.assertFalse(stop_request.supports_stop(os.getpid(), self.script))

    def test_a_stop_request_py_newer_than_the_process_is_too_old(self):
        sib = self.script.parent / "stop_request.py"
        sib.write_text("")
        os.utime(sib, (time.time() + 60, time.time() + 60))
        self.assertFalse(stop_request.supports_stop(os.getpid(), self.script))
        os.utime(sib, (time.time() - 10 ** 6, time.time() - 10 ** 6))
        self.assertTrue(stop_request.supports_stop(os.getpid(), self.script))

    def test_no_lock_or_a_free_lock_is_refused(self):
        with self.assertRaises(stop_request.Refused) as cm:
            stop_request.lock_holder(self.tmp, "epic-900-x")
        self.assertEqual(str(cm.exception), "no_lock")
        (self.tmp / "lock").write_text(f"{os.getpid()}\n")
        with self.assertRaises(stop_request.Refused) as cm:
            stop_request.lock_holder(self.tmp, "epic-900-x")
        self.assertEqual(str(cm.exception), "not_running")


class TestRequestFile(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)], check=False))
        self.run_dir = self.tmp / "epic-900-x"
        self.run_dir.mkdir()
        # the live supervisor that holds the run lock, with stop support
        # (found and checked from /proc: po_act_stop_run.test.sh)
        for name, value in (("lock_holder", (1, Path("/x/scripts/fsm/supervisor.py"), 1)),
                            ("supports_stop", True)):
            patcher = mock.patch.object(stop_request, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def cli(self, *args):
        fields = dict(run_id="epic-900-x", run_dir=str(self.run_dir), reason="", reason_file="")
        fields.update(dict(args))
        out = io.StringIO()
        rc = stop_request.cmd_request(stop_request.argparse.Namespace(**fields), out=out, err=io.StringIO())
        return rc, out.getvalue().strip()

    def test_reason_rule(self):
        for reason, why in [("", "reason_needs_one_of_reason_or_reason_file"),
                            ("too short", "reason_too_short"),
                            ("a" * 30, "reason_too_few_words"),
                            ("word " * 500, "reason_too_long"),
                            ("three words here but a \x07 bell", "reason_has_control_characters")]:
            with self.subTest(why=why):
                self.assertEqual(self.cli(("reason", reason)), (3, f"FSM_STOP_REFUSED:epic-900-x:{why}"))
                self.assertIsNone(stop_request.read_request(self.run_dir))

    def test_a_request_is_written_whole_and_read_as_one_line(self):
        self.assertEqual(self.cli(("reason", "  " + REASON.replace(" ", "\n  "))),
                         (0, "FSM_STOP_QUEUED:epic-900-x"))
        self.assertEqual(stop_request.read_request(self.run_dir), REASON)
        self.assertEqual(sorted(p.name for p in self.run_dir.iterdir()), ["stop-request.json"])
        # a second request replaces the first; the run reads the newest
        self.assertEqual(self.cli(("reason", REASON + " Second request.")), (0, "FSM_STOP_QUEUED:epic-900-x"))
        self.assertEqual(stop_request.read_request(self.run_dir), REASON + " Second request.")

    def test_a_reason_file(self):
        f = self.tmp / "reason.md"
        f.write_text(REASON + "\n")
        self.assertEqual(self.cli(("reason_file", str(f))), (0, "FSM_STOP_QUEUED:epic-900-x"))
        self.assertEqual(stop_request.read_request(self.run_dir), REASON)
        link = self.tmp / "link.md"
        link.symlink_to(f)
        self.assertEqual(self.cli(("reason_file", str(link))),
                         (3, "FSM_STOP_REFUSED:epic-900-x:reason_file_unreadable"))

    def test_the_run_dir_must_be_the_runs_own(self):
        other = self.tmp / "epic-901-y"
        other.mkdir()
        out = io.StringIO()
        rc = stop_request.cmd_request(
            stop_request.argparse.Namespace(run_id="epic-900-x", run_dir=str(other), reason=REASON,
                                            reason_file=""), out=out, err=io.StringIO())
        self.assertEqual((rc, out.getvalue().strip()), (3, "FSM_STOP_REFUSED:epic-900-x:run_dir_mismatch"))
        self.assertIsNone(stop_request.read_request(other))

    def test_a_file_that_is_not_a_request_still_stops_the_run(self):
        p = self.run_dir / stop_request.REQUEST_NAME
        self.assertIsNone(stop_request.read_request(self.run_dir))
        for data in (b"not json", b'{"reason": "short"}', b"{}", b"x" * 20000):
            with self.subTest(data=data[:20]):
                p.write_bytes(data)
                self.assertEqual(stop_request.read_request(self.run_dir), stop_request.UNREADABLE)
        p.unlink()
        target = self.tmp / "elsewhere.json"
        target.write_text(json.dumps({"reason": REASON}))
        p.symlink_to(target)
        self.assertEqual(stop_request.read_request(self.run_dir), stop_request.UNREADABLE)
        p.unlink()
        os.mkfifo(p)
        self.assertEqual(stop_request.read_request(self.run_dir), stop_request.UNREADABLE)


if __name__ == "__main__":
    unittest.main()
