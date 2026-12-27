#!/usr/bin/env python3
"""
Tests: `slice-submit --brings-back "<why>"` and the lines that count
(fsm/epic.py `reintroduced`, `real_line`). A first submit that brings back
content that a merged slice took out is refused with no round, unless the owner
gives a reason; only lines with real content count.

The cases and the helpers are those of test-fsm-epic-carry-merged.py.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-brings-back.py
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


class TestBringsBack(M.Helpers):
    def test_brings_back_on_purpose_is_taken_and_recorded(self):
        # a part that slice 1 took out in round 2 is delivered by slice 3 on purpose
        self.run_to_the_first_submit_of_slice_3(PREFIX, [
            checkout("A1"), write("src/c.go", C),
            submit(3, brings_back="the osquery part moved here from slice 1")])
        head3 = self.f.remote_head("feature/epic-900-slice-3") if self.pr_or_say(3) else ""
        self.assertEqual(self.changed(head3), ["src/a.go", "src/c.go", "src/x.go"])
        self.assertEqual(self.status(3)["round"], 1)
        notes = [r for r in self.recs("note") if r.get("brings_back")]
        self.assertEqual(len(notes), 1)
        self.assertEqual((notes[0]["slice"], notes[0]["brings_back"], notes[0]["files"]),
                         (3, "the osquery part moved here from slice 1", ["src/a.go", "src/x.go"]))

    def test_the_reason_of_brings_back_goes_nowhere_public(self):
        self.run_to_the_first_submit_of_slice_3(PREFIX, [
            checkout("A1"), write("src/c.go", C),
            submit(3, brings_back="the osquery part moved here from slice 1")])
        pr3 = self.pr_or_say(3)
        state = self.f.gh()
        body = [p for p in state["prs"] if p["number"] == pr3["number"]][0]
        self.assertNotIn("osquery part moved", json.dumps(body))
        self.assertNotIn("osquery part moved", self.f.remote_show(
            self.f.remote_head("feature/epic-900-slice-3"), "src/c.go"))

    def test_brings_back_without_something_to_bring_back_changes_nothing(self):
        self.run_to_the_first_submit_of_slice_3(PREFIX, [
            self.fetch(), self.g("checkout", "-q", "-f", "origin/develop"), write("src/c.go", C),
            submit(3, brings_back="the osquery part moved here from slice 1")])
        self.pr_or_say(3)
        self.assertEqual(self.changed(self.f.remote_head("feature/epic-900-slice-3")), ["src/c.go"])
        self.assertEqual([r for r in self.recs("note") if r.get("brings_back")], [])

    def test_lines_without_real_content_are_not_brought_back(self):
        # round 1 of slice 1 had a file of braces, an import and short lines: not content
        noise = 'package src\n\nimport "fmt"\n\nfunc y() {\n}\n'
        self.run_to_the_first_submit_of_slice_3(prefix(noise), [
            checkout("A1"), write("src/a.go", A2), write("src/c.go", C), submit(3)])
        self.pr_or_say(3)
        self.assertEqual(self.status(3)["round"], 1)

    def test_a_line_that_only_changed_its_spaces_is_not_brought_back(self):
        # round 2 of slice 1 realigned the line (gofmt); the old branch has the old spacing
        realigned = M.lines(l3="one", l15="fifteen   is a  line of real content")
        noise = 'package src\n\nfunc y() {\n}\n'
        self.run_to_the_first_submit_of_slice_3(prefix(noise, a2=realigned), [
            checkout("A1"), write("src/c.go", C), submit(3)])
        self.pr_or_say(3)
        self.assertEqual(self.status(3)["round"], 1)

    def refusal_of_slice_3(self, turn):
        self.run_to_the_first_submit_of_slice_3(PREFIX, turn)
        said = self.submit_said(3)
        out = said["output"]
        self.assertEqual(said["exit"], 1, out)
        self.assertIn("This request used no round", out)
        return out

    def test_a_file_with_own_changes_is_not_checked_out_and_its_old_lines_are_named(self):
        # slice 3 changed line 8 of src/a.go itself, and holds the old line 15 of round 1
        own = M.lines(l3="one", l8="line eight, changed by slice 3 itself",
                      l15="fifteen is a line of real content")
        out = self.refusal_of_slice_3([
            checkout("A1"), {"op": "delete", "path": "src/x.go"}, write("src/a.go", own),
            write("src/c.go", C), submit(3, expect=1)])
        self.assertIn("`src/a.go`: do NOT check it out. Keep your own changes in it and take out "
                      'only the old lines, for example "fifteen is a line of real content"', out)
        self.assertNotIn("git checkout origin/develop -- src/a.go", out)
        self.assertNotIn("src/x.go", out)

    def test_both_kinds_in_one_refusal(self):
        own = M.lines(l3="one", l8="line eight, changed by slice 3 itself",
                      l15="fifteen is a line of real content")
        out = self.refusal_of_slice_3([
            checkout("A1"), write("src/a.go", own), write("src/c.go", C), submit(3, expect=1)])
        self.assertIn("`src/a.go`: do NOT check it out", out)
        self.assertIn("`src/x.go`: git rm src/x.go", out)

    def test_a_generated_file_is_not_brought_back(self):
        text = "package src\n// generated: the osquery rules do not trust the controller\n"
        self.run_to_the_first_submit_of_slice_3(prefix(text, "src/types_gen.go"), [
            checkout("A1"), write("src/a.go", A2), write("src/c.go", C), submit(3)])
        self.pr_or_say(3)
        self.assertEqual(self.status(3)["round"], 1)

    def test_a_changed_line_of_real_content_is_brought_back_only_with_the_flag(self):
        text = "package src\n// the osquery rules do not trust the controller\n"
        self.run_to_the_first_submit_of_slice_3(prefix(text), [
            checkout("A1"), write("src/c.go", C), submit(3, expect=1),
            submit(3, brings_back="moved here from slice 1 on purpose")])
        self.pr_or_say(3)
        self.assertIn("This request used no round", self.submits()[3]["output"])
        self.assertEqual(self.status(3)["round"], 1)


class TestRealLine(unittest.TestCase):
    def test_a_line_with_content_counts(self):
        for ln in ("    // the rules do not trust the controller", "func (s *Server) Run() error {",
                   "The `osquery` module runs read-only queries"):
            self.assertTrue(epic.real_line(ln), ln)

    def test_lines_that_every_go_file_has_do_not_count(self):
        for ln in ("if err != nil {", "return nil, err", "defer cancel()", "defer f.Close()",
                   "} else {", "t.Helper()", "require.NoError(t, err)", "for _, x := range items {"):
            self.assertFalse(epic.real_line(ln), ln)

    def test_noise_does_not_count(self):
        for ln in ("}", "", "    ", "\t});", 'import "fmt"', "import (", "package src",
                   "// short", "x := 1", "1234567890123456", "// Code generated by protoc. DO NOT EDIT.",
                   "from os import path_something"):
            self.assertFalse(epic.real_line(ln), ln)

    def test_generated_files_do_not_count(self):
        for p in ("api/x.pb.go", "src/types_gen.go", "go.sum", "web/package-lock.json", "a/b.lock"):
            self.assertIsNotNone(epic.GENERATED_RE.search(p), p)
        for p in ("src/a.go", "docs/locks.md", "src/sum.go"):
            self.assertIsNone(epic.GENERATED_RE.search(p), p)


if __name__ == "__main__":
    unittest.main()
