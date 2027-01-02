#!/usr/bin/env python3
"""
Tests: which open epics the cycle may start an owner for.

The founder (through Reeve) sets an epic's project item to Ready when the
epic may be built. owner_start_recommendations gives one entry per epic that
is open, has no sub-issues and that no owner holds: `start` with the launch
command, or `hold` with the reason.

The run rows come from the real run index (scripts/fsm/runindex.py) over run
dirs made in a temp dir, so a change of the row shape fails here.

Run: python3 scripts/tests/test-preflight-owner-start.py
"""
import importlib.util
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PREFLIGHT_PATH = os.path.join(SCRIPT_DIR, "..", "po-cycle-preflight.py")
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)
sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "fsm"))

import runindex  # noqa: E402
import state as statemod  # noqa: E402
import supervisor  # noqa: E402


def _load_preflight():
    spec = importlib.util.spec_from_file_location("preflight", PREFLIGHT_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _epic(n):
    return {"number": n, "title": f"epic {n}", "sub_issues_total": 0,
            "sub_issues_completed": 0, "body_referencing_issues": 0}


def _item(n):
    return {"number": n, "title": f"epic {n}", "item_id": f"PVTI_item{n}"}


def _ready_parsed(pf, nums, deps="None"):
    """The parsed Ready items main() gives apply_owner_epics: an open epic
    with a `## Dependencies` section of `deps` for each number."""
    return [pf.parse_story({"number": n, "title": f"epic {n}", "state": "OPEN",
                            "body": f"## Dependencies\n{deps}\n", "labels": [{"name": "epic"}]})
            for n in nums]


def _board(ready=(), **other):
    state = {"drafts": [], "ready": [_item(n) for n in ready], "fix_cycle": [],
             "in_progress": [], "failed": [], "blocked": []}
    for key, nums in other.items():
        state[key] = [_item(n) for n in nums]
    return state


OWNER = [("PREPARE", "gates_ok", "OWNER")]
REPORTED = OWNER + [("OWNER", "done", "REPORT")]


class OwnerStart(unittest.TestCase):
    def setUp(self):
        self.pf = _load_preflight()
        self.root = Path(tempfile.mkdtemp(prefix="pf-start-"))
        self.base = self.root / "runs"

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def make_run(self, epic, transitions=(), done=False, age=0.0):
        r = statemod.RunDir(f"epic-{epic}-a", base=self.base)
        r.create({"mode": supervisor.EPIC_MODE, "epic": epic, "target": f"epic-{epic}",
                  "key": f"epic-{epic}"})
        for frm, event, to in transitions:
            r.append("transition", frm=frm, event=event, to=to, kind="", reason="")
        if done:
            r.append("terminal_done", state=transitions[-1][2])
        if age:
            old = time.time() - age
            for f in ("run.json", "state.jsonl"):
                os.utime(r.p(f), (old, old))

    def rows(self):
        return runindex.list_runs(self.base) if self.base.exists() else []

    def recs(self, epics, board, leases=(), **kw):
        return self.pf.compute_owner_start_recommendations(
            [_epic(n) for n in epics], board, self.rows(), list(leases), **kw)

    def by(self, *a, **kw):
        return {r["number"]: (r["action"], r["reason"]) for r in self.recs(*a, **kw)}

    def test_a_ready_epic_is_started_with_the_launch_command(self):
        (rec,) = self.recs([7], _board(ready=[7]))
        self.assertEqual(rec, {
            "number": 7, "title": "epic 7", "kind": "epic", "item_id": "PVTI_item7", "action": "start",
            "reason": "ready", "command": "po-act.sh dispatch --epic 7 --item-id PVTI_item7"})

    def test_an_epic_whose_item_is_not_ready_is_held(self):
        recs = self.recs([7, 8], _board(drafts=[7], blocked=[8]))
        self.assertEqual([(r["action"], r["reason"], r["status"], r["item_id"]) for r in recs],
                         [("hold", "not_ready", "Draft", "PVTI_item7"),
                          ("hold", "not_ready", "Blocked", "PVTI_item8")])
        self.assertNotIn("command", recs[0])

    def test_an_epic_with_no_project_item_is_held(self):
        (rec,) = self.recs([7], _board(ready=[8]))
        self.assertEqual((rec["action"], rec["reason"], rec["item_id"]), ("hold", "no_project_item", None))
        self.assertNotIn("command", rec)

    def test_a_draft_item_with_no_issue_number_is_no_epic_item(self):
        board = _board()
        board["ready"] = [{"number": None, "title": "draft", "item_id": "PVTI_draft"}]
        self.assertEqual(self.by([7], board), {7: ("hold", "no_project_item")})

    def test_entries_are_sorted_by_epic_number_and_the_first_gets_the_place(self):
        recs = self.recs([9, 7, 8], _board(ready=[7, 8, 9]), limit=1)
        self.assertEqual([(r["number"], r["action"], r["reason"]) for r in recs],
                         [(7, "start", "ready"), (8, "hold", "owner_limit"), (9, "hold", "owner_limit")])

    def test_a_flake_issue_gets_the_place_before_a_lower_numbered_epic(self):
        epics = [_epic(7), _epic(8), dict(_epic(9), flaky=True)]
        recs = self.pf.compute_owner_start_recommendations(
            epics, _board(ready=[7, 8, 9]), self.rows(), [], limit=1)
        self.assertEqual([(r["number"], r["action"], r["reason"], r.get("flaky")) for r in recs],
                         [(9, "start", "ready", True), (7, "hold", "owner_limit", None),
                          (8, "hold", "owner_limit", None)])

    def test_the_flaky_label_is_read_from_the_epic_query_and_the_issue(self):
        self.assertTrue(self.pf.has_flaky_label({"nodes": [{"name": "epic"}, {"name": "flaky"}]}))
        self.assertTrue(self.pf.has_flaky_label(["Flaky"]))
        self.assertFalse(self.pf.has_flaky_label({"nodes": [{"name": "flake"}]}))
        self.assertFalse(self.pf.has_flaky_label(None))
        st = self.pf.parse_story({"number": 5, "title": "t", "state": "OPEN", "body": "",
                                  "labels": [{"name": "bug"}, {"name": "flaky"}]})
        self.assertTrue(st["is_flaky"])
        st = self.pf.parse_story({"number": 5, "title": "t", "state": "OPEN", "body": "",
                                  "labels": [{"name": "bug"}]})
        self.assertFalse(st["is_flaky"])

    def test_no_limit_starts_every_ready_epic_also_while_an_owner_runs(self):
        self.make_run(5)                                 # an owner runs now
        recs = self.recs([8, 7], _board(ready=[7, 8]))
        self.assertEqual([(r["number"], r["action"], r["reason"]) for r in recs],
                         [(7, "start", "ready"), (8, "start", "ready")])

    def test_an_invalid_limit_holds_every_start(self):
        recs = self.recs([7, 8], _board(ready=[7], drafts=[8]), limit=self.pf.OWNER_LIMIT_INVALID)
        self.assertEqual([(r["number"], r["action"], r["reason"]) for r in recs],
                         [(7, "hold", "owner_limit_invalid"), (8, "hold", "not_ready")])

    def test_free_launch_slots_bound_the_starts(self):
        """A new owner needs one launch slot (`free_slots` already takes off
        the review reserve, which its validator shares)."""
        for slots, starts in ((0, 0), (1, 1), (2, 2), (3, 3), (5, 3)):
            with self.subTest(free_slots=slots):
                recs = self.recs([9, 7, 8], _board(ready=[7, 8, 9]), free_slots=slots)
                self.assertEqual([(r["number"], r["action"], r["reason"]) for r in recs],
                                 [(n, "start", "ready") for n in (7, 8, 9)][:starts]
                                 + [(n, "hold", "resources") for n in (7, 8, 9)][starts:])

    def test_a_validator_waiting_for_capacity_takes_a_slot_from_new_owners(self):
        """A live epic run whose slice waits in VALIDATE for capacity, idle
        past the window (only notes since), still reserves its slot
        (runindex.reserves): the capacity snapshot counts it, and the cycle
        starts one owner fewer."""
        import fcntl
        import json as _json
        r = statemod.RunDir("epic-5-a", base=self.base)
        r.create({"mode": supervisor.EPIC_MODE, "epic": 5, "target": "epic-5", "key": "epic-5"})
        now = time.time()

        def iso(age):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - age))
        recs = [{"seq": 1, "ts": iso(7200), "type": "transition", "frm": "PREPARE", "event": "gates_ok",
                 "to": "OWNER", "kind": "", "reason": ""},
                {"seq": 2, "ts": iso(7000), "type": "slice_transition", "slice": 1, "round": 1,
                 "frm": "SYNC", "event": "rebased", "to": "VALIDATE", "wake": False},
                {"seq": 3, "ts": iso(30), "type": "note", "info": "slice 1: validator waits for capacity"}]
        r.state_file.write_text("".join(_json.dumps(x) + "\n" for x in recs))
        r.p("heartbeat").write_text(f"{int(now)}\n")
        fd = os.open(r.p("lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            for f in ("run.json", "lock"):
                os.utime(r.p(f), (now - 7200, now - 7200))
            reserved = sum(1 for x in self.rows() if runindex.reserves(x))
            self.assertEqual(reserved, 1)
            total = 3   # raw slots of the host before reservations

            def starts(reserved_slots):
                cap = {"raw_free_slots": total - reserved_slots, "review_reserve": 1}
                out = self.recs([7, 8], _board(ready=[7, 8]),
                                free_slots=self.pf.capacity_free_slots(cap))
                return [x["number"] for x in out if x["action"] == "start"]
            self.assertEqual(starts(0), [7, 8], "with no reservation two owners start")
            self.assertEqual(starts(reserved), [7],
                             "the waiting validator's slot leaves room for one owner")
        finally:
            os.close(fd)

    def test_no_capacity_data_holds_nothing_for_resources(self):
        recs = self.recs([7, 8, 9], _board(ready=[7, 8, 9]), free_slots=None)
        self.assertEqual([r["action"] for r in recs], ["start", "start", "start"])

    def test_free_slots_from_the_capacity_snapshot(self):
        f = self.pf.capacity_free_slots
        self.assertEqual(f({"available": True, "free_slots": 2, "raw_free_slots": 3}), 2)
        self.assertEqual(f({"available": False, "free_slots": 0}), 0)
        # with both numbers: raw - reserve (the reserve applies once an owner
        # runs, also on an idle host): an idle host with 2 raw slots and a
        # reserve of 1 has room for no owner
        self.assertEqual(f({"free_slots": 2, "raw_free_slots": 2, "review_reserve": 1}), 1)
        self.assertEqual(f({"free_slots": 3, "raw_free_slots": 3, "review_reserve": 1}), 2)
        self.assertEqual(f({"free_slots": 2, "raw_free_slots": 2, "review_reserve": 0}), 2)
        self.assertEqual(f({"free_slots": 0, "raw_free_slots": 0, "review_reserve": 1}), 0)
        for cap in (None, {}, {"available": None}, {"free_slots": "2"}, {"free_slots": -1},
                    {"free_slots": True}):
            self.assertIsNone(f(cap), cap)

    def test_a_resources_hold_shows_the_numbers_of_the_gate(self):
        # Issue #75: a person can see why a start was held
        d = self.pf.capacity_hold_detail
        mem = {"binding": "mem", "memory_detail": "mem mode=live live_used=9000MB warming=2"}
        self.assertEqual(d(mem), "binding=mem (mem mode=live live_used=9000MB warming=2)")
        self.assertEqual(d({"binding": "cpu", "memory_detail": "mem mode=live"}), "binding=cpu")
        for cap in (None, {}, {"binding": ""}, {"binding": 3}):
            self.assertIsNone(d(cap), cap)
        recs = self.recs([7, 8], _board(ready=[7, 8]), free_slots=1, capacity_detail=d(mem))
        self.assertEqual([(r["action"], r.get("resources_detail")) for r in recs],
                         [("start", None), ("hold", d(mem))])

    def test_the_limit_counts_the_starts_given_in_this_list(self):
        recs = self.recs([7, 8, 9], _board(ready=[7, 8, 9]), limit=2)
        self.assertEqual([r["action"] for r in recs], ["start", "start", "hold"])

    def test_an_epic_that_is_not_ready_takes_no_place(self):
        self.assertEqual(self.by([7, 8], _board(ready=[8], drafts=[7])),
                         {7: ("hold", "not_ready"), 8: ("start", "ready")})

    def test_a_run_that_is_not_ended_takes_a_place(self):
        cases = {"starting": dict(), "crashed": dict(transitions=OWNER, age=3600)}
        for status, kw in cases.items():
            with self.subTest(status=status):
                shutil.rmtree(self.base, ignore_errors=True)
                self.make_run(5, **kw)
                self.assertEqual({r["status"] for r in self.rows()}, {status})
                self.assertEqual(self.by([7], _board(ready=[7]), limit=1), {7: ("hold", "owner_limit")})
                self.assertEqual(self.by([7], _board(ready=[7]), limit=2), {7: ("start", "ready")})

    def test_live_and_hung_rows_take_a_place(self):
        for status in ("live", "hung"):
            with self.subTest(status=status):
                rows = [{"mode": "epic", "key": "epic-5", "status": status, "created": 1}]
                recs = self.pf.compute_owner_start_recommendations([_epic(7)], _board(ready=[7]), rows, [],
                                                                   limit=1)
                self.assertEqual((recs[0]["action"], recs[0]["reason"]), ("hold", "owner_limit"))

    def test_a_run_that_ended_takes_no_place(self):
        self.make_run(5, transitions=REPORTED, done=True)
        self.assertEqual({r["status"] for r in self.rows()}, {"done"})
        self.assertEqual(self.by([7], _board(ready=[7])), {7: ("start", "ready")})

    def test_an_unexpired_epic_lease_takes_a_place(self):
        board = _board(ready=[7])
        self.assertEqual(self.by([7], board, [("epic-5", "other-host", False)], limit=1),
                         {7: ("hold", "owner_limit")})
        self.assertEqual(self.by([7], board, [("epic-5", "other-host", True)], limit=1), {7: ("start", "ready")})
        self.assertEqual(self.by([7], board, [("epic-decompose-5", "h", False), ("story-5", "h", False)],
                                 limit=1),
                         {7: ("start", "ready")})

    def test_a_run_and_its_own_lease_are_one_place(self):
        self.make_run(5)
        self.assertEqual(self.by([7], _board(ready=[7]), [("epic-5", "this-host", False)], limit=2),
                         {7: ("start", "ready")})

    def test_a_broken_develop_holds_a_ready_epic(self):
        self.assertEqual(self.by([7, 8], _board(ready=[7], drafts=[8]), develop_broken=True),
                         {7: ("hold", "develop_broken"), 8: ("hold", "not_ready")})

    def test_an_unreadable_run_index_or_lease_list_holds_a_ready_epic(self):
        self.assertEqual(self.by([7], _board(ready=[7]), holders_unknown=True), {7: ("hold", "degraded")})

    def test_the_limit_from_the_environment(self):
        limit = self.pf.owner_run_limit
        self.assertIsNone(limit({}))                         # not set: no limit
        self.assertIsNone(limit({"CFGMS_OWNER_MAX_RUNS": ""}))
        self.assertIsNone(limit({"CFGMS_OWNER_MAX_RUNS": "  "}))
        self.assertEqual(limit({"CFGMS_OWNER_MAX_RUNS": "3"}), 3)
        self.assertEqual(limit({"CFGMS_OWNER_MAX_RUNS": " 2 "}), 2)
        self.assertEqual(limit({"CFGMS_OWNER_MAX_RUNS": "0"}), 0)
        for bad in ("many", "1.5", "-1", "+1", "\u0663"):
            self.assertEqual(limit({"CFGMS_OWNER_MAX_RUNS": bad}), self.pf.OWNER_LIMIT_INVALID, bad)

    def test_a_limit_of_zero_starts_nothing(self):
        self.assertEqual(self.by([7], _board(ready=[7]), limit=0), {7: ("hold", "owner_limit")})

    def test_dispatch_blocked_follows_the_code_health_gate(self):
        f = self.pf.dispatch_blocked
        self.assertTrue(f({"ok": False}))
        self.assertFalse(f({"ok": True}))
        self.assertFalse(f({"ok": False, "skipped": True}))

    def test_an_epic_that_an_owner_holds_is_not_in_the_list(self):
        """The list is made from epics_undecomposed after apply_owner_run_epics
        took the held epics out, as main() does."""
        self.make_run(7)
        out = {"epics_undecomposed": [_epic(7), _epic(8)]}
        self.pf.apply_owner_run_epics(out, self.rows(), [])
        recs = self.pf.compute_owner_start_recommendations(
            out["epics_undecomposed"], _board(ready=[7, 8]), self.rows(), [], limit=1)
        self.assertEqual([(r["number"], r["action"], r["reason"]) for r in recs],
                         [(8, "hold", "owner_limit")])

    def test_a_ready_epic_is_never_a_story_dispatch(self):
        story = self.pf.parse_story({"number": 7, "title": "epic 7", "body": "",
                                     "labels": [{"name": "epic"}]})
        story["item_id"] = "PVTI_item7"
        (rec,) = self.pf.compute_dispatch_recommendations([story], [], {}, {"linux"})
        self.assertEqual(rec["action"], "hold")
        self.assertIn("owner_start_recommendations", rec["reason"])
        self.assertNotIn("stale_board", rec)

    def test_ready_wins_when_an_issue_has_two_items(self):
        board = _board()
        board["drafts"] = [{"number": 7, "title": "epic 7", "item_id": "PVTI_draft"}]
        board["ready"] = [{"number": 7, "title": "epic 7", "item_id": "PVTI_ready"}]
        (rec,) = self.recs([7], board)
        self.assertEqual((rec["action"], rec["item_id"]), ("start", "PVTI_ready"))


class FlakeQuarantineCandidates(unittest.TestCase):
    """The preflight reads the validator's flake repeat record
    (<validator home>/flakes/repeats.jsonl) safely for orc."""

    def setUp(self):
        self.pf = _load_preflight()
        self.root = Path(tempfile.mkdtemp(prefix="pf-flake-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.path = self.root / "repeats.jsonl"

    def write(self, *lines):
        self.path.write_text("".join(ln + "\n" for ln in lines))

    def test_a_missing_file_gives_nothing(self):
        self.assertEqual(self.pf.flake_quarantine_candidates(self.path), [])

    def test_one_entry_per_test_with_count_and_last_run(self):
        self.write('{"at": "2026-12-20T01:00:00Z", "validator": "cfg-validate-epic-7", '
                   '"tests": [{"package": "pkg/x", "test": "TestSlowLease", "issues": [7001]}]}',
                   "not json",
                   '["a list"]',
                   '{"tests": {"TestOldFormat": [1]}}',
                   '{"tests": [{"package": "pkg/x", "test": "bad name", "issues": [1]}, '
                   '{"package": "pkg/x", "test": "TestNoIssue", "issues": []}, '
                   '{"package": "pkg/x", "test": "TestBadIssue", "issues": ["7"]}, '
                   '{"test": "TestNoPkg", "issues": [1]}, "x", '
                   '{"package": "/abs", "test": "TestBadPkg", "issues": [1]}]}',
                   '{"at": "2026-12-20T03:00:00Z", "validator": "cfg-validate-epic-9", '
                   '"tests": [{"package": "pkg/x", "test": "TestSlowLease", "issues": [7001, 7002]}, '
                   '{"package": "pkg/y", "test": "TestSlowLease", "issues": [7003]}, '
                   '{"package": "cmd/steward", "test": "TestRepair_BakedHost", "issues": [6407]}]}')
        self.assertEqual(self.pf.flake_quarantine_candidates(self.path), [
            {"package": "cmd/steward", "test": "TestRepair_BakedHost", "issues": [6407],
             "count": 1, "last_at": "2026-12-20T03:00:00Z",
             "last_validator": "cfg-validate-epic-9"},
            {"package": "pkg/x", "test": "TestSlowLease", "issues": [7001, 7002], "count": 2,
             "last_at": "2026-12-20T03:00:00Z", "last_validator": "cfg-validate-epic-9"},
            {"package": "pkg/y", "test": "TestSlowLease", "issues": [7003], "count": 1,
             "last_at": "2026-12-20T03:00:00Z", "last_validator": "cfg-validate-epic-9"},
        ])

    def test_only_the_end_of_a_large_file_is_read(self):
        old = '{"at": "2026-12-01T00:00:00Z", "tests": [{"package": "p", "test": "TestOld", "issues": [1]}]}'
        new = '{"at": "2026-12-20T00:00:00Z", "tests": [{"package": "p", "test": "TestNew", "issues": [2]}]}'
        self.write(*([old] * 50 + [new]))
        got = self.pf.flake_quarantine_candidates(self.path, max_bytes=len(new) + 10)
        self.assertEqual([e["test"] for e in got], ["TestNew"])

    def test_a_symlink_or_a_directory_is_not_read(self):
        real = self.root / "real.jsonl"
        real.write_text('{"tests": [{"package": "p", "test": "TestA", "issues": [1]}]}\n')
        self.path.symlink_to(real)
        self.assertEqual(self.pf.flake_quarantine_candidates(self.path), [])
        self.assertEqual(self.pf.flake_quarantine_candidates(self.root), [])

    def test_the_default_path_is_in_the_validator_home(self):
        home = self.root / "home"
        (home / "flakes").mkdir(parents=True)
        (home / "flakes" / "repeats.jsonl").write_text('{"tests": [{"package": "p", "test": "TestA", "issues": [5]}]}\n')
        old = os.environ.get("CFGMS_VALIDATOR_HOME")
        os.environ["CFGMS_VALIDATOR_HOME"] = str(home)
        try:
            got = self.pf.flake_quarantine_candidates()
        finally:
            os.environ["CFGMS_VALIDATOR_HOME"] = old
        self.assertEqual([(e["test"], e["issues"]) for e in got], [("TestA", [5])])


def _issue(n, labels=("internal",), state="OPEN"):
    return {"number": n, "title": f"issue {n}", "body": "", "state": state,
            "labels": [{"name": l} for l in labels]}


class PlainIssueOwner(unittest.TestCase):
    """A plain Ready issue (a feature or a bug fix, no `epic` label) goes to
    an owner when it has no parent, no sub-issues, no story PR or run, and no
    owner holds it (plain_issue_owner_candidates)."""

    def setUp(self):
        self.pf = _load_preflight()
        self.root = Path(tempfile.mkdtemp(prefix="pf-plain-"))
        self.base = self.root / "runs"

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def parsed(self, *issues):
        out = []
        for i in issues:
            st = self.pf.parse_story(i)
            st["item_id"] = f"PVTI_item{i['number']}"
            out.append(st)
        return out

    def rows(self):
        return runindex.list_runs(self.base) if self.base.exists() else []

    def cands(self, issues, parents, prs=(), leases=(), caps=None):
        return self.pf.plain_issue_owner_candidates(self.parsed(*issues), list(prs), parents,
                                                    self.rows(), list(leases), caps)

    NONE = {"parent": None, "sub_issues_total": 0}

    def test_a_plain_ready_issue_is_a_candidate_and_starts(self):
        cands, path = self.cands([_issue(44)], {44: self.NONE})
        self.assertEqual(cands, [{"number": 44, "title": "issue 44", "kind": "issue"}])
        self.assertEqual(path, {44})
        (rec,) = self.pf.compute_owner_start_recommendations(cands, _board(ready=[44]), [], [])
        self.assertEqual(rec, {"number": 44, "title": "issue 44", "kind": "issue", "item_id": "PVTI_item44",
                               "action": "start", "reason": "ready",
                               "command": "po-act.sh dispatch --epic 44 --item-id PVTI_item44"})

    def test_a_flaky_plain_issue_is_marked_and_starts_first(self):
        cands, _ = self.cands([_issue(44), _issue(50, labels=("internal", "bug", "flaky"))],
                              {44: self.NONE, 50: self.NONE})
        self.assertEqual(cands, [{"number": 44, "title": "issue 44", "kind": "issue"},
                                 {"number": 50, "title": "issue 50", "kind": "issue", "flaky": True}])
        recs = self.pf.compute_owner_start_recommendations(cands, _board(ready=[44, 50]), [], [],
                                                           free_slots=1)
        self.assertEqual([(r["number"], r["action"], r["reason"]) for r in recs],
                         [(50, "start", "ready"), (44, "hold", "resources")])

    def test_the_same_start_rules_apply(self):
        cands, _ = self.cands([_issue(44)], {44: self.NONE})
        (rec,) = self.pf.compute_owner_start_recommendations(cands, _board(ready=[44]), [], [],
                                                             develop_broken=True)
        self.assertEqual(rec["reason"], "develop_broken")
        (rec,) = self.pf.compute_owner_start_recommendations(cands, _board(ready=[44]), [], [],
                                                             holders_unknown=True)
        self.assertEqual(rec["reason"], "degraded")
        (rec,) = self.pf.compute_owner_start_recommendations(cands, _board(ready=[44]), [], [], limit=0)
        self.assertEqual(rec["reason"], "owner_limit")
        (rec,) = self.pf.compute_owner_start_recommendations(cands, _board(ready=[44]), [], [], free_slots=0)
        self.assertEqual(rec["reason"], "resources")

    def test_a_sub_issue_stays_in_the_story_flow(self):
        cands, path = self.cands([_issue(45)], {45: {"parent": 7, "sub_issues_total": 0}})
        self.assertEqual((cands, path), ([], set()))

    def test_an_issue_with_sub_issues_is_not_a_candidate(self):
        cands, path = self.cands([_issue(46)], {46: {"parent": None, "sub_issues_total": 2}})
        self.assertEqual((cands, path), ([], set()))

    def test_an_open_story_pr_or_a_closing_reference_keeps_it_in_the_story_flow(self):
        for pr in ({"headRefName": "feature/story-44-agent", "closing_issue_numbers": []},
                   {"headRefName": "fix/x", "closing_issue_numbers": [44]}):
            cands, path = self.cands([_issue(44)], {44: self.NONE}, prs=[pr])
            self.assertEqual((cands, path), ([], set()), pr)

    def test_a_live_story_lease_or_an_unfinished_story_run_keeps_it_in_the_story_flow(self):
        cands, path = self.cands([_issue(44)], {44: self.NONE}, leases=[("story-PVTI_item44", "h", False)])
        self.assertEqual((cands, path), ([], set()))
        r = statemod.RunDir("story-44-a", base=self.base)
        r.create({"mode": "implement", "issue": 44, "target": "story-44", "key": "story-44"})
        cands, path = self.cands([_issue(44)], {44: self.NONE})
        self.assertEqual((cands, path), ([], set()))

    def test_an_unknown_parent_is_held_from_both_paths(self):
        cands, path = self.cands([_issue(44)], {})
        self.assertEqual(cands, [{"number": 44, "title": "issue 44", "kind": "issue",
                                  "hold_reason": "parent_unknown"}])
        self.assertEqual(path, {44})
        (rec,) = self.pf.compute_owner_start_recommendations(cands, _board(ready=[44]), [], [])
        self.assertEqual((rec["action"], rec["reason"], rec["kind"]), ("hold", "parent_unknown", "issue"))

    def test_an_issue_an_owner_holds_is_no_new_candidate_and_no_story(self):
        cands, path = self.cands([_issue(44)], {44: self.NONE}, leases=[("epic-44", "h", False)])
        self.assertEqual((cands, path), ([], {44}))

    def test_an_epic_or_a_closed_issue_is_not_a_plain_candidate(self):
        cands, path = self.cands([_issue(7, labels=["epic"]), _issue(44, state="CLOSED")],
                                 {7: self.NONE, 44: self.NONE})
        self.assertEqual((cands, path), ([], set()))

    def test_the_story_dispatch_holds_an_owner_path_issue(self):
        (st,) = self.parsed(_issue(44))
        st["owner_path"] = True
        (rec,) = self.pf.compute_dispatch_recommendations([st], [], {}, {"linux"})
        self.assertEqual(rec["action"], "hold")
        self.assertIn("owner_start_recommendations", rec["reason"])
        self.assertTrue(rec["owner_path"])
        (st,) = self.parsed(_issue(45))
        (rec,) = self.pf.compute_dispatch_recommendations([st], [], {}, {"linux"})
        self.assertNotIn("owner_path", rec)

    def test_reviewer_cases_fix_issue_windows_issue_community_issue(self):
        """#101 a create-fix-issue shape (bug, internal) starts; #102 needs
        windows: no owner, its story routing stays; #103 community: hold
        not_internal, its story path stays."""
        issues = [_issue(101, ("bug", "internal")), _issue(102, ("bug", "internal", "needs-windows")),
                  _issue(103, ("community",))]
        parents = {n: self.NONE for n in (101, 102, 103)}
        for caps in (None, {"linux"}, {"linux", "windows"}):
            cands, path = self.cands(issues, parents, caps=caps)
            self.assertEqual([(c["number"], c.get("hold_reason")) for c in cands],
                             [(101, None), (103, "not_internal")], caps)
            self.assertEqual(path, {101}, caps)
        recs = self.pf.compute_owner_start_recommendations(cands, _board(ready=[101, 102, 103]), [], [])
        self.assertEqual([(r["number"], r["action"], r["reason"]) for r in recs],
                         [(101, "start", "ready"), (103, "hold", "not_internal")])
        # the story dispatch as before for #102 (routed to windows) and #103
        sts = self.parsed(*issues)
        for st in sts:
            if st["number"] in path:
                st["owner_path"] = True
        recs = {r["number"]: r for r in self.pf.compute_dispatch_recommendations(sts, [], {}, {"linux"})}
        self.assertTrue(recs[101].get("owner_path"))
        self.assertNotIn("owner_path", recs[102])
        self.assertIn("windows", recs[102]["reason"])
        self.assertNotIn("owner_path", recs[103])

    def test_an_issue_without_internal_is_held_and_left_to_the_story_path(self):
        for labels in ((), ("community",), ("bug",)):
            cands, path = self.cands([_issue(44, labels)], {44: self.NONE})
            self.assertEqual((cands, path), ([{"number": 44, "title": "issue 44", "kind": "issue",
                                               "hold_reason": "not_internal"}], set()), labels)
        # also when the parent state is unknown: never the owner path
        cands, path = self.cands([_issue(44, ())], {})
        self.assertEqual(([c.get("hold_reason") for c in cands], path), (["not_internal"], set()))

    def test_the_parent_state_comes_with_the_issue_batch(self):
        """No GitHub call of its own (the preflight's budget is 3): the issue
        batch reads parent and subIssuesSummary, and only an issue node with
        both fields gives a parent state."""
        seen = []

        def fake(query):
            seen.append(query)
            return {"data": {"repository": {
                "i44": {"number": 44, "title": "a", "body": "", "state": "OPEN", "labels": {"nodes": []},
                        "parent": None, "subIssuesSummary": {"total": 0}},
                "i45": {"number": 45, "title": "b", "body": "", "state": "OPEN", "labels": {"nodes": []},
                        "parent": {"number": 7}, "subIssuesSummary": {"total": 0}},
                "i46": {"number": 46, "title": "c", "body": "", "state": "OPEN", "labels": {"nodes": []}},
                "p44": None, "p45": None, "p46": None}}}
        self.pf.gh_graphql_tolerant = fake
        bodies = self.pf.gh_graphql_issues_batch([44, 45, 46])
        self.assertEqual(len(seen), 1)
        self.assertIn("parent { number } subIssuesSummary { total }", seen[0])
        self.assertEqual(self.pf.issue_parents_from_batch(bodies, [44, 45, 46, 47]),
                         {44: self.NONE, 45: {"parent": 7, "sub_issues_total": 0}})


OWNER_FLOW = "<!-- owner-flow -->"


def _draft(item_id, body, title="draft"):
    """A Ready private draft as main() gives it: no number, the parsed body,
    and the owner_draft_hold of the body."""
    return {"item_id": item_id, "title": title, "body": body}


class DraftOwner(unittest.TestCase):
    """A Ready private draft (ADR-015 `--defer`) with the owner-flow marker
    goes to an owner (draft_owner_candidates); its body becomes public only
    at the start (`po-act.sh dispatch --draft`, po_act_dispatch_draft.test.sh)."""

    BODY = OWNER_FLOW + "\n## Dependencies\nNone\n## Files In Scope\n- `a.go`\n"

    def setUp(self):
        self.pf = _load_preflight()
        self.root = Path(tempfile.mkdtemp(prefix="pf-draft-"))
        self.base = self.root / "runs"

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def parsed(self, *drafts):
        out = []
        for d in drafts:
            st = self.pf.parse_story({"number": None, "title": d["title"], "body": d["body"],
                                      "state": "OPEN", "labels": []})
            st["item_id"] = d["item_id"]
            st["owner_draft_hold"] = self.pf.owner_draft_hold(d["body"], st.get("requires_env"))
            out.append(st)
        return out

    def rows(self):
        return runindex.list_runs(self.base) if self.base.exists() else []

    def cands(self, drafts, leases=(), caps=None):
        return self.pf.draft_owner_candidates(self.parsed(*drafts), self.rows(), list(leases), caps)

    @staticmethod
    def board(*item_ids, status="ready"):
        b = _board()
        b[status] = [{"number": None, "title": "draft", "item_id": i} for i in item_ids]
        return b

    def test_a_marked_ready_draft_starts_with_the_draft_command(self):
        cands, path = self.cands([_draft("PVTI_draftA1", self.BODY)])
        self.assertEqual(cands, [{"number": None, "item_id": "PVTI_draftA1", "title": "draft",
                                  "kind": "draft"}])
        self.assertEqual(path, {"PVTI_draftA1"})
        (rec,) = self.pf.compute_owner_start_recommendations(cands, self.board("PVTI_draftA1"), [], [])
        self.assertEqual(rec, {"number": None, "title": "draft", "kind": "draft",
                               "item_id": "PVTI_draftA1", "action": "start", "reason": "ready",
                               "command": "po-act.sh dispatch --draft PVTI_draftA1"})

    def test_a_draft_without_the_marker_is_no_candidate_and_keeps_the_story_flow(self):
        body = "## Dependencies\nNone\n"
        for b in (body, body + "<!-- owner flow -->", body + "owner-flow"):
            cands, path = self.cands([_draft("PVTI_draftB1", b)])
            self.assertEqual((cands, path), ([], set()), b)
        (st,) = self.parsed(_draft("PVTI_draftB1", body))
        (rec,) = self.pf.compute_dispatch_recommendations([st], [], {}, {"linux"})
        self.assertEqual(rec["action"], "dispatch")
        self.assertNotIn("owner_path", rec)

    def test_the_marker_in_any_case_and_spacing(self):
        for m in ("<!--owner-flow-->", "<!--   OWNER-FLOW\t-->", "<!-- Owner-Flow -->"):
            cands, _ = self.cands([_draft("PVTI_draftC1", m + "\n## Dependencies\nNone\n")])
            self.assertEqual([c["item_id"] for c in cands], ["PVTI_draftC1"], m)

    def test_the_story_dispatch_holds_a_marked_draft(self):
        (st,) = self.parsed(_draft("PVTI_draftA1", self.BODY))
        st["owner_path"] = True
        (rec,) = self.pf.compute_dispatch_recommendations([st], [], {}, {"linux"})
        self.assertEqual((rec["action"], rec["owner_path"]), ("hold", True))
        self.assertIn("dispatch --draft", rec["reason"])

    def test_a_private_security_draft_is_held_for_the_founder_from_both_paths(self):
        body = OWNER_FLOW + "\n<!-- private-security-draft -->\n## Dependencies\nNone\n"
        cands, path = self.cands([_draft("PVTI_draftD1", body)])
        self.assertEqual([c.get("hold_reason") for c in cands], ["private_security_draft"])
        self.assertEqual(path, {"PVTI_draftD1"})
        (rec,) = self.pf.compute_owner_start_recommendations(cands, self.board("PVTI_draftD1"), [], [])
        self.assertEqual((rec["action"], rec["reason"]), ("hold", "private_security_draft"))
        self.assertNotIn("command", rec)

    def test_a_draft_with_a_parent_epic_is_held(self):
        for ref in ("Parent epic: #12", "parent epic #12", "Parent Epic 12"):
            cands, path = self.cands([_draft("PVTI_draftE1", f"{OWNER_FLOW}\n{ref}\n## Dependencies\nNone\n")])
            self.assertEqual([c.get("hold_reason") for c in cands], ["draft_has_parent_epic"], ref)
            self.assertEqual(path, {"PVTI_draftE1"})

    def test_the_private_security_marker_in_any_case_and_spacing(self):
        for m in ("<!--PRIVATE-SECURITY-DRAFT-->", "<!--   Private-Security-Draft\t-->"):
            cands, path = self.cands([_draft("PVTI_draftD2", f"{OWNER_FLOW}\n{m}\n## Dependencies\nNone\n")])
            self.assertEqual([c.get("hold_reason") for c in cands], ["private_security_draft"], m)
            self.assertEqual(path, {"PVTI_draftD2"}, m)

    # ── a marked draft WITHOUT owner-flow (the private-draft guard) ─────────
    # `pipeline-helper.sh file-private-fix` files a draft that has the marker
    # and no owner-flow marker. Without a hold it would go to the story flow,
    # and a story dispatch converts a draft to a public issue.
    NO_FLOW = "<!-- private-security-draft -->\n## Dependencies\nNone\n## Files In Scope\n- `a.go`\n"

    def test_a_marked_draft_without_owner_flow_is_held_for_the_founder_from_both_paths(self):
        for m in ("<!-- private-security-draft -->", "<!--PRIVATE-SECURITY-DRAFT-->",
                  "<!--   Private-Security-Draft\t-->", "<!--\nprivate-security-draft\n-->"):
            self.assertEqual(self.pf.owner_draft_hold(m + "\n## Dependencies\nNone\n"),
                             "private_security_draft", m)
            cands, path = self.cands([_draft("PVTI_draftP1", m + "\n## Dependencies\nNone\n")])
            self.assertEqual([c.get("hold_reason") for c in cands], ["private_security_draft"], m)
            self.assertEqual(path, {"PVTI_draftP1"}, m)
        (rec,) = self.pf.compute_owner_start_recommendations(
            self.cands([_draft("PVTI_draftP1", self.NO_FLOW)])[0], self.board("PVTI_draftP1"), [], [])
        self.assertEqual((rec["action"], rec["reason"]), ("hold", "private_security_draft"))
        self.assertNotIn("command", rec)

    def test_the_story_dispatch_holds_a_marked_draft_without_owner_flow(self):
        (st,) = self.parsed(_draft("PVTI_draftP2", self.NO_FLOW))
        self.assertEqual(st["owner_draft_hold"], "private_security_draft")
        # what main() does: the item IDs of draft_owner_candidates are held
        _, path = self.cands([_draft("PVTI_draftP2", self.NO_FLOW)])
        st["owner_path"] = st["item_id"] in path
        (rec,) = self.pf.compute_dispatch_recommendations([st], [], {}, {"linux"})
        self.assertEqual(rec["action"], "hold")
        self.assertTrue(rec["owner_path"])
        self.assertIn("private_security_draft", rec["reason"])
        self.assertNotIn("dispatch --draft", rec["reason"])

    def test_a_marked_draft_without_owner_flow_is_held_even_with_a_story_lease(self):
        cands, path = self.cands([_draft("PVTI_draftP3", self.NO_FLOW)],
                                 leases=[("story-PVTI_draftP3", "h", False)])
        self.assertEqual([c.get("hold_reason") for c in cands], ["private_security_draft"])
        self.assertEqual(path, {"PVTI_draftP3"})

    def test_a_clean_draft_without_owner_flow_still_keeps_the_story_flow(self):
        body = "## Dependencies\nNone\n## Files In Scope\n- `a.go`\n"
        self.assertEqual(self.pf.owner_draft_hold(body), "not_owner_flow")
        self.assertEqual(self.cands([_draft("PVTI_draftP4", body)]), ([], set()))

    def test_the_draft_start_refuses_a_marked_draft_without_owner_flow(self):
        item = {"item_id": "PVTI_draftP5", "issue_num": None, "status": "Ready", "title": "t",
                "body": self.NO_FLOW}
        self.assertEqual(self.pf.owner_draft_start_check(item), ("refuse", "private_security_draft"))

    def test_the_marker_pattern_of_the_guard_is_the_preflights(self):
        """lib/private-marker.py (the guard of pipeline-helper.sh and
        project-queue.sh) holds its own copy of the pattern: it must stay the
        preflight's, and its owner routing markers the preflight's and
        fsm/outputs.py's."""
        spec = importlib.util.spec_from_file_location(
            "private_marker", os.path.join(SCRIPT_DIR, "..", "lib", "private-marker.py"))
        pm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pm)
        self.assertEqual(pm.PRIVATE_SECURITY_MARKER_RE.pattern, self.pf.PRIVATE_SECURITY_MARKER_RE.pattern)
        self.assertEqual(pm.PRIVATE_SECURITY_MARKER_RE.flags, self.pf.PRIVATE_SECURITY_MARKER_RE.flags)
        import outputs  # noqa: E402  (scripts/fsm, on sys.path above)
        samples = ["<!-- owner-flow -->", "<!--OWNER-FLOW-->", "<!--\n owner-followup \n-->",
                   "<!-- private-security-draft -->", "<!-- cap: cms -->", "owner-flow", "<!-- other -->"]
        # The three places that hold the private marker match the same variants.
        variants = ["<!-- private-security-draft -->", "<!--private-security-draft-->",
                    "<!--PRIVATE-SECURITY-DRAFT-->", "<!--   Private-Security-Draft\t-->",
                    "<!--\nprivate-security-draft\n-->", "<!--\r\n private-security-draft \r\n-->",
                    "x <!-- private-security-draft --> y", "<!-- private-security-draft",
                    "<!-- private security draft -->", "<!-- private-security-draft2 -->",
                    "private-security-draft", "<!-- xprivate-security-draft -->", ""]
        for t in variants:
            want = bool(self.pf.PRIVATE_SECURITY_MARKER_RE.search(t))
            self.assertEqual(bool(pm.PRIVATE_SECURITY_MARKER_RE.search(t)), want, repr(t))
            self.assertEqual(bool(outputs._RESERVED_MARKER_RE.search(t)), want, repr(t))
        for t in samples:
            self.assertEqual(bool(pm.FORBIDDEN_RE.search(t)),
                             bool(self.pf.OWNER_FLOW_MARKER_RE.search(t)) or "owner-followup" in t.lower(), t)
            self.assertEqual(bool(pm.PRIVATE_SECURITY_MARKER_RE.search(t)),
                             bool(outputs._RESERVED_MARKER_RE.search(t)) and "private-security" in t.lower(), t)

    def test_a_held_draft_for_another_environment_is_held_from_both_paths(self):
        """A windows private-security (or parent-epic) draft with the marker
        is held from the story dispatch on every host, so no story dispatch
        publishes it."""
        for extra, reason in (("<!-- private-security-draft -->", "private_security_draft"),
                              ("Parent epic: #12", "draft_has_parent_epic")):
            body = f"{OWNER_FLOW}\n{extra}\n## Environment\nwindows\n## Dependencies\nNone\n"
            for caps in (None, {"linux"}, {"linux", "windows"}, {"windows"}):
                cands, path = self.cands([_draft("PVTI_draftH1", body)], caps=caps)
                self.assertEqual([c.get("hold_reason") for c in cands], [reason], (reason, caps))
                self.assertEqual(path, {"PVTI_draftH1"}, (reason, caps))

    def test_owner_draft_dependency_hold_is_the_owner_rule(self):
        hold = self.pf.owner_draft_dependency_hold
        issues = lambda nums: {n: {"number": n, "state": {77: "OPEN", 78: "CLOSED"}[n], "body": ""}
                               for n in nums if n in (77, 78)}
        items = {"PVTI_depdraft01": {"issue_num": None, "status": "Ready"},
                 "PVTI_depdraft02": {"issue_num": 78, "status": "Done"}}

        def get_item(i):
            if i not in items:
                raise RuntimeError("get-item failed")
            return items[i]
        kw = {"fetch_issues": issues, "get_item": get_item}
        self.assertIsNone(hold("## Dependencies\nNone\n", **kw))
        self.assertIsNone(hold("## Dependencies\n- #78\n", **kw))
        self.assertIsNone(hold("## Dependencies\n- #77 — file-conflict: both edit a.go\n", **kw))
        self.assertIsNone(hold("## Dependencies\n- PVTI_depdraft02\n", **kw))
        self.assertEqual(hold("## Dependencies\n- #77\n", **kw)["reason"], "dependency_open")
        self.assertEqual(hold("## Dependencies\n- #79\n", **kw)["reason"], "dependency_unknown")
        r = hold("## Dependencies\n- PVTI_depdraft01\n", **kw)
        self.assertEqual((r["reason"], r["blocked_by_drafts"]), ("dependency_open", ["PVTI_depdraft01"]))
        self.assertEqual(hold("## Dependencies\n- PVTI_nosuchdraft\n", **kw)["reason"], "dependency_unknown")

    def test_a_draft_for_another_environment_keeps_its_story_routing(self):
        body = OWNER_FLOW + "\n## Environment\nwindows\n## Dependencies\nNone\n"
        for caps in (None, {"linux"}, {"linux", "windows"}):
            cands, path = self.cands([_draft("PVTI_draftF1", body)], caps=caps)
            self.assertEqual((cands, path), ([], set()), caps)

    def test_a_live_story_lease_or_an_unfinished_run_on_the_item_keeps_it_in_the_story_flow(self):
        cands, path = self.cands([_draft("PVTI_draftA1", self.BODY)],
                                 leases=[("story-PVTI_draftA1", "h", False)])
        self.assertEqual((cands, path), ([], set()))
        r = statemod.RunDir("story-x-a", base=self.base)
        r.create({"mode": "implement", "issue": None, "item_id": "PVTI_draftA1",
                  "target": "PVTI_draftA1", "key": "story-PVTI_draftA1"})
        cands, path = self.cands([_draft("PVTI_draftA1", self.BODY)])
        self.assertEqual((cands, path), ([], set()))

    def test_the_same_holds_as_an_issue(self):
        cands, _ = self.cands([_draft("PVTI_draftA1", self.BODY)])
        board = self.board("PVTI_draftA1")
        recs = self.pf.compute_owner_start_recommendations
        self.assertEqual(recs(cands, board, [], [], develop_broken=True)[0]["reason"], "develop_broken")
        self.assertEqual(recs(cands, board, [], [], holders_unknown=True)[0]["reason"], "degraded")
        self.assertEqual(recs(cands, board, [], [], limit=0)[0]["reason"], "owner_limit")
        self.assertEqual(recs(cands, board, [], [], limit=self.pf.OWNER_LIMIT_INVALID)[0]["reason"],
                         "owner_limit_invalid")
        self.assertEqual(recs(cands, board, [], [], free_slots=0)[0]["reason"], "resources")
        (rec,) = recs(cands, self.board("PVTI_draftA1", status="drafts"), [], [])
        self.assertEqual((rec["reason"], rec["status"]), ("not_ready", "Draft"))
        (rec,) = recs(cands, _board(), [], [])
        self.assertEqual(rec["reason"], "no_project_item")

    def test_dependencies_hold_a_draft_by_its_item_id(self):
        drafts = [_draft("PVTI_draftG1", OWNER_FLOW + "\n## Dependencies\n- #77\n")]
        parsed = self.parsed(*drafts)
        cands, _ = self.pf.draft_owner_candidates(parsed, [], [], None)
        holds = self.pf.owner_dependency_holds(cands, parsed, ({77: "OPEN"}, {}, {}))
        self.assertEqual(list(holds), ["PVTI_draftG1"])
        (rec,) = self.pf.compute_owner_start_recommendations(cands, self.board("PVTI_draftG1"), [], [],
                                                             dependency_holds=holds)
        self.assertEqual((rec["action"], rec["reason"], rec["blocked_by"]), ("hold", "dependency_open", [77]))
        holds = self.pf.owner_dependency_holds(cands, parsed, ({77: "CLOSED"}, {}, {}))
        (rec,) = self.pf.compute_owner_start_recommendations(cands, self.board("PVTI_draftG1"), [], [],
                                                             dependency_holds=holds)
        self.assertEqual(rec["action"], "start")
        # a draft missing from the map is never a start
        (rec,) = self.pf.compute_owner_start_recommendations(cands, self.board("PVTI_draftG1"), [], [],
                                                             dependency_holds={})
        self.assertEqual(rec["reason"], "dependency_unknown")

    def test_a_draft_takes_a_start_place_after_the_issues(self):
        cands, _ = self.cands([_draft("PVTI_draftA1", self.BODY)])
        board = self.board("PVTI_draftA1")
        board["ready"].append(_item(44))
        recs = self.pf.compute_owner_start_recommendations(
            [{"number": 44, "title": "issue 44", "kind": "issue"}] + cands, board, [], [], free_slots=1)
        self.assertEqual([(r["number"], r["action"], r["reason"]) for r in recs],
                         [(44, "start", "ready"), (None, "hold", "resources")])

    def test_apply_owner_epics_lists_the_draft_and_its_owner_path(self):
        out = {"epics_undecomposed": [], "pipeline_state": self.board("PVTI_draftA1", "PVTI_draftB1")}
        parsed = self.parsed(_draft("PVTI_draftA1", self.BODY),
                             _draft("PVTI_draftB1", "## Dependencies\nNone\n"))
        os.environ["CFGMS_FSM_RUNS_DIR"] = str(self.base)
        self.addCleanup(os.environ.pop, "CFGMS_FSM_RUNS_DIR", None)
        self.pf._lease_list_rows = lambda: []
        self.pf.apply_owner_epics(out, {"ok": True}, [], ready_parsed=parsed, prs=[], parents={},
                                  dependencies=({}, {}, {}), fetch_comments=lambda *a: [])
        self.assertEqual(out["owner_path_drafts"], ["PVTI_draftA1"])
        self.assertEqual([(r["item_id"], r["action"]) for r in out["owner_start_recommendations"]],
                         [("PVTI_draftA1", "start")])

    def test_the_preflight_writes_nothing_to_github_for_a_draft(self):
        """draft_owner_candidates and compute_owner_start_recommendations
        make no call: any subprocess call fails the test."""
        import subprocess as sp
        real = sp.run

        def boom(*a, **kw):
            raise AssertionError(f"subprocess call: {a[:1]}")
        sp.run = boom
        self.addCleanup(setattr, sp, "run", real)
        cands, _ = self.cands([_draft("PVTI_draftA1", self.BODY)])
        self.pf.compute_owner_start_recommendations(cands, self.board("PVTI_draftA1"), [], [])


class OwnerDraftStartCheck(unittest.TestCase):
    """owner_draft_start_check: the decision `po-act.sh dispatch --draft`
    takes after it holds the draft lease."""

    def setUp(self):
        self.pf = _load_preflight()

    def item(self, **kw):
        base = {"item_id": "PVTI_draftA1", "issue_num": None, "status": "Ready",
                "title": "t", "body": OWNER_FLOW + "\n## Dependencies\nNone\n"}
        base.update(kw)
        return base

    def test_decisions(self):
        chk = self.pf.owner_draft_start_check
        self.assertEqual(chk(self.item()), ("draft", ""))
        self.assertEqual(chk(self.item(issue_num=812)), ("materialized", 812))
        # an item that is already an issue gets the same rules (status, body)
        self.assertEqual(chk(self.item(issue_num=812, status="In Progress")), ("refuse", "not_ready"))
        self.assertEqual(chk(self.item(issue_num=812, body="")), ("refuse", "not_owner_flow"))
        self.assertEqual(chk(self.item(issue_num=812, body=OWNER_FLOW + "<!--PRIVATE-SECURITY-DRAFT-->")),
                         ("refuse", "private_security_draft"))
        self.assertEqual(chk(self.item(body=OWNER_FLOW + "\n<!--   Private-Security-Draft\t-->\n")),
                         ("refuse", "private_security_draft"))
        self.assertEqual(chk(self.item(status="Draft")), ("refuse", "not_ready"))
        self.assertEqual(chk(self.item(body="## Dependencies\nNone\n")), ("refuse", "not_owner_flow"))
        self.assertEqual(chk(self.item(body=OWNER_FLOW + "<!-- private-security-draft -->")),
                         ("refuse", "private_security_draft"))
        self.assertEqual(chk(self.item(body=OWNER_FLOW + "\nParent epic: #9\n")),
                         ("refuse", "draft_has_parent_epic"))
        self.assertEqual(chk(self.item(body=OWNER_FLOW + "\n## Environment\nwindows\n")),
                         ("refuse", "requires_env_windows"))
        self.assertEqual(chk(None), ("refuse", "item_unreadable"))
        self.assertEqual(chk({}), ("refuse", "item_unreadable"))
        self.assertEqual(chk(self.item(issue_num="x")), ("refuse", "item_unreadable"))


GH_FAKE = """#!/bin/sh
# stands in for gh: the lease refs of pipeline-helper.sh lease-list
if [ "$FAKE_GH_MODE" = fail ]; then echo "gh: HTTP 502" >&2; exit 1; fi
case "$*" in
  *matching-refs/cfgms-lease/*) cat "$FAKE_GH_REFS" ;;
  *git/commits/*) echo "lease holder=other-host exp=9999999999" ;;
  *) exit 1 ;;
esac
"""


class OwnerStartWiring(unittest.TestCase):
    """apply_owner_epics as main() calls it: the real pipeline-helper.sh
    lease-list (gh is a stand-in on PATH) and the real run index over a temp
    runs dir."""

    def setUp(self):
        self.pf = _load_preflight()
        self.root = Path(tempfile.mkdtemp(prefix="pf-wire-"))
        self.base = self.root / "runs"
        self.base.mkdir()
        (self.root / "bin").mkdir()
        gh = self.root / "bin" / "gh"
        gh.write_text(GH_FAKE)
        gh.chmod(0o755)
        self.refs = self.root / "refs.json"
        self.refs.write_text("[]")
        self.old_env = dict(os.environ)
        os.environ.pop("CFGMS_TEST_PIPELINE_HELPER", None)
        os.environ.pop("CFGMS_OWNER_MAX_RUNS", None)
        os.environ.update(PATH="%s%s%s" % (self.root / "bin", os.pathsep, os.environ["PATH"]),
                          CFGMS_FSM_RUNS_DIR=str(self.base), FAKE_GH_REFS=str(self.refs),
                          FAKE_GH_MODE="ok", PO_CACHE_DIR=str(self.root / "cache"))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        shutil.rmtree(self.root, ignore_errors=True)

    def make_run(self, run_id, epic, done=False):
        r = statemod.RunDir(run_id, base=self.base)
        r.create({"mode": supervisor.EPIC_MODE, "epic": epic, "target": f"epic-{epic}",
                  "key": f"epic-{epic}"})
        if done:
            for frm, event, to in REPORTED:
                r.append("transition", frm=frm, event=event, to=to, kind="", reason="")
            r.append("terminal_done", state="REPORT")
        return r

    def apply(self, epics=(7,), ready=(7,), code_health=None):
        out = {"epics_undecomposed": [_epic(n) for n in epics], "pipeline_state": _board(ready=ready)}
        reasons = []
        lease_rows, runs, self.active = self.pf.apply_owner_epics(
            out, code_health or {"ok": True}, reasons, ready_parsed=_ready_parsed(self.pf, ready))
        recs = [(r["number"], r["action"], r["reason"]) for r in out["owner_start_recommendations"]]
        return out, recs, reasons, lease_rows

    def test_no_lease_and_no_run_a_ready_epic_is_started(self):
        out, recs, reasons, lease_rows = self.apply()
        self.assertEqual((recs, reasons, lease_rows), ([(7, "start", "ready")], [], []))

    def test_a_lease_list_that_fails_holds_the_epic_as_degraded(self):
        os.environ["FAKE_GH_MODE"] = "fail"
        out, recs, reasons, lease_rows = self.apply()
        self.assertIsNone(lease_rows)
        self.assertEqual(recs, [(7, "hold", "degraded")])
        self.assertEqual(len(reasons), 1)
        self.assertIn("lease-list unavailable", reasons[0])

    def test_a_lease_answer_that_is_no_list_is_a_failure(self):
        self.refs.write_text('{"message": "Bad credentials"}')
        out, recs, reasons, lease_rows = self.apply()
        self.assertEqual((lease_rows, recs), (None, [(7, "hold", "degraded")]))

    def test_a_lease_of_another_host_takes_the_place(self):
        os.environ["CFGMS_OWNER_MAX_RUNS"] = "1"
        self.refs.write_text('[{"ref": "refs/cfgms-lease/epic-5", "object": {"sha": "abc"}}]')
        out, recs, reasons, lease_rows = self.apply()
        self.assertEqual(lease_rows, [("epic-5", "other-host", False)])
        self.assertEqual((recs, reasons), ([(7, "hold", "owner_limit")], []))

    def test_a_run_on_this_host_takes_the_place_and_its_epic_leaves_the_list(self):
        os.environ["CFGMS_OWNER_MAX_RUNS"] = "1"
        self.make_run("epic-5-a", 5)
        out, recs, reasons, _ = self.apply(epics=(5, 7), ready=(5, 7))
        self.assertEqual([e["number"] for e in out["epics_owner_run"]], [5])
        self.assertEqual(recs, [(7, "hold", "owner_limit")])

    def test_a_run_that_is_not_ended_with_an_unreadable_run_json_is_degraded(self):
        r = self.make_run("epic-5-a", 5)
        r.p("run.json").write_text("{ not json")
        out, recs, reasons, _ = self.apply()
        self.assertEqual(recs, [(7, "hold", "degraded")])
        self.assertEqual(len(reasons), 1)
        self.assertIn("run.json unreadable for FSM run epic-5-a", reasons[0])

    def test_an_ended_run_with_an_unreadable_run_json_holds_no_place(self):
        r = self.make_run("epic-5-a", 5, done=True)
        r.p("run.json").write_text("{ not json")
        out, recs, reasons, _ = self.apply()
        self.assertEqual((recs, reasons), ([(7, "start", "ready")], []))

    def test_an_unreadable_run_index_is_degraded(self):
        shutil.rmtree(self.base)
        self.base.write_text("a file where the runs dir must be")
        out, recs, reasons, _ = self.apply()
        self.assertEqual(recs, [(7, "hold", "degraded")])
        self.assertIn("FSM run index unreadable", reasons[0])

    def test_a_broken_develop_holds_the_epic(self):
        out, recs, reasons, _ = self.apply(code_health={"ok": False, "checks": {}})
        self.assertEqual(recs, [(7, "hold", "develop_broken")])

    def test_no_limit_in_the_environment_starts_two_epics_while_an_owner_runs(self):
        self.make_run("epic-5-a", 5)
        out, recs, reasons, _ = self.apply(epics=(5, 7, 8), ready=(5, 7, 8))
        self.assertEqual(recs, [(7, "start", "ready"), (8, "start", "ready")])

    def test_a_limit_of_zero_or_an_invalid_limit_in_the_environment(self):
        for value, reason in (("0", "owner_limit"), ("one", "owner_limit_invalid"),
                              ("-1", "owner_limit_invalid")):
            with self.subTest(value=value):
                os.environ["CFGMS_OWNER_MAX_RUNS"] = value
                out, recs, reasons, _ = self.apply(epics=(7, 8), ready=(7, 8))
                self.assertEqual(recs, [(7, "hold", reason), (8, "hold", reason)])
                # an invalid value also says so in degraded_reasons, one line
                named = [r for r in reasons if "CFGMS_OWNER_MAX_RUNS" in r]
                self.assertEqual(len(named), 0 if value == "0" else 1)

    def test_a_long_invalid_limit_is_shown_short_and_printable(self):
        os.environ["CFGMS_OWNER_MAX_RUNS"] = "x\x1b[31m" + "y" * 100
        out, recs, reasons, _ = self.apply()
        (line,) = [r for r in reasons if "CFGMS_OWNER_MAX_RUNS" in r]
        self.assertNotIn("\x1b", line)
        self.assertNotIn("y" * 41, line)
        self.assertIn("...", line)

    def test_the_capacity_snapshot_bounds_the_starts(self):
        out = {"epics_undecomposed": [_epic(n) for n in (7, 8, 9)], "pipeline_state": _board(ready=(7, 8, 9)),
               "capacity": {"available": True, "free_slots": 1, "raw_free_slots": 2}}
        self.pf.apply_owner_epics(out, {"ok": True}, [], ready_parsed=_ready_parsed(self.pf, (7, 8, 9)))
        self.assertEqual([(r["number"], r["action"], r["reason"]) for r in out["owner_start_recommendations"]],
                         [(7, "start", "ready"), (8, "hold", "resources"), (9, "hold", "resources")])
        out = {"epics_undecomposed": [_epic(n) for n in (7, 8, 9)], "pipeline_state": _board(ready=(7, 8, 9)),
               "capacity": {"available": None}}           # no capacity data: not held for it
        self.pf.apply_owner_epics(out, {"ok": True}, [], ready_parsed=_ready_parsed(self.pf, (7, 8, 9)))
        self.assertEqual([r["action"] for r in out["owner_start_recommendations"]], ["start"] * 3)

    def test_the_limit_is_read_from_the_environment(self):
        os.environ["CFGMS_OWNER_MAX_RUNS"] = "2"
        self.refs.write_text('[{"ref": "refs/cfgms-lease/epic-5", "object": {"sha": "abc"}}]')
        out, recs, reasons, _ = self.apply(epics=(7, 8), ready=(7, 8))
        self.assertEqual(recs, [(7, "start", "ready"), (8, "hold", "owner_limit")])

    def test_the_summary_counts_the_starts_and_carries_the_list(self):
        os.environ["CFGMS_OWNER_MAX_RUNS"] = "2"
        out, recs, reasons, _ = self.apply(epics=(7, 8, 9), ready=(7, 8, 9))
        out.update(cycle_generated_at="t", degraded=False, degraded_reasons=reasons)
        summary = self.pf.build_summary(out, self.root / "cache" / "preflight.json")
        self.assertEqual(summary["counts"]["owner_start_epics"], 2)
        self.assertEqual(summary["owner_start_recommendations"], out["owner_start_recommendations"])
        self.assertEqual([r["action"] for r in summary["owner_start_recommendations"]],
                         ["start", "start", "hold"])

def _deps_issue(n, deps, labels=("internal",)):
    """An open issue whose `## Dependencies` section is `deps`."""
    return {"number": n, "title": f"issue {n}", "state": "OPEN",
            "body": f"## Goal\nx\n\n## Dependencies\n{deps}\n",
            "labels": [{"name": l} for l in labels]}


class OwnerDependencyHold(unittest.TestCase):
    """owner_dependency_hold: the story dispatch's dependency decision
    (dependency_blockers) applied to an owner start."""

    def setUp(self):
        self.pf = _load_preflight()

    def hold(self, deps, states=None, drafts=None, bodies=None, n=44):
        story = self.pf.parse_story(_deps_issue(n, deps))
        return self.pf.owner_dependency_hold(n, story, states or {}, drafts, bodies)

    def test_no_dependency_or_satisfied_ones_do_not_hold(self):
        self.assertIsNone(self.hold("None"))
        self.assertIsNone(self.hold("None."))
        self.assertIsNone(self.hold("- #50", {50: "CLOSED"}))
        # a merged pull request named beside its issue
        self.assertIsNone(self.hold("- #50 (merged PR #51)", {50: "CLOSED", 51: "MERGED"}))
        story = self.pf.parse_story({"number": 44, "body": "## Goal\nno section\n", "state": "OPEN"})
        self.assertIsNone(self.pf.owner_dependency_hold(44, story, {}))

    def test_an_open_dependency_holds_and_names_it(self):
        self.assertEqual(self.hold("- #50\n- #52", {50: "OPEN", 52: "CLOSED"}),
                         {"reason": "dependency_open", "blocked_by": [50], "dependency_detail": "#50(OPEN)"})
        # an open pull request, and a closed one that did not merge (CLOSED, as the story flow reads it)
        self.assertEqual(self.hold("- #60", {60: "OPEN"})["blocked_by"], [60])
        self.assertIsNone(self.hold("- #61", {61: "CLOSED"}))

    def test_a_number_in_a_negated_sentence_holds_as_in_the_story_flow(self):
        self.assertEqual(self.hold("#50 is a sibling, not a dependency.", {50: "OPEN"})["reason"],
                         "dependency_open")

    def test_a_state_that_was_not_read_is_dependency_unknown(self):
        for states in ({}, {50: "UNKNOWN"}):
            with self.subTest(states=states):
                h = self.hold("- #50", states)
                self.assertEqual((h["reason"], h["blocked_by"]), ("dependency_unknown", [50]))
        # one known open and one unknown: the known open one is the reason
        h = self.hold("- #50\n- #51", {50: "UNKNOWN", 51: "OPEN"})
        self.assertEqual((h["reason"], h["blocked_by"]), ("dependency_open", [50, 51]))
        # the issue body was not read at all
        self.assertEqual(self.pf.owner_dependency_hold(44, None, {})["reason"], "dependency_unknown")

    def test_draft_dependencies_hold_as_in_the_story_flow(self):
        d = "PVTI_kwDOAbCdEf0123"
        h = self.hold(f"- {d}", drafts={d: {"issue_num": None, "status": "Draft"}})
        self.assertEqual((h["reason"], h["blocked_by"], h["blocked_by_drafts"]), ("dependency_open", [], [d]))
        h = self.hold(f"- {d}", drafts={})                                    # not resolved
        self.assertEqual((h["reason"], h["blocked_by_drafts"]), ("dependency_unknown", [d]))
        h = self.hold(f"- {d}", {70: "OPEN"}, drafts={d: {"issue_num": 70, "status": "Ready"}})
        self.assertEqual((h["reason"], h["blocked_by"]), ("dependency_open", [70]))
        self.assertIsNone(self.hold(f"- {d}", {70: "CLOSED"}, drafts={d: {"issue_num": 70, "status": "Done"}}))

    def test_a_cycle_or_a_dependency_on_itself_is_dependency_cycle(self):
        bodies = {50: _deps_issue(50, "- #44")}
        h = self.hold("- #50", {50: "OPEN"}, bodies=bodies)
        self.assertEqual((h["reason"], h["blocked_by"], h["cycle"]), ("dependency_cycle", [50], [44, 50, 44]))
        self.assertIn("#44 -> #50 -> #44", h["dependency_detail"])
        # three issues: 44 -> 50 -> 51 -> 44
        bodies = {50: _deps_issue(50, "- #51"), 51: _deps_issue(51, "- #44")}
        self.assertEqual(self.hold("- #50", {50: "OPEN"}, bodies=bodies)["cycle"], [44, 50, 51, 44])
        h = self.hold("- #44")
        self.assertEqual((h["reason"], h["blocked_by"], h["cycle"]), ("dependency_cycle", [44], [44, 44]))
        # a CLOSED dependency ends no cycle (it is satisfied)
        self.assertIsNone(self.hold("- #50", {50: "CLOSED"}, bodies={50: _deps_issue(50, "- #44")}))

    def test_the_self_reference_does_not_change_the_story_dispatch(self):
        story = self.pf.parse_story(_deps_issue(44, "- #44"))
        self.assertEqual((story["deps_parsed"], story["self_dep"]), ([], True))
        story["item_id"] = "PVTI_item44"
        (rec,) = self.pf.compute_dispatch_recommendations([story], [], {})
        self.assertEqual(rec["action"], "dispatch")


class FileConflictDependencies(unittest.TestCase):
    """A file-conflict dependency (`- #NNN — file-conflict: ...`, as
    techlead.md writes it) does not hold an owner start; the entry carries
    it as `file_overlap_with`. The marker match is strict."""

    def setUp(self):
        self.pf = _load_preflight()

    def marked(self, deps):
        return self.pf.parse_story(_deps_issue(44, deps))["file_conflict_deps"]

    def test_the_tech_lead_form_is_marked_in_any_case(self):
        for line in ("- #50 — file-conflict: both stories edit `pkg/a.go`",
                     "- #50 - file-conflict: both edit pkg/a.go", "#50 – File-Conflict",
                     "* #50: FILE-CONFLICT", "- #50 -- file-conflict"):
            with self.subTest(line=line):
                self.assertEqual(self.marked(line), [50])

    def test_prose_does_not_switch_an_ordering_dependency_off(self):
        for deps in (
                "- #50\n  file-conflict: both edit pkg/a.go",            # marker on another line
                "- #50 — needs the API\n- #50 — file-conflict: a.go",     # the number also unmarked
                "- #50 — file-conflict: a.go\n- #50 — needs the API",     # ... in either order
                "- #50, #51 — file-conflict: a.go",                        # two numbers, one marker
                "- #50 is not a file-conflict; it builds the API",         # negated sentence
                "- #50 — not a file-conflict: it builds the API",
                "- #50 — file-conflict is not why; it builds the API",
                "- #50 — file-conflicts: a.go",                             # not the exact word
                "- #50 — file conflict: a.go",
                "> Concurrent-edit note: #50 is a file-conflict-only dependency"):
            with self.subTest(deps=deps):
                self.assertEqual(self.marked(deps), [])
        # the other numbers of these sections hold as before
        story = self.pf.parse_story(_deps_issue(44, "- #50, #51 — file-conflict: a.go"))
        h = self.pf.owner_dependency_hold(44, story, {50: "OPEN", 51: "OPEN"})
        self.assertEqual((h["reason"], h["blocked_by"]), ("dependency_open", [50, 51]))

    # cfg-is/cfgms issue 6548's only dependency line (cfgms-tooling issue 78)
    LINE_6548 = ("- #6518 — file-conflict: both stories edit `features/controller/commands/publisher.go`"
                 " (and #6518 also edits `publisher_signals_test.go`)")

    def test_the_marked_number_repeated_on_its_line_keeps_the_mark(self):
        """A marked line whose other references are all the marked number is
        file-conflict for that number: no hold, reported as overlap."""
        for deps in (self.LINE_6548,
                     "- #6518 — file-conflict: see `#6518` for the file list",      # in backticks
                     "- #6518 — file-conflict: a.go (#6518 also edits b.go)",       # in parentheses
                     "- #6518 — file-conflict: #6518 edits a.go, #6518 edits b.go"):  # more than once
            with self.subTest(deps=deps):
                story = self.pf.parse_story(_deps_issue(44, deps))
                self.assertEqual(story["file_conflict_deps"], [6518])
                self.assertIsNone(self.pf.owner_dependency_hold(44, story, {6518: "OPEN"}))
                self.assertEqual(self.pf.owner_file_overlap(story, {6518: "OPEN"}), [6518])

    def test_a_different_number_on_a_marked_line_holds_on_that_number_only(self):
        story = self.pf.parse_story(_deps_issue(44, "- #50 — file-conflict: overlaps #51"))
        self.assertEqual(story["file_conflict_deps"], [50])
        h = self.pf.owner_dependency_hold(44, story, {50: "OPEN", 51: "OPEN"})
        self.assertEqual((h["reason"], h["blocked_by"]), ("dependency_open", [51]))
        self.assertEqual(self.pf.owner_file_overlap(story, {50: "OPEN", 51: "OPEN"}), [50])
        # the different number named on the marked line of another number holds
        # even when that number has its own marked line
        story = self.pf.parse_story(_deps_issue(
            44, "- #50 — file-conflict: overlaps #51\n- #51 — file-conflict: b.go"))
        self.assertEqual(story["file_conflict_deps"], [50])
        h = self.pf.owner_dependency_hold(44, story, {50: "OPEN", 51: "OPEN"})
        self.assertEqual((h["reason"], h["blocked_by"]), ("dependency_open", [51]))

    def test_the_marked_number_as_a_cross_repo_reference_holds(self):
        """`owner/repo#N` is no plain reference to this repository's issue N:
        on the marked line of N it holds, as before (fail safe)."""
        for deps in ("- #50 — file-conflict: see cfg-is/cfgms-tooling#50",
                     "- #50 — file-conflict: see x#50"):
            with self.subTest(deps=deps):
                story = self.pf.parse_story(_deps_issue(44, deps))
                self.assertEqual(story["file_conflict_deps"], [])
                h = self.pf.owner_dependency_hold(44, story, {50: "OPEN"})
                self.assertEqual((h["reason"], h["blocked_by"]), ("dependency_open", [50]))

    def test_the_marked_number_on_a_separate_unmarked_line_still_holds(self):
        for deps in (self.LINE_6548 + "\n- #6518 — needs the API",
                     "- #6518 — needs the API\n" + self.LINE_6548):
            with self.subTest(deps=deps):
                story = self.pf.parse_story(_deps_issue(44, deps))
                self.assertEqual(story["file_conflict_deps"], [])
                h = self.pf.owner_dependency_hold(44, story, {6518: "OPEN"})
                self.assertEqual((h["reason"], h["blocked_by"]), ("dependency_open", [6518]))

    def test_the_same_number_on_two_marked_lines_is_file_conflict(self):
        """No line names the number as an ordering dependency, so it is
        file-conflict (an earlier rule held it)."""
        story = self.pf.parse_story(_deps_issue(
            44, "- #50 — file-conflict: a.go\n- #50 — file-conflict: b.go"))
        self.assertEqual(story["file_conflict_deps"], [50])
        self.assertIsNone(self.pf.owner_dependency_hold(44, story, {50: "OPEN"}))
        self.assertEqual(self.pf.owner_file_overlap(story, {50: "OPEN"}), [50])

    def test_a_repeat_of_the_issue_itself_on_its_marked_line_is_no_cycle(self):
        story = self.pf.parse_story(_deps_issue(44, "- #44 — file-conflict: a.go (#44 also edits b.go)"))
        self.assertFalse(story["self_dep"])
        self.assertIsNone(self.pf.owner_dependency_hold(44, story, {}))

    def test_an_open_file_conflict_dependency_is_no_hold_but_is_reported(self):
        story = self.pf.parse_story(_deps_issue(44, "- #50 — file-conflict: both edit a.go\n- #52"))
        self.assertIsNone(self.pf.owner_dependency_hold(44, story, {50: "OPEN", 52: "CLOSED"}))
        self.assertEqual(self.pf.owner_file_overlap(story, {50: "OPEN", 52: "CLOSED"}), [50])
        # closed: nothing to report
        self.assertEqual(self.pf.owner_file_overlap(story, {50: "CLOSED"}), [])
        # an ordering dependency beside it still holds, and the overlap is still reported
        h = self.pf.owner_dependency_hold(44, story, {50: "OPEN", 52: "OPEN"})
        self.assertEqual((h["reason"], h["blocked_by"]), ("dependency_open", [52]))
        # its state not read: still no hold, and it is reported
        for states in ({52: "CLOSED"}, {50: "UNKNOWN", 52: "CLOSED"}):
            with self.subTest(states=states):
                self.assertIsNone(self.pf.owner_dependency_hold(44, story, states))
                self.assertEqual(self.pf.owner_file_overlap(story, states), [50])
        # an unread ordering dependency beside it holds as dependency_unknown, on that one only
        h = self.pf.owner_dependency_hold(44, story, {})
        self.assertEqual((h["reason"], h["blocked_by"]), ("dependency_unknown", [52]))

    def test_only_file_conflict_dependencies_give_no_hold(self):
        story = self.pf.parse_story(_deps_issue(
            44, "- #50 — file-conflict: a.go\n- #51 - file-conflict: b.go"))
        self.assertEqual(story["file_conflict_deps"], [50, 51])
        for states in ({50: "OPEN", 51: "OPEN"}, {50: "OPEN"}, {}):
            with self.subTest(states=states):
                self.assertIsNone(self.pf.owner_dependency_hold(44, story, states))
                self.assertEqual(self.pf.owner_file_overlap(story, states),
                                 sorted(n for n in (50, 51) if states.get(n) != "CLOSED"))

    def test_a_file_conflict_line_naming_the_issue_itself_is_no_cycle(self):
        story = self.pf.parse_story(_deps_issue(44, "- #44 — file-conflict: a.go"))
        self.assertFalse(story["self_dep"])
        self.assertIsNone(self.pf.owner_dependency_hold(44, story, {}))
        story = self.pf.parse_story(_deps_issue(44, "- #44"))
        self.assertEqual(self.pf.owner_dependency_hold(44, story, {})["reason"], "dependency_cycle")

    def test_the_story_dispatch_still_holds_on_it(self):
        story = self.pf.parse_story(_deps_issue(44, "- #50 — file-conflict: a.go"))
        story["item_id"] = "PVTI_item44"
        (rec,) = self.pf.compute_dispatch_recommendations([story], [], {50: "OPEN"})
        self.assertEqual((rec["action"], rec["reason"]), ("hold", "deps not closed: #50(OPEN)"))

    def test_file_conflict_edges_make_no_cycle(self):
        story = self.pf.parse_story(_deps_issue(44, "- #50 — file-conflict: a.go"))
        bodies = {50: _deps_issue(50, "- #44 — file-conflict: a.go")}
        self.assertIsNone(self.pf.owner_dependency_hold(44, story, {50: "OPEN"}, dep_bodies=bodies))
        # an ordering edge back: still no cycle through the file-conflict edge
        bodies = {50: _deps_issue(50, "- #44")}
        self.assertIsNone(self.pf.owner_dependency_hold(44, story, {50: "OPEN"}, dep_bodies=bodies))
        # a longer ring made only of file-conflict edges: 44 -> 50 -> 51 -> 44
        bodies = {50: _deps_issue(50, "- #51 — file-conflict: a.go"),
                  51: _deps_issue(51, "- #44 — file-conflict: a.go")}
        self.assertIsNone(self.pf.dependency_cycle(44, story, {50: "OPEN", 51: "OPEN"}, bodies))
        # the same ring with ordering edges is a cycle
        ring = self.pf.parse_story(_deps_issue(44, "- #50"))
        bodies = {50: _deps_issue(50, "- #51"), 51: _deps_issue(51, "- #44")}
        self.assertEqual(self.pf.dependency_cycle(44, ring, {50: "OPEN", 51: "OPEN"}, bodies), [44, 50, 51, 44])

    def test_the_entry_carries_file_overlap_with_whatever_the_action(self):
        epic7 = self.pf.parse_story(_deps_issue(7, "- #50 — file-conflict: a.go", labels=("epic",)))
        epic8 = self.pf.parse_story(_deps_issue(8, "- #50 — file-conflict: a.go\n- #51", labels=("epic",)))
        pf = self.pf
        pf.load_owner_holders = lambda reasons: ([], [], False)
        out = {"epics_undecomposed": [_epic(7), _epic(8)], "pipeline_state": _board(ready=[7, 8])}
        pf.apply_owner_epics(out, {"ok": True}, [], ready_parsed=[epic7, epic8],
                             dependencies=({50: "OPEN", 51: "OPEN"}, {}, {}))
        got = {r["number"]: (r["action"], r["reason"], r.get("file_overlap_with"))
               for r in out["owner_start_recommendations"]}
        self.assertEqual(got, {7: ("start", "ready", [50]), 8: ("hold", "dependency_open", [50])})


class OwnerStartDependencies(unittest.TestCase):
    """The hold-reason order of compute_owner_start_recommendations around
    the dependency reasons, and apply_owner_epics for both kinds."""

    def setUp(self):
        self.pf = _load_preflight()
        self.open = {"reason": "dependency_open", "blocked_by": [50], "dependency_detail": "#50(OPEN)"}

    def rec(self, cands, board, holds, **kw):
        return [(r["number"], r["action"], r["reason"])
                for r in self.pf.compute_owner_start_recommendations(cands, board, [], [],
                                                                     dependency_holds=holds, **kw)]

    def test_dependency_open_wins_over_the_host_reasons(self):
        for kw in ({"develop_broken": True}, {"holders_unknown": True}, {"limit": 0},
                   {"limit": self.pf.OWNER_LIMIT_INVALID}, {"free_slots": 0}):
            with self.subTest(kw=kw):
                self.assertEqual(self.rec([_epic(7)], _board(ready=[7]), {7: self.open}, **kw),
                                 [(7, "hold", "dependency_open")])

    def test_the_reasons_of_the_issue_or_its_item_win_over_dependency_open(self):
        cands = [dict(_epic(7), hold_reason="not_internal", kind="issue"),
                 dict(_epic(8), hold_reason="parent_unknown", kind="issue"), _epic(9), _epic(10)]
        holds = {n: self.open for n in (7, 8, 9, 10)}
        self.assertEqual(self.rec(cands, _board(ready=[7, 8], drafts=[9]), holds),
                         [(7, "hold", "not_internal"), (8, "hold", "parent_unknown"),
                          (9, "hold", "not_ready"), (10, "hold", "no_project_item")])

    def test_the_entry_carries_the_blocking_numbers_and_takes_no_start_slot(self):
        recs = self.pf.compute_owner_start_recommendations(
            [_epic(7), _epic(8)], _board(ready=[7, 8]), [], [], free_slots=2,
            dependency_holds={7: self.open, 8: None})
        self.assertEqual(recs[0], {"number": 7, "title": "epic 7", "kind": "epic", "item_id": "PVTI_item7",
                                   "action": "hold", "reason": "dependency_open", "blocked_by": [50],
                                   "dependency_detail": "#50(OPEN)"})
        self.assertEqual((recs[1]["action"], recs[1]["reason"]), ("start", "ready"))

    def test_a_candidate_missing_from_the_holds_is_dependency_unknown(self):
        self.assertEqual(self.rec([_epic(7)], _board(ready=[7]), {}), [(7, "hold", "dependency_unknown")])
        self.assertEqual(self.rec([_epic(7)], _board(ready=[7]), {7: None}), [(7, "start", "ready")])

    def test_apply_owner_epics_holds_an_epic_and_a_plain_issue_on_an_open_dependency(self):
        epic7 = self.pf.parse_story(_deps_issue(7, "- #50", labels=("epic",)))
        plain44 = self.pf.parse_story(_deps_issue(44, "- #50"))
        plain45 = self.pf.parse_story(_deps_issue(45, "None"))
        for st in (epic7, plain44, plain45):
            st["item_id"] = f"PVTI_item{st['number']}"
        none = {"parent": None, "sub_issues_total": 0}
        pf = self.pf
        pf.load_owner_holders = lambda reasons: ([], [], False)
        out = {"epics_undecomposed": [_epic(7)], "pipeline_state": _board(ready=[7, 44, 45])}
        pf.apply_owner_epics(out, {"ok": True}, [], ready_parsed=[epic7, plain44, plain45],
                             parents={44: none, 45: none},
                             dependencies=({50: "OPEN"}, {}, {}))
        got = {r["number"]: (r["kind"], r["action"], r["reason"], r.get("blocked_by"))
               for r in out["owner_start_recommendations"]}
        self.assertEqual(got, {7: ("epic", "hold", "dependency_open", [50]),
                               44: ("issue", "hold", "dependency_open", [50]),
                               45: ("issue", "start", "ready", None)})
        # both candidates of a cycle are held, each naming the cycle
        a = self.pf.parse_story(_deps_issue(44, "- #45"))
        b = self.pf.parse_story(_deps_issue(45, "- #44"))
        for st in (a, b):
            st["item_id"] = f"PVTI_item{st['number']}"
        out = {"pipeline_state": _board(ready=[44, 45])}
        bodies = {44: _deps_issue(44, "- #45"), 45: _deps_issue(45, "- #44")}
        pf.apply_owner_epics(out, {"ok": True}, [], ready_parsed=[a, b], parents={44: none, 45: none},
                             dependencies=({44: "OPEN", 45: "OPEN"}, {}, bodies))
        self.assertEqual([(r["number"], r["reason"], r["cycle"]) for r in out["owner_start_recommendations"]],
                         [(44, "dependency_cycle", [44, 45, 44]), (45, "dependency_cycle", [45, 44, 45])])


if __name__ == "__main__":
    unittest.main()
