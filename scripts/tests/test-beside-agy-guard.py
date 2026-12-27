#!/usr/bin/env python3
"""
Tests: the usage guard for the agy provider of the reviewer that runs beside Claude.

  scripts/beside_usage.py   agy_may_start: the quota rule for the Gemini group
  scripts/beside_review.py  agy_check (the PROVIDER_CHECKS hook), the proxy count in the sums, a killed run
  scripts/beside_proxy.py   the model call is counted when the request COMES (a killed run counts)

No real agy and no model is called: `agy usage` is a stand-in executable that prints what a test puts in
usage.txt. The sums go to a folder of the test run, never to the home of the account.

Run: python3 scripts/tests/test-beside-agy-guard.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


th = load("test_beside_host", os.path.join(HERE, "test-beside-host.py"))
tb, br, bu = th.tb, th.br, th.br.bu
import beside_proxy as bp  # noqa: E402

HealthyText = ("Gemini Models\tWeekly Limit Remaining\t{w}%\t2026-12-30T17:21:18Z\n"
               "Gemini Models\tFive Hour Limit Remaining\t{f}%\t2026-12-27T18:12:26Z\n"
               "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
               "Claude and GPT models\tFive Hour Limit Remaining\t100%\t\n")


class Parse(unittest.TestCase):
    def ok(self, text):
        return bu.agy_may_start(text)[0]

    def test_the_limits_are_30_weekly_and_25_five_hour_for_the_gemini_group(self):
        self.assertTrue(self.ok(HealthyText.format(w=96, f=85)))
        self.assertTrue(self.ok(HealthyText.format(w=30, f=25)))
        self.assertEqual(bu.agy_may_start(HealthyText.format(w=29, f=85)), (False, "weekly_29_percent_left"))
        self.assertEqual(bu.agy_may_start(HealthyText.format(w=96, f=24)), (False, "five_hour_24_percent_left"))
        self.assertFalse(self.ok(HealthyText.format(w=0, f=0)))

    def test_the_other_group_does_not_count(self):
        text = HealthyText.format(w=96, f=85).replace("Claude and GPT models\tWeekly Limit Remaining\t100%", "Claude and GPT models\tWeekly Limit Remaining\t1%")
        self.assertTrue(self.ok(text))

    def test_unreadable_unknown_or_missing_is_no_start(self):
        good = HealthyText.format(w=96, f=85)
        for text in ("", "\n", "Please sign in", good.replace("Gemini Models", "Other Models"),
                     good.replace("Weekly Limit Remaining", "Monthly Limit Remaining"),
                     good.replace("96%", "lots"), good.replace("96%", "101%"), good.replace("96%", "-5%"),
                     good.replace("85%", ""), good + good.splitlines()[0] + "\n", None):
            self.assertFalse(self.ok(text), repr(text))
        self.assertFalse(self.ok("\n".join(good.splitlines()[1:])))   # no weekly line
        self.assertFalse(self.ok("\n".join(good.splitlines()[:1])))   # no five-hour line


class ProxyCount(unittest.TestCase):
    def test_a_model_call_is_counted_and_written_when_it_comes(self):
        import tempfile
        d = tempfile.mkdtemp()
        use = os.path.join(d, "proxy-use.json")
        st = bp.Stats(os.path.join(d, "stats.json"), use)
        self.assertFalse(os.path.exists(use))
        st.count_call(4000)
        self.assertEqual(json.load(open(use)), {"model_calls": 1, "request_bytes": 4000})
        st.count_call(2000)
        self.assertEqual(json.load(open(use)), {"model_calls": 2, "request_bytes": 6000})
        self.assertEqual(bu.proxy_usage(d), (2, 1500))   # bytes / 4 = the prompt tokens, an estimate
        import shutil
        shutil.rmtree(d)

    def test_the_proxy_counts_in_its_handler_after_the_body_check_and_before_the_forward(self):
        import inspect
        src = inspect.getsource(bp.handle)
        self.assertEqual(src.count("count_call"), 1)
        self.assertLess(src.index("body_refusal"), src.index("count_call"))
        self.assertLess(src.index("count_call"), src.index("connect_upstream()"))

    def test_only_the_model_path_is_counted(self):
        self.assertEqual(bp.MODEL_CALL_PATHS, {"/v1internal:streamGenerateContent"})

    def test_a_bad_proxy_file_is_budget_unknown(self):
        import tempfile
        d = tempfile.mkdtemp()
        open(os.path.join(d, bu.PROXY_USE), "w").write("{x")
        with self.assertRaises(bu.Unknown):
            bu.work_usage(d)
        open(os.path.join(d, bu.PROXY_USE), "w").write(json.dumps({"model_calls": -1, "request_bytes": 4}))
        with self.assertRaises(bu.Unknown):
            bu.work_usage(d)

    def test_the_larger_of_the_container_and_the_proxy_counts(self):
        import tempfile
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "out"))
        json.dump({"turns": 3, "tokens_prompt": 5000}, open(os.path.join(d, "out", "usage.json"), "w"))
        json.dump({"model_calls": 7, "request_bytes": 8000}, open(os.path.join(d, bu.PROXY_USE), "w"))
        self.assertEqual(bu.work_usage(d), (7, 5000))
        json.dump({"model_calls": 1, "request_bytes": 80000}, open(os.path.join(d, bu.PROXY_USE), "w"))
        self.assertEqual(bu.work_usage(d), (3, 20000))


class Host(th.HostBase):
    def setUp(self):
        super().setUp()
        self.usage = os.path.join(self.tmp, "usage")

    def usage_text(self, text=None, rc=None):
        if text is not None:
            open(os.path.join(self.stand, "usage.txt"), "w").write(text)
        if rc is not None:
            open(os.path.join(self.stand, "usage.rc"), "w").write(str(rc))

    def refused(self, p):
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("BESIDE_REFUSED:123:provider_not_ready:", p.stdout)
        self.assertEqual(self.runs(), [])          # no container
        self.assertEqual(self.proxy_starts(), 0)   # no proxy

    def test_a_good_quota_starts_the_run_and_the_check_is_two_agy_usage_calls(self):
        m, rec = self.record(self.run_cmd("agy"))
        self.assertEqual([c["argv"] for c in self.host_agy_calls()], [["usage"], ["usage"]])   # before the start and with the slot
        self.assertEqual(sorted(self.host_agy_calls()[0]["env"]), ["HOME", "LANG", "PATH", "SSH_CONNECTION"])   # the small environment
        self.assertEqual(len(self.runs()), 1)

    def test_a_low_weekly_or_five_hour_quota_is_no_start(self):
        self.usage_text(HealthyText.format(w=29, f=85))
        p = self.run_cmd("agy")
        self.refused(p)
        self.assertIn("weekly_29_percent_left", p.stdout)
        self.usage_text(HealthyText.format(w=96, f=24))
        p = self.run_cmd("agy")
        self.refused(p)
        self.assertIn("five_hour_24_percent_left", p.stdout)

    def test_an_error_or_an_unreadable_answer_is_no_start(self):
        self.usage_text("Please sign in\n")
        self.refused(self.run_cmd("agy"))
        self.usage_text(HealthyText.format(w=96, f=85), rc=1)
        self.refused(self.run_cmd("agy"))
        os.unlink(os.path.join(self.stand, "usage.rc"))
        self.usage_text(HealthyText.format(w=96, f=85).replace("Gemini Models", "Other"))
        self.refused(self.run_cmd("agy"))

    def test_a_command_that_cannot_run_is_no_start(self):
        os.chmod(os.path.join(self.stand, "agy"), 0o644)   # exists, cannot be started
        self.refused(self.run_cmd("agy"))

    def test_a_missing_command_ends_the_run_by_the_mounts_not_by_the_check(self):
        m, rec = self.record(self.run_cmd("agy", env={"CFGMS_BESIDE_AGY_BIN": os.path.join(self.tmp, "nope")}))
        self.assertEqual(rec["reason"], "cli_unavailable")

    def test_the_check_does_not_touch_the_other_providers(self):
        self.usage_text(HealthyText.format(w=1, f=1))
        m, rec = self.record(self.run_cmd("ollama", "glm-5.3-flash:cloud"))
        self.assertEqual(self.host_agy_calls(), [])
        self.assertEqual(rec["provider"], "ollama")

    def test_a_good_agy_run_counts_in_the_sums_of_its_provider_and_model(self):
        self.record(self.run_cmd("agy", "gemini-4-hydrogen-low"))
        day, month = bu.read(self.usage, "agy", "gemini-4-hydrogen-low")
        self.assertEqual((day["requests"], day["prompt_tokens"]), (4, 1000))   # the stand-in container reports 4 turns, 1000 tokens
        self.assertEqual(month["runs"], 1)
        self.assertEqual(bu.read_provider(self.usage, "agy")[0]["requests"], 4)

    def test_the_proxy_count_of_a_finished_run_replaces_the_smaller_count_of_its_container(self):
        # the proxy saw 9 model calls and 400000 bytes (100000 tokens); the container reported 4 turns and 1000 tokens
        wrap = os.path.join(self.tmp, "wrap_proxy.py")
        open(wrap, "w").write("import json, os, sys\n"
                              "sys.path.insert(0, %r)\n"
                              "import beside_review as br\nimport beside_usage as bu\n"
                              "bu.usage_root = lambda: os.environ['WRAP_USAGE_DIR']\n"
                              "orig = br.run_container\n"
                              "def rc(*a, **k):\n"
                              "    code = orig(*a, **k)\n"
                              "    json.dump({'model_calls': 9, 'request_bytes': 400000}, open(os.path.join(a[10], bu.PROXY_USE), 'w'))\n"
                              "    return code\n"
                              "br.run_container = rc\n"
                              "sys.exit(br.main(sys.argv[1:]))\n" % th.SCRIPTS)
        argv = [sys.executable, "-I", wrap, "123", "--role", "acceptance-review", "--provider", "agy", "--model", "gemini-x",
                "--role-prompt", os.path.join(self.tmp, "role.md")]
        p = subprocess.run(argv, env=self.h.env, capture_output=True, text=True, timeout=60)
        m, rec = self.h.load_record(p.stdout)
        self.assertEqual((rec["use"]["requests"], rec["use"]["prompt_tokens"]), (9, 100000))
        day, _ = bu.read(self.usage, "agy", "gemini-x")
        self.assertEqual((day["requests"], day["prompt_tokens"]), (9, 100000))

    def test_a_killed_agy_run_counts_the_calls_its_proxy_saw(self):
        # a run whose process is gone: no container file, no usage from the container, only what the proxy counted
        work = os.path.join(self.state, ".work", "dead1")
        os.makedirs(os.path.join(work, "proxy"))
        json.dump({"model_calls": 9, "request_bytes": 400000}, open(os.path.join(work, bu.PROXY_USE), "w"))
        os.makedirs(os.path.join(self.usage, ".runs"))
        json.dump({"provider": "agy", "model": "gemini-4-hydrogen-low", "pid": 2 ** 22 + 5, "start": "none", "work": work,
                   "reserved": [60, 2000000]}, open(os.path.join(self.usage, ".runs", "dead1.json"), "w"))
        open(os.path.join(work, ".run"), "w").write("x")
        keep = br.bu.usage_root
        br.bu.usage_root = lambda: self.usage
        try:
            self.assertTrue(br.sweep_work(self.state))
        finally:
            br.bu.usage_root = keep
        day, _ = bu.read(self.usage, "agy", "gemini-4-hydrogen-low")
        self.assertEqual((day["requests"], day["prompt_tokens"]), (9, 100000))
        self.assertEqual(os.listdir(os.path.join(self.usage, ".runs")), [])
        self.assertEqual(bu.read_provider(self.usage, "agy")[0]["requests"], 9)

    def test_the_proxy_count_survives_when_the_use_cannot_be_added(self):
        work = os.path.join(self.tmp, "w")
        os.makedirs(os.path.join(work, "proxy"))
        os.makedirs(os.path.join(work, "out"))
        for n in (bu.PROXY_USE, "other.txt"):
            open(os.path.join(work, n), "w").write("{}")
        br.strip_work(work)
        self.assertEqual(sorted(os.listdir(work)), ["out", bu.PROXY_USE])

    def test_the_proxy_gets_the_file_to_count_into(self):
        src = open(os.path.join(th.SCRIPTS, "beside_review.py")).read()
        self.assertIn('"--use", os.path.join(work, bu.PROXY_USE)', src)

    def test_a_variable_cannot_raise_the_agy_slots(self):
        self.assertEqual(br.PROVIDER_SLOTS["agy"], 1)
        keep = os.environ.get("CFGMS_BESIDE_SLOTS_AGY")
        os.environ["CFGMS_BESIDE_SLOTS_AGY"] = "5"
        try:
            self.assertEqual(br.slot_count("agy"), 1)
        finally:
            if keep is None:
                os.environ.pop("CFGMS_BESIDE_SLOTS_AGY")
            else:
                os.environ["CFGMS_BESIDE_SLOTS_AGY"] = keep

    def test_codex_stays_refused_and_the_guard_is_not_asked(self):
        m, rec = self.record(self.run_cmd("codex"))
        self.assertEqual(rec["reason"], "provider_not_released")
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.host_agy_calls(), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
