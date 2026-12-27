#!/usr/bin/env python3
"""
Tests: the one rerun of the failed CI jobs of a slice's head commit, before
the owner is woken (scripts/fsm/epic.py ci_rerun_*, scripts/fsm/ciflake.py).

  * a failure that looks like a flake is rerun once, with no wake and no round;
    a failure that does not wakes the owner at once, as before;
  * the old failed rollup, between the request and the new attempt, wakes no one;
  * at most one rerun for each head, also after a restart of the supervisor;
  * time limits: a run that does not end, a rerun that does not start;
  * the end of the rerun is noted in state.jsonl, and checks.log says at the
    top what failed both times when the checks fail again.

Same harness as test-fsm-epic.py (fsm_epiclib.py). The judgement itself is in
test-fsm-ci-flake.py.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-ci-rerun.py
"""
import signal
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_epiclib import EpicCase, DONE, submit, write  # noqa: E402

MOD = "github.com/cfgis/cfgms"
JOB, GATE = "Windows Unit Tests (steward)", "Build Gate"
#: short limits for the tests (the supervisor reads them at start)
LIMITS = {"CFGMS_FSM_CI_RERUN_START_SECS": "600", "CFGMS_FSM_CI_RERUN_WAIT_SECS": "600",
          "CFGMS_FSM_CI_RERUN_SETTLE_SECS": "600", "CFGMS_FSM_CI_RERUN_FINISH_SECS": "600"}


def log_of(*tests, pkg="pkg/other"):
    """A plain `go test` log with failing tests in a package."""
    body = "".join(f"--- FAIL: {t} (0.10s)\n    x_test.go:9: Condition never satisfied\n" for t in tests)
    return f"ok  \t{MOD}/pkg/fine\t0.2s\n{body}FAIL\nFAIL\t{MOD}/{pkg}\t1.5s\n"


