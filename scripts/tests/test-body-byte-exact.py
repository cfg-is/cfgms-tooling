#!/usr/bin/env python3
"""
Tests: every body-writing pipeline-helper.sh verb sends the body file byte
for byte (Issue #94).

The body holds text that a shell or a format string could change: the JSON
escape text \\u001b and \\u0007 (backslash, `u`, four hex digits), the escape
text \\n and \\t, a double backslash, `%s`, `$(x)`, and non-ASCII characters.
Each verb runs with that body file, and the test asserts that the body the
verb hands to GitHub, and the body the stand-in GitHub then holds, are equal
to the file bytes.

Verbs: file-fix, create-fix-issue, create-story, create-story --defer then
materialize-issue, create-epic, create-tooling-issue, create-community-issue,
comment, edit-body, append-section.

No network: a stand-in `gh` on PATH keeps drafts, issues and comments in a
JSON state file and logs every body it is sent: the `--body-file` bytes for
the `gh issue` subcommands create, edit and comment, and the GraphQL variable for
`gh api graphql --input -` (project-queue.sh create-draft). The real
pipeline-helper.sh and project-queue.sh run from a copy at
<tmp repo>/.claude/tooling/scripts/ in a fresh `git init` repository, so the
repo root, .claude/pipeline.yaml and .pipeline-scratch/ are the test's.

Run: python3 scripts/tests/test-body-byte-exact.py
"""
import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))

# A body that passes validate-story-body, with the characters under test in
# every section. Literal characters: `\\u001b` in this source is the six
# characters backslash, u, 0, 0, 1, b.
BODY = (
    "## Goal\n"
    "Keep the JSON escape text \\u001b and \\u0007 as written.\n"
    "\n"
    "Escape text: \\n and \\t and a double backslash \\\\ and C:\\Windows\\path.\n"
    "Format and shell text: %s %d %% $(x) `whoami` ${HOME} $HOME.\n"
    "Non-ASCII: \u00e9 \u2014 \u00fc.\n"
    "\tA tabbed line.\n"
    "\n"
    "## Dependencies\n"
    "None\n"
    "\n"
    "## Files In Scope\n"
    "- `scripts/pipeline-helper.sh` \\u001b[31m %s $(x)\n"
).encode("utf-8")

