#!/usr/bin/env python3
"""
Tests: the host's approval record of a `## Protected Paths` section
(scripts/fsm/protected_approval.py) and its reader at the owner start
(`epic.protected_allowlist_checked`, EPIC-DESIGN.md section 7).

  * no record, a record of another issue, a record of another section text,
    a corrupt record, a record with loose modes or a link: the section
    unlocks nothing (fails closed);
  * a record with the hash of the section read now: the section unlocks its
    paths, and only the paths the record lists;
  * CRLF line ends and trailing spaces keep the approval; any edit of the
    body, Founder Notes included, does not; an old
    section-hash record needs a new judgement;
  * the owner follow-up marker still wins over a record;
  * Files In Scope still unlocks the root dependency manifests without a
    record;
  * the record is written atomically, directory 700, file 600;
  * the test seam is read only with CFGMS_TEST_SEAMS=1, and the default
    directory comes from the password database, not $HOME;
  * an owner run without a matching record starts, refuses the protected
    path at submit, and says `approve-protected <n>` in its log, its state,
    session.json and the run status.

Run: python3 .claude/tooling/scripts/tests/test-fsm-protected-approval.py
"""
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fsm_testlib import TOOLING  # noqa: E402
from fsm_epiclib import EpicCase, EPIC_BODY, submit, write  # noqa: E402

import epic  # noqa: E402
import protected_approval as PA  # noqa: E402
import runindex  # noqa: E402
import supervisor  # noqa: E402

PF = supervisor._load_preflight(str(TOOLING))
BODY = ("## Goal\nChange the owner rules.\n\n"
        "## Protected Paths\n- `.claude/settings.json` — the founder released it\n- `Makefile`\n\n"
        "## Files In Scope\n- `go.mod`\n- `src/a.go`\n")
PATHS = [".claude/settings.json", "Makefile"]
TITLE = "Change the owner rules"
REPO = supervisor.REPO


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pp-approval-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dir = os.path.join(self.tmp, "state", "protected-approvals")

    def approve(self, issue=900, body=BODY, paths=PATHS, repo=REPO, title=TITLE):
        return PA.write_record(issue, title, body, PF, paths, self.dir, repo=repo)

    def allow(self, body=BODY, issue=900, title=TITLE):
        return epic.protected_allowlist_checked(str(TOOLING), body, issue=issue, title=title,
                                                approval_dir=self.dir)


