#!/usr/bin/env python3
"""
Tests: the cfgms base branch knob, CFGMS_BASE_BRANCH (default main).

  - scripts/fsm/basebranch.py and scripts/lib/base-branch.sh accept and refuse
    the same values (one table, both helpers);
  - name() / fsm_name(): CFGMS_FSM_BASE_BRANCH first for the FSM, then
    CFGMS_BASE_BRANCH, then main; an invalid value is refused;
  - the FSM pieces that name the base: the supervisor's run params, the
    workspace and validator clones (refs/remotes/origin/<base>), the
    container argvs (CFGMS_BASE_BRANCH=<base>), the owner argv check, the
    publisher;
  - po-cycle-preflight.py: the GraphQL overview takes the branch as variables,
    the tooling pointer is read from origin/<base>;
  - adr_publish.py: BASE_BRANCH follows the knob, an invalid value stops it;
  - testcell: a cell without "branch" takes the knob.

The shell scripts are covered by base_branch_knob.test.sh.

Run: python3 .claude/tooling/scripts/tests/test-base-branch.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib as L  # noqa: E402  (puts scripts/fsm on sys.path)

import agent_session  # noqa: E402
import basebranch  # noqa: E402
import gitops  # noqa: E402
import owner_session  # noqa: E402
import publish  # noqa: E402
import snapshot  # noqa: E402
import supervisor  # noqa: E402
import validator  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)

SCRIPTS = L.TOOLING / "scripts"
SH_HELPER = SCRIPTS / "lib" / "base-branch.sh"

GOOD = ["develop", "main", "release/v1.2", "feature/x-y_z.1", "a", "x" * 100]
BAD = ["", "main;rm -rf /", "../main", "a..b", "main.lock", "main.", "-main", "/main", "main/",
       "a//b", "HEAD", "a b", "$(id)", "ma`in", "ma\nin", "main\t", "x" * 101, "refs/heads/a@{1}",
       "é", "a:b", "a~1", "a^", "a?", "a*", "a[", "a\\b"]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sh_accepts(value):
    """(accepted, CFGMS_BASE_BRANCH after sourcing) of base-branch.sh."""
    p = subprocess.run(["bash", "-c", 'source "$1" && printf %s "$CFGMS_BASE_BRANCH"', "_",
                        str(SH_HELPER)],
                       env={"PATH": os.environ["PATH"], "CFGMS_BASE_BRANCH": value},
                       capture_output=True, text=True)
    return p.returncode == 0, p.stdout, p.stderr


class TestRule(unittest.TestCase):
    def test_python_accepts_and_refuses(self):
        for v in GOOD:
            self.assertTrue(basebranch.valid(v), v)
        for v in BAD:
            self.assertFalse(basebranch.valid(v), repr(v))
        self.assertFalse(basebranch.valid(None))

    def test_shell_twin_agrees(self):
        for v in GOOD:
            ok, out, err = sh_accepts(v)
            self.assertTrue(ok, (v, err))
            self.assertEqual(out, v)
        for v in BAD:
            if v == "":
                continue                      # empty means "not set": the default
            ok, out, err = sh_accepts(v)
            self.assertFalse(ok, repr(v))
            self.assertIn("not a plain branch name", err)
            self.assertEqual(out, "")

    def test_shell_twins_refuse_non_ascii_under_a_utf8_locale(self):
        """Under a UTF-8 locale a bash range such as [A-Za-z0-9] also matches
        non-ASCII letters and digits. Both shell copies of the rule (the helper
        and the validator entrypoint) must still agree with the Python twin."""
        ep = L.TOOLING / "devcontainer" / "fsm-validate-entrypoint.sh"
        loc = [ln.strip() for ln in subprocess.run(["locale", "-a"], capture_output=True,
                                                   text=True).stdout.splitlines()]
        utf8 = next((x for x in ("en_US.UTF-8", "en_US.utf8", "C.UTF-8", "C.utf8") if x in loc), None)
        if utf8 is None:
            self.skipTest("no UTF-8 locale installed on this host")
        env = {"PATH": os.environ["PATH"], "LANG": utf8}
        values = ["mainé", "ｍain", "١", "main٣", "é", "Ärger", "rélease/x", "ǅ", "ß"]
        for v in values:
            self.assertFalse(basebranch.valid(v), v)
            p = subprocess.run(["bash", "-c", 'source "$1" && printf %s "$CFGMS_BASE_BRANCH"',
                                "_", str(SH_HELPER)], env=dict(env, CFGMS_BASE_BRANCH=v),
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 2, (v, p.stdout))
            p = subprocess.run(["bash", "-c", 'eval "$(sed -n "/^fsv_base_branch() {/,/^}/p" "$1")"'
                                ' && fsv_base_branch', "_", str(ep)],
                               env=dict(env, CFGMS_BASE_BRANCH=v), capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0, (v, p.stdout))
        for v in ("main", "release/v1.2"):
            p = subprocess.run(["bash", "-c", 'eval "$(sed -n "/^fsv_base_branch() {/,/^}/p" "$1")"'
                                ' && fsv_base_branch', "_", str(ep)],
                               env=dict(env, CFGMS_BASE_BRANCH=v), capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stdout), (0, v + "\n"))
            self.assertEqual(sh_accepts(v)[:2], (True, v))

    def test_shell_default_is_main(self):
        p = subprocess.run(["bash", "-c", 'unset CFGMS_BASE_BRANCH; source "$1" && '
                            'printf "%s %s" "$CFGMS_BASE_BRANCH" "$CFGMS_BASE_REF"', "_",
                            str(SH_HELPER)], capture_output=True, text=True,
                           env={"PATH": os.environ["PATH"]})
        self.assertEqual(p.stdout, "main refs/remotes/origin/main")
        ok, out, _ = sh_accepts("")
        self.assertTrue(ok)
        self.assertEqual(out, "main")
        # develop is retired but still taken when set explicitly
        ok, out, _ = sh_accepts("develop")
        self.assertTrue(ok)
        self.assertEqual(out, "develop")

    def test_slice_submit_default_is_main(self):
        """slice-submit's base_branch() with CFGMS_BASE_BRANCH cleared (CI
        always exports it): main; empty is main; develop when set."""
        ss = L.TOOLING / "devcontainer" / "fsm" / "slice-submit"
        code = ("import importlib.machinery,importlib.util,sys;"
                "ld=importlib.machinery.SourceFileLoader('slice_submit',sys.argv[1]);"
                "s=importlib.util.spec_from_loader('slice_submit',ld);"
                "m=importlib.util.module_from_spec(s);ld.exec_module(m);print(m.base_branch())")
        for env, want in (({}, "main"), ({"CFGMS_BASE_BRANCH": ""}, "main"),
                          ({"CFGMS_BASE_BRANCH": "develop"}, "develop")):
            p = subprocess.run([sys.executable, "-I", "-c", code, str(ss)],
                               env=dict({"PATH": os.environ["PATH"]}, **env),
                               capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stdout), (0, want + "\n"), (env, p.stderr))

    def test_entrypoint_default_is_main(self):
        ep = L.TOOLING / "devcontainer" / "fsm-validate-entrypoint.sh"
        for env, want in (({}, "main"), ({"CFGMS_BASE_BRANCH": ""}, "main"),
                          ({"CFGMS_BASE_BRANCH": "develop"}, "develop")):
            p = subprocess.run(["bash", "-c", 'eval "$(sed -n "/^fsv_base_branch() {/,/^}/p" "$1")"'
                                ' && fsv_base_branch', "_", str(ep)],
                               env=dict({"PATH": os.environ["PATH"]}, **env),
                               capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stdout), (0, want + "\n"), env)


class TestNames(unittest.TestCase):
    def test_name(self):
        self.assertEqual(basebranch.DEFAULT, "main")
        self.assertEqual(basebranch.name({}), "main")
        self.assertEqual(basebranch.name({"CFGMS_BASE_BRANCH": ""}), "main")
        self.assertEqual(basebranch.name({"CFGMS_BASE_BRANCH": "main"}), "main")
        self.assertEqual(basebranch.name({"CFGMS_BASE_BRANCH": "develop"}), "develop")
        with self.assertRaises(basebranch.InvalidBaseBranch):
            basebranch.name({"CFGMS_BASE_BRANCH": "main;x"})

    def test_fsm_name_precedence(self):
        self.assertEqual(basebranch.fsm_name({}), "main")
        self.assertEqual(basebranch.fsm_name({"CFGMS_BASE_BRANCH": "main"}), "main")
        self.assertEqual(basebranch.fsm_name({"CFGMS_BASE_BRANCH": "develop"}), "develop")
        self.assertEqual(basebranch.fsm_name({"CFGMS_BASE_BRANCH": "main",
                                              "CFGMS_FSM_BASE_BRANCH": "develop"}), "develop")
        self.assertEqual(basebranch.fsm_name({"CFGMS_FSM_BASE_BRANCH": "main"}), "main")
        with self.assertRaises(basebranch.InvalidBaseBranch):
            basebranch.fsm_name({"CFGMS_FSM_BASE_BRANCH": "../x", "CFGMS_BASE_BRANCH": "main"})
        with self.assertRaises(basebranch.InvalidBaseBranch):
            basebranch.fsm_name({"CFGMS_BASE_BRANCH": "a b"})

    def test_refs(self):
        self.assertEqual(basebranch.remote_ref("main"), "refs/remotes/origin/main")
        self.assertEqual(basebranch.heads_ref("main"), "refs/heads/main")
        with self.assertRaises(basebranch.InvalidBaseBranch):
            basebranch.heads_ref("x:refs/heads/y")


class TestSupervisorParams(unittest.TestCase):
    class Args(types.SimpleNamespace):
        def __getattr__(self, name):          # every option not given: not set
            return None

    def args(self):
        return self.Args(mode="issue", target="7", model="m", effort="high")

    def params(self, env):
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("CFGMS_BASE_BRANCH", "CFGMS_FSM_BASE_BRANCH")}
        with mock.patch.dict(os.environ, dict(clean, **env), clear=True):
            return supervisor._params_from_args(self.args())

    def test_base_branch_of_a_new_run(self):
        self.assertEqual(self.params({})["base_branch"], "main")
        self.assertEqual(self.params({"CFGMS_BASE_BRANCH": "develop"})["base_branch"], "develop")
        self.assertEqual(self.params({"CFGMS_BASE_BRANCH": "main"})["base_branch"], "main")
        self.assertEqual(self.params({"CFGMS_BASE_BRANCH": "main",
                                      "CFGMS_FSM_BASE_BRANCH": "develop"})["base_branch"], "develop")
        with self.assertRaises(SystemExit) as cm:
            self.params({"CFGMS_BASE_BRANCH": "main;rm"})
        self.assertIn("not a plain branch name", str(cm.exception))


class TestClones(unittest.TestCase):
    """The workspace and the validator clone name the base origin/<base>."""

    def setUp(self):
        self.f = L.Fixture("fsm-base")
        self.run = self.f.root / "run"
        self.run.mkdir()
        self.R = gitops.init_bare(self.run / "R", self.run, self.run / "gitconfig")
        self.R.git("fetch", "-q", str(self.f.remote), "+refs/heads/develop:refs/fsm/base")
        self.base = self.R.rev("refs/fsm/base")

    def tearDown(self):
        self.f.cleanup()

    def origin_refs(self, d):
        # plain git: gitops refuses a git directory inside an agent workspace
        return L.git(d, "for-each-ref", "--format=%(refname)", "refs/remotes/").split()

    def test_workspace(self):
        for b in ("develop", "main"):
            ws = self.run / f"A-{b}"
            snapshot.materialize_workspace(self.R, self.run, ws, self.base, self.base,
                                           "feature/story-1-agent", "https://x.invalid/r.git",
                                           base_branch=b)
            self.assertEqual(self.origin_refs(ws), [f"refs/remotes/origin/{b}"])
        with self.assertRaises(basebranch.InvalidBaseBranch):
            snapshot.materialize_workspace(self.R, self.run, self.run / "A-bad", self.base,
                                           self.base, "feature/story-1-agent",
                                           "https://x.invalid/r.git", base_branch="x:y")
        with self.assertRaises(TypeError):        # no default: the caller names it
            snapshot.materialize_workspace(self.R, self.run, self.run / "A-none", self.base,
                                           self.base, "feature/story-1-agent",
                                           "https://x.invalid/r.git")

    def test_validator_clone(self):
        tree = self.R.tree_of(self.base)
        for b in ("develop", "main"):
            dest = self.run / f"v-{b}" / "repo"
            validator.build_clone(self.R, dest, self.base, self.base, tree, "https://x.invalid/r.git",
                                  base_branch=b)
            self.assertEqual(self.origin_refs(dest), [f"refs/remotes/origin/{b}"])
        with self.assertRaises(basebranch.InvalidBaseBranch):
            validator.build_clone(self.R, self.run / "v-bad" / "repo", self.base, self.base, tree,
                                  "https://x.invalid/r.git", base_branch="..")


class TestArgvs(unittest.TestCase):
    def env_of(self, argv):
        return [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]

    def test_validator_argv(self):
        for b in ("develop", "main"):
            argv = validator.docker_argv("cfg-validate-7", "r", 1, "issue", "issue=7", "/c/repo",
                                         Path("/c/cache"), base_branch=b)
            self.assertIn(f"CFGMS_BASE_BRANCH={b}", self.env_of(argv))
        with self.assertRaises(basebranch.InvalidBaseBranch):
            validator.docker_argv("cfg-validate-7", "r", 1, "issue", "", "/c", Path("/c"),
                                  base_branch="a b")

    def test_agent_argv(self):
        kw = dict(name="cfg-agent-7", mode="issue", kind="implement", seq=1, run_id="r",
                  workspace="/w", context_dir="/c", out_dir="/o", session_dir="/s", trust="/t",
                  model="m", effort="high")
        self.assertIn("CFGMS_BASE_BRANCH=main",
                      self.env_of(agent_session.docker_argv(base_branch="main", **kw)))
        with self.assertRaises(basebranch.InvalidBaseBranch):
            agent_session.docker_argv(base_branch="$(id)", **kw)

    def test_owner_argv_and_its_check(self):
        tmp = Path(tempfile.mkdtemp(prefix="base-owner-"))
        try:
            canon, memory = tmp / "canon", tmp / "memory"
            canon.mkdir()
            memory.mkdir()
            kw = dict(epic=900, run_id="epic-900-x", workspace=str(tmp / "A"),
                      context_dir=str(tmp / "context"), out_dir=str(tmp / "out"),
                      session_dir=str(tmp / "s"), trust=str(tmp / "t.json"),
                      canon_dir=str(canon), memory_dir=str(memory),
                      cred_args=["-e", "CLAUDE_CODE_OAUTH_TOKEN"])
            argv = owner_session.docker_argv(base_branch="main", **kw)
            self.assertIn("CFGMS_BASE_BRANCH=main", self.env_of(argv))
            owner_session.assert_owner_argv(argv, str(canon), str(memory))
            i = argv.index("CFGMS_BASE_BRANCH=main")
            bad = argv[:i] + ["CFGMS_BASE_BRANCH=main;rm"] + argv[i + 1:]
            with self.assertRaises(Exception) as cm:
                owner_session.assert_owner_argv(bad, str(canon), str(memory))
            self.assertIn("CFGMS_BASE_BRANCH", str(cm.exception))
            with self.assertRaises(basebranch.InvalidBaseBranch):
                owner_session.docker_argv(base_branch="-x", **kw)
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_publisher(self):
        p = publish.Publisher(None, None, None, None, mode="issue", branch="b", run_id="r",
                              base_branch="main")
        self.assertEqual(p.base_branch, "main")
        with self.assertRaises(basebranch.InvalidBaseBranch):
            publish.Publisher(None, None, None, None, mode="issue", branch="b", run_id="r",
                              base_branch="main --draft")
        with self.assertRaises(TypeError):
            publish.Publisher(None, None, None, None, mode="issue", branch="b", run_id="r")


class TestPreflight(unittest.TestCase):
    def setUp(self):
        self.pf = load("pf_base", SCRIPTS / "po-cycle-preflight.py")

    def test_overview_takes_the_branch_as_variables(self):
        for b in ("develop", "main"):
            seen = []
            with mock.patch.dict(os.environ, {"CFGMS_BASE_BRANCH": b}), \
                    mock.patch.object(self.pf, "gh", lambda *a, **k: seen.append(a) or None):
                self.pf.gh_graphql_pipeline_overview()
            (args,) = seen
            self.assertIn(f"branch={b}", args)
            self.assertIn(f"prSearch=repo:cfg-is/cfgms is:pr is:open base:{b}", args)
            query = next(a for a in args if a.startswith("query="))
            self.assertIn("mergeQueue(branch: $branch)", query)
            self.assertIn("search(query: $prSearch", query)
            self.assertNotIn("develop", query)
        with mock.patch.dict(os.environ, {"CFGMS_BASE_BRANCH": "main\"){x}"}), \
                mock.patch.object(self.pf, "gh", lambda *a, **k: self.fail("gh called")):
            with self.assertRaises(Exception):
                self.pf.gh_graphql_pipeline_overview()

    def test_tooling_pointer_is_read_from_origin_of_the_base(self):
        root = Path(tempfile.mkdtemp(prefix="base-pointer-"))
        try:
            sub = root / ".claude" / "tooling"
            sub.mkdir(parents=True)
            L.git(sub, "init", "-q", "-b", "main")
            L.git(sub, "commit", "-q", "--allow-empty", "-m", "t")
            tool_sha = L.git(sub, "rev-parse", "HEAD")
            L.git(root, "init", "-q", "-b", "main")
            L.git(root, "update-index", "--add", "--cacheinfo", f"160000,{tool_sha},.claude/tooling")
            L.git(root, "commit", "-q", "-m", "pointer")
            head = L.git(root, "rev-parse", "HEAD")
            L.git(root, "update-ref", "refs/remotes/origin/main", head)
            with mock.patch.dict(os.environ, {"CFGMS_BASE_BRANCH": "main"}):
                got = self.pf.tooling_pointer_status(root)
            self.assertEqual(got["tooling_pointer"], {"checkout": tool_sha, "develop": tool_sha})
            self.assertFalse(got["tooling_pointer_behind"])
            with mock.patch.dict(os.environ, {"CFGMS_BASE_BRANCH": "develop"}):
                got = self.pf.tooling_pointer_status(root)     # no origin/develop here
            self.assertIsNone(got["tooling_pointer"])
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)


class TestAdrPublish(unittest.TestCase):
    def base_of(self, value):
        env = {k: v for k, v in os.environ.items() if k != "CFGMS_BASE_BRANCH"}
        if value is not None:
            env["CFGMS_BASE_BRANCH"] = value
        code = ("import importlib.util,sys;"
                "s=importlib.util.spec_from_file_location('ap',sys.argv[1]);"
                "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);print(m.BASE_BRANCH)")
        return subprocess.run([sys.executable, "-I", "-c", code, str(SCRIPTS / "adr_publish.py")],
                              env=env, capture_output=True, text=True)

    def test_base_follows_the_knob(self):
        self.assertEqual(self.base_of(None).stdout.strip(), "main")
        self.assertEqual(self.base_of("develop").stdout.strip(), "develop")
        self.assertEqual(self.base_of("main").stdout.strip(), "main")
        p = self.base_of("main;x")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("InvalidBaseBranch", p.stderr)


class TestTestcell(unittest.TestCase):
    def test_cell_branch_defaults_to_the_knob(self):
        sys.path.insert(0, str(L.TOOLING / "testcell"))
        try:
            import config as cellconfig
        finally:
            sys.path.pop(0)
        tmp = Path(tempfile.mkdtemp(prefix="base-cell-"))
        try:
            raw = json.loads((L.TOOLING / "testcell" / "config.example.json").read_text())
            raw.pop("branch", None)
            raw["state_dir"] = str(tmp)
            p = tmp / "cell.json"
            p.write_text(json.dumps(raw))
            with mock.patch.dict(os.environ, {"CFGMS_BASE_BRANCH": "main"}):
                self.assertEqual(cellconfig.load_config(str(p)).branch, "main")
            with mock.patch.dict(os.environ, {"CFGMS_BASE_BRANCH": ""}):
                self.assertEqual(cellconfig.load_config(str(p)).branch, "main")
            with mock.patch.dict(os.environ, {"CFGMS_BASE_BRANCH": "develop"}):
                self.assertEqual(cellconfig.load_config(str(p)).branch, "develop")
            raw["branch"] = "release/v1"
            p.write_text(json.dumps(raw))
            with mock.patch.dict(os.environ, {"CFGMS_BASE_BRANCH": "main"}):
                self.assertEqual(cellconfig.load_config(str(p)).branch, "release/v1")
            raw["branch"] = "x;y"
            p.write_text(json.dumps(raw))
            with self.assertRaises(cellconfig.ConfigError):
                cellconfig.load_config(str(p))
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=1)
