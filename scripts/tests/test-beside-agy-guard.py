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


class Sandbox(unittest.TestCase):
    """No test reaches the real agy, ollama, codex or podman, or the real login (see test-beside-review.py)."""

    def test_the_first_agy_ollama_codex_and_podman_on_the_path_are_the_guard_commands(self):
        import shutil
        for name in ("agy", "ollama", "codex", "podman"):
            self.assertEqual(shutil.which(name), os.path.join(tb.GUARD_BIN, name))
        self.assertEqual(subprocess.run(["agy", "usage"], capture_output=True).returncode, 97)
        open(tb.GUARD_LOG, "w").close()   # this test ran one on purpose: its own line is not a failure of the next test

    def test_home_is_not_the_home_of_the_account(self):
        self.assertNotEqual(os.environ["HOME"], tb.REAL_HOME)

    def test_a_wrapper_has_stand_ins_for_the_agy_command_and_home_even_when_a_test_names_none(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("WRAP_")}
        code = tb.wrapper_source("print(br.agy_binary(), br.agy_login_home())\n")
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env).stdout
        self.assertIn(os.path.join(tb.WRAP_DIR, "no-agy"), out)
        self.assertIn(os.path.join(tb.WRAP_DIR, "no-home"), out)
        self.assertNotIn(tb.REAL_HOME, out)
        self.assertFalse(os.path.exists(os.path.join(tb.WRAP_DIR, "no-agy")))