class TestReader(Base):
    def test_no_record_unlocks_nothing_through_the_section(self):
        paths, state, _ = self.allow()
        self.assertEqual(paths, ["go.mod"])                  # Files In Scope still unlocks the manifest
        self.assertEqual(state, PA.NO_RECORD)
        os.makedirs(self.dir, mode=0o700)                    # an empty directory is the same
        self.assertEqual(self.allow()[:2], (["go.mod"], PA.NO_RECORD))

    def test_a_record_of_the_same_section_unlocks_its_paths(self):
        self.approve()
        paths, state, _ = self.allow()
        self.assertEqual(state, PA.APPROVED)
        self.assertEqual(paths, PATHS + ["go.mod"])
        self.assertEqual(epic.protected_allowlist(str(TOOLING), BODY, issue=900, title=TITLE,
                                                  approval_dir=self.dir),
                         PATHS + ["go.mod"])

    def test_without_an_issue_number_nothing_is_unlocked(self):
        self.approve()
        self.assertEqual(self.allow(issue=None)[:2], (["go.mod"], PA.INVALID))
        self.assertEqual(epic.protected_allowlist(str(TOOLING), BODY), ["go.mod"])

    def test_a_section_edited_after_approval_unlocks_nothing(self):
        self.approve()
        for edited in (BODY.replace("- `Makefile`\n", "- `Makefile`\n- `.github/workflows/ci.yml`\n"),
                       BODY.replace("`Makefile`", "`scripts/complexity/manifest.json`"),
                       BODY.replace("- `Makefile`\n", ""),
                       BODY.replace("the founder released it", "and more")):
            with self.subTest(edited=edited[40:120]):
                self.assertEqual(self.allow(edited)[:2], (["go.mod"], PA.CHANGED))

    def test_a_new_plain_heading_before_a_decorated_one_unlocks_nothing(self):
        dec = BODY.replace("## Protected Paths\n", "## Protected Paths (rules)\n")
        self.approve(body=dec)
        self.assertEqual(self.allow(dec)[1], PA.APPROVED)
        # the reader takes the exact heading over the decorated one
        added = dec + "\n## Protected Paths\n- `.claude/agents/owner.md`\n"
        self.assertEqual(self.allow(added)[:2], (["go.mod"], PA.CHANGED))

    def test_an_edit_outside_the_section_after_approval_unlocks_nothing(self):
        self.approve()
        for edited in ("A new first paragraph.\n\n" + BODY,
                       BODY + "\n## Notes\nmore text\n",
                       BODY.replace("Change the owner rules.", "Change every rule."),
                       BODY.replace("- `src/a.go`\n", "- `src/b.go`\n"),
                       BODY + "\n## Founder Notes\nnot in the approved body\n"):
            with self.subTest(edited=repr(edited[-60:])):
                self.assertEqual(self.allow(edited)[:2], (["go.mod"], PA.CHANGED))

    def test_an_edit_only_in_founder_notes_unlocks_nothing(self):
        """An owner reads Founder Notes as the founder's words."""
        noted = BODY.replace("## Protected Paths", "## Founder Notes\nkeep it small\n\n## Protected Paths")
        self.approve(body=noted)
        self.assertEqual(self.allow(noted)[1], PA.APPROVED)
        for edited in (noted.replace("keep it small", "keep it small; also change CI"),
                       noted.replace("## Founder Notes\nkeep it small\n\n", ""),
                       noted + "\n## Founder Notes\na second note\n"):
            with self.subTest(edited=repr(edited[:90])):
                self.assertEqual(self.allow(edited)[:2], (["go.mod"], PA.CHANGED))

    def test_crlf_and_lf_bodies_have_the_same_hash(self):
        self.assertEqual(PA.approval_hash(TITLE, BODY, PF),
                         PA.approval_hash(TITLE, BODY.replace("\n", "\r\n"), PF))

    def test_a_title_edit_after_approval_unlocks_nothing(self):
        self.approve()
        for title in ("Change every rule", TITLE + " ", "", "change the owner rules"):
            with self.subTest(title=title):
                self.assertEqual(self.allow(title=title)[:2], (["go.mod"], PA.CHANGED))
        self.assertEqual(self.allow(title=None)[:2], (["go.mod"], PA.INVALID))
        self.assertEqual(self.allow()[1], PA.APPROVED)

    def test_a_title_cannot_move_text_into_the_body(self):
        """The title is hashed as a JSON string: no line end can shift text
        between the title and the body."""
        self.assertNotEqual(PA.approval_hash("a", "b\n## Protected Paths\n- `x`\n", PF),
                            PA.approval_hash("a\nb", "## Protected Paths\n- `x`\n", PF))

    def test_other_whitespace_and_a_lone_cr_change_the_hash(self):
        h = PA.approval_hash(TITLE, BODY, PF)
        for ch in ("\N{NO-BREAK SPACE}", "\u2028", "\x0c", "\x1f", "\x0b"):
            with self.subTest(ch=repr(ch)):
                self.assertNotEqual(PA.approval_hash(TITLE, BODY.replace("- `Makefile`\n",
                                                                         "- `Makefile`" + ch + "\n"), PF), h)
                self.assertNotEqual(PA.approval_hash(TITLE, BODY.replace("Change the owner rules.\n",
                                                                         "Change the owner rules." + ch + "\n"), PF), h)
        # a lone CR (not CRLF) stays a CR
        self.assertNotEqual(PA.approval_hash(TITLE, BODY.replace("\n", "\r"), PF), h)
        self.assertNotEqual(PA.approval_hash(TITLE, BODY.replace("## Goal\n", "## Goal\r\r\n"), PF), h)

    def test_line_end_and_trailing_space_changes_keep_the_approval(self):
        self.approve()
        for same in (BODY.replace("\n", "\r\n"),
                     BODY.replace("- `Makefile`\n", "- `Makefile`   \t\n"),
                     "\n\n" + BODY + "\n\n"):
            with self.subTest(same=repr(same[:60])):
                paths, state, _ = self.allow(same)
                self.assertEqual(state, PA.APPROVED)
                self.assertEqual(paths[:2], PATHS)

    def test_a_record_of_another_issue_unlocks_nothing(self):
        self.approve(issue=901)
        self.assertEqual(self.allow()[:2], (["go.mod"], PA.NO_RECORD))
        # a copy of 901's record put in 900's name says issue 901: refused
        shutil.copy(os.path.join(self.dir, "901.json"), os.path.join(self.dir, "900.json"))
        os.chmod(os.path.join(self.dir, "900.json"), 0o600)
        paths, state, why = self.allow()
        self.assertEqual((paths, state), (["go.mod"], PA.INVALID))
        self.assertIn("another issue", why)

    def test_a_corrupt_record_unlocks_nothing(self):
        rec = self.approve()
        f = os.path.join(self.dir, "900.json")

        def put(text):
            os.unlink(f)
            fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.write(fd, text.encode())
            os.close(fd)
        for bad in ("", "{", "[]", "null", json.dumps(dict(rec, sha256="x" * 64)),
                    json.dumps(dict(rec, sha256=rec["sha256"].upper())),
                    json.dumps(dict(rec, issue="900")), json.dumps(dict(rec, issue=True)),
                    json.dumps(dict(rec, paths="Makefile")), json.dumps(dict(rec, paths=[""])),
                    json.dumps({k: v for k, v in rec.items() if k != "approved_at"}),
                    json.dumps(rec) + " " * (PA.MAX_RECORD_BYTES + 1), "\xff"):
            with self.subTest(bad=bad[:40]):
                put(bad)
                paths, state, _ = self.allow()
                self.assertEqual(paths, ["go.mod"])
                self.assertEqual(state, PA.INVALID)

    def test_the_record_unlocks_only_the_paths_it_lists(self):
        # a hand-made record with the right hash but one path: only that one
        rec = self.approve()
        f = os.path.join(self.dir, "900.json")
        os.unlink(f)
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, json.dumps(dict(rec, paths=["Makefile"])).encode())
        os.close(fd)
        self.assertEqual(self.allow()[:2], (["Makefile", "go.mod"], PA.APPROVED))

    def test_loose_modes_a_link_or_another_type_unlock_nothing(self):
        self.approve()
        f = os.path.join(self.dir, "900.json")
        os.chmod(f, 0o644)
        self.assertEqual(self.allow()[:2], (["go.mod"], PA.INVALID))
        os.chmod(f, 0o600)
        os.chmod(self.dir, 0o755)
        self.assertEqual(self.allow()[:2], (["go.mod"], PA.INVALID))
        os.chmod(self.dir, 0o700)
        self.assertEqual(self.allow()[1], PA.APPROVED)
        # the record as a link to a valid record elsewhere
        other = os.path.join(self.tmp, "elsewhere.json")
        os.rename(f, other)
        os.symlink(other, f)
        self.assertEqual(self.allow()[:2], (["go.mod"], PA.INVALID))
        os.unlink(f)
        os.mkdir(f, 0o700)
        self.assertEqual(self.allow()[:2], (["go.mod"], PA.INVALID))
        # the directory as a link to a directory with a valid record
        real = os.path.join(self.tmp, "real-dir")
        os.mkdir(real, 0o700)
        os.rename(other, os.path.join(real, "900.json"))
        os.rmdir(f)
        os.rmdir(self.dir)
        os.symlink(real, self.dir)
        self.assertEqual(self.allow()[:2], (["go.mod"], PA.INVALID))
        self.assertEqual(PA.check(900, TITLE, BODY, PF, real, REPO)[0], PA.APPROVED)   # the same record, not linked

    def test_the_owner_followup_marker_still_wins_over_a_record(self):
        body = "<!-- owner-followup -->\n\n" + BODY
        self.approve(body=body)
        self.assertEqual(PA.check(900, TITLE, body, PF, self.dir, REPO)[0], PA.APPROVED)
        self.assertEqual(self.allow(body)[:2], (["go.mod"], PA.NO_SECTION))

    def test_a_body_without_the_section_needs_no_record(self):
        body = "## Goal\nx\n\n## Files In Scope\n- `go.mod`\n- `go.sum`\n"
        self.assertEqual(self.allow(body)[:2], (["go.mod", "go.sum"], PA.NO_SECTION))

    def test_a_reader_error_fails_closed(self):
        self.approve()

        class Broken:
            def extract_section(self, *a):
                raise RuntimeError("boom")
        self.assertEqual(PA.check(900, TITLE, BODY, Broken(), self.dir, REPO)[0], PA.INVALID)
        orig = PA.read_record
        PA.read_record = lambda *a: (_ for _ in ()).throw(OSError("io"))
        try:
            self.assertEqual(self.allow()[:2], (["go.mod"], PA.INVALID))
        finally:
            PA.read_record = orig

    def put_record(self, rec):
        f = os.path.join(self.dir, "900.json")
        os.unlink(f)
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, json.dumps(rec).encode())
        os.close(fd)

    def test_a_record_of_another_repository_unlocks_nothing(self):
        """The record names its repository; the reader compares it with the
        repository of the run (supervisor.REPO)."""
        rec = self.approve()
        self.assertEqual(self.allow()[1], PA.APPROVED)
        for other in ("acme-corp/cfgms", "cfg-is/cfgms-tooling"):
            with self.subTest(repo=other):
                self.put_record(dict(rec, repo=other))
                paths, state, why = self.allow()
                self.assertEqual((paths, state), (["go.mod"], PA.INVALID))
                self.assertIn("another repository", why)
        for bad in (None, "", "cfgms", "a/b/c", 7):
            with self.subTest(repo=bad):
                rec2 = dict(rec, repo=bad)
                if bad is None:
                    del rec2["repo"]
                self.put_record(rec2)
                paths, state, why = self.allow()
                self.assertEqual((paths, state), (["go.mod"], PA.INVALID))
                self.assertEqual(why, "record has no repo field" if bad is None
                                 else "record has no valid repo")
        self.put_record(rec)
        self.assertEqual(PA.check(900, TITLE, BODY, PF, self.dir, "acme-corp/other")[0], PA.INVALID)
        self.assertEqual(PA.check(900, TITLE, BODY, PF, self.dir, REPO)[0], PA.APPROVED)

    def test_a_record_with_a_path_that_is_not_ascii_unlocks_nothing(self):
        rec = self.approve()
        for bad in (["Makefile", "docs/a\N{RIGHT-TO-LEFT OVERRIDE}b.md"], ["Make\x1bfile"], ["Makefile\N{NO-BREAK SPACE}"], []):
            with self.subTest(paths=bad):
                self.put_record(dict(rec, paths=bad))
                self.assertEqual(self.allow()[:2], (["go.mod"], PA.INVALID))


