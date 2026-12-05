#!/usr/bin/env python3
"""
Tests: the LANDING watcher (scripts/fsm/landing.py, GhCLI.pr_signals).

  * `signal` gives checks_failed, review_findings or queue_kicked only for the
    commit the supervisor pushed, only for something newer than that push, and
    only from an account that may write to the repository;
  * a removal from the merge queue with reason "merged" is not a kick;
  * `pr_signals` turns the GraphQL answer into the view `signal` reads, and a
    broken answer into None.

Run: python3 .claude/tooling/scripts/tests/test-fsm-landing.py
"""
import json
import os
import stat
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fsm_testlib  # noqa: E402,F401  (puts scripts/fsm on sys.path)

import adapters  # noqa: E402
import landing as L  # noqa: E402

HEAD = "a" * 40
PUSHED = "2026-11-18T12:00:00Z"
BEFORE, AFTER = "2026-11-18T11:59:59Z", "2026-11-18T12:30:00Z"
FAIL = "<!-- cfgms-acceptance-review -->\n## Acceptance Review — FAIL\n\n### Findings\n| 1 | high |\n"
PASS = "<!-- cfgms-acceptance-review -->\n## Acceptance Review — PASS\n"


def view(**over):
    v = {"state": "OPEN", "head": HEAD, "rollup": "PENDING", "in_queue": False, "removed_at": "",
         "removed_reason": "", "mergeable": "MERGEABLE", "comments": []}
    v.update(over)
    return v


def comment(body, when=AFTER, author="reviewer"):
    return {"author": author, "created_at": when, "body": body}


def sig(v, head=HEAD, since=PUSHED, trusted=lambda login: login == "reviewer"):
    return L.signal(v, head=head, since=since, trusted=trusted)


