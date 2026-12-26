#!/usr/bin/env python3
"""
Tests: the reviewer's banned phrases at `slice-submit`
(scripts/fsm/banned_phrases.py, epic.py banned_hits).

  * the list is read from the acceptance reviewer's file on the base branch;
    no file or no list: no check;
  * an added line with a phrase is refused before a round is taken, and the
    answer names the file, the line and the phrase; the repaired slice is
    round 1;
  * a Deferred line, a removed line, a moved line and an old line are no hit;
  * the owner cannot change the list with its own copy of the file.

Same harness as test-fsm-epic.py (fsm_epiclib.py).

Run: python3 .claude/tooling/scripts/tests/test-fsm-banned-phrases.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_epiclib import EpicCase, DONE, submit, write  # noqa: E402

import banned_phrases as B  # noqa: E402

REVIEWER = """# Acceptance Reviewer

4. **Correctness** - logic errors
   - `not a phrase`
5. **Banned-phrase scan on diff additions** - grep the added lines for:
   - `for now`
   - `simulate`

   Any newly-introduced match is a finding.
   - `also not a phrase`
"""


class TestList(unittest.TestCase):
    def test_the_list_below_the_heading_and_nothing_else(self):
        self.assertEqual(B.phrases(REVIEWER), ["for now", "simulate"])
        self.assertEqual(B.phrases(REVIEWER.replace("for:\n", "for:\n\n")), ["for now", "simulate"])
        for text in ("", None, "# x\n- `for now`\n", "5. **Banned-phrase scan** x:\n\nprose\n- `for now`\n"):
            self.assertEqual(B.phrases(text), [], text)

    def test_hits(self):
        words = ["for now", "simulate"]
        added = [("a.go", [(3, "// For Now it is empty"), (4, "x := 1"), (9, "errSimulated := 1"),
                           (10, "// Deferred: tracked in #12 - empty for now"),
                           (11, "\t// moved for now"), (12, "// deferred for now")])]
        self.assertEqual(B.hits(added, ["// moved for now"], words),
                         [("a.go", 3, "for now"), ("a.go", 9, "simulate"), ("a.go", 12, "for now")])
        self.assertEqual(B.hits(added, [], []), [])

    def test_the_answer_is_bounded(self):
        found = [("d/" * 200 + "a.go", i, "for now") for i in range(1, 200)]
        self.assertLess(len(B.refusal(found)), 2000)
        self.assertIn("and 187 more", B.refusal(found))
        self.assertTrue(B.refusal(found).endswith("This request used no round."))


class TestSubmit(EpicCase):
    def test_a_phrase_is_refused_with_no_round_and_the_repaired_slice_is_round_1(self):
        self.f.commit_on("develop", {B.REVIEWER_FILE: REVIEWER, "src/old.go": "package src\n\n// old for now\n"})
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n\n// Empty for now.\n"),
             submit(1, expect=1),
             write("src/a.go", "package src\n\n// Empty: the caller fills it.\n"),
             submit(1)],
            [DONE],
        ]})
        self.launch()
        pr = self.wait_pr(1)
        first, second = self.submits()[:2]
        self.assertIn('src/a.go:3 "for now"', first["output"])
        self.assertIn("This request used no round.", first["output"])
        self.assertEqual(second["exit"], 0, second)
        self.assertEqual(self.status(1)["round"], 1)
        self.assertEqual([r["event"] for r in self.recs("slice_transition") if r["slice"] == 1][:1], ["submitted"])
        self.assertEqual([r["banned_phrases"] for r in self.recs("note") if "banned_phrases" in r], [1])
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)

    def test_the_list_is_the_one_on_the_base_branch_now(self):
        # Not the owner's copy in the workspace, and not the one of the older
        # commit the workspace is built on.
        self.f.commit_on("develop", {B.REVIEWER_FILE: REVIEWER.replace("for now", "old phrase")})
        self.f.plan({"owner": [
            [write(B.REVIEWER_FILE, REVIEWER.replace("for now", "own phrase")),
             {"op": "wait_flag", "name": "moved"},
             write("src/a.go", "package src\n\n// Empty for now.\n"), submit(1, expect=1)],
            [{"op": "out", "name": "blocked.md", "content": "stop\n"}],
        ]})
        self.launch()
        self.wait_for("turn 1", lambda: self.recs("owner_turn_start"))
        self.f.commit_on("develop", {B.REVIEWER_FILE: REVIEWER})
        self.f.docker_state.mkdir(parents=True, exist_ok=True)
        (self.f.docker_state / "flag-moved").write_text("1")
        self.wait_for("the submit", lambda: self.submits())
        self.assertIn('src/a.go:3 "for now"', self.submits()[0]["output"])
        self.finish()

    def test_no_list_on_the_base_branch_checks_nothing(self):
        self.f.plan({"owner": [
            [write("src/a.go", "package src\n\n// Empty for now.\n"),
             submit(1)],
            [DONE],
        ]})
        self.launch()
        pr = self.wait_pr(1)
        self.assertEqual(self.submits()[0]["exit"], 0)
        self.merge(pr)
        rc, out = self.finish()
        self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
