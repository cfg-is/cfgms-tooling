#!/usr/bin/env python3
"""
Tests: po-act.sh audit-close (cfgms-tooling issue #150).

One helper closes out the epic audit of an owner run:
  po-act.sh audit-close <N> --verdict COMPLETE|INCOMPLETE [--gaps-file <path>]

It finds the epic's last owner run on this host itself (the run the audit
covers): it refuses when a run of the epic is not ended or an `epic-<N>`
lease is held, and when the last run did not end in REPORT. COMPLETE closes
the epic when it is open, sets the item to Done and posts the marker.
INCOMPLETE sets the item to Blocked, posts the block comment that names the
run and posts the marker with the gap lines of --gaps-file. The marker is
posted last, so a marker on the epic means every step before it is done.
Comments go through REST only (no GraphQL, so a spent GraphQL limit does not
stop them); a rate-limited step waits for the reset when it is near and runs
once more, else it stops with AUDIT_CLOSE_FAILED:<N>:<step>:rate_limited
(exit 75). A second call for the same run and verdict posts nothing new.

The real po-act.sh runs. `gh` is a stand-in on PATH that answers from a JSON
world file, writes new comments and issue states back into it, and logs every
call. project-queue.sh and pipeline-helper.sh are stand-ins
(CFGMS_TEST_PROJECT_QUEUE, CFGMS_TEST_PIPELINE_HELPER) that answer from the
same world. The run dirs are real (fsm/state.py RunDir) in a temp dir, read
by the real run index. No container runtime is reached (runtime-guard first
on PATH), and nothing reaches GitHub.

The stand-ins are in audit_close_lib.py. What holds a COMPLETE back because it
is still open (findings to repair, wording points, held questions) is in
test-audit-close-open-points.py.

Run: python3 scripts/tests/test-audit-close.py
"""
import json
import os
import shutil
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from audit_close_lib import (  # noqa: E402
    AuditCloseCase, BASE, BASE2, BASH, BLOCK_TEXT, FAILED, FXHEAD, GIT_ENV, GQL_RATE,
    GUARD, OWNER, RATE, REPORT, RUN, SCRIPT_DIR, marker, write_run)