class TestOldFormat(Base):
    def test_an_old_section_hash_record_needs_a_new_judgement(self):
        rec = self.approve()
        old = {k: v for k, v in rec.items() if k != "format"}
        f = os.path.join(self.dir, "900.json")
        for bad in (old, dict(old, format=1), dict(old, format=True), dict(old, format="2")):
            with self.subTest(rec=bad.get("format")):
                os.unlink(f)
                fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.write(fd, json.dumps(bad).encode())
                os.close(fd)
                paths, state, why = self.allow()
                self.assertEqual((paths, state), (["go.mod"], PA.OLD_FORMAT))
                self.assertIn("needs a new judgement", why)


class TestWriter(Base):
    def test_the_record_is_written_atomically_with_private_modes(self):
        rec = self.approve()
        f = os.path.join(self.dir, "900.json")
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o600)
        self.assertEqual(sorted(os.listdir(self.dir)), ["900.json"])     # no temp file left
        self.assertEqual(json.loads(Path(f).read_text()), rec)
        self.assertEqual(sorted(rec), ["approved_at", "format", "issue", "paths", "repo", "sha256"])
        self.assertEqual(rec["format"], 2)
        self.assertEqual(rec["issue"], 900)
        self.assertEqual(rec["repo"], REPO)
        self.assertEqual(rec["paths"], PATHS)
        self.assertEqual(rec["sha256"], PA.approval_hash(TITLE, BODY, PF))
        # a second approval replaces it
        old = os.stat(f).st_ino
        self.approve(body=BODY.replace("`Makefile`", "`go.mod`"), paths=[".claude/settings.json", "go.mod"])
        self.assertNotEqual(os.stat(f).st_ino, old)
        self.assertEqual(sorted(os.listdir(self.dir)), ["900.json"])

    def test_a_umask_does_not_loosen_the_modes(self):
        old = os.umask(0)
        try:
            self.approve()
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, "900.json")).st_mode), 0o600)

    def test_the_writer_refuses_what_the_reader_would_refuse(self):
        with self.assertRaises(PA.ApprovalError):
            self.approve(body="## Goal\nno section\n")
        with self.assertRaises(PA.ApprovalError):
            self.approve(paths=[])
        for bad in (0, -1, True, "900"):
            with self.assertRaises(PA.ApprovalError):
                self.approve(issue=bad)
        os.makedirs(self.dir, mode=0o755)
        with self.assertRaises(PA.ApprovalError):            # a loose directory is not used
            self.approve()
        self.assertEqual(os.listdir(self.dir), [])

    def test_the_writer_needs_a_valid_repo_and_ascii_paths(self):
        for repo in ("", "cfgms", "a/b/c", "a b/c", None):
            with self.subTest(repo=repo), self.assertRaises(PA.ApprovalError):
                self.approve(repo=repo)
        with self.assertRaises(PA.ApprovalError):
            self.approve(paths=[".claude/settings.json", "Make\N{RIGHT-TO-LEFT OVERRIDE}file"])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "900.json")))

    def test_safe_escapes_what_a_terminal_would_act_on(self):
        self.assertEqual(PA.safe("go.mod"), "go.mod")
        self.assertEqual(PA.safe("a\x1b[2Kb"), "a\\x1b[2Kb")
        self.assertEqual(PA.safe("a\N{RIGHT-TO-LEFT OVERRIDE}b\N{NO-BREAK SPACE}"), "a\\u202eb\\xa0")
        self.assertEqual(PA.safe("a\\x1b"), "a\\\\x1b")            # a written backslash stays visible
        self.assertEqual(PA.safe("\x07\x7f\n"), "\\x07\\x7f\\n")
        self.assertTrue(all(" " <= c <= "~" for c in PA.safe("".join(map(chr, range(0, 0x3000, 7))))))

    def test_normalisation(self):
        n = PA.normalise
        self.assertEqual(n("\n\n- `a`  \r\n- `b`\t \r\n\n"), "- `a`\n- `b`")
        self.assertEqual(n("- `a`\r- `b`"), "- `a`\r- `b`")               # a lone CR stays
        for ch in ("\N{NO-BREAK SPACE}", "\u2028", "\x0c", "\x1f"):
            self.assertEqual(n("- `a`" + ch), "- `a`" + ch)                 # only space and tab go
        self.assertEqual(n("- `a`\n\n- `b`"), "- `a`\n\n- `b`")           # inner blank line kept
        self.assertNotEqual(n("- `a`"), n("- `b`"))
        self.assertNotEqual(n("- `a`"), n("  - `a`"))                     # leading space is kept


