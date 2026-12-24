#!/usr/bin/env python3
"""
Tests: scripts/private_review.py and scripts/lib/public-text-check.py, the
parts of the review of a keyed slice (a slice of a private run, branch
`feature/slice-<T>-<n>`): the item of a key, the private marker check, the
guard data of the item's run, and the public-text check of a comment.

Fixtures are invented: no real item, no real token. Hermetic: the runs folder
is a temporary folder (CFGMS_FSM_RUNS_DIR).

Run: python3 scripts/tests/test-private-review.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, os.path.join(SCRIPTS, "fsm"))

import private_review as pr  # noqa: E402
import publicguard  # noqa: E402
import workkey  # noqa: E402

CHECK = os.path.join(SCRIPTS, "lib", "public-text-check.py")
REVIEW_PY = os.path.join(SCRIPTS, "private_review.py")

TOKEN = "k7m2q5xa"
OTHER = "abcdefgh"
ITEM = "PVTI_invented0001"
ITEM2 = "PVTI_invented0002"
TITLE = "Rotate the widget signing keys every night"
BODY = ("<!-- private-security-draft -->\n"
        "Goal: the widget service rotates its signing keys on a schedule and never reuses an old key.\n"
        "## Do not publish\n- gadget handshake\n")
CLEAN = "The new test covers the schedule loop and the error path.\n"
KEYED_BRANCH = "feature/slice-%s-2" % TOKEN


def guard_data(item=ITEM):
    return publicguard.Guard.build(item, workkey.number_of(TOKEN), TITLE, BODY)


def make_run(base, name, token=TOKEN, item=ITEM, private=True, guard=True, mtime=None, link=False, bad=False):
    d = os.path.join(base, name)
    os.makedirs(d)
    with open(os.path.join(d, "run.json"), "w") as fh:
        json.dump({"public_token": token, "item_id": item, "private": private}, fh)
    f = os.path.join(d, publicguard.FILE_NAME)
    if guard:
        if bad:
            with open(f, "w") as fh:
                fh.write("{not json")
        elif link:
            real = os.path.join(base, name + "-real.json")
            with open(real, "w") as fh:
                json.dump(guard_data(item), fh)
            os.symlink(real, f)
        else:
            publicguard.Guard.write(d, guard_data(item))
        if mtime is not None and os.path.lexists(f) and not link:
            os.utime(f, (mtime, mtime))
    return d


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = os.path.join(self.tmp.name, "runs")
        os.mkdir(self.runs)
        self.saved = {k: os.environ.pop(k, None) for k in ("CFGMS_FSM_RUNS_DIR", "CFGMS_PUBLIC_GUARD_FILE")}
        os.environ["CFGMS_FSM_RUNS_DIR"] = self.runs

    def tearDown(self):
        for k, v in self.saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        self.tmp.cleanup()

    def cli(self, branch, text, env=None):
        path = os.path.join(self.tmp.name, "comment.md")
        if isinstance(text, bytes):
            with open(path, "wb") as fh:
                fh.write(text)
        elif text is not None:
            with open(path, "w") as fh:
                fh.write(text)
        e = dict(os.environ)
        e.update(env or {})
        r = subprocess.run([sys.executable, "-I", CHECK, "check", branch, path],
                           capture_output=True, text=True, env=e)
        return r.returncode, r.stdout.strip(), r.stderr


class Branch(unittest.TestCase):
    def test_keyed_branches(self):
        self.assertEqual(pr.keyed_token("feature/slice-k7m2q5xa-1"), "k7m2q5xa")
        self.assertEqual(pr.keyed_token("feature/slice-k7m2q5xa-12"), "k7m2q5xa")

    def test_near_misses_are_not_keyed(self):
        for b in ("feature/slice-K7m2q9xa-1",      # upper case
                  "feature/slice-k7m2q5x-1",       # 7 characters
                  "feature/slice-k7m2q5xaa-1",     # 9 characters
                  "feature/slice-k7m2q5x0-1",      # 0 is not in the alphabet
                  "feature/slice-k7m2q5x1-1",      # 1 neither
                  "feature/slice-k7m2q98a-1",      # 8
                  "feature/slice-k7m2q99a-1",      # 9
                  "feature/slice-k7m2q5xa-0",      # slice 0
                  "feature/slice-k7m2q5xa-01",     # leading zero
                  "feature/slice-k7m2q5xa-",       # no number
                  "feature/slice-k7m2q5xa-1-agent",  # suffix
                  "x/feature/slice-k7m2q5xa-1",    # prefix
                  "feature/slice-k7m2q5xa-1\n",    # trailing newline
                  "feature/epic-6380-slice-1",     # a public slice
                  "feature/slice-k7m2q5xa",        # no slice number
                  "", None):
            self.assertIsNone(pr.keyed_token(b), repr(b))


class Resolve(unittest.TestCase):
    def rows(self, *pairs):
        return json.dumps([{"item_id": i, "work_key": k} for i, k in pairs])

    def test_one_item(self):
        self.assertEqual(pr.resolve(TOKEN, self.rows((ITEM, TOKEN), (ITEM2, OTHER))), "item:" + ITEM)

    def test_unknown_key(self):
        self.assertEqual(pr.resolve(TOKEN, self.rows((ITEM2, OTHER))), "refuse:work_key_unknown")
        self.assertEqual(pr.resolve(TOKEN, "[]"), "refuse:work_key_unknown")

    def test_a_key_that_is_no_token(self):
        for t in ("K7m2q9xa", "short", "", "k7m2q5x0"):
            self.assertEqual(pr.resolve(t, self.rows((ITEM, t))), "refuse:work_key_unknown", t)

    def test_two_items_with_one_key(self):
        self.assertEqual(pr.resolve(TOKEN, self.rows((ITEM, TOKEN), (ITEM2, TOKEN))), "refuse:work_key_collision")

    def test_the_same_item_twice_is_one_item(self):
        self.assertEqual(pr.resolve(TOKEN, self.rows((ITEM, TOKEN), (ITEM, TOKEN))), "item:" + ITEM)

    def test_an_unreadable_list(self):
        for text in ("", "not json", "{}", '"x"', "null"):
            self.assertEqual(pr.resolve(TOKEN, text), "refuse:work_keys_unreadable", text)

    def test_a_row_with_a_bad_item_id_does_not_count(self):
        self.assertEqual(pr.resolve(TOKEN, self.rows(("not-an-id", TOKEN))), "refuse:work_key_unknown")
        self.assertEqual(pr.resolve(TOKEN, json.dumps(["x", 1, None, {"work_key": TOKEN}])),
                         "refuse:work_key_unknown")


class Check(unittest.TestCase):
    def test_a_private_item(self):
        self.assertEqual(pr.check(json.dumps({"body": BODY, "issue_num": None, "status": "In Progress"})), "ok")

    def test_the_marker_in_any_case_and_spacing(self):
        self.assertEqual(pr.check(json.dumps({"body": "<!--   PRIVATE-security-draft-->\nx"})), "ok")

    def test_no_marker(self):
        self.assertEqual(pr.check(json.dumps({"body": "A plain item body.", "issue_num": None})),
                         "refuse:not_a_private_item")

    def test_an_item_with_an_issue_is_not_private(self):
        self.assertEqual(pr.check(json.dumps({"body": BODY, "issue_num": 12})), "refuse:not_a_private_item")

    def test_unreadable(self):
        for text in ("", "nope", "[]", json.dumps({"body": None}), json.dumps({"title": "x"}), json.dumps({"body": 3})):
            self.assertEqual(pr.check(text), "refuse:private_item_unreadable", text)

    def test_command_line_prints_one_line_and_no_text(self):
        r = subprocess.run([sys.executable, "-I", REVIEW_PY, "check"], input=json.dumps({"body": "plain"}),
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "refuse:not_a_private_item"))
        r = subprocess.run([sys.executable, "-I", REVIEW_PY, "resolve", TOKEN], input="[]",
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "refuse:work_key_unknown"))
        self.assertEqual(subprocess.run([sys.executable, "-I", REVIEW_PY, "nope"], capture_output=True).returncode, 2)
        self.assertEqual(subprocess.run([sys.executable, "-I", REVIEW_PY, "check", "x"], capture_output=True).returncode, 2)


class GuardFile(Base):
    def test_the_newest_guard_of_the_run_is_found(self):
        make_run(self.runs, "run-old", mtime=1000)
        new = make_run(self.runs, "run-new", mtime=2000)
        self.assertEqual(pr.guard_file(TOKEN, ITEM), "file:" + os.path.join(new, publicguard.FILE_NAME))

    def test_another_token_or_item_is_not_taken(self):
        make_run(self.runs, "run-a", token=OTHER)
        make_run(self.runs, "run-b", item=ITEM2)
        self.assertEqual(pr.guard_file(TOKEN, ITEM), "refuse:private_guard_unavailable")

    def test_a_run_that_is_not_private_is_not_taken(self):
        make_run(self.runs, "run-a", private=False)
        self.assertEqual(pr.guard_file(TOKEN, ITEM), "refuse:private_guard_unavailable")

    def test_a_link_or_bad_data_or_no_file_is_not_taken(self):
        make_run(self.runs, "run-link", link=True)
        make_run(self.runs, "run-bad", bad=True)
        make_run(self.runs, "run-none", guard=False)
        self.assertEqual(pr.guard_file(TOKEN, ITEM), "refuse:private_guard_unavailable")

    def test_no_runs_folder(self):
        os.environ["CFGMS_FSM_RUNS_DIR"] = os.path.join(self.tmp.name, "missing")
        self.assertEqual(pr.guard_file(TOKEN, ITEM), "refuse:private_guard_unavailable")

    def test_bad_arguments_refuse(self):
        make_run(self.runs, "run-a")
        self.assertEqual(pr.guard_file("K7m2q9xa", ITEM), "refuse:private_guard_unavailable")
        self.assertEqual(pr.guard_file(TOKEN, "not-an-item"), "refuse:private_guard_unavailable")

    def test_a_bad_run_json_is_skipped(self):
        d = make_run(self.runs, "run-a")
        bad = os.path.join(self.runs, "run-bad")
        os.mkdir(bad)
        with open(os.path.join(bad, "run.json"), "w") as fh:
            fh.write("{")
        self.assertEqual(pr.guard_file(TOKEN, ITEM), "file:" + os.path.join(d, publicguard.FILE_NAME))


class CommentCheck(Base):
    """lib/public-text-check.py: the same publicguard check as the publish path."""

    def test_a_branch_that_is_not_keyed_is_not_checked(self):
        # no guard anywhere, and a deny word in the text: still exit 0
        for b in ("feature/epic-77-slice-2", "feature/story-5-agent", "main", "feature/slices-1"):
            rc, out, _ = self.cli(b, "an attack and a bypass\n")
            self.assertEqual((rc, out), (0, ""), b)

    def test_a_near_miss_in_the_keyed_name_space_is_unavailable_not_a_pass(self):
        # feature/slice- with no exact token form: no guard data can exist for it
        make_run(self.runs, "run-a")
        for b in ("feature/slice-K7m2q5xa-1", "feature/slice-k7m2q9xa-1", "feature/slice-k7m2q5xa-0",
                  "feature/slice-k7m2q5xa-1-agent", "x/FEATURE/slice-k7m2q5xa-1", "feature/slice-foo"):
            rc, out, _ = self.cli(b, CLEAN)
            self.assertEqual((rc, out.strip()), (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"), b)

    def test_a_clean_comment_on_a_keyed_slice(self):
        make_run(self.runs, "run-a")
        self.assertEqual(self.cli(KEYED_BRANCH, CLEAN)[:2], (0, ""))

    def test_a_deny_word_is_refused_with_a_code_and_not_the_word(self):
        make_run(self.runs, "run-a")
        rc, out, err = self.cli(KEYED_BRANCH, "This closes an exploit path.\n")
        self.assertEqual(rc, 3)
        self.assertEqual(out, "PUBLIC_TEXT_REFUSED:deny_word")
        self.assertNotIn("exploit", out + err)

    def test_a_copy_of_the_item_body_is_refused(self):
        make_run(self.runs, "run-a")
        rc, out, _ = self.cli(KEYED_BRANCH, "Note: the widget service rotates its signing keys on a schedule and never reuses.\n")
        self.assertEqual(rc, 3)
        self.assertIn("body_copy", out)
        self.assertNotIn("widget", out)

    def test_an_item_term_the_item_marks_is_refused(self):
        make_run(self.runs, "run-a")
        rc, out, _ = self.cli(KEYED_BRANCH, "Changed the gadget handshake test.\n")
        self.assertEqual(rc, 3)
        self.assertIn("item_term", out)

    def test_the_item_id_is_refused(self):
        make_run(self.runs, "run-a")
        rc, out, _ = self.cli(KEYED_BRANCH, "See %s for more.\n" % ITEM)
        self.assertEqual(rc, 3)
        self.assertIn("item_id", out)

    def test_no_guard_data_is_unavailable_not_a_pass(self):
        rc, out, _ = self.cli(KEYED_BRANCH, CLEAN)
        self.assertEqual((rc, out), (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))

    def test_guard_data_of_another_token_is_not_used(self):
        make_run(self.runs, "run-a", token=OTHER)
        self.assertEqual(self.cli(KEYED_BRANCH, CLEAN)[:2], (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))

    def test_the_guard_file_of_the_environment(self):
        d = make_run(self.runs, "run-a")
        # a different runs folder: only the file named by the variable can answer
        os.environ["CFGMS_FSM_RUNS_DIR"] = os.path.join(self.tmp.name, "none")
        env = {"CFGMS_PUBLIC_GUARD_FILE": os.path.join(d, publicguard.FILE_NAME)}
        self.assertEqual(self.cli(KEYED_BRANCH, CLEAN, env)[:2], (0, ""))
        self.assertEqual(self.cli(KEYED_BRANCH, "an exploit\n", env)[:2], (3, "PUBLIC_TEXT_REFUSED:deny_word"))

    def test_bad_guard_file_of_the_environment_is_unavailable(self):
        make_run(self.runs, "run-a")
        for name, content in (("public-guard.json", "{nope"), ("public-guard.json", json.dumps({"version": 99})),
                              ("other-name.json", json.dumps(guard_data()))):
            f = os.path.join(self.tmp.name, name)
            with open(f, "w") as fh:
                fh.write(content)
            rc, out, _ = self.cli(KEYED_BRANCH, CLEAN, {"CFGMS_PUBLIC_GUARD_FILE": f})
            self.assertEqual((rc, out), (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"), name + content[:8])
        rc, out, _ = self.cli(KEYED_BRANCH, CLEAN, {"CFGMS_PUBLIC_GUARD_FILE": os.path.join(self.tmp.name, "gone", "public-guard.json")})
        self.assertEqual((rc, out), (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))

    def test_a_text_that_cannot_be_read_is_unavailable(self):
        make_run(self.runs, "run-a")
        r = subprocess.run([sys.executable, "-I", CHECK, "check", KEYED_BRANCH, os.path.join(self.tmp.name, "absent.md")],
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))

    def test_text_on_stdin(self):
        make_run(self.runs, "run-a")
        r = subprocess.run([sys.executable, "-I", CHECK, "check", KEYED_BRANCH, "-"], input="an exploit\n",
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "PUBLIC_TEXT_REFUSED:deny_word"))

    def test_bad_arguments(self):
        r = subprocess.run([sys.executable, "-I", CHECK, "check"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)

    def test_it_uses_the_publicguard_module_and_has_no_word_list_of_its_own(self):
        with open(CHECK) as fh:
            src = fh.read()
        self.assertIn("check_texts", src)
        for word in ("exploit", "vulnerab", "bypass", "leak"):
            self.assertNotIn(word, src.replace("<kind>", ""), word)


class Switch(unittest.TestCase):
    """`dispatch --private` and the preflight look for one exact line in
    agent-dispatch.sh. It is the switch for the review of a keyed slice."""

    LINE = "# cfgms-capability: keyed-slice-review"

    def read(self, *parts):
        with open(os.path.join(SCRIPTS, *parts)) as fh:
            return fh.read()

    def test_the_line_is_in_the_dispatcher_once_and_exact(self):
        lines = self.read("agent-dispatch.sh").split("\n")
        self.assertEqual(lines.count(self.LINE), 1)

    def test_the_readers_look_for_the_same_line(self):
        self.assertIn("grep -qxF '%s'" % self.LINE, self.read("po-act.sh"))
        self.assertIn('line.rstrip("\\n") == "%s"' % self.LINE, self.read("po-cycle-preflight.py"))

    def test_the_dispatcher_resolves_a_keyed_branch_with_the_same_alphabet(self):
        src = self.read("agent-dispatch.sh")
        self.assertIn("feature/slice-([%s]{8})-" % "abcdefghijklmnopqrstuvwxyz234567", src)
        self.assertEqual(pr.KEYED_BRANCH_RE.pattern.count("abcdefghijklmnopqrstuvwxyz234567"), 1)


if __name__ == "__main__":
    unittest.main()
