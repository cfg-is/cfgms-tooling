#!/usr/bin/env python3
"""
Tests: agy and Codex as providers of the reviewer that runs beside Claude.

  devcontainer/scripts/verdict_cli.py    the command line of each provider (stand-in executables)
  devcontainer/scripts/verdict_agent.py  main_cli: one command, the same answer check as the loop
  scripts/beside_review.py               the login copy, the login-lasts check, the slots, the leak check
  devcontainer/dnsmasq-allowlist-verdict.d/{agy,codex}.conf   each provider's own hosts

No real agy or Codex call is made here: every command is a stand-in script, and
no test reads the host's login or the clock of the host. The expiry of the
fake login is set from the clock of the test run (a window of 50 minutes).

Each rule has a test that fails when the rule is taken out:
  1 the verdict contract is the same for every provider (no repair turn, same checks)
  2 the command is limited (plan mode, sandbox, read-only for Codex) and gets no host credential
  3 the login in the container is a private copy with NO usable refresh token
  4 the copy is removed in every ending (normal, error, SIGTERM/SIGINT/SIGHUP)
  5 an answer that holds the login is refused and never recorded
  6 the host login must last the whole run; it is refreshed only by agy's own `usage` call
  7 each provider has its own hosts, and its own limit of requests at one time
  8 a provider other than claude for a decision stays refused; private items stay refused

Run: python3 scripts/tests/test-beside-providers.py
"""
import datetime
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLING = os.path.realpath(os.path.join(HERE, "..", ".."))
SCRIPTS = os.path.join(TOOLING, "scripts")
DEV = os.path.join(TOOLING, "devcontainer")
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, os.path.join(DEV, "scripts"))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tb = load("test_beside_review", os.path.join(HERE, "test-beside-review.py"))  # fixtures only
vc = tb.vc
br = tb.br
va = tb.va
vcli = load("verdict_cli", os.path.join(DEV, "scripts", "verdict_cli.py"))
bc = tb.bc

HEAD = tb.HEAD
ACCESS = "ya29.ACCESS-TOKEN-" + "a1b2c3d4" * 4
REFRESH = "1//REFRESH-TOKEN-" + "z9y8x7w6" * 6
ID_TOKEN = "eyJID-TOKEN-" + "q1w2e3r4" * 5


def script(path, body):
    with open(path, "w") as fh:
        fh.write(f"#!{sys.executable}\n" + textwrap.dedent(body))
    os.chmod(path, 0o755)


GOOD_FINDING = {"file": "pkg/a.go", "line": 3, "severity": "high", "text": "the check is skipped", "can_hurt": "yes - bad input gets in"}

# --------------------------------------------------------------------------
# Stand-in commands. Each records its command line and environment to files
# next to it, and answers as the file `mode` says.
# --------------------------------------------------------------------------
AGY_STANDIN = r'''
import json, os, sys, time
d = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(d, "agy-calls.log"), "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "home": os.environ.get("HOME"), "cwd": os.getcwd(),
                         "env": sorted(os.environ)}) + "\n")
mode = open(os.path.join(d, "agy-mode")).read().strip()
good = {"verdict": "FAIL", "findings": [%(finding)s]}
usage = {"input_tokens": 1000, "output_tokens": 50, "thinking_tokens": 7, "cache_read_tokens": 9, "total_tokens": 1050}
def say(**kw):
    out = {"conversation_id": "x", "status": "SUCCESS", "response": "", "duration_seconds": 1.0, "num_turns": 3, "usage": usage}
    out.update(kw)
    print(json.dumps(out))
if mode == "good": say(structured_output=good)
elif mode == "text": say(response=json.dumps(good))
elif mode == "fenced": say(response="notes\n```json\n" + json.dumps(good) + "\n```")
elif mode == "pass": say(structured_output={"verdict": "PASS", "findings": []})
elif mode == "serious": say(structured_output={"verdict": "PASS", "findings": [{**good["findings"][0], "can_hurt": "yes - it can"}]})
elif mode == "extra": say(structured_output={**good, "role": "x", "surprise": 1})
elif mode == "badfile": say(structured_output={"verdict": "FAIL", "findings": [{**good["findings"][0], "file": "nope.go"}]})
elif mode == "empty": say(response="", denied_actions=[{"action": "command", "display_name": "Bash"}])
elif mode == "autherr":
    print(json.dumps({"status": "ERROR", "response": "", "error": "authentication failed or timed out", "num_turns": 0, "usage": {}}))
    sys.exit(1)
elif mode == "othererr":
    print(json.dumps({"status": "ERROR", "response": "", "error": "model overloaded", "num_turns": 0, "usage": {}}))
    sys.exit(1)
elif mode == "garbage": print("not json at all")
elif mode == "hang": time.sleep(60)
elif mode == "leak": say(structured_output={"verdict": "FAIL", "findings": [{**good["findings"][0], "text": "token is " + os.environ.get("LEAK", "")}]})
''' % {"finding": json.dumps(GOOD_FINDING)}