class TestSignal(unittest.TestCase):
    def test_quiet_pull_request(self):
        for v in (view(), view(rollup="SUCCESS"), view(rollup="EXPECTED"), view(rollup=""),
                  view(in_queue=True), view(comments=[comment(PASS)]),
                  view(comments=[comment("looks good")])):
            self.assertEqual(sig(v), "", v)

    def test_conflicting(self):
        self.assertEqual(sig(view(mergeable="CONFLICTING")), L.CONFLICTING)
        self.assertEqual(sig(view(mergeable="CONFLICTING", rollup="FAILURE")), L.CONFLICTING)
        for other in ("MERGEABLE", "UNKNOWN", ""):
            self.assertEqual(sig(view(mergeable=other)), "")

    def test_a_conflict_is_gone_only_when_github_says_mergeable(self):
        self.assertTrue(L.gone(view(mergeable="MERGEABLE"), L.CONFLICTING))
        for other in ("UNKNOWN", "", "CONFLICTING"):
            self.assertFalse(L.gone(view(mergeable=other), L.CONFLICTING), other)
        self.assertFalse(L.gone(None, L.CONFLICTING))
        for reason in (L.CHECKS_FAILED, L.REVIEW_FINDINGS, L.QUEUE_KICKED):
            self.assertTrue(L.gone(view(mergeable="UNKNOWN"), reason))

    def test_checks_failed(self):
        self.assertEqual(sig(view(rollup="FAILURE")), L.CHECKS_FAILED)
        self.assertEqual(sig(view(rollup="ERROR")), L.CHECKS_FAILED)

    def test_only_the_commit_the_supervisor_pushed(self):
        bad = view(rollup="FAILURE", comments=[comment(FAIL)], removed_at=AFTER)
        self.assertEqual(sig(dict(bad, head="b" * 40)), "")
        self.assertEqual(sig(bad, head=""), "")
        self.assertEqual(sig(bad, since=""), "")
        self.assertEqual(sig(bad, since="yesterday"), "")
        for state in ("MERGED", "CLOSED", ""):
            self.assertEqual(sig(dict(bad, state=state)), "")
        self.assertEqual(sig(None), "")

    def test_review_findings(self):
        self.assertEqual(sig(view(comments=[comment(FAIL)])), L.REVIEW_FINDINGS)
        # a verdict from before the push is about an earlier round
        self.assertEqual(sig(view(comments=[comment(FAIL, when=BEFORE)])), "")
        # the newest verdict decides
        self.assertEqual(sig(view(comments=[comment(FAIL), comment(PASS, when="2026-11-18T13:00:00Z")])), "")
        self.assertEqual(sig(view(comments=[comment(PASS), comment(FAIL, when="2026-11-18T13:00:00Z")])),
                         L.REVIEW_FINDINGS)
        # an account that cannot write to the repository cannot post a verdict
        self.assertEqual(sig(view(comments=[comment(FAIL, author="stranger")])), "")
        self.assertEqual(sig(view(comments=[comment(FAIL, author="")])), "")
        self.assertEqual(sig(view(comments=[comment(PASS), comment(FAIL, when="2026-11-18T13:00:00Z",
                                                                   author="stranger")])), "")
        self.assertEqual(sig(view(comments=[comment(FAIL, when="not a time")])), "")

    def test_verdict_is_read_from_the_heading_only(self):
        self.assertEqual(L.review_verdict(FAIL), "FAIL")
        self.assertEqual(L.review_verdict(PASS), "PASS")
        self.assertEqual(L.review_verdict("\n" + FAIL), "FAIL")
        # forms seen in real review comments
        self.assertEqual(L.review_verdict(FAIL.replace("FAIL\n", "FAIL (round 2)\n", 1)), "FAIL")
        self.assertEqual(L.review_verdict(PASS.replace("PASS", "PASS (re-review after the fix)")), "PASS")
        for body in ("", None, "## Acceptance Review — FAIL",                  # no marker
                     "text\n" + FAIL,                                          # marker not first
                     "<!-- cfgms-acceptance-review -->\n## Acceptance Review\n\nFAIL below",
                     "<!-- cfgms-acceptance-review -->\nquote: > ## Acceptance Review — FAIL",
                     "<!-- cfgms-acceptance-review -->\n## Acceptance Review — FAILED",
                     "<!-- cfgms-acceptance-review -->\n## Acceptance Review — HOLD (the earlier FAIL is resolved)",
                     "<!-- cfgms-acceptance-review -->\n## Acceptance Review — NOT A FAIL, just a note"):
            self.assertEqual(L.review_verdict(body), "", repr(body))

    def test_queue_kicked(self):
        self.assertEqual(sig(view(removed_at=AFTER, removed_reason="failed checks")), L.QUEUE_KICKED)
        self.assertEqual(sig(view(removed_at=AFTER)), L.QUEUE_KICKED)
        self.assertEqual(sig(view(removed_at=BEFORE)), "")                    # an earlier round
        self.assertEqual(sig(view(removed_at=AFTER, in_queue=True)), "")       # it is back in the queue
        for reason in ("merged", "Merged", " MERGED "):                        # left the queue by merging
            self.assertEqual(sig(view(removed_at=AFTER, removed_reason=reason)), "")

    def test_order(self):
        both = view(rollup="FAILURE", comments=[comment(FAIL)], removed_at=AFTER)
        self.assertEqual(sig(both), L.CHECKS_FAILED)
        self.assertEqual(sig(dict(both, rollup="SUCCESS")), L.REVIEW_FINDINGS)

    def test_signal_names_are_events_of_the_slice_table(self):
        import slices
        for name in (L.CHECKS_FAILED, L.REVIEW_FINDINGS, L.QUEUE_KICKED):
            self.assertIn((slices.LANDING, name), slices.TABLE)

    def test_times(self):
        self.assertLess(L.parse_time("2026-11-18T12:00:00Z"), L.parse_time("2026-11-18T12:00:01+00:00"))
        self.assertEqual(L.parse_time("2026-11-18T13:00:00+01:00"), L.parse_time(PUSHED))
        self.assertEqual(L.parse_time("2026-11-18T12:00:00"), L.parse_time(PUSHED))   # no zone: UTC
        for bad in (None, 5, "", "soon"):
            self.assertIsNone(L.parse_time(bad))


class TestTrust(unittest.TestCase):
    def test_a_failed_permission_lookup_is_asked_again(self):
        import epic

        class Gh:
            answers = ["", "", "admin", "read"]
            asked = []

            def permission(self, login):
                self.asked.append(login)
                return self.answers.pop(0)

        class Svc:
            gh = Gh()

        class Stub:
            trusted_login = epic.EpicSupervisor.trusted_login
            svc, _trusted = Svc(), {}

        s = Stub()
        self.assertFalse(s.trusted_login(""))                 # a deleted account
        self.assertFalse(s.trusted_login("reviewer"))         # the lookup failed
        self.assertFalse(s.trusted_login("reviewer"))         # ... again
        self.assertTrue(s.trusted_login("reviewer"))          # GitHub answered
        self.assertTrue(s.trusted_login("reviewer"))          # remembered
        self.assertFalse(s.trusted_login("stranger"))         # "read" is an answer: remembered
        self.assertFalse(s.trusted_login("stranger"))
        self.assertEqual(Svc.gh.asked, ["reviewer", "reviewer", "reviewer", "stranger"])


