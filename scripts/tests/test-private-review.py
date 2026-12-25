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


class KeyedNameRule(unittest.TestCase):
    """One rule for the name of a keyed slice: keyed_branch.py (Python callers)
    and lib/keyed-branch.sh (shell callers). The two agree."""

    NAMES = [
        "feature/slice-k7m2q5xa-2", "feature/slice-k7m2q5xa-10", "feature/slice-k7m2q5xa-0",
        "feature/slice-k7m2q5xa-02", "feature/slice-K7m2q5xa-2", "feature/slice-k7m2q9xa-2",
        "feature/slice-k7m2q5x-2", "feature/slice-k7m2q5xab-2", "feature/slice-k7m2q5xa-2-agent",
        "xfeature/slice-k7m2q5xa-2", "FEATURE/SLICE-k7m2q5xa-2", "feature/slice-", "feature/slice-foo",
        "feature/slices-1", "feature/epic-77-slice-2", "feature/story-5-agent", "main", "",
        "feature/story-5-feature/slice-k7m2q5xa-2", "feature/slice-k7m2q5xa-2\n", "feature/slice-k7m2q5xa-٣",
    ]

    def bash(self, func, name):
        lib = os.path.join(SCRIPTS, "lib", "keyed-branch.sh")
        r = subprocess.run(["bash", "-c", 'source "$1"; %s "$2"' % func, "x", lib, name], capture_output=True)
        return r.returncode == 0

    def test_python_and_the_resolver_agree_on_the_exact_form(self):
        import keyed_branch
        disp = os.path.join(SCRIPTS, "agent-dispatch.sh")
        for n in self.NAMES:
            r = subprocess.run(["bash", "-c", 'source "$1"; resolve_pr_story_or_item "$2" ""', "x", disp, n],
                               capture_output=True, text=True)
            ex = keyed_branch.exact(n)
            if ex:
                self.assertEqual(r.stdout.strip(), "KEYED:%s:%d" % ex, repr(n))
            elif keyed_branch.in_space(n):
                self.assertEqual(r.stdout.strip(), "REFUSED:keyed_slice_branch", repr(n))
            else:
                self.assertNotIn("keyed_slice_branch", r.stdout, repr(n))
                self.assertNotIn("KEYED", r.stdout, repr(n))

    def test_python_and_shell_agree_on_the_name_space(self):
        import keyed_branch
        for n in self.NAMES:
            self.assertEqual(keyed_branch.in_space(n), self.bash("_keyed_slice_branch", n), repr(n))

    def test_exact_means_exact(self):
        import keyed_branch
        self.assertEqual(keyed_branch.exact("feature/slice-k7m2q5xa-12"), ("k7m2q5xa", 12))
        for n in self.NAMES[2:]:
            self.assertIsNone(keyed_branch.exact(n), repr(n))

    def test_a_near_miss_is_in_the_space_and_not_exact_in_any_case(self):
        import keyed_branch
        for n in ("feature/slice-K7m2q5xa-2", "FEATURE/SLICE-k7m2q5xa-2", "xfeature/slice-k7m2q5xa-2",
                  "feature/slice-k7m2q5xa-2\n", "feature/story-5-feature/slice-k7m2q5xa-2", "feature/slice-foo"):
            self.assertTrue(keyed_branch.near_miss(n), repr(n))
        for n in ("feature/slice-k7m2q5xa-2", "feature/epic-7-slice-1", "main", "feature/slices-1"):
            self.assertFalse(keyed_branch.near_miss(n), repr(n))

    def test_the_resolver_uses_the_same_alphabet(self):
        import keyed_branch
        alpha = "abcdefghijklmnopqrstuvwxyz234567"
        self.assertIn("[%s]{8}" % alpha, keyed_branch.KEYED_BRANCH_RE.pattern)
        with open(os.path.join(SCRIPTS, "agent-dispatch.sh")) as fh:
            self.assertIn("[%s]{8}" % alpha, fh.read())


