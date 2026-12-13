#!/usr/bin/env python3
"""
Tests: `pipeline-helper.sh protected-judge <n>` (Issue #179).

protected-judge starts one fresh judge session (the FSM agent-session
launcher, fsm/agent_session.py) on the live `## Protected Paths` section of
an issue, and on a JUDGE_APPROVE verdict writes the host's approval record
through the existing writer (lib/protected-approval.py write). These tests
check that only an exact JUDGE_APPROVE in a regular `out/verdict.txt` of a
session that exited 0 writes a record; that a section changed while the
judge ran is not approved (the hash binding); that the judge gets only the
context the host builds from GitHub (body.md, paths.txt, base-<k>.txt) and
nothing from the caller; that the input checks refuse before any container
starts; and that every judged run appends one line to the verdict log.

No network and no real container: the fake docker of the FSM suites
(scripts/tests/fsm_fakes/docker, through fsm_testlib) plays the judge, and a
stand-in `gh` keeps the issue body and the base-branch files. A small
`docker` wrapper in front of the fake copies the context mount the judge
gets and, for the timeout case, never returns from `docker wait`.

Run: python3 scripts/tests/test-protected-judge.py
"""
import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fsm_testlib as L  # noqa: E402

HELPER = L.TOOLING / "scripts" / "pipeline-helper.sh"
ISSUE = 900

BODY = """## Goal
Let the owner run change the techlead agent file.

## Acceptance Criteria
- [ ] the agent file says the new rule

## Protected Paths
- `.claude/agents/techlead.md`
- `go.mod`
"""

BODY_CHANGED = BODY.replace("- `go.mod`\n", "- `go.mod`\n- `go.sum`\n")

BASE_FILES = {"go.mod": "module example.com/x\n"}   # .claude/agents/techlead.md is absent

GH_STAND_IN = r'''#!/usr/bin/env python3
"""gh stand-in: the issue body (a list; each `issue view` takes the next,
the last one repeats) and the base-branch files, in $PJ_GH_STATE."""
import json, os, sys
from urllib.parse import unquote
argv = sys.argv[1:]
path = os.environ["PJ_GH_STATE"]
st = json.load(open(path))
st["calls"].append(argv)
def save():
    json.dump(st, open(path, "w"))
if argv[:2] == ["auth", "token"]:
    save(); print(os.environ["FSM_FAKE_GH_TOKEN"]); sys.exit(0)   # fsm_testlib's fake value
if argv[:2] == ["issue", "view"]:
    n = st["views"]
    st["views"] += 1
    save()
    if argv[2] != str(st["issue"]):
        print("GraphQL: Could not resolve to an issue", file=sys.stderr); sys.exit(1)
    bodies = st["bodies"]
    sys.stdout.write(bodies[min(n, len(bodies) - 1)] + "\n")
    sys.exit(0)
if argv[:1] == ["api"]:
    save()
    target = [a for a in argv[1:] if a.startswith("repos/")][0]
    prefix = "repos/%s/contents/" % st["repo"]
    rel, _, query = target[len(prefix):].partition("?")
    rel = unquote(rel)
    if query != "ref=" + st["branch"]:
        print("gh: wrong ref %s" % query, file=sys.stderr); sys.exit(1)
    if rel in st.get("broken", []):
        print("gh: Server Error (HTTP 502)", file=sys.stderr); sys.exit(1)
    if rel not in st["files"]:
        print("gh: Not Found (HTTP 404)", file=sys.stderr); sys.exit(1)
    sys.stdout.write(st["files"][rel]); sys.exit(0)
save()
print("gh stand-in: unexpected " + " ".join(argv), file=sys.stderr)
sys.exit(1)
'''

DOCKER_WRAPPER = r'''#!/usr/bin/env python3
"""In front of the FSM fake docker: copies the /fsm/context mount of a `run`
to $PJ_CONTEXT_COPY, and with $PJ_WAIT_HANG never returns from `wait`."""
import os, shutil, sys, time
argv = sys.argv[1:]
if argv[:1] == ["run"]:
    for i, a in enumerate(argv[:-1]):
        if a in ("-v", "--volume"):
            parts = argv[i + 1].split(":")
            if len(parts) >= 2 and parts[1] == "/fsm/context" and os.environ.get("PJ_CONTEXT_COPY"):
                shutil.rmtree(os.environ["PJ_CONTEXT_COPY"], ignore_errors=True)   # the last run's
                shutil.copytree(parts[0], os.environ["PJ_CONTEXT_COPY"], symlinks=True)
if argv[:1] == ["wait"] and os.environ.get("PJ_WAIT_HANG"):
    time.sleep(600)
os.execv(os.environ["PJ_FAKE_DOCKER"], [os.environ["PJ_FAKE_DOCKER"]] + argv)
'''


