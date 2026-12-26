"""
What the tests of po-act.sh audit-close and epic_audit.py share: the stand-ins
(gh, project-queue.sh, pipeline-helper.sh), the run dirs, the fixture
repository and AuditCloseCase, the test case with their helpers.
Used by test-audit-close.py, test-audit-close-open-points.py and
test-epic-audit.py.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PO_ACT = os.path.join(SCRIPT_DIR, "..", "po-act.sh")
GUARD = os.path.join(SCRIPT_DIR, "runtime-guard")
BASH = shutil.which("bash")
sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "fsm"))
sys.path.insert(0, os.path.join(SCRIPT_DIR, ".."))

import state as statemod  # noqa: E402

RATE = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"
GQL_RATE = "GraphQL: API rate limit already exceeded for user ID 1."

# The stand-in gh. world keys: issues {N: {state}}, comments {N: [{author_association,
# body}]}, assoc (author association of a new comment), fail [{match, err, times}],
# reset (epoch of the rate-limit reset), search [PR numbers of the head branch
# search], pulls {PR: {ref, merged_at}}, perms {login: permission} (a missing
# login answers 404); the comments of a PR are comments {PR: [...]}.
GH_FAKE = r'''#!/usr/bin/env python3
import json, os, sys
path = os.environ["FAKE_GH_WORLD"]
world = json.load(open(path))
argv = sys.argv[1:]
stdin = ""
if "--input" in argv:
    stdin = sys.stdin.read()
with open(os.environ["FAKE_GH_LOG"], "a") as fh:
    fh.write(json.dumps({"argv": argv, "stdin": stdin}) + "\n")
text = " ".join(argv)
for rule in world.get("fail") or []:
    if rule["match"] in text and rule.get("times", 1) != 0:
        rule["times"] = rule.get("times", 1) - 1
        json.dump(world, open(path, "w"))
        sys.stderr.write(rule["err"] + "\n")
        sys.exit(1)
def save():
    json.dump(world, open(path, "w"))
if argv[:1] != ["api"]:
    sys.exit(1)
rest = argv[1:]
method = "GET"
if rest[:1] == ["-X"]:
    method, rest = rest[1], rest[2:]
target = rest[0]
if target == "graphql":
    if "gql_issue" not in world:
        sys.exit(1)
    print(json.dumps({"data": {"repository": {"issue": world["gql_issue"]}}}))
    sys.exit(0)
if target == "user":
    if world.get("me_fail"):
        sys.stderr.write("gh: Bad credentials (HTTP 401)\n")
        sys.exit(1)
    print(json.dumps({"login": world.get("me", "orc-bot")}))
    sys.exit(0)
if target == "rate_limit":
    reset = world.get("reset", 0)
    rate = world.get("rate") or {"core": {"remaining": 0, "reset": reset},
                                 "graphql": {"remaining": 0, "reset": reset}}
    print(json.dumps({"resources": rate}))
    sys.exit(0)
if target.startswith("search/issues?"):
    nums = world.get("search") or []
    print(json.dumps({"total_count": len(nums), "items": [{"number": k} for k in nums],
                      "incomplete_results": bool(world.get("search_incomplete"))}))
    sys.exit(0)
if target.startswith("repos/cfg-is/cfgms/pulls/"):
    pull = (world.get("pulls") or {}).get(target.rsplit("/", 1)[1])
    if pull is None:
        sys.stderr.write("gh: Not Found (HTTP 404)\n")
        sys.exit(1)
    print(json.dumps({"head": {"ref": pull.get("ref", "")}, "merged_at": pull.get("merged_at")}))
    sys.exit(0)
if target.startswith("repos/cfg-is/cfgms/collaborators/"):
    perm = (world.get("perms") or {}).get(target.split("/")[4])
    if perm is None:
        sys.stderr.write("gh: Not Found (HTTP 404)\n")
        sys.exit(1)
    print(json.dumps({"permission": perm}))
    sys.exit(0)
prefix = "repos/cfg-is/cfgms/issues/"
if not target.startswith(prefix):
    sys.exit(1)
tail = target[len(prefix):]
num, _, sub = tail.partition("/")
if method == "GET" and sub == "":
    issue = (world.get("issues") or {}).get(num)
    if issue is None:
        sys.stderr.write("gh: Not Found (HTTP 404)\n")
        sys.exit(1)
    print(json.dumps({"number": int(num), "state": issue["state"], "body": issue.get("body", ""),
                      "labels": [{"name": l} for l in issue.get("labels", [])],
                      "sub_issues_summary": issue.get("subs", {"total": 0})}))
elif method == "GET" and sub.startswith("comments?"):
    from urllib.parse import parse_qs
    q = parse_qs(sub.split("?", 1)[1])
    page, per = int(q["page"][0]), int(q["per_page"][0])
    allc = (world.get("comments") or {}).get(num, [])
    print(json.dumps(allc[(page - 1) * per:page * per]))
elif method == "POST" and sub == "comments":
    body = json.loads(stdin)["body"]
    world.setdefault("comments", {}).setdefault(num, []).append(
        {"author_association": world.get("assoc", "OWNER"), "body": body,
         "user": {"login": world.get("me", "orc-bot")}})
    save()
    print(json.dumps({"id": 1, "body": body}))
elif method == "PATCH" and sub == "":
    data = json.loads(stdin)
    world["issues"][num]["state"] = data["state"]
    world["issues"][num]["state_reason"] = data.get("state_reason")
    save()
    print(json.dumps({"number": int(num), "state": data["state"]}))
else:
    sys.exit(1)
'''

# The stand-in project-queue.sh: update-field and add-issue, as the real one
# prints them; a `pq_fail` entry fails the next calls with its text on stderr
# (the real script passes gh's GraphQL error text through).
PQ_FAKE = r'''#!/usr/bin/env python3
import json, os, sys
path = os.environ["FAKE_GH_WORLD"]
world = json.load(open(path))
argv = sys.argv[1:]
with open(os.environ["FAKE_PQ_LOG"], "a") as fh:
    fh.write(json.dumps(argv) + "\n")
fail = world.get("pq_fail")
if fail and fail.get("times", 1) != 0:
    fail["times"] = fail.get("times", 1) - 1
    json.dump(world, open(path, "w"))
    sys.stderr.write(fail["err"] + "\n")
    sys.exit(1)
if argv[0] == "update-field":
    world.setdefault("status", {})[argv[1]] = argv[3]
    json.dump(world, open(path, "w"))
    print(json.dumps({"updated": True, "item_id": argv[1], "field": argv[2], "value": argv[3]}))
elif argv[0] == "add-issue":
    print(json.dumps({"item_id": "PVTI_added" + argv[1], "issue_number": int(argv[1])}))
else:
    sys.exit(2)
'''

PH_FAKE = r'''#!/usr/bin/env python3
import json, os, sys
world = json.load(open(os.environ["FAKE_GH_WORLD"]))
argv = sys.argv[1:]
with open(os.environ["FAKE_PH_LOG"], "a") as fh:
    fh.write(json.dumps(argv) + "\n")
if argv[0] == "lease-status":
    print((world.get("leases") or {}).get(argv[1], "FREE:" + argv[1]))
else:
    sys.exit(2)
'''

RUN = "epic-7-20261207T101500Z-a1b2c3"
OWNER = [("PREPARE", "gates_ok", "OWNER")]
REPORT = OWNER + [("OWNER", "report", "REPORT")]
FAILED = OWNER + [("OWNER", "failed", "FAILED", "owner_error")]
BLOCK_TEXT = ("Epic audit of owner run %s: INCOMPLETE. No new owner run starts until "
              "the founder decides." % RUN)


GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "GIT_AUTHOR_DATE": "2026-12-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-12-01T00:00:00Z"}


def make_repo(work, origin, home):
    """A git repo with an `origin/main`, as the cfgms checkout is to audit-close."""
    env = dict(os.environ, HOME=str(home), **GIT_ENV)
    for cmd in (["init", "-q", "--bare", "-b", "main", str(origin)],):
        subprocess.run(["git"] + cmd, check=True, capture_output=True, env=env)
    work.mkdir()
    for cmd in (["init", "-q", "-b", "main"], ["remote", "add", "origin", str(origin)]):
        subprocess.run(["git", "-C", str(work)] + cmd, check=True, capture_output=True, env=env)
    (work / "a.md").write_text("one\n")
    for cmd in (["add", "a.md"], ["commit", "-q", "-m", "c"], ["push", "-q", "origin", "main"],
                ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", "-C", str(work)] + cmd, check=True, capture_output=True, env=env)
    return subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True,
                          text=True, env=env).stdout.strip()


def marker(verdict, run=RUN, base=None):
    if base is None and verdict == "COMPLETE":
        base = FXHEAD
    return "<!-- cfgms-owner-epic-audit run=%s verdict=%s%s mode=full -->" % (
        run, verdict, " base=" + base if base else "")


def write_run(base, run_id, epic, transitions, done=True, age=10000):
    """A run dir as the supervisor leaves it, run.json written `age` seconds ago."""
    r = statemod.RunDir(run_id, base=base)
    r.create({"mode": "epic", "epic": epic, "target": "epic-%d" % epic,
              "key": "epic-%d" % epic, "item_id": "PVTI_item%d" % epic})
    for t in transitions:
        frm, event, to = t[:3]
        r.append("transition", frm=frm, event=event, to=to, kind="", reason=t[3] if len(t) > 3 else "")
    if done:
        r.append("terminal_done", state=transitions[-1][2])
    old = time.time() - age
    for f in ("run.json", "state.jsonl"):
        os.utime(r.p(f), (old, old))
    return r


REPAIR_LIST = "### Findings to repair\n- R1: pkg/a.go: names a stale flag\n- R2: docs/b.md: typo\n"
# the ids are fixed by the file and the text (sha256 of file NUL text, 8 hex): they are literals on purpose
ID1, ID2 = "101-09b1ee39", "101-cc6ac59d"       # pkg/a.go "names a stale flag", docs/b.md "typo"
ID_TYPO = "101-934aae84"                          # a.go "a typo in a comment"


def review_comment(extra=None, login="rev", verdict="PASS", at="2026-12-20T00:00:00Z", assoc="NONE"):
    """A comment of the acceptance reviewer on a PR (landing.review_verdict reads it)."""
    return {"author_association": assoc, "created_at": at, "user": {"login": login},
            "body": "<!-- cfgms-acceptance-review -->\n## Acceptance Review \u2014 %s\n\n%s" % (
                verdict, REPAIR_LIST if extra is None else extra)}

BASE = "0123456789abcdef0123456789abcdef01234567"
BASE2 = "89abcdef0123456789abcdef0123456789abcdef"
FXHEAD = "a5702c3159f5dda09392aa7c7bc42b6db2510d58"  # the fixture commit (fixed dates)


class AuditCloseCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="audit-close-"))
        for d in ("bin", "home", "cache", "runs", "scratch", "tmp"):
            (self.root / d).mkdir()
        for name, text in (("bin/gh", GH_FAKE), ("pq.py", PQ_FAKE), ("ph.py", PH_FAKE)):
            p = self.root / name
            p.write_text(text)
            p.chmod(0o755)
        # po-act.sh runs its helpers with bash, as the real scripts are bash
        for name in ("pq", "ph"):
            sh = self.root / (name + ".sh")
            sh.write_text('#!/bin/bash\nexec python3 "$(dirname "$0")/%s.py" "$@"\n' % name)
            sh.chmod(0o755)
        self.runs = self.root / "runs"
        self.world_path = self.root / "world.json"
        self.gh_log = self.root / "gh.log"
        self.pq_log = self.root / "pq.log"
        self.ph_log = self.root / "ph.log"
        self.cycles = self.root / "cache" / "cycles"
        self.held = self.root / "memory" / "held"
        self.decisions = self.root / "canon" / "decisions"
        self.held.mkdir(parents=True)
        self.decisions.mkdir(parents=True)
        self.own_record = False
        self.fx = self.root / "fx"
        self.head = make_repo(self.fx, self.root / "fx-origin.git", self.root / "home")
        self.assertEqual(self.head, FXHEAD)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def world(self, **over):
        w = {"issues": {"7": {"state": "OPEN"}}, "comments": {"7": []}}
        w.update(over)
        self.world_path.write_text(json.dumps(w))

    def read_world(self):
        return json.loads(self.world_path.read_text())

    def env(self, extra=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CFGMS_", "GH_"))}
        env.update(PATH=os.pathsep.join([str(self.root / "bin"), GUARD, os.environ["PATH"]]),
                   HOME=str(self.root / "home"), PO_CACHE_DIR=str(self.root / "cache"),
                   CFGMS_CYCLE_DIR=str(self.cycles),
                   CFGMS_NO_TSS_REEXEC="1", CFGMS_CONTAINER_RUNTIME="podman",
                   CFGMS_CONTAINER_RUNTIME_FILE="/nonexistent/cfgms-tooling-tests/container-runtime",
                   CFGMS_BASE_BRANCH="develop", CLAUDE_CODE_SESSION_ID="audit-close-test",
                   CFGMS_FSM_RUNS_DIR=str(self.runs),
                   CFGMS_MEMORY_DIR=str(self.root / "memory"), CFGMS_TEST_REPO_ROOT=str(self.fx),
                   CFGMS_CANON_DIR=str(self.root / "canon"),
                   CFGMS_TEST_PROJECT_QUEUE=str(self.root / "pq.sh"),
                   CFGMS_TEST_PIPELINE_HELPER=str(self.root / "ph.sh"),
                   CFGMS_AUDIT_CLOSE_MAX_WAIT_SECS="0",
                   FAKE_GH_WORLD=str(self.world_path), FAKE_GH_LOG=str(self.gh_log),
                   FAKE_PQ_LOG=str(self.pq_log), FAKE_PH_LOG=str(self.ph_log),
                   TMPDIR=str(self.root / "tmp"), PYTHONDONTWRITEBYTECODE="1")
        env.update(extra or {})
        return env

    def po_act(self, *args, expect_rc=0, env_extra=None):
        for log in (self.gh_log, self.pq_log, self.ph_log):
            log.write_text("")
        r = subprocess.run([BASH, PO_ACT] + list(args), capture_output=True, text=True,
                           env=self.env(env_extra), timeout=120)
        self.assertEqual(r.returncode, expect_rc, r.stdout + r.stderr)
        self.lines = r.stdout.splitlines()
        self.gh = [json.loads(l) for l in self.gh_log.read_text().splitlines()]
        self.pq = [json.loads(l) for l in self.pq_log.read_text().splitlines()]
        self.ph = [json.loads(l) for l in self.ph_log.read_text().splitlines()]
        return r

    def audit(self, *args, expect_rc=0, env_extra=None, record=True):
        """audit-close. A COMPLETE gets the full audit-context record of its run
        and its --mode unless a test sets them (record=False: none)."""
        args = list(args)
        if record and "--verdict" in args[:-1] and args[args.index("--verdict") + 1] == "COMPLETE":
            if "--mode" not in args:
                args += ["--mode", "full"]
            if "--base" not in args:
                args += ["--base", FXHEAD]
            run = args[args.index("--expect-run") + 1] if "--expect-run" in args else RUN
            if not self.own_record:
                self.context_record(run, args[args.index("--mode") + 1], base=FXHEAD, own=False)
        return self.po_act("audit-close", *args, expect_rc=expect_rc, env_extra=env_extra)

    def gaps(self, text="The CLI verb `cfg x` is missing.\nThe web page lacks the filter.\n"):
        p = self.root / "scratch" / "audit-7.md"
        p.write_text(text)
        return str(p)

    def comments(self, n="7"):
        return [c["body"] for c in self.read_world()["comments"].get(n, [])]

    def posts(self):
        return [c for c in self.gh if c["argv"][:3] == ["api", "-X", "POST"]]

    def assert_no_graphql_gh(self):
        for c in self.gh:
            self.assertNotEqual(c["argv"][:2], ["api", "graphql"], c)
            self.assertNotEqual(c["argv"][:1], ["issue"], c)

    def held_file(self, name, epic=7, outcome="held", text=None):
        (self.held / name).write_text(text if text is not None else (
            "---\nepic: %d\narea: web\noutcome: %s\nreversible: yes\n---\n\n# Q?\n" % (epic, outcome)))

    def assert_refused_unchanged(self, line):
        self.assertEqual(self.lines, [line])
        self.assertEqual([c for c in self.gh if "-X" in c["argv"]], [])
        self.assertEqual(self.pq, [])
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")
        self.assertEqual(self.comments(), [])

    def repair_world(self, comments=None, **over):
        """Epic 7 with one merged slice PR (101) whose comments are `comments`."""
        w = dict(issues={"7": {"state": "OPEN"}}, search=[101], perms={"rev": "write"},
                 pulls={"101": {"ref": "feature/epic-7-slice-1", "merged_at": "2026-12-20T00:00:00Z"}},
                 comments=comments if isinstance(comments, dict) else
                 {"7": [], "101": comments if comments is not None else [review_comment()]})
        w.update(over)
        self.world(**w)

    def wording(self, *lines):
        p = self.root / "memory" / "areas" / "shared" / "memory" / "wording-points.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# Wording points\n\nFormat: `- [ ] <finding id> | #<epic> | <file>:<line> | <text>`\n\n"
                     "## Open\n" + "".join(ln + "\n" for ln in lines))
        return p

    HARMLESS = REPAIR_LIST + "\nCan hurt: no - a comment\n**Can hurt:** no - a word\n"

    LINE = "Settled held question: held/2026-12-20-7-root-cert.md (moved to #9)"

    REFUSED = ["AUDIT_CLOSE_REFUSED:7:held_open (2026-12-20-7-root-cert.md)"]

    @staticmethod
    def B(line, extra=""):
        return "## Scope\n\n%s\n%s" % (line or "nothing yet", extra)

    def body_world(self, line, author="cfg-reeve", edits=None, total=None, rest_body=None,
                   null_diff=False, current=None):
        """Epic 7 whose body history is `edits`, oldest first: (login, body)."""
        def actor(login):
            # GraphQL: Reeve's App is the Bot `cfg-reeve` (REST cfg-reeve[bot])
            return {"__typename": "Bot" if login == "cfg-reeve" else "User", "login": login}
        if edits is None:
            edits = [("cfg-reeve", self.B(line))]
        body = current or (edits[-1][1] if edits else self.B(line))
        nodes = [{"editor": actor(e), "diff": None if null_diff else d} for e, d in reversed(edits)]
        self.world(issues={"7": {"state": "OPEN", "body": body if rest_body is None else rest_body}},
                   gql_issue={"body": body, "author": actor(author),
                              "userContentEdits": {
                                  "totalCount": len(nodes) if total is None else total,
                                  "nodes": nodes}})

    def assert_body_refused(self, *args, **kw):
        self.body_world(*args, **kw)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, self.REFUSED)
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")
        self.assertEqual(self.comments(), [])

    def assert_body_settles(self, *args, **kw):
        self.body_world(*args, **kw)
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def body_case(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.held_file("2026-12-20-7-root-cert.md")

    def gaps_bytes(self, data):
        p = self.root / "scratch" / "audit-7.md"
        p.write_bytes(data)
        return str(p)

    def refused_gaps(self, path, reason):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", path, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:%s" % reason])
        self.assertEqual((self.gh, self.pq), ([], []))
        shutil.rmtree(self.runs)
        self.runs.mkdir()

    def secret_check(self, text):
        r = subprocess.run(["bash", os.path.join(SCRIPT_DIR, "..", "pipeline-helper.sh"), "secret-check"],
                           input=text, capture_output=True, text=True, env=self.env(), timeout=60)
        return r.returncode, r.stdout.strip()

    def context_record(self, run, mode, base=None, age=0, own=True, repair=None):
        self.own_record = self.own_record or own
        d = self.root / "cache" / "audit-context"
        d.mkdir(parents=True, exist_ok=True)
        rec = {"run": run, "mode": mode, "since": BASE, "base": base, "at": time.time() - age}
        if repair is not None:
            rec["repair"] = repair
        (d / "epic-7.json").write_text(json.dumps(rec))

    def hint(self):
        return self.root / "cache" / "audit-context" / "epic-7-full.json"

    def fx_commit(self, path, text, push=True):
        env = dict(os.environ, HOME=str(self.root / "home"), **GIT_ENV)
        f = self.fx / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        steps = [["add", path], ["commit", "-q", "-m", path]]
        if push:
            steps += [["push", "-q", "origin", "main"], ["update-ref", "refs/remotes/origin/main", "HEAD"]]
        for cmd in steps:
            subprocess.run(["git", "-C", str(self.fx)] + cmd, check=True, capture_output=True, env=env)
        return subprocess.run(["git", "-C", str(self.fx), "rev-parse", "HEAD"], capture_output=True,
                              text=True, env=env).stdout.strip()

    def refused_complete(self, why, *args):
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", *args, expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:" + why])
        self.assertEqual((self.posts(), self.pq), ([], []))
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")

    SCOPE_BODY = "## Goal\nx\n\n## Files In Scope\n- `features/y/` -- the code\n\n## Out\n"

    def reaudit(self, comments, record_base, verdict, *extra, mode="full", expect_rc=0):
        shutil.rmtree(self.runs / RUN, ignore_errors=True)
        write_run(self.runs, RUN, 7, REPORT)
        self.context_record(RUN, mode, base=record_base)
        self.world(comments={"7": comments})
        base = ["--base", record_base] if record_base and verdict == "COMPLETE" else []
        return self.audit("7", "--verdict", verdict, *extra, "--mode", mode, *base, expect_rc=expect_rc, record=False)

    def old(self, verdict, base, extra=""):
        return {"author_association": "OWNER", "user": {"login": "orc-bot"},
                "body": "<!-- cfgms-owner-epic-audit run=%s verdict=%s%s mode=full -->\ngap" % (
                    RUN, verdict, " base=" + base if base else "") + extra}

    def closeout(self, text):
        p = self.root / "scratch" / "closeout-7.md"
        p.write_text(text)
        return str(p)

    MANUAL = "manual-20261221T1030"