class CiRerunCase(EpicCase):
    def mutate(self, fn):
        st = self.f.gh()
        fn(st)
        self.f.gh(st)

    def start(self, plan=None, env=None):
        self.f.plan({"owner": plan or [[write("src/a.go", "package src\n"), submit(1)], [DONE]]})
        self.skew = Path(self.f.root) / "ci-clock-skew"
        self.launch(env=dict(LIMITS, CFGMS_FSM_CI_RERUN_SKEW_FILE=str(self.skew), **(env or {})))
        pr = self.wait_pr(1)
        return pr, self.f.remote_head("feature/epic-900-slice-1")

    def fail_head(self, pr, head, log=None, files=("src/a.go",), extra_checks=(), run_status="completed",
                  first_job=601, rollup="FAILURE", attempt=1, comments=()):
        """The checks of `head` fail: one test job and the gate that needs it."""
        def fn(st):
            st.setdefault("check_runs", {})[head] = [
                {"id": first_job, "name": JOB, "conclusion": "failure", "run": 7001},
                {"id": first_job + 1, "name": GATE, "conclusion": "failure", "run": 7002}] + list(extra_checks)
            st.setdefault("job_logs", {})[str(first_job)] = log if log is not None else log_of("TestSlow")
            st["runs"] = {"7001": {"attempt": attempt, "status": run_status, "conclusion": "failure"},
                          "7002": {"attempt": attempt, "status": "completed", "conclusion": "failure"}}
            st["reruns"] = []
            st.setdefault("compare", {})[head] = list(files)
            for p in st["prs"]:
                if p["number"] == pr["number"]:
                    p.update(rollup=rollup, rollupOid=head)
                    p["comments"].extend(comments)
        self.mutate(fn)

    def end_rerun(self, pr, head, ok, log=None, new_job=611, rollup=None):
        """The rerun ends: the runs have a new attempt with new jobs."""
        def fn(st):
            for r in st["runs"].values():
                r["status"], r["conclusion"] = "completed", "success" if ok else "failure"
            conclusion = "success" if ok else "failure"
            st["check_runs"][head] = [
                {"id": new_job, "name": JOB, "conclusion": conclusion, "run": 7001},
                {"id": new_job + 1, "name": GATE, "conclusion": conclusion, "run": 7002}]
            if log is not None:
                st["job_logs"][str(new_job)] = log
            for p in st["prs"]:
                if p["number"] == pr["number"]:
                    p.update(rollup=rollup or ("SUCCESS" if ok else "FAILURE"), rollupOid=head)
        self.mutate(fn)

    def reruns(self):
        return self.f.gh().get("reruns", [])

    def wait_reruns(self, n=2):
        self.wait_for("the rerun request", lambda: len(self.reruns()) >= n)

    def notes(self):
        """The ci_rerun notes of the run, in order."""
        return [r["ci_rerun"] for r in self.recs("note") if isinstance(r.get("ci_rerun"), dict)]

    def phases(self):
        return [n["phase"] for n in self.notes()]

    def wait_phase(self, phase):
        return self.wait_for(f"ci_rerun phase {phase}", lambda: phase in self.phases())

    def woke_for_checks(self):
        return [r for r in self.recs("slice_transition") if r["to"] == "NEEDS_OWNER"]

    def settle(self, secs=1.0):
        """Several landing polls (0.2 s each) pass."""
        time.sleep(secs)

    def set_pr(self, number, **fields):
        def fn(st):
            for p in st["prs"]:
                if p["number"] == number:
                    p.update(fields)
        self.mutate(fn)

    def add_comment(self, number, body, author):
        def fn(st):
            for p in st["prs"]:
                if p["number"] == number:
                    p["comments"].append({"body": body, "author": {"login": author},
                                          "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                     time.gmtime(time.time() + 2))})
        self.mutate(fn)

    def reads(self, needle):
        """How many calls of gh so far had `needle` in an argument."""
        return sum(1 for r in self.f.records("gh") if any(needle in a for a in r["argv"]))

    def held_for_polls(self, needle, polls=4):
        """Wait until the supervisor has read `needle` `polls` more times:
        that many landing polls passed (an event, not a wait of some seconds)."""
        base = self.reads(needle)
        self.wait_for(f"{polls} polls", lambda: self.reads(needle) >= base + polls)

    def clock_forward(self, secs):
        """The limits of the rerun see `secs` more seconds (ci_now)."""
        self.skew.write_text(str(secs))

    def wake_events(self):
        return [r["event"] for r in self.recs("slice_transition") if r["to"] == "NEEDS_OWNER"]


class TestRerun(CiRerunCase):
    def test_a_flaky_looking_failure_is_rerun_once_with_no_wake_and_no_round(self):
        pr, head = self.start()
        before = len(self.f.records("gh"))
        self.fail_head(pr, head)
        self.wait_reruns()
        self.assertEqual(self.reruns(), ["7001", "7002"])      # the gate's run too: its failure is a consequence
        # the old failed rollup is still shown while the new attempt runs: no wake
        self.settle()
        self.assertEqual(self.status(1)["state"], "LANDING")
        self.assertEqual(self.woke_for_checks(), [])
        self.assertFalse((self.run_dir / "context" / "slices" / "1" / "checks.log").exists())
        self.end_rerun(pr, head, ok=True)
        self.wait_phase("passed")
        self.assertEqual(self.phases(), ["requested", "passed"])
        note = self.notes()[-1]
        self.assertEqual(note["tests"], [["pkg/other", "TestSlow", JOB]])    # named, to count flakes later
        self.assertEqual((note["slice"], note["head"], note["round"]), (1, head, 1))
        self.assertEqual(note["jobs"], [JOB])
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        t = self.turns()
        self.assertEqual(len(t), 2)                              # no turn for the failure
        self.assertNotIn("checks on its pull request", "".join(x["text"] for x in t))
        self.assertEqual(self.woke_for_checks(), [])
        self.assertEqual(len(self.recs("slice_published")), 1)    # no round
        self.assertEqual(self.reruns(), ["7001", "7002"])
        # the only thing written to GitHub for it is the rerun request
        new = self.f.records("gh")[before:]
        self.assertEqual([r for r in new if r["argv"][:2] in (["pr", "comment"], ["issue", "comment"],
                                                              ["pr", "edit"], ["pr", "create"])], [])

    def test_a_rerun_that_fails_again_wakes_the_owner_with_a_note_at_the_top_of_checks_log(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.fail_head(pr, head, log=log_of("TestSlow", "TestOnce"))
        self.wait_reruns()
        self.settle()
        self.assertEqual(self.status(1)["state"], "LANDING")
        self.end_rerun(pr, head, ok=False, log=log_of("TestSlow"))
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.phases(), ["requested", "failed_again"])
        log = (self.run_dir / "context" / "slices" / "1" / "checks.log").read_text().splitlines()
        self.assertIn("ran the failed jobs of this commit again once", "\n".join(log[:6]))
        top = "\n".join(log[:10])
        self.assertIn("Failed both times: pkg/other TestSlow", top)
        self.assertIn("Failed only the first time: pkg/other TestOnce", top)
        self.assertNotIn("Failed only the second time", top)
        self.assertIn(f"=== {JOB} (job 611, failure) ===", "\n".join(log))   # the logs of the second run
        self.settle()
        self.assertEqual(self.reruns(), ["7001", "7002"])        # never a second rerun of this head
        self.assertEqual(self.status(1)["wakes_left"], 4)         # the one wake is the normal one
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_a_failure_that_is_not_a_flake_wakes_the_owner_at_once_as_before(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.fail_head(pr, head, log="pkg/other/x.go:4:2: undefined: zed\n"
                                     f"FAIL\t{MOD}/pkg/other [build failed]\n")
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.phases(), ["skipped"])
        self.assertIn("undefined", self.notes()[0]["why"])
        log = (self.run_dir / "context" / "slices" / "1" / "checks.log").read_text()
        self.assertNotIn("again once", log)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.status(1)["wakes_left"], 4)

    def test_a_failing_test_in_a_package_the_slice_changes_wakes_the_owner_at_once(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.fail_head(pr, head, files=["src/a.go", "pkg/other/x.go"])
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.reruns(), [])
        self.assertIn("slice changes that package", self.notes()[0]["why"])
        self.merge(pr)
        self.finish()

    def test_the_switch_turns_the_rerun_off(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]],
                              env={"CFGMS_FSM_CI_RERUN": "0"})
        self.fail_head(pr, head)
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.notes(), [])
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_github_refusing_the_rerun_wakes_the_owner_at_once(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]],
                              env={"FSM_FAKE_GH_FAIL": "rerun"})
        self.fail_head(pr, head)
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.phases(), ["requested", "refused"])
        self.assertIn("refused", "\n".join(
            (self.run_dir / "context" / "slices" / "1" / "checks.log").read_text().splitlines()[:6]))
        self.merge(pr)
        self.finish()


