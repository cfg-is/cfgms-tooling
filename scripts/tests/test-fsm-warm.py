#!/usr/bin/env python3
"""
Tests: the warm calls of an epic run (scripts/fsm/warm.py,
owner_session.run_warm and parse_warm_line).

  * keepalive_due: due about KEEPALIVE_AFTER_SECS after the last read, never
    after the cache is gone, at most KEEPALIVE_CAP per wait, only for a
    context worth it, spaced by the retry time;
  * compact_due: only after a new merge, over COMPACT_MIN_CONTEXT, with a
    warm cache, and only when no submitted slice can come back;
  * context_tokens: the last main-chain request, or the size after a compact
    written since; no link followed;
  * Warmer: rebuilds its counts from state records; a call that is busy or
    finds no session is not counted; a failed one is counted and recorded;
    a stopped run records nothing;
  * run_warm: the word is the only value passed; the numbers are read from
    the FSM_WARM line only.

Run: python3 .claude/tooling/scripts/tests/test-fsm-warm.py
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fsm_testlib  # noqa: E402,F401  (puts scripts/fsm on sys.path)

import owner_session as OS  # noqa: E402
import slices as S  # noqa: E402
import warm as W  # noqa: E402

H = 3600.0
KA = dict(now=10 * H, last_read=10 * H - W.KEEPALIVE_AFTER_SECS, last_try=0.0, count=0,
          context=200000)
CO = dict(now=10 * H, last_read=10 * H - 60, context=200001, merged=1, compacted_at=0,
          states=(S.MERGED,))


class TestKeepaliveDue(unittest.TestCase):
    def test_due_at_its_time_and_not_before(self):
        self.assertTrue(W.keepalive_due(**KA))
        self.assertFalse(W.keepalive_due(**dict(KA, last_read=KA["last_read"] + 1)))

    def test_not_when_the_cache_is_gone(self):
        self.assertFalse(W.keepalive_due(**dict(KA, last_read=KA["now"] - W.CACHE_TTL_SECS)))
        self.assertLess(W.CACHE_TTL_SECS, H)

    def test_not_before_the_first_read(self):
        self.assertFalse(W.keepalive_due(**dict(KA, last_read=0.0)))

    def test_the_cap_per_wait(self):
        self.assertTrue(W.keepalive_due(**dict(KA, count=W.KEEPALIVE_CAP - 1)))
        self.assertFalse(W.keepalive_due(**dict(KA, count=W.KEEPALIVE_CAP)))
        self.assertEqual(W.KEEPALIVE_CAP, 12)

    def test_a_small_context_is_not_worth_it(self):
        self.assertTrue(W.keepalive_due(**dict(KA, context=W.KEEPALIVE_MIN_CONTEXT)))
        self.assertFalse(W.keepalive_due(**dict(KA, context=W.KEEPALIVE_MIN_CONTEXT - 1)))

    def test_a_failed_try_waits_the_retry_time(self):
        self.assertFalse(W.keepalive_due(**dict(KA, last_try=KA["now"] - W.KEEPALIVE_RETRY_SECS + 1)))
        self.assertTrue(W.keepalive_due(**dict(KA, last_try=KA["now"] - W.KEEPALIVE_RETRY_SECS)))

    def test_the_cap_pays_for_itself(self):
        # the arithmetic of the module docstring: CAP reads of the context
        # at $0.20 cost under a third of the $7.80 of extra write they save
        self.assertLess(W.KEEPALIVE_CAP * 0.20, 7.80 / 3)


class TestCompactDue(unittest.TestCase):
    def test_due_after_a_merge_over_the_size_when_warm(self):
        self.assertTrue(W.compact_due(**CO))

    def test_not_twice_for_the_same_merges(self):
        self.assertFalse(W.compact_due(**dict(CO, compacted_at=1)))
        self.assertTrue(W.compact_due(**dict(CO, merged=2, compacted_at=1, states=(S.MERGED,) * 2)))

    def test_not_at_or_under_150k(self):
        self.assertEqual(W.COMPACT_MIN_CONTEXT, 150000)
        self.assertFalse(W.compact_due(**dict(CO, context=150000)))

    def test_not_with_a_cold_cache(self):
        self.assertFalse(W.compact_due(**dict(CO, last_read=CO["now"] - W.CACHE_TTL_SECS)))
        self.assertFalse(W.compact_due(**dict(CO, last_read=0.0)))

    def test_not_while_a_slice_can_come_back(self):
        for open_state in (S.LANDING, S.VALIDATE, S.WAIT_PARENT, S.NEEDS_OWNER, S.REJECTED, S.STALE,
                           S.SNAPSHOT, S.SYNC, S.PUBLISH):
            self.assertFalse(W.compact_due(**dict(CO, states=(S.MERGED, open_state))), open_state)
        self.assertTrue(W.compact_due(**dict(CO, states=(S.MERGED, S.CLOSED))))
        self.assertFalse(W.compact_due(**dict(CO, states=())))


def line(**kw):
    return json.dumps(dict({"isSidechain": False}, **kw)) + "\n"


def usage(read, write=0, inp=2, side=False):
    return line(type="assistant", isSidechain=side, message={"usage": {
        "input_tokens": inp, "cache_read_input_tokens": read, "cache_creation_input_tokens": write}})


class TestContextTokens(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="fsm-warm-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d, ignore_errors=True))
        self.tx = self.d / "s.jsonl"

    def test_the_last_main_chain_request(self):
        self.tx.write_text(usage(1000) + usage(150000, 2000) + usage(9, side=True)
                           + line(type="user", message={"content": "x"}) + "not json\n")
        self.assertEqual(W.context_tokens(self.tx), 152002)

    def test_a_compact_since_the_last_request(self):
        self.tx.write_text(usage(250000) + line(type="system", subtype="compact_boundary",
                                                compactMetadata={"postTokens": 4100}))
        self.assertEqual(W.context_tokens(self.tx), 4100)

    def test_no_file_no_link_no_size(self):
        self.assertEqual(W.context_tokens(self.d / "none.jsonl"), 0)
        self.assertEqual(W.context_tokens(None), 0)
        real = self.d / "real.jsonl"
        real.write_text(usage(90000))
        os.symlink(real, self.tx)
        self.assertEqual(W.context_tokens(self.tx), 0)


class FakeRun:
    def __init__(self, recs=()):
        self.recs = list(recs)

    def records(self):
        return list(self.recs)

    def append(self, rtype, **kw):
        self.recs.append(dict(kw, type=rtype))


class FakeDocker:
    def __init__(self, code=0, output=""):
        self.code, self.output, self.calls = code, output, []

    def exec(self, name, cmd, user=None, timeout_secs=120):
        self.calls.append((name, list(cmd), user, timeout_secs))
        return self.code, self.output


OK_LINE = ('FSM_WARM {"kind": "keepalive", "exit": 0, "error": false, "input": 3, '
           '"cache_read": 199800, "cache_write": 197, "output": 4}')


class TestWarmer(unittest.TestCase):
    def warmer(self, recs=(), docker=None, stopped=None):
        self.logs = []
        return W.Warmer(FakeRun(recs), docker or FakeDocker(0, OK_LINE), "cfg-owner-900",
                        lambda: None, self.logs.append, stopped=stopped)

    def test_counts_are_rebuilt_from_records(self):
        recs = [{"type": "owner_turn_end", "ts": "2026-12-21T10:00:00Z"},
                {"type": W.RECORD, "kind": "keepalive", "ok": True, "ts": "2026-12-21T10:50:00Z",
                 "context": 200000},
                {"type": W.RECORD, "kind": "keepalive", "ok": False, "ts": "2026-12-21T11:40:00Z"},
                {"type": W.RECORD, "kind": "compact", "ok": False, "merged": 2,
                 "ts": "2026-12-21T09:00:00Z"}]
        w = self.warmer(recs)
        self.assertEqual((w.count, w.compacted_at, w.context), (2, 2, 200000))
        self.assertEqual(w.last_read, W._ts("2026-12-21T10:50:00Z"))
        w = self.warmer(recs + [{"type": "owner_turn_end", "ts": "2026-12-21T12:00:00Z"}])
        self.assertEqual(w.count, 0)          # a new wait

    def test_a_keepalive_is_counted_recorded_and_logged(self):
        w = self.warmer()
        w.last_read, w.context = 1.0, 200000
        self.assertTrue(w.tick(now=1.0 + W.KEEPALIVE_AFTER_SECS))
        w.join(5)
        self.assertEqual(w.count, 1)
        rec = [r for r in w.run.recs if r["type"] == W.RECORD]
        self.assertEqual([(r["kind"], r["ok"], r["usage"]["cache_read"]) for r in rec],
                         [("keepalive", True, 199800)])
        self.assertEqual(w.docker.calls[0][1], [OS.OWNER_TURN, "keepalive"])
        self.assertIn("owner keepalive: ok", self.logs[0])
        self.assertIn("cache_read=199800", self.logs[0])
        self.assertFalse(w.tick(now=1.0 + W.KEEPALIVE_AFTER_SECS + 1))   # not due again yet

    def test_the_context_is_the_last_request_not_the_sum(self):
        # a keep-alive whose tool call was stopped made two requests; its
        # usage is their sum. The context stays what the last turn left.
        out = ('FSM_WARM {"kind": "keepalive", "exit": 0, "error": false, "input": 6, '
               '"cache_read": 400000, "cache_write": 400, "output": 9}')
        w = self.warmer(docker=FakeDocker(0, out))
        w.last_read, w.context = 1.0, 200000
        w.tick(now=1.0 + W.KEEPALIVE_AFTER_SECS)
        w.join(5)
        self.assertEqual(w.context, 200000)
        self.assertEqual([r["context"] for r in w.run.recs], [200000])

    def test_a_cache_miss_ends_the_keepalives_of_the_wait(self):
        out = ('FSM_WARM {"kind": "keepalive", "exit": 0, "error": false, "input": 3, '
               '"cache_read": 18000, "cache_write": 182000, "output": 4}')
        w = self.warmer(docker=FakeDocker(0, out))
        w.last_read, w.context = 1.0, 200000
        w.tick(now=1.0 + W.KEEPALIVE_AFTER_SECS)
        w.join(5)
        self.assertEqual(w.count, W.KEEPALIVE_CAP)
        self.assertIn("cache miss (cache_write=182000)", self.logs[-1])
        self.assertFalse(w.tick(now=w.last_read + W.KEEPALIVE_AFTER_SECS))
        self.assertEqual(len(w.docker.calls), 1)
        # rebuilt from the record after a restart
        w2 = self.warmer(w.run.recs)
        self.assertEqual(w2.count, W.KEEPALIVE_CAP)
        # a turn starts a new wait
        w2.turn_ended(now=5.0)
        self.assertEqual(w2.count, 0)
        self.assertFalse(W.missed({"cache_write": W.KEEPALIVE_MISS_TOKENS}))

    def test_a_compact_without_its_boundary_is_not_a_compact(self):
        out = ('FSM_WARM {"kind": "compact", "exit": 0, "error": false, "input": 0, '
               '"cache_read": 0, "cache_write": 0, "output": 0}')
        w = self.warmer(docker=FakeDocker(0, out))
        w.last_read, w.context = 100.0, 200001
        res = w.compact_if_due(1, (S.MERGED,), now=101.0)
        self.assertFalse(res["ok"])
        self.assertEqual((w.context, w.last_read), (200001, 100.0))

    def test_a_failure_is_counted_and_never_raises(self):
        w = self.warmer(docker=FakeDocker(1, "rate limit\n"))
        w.last_read, w.context = 1.0, 200000
        w.tick(now=1.0 + W.KEEPALIVE_AFTER_SECS)
        w.join(5)
        self.assertEqual((w.count, w.last_read), (1, 1.0))
        self.assertIn("owner keepalive: failed", self.logs[0])

    def test_busy_or_no_session_is_not_a_call(self):
        for code in (OS.TURN_BUSY, OS.WARM_NO_SESSION):
            w = self.warmer(docker=FakeDocker(code, ""))
            w.last_read, w.context = 1.0, 200000
            w.tick(now=1.0 + W.KEEPALIVE_AFTER_SECS)
            w.join(5)
            self.assertEqual(w.count, 0)
            self.assertEqual([r for r in w.run.recs if r["type"] == W.RECORD], [])

    def test_off_means_no_call(self):
        os.environ["CFGMS_FSM_OWNER_KEEPALIVE"] = "0"
        os.environ["CFGMS_FSM_OWNER_COMPACT"] = "0"
        try:
            w = self.warmer()
        finally:
            del os.environ["CFGMS_FSM_OWNER_KEEPALIVE"], os.environ["CFGMS_FSM_OWNER_COMPACT"]
        w.last_read, w.context = 1.0, 200000
        self.assertFalse(w.tick(now=1.0 + W.KEEPALIVE_AFTER_SECS))
        self.assertIsNone(w.compact_if_due(1, (S.MERGED,), now=2.0))
        self.assertEqual(w.docker.calls, [])

    def test_a_stopped_run_starts_and_records_nothing(self):
        stop = threading.Event()
        stop.set()
        w = self.warmer(stopped=stop)
        w.last_read, w.context = 1.0, 200000
        self.assertFalse(w.tick(now=1.0 + W.KEEPALIVE_AFTER_SECS))
        self.assertEqual(w.docker.calls, [])

    def test_compact_once_per_merge_count(self):
        out = ('FSM_WARM {"kind": "compact", "exit": 1, "error": true, "input": 0, "cache_read": 0,'
               ' "cache_write": 0, "output": 0}')
        w = self.warmer(docker=FakeDocker(1, out))
        w.last_read, w.context = 100.0, 200001
        res = w.compact_if_due(1, (S.MERGED,), now=101.0)
        self.assertFalse(res["ok"])
        self.assertIsNone(w.compact_if_due(1, (S.MERGED,), now=102.0))   # not tried again
        self.assertEqual(len(w.docker.calls), 1)
        self.assertEqual(w.docker.calls[0][1], [OS.OWNER_TURN, "compact"])
        rec = [r for r in w.run.recs if r["type"] == W.RECORD]
        self.assertEqual([(r["kind"], r["ok"], r["merged"]) for r in rec], [("compact", False, 1)])


class TestRunWarm(unittest.TestCase):
    def test_numbers_only_from_the_warm_line(self):
        out = ("FSM_WARM not json\n" + OK_LINE
               + '\nFSM_WARMX {"cache_read": 5}\nsome text "error": false\n')
        res = OS.run_warm(FakeDocker(0, out), "cfg-owner-900", "keepalive")
        self.assertTrue(res["ok"])
        self.assertEqual(res["usage"]["cache_read"], 199800)

    def test_a_line_that_does_not_say_no_error_is_not_ok(self):
        for out in ("", 'FSM_WARM {"kind": "keepalive", "cache_read": 1}',
                    'FSM_WARM {"error": 0, "cache_read": true}'):
            res = OS.run_warm(FakeDocker(0, out), "cfg-owner-900", "keepalive")
            self.assertFalse(res["ok"], out)
        # a boolean is not a number
        self.assertNotIn("cache_read", OS.parse_warm_line('FSM_WARM {"error": false, "cache_read": true}'))

    def test_only_the_two_words(self):
        with self.assertRaises(ValueError):
            OS.run_warm(FakeDocker(), "cfg-owner-900", "keepalive; rm")
        d = FakeDocker(0, OK_LINE)
        OS.run_warm(d, "cfg-owner-900", "compact")
        self.assertEqual(d.calls, [("cfg-owner-900", [OS.OWNER_TURN, "compact"], "agent",
                                    OS.WARM_EXEC_SECS["compact"])])

    def test_exec_error_is_a_failed_call(self):
        class Broken(FakeDocker):
            def exec(self, *a, **k):
                raise OSError("no docker")
        res = OS.run_warm(Broken(), "cfg-owner-900", "keepalive")
        self.assertFalse(res["ok"])
        self.assertIn("OSError", res["error"])

    def test_the_limits_match_the_script(self):
        turn = (Path(__file__).resolve().parents[2] / "devcontainer" / "fsm-owner-turn.sh").read_text()
        self.assertIn("\nFOT_KEEPALIVE_LIMIT_MIN=1\n", turn)
        self.assertIn("\nFOT_COMPACT_LIMIT_MIN=5\n", turn)
        self.assertIn(f"\nFOT_NO_SESSION={OS.WARM_NO_SESSION}\n", turn)
        self.assertEqual(OS.WARM_EXEC_SECS, {"keepalive": 1 * 60 + OS.EXEC_GRACE_SECS,
                                             "compact": 5 * 60 + OS.EXEC_GRACE_SECS})
        # a turn waits for a running keep-alive little more than its minute
        self.assertLessEqual(W.KEEPALIVE_JOIN_SECS, 90)


if __name__ == "__main__":
    unittest.main()
