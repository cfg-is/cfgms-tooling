#!/usr/bin/env python3
"""
Tests: po-act.sh adr-publish-sweep.

The /orc cycle runs the sweep on the host. It reads the open `internal`
issues that Reeve's App filed, keeps those whose body holds an adr-publish
marker (the preflight hold rule), skips an issue whose pull request or
branch exists, and runs adr_publish.py for the rest, at most 3 per sweep.
A refusal of one issue does not stop the others; a rate-limit answer stops
the sweep with ADR_PUBLISH_SWEEP_ABORTED:rate_limited and exit 75.

The real po-act.sh runs. `gh` is a stand-in on PATH that answers from a JSON
file and logs every call. adr_publish.py is a stand-in too
(CFGMS_TEST_ADR_PUBLISH) that prints the line the test gives it, except in
the test that runs the real adr_publish.py to check that its refusal passes
through. No container runtime is reached (runtime-guard first on PATH).

Run: python3 scripts/tests/test-adr-publish-sweep.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PO_ACT = os.path.join(SCRIPT_DIR, "..", "po-act.sh")
GUARD = os.path.join(SCRIPT_DIR, "runtime-guard")

GH_FAKE = r'''#!/usr/bin/env python3
import json, os, sys
world = json.load(open(os.environ["FAKE_GH_WORLD"]))
argv = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as fh:
    fh.write(json.dumps(argv) + "\n")
text = " ".join(argv)
for match, err in (world.get("fail") or {}).items():
    if match in text:
        sys.stderr.write(err + "\n")
        sys.exit(1)
if argv[:2] == ["api", "graphql"]:
    # adr_publish.read_issue: the issue the real adr_publish.py reads
    print(json.dumps({"data": {"repository": {"issue": world.get("graphql_issue")}}}))
    sys.exit(0)
if argv[0] != "api" or len(argv) != 2:
    sys.exit(1)
path = argv[1]
if path.startswith("repos/cfg-is/cfgms/issues?"):
    print(json.dumps(world.get("issues", [])))
elif path.startswith("repos/cfg-is/cfgms/pulls?head=cfg-is:adr/issue-"):
    n = path.split("adr/issue-")[1].split("&")[0]
    print(json.dumps(world.get("prs", {}).get(n, [])))
elif path.startswith("repos/cfg-is/cfgms/git/matching-refs/heads/adr/issue-"):
    n = path.rsplit("adr/issue-", 1)[1]
    print(json.dumps([{"ref": r} for r in world.get("refs", {}).get(n, [])]))
else:
    sys.exit(1)
'''

PUBLISH_FAKE = r'''#!/usr/bin/env python3
import json, os, sys
world = json.load(open(os.environ["FAKE_GH_WORLD"]))
n = sys.argv[1]
with open(os.environ["FAKE_PUBLISH_LOG"], "a") as fh:
    fh.write(n + "\n")
r = world.get("publish", {}).get(n, {"out": "ADR_PUBLISH:opened https://github.com/cfg-is/cfgms/pull/9%s" % n})
if r.get("err"):
    sys.stderr.write(r["err"] + "\n")
print(r["out"])
sys.exit(r.get("rc", 0 if r["out"].startswith(("ADR_PUBLISH:opened", "ADR_PUBLISH:exists")) else 1))
'''

ADR_BODY = ('Approved text.\n\n<!-- adr-publish begin path="docs/architecture/decisions/041-x.md" -->\n'
            "# ADR-041: X\n\nText.\n<!-- adr-publish end -->\n")
REEVE = {"login": "cfg-reeve[bot]", "type": "Bot"}


def issue(number, body=ADR_BODY, user=REEVE, labels=("internal",), pr=False):
    i = {"number": number, "body": body, "user": dict(user), "labels": [{"name": l} for l in labels]}
    if pr:
        i["pull_request"] = {"url": "x"}
    return i


class AdrPublishSweep(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="adr-sweep-"))
        (self.root / "bin").mkdir()
        (self.root / "home").mkdir()
        (self.root / "cache").mkdir()
        gh = self.root / "bin" / "gh"
        gh.write_text(GH_FAKE)
        gh.chmod(0o755)
        self.publish = self.root / "fake_adr_publish.py"
        self.publish.write_text(PUBLISH_FAKE)
        self.world = self.root / "world.json"
        self.log = self.root / "gh.log"
        self.plog = self.root / "publish.log"

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def sweep(self, world, expect_rc=0, env_extra=None, real_publish=False, args=()):
        self.world.write_text(json.dumps(world))
        self.log.write_text("")
        self.plog.write_text("")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CFGMS_", "GH_"))}
        env.update(PATH=os.pathsep.join([str(self.root / "bin"), GUARD, os.environ["PATH"]]),
                   HOME=str(self.root / "home"), PO_CACHE_DIR=str(self.root / "cache"),
                   CFGMS_NO_TSS_REEXEC="1", CFGMS_CONTAINER_RUNTIME="docker",
                   CFGMS_CONTAINER_RUNTIME_FILE="/nonexistent/cfgms-tooling-tests/container-runtime",
                   CFGMS_BASE_BRANCH="develop", CLAUDE_CODE_SESSION_ID="adr-sweep-test",
                   FAKE_GH_WORLD=str(self.world), FAKE_GH_LOG=str(self.log),
                   FAKE_PUBLISH_LOG=str(self.plog), PYTHONDONTWRITEBYTECODE="1")
        if not real_publish:
            env["CFGMS_TEST_ADR_PUBLISH"] = str(self.publish)
        env.update(env_extra or {})
        r = subprocess.run(["bash", PO_ACT, "adr-publish-sweep"] + list(args), capture_output=True,
                           text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, expect_rc, r.stdout + r.stderr)
        self.calls = [json.loads(l) for l in self.log.read_text().splitlines()]
        self.published = self.plog.read_text().split()
        self.lines = r.stdout.splitlines()
        return r

    def test_no_issues(self):
        self.sweep({"issues": []})
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP:none"])
        self.assertEqual(len(self.calls), 1)
        list_call = self.calls[0][1]
        self.assertIn("creator=cfg-reeve%5Bbot%5D", list_call)
        self.assertIn("state=open", list_call)
        self.assertIn("labels=internal", list_call)
        self.assertEqual(self.published, [])

    def test_one_due_issue_is_published(self):
        self.sweep({"issues": [issue(7)]})
        self.assertEqual(self.published, ["7"])
        self.assertIn("ADR_PUBLISHED:7:https://github.com/cfg-is/cfgms/pull/97", self.lines)
        self.assertEqual(self.lines[-1],
                         "ADR_PUBLISH_SWEEP:done:published=1:exists=0:refused=0:deferred=0:error=0")

    def test_existing_pr_is_skipped(self):
        self.sweep({"issues": [issue(7)], "prs": {"7": [
            {"number": 55, "state": "closed", "merged_at": "2026-12-01T00:00:00Z",
             "html_url": "https://github.com/cfg-is/cfgms/pull/55"}]}})
        self.assertEqual(self.published, [])
        self.assertIn("ADR_PUBLISH_EXISTS:7:pr:55:merged:https://github.com/cfg-is/cfgms/pull/55", self.lines)
        # no branch read once the PR is found
        self.assertFalse(any("matching-refs" in " ".join(c) for c in self.calls))

    def test_existing_branch_is_skipped(self):
        self.sweep({"issues": [issue(7)], "refs": {"7": ["refs/heads/adr/issue-7"]}})
        self.assertEqual(self.published, [])
        self.assertIn("ADR_PUBLISH_EXISTS:7:branch_no_pr:adr/issue-7", self.lines)

    def test_a_longer_branch_name_is_not_this_issues_branch(self):
        """matching-refs is a prefix match: adr/issue-70 is not adr/issue-7."""
        self.sweep({"issues": [issue(7)], "refs": {"7": ["refs/heads/adr/issue-70"]}})
        self.assertEqual(self.published, ["7"])

    def test_refusal_passes_through_and_the_others_continue(self):
        self.sweep({"issues": [issue(9), issue(7), issue(8)], "publish": {
            "8": {"out": "ADR_PUBLISH:refused:issue_not_locked "}}})
        self.assertEqual(self.published, ["7", "8", "9"])
        self.assertIn("ADR_PUBLISH_REFUSED:8:issue_not_locked ", self.lines)
        self.assertIn("ADR_PUBLISHED:7:https://github.com/cfg-is/cfgms/pull/97", self.lines)
        self.assertIn("ADR_PUBLISHED:9:https://github.com/cfg-is/cfgms/pull/99", self.lines)
        self.assertEqual(self.lines[-1],
                         "ADR_PUBLISH_SWEEP:done:published=2:exists=0:refused=1:deferred=0:error=0")

    def test_real_adr_publish_refusal_passes_through(self):
        """The real adr_publish.py runs (no stand-in): an issue that is not
        locked is refused before any clone, and the refusal is printed."""
        self.sweep({"issues": [issue(7)], "graphql_issue": {
            "number": 7, "locked": False, "body": ADR_BODY, "lastEditedAt": None,
            "author": {"__typename": "Bot", "login": "cfg-reeve"}, "editor": None,
            "userContentEdits": {"totalCount": 0, "nodes": []}}}, real_publish=True)
        self.assertIn("ADR_PUBLISH_REFUSED:7:issue_not_locked ", self.lines)
        self.assertFalse(any(c[:2] == ["repo", "clone"] for c in self.calls))
        self.assertFalse(any(c[:2] == ["pr", "create"] for c in self.calls))

    def test_publish_exists_line_passes_through(self):
        self.sweep({"issues": [issue(7)], "publish": {"7": {"out": "ADR_PUBLISH:exists branch adr/issue-7"}}})
        self.assertIn("ADR_PUBLISH_EXISTS:7:branch adr/issue-7", self.lines)

    def test_publish_with_no_result_line_is_a_refusal(self):
        self.sweep({"issues": [issue(7)], "publish": {"7": {"out": "Traceback", "rc": 1}}})
        self.assertIn("ADR_PUBLISH_REFUSED:7:no_result exit_1", self.lines)

    def test_other_creators_and_non_adr_bodies_are_ignored(self):
        self.sweep({"issues": [
            issue(1, user={"login": "founder-a", "type": "User"}),
            issue(2, user={"login": "cfg-reeve", "type": "User"}),
            issue(3, body="An epic about `<!-- adr-publish begin` lines, quoted in a line.\n"),
            issue(4, body="No marker at all.\n"),
            issue(5, labels=("story",)),
            issue(6, pr=True),
            issue(7, body=None),
        ]})
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP:none"])
        self.assertEqual(self.published, [])
        self.assertEqual(len(self.calls), 1)

    def test_a_malformed_block_is_refused_not_skipped(self):
        """A line that starts with the marker but is not a good begin line is
        held by the preflight, so the sweep runs publish and prints its
        refusal: the hold is never silent."""
        body = "<!-- ADR-publish begin path=\"x\" -->\n# ADR-041: X\n<!-- adr-publish end -->\n"
        self.sweep({"issues": [issue(7, body=body)], "publish": {
            "7": {"out": "ADR_PUBLISH:refused:malformed_marker line 1"}}})
        self.assertIn("ADR_PUBLISH_REFUSED:7:malformed_marker line 1", self.lines)

    def test_cap(self):
        self.sweep({"issues": [issue(n) for n in (11, 12, 13, 14, 15)],
                    "prs": {"12": [{"number": 3, "state": "open", "html_url": "u"}]}})
        self.assertEqual(self.published, ["11", "13", "14"])
        self.assertIn("ADR_PUBLISH_EXISTS:12:pr:3:open:u", self.lines)
        self.assertIn("ADR_PUBLISH_DEFERRED:15:cap_3", self.lines)
        self.assertEqual(self.lines[-1],
                         "ADR_PUBLISH_SWEEP:done:published=3:exists=1:refused=0:deferred=1:error=0")

    def test_refusals_count_against_the_cap(self):
        self.sweep({"issues": [issue(n) for n in (11, 12, 13, 14)],
                    "publish": {"11": {"out": "ADR_PUBLISH:refused:no_block "}}})
        self.assertEqual(self.published, ["11", "12", "13"])
        self.assertIn("ADR_PUBLISH_DEFERRED:14:cap_3", self.lines)

    def test_rate_limit_on_the_list_aborts(self):
        self.sweep({"issues": [issue(7)], "fail": {
            "issues?": "gh: API rate limit exceeded for user ID 1. (HTTP 403)"}}, expect_rc=75)
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP_ABORTED:rate_limited"])
        self.assertEqual(self.published, [])

    def test_rate_limit_on_a_pr_read_aborts_before_any_publish(self):
        self.sweep({"issues": [issue(7), issue(8)], "fail": {
            "adr/issue-8&": "gh: You have exceeded a secondary rate limit (HTTP 403)"}}, expect_rc=75)
        self.assertEqual(self.published, ["7"])
        self.assertEqual(self.lines[-1], "ADR_PUBLISH_SWEEP_ABORTED:rate_limited")

    def test_rate_limit_in_a_publish_aborts_the_rest(self):
        self.sweep({"issues": [issue(7), issue(8), issue(9)], "publish": {
            "8": {"out": "ADR_PUBLISH:refused:pr_list_failed gh: API rate limit exceeded for user ID 1."}}},
            expect_rc=75)
        self.assertEqual(self.published, ["7", "8"])
        self.assertIn("ADR_PUBLISHED:7:https://github.com/cfg-is/cfgms/pull/97", self.lines)
        self.assertEqual(self.lines[-1], "ADR_PUBLISH_SWEEP_ABORTED:rate_limited")
        self.assertFalse(any(l.startswith("ADR_PUBLISH_REFUSED:8") for l in self.lines))

    def test_a_failed_read_of_one_issue_does_not_stop_the_others(self):
        self.sweep({"issues": [issue(7), issue(8)], "fail": {"adr/issue-7&": "gh: HTTP 502"}})
        self.assertIn("ADR_PUBLISH_ERROR:7:pr_read_failed", self.lines)
        self.assertEqual(self.published, ["8"])

    def test_list_read_failure(self):
        self.sweep({"fail": {"issues?": "gh: HTTP 502"}}, expect_rc=1)
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP_FAILED:list_read"])

    def test_refused_when_autonomous(self):
        for value in ("true", "1", "yes"):
            with self.subTest(value=value):
                self.sweep({"issues": [issue(7)]}, expect_rc=3, env_extra={"CFGMS_AUTONOMOUS": value})
                self.assertTrue(self.lines[0].startswith("ADR_PUBLISH_SWEEP_REFUSED:autonomous"))
                self.assertEqual(self.calls, [])
                self.assertEqual(self.published, [])
        self.sweep({"issues": []}, env_extra={"CFGMS_AUTONOMOUS": "false"})
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP:none"])

    def test_takes_no_arguments(self):
        self.sweep({"issues": [issue(7)]}, expect_rc=2, args=["7"])
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
