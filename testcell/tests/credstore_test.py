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

    @unittest.skipUnless(sys.platform == "win32", "Windows Credential Manager")
    def test_missing_windows_credential_is_an_error(self):
        with self.assertRaises(credstore.CredentialError):
            credstore.read_windows_credential("cfgms-credstore-test-no-such-target-" + secrets.token_hex(4))


if __name__ == "__main__":
    unittest.main()