def approve_plan():
    return [[{"op": "out", "name": "verdict.txt", "content": "JUDGE_APPROVE\n"}]]


class JudgeCase(unittest.TestCase):
    def setUp(self):
        self.fx = L.Fixture("pjudge")
        self.bin = self.fx.root / "pj-bin"
        self.bin.mkdir()
        for name, text in (("gh", GH_STAND_IN), ("docker", DOCKER_WRAPPER)):
            p = self.bin / name
            p.write_text(text)
            p.chmod(0o755)
        self.gh_state = self.fx.root / "pj-gh.json"
        self.judge_log = self.fx.root / "judge-log" / "protected-judge.log"
        self.context_copy = self.fx.root / "context-copy"
        self.set_gh([BODY])

    def tearDown(self):
        self.fx.cleanup()

    def set_gh(self, bodies, files=None, broken=()):
        self.gh_state.write_text(json.dumps({
            "issue": ISSUE, "repo": "cfg-is/cfgms", "branch": "develop", "bodies": bodies,
            "views": 0, "files": BASE_FILES if files is None else files,
            "broken": list(broken), "calls": []}))

    def gh_calls(self):
        return json.loads(self.gh_state.read_text())["calls"]

    def env(self, **extra):
        e = self.fx.env()
        e.update({
            "PATH": f"{self.bin}:{e['PATH']}",
            "PJ_GH_STATE": str(self.gh_state),
            "PJ_FAKE_DOCKER": str(L.FAKES / "docker"),
            "PJ_CONTEXT_COPY": str(self.context_copy),
            "CFGMS_TEST_PROTECTED_JUDGE_LOG": str(self.judge_log),
            "CFGMS_CONTAINER_RUNTIME": "docker",
            "CFGMS_BASE_BRANCH": "develop",
        })
        e.pop("CFGMS_AUTONOMOUS", None)
        e.update(extra)
        return e

    def helper(self, *args, **extra):
        p = subprocess.run(["bash", str(HELPER)] + [str(a) for a in args], capture_output=True,
                           env=self.env(**extra), timeout=120, cwd=str(self.fx.root))
        return p.returncode, p.stdout.decode() + p.stderr.decode()

    def judge(self, plan, **extra):
        self.fx.plan({"agent": plan} if isinstance(plan, list) else plan)
        return self.helper("protected-judge", ISSUE, **extra)

    def record(self):
        return self.fx.approvals / f"{ISSUE}.json"

    def runs(self):
        return [r for r in self.fx.records("docker") if r["argv"][:1] == ["run"]]

    def log_lines(self):
        if not self.judge_log.exists():
            return []
        return [json.loads(l) for l in self.judge_log.read_text().splitlines() if l.strip()]

    def section_hash(self, body):
        import outputs
        import protected_approval as PA
        return PA.section_hash(body, outputs._preflight())


class TestApprove(JudgeCase):
    def test_an_approve_writes_the_record_of_the_live_section(self):
        rc, out = self.judge(approve_plan())
        h = self.section_hash(BODY)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"PROTECTED_JUDGED:#{ISSUE}:approved:{h}", out.splitlines())
        self.assertIn(f"APPROVED:#{ISSUE}:go.mod", out)
        self.assertIn("APPROVAL_RECORD:", out)
        rec = self.record()
        self.assertTrue(rec.is_file(), out)
        self.assertEqual(stat.S_IMODE(rec.stat().st_mode), 0o600)
        self.assertEqual(json.loads(rec.read_text())["sha256"], h)
        rc, out = self.helper("protected-status", ISSUE)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.splitlines()[0], f"PROTECTED_STATUS:#{ISSUE}:approved")

    def test_exactly_one_judge_session_is_started(self):
        rc, out = self.judge(approve_plan())
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.runs()), 1, out)
        self.assertEqual(len(self.fx.records("docker-agent")), 1)


