#!/usr/bin/env python3
"""
Tests: po-act.sh audit-close and the points that are still open when an audit
says COMPLETE: findings to repair of a PASS review (--repaired), wording
points on the shared list (--listed) and held questions (settled by canon or
by a line that Reeve added to the epic's body).

The real po-act.sh runs against the stand-ins of audit_close_lib.py, as in
test-audit-close.py. Nothing reaches GitHub.

Run: python3 scripts/tests/test-audit-close-open-points.py
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from audit_close_lib import (  # noqa: E402
    AuditCloseCase, FXHEAD, ID1, ID2, ID_TYPO, REPAIR_LIST, REPORT, RUN,
    review_comment, write_run)
import repair_findings  # noqa: E402  (audit_close_lib puts scripts/ on the path)


class OpenPoints(AuditCloseCase):
    # --- held questions (canon 2026-12-09-an-epic-closes-only-when-each-held-question-is-settled)

    # --- findings to repair: a PASS review's open items stop a COMPLETE ----------------

    def test_complete_refuses_an_open_repair_finding(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.repair_world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (%s, %s)" % (ID1, ID2)])
        self.assertEqual([c for c in self.gh if "-X" in c["argv"]], [])
        self.assertEqual(self.pq, [])
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")

    def test_complete_needs_every_repair_id_named_as_repaired(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.repair_world()
        self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (%s)" % ID2])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", "%s,%s,999-0123abcd" % (ID1, ID2))
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    def test_an_edit_of_an_earlier_review_between_audit_and_close_moves_no_id(self):
        write_run(self.runs, RUN, 7, REPORT)
        first = "### Findings to repair\n- R1: a.go: first\n"
        last = "### Findings to repair\n- R1: z.go: last\n"
        id_first = "101-b0c9eaf2"       # a.go "first"
        id_last = "101-387b55b0"        # z.go "last"
        self.repair_world(comments=[review_comment(first), review_comment(last)])
        self.context_record(RUN, "full", base=FXHEAD, repair=[id_first, id_last])
        # the audit repaired z.go only; then the first review is edited to a new text
        edited = "### Findings to repair\n- R1: b.go: another\n"
        id_edit = "101-c3d11486"        # b.go "another"
        self.repair_world(comments=[review_comment(edited), review_comment(last)])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", id_last, expect_rc=3)
        left = self.lines[0]
        self.assertIn(id_first, left)             # the recorded item stays open
        self.assertIn(id_edit, left)              # the new text is a new item
        self.assertNotIn(id_last, left)           # the repaired one is not touched by the edit

    def test_a_repair_finding_in_the_record_stays_open_when_the_comment_is_gone(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.repair_world(comments=[])
        self.context_record(RUN, "full", base=FXHEAD, repair=["101-0000abcd"])
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (101-0000abcd)"])

    def test_complete_refuses_when_the_repair_findings_are_unknown(self):
        write_run(self.runs, RUN, 7, REPORT)
        for over, why in (
                ({"fail": [{"match": "search/issues", "err": "gh: boom (HTTP 500)", "times": 9}]},
                 "search_failed"),
                ({"fail": [{"match": "collaborators", "err": "gh: boom (HTTP 500)", "times": 9}]},
                 "permission_unreadable:101"),
                ({"comments": {"7": [], "101": [review_comment("### Findings to repair\nR1 no dash\n")]}},
                 "unparsable:101"),
                ({"comments": {"7": [], "101": [review_comment("### Findings to repair\n")]}},
                 "unparsable:101")):
            self.repair_world(**over)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_unknown (%s)" % why])

    def test_an_unreadable_list_has_a_way_out_for_orc(self):
        # "unknown" is no fix run: orc posts the corrected list as a comment of the identity that
        # audit-close posts as (it has write access), and the epic can close again
        write_run(self.runs, RUN, 7, REPORT)
        broken = review_comment("Can hurt: no - a typo in a comment\n")
        perms = {"rev": "write", "orc-bot": "admin"}
        self.repair_world(comments=[broken], perms=perms)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_unknown (unparsable:101)"])
        fixed = review_comment("### Findings to repair\n- R1: a.go: a typo in a comment\n", login="orc-bot")
        self.repair_world(comments=[broken, fixed], perms=perms)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (%s)" % ID_TYPO])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", ID_TYPO)
        self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    def test_no_heading_and_no_trust_and_no_slice_mean_no_repair_finding(self):
        write_run(self.runs, RUN, 7, REPORT)
        for over in ({"comments": {"7": [], "101": [review_comment(""), review_comment("", login="mallory")]}},
                     {"comments": {"7": [], "101": [review_comment("", verdict="FAIL")]}},
                     {"pulls": {}},                      # 404: not a merged slice PR
                     {"pulls": {"101": {"ref": "feature/epic-70-slice-1", "merged_at": "2026-12-20T00:00:00Z"}}},
                     {"pulls": {"101": {"ref": "feature/epic-7-slice-1", "merged_at": None}}}):
            self.repair_world(**over)
            self.audit("7", "--verdict", "COMPLETE")
            self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)

    def test_repaired_is_for_a_complete_and_checked(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps(), "--repaired", ID_TYPO,
                   expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:incomplete_takes_no_repaired"])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", "101-x", expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:usage"])

    def test_a_listed_wording_point_closes_and_is_named_as_not_repaired(self):
        write_run(self.runs, RUN, 7, REPORT)
        for box in " x":
            self.repair_world(comments=[review_comment(self.HARMLESS)])
            self.wording("- [%s] 101-R2 (%s) | #7 | docs/b.md:12 (`x`) | say y" % (box, ID2))
            self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, "--listed", ID2,
                       "--closeout-file", self.closeout("All met.\n"))
            self.assertIn("AUDIT_LISTED:7:%s" % ID2, self.lines)
            self.assertIn("AUDIT_EPIC_CLOSED:7", self.lines)
            self.assertEqual(self.comments()[0], "All met.\n\nOn the shared wording list, not repaired yet: "
                             "%s. One later change repairs the whole list.\n" % ID2)
        # with no closeout file the line is a comment of its own
        self.repair_world(comments=[review_comment(self.HARMLESS)])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, "--listed", ID2)
        self.assertTrue(self.comments()[0].startswith("On the shared wording list, not repaired yet: " + ID2))

    def test_a_listed_id_needs_its_own_line_of_the_list(self):
        write_run(self.runs, RUN, 7, REPORT)
        good = "- [ ] %s | #7 | docs/b.md:12 | say y" % ID2
        for line in ("- [ ] 101-R2 | #7 | docs/b.md:12 | say y",               # not the gate's id
                     good.replace("#7", "#70"), good.replace("#7", "#8"),       # another epic
                     good.replace("docs/b.md", "docs/bb.md"),                   # another file
                     good.replace("docs/b.md", "x/docs/b.md"),
                     good.replace("docs/b.md", "docs/b.md.txt"),
                     good.replace(ID2, "9" + ID2), good.replace(ID2, ID2 + "0"),
                     "- [ ] 5-R1 | #7 | docs/b.md:1 | see %s" % ID2,            # named in the text only
                     good[2:], "```\n%s\n```" % good, "<!--\n%s\n-->" % good, ""):
            self.repair_world(comments=[review_comment(self.HARMLESS)])
            self.wording(line)
            self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, "--listed", ID2, expect_rc=3)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_not_on_list (%s)" % ID2], line)
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "OPEN")

    def test_a_listed_id_needs_a_review_that_says_it_cannot_hurt(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.wording("- [ ] %s | #7 | docs/b.md | say y" % ID2)
        no = "\nCan hurt: no - x\n"
        for reviews in ([REPAIR_LIST],                                          # not said
                        [REPAIR_LIST + no],                                     # said for one of two
                        [REPAIR_LIST + no + "Can hurt: yes - y\n"],
                        [REPAIR_LIST + "\nCan hurt: no - a (Can hurt: no)\nCan hurt: unclear - b\n"],
                        [REPAIR_LIST + "\nCan hurt: no - a (Can hurt: no)\n"],
                        [REPAIR_LIST + no + no + "Can hurt: unclear - b\n"],
                        [REPAIR_LIST + no + "Can hurt: no longer - b\n"],
                        [REPAIR_LIST + no + "Can hurt: no (maybe yes)\n"],
                        [REPAIR_LIST + no + "Can hurt: no-one knows\n"],
                        [REPAIR_LIST + no + "Can hurt no - b\n"],
                        [REPAIR_LIST + no + "```\nCan hurt: no - quoted\n```\n"],
                        [self.HARMLESS, REPAIR_LIST], [REPAIR_LIST, self.HARMLESS]):
            self.repair_world(comments=[review_comment(r) for r in reviews])
            self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, "--listed", ID2, expect_rc=3)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_can_hurt (%s)" % ID2], reviews)

    def test_the_forms_of_a_plain_no(self):
        for line in ("Can hurt: no - x", "Can hurt: no", "**Can hurt:** no \u2014 x", "**Can hurt: no** - x",
                     "Can hurt: no.", "| 1 | low | a.go | typo. Can hurt: no - x |", "Can hurt: `no` - x\r",
                     "Finding 1: Can hurt: no -- x",
                     # a fact about the code, not a doubt of the reviewer
                     "Can hurt: no - an unknown ID is refused; only its documented answer is wrong"):
            self.assertTrue(repair_findings.says_harmless("text that can hurt nobody\n" + line, 1), line)
        for line in ("Can hurt: unclear", "Can hurt: none", "Can hurt: not clear", "Can hurt: no longer",
                     "Can hurt: no idea", "Can hurt: ?", "Can hurt:",
                     "Can hurt: no, unless the key is empty", "Can hurt: no. But a user may lose data.",
                     "Can hurt: no; unclear for API keys", "Can hurt: no - or maybe yes", "Can hurt: no--maybe",
                     "Can hurt: no - unless the key is empty", "Can hurt: no - but not sure",
                     "Can hurt: no - but not  sure", "Can hurt: no - unknown  if it is read",
                     "Can hurt: no - might hurt", "Can hurt: no - it may lose data", "Can hurt: no - probably",
                     "Can hurt: no - uncertain", "Can hurt: no - not really sure", "Can hurt: no - not-sure",
                     "Can hurt: no - unknown whether it is read", "Can hurt: no - I think",
                     "Can hurt: no - not checked", "Can hurt: no - seems harmless"):
            self.assertFalse(repair_findings.says_harmless(line, 1), line)
        for line in ("Can hurt - unclear", "Can hurt? unclear", "Can hurt\uff1a unclear", "Can\u00a0hurt: unclear",
                     "Can hurt unclear"):          # seen as a statement, so no other line can stand for it
            self.assertFalse(repair_findings.says_harmless("Can hurt: no\nCan hurt: no\n" + line, 2), line)

    def test_listed_covers_only_the_ids_it_names_and_only_real_findings(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.wording("- [ ] %s | #7 | docs/b.md | say y" % ID2, "- [ ] 101-0000abcd | #7 | docs/b.md | z")
        self.repair_world(comments=[review_comment(self.HARMLESS)])
        self.audit("7", "--verdict", "COMPLETE", "--listed", ID2, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (%s)" % ID1])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", ID1, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:repair_open (%s)" % ID2])
        # an id of the record that no review holds now: nothing says that it cannot hurt
        self.context_record(RUN, "full", base=FXHEAD, repair=["101-0000abcd"])
        self.audit("7", "--verdict", "COMPLETE", "--repaired", "%s,%s" % (ID1, ID2), "--listed", "101-0000abcd",
                   expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_unknown_id (101-0000abcd)"])

    def test_a_wording_list_that_cannot_be_read_lists_nothing(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.repair_world(comments=[review_comment(self.HARMLESS)])
        args = ("7", "--verdict", "COMPLETE", "--repaired", ID1, "--listed", ID2)
        self.audit(*args, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_unreadable (no_list)"])
        p = self.wording("- [ ] %s | #7 | docs/b.md | say y" % ID2)
        real = p.with_name("real.md")
        p.rename(real)
        p.symlink_to(real)
        self.audit(*args, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_unreadable (unreadable)"])
        p.unlink()
        p.write_bytes(real.read_bytes() + b"x" * (512 * 1024))
        self.audit(*args, expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:listed_unreadable (too_large)"])

    def test_listed_is_for_a_complete_and_checked(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        for args, line in (
                (("INCOMPLETE", "--gaps-file", self.gaps(), "--listed", ID2), "7:incomplete_takes_no_listed"),
                (("COMPLETE", "--listed", "101-R2"), "usage"),
                (("COMPLETE", "--repaired", ID2, "--listed", ID2), "7:listed_and_repaired")):
            self.audit("7", "--verdict", *args, expect_rc=2)
            self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:" + line])

    def test_complete_refuses_an_open_held_question(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-20-7-root-cert.md")
        self.held_file("2026-12-20-7-other.md")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged(
            "AUDIT_CLOSE_REFUSED:7:held_open (2026-12-20-7-other.md, 2026-12-20-7-root-cert.md)")

    def test_complete_closes_when_canon_names_the_held_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-20-7-root-cert.md")
        (self.decisions / "2026-12-21-root-cert.md").write_text(
            "---\nsource: Settles held question cfgms-memory held/2026-12-20-7-root-cert.md.\n---\n")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        self.assertEqual(self.read_world()["issues"]["7"]["state"], "closed")

    def test_a_decision_naming_a_longer_file_does_not_settle(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-20-7-root-cert.md")
        for d, text in (("d.md", "held/x-2026-12-20-7-root-cert.md\n"),
                        ("e.md", "held/2026-12-20-7-root-cert.md.orig\n"),
                        ("f.md", "held/2026-12-20-7-root-cert.md-old\nheld/2026-12-20-7-root-cert.md~\n"),
                        ("g.md.orig", "held/2026-12-20-7-root-cert.md\n"),
                        ("h.md~", "held/2026-12-20-7-root-cert.md\n"),
                        ("i.txt", "held/2026-12-20-7-root-cert.md\n")):
            (self.decisions / d).write_text(text)
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_open (2026-12-20-7-root-cert.md)")

    def test_held_of_another_epic_and_settled_outcomes_are_ignored(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-20-8-other-epic.md", epic=8)
        self.held_file("2026-12-20-77-other-epic.md", epic=77)
        self.held_file("2026-12-20-7-decided.md", outcome="decided")
        self.held_file("2026-12-20-7-sent-back.md", outcome="sent-back")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_lenient_front_matter_is_read(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("a.md", text="﻿---\nepic: 7 # the epic\noutcome: Held\n---\n")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_open (a.md)")

    def test_any_unparsable_held_file_refuses(self):
        write_run(self.runs, RUN, 7, REPORT)
        cases = {
            "no-front-matter.md": "no front matter\n",
            "list-epic.md": "---\nepic: [7]\noutcome: held\n---\n",
            "odd-outcome.md": "---\nepic: 7\noutcome: maybe\n---\n",
            "no-outcome.md": "---\nepic: 7\n---\n",
            "unclosed.md": "---\nepic: 9\noutcome: held\n",
        }
        for name, text in sorted(cases.items()):
            self.world()
            self.held_file(name, text=text)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
            self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (%s)" % name)
            (self.held / name).unlink()
        self.world()
        (self.held / "binary.md").write_bytes(b"---\nepic: 9\narea: \xff\xfe\noutcome: held\n---\n")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (binary.md)")
        (self.held / "binary.md").unlink()
        self.held_file("target.txt", epic=9)
        (self.held / "link.md").symlink_to(self.held / "target.txt")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (link.md)")
        (self.held / "link.md").unlink()
        (self.held / "dir.md").mkdir()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (dir.md)")

    def test_an_owner_fact_note_follows_the_question_it_names(self):
        write_run(self.runs, RUN, 7, REPORT)
        q = "2026-12-20-7-root-cert.md"
        note = "2026-12-20-7-root-facts-owner-facts.md"
        for text in ("---\nepic: 7\nauthor: owner/7\nrelates-to: %s (facts)\n---\n" % q,
                     "---\nauthor: owner/7\nexpires: when %s is settled\n---\n" % q):
            self.world()
            self.held_file(note, text=text)
            self.held_file(q)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
            self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_open (%s)" % q)
            self.held_file(q, outcome="decided")
            self.audit("7", "--verdict", "COMPLETE")
            self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_a_fact_note_without_a_readable_question_refuses(self):
        write_run(self.runs, RUN, 7, REPORT)
        q, other = "2026-12-20-7-root-cert.md", "2026-12-20-8-x.md"
        note = "2026-12-20-7-root-cert-owner-facts.md"
        head = "---\nepic: 7\nrelates-to: %s\n---\n"
        for name, text, qtext in (
                (note, head % q, None),  # no question file
                (note, head % q, "---\nepic: 7\n---\n"),  # the question has no outcome
                (note, head % other, ""),  # a question of another epic
                (note, head % note, ""),  # itself
                (note, "---\nepic: 7\n---\n%s\n" % q, ""),  # named below the front matter only
                (note, "---\nepic: 7\noutcome: maybe\nrelates-to: %s\n---\n" % q, ""),
                (note, "---\nepic: 8\nrelates-to: %s\n---\n" % q, ""),
                (note, "relates-to: %s\n" % q, ""),  # no front matter
                ("2026-12-20-7-root-cert-notes.md", head % q, "")):
            self.world()
            for p in self.held.iterdir():
                p.unlink()
            self.held_file(other, epic=8)
            if qtext is not None:
                self.held_file(q, outcome="decided", text=qtext or None)
            self.held_file(name, text=text)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
            self.assertEqual(len(self.lines), 1, text)
            self.assertTrue(self.lines[0].startswith("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable ("),
                            (text, self.lines))

    def test_a_missing_memory_or_canon_dir_refuses(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3,
                   env_extra={"CFGMS_MEMORY_DIR": str(self.root / "no-memory")})
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:no_memory_dir")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3,
                   env_extra={"CFGMS_CANON_DIR": str(self.root / "no-canon")})
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:no_canon_dir")

    def test_a_body_line_reeve_added_settles(self):
        self.body_case()
        L, B = self.LINE, self.B
        self.assert_body_settles(L)
        # a non-Reeve author and later non-Reeve edits are fine: the line is judged
        self.assert_body_settles(L, author="jrdnr", edits=[
            ("jrdnr", B(None)), ("cfg-reeve", B(L)), ("jrdnr", B(L, "more\n"))])

    def test_a_body_line_with_no_edits_settles_only_when_reeve_wrote_the_body(self):
        self.body_case()
        self.assert_body_settles(self.LINE, edits=[])
        self.assert_body_refused(self.LINE, author="jrdnr", edits=[])

    def test_a_line_that_a_non_reeve_added_does_not_settle(self):
        self.body_case()
        L, B = self.LINE, self.B
        # first appears in a non-Reeve edit, even if Reeve edits after it
        self.assert_body_refused(L, edits=[("cfg-reeve", B(None)), ("jrdnr", B(L)),
                                           ("cfg-reeve", B(L, "y\n"))])
        self.assert_body_refused(L, edits=[("jrdnr", B(L)), ("cfg-reeve", B(L, "y\n"))])
        # the poster login too: an owner may hold its token
        self.assert_body_refused(L, author="orc-bot", edits=[("orc-bot", B(L))])
        # a User that only shares Reeve's login is not Reeve's App
        self.body_world(L)
        w = self.read_world()
        w["gql_issue"]["userContentEdits"]["nodes"][0]["editor"] = {"__typename": "User",
                                                                    "login": "cfg-reeve"}
        self.world_path.write_text(json.dumps(w))
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, self.REFUSED)

    def test_the_oldest_edit_counts_only_when_reeve_wrote_the_original(self):
        self.body_case()
        # the original body of a non-Reeve author is not readable: it may hold the line
        self.assert_body_refused(self.LINE, author="jrdnr", edits=[("cfg-reeve", self.B(self.LINE))])

    def test_a_line_changed_or_removed_later_does_not_settle(self):
        self.body_case()
        L, B = self.LINE, self.B
        # the changed line is a new line that a non-Reeve wrote
        self.assert_body_refused(L, edits=[("cfg-reeve", B(None)), ("cfg-reeve", B(L)),
                                           ("jrdnr", B(L + " (not really)"))])
        # removed and put back by someone else
        self.assert_body_refused(L, edits=[("cfg-reeve", B(None)), ("cfg-reeve", B(L)),
                                           ("jrdnr", B(None)), ("jrdnr", B(L))])

    def test_a_body_line_naming_another_file_does_not_settle(self):
        self.body_case()
        self.assert_body_refused("Settled held question: held/2026-12-20-7-other.md")
        self.assert_body_refused("Settled held question: held/2026-12-20-7-root-cert.md.orig")

    def test_the_line_must_start_with_the_prefix(self):
        self.body_case()
        self.assert_body_refused("Not yet. " + self.LINE)
        self.assert_body_refused("- " + self.LINE)

    def test_the_rest_body_must_equal_the_graphql_body(self):
        self.body_case()
        self.assert_body_refused(self.LINE, rest_body="(line removed since)")

    def test_an_incomplete_or_unreadable_edit_history_does_not_settle(self):
        self.body_case()
        self.assert_body_refused(self.LINE, total=101)
        self.assert_body_refused(self.LINE, null_diff=True)
        # the newest edit is not the current body
        self.assert_body_refused(self.LINE, edits=[("cfg-reeve", self.B(self.LINE))],
                                 current=self.B(self.LINE, "x\n"))
        # the edit history cannot be read: not settled
        self.world(issues={"7": {"state": "OPEN", "body": self.LINE + "\n"}})
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, self.REFUSED)

    def test_a_bad_held_file_is_unknown_only_for_the_epic_it_names(self):
        cases = (  # name, text, unknown for epic 7?
            ("2026-12-10-9-no-outcome.md", "---\nepic: 9\n---\n", False),
            ("2026-12-10-9-odd.md", "---\nepic: 9\noutcome: maybe\n---\n", False),
            ("2026-12-10-7-no-front-matter.md", "text only\n", True),
            ("x.md", "---\nepic: 7\n---\n", True),
            ("2026-12-10-8-name-only.md", "---\nepic: [7]\noutcome: held\n---\n", False),
            ("2026-12-10-9-clash.md", "---\nepic: 7\noutcome: held\n---\n", True),
            ("2026-12-10-7-clash.md", "---\nepic: 9\noutcome: held\n---\n", True),
            ("no-epic-anywhere.md", "no front matter\n", True),
        )
        write_run(self.runs, RUN, 7, REPORT)
        for name, text, unknown in cases:
            self.world()
            self.held_file(name, text=text)
            if unknown:
                self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
                self.assert_refused_unchanged(
                    "AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (%s)" % name)
            else:
                self.audit("7", "--verdict", "COMPLETE")
                self.assertEqual(self.lines[-1],
                                 "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN, name)
            (self.held / name).unlink()

    def test_incomplete_is_not_held_back(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-20-7-root-cert.md")
        self.audit("7", "--verdict", "INCOMPLETE", "--gaps-file", self.gaps())
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:INCOMPLETE:run=%s" % RUN)

    def test_complete_takes_no_gaps_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.audit("7", "--verdict", "COMPLETE", "--gaps-file", self.gaps(), expect_rc=2)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:complete_takes_no_gaps_file"])
        self.assertEqual(self.gh, [])

    # --- an unparsable held file that the name ties to the epic ----------------------

    def test_an_unparsable_held_file_named_by_canon_is_settled(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-10-7-dna-debate.md", text="A debate, no front matter.\n")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (2026-12-10-7-dna-debate.md)")
        (self.decisions / "d.md").write_text("The answer to held/2026-12-10-7-dna-debate.md is no.\n")
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)

    def test_canon_naming_a_longer_file_does_not_settle_an_unparsable_one(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        self.held_file("2026-12-10-7-dna-debate.md", text="no front matter\n")
        (self.decisions / "d.md").write_text("held/2026-12-10-7-dna-debate.md.bak\n")
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (2026-12-10-7-dna-debate.md)")

    def test_canon_does_not_settle_an_unparsable_file_the_name_does_not_tie(self):
        write_run(self.runs, RUN, 7, REPORT)
        self.world()
        for name, text in (("dna-debate.md", "no front matter\n"),
                           ("2026-12-10-dna-debate.md", "no front matter\n"),
                           ("2026-12-10-9-dna-debate.md", "---\nepic: 7\nboth: unknown\n---\n")):
            self.held_file(name, text=text)
            (self.decisions / "d.md").write_text("held/%s\n" % name)
            self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
            self.assert_refused_unchanged("AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (%s)" % name)
            (self.held / name).unlink()

    def test_a_reeve_body_line_settles_an_unparsable_held_file(self):
        write_run(self.runs, RUN, 7, REPORT)
        name = "2026-12-10-7-dna-debate.md"
        self.held_file(name, text="no front matter\n")
        line = "Settled held question: held/%s (answered in canon)" % name
        self.body_world(line)
        self.audit("7", "--verdict", "COMPLETE")
        self.assertEqual(self.lines[-1], "AUDIT_CLOSED:7:COMPLETE:run=%s" % RUN)
        # a line that a non-Reeve wrote does not settle it
        self.body_world(line, author="jrdnr", edits=[("jrdnr", self.B(line))])
        self.audit("7", "--verdict", "COMPLETE", expect_rc=3)
        self.assertEqual(self.lines, ["AUDIT_CLOSE_REFUSED:7:held_unknown:unparsable (%s)" % name])


if __name__ == "__main__":
    unittest.main()