class TestTimes(CiRerunCase):
    def test_a_rerun_that_never_starts_does_not_hold_the_slice_for_ever(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.mutate(lambda st: st.update(rerun_never_starts=True))
        self.fail_head(pr, head)
        self.wait_reruns()
        self.held_for_polls("/actions/runs/7001")
        self.assertEqual(self.status(1)["state"], "LANDING")      # the old failure alone wakes no one
        self.assertEqual(self.phases(), ["requested"])
        self.clock_forward(1000)                                   # past CFGMS_FSM_CI_RERUN_START_SECS
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.phases(), ["requested", "not_started"])
        self.assertEqual(self.reruns(), ["7001", "7002"])         # and no second request
        self.assertIn("did not start", (self.run_dir / "context" / "slices" / "1" / "checks.log").read_text())
        self.merge(pr)
        self.finish()

    def test_a_run_that_is_still_in_progress_is_waited_for_before_the_rerun(self):
        slow = {"id": 650, "name": "Another job", "conclusion": None, "status": "in_progress", "run": 7001}
        pr, head = self.start()
        self.fail_head(pr, head, extra_checks=[slow], run_status="in_progress")
        self.wait_phase("waiting")
        self.settle()
        self.assertEqual(self.reruns(), [])                       # GitHub refuses a run in progress
        self.assertEqual(self.status(1)["state"], "LANDING")
        self.mutate(lambda st: (st["runs"]["7001"].update(status="completed"),
                                st["check_runs"][head].pop()))     # the run ends
        self.wait_reruns()
        self.assertEqual(self.phases()[:2], ["waiting", "requested"])
        self.end_rerun(pr, head, ok=True)
        self.wait_phase("passed")
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.turns()), 2)

    def test_a_run_that_does_not_end_in_time_ends_the_wait_and_wakes_the_owner(self):
        slow = {"id": 650, "name": "Another job", "conclusion": None, "status": "in_progress", "run": 7001}
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.fail_head(pr, head, extra_checks=[slow], run_status="in_progress")
        self.wait_phase("waiting")
        self.held_for_polls("/check-runs")
        self.assertEqual(self.status(1)["state"], "LANDING")
        self.clock_forward(1000)                                   # past CFGMS_FSM_CI_RERUN_WAIT_SECS
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.phases(), ["waiting", "skipped"])
        self.assertIn("did not end in time", self.notes()[-1]["why"])
        self.assertEqual(self.reruns(), [])
        self.merge(pr)
        self.finish()

    def test_runs_that_passed_while_the_rollup_still_fails_get_a_moment_then_the_owner_is_woken(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.fail_head(pr, head)
        self.wait_reruns()
        # every run passed; GitHub still shows a failed commit (another check of it fails)
        self.end_rerun(pr, head, ok=True, rollup="FAILURE")
        self.held_for_polls("/actions/runs/7001")
        self.assertEqual(self.status(1)["state"], "LANDING")
        self.assertEqual(self.phases(), ["requested"])
        self.clock_forward(1000)                                   # past CFGMS_FSM_CI_RERUN_SETTLE_SECS
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.phases()[-1], "passed")
        self.merge(pr)
        self.finish()

    def test_runs_that_passed_and_a_rollup_that_catches_up_wake_no_one(self):
        pr, head = self.start()
        self.fail_head(pr, head)
        self.wait_reruns()
        self.end_rerun(pr, head, ok=True, rollup="FAILURE")
        self.held_for_polls("/actions/runs/7001")
        self.assertEqual(self.status(1)["state"], "LANDING")
        self.mutate(lambda st: [p.update(rollup="SUCCESS") for p in st["prs"]])
        self.wait_phase("passed")
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.woke_for_checks(), [])


