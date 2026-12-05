#!/usr/bin/env python3
"""
Tests: the preflight classifies stuck CI as stuck, not pending
(cfg-is/cfgms#5948).

PR #5897 (2026-11-05) sat ~18 hours as "defer, CI pending" because two of
its head's workflow runs ended `startup_failure` — those runs never report
their checks, so the required contexts stayed pending forever.

AC1: a head whose runs include a `startup_failure` conclusion is reported as
     `ci_stuck` with a rebase recommendation, not `defer`.
AC2: a head with runs queued or in progress is still `defer`.
AC3: a head whose required contexts stay pending past
     CI_STALE_PENDING_MINUTES with no run queued or in progress is
     `ci_stuck` (rerun when a completed run can be re-run, else rebase).

Run: python3 .claude/tooling/scripts/tests/test-preflight-ci-stuck.py
"""
import importlib.util
import os
import unittest
from datetime import datetime, timedelta, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PREFLIGHT_PATH = os.path.join(SCRIPT_DIR, "..", "po-cycle-preflight.py")
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)


def _load_preflight():
    spec = importlib.util.spec_from_file_location("preflight", PREFLIGHT_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


NOW = datetime(2026, 11, 6, 10, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(run_id, name, status="completed", conclusion="success", attempt=1, updated=None,
         workflow_id=None, created=None):
    """A workflow run as returned by `actions/runs?head_sha=` (fields used)."""
    run = {
        "id": run_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "run_attempt": attempt,
        "updated_at": _iso(updated or (NOW - timedelta(hours=17))),
    }
    if workflow_id is not None:
        run["workflow_id"] = workflow_id
    if created is not None:
        run["created_at"] = _iso(created)
    return run


def _pending_rollup():
    """Rollup shape of PR #5897: some contexts done, required ones pending."""
    return [
        {"name": "lint-log-injection", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"name": "staticcheck-scan", "status": "QUEUED", "conclusion": None},
        {"name": "security-deployment-gate", "status": "QUEUED", "conclusion": None},
    ]


def _pr_summary(pf, ci_stuck=None, has_review=False, verdict=None):
    return {
        "pr": 5897,
        "story_number": 5819,
        "head_ref": "feature/story-5819-agent",
        "is_draft": False,
        "is_external": False,
        "is_released": False,
        "merge_state_status": "BLOCKED",
        "mergeable": "MERGEABLE",
        "auto_merge_enabled": False,
        "has_acceptance_review_comment": has_review,
        "latest_review_verdict": verdict,
        "latest_review_comment_date": None,
        "latest_commit_date": _iso(NOW - timedelta(hours=18)),
        "wip_session_failed": False,
        "ci_summary": pf.ci_summary(_pending_rollup()),
        "ci_stuck": ci_stuck,
    }


class TestClassifyCiStuck(unittest.TestCase):

    def setUp(self):
        self.pf = _load_preflight()
        self.ci = self.pf.ci_summary(_pending_rollup())
        self.assertEqual(self.ci["overall"], "pending")

    # --- AC1: startup_failure -> stuck with an actionable recommendation ---

    def test_startup_failure_is_stuck_with_rebase(self):
        runs = [
            _run(42068751204, "golangci-lint", conclusion="startup_failure"),
            _run(42068727913, "Cross-Platform Build Validation (PR)", conclusion="startup_failure"),
            _run(42068002323, "lint-log-injection"),
        ]
        stuck = self.pf.classify_ci_stuck(self.ci, runs, NOW, _iso(NOW - timedelta(hours=18)))
        self.assertIsNotNone(stuck, "startup_failure head must be classified stuck")
        self.assertEqual(stuck["kind"], "startup_failure")
        self.assertEqual(stuck["remedy"], "rebase")
        self.assertIn("golangci-lint", stuck["runs"])

        rec = self.pf.compute_review_recommendations(
            [_pr_summary(self.pf, ci_stuck=stuck)], queued_pr_numbers=set())[0]
        self.assertEqual(rec["action"], "ci_stuck")
        self.assertNotEqual(rec["action"], "defer")
        self.assertEqual(rec["remedy"], "rebase")
        self.assertIn("startup_failure", rec["reason"])
        self.assertIn("rebase-pr.sh", rec["reason"])

    def test_startup_failure_is_stuck_even_with_other_runs_active(self):
        """A run that failed to start never reports, so other runs still
        going do not make waiting useful."""
        runs = [
            _run(1, "golangci-lint", conclusion="startup_failure"),
            _run(2, "Test Suite", status="in_progress", conclusion=None, updated=NOW),
        ]
        stuck = self.pf.classify_ci_stuck(self.ci, runs, NOW)
        self.assertIsNotNone(stuck)
        self.assertEqual(stuck["kind"], "startup_failure")

    def test_stuck_also_replaces_defer_on_reviewed_paths(self):
        stuck = self.pf.classify_ci_stuck(
            self.ci, [_run(1, "golangci-lint", conclusion="startup_failure")], NOW)
        pr = _pr_summary(self.pf, ci_stuck=stuck, has_review=True, verdict=None)
        rec = self.pf.compute_review_recommendations([pr], queued_pr_numbers=set())[0]
        self.assertEqual(rec["action"], "ci_stuck")

    # --- AC2: ordinary pending still defers ---

    def test_queued_runs_are_pending(self):
        runs = [
            _run(1, "Test Suite", status="queued", conclusion=None),
            _run(2, "lint-log-injection"),
        ]
        self.assertIsNone(self.pf.classify_ci_stuck(self.ci, runs, NOW))

    def test_in_progress_runs_are_pending(self):
        runs = [
            _run(1, "Test Suite", status="in_progress", conclusion=None),
            _run(2, "lint-log-injection"),
        ]
        stuck = self.pf.classify_ci_stuck(self.ci, runs, NOW)
        self.assertIsNone(stuck)
        rec = self.pf.compute_review_recommendations(
            [_pr_summary(self.pf, ci_stuck=stuck)], queued_pr_numbers=set())[0]
        self.assertEqual(rec["action"], "defer")
        self.assertIn("CI pending", rec["reason"])

    def test_recent_pending_without_active_runs_is_pending(self):
        """Inside the threshold a chained run may still appear."""
        recent = NOW - timedelta(minutes=self.pf.CI_STALE_PENDING_MINUTES - 5)
        runs = [_run(1, "lint-log-injection", updated=recent)]
        self.assertIsNone(self.pf.classify_ci_stuck(self.ci, runs, NOW))

    def test_failed_run_lookup_is_not_stuck(self):
        """runs=None (lookup failed) must not read as 'no run is active'."""
        self.assertIsNone(self.pf.classify_ci_stuck(
            self.ci, None, NOW, _iso(NOW - timedelta(days=2))))

    def test_non_pending_rollup_is_never_stuck(self):
        green = self.pf.ci_summary([{"name": "a", "status": "COMPLETED", "conclusion": "SUCCESS"}])
        runs = [_run(1, "x", conclusion="startup_failure")]
        self.assertIsNone(self.pf.classify_ci_stuck(green, runs, NOW))

    # --- AC3: pending past the threshold with no active runs -> stuck ---

    def test_stale_pending_no_active_runs_is_stuck_rebase(self):
        old = NOW - timedelta(minutes=self.pf.CI_STALE_PENDING_MINUTES + 30)
        runs = [_run(1, "lint-log-injection", updated=old),
                _run(2, "Agent Image Build", updated=old)]
        stuck = self.pf.classify_ci_stuck(self.ci, runs, NOW)
        self.assertIsNotNone(stuck, "pending past threshold with no active run must be stuck")
        self.assertEqual(stuck["kind"], "stale_pending")
        self.assertEqual(stuck["remedy"], "rebase")
        rec = self.pf.compute_review_recommendations(
            [_pr_summary(self.pf, ci_stuck=stuck)], queued_pr_numbers=set())[0]
        self.assertEqual(rec["action"], "ci_stuck")

    def test_stale_pending_no_runs_at_all_uses_commit_date(self):
        stuck = self.pf.classify_ci_stuck(
            self.ci, [], NOW, _iso(NOW - timedelta(hours=3)))
        self.assertIsNotNone(stuck)
        self.assertEqual(stuck["kind"], "stale_pending")

    def test_stale_pending_with_rerunnable_run_recommends_rerun(self):
        old = NOW - timedelta(hours=2)
        runs = [_run(11, "Test Suite", conclusion="cancelled", updated=old),
                _run(12, "lint-log-injection", updated=old)]
        stuck = self.pf.classify_ci_stuck(self.ci, runs, NOW)
        self.assertEqual(stuck["remedy"], "rerun")
        self.assertEqual(stuck["rerun_run_ids"], [11])
        rec = self.pf.compute_review_recommendations(
            [_pr_summary(self.pf, ci_stuck=stuck)], queued_pr_numbers=set())[0]
        self.assertEqual(rec["action"], "ci_stuck")
        self.assertEqual(rec["rerun_run_ids"], [11])
        self.assertIn("gh run rerun --repo cfg-is/cfgms 11", rec["reason"])

    def test_stale_pending_already_rerun_falls_back_to_rebase(self):
        old = NOW - timedelta(hours=2)
        runs = [_run(11, "Test Suite", conclusion="cancelled", attempt=2, updated=old)]
        stuck = self.pf.classify_ci_stuck(self.ci, runs, NOW)
        self.assertEqual(stuck["remedy"], "rebase")

    # --- only the newest run per workflow on the head counts (PR #6652) ---

    def test_6652_older_startup_failure_newer_success_is_not_stuck(self):
        """PR #6652, head c02fe3c: CLA Check run 47002343155 ended
        startup_failure, a close+reopen started run 47014796606 on the same
        head, which succeeded. Another workflow's newer run is still going."""
        first, second = NOW - timedelta(minutes=90), NOW - timedelta(minutes=5)
        runs = [
            _run(47002343155, "CLA Check", conclusion="startup_failure",
                 workflow_id=283898013, created=first, updated=first),
            _run(47014796606, "CLA Check", workflow_id=283898013,
                 created=second, updated=second),
            _run(47002343273, "Test Suite Validation", workflow_id=178544154,
                 created=first, updated=first),
            _run(47014796422, "Test Suite Validation", status="in_progress", conclusion=None,
                 workflow_id=178544154, created=second, updated=second),
        ]
        self.assertIsNone(self.pf.classify_ci_stuck(self.ci, runs, NOW))
        # order of the REST list must not matter
        self.assertIsNone(self.pf.classify_ci_stuck(self.ci, list(reversed(runs)), NOW))

    def test_newer_startup_failure_after_older_success_is_stuck(self):
        first, second = NOW - timedelta(minutes=90), NOW - timedelta(minutes=5)
        runs = [
            _run(100, "CLA Check", workflow_id=7, created=first, updated=first),
            _run(200, "CLA Check", conclusion="startup_failure", workflow_id=7,
                 created=second, updated=second),
        ]
        stuck = self.pf.classify_ci_stuck(self.ci, runs, NOW)
        self.assertIsNotNone(stuck)
        self.assertEqual(stuck["kind"], "startup_failure")
        self.assertEqual(stuck["runs"], ["CLA Check"])

    def test_same_created_at_newest_is_larger_id(self):
        same = NOW - timedelta(minutes=5)
        runs = [
            _run(300, "CLA Check", conclusion="startup_failure", workflow_id=7, created=same),
            _run(301, "CLA Check", workflow_id=7, created=same,
                 status="in_progress", conclusion=None, updated=same),
        ]
        self.assertIsNone(self.pf.classify_ci_stuck(self.ci, runs, NOW))

    def test_workflow_id_keys_runs_not_name(self):
        """Two workflows can share a display name; a newer run of one does not
        supersede a startup_failure of the other."""
        first, second = NOW - timedelta(minutes=90), NOW - timedelta(minutes=5)
        runs = [
            _run(400, "Gate", conclusion="startup_failure", workflow_id=1, created=first),
            _run(401, "Gate", workflow_id=2, created=second, updated=second),
        ]
        stuck = self.pf.classify_ci_stuck(self.ci, runs, NOW)
        self.assertIsNotNone(stuck)
        self.assertEqual(stuck["kind"], "startup_failure")

    def test_stale_pending_ignores_superseded_cancelled_run(self):
        """An older cancelled run superseded by a newer success of the same
        workflow is not re-run; the remedy falls to rebase."""
        older, newer = NOW - timedelta(hours=3), NOW - timedelta(hours=2)
        runs = [
            _run(500, "Test Suite", conclusion="cancelled", workflow_id=9,
                 created=older, updated=older),
            _run(501, "Test Suite", workflow_id=9, created=newer, updated=newer),
        ]
        stuck = self.pf.classify_ci_stuck(self.ci, runs, NOW)
        self.assertEqual(stuck["kind"], "stale_pending")
        self.assertEqual(stuck["remedy"], "rebase")
        self.assertEqual(stuck["rerun_run_ids"], [])

    def test_older_run_still_in_progress_keeps_defer(self):
        """Review finding: an older run of a workflow is still in progress and
        a newer run of it finished 45 minutes ago. CI is still moving, so the
        PR defers; it is not stale_pending with a rebase remedy."""
        runs = [
            _run(1, "XP", status="in_progress", conclusion=None, workflow_id=7,
                 created=NOW - timedelta(minutes=60), updated=NOW - timedelta(minutes=59)),
            _run(2, "XP", workflow_id=7,
                 created=NOW - timedelta(minutes=50), updated=NOW - timedelta(minutes=45)),
        ]
        self.assertIsNone(self.pf.classify_ci_stuck(self.ci, runs, NOW))

    def test_last_activity_counts_an_older_run_updated_recently(self):
        """The idle time is measured from the latest activity of any run, not
        only from the newest run of each workflow."""
        runs = [
            _run(1, "XP", workflow_id=7, created=NOW - timedelta(hours=3),
                 updated=NOW - timedelta(minutes=5)),
            _run(2, "XP", workflow_id=7, created=NOW - timedelta(hours=2),
                 updated=NOW - timedelta(hours=2)),
        ]
        self.assertIsNone(self.pf.classify_ci_stuck(self.ci, runs, NOW))

    def test_threshold_is_a_named_constant(self):
        self.assertIsInstance(self.pf.CI_STALE_PENDING_MINUTES, int)
        self.assertGreater(self.pf.CI_STALE_PENDING_MINUTES, 0)


def _cr(name, conclusion, started, status="COMPLETED", workflow="Test Suite Validation",
        db_id=None, completed=None):
    """A CheckRun rollup entry with the fields `gh pr view --json
    statusCheckRollup` returns (no id) plus databaseId when given (the
    preflight's GraphQL query fetches it)."""
    c = {"__typename": "CheckRun", "name": name, "status": status,
         "conclusion": conclusion, "workflowName": workflow,
         "startedAt": started, "completedAt": completed}
    if db_id is not None:
        c["databaseId"] = db_id
    return c


class TestCiSummaryNewestEntry(unittest.TestCase):
    """ci_summary counts only the newest rollup entry per check (PR #6652)."""

    OLD = "2026-12-03T00:19:57Z"
    NEW = "2026-12-03T01:50:18Z"

    def setUp(self):
        self.pf = _load_preflight()

    def test_older_failure_newer_success_is_green(self):
        s = self.pf.ci_summary([
            _cr("unit-tests-api", "FAILURE", self.OLD),
            _cr("unit-tests-api", "SUCCESS", self.NEW),
        ])
        self.assertEqual(s["overall"], "green")
        self.assertEqual((s["pass"], s["fail"]), (1, 0))

    def test_newer_failure_after_older_success_is_red(self):
        s = self.pf.ci_summary([
            _cr("unit-tests-api", "SUCCESS", self.OLD),
            _cr("unit-tests-api", "FAILURE", self.NEW),
        ])
        self.assertEqual(s["overall"], "red")
        self.assertEqual(s["failed_checks"], ["unit-tests-api"])

    def test_6652_shape_newer_run_in_progress_is_pending(self):
        """#6652 after the reopen: old SUCCESS, new IN_PROGRESS (null conclusion)."""
        s = self.pf.ci_summary([
            _cr("unit-tests-api", "SUCCESS", self.OLD, completed="2026-12-03T00:29:27Z"),
            _cr("unit-tests-api", "", self.NEW, status="IN_PROGRESS"),
            _cr("CLA signature check", "SUCCESS", "2026-12-03T01:50:08Z", workflow="CLA Check"),
        ])
        self.assertEqual(s["overall"], "pending")
        self.assertEqual(s["pending_checks"], ["unit-tests-api"])

    def test_unstarted_entry_ranks_newest(self):
        """A queued run has no startedAt yet; it must not lose to an older pass."""
        s = self.pf.ci_summary([
            _cr("unit-tests-api", "SUCCESS", self.OLD),
            _cr("unit-tests-api", None, None, status="QUEUED"),
        ])
        self.assertEqual(s["overall"], "pending")

    def test_finished_entry_without_timestamps_ranks_oldest(self):
        """Review finding: a COMPLETED SUCCESS with no timestamps must not
        hide a dated FAILURE (even one with a smaller databaseId)."""
        s = self.pf.ci_summary([
            _cr("t", "FAILURE", "2026-12-03T11:00:00Z", workflow="W", db_id=10),
            _cr("t", "SUCCESS", None, workflow="W", db_id=50),
        ])
        self.assertEqual(s["overall"], "red")

    def test_completed_at_used_when_started_at_missing(self):
        s = self.pf.ci_summary([
            _cr("unit-tests-api", "FAILURE", None, completed=self.OLD),
            _cr("unit-tests-api", "SUCCESS", None, completed=self.NEW),
        ])
        self.assertEqual(s["overall"], "green")

    def test_same_start_tie_breaks_on_larger_database_id(self):
        s = self.pf.ci_summary([
            _cr("unit-tests-api", "SUCCESS", self.NEW, db_id=143941565872),
            _cr("unit-tests-api", "FAILURE", self.NEW, db_id=143941565871),
        ])
        self.assertEqual(s["overall"], "green")
        s = self.pf.ci_summary([
            _cr("unit-tests-api", "SUCCESS", self.NEW, db_id=143941565871),
            _cr("unit-tests-api", "FAILURE", self.NEW, db_id=143941565872),
        ])
        self.assertEqual(s["overall"], "red")

    def test_full_tie_keeps_the_worst_verdict(self):
        """No timestamp or id tells them apart: a failure must not go green."""
        for order in (("SUCCESS", "FAILURE"), ("FAILURE", "SUCCESS")):
            s = self.pf.ci_summary([
                {"name": "unit-tests-api", "status": "COMPLETED", "conclusion": order[0]},
                {"name": "unit-tests-api", "status": "COMPLETED", "conclusion": order[1]},
            ])
            self.assertEqual(s["overall"], "red", order)

    def test_same_name_in_different_workflows_both_count(self):
        """`changes` exists in two workflows on #6652; a newer pass in one
        does not hide a failure in the other."""
        s = self.pf.ci_summary([
            _cr("changes", "FAILURE", self.OLD, workflow="Cross-Platform Build Validation (PR)"),
            _cr("changes", "SUCCESS", self.NEW, workflow="Test Suite Validation"),
        ])
        self.assertEqual(s["overall"], "red")

    def test_status_context_newest_by_created_at(self):
        nodes = {"contexts": {"nodes": [
            {"__typename": "StatusContext", "context": "ci/legacy", "state": "FAILURE",
             "createdAt": self.OLD},
            {"__typename": "StatusContext", "context": "ci/legacy", "state": "SUCCESS",
             "createdAt": self.NEW},
        ]}}
        s = self.pf.ci_summary(self.pf._normalize_status_check_rollup(nodes))
        self.assertEqual(s["overall"], "green")

    def test_graphql_check_run_fields_reach_ci_summary(self):
        """The preflight's GraphQL node shape (as returned for #6652) keeps
        startedAt, databaseId and the workflow name through normalization."""
        nodes = {"contexts": {"nodes": [
            {"__typename": "CheckRun", "name": "unit-tests-api", "status": "COMPLETED",
             "conclusion": "FAILURE", "startedAt": self.OLD,
             "completedAt": "2026-12-03T00:29:27Z", "databaseId": 143898202835,
             "checkSuite": {"workflowRun": {"workflow": {"name": "Test Suite Validation"}}}},
            {"__typename": "CheckRun", "name": "unit-tests-api", "status": "COMPLETED",
             "conclusion": "SUCCESS", "startedAt": self.NEW,
             "completedAt": "2026-12-03T01:59:21Z", "databaseId": 143941565871,
             "checkSuite": {"workflowRun": {"workflow": {"name": "Test Suite Validation"}}}},
        ]}}
        flat = self.pf._normalize_status_check_rollup(nodes)
        self.assertEqual(flat[1]["databaseId"], 143941565871)
        self.assertEqual(flat[1]["workflowName"], "Test Suite Validation")
        self.assertEqual(self.pf.ci_summary(flat)["overall"], "green")

    def test_graphql_query_requests_the_ranking_fields(self):
        with open(PREFLIGHT_PATH) as f:
            src = f.read()
        for field in ("startedAt completedAt databaseId",
                      "checkSuite { workflowRun { workflow { name } } }",
                      "context state createdAt"):
            self.assertIn(field, src)


HEAD_OID = "c02fe3c27d76f079ef818b11b89aa8900065d1bf"


def _node(name, conclusion, started, workflow="Test Suite Validation", db_id=1, status="COMPLETED"):
    """A CheckRun node as the preflight's GraphQL rollup query returns it."""
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "startedAt": started, "completedAt": started, "databaseId": db_id,
            "checkSuite": {"workflowRun": {"workflow": {"name": workflow}}}}


def _filler(count, start_id=1000):
    """`count` distinct passing checks from the older run."""
    return [_node(f"job-{start_id + i}", "SUCCESS", "2026-12-03T00:19:44Z", db_id=start_id + i)
            for i in range(count)]


class FakeRollupGh:
    """Answers the overview query and the rollup page query from fixed pages.

    `pages[pr]` is the list of context-node pages of that PR's head; the
    overview carries page 0, the page query the rest. `fail_page` names a page
    index whose fetch fails. Every page call is recorded with its oid.
    """

    def __init__(self, pages, fail_page=None):
        self.pages = pages
        self.fail_page = fail_page
        self.page_calls = []

    @staticmethod
    def _contexts(pages, i):
        return {"pageInfo": {"hasNextPage": i + 1 < len(pages),
                             "endCursor": f"cursor-{i}" if i + 1 < len(pages) else None},
                "nodes": pages[i]}

    def __call__(self, *args, check=True):
        query = next(a for a in args if str(a).startswith("query="))
        if "mergeQueue(branch" in query:
            prs = [{
                "number": pr, "title": "t", "body": "", "headRefName": f"feature/story-{pr}-x",
                "headRefOid": f"{HEAD_OID[:-4]}{pr:04d}",
                "commits": {"nodes": [{"commit": {
                    "oid": f"{HEAD_OID[:-4]}{pr:04d}", "committedDate": "2026-12-03T00:19:00Z",
                    "statusCheckRollup": {"state": "PENDING",
                                          "contexts": self._contexts(pages, 0)}}}]},
            } for pr, pages in self.pages.items()]
            return {"data": {"repository": {"issues": {"nodes": []},
                                            "mergeQueue": {"entries": {"nodes": []}}},
                             "storyPRs": {"nodes": prs}, "bodyRefs": {"nodes": []}}}
        oid = next(a[4:] for a in args if str(a).startswith("oid="))
        cursor = next(a[7:] for a in args if str(a).startswith("cursor="))
        self.page_calls.append((oid, cursor))
        pr = int(oid[-4:])
        i = int(cursor.split("-")[1]) + 1
        if i == self.fail_page:
            return None
        return {"data": {"repository": {"object": {"statusCheckRollup": {
            "contexts": self._contexts(self.pages[pr], i)}}}}}


class TestRollupPagination(unittest.TestCase):
    """statusCheckRollup contexts are read past the first 100 (PR #6652 had 136)."""

    OLD = "2026-12-03T00:19:57Z"
    NEW = "2026-12-03T01:50:18Z"

    def setUp(self):
        self.pf = _load_preflight()

    def _overview_ci(self, fake):
        self.pf.gh = fake
        prs = self.pf.gh_graphql_pipeline_overview()["prs"]
        return {p["number"]: self.pf.ci_summary(p["statusCheckRollup"],
                                                incomplete=p["statusCheckRollup_incomplete"])
                for p in prs}

    def test_newest_copy_on_page_two_wins(self):
        """Older FAILURE on page 1, its newer SUCCESS copy on page 2: green."""
        page1 = _filler(99) + [_node("unit-tests-api", "FAILURE", self.OLD, db_id=1)]
        page2 = _filler(30, start_id=5000) + [_node("unit-tests-api", "SUCCESS", self.NEW, db_id=2)]
        fake = FakeRollupGh({6652: [page1, page2]})
        ci = self._overview_ci(fake)[6652]
        self.assertEqual(ci["overall"], "green")
        self.assertFalse(ci["incomplete"])
        self.assertEqual(ci["pass"], 99 + 30 + 1)
        self.assertEqual(fake.page_calls, [(f"{HEAD_OID[:-4]}6652", "cursor-0")])

    def test_failure_on_page_two_is_red(self):
        page1 = _filler(100)
        page2 = [_node("unit-tests-rest", "FAILURE", self.NEW, db_id=3)]
        ci = self._overview_ci(FakeRollupGh({6652: [page1, page2]}))[6652]
        self.assertEqual(ci["overall"], "red")
        self.assertEqual(ci["failed_checks"], ["unit-tests-rest"])

    def test_failed_page_fetch_is_pending_never_green(self):
        page1 = _filler(100)
        page2 = [_node("unit-tests-rest", "FAILURE", self.NEW, db_id=3)]
        ci = self._overview_ci(FakeRollupGh({6652: [page1, page2]}, fail_page=1))[6652]
        self.assertEqual(ci["overall"], "pending")
        self.assertTrue(ci["incomplete"])

    def test_failure_on_a_later_page_after_a_failed_middle_page_stays_pending(self):
        pages = [_filler(100), _filler(100, start_id=3000), [_node("x", "SUCCESS", self.NEW)]]
        ci = self._overview_ci(FakeRollupGh({6652: pages}, fail_page=2))[6652]
        self.assertEqual(ci["overall"], "pending")

    def test_per_pr_page_cap_marks_incomplete(self):
        cap = self.pf.ROLLUP_MAX_EXTRA_PAGES_PER_PR
        pages = [_filler(100, start_id=1000 * (i + 1)) for i in range(cap + 2)]
        fake = FakeRollupGh({6652: pages})
        ci = self._overview_ci(fake)[6652]
        self.assertEqual(len(fake.page_calls), cap)
        self.assertEqual(ci["overall"], "pending")
        self.assertTrue(ci["incomplete"])

    def test_cycle_budget_bounds_calls_across_prs(self):
        budget = self.pf.ROLLUP_EXTRA_PAGE_CALLS_PER_CYCLE
        per_pr = self.pf.ROLLUP_MAX_EXTRA_PAGES_PER_PR
        n_prs = budget // per_pr + 2
        pages = {7000 + i: [_filler(100, start_id=1000 * (j + 1)) for j in range(per_pr + 1)]
                 for i in range(n_prs)}
        fake = FakeRollupGh(pages)
        ci = self._overview_ci(fake)
        self.assertEqual(len(fake.page_calls), budget)
        complete = [pr for pr, c in ci.items() if not c["incomplete"]]
        self.assertEqual(len(complete), budget // per_pr)
        for pr, c in ci.items():
            if c["incomplete"]:
                self.assertEqual(c["overall"], "pending", pr)

    def test_single_page_rollup_costs_no_extra_call(self):
        fake = FakeRollupGh({6652: [_filler(40)]})
        ci = self._overview_ci(fake)[6652]
        self.assertEqual(fake.page_calls, [])
        self.assertEqual(ci["overall"], "green")

    def test_incomplete_flag_overrides_a_green_read(self):
        ci = self.pf.ci_summary([{"name": "a", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                                incomplete=True)
        self.assertEqual(ci["overall"], "pending")


if __name__ == "__main__":
    unittest.main(verbosity=2)
