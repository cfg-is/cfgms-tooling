#!/usr/bin/env python3
"""
Tests: the PR validator in the /orc preflight (scripts/fsm/DESIGN.md §7.1).

- validator_status per PR; the status counts in the CI verdict only while
  CFGMS_VALIDATOR_GATE=1, and never in the stuck-CI check;
- validate_head {pr, head}: no status, a stale pending status with no
  validator container, an `error` with at most two retries per head;
- validate_develop {sha}: the base-branch tip without a result, when a slot is
  free and no PR head waits;
- a failed base-branch tip run is a failing code_health check only while the
  gate is live.

Run: python3 .claude/tooling/scripts/tests/test-preflight-validator.py
"""
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PREFLIGHT_PATH = os.path.join(SCRIPT_DIR, "..", "po-cycle-preflight.py")

HEAD = "a" * 40
DEV = "d" * 40
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
GREEN = {"__typename": "CheckRun", "name": "unit-tests", "status": "COMPLETED", "conclusion": "SUCCESS",
         "startedAt": "2026-12-05T10:00:00Z"}


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def vstatus(state, at=None):
    """A validator commit status as _normalize_status_check_rollup gives it."""
    return {"__typename": "StatusContext", "name": "validator", "status": "COMPLETED",
            "conclusion": state.upper(), "startedAt": _iso(at or NOW - timedelta(minutes=5))}