class TestOncePerHead(CiRerunCase):
    def test_a_restart_of_the_supervisor_does_not_rerun_the_head_again(self):
        pr, head = self.start()
        self.fail_head(pr, head)
        self.wait_reruns()
        self.wait_phase("requested")
        self.wait_for("the end of turn 1", lambda: self.recs("owner_turn_end"))
        self.proc.send_signal(signal.SIGTERM)
        rc, out = self.finish()
        self.assertEqual(rc, 75, out)
        run_id = self.run_dir.name
        # the old failed rollup is still shown when the supervisor comes back
        self.launch("resume", run_id, env=LIMITS)
        self.settle(1.5)
        self.assertEqual(self.reruns(), ["7001", "7002"])
        self.assertEqual(self.status(1)["state"], "LANDING")
        self.end_rerun(pr, head, ok=True)
        self.wait_phase("passed")
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.reruns(), ["7001", "7002"])
        self.assertEqual(self.phases(), ["requested", "passed"])

    def test_a_head_that_was_decided_is_not_looked_at_again_after_a_restart(self):
        # the owner has no wake left to use for it; the decision stays in state.jsonl
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [DONE]])
        self.fail_head(pr, head, log="lint: 3 issues\n")
        self.wait_phase("skipped")
        self.wait_state(1, "NEEDS_OWNER")
        self.wait_for("the end of turn 2", lambda: len(self.recs("owner_turn_end")) >= 2)
        self.proc.send_signal(signal.SIGTERM)
        rc, out = self.finish()
        self.assertEqual(rc, 75, out)
        n = len(self.f.records("gh"))
        run_id = self.run_dir.name
        self.launch("resume", run_id, env=LIMITS)
        self.settle(1.0)
        reads = [r for r in self.f.records("gh")[n:] if any("/check-runs" in a for a in r["argv"])]
        self.assertEqual(self.phases(), ["skipped"])
        self.assertEqual(len(reads), 0)
        self.merge(pr)
        self.finish()

    def test_a_new_round_has_a_new_head_with_its_own_rerun(self):
        pr, head1 = self.start(plan=[
            [write("src/a.go", "package src\n// v1\n"), submit(1)],
            [write("src/a.go", "package src\n// v2\n"), submit(1)],
            [DONE]])
        self.fail_head(pr, head1)
        self.wait_reruns()
        self.end_rerun(pr, head1, ok=False, log=log_of("TestSlow"))
        self.wait_for("round 2", lambda: len(self.recs("slice_published")) == 2)
        self.wait_state(1, "LANDING")
        head2 = self.f.remote_head("feature/epic-900-slice-1")
        self.assertNotEqual(head1, head2)
        self.assertEqual(self.phases(), ["requested", "failed_again"])
        self.fail_head(pr, head2, first_job=701)
        self.wait_reruns()
        self.assertEqual(self.reruns(), ["7001", "7002"])         # reset by fail_head: the second head's own
        self.end_rerun(pr, head2, ok=True, new_job=711)
        self.wait_for("the second head passed", lambda: self.phases()[-1:] == ["passed"])
        heads = [n["head"] for n in self.notes()]
        self.assertEqual(heads, [head1, head1, head2, head2])
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_a_head_that_fails_again_after_its_rerun_is_never_rerun_a_second_time(self):
        pr, head = self.start(plan=[[write("src/a.go", "package src\n"), submit(1)], [], [], [DONE]])
        self.fail_head(pr, head)
        self.wait_reruns()
        self.end_rerun(pr, head, ok=False, log=log_of("TestSlow"))
        self.wait_state(1, "NEEDS_OWNER")
        # a person runs the jobs: they pass and the slice goes back to LANDING ...
        self.mutate(lambda st: [p.update(rollup="SUCCESS") for p in st["prs"]])
        self.wait_state(1, "LANDING")
        # ... and they fail again, with a flake's log, on the same head
        self.fail_head(pr, head, first_job=801)
        self.wait_state(1, "NEEDS_OWNER")
        self.assertEqual(self.reruns(), [])                       # fail_head cleared the list: no new request
        self.assertEqual(self.phases(), ["requested", "failed_again"])
        self.merge(pr)
        self.finish()

    def test_a_merge_during_the_rerun_ends_the_slice_without_a_wake(self):
        pr, head = self.start()
        self.fail_head(pr, head)
        self.wait_reruns()
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.woke_for_checks(), [])
        self.assertEqual(self.reruns(), ["7001", "7002"])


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


FAIL_REVIEW = "<!-- cfgms-acceptance-review -->\n## Acceptance Review \u2014 FAIL\n\nx\n"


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
    unittest.main()
