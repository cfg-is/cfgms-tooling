#!/usr/bin/env python3
"""
Tests: the keys of a private run (scripts/fsm/workkey.py) and the check of
what it publishes (scripts/fsm/publicguard.py).

Unit tests, no supervisor and no GitHub. The false-hit cases are plain texts
that an honest fix writes: they must pass.

Run: python3 .claude/tooling/scripts/tests/test-fsm-private-guard.py
"""
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fsm_testlib  # noqa: E402,F401  (puts scripts/fsm on sys.path)
import publicguard as PG  # noqa: E402
import workkey as WK  # noqa: E402

ITEM = "PVTI_lADOprivateitem7"
TITLE = "Revocation entries vanish when a controller node restarts"
BODY = """<!-- private-security-draft -->
<!-- owner-flow -->

## Goal
Revocation entries are kept in the shared durable store, so a restart of one
controller node keeps every entry and every node refuses a revoked session.

## Files In Scope
- `pkg/session/revocation.go`
- `features/controller/session/store.go`

## Do not publish
- replay window
- `checkRevokedLate`
"""


def guard(number=None):
    n = number or WK.number_of("abcdefgh")
    return PG.Guard(PG.Guard.build(ITEM, n, TITLE, BODY)), n


class TestWorkKey(unittest.TestCase):
    def test_token_shape_and_number_range(self):
        for _ in range(200):
            t = WK.new_token()
            self.assertTrue(WK.is_token(t), t)
            n = WK.number_of(t)
            self.assertTrue(WK.is_private_number(n))
            self.assertTrue(900000000 <= n < 10 ** 9)

    def test_number_is_fixed_for_a_token(self):
        self.assertEqual(WK.number_of("aaaaaaaa"), 900000000)
        self.assertEqual(WK.number_of("aaaaaaab"), 900000001)
        self.assertEqual(WK.number_of("abcdefgh"), WK.number_of("abcdefgh"))

    def test_bad_tokens(self):
        for bad in ("", "ABCDEFGH", "abcdefg", "abcdefghi", "abcdefg1", "abcdefg8", None, 12345678):
            self.assertFalse(WK.is_token(bad), bad)
        with self.assertRaises(WK.WorkKeyError):
            WK.number_of("abc")

    def test_real_issue_numbers_are_not_private(self):
        for n in (1, 900, 7300, 899999999, 10 ** 9, True, "900000001", None):
            self.assertFalse(WK.is_private_number(n), n)
        self.assertTrue(WK.is_private_number(900000000))

    def test_slice_branch_names_only_the_token(self):
        self.assertEqual(WK.slice_branch("k7m2q7xa", 3), "feature/slice-k7m2q7xa-3")
        for bad in (("K7M2Q7XA", 1), ("k7m2q7xa", 0), ("k7m2q7xa", True)):
            with self.assertRaises(WK.WorkKeyError):
                WK.slice_branch(*bad)

    def test_public_run_id(self):
        t = "k7m2q7xa"
        n = WK.number_of(t)
        rid = f"epic-{n}-20261223T120000Z-a1b2c3"
        self.assertEqual(WK.public_run_id(rid, t), f"w-{t}-20261223T120000Z-a1b2c3")
        self.assertNotIn(str(n), WK.public_run_id(rid, t))
        for bad in ("epic-900-20261223T120000Z-a1b2c3", f"epic-{n}-x", f"story-{n}-20261223T120000Z-a1b2c3"):
            with self.assertRaises(WK.WorkKeyError):
                WK.public_run_id(bad, t)

    def test_check_params(self):
        t = "k7m2q7xa"
        n = WK.number_of(t)
        self.assertEqual(WK.check_params({"epic": 900}), (False, None))
        self.assertEqual(WK.check_params({"epic": 900, "private": False}), (False, None))
        self.assertEqual(WK.check_params({"epic": n, "private": True, "public_token": t}), (True, t))
        bad = [
            {"epic": n},                                          # range without the flag
            {"epic": n, "public_token": t},                       # token without the flag
            {"epic": 900, "private": True, "public_token": t},    # flag outside the range
            {"epic": n, "private": True},                         # no token
            {"epic": n, "private": True, "public_token": "abcdefgh"},  # another number
            {"epic": n, "private": "yes", "public_token": t},     # not a bool
            {"epic": 900, "public_token": t},                     # public run with a token
        ]
        for params in bad:
            with self.assertRaises(WK.WorkKeyError, msg=params):
                WK.check_params(params)


