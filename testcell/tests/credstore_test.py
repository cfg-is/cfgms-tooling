#!/usr/bin/env python3
"""Tests for the shared OS credential store loader. Run: python3 testcell/tests/credstore_test.py

No real credential store is used: the systemd source reads a temporary directory that
stands in for $CREDENTIALS_DIRECTORY, and the Windows source a stand-in for CredReadW.
Every secret is generated per run."""

from __future__ import annotations

import os
import secrets
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import credstore  # noqa: E402


def chain_text(e):
    out = []
    while e is not None and len(out) < 10:
        out.append(repr(e) + repr(getattr(e, "object", b"")))
        e = e.__cause__ or e.__context__
    return "".join(out)


class CredstoreTests(unittest.TestCase):
    def setUp(self):
        self.secret = "s-" + secrets.token_urlsafe(32)
        self.addCleanup(os.umask, os.umask(0o077))   # owner-only files, as systemd creates them
        self._d = tempfile.TemporaryDirectory()
        self.d = self._d.name
        self.addCleanup(self._d.cleanup)

    def test_parse_source(self):
        self.assertEqual(credstore.parse_source({"windows_target": "cfgms-x"}), ("windows_target", "cfgms-x"))
        self.assertEqual(credstore.parse_source({"systemd_credential": "x.y-1"}), ("systemd_credential", "x.y-1"))
        for bad in ({}, {"file": "/x"}, {"windows_target": "a", "systemd_credential": "b"},
                    {"windows_target": "has space"}, {"systemd_credential": "../up"}, {"windows_target": 3},
                    "name", None, []):
            with self.subTest(bad=bad), self.assertRaises(credstore.CredentialError):
                credstore.parse_source(bad)

    def test_systemd_source(self):
        Path(self.d, "grant").write_text(self.secret + "\n")
        env = {"CREDENTIALS_DIRECTORY": self.d}
        self.assertEqual(credstore.load_secret({"systemd_credential": "grant"}, env), self.secret)
        self.assertEqual(credstore.load_secret(("systemd_credential", "grant"), env), self.secret)
        with self.assertRaises(credstore.CredentialError):
            credstore.load_secret({"systemd_credential": "grant"}, {})
        with self.assertRaises(credstore.CredentialError) as cm:
            credstore.load_secret({"systemd_credential": "missing"}, env)
        self.assertIn("missing", str(cm.exception))

    def test_windows_source_uses_credread_only_on_windows(self):
        asked = []
        orig = credstore.read_windows_credential
        credstore.read_windows_credential = lambda t: asked.append(t) or (self.secret + "\r\n")
        try:
            self.assertEqual(credstore.load_secret({"windows_target": "cfgms-x"}, {}, "win32"), self.secret)
            with self.assertRaises(credstore.CredentialError):
                credstore.load_secret({"windows_target": "cfgms-x"}, {}, "linux")
        finally:
            credstore.read_windows_credential = orig
        self.assertEqual(asked, ["cfgms-x"])

    def test_platform_default_is_read_at_call_time(self):
        orig_p, orig_r = credstore.PLATFORM, credstore.read_windows_credential
        credstore.PLATFORM, credstore.read_windows_credential = "win32", lambda t: self.secret
        try:
            self.assertEqual(credstore.load_secret({"windows_target": "cfgms-x"}), self.secret)
        finally:
            credstore.PLATFORM, credstore.read_windows_credential = orig_p, orig_r

    def test_errors_never_carry_the_value(self):
        Path(self.d, "grant").write_bytes(b"\xff\xfe" + self.secret.encode())
        with self.assertRaises(credstore.CredentialError) as cm:
            credstore.load_secret({"systemd_credential": "grant"}, {"CREDENTIALS_DIRECTORY": self.d})
        self.assertNotIn(self.secret, chain_text(cm.exception))
        with self.assertRaises(credstore.CredentialError) as cm:
            credstore._text(b"\xff" + self.secret.encode(), "t", "utf-8")
        self.assertIsNone(cm.exception.__context__)

    def test_systemd_reader_refuses_symlinks_large_files_and_loose_names(self):
        env = {"CREDENTIALS_DIRECTORY": self.d}
        target = Path(self.d, "real")
        target.write_text(self.secret)
        os.symlink(target, os.path.join(self.d, "grant"))
        with self.assertRaises(credstore.CredentialError) as cm:
            credstore.read_systemd_credential("grant", env)
        self.assertNotIn(self.secret, chain_text(cm.exception))
        Path(self.d, "big").write_bytes(b"a" * (credstore.MAX_SECRET_BYTES + 1))
        with self.assertRaises(credstore.CredentialError) as cm:
            credstore.read_systemd_credential("big", env)
        self.assertIn("larger than", str(cm.exception))
        Path(self.d, "edge").write_bytes(b"a" * credstore.MAX_SECRET_BYTES)
        self.assertEqual(len(credstore.read_systemd_credential("edge", env)), credstore.MAX_SECRET_BYTES)
        Path(self.d, "with space").write_text(self.secret)    # exists, but the name is not allowed
        Path(self.d, "real\n").write_text(self.secret)
        for name in ("with space", "real\n", "../real", "real/x", ""):
            with self.subTest(name=name), self.assertRaises(credstore.CredentialError):
                credstore.read_systemd_credential(name, env)
        with self.assertRaises(credstore.CredentialError):
            credstore.parse_source({"systemd_credential": "real\n"})

    def env(self):
        return {"CREDENTIALS_DIRECTORY": self.d}

    def put(self, name, mode, data=None):
        path = Path(self.d, name)
        path.write_text(data or self.secret)
        os.chmod(path, mode)
        return path

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX FIFOs")
    def test_a_fifo_does_not_hang_and_is_refused(self):
        os.mkfifo(os.path.join(self.d, "grant"), 0o600)
        out = {}

        def read():
            try:
                credstore.read_systemd_credential("grant", self.env())
            except credstore.CredentialError as e:
                out["error"] = str(e)
        th = threading.Thread(target=read, daemon=True)
        th.start()
        th.join(timeout=5)
        self.assertFalse(th.is_alive(), "reading a FIFO at the credential path must not block")
        self.assertIn("not a regular file", out.get("error", ""))

    def test_owner_only_files_are_accepted(self):
        for mode in (0o600, 0o400):
            with self.subTest(mode=oct(mode)):
                self.put("grant", mode)
                self.assertEqual(credstore.read_systemd_credential("grant", self.env()), self.secret)
                os.chmod(os.path.join(self.d, "grant"), 0o600)
                os.remove(os.path.join(self.d, "grant"))

    def test_group_or_world_readable_files_are_refused(self):
        for mode in (0o644, 0o640, 0o604, 0o660):
            with self.subTest(mode=oct(mode)):
                self.put("grant", mode)
                with self.assertRaises(credstore.CredentialError) as cm:
                    credstore.read_systemd_credential("grant", self.env())
                self.assertIn("LoadCredentialEncrypted=", str(cm.exception))
                self.assertNotIn(self.secret, chain_text(cm.exception))
                os.remove(os.path.join(self.d, "grant"))

    @unittest.skipIf(os.geteuid() == 0, "root may read any owner's file; the owner rule needs a non-root run")
    def test_a_file_owned_by_another_user_is_refused(self):
        self.put("grant", 0o600)
        real = os.geteuid
        os.geteuid = lambda: real() + 1      # the file's owner is then neither us nor root
        try:
            with self.assertRaises(credstore.CredentialError) as cm:
                credstore.read_systemd_credential("grant", self.env())
        finally:
            os.geteuid = real
        self.assertIn("owned by another user", str(cm.exception))

    def test_the_directory_must_be_a_directory_and_not_group_or_world_writable(self):
        self.put("grant", 0o600)
        for mode in (0o770, 0o707, 0o722):
            with self.subTest(mode=oct(mode)):
                os.chmod(self.d, mode)
                try:
                    with self.assertRaises(credstore.CredentialError) as cm:
                        credstore.read_systemd_credential("grant", self.env())
                finally:
                    os.chmod(self.d, 0o700)
                self.assertIn("writable by group or others", str(cm.exception))
        os.chmod(self.d, 0o500)                  # read-only, as systemd leaves it
        try:
            self.assertEqual(credstore.read_systemd_credential("grant", self.env()), self.secret)
        finally:
            os.chmod(self.d, 0o700)
        with self.assertRaises(credstore.CredentialError) as cm:
            credstore.read_systemd_credential("grant", {"CREDENTIALS_DIRECTORY": os.path.join(self.d, "grant")})
        self.assertIn("CREDENTIALS_DIRECTORY is not a directory", str(cm.exception))

    def test_acl_rule_matches_what_systemd_writes(self):
        def acl(*entries):
            return (2).to_bytes(4, "little") + b"".join(
                tag.to_bytes(2, "little") + perm.to_bytes(2, "little") + qual.to_bytes(4, "little")
                for tag, perm, qual in entries)
        uid, other = 1234, 4321
        ANY = 0xFFFFFFFF
        # systemd, system unit with User=<uid>: owner r, user:<uid>:r, group::---, mask::r, other::---
        systemd = acl((0x01, 4, ANY), (0x02, 4, uid), (0x04, 0, ANY), (0x10, 4, ANY), (0x20, 0, ANY))
        self.assertTrue(credstore.acl_grants_only(systemd, uid))
        self.assertFalse(credstore.acl_grants_only(systemd, other))          # names a different user
        self.assertFalse(credstore.acl_grants_only(
            acl((0x01, 4, ANY), (0x04, 4, ANY), (0x10, 4, ANY), (0x20, 0, ANY)), uid))   # owning group reads
        self.assertFalse(credstore.acl_grants_only(
            acl((0x01, 4, ANY), (0x02, 4, uid), (0x08, 4, 99), (0x04, 0, ANY), (0x10, 4, ANY)), uid))  # a named group
        self.assertFalse(credstore.acl_grants_only(b"\x01\x00\x00\x00", uid))     # unknown version
        self.assertFalse(credstore.acl_grants_only(systemd[:-1], uid))             # torn entry

    @unittest.skipUnless(sys.platform == "win32", "Windows Credential Manager")
    def test_missing_windows_credential_is_an_error(self):
        with self.assertRaises(credstore.CredentialError):
            credstore.read_windows_credential("cfgms-credstore-test-no-such-target-" + secrets.token_hex(4))



@unittest.skipUnless(os.name == "posix", "RLIMIT_CORE is POSIX")
class CoreDumpTests(unittest.TestCase):
    """Both tools that hold a secret in memory switch core dumps off first."""

    def calls_for(self, main, argv):
        import resource
        seen = []
        orig = resource.setrlimit
        resource.setrlimit = lambda which, limits: seen.append((which, limits))
        try:
            with tempfile.TemporaryDirectory() as d:
                main([a.replace("{missing}", os.path.join(d, "missing.json")) for a in argv])
        finally:
            resource.setrlimit = orig
        return seen, resource.RLIMIT_CORE

    def test_the_relay_and_the_load_driver_set_rlimit_core_to_zero(self):
        sys.path.insert(1, str(Path(__file__).resolve().parents[1] / "load"))
        import driver
        import scrape_relay
        for name, main, argv in (("scrape_relay", scrape_relay.main, ["--config", "{missing}"]),
                                 ("driver", driver.main, ["--composition", "{missing}", "report"])):
            with self.subTest(tool=name):
                seen, core = self.calls_for(main, argv)
                self.assertIn((core, (0, 0)), seen)


if __name__ == "__main__":
    unittest.main()