class TestPrSignals(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fsm-landing-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def gh(self, answer, rc=0, pages=None):
        """pages: cursor -> answer for the contexts(after:) page query."""
        p = self.tmp / "gh"
        (self.tmp / "answer").write_text(answer if isinstance(answer, str) else json.dumps(answer))
        paging = ""
        for cursor, page in (pages or {}).items():
            (self.tmp / f"page-{cursor}").write_text(json.dumps(page))
            paging += (f'case " $* " in *" cursor={cursor} "*) echo {cursor} >> {self.tmp}/paged; '
                       f'cat {self.tmp}/page-{cursor}; exit 0;; esac\n')
        p.write_text(f'#!/usr/bin/env bash\n{paging}printf "%s\\n" "$@" > {self.tmp}/argv\n'
                     f'cat {self.tmp}/answer\nexit {rc}\n')
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return adapters.GhCLI("cfg-is/cfgms", token="t", binary=str(p))

    def pr(self, **over):
        pr = {"state": "OPEN", "headRefOid": HEAD, "isInMergeQueue": False, "mergeable": "CONFLICTING",
              "commits": {"nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": {"state": "FAILURE"}}}]},
              "comments": {"nodes": [{"createdAt": AFTER, "body": "x" * 2000, "author": {"login": "r"}},
                                     {"createdAt": AFTER, "body": FAIL, "author": None}]},
              "timelineItems": {"nodes": [{"createdAt": AFTER, "reason": "merged"}]}}
        pr.update(over)
        return {"data": {"repository": {"pullRequest": pr}}}

    def test_view(self):
        v = self.gh(self.pr()).pr_signals(77)
        self.assertEqual({k: v[k] for k in ("state", "head", "rollup", "in_queue", "removed_at",
                                            "removed_reason", "mergeable")},
                         {"state": "OPEN", "head": HEAD, "rollup": "FAILURE", "in_queue": False,
                          "removed_at": AFTER, "removed_reason": "merged", "mergeable": "CONFLICTING"})
        # the newest of each: the query must ask for the last ones
        q = adapters.GhCLI._SIGNALS_QUERY
        for part in ("commits(last:1)", "comments(last:30)", "REMOVED_FROM_MERGE_QUEUE_EVENT],last:1)",
                     "isInMergeQueue", "mergeable"):
            self.assertIn(part, q)
        self.assertEqual([(c["author"], len(c["body"])) for c in v["comments"]], [("r", 500), ("", len(FAIL))])
        argv = (self.tmp / "argv").read_text().splitlines()
        self.assertEqual(argv[:2], ["api", "graphql"])
        self.assertIn("owner=cfg-is", argv)
        self.assertIn("repo=cfgms", argv)
        self.assertIn("n=77", argv)

    def test_rollup_of_another_commit_is_not_read(self):
        other = {"nodes": [{"commit": {"oid": "b" * 40, "statusCheckRollup": {"state": "FAILURE"}}}]}
        self.assertEqual(self.gh(self.pr(commits=other)).pr_signals(1)["rollup"], "")
        self.assertEqual(self.gh(self.pr(commits={"nodes": []})).pr_signals(1)["rollup"], "")

    def test_empty_parts(self):
        v = self.gh(self.pr(comments=None, timelineItems={"nodes": []},
                            commits={"nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": None}}]})
                    ).pr_signals(1)
        self.assertEqual((v["comments"], v["removed_at"], v["rollup"]), ([], "", ""))

    def validator_rollup(self, validator_state, ci="SUCCESS", more=False):
        return {"nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": {
            "state": "ERROR" if validator_state in ("ERROR", "FAILURE") else "SUCCESS",
            "contexts": {"pageInfo": {"hasNextPage": more, "endCursor": "c1" if more else None},
                         "nodes": [
                {"__typename": "CheckRun", "name": "unit-tests", "status": "COMPLETED", "conclusion": ci},
                {"__typename": "StatusContext", "context": "validator", "state": validator_state}]}}}}]}

    def test_validator_status_counts_only_while_the_gate_is_live(self):
        # DESIGN.md §7.1: GitHub's own rollup state counts the validator status
        old = {k: os.environ.get(k) for k in ("CFGMS_VALIDATOR_GATE", "CFGMS_VALIDATOR_GATE_FILE")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in old.items()])
        os.environ["CFGMS_VALIDATOR_GATE_FILE"] = str(self.tmp / "no-gate")
        os.environ.pop("CFGMS_VALIDATOR_GATE", None)
        for st in ("ERROR", "FAILURE"):
            v = self.gh(self.pr(mergeable="MERGEABLE", commits=self.validator_rollup(st))).pr_signals(1)
            self.assertEqual(v["rollup"], "SUCCESS", st)
            self.assertEqual(sig(dict(v, comments=[])), "", "gate off: no CHECKS_FAILED")
        # another failing check still counts
        v = self.gh(self.pr(mergeable="MERGEABLE",
                            commits=self.validator_rollup("ERROR", ci="FAILURE"))).pr_signals(1)
        self.assertEqual(sig(dict(v, comments=[])), L.CHECKS_FAILED)
        # more than 100 contexts and the next page cannot be read: never
        # GitHub's state (it counts the validator); pending, no CHECKS_FAILED
        v = self.gh(self.pr(mergeable="MERGEABLE",
                            commits=self.validator_rollup("ERROR", more=True))).pr_signals(1)
        self.assertEqual(v["rollup"], "PENDING")
        self.assertEqual(sig(dict(v, comments=[])), "", "gate off: no CHECKS_FAILED")
        # ... but a seen failure of another check still counts
        v = self.gh(self.pr(mergeable="MERGEABLE",
                            commits=self.validator_rollup("ERROR", ci="FAILURE", more=True))).pr_signals(1)
        self.assertEqual(v["rollup"], "FAILURE")
        # the gate file turns it on; the variable overrides the file
        (self.tmp / "no-gate").write_text("on\n")
        v = self.gh(self.pr(mergeable="MERGEABLE", commits=self.validator_rollup("ERROR"))).pr_signals(1)
        self.assertEqual(sig(dict(v, comments=[])), L.CHECKS_FAILED, "gate live: the validator counts")
        os.environ["CFGMS_VALIDATOR_GATE"] = "0"
        v = self.gh(self.pr(mergeable="MERGEABLE", commits=self.validator_rollup("ERROR"))).pr_signals(1)
        self.assertEqual(v["rollup"], "SUCCESS")

    def page(self, nodes, cursor=None):
        return {"data": {"repository": {"object": {"statusCheckRollup": {"contexts": {
            "pageInfo": {"hasNextPage": bool(cursor), "endCursor": cursor}, "nodes": nodes}}}}}}

    def test_contexts_are_paged_to_the_end_while_the_gate_is_off(self):
        old = {k: os.environ.get(k) for k in ("CFGMS_VALIDATOR_GATE", "CFGMS_VALIDATOR_GATE_FILE")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in old.items()])
        os.environ["CFGMS_VALIDATOR_GATE_FILE"] = str(self.tmp / "no-gate")
        os.environ.pop("CFGMS_VALIDATOR_GATE", None)
        ok = {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}
        bad = dict(ok, conclusion="FAILURE")
        # every page read, all green apart from the validator: SUCCESS
        gh = self.gh(self.pr(mergeable="MERGEABLE", commits=self.validator_rollup("ERROR", more=True)),
                     pages={"c1": self.page([ok], "c2"), "c2": self.page([ok])})
        v = gh.pr_signals(1)
        self.assertEqual(v["rollup"], "SUCCESS")
        self.assertEqual((self.tmp / "paged").read_text().split(), ["c1", "c2"])
        argv = (self.tmp / "argv").read_text()
        self.assertNotIn("cursor=", argv, "the PR read itself has no cursor")
        q = adapters.GhCLI._CONTEXTS_PAGE_QUERY
        self.assertIn("contexts(first:100,after:$cursor)", q)
        self.assertIn("object(oid:$oid)", q)
        self.assertIn("endCursor", adapters.GhCLI._SIGNALS_QUERY)
        # a failure on a later page counts
        (self.tmp / "paged").unlink()
        v = self.gh(self.pr(mergeable="MERGEABLE", commits=self.validator_rollup("ERROR", more=True)),
                    pages={"c1": self.page([ok], "c2"), "c2": self.page([bad])}).pr_signals(1)
        self.assertEqual(sig(dict(v, comments=[])), L.CHECKS_FAILED)
        # gate live: GitHub's state, no paging
        (self.tmp / "paged").unlink()
        (self.tmp / "no-gate").write_text("on\n")
        v = self.gh(self.pr(commits=self.validator_rollup("ERROR", more=True)),
                    pages={"c1": self.page([ok])}).pr_signals(1)
        self.assertEqual(v["rollup"], "ERROR")
        self.assertFalse((self.tmp / "paged").exists())

    def test_an_answer_that_cannot_be_read_is_none(self):
        for answer in ("not json", "[]", {"data": None}, {"data": {"repository": None}},
                       {"data": {"repository": {"pullRequest": None}}}, {"errors": [{"message": "x"}]}):
            self.assertIsNone(self.gh(answer).pr_signals(1), answer)
        self.assertIsNone(self.gh(self.pr(), rc=1).pr_signals(1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