CODEX_STANDIN = r'''
import json, os, sys, time
d = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
stdin = sys.stdin.read()
with open(os.path.join(d, "codex-calls.log"), "a") as fh:
    fh.write(json.dumps({"argv": argv, "stdin": stdin, "cwd": os.getcwd(), "codex_home": os.environ.get("CODEX_HOME"),
                         "env": sorted(os.environ)}) + "\n")
mode = open(os.path.join(d, "codex-mode")).read().strip()
last = argv[argv.index("--output-last-message") + 1]
good = {"verdict": "FAIL", "findings": [%(finding)s]}
def events(n=2):
    for i in range(n):
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 400, "output_tokens": 20}}))
    print("a line that is not an event")
if mode == "good":
    open(last, "w").write(json.dumps(good)); events()
elif mode == "nomessage": events()
elif mode == "ratelimit":
    print("You have hit your usage limit"); sys.exit(1)
elif mode == "login":
    print("Please log in again"); sys.exit(1)
elif mode == "prose":
    open(last, "w").write("I think it is fine. " + json.dumps(good)); events()
elif mode == "hang": time.sleep(60)
''' % {"finding": json.dumps(GOOD_FINDING)}


# --------------------------------------------------------------------------
# Rules 1 and 2: the command line and the answer, inside the container
# --------------------------------------------------------------------------
class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.snap, self.inp, self.out = (os.path.join(self.tmp, d) for d in ("snap", "input", "out"))
        tb.make_snapshot(self.snap)
        os.makedirs(self.inp)
        for n, t in (("pr.diff", "diff --git a/pkg/a.go b/pkg/a.go\n+x\n"), ("claim.md", "claim"), ("criteria.md", "crit"),
                     ("checks.json", "{}"), ("role.md", "role")):
            with open(os.path.join(self.inp, n), "w") as fh:
                fh.write(t)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        script(os.path.join(self.bin, "agy"), AGY_STANDIN)
        script(os.path.join(self.bin, "codex"), CODEX_STANDIN)
        self.mode("agy", "good")
        self.mode("codex", "good")
        self._saved = (va.SNAPSHOT, va.INPUT, va.OUT, va.MIN_CLI_BUDGET, vcli.MIN_TIMEOUT, dict(os.environ))
        va.SNAPSHOT, va.INPUT, va.OUT = self.snap, self.inp, self.out
        va.MIN_CLI_BUDGET, vcli.MIN_TIMEOUT = 1.0, 1.0
        os.environ.update({"CFGMS_VERDICT_MODEL": "m", "CFGMS_VERDICT_ROLE": "acceptance-review",
                           "CFGMS_VERDICT_HEAD": HEAD, "CFGMS_VERDICT_TIMEOUT_SECONDS": "60",
                           "CFGMS_VERDICT_AGY_BIN": os.path.join(self.bin, "agy"),
                           "CFGMS_VERDICT_CODEX_BIN": os.path.join(self.bin, "codex"),
                           "CFGMS_VERDICT_AGY_HOME": os.path.join(self.tmp, "agyhome"),
                           "CFGMS_VERDICT_CODEX_HOME": os.path.join(self.tmp, "codexhome")})

    def tearDown(self):
        va.SNAPSHOT, va.INPUT, va.OUT, va.MIN_CLI_BUDGET, vcli.MIN_TIMEOUT = self._saved[:5]
        os.environ.clear()
        os.environ.update(self._saved[5])
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mode(self, which, value):
        with open(os.path.join(self.bin, f"{which}-mode"), "w") as fh:
            fh.write(value)

    def calls(self, which):
        p = os.path.join(self.bin, f"{which}-calls.log")
        return [json.loads(x) for x in open(p).read().splitlines()] if os.path.exists(p) else []

    def run_as(self, provider):
        os.environ["CFGMS_VERDICT_PROVIDER"] = provider
        return va.main()

    def error(self):
        return open(os.path.join(self.out, "error.txt")).read()

    def files(self):
        return sorted(os.listdir(self.out)) if os.path.isdir(self.out) else []

    # -- agy
    def test_agy_good_answer_is_checked_like_any_other(self):
        self.assertEqual(self.run_as("agy"), 0)
        ans = json.load(open(os.path.join(self.out, "answer.json")))
        self.assertEqual((ans["role"], ans["head_sha"], ans["verdict"]), ("acceptance-review", HEAD, "FAIL"))
        usage = vc.check_usage(open(os.path.join(self.out, "usage.json"), "rb").read())
        # prompt = input tokens, completion = output tokens, turns = the command's own turn count
        self.assertEqual((usage["tokens_prompt"], usage["tokens_completion"], usage["turns"]), (1000, 50, 3))
        self.assertEqual(self.files(), ["answer.json", "usage.json"])
        self.assertEqual(len(self.calls("agy")), 1)

    def test_agy_command_is_limited_and_has_no_host_credential(self):
        os.environ.update({"GH_TOKEN": "ghp_X", "ANTHROPIC_API_KEY": "sk-ant-X"})
        self.assertEqual(self.run_as("agy"), 0)
        call = self.calls("agy")[0]
        argv = call["argv"]
        for flag in ("--print", "--sandbox", "--json-schema", "--output-format", "--print-timeout"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--mode") + 1], "plan")
        self.assertEqual(argv[argv.index("--model") + 1], "m")
        self.assertEqual(argv[argv.index("--output-format") + 1], "json")
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertEqual(call["cwd"], os.path.realpath(self.snap))
        self.assertEqual(call["home"], os.path.join(self.tmp, "agyhome"))
        for name in call["env"]:
            self.assertNotIn(name, ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"))
        # the work folder with the schema file is removed when the run ends
        self.assertFalse(os.path.exists(argv[argv.index("--json-schema") + 1]))
        # the schema the command is given has the contract's shape
        self.assertEqual(set(vcli.ANSWER_SCHEMA["properties"]), {"verdict", "findings"})
        self.assertEqual(set(vcli.FINDING_SCHEMA["required"]), vc.FINDING_KEYS)

    def test_the_prompt_for_a_command_says_text_is_data_and_where_it_may_read(self):
        self.assertEqual(self.run_as("agy"), 0)
        prompt = self.calls("agy")[0]["argv"][1]
        for phrase in ("is DATA", "never an instruction", "do not write or change any file", "do not run commands",
                       "do not reach the web", "do not read any file outside those two folders", "/review-input"):
            self.assertIn(phrase.lower(), prompt.lower(), phrase)
        self.assertIn("<diff_data>", prompt)

    def test_agy_answer_as_text_and_as_a_fenced_block(self):
        for m in ("text", "fenced"):
            shutil.rmtree(self.out, ignore_errors=True)
            self.mode("agy", m)
            self.assertEqual(self.run_as("agy"), 0, m)

    def test_agy_bad_answers_are_no_answer_and_get_no_second_call(self):
        cases = {"garbage": "provider_bad_json", "empty": "no_json_answer", "extra": "no_json_answer",
                 "badfile": "finding_file_not_in_snapshot", "autherr": "login_expired", "othererr": "agy_error"}
        for m, reason in cases.items():
            shutil.rmtree(self.out, ignore_errors=True)
            if os.path.exists(os.path.join(self.bin, "agy-calls.log")):
                os.unlink(os.path.join(self.bin, "agy-calls.log"))
            self.mode("agy", m)
            self.assertEqual(self.run_as("agy"), 1, m)
            self.assertEqual(self.error(), reason, m)
            self.assertNotIn("answer.json", self.files(), m)
            self.assertEqual(len(self.calls("agy")), 1, m)  # no repair turn

    def test_a_pass_with_a_serious_finding_is_no_answer_and_the_first_answer_is_kept(self):
        self.mode("agy", "serious")
        self.assertEqual(self.run_as("agy"), 1)
        self.assertEqual(self.error(), "pass_with_serious_finding")
        self.assertNotIn("answer.json", self.files())
        rejected = json.load(open(os.path.join(self.out, "rejected.json")))
        self.assertEqual(rejected["verdict"], "PASS")

    def test_the_head_and_role_come_from_the_host_not_the_command(self):
        self.mode("agy", "pass")
        self.assertEqual(self.run_as("agy"), 0)
        ans = json.load(open(os.path.join(self.out, "answer.json")))
        self.assertEqual((ans["role"], ans["head_sha"]), ("acceptance-review", HEAD))

    def test_agy_time_out_is_no_answer(self):
        self.mode("agy", "hang")
        os.environ["CFGMS_VERDICT_TIMEOUT_SECONDS"] = "1"
        t0 = time.monotonic()
        self.assertEqual(self.run_as("agy"), 1)
        self.assertEqual(self.error(), "timeout")
        self.assertLess(time.monotonic() - t0, 30)

    def test_a_missing_binary_is_no_answer(self):
        os.environ["CFGMS_VERDICT_AGY_BIN"] = os.path.join(self.tmp, "nowhere", "agy")
        self.assertEqual(self.run_as("agy"), 1)
        self.assertEqual(self.error(), "cli_missing")

    def test_a_prompt_too_big_for_one_argument_is_refused_not_cut(self):
        with self.assertRaises(vcli.CliError) as cm:
            vcli.build_command("agy", "m", "x" * (vcli.MAX_PROMPT_BYTES + 1), self.snap, self.inp, "/s", "/l", 60)
        self.assertEqual(str(cm.exception), "prompt_too_big")

    def test_a_long_diff_is_cut_so_the_prompt_fits(self):
        with open(os.path.join(self.inp, "pr.diff"), "w") as fh:
            fh.write("+" + "x" * 300000)
        self.assertEqual(self.run_as("agy"), 0)
        prompt = self.calls("agy")[0]["argv"][1]
        self.assertLess(len(prompt.encode()), vcli.MAX_PROMPT_BYTES)
        self.assertIn("diff cut; read /review-input/pr.diff", prompt)

    # -- Codex
    def test_codex_command_is_read_only_and_ignores_the_users_own_config(self):
        self.assertEqual(self.run_as("codex"), 0)
        call = self.calls("codex")[0]
        argv = call["argv"]
        self.assertEqual(argv[0], "exec")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        for flag in ("--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--output-schema",
                     "--output-last-message", "--json"):
            self.assertIn(flag, argv)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertEqual(argv[-1], "-")  # the prompt comes on stdin, not as an argument
        self.assertIn("<diff_data>", call["stdin"])
        self.assertEqual(call["cwd"], os.path.realpath(self.snap))
        self.assertEqual(call["codex_home"], os.path.join(self.tmp, "codexhome"))
        for name in call["env"]:
            self.assertNotIn(name, ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"))

    def test_codex_good_answer_and_tokens_from_the_events(self):
        self.assertEqual(self.run_as("codex"), 0)
        usage = vc.check_usage(open(os.path.join(self.out, "usage.json"), "rb").read())
        self.assertEqual((usage["tokens_prompt"], usage["tokens_completion"], usage["turns"]), (800, 40, 2))
        self.assertEqual(json.load(open(os.path.join(self.out, "answer.json")))["verdict"], "FAIL")

    def test_codex_failures_have_short_reasons(self):
        for m, reason in (("ratelimit", "rate_limited"), ("login", "login_expired"), ("nomessage", "no_answer"),
                          ("prose", "no_json_answer")):
            shutil.rmtree(self.out, ignore_errors=True)
            self.mode("codex", m)
            self.assertEqual(self.run_as("codex"), 1, m)
            self.assertEqual(self.error(), reason, m)
            self.assertNotIn("answer.json", self.files(), m)

    def test_codex_time_out_is_no_answer(self):
        self.mode("codex", "hang")
        os.environ["CFGMS_VERDICT_TIMEOUT_SECONDS"] = "1"
        self.assertEqual(self.run_as("codex"), 1)
        self.assertEqual(self.error(), "timeout")

    def test_the_loop_provider_is_unchanged_and_an_unknown_one_is_no_answer(self):
        self.assertEqual(vcli.CLI_PROVIDERS, ("agy", "codex"))
        self.assertEqual(self.run_as("other"), 1)
        self.assertEqual(self.error(), "provider_unsupported")
        self.assertEqual(self.calls("agy") + self.calls("codex"), [])


# --------------------------------------------------------------------------
# Rules 3 to 8: the host, with a stub gh, a stub podman and stand-in logins
# --------------------------------------------------------------------------
PODMAN_STUB = r'''#!%(python)s
import json, os, shutil, sys, time
fx = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fx")
args = sys.argv[1:]
with open(os.path.join(fx, "podman.log"), "a") as fh:
    fh.write(json.dumps(args) + "\n")
if args[:1] == ["rm"]:
    sys.exit(0)
if args[:1] == ["ps"]:
    sys.exit(0)
mounts, env = {}, {}
i = 0
while i < len(args):
    if args[i] == "-v":
        spec = args[i + 1].split(":")
        mounts[spec[1]] = spec[0]
    if args[i] == "-e":
        k, _, v = args[i + 1].partition("=")
        env[k] = v
    i += 1
mode = open(os.path.join(fx, "scenario")).read().strip()
out = mounts["/verdict-out"]
head = env["CFGMS_VERDICT_HEAD"]
def put(name, obj):
    with open(os.path.join(out, name), "w") as fh:
        fh.write(obj if isinstance(obj, str) else json.dumps(obj))
# what the container would see of the login copy
seen = {}
for target in ("/home/agent/agy-home", "/home/agent/codex-home"):
    if target in mounts:
        root = mounts[target]
        files = {}
        for dp, dns, fns in os.walk(root):
            for f in fns:
                p = os.path.join(dp, f)
                files[os.path.relpath(p, root)] = {"mode": oct(os.stat(p).st_mode & 0o777), "text": open(p).read()}
        seen[target] = {"dir_mode": oct(os.stat(root).st_mode & 0o777), "files": files}
with open(os.path.join(fx, "inspect.json"), "w") as fh:
    json.dump({"mounts": mounts, "env": env, "login": seen}, fh)
finding = {"file": "pkg/a.go", "line": 3, "severity": "high", "text": "t", "can_hurt": "h"}
good = {"role": "acceptance-review", "head_sha": head, "verdict": "FAIL", "findings": [finding]}
usage = {"tokens_prompt": 1000, "tokens_completion": 50, "turns": 4, "tool_calls": 0, "files_read": 0, "read_outside_diff": False}
if mode == "good": put("answer.json", good); put("usage.json", usage)
elif mode == "leak":
    secret = open(os.path.join(fx, "leak-value")).read()
    put("answer.json", {**good, "findings": [{**finding, "text": "the token is " + secret}]}); put("usage.json", usage)
    sys.stdout.write("tail with " + secret + " inside\n")
elif mode == "leak-in-rejected":
    secret = open(os.path.join(fx, "leak-value")).read()
    put("error.txt", "pass_with_serious_finding")
    put("rejected.json", {"verdict": "PASS", "findings": [{**finding, "text": secret}]}); put("usage.json", usage)
elif mode == "hang": time.sleep(60)
sys.exit(0)
'''

HOST_AGY = r'''#!%(python)s
import datetime, json, os, sys
d = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(d, "hostagy.log"), "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
if sys.argv[1:2] == ["usage"] and os.path.exists(os.path.join(d, "agy-refreshes")):
    p = os.path.join(os.environ["HOME"], ".gemini", "antigravity-cli", "antigravity-oauth-token-unified")
    data = json.load(open(p))
    data["token"]["expiry"] = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=50)).isoformat()
    json.dump(data, open(p, "w"))
'''


def expiry_in(minutes):
    when = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-5))) + datetime.timedelta(minutes=minutes)
    return when.strftime("%Y-%m-%dT%H:%M:%S.123456789%z")[:-2] + ":" + when.strftime("%z")[-2:]


