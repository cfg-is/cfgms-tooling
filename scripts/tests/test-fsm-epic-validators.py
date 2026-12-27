#!/usr/bin/env python3
"""
Tests: up to CFGMS_FSM_VALIDATORS_PER_RUN validators in one epic run
(fsm/epic.py, design §8).

The supervisor's validator steps (start_validation, collect_validation, the
cancel of a stale validation, the leftover sweep at a restart, interrupt and
shutdown) run on a real slice book and real run records. The container is a
fake: each validator waits until the test ends it with a result, or until it
is killed.

  - two results arrive in either order and each counts for its own slice;
  - a landing (an earlier round merged) makes a validation in flight stale:
    it is killed and its result is discarded;
  - a reject of slice 1 while slice 2, stacked on it, validates: slice 2
    waits in CARRY, its validator is killed and its result does not count;
  - a restart removes the validator containers of the run (by label) and
    their temp folders, and numbers the next validator after them;
  - interrupt and shutdown kill every validator of the run;
  - an infra_error retries only its own slice; each job has its own log,
    container name and temp folder;
  - a second validator waits while another live run waits for its first;
  - with one validator per run the result of each slice and its rounds are
    as with two.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-validators.py
"""
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib  # noqa: E402,F401  (puts scripts/fsm on sys.path)

import epic  # noqa: E402
import owner as O  # noqa: E402
import runindex  # noqa: E402
import slices as S  # noqa: E402
import state  # noqa: E402
import supervisor as sup  # noqa: E402
import validator  # noqa: E402

RUN_ID = "epic-900-20261221T000000Z-aaaaaa"
TARGET = "epic-900"


def result(verdict, exit_code=0, infra_kind=""):
    return {"verdict": verdict, "exit_code": exit_code, "timed_out": False,
            "duration_seconds": 1, "log_tail": "", "infra_kind": infra_kind}


class FakeDocker:
    """kill / rm_force / container_names / label of adapters.DockerCLI."""

    def __init__(self):
        self.mu = threading.Lock()
        self.killed = []
        self.removed = []
        self.events = {}          # container name -> Event that ends its run
        self.leftovers = {}       # container name -> (run_id label, status)

    def event(self, name):
        with self.mu:
            return self.events.setdefault(name, threading.Event())

    def kill(self, name):
        with self.mu:
            self.killed.append(name)
        self.event(name).set()

    def rm_force(self, name):
        self.removed.append(name)
        self.leftovers.pop(name, None)

    def container_names(self, prefix, *, label="", all_states=False):
        key, _, value = label.partition("=")
        assert key in ("", "run_id")
        return [n for n, (rid, status) in self.leftovers.items()
                if n.startswith(prefix) and (all_states or status == "running")
                and (not label or rid == value)]

    def label(self, name, key):
        assert key == "run_id"
        return self.leftovers[name][0]


class FakeLock:
    held = False

    def try_acquire(self):
        self.held = True
        return True

    def release(self):
        self.held = False


