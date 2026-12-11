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

import state as statemod  # noqa: E402

RATE = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"
GQL_RATE = "GraphQL: API rate limit already exceeded for user ID 1."

# The stand-in gh. world keys: issues {N: {state}}, comments {N: [{author_association,
# body, user {login, type}}]}, assoc / poster (author association / user of a new
# comment), fail [{match, err, times}], reset (epoch of the rate-limit reset).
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
    sys.exit(1)
if target == "rate_limit":
    reset = world.get("reset", 0)
    rate = world.get("rate") or {"core": {"remaining": 0, "reset": reset},
                                 "graphql": {"remaining": 0, "reset": reset}}
    print(json.dumps({"resources": rate}))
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
    print(json.dumps({"number": int(num), "state": issue["state"]}))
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
         "user": world.get("poster", {"login": "orc-operator", "type": "User"})})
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


def marker(verdict, run=RUN):
    return "<!-- cfgms-owner-epic-audit run=%s verdict=%s -->" % (run, verdict)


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


class Harness(unittest.TestCase):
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
        # the canon and memory host clones (po-act.sh _host_clone_dir reads
        # CFGMS_CANON_DIR / CFGMS_MEMORY_DIR)
        self.canon = self.root / "canon"
        self.memory = self.root / "memory"
        (self.canon / "decisions").mkdir(parents=True)
        (self.memory / "held" / "settled").mkdir(parents=True)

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
                   CFGMS_NO_TSS_REEXEC="1", CFGMS_CONTAINER_RUNTIME="docker",
                   CFGMS_CONTAINER_RUNTIME_FILE="/nonexistent/cfgms-tooling-tests/container-runtime",
                   CFGMS_BASE_BRANCH="develop", CLAUDE_CODE_SESSION_ID="audit-close-test",
                   CFGMS_FSM_RUNS_DIR=str(self.runs),
                   CFGMS_CANON_DIR=str(self.canon), CFGMS_MEMORY_DIR=str(self.memory),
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

    def audit(self, *args, expect_rc=0, env_extra=None):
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


class AuditClose(Harness):
    # --- COMPLETE -----------------------------------------------------------

    def test_complete_on_a_closed_epic(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(issues={"7": {"state": "closed"}})
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_SET:7:Done",
            "AUDIT_EPIC_ALREADY_CLOSED:7",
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
            "AUDIT_MARKER_EXISTS:7:COMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN,
        ])

    def test_a_marker_with_the_other_verdict_refuses(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world(comments={"7": [{"author_association": "OWNER", "body": marker("INCOMPLETE")}]})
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
            "AUDIT_MARKER_EXISTS:7:COMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED_ALREADY:7:COMPLETE:run=%s" % RUN,
        ])


REEVE = {"login": "cfg-reeve[bot]", "type": "Bot"}
HELD = "2026-12-01-6563-real-browser-test-path.md"
DECISION = "2026-12-09-an-epic-closes-only-when-each-held-question-is-settled.md"


def settle(file=HELD, outcome="answered", **attrs):
    """One held-settled marker line (issue #162). With no attribute given, an
    answered marker naming DECISION."""
    if outcome == "answered" and not attrs:
        attrs = {"decision": DECISION}
    extra = "".join(' %s="%s"' % (k, v) for k, v in attrs.items())
    return '<!-- held-settled file="%s" outcome="%s"%s -->' % (file, outcome, extra)


def comment(body, user=REEVE, assoc="NONE"):
    """A comment as the REST API returns it: not edited since it was made."""
    return {"author_association": assoc, "body": body, "user": dict(user),
            "created_at": "2026-12-11T10:00:00Z", "updated_at": "2026-12-11T10:00:00Z"}


