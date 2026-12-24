#!/usr/bin/env python3
"""
Tests: the whole preflight (main()) for an epic that an owner builds.

main() runs as the cycle runs it. GitHub and the board are stand-ins:
  * `gh` on PATH answers the overview query, the issue batch, the pull
    request states and the lease refs from one JSON file;
  * project-queue.sh (CFGMS_TEST_PROJECT_QUEUE) keeps the board in a JSON
    file and changes it on update-field;
  * pipeline-helper.sh (lease-list) and the run index are the real ones.
Three probes of the host are replaced, because they read this machine and
not the code under test: the code-health build, the capacity snapshot and
the container list.

Run: python3 scripts/tests/test-preflight-main.py
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PREFLIGHT_PATH = os.path.join(SCRIPT_DIR, "..", "po-cycle-preflight.py")
import preflight_testenv  # noqa: E402,F401  (no host validator gate or home)
sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "fsm"))

import state as statemod  # noqa: E402
import supervisor  # noqa: E402

GH_FAKE = r'''#!/usr/bin/env python3
"""gh stand-in for test-preflight-main.py: answers from $FAKE_GH_WORLD."""
import json, os, re, sys
world = json.load(open(os.environ["FAKE_GH_WORLD"]))
argv = sys.argv[1:]
text = " ".join(argv)
if argv[:2] == ["api", "graphql"]:
    query = next(a for a in argv if a.startswith("query="))
    if "mergeQueue(branch" in query:
        if world.get("overview_fails"):
            sys.exit(1)
        print(json.dumps({"data": {
            "repository": {
                "issues": {"nodes": [{"number": e["number"], "title": e["title"],
                                      "subIssuesSummary": {"total": e.get("sub", 0), "completed": 0}}
                                     for e in world.get("epics", [])]},
                "mergeQueue": {"entries": {"nodes": []}}},
            "storyPRs": {"nodes": world.get("prs", [])},
            "bodyRefs": {"nodes": []}}}))
        sys.exit(0)
    repo = {}
    if re.search(r"\be\d+: issue\(number", query):
        # the audit-marker read: world["comments"] = {"<n>": [{authorAssociation, body}]}
        if world.get("comments_fail"):
            print("gh: HTTP 502", file=sys.stderr)
            sys.exit(1)
        for num in re.findall(r"\be(\d+): issue\(number", query):
            repo["e" + num] = {"comments": {"nodes": world.get("comments", {}).get(num, [])}}
        print(json.dumps({"data": {"repository": repo}}))
        sys.exit(0)
    for kind, num in re.findall(r"\b([ip])(\d+): (?:issue|pullRequest)\(number", query):
        if kind == "i":
            issue = world.get("issues", {}).get(num)
            repo["i" + num] = issue and {
                "number": int(num), "title": issue.get("title", ""), "body": issue.get("body", ""),
                "state": issue.get("state", "OPEN"),
                "labels": {"nodes": [{"name": l} for l in issue.get("labels", [])]}}
            if issue and "subIssuesSummary" in query and not world.get("parents_fail"):
                # the parent read: "parent" (a number) and "sub" on the issue
                repo["i" + num].update(
                    parent={"number": issue["parent"]} if issue.get("parent") else None,
                    subIssuesSummary={"total": issue.get("sub", 0)})
        else:
            state = world.get("pr_states", {}).get(num)
            repo["p" + num] = state and {"number": int(num), "state": state, "title": "", "body": "",
                                         "labels": {"nodes": []}}
    print(json.dumps({"data": {"repository": repo}}))
    sys.exit(0)
if "git/matching-refs/cfgms-lease/" in text:
    if world.get("leases_fail"):
        sys.exit(1)
    print(json.dumps([{"ref": "refs/cfgms-lease/" + k, "object": {"sha": "abc"}}
                      for k in world.get("leases", [])]))
    sys.exit(0)
if "git/commits/" in text:
    print("lease holder=other-host exp=9999999999")
    sys.exit(0)
if "dependabot/alerts" in text:
    # the open Dependabot alerts (cfgms-tooling #193): --slurp gives one array of pages
    if world.get("dependabot_fails"):
        print("gh: HTTP 403", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(world.get("dependabot_pages", [[]])))
    sys.exit(0)
sys.exit(1)
'''

PQ_FAKE = r'''#!/usr/bin/env bash
# project-queue.sh stand-in: the board is the JSON file $FAKE_PQ_BOARD.
exec python3 - "$@" <<'PY'
import json, os, sys
path = os.environ["FAKE_PQ_BOARD"]
board = json.load(open(path))
cmd, args = sys.argv[1], sys.argv[2:]
if cmd == "list-by-status":
    print(json.dumps([i for i in board if i["status"] == args[0]]))
elif cmd == "get-item":
    hit = [i for i in board if i["item_id"] == args[0]]
    if not hit:
        sys.exit(3)
    print(json.dumps(hit[0]))
elif cmd == "update-field":
    for i in board:
        if i["item_id"] == args[0] and args[1] == "status":
            i["status"] = args[2]
    json.dump(board, open(path, "w"))
    print("OK")
else:
    print("OK")
PY
'''

def _patched(mod, attrs):
    for k, v in attrs.items():
        setattr(mod, k, v)
    return mod


OWNER = [("PREPARE", "gates_ok", "OWNER")]
SHA = "a" * 40
RED = {"state": "FAILURE", "contexts": {"nodes": [
    {"__typename": "CheckRun", "name": "unit-tests", "status": "COMPLETED", "conclusion": "FAILURE"}]}}


def _load_preflight():
    spec = importlib.util.spec_from_file_location("preflight", PREFLIGHT_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def item(n, status, title=None, pr=None):
    return {"item_id": f"PVTI_item{n}", "issue_num": n, "title": title or f"issue {n}",
            "status": status, "body": "", "fields": {"PR": pr} if pr else {}}


def pr_node(number, head, rollup=RED):
    return {"number": number, "title": f"pr {number}", "body": "", "isDraft": False,
            "headRefName": head, "mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED",
            "author": {"login": "dev"}, "headRefOid": SHA,
            "commits": {"nodes": [{"commit": {"committedDate": "2026-01-01T00:00:00Z",
                                              "statusCheckRollup": rollup}}]}}


class PreflightMain(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="pf-main-"))
        self.base = self.root / "runs"
        self.base.mkdir()
        (self.root / "bin").mkdir()
        gh = self.root / "bin" / "gh"
        gh.write_text(GH_FAKE)
        gh.chmod(0o755)
        pq = self.root / "project-queue.sh"
        pq.write_text(PQ_FAKE)
        pq.chmod(0o755)
        self.world_file = self.root / "world.json"
        self.board_file = self.root / "board.json"
        self.world = {"epics": [{"number": 7, "title": "epic 7"}],
                      "issues": {"7": {"title": "epic 7", "labels": ["epic"]}}}
        self.board = [item(7, "Ready", "epic 7")]
        self.code_health = {"ok": True, "skipped": False, "checks": {}}
        self.validators = []
        self.develop_record = {}
        self.head_runs = None
        self.old_env = dict(os.environ)
        for name in ("CFGMS_TEST_PIPELINE_HELPER", "CFGMS_OWNER_MAX_RUNS"):
            os.environ.pop(name, None)
        os.environ.update(
            PATH="%s%s%s" % (self.root / "bin", os.pathsep, os.environ["PATH"]),
            CFGMS_TEST_PROJECT_QUEUE=str(pq), CFGMS_FSM_RUNS_DIR=str(self.base),
            FAKE_GH_WORLD=str(self.world_file), FAKE_PQ_BOARD=str(self.board_file),
            PO_CACHE_DIR=str(self.root / "cache"),
            CFGMS_VALIDATOR_GATE_FILE=str(self.root / "no-validator-gate"),
            CFGMS_VALIDATOR_HOME=str(self.root / "validator-home"),
            CFGMS_TEST_COLLAB_PERM_MAP=json.dumps({"dev": "push"}))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        shutil.rmtree(self.root, ignore_errors=True)

    def make_run(self, epic, transitions=(), done=False, age=0.0, run_id=None, retry=None,
                 escalation=None):
        r = statemod.RunDir(run_id or f"epic-{epic}-a", base=self.base)
        params = {"mode": supervisor.EPIC_MODE, "epic": epic, "target": f"epic-{epic}",
                  "key": f"epic-{epic}", "item_id": f"PVTI_item{epic}"}
        if retry:
            params["retry"] = retry            # po-act.sh dispatch --epic ... --retry ...
        r.create(params)
        if escalation:                         # po-act.sh escalate (fsm/retry_rule.py)
            r.p("escalation.json").write_text(json.dumps(escalation))
        for frm, event, to in transitions:
            r.append("transition", frm=frm, event=event, to=to, kind="", reason="")
        if done:
            r.append("terminal_done", state=transitions[-1][2])
        if age:
            old = time.time() - age
            for f in ("run.json", "state.jsonl"):
                os.utime(r.p(f), (old, old))

    def run_main(self, capacity=None):
        self.world_file.write_text(json.dumps(self.world))
        self.board_file.write_text(json.dumps(self.board))
        pf = _load_preflight()
        pf.code_health_check = lambda: dict(self.code_health)      # no build of develop in a test
        # not this machine's memory
        pf.host_capacity = lambda: dict(capacity or {"available": None})
        pf.running_containers = lambda: []                         # not this machine's containers
        pf.running_validator_containers = lambda: list(self.validators)
        pf.validator_develop_record = lambda: dict(self.develop_record)  # not this host's validator
        pf.CVE_SWEEP_MARKER_PATH = self.root / "orc" / "cve-sweep-marker.json"  # not this host's marker
        if self.head_runs is not None:
            pf._head_workflow_runs = lambda sha: list(self.head_runs)
        self.pf = pf
        return pf.main()

    def board_status(self, n):
        return {i["issue_num"]: i["status"] for i in json.loads(self.board_file.read_text())}[n]

    def starts(self, out):
        return [(r["number"], r["action"], r["reason"]) for r in out["owner_start_recommendations"]]

    # --- F ---------------------------------------------------------------------
    def test_dispatch_blocked_is_in_the_cached_output(self):
        out = self.run_main()
        self.assertIs(out["dispatch_blocked"], False)
        self.assertEqual(self.starts(out), [(7, "start", "ready")])
        self.code_health = {"ok": False, "skipped": False, "checks": {"build": {"ok": False}}}
        out = self.run_main()
        self.assertIs(out["dispatch_blocked"], True)
        self.assertEqual(self.starts(out), [(7, "hold", "develop_broken")])
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.pf.write_output(out, "cache")
        cached = json.loads((self.root / "cache" / "preflight.json").read_text())
        self.assertIs(cached["dispatch_blocked"], True)            # po-act.sh state '.dispatch_blocked'
        self.assertIs(json.loads(printed.getvalue())["dispatch_blocked"], True)
        self.code_health = {"ok": False, "skipped": True, "skipped_reason": "no checkout"}
        self.assertIs(self.run_main()["dispatch_blocked"], False)

    def test_cve_signal_is_in_main_the_cached_output_and_the_summary(self):
        # cfgms-tooling #193: one open Dependabot alert and no marker: a sweep is due.
        self.world["dependabot_pages"] = [[{
            "number": 1, "state": "open", "created_at": "2026-12-17T08:30:00Z",
            "dependency": {"package": {"ecosystem": "go", "name": "golang.org/x/net"},
                           "manifest_path": "go.mod"},
            "security_advisory": {"ghsa_id": "GHSA-4v7x-pqxf-cx7m", "severity": "high"},
            "security_vulnerability": {"first_patched_version": {"identifier": "0.33.0"}}}]]
        out = self.run_main()
        signal = out["cve_signal"]
        self.assertEqual(set(signal), {"dependabot_open", "dependabot_newest_at", "needs_cve_sweep",
                                       "reasons", "summary", "dependabot_new_alerts",
                                       "dependabot_new_truncated"})
        # cfgms-tooling #201: the new alerts, with checked fields, for /orc
        new_alert = {"number": 1, "created_at": "2026-12-17T08:30:00Z", "ecosystem": "go",
                     "package": "golang.org/x/net", "manifest": "go.mod",
                     "ghsa": "GHSA-4v7x-pqxf-cx7m", "severity": "high", "patched": "0.33.0"}
        self.assertEqual(signal["dependabot_new_alerts"], [new_alert])
        self.assertIs(signal["dependabot_new_truncated"], False)
        self.assertEqual(signal["dependabot_open"], 1)
        self.assertEqual(signal["dependabot_newest_at"], "2026-12-17T08:30:00Z")
        self.assertIs(signal["needs_cve_sweep"], True)
        self.assertEqual(signal["reasons"], ["dependabot_new:2026-12-17T08:30:00Z"])
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.pf.write_output(out, "cache")
        cache_path = self.root / "cache" / "preflight.json"
        cached = json.loads(cache_path.read_text())
        self.assertEqual(cached["cve_signal"], signal)            # po-act.sh state '.cve_signal'
        self.assertEqual(cached["cve_signal"]["dependabot_new_alerts"], [new_alert])
        self.assertEqual(json.loads(printed.getvalue())["cve_signal"], signal)
        self.assertEqual(self.pf.build_summary(out, cache_path)["cve_signal"], signal)

        # The marker orc writes after a sweep: the same alert is no new signal.
        marker = self.root / "orc" / "cve-sweep-marker.json"
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps({"handled_scan_runs": [],
                                      "dependabot_seen_at": "2026-12-17T08:30:00Z"}))
        signal = self.run_main()["cve_signal"]
        self.assertIs(signal["needs_cve_sweep"], False)
        self.assertEqual(signal["summary"], "cve_signal: none (dependabot open 1)")

        # A failed alerts read: one degraded line, no sweep.
        self.world["dependabot_fails"] = True
        out = self.run_main()
        self.assertIsNone(out["cve_signal"]["dependabot_open"])
        self.assertIs(out["cve_signal"]["needs_cve_sweep"], False)
        self.assertEqual(len([r for r in out["degraded_reasons"]
                              if r.startswith("cve signal unreadable: dependabot")]), 1)

    def test_the_capacity_snapshot_reaches_the_owner_starts(self):
        """main() passes out["capacity"].free_slots to the owner starts: a
        new owner needs 1 launch slot plus the shared review reserve (its
        validator asks the review kind and may use the reserve)."""
        self.world["epics"] = [{"number": 7, "title": "epic 7"}, {"number": 8, "title": "epic 8"}]
        self.world["issues"]["8"] = {"title": "epic 8", "labels": ["epic"]}
        self.board = [item(7, "Ready", "epic 7"), item(8, "Ready", "epic 8")]
        out = self.run_main({"available": True, "can_launch": True, "free_slots": 1})
        self.assertEqual(self.starts(out), [(7, "start", "ready"), (8, "hold", "resources")])
        out = self.run_main({"available": True, "can_launch": True, "free_slots": 3})
        self.assertEqual(self.starts(out), [(7, "start", "ready"), (8, "start", "ready")])
        # an idle host with 1 raw slot and a reserve of 1: no owner (the
        # reserve stays free for a validator or reviewer); 2 raw slots: one
        # owner; 3 raw slots: two
        out = self.run_main({"available": True, "free_slots": 1, "raw_free_slots": 1, "review_reserve": 1})
        self.assertEqual(self.starts(out), [(7, "hold", "resources"), (8, "hold", "resources")])
        out = self.run_main({"available": True, "free_slots": 2, "raw_free_slots": 2, "review_reserve": 1})
        self.assertEqual(self.starts(out), [(7, "start", "ready"), (8, "hold", "resources")])
        out = self.run_main({"available": True, "free_slots": 3, "raw_free_slots": 3, "review_reserve": 1})
        self.assertEqual(self.starts(out), [(7, "start", "ready"), (8, "start", "ready")])
        out = self.run_main()                                      # no capacity data
        self.assertEqual(self.starts(out), [(7, "start", "ready"), (8, "start", "ready")])

    def test_a_plain_ready_issue_goes_to_an_owner_and_not_to_the_story_dispatch(self):
        """A feature or bug fix filed as a plain issue (no epic label, no
        parent) at Ready: an owner start of kind issue, a story-dispatch hold.
        A story under an epic stays in the story dispatch."""
        self.world["issues"]["44"] = {"title": "fix the thing", "labels": ["bug", "internal"]}
        self.world["issues"]["45"] = {"title": "story of 7", "parent": 7, "labels": ["internal"]}
        self.board += [item(44, "Ready", "fix the thing"), item(45, "Ready", "story of 7")]
        out = self.run_main()
        starts = {r["number"]: (r["kind"], r["action"], r["reason"]) for r in out["owner_start_recommendations"]}
        self.assertEqual(starts, {7: ("epic", "start", "ready"), 44: ("issue", "start", "ready")})
        self.assertEqual([r["command"] for r in out["owner_start_recommendations"] if r["number"] == 44],
                         ["po-act.sh dispatch --epic 44 --item-id PVTI_item44"])
        disp = {r["number"]: r for r in out["dispatch_recommendations"]}
        self.assertEqual(disp[44]["action"], "hold")
        self.assertTrue(disp[44].get("owner_path"))
        self.assertNotIn("owner_path", disp[45])
        self.assertEqual(out["owner_path_issues"], [44])
        # a host that cannot run a linux owner container (the Windows host):
        # no owner start for the plain issue, and its story routing as before
        os.environ["CFGMS_PO_HOST_CAPS"] = "windows"
        try:
            out = self.run_main()
        finally:
            os.environ.pop("CFGMS_PO_HOST_CAPS")
        self.assertNotIn(44, [r["number"] for r in out["owner_start_recommendations"]])
        self.assertNotIn("owner_path", {r["number"]: r for r in out["dispatch_recommendations"]}[44])
        # the parent read fails: held from both paths
        self.world["parents_fail"] = True
        out = self.run_main()
        starts = {r["number"]: (r["action"], r["reason"]) for r in out["owner_start_recommendations"]}
        self.assertEqual(starts[44], ("hold", "parent_unknown"))
        self.assertEqual(starts[45], ("hold", "parent_unknown"))
        disp = {r["number"]: r for r in out["dispatch_recommendations"]}
        self.assertTrue(disp[44].get("owner_path") and disp[45].get("owner_path"))

    def test_a_marked_private_draft_goes_to_an_owner_and_not_to_the_story_dispatch(self):
        """A Ready private draft (ADR-015 --defer, no issue number) with the
        owner-flow marker: an owner start of kind draft with the --draft
        command, a story-dispatch hold. An unmarked draft keeps its story
        dispatch; a private-security draft is held from both paths."""
        def draft(iid, body):
            return {"item_id": iid, "issue_num": None, "title": f"draft {iid}", "status": "Ready",
                    "body": body, "fields": {}}
        deps = "\n## Dependencies\nNone\n## Files In Scope\n- `scripts/x.sh`\n"
        self.board += [draft("PVTI_draftAA01", "<!-- owner-flow -->" + deps),
                       draft("PVTI_draftBB01", deps),
                       draft("PVTI_draftCC01", "<!-- owner-flow -->\n<!-- private-security-draft -->" + deps)]
        out = self.run_main()
        drafts = {r["item_id"]: (r["kind"], r["action"], r["reason"], r.get("command"))
                  for r in out["owner_start_recommendations"] if r["number"] is None}
        self.assertEqual(drafts, {
            "PVTI_draftAA01": ("draft", "start", "ready", "po-act.sh dispatch --draft PVTI_draftAA01"),
            "PVTI_draftCC01": ("draft", "hold", "private_security_draft", None)})
        self.assertEqual(out["owner_path_drafts"], ["PVTI_draftAA01", "PVTI_draftCC01"])
        disp = {r["item_id"]: r for r in out["dispatch_recommendations"] if r["number"] is None}
        self.assertEqual((disp["PVTI_draftAA01"]["action"], disp["PVTI_draftAA01"].get("owner_path")),
                         ("hold", True))
        self.assertEqual((disp["PVTI_draftCC01"]["action"], disp["PVTI_draftCC01"].get("owner_path")),
                         ("hold", True))
        self.assertNotIn("owner_path", disp["PVTI_draftBB01"])
        self.assertEqual(disp["PVTI_draftBB01"]["action"], "dispatch")
        # the board still holds three drafts: the preflight converted nothing
        self.assertEqual([i["issue_num"] for i in json.loads(self.board_file.read_text())
                          if i["item_id"].startswith("PVTI_draft")], [None, None, None])

    def test_a_private_item_is_listed_by_item_id_only(self):
        """A private item (the private-security-draft marker): no title or
        body anywhere in the output or the summary; `private_items` lists it
        by item ID, with `po-act.sh dispatch --private` when it is Ready and
        the reviewer side is there."""
        def draft(iid, status, body, title):
            return {"item_id": iid, "issue_num": None, "title": title, "status": status,
                    "body": body, "fields": {}}
        deps = "\n## Dependencies\nNone\n## Files In Scope\n- `scripts/x.sh`\n"
        mark = "<!-- private-security-draft -->\nBODY-SECRET-z3"
        self.board += [draft("PVTI_privAA01", "Ready", mark + deps, "TITLE-SECRET-a"),
                       draft("PVTI_privBB01", "In Progress", mark + deps, "TITLE-SECRET-b"),
                       draft("PVTI_privCC01", "Blocked", mark + deps, "TITLE-SECRET-c"),
                       draft("PVTI_privDD01", "Draft", mark + deps, "TITLE-SECRET-d"),
                       draft("PVTI_plainEE01", "Ready", deps, "plain draft title")]
        import contextlib
        import io
        for ready in (False, True):
            with self.subTest(review_ready=ready):
                buf = io.StringIO()
                pf_patch = {"private_review_ready": lambda *a, **k: ready}
                orig = _load_preflight
                globals()["_load_preflight"] = lambda: _patched(orig(), pf_patch)
                try:
                    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                        out = self.run_main()
                finally:
                    globals()["_load_preflight"] = orig
                text = json.dumps(out) + buf.getvalue()
                self.assertNotIn("TITLE-SECRET", text)
                self.assertNotIn("BODY-SECRET", text)
                self.assertIn("plain draft title", text)
                want_ready = ({"action": "start", "reason": "ready",
                               "command": "po-act.sh dispatch --private PVTI_privAA01"} if ready else
                              {"action": "hold", "reason": "private_review_not_ready"})
                self.assertEqual(out["private_items"], [
                    dict(item_id="PVTI_privAA01", status="Ready", **want_ready),
                    {"item_id": "PVTI_privBB01", "status": "In Progress", "action": "hold",
                     "reason": "not_ready"},
                    {"item_id": "PVTI_privCC01", "status": "Blocked", "action": "hold",
                     "reason": "not_ready"},
                    {"item_id": "PVTI_privDD01", "status": "Draft", "action": "hold",
                     "reason": "not_ready"}])
                disp = {r["item_id"]: r for r in out["dispatch_recommendations"] if r["number"] is None}
                self.assertEqual(disp["PVTI_privAA01"]["action"], "hold")

    def test_an_owner_start_waits_for_an_open_dependency_as_a_story_does(self):
        """Issue 44 lists 50 under Dependencies while 50 is still open (an
        owner builds it): no owner start for 44 until 50 is closed. A story
        with the same section is held the same way."""
        deps = "## Goal\nx\n\n## Dependencies\n- #50\n"
        self.world["issues"]["44"] = {"title": "fix", "labels": ["internal"], "body": deps}
        self.world["issues"]["45"] = {"title": "story", "parent": 7, "labels": ["internal"], "body": deps}
        self.world["issues"]["50"] = {"title": "the dependency", "labels": ["internal", "epic"]}
        self.board += [item(44, "Ready"), item(45, "Ready"), item(50, "In Progress")]
        out = self.run_main({"available": True, "free_slots": 0})
        starts = {r["number"]: r for r in out["owner_start_recommendations"]}
        self.assertEqual((starts[44]["action"], starts[44]["reason"], starts[44]["blocked_by"]),
                         ("hold", "dependency_open", [50]))       # not "resources"
        self.assertEqual(starts[7]["reason"], "resources")
        disp = {r["number"]: r for r in out["dispatch_recommendations"]}
        self.assertEqual(disp[45]["reason"], "deps not closed: #50(OPEN)")
        # 50 is closed: 44 starts
        self.world["issues"]["50"]["state"] = "CLOSED"
        out = self.run_main()
        starts = {r["number"]: (r["action"], r["reason"]) for r in out["owner_start_recommendations"]}
        self.assertEqual(starts[44], ("start", "ready"))
        # the dependency state cannot be read (50 is no issue and no PR): held, never started
        self.world["issues"].pop("50")
        out = self.run_main()
        starts = {r["number"]: (r["action"], r["reason"]) for r in out["owner_start_recommendations"]}
        self.assertEqual(starts[44], ("hold", "dependency_unknown"))

    def test_a_file_conflict_dependency_does_not_hold_the_owner_and_is_shown(self):
        self.world["issues"]["44"] = {"title": "fix", "labels": ["internal"],
                                      "body": "## Dependencies\n- #50 — file-conflict: both edit `a.go`\n"}
        self.world["issues"]["50"] = {"title": "the other", "labels": ["internal", "epic"]}
        self.board += [item(44, "Ready"), item(50, "In Progress")]
        out = self.run_main()
        (rec,) = [r for r in out["owner_start_recommendations"] if r["number"] == 44]
        self.assertEqual((rec["action"], rec["reason"], rec["file_overlap_with"]), ("start", "ready", [50]))

    def test_a_file_conflict_dependency_of_unknown_state_does_not_hold_the_owner(self):
        # #77 exists nowhere: its state is UNKNOWN
        self.world["issues"]["44"] = {"title": "fix", "labels": ["internal"],
                                      "body": "## Dependencies\n- #77 — file-conflict: both edit `a.go`\n"}
        self.board += [item(44, "Ready")]
        out = self.run_main()
        (rec,) = [r for r in out["owner_start_recommendations"] if r["number"] == 44]
        self.assertEqual((rec["action"], rec["reason"], rec["file_overlap_with"]), ("start", "ready", [77]))

    def test_two_ready_issues_that_need_each_other_are_both_held_as_a_cycle(self):
        self.world["issues"]["44"] = {"title": "a", "labels": ["internal"], "body": "## Dependencies\n- #46\n"}
        self.world["issues"]["46"] = {"title": "b", "labels": ["internal"], "body": "## Dependencies\n- #44\n"}
        self.board += [item(44, "Ready"), item(46, "Ready")]
        out = self.run_main()
        starts = {r["number"]: (r["action"], r["reason"], r.get("cycle"))
                  for r in out["owner_start_recommendations"]}
        self.assertEqual(starts[44], ("hold", "dependency_cycle", [44, 46, 44]))
        self.assertEqual(starts[46], ("hold", "dependency_cycle", [46, 44, 46]))

    def test_a_ready_epic_is_held_from_the_story_dispatch_and_offered_to_an_owner(self):
        out = self.run_main()
        self.assertEqual([(r["number"], r["action"]) for r in out["dispatch_recommendations"]],
                         [(7, "hold")])
        self.assertEqual(out["owner_start_recommendations"][0]["command"],
                         "po-act.sh dispatch --epic 7 --item-id PVTI_item7")
        self.assertEqual(out["owner_attention"], [])

    # --- G: an epic item at In Progress ----------------------------------------------
    def test_an_epic_item_in_progress_is_not_stalled_and_is_not_set_done_by_a_merged_slice(self):
        """The owner run set the epic item to In Progress. A slice merged, and
        somebody put its number in the item's PR field. Story 8 is In Progress
        with a merged pull request; story 9 is In Progress with nothing."""
        # no `epic` label in the issue batch: the open-epic list alone must do
        self.world["issues"] = {"7": {"title": "epic 7", "labels": []},
                                "8": {"title": "story 8", "state": "CLOSED"},   # its merge closed it
                                "9": {"title": "story 9"}}
        self.world["pr_states"] = {"55": "MERGED", "56": "MERGED"}
        self.board = [item(7, "In Progress", "epic 7", pr=55), item(8, "In Progress", pr=56),
                      item(9, "In Progress")]
        out = self.run_main()
        self.assertEqual(self.board_status(7), "In Progress")      # the epic audit decides
        self.assertEqual(self.board_status(8), "Done")             # a story still closes
        self.assertEqual(out["done_on_merge_count"], 1)
        self.assertEqual(sorted(s["number"] for s in out["stalled_dispatches"]), [9])
        self.assertEqual(self.starts(out), [(7, "hold", "not_ready")])
        # nobody works on epic 7 and nothing would say so
        self.assertEqual(out["owner_attention"], [{
            "number": 7, "run_id": None, "run_status": None, "run_state": None,
            "why": "the project item is In Progress and no owner run is active"}])

    def test_no_item_is_set_done_when_the_open_epics_are_not_known(self):
        self.world["overview_fails"] = True
        self.world["pr_states"] = {"55": "MERGED", "56": "MERGED"}
        self.board = [item(7, "In Progress", "epic 7", pr=55), item(8, "In Progress", pr=56)]
        out = self.run_main()
        self.assertEqual((self.board_status(7), self.board_status(8)), ("In Progress", "In Progress"))
        self.assertTrue([r for r in out["degraded_reasons"] if "no item is set Done this cycle" in r])

    def test_an_epic_in_progress_with_an_active_run_or_a_lease_needs_no_attention(self):
        self.board = [item(7, "In Progress", "epic 7")]
        self.make_run(7, OWNER, age=3600)                          # crashed: resumable, still held
        out = self.run_main()
        self.assertEqual((out["owner_attention"], self.starts(out)), ([], []))
        shutil.rmtree(self.base / "epic-7-a")
        self.world["leases"] = ["epic-7"]                          # another host builds it
        out = self.run_main()
        self.assertEqual((out["owner_attention"], self.starts(out)), ([], []))

    def test_an_epic_whose_run_ended_in_report_waits_for_the_audit(self):
        self.board = [item(7, "In Progress", "epic 7")]
        self.make_run(7, OWNER + [("OWNER", "done", "REPORT")], done=True)
        out = self.run_main()
        self.assertEqual([d["number"] for d in out["epics_audit_due"]], [7])
        self.assertEqual(out["owner_attention"], [])
        self.assertEqual(self.starts(out), [(7, "hold", "not_ready")])

    # --- the audit marker ends the audit-due signal (cfgms-tooling issue 68) -----
    def audited_world(self, *comments):
        """Epic 7: its run epic-7-a ended in REPORT, the audit found it
        incomplete, and a person set the item to Ready for a new run. The
        epic has `comments` ([(authorAssociation, body)])."""
        self.board = [item(7, "Ready", "epic 7")]
        self.make_run(7, OWNER + [("OWNER", "done", "REPORT")], done=True)
        self.world["comments"] = {"7": [{"authorAssociation": a, "body": b} for a, b in comments]}

    @staticmethod
    def marker(run_id, verdict="INCOMPLETE"):
        return f"<!-- cfgms-owner-epic-audit run={run_id} verdict={verdict} -->\n- a gap"

    def marker_reasons(self, out):
        return [r for r in out["degraded_reasons"] if "epic audit markers" in r]

    def test_no_marker_the_audit_is_due(self):
        self.audited_world(("OWNER", "a comment with no marker"))
        out = self.run_main()
        self.assertEqual([d["number"] for d in out["epics_audit_due"]], [7])
        self.assertEqual(self.marker_reasons(out), [])

    def test_a_trusted_marker_for_this_run_ends_the_audit_and_the_epic_can_start(self):
        for assoc in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(assoc=assoc):
                self.audited_world(("NONE", "hello"), (assoc, self.marker("epic-7-a")))
                out = self.run_main()
                self.assertEqual(out["epics_audit_due"], [])
                self.assertEqual(self.starts(out), [(7, "start", "ready")])
                self.assertEqual(self.marker_reasons(out), [])
                # the other lists are as before: the epic is not offered for decomposition
                self.assertEqual([e["number"] for e in out["epics_owner_run"]], [7])
                shutil.rmtree(self.base / "epic-7-a")

    def test_a_marker_for_an_older_run_leaves_the_audit_due(self):
        self.audited_world(("OWNER", self.marker("epic-7-0")))
        out = self.run_main()
        self.assertEqual([d["number"] for d in out["epics_audit_due"]], [7])

    def test_a_marker_for_a_longer_run_id_is_no_marker_for_this_run(self):
        """`run=<id>` matches the whole run id: epic-7-a is a prefix of
        epic-7-ab and of epic-7-a.2, which are other runs."""
        self.audited_world(("OWNER", self.marker("epic-7-ab")), ("OWNER", self.marker("epic-7-a.2")))
        out = self.run_main()
        self.assertEqual([d["number"] for d in out["epics_audit_due"]], [7])

    def test_a_marker_of_an_untrusted_author_leaves_the_audit_due(self):
        for assoc in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", None):
            with self.subTest(assoc=assoc):
                self.audited_world((assoc, self.marker("epic-7-a")),
                                   (assoc, "```\n" + self.marker("epic-7-a") + "\n```"))
                out = self.run_main()
                self.assertEqual([d["number"] for d in out["epics_audit_due"]], [7])
                shutil.rmtree(self.base / "epic-7-a")

    def test_a_trusted_marker_inside_a_code_block_counts(self):
        """The rule: the author decides, not where the marker is in the body."""
        self.audited_world(("MEMBER", "The audit:\n```\n" + self.marker("epic-7-a") + "\n```"))
        out = self.run_main()
        self.assertEqual(out["epics_audit_due"], [])

    def test_unreadable_comments_leave_the_audit_due_and_say_why(self):
        self.audited_world(("OWNER", self.marker("epic-7-a")))
        self.world["comments_fail"] = True
        out = self.run_main()
        self.assertEqual([d["number"] for d in out["epics_audit_due"]], [7])
        (reason,) = self.marker_reasons(out)
        self.assertIn("#7", reason)
        self.assertIn("stays in epics_audit_due", reason)
        self.assertTrue(out["degraded"])

    # --- G: a run that ended -----------------------------------------------------
    def test_a_failed_run_blocks_and_ready_after_it_asks_for_a_new_run(self):
        # a failed run waits for orc's diagnosis: not a person's item
        # (test-preflight-owner-retry.py)
        self.make_run(7, OWNER + [("OWNER", "failed", "FAILED")], done=True, age=10)
        self.board = [item(7, "Blocked", "epic 7")]                # the run set it
        out = self.run_main()
        self.assertEqual(self.starts(out), [(7, "diagnose", "failed_needs_diagnosis")])
        self.assertEqual(out["owner_attention"], [])
        # orc escalated it: a person's item, with the reason
        self.make_run(7, OWNER + [("OWNER", "failed", "FAILED")], done=True, run_id="epic-7-b",
                      retry={"kind": "flake", "diagnosis": "x" * 20, "change": "",
                                    "note_sha256": "", "prior_run_id": "epic-7-a"},
                      escalation={"reason": "unexplained", "detail": "the owner log ends mid-turn"})
        out = self.run_main()
        self.assertEqual(self.starts(out), [(7, "hold", "escalated")])
        self.assertEqual([(a["number"], a["run_id"], a["run_status"], a["run_state"])
                          for a in out["owner_attention"]], [(7, "epic-7-b", "done", "FAILED")])
        self.assertIn("escalated by orc (unexplained)", out["owner_attention"][0]["why"])
        # the other lists are as before: the ended run keeps the epic from the Planning Team
        self.assertEqual([e["number"] for e in out["epics_owner_run"]], [7])
        self.assertEqual(out["epics_undecomposed"], [])

        self.board = [item(7, "Ready", "epic 7")]                  # a person asks for a new run
        out = self.run_main()
        self.assertEqual(self.starts(out), [(7, "start", "ready")])
        self.assertEqual([e["number"] for e in out["epics_owner_run"]], [7])
        self.assertEqual(out["epics_undecomposed"], [])

    def test_a_run_that_failed_before_its_gates_is_in_the_attention_list(self):
        self.make_run(7, [("PREPARE", "error", "FAILED")], done=True)
        out = self.run_main()
        self.assertEqual([(a["number"], a["run_state"]) for a in out["owner_attention"]], [(7, "FAILED")])
        self.assertEqual(self.starts(out), [(7, "start", "ready")])   # no gate passed: nothing holds it

    def test_a_refused_run_that_did_not_record_a_deferral_is_not_in_the_attention_list(self):
        """A run dir from before the record: not known, not listed."""
        self.make_run(7, [("PREPARE", "gate_refused", "REFUSED")], done=True)
        out = self.run_main()
        self.assertEqual(out["owner_attention"], [])
        self.assertEqual(self.starts(out), [(7, "start", "ready")])

    def test_a_refusal_that_is_not_a_deferral_is_in_the_attention_list(self):
        r = statemod.RunDir("epic-7-a", base=self.base)
        r.create({"mode": supervisor.EPIC_MODE, "epic": 7, "target": "epic-7", "key": "epic-7",
                  "item_id": "PVTI_item7"})
        r.append("note", refused_deferred=False)
        r.append("transition", frm="PREPARE", event="gate_refused", to="REFUSED", kind="",
                 reason="base_branch_missing")
        r.append("terminal_done", state="REFUSED")
        out = self.run_main()
        self.assertEqual([(a["number"], a["run_state"]) for a in out["owner_attention"]], [(7, "REFUSED")])
        self.assertIn("refused (base_branch_missing)", out["owner_attention"][0]["why"])
        self.assertEqual(self.starts(out), [(7, "start", "ready")])     # still offered: a person decides

    def test_attention_for_refused_and_deferred_rows(self):
        pf = _load_preflight()
        out = {"epics_open": [{"number": n} for n in range(1, 7)], "epics_undecomposed": [],
               "epics_owner_run": [], "epics_audit_due": [], "pipeline_state": {"in_progress": []}}

        def row(n, created, deferred, reason="capacity:full"):
            return {"mode": "epic", "key": f"epic-{n}", "run_id": f"epic-{n}-{created}", "status": "done",
                    "state": "REFUSED", "reason": reason, "created": created, "refused_deferred": deferred}
        rows = [row(1, 1, False, "item_mismatch"),                         # refused: listed
                row(2, 1, True),                                           # one deferral: not
                row(3, 1, True), row(3, 2, True), row(3, 3, True),         # 3 the same: listed
                row(4, 1, True), row(4, 2, True, "lease_held"), row(4, 3, True),   # not the same
                row(5, 1, False, "item_mismatch"), row(5, 2, True),        # the last is a deferral
                row(6, 1, None)]                                           # not recorded: not known
        got = pf.compute_owner_attention(out, rows, [])
        self.assertEqual([(a["number"], a["run_id"]) for a in got], [(1, "epic-1-1"), (3, "epic-3-3")])
        self.assertIn("the last 3 runs were deferred for the same reason (capacity:full)", got[1]["why"])

    def test_a_closed_epic_is_not_in_the_attention_list(self):
        self.make_run(8, OWNER + [("OWNER", "failed", "FAILED")], done=True)   # epic 8 is not open
        self.assertEqual(self.run_main()["owner_attention"], [])

    def test_an_abandoned_run_is_in_the_attention_list(self):
        self.board = [item(7, "In Progress", "epic 7")]
        self.make_run(7, OWNER, age=3600)
        statemod.RunDir("epic-7-a", base=self.base).append("abandoned", reason="by_hand")
        out = self.run_main()
        self.assertEqual([(a["number"], a["run_status"]) for a in out["owner_attention"]],
                         [(7, "abandoned")])
        self.assertIn("the run was abandoned (by_hand)", out["owner_attention"][0]["why"])

    def test_in_progress_with_holders_not_known_is_not_called_unattended(self):
        self.board = [item(7, "In Progress", "epic 7")]
        self.world["leases_fail"] = True                            # another host can hold it
        out = self.run_main()
        self.assertEqual(out["owner_attention"], [])
        self.assertTrue([r for r in out["degraded_reasons"] if "lease-list unavailable" in r])

    def test_attention_for_run_rows_by_status(self):
        """Row shapes that are hard to make with real run dirs (a hung run
        holds its lock and gives no heartbeat)."""
        pf = _load_preflight()
        out = {"epics_open": [{"number": n} for n in (1, 2, 3, 4, 5)], "epics_undecomposed": [],
               "epics_owner_run": [], "epics_audit_due": [], "pipeline_state": {"in_progress": []}}
        row = lambda n, status, state, created=1: {
            "mode": "epic", "key": f"epic-{n}", "run_id": f"epic-{n}-a", "status": status,
            "state": state, "reason": "why", "created": created}
        rows = [row(1, "hung", "OWNER"), row(2, "live", "OWNER"), row(3, "crashed", "OWNER"),
                row(4, "done", "REPORT"), row(5, "done", "FAILED", created=1),
                row(5, "starting", "PREPARE", created=2),          # a new run after the failed one
                # a story run with the number of an epic is not that epic's run
                {"mode": "issue", "key": "story-3", "target": "3", "status": "hung", "state": "AGENT",
                 "created": 9}]
        got = pf.compute_owner_attention(out, rows, [])
        self.assertEqual([(a["number"], a["run_status"]) for a in got], [(1, "hung")])
        self.assertIn("hung", got[0]["why"])

    def test_epic_numbers_come_from_the_label_and_from_the_open_epic_list(self):
        pf = _load_preflight()
        self.assertEqual(pf.epic_item_numbers(
            [{"number": 5, "is_epic": True}, {"number": 6, "is_epic": False}, {"number": None, "is_epic": True}],
            [{"number": 7}]), {5, 7})
        self.assertEqual(pf.epic_item_numbers([], []), set())

    def test_the_summary_counts_the_attention_list(self):
        self.make_run(7, OWNER + [("OWNER", "failed", "FAILED")], done=True,
                      escalation={"reason": "needs_decision", "detail": "a design choice is open"})
        self.board = [item(7, "Blocked", "epic 7")]
        out = self.run_main()
        summary = self.pf.build_summary(out, "x")
        self.assertEqual(summary["counts"]["owner_attention_epics"], 1)
        self.assertEqual(summary["owner_attention"], out["owner_attention"])

    # --- H, I, K: pull requests ------------------------------------------------------
    def review(self, out):
        return {r["pr"]: r for r in out["review_recommendations"]}

    def test_the_pull_requests_of_a_blocked_item_are_fenced(self):
        self.world["issues"]["8"] = {"title": "story 8"}
        self.world["prs"] = [pr_node(55, "feature/epic-7-slice-1"), pr_node(56, "feature/story-8-agent")]
        self.board = [item(7, "Blocked", "epic 7"), item(8, "Blocked")]
        recs = self.review(self.run_main())
        self.assertEqual((recs[55]["action"], recs[55]["epic"], recs[55]["slice"]), ("skip", 7, 1))
        self.assertIn("the epic's project item is Blocked", recs[55]["reason"])
        self.assertIn("it needs a person: set the item to Ready for a new owner run, or merge or close "
                      "this pull request by hand", recs[55]["reason"])
        self.assertEqual(recs[56]["action"], "skip")
        self.assertIn("linked story has project status Blocked", recs[56]["reason"])

        self.board = [item(7, "In Progress", "epic 7"), item(8, "In Progress")]
        recs = self.review(self.run_main())
        self.assertNotIn("Blocked", recs[55]["reason"])
        self.assertNotIn("Blocked", recs[56]["reason"])

    def test_validator_recommendations(self):
        # DESIGN.md §7.1: a head with no validator status gets validate_head;
        # the base-branch tip waits while a head waits
        self.world["prs"] = [pr_node(56, "feature/story-8-agent")]
        self.world["issues"]["8"] = {"title": "story 8"}
        self.code_health = {"ok": True, "skipped": False, "checks": {}, "develop_sha": "d" * 40}
        out = self.run_main(capacity={"available": True})
        self.assertEqual([(r["action"], r.get("pr"), r.get("head")) for r in out["validator_recommendations"]],
                         [("validate_head", 56, SHA)])
        self.assertEqual(out["prs_open"][0]["validator_status"]["state"], "none")
        self.assertFalse(out["validator_gate_live"])
        # no PR head waiting and a free slot: the tip
        self.world["prs"] = []
        out = self.run_main(capacity={"available": True})
        self.assertEqual([(r["action"], r.get("sha")) for r in out["validator_recommendations"]],
                         [("validate_develop", "d" * 40)])
        # a failed tip: reported only while the gate is off
        self.develop_record = {"sha": "d" * 40, "verdict": "fail"}
        out = self.run_main(capacity={"available": True})
        self.assertFalse(out["dispatch_blocked"])
        self.assertTrue(any("validator: make test-agent-complete failed" in r for r in out["degraded_reasons"]))
        os.environ["CFGMS_VALIDATOR_GATE"] = "1"
        out = self.run_main(capacity={"available": True})
        self.assertTrue(out["dispatch_blocked"])
        self.assertFalse(out["code_health"]["checks"]["validator"]["ok"])

    def test_gate_live_a_long_pending_validator_is_not_stuck_ci(self):
        # S7a: the stuck-CI check reads the verdict without the validator
        green = {"__typename": "CheckRun", "name": "unit-tests", "status": "COMPLETED",
                 "conclusion": "SUCCESS", "startedAt": "2026-01-01T00:00:00Z"}
        pending = {"__typename": "StatusContext", "context": "validator", "state": "PENDING",
                   "createdAt": "2026-01-01T00:00:00Z"}
        rollup = {"state": "PENDING", "contexts": {"pageInfo": {"hasNextPage": False},
                                                   "nodes": [green, pending]}}
        self.world["issues"]["8"] = {"title": "story 8"}
        self.world["prs"] = [pr_node(56, "feature/story-8-agent", rollup=rollup)]
        self.head_runs = [{"id": 1, "name": "CI", "status": "completed", "conclusion": "success",
                           "run_attempt": 1, "updated_at": "2026-01-01T00:10:00Z"}]
        os.environ["CFGMS_VALIDATOR_GATE"] = "1"
        out = self.run_main()
        pr = out["prs_open"][0]
        self.assertEqual(pr["ci_summary"]["overall"], "pending", "gate live: the validator holds the PR")
        self.assertIsNone(pr["ci_stuck"], "a long validator run is not a stuck workflow")
        self.assertNotEqual(self.review(out)[56]["action"], "ci_stuck")

    def test_a_slice_with_no_active_owner_run_needs_a_person(self):
        self.world["prs"] = [pr_node(55, "feature/epic-7-slice-1")]
        self.board = [item(7, "In Progress", "epic 7")]
        rec = self.review(self.run_main())[55]
        self.assertEqual(rec["action"], "skip")
        self.assertIn("checks failed — no owner run is active for this epic — nothing wakes the owner "
                      "for this: it needs a person", rec["reason"])
        self.assertNotIn("supervisor wakes", rec["reason"])

        self.make_run(7, OWNER, age=3600)                          # a run that is not ended
        rec = self.review(self.run_main())[55]
        self.assertIn("checks failed — the epic run's supervisor wakes the owner", rec["reason"])
        shutil.rmtree(self.base / "epic-7-a")

        self.world["leases"] = ["epic-7"]                          # the run is on another host
        rec = self.review(self.run_main())[55]
        self.assertIn("the epic run's supervisor wakes the owner", rec["reason"])

        self.world["leases"] = ["epic-8"]                          # a lease of another epic
        rec = self.review(self.run_main())[55]
        self.assertIn("no owner run is active for this epic", rec["reason"])

    def test_a_rollup_not_read_to_its_last_page_is_pending_and_never_stuck(self):
        """The first rollup page is all green but says hasNextPage, and the
        page read fails (this fake gh answers no page query): CI is scored
        pending, never green, and no rebase or re-run is proposed on it."""
        green_page = {"state": "PENDING", "contexts": {
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
            "nodes": [{"__typename": "CheckRun", "name": f"job-{i}", "status": "COMPLETED",
                       "conclusion": "SUCCESS"} for i in range(100)]}}
        node = pr_node(57, "feature/story-9-agent", rollup=green_page)
        node["commits"]["nodes"][0]["commit"]["oid"] = SHA
        self.world["prs"] = [node]
        out = self.run_main()
        pr = [p for p in out["prs_open"] if p["pr"] == 57][0]
        self.assertEqual(pr["ci_summary"]["overall"], "pending")
        self.assertTrue(pr["ci_summary"]["incomplete"])
        self.assertIsNone(pr.get("ci_stuck"))
        self.assertTrue([r for r in out["degraded_reasons"]
                         if "status check rollup for PR #57 not fully read" in r])

    def test_an_adr_publish_body_reaches_no_build_path(self):
        """Issue #101: an issue or draft whose body holds an adr-publish
        marker gets no owner start, no story dispatch and does not reach
        the Draft drain (pipeline_state.drafts); each one is listed in
        adr_publish_held with reason adr_publish_issue. A Draft body that
        cannot be read is held too (adr_publish_unknown)."""
        adr = ('Text.\n<!-- adr-publish begin path="docs/architecture/decisions/041-x.md" -->\n'
               "# ADR-041: X\n<!-- adr-publish end -->\n")
        deps = "\n## Dependencies\nNone\n## Files In Scope\n- `scripts/x.sh`\n"

        def draft(iid, status, body):
            return {"item_id": iid, "issue_num": None, "title": f"draft {iid}", "status": status,
                    "body": body, "fields": {}}
        self.world["epics"] = [{"number": 7, "title": "epic 7"}]
        self.world["issues"].update({
            "7": {"title": "epic 7", "labels": ["epic"], "body": adr},                 # an epic
            "44": {"title": "adr issue", "labels": ["internal"], "body": adr + deps},  # a plain issue
            "45": {"title": "a fix", "labels": ["internal", "bug"], "body": deps},
            "46": {"title": "adr at Draft", "labels": ["internal"], "body": "<!--ADR-PUBLISH end -->"},
            "47": {"title": "a story at Draft", "labels": ["internal"], "body": deps}})
        self.board = [item(7, "Ready", "epic 7"), item(44, "Ready", "adr issue"),
                      item(45, "Ready", "a fix"), item(46, "Draft", "adr at Draft"),
                      item(47, "Draft", "a story at Draft"),
                      draft("PVTI_draftAD01", "Ready", "<!-- owner-flow -->\n" + adr + deps),
                      draft("PVTI_draftAD02", "Draft", adr),
                      draft("PVTI_draftOK02", "Draft", deps)]
        out = self.run_main()
        starts = {(r["number"], r["item_id"]): (r["action"], r["reason"])
                  for r in out["owner_start_recommendations"]}
        self.assertEqual(starts[(7, "PVTI_item7")], ("hold", "adr_publish_issue"))
        self.assertEqual(starts[(44, "PVTI_item44")], ("hold", "adr_publish_issue"))
        self.assertEqual(starts[(None, "PVTI_draftAD01")], ("hold", "adr_publish_issue"))
        self.assertEqual(starts[(45, "PVTI_item45")], ("start", "ready"))
        disp = {(r["number"], r["item_id"]): r for r in out["dispatch_recommendations"]}
        for key in ((44, "PVTI_item44"), (None, "PVTI_draftAD01")):
            self.assertEqual(disp[key]["action"], "hold")
            self.assertTrue(disp[key].get("adr_publish"))
            self.assertTrue(disp[key]["reason"].startswith("adr_publish_issue:"))
        self.assertNotIn("adr_publish", disp[(45, "PVTI_item45")])
        self.assertEqual(sorted((d["number"] or 0, d["item_id"]) for d in out["pipeline_state"]["drafts"]),
                         [(0, "PVTI_draftOK02"), (47, "PVTI_item47")])
        held = sorted((d["status"], d["number"] or 0, d["item_id"], d["reason"]) for d in out["adr_publish_held"])
        self.assertEqual(held, [
            ("Draft", 0, "PVTI_draftAD02", "adr_publish_issue"),
            ("Draft", 46, "PVTI_item46", "adr_publish_issue"),
            ("Ready", 0, "PVTI_draftAD01", "adr_publish_issue"),
            ("Ready", 7, "PVTI_item7", "adr_publish_issue"),
            ("Ready", 44, "PVTI_item44", "adr_publish_issue")])
        # a Draft body that cannot be read is held, not passed to the drain
        del self.world["issues"]["47"]
        out = self.run_main()
        self.assertEqual([d["item_id"] for d in out["pipeline_state"]["drafts"]], ["PVTI_draftOK02"])
        self.assertIn(("PVTI_item47", "adr_publish_unknown"),
                      [(d["item_id"], d["reason"]) for d in out["adr_publish_held"]])

    def test_only_a_line_that_starts_with_the_marker_holds(self):
        """Issue #104 item 1: a body that quotes the marker inside a line (a
        story about the adr-publish tooling) is not held; a line that starts
        with the marker, after optional spaces or tabs, is."""
        hold = _load_preflight().adr_publish_hold
        for body in ('<!-- adr-publish begin path="docs/architecture/decisions/041-x.md" -->\n',
                     'Text.\n  <!-- adr-publish end -->\n',
                     'Text.\r\n\t<!--ADR-PUBLISH begin -->\r\n',
                     'Text.\n<!--   adr-publish'):
            with self.subTest(body=body):
                self.assertEqual(hold(body), "adr_publish_issue")
        for body in ("Make file-adr refuse a body without `<!-- adr-publish begin` lines.\n",
                     "- quote: <!-- adr-publish end -->\n",
                     "> <!-- adr-publish begin -->\n",
                     "", None):
            with self.subTest(body=body):
                self.assertIsNone(hold(body))

    def test_a_story_that_quotes_the_marker_is_not_held(self):
        """Issue #104 item 1: a Ready story and a Draft that only quote the
        marker inside a line reach their usual paths, not adr_publish_held."""
        quote = ("Make file-adr check the `<!-- adr-publish begin path=... -->` line.\n"
                 "\n## Dependencies\nNone\n## Files In Scope\n- `scripts/x.sh`\n")
        self.world["issues"].update({
            "48": {"title": "story about adr-publish", "labels": ["internal", "story"], "body": quote},
            "49": {"title": "draft about adr-publish", "labels": ["internal"], "body": quote}})
        self.board = [item(48, "Ready", "story about adr-publish"),
                      item(49, "Draft", "draft about adr-publish")]
        out = self.run_main()
        self.assertEqual(out["adr_publish_held"], [])
        self.assertEqual([d["number"] for d in out["pipeline_state"]["drafts"]], [49])
        disp = {r["number"]: r for r in out["dispatch_recommendations"]}
        self.assertNotIn("adr_publish", disp[48])

    def test_the_summary_shows_the_adr_publish_holds(self):
        """Issue #104 item 1: the summary that /orc reads lists every
        adr-publish hold and counts them, so a hold is never silent."""
        adr = ('<!-- adr-publish begin path="docs/architecture/decisions/041-x.md" -->\n'
               "# ADR-041: X\n<!-- adr-publish end -->\n")
        self.world["issues"].update({
            "46": {"title": "adr at Draft", "labels": ["internal"], "body": adr}})
        self.board = [item(46, "Draft", "adr at Draft"), item(47, "Draft", "unread body")]
        out = self.run_main()
        summary = self.pf.build_summary(out, "x")
        self.assertEqual(summary["adr_publish_held"], out["adr_publish_held"])
        self.assertEqual(sorted((d["item_id"], d["reason"]) for d in summary["adr_publish_held"]),
                         [("PVTI_item46", "adr_publish_issue"), ("PVTI_item47", "adr_publish_unknown")])
        self.assertEqual(summary["counts"]["adr_publish_held"], 2)
        self.assertEqual(self.pf.build_summary({**out, "adr_publish_held": []}, "x")["counts"]["adr_publish_held"], 0)


if __name__ == "__main__":
    unittest.main()