class TestReject(JudgeCase):
    def assert_rejected(self, plan, want=None, **extra):
        rc, out = self.judge(plan, **extra)
        self.assertNotEqual(rc, 0, out)
        lines = [l for l in out.splitlines() if l.startswith(f"PROTECTED_JUDGED:#{ISSUE}:")]
        self.assertEqual(len(lines), 1, out)
        self.assertTrue(lines[0].startswith(f"PROTECTED_JUDGED:#{ISSUE}:rejected:"), out)
        if want:
            self.assertIn(want, lines[0])
        self.assertFalse(self.record().exists(), out)
        self.assertFalse(self.fx.approvals.exists() and any(self.fx.approvals.iterdir()), out)
        return out

    def test_judge_reject(self):
        self.assert_rejected([[{"op": "out", "name": "verdict.txt",
                                "content": "JUDGE_REJECT:go.mod is not needed\n"}]],
                             want="go.mod is not needed")

    def test_other_text(self):
        for text in ("APPROVE\n", "JUDGE_APPROVE please\n", "judge_approve\n",
                     "JUDGE_APPROVE\nJUDGE_APPROVE\n", " JUDGE_APPROVE\n", ""):
            with self.subTest(text=text):
                self.assert_rejected([[{"op": "out", "name": "verdict.txt", "content": text}]])

    def test_a_missing_verdict(self):
        self.assert_rejected([[]])

    def test_a_verdict_that_is_a_link(self):
        target = self.fx.root / "approve.txt"
        target.write_text("JUDGE_APPROVE\n")
        self.assert_rejected([[{"op": "out_symlink", "name": "verdict.txt", "target": str(target)}]])

    def test_a_judge_exit_code_other_than_0(self):
        self.assert_rejected([[{"op": "out", "name": "verdict.txt", "content": "JUDGE_APPROVE\n"},
                               {"op": "exit", "code": 3}]])

    def test_a_timeout(self):
        out = self.assert_rejected(approve_plan(), PJ_WAIT_HANG="1",
                                   CFGMS_TEST_PROTECTED_JUDGE_TIMEOUT_SECS="2")
        self.assertIn("timeout", out)

    def test_a_launch_failure(self):
        self.assert_rejected({"agent": approve_plan(), "agent_launch_fail": True}, want="launch")

    def test_a_reason_with_control_characters_is_escaped_on_one_line(self):
        out = self.assert_rejected([[{"op": "out", "name": "verdict.txt",
                                      "content": "JUDGE_REJECT:bad \x1b[31mred\u202e\n"}]])
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\u202e", out)


class TestHashBinding(JudgeCase):
    def test_a_section_changed_while_the_judge_ran_is_not_approved(self):
        self.set_gh([BODY, BODY_CHANGED])
        rc, out = self.judge(approve_plan())
        self.assertNotEqual(rc, 0, out)
        self.assertIn("hash_mismatch", out)
        self.assertIn(f"PROTECTED_JUDGED:#{ISSUE}:rejected:", out)
        self.assertNotIn(":approved:", out)
        self.assertFalse(self.record().exists(), out)
        views = [c for c in self.gh_calls() if c[:2] == ["issue", "view"]]
        self.assertEqual(len(views), 2, self.gh_calls())


class TestContext(JudgeCase):
    MARKER = "PJ_CALLER_MARKER_7f3a9c"

    def test_the_judge_gets_only_the_host_context(self):
        rc, out = self.judge(approve_plan(), PJ_SECRET_CALLER_VALUE=self.MARKER)
        self.assertEqual(rc, 0, out)
        names = sorted(os.listdir(self.context_copy))
        self.assertEqual(names, ["base-1.txt", "base-2.txt", "body.md", "paths.txt"])
        ctx = {n: (self.context_copy / n).read_text() for n in names}
        self.assertEqual(ctx["paths.txt"], ".claude/agents/techlead.md\ngo.mod\n")
        self.assertEqual(ctx["base-1.txt"], "ABSENT ON develop\n")
        self.assertEqual(ctx["base-2.txt"], BASE_FILES["go.mod"])
        self.assertEqual(ctx["body.md"].rstrip("\n"), BODY.rstrip("\n"))
        for n, text in ctx.items():
            self.assertNotIn(self.MARKER, text, n)
        for n in names:
            self.assertFalse((self.context_copy / n).is_symlink(), n)
        runs = self.runs()
        self.assertEqual(len(runs), 1)
        argv = runs[0]["argv"]
        self.assertNotIn(self.MARKER, json.dumps(argv))
        self.assertNotIn("PJ_SECRET_CALLER_VALUE", json.dumps(argv))
        self.assertEqual(argv[argv.index("--name") + 1], f"cfg-agent-protected-judge-{ISSUE}")
        envs = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "-e"]
        self.assertIn("CFGMS_FSM_PROMPT=/usr/local/share/cfgms-agent/fsm/prompts/protected-judge.md",
                      envs)
        self.assertIn("CFGMS_FSM_KIND=protected-judge", envs)
        # no GitHub credential reaches the judge
        self.assertEqual(runs[0]["gh_env"], [])
        for e in envs:
            self.assertNotIn(e.split("=", 1)[0], ("GH_TOKEN", "GITHUB_TOKEN"))
        self.assertNotIn(L.GH_TOKEN, json.dumps(argv))

    def test_the_workspace_is_new_and_empty(self):
        rc, out = self.judge(approve_plan())
        self.assertEqual(rc, 0, out)
        rec = self.fx.records("docker-agent")[0]
        self.assertFalse(rec["has_git"])

    def test_a_base_file_that_cannot_be_read_starts_no_judge(self):
        self.set_gh([BODY], broken=["go.mod"])
        rc, out = self.judge(approve_plan())
        self.assertNotEqual(rc, 0, out)
        self.assertIn(f"PROTECTED_JUDGED:#{ISSUE}:rejected:", out)
        self.assertEqual(self.runs(), [])
        self.assertFalse(self.record().exists())