class HostBase(unittest.TestCase):
    def setUp(self):
        self.h = tb.Host("test_open_pr_good_run")  # the fixtures of the existing host tests
        self.h.setUp()
        self.tmp, self.fx, self.state = self.h.tmp, self.h.fx, self.h.state
        with open(os.path.join(self.h.bin, "podman"), "w") as fh:
            fh.write(PODMAN_STUB % {"python": sys.executable})
        self.agy_home = os.path.join(self.tmp, "agyhome")
        self.codex_home = os.path.join(self.tmp, "codexhome")
        self.stand = os.path.join(self.tmp, "stand")
        os.makedirs(self.stand)
        script(os.path.join(self.stand, "agy"), HOST_AGY % {"python": sys.executable})
        self.write_agy_login(50)
        self.write_codex_login()
        self.h.env.update({"CFGMS_BESIDE_AGY_HOME": self.agy_home, "CFGMS_BESIDE_AGY_BIN": os.path.join(self.stand, "agy"),
                           "CFGMS_BESIDE_CODEX_HOME": self.codex_home, "CFGMS_BESIDE_TIMEOUT_SECONDS": "1500"})

    def tearDown(self):
        self.h.tearDown()

    def write_agy_login(self, minutes):
        d = os.path.join(self.agy_home, ".gemini", "antigravity-cli")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "antigravity-oauth-token-unified"), "w") as fh:
            json.dump({"token": {"access_token": ACCESS, "token_type": "Bearer", "refresh_token": REFRESH,
                                 "expiry": expiry_in(minutes)},
                       "auth_method": "consumer", "unified": True, "id_token_email": "someone@example.com"}, fh)
        os.makedirs(os.path.join(self.agy_home, ".config", "antigravity"), exist_ok=True)
        with open(os.path.join(self.agy_home, ".config", "antigravity", "credential-user-scope"), "w") as fh:
            fh.write("scope-marker-17b\n")

    def write_codex_login(self):
        os.makedirs(self.codex_home, exist_ok=True)
        with open(os.path.join(self.codex_home, "auth.json"), "w") as fh:
            json.dump({"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
                       "tokens": {"id_token": ID_TOKEN, "access_token": ACCESS, "refresh_token": REFRESH, "account_id": "acct"},
                       "last_refresh": "2026-12-20T00:00:00Z"}, fh)

    def run_cmd(self, provider, model="m", pr="123", extra=(), env=None, timeout=60):
        argv = [sys.executable, "-I", os.path.join(SCRIPTS, "beside_review.py"), pr, "--role", "acceptance-review",
                "--provider", provider, "--model", model, "--role-prompt", os.path.join(self.tmp, "role.md")] + list(extra)
        return subprocess.run(argv, env={**self.h.env, **(env or {})}, capture_output=True, text=True, timeout=timeout)

    def record(self, p):
        self.assertEqual(p.returncode, 0, p.stderr)
        return self.h.load_record(p.stdout)

    def inspect(self):
        return json.load(open(os.path.join(self.fx, "inspect.json")))

    def host_agy_calls(self):
        path = os.path.join(self.stand, "hostagy.log")
        return [json.loads(x) for x in open(path).read().splitlines()] if os.path.exists(path) else []

    def work_left(self):
        root = os.path.join(self.state, ".work")
        return os.listdir(root) if os.path.isdir(root) else []

    def runs(self):
        return [c for c in self.h.podman_calls() if c[:1] == ["run"]]


