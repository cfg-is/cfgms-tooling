#!/usr/bin/env python3
"""
Tests: scripts/adr_publish.py (scripts/adr-publish.sh) and the review-pr hook
(agent-dispatch.sh _adr_verify_line).

Every refusal rule of publish and verify, the byte-equal check, idempotency
and the CFGMS_AUTONOMOUS refusal. No network: a stand-in `gh` on PATH serves
the issue and pull request from a JSON state file, clones a local bare
repository in place of cfg-is/cfgms, and logs every call.

Run: python3 scripts/tests/test-adr-publish.py
"""
import base64
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(SCRIPT_DIR, "..")
PY = os.path.join(SCRIPTS, "adr_publish.py")
SH = os.path.join(SCRIPTS, "adr-publish.sh")
DISPATCH = os.path.join(SCRIPTS, "agent-dispatch.sh")
spec = importlib.util.spec_from_file_location("adr_publish", PY)
ap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ap)

PATH_OK = "docs/architecture/decisions/038-example-decision.md"
TEXT_OK = "# ADR-038: Example Decision — one\n\n**Status:** Accepted\n\n\tTabbed line.\nLast line.\n"
REEVE = {"__typename": "Bot", "login": "cfg-reeve"}
FOUNDER = {"__typename": "User", "login": "founder-a"}


def body_with(text=TEXT_OK, path=PATH_OK, replace=False, before="Intro text.\n\n", after="\n\nAfter.\n"):
    begin = '<!-- adr-publish begin path="%s"%s -->' % (path, " replace" if replace else "")
    return before + begin + "\n" + text + "<!-- adr-publish end -->" + after


def issue_with(body=None, author=REEVE, locked=True, editor=REEVE, edits=None, last_edited="2026-12-01T00:00:00Z"):
    if edits is None:
        edits = [REEVE, REEVE]
    return {"number": 7, "locked": locked, "body": body_with() if body is None else body,
            "lastEditedAt": last_edited, "author": author, "editor": editor,
            "userContentEdits": {"totalCount": len(edits), "nodes": [{"editor": e} for e in edits]}}


