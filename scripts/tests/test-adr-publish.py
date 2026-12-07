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
# The fixture remote has a develop branch and the block rules are checked
# against it, so this suite runs with the base branch develop (it reaches
# the subprocesses too). test-base-branch.py checks that adr_publish reads
# CFGMS_BASE_BRANCH.
os.environ["CFGMS_BASE_BRANCH"] = "develop"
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
jqf = None
if "--jq" in a:
    i = a.index("--jq")
    jqf = a[i + 1]
    a = a[:i] + a[i + 2:]
a = [x for x in a if x != "--paginate"]
def out(obj):
    text = json.dumps(obj)
    if jqf is not None:
        r = subprocess.run(["jq", "-r", jqf], input=text, capture_output=True, text=True)
        sys.stdout.write(r.stdout); sys.exit(r.returncode)
    sys.stdout.write(text); sys.exit(0)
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
    src = st["canon_remote"] if a[2] == "cfg-is/cfgms-canon" else st["remote"]
    r = subprocess.run(["git", "clone"] + extra + ["file://" + src, dest])
    sys.exit(r.returncode)
if a[0] == "api":
    url = a[-1]
    R = st["remote"]
    def git(*args, text=True):
        return subprocess.run(["git", "-C", R] + list(args), capture_output=True, text=text)
    if url == "user":
        out(st.get("user", {"login": "founder-a", "id": 42}))
    if url.endswith("/files?per_page=100") or url.endswith("/files"):
        out(st.get("files", []))
    if url.endswith("/commits?per_page=100"):
        out(st.get("commits", []))
    if "/compare/" in url:
        base, head = url.split("/compare/", 1)[1].split("...")
        mb = git("merge-base", base, head).stdout.strip()
        if not mb:
            sys.exit(1)
        out({"merge_base_commit": {"sha": mb}})
    if "/git/trees/" in url:
        ref = url.split("/git/trees/", 1)[1]
        r = git("ls-tree", "-z", ref)
        if r.returncode != 0:
            sys.exit(1)
        tree = []
        for row in r.stdout.split("\0"):
            if row:
                meta, path = row.split("\t", 1)
                mode, kind, sha = meta.split()
                tree.append({"path": path, "mode": mode, "type": kind, "sha": sha})
        out({"sha": ref, "tree": tree, "truncated": st.get("truncated", {}).get(ref, False)})
    if "/git/blobs/" in url:
        sha = url.split("/git/blobs/", 1)[1]
        r = git("cat-file", "blob", sha, text=False)
        if r.returncode != 0:
            sys.exit(1)
        out({"sha": sha, "encoding": "base64", "content": base64.encodebytes(r.stdout).decode()})
    if "/contents/" in url:
        # GitHub's contents API follows a symbolic link to a file in the
        # repository and answers type "file" with the target's bytes.
        path, ref = url.split("/contents/", 1)[1].split("?ref=")
        for _ in range(5):
            ls = git("ls-tree", ref, "--", path).stdout.split()
            if not ls:
                sys.exit(1)
            mode, obj = ls[0], ls[2]
            if mode != "120000":
                break
            target = git("cat-file", "blob", obj).stdout
            path = os.path.normpath(os.path.join(os.path.dirname(path), target))
        data = git("cat-file", "blob", obj, text=False).stdout
        out({"type": "file", "encoding": "base64", "content": base64.encodebytes(data).decode()})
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
            self.refused(body_with(text="# ADR-038: X\nbad" + ch + "here\n"), "refused_character")

    def test_format_separator_private_and_unassigned_characters(self):
        # Cf (bidi controls, zero-width, BOM, soft hyphen, tag characters),
        # Zl, Zp, Co, Cn
        for cp in (0x202E, 0x2066, 0x200F, 0xFEFF, 0x061C, 0x200B, 0x200D, 0x00AD, 0xE0041,
                   0x2028, 0x2029, 0xE000, 0xF8FF, 0x10FFFD, 0x0378, 0xFFFF):
            self.refused(body_with(text="# ADR-038: X\nbad" + chr(cp) + "here\n"), "refused_character")

    def test_title_with_a_closing_keyword(self):
        for title in ("Fixes #12", "fix #1 in x", "Closes: #3", "RESOLVED #4", "closed acme/x#5",
                      "see resolve https://github.com/cfg-is/cfgms/issues/6", "a (fixes #7)"):
            self.refused(body_with(text="# ADR-038: %s\n" % title), "title_closing_keyword")
        for title in ("Fixed size buffers", "Prefixes #12", "Closest match", "fix: no number"):
            ap.parse_block(body_with(text="# ADR-038: %s\n" % title))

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

    def test_commit_is_by_the_token_account(self):
        self.assertEqual(self.run_cli("7")[0], 0)
        who = self.git("-C", self.remote, "log", "-1", "--format=%an <%ae>|%cn <%ce>", "adr/issue-7").decode().strip()
        self.assertEqual(who, "founder-a <42+founder-a@users.noreply.github.com>|"
                              "founder-a <42+founder-a@users.noreply.github.com>")
        parent = self.git("-C", self.remote, "rev-parse", "adr/issue-7^").decode().strip()
        self.assertEqual(parent, self.git("-C", self.remote, "rev-parse", "develop").decode().strip())

    def test_folder_on_the_way_is_a_link(self):
        # docs/architecture is a symbolic link to a real folder that holds decisions/
        self.git("mv", "docs/architecture", "other-arch", cwd=self.seed)
        os.symlink("../other-arch", os.path.join(self.seed, "docs/architecture"))
        self.git("add", "docs/architecture", cwd=self.seed)
        self.git("commit", "-q", "-m", "link", cwd=self.seed)
        self.git("push", "-q", self.remote, "develop", cwd=self.seed)
        rc, out, _ = self.run_cli("7")
        self.assertEqual(rc, 1, out)
        self.assertTrue(out.startswith("ADR_PUBLISH:refused:adr_folder_not_a_folder"), out)
        self.assertFalse(self.remote_has_branch("adr/issue-7"))

    def test_write_does_not_follow_a_link(self):
        target = os.path.join(self.tmp, "target.md")
        with open(target, "wb") as f:
            f.write(b"keep\n")
        link = os.path.join(self.tmp, "link.md")
        os.symlink(target, link)
        with self.assertRaises(OSError):
            ap.write_new_bytes(link, b"new\n")
        with open(target, "rb") as f:
            self.assertEqual(f.read(), b"keep\n")
        ap.write_new_bytes(os.path.join(self.tmp, "plain.md"), b"x\n")
        with open(os.path.join(self.tmp, "plain.md"), "rb") as f:
            self.assertEqual(f.read(), b"x\n")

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
                 (issue_with(body=body_with(text="# ADR-038: X\r\n")), "refused_character"),
                 (issue_with(body=body_with(text="# ADR-038: Fixes #7\n")), "title_closing_keyword"),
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

    def test_a_fork_pr_with_the_branch_name_does_not_count(self):
        """gh pr list --head also lists a PR from a fork's adr/issue-7: it is
        not ours, so publish goes on and opens its own PR."""
        self.state["prs"] = [{"number": 5, "state": "OPEN", "url": "u", "isCrossRepository": True}]
        rc, out, _ = self.run_cli("7")
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.startswith("ADR_PUBLISH:opened "), out)
        self.assertTrue(self.remote_has_branch("adr/issue-7"))
        lists = [c for c in self.gh_calls() if c[:2] == ["pr", "list"]]
        self.assertTrue(lists and all("isCrossRepository" in c[c.index("--json") + 1] for c in lists))
        self.assertTrue(all(c[c.index("--limit") + 1] == "100" for c in lists))

    def test_a_same_repo_pr_beside_a_fork_pr_counts(self):
        self.state["prs"] = [{"number": 5, "state": "OPEN", "url": "f", "isCrossRepository": True},
                             {"number": 6, "state": "CLOSED", "url": "u", "isCrossRepository": False}]
        rc, out, _ = self.run_cli("7")
        self.assertEqual((rc, out), (0, "ADR_PUBLISH:exists pr #6 CLOSED u"))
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
        self.state["pr"] = {"head": {"ref": ref, "sha": sha, "repo": {"full_name": repo}}, "base": {"ref": base},
                            "changed_files": len(rows)}
        self.state["files"] = rows
        self.state["closing"] = 0
        self.state["commits"] = self.commits_of(sha)
        self.sha = sha

    def commits_of(self, sha):
        """The PR's commits as GitHub lists them: login from the noreply address."""
        logins = {"42+founder-a@users.noreply.github.com": "founder-a",
                  "7+someone@users.noreply.github.com": "someone"}
        out = []
        for c in self.git("-C", self.remote, "rev-list", "--reverse", "develop.." + sha).decode().split():
            fmt = self.git("-C", self.remote, "show", "-s", "--format=%ae%x00%ce%x00%P%x00%B", c).decode()
            ae, ce, parents, msg = fmt.split("\0", 3)
            out.append({"sha": c, "author": {"login": logins[ae]} if ae in logins else None,
                        "committer": {"login": logins[ce]} if ce in logins else None,
                        "commit": {"message": msg},
                        "parents": [{"sha": x} for x in parents.split()]})
        return out

    TOKEN = {"GIT_AUTHOR_NAME": "founder-a", "GIT_AUTHOR_EMAIL": "42+founder-a@users.noreply.github.com",
             "GIT_COMMITTER_NAME": "founder-a", "GIT_COMMITTER_EMAIL": "42+founder-a@users.noreply.github.com"}

    def make_branch(self, files, ident=None, message="docs: add ADR 038 x (Issue #7)\n\nRefs #7\n",
                    remove=(), links=None):
        """adr/issue-7 as ONE commit on develop: `files` {path: bytes},
        `links` {path: target}; by the token account unless `ident`."""
        work = os.path.join(self.tmp, "mb")
        shutil.rmtree(work, ignore_errors=True)
        self.git("clone", "-q", "-b", "develop", "file://" + self.remote, work)
        for path in remove:
            self.git("rm", "-q", path, cwd=work)
        for path, data in files.items():
            full = os.path.join(work, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as f:
                f.write(data)
            self.git("add", path, cwd=work)
        for path, target in (links or {}).items():
            full = os.path.join(work, path)
            if os.path.lexists(full):
                os.remove(full)
            os.symlink(target, full)
            self.git("add", path, cwd=work)
        env = dict(self.env)
        env.update(ident or self.TOKEN)
        subprocess.run(["git", "commit", "-q", "-m", message], cwd=work, env=env, check=True,
                       capture_output=True, timeout=60)
        if self.remote_has_branch("adr/issue-7"):
            self.git("push", "-q", "origin", ":adr/issue-7", cwd=work)
        self.git("push", "-q", "origin", "HEAD:refs/heads/adr/issue-7", cwd=work)
        self.set_pr()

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
        self.make_branch({PATH_OK: TEXT_OK.encode() + b"\n"})
        self.failed("content_differs")

    def test_trailing_newline_dropped_differs(self):
        self.make_branch({PATH_OK: TEXT_OK.encode()[:-1]})
        self.failed("content_differs")

    def test_crlf_differs(self):
        self.make_branch({PATH_OK: TEXT_OK.replace("\n", "\r\n").encode()})
        self.failed("content_differs")

    def test_hand_made_single_commit_passes(self):
        # the rules are on the commit, not on who ran the script
        self.make_branch({PATH_OK: TEXT_OK.encode()})
        self.assertEqual(self.verify()[0], 0)

    def test_issue_text_changed_after_publish(self):
        self.published()
        self.state["issue"] = issue_with(body=body_with(text=TEXT_OK + "More.\n"))
        self.failed("content_differs")

    def test_second_file(self):
        self.make_branch({PATH_OK: TEXT_OK.encode(), "docs/architecture/decisions/README.md": b"x\n"})
        self.failed("not_exactly_one_file")

    def test_changed_files_count(self):
        self.published()
        self.state["pr"]["changed_files"] = 2   # the list shows one row of two
        self.failed("not_exactly_one_file")

    def test_wrong_path(self):
        self.make_branch({"docs/architecture/decisions/038-other.md": TEXT_OK.encode()})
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
        self.make_branch({}, links={PATH_OK: "001-old.md"})
        self.failed("target_not_regular_file")

    def test_symlink_to_a_file_with_the_same_bytes(self):
        # GitHub's contents API follows the link and gives the target's bytes,
        # equal to the block; the trees API gives mode 120000.
        self.seed_commit("docs/other/copy.md", TEXT_OK)
        self.make_branch({}, links={PATH_OK: "../../other/copy.md"})
        self.assertEqual(len(self.state["files"]), 1)
        self.failed("target_not_regular_file")

    def test_executable_file(self):
        self.make_branch({PATH_OK: TEXT_OK.encode()})
        work = os.path.join(self.tmp, "mb")
        self.git("update-index", "--chmod=+x", PATH_OK, cwd=work)
        env = dict(self.env)
        env.update(self.TOKEN)
        subprocess.run(["git", "commit", "-q", "--amend", "--no-edit"], cwd=work, env=env, check=True,
                       capture_output=True, timeout=60)
        self.git("push", "-q", "origin", ":adr/issue-7", cwd=work)
        self.git("push", "-q", "origin", "HEAD:refs/heads/adr/issue-7", cwd=work)
        self.set_pr()
        self.failed("target_not_regular_file")

    def test_two_commits(self):
        self.published()
        self.push_to_branch(PATH_OK, TEXT_OK.encode())  # same bytes, a second commit
        self.failed("not_one_commit")

    def test_commit_by_another_account(self):
        other = {"GIT_AUTHOR_NAME": "someone", "GIT_AUTHOR_EMAIL": "7+someone@users.noreply.github.com",
                 "GIT_COMMITTER_NAME": "someone", "GIT_COMMITTER_EMAIL": "7+someone@users.noreply.github.com"}
        self.make_branch({PATH_OK: TEXT_OK.encode()}, ident=other)
        self.failed("commit_not_token_account")
        mixed = dict(self.TOKEN, GIT_COMMITTER_EMAIL="7+someone@users.noreply.github.com")
        self.make_branch({PATH_OK: TEXT_OK.encode()}, ident=mixed)
        self.failed("commit_not_token_account")
        unlinked = dict(self.TOKEN, GIT_AUTHOR_EMAIL="t@example.invalid")
        self.make_branch({PATH_OK: TEXT_OK.encode()}, ident=unlinked)
        self.failed("commit_not_token_account")

    def test_commit_message_closing_keyword(self):
        for msg in ("docs: add ADR 038 x\n\nFixes #7\n", "docs: x\n\ncloses: cfg-is/cfgms#7\n",
                    "docs: x resolves https://github.com/cfg-is/cfgms/issues/7\n"):
            self.make_branch({PATH_OK: TEXT_OK.encode()}, message=msg)
            self.failed("commit_closing_keyword")

    def test_commit_fixture_rules(self):
        self.published()
        good = json.loads(json.dumps(self.state["commits"]))
        self.state["commits"] = good + good
        self.failed("not_one_commit")
        self.state["commits"] = []
        self.failed("not_one_commit")
        self.state["commits"] = [dict(good[0], sha="f" * 40)]
        self.failed("commit_not_head")
        self.state["commits"] = [dict(good[0], parents=[{"sha": "f" * 40}])]
        self.failed("commit_parent_not_merge_base")
        self.state["commits"] = [dict(good[0], parents=good[0]["parents"] + [{"sha": "f" * 40}])]
        self.failed("commit_parent_not_merge_base")
        self.state["commits"] = good
        self.assertEqual(self.verify()[0], 0)

    def test_truncated_tree_fails_closed(self):
        self.published()
        self.state["truncated"] = {"develop": True}      # GitHub cut the develop listing
        self.failed("tree_unreadable")
        self.state["truncated"] = {"develop": None}      # no truncated field
        self.failed("tree_unreadable")
        self.state["truncated"] = {self.sha: True}       # the head listing
        self.failed("tree_unreadable")
        self.state["truncated"] = {}
        self.assertEqual(self.verify()[0], 0)

    def test_number_taken_on_develop(self):
        self.published()
        self.seed_commit("docs/architecture/decisions/038-other.md", "x\n")
        self.failed("adr_number_taken")

    def test_path_on_develop_for_an_add(self):
        self.published()
        self.seed_commit(PATH_OK, "someone else's\n")
        self.failed("path_exists_on_develop")

    def test_replace_target_gone_from_develop(self):
        self.seed_commit(PATH_OK, "old\n")
        self.published(issue_with(body=body_with(replace=True)))
        self.git("rm", "-q", PATH_OK, cwd=self.seed)
        self.git("commit", "-q", "-m", "rm", cwd=self.seed)
        self.git("push", "-q", self.remote, "develop", cwd=self.seed)
        self.failed("replace_target_missing")

    def test_folder_on_the_way_is_a_link(self):
        # adr_folder reads the trees: a link on the way is refused
        self.git("mv", "docs/architecture", "other-arch", cwd=self.seed)
        os.symlink("../other-arch", os.path.join(self.seed, "docs/architecture"))
        self.git("add", "docs/architecture", cwd=self.seed)
        self.git("commit", "-q", "-m", "link", cwd=self.seed)
        self.git("push", "-q", self.remote, "develop", cwd=self.seed)
        with open(self.state_file, "w") as f:
            json.dump(self.state, f)
        saved = dict(os.environ)
        try:
            os.environ.update(self.env)
            with self.assertRaises(ap.Refusal) as cm:
                ap.adr_folder("develop")
            self.assertEqual(cm.exception.reason, "adr_folder_not_a_folder")
        finally:
            os.environ.clear()
            os.environ.update(saved)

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
        self.assertIn('    if _adr_branch "$pr_branch"; then\n      adr_touches=$(_pr_touches_adr "$pr_num")\n    fi\n'
                      '    resolution=$(resolve_pr_story_or_item', src)
        self.assertIn('adr_guard=$(_adr_guard "$pr_branch" "$adr_touches" "$adr_way")', src)
        self.assertIn('adr_guard=$(_adr_guard "$pr_branch" "$adr_touches" true "$nostory_files")', src)
        self.assertIn('        adr_verify_mode=$(_adr_verify_mode "$pr_branch")\n'
                      '        if [[ -n "$adr_verify_mode" ]]; then\n'
                      '          adr_verify_line=$(_adr_verify_line "$pr_num" "$pr_head_review" "$adr_verify_mode")\n', src)
        self.assertIn("(\\`adr-publish.sh ${adr_verify_mode}\\`)", src)
        self.assertIn("    ${adr_verify_line}\n", src)
        with open(os.path.join(SCRIPTS, "po-act.sh")) as f:
            po = f.read()
        self.assertIn('enqueue_adr=$(_adr_guard "$enqueue_branch" "$enqueue_adr_touches" "$enqueue_no_story")', po)
        self.assertIn('enqueue_adr=$(_adr_guard "$enqueue_branch" "$enqueue_adr_touches" true "$enqueue_class")', po)


class Guard(Base):
    def guard(self, *args):
        r = subprocess.run(["bash", DISPATCH, "_test-adr-guard"] + list(args), env=self.env,
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        return r.stdout.strip()

    def test_table(self):
        A = "approval docs/architecture/decisions/038-a.md"
        cases = [
            # other branches: today's behaviour, whatever they touch
            (("feature/story-1-a", "", "false"), "ok"),
            (("feature/story-1-a", "yes", "false"), "ok"),
            (("feature/epic-1-slice-2", "unknown", "false"), "ok"),
            (("feature/item-abc-agent", "yes", "false"), "ok"),
            (("feature/x", "yes", "true", "auto docs/a.md"), "ok"),
            (("radr/issue-7", "yes", "false"), "ok"),
            # adr/ branches, any case
            (("adr/issue-7", "yes", "true", A), "ok"),
            (("adr/issue-7", "yes", "true"), "ok"),
            (("adr/issue-7", "yes", "false"), "adr_change_needs_no_story_approval"),
            (("adr/issue-7", "no", "false"), "adr_change_needs_no_story_approval"),
            (("ADR/issue-7", "yes", "false"), "adr_change_needs_no_story_approval"),
            (("Adr/issue-7", "yes", "true", A), "adr_branch_malformed"),
            (("ADR/ISSUE-7", "yes", "true", A), "adr_branch_malformed"),
            (("adr/issue-07", "yes", "true"), "adr_branch_malformed"),
            (("adr/x", "yes", "true"), "adr_branch_malformed"),
            # the canon mode's branch: adr/<NNN>-canon-<7 hex>
            (("adr/021-canon-8e86c6b", "yes", "true", A), "ok"),
            (("adr/021-canon-8e86c6b", "yes", "false"), "adr_change_needs_no_story_approval"),
            (("adr/021-canon-8e86c6b", "no", "true", "auto docs/a.md"), "adr_change_not_approval_class"),
            (("adr/21-canon-8e86c6b", "yes", "true"), "adr_branch_malformed"),
            (("adr/021-canon-8e86c6", "yes", "true"), "adr_branch_malformed"),
            (("adr/021-canon-8e86c6bb", "yes", "true"), "adr_branch_malformed"),
            (("adr/021-canon-8E86C6B", "yes", "true"), "adr_branch_malformed"),
            (("adr/021-canon-8e86c6b/x", "yes", "true"), "adr_branch_malformed"),
            (("adr/issue-7", "no", "true", "auto docs/a.md"), "adr_change_not_approval_class"),
            (("adr/issue-7", "yes", "true", "claude_dir .claude/a.md"), "adr_change_not_approval_class"),
            (("adr/issue-7", "unknown", "true", A), "adr_files_unknown"),
            (("adr/issue-7", "", "true", A), "adr_files_unknown"),
            (("ADR/x", "unknown", "true"), "adr_files_unknown"),
        ]
        for args, want in cases:
            self.assertEqual(self.guard(*args), want, args)

    def touches(self, files, count=None, broken=False):
        self.state["files"] = files
        self.state["pr"] = {"changed_files": len(files) if count is None else count}
        self.state["broken"] = broken
        with open(self.state_file, "w") as f:
            json.dump(self.state, f)
        r = subprocess.run(["bash", DISPATCH, "_test-pr-touches-adr", "999"], env=self.env,
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        return r.stdout.strip()

    def test_touches(self):
        self.assertEqual(self.touches([{"filename": "docs/a.md", "status": "added"}]), "no")
        self.assertEqual(self.touches([{"filename": PATH_OK, "status": "added"}]), "yes")
        self.assertEqual(self.touches([{"filename": "docs/a.md", "status": "renamed",
                                        "previous_filename": "docs/architecture/decisions/031-x.md"}]), "yes")
        self.assertEqual(self.touches([{"filename": "docs/Architecture/Decisions./x.md", "status": "added"}]), "yes")
        self.assertEqual(self.touches([{"filename": "docs/architecture/decisions-old/x.md", "status": "added"}]), "no")
        self.assertEqual(self.touches([{"filename": "docs/../docs/architecture/decisions/x.md", "status": "added"}]), "yes")
        self.assertEqual(self.touches([], count=0), "no")
        self.assertEqual(self.touches([], count=3), "unknown")   # rows missing
        self.assertEqual(self.touches([{"filename": PATH_OK}], broken=True), "unknown")

    def test_touches_count(self):
        one = [{"filename": "docs/a.md", "status": "added"}]
        self.assertEqual(self.touches(one, count=2), "unknown")      # a row missing
        self.assertEqual(self.touches(one * 2, count=1), "unknown")  # a row too many
        self.assertEqual(self.touches([], count=1), "unknown")
        self.assertEqual(self.touches(one * 3000, count=3000), "unknown")  # GitHub stops at 3000
        self.assertEqual(self.touches(one * 2999, count=2999), "no")
        self.assertEqual(self.touches(one, count="x"), "unknown")


# ── publish from canon ─────────────────────────────────────────────────────

CANON_NAME = "038-example-decision.md"
CANON_PATH = "adr/" + CANON_NAME
CANON_TARGET = "docs/architecture/decisions/" + CANON_NAME
CANON_TEXT = b"# ADR-038: Example Decision\n\n**Status:** Accepted\n\nBody.\n"
REEVE_ID = ("cfg-reeve", "reeve@cfg.is")
OTHER_ID = ("founder-a", "founder@example.invalid")
# Committer times: develop's old change, Reeve's copy into canon, a later
# develop change, a later canon change.
T_DEV_OLD = "2026-01-01T00:00:00Z"
T_CANON_ADD = "2026-06-01T00:00:00Z"
T_DEV_NEW = "2026-09-01T00:00:00Z"
T_CANON_NEW = "2026-10-01T00:00:00Z"


class CanonBase(Base):
    """`adr-publish.sh --from-canon`: a canon bare repository (main) beside
    the cfgms one; the stand-in gh clones it for cfg-is/cfgms-canon."""

    def setUp(self):
        super().setUp()
        self.canon_remote = os.path.join(self.tmp, "canon.git")
        self.canon_seed = os.path.join(self.tmp, "canon-seed")
        os.makedirs(self.canon_seed)
        self.git("init", "-q", "-b", "main", cwd=self.canon_seed)
        self.canon_commit({"README.md": "canon\n"}, date="2025-12-01T00:00:00Z")
        self.git("init", "-q", "--bare", "-b", "main", self.canon_remote)
        self.git("push", "-q", self.canon_remote, "main", cwd=self.canon_seed)
        self.state["canon_remote"] = self.canon_remote
        # Serve partial clones as GitHub does, so --filter=blob:none is real
        # here: every blob the script reads is fetched on demand.
        for repo in (self.canon_remote, self.remote):
            self.git("-C", repo, "config", "uploadpack.allowFilter", "true")
            self.git("-C", repo, "config", "uploadpack.allowAnySHA1InWant", "true")

    def _env(self, author, committer, date):
        env = dict(self.env)
        env.update({"GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1],
                    "GIT_COMMITTER_NAME": committer[0], "GIT_COMMITTER_EMAIL": committer[1],
                    "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})
        return env

    def _commit(self, work, files, env, message, push=None, symlinks=(), mode=None):
        for path, content in files.items():
            full = os.path.join(work, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            if os.path.lexists(full):
                os.unlink(full)
            if path in symlinks:
                os.symlink(content, full)
            else:
                with open(full, "wb") as f:
                    f.write(content.encode() if isinstance(content, str) else content)
                if mode:
                    os.chmod(full, mode)
            subprocess.run(["git", "add", "--", path], cwd=work, env=env, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", message], cwd=work, env=env,
                       check=True, capture_output=True)
        if push:
            subprocess.run(["git", "push", "-q"] + push, cwd=work, env=env, check=True, capture_output=True)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def canon_commit(self, files, author=REEVE_ID, committer=None, date=T_CANON_ADD, push=True, **kw):
        env = self._env(author, committer or author, date)
        target = [self.canon_remote, "HEAD:main"] if push and os.path.isdir(self.canon_remote) else None
        return self._commit(self.canon_seed, files, env, "canon change", push=target, **kw)

    def develop_commit(self, files, date=T_DEV_OLD, message="docs: change"):
        env = self._env(("t", "t@example.invalid"), ("t", "t@example.invalid"), date)
        return self._commit(self.seed, files, env, message, push=[self.remote, "develop"])

    def digest_of(self, ref):
        """sha256 of adr/038-example-decision.md at canon `ref`, as the
        founder reads it; zeros when there is no such file."""
        r = subprocess.run(["git", "-C", self.canon_remote, "cat-file", "blob", "%s:%s" % (ref, CANON_PATH)],
                           env=self.env, capture_output=True, timeout=60)
        return hashlib.sha256(r.stdout).hexdigest() if r.returncode == 0 else "0" * 64

    def publish(self, *args, env_extra=None, script=PY, raw=False):
        """--from-canon with `args`; `--sha256 <the file's sha256>` is added
        to a two-argument call unless `raw`."""
        if not raw and len(args) == 2:
            args = tuple(args) + ("--sha256", self.digest_of(args[1]))
        rc, out, err = self.run_cli("--from-canon", *args, env_extra=env_extra, script=script)
        return rc, out.splitlines(), err

    def refused(self, args, reason, branch=None):
        rc, lines, err = self.publish(*args)
        self.assertEqual(rc, 1, "\n".join(lines) + err)
        self.assertTrue(lines and lines[-1].startswith("ADR_PUBLISH_REFUSED:%s:%s" % (args[0], reason)),
                        "\n".join(lines))
        self.assertEqual([c for c in self.gh_calls() if c[:2] == ["pr", "create"]], [])
        if branch:
            self.assertFalse(self.remote_has_branch(branch))
        return lines


class FromCanon(CanonBase):
    # happy path

    def test_new_file_is_copied_byte_for_byte(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        digest = hashlib.sha256(CANON_TEXT).hexdigest()
        rc, lines, err = self.publish("038", sha[:7], "--sha256", digest)
        self.assertEqual(rc, 0, "\n".join(lines) + err)
        self.assertEqual(lines, ["ADR_SHA256:%s:%s" % (CANON_NAME, digest),
                                 "ADR_PUBLISHED:038:https://github.com/cfg-is/cfgms/pull/999"])
        branch = "adr/038-canon-" + sha[:7]
        self.assertEqual(self.remote_file(branch, CANON_TARGET), CANON_TEXT)
        changed = self.git("-C", self.remote, "diff", "--name-only", "develop", branch).decode().split()
        self.assertEqual(changed, [CANON_TARGET])
        msg = self.git("-C", self.remote, "log", "-1", "--format=%B", branch).decode()
        self.assertTrue(msg.startswith("docs: add ADR 038 Example Decision (canon %s)\n" % sha[:7]), msg)
        self.assertIn("Refs cfg-is/cfgms-canon@" + sha, msg)
        self.assertIn(digest, msg)
        self.assertEqual(ap.CANON_TRAILER_RE.findall(msg), [sha])
        who = self.git("-C", self.remote, "log", "-1", "--format=%an <%ae>|%cn <%ce>", branch).decode().strip()
        self.assertEqual(who, "founder-a <42+founder-a@users.noreply.github.com>|"
                              "founder-a <42+founder-a@users.noreply.github.com>")
        create = [c for c in self.gh_calls() if c[:2] == ["pr", "create"]]
        self.assertEqual(len(create), 1)
        c = create[0]
        self.assertEqual(c[c.index("--base") + 1], "develop")
        self.assertEqual(c[c.index("--head") + 1], branch)
        self.assertEqual(c[c.index("--title") + 1], msg.splitlines()[0])
        body = c[c.index("--body") + 1]
        self.assertEqual(body.splitlines()[-1], "Canon-Commit: " + sha)
        self.assertIn("Refs cfg-is/cfgms-canon@" + sha, body)
        self.assertIn(digest, body)
        for kw in ("fix", "fixes", "fixed", "close", "closes", "closed", "resolve", "resolves", "resolved"):
            self.assertNotIn(kw + " #", (body + msg).lower(), kw)
        self.assertIsNone(ap.CLOSING_RE.search(body + msg))
        # the canon clone read main only, through gh, objects only
        clones = [x for x in self.gh_calls() if x[:2] == ["repo", "clone"]]
        self.assertEqual([x[2] for x in clones], ["cfg-is/cfgms-canon", "cfg-is/cfgms"])
        canon_args = clones[0][clones[0].index("--") + 1:]
        for flag in ("--no-checkout", "--filter=blob:none", "--single-branch", "--no-tags"):
            self.assertIn(flag, canon_args)
        self.assertEqual(canon_args[canon_args.index("--branch") + 1], "main")

    def test_full_sha_and_shell_wrapper(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        rc, lines, err = self.publish("038", sha, script=SH)
        self.assertEqual(rc, 0, "\n".join(lines) + err)
        self.assertEqual(lines[-1], "ADR_PUBLISHED:038:https://github.com/cfg-is/cfgms/pull/999")

    def test_exact_bytes_no_trailing_newline_tab_and_unicode(self):
        for text in (b"# ADR-038: Example Decision\n\nNo newline at the end",
                     "# ADR-038: Example Decision — é\n\ttab\n".encode()):
            with self.subTest(text=text[:40]):
                sha = self.canon_commit({CANON_PATH: text}, date=T_CANON_ADD)
                rc, lines, err = self.publish("038", sha)
                self.assertEqual(rc, 0, "\n".join(lines) + err)
                digest = hashlib.sha256(text).hexdigest()
                self.assertEqual(lines[0], "ADR_SHA256:%s:%s" % (CANON_NAME, digest))
                self.assertEqual(self.remote_file("adr/038-canon-" + sha[:7], CANON_TARGET), text)

    def test_sha256_mismatch(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        lines = self.refused(("038", sha, "--sha256", "0" * 64), "sha256_mismatch", "adr/038-canon-" + sha[:7])
        self.assertEqual(lines[0], "ADR_SHA256:%s:%s" % (CANON_NAME, hashlib.sha256(CANON_TEXT).hexdigest()))

    def test_second_run_exists(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        self.assertEqual(self.publish("038", sha)[0], 0)
        rc, lines, _ = self.publish("038", sha)
        self.assertEqual(rc, 0, lines)
        self.assertTrue(lines[-1].startswith("ADR_PUBLISH_EXISTS:038:"), lines)

    # refusals before any read

    def test_autonomous_refused(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        rc, lines, _ = self.publish("038", sha, env_extra={"CFGMS_AUTONOMOUS": "true"})
        self.assertEqual(rc, 1)
        self.assertTrue(lines[-1].startswith("ADR_PUBLISH_REFUSED:038:autonomous"), lines)
        self.assertEqual(self.gh_calls(), [])

    def test_usage(self):
        for args in ((), ("038",), ("38", "abcdef0"), ("038", "abc"), ("038", "ABCDEF0"),
                     ("038", "abcdef0", "--sha256"), ("038", "abcdef0", "--sha256", "x" * 64),
                     ("038", "abcdef0", "--sha256", "0" * 63), ("038", "abcdef0", "--sha256", "A" * 64),
                     ("038", "abcdef0", "--sha", "0" * 64), ("038", "abcdef0", "--expect-sha256", "0" * 64),
                     ("038", "abcdef0", "extra")):
            rc, lines, err = self.publish(*args, raw=True)
            self.assertEqual(rc, 2, args)
            self.assertIn("usage:", err)
        self.assertEqual(self.gh_calls(), [])

    def test_sha256_is_required(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        rc, lines, err = self.publish("038", sha, raw=True)
        self.assertEqual(rc, 2, lines)
        self.assertIn("--sha256 <hex>", err)
        self.assertEqual(self.gh_calls(), [])
        with self.assertRaises(ap.Refusal) as cm:
            ap.publish_from_canon("038", sha, None)
        self.assertEqual(cm.exception.reason, "sha256_required")
        self.assertEqual(self.gh_calls(), [])

    # the text: every byte checked, the bytes committed are the canon blob

    def test_crlf_refused_with_cfgms_gitattributes(self):
        # cfgms develop has `*.md text eol=lf`: `git add` would turn CRLF
        # into LF, so CR is refused before anything is written
        self.develop_commit({".gitattributes": b"*.md        text eol=lf\n"}, date=T_DEV_OLD)
        text = b"# ADR-038: Example Decision\r\n\r\nCRLF line\r\n"
        sha = self.canon_commit({CANON_PATH: text})
        lines = self.refused(("038", sha), "refused_character", "adr/038-canon-" + sha[:7])
        self.assertEqual(lines[0], "ADR_SHA256:%s:%s" % (CANON_NAME, hashlib.sha256(text).hexdigest()))
        self.assertIn("U+000D", lines[-1])

    def test_committed_blob_must_be_the_canon_blob(self):
        # a .gitattributes filter the character rules do not see (ident
        # collapses `$Id: ... $` on `git add`): refused after the commit,
        # before the push
        self.develop_commit({".gitattributes": b"*.md ident\n"}, date=T_DEV_OLD)
        text = b"# ADR-038: Example Decision\n\n$Id: kept as written $\n"
        sha = self.canon_commit({CANON_PATH: text})
        self.refused(("038", sha), "blob_mismatch", "adr/038-canon-" + sha[:7])
        self.assertEqual(self.git("-C", self.remote, "for-each-ref", "--format=%(refname)", "refs/heads").decode().split(), ["refs/heads/develop"])

    def test_whole_text_character_rules(self):
        for bad, why in ((b"line\rmid\n", "refused_character"), ("zero​width\n".encode(), "refused_character"),
                         (b"nul\x00\n", "refused_character"), ("sep x\n".encode(), "refused_character"),
                         ("private\n".encode(), "refused_character"), (b"bad \xff byte\n", "not_utf8"),
                         (b"\xed\xa0\x80 surrogate\n", "not_utf8")):
            with self.subTest(bad=bad):
                text = b"# ADR-038: Example Decision\n\nfine\n" + bad
                sha = self.canon_commit({CANON_PATH: text}, date=T_CANON_NEW)
                lines = self.refused(("038", sha), why, "adr/038-canon-" + sha[:7])
                if why == "refused_character":
                    self.assertIn("line 4", lines[-1])

    # canon history: no rollback

    def test_older_commit_than_the_last_change_on_main_is_refused(self):
        c1 = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_ADD)
        self.canon_commit({CANON_PATH: CANON_TEXT + b"Amendment.\n"}, date=T_CANON_NEW)
        lines = self.refused(("038", c1), "rollback", "adr/038-canon-" + c1[:7])
        self.assertIn(c1[:12], lines[-1])

    def test_later_canon_commit_that_leaves_the_file_is_fine(self):
        c1 = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_ADD)
        self.canon_commit({"README.md": "later\n"}, date=T_CANON_NEW)
        rc, lines, err = self.publish("038", c1)
        self.assertEqual(rc, 0, "\n".join(lines) + err)

    def test_published_from_a_later_canon_commit_is_a_rollback(self):
        c1 = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_ADD)
        c2 = self.canon_commit({"README.md": "later\n"}, date=T_CANON_NEW)
        self._published(c2, CANON_TEXT + b"x\n")
        self.refused(("038", c1), "rollback")

    # canon main and Reeve

    def test_commit_not_on_main(self):
        self.canon_commit({CANON_PATH: CANON_TEXT})
        env = self._env(REEVE_ID, REEVE_ID, T_CANON_NEW)
        side = self._commit(self.canon_seed, {CANON_PATH: CANON_TEXT + b"side\n"}, env, "side",
                            push=[self.canon_remote, "HEAD:refs/heads/side"])
        self.refused(("038", side), "canon_commit_not_on_main", "adr/038-canon-" + side[:7])
        self.refused(("038", "f" * 40), "canon_commit_not_on_main")

    def test_canon_commit_author_not_reeve(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, author=OTHER_ID, committer=REEVE_ID)
        self.refused(("038", sha), "canon_commit_not_reeve", "adr/038-canon-" + sha[:7])

    def test_canon_commit_committer_not_reeve(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, author=REEVE_ID, committer=OTHER_ID)
        self.refused(("038", sha), "canon_commit_not_reeve")

    def test_reeve_email_must_match(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, author=("cfg-reeve", "other@cfg.is"))
        self.refused(("038", sha), "canon_commit_not_reeve")

    def test_last_change_of_the_file_not_reeve(self):
        self.canon_commit({CANON_PATH: CANON_TEXT}, author=OTHER_ID)
        sha = self.canon_commit({"README.md": "later\n"}, date=T_CANON_NEW)
        self.refused(("038", sha), "file_change_not_reeve", "adr/038-canon-" + sha[:7])

    # the adr/ folder

    def test_file_outside_adr(self):
        sha = self.canon_commit({"decisions/038-example-decision.md": CANON_TEXT,
                                 "adr/sub/038-example-decision.md": CANON_TEXT})
        self.refused(("038", sha), "adr_file_not_found")

    def test_two_matches(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT, "adr/038-other.md": CANON_TEXT})
        self.refused(("038", sha), "adr_file_ambiguous")

    def test_symlink_file(self):
        sha = self.canon_commit({"adr/x.txt": CANON_TEXT, CANON_PATH: "x.txt"}, symlinks=(CANON_PATH,))
        self.refused(("038", sha), "not_regular_file")

    def test_executable_file(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, mode=0o755)
        self.refused(("038", sha), "not_regular_file")

    def test_adr_folder_is_a_link(self):
        sha = self.canon_commit({"real/038-example-decision.md": CANON_TEXT, "adr": "real"}, symlinks=("adr",))
        self.refused(("038", sha), "canon_adr_folder_not_a_folder")

    def test_bad_file_name(self):
        sha = self.canon_commit({"adr/038-Bad Name.md": CANON_TEXT})
        self.refused(("038", sha), "bad_file_name")

    def test_heading_must_match(self):
        sha = self.canon_commit({CANON_PATH: b"# ADR-039: Wrong\n"})
        self.refused(("038", sha), "heading_mismatch")
        sha = self.canon_commit({CANON_PATH: b"# ADR-038: Fixes #12\n"}, date=T_CANON_NEW)
        self.refused(("038", sha), "title_closing_keyword")

    # the drift check

    OLD = b"# ADR-038: Example Decision\n\nOld develop text.\n"
    CHANGED = b"# ADR-038: Example Decision\n\nChanged on develop.\n"

    def test_first_publish_pure_copy_then_edit(self):
        # Reeve's first add is a pure copy of the develop file, in its own
        # commit; the edit is a later commit
        self.develop_commit({CANON_TARGET: self.OLD}, date=T_DEV_OLD)
        self.canon_commit({CANON_PATH: self.OLD}, date=T_CANON_ADD)
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_NEW)
        rc, lines, err = self.publish("038", sha)
        self.assertEqual(rc, 0, "\n".join(lines) + err)
        branch = "adr/038-canon-" + sha[:7]
        self.assertEqual(self.remote_file(branch, CANON_TARGET), CANON_TEXT)
        msg = self.git("-C", self.remote, "log", "-1", "--format=%B", branch).decode()
        self.assertTrue(msg.startswith("docs: replace ADR 038 "), msg)
        body = [c for c in self.gh_calls() if c[:2] == ["pr", "create"]][0]
        self.assertIn("first publish", body[body.index("--body") + 1])

    def test_first_publish_first_add_not_a_pure_copy(self):
        # the first add already has the edit: develop's text is no canon
        # version, so nothing shows the edit kept the develop text
        self.develop_commit({CANON_TARGET: self.OLD}, date=T_DEV_OLD)
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_ADD)
        lines = self.refused(("038", sha), "drift", "adr/038-canon-" + sha[:7])
        self.assertIn("in its own commit", lines[-1])

    def test_first_publish_develop_changed_after_canon_copy(self):
        self.develop_commit({CANON_TARGET: self.OLD}, date=T_DEV_OLD)
        self.canon_commit({CANON_PATH: self.OLD}, date=T_CANON_ADD)
        self.develop_commit({CANON_TARGET: self.CHANGED}, date=T_DEV_NEW)
        sha = self.canon_commit({CANON_PATH: self.OLD + b"More.\n"}, date=T_CANON_NEW)
        self.refused(("038", sha), "drift", "adr/038-canon-" + sha[:7])

    def test_stale_copy_first_publish(self):
        # (reviewer probe) develop v1, then a real develop edit v2; Reeve
        # copies the stale v1 into canon after v2 landed: v2 would be lost.
        # The old committer-time rule let this through.
        v1 = b"# ADR-038: Example Decision\n\nv1.\n"
        self.develop_commit({CANON_TARGET: v1}, date=T_DEV_OLD)
        self.develop_commit({CANON_TARGET: b"# ADR-038: Example Decision\n\nv2 develop edit.\n"}, date=T_DEV_NEW)
        self.canon_commit({CANON_PATH: v1}, date=T_CANON_NEW)
        sha = self.canon_commit({CANON_PATH: v1 + b"Amendment.\n"}, date="2026-11-01T00:00:00Z")
        self.refused(("038", sha), "drift", "adr/038-canon-" + sha[:7])

    def test_commit_times_do_not_matter(self):
        # a pure copy committed with an older date than the develop change
        # (a clock, a rebase): the content decides
        self.develop_commit({CANON_TARGET: self.OLD}, date=T_DEV_NEW)
        self.canon_commit({CANON_PATH: self.OLD}, date=T_DEV_OLD)
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_NEW)
        self.assertEqual(self.publish("038", sha)[0], 0)

    def test_recovery_after_drift(self):
        # (reviewer probe, as two canon commits) a refusal, then Reeve copies
        # the develop file into canon unchanged and amends in a later commit
        self.develop_commit({CANON_TARGET: self.OLD}, date=T_DEV_OLD)
        self.canon_commit({CANON_PATH: self.OLD}, date=T_CANON_ADD)
        self.develop_commit({CANON_TARGET: self.CHANGED}, date=T_DEV_NEW)
        first = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_NEW)
        self.refused(("038", first), "drift")
        self.canon_commit({CANON_PATH: self.CHANGED}, date="2026-11-01T00:00:00Z")
        sha = self.canon_commit({CANON_PATH: self.CHANGED + b"Amendment.\n"}, date="2026-11-02T00:00:00Z")
        rc, lines, err = self.publish("038", sha)
        self.assertEqual(rc, 0, "\n".join(lines) + err)
        self.assertEqual(self.remote_file("adr/038-canon-" + sha[:7], CANON_TARGET), self.CHANGED + b"Amendment.\n")

    def test_recovery_copy_and_amendment_in_one_commit_is_refused(self):
        # (reviewer probe as written) the copy and the amendment in one canon
        # commit: the develop text is still no canon version
        self.develop_commit({CANON_TARGET: self.OLD}, date=T_DEV_OLD)
        self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_ADD)
        self.develop_commit({CANON_TARGET: self.CHANGED}, date=T_DEV_NEW)
        sha = self.canon_commit({CANON_PATH: self.CHANGED + b"Amendment.\n"}, date=T_CANON_NEW)
        self.refused(("038", sha), "drift")

    def test_drift_reads_git_objects_not_the_working_tree(self):
        self.develop_commit({CANON_TARGET: self.OLD}, date=T_DEV_OLD)
        c0 = self.canon_commit({CANON_PATH: self.OLD}, date=T_CANON_ADD)
        self.develop_commit({CANON_TARGET: self.CHANGED}, date=T_DEV_NEW)
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_NEW)
        canon = os.path.join(self.tmp, "dr-canon")
        clone = os.path.join(self.tmp, "dr-cfgms")
        self.git("clone", "-q", "--no-checkout", "file://" + self.canon_remote, canon)
        self.git("clone", "-q", "-b", "develop", "file://" + self.remote, clone)
        full = os.path.join(clone, CANON_TARGET)
        # HEAD has CHANGED (drift); a working tree with canon's text does not hide it
        with open(full, "wb") as f:
            f.write(self.OLD)
        with self.assertRaises(ap.Refusal) as cm:
            ap.canon_drift(clone, canon, "038", CANON_TARGET, CANON_NAME, sha)
        self.assertEqual(cm.exception.reason, "drift")
        # HEAD has a canon version; working-tree bytes do not refuse it
        self.git("-C", clone, "checkout", "-q", "-f", "HEAD~1")
        with open(full, "wb") as f:
            f.write(b"garbage\n")
        note = ap.canon_drift(clone, canon, "038", CANON_TARGET, CANON_NAME, sha)
        self.assertIn("first publish", note)
        self.assertIn(self.git("-C", canon, "rev-parse", c0 + ":" + CANON_PATH).decode()[:12], note)

    def _published(self, canon_sha, text, date=T_DEV_NEW):
        msg = ("docs: add ADR 038 Example Decision (canon %s) (#999)\n\nRefs cfg-is/cfgms-canon@%s\n\n"
               "Canon-Commit: %s\n\nCo-authored-by: someone <s@example.invalid>\n" % (canon_sha[:7], canon_sha, canon_sha))
        return self.develop_commit({CANON_TARGET: text}, date=date, message=msg)

    def test_later_publish_matches_last_published(self):
        c1 = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_ADD)
        self._published(c1, CANON_TEXT, date=T_DEV_NEW)
        c2 = self.canon_commit({CANON_PATH: CANON_TEXT + b"Amendment.\n"}, date=T_CANON_NEW)
        rc, lines, err = self.publish("038", c2)
        self.assertEqual(rc, 0, "\n".join(lines) + err)
        self.assertEqual(self.remote_file("adr/038-canon-" + c2[:7], CANON_TARGET), CANON_TEXT + b"Amendment.\n")
        body = [c for c in self.gh_calls() if c[:2] == ["pr", "create"]][0]
        self.assertIn("matches canon " + c1[:12], body[body.index("--body") + 1])

    def test_later_publish_develop_changed_since(self):
        c1 = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_ADD)
        self._published(c1, CANON_TEXT, date=T_DEV_NEW)
        self.develop_commit({CANON_TARGET: CANON_TEXT + b"develop edit\n"}, date="2026-09-02T00:00:00Z")
        c2 = self.canon_commit({CANON_PATH: CANON_TEXT + b"Amendment.\n"}, date=T_CANON_NEW)
        lines = self.refused(("038", c2), "drift", "adr/038-canon-" + c2[:7])
        self.assertIn(c1[:12], lines[-1])

    def test_later_publish_trailer_names_unknown_canon_commit(self):
        c1 = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_ADD)
        self._published("e" * 40, CANON_TEXT, date=T_DEV_NEW)
        self.refused(("038", c1), "drift_base_unknown")

    def test_trailer_on_an_unrelated_commit_is_ignored(self):
        # a Canon-Commit line on a commit that did not touch the file does not count
        self.develop_commit({CANON_TARGET: self.OLD}, date=T_DEV_OLD)
        self.canon_commit({CANON_PATH: self.OLD}, date=T_CANON_ADD)
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_NEW)
        self.develop_commit({"README.md": "x\n"}, date=T_DEV_NEW, message="x\n\nCanon-Commit: " + "e" * 40)
        self.assertEqual(self.publish("038", sha)[0], 0)

    V1 = b"# ADR-038: Example Decision\n\nv1.\n"
    V2 = b"# ADR-038: Example Decision\n\nv2.\n"

    def _two_publishes(self):
        c1 = self.canon_commit({CANON_PATH: self.V1}, date=T_CANON_ADD)
        self._published(c1, self.V1, date=T_DEV_NEW)
        c2 = self.canon_commit({CANON_PATH: self.V2}, date=T_CANON_NEW)
        self._published(c2, self.V2, date="2026-10-02T00:00:00Z")
        c3 = self.canon_commit({CANON_PATH: self.V2 + b"Amendment.\n"}, date="2026-11-01T00:00:00Z")
        return c1, c2, c3

    def test_restore_commit_trailer_is_not_a_record(self):
        # A develop commit restores v1 and carries v1's Canon-Commit line (a
        # cherry-pick with a new subject): not a publish record. The record
        # is the v2 publish, and v1 on develop is a change since then.
        c1, c2, c3 = self._two_publishes()
        self.develop_commit({CANON_TARGET: self.V1}, date="2026-10-03T00:00:00Z",
                            message="Restore ADR 038 text\n\n(cherry picked from commit %s)\n\nCanon-Commit: %s\n"
                            % ("a" * 40, c1))
        lines = self.refused(("038", c3), "drift", "adr/038-canon-" + c3[:7])
        self.assertIn(c2[:12], lines[-1])

    def test_cherry_pick_of_a_publish_commit_is_a_record(self):
        # the same restore as an exact cherry-pick of the v1 publish (its
        # subject and trailer): a record of canon c1, and v1 is c1's text
        c1, c2, c3 = self._two_publishes()
        self._published(c1, self.V1, date="2026-10-03T00:00:00Z")
        rc, lines, err = self.publish("038", c3)
        self.assertEqual(rc, 0, "\n".join(lines) + err)

    def test_trailer_sha7_must_match_the_subject(self):
        # subject names canon c1, trailer names c0: not a record; the record
        # is the c1 publish and develop's c0 text is a change since then
        v0 = b"# ADR-038: Example Decision\n\nv0.\n"
        self.develop_commit({CANON_TARGET: v0}, date=T_DEV_OLD)
        c0 = self.canon_commit({CANON_PATH: v0}, date=T_CANON_ADD)
        c1 = self.canon_commit({CANON_PATH: self.V1}, date=T_CANON_NEW)
        self._published(c1, self.V1, date="2026-10-02T00:00:00Z")
        self.develop_commit({CANON_TARGET: v0}, date="2026-10-03T00:00:00Z",
                            message="docs: add ADR 038 Example Decision (canon %s)\n\nCanon-Commit: %s\n" % (c1[:7], c0))
        c2 = self.canon_commit({CANON_PATH: self.V2}, date="2026-11-01T00:00:00Z")
        self.refused(("038", c2), "drift")

    def test_record_subject_rule(self):
        sha = "0123456789abcdef0123456789abcdef01234567"
        good = ("docs: add ADR 038 Example Decision (canon 0123456)",
                "docs: replace ADR 038 Example — Decision (canon 0123456) (#6840)")
        bad = ("docs: add ADR 038 Example Decision (canon 0123456) extra",
               "Docs: add ADR 038 Example Decision (canon 0123456)",
               "docs: add ADR 38 Example Decision (canon 0123456)",
               "docs: add ADR 038 Example Decision (canon 012345)",
               "docs: add ADR 038 Example Decision (canon 0123456) (#0)",
               "Revert \"docs: add ADR 038 Example Decision (canon 0123456)\"")
        for s in good:
            self.assertTrue(ap.CANON_SUBJECT_RE.fullmatch(s), s)
        for s in bad:
            self.assertIsNone(ap.CANON_SUBJECT_RE.fullmatch(s), s)
        self.assertEqual(ap._canon_commit_subject("038", "Example Decision", False, sha), good[0])


