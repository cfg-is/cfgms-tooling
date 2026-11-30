#!/usr/bin/env python3
"""Tests for the loopback scrape relay. Run: python3 testcell/tests/scrape_relay_test.py

The TLS tests generate a throwaway CA and server certificate with the openssl CLI at
test time (nothing is committed). Outside CI they are skipped when openssl is
missing; with CI set, a missing openssl fails the run.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scrape_relay as relay  # noqa: E402

KEY = "cfgobs_" + "k" * 40
OPENSSL = shutil.which("openssl")
if not OPENSSL and os.environ.get("CI"):
    raise SystemExit("scrape_relay_test: openssl is required in CI")

BASE = {
    "listen": "127.0.0.1:9187",
    "controller_ca": "/etc/cfgms-testcell/controller-ca.crt",
    "credential": {"systemd_credential": "observer-key"},
    "nodes": {"ctrl-a": "https://192.0.2.10:9090"},
}


def put_cred(d, data):
    """A credential as systemd delivers it: an owner-only file (0600 here, 0400 from
    systemd) in a directory nobody can write to (0500). The shared reader refuses a
    group- or world-readable file and a writable directory."""
    os.chmod(d, 0o700)
    p = Path(d, "observer-key")
    p.write_bytes(data.encode() if isinstance(data, str) else data)
    os.chmod(p, 0o600)
    os.chmod(d, 0o500)


def cfg(**over):
    d = json.loads(json.dumps(BASE))
    d.update(over)
    return d


class ValidateTests(unittest.TestCase):
    def test_valid(self):
        c = relay.validate(cfg())
        self.assertEqual(c["listen"], ("127.0.0.1", 9187))
        self.assertEqual(c["nodes"], {"ctrl-a": "https://192.0.2.10:9090"})
        self.assertEqual(c["credential"], ("systemd_credential", "observer-key"))
        self.assertEqual(relay.validate(cfg(listen="[::1]:9187"))["listen"], ("::1", 9187))

    def test_refuses_non_loopback_and_bad_values(self):
        bad = [
            {"listen": "0.0.0.0:9187"},
            {"listen": "192.168.1.5:9187"},
            {"listen": "localhost:9187"},
            {"listen": "127.0.0.1:80"},
            {"credential": {}},
            {"credential": {"windows_target": "a", "systemd_credential": "b"}},
            {"credential": {"file": "/tmp/key"}},
            {"credential": {"windows_target": "has space"}},
            {"nodes": {}},
            {"nodes": {"Ctrl": "https://h:9090"}},
            {"nodes": {"a": "http://h:9090"}},
            {"nodes": {"a": "https://h:9090/api/v1/x"}},
            {"nodes": {"a": "https://user@h:9090"}},
            {"nodes": {"a": "https://h:9090?x=1"}},
            {"extra": 1},
        ]
        for over in bad:
            with self.subTest(over=over), self.assertRaises(relay.RelayError):
                relay.validate(cfg(**over))


class CredentialTests(unittest.TestCase):
    def test_systemd_credential(self):
        with tempfile.TemporaryDirectory() as d:
            put_cred(d, KEY + "\n")
            self.assertEqual(relay.load_key(("systemd_credential", "observer-key"), {"CREDENTIALS_DIRECTORY": d}), KEY)

    def test_missing_directory_or_bad_value(self):
        with self.assertRaises(relay.RelayError):
            relay.load_key(("systemd_credential", "observer-key"), {})
        with tempfile.TemporaryDirectory() as d:
            put_cred(d, "short")
            with self.assertRaises(relay.RelayError):
                relay.load_key(("systemd_credential", "observer-key"), {"CREDENTIALS_DIRECTORY": d})
            put_cred(d, "a" * 30 + " " + "b" * 10)
            with self.assertRaises(relay.RelayError):
                relay.load_key(("systemd_credential", "observer-key"), {"CREDENTIALS_DIRECTORY": d})

    def test_windows_source_off_windows_and_undecodable_file_are_clean_errors(self):
        with self.assertRaises(relay.RelayError):
            relay.load_key(("windows_target", "x"), {}, platform="linux")
        with tempfile.TemporaryDirectory() as d:
            put_cred(d, b"\xff\xfe" + b"\x00" * 40)
            with self.assertRaises(relay.RelayError):
                relay.load_key(("systemd_credential", "observer-key"), {"CREDENTIALS_DIRECTORY": d})

    @unittest.skipUnless(sys.platform == "win32", "Windows Credential Manager")
    def test_missing_windows_credential_is_an_error(self):
        with self.assertRaises(relay.RelayError):
            relay.read_windows_credential("cfgms-scrape-relay-test-no-such-target")


def serve(handler_cls, ssl_ctx=None):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    if ssl_ctx:
        srv.socket = ssl_ctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def get(port, path, method="GET"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path)
    r = c.getresponse()
    return r.status, r.read()


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def fetch(url):
            self.calls.append(url)
            return 200, "text/plain; version=0.0.4", b"cfgms_up 1\n"
        self.srv = serve(relay.make_handler({"ctrl-a": "https://n-a:9090"}, fetch, log=io.StringIO()))
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_known_node_is_relayed(self):
        self.assertEqual(get(self.port, "/scrape/ctrl-a"), (200, b"cfgms_up 1\n"))
        self.assertEqual(self.calls, ["https://n-a:9090"])

    def test_everything_else_is_refused_without_an_upstream_call(self):
        for path in ("/scrape/ctrl-b", "/scrape/ctrl-a/../x", "/metrics", "/scrape/", "/scrape/ctrl-a?x=1"):
            with self.subTest(path=path):
                self.assertEqual(get(self.port, path)[0], 404)
        self.assertEqual(get(self.port, "/scrape/ctrl-a", method="POST")[0], 405)
        self.assertEqual(self.calls, [])

    def test_slot_is_released_after_each_scrape(self):
        srv = serve(relay.make_handler({"ctrl-a": "https://n-a:9090"}, lambda u: (200, "text/plain", b"ok\n"),
                                       log=io.StringIO(), max_concurrent=1))
        port = srv.server_address[1]
        try:
            self.assertEqual([get(port, "/scrape/ctrl-a")[0] for _ in range(3)], [200, 200, 200])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_concurrent_scrapes_are_capped(self):
        gate = threading.Event()

        def slow(url):
            gate.wait(5)
            return 200, "text/plain", b"ok\n"
        srv = serve(relay.make_handler({"ctrl-a": "https://n-a:9090"}, slow, log=io.StringIO(), max_concurrent=1))
        port = srv.server_address[1]
        try:
            first = threading.Thread(target=get, args=(port, "/scrape/ctrl-a"))
            first.start()
            time.sleep(0.3)
            self.assertEqual(get(port, "/scrape/ctrl-a")[0], 503)
            gate.set()
            first.join(5)
        finally:
            srv.shutdown()
            srv.server_close()


def make_pki(d, san="IP:127.0.0.1"):
    """CA plus a server certificate for `san`, generated with the openssl CLI."""
    def run(*a):
        subprocess.run([OPENSSL, *a], check=True, capture_output=True, cwd=d)
    # Python 3.13+ verifies in X.509 strict mode, so both certificates carry the
    # extensions a real CA and leaf would: CA constraints, key usage, key identifiers.
    Path(d, "ca.cnf").write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=v3_ca\n[dn]\n"
        "[v3_ca]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier=hash\n")
    Path(d, "san.cnf").write_text(
        f"subjectAltName={san}\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
    run("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "1",
        "-config", "ca.cnf", "-subj", "/CN=relay-test-ca", "-keyout", "ca.key", "-out", "ca.crt")
    run("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
        "-subj", "/CN=127.0.0.1", "-keyout", "srv.key", "-out", "srv.csr")
    run("x509", "-req", "-in", "srv.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
        "-days", "1", "-extfile", "san.cnf", "-out", "srv.crt")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(os.path.join(d, "srv.crt"), os.path.join(d, "srv.key"))
    return os.path.join(d, "ca.crt"), ctx


@unittest.skipUnless(OPENSSL, "openssl not installed")
class UpstreamTests(unittest.TestCase):
    """make_fetch against real HTTPS upstreams on loopback."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ca, self.ctx = make_pki(self.tmp.name)
        self.seen = []
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.shutdown()
            s.server_close()
        self.tmp.cleanup()

    def upstream(self, behaviour):
        seen = self.seen

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen.append((self.server.server_address[1], self.path, self.headers.get("X-API-Key")))
                status, headers, body = behaviour(self)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                if callable(body):  # the test writes the body (and any length header) itself
                    body(self)
                    return
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        s = serve(H, self.ctx)
        self.servers.append(s)
        return s.server_address[1]

    def test_fetch_sends_the_key_to_the_signals_path_only(self):
        port = self.upstream(lambda h: (200, {"Content-Type": "text/plain"}, b"cfgms_up 1\n"))
        status, _, body = relay.make_fetch(self.ca, KEY)(f"https://127.0.0.1:{port}")
        self.assertEqual((status, body), (200, b"cfgms_up 1\n"))
        self.assertEqual(self.seen, [(port, relay.SIGNALS_PATH, KEY)])

    def test_redirect_is_not_followed_and_the_key_goes_nowhere_else(self):
        trap = self.upstream(lambda h: (200, {}, b"trap"))
        port = self.upstream(lambda h: (302, {"Location": f"https://127.0.0.1:{trap}/steal"}, b""))
        status, _, _ = relay.make_fetch(self.ca, KEY)(f"https://127.0.0.1:{port}")
        self.assertEqual(status, 302)
        self.assertEqual([s[0] for s in self.seen], [port])

    def test_upstream_refusal_passes_status_but_not_body(self):
        port = self.upstream(lambda h: (403, {"Content-Type": "application/json"}, b'{"error":"detail"}'))
        status, _, body = relay.make_fetch(self.ca, KEY)(f"https://127.0.0.1:{port}")
        self.assertEqual(status, 403)
        self.assertNotIn(b"detail", body)

    def test_untrusted_certificate_is_refused(self):
        port = self.upstream(lambda h: (200, {}, b"x"))
        other = tempfile.TemporaryDirectory()
        try:
            other_ca, _ = make_pki(other.name)
            status, _, body = relay.make_fetch(other_ca, KEY)(f"https://127.0.0.1:{port}")
        finally:
            other.cleanup()
        self.assertEqual(status, 502)
        self.assertEqual(self.seen, [])  # the TLS handshake failed, so no request (and no key) arrived

    def test_wrong_hostname_certificate_is_refused(self):
        other = tempfile.TemporaryDirectory()
        try:
            ca, ctx = make_pki(other.name, san="DNS:not-this-host.example")
            self.ctx = ctx
            port = self.upstream(lambda h: (200, {}, b"x"))
            status, _, body = relay.make_fetch(ca, KEY)(f"https://127.0.0.1:{port}")
        finally:
            other.cleanup()
        self.assertEqual(status, 502)
        self.assertIn(b"SSLCertVerificationError", body)
        self.assertEqual(self.seen, [])

    def test_default_trust_store_is_not_consulted(self):
        # A CA the platform's default verify paths would trust (SSL_CERT_FILE is what
        # load_default_certs / set_default_verify_paths read) signs the upstream; only
        # the pinned CA may be trusted, so the scrape must fail.
        other = tempfile.TemporaryDirectory()
        old = os.environ.get("SSL_CERT_FILE")
        try:
            system_ca, ctx = make_pki(other.name)
            self.ctx = ctx
            port = self.upstream(lambda h: (200, {}, b"x"))
            os.environ["SSL_CERT_FILE"] = system_ca
            status, _, _ = relay.make_fetch(self.ca, KEY)(f"https://127.0.0.1:{port}")
        finally:
            if old is None:
                os.environ.pop("SSL_CERT_FILE", None)
            else:
                os.environ["SSL_CERT_FILE"] = old
            other.cleanup()
        self.assertEqual(status, 502)
        self.assertEqual(self.seen, [])

    def test_context_trusts_only_the_pinned_ca_and_checks_hostnames(self):
        ctx = relay.make_context(self.ca)
        self.assertEqual(len(ctx.get_ca_certs()), 1)  # no system store next to the pin
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_oversized_body_is_refused(self):
        port = self.upstream(lambda h: (200, {}, b"x" * 5000))
        status, _, body = relay.make_fetch(self.ca, KEY, max_body=4096)(f"https://127.0.0.1:{port}")
        self.assertEqual((status, body), (502, b"upstream response too large\n"))

    def test_truncated_body_is_refused(self):
        def short(h):
            h.send_header("Content-Length", "1000")
            h.end_headers()
            h.wfile.write(b"cfgms_up 1\n")
            h.wfile.flush()
            h.close_connection = True
        port = self.upstream(lambda h: (200, {}, short))
        status, _, body = relay.make_fetch(self.ca, KEY, timeout=5)(f"https://127.0.0.1:{port}")
        self.assertEqual((status, body), (502, b"upstream response truncated\n"))

    def test_dripping_upstream_is_bounded_by_the_scrape_deadline(self):
        def drip(h):
            h.end_headers()
            for _ in range(20):
                h.wfile.write(b"x")
                h.wfile.flush()
                time.sleep(0.2)
        port = self.upstream(lambda h: (200, {}, drip))
        t0 = time.monotonic()
        status, _, _ = relay.make_fetch(self.ca, KEY, timeout=1)(f"https://127.0.0.1:{port}")
        self.assertEqual(status, 504)
        self.assertLess(time.monotonic() - t0, 3)

    def test_reads_spaced_just_under_the_timeout_still_end_at_the_deadline(self):
        # Each gap (1.5 s) is shorter than the 2 s timeout, so a per-read socket timeout
        # alone would let the third read run to about 3 s; limiting each read to the
        # time left ends the scrape at the 2 s deadline.
        def spaced(h):
            h.end_headers()
            for _ in range(4):
                h.wfile.write(b"x")
                h.wfile.flush()
                time.sleep(1.5)
        port = self.upstream(lambda h: (200, {}, spaced))
        t0 = time.monotonic()
        status, _, _ = relay.make_fetch(self.ca, KEY, timeout=2)(f"https://127.0.0.1:{port}")
        self.assertEqual(status, 504)
        self.assertLess(time.monotonic() - t0, 2.6)

    def test_upstream_content_type_is_never_passed_through(self):
        port = self.upstream(lambda h: (200, {"Content-Type": "text/html"}, b"cfgms_up 1\n"))
        _, ctype, _ = relay.make_fetch(self.ca, KEY)(f"https://127.0.0.1:{port}")
        self.assertEqual(ctype, relay.PROM_TEXT)

    def test_environment_proxy_is_ignored(self):
        port = self.upstream(lambda h: (200, {}, b"cfgms_up 1\n"))
        old = {k: os.environ.get(k) for k in ("https_proxy", "HTTPS_PROXY", "no_proxy", "NO_PROXY")}
        os.environ["https_proxy"] = os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"
        os.environ.pop("no_proxy", None)
        os.environ.pop("NO_PROXY", None)
        try:
            status, _, _ = relay.make_fetch(self.ca, KEY)(f"https://127.0.0.1:{port}")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(status, 200)

    def test_check_reports_each_node(self):
        port = self.upstream(lambda h: (200, {}, b"cfgms_up 1\n"))
        out = io.StringIO()
        c = {"nodes": {"ctrl-a": f"https://127.0.0.1:{port}", "ctrl-b": "https://127.0.0.1:1"}}
        ok = relay.check(c, relay.make_fetch(self.ca, KEY, timeout=3), out=out)
        self.assertFalse(ok)
        self.assertIn("ctrl-a: 200 (11 bytes)", out.getvalue())
        self.assertIn("ctrl-b: 502", out.getvalue())
        self.assertNotIn(KEY, out.getvalue())


if __name__ == "__main__":
    unittest.main()