class TestFullHash(Base):
    """`write` takes the full 64-hex section hash. A 12-hex (48-bit) prefix
    can be forced to collide: A and B below are a found pair with the same
    first 12 hex characters, and B unlocks one more path."""
    A = "## Protected Paths\n\n- `Makefile` -- r000000000152021b"
    B = "## Protected Paths\n\n- `Makefile` -- r00000100002a8f88\n- `.github/workflows/ci.yml` -- x"
    LIB = TOOLING / "scripts" / "lib" / "protected-approval.py"

    def write_cli(self, body, want):
        import subprocess
        f = os.path.join(self.tmp, "body.md")
        with open(f, "w", encoding="utf-8") as fh:
            json.dump({"title": TITLE, "body": body}, fh)
        env = {k: v for k, v in os.environ.items() if k != "CFGMS_AUTONOMOUS"}
        env.update(CFGMS_TEST_SEAMS="1", CFGMS_TEST_PROTECTED_APPROVAL_DIR=self.dir)
        r = subprocess.run([sys.executable, "-I", str(self.LIB), "write", REPO, "900", f, want],
                           env=env, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout + r.stderr

    def test_the_pair_shares_a_12_hex_prefix_but_not_the_hash(self):
        ha, hb = PA.approval_hash(TITLE, self.A, PF), PA.approval_hash(TITLE, self.B, PF)
        self.assertEqual(ha[:12], hb[:12])
        self.assertNotEqual(ha, hb)

    def test_b_with_the_full_hash_of_a_is_refused(self):
        rc, out = self.write_cli(self.B, PA.approval_hash(TITLE, self.A, PF))
        self.assertEqual(rc, 5, out)
        self.assertIn("hash_mismatch", out)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "900.json")))

    def test_only_the_full_lowercase_hash_is_taken(self):
        ha = PA.approval_hash(TITLE, self.A, PF)
        for bad in (ha[:12], ha[:63], ha + "0", ha.upper(), " " + ha, ha + "\n", "g" * 64, ""):
            with self.subTest(bad=bad):
                rc, out = self.write_cli(self.A, bad)
                self.assertEqual(rc, 1, out)
                self.assertIn("64 lowercase hex characters", out)
                self.assertFalse(os.path.exists(os.path.join(self.dir, "900.json")))
        rc, out = self.write_cli(self.A, ha)
        self.assertEqual(rc, 0, out)
        self.assertIn("APPROVED:#900:Makefile", out)
        self.assertEqual(PA.check(900, TITLE, self.A, PF, self.dir, REPO)[0], PA.APPROVED)
        self.assertEqual(PA.check(900, TITLE, self.B, PF, self.dir, REPO)[0], PA.CHANGED)

    def test_same_hash_needs_two_full_hashes(self):
        ha, hb = PA.approval_hash(TITLE, self.A, PF), PA.approval_hash(TITLE, self.B, PF)
        self.assertTrue(PA.same_hash(ha, ha))
        self.assertFalse(PA.same_hash(ha, hb))
        self.assertFalse(PA.same_hash(ha[:12], hb[:12]))
        self.assertFalse(PA.same_hash(ha.upper(), ha.upper()))
        self.assertFalse(PA.same_hash(None, None))