class VerifyCanon(CanonBase, PRBase):
    """verify-canon: the host check of a --from-canon pull request."""

    def published_canon(self, text=CANON_TEXT):
        sha = self.canon_commit({CANON_PATH: text})
        rc, lines, err = self.publish("038", sha)
        self.assertEqual(rc, 0, "\n".join(lines) + err)
        self.set_pr(ref="adr/038-canon-" + sha[:7])
        return sha

    def hand_branch(self, canon_sha, files, message=None, ident=None, branch=None):
        """adr/038-canon-<sha7> as ONE hand-made commit on develop."""
        work = os.path.join(self.tmp, "vc")
        shutil.rmtree(work, ignore_errors=True)
        self.git("clone", "-q", "-b", "develop", "file://" + self.remote, work)
        for path, data in files.items():
            full = os.path.join(work, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as f:
                f.write(data)
            self.git("add", path, cwd=work)
        if message is None:
            message = ("docs: add ADR 038 Example Decision (canon %s)\n\nCanon-Commit: %s\n"
                       % (canon_sha[:7], canon_sha))
        env = dict(self.env)
        env.update(ident or self.TOKEN)
        subprocess.run(["git", "commit", "-q", "-m", message], cwd=work, env=env, check=True,
                       capture_output=True, timeout=60)
        branch = branch or "adr/038-canon-" + canon_sha[:7]
        self.git("push", "-q", "-f", "origin", "HEAD:refs/heads/" + branch, cwd=work)
        self.set_pr(ref=branch)

    def vc(self, *extra, env_extra=None):
        return self.run_cli("verify-canon", "999", *extra, env_extra=env_extra)

    def vc_failed(self, reason):
        rc, out, _ = self.vc()
        self.assertEqual(rc, 1, out)
        self.assertTrue(out.startswith("ADR_VERIFY:FAIL:" + reason), out)
        return out

    def test_pass_after_publish(self):
        sha = self.published_canon()
        rc, out, err = self.vc("--head", self.sha)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(out, "ADR_VERIFY:PASS canon=%s path=%s sha256=%s head=%s"
                         % (sha, CANON_TARGET, hashlib.sha256(CANON_TEXT).hexdigest(), self.sha))
        clones = [x for x in self.gh_calls() if x[:2] == ["repo", "clone"]]
        self.assertIn("--no-checkout", clones[-1])

    def test_pass_for_replace_and_when_autonomous(self):
        self.develop_commit({CANON_TARGET: b"# ADR-038: Example Decision\n\nOld.\n"})
        self.canon_commit({CANON_PATH: b"# ADR-038: Example Decision\n\nOld.\n"})
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, date=T_CANON_NEW)
        self.assertEqual(self.publish("038", sha)[0], 0)
        self.set_pr(ref="adr/038-canon-" + sha[:7])
        rc, out, _ = self.vc(env_extra={"CFGMS_AUTONOMOUS": "true"})
        self.assertEqual(rc, 0, out)

    def test_hand_made_commit_with_the_canon_bytes_passes(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        self.hand_branch(sha, {CANON_TARGET: CANON_TEXT})
        self.assertEqual(self.vc()[0], 0)

    def test_one_byte_differs(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        self.hand_branch(sha, {CANON_TARGET: CANON_TEXT + b"x"})
        self.vc_failed("content_differs")

    def test_subject_must_name_the_number_and_canon_commit(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        for subject in ("docs: add ADR 038 Example Decision (canon %s)" % ("0" * 7),
                        "docs: add ADR 039 Example Decision (canon %s)" % sha[:7],
                        "docs: ADR 038 (canon %s)" % sha[:7]):
            with self.subTest(subject=subject):
                self.hand_branch(sha, {CANON_TARGET: CANON_TEXT},
                                 message="%s\n\nCanon-Commit: %s\n" % (subject, sha))
                self.vc_failed("bad_subject")

    def test_trailer_must_name_the_canon_commit(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        other = self.canon_commit({"README.md": "x\n"}, date=T_CANON_NEW)
        for trailer in ("", "Canon-Commit: %s\n" % other):
            with self.subTest(trailer=trailer):
                self.hand_branch(sha, {CANON_TARGET: CANON_TEXT}, message=(
                    "docs: add ADR 038 Example Decision (canon %s)\n\n%s" % (sha[:7], trailer or "No trailer.\n")))
                self.vc_failed("trailer_mismatch")

    def test_two_commits(self):
        self.published_canon()
        work = os.path.join(self.tmp, "w3")
        self.git("clone", "-q", "-b", self.state["pr"]["head"]["ref"], "file://" + self.remote, work)
        self.git("commit", "-q", "--allow-empty", "-m", "change", cwd=work)
        self.git("push", "-q", "origin", "HEAD:" + self.state["pr"]["head"]["ref"], cwd=work)
        self.set_pr(ref=self.state["pr"]["head"]["ref"])
        self.vc_failed("not_one_commit")

    def test_commit_by_another_account(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        self.hand_branch(sha, {CANON_TARGET: CANON_TEXT}, ident={
            "GIT_AUTHOR_NAME": "someone", "GIT_AUTHOR_EMAIL": "7+someone@users.noreply.github.com",
            "GIT_COMMITTER_NAME": "someone", "GIT_COMMITTER_EMAIL": "7+someone@users.noreply.github.com"})
        self.vc_failed("commit_not_token_account")

    def test_wrong_file_and_second_file(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        self.hand_branch(sha, {"docs/architecture/decisions/039-example-decision.md": CANON_TEXT})
        self.vc_failed("wrong_file")
        self.hand_branch(sha, {CANON_TARGET: CANON_TEXT, "README.md": b"x\n"})
        self.vc_failed("not_exactly_one_file")

    def test_canon_file_name_differs(self):
        sha = self.canon_commit({"adr/038-other-name.md": CANON_TEXT})
        self.hand_branch(sha, {CANON_TARGET: CANON_TEXT})
        self.vc_failed("wrong_file")

    def test_status_must_match_develop(self):
        # develop has no such file: the PR must add it
        sha = self.canon_commit({CANON_PATH: CANON_TEXT})
        self.hand_branch(sha, {CANON_TARGET: CANON_TEXT})
        self.state["files"][0]["status"] = "modified"
        self.vc_failed("wrong_status")

    def test_later_canon_change_makes_it_a_rollback(self):
        sha = self.published_canon()
        self.canon_commit({CANON_PATH: CANON_TEXT + b"Amendment.\n"}, date=T_CANON_NEW)
        self.vc_failed("rollback")

    def test_canon_commit_not_on_main(self):
        sha = self.canon_commit({CANON_PATH: CANON_TEXT}, push=False)
        self.hand_branch(sha, {CANON_TARGET: CANON_TEXT})
        self.vc_failed("canon_")

    def test_fork_head_moved_and_branch(self):
        self.published_canon()
        self.state["pr"]["head"]["repo"]["full_name"] = "someone/cfgms"
        self.vc_failed("fork_head")
        self.state["pr"]["head"]["repo"]["full_name"] = "cfg-is/cfgms"
        rc, out, _ = self.vc("--head", "a" * 40)
        self.assertTrue(out.startswith("ADR_VERIFY:FAIL:head_moved"), out)
        self.state["pr"]["head"]["ref"] = "adr/issue-7"
        self.vc_failed("not_adr_branch")

    def test_closing_reference(self):
        self.published_canon()
        self.state["closing"] = 1
        self.vc_failed("closing_reference")

    def test_review_hook_picks_the_mode_by_branch(self):
        sha = self.published_canon()
        branch = self.state["pr"]["head"]["ref"]
        with open(self.state_file, "w") as f:
            json.dump(self.state, f)

        def hook(*args):
            r = subprocess.run(["bash", DISPATCH, "_test-adr-verify-line", "999", self.sha] + list(args),
                               env=self.env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
            return r.stdout.strip()

        self.assertTrue(hook(branch).startswith("ADR_VERIFY:PASS canon=" + sha + " "), hook(branch))
        self.assertTrue(hook("adr/issue-7").startswith("ADR_VERIFY:FAIL:not_adr_branch"), hook("adr/issue-7"))
        self.assertEqual(hook("feature/story-1-x"), "")
        self.assertEqual(hook("adr/038-canon-ABCDEF0"), "")


class AdrAnswer(unittest.TestCase):
    """no_story_class.adr_answer, called directly (the shell checks the count
    is a number first, so these branches are only reached here)."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("nsc", os.path.join(SCRIPTS, "no_story_class.py"))
        self.nsc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.nsc)

    def test_count_not_a_number(self):
        row = json.dumps({"filename": "docs/a.md"})
        for count in ("x", "", None, "1.5"):
            self.assertEqual(self.nsc.adr_answer([row], count), "unknown", count)
        self.assertEqual(self.nsc.adr_answer([row], -1), "unknown")
        self.assertEqual(self.nsc.adr_answer([row], "1"), "no")

    def test_row_not_json(self):
        self.assertEqual(self.nsc.adr_answer(["{not json"], 1), "unknown")
        # a bad row beside good ones, the count matching the good ones only
        good = json.dumps({"filename": "docs/a.md"})
        self.assertEqual(self.nsc.adr_answer([good, "{not json"], 1), "unknown")
        self.assertEqual(self.nsc.adr_answer([good, '"a string"'], 1), "unknown")
        self.assertEqual(self.nsc.adr_answer(['"a string"'], 1), "unknown")
        self.assertEqual(self.nsc.adr_answer(['{"filename": ""}'], 1), "unknown")
        self.assertEqual(self.nsc.adr_answer(['{"previous_filename": "x"}'], 1), "unknown")


class Output(unittest.TestCase):
    def test_detail_is_one_safe_line(self):
        self.assertEqual(ap._clean("a`b\nc$(d)"), "a?b?c?(d)")


if __name__ == "__main__":
    unittest.main()
