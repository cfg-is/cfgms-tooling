#!/usr/bin/env python3
"""
Tests: keep-alive and compact in a real epic run (scripts/fsm/warm.py,
epic.py). The supervisor runs as its real program against the fakes of
fsm_fakes; the fake `docker` answers `fsm-owner-turn.sh keepalive|compact`
with the FSM_WARM line of the real script, and the fake turn writes the
context size to the session transcript ($FSM_FAKE_PLAN["owner_context"]).

  * while a slice waits on GitHub, keep-alives run, at most KEEPALIVE_CAP,
    and none is a turn, a round or a slice transition;
  * a turn never runs at the same time as a keep-alive;
  * after a merge, with a large context and every slice ended, the session
    is compacted before the event turn; not while another slice can still
    come back; not with CFGMS_FSM_OWNER_COMPACT=0;
  * a failed keep-alive is logged and the run goes on;
  * CFGMS_FSM_OWNER_KEEPALIVE=0 starts none.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-warm.py
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_epiclib import EpicRunCase, DONE, submit, write  # noqa: E402

import warm as W  # noqa: E402

#: keep-alives back to back: due at once after the last read
FAST_WARM = {"CFGMS_FSM_OWNER_KEEPALIVE_AFTER_SECS": "0", "CFGMS_FSM_OWNER_KEEPALIVE_RETRY_SECS": "0"}
NO_COMPACT = {"CFGMS_FSM_OWNER_COMPACT": "0"}
BIG = 200000


class WarmCase(EpicRunCase):
    def warm_calls(self, kind=None):
        return [r for r in self.f.records("docker-owner-warm") if kind in (None, r["kind"])]

    def turn_spans(self):
        starts = {r["turn"]: r["t"] for r in self.turns()}
        ends = {r["turn"]: r["t"] for r in self.f.records("docker-owner-turn-end")}
        return [(starts[t], ends.get(t, float("inf"))) for t in sorted(starts)]

    def assert_never_with_a_turn(self):
        for w in self.warm_calls():
            for a, b in self.turn_spans():
                self.assertTrue(w["t1"] <= a or w["t0"] >= b,
                                f"warm call {w} overlaps a turn {a}..{b}")

    def one_slice(self):
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)], [DONE]],
                     "owner_context": BIG, "warm_secs": 0.3})


class TestKeepalive(WarmCase):
    def test_keepalives_in_a_wait_are_capped_and_are_not_turns(self):
        self.one_slice()
        self.launch(env=dict(FAST_WARM, **NO_COMPACT))
        pr = self.wait_pr(1)
        self.wait_for("the cap of keep-alives",
                      lambda: len(self.recs(W.RECORD)) >= W.KEEPALIVE_CAP, timeout=60)
        time.sleep(1.0)                                  # none more in this wait
        self.assertEqual(len(self.warm_calls("keepalive")), W.KEEPALIVE_CAP)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        recs = self.recs(W.RECORD)
        self.assertEqual({(r["kind"], r["ok"]) for r in recs}, {("keepalive", True)})
        self.assertEqual(recs[0]["usage"]["cache_read"], BIG - 200)
        self.assertEqual(recs[0]["context"], BIG)
        # not a turn, not a round, no slice state
        self.assertEqual([t["turn"] for t in self.turns()], [1, 2])
        self.assertEqual(len(self.recs("owner_turn_start")), 2)
        self.assertEqual(self.path_of(1)[-1][2], "MERGED")
        self.assertEqual({r for r, _e, _t in self.path_of(1)}, {1})
        self.assertNotIn("keepalive", " ".join(t["text"] for t in self.turns()))
        log = (self.run_dir / "logs" / "supervisor.log").read_text()
        self.assertEqual(log.count("owner keepalive: ok"), W.KEEPALIVE_CAP)
        self.assert_never_with_a_turn()

    def test_a_turn_waits_for_a_running_keepalive(self):
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)], [DONE]],
                     "owner_context": BIG, "warm_secs": 4})
        self.launch(env=dict(FAST_WARM, **NO_COMPACT))
        pr = self.wait_pr(1)
        self.wait_for("a keep-alive that runs",
                      lambda: self.f.records("docker-owner-warm-start"), timeout=30)
        self.merge(pr)            # the merge event comes while the keep-alive runs
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        first = self.f.records("docker-owner-warm-start")[0]["t0"]
        t2 = [t for t in self.turns() if t["turn"] == 2][0]["t"]
        self.assertGreaterEqual(t2, first + 4)       # turn 2 waited for it
        self.assert_never_with_a_turn()

    def test_a_failed_keepalive_is_logged_and_the_run_goes_on(self):
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)], [DONE]],
                     "owner_context": BIG, "warm_exit": [1, 1]})
        self.launch(env=dict(FAST_WARM, **NO_COMPACT))
        pr = self.wait_pr(1)
        self.wait_for("two keep-alives", lambda: len(self.recs(W.RECORD)) >= 2, timeout=30)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        recs = self.recs(W.RECORD)
        self.assertEqual([r["ok"] for r in recs[:2]], [False, False])
        self.assertIn("owner keepalive: failed exit=1", (self.run_dir / "logs" / "supervisor.log").read_text())
        self.assertEqual(self.recs("terminal_done")[-1]["state"], "REPORT")

    def test_off_starts_none(self):
        self.one_slice()
        self.launch(env=dict(FAST_WARM, CFGMS_FSM_OWNER_KEEPALIVE="0", **NO_COMPACT))
        pr = self.wait_pr(1)
        time.sleep(1.5)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.warm_calls(), [])
        self.assertEqual(self.recs(W.RECORD), [])


class TestCompact(WarmCase):
    def test_compact_after_a_merge_before_the_event_turn(self):
        self.one_slice()
        self.launch(env={"CFGMS_FSM_OWNER_KEEPALIVE": "0"})
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        calls = self.warm_calls()
        self.assertEqual([c["kind"] for c in calls], ["compact"])
        t2 = [t for t in self.turns() if t["turn"] == 2][0]
        self.assertLessEqual(calls[0]["t1"], t2["t"])          # before turn 2
        self.assertIn("slice 1: MERGED", t2["text"])           # the event turn
        recs = self.recs(W.RECORD)
        self.assertEqual([(r["kind"], r["ok"], r["merged"], r["context"]) for r in recs],
                         [("compact", True, 1, 9000)])
        self.assertEqual(recs[0]["usage"]["pre_tokens"], BIG)
        self.assertIn("owner compact: ok", (self.run_dir / "logs" / "supervisor.log").read_text())
        self.assertEqual([t["turn"] for t in self.turns()], [1, 2])

    def test_no_compact_while_another_slice_can_come_back(self):
        # slice 1 merges while slice 2 is still open: no compact before the
        # event turn of slice 1; both merged: one compact before the next turn
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n// a\n"), submit(1),
             {"op": "wait_pr", "slice": 1},
             write("src/b.go", "package src\n// b\n"), submit(2, builds_on=1)],
            [],
            [DONE]], "owner_context": BIG})
        self.launch(env={"CFGMS_FSM_OWNER_KEEPALIVE": "0"})
        pr1 = self.wait_pr(1)
        self.wait_state(2, "WAIT_PARENT")
        self.merge(pr1)
        pr2 = self.wait_pr(2)
        self.wait_for("turn 2", lambda: len(self.f.records("docker-owner-turn-end")) >= 2)
        self.assertIn("slice 1: MERGED", self.turns()[1]["text"])
        self.assertEqual(self.warm_calls("compact"), [])   # slice 2 could still come back
        self.merge(pr2)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        compacts = self.warm_calls("compact")
        self.assertEqual(len(compacts), 1)
        t3 = [x for x in self.turns() if x["turn"] == 3][0]
        self.assertIn("slice 2: MERGED", t3["text"])
        self.assertLessEqual(compacts[0]["t1"], t3["t"])   # both ended: before turn 3
        self.assertEqual([r["merged"] for r in self.recs(W.RECORD)], [2])
        self.assert_never_with_a_turn()

    def test_off_compacts_nothing(self):
        self.one_slice()
        self.launch(env={"CFGMS_FSM_OWNER_KEEPALIVE": "0", "CFGMS_FSM_OWNER_COMPACT": "0"})
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.warm_calls(), [])

    def test_a_small_context_is_not_compacted(self):
        self.f.plan({"owner": [[write("src/a.go", "package src\n"), submit(1)], [DONE]],
                     "owner_context": W.COMPACT_MIN_CONTEXT})
        self.launch(env={"CFGMS_FSM_OWNER_KEEPALIVE": "0"})
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.warm_calls(), [])


if __name__ == "__main__":
    unittest.main()
