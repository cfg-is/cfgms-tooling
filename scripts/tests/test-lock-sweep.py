#!/usr/bin/env python3
"""
Tests: pipeline-helper.sh lock-sweep and the pull requests it takes.

A locked pull request takes no comment from outside. The sweep locks the
pipeline's own pull requests: story and item branches, and the slice
branches of an owner-run epic (feature/epic-<N>-slice-<n>), a slice only
when its author is internal. A branch name alone is not proof: anyone can
open a pull request from a fork with that name.

The sweep reads open PRs and open `internal` issues in batched, paginated
GraphQL queries, so a cycle in which nothing changed costs a few calls
(GitHub's secondary rate limit counts calls in a burst). A rate-limit answer
stops the sweep at once with LOCK_SWEEP_ABORTED:rate_limited and exit 75.

The real pipeline-helper.sh runs; `gh` is a stand-in on PATH that answers
from a JSON file and logs every call.

Run: python3 scripts/tests/test-lock-sweep.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
HELPER = os.path.join(SCRIPT_DIR, "..", "pipeline-helper.sh")

GH_FAKE = r'''#!/usr/bin/env python3
import json, os, re, sys
world = json.load(open(os.environ["FAKE_GH_WORLD"]))
argv = sys.argv[1:]
log = os.environ["FAKE_GH_LOG"]
with open(log, "a") as fh:
    fh.write(json.dumps(argv) + "\n")
call_no = sum(1 for _ in open(log))
text = " ".join(argv)

fail = world.get("fail") or {}
if fail.get("call") == call_no or (fail.get("match") and fail["match"] in text):
    if fail.get("stdout"):
        print(fail["stdout"])
    sys.stderr.write(fail.get("stderr", "gh: error") + "\n")
    sys.exit(1)

def var(name):
    for i, a in enumerate(argv):
        if a in ("-f", "-F") and argv[i + 1].startswith(name + "="):
            return argv[i + 1].split("=", 1)[1]
    return None

def page(items):
    size = world.get("page_size", 100)
    start = int(var("c") or 0)
    chunk = items[start:start + size]
    more = start + size < len(items)
    return {"pageInfo": {"hasNextPage": more, "endCursor": str(start + size) if more else None},
            "nodes": chunk}

def labels(names):
    return {"nodes": [{"name": n} for n in names]}

if argv[:2] == ["api", "graphql"]:
    if "lockLockable" in text:
        print("{}")
    elif "pullRequests(" in text:
        nodes = [dict(p, labels=labels([l["name"] for l in p.get("labels", [])]),
                      locked=p.get("locked", False)) for p in world["prs"]]
        print(json.dumps({"data": {"repository": {"pullRequests": page(nodes)}}}))
    elif "issues(" in text:
        nodes = [{"number": i["number"], "id": i.get("id", "I_node%d" % i["number"]),
                  "locked": i.get("locked", False), "labels": labels(i.get("labels", ["internal"]))}
                 for i in world.get("issues", [])]
        print(json.dumps({"data": {"repository": {"issues": page(nodes)}}}))
    else:
        if any(int(n) > 2147483647 for n in re.findall(r"issue\(number:(\d+)\)", text)):
            # GitHub rejects the whole query: the number is outside GraphQL Int
            print(json.dumps({"errors": [{"message": "Int cannot represent non 32-bit signed integer value"}]}))
            sys.exit(1)
        repo = {}
        for alias, num in re.findall(r"(i\d+):issue\(number:(\d+)\)", text):
            repo[alias] = {"labels": labels(world.get("issue_labels", {}).get(num, []))}
        print(json.dumps({"data": {"repository": repo}}))
elif len(argv) > 1 and argv[0] == "api" and "/collaborators/" in argv[1]:
    login = argv[1].split("/collaborators/")[1].split("/")[0]
    perm = world.get("perms", {}).get(login)
    if perm is None:
        sys.exit(1)                      # 404: not a collaborator
    print(perm)
elif argv[:2] == ["pr", "edit"]:
    pass
else:
    sys.exit(1)
'''

RATE_LIMIT_STDOUT = json.dumps({"errors": [{"type": "RATE_LIMIT", "code": "graphql_rate_limit",
                                            "message": "API rate limit already exceeded for user ID 1."}]})


def pr(number, head, login="dev", cross=False, labels=(), locked=False):
    return {"number": number, "headRefName": head, "id": f"PR_node{number}",
            "labels": [{"name": n} for n in labels], "author": {"__typename": "User", "login": login},
            "isCrossRepository": cross, "locked": locked}


def issue(number, locked=True, labels=("internal",)):
    return {"number": number, "id": f"I_node{number}", "locked": locked, "labels": list(labels)}


class LockSweep(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="lock-sweep-"))
        (self.root / "bin").mkdir()
        gh = self.root / "bin" / "gh"
        gh.write_text(GH_FAKE)
        gh.chmod(0o755)
        self.world = self.root / "world.json"
        self.log = self.root / "gh.log"

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def sweep(self, prs, perms=None, issue_labels=None, issues=None, page_size=100, fail=None,
              expect_rc=0):
        # perms: what the real API gives in `.permission`: admin, write, read or none
        self.world.write_text(json.dumps({"prs": prs, "perms": perms or {"dev": "write"},
                                          "issue_labels": issue_labels or {},
                                          "issues": issues or [], "page_size": page_size,
                                          "fail": fail or {}}))
        self.log.write_text("")
        env = dict(os.environ, PATH="%s%s%s" % (self.root / "bin", os.pathsep, os.environ["PATH"]),
                   FAKE_GH_WORLD=str(self.world), FAKE_GH_LOG=str(self.log))
        r = subprocess.run(["bash", HELPER, "lock-sweep"], capture_output=True, text=True, env=env,
                           timeout=60)
        self.assertEqual(r.returncode, expect_rc, r.stdout + r.stderr)
        self.calls = [json.loads(l) for l in self.log.read_text().splitlines()]
        locked = sorted(a.split("l=")[1] for c in self.calls if "lockLockable" in " ".join(c)
                        for a in c if a.startswith("l="))
        labelled = {int(c[2]): c[c.index("--add-label") + 1] for c in self.calls
                    if c[:2] == ["pr", "edit"]}
        return r.stdout, locked, labelled

    def test_a_slice_of_an_internal_author_is_locked_and_labelled(self):
        out, locked, labelled = self.sweep([pr(55, "feature/epic-7-slice-1")])
        self.assertEqual(locked, ["PR_node55"])
        self.assertEqual(labelled, {55: "internal"})
        self.assertIn("LOCKED_PR:#55", out)
        self.assertIn("LOCK_SWEEP_DONE:1", out)

    def test_story_and_item_branches_are_taken_as_before(self):
        out, locked, labelled = self.sweep(
            [pr(1, "feature/story-12-agent"), pr(2, "feature/item-abcdef123456-agent"),
             pr(3, "fix/something"), pr(4, "feature/epic-7-notes")])
        self.assertEqual(locked, ["PR_node1", "PR_node2"])
        self.assertEqual(sorted(labelled), [1, 2])

    def test_a_slice_branch_name_from_a_fork_is_not_taken(self):
        out, locked, labelled = self.sweep([pr(55, "feature/epic-7-slice-1", cross=True)])
        self.assertEqual((locked, labelled), ([], {}))
        self.assertIn("LOCK_SKIPPED_PR:#55", out)

    def test_a_slice_branch_name_from_an_author_who_cannot_push_is_not_taken(self):
        # read (also the answer for triage), none, no answer; and the values
        # that the field never has (role names) are not taken either
        for perms in ({"dev": "read"}, {"dev": "none"}, {}, {"dev": "push"}, {"dev": "maintain"}):
            with self.subTest(perms=perms):
                out, locked, labelled = self.sweep([pr(55, "feature/epic-7-slice-1")],
                                                   perms=perms or {"other": "admin"})
                self.assertEqual((locked, labelled), ([], {}))
                self.assertIn("LOCK_SKIPPED_PR:#55", out)

    def test_a_slice_with_no_author_or_no_fork_answer_is_not_taken(self):
        ghost = pr(55, "feature/epic-7-slice-1")
        ghost["author"] = None
        unknown = pr(56, "feature/epic-7-slice-2")
        del unknown["isCrossRepository"]
        out, locked, labelled = self.sweep([ghost, unknown])
        self.assertEqual((locked, labelled), ([], {}))

    def test_a_name_that_only_starts_like_a_slice_is_not_taken(self):
        out, locked, labelled = self.sweep(
            [pr(55, "feature/epic-7-slice-1-extra"), pr(56, "feature/epic-0-slice-1"),
             pr(57, "xfeature/epic-7-slice-1")])
        self.assertEqual((locked, labelled), ([], {}))

    # ---- a slice of a private run: feature/slice-<T>-<n>

    KEYED = "feature/slice-k7m2q5xa-2"

    def test_a_keyed_slice_of_an_internal_author_is_locked_and_labelled_with_no_cap_carry(self):
        out, locked, labelled = self.sweep([pr(55, self.KEYED)],
                                           issue_labels={"7": ["epic", "cap:web"]})
        self.assertEqual(locked, ["PR_node55"])
        self.assertEqual(labelled, {55: "internal"})
        self.assertIn("LOCKED_PR:#55", out)

    def test_a_keyed_slice_from_a_fork_or_an_author_who_cannot_push_is_not_taken(self):
        out, locked, labelled = self.sweep([pr(55, self.KEYED, cross=True)])
        self.assertEqual((locked, labelled), ([], {}))
        self.assertIn("LOCK_SKIPPED_PR:#55", out)
        for perms in ({"dev": "read"}, {"dev": "none"}, {}):
            out, locked, labelled = self.sweep([pr(56, self.KEYED)], perms=perms or {"other": "admin"})
            self.assertEqual((locked, labelled), ([], {}), perms)
            self.assertIn("LOCK_SKIPPED_PR:#56", out)

    def test_a_near_miss_in_the_keyed_name_space_is_held_with_a_reason_code(self):
        names = ["feature/slice-K7m2q5xa-2", "feature/slice-k7m2q5x0-2", "feature/slice-k7m2q5xa-0",
                 "feature/slice-k7m2q5xa-2-agent", "xfeature/slice-k7m2q5xa-2", "FEATURE/slice-k7m2q5xa-2",
                 "feature/slice-foo"]
        out, locked, labelled = self.sweep([pr(60 + i, n) for i, n in enumerate(names)])
        self.assertEqual((locked, labelled), ([], {}))
        for i in range(len(names)):
            self.assertIn("LOCK_SKIPPED_PR:#%d (keyed_slice_branch)" % (60 + i), out)

    def test_a_keyed_branch_name_is_no_story_branch(self):
        out, locked, labelled = self.sweep([pr(1, "feature/story-12-agent"), pr(2, self.KEYED)])
        self.assertEqual(locked, ["PR_node1", "PR_node2"])

    def test_write_and_admin_authors_are_internal(self):
        """A maintainer's `.permission` is `write` in the real API."""
        out, locked, labelled = self.sweep(
            [pr(55, "feature/epic-7-slice-1", login="a"), pr(56, "feature/epic-7-slice-2", login="m")],
            perms={"a": "admin", "m": "write"})
        self.assertEqual(locked, ["PR_node55", "PR_node56"])

    def test_a_slice_gets_the_capability_tags_of_its_epic(self):
        out, locked, labelled = self.sweep([pr(55, "feature/epic-7-slice-1", labels=["internal"])],
                                           issue_labels={"7": ["epic", "cap:web", "cap:msp"]})
        self.assertEqual(labelled, {55: "cap:web,cap:msp"})
        self.assertEqual(locked, ["PR_node55"])

    def test_cap_carry_reads_labels_of_open_internal_issues_from_the_batched_read(self):
        """A story whose issue is an open `internal` issue: the caps come from the
        issue read, with no per-PR issue call; a PR that has every cap gets no edit."""
        out, locked, labelled = self.sweep(
            [pr(1, "feature/story-12-x", labels=["internal"], locked=True),
             pr(2, "feature/story-13-y", labels=["internal", "cap:dex"], locked=True)],
            issues=[issue(12, labels=["internal", "cap:twin"]), issue(13, labels=["internal", "cap:dex"])])
        self.assertEqual(labelled, {1: "cap:twin"})
        self.assertEqual(locked, [])
        self.assertFalse([c for c in self.calls if c[:2] == ["issue", "view"]])

    def test_a_nothing_to_do_cycle_makes_a_small_fixed_number_of_calls(self):
        """40 locked, labelled pipeline PRs and 250 locked internal issues: one PR
        page, three issue pages and one permission call -- not one call per item."""
        prs = [pr(n, f"feature/story-{n}-x", labels=["internal", "cap:web"], locked=True)
               for n in range(1, 40)]
        prs.append(pr(500, "feature/epic-7-slice-1", labels=["internal", "cap:web"], locked=True))
        issues = [issue(n, labels=["internal", "cap:web"]) for n in range(1, 251)]
        out, locked, labelled = self.sweep(prs, issues=issues)
        self.assertEqual((locked, labelled), ([], {}))
        self.assertIn("LOCK_SWEEP_DONE:0", out)
        self.assertEqual(len(self.calls), 5, self.calls)
        self.assertNotIn("LOCK_SWEEP_PARTIAL", out)
        # strings (owner, name, cursor) go as -f; -F would turn "123" into a number
        for c in self.calls:
            if c[:2] == ["api", "graphql"]:
                flags = {c[i + 1].split("=", 1)[0]: c[i] for i in range(len(c) - 1)
                         if c[i] in ("-f", "-F")}
                self.assertTrue(all(f == "-f" for f in flags.values()), c)
        self.assertTrue(any("c=100" in c for c in self.calls))

    def test_an_unlocked_issue_on_page_two_is_locked(self):
        issues = [issue(n) for n in range(1, 6)] + [issue(6, locked=False)]
        out, locked, labelled = self.sweep([], issues=issues, page_size=3)
        self.assertEqual(locked, ["I_node6"])
        self.assertIn("LOCKED_ISSUE:#6", out)
        self.assertIn("LOCK_SWEEP_DONE:1", out)

    def test_an_issue_with_no_locked_answer_is_locked(self):
        """Fail-safe: only `locked: true` counts as locked."""
        out, locked, labelled = self.sweep([], issues=[issue(9, locked=None)])
        self.assertEqual(locked, ["I_node9"])

    def test_a_failed_page_read_locks_what_was_read_and_unlocks_nothing(self):
        issues = [issue(1, locked=False), issue(2), issue(3, locked=False)]
        out, locked, labelled = self.sweep([], issues=issues, page_size=2,
                                           fail={"match": "c=2", "stderr": "gh: HTTP 502"})
        self.assertEqual(locked, ["I_node1"])
        self.assertIn("LOCK_SWEEP_PARTIAL:issues", out)
        self.assertNotIn("LOCK_SWEEP_PARTIAL:prs", out)
        self.assertIn("LOCK_SWEEP_DONE:1", out)
        self.assertFalse([c for c in self.calls if "unlockLockable" in " ".join(c)])

    def test_a_rate_limit_answer_stops_the_sweep_after_that_call(self):
        """Primary (GraphQL RATE_LIMIT body) and secondary (403 burst) answers on
        the first lock: no call after it, LOCK_SWEEP_ABORTED, exit 75."""
        prs = [pr(1, "feature/story-1-x", labels=["internal"]), pr(2, "feature/story-2-x", labels=["internal"])]
        for fail in ({"match": "lockLockable", "stdout": RATE_LIMIT_STDOUT,
                      "stderr": "gh: API rate limit already exceeded for user ID 1."},
                     {"match": "lockLockable",
                      "stderr": "gh: You have exceeded a secondary rate limit. (HTTP 403)"},
                     {"match": "lockLockable", "stdout": RATE_LIMIT_STDOUT, "stderr": "gh: error"}):
            with self.subTest(fail=fail["stderr"]):
                out, locked, labelled = self.sweep(prs, fail=fail, expect_rc=75)
                self.assertIn("LOCK_SWEEP_ABORTED:rate_limited", out)
                self.assertNotIn("LOCK_SWEEP_DONE", out)
                self.assertIn("lockLockable", " ".join(self.calls[-1]))
                self.assertEqual(len([c for c in self.calls if "lockLockable" in " ".join(c)]), 1)

    def test_a_slice_from_a_bot_whose_slug_matches_a_writer_is_not_taken(self):
        """A Bot's login is its bare app slug; it must not reach the permission
        lookup, where it could match a user with write permission."""
        for typename in ("Bot", "Mannequin", None):
            with self.subTest(typename=typename):
                bot = pr(55, "feature/epic-7-slice-1", login="dev")
                bot["author"]["__typename"] = typename
                out, locked, labelled = self.sweep([bot], perms={"dev": "write"})
                self.assertEqual((locked, labelled), ([], {}))
                self.assertIn("LOCK_SKIPPED_PR:#55", out)
                self.assertFalse([c for c in self.calls if "/collaborators/" in " ".join(c)])

    def test_a_story_number_outside_graphql_int_does_not_break_cap_carry_for_others(self):
        out, locked, labelled = self.sweep(
            [pr(1, "feature/story-99999999999-x", labels=["internal"], locked=True),
             pr(2, "feature/story-12-y", labels=["internal"], locked=True)],
            issue_labels={"12": ["cap:web"]})
        self.assertEqual(labelled, {2: "cap:web"})
        self.assertFalse([c for c in self.calls if "99999999999" in " ".join(c)])

    def test_a_failed_pr_read_says_partial_and_still_handles_issues(self):
        out, locked, labelled = self.sweep(
            [pr(1, "feature/story-1-x")], issues=[issue(2, locked=False)],
            fail={"match": "pullRequests(", "stderr": "gh: HTTP 502: Bad Gateway"})
        self.assertIn("LOCK_SWEEP_PARTIAL:prs", out)
        self.assertEqual(locked, ["I_node2"])
        self.assertIn("LOCK_SWEEP_DONE:1", out)

    def test_a_rate_limit_on_the_first_read_makes_no_other_call(self):
        out, locked, labelled = self.sweep(
            [pr(1, "feature/story-1-x")], issues=[issue(2, locked=False)],
            fail={"call": 1, "stderr": "gh: HTTP 429: Too Many Requests (retry-after: 60)"},
            expect_rc=75)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("LOCK_SWEEP_ABORTED:rate_limited", out)


if __name__ == "__main__":
    unittest.main()
