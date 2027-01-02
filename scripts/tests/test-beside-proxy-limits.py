#!/usr/bin/env python3
"""
Tests: the host proxy holds an agy run to what the host reserved for it (scripts/beside_proxy.py, RunLimits).

  1 each MODEL call is counted before it goes out, and written at once (a killed run counts)
  2 beyond the reserved calls, or the reserved prompt tokens (an estimate, corrected by the answer), a model call is
    refused with 429 and never reaches the model host
  3 the setup calls (loadCodeAssist and so on) have a small limit of their own
  4 for agy the percent left is asked again on the host after N model calls or M seconds; below the floor, or
    unreadable, no further model call goes out

The tests run the real proxy in this process against a real TLS server that stands in for the model host. `agy usage`
is a stand-in executable. No agy, no model, no network beyond 127.0.0.1.

Run: python3 scripts/tests/test-beside-proxy-limits.py
"""
import importlib.util
import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tpx = load("test_beside_proxy", os.path.join(HERE, "test-beside-proxy.py"))
bp, Upstream, LISTED = tpx.bp, tpx.Upstream, tpx.LISTED
SETUP = "/v1internal:loadCodeAssist"
HEALTHY = ("Gemini Models\tWeekly Limit Remaining\t96%\t2026-12-30T17:21:18Z\n"
           "Gemini Models\tFive Hour Limit Remaining\t85%\t2026-12-27T18:12:26Z\n")
LOW = HEALTHY.replace("96%", "12%")


