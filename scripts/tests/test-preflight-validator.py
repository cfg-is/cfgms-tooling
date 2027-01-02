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
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)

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


def raw_pr(number=10, rollup=None, author="pipeline", head_oid=HEAD, draft=False, rollup_oid=None,
           base_ref="develop"):
    return {
        "number": number, "title": f"PR #{number}", "body": "", "isDraft": draft,
        "headRefName": f"feature/story-{number}-agent", "baseRefName": base_ref, "mergeable": "MERGEABLE",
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
                     "CFGMS_PR_VALIDATE_TIMEOUT_MIN", "CFGMS_VALIDATOR_GATE_FILE", "CFGMS_PR_VALIDATE_MAX")}
        os.environ["CFGMS_TEST_COLLAB_PERM_MAP"] = json.dumps({"pipeline": "admin", "stranger": "read"})
        os.environ["CFGMS_VALIDATOR_HOME"] = self.tmp
        os.environ.pop("CFGMS_VALIDATOR_GATE", None)
        os.environ["CFGMS_PR_VALIDATE_TIMEOUT_MIN"] = "60"
        os.environ["CFGMS_VALIDATOR_GATE_FILE"] = os.path.join(self.tmp, "gate")
        os.environ.pop("CFGMS_PR_VALIDATE_MAX", None)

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


