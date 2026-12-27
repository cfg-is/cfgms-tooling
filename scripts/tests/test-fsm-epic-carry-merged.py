#!/usr/bin/env python3
"""
Tests: a submit from a workspace that stands on an OLDER version of a parent
that has merged since (fsm/epic.py `submit_one`, `owner_view`; design section 4,
"After the parent merged").

Slice 1 round 1 adds src/x.go and a hunk (line 15); slice 2 stands on it.
Slice 1 round 2 deletes src/x.go and takes the hunk back; slice 2 is carried
onto it. Slice 1 merges (squash), slice 2 goes through SYNC and is published,
its review fails, and the owner submits slice 2 again from its old branch
(slice 1 round 1 + slice 2). The parent has merged, so the supervisor measures
against the base branch. What round 2 took out must not come back as the own
diff of slice 2: the submit is right, or it is refused with no round used.

The three ways of the owner:
  (a) it did not fetch: the workspace is built on the old base commit;
  (b) it fetched and merged origin/develop into the old branch (git keeps what
      the old branch added);
  (c) its workspace holds round 2 of slice 1.
The same for a slice 3 on the carried slice 2 after both merged, and for a
first submit of a new slice from such an old branch.

Run: python3 .claude/tooling/scripts/tests/test-fsm-epic-carry-merged.py
"""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fsm_epiclib import DONE, EpicRunCase, submit, write  # noqa: E402


def lines(**changed):
    rows = [f"line {i}" for i in range(1, 21)]
    for k, v in changed.items():
        rows[int(k[1:]) - 1] = v
    return "package src\n" + "\n".join(rows) + "\n"


A1 = lines(l3="one", l15="fifteen is a line of real content")          # round 1 of slice 1: two hunks
A2 = lines(l3="one")                         # round 2: takes the second back
X = "package src\n// x: added by round 1, deleted by round 2\n"
B1 = "package src\n// b\n"
B1B = "package src\n// b, changed again\n"
C = "package src\n// c\n"
FAIL = "<!-- cfgms-acceptance-review -->\n## Acceptance Review — FAIL\n\nfindings\n"


def commit(tag):
    return [EpicRunCase.g("add", "-A"),
            EpicRunCase.g("-c", "user.name=a", "-c", "user.email=a@a", "commit", "-qm", tag),
            EpicRunCase.g("tag", "-f", tag)]


def checkout(tag):
    return EpicRunCase.g("checkout", "-q", "-f", tag)


def prefix(x=X, name="src/x.go", a2=A2, a1=A1):
    """slice 1 round 1, slice 2 on it, round 2 of slice 1 from its own branch"""
    return ([{"op": "wait_flag", "name": "go"},
             write("src/a.go", a1), write(name, x)] + commit("A1") + [submit(1)]
            + [write("src/b.go", B1)] + commit("B1") + [submit(2, builds_on=1)]
            + [{"op": "wait_flag", "name": "r2"}]
            + [checkout("A1"), write("src/a.go", a2), {"op": "delete", "path": name}]
            + commit("A2") + [submit(1)])


PREFIX = prefix()