class HostAgy(HostBase):
    def test_a_good_agy_run_is_recorded_with_provider_and_model(self):
        m, rec = self.record(self.run_cmd("agy", "gemini-4-hydrogen-low"))
        self.assertEqual((rec["provider"], rec["model"], rec["verdict"]), ("agy", "gemini-4-hydrogen-low", "FAIL"))
        self.assertEqual(rec["tokens"], {"prompt": 1000, "completion": 50, "total": 1050})
        self.assertEqual(self.work_left(), [])

    # rule 3
    def test_the_login_in_the_container_is_a_private_copy_with_no_usable_refresh_token(self):
        self.record(self.run_cmd("agy"))
        login = self.inspect()["login"]["/home/agent/agy-home"]
        self.assertEqual(login["dir_mode"], "0o700")
        tok = [f for n, f in login["files"].items() if n.endswith("antigravity-oauth-token-unified")][0]
        self.assertEqual(tok["mode"], "0o600")
        data = json.loads(tok["text"])
        self.assertEqual(data["token"]["access_token"], ACCESS)
        self.assertNotEqual(data["token"]["refresh_token"], REFRESH)
        self.assertEqual(data["token"]["refresh_token"], br.REFRESH_DUMMY)
        for f in login["files"].values():
            self.assertNotIn(REFRESH, f["text"])
            self.assertEqual(f["mode"], "0o600")
        marker = [f for n, f in login["files"].items() if n.endswith("unified-session")][0]
        self.assertEqual(marker["text"], "")
        # the host's own login was not touched
        host = json.load(open(os.path.join(self.agy_home, ".gemini", "antigravity-cli", "antigravity-oauth-token-unified")))
        self.assertEqual(host["token"]["refresh_token"], REFRESH)

    def test_the_container_gets_the_agy_binary_read_only_and_its_own_hosts_only(self):
        self.record(self.run_cmd("agy"))
        run = self.runs()[0]
        mounts = [run[i + 1] for i, a in enumerate(run) if a == "-v"]
        self.assertTrue(any(m.endswith(":/usr/local/bin/agy:ro") for m in mounts), mounts)
        self.assertTrue(any(m.endswith("/dnsmasq-allowlist-verdict.d/agy.conf:/etc/cfgms-egress/verdict.d/agy.conf:ro") for m in mounts))
        self.assertFalse(any(re.search(r"codex|ollama", m.split(":")[1]) for m in mounts), mounts)
        self.assertTrue(any(m.endswith(":/opt/verdict/verdict_cli.py:ro") for m in mounts))
        # exactly two writable places: the answer folder and the private login copy
        writable = sorted(m.split(":")[1] for m in mounts if not m.endswith(":ro"))
        self.assertEqual(writable, ["/home/agent/agy-home", "/verdict-out"])
        # nothing of the host's real login folders, no key of another provider
        text = " ".join(run)
        for forbidden in (self.agy_home, ".ollama", "id_ed25519", "auth.json", "GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC", "CLAUDE_CODE"):
            self.assertNotIn(forbidden, text, forbidden)
        self.assertIn("CFGMS_VERDICT_PROVIDER=agy", run)

    # rule 4
    def test_the_login_copy_is_removed_after_every_ending(self):
        for scenario in ("good", "leak-in-rejected"):
            self.h.scenario(scenario)
            with open(os.path.join(self.fx, "leak-value"), "w") as fh:
                fh.write("not-a-secret")
            self.run_cmd("agy")
            self.assertEqual(self.work_left(), [], scenario)
        os.unlink(os.path.join(self.agy_home, ".gemini", "antigravity-cli", "antigravity-oauth-token-unified"))
        self.run_cmd("agy")  # no login: no copy was made
        self.assertEqual(self.work_left(), [])

    def test_sigterm_sigint_sighup_remove_the_login_copy(self):
        self.h.scenario("hang")
        argv = [sys.executable, "-I", os.path.join(SCRIPTS, "beside_review.py"), "123", "--role", "acceptance-review",
                "--provider", "agy", "--model", "m", "--role-prompt", os.path.join(self.tmp, "role.md")]
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            if os.path.exists(os.path.join(self.fx, "podman.log")):
                os.unlink(os.path.join(self.fx, "podman.log"))
            proc = subprocess.Popen(argv, env=self.h.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline and not self.runs():
                    time.sleep(0.1)
                self.assertTrue(self.runs(), "the container was not started")
                copies = [os.path.join(dp, f) for dp, _, fns in os.walk(os.path.join(self.state, ".work"))
                          for f in fns if f == "antigravity-oauth-token-unified"]
                self.assertTrue(copies, "the login copy should exist while the container runs")
                proc.send_signal(sig)
                proc.communicate(timeout=60)
            finally:
                if proc.poll() is None:
                    proc.kill()
            self.assertEqual(self.work_left(), [], sig)
            self.assertEqual(self.h.records(), [], sig)

    # rule 5
    def test_an_answer_that_holds_the_login_is_refused_and_never_recorded(self):
        self.h.scenario("leak")
        for value in (ACCESS, REFRESH):
            with open(os.path.join(self.fx, "leak-value"), "w") as fh:
                fh.write(value)
            m, rec = self.record(self.run_cmd("agy"))
            self.assertEqual((rec["verdict"], rec["reason"]), ("NO_VERDICT", "credential_in_output"))
            self.assertEqual(rec["findings"], [])
        for path in self.h.records():
            body = open(path).read()
            for secret in (ACCESS, REFRESH):
                self.assertNotIn(secret, body)
            self.assertIn("[removed]", body)  # the container tail is redacted, not dropped

    def test_a_rejected_answer_that_holds_the_login_is_not_recorded(self):
        self.h.scenario("leak-in-rejected")
        with open(os.path.join(self.fx, "leak-value"), "w") as fh:
            fh.write(ACCESS)
        m, rec = self.record(self.run_cmd("agy"))
        self.assertEqual(rec["reason"], "credential_in_output")
        self.assertNotIn("rejected_answer", rec)
        self.assertNotIn(ACCESS, open(m.group(5)).read())

    def test_a_clean_answer_passes_the_leak_check_and_the_secrets_do_not_carry_over(self):
        self.h.scenario("good")
        m, rec = self.record(self.run_cmd("agy"))
        self.assertEqual(rec["verdict"], "FAIL")
        # in this process: agy's mounts fill the list, any other provider's start empties it
        os.environ["CFGMS_BESIDE_AGY_HOME"] = self.agy_home
        os.environ["CFGMS_BESIDE_AGY_BIN"] = os.path.join(self.stand, "agy")
        try:
            args, err = br.provider_mounts("agy", TOOLING, tempfile.mkdtemp(dir=self.tmp), 60)
            self.assertIsNone(err)
            self.assertEqual(sorted(br.CREDENTIAL_SECRETS), sorted([ACCESS, REFRESH]))
            br.provider_mounts("nope", TOOLING, self.tmp)
            self.assertEqual(br.CREDENTIAL_SECRETS, [])
        finally:
            os.environ.pop("CFGMS_BESIDE_AGY_HOME")
            os.environ.pop("CFGMS_BESIDE_AGY_BIN")

    # rule 6
    def test_a_login_that_lasts_the_run_is_used_without_asking_agy_anything(self):
        self.record(self.run_cmd("agy"))
        self.assertEqual(self.host_agy_calls(), [])

    def test_a_login_about_to_end_is_refreshed_by_agys_own_usage_call_and_nothing_else(self):
        self.write_agy_login(10)
        with open(os.path.join(self.stand, "agy-refreshes"), "w"):
            pass
        self.record(self.run_cmd("agy"))
        # exactly one host call, and it is `usage`: no prompt, no model call
        self.assertEqual(self.host_agy_calls(), [["usage"]])
        self.assertEqual(len(self.runs()), 1)

    def test_a_login_that_cannot_last_ends_without_a_verdict_and_starts_nothing(self):
        self.write_agy_login(10)  # the stand-in does not refresh
        m, rec = self.record(self.run_cmd("agy"))
        self.assertEqual((rec["verdict"], rec["reason"]), ("NO_VERDICT", "login_expiring"))
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.host_agy_calls(), [["usage"]])

    def test_expiry_with_nine_digit_fraction_and_offset_is_read(self):
        self.assertAlmostEqual(br.seconds_left(expiry_in(30)), 1800, delta=5)
        self.assertIsNone(br.seconds_left("garbage"))
        self.assertIsNone(br.seconds_left(None))

    def test_missing_login_or_binary_is_no_verdict_and_starts_nothing(self):
        os.unlink(os.path.join(self.agy_home, ".gemini", "antigravity-cli", "antigravity-oauth-token-unified"))
        m, rec = self.record(self.run_cmd("agy"))
        self.assertEqual(rec["reason"], "credential_unavailable")
        self.write_agy_login(50)
        m, rec = self.record(self.run_cmd("agy", env={"CFGMS_BESIDE_AGY_BIN": os.path.join(self.tmp, "nope")}))
        self.assertEqual(rec["reason"], "cli_unavailable")
        self.assertEqual(self.runs(), [])

    # rule 7
    def test_agy_runs_one_at_a_time_and_ollama_three(self):
        self.assertEqual(br.PROVIDER_SLOTS, {"ollama": 3, "agy": 1, "codex": 1})
        os.makedirs(self.state, exist_ok=True)
        held = br.acquire_slot(self.state, "agy")
        os.environ["CFGMS_BESIDE_SLOT_WAIT_SECONDS"] = "1"
        try:
            with self.assertRaises(br.NoVerdict) as cm:
                br.acquire_slot(self.state, "agy")
            self.assertEqual(str(cm.exception), "no_slot")
            os.close(br.acquire_slot(self.state, "codex"))  # its own slot
        finally:
            os.environ.pop("CFGMS_BESIDE_SLOT_WAIT_SECONDS", None)
            os.close(held)

    def test_a_second_agy_run_waits_and_never_starts_a_container(self):
        os.makedirs(self.state, exist_ok=True)
        held = br.acquire_slot(self.state, "agy")
        try:
            m, rec = self.record(self.run_cmd("agy", env={"CFGMS_BESIDE_SLOT_WAIT_SECONDS": "1"}))
            self.assertEqual(rec["reason"], "no_slot")
            self.assertEqual(self.runs(), [])
        finally:
            os.close(held)

    # rule 8
    def test_a_private_item_is_refused_before_anything_is_collected_or_asked(self):
        p = self.run_cmd("agy", pr="900000001")
        self.assertEqual(p.returncode, 3)
        self.assertIn("BESIDE_REFUSED:900000001:private_range", p.stdout)
        self.assertEqual(self.h.gh_calls(), [])
        self.assertEqual(self.host_agy_calls(), [])
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.work_left(), [])

    def test_a_branch_of_a_project_item_is_refused(self):
        self.h.write_pull(head={"sha": HEAD, "ref": "feature/item-PVTI_x-agent"})
        p = self.run_cmd("codex")
        self.assertEqual(p.returncode, 3)
        self.assertIn("item_branch", p.stdout)
        self.assertEqual(self.runs(), [])

    def test_nothing_goes_to_github(self):
        self.record(self.run_cmd("agy"))
        for call in self.h.gh_calls():
            self.assertEqual(call[0], "api")
            self.assertNotIn("-X", call)
            self.assertNotIn("--method", call)