class TestDirectory(unittest.TestCase):
    def test_the_seam_is_read_only_with_the_seam_flag(self):
        seam = {"CFGMS_TEST_PROTECTED_APPROVAL_DIR": "/tmp/agent-controlled"}
        self.assertEqual(PA.approval_dir(dict(seam)), (PA.default_dir(), False))
        self.assertEqual(PA.approval_dir(dict(seam, CFGMS_TEST_SEAMS="true")), (PA.default_dir(), False))
        self.assertEqual(PA.approval_dir(dict(seam, CFGMS_TEST_SEAMS="1")), ("/tmp/agent-controlled", True))
        self.assertEqual(PA.approval_dir({"CFGMS_TEST_SEAMS": "1"}), (PA.default_dir(), False))

    def test_the_default_directory_is_under_the_password_database_home_not_home_env(self):
        import pwd
        want = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local", "state", "cfgms",
                            "protected-approvals")
        old = os.environ.get("HOME")
        os.environ["HOME"] = "/tmp/somewhere-else"
        try:
            self.assertEqual(PA.default_dir(), want)
        finally:
            if old is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = old


class TestOwnerStartWithoutApproval(EpicCase):
    """The supervisor as its real program: EpicCase approves EPIC_BODY's
    section for issue 900 in setUp; these runs take that record away."""

    def run_refused(self):
        self.f.plan({"owner": [[write("go.mod", "module example.com/y\n"), submit(1, expect=1)], []]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        rej = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("`go.mod`", rej)
        session = json.loads((self.run_dir / "context" / "session.json").read_text())
        self.assertEqual(session["protected_paths"], [])
        log = (self.run_dir / "logs" / "supervisor.log").read_text()
        notes = [r["protected_paths_unapproved"] for r in self.recs("note")
                 if "protected_paths_unapproved" in r]
        desc = runindex.describe(self.run_dir.name, base=self.f.runs)
        return session, log, notes, desc

    def test_no_record_the_run_starts_and_says_approve_protected(self):
        os.unlink(self.f.approvals / "900.json")
        session, log, notes, desc = self.run_refused()
        text = ("Protected Paths section is not approved: run `pipeline-helper.sh protected-status 900`, "
                "check the paths, then `pipeline-helper.sh approve-protected 900 <sha256>`")
        self.assertEqual(notes, [f"{text} (no approval record)"])
        self.assertIn(f"{text} (no approval record)", log)
        self.assertEqual(session["protected_paths_unapproved"], notes[0])
        self.assertEqual(desc["protected_paths_unapproved"], notes[0])
        self.assertTrue(desc["agent_launched"])                     # the run still started
        self.assertIn("TEST SEAM: Protected Paths approval records are read from", log)
        # the status table (agent-dispatch.sh fsm-status) and the
        # pipeline-watch rows name it
        lst, rows = self.runindex_out()
        self.assertEqual(lst[-1].split("\t")[-1].split(",")[-1], "protected_paths_unapproved")
        self.assertEqual(rows[-1].split("\t")[-1], "protected_paths_unapproved")

    def runindex_out(self):
        """(list lines, rows lines) of runindex.py for this run."""
        import subprocess
        env = dict(os.environ, CFGMS_FSM_RUNS_DIR=str(self.f.runs))
        out = {}
        for cmd in ("list", "rows"):
            r = subprocess.run([sys.executable, str(Path(runindex.__file__)), cmd], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            out[cmd] = [ln for ln in r.stdout.splitlines() if ln.startswith(self.run_dir.name)]
            self.assertEqual(len(out[cmd]), 1, r.stdout)
        return out["list"], out["rows"]

    def test_an_approval_dir_that_overlaps_a_mounted_folder_is_refused(self):
        """The approval records must not be in, or hold, the memory, canon
        or run folder: the owner would write its own approvals."""
        for d in (self.memory / "pa", self.canon / "pa", self.f.root):
            with self.subTest(dir=str(d)):
                self.launch(env={"CFGMS_TEST_PROTECTED_APPROVAL_DIR": str(d)})
                rc, out = self.finish()
                self.assertEqual(rc, 3, out)
                self.assertIn("FSM_REFUSED:epic-900:approval_dir_overlap", out)
                self.assertEqual(self.f.records("docker-owner-start"), [])

    def test_a_section_changed_after_approval(self):
        self.f.approve_protected(900, EPIC_BODY.replace("`go.mod`", "`go.sum`"))
        session, log, notes, desc = self.run_refused()
        self.assertEqual(len(notes), 1)
        self.assertIn("approve-protected 900", notes[0])
        self.assertIn("(title or body changed after approval)", notes[0])
        self.assertIn("PROTECTED_STALE:#900:title or body changed after approval", log)

    def test_a_title_changed_after_approval(self):
        """The owner start hashes the title it writes to spec.md."""
        self.f.approve_protected(900, EPIC_BODY, title="Epic: another title")
        session, log, notes, desc = self.run_refused()
        self.assertIn("(title or body changed after approval)", notes[0])
        self.assertIn("PROTECTED_STALE:#900:title or body changed after approval", log)

    def test_the_approved_run_unlocks_and_notes_nothing(self):
        self.f.plan({"owner": [[write("Makefile", "all:\n"), write("go.mod", "module example.com/y\n"),
                                submit(1, expect=1)], []]})
        self.launch()
        rc, out = self.finish()
        self.assertEqual(rc, 1, out)
        rej = (self.run_dir / "context" / "slices" / "1" / "rejected.md").read_text()
        self.assertIn("`Makefile`", rej)
        self.assertNotIn("go.mod", rej)                     # unlocked by the approved section
        session = json.loads((self.run_dir / "context" / "session.json").read_text())
        self.assertEqual(session["protected_paths"], ["go.mod"])
        self.assertNotIn("protected_paths_unapproved", session)
        self.assertEqual([r for r in self.recs("note") if "protected_paths_unapproved" in r], [])
        self.assertIsNone(runindex.describe(self.run_dir.name, base=self.f.runs)["protected_paths_unapproved"])
        lst, rows = self.runindex_out()
        self.assertNotIn("protected_paths_unapproved", lst[0])
        self.assertEqual(rows[0].split("\t")[-1], "-")


if __name__ == "__main__":
    unittest.main(verbosity=2)
