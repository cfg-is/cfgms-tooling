#!/usr/bin/env python3
"""
Tests: the parts of `po-act.sh dispatch --private <ITEM_ID>` below po-act
(EPIC-DESIGN.md §9a):

- fsm/workkey.py and lib/private-range.sh agree on which lease key and which
  argument is refused (an item ID, a number of the private key range);
- private_start.py check / runs / pick / verify, and that no line it prints
  holds the item's title or body;
- project-queue.sh get-work-key / set-work-key / list-work-keys against a
  stand-in gh: exit 4 and nothing written when the board has no WorkKey
  text field; the value read, written and listed; no title in the list.

No network: a stand-in `gh` on PATH answers the GraphQL calls from a JSON
state file. The real project-queue.sh runs from a copy at
<tmp repo>/.claude/tooling/scripts/ in a fresh `git init` repository.

Run: python3 scripts/tests/test-private-start.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
sys.path.insert(0, os.path.join(SRC, "fsm"))
import workkey  # noqa: E402

START = os.path.join(SRC, "private_start.py")
RANGE = os.path.join(SRC, "lib", "private-range.sh")
ITEM = "PVTI_privitem01"
OTHER = "PVTI_privitem02"
TITLE = "TITLE-SECRET-q7"
BODY = "<!-- private-security-draft -->\nBODY-SECRET-z3\n## Dependencies\nNone\n"


def start(*args, stdin="", env=None):
    r = subprocess.run([sys.executable, START, *args], input=stdin, capture_output=True,
                       text=True, timeout=60, env=env)
    return r.returncode, r.stdout.strip()


def bash_range(fn, *args):
    r = subprocess.run(["bash", "-c", f'source "{RANGE}"; {fn} "$@"', "x", *args],
                       capture_output=True, text=True, timeout=30)
    return r.returncode, r.stdout.strip()


class RangeAgreement(unittest.TestCase):
    KEYS = ["story-PVTI_lADOabc", "draft-pvti_x", "w-913856925", "epic-913856925",
            "epic-999999998", "epic-900000000", "pr-913856925-x", "x913856925y",
            "epic-899999999", "epic-999999999", "w-k7m2q7xa", "story-xjzrwv6aqfn5gg2jo",
            "epic-9138569250", "sha-1234567890abc", "pr-42", "sweep",
            "branch-feature-run-912345678", "branch-feature-PVTI_x", "xbranch-912345678"]

    def test_lease_keys(self):
        for k in self.KEYS:
            with self.subTest(key=k):
                py = workkey.lease_key_refused(k)
                rc, why = bash_range("private_lease_key_refused", k)
                self.assertEqual(py, why if rc == 0 else None)

    def test_the_expected_refusals(self):
        self.assertEqual(workkey.lease_key_refused("story-PVTI_lADOabc"), "item_id")
        self.assertEqual(workkey.lease_key_refused("w-913856925"), "private_number")
        self.assertEqual(workkey.lease_key_refused("x913856925y"), "private_number")
        self.assertIsNone(workkey.lease_key_refused("epic-899999999"))
        self.assertIsNone(workkey.lease_key_refused("epic-9138569250"))
        # a branch run's key: the branch name is public already
        self.assertIsNone(workkey.lease_key_refused("branch-feature-run-912345678"))
        self.assertEqual(workkey.lease_key_refused("branch-feature-PVTI_x"), "item_id")
        self.assertEqual(workkey.lease_key_refused("xbranch-912345678"), "private_number")

    def test_arguments(self):
        for a, refused in [("913856925", True), ("#913856925", True), ("999999998", True),
                           ("900000000", True), ("999999999", False), ("899999999", False),
                           ("0913856925", False), ("42", False), ("w-913856925", False),
                           ("PVTI_x", False)]:
            with self.subTest(arg=a):
                rc, out = bash_range("private_range_args_refuse", "verb", a)
                self.assertEqual(rc == 1, refused, out)
                if refused:
                    self.assertIn("PRIVATE_RANGE_REFUSED:verb", out)

    def test_item_lease_keys(self):
        k = workkey.item_lease_key("story", ITEM)
        self.assertRegex(k, r"^story-x[a-z2-7]{16}$")
        self.assertIsNone(workkey.lease_key_refused(k))
        self.assertEqual(k, workkey.item_lease_key("story", ITEM))
        self.assertNotEqual(k, workkey.item_lease_key("story", OTHER))
        self.assertEqual(workkey.item_lease_key("draft", ITEM), "draft-" + k.split("-", 1)[1])
        for bad in [("Story", ITEM), ("story", "nope"), ("", ITEM)]:
            with self.assertRaises(workkey.WorkKeyError):
                workkey.item_lease_key(*bad)


class StartChecks(unittest.TestCase):
    def item(self, **kw):
        d = {"item_id": ITEM, "issue_num": None, "status": "Ready", "title": TITLE,
             "body": BODY, "fields": {}}
        d.update(kw)
        return json.dumps(d)

    def test_check(self):
        rc, out = start("check", stdin=self.item())
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"^ok:[0-9a-f]{16}$")
        for kw, why in [({"issue_num": 7}, "private_item_has_issue"),
                        ({"body": "## Dependencies\nNone\n"}, "not_a_private_item"),
                        ({"status": "Draft"}, "not_ready"),
                        ({"body": BODY + "## Protected Paths\n- x\n"}, "private_protected_paths")]:
            with self.subTest(why=why):
                self.assertEqual(start("check", stdin=self.item(**kw))[1], "refuse:" + why)
        self.assertEqual(start("check", stdin="not json")[1], "refuse:item_unreadable")

    def test_the_fingerprint_follows_the_item(self):
        a = start("check", stdin=self.item())[1]
        self.assertEqual(a, start("check", stdin=self.item())[1])
        self.assertNotEqual(a, start("check", stdin=self.item(title=TITLE + "x"))[1])
        self.assertNotEqual(a, start("check", stdin=self.item(body=BODY + "x"))[1])

    def test_pick_and_verify(self):
        rc, out = start("pick", ITEM, stdin="[]")
        self.assertTrue(out.startswith("token:"), out)
        t = out[6:]
        self.assertTrue(workkey.is_token(t))
        rows = [{"item_id": ITEM, "work_key": t}]
        self.assertEqual(start("verify", ITEM, t, stdin=json.dumps(rows))[1], "ok")
        self.assertEqual(start("verify", ITEM, t, stdin="[]")[1], "refuse:work_key_changed")
        same = rows + [{"item_id": OTHER, "work_key": t}]
        self.assertEqual(start("verify", ITEM, t, stdin=json.dumps(same))[1], "refuse:work_key_collision")
        self.assertEqual(start("verify", ITEM, "NOTAKEY1", stdin="[]")[1], "refuse:work_key_invalid")
        self.assertEqual(start("pick", ITEM, stdin="{")[1], "refuse:work_keys_unreadable")
        self.assertEqual(start("verify", ITEM, t, stdin="{")[1], "refuse:work_keys_unreadable")

    def test_pick_never_takes_a_number_of_another_item(self):
        taken = []
        while len(taken) < 300:
            t = workkey.new_token()
            taken.append({"item_id": f"PVTI_o{len(taken)}", "work_key": t})
        nums = {workkey.number_of(r["work_key"]) for r in taken}
        for _ in range(20):
            out = start("pick", ITEM, stdin=json.dumps(taken))[1]
            self.assertNotIn(workkey.number_of(out[6:]), nums)

    def test_runs(self):
        base = tempfile.mkdtemp(prefix="private-start-runs-")
        self.addCleanup(shutil.rmtree, base, True)
        env = dict(os.environ, CFGMS_FSM_RUNS_DIR=base)
        self.assertEqual(start("runs", ITEM, "-", env=env)[1], "ok")
        os.makedirs(os.path.join(base, "w-k7m2q7xa-1"))
        with open(os.path.join(base, "w-k7m2q7xa-1", "run.json"), "w") as f:
            json.dump({"item_id": ITEM, "public_token": "k7m2q7xa"}, f)
        self.assertEqual(start("runs", ITEM, "k7m2q7xa", env=env)[1], "ok")
        self.assertEqual(start("runs", ITEM, "-", env=env)[1], "refuse:work_key_cleared")
        self.assertEqual(start("runs", ITEM, "abcdefgh", env=env)[1], "refuse:work_key_changed")
        self.assertEqual(start("runs", OTHER, "-", env=env)[1], "ok")
        os.makedirs(os.path.join(base, "bad"))
        with open(os.path.join(base, "bad", "run.json"), "w") as f:
            f.write("{")
        self.assertEqual(start("runs", ITEM, "k7m2q7xa", env=env)[1], "refuse:run_index_unreadable")

    def test_bad_arguments(self):
        self.assertEqual(start("runs", "913856925", "-")[0], 2)
        self.assertEqual(start("pick")[0], 2)


class PreflightLeases(unittest.TestCase):
    """po-cycle-preflight.py reads a story lease of either form."""

    @staticmethod
    def pf():
        import importlib.util
        sys.path.insert(0, SCRIPT_DIR)
        import preflight_testenv  # noqa: F401  (no host validator gate or home)
        spec = importlib.util.spec_from_file_location(
            "preflight", os.path.join(SRC, "po-cycle-preflight.py"))
        pf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pf)
        return pf

    def test_hashed_and_old_story_leases(self):
        pf = self.pf()
        rows = [(workkey.item_lease_key("story", ITEM), "h", False),
                ("story-PVTI_oldform1", "h", False),
                (workkey.item_lease_key("story", "PVTI_expired1"), "h", True),
                ("pr-42", "h", False)]
        live = pf.live_story_lease_item_ids(rows)
        self.assertIn(ITEM, live)
        self.assertIn("PVTI_oldform1", live)
        self.assertNotIn("PVTI_expired1", live)
        self.assertNotIn(OTHER, live)
        self.assertNotIn(None, live)
        self.assertNotIn(42, live)

    def test_a_crashed_run_with_an_old_key_reads_both_names(self):
        pf = self.pf()
        old = f"story-{ITEM}"
        new = workkey.item_lease_key("story", ITEM)
        run = {"run_id": "r1", "status": "crashed", "lease_key": old, "item_id": ITEM, "issue": 7}
        for rows, action in [([], "resume"),
                             ([(old, "other-host", False)], "hold"),
                             ([(new, "other-host", False)], "hold"),
                             ([(new, "other-host", True)], "resume"),
                             ([(new, "this-host", False)], "resume"),
                             ([(old, "this-host", False), (new, "other-host", False)], "hold")]:
            with self.subTest(rows=rows):
                view = pf.fsm_run_view([dict(run)], rows, host="this-host")
                self.assertEqual(view["recommendations"][0]["action"], action)
        self.assertEqual(pf.lease_names(old), [old, new])
        self.assertEqual(pf.lease_names("epic-12"), ["epic-12"])
        self.assertEqual(pf.lease_names(""), [])


GH_FAKE = r'''#!/usr/bin/env python3
"""gh stand-in for the WorkKey GraphQL calls of project-queue.sh."""
import json, os, sys
argv = sys.argv[1:]
path = os.environ["FAKE_STATE"]
st = json.load(open(path))
if argv[:3] != ["api", "graphql", "--input"]:
    print("gh stand-in: unexpected call " + json.dumps(argv), file=sys.stderr); sys.exit(1)
p = json.loads(sys.stdin.read())
q, v = p["query"], p.get("variables", {})
st["calls"].append(q.split("(")[0] + ("" if "mutation" not in q else ":mutation"))

def out(data):
    json.dump(st, open(path, "w")); print(json.dumps({"data": data})); sys.exit(0)

if 'field(name:"WorkKey")' in q:
    if st["field"] == "not_found":
        # what GitHub answers for a field name the project does not have
        print(json.dumps({"data": {"node": {"field": None}}, "errors": [
            {"type": "NOT_FOUND", "path": ["node", "field"],
             "message": "Could not resolve to a Unions::ProjectV2FieldConfiguration with the name WorkKey"}]}))
        sys.exit(1)
    if st["field"] == "other_error":
        print(json.dumps({"data": None, "errors": [{"type": "FORBIDDEN", "path": ["node"],
                                                     "message": "no access"}]}))
        sys.exit(1)
    out({"node": {"field": st["field"]}})
if q.startswith("mutation"):
    st["values"][v["i"]] = v["v"]; out({"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": v["i"]}}})
if "items(first:100" in q:
    ids = sorted(st["items"])
    start = int(v.get("c") or 0)
    page = ids[start:start + 2]
    nodes = [{"id": i, "title": st["items"][i],
              "fieldValueByName": ({"text": st["values"][i]} if i in st["values"] else None)} for i in page]
    more = start + 2 < len(ids)
    out({"node": {"items": {"pageInfo": {"hasNextPage": more, "endCursor": str(start + 2)}, "nodes": nodes}}})
if "fieldValueByName" in q:
    i = v["i"]
    if i not in st["items"]:
        out({"node": None})
    out({"node": {"id": i, "project": {"id": "PVT_test"},
                  "fieldValueByName": ({"text": st["values"][i]} if i in st["values"] else None)}})
print("gh stand-in: unexpected query " + q[:80], file=sys.stderr); sys.exit(1)
'''


class WorkKeyVerbs(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="workkey-verbs-"))
        self.repo = os.path.join(self.tmp, "repo")
        s = os.path.join(self.repo, ".claude", "tooling", "scripts")
        shutil.copytree(SRC, s, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        with open(os.path.join(self.repo, ".claude", "pipeline.yaml"), "w") as f:
            f.write("project_id: PVT_test\nstatus_field_id: PVTSSF_status\n")
        subprocess.run(["git", "init", "-q", self.repo], check=True, stdin=subprocess.DEVNULL)
        self.pq = os.path.join(s, "project-queue.sh")
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "gh"), "w") as f:
            f.write(GH_FAKE)
        os.chmod(os.path.join(bindir, "gh"), 0o755)
        self.state = os.path.join(self.tmp, "state.json")
        self.write_state({"calls": [], "field": {"id": "PVTF_wk", "name": "WorkKey", "dataType": "TEXT"},
                          "items": {ITEM: TITLE, OTHER: "other", "PVTI_c": "c"}, "values": {}})
        self.env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}
        self.env.update(PATH=bindir + os.pathsep + os.environ["PATH"], FAKE_STATE=self.state)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_state(self, st):
        with open(self.state, "w") as f:
            json.dump(st, f)

    def st(self):
        with open(self.state) as f:
            return json.load(f)

    def pqrun(self, *args):
        r = subprocess.run(["bash", self.pq, *args], cwd=self.repo, env=self.env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout.strip(), r.stderr

    def test_no_field_refuses_and_writes_nothing(self):
        for field in ("not_found", None, {"id": "PVTF_x", "name": "WorkKey", "dataType": "SINGLE_SELECT"}):
            with self.subTest(field=field):
                st = self.st()
                st["field"] = field
                self.write_state(st)
                for args in (("get-work-key", ITEM), ("set-work-key", ITEM, "k7m2q7xa"),
                             ("list-work-keys",)):
                    rc, out, err = self.pqrun(*args)
                    self.assertEqual(rc, 4, args)
                    self.assertIn("no WorkKey text field", err)
                    self.assertIn("gh project field-create", err)
                self.assertEqual(self.st()["values"], {})
                self.assertFalse(any(c.endswith(":mutation") for c in self.st()["calls"]))

    def test_another_error_is_no_missing_field(self):
        st = self.st()
        st["field"] = "other_error"
        self.write_state(st)
        rc, out, err = self.pqrun("get-work-key", ITEM)
        self.assertEqual(rc, 1)
        self.assertNotIn("no WorkKey text field", err)

    def test_get_set_list(self):
        self.assertEqual(self.pqrun("get-work-key", ITEM)[:2], (0, "WORKKEY:"))
        self.assertEqual(self.pqrun("set-work-key", ITEM, "k7m2q7xa")[:2], (0, "WORKKEY_SET:k7m2q7xa"))
        self.assertEqual(self.pqrun("get-work-key", ITEM)[:2], (0, "WORKKEY:k7m2q7xa"))
        st = self.st()
        st["values"]["PVTI_c"] = "abcdefgh"
        self.write_state(st)
        rc, out, _ = self.pqrun("list-work-keys")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), [{"item_id": "PVTI_c", "work_key": "abcdefgh"},
                                           {"item_id": ITEM, "work_key": "k7m2q7xa"}])
        self.assertNotIn(TITLE, out)

    def test_bad_arguments(self):
        self.assertEqual(self.pqrun("set-work-key", ITEM, "NOTAKEY1")[0], 2)
        self.assertEqual(self.pqrun("set-work-key", "913856925", "k7m2q7xa")[0], 2)
        self.assertEqual(self.pqrun("get-work-key", "nope")[0], 2)
        self.assertEqual(self.pqrun("get-work-key", "PVTI_notonboard")[0], 3)
        self.assertEqual(self.st()["values"], {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
