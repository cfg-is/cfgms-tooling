#!/usr/bin/env python3
"""
Tests: the FSM supervisor wired into the pipeline (DESIGN.md §11-§13, PR 3).

  * runindex: run classification (done / live / hung / starting / crashed),
    launch-status tokens, unfinished-run lookup, capacity reservations,
    protected session dirs, and a GC that removes only finished runs
  * supervisor --lease-handoff: a handed-off lease is released on REFUSED
  * po-act.sh dispatch / dispatch-fix / resolve-conflict / dispatch --branch:
    one launch path (the supervisor, detached), the image staleness gate
    (refuses, never rebuilds), the Dependencies gate, the unfinished-run gate,
    the PR -> project item lookup, and the exit-code contract (deferral 0 with
    DISPATCH_DEFERRED, creds 10, refusal 3, lock busy 4, interrupted 75)
  * the run writes the ledger records and the manifest; agent_launched is the
    liveness record; dispatch status / resume go through po-act.sh
  * agent-dispatch.sh: launch / launch-generic removed, fsm-status lists runs,
    capacity reserves a slot per in-flight run, cleanup keeps an unfinished
    run's containers and reaps validators of finished runs

Everything runs against the fixture repo and the fakes in fsm_fakes/: no real
docker, claude or GitHub, and no host runs dir.

Run: python3 .claude/tooling/scripts/tests/test-fsm-integration.py
"""
import fcntl
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib as L  # noqa: E402

import runindex  # noqa: E402
import workkey  # noqa: E402
import state as statemod  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)

POACT = L.TOOLING / "scripts" / "po-act.sh"
DISPATCH = L.TOOLING / "scripts" / "agent-dispatch.sh"
RUNINDEX = L.FSM / "runindex.py"
BRANCH = "feature/story-42-agent"
GOOD = [{"op": "write", "path": "src/new.go", "content": "package src\n"}]


def make_run(base, run_id, params, transitions=(), done=False, age=0.0, heartbeat=None):
    r = statemod.RunDir(run_id, base=base)
    r.create(dict({"mode": "issue", "target": "42", "key": "story-42"}, **params))
    for frm, event, to in transitions:
        r.append("transition", frm=frm, event=event, to=to, kind="", reason="")
    if done:
        r.append("terminal_done", state=transitions[-1][2] if transitions else "FAILED")
    if heartbeat is not None:
        r.p("heartbeat").write_text(f"{int(time.time() - heartbeat)}\n")
    if age:
        old = time.time() - age
        for f in ("run.json", "state.jsonl"):
            os.utime(r.p(f), (old, old))
    return r