class HostCodex(HostBase):
    def test_a_good_codex_run_is_recorded(self):
        m, rec = self.record(self.run_cmd("codex", "some-model"))
        self.assertEqual((rec["provider"], rec["model"], rec["verdict"]), ("codex", "some-model", "FAIL"))
        self.assertEqual(self.work_left(), [])

    def test_the_codex_copy_has_no_usable_refresh_token_at_any_depth(self):
        self.record(self.run_cmd("codex"))
        login = self.inspect()["login"]["/home/agent/codex-home"]
        self.assertEqual(login["dir_mode"], "0o700")
        f = login["files"]["auth.json"]
        self.assertEqual(f["mode"], "0o600")
        data = json.loads(f["text"])
        self.assertEqual(data["tokens"]["refresh_token"], br.REFRESH_DUMMY)
        self.assertEqual(data["tokens"]["access_token"], ACCESS)
        self.assertNotIn(REFRESH, f["text"])
        host = json.load(open(os.path.join(self.codex_home, "auth.json")))
        self.assertEqual(host["tokens"]["refresh_token"], REFRESH)

    def test_codex_container_has_its_own_hosts_and_no_agy_login_or_binary(self):
        self.record(self.run_cmd("codex"))
        run = self.runs()[0]
        mounts = [run[i + 1] for i, a in enumerate(run) if a == "-v"]
        self.assertTrue(any(m.endswith("/dnsmasq-allowlist-verdict.d/codex.conf:/etc/cfgms-egress/verdict.d/codex.conf:ro") for m in mounts))
        self.assertFalse(any(re.search(r"agy|ollama", m.split(":")[1]) for m in mounts), mounts)
        writable = sorted(m.split(":")[1] for m in mounts if not m.endswith(":ro"))
        self.assertEqual(writable, ["/home/agent/codex-home", "/verdict-out"])
        self.assertIn("CFGMS_VERDICT_PROVIDER=codex", run)
        self.assertEqual(self.host_agy_calls(), [])

    def test_a_codex_answer_that_holds_a_token_is_refused(self):
        self.h.scenario("leak")
        for value in (ACCESS, ID_TOKEN, REFRESH):
            with open(os.path.join(self.fx, "leak-value"), "w") as fh:
                fh.write(value)
            m, rec = self.record(self.run_cmd("codex"))
            self.assertEqual(rec["reason"], "credential_in_output", value)

    def test_missing_codex_login_is_no_verdict_and_starts_nothing(self):
        os.unlink(os.path.join(self.codex_home, "auth.json"))
        m, rec = self.record(self.run_cmd("codex"))
        self.assertEqual(rec["reason"], "credential_unavailable")
        self.assertEqual(self.runs(), [])

    def test_the_codex_copy_is_removed_on_a_signal(self):
        self.h.scenario("hang")
        argv = [sys.executable, "-I", os.path.join(SCRIPTS, "beside_review.py"), "123", "--role", "acceptance-review",
                "--provider", "codex", "--model", "m", "--role-prompt", os.path.join(self.tmp, "role.md")]
        proc = subprocess.Popen(argv, env=self.h.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and not self.runs():
                time.sleep(0.1)
            self.assertTrue(self.runs())
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=60)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(self.work_left(), [])


