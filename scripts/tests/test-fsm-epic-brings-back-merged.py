#!/usr/bin/env python3
"""
Tests: a submit of a slice after its parent merged, from a workspace that holds the old
version (fsm/epic.py `merged_view`, `old_files`, `conflict_text`): the files taken
from the base are named, `--brings-back` keeps them, a conflict gets the commands.

The cases and the helpers are those of test-fsm-epic-carry-merged.py.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-brings-back-merged.py
"""
import importlib.util
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
_spec = importlib.util.spec_from_file_location("carry_merged", HERE / "test-fsm-epic-carry-merged.py")
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)
from fsm_epiclib import DONE, submit, write  # noqa: E402
import epic  # noqa: E402

checkout, prefix, PREFIX, C, A2, X, B1B = M.checkout, M.prefix, M.PREFIX, M.C, M.A2, M.X, M.B1B


class TestMergedParentPath(M.Helpers):
    # --- the merged-parent path: the old version stands in the workspace ---------------
    def test_without_the_flag_the_files_taken_from_the_base_are_named(self):
        # the workspace holds round 2 of slice 1, and x.go exactly as round 1 had it
        self.to_review_fail([[checkout("A2"), write("src/b.go", B1B), write("src/x.go", X),
                              submit(2)], [DONE]])
        self.check_slice_2()
        out = self.submits()[3]["output"]
        self.assertIn("NOTE: These files were taken from origin/develop, because the workspace "
                      "held an older version of a slice that merged: `src/x.go`.", out)
        self.assertIn('--brings-back "<why>"', out)

    OLD_LINE = "fifteen is a line of real content"
    #: the old line 15 of round 1, and an own change of line 8 in the same file
    OWN_A = M.lines(l3="one", l8="line eight, changed by slice 2 itself", l15=OLD_LINE)

    def test_without_the_flag_a_file_with_an_old_hunk_and_an_own_edit_is_named_with_its_old_lines(self):
        self.to_review_fail([[checkout("B1"), write("src/a.go", self.OWN_A), write("src/b.go", B1B),
                              submit(2)], [DONE]])
        self.wait_or_say("round 2 of slice 2", lambda: self.status(2).get("round") == 2
                         and self.status(2).get("state") == "LANDING")
        out = self.submits()[3]["output"]
        self.assertIn("held an older version of a slice that merged: "
                      f'`src/a.go` (old lines: "{self.OLD_LINE}"), `src/x.go`.', out)
        head2 = self.f.remote_head("feature/epic-900-slice-2")
        a_go = self.f.remote_show(head2, "src/a.go")
        self.assertIn("changed by slice 2 itself", a_go)      # the own edit stays
        self.assertNotIn(self.OLD_LINE, a_go)                  # the old hunk does not

    def test_with_the_flag_every_file_that_comes_back_is_named_and_the_old_lines_of_mixed_files(self):
        # the flag is meant for x.go; a.go holds an old hunk and an own edit
        self.to_review_fail([[checkout("B1"), write("src/a.go", self.OWN_A), write("src/b.go", B1B),
                              submit(2, brings_back="slice 2 needs x.go back")], [DONE]])
        self.wait_or_say("round 2 of slice 2", lambda: self.status(2).get("round") == 2
                         and self.status(2).get("state") == "LANDING")
        head2 = self.f.remote_head("feature/epic-900-slice-2")
        self.assertIn(self.OLD_LINE, self.f.remote_show(head2, "src/a.go"))
        out = self.submits()[3]["output"]
        self.assertIn("it is kept as your change: "
                      f'`src/a.go` (old lines: "{self.OLD_LINE}"), `src/x.go`. When you did not '
                      "mean one of these files, take the old lines out and submit again.", out)
        notes = [r for r in self.recs("note") if r.get("brings_back")]
        self.assertEqual([(r["slice"], r["files"], r["old_lines"]) for r in notes],
                         [(2, ["src/a.go", "src/x.go"], {"src/a.go": [self.OLD_LINE]})])

    def test_with_the_flag_the_files_come_back_and_the_answer_and_the_note_name_them(self):
        self.to_review_fail([[checkout("A2"), write("src/b.go", B1B), write("src/x.go", X),
                              submit(2, brings_back="slice 2 needs x.go back")], [DONE]])
        self.wait_or_say("round 2 of slice 2", lambda: self.status(2).get("round") == 2
                         and self.status(2).get("state") == "LANDING")
        head2 = self.f.remote_head("feature/epic-900-slice-2")
        self.assertEqual(self.changed(head2), ["src/b.go", "src/x.go"])
        out = self.submits()[3]["output"]
        self.assertIn("NOTE: --brings-back: these files hold an older version of a slice that "
                      "merged, and it is kept as your change: `src/x.go`. When you did not mean "
                      "one of these files, take the old lines out and submit again.", out)
        notes = [r for r in self.recs("note") if r.get("brings_back")]
        self.assertEqual([(r["slice"], r["files"]) for r in notes], [(2, ["src/x.go"])])

    def test_a_change_that_does_not_merge_with_the_merged_version_gets_the_commands(self):
        own = M.lines(l3="one", l15="fifteen was changed by slice 2 itself")
        self.to_review_fail([[checkout("B1"), write("src/a.go", own), submit(2, expect=1)],
                             [DONE]])
        said = self.submit_said(3)
        out = said["output"]
        self.assertEqual(said["exit"], 1, out)
        self.assertIn("Slice 1 has merged, and your workspace holds an older version of it. Your "
                      "change does not merge with the merged version in: `src/a.go`.", out)
        self.assertIn("1. git fetch origin  2. git merge origin/develop  3. for each file: do NOT "
                      "check it out; resolve the conflict, keep your own changes and the merged "
                      "version of slice 1 (git show origin/develop:<file>)", out)
        self.assertNotIn("Merge the newest round", out)
        self.assertIn("This request used no round", out)


if __name__ == "__main__":
    unittest.main()
