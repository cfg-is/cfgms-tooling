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
Issue #104: a failure after the create names the issue to close; the
read-back checks the `internal` label and the title; the whole body is
checked for control and bidi characters; and adr-publish.sh's own target
checks (adr_publish.check_develop_target: the path and the ADR number on
develop) run before the create.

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
# The fixture remote has a develop branch and the block rules are checked
# against it, so this suite runs with the base branch develop (it reaches
# the subprocesses too). test-base-branch.py checks that adr_publish reads
# CFGMS_BASE_BRANCH.
os.environ["CFGMS_BASE_BRANCH"] = "develop"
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
                    **{k: os.environ.get(k) for k in ("GH_REPO", "GH_HOST", "GH_ENTERPRISE_TOKEN",
                                                       "GITHUB_ENTERPRISE_TOKEN")}})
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
    labels = [] if os.environ.get("FAKE_DROP_LABELS") else req.get("labels", [])
    title = req["title"] + (" (edited)" if os.environ.get("FAKE_CHANGE_TITLE") else "")
    issue = {"number": 901, "title": title, "body": body, "labels": labels,
             "author": actor, "locked": False, "editor": None, "lastEditedAt": None, "edits": []}
    other = os.environ.get("FAKE_EDIT_BY")
    if other:
        # a body edit by another account right after the create
        who = json.loads(other)
        issue.update(editor=who, lastEditedAt="2026-12-01T00:00:00Z", edits=[actor, who])
    st["issue"] = issue
    save()
    if os.environ.get("FAKE_CREATE_FAIL"):
        # the issue is made, but the call times out
        print("gh: HTTP 504", file=sys.stderr); sys.exit(1)
    print(json.dumps({"number": 901, "node_id": "" if os.environ.get("FAKE_NO_NODE") else "I_node901",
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
            "number": 901, "title": i["title"],
            "labels": {"totalCount": len(i["labels"]), "nodes": [{"name": n} for n in i["labels"]]},
            "locked": i["locked"], "body": i["body"], "lastEditedAt": i["lastEditedAt"],
            "author": i["author"], "editor": i["editor"],
            "userContentEdits": {"totalCount": len(i["edits"]),
                                 "nodes": [{"editor": e} for e in i["edits"]]}}}}}))
        sys.exit(0)