class Helpers(EpicRunCase):
    def add_comment(self, number, body, author):
        st = self.f.gh()
        for p in st["prs"]:
            if p["number"] == number:
                p["comments"].append({"body": body, "author": {"login": author},
                                      "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                 time.gmtime(time.time() + 2))})
        self.f.gh(st)

    def to_review_fail(self, owner_turns):
        """Slice 2 is carried, slice 1 merges, slice 2 is published and its
        review fails. Returns the base commit of the first launch."""
        self.f.plan({"owner": [PREFIX, []] + owner_turns})
        base0 = self.f.remote_head("develop")
        self.launch()
        self.flag("go")
        self.wait_state(2, "WAIT_PARENT")
        self.flag("r2")
        self.wait_for("the carry of slice 2", lambda: self.status(2).get("carries") == 1
                      and self.status(2).get("state") == "WAIT_PARENT")
        self.merge(self.wait_pr(1))
        pr2 = self.wait_pr(2)
        self.wait_for("the owner read the merge of slice 1",
                      lambda: len(self.recs("owner_turn_end")) >= 2)
        self.add_comment(pr2["number"], FAIL, "fsm-bot")
        return base0

    def pr_or_say(self, n, secs=30):
        """The pull request of slice `n`; else the test fails with what the last
        slice-submit said (a refusal, not a wait to the time limit)."""
        end = time.time() + secs
        while time.time() < end:
            pr = self.open_pr(n)
            if pr:
                return pr
            time.sleep(0.05)
        said = self.submits()[-1]["output"][-500:] if self.submits() else "(no slice-submit ran)"
        self.fail(f"no pull request for slice {n} after {secs} s. The last slice-submit said: {said}")

    def wait_or_say(self, what, pred, secs=40):
        end = time.time() + secs
        while time.time() < end:
            if pred():
                return
            time.sleep(0.05)
        said = self.submits()[-1]["output"][-500:] if self.submits() else "(no slice-submit ran)"
        errors = [r["error"] for r in self.recs("note") if r.get("error")]
        self.fail(f"{what} did not happen in {secs} s. The last slice-submit said: {said}. "
                  f"Host errors: {errors}")

    def submit_said(self, index, secs=30):
        """The log of slice-submit number `index`, or a failure that says so."""
        end = time.time() + secs
        while time.time() < end:
            if len(self.submits()) > index:
                return self.submits()[index]
            time.sleep(0.05)
        self.fail(f"slice-submit number {index} did not end in {secs} s; it ran {len(self.submits())}")

    def run_to_the_first_submit_of_slice_3(self, plan_prefix, turn):
        self.f.plan({"owner": [plan_prefix, turn, [DONE]]})
        self.launch()
        self.flag("go")
        self.wait_state(2, "WAIT_PARENT")
        self.flag("r2")
        self.wait_for("the carry of slice 2", lambda: self.status(2).get("carries") == 1
                      and self.status(2).get("state") == "WAIT_PARENT")
        self.merge(self.wait_pr(1))

    def check_slice_2(self):
        """Slice 2 is published again, and its branch holds its own change only."""
        self.wait_or_say("round 2 of slice 2", lambda: self.status(2).get("round") == 2
                         and self.status(2).get("state") == "LANDING")
        head2 = self.f.remote_head("feature/epic-900-slice-2")
        self.assertEqual(self.changed(head2), ["src/b.go"])
        self.assertEqual(self.f.remote_show(head2, "src/x.go"), "")
        self.assertEqual(self.f.remote_show(head2, "src/a.go"), A2.strip())
        self.assertEqual(self.f.remote_show(head2, "src/b.go"), B1B.strip())

    def refused(self, index, text):
        out = self.submit_said(index)["output"]
        self.assertEqual(self.submits()[index]["exit"], 1, out)
        self.assertIn(text, out)
        self.assertIn("This request used no round", out)
        return out



class TestAfterTheParentMerged(Helpers):
    def test_the_event_of_the_merge_names_the_files_that_an_older_version_has(self):
        self.to_review_fail([[checkout("B1"), write("src/b.go", B1B), submit(2)], [DONE]])
        self.check_slice_2()
        text = self.turns()[1]["text"]
        self.assertIn("slice 1: MERGED", text)
        self.assertIn("Your workspace may hold an older version of slice 1: these files differ "
                      "from what merged: `src/a.go`, `src/x.go`.", text)

    # --- slice 2 again ---------------------------------------------------------------
    def test_a_the_owner_did_not_fetch(self):
        base0 = self.f.remote_head("develop")
        self.to_review_fail([[checkout("B1"), write("src/b.go", B1B), submit(2, base=base0)], [DONE]])
        self.check_slice_2()

    def test_b_the_owner_fetched_and_the_old_branch_holds_what_round_2_took_out(self):
        self.to_review_fail([[checkout("B1"), write("src/b.go", B1B), submit(2)], [DONE]])
        self.check_slice_2()

    def test_c_the_workspace_holds_round_2(self):
        self.to_review_fail([[checkout("A2"), write("src/b.go", B1B), submit(2)], [DONE]])
        self.check_slice_2()

    def test_b_with_builds_on_the_merged_slice(self):
        # the owner still names the parent that merged: the same as no --builds-on
        self.to_review_fail([[checkout("B1"), write("src/b.go", B1B), submit(2, builds_on=1)],
                             [DONE]])
        self.check_slice_2()

    # --- slice 3 on the carried slice 2, after both merged -----------------------------
    def test_slice_3_on_a_carried_slice_2_after_both_merged(self):
        c1 = write("src/c.go", C)
        c2 = write("src/c.go", "package src\n// c, again\n")
        self.f.plan({"owner": [
            PREFIX + [{"op": "wait_flag", "name": "carried"}, checkout("B1"), c1,
                      submit(3, builds_on=2)],
            [], [], [checkout("B1"), c2, submit(3)], [DONE]]})
        self.launch()
        self.flag("go")
        self.wait_state(2, "WAIT_PARENT")
        self.flag("r2")
        self.wait_for("the carry of slice 2", lambda: self.status(2).get("carries") == 1
                      and self.status(2).get("state") == "WAIT_PARENT")
        self.flag("carried")
        self.wait_state(3, "WAIT_PARENT")
        self.merge(self.wait_pr(1))
        self.wait_for("turn 2 ended", lambda: len(self.recs("owner_turn_end")) >= 2)
        self.merge(self.wait_pr(2))
        pr3 = self.pr_or_say(3)
        self.wait_for("turn 3 ended", lambda: len(self.recs("owner_turn_end")) >= 3)
        self.add_comment(pr3["number"], FAIL, "fsm-bot")
        self.wait_for("round 2 of slice 3", lambda: self.status(3).get("round") == 2
                      and self.status(3).get("state") == "LANDING")
        head3 = self.f.remote_head("feature/epic-900-slice-3")
        self.assertEqual(self.changed(head3), ["src/c.go"])
        self.assertEqual(self.f.remote_show(head3, "src/x.go"), "")
        self.assertEqual(self.f.remote_show(head3, "src/a.go"), A2.strip())

    # --- a new slice from the old branch ------------------------------------------------
    def test_a_new_slice_from_the_old_branch_is_refused_with_no_round_until_the_content_is_out(self):
        self.f.plan({"owner": [
            PREFIX,
            [checkout("A1"), write("src/c.go", C), submit(3, expect=1),
             {"op": "delete", "path": "src/x.go"},
             self.fetch(), self.g("checkout", "origin/develop", "--", "src/a.go"),
             submit(3)],
            [DONE]]})
        self.launch()
        self.flag("go")
        self.wait_state(2, "WAIT_PARENT")
        self.flag("r2")
        self.wait_for("the carry of slice 2", lambda: self.status(2).get("carries") == 1
                      and self.status(2).get("state") == "WAIT_PARENT")
        self.merge(self.wait_pr(1))
        said = self.submit_said(3)
        out = said["output"]
        self.assertEqual(said["exit"], 1, out)
        self.assertIn("`src/a.go` (slice 1, in round 1, taken out by round 2)", out)
        self.assertIn("`src/x.go` (slice 1, in round 1, taken out by round 2)", out)
        # the slice changed nothing itself in these files: the base branch has the
        # one (checkout), and has no x.go (git rm)
        self.assertIn("`src/a.go`: git checkout origin/develop -- src/a.go", out)
        self.assertIn("`src/x.go`: git rm src/x.go", out)
        self.assertNotIn("do NOT", out)
        self.assertIn('--brings-back "<why>"', out)
        self.assertIn("This request used no round", out)
        self.pr_or_say(3)
        head3 = self.f.remote_head("feature/epic-900-slice-3")
        self.assertEqual(self.changed(head3), ["src/c.go"])
        self.assertEqual(self.status(3)["round"], 1)           # the refusal used no round

    def test_a_workspace_that_is_not_old_is_not_refused(self):
        # slice 1 merged as it was in round 2; the owner builds slice 3 on the merged base
        self.f.plan({"owner": [PREFIX, [self.fetch(), self.g("checkout", "-q", "-f", "origin/develop"),
                                        write("src/c.go", C),
                                        write("src/a.go", lines(l3="one", l8="eight")),
                                        submit(3)], [DONE]]})
        self.launch()
        self.flag("go")
        self.wait_state(2, "WAIT_PARENT")
        self.flag("r2")
        self.wait_for("the carry of slice 2", lambda: self.status(2).get("carries") == 1
                      and self.status(2).get("state") == "WAIT_PARENT")
        self.merge(self.wait_pr(1))
        self.pr_or_say(3)
        # slice 3 changes a file that slice 1 changed too, in a line of its own
        self.assertEqual(self.changed(self.f.remote_head("feature/epic-900-slice-3")),
                         ["src/a.go", "src/c.go"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