class TestGuardData(unittest.TestCase):
    def test_build_holds_no_body_text(self):
        data = PG.Guard.build(ITEM, 912345678, TITLE, BODY)
        flat = repr(data)
        self.assertNotIn("durable store", flat)
        self.assertNotIn("Revocation entries", flat)
        self.assertEqual(data["terms"], [["replay", "window"], ["check", "revoked", "late"]])

    def test_write_and_load(self):
        d = tempfile.mkdtemp()
        try:
            path = PG.Guard.write(d, PG.Guard.build(ITEM, 912345678, TITLE, BODY))
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            g = PG.Guard.load(d)
            self.assertEqual(g.number, 912345678)
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)

    def test_missing_or_bad_data_is_unavailable(self):
        d = tempfile.mkdtemp()
        try:
            with self.assertRaises(PG.GuardUnavailable):
                PG.Guard.load(d)
            Path(d, PG.FILE_NAME).write_text("{not json")
            with self.assertRaises(PG.GuardUnavailable):
                PG.Guard.load(d)
            for data in ({}, {"version": 1}, {"version": 2, "item_id": ITEM},
                         {"version": 1, "item_id": "x", "number": 1, "title_grams": [],
                          "body_grams": [], "terms": []}):
                with self.assertRaises(PG.GuardUnavailable):
                    PG.Guard(data)
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)

    def test_build_refuses_without_item_or_number(self):
        for args in (("", 1), ("PVTI_x", 0), ("x", 1), ("PVTI_x", True)):
            with self.assertRaises(ValueError):
                PG.Guard.build(args[0], args[1], TITLE, BODY)


class TestGuardHits(unittest.TestCase):
    def setUp(self):
        self.g, self.n = guard()

    def kinds(self, hits):
        return sorted({h.kind for h in hits})

    def test_plain_claim_passes(self):
        claim = ("# Slice 1: entries in the shared store\n\n## What changed\n"
                 "The store keeps each entry in the durable provider and reads it back on start. "
                 "`pkg/session/revocation.go` and `features/controller/session/store.go`.\n")
        self.assertEqual(self.g.check_prose("claim", claim), [])

    def test_item_id_number_and_markers(self):
        for text, kind in ((f"see {ITEM}", "item_id"), (f"see {ITEM.lower()}", "item_id"),
                           (f"part of epic #{self.n}", "number"), (f"epic-{self.n}-x", "number"),
                           ("<!-- Private-Security-Draft -->", "marker"),
                           ("<!--owner-flow-->", "marker"), ("a private-security-draft item", "marker")):
            self.assertIn(kind, self.kinds(self.g.check_code("x", text)), text)
            self.assertIn(kind, self.kinds(self.g.check_prose("x", text)), text)
        # the number only as a digit run of its own
        self.assertEqual(self.g.check_code("x", f"v := 1{self.n}"), [])
        self.assertEqual(self.g.check_code("x", f"v := {self.n}0"), [])

    def test_item_terms_in_code_and_prose(self):
        self.assertIn("item_term", self.kinds(self.g.check_code("x", "const ReplayWindow = 5")))
        self.assertIn("item_term", self.kinds(self.g.check_code("x", "if checkRevokedLate(s) {")))
        self.assertIn("item_term", self.kinds(self.g.check_prose("x", "the replay window is closed")))
        self.assertIn("item_term", self.kinds(self.g.check_prose("path", "pkg/x/replay_window.go")))

    def test_body_copy(self):
        copy = "so a restart of one controller node keeps every entry and every node refuses"
        self.assertIn("body_copy", self.kinds(self.g.check_prose("claim", copy)))
        self.assertIn("body_copy", self.kinds(self.g.check_code("x", f'msg := "{copy}"')))
        # a shorter run is no copy
        self.assertEqual(self.g.check_prose("claim", "a restart of one controller node"), [])

    def test_title_copy(self):
        self.assertIn("title_copy",
                      self.kinds(self.g.check_prose("title", "store: revocation entries vanish when it fails")))
        self.assertEqual(self.g.check_prose("title", "store: revocation entries are durable"), [])

    def test_deny_words_in_prose(self):
        for text in ("an attacker can replace it", "fixes a vulnerability", "TestExploitIsRefused",
                     "a forged proof", "stops a privilege escalation", "this is a security fix",
                     "blocks SQL injection", "CVE-2026-1234", "the private item", "spoofed sender",
                     "prevents account takeover"):
            self.assertIn("deny_word", self.kinds(self.g.check_prose("x", text)), text)

    def test_deny_words_are_not_checked_in_code(self):
        for text in ('attacker := newPeer()', 'forged := &Entry{}', 'var vulnerable = false'):
            self.assertEqual(self.g.check_code("x", text), [], text)

    def test_honest_plain_text_has_no_false_hit(self):
        honest_prose = [
            "a private key is loaded from the OS keychain",
            "the private method keeps its state",
            "dependency injection of the store",
            "TestNoGoroutineLeakAfterClose",
            "do not forget to close the store",
            "forgetting the entry is safe",
            "the module trust mode bypass is for development only",
            "the handler returns 401 Unauthorized",
            "the CSRF token is checked on every form post",
            "the leak test passes",
            "the repair takes over ownership of the folder (takeover of the data dir)",
            "the injected clock",
            "privileged port",
            "tests use auto-generated certificates",
        ]
        for text in honest_prose:
            self.assertEqual(self.g.check_prose("x", text), [], text)

    def test_hit_record_never_holds_the_term(self):
        h = self.g.check_prose("claim", "an attacker")[0]
        self.assertEqual(h.to_dict(), {"where": "claim", "kind": "deny_word"})
        self.assertIn("attacker", h.private_line())