FAKE_GH = r'''#!/usr/bin/env python3
import base64, json, os, subprocess, sys
state_file = os.environ["FAKE_GH_STATE"]
with open(state_file) as f:
    st = json.load(f)
with open(os.environ["FAKE_GH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
a = sys.argv[1:]
def out(obj):
    sys.stdout.write(json.dumps(obj)); sys.exit(0)
if st.get("broken"):
    sys.exit(1)
if a[:2] == ["api", "graphql"]:
    q = a[a.index("-f") + 1]
    if "issue(number" in q:
        out({"data": {"repository": {"issue": st.get("issue")}}})
    if "closingIssuesReferences" in q:
        out({"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"totalCount": st.get("closing", 0)}}}}})
    sys.exit(1)
if a[:2] == ["pr", "list"]:
    out(st.get("prs", []))
if a[:2] == ["pr", "create"]:
    print("https://github.com/cfg-is/cfgms/pull/999"); sys.exit(0)
if a[:2] == ["repo", "clone"]:
    dest = a[3]
    extra = a[a.index("--") + 1:] if "--" in a else []
    r = subprocess.run(["git", "clone"] + extra + ["file://" + st["remote"], dest])
    sys.exit(r.returncode)
if a[0] == "api":
    url = a[-1]
    if url.endswith("/files?per_page=100"):
        out(st.get("files", []))
    if "/contents/" in url:
        path, ref = url.split("/contents/", 1)[1].split("?ref=")
        ls = subprocess.run(["git", "-C", st["remote"], "ls-tree", ref, "--", path],
                            capture_output=True, text=True).stdout.split()
        if not ls:
            sys.exit(1)
        mode, _, obj = ls[0], ls[1], ls[2]
        data = subprocess.run(["git", "-C", st["remote"], "cat-file", "blob", obj], capture_output=True).stdout
        kind = {"120000": "symlink"}.get(mode, "file")
        out({"type": kind, "encoding": "base64", "content": base64.encodebytes(data).decode()})
    if "/pulls/" in url:
        out(st.get("pr"))
sys.exit(1)
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="adr-publish-test-")
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)
        gh = os.path.join(self.bin, "gh")
        with open(gh, "w") as f:
            f.write(FAKE_GH)
        os.chmod(gh, 0o755)
        self.state_file = os.path.join(self.tmp, "state.json")
        self.log = os.path.join(self.tmp, "gh.log")
        open(self.log, "w").close()
        gitcfg = os.path.join(self.tmp, "gitconfig")
        with open(gitcfg, "w") as f:
            f.write("[init]\n\tdefaultBranch = develop\n[protocol \"file\"]\n\tallow = always\n")
        self.env = dict(os.environ)
        for k in ("CFGMS_AUTONOMOUS", "GH_TOKEN", "GITHUB_TOKEN"):
            self.env.pop(k, None)
        self.env.update({
            "PATH": self.bin + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_GH_STATE": self.state_file, "FAKE_GH_LOG": self.log,
            "GIT_CONFIG_GLOBAL": gitcfg, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "TMPDIR": self.tmp,
        })
        self.remote = os.path.join(self.tmp, "remote.git")
        self._make_remote()
        self.state = {"remote": self.remote, "issue": issue_with(), "prs": []}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args, cwd=None):
        return subprocess.run(["git"] + list(args), cwd=cwd, env=self.env, capture_output=True,
                              check=True, timeout=60).stdout

    def _make_remote(self):
        work = os.path.join(self.tmp, "seed")
        os.makedirs(os.path.join(work, "docs/architecture/decisions"))
        with open(os.path.join(work, "docs/architecture/decisions/001-old.md"), "w") as f:
            f.write("# ADR-001: Old\n")
        with open(os.path.join(work, "README.md"), "w") as f:
            f.write("seed\n")
        self.git("init", "-q", "-b", "develop", cwd=work)
        self.git("add", ".", cwd=work)
        self.git("commit", "-q", "-m", "seed", cwd=work)
        self.git("init", "-q", "--bare", "-b", "develop", self.remote)
        self.git("push", "-q", self.remote, "develop", cwd=work)
        self.seed = work

    def seed_commit(self, path, content, symlink=False):
        full = os.path.join(self.seed, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        if symlink:
            os.symlink(content, full)
        else:
            with open(full, "wb") as f:
                f.write(content.encode() if isinstance(content, str) else content)
        self.git("add", path, cwd=self.seed)
        self.git("commit", "-q", "-m", "add " + path, cwd=self.seed)
        self.git("push", "-q", self.remote, "develop", cwd=self.seed)

    def run_cli(self, *args, env_extra=None, script=PY):
        with open(self.state_file, "w") as f:
            json.dump(self.state, f)
        env = dict(self.env)
        env.update(env_extra or {})
        cmd = [script] + list(args) if script == SH else [sys.executable, script] + list(args)
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout.strip(), r.stderr

    def gh_calls(self):
        with open(self.log) as f:
            return [json.loads(line) for line in f if line.strip()]

    def remote_file(self, ref, path):
        return self.git("-C", self.remote, "show", "%s:%s" % (ref, path))

    def remote_has_branch(self, branch):
        return bool(self.git("-C", self.remote, "branch", "--list", branch).strip())


# ── the block ──────────────────────────────────────────────────────────────

class Block(unittest.TestCase):
    def test_good_block_is_the_bytes_between_the_markers(self):
        b = ap.parse_block(body_with())
        self.assertEqual(b["path"], PATH_OK)
        self.assertEqual(b["number"], "038")
        self.assertFalse(b["replace"])
        self.assertEqual(b["text"], TEXT_OK.encode("utf-8"))
        self.assertEqual(b["sha256"], hashlib.sha256(TEXT_OK.encode()).hexdigest())
        self.assertEqual(b["title"], "Example Decision — one")

    def test_replace_marker(self):
        self.assertTrue(ap.parse_block(body_with(replace=True))["replace"])

    def refused(self, body, reason):
        with self.assertRaises(ap.Refusal) as cm:
            ap.parse_block(body)
        self.assertEqual(cm.exception.reason, reason, repr(body)[:200])

    def test_no_block(self):
        self.refused("just text\n", "no_block")
        self.refused(None, "no_body")

    def test_not_exactly_one_block(self):
        self.refused(body_with() + body_with(), "not_exactly_one_block")
        self.refused(body_with().replace("<!-- adr-publish end -->", ""), "not_exactly_one_block")
        self.refused(body_with(after="\n<!-- adr-publish end -->\n"), "not_exactly_one_block")

    def test_end_before_begin(self):
        body = "<!-- adr-publish end -->\n" + '<!-- adr-publish begin path="%s" -->\n' % PATH_OK + TEXT_OK
        self.refused(body, "malformed_block")

    def test_empty_text(self):
        self.refused(body_with(text=""), "empty_text")

    def test_malformed_markers(self):
        for bad in (' <!-- adr-publish end -->', '<!-- adr-publish end --> ', '<!-- adr-publish END -->',
                    '<!-- adr-publish begin path=%s -->' % PATH_OK,
                    '<!-- adr-publish begin path="%s"  -->' % PATH_OK,
                    '<!-- adr-publish begin path="%s" replace  -->' % PATH_OK,
                    '<!-- adr-publish begin path="%s" -->\r' % PATH_OK,
                    'text <!-- adr-publish end -->'):
            self.refused(body_with() + "\n" + bad + "\n", "malformed_marker")

    def test_path_rules(self):
        for bad in ("docs/architecture/decisions/../x/038-a.md", "docs/architecture/decisions/38-a.md",
                    "docs/architecture/decisions/0380-a.md", "docs/architecture/decisions/038-A.md",
                    "docs/architecture/decisions/038-a--b.md", "docs/architecture/decisions/038-a-.md",
                    "docs/architecture/decisions/038-.md", "docs/architecture/decisions/038-a.MD",
                    "docs/architecture/decisions/038-a.md.txt", "docs/architecture/038-a.md",
                    "docs/architecture/decisions/sub/038-a.md", "docs/product/038-a.md",
                    "/docs/architecture/decisions/038-a.md", "docs/architecture/decisions/038-é.md",
                    "docs/architecture/decisions/038-a_b.md", "docs/architecture/decisions//038-a.md"):
            self.refused(body_with(path=bad), "malformed_marker")

    def test_path_length(self):
        long_path = "docs/architecture/decisions/038-" + "-".join(["abcdefghij"] * 9) + ".md"
        self.assertGreater(len(long_path), 120)
        self.refused(body_with(path=long_path, text="# ADR-038: X\n"), "bad_path")

    def test_heading_must_name_the_path_number(self):
        self.refused(body_with(text="# ADR-039: Other\n"), "heading_mismatch")
        self.refused(body_with(text="ADR-038: No hash\n"), "heading_mismatch")
        self.refused(body_with(text="\n# ADR-038: Late\n"), "heading_mismatch")
        self.refused(body_with(text="# ADR-038:\n"), "heading_mismatch")
        self.refused(body_with(text="# ADR-038: trailing \n"), "heading_mismatch")

    def test_control_characters(self):
        for ch in ("\r", "\x00", "\x1b", "\x07", "\x7f", "\x85", "\x0b", "\x0c"):
            self.refused(body_with(text="# ADR-038: X\nbad" + ch + "here\n"), "control_character")

    def test_bidi_and_bom(self):
        for ch in ("‮", "⁦", "‏", "﻿", "؜"):
            self.refused(body_with(text="# ADR-038: X\nbad" + ch + "here\n"), "bidi_or_bom_character")

    def test_not_utf8(self):
        self.refused(body_with(text="# ADR-038: X\n\ud800\n"), "not_utf8")

    def test_too_large(self):
        self.refused(body_with(text="# ADR-038: X\n" + "a" * (ap.MAX_TEXT + 1) + "\n"), "text_too_large")

    def test_tab_and_unicode_text_are_kept(self):
        self.assertIn(b"\tTabbed", ap.parse_block(body_with())["text"])


class IssueRules(unittest.TestCase):
    def refused(self, issue, reason):
        with self.assertRaises(ap.Refusal) as cm:
            ap.check_issue(issue)
        self.assertEqual(cm.exception.reason, reason)

    def test_good_issue(self):
        ap.check_issue(issue_with())
        ap.check_issue(issue_with(editor=None, edits=[], last_edited=None))  # never edited

    def test_author_must_be_reeves_app(self):
        self.refused(issue_with(author=FOUNDER), "author_not_reeve")
        self.refused(issue_with(author={"__typename": "User", "login": "cfg-reeve"}), "author_not_reeve")
        self.refused(issue_with(author={"__typename": "Bot", "login": "cfg-reeve2"}), "author_not_reeve")
        self.refused(issue_with(author=None), "author_not_reeve")

    def test_issue_must_be_locked(self):
        self.refused(issue_with(locked=False), "issue_not_locked")
        self.refused(issue_with(locked=None), "issue_not_locked")

    def test_last_editor_must_be_reeve(self):
        self.refused(issue_with(editor=FOUNDER), "last_editor_not_reeve")
        self.refused(issue_with(editor={"__typename": "User", "login": "cfg-reeve"}), "last_editor_not_reeve")

    def test_every_edit_must_be_reeve(self):
        self.refused(issue_with(edits=[REEVE, FOUNDER, REEVE]), "edit_by_other_than_reeve")
        self.refused(issue_with(edits=[REEVE, None]), "edit_by_other_than_reeve")

    def test_edit_history_must_be_whole(self):
        i = issue_with()
        i["userContentEdits"]["totalCount"] = 3
        self.refused(i, "edit_history_unreadable")
        self.refused(issue_with(edits=[REEVE] * (ap.MAX_EDITS + 1)), "edit_history_unreadable")
        i = issue_with()
        i["userContentEdits"] = None
        self.refused(i, "edit_history_unreadable")
        self.refused(issue_with(editor=None), "edit_history_unreadable")  # edited, editor gone
        self.refused(issue_with(edits=[]), "edit_history_unreadable")


# ── publish ────────────────────────────────────────────────────────────────

class Publish(Base):
    def test_publish_writes_the_bytes_and_opens_the_pr(self):
        rc, out, err = self.run_cli("7")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out, "ADR_PUBLISH:opened https://github.com/cfg-is/cfgms/pull/999")
        self.assertEqual(self.remote_file("adr/issue-7", PATH_OK), TEXT_OK.encode("utf-8"))
        changed = self.git("-C", self.remote, "diff", "--name-only", "develop", "adr/issue-7").decode().split()
        self.assertEqual(changed, [PATH_OK])
        msg = self.git("-C", self.remote, "log", "-1", "--format=%B", "adr/issue-7").decode()
        self.assertTrue(msg.startswith("docs: add ADR 038 Example Decision — one (Issue #7)\n"), msg)
        self.assertIn("Refs #7", msg)
        sha = hashlib.sha256(TEXT_OK.encode()).hexdigest()
        self.assertIn(sha, msg)
        create = [c for c in self.gh_calls() if c[:2] == ["pr", "create"]]
        self.assertEqual(len(create), 1)
        c = create[0]
        self.assertEqual(c[c.index("--base") + 1], "develop")
        self.assertEqual(c[c.index("--head") + 1], "adr/issue-7")
        self.assertEqual(c[c.index("--repo") + 1], "cfg-is/cfgms")
        body = c[c.index("--body") + 1]
        self.assertIn(sha, body)
        self.assertIn("Refs #7", body)
        for kw in ("fix", "fixes", "fixed", "close", "closes", "closed", "resolve", "resolves", "resolved"):
            self.assertNotIn(kw + " #", (body + msg).lower(), kw)

    def test_shell_wrapper_runs_it(self):
        rc, out, _ = self.run_cli("7", script=SH)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.startswith("ADR_PUBLISH:opened "))

    def test_refused_when_autonomous(self):
        for v in ("true", "1", "yes", "TRUE"):
            rc, out, _ = self.run_cli("7", env_extra={"CFGMS_AUTONOMOUS": v})
            self.assertEqual(rc, 1, v)
            self.assertTrue(out.startswith("ADR_PUBLISH:refused:autonomous"), out)
        self.assertEqual(self.gh_calls(), [])
        self.assertFalse(self.remote_has_branch("adr/issue-7"))
        rc, out, _ = self.run_cli("7", env_extra={"CFGMS_AUTONOMOUS": "false"})
        self.assertEqual(rc, 0, out)

    def test_issue_rules_refuse_before_any_clone(self):
        cases = [(issue_with(author=FOUNDER), "author_not_reeve"),
                 (issue_with(locked=False), "issue_not_locked"),
                 (issue_with(editor=FOUNDER), "last_editor_not_reeve"),
                 (issue_with(edits=[REEVE, FOUNDER]), "edit_by_other_than_reeve"),
                 (issue_with(body="no block"), "no_block"),
                 (issue_with(body=body_with(text="# ADR-038: X\r\n")), "control_character"),
                 (None, "issue_not_found")]
        for issue, reason in cases:
            self.state["issue"] = issue
            open(self.log, "w").close()
            rc, out, _ = self.run_cli("7")
            self.assertEqual(rc, 1, reason)
            self.assertTrue(out.startswith("ADR_PUBLISH:refused:" + reason), out)
            self.assertFalse([c for c in self.gh_calls() if c[:2] in (["repo", "clone"], ["pr", "create"])])
        self.assertFalse(self.remote_has_branch("adr/issue-7"))

    def test_path_exists_refused(self):
        self.seed_commit(PATH_OK, "old\n")
        rc, out, _ = self.run_cli("7")
        self.assertEqual(rc, 1)
        self.assertTrue(out.startswith("ADR_PUBLISH:refused:path_exists"), out)
        self.assertFalse(self.remote_has_branch("adr/issue-7"))

    def test_number_taken_refused(self):
        self.seed_commit("docs/architecture/decisions/038-other.md", "x\n")
        rc, out, _ = self.run_cli("7")
        self.assertTrue(out.startswith("ADR_PUBLISH:refused:adr_number_taken"), out)
        self.state["issue"] = issue_with(body=body_with(replace=True))
        rc, out, _ = self.run_cli("7")
        self.assertTrue(out.startswith("ADR_PUBLISH:refused:replace_target_missing"), out)

    def test_replace(self):
        self.seed_commit(PATH_OK, "old text\n")
        self.state["issue"] = issue_with(body=body_with(replace=True))
        rc, out, _ = self.run_cli("7")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.remote_file("adr/issue-7", PATH_OK), TEXT_OK.encode())
        msg = self.git("-C", self.remote, "log", "-1", "--format=%s", "adr/issue-7").decode()
        self.assertTrue(msg.startswith("docs: replace ADR 038 "), msg)

    def test_replace_needs_the_file(self):
        self.state["issue"] = issue_with(body=body_with(replace=True))
        rc, out, _ = self.run_cli("7")
        self.assertTrue(out.startswith("ADR_PUBLISH:refused:replace_target_missing"), out)

    def test_replace_refuses_a_symlink(self):
        self.seed_commit(PATH_OK, "001-old.md", symlink=True)
        self.state["issue"] = issue_with(body=body_with(replace=True))
        rc, out, _ = self.run_cli("7")
        self.assertTrue(out.startswith("ADR_PUBLISH:refused:replace_target_missing"), out)
        self.assertFalse(self.remote_has_branch("adr/issue-7"))

    def test_replace_with_same_text_is_no_change(self):
        self.seed_commit(PATH_OK, TEXT_OK)
        self.state["issue"] = issue_with(body=body_with(replace=True))
        rc, out, _ = self.run_cli("7")
        self.assertTrue(out.startswith("ADR_PUBLISH:refused:no_change"), out)

    def test_idempotent_when_a_pr_exists(self):
        self.state["prs"] = [{"number": 5, "state": "OPEN", "url": "u"}]
        rc, out, _ = self.run_cli("7")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "ADR_PUBLISH:exists pr #5 OPEN u")
        self.assertFalse([c for c in self.gh_calls() if c[:2] in (["repo", "clone"], ["pr", "create"])])
        self.assertFalse(self.remote_has_branch("adr/issue-7"))

    def test_idempotent_when_the_branch_exists(self):
        self.git("push", "-q", self.remote, "develop:refs/heads/adr/issue-7", cwd=self.seed)
        before = self.git("-C", self.remote, "rev-parse", "adr/issue-7")
        rc, out, _ = self.run_cli("7")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "ADR_PUBLISH:exists branch adr/issue-7")
        self.assertEqual(self.git("-C", self.remote, "rev-parse", "adr/issue-7"), before)
        self.assertFalse([c for c in self.gh_calls() if c[:2] == ["pr", "create"]])

    def test_second_run_changes_nothing(self):
        self.assertEqual(self.run_cli("7")[0], 0)
        head = self.git("-C", self.remote, "rev-parse", "adr/issue-7")
        self.state["prs"] = [{"number": 999, "state": "OPEN", "url": "u"}]
        rc, out, _ = self.run_cli("7")
        self.assertEqual((rc, out), (0, "ADR_PUBLISH:exists pr #999 OPEN u"))
        self.assertEqual(self.git("-C", self.remote, "rev-parse", "adr/issue-7"), head)

    def test_usage(self):
        for args in ((), ("x",), ("0",), ("7", "8"), ("-7",), ("verify",), ("verify", "x"),
                     ("verify", "5", "--head"), ("verify", "5", "--head", "abc")):
            rc, _, _ = self.run_cli(*args)
            self.assertEqual(rc, 2, args)


# ── verify ─────────────────────────────────────────────────────────────────

class PRBase(Base):
    """A published pull request in the stand-in state."""

    def published(self, issue=None):
        if issue is not None:
            self.state["issue"] = issue
        rc, out, _ = self.run_cli("7")
        self.assertEqual(rc, 0, out)
        self.set_pr()

    def set_pr(self, ref="adr/issue-7", repo="cfg-is/cfgms", base="develop"):
        sha = self.git("-C", self.remote, "rev-parse", ref).decode().strip()
        rows = []
        for line in self.git("-C", self.remote, "diff", "--name-status", "-M", "develop", sha).decode().splitlines():
            parts = line.split("\t")
            st = {"A": "added", "M": "modified", "D": "removed"}.get(parts[0][0], "renamed")
            row = {"filename": parts[-1], "status": st}
            if st == "renamed":
                row["previous_filename"] = parts[1]
            rows.append(row)
        self.state["pr"] = {"head": {"ref": ref, "sha": sha, "repo": {"full_name": repo}}, "base": {"ref": base}}
        self.state["files"] = rows
        self.state["closing"] = 0
        self.sha = sha

    def push_to_branch(self, path, content, remove=None):
        work = os.path.join(self.tmp, "w2")
        if not os.path.isdir(work):
            self.git("clone", "-q", "-b", "adr/issue-7", "file://" + self.remote, work)
        if remove:
            self.git("rm", "-q", remove, cwd=work)
        if path:
            full = os.path.join(work, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as f:
                f.write(content)
            self.git("add", path, cwd=work)
        self.git("commit", "-q", "--allow-empty", "-m", "change", cwd=work)
        self.git("push", "-q", "origin", "adr/issue-7", cwd=work)
        self.set_pr()

    def verify(self, *extra, env_extra=None):
        return self.run_cli("verify", "999", *extra, env_extra=env_extra)

    def failed(self, reason):
        rc, out, _ = self.verify()
        self.assertEqual(rc, 1, out)
        self.assertTrue(out.startswith("ADR_VERIFY:FAIL:" + reason), out)


class Verify(PRBase):
    def test_pass_after_publish(self):
        self.published()
        rc, out, _ = self.verify("--head", self.sha)
        self.assertEqual(rc, 0, out)
        sha = hashlib.sha256(TEXT_OK.encode()).hexdigest()
        self.assertEqual(out, "ADR_VERIFY:PASS issue=#7 path=%s sha256=%s head=%s" % (PATH_OK, sha, self.sha))

    def test_verify_runs_when_autonomous(self):
        self.published()
        rc, out, _ = self.verify(env_extra={"CFGMS_AUTONOMOUS": "true"})
        self.assertEqual(rc, 0, out)

    def test_pass_for_replace(self):
        self.seed_commit(PATH_OK, "old\n")
        self.published(issue_with(body=body_with(replace=True)))
        self.assertEqual(self.verify()[0], 0)

    def test_one_byte_differs(self):
        self.published()
        self.push_to_branch(PATH_OK, TEXT_OK.encode() + b"\n")
        self.failed("content_differs")

    def test_trailing_newline_dropped_differs(self):
        self.published()
        self.push_to_branch(PATH_OK, TEXT_OK.encode()[:-1])
        self.failed("content_differs")

    def test_crlf_differs(self):
        self.published()
        self.push_to_branch(PATH_OK, TEXT_OK.replace("\n", "\r\n").encode())
        self.failed("content_differs")

    def test_issue_text_changed_after_publish(self):
        self.published()
        self.state["issue"] = issue_with(body=body_with(text=TEXT_OK + "More.\n"))
        self.failed("content_differs")

    def test_second_file(self):
        self.published()
        self.push_to_branch("docs/architecture/decisions/README.md", b"x\n")
        self.failed("not_exactly_one_file")

    def test_wrong_path(self):
        self.published()
        self.push_to_branch("docs/architecture/decisions/038-other.md", TEXT_OK.encode(), remove=PATH_OK)
        self.failed("wrong_file")

    def test_rename_refused(self):
        self.seed_commit("docs/architecture/decisions/037-old-name.md", TEXT_OK)
        self.published()
        self.state["files"] = [{"filename": PATH_OK, "previous_filename": "docs/architecture/decisions/037-old-name.md",
                                "status": "renamed"}]
        self.failed("wrong_file")

    def test_status_must_match_replace(self):
        self.published()
        self.state["files"][0]["status"] = "modified"
        self.failed("wrong_status")

    def test_symlink_at_head(self):
        self.published()
        work = os.path.join(self.tmp, "w3")
        self.git("clone", "-q", "-b", "adr/issue-7", "file://" + self.remote, work)
        os.remove(os.path.join(work, PATH_OK))
        os.symlink("001-old.md", os.path.join(work, PATH_OK))
        self.git("add", PATH_OK, cwd=work)
        self.git("commit", "-q", "-m", "link", cwd=work)
        self.git("push", "-q", "origin", "adr/issue-7", cwd=work)
        self.set_pr()
        self.failed("content_not_a_file")

    def test_closing_reference(self):
        self.published()
        self.state["closing"] = 1
        self.failed("closing_reference")

    def test_not_adr_branch(self):
        self.published()
        for ref in ("feature/story-7-x", "adr/issue-07", "adr/issue-7x", "xadr/issue-7"):
            self.state["pr"]["head"]["ref"] = ref
            self.failed("not_adr_branch")

    def test_fork_head(self):
        self.published()
        self.state["pr"]["head"]["repo"] = {"full_name": "someone/cfgms"}
        self.failed("fork_head")
        self.state["pr"]["head"]["repo"] = None
        self.failed("fork_head")

    def test_base_not_develop(self):
        self.published()
        self.state["pr"]["base"]["ref"] = "main"
        self.failed("base_not_develop")

    def test_head_moved(self):
        self.published()
        rc, out, _ = self.verify("--head", "0" * 40)
        self.assertEqual(rc, 1)
        self.assertTrue(out.startswith("ADR_VERIFY:FAIL:head_moved"), out)

    def test_issue_rules_apply(self):
        self.published()
        for issue, reason in ((issue_with(locked=False), "issue_not_locked"),
                              (issue_with(author=FOUNDER), "author_not_reeve"),
                              (issue_with(edits=[FOUNDER, REEVE]), "edit_by_other_than_reeve"),
                              (issue_with(editor=FOUNDER), "last_editor_not_reeve")):
            self.state["issue"] = issue
            self.failed(reason)

    def test_unreadable_pr(self):
        self.state["pr"] = None
        self.failed("pr_unreadable")
        self.state["broken"] = True
        self.failed("pr_read_failed")


# ── the review-pr hook ─────────────────────────────────────────────────────

class ReviewHook(PRBase):
    def hook(self):
        with open(self.state_file, "w") as f:
            json.dump(self.state, f)
        r = subprocess.run(["bash", DISPATCH, "_test-adr-verify-line", "999", self.sha], env=self.env,
                           capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        return r.stdout.strip()

    def test_pass_line(self):
        self.published()
        self.assertTrue(self.hook().startswith("ADR_VERIFY:PASS issue=#7 "), self.hook())

    def test_fail_line(self):
        self.published()
        self.state["closing"] = 1
        self.assertTrue(self.hook().startswith("ADR_VERIFY:FAIL:closing_reference"))

    def test_no_result_is_a_fail(self):
        self.published()
        self.state["broken"] = True
        self.assertTrue(self.hook().startswith("ADR_VERIFY:FAIL:"), self.hook())

    def test_hook_binds_the_head(self):
        self.published()
        reviewed = self.sha
        self.push_to_branch(PATH_OK, TEXT_OK.encode())  # same bytes, new head
        self.sha = reviewed
        self.assertTrue(self.hook().startswith("ADR_VERIFY:FAIL:head_moved"), self.hook())

    def test_any_other_output_is_a_fail(self):
        # adr_publish.py replaced by a stand-in that prints other lines
        fake = os.path.join(self.tmp, "fake", "scripts")
        os.makedirs(fake)
        shutil.copy(DISPATCH, fake)
        shutil.copytree(os.path.join(SCRIPTS, "lib"), os.path.join(fake, "lib"))
        cases = {"": "ADR_VERIFY:FAIL:no_result", "garbage": "ADR_VERIFY:FAIL:no_result",
                 "ADR_VERIFY:PASSx": "ADR_VERIFY:FAIL:no_result",
                 "ADR_VERIFY:PASS a\\nADR_VERIFY:FAIL:x `id`": "ADR_VERIFY:FAIL:x ?id?",
                 "ADR_VERIFY:FAIL:x\\nADR_VERIFY:PASS y": "ADR_VERIFY:PASS y"}
        for printed, want in cases.items():
            with open(os.path.join(fake, "adr_publish.py"), "w") as f:
                f.write("import sys\nsys.stdout.write(%r)\n" % printed.replace("\\n", "\n"))
            r = subprocess.run(["bash", os.path.join(fake, "agent-dispatch.sh"), "_test-adr-verify-line", "1", "a" * 40],
                               env=self.env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
            self.assertEqual(r.stdout.strip(), want, printed)

    def test_review_pr_wiring(self):
        with open(DISPATCH) as f:
            src = f.read()
        self.assertIn('if [[ "$pr_branch" =~ ^adr/issue-[1-9][0-9]*$ ]]; then', src)
        self.assertIn('_emit_review_refused "$pr_num" "adr_branch_not_adr_class"', src)
        self.assertIn('adr_verify_line=$(_adr_verify_line "$pr_num" "$pr_head_review")', src)
        self.assertIn("    ${adr_verify_line}\n", src)


class Output(unittest.TestCase):
    def test_detail_is_one_safe_line(self):
        self.assertEqual(ap._clean("a`b\nc$(d)"), "a?b?c?(d)")


if __name__ == "__main__":
    unittest.main()