class AuditClose(AuditCloseCase):
    # --- COMPLETE -----------------------------------------------------------

    def test_complete_on_a_closed_epic(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_SET:7:Done",
            "AUDIT_EPIC_ALREADY_CLOSED:7",
            "AUDIT_BASE:7:%s" % FXHEAD,
            "AUDIT_MARKER_POSTED:7:COMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN,
        ])
        self.assertEqual(self.comments(), [marker("COMPLETE")])
        self.assertEqual(self.read_world()["status"], {"PVTI_item7": "Done"})
        self.assertEqual(self.pq, [["update-field", "PVTI_item7", "status", "Done"]])
        self.assertEqual(self.ph, [["lease-status", "epic-7"]])
        self.assert_no_graphql_gh()

    def test_complete_closes_an_open_epic_first(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[:2], ["AUDIT_STATUS_SET:7:Done", "AUDIT_EPIC_CLOSED:7"])
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        issue = self.read_world()["issues"]["7"]
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "completed"))
        self.assertEqual(self.comments(), [marker("COMPLETE")])

    def test_the_last_run_is_the_one_audited(self):
        write_run(self.runs, "epic-7-20261201T000000Z-000001", 7, FAILED, age=50000)
        write_run(self.runs, RUN, 7, REPORT, age=10000)
        write_run(self.runs, "epic-8-20261208T000000Z-000002", 8, REPORT, age=100)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.comments(), [marker("COMPLETE")])

    # --- INCOMPLETE ---------------------------------------------------------

    def test_incomplete_with_a_gaps_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_SET:7:Blocked",
            "AUDIT_BLOCK_POSTED:7",
            "AUDIT_MARKER_POSTED:7:INCOMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN,
        ])
        block, mark = self.comments()
        self.assertTrue(block.startswith("## Pipeline blocked — "), block)
        self.assertIn(BLOCK_TEXT, block)
        self.assertTrue(block.rstrip().endswith("_Escalated to founder by PO cycle._"), block)
        self.assertEqual(mark, marker("INCOMPLETE") + "\n"
                         "The CLI verb `cfg x` is missing.\nThe web page lacks the filter.\n")
        self.assertEqual(self.read_world()["status"], {"PVTI_item7": "Blocked"})
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")
        self.assert_no_graphql_gh()

    def test_incomplete_refuses_a_missing_gaps_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file",
                   str(self.root / "scratch" / "nope.md"), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:gaps_file_missing"])
        self.assertEqual((self.gh, self.pq), ([], []))

    def test_incomplete_refuses_no_gaps_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:incomplete_needs_gaps_file"])
        self.assertEqual(self.gh, [])

    def test_incomplete_refuses_an_empty_gaps_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(" \n\n\t\n"), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:gaps_file_empty"])
        self.assertEqual(self.gh, [])

    def test_incomplete_refuses_a_marker_in_the_gaps(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file",
                   self.gaps("gap\n" + marker("COMPLETE", "epic-7-x") + "\n"), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:gaps_file_has_marker"])
        self.assertEqual(self.gh, [])

    def test_incomplete_refuses_a_closed_epic(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:epic_closed"])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.pq, [])

    # --- the run ------------------------------------------------------------

    def test_refuses_a_live_run(self):
        write_run(self.runs, "epic-7-20261201T000000Z-000001", 7, REPORT, age=50000)
        write_run(self.runs, RUN, 7, OWNER, done=False, age=5)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:run_live:%s:starting" % RUN])
        self.assertEqual((self.gh, self.pq), ([], []))

    def test_refuses_a_crashed_run(self):
        write_run(self.runs, RUN, 7, OWNER, done=False, age=10000)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:run_live:%s:crashed" % RUN])

    def test_refuses_a_held_lease(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(leases={"epic-7": "HELD:epic-7:host-b:exp=99999999999:expired=false"})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:run_live:lease:host-b"])
        self.assertEqual((self.gh, self.pq), ([], []))

    def test_an_expired_lease_does_not_hold(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}},
                   leases={"epic-7": "HELD:epic-7:host-b:exp=1:expired=true"})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_refuses_when_no_run_ended(self):
        self.world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:no_ended_run"])
        self.assertEqual(self.gh, [])

    def test_refuses_when_the_last_run_did_not_report(self):
        write_run(self.runs, "epic-7-20261201T000000Z-000001", 7, REPORT, age=50000)
        write_run(self.runs, RUN, 7, FAILED, age=10000)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:last_run_not_report:%s:FAILED" % RUN])
        self.assertEqual(self.gh, [])

    # --- a second call ------------------------------------------------------

    def test_a_repeat_call_posts_nothing_new(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        first = self.comments()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.comments(), first)
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.pq, [])
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_KEPT:7:marker_exists",
            "AUDIT_BLOCK_EXISTS:7",
            "AUDIT_MARKER_EXISTS:7:INCOMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN,
        ])

    def test_a_repeat_complete_call_posts_nothing_new(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.comments(), [marker("COMPLETE")])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_KEPT:7:marker_exists",
            "AUDIT_EPIC_ALREADY_CLOSED:7",
            "AUDIT_BASE:7:%s" % FXHEAD,
            "AUDIT_MARKER_EXISTS:7:COMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN,
        ])

    def test_a_marker_with_the_other_verdict_refuses(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(comments={"7": [{"author_association": "OWNER", "body": marker("INCOMPLETE", base=FXHEAD)}]})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:audited_as:INCOMPLETE"])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.pq, [])

    def test_an_untrusted_marker_does_not_count(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}},
                   comments={"7": [{"author_association": "NONE", "body": marker("COMPLETE")},
                                   {"author_association": "NONE", "body": marker("INCOMPLETE")}]})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.posts()), 1)

    def test_a_marker_of_a_longer_run_id_does_not_count(self):
        """The run id compares whole, as the preflight does."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}},
                   comments={"7": [{"author_association": "OWNER", "body": marker("COMPLETE", RUN + "x")}]})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_markers_on_a_second_page_are_read(self):
        write_run(self.runs, RUN, 7, REPORT)
        filler = [{"author_association": "NONE", "body": "c%d" % k} for k in range(100)]
        self.world(issues={"7": {"state": "closed"}},
                   comments={"7": filler + [{"author_association": "MEMBER", "body": marker("COMPLETE")}]})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN)
        self.assertEqual(self.posts(), [])

    # --- rate limits --------------------------------------------------------

    def test_comments_go_through_rest_while_graphql_is_spent(self):
        """GraphQL is spent: the status write (the one GraphQL step) waits for
        the reset, which is due, and runs once more; every comment is REST."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world(pq_fail={"err": GQL_RATE, "times": 1}, reset=int(time.time()) - 5,
                   fail=[{"match": "graphql", "err": GQL_RATE, "times": -1},
                         {"match": "issue comment", "err": GQL_RATE, "times": -1}])
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.comments()), 2)
        self.assertEqual(len(self.pq), 2)
        self.assert_no_graphql_gh()
        self.assertTrue(any(c["argv"][:2] == ["api", "rate_limit"] for c in self.gh))

    def test_a_far_reset_stops_and_a_rerun_finishes(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(pq_fail={"err": GQL_RATE, "times": -1}, reset=int(time.time()) + 3600)
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=75)
        self.assertEqual(self.lines[-1][:len("AUDIT_CLOSE_FAILED:7:status:rate_limited")],
                         "AUDIT_CLOSE_FAILED:7:status:rate_limited")
        self.assertEqual(self.comments(), [])
        w = self.read_world()
        w.pop("pq_fail")
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.comments()), 2)

    def test_a_rate_limited_rest_post_stops_before_the_marker(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(reset=int(time.time()) + 3600,
                   fail=[{"match": "POST", "err": RATE, "times": 1}])
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=75)
        self.assertTrue(self.lines[-1].startswith("AUDIT_CLOSE_FAILED:7:block_comment:rate_limited"),
                        self.lines)
        self.assertEqual(self.comments(), [])
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.comments()), 2)

    def test_another_status_failure_names_the_step(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}},
                   pq_fail={"err": "Could not resolve to a node", "times": -1})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=1)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSE_FAILED:7:status:error")
        self.assertEqual(self.comments(), [])

    def test_a_comment_read_failure_names_the_step(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(fail=[{"match": "comments?", "err": "gh: Server Error (HTTP 502)", "times": -1}])
        self.audit("7", "--verdict", "COMPLETE", expect_rc=1)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_FAILED:7:comments_read:error"])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.pq, [])

    # --- usage and gates ----------------------------------------------------

    def test_usage_errors(self):
        self.world()
        for args, line in (((), "AUDIT_CLOSE_REFUSED:usage"),
                           (("x7", "--verdict", "COMPLETE"), "AUDIT_CLOSE_REFUSED:usage"),
                           (("7",), "AUDIT_CLOSE_REFUSED:7:verdict_required"),
                           (("7", "--verdict", "complete"), "AUDIT_CLOSE_REFUSED:7:verdict_required"),
                           (("7", "--verdict"), "AUDIT_CLOSE_REFUSED:usage"),
                           (("7", "--verdict", "COMPLETE", "--other"), "AUDIT_CLOSE_REFUSED:usage")):
            self.audit(*args, expect_rc=2)
            self.assertEqual(self.lines, [line], args)
            self.assertEqual(self.gh, [])

    def test_refused_in_an_autonomous_session(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3, env_extra={"CFGMS_AUTONOMOUS": "true"})
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:autonomous"])
        self.assertEqual(self.gh, [])

    def test_does_not_reopen_a_closed_cycle(self):
        """orc.md made each po-act.sh call after cycle-end need a second
        cycle-end: a step within 30 minutes reopens the closed cycle.
        audit-close records into an open cycle only, so the audit needs no
        cycle-end of its own."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.po_act("cycle-start", "orc")
        cycle_id = self.lines[0].split(":", 1)[1]
        self.po_act("cycle-end")
        self.audit("7", "--verdict", "COMPLETE")
        manifest = json.loads((self.cycles / (cycle_id + ".json")).read_text())
        self.assertIsNotNone(manifest["end"])
        self.assertFalse(manifest.get("reopened"))
        self.assertEqual([s["subcommand"] for s in manifest["steps"]], [])

    def test_records_a_step_in_an_open_cycle(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.po_act("cycle-start", "orc")
        cycle_id = self.lines[0].split(":", 1)[1]
        self.audit("7", "--verdict", "COMPLETE")
        self.audit("7", "--verdict", "COMPLETE")
        manifest = json.loads((self.cycles / (cycle_id + ".json")).read_text())
        steps = [(s["subcommand"], s["outcome"]) for s in manifest["steps"]]
        self.assertEqual(steps, [("audit-close", "work"), ("audit-close", "no-op")])

    # --- review round 1 (PR #152) ---------------------------------------------

    def test_complete_status_failure_leaves_the_epic_open(self):
        """epics_audit_due lists open epics only: the epic is closed after
        the status write, so a failed write leaves it listed for a rerun."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world(pq_fail={"err": GQL_RATE, "times": -1}, reset=int(time.time()) + 3600)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=75)
        self.assertTrue(self.lines[-1].startswith("AUDIT_CLOSE_FAILED:7:status:rate_limited"), self.lines)
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")
        self.assertEqual(self.comments(), [])
        w = self.read_world()
        w.pop("pq_fail")
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines, ["AUDIT_STATUS_SET:7:Done", "AUDIT_EPIC_CLOSED:7",
                                      "AUDIT_BASE:7:%s" % FXHEAD,
                                      "AUDIT_MARKER_POSTED:7:COMPLETE:run=%s" % RUN,
                                      "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN])
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed")

    def test_a_replay_does_not_write_over_a_later_status(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        w = self.read_world()
        w["status"]["PVTI_item7"] = "Ready"     # the founder decided
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.read_world()["status"], {"PVTI_item7": "Ready"})
        self.assertEqual(self.pq, [])

    def test_the_reset_of_the_spent_limit_counts(self):
        """core is not spent and resets far away; graphql is spent and its
        reset is due: the step waits for graphql only and runs again."""
        write_run(self.runs, RUN, 7, REPORT)
        now = int(time.time())
        self.world(issues={"7": {"state": "closed"}}, pq_fail={"err": GQL_RATE, "times": 1},
                   rate={"core": {"remaining": 4000, "reset": now + 3600},
                         "graphql": {"remaining": 0, "reset": now - 5}})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.pq), 2)

    def test_a_far_reset_of_the_spent_limit_is_reported(self):
        write_run(self.runs, RUN, 7, REPORT)
        now = int(time.time())
        far = now + 1800
        self.world(issues={"7": {"state": "closed"}}, pq_fail={"err": GQL_RATE, "times": -1},
                   rate={"core": {"remaining": 4000, "reset": now + 3500},
                         "graphql": {"remaining": 0, "reset": far}})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=75)
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(far))
        self.assertEqual(self.lines[-1], "AUDIT_CLOSE_FAILED:7:status:rate_limited reset=%s" % when)

    def test_a_secondary_limit_backs_off(self):
        """No limit is spent: a secondary limit. The wait is the retry-after
        of the error, else 60 s; a wait over the maximum stops."""
        write_run(self.runs, RUN, 7, REPORT)
        now = int(time.time())
        rate = {"core": {"remaining": 4000, "reset": now + 3600},
                "graphql": {"remaining": 4000, "reset": now + 3600}}
        self.world(issues={"7": {"state": "closed"}}, rate=rate,
                   pq_fail={"err": "You have exceeded a secondary rate limit. retry-after: 0", "times": 1})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.world(issues={"7": {"state": "closed"}}, rate=rate,
                   pq_fail={"err": "You have exceeded a secondary rate limit.", "times": 1})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=75,
                   env_extra={"CFGMS_AUDIT_CLOSE_MAX_WAIT_SECS": "30"})
        self.assertTrue(self.lines[-1].startswith("AUDIT_CLOSE_FAILED:7:status:rate_limited reset="),
                        self.lines)
        self.assertNotIn("unknown", self.lines[-1])

    def test_an_unreadable_lease_answer_stops(self):
        write_run(self.runs, RUN, 7, REPORT)
        for answer in ("", "ERROR: boom", "HELD:epic-7:host-b", "FREE:epic-8",
                       "HELD:epic-7:host-b:exp=1:expired=maybe"):
            self.world(leases={"epic-7": answer})
            self.audit("7", "--verdict", "COMPLETE", expect_rc=1)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_FAILED:7:lease:error"], answer)
            self.assertEqual((self.gh, self.pq), ([], []))

    def test_a_later_run_that_never_passed_its_gates_is_not_picked(self):
        write_run(self.runs, RUN, 7, REPORT, age=10000)
        write_run(self.runs, "epic-7-20261208T000000Z-000009", 7,
                  [("PREPARE", "refused", "REFUSED", "deps_open")], age=100)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_expect_run(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", "epic-7-other", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:run_mismatch:%s" % RUN])
        self.assertEqual((self.gh, self.pq), ([], []))
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", "bad id", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:usage"])
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", RUN)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_gaps_file_checks(self):
        self.refused_gaps(self.gaps_bytes(b"x" * (16 * 1024 + 1)), "gaps_file_too_large")
        self.refused_gaps(self.gaps_bytes(b"gap \xff\xfe\n"), "gaps_file_not_utf8")
        self.refused_gaps(self.gaps_bytes(b"gap\x00\n"), "gaps_file_control_chars")
        self.refused_gaps(self.gaps_bytes(b"gap\x1b[31m red\n"), "gaps_file_control_chars")
        token = "ghp_" + "A1b2C3d4" * 5
        self.refused_gaps(self.gaps("The token %s leaked.\n" % token), "gaps_file_secret:github-token")
        self.refused_gaps(self.gaps("-----BEGIN RSA PRIVATE KEY-----\n"), "gaps_file_secret:private-key")
        link = self.root / "scratch" / "link.md"
        os.symlink(self.gaps(), link)
        self.refused_gaps(str(link), "gaps_file_not_regular")

    def test_a_fifo_gaps_path_does_not_hang(self):
        fifo = self.root / "scratch" / "fifo.md"
        os.mkfifo(fifo)
        self.refused_gaps(str(fifo), "gaps_file_not_regular")

    def test_tabs_in_gaps_are_kept(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps("a\tgap\n"))
        self.assertEqual(self.comments()[-1], marker("INCOMPLETE") + "\na\tgap\n")

    def test_secret_check_covers_every_rule(self):
        """The gap check is pipeline-helper.sh's own grep loop. Each rule of
        the array, as bash expands it, must fire on a sample of its shape, so
        a rule the check dropped would fail here."""
        r = subprocess.run(["bash", os.path.join(SCRIPT_DIR, "..", "pipeline-helper.sh"),
                            "_test-secret-rules"], capture_output=True, text=True, env=self.env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        names = [line.split("|", 1)[0] for line in r.stdout.splitlines() if line]
        samples = {
            "private-key": "-----BEGIN OPENSSH PRIVATE KEY-----",
            "github-token": "ghp_" + "a1B2" * 9,
            "github-fine-grained-pat": "github_pat_" + "a1B2_" * 5,
            "aws-access-key-id": "AKIA" + "ABCD1234EFGH5678",
            "slack-token": "xoxb-" + "1234567890ab",
            "anthropic-api-key": "sk-ant-" + "abcdefghij12",
            "openai-project-key": "sk-proj-" + "abcdefghij" * 2,
            "google-api-key": "AIza" + "a" * 35,
            "gitlab-pat": "glpat-" + "abcdefghij" * 2,
            "stripe-live-key": "sk_live_" + "abcdefghij" * 2,
            "npm-token": "npm_" + "a" * 36,
            "jwt": "eyJ" + "a" * 20 + "." + "b" * 20 + ".c",
        }
        self.assertEqual(sorted(names), sorted(samples), "a new rule needs a sample here")
        for name in names:
            self.assertEqual(self.secret_check("gap %s here\n" % samples[name]), (1, "SECRET_RULE:" + name), name)
        self.assertEqual(self.secret_check("a plain gap line\n"), (0, "SECRET_CLEAN"))

    def test_a_failing_grep_refuses(self):
        """grep fails (exit 2) inside secret-check: not a clean answer, so
        the gap text with a token shape is refused, never posted."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        bad = self.root / "badgrep"
        bad.mkdir()
        (bad / "grep").write_text("#!/bin/sh\nexit 2\n")
        (bad / "grep").chmod(0o755)
        path = os.pathsep.join([str(bad), str(self.root / "bin"), GUARD, os.environ["PATH"]])
        env = self.env({"PATH": path})
        r = subprocess.run([BASH, os.path.join(SCRIPT_DIR, "..", "pipeline-helper.sh"), "secret-check"],
                           input="ghp_" + "a1B2" * 9 + "\n", capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual((r.returncode, r.stdout.strip()), (2, "SECRET_CHECK_FAILED:grep"))
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file",
                   self.gaps("token ghp_" + "a1B2" * 9 + "\n"), expect_rc=3, env_extra={"PATH": path})
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:gaps_secret_check_failed"])
        self.assertEqual((self.gh, self.pq), ([], []))

    def test_a_check_that_does_not_run_refuses(self):
        """No bash for the check: the gap text is not known clean."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        broken = self.root / "nobash"
        broken.mkdir()
        (broken / "bash").write_text("#!/bin/sh\nexit 127\n")
        (broken / "bash").chmod(0o755)
        # po-act.sh itself runs under the real bash; only the PATH bash of
        # audit_close.py's subprocesses is the broken one
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=3,
                   env_extra={"PATH": os.pathsep.join([str(broken), str(self.root / "bin"), GUARD,
                                                       os.environ["PATH"]])})
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:gaps_secret_check_failed"])
        self.assertEqual((self.gh, self.pq), ([], []))

    def test_a_complete_replay_keeps_a_reopened_epic_open(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE")
        w = self.read_world()
        w["issues"]["7"]["state"] = "open"      # the founder reopened it
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "open")
        self.assertEqual([c for c in self.gh if c["argv"][:3] == ["api", "-X", "PATCH"]], [])
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_KEPT:7:marker_exists",
            "AUDIT_EPIC_KEPT:7:marker_exists",
            "AUDIT_BASE:7:%s" % FXHEAD,
            "AUDIT_MARKER_EXISTS:7:COMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN,
        ])

    # --- scope and base (canon 2026-12-20-pipeline-speed-plan item 2) ---------

    def test_incomplete_in_scope_goes_to_a_fix_run_not_the_founder(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(),
                   "--scope", "in", "--base", BASE)
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_SET:7:Blocked",
            "AUDIT_BLOCK_POSTED:7",
            "AUDIT_BASE:7:%s" % BASE,
            "AUDIT_MARKER_POSTED:7:INCOMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN,
        ])
        block, mark = self.comments()
        self.assertIn("Epic audit of owner run %s: INCOMPLETE. Every gap is inside the "
                      "epic's scope: orc starts a fix run." % RUN, block)
        self.assertNotIn("until the founder decides", block)
        self.assertNotIn("Escalated to founder", block)
        self.assertTrue(mark.startswith(
            "<!-- cfgms-owner-epic-audit run=%s verdict=INCOMPLETE scope=in base=%s mode=full -->\n" % (RUN, BASE)),
            mark)
        # a repeat call finds its own block comment and marker
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(),
                   "--scope", "in", "--base", BASE)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(self.posts(), [])

    def test_incomplete_out_of_scope_keeps_the_founder_gate(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "out")
        block, mark = self.comments()
        self.assertIn(BLOCK_TEXT, block)
        self.assertTrue(mark.startswith(
            "<!-- cfgms-owner-epic-audit run=%s verdict=INCOMPLETE scope=out mode=full -->\n" % RUN), mark)

    def test_complete_records_the_base(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE", "--base", FXHEAD)
        self.assertEqual(self.comments(), [
            "<!-- cfgms-owner-epic-audit run=%s verdict=COMPLETE base=%s mode=full -->" % (RUN, FXHEAD)])

    def test_mode_is_written_into_the_marker(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.context_record(RUN, "incremental")
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--base", BASE,
                   "--mode", "incremental")
        self.assertTrue(self.comments()[-1].startswith(
            "<!-- cfgms-owner-epic-audit run=%s verdict=INCOMPLETE base=%s mode=incremental -->\n" % (RUN, BASE)))

    # --- a repeat audit never closes; the recorder fills base and mode ----------

    def test_the_marker_takes_base_and_mode_from_the_record(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.context_record(RUN, "incremental", base=BASE2)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "in")
        self.assertEqual(self.lines[-3:], ["AUDIT_BASE:7:%s" % BASE2,
                                           "AUDIT_MARKER_POSTED:7:INCOMPLETE:run=%s" % RUN,
                                           "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN])
        self.assertTrue(self.comments()[-1].startswith(
            "<!-- cfgms-owner-epic-audit run=%s verdict=INCOMPLETE scope=in base=%s mode=incremental -->\n"
            % (RUN, BASE2)))
        self.context_record(RUN, "incremental", base=BASE2)
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--base", BASE,
                   expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:base_mismatch:%s" % BASE2])

    def test_a_repeat_audit_cannot_close_and_leaves_a_note(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.context_record(RUN, "incremental", base=FXHEAD)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--mode", "incremental", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_full_audit"])
        self.assertEqual((self.posts(), self.pq), ([], []))
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")
        self.assertTrue(self.hint().is_file())

    def test_a_full_or_light_audit_may_close_and_clears_the_note(self):
        for mode in ("full", "light"):
            write_run(self.runs, RUN, 7, REPORT)
            self.context_record(RUN, mode, base=FXHEAD)
            self.hint().write_text("{}")
            self.world()
            self.audit("7", "--verdict", "COMPLETE", "--mode", mode)
            self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed", mode)
            self.assertEqual(self.comments(), [
                "<!-- cfgms-owner-epic-audit run=%s verdict=COMPLETE base=%s mode=%s -->" % (RUN, FXHEAD, mode)])
            self.assertFalse(self.hint().exists(), mode)
            shutil.rmtree(self.runs)
            self.runs.mkdir()
            self.own_record = False

    def test_an_incomplete_full_audit_also_clears_the_note(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.context_record(RUN, "full", base=BASE)
        self.hint().write_text("{}")
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertFalse(self.hint().exists())

    def test_a_complete_needs_the_base_the_audit_used_and_it_may_be_newer_than_the_record(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        newer = self.fx_commit("docs/b.md", "b\n")
        # no --base: refused, nothing written
        self.context_record(RUN, "full", base=FXHEAD)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_base"])
        self.assertEqual((self.posts(), self.pq), ([], []))
        # a second audit-context moved the record up past the audit's base: refused
        self.context_record(RUN, "full", base=newer)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", "--base", FXHEAD, expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:base_mismatch:%s" % newer])
        self.assertEqual(self.posts(), [])
        # the audit used a newer base than the record: the audit's base is the one recorded
        self.context_record(RUN, "full", base=FXHEAD)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", "--base", newer, record=False)
        self.assertIn("verdict=COMPLETE base=%s" % newer, self.comments()[-1])

    def test_replaying_an_incomplete_after_its_record_was_used_up_is_already_done(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.context_record(RUN, "incremental", base=FXHEAD)
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--mode", "incremental")
        self.assertFalse((self.root / "cache" / "audit-context" / "epic-7.json").exists())
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--mode", "incremental")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.read_world()["comments"]["7"]), 2)

    def test_a_close_with_no_files_in_scope_says_that_the_head_was_not_checked(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE")
        self.assertNotIn("AUDIT_HEAD_UNCHECKED:7:no_files_in_scope", self.lines)  # nothing landed since
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, RUN, 7, REPORT)
        self.own_record = False
        self.fx_commit("docs/other.md", "x\n")
        self.world()
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[0], "AUDIT_HEAD_UNCHECKED:7:no_files_in_scope")
        # an epic with a Files In Scope section is checked: no such line
        self.own_record = False
        self.world(issues={"7": {"state": "OPEN", "body": self.SCOPE_BODY}})
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, RUN, 7, REPORT)
        self.audit("7", "--verdict", "COMPLETE")
        self.assertNotIn("AUDIT_HEAD_UNCHECKED:7:no_files_in_scope", self.lines)

    def test_an_audit_with_no_record_keeps_the_note(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.hint().parent.mkdir(parents=True, exist_ok=True)
        self.hint().write_text("{}")
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertTrue(self.hint().exists())

    def test_the_mode_light_needs_a_record_that_says_light(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.context_record(RUN, "full", base=FXHEAD)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "light", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:mode_mismatch:full"])

    # --- a COMPLETE needs the record of exactly its audit -------------------------------

    def test_a_complete_needs_the_fresh_record_of_exactly_its_audit(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.refused_complete("complete_needs_context:no_record")
        self.context_record("epic-7-20261201T000000Z-000001", "full", base=FXHEAD)
        self.refused_complete("complete_needs_context:other_run")
        self.context_record(RUN, "full", base=FXHEAD, age=25 * 3600)
        self.refused_complete("complete_needs_context:stale")
        # a manual audit needs the record made for that manual id
        self.context_record(RUN, "full", base=FXHEAD)
        self.refused_complete("complete_needs_context:other_run", "--expect-run", self.MANUAL)
        self.context_record(self.MANUAL, "full", base=FXHEAD)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", "--base", FXHEAD, "--expect-run", self.MANUAL, record=False)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % self.MANUAL)

    def test_a_complete_needs_the_mode_of_the_workflow(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.context_record(RUN, "full", base=FXHEAD)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=2, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_mode"])

    def test_a_record_serves_one_close_out(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        record = self.root / "cache" / "audit-context" / "epic-7.json"
        self.audit("7", "--verdict", "COMPLETE")
        self.assertFalse(record.exists())
        # a replay of the recorded COMPLETE needs no record
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", record=False)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN)
        # an INCOMPLETE uses its record up as well
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, "epic-7-20261209T000000Z-000002", 7, REPORT)
        self.world()
        self.context_record("epic-7-20261209T000000Z-000002", "full", base=FXHEAD)
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertFalse(record.exists())

    def test_a_complete_needs_a_known_base_and_an_incomplete_may_lack_one(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.context_record(RUN, "full", base=None)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_base"])
        self.assertEqual(self.posts(), [])
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertNotIn("base=", self.comments()[-1].splitlines()[0])

    def test_a_close_survives_unrelated_commits_but_not_a_change_in_the_scope(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "OPEN", "body": self.SCOPE_BODY}})
        self.fx_commit("docs/other.md", "unrelated\n")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed")
        self.world(issues={"7": {"state": "OPEN", "body": self.SCOPE_BODY}})
        self.own_record = False
        self.fx_commit("features/y/z.go", "package y\n")
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "OPEN", "body": self.SCOPE_BODY}})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_head_moved"])
        self.assertEqual((self.posts(), self.pq), ([], []))

    def test_a_close_with_no_files_in_scope_or_an_unknown_head(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.fx_commit("features/y/z.go", "package y\n")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed")
        self.world()
        self.own_record = False
        self.context_record(RUN, "full", base="f" * 40)
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, RUN, 7, REPORT)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", "--base", "f" * 40, expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_head_unknown"])

    # --- a later audit of the same run ----------------------------------------------------

    def test_a_descendant_head_replaces_an_incomplete_the_same_or_another_does_not(self):
        newer = self.fx_commit("docs/b.md", "b\n")
        self.reaudit([self.old("INCOMPLETE", FXHEAD)], newer, "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed")
        old = self.old("INCOMPLETE", newer)
        env = dict(os.environ, HOME=str(self.root / "home"), **GIT_ENV)
        subprocess.run(["git", "-C", str(self.fx), "checkout", "-q", "-b", "side", FXHEAD], check=True, capture_output=True, env=env)
        side = self.fx_commit("x.md", "side\n", push=False)
        subprocess.run(["git", "-C", str(self.fx), "checkout", "-q", "main"], check=True, capture_output=True, env=env)
        for name, base in (("same", newer), ("older", FXHEAD), ("not a descendant", side), ("none", None)):
            self.reaudit([old], base, "COMPLETE", expect_rc=3)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:audited_as:INCOMPLETE"], name)
            self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN", name)

    def test_a_complete_is_never_replaced_by_an_incomplete(self):
        newer = self.fx_commit("docs/b.md", "b\n")
        self.reaudit([self.old("COMPLETE", FXHEAD)], newer, "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:audited_as:COMPLETE"])
        self.assertEqual(len(self.read_world()["comments"]["7"]), 1)

    def test_an_incomplete_at_a_newer_head_is_a_new_marker_and_a_repeat_is_not(self):
        newer = self.fx_commit("docs/b.md", "b\n")
        self.reaudit([self.old("INCOMPLETE", FXHEAD)], newer, "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "in",
                     mode="incremental")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.read_world()["comments"]["7"]), 3)
        self.context_record(RUN, "incremental", base=newer)
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "in", "--mode", "incremental")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN)

    # --- the closeout comment ------------------------------------------------------

    def test_the_closeout_comment_is_posted_before_the_close(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--closeout-file", self.closeout("All criteria met: a.go:3.\n"))
        self.assertEqual(self.lines[:3], ["AUDIT_STATUS_SET:7:Done", "AUDIT_CLOSEOUT_POSTED:7", "AUDIT_EPIC_CLOSED:7"])
        self.assertEqual(self.comments(), ["All criteria met: a.go:3.\n", marker("COMPLETE")])
        patch = [i for i, c in enumerate(self.gh) if c["argv"][1:3] == ["-X", "PATCH"]]
        first_post = [i for i, c in enumerate(self.gh) if c["argv"][1:3] == ["-X", "POST"]][0]
        self.assertLess(first_post, patch[0])

    def test_the_closeout_comment_is_checked_and_complete_only(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        token = "ghp_" + "A1b2C3d4" * 5
        self.audit("7", "--verdict", "COMPLETE", "--closeout-file", self.closeout("leak %s\n" % token),
                   expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:closeout_file_secret:github-token"])
        self.audit("7", "--verdict", "COMPLETE", "--closeout-file", self.closeout("<!-- cfgms-owner-epic-audit run=x -->\n"),
                   expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:closeout_file_has_marker"])
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(),
                   "--closeout-file", self.closeout("x\n"), expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:incomplete_takes_no_closeout_file"])
        self.assertEqual(self.posts(), [])

    # --- an audit that the founder asked for --------------------------------------

    def test_a_manual_run_id_audits_an_epic_with_no_ended_run(self):
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", self.MANUAL)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % self.MANUAL)
        self.assertEqual(self.comments(), [
            "<!-- cfgms-owner-epic-audit run=%s verdict=COMPLETE base=%s mode=full -->" % (self.MANUAL, FXHEAD)])
        self.assertEqual(self.pq, [["add-issue", "7"], ["update-field", "PVTI_added7", "status", "Done"]])

    def test_a_manual_run_id_audits_a_failed_run_and_uses_its_item(self):
        write_run(self.runs, RUN, 7, FAILED)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--expect-run", self.MANUAL)
        self.assertEqual(self.pq, [["update-field", "PVTI_item7", "status", "Blocked"]])
        self.assertIn("run=%s verdict=INCOMPLETE" % self.MANUAL, self.comments()[-1])

    def test_a_manual_run_id_still_refuses_a_live_run_and_a_bad_form(self):
        write_run(self.runs, RUN, 7, OWNER, done=False, age=5)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", self.MANUAL, expect_rc=3)
        self.assertTrue(self.lines[0].startswith("AUDIT_CLOSE_REFUSED:7:run_live:"), self.lines)
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", "manual-today", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:no_ended_run"])
        self.assertEqual(self.posts(), [])

    def test_mode_comes_from_the_context_record(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        # no record: full; a declared incremental mode is refused
        self.audit("7", "--verdict", "COMPLETE", "--mode", "incremental", expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_context:no_record"])
        # a record for another run: none for this audit
        self.context_record("epic-7-20261201T000000Z-000001", "incremental")
        self.audit("7", "--verdict", "COMPLETE", "--mode", "incremental", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_context:other_run"])
        # the run's record says incremental: full is refused
        self.context_record(RUN, "incremental")
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:mode_mismatch:incremental"])
        self.assertEqual(self.comments(), [])
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertIn("verdict=INCOMPLETE mode=incremental -->", self.comments()[-1])

    def test_another_scope_for_the_same_run_posts_a_newer_marker(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "out")
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "in",
                   "--base", BASE)
        self.assertEqual(self.lines[-2:], ["AUDIT_MARKER_POSTED:7:INCOMPLETE:run=%s" % RUN,
                                           "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN])
        bodies = self.comments()
        self.assertEqual(len(bodies), 4)
        self.assertIn("scope=in", bodies[-1].splitlines()[0])
        # the same call again: the newest marker matches, nothing new
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "in",
                   "--base", BASE)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN)

    def test_scope_and_base_usage(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--scope", "in", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_takes_no_scope"])
        for args in (("--scope", "maybe"), ("--base", "abc"), ("--base", BASE.upper()), ("--mode", "partial"),
                     ("--base", BASE + "0"), ("--scope",)):
            self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), *args,
                       expect_rc=2)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:usage"], args)
        self.assertEqual(self.gh, [])


if __name__ == "__main__":
    unittest.main()