class Held:
    """Hold a run's lock from this process, as a live supervisor would."""

    def __init__(self, run):
        self.fd = os.open(run.p("lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)

    def release(self):
        os.close(self.fd)


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def make_waiting_epic(base, run_id, records, age=7200.0, lock_age=None):
    """A live epic run (lock held, fresh heartbeat) with no container, as one
    resumed after a host reboot that waits for a pull request signal.
    `records`: (type, fields, age in seconds) appended after the PREPARE ->
    OWNER transition, which is `age` old, as are run.json and the lock file
    (`lock_age` when given: the supervisor took the lock then). Returns
    (RunDir, Held): the caller releases the Held."""
    epic = {"mode": "epic", "target": "epic-901", "epic": 901, "key": "epic-901"}
    r = statemod.RunDir(run_id, base=base)
    r.create(epic)
    now = time.time()
    r.append("transition", frm="PREPARE", event="gates_ok", to="OWNER", kind="", reason="")
    for typ, fields, _age in records:
        r.append(typ, **fields)
    ages = [age] + [a for _t, _f, a in records]
    lines = []
    for rec, a in zip(r.records(), ages):
        if a is not None:
            rec["ts"] = _iso(now - a) if isinstance(a, (int, float)) else a
        lines.append(json.dumps(rec))
    r.state_file.write_text("\n".join(lines) + "\n")
    r.p("heartbeat").write_text(f"{int(now)}\n")
    h = Held(r)
    old = now - age
    os.utime(r.p("run.json"), (old, old))
    lk = now - (age if lock_age is None else lock_age)
    os.utime(r.p("lock"), (lk, lk))
    return r, h


class TestRunIndex(unittest.TestCase):
    def setUp(self):
        self.root = Path(L.tempfile.mkdtemp(prefix="fsm-idx-"))
        self.base = self.root / "runs"
        # gc prunes the validator shared cache: never the host's real one
        self._vhome = os.environ.get("CFGMS_VALIDATOR_HOME")
        os.environ["CFGMS_VALIDATOR_HOME"] = str(self.root / "validator-home")

    def tearDown(self):
        if self._vhome is None:
            os.environ.pop("CFGMS_VALIDATOR_HOME", None)
        else:
            os.environ["CFGMS_VALIDATOR_HOME"] = self._vhome
        L.shutil.rmtree(self.root, ignore_errors=True)

    def test_classification(self):
        done = make_run(self.base, "story-1-a", {"key": "story-1"},
                        [("PREPARE", "gates_ok", "AGENT"), ("AGENT", "error", "FAILED")], done=True)
        live = make_run(self.base, "story-2-a", {"key": "story-2"}, [("PREPARE", "gates_ok", "AGENT")],
                        heartbeat=5)
        hung = make_run(self.base, "story-3-a", {"key": "story-3"}, [("PREPARE", "gates_ok", "AGENT")],
                        heartbeat=4000)
        make_run(self.base, "story-4-a", {"key": "story-4"})
        make_run(self.base, "story-5-a", {"key": "story-5"}, [("PREPARE", "gates_ok", "VALIDATE")],
                 age=3600, heartbeat=3600)
        h1, h2 = Held(live), Held(hung)
        try:
            got = {r["run_id"]: r["status"] for r in runindex.list_runs(self.base)}
        finally:
            h1.release()
            h2.release()
        self.assertEqual(got, {"story-1-a": "done", "story-2-a": "live", "story-3-a": "hung",
                               "story-4-a": "starting", "story-5-a": "crashed"})
        self.assertTrue(done.exists())

    def test_launch_status_tokens(self):
        make_run(self.base, "a", {}, [])
        make_run(self.base, "b", {}, [("PREPARE", "gates_ok", "AGENT")])
        r = make_run(self.base, "c", {}, [("PREPARE", "gates_ok", "AGENT")])
        r.append("agent_launched", container="cfg-agent-42", kind="implement", seq=1)
        make_run(self.base, "d", {"mode": "resolve-conflict", "target": "7"},
                 [("PREPARE", "gates_ok", "SYNC")])
        rr = make_run(self.base, "e", {}, [])
        rr.append("transition", frm="PREPARE", event="gate_refused", to="REFUSED", kind="",
                  reason="untrusted_author")
        got = {k: runindex.launch_status(k, base=self.base) for k in "abcde"}
        self.assertEqual(got, {"a": "PREPARE", "b": "GATES_OK", "c": "LAUNCHED:cfg-agent-42",
                               "d": "AGENTLESS:SYNC", "e": "TERMINAL:REFUSED:untrusted_author"})
        # an epic run: OWNER is "gates passed", then the owner container
        epic = {"mode": "epic", "target": "epic-900", "epic": 900, "key": "epic-900"}
        ro = make_run(self.base, "f", epic, [("PREPARE", "gates_ok", "OWNER")])
        self.assertEqual(runindex.launch_status("f", base=self.base), "GATES_OK")
        ro.append("agent_launched", container="cfg-owner-900", kind="owner", seq=1)
        self.assertEqual(runindex.launch_status("f", base=self.base), "LAUNCHED:cfg-owner-900")
        self.assertEqual(runindex.describe("f", base=self.base)["container"], "cfg-owner-900")
        self.assertEqual(runindex.container_for("epic", "epic-900"), "")

    def test_a_crashed_epic_run_stays_resumable_for_as_long_as_its_work_is_kept(self):
        day = 24 * 3600
        make_run(self.base, "epic-crashed", {"mode": "epic", "target": "epic-901", "epic": 901,
                                             "key": "epic-901"},
                 [("PREPARE", "gates_ok", "OWNER")], age=3 * day)
        make_run(self.base, "story-crashed", {"key": "story-7"}, [("PREPARE", "gates_ok", "AGENT")],
                 age=3 * day)
        got = {r["run_id"]: r["status"] for r in runindex.list_runs(self.base)}
        self.assertEqual(got, {"epic-crashed": "crashed", "story-crashed": "abandoned"})
        self.assertEqual([r["run_id"] for r in runindex.find_unfinished(runindex.list_runs(self.base),
                                                                        key="epic-901")], ["epic-crashed"])
        import time as _t
        late = {r["run_id"]: r["status"] for r in runindex.list_runs(self.base, now=_t.time() + 12 * day)}
        self.assertEqual(late["epic-crashed"], "abandoned")

    def test_gc_keeps_a_failed_epic_run_longer(self):
        epic = {"mode": "epic", "target": "epic-900", "epic": 900, "key": "epic-900"}
        day = 24 * 3600
        failed = make_run(self.base, "epic-failed", epic, [("PREPARE", "gates_ok", "OWNER"),
                                                            ("OWNER", "failed", "FAILED")],
                          done=True, age=3 * day)
        (failed.path / "A").mkdir()
        (failed.path / "A" /"unpublished.go").write_text("package x\n")
        (failed.path / "cache").mkdir()
        reported = make_run(self.base, "epic-reported", epic, [("PREPARE", "gates_ok", "OWNER"),
                                                                ("OWNER", "done", "REPORT")],
                            done=True, age=3 * day)
        story = make_run(self.base, "story-failed", {"key": "story-1"},
                         [("PREPARE", "gates_ok", "AGENT"), ("AGENT", "error", "FAILED")],
                         done=True, age=3 * day)
        lines = runindex.gc(base=self.base)
        self.assertTrue((failed.path / "A" /"unpublished.go").exists())      # the only copy of the work
        self.assertFalse((failed.path / "cache").exists())
        self.assertFalse(reported.path.exists())
        self.assertFalse(story.path.exists())
        self.assertIn("CLEANED:fsm-run-cache:epic-failed:FAILED", lines)
        # ... and not for ever: past the retention the workspace goes. The
        # epic's last run ended FAILED, so its records and logs stay for orc's
        # diagnosis (retry_rule.retained_run_ids, canon
        # 2026-12-05-retry-with-a-reason-not-by-count)
        import time as _t
        self.assertIn("CLEANED:fsm-run-workspace:epic-failed:FAILED",
                      runindex.gc(base=self.base, now=_t.time() + 15 * day))
        self.assertFalse((failed.path / "A").exists())
        self.assertTrue((failed.path / "run.json").exists())
        # a later run of the epic that does not end FAILED releases it
        make_run(self.base, "epic-again", epic, [("PREPARE", "gates_ok", "OWNER"),
                                                 ("OWNER", "done", "REPORT")], done=True)
        self.assertIn("CLEANED:fsm-run:epic-failed:FAILED",
                      runindex.gc(base=self.base, now=_t.time() + 15 * day))
        self.assertEqual(runindex.launch_status("missing", base=self.base), "NOREC")

    def test_find_unfinished_and_reserved(self):
        make_run(self.base, "story-9-done", {"key": "story-9", "lease_key": "story-PVTI_9",
                                            "item_id": "PVTI_9"},
                 [("PREPARE", "gates_ok", "AGENT"), ("AGENT", "error", "FAILED")], done=True)
        crashed = make_run(self.base, "story-9-crashed", {"key": "story-9", "lease_key": "story-PVTI_9",
                                                          "item_id": "PVTI_9"},
                           [("PREPARE", "gates_ok", "AGENT")], age=3600)
        runs = runindex.list_runs(self.base)
        self.assertEqual([r["run_id"] for r in runindex.find_unfinished(runs, key="story-PVTI_9")],
                         ["story-9-crashed"])
        self.assertEqual([r["run_id"] for r in runindex.find_unfinished(runs, item_id="PVTI_9")],
                         ["story-9-crashed"])
        self.assertEqual(runindex.find_unfinished(runs, key="story-10"), [])
        live = make_run(self.base, "pr-5-live", {"mode": "fix-pr", "target": "5", "key": "pr-5"},
                        [("PREPARE", "gates_ok", "VALIDATE")], heartbeat=1)
        h = Held(live)
        try:
            env = dict(os.environ, CFGMS_FSM_RUNS_DIR=str(self.base))
            env.pop("CFGMS_FSM_RUN_ID", None)
            out = lambda *a, **e: subprocess.run([sys.executable, str(RUNINDEX), "reserved", *a],
                                                 capture_output=True, text=True,
                                                 env=dict(env, **e)).stdout.strip()
            self.assertEqual(out(), "1", "an in-flight run with no running container reserves a slot")
            self.assertEqual(out("--running-run-ids", "pr-5-live"), "0",
                             "a run whose container is running is already counted")
            self.assertEqual(out(CFGMS_FSM_RUN_ID="pr-5-live"), "0",
                             "the asking run does not reserve a slot for itself")
        finally:
            h.release()
        self.assertEqual(crashed.run_id, "story-9-crashed")

    def reserved_out(self, *args, **extra):
        env = dict(os.environ, CFGMS_FSM_RUNS_DIR=str(self.base))
        for k in ("CFGMS_FSM_RUN_ID", "CFGMS_AGENT_MEM_WARMUP_SECONDS"):
            env.pop(k, None)
        p = subprocess.run([sys.executable, str(RUNINDEX), "reserved", *args],
                           capture_output=True, text=True, env=dict(env, **extra))
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def test_idle_run_holds_no_reservation(self):
        # An epic run that waits for an outside signal: nothing moved for 2 h,
        # only lease renewals and notes since. It starts no container until a
        # signal comes, so it holds neither a slot nor a memory burst.
        _r, h = make_waiting_epic(self.base, "epic-901-idle", [
            ("owner_turn_end", {"turn": 1, "kind": "first", "ok": True}, 7000),
            ("lease", {"renewed": "RENEWED:epic-901"}, 60),
            ("note", {"interrupted": "SIGTERM"}, 30),
            ("note", {"warning": "signals not read"}, 1),
        ])
        try:
            self.assertEqual(self.reserved_out(), "0",
                             "lease and note records are not activity: an idle run reserves nothing")
            d = runindex.describe("epic-901-idle", base=self.base)
            self.assertEqual(d["status"], "live")
            self.assertTrue(d["idle"])
            # the window is CFGMS_AGENT_MEM_WARMUP_SECONDS
            self.assertEqual(self.reserved_out(CFGMS_AGENT_MEM_WARMUP_SECONDS="10800"), "1")
            self.assertEqual(self.reserved_out(CFGMS_AGENT_MEM_WARMUP_SECONDS="nan"), "0",
                             "an invalid window uses the default, 600 s")
            self.assertEqual(self.reserved_out(CFGMS_AGENT_MEM_WARMUP_SECONDS="0"), "0")
        finally:
            h.release()

    def test_validator_waiting_for_capacity_keeps_its_reservation(self):
        # A slice entered VALIDATE 2 h ago and its validator waits for
        # capacity: the run writes only notes. Idle, but it keeps its slot, so
        # new owners do not take the slot its validator needs.
        to_validate = ("slice_transition", {"slice": 1, "round": 1, "frm": "SYNC", "event": "rebased",
                                            "to": "VALIDATE", "wake": False}, 7000)
        waiting = [to_validate,
                   ("note", {"info": "slice 1: validator waits for capacity (CAPACITY_FULL)"}, 6990),
                   ("lease", {"renewed": "x"}, 60)]
        _r, h = make_waiting_epic(self.base, "epic-901-vwait", waiting)
        try:
            d = runindex.describe("epic-901-vwait", base=self.base)
            self.assertTrue(d["idle"])
            self.assertTrue(d["validate_waiting"])
            self.assertEqual(self.reserved_out(), "1",
                             "a validator waiting for capacity keeps the run's reservation")
            self.assertEqual(self.reserved_out(CFGMS_FSM_RUN_ID="epic-901-vwait"), "0",
                             "the waiting run's own capacity check does not count itself")
            self.assertEqual(self.reserved_out("--running-run-ids", "epic-901-vwait"), "0")
        finally:
            h.release()
        L.shutil.rmtree(self.base / "epic-901-vwait")
        # the validator started: the slot is counted as running (its
        # container), the idle run reserves nothing more
        _r, h = make_waiting_epic(self.base, "epic-901-vstart", waiting + [
            ("validate_start", {"slice": 1, "round": 1, "validate_seq": 1}, 6900),
            ("lease", {"renewed": "x"}, 30)])
        try:
            self.assertFalse(runindex.describe("epic-901-vstart", base=self.base)["validate_waiting"])
            self.assertEqual(self.reserved_out(), "0")
        finally:
            h.release()
        L.shutil.rmtree(self.base / "epic-901-vstart")
        # a hung run (lock held, heartbeat stale) does not keep the slot for
        # a validator that may never start
        r, h = make_waiting_epic(self.base, "epic-901-vhung", waiting)
        try:
            r.p("heartbeat").write_text(f"{int(time.time() - 3600)}\n")
            d = runindex.describe("epic-901-vhung", base=self.base)
            self.assertEqual(d["status"], "hung")
            self.assertFalse(d["validate_waiting"])
            self.assertEqual(self.reserved_out(), "0")
        finally:
            h.release()
        L.shutil.rmtree(self.base / "epic-901-vhung")
        # a validate_start of an earlier round does not start this round's
        # validator; one written before the supervisor took the lock (a
        # resume) belongs to a supervisor that is gone
        round2 = ("slice_transition", dict(to_validate[1], round=2), 7000)
        for name, recs, lock_age in [
                ("oldround", [("validate_start", {"slice": 1, "round": 1}, 7100), round2], None),
                ("resumed", waiting + [("validate_start", {"slice": 1, "round": 1}, 6900)], 3000)]:
            with self.subTest(name):
                rid = f"epic-901-{name}"
                _r, h = make_waiting_epic(self.base, rid, recs, lock_age=lock_age)
                try:
                    self.assertTrue(runindex.describe(rid, base=self.base)["validate_waiting"])
                    self.assertEqual(self.reserved_out(), "1")
                finally:
                    h.release()
                    L.shutil.rmtree(self.base / rid)

    def test_recently_moved_run_keeps_its_reservation(self):
        for name, rec in [("transition", ("transition", {"frm": "OWNER", "event": "x", "to": "OWNER"}, 120)),
                          ("turn", ("owner_turn_end", {"turn": 2, "kind": "wake", "ok": True}, 120)),
                          ("slice", ("slice_transition", {"slice": 1, "frm": "LANDING", "event": "merged",
                                                          "to": "MERGED", "wake": False}, 120)),
                          ("validate", ("validate_start", {"slice": 1, "round": 1}, 120)),
                          ("container", ("agent_launched", {"container": "cfg-owner-901"}, 120)),
                          ("event", ("owner_event", {"id": 3, "text": "checks failed"}, 120))]:
            with self.subTest(name):
                rid = f"epic-901-{name}"
                _r, h = make_waiting_epic(self.base, rid, [rec, ("lease", {"renewed": "x"}, 5)])
                try:
                    self.assertEqual(self.reserved_out(), "1", f"{name} inside the window reserves")
                    self.assertEqual(self.reserved_out("--running-run-ids", rid), "0",
                                     "a run whose container runs is counted as running, not reserved")
                finally:
                    h.release()
                    L.shutil.rmtree(self.base / rid)

    def test_resumed_run_reserves_inside_the_window(self):
        # the supervisor took the run lock 2 min ago (a resume): it may go on
        # from a state between containers before it records anything
        _r, h = make_waiting_epic(self.base, "epic-901-resumed",
                                  [("lease", {"renewed": "x"}, 60)], lock_age=120)
        try:
            self.assertEqual(self.reserved_out(), "1")
        finally:
            h.release()

    def test_unreadable_activity_keeps_the_reservation(self):
        # a record whose time cannot be read is taken as recent
        _r, h = make_waiting_epic(self.base, "epic-901-badts",
                                  [("owner_turn_end", {"turn": 1}, "yesterday")])
        try:
            self.assertEqual(self.reserved_out(), "1")
        finally:
            h.release()
        L.shutil.rmtree(self.base / "epic-901-badts")
        # a state file that cannot be read at all
        r, h = make_waiting_epic(self.base, "epic-901-unreadable", [])
        try:
            r.state_file.unlink()
            r.state_file.mkdir()            # open() fails, also as root
            self.assertEqual(self.reserved_out(), "1")
            d = runindex.describe("epic-901-unreadable", base=self.base)
            self.assertTrue(d["state_unreadable"])
            self.assertFalse(d["idle"])
            self.assertEqual(d["status"], "live")
        finally:
            h.release()

    def test_gc_never_removes_a_run_whose_state_cannot_be_read(self):
        # an old, unlocked run with an undecodable state file is "crashed",
        # never aged into "abandoned", so gc leaves it for a person
        r = make_run(self.base, "story-77-torn", {"key": "story-77", "target": "77"},
                     [("PREPARE", "gates_ok", "AGENT")])
        r.state_file.write_bytes(r.state_file.read_bytes() + b'{"seq":2,"ts":"\xe2\x82')
        old = time.time() - 30 * 86400
        for f in ("run.json", "state.jsonl"):
            os.utime(r.p(f), (old, old))
        d = runindex.describe("story-77-torn", base=self.base)
        self.assertTrue(d["state_unreadable"])
        self.assertEqual(d["status"], "crashed")
        runindex.gc(base=self.base)
        self.assertTrue((self.base / "story-77-torn").is_dir())

    def test_gc_removes_only_finished_runs(self):
        old_done = make_run(self.base, "story-1-old", {"key": "story-1"},
                            [("PREPARE", "gates_ok", "AGENT"), ("AGENT", "error", "FAILED")],
                            done=True, age=48 * 3600)
        new_done = make_run(self.base, "story-2-new", {"key": "story-2"},
                            [("PREPARE", "gates_ok", "AGENT"), ("AGENT", "error", "FAILED")], done=True)
        crashed = make_run(self.base, "story-3-crashed", {"key": "story-3", "target": "3"},
                           [("PREPARE", "gates_ok", "AGENT")], age=12 * 3600)
        live = make_run(self.base, "story-4-live", {"key": "story-4", "target": "4"},
                        [("PREPARE", "gates_ok", "AGENT")], heartbeat=1, age=48 * 3600)
        old_done.register_active("story-1")
        live.register_active("story-4")
        trust = self.root / "trust"
        old = time.time() - 48 * 3600
        for name in ("fsm/cfg-agent-4-1", "fsm/cfg-agent-99-1", "fsm/cfg-agent-3-1",
                     "cfg-agent-review-pr-5", "cfg-agent-interactive-x"):
            (trust / name).mkdir(parents=True)
            os.utime(trust / name, (old, old))
        h = Held(live)
        try:
            lines = runindex.gc(self.base, retention_hours=24, trust_retention_hours=24,
                                trust_base=trust)
        finally:
            h.release()
        self.assertIn("CLEANED:fsm-run:story-1-old:FAILED", lines)
        self.assertFalse(old_done.path.exists())
        for kept in (new_done, crashed, live):
            self.assertTrue(kept.path.exists(), kept.run_id)
        self.assertIn("CLEANED:fsm-active:story-1", lines)
        self.assertTrue((self.base / "active" / "story-4").exists())
        self.assertFalse((trust / "fsm" / "cfg-agent-99-1").exists())
        self.assertTrue((trust / "fsm" / "cfg-agent-4-1").exists(), "an in-flight run's trust dir is kept")
        self.assertTrue((trust / "fsm" / "cfg-agent-3-1").exists(), "a crashed run's trust dir is kept")
        for other in ("cfg-agent-review-pr-5", "cfg-agent-interactive-x"):
            self.assertTrue((trust / other).exists(), f"non-FSM trust dir {other} is never touched")

    def _plant_cache(self, run):
        c = run.p("cache")
        (c / "go-build" / "ab").mkdir(parents=True)
        (c / "go-build" / "ab" / "entry-d").write_text("x" * 100)
        ro = c / "tmp" / "mod" / "dep@v1"
        ro.mkdir(parents=True)
        (ro / "dep.go").write_text("package dep\n")
        os.chmod(ro / "dep.go", 0o444)
        os.chmod(ro, 0o555)
        os.chmod(ro.parent, 0o555)
        return c

    def test_gc_drops_cache_of_finished_retained_runs_only(self):
        fin = [("PREPARE", "gates_ok", "AGENT"), ("AGENT", "error", "FAILED")]
        done = make_run(self.base, "story-1-done", {"key": "story-1"}, fin, done=True)
        aband = make_run(self.base, "story-2-ab", {"key": "story-2"}, [("PREPARE", "gates_ok", "AGENT")])
        aband.append("abandoned", reason="story_closed", state="AGENT")
        aband.append("terminal_done", state="ABANDONED")
        crashed = make_run(self.base, "story-3-crashed", {"key": "story-3", "target": "3"},
                           [("PREPARE", "gates_ok", "VALIDATE")], age=3600, heartbeat=3600)
        live = make_run(self.base, "story-4-live", {"key": "story-4", "target": "4"},
                        [("PREPARE", "gates_ok", "VALIDATE")], heartbeat=1)
        hung = make_run(self.base, "story-5-hung", {"key": "story-5", "target": "5"},
                        [("PREPARE", "gates_ok", "VALIDATE")], heartbeat=4000)
        starting = make_run(self.base, "story-6-start", {"key": "story-6", "target": "6"})
        # done, but its (re-driven) supervisor still holds the lock
        locked_done = make_run(self.base, "story-7-lockdone", {"key": "story-7"}, fin, done=True)
        runs = (done, aband, crashed, live, hung, starting, locked_done)
        caches = {r.run_id: self._plant_cache(r) for r in runs}
        held = [Held(live), Held(hung), Held(locked_done)]
        try:
            statuses = {r["run_id"]: r["status"] for r in runindex.list_runs(self.base)}
            dry = runindex.gc(self.base, retention_hours=24, trust_base=self.root / "trust",
                              dry_run=True)
            self.assertTrue(caches["story-1-done"].exists(), "dry run removes nothing")
            lines = runindex.gc(self.base, retention_hours=24, trust_base=self.root / "trust")
        finally:
            for h in held:
                h.release()
        self.assertEqual(statuses, {"story-1-done": "done", "story-2-ab": "abandoned",
                                    "story-3-crashed": "crashed", "story-4-live": "live",
                                    "story-5-hung": "hung", "story-6-start": "starting",
                                    "story-7-lockdone": "done"})
        want = ["CLEANED:fsm-run-cache:story-1-done:FAILED",
                "CLEANED:fsm-run-cache:story-2-ab:ABANDONED"]
        self.assertEqual([l for l in lines if "fsm-run-cache" in l], want)
        self.assertEqual([l for l in dry if "fsm-run-cache" in l], want)
        for rid in ("story-1-done", "story-2-ab"):
            self.assertFalse(os.path.lexists(caches[rid]), rid)
            rd = self.base / rid
            self.assertTrue((rd / "state.jsonl").is_file() and (rd / "run.json").is_file(),
                            "a retained run dir keeps everything but cache/")
        for rid in ("story-3-crashed", "story-4-live", "story-5-hung", "story-6-start",
                    "story-7-lockdone"):
            self.assertTrue((caches[rid] / "tmp" / "mod" / "dep@v1" / "dep.go").is_file(), rid)
            self.assertTrue((caches[rid] / "go-build" / "ab" / "entry-d").is_file(), rid)
        for rid in caches:   # let tearDown remove the read-only trees
            for d in (caches[rid] / "tmp" / "mod", caches[rid] / "tmp" / "mod" / "dep@v1"):
                if d.exists():
                    os.chmod(d, 0o755)

    def test_abandon_drops_cache(self):
        r = make_run(self.base, "story-8-crashed", {"key": "story-8", "target": "8"},
                     [("PREPARE", "gates_ok", "VALIDATE")], age=3600)
        cache = self._plant_cache(r)
        env = dict(os.environ, CFGMS_FSM_RUNS_DIR=str(self.base))
        p = subprocess.run([sys.executable, str(L.SUPERVISOR), "abandon", r.run_id,
                            "--reason", "story_closed"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"FSM_ABANDONED:{r.run_id}:story_closed", p.stdout)
        self.assertFalse(os.path.lexists(cache))
        notes = [x for x in r.records() if x.get("type") == "note" and "cache_dropped" in x]
        self.assertEqual([n["cache_dropped"] for n in notes], [True])
        self.assertTrue(r.p("state.jsonl").is_file())

    def _shared_root(self, now):
        """A temp validator root whose shared/ holds an old generation, a
        fresh one and an old one with no .last-used. Returns (root, gens,
        expected bytes of each removable generation)."""
        vroot = self.root / "vroot"
        shared = vroot / "shared"
        old_t = now - 7 * 3600            # past the 6h keep time
        new_t = now - 1 * 3600            # inside it
        gens = {"old": shared / "20261201-aaaaaaaaaaaa",
                "fresh": shared / "20261213-bbbbbbbbbbbb",
                "nostamp": shared / "20261130-cccccccccccc"}
        for key, g in gens.items():
            (g / "go-build" / "ab").mkdir(parents=True)
            (g / "go-build" / "ab" / "entry").write_text("x" * (100 if key == "old" else 40))
            (g / "staticcheck").mkdir()
        (gens["old"] / ".last-used").write_text("123")
        os.utime(gens["old"] / ".last-used", (old_t, old_t))
        (gens["fresh"] / ".last-used").write_text("456")
        os.utime(gens["fresh"] / ".last-used", (new_t, new_t))
        os.utime(gens["nostamp"], (old_t, old_t))
        return vroot, gens, {gens["old"].name: 103, gens["nostamp"].name: 40}

    def test_gc_prunes_validator_shared_generations_idle_past_keep_time(self):
        now = time.time()
        vroot, gens, want = self._shared_root(now)
        lines = runindex.gc(self.base, now=now, trust_base=self.root / "trust", validator_root=vroot)
        self.assertFalse(os.path.lexists(gens["old"]))
        self.assertFalse(os.path.lexists(gens["nostamp"]))
        self.assertEqual((gens["fresh"] / "go-build" / "ab" / "entry").read_text(), "x" * 40)
        self.assertTrue((gens["fresh"] / ".last-used").is_file())
        got = sorted(l for l in lines if l.startswith("CLEANED:validator-shared:"))
        self.assertEqual(got, sorted(f"CLEANED:validator-shared:{n}:{b}" for n, b in want.items()))

    def test_gc_dry_run_reports_validator_shared_generations_and_removes_none(self):
        now = time.time()
        vroot, gens, want = self._shared_root(now)
        lines = runindex.gc(self.base, now=now, trust_base=self.root / "trust", validator_root=vroot,
                            dry_run=True)
        got = sorted(l for l in lines if l.startswith("CLEANED:validator-shared:"))
        self.assertEqual(got, sorted(f"CLEANED:validator-shared:{n}:{b}" for n, b in want.items()))
        for g in gens.values():
            self.assertTrue((g / "go-build" / "ab" / "entry").is_file(), g.name)

    def test_gc_never_follows_a_symlink_in_validator_shared(self):
        now = time.time()
        old_t = now - 7 * 3600
        vroot = self.root / "vroot"
        (vroot / "shared").mkdir(parents=True)
        outside = self.root / "outside"
        (outside / "go-build").mkdir(parents=True)
        (outside / "go-build" / "keep").write_text("host data")
        (outside / ".last-used").write_text("1")
        for p in (outside / ".last-used", outside / "go-build", outside):
            os.utime(p, (old_t, old_t))
        link = vroot / "shared" / "20261201-dddddddddddd"
        os.symlink(outside, link)
        # an old generation holding a link to the same host folder: the link
        # goes with the generation, the folder it points at stays
        gen = vroot / "shared" / "20261201-eeeeeeeeeeee"
        gen.mkdir()
        os.symlink(outside, gen / "go-build")
        os.utime(gen, (old_t, old_t), follow_symlinks=False)
        for dry in (True, False):
            lines = runindex.gc(self.base, now=now, trust_base=self.root / "trust",
                                validator_root=vroot, dry_run=dry)
            shared = [l for l in lines if l.startswith("CLEANED:validator-shared:")]
            self.assertEqual(shared, [f"CLEANED:validator-shared:{gen.name}:0"], dry)
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.readlink(link), str(outside))
        self.assertFalse(os.path.lexists(gen))
        self.assertEqual((outside / "go-build" / "keep").read_text(), "host data")
        self.assertEqual((outside / ".last-used").read_text(), "1")
        self.assertEqual(sorted(os.listdir(outside)), [".last-used", "go-build"])

    def test_gc_leaves_a_symlinked_validator_shared_folder_alone(self):
        now = time.time()
        old_t = now - 7 * 3600
        target = self.root / "elsewhere"
        (target / "20261201-ffffffffffff" / "go-build").mkdir(parents=True)
        os.utime(target / "20261201-ffffffffffff", (old_t, old_t))
        vroot = self.root / "vroot"
        vroot.mkdir()
        os.symlink(target, vroot / "shared")
        lines = runindex.gc(self.base, now=now, trust_base=self.root / "trust", validator_root=vroot)
        self.assertEqual([l for l in lines if "validator-shared" in l], [])
        self.assertTrue((target / "20261201-ffffffffffff" / "go-build").is_dir())

    def test_gc_without_validator_shared_folder_is_quiet(self):
        lines = runindex.gc(self.base, trust_base=self.root / "trust",
                            validator_root=self.root / "no-such-root")
        self.assertEqual([l for l in lines if "validator-shared" in l], [])
        self.assertFalse((self.root / "no-such-root").exists())

    def test_protected_session_dirs(self):
        live = make_run(self.base, "story-4-live", {"key": "story-4"}, [("PREPARE", "gates_ok", "AGENT")],
                        heartbeat=1)
        make_run(self.base, "story-5-done", {"key": "story-5"},
                 [("PREPARE", "gates_ok", "AGENT"), ("AGENT", "error", "FAILED")], done=True)
        sess = self.root / "sessions"
        make_run(self.base, "story-7-crashed", {"key": "story-7"}, [("PREPARE", "gates_ok", "AGENT")],
                 age=3600)
        for name, rid in (("cfg-agent-4-1", "story-4-live"), ("cfg-agent-5-1", "story-5-done"),
                          ("cfg-agent-6", None), ("cfg-agent-7-1", "story-7-crashed")):
            (sess / name).mkdir(parents=True)
            (sess / name / "meta.json").write_text(json.dumps({"run_id": rid} if rid else {}))
        h = Held(live)
        try:
            got = runindex.protected_session_dirs(runindex.list_runs(self.base), sessions_base=sess)
        finally:
            h.release()
        self.assertEqual(got, ["cfg-agent-4-1", "cfg-agent-7-1"])


class TestPreflight(unittest.TestCase):
    """po-cycle-preflight.py: unfinished FSM runs and pr-<N> leases are in flight."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "pf_int", str(L.TOOLING / "scripts" / "po-cycle-preflight.py"))
        cls.pf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.pf)

    def setUp(self):
        self.root = Path(L.tempfile.mkdtemp(prefix="fsm-pf-"))
        self.base = self.root / "runs"

    def tearDown(self):
        L.shutil.rmtree(self.root, ignore_errors=True)

    def test_run_view_in_flight_and_resumable(self):
        live = make_run(self.base, "story-42-live", {"key": "story-42", "issue": 42, "item_id": "PVTI_42",
                                                     "lease_key": "story-PVTI_42"},
                        [("PREPARE", "gates_ok", "VALIDATE")], heartbeat=1)
        live.append("agent_launched", container="cfg-agent-42", kind="implement", seq=1)
        make_run(self.base, "pr-7-crashed", {"mode": "fix-pr", "target": "7", "key": "pr-7", "pr": 7,
                                             "lease_key": "pr-7"},
                 [("PREPARE", "gates_ok", "AGENT")], age=3600)
        make_run(self.base, "pr-8-crashed", {"mode": "fix-pr", "target": "8", "key": "pr-8", "pr": 8,
                                             "lease_key": "pr-8"},
                 [("PREPARE", "gates_ok", "AGENT")], age=3600)
        make_run(self.base, "story-9-done", {"key": "story-9", "issue": 9},
                 [("PREPARE", "gates_ok", "AGENT"), ("AGENT", "error", "FAILED")], done=True)
        h = Held(live)
        try:
            runs = runindex.list_runs(self.base)
        finally:
            h.release()
        rows = [("pr-7", "otherhost", False), ("pr-8", "me", False), ("pr-99", "otherhost", False),
                ("pr-100", "otherhost", True), ("story-PVTI_42", "me", False)]
        view = self.pf.fsm_run_view(runs, rows, host="me")
        self.assertEqual([e["run_id"] for e in view["in_flight"]], ["story-42-live"])
        self.assertTrue(view["in_flight"][0]["agent_launched"])
        res = {e["run_id"]: e["action"] for e in view["resumable"]}
        self.assertEqual(res, {"pr-7-crashed": "hold", "pr-8-crashed": "resume"})
        recs = {r["run_id"]: (r["action"], r["pr"]) for r in view["recommendations"]}
        self.assertEqual(recs, {"pr-7-crashed": ("hold", 7), "pr-8-crashed": ("resume", 8)})
        self.assertIn("dispatch resume pr-8-crashed", [r for r in view["recommendations"]
                                                         if r["run_id"] == "pr-8-crashed"][0]["reason"])
        self.assertEqual(view["story_nums"], {42})
        # a crashed run's PR is not held off review/fix work, and pr-<N>
        # leases (review leases included) are not fed in
        self.assertEqual(view["pr_nums"], set())

    def test_stalled_dispatch_skips_stories_with_an_unfinished_run(self):
        in_progress = [{"number": 42, "item_id": "PVTI_42", "title": "a"},
                       {"number": 43, "item_id": "PVTI_43", "title": "b"},
                       {"number": 44, "item_id": "PVTI_44", "title": "c"}]
        stalled = self.pf.compute_stalled_dispatches(in_progress, [], [], fsm_story_nums={42},
                                                     fsm_item_ids={"PVTI_43"})
        self.assertEqual([s["number"] for s in stalled], [44])
        # without the FSM view all three look dead (no container, no PR)
        self.assertEqual(len(self.pf.compute_stalled_dispatches(in_progress, [], [])), 3)


class Integration(unittest.TestCase):
    """po-act.sh and agent-dispatch.sh against the fixture and the fakes."""

    def setUp(self):
        self.f = L.Fixture("fsm-int")
        self.f.add_issue(42, "src: add N", L.STORY_BODY)
        self.set_board(status="Ready")
        # the checkout whose devcontainer build inputs the image gate compares
        self.img = self.f.root / "img-repo"
        (self.img / ".claude" / "tooling" / "devcontainer").mkdir(parents=True)
        (self.img / ".claude" / "tooling" / "devcontainer" / "Dockerfile").write_text("FROM scratch\n")
        L.git(self.img, "init", "-q", "-b", "develop")
        L.git(self.img, "add", "-A")
        L.git(self.img, "commit", "-qm", "img")
        self.img_hash = L.git(self.img, "rev-parse", "HEAD:.claude/tooling/devcontainer")
        self.mock_dispatch = self.f.root / "mock-dispatch.sh"
        self.mock_dispatch.write_text(
            "#!/usr/bin/env bash\n"
            "printf '{\"tool\":\"mock-dispatch\",\"argv\":\"%s\"}\\n' \"$*\" >> \"$FSM_FAKE_LOG\"\n"
            "case \"$1\" in check-pr-author) exit \"${MOCK_AUTHOR_RC:-0}\" ;; esac\nexit 0\n")
        self.mock_dispatch.chmod(0o755)

    def tearDown(self):
        # never leave a detached supervisor behind
        for r in runindex.list_runs(self.f.runs):
            if r["status"] in ("live", "starting"):
                self.wait_done(r["run_id"], timeout=60)
        self.f.cleanup()

    def set_board(self, status="Ready", body=None, issue=42):
        item = json.loads(self.f.board_item.read_text())
        item["status"] = status
        if body is not None:
            item["body"] = body
        item["issue_num"] = issue
        self.f.board_item.write_text(json.dumps(item))
        st = self.f.docker_state / "board-status"
        st.parent.mkdir(parents=True, exist_ok=True)
        st.write_text(status + "\n")

    def board_status(self):
        return (self.f.docker_state / "board-status").read_text().strip()

    def env(self, **extra):
        e = self.f.env(
            CFGMS_TEST_REPO_ROOT=str(self.img),
            FSM_FAKE_IMAGE_LABEL=self.img_hash,
            CFGMS_TEST_PROJECT_QUEUE=str(L.FAKES / "project-queue.sh"),
            CFGMS_TEST_PIPELINE_HELPER=str(L.FAKES / "pipeline-helper.sh"),
            CFGMS_TEST_DISPATCH=str(self.mock_dispatch),
            CFGMS_AGENT_CAPACITY_GATE="off",
            CFGMS_PO_HOST_CAPS="linux",
            PO_CACHE_DIR=str(self.f.root / "po-cache"),
            CFGMS_FSM_LAUNCH_POLL_SECS="0.2",
            CFGMS_TEST_WORKTREE_BASE=str(self.f.root / "worktrees"),
        )
        e.pop("CFGMS_FSM_ALLOW_NO_LEASE", None)   # po-act always hands a lease over
        e.update(extra)
        return e

    def poact(self, *args, timeout=180, **extra):
        p = subprocess.run(["bash", str(POACT), *args], capture_output=True, text=True,
                           env=self.env(**extra), timeout=timeout, cwd=str(self.f.root))
        return p.returncode, p.stdout + p.stderr

    def dispatch_sh(self, *args, **extra):
        p = subprocess.run(["bash", str(DISPATCH), *args], capture_output=True, text=True,
                           env=self.env(**extra), timeout=120, cwd=str(self.f.root))
        return p.returncode, p.stdout + p.stderr

    def run_id_of(self, out):
        for line in out.splitlines():
            if line.startswith("FSM_RUN:"):
                return line.split(":", 1)[1].strip()
        return None

    def wait_done(self, run_id, timeout=150):
        end = time.time() + timeout
        while time.time() < end:
            d = runindex.describe(run_id, base=self.f.runs)
            if d and d["status"] == "done" and not d["locked"]:
                return d
            time.sleep(0.3)
        self.fail(f"run {run_id} did not finish: {runindex.describe(run_id, base=self.f.runs)}")

    def helper(self, verb):
        return [r["argv"] for r in self.f.records("pipeline-helper") if r["argv"][0] == verb]

    def ledger(self):
        p = self.f.root / "ledger" / "ledger.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


class TestPoActDispatch(Integration):
    def test_dispatch_launches_the_supervisor_and_the_run_finishes(self):
        self.f.plan({"agent": [GOOD]})
        rc, out = self.poact("dispatch", "42")
        self.assertEqual(rc, 0, out)
        self.assertIn("CLAIMED:" + L.ITEM, out)
        self.assertIn("FSM_LAUNCHED:42:cfg-agent-42", out)
        self.assertTrue(out.rstrip().endswith("DISPATCHED:42"), out)
        rid = self.run_id_of(out)
        self.assertIsNotNone(rid, out)
        params = json.loads((self.f.run_dir(rid) / "run.json").read_text())
        self.assertEqual((params["mode"], params["item_id"], params["lease_key"], params["lease_handoff"]),
                         ("issue", L.ITEM, workkey.item_lease_key("story", L.ITEM), True))
        d = self.wait_done(rid)
        self.assertEqual(d["state"], "REPORT")
        # the old launch path is gone: no legacy container, no GH_TOKEN in any docker run
        for r in self.f.records("docker"):
            if r["argv"][:1] == ["run"]:
                self.assertEqual(r["gh_env"], [], r["argv"])
                self.assertNotIn("GH_TOKEN", " ".join(r["argv"]))
        # the run, not po-act, writes the ledger and the manifest (item 6)
        recs = [r for r in self.ledger() if r.get("run_id") == rid]
        self.assertTrue(recs)
        self.assertTrue(all(r["source"] == "fsm-supervisor" for r in recs), recs)
        self.assertEqual({(r["event"], r["kind"]) for r in recs},
                         {("launch", "implement"), ("exit", "implement"), ("launch", "validate"),
                          ("exit", "validate")})
        self.assertEqual(self.f.manifest(rid)["run_id"], rid)
        # agent_launched stays the liveness record (item 7)
        self.assertEqual([r["container"] for r in self.f.state_records(rid, "agent_launched")],
                         ["cfg-agent-42"])
        # the lease po-act acquired is released by the run, exactly once
        key = workkey.item_lease_key("story", L.ITEM)
        self.assertEqual(self.helper("lease-acquire"), [["lease-acquire", key, "21600"]])
        self.assertEqual(self.helper("lease-release"), [["lease-release", key]])
        self.assertTrue(self.f.remote_head(BRANCH))

    def test_dispatch_returns_while_the_run_continues(self):
        # With a cycle open, po-act's stdout is tee'd and a copy of the
        # caller's pipe sits on fd 210. The detached run must hold no copy of
        # it, or the caller (reading to EOF) waits for the whole run.
        # session 1 fails validation (instant); the fix session takes 25 s
        self.f.plan({"agent": [
            [{"op": "write", "path": "src/new.go", "content": "package src\n// FAIL_VALIDATION\n"}],
            [{"op": "sleep", "secs": "25"}, {"op": "write", "path": "src/new.go", "content": "package src\n"}],
        ]})
        env = dict(CLAUDE_CODE_SESSION_ID="fd-test")
        rc, out = self.poact("cycle-start", "cron", **env)
        self.assertEqual(rc, 0, out)
        t0 = time.time()
        rc, out = self.poact("dispatch", "42", **env)
        took = time.time() - t0
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCHED:42", out)
        self.assertLess(took, 20, f"po-act returned after {took:.1f}s: the run held the caller's pipe")
        d = runindex.describe(self.run_id_of(out), base=self.f.runs)
        self.assertNotEqual(d["status"], "done", "the run is still working when po-act returns")
        self.wait_done(self.run_id_of(out), timeout=120)

    def test_stale_image_refuses_without_rebuild_or_launch(self):
        rc, out = self.poact("dispatch", "42", FSM_FAKE_IMAGE_LABEL="0" * 40)
        self.assertEqual(rc, 3, out)
        self.assertIn(f"IMAGE_STALE:{'0' * 40}:{self.img_hash}", out)
        self.assertIn("DISPATCH_REFUSED:42:image_stale", out)
        self.assertEqual(self.helper("lease-acquire"), [])
        self.assertEqual(runindex.list_runs(self.f.runs), [])
        argvs = [r["argv"] for r in self.f.records("docker")]
        self.assertFalse([a for a in argvs if a[:1] in (["build"], ["tag"], ["run"])], argvs)

    def test_missing_image_label_refuses(self):
        rc, out = self.poact("dispatch", "42", FSM_FAKE_IMAGE_LABEL="")
        self.assertEqual(rc, 3, out)
        self.assertIn(f"IMAGE_STALE:none:{self.img_hash}", out)

    def test_open_dependency_refuses_before_any_side_effect(self):
        body = L.STORY_BODY + "\n## Dependencies\n- #77 (the parser)\n- #78\n"
        self.set_board(body=body)
        s = self.f.gh()
        s["issues"]["77"] = {"title": "dep", "body": "", "state": "OPEN"}
        s["issues"]["78"] = {"title": "dep2", "body": "", "state": "CLOSED"}
        self.f.gh(s)
        rc, out = self.poact("dispatch", "42")
        self.assertEqual(rc, 3, out)
        self.assertIn("DISPATCH_REFUSED:42:dependency_open #77(open)", out)
        self.assertNotIn("#78", out.split("dependency_open", 1)[1])
        self.assertEqual(self.helper("lease-acquire"), [])
        self.assertEqual(self.board_status(), "Ready")
        # closed dependency: passes the gate
        s["issues"]["77"]["state"] = "CLOSED"
        self.f.gh(s)
        self.f.plan({"agent": [GOOD]})
        rc, out = self.poact("dispatch", "42")
        self.assertEqual(rc, 0, out)
        self.wait_done(self.run_id_of(out))

    def test_unreadable_dependency_fails_closed(self):
        self.set_board(body=L.STORY_BODY + "\n## Dependencies\n- #404\n")
        rc, out = self.poact("dispatch", "42")
        self.assertEqual(rc, 3, out)
        self.assertIn("dependency_open #404(unknown)", out)

    def test_supervisor_capacity_deferral_exit_0_and_rollback(self):
        rc, out = self.poact("dispatch", "42", FSM_FAKE_CAPACITY="CAPACITY_FULL:ram:slots=0")
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCH_DEFERRED:42:capacity:CAPACITY_FULL:ram", out)
        self.assertIn(f"ROLLED_BACK:{L.ITEM} -> Ready", out)
        self.assertEqual(self.board_status(), "Ready")
        # REFUSED with a handed-off lease: the run released it
        self.assertEqual(self.helper("lease-release"), [["lease-release", workkey.item_lease_key("story", L.ITEM)]])

    def test_credentials_deferral_exit_10(self):
        rc, out = self.poact("dispatch", "42", FSM_FAKE_CLAUDE_TOKEN="")
        self.assertEqual(rc, 10, out)
        self.assertIn("DISPATCH_DEFERRED:42:creds", out)
        self.assertEqual(self.board_status(), "Ready")

    def test_unfinished_run_on_the_story_is_not_doubled(self):
        make_run(self.f.runs, "story-42-crashed", {"key": "story-42", "lease_key": f"story-{L.ITEM}",
                                                    "item_id": L.ITEM},
                 [("PREPARE", "gates_ok", "AGENT")], age=3600)
        rc, out = self.poact("dispatch", "42")
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCH_SKIPPED:42:run_resumable:story-42-crashed", out)
        self.assertEqual(self.helper("lease-acquire"), [])
        self.assertEqual(len(runindex.list_runs(self.f.runs)), 1)

    def test_status_and_resume_through_po_act(self):
        self.f.plan({"agent": [GOOD]})
        r = make_run(self.f.runs, "story-42-old", {"key": "story-42"},
                     [("PREPARE", "gates_ok", "AGENT"), ("AGENT", "error", "FAILED")], done=True)
        rc, out = self.poact("dispatch", "status")
        self.assertEqual(rc, 0, out)
        self.assertIn("story-42-old\tdone\tFAILED", out)
        rc, out = self.poact("dispatch", "status", r.run_id)
        self.assertEqual(json.loads(out)["status"], "done")
        rc, out = self.poact("dispatch", "resume", r.run_id)
        self.assertEqual((rc, out.strip()), (0, f"FSM_RESUME_SKIPPED:{r.run_id}:done"))

    def test_resume_of_a_crashed_run(self):
        # a real run, its supervisor SIGKILLed while the agent session runs:
        # the agent container finishes on its own and resume re-attaches to it
        self.f.plan({"agent": [[{"op": "sleep", "secs": "2"}] + GOOD]})
        p = subprocess.Popen([sys.executable, str(L.SUPERVISOR), "run", "issue", "42", "--model", "m",
                              "--effort", "e", "--item-id", L.ITEM, "--lease-key", f"story-{L.ITEM}"],
                             env=self.env(FSM_FAKE_LEGACY_LEASE="me"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             cwd=str(self.f.root))
        rid = None
        end = time.time() + 60
        while time.time() < end and rid is None:
            line = p.stdout.readline().decode()
            if line.startswith("FSM_RUN:"):
                rid = line.split(":", 1)[1].strip()
        self.assertIsNotNone(rid)
        # kill once the agent container is running (the fake logs it before its sleep)
        while time.time() < end and not self.f.records("docker-agent"):
            time.sleep(0.05)
        p.kill()
        p.wait(timeout=30)
        containers = self.f.docker_state / "containers.json"
        while time.time() < end and "cfg-agent-42" not in (containers.read_text() if containers.exists() else ""):
            time.sleep(0.1)
        self.assertEqual(runindex.describe(rid, base=self.f.runs)["status"], "crashed")
        self.set_board(status="In Progress")     # the story is still claimed
        # a run of an older tooling copy, its old-form key still held here
        rc, out = self.poact("dispatch", "resume", rid, FSM_FAKE_LEGACY_LEASE="me")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"FSM_RESUMED:{rid}", out)
        self.assertEqual(self.wait_done(rid)["state"], "REPORT", self.f.path_states(rid))


class TestPoActFixAndResolve(Integration):
    def setUp(self):
        super().setUp()
        self.f.commit_on(BRANCH, {"src/app.go": "package src\n\nfunc A() int { return 2 }\n"})
        self.f.add_pr(50, BRANCH, "src: change A (Issue #42)", body="Fixes #42")

    def test_dispatch_fix_resolves_the_item_and_launches(self):
        self.f.plan({"agent": [[{"op": "write", "path": "src/app.go",
                                 "content": "package src\n\nfunc A() int { return 3 }\n"}]]})
        rc, out = self.poact("dispatch-fix", "50")
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.rstrip().endswith("DISPATCHED_FIX:50"), out)
        rid = self.run_id_of(out)
        params = json.loads((self.f.run_dir(rid) / "run.json").read_text())
        self.assertEqual((params["mode"], params["item_id"], params["lease_key"]), ("fix-pr", L.ITEM, "pr-50"))
        pq = [r["argv"] for r in self.f.records("project-queue")]
        self.assertIn(["item-for-issue", "42"], pq)
        self.wait_done(rid)
        self.assertEqual(self.helper("lease-release"), [["lease-release", "pr-50"]])

    def test_dispatch_fix_without_story_item_refused(self):
        self.set_board(issue=999)
        rc, out = self.poact("dispatch-fix", "50")
        self.assertEqual(rc, 3, out)
        self.assertIn("DISPATCH_FIX_REFUSED:50:no_story_item", out)
        self.assertEqual(self.helper("lease-acquire"), [])

    def test_dispatch_fix_external_author_refused(self):
        rc, out = self.poact("dispatch-fix", "50", MOCK_AUTHOR_RC="3")
        self.assertEqual(rc, 3, out)
        self.assertIn("DISPATCH_FIX_REFUSED:50:external_author", out)

    def test_resolve_conflict_launch(self):
        self.f.plan({"agent": []})
        rc, out = self.poact("resolve-conflict", "50")
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCHED_RESOLVE_CONFLICT:50", out)
        rid = self.run_id_of(out)
        params = json.loads((self.f.run_dir(rid) / "run.json").read_text())
        self.assertEqual((params["mode"], params["item_id"]), ("resolve-conflict", L.ITEM))
        self.wait_done(rid)

    def test_stale_image_refuses_fix_and_resolve(self):
        for verb, prefix in (("dispatch-fix", "DISPATCH_FIX_REFUSED"),
                             ("resolve-conflict", "RESOLVE_CONFLICT_REFUSED")):
            rc, out = self.poact(verb, "50", FSM_FAKE_IMAGE_LABEL="stale")
            self.assertEqual(rc, 3, out)
            self.assertIn(f"{prefix}:50:image_stale", out)
        self.assertEqual(self.helper("lease-acquire"), [])


class TestExitCodeContract(Integration):
    """po-act maps every supervisor exit code; a scripted supervisor stands in."""

    def fake_supervisor(self, rc, lines=(), make_run_dir=True):
        p = self.f.root / f"fake-sup-{rc}.py"
        p.write_text(
            "import json, os, sys, time\n"
            f"sys.path.insert(0, {str(L.FSM)!r})\n"
            "import state\n"
            "rid = 'story-42-fake-%d' % os.getpid()\n"
            f"if {make_run_dir!r}:\n"
            "    r = state.RunDir(rid)\n"
            "    r.create({'mode': 'issue', 'target': '42', 'key': 'story-42',\n"
            "              'lease_key': sys.argv[sys.argv.index('--lease-key') + 1]})\n"
            "    print('FSM_RUN:' + rid, flush=True)\n"
            f"for line in {list(lines)!r}:\n"
            "    print(line, flush=True)\n"
            f"sys.exit({rc})\n")
        return str(p)

    def test_mapping(self):
        cases = [
            (4, [], 4, "DISPATCH_SKIPPED:42:run_locked", False, False),
            (75, [], 75, "FSM_INTERRUPTED:42:", False, False),
            (2, [], 2, "LAUNCH_FAILED:42:supervisor_exit_2", True, True),
            (3, ["FSM_REFUSED:42:untrusted_author"], 3, "DISPATCH_REFUSED:42:untrusted_author", True, False),
            (0, ["DISPATCH_DEFERRED:42:lease_held"], 0, "DISPATCH_DEFERRED:42:lease_held", True, False),
        ]
        for sup_rc, lines, want_rc, token, rolled_back, po_act_releases in cases:
            with self.subTest(rc=sup_rc):
                # a scripted run never finishes: start each case from an empty runs dir
                L.shutil.rmtree(self.f.runs, ignore_errors=True)
                self.set_board(status="Ready")
                log = self.f.log
                if log.exists():
                    log.unlink()
                rc, out = self.poact("dispatch", "42",
                                     CFGMS_TEST_FSM_SUPERVISOR=self.fake_supervisor(sup_rc, lines))
                self.assertEqual(rc, want_rc, out)
                self.assertIn(token, out)
                self.assertEqual(f"ROLLED_BACK:{L.ITEM}" in out, rolled_back, out)
                self.assertEqual(self.board_status(), "Ready" if rolled_back else "In Progress")
                released = self.helper("lease-release")
                self.assertEqual(bool(released), po_act_releases, (out, released))
        L.shutil.rmtree(self.f.runs, ignore_errors=True)

    def test_no_caller_reads_2_or_4_the_old_way(self):
        """Exit 2 used to mean "an open PR already references the issue"
        (create-clone) and 4 "the stale branch has unpushed work". The launch
        path no longer calls create-clone; nothing in po-act.sh tests for
        those codes."""
        src = POACT.read_text()
        dispatch = src[src.index("  dispatch)\n"):src.index("  claim)\n")]
        for gone in ("create-clone", "STALE_BRANCH_HAS_WORK", "check-conflicts", "docker run",
                     "launch-generic", "GH_TOKEN"):
            self.assertNotIn(gone, dispatch)


class TestAgentDispatch(Integration):
    def test_legacy_launch_removed(self):
        for verb in ("launch", "launch-generic"):
            rc, out = self.dispatch_sh(verb, "42")
            self.assertEqual(rc, 2, out)
            self.assertIn("LAUNCH_REMOVED", out)
            self.assertIn("po-act.sh dispatch", out)
        self.assertEqual([r for r in self.f.records("docker") if r["argv"][:1] == ["run"]], [])

    def test_fsm_status_lists_runs(self):
        make_run(self.f.runs, "pr-50-x", {"mode": "fix-pr", "target": "50", "key": "pr-50"},
                 [("PREPARE", "gates_ok", "AGENT")], age=3600)
        rc, out = self.dispatch_sh("fsm-status")
        self.assertEqual(rc, 0, out)
        self.assertIn("pr-50-x\tcrashed\tAGENT\tfix-pr\t50\tcfg-agent-pr-fix-50", out)
        rc, out = self.dispatch_sh("fsm-status", "--json")
        self.assertEqual(json.loads(out)[0]["status"], "crashed")

    def test_capacity_reserves_in_flight_runs(self):
        env = {"CFGMS_AGENT_CAPACITY_GATE": "on", "CFGMS_AGENT_MEM_CEIL": "10", "CFGMS_AGENT_DISK_CEIL": "10",
               "CFGMS_AGENT_CPU_CEIL": "100"}
        _, before = self.dispatch_sh("capacity", "--json", **env)
        live = make_run(self.f.runs, "pr-51-live", {"mode": "fix-pr", "target": "51", "key": "pr-51"},
                        [("PREPARE", "gates_ok", "VALIDATE")], heartbeat=1)
        h = Held(live)
        try:
            _, after = self.dispatch_sh("capacity", "--json", **env)
        finally:
            h.release()
        self.assertEqual(json.loads(after)["running"], json.loads(before)["running"] + 1, (before, after))
        # a run that waits for an outside signal, idle past the window: no
        # slot and no memory burst
        _r, h = make_waiting_epic(self.f.runs, "epic-901-idle",
                                  [("lease", {"renewed": "x"}, 60), ("note", {"warning": "w"}, 1)])
        try:
            _, idle = self.dispatch_sh("capacity", "--json", **env)
        finally:
            h.release()
        self.assertEqual(json.loads(idle)["running"], json.loads(before)["running"], (before, idle))
        self.assertEqual(json.loads(idle)["memory"].get("warming_runs"),
                         json.loads(before)["memory"].get("warming_runs"), (before, idle))

    def test_capacity_keeps_the_slot_of_a_validator_waiting_for_it(self):
        env = {"CFGMS_AGENT_CAPACITY_GATE": "on", "CFGMS_AGENT_MEM_CEIL": "10", "CFGMS_AGENT_DISK_CEIL": "10",
               "CFGMS_AGENT_CPU_CEIL": "100"}
        _, before = self.dispatch_sh("capacity", "--json", **env)
        _r, h = make_waiting_epic(self.f.runs, "epic-901-vwait", [
            ("slice_transition", {"slice": 1, "round": 1, "frm": "SYNC", "event": "rebased",
                                  "to": "VALIDATE", "wake": False}, 7000),
            ("note", {"info": "slice 1: validator waits for capacity"}, 30)])
        try:
            _, other = self.dispatch_sh("capacity", "--json", **env)
            _, own = self.dispatch_sh("capacity", "--json", CFGMS_FSM_RUN_ID="epic-901-vwait", **env)
        finally:
            h.release()
        self.assertEqual(json.loads(other)["running"], json.loads(before)["running"] + 1,
                         "another launch sees the waiting validator's slot taken")
        self.assertEqual(json.loads(own)["running"], json.loads(before)["running"],
                         "the waiting run's own 30 s retry can claim the slot")

    def seed_containers(self, containers):
        st = self.f.docker_state
        st.mkdir(parents=True, exist_ok=True)
        (st / "containers.json").write_text(json.dumps(containers))

    def test_cleanup_keeps_unfinished_runs_and_reaps_finished_validators(self):
        live = make_run(self.f.runs, "story-42-live", {"key": "story-42"}, [("PREPARE", "gates_ok", "AGENT")],
                        heartbeat=1)
        make_run(self.f.runs, "pr-7-crashed", {"mode": "fix-pr", "target": "7", "key": "pr-7"},
                 [("PREPARE", "gates_ok", "VALIDATE")], age=3600)
        make_run(self.f.runs, "pr-8-done", {"mode": "fix-pr", "target": "8", "key": "pr-8"},
                 [("PREPARE", "gates_ok", "VALIDATE"), ("VALIDATE", "error", "FAILED")], done=True)
        self.seed_containers({
            "cfg-agent-42": {"status": "running", "exit_code": 0, "logs": "",
                             "labels": {"cfg-agent": "true", "run_id": "story-42-live"}},
            "cfg-validate-7": {"status": "exited", "exit_code": 1, "logs": "",
                               "labels": {"cfg-agent": "true", "run_id": "pr-7-crashed", "state": "validate"}},
            "cfg-validate-8": {"status": "exited", "exit_code": 1, "logs": "",
                               "labels": {"cfg-agent": "true", "run_id": "pr-8-done", "state": "validate"}},
            "cfg-validate-9": {"status": "running", "exit_code": 0, "logs": "",
                               "labels": {"cfg-agent": "true", "run_id": "gone-run", "state": "validate"}},
            "cfg-validate-10": {"status": "exited", "exit_code": 1, "logs": "",
                                "labels": {"cfg-agent": "true", "run_id": "gone-run-2", "state": "validate"}},
        })
        s = self.f.gh()
        s["issues"]["42"]["state"] = "CLOSED"     # a closed story would normally be reaped
        self.f.gh(s)
        h = Held(live)
        try:
            rc, out = self.dispatch_sh("cleanup-stale")
        finally:
            h.release()
        self.assertEqual(rc, 0, out)
        self.assertIn("KEPT:container:cfg-agent-42:fsm_run_unfinished", out)
        self.assertNotIn("CLEANED:validator:cfg-validate-7", out)
        self.assertIn("CLEANED:validator:cfg-validate-8", out)
        self.assertNotIn("CLEANED:validator:cfg-validate-9", out,
                         "a running validator is removed only when its run is known finished")
        self.assertIn("CLEANED:validator:cfg-validate-10", out,
                      "an exited validator whose run dir is gone is removed")
        removed = [r["argv"][-1] for r in self.f.records("docker") if r["argv"][:1] == ["rm"]]
        self.assertNotIn("cfg-agent-42", removed)
        self.assertNotIn("cfg-validate-7", removed)
        self.assertNotIn("cfg-validate-9", removed)

    def test_cleanup_container_refuses_an_unfinished_runs_container(self):
        live = make_run(self.f.runs, "pr-50-live", {"mode": "fix-pr", "target": "50", "key": "pr-50"},
                        [("PREPARE", "gates_ok", "AGENT")], heartbeat=1)
        self.seed_containers({"cfg-agent-pr-fix-50": {
            "status": "running", "exit_code": 0, "logs": "",
            "labels": {"cfg-agent": "true", "run_id": "pr-50-live"}}})
        h = Held(live)
        try:
            rc, out = self.dispatch_sh("cleanup-container", "cfg-agent-pr-fix-50")
        finally:
            h.release()
        self.assertIn("SKIP:container:cfg-agent-pr-fix-50 belongs to an unfinished FSM run", out)
        removed = [r["argv"][-1] for r in self.f.records("docker") if r["argv"][:1] == ["rm"]]
        self.assertEqual(removed, [])


class TestReviewFixes(Integration):
    """PR #8 review fixes: resume gates and abandon, crash TTL, duplicate-PR
    guard, recovery claim, fail-closed gates, wiring of two guards."""

    def crashed(self, run_id="story-42-crashed", **params):
        p = {"key": "story-42", "issue": 42, "item_id": L.ITEM, "lease_key": f"story-{L.ITEM}",
             "target": "42"}
        p.update(params)
        return make_run(self.f.runs, run_id, p, [("PREPARE", "gates_ok", "AGENT")], age=3600)

    def no_docker_run(self):
        return [r["argv"] for r in self.f.records("docker") if r["argv"][:1] == ["run"]] == []

    # --- M1(a): resume re-runs the PREPARE gates ------------------------------
    def test_resume_abandons_when_the_story_is_closed(self):
        r = self.crashed()
        s = self.f.gh()
        s["issues"]["42"]["state"] = "CLOSED"
        self.f.gh(s)
        self.set_board(status="In Progress")
        # the run's old-form key, still held by this host
        rc, out = self.poact("dispatch", "resume", r.run_id, FSM_FAKE_LEGACY_LEASE="me")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"FSM_ABANDONED:{r.run_id}:story_closed:lease=released", out)
        d = runindex.describe(r.run_id, base=self.f.runs)
        self.assertEqual((d["status"], d["reason"]), ("abandoned", "story_closed"))
        self.assertEqual(self.helper("lease-release"), [["lease-release", f"story-{L.ITEM}"]])
        self.assertTrue(self.no_docker_run(), "an abandon never starts an agent")
        self.assertNotIn("FSM_RESUMED", out)

    def test_resume_abandons_when_the_pr_merged(self):
        self.f.commit_on(BRANCH, {"src/app.go": "package src\n"})
        self.f.add_pr(50, BRANCH, "t (Issue #42)", state="MERGED")
        r = self.crashed("pr-50-crashed", key="pr-50", mode="fix-pr", target="50", pr=50,
                         lease_key="pr-50")
        rc, out = self.poact("dispatch", "resume", r.run_id)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"FSM_ABANDONED:{r.run_id}:pr_merged", out)
        self.assertTrue(self.no_docker_run())

    def test_resume_abandons_when_the_item_is_done(self):
        r = self.crashed()
        self.set_board(status="Done")
        rc, out = self.poact("dispatch", "resume", r.run_id)
        self.assertIn(f"FSM_ABANDONED:{r.run_id}:item_done", out)

    def test_resume_refused_when_a_state_is_unreadable(self):
        r = self.crashed(issue=4040)
        self.set_board(status="In Progress")
        rc, out = self.poact("dispatch", "resume", r.run_id)
        self.assertEqual(rc, 3, out)
        self.assertIn(f"FSM_RESUME_REFUSED:{r.run_id}:issue_unreadable", out)
        self.assertEqual(runindex.describe(r.run_id, base=self.f.runs)["status"], "crashed")
        self.assertTrue(self.no_docker_run())

    def test_resume_refused_when_the_item_is_not_in_progress(self):
        r = self.crashed()
        self.set_board(status="Ready")
        rc, out = self.poact("dispatch", "resume", r.run_id)
        self.assertEqual(rc, 3, out)
        self.assertIn(f"FSM_RESUME_REFUSED:{r.run_id}:item_status_Ready", out)

    def test_resume_releases_a_lease_it_acquired_when_it_fails(self):
        r = self.crashed()
        self.set_board(status="In Progress")
        dead = self.f.root / "dead-sup.py"
        dead.write_text("import sys\nsys.exit(1)\n")
        rc, out = self.poact("dispatch", "resume", r.run_id, FSM_FAKE_LEASE="free",
                             CFGMS_TEST_FSM_SUPERVISOR=str(dead))
        self.assertEqual(rc, 1, out)
        self.assertIn(f"FSM_RESUME_FAILED:{r.run_id}:exit_1", out)
        # the old-form key of the run was free: the resume took the hashed one
        key = workkey.item_lease_key("story", L.ITEM)
        self.assertEqual(self.helper("lease-acquire"), [["lease-acquire", key, "21600"]])
        self.assertEqual(self.helper("lease-release"), [["lease-release", key]])

    # --- a run made before item leases were hashed ------------------------------
    def resume_dead(self, **env):
        r = self.crashed()
        self.set_board(status="In Progress")
        dead = self.f.root / "dead-sup.py"
        dead.write_text("import sys\nsys.exit(1)\n")
        rc, out = self.poact("dispatch", "resume", r.run_id, CFGMS_TEST_FSM_SUPERVISOR=str(dead), **env)
        params = json.loads((self.f.runs / r.run_id / "run.json").read_text())
        return r, rc, out, params

    def test_resume_with_an_old_key_goes_on_under_the_hashed_key(self):
        key = workkey.item_lease_key("story", L.ITEM)
        r, rc, out, params = self.resume_dead(FSM_FAKE_LEASE="free")
        self.assertIn(f"FSM_RESUME_NOTE:{r.run_id}:lease_key_hashed", out)
        self.assertEqual(params["lease_key"], key)
        self.assertEqual(self.helper("lease-acquire"), [["lease-acquire", key, "21600"]])
        self.assertNotIn(f"story-{L.ITEM}", json.dumps(self.helper("lease-acquire")))

    def test_resume_keeps_an_old_key_this_host_still_holds(self):
        r, rc, out, params = self.resume_dead(FSM_FAKE_LEGACY_LEASE="me")
        self.assertEqual(params["lease_key"], f"story-{L.ITEM}")
        self.assertEqual(self.helper("lease-acquire"), [])
        self.assertEqual([a[:2] for a in self.helper("lease-renew")], [["lease-renew", f"story-{L.ITEM}"]])
        self.assertNotIn("lease_key_hashed", out)

    def test_resume_refused_when_another_host_holds_the_old_key_or_it_is_unreadable(self):
        for state, why in (("other", "lease_other"), ("error", "lease_error")):
            with self.subTest(state=state):
                r, rc, out, params = self.resume_dead(FSM_FAKE_LEGACY_LEASE=state)
                self.assertEqual(rc, 3, out)
                self.assertIn(f"FSM_RESUME_REFUSED:{r.run_id}:{why} (old-form lease)", out)
                self.assertEqual(params["lease_key"], f"story-{L.ITEM}")
                self.assertEqual(self.helper("lease-acquire"), [])
                for f in self.f.runs.iterdir():
                    if f.is_dir() and f.name.startswith("story-42"):
                        subprocess.run(["rm", "-rf", str(f)], check=True)

    def test_a_start_skips_while_another_host_holds_the_old_key(self):
        self.set_board(status="Ready")
        rc, out = self.poact("dispatch", "42", FSM_FAKE_LEGACY_LEASE="other")
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCH_SKIPPED:42:lease_held (old-form story lease)", out)
        self.assertEqual(self.helper("lease-acquire"), [])
        self.assertEqual(self.board_status(), "Ready")
        rc, out = self.poact("dispatch", "42", FSM_FAKE_LEGACY_LEASE="error")
        self.assertEqual(rc, 3, out)
        self.assertIn("DISPATCH_REFUSED:42:lease_unreadable (old-form story lease)", out)

    # --- M1(b): crash TTL and cleanup abandon -----------------------------------
    def test_crashed_past_ttl_is_abandoned_and_gcd(self):
        old = make_run(self.f.runs, "story-43-old", {"key": "story-43", "target": "43"},
                       [("PREPARE", "gates_ok", "AGENT")], age=49 * 3600)
        young = self.crashed()
        runs = {r["run_id"]: r for r in runindex.list_runs(self.f.runs)}
        self.assertEqual((runs["story-43-old"]["status"], runs["story-43-old"]["reason"]),
                         ("abandoned", "crashed_ttl"))
        self.assertEqual(runs[young.run_id]["status"], "crashed")
        lines = runindex.gc(self.f.runs, retention_hours=24, trust_base=self.f.root / "trust")
        self.assertIn("CLEANED:fsm-run:story-43-old:ABANDONED", lines)
        self.assertFalse(old.path.exists())
        self.assertTrue(young.path.exists())

    def test_cleanup_abandons_crashed_runs_whose_work_finished(self):
        r = self.crashed()
        open_run = self.crashed("story-44-crashed", key="story-44", issue=44, item_id="PVTI_other",
                                lease_key="story-PVTI_other", target="44")
        s = self.f.gh()
        s["issues"]["42"]["state"] = "CLOSED"
        s["issues"]["44"] = {"title": "x", "body": "", "state": "OPEN"}
        self.f.gh(s)
        self.set_board(status="In Progress")
        rc, out = self.dispatch_sh("cleanup-stale")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"FSM_ABANDONED:{r.run_id}:story_closed", out)
        self.assertEqual(runindex.describe(r.run_id, base=self.f.runs)["status"], "abandoned")
        self.assertEqual(runindex.describe(open_run.run_id, base=self.f.runs)["status"], "crashed")

    # --- M3: duplicate-PR guard ---------------------------------------------------
    def test_dispatch_refused_when_another_open_pr_references_the_issue(self):
        self.f.add_pr(77, "feature/someone-else", "unrelated title")
        s = self.f.gh()
        s["prs"][-1]["closes"] = [42]
        self.f.gh(s)
        rc, out = self.poact("dispatch", "42")
        self.assertEqual(rc, 3, out)
        self.assertIn("DISPATCH_REFUSED:42:open_pr_exists:77", out)
        self.assertEqual(self.helper("lease-acquire"), [])
        self.assertEqual(runindex.list_runs(self.f.runs), [])

    def test_dispatch_refused_on_a_title_reference_too(self):
        self.f.add_pr(78, "feature/other", "fix the thing (#42)")
        rc, out = self.poact("dispatch", "42")
        self.assertEqual(rc, 3, out)
        self.assertIn("DISPATCH_REFUSED:42:open_pr_exists:78", out)

    def test_duplicate_pr_lookup_fails_closed(self):
        for fail in ("graphql", "search"):
            rc, out = self.poact("dispatch", "42", FSM_FAKE_GH_FAIL=fail)
            self.assertEqual(rc, 3, out)
            self.assertIn("DISPATCH_REFUSED:42:open_pr_check_failed", out)
        self.assertEqual(self.helper("lease-acquire"), [])

    def test_fix_excludes_its_own_pr_but_not_another(self):
        self.f.commit_on(BRANCH, {"src/app.go": "package src\n\nfunc A() int { return 2 }\n"})
        self.f.add_pr(50, BRANCH, "src: change A (Issue #42)", body="Fixes #42")
        s = self.f.gh()
        s["prs"][-1]["closes"] = [42]
        self.f.gh(s)
        self.f.add_pr(51, "feature/dup", "dup (#42)")
        rc, out = self.poact("dispatch-fix", "50")
        self.assertEqual(rc, 3, out)
        self.assertIn("DISPATCH_FIX_REFUSED:50:open_pr_exists:51", out)
        rc, out = self.poact("resolve-conflict", "50")
        self.assertEqual(rc, 3, out)
        self.assertIn("RESOLVE_CONFLICT_REFUSED:50:open_pr_exists:51", out)
        self.assertEqual(self.helper("lease-acquire"), [])

    # --- recovery claim (stalled re-dispatch) -------------------------------------
    def test_recover_claims_an_in_progress_story_only_with_the_flag(self):
        self.set_board(status="In Progress")
        rc, out = self.poact("dispatch", "42")
        self.assertEqual(rc, 1, out)
        self.assertIn("not found in project queue with Ready status", out)
        self.f.plan({"agent": [GOOD]})
        rc, out = self.poact("dispatch", "--recover", "42")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"RECOVERED:{L.ITEM}", out)
        self.assertIn("DISPATCHED:42", out)
        self.wait_done(self.run_id_of(out))

    def test_recover_does_not_bypass_an_unfinished_run(self):
        self.crashed()
        self.set_board(status="In Progress")
        rc, out = self.poact("dispatch", "--recover", "42")
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCH_SKIPPED:42:run_resumable:story-42-crashed", out)
        self.assertEqual(self.helper("lease-acquire"), [])

    # --- minors ---------------------------------------------------------------------
    def test_unfinished_gate_fails_closed_on_an_unreadable_index(self):
        bad = self.f.root / "runs-is-a-file"
        bad.write_text("x")
        rc, out = self.poact("dispatch", "42", CFGMS_FSM_RUNS_DIR=str(bad))
        self.assertEqual(rc, 3, out)
        self.assertIn("DISPATCH_REFUSED:42:run_index_unreadable", out)
        self.assertEqual(self.helper("lease-acquire"), [])

    def test_branch_dispatch_refuses_an_untrusted_branch_pr(self):
        branch = "feature/outside"
        self.f.commit_on(branch, {"src/new.go": "package src\n"})
        self.f.add_pr(60, branch, "outside work", author="ext")
        rc, out = self.poact("dispatch", "--branch", branch, CFGMS_TEST_COLLAB_PERM="read")
        self.assertEqual(rc, 3, out)
        self.assertIn(f"DISPATCH_REFUSED:{branch}:external_author", out)
        self.assertEqual(self.helper("lease-acquire"), [])

    def test_find_open_pr_ignores_fork_prs(self):
        self.f.add_pr(61, BRANCH, "fork", author="dev")
        s = self.f.gh()
        s["prs"][-1]["isCrossRepository"] = True
        self.f.gh(s)
        self.f.commit_on(BRANCH, {"src/new.go": "package src\n"})
        code = ("import sys; sys.path.insert(0, %r); import adapters; "
                "print(adapters.GhCLI('cfg-is/cfgms').find_open_pr(%r))" % (str(L.FSM), BRANCH))
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env())
        self.assertEqual(p.stdout.strip(), "None", p.stdout + p.stderr)

    def test_fix_agent_label_only_when_an_agent_launched(self):
        self.f.commit_on(BRANCH, {"src/app.go": "package src\n\nfunc A() int { return 2 }\n"})
        self.f.add_pr(50, BRANCH, "src: change A (Issue #42)", body="Fixes #42")
        rc, out = self.poact("dispatch-fix", "50", FSM_FAKE_CAPACITY="CAPACITY_FULL:ram:slots=0")
        self.assertEqual(rc, 0, out)
        self.assertIn("DISPATCH_FIX_DEFERRED:50:capacity", out)
        labels = [r["argv"] for r in self.f.records("gh") if "labels[]=fix-agent" in r["argv"]]
        self.assertEqual(labels, [])

    def test_launch_pending_then_refused_shows_as_stalled(self):
        """A run reported FSM_LAUNCH_PENDING that later ends REFUSED leaves the
        story In Progress; the next preflight reports it as a stalled dispatch."""
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "pf_pending", str(L.TOOLING / "scripts" / "po-cycle-preflight.py"))
        pf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pf)
        make_run(self.f.runs, "story-42-refused", {"key": "story-42", "issue": 42, "item_id": L.ITEM},
                 [("PREPARE", "gate_refused", "REFUSED")], done=True)
        view = pf.fsm_run_view(runindex.list_runs(self.f.runs), [], host="testhost")
        stalled = pf.compute_stalled_dispatches(
            [{"number": 42, "item_id": L.ITEM, "title": "t"}], [], [],
            fsm_story_nums=view["story_nums"], fsm_item_ids=view["item_ids"])
        self.assertEqual([x["number"] for x in stalled], [42])

    # --- M4: wiring of two guards -----------------------------------------------------
    def test_a_run_does_not_reserve_a_slot_for_itself(self):
        cap = self.f.root / "cap-dispatch.sh"
        cap.write_text("#!/usr/bin/env bash\n"
                       f"n=$(python3 {RUNINDEX} reserved)\n"
                       "if [[ \"$n\" -ge 1 ]]; then echo \"CAPACITY_FULL:reserved=$n\"; "
                       "else echo CAPACITY_OK:slots=1; fi\n")
        self.f.plan({"agent": [GOOD]})
        rc, out, rid = self.f.cli("run", "issue", "42", "--model", "m", "--effort", "e",
                                  "--item-id", L.ITEM, env_extra={"CFGMS_FSM_AGENT_DISPATCH": str(cap)})
        self.assertEqual(rc, 0, out)
        self.assertNotIn("DISPATCH_DEFERRED", out)
        self.assertEqual(runindex.describe(rid, base=self.f.runs)["state"], "REPORT")

    def test_cleanup_stale_keeps_an_unfinished_runs_old_session_dir(self):
        live = make_run(self.f.runs, "story-42-live", {"key": "story-42"},
                        [("PREPARE", "gates_ok", "AGENT")], heartbeat=1)
        sess = self.f.root / "sessions"
        old = time.time() - 90 * 86400
        for name, rid in (("cfg-agent-42-1", "story-42-live"), ("cfg-agent-9-1", None)):
            (sess / name).mkdir(parents=True)
            (sess / name / "meta.json").write_text(json.dumps({"run_id": rid} if rid else {}))
            os.utime(sess / name, (old, old))
        h = Held(live)
        try:
            rc, out = self.dispatch_sh("cleanup-stale")
        finally:
            h.release()
        self.assertIn("KEPT:session-dir:cfg-agent-42-1:fsm_run_unfinished", out)
        self.assertTrue((sess / "cfg-agent-42-1").exists())
        self.assertFalse((sess / "cfg-agent-9-1").exists())


class TestSupervisorLeaseHandoff(unittest.TestCase):
    def setUp(self):
        self.f = L.Fixture("fsm-handoff")
        self.f.add_issue(42, "src: add N", L.STORY_BODY)

    def tearDown(self):
        self.f.cleanup()

    def releases(self):
        return [r["argv"] for r in self.f.records("pipeline-helper") if r["argv"][0] == "lease-release"]

    def test_handed_off_lease_released_on_refusal(self):
        # issue mode without --item-id: PREPARE refuses (no_story_item) after the lease check
        rc, out, rid = self.f.cli("run", "issue", "42", "--lease-key", "story-X", "--lease-handoff",
                                  env_extra={"CFGMS_FSM_ALLOW_NO_LEASE": "0"})
        self.assertEqual(rc, 3, out)
        self.assertIn("no_story_item", out)
        self.assertEqual(self.releases(), [["lease-release", "story-X"]])

    def test_lease_without_handoff_untouched_on_refusal(self):
        rc, out, rid = self.f.cli("run", "issue", "42", "--lease-key", "story-X",
                                  env_extra={"CFGMS_FSM_ALLOW_NO_LEASE": "0"})
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.releases(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
