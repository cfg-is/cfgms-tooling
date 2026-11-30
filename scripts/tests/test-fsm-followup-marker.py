#!/usr/bin/env python3
"""
Tests: the `<!-- owner-followup -->` marker on follow-up drafts.

  * every follow-up draft an epic run's supervisor files starts with the
    marker line and a blank line (scripts/fsm/epic.py file_followups);
  * an owner cannot set or fake a reserved routing marker
    (`<!-- owner-followup -->`, `<!-- private-security-draft -->`), in any case
    or spacing (scripts/fsm/outputs.py strip_reserved_markers);
  * the marker is still line 1 of the draft body that the real
    `pipeline-helper.sh create-fix-issue --defer` path hands to GitHub
    (fake `gh` from fsm_fakes; no network).

Run: python3 .claude/tooling/scripts/tests/test-fsm-followup-marker.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(SCRIPTS / "fsm"))

import outputs  # noqa: E402
from fsm_epiclib import EpicCase, DONE, submit, write  # noqa: E402

MARKER = "<!-- owner-followup -->"
FORGED = [
    "<!-- owner-followup -->",
    "  <!-- owner-followup -->  ",
    "<!--OWNER-FOLLOWUP-->",
    "<!--   Owner-Followup\t-->",
    "<!-- private-security-draft -->",
    "\t<!--PRIVATE-SECURITY-DRAFT   -->",
    "<!-- Private-Security-Draft-->",
]


class TestStripReservedMarkers(unittest.TestCase):
    """The rule on its own, without sanitize(): it must hold even if
    sanitize's general HTML-comment removal changes."""

    def test_each_forged_marker_line_is_removed(self):
        for m in FORGED:
            with self.subTest(marker=m):
                out = outputs.strip_reserved_markers(f"{m}\nreal text\n")
                self.assertNotRegex(out.lower(), r"owner-followup|private-security-draft")
                self.assertIn("real text", out)

    def test_marker_inside_a_line_is_removed(self):
        out = outputs.strip_reserved_markers("see <!-- OWNER-followup --> here")
        self.assertEqual(out, "see  here")

    def test_a_marker_reassembled_by_a_removal_is_removed(self):
        out = outputs.strip_reserved_markers("<!-- owner<!-- owner-followup -->-followup -->x")
        self.assertNotIn("owner-followup", out)

    def test_other_comments_are_left_to_sanitize(self):
        self.assertEqual(outputs.strip_reserved_markers("<!-- note -->"), "<!-- note -->")


class TestParseFollowups(unittest.TestCase):
    def test_owner_markers_never_reach_a_parsed_followup(self):
        for m in FORGED:
            with self.subTest(marker=m):
                data = json.dumps([{"title": f"{m} T", "body": f"{m}\n\nBody text\n{m}\n"}])
                fups, probs = outputs.parse_followups(data, epic=7)
                self.assertEqual(probs, [])
                self.assertEqual(len(fups), 1)
                for field in ("title", "body"):
                    self.assertNotRegex(fups[0][field].lower(),
                                        r"owner-followup|private-security-draft")
                self.assertEqual(fups[0]["body"], "Body text")

    def test_strip_is_applied_even_if_sanitize_keeps_comments(self):
        """sanitize() removes every HTML comment today, which hides whether
        parse_followups calls strip_reserved_markers at all. With a sanitize
        that keeps comments, the reserved markers must still be gone and an
        unrelated comment must stay (so this is the strip rule, nothing else)."""
        real = outputs.sanitize
        outputs.sanitize = lambda text, max_len=60000: (text or "").strip()
        self.addCleanup(setattr, outputs, "sanitize", real)
        data = json.dumps([{"title": "<!--OWNER-FOLLOWUP--> T",
                            "body": "<!-- owner-followup -->\n<!-- private-security-draft -->\n"
                                    "<!-- note -->\nBody"}])
        fups, _ = outputs.parse_followups(data, epic=7)
        self.assertEqual(fups[0]["title"], "T")
        self.assertEqual(fups[0]["body"], "<!-- note -->\nBody")