GH_FAKE = r'''#!/usr/bin/env python3
"""gh stand-in: drafts, issues and comments in $FAKE_STATE; logs every body."""
import base64, json, os, sys
argv = sys.argv[1:]
path = os.environ["FAKE_STATE"]
st = json.load(open(path))
stdin = sys.stdin.buffer.read() if "--input" in argv else b""
st["calls"].append(argv)

def save():
    json.dump(st, open(path, "w"))

def opt(name):
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None

def sent(via, data):
    st["sent"].append({"via": via, "body": base64.b64encode(data).decode()})

def new_issue(body_b64, repo):
    st["next"] += 1
    n = st["next"]
    st["issues"][str(n)] = {"body": body_b64, "repo": repo, "updatedAt": "2026-12-01T00:00:00Z"}
    return n

def done(out=""):
    save()
    if out:
        print(out)
    sys.exit(0)

if argv[:2] == ["api", "graphql"] and stdin:
    payload = json.loads(stdin.decode("utf-8"))
    q, v = payload["query"], payload.get("variables", {})
    if "addProjectV2DraftIssue" in q:
        data = v["b"].encode("utf-8")
        sent("create-draft", data)
        st["next"] += 1
        item = "PVTI_draft%06d" % st["next"]
        st["drafts"][item] = base64.b64encode(data).decode()
        done(json.dumps({"data": {"addProjectV2DraftIssue": {"projectItem": {"id": item}}}}))
    if "updateProjectV2ItemFieldValue" in q:
        done(json.dumps({"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": v["i"]}}}}))
    if "...on DraftIssue{body}" in q:
        # project-queue.sh materialize reads the draft body first (the
        # private-security-draft guard); it is not a body that is sent.
        body = base64.b64decode(st["drafts"][v["id"]]).decode("utf-8", errors="replace")
        done(json.dumps({"data": {"node": {"content": {"body": body}}}}))
    if "convertProjectV2DraftIssueItemToIssue" in q:
        n = new_issue(st["drafts"].pop(v["i"]), "cfg-is/cfgms")
        done(json.dumps({"data": {"convertProjectV2DraftIssueItemToIssue": {
            "item": {"content": {"id": "I_node%d" % n, "number": n}}}}}))
    if "lockLockable" in q:
        done(json.dumps({"data": {"lockLockable": {"clientMutationId": None}}}))
if argv[:2] == ["api", "graphql"]:
    done("{}")
if argv[:2] == ["api", "repos/cfg-is/cfgms"]:
    done("R_repo")
if argv[:1] == ["api"] and argv[1].startswith("repos/cfg-is/cfgms/issues/") and "has(" in " ".join(argv):
    # the keyed-slice target read (keyed_comment_guard): these targets are plain issues
    done("false")
if argv[:1] == ["api"] and argv[1].endswith("/labels"):
    done("{}")
if argv[:2] == ["issue", "create"]:
    data = open(opt("--body-file"), "rb").read()
    sent("issue-create", data)
    repo = opt("--repo")
    n = new_issue(base64.b64encode(data).decode(), repo)
    done("https://github.com/%s/issues/%d" % (repo, n))
if argv[:2] == ["issue", "edit"]:
    if "--body-file" in argv:
        data = open(opt("--body-file"), "rb").read()
        sent("issue-edit", data)
        st["issues"][argv[2]]["body"] = base64.b64encode(data).decode()
    done()
if argv[:2] == ["issue", "comment"]:
    data = open(opt("--body-file"), "rb").read()
    sent("issue-comment", data)
    st["comments"].append({"issue": argv[2], "body": base64.b64encode(data).decode()})
    done()
if argv[:2] == ["issue", "view"]:
    fields = (opt("--json") or "").split(",")
    issue = st["issues"].get(argv[2])
    if fields == ["id"]:
        done("I_node" + argv[2])
    body = base64.b64decode(issue["body"]).decode("utf-8") if issue else ""
    if fields == ["body"]:
        done(body)
    if set(fields) == {"updatedAt", "body"}:
        done(json.dumps({"updatedAt": issue["updatedAt"], "body": body}))
save()
print("gh stand-in: unexpected call " + json.dumps(argv), file=sys.stderr)
sys.exit(1)
'''