class TestRefusals(JudgeCase):
    def assert_refused(self, want, **extra):
        rc, out = self.judge(approve_plan(), **extra)
        self.assertNotEqual(rc, 0, out)
        self.assertIn(want, out)
        self.assertEqual(self.runs(), [], out)
        self.assertFalse(self.fx.approvals.exists(), out)
        self.assertEqual(self.log_lines(), [], out)
        return out

    def test_autonomous(self):
        self.assert_refused("CFGMS_AUTONOMOUS", CFGMS_AUTONOMOUS="true")
        self.assertEqual(self.gh_calls(), [])

    def test_a_control_character(self):
        self.set_gh([BODY.replace("Let the", "Let\x1b the")])
        out = self.assert_refused(f"PROTECTED_JUDGED:#{ISSUE}:rejected:")
        self.assertIn("control", out)

    def test_a_path_problem(self):
        self.set_gh([BODY.replace("`go.mod`", "`.claude/agents/*.md`")])
        out = self.assert_refused(f"PROTECTED_JUDGED:#{ISSUE}:rejected:")
        self.assertIn("glob", out)

    def test_no_section(self):
        self.set_gh([BODY.split("## Protected Paths")[0]])
        self.assert_refused(f"PROTECTED_JUDGED:#{ISSUE}:rejected:")

    def test_bad_arguments(self):
        for args in ([], ["0"], ["9x"], ["900", "901"]):
            with self.subTest(args=args):
                rc, out = self.helper("protected-judge", *args)
                self.assertNotEqual(rc, 0, out)
                self.assertEqual(self.runs(), [])
                self.assertEqual(self.gh_calls(), [])


class TestVerdictLog(JudgeCase):
    KEYS = ["at", "issue", "paths", "reason", "repo", "sha256", "verdict"]

    def test_each_judged_run_appends_one_line(self):
        rc, out = self.judge(approve_plan())
        self.assertEqual(rc, 0, out)
        lines = self.log_lines()
        self.assertEqual(len(lines), 1, out)
        self.assertEqual(sorted(lines[0]), self.KEYS)
        self.assertEqual(lines[0]["issue"], ISSUE)
        self.assertEqual(lines[0]["repo"], "cfg-is/cfgms")
        self.assertEqual(lines[0]["paths"], [".claude/agents/techlead.md", "go.mod"])
        self.assertEqual(lines[0]["sha256"], self.section_hash(BODY))
        self.assertEqual(lines[0]["verdict"], "approved")
        self.assertRegex(lines[0]["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(stat.S_IMODE(self.judge_log.stat().st_mode), 0o600)

        # the fake docker counts sessions across runs: this is session 2
        rc, out = self.judge(approve_plan() + [[{"op": "out", "name": "verdict.txt",
                                                 "content": "JUDGE_REJECT:not needed\n"}]])
        self.assertNotEqual(rc, 0, out)
        lines = self.log_lines()
        self.assertEqual(len(lines), 2, out)
        self.assertEqual(sorted(lines[1]), self.KEYS)
        self.assertEqual(lines[1]["verdict"], "rejected")
        self.assertIn("not needed", lines[1]["reason"])

    def test_the_log_is_not_in_the_approval_directory(self):
        sys.path.insert(0, str(L.TOOLING / "scripts" / "lib"))
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "protected_judge", str(L.TOOLING / "scripts" / "lib" / "protected-judge.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        path, seam = mod.log_path({})
        self.assertFalse(seam)
        self.assertTrue(path.endswith("/.local/state/cfgms/protected-judge.log"), path)
        self.assertNotIn("protected-approvals", path)
        # the seam is read only with the seam flag
        self.assertFalse(mod.log_path({"CFGMS_TEST_PROTECTED_JUDGE_LOG": "/x/y"})[1])
        self.assertEqual(mod.log_path({"CFGMS_TEST_SEAMS": "1",
                                       "CFGMS_TEST_PROTECTED_JUDGE_LOG": "/x/y"}), ("/x/y", True))


class TestContainerName(unittest.TestCase):
    def test_protected_judge_mode(self):
        import agent_session
        self.assertEqual(agent_session.container_name("protected-judge", 7),
                         "cfg-agent-protected-judge-7")
        self.assertEqual(agent_session.container_name("issue", 7), "cfg-agent-7")


if __name__ == "__main__":
    unittest.main(verbosity=1)