class TestEpicRunFollowupDraft(EpicCase):
    def test_draft_body_starts_with_the_marker_and_owner_markers_are_gone(self):
        body = ("<!-- owner-followup -->\n\n<!--PRIVATE-SECURITY-DRAFT-->\n"
                "TestX fails one run in ten.\n  <!-- Owner-Followup -->  \n")
        fups = [{"title": "Flaky test in pkg/x", "body": body}]
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n"), submit(1),
             {"op": "out", "name": "followups.json", "content": json.dumps(fups)}],
            [DONE],
        ]})
        self.launch()
        self.merge(self.wait_pr(1))
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)
        calls = [r["argv"] for r in self.f.records("pipeline-helper")
                 if r["argv"][0] == "create-fix-issue"]
        self.assertEqual(len(calls), 1)
        filed = Path(calls[0][2]).read_text()
        lines = filed.split("\n")
        self.assertEqual(lines[0], MARKER)
        self.assertEqual(lines[1], "")
        self.assertEqual(filed.count("owner-followup"), 1)    # only the supervisor's
        self.assertNotIn("private-security-draft", filed.lower())
        self.assertIn("TestX fails one run in ten.", filed)
        # the same file through the real helper path: still line 1 when stored
        tmp = Path(tempfile.mkdtemp(prefix="fsm-followup-marker-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        stored, _ = real_helper_store(tmp, calls[0][2])
        self.assertEqual(stored.split("\n")[:2], [MARKER, ""])
        self.assertEqual(stored.count("owner-followup"), 1)


def real_helper_store(tmp, body_file, *extra):
    """File `body_file` through the real `create-fix-issue --defer` path:
    create-story -> validate-story-body -> project-queue.sh create-draft ->
    `gh api graphql`. The scripts are a directory copy (so project-queue.sh
    finds a test pipeline.yaml two levels up) and `gh` is the fake from
    fsm_fakes, which logs the GraphQL request. Returns (stored body, output)."""
    tmp = Path(tmp)
    scripts = tmp / "claude" / "tooling" / "scripts"
    shutil.copytree(SCRIPTS, scripts, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    (tmp / "claude" / "pipeline.yaml").write_text(
        "project_id: PVT_fakeproject\nstatus_field_id: PVTSSF_fakestatus\n"
        "status_option_Draft: fakedraftopt\n")
    bindir = tmp / "bin"
    bindir.mkdir()
    shutil.copy2(TESTS / "fsm_fakes" / "gh", bindir / "gh")
    log = tmp / "log.jsonl"
    env = {"PATH": f"{bindir}:{os.path.dirname(sys.executable)}:/usr/bin:/bin",
           "HOME": str(tmp), "FSM_FAKE_LOG": str(log),
           "FSM_FAKE_GH_STATE": str(tmp / "gh-state.json"), "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run(["bash", str(scripts / "pipeline-helper.sh"), "create-fix-issue",
                           "Flaky test", str(body_file), "--defer", *extra],
                          capture_output=True, env=env, timeout=120)
    out = proc.stdout.decode() + proc.stderr.decode()
    if proc.returncode != 0 or "CREATED_DRAFT:PVTI_fakedraft01" not in out:
        raise AssertionError(f"helper failed (rc {proc.returncode}): {out}")
    bodies = []
    for line in (log.read_text().splitlines() if log.exists() else []):
        for t in json.loads(line).get("texts", []):
            if "addProjectV2DraftIssue" in t:
                bodies.append(json.loads(t)["variables"]["b"])
    if len(bodies) != 1:
        raise AssertionError(f"expected one stored draft, got {len(bodies)}: {out}")
    return bodies[0], out


class TestRealHelperKeepsMarkerFirst(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fsm-followup-marker-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.body = self.tmp / "followup-0.md"
        self.body.write_text(f"{MARKER}\n\nTestX fails one run in ten.\n")

    def test_marker_is_line_one_of_the_stored_draft(self):
        stored, _ = real_helper_store(self.tmp, self.body)
        self.assertEqual(stored.split("\n")[:2], [MARKER, ""])

    def test_cap_append_does_not_move_line_one(self):
        stored, _ = real_helper_store(self.tmp, self.body, "--cap", "workflow")
        self.assertEqual(stored.split("\n")[:2], [MARKER, ""])
        self.assertIn("<!-- cap: workflow -->", stored)


if __name__ == "__main__":
    unittest.main(verbosity=2)