class TestReviewFixes(Base):
    def write(self, rel, data):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(data, f)

    def test_recommendations_are_capped_to_the_free_slots(self):
        # B2: one cycle never asks for more runs than CFGMS_PR_VALIDATE_MAX
        sums = [self.summary(number=n, head_oid=f"{n:040x}") for n in (11, 12, 13)]
        self.assertEqual(len(self.recs(sums)), 3, "no cap given: all")
        self.assertEqual([r["pr"] for r in self.pf.compute_validator_recommendations(
            sums, set(), NOW, [], slots=1)], [11])
        self.assertEqual(self.pf.compute_validator_recommendations(sums, set(), NOW, [], slots=0), [])
        self.assertEqual(self.pf.validator_free_slots([]), 2, "default CFGMS_PR_VALIDATE_MAX is 2")
        self.assertEqual(self.pf.validator_free_slots(["cfg-validate-pr-9"]), 1)
        self.assertEqual(self.pf.validator_free_slots(["cfg-validate-pr-9", "cfg-validate-develop"]), 0)
        self.assertEqual(self.pf.validator_free_slots(None), 0, "containers unknown: no slot")
        os.environ["CFGMS_PR_VALIDATE_MAX"] = "3"
        import time
        self.write("owners/pr-9.json", {"token": "x", "started_epoch": time.time()})
        self.assertEqual(self.pf.validator_free_slots(["cfg-validate-pr-9", "cfg-validate-develop"]), 1)
        self.write("owners/pr-8.json", {"token": "y", "started_epoch": time.time()})
        self.assertEqual(self.pf.validator_free_slots([]), 1, "an owner record without a container holds a slot")
        self.write("owners/pr-8.json", {"token": "y", "started_epoch": time.time() - 10 * 3600})
        self.assertEqual(self.pf.validator_free_slots([]), 2, "a record past the lease TTL does not")
        self.assertIsNone(self.pf.compute_validate_develop(DEV, {}, [], {"available": True}, [], slots=0))

    def test_owner_records_use_the_shared_liveness_rule(self):
        # should-fix 1: a dead pid frees the slot; no pid yet counts 10 minutes
        import time
        os.environ["CFGMS_PR_VALIDATE_MAX"] = "1"
        self.write("owners/pr-9.json", {"token": "x", "started_epoch": time.time(), "pid": 2 ** 22 + 12345})
        self.assertEqual(self.pf.validator_free_slots([]), 1, "dead process")
        self.write("owners/pr-9.json", {"token": "x", "started_epoch": time.time(), "pid": os.getpid()})
        self.assertEqual(self.pf.validator_free_slots([]), 0, "living process")
        self.write("owners/pr-9.json", {"token": "x", "started_epoch": time.time() - 700})
        self.assertEqual(self.pf.validator_free_slots([]), 1, "no pid after 10 minutes")
        self.assertEqual(self.pf.validator_live_targets(None), None)

    def test_a_prs_own_older_run_does_not_hold_its_newest_head(self):
        # should-fix 1: pr-11 runs an older head and holds the only slot
        sums = [self.summary(number=n, head_oid=f"{n:040x}") for n in (11, 12)]
        recs = self.pf.compute_validator_recommendations(sums, set(), NOW, ["cfg-validate-pr-11"],
                                                         slots=0, live={"pr-11"})
        self.assertEqual([r["pr"] for r in recs], [11], "pr-11 takes over its own slot; pr-12 waits")
        recs = self.pf.compute_validator_recommendations(sums, set(), NOW, [], slots=1, live={"pr-11"})
        self.assertEqual([r["pr"] for r in recs], [11, 12], "pr-11 uses no free slot")

    def test_a_refusal_no_longer_holds_after_a_base_change(self):
        # nit 5
        s = self.summary(number=11, head_oid="b" * 40, base_ref="develop")
        rec = {"refused": "base_not_develop", "refused_base": "release/1"}
        recs = self.pf.compute_validator_recommendations([s], set(), NOW, [], head_record=lambda h: rec)
        self.assertEqual([r["pr"] for r in recs], [11])
        rec["refused_base"] = "develop"
        self.assertEqual(self.pf.compute_validator_recommendations(
            [s], set(), NOW, [], head_record=lambda h: rec), [])
        rec.pop("refused_base")
        self.assertEqual(self.pf.compute_validator_recommendations(
            [s], set(), NOW, [], head_record=lambda h: rec), [], "no base recorded: still refused")

    def test_a_long_image_stale_deferral_is_a_degraded_line(self):
        # nit 4
        from datetime import timedelta
        s = self.summary(number=11, head_oid="b" * 40)
        old = (NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        new = (NOW - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = self.pf.validator_image_stale_reasons(
            [s], NOW, head_record=lambda h: {"deferred": "image_stale", "deferred_since": old})
        self.assertEqual(len(lines), 1)
        self.assertIn("PR #11", lines[0])
        self.assertIn("image_stale", lines[0])
        self.assertEqual(self.pf.validator_image_stale_reasons(
            [s], NOW, head_record=lambda h: {"deferred": "image_stale", "deferred_since": new}), [])
        self.assertEqual(self.pf.validator_image_stale_reasons(
            [s], NOW, head_record=lambda h: {"deferred": "busy", "deferred_since": old}), [])

    def test_both_gate_readers_take_the_first_non_blank_line(self):
        # nit 5
        import subprocess
        lib = os.path.join(SCRIPT_DIR, "..", "lib", "validator-gate.sh")
        gate = os.environ["CFGMS_VALIDATOR_GATE_FILE"]
        for text, want in (("\n\n  on extra\n", True), ("\n off\non\n", False), ("LIVE", True),
                           ("\n\n", False), ("1", True), ("yes\n", False)):
            with open(gate, "w") as f:
                f.write(text)
            self.assertEqual(self.pf.validator_gate_live(), want, repr(text))
            rc = subprocess.run(["bash", "-c", f'source "{lib}"; validator_gate_live'],
                                env=dict(os.environ)).returncode
            self.assertEqual(rc == 0, want, f"shell: {text!r}")

    def test_heads_published_by_the_fsm_or_refused_are_skipped(self):
        s = self.summary()
        self.write(f"heads/{HEAD}.json", {"published_by_fsm": True})
        self.assertEqual(self.recs([s]), [], "B1: the publish already posted success")
        self.write(f"heads/{HEAD}.json", {"refused": "base_not_develop"})
        self.assertEqual(self.recs([s]), [], "S3: a refusal a later cycle cannot clear")
        for retry in ("draft", "external_unreleased", "head_moved"):
            self.write(f"heads/{HEAD}.json", {"refused": retry})
            self.assertEqual(len(self.recs([s])), 1, retry)

    def test_an_untrusted_dependabot_pr_is_not_validated(self):
        # S3: the preflight's own Dependabot gate did not trust it, so it is external
        s = self.summary(author="dependabot[bot]")
        self.assertFalse(s["is_dependabot"])
        self.assertEqual(self.recs([s]), [])

    def test_gate_live_counts_a_validator_error_as_a_failure(self):
        # N2
        os.environ["CFGMS_VALIDATOR_GATE"] = "1"
        s = self.summary(rollup=[GREEN, vstatus("error")])
        self.assertEqual(s["ci_summary"]["overall"], "red")
        self.assertEqual(s["validator_status"]["state"], "error")
        self.assertEqual(s["ci_summary_without_validator"]["overall"], "green")

    def test_the_gate_file_is_read(self):
        # N6: the host file, with the variable as the override
        self.assertFalse(self.pf.validator_gate_live())
        with open(os.path.join(self.tmp, "gate"), "w") as f:
            f.write("on\n")
        self.assertTrue(self.pf.validator_gate_live())
        self.assertEqual(self.summary(rollup=[GREEN, vstatus("pending")])["ci_summary"]["overall"], "pending")
        os.environ["CFGMS_VALIDATOR_GATE"] = "0"
        self.assertFalse(self.pf.validator_gate_live())

    def test_a_dead_running_record_of_the_tip_is_retried(self):
        # N5
        cap = {"available": True}
        fresh = {"sha": DEV, "verdict": "running", "at": _iso(NOW - timedelta(minutes=30))}
        self.assertIsNone(self.pf.compute_validate_develop(DEV, fresh, [], cap, [], now=NOW))
        dead = {"sha": DEV, "verdict": "running", "at": _iso(NOW - timedelta(minutes=60 + 31))}
        r = self.pf.compute_validate_develop(DEV, dead, [], cap, [], now=NOW)
        self.assertEqual(r["action"], "validate_develop")
        self.assertIn("died", r["reason"])

    def test_a_run_deferred_before_its_container_is_dispatched_again(self):
        # Issue #140: the detached run's capacity recheck deferred it; its
        # fresh `pending` has no run behind it
        s = self.summary(rollup=[GREEN, vstatus("pending")])
        for why in ("resources", "busy"):
            rec = {"last": "deferred", "deferred": why}
            r = self.pf.compute_validator_recommendations([s], set(), NOW, [], head_record=lambda h: rec)
            self.assertEqual([x["pr"] for x in r], [10], why)
            self.assertIn(f"deferred ({why})", r[0]["reason"])
            self.assertEqual(self.pf.compute_validator_recommendations(
                [s], set(), NOW, [], head_record=lambda h: rec, live={"pr-10"}), [],
                "a live run of the PR: not again")
        running = {"last": "running", "deferred": "resources"}
        self.assertEqual(self.pf.compute_validator_recommendations(
            [s], set(), NOW, [], head_record=lambda h: running), [], "a running head waits")
        stale = {"last": "deferred", "deferred": "image_stale"}
        self.assertEqual(self.pf.compute_validator_recommendations(
            [s], set(), NOW, [], head_record=lambda h: stale), [], "only the run deferrals")
        r = self.pf.compute_validate_develop(DEV, {"sha": DEV, "verdict": "deferred"}, [],
                                             {"available": True}, [], now=NOW)
        self.assertIn("deferred", r["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
