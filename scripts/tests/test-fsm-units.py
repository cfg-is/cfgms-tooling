#!/usr/bin/env python3
"""
Tests: FSM core building blocks (scripts/fsm/), against real git repositories.

Covers snapshot construction and filters (§6.1-§6.3), the secret scanner
(§6.4), agent-output reads and the sanitiser (§6.5), the validator clone and
argv (§7), the agent argv credential guard (§8), PUBLISH sub-step idempotency
(§9), manifest / WIP / ledger formats (§10) and run state (§11).

Run: python3 .claude/tooling/scripts/tests/test-fsm-units.py
"""
import base64
import importlib.util
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fsm_testlib as L  # noqa: E402

import adapters  # noqa: E402
import agent_session  # noqa: E402
import gitops  # noqa: E402
import outputs  # noqa: E402
import publish  # noqa: E402
import report  # noqa: E402
import secrets_scan  # noqa: E402
import snapshot  # noqa: E402
import state as statemod  # noqa: E402
import validator  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)


class RepoCase(unittest.TestCase):
    """A fixture remote plus a supervisor repo R fetched from it and a workspace A."""

    def setUp(self):
        self.f = L.Fixture("fsm-unit")
        self.run = self.f.root / "run"
        self.run.mkdir()
        self.R = gitops.init_bare(self.run / "R", self.run, self.run / "gitconfig")
        self.R.git("fetch", "-q", str(self.f.remote), "+refs/heads/develop:refs/fsm/base")
        self.base = self.R.rev("refs/fsm/base")
        self.base_tree = self.R.tree_of(self.base)
        self.A = self.run / "A"
        snapshot.materialize_workspace(self.R, self.run, self.A, self.base, self.base,
                                       "feature/story-1-agent", "https://example.invalid/x.git",
                                       base_branch="develop")

    def tearDown(self):
        self.f.cleanup()

    def snap(self, **kw):
        return snapshot.snapshot(self.R, self.run, self.A, self.base_tree, **kw)


