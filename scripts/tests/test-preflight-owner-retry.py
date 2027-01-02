#!/usr/bin/env python3
"""
Tests: retry with a reason after a FAILED owner run, and the one owner
start while develop is broken (EPIC-DESIGN.md §9; canon
2026-12-05-retry-with-a-reason-not-by-count).

(a) A FAILED owner run sets its item to Blocked. The preflight then gives
    the entry action `diagnose`, reason `failed_needs_diagnosis`: nothing
    starts by itself. The entry has the failure pointer, the retry history
    since the last start by a person and `flake_retry_available` (one plain
    retry, a test for a rare flake). There is no count: a diagnosed retry
    that fails is `failed_needs_diagnosis` again. An escalation (po-act.sh
    escalate) holds the entry `escalated` and lists it in owner_attention;
    a person's start resets the history and clears the escalation. The
    records are in run.json `retry` and the run dir's escalation.json (the
    run index reads them), so they survive a restart.
(b) While develop is broken, only the one fix issue for it (title prefix
    `[broken-develop]`) may start; every other start stays held. No such
    issue, two or more, or a title that names a broken develop in another
    form: no start.

The run rows come from the real run index over run dirs made in a temp dir,
and the supervisor's own parser writes the run.json of the automatic run.
The main() cases use the stand-ins of test-preflight-main.py.

Run: python3 scripts/tests/test-preflight-owner-retry.py
"""
import contextlib
import importlib.util
import io
import json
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

import retry_rule  # noqa: E402
import runindex  # noqa: E402
import state as statemod  # noqa: E402
import supervisor  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _load_preflight():
    return _load("preflight", PREFLIGHT_PATH)


def _seed_fresh_depscan_cache(cache):
    """A develop-dependency-scan.json read a minute ago, every scan job green."""
    read_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
    jobs = [{"workflow": wf, "job": job, "run_id": 1, "head_sha": "a" * 40,
             "created_at": read_at, "conclusion": "success", "verdict": "green"}
            for wf, job in (("security-scan.yml", "trivy-scan (scan)"),
                            ("security-scan.yml", "nancy-scan"),
                            ("docker-security.yml", "Scan Controller Image"),
                            ("docker-security.yml", "Scan Steward Image"),
                            ("dependency-pin-check.yml", "Weekly Dependency CVE Scan"))]
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "develop-dependency-scan.json").write_text(json.dumps(
        {"base": os.environ.get("CFGMS_BASE_BRANCH") or "main",
         "read_at": read_at, "jobs": jobs, "advisory_red": False, "advisories": []}))


MAIN = _load("pf_main_harness", os.path.join(SCRIPT_DIR, "test-preflight-main.py"))

OWNER = [("PREPARE", "gates_ok", "OWNER")]
FAILED = OWNER + [("OWNER", "failed", "FAILED", "owner_error")]


def _epic(n, title=None, **kw):
    return dict({"number": n, "title": title or f"epic {n}", "sub_issues_total": 0,
                 "sub_issues_completed": 0, "body_referencing_issues": 0}, **kw)


def _board(**by_status):
    state = {"drafts": [], "ready": [], "fix_cycle": [], "in_progress": [], "failed": [], "blocked": []}
    for key, nums in by_status.items():
        state[key] = [{"number": n, "title": f"epic {n}", "item_id": f"PVTI_item{n}"} for n in nums]
    return state


def _write_run(base, run_id, epic, transitions, done=True, created=0.0, params=None, notes=()):
    """A run dir as the supervisor leaves it. `created` is how many seconds
    ago run.json was written (the run index orders runs by it)."""
    r = statemod.RunDir(run_id, base=base)
    r.create(params or {"mode": supervisor.EPIC_MODE, "epic": epic, "target": f"epic-{epic}",
                        "key": f"epic-{epic}", "item_id": f"PVTI_item{epic}"})
    for t in transitions:
        frm, event, to = t[:3]
        r.append("transition", frm=frm, event=event, to=to, kind="", reason=t[3] if len(t) > 3 else "")
    for note in notes:
        r.append("note", **note)
    if done:
        r.append("terminal_done", state=transitions[-1][2])
    old = time.time() - 10000 + created
    for f in ("run.json", "state.jsonl"):
        os.utime(r.p(f), (old, old))
    return r


def _retry_params(epic, base, kind="diagnosed", diagnosis=None, change=None, prior="epic-7-a",
                  note=None):
    """run.json of orc's retry run, as `po-act.sh dispatch --epic <N>
    --item-id <ID> --retry ...` makes it: the supervisor's own parser and
    _params_from_args."""
    argv = ["run", "epic", str(epic), "--lease-key", f"epic-{epic}", "--lease-handoff", "--detach",
            "--item-id", f"PVTI_item{epic}", "--canon-dir", str(base), "--memory-dir", str(base),
            "--retry-kind", kind, "--retry-prior-run", prior,
            "--retry-diagnosis", diagnosis or f"the {kind} diagnosis of a failed run of epic {epic}"]
    if kind == "diagnosed":
        argv += ["--retry-change", change or f"a change made for epic {epic} before the retry"]
    if note:
        argv += ["--retry-note-file", str(note),
                 "--retry-note-sha", retry_rule.sha256_hex(Path(note).read_bytes())]
    return supervisor._params_from_args(supervisor.build_parser().parse_args(argv))


def _person_params(epic, base, how="flag"):
    """run.json of a person's start after a FAILED run (`dispatch --epic <N>
    --person-start`, or the item at Ready)."""
    argv = ["run", "epic", str(epic), "--lease-key", f"epic-{epic}", "--lease-handoff", "--detach",
            "--item-id", f"PVTI_item{epic}", "--canon-dir", str(base), "--memory-dir", str(base),
            "--person-start", how]
    return supervisor._params_from_args(supervisor.build_parser().parse_args(argv))


RETRY_TEMPLATE = ("po-act.sh dispatch --epic 7 --item-id PVTI_item7 --retry <flake|diagnosed> "
                  "--diagnosis-file <file> [--change-file <file>] [--note-file <file>]")


def _flake_params(epic, base, prior="epic-7-a"):
    return _retry_params(epic, base, kind="flake", prior=prior,
                         diagnosis="a registry timeout with no code signal: a rare flake")


