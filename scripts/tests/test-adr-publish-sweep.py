#!/usr/bin/env python3
"""
Tests: po-act.sh adr-publish-sweep.

The /orc cycle runs the sweep on the host. It reads the open `internal`
issues that Reeve's App filed, keeps those whose only label is `internal`
and whose body holds an adr-publish marker (the preflight hold rule), skips
an issue whose pull request or branch exists, runs the read-only checks of
adr_publish.py (no clone; a refusal there takes no run) and runs
adr_publish.py for the rest, at most 3 runs per sweep. A refusal of one
issue does not stop the others; a rate-limit answer stops the sweep with
ADR_PUBLISH_SWEEP_ABORTED:rate_limited and exit 75.

The real po-act.sh runs. `gh` is a stand-in on PATH that answers from a JSON
file and logs every call; its GraphQL answer is the issue that the sweep's
read-only checks read (by default one that passes them). adr_publish.py is
a stand-in too (CFGMS_TEST_ADR_PUBLISH) that prints the line the test gives
it, except in the test that runs the real adr_publish.py. No container
runtime is reached (runtime-guard first on PATH).

Run: python3 scripts/tests/test-adr-publish-sweep.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PO_ACT = os.path.join(SCRIPT_DIR, "..", "po-act.sh")
GUARD = os.path.join(SCRIPT_DIR, "runtime-guard")

ADR_BODY = ('Approved text.\n\n<!-- adr-publish begin path="docs/architecture/decisions/041-x.md" -->\n'
            "# ADR-041: X\n\nText.\n<!-- adr-publish end -->\n")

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
    # adr_publish.read_issue: the issue the read-only checks read
    n = [a.split("=", 1)[1] for a in argv if a.startswith("n=")][0]
    default = {"number": int(n), "locked": True, "body": os.environ["FAKE_ADR_BODY"], "lastEditedAt": None,
               "author": {"__typename": "Bot", "login": "cfg-reeve"}, "editor": None,
               "userContentEdits": {"totalCount": 0, "nodes": []}}
    issue = (world.get("gissues") or {}).get(n, default)
    print(json.dumps({"data": {"repository": {"issue": issue}}}))
    sys.exit(0)
if argv[0] != "api" or len(argv) != 2:
    sys.exit(1)
path = argv[1]
if path.startswith("repos/cfg-is/cfgms/issues?"):
    page = int(path.split("&page=")[1].split("&")[0])
    print(json.dumps(world.get("issues", [])[(page - 1) * 100:page * 100]))
elif path.startswith("repos/cfg-is/cfgms/pulls?head=cfg-is:adr/issue-"):
    n = path.split("adr/issue-")[1].split("&")[0]
    print(json.dumps(world.get("prs", {}).get(n, [])))
elif path.startswith("repos/cfg-is/cfgms/git/matching-refs/heads/adr/issue-"):
    n = path.rsplit("adr/issue-", 1)[1]
    print(json.dumps([{"ref": r} for r in world.get("refs", {}).get(n, [])]))
elif path.startswith("repos/cfg-is/cfgms/git/trees/"):
    # develop -> docs -> architecture -> decisions, as the git trees API
    ref = path.rsplit("/", 1)[1]
    folders = {"develop": ("docs", "a" * 40), "a" * 40: ("architecture", "b" * 40),
               "b" * 40: ("decisions", "c" * 40)}
    if ref in folders:
        name, sha = folders[ref]
        tree = [{"path": name, "mode": "040000", "type": "tree", "sha": sha}]
    elif ref == "c" * 40:
        tree = [{"path": f, "mode": "100644", "type": "blob", "sha": "d" * 40}
                for f in world.get("decisions", ["001-first.md"])]
    else:
        sys.exit(1)
    print(json.dumps({"truncated": False, "tree": tree}))
else:
    sys.exit(1)
'''

PUBLISH_FAKE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
world = json.load(open(os.environ["FAKE_GH_WORLD"]))
n = sys.argv[1]
with open(os.environ["FAKE_PUBLISH_LOG"], "a") as fh:
    fh.write(n + "\n")
r = world.get("publish", {}).get(n, {"out": "ADR_PUBLISH:opened https://github.com/cfg-is/cfgms/pull/9%s" % n})
if r.get("hang"):
    # its clone folder, as adr_publish.py makes it (tempfile, so TMPDIR)
    import tempfile
    clone = tempfile.mkdtemp(prefix="adr-publish-")
    with open(os.environ["FAKE_CLONE_DIR"], "w") as fh:
        fh.write(clone)
    # a child in the same process group, as gh or git under publish
    child = subprocess.Popen(["sleep", "60"])
    with open(os.environ["FAKE_CHILD_PID"], "w") as fh:
        fh.write(str(child.pid))
    time.sleep(60)
if r.get("err"):
    sys.stderr.write(r["err"] + "\n")
print(r["out"])
sys.exit(r.get("rc", 0 if r["out"].startswith(("ADR_PUBLISH:opened", "ADR_PUBLISH:exists")) else 1))
'''

REEVE = {"login": "cfg-reeve[bot]", "type": "Bot"}
RATE = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"


def issue(number, body=ADR_BODY, user=REEVE, labels=("internal",), pr=False):
    i = {"number": number, "body": body, "user": dict(user), "labels": [{"name": l} for l in labels]}
    if pr:
        i["pull_request"] = {"url": "x"}
    return i


def gissue(number, **over):
    g = {"number": number, "locked": True, "body": ADR_BODY, "lastEditedAt": None,
         "author": {"__typename": "Bot", "login": "cfg-reeve"}, "editor": None,
         "userContentEdits": {"totalCount": 0, "nodes": []}}
    g.update(over)
    return g


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie (reaped later by init) counts as gone
    try:
        with open("/proc/%d/stat" % pid) as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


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
        self.child_pid = self.root / "child.pid"
        self.clone_dir = self.root / "clone.dir"
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()

    def tearDown(self):
        if self.child_pid.exists():
            try:
                os.kill(int(self.child_pid.read_text()), 9)
            except (OSError, ValueError):
                pass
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
                   FAKE_GH_WORLD=str(self.world), FAKE_GH_LOG=str(self.log), FAKE_ADR_BODY=ADR_BODY,
                   FAKE_PUBLISH_LOG=str(self.plog), FAKE_CHILD_PID=str(self.child_pid),
                   FAKE_CLONE_DIR=str(self.clone_dir), TMPDIR=str(self.tmp),
                   PYTHONDONTWRITEBYTECODE="1")
        if not real_publish:
            env["CFGMS_TEST_ADR_PUBLISH"] = str(self.publish)
        env.update(env_extra or {})
        r = subprocess.run(["bash", PO_ACT, "adr-publish-sweep"] + list(args), capture_output=True,
                           text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, expect_rc, r.stdout + r.stderr)
        self.calls = [json.loads(l) for l in self.log.read_text().splitlines()]
        self.published = self.plog.read_text().split()
        self.lines = r.stdout.splitlines()
        self.stderr = r.stderr
        return r

    def done(self, published=0, exists=0, refused=0, deferred=0, error=0):
        return ("ADR_PUBLISH_SWEEP:done:published=%d:exists=%d:refused=%d:deferred=%d:error=%d"
                % (published, exists, refused, deferred, error))

    # --- the list and the filter -------------------------------------------

    def test_no_issues(self):
        self.sweep({"issues": []})
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP:none"])
        self.assertEqual(len(self.calls), 1)
        list_call = self.calls[0][1]
        self.assertIn("creator=cfg-reeve%5Bbot%5D", list_call)
        self.assertIn("state=open", list_call)
        self.assertIn("labels=internal", list_call)
        self.assertIn("&page=1", list_call)
        self.assertEqual(self.published, [])

    def test_other_creators_and_non_adr_bodies_are_ignored(self):
        self.sweep({"issues": [
            issue(1, user={"login": "founder-a", "type": "User"}),
            issue(2, user={"login": "cfg-reeve[bot]", "type": "User"}),
            issue(3, body="An epic about `<!-- adr-publish begin` lines, quoted in a line.\n"),
            issue(4, body="No marker at all.\n"),
            issue(5, labels=("story",)),
            issue(6, pr=True),
            issue(7, body=None),
            issue(8, labels=()),
        ]})
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP:none"])
        self.assertEqual(self.published, [])
        self.assertEqual(len(self.calls), 1)

    def test_a_reeve_story_with_a_valid_block_is_skipped_and_said(self):
        """Only a file-adr issue (the one label `internal`) is published;
        Reeve's stories, bugs and epics carry more labels. The preflight
        holds them, so the sweep says why it does not publish them."""
        self.sweep({"issues": [issue(6746, labels=("bug", "story", "internal")),
                               issue(11, labels=("internal", "story")),
                               issue(12, labels=("epic", "internal")),
                               issue(13, labels=("internal", "x\nADR_PUBLISHED:1:y"))]})
        self.assertEqual(self.lines, ["ADR_PUBLISH_SKIPPED:6746:labels bug,story,internal",
                                      "ADR_PUBLISH_SKIPPED:11:labels internal,story",
                                      "ADR_PUBLISH_SKIPPED:12:labels epic,internal",
                                      "ADR_PUBLISH_SKIPPED:13:labels internal,x?ADR_PUBLISHED:1:y",
                                      "ADR_PUBLISH_SWEEP:none"])
        self.assertEqual(self.published, [])
        self.assertEqual(len(self.calls), 1)

    def test_a_skipped_issue_does_not_stop_a_due_one(self):
        self.sweep({"issues": [issue(6, labels=("story", "internal")), issue(7)]})
        self.assertEqual(self.lines[0], "ADR_PUBLISH_SKIPPED:6:labels story,internal")
        self.assertEqual(self.published, ["7"])
        self.assertEqual(self.lines[-1], self.done(published=1))

    def test_an_issue_on_two_pages_is_taken_once(self):
        """The list can shift between page reads, so an issue can come back
        on the next page: it is published (or skipped) once."""
        filler = [issue(1000 + k, body="Epic text.\n") for k in range(99)]
        story = issue(6, labels=("story", "internal"))
        self.sweep({"issues": filler + [issue(7), issue(7), story, story]})
        self.assertEqual(self.published, ["7"])
        self.assertEqual(self.lines.count("ADR_PUBLISH_SKIPPED:6:labels story,internal"), 1)
        self.assertEqual(sum(1 for c in self.calls if "pulls?head" in c[1]), 1)
        self.assertEqual(self.lines[-1], self.done(published=1))

    def test_every_page_of_the_list_is_read(self):
        """The ADR issue on the second page is published: no issue is dropped
        for being old."""
        filler = [issue(1000 + k, body="Epic text.\n") for k in range(100)]
        self.sweep({"issues": filler + [issue(7)]})
        self.assertEqual(self.published, ["7"])
        pages = [c[1] for c in self.calls if "issues?" in c[1]]
        self.assertEqual(len(pages), 2)
        self.assertTrue(pages[1].endswith("&page=2"))
        self.assertFalse(any("NOTE" in l for l in self.lines))

    def test_a_list_longer_than_twenty_pages_says_so(self):
        filler = [issue(5000 + k, body="Epic text.\n") for k in range(2000)]
        self.sweep({"issues": [issue(7)] + filler})
        self.assertIn("ADR_PUBLISH_SWEEP_NOTE:list_truncated (20 pages read)", self.lines)
        self.assertEqual(self.published, ["7"])

    # --- the cheap skips ----------------------------------------------------

    def test_one_due_issue_is_published(self):
        self.sweep({"issues": [issue(7)]})
        self.assertEqual(self.published, ["7"])
        self.assertIn("ADR_PUBLISHED:7:https://github.com/cfg-is/cfgms/pull/97", self.lines)
        self.assertEqual(self.lines[-1], self.done(published=1))

    def test_existing_pr_is_skipped(self):
        self.sweep({"issues": [issue(7)], "prs": {"7": [
            {"number": 55, "state": "closed", "merged_at": "2026-12-01T00:00:00Z",
             "html_url": "https://github.com/cfg-is/cfgms/pull/55"}]}})
        self.assertEqual(self.published, [])
        self.assertIn("ADR_PUBLISH_EXISTS:7:pr:55:merged:https://github.com/cfg-is/cfgms/pull/55", self.lines)
        self.assertFalse(any("matching-refs" in " ".join(c) for c in self.calls))
        self.assertFalse(any(c[:2] == ["api", "graphql"] for c in self.calls))

    def test_a_hostile_pr_url_cannot_make_an_output_line(self):
        self.sweep({"issues": [issue(7)], "prs": {"7": [
            {"number": 55, "state": "open", "html_url": "https://x\nADR_PUBLISHED:1:x"}]}})
        self.assertNotIn("ADR_PUBLISHED:1:x", self.lines)
        self.assertIn("ADR_PUBLISH_EXISTS:7:pr:55:open:https://x?ADR_PUBLISHED:1:x", self.lines)

    def test_existing_branch_is_skipped(self):
        self.sweep({"issues": [issue(7)], "refs": {"7": ["refs/heads/adr/issue-7"]}})
        self.assertEqual(self.published, [])
        self.assertIn("ADR_PUBLISH_EXISTS:7:branch_no_pr:adr/issue-7", self.lines)

    def test_a_longer_branch_name_is_not_this_issues_branch(self):
        """matching-refs is a prefix match: adr/issue-70 is not adr/issue-7."""
        self.sweep({"issues": [issue(7)], "refs": {"7": ["refs/heads/adr/issue-70"]}})
        self.assertEqual(self.published, ["7"])

    # --- the read-only checks and the publish run -----------------------------

    def test_a_check_refusal_takes_no_run(self):
        """Refused issues cannot hold back good ones: four refused by the
        read-only checks, then three good ones, all three published."""
        bad = {str(n): gissue(n, locked=False) for n in (11, 12, 13, 14)}
        self.sweep({"issues": [issue(n) for n in range(11, 18)], "gissues": bad})
        self.assertEqual(self.published, ["15", "16", "17"])
        for n in (11, 12, 13, 14):
            self.assertIn("ADR_PUBLISH_REFUSED:%d:issue_not_locked " % n, self.lines)
        self.assertEqual(self.lines[-1], self.done(published=3, refused=4))

    def test_a_target_refusal_on_develop_takes_no_run(self):
        """check_develop_target runs in the sweep too: an ADR number another
        file holds, or a path that exists, is refused with no publish run."""
        self.sweep({"issues": [issue(n) for n in (11, 12, 13, 14, 15)],
                    "gissues": {"11": gissue(11, body=ADR_BODY.replace("041-x", "042-y").replace("ADR-041", "ADR-042")),
                                "12": gissue(12, body=ADR_BODY.replace("041-x", "043-z").replace("ADR-041", "ADR-043"))},
                    "decisions": ["001-first.md", "042-other.md", "043-z.md"]})
        self.assertIn("ADR_PUBLISH_REFUSED:11:adr_number_taken 042-other.md", self.lines)
        self.assertIn("ADR_PUBLISH_REFUSED:12:path_exists_on_develop 043-z.md", self.lines)
        self.assertEqual(self.published, ["13", "14", "15"])
        self.assertEqual(self.lines[-1], self.done(published=3, refused=2))

    def test_a_crashing_check_is_an_error_and_the_others_go_on(self):
        self.sweep({"issues": [issue(7), issue(8)], "gissues": {"7": gissue(7, author="x")}})
        self.assertIn("ADR_PUBLISH_ERROR:7:check_crashed AttributeError", self.lines)
        self.assertEqual(self.published, ["8"])
        self.assertEqual(self.lines[-1], self.done(published=1, error=1))
        self.assertNotIn("Traceback", self.stderr)

    def test_check_refusals_print_the_reason(self):
        self.sweep({"issues": [issue(7), issue(8)], "gissues": {
            "7": gissue(7, author={"__typename": "User", "login": "mallory"})}})
        self.assertIn("ADR_PUBLISH_REFUSED:7:author_not_reeve mallory", self.lines)
        self.assertEqual(self.published, ["8"])

    def test_refusal_passes_through_and_the_others_continue(self):
        self.sweep({"issues": [issue(9), issue(7), issue(8)], "publish": {
            "8": {"out": "ADR_PUBLISH:refused:path_exists docs/architecture/decisions/041-x.md"}}})
        self.assertEqual(self.published, ["7", "8", "9"])
        self.assertIn("ADR_PUBLISH_REFUSED:8:path_exists docs/architecture/decisions/041-x.md", self.lines)
        self.assertIn("ADR_PUBLISHED:7:https://github.com/cfg-is/cfgms/pull/97", self.lines)
        self.assertIn("ADR_PUBLISHED:9:https://github.com/cfg-is/cfgms/pull/99", self.lines)
        self.assertEqual(self.lines[-1], self.done(published=2, refused=1))

    def test_real_adr_publish_runs_after_the_checks(self):
        """The real adr_publish.py runs (no stand-in). The checks pass, then
        publish stops at its own PR read: the refusal is printed, with no
        clone and no pr create."""
        self.sweep({"issues": [issue(7)], "fail": {"pr list": "gh: HTTP 502"}}, real_publish=True)
        self.assertIn("ADR_PUBLISH_REFUSED:7:pr_list_failed gh: HTTP 502", self.lines)
        self.assertTrue(any(c[:2] == ["pr", "list"] for c in self.calls))
        self.assertFalse(any(c[:2] == ["repo", "clone"] for c in self.calls))
        self.assertFalse(any(c[:2] == ["pr", "create"] for c in self.calls))

    def test_publish_exists_line_passes_through_and_takes_no_run(self):
        exists = {str(n): {"out": "ADR_PUBLISH:exists branch adr/issue-%d" % n} for n in (11, 12, 13)}
        self.sweep({"issues": [issue(n) for n in (11, 12, 13, 14)], "publish": exists})
        self.assertIn("ADR_PUBLISH_EXISTS:11:branch adr/issue-11", self.lines)
        self.assertEqual(self.published, ["11", "12", "13", "14"])
        self.assertEqual(self.lines[-1], self.done(published=1, exists=3))

    def test_opened_with_a_failing_exit_is_not_published(self):
        self.sweep({"issues": [issue(7)], "publish": {
            "7": {"out": "ADR_PUBLISH:opened https://github.com/cfg-is/cfgms/pull/97", "rc": 1}}})
        self.assertFalse(any(l.startswith("ADR_PUBLISHED:") for l in self.lines))
        self.assertIn("ADR_PUBLISH_REFUSED:7:no_result exit_1 ", self.lines)

    def test_publish_with_no_result_line_gives_the_last_stderr_line(self):
        self.sweep({"issues": [issue(7)], "publish": {
            "7": {"out": "Traceback", "rc": 1, "err": "Traceback\nValueError: bad\x1b[31m thing"}}})
        self.assertIn("ADR_PUBLISH_REFUSED:7:no_result exit_1 ValueError: bad??31m thing", self.lines)

    def test_a_malformed_block_is_refused_not_skipped(self):
        """A line that starts with the marker but is not a good begin line is
        held by the preflight, so the sweep reports the refusal of the checks:
        the hold is never silent."""
        body = "<!-- adr-publish begin path=\"x\" -->\n# ADR-041: X\n<!-- adr-publish end -->\n"
        self.sweep({"issues": [issue(7, body=body)], "gissues": {"7": gissue(7, body=body)}})
        self.assertIn("ADR_PUBLISH_REFUSED:7:malformed_marker line 1", self.lines)
        self.assertEqual(self.published, [])

    def test_timeout_kills_the_process_group(self):
        """The publish and its child (in its own session) are killed at the
        timeout: the sweep goes on at once. Killing only the publish, or a
        group that is not its own, leaves the child holding the pipes for
        its full 60 seconds."""
        start = time.monotonic()
        self.sweep({"issues": [issue(7), issue(8)], "publish": {"7": {"hang": True, "out": "x"}}},
                   env_extra={"CFGMS_TEST_ADR_PUBLISH_TIMEOUT": "2"})
        self.assertLess(time.monotonic() - start, 30, "the sweep waited for the publish's child")
        self.assertIn("ADR_PUBLISH_ERROR:7:timeout 2s", self.lines)
        self.assertEqual(self.published, ["7", "8"])
        self.assertEqual(self.lines[-1], self.done(published=1, error=1))
        clone = self.clone_dir.read_text()
        self.assertTrue(clone.startswith(str(self.tmp) + "/adr-sweep-run-"), clone)
        self.assertFalse(os.path.exists(clone), "the killed run's clone folder was left")
        self.assertEqual(os.listdir(self.tmp), [])
        pid = int(self.child_pid.read_text())
        for _ in range(20):
            if not pid_alive(pid):
                break
            time.sleep(0.1)
        self.assertFalse(pid_alive(pid), "the publish's child was left running")

    def test_a_bad_timeout_setting_falls_back(self):
        for value in ("abc", "0", "-5", "1e3"):
            with self.subTest(value=value):
                self.sweep({"issues": [issue(7)]}, env_extra={"CFGMS_TEST_ADR_PUBLISH_TIMEOUT": value})
                self.assertEqual(self.published, ["7"])
                self.assertEqual(self.lines[-1], self.done(published=1))
                self.assertNotIn("Traceback", self.stderr)

    def test_each_run_has_its_own_temporary_folder_removed_after(self):
        self.sweep({"issues": [issue(7), issue(8)]})
        self.assertEqual(self.published, ["7", "8"])
        self.assertEqual(os.listdir(self.tmp), [])

    # --- the cap ------------------------------------------------------------

    def test_cap(self):
        self.sweep({"issues": [issue(n) for n in (11, 12, 13, 14, 15)],
                    "prs": {"12": [{"number": 3, "state": "open", "html_url": "u"}]}})
        self.assertEqual(self.published, ["11", "13", "14"])
        self.assertIn("ADR_PUBLISH_EXISTS:12:pr:3:open:u", self.lines)
        self.assertIn("ADR_PUBLISH_DEFERRED:15:cap_3", self.lines)
        self.assertEqual(self.lines[-1], self.done(published=3, exists=1, deferred=1))

    def test_publish_refusals_count_against_the_cap(self):
        """A refusal of adr_publish.py itself (after the checks passed) spent a
        run; a refusal of the read-only checks did not."""
        self.sweep({"issues": [issue(n) for n in (10, 11, 12, 13, 14)],
                    "gissues": {"10": gissue(10, locked=False)},
                    "publish": {"11": {"out": "ADR_PUBLISH:refused:path_exists x"}}})
        self.assertEqual(self.published, ["11", "12", "13"])
        self.assertIn("ADR_PUBLISH_DEFERRED:14:cap_3", self.lines)
        self.assertEqual(self.lines[-1], self.done(published=2, refused=2, deferred=1))

    # --- rate limits ----------------------------------------------------------

    def test_rate_limit_on_the_list_aborts(self):
        self.sweep({"issues": [issue(7)], "fail": {"issues?": RATE}}, expect_rc=75)
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP_ABORTED:rate_limited"])
        self.assertEqual(self.published, [])

    def test_rate_limit_on_a_pr_read_aborts(self):
        self.sweep({"issues": [issue(7), issue(8)], "fail": {
            "adr/issue-8&": "gh: You have exceeded a secondary rate limit (HTTP 403)"}}, expect_rc=75)
        self.assertEqual(self.published, ["7"])
        self.assertEqual(self.lines[-1], "ADR_PUBLISH_SWEEP_ABORTED:rate_limited")

    def test_rate_limit_on_the_branch_read_aborts(self):
        self.sweep({"issues": [issue(7)], "fail": {"matching-refs": RATE}}, expect_rc=75)
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP_ABORTED:rate_limited"])
        self.assertEqual(self.published, [])

    def test_rate_limit_in_the_checks_aborts(self):
        self.sweep({"issues": [issue(7)], "fail": {"graphql": RATE}}, expect_rc=75)
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP_ABORTED:rate_limited"])
        self.assertEqual(self.published, [])

    def test_rate_limit_in_the_target_check_aborts(self):
        self.sweep({"issues": [issue(7)], "fail": {"git/trees": RATE}}, expect_rc=75)
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP_ABORTED:rate_limited"])
        self.assertEqual(self.published, [])

    def test_rate_limit_in_a_publish_refusal_aborts_the_rest(self):
        self.sweep({"issues": [issue(7), issue(8), issue(9)], "publish": {
            "8": {"out": "ADR_PUBLISH:refused:pr_list_failed gh: API rate limit exceeded for user ID 1."}}},
            expect_rc=75)
        self.assertEqual(self.published, ["7", "8"])
        self.assertIn("ADR_PUBLISHED:7:https://github.com/cfg-is/cfgms/pull/97", self.lines)
        self.assertEqual(self.lines[-1], "ADR_PUBLISH_SWEEP_ABORTED:rate_limited")
        self.assertFalse(any(l.startswith("ADR_PUBLISH_REFUSED:8") for l in self.lines))

    def test_rate_limit_in_a_refused_runs_stderr_aborts(self):
        self.sweep({"issues": [issue(7), issue(8)], "publish": {
            "7": {"out": "ADR_PUBLISH:refused:clone_failed exit 128", "err": RATE}}}, expect_rc=75)
        self.assertEqual(self.published, ["7"])
        self.assertEqual(self.lines[-1], "ADR_PUBLISH_SWEEP_ABORTED:rate_limited")

    def test_rate_limit_in_a_no_result_runs_stderr_aborts(self):
        self.sweep({"issues": [issue(7), issue(8)], "publish": {
            "7": {"out": "", "rc": 1, "err": RATE}}}, expect_rc=75)
        self.assertEqual(self.published, ["7"])
        self.assertEqual(self.lines[-1], "ADR_PUBLISH_SWEEP_ABORTED:rate_limited")

    def test_rate_limit_words_in_a_plain_refusal_are_data(self):
        """Only a gh/git failure reason is read for a rate limit: a file name
        with the words in it is a plain refusal, not exit 75."""
        self.sweep({"issues": [issue(7), issue(8)], "publish": {
            "7": {"out": "ADR_PUBLISH:refused:adr_number_taken 044-api-rate-limits.md"}}})
        self.assertIn("ADR_PUBLISH_REFUSED:7:adr_number_taken 044-api-rate-limits.md", self.lines)
        self.assertEqual(self.published, ["7", "8"])
        self.assertEqual(self.lines[-1], self.done(published=1, refused=1))

    # --- errors ---------------------------------------------------------------

    def test_a_failed_pr_read_does_not_stop_the_others(self):
        self.sweep({"issues": [issue(7), issue(8)], "fail": {"adr/issue-7&": "gh: HTTP 502"}})
        self.assertIn("ADR_PUBLISH_ERROR:7:pr_read_failed", self.lines)
        self.assertEqual(self.published, ["8"])

    def test_a_failed_branch_read_does_not_stop_the_others(self):
        self.sweep({"issues": [issue(7), issue(8)], "fail": {"heads/adr/issue-7": "gh: HTTP 502"}})
        self.assertIn("ADR_PUBLISH_ERROR:7:branch_read_failed", self.lines)
        self.assertEqual(self.published, ["8"])
        self.assertEqual(self.lines[-1], self.done(published=1, error=1))

    def test_list_read_failure(self):
        self.sweep({"fail": {"issues?": "gh: HTTP 502"}}, expect_rc=1)
        self.assertEqual(self.lines, ["ADR_PUBLISH_SWEEP_FAILED:list_read"])

    def test_an_invalid_base_branch_stops_cleanly(self):
        """po-act.sh checks CFGMS_BASE_BRANCH (lib/base-branch.sh) before any
        subcommand: one ERROR line, exit 2, no traceback, no gh call. The
        sweep's own ADR_PUBLISH_SWEEP_FAILED:config (an import failure of
        adr_publish.py or the preflight) is the guard behind it."""
        r = self.sweep({"issues": [issue(7)]}, expect_rc=2, env_extra={"CFGMS_BASE_BRANCH": "bad branch;"})
        self.assertIn("ERROR: CFGMS_BASE_BRANCH", r.stderr)
        self.assertIn("is not a plain branch name", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.lines, [])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.published, [])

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