DIFF = """diff --git a/pkg/session/store.go b/pkg/session/store.go
--- a/pkg/session/store.go
+++ b/pkg/session/store.go
@@ -10,0 +11,6 @@ func x() {
+// Revoke keeps the entry in the durable provider.
+func (s *Store) Revoke(id string) error {
+	private := s.inner // the inner store
+	return private.Put(id)
+}
+// see https://example.com/a//b
diff --git a/pkg/session/store_test.go b/pkg/session/store_test.go
new file mode 100644
--- /dev/null
+++ b/pkg/session/store_test.go
@@ -0,0 +1,3 @@
+package session
+
+func TestAttackerCannotReuseEntry(t *testing.T) {
diff --git a/docs/notes.md b/docs/notes.md
--- a/docs/notes.md
+++ b/docs/notes.md
@@ -1 +1,2 @@
 # Notes
+The attacker replays it.
diff --git a/web/src/a.test.ts b/web/src/a.test.ts
--- a/web/src/a.test.ts
+++ b/web/src/a.test.ts
@@ -3,0 +4,2 @@
+  const injection = useInjection(); // dependency injection
+  it("refuses a spoofed origin", () => {
diff --git a/scripts/x.sh b/scripts/x.sh
--- a/scripts/x.sh
+++ b/scripts/x.sh
@@ -1,0 +2 @@
+exploit_count=0  # count of entries
diff --git a/pkg/old.go b/pkg/old.go
deleted file mode 100644
--- a/pkg/old.go
+++ /dev/null
@@ -1,1 +0,0 @@
-// attacker text that is removed
"""


class TestDiff(unittest.TestCase):
    def test_added_lines(self):
        files = dict(PG.added_lines(DIFF))
        self.assertEqual(sorted(files), ["docs/notes.md", "pkg/session/store.go",
                                         "pkg/session/store_test.go", "scripts/x.sh",
                                         "web/src/a.test.ts"])
        self.assertEqual(files["pkg/session/store.go"][0], (11, "// Revoke keeps the entry in the durable provider."))
        self.assertEqual(files["docs/notes.md"], [(2, "The attacker replays it.")])

    def test_check_diff_finds_prose_and_spares_code(self):
        g, _ = guard()
        hits = g.check_diff(DIFF)
        where = sorted({(h.where, h.kind, h.term) for h in hits})
        self.assertEqual(where, [
            ("docs/notes.md line 2", "deny_word", "attacker"),
            ("pkg/session/store_test.go line 3", "deny_word", "attacker"),
            ("web/src/a.test.ts line 5", "deny_word", "spoofed"),
        ])

    def test_paths_are_prose(self):
        g, _ = guard()
        diff = ("diff --git a/pkg/exploit_test.go b/pkg/exploit_test.go\nnew file mode 100644\n"
                "--- /dev/null\n+++ b/pkg/exploit_test.go\n@@ -0,0 +1 @@\n+package pkg\n")
        self.assertEqual([(h.where, h.kind) for h in g.check_diff(diff)],
                         [("path pkg/exploit_test.go", "deny_word")])

    def test_prose_extractors(self):
        self.assertEqual(PG.prose_extractor("a.go")("x := 1 // a note"), [" a note"])
        self.assertEqual(PG.prose_extractor("a.go")('u := "https://x/y"'), [])
        self.assertEqual(PG.prose_extractor("a.go")("func TestX(t *testing.T) {"), ["TestX"])
        self.assertEqual(PG.prose_extractor("a.go")('t.Run("refuses it", func(t *testing.T) {'),
                         ["refuses it"])
        self.assertEqual(PG.prose_extractor("a.py")("def test_it():  # why"), ["test_it", " why"])
        self.assertEqual(PG.prose_extractor("run.sh")("#!/bin/sh"), [])
        self.assertEqual(PG.prose_extractor("Makefile")("x: # note"), [" note"])
        self.assertEqual(PG.prose_extractor("README.md")("any text"), ["any text"])
        self.assertEqual(PG.prose_extractor("data.json")('{"attacker": 1}'), [])


