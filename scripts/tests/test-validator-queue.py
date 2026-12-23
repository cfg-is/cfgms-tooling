#!/usr/bin/env python3
"""
Tests: the validator queue (fsm/validator_queue.py), the host CPU ceiling
file, and the launch override that does not reach the validators of a run
(agent-dispatch.sh capacity).

Run: python3 .claude/tooling/scripts/tests/test-validator-queue.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib as L  # noqa: E402

import runindex  # noqa: E402
import prvalidate  # noqa: E402
import validator as Q_validator  # noqa: E402
import validator_queue as Q  # noqa: E402
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)

AGENT_DISPATCH = L.TOOLING / "scripts" / "agent-dispatch.sh"
H1, H2 = "a" * 40, "b" * 40
NOW = 1796040000.0


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="validator-queue-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.runs = {}
        env = {k: v for k, v in os.environ.items()
               if k not in ("CFGMS_FSM_RUN_ID", Q.WAITER_ENV)}
        env["CFGMS_VALIDATOR_HOME"] = str(self.tmp / "home")
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def ask(self, who, slots=1, now=NOW):
        key = Q.WAITER_ENV if "@" in who else "CFGMS_FSM_RUN_ID"
        with mock.patch.dict(os.environ, {key: who}), \
             mock.patch.object(runindex, "describe", lambda r, **kw: self.runs.get(r)):
            return Q.ask(slots, now=now)

    def run_waits(self, name, since, running=0, waiting=True):
        self.runs[name] = {"mode": "epic", "validate_waiting": waiting,
                           "validate_waiting_since": since if waiting else None,
                           "validators_running": running}


class Order(Base):
    def test_longest_waiting_run_first(self):
        self.run_waits("epic-1-x", NOW - 7200)
        self.run_waits("epic-2-x", NOW - 60)
        self.assertEqual(self.ask("epic-1-x", slots=0), ([], True))
        self.assertEqual(self.ask("epic-2-x"), (["run-epic-1-x"], False))
        self.assertEqual(self.ask("epic-1-x"), ([], True))

    def test_two_slots_admit_two(self):
        for i, wait in ((1, 300), (2, 200), (3, 100)):
            self.run_waits(f"epic-{i}-x", NOW - wait)
            self.ask(f"epic-{i}-x", slots=0)
        self.assertTrue(self.ask("epic-2-x", slots=2)[1])
        self.assertFalse(self.ask("epic-3-x", slots=2)[1])

    def test_pr_keeps_its_place_and_goes_before_a_younger_run(self):
        self.ask(f"pr-5@{H1}", slots=0, now=NOW)
        self.ask(f"pr-5@{H1}", slots=0, now=NOW + 200)
        self.run_waits("epic-1-x", NOW + 100)
        self.assertEqual(self.ask("epic-1-x", now=NOW + 210), (["pr-5"], False))
        self.assertTrue(self.ask(f"pr-5@{H1}", now=NOW + 220)[1])

    def test_a_new_head_loses_the_place(self):
        self.ask(f"pr-5@{H1}", slots=0, now=NOW)
        self.run_waits("epic-1-x", NOW + 50)
        self.ask("epic-1-x", slots=0, now=NOW + 60)
        self.assertEqual(self.ask(f"pr-5@{H2}", now=NOW + 70), (["run-epic-1-x"], False))

    def test_a_waiter_that_does_not_ask_holds_a_slot_for_two_minutes_only(self):
        self.ask(f"pr-5@{H1}", slots=0, now=NOW)
        self.run_waits("epic-1-x", NOW + 10)
        self.assertFalse(self.ask("epic-1-x", now=NOW + 119)[1])
        self.assertTrue(self.ask("epic-1-x", now=NOW + 121)[1])

    def test_a_pr_sent_again_after_a_long_pause_keeps_its_age(self):
        self.ask(f"pr-5@{H1}", slots=0, now=NOW)
        self.run_waits("epic-1-x", NOW + 600)
        self.ask("epic-1-x", slots=0, now=NOW + 7190)
        self.assertEqual(self.ask(f"pr-5@{H1}", now=NOW + 7200), ([], True))
        self.assertFalse(self.ask("epic-1-x", now=NOW + 7201)[1])

    def test_pause_holds_no_slot_and_keeps_the_age(self):
        self.ask(f"pr-5@{H1}", slots=0, now=NOW)
        Q.pause("pr-5")
        Q.pause("pr-9")
        self.run_waits("epic-1-x", NOW + 1)
        self.assertTrue(self.ask("epic-1-x", now=NOW + 2)[1])
        self.assertEqual(self.ask(f"pr-5@{H1}", now=NOW + 3), ([], True))
        self.assertEqual([p.name for p in Q.queue_dir().glob("pr-*")], ["pr-5.json"])

    def test_a_flake_rerun_does_not_queue(self):
        self.ask(f"pr-5@{H1}", slots=0)
        self.run_waits("epic-1-x", NOW, running=1)
        with mock.patch.dict(os.environ, {Q.WAITER_ENV: "rerun"}):
            self.assertTrue(self.ask("epic-1-x", now=NOW + 1)[1])
        self.assertFalse(self.ask("epic-1-x", now=NOW + 1)[1])

    def test_the_rerun_gate_names_itself_to_the_child_only(self):
        script = self.tmp / "dispatch.sh"
        script.write_text('echo "CAPACITY_OK:$* $CFGMS_CAPACITY_WAITER"\n')
        with mock.patch.dict(os.environ, {"CFGMS_FSM_AGENT_DISPATCH": str(script)}):
            self.assertEqual(Q_validator._rerun_capacity(),
                             (True, "CAPACITY_OK:capacity --kind review rerun"))
        self.assertNotIn(Q.WAITER_ENV, os.environ)

    def test_a_run_that_started_its_validator_or_died_blocks_nobody(self):
        self.run_waits("epic-1-x", NOW - 7200)
        self.ask("epic-1-x", slots=0)
        self.run_waits("epic-2-x", NOW - 60)
        self.run_waits("epic-1-x", 0, running=1, waiting=False)
        self.assertTrue(self.ask("epic-2-x")[1])
        del self.runs["epic-1-x"]
        self.assertTrue(self.ask("epic-2-x")[1])

    def test_a_first_validator_goes_before_an_older_second_one(self):
        self.run_waits("epic-1-x", NOW - 7200, running=1)
        self.run_waits("epic-2-x", NOW - 60)
        self.ask("epic-1-x", slots=0)
        self.assertTrue(self.ask("epic-2-x")[1])
        self.assertFalse(self.ask("epic-1-x")[1])

    def test_flake_rerun_of_a_run_that_waits_for_nothing_is_not_queued(self):
        self.ask(f"pr-5@{H1}", slots=0)
        self.run_waits("epic-1-x", 0, running=1, waiting=False)
        self.assertEqual(self.ask("epic-1-x", now=NOW + 1), ([], True))
        self.assertFalse((Q.queue_dir() / "run-epic-1-x.json").exists())

    def test_drop_frees_the_place(self):
        self.ask(f"pr-5@{H1}", slots=0)
        Q.drop("pr-5")
        Q.drop("pr-5")
        self.run_waits("epic-1-x", NOW)
        self.assertTrue(self.ask("epic-1-x")[1])

    def test_no_name_or_a_bad_name_does_not_queue(self):
        self.ask(f"pr-5@{H1}", slots=0)
        self.assertEqual(Q.ask(1, now=NOW), ([], True))
        with mock.patch.dict(os.environ, {Q.WAITER_ENV: f"../pr-5@{H1}"}):
            self.assertEqual(Q.ask(1, now=NOW), ([], True))
        self.assertEqual([p.name for p in Q.queue_dir().iterdir()], ["pr-5.json"])

    def test_a_broken_ticket_is_not_counted(self):
        self.ask(f"pr-5@{H1}", slots=0)
        for name, text in (("pr-6", "{"), ("pr-7", "[]"), ("pr-8", '{"first": 1}')):
            (Q.queue_dir() / f"{name}.json").write_text(text)
        self.assertTrue(self.ask(f"pr-5@{H1}")[1])

    def test_an_error_admits(self):
        (self.tmp / "home").write_text("a file, not a folder")
        with mock.patch.dict(os.environ, {Q.WAITER_ENV: f"pr-5@{H1}"}), \
             mock.patch("builtins.print") as out:
            self.assertEqual(Q.main(["ask", "1"]), 0)
        self.assertEqual(out.call_args.args, ("QUEUE_OK",))


class WaitingSince(unittest.TestCase):
    def rec(self, typ, t, n=1, rnd=1, **kw):
        return dict(type=typ, slice=n, round=rnd, ts=iso(t), **kw)

    def test_oldest_slice_with_no_validator(self):
        recs = [self.rec("slice_transition", 1000, to="VALIDATE"),
                self.rec("slice_transition", 2000, n=2, to="VALIDATE")]
        self.assertEqual(runindex.validate_waiting_since(recs), 1000)
        recs.append(self.rec("validate_start", 2500))
        self.assertEqual(runindex.validate_waiting_since(recs), 2000)
        recs.append(self.rec("slice_transition", 2600, n=2, to="NEEDS_OWNER"))
        self.assertIsNone(runindex.validate_waiting_since(recs))

    def test_a_start_from_before_a_resume_does_not_count(self):
        recs = [self.rec("slice_transition", 1000, to="VALIDATE"),
                self.rec("validate_start", 1100)]
        self.assertEqual(runindex.validate_waiting_since(recs, lock_mtime=5000), 1000)
        self.assertIsNone(runindex.validate_waiting_since(recs, lock_mtime=1050))


class Gate(Base):
    """The real agent-dispatch.sh capacity, with injected host figures."""

    def setUp(self):
        super().setUp()
        rtbin, self.runs_dir = self.tmp / "rtbin", self.tmp / "runs"
        rtbin.mkdir()
        self.runs_dir.mkdir()
        (rtbin / "podman").write_text(
            f'#!/usr/bin/env bash\n[[ "$1" == info ]] && echo "{self.tmp}"\nexit 0\n')
        (rtbin / "podman").chmod(0o755)
        (self.tmp / "meminfo").write_text("MemTotal:       32505856 kB\nMemAvailable:   25165824 kB\n")
        self.ceil = self.tmp / "cpu-load-ceiling"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("CFGMS_AGENT_")}
        self.env.update({
            "PATH": f"{rtbin}:{os.environ['PATH']}", "CFGMS_TEST_SEAMS": "1",
            "CFGMS_CONTAINER_RUNTIME": "podman",
            "CFGMS_TEST_NCPU": "16", "CFGMS_TEST_LOADAVG": "12 12 12",
            "CFGMS_TEST_MEMINFO": str(self.tmp / "meminfo"), "CFGMS_TEST_NOW": str(NOW),
            "CFGMS_TEST_DISK": "1000000000000 100000000000", "CFGMS_TEST_CAPACITY_RUNNING": "3",
            "CFGMS_FSM_RUNS_DIR": str(self.runs_dir), "CFGMS_CPU_LOAD_CEILING_FILE": str(self.ceil)})

    def cap(self, *args, **env):
        p = subprocess.run(["bash", str(AGENT_DISPATCH), "capacity", *args],
                           env=dict(self.env, **env), capture_output=True, text=True, timeout=120)
        return p.stdout.strip()

    def test_ceiling_file(self):
        self.assertIn("CAPACITY_FULL:cpu", self.cap("--kind", "review"))
        self.ceil.write_text("14\n")
        self.assertEqual(self.cap("--kind", "review"), "CAPACITY_OK:slots=2")
        self.assertIn("budget=9.6 (0.6 x 16", self.cap("--kind", "review", CFGMS_AGENT_CPU_CEIL="0.6"))
        # the file goes before a ceiling that a run kept from its launch, and
        # before one that is no number
        self.assertEqual(self.cap("--kind", "review", CFGMS_AGENT_CPU_CEIL="0.6",
                                  CFGMS_FSM_RUN_ID="epic-1-x"), "CAPACITY_OK:slots=2")
        for bad in ("abc", "nan", "inf", "0"):
            self.assertEqual(self.cap("--kind", "review", CFGMS_AGENT_CPU_CEIL=bad),
                             "CAPACITY_OK:slots=2", bad)
        cpu = json.loads(self.cap("--kind", "review", "--json"))["cpu"]
        self.assertEqual((cpu["budget"], cpu["ceil_source"]), (14.0, "file"))

    def test_bad_ceiling_file_uses_the_default_and_says_so(self):
        for text in ("", "abc", "nan", "inf", "0", "-3", "65", "14 20"):
            self.ceil.write_text(text)
            out = self.cap("--kind", "review")
            self.assertIn("budget=10.4", out, text)
            self.assertIn("file invalid", out, text)

    def test_a_setting_that_is_no_number_does_not_hold_every_validator(self):
        run = {"CFGMS_FSM_RUN_ID": "epic-1-x", "CFGMS_TEST_LOADAVG": "1 1 1"}
        for bad in ({"CFGMS_AGENT_CPU_LOAD": "nan"}, {"CFGMS_AGENT_CPU_CEIL": "inf"},
                    {"CFGMS_AGENT_MEM_CEIL": "nan"}, {"CFGMS_AGENT_DISK_CEIL": "nan"}):
            self.assertIn("CAPACITY_OK", self.cap("--kind", "review", **run, **bad), bad)

    def test_override_counts_for_the_launch_only(self):
        off = {"CFGMS_AGENT_CAPACITY_GATE": "off", "CFGMS_FSM_RUN_ID": "epic-1-x"}
        self.assertIn("gate off", self.cap("--kind", "launch", **off))
        self.assertIn("CAPACITY_FULL:cpu", self.cap("--kind", "review", **off))
        del off["CFGMS_FSM_RUN_ID"]
        self.assertIn("gate off", self.cap("--kind", "review", **off))

    def test_queue_in_the_gate(self):
        first = {Q.WAITER_ENV: f"pr-5@{H1}"}
        second = {Q.WAITER_ENV: f"pr-6@{H2}"}
        self.assertIn("CAPACITY_FULL:cpu", self.cap("--kind", "review", **first))
        one = {"CFGMS_TEST_LOADAVG": "9.5 9.5 9.5"}
        self.assertEqual(self.cap("--kind", "review", **one, **second),
                         "CAPACITY_FULL:queue:slots=0 (1 wait longer, first pr-5)")
        self.assertEqual(self.cap("--kind", "review", **one), "CAPACITY_OK:slots=1")
        self.assertEqual(self.cap("--kind", "review", **one, **first), "CAPACITY_OK:slots=1")


class PrValidator(Base):
    """prvalidate.capacity_gate names its target and gives the place back
    when it waits for something else than a slot."""

    def setUp(self):
        super().setUp()
        self.t = mock.Mock(sha=H1)
        self.t.name = "pr-5"
        self.seen = []

    def gate(self, ok, live=()):
        def capacity_ok(kind="launch", cmd=None):
            self.seen.append((kind, os.environ.get(Q.WAITER_ENV)))
            Q.ask(0, now=time.time())
            return ok, "CAPACITY_FULL:cpu:slots=0"
        with mock.patch.object(prvalidate.adapters, "capacity_ok", capacity_ok), \
             mock.patch.object(prvalidate, "live_targets", lambda h, s: set(live)), \
             mock.patch.object(prvalidate, "max_running", lambda: 2):
            prvalidate.capacity_gate(None, None, self.t)

    def ticket(self):
        return (Q.queue_dir() / "pr-5.json").exists()

    def test_full_host_keeps_the_place(self):
        with self.assertRaises(prvalidate.Deferred):
            self.gate(False)
        self.assertEqual(self.seen, [("review", f"pr-5@{H1}")])
        self.assertNotIn(Q.WAITER_ENV, os.environ)
        self.assertTrue(self.ticket())

    def test_pr_limit_asks_for_no_slot(self):
        with self.assertRaises(prvalidate.Deferred):
            self.gate(False, live=("pr-1", "pr-2"))
        self.assertEqual((self.seen, self.ticket()), ([], False))


if __name__ == "__main__":
    unittest.main()