# the trees API: develop -> docs -> architecture -> decisions
TREES = {"develop": [("docs", "a")], "a" * 40: [("architecture", "b")], "b" * 40: [("decisions", "c")]}
if len(argv) == 2 and argv[0] == "api" and argv[1].startswith("repos/cfg-is/cfgms/git/trees/"):
    ref = argv[1].rsplit("/", 1)[1]
    save()
    if ref == "c" * 40:
        names = json.loads(os.environ.get("FAKE_ADR_FILES", '["001-first.md", "040-prior.md"]'))
        tree = [{"path": n, "mode": "100644", "type": "blob", "sha": "d" * 40} for n in names]
    elif ref in TREES:
        tree = [{"path": n, "mode": "040000", "type": "tree", "sha": c * 40} for n, c in TREES[ref]]
    else:
        print("gh: HTTP 404", file=sys.stderr); sys.exit(1)
    print(json.dumps({"sha": "e" * 40, "truncated": False, "tree": tree}))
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
        for f in ("pipeline-helper.sh", "adr_publish.py", "lib/strict-body-read.py", "lib/private-marker.py",
                  "fsm/secrets_scan.py", "fsm/runtime.py", "fsm/outputs.py", "fsm/basebranch.py"):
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
                    if k not in ("CFGMS_AUTONOMOUS", "GIT_DIR", "GIT_WORK_TREE", "GH_REPO", "GH_HOST",
                                 "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")}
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

    def kinds(self):
        return [("create" if c[:3] == ["api", "--method", "POST"] else
                 "lock" if any("lockLockable" in a for a in c) else
                 "read" if any("userContentEdits" in a for a in c) else
                 "tree" if c[1:2] and c[1].startswith("repos/cfg-is/cfgms/git/trees/") else "other")
                for c in self.calls()]

    # --- the issue the verb makes -----------------------------------------
    def test_files_a_locked_internal_issue_that_adr_publish_accepts(self):
        raw = body_with()
        rc, out = self.run_helper("docs: ADR 041 example choice", self.write_body(raw))
        self.assertEqual(rc, 0, out)
        self.assertIn("CREATED_ADR_ISSUE:901:https://github.com/cfg-is/cfgms/issues/901", out)
        block = ap.parse_block(raw)
        self.assertIn("ADR_CHECKED:#901:%s:%s" % (PATH_OK, block["sha256"]), out)
        st = self.store()
        # the develop tree reads (target checks), then create, lock,
        # read-back; no board, no label edit
        self.assertEqual(self.kinds(), ["tree"] * 4 + ["create", "lock", "read"], self.calls())
        self.assertTrue(all(c["GH_REPO"] is None for c in st["calls"]))
        req = json.loads(st["calls"][self.kinds().index("create")]["input"])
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

    # --- Issue #104: after the create ---------------------------------------
    def test_a_failure_after_the_create_names_the_issue_to_close(self):
        """Item 2: a rerun would make a second issue, so every failure after
        the create says which issue to close before filing again."""
        cases = {"lock": {"FAKE_LOCK_FAIL": "1"}, "author": {"FAKE_ACTOR": json.dumps(PERSON)},
                 "labels": {"FAKE_DROP_LABELS": "1"}, "title": {"FAKE_CHANGE_TITLE": "1"}}
        for name, env in cases.items():
            with self.subTest(case=name):
                with open(self.state, "w") as f:
                    json.dump({"calls": [], "issue": None}, f)
                rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()), **env)
                self.assertNotEqual(rc, 0, out)
                self.assertIn("close issue #901 before you file again", out)
                self.assertNotIn("CREATED_ADR_ISSUE", out)

    def test_a_dropped_internal_label_is_refused(self):
        """Item 3: GitHub drops a label without an error when the token lacks
        triage or push rights; the read-back must see `internal`."""
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()), FAKE_DROP_LABELS="1")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("post:internal_label_missing", out)

    def test_a_changed_title_is_refused(self):
        """Item 3: the read-back title must be the title that was sent."""
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()), FAKE_CHANGE_TITLE="1")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("post:title_differs", out)

    # --- Issue #104: adr-publish.sh's target checks before the create ------
    def assert_refused_before_create(self, raw, needle, **env):
        rc, out = self.run_helper("docs: ADR 041", self.write_body(raw), **env)
        self.assertNotEqual(rc, 0, out)
        self.assertIn(needle, out)
        self.assertIn("nothing was created", out)
        self.assertNotIn("create", self.kinds(), self.calls())

    def test_the_target_checks_of_adr_publish_run_before_the_create(self):
        """Item 5: a body that adr-publish.sh would refuse for its target (a
        file that exists without `replace`, a missing file with `replace`, an
        ADR number another file holds) is refused before the create."""
        self.assert_refused_before_create(body_with(), "pre:path_exists_on_develop",
                                          FAKE_ADR_FILES=json.dumps(["041-example-choice.md"]))
        self.assert_refused_before_create(body_with(), "pre:adr_number_taken",
                                          FAKE_ADR_FILES=json.dumps(["041-other.md"]))
        self.assert_refused_before_create(body_with(replace=True), "pre:replace_target_missing")
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with(replace=True)),
                                  FAKE_ADR_FILES=json.dumps(["040-prior.md", "041-example-choice.md"]))
        self.assertEqual(rc, 0, out)

    def test_the_target_check_is_adr_publish_verify_logic(self):
        """Item 5: one copy of the logic. check_develop_target is what
        adr_publish.verify runs on the develop tree."""
        import inspect
        self.assertIn("check_develop_target(", inspect.getsource(ap.verify))
        block = ap.parse_block(body_with())
        ap.check_develop_target(block, [{"path": "040-prior.md"}])
        for names, reason in ((["041-example-choice.md"], "path_exists_on_develop"),
                              (["041-other.md"], "adr_number_taken")):
            with self.subTest(reason=reason):
                with self.assertRaises(ap.Refusal) as cm:
                    ap.check_develop_target(block, [{"path": n} for n in names])
                self.assertEqual(cm.exception.reason, reason)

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

    def test_control_and_bidi_characters_outside_the_block_are_refused(self):
        """Item 4: only the block is published, but the issue page shows the
        text around it; that text gets the block's character rule
        (adr_publish._REFUSED_CATEGORIES: Cc other than tab and LF, Cf, Zl,
        Zp, Co, Cn, Cs)."""
        for name, ch in (("escape", "\x1b"), ("rlo", "\u202e"), ("isolate", "\u2066"),
                         ("rlm", "\u200f"), ("alm", "\u061c"), ("line_sep", "\u2028"),
                         ("c1", "\u0085"), ("del", "\x7f"), ("cr", "\r"),
                         ("zwsp", "\u200b"), ("zwnj", "\u200c"), ("zwj", "\u200d"),
                         ("word_joiner", "\u2060"), ("bom", "\ufeff"), ("soft_hyphen", "\u00ad"),
                         ("invisible_times", "\u2062"), ("inhibit_swap", "\u206a"),
                         ("annotation", "\ufff9"), ("private_use", "\ue000"),
                         ("tag", "\U000e0041"), ("tag_begin", "\U000e0001"),
                         ("unassigned", "\u0378")):
            for where in ("before", "after"):
                with self.subTest(char=name, where=where):
                    text = ("Text %s here.\n\n" if where == "before" else "\n\nText %s here.\n") % ch
                    raw = body_with(**{where: text})
                    self.assert_refused_without_calls(("docs: ADR 041", self.write_body(raw)),
                                                      "pre:body_refused_character")
        # tab and LF around the block, and visible non-ASCII text, are fine
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with(before="A\tb \u00e9 \u2014 \u00fc\n\n")))
        self.assertEqual(rc, 0, out)

    def test_the_body_rule_is_the_block_rule(self):
        """ORC finding 1: one character rule, the block's, over the whole body."""
        for ch in ("\u200b", "\U000e0041", "\ue000", "\u202e", "\x1b"):
            with self.subTest(ch=repr(ch)):
                with self.assertRaises(ap.Refusal) as cm:
                    ap.check_body_characters("ok\n" + ch + "\n")
                self.assertEqual(cm.exception.reason, "body_refused_character")
                self.assertIn("line 2", cm.exception.detail)
        ap.check_body_characters("tab\there\nnext \u00e9\n")

    def test_a_title_with_outer_whitespace_is_refused(self):
        """ORC finding 2: GitHub trims the title, so the read-back would not
        match; refuse it before the create."""
        for t in ("docs: ADR 041 ", " docs: ADR 041", "docs: ADR 041\u00a0"):
            with self.subTest(title=repr(t)):
                self.assert_refused_without_calls((t, self.write_body(body_with())), "pre:title_whitespace")

    def test_a_caller_gh_host_never_reaches_any_call(self):
        """ORC finding 4: GH_REPO, GH_HOST and the enterprise tokens are unset
        before the first network call, the develop tree reads included."""
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()),
                                  GH_REPO="other/repo", GH_HOST="ghe.example.invalid",
                                  GH_ENTERPRISE_TOKEN="x", GITHUB_ENTERPRISE_TOKEN="y")
        self.assertEqual(rc, 0, out)
        calls = self.store()["calls"]
        self.assertIn("tree", self.kinds())
        for c in calls:
            self.assertEqual((c["GH_REPO"], c["GH_HOST"], c["GH_ENTERPRISE_TOKEN"],
                              c["GITHUB_ENTERPRISE_TOKEN"]), (None, None, None, None), c["argv"])

    def test_a_failed_create_call_says_the_issue_may_exist(self):
        """ORC finding 3: a timeout or 5xx on the create may still have made
        the issue; the message says how to find it."""
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()), FAKE_CREATE_FAIL="1")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("the issue may exist", out)
        self.assertIn("docs: ADR 041", out)
        self.assertIn("close it before you file again", out)

    def test_a_create_output_without_a_node_id_names_the_issue(self):
        """ORC finding 3: the number is known, so the message names it."""
        rc, out = self.run_helper("docs: ADR 041", self.write_body(body_with()), FAKE_NO_NODE="1")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("NEXT: close issue #901 before you file again", out)
        self.assertIn("no node id", out)
        self.assertNotIn("lock", self.kinds(), self.calls())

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