class BodyByteExact(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="body-byte-exact-"))
        self.repo = os.path.join(self.tmp, "repo")
        s = os.path.join(self.repo, ".claude", "tooling", "scripts")
        shutil.copytree(SRC, s, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        with open(os.path.join(self.repo, ".claude", "pipeline.yaml"), "w") as f:
            f.write("project_id: PVT_test\nstatus_field_id: PVTSSF_status\n"
                    "status_option_Draft: opt_draft\n")
        self.scratch = os.path.join(self.repo, ".pipeline-scratch")
        os.makedirs(self.scratch)
        subprocess.run(["git", "init", "-q", self.repo], check=True, stdin=subprocess.DEVNULL)
        self.helper = os.path.join(s, "pipeline-helper.sh")
        self.body_file = os.path.join(self.scratch, "body.md")
        with open(self.body_file, "wb") as f:
            f.write(BODY)
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "gh"), "w") as f:
            f.write(GH_FAKE)
        os.chmod(os.path.join(bindir, "gh"), 0o755)
        self.state = os.path.join(self.tmp, "state.json")
        with open(self.state, "w") as f:
            json.dump({"calls": [], "sent": [], "drafts": {}, "issues": {}, "comments": [],
                       "next": 100}, f)
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("CFGMS_AUTONOMOUS", "GIT_DIR", "GIT_WORK_TREE", "GH_REPO", "GH_HOST")}
        self.env.update(PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_STATE=self.state,
                        PYTHONDONTWRITEBYTECODE="1", XDG_RUNTIME_DIR=os.path.join(self.tmp, "run"))
        os.makedirs(self.env["XDG_RUNTIME_DIR"], mode=0o700)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_helper(self, *args):
        r = subprocess.run(["bash", self.helper, *args], cwd=self.repo, env=self.env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, "helper %s failed:\n%s%s" % (args, r.stdout, r.stderr))
        return r.stdout

    def st(self):
        with open(self.state) as f:
            return json.load(f)

    def assert_sent(self, via, count=1):
        sent = [base64.b64decode(x["body"]) for x in self.st()["sent"]]
        self.assertEqual(len(sent), count, "bodies sent: %r" % self.st()["sent"])
        self.assertEqual(self.st()["sent"][-1]["via"], via)
        for got in sent:
            self.assertEqual(got, BODY, "sent body differs from the file bytes")

    def assert_issue_body(self, num):
        got = base64.b64decode(self.st()["issues"][str(num)]["body"])
        self.assertEqual(got, BODY, "issue #%s body differs from the file bytes" % num)

    def test_file_fix(self):
        self.run_helper("file-fix", "Fix: byte exact", self.body_file)
        self.assert_sent("create-draft")
        self.assert_issue_body(102)

    def test_create_fix_issue(self):
        self.run_helper("create-fix-issue", "Fix: byte exact", self.body_file)
        self.assert_sent("create-draft")
        self.assert_issue_body(102)

    def test_create_story(self):
        self.run_helper("create-story", "0", "Story: byte exact", self.body_file)
        self.assert_sent("create-draft")
        self.assert_issue_body(102)

    def test_create_story_defer_then_materialize_issue(self):
        out = self.run_helper("create-story", "0", "Story: byte exact", self.body_file, "--defer")
        self.assertIn("CREATED_DRAFT:PVTI_draft000101", out)
        self.run_helper("materialize-issue", "PVTI_draft000101")
        self.assert_sent("create-draft")
        self.assert_issue_body(102)

    def test_create_epic(self):
        self.run_helper("create-epic", "Epic: byte exact", self.body_file)
        self.assert_sent("issue-create")
        self.assert_issue_body(101)

    def test_create_tooling_issue(self):
        out = self.run_helper("create-tooling-issue", "Tooling: byte exact", self.body_file)
        self.assertIn("CREATED_TOOLING_ISSUE:101:", out)
        self.assert_sent("issue-create")
        self.assert_issue_body(101)

    def test_create_community_issue(self):
        self.run_helper("create-community-issue", "Community: byte exact", self.body_file)
        self.assert_sent("issue-create")
        self.assert_issue_body(101)

    def test_comment(self):
        self.run_helper("comment", "7", self.body_file)
        self.assert_sent("issue-comment")
        self.assertEqual(base64.b64decode(self.st()["comments"][0]["body"]), BODY)

    def test_edit_body(self):
        st = self.st()
        st["issues"]["7"] = {"body": base64.b64encode(b"old\n").decode(), "repo": "cfg-is/cfgms",
                             "updatedAt": "2026-12-01T00:00:00Z"}
        with open(self.state, "w") as f:
            json.dump(st, f)
        self.run_helper("edit-body", "7", self.body_file, "2026-12-01T00:00:00Z")
        self.assert_sent("issue-edit")
        self.assert_issue_body(7)

    def test_append_section(self):
        # The content goes to awk through ENVIRON: `awk -v` would read its
        # backslash escapes, so the text sent would not be the file that the
        # private-security-draft check read.
        old = b"## Goal\nold goal C:\\dir \\u001b\n## Notes\nend\n"
        st = self.st()
        st["issues"]["7"] = {"body": base64.b64encode(old).decode(), "repo": "cfg-is/cfgms",
                             "updatedAt": "2026-12-01T00:00:00Z"}
        with open(self.state, "w") as f:
            json.dump(st, f)
        self.run_helper("append-section", "7", "Notes", self.body_file)
        want = b"## Goal\nold goal C:\\dir \\u001b\n## Notes\n\n" + BODY.rstrip(b"\n") + b"\nend\n"
        got = base64.b64decode(self.st()["issues"]["7"]["body"])
        self.assertEqual(got, want, "append-section changed the bytes")


if __name__ == "__main__":
    unittest.main(verbosity=2)
