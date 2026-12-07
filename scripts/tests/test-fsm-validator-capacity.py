#!/usr/bin/env python3
"""
Tests: the kind of capacity a validator and an owner ask for (Issue #140).

A new epic owner needs 1 launch slot plus the shared review reserve
(CFGMS_AGENT_REVIEW_RESERVE). The slice validator (fsm/epic.py) and the PR
validator (fsm/prvalidate.py capacity_gate) ask the gate with kind `review`,
so they may use the reserve; the owner launch (fsm/epic.py PREPARE) and the
story launch (fsm/supervisor.py PREPARE) keep kind `launch`, which leaves the
reserve free once an agent runs.

  - adapters.capacity_ok runs the real agent-dispatch.sh capacity with
    `--kind <kind>`: with one free raw slot, agents running and reserve 1,
    `review` is admitted and `launch` is refused.
  - the call sites ask with the right kind, recorded through svc.capacity or
    a patched adapters.capacity_ok.

Run: python3 .claude/tooling/scripts/tests/test-fsm-validator-capacity.py
"""
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib as L  # noqa: E402

import adapters  # noqa: E402
import supervisor  # noqa: E402
import epic  # noqa: E402
import prvalidate  # noqa: E402
import slices as S  # noqa: E402
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)

AGENT_DISPATCH = L.TOOLING / "scripts" / "agent-dispatch.sh"
GUARD = L.TESTS / "runtime-guard"


class Recorder:
    """A svc.capacity that records the kind it is asked for and refuses, so
    the caller stops right after the capacity check."""

    def __init__(self):
        self.kinds = []

    def __call__(self, kind="launch"):
        self.kinds.append(kind)
        return False, "CAPACITY_FULL:test:slots=0"


