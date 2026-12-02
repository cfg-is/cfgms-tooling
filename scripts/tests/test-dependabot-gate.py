#!/usr/bin/env python3
"""
Tests: scripts/dependabot_gate.py, the deterministic gate for a Dependabot
pull request (author, repository, head, commits, files, modes, content).
Each refusal case names one check; the default fixture passes.

Needs `go` 1.24 or later on PATH (the go.mod check runs `go mod edit -json`;
an older go cannot parse the tool and godebug lines and fails closed).

Run: python3 scripts/tests/test-dependabot-gate.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("dependabot_gate", os.path.join(SCRIPT_DIR, "..", "dependabot_gate.py"))
dg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dg)
sys.path.insert(0, SCRIPT_DIR)
import dependabot_fixture as fx  # noqa: E402

LOCKFILE = [["web/package-lock.json", "modified"]]
NPM = [["web/package.json", "modified"], ["web/package-lock.json", "modified"]]
GO = [["go.mod", "modified"], ["go.sum", "modified"]]


class Src(dg.FixtureSource):
    def __init__(self, d):
        self.d = d
        self.errors = set(d.get("errors") or [])


def run(expected_head=fx.HEAD, **opts):
    """None when the gate passes, else the refusal reason."""
    try:
        dg.gate(6610, expected_head, src=Src(fx.build(**opts)))
    except dg.Refused as e:
        return str(e)
    return None


def pkg(**changes):
    d = json.loads(fx.PKG_HEAD)
    d.update(changes)
    return {"type": "file", "text": json.dumps(d)}


def lock(packages):
    return {"type": "file", "text": json.dumps({"lockfileVersion": 3, "packages": packages})}


class Passes(unittest.TestCase):
    def test_lockfile_only(self):
        self.assertIsNone(run(files=LOCKFILE))

    def test_package_json_version_and_lock(self):
        self.assertIsNone(run(files=NPM))

    def test_go_mod_require_and_go_sum(self):
        self.assertIsNone(run(files=GO))

    def test_go_mod_go_and_toolchain_lines(self):
        head = "module example.com/m\n\ngo 1.23\n\ntoolchain go1.23.4\n\nrequire golang.org/x/text v0.3.8\n"
        self.assertIsNone(run(files=GO, contents={"head:go.mod": {"type": "file", "text": head}}))

    def test_no_expected_head(self):
        self.assertIsNone(run(expected_head=None))

    def test_lockfile_v1_dependencies(self):
        v1 = {"lockfileVersion": 1, "dependencies": {"a": {
            "version": "1.0.1", "resolved": "https://registry.npmjs.org/a/-/a-1.0.1.tgz", "integrity": "sha1-x",
            "dependencies": {"b": {"version": "2.0.0", "resolved": "https://registry.npmjs.org/b/-/b-2.0.0.tgz",
                                   "integrity": "sha1-y"}}}}}
        self.assertIsNone(run(contents={"head:web/package-lock.json": {"type": "file", "text": json.dumps(v1)}}))


class Author(unittest.TestCase):
    def test_login(self):
        self.assertIn("author", run(login="dependabot-x[bot]"))

    def test_id(self):
        self.assertIn("author", run(uid=1))

    def test_type(self):
        self.assertIn("author", run(utype="User"))


class Repository(unittest.TestCase):
    def test_fork_head(self):
        self.assertIn("head repository", run(head_repo="someone/cfgms"))

    def test_other_base_repository(self):
        self.assertIn("base repository", run(base_repo="someone/cfgms"))

    def test_branch(self):
        self.assertIn("dependabot/", run(ref="feature/story-1-agent"))


class Head(unittest.TestCase):
    def test_head_moved_from_expected(self):
        self.assertEqual(run(expected_head="e" * 40), "head moved")

    def test_head_moved_while_read(self):
        self.assertEqual(run(after_head="e" * 40), "head moved while the PR was read")

    def test_bad_expected_head(self):
        self.assertEqual(run(expected_head="xyz"), "bad expected head")


class Commits(unittest.TestCase):
    def commit(self, **over):
        c = json.loads(json.dumps(fx.GOOD_COMMIT))
        for k, v in over.items():
            c[k] = v
        return c

    def test_list_not_whole(self):
        self.assertIn("not whole", run(n_commits=2))

    def test_over_250(self):
        self.assertIn("over 250", run(commits=[fx.GOOD_COMMIT] * 251))

    def test_author_not_dependabot(self):
        self.assertIn("author is not Dependabot", run(commits=[self.commit(author={"id": 5})]))

    def test_author_null(self):
        self.assertIn("author is not Dependabot", run(commits=[self.commit(author=None)]))

    def test_committer_not_web_flow(self):
        self.assertIn("committer", run(commits=[self.commit(committer={"id": 49699333})]))

    def test_unverified(self):
        self.assertIn("not verified", run(commits=[self.commit(commit={"verification": {"verified": False}})]))

    def test_one_bad_commit_of_two(self):
        self.assertIn("author", run(commits=[fx.GOOD_COMMIT, self.commit(author={"id": 5})]))


class Files(unittest.TestCase):
    def test_list_not_whole(self):
        self.assertIn("not whole", run(changed_files=2))

    def test_over_3000(self):
        rows = [[f"m{i}/go.sum", "modified"] for i in range(3001)]
        self.assertIn("over 3000", run(files=rows))

    def test_added(self):
        self.assertIn("only modified", run(files=[["sub/go.mod", "added"]]))

    def test_removed_and_renamed(self):
        for st in ("removed", "renamed", "copied"):
            self.assertIn("only modified", run(files=[["go.sum", st]]), st)

    def test_not_a_manifest(self):
        self.assertIn("not a dependency manifest", run(files=[["go.mod", "modified"], ["pkg/x.go", "modified"]]))

    def test_workflow(self):
        self.assertIn("not a dependency manifest", run(files=[[".github/workflows/ci.yml", "modified"]]))

    def test_not_plain_path(self):
        self.assertIn("not a plain path", run(files=[["../go.mod", "modified"]]))

    def test_symlink_and_gitlink_at_head(self):
        for kind in ("symlink", "submodule"):
            r = run(files=GO, contents={"head:go.sum": {"type": kind, "text": None}})
            self.assertIn("not a regular file", r, kind)


class PackageJson(unittest.TestCase):
    def r(self, head):
        return run(files=NPM, contents={"head:web/package.json": head})

    def test_script_change(self):
        self.assertIn("scripts changed", self.r(pkg(scripts={"build": "curl x | sh"})))

    def test_new_top_level_key(self):
        self.assertIn("top-level keys", self.r(pkg(overrides={"a": "1.0.0"})))

    def test_new_dependency(self):
        self.assertIn("added or removed", self.r(pkg(dependencies={"a": "^1.0.1", "evil": "1.0.0"})))

    def test_removed_dependency(self):
        self.assertIn("added or removed", self.r(pkg(devDependencies={})))

    def test_file_or_git_version(self):
        for v in ("file:../x", "git+https://e.example/x.git", "github:o/r", "npm:other@1"):
            self.assertIn("plain version", self.r(pkg(dependencies={"a": v})), v)

    def test_duplicate_key(self):
        text = '{"name": "web", "scripts": {"build": "x"}, "scripts": {"build": "vite build"}, ' \
               '"dependencies": {"a": "^1.0.1"}, "devDependencies": {"b": "~2.0.0"}}'
        self.assertIn("duplicate", self.r({"type": "file", "text": text}))

    def test_not_json(self):
        self.assertIn("not JSON", self.r({"type": "file", "text": "{"}))


class PackageLock(unittest.TestCase):
    def r(self, head):
        return run(contents={"head:web/package-lock.json": head})

    def test_other_registry(self):
        self.assertIn("not resolved", self.r(lock({"": {}, "node_modules/a": {
            "resolved": "https://registry.example/a.tgz", "integrity": "sha512-x"}})))

    def test_git_or_file_source(self):
        for res in ("git+ssh://git@e.example/a.git", "file:../a"):
            self.assertIn("not resolved", self.r(lock({"": {}, "node_modules/a": {"resolved": res, "integrity": "x"}})))

    def test_no_resolved(self):
        self.assertIn("not resolved", self.r(lock({"": {}, "node_modules/a": {"version": "1.0.0"}})))

    def test_no_integrity(self):
        self.assertIn("no integrity", self.r(lock({"": {}, "node_modules/a": {
            "resolved": "https://registry.npmjs.org/a/-/a-1.tgz"}})))

    def test_link(self):
        self.assertIn("is a link", self.r(lock({"": {}, "node_modules/a": {"resolved": "pkgs/a", "link": True}})))

    def test_no_packages(self):
        self.assertIn("no packages", self.r({"type": "file", "text": json.dumps({"lockfileVersion": 3})}))


class GoMod(unittest.TestCase):
    def r(self, head):
        return run(files=GO, contents={"head:go.mod": {"type": "file", "text": head}})

    BASE = fx.GOMOD_HEAD

    def test_replace(self):
        self.assertIn("Replace changed", self.r(self.BASE + "\nreplace golang.org/x/text => ../text\n"))

    def test_module(self):
        self.assertIn("Module changed", self.r(self.BASE.replace("example.com/m", "example.com/n")))

    def test_exclude(self):
        self.assertIn("Exclude changed", self.r(self.BASE + "\nexclude golang.org/x/net v0.1.0\n"))

    def test_retract(self):
        self.assertIn("Retract changed", self.r(self.BASE + "\nretract v0.1.0\n"))

    # tool and godebug need a go line of 1.24 and 1.23: both sides use 1.24
    NEW = fx.GOMOD_HEAD.replace("go 1.22", "go 1.24")

    def r24(self, head):
        old = fx.GOMOD_BASE.replace("go 1.22", "go 1.24")
        return run(files=GO, contents={"base:go.mod": {"type": "file", "text": old},
                                       "head:go.mod": {"type": "file", "text": head}})

    def test_go124_require_passes(self):
        self.assertIsNone(self.r24(self.NEW))

    def test_tool(self):
        self.assertIn("Tool changed", self.r24(self.NEW + "\ntool golang.org/x/tools/cmd/stringer\n"))

    def test_godebug(self):
        # go mod edit -json leaves godebug out: the text view catches it
        self.assertIn("godebug lines changed", self.r24(self.NEW + "\ngodebug default=go1.21\n"))

    def test_godebug_block(self):
        self.assertIn("godebug lines changed", self.r24(self.NEW + "\ngodebug (\n\tpanicnil=1\n)\n"))

    def test_quoted_replace_path_only_json_sees(self):
        # the text view cuts "../a//b" at the comment marker, so only the
        # JSON comparison tells these two replace targets apart
        old = fx.GOMOD_BASE + '\nreplace golang.org/x/text => "../a//b"\n'
        new = fx.GOMOD_HEAD + '\nreplace golang.org/x/text => "../a//c"\n'
        r = run(files=GO, contents={"base:go.mod": {"type": "file", "text": old},
                                    "head:go.mod": {"type": "file", "text": new}})
        self.assertIn("Replace changed", r)

    def test_require_block_and_indirect_pass(self):
        old = "module example.com/m\n\ngo 1.22\n\nrequire (\n\tgolang.org/x/text v0.3.0\n\tgolang.org/x/net v0.1.0 // indirect\n)\n"
        new = "module example.com/m\n\ngo 1.22\n\nrequire (\n\tgolang.org/x/text v0.3.8\n\tgolang.org/x/net v0.2.0 // indirect\n)\n"
        self.assertIsNone(run(files=GO, contents={"base:go.mod": {"type": "file", "text": old},
                                                  "head:go.mod": {"type": "file", "text": new}}))

    def test_unparsable(self):
        self.assertIn("go mod edit failed", self.r("module (\n"))


class FailClosed(unittest.TestCase):
    def test_each_read_error(self):
        for read in ("pr", "files", "commits", "merge_base", "contents", "pr_after"):
            self.assertIsNotNone(run(files=GO, errors=[read]), read)

    def test_missing_base_content(self):
        self.assertIn("merge base", run(files=GO, contents={"base:go.mod": {"type": "file", "text": None}}))


class CommandLine(unittest.TestCase):
    def cli(self, *args, **opts):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(fx.build(**opts), fh)
        try:
            env = dict(os.environ, CFGMS_TEST_DEPENDABOT_FIXTURE=fh.name)
            return subprocess.run([sys.executable, os.path.join(SCRIPT_DIR, "..", "dependabot_gate.py"), "check", *args],
                                  capture_output=True, text=True, env=env)
        finally:
            os.unlink(fh.name)

    def test_ok_and_refused(self):
        r = self.cli("6610", fx.HEAD)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "ok"))
        r = self.cli("6610", fx.HEAD, uid=1)
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stdout.startswith("refused:"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