class SafeReads(Base):
    """Data files are read as regular files, without following a link and
    without waiting: a FIFO in their place is refused, never waited for."""

    def fifo(self, path):
        os.mkfifo(path)
        return path

    def run_py(self, code, timeout=20):
        return subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path[:0] = %r\n%s" % (
            [SCRIPTS, os.path.join(SCRIPTS, "fsm")], code)], capture_output=True, text=True, timeout=timeout)

    def test_a_fifo_is_not_read_and_not_waited_for(self):
        p = self.fifo(os.path.join(self.tmp.name, "f"))
        r = self.run_py("import private_review as p; print(p.read_regular(%r))" % p)
        self.assertEqual(r.stdout.strip(), "None", r.stderr)

    def test_a_fifo_with_a_writer_is_not_read_either(self):
        # a regular-file test, not only an empty answer: valid JSON in a pipe is refused
        p = self.fifo(os.path.join(self.tmp.name, "f"))
        fd = os.open(p, os.O_RDWR)
        try:
            os.write(fd, b'{"a": 1}')
            r = self.run_py("import private_review as p; print(p.read_regular(%r))" % p)
        finally:
            os.close(fd)
        self.assertEqual(r.stdout.strip(), "None", r.stderr)

    def test_a_link_is_not_followed(self):
        real = os.path.join(self.tmp.name, "real")
        with open(real, "w") as fh:
            fh.write("{}")
        link = os.path.join(self.tmp.name, "link")
        os.symlink(real, link)
        self.assertIsNone(pr.read_regular(link))
        self.assertEqual(pr.read_regular(real), b"{}")

    def test_a_file_over_the_cap_is_refused_and_one_at_the_cap_is_read(self):
        f = os.path.join(self.tmp.name, "big")
        with open(f, "wb") as fh:
            fh.write(b"x" * 11)
        self.assertIsNone(pr.read_regular(f, 10))
        self.assertEqual(len(pr.read_regular(f, 11)), 11)

    def test_a_fifo_named_run_json_does_not_hang_the_search(self):
        d = make_run(self.runs, "run-a")
        os.remove(os.path.join(d, "run.json"))
        self.fifo(os.path.join(d, "run.json"))
        r = self.run_py("import private_review as p; print(p.find_guard_file(%r))" % TOKEN)
        self.assertEqual(r.stdout.strip(), "None", r.stderr)

    def test_a_fifo_named_public_guard_json_does_not_hang_the_search(self):
        d = make_run(self.runs, "run-a", guard=False)
        self.fifo(os.path.join(d, publicguard.FILE_NAME))
        r = self.run_py("import private_review as p; print(p.find_guard_file(%r))" % TOKEN)
        self.assertEqual(r.stdout.strip(), "None", r.stderr)

    def test_a_fifo_as_the_guard_file_of_the_environment_is_unavailable_at_once(self):
        d = os.path.join(self.tmp.name, "g")
        os.mkdir(d)
        f = self.fifo(os.path.join(d, publicguard.FILE_NAME))
        r = subprocess.run([sys.executable, "-I", CHECK, "check", KEYED_BRANCH, os.devnull],
                           capture_output=True, text=True, timeout=20, env=dict(os.environ, CFGMS_PUBLIC_GUARD_FILE=f))
        self.assertEqual((r.returncode, r.stdout.strip()), (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))

    def test_a_fifo_as_the_text_is_unavailable_at_once(self):
        make_run(self.runs, "run-a")
        f = self.fifo(os.path.join(self.tmp.name, "text.md"))
        r = subprocess.run([sys.executable, "-I", CHECK, "check", KEYED_BRANCH, f],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual((r.returncode, r.stdout.strip()), (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))

    def test_a_link_as_the_guard_file_of_the_environment_is_unavailable(self):
        d = make_run(self.runs, "run-a")
        link = os.path.join(self.tmp.name, "lk", publicguard.FILE_NAME)
        os.makedirs(os.path.dirname(link))
        os.symlink(os.path.join(d, publicguard.FILE_NAME), link)
        self.assertEqual(self.cli(KEYED_BRANCH, CLEAN, {"CFGMS_PUBLIC_GUARD_FILE": link})[:2],
                         (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))

    def test_a_file_that_is_a_guard_by_content_but_not_by_name_is_refused(self):
        d = make_run(self.runs, "run-a")
        other = os.path.join(self.tmp.name, "o", "copy.json")
        os.makedirs(os.path.dirname(other))
        with open(os.path.join(d, publicguard.FILE_NAME)) as src, open(other, "w") as dst:
            dst.write(src.read())
        self.assertEqual(self.cli(KEYED_BRANCH, CLEAN, {"CFGMS_PUBLIC_GUARD_FILE": other})[:2],
                         (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))


class TextLimits(Base):
    def test_a_text_over_the_cap_is_unavailable_and_one_at_the_cap_is_checked(self):
        make_run(self.runs, "run-a")
        cap = 1024 * 1024
        ok = ("a " * cap)[:cap]
        self.assertEqual(self.cli(KEYED_BRANCH, ok)[:2], (0, ""))
        self.assertEqual(self.cli(KEYED_BRANCH, ok + "a")[:2], (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))

    def test_a_text_on_stdin_over_the_cap_is_unavailable(self):
        make_run(self.runs, "run-a")
        cap = 1024 * 1024
        r = subprocess.run([sys.executable, "-I", CHECK, "check", KEYED_BRANCH, "-"], input=("a " * cap)[:cap] + "a",
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))

    def test_any_failure_inside_the_check_is_unavailable_not_a_traceback(self):
        make_run(self.runs, "run-a")
        spec = importlib.util.spec_from_file_location("public_text_check", CHECK)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        path = os.path.join(self.tmp.name, "t.md")
        with open(path, "w") as fh:
            fh.write(CLEAN)
        saved = publicguard.Guard.check_texts

        def boom(self, texts):
            raise RuntimeError("boom")
        publicguard.Guard.check_texts = boom
        try:
            import io
            import contextlib
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = mod.main(["x", "check", KEYED_BRANCH, path])
        finally:
            publicguard.Guard.check_texts = saved
        self.assertEqual((rc, buf.getvalue().strip()), (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"))


class VerdictNames(Base):
    """The comment check adds the judge verdict names, as the supervisor's
    guard_now does: on the host path (the memory folder is read) and on the
    container path (the host wrote the names into a terms file at launch)."""

    SLUG = "keep-stale-tokens-after-logout"
    TEXT = "The slice now handles keep stale tokens after logout in the loop.\n"

    def make_with_memory(self):
        mem = os.path.join(self.tmp.name, "mem")
        n = workkey.number_of(TOKEN)
        vd = os.path.join(mem, "areas", "core", "epics", str(n), "verdicts")
        os.makedirs(vd)
        with open(os.path.join(vd, "2026-12-20-%s.md" % self.SLUG), "w") as fh:
            fh.write("x")
        d = make_run(self.runs, "run-a")
        with open(os.path.join(d, "run.json"), "w") as fh:
            json.dump({"public_token": TOKEN, "item_id": ITEM, "private": True, "memory_dir": mem}, fh)
        return d, mem

    def test_without_the_names_the_text_passes(self):
        make_run(self.runs, "run-a")
        self.assertEqual(self.cli(KEYED_BRANCH, self.TEXT)[:2], (0, ""))

    def test_host_path_refuses_a_verdict_name(self):
        self.make_with_memory()
        rc, out, err = self.cli(KEYED_BRANCH, self.TEXT)
        self.assertEqual((rc, out), (3, "PUBLIC_TEXT_REFUSED:item_term"))
        self.assertNotIn("stale", out + err)

    def test_host_path_with_the_guard_file_of_the_environment(self):
        d, _ = self.make_with_memory()
        env = {"CFGMS_PUBLIC_GUARD_FILE": os.path.join(d, publicguard.FILE_NAME), "CFGMS_FSM_RUNS_DIR": os.path.join(self.tmp.name, "none")}
        self.assertEqual(self.cli(KEYED_BRANCH, self.TEXT, env)[:2], (3, "PUBLIC_TEXT_REFUSED:item_term"))

    def test_the_verdict_terms_command_writes_the_names_next_to_the_guard(self):
        d, _ = self.make_with_memory()
        out = pr.write_verdict_terms(TOKEN, ITEM)
        f = os.path.join(d, "verdict-terms.json")
        self.assertEqual(out, "file:" + f)
        self.assertEqual(oct(os.stat(f).st_mode & 0o777), "0o600")
        with open(f) as fh:
            self.assertEqual(json.load(fh), [["keep", "stale", "tokens", "after", "logout"]])

    def test_container_path_refuses_a_verdict_name_through_the_terms_file(self):
        d, _ = self.make_with_memory()
        pr.write_verdict_terms(TOKEN, ITEM)
        # what the container has: the two files only, no run.json, no memory folder
        box = os.path.join(self.tmp.name, "deny")
        os.mkdir(box)
        for n in (publicguard.FILE_NAME, "verdict-terms.json"):
            with open(os.path.join(d, n)) as src, open(os.path.join(box, n), "w") as dst:
                dst.write(src.read())
        env = {"CFGMS_PUBLIC_GUARD_FILE": os.path.join(box, publicguard.FILE_NAME),
               "CFGMS_PUBLIC_VERDICT_TERMS_FILE": os.path.join(box, "verdict-terms.json"),
               "CFGMS_FSM_RUNS_DIR": os.path.join(self.tmp.name, "none")}
        self.assertEqual(self.cli(KEYED_BRANCH, self.TEXT, env)[:2], (3, "PUBLIC_TEXT_REFUSED:item_term"))
        self.assertEqual(self.cli(KEYED_BRANCH, CLEAN, env)[:2], (0, ""))

    def test_a_terms_file_that_is_named_and_cannot_be_used_refuses(self):
        d, _ = self.make_with_memory()
        box = os.path.join(self.tmp.name, "deny")
        os.mkdir(box)
        with open(os.path.join(d, publicguard.FILE_NAME)) as src, open(os.path.join(box, publicguard.FILE_NAME), "w") as dst:
            dst.write(src.read())
        base = {"CFGMS_PUBLIC_GUARD_FILE": os.path.join(box, publicguard.FILE_NAME)}
        bad = {
            "missing": None, "not json": "{nope", "not a list": '{"a": 1}', "a term that is no list": '["abc"]',
            "an empty term": "[[]]", "a word that is no string": "[[1, 2]]", "an empty word": '[[""]]',
            "too many": json.dumps([["a", "b"]] * (publicguard.VERDICT_NAMES_CAP + 1)),
        }
        for what, content in bad.items():
            f = os.path.join(box, "t.json")
            if os.path.lexists(f):
                os.remove(f)
            if content is not None:
                with open(f, "w") as fh:
                    fh.write(content)
            env = dict(base, CFGMS_PUBLIC_VERDICT_TERMS_FILE=f)
            self.assertEqual(self.cli(KEYED_BRANCH, CLEAN, env)[:2], (4, "PUBLIC_TEXT_GUARD_UNAVAILABLE"), what)

    def test_verdict_terms_command_refuses_without_a_run(self):
        self.assertEqual(pr.write_verdict_terms(TOKEN, ITEM), "refuse:private_guard_unavailable")
        self.assertEqual(pr.write_verdict_terms("bad", ITEM), "refuse:private_guard_unavailable")
        make_run(self.runs, "run-a")
        self.assertEqual(pr.write_verdict_terms(TOKEN, "nope"), "refuse:private_guard_unavailable")

    def test_verdict_terms_with_no_memory_folder_is_an_empty_list(self):
        d = make_run(self.runs, "run-a")
        self.assertEqual(pr.write_verdict_terms(TOKEN, ITEM), "file:" + os.path.join(d, "verdict-terms.json"))
        with open(os.path.join(d, "verdict-terms.json")) as fh:
            self.assertEqual(json.load(fh), [])

    def test_the_command_line_of_verdict_terms(self):
        make_run(self.runs, "run-a")
        r = subprocess.run([sys.executable, "-I", REVIEW_PY, "verdict-terms", TOKEN, ITEM], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.stdout.startswith("file:"))


H1 = "1" * 40
H2 = "2" * 40
H3 = "3" * 40


class ClaimFile(Base):
    """The owner's claim of a slice goes to the reviewer through a private
    file of the run folder, never into a public text. The file holds the
    rounds up to the round that is the head of the reviewed pull request."""

    MARK = "Unique marker sentence zq81 about the claim."

    def put(self, d, n, rnd, claim, subject="src: add a thing"):
        with open(os.path.join(d, "slice-%d-r%d-claim.md" % (n, rnd)), "w") as fh:
            fh.write(claim)
        with open(os.path.join(d, "slice-%d-r%d-subject.txt" % (n, rnd)), "w") as fh:
            fh.write(subject)

    def published(self, d, n, rnd, sha, layout="new"):
        """The state record of a published round. layout "old": no `round`
        field on slice_published (the round is in the commit step's scope)."""
        recs = []
        if layout == "old":
            recs.append({"type": "publish_step", "step": "commit", "scope": "s%dr%d" % (n, rnd), "sha": sha})
            recs.append({"type": "slice_published", "slice": n, "sha": sha, "pr": 7})
        else:
            recs.append({"type": "slice_published", "slice": n, "round": rnd, "sha": sha, "pr": 7})
        with open(os.path.join(d, "state.jsonl"), "a") as fh:
            for r in recs:
                fh.write(json.dumps(r) + "\n")

    def two_rounds(self, name="run-a", **kw):
        d = make_run(self.runs, name, **kw)
        self.put(d, 2, 1, self.MARK + " round one\n")
        self.put(d, 2, 2, "Second round words.\n", subject="src: second")
        self.put(d, 3, 1, "Another slice claim.\n")
        self.published(d, 2, 1, H1)
        self.published(d, 2, 2, H2)
        return d

    def text(self, d, n="2"):
        with open(os.path.join(d, "review-claim-s%s.md" % n)) as fh:
            return fh.read()

    def test_the_head_of_round_one_gets_round_one_only(self):
        d = self.two_rounds()
        out = pr.write_claim_file(TOKEN, ITEM, "2", H1)
        f = os.path.join(d, "review-claim-s2.md")
        self.assertEqual(out, "file:" + f)
        self.assertEqual(oct(os.stat(f).st_mode & 0o777), "0o600")
        text = self.text(d)
        self.assertIn("round one", text)
        self.assertNotIn("Second round words.", text)
        self.assertNotIn("Another slice claim.", text)

    def test_the_head_of_round_two_gets_both_rounds_in_order(self):
        d = self.two_rounds()
        pr.write_claim_file(TOKEN, ITEM, "2", H2)
        text = self.text(d)
        self.assertLess(text.index("round one"), text.index("Second round words."))
        self.assertIn("src: second", text)

    def test_a_head_that_is_no_published_round_is_refused_with_its_own_reason(self):
        self.two_rounds()
        self.assertEqual(pr.write_claim_file(TOKEN, ITEM, "2", H3), "refuse:private_claim_head_unknown")
        # a head of another slice does not match
        self.assertEqual(pr.write_claim_file(TOKEN, ITEM, "3", H1), "refuse:private_claim_head_unknown")

    def test_the_run_that_published_the_head_is_found_among_older_runs(self):
        old = self.two_rounds("run-old")
        os.utime(old, (1000, 1000))
        for n in os.listdir(old):
            os.utime(os.path.join(old, n), (1000, 1000))
        new = make_run(self.runs, "run-new")
        self.put(new, 2, 1, "A newer run, other words.\n")
        self.published(new, 2, 1, H3)
        self.assertEqual(pr.write_claim_file(TOKEN, ITEM, "2", H1), "file:" + os.path.join(old, "review-claim-s2.md"))
        self.assertIn("round one", self.text(old))
        self.assertEqual(pr.write_claim_file(TOKEN, ITEM, "2", H3), "file:" + os.path.join(new, "review-claim-s2.md"))
        self.assertNotIn("round one", self.text(new))

    def test_a_run_folder_of_the_older_tooling_still_works(self):
        d = make_run(self.runs, "run-older")
        self.put(d, 4, 1, "Invented claim of an older run.\n")
        self.put(d, 4, 2, "Invented second round.\n")
        self.published(d, 4, 1, H1, layout="old")
        self.published(d, 4, 2, H2, layout="old")
        self.assertEqual(pr.write_claim_file(TOKEN, ITEM, "4", H1), "file:" + os.path.join(d, "review-claim-s4.md"))
        text = self.text(d, "4")
        self.assertIn("Invented claim of an older run.", text)
        self.assertNotIn("Invented second round.", text)

    def test_a_large_state_file_with_a_bad_line_still_finds_the_head(self):
        d = make_run(self.runs, "run-a")
        self.put(d, 2, 1, "x\n")
        with open(os.path.join(d, "state.jsonl"), "w") as fh:
            fh.write("not json\n")
            pad = '{"type":"noise","pad":"' + "p" * 1000 + '"}\n'
            for _ in range(70 * 1024):
                fh.write(pad)
            fh.write(json.dumps({"type": "slice_published", "slice": 2, "round": 1, "sha": H1, "pr": 7}) + "\n")
        self.assertEqual(pr.write_claim_file(TOKEN, ITEM, "2", H1), "file:" + os.path.join(d, "review-claim-s2.md"))

    def test_round_ten_comes_after_round_nine(self):
        d = make_run(self.runs, "run-a")
        self.put(d, 1, 10, "ten\n")
        self.put(d, 1, 9, "nine\n")
        self.published(d, 1, 10, H1)
        pr.write_claim_file(TOKEN, ITEM, "1", H1)
        text = self.text(d, "1")
        self.assertLess(text.index("nine"), text.index("ten"))

    def test_refuses_without_a_claim_a_run_or_a_good_argument(self):
        self.assertEqual(pr.write_claim_file(TOKEN, ITEM, "2", H1), "refuse:private_claim_unavailable")
        d = make_run(self.runs, "run-a")
        self.assertEqual(pr.write_claim_file(TOKEN, ITEM, "2", H1), "refuse:private_claim_head_unknown")
        self.put(d, 2, 1, "x\n")
        self.published(d, 2, 1, H1)
        for bad in ("0", "02", "x", "", "2/../3", "-1"):
            self.assertEqual(pr.write_claim_file(TOKEN, ITEM, bad, H1), "refuse:private_claim_unavailable", bad)
        for bad_head in ("", "abc", "G" * 40, "A" * 40, "a" * 41):
            self.assertEqual(pr.write_claim_file(TOKEN, ITEM, "2", bad_head), "refuse:private_claim_unavailable", bad_head)
        self.assertEqual(pr.write_claim_file("bad", ITEM, "2", H1), "refuse:private_claim_unavailable")
        self.assertEqual(pr.write_claim_file(TOKEN, "nope", "2", H1), "refuse:private_claim_unavailable")

    def test_a_claim_that_is_a_link_is_left_out(self):
        d = make_run(self.runs, "run-a")
        real = os.path.join(self.tmp.name, "real.md")
        with open(real, "w") as fh:
            fh.write("through a link\n")
        os.symlink(real, os.path.join(d, "slice-2-r1-claim.md"))
        self.published(d, 2, 1, H1)
        self.assertEqual(pr.write_claim_file(TOKEN, ITEM, "2", H1), "refuse:private_claim_unavailable")

    def test_the_command_line_of_claim_file(self):
        d = self.two_rounds()
        r = subprocess.run([sys.executable, "-I", REVIEW_PY, "claim-file", TOKEN, ITEM, "2", H1],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "file:" + os.path.join(d, "review-claim-s2.md"))
        self.assertNotIn(self.MARK, r.stdout + r.stderr)


class CommentShape(Base):
    """On a keyed slice the comment of `pipeline-helper.sh comment` has one of
    two fixed forms (public-text-check.py --shape review)."""

    PASS = ("<!-- cfgms-acceptance-review -->\n## Acceptance Review \u2014 PASS\n"
            "Reviewed head: %s\nNo findings.\n" % H1)
    FAIL = ("<!-- cfgms-acceptance-review -->\n## Acceptance Review \u2014 FAIL\n"
            "Reviewed head: %s\n2 findings were given to the owner.\n" % H1)
    WAIT = "The review waits for the checks to finish.\n"

    def shape(self, text, branch=KEYED_BRANCH):
        path = os.path.join(self.tmp.name, "c.md")
        with open(path, "w") as fh:
            fh.write(text)
        if not os.path.exists(os.path.join(self.runs, "run-a")):
            make_run(self.runs, "run-a")
        r = subprocess.run([sys.executable, "-I", CHECK, "check", branch, path, "--shape", "review"],
                           capture_output=True, text=True)
        return r.returncode, r.stdout.strip()

    def test_the_allowed_forms_pass(self):
        for t in (self.PASS, self.FAIL, self.WAIT, self.PASS.rstrip("\n"), self.PASS + "\n\n",
                  self.FAIL.replace("2 findings were", "1 finding was")):
            self.assertEqual(self.shape(t), (0, ""), t)

    def test_anything_else_is_refused_with_the_shape_code(self):
        for t in (self.PASS + "The loop is now bounded.\n",
                  "A plain sentence.\n",
                  self.PASS.replace("No findings.", "No findings. All good."),
                  self.PASS.replace("PASS", "MAYBE"),
                  self.PASS.replace("Reviewed head: " + H1, "Reviewed head: abc"),
                  self.PASS.replace("<!-- cfgms-acceptance-review -->\n", ""),
                  self.PASS.replace("No findings.", "### Findings to repair\n- R1: a.go: x"),
                  self.WAIT + "More.\n", ""):
            self.assertEqual(self.shape(t), (5, "PUBLIC_TEXT_SHAPE_REFUSED"), repr(t))

    def test_spaces_at_line_ends_and_blank_lines_at_the_ends_are_stripped_and_the_file_is_rewritten(self):
        lines = self.PASS.rstrip("\n").split("\n")
        sloppy = "\n\n  \n" + "  \n".join(lines) + " \t\n\n\n"
        path = os.path.join(self.tmp.name, "c.md")
        self.assertEqual(self.shape(sloppy), (0, ""))
        with open(path) as fh:
            self.assertEqual(fh.read(), self.PASS)

    def test_other_dashes_and_inner_changes_stay_refused(self):
        for t in (self.PASS.replace("\u2014", "-"), self.PASS.replace("\u2014", "\u2013"),
                  self.PASS.replace("\n", "\n\n", 1), self.PASS.replace("## ", " ## ")):
            self.assertEqual(self.shape(t), (5, "PUBLIC_TEXT_SHAPE_REFUSED"), repr(t))

    def test_refuse_keyed_refuses_a_keyed_branch_only(self):
        path = os.path.join(self.tmp.name, "c.md")
        with open(path, "w") as fh:
            fh.write("plain\n")
        for branch, want in ((KEYED_BRANCH, (6, "PUBLIC_TEXT_KEYED_REFUSED")),
                             ("feature/slice-BAD-1", (6, "PUBLIC_TEXT_KEYED_REFUSED")),
                             ("feature/story-12-x", (0, ""))):
            r = subprocess.run([sys.executable, "-I", CHECK, "check", branch, path, "--refuse-keyed"],
                               capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout.strip()), want, branch)

    def test_a_branch_that_is_not_keyed_is_not_shaped(self):
        self.assertEqual(self.shape("A plain sentence.\n", branch="feature/story-12-x"), (0, ""))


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
