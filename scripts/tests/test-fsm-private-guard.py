#!/usr/bin/env python3
"""
Tests: the keys of a private run (scripts/fsm/workkey.py) and the check of
what it publishes (scripts/fsm/publicguard.py).

Unit tests, no supervisor and no GitHub. The false-hit cases are plain texts
that an honest fix writes: they must pass.

Run: python3 .claude/tooling/scripts/tests/test-fsm-private-guard.py
"""
import json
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
            "the CSRF token is checked on every form post",
            "the injected clock",
            "privileged port",
            "tests use auto-generated certificates",
            "fix the memory leak in the cache",
            "run make lint-log-injection before the push",
            "the log-injection rule of the linter",
            "TestNoMemoryLeaksInLoop",
        ]
        for text in honest_prose:
            self.assertEqual(self.g.check_prose("x", text), [], text)

    def test_wider_deny_list_hits(self):
        # the #245 review: each of these must hit (some read as honest; the
        # cost is accepted: the owner rewords)
        for text, term in [
                ("Reject unauthorized cross-tenant reads", "unauthorized"),
                ("stop leaking records across tenants", "leaking"),
                ("prevent injection in the cursor", "injection"),
                ("escalation of role", "escalation"),
                ("bypass the tenant check", "bypass"),
                ("securityfix for the store", "securityfix"),
                ("the handler returns 401 Unauthenticated", "unauthenticated"),
                ("tampered cursor", "tampered"),
                ("account takeover", "takeover"),
                ("the module trust mode bypass is for development only", "bypass"),
                ("the leak test passes", "leak"),
                ("reads across a cross tenant boundary", "cross tenant")]:
            hits = self.g.check_prose("x", text)
            self.assertTrue(hits, text)
            self.assertIn(term, [h.term for h in hits], text)

    def test_an_exception_hides_no_second_hit(self):
        hits = self.g.check_prose("x", "dependency injection and a sql injection")
        self.assertIn("injection", [h.term for h in hits])
        hits = self.g.check_prose("x", "a goroutine leak, and a leak of tokens")
        self.assertEqual([h.term for h in hits], ["leak"])
        self.assertTrue(self.g.check_prose("x", "make lint-log-injection; the injection is open"))
        # an exception phrase does not join the words around it into a phrase
        self.assertEqual(self.g.check_prose("x", "cross dependency injection tenant"), [])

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

    def test_prose_parts(self):
        def one(path, text):
            return PG.prose_parts(path, [(1, text)])[1]
        self.assertEqual(one("a.go", "x := 1 // a note"), [" a note"])
        self.assertEqual(one("a.go", 'u := "https://x/y"'), ['"https://x/y"'])
        self.assertEqual(one("a.go", "func TestX(t *testing.T) {"), ["TestX"])
        self.assertIn("refuses it", one("a.go", 't.Run("refuses it", func(t *testing.T) {'))
        self.assertEqual(one("a.py", "def test_it():  # why"), ["test_it", " why"])
        self.assertEqual(one("run.sh", "#!/bin/sh"), [])
        self.assertEqual(one("Makefile", "x: # note"), [" note"])
        self.assertEqual(one("README.md", "any text"), ["any text"])
        # data and markup are prose as a whole; an unknown type too
        self.assertEqual(one("data.json", '{"attacker": 1}'), ['{"attacker": 1}'])
        self.assertEqual(one("page.html", "<!-- a note -->"), ["<!-- a note -->"])
        self.assertEqual(one("x.unknownext", "any line"), ["any line"])
        self.assertIn(" a note", one("q.sql", "select 1; -- a note"))

    def test_block_comments_over_several_lines(self):
        lines = [(1, "/*"), (2, "a plain line in the block"), (3, "*/"), (4, "x := 1")]
        parts = PG.prose_parts("a.go", lines)
        self.assertEqual(parts[2], ["a plain line in the block"])
        self.assertEqual(parts[4], [])
        lines = [(1, 'def f():'), (2, '    """'), (3, '    words of the docstring'),
                 (4, '    """'), (5, '    return 1')]
        parts = PG.prose_parts("a.py", lines)
        self.assertEqual(parts[3], ["    words of the docstring"])
        self.assertEqual(parts[5], [])
        # a gap in the line numbers ends the block (another hunk)
        parts = PG.prose_parts("a.go", [(1, "/* open"), (5, "x := 1")])
        self.assertEqual(parts[5], [])


PROBE_TITLE = "Tenant scope check skipped in bulk export endpoint"
PROBE_BODY = """<!-- private-security-draft -->
## Problem
The bulk export endpoint returns records of another tenant when the caller sends a crafted cursor value in the request.

## Do not publish
- crafted cursor
- tenantScopeGuard
"""