class RealGateKind(unittest.TestCase):
    """adapters.capacity_ok against the real agent-dispatch.sh capacity."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fsm-validator-capacity-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        # A fake docker answers the gate's runtime questions: no agent
        # containers, and a scratch directory as the image root.
        rtbin, rtroot, runs = self.tmp / "rtbin", self.tmp / "rtroot", self.tmp / "runs"
        for d in (rtbin, rtroot, runs):
            d.mkdir()
        (rtbin / "docker").write_text(f'#!/usr/bin/env bash\n[[ "$1" == info ]] && echo "{rtroot}"\nexit 0\n')
        (rtbin / "docker").chmod(0o755)
        ncpu = os.cpu_count() or 1
        # Every dimension except the 2xncpu count backstop is neutralized
        # (capacity.test.sh T3c), and the running count is pinned so that
        # exactly one raw slot is free while agents run.
        self.env = {
            "PATH": f"{rtbin}:{GUARD}:{os.environ.get('PATH', '')}",
            "CFGMS_CONTAINER_RUNTIME": "docker",
            "CFGMS_CONTAINER_RUNTIME_FILE": "/nonexistent/cfgms-tooling-tests/container-runtime",
            "CFGMS_VALIDATOR_GATE_FILE": "/nonexistent/cfgms-tooling-tests/validator-gate",
            "CFGMS_FSM_RUNS_DIR": str(runs),
            "CFGMS_NO_TSS_REEXEC": "1",
            "CFGMS_TEST_SEAMS": "1",
            "CFGMS_TEST_CAPACITY_RUNNING": str(2 * ncpu - 1),
            "CFGMS_AGENT_REVIEW_RESERVE": "1",
            "CFGMS_AGENT_MEM_MB": "0", "CFGMS_AGENT_DISK_GB": "0", "CFGMS_AGENT_CPU_LOAD": "0",
            "CFGMS_AGENT_MEM_CEIL": "1.0", "CFGMS_AGENT_DISK_CEIL": "1.0", "CFGMS_AGENT_CPU_CEIL": "1.0",
        }

    def ask(self, **kw):
        with mock.patch.dict(os.environ, self.env):
            return adapters.capacity_ok(str(AGENT_DISPATCH), **kw)

    def test_review_uses_the_reserve_and_launch_keeps_it_free(self):
        ok, why = self.ask(kind="review")
        self.assertTrue(ok, why)
        self.assertTrue(why.startswith("CAPACITY_OK"), why)
        ok, why = self.ask(kind="launch")
        self.assertFalse(ok, why)
        self.assertIn("review_reserve", why)

    def test_the_default_kind_is_launch(self):
        ok, why = self.ask()
        self.assertFalse(ok, why)
        self.assertIn("review_reserve", why)

    def test_the_kind_reaches_the_gate_as_an_argument(self):
        log = self.tmp / "argv.log"
        fake = self.tmp / "agent-dispatch.sh"
        fake.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{log}"\necho CAPACITY_OK:slots=1\n')
        adapters.capacity_ok(str(fake), kind="review")
        adapters.capacity_ok(str(fake))
        self.assertEqual(log.read_text().splitlines(), ["capacity --kind review", "capacity --kind launch"])


class CallSiteKinds(unittest.TestCase):
    """Which kind each launch path asks for."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fsm-validator-kinds-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def _run(self):
        base = self.tmp / "runs"
        base.mkdir(exist_ok=True)
        return types.SimpleNamespace(base=base, run_id="run-1", append=lambda *a, **k: None,
                                     p=lambda *parts: self.tmp.joinpath(*parts))

    def test_the_slice_validator_asks_the_review_kind(self):
        rec = Recorder()
        notes = []
        sl = types.SimpleNamespace(state=S.VALIDATE, number=1, ctx=types.SimpleNamespace(round=1),
                                   candidates={1: {"parent": "a" * 40, "tree": "b" * 40}})
        fake = types.SimpleNamespace(
            _val=None, _capacity_due=0.0, x={}, run=self._run(),
            book=types.SimpleNamespace(slices={1: sl}),
            svc=types.SimpleNamespace(docker=object(), capacity=rec),
            note_once=lambda key, **kw: notes.append((key, kw)))
        epic.EpicSupervisor.start_validation(fake)
        self.assertEqual(rec.kinds, ["review"])
        self.assertTrue(notes and "validator waits for capacity" in notes[0][1]["info"], notes)

    def test_the_epic_owner_launch_asks_the_launch_kind(self):
        rec = Recorder()
        fake = types.SimpleNamespace(
            params={"key": "epic-900"}, x={}, run=self._run(),
            read_token=lambda: ("token", "ok"), log=lambda *a, **k: None,
            svc=types.SimpleNamespace(capacity=rec, credentials_file=lambda: str(self.tmp / "none")))
        with mock.patch.dict(os.environ, {"CFGMS_FSM_ALLOW_NO_LEASE": "1"}):
            with self.assertRaises(supervisor.Refused) as cm:
                epic.EpicSupervisor.prepare(fake)
        self.assertIn("capacity:", str(cm.exception))
        self.assertEqual(rec.kinds, ["launch"])

    def test_the_story_launch_asks_the_launch_kind(self):
        rec = Recorder()
        fake = types.SimpleNamespace(
            params={"key": "story-42"}, mode="issue", x={}, run=self._run(),
            svc=types.SimpleNamespace(capacity=rec, claude_token=lambda: ("token", "ok"),
                                      credentials_file=lambda: str(self.tmp / "none")))
        with mock.patch.dict(os.environ, {"CFGMS_FSM_ALLOW_NO_LEASE": "1"}):
            with self.assertRaises(supervisor.Refused) as cm:
                supervisor.Supervisor.do_prepare(fake)
        self.assertIn("capacity:", str(cm.exception))
        self.assertEqual(rec.kinds, ["launch"])

    def test_the_pr_validator_asks_the_review_kind(self):
        calls = []

        def capacity_ok(cmd=None, kind="launch"):
            calls.append(kind)
            return False, "CAPACITY_FULL:test:slots=0"
        env = dict(os.environ)
        env.pop("CFGMS_AGENT_CAPACITY_GATE", None)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(prvalidate.adapters, "capacity_ok", capacity_ok):
            with self.assertRaises(prvalidate.Deferred) as cm:
                prvalidate.capacity_gate(None, None, types.SimpleNamespace(name="pr-7"))
        self.assertIn("resources", str(cm.exception))
        self.assertEqual(calls, ["review"])

    def test_services_pass_the_kind_to_the_adapter(self):
        calls = []

        def capacity_ok(cmd=None, kind="launch"):
            calls.append((Path(cmd).name, kind))
            return True, "CAPACITY_OK:slots=1"
        with mock.patch.object(supervisor.adapters, "capacity_ok", capacity_ok):
            svc = supervisor.Services({"tooling_root": str(L.TOOLING)})
            svc.capacity()
            svc.capacity("review")
            svc.capacity("launch")
        self.assertEqual([k for _, k in calls], ["launch", "review", "launch"])
        self.assertEqual({n for n, _ in calls}, {"agent-dispatch.sh"})


if __name__ == "__main__":
    unittest.main()