class ProxyCount(unittest.TestCase):
    """The proxy file as the host reads it (the behaviour of the proxy itself is in test-beside-proxy-limits.py)."""

    def test_only_the_model_path_is_counted(self):
        self.assertEqual(bp.MODEL_CALL_PATHS, {"/v1internal:streamGenerateContent"})

    def test_a_bad_proxy_file_is_budget_unknown(self):
        import tempfile
        d = tempfile.mkdtemp()
        open(os.path.join(d, bu.PROXY_USE), "w").write("{x")
        with self.assertRaises(bu.Unknown):
            bu.work_usage(d)
        open(os.path.join(d, bu.PROXY_USE), "w").write(json.dumps({"model_calls": -1, "prompt_tokens": 4}))
        with self.assertRaises(bu.Unknown):
            bu.work_usage(d)

    def test_the_larger_of_the_container_and_the_proxy_counts(self):
        import tempfile
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "out"))
        json.dump({"turns": 3, "tokens_prompt": 5000}, open(os.path.join(d, "out", "usage.json"), "w"))
        json.dump({"model_calls": 7, "prompt_tokens": 2000}, open(os.path.join(d, bu.PROXY_USE), "w"))
        self.assertEqual(bu.work_usage(d), (7, 5000))
        json.dump({"model_calls": 1, "prompt_tokens": 20000}, open(os.path.join(d, bu.PROXY_USE), "w"))
        self.assertEqual(bu.work_usage(d), (3, 20000))

    def test_the_refusal_of_the_proxy_is_read_from_its_file(self):
        import tempfile
        d = tempfile.mkdtemp()
        self.assertEqual(bu.proxy_refusal(d), "")
        for body, want in (({"budget_refused": True, "quota_refused": ""}, "budget_reached"),
                           ({"budget_refused": False, "quota_refused": "weekly_9_percent_left"}, "quota_low"),
                           ({"budget_refused": False, "quota_refused": ""}, "")):
            json.dump(body, open(os.path.join(d, bu.PROXY_USE), "w"))
            self.assertEqual(bu.proxy_refusal(d), want)
        open(os.path.join(d, bu.PROXY_USE), "w").write("{x")
        self.assertEqual(bu.proxy_refusal(d), "")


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
        self.h.env.update({"LANG": "C.UTF-8", "SSH_CONNECTION": "1 2 3 4", "SECRET_FOR_TEST": "x"})   # the same on every machine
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
        m, rec = self.record(self.run_cmd("agy", env={"WRAP_AGY_BIN": os.path.join(self.tmp, "nope")}))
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
        # the proxy saw 9 model calls and 100000 prompt tokens; the container reported 4 turns and 1000 tokens
        wrap = os.path.join(self.tmp, "wrap_proxy.py")
        open(wrap, "w").write(tb.wrapper_source("import json\n"
                                                "orig = br.run_container\n"
                                                "def rc(*a, **k):\n"
                                                "    code = orig(*a, **k)\n"
                                                "    json.dump({'model_calls': 9, 'prompt_tokens': 100000}, open(os.path.join(a[10], bu.PROXY_USE), 'w'))\n"
                                                "    return code\n"
                                                "br.run_container = rc\n"
                                                "sys.exit(br.main(sys.argv[1:]))\n"))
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
        json.dump({"model_calls": 9, "prompt_tokens": 100000}, open(os.path.join(work, bu.PROXY_USE), "w"))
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

    def test_the_proxy_is_started_with_the_reservation_of_the_run(self):
        # what is reserved for the run (BUDGET) is what the proxy is told: calls and prompt tokens
        work = os.path.join(self.tmp, "w2")
        os.makedirs(os.path.join(work, "sock"))
        open(os.path.join(work, "sock", "p.sock"), "w").close()
        seen = {}

        class Dummy:
            def poll(self):
                return None

        def popen(argv, **k):
            seen["argv"] = argv
            return Dummy()
        keep = (br.subprocess.run, br.subprocess.Popen, list(br.BUDGET))
        br.subprocess.run = lambda *a, **k: None
        br.subprocess.Popen = popen
        br.BUDGET[:] = [33, 444444]
        try:
            self.assertIsNone(br.start_proxy(work, "/nowhere/login", "m"))
        finally:
            br.subprocess.run, br.subprocess.Popen = keep[0], keep[1]
            br.BUDGET[:] = keep[2]
            br.PROXY["proc"] = None
        argv = seen["argv"]
        self.assertEqual(argv[argv.index("--max-calls") + 1], "33")
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "444444")
        self.assertEqual(argv[argv.index("--use") + 1], os.path.join(work, bu.PROXY_USE))

    def wrap_after_run(self, proxy_file, scenario):
        """A start of agy where the proxy file says what the proxy did during the run."""
        self.h.scenario(scenario)
        wrap = os.path.join(self.tmp, "wrap_after.py")
        open(wrap, "w").write(tb.wrapper_source("import json\n"
                                                "orig = br.run_container\n"
                                                "def rc(*a, **k):\n"
                                                "    code = orig(*a, **k)\n"
                                                "    json.dump(%r, open(os.path.join(a[10], bu.PROXY_USE), 'w'))\n"
                                                "    return code\n"
                                                "br.run_container = rc\n"
                                                "sys.exit(br.main(sys.argv[1:]))\n" % (proxy_file,)))
        argv = [sys.executable, "-I", wrap, "123", "--role", "acceptance-review", "--provider", "agy", "--model", "gemini-x",
                "--role-prompt", os.path.join(self.tmp, "role.md")]
        p = subprocess.run(argv, env=self.h.env, capture_output=True, text=True, timeout=60)
        return self.h.load_record(p.stdout)[1]

    def test_a_run_the_proxy_stopped_for_its_budget_ends_budget_reached(self):
        rec = self.wrap_after_run({"model_calls": 3, "prompt_tokens": 900, "budget_refused": True, "quota_refused": ""}, "none")
        self.assertEqual((rec["verdict"], rec["reason"]), ("NO_VERDICT", "budget_reached"))
        self.assertEqual(rec["use"]["requests"], 3)

    def test_a_run_the_proxy_stopped_for_the_quota_ends_quota_low(self):
        rec = self.wrap_after_run({"model_calls": 3, "prompt_tokens": 900, "budget_refused": False,
                                   "quota_refused": "weekly_9_percent_left"}, "none")
        self.assertEqual((rec["verdict"], rec["reason"]), ("NO_VERDICT", "quota_low"))

    def test_a_run_that_still_gave_an_answer_keeps_its_verdict(self):
        rec = self.wrap_after_run({"model_calls": 3, "prompt_tokens": 900, "budget_refused": True, "quota_refused": ""}, "good")
        self.assertEqual(rec["verdict"], "FAIL")

    def test_no_variable_names_the_agy_command_or_home_or_the_proxy_trace(self):
        src = open(os.path.join(th.SCRIPTS, "beside_review.py")).read()
        for name in ("CFGMS_BESIDE_AGY_BIN", "CFGMS_BESIDE_AGY_HOME", "CFGMS_BESIDE_PROXY_TRACE"):
            self.assertNotIn(name, src)
        # behaviour: a variable of that name changes nothing (the stand-in is named only through the wrapper)
        m, rec = self.record(self.run_cmd("agy", env={"CFGMS_BESIDE_AGY_BIN": os.path.join(self.tmp, "nope"),
                                                     "CFGMS_BESIDE_AGY_HOME": os.path.join(self.tmp, "elsewhere")}))
        self.assertEqual(rec["verdict"], "FAIL")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "elsewhere")))

    def wrap_failing(self, which):
        wrap = os.path.join(self.tmp, "wrap_fail.py")
        open(wrap, "w").write(tb.wrapper_source("import errno\n"
                                                "which = %r\n"
                                                "real_write, real_add = bu._write, bu._add_nolock\n"
                                                "def w(path, data):\n"
                                                "    if which == 'reserve' and '.runs' in path:\n"
                                                "        raise OSError(errno.ENOSPC, 'No space left on device')\n"
                                                "    return real_write(path, data)\n"
                                                "def a(*x):\n"
                                                "    if which == 'finish':\n"
                                                "        raise OSError(errno.ENOSPC, 'No space left on device')\n"
                                                "    return real_add(*x)\n"
                                                "bu._write, bu._add_nolock = w, a\n"
                                                "sys.exit(br.main(sys.argv[1:]))\n" % (which,)))
        argv = [sys.executable, "-I", wrap, "123", "--role", "acceptance-review", "--provider", "ollama",
                "--model", "glm-5.3-flash:cloud", "--role-prompt", os.path.join(self.tmp, "role.md")]
        return subprocess.run(argv, env=self.h.env, capture_output=True, text=True, timeout=60)

    def test_a_full_disk_at_the_reservation_is_a_named_refusal_with_the_way_out(self):
        p = self.wrap_failing("reserve")
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("BESIDE_REFUSED:123:budget_unknown reason=io_enospc way_out:", p.stdout)
        self.assertIn("Free disk space", p.stdout)
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(self.runs(), [])

    def test_a_full_disk_at_the_end_of_a_run_is_named_in_the_record_and_is_no_traceback(self):
        p = self.wrap_failing("finish")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        rec = self.h.load_record(p.stdout)[1]
        self.assertIn("budget_unknown reason=io_enospc way_out:", rec["budget"])

    def test_an_oserror_in_reserve_finish_settle_add_and_rebuild_is_unknown_with_the_reason(self):
        blocker = os.path.join(self.tmp, "afile")
        open(blocker, "w").write("x")
        root = os.path.join(blocker, "usage")   # a folder below a file: every write fails with an OSError
        limits = bu.parse_spec(None)
        calls = (lambda: bu.reserve(root, "ollama", "m", limits, "r1", "/w"),
                 lambda: bu.finish(root, "r1", "ollama", "m", (1, 1, 1)),
                 lambda: bu.settle_dead(root),
                 lambda: bu.add(root, "ollama", "m", 1, 1, 1),
                 lambda: bu.rebuild(root, self.state))
        for call in calls:
            with self.assertRaises(bu.Unknown) as cm:
                call()
            self.assertTrue(str(cm.exception).startswith("io_"), str(cm.exception))

    def test_sums_gone_names_the_repair_and_the_repair_adds_the_month_up_again(self):
        m, rec = self.record(self.run_cmd("ollama", "glm-5.3-flash:cloud"))
        day, month = bu.read(self.usage, "ollama", "glm-5.3-flash:cloud")
        want = (month["runs"], month["requests"], month["prompt_tokens"], month["completion_tokens"])
        self.assertEqual(want[0], 1)
        pdir = bu.provider_dir(self.usage, "ollama")
        for n in os.listdir(pdir):
            if n.startswith("month-"):
                os.unlink(os.path.join(pdir, n))
        p = self.run_cmd("ollama", "glm-5.3-flash:cloud")
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("BESIDE_REFUSED:123:budget_unknown reason=sums_gone way_out:", p.stdout)
        self.assertIn("agent-dispatch.sh beside-review --budget --rebuild", p.stdout)
        routing = os.path.join(self.tmp, "r.yaml")
        open(routing, "w").write("segments:\n  acceptance-review: { model: sonnet }\n")
        q = subprocess.run([sys.executable, "-I", tb.WRAPPER, "--budget", "--rebuild", "--routing", routing],
                           env=self.h.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(q.returncode, 0, q.stderr)
        self.assertIn("rebuilt from the records: 1 runs added up, 0 records skipped", q.stdout)
        day2, month2 = bu.read(self.usage, "ollama", "glm-5.3-flash:cloud")
        self.assertEqual((month2["runs"], month2["requests"], month2["prompt_tokens"], month2["completion_tokens"]), want)
        self.assertEqual(bu.read_provider(self.usage, "ollama")[1]["runs"], 1)
        self.assertEqual(self.record(self.run_cmd("ollama", "glm-5.3-flash:cloud"))[1]["verdict"], "FAIL")

    def test_a_rebuild_never_makes_a_sum_smaller_and_skips_what_it_cannot_read(self):
        bu.add(self.usage, "ollama", "glm-5.3-flash:cloud", 500, 9000, 10)
        d = os.path.join(self.state, "1", "a" * 40)
        os.makedirs(d)
        day = bu.today()
        name = day.replace("-", "") + "T010101Z-1-aa.json"
        json.dump({"provider": "ollama", "model": "glm-5.3-flash:cloud", "use": {"requests": 2, "prompt_tokens": 30, "completion_tokens": 4}},
                  open(os.path.join(d, name), "w"))
        open(os.path.join(d, day.replace("-", "") + "T010102Z-1-bb.json"), "w").write("{x")
        self.assertEqual(bu.rebuild(self.usage, self.state), (1, 1))
        self.assertEqual(bu.read(self.usage, "ollama", "glm-5.3-flash:cloud")[0]["requests"], 500)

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