class GitRepo:
    """A real git repository in a temp directory, for the diffs the
    supervisor reads (the same options as epic.py private_submit_lines)."""

    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="pg-git-"))
        self.env = dict(os.environ, HOME=str(self.root), GIT_CONFIG_NOSYSTEM="1",
                        GIT_CONFIG_GLOBAL=str(self.root / "gitconfig"))
        (self.root / "gitconfig").write_text("")
        self.wt = self.root / "w"
        self.wt.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.write("README.md", "seed\n")
        self.base = self.commit()

    def git(self, *args, check=True):
        return subprocess.run(["git", "-C", str(self.wt)] + list(args), env=self.env,
                              capture_output=True, check=check)

    def write(self, path, content):
        f = self.wt / path
        f.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            f.write_bytes(content)
        else:
            f.write_text(content)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD^{tree}").stdout.decode().strip()

    def diff(self, a, b):
        proc = subprocess.run(["git", "-C", str(self.wt), *PG.DIFF_CONFIG, *PG.DIFF_OPTIONS,
                               a, b, "--"], env=self.env, capture_output=True, check=True)
        return proc.stdout.decode("utf-8", "replace")

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


class TestDiffHiddenText(unittest.TestCase):
    """A term of the private body ("replay window") placed where a looser
    reader of the diff would not look. Each case must be found."""

    def setUp(self):
        self.g, _ = guard()
        self.r = GitRepo()
        self.addCleanup(self.r.cleanup)

    def kinds_after(self, edit):
        edit()
        tree = self.r.commit()
        return sorted({h.kind for h in self.g.check_diff(self.r.diff(self.r.base, tree))})

    def test_an_added_line_that_looks_like_a_file_header(self):
        # "++ /dev/null" is "+++ /dev/null" in the diff: not a header
        self.assertIn("item_term", self.kinds_after(lambda: self.r.write(
            "src/a.go", "package src\n++ /dev/null\nconst ReplayWindow = 1\n")))

    def test_an_added_line_that_looks_like_a_hunk_or_diff_header(self):
        self.assertIn("item_term", self.kinds_after(lambda: self.r.write(
            "src/a.txt", "x\n+ b/x\n@@ -1 +1 @@\ndiff --git a/q b/q\nthe replay window\n")))

    def test_form_feed_vertical_tab_and_unicode_line_breaks_inside_a_line(self):
        for sep in ("\x0c", "\x0b", "\x1c", "\x85", "\u2028", "\u2029", "\r"):
            with self.subTest(sep=repr(sep)):
                r = GitRepo()
                try:
                    r.write("src/a.go", f"package src\nvar a = 1 {sep}var ReplayWindow = 2\n")
                    tree = r.commit()
                    kinds = {h.kind for h in self.g.check_diff(r.diff(r.base, tree))}
                    self.assertIn("item_term", kinds)
                finally:
                    r.cleanup()

    def test_a_file_git_calls_binary(self):
        self.assertIn("item_term", self.kinds_after(lambda: self.r.write(
            "assets/a.bin", b"\x00\x01binary\nthe replay window\n")))

    def test_gitattributes_and_config_cannot_hide_a_file(self):
        def edit():
            self.r.write(".gitattributes", "*.go diff=hide\n*.txt -diff\n")
            self.r.git("config", "diff.hide.textconv", "true")
            self.r.git("config", "diff.external", "true")
            self.r.git("config", "diff.noprefix", "true")
            self.r.git("config", "diff.mnemonicPrefix", "true")
            self.r.git("config", "core.quotePath", "true")
            self.r.write("src/a.go", "package src\nconst ReplayWindow = 1\n")
            self.r.write("docs/b.txt", "the replay window\n")
        edit()
        tree = self.r.commit()
        hits = self.g.check_diff(self.r.diff(self.r.base, tree))
        self.assertEqual(sorted({h.where.split(" line")[0] for h in hits if h.kind == "item_term"}),
                         ["docs/b.txt", "src/a.go"])

    def test_a_rename_with_no_content_change_checks_its_new_path(self):
        self.r.write("docs/notes.md", "plain text\n")
        base = self.r.commit()
        self.r.git("mv", "docs/notes.md", "docs/replay_window.md")
        tree = self.r.commit()
        kinds = {(h.where, h.kind) for h in self.g.check_diff(self.r.diff(base, tree))}
        self.assertIn(("path docs/replay_window.md", "item_term"), kinds)

    def test_an_empty_file_and_a_mode_change_check_their_paths(self):
        self.r.write("docs/plain.sh", "echo\n")
        base = self.r.commit()
        self.r.write("docs/replay-window.md", "")
        os.chmod(self.r.wt / "docs/plain.sh", 0o755)
        tree = self.r.commit()
        files = PG.parse_diff(self.r.diff(base, tree))
        self.assertEqual(sorted(f[0] for f in files), ["docs/plain.sh", "docs/replay-window.md"])
        kinds = {(h.where, h.kind) for h in self.g.check_diff(self.r.diff(base, tree))}
        self.assertIn(("path docs/replay-window.md", "item_term"), kinds)

    def test_file_names_with_special_characters(self):
        for name in ("docs/replay window.md", "docs/replay\twindow.md", 'docs/a"replay window.md',
                     "docs/replay\x01window.md", "docs/replay\nwindow.md", "docs/ünï replay window.md",
                     "docs/a b/replay window b/c.md"):
            with self.subTest(name=repr(name)):
                r = GitRepo()
                try:
                    r.write(name, "plain\n")
                    tree = r.commit()
                    files = PG.parse_diff(r.diff(r.base, tree))
                    self.assertEqual([f[0] for f in files], [name])
                    kinds = {h.kind for h in self.g.check_diff(r.diff(r.base, tree))}
                    self.assertIn("item_term", kinds)
                finally:
                    r.cleanup()

    def test_a_symlink_target_and_a_submodule_are_checked(self):
        os.symlink("docs/replay_window", self.r.wt / "link")
        sub = GitRepo()
        self.addCleanup(sub.cleanup)
        sha = sub.git("rev-parse", "HEAD").stdout.decode().strip()
        self.r.git("add", "link")
        self.r.git("update-index", "--add", "--cacheinfo", f"160000,{sha},replay_window_mod")
        self.r.git("commit", "-q", "-m", "c")
        tree = self.r.git("rev-parse", "HEAD^{tree}").stdout.decode().strip()
        files = {f[0]: f[2] for f in PG.parse_diff(self.r.diff(self.r.base, tree))}
        self.assertEqual(files["link"], [(1, "docs/replay_window")])
        self.assertEqual(files["replay_window_mod"], [(1, f"Subproject commit {sha}")])
        where = {(h.where, h.kind) for h in self.g.check_diff(self.r.diff(self.r.base, tree))}
        self.assertIn(("link line 1", "item_term"), where)
        self.assertIn(("path replay_window_mod", "item_term"), where)

    def test_no_newline_at_end_of_file(self):
        self.r.write("src/a.txt", "one\n")
        base = self.r.commit()
        self.r.write("src/a.txt", "two\nthe replay window")
        tree = self.r.commit()
        files = PG.parse_diff(self.r.diff(base, tree))
        self.assertEqual(files, [("src/a.txt", False, [(1, "two"), (2, "the replay window")])])