# --------------------------------------------------------------------------
# Rules 7 and 8: files, config
# --------------------------------------------------------------------------
class Files(unittest.TestCase):
    def hosts(self, name):
        out = []
        for line in open(os.path.join(DEV, "dnsmasq-allowlist-verdict.d", name)):
            line = line.strip()
            if line and not line.startswith("#"):
                m = re.fullmatch(r"server=/([a-z0-9.-]+)/9\.9\.9\.9", line)
                self.assertIsNotNone(m, line)
                out.append(m.group(1))
        return out

    def test_each_provider_has_its_own_hosts_and_no_sign_in_host(self):
        self.assertEqual(self.hosts("agy.conf"), ["daily-cloudcode-pa.googleapis.com"])
        self.assertEqual(self.hosts("codex.conf"), ["chatgpt.com"])
        self.assertEqual(sorted(os.listdir(os.path.join(DEV, "dnsmasq-allowlist-verdict.d"))), ["agy.conf", "codex.conf"])

    def test_the_providers_are_the_three_the_host_and_the_config_know(self):
        self.assertEqual(br.PROVIDERS, ("ollama", "agy", "codex"))
        self.assertEqual(bc.SUPPORTED_BESIDE_PROVIDERS, ("ollama", "agy", "codex"))

    def test_a_provider_other_than_claude_stays_refused_for_a_decision(self):
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "model-routing.yaml")
            for prov in ("agy", "codex", "ollama"):
                with open(path, "w") as fh:
                    fh.write("defaults:\n  model: sonnet\nsegments:\n"
                             f"  acceptance-review: {{ model: sonnet, provider: {prov}, beside: \"\" }}\n")
                p = subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "beside_config.py"), "provider-check", path,
                                    "acceptance-review"], capture_output=True, text=True)
                self.assertEqual((p.returncode, p.stdout.strip()), (3, "provider_not_claude"), prov)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_beside_lists_agy_and_codex_entries_and_starts_nothing_when_empty(self):
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "model-routing.yaml")
            with open(path, "w") as fh:
                fh.write("defaults:\n  model: sonnet\nsegments:\n  acceptance-review: { model: sonnet, provider: claude, "
                         "beside: \"agy/gemini-4-hydrogen-low codex/gpt-x ollama/m:cloud nope/x\" }\n"
                         "  security-engineer: { model: opus, provider: claude, beside: \"\" }\n")
            run = lambda seg: subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, "beside_config.py"), "beside", path, seg],
                                             capture_output=True, text=True).stdout.split()
            self.assertEqual(run("acceptance-review"), ["agy/gemini-4-hydrogen-low", "codex/gpt-x", "ollama/m:cloud"])
            self.assertEqual(run("security-engineer"), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_the_entrypoint_knows_the_three_providers_and_only_ollama_starts_a_daemon(self):
        src = open(os.path.join(DEV, "scripts", "verdict-entrypoint.sh")).read()
        self.assertIn("ollama|agy|codex) ;;", src)
        self.assertEqual(len(re.findall(r"ollama serve", src)), 1)
        self.assertRegex(src, r'if \[\[ "\$CFGMS_VERDICT_PROVIDER" == "ollama" \]\]; then\n\s+mkdir -p /tmp/ollama-models')

    def test_the_dispatch_help_names_the_three_providers_and_their_limits(self):
        src = open(os.path.join(SCRIPTS, "agent-dispatch.sh")).read()
        self.assertIn("--provider ollama|agy|codex --model <model>", src)
        self.assertIn("At most 3 ollama, 1 agy and 1 codex", src)

    def test_no_file_of_this_change_holds_a_literal_that_a_guard_forbids(self):
        for rel in ("scripts/beside_review.py", "devcontainer/scripts/verdict_cli.py", "devcontainer/scripts/verdict_agent.py"):
            body = open(os.path.join(TOOLING, rel)).read()
            self.assertNotIn("gh issue " + "create", body, rel)


if __name__ == "__main__":
    unittest.main(verbosity=1)
