#!/usr/bin/env python3
"""
Tests: `pipeline-helper.sh file-adr <title> <body_file>` (Issue #101).

file-adr files the issue that scripts/adr-publish.sh reads: a locked
`internal` issue with one adr-publish block, no `story` / `bug` label and no
project item. These tests check that the block rules of adr_publish.py run
before any network call, that the body is sent byte for byte, that the only
calls are the issue create, the lock and the read-back, and that the issue the
calls make passes adr_publish.check_issue and parse_block when Reeve's App
token makes it (and fails when another account makes it or edits the body).

No network: a stand-in `gh` on PATH keeps the issue in a JSON state file the
way GitHub would (the author and every body edit are the account the token
acts as) and logs every call. The helper runs from a copy at
<tmp repo>/.claude/tooling/scripts/ in a fresh `git init` repository, so its
repo root and .pipeline-scratch/ are the test's.

Run: python3 scripts/tests/test-file-adr.py
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
spec = importlib.util.spec_from_file_location("adr_publish", os.path.join(SRC, "adr_publish.py"))
ap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ap)

REEVE = {"__typename": "Bot", "login": "cfg-reeve"}
PERSON = {"__typename": "User", "login": "person-a"}
PATH_OK = "docs/architecture/decisions/041-example-choice.md"
TEXT_OK = "# ADR-041: Example Choice\n\n**Status:** Accepted\n\n\tA tabbed line, é and —.\nLast line."


def body_with(text=TEXT_OK, path=PATH_OK, replace=False, before="Approved with Reeve.  \n\n",
              after="\n\nTrailing text.\n"):
    begin = '<!-- adr-publish begin path="%s"%s -->' % (path, " replace" if replace else "")
    return before + begin + "\n" + text + "\n<!-- adr-publish end -->" + after


GH_FAKE = r'''#!/usr/bin/env python3
"""gh stand-in: one issue store, as GitHub keeps it, in $FAKE_STATE."""
import json, os, sys
argv = sys.argv[1:]
path = os.environ["FAKE_STATE"]
st = json.load(open(path))
stdin_payload = None
if "--input" in argv:
    stdin_payload = open(argv[argv.index("--input") + 1], encoding="utf-8").read()
st["calls"].append({"argv": argv, "input": stdin_payload,
                    "GH_REPO": os.environ.get("GH_REPO")})
actor = json.loads(os.environ["FAKE_ACTOR"])
def save():
    json.dump(st, open(path, "w"))
def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None
if argv[:4] == ["api", "--method", "POST", "repos/cfg-is/cfgms/issues"]:
    req = json.loads(stdin_payload)
    body = req["body"]
    if os.environ.get("FAKE_STRIP_BODY"):
        body = body.rstrip("\n")
    issue = {"number": 901, "title": req["title"], "body": body, "labels": req.get("labels", []),
             "author": actor, "locked": False, "editor": None, "lastEditedAt": None, "edits": []}
    other = os.environ.get("FAKE_EDIT_BY")
    if other:
        # a body edit by another account right after the create
        who = json.loads(other)
        issue.update(editor=who, lastEditedAt="2026-12-01T00:00:00Z", edits=[actor, who])
    st["issue"] = issue
    save()
    print(json.dumps({"number": 901, "node_id": "I_node901",
                      "html_url": "https://github.com/cfg-is/cfgms/issues/901"}))
    sys.exit(0)
if argv[:2] == ["api", "graphql"]:
    query = next((a for a in argv if a.startswith("query=")), "")
    if "lockLockable" in query:
        if os.environ.get("FAKE_LOCK_FAIL"):
            print("gh: HTTP 502", file=sys.stderr); save(); sys.exit(1)
        if opt("-f") and argv[argv.index("-f", argv.index("-f") + 1) + 1] == "l=I_node901":
            st["issue"]["locked"] = True
        save()
        print(json.dumps({"data": {"lockLockable": {"clientMutationId": None}}}))
        sys.exit(0)
    if "userContentEdits" in query:
        i = st.get("issue")
        save()
        if i is None or "n=901" not in argv:
            print(json.dumps({"data": {"repository": {"issue": None}}})); sys.exit(0)
        print(json.dumps({"data": {"repository": {"issue": {
            "number": 901, "locked": i["locked"], "body": i["body"], "lastEditedAt": i["lastEditedAt"],
            "author": i["author"], "editor": i["editor"],
            "userContentEdits": {"totalCount": len(i["edits"]),
                                 "nodes": [{"editor": e} for e in i["edits"]]}}}}}))
        sys.exit(0)
save()
print("gh stand-in: unexpected call " + json.dumps(argv), file=sys.stderr)
sys.exit(1)
'''


class FileAdr(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="file-adr-"))
        self.repo = os.path.join(self.tmp, "repo")
        s = os.path.join(self.repo, ".claude", "tooling", "scripts")
        os.makedirs(os.path.join(s, "lib"))
        os.makedirs(os.path.join(s, "fsm"))
        os.makedirs(os.path.join(self.repo, ".pipeline-scratch"))
        subprocess.run(["git", "init", "-q", self.repo], check=True, stdin=subprocess.DEVNULL)
        for f in ("pipeline-helper.sh", "adr_publish.py", "lib/strict-body-read.py",
                  "fsm/secrets_scan.py", "fsm/runtime.py", "fsm/outputs.py"):
            shutil.copy(os.path.join(SRC, f), os.path.join(s, f))
        for f in os.listdir(os.path.join(SRC, "lib")):
            if f.endswith(".sh"):
                shutil.copy(os.path.join(SRC, "lib", f), os.path.join(s, "lib", f))
        self.helper = os.path.join(s, "pipeline-helper.sh")
        self.scratch = os.path.join(self.repo, ".pipeline-scratch")
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "gh"), "w") as f:
            f.write(GH_FAKE)
        os.chmod(os.path.join(bindir, "gh"), 0o755)
        self.state = os.path.join(self.tmp, "state.json")
        with open(self.state, "w") as f:
            json.dump({"calls": [], "issue": None}, f)
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("CFGMS_AUTONOMOUS", "GIT_DIR", "GIT_WORK_TREE", "GH_REPO", "GH_HOST")}
        self.env.update(PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_STATE=self.state,
                        FAKE_ACTOR=json.dumps(REEVE), PYTHONDONTWRITEBYTECODE="1")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_body(self, content, name="adr.md"):
        p = os.path.join(self.scratch, name)
        with open(p, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode("utf-8"))
        return p

    def run_helper(self, *args, **env):
        e = dict(self.env)
        e.update(env)
        r = subprocess.run(["bash", self.helper, "file-adr", *args], capture_output=True, text=True,
                           env=e, stdin=subprocess.DEVNULL, timeout=120)
        return r.returncode, r.stdout + r.stderr

    def store(self):
        with open(self.state) as f:
            return json.load(f)

    def calls(self):
        return [c["argv"] for c in self.store()["calls"]]

    # --- the issue the verb makes -----------------------------------------
    def test_files_a_locked_internal_issue_that_adr_publish_accepts(self):
        raw = body_with()
        rc, out = self.run_helper("docs: ADR 041 example choice", self.write_body(raw))
        self.assertEqual(rc, 0, out)
        self.assertIn("CREATED_ADR_ISSUE:901:https://github.com/cfg-is/cfgms/issues/901", out)
        block = ap.parse_block(raw)
        self.assertIn("ADR_CHECKED:#901:%s:%s" % (PATH_OK, block["sha256"]), out)
        st = self.store()
        # exactly three calls: create, lock, read-back; no board, no label edit
        kinds = [("create" if c[:3] == ["api", "--method", "POST"] else
                  "lock" if any("lockLockable" in a for a in c) else
                  "read" if any("userContentEdits" in a for a in c) else "other") for c in self.calls()]
        self.assertEqual(kinds, ["create", "lock", "read"], self.calls())
        self.assertTrue(all(c["GH_REPO"] is None for c in st["calls"]))
        req = json.loads(st["calls"][0]["input"])
        self.assertEqual(req["labels"], ["internal"])           # no story, no bug
        self.assertEqual(req["title"], "docs: ADR 041 example choice")
        self.assertEqual(req["body"].encode("utf-8"), raw.encode("utf-8"))   # byte for byte
        # the issue as the store holds it passes adr-publish.sh's own checks
        issue = {"number": 901, "locked": st["issue"]["locked"], "body": st["issue"]["body"],
                 "lastEditedAt": st["issue"]["lastEditedAt"], "author": st["issue"]["author"],
                 "editor": st["issue"]["editor"],
                 "userContentEdits": {"totalCount": len(st["issue"]["edits"]),
                                      "nodes": [{"editor": e} for e in st["issue"]["edits"]]}}
        ap.check_issue(issue)
        self.assertEqual(ap.parse_block(issue["body"])["text"], block["text"])

    def test_another_account_as_author_is_refused_after_the_create(self):
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()),
                                  FAKE_ACTOR=json.dumps(PERSON))
        self.assertNotEqual(rc, 0)
        self.assertIn("#901 exists but adr-publish.sh would refuse it", out)
        self.assertIn("author_not_reeve", out)
        self.assertNotIn("CREATED_ADR_ISSUE", out)

    def test_a_body_edit_by_another_account_is_refused(self):
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()),
                                  FAKE_EDIT_BY=json.dumps(PERSON))
        self.assertNotEqual(rc, 0)
        self.assertIn("last_editor_not_reeve", out)

    def test_a_changed_body_on_the_server_is_refused(self):
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()), FAKE_STRIP_BODY="1")
        self.assertNotEqual(rc, 0)
        self.assertIn("body_differs", out)

    def test_a_failed_lock_says_the_issue_is_unlocked(self):
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()), FAKE_LOCK_FAIL="1")
        self.assertNotEqual(rc, 0)
        self.assertIn("UNLOCKED", out)
        self.assertNotIn("CREATED_ADR_ISSUE", out)

    # --- refused before any call ------------------------------------------
    def assert_refused_without_calls(self, args, needle, **env):
        rc, out = self.run_helper(*args, **env)
        self.assertNotEqual(rc, 0, out)
        self.assertIn(needle, out)
        self.assertEqual(self.calls(), [], out)

    def test_block_rules_are_adr_publish_rules(self):
        two = body_with() + body_with(before="", after="\n")
        cases = {
            "no_block": "Just prose, no block.\n",
            "not_exactly_one_block": two,
            "malformed_marker": body_with(path="docs/architecture/decisions/041-Bad.md"),
            "heading_mismatch": body_with(text="# ADR-042: Example\n\nText."),
            "title_closing_keyword": body_with(text="# ADR-041: Example fixes #12\n\nText."),
            "refused_character": body_with(text="# ADR-041: Example\n\nA ‮ B."),
            "empty_text": body_with(text="").replace("\n\n<!-- adr-publish end", "\n<!-- adr-publish end"),
        }
        for reason, raw in cases.items():
            with self.subTest(reason=reason):
                self.assert_refused_without_calls(("docs: ADR 041", self.write_body(raw)), "pre:" + reason)

    def test_a_body_that_is_not_utf8_is_refused(self):
        raw = body_with().encode("utf-8").replace(b"Approved", b"\xff\xfe")
        self.assert_refused_without_calls(("docs: ADR 041", self.write_body(raw)), "pre:not_utf8")

    def test_an_issue_title_with_a_closing_keyword_is_refused(self):
        self.assert_refused_without_calls(("docs: ADR 041 closes #7", self.write_body(body_with())),
                                          "pre:title_closing_keyword")

    def test_autonomous_is_refused(self):
        for v in ("true", "1", "yes"):
            with self.subTest(v=v):
                self.assert_refused_without_calls(("docs: ADR 041", self.write_body(body_with())),
                                                  "CFGMS_AUTONOMOUS", CFGMS_AUTONOMOUS=v)
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()), CFGMS_AUTONOMOUS="false")
        self.assertEqual(rc, 0, out)

    def test_flags_and_extra_arguments_are_refused(self):
        b = self.write_body(body_with())
        self.assert_refused_without_calls(("docs: ADR 041", b, "--defer"), "exactly 2 arguments")
        self.assert_refused_without_calls(("docs: ADR 041",), "exactly 2 arguments")
        self.assert_refused_without_calls(("--repo", b), "starts with '-'")

    def test_the_strict_body_rules_apply(self):
        outside = os.path.join(self.tmp, "adr.md")
        with open(outside, "w") as f:
            f.write(body_with())
        self.assert_refused_without_calls(("docs: ADR 041", outside), "must be under")
        token = body_with(before="ghp_" + "a" * 36 + "\n")
        self.assert_refused_without_calls(("docs: ADR 041", self.write_body(token)), "secret rule")


if __name__ == "__main__":
    unittest.main()