class HeldSettled(Harness):
    """cfgms-tooling #162: COMPLETE does not close epic N while a top-level
    held file of epic N has no valid settle marker from cfg-reeve[bot]."""

    def held(self, name=HELD, epic=7, body="# A held question\n"):
        p = self.memory / "held" / name
        if epic is None:
            p.write_text(body)
        else:
            p.write_text("---\nepic: %s\narea: controller\noutcome: held\n---\n\n%s" % (epic, body))
        return name

    def decision(self, name=DECISION):
        (self.canon / "decisions" / name).write_text("# A decision\n")
        return name

    def fresh_run(self):
        shutil.rmtree(self.runs)
        self.runs.mkdir()
        write_run(self.runs, RUN, 7, REPORT)

    def assert_nothing_written(self):
        self.assertEqual(self.posts(), [])
        self.assertEqual([c for c in self.gh if c["argv"][:3] == ["api", "-X", "PATCH"]], [])
        self.assertEqual(self.pq, [])
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")
        self.assertNotIn("status", self.read_world())

    def assert_held_open(self, *names):
        self.assertEqual(self.lines, ["AUDIT_HELD_OPEN:7:%s" % n for n in sorted(names)]
                         + ["AUDIT_CLOSE_REFUSED:7:held_open"])
        self.assert_nothing_written()

    def complete(self, comments=(), expect_rc=0):
        self.fresh_run()
        self.world(comments={"7": list(comments)})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=expect_rc)

    # [REQUIRED TEST] front matter epic: N, no settle comment
    def test_a_held_file_of_the_epic_blocks_the_close(self):
        # the file name names another epic: the front matter decides
        name = self.held("2026-12-01-9999-question.md", epic=7)
        self.complete(expect_rc=3)
        self.assert_held_open(name)

    # [REQUIRED TEST] no front matter: the number after the date
    def test_a_held_file_without_front_matter_blocks_by_its_name(self):
        name = self.held("2026-12-10-7-dna-read-debate.md", epic=None,
                         body="# Open debate (epic #7)\n\nNo front matter.\n")
        self.complete(expect_rc=3)
        self.assert_held_open(name)

    def test_every_open_held_file_is_named_sorted(self):
        a = self.held("2026-12-02-7-b.md", epic=None)
        b = self.held("2026-12-01-7-a.md")
        c = self.held("2026-12-03-1-c.md", epic=7)
        self.complete(expect_rc=3)
        self.assert_held_open(a, b, c)

    # [REQUIRED TEST] a valid answered marker by Reeve's App
    def test_an_answered_marker_from_reeve_settles_the_hold(self):
        self.held()
        self.decision()
        self.complete([comment("Settled by canon.\n\n" + settle() + "\n")])
        self.assertEqual(self.lines[:2], ["AUDIT_STATUS_SET:7:Done", "AUDIT_EPIC_CLOSED:7"])
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_one_comment_settles_many_holds_and_a_second_page_is_read(self):
        a = self.held("2026-12-01-7-a.md")
        b = self.held("2026-12-02-7-b.md", epic=None)
        self.decision()
        filler = [comment("c%d" % k, user={"login": "x", "type": "User"}) for k in range(100)]
        self.complete(filler + [comment(settle(a) + "\n" + settle(b, "superseded", reason="Gone.") + "\n")])
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    # [REQUIRED TEST] the same marker by any other author
    def test_a_marker_from_another_author_does_not_settle(self):
        self.held()
        self.decision()
        for user, assoc in (({"login": "jrdnr", "type": "User"}, "OWNER"),
                            ({"login": "jrdnr", "type": "User"}, "MEMBER"),
                            ({"login": "github-actions[bot]", "type": "Bot"}, "NONE"),
                            ({"login": "cfg-reeve[bot]", "type": "User"}, "OWNER"),
                            ({"login": "cfg-reeve", "type": "Bot"}, "NONE"),
                            ({"login": "CFG-REEVE[bot]", "type": "Bot"}, "NONE"),
                            ({"login": "cfg-reeve[bot] ", "type": "Bot"}, "NONE"),
                            ({"login": "cfg-reeve[bot]"}, "OWNER"),
                            ({}, "OWNER")):
            self.complete([comment(settle() + "\n", user=user, assoc=assoc)], expect_rc=3)
            self.assert_held_open(HELD)
        # no user object at all, and a user that is not an object
        self.complete([{"author_association": "OWNER", "body": settle()}], expect_rc=3)
        self.assert_held_open(HELD)
        self.complete([{"author_association": "OWNER", "body": settle(), "user": "cfg-reeve[bot]"}],
                      expect_rc=3)
        self.assert_held_open(HELD)

    # [REQUIRED TEST] a bad decision, or a marker for another held file
    def test_an_answered_marker_needs_a_plain_decision_file_in_canon(self):
        self.held()
        self.decision()
        (self.canon / "decisions" / "sub").mkdir()
        (self.canon / "decisions" / "sub" / "x.md").write_text("x\n")
        (self.canon / "outside.md").write_text("x\n")
        os.symlink(self.canon / "decisions" / DECISION, self.canon / "decisions" / "link.md")
        for decision in ("missing.md", "sub/x.md", "../outside.md", "..", ".", "sub", "link.md", "",
                         " ", "./" + DECISION, DECISION + "/", "sub\\x.md"):
            self.complete([comment(settle(decision=decision) + "\n")], expect_rc=3)
            self.assert_held_open(HELD)
        # no decision attribute
        self.complete([comment('<!-- held-settled file="%s" outcome="answered" -->\n' % HELD)],
                      expect_rc=3)
        self.assert_held_open(HELD)

    def test_a_marker_for_another_held_file_does_not_settle(self):
        self.held()
        other = self.held("2026-12-02-7-other.md")
        self.decision()
        self.complete([comment(settle(other) + "\n")], expect_rc=3)
        self.assert_held_open(HELD)
        for name in ("held/" + HELD, "settled/" + HELD, HELD.upper(), HELD[:-3], " " + HELD):
            self.complete([comment(settle(other) + "\n" + settle(name) + "\n")], expect_rc=3)
            self.assert_held_open(HELD)

    # [REQUIRED TEST] superseded / follow-up
    def test_superseded_and_follow_up_markers_settle(self):
        self.held()
        self.complete([comment(settle(outcome="superseded", reason="Epic 7 dropped the page.") + "\n")])
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)
        self.complete([comment(settle(outcome="follow-up", item="cfg-is/cfgms#123") + "\n")])
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    def test_superseded_and_follow_up_need_their_attribute(self):
        self.held()
        for line in ('<!-- held-settled file="%s" outcome="superseded" -->' % HELD,
                     settle(outcome="superseded", reason=""),
                     settle(outcome="superseded", reason="   "),
                     settle(outcome="superseded", item="#1"),
                     '<!-- held-settled file="%s" outcome="follow-up" -->' % HELD,
                     settle(outcome="follow-up", item=""),
                     settle(outcome="follow-up", reason="later")):
            self.complete([comment(line + "\n")], expect_rc=3)
            self.assert_held_open(HELD)

    def test_a_broken_marker_does_not_settle(self):
        self.held()
        self.decision()
        for body in ("see " + settle(),                                   # not on its own line
                     settle() + " ok",                                     # text after it
                     " " + settle(),                                  # not space, tab or CR
                     settle().replace("<!-- ", "<!--"),                    # pattern broken
                     settle(outcome="decided"),                            # unknown outcome
                     settle(outcome="answered", decision=DECISION, reason="x"),   # extra attribute
                     settle(outcome="superseded", reason="a --> b"),       # --> in a value
                     settle().replace('file="%s"' % HELD,
                                      'file="%s" file="%s"' % (HELD, HELD)),  # repeated attribute
                     settle().replace('"', "'"),                           # other quotes
                     settle(file="")):
            self.complete([comment(body + "\n")], expect_rc=3)
            self.assert_held_open(HELD)

    def test_a_marker_line_may_carry_surrounding_white_space_and_crlf(self):
        self.held()
        self.decision()
        self.complete([comment("Settled.\r\n  " + settle() + "  \r\nthanks\r\n")])
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    # [REQUIRED TEST] another epic's held file, and held/settled/
    def test_other_epics_and_settled_files_do_not_block(self):
        self.held("2026-12-01-8-other-epic.md", epic=8)
        self.held("2026-12-01-7-named-7-but-epic-8.md", epic=8)
        self.held("2026-12-01-70-other.md", epic=None)
        (self.memory / "held" / "settled" / "2026-12-01-7-done.md").write_text("---\nepic: 7\n---\n")
        (self.memory / "held" / "notes-7.txt").write_text("epic: 7\n")
        (self.memory / "held" / "2026-12-01-no-number.md").write_text("# no epic\n")
        (self.memory / "held" / ".gitkeep").write_text("")
        self.complete()
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    def test_odd_epic_values_still_block(self):
        """Review of PR #164: an `epic:` value that does not parse refuses the
        close of every epic and names the file; it never falls back to a file
        name of another epic (or of none)."""
        for value in ("7  # dna", "8, 7", "8, 9", "[7]", "[8]", "\n  - 7", "", "cfg-is/cfgms#7",
                      "epic-7", "epic-8", "seven", "'7\"", "7.0"):
            for name in ("2026-12-10-9-q.md", "2026-12-10-dna-q.md"):
                (self.memory / "held" / name).write_text("---\nepic: %s\narea: x\n---\n# q\n" % value)
                self.complete(expect_rc=3)
                self.assert_held_open(name)
                (self.memory / "held" / name).unlink()
        # one number, plain, #, or quoted: that epic (here 7)
        for value in ("7", "#7", "'#7'", '"7"', "  7  ", "007"):
            for name in ("2026-12-10-9-q.md", "2026-12-10-dna-q.md"):
                (self.memory / "held" / name).write_text("---\nepic: %s\narea: x\n---\n# q\n" % value)
                self.complete(expect_rc=3)
                self.assert_held_open(name)
                (self.memory / "held" / name).unlink()
        for key in ("Epic", "epic "):
            name = "2026-12-10-9-q.md"
            (self.memory / "held" / name).write_text("---\n%s: 7\n---\n" % key)
            self.complete(expect_rc=3)
            self.assert_held_open(name)
            (self.memory / "held" / name).unlink()
        # a parsed epic: of another epic does not block 7, whatever the name says
        for value in ("8", "#8", '"8"'):
            name = "2026-12-10-7-q.md"
            (self.memory / "held" / name).write_text("---\nepic: %s\n---\n" % value)
            self.complete()
            self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)
            (self.memory / "held" / name).unlink()

    def test_an_unparsed_epic_value_is_settled_by_a_marker(self):
        name = "2026-12-10-9-q.md"
        (self.memory / "held" / name).write_text("---\nepic: 8, 9\n---\n")
        self.complete([comment(settle(name, "superseded", reason="Not this epic.") + "\n")])
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    def test_an_edited_reeve_comment_does_not_settle(self):
        """A collaborator can edit a comment by cfg-reeve[bot]; the author
        stays Reeve. Reeve posts a new comment instead of editing one."""
        self.held()
        self.decision()
        edited = comment(settle() + "\n")
        edited["updated_at"] = "2026-12-11T10:05:00Z"
        no_created = comment(settle() + "\n")
        del no_created["created_at"]
        no_times = comment(settle() + "\n")
        del no_times["created_at"]
        del no_times["updated_at"]
        for c in (edited, no_created, no_times):
            self.complete([c], expect_rc=3)
            self.assert_held_open(HELD)

    def test_an_unclosed_front_matter_is_not_front_matter(self):
        """A rule at the top with no closing `---`: the body is not read as
        front matter, so the file name decides."""
        name = self.held("2026-12-10-7-q.md", epic=None, body="---\nprose\n\nepic: 12\n")
        self.complete(expect_rc=3)
        self.assert_held_open(name)

    def test_a_link_in_held_is_not_read(self):
        target = self.root / "scratch" / "target.md"
        target.write_text("---\nepic: 7\n---\n")
        os.symlink(target, self.memory / "held" / "2026-12-01-8-link.md")
        self.complete()
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    # [REQUIRED TEST] canon or memory folder not a directory
    def test_no_canon_or_memory_dir_refuses(self):
        self.held()
        canon, memory = str(self.canon), str(self.memory)
        notdir = self.root / "scratch" / "file"
        notdir.write_text("x\n")
        held_file = self.root / "memfile"
        held_file.mkdir()
        (held_file / "held").write_text("not a dir\n")
        for extra in ({"CFGMS_CANON_DIR": str(self.root / "nope")},
                      {"CFGMS_CANON_DIR": str(notdir)},
                      {"CFGMS_MEMORY_DIR": str(self.root / "nope")},
                      {"CFGMS_MEMORY_DIR": str(notdir)},
                      {"CFGMS_MEMORY_DIR": str(held_file)},
                      {"CFGMS_MEMORY_DIR": str(self.root / "scratch")}):   # no held/
            self.fresh_run()
            self.world()
            env = {"CFGMS_CANON_DIR": canon, "CFGMS_MEMORY_DIR": memory}
            env.update(extra)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3, env_extra=env)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:no_canon_or_memory_dir"], extra)
            self.assert_nothing_written()

    def test_an_unreadable_held_file_refuses(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-000 file")
        p = self.memory / "held" / self.held("2026-12-01-8-other.md", epic=8)
        p.chmod(0)
        try:
            self.complete(expect_rc=3)
        finally:
            p.chmod(0o644)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:no_canon_or_memory_dir"])
        self.assert_nothing_written()

    def test_the_variables_come_from_po_act(self):
        """audit_close.py reads AUDIT_CLOSE_CANON_DIR / AUDIT_CLOSE_MEMORY_DIR
        only (never CFGMS_*): run straight, without them, it refuses."""
        self.held("2026-12-01-8-other.md", epic=8)
        self.fresh_run()
        self.world()
        for log in (self.gh_log, self.pq_log, self.ph_log):
            log.write_text("")
        env = self.env({"AUDIT_CLOSE_PROJECT_QUEUE": str(self.root / "pq.sh"),
                        "AUDIT_CLOSE_PIPELINE_HELPER": str(self.root / "ph.sh")})
        r = subprocess.run([sys.executable, os.path.join(SCRIPT_DIR, "..", "audit_close.py"),
                            "7", "--verdict", "COMPLETE"], capture_output=True, text=True,
                           env=env, timeout=120)
        self.assertEqual((r.returncode, r.stdout.splitlines()),
                         (3, ["AUDIT_CLOSE_REFUSED:7:no_canon_or_memory_dir"]), r.stderr)

    def test_a_failed_comment_read_writes_nothing(self):
        self.held()
        self.fresh_run()
        self.world(fail=[{"match": "comments?", "err": "gh: Server Error (HTTP 502)", "times": -1}])
        self.audit("7", "--verdict", "COMPLETE", expect_rc=1)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_FAILED:7:comments_read:error"])
        self.assert_nothing_written()

    # [REQUIRED TEST] INCOMPLETE does not run the check
    def test_incomplete_with_an_open_held_file_is_unchanged(self):
        self.held()
        self.fresh_run()
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines, [
            "AUDIT_STATUS_SET:7:Blocked",
            "AUDIT_BLOCK_POSTED:7",
            "AUDIT_MARKER_POSTED:7:INCOMPLETE:run=%s" % RUN,
            "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN,
        ])
        self.assertEqual(self.comments()[-1], marker("INCOMPLETE") + "\n"
                         "The CLI verb `cfg x` is missing.\nThe web page lacks the filter.\n")
        self.assertEqual(self.read_world()["status"], {"PVTI_item7": "Blocked"})

    def test_a_replay_after_a_settled_close_still_checks(self):
        self.held()
        self.decision()
        self.complete([comment(settle() + "\n")])
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)
        # a new hold after the close, and the founder reopens: no second close
        self.held("2026-12-11-7-new.md", epic=None)
        w = self.read_world()
        w["issues"]["7"]["state"] = "OPEN"
        w.pop("status")
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_HELD_OPEN:7:2026-12-11-7-new.md",
                                      "AUDIT_CLOSE_REFUSED:7:held_open"])
        self.assert_nothing_written()


if __name__ == "__main__":
    unittest.main()
