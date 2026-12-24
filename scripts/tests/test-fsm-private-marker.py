#!/usr/bin/env python3
"""The supervisor's GitHub adapter (GhCLI._gh, the one place it calls gh) keeps
private-security-draft text out of a PR title, a PR body, a comment and any
other argument or body file it sends. It refuses before gh runs, never puts the
text in the error, and fails closed when a body file cannot be read.

Hermetic: a fake `gh` executable logs its argv to a file; no network.
"""
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "fsm"))
import adapters  # noqa: E402

MARK = "<!-- private-security-draft -->"


class GhAdapterGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fsm-pm-"))
        self.log = self.tmp / "argv.log"
        gh = self.tmp / "gh"
        gh.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "' + str(self.log)
                      + '"\necho https://github.com/cfg-is/cfgms/pull/9\n')
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        self.gh = adapters.GhCLI("cfg-is/cfgms", token="t", binary=str(gh))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def calls(self):
        return self.log.read_text() if self.log.exists() else ""

    def body(self, text):
        p = self.tmp / "body.md"
        p.write_text(text)
        return p

    def refused(self, fn, *a):
        with self.assertRaises(adapters.PublicTextRefused) as cm:
            fn(*a)
        self.assertIn("private-security-draft", str(cm.exception))
        self.assertNotIn("SECRETTEXT", str(cm.exception))
        self.assertEqual(self.calls(), "", "gh must not run")

    def test_the_refusal_is_no_runtime_error(self):
        # epic.py reads a RuntimeError of a GitHub step as a network failure
        # and tries again; a refusal must not be tried again
        self.assertFalse(issubclass(adapters.PublicTextRefused, RuntimeError))

    def test_a_private_range_number_is_refused(self):
        with self.assertRaises(adapters.PublicTextRefused):
            self.gh._gh(["pr", "view", "913856925"])
        with self.assertRaises(adapters.PublicTextRefused):
            self.gh._gh(["api", "repos/cfg-is/cfgms/issues/913856925/comments"])
        for args in (["api", "-X", "PATCH", "repos/cfg-is/cfgms/pulls/9", "-F", "n=913856925"],
                     ["api", "graphql", "-f", "number=#913856925"],
                     ["api", "graphql", "-F", "pr[number]=913856925"],
                     ["api", "repos/cfg-is/cfgms/issues/913856925?per_page=1"],
                     ["api", "repos/cfg-is/cfgms/pulls/913856925#x"]):
            with self.subTest(args=args):
                with self.assertRaises(adapters.PublicTextRefused):
                    self.gh._gh(args)
        self.assertEqual(self.calls(), "", "gh must not run")
        self.gh._gh(["pr", "view", "9"])                    # an ordinary number goes on
        self.gh._gh(["api", "graphql", "-F", "n=9"])
        self.gh._gh(["api", "repos/cfg-is/cfgms/issues/9?per_page=1"])
        self.gh._gh(["api", "repos/cfg-is/cfgms/statuses/" + "9" * 40])   # a sha is no number here

    def test_a_marked_pr_title_is_refused(self):
        self.refused(self.gh.edit_title, 9, "t SECRETTEXT " + MARK)

    def test_a_marked_body_file_is_refused_in_every_form(self):
        p = self.body("SECRETTEXT\n" + MARK + "\n")
        self.refused(self.gh.create_pr, "b", "main", "a clean title", p)
        self.refused(self.gh.edit_body, 9, p)          # -F body=@file
        self.refused(self.gh.comment, 9, p)            # --body-file
        self.refused(self.gh.issue_comment, 9, p)

    def test_the_marker_in_other_case_and_spacing_and_split_over_lines(self):
        for m in ("<!--PRIVATE-SECURITY-DRAFT-->", "<!--\tPrivate-Security-Draft  -->",
                  "<!--\nprivate-security-draft\n-->"):
            self.refused(self.gh.comment, 9, self.body("SECRETTEXT " + m))

    def test_a_body_file_that_cannot_be_read_is_refused(self):
        self.refused(self.gh.comment, 9, self.tmp / "missing.md")

    def test_a_clean_call_goes_through(self):
        p = self.body("a clean body, write private-security-draft without the comment signs")
        self.gh.comment(9, p)
        self.gh.edit_title(9, "a clean title")
        self.gh.edit_body(9, p)
        num, url = self.gh.create_pr("b", "main", "a clean title", p, draft=True)
        self.assertEqual(num, 9)
        self.assertEqual(len(self.calls().splitlines()), 4)

    def test_a_missing_checker_fails_closed(self):
        real = adapters.TOOLING_ROOT
        try:
            adapters.TOOLING_ROOT = self.tmp          # no scripts/lib/private-marker.py here
            self.refused(self.gh.comment, 9, self.body("clean"))
        finally:
            adapters.TOOLING_ROOT = real


if __name__ == "__main__":
    unittest.main()