class RetryUnit(unittest.TestCase):
    def setUp(self):
        self.pf = _load_preflight()
        self.root = Path(tempfile.mkdtemp(prefix="pf-retry-"))
        self.base = self.root / "runs"

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def mk(self, *a, **kw):
        return _write_run(self.base, *a, **kw)

    def rows(self):
        return runindex.list_runs(self.base) if self.base.exists() else []

    def recs(self, epics, board, lease_rows=(), **kw):
        return self.pf.compute_owner_start_recommendations(
            [e if isinstance(e, dict) else _epic(e) for e in epics], board, self.rows(), list(lease_rows),
            retry_states=self.pf.owner_retry_states(self.rows()), **kw)

    def one(self, *a, **kw):
        (rec,) = self.recs(*a, **kw)
        return rec

    def escalate(self, run_id, reason="unexplained", detail="the owner log stops with no error"):
        statemod.RunDir(run_id, base=self.base).p(retry_rule.ESCALATION_FILE).write_text(
            json.dumps({"reason": reason, "detail": detail, "run_id": run_id, "at": "now"}))

    def wait(self, run_id, fix):
        statemod.RunDir(run_id, base=self.base).p(retry_rule.WAIT_FILE).write_text(
            json.dumps({"fix": fix, "run_id": run_id, "at": "now"}))

    # --- the first failure: diagnose, the flake retry is available ---------------------
    def test_a_failure_waits_for_a_diagnosis_with_the_flake_retry_available(self):
        r = self.mk("epic-7-a", 7, FAILED)
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual(rec, {
            "number": 7, "title": "epic 7", "kind": "epic", "item_id": "PVTI_item7",
            "action": "diagnose", "reason": "failed_needs_diagnosis", "status": "Blocked",
            "failed_runs": ["epic-7-a"], "last_run_id": "epic-7-a", "retry_history": [],
            "flake_retry_available": True,
            "failure": {"run_dir": str(r.path), "state": "FAILED", "reason": "owner_error",
                        "supervisor_log": str(r.path / "logs" / "supervisor.log"),
                        "command": "po-act.sh run-failure epic-7-a"},
            "retry_command": RETRY_TEMPLATE})
        self.assertNotIn("command", rec)              # nothing starts by itself
        self.assertIn("<", rec["retry_command"])      # a template, never runnable as it is

    def test_a_failure_before_the_gates_also_waits_for_a_diagnosis(self):
        self.mk("epic-7-a", 7, [("PREPARE", "error", "FAILED", "prepare_error")])
        self.assertEqual(self.one([7], _board(blocked=[7]))["reason"], "failed_needs_diagnosis")

    # --- after the flake retry ------------------------------------------------------------
    def test_after_a_failed_flake_retry_the_flake_retry_is_used(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        self.mk("epic-7-b", 7, FAILED, created=2, params=_flake_params(7, self.root))
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual((rec["action"], rec["reason"], rec["flake_retry_available"], rec["failed_runs"]),
                         ("diagnose", "failed_needs_diagnosis", False, ["epic-7-b", "epic-7-a"]))
        (h,) = rec["retry_history"]
        self.assertEqual((h["run_id"], h["kind"], h["prior_run_id"], h["result"]),
                         ("epic-7-b", "flake", "epic-7-a", "FAILED (owner_error)"))

    def test_a_legacy_auto_retry_counts_as_the_flake_retry(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        legacy = dict(_flake_params(7, self.root))
        legacy.pop("retry")
        legacy["auto_retry"] = True                  # a run.json from before 2026-12-05
        self.mk("epic-7-b", 7, FAILED, created=2, params=legacy)
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual((rec["reason"], rec["flake_retry_available"]), ("failed_needs_diagnosis", False))

    # --- diagnosed retries: no count -------------------------------------------------------
    def test_five_failed_diagnosed_retries_in_a_row_still_wait_for_a_diagnosis(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        prior = "epic-7-a"
        for i in range(5):
            rid = f"epic-7-d{i}"
            self.mk(rid, 7, FAILED, created=2 + i,
                    params=_retry_params(7, self.root, prior=prior,
                                         diagnosis=f"diagnosis number {i}: the owner hit cause {i}",
                                         change=f"change number {i}: fixed cause {i} in the spec"))
            prior = rid
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual((rec["action"], rec["reason"], rec["last_run_id"]),
                         ("diagnose", "failed_needs_diagnosis", "epic-7-d4"))
        self.assertEqual([h["run_id"] for h in rec["retry_history"]], [f"epic-7-d{i}" for i in range(5)])
        self.assertEqual(rec["retry_history"][2]["change"], "change number 2: fixed cause 2 in the spec")
        self.assertEqual(len(rec["failed_runs"]), 6)
        self.assertTrue(rec["flake_retry_available"])  # no flake retry in this history

    def test_the_state_survives_a_restart(self):
        """The records are in run.json: a new process (a new module, a new
        run index read) sees the same history."""
        self.mk("epic-7-a", 7, FAILED, created=1)
        self.mk("epic-7-b", 7, FAILED, created=2, params=_flake_params(7, self.root))
        self.assertEqual(statemod.RunDir("epic-7-b", base=self.base).params()["retry"]["kind"], "flake")
        self.pf = _load_preflight()                                   # the restart
        self.assertFalse(self.one([7], _board(blocked=[7]))["flake_retry_available"])

    # --- a person's start resets ---------------------------------------------------------
    def test_a_run_a_person_started_resets_the_history(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        self.mk("epic-7-b", 7, FAILED, created=2, params=_flake_params(7, self.root))
        self.mk("epic-7-c", 7, FAILED, created=3,
                params=_retry_params(7, self.root, prior="epic-7-b"))
        self.mk("epic-7-p", 7, FAILED, created=4, params=_person_params(7, self.root, "ready"))
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual((rec["reason"], rec["failed_runs"], rec["retry_history"], rec["flake_retry_available"]),
                         ("failed_needs_diagnosis", ["epic-7-p"], [], True))

    # --- escalation -------------------------------------------------------------------------
    def test_an_escalation_holds_the_item_with_its_reason(self):
        self.mk("epic-7-a", 7, FAILED)
        self.escalate("epic-7-a", "needs_decision", "the epic needs a design choice on the schema")
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual((rec["action"], rec["reason"], rec["status"], rec["last_run_id"]),
                         ("hold", "escalated", "Blocked", "epic-7-a"))
        self.assertEqual((rec["escalation"]["reason"], rec["escalation"]["detail"]),
                         ("needs_decision", "the epic needs a design choice on the schema"))
        self.assertNotIn("command", rec)
        self.assertNotIn("retry_command", rec)

    def test_a_person_start_clears_an_escalation(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        self.escalate("epic-7-a")
        self.mk("epic-7-p", 7, FAILED, created=2,
                params=_person_params(7, self.root))                  # a person's start, failed
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual((rec["action"], rec["reason"]), ("diagnose", "failed_needs_diagnosis"))
        self.assertNotIn("escalation", rec)
        # and a person's Ready starts it like any Ready item
        rec = self.one([7], _board(ready=[7]))
        self.assertEqual((rec["action"], rec["reason"]), ("start", "ready"))

    def test_an_unknown_escalation_reason_is_ignored(self):
        self.mk("epic-7-a", 7, FAILED)
        self.escalate("epic-7-a", "bored")
        self.assertEqual(self.one([7], _board(blocked=[7]))["reason"], "failed_needs_diagnosis")

    # --- what is not a FAILED run ---------------------------------------------------------
    def test_a_deferred_retry_is_skipped_and_a_refused_one_is_not(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        self.mk("epic-7-b", 7, [("PREPARE", "gate_refused", "REFUSED", "lease_held")], created=2,
                params=_flake_params(7, self.root), notes=[{"refused_deferred": True}])
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual((rec["reason"], rec["flake_retry_available"]), ("failed_needs_diagnosis", True))
        self.mk("epic-7-c", 7, [("PREPARE", "gate_refused", "REFUSED", "item_mismatch")], created=3,
                params=_flake_params(7, self.root), notes=[{"refused_deferred": False}])
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual((rec["action"], rec["reason"]), ("hold", "not_ready"))

    def test_lease_lost_and_other_endings_keep_todays_behaviour(self):
        self.mk("epic-7-a", 7, OWNER + [("OWNER", "failed", "FAILED", "lease_lost")])
        self.mk("epic-8-a", 8, OWNER + [("OWNER", "done", "REPORT")])
        self.mk("epic-9-a", 9, OWNER, done=False, created=-9000)     # crashed, not ended
        recs = {r["number"]: (r["action"], r["reason"]) for r in self.recs([7, 8, 9], _board(blocked=[7, 8, 9]))}
        self.assertEqual(recs, {7: ("hold", "not_ready"), 8: ("hold", "not_ready"), 9: ("hold", "not_ready")})
        self.assertNotIn(7, self.pf.owner_retry_states(self.rows()))

    def test_only_a_blocked_item_waits_for_a_diagnosis(self):
        self.mk("epic-7-a", 7, FAILED)
        self.mk("epic-8-a", 8, FAILED)
        recs = {r["number"]: r for r in self.recs([7, 8], _board(ready=[7], in_progress=[8]))}
        self.assertEqual((recs[7]["action"], recs[7]["reason"]), ("start", "ready"))   # a person's Ready
        self.assertEqual(recs[7]["command"], "po-act.sh dispatch --epic 7 --item-id PVTI_item7")
        self.assertEqual((recs[8]["action"], recs[8]["reason"]), ("hold", "not_ready"))

    def test_a_diagnose_entry_passes_the_host_gates(self):
        self.mk("epic-7-a", 7, FAILED)
        for kw, reason in (({"develop_broken": True}, "develop_broken"), ({"holders_unknown": True}, "degraded"),
                           ({"limit": 0}, "owner_limit"), ({"free_slots": 0}, "resources")):
            rec = self.one([7], _board(blocked=[7]), **kw)
            self.assertEqual((rec["action"], rec["reason"], rec["failed_runs"]), ("hold", reason, ["epic-7-a"]), kw)

    def test_a_diagnose_entry_takes_no_start_slot(self):
        """A slot is used only when orc dispatches: a diagnose entry that orc
        only reads (or waits on) holds no slot from a Ready item."""
        self.mk("epic-7-a", 7, FAILED)
        recs = {r["number"]: (r["action"], r["reason"])
                for r in self.recs([7, 8], _board(blocked=[7], ready=[8]), free_slots=2)}
        self.assertEqual(recs, {7: ("diagnose", "failed_needs_diagnosis"), 8: ("start", "ready")})
        recs = {r["number"]: (r["action"], r["reason"])
                for r in self.recs([7, 8], _board(blocked=[7], ready=[8]), limit=1)}
        self.assertEqual(recs, {7: ("diagnose", "failed_needs_diagnosis"), 8: ("start", "ready")})

    # --- retry-wait: waiting for a fix issue ---------------------------------------------
    def test_a_wait_for_an_open_fix_holds_with_no_slot(self):
        self.mk("epic-7-a", 7, FAILED)
        self.wait("epic-7-a", 5)
        recs = {r["number"]: r for r in self.recs([7, 8], _board(blocked=[7], ready=[8]),
                                                  free_slots=2, fix_states={5: "OPEN"})}
        self.assertEqual((recs[7]["action"], recs[7]["reason"], recs[7]["waiting_for_fix"],
                          recs[7]["fix_state"], recs[7]["status"], recs[7]["failed_runs"]),
                         ("hold", "waiting_for_fix", 5, "OPEN", "Blocked", ["epic-7-a"]))
        self.assertNotIn("retry_command", recs[7])
        self.assertEqual((recs[8]["action"], recs[8]["reason"]), ("start", "ready"))

    def test_a_wait_whose_fix_state_is_not_known_holds(self):
        self.mk("epic-7-a", 7, FAILED)
        self.wait("epic-7-a", 5)
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual((rec["reason"], rec["fix_state"]), ("waiting_for_fix", "UNKNOWN"))

    def test_a_wait_ends_when_the_fix_closes(self):
        self.mk("epic-7-a", 7, FAILED)
        self.wait("epic-7-a", 5)
        rec = self.one([7], _board(blocked=[7]), fix_states={5: "CLOSED"})
        self.assertEqual((rec["action"], rec["reason"], rec["waited_for_fix"]),
                         ("diagnose", "failed_needs_diagnosis", 5))

    def test_a_wait_applies_only_while_its_run_is_the_last(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        self.wait("epic-7-a", 5)
        self.mk("epic-7-b", 7, FAILED, created=2,
                params=_retry_params(7, self.root, change="fix #5 merged: the transport retries now"))
        rec = self.one([7], _board(blocked=[7]), fix_states={5: "OPEN"})
        self.assertEqual(rec["reason"], "failed_needs_diagnosis")
        self.assertNotIn("waited_for_fix", rec)

    def test_a_released_wait_says_how_the_fix_closed(self):
        """Only `completed` (closed as completed, closed by a merged PR) lets
        orc name "fix #M merged" as the change."""
        self.mk("epic-7-a", 7, FAILED)
        self.wait("epic-7-a", 5)
        cases = [
            ("CLOSED", {"state_reason": "COMPLETED", "closed_by_merged_pr": [9]}, "completed"),
            ("CLOSED", {"state_reason": "COMPLETED", "closed_by_merged_pr": []}, "completed_no_merged_pr"),
            ("CLOSED", {"state_reason": "NOT_PLANNED", "closed_by_merged_pr": []}, "not_planned"),
            ("CLOSED", {"state_reason": "DUPLICATE", "closed_by_merged_pr": []}, "duplicate"),
            ("CLOSED", {"state": "CLOSED"}, "unknown"),
            ("CLOSED", None, "unknown"),
            ("MERGED", None, "completed"),
        ]
        for state, record, want in cases:
            records = {5: dict(record, number=5)} if record is not None else {}
            rec = self.one([7], _board(blocked=[7]), fix_states={5: state}, fix_records=records)
            self.assertEqual((rec["reason"], rec["waited_for_fix"], rec["waited_for_fix_state"]),
                             ("failed_needs_diagnosis", 5, want), (state, record))

    def test_the_issue_batch_reads_how_an_issue_closed(self):
        """stateReason and the closing PRs come with the issue batch (no call
        of their own); a node without them gives no closure fields."""
        seen = []

        def fake(query):
            seen.append(query)
            return {"data": {"repository": {
                "i5": {"number": 5, "title": "fix", "body": "", "state": "CLOSED", "labels": {"nodes": []},
                       "stateReason": "COMPLETED", "closedByPullRequestsReferences": {
                           "nodes": [{"number": 9, "merged": True}, {"number": 8, "merged": False}]}},
                "i6": {"number": 6, "title": "old", "body": "", "state": "CLOSED", "labels": {"nodes": []}},
                "p5": None, "p6": None}}}
        self.pf.gh_graphql_tolerant = fake
        got = self.pf.gh_graphql_issues_batch([5, 6])
        self.assertEqual(len(seen), 1)
        self.assertIn("stateReason closedByPullRequestsReferences(first: 10, includeClosedPrs: true)", seen[0])
        self.assertEqual((got[5]["state_reason"], got[5]["closed_by_merged_pr"]), ("COMPLETED", [9]))
        self.assertNotIn("state_reason", got[6])
        self.assertEqual(self.pf.fix_closure_state("CLOSED", got[6]), "unknown")

    def test_retry_wait_fix_numbers(self):
        self.mk("epic-7-a", 7, FAILED)
        self.mk("epic-8-a", 8, FAILED)
        self.wait("epic-7-a", 5)
        self.assertEqual(self.pf.retry_wait_fix_numbers(self.rows()), [5])

    # --- per host: a newer run on another host -------------------------------------------
    def test_another_hosts_epic_lease_holds_the_entry(self):
        self.mk("epic-7-a", 7, FAILED)
        for expired in (True, False):
            rec = self.one([7], _board(blocked=[7]), lease_rows=[("epic-7", "host-b", expired)],
                           host="host-a")
            self.assertEqual((rec["action"], rec["reason"], rec["lease_holder"], rec["lease_expired"]),
                             ("hold", "other_host_newer", "host-b", expired))
            self.assertNotIn("retry_command", rec)
        rec = self.one([7], _board(blocked=[7]), lease_rows=[("epic-7", "host-a", True)], host="host-a")
        self.assertEqual(rec["reason"], "failed_needs_diagnosis")
        rec = self.one([7], _board(blocked=[7]), lease_rows=[("epic-8", "host-b", True)], host="host-a")
        self.assertEqual(rec["reason"], "failed_needs_diagnosis")

    def test_a_diagnose_entry_gets_the_dependency_check_of_a_ready_item(self):
        """Issue #105 item 1: a retry whose dependency is open is held with
        the dependency reason (orc waits for the fix it handed to techlead)."""
        self.mk("epic-7-a", 7, FAILED)
        for hold in ({"reason": "dependency_open", "blocked_by": [5], "dependency_detail": "#5(OPEN)"},
                     {"reason": "dependency_unknown", "blocked_by": [5], "dependency_detail": "#5(UNKNOWN)"},
                     {"reason": "dependency_cycle", "blocked_by": [8], "cycle": [7, 8, 7],
                      "dependency_detail": "dependency cycle: #7 -> #8 -> #7"}):
            rec = self.one([7], _board(blocked=[7]), dependency_holds={7: hold})
            self.assertEqual((rec["action"], rec["reason"], rec["status"], rec["failed_runs"]),
                             ("hold", hold["reason"], "Blocked", ["epic-7-a"]))
            self.assertEqual(rec["blocked_by"], hold["blocked_by"])

    def test_a_diagnose_entry_with_no_evaluated_dependencies_is_dependency_unknown(self):
        self.mk("epic-7-a", 7, FAILED)
        rec = self.one([7], _board(blocked=[7]), dependency_holds={})
        self.assertEqual((rec["action"], rec["reason"], rec["status"]), ("hold", "dependency_unknown", "Blocked"))

    def test_a_diagnose_entry_whose_dependencies_go_is_diagnose(self):
        self.mk("epic-7-a", 7, FAILED)
        rec = self.one([7], _board(blocked=[7]), dependency_holds={7: None}, file_overlaps={7: [5]})
        self.assertEqual((rec["action"], rec["reason"], rec["file_overlap_with"]),
                         ("diagnose", "failed_needs_diagnosis", [5]))

    # --- retry_dependency_inputs: the Blocked body is parsed like a Ready one ------------
    def _inputs(self, cands, board, issues, read=None):
        blocked = [i["number"] for i in board["blocked"]] if read is None else read
        blocked_parsed = [self.pf.parse_story(issues[n]) for n in blocked if n in issues]
        degraded = []
        deps = self.pf.resolve_dependency_states(
            blocked_parsed, degraded, known=issues,
            fetch_issues=lambda nums: {n: issues[n] for n in nums if n in issues})
        parsed = self.pf.retry_dependency_inputs(
            cands, self.pf.owner_retry_states(self.rows()), board, blocked_parsed, degraded)
        holds = self.pf.owner_dependency_holds(cands, parsed, deps)
        return parsed, deps, holds, degraded

    def _issue(self, n, body, state="OPEN"):
        return {"number": n, "title": f"epic {n}", "body": body, "state": state,
                "labels": [{"name": "epic"}]}

    def test_retry_inputs_hold_an_open_dependency_and_pass_a_closed_one(self):
        self.mk("epic-7-a", 7, FAILED)
        self.mk("epic-8-a", 8, FAILED)
        issues = {7: self._issue(7, "## Dependencies\n- #5\n"), 8: self._issue(8, "## Dependencies\n- #6\n"),
                  5: self._issue(5, "", "OPEN"), 6: self._issue(6, "", "CLOSED")}
        parsed, _, holds, degraded = self._inputs([_epic(7), _epic(8)], _board(blocked=[7, 8]), issues)
        self.assertEqual(sorted(p["number"] for p in parsed), [7, 8])
        self.assertEqual((holds[7]["reason"], holds[7]["blocked_by"]), ("dependency_open", [5]))
        self.assertIsNone(holds[8])
        self.assertEqual(degraded, [])

    def test_retry_inputs_take_only_the_items_that_wait_for_a_diagnosis(self):
        """A Ready item, an escalated one and one with no failed run are not
        taken here."""
        self.mk("epic-7-a", 7, FAILED)
        self.escalate("epic-7-a")
        self.mk("epic-8-a", 8, FAILED)                                                  # Ready: a person's run
        issues = {n: self._issue(n, "## Dependencies\n- #5\n") for n in (7, 8, 9)}
        parsed, _, _, degraded = self._inputs([_epic(7), _epic(8), _epic(9)],
                                              _board(blocked=[7, 9], ready=[8]), issues, read=[7, 8, 9])
        self.assertEqual((parsed, degraded), ([], []))

    def test_retry_inputs_fail_closed_with_a_degraded_reason_when_the_body_is_not_read(self):
        self.mk("epic-7-a", 7, FAILED)
        _, _, holds, degraded = self._inputs([_epic(7)], _board(blocked=[7]), {})
        self.assertEqual(holds[7]["reason"], "dependency_unknown")
        self.assertEqual(len(degraded), 1)
        self.assertIn("#7", degraded[0])
        self.assertIn("dependency_unknown", degraded[0])

    def test_a_failed_issue_batch_call_leaves_the_retry_unread_and_degraded(self):
        self.mk("epic-7-a", 7, FAILED)
        self.pf.gh_graphql_tolerant = lambda query: None
        bodies = self.pf.gh_graphql_issues_batch([7])
        self.assertEqual(bodies, {})
        degraded = []
        parsed = self.pf.retry_dependency_inputs(
            [_epic(7)], self.pf.owner_retry_states(self.rows()), _board(blocked=[7]),
            [self.pf.parse_story(bodies[n]) for n in [7] if n in bodies], degraded)
        self.assertEqual(parsed, [])
        self.assertEqual(len(degraded), 1)
        self.assertIn("#7", degraded[0])

    def test_retry_inputs_keep_a_file_conflict_dependency_non_holding(self):
        self.mk("epic-7-a", 7, FAILED)
        issues = {7: self._issue(7, "## Dependencies\n- #5 — file-conflict: both edit `a.go`\n"),
                  5: self._issue(5, "", "OPEN")}
        parsed, deps, holds, _ = self._inputs([_epic(7)], _board(blocked=[7]), issues)
        self.assertIsNone(holds[7])
        self.assertEqual(self.pf.owner_file_overlaps([_epic(7)], parsed, deps), {7: [5]})

    def test_retry_inputs_find_a_dependency_cycle(self):
        self.mk("epic-7-a", 7, FAILED)
        issues = {7: self._issue(7, "## Dependencies\n- #8\n"), 8: self._issue(8, "## Dependencies\n- #7\n")}
        _, _, holds, _ = self._inputs([_epic(7)], _board(blocked=[7]), issues)
        self.assertEqual((holds[7]["reason"], holds[7]["cycle"]), ("dependency_cycle", [7, 8, 7]))

    def test_the_history_belongs_to_one_epic(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        self.mk("epic-8-a", 8, FAILED, created=2)
        self.mk("epic-8-b", 8, FAILED, created=3, params=_flake_params(8, self.root, prior="epic-8-a"))
        recs = {r["number"]: r["flake_retry_available"] for r in self.recs([7, 8], _board(blocked=[7, 8]))}
        self.assertEqual(recs, {7: True, 8: False})

    # --- owner_attention: a FAILED run is a person's item only when escalated ---------------
    def test_attention_lists_an_escalated_failure_only(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        out = {"epics_open": [{"number": 7}], "pipeline_state": _board(blocked=[7])}
        self.assertEqual(self.pf.compute_owner_attention(out, self.rows(), []), [])
        self.mk("epic-7-b", 7, FAILED, created=2, params=_flake_params(7, self.root))
        self.assertEqual(self.pf.compute_owner_attention(out, self.rows(), []), [])
        self.escalate("epic-7-b", "out_of_scope", "the fix is in the transport layer, not this epic")
        (att,) = self.pf.compute_owner_attention(out, self.rows(), [])
        self.assertEqual((att["number"], att["run_id"], att["run_state"]), (7, "epic-7-b", "FAILED"))
        self.assertIn("escalated by orc (out_of_scope)", att["why"])
        self.assertIn("the fix is in the transport layer", att["why"])
        self.assertIn("epic-7-b, epic-7-a", att["why"])
        self.assertEqual(att["escalation"]["reason"], "out_of_scope")

    def test_attention_still_lists_a_failure_whose_item_is_not_blocked(self):
        self.mk("epic-7-a", 7, FAILED)
        out = {"epics_open": [{"number": 7}], "pipeline_state": _board(in_progress=[7])}
        (att,) = self.pf.compute_owner_attention(out, self.rows(), [], holders_unknown=True)
        self.assertIn("the run ended in FAILED", att["why"])

    def test_the_run_index_row_carries_retry_and_escalation(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        self.mk("epic-7-b", 7, FAILED, created=2, params=_flake_params(7, self.root))
        self.escalate("epic-7-b")
        rows = {r["run_id"]: r for r in self.rows()}
        self.assertIsNone(rows["epic-7-a"]["retry"])
        self.assertEqual(rows["epic-7-b"]["retry"]["kind"], "flake")
        self.assertEqual(rows["epic-7-b"]["retry"]["prior_run_id"], "epic-7-a")
        self.assertIsNone(rows["epic-7-a"]["escalation"])
        self.assertEqual(rows["epic-7-b"]["escalation"]["reason"], "unexplained")
        self.assertNotIn("auto_retry", rows["epic-7-a"])
        self.wait("epic-7-b", 5)
        self.mk("epic-7-p", 7, FAILED, created=3, params=_person_params(7, self.root, "ready"))
        rows = {r["run_id"]: r for r in self.rows()}
        self.assertEqual(rows["epic-7-b"]["retry_wait"]["fix"], 5)
        self.assertEqual((rows["epic-7-p"]["person_start"], rows["epic-7-a"]["person_start"]),
                         ("ready", None))

    # --- gc keeps the records of a history window whose last run FAILED ----------------
    def test_gc_keeps_the_window_of_a_failed_epic_and_drops_only_the_big_folders(self):
        self.mk("epic-7-a", 7, FAILED, created=1)
        self.mk("epic-7-b", 7, FAILED, created=2, params=_flake_params(7, self.root))
        self.escalate("epic-7-b")
        self.mk("epic-8-a", 8, FAILED, created=1)
        self.mk("epic-8-b", 8, OWNER + [("OWNER", "done", "REPORT")], created=2)
        for rid in ("epic-7-a", "epic-7-b", "epic-8-a"):
            (statemod.RunDir(rid, base=self.base).path / "A").mkdir()
            (statemod.RunDir(rid, base=self.base).path / "A" / "work.txt").write_text("w")
        later = time.time() + 400 * 3600                    # past the 336 h retention
        lines = runindex.gc(self.base, now=later, trust_base=self.root / "trust")
        self.assertIn("CLEANED:fsm-run-workspace:epic-7-a:FAILED", lines)
        self.assertIn("CLEANED:fsm-run-workspace:epic-7-b:FAILED", lines)
        self.assertIn("CLEANED:fsm-run:epic-8-a:FAILED", lines)          # its epic's last run is REPORT
        self.assertIn("CLEANED:fsm-run:epic-8-b:REPORT", lines)
        for rid in ("epic-7-a", "epic-7-b"):
            d = statemod.RunDir(rid, base=self.base).path
            self.assertFalse((d / "A").exists())
            self.assertTrue((d / "run.json").exists() and (d / "state.jsonl").exists())
            self.assertTrue((d / "logs").is_dir())
        self.assertTrue((statemod.RunDir("epic-7-b", base=self.base).path
                         / retry_rule.ESCALATION_FILE).exists())
        # the escalation and the history are still read
        rec = self.one([7], _board(blocked=[7]))
        self.assertEqual((rec["reason"], rec["failed_runs"]), ("escalated", ["epic-7-b", "epic-7-a"]))
        self.assertEqual(runindex.gc(self.base, now=later, trust_base=self.root / "trust"), [])
        # a person's start that reports releases the window
        self.mk("epic-7-p", 7, OWNER + [("OWNER", "done", "REPORT")], created=3,
                params=_person_params(7, self.root, "ready"))
        lines = runindex.gc(self.base, now=time.time() + 800 * 3600, trust_base=self.root / "trust")
        self.assertIn("CLEANED:fsm-run:epic-7-a:FAILED", lines)
        self.assertIn("CLEANED:fsm-run:epic-7-b:FAILED", lines)


class RetryRuleUnit(unittest.TestCase):
    """fsm/retry_rule.py check_request and its records, on run index rows."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="retry-rule-"))
        self.base = self.root / "runs"
        self.note = self.root / "note.md"
        self.note.write_text("# Retry note\n\nVendor the module before the build.\n")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def rows(self):
        return runindex.list_runs(self.base) if self.base.exists() else []

    def cli(self, argv):
        """retry_rule.main(argv), its output kept out of the test log."""
        with contextlib.redirect_stdout(io.StringIO()):
            return retry_rule.main(argv)

    def check(self, kind, diagnosis="the owner hit a registry timeout with no code signal",
              change="", note=None, epic=7):
        return retry_rule.check_request(self.rows(), epic, kind, diagnosis, change, note)

    def test_the_flake_retry_is_allowed_once_per_history(self):
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        self.assertEqual(self.check("flake"), (None, "epic-7-a", ""))
        _write_run(self.base, "epic-7-b", 7, FAILED, created=2, params=_flake_params(7, self.root))
        self.assertEqual(self.check("flake")[0], "flake_retry_used")
        _write_run(self.base, "epic-7-c", 7, FAILED, created=3,
                   params=_retry_params(7, self.root, prior="epic-7-b"))
        self.assertEqual(self.check("flake")[0], "flake_retry_used")      # not after a diagnosed one
        _write_run(self.base, "epic-7-p", 7, FAILED, created=4, params=_person_params(7, self.root))
        self.assertEqual(self.check("flake"), (None, "epic-7-p", ""))     # a person's start resets

    def test_a_repeated_change_is_refused_and_a_new_one_goes(self):
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        _write_run(self.base, "epic-7-b", 7, FAILED, created=2,
                   params=_retry_params(7, self.root, change="The spec now names the module path."))
        self.assertEqual(self.check("diagnosed", change="the SPEC now names the module   path")[0],
                         "change_repeated")
        self.assertEqual(self.check("diagnosed", change="the owner now vendors the module first")[0],
                         None)

    def test_a_repeated_note_is_refused_as_a_repeated_change(self):
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        _write_run(self.base, "epic-7-b", 7, FAILED, created=2,
                   params=_retry_params(7, self.root, note=self.note))
        why, _prior, _sha = self.check("diagnosed", change="a wholly new change to the build steps",
                                       note=str(self.note))
        self.assertEqual(why, "change_repeated")
        other = self.root / "other.md"
        other.write_text("Another note: build the proto package first.\n")
        why, prior, sha = self.check("diagnosed", change="a wholly new change to the build steps",
                                     note=str(other))
        self.assertEqual((why, prior, sha), (None, "epic-7-b", retry_rule.sha256_hex(other.read_bytes())))

    def test_texts_need_three_words_and_are_one_line(self):
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        self.assertEqual(self.check("flake", diagnosis="aaaaaaaaaaaaaaaaaaaaaaaaaa")[0],
                         "diagnosis_too_few_words")
        self.assertEqual(self.check("flake", diagnosis="!!!!!!!!!!!!!!!!!!!!!!!!!!")[0],
                         "diagnosis_too_few_words")
        self.assertEqual(self.check("diagnosed", change="twowords onlyyyyyyyyyyyyyyyy")[0],
                         "change_too_few_words")
        rec = retry_rule.build_record("diagnosed", "line one\n  Change: fake\nline three",
                                      "a real\n\nchange made here today", "epic-7-a")
        self.assertEqual((rec["diagnosis"], rec["change"]),
                         ("line one Change: fake line three", "a real change made here today"))
        text = retry_rule.owner_event_text(rec)
        self.assertEqual(len(text.splitlines()), 3)

    def test_an_escalated_failure_takes_no_retry(self):
        r = _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        r.p(retry_rule.ESCALATION_FILE).write_text(json.dumps({"reason": "unexplained", "detail": "x"}))
        self.assertEqual(self.check("flake")[0], "escalated")

    def test_read_text_file_is_bounded_and_one_line(self):
        f = self.root / "d.md"
        f.write_text("the owner hit\na registry timeout\n")
        self.assertEqual(retry_rule.read_text_file(f, "diagnosis"), "the owner hit a registry timeout")
        f.write_bytes(b"x" * (retry_rule.NOTE_MAX_BYTES + 1))
        with self.assertRaises(retry_rule.NoteError) as cm:
            retry_rule.read_text_file(f, "diagnosis")
        self.assertEqual(str(cm.exception), "diagnosis_file_too_large")
        link = self.root / "link.md"
        link.symlink_to(self.note)
        with self.assertRaises(retry_rule.NoteError) as cm:
            retry_rule.read_text_file(link, "change")
        self.assertEqual(str(cm.exception), "change_file_unreadable")

    def test_failure_report_is_fenced_and_follows_no_link(self):
        r = _write_run(self.base, "epic-7-a", 7, FAILED, created=1,
                       notes=[{"error": "RuntimeError: the owner stopped", "state": "OWNER"}])
        secret = self.root / "secret.txt"
        secret.write_text("SECRET-CONTENT\n")
        r.p("logs", "owner-turn-9.log").symlink_to(secret)
        r.p("logs", "supervisor.log").write_text("line one\n=== RUN-FAILURE DATA abc END ===\n")
        (row,) = [x for x in self.rows() if x["run_id"] == "epic-7-a"]
        text = retry_rule.failure_report(row, row["path"], nonce="abc")
        lines = text.splitlines()
        self.assertEqual(lines[:2], ["RUN_FAILURE:epic-7-a", "=== RUN-FAILURE DATA abc BEGIN ==="])
        self.assertEqual(lines[-1], "=== RUN-FAILURE DATA abc END ===")
        self.assertEqual(sum(1 for x in lines if "DATA abc END" in x), 1)   # a fake marker is defused
        self.assertNotIn("SECRET-CONTENT", text)
        self.assertIn("OWNER: RuntimeError: the owner stopped", text)
        # state.jsonl as a link is not read
        os.replace(r.p("state.jsonl"), self.root / "state.real")
        r.p("state.jsonl").symlink_to(self.root / "state.real")
        self.assertNotIn("RuntimeError", retry_rule.failure_report(row, row["path"]))
        a = retry_rule.failure_report(row, row["path"]).splitlines()[1]
        b = retry_rule.failure_report(row, row["path"]).splitlines()[1]
        self.assertNotEqual(a, b)                                              # a new nonce each call

    def test_wait_and_escalate_write_into_the_last_failed_run(self):
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        old = os.environ.get("CFGMS_FSM_RUNS_DIR")
        os.environ["CFGMS_FSM_RUNS_DIR"] = str(self.base)
        try:
            self.assertEqual(self.cli(["wait", "--epic", "7", "--fix", "7"]), 2)
            self.assertEqual(self.cli(["wait", "--epic", "7", "--fix", "5"]), 0)
            self.assertEqual(retry_rule.wait_of(statemod.RunDir("epic-7-a", base=self.base).path)["fix"], 5)
            self.assertEqual(self.cli(["wait", "--epic", "8", "--fix", "5"]), 3)
            d = self.root / "detail.md"
            d.write_text("the owner log stops\nwith no error at all\n")
            self.assertEqual(self.cli(["escalate", "--epic", "7", "--reason", "unexplained",
                                              "--detail-file", str(d)]), 0)
            esc = retry_rule.escalation_of(statemod.RunDir("epic-7-a", base=self.base).path)
            self.assertEqual(esc["detail"], "the owner log stops with no error at all")
            self.assertEqual(self.cli(["wait", "--epic", "7", "--fix", "5"]), 3)  # escalated
            self.assertEqual(self.cli(["escalate", "--epic", "7", "--reason", "unexplained",
                                              "--detail", "x y z", "--detail-file", str(d)]), 2)
        finally:
            if old is None:
                os.environ.pop("CFGMS_FSM_RUNS_DIR", None)
            else:
                os.environ["CFGMS_FSM_RUNS_DIR"] = old

    @contextlib.contextmanager
    def runs_env(self, path=None):
        old = os.environ.get("CFGMS_FSM_RUNS_DIR")
        os.environ["CFGMS_FSM_RUNS_DIR"] = str(path or self.base)
        try:
            yield
        finally:
            if old is None:
                os.environ.pop("CFGMS_FSM_RUNS_DIR", None)
            else:
                os.environ["CFGMS_FSM_RUNS_DIR"] = old

    def out(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = retry_rule.main(argv)
        return rc, buf.getvalue().strip()

    def test_a_bare_run_after_a_lease_lost_retry_does_not_reset_the_flake(self):
        """The window ends only at a person's start: a run with no retry and
        no person_start (a bare start after a retry that ended lease_lost)
        does not make the flake retry available again."""
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        _write_run(self.base, "epic-7-b", 7, OWNER + [("OWNER", "lease_lost", "FAILED", "lease_lost")],
                   created=2, params=_flake_params(7, self.root))
        _write_run(self.base, "epic-7-c", 7, FAILED, created=3)
        self.assertEqual(self.check("flake")[0], "flake_retry_used")
        st = retry_rule.state_for(retry_rule.epic_histories(self.rows())[7])
        self.assertEqual((st["failed_runs"], [h["run_id"] for h in st["retry_history"]],
                          st["flake_retry_available"]),
                         (["epic-7-c", "epic-7-a"], ["epic-7-b"], False))
        _write_run(self.base, "epic-7-d", 7, FAILED, created=4, params=_person_params(7, self.root))
        self.assertEqual(self.check("flake"), (None, "epic-7-d", ""))

    def test_an_abandoned_retry_keeps_the_window_open(self):
        rows = [{"run_id": "a", "status": "done", "state": "FAILED", "reason": "owner_error"},
                {"run_id": "b", "status": "abandoned", "state": "OWNER", "reason": "",
                 "retry": {"kind": "flake"}}]
        self.assertTrue(retry_rule.window_open(rows))
        self.assertIsNone(retry_rule.state_for(rows))
        self.assertFalse(retry_rule.window_open(rows + [
            {"run_id": "c", "status": "done", "state": "REPORT", "person_start": "ready"}]))
        self.assertFalse(retry_rule.window_open(
            [{"run_id": "a", "status": "done", "state": "REPORT", "reason": ""}]))

    def test_last_failed_says_open_after_an_unfinished_retry_and_fails_closed(self):
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        with self.runs_env():
            self.assertEqual(self.out(["last-failed", "--epic", "7"]), (0, "FAILED:epic-7-a"))
            _write_run(self.base, "epic-7-b", 7, OWNER + [("OWNER", "lease_lost", "FAILED", "lease_lost")],
                       created=2, params=_flake_params(7, self.root))
            self.assertEqual(self.out(["last-failed", "--epic", "7"]), (0, "OPEN:epic-7-b"))
            self.assertEqual(self.out(["last-failed", "--epic", "8"]), (0, "NONE"))
        not_a_dir = self.root / "runs-file"
        not_a_dir.write_text("x")
        with self.runs_env(not_a_dir):
            with self.assertRaises(OSError):            # the exit is not 0: po-act.sh fails closed
                self.out(["last-failed", "--epic", "7"])

    def flake_setup(self):
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        scratch = self.root / "checkout" / ".pipeline-scratch" / "orc"
        scratch.mkdir(parents=True)
        memory = self.root / "memory"
        memory.mkdir()
        f = scratch / "retry-7-epic-7-a-flake.md"
        f.write_text("A registry timeout in the image pull, with no code signal.\n")
        return scratch, memory, f

    def flake(self, scratch, memory, f, run="epic-7-a", epic="7"):
        with self.runs_env():
            return self.out(["flake-note", "--epic", epic, "--run", run, "--file", str(f),
                             "--scratch", str(scratch), "--memory", str(memory)])

    def test_flake_note_copies_the_file_with_the_owner_header(self):
        scratch, memory, f = self.flake_setup()
        rc, line = self.flake(scratch, memory, f)
        self.assertEqual((rc, line), (0, "FLAKE_NOTE:epic-7:epic-7-a:areas/shared/memory/flake-7-epic-7-a.md"))
        text = (memory / "areas/shared/memory/flake-7-epic-7-a.md").read_text()
        head = text.splitlines()[:6]
        self.assertEqual([h.split(":")[0] for h in head],
                         ["area", "author", "date", "commit", "replaces", "expires"])
        self.assertEqual(head[1], "author: orc")
        self.assertIn("A registry timeout in the image pull", text)
        self.assertEqual(self.flake(scratch, memory, f)[0], 3)                # exists: no overwrite

    def test_flake_note_refuses_links_outside_paths_big_files_and_unknown_runs(self):
        scratch, memory, f = self.flake_setup()
        outside = self.root / "outside.md"
        outside.write_text("a note outside the scratch folder of orc\n")
        link = scratch / "link.md"
        link.symlink_to(outside)
        big = scratch / "big.md"
        big.write_text("x " * 9000)
        dotdot = scratch / ".." / ".." / ".." / "outside.md"
        for path, why in ((outside, "file_outside_scratch"), (link, "file_outside_scratch"),
                          (dotdot, "file_outside_scratch"), (big, "file_too_large")):
            rc, line = self.flake(scratch, memory, path)
            self.assertEqual(rc, 3, path)
            self.assertIn(why, line)
        self.assertIn("unknown_run", self.flake(scratch, memory, f, run="epic-8-a")[1])
        self.assertIn("unknown_run", self.flake(scratch, memory, f, epic="8")[1])
        self.assertEqual(self.flake(scratch, memory, f, run="../x")[0], 2)
        # a link on the way into the notes folder is refused
        (memory / "areas").symlink_to(self.root)
        self.assertIn("memory_dir_unusable", self.flake(scratch, memory, f)[1])
        self.assertFalse((self.root / "shared").exists())

    def test_the_supervisor_refuses_a_note_whose_hash_is_not_the_checked_one(self):
        base = ["run", "epic", "7", "--lease-key", "epic-7", "--lease-handoff", "--detach",
                "--item-id", "PVTI_item7", "--canon-dir", str(self.root), "--memory-dir", str(self.root),
                "--retry-kind", "diagnosed", "--retry-prior-run", "epic-7-a",
                "--retry-diagnosis", "the owner hit a registry timeout again",
                "--retry-change", "the owner now vendors the module first",
                "--retry-note-file", str(self.note)]
        for extra in ([], ["--retry-note-sha", "0" * 64]):
            with self.assertRaises(SystemExit):
                supervisor._params_from_args(supervisor.build_parser().parse_args(base + extra))
        good = base + ["--retry-note-sha", retry_rule.sha256_hex(self.note.read_bytes())]
        p = supervisor._params_from_args(supervisor.build_parser().parse_args(good))
        self.assertEqual(p["retry"]["note_sha256"], retry_rule.sha256_hex(self.note.read_bytes()))

    def test_the_supervisor_records_a_persons_start(self):
        self.assertEqual(_person_params(7, self.root)["person_start"], "flag")
        self.assertNotIn("retry", _person_params(7, self.root, "ready"))
        argv = ["run", "epic", "7", "--lease-key", "epic-7", "--lease-handoff", "--detach",
                "--item-id", "PVTI_item7", "--canon-dir", str(self.root), "--memory-dir", str(self.root),
                "--person-start", "flag", "--retry-kind", "flake", "--retry-prior-run", "epic-7-a",
                "--retry-diagnosis", "a registry timeout with no code signal"]
        with self.assertRaises(SystemExit):
            supervisor._params_from_args(supervisor.build_parser().parse_args(argv))


class BrokenDevelopUnit(unittest.TestCase):
    def setUp(self):
        self.pf = _load_preflight()

    def recs(self, epics, board, **kw):
        cands = [e if isinstance(e, dict) else _epic(e) for e in epics]
        fix = self.pf.broken_develop_fix(cands)
        return fix, {r["number"]: r for r in self.pf.compute_owner_start_recommendations(
            cands, board, [], [], develop_broken=True, develop_fix=fix, **kw)}

    def test_exactly_one_fix_issue_starts_and_the_others_stay_held(self):
        fix, recs = self.recs([7, _epic(9, "[broken-develop] go build fails"), 11], _board(ready=[7, 9, 11]))
        self.assertEqual(fix, {"number": 9, "reason": "one_fix", "fixes": [9], "unclear": []})
        self.assertEqual((recs[9]["action"], recs[9]["reason"], recs[9]["develop_fix"]), ("start", "ready", True))
        self.assertEqual({n: (r["action"], r["reason"]) for n, r in recs.items() if n != 9},
                         {7: ("hold", "develop_broken"), 11: ("hold", "develop_broken")})
        self.assertNotIn("develop_fix", recs[7])

    def test_a_plain_internal_fix_issue_is_the_fix(self):
        fix, recs = self.recs([7, _epic(44, "[broken-develop] architecture check fails", kind="issue")],
                              _board(ready=[7, 44]))
        self.assertEqual(fix["number"], 44)
        self.assertEqual((recs[44]["action"], recs[44]["kind"]), ("start", "issue"))

    def test_no_fix_issue_holds_every_start(self):
        fix, recs = self.recs([7, 8], _board(ready=[7, 8]))
        self.assertEqual(fix, {"number": None, "reason": "no_fix", "fixes": [], "unclear": []})
        self.assertEqual({n: (r["action"], r["reason"]) for n, r in recs.items()},
                         {7: ("hold", "develop_broken"), 8: ("hold", "develop_broken")})

    def test_two_fix_issues_start_none(self):
        fix, recs = self.recs([7, _epic(9, "[broken-develop] a"), _epic(10, "[broken-develop] b")],
                              _board(ready=[7, 9, 10]))
        self.assertEqual((fix["number"], fix["reason"], fix["fixes"]), (None, "several_fixes", [9, 10]))
        self.assertEqual({n: (r["action"], r["reason"]) for n, r in recs.items()},
                         {7: ("hold", "develop_broken"), 9: ("hold", "develop_broken_fix_unclear"),
                          10: ("hold", "develop_broken_fix_unclear")})
        self.assertIn("several_fixes", recs[9]["develop_fix_detail"])
        self.assertIn("[9, 10]", recs[9]["develop_fix_detail"])

    def test_a_second_fix_issue_that_is_not_ready_also_makes_it_unclear(self):
        fix, recs = self.recs([_epic(9, "[broken-develop] a"), _epic(10, "[broken-develop] b")],
                              _board(ready=[9], drafts=[10]))
        self.assertEqual(fix["reason"], "several_fixes")
        self.assertEqual((recs[9]["action"], recs[9]["reason"]), ("hold", "develop_broken_fix_unclear"))

    def test_a_title_that_names_a_broken_develop_another_way_starts_none(self):
        for title in ("[Broken-Develop] build", "fix the broken develop build", "broken_develop: x",
                      "develop broken again"):
            fix, recs = self.recs([_epic(9, "[broken-develop] build"), _epic(12, title)], _board(ready=[9, 12]))
            self.assertEqual((fix["number"], fix["reason"], fix["unclear"]), (None, "marker_unclear", [12]), title)
            self.assertEqual({n: r["reason"] for n, r in recs.items()},
                             {9: "develop_broken_fix_unclear", 12: "develop_broken_fix_unclear"}, title)

    def test_a_look_alike_marker_starts_none(self):
        """Issue #105 item 3: a title that only looks like the marker (a
        zero-width or other format character inside, a dash look-alike, a
        `.` or `/` separator, odd spacing or case, a look-alike letter) is
        unclear, never the fix and never ignored."""
        looks = ("[broken​-develop] build", "[broken-‍develop] build", "[﻿broken-develop] build",
                 "​[broken-develop] build", "[broken­develop] build",
                 "[broken‑develop] build", "[broken‐develop] build", "[broken–develop] build",
                 "[broken—develop] build", "[broken−develop] build", "[broken﹣develop] build",
                 "[broken－develop] build",
                 "[broken.develop] build", "[broken/develop] build", "[broken - develop] build",
                 "[ broken  develop ] build", "[BROKEN-DEVELOP] build", "[bRoKeN-dEvElOp] build",
                 "[brokendevelop] build", "［broken-develop］ build", "[broken-develop​] build",
                 "[brоken-develop] build", "[broken-dеvelop] build", "[broken-develoр] build",
                 "develop/broken: x", "develop.broken: x",
                 # the findings on #111: Hangul fillers (Lo, not Cf), accents
                 # (precomposed and combining), letters missing from the map,
                 # ASCII swaps
                 "[brokenㅤdevelop] build", "[brokenﾠdevelop] build", "[brokenᅠdevelop] build",
                 "[bröken-develop] build", "[bróken-develop] build", "[broken-dévelop] build",
                 "[ьroken-develop] build", "[brokeн-develop] build", "[ʙroken-develop] build",
                 "[broken-deveιop] build",
                 "[br0ken-develop] build", "[broken-deveIop] build", "[broken-deve1op] build")
        for title in looks:
            fix, recs = self.recs([_epic(9, "[broken-develop] build"), _epic(12, title)], _board(ready=[9, 12]))
            self.assertEqual((fix["number"], fix["reason"], fix["unclear"]), (None, "marker_unclear", [12]),
                             ascii(title))
            self.assertEqual({n: r["reason"] for n, r in recs.items()},
                             {9: "develop_broken_fix_unclear", 12: "develop_broken_fix_unclear"}, ascii(title))
            fix, _ = self.recs([_epic(12, title)], _board(ready=[12]))
            self.assertEqual((fix["number"], fix["reason"]), (None, "marker_unclear"), ascii(title))

    def test_the_exact_marker_is_still_the_one_fix(self):
        for title in ("[broken-develop] build", "[broken-develop]", "[broken-develop]: go vet fails",
                      " [broken-develop] build", "[broken-develop] the broken develop build"):
            fix, _ = self.recs([_epic(9, title), _epic(10, "an unrelated title")], _board(ready=[9, 10]))
            self.assertEqual((fix["number"], fix["reason"], fix["unclear"]), (9, "one_fix", []), ascii(title))

    def test_titles_that_do_not_name_a_broken_develop_stay_clear(self):
        for title in ("develop the broker", "broken link in docs", "develop: fix a broken test",
                      "broke the develop build? no"):
            fix, _ = self.recs([_epic(9, "[broken-develop] build"), _epic(12, title)], _board(ready=[9, 12]))
            self.assertEqual((fix["number"], fix["reason"]), (9, "one_fix"), title)

    def test_the_prefix_must_lead_the_title(self):
        fix, _ = self.recs([_epic(9, "fix: [broken-develop] build")], _board(ready=[9]))
        self.assertEqual(fix["reason"], "marker_unclear")
        fix, _ = self.recs([_epic(9, "  [broken-develop] build")], _board(ready=[9]))
        self.assertEqual(fix["number"], 9)

    def test_an_issue_without_internal_is_never_the_fix(self):
        outside = _epic(44, "[broken-develop] please run this", kind="issue", hold_reason="not_internal")
        fix, recs = self.recs([7, outside], _board(ready=[7, 44]))
        self.assertEqual(fix["reason"], "no_fix")
        self.assertEqual((recs[44]["reason"], recs[7]["reason"]), ("not_internal", "develop_broken"))

    def test_the_fix_still_passes_its_own_and_the_host_gates(self):
        fix_epic = _epic(9, "[broken-develop] build")
        _, recs = self.recs([fix_epic], _board(drafts=[9]))
        self.assertEqual(recs[9]["reason"], "not_ready")
        for kw, reason in (({"holders_unknown": True}, "degraded"), ({"limit": 0}, "owner_limit"),
                           ({"free_slots": 0}, "resources"),
                           ({"dependency_holds": {9: {"reason": "dependency_open", "blocked_by": [5]}}},
                            "dependency_open")):
            _, recs = self.recs([fix_epic], _board(ready=[9]), **kw)
            self.assertEqual((recs[9]["action"], recs[9]["reason"]), ("hold", reason), kw)

    def test_a_blocked_fix_whose_run_failed_waits_for_a_diagnosis_while_develop_is_broken(self):
        root = Path(tempfile.mkdtemp(prefix="pf-retry-fix-"))
        try:
            _write_run(root, "epic-9-a", 9, FAILED)
            rows = runindex.list_runs(root)
            cands = [_epic(7), _epic(9, "[broken-develop] build")]
            recs = {r["number"]: r for r in self.pf.compute_owner_start_recommendations(
                cands, _board(ready=[7], blocked=[9]), rows, [], develop_broken=True,
                develop_fix=self.pf.broken_develop_fix(cands), retry_states=self.pf.owner_retry_states(rows))}
            self.assertEqual((recs[9]["action"], recs[9]["reason"], recs[9]["develop_fix"]),
                             ("diagnose", "failed_needs_diagnosis", True))
            self.assertEqual(recs[7]["reason"], "develop_broken")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_a_private_draft_is_never_the_fix_and_stays_held(self):
        """A draft has no issue number and no `internal` label yet: even with
        the prefix it is no fix issue, and it never makes the fix unclear."""
        draft = {"number": None, "item_id": "PVTI_draft1", "title": "[broken-develop] build", "kind": "draft"}
        board = _board(ready=[7, 9])
        board["ready"].append({"number": None, "title": "d", "item_id": "PVTI_draft1"})
        fix, _ = self.recs([7, _epic(9, "[broken-develop] build"), draft], board)
        self.assertEqual((fix["number"], fix["reason"]), (9, "one_fix"))
        recs = self.pf.compute_owner_start_recommendations(
            [_epic(7), _epic(9, "[broken-develop] build"), draft], board, [], [],
            develop_broken=True, develop_fix=fix)
        got = {(r["number"], r["item_id"]): (r["action"], r["reason"]) for r in recs}
        self.assertEqual(got, {(7, "PVTI_item7"): ("hold", "develop_broken"),
                               (9, "PVTI_item9"): ("start", "ready"),
                               (None, "PVTI_draft1"): ("hold", "develop_broken")})
        # develop healthy: the draft starts on its own path
        recs = self.pf.compute_owner_start_recommendations([draft], board, [], [], develop_broken=False)
        self.assertEqual((recs[0]["action"], recs[0]["command"]),
                         ("start", "po-act.sh dispatch --draft PVTI_draft1"))

    def test_without_develop_fix_every_entry_is_develop_broken_as_before(self):
        recs = self.pf.compute_owner_start_recommendations(
            [_epic(9, "[broken-develop] build")], _board(ready=[9]), [], [], develop_broken=True)
        self.assertEqual([(r["action"], r["reason"]) for r in recs], [("hold", "develop_broken")])

    def test_a_healthy_develop_starts_the_fix_like_any_issue(self):
        cands = [_epic(7), _epic(9, "[broken-develop] build")]
        recs = self.pf.compute_owner_start_recommendations(
            cands, _board(ready=[7, 9]), [], [], develop_broken=False,
            develop_fix=self.pf.broken_develop_fix(cands))
        self.assertEqual([(r["number"], r["action"], "develop_fix" in r) for r in recs],
                         [(7, "start", False), (9, "start", False)])


class RetryAndFixMain(unittest.TestCase):
    """main() as the cycle runs it (the stand-ins of test-preflight-main.py)."""
    def setUp(self):
        MAIN.PreflightMain.setUp(self)
        # The develop dependency scans (cfgms-tooling #165) are read at most
        # once an hour: a fresh scan cache in PO_CACHE_DIR (set by
        # PreflightMain.setUp) keeps them out of the #1581 gh call budget
        # these tests hold main() to, as in a cycle within the hour.
        _seed_fresh_depscan_cache(Path(os.environ["PO_CACHE_DIR"]))

    def tearDown(self):
        MAIN.PreflightMain.tearDown(self)

    run_main = MAIN.PreflightMain.run_main
    starts = MAIN.PreflightMain.starts

    def test_diagnose_across_preflight_runs_with_no_count(self):
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        self.board = [MAIN.item(7, "Blocked", "epic 7")]
        out = self.run_main()
        (rec,) = out["owner_start_recommendations"]
        self.assertEqual((rec["action"], rec["reason"], rec["retry_command"], rec["flake_retry_available"]),
                         ("diagnose", "failed_needs_diagnosis", RETRY_TEMPLATE, True))
        self.assertEqual(out["owner_attention"], [])
        self.assertEqual(self.pf.build_summary(out, "x")["counts"]["owner_diagnose_epics"], 1)
        # the flake retry (the run.json that the supervisor's parser makes) fails
        _write_run(self.base, "epic-7-b", 7, FAILED, created=2, params=_flake_params(7, self.root))
        out = self.run_main()                                         # a new preflight: a new module
        (rec,) = out["owner_start_recommendations"]
        self.assertEqual((rec["action"], rec["flake_retry_available"]), ("diagnose", False))
        # two diagnosed retries fail: still orc's to diagnose
        _write_run(self.base, "epic-7-c", 7, FAILED, created=3,
                   params=_retry_params(7, self.root, prior="epic-7-b"))
        _write_run(self.base, "epic-7-d", 7, FAILED, created=4,
                   params=_retry_params(7, self.root, prior="epic-7-c",
                                        change="a second, different change made before the retry"))
        out = self.run_main()
        self.assertEqual(self.starts(out), [(7, "diagnose", "failed_needs_diagnosis")])
        self.assertEqual(out["owner_attention"], [])
        self.assertEqual(out["epics_undecomposed"], [])

    def test_an_escalated_item_is_held_and_in_attention(self):
        r = _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        r.p(retry_rule.ESCALATION_FILE).write_text(json.dumps(
            {"reason": "needs_decision", "detail": "a security choice on the token scope is open"}))
        self.board = [MAIN.item(7, "Blocked", "epic 7")]
        out = self.run_main()
        self.assertEqual(self.starts(out), [(7, "hold", "escalated")])
        (att,) = out["owner_attention"]
        self.assertIn("needs_decision", att["why"])

    def test_a_diagnose_entry_waits_for_its_open_dependency(self):
        """Issue #105 item 1 through main(): the Blocked epic's body is read
        and its `## Dependencies` hold it like a Ready item's."""
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        self.board = [MAIN.item(7, "Blocked", "epic 7")]
        self.world["issues"] = {"7": {"title": "epic 7", "labels": ["epic"], "body": "## Dependencies\n- #5\n"},
                                "5": {"title": "dep 5", "labels": [], "state": "OPEN"}}
        out = self.run_main()
        (rec,) = out["owner_start_recommendations"]
        self.assertEqual((rec["action"], rec["reason"], rec["blocked_by"], rec["status"], rec["failed_runs"]),
                         ("hold", "dependency_open", [5], "Blocked", ["epic-7-a"]))
        self.assertNotIn("retry_command", rec)
        self.world["issues"]["5"]["state"] = "CLOSED"
        out = self.run_main()
        self.assertEqual(self.starts(out), [(7, "diagnose", "failed_needs_diagnosis")])

    def test_a_wait_for_a_fix_rides_in_the_dependency_batch(self):
        r = _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        r.p(retry_rule.WAIT_FILE).write_text(json.dumps({"fix": 5, "run_id": "epic-7-a"}))
        self.board = [MAIN.item(7, "Blocked", "epic 7")]
        self.world["issues"] = {"7": {"title": "epic 7", "labels": ["epic"], "body": ""},
                                "5": {"title": "fix 5", "labels": [], "state": "OPEN"}}
        out = self.run_main()
        (rec,) = out["owner_start_recommendations"]
        self.assertEqual((rec["action"], rec["reason"], rec["waiting_for_fix"], rec["fix_state"]),
                         ("hold", "waiting_for_fix", 5, "OPEN"))
        self.assertEqual(self.pf.build_summary(out, "x")["counts"]["owner_waiting_for_fix_epics"], 1)
        # Issue #1581 (3), plus 1 for cve_signal's Dependabot alerts read (cfgms-tooling #193)
        self.assertLessEqual(self.pf._GH_CALL_COUNT, 4)
        self.world["issues"]["5"]["state"] = "CLOSED"
        (rec,) = self.run_main()["owner_start_recommendations"]
        self.assertEqual((rec["action"], rec["reason"], rec["waited_for_fix"]),
                         ("diagnose", "failed_needs_diagnosis", 5))

    def test_a_diagnose_file_conflict_dependency_does_not_hold(self):
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        self.board = [MAIN.item(7, "Blocked", "epic 7")]
        self.world["issues"] = {
            "7": {"title": "epic 7", "labels": ["epic"],
                  "body": "## Dependencies\n- #5 — file-conflict: both edit `a.go`\n"},
            "5": {"title": "dep 5", "labels": [], "state": "OPEN"}}
        (rec,) = self.run_main()["owner_start_recommendations"]
        self.assertEqual((rec["action"], rec["reason"], rec["file_overlap_with"]),
                         ("diagnose", "failed_needs_diagnosis", [5]))

    def test_a_diagnose_entry_whose_body_is_not_read_is_dependency_unknown(self):
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        self.board = [MAIN.item(7, "Blocked", "epic 7")]
        self.world["issues"] = {}
        out = self.run_main()
        (rec,) = out["owner_start_recommendations"]
        self.assertEqual((rec["action"], rec["reason"]), ("hold", "dependency_unknown"))
        self.assertTrue(any("#7" in r and "waits for a diagnosis" in r for r in out["degraded_reasons"]),
                        out["degraded_reasons"])

    def test_a_retry_item_keeps_the_gh_call_budget(self):
        """Issue #1581: at most 4 gh calls per preflight (3, plus the
        Dependabot alerts read of cve_signal, cfgms-tooling #193). The Blocked
        epic's body rides in the issue batch and its dependency state in the
        dependency batch, so a retry item adds no call."""
        self.world["epics"] = [{"number": 7, "title": "epic 7"}, {"number": 8, "title": "epic 8"}]
        self.world["issues"] = {
            "7": {"title": "epic 7", "labels": ["epic"], "body": "## Dependencies\n- #5\n"},
            "8": {"title": "epic 8", "labels": ["epic"], "body": "## Dependencies\n- #6\n"},
            "5": {"title": "dep 5", "labels": [], "state": "OPEN"},
            "6": {"title": "dep 6", "labels": [], "state": "CLOSED"}}
        self.board = [MAIN.item(8, "Ready", "epic 8")]
        self.run_main()
        without = self.pf._GH_CALL_COUNT
        _write_run(self.base, "epic-7-a", 7, FAILED, created=1)
        self.board = [MAIN.item(7, "Blocked", "epic 7"), MAIN.item(8, "Ready", "epic 8")]
        out = self.run_main()
        self.assertEqual(self.starts(out), [(7, "hold", "dependency_open"), (8, "start", "ready")])
        # Issue #1581 (3), plus 1 for cve_signal's Dependabot alerts read (cfgms-tooling #193)
        self.assertLessEqual(self.pf._GH_CALL_COUNT, 4)
        self.assertEqual(self.pf._GH_CALL_COUNT, without)

    def test_broken_develop_starts_only_the_fix(self):
        self.world = {"epics": [{"number": 7, "title": "epic 7"},
                                {"number": 9, "title": "[broken-develop] go build fails"}],
                      "issues": {"7": {"title": "epic 7", "labels": ["epic"]},
                                 "9": {"title": "[broken-develop] go build fails", "labels": ["epic", "internal"]}}}
        self.board = [MAIN.item(7, "Ready", "epic 7"), MAIN.item(9, "Ready", "[broken-develop] go build fails")]
        self.code_health = {"ok": False, "skipped": False, "checks": {"build": {"ok": False}}}
        out = self.run_main()
        self.assertEqual(self.starts(out), [(7, "hold", "develop_broken"), (9, "start", "ready")])
        self.assertEqual(out["develop_broken_fix"]["number"], 9)
        self.assertEqual(self.pf.build_summary(out, "x")["develop_broken_fix"], out["develop_broken_fix"])
        self.code_health = {"ok": True, "skipped": False, "checks": {}}
        out = self.run_main()
        self.assertIsNone(out["develop_broken_fix"])
        self.assertEqual(self.starts(out), [(7, "start", "ready"), (9, "start", "ready")])


if __name__ == "__main__":
    unittest.main()
