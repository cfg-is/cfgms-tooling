#!/usr/bin/env python3
"""
Tests: po-act.sh audit-close (cfgms-tooling issue #150).

One helper closes out the epic audit of an owner run:
  po-act.sh audit-close <N> --verdict COMPLETE|INCOMPLETE [--gaps-file <path>]

It finds the epic's last owner run on this host itself (the run the audit
covers): it refuses when a run of the epic is not ended or an `epic-<N>`
lease is held, and when the last run did not end in REPORT. COMPLETE closes
the epic when it is open, sets the item to Done and posts the marker.
INCOMPLETE sets the item to Blocked, posts the block comment that names the
run and posts the marker with the gap lines of --gaps-file. The marker is
posted last, so a marker on the epic means every step before it is done.
Comments go through REST only (no GraphQL, so a spent GraphQL limit does not
stop them); a rate-limited step waits for the reset when it is near and runs
once more, else it stops with AUDIT_CLOSE_FAILED:<N>:<step>:rate_limited
(exit 75). A second call for the same run and verdict posts nothing new.

The real po-act.sh runs. `gh` is a stand-in on PATH that answers from a JSON
world file, writes new comments and issue states back into it, and logs every
call. project-queue.sh and pipeline-helper.sh are stand-ins
(CFGMS_TEST_PROJECT_QUEUE, CFGMS_TEST_PIPELINE_HELPER) that answer from the
same world. The run dirs are real (fsm/state.py RunDir) in a temp dir, read
by the real run index. No container runtime is reached (runtime-guard first
on PATH), and nothing reaches GitHub.

Run: python3 scripts/tests/test-audit-close.py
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

import repair_findings  # noqa: E402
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


class AuditClose(unittest.TestCase):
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

    # --- COMPLETE -----------------------------------------------------------

    def test_complete_on_a_closed_epic(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_SET:7:Done",
            "AUDIT_EPIC_ALREADY_CLOSED:7",
            "AUDIT_BASE:7:%s" % FXHEAD,
            "AUDIT_MARKER_POSTED:7:COMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN,
        ])
        self.assertEqual(self.comments(), [marker("COMPLETE")])
        self.assertEqual(self.read_world()["status"], {"PVTI_item7": "Done"})
        self.assertEqual(self.pq, [["update-field", "PVTI_item7", "status", "Done"]])
        self.assertEqual(self.ph, [["lease-status", "epic-7"]])
        self.assert_no_graphql_gh()

    def test_complete_closes_an_open_epic_first(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[:2], ["AUDIT_STATUS_SET:7:Done", "AUDIT_EPIC_CLOSED:7"])
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        issue = self.read_world()["issues"]["7"]
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "completed"))
        self.assertEqual(self.comments(), [marker("COMPLETE")])

    def test_the_last_run_is_the_one_audited(self):
        write_run(self.runs, "epic-7-20261201T000000Z-000001", 7, FAILED, age=50000)
        write_run(self.runs, RUN, 7, REPORT, age=10000)
        write_run(self.runs, "epic-8-20261208T000000Z-000002", 8, REPORT, age=100)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.comments(), [marker("COMPLETE")])

    # --- held questions (canon 2026-12-09-an-epic-closes-only-when-each-held-question-is-settled)

    def held_file(self, name, epic=7, outcome="held", text=None):
        (self.held / name).write_text(text if text is not None else (
            "---\nepic: %d\narea: web\noutcome: %s\nreversible: yes\n---\n\n# Q?\n" % (epic, outcome)))

    def assert_refused_unchanged(self, line):
        self.assertEqual(self.lines, [line])
        self.assertEqual([c for c in self.gh if "-X" in c["argv"]], [])
        self.assertEqual(self.pq, [])
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")
        self.assertEqual(self.comments(), [])

    # --- findings to repair: a PASS review's open items stop a COMPLETE ----------------

    def repair_world(self, comments=None, **over):
        """Epic 7 with one merged slice PR (101) whose comments are `comments`."""
        w = dict(issues={"7": {"state": "OPEN"}}, search=[101], perms={"rev": "write"},
                 pulls={"101": {"ref": "feature/epic-7-slice-1", "merged_at": "2026-12-20T00:00:00Z"}},
                 comments=comments if isinstance(comments, dict) else
                 {"7": [], "101": comments if comments is not None else [review_comment()]})
        w.update(over)
        self.world(**w)

    def test_complete_refuses_an_open_repair_finding(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.repair_world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (%s, %s)" % (ID1, ID2)])
        self.assertEqual([c for c in self.gh if "-X" in c["argv"]], [])
        self.assertEqual(self.pq, [])
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")

    def test_complete_needs_every_repair_id_named_as_repaired(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.repair_world()
        self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (%s)" % ID2])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", "%s,%s,999-0123abcd" % (ID1, ID2))
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    def test_an_edit_of_an_earlier_review_between_audit_and_close_moves_no_id(self):
        write_run(self.runs, RUN, 7, REPORT)
        first = "### Findings to repair\n- R1: a.go: first\n"
        last = "### Findings to repair\n- R1: z.go: last\n"
        id_first = "101-b0c9eaf2"       # a.go "first"
        id_last = "101-387b55b0"        # z.go "last"
        self.repair_world(comments=[review_comment(first), review_comment(last)])
        self.context_record(RUN, "full", base=FXHEAD, repair=[id_first, id_last])
        # the audit repaired z.go only; then the first review is edited to a new text
        edited = "### Findings to repair\n- R1: b.go: another\n"
        id_edit = "101-c3d11486"        # b.go "another"
        self.repair_world(comments=[review_comment(edited), review_comment(last)])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", id_last, expect_rc=3)
        left = self.lines[0]
        self.assertIn(id_first, left)             # the recorded item stays open
        self.assertIn(id_edit, left)              # the new text is a new item
        self.assertNotIn(id_last, left)           # the repaired one is not touched by the edit

    def test_a_repair_finding_in_the_record_stays_open_when_the_comment_is_gone(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.repair_world(comments=[])
        self.context_record(RUN, "full", base=FXHEAD, repair=["101-0000abcd"])
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (101-0000abcd)"])

    def test_complete_refuses_when_the_repair_findings_are_unknown(self):
        write_run(self.runs, RUN, 7, REPORT)
        for over, why in (
                ({"fail": [{"match": "search/issues", "err": "gh: boom (HTTP 500)", "times": 9}]},
                 "search_failed"),
                ({"fail": [{"match": "collaborators", "err": "gh: boom (HTTP 500)", "times": 9}]},
                 "permission_unreadable:101"),
                ({"comments": {"7": [], "101": [review_comment("### Findings to repair\nR1 no dash\n")]}},
                 "unparsable:101"),
                ({"comments": {"7": [], "101": [review_comment("### Findings to repair\n")]}},
                 "unparsable:101")):
            self.repair_world(**over)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_unknown (%s)" % why])

    def test_an_unreadable_list_has_a_way_out_for_orc(self):
        # "unknown" is no fix run: orc posts the corrected list as a comment of the identity that
        # audit-close posts as (it has write access), and the epic can close again
        write_run(self.runs, RUN, 7, REPORT)
        broken = review_comment("Can hurt: no - a typo in a comment\n")
        perms = {"rev": "write", "orc-bot": "admin"}
        self.repair_world(comments=[broken], perms=perms)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_unknown (unparsable:101)"])
        fixed = review_comment("### Findings to repair\n- R1: a.go: a typo in a comment\n", login="orc-bot")
        self.repair_world(comments=[broken, fixed], perms=perms)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (%s)" % ID_TYPO])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", ID_TYPO)
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    def test_no_heading_and_no_trust_and_no_slice_mean_no_repair_finding(self):
        write_run(self.runs, RUN, 7, REPORT)
        for over in ({"comments": {"7": [], "101": [review_comment(""), review_comment("", login="mallory")]}},
                     {"comments": {"7": [], "101": [review_comment("", verdict="FAIL")]}},
                     {"pulls": {}},                      # 404: not a merged slice PR
                     {"pulls": {"101": {"ref": "feature/epic-70-slice-1", "merged_at": "2026-12-20T00:00:00Z"}}},
                     {"pulls": {"101": {"ref": "feature/epic-7-slice-1", "merged_at": None}}}):
            self.repair_world(**over)
            self.audit("7", "--verdict", "COMPLETE")
            self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    def test_repaired_is_for_a_complete_and_checked(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--repaired", ID_TYPO,
                   expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:incomplete_takes_no_repaired"])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", "101-x", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:usage"])

    def wording(self, *lines):
        p = self.root / "memory" / "areas" / "shared" / "memory" / "wording-points.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# Wording points\n\nFormat: `- [ ] <finding id> | #<epic> | <file>:<line> | <text>`\n\n"
                     "## Open\n" + "".join(ln + "\n" for ln in lines))
        return p

    HARMLESS = REPAIR_LIST + "\nCan hurt: no - a comment\n**Can hurt:** no - a word\n"

    def test_a_listed_wording_point_closes_and_is_named_as_not_repaired(self):
        write_run(self.runs, RUN, 7, REPORT)
        for box in " x":
            self.repair_world(comments=[review_comment(self.HARMLESS)])
            self.wording("- [%s] 101-R2 (%s) | #7 | docs/b.md:12 (`x`) | say y" % (box, ID2))
            self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, "--listed", ID2,
                       "--closeout-file", self.closeout("All met.\n"))
            self.assertIn("AUDIT_LISTED:7:%s" % ID2, self.lines)
            self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)
            self.assertEqual(self.comments()[0], "All met.\n\nOn the shared wording list, not repaired yet: "
                             "%s. One later change repairs the whole list.\n" % ID2)
        # with no closeout file the line is a comment of its own
        self.repair_world(comments=[review_comment(self.HARMLESS)])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, "--listed", ID2)
        self.assertTrue(self.comments()[0].startswith("On the shared wording list, not repaired yet: " + ID2))

    def test_a_listed_id_needs_its_own_line_of_the_list(self):
        write_run(self.runs, RUN, 7, REPORT)
        good = "- [ ] %s | #7 | docs/b.md:12 | say y" % ID2
        for line in ("- [ ] 101-R2 | #7 | docs/b.md:12 | say y",               # not the gate's id
                     good.replace("#7", "#70"), good.replace("#7", "#8"),       # another epic
                     good.replace("docs/b.md", "docs/bb.md"),                   # another file
                     good.replace("docs/b.md", "x/docs/b.md"),
                     good.replace("docs/b.md", "docs/b.md.txt"),
                     good.replace(ID2, "9" + ID2), good.replace(ID2, ID2 + "0"),
                     "- [ ] 5-R1 | #7 | docs/b.md:1 | see %s" % ID2,            # named in the text only
                     good[2:], "```\n%s\n```" % good, "<!--\n%s\n-->" % good, ""):
            self.repair_world(comments=[review_comment(self.HARMLESS)])
            self.wording(line)
            self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, "--listed", ID2, expect_rc=3)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_not_on_list (%s)" % ID2], line)
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")

    def test_a_listed_id_needs_a_review_that_says_it_cannot_hurt(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.wording("- [ ] %s | #7 | docs/b.md | say y" % ID2)
        no = "\nCan hurt: no - x\n"
        for reviews in ([REPAIR_LIST],                                          # not said
                        [REPAIR_LIST + no],                                     # said for one of two
                        [REPAIR_LIST + no + "Can hurt: yes - y\n"],
                        [REPAIR_LIST + "\nCan hurt: no - a (Can hurt: no)\nCan hurt: unclear - b\n"],
                        [REPAIR_LIST + "\nCan hurt: no - a (Can hurt: no)\n"],
                        [REPAIR_LIST + no + no + "Can hurt: unclear - b\n"],
                        [REPAIR_LIST + no + "Can hurt: no longer - b\n"],
                        [REPAIR_LIST + no + "Can hurt: no (maybe yes)\n"],
                        [REPAIR_LIST + no + "Can hurt: no-one knows\n"],
                        [REPAIR_LIST + no + "Can hurt no - b\n"],
                        [REPAIR_LIST + no + "```\nCan hurt: no - quoted\n```\n"],
                        [self.HARMLESS, REPAIR_LIST], [REPAIR_LIST, self.HARMLESS]):
            self.repair_world(comments=[review_comment(r) for r in reviews])
            self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, "--listed", ID2, expect_rc=3)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_can_hurt (%s)" % ID2], reviews)

    def test_the_forms_of_a_plain_no(self):
        for line in ("Can hurt: no - x", "Can hurt: no", "**Can hurt:** no \u2014 x", "**Can hurt: no** - x",
                     "Can hurt: no.", "| 1 | low | a.go | typo. Can hurt: no - x |", "Can hurt: `no` - x\r",
                     "Finding 1: Can hurt: no -- x"):
            self.assertTrue(repair_findings.says_harmless("text that can hurt nobody\n" + line, 1), line)
        for line in ("Can hurt: unclear", "Can hurt: none", "Can hurt: not clear", "Can hurt: no longer",
                     "Can hurt: no idea", "Can hurt: ?", "Can hurt:",
                     "Can hurt: no, unless the key is empty", "Can hurt: no. But a user may lose data.",
                     "Can hurt: no; unclear for API keys", "Can hurt: no - or maybe yes", "Can hurt: no--maybe",
                     "Can hurt: no - unless the key is empty", "Can hurt: no - but not sure"):
            self.assertFalse(repair_findings.says_harmless(line, 1), line)
        for line in ("Can hurt - unclear", "Can hurt? unclear", "Can hurt\uff1a unclear", "Can\u00a0hurt: unclear",
                     "Can hurt unclear"):          # seen as a statement, so no other line can stand for it
            self.assertFalse(repair_findings.says_harmless("Can hurt: no\nCan hurt: no\n" + line, 2), line)

    def test_listed_covers_only_the_ids_it_names_and_only_real_findings(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.wording("- [ ] %s | #7 | docs/b.md | say y" % ID2, "- [ ] 101-0000abcd | #7 | docs/b.md | z")
        self.repair_world(comments=[review_comment(self.HARMLESS)])
        self.audit("7", "--verdict", "COMPLETE", "--listed", ID2, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (%s)" % ID1])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (%s)" % ID2])
        # an id of the record that no review holds now: nothing says that it cannot hurt
        self.context_record(RUN, "full", base=FXHEAD, repair=["101-0000abcd"])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", "%s,%s" % (ID1, ID2), "--listed", "101-0000abcd",
                   expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_unknown_id (101-0000abcd)"])

    def test_a_wording_list_that_cannot_be_read_lists_nothing(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.repair_world(comments=[review_comment(self.HARMLESS)])
        args = ("7", "--verdict", "COMPLETE", "--repaired", ID1, "--listed", ID2)
        self.audit(*args, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_unreadable (no_list)"])
        p = self.wording("- [ ] %s | #7 | docs/b.md | say y" % ID2)
        real = p.with_name("real.md")
        p.rename(real)
        p.symlink_to(real)
        self.audit(*args, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_unreadable (unreadable)"])
        p.unlink()
        p.write_bytes(real.read_bytes() + b"x" * (512 * 1024))
        self.audit(*args, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_unreadable (too_large)"])

    def test_listed_is_for_a_complete_and_checked(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        for args, line in (
                (("INCOMPLETE", "--gaps-file", self.gaps(), "--listed", ID2), "7:incomplete_takes_no_listed"),
                (("COMPLETE", "--listed", "101-R2"), "usage"),
                (("COMPLETE", "--repaired", ID2, "--listed", ID2), "7:listed_and_repaired")):
            self.audit("7", "--verdict", *args, expect_rc=2)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:" + line])

    def test_complete_refuses_an_open_held_question(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-20-7-root-cert.md")
        self.held_file("2026-12-20-7-other.md")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged(
            "AUDIT_CLOSE_REFUSED:7:held_open (2026-12-20-7-other.md, 2026-12-20-7-root-cert.md)")

    def test_complete_closes_when_canon_names_the_held_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-20-7-root-cert.md")
        (self.decisions / "2026-12-21-root-cert.md").write_text(
            "---\nsource: Settles held question cfgms-memory held/2026-12-20-7-root-cert.md.\n---\n")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed")

    def test_a_decision_naming_a_longer_file_does_not_settle(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-20-7-root-cert.md")
        for d, text in (("d.md", "held/x-2026-12-20-7-root-cert.md\n"),
                        ("e.md", "held/2026-12-20-7-root-cert.md.orig\n"),
                        ("f.md", "held/2026-12-20-7-root-cert.md-old\nheld/2026-12-20-7-root-cert.md~\n"),
                        ("g.md.orig", "held/2026-12-20-7-root-cert.md\n"),
                        ("h.md~", "held/2026-12-20-7-root-cert.md\n"),
                        ("i.txt", "held/2026-12-20-7-root-cert.md\n")):
            (self.decisions / d).write_text(text)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_open (2026-12-20-7-root-cert.md)")

    def test_held_of_another_epic_and_settled_outcomes_are_ignored(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-20-8-other-epic.md", epic=8)
        self.held_file("2026-12-20-77-other-epic.md", epic=77)
        self.held_file("2026-12-20-7-decided.md", outcome="decided")
        self.held_file("2026-12-20-7-sent-back.md", outcome="sent-back")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_lenient_front_matter_is_read(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("a.md", text="﻿---\nepic: 7 # the epic\noutcome: Held\n---\n")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_open (a.md)")

    def test_any_unparsable_held_file_refuses(self):
        write_run(self.runs, RUN, 7, REPORT)
        cases = {
            "no-front-matter.md": "no front matter\n",
            "list-epic.md": "---\nepic: [7]\noutcome: held\n---\n",
            "odd-outcome.md": "---\nepic: 7\noutcome: maybe\n---\n",
            "no-outcome.md": "---\nepic: 7\n---\n",
            "unclosed.md": "---\nepic: 9\noutcome: held\n",
        }
        for name, text in sorted(cases.items()):
            self.world()
            self.held_file(name, text=text)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
            self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (%s)" % name)
            (self.held / name).unlink()
        self.world()
        (self.held / "binary.md").write_bytes(b"---\nepic: 9\narea: \xff\xfe\noutcome: held\n---\n")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (binary.md)")
        (self.held / "binary.md").unlink()
        self.held_file("target.txt", epic=9)
        (self.held / "link.md").symlink_to(self.held / "target.txt")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (link.md)")
        (self.held / "link.md").unlink()
        (self.held / "dir.md").mkdir()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (dir.md)")

    def test_an_owner_fact_note_follows_the_question_it_names(self):
        write_run(self.runs, RUN, 7, REPORT)
        q = "2026-12-20-7-root-cert.md"
        note = "2026-12-20-7-root-facts-owner-facts.md"
        for text in ("---\nepic: 7\nauthor: owner/7\nrelates-to: %s (facts)\n---\n" % q,
                     "---\nauthor: owner/7\nexpires: when %s is settled\n---\n" % q):
            self.world()
            self.held_file(note, text=text)
            self.held_file(q)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
            self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_open (%s)" % q)
            self.held_file(q, outcome="decided")
            self.audit("7", "--verdict", "COMPLETE")
            self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_a_fact_note_without_a_readable_question_refuses(self):
        write_run(self.runs, RUN, 7, REPORT)
        q, other = "2026-12-20-7-root-cert.md", "2026-12-20-8-x.md"
        note = "2026-12-20-7-root-cert-owner-facts.md"
        head = "---\nepic: 7\nrelates-to: %s\n---\n"
        for name, text, qtext in (
                (note, head % q, None),  # no question file
                (note, head % q, "---\nepic: 7\n---\n"),  # the question has no outcome
                (note, head % other, ""),  # a question of another epic
                (note, head % note, ""),  # itself
                (note, "---\nepic: 7\n---\n%s\n" % q, ""),  # named below the front matter only
                (note, "---\nepic: 7\noutcome: maybe\nrelates-to: %s\n---\n" % q, ""),
                (note, "---\nepic: 8\nrelates-to: %s\n---\n" % q, ""),
                (note, "relates-to: %s\n" % q, ""),  # no front matter
                ("2026-12-20-7-root-cert-notes.md", head % q, "")):
            self.world()
            for p in self.held.iterdir():
                p.unlink()
            self.held_file(other, epic=8)
            if qtext is not None:
                self.held_file(q, outcome="decided", text=qtext or None)
            self.held_file(name, text=text)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
            self.assertEqual(len(self.lines), 1, text)
            self.assertTrue(self.lines[0].startswith("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable ("),
                            (text, self.lines))

    def test_a_missing_memory_or_canon_dir_refuses(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3,
                   env_extra={"CFGMS_MEMORY_DIR": str(self.root / "no-memory")})
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:no_memory_dir")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3,
                   env_extra={"CFGMS_CANON_DIR": str(self.root / "no-canon")})
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:no_canon_dir")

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

    def test_a_body_line_reeve_added_settles(self):
        self.body_case()
        L, B = self.LINE, self.B
        self.assert_body_settles(L)
        # a non-Reeve author and later non-Reeve edits are fine: the line is judged
        self.assert_body_settles(L, author="jrdnr", edits=[
            ("jrdnr", B(None)), ("cfg-reeve", B(L)), ("jrdnr", B(L, "more\n"))])

    def test_a_body_line_with_no_edits_settles_only_when_reeve_wrote_the_body(self):
        self.body_case()
        self.assert_body_settles(self.LINE, edits=[])
        self.assert_body_refused(self.LINE, author="jrdnr", edits=[])

    def test_a_line_that_a_non_reeve_added_does_not_settle(self):
        self.body_case()
        L, B = self.LINE, self.B
        # first appears in a non-Reeve edit, even if Reeve edits after it
        self.assert_body_refused(L, edits=[("cfg-reeve", B(None)), ("jrdnr", B(L)),
                                           ("cfg-reeve", B(L, "y\n"))])
        self.assert_body_refused(L, edits=[("jrdnr", B(L)), ("cfg-reeve", B(L, "y\n"))])
        # the poster login too: an owner may hold its token
        self.assert_body_refused(L, author="orc-bot", edits=[("orc-bot", B(L))])
        # a User that only shares Reeve's login is not Reeve's App
        self.body_world(L)
        w = self.read_world()
        w["gql_issue"]["userContentEdits"]["nodes"][0]["editor"] = {"__typename": "User",
                                                                    "login": "cfg-reeve"}
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, self.REFUSED)

    def test_the_oldest_edit_counts_only_when_reeve_wrote_the_original(self):
        self.body_case()
        # the original body of a non-Reeve author is not readable: it may hold the line
        self.assert_body_refused(self.LINE, author="jrdnr", edits=[("cfg-reeve", self.B(self.LINE))])

    def test_a_line_changed_or_removed_later_does_not_settle(self):
        self.body_case()
        L, B = self.LINE, self.B
        # the changed line is a new line that a non-Reeve wrote
        self.assert_body_refused(L, edits=[("cfg-reeve", B(None)), ("cfg-reeve", B(L)),
                                           ("jrdnr", B(L + " (not really)"))])
        # removed and put back by someone else
        self.assert_body_refused(L, edits=[("cfg-reeve", B(None)), ("cfg-reeve", B(L)),
                                           ("jrdnr", B(None)), ("jrdnr", B(L))])

    def test_a_body_line_naming_another_file_does_not_settle(self):
        self.body_case()
        self.assert_body_refused("Settled held question: held/2026-12-20-7-other.md")
        self.assert_body_refused("Settled held question: held/2026-12-20-7-root-cert.md.orig")

    def test_the_line_must_start_with_the_prefix(self):
        self.body_case()
        self.assert_body_refused("Not yet. " + self.LINE)
        self.assert_body_refused("- " + self.LINE)

    def test_the_rest_body_must_equal_the_graphql_body(self):
        self.body_case()
        self.assert_body_refused(self.LINE, rest_body="(line removed since)")

    def test_an_incomplete_or_unreadable_edit_history_does_not_settle(self):
        self.body_case()
        self.assert_body_refused(self.LINE, total=101)
        self.assert_body_refused(self.LINE, null_diff=True)
        # the newest edit is not the current body
        self.assert_body_refused(self.LINE, edits=[("cfg-reeve", self.B(self.LINE))],
                                 current=self.B(self.LINE, "x\n"))
        # the edit history cannot be read: not settled
        self.world(issues={"7": {"state": "OPEN", "body": self.LINE + "\n"}})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, self.REFUSED)

    def test_a_bad_held_file_is_unknown_only_for_the_epic_it_names(self):
        cases = (  # name, text, unknown for epic 7?
            ("2026-12-10-9-no-outcome.md", "---\nepic: 9\n---\n", False),
            ("2026-12-10-9-odd.md", "---\nepic: 9\noutcome: maybe\n---\n", False),
            ("2026-12-10-7-no-front-matter.md", "text only\n", True),
            ("x.md", "---\nepic: 7\n---\n", True),
            ("2026-12-10-8-name-only.md", "---\nepic: [7]\noutcome: held\n---\n", False),
            ("2026-12-10-9-clash.md", "---\nepic: 7\noutcome: held\n---\n", True),
            ("2026-12-10-7-clash.md", "---\nepic: 9\noutcome: held\n---\n", True),
            ("no-epic-anywhere.md", "no front matter\n", True),
        )
        write_run(self.runs, RUN, 7, REPORT)
        for name, text, unknown in cases:
            self.world()
            self.held_file(name, text=text)
            if unknown:
                self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
                self.assert_refused_unchanged(
                    "AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (%s)" % name)
            else:
                self.audit("7", "--verdict", "COMPLETE")
                self.assertEqual(self.lines[-1],
                                 "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN, name)
            (self.held / name).unlink()

    def test_incomplete_is_not_held_back(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-20-7-root-cert.md")
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)

    def test_complete_takes_no_gaps_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--gaps-file", self.gaps(), expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_takes_no_gaps_file"])
        self.assertEqual(self.gh, [])

    # --- INCOMPLETE ---------------------------------------------------------

    def test_incomplete_with_a_gaps_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_SET:7:Blocked",
            "AUDIT_BLOCK_POSTED:7",
            "AUDIT_MARKER_POSTED:7:INCOMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN,
        ])
        block, mark = self.comments()
        self.assertTrue(block.startswith("## Pipeline blocked — "), block)
        self.assertIn(BLOCK_TEXT, block)
        self.assertTrue(block.rstrip().endswith("_Escalated to founder by PO cycle._"), block)
        self.assertEqual(mark, marker("INCOMPLETE") + "\n"
                         "The CLI verb `cfg x` is missing.\nThe web page lacks the filter.\n")
        self.assertEqual(self.read_world()["status"], {"PVTI_item7": "Blocked"})
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")
        self.assert_no_graphql_gh()

    def test_incomplete_refuses_a_missing_gaps_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file",
                   str(self.root / "scratch" / "nope.md"), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:gaps_file_missing"])
        self.assertEqual((self.gh, self.pq), ([], []))

    def test_incomplete_refuses_no_gaps_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:incomplete_needs_gaps_file"])
        self.assertEqual(self.gh, [])

    def test_incomplete_refuses_an_empty_gaps_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(" \n\n\t\n"), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:gaps_file_empty"])
        self.assertEqual(self.gh, [])

    def test_incomplete_refuses_a_marker_in_the_gaps(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file",
                   self.gaps("gap\n" + marker("COMPLETE", "epic-7-x") + "\n"), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:gaps_file_has_marker"])
        self.assertEqual(self.gh, [])

    def test_incomplete_refuses_a_closed_epic(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:epic_closed"])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.pq, [])

    # --- the run ------------------------------------------------------------

    def test_refuses_a_live_run(self):
        write_run(self.runs, "epic-7-20261201T000000Z-000001", 7, REPORT, age=50000)
        write_run(self.runs, RUN, 7, OWNER, done=False, age=5)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:run_live:%s:starting" % RUN])
        self.assertEqual((self.gh, self.pq), ([], []))

    def test_refuses_a_crashed_run(self):
        write_run(self.runs, RUN, 7, OWNER, done=False, age=10000)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:run_live:%s:crashed" % RUN])

    def test_refuses_a_held_lease(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(leases={"epic-7": "HELD:epic-7:host-b:exp=99999999999:expired=false"})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:run_live:lease:host-b"])
        self.assertEqual((self.gh, self.pq), ([], []))

    def test_an_expired_lease_does_not_hold(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}},
                   leases={"epic-7": "HELD:epic-7:host-b:exp=1:expired=true"})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_refuses_when_no_run_ended(self):
        self.world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:no_ended_run"])
        self.assertEqual(self.gh, [])

    def test_refuses_when_the_last_run_did_not_report(self):
        write_run(self.runs, "epic-7-20261201T000000Z-000001", 7, REPORT, age=50000)
        write_run(self.runs, RUN, 7, FAILED, age=10000)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:last_run_not_report:%s:FAILED" % RUN])
        self.assertEqual(self.gh, [])

    # --- a second call ------------------------------------------------------

    def test_a_repeat_call_posts_nothing_new(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        first = self.comments()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.comments(), first)
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.pq, [])
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_KEPT:7:marker_exists",
            "AUDIT_BLOCK_EXISTS:7",
            "AUDIT_MARKER_EXISTS:7:INCOMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN,
        ])

    def test_a_repeat_complete_call_posts_nothing_new(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.comments(), [marker("COMPLETE")])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_KEPT:7:marker_exists",
            "AUDIT_EPIC_ALREADY_CLOSED:7",
            "AUDIT_BASE:7:%s" % FXHEAD,
            "AUDIT_MARKER_EXISTS:7:COMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN,
        ])

    def test_a_marker_with_the_other_verdict_refuses(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(comments={"7": [{"author_association": "OWNER", "body": marker("INCOMPLETE", base=FXHEAD)}]})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:audited_as:INCOMPLETE"])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.pq, [])

    def test_an_untrusted_marker_does_not_count(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}},
                   comments={"7": [{"author_association": "NONE", "body": marker("COMPLETE")},
                                   {"author_association": "NONE", "body": marker("INCOMPLETE")}]})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.posts()), 1)

    def test_a_marker_of_a_longer_run_id_does_not_count(self):
        """The run id compares whole, as the preflight does."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}},
                   comments={"7": [{"author_association": "OWNER", "body": marker("COMPLETE", RUN + "x")}]})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_markers_on_a_second_page_are_read(self):
        write_run(self.runs, RUN, 7, REPORT)
        filler = [{"author_association": "NONE", "body": "c%d" % k} for k in range(100)]
        self.world(issues={"7": {"state": "closed"}},
                   comments={"7": filler + [{"author_association": "MEMBER", "body": marker("COMPLETE")}]})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN)
        self.assertEqual(self.posts(), [])

    # --- rate limits --------------------------------------------------------

    def test_comments_go_through_rest_while_graphql_is_spent(self):
        """GraphQL is spent: the status write (the one GraphQL step) waits for
        the reset, which is due, and runs once more; every comment is REST."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world(pq_fail={"err": GQL_RATE, "times": 1}, reset=int(time.time()) - 5,
                   fail=[{"match": "graphql", "err": GQL_RATE, "times": -1},
                         {"match": "issue comment", "err": GQL_RATE, "times": -1}])
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.comments()), 2)
        self.assertEqual(len(self.pq), 2)
        self.assert_no_graphql_gh()
        self.assertTrue(any(c["argv"][:2] == ["api", "rate_limit"] for c in self.gh))

    def test_a_far_reset_stops_and_a_rerun_finishes(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(pq_fail={"err": GQL_RATE, "times": -1}, reset=int(time.time()) + 3600)
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=75)
        self.assertEqual(self.lines[-1][:len("AUDIT_CLOSE_FAILED:7:status:rate_limited")],
                         "AUDIT_CLOSE_FAILED:7:status:rate_limited")
        self.assertEqual(self.comments(), [])
        w = self.read_world()
        w.pop("pq_fail")
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.comments()), 2)

    def test_a_rate_limited_rest_post_stops_before_the_marker(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(reset=int(time.time()) + 3600,
                   fail=[{"match": "POST", "err": RATE, "times": 1}])
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=75)
        self.assertTrue(self.lines[-1].startswith("AUDIT_CLOSE_FAILED:7:block_comment:rate_limited"),
                        self.lines)
        self.assertEqual(self.comments(), [])
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.comments()), 2)

    def test_another_status_failure_names_the_step(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}},
                   pq_fail={"err": "Could not resolve to a node", "times": -1})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=1)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSE_FAILED:7:status:error")
        self.assertEqual(self.comments(), [])

    def test_a_comment_read_failure_names_the_step(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(fail=[{"match": "comments?", "err": "gh: Server Error (HTTP 502)", "times": -1}])
        self.audit("7", "--verdict", "COMPLETE", expect_rc=1)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_FAILED:7:comments_read:error"])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.pq, [])

    # --- usage and gates ----------------------------------------------------

    def test_usage_errors(self):
        self.world()
        for args, line in (((), "AUDIT_CLOSE_REFUSED:usage"),
                           (("x7", "--verdict", "COMPLETE"), "AUDIT_CLOSE_REFUSED:usage"),
                           (("7",), "AUDIT_CLOSE_REFUSED:7:verdict_required"),
                           (("7", "--verdict", "complete"), "AUDIT_CLOSE_REFUSED:7:verdict_required"),
                           (("7", "--verdict"), "AUDIT_CLOSE_REFUSED:usage"),
                           (("7", "--verdict", "COMPLETE", "--other"), "AUDIT_CLOSE_REFUSED:usage")):
            self.audit(*args, expect_rc=2)
            self.assertEqual(self.lines, [line], args)
            self.assertEqual(self.gh, [])

    def test_refused_in_an_autonomous_session(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3, env_extra={"CFGMS_AUTONOMOUS": "true"})
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:autonomous"])
        self.assertEqual(self.gh, [])

    def test_does_not_reopen_a_closed_cycle(self):
        """orc.md made each po-act.sh call after cycle-end need a second
        cycle-end: a step within 30 minutes reopens the closed cycle.
        audit-close records into an open cycle only, so the audit needs no
        cycle-end of its own."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.po_act("cycle-start", "orc")
        cycle_id = self.lines[0].split(":", 1)[1]
        self.po_act("cycle-end")
        self.audit("7", "--verdict", "COMPLETE")
        manifest = json.loads((self.cycles / (cycle_id + ".json")).read_text())
        self.assertIsNotNone(manifest["end"])
        self.assertFalse(manifest.get("reopened"))
        self.assertEqual([s["subcommand"] for s in manifest["steps"]], [])

    def test_records_a_step_in_an_open_cycle(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.po_act("cycle-start", "orc")
        cycle_id = self.lines[0].split(":", 1)[1]
        self.audit("7", "--verdict", "COMPLETE")
        self.audit("7", "--verdict", "COMPLETE")
        manifest = json.loads((self.cycles / (cycle_id + ".json")).read_text())
        steps = [(s["subcommand"], s["outcome"]) for s in manifest["steps"]]
        self.assertEqual(steps, [("audit-close", "work"), ("audit-close", "no-op")])

    # --- review round 1 (PR #152) ---------------------------------------------

    def test_complete_status_failure_leaves_the_epic_open(self):
        """epics_audit_due lists open epics only: the epic is closed after
        the status write, so a failed write leaves it listed for a rerun."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world(pq_fail={"err": GQL_RATE, "times": -1}, reset=int(time.time()) + 3600)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=75)
        self.assertTrue(self.lines[-1].startswith("AUDIT_CLOSE_FAILED:7:status:rate_limited"), self.lines)
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")
        self.assertEqual(self.comments(), [])
        w = self.read_world()
        w.pop("pq_fail")
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines, ["AUDIT_STATUS_SET:7:Done", "AUDIT_EPIC_CLOSED:7",
                                      "AUDIT_BASE:7:%s" % FXHEAD,
                                      "AUDIT_MARKER_POSTED:7:COMPLETE:run=%s" % RUN,
                                      "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN])
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed")

    def test_a_replay_does_not_write_over_a_later_status(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        w = self.read_world()
        w["status"]["PVTI_item7"] = "Ready"     # the founder decided
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.read_world()["status"], {"PVTI_item7": "Ready"})
        self.assertEqual(self.pq, [])

    def test_the_reset_of_the_spent_limit_counts(self):
        """core is not spent and resets far away; graphql is spent and its
        reset is due: the step waits for graphql only and runs again."""
        write_run(self.runs, RUN, 7, REPORT)
        now = int(time.time())
        self.world(issues={"7": {"state": "closed"}}, pq_fail={"err": GQL_RATE, "times": 1},
                   rate={"core": {"remaining": 4000, "reset": now + 3600},
                         "graphql": {"remaining": 0, "reset": now - 5}})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.pq), 2)

    def test_a_far_reset_of_the_spent_limit_is_reported(self):
        write_run(self.runs, RUN, 7, REPORT)
        now = int(time.time())
        far = now + 1800
        self.world(issues={"7": {"state": "closed"}}, pq_fail={"err": GQL_RATE, "times": -1},
                   rate={"core": {"remaining": 4000, "reset": now + 3500},
                         "graphql": {"remaining": 0, "reset": far}})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=75)
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(far))
        self.assertEqual(self.lines[-1], "AUDIT_CLOSE_FAILED:7:status:rate_limited reset=%s" % when)

    def test_a_secondary_limit_backs_off(self):
        """No limit is spent: a secondary limit. The wait is the retry-after
        of the error, else 60 s; a wait over the maximum stops."""
        write_run(self.runs, RUN, 7, REPORT)
        now = int(time.time())
        rate = {"core": {"remaining": 4000, "reset": now + 3600},
                "graphql": {"remaining": 4000, "reset": now + 3600}}
        self.world(issues={"7": {"state": "closed"}}, rate=rate,
                   pq_fail={"err": "You have exceeded a secondary rate limit. retry-after: 0", "times": 1})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.world(issues={"7": {"state": "closed"}}, rate=rate,
                   pq_fail={"err": "You have exceeded a secondary rate limit.", "times": 1})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=75,
                   env_extra={"CFGMS_AUDIT_CLOSE_MAX_WAIT_SECS": "30"})
        self.assertTrue(self.lines[-1].startswith("AUDIT_CLOSE_FAILED:7:status:rate_limited reset="),
                        self.lines)
        self.assertNotIn("unknown", self.lines[-1])

    def test_an_unreadable_lease_answer_stops(self):
        write_run(self.runs, RUN, 7, REPORT)
        for answer in ("", "ERROR: boom", "HELD:epic-7:host-b", "FREE:epic-8",
                       "HELD:epic-7:host-b:exp=1:expired=maybe"):
            self.world(leases={"epic-7": answer})
            self.audit("7", "--verdict", "COMPLETE", expect_rc=1)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_FAILED:7:lease:error"], answer)
            self.assertEqual((self.gh, self.pq), ([], []))

    def test_a_later_run_that_never_passed_its_gates_is_not_picked(self):
        write_run(self.runs, RUN, 7, REPORT, age=10000)
        write_run(self.runs, "epic-7-20261208T000000Z-000009", 7,
                  [("PREPARE", "refused", "REFUSED", "deps_open")], age=100)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_expect_run(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", "epic-7-other", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:run_mismatch:%s" % RUN])
        self.assertEqual((self.gh, self.pq), ([], []))
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", "bad id", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:usage"])
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", RUN)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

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

    def test_gaps_file_checks(self):
        self.refused_gaps(self.gaps_bytes(b"x" * (16 * 1024 + 1)), "gaps_file_too_large")
        self.refused_gaps(self.gaps_bytes(b"gap \xff\xfe\n"), "gaps_file_not_utf8")
        self.refused_gaps(self.gaps_bytes(b"gap\x00\n"), "gaps_file_control_chars")
        self.refused_gaps(self.gaps_bytes(b"gap\x1b[31m red\n"), "gaps_file_control_chars")
        token = "ghp_" + "A1b2C3d4" * 5
        self.refused_gaps(self.gaps("The token %s leaked.\n" % token), "gaps_file_secret:github-token")
        self.refused_gaps(self.gaps("-----BEGIN RSA PRIVATE KEY-----\n"), "gaps_file_secret:private-key")
        link = self.root / "scratch" / "link.md"
        os.symlink(self.gaps(), link)
        self.refused_gaps(str(link), "gaps_file_not_regular")

    def test_a_fifo_gaps_path_does_not_hang(self):
        fifo = self.root / "scratch" / "fifo.md"
        os.mkfifo(fifo)
        self.refused_gaps(str(fifo), "gaps_file_not_regular")

    def test_tabs_in_gaps_are_kept(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps("a\tgap\n"))
        self.assertEqual(self.comments()[-1], marker("INCOMPLETE") + "\na\tgap\n")

    def secret_check(self, text):
        r = subprocess.run(["bash", os.path.join(SCRIPT_DIR, "..", "pipeline-helper.sh"), "secret-check"],
                           input=text, capture_output=True, text=True, env=self.env(), timeout=60)
        return r.returncode, r.stdout.strip()

    def test_secret_check_covers_every_rule(self):
        """The gap check is pipeline-helper.sh's own grep loop. Each rule of
        the array, as bash expands it, must fire on a sample of its shape, so
        a rule the check dropped would fail here."""
        r = subprocess.run(["bash", os.path.join(SCRIPT_DIR, "..", "pipeline-helper.sh"),
                            "_test-secret-rules"], capture_output=True, text=True, env=self.env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        names = [line.split("|", 1)[0] for line in r.stdout.splitlines() if line]
        samples = {
            "private-key": "-----BEGIN OPENSSH PRIVATE KEY-----",
            "github-token": "ghp_" + "a1B2" * 9,
            "github-fine-grained-pat": "github_pat_" + "a1B2_" * 5,
            "aws-access-key-id": "AKIA" + "ABCD1234EFGH5678",
            "slack-token": "xoxb-" + "1234567890ab",
            "anthropic-api-key": "sk-ant-" + "abcdefghij12",
            "openai-project-key": "sk-proj-" + "abcdefghij" * 2,
            "google-api-key": "AIza" + "a" * 35,
            "gitlab-pat": "glpat-" + "abcdefghij" * 2,
            "stripe-live-key": "sk_live_" + "abcdefghij" * 2,
            "npm-token": "npm_" + "a" * 36,
            "jwt": "eyJ" + "a" * 20 + "." + "b" * 20 + ".c",
        }
        self.assertEqual(sorted(names), sorted(samples), "a new rule needs a sample here")
        for name in names:
            self.assertEqual(self.secret_check("gap %s here\n" % samples[name]), (1, "SECRET_RULE:" + name), name)
        self.assertEqual(self.secret_check("a plain gap line\n"), (0, "SECRET_CLEAN"))

    def test_a_failing_grep_refuses(self):
        """grep fails (exit 2) inside secret-check: not a clean answer, so
        the gap text with a token shape is refused, never posted."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        bad = self.root / "badgrep"
        bad.mkdir()
        (bad / "grep").write_text("#!/bin/sh\nexit 2\n")
        (bad / "grep").chmod(0o755)
        path = os.pathsep.join([str(bad), str(self.root / "bin"), GUARD, os.environ["PATH"]])
        env = self.env({"PATH": path})
        r = subprocess.run([BASH, os.path.join(SCRIPT_DIR, "..", "pipeline-helper.sh"), "secret-check"],
                           input="ghp_" + "a1B2" * 9 + "\n", capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual((r.returncode, r.stdout.strip()), (2, "SECRET_CHECK_FAILED:grep"))
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file",
                   self.gaps("token ghp_" + "a1B2" * 9 + "\n"), expect_rc=3, env_extra={"PATH": path})
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:gaps_secret_check_failed"])
        self.assertEqual((self.gh, self.pq), ([], []))

    def test_a_check_that_does_not_run_refuses(self):
        """No bash for the check: the gap text is not known clean."""
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        broken = self.root / "nobash"
        broken.mkdir()
        (broken / "bash").write_text("#!/bin/sh\nexit 127\n")
        (broken / "bash").chmod(0o755)
        # po-act.sh itself runs under the real bash; only the PATH bash of
        # audit_close.py's subprocesses is the broken one
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=3,
                   env_extra={"PATH": os.pathsep.join([str(broken), str(self.root / "bin"), GUARD,
                                                       os.environ["PATH"]])})
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:gaps_secret_check_failed"])
        self.assertEqual((self.gh, self.pq), ([], []))

    def test_a_complete_replay_keeps_a_reopened_epic_open(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE")
        w = self.read_world()
        w["issues"]["7"]["state"] = "open"      # the founder reopened it
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "open")
        self.assertEqual([c for c in self.gh if c["argv"][:3] == ["api", "-X", "PATCH"]], [])
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_KEPT:7:marker_exists",
            "AUDIT_EPIC_KEPT:7:marker_exists",
            "AUDIT_BASE:7:%s" % FXHEAD,
            "AUDIT_MARKER_EXISTS:7:COMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN,
        ])

    # --- scope and base (canon 2026-12-20-pipeline-speed-plan item 2) ---------

    def test_incomplete_in_scope_goes_to_a_fix_run_not_the_founder(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(),
                   "--scope", "in", "--base", BASE)
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_SET:7:Blocked",
            "AUDIT_BLOCK_POSTED:7",
            "AUDIT_BASE:7:%s" % BASE,
            "AUDIT_MARKER_POSTED:7:INCOMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN,
        ])
        block, mark = self.comments()
        self.assertIn("Epic audit of owner run %s: INCOMPLETE. Every gap is inside the "
                      "epic's scope: orc starts a fix run." % RUN, block)
        self.assertNotIn("until the founder decides", block)
        self.assertNotIn("Escalated to founder", block)
        self.assertTrue(mark.startswith(
            "<!-- cfgms-owner-epic-audit run=%s verdict=INCOMPLETE scope=in base=%s mode=full -->\n" % (RUN, BASE)),
            mark)
        # a repeat call finds its own block comment and marker
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(),
                   "--scope", "in", "--base", BASE)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(self.posts(), [])

    def test_incomplete_out_of_scope_keeps_the_founder_gate(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "out")
        block, mark = self.comments()
        self.assertIn(BLOCK_TEXT, block)
        self.assertTrue(mark.startswith(
            "<!-- cfgms-owner-epic-audit run=%s verdict=INCOMPLETE scope=out mode=full -->\n" % RUN), mark)

    def test_complete_records_the_base(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE", "--base", FXHEAD)
        self.assertEqual(self.comments(), [
            "<!-- cfgms-owner-epic-audit run=%s verdict=COMPLETE base=%s mode=full -->" % (RUN, FXHEAD)])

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

    def test_mode_is_written_into_the_marker(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.context_record(RUN, "incremental")
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--base", BASE,
                   "--mode", "incremental")
        self.assertTrue(self.comments()[-1].startswith(
            "<!-- cfgms-owner-epic-audit run=%s verdict=INCOMPLETE base=%s mode=incremental -->\n" % (RUN, BASE)))

    # --- a repeat audit never closes; the recorder fills base and mode ----------

    def test_the_marker_takes_base_and_mode_from_the_record(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.context_record(RUN, "incremental", base=BASE2)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "in")
        self.assertEqual(self.lines[-3:], ["AUDIT_BASE:7:%s" % BASE2,
                                           "AUDIT_MARKER_POSTED:7:INCOMPLETE:run=%s" % RUN,
                                           "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN])
        self.assertTrue(self.comments()[-1].startswith(
            "<!-- cfgms-owner-epic-audit run=%s verdict=INCOMPLETE scope=in base=%s mode=incremental -->\n"
            % (RUN, BASE2)))
        self.context_record(RUN, "incremental", base=BASE2)
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--base", BASE,
                   expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:base_mismatch:%s" % BASE2])

    def test_a_repeat_audit_cannot_close_and_leaves_a_note(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.context_record(RUN, "incremental", base=FXHEAD)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--mode", "incremental", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_full_audit"])
        self.assertEqual((self.posts(), self.pq), ([], []))
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")
        self.assertTrue(self.hint().is_file())

    def test_a_full_or_light_audit_may_close_and_clears_the_note(self):
        for mode in ("full", "light"):
            write_run(self.runs, RUN, 7, REPORT)
            self.context_record(RUN, mode, base=FXHEAD)
            self.hint().write_text("{}")
            self.world()
            self.audit("7", "--verdict", "COMPLETE", "--mode", mode)
            self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed", mode)
            self.assertEqual(self.comments(), [
                "<!-- cfgms-owner-epic-audit run=%s verdict=COMPLETE base=%s mode=%s -->" % (RUN, FXHEAD, mode)])
            self.assertFalse(self.hint().exists(), mode)
            shutil.rmtree(self.runs)
            self.runs.mkdir()
            self.own_record = False

    def test_an_incomplete_full_audit_also_clears_the_note(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.context_record(RUN, "full", base=BASE)
        self.hint().write_text("{}")
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertFalse(self.hint().exists())

    def test_a_complete_needs_the_base_the_audit_used_and_it_may_be_newer_than_the_record(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        newer = self.fx_commit("docs/b.md", "b\n")
        # no --base: refused, nothing written
        self.context_record(RUN, "full", base=FXHEAD)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_base"])
        self.assertEqual((self.posts(), self.pq), ([], []))
        # a second audit-context moved the record up past the audit's base: refused
        self.context_record(RUN, "full", base=newer)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", "--base", FXHEAD, expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:base_mismatch:%s" % newer])
        self.assertEqual(self.posts(), [])
        # the audit used a newer base than the record: the audit's base is the one recorded
        self.context_record(RUN, "full", base=FXHEAD)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", "--base", newer, record=False)
        self.assertIn("verdict=COMPLETE base=%s" % newer, self.comments()[-1])

    def test_replaying_an_incomplete_after_its_record_was_used_up_is_already_done(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.context_record(RUN, "incremental", base=FXHEAD)
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--mode", "incremental")
        self.assertFalse((self.root / "cache" / "audit-context" / "epic-7.json").exists())
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--mode", "incremental")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.read_world()["comments"]["7"]), 2)

    def test_a_close_with_no_files_in_scope_says_that_the_head_was_not_checked(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE")
        self.assertNotIn("AUDIT_HEAD_UNCHECKED:7:no_files_in_scope", self.lines)  # nothing landed since
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, RUN, 7, REPORT)
        self.own_record = False
        self.fx_commit("docs/other.md", "x\n")
        self.world()
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[0], "AUDIT_HEAD_UNCHECKED:7:no_files_in_scope")
        # an epic with a Files In Scope section is checked: no such line
        self.own_record = False
        self.world(issues={"7": {"state": "OPEN", "body": self.SCOPE_BODY}})
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, RUN, 7, REPORT)
        self.audit("7", "--verdict", "COMPLETE")
        self.assertNotIn("AUDIT_HEAD_UNCHECKED:7:no_files_in_scope", self.lines)

    def test_an_audit_with_no_record_keeps_the_note(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.hint().parent.mkdir(parents=True, exist_ok=True)
        self.hint().write_text("{}")
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertTrue(self.hint().exists())

    def test_the_mode_light_needs_a_record_that_says_light(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.context_record(RUN, "full", base=FXHEAD)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "light", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:mode_mismatch:full"])

    # --- a COMPLETE needs the record of exactly its audit -------------------------------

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

    def test_a_complete_needs_the_fresh_record_of_exactly_its_audit(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.refused_complete("complete_needs_context:no_record")
        self.context_record("epic-7-20261201T000000Z-000001", "full", base=FXHEAD)
        self.refused_complete("complete_needs_context:other_run")
        self.context_record(RUN, "full", base=FXHEAD, age=25 * 3600)
        self.refused_complete("complete_needs_context:stale")
        # a manual audit needs the record made for that manual id
        self.context_record(RUN, "full", base=FXHEAD)
        self.refused_complete("complete_needs_context:other_run", "--expect-run", self.MANUAL)
        self.context_record(self.MANUAL, "full", base=FXHEAD)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", "--base", FXHEAD, "--expect-run", self.MANUAL, record=False)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % self.MANUAL)

    def test_a_complete_needs_the_mode_of_the_workflow(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.context_record(RUN, "full", base=FXHEAD)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=2, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_mode"])

    def test_a_record_serves_one_close_out(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        record = self.root / "cache" / "audit-context" / "epic-7.json"
        self.audit("7", "--verdict", "COMPLETE")
        self.assertFalse(record.exists())
        # a replay of the recorded COMPLETE needs no record
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", record=False)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN)
        # an INCOMPLETE uses its record up as well
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, "epic-7-20261209T000000Z-000002", 7, REPORT)
        self.world()
        self.context_record("epic-7-20261209T000000Z-000002", "full", base=FXHEAD)
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertFalse(record.exists())

    def test_a_complete_needs_a_known_base_and_an_incomplete_may_lack_one(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.context_record(RUN, "full", base=None)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_base"])
        self.assertEqual(self.posts(), [])
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertNotIn("base=", self.comments()[-1].splitlines()[0])

    SCOPE_BODY = "## Goal\nx\n\n## Files In Scope\n- `features/y/` -- the code\n\n## Out\n"

    def test_a_close_survives_unrelated_commits_but_not_a_change_in_the_scope(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "OPEN", "body": self.SCOPE_BODY}})
        self.fx_commit("docs/other.md", "unrelated\n")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed")
        self.world(issues={"7": {"state": "OPEN", "body": self.SCOPE_BODY}})
        self.own_record = False
        self.fx_commit("features/y/z.go", "package y\n")
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "OPEN", "body": self.SCOPE_BODY}})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_head_moved"])
        self.assertEqual((self.posts(), self.pq), ([], []))

    def test_a_close_with_no_files_in_scope_or_an_unknown_head(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.fx_commit("features/y/z.go", "package y\n")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed")
        self.world()
        self.own_record = False
        self.context_record(RUN, "full", base="f" * 40)
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, RUN, 7, REPORT)
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", "--base", "f" * 40, expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_head_unknown"])

    # --- a later audit of the same run ----------------------------------------------------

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

    def test_a_descendant_head_replaces_an_incomplete_the_same_or_another_does_not(self):
        newer = self.fx_commit("docs/b.md", "b\n")
        self.reaudit([self.old("INCOMPLETE", FXHEAD)], newer, "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed")
        old = self.old("INCOMPLETE", newer)
        env = dict(os.environ, HOME=str(self.root / "home"), **GIT_ENV)
        subprocess.run(["git", "-C", str(self.fx), "checkout", "-q", "-b", "side", FXHEAD], check=True, capture_output=True, env=env)
        side = self.fx_commit("x.md", "side\n", push=False)
        subprocess.run(["git", "-C", str(self.fx), "checkout", "-q", "main"], check=True, capture_output=True, env=env)
        for name, base in (("same", newer), ("older", FXHEAD), ("not a descendant", side), ("none", None)):
            self.reaudit([old], base, "COMPLETE", expect_rc=3)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:audited_as:INCOMPLETE"], name)
            self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN", name)

    def test_a_complete_is_never_replaced_by_an_incomplete(self):
        newer = self.fx_commit("docs/b.md", "b\n")
        self.reaudit([self.old("COMPLETE", FXHEAD)], newer, "INCOMPLETE", "--gaps-file", self.gaps(), expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:audited_as:COMPLETE"])
        self.assertEqual(len(self.read_world()["comments"]["7"]), 1)

    def test_an_incomplete_at_a_newer_head_is_a_new_marker_and_a_repeat_is_not(self):
        newer = self.fx_commit("docs/b.md", "b\n")
        self.reaudit([self.old("INCOMPLETE", FXHEAD)], newer, "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "in",
                     mode="incremental")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)
        self.assertEqual(len(self.read_world()["comments"]["7"]), 3)
        self.context_record(RUN, "incremental", base=newer)
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "in", "--mode", "incremental")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN)

    # --- the closeout comment ------------------------------------------------------

    def closeout(self, text):
        p = self.root / "scratch" / "closeout-7.md"
        p.write_text(text)
        return str(p)

    def test_the_closeout_comment_is_posted_before_the_close(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--closeout-file", self.closeout("All criteria met: a.go:3.\n"))
        self.assertEqual(self.lines[:3], ["AUDIT_STATUS_SET:7:Done", "AUDIT_CLOSEOUT_POSTED:7", "AUDIT_EPIC_CLOSED:7"])
        self.assertEqual(self.comments(), ["All criteria met: a.go:3.\n", marker("COMPLETE")])
        patch = [i for i, c in enumerate(self.gh) if c["argv"][1:3] == ["-X", "PATCH"]]
        first_post = [i for i, c in enumerate(self.gh) if c["argv"][1:3] == ["-X", "POST"]][0]
        self.assertLess(first_post, patch[0])

    def test_the_closeout_comment_is_checked_and_complete_only(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        token = "ghp_" + "A1b2C3d4" * 5
        self.audit("7", "--verdict", "COMPLETE", "--closeout-file", self.closeout("leak %s\n" % token),
                   expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:closeout_file_secret:github-token"])
        self.audit("7", "--verdict", "COMPLETE", "--closeout-file", self.closeout("<!-- cfgms-owner-epic-audit run=x -->\n"),
                   expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:closeout_file_has_marker"])
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(),
                   "--closeout-file", self.closeout("x\n"), expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:incomplete_takes_no_closeout_file"])
        self.assertEqual(self.posts(), [])

    # --- an audit that the founder asked for --------------------------------------

    MANUAL = "manual-20261221T1030"

    def test_a_manual_run_id_audits_an_epic_with_no_ended_run(self):
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", self.MANUAL)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % self.MANUAL)
        self.assertEqual(self.comments(), [
            "<!-- cfgms-owner-epic-audit run=%s verdict=COMPLETE base=%s mode=full -->" % (self.MANUAL, FXHEAD)])
        self.assertEqual(self.pq, [["add-issue", "7"], ["update-field", "PVTI_added7", "status", "Done"]])

    def test_a_manual_run_id_audits_a_failed_run_and_uses_its_item(self):
        write_run(self.runs, RUN, 7, FAILED)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--expect-run", self.MANUAL)
        self.assertEqual(self.pq, [["update-field", "PVTI_item7", "status", "Blocked"]])
        self.assertIn("run=%s verdict=INCOMPLETE" % self.MANUAL, self.comments()[-1])

    def test_a_manual_run_id_still_refuses_a_live_run_and_a_bad_form(self):
        write_run(self.runs, RUN, 7, OWNER, done=False, age=5)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", self.MANUAL, expect_rc=3)
        self.assertTrue(self.lines[0].startswith("AUDIT_CLOSE_REFUSED:7:run_live:"), self.lines)
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        self.audit("7", "--verdict", "COMPLETE", "--expect-run", "manual-today", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:no_ended_run"])
        self.assertEqual(self.posts(), [])

    # --- an unparsable held file that the name ties to the epic ----------------------

    def test_an_unparsable_held_file_named_by_canon_is_settled(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-10-7-dna-debate.md", text="A debate, no front matter.\n")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (2026-12-10-7-dna-debate.md)")
        (self.decisions / "d.md").write_text("The answer to held/2026-12-10-7-dna-debate.md is no.\n")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_canon_naming_a_longer_file_does_not_settle_an_unparsable_one(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-10-7-dna-debate.md", text="no front matter\n")
        (self.decisions / "d.md").write_text("held/2026-12-10-7-dna-debate.md.bak\n")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (2026-12-10-7-dna-debate.md)")

    def test_canon_does_not_settle_an_unparsable_file_the_name_does_not_tie(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        for name, text in (("dna-debate.md", "no front matter\n"),
                           ("2026-12-10-dna-debate.md", "no front matter\n"),
                           ("2026-12-10-9-dna-debate.md", "---\nepic: 7\nboth: unknown\n---\n")):
            self.held_file(name, text=text)
            (self.decisions / "d.md").write_text("held/%s\n" % name)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
            self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (%s)" % name)
            (self.held / name).unlink()

    def test_a_reeve_body_line_settles_an_unparsable_held_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        name = "2026-12-10-7-dna-debate.md"
        self.held_file(name, text="no front matter\n")
        line = "Settled held question: held/%s (answered in canon)" % name
        self.body_world(line)
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        # a line that a non-Reeve wrote does not settle it
        self.body_world(line, author="jrdnr", edits=[("jrdnr", self.B(line))])
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (%s)" % name])

    def test_mode_comes_from_the_context_record(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        # no record: full; a declared incremental mode is refused
        self.audit("7", "--verdict", "COMPLETE", "--mode", "incremental", expect_rc=3, record=False)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_context:no_record"])
        # a record for another run: none for this audit
        self.context_record("epic-7-20261201T000000Z-000001", "incremental")
        self.audit("7", "--verdict", "COMPLETE", "--mode", "incremental", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_needs_context:other_run"])
        # the run's record says incremental: full is refused
        self.context_record(RUN, "incremental")
        self.audit("7", "--verdict", "COMPLETE", "--mode", "full", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:mode_mismatch:incremental"])
        self.assertEqual(self.comments(), [])
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertIn("verdict=INCOMPLETE mode=incremental -->", self.comments()[-1])

    def test_another_scope_for_the_same_run_posts_a_newer_marker(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "out")
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "in",
                   "--base", BASE)
        self.assertEqual(self.lines[-2:], ["AUDIT_MARKER_POSTED:7:INCOMPLETE:run=%s" % RUN,
                                           "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN])
        bodies = self.comments()
        self.assertEqual(len(bodies), 4)
        self.assertIn("scope=in", bodies[-1].splitlines()[0])
        # the same call again: the newest marker matches, nothing new
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--scope", "in",
                   "--base", BASE)
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED_ALREADY:7:INCOMPLETE:run=%s" % RUN)

    def test_scope_and_base_usage(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--scope", "in", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_takes_no_scope"])
        for args in (("--scope", "maybe"), ("--base", "abc"), ("--base", BASE.upper()), ("--mode", "partial"),
                     ("--base", BASE + "0"), ("--scope",)):
            self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), *args,
                       expect_rc=2)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:usage"], args)
        self.assertEqual(self.gh, [])


BASE = "0123456789abcdef0123456789abcdef01234567"
BASE2 = "89abcdef0123456789abcdef0123456789abcdef"
FXHEAD = "a5702c3159f5dda09392aa7c7bc42b6db2510d58"  # the fixture commit (fixed dates)


if __name__ == "__main__":
    unittest.main()