class Limits(unittest.TestCase):
    setUp = tpx.ProxyTests.setUp
    tearDown = tpx.ProxyTests.tearDown
    write_login = tpx.ProxyTests.write_login
    start = tpx.ProxyTests.start
    call = tpx.ProxyTests.call
    stats = tpx.ProxyTests.stats

    def use(self):
        return json.load(open(os.path.join(self.tmp, "proxy-use.json")))

    def model_paths(self):
        return [x for x in Upstream.seen if x["path"].startswith(LISTED)]

    def quota_text(self, text):
        with open(os.path.join(self.stand, "usage.txt"), "w") as fh:
            fh.write(text)

    def quota_calls(self):
        path = os.path.join(self.stand, "hostagy.log")
        return [json.loads(x)["argv"] for x in open(path).read().splitlines()] if os.path.exists(path) else []

    # 1
    def test_a_model_call_is_counted_when_it_comes_and_written_at_once(self):
        self.start()
        self.assertEqual(self.call(body=b'{"a": "' + b"x" * 392 + b'"}')[0], 200)   # a body of 400 bytes
        self.assertEqual(self.use(), {"model_calls": 1, "prompt_tokens": 101, "budget_refused": False, "quota_refused": ""})
        self.call(body=b"{}")
        self.assertEqual(self.use()["model_calls"], 2)

    def test_what_is_not_a_model_call_is_not_counted_as_one(self):
        self.start()
        self.assertEqual(self.call(path=SETUP)[0], 200)
        self.assertEqual(self.call(method="GET")[0], 403)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "proxy-use.json")))

    def test_a_request_that_is_refused_before_the_model_is_not_counted(self):
        self.start()
        self.assertEqual(self.call(body=b"not json")[0], 403)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "proxy-use.json")))

    # 2
    def test_beyond_the_reserved_calls_a_model_call_is_refused_and_never_reaches_the_model(self):
        self.start(max_calls=2)
        self.assertEqual([self.call()[0] for _ in range(4)], [200, 200, 429, 429])
        self.assertEqual(len(self.model_paths()), 2)
        self.assertEqual(self.use()["model_calls"], 2)
        self.assertTrue(self.use()["budget_refused"])

    def test_beyond_the_reserved_prompt_tokens_a_model_call_is_refused(self):
        self.start(max_tokens=150)
        big = b'{"a": "' + b"x" * 392 + b'"}'   # 400 bytes: an estimate of 101 tokens
        self.assertEqual(self.call(body=big)[0], 200)
        self.assertEqual(self.call(body=big)[0], 429)
        self.assertEqual(len(self.model_paths()), 1)
        self.assertEqual(self.use()["prompt_tokens"], 101)
        self.assertTrue(self.use()["budget_refused"])

    def test_one_request_bigger_than_the_whole_reservation_is_refused(self):
        self.start(max_tokens=50)
        self.assertEqual(self.call(body=b'{"a": "' + b"x" * 392 + b'"}')[0], 429)
        self.assertEqual(self.model_paths(), [])

    def test_the_token_count_in_the_answer_replaces_the_estimate(self):
        Upstream.parts = (b'data: {"usageMetadata": {"promptTokenCount": 7}}\n\n',)
        try:
            self.start()
            self.assertEqual(self.call(body=b'{"a": "' + b"x" * 392 + b'"}')[0], 200)
        finally:
            Upstream.parts = None
        self.assertEqual(self.use()["prompt_tokens"], 7)

    def test_an_answer_without_a_count_keeps_the_estimate(self):
        self.start()
        self.call(body=b'{"a": "' + b"x" * 392 + b'"}')
        self.assertEqual(self.use()["prompt_tokens"], 101)

    # 3
    def test_the_setup_calls_have_a_limit_of_their_own(self):
        self.start(setup_max=2)
        self.assertEqual([self.call(path=SETUP)[0] for _ in range(3)], [200, 200, 429])
        self.assertEqual(self.call()[0], 200)   # a model call is not held by the setup limit
        self.assertEqual(self.stats()["refused"], 1)

    # 4
    def test_the_quota_is_asked_again_after_n_model_calls_and_a_low_one_stops_the_run(self):
        self.quota_text(HEALTHY)
        self.start(agy=True, recheck_calls=2)
        self.assertEqual([self.call()[0] for _ in range(3)], [200, 200, 200])
        self.assertEqual(self.quota_calls(), [["usage"]])    # asked once, before the third call
        self.quota_text(LOW)
        self.assertEqual(self.call()[0], 200)                # the next two calls are not asked
        self.assertEqual(self.call()[0], 429)                # asked again here: 12 percent is below the floor
        self.assertEqual(len(self.quota_calls()), 2)
        self.assertEqual(self.use()["quota_refused"], "weekly_12_percent_left")
        self.quota_text(HEALTHY)
        self.assertEqual(self.call()[0], 429)                # it stays stopped, and is not asked again
        self.assertEqual(len(self.quota_calls()), 2)
        self.assertEqual(len(self.model_paths()), 4)

    def test_the_quota_is_asked_again_after_m_seconds(self):
        self.quota_text(LOW)
        self.start(agy=True, recheck_calls=10 ** 6, recheck_seconds=0.3)
        self.assertEqual(self.call()[0], 200)                # not due yet
        self.assertEqual(self.quota_calls(), [])
        time.sleep(0.4)
        self.assertEqual(self.call()[0], 429)
        self.assertEqual(self.quota_calls(), [["usage"]])

    def test_a_quota_that_cannot_be_read_stops_the_run(self):
        self.quota_text("Please sign in\n")
        self.start(agy=True, recheck_calls=1)
        self.assertEqual(self.call()[0], 200)
        self.assertEqual(self.call()[0], 429)
        self.assertEqual(self.use()["quota_refused"], "usage_unreadable")

    def test_a_quota_check_that_raises_stops_the_run(self):
        def boom():
            raise RuntimeError("no")
        lim = bp.RunLimits("", 10, 10 ** 6, 5, boom, recheck_calls=1)
        self.assertEqual(lim.admit_model(10)[0], None)
        self.assertEqual(lim.admit_model(10), ("quota", 0))
        self.assertEqual(lim.quota_refused, "usage_unreadable")

    def test_without_agy_the_quota_is_not_asked(self):
        self.start(recheck_calls=1)
        self.assertEqual([self.call()[0] for _ in range(3)], [200, 200, 200])
        self.assertEqual(self.quota_calls(), [])

    def test_the_arguments_of_the_command_line_reach_the_limits(self):
        # the host starts the proxy with these arguments; none of them may be missing
        import argparse
        src = open(os.path.join(tpx.SCRIPTS, "beside_proxy.py")).read()
        for flag in ("--max-calls", "--max-tokens", "--setup-max", "--recheck-calls", "--recheck-seconds"):
            self.assertIn(flag, src)
        with self.assertRaises(SystemExit):
            bp.main(["serve", "--socket", "s", "--cert", "c", "--key", "k", "--login", "l", "--stats", "x"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