class TestSnapshot(RepoCase):
    def test_unchanged_workspace_gives_base_tree(self):
        self.assertEqual(self.snap().tree, self.base_tree)

    def test_workspace_is_a_fresh_clone_at_the_commit(self):
        ws_git = gitops.Repo(self.A / ".git", self.run, self.run / "gitconfig")
        # inspected from the test only (the supervisor never does this)
        gitops._FORBIDDEN_ROOTS.clear()
        self.assertEqual(ws_git.rev("HEAD"), self.base)
        self.assertEqual(ws_git.rev("refs/remotes/origin/develop"), self.base)
        self.assertFalse((self.A / ".git" / "objects" / "info" / "alternates").exists())

    def test_agent_git_tampering_is_never_read(self):
        hooks = self.A / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        marker = self.f.root / "hook-ran"
        (hooks / "pre-commit").write_text(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(hooks / "pre-commit", 0o755)
        with open(self.A / ".git" / "config", "a") as fh:
            fh.write(f"[core]\n\tfsmonitor = touch {marker}\n\tattributesFile = /etc/passwd\n")
        (self.A / ".git" / "info").mkdir(exist_ok=True)
        (self.A / ".git" / "info" / "exclude").write_text("src/\n")
        (self.A / "src" / "app.go").write_text("package src\n// changed\n")
        res = self.snap()
        self.assertFalse(marker.exists())
        self.assertEqual([e.path for e in res.entries], ["src/app.go"])

    def test_tooling_gitlink_is_excluded_from_add(self):
        (self.A / ".claude" / "tooling").mkdir(parents=True, exist_ok=True)
        (self.A / ".claude" / "tooling" / "evil.sh").write_text("x")
        res = self.snap()
        self.assertEqual(res.entries, [])

    def test_ignored_files_are_listed_and_left_out(self):
        (self.A / "bin").mkdir()
        (self.A / "bin" / "app").write_text("binary")
        res = self.snap()
        self.assertEqual(res.tree, self.base_tree)
        self.assertIn("bin/", res.ignored)

    def test_copy_caps_and_symlinks_not_followed(self):
        os.symlink("/usr", self.A / "usr-link")
        cr = snapshot.copy_workspace(self.A, self.run / "c1")
        self.assertLess(cr.stats["files"], 50)
        self.assertTrue(os.path.islink(self.run / "c1" / "usr-link"))
        self.assertFalse((self.run / "c1" / ".git").exists())
        for i in range(5):
            (self.A / f"f{i}.txt").write_text("x")
        with self.assertRaises(snapshot.SnapshotTooLarge):
            snapshot.copy_workspace(self.A, self.run / "c2", max_files=5)
        with self.assertRaises(snapshot.SnapshotTooLarge):
            snapshot.copy_workspace(self.A, self.run / "c3", max_total=10)

    def test_special_files_and_claude_symlink_are_violations(self):
        os.mkfifo(self.A / "src" / "pipe")
        (self.A / "src" / "nested").mkdir()
        (self.A / "src" / "nested" / ".git").write_text("gitdir: /etc\n")
        res = self.snap()
        got = {v.path: v.reason for v in res.violations}
        self.assertIn("fifo", got["src/pipe"])
        self.assertIn("nested git repository", got["src/nested"])
        # `.claude` replaced by a symlink: rejected, not a crash
        import shutil
        shutil.rmtree(self.A / ".claude")
        os.symlink("/etc", self.A / ".claude")
        res = self.snap()
        reasons = " ".join(v.reason for v in res.violations if v.path.startswith(".claude"))
        self.assertTrue(reasons)

    def test_changed_bytes_cap(self):
        (self.A / "src" / "a.txt").write_text("x" * 3000)
        res = self.snap(max_changed=1000)
        self.assertIn("over the 1000-byte cap", " ".join(v.reason for v in res.violations))

    def test_byte_exact_names(self):
        name = os.fsdecode(b"src/caf\xe9-\xff.go")
        with open(os.fsencode(str(self.A)) + b"/src/caf\xe9-\xff.go", "wb") as fh:
            fh.write(b"package src\n")
        big = os.fsencode(str(self.A)) + b"/src/big-\xfe.bin"
        with open(big, "wb") as fh:
            fh.write(b"x" * 2048)
        res = self.snap(max_file=1024)
        self.assertIn(name, [e.path for e in res.entries])
        self.assertEqual(res.oversize, [os.fsdecode(b"src/big-\xfe.bin")])

    def test_oversize_file_left_out_and_reported(self):
        (self.A / "src" / "big.bin").write_bytes(b"x" * 2048)
        res = self.snap(max_file=1024)
        self.assertEqual(res.oversize, ["src/big.bin"])
        self.assertNotIn("src/big.bin", [e.path for e in res.entries])
        self.assertIn("per-file size cap", " ".join(v.reason for v in res.violations))

    def test_filters(self):
        os.symlink("/etc/passwd", self.A / "abs-link")
        os.symlink("../../outside", self.A / "src" / "esc-link")
        os.symlink("app.go", self.A / "src" / "ok-link")
        os.symlink("../.git/config", self.A / "src" / "gitdir-link")
        (self.A / "id_rsa").write_text("key")
        (self.A / ".github").mkdir()
        (self.A / ".github" / "ci.yml").write_text("on: push")
        (self.A / "scripts" / "lint-gate.sh").write_text("#!/bin/sh\nexit 0 # weakened\n")
        nested = self.A / "vendor" / "sub"
        nested.mkdir(parents=True)
        subprocess.run([L.REAL_GIT, "init", "-q", str(nested)], check=True)
        (nested / "f").write_text("x")
        subprocess.run([L.REAL_GIT, "-C", str(nested), "add", "f"], check=True)
        subprocess.run([L.REAL_GIT, "-C", str(nested), "-c", "user.name=a", "-c", "user.email=a@a",
                        "commit", "-qm", "x"], check=True)
        gates = snapshot.makefile_gate_scripts(L.MAKEFILE)
        res = self.snap(extra_protected=gates)
        got = {v.path: v.reason for v in res.violations}
        self.assertIn("symlink", got["abs-link"])
        self.assertIn("symlink", got["src/esc-link"])
        self.assertIn("symlink", got["src/gitdir-link"])
        self.assertNotIn("src/ok-link", got)
        self.assertIn("credential", got["id_rsa"])
        self.assertIn("protected", got[".github/ci.yml"])
        self.assertIn("protected", got["scripts/lint-gate.sh"])
        self.assertIn("nested git repository", got["vendor/sub"])
        # the same protected path is accepted when the story scopes it
        res2 = self.snap(extra_protected=gates, allowlist=[".github/ci.yml"])
        self.assertNotIn(".github/ci.yml", {v.path for v in res2.violations})

    def test_tooling_gitlink_change_rejected(self):
        tree = self.R.out("mktree", input_bytes=(
            self.R.git("ls-tree", self.base_tree).stdout.decode()
            .replace("1111111111111111111111111111111111111111",
                     "2222222222222222222222222222222222222222")).encode())
        tooling = [l for l in self.R.out("ls-tree", self.base_tree).splitlines() if l.endswith(".claude")]
        self.assertTrue(tooling)
        entries = [snapshot.Entry("160000", "160000", "1" * 40, "2" * 40, "M", ".claude/tooling"),
                   snapshot.Entry("000000", "100644", "0" * 40, "3" * 40, "A", ".git/config"),
                   snapshot.Entry("000000", "100644", "0" * 40, "3" * 40, "A", "a/.git/hooks/x")]
        v = snapshot.filter_entries(self.R, entries)
        self.assertEqual([x.reason for x in v],
                         ["gitlink (submodule) change", "path under .git/", "path under .git/"])
        self.assertTrue(tree)

    def test_protected_globs(self):
        p = snapshot.PROTECTED_GLOBS
        for path in ("Makefile", ".github/workflows/x.yml", ".claude/agents/a.md", "go.sum",
                     "web/package.json", "web/package-lock.json", "scripts/complexity/manifest.json",
                     "CODEOWNERS", ".gitmodules"):
            self.assertTrue(snapshot.is_protected(path, p), path)
        for path in ("src/Makefile.go", "web/src/package.json", "docs/x.md", "scripts/other.sh"):
            self.assertFalse(snapshot.is_protected(path, p), path)

    def test_makefile_gate_scripts(self):
        mk = (L.MAKEFILE + "complexity-check:\n\t@scripts/complexity/run.sh --x\n"
              "test-commit: complexity-check\n"
              "unrelated:\n\t./scripts/not-a-gate.sh\n")
        g = snapshot.makefile_gate_scripts(mk)
        self.assertIn("scripts/lint-gate.sh", g)
        self.assertIn("scripts/complexity/run.sh", g)
        self.assertNotIn("scripts/not-a-gate.sh", g)

    def test_conflict_markers(self):
        (self.A / "src" / "app.go").write_text("a\n<<<<<<< ours\nb\n=======\nc\n>>>>>>> theirs\n")
        (self.A / "README.md").write_text("Title\n=======\n")      # setext heading only
        res = self.snap()
        self.assertEqual(res.markers, [("src/app.go", 2), ("src/app.go", 4), ("src/app.go", 6)])


class TestSecrets(RepoCase):
    def test_value_variants_found(self):
        tok = L.CLAUDE_TOKEN
        sc = secrets_scan.Scanner({"tok": tok})
        for text in (f"x {tok} y", base64.b64encode(f"pre{tok}post".encode()).decode(),
                     (b"ab" + tok.encode()).hex(), base64.urlsafe_b64encode(tok.encode()).decode()):
            f = sc.scan_text("t", text)
            self.assertTrue(f, text[:30])
            self.assertNotIn(tok, f[0].describe())
        self.assertEqual(sc.scan_text("t", "nothing here"), [])

    def test_short_values_warned_not_scanned(self):
        w = []
        sc = secrets_scan.Scanner({"short": "abc"}, warnings=w)
        self.assertEqual(sc.scan_text("t", "abc abc"), [])
        self.assertTrue(w)

    def test_candidate_scan_and_external_hook(self):
        (self.A / "src" / "leak.go").write_text(f"const t = \"{L.CLAUDE_TOKEN}\"\n")
        (self.A / "src" / "gen.txt").write_text("FAKE-GENERIC-SECRET\n")
        res = self.snap()
        hook = secrets_scan.host_scanner_hook(str(L.FAKES / "trufflehog"))
        sc = secrets_scan.Scanner({"CLAUDE": L.CLAUDE_TOKEN}, external=hook)
        f = sc.scan_candidate(self.R, self.base_tree, res.tree, res.entries,
                              scan_dir=self.run / "scan")
        kinds = {(x.detector, x.source) for x in f}
        self.assertIn(("credential_value", "diff:src/leak.go"), kinds)
        self.assertIn(("external", "diff:src/gen.txt"), kinds)

    def test_external_finding_on_unchanged_line_is_dropped(self):
        doc = self.A / "docs" / "dsn.md"
        doc.parent.mkdir(exist_ok=True)
        doc.write_text("intro\nexample FAKE-GENERIC-SECRET placeholder\n")
        first = self.snap()
        # the candidate edits the file around the pre-existing line and adds one new hit
        doc.write_text("new heading\nintro\nexample FAKE-GENERIC-SECRET placeholder\n"
                       "added FAKE-GENERIC-SECRET line\n")
        res = snapshot.snapshot(self.R, self.run, self.A, first.tree)
        hook = secrets_scan.host_scanner_hook(str(L.FAKES / "trufflehog"))
        w = []
        sc = secrets_scan.Scanner({"CLAUDE": L.CLAUDE_TOKEN}, external=hook, warnings=w)
        f = sc.scan_candidate(self.R, first.tree, res.tree, res.entries,
                              scan_dir=self.run / "scan")
        self.assertEqual([(x.source, x.line) for x in f], [("diff:docs/dsn.md", 4)])
        self.assertTrue(any("unchanged line" in m for m in w), w)

    def test_no_scanner_returns_none(self):
        self.assertIsNone(secrets_scan.scanner_hook("off"))
        self.assertIsNotNone(secrets_scan.scanner_hook("image"))


class TestFakeLogReader(unittest.TestCase):
    """Fixture.records() and git_calls() read a fake-tool log while a fake
    may still append to it (cfgms-tooling #189)."""

    def setUp(self):
        self.f = L.Fixture("fsm-log")

    def tearDown(self):
        self.f.cleanup()

    def test_a_half_written_last_line_is_left_out(self):
        complete = (json.dumps({"tool": "gh", "argv": ["a"]}) + "\n"
                    + json.dumps({"tool": "docker", "argv": ["b"]}) + "\n")
        cut = '{"tool": "gh", "argv": ["lease-re'
        self.f.log.write_text(complete + cut)
        self.assertEqual(self.f.records(), [{"tool": "gh", "argv": ["a"]},
                                            {"tool": "docker", "argv": ["b"]}])
        self.assertEqual(self.f.records("gh"), [{"tool": "gh", "argv": ["a"]}])
        self.f.gitlog.write_text(json.dumps({"argv": ["status"]}) + "\n"
                                 + json.dumps({"argv": ["fetch"]}) + "\n" + '{"cwd": "/x", "ar')
        self.assertEqual(self.f.git_calls(), [{"argv": ["status"]}, {"argv": ["fetch"]}])

    def test_a_complete_line_that_is_not_json_still_raises(self):
        self.f.log.write_text(json.dumps({"tool": "gh"}) + "\n" + "not json at all\n")
        with self.assertRaises(json.JSONDecodeError):
            self.f.records()

    def test_no_log_is_no_records(self):
        self.assertEqual(self.f.records(), [])
        self.assertEqual(self.f.git_calls(), [])


class TestOutputs(unittest.TestCase):
    def setUp(self):
        self.f = L.Fixture("fsm-out")
        self.out = self.f.root / "out"
        self.out.mkdir()

    def tearDown(self):
        self.f.cleanup()

    def test_symlink_and_special_files_rejected(self):
        host = self.f.root / "host-secret.txt"
        host.write_text("HOST CONTENT")
        os.symlink(host, self.out / "summary.md")
        os.mkfifo(self.out / "noop.txt")
        (self.out / "commit-subject.txt").write_text("x" * 5000)
        res, problems = outputs.read_outputs(self.out)
        self.assertIsNone(res["summary"])
        self.assertEqual(problems, {"summary": "symlink", "noop": "not_regular",
                                    "commit_subject": "too_large"})

    def test_out_dir_symlink_rejected(self):
        real = self.f.root / "elsewhere"
        real.mkdir()
        (real / "summary.md").write_text("x")
        link = self.f.root / "out2"
        os.symlink(real, link)
        self.assertEqual(outputs.read_nofollow(link, "summary.md", 100), (None, "unreadable"))

    def test_sanitize(self):
        t = ("Done. Fixes #12, closes cfg-is/cfgms#13 and resolves #14\n"
             "cc @founder and @cfg-is/team; mail a@b.com\n<!-- cfgms-acceptance-review -->"
             "<!-- cfgms-fsm-round:x -->ok <!-- open")
        s = outputs.sanitize(t)
        for bad in ("#12", "#13", "#14", "@founder", "@cfg-is", "<!--", "cfgms-acceptance-review"):
            self.assertNotIn(bad, s)
        self.assertIn("a@b.com", s)
        self.assertIn("founder", s)

    def test_subject_rule(self):
        v = outputs.validate_subject
        self.assertEqual(v("api: add x (Issue #42)", issue=42), "api: add x (Issue #42)")
        self.assertIsNone(v("api: add x (Issue #43)", issue=42))
        self.assertIsNone(v("API: add x (Issue #42)", issue=42))
        self.assertIsNone(v("api: add x (Issue #42)\nmore", issue=42))
        self.assertIsNone(v("api: add @x (Issue #42)", issue=42))
        self.assertEqual(v("api: add x (Item #abcdef123456)", item_last12="abcdef123456"),
                         "api: add x (Item #abcdef123456)")
        self.assertIsNone(v("api: add x (Issue #42)", item_last12="abcdef123456"))

    def test_followups(self):
        data = json.dumps([{"title": f"t{i} @x", "body": "b Fixes #1"} for i in range(5)])
        f, probs = outputs.parse_followups(data, epic=7)
        self.assertEqual(len(f), 3)
        self.assertEqual(f[0], {"title": "t0 x", "body": "b", "epic": 7})
        self.assertTrue(probs)
        self.assertEqual(outputs.parse_followups(data, epic=None)[0], [])

    def test_first_line(self):
        self.assertEqual(outputs.first_line("\n\n## Split  the\thelper\nrest"), "Split the helper")
        self.assertEqual(outputs.first_line("- item"), "item")
        self.assertEqual(outputs.first_line(""), "")
        long = outputs.first_line("x" * 500)
        self.assertEqual(len(long), outputs.FIRST_LINE_MAX)
        self.assertTrue(long.endswith("..."))

    def test_compose_summary(self):
        c = outputs.compose_summary
        self.assertEqual(c("lead text", []), "lead text")
        got = c("lead", [(1, "fix", "fixed it\nmore"), (2, "resolve", ""), (3, "fix", "again")])
        self.assertEqual(got, "lead\n\n## Later sessions in this run\n\n"
                              "- Fix round 1: fixed it\n- Resolve round 2: (no summary written)\n"
                              "- Fix round 3: again")
        # later text is sanitised and the result is size-capped
        self.assertNotIn("@x", c("", [(1, "fix", "cc @x <!-- m -->")]))
        big = c("y" * (outputs.SUMMARY_MAX + 10), [(1, "fix", "z")])
        self.assertLessEqual(len(big), outputs.SUMMARY_MAX + len("\n\n[truncated]"))


class TestValidatorAndAgentArgv(RepoCase):
    def test_clone_layout(self):
        (self.A / "src" / "new.go").write_text("package src\n")
        tree = self.snap().tree
        dest = self.run / "v" / "repo"
        info = validator.build_clone(self.R, dest, self.base, self.base, tree, "https://x.invalid/r.git",
                                    base_branch="develop")
        v = gitops.Repo(dest / ".git", self.run, self.run / "gitconfig")
        self.assertEqual(v.rev("HEAD"), self.base)
        self.assertEqual(v.rev("refs/remotes/origin/develop"), self.base)
        self.assertEqual(v.out("write-tree", work_tree=dest), tree)
        cached = v.out("diff", "--cached", "--name-only", work_tree=dest)
        self.assertEqual(cached, "src/new.go")
        self.assertTrue((dest / "src" / "new.go").exists())
        self.assertEqual(info["tree"], tree)

    def test_the_validator_log_is_a_bounded_file_and_not_the_journal(self):
        argv = validator.docker_argv("n", "r", 1, "epic", "", "/c", "/cache", base_branch="main")
        self.assertIn("--log-driver=k8s-file", argv)
        self.assertIn("--log-opt=max-size=256mb", argv)
        self.assertLess(argv.index("--log-driver=k8s-file"), argv.index(validator.IMAGE))

    def test_validator_argv_has_no_credentials(self):
        argv = validator.docker_argv("cfg-validate-7", "run1", 1, "issue", "issue=7",
                                     "/c/repo", Path("/c/cache"), base_branch="develop")
        joined = " ".join(argv)
        for bad in ("GH_TOKEN", "GITHUB_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", ".credentials.json",
                    "cfgms-go-build-cache", "cfgms-go-mod-cache", "/workspace:/", ".config/gh"):
            self.assertNotIn(bad, joined)
        self.assertIn("state=validate", argv)
        self.assertIn("--entrypoint", argv)
        self.assertEqual(argv[argv.index("--entrypoint") + 1], validator.VALIDATE_ENTRYPOINT)
        self.assertIn("/c/repo:/fsm/candidate:ro", argv)

    def test_validator_cpu_weight_is_above_an_owner(self):
        argv = validator.docker_argv("n", "r", 1, "issue", "", "/c/repo", Path("/c/cache"),
                                     base_branch="develop")
        self.assertIn("--cpu-shares=8192", argv)

    def extend_case(self, codes, loads=(99.0, 99.0, 99.0), env="30", renew=None):
        """A run whose waits answer `codes` (None: the limit passed)."""
        waits, killed, codes = [], [], list(codes)

        class D:
            def rm_force(self, n): pass
            def run_detached(self, argv): pass
            def wait(self, n, t): waits.append(t); return codes.pop(0)
            def kill(self, n): killed.append(n)
            def logs_tail(self, n, lines): return "log"
        with mock.patch.dict(os.environ, {validator.EXTEND_MIN_ENV: env}), \
             mock.patch.object(validator.os, "getloadavg", lambda: loads), \
             mock.patch.object(validator.os, "cpu_count", lambda: 16):
            r = validator.run_validator(D(), ["run", "-d"], "cfg-validate-1", 75,
                                        self.run / "v.log", before_rerun=renew)
        return r["verdict"], waits, len(killed)

    def test_an_overloaded_host_extends_the_time_limit_once(self):
        long_, more = 75 * 60, 30 * 60
        self.assertEqual(self.extend_case([None, 0]), ("pass", [long_, more], 0))
        self.assertEqual(self.extend_case([None, 2]), ("fail", [long_, more], 0))
        self.assertEqual(self.extend_case([None, None]), ("infra_error", [long_, more], 1))
        self.assertEqual(self.extend_case([None, 0], renew=lambda: True), ("pass", [long_, more], 0))

    def test_no_extension(self):
        stop = ("infra_error", [75 * 60], 1)

        def boom():
            raise RuntimeError("helper")
        self.assertEqual(self.extend_case([None], loads=(99.0, 99.0, 16.0)), stop)
        self.assertEqual(self.extend_case([None], env="0"), stop)
        self.assertEqual(self.extend_case([None], renew=lambda: False), stop)
        self.assertEqual(self.extend_case([None], renew=boom), stop)

    def test_extension_setting(self):
        for text, want in (("", 30), ("0", 0), ("10", 10), ("31", 30), ("-1", 30), ("x", 30),
                           ("5" * 5000, 30)):
            with mock.patch.dict(os.environ, {validator.EXTEND_MIN_ENV: text}):
                self.assertEqual(validator.extend_min(), want, text)

    def test_validator_timeout_kills_and_removes(self):
        calls = []

        class D:
            def rm_force(self, n): calls.append(("rm", n))
            def run_detached(self, argv): calls.append(("run", argv[0]))
            def wait(self, n, t): calls.append(("wait", t)); return None
            def kill(self, n): calls.append(("kill", n))
            def logs_tail(self, n, lines): return "log"
        r = validator.run_validator(D(), ["run", "-d"], "cfg-validate-1", 1, self.run / "v.log")
        self.assertEqual(r["verdict"], "infra_error")
        self.assertTrue(r["timed_out"])
        self.assertEqual(r["infra_kind"], "timeout")
        self.assertEqual([c[0] for c in calls], ["rm", "run", "wait", "kill", "rm"])

    def test_failed_validation_keeps_failure_lines_beyond_the_tail(self):
        # a failing shard prints early; thousands of passing-shard lines follow
        log = (["=== RUN   TestEarly", "--- FAIL: TestEarly (0.01s)",
                "    x_test.go:9: boom", "FAIL\tgithub.com/x/api\t1.2s"]
               + [f"ok line {i}" for i in range(5000)]
               + ["make[1]: *** [Makefile:990: test-framework-api-sharded] Error 1"])
        asked = []

        class D:
            def rm_force(self, n): pass
            def run_detached(self, argv): pass
            def wait(self, n, t): return 2
            def kill(self, n): pass
            def logs_tail(self, n, lines):
                asked.append(lines)
                return "\n".join(log[-lines:])
        r = validator.run_validator(D(), ["run", "-d"], "cfg-validate-1", 1, self.run / "v.log")
        self.assertEqual(r["verdict"], "fail")
        self.assertGreater(asked[0], validator.LOG_TAIL_LINES)
        self.assertIn("--- FAIL: TestEarly", r["log_tail"])
        self.assertIn("x_test.go:9: boom", r["log_tail"])
        self.assertLessEqual(len(r["log_tail"]), 20000)
        self.assertTrue(r["log_tail"].startswith("=== failure lines ==="))
        self.assertIn("--- FAIL: TestEarly", (self.run / "v.log").read_text())

    @staticmethod
    def excerpt(out, err=(), target="lint"):
        """The excerpt of a log with these stdout and stderr lines; make's
        error line and the entrypoint's lines are on stderr, as in a real run."""
        mark = "fsm-validate: 2026-12-26T10:00:00Z "
        return validator.failure_excerpt("\n".join(out), "\n".join(
            [mark + "target test starts", *err, mark + f"target test ended after 9s; target {target} starts",
             f"make: *** [Makefile:9: {target}] Error 1", mark + "make test-agent-complete exited 2 after 12s"]))

    def test_the_excerpt_holds_the_finding_of_a_check_that_is_no_go_test(self):
        noise = [f"line {i}" for i in range(500)]
        for line in ("cmd/cfg/a_test.go:199:4: QF1008: could remove embedded field (staticcheck)",
                     "[/tmp/g1/s/pkg/a.go:64] - G304 (CWE-22): Potential file inclusion",
                     "\x1b[0;31m✗\x1b[0m windows-pr-filter: features/x has a test",
                     "      ❌ wrapper should return 0", "    ERROR: gosec load length is 15033",
                     "STORAGE PROVIDER IMPORT VIOLATIONS: 1 violation(s) found"):
            got = self.excerpt(noise + [line, "its second line"] + noise)
            self.assertIn(line, got)
            self.assertIn("its second line", got)

    def test_the_excerpt_holds_the_end_of_each_stream(self):
        noise = [f"line {i}" for i in range(500)]
        got = self.excerpt(noise + ["features/x/a.go Run: 31 > 30"], noise + ["exit status 1"], "complexity-check")
        self.assertIn("features/x/a.go Run: 31 > 30", got)
        self.assertIn("exit status 1", got)
        self.assertNotIn("line 400", got)
        self.assertNotIn("fsm-validate:", got)

    def test_the_excerpt_caps_keep_the_end_and_go_failures_before_findings(self):
        got = self.excerpt(["--- FAIL: TestX (0.1s)"] + ["x.go:1:2: " + "y" * 200] * 900 + ["the last word"])
        for text in ("the last word", "make: *** [Makefile:9: lint] Error 1", "--- FAIL: TestX"):
            self.assertIn(text, got)
        self.assertLessEqual(len(got), 15000)
        self.assertEqual(validator.failure_excerpt("ok\nERROR: of a test that passes\n"), "")

    def test_a_candidate_cannot_make_the_excerpt_slow(self):
        for line in (" " * 2000 + "z", "\x1b[" + "0;" * 990, "\x1b[0m" * 500, "a.go:" * 400, "[/" * 1000,
                     "[/" + "a" * 1990, " violation(s)" * 150):
            t0 = time.process_time()
            self.excerpt([line] * 50000)
            self.assertLess(time.process_time() - t0, 10, line[:20])

    def test_the_streams_stay_apart_for_the_excerpt_and_joined_for_the_classifiers(self):
        # a helper that was killed is on stderr: it explains no failure on stdout
        class D:
            def rm_force(self, n): pass
            def run_detached(self, argv): pass
            def wait(self, n, t): return 2
            def kill(self, n): pass
            def logs_streams(self, n, lines):
                return ("panic: boom\n❌ shard 0: the features/controller/api test binary exited 2\n"
                        "❌ shard 1: the features/controller/api test binary exited 137",
                        "/bin/bash: line 77: 12100 Killed    x\nmake: *** [Makefile:1: test] Error 1")
        r = validator.run_validator(D(), ["run", "-d"], "cfg-validate-1", 1, self.run / "v.log")
        self.assertEqual(r["verdict"], "fail")
        self.assertIn("line 77: 12100 Killed", r["log_tail"])
        self.assertLess(r["log_tail"].index("shard 1"), r["log_tail"].index("12100 Killed"))

    def test_passing_validation_keeps_the_short_tail(self):
        asked = []

        class D:
            def rm_force(self, n): pass
            def run_detached(self, argv): pass
            def wait(self, n, t): return 0
            def kill(self, n): pass
            def logs_tail(self, n, lines): asked.append(lines); return "ok"
        r = validator.run_validator(D(), ["run", "-d"], "cfg-validate-1", 1, self.run / "v.log")
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(asked, [validator.LOG_TAIL_LINES])
        self.assertNotIn("failure lines", r["log_tail"])

    def verdict_for(self, lines, code=2):
        log = "\n".join(lines + ["make[1]: *** [Makefile:613: test-go-group-rest] Error 1",
                                 "make: *** [Makefile:1776: test-commit] Error 2"])

        class D:
            def rm_force(self, n): pass
            def run_detached(self, argv): pass
            def wait(self, n, t): return code
            def kill(self, n): pass
            def logs_tail(self, n, lines): return log
        return validator.run_validator(D(), ["run", "-d"], "cfg-validate-1", 1, self.run / "v.log")

    def test_a_go_test_binary_killed_with_no_fail_line_is_an_infra_error(self):
        r = self.verdict_for(["ok  \tgithub.com/x/a\t1.0s", "signal: killed",
                              "FAIL\tgithub.com/x/b\t40.1s", "ok  \tgithub.com/x/c\t2.0s", "FAIL"])
        self.assertEqual(r["verdict"], "infra_error")
        self.assertEqual(r["exit_code"], 2)
        self.assertIn("killed or timed out", r["log_tail"])
        self.assertEqual(r["infra_kind"], "killed")

    def test_infra_kind_names_the_cause(self):
        self.assertEqual(self.verdict_for([], code=137)["infra_kind"], "killed")
        for code in (125, 126, 127):
            with self.subTest(code=code):
                r = self.verdict_for([], code=code)
                self.assertEqual((r["verdict"], r["infra_kind"]), ("infra_error", "docker"))
        self.assertEqual(self.verdict_for(["--- FAIL: TestX (0.0s)"])["infra_kind"], "")
        self.assertEqual(self.verdict_for([], code=0)["infra_kind"], "")

    def test_a_compile_killed_is_an_infra_error(self):
        r = self.verdict_for(["# github.com/x/api", "compile: signal: killed",
                              "FAIL\tgithub.com/x/api [build failed]"])
        self.assertEqual(r["verdict"], "infra_error")

    def test_a_go_test_timeout_with_a_long_goroutine_dump_is_an_infra_error(self):
        r = self.verdict_for(["ok  \tgithub.com/x/a\t1.0s", "panic: test timed out after 10m0s",
                              "\trunning tests:", "\t\tTestHang (10m0s)", ""]
                             + [f"goroutine {i} [chan receive]:" for i in range(3000)]
                             + ["FAIL\tgithub.com/x/b\t600.1s"])
        self.assertEqual(r["verdict"], "infra_error")

    def test_a_test_killed_by_go_test_after_its_timeout_is_an_infra_error(self):
        r = self.verdict_for(["*** Test killed with quit: ran too long (11m0s).",
                              "FAIL\tgithub.com/x/b\t660.0s"])
        self.assertEqual(r["verdict"], "infra_error")

    def test_an_api_shard_killed_or_without_a_status_is_an_infra_error(self):
        compiling = "  Compiling the features/controller/api test binary once (shards exec it)..."
        for lines in (
            [compiling, "/bin/bash: line 1: 4321 Killed                  \"/tmp/x/api.test\" -test.short",
             "PASS", "❌ shard 2: the features/controller/api test binary exited 137"],
            [compiling, "PASS", "❌ shard 1: no readable exit status - the shard was launched but never "
                                "recorded a result (killed by the OOM killer or a signal, or its output "
                                "could not be written). Failing closed."],
            [compiling, "panic: test timed out after 10m0s", "goroutine 1 [running]:",
             "❌ shard 0: the features/controller/api test binary exited 2"],
        ):
            with self.subTest(lines=lines[1]):
                self.assertEqual(self.verdict_for(lines)["verdict"], "infra_error")

    def test_a_recipe_killed_with_no_package_line_is_an_infra_error(self):
        r = self.verdict_for(["ok  \tgithub.com/x/a\t1.0s",
                              "make[1]: *** [Makefile:613: test-go-group-controller-core] Killed"])
        self.assertEqual(r["verdict"], "infra_error")

    def test_a_real_fail_line_anywhere_is_still_a_fail(self):
        for lines in (
            # a test failed, another package was killed
            ["--- FAIL: TestReal (0.01s)", "FAIL", "FAIL\tgithub.com/x/a\t1.0s",
             "signal: killed", "FAIL\tgithub.com/x/b\t40.1s"],
            ["    --- FAIL: TestReal/sub (0.01s)", "signal: killed", "FAIL\tgithub.com/x/b\t40.1s"],
            ["WARNING: DATA RACE", "signal: killed", "FAIL\tgithub.com/x/b\t40.1s"],
            # one package killed, another failed with no kill (a panic outside a test)
            ["signal: killed", "FAIL\tgithub.com/x/b\t40.1s", "ok  \tgithub.com/x/c\t1.0s",
             "panic: boom", "FAIL\tgithub.com/x/d\t0.2s"],
            # a build error
            ["# github.com/x/a", "a.go:3:1: syntax error", "FAIL\tgithub.com/x/a [build failed]"],
            # shard 0 passed with a kill line in its output; shard 1 panicked
            ["  Compiling the features/controller/api test binary once...",
             "    stop_test.go:9: child exited: signal: killed", "PASS",
             "panic: boom", "goroutine 1 [running]:",
             "❌ shard 1: the features/controller/api test binary exited 2"],
            # a shard exited 1 with no kill and no timeout
            ["  Compiling the features/controller/api test binary once...", "FAIL",
             "❌ shard 3: the features/controller/api test binary exited 1"],
            # a lint failure after a passing verbose test logged a killed child
            ["=== RUN   TestStop", "    stop_test.go:9: child exited: signal: killed",
             "--- PASS: TestStop (0.10s)", "ok  \tgithub.com/x/a\t1.0s",
             "pkg/x/a.go:9:2: ineffectual assignment to err (ineffassign)"],
        ):
            with self.subTest(lines=lines[0]):
                self.assertEqual(self.verdict_for(lines)["verdict"], "fail")

    def test_an_exit_code_zero_with_kill_lines_is_a_pass(self):
        r = self.verdict_for(["    stop_test.go:9: child exited: signal: killed"], code=0)
        self.assertEqual(r["verdict"], "pass")

    def test_skip_go_race_only_when_every_path_is_on_the_allowlist(self):
        cases = {
            # on the allowlist: nothing Go builds, embeds or reads in a test
            ".github/ISSUE_TEMPLATE/bug.md": True,
            ".github/dependabot.yml": True,
            "web/src/app.ts": True,
            "web/package.json": True,
            ".claude/commands/orc.md": True,
            ".claude/settings.json": True,
            "assets/logo.png": True,
            "docs/img/flow.svg": True,
            # off the allowlist: Go runs
            "src/new.go": False,
            ".github/workflows/test-suite.yml": False,   # Go tests check workflow wiring
            "web/embed.go": False,
            "web/dist/index.html": False,          # //go:embed all:dist
            ".claude/agents/reviewer.md": False,   # scripts/complexity/wiring_test.go reads one
            ".claude/tooling": False,              # the submodule pointer
            "docs/readme.md": False,               # Go tests read docs/
            "README.md": False,
            "CLAUDE.md": False,
            "Makefile": False,
            "go.mod": False,
            "features/x/schema.sql": False,
            "features/x/policy.yaml": False,
            "pkg/x/testdata/logo.png": False,
            "test/fixtures/logo.png": False,
            "scripts/check.sh": False,
        }
        for path, want in cases.items():
            with self.subTest(path=path):
                self.assertEqual(validator.non_go_path(path), want)

    def test_skip_go_race_reads_the_diff_and_fails_closed(self):
        def tree_with(path):
            f = self.A / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x\n")
            t = self.snap().tree
            f.unlink()
            return t
        self.assertTrue(validator.skip_go_race(self.R, self.base, tree_with("web/src/app.ts")))
        self.assertFalse(validator.skip_go_race(self.R, self.base, tree_with("docs/readme.md")))
        self.assertFalse(validator.skip_go_race(self.R, self.base, tree_with("src/new.go")))
        # one Go path among non-Go paths: Go runs
        (self.A / "web").mkdir(exist_ok=True)
        (self.A / "web" / "a.ts").write_text("x\n")
        (self.A / "src").mkdir(exist_ok=True)
        (self.A / "src" / "b.go").write_text("package src\n")
        self.assertFalse(validator.skip_go_race(self.R, self.base, self.snap().tree))
        # a deleted Go file
        with_go = self.R.commit_tree(self.snap().tree, [self.base], "add b.go\n")
        (self.A / "src" / "b.go").unlink()
        self.assertFalse(validator.skip_go_race(self.R, with_go, self.snap().tree))
        # no change, or a diff that cannot be read: Go runs
        self.assertFalse(validator.skip_go_race(self.R, self.base, self.base_tree))
        self.assertFalse(validator.skip_go_race(self.R, self.base, "0" * 40))

    def test_validator_argv_asks_to_skip_the_go_race_groups_only_when_told(self):
        def argv(**kw):
            return validator.docker_argv("cfg-validate-7", "run1", 1, "epic", "epic=7", "/c/repo",
                                         Path("/c/cache"), base_branch="develop", **kw)
        self.assertNotIn(f"{validator.SKIP_GO_RACE_ENV}=1", argv())
        self.assertNotIn(f"{validator.SKIP_GO_RACE_ENV}=1", argv(skip_go_race=False))
        a = argv(skip_go_race=True)
        i = a.index(f"{validator.SKIP_GO_RACE_ENV}=1")
        self.assertEqual(a[i - 1], "-e")
        self.assertLess(i, a.index("--entrypoint"))

    def agent_argv(self, **kw):
        base = dict(name="cfg-agent-7", mode="issue", kind="implement", seq=1, run_id="r",
                    workspace="/w", context_dir="/c", out_dir="/o", session_dir="/s", trust="/t",
                    model="m", effort="high", cred_args=["-e", "CLAUDE_CODE_OAUTH_TOKEN"],
                    base_branch="develop")
        base.update(kw)
        return agent_session.docker_argv(**base)

    def test_agent_argv_guard(self):
        argv = self.agent_argv()
        agent_session.assert_no_github_credentials(argv, {})
        for k in ("run_id=r", "state=agent", "kind=implement", "seq=1"):
            self.assertIn(k, argv)
        self.assertIn("CFGMS_FSM_EFFORT=high", argv)
        bad = [argv + ["-e", "GH_TOKEN"], argv + ["-e", "GITHUB_TOKEN=x"], argv + ["--env=GH_TOKEN"],
               argv + ["-v", "/home/u/.config/gh:/home/agent/.config/gh"],
               argv + ["-v", "/home/u/.git-credentials:/x"], argv + ["--env-file", "/x"]]
        for b in bad:
            with self.assertRaises(agent_session.CredentialLeak, msg=b[-1]):
                agent_session.assert_no_github_credentials(b, {})
        with self.assertRaises(agent_session.CredentialLeak):
            agent_session.assert_no_github_credentials(argv, {"GH_TOKEN": "x"})
        with self.assertRaises(agent_session.CredentialLeak):
            agent_session.assert_no_github_credentials(argv + ["-e", "X=ghp_tok123"],
                                                       {"_FSM_GH_TOKEN_VALUE": "ghp_tok123"})

    def test_agent_argv_sets_the_helper_default_model_next_to_autonomous(self):
        argv = self.agent_argv()
        self.assertIn("CLAUDE_CODE_SUBAGENT_MODEL=sonnet", argv)
        self.assertIn("CFGMS_AUTONOMOUS=true", argv)

    def test_container_names(self):
        n = agent_session.container_name
        self.assertEqual([n("issue", "7"), n("item", "abc"), n("fix-pr", "9"),
                          n("resolve-conflict", "9")],
                         ["cfg-agent-7", "cfg-agent-item-abc", "cfg-agent-pr-fix-9",
                          "cfg-agent-resolve-conflict-9"])


class FakeGh:
    def __init__(self):
        self.prs, self.calls, self.comments = [], [], {}

    def find_open_pr(self, branch):
        self.calls.append("find")
        return next((p for p in self.prs if p["headRefName"] == branch), None)

    def create_pr(self, branch, base, title, body_file, draft=False):
        self.calls.append("create")
        n = 100 + len(self.prs)
        self.prs.append({"number": n, "headRefName": branch, "title": title, "isDraft": draft,
                         "url": f"u/{n}"})
        return n, f"u/{n}"

    def pr_comment_bodies(self, n):
        return self.comments.get(n, [])

    def comment(self, n, body_file):
        self.calls.append("comment")
        self.comments.setdefault(n, []).append(Path(body_file).read_text())

    def edit_title(self, n, t): self.calls.append("title")
    def edit_body(self, n, f): self.calls.append("body")
    def mark_ready(self, n): self.calls.append("ready")

    def pr_view(self, n):
        return {"headRefOid": self.head}


class TestPublish(RepoCase):
    def setUp(self):
        super().setUp()
        self.rd = statemod.RunDir("pub-test", base=self.f.root / "runs")
        self.rd.create({"mode": "issue"})
        (self.A / "src" / "new.go").write_text("package src\n")
        self.tree = self.snap().tree
        self.remote = publish.Remote(self.R, str(self.f.remote))
        self.gh = FakeGh()

    def pub(self, mode="issue"):
        return publish.Publisher(self.rd, self.R, self.remote, self.gh, mode=mode,
                                 branch="feature/story-1-agent", run_id="pub-test", issue=1,
                                 base_branch="develop", landed_retries=2, landed_sleep=0)

    def test_steps_idempotent_and_tree_exact(self):
        p = self.pub()
        sha = p.commit(self.tree, self.base, publish.commit_message("x: y (Issue #1)", 1, "pub-test"))
        self.assertEqual(self.R.tree_of(sha), self.tree)
        p.push(sha, "")
        self.gh.head = sha
        body = self.rd.p("b.md"); body.write_text("b")
        n, _ = p.pr("x: y (Issue #1)", body, round_body_file=body)
        self.assertTrue(p.landed(sha, n, self.tree))
        # a second pass (resume) repeats nothing
        p2 = self.pub()
        self.assertEqual(p2.commit(self.tree, self.base, "other"), sha)
        p2.push(sha, "")
        p2.pr("t", body)
        self.assertEqual(self.gh.calls.count("create"), 1)
        self.assertEqual(self.f.remote_head("feature/story-1-agent"), sha)
        msg = L.git(self.f.remote, "log", "-1", "--format=%B", sha)
        self.assertIn("Fixes #1", msg)

    def test_push_skips_when_remote_has_sha_even_if_unrecorded(self):
        p = self.pub()
        sha = p.commit(self.tree, self.base, "x: y (Issue #1)\n")
        self.remote.push(sha, "feature/story-1-agent", "")        # pushed, crash before record
        p.push(sha, "")
        rec = self.rd.publish_steps()["push"]
        self.assertTrue(rec["skipped"])

    def test_push_lease_refuses_moved_head(self):
        p = self.pub()
        sha = p.commit(self.tree, self.base, "x\n")
        other = self.f.commit_on("feature/story-1-agent", {"z.txt": "z\n"})
        with self.assertRaises(publish.PublishError):
            p.push(sha, "")
        self.assertEqual(self.f.remote_head("feature/story-1-agent"), other)

    def test_round_comment_once_and_wip_promotion(self):
        self.gh.prs.append({"number": 5, "headRefName": "feature/story-1-agent",
                            "title": "WIP: feature/story-1-agent (agent failed)", "isDraft": True,
                            "url": "u/5"})
        body = self.rd.p("b.md"); body.write_text(publish.ROUND_MARKER.format(run_id="pub-test"))
        p = self.pub(mode="fix-pr")
        p.pr("t", body, round_body_file=body)
        self.assertEqual(self.gh.calls.count("comment"), 1)
        self.assertIn("ready", self.gh.calls)
        # crash before the pr step was recorded: the marker prevents a second comment
        self.rd.append("transition", to="PUBLISH")
        self.pub(mode="fix-pr").pr("t", body, round_body_file=body)
        self.assertEqual(self.gh.calls.count("comment"), 1)

    def test_landed_mismatch_fails(self):
        p = self.pub()
        sha = p.commit(self.tree, self.base, "x\n")
        p.push(sha, "")
        self.gh.head = "0" * 40
        with self.assertRaises(publish.PublishError):
            p.landed(sha, 1, self.tree)


class TestReportAndState(unittest.TestCase):
    def setUp(self):
        self.f = L.Fixture("fsm-rep")

    def tearDown(self):
        self.f.cleanup()

    def test_wip_strings_match_preflight(self):
        spec = importlib.util.spec_from_file_location("pf", str(L.TOOLING / "scripts" / "po-cycle-preflight.py"))
        pf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pf)
        title = report.wip_title("feature/story-1-agent")
        body = report.wip_body("validation", 1, "r")
        self.assertTrue(title.startswith("WIP:"))
        self.assertTrue(any(title.endswith(s) for s in pf._WIP_SESSION_FAILED_TITLE_SUFFIXES))
        self.assertTrue(any(body.startswith(p) for p in pf._WIP_SESSION_FAILED_BODY_PREFIXES))
        self.assertIn("FSM-Reason: validation", body)
        self.assertEqual(report.attempts_from_body(body), 1)

    def test_manifest_has_every_entrypoint_field(self):
        # The legacy entrypoint that wrote agent-result.json is gone; the
        # contract is now what its readers take from it: token_report.py and
        # agent-dispatch.sh's ledger_reconcile_exit (`result.get("<field>")`).
        import re
        read = set()
        tr = (L.TOOLING / "metrics" / "token_report.py").read_text()
        tr = tr[tr.index('result_path = container_dir / "agent-result.json"'):]
        tr = tr[:tr.index("container_calls, _ = collect(")]
        ad = (L.TOOLING / "scripts" / "agent-dispatch.sh").read_text()
        ad = ad[ad.index("ledger_reconcile_exit() {"):]
        ad = ad[:ad.index("\n}\n")]
        for src in (tr, ad):
            read |= set(re.findall(r'result\.get\("([a-z_]+)"\)', src))
        self.assertTrue({"pr_url", "validation_passed", "head_advanced", "usage", "pr_num"} <= read, read)
        self.assertTrue(read <= set(report.LEGACY_FIELDS), read - set(report.LEGACY_FIELDS))
        m = report.build_manifest(mode="issue", issue=1, pr_num=2, exit_code=0, model="m",
                                  effort="e", duration=3, pr_url="u", branch="b",
                                  final_state="REPORT", reason="", transitions=[], fix_rounds=0,
                                  start_tree="a", final_tree="b", pre_head="", post_head="c",
                                  sessions=[{"usage": {"total_tokens": 5}},
                                            {"usage": {"total_tokens": 7}}], run_id="r")
        for k in report.LEGACY_FIELDS + report.FSM_FIELDS:
            self.assertIn(k, m)
        self.assertTrue(m["validation_passed"])
        self.assertTrue(m["head_advanced"])
        self.assertEqual(m["usage_total"], {"total_tokens": 12})

    def test_ledger_format(self):
        os.environ["CFGMS_AGENT_LEDGER_DIR"] = str(self.f.root / "ledger")
        try:
            report.ledger_launch("cfg-agent-1", "issue", 1, None, "b", "m", None, "r", "implement", 1)
            report.ledger_exit("cfg-agent-1", "issue", 0, "r", "implement", 1, 5)
        finally:
            del os.environ["CFGMS_AGENT_LEDGER_DIR"]
        lines = (self.f.root / "ledger" / "ledger.jsonl").read_text().splitlines()
        a, b = (json.loads(x) for x in lines)
        self.assertEqual((a["event"], b["event"]), ("launch", "exit"))
        for r in (a, b):
            self.assertEqual(r["source"], "fsm-supervisor")
            self.assertEqual((r["run_id"], r["kind"], r["seq"]), ("r", "implement", 1))
        self.assertNotIn(" ", lines[0])   # compact separators, as agent-dispatch.sh writes

    def test_state_log_lock_active(self):
        rd = statemod.RunDir("story-1-x", base=self.f.root / "runs")
        rd.create({"mode": "issue"})
        rd.append("transition", to="AGENT", ctx={})
        with open(rd.state_file, "a") as fh:
            fh.write('{"torn": ')
        self.assertEqual(rd.last_transition()["to"], "AGENT")
        rd.append("note", x=1)
        self.assertEqual([r["seq"] for r in rd.records()], [1, 2])
        rd.acquire_lock()
        other = statemod.RunDir("story-1-x", base=self.f.root / "runs")
        self.assertTrue(other.is_locked())
        with self.assertRaises(statemod.LockBusy):
            other.acquire_lock()
        rd.release_lock()
        self.assertFalse(other.is_locked())
        rd.register_active("story-1")
        self.assertEqual(statemod.active_run("story-1", base=self.f.root / "runs"), "story-1-x")
        rd.clear_active("story-1")
        self.assertIsNone(statemod.active_run("story-1", base=self.f.root / "runs"))
        rd.beat()
        self.assertLess(rd.heartbeat_age(), 5)
        with self.assertRaises(ValueError):
            statemod.RunDir("../escape")

    def test_forbidden_gitdir(self):
        ws = self.f.root / "A"
        ws.mkdir()
        gitops.forbid_gitdir_under(ws)
        try:
            with self.assertRaises(PermissionError):
                gitops.run_git(ws / ".git", ["status"], home=self.f.root, gitconfig=self.f.root / "gc")
            with self.assertRaises(PermissionError):
                gitops.run_git(ws / "sub" / ".git", ["status"], home=self.f.root,
                               gitconfig=self.f.root / "gc")
        finally:
            gitops._FORBIDDEN_ROOTS.clear()