class TestDiffUnreadable(unittest.TestCase):
    """A diff text that does not read in full is a refusal, never "no added
    lines"."""

    def test_unreadable_texts_raise(self):
        g, _ = guard()
        head = "diff --git a/x.md b/x.md\n--- a/x.md\n+++ b/x.md\n"
        bad = [
            None,
            "the replay window\n",                                  # no header at all
            head + "@@ -0,0 +1,2 @@\n+one\n",                       # hunk ends early
            head + "@@ -0,0 +1 @@\n+one\nthe replay window\n",     # a line after the hunk
            head + "@@ -0,0 +1 @@\n+one\n+two\n",                   # one line too many
            "diff --git a/x.md b/x.md\nBinary files a/x.md and b/x.md differ\n",
            "diff --git a/x.md b/x.md\nGIT binary patch\nliteral 3\n",
            "diff --git a/x.md b/y.md\nrename from x.md\nrename to y.md\n",
            "diff --git a/x.md b/x.md\n--- a/x.md\n+++ b/other.md\n@@ -0,0 +1 @@\n+a\n",
            "diff --git a/x.md b/x.md\n--- a/x.md\n",
        ]
        for text in bad:
            with self.subTest(text=repr(text)[:60]):
                with self.assertRaises(PG.GuardUnavailable):
                    g.check_diff(text)

    def test_empty_diff_has_no_lines(self):
        self.assertEqual(PG.parse_diff(""), [])


if __name__ == "__main__":
    unittest.main()
