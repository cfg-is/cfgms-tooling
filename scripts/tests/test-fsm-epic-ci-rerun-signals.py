#!/usr/bin/env python3
"""
Tests: the one rerun of the failed CI jobs of a slice's head commit (see
test-fsm-epic-ci-rerun.py), second part.

  * a conflict, a failed review, a queue removal or a closed pull request acts
    at once, also while a rerun runs;
  * what is read before the request, and what an unclear answer means;
  * the time limit of one decision and the cases in which it reruns nothing.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-ci-rerun-signals.py
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ci_rerun_lib import CiRerunCase, DONE, FAIL_REVIEW, submit, write  # noqa: E402


class TestOtherSignals(CiRerunCase):
    """While the failed jobs run again only `checks_failed` (or no signal) is
    held. A conflict, a trusted review FAIL, a queue kick and a closed or
    merged pull request act at once, as without the rerun."""

    def during_rerun(self, plan=None):
        pr, head = self.start(plan=plan or [[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.fail_head(pr, head)
        self.wait_reruns()
        self.wait_phase("requested")
        self.held_for_polls("/actions/runs/7001", 2)
        self.assertEqual(self.status(1)["state"], "LANDING")      # the failed rollup alone is held
        return pr, head

    def test_a_conflict_wakes_the_owner_at_once(self):
        pr, head = self.during_rerun()
        self.set_pr(pr["number"], mergeable="CONFLICTING")
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.wake_events(), ["conflicting"])
        self.merge(pr)
        self.finish()

    def test_a_review_that_fails_wakes_the_owner_at_once(self):
        pr, head = self.during_rerun()
        self.add_comment(pr["number"], "<!-- cfgms-acceptance-review -->\n## Acceptance Review \u2014 FAIL\n\nx\n",
                         "fsm-bot")
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.wake_events(), ["review_findings"])
        self.merge(pr)
        self.finish()

    def test_a_removal_from_the_merge_queue_wakes_the_owner_at_once(self):
        pr, head = self.during_rerun()
        later = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 2))
        self.set_pr(pr["number"], removedAt=later, removedReason="failed_checks", inQueue=False)
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.wake_events(), ["queue_kicked"])
        self.merge(pr)
        self.finish()

    def test_a_closed_pull_request_ends_the_slice_at_once(self):
        pr, head = self.during_rerun(plan=[[write("src/a.go", "package src\n"), submit(1)], [DONE]])
        self.close(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)          # nothing merged: done.md is refused
        self.assertEqual(self.status(1)["state"], "CLOSED")
        self.assertEqual(self.woke_for_checks(), [])

    def test_a_slice_that_is_not_in_landing_is_never_held_nor_rerun(self):
        # woken for a review verdict: a failed rollup afterwards is a new reason
        # to wake the owner, and no job is run again meanwhile
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [], [DONE]])
        self.add_comment(pr["number"], "<!-- cfgms-acceptance-review -->\n## Acceptance Review \u2014 FAIL\n\nx\n",
                         "fsm-bot")
        self.wait_state(1, "NEEDS_OWNER")
        self.wait_for("the end of turn 2", lambda: len(self.recs("owner_turn_end")) >= 2)
        self.fail_head(pr, head)
        self.wait_for("a second wake", lambda: len(self.wake_events()) >= 2)
        self.assertEqual(self.wake_events(), ["review_findings", "checks_failed"])
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.phases(), [])
        self.merge(pr)
        self.finish()


class TestBeforeAndAfterTheRequest(CiRerunCase):
    def test_a_review_that_fails_is_seen_before_any_request_is_sent(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        late = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 2))
        self.fail_head(pr, head, comments=[{"body": FAIL_REVIEW, "author": {"login": "fsm-bot"},
                                            "createdAt": late}])
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.wake_events(), ["review_findings"])
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.phases(), [])
        self.merge(pr)
        self.finish()

    def test_a_request_with_no_answer_stays_requested_until_the_start_limit(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]],
                              env={"FSM_FAKE_GH_FAIL": "rerun-unclear"})
        self.fail_head(pr, head)
        self.wait_phase("requested")
        self.held_for_polls("/actions/runs/7001", 3)
        self.assertEqual(self.status(1)["state"], "LANDING")
        self.assertEqual(self.phases(), ["requested"])            # not "refused"
        self.clock_forward(1000)                                   # past CFGMS_FSM_CI_RERUN_START_SECS
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.phases(), ["requested", "not_started"])
        self.merge(pr)
        self.finish()

    def test_a_slice_woken_while_the_rerun_runs_is_woken_again_for_the_failed_checks(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [], [DONE]])
        self.fail_head(pr, head)
        self.wait_reruns()
        self.wait_phase("requested")
        self.add_comment(pr["number"], FAIL_REVIEW, "fsm-bot")
        self.wait_state(1, "NEEDS_OWNER")
        self.wait_for("the end of turn 2", lambda: len(self.recs("owner_turn_end")) >= 2)
        # the rerun still runs and the rollup still fails: not LANDING, so not held
        self.wait_for("a second wake", lambda: len(self.wake_events()) >= 2)
        self.assertEqual(self.wake_events(), ["review_findings", "checks_failed"])
        self.merge(pr)
        self.finish()

    def test_the_login_of_the_flake_issues_is_read_once_inside_the_decision(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.fail_head(pr, head, files=["src/a.go", "pkg/other/x.go"])    # the flake issues are read
        self.wait_state(1, "NEEDS_OWNER")
        users = [r["argv"] for r in self.f.records("gh") if r["argv"][:2] == ["api", "user"]]
        self.assertEqual(users, [["api", "user", "--jq", ".login"]])
        self.merge(pr)
        self.finish()


class TestDecisionLimits(CiRerunCase):
    def test_slow_reads_end_the_decision_and_wake_the_owner_as_before(self):
        # every read takes 1.2 s; all the reads of the decision share 3 s
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]],
                              env={"CFGMS_FSM_CI_RERUN_DECIDE_SECS": "3", "FSM_FAKE_GH_DELAY": "1.2"})
        self.fail_head(pr, head)
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.phases(), ["skipped"])
        self.merge(pr)
        self.finish()

    def test_a_run_that_was_run_again_by_somebody_is_not_run_again(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.fail_head(pr, head, attempt=2)
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.phases(), ["skipped"])
        self.assertIn("attempt 2", self.notes()[0]["why"])
        self.merge(pr)
        self.finish()

    def test_a_check_list_that_is_not_complete_is_not_judged(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]],
                              env={"FSM_FAKE_GH_CHECK_TOTAL_EXTRA": "3"})
        self.fail_head(pr, head)
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.reruns(), [])
        self.assertIn("in full", self.notes()[0]["why"])
        self.merge(pr)
        self.finish()

    def test_somebody_else_running_the_jobs_just_now_is_not_a_refusal(self):
        pr, head = self.start()
        self.mutate(lambda st: st.update(rerun_by_other=True))
        self.fail_head(pr, head)
        self.wait_for("both requests", lambda: self.reads("rerun-failed-jobs") >= 2)
        self.held_for_polls("/actions/runs/7002", 2)              # the polls after the requests
        self.assertEqual(self.status(1)["state"], "LANDING")
        self.assertEqual(self.phases(), ["requested"])            # not "refused"
        self.end_rerun(pr, head, ok=True)
        self.wait_phase("passed")
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.woke_for_checks(), [])

    def test_a_file_the_slice_renamed_away_counts_as_changed(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.fail_head(pr, head, files=[{"filename": "src/y.go", "previous_filename": "pkg/other/x.go"}])
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.reruns(), [])
        self.assertIn("slice changes that package", self.notes()[0]["why"])
        self.merge(pr)
        self.finish()


if __name__ == "__main__":
    unittest.main(verbosity=2)