def _load():
    spec = importlib.util.spec_from_file_location("preflight", PREFLIGHT_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def raw_pr(number=10, rollup=None, author="pipeline", head_oid=HEAD, draft=False, rollup_oid=None):
    return {
        "number": number, "title": f"PR #{number}", "body": "", "isDraft": draft,
        "headRefName": f"feature/story-{number}-agent", "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN", "autoMergeRequest": None, "author_login": author, "labels": [],
        "timeline_items": [], "comments": [], "statusCheckRollup": rollup if rollup is not None else [GREEN],
        "latest_commit_date": "2026-12-05T09:00:00Z", "head_oid": head_oid, "approvals": [],
        "closing_issue_numbers": [], "rollup_oid": head_oid if rollup_oid is None else rollup_oid,
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.pf = _load()
        self.pf._perm_cache.clear()
        self.tmp = tempfile.mkdtemp(prefix="pf-validator-")
        self.env = {k: os.environ.get(k) for k in
                    ("CFGMS_TEST_COLLAB_PERM_MAP", "CFGMS_VALIDATOR_GATE", "CFGMS_VALIDATOR_HOME",
                     "CFGMS_PR_VALIDATE_TIMEOUT_MIN")}
        os.environ["CFGMS_TEST_COLLAB_PERM_MAP"] = json.dumps({"pipeline": "admin", "stranger": "read"})
        os.environ["CFGMS_VALIDATOR_HOME"] = self.tmp
        os.environ.pop("CFGMS_VALIDATOR_GATE", None)
        os.environ["CFGMS_PR_VALIDATE_TIMEOUT_MIN"] = "60"

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.pf._perm_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def summary(self, **kw):
        return self.pf._build_pr_summaries([raw_pr(**kw)])[0]

    def recs(self, summaries, queued=(), validators=(), attempts=None):
        return self.pf.compute_validator_recommendations(
            summaries, set(queued), NOW, None if validators is None else list(validators),
            **({"attempts": attempts} if attempts else {}))

    def heads(self, sha, attempts):
        os.makedirs(os.path.join(self.tmp, "heads"), exist_ok=True)
        with open(os.path.join(self.tmp, "heads", f"{sha}.json"), "w") as f:
            json.dump({"attempts": attempts}, f)


class TestSummary(Base):
    def test_status_reported_apart_and_outside_ci_while_the_gate_is_off(self):
        s = self.summary(rollup=[GREEN, vstatus("pending")])
        self.assertEqual(s["validator_status"]["state"], "pending")
        self.assertEqual(s["ci_summary"]["overall"], "green", "gate off: the PR is not held")
        s = self.summary(rollup=[GREEN, vstatus("failure")])
        self.assertEqual(s["ci_summary"]["overall"], "green")
        self.assertEqual(self.summary(rollup=[GREEN])["validator_status"], {"state": "none", "at": None})

    def test_gate_live_counts_the_status(self):
        os.environ["CFGMS_VALIDATOR_GATE"] = "1"
        self.assertEqual(self.summary(rollup=[GREEN, vstatus("pending")])["ci_summary"]["overall"], "pending")
        self.assertEqual(self.summary(rollup=[GREEN, vstatus("failure")])["ci_summary"]["overall"], "red")
        s = self.summary(rollup=[GREEN, vstatus("success")])
        self.assertEqual(s["ci_summary"]["overall"], "green")
        self.assertEqual(s["ci_summary_without_validator"]["overall"], "green")

    def test_newest_validator_status_wins(self):
        s = self.summary(rollup=[GREEN, vstatus("error", NOW - timedelta(hours=1)),
                                 vstatus("success", NOW - timedelta(minutes=1))])
        self.assertEqual(s["validator_status"]["state"], "success")

    def test_stuck_ci_check_never_reads_the_validator(self):
        os.environ["CFGMS_VALIDATOR_GATE"] = "1"
        s = self.summary(rollup=[GREEN, vstatus("pending", NOW - timedelta(hours=5))])
        self.assertEqual(s["ci_summary"]["overall"], "pending")
        runs = [{"id": 1, "name": "CI", "status": "completed", "conclusion": "success",
                 "run_attempt": 1, "updated_at": _iso(NOW - timedelta(hours=5))}]
        self.assertIsNotNone(self.pf.classify_ci_stuck(s["ci_summary"], runs, NOW),
                             "the CI verdict with the validator would look stuck")
        self.assertIsNone(self.pf.classify_ci_stuck(s["ci_summary_without_validator"], runs, NOW))


class TestValidateHead(Base):
    def test_no_status_recommends_a_run(self):
        r = self.recs([self.summary()])
        self.assertEqual([(x["action"], x["pr"], x["head"]) for x in r], [("validate_head", 10, HEAD)])
        self.assertEqual(r[0]["command"],
                         f"./.claude/tooling/scripts/agent-dispatch.sh validate-pr 10 --head {HEAD}")

    def test_terminal_and_fresh_pending_need_nothing(self):
        for st in ("success", "failure"):
            self.assertEqual(self.recs([self.summary(rollup=[GREEN, vstatus(st)])]), [], st)
        self.assertEqual(self.recs([self.summary(rollup=[GREEN, vstatus("pending")])]), [])

    def test_stale_pending_without_a_container(self):
        old = vstatus("pending", NOW - timedelta(minutes=60 + 16))
        s = self.summary(rollup=[GREEN, old])
        r = self.recs([s])
        self.assertEqual(len(r), 1)
        self.assertIn("no validator container", r[0]["reason"])
        self.assertEqual(self.recs([s], validators=["cfg-validate-pr-10"]), [], "still running")
        self.assertEqual(self.recs([s], validators=None), [], "containers unknown: no stale call")
        edge = self.summary(rollup=[GREEN, vstatus("pending", NOW - timedelta(minutes=60 + 14))])
        self.assertEqual(self.recs([edge]), [])

    def test_error_is_retried_twice_per_head(self):
        s = self.summary(rollup=[GREEN, vstatus("error")])
        self.heads(HEAD, 1)
        self.assertEqual(len(self.recs([s])), 1)
        self.heads(HEAD, 2)
        self.assertEqual(len(self.recs([s])), 1)
        self.heads(HEAD, 3)
        self.assertEqual(self.recs([s]), [], "two retries spent")

    def test_skips(self):
        cases = [
            self.summary(draft=True),
            self.summary(author="stranger"),
            self.summary(head_oid=""),
            self.summary(rollup_oid="b" * 40),
        ]
        self.assertEqual(self.recs(cases), [])
        self.assertEqual(self.recs([self.summary()], queued=[10]), [], "in the merge queue")
        released = self.summary(author="stranger")
        released["is_released"] = True
        self.assertEqual(len(self.recs([released])), 1, "a released external PR runs")


class TestDevelop(Base):
    def test_validate_develop_only_with_a_free_slot_and_no_waiting_head(self):
        cap = {"available": True}
        r = self.pf.compute_validate_develop(DEV, {}, [], cap, [])
        self.assertEqual((r["action"], r["sha"]), ("validate_develop", DEV))
        self.assertEqual(r["command"], f"./.claude/tooling/scripts/agent-dispatch.sh validate-develop --sha {DEV}")
        self.assertIsNone(self.pf.compute_validate_develop(DEV, {}, [{"pr": 1}], cap, []))
        self.assertIsNone(self.pf.compute_validate_develop(DEV, {}, [], {"available": False}, []))
        self.assertIsNone(self.pf.compute_validate_develop(DEV, {}, [], cap, None))
        self.assertIsNone(self.pf.compute_validate_develop(DEV, {}, [], cap, ["cfg-validate-develop"]))
        self.assertIsNone(self.pf.compute_validate_develop(DEV, {"sha": DEV, "verdict": "pass"}, [], cap, []))
        self.assertIsNone(self.pf.compute_validate_develop(DEV, {"sha": DEV, "verdict": "fail"}, [], cap, []))
        self.assertIsNotNone(self.pf.compute_validate_develop(DEV, {"sha": "e" * 40, "verdict": "pass"},
                                                              [], cap, []), "a new tip")
        self.assertIsNotNone(self.pf.compute_validate_develop(DEV, {"sha": DEV, "verdict": "infra_error"},
                                                              [], cap, []))
        self.heads(DEV, 3)
        self.assertIsNone(self.pf.compute_validate_develop(DEV, {"sha": DEV, "verdict": "infra_error"},
                                                           [], cap, []))

    def test_failed_tip_is_broken_develop_only_while_the_gate_is_live(self):
        rec = {"sha": DEV, "verdict": "fail"}
        ch = {"ok": True, "skipped": False, "develop_sha": DEV, "checks": {}}
        reasons = []
        self.pf.apply_validator_health(ch, rec, reasons, gate=False)
        self.assertTrue(ch["ok"])
        self.assertFalse(self.pf.dispatch_blocked(ch))
        self.assertEqual(len(reasons), 1)
        self.pf.apply_validator_health(ch, rec, reasons, gate=True)
        self.assertFalse(ch["ok"])
        self.assertFalse(ch["checks"]["validator"]["ok"])
        self.assertTrue(self.pf.dispatch_blocked(ch))
        other = {"ok": True, "skipped": False, "develop_sha": "e" * 40, "checks": {}}
        self.pf.apply_validator_health(other, rec, [], gate=True)
        self.assertTrue(other["ok"], "a result for another commit says nothing about the tip")

    def test_develop_record_is_read_from_the_validator_home(self):
        with open(os.path.join(self.tmp, "develop.json"), "w") as f:
            json.dump({"sha": DEV, "verdict": "pass"}, f)
        self.assertEqual(self.pf.validator_develop_record()["sha"], DEV)
        os.remove(os.path.join(self.tmp, "develop.json"))
        self.assertEqual(self.pf.validator_develop_record(), {})


if __name__ == "__main__":
    unittest.main(verbosity=1)
