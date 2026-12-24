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
  - the slice validator holds the host capacity lock (validator.CapacityLock)
    from its capacity check until `docker run -d` returned: two validators
    racing at one free raw slot start one container (agent-dispatch.sh
    review-pr takes the same lock: capacity.test.sh T3b).
  - the PR validator's detached run checks capacity again under that lock
    right before `docker run -d`: a PR validator and a slice validator
    racing at one free raw slot start one container; the loser defers.

Run: python3 .claude/tooling/scripts/tests/test-fsm-validator-capacity.py
"""
import functools
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib as L  # noqa: E402

import adapters  # noqa: E402
import supervisor  # noqa: E402
import epic  # noqa: E402
import validator  # noqa: E402
import prvalidate  # noqa: E402
import slices as S  # noqa: E402
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)

AGENT_DISPATCH = L.TOOLING / "scripts" / "agent-dispatch.sh"
GUARD = L.TESTS / "runtime-guard"
NCPU = 4   # the injected core count (CFGMS_TEST_NCPU)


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
        # A fake podman answers the gate's runtime questions: no agent
        # containers, and a scratch directory as the image root.
        rtbin, rtroot, runs = self.tmp / "rtbin", self.tmp / "rtroot", self.tmp / "runs"
        for d in (rtbin, rtroot, runs):
            d.mkdir()
        (rtbin / "podman").write_text(f'#!/usr/bin/env bash\n[[ "$1" == info ]] && echo "{rtroot}"\nexit 0\n')
        (rtbin / "podman").chmod(0o755)
        ncpu = NCPU
        meminfo = self.tmp / "meminfo"
        meminfo.write_text("MemTotal:       32505856 kB\nMemAvailable:   25165824 kB\n")
        # Every dimension except the 2xncpu count backstop is neutralized
        # (capacity.test.sh T3c), and the running count is pinned so that
        # exactly one raw slot is free while agents run. The host figures
        # (cores, load, memory, disk, clock) are injected: nothing is read
        # from the live host.
        self.env = {
            "CFGMS_TEST_NCPU": str(NCPU), "CFGMS_TEST_LOADAVG": "0.5 0.5 0.5",
            "CFGMS_TEST_MEMINFO": str(meminfo), "CFGMS_TEST_NOW": "1796040000",
            "CFGMS_TEST_DISK": "1000000000000 100000000000",
            "PATH": f"{rtbin}:{GUARD}:{os.environ.get('PATH', '')}",
            "CFGMS_CONTAINER_RUNTIME": "podman",
            "CFGMS_CONTAINER_RUNTIME_FILE": "/nonexistent/cfgms-tooling-tests/container-runtime",
            "CFGMS_VALIDATOR_GATE_FILE": "/nonexistent/cfgms-tooling-tests/validator-gate",
            "CFGMS_FSM_RUNS_DIR": str(runs),
            "CFGMS_NO_TSS_REEXEC": "1",
            "CFGMS_TEST_SEAMS": "1",
            "CFGMS_TEST_CAPACITY_RUNNING": str(2 * ncpu - 1),
            "CFGMS_AGENT_REVIEW_RESERVE": "1",
            "CFGMS_AGENT_MEM_MB": "0", "CFGMS_AGENT_DISK_GB": "0", "CFGMS_AGENT_CPU_LOAD": "0",
            "CFGMS_AGENT_MEM_CEIL": "1.0", "CFGMS_AGENT_DISK_CEIL": "1.0", "CFGMS_AGENT_CPU_CEIL": "1.0",
            "CFGMS_AGENT_LAUNCH_LIMIT": "0",
        }
        # The override must come from each test, never from the caller's shell.
        env_patch = mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("CFGMS_AGENT_CAPACITY_GATE", None)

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

    def test_the_override_reaches_the_fsm_capacity_probe(self):
        # Issue #149: `po-act.sh dispatch --epic` with
        # CFGMS_AGENT_CAPACITY_GATE=off passed its own gate, then the FSM
        # (this probe, which runs agent-dispatch.sh capacity) still said
        # CAPACITY_FULL. The gate itself reads the override now.
        self.env["CFGMS_TEST_CAPACITY_RUNNING"] = str(2 * NCPU)   # no raw slot
        ok, why = self.ask(kind="launch")
        self.assertFalse(ok, why)
        self.env["CFGMS_AGENT_CAPACITY_GATE"] = "off"
        for kind in ("launch", "review"):
            ok, why = self.ask(kind=kind)
            self.assertTrue(ok, why)
            self.assertIn("(gate off)", why)

    def test_the_launch_limit_holds_a_launch_and_never_a_review(self):
        self.env["CFGMS_TEST_CAPACITY_RUNNING"] = "3"
        self.env["CFGMS_AGENT_LAUNCH_LIMIT"] = "3"
        ok, why = self.ask(kind="launch")
        self.assertFalse(ok, why)
        self.assertIn("launch_limit", why)
        ok, why = self.ask(kind="review")
        self.assertTrue(ok, why)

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
            _vals={}, max_validators=2, _capacity_due=0.0, x={}, run=self._run(),
            book=types.SimpleNamespace(slices={1: sl}),
            svc=types.SimpleNamespace(docker=object(), capacity=rec),
            note_once=lambda key, **kw: notes.append((key, kw)))
        for m in ("_validator_capacity", "_validation_wanted", "_job_current"):
            setattr(fake, m, functools.partial(getattr(epic.EpicSupervisor, m), fake))
        fake.book.get = fake.book.slices.get
        with mock.patch.dict(os.environ, {"CFGMS_VALIDATOR_HOME": str(self.tmp / "vhome")}):
            epic.EpicSupervisor.start_validation(fake)
        self.assertEqual(rec.kinds, ["review"])
        self.assertTrue(notes and "validator waits for capacity" in notes[0][1]["info"], notes)

    def test_the_epic_owner_launch_asks_the_launch_kind(self):
        rec = Recorder()
        fake = types.SimpleNamespace(
            params={"key": "epic-900"}, x={}, run=self._run(),
            # the key state of a public run (EpicSupervisor.__init__)
            private=False, token=None, key_error="",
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
                mock.patch.object(prvalidate, "live_targets", lambda h, s: set()), \
                mock.patch.object(prvalidate.adapters, "capacity_ok", capacity_ok):
            with self.assertRaises(prvalidate.Deferred) as cm:
                prvalidate.capacity_gate(None, None, types.SimpleNamespace(name="pr-7", sha="c" * 40))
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


REAL_CAPACITY_LOCK = validator.CapacityLock


class ValidatorCapacityLock(unittest.TestCase):
    """The slice validator holds the host capacity lock from its capacity
    recheck until its container exists (Issue #140 review). A `review` is
    admitted at one free raw slot and its container counts only once it
    exists: two validators racing at raw_free=1 must start one container.
    The clone build runs before the lock: an early capacity check without
    the lock only saves the build while the host is full."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fsm-validator-lock-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.REAL_RUN_VALIDATOR = validator.run_validator
        self.mu = threading.Lock()
        self.containers = 0           # containers that exist (count toward the gate)
        self.admitted = 0             # capacity checks that said ok with the lock held
        self.early = 0                # capacity checks that said ok without the lock
        self.holders = 0              # CapacityLock instances that hold the lock
        self.locked_during_clone = []
        self.answers = None           # scripted capacity answers (True/False), then the slot rule
        self.release_containers = threading.Event()
        self.addCleanup(self.release_containers.set)
        self.clone_delay = 0.3        # the window between the check and docker run -d
        self.clone_error = None
        patches = [
            mock.patch.dict(os.environ, {"CFGMS_VALIDATOR_HOME": str(self.tmp / "vhome")}),
            mock.patch.object(validator, "image_id", lambda docker: None),
            mock.patch.object(validator.ValidationCache, "hit", lambda self, *a: None),
            mock.patch.object(validator, "build_clone", self.build_clone),
            mock.patch.object(validator, "shared_cache", lambda image: None),
            mock.patch.object(validator, "docker_argv", lambda name, *a, **k: ["run", "-d", name]),
            mock.patch.object(validator, "run_validator", self.run_validator),
            mock.patch.object(epic.safefs, "ensure_plain_dir", lambda p: Path(p).mkdir(parents=True, exist_ok=True)),
            mock.patch.object(validator, "CapacityLock", self.counting_lock()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def counting_lock(self):
        """validator.CapacityLock that counts its holders, so the fake gate
        can tell a check under the lock from the early check."""
        test, real = self, validator.CapacityLock

        class Counting(real):
            def try_acquire(self):
                ok = super().try_acquire()
                if ok:
                    with test.mu:
                        test.holders += 1
                return ok

            def release(self):
                was = self.held
                super().release()
                if was:
                    with test.mu:
                        test.holders -= 1
        return Counting

    # one free raw slot: a `review` is admitted while no container exists
    def capacity(self, kind="launch"):
        with self.mu:
            if self.answers:
                ok = self.answers.pop(0)
            else:
                ok = self.containers < 1
            if ok:
                if self.holders:
                    self.admitted += 1
                else:
                    self.early += 1
                return True, "CAPACITY_OK:slots=1"
            return False, "CAPACITY_FULL:count:slots=0"

    def build_clone(self, repo, dest, *a, **k):
        with self.mu:
            self.locked_during_clone.append(self.holders)
        Path(dest).mkdir(parents=True, exist_ok=True)
        time.sleep(self.clone_delay)
        if self.clone_error:
            raise self.clone_error

    def run_validator(self, docker, argv, name, timeout, log_path, on_started=None, flakes=None,
                      rerun_gate=None, before_rerun=None):
        # Takes every keyword the real validator.run_validator takes (the
        # test below checks it): a callee that rejects one makes the PR
        # validator's run end in an infra_error with no container, which
        # looks like a lost slot race.
        with self.mu:
            self.containers += 1      # docker run -d returned: the container exists
        if on_started:
            on_started()
        self.release_containers.wait(10)
        return {"verdict": "pass", "exit_code": 0, "timed_out": False, "duration_seconds": 0, "log_tail": ""}

    def test_the_fake_run_validator_takes_every_keyword_of_the_real_one(self):
        import inspect
        real = set(inspect.signature(self.REAL_RUN_VALIDATOR).parameters) - {"docker", "argv", "name", "log_path"}
        fake = set(inspect.signature(self.run_validator).parameters) - {"docker", "argv", "name", "log_path"}
        self.assertEqual(real - fake - {"timeout_min"}, set(), "the fake lacks keywords of the real run_validator")

    def fake(self, i):
        d = self.tmp / f"run{i}"
        (d / "validate").mkdir(parents=True)
        notes, logs = [], []
        sl = types.SimpleNamespace(state=S.VALIDATE, number=1, ctx=types.SimpleNamespace(round=1),
                                   candidates={1: {"parent": "a" * 40, "tree": "b" * 40}})
        f = types.SimpleNamespace(
            _vals={}, max_validators=2, _capacity_due=0.0, _pending_clone=None, x={}, repo=d,
            epic=900 + i,
            notes=notes, logs=logs, log=logs.append,
            params={"base_branch": "develop", "target": f"epic-{900 + i}"},
            run=types.SimpleNamespace(run_id=f"run-{i}", append=lambda *a, **k: None,
                                      p=lambda *parts: d.joinpath(*parts)),
            book=types.SimpleNamespace(slices={1: sl}),
            svc=types.SimpleNamespace(docker=object(), capacity=self.capacity),
            tooling_populate=lambda base: None,
            note_once=lambda key, **kw: notes.append((key, kw)))
        for m in ("_validator_capacity", "_start_validator_container", "_drop_pending_clone",
                  "_validation_wanted", "_job_current", "_next_seq"):
            setattr(f, m, functools.partial(getattr(epic.EpicSupervisor, m), f))
        f.book.get = f.book.slices.get
        return f

    @staticmethod
    def job(f):
        """The one validator job of fake `f`, or None."""
        return next(iter(f._vals.values()), None)

    def test_two_validators_racing_at_one_free_slot_start_one_container(self):
        fakes = [self.fake(1), self.fake(2)]
        go = threading.Barrier(2)

        def poll(f):
            go.wait()
            epic.EpicSupervisor.start_validation(f)
        threads = [threading.Thread(target=poll, args=(f,)) for f in fakes]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        started = [f for f in fakes if f._vals]
        for f in started:
            self.job(f)["thread"].join(0.5)    # still running: the container waits
        self.assertEqual(self.admitted, 1, "only one validator may pass the capacity check")
        self.assertEqual(len(started), 1)
        self.assertEqual(self.containers, 1)
        waiting = [f for f in fakes if not f._vals][0]
        self.assertTrue(any("capacity" in k[0] for k, _ in waiting.notes), waiting.notes)

        # Once the first container is counted, the lock is free again and the
        # waiting validator is refused by the gate, not by the lock.
        waiting._capacity_due = 0.0
        waiting.notes.clear()
        lock = validator.CapacityLock()
        self.assertTrue(lock.try_acquire())
        lock.release()
        epic.EpicSupervisor.start_validation(waiting)
        self.assertEqual(waiting._vals, {})
        self.assertEqual(self.containers, 1)

    def test_a_failed_start_gives_the_lock_back(self):
        self.clone_delay = 0
        self.clone_error = RuntimeError("clone failed")
        f = self.fake(1)
        with self.assertRaises(RuntimeError):
            epic.EpicSupervisor.start_validation(f)
        lock = validator.CapacityLock()
        self.assertTrue(lock.try_acquire(), "the lock must be free after a failed start")
        lock.release()

    def test_a_busy_lock_defers_the_validator_without_the_recheck(self):
        held = REAL_CAPACITY_LOCK()           # another process's hold: not counted
        self.assertTrue(held.try_acquire())
        self.addCleanup(held.release)
        f = self.fake(1)
        epic.EpicSupervisor.start_validation(f)
        self.assertEqual(f._vals, {})
        self.assertEqual(self.admitted, 0, "no check under the lock")
        self.assertEqual(self.containers, 0)
        self.assertGreater(f._capacity_due, time.time())
        self.assertIn("host capacity lock", f.notes[0][1]["info"])
        self.assertEqual([d.name for d in (self.tmp / "run1" / "validate").iterdir()], ["v1"],
                         "the clone of a lock-busy try is kept for the next try")
        self.assertEqual(f._pending_clone["seq"], 1)

    def test_a_lock_busy_retry_uses_the_kept_clone(self):
        # Steady review traffic: the validator loses the lock race several
        # times. It builds its clone once, not on every try.
        self.clone_delay = 0
        held = REAL_CAPACITY_LOCK()
        self.assertTrue(held.try_acquire())
        f = self.fake(1)
        for _ in range(3):
            f._capacity_due = 0.0
            epic.EpicSupervisor.start_validation(f)
            self.assertEqual(f._vals, {})
        held.release()
        f._capacity_due = 0.0
        epic.EpicSupervisor.start_validation(f)
        self.assertTrue(f._vals)
        self.job(f)["thread"].join(0.5)
        self.assertEqual(len(self.locked_during_clone), 1, "one clone build for four tries")
        self.assertEqual(self.containers, 1)
        self.assertEqual([d.name for d in (self.tmp / "run1" / "validate").iterdir()], ["v1"])
        self.assertIsNone(f._pending_clone)

    def test_a_moved_base_builds_the_clone_again_and_removes_the_old_one(self):
        self.clone_delay = 0
        held = REAL_CAPACITY_LOCK()
        self.assertTrue(held.try_acquire())
        f = self.fake(1)
        epic.EpicSupervisor.start_validation(f)
        self.assertEqual(f._pending_clone["seq"], 1)
        held.release()
        f.x["develop"] = "d" * 40             # develop moved while it waited
        f._capacity_due = 0.0
        epic.EpicSupervisor.start_validation(f)
        self.assertTrue(f._vals)
        self.job(f)["thread"].join(0.5)
        self.assertEqual(len(self.locked_during_clone), 2, "a moved base builds a new clone")
        self.assertEqual([d.name for d in (self.tmp / "run1" / "validate").iterdir()], ["v1"],
                         "the stale clone is removed (its number is free again)")
        self.assertIsNone(f._pending_clone)

    def test_an_oserror_from_the_lock_is_a_busy_lock(self):
        import errno

        class Broken:
            held = False

            def try_acquire(self):
                raise OSError(errno.EACCES, "Permission denied")

            def release(self):
                pass
        self.clone_delay = 0
        f = self.fake(1)
        with mock.patch.object(validator, "CapacityLock", Broken):
            epic.EpicSupervisor.start_validation(f)     # must not raise
        self.assertEqual(f._vals, {})
        self.assertEqual(self.containers, 0)
        self.assertGreater(f._capacity_due, time.time(), "a retry is scheduled")
        self.assertTrue(any("capacity lock" in m and "PermissionError" in m for m in f.logs), f.logs)
        self.assertIn("host capacity lock", f.notes[0][1]["info"])

    def test_the_clone_is_built_before_the_lock_is_taken(self):
        self.clone_delay = 0
        f = self.fake(1)
        epic.EpicSupervisor.start_validation(f)
        self.assertTrue(f._vals)
        self.job(f)["thread"].join(0.5)
        self.assertEqual(self.locked_during_clone, [0], "no capacity lock during the clone build")
        self.assertEqual((self.early, self.admitted, self.containers), (1, 1, 1))

    def test_a_recheck_that_finds_the_slot_taken_defers_and_removes_the_clone(self):
        self.clone_delay = 0
        self.answers = [True, False]      # early check ok, the recheck under the lock full
        f = self.fake(1)
        epic.EpicSupervisor.start_validation(f)
        self.assertEqual(f._vals, {})
        self.assertEqual(self.containers, 0)
        self.assertGreater(f._capacity_due, time.time())
        self.assertIn("validator waits for capacity", f.notes[0][1]["info"])
        self.assertEqual(list((self.tmp / "run1" / "validate").iterdir()), [],
                         "the clone of a deferred start is removed")
        self.assertEqual(self.holders, 0, "the lock is given back")

    # --- the PR validator's detached run (prvalidate.execute) ---------------
    def pr_run(self, pr=7):
        """A PR validator whose start() already passed: owner record, lease
        and head record set, the job written. Returns (home, svc, job_file,
        target, record) for prvalidate.execute."""
        p = mock.patch.dict(os.environ, {"CFGMS_AGENT_CAPACITY_GATE": "on"})
        p.start()
        self.addCleanup(p.stop)
        for target, attr, value in (
                (prvalidate.adapters, "capacity_ok", lambda cmd=None, kind="launch": self.capacity(kind)),
                (prvalidate.Home, "repo", lambda home: object()),
                (prvalidate, "tooling_sha", lambda repo, sha: None)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        home = prvalidate.Home(self.tmp / "vhome")
        head = "c" * 40
        t = prvalidate.Target(pr=pr, head=head, base_branch="develop")
        token = "tok" + "0" * 13
        home.set_owner(t.name, {"token": token, "sha": head, "started": prvalidate.now_iso(),
                                "started_epoch": time.time()})
        home.update_head(head, target=t.name, attempts=1, last="running")
        job = {"target": t.to_dict(), "token": token, "cache": "throwaway", "image": None,
               "key": None, "tooling_src": "", "merge_base": "a" * 40, "base_tip": "a" * 40,
               "tree": "b" * 40}
        job_file = home.p("jobs", f"{t.name}-{token}.json")
        home.write_json(job, "jobs", job_file.name)
        rec = types.SimpleNamespace(posts=[], released=[])
        svc = types.SimpleNamespace(
            docker=types.SimpleNamespace(running_names=lambda prefix: []),
            post=lambda sha, state, desc, log=None: rec.posts.append(state),
            helper=types.SimpleNamespace(lease_release=lambda key: rec.released.append(key)))
        return home, svc, job_file, t, rec

    def test_a_pr_validator_and_a_slice_validator_racing_at_one_free_slot_start_one_container(self):
        # start() of the PR validator passed while no container existed; its
        # container starts only after the clone build, in the detached run.
        # A slice validator asks in that window: the run checks again under
        # the host capacity lock right before docker run -d.
        home, svc, job_file, t, rec = self.pr_run()
        f = self.fake(1)
        go = threading.Barrier(2)
        out = {}

        def slice_validator():
            go.wait()
            epic.EpicSupervisor.start_validation(f)

        def pr_validator():
            go.wait()
            out["res"] = prvalidate.execute(home, svc, job_file)
        threads = [threading.Thread(target=slice_validator), threading.Thread(target=pr_validator)]
        for th in threads:
            th.start()
        threads[0].join(10)               # the slice validator's poll returns at once
        # settled: the PR run ended (deferred), or it holds the only container
        # (the slice validator deferred), or a second container exists
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with self.mu:
                n = self.containers
            if "res" in out or n >= 2 or (not f._vals and n == 1):
                break
            time.sleep(0.05)
        time.sleep(0.3)
        with self.mu:
            containers, admitted = self.containers, self.admitted
        self.release_containers.set()
        for th in threads:
            th.join(10)
        if f._vals:
            self.job(f)["thread"].join(10)
        self.assertEqual(containers, 1, "a PR validator and a slice validator at one free slot: one container")
        self.assertEqual(admitted, 1, "only one of them may pass the capacity check")
        if f._vals:
            # the slice validator won: the PR validator's run deferred
            self.assertEqual(out["res"]["verdict"], "deferred")
            head = home.head_record(t.sha)
            self.assertEqual((head.get("last"), head.get("deferred")), ("deferred", "resources"))
            self.assertEqual(home.owner(t.name), {}, "the owner record is given back")
            self.assertEqual(rec.released, ["val-pr-7"], "the lease is given back")
            self.assertEqual(rec.posts, [], "no verdict is posted for a deferred run")
        else:
            self.assertEqual(out["res"]["verdict"], "pass")
        lock = validator.CapacityLock()
        self.assertTrue(lock.try_acquire(), "the lock is free after both")
        lock.release()

    def test_the_pr_validator_run_defers_when_the_slot_was_taken(self):
        home, svc, job_file, t, rec = self.pr_run()
        self.containers = 1               # another `review` took the last slot
        res = prvalidate.execute(home, svc, job_file)
        self.assertEqual(res["verdict"], "deferred")
        self.assertEqual(self.containers, 1, "no second container")
        self.assertEqual(home.head_record(t.sha)["deferred"], "resources")
        self.assertEqual(rec.posts, [])
        lock = validator.CapacityLock()
        self.assertTrue(lock.try_acquire(), "the lock is given back after a deferral")
        lock.release()

    def test_the_pr_validator_run_defers_busy_when_the_lock_stays_held(self):
        home, svc, job_file, t, rec = self.pr_run()
        held = validator.CapacityLock()
        self.assertTrue(held.try_acquire())
        self.addCleanup(held.release)
        with mock.patch.object(prvalidate, "DETACHED_LOCK_WAIT_SECS", 0.3):
            res = prvalidate.execute(home, svc, job_file)
        self.assertEqual(res["verdict"], "deferred")
        self.assertEqual(self.admitted, 0, "the gate is not asked without the lock")
        self.assertEqual(self.containers, 0)
        self.assertEqual(home.head_record(t.sha)["deferred"], "busy")
        self.assertEqual(rec.released, ["val-pr-7"])

    def test_the_pr_validator_run_releases_the_lock_when_docker_run_fails(self):
        home, svc, job_file, t, rec = self.pr_run()

        def broken(*a, **k):
            raise RuntimeError("no runtime")
        with mock.patch.object(validator, "run_validator", broken):
            res = prvalidate.execute(home, svc, job_file)
        self.assertEqual(res["verdict"], "infra_error")
        self.assertEqual(rec.posts, ["error"])
        lock = validator.CapacityLock()
        self.assertTrue(lock.try_acquire(), "the lock is free after a failed start")
        lock.release()



class RunValidatorOnStarted(unittest.TestCase):
    def test_run_validator_calls_on_started_once_docker_run_returned(self):
        tmp = Path(tempfile.mkdtemp(prefix="fsm-validator-onstarted-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        events = []

        class D:
            def rm_force(self, name):
                events.append("rm")

            def run_detached(self, argv):
                events.append("run")
                raise RuntimeError("no runtime")
        r = validator.run_validator(D(), ["run", "-d"], "cfg-validate-1", 1, tmp / "v.log",
                                    on_started=lambda: events.append("started"))
        self.assertEqual(r["verdict"], "infra_error")
        self.assertEqual(events, ["rm", "run", "started"])


if __name__ == "__main__":
    unittest.main()