class Case(unittest.TestCase):
    max_validators = 2

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fsm-epic-validators-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.docker = FakeDocker()
        self.results = {}         # container name -> result
        self.calls = []           # run_validator calls: {"name", "log"}
        self.argvs = []           # docker_argv calls: {"name", "tmp_dir"}
        self.others = []          # live runs that wait for their first validator
        self.capacity_ok = True
        self.clones = []          # build_clone destinations
        self.during_clone = None  # called while a clone is built
        self.addCleanup(self.end_all)
        patches = [
            mock.patch.object(validator, "image_id", lambda docker: None),
            mock.patch.object(validator, "build_clone", self.build_clone),
            mock.patch.object(validator, "shared_cache", lambda image: None),
            mock.patch.object(validator, "skip_go_race", lambda repo, base, tree: False),
            mock.patch.object(validator, "docker_argv", self.docker_argv),
            mock.patch.object(validator, "run_validator", self.run_validator),
            mock.patch.object(validator, "CapacityLock", FakeLock),
            mock.patch.object(epic.runindex, "list_runs", lambda base=None: []),
            mock.patch.object(epic.runindex, "first_validator_waiting",
                              lambda runs, exclude="": list(self.others)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.run = state.RunDir(RUN_ID, base=self.tmp / "runs")
        self.run.create({"mode": "epic"})
        self.run.p("validate").mkdir(parents=True, exist_ok=True)
        self.sup = self.supervisor(self.max_validators)

    def supervisor(self, max_validators):
        s = object.__new__(epic.EpicSupervisor)
        s.run = self.run
        s.book = S.SliceBook(self.run)
        s._vals = {}
        s.max_validators = max_validators
        s._capacity_due = 0.0
        s._pending_clone = None
        s._noted = set()
        s._net_tries, s._net_due = {}, {}
        s.validated = {}
        s.x = {"develop": "d" * 40}
        s.repo = self.tmp / "repo"
        s.epic = 900
        s.name = "cfg-owner-900"
        s.params = {"base_branch": "develop", "target": TARGET}
        s.svc = types.SimpleNamespace(docker=self.docker,
                                      capacity=lambda kind="launch": (
                                          self.capacity_ok,
                                          "CAPACITY_OK:slots=1" if self.capacity_ok
                                          else "CAPACITY_FULL:cpu:slots=0"))
        s.olog = O.OwnerLog(self.run)
        s.log = lambda msg: None
        s.tooling_populate = lambda base: None
        s._stop = threading.Event()
        s._turn = None
        s.warm = self.warmer(s)
        return s

    def warmer(self, s):
        """The owner's warm calls (fsm/warm.py, where the tooling has it), with
        keep-alive and compact off; a stand-in where it does not."""
        try:
            import warm
        except ImportError:
            return types.SimpleNamespace(join=lambda timeout=None: None, tick=lambda now=None: None,
                                         turn_ended=lambda now=None: None)
        with mock.patch.dict(os.environ, {"CFGMS_FSM_OWNER_KEEPALIVE": "0",
                                          "CFGMS_FSM_OWNER_COMPACT": "0"}):
            return warm.Warmer(self.run, self.docker, s.name, lambda: None, s.log, stopped=s._stop)

    # --- the fakes -------------------------------------------------------------------
    def build_clone(self, repo, dest, *a, **k):
        self.clones.append(str(dest))
        if self.during_clone:
            self.during_clone()
        Path(dest).mkdir(parents=True, exist_ok=True)

    def docker_argv(self, name, *a, tmp_dir=None, **k):
        self.argvs.append({"name": name, "tmp_dir": tmp_dir})
        return ["run", "-d", name]

    def run_validator(self, docker, argv, name, timeout, log_path, on_started=None, flakes=None,
                      rerun_gate=None, before_rerun=None):
        self.calls.append({"name": name, "log": str(log_path)})
        if on_started:
            on_started()
        self.docker.event(name).wait(20)
        if name in self.docker.killed:
            return result("infra_error", exit_code=137, infra_kind="killed")
        return self.results.pop(name)

    def end_all(self):
        for v in list(self.sup._vals.values()):
            self.docker.event(v["name"]).set()
            v["thread"].join(5)

    # --- helpers ---------------------------------------------------------------------
    def to_validate(self, n, builds_on=0, tree=None):
        """Slice `n` in VALIDATE, with a candidate; on slice `builds_on` when given."""
        b = self.sup.book
        b.take(n, "submitted", **({"builds_on": builds_on} if builds_on else {}))
        b.take(n, "ok")
        if b.get(n).state == S.SYNC:
            b.take(n, "up_to_date")
        parent = f"{builds_on:040x}" if builds_on else "b" * 40
        b.set_candidate(n, f"{n:040x}", tree or f"{n:x}" * 40, parent)
        self.assertEqual(b.get(n).state, S.VALIDATE)

    def name(self, seq):
        return validator.container_name(TARGET, seq)

    def job_of(self, n):
        return next(v for v in self.sup._vals.values() if v["slice"] == n)

    def finish(self, n, verdict, **kw):
        """The validator of slice `n` ends with `verdict`; the supervisor collects it."""
        v = self.job_of(n)
        self.results[v["name"]] = result(verdict, **kw)
        self.docker.event(v["name"]).set()
        v["thread"].join(10)
        self.sup.collect_validation()
        return v

    def end_killed(self):
        """Every killed validator's thread ends; the supervisor collects them."""
        for v in list(self.sup._vals.values()):
            if v.get("cancelled"):
                v["thread"].join(10)
        self.sup.collect_validation()

    def recs(self, rtype):
        return [r for r in self.run.records() if r.get("type") == rtype]

    def start_all(self):
        for _ in range(4):
            self.sup.start_validation()


class TwoResults(Case):
    def test_results_arrive_in_either_order_and_each_counts_for_its_slice(self):
        for first, second in ((1, 3), (3, 1)):
            with self.subTest(first=first):
                self.setUp()
                self.to_validate(1)
                self.to_validate(3)
                self.start_all()
                self.assertEqual(sorted(v["slice"] for v in self.sup._vals.values()), [1, 3])
                self.assertEqual({v["name"] for v in self.sup._vals.values()},
                                 {self.name(1), self.name(2)})
                self.finish(first, "pass")
                self.assertNotEqual(self.sup.book.get(first).state, S.VALIDATE)
                self.assertEqual(self.sup.book.get(second).state, S.VALIDATE)
                self.assertEqual(len(self.sup._vals), 1, "the other one still runs")
                self.finish(second, "fail")
                self.assertEqual(self.sup.book.get(second).state, S.REJECTED)
                self.assertEqual([r["slice"] for r in self.recs("slice_validated")], [first])
                self.assertEqual([r["discarded"] for r in self.recs("validate")], [False, False])
                self.assertEqual(self.docker.killed, [])
                self.end_all()

    def test_no_more_than_the_limit_run_at_once(self):
        for n in (1, 3, 5):
            self.to_validate(n)
        self.start_all()
        self.assertEqual(sorted(v["slice"] for v in self.sup._vals.values()), [1, 3])
        self.finish(1, "pass")
        self.sup.start_validation()
        self.assertEqual(sorted(v["slice"] for v in self.sup._vals.values()), [3, 5])
        self.assertEqual(self.job_of(5)["seq"], 3)

    def test_each_job_has_its_own_name_log_and_temp_folder_and_it_is_removed(self):
        self.to_validate(1)
        self.to_validate(3)
        self.start_all()
        tmps = [a["tmp_dir"] for a in self.argvs]
        self.assertEqual(len(set(map(str, tmps))), 2)
        self.assertTrue(all(Path(t).is_dir() for t in tmps))
        self.assertEqual(sorted(Path(c["log"]).name for c in self.calls),
                         ["validate-1.log", "validate-2.log"])
        v = self.finish(1, "pass")
        self.assertFalse(Path(v["tmp"]).exists(), "its temp folder goes with it")
        self.assertFalse((v["vdir"] / "repo").exists())
        self.assertTrue(Path(self.job_of(3)["tmp"]).is_dir(), "the other's stays")

    def test_an_infra_error_retries_only_its_own_slice(self):
        self.to_validate(1)
        self.to_validate(3)
        self.start_all()
        self.finish(1, "infra_error", exit_code=2, infra_kind="docker")
        self.assertEqual(self.sup.book.get(1).state, S.VALIDATE)
        self.assertEqual(self.sup.book.get(1).ctx.validator_retries, 0)
        self.assertEqual(self.sup.book.get(3).ctx.validator_retries, 1)
        self.sup.start_validation()
        self.assertEqual(self.job_of(1)["seq"], 3, "slice 1 is validated again")
        self.finish(3, "pass")
        self.finish(1, "pass")
        self.assertEqual(sorted(r["slice"] for r in self.recs("slice_validated")), [1, 3])


class StaleWhileInFlight(Case):
    def land_round_one(self, n):
        """Slice `n`: round 1 published (a PR), round 2 in VALIDATE."""
        b = self.sup.book
        b.take(n, "submitted")
        b.take(n, "ok")
        b.take(n, "up_to_date")
        b.set_candidate(n, f"{n:040x}", "1" * 40, "b" * 40)
        b.take(n, "pass")
        b.take(n, "published")
        b.set_pr(n, 4242, f"feature/epic-900-slice-{n}")
        b.take(n, "checks_failed")
        b.take(n, "submitted")
        b.take(n, "ok")
        if b.get(n).state == S.SYNC:
            b.take(n, "up_to_date")
        b.set_candidate(n, "e" * 40, "2" * 40, "b" * 40)
        self.assertEqual((b.get(n).state, b.get(n).ctx.round), (S.VALIDATE, 2))

    def test_a_landing_kills_the_validation_it_made_stale(self):
        self.land_round_one(1)
        self.to_validate(3)
        self.start_all()
        v1 = self.job_of(1)
        self.sup.stake(1, "merged")            # round 1's PR merged
        self.assertEqual((self.sup.book.get(1).state, self.sup.book.get(1).reason),
                         (S.MERGED, "earlier_round_merged"))
        self.assertEqual(self.docker.killed, [v1["name"]])
        self.end_killed()
        self.assertEqual([(r["slice"], r["discarded"]) for r in self.recs("validate")], [(1, True)])
        self.assertEqual(self.sup.book.get(1).state, S.MERGED)
        self.assertEqual(self.sup.book.get(3).state, S.VALIDATE, "the other one runs on")
        self.finish(3, "pass")
        self.assertEqual([r["slice"] for r in self.recs("slice_validated")], [3])

    def test_a_reject_of_the_parent_cancels_the_stacked_validation(self):
        self.to_validate(1)
        self.to_validate(2, builds_on=1)
        self.start_all()
        v2 = self.job_of(2)
        budget = self.sup.book.get(2).ctx.round_budget
        self.finish(1, "fail")
        self.assertEqual(self.sup.book.get(1).state, S.REJECTED)
        self.assertEqual((self.sup.book.get(2).state, self.sup.book.get(2).reason),
                         (S.CARRY, "parent_rejected"))
        self.assertEqual(self.docker.killed, [v2["name"]])
        self.end_killed()
        self.assertEqual(self.sup._vals, {})
        self.assertEqual([(r["slice"], r["discarded"]) for r in self.recs("validate")],
                         [(1, False), (2, True)])
        self.assertEqual(self.recs("slice_validated"), [])
        self.assertEqual(self.sup.book.get(2).state, S.CARRY)
        self.assertEqual(self.sup.book.get(2).ctx.round_budget, budget, "no round is used")

    def test_a_stacked_pass_that_arrives_first_does_not_survive_a_reject(self):
        self.to_validate(1)
        self.to_validate(2, builds_on=1)
        self.start_all()
        self.finish(2, "pass")
        self.assertEqual(self.sup.book.get(2).state, S.WAIT_PARENT)
        self.finish(1, "fail")
        self.assertEqual((self.sup.book.get(2).state, self.sup.book.get(2).reason),
                         (S.CARRY, "parent_rejected"))
        self.assertEqual(self.docker.killed, [])

    def test_a_new_round_kills_the_validation_of_the_old_one(self):
        self.to_validate(1)
        self.to_validate(3)
        self.start_all()
        v1 = self.job_of(1)
        self.sup.stake(1, "submitted")
        self.assertEqual(self.docker.killed, [v1["name"]])
        self.end_killed()
        self.assertEqual([(r["slice"], r["discarded"]) for r in self.recs("validate")], [(1, True)])
        self.assertEqual(self.sup.book.get(1).ctx.round, 2)

    def test_a_new_round_does_not_wait_for_the_killed_validator_to_end(self):
        self.to_validate(1)
        self.sup.start_validation()
        self.sup.stake(1, "submitted")              # round 2; the round 1 validator is killed
        b = self.sup.book
        b.take(1, "ok")
        if b.get(1).state == S.SYNC:
            b.take(1, "up_to_date")
        b.set_candidate(1, "e" * 40, "2" * 40, "b" * 40)
        self.sup.start_validation()                 # the killed one is not collected yet
        self.assertEqual(sorted((v["seq"], v["round"], bool(v.get("cancelled")))
                                for v in self.sup._vals.values()),
                         [(1, 1, True), (2, 2, False)])


class StopAndResume(Case):
    def test_shutdown_kills_both(self):
        self.to_validate(1)
        self.to_validate(3)
        self.start_all()
        names = {v["name"] for v in self.sup._vals.values()}
        self.sup.clear_wakes = lambda reason: None
        with mock.patch.object(epic.owner_session, "stop", lambda docker, name: None):
            self.sup.shutdown()
        self.assertEqual(set(self.docker.killed), names)
        self.assertTrue(all(not v["thread"].is_alive() for v in self.sup._vals.values()))

    def test_an_interrupt_kills_both(self):
        self.to_validate(1)
        self.to_validate(3)
        self.start_all()
        names = {v["name"] for v in self.sup._vals.values()}

        def interrupted():
            raise sup.Interrupted(15)
        self.sup._drive = interrupted
        self.sup.clear_wakes = lambda reason: None
        with self.assertRaises(sup.Interrupted):
            self.sup.drive()
        self.assertEqual(set(self.docker.killed), names)

    def test_a_restart_removes_the_runs_validators_and_numbers_after_them(self):
        self.to_validate(1)
        self.to_validate(3)
        self.start_all()
        old = dict(self.sup._vals)
        # a crash: the supervisor is gone, its two containers still run
        self.docker.leftovers = {self.name(1): (RUN_ID, "running"),
                                 self.name(2): (RUN_ID, "running"),
                                 # exited, never collected; the one name of older code
                                 "cfg-validate-epic-900": (RUN_ID, "exited"),
                                 "cfg-validate-epic-901-v1": ("epic-901-other", "running"),
                                 "cfg-validate-epic-902-v1": ("epic-902-other", "exited")}
        (self.run.p("cache") / "tmp").mkdir()        # an older supervisor's one temp folder
        again = self.supervisor(2)
        again.remove_leftover_validators()
        self.assertEqual(sorted(self.docker.removed),
                         ["cfg-validate-epic-900", self.name(1), self.name(2)])
        self.assertEqual(sorted(self.docker.leftovers),
                         ["cfg-validate-epic-901-v1", "cfg-validate-epic-902-v1"],
                         "other runs' stay, running or exited")
        self.assertFalse((self.run.p("cache") / "tmp-v").exists())
        self.assertFalse((self.run.p("cache") / "tmp").exists())
        self.assertTrue(all(not (v["vdir"] / "repo").exists() for v in old.values()))
        for _ in range(4):
            again.start_validation()
        self.assertEqual(sorted(v["seq"] for v in again._vals.values()), [3, 4])
        self.assertEqual(sorted(v["slice"] for v in again._vals.values()), [1, 3])
        for v in old.values():                       # the old threads end
            self.docker.event(v["name"]).set()
        for v in list(again._vals.values()):
            self.docker.event(v["name"]).set()
            self.results[v["name"]] = result("pass")
            v["thread"].join(10)


class Fairness(Case):
    def test_a_second_validator_waits_while_another_run_waits_for_its_first(self):
        self.to_validate(1)
        self.to_validate(3)
        self.others = ["epic-777-x"]
        self.start_all()
        self.assertEqual([v["slice"] for v in self.sup._vals.values()], [1],
                         "the first one never waits for other runs")
        self.assertEqual(len(self.clones), 1, "no clone is built for a start that must wait")
        notes = [r.get("info", "") for r in self.recs("note")]
        self.assertTrue(any("a second validator waits" in t for t in notes), notes)
        self.others = []
        self.sup._capacity_due = 0
        self.sup.start_validation()
        self.assertEqual(sorted(v["slice"] for v in self.sup._vals.values()), [1, 3])

    def test_a_run_that_starts_to_wait_during_the_clone_build_gets_the_slot(self):
        # run Y begins to wait for its first validator while this run builds
        # the clone of its second: checked again under the capacity lock
        self.to_validate(1)
        self.to_validate(3)
        self.sup.start_validation()
        self.assertEqual(len(self.sup._vals), 1)

        def y_waits():
            self.others = ["epic-777-y"]
        self.during_clone = y_waits
        self.sup.start_validation()
        self.assertEqual([v["slice"] for v in self.sup._vals.values()], [1], "no second container")
        self.assertEqual(len(self.argvs), 1)
        self.assertIsNotNone(self.sup._pending_clone, "the built clone is kept")
        self.during_clone = None
        self.others = []
        self.sup._capacity_due = 0
        self.sup.start_validation()
        self.assertEqual(sorted(v["slice"] for v in self.sup._vals.values()), [1, 3])
        self.assertEqual(len(self.clones), 2, "the kept clone is used, not built again")

    def test_an_unreadable_run_list_holds_the_second_one(self):
        self.to_validate(1)
        self.to_validate(3)

        def broken(runs, exclude=""):
            raise OSError("no index")
        with mock.patch.object(epic.runindex, "first_validator_waiting", broken):
            self.start_all()
        self.assertEqual(len(self.sup._vals), 1)

    def test_the_host_gate_still_decides(self):
        self.to_validate(1)
        self.to_validate(3)
        self.sup.start_validation()
        self.capacity_ok = False
        self.sup._capacity_due = 0
        self.sup.start_validation()
        self.assertEqual(len(self.sup._vals), 1)


class OneValidatorPerRun(Case):
    max_validators = 1

    def test_one_at_a_time(self):
        self.to_validate(1)
        self.to_validate(3)
        self.start_all()
        self.assertEqual([v["slice"] for v in self.sup._vals.values()], [1])
        self.finish(1, "pass")
        self.sup.start_validation()
        self.assertEqual([v["slice"] for v in self.sup._vals.values()], [3])
        self.finish(3, "pass")

    def test_the_setting(self):
        for value, want in (("", 2), ("1", 1), ("3", 3), ("0", 2), ("x", 2), (" 2 ", 2)):
            with mock.patch.dict(os.environ, {epic.VALIDATORS_PER_RUN_ENV: value}):
                self.assertEqual(epic.validators_per_run(), want, repr(value))

    def outcome(self, n_validators):
        """The same three slices with 1 or 2 validators: 1 passes, 3 fails, 5
        has an infra error and then passes. Returns each slice's end state
        and round counters."""
        self.sup = self.supervisor(n_validators)
        for n in (1, 3, 5):
            self.to_validate(n)
        plan = {1: ["pass"], 3: ["fail"], 5: ["infra_error", "pass"]}
        for _ in range(10):
            self.sup.start_validation()
            for v in sorted(self.sup._vals.values(), key=lambda v: -v["slice"]):
                steps = plan[v["slice"]]
                self.finish(v["slice"], steps.pop(0))
                break
        out = {}
        for n in (1, 3, 5):
            s = self.sup.book.get(n)
            out[n] = (s.state, s.reason, s.ctx.round, s.ctx.round_budget, s.ctx.validator_retries)
        return out

    def test_rounds_and_results_are_the_same_with_one_or_two(self):
        one = self.outcome(1)
        self.setUp()
        two = self.outcome(2)
        self.assertEqual(one, two)
        self.assertEqual(one[3][0], S.REJECTED)
        self.assertEqual(one[5][4], 0, "the infra error used slice 5's retry")


class RunIndex(unittest.TestCase):
    def test_validators_running_counts_starts_without_a_result(self):
        recs = [{"type": "validate_start", "validate_seq": 1, "ts": "2026-12-21T00:00:10Z"},
                {"type": "validate_start", "validate_seq": 2, "ts": "2026-12-21T00:00:20Z"},
                {"type": "validate", "validate_seq": 1, "ts": "2026-12-21T00:01:00Z"}]
        self.assertEqual(runindex.validators_running(recs, None), 1)
        # a start before the supervisor took the lock belongs to one that is gone
        lock = runindex._ts_epoch("2026-12-21T00:00:30Z")
        self.assertEqual(runindex.validators_running(recs, lock), 0)

    def test_first_validator_waiting_lists_live_runs_with_none_running(self):
        runs = [{"run_id": "a", "mode": "epic", "validate_waiting": True, "validators_running": 0},
                {"run_id": "b", "mode": "epic", "validate_waiting": True, "validators_running": 1},
                {"run_id": "c", "mode": "epic", "validate_waiting": False, "validators_running": 0},
                {"run_id": "d", "mode": "epic", "validate_waiting": True, "validators_running": 0}]
        self.assertEqual(runindex.first_validator_waiting(runs, exclude="d"), ["a"])


class Names(unittest.TestCase):
    def test_a_validator_name_carries_its_seq(self):
        self.assertEqual(validator.container_name("epic-900", 3), "cfg-validate-epic-900-v3")
        self.assertEqual(validator.container_name("pr-7"), "cfg-validate-pr-7")

    def test_entrypoint_lines_do_not_reach_the_classifiers(self):
        tail = ("--- FAIL: TestX (0.1s)\n"
                f"{validator.ENTRYPOINT_LINE_PREFIX}2026-12-21T00:00:00Z target test ended after 9s\n"
                "make: *** [Makefile:1: test] Error 1\n")
        out = validator.without_entrypoint_lines(tail)
        self.assertNotIn(validator.ENTRYPOINT_LINE_PREFIX, out)
        self.assertIn("--- FAIL: TestX", out)
        self.assertIn("make: ***", out)


if __name__ == "__main__":
    unittest.main()