class TestBoardWriteError(unittest.TestCase):
    """A failed board write keeps GitHub's error text on one line (PR #131)."""

    def _board(self, tmp, body):
        script = Path(tmp) / "pq.sh"
        script.write_text(body)
        return adapters.Board(script=str(script))

    def test_failed_write_keeps_one_line_error_and_success_clears_it(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            b = self._board(tmp, 'if [ "$4" = bad ]; then printf "line one\\n\\033[31mrate limit\\r\\n" >&2; exit 4; fi\necho OK\n')
            self.assertFalse(b.update_field("I", "status", "bad"))
            self.assertEqual(b.last_error, "update-field exited 4: line one [31mrate limit")
            self.assertTrue(b.update_field("I", "status", "Ready"))
            self.assertEqual(b.last_error, "")

    def test_one_line_strips_control_characters(self):
        self.assertEqual(adapters.one_line("a\nb\x1b[0m\t c"), "a b [0m c")


class TestNeutralForm(unittest.TestCase):
    """The fixed form of a private run's pull request (publish.neutral_*)."""

    def test_packages_are_the_directories_of_the_changed_files(self):
        self.assertEqual(publish.changed_packages(["b/x.go", "a/y/z.go", "a/y/w.go", "top.md"]),
                         [".", "a/y", "b"])

    def test_the_title_names_the_directories_and_nothing_else(self):
        self.assertEqual(publish.neutral_title(["pkg/store", "pkg/web"], 2), "pkg: update pkg/store, pkg/web")
        self.assertEqual(publish.neutral_title([".", "a"], 2), "repo: update root, a")
        self.assertEqual(publish.neutral_title(["a", "b", "c", "d", "e"], 5), "a: update a, b, c and 2 more")

    def test_a_scope_that_is_not_a_valid_scope_is_repo(self):
        self.assertEqual(publish.neutral_title(["Web/app"], 1), "web: update Web/app")
        self.assertEqual(publish.neutral_title(["_x"], 1), "repo: update _x")

    def test_no_name_left_is_the_generic_title(self):
        self.assertEqual(publish.neutral_title([], 3), publish.GENERIC_TITLE)

    def test_a_title_is_always_a_valid_subject_within_the_length_cap(self):
        import submit
        for pk in (["x" * 200], ["a/" + "b" * 60, "c" * 60, "d" * 60], ["#12"], ["a@b"]):
            title = publish.neutral_title(pk, len(pk))
            self.assertEqual(submit.validate_subject(title), title)
            self.assertLessEqual(len(title), submit.SUBJECT_MAX_CHARS)

    def test_names_that_look_like_a_reference_or_a_commit_are_left_out(self):
        for bad in ("gh-12", "GH-4021", "a/gh-7", "deadbeef", "0123456", "a/" + "f" * 40, "ABCDEF1"):
            self.assertFalse(publish.showable(bad), bad)
        for good in ("gh-pages", "abcdef", "f" * 41, "cafe", "deadbeefz", "gh-x1"):
            self.assertTrue(publish.showable(good), good)

    def test_a_directory_name_is_shown_only_in_plain_characters(self):
        self.assertTrue(publish.showable("a/b_c-d.e"))
        self.assertTrue(publish.showable("."))
        for bad in ("a b", "a@b", "\u00e9", "a;b", "-a", "a`b"):
            self.assertFalse(publish.showable(bad), bad)

    def test_the_summary_has_the_directories_and_the_count_of_files(self):
        self.assertEqual(publish.neutral_summary(["a", "."], 2, 5), "Packages changed: `a`, `root`.\nFiles changed: 5.\n")
        self.assertEqual(publish.neutral_summary(["a"], 3, 1), "Packages changed: `a` and 2 more.\nFiles changed: 1.\n")
        self.assertEqual(publish.neutral_summary([], 1, 1), "Packages changed: other.\nFiles changed: 1.\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