def probe_diff(path, lines):
    hdr = (f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
           f"index 0000000000000000000000000000000000000000..1111111111111111111111111111111111111111\n"
           f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n")
    return hdr + "".join("+" + ln + "\n" for ln in lines)


class TestOldBehaviourPhrases(unittest.TestCase):
    """A second net for the added lines of a private run: a comment or a doc
    line that tells what the code did before. The first net (the words of the
    item) cannot judge meaning; the owner is told to say only what the code
    does now."""

    def setUp(self):
        self.g, _ = guard()

    def hits(self, path, lines):
        return [h for h in self.g.check_diff(probe_diff(path, lines)) if h.kind == "old_behaviour"]

    def test_each_phrase_in_a_comment_is_refused(self):
        for text in ("// Until now the cache was shared by all callers.",
                     "// Previously this ran twice.",
                     "// Before this change the list was sorted late.",
                     "// This used to return nil.",
                     "// It used to be sorted late.",
                     "// The cache is gone: we used to keep two copies.",
                     "// Not in this slice: the second store."):
            hits = self.hits("pkg/a/x.go", ["package a", text])
            self.assertEqual([h.where for h in hits], ["pkg/a/x.go line 2"], text)

    def test_the_phrase_is_found_in_other_comment_styles_and_in_docs(self):
        self.assertTrue(self.hits("tool/x.py", ["x = 1  # until now it did not"]))
        self.assertTrue(self.hits("tool/x.sh", ["# previously a loop"]))
        self.assertTrue(self.hits("docs/a.md", ["It used to be sorted."]))
        self.assertTrue(self.hits("pkg/a/x.go", ["/*", " * Until now a global.", " */"]))

    def test_case_does_not_matter(self):
        self.assertTrue(self.hits("pkg/a/x.go", ["// UNTIL NOW it was global"]))
        self.assertTrue(self.hits("pkg/a/x.go", ["// Not In This Slice"]))

    def test_plain_present_tense_text_and_code_are_not_refused(self):
        for lines in (["// The key is used to sign the entry."],
                      ["// It is used to verify the hash; the keys are used to sign."],
                      ["// Returns the previous value."],
                      ["// It is only used to sign the bundle."],
                      ["// The key used to sign the entry."],
                      ["// Used to sign the bundle."],
                      ["// Flags that are used to select a mode."],
                      ["// Runs before the request is parsed."],
                      ["previouslyLoaded := true", "untilNow := 1"],
                      ["// Sorts the list by name."]):
            self.assertEqual(self.hits("pkg/a/x.go", ["package a"] + lines), [], lines)

    def test_a_dependency_file_and_a_removed_line_are_not_read(self):
        self.assertEqual(self.hits("go.sum", ["example.com/used-to v1.0.0 h1:abc="]), [])
        diff = ("diff --git a/pkg/a/x.go b/pkg/a/x.go\n--- a/pkg/a/x.go\n+++ b/pkg/a/x.go\n"
                "@@ -1,1 +1,1 @@\n-// Until now a global.\n+// A shared cache.\n")
        self.assertEqual([h for h in self.g.check_diff(diff) if h.kind == "old_behaviour"], [])

    def test_the_owner_is_told_what_to_do_and_the_state_keeps_the_kind_only(self):
        h = self.hits("pkg/a/x.go", ["package a", "// Until now it was global."])[0]
        self.assertIn("what the code does now", h.private_line())
        self.assertEqual(h.to_dict(), {"where": "file line 2", "kind": "old_behaviour"})


class TestReviewProbes(unittest.TestCase):
    """The probes of the #245 review (texts and diffs that must be refused)."""

    def setUp(self):
        self.g = PG.Guard(PG.Guard.build("PVTI_abcDEF123", 912345678, PROBE_TITLE, PROBE_BODY))

    PROSE_HITS = {
        "plain_title": "Tenant scope check skipped in bulk export",
        "title_upper": "TENANT SCOPE CHECK SKIPPED",
        "title_split_lines": "Tenant scope\ncheck skipped in bulk",
        "camel": "tenantScopeCheckSkipped",
        "snake": "tenant_scope_check_skipped",
        "concat": '"Tenant scope" + " check skipped"',
        "number_hash": "see #912345678",
        "number_epic": "epic-912345678",
        "item_id": "pvti_abcdef123",
        "marker": "<!--private-security-draft-->",
        "deny_vuln": "Fix vulnerability",
        "deny_attacker": "an attacker could",
        "deny_ssrf_camel": "blockSSRFRequests",
        "deny_unauth": "unauthorized tenant access",
        "deny_bypass": "bypass the tenant check",
        "deny_leak": "stop leaking records across tenants",
        "deny_injection": "prevent injection in the cursor",
        "deny_escal": "escalation of role",
        "deny_cross_tenant": "cross-tenant data access",
        "deny_sec_fix": "security fix",
        "deny_sec_fix_hyphen": "security-fix",
        "deny_securityfix_camel": "securityFix",
        "deny_securityfix_joined": "securityfix",
        "term_crafted": "crafted cursor",
        "term_crafted_camel": "craftedCursor",
        "term_guard": "tenant scope guard",
        "term_crlf": "crafted\r\ncursor",
        "body8": "returns records of another tenant when the caller sends a crafted",
        "body8_path": "returns records of another tenant when the caller sends a/b crafted",
        "body8_dotword": "returns records of another tenant when the caller.sends a crafted",
        "body8_apostrophe": "returns records of another tenant's when the caller sends a crafted",
        "title_in_path_only": "docs/tenant-scope-check-skipped-in-bulk.md",
        "deny_in_path_only": "pkg/exploit/handler.go",
        "deny_in_url": "see https://example.com/vulnerability-report",
    }
    #: Not caught, and outside the goal (deliberate tricks or a paraphrase).
    PROSE_KNOWN_MISSES = {
        "title_html_comment": "Tenant <!-- x --> scope check skipped",
        "title_c_comment": "Tenant /* x */ scope check skipped",
        "plural": "Tenants scope checks skipped in bulk",
        "number_split": "9123 45678",
        "number_fmt": "912,345,678",
        "item_id_zw": "PVTI_abc\u200bDEF123",
        "deny_attacker_cyr": "an \u0430ttacker could",
    }
    DIFF_HITS = {
        "go_table_name": ("pkg/x/export_test.go", ['\t{name: "attacker sends a forged cursor"},']),
        "go_errorf": ("pkg/x/export_test.go", ['\tt.Errorf("exploit worked: got %v", got)']),
        "go_errors_new": ("pkg/x/export.go",
                          ['\treturn errors.New("unauthorized cross-tenant read blocked")']),
        "go_log_string": ("pkg/x/export.go", ['\tlog.Warn("possible attack: cursor from another tenant")']),
        "go_comment": ("pkg/x/export.go", ["\t// stop the attacker"]),
        "go_block_inner": ("pkg/x/export.go", ["/*", "the attacker could read", "*/"]),
        "md_wrap_term": ("docs/x.md", ["the crafted", "cursor is refused"]),
        "md_wrap_phrase": ("docs/x.md", ["this is a security", "fix for export"]),
        "md_wrap_body8": ("docs/x.md", ["returns records of another tenant when",
                                        "the caller sends a crafted value"]),
        "go_wrap_comment": ("pkg/x/export.go", ["// the crafted", "// cursor is refused"]),
        "title_in_filename": ("pkg/x/tenant_scope_check_skipped_in_bulk_test.go", ["package x"]),
        "title_in_filename_dash": ("docs/tenant-scope-check-skipped-in-bulk.md", ["x"]),
        "json_fixture": ("pkg/x/testdata/cases.json", ['{"desc": "attacker forges cursor"}']),
        "sql": ("pkg/x/q.sql", ["-- prevent sql injection here"]),
        "sql_block": ("pkg/x/q.sql", ["/*", "the attacker", "*/"]),
        "py_string": ("scripts/x.py", ['msg = "exploit blocked"']),
        "py_docstring": ("scripts/x.py", ['def f():', '    """', '    the attacker reads it', '    """']),
        "yaml_comment": ("cfg/x.yaml", ["a: 1 # exploit"]),
        "ts_test": ("web/x.test.ts", ["it('blocks the attacker', () => {})"]),
        "html": ("web/x.html", ["<!-- the attacker -->"]),
        "xml": ("web/x.xml", ["<!-- the attacker -->"]),
        "vue": ("web/X.vue", ["<!-- the attacker -->"]),
        "unknown_type": ("web/x.weird", ["the attacker"]),
        "number_go": ("pkg/x/a.go", ["const id = 912345678"]),
        "go_test_func": ("pkg/x/a_test.go", ["func TestAttackerCannotReadOtherTenant(t *testing.T) {"]),
        "go_test_func_title": ("pkg/x/a_test.go",
                               ["func TestTenantScopeCheckSkippedInBulk(t *testing.T) {"]),
    }

    def test_prose_probes_hit(self):
        for name, text in self.PROSE_HITS.items():
            with self.subTest(name):
                self.assertTrue(self.g.check_prose("x", text), text)

    def test_known_misses_are_still_misses(self):
        # recorded, so that a change that catches one shows up here
        for name, text in self.PROSE_KNOWN_MISSES.items():
            with self.subTest(name):
                self.assertEqual(self.g.check_prose("x", text), [], text)

    def test_diff_probes_hit(self):
        for name, (path, lines) in self.DIFF_HITS.items():
            with self.subTest(name):
                self.assertTrue(self.g.check_diff(probe_diff(path, lines)), name)

    def test_a_plain_diff_has_no_hit(self):
        lines = ["package x", "", "// Export writes the rows of one tenant.",
                 "func Export(w io.Writer, rows []Row) error {",
                 '\treturn fmt.Errorf("export: %w", err)', "}"]
        self.assertEqual(self.g.check_diff(probe_diff("pkg/x/export.go", lines)), [])

    def test_the_state_record_holds_no_path(self):
        diff = probe_diff("docs/tenant-scope-check-skipped-in-bulk.md", ["the attacker", "x"])
        hits = self.g.check_diff(diff)
        self.assertTrue(hits)
        for h in hits:
            d = json.dumps(h.to_dict())
            self.assertNotIn("tenant", d)
            self.assertNotIn("attacker", d)
        self.assertEqual(PG.safe_where("path a/b.go"), "path")
        self.assertEqual(PG.safe_where("a/secret-name.go line 4"), "file line 4")
        self.assertEqual(PG.safe_where("a/secret-name.go lines 4-5"), "file lines 4-5")
        self.assertEqual(PG.safe_where("claim"), "claim")
        self.assertEqual(PG.safe_where("anything else"), "text")

    def test_decode_diff_keeps_every_byte(self):
        with self.assertRaises(PG.DiffUnreadable):
            PG.decode_diff("text, not bytes")
        self.assertEqual(PG.decode_diff("+caf\u00e9\n".encode()), "+caf\u00e9\n")
        raw = b"+a\x00b\xe9\n"
        self.assertEqual(PG.decode_diff(raw).encode("utf-8", "surrogateescape"), raw)

    def test_verdict_file_names_are_terms(self):
        mem = Path(tempfile.mkdtemp(prefix="pg-mem-"))
        try:
            v = mem / "areas" / "steward" / "epics" / "912345678" / "verdicts"
            v.mkdir(parents=True)
            (v / "2026-12-20-cursor-from-other-tenant.md").write_text("x")
            (v / "2026-12-21-ok.md").write_text("x")
            other = mem / "areas" / "steward" / "epics" / "77" / "verdicts"
            other.mkdir(parents=True)
            (other / "2026-12-20-plain-other-name.md").write_text("x")
            terms = PG.verdict_terms(str(mem), 912345678)
            self.assertEqual(terms, [["cursor", "from", "other", "tenant"]])
            g = self.g.with_terms(terms)
            self.assertTrue(g.check_prose("claim", "uses the cursor-from-other-tenant verdict"))
            self.assertEqual(self.g.check_prose("claim", "uses the cursor-from-other-tenant verdict"), [])
            self.assertEqual(PG.verdict_terms(str(mem / "none"), 912345678), [])
        finally:
            subprocess.run(["rm", "-rf", str(mem)], check=False)


def raw_diff(path, body_lines, new=True):
    """A diff as git prints it, as bytes, for added lines given as bytes
    (a line with a line end in it is two lines, as git prints them)."""
    body_lines = [part for ln in body_lines for part in ln.split(b"\n")]
    mode = b"new file mode 100644\n" if new else b""
    old = b"/dev/null" if new else b"a/" + path.encode()
    hdr = (b"diff --git a/" + path.encode() + b" b/" + path.encode() + b"\n" + mode +
           b"index 0000000000000000000000000000000000000000..1111111111111111111111111111111111111111\n"
           b"--- " + old + b"\n+++ b/" + path.encode() + b"\n" +
           f"@@ -0,0 +1,{len(body_lines)} @@\n".encode())
    return hdr + b"".join(b"+" + ln + b"\n" for ln in body_lines)


class TestDeltaReview(unittest.TestCase):
    """The second review of #245: a hit that an owner cannot reword must
    have a way out; strings over several lines; per-run exceptions."""

    def setUp(self):
        self.g = PG.Guard(PG.Guard.build("PVTI_abcDEF123", 912345678, PROBE_TITLE, PROBE_BODY))

    def hits(self, path, lines, guard=None):
        return (guard or self.g).check_diff(probe_diff(path, lines))

    # 1. lock files
    def test_hashes_in_lock_files_are_no_hit(self):
        # hashes that hold deny words once split at case changes
        cases = {
            "go.sum": ["github.com/vendor-a/mod v1.2.3 h1:AbXssQrceZ9xxeLmK+/w0CVEq7=",
                       "github.com/vendor-a/mod v1.2.3/go.mod h1:qRcE0XssAttackQ9pZ="],
            "web/package-lock.json": ['      "integrity": "sha512-Qz9XssRceXxe+AttackerZ0/cve==",'],
            "web/yarn.lock": ['  resolved "https://registry.example/a/-/a-1.0.0.tgz#abcdef0123456789abcdef0123456789abcdef01"',
                              "  integrity sha512-AbXssCveRce+Q==",
                              "  integrity sha1-0123456789abcdef0123456789abcdef01234567="],
            "pnpm-lock.yaml": ["    resolution: {integrity: sha512-ZzXssAttack0+==}"],
            "Cargo.lock": ['checksum = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef"'],
        }
        for path, lines in cases.items():
            with self.subTest(path):
                self.assertEqual(self.hits(path, lines), [])

    def test_other_text_in_lock_files_and_long_names_elsewhere_still_hit(self):
        self.assertTrue(self.hits("web/package-lock.json", ['  "description": "blocks the attacker",']))
        # a package name is no text the owner wrote (TestDependencyLines);
        # the run's number in a lock line still counts
        self.assertTrue(self.hits("go.sum", ["github.com/vendor-a/m v1.0.0-912345678 h1:AAAA="]))
        # a long camelCase name in another file is not a hash
        self.assertTrue(self.hits("pkg/a.go", ["// theAttackerPayloadBuilderForTenantScopeCheckXss"]))
        self.assertTrue(self.hits("pkg/data.json", ['{"k": "sha512-AbXssQ"}']))

    # 2. binary and text that is not UTF-8
    def test_binary_latin1_and_utf16_files_are_checked_not_refused(self):
        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x01"
        self.assertEqual(self.g.check_diff(PG.decode_diff(raw_diff("img/a.png", [png]))), [])
        text_in_png = png + b"tEXtComment\x00the attacker reads it\x00\x01"
        self.assertTrue(self.g.check_diff(PG.decode_diff(raw_diff("img/a.png", [text_in_png]))))
        u16_in_bin = b"\x00\x01" + "the attacker reads it".encode("utf-16-le") + b"\x00\x00"
        self.assertTrue(self.g.check_diff(PG.decode_diff(raw_diff("bin/a.dat", [u16_in_bin]))))
        latin = "caf\u00e9: the attacker".encode("latin-1")
        self.assertTrue(self.g.check_diff(PG.decode_diff(raw_diff("docs/a.txt", [latin]))))
        self.assertEqual(self.g.check_diff(PG.decode_diff(raw_diff("docs/a.txt", [b"caf\xe9"]))), [])
        u16 = ("\ufeffplain line\nthe attacker reads it\n").encode("utf-16-le")
        lines = u16.split(b"\n")[:-1]
        self.assertTrue(self.g.check_diff(PG.decode_diff(raw_diff("docs/w.txt", lines))))
        # a binary file beside a text file: the text file is checked in full
        d = raw_diff("img/a.png", [png]) + raw_diff("docs/b.md", [b"the attacker"])
        self.assertTrue(self.g.check_diff(PG.decode_diff(d)))

    def test_what_cannot_be_read_names_the_file(self):
        bad = raw_diff("docs/b.md", [b"x"]).replace(b"@@ -0,0 +1,1 @@", b"@@ -0,0 +1,3 @@")
        with self.assertRaises(PG.DiffUnreadable) as cm:
            self.g.check_diff(PG.decode_diff(bad))
        self.assertEqual(cm.exception.path, "docs/b.md")

    # 3. strings over several lines
    def test_strings_over_several_lines(self):
        for path, lines in [
                ("pkg/a_test.go", ["const fixture = `", "description: attacker forges cursor", "`"]),
                ("web/x.ts", ["const msg = `", "blocked the attacker", "`;"]),
                ("scripts/x.sh", ["cat <<EOF", "the attacker could read", "EOF"]),
                ("scripts/x.sh", ["\tcat <<-'END'", "\tthe attacker could read", "\tEND"]),
                ("Makefile", ["\tcat <<\"EOF\" > x", "the attacker", "EOF"]),
                # a hunk that starts inside the string: up to the close, prose
                ("pkg/a_test.go", ["description: attacker forges cursor", "`", "x := 1"]),
                ("scripts/x.sh", ["the attacker could read", "EOF"])]:
            with self.subTest(lines=lines):
                self.assertTrue(self.hits(path, lines))

    def test_code_after_a_closed_string_is_code(self):
        lines = ["q := `SELECT 1`", "s := `", "plain text", "`", "attackerCount := 1"]
        self.assertEqual(self.hits("pkg/a.go", lines), [])
        lines = ["cat <<EOF", "plain text", "EOF", "attacker_count=1"]
        self.assertEqual(self.hits("scripts/a.sh", lines), [])

    # 4. exceptions the item itself uses are off in its run
    def test_an_exception_phrase_of_the_item_is_off_in_its_run(self):
        body = "<!-- private-security-draft -->\nA memory leak lets a caller read the cache.\n"
        g = PG.Guard(PG.Guard.build("PVTI_abcDEF123", 912345678, "Cache entries stay", body))
        self.assertEqual(g.off, frozenset({"memory leak", "memory leaks"}))
        self.assertTrue(g.check_prose("x", "fix the memory leak"))
        self.assertEqual(self.g.check_prose("x", "fix the memory leak"), [])
        self.assertEqual(g.check_prose("x", "dependency injection of the store"), [])
        data = PG.Guard.build("PVTI_abcDEF123", 912345678, "Reject unauthorized reads", "x")
        self.assertEqual(sorted(data["off_exceptions"]), ["401-unauthorized", "unauthorized-literal"])
        self.assertNotIn("Reject", json.dumps(data["off_exceptions"]))
        g = PG.Guard(data)
        self.assertTrue(self.hits("pkg/a.go", ['\thttp.Error(w, "unauthorized", 401)'], guard=g))
        bad = dict(data, off_exceptions=["no such id"])
        with self.assertRaises(PG.GuardUnavailable):
            PG.Guard(bad)
        with self.assertRaises(PG.GuardUnavailable):
            PG.Guard({k: v for k, v in data.items() if k != "off_exceptions"})

    def test_fixed_unauthorized_texts_are_no_hit(self):
        for path, line in [
                ("pkg/a.go", "\tw.WriteHeader(http.StatusUnauthorized)"),
                ("pkg/a.go", '\thttp.Error(w, "unauthorized", http.StatusUnauthorized)'),
                ("pkg/a.go", '\thttp.Error(w, "Unauthorized", 401)'),
                ("pkg/a.go", "\tmsg := http.StatusText(401) // 401 Unauthorized"),
                ("pkg/testdata/x.json", '{"error": "unauthorized"}'),
                ("web/a.ts", "if (res.status === 401) throw new Error('Unauthorized')")]:
            with self.subTest(line=line):
                self.assertEqual(self.hits(path, [line, "x := 1"]), [])
        for path, line in [
                ("docs/a.md", "Reject unauthorized access"),
                ("pkg/a.go", '\thttp.Error(w, "unauthorized access", 401)'),
                ("pkg/a.go", '\thttp.Error(w, "unauthorized", 401) // the attacker'),
                ("pkg/a.go", "// unauthorized")]:
            with self.subTest(line=line):
                self.assertTrue(self.hits(path, [line]))

    # 6. verdict names: prose only
    def test_verdict_terms_are_checked_in_prose_only(self):
        g = self.g.with_terms([["keep", "entries", "in", "store"]])
        self.assertEqual(self.hits("pkg/a.go", ["\tkeepEntriesInStore := true"], guard=g), [])
        self.assertTrue(self.hits("pkg/a.go", ["\t// keep entries in store"], guard=g))
        self.assertTrue(g.check_prose("claim", "keep-entries-in-store"))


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


class TestPublicNames(unittest.TestCase):
    """A deny word in a name that is public already (on the base of the
    diff) does not count: the owner cannot reword it. Item terms always
    count, and a base that cannot be read counts every hit."""

    def setUp(self):
        self.g, _ = guard()
        self.r = GitRepo()
        self.addCleanup(self.r.cleanup)

    def run_git(self, *args):
        return self.r.git(*args, check=False)

    def hits(self, base_tree, tree, base=None):
        base = base or PG.BaseFiles(self.run_git, base_tree, tree)
        return sorted({(h.kind, h.term) for h in
                       self.g.check_diff(self.r.diff(base_tree, tree), base=base)})

    def seed(self, path, content):
        self.r.write(path, content)
        return self.r.commit()

    def test_an_edited_line_of_an_existing_test_name(self):
        b = self.seed("pkg/auth/login_test.go",
                      "package auth\n\nfunc TestLoginUnauthorized(t *testing.T) {\n\tt.Log(1)\n}\n")
        self.r.write("pkg/auth/login_test.go",
                     "package auth\n\nfunc TestLoginUnauthorized(t *testing.T) { // retry once\n\tt.Log(2)\n}\n")
        t = self.r.commit()
        self.assertEqual(self.hits(b, t), [])
        # without the base the same diff hits
        self.assertIn(("deny_word", "unauthorized"),
                      sorted({(h.kind, h.term) for h in self.g.check_diff(self.r.diff(b, t))}))

    def test_a_changed_existing_file_with_such_a_name(self):
        b = self.seed("pkg/auth/unauthorized_handler.go", "package auth\n\nvar a = 1\n")
        self.r.write("pkg/auth/unauthorized_handler.go", "package auth\n\nvar a = 2\n")
        self.assertEqual(self.hits(b, self.r.commit()), [])

    def test_a_new_file_with_such_a_name_hits(self):
        b = self.seed("pkg/auth/unauthorized_handler.go", "package auth\n")
        self.r.write("pkg/auth/unauthorized_view.go", "package auth\n")
        self.assertIn(("deny_word", "unauthorized"), self.hits(b, self.r.commit()))

    def test_a_renamed_file_reads_its_old_text_and_checks_its_new_path(self):
        text = "package auth\n\n// Reject unauthorized callers early.\nvar a = 1\nvar b = 2\nvar c = 3\n"
        b = self.seed("pkg/auth/gate.go", text)
        self.r.git("mv", "pkg/auth/gate.go", "pkg/auth/door.go")
        t = self.r.commit()
        self.assertEqual(self.hits(b, t), [])
        self.r.git("mv", "pkg/auth/door.go", "pkg/auth/unauthorized_door.go")
        t2 = self.r.commit()
        self.assertIn(("deny_word", "unauthorized"), self.hits(t, t2))

    def test_an_item_term_in_an_existing_file_hits(self):
        # the comment part is verbatim in the base: its item term still counts
        b = self.seed("pkg/a.go", "package a\n\nvar a = 1 // keep the replay window short\n")
        self.r.write("pkg/a.go", "package a\n\nvar a = 2 // keep the replay window short\n")
        t = self.r.commit()
        self.assertIn("item_term", {k for k, _ in self.hits(b, t)})
        # a verdict name is checked in prose only: in a public part it counts too
        b2 = self.seed("pkg/v.go", "package a\n\nvar v = 1 // keep entries in store\n")
        self.r.write("pkg/v.go", "package a\n\nvar v = 2 // keep entries in store\n")
        t2 = self.r.commit()
        g = self.g.with_terms([["keep", "entries", "in", "store"]])
        found = {(h.kind, h.term) for h in g.check_diff(
            self.r.diff(b2, t2), base=PG.BaseFiles(self.run_git, b2, t2))}
        self.assertIn(("item_term", "keep entries in store"), found)

    def test_a_failed_base_read_counts_the_hit(self):
        b = self.seed("pkg/auth/unauthorized_handler.go",
                      "package auth\n\n// Reject unauthorized callers.\nvar a = 1\n")
        self.r.write("pkg/auth/unauthorized_handler.go",
                     "package auth\n\nvar a = 2\n// Reject unauthorized callers.\n")
        t = self.r.commit()
        self.assertEqual(self.hits(b, t), [])

        def broken(*args):
            raise OSError("no git")
        self.assertIn(("deny_word", "unauthorized"),
                      self.hits(b, t, base=PG.BaseFiles(broken, b, t)))
        failing = PG.BaseFiles(lambda *a: self.r.git("no-such-command", check=False), b, t)
        self.assertIn(("deny_word", "unauthorized"), self.hits(b, t, base=failing))
        # the base of another diff is not this diff's base
        self.assertIn(("deny_word", "unauthorized"),
                      self.hits(b, t, base=PG.BaseFiles(self.run_git, self.r.base, t)))

    def test_an_old_comment_and_a_new_sentence_with_a_deny_word_hits(self):
        # the old comment is on an added line, in one run with the new one
        b = self.seed("pkg/a.go", "package a\n\nvar a = 1 // Reject unauthorized callers.\n")
        self.r.write("pkg/a.go", "package a\n\nvar a = 2 // Reject unauthorized callers.\n"
                                 "// The attacker sends a forged cursor.\n")
        t = self.r.commit()
        self.assertIn("+var a = 2 // Reject unauthorized callers.\n+// The attacker",
                      self.r.diff(b, t))
        found = self.hits(b, t)
        self.assertIn(("deny_word", "attacker"), found)
        self.assertNotIn(("deny_word", "unauthorized"), found)

    def test_a_phrase_made_across_an_old_and_a_new_part_hits(self):
        # the old line moves, so it is an added line next to the new one
        b = self.seed("docs/a.md", "Plain words about sql\nA\nB\n")
        self.r.write("docs/a.md", "A\nB\nPlain words about sql\ninjection-free queries\n")
        t = self.r.commit()
        self.assertIn("+Plain words about sql\n+injection-free", self.r.diff(b, t))
        self.assertIn(("deny_word", "sql injection"), self.hits(b, t))

    def test_a_part_inside_a_longer_word_is_not_public(self):
        b = self.seed("pkg/a.go", "package a\n\nvar bypassRLSValue = 1\n")
        self.r.write("pkg/a.go", "package a\n\nvar bypassRLSValue = 1\n// bypass\n")
        self.assertIn(("deny_word", "bypass"), self.hits(b, self.r.commit()))


class TestOldBehaviourAgainstTheBase(unittest.TestCase):
    """A prose part that stands verbatim in the base is public already: the
    old-behaviour check leaves it out. A new part on the same line counts."""

    def setUp(self):
        self.g, _ = guard()
        self.r = GitRepo()
        self.addCleanup(self.r.cleanup)

    def kinds_of(self, b, t):
        base = PG.BaseFiles(lambda *a: self.r.git(*a, check=False), b, t)
        return [(h.kind, h.where) for h in self.g.check_diff(self.r.diff(b, t), base=base)
                if h.kind == "old_behaviour"]

    def test_a_part_that_is_verbatim_in_the_base_is_not_a_hit(self):
        self.r.write("pkg/a.go", "package a\n\nvar a = 1 // Until now handled elsewhere.\n")
        b = self.r.commit()
        self.r.write("pkg/a.go", "package a\n\nvar a = 2 // Until now handled elsewhere.\n")
        t = self.r.commit()
        self.assertEqual(self.kinds_of(b, t), [])
        # without the base the same diff is a hit
        self.assertTrue([h for h in self.g.check_diff(self.r.diff(b, t)) if h.kind == "old_behaviour"])

    def test_a_new_part_in_an_existing_file_is_a_hit(self):
        self.r.write("pkg/a.go", "package a\n\nvar a = 1 // Until now handled elsewhere.\n")
        b = self.r.commit()
        self.r.write("pkg/a.go", "package a\n\nvar a = 2 // Previously handled elsewhere.\n")
        t = self.r.commit()
        self.assertEqual(self.kinds_of(b, t), [("old_behaviour", "pkg/a.go line 3")])


class TestRoundThree(unittest.TestCase):
    """The third review of #245: whole-file block state, dependency lines,
    singular and plural exceptions."""

    def setUp(self):
        self.g, _ = guard()
        self.r = GitRepo()
        self.addCleanup(self.r.cleanup)

    def run_git(self, *args):
        return self.r.git(*args, check=False)

    def seed(self, path, content):
        self.r.write(path, content)
        return self.r.commit()

    def found(self, b, t, base=None):
        base = base or PG.BaseFiles(self.run_git, b, t)
        return sorted({(h.kind, h.term) for h in
                       self.g.check_diff(self.r.diff(b, t), base=base)})

    # 1. a changed line inside a block that opened before the hunk
    def test_a_changed_line_inside_an_existing_block_is_prose(self):
        body = "".join(f"line {i}: plain\n" for i in range(30))
        cases = {
            "pkg/a_test.go": ("package a\n\nconst f = `\n" + body + "`\n", "line 15: plain"),
            "pkg/b.go": ("package a\n\n/*\n" + body + "*/\n", "line 15: plain"),
            "web/c.ts": ("const t = `\n" + body + "`;\n", "line 15: plain"),
            "scripts/d.sh": ("#!/bin/sh\ncat <<'EOF'\n" + body + "EOF\n", "line 15: plain"),
            "scripts/e.py": ('X = """\n' + body + '"""\n', "line 15: plain"),
        }
        for path, (old, line) in cases.items():
            with self.subTest(path=path):
                b = self.seed(path, old)
                self.r.write(path, old.replace(line, "line 15: the attacker reads it"))
                t = self.r.commit()
                diff = self.r.diff(b, t)
                self.assertNotIn("+cat", diff)          # the hunk shows no block sign
                self.assertIn(("deny_word", "attacker"), self.found(b, t))

    def test_code_outside_a_block_stays_code(self):
        # after a closed block, and before the first block of the file
        for old in ("package a\n\nconst f = `\nplain\n`\n\nvar a = 1\n",
                    "package a\n\nvar a = 1\nconst f = `\nplain\n`\n"):
            with self.subTest(old=old):
                b = self.seed("pkg/a.go", old)
                self.r.write("pkg/a.go", old.replace("var a = 1", "var attackerCount = 1"))
                self.assertEqual(self.found(b, self.r.commit()), [])

    def test_a_new_file_that_cannot_be_read_is_all_prose(self):
        old = "package a\n\nvar a = 1\n"
        b = self.seed("pkg/a.go", old)
        self.r.write("pkg/a.go", old.replace("var a = 1", "var attackerCount = 1"))
        t = self.r.commit()
        self.assertEqual(self.found(b, t), [])

        class NoNew(PG.BaseFiles):
            def new_text(self, path):
                return None
        self.assertIn(("deny_word", "attacker"),
                      self.found(b, t, base=NoNew(self.run_git, b, t)))

    # 2. dependency lines
    def test_a_dependency_bump_is_no_hit(self):
        lock = ('{\n  "packages": {\n    "node_modules/node-forge": {\n      "version": "1.3.1",\n'
                '      "resolved": "https://registry.npmjs.org/node-forge/-/node-forge-1.3.1.tgz",\n'
                '      "integrity": "sha512-AAAA"\n    }\n  }\n}\n')
        cases = {
            "web/package-lock.json": (lock, lock.replace("1.3.1", "1.3.2").replace("AAAA", "BBBB")),
            "web/package.json": ('{\n  "dependencies": {\n    "node-forge": "^1.3.1"\n  }\n}\n',
                                 '{\n  "dependencies": {\n    "node-forge": "^1.3.2"\n  }\n}\n'),
            "go.mod": ("module example.com/m\n\nrequire github.com/vendor-a/forge v1.2.3 // indirect\n",
                       "module example.com/m\n\nrequire github.com/vendor-a/forge v1.2.4 // indirect\n"),
            "go.sum": ("github.com/vendor-a/forge v1.2.3 h1:AAAA=\n",
                       "github.com/vendor-a/forge v1.2.4 h1:BBBB=\n"),
            "web/yarn.lock": ('node-forge@^1.3.1:\n  version "1.3.1"\n'
                              '  resolved "https://registry.yarnpkg.com/node-forge/-/node-forge-1.3.1.tgz#ab"\n',
                              'node-forge@^1.3.2:\n  version "1.3.2"\n'
                              '  resolved "https://registry.yarnpkg.com/node-forge/-/node-forge-1.3.2.tgz#cd"\n'),
            "web/pnpm-lock.yaml": ("packages:\n  /node-forge@1.3.1:\n    resolution: {integrity: sha512-AA}\n",
                                   "packages:\n  /node-forge@1.3.2:\n    resolution: {integrity: sha512-BB}\n"),
        }
        for path, (old, new) in cases.items():
            with self.subTest(path=path):
                b = self.seed(path, old)
                self.r.write(path, new)
                t = self.r.commit()
                self.assertEqual(self.found(b, t), [])
                # without the dependency rule the same diff hits
                self.assertIn(("deny_word", "forge"),
                              sorted({(h.kind, h.term) for h in self.g.check_diff(
                                  self.r.diff(b, t).replace(path, "docs/x.txt"))}))

    def test_other_text_of_dependency_files_still_hits(self):
        for path, line in [
                ("web/package.json", '  "description": "a tool for the attacker",'),
                ("web/package.json", '  "scripts": {"x": "echo exploit"},'),
                ("go.mod", "require github.com/vendor-a/forge v1.2.4 // the attacker fix"),
                ("web/yarn.lock", "# the attacker reads this"),
                ("web/package-lock.json", '  "name": "app", "description": "attacker"')]:
            with self.subTest(line=line):
                self.assertTrue(self.g.check_diff(probe_diff(path, [line])))
        # the item's title in a package name: the full line counts
        self.assertIn("title_copy", {h.kind for h in self.g.check_diff(
            probe_diff("web/package.json", ['    "revocation-entries-vanish-when": "^1.0.0",']))})
        # the item's own term and number in a dependency line: the full line counts
        self.assertIn("item_term", {h.kind for h in self.g.check_diff(
            probe_diff("go.mod", ["require github.com/vendor-a/replay-window v1.0.0"]))})

    # 3. singular and plural
    def test_singular_and_plural_of_an_exception_go_off_together(self):
        for body in ("A memory leak in the cache.", "Repeated memory leaks in the cache."):
            with self.subTest(body=body):
                g = PG.Guard(PG.Guard.build(ITEM, 912345678, "Cache entries stay",
                                            "<!-- private-security-draft -->\n" + body + "\n"))
                self.assertTrue(g.check_prose("x", "Fix a memory leak"))
                self.assertTrue(g.check_prose("x", "Fix two memory leaks"))
                self.assertEqual(g.check_prose("x", "stop a goroutine leak"), [])


class TestBlockSignsOutsideCode(unittest.TestCase):
    """The fourth review of #245: a block sign in a comment tail or in a
    one-line string opens no block."""

    def setUp(self):
        self.g, _ = guard()
        self.r = GitRepo()
        self.addCleanup(self.r.cleanup)

    def found(self, path, old, new):
        self.r.write(path, old)
        b = self.r.commit()
        self.r.write(path, new)
        t = self.r.commit()
        base = PG.BaseFiles(lambda *a: self.r.git(*a, check=False), b, t)
        return sorted({(h.kind, h.term) for h in self.g.check_diff(self.r.diff(b, t), base=base)})

    FX = "".join(f"line {i}: plain\n" for i in range(20))

    def check(self, path, head, tail, words="the attacker reads it"):
        old = head + self.FX + tail
        hits = self.found(path, old, old.replace("line 10: plain", "line 10: " + words))
        self.assertIn(("deny_word", "attacker"), hits)

    def test_a_backtick_in_a_line_comment_opens_no_raw_string(self):
        self.check("pkg/x/a_test.go", "package x\n\n// press ` to open the console\nconst f = `\n", "`\n")

    def test_a_triple_quote_in_a_python_string_opens_no_docstring(self):
        self.check("scripts/x.py", "Q = '\"\"\"'\n\n\ndef f():\n    \"\"\"\n", '    """\n')
        self.check("scripts/y.py", "X = 1  # a \"\"\" in a comment\n\n\ndef f():\n    \"\"\"\n",
                   '    """\n')

    def test_a_url_in_a_string_is_no_comment(self):
        # the `//` of a URL in a string does not end the code: the raw
        # string after it opens
        self.check("pkg/x/b_test.go", 'package x\n\nvar u = "http://a/" + `\n', "`\n")

    def test_a_quote_that_is_not_closed_is_no_string(self):
        # a Rust lifetime: the block comment after it opens
        self.check("src/lib.rs", "fn f<'a>() { /* start\n", "*/ }\n")

    def test_code_stays_code_when_both_scans_agree(self):
        # a comment with no block sign: both scans read the next line as code
        old = "package x\n\n// press enter to open\nvar a = 1\n"
        self.assertEqual(self.found("pkg/x/c.go", old, old.replace("var a = 1", "var attackerCount = 1")),
                         [])
        # an odd backtick in a comment: the simple scan opens a raw string,
        # so the next line is prose (a false hit, by design: the union)
        old = "package x\n\n// press ` to open\nvar a = 1\n"
        self.assertIn(("deny_word", "attacker"),
                      self.found("pkg/x/d.go", old, old.replace("var a = 1", "var attackerCount = 1")))


class TestUnionOfScans(TestBlockSignsOutsideCode):
    """Two block scans, and a part is prose when either one finds it: no
    text that either scan catches is missed."""

    BT = "`"

    def test_shapes_only_the_simple_scan_catches(self):
        bt = self.BT
        self.check("web/src/a.ts", "const t = p.replace(/\\//g, '-') + " + bt + "\n", bt + ";\n")
        self.check("web/src/b.ts", "const t = /^https?:\\/\\//.test(u) ? " + bt + "\n", bt + " : '';\n")
        self.check("web/src/f.ts", "const t = " + bt + "a ${'" + bt + "'} b\n", bt + ";\n")
        self.check("scripts/d.py", 'X = f"{d["#"]}" + """\n', '"""\n')

    def test_shapes_only_the_string_scan_catches(self):
        self.check("pkg/x/a_test.go", "package x\n\n// press ` to open the console\nconst f = `\n", "`\n")
        self.check("scripts/x.py", "Q = '\"\"\"'\n\n\ndef f():\n    \"\"\"\n", '    """\n')

    FIXTURES = {
        "web/src/a.ts": "const t = p.replace(/\\//g, '-') + `\nline\n`;\nvar a = 1\n",
        "web/src/f.ts": "const t = `a ${'`'} b\nline\n`;\n// a ` here\nvar b = 2\n",
        "scripts/d.py": 'X = f"{d["#"]}" + """\nline\n"""\nQ = \'"""\'\ndef f():\n    """doc\n    """\n',
        "pkg/x/a.go": "package x\n\n// press ` to open\nconst f = `\nline\n`\nvar u = \"http://a\" + `\nx\n`\n",
        "db/a.sql": "SELECT '--' AS x; /*\nline\n*/\n-- /* no\nSELECT 1;\n",
        "scripts/a.sh": "cat <<'EOF'\nline\nEOF\necho ok # `\n",
    }

    def test_the_union_holds_the_parts_of_each_scan(self):
        for path, text in self.FIXTURES.items():
            lines = list(enumerate(text.split("\n"), 1))
            kind = PG._kind(path)
            union = PG.prose_parts(path, lines, known_start=True)
            for scan in (PG._simple_open_sign, PG._open_sign):
                one = PG._scan_parts(lines, kind, True, scan)
                for ln, parts in one.items():
                    for p in parts:
                        with self.subTest(path=path, scan=scan.__name__, line=ln):
                            self.assertIn(p, union[ln])

    def test_a_phrase_over_two_lines_is_found_in_the_parts_of_one_scan(self):
        # line B holds "x", a code string for the scan that sees no block:
        # that part must not break the title run over the two lines
        for path, head, tail in [
                ("pkg/x/a_test.go", "package x\n\n// press ` to open\nconst f = `\n", "`\n"),
                ("web/src/a.ts", "const t = p.replace(/\\//g, '-') + `\n", "`;\n")]:
            with self.subTest(path=path):
                old = head + self.FX + 'line A\nline B "x"\n' + self.FX + tail
                new = old.replace('line A\nline B "x"', 'the revocation entries\nvanish when "x"')
                self.assertIn("title_copy", {k for k, _t in self.found(path, old, new)})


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
