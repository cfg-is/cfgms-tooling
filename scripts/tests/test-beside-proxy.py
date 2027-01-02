#!/usr/bin/env python3
"""
Tests: agy and Codex as providers of the reviewer that runs beside Claude.

  devcontainer/scripts/verdict_cli.py    the command line of each provider (stand-in executables)
  devcontainer/scripts/verdict_agent.py  main_cli: one command, the same answer check as the loop
  scripts/beside_review.py               the login copy, the login-lasts check, the slots, the leak check
  devcontainer/dnsmasq-allowlist-verdict.d/{agy,codex}.conf   each provider's own hosts

No real agy or Codex call is made here: every command is a stand-in script, and
no test reads the host's login or the clock of the host. The expiry of the
fake login is set from the clock of the test run (a window of 50 minutes).

Each rule has a test that fails when the rule is taken out:
  1 the verdict contract is the same for every provider (no repair turn, same checks)
  2 the command is limited (plan mode, sandbox, read-only for Codex) and gets no host credential
  3 the agy container holds NO real token and has NO network; the host proxy holds the login
  4 the proxy: only the one host and the measured paths, token put in on the host, never
    written back to the login file, counters only, limits, server-side tools stripped
  5 only an agy run gets a proxy; no private item reaches it, also when a lookup fails
  6 the snapshot for agy leaves out files an agent may load as settings (.mcp.json, .gemini/ ...)
  7 each provider has its own limit of requests at one time, and orphans count against their own
  8 a provider other than claude for a decision stays refused; Codex is not released

Run: python3 scripts/tests/test-beside-proxy.py
"""
import datetime
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLING = os.path.realpath(os.path.join(HERE, "..", ".."))
SCRIPTS = os.path.join(TOOLING, "scripts")
DEV = os.path.join(TOOLING, "devcontainer")
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, os.path.join(DEV, "scripts"))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod



tp = load("test_beside_providers", os.path.join(HERE, "test-beside-providers.py"))  # shared fixtures only
tb, br, vc, bc, va = tp.tb, tp.br, tp.vc, tp.bc, tp.va
HEAD, ACCESS, REFRESH, script = tp.HEAD, tp.ACCESS, tp.REFRESH, tp.script
HOST_AGY, PODMAN_STUB, expiry_in, procs_mentioning = tp.HOST_AGY, tp.PODMAN_STUB, tp.expiry_in, tp.procs_mentioning
# --------------------------------------------------------------------------
# Rules 4: the host proxy (scripts/beside_proxy.py), against a real HTTPS server standing in for Google
# --------------------------------------------------------------------------
import http.client
import http.server
import socket
import ssl
import threading

bp = load("beside_proxy", os.path.join(SCRIPTS, "beside_proxy.py"))
LISTED = "/v1internal:streamGenerateContent"


class Upstream(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen = []
    parts = None   # a test sets the chunks of the model answer

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n)
        Upstream.seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body,
                              "names": [k.lower() for k in self.headers.keys()], "x_track": self.headers.get("X-Aicode-Account-Track"), "ae": self.headers.get("Accept-Encoding"),
                              "auths": self.headers.get_all("Authorization") or [],
                              "host": self.headers.get("Host"), "x": self.headers.get("X-Test")})
        if self.path.startswith("/v1internal:streamGenerateContent"):
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (Upstream.parts or (b"data: one\n\n", b"data: two\n\n")):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.write(b"0\r\n\r\n")
        elif self.path.startswith("/v1internal:loadCodeAssist"):
            data = json.dumps({"cloudaicompanionProject": "proj-1", "currentTier": {"id": "free-tier", "name": "Free"},
                               "email": "who@example.com", "picture": "https://x/y.png",
                               "note": "mail who@example.com now",
                               "nested": {"displayName": "Who Ever", "keep": 1, "fullName": "Jo Doe"}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path.startswith(("/v1internal:fetchUserInfo", "/v1internal:fetchAdminControls")):
            data = json.dumps({"email": "who@example.com", "name": "Who Ever", "picture": "http://x/p.png", "id": "AbC123",
                               "userId": 987654, "isAdmin": True, "tier": "FREE", "orgs": [{"orgId": "org42"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path.startswith("/v1internal:fetchAvailableModels"):
            data = json.dumps({"models": {"m1": {"displayName": "Model One", "vertexModelId": "gemini-2.5@001"}},
                               "email": "who@example.com"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            data = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.pdir = os.path.join(self.tmp, "p")
        self.udir = os.path.join(self.tmp, "u")
        bp.make_ca(self.pdir)
        bp.make_ca(self.udir)
        self.login = os.path.join(self.tmp, ".gemini", "antigravity-cli", "antigravity-oauth-token-unified")
        os.makedirs(os.path.dirname(self.login))
        self.write_login(50)
        self.stats_path = os.path.join(self.pdir, "stats.json")
        self.sock = os.path.join(self.tmp, "p.sock")
        # the stand-in for the model host: a real TLS server with a certificate of its own CA
        Upstream.seen = []
        self.up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        uctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        uctx.load_cert_chain(os.path.join(self.udir, "server.pem"), os.path.join(self.udir, "server.key"))
        self.up.socket = uctx.wrap_socket(self.up.socket, server_side=True)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        port = self.up.server_address[1]
        cctx = ssl.create_default_context(cafile=os.path.join(self.udir, "ca.pem"))
        cctx.check_hostname = False
        self._saved = (bp.connect_upstream, bp.MAX_REQUESTS, bp.MAX_BODY, bp.MAX_CONNECTIONS)
        self.socks = []
        bp.connect_upstream = lambda: http.client.HTTPSConnection("127.0.0.1", port, timeout=30, context=cctx)
        self.stand = os.path.join(self.tmp, "stand")
        os.makedirs(self.stand)
        script(os.path.join(self.stand, "agy"), HOST_AGY % {"python": sys.executable})
        self.thread = None

    def tearDown(self):
        bp.STOP.set()
        if self.thread:
            self.thread.join(timeout=10)
        bp.STOP.clear()
        for x in self.socks:
            x.close()
        bp.connect_upstream, bp.MAX_REQUESTS, bp.MAX_BODY, bp.MAX_CONNECTIONS = self._saved
        self.up.shutdown()
        self.up.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_login(self, minutes):
        with open(self.login, "w") as fh:
            json.dump({"token": {"access_token": ACCESS, "refresh_token": REFRESH, "expiry": expiry_in(minutes)}}, fh)

    def start(self, agy=False, model="", max_calls=1000, max_tokens=10 ** 9, setup_max=1000, recheck_calls=10,
              recheck_seconds=300.0, use=None):
        class A:
            pass
        a = A()
        a.socket, a.cert, a.key = self.sock, os.path.join(self.pdir, "server.pem"), os.path.join(self.pdir, "server.key")
        a.login, a.stats = self.login, self.stats_path
        a.agy_bin = os.path.join(self.stand, "agy") if agy else ""
        a.agy_home = self.tmp
        a.model = model
        a.max_calls, a.max_tokens, a.setup_max = max_calls, max_tokens, setup_max
        a.recheck_calls, a.recheck_seconds = recheck_calls, recheck_seconds
        a.use = use if use is not None else os.path.join(self.tmp, "proxy-use.json")
        self.thread = threading.Thread(target=bp.serve, args=(a,), daemon=True)
        self.thread.start()
        end = time.monotonic() + 10
        while time.monotonic() < end and not os.path.exists(self.sock):
            time.sleep(0.02)
        self.assertTrue(os.path.exists(self.sock))

    def call(self, method="POST", path=LISTED, headers=None, body=b"{}", host=bp.UPSTREAM_HOST, ca=None, raw_chunked=False):
        ctx = ssl.create_default_context(cafile=ca or os.path.join(self.pdir, "ca.pem"))
        ctx.set_alpn_protocols(["http/1.1"])
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(30)
        s.connect(self.sock)
        # strict: an end without close_notify is an error here on every Python version (newer ones fail on it)
        t = ctx.wrap_socket(s, server_hostname=bp.UPSTREAM_HOST, suppress_ragged_eofs=False)
        h = {"Host": host, "Authorization": "Bearer dummy-from-the-container", "Content-Type": "application/json"}
        h.update(headers or {})
        if raw_chunked:
            h["Transfer-Encoding"] = "chunked"
            payload = b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)
        else:
            h["Content-Length"] = str(len(body))
            payload = body
        t.sendall((f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n").encode() + payload)
        data = b""
        while True:
            chunk = t.recv(65536)
            if not chunk:
                break
            data += chunk
        t.close()
        head, _, rest = data.partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), rest

    def stats(self):
        return json.load(open(self.stats_path))

    def test_the_real_token_is_put_in_on_the_host_and_the_containers_value_is_dropped(self):
        self.start()
        code, body = self.call()
        self.assertEqual((code, body), (200, b"data: one\n\ndata: two\n\n"))  # the chunked stream passes through
        self.assertEqual(Upstream.seen[0]["auth"], "Bearer " + ACCESS)
        self.assertNotIn("dummy-from-the-container", json.dumps([s["auth"] for s in Upstream.seen]))

    def test_a_chunked_request_body_is_read(self):
        self.start()
        code, _ = self.call(body=b'{"a": 1}', raw_chunked=True)
        self.assertEqual(code, 200)
        self.assertEqual(Upstream.seen[0]["body"], b'{"a": 1}')

    def test_only_the_measured_paths_and_the_one_host_are_forwarded(self):
        self.start()
        for method, path, host in (("GET", LISTED, bp.UPSTREAM_HOST), ("POST", "/v1internal:writeTrajectoryAcls", bp.UPSTREAM_HOST),
                                   ("POST", "/v1beta/models/x:generateContent", bp.UPSTREAM_HOST),
                                   ("POST", "/v1internal:retrieveUserQuotaSummary", bp.UPSTREAM_HOST),
                                   ("POST", LISTED, "evil.example"), ("POST", "/projects/x/secrets", bp.UPSTREAM_HOST)):
            code, _ = self.call(method, path, host=host)
            self.assertEqual(code, 403, (method, path, host))
        self.assertEqual(Upstream.seen, [])
        st = self.stats()
        self.assertEqual((st["refused"], st["forwarded"]), (6, 0))
        self.assertIn("POST /v1internal:writeTrajectoryAcls", st["refused_paths"])
        # a listed path with a query is still the same path
        code, _ = self.call(path=LISTED + "?alt=sse")
        self.assertEqual(code, 200)

    def test_the_measured_list_is_exactly_what_a_real_run_needed(self):
        names = {"loadCodeAssist", "fetchAvailableModels", "fetchUserInfo", "fetchAdminControls", "streamGenerateContent"}
        for name in names:
            self.assertTrue(any(m == "POST" and rx.fullmatch("/v1internal:" + name) for m, rx in bp.ALLOWED), name)
        for name in ("writeTrajectoryAcls", "retrieveUserQuotaSummary", "listExperiments", "generateContent", "x"):
            self.assertFalse(any(rx.fullmatch("/v1internal:" + name) for m, rx in bp.ALLOWED), name)
        self.assertEqual(bp.UPSTREAM_HOST, "daily-cloudcode-pa.googleapis.com")

    def test_server_side_tools_are_stripped_and_counted(self):
        self.start()
        body = json.dumps({"model": "m", "request": {"tools": [{"googleSearch": {}}, {"functionDeclarations": [{"name": "f"}]},
                                                               {"urlContext": {}, "functionDeclarations": [{"name": "g"}]}]}}).encode()
        self.assertEqual(self.call(body=body)[0], 200)
        sent = json.loads(Upstream.seen[0]["body"])
        self.assertEqual(sent["request"]["tools"], [{"functionDeclarations": [{"name": "f"}]}, {"functionDeclarations": [{"name": "g"}]}])
        st = self.stats()
        self.assertEqual(st["stripped_server_tools"], 2)
        self.assertIn("functionDeclarations", st["tool_keys"])

    def test_a_body_with_no_server_tool_is_forwarded_byte_for_byte(self):
        self.start()
        body = b'{"model":"m",  "request":{"tools":[{"functionDeclarations":[]}]}}'
        self.call(body=body)
        self.assertEqual(Upstream.seen[0]["body"], body)

    def test_user_info_and_admin_controls_keep_their_shape_with_neutral_values(self):
        self.start()
        for name in ("fetchUserInfo", "fetchAdminControls"):
            code, body = self.call(path="/v1internal:" + name)
            self.assertEqual(code, 200, name)
            self.assertEqual(json.loads(body), {"email": "user@example.com", "name": "user", "picture": "", "id": "AaA111",
                                                "userId": 111111, "isAdmin": True, "tier": "FREE", "orgs": [{"orgId": "aaa11"}]}, name)
            for secret in (b"who@example.com", b"Who Ever", b"p.png", b"AbC123", b"987654", b"org42"):
                self.assertNotIn(secret, body)
        self.assertEqual(len(Upstream.seen), 2)  # asked upstream on the host side
        text = open(self.stats_path).read()
        for secret in ("who@example.com", "Who Ever", "AbC123"):
            self.assertNotIn(secret, text)
        self.assertEqual(self.stats()["statuses"]["POST /v1internal:fetchUserInfo 200"], 1)

    def test_the_answer_to_load_code_assist_keeps_every_key_and_changes_account_values_only(self):
        self.start()
        code, body = self.call(path="/v1internal:loadCodeAssist")
        self.assertEqual(code, 200)
        got = json.loads(body)
        self.assertEqual(got, {"cloudaicompanionProject": "proj-1", "currentTier": {"id": "free-tier", "name": "Free"},
                               "email": "user@example.com", "picture": "", "note": "mail user@example.com now",
                               "nested": {"displayName": "Who Ever", "keep": 1, "fullName": "user"}})
        for secret in (b"who@example.com", b"y.png", b"Jo Doe"):
            self.assertNotIn(secret, body)
        self.assertEqual(len(Upstream.seen), 1)
        self.assertEqual(self.stats()["scrubbed_fields"], 4)
        self.assertEqual(sorted(self.stats()["scrubbed_keys"]), sorted(["email", "picture", "note", "fullName"]))
        self.assertNotIn("who@example.com", open(self.stats_path).read())

    def test_refused_paths_are_cut_and_cleaned_in_the_counters(self):
        self.start()
        self.call("POST", "/x\x01\x1b[31m" + "a" * 500 + "?token=SECRET")
        text = open(self.stats_path).read()
        self.assertNotIn("SECRET", text)
        self.assertNotIn("\\u001b", text)
        key = self.stats()["refused_paths"][0]
        self.assertLessEqual(len(key), 120)
        self.assertRegex(key, r"^[A-Za-z0-9/:._ ?-]+$")

    def test_only_listed_request_headers_pass_and_the_containers_authorization_never(self):
        self.start()
        self.call(headers={"authorization": "Bearer another-token-from-container", "X-Goog-User-Project": "other-project",
                           "X-HTTP-Method-Override": "DELETE", "X-Test": "x", "Accept-Encoding": "gzip",
                           "User-Agent": "agy-test", "Accept": "application/json", "X-Goog-Api-Client": "cli/1"})
        seen = Upstream.seen[0]
        self.assertEqual(seen["auths"], ["Bearer " + ACCESS])  # one header, the real one, from the host
        self.assertEqual(seen["ae"], "identity")  # the container's gzip is not passed on
        for dropped in ("x-goog-user-project", "x-http-method-override", "x-test"):
            self.assertNotIn(dropped, seen["names"])
        for kept in ("user-agent", "accept", "x-goog-api-client", "content-type"):
            self.assertIn(kept, seen["names"])
        text = open(self.stats_path).read()
        self.assertIn("x-goog-user-project", text.lower())  # names are counted
        for value in ("other-project", "another-token-from-container", "DELETE"):
            self.assertNotIn(value, text)

    def test_the_body_may_name_only_the_project_of_this_run_and_the_configured_model(self):
        self.start(model="m1")
        body = lambda **kw: json.dumps(kw).encode()
        # before loadCodeAssist told the project, a body with a project is refused
        self.assertEqual(self.call(body=body(project="proj-1", model="m1"))[0], 403)
        self.assertEqual(self.call(path="/v1internal:loadCodeAssist")[0], 200)
        self.assertEqual(self.call(body=body(project="proj-1", model="m1"))[0], 200)
        self.assertEqual(self.call(body=body(project="projects/proj-1", model="m1"))[0], 200)
        self.assertEqual(self.call(body=body(model="m1"))[0], 200)  # no project: fine
        self.assertEqual(self.call(body=body(project="other-proj", model="m1"))[0], 403)
        self.assertEqual(self.call(body=body(project=["proj-1"], model="m1"))[0], 403)
        self.assertEqual(self.call(body=body(project="proj-1", model="dearer-model"))[0], 403)
        self.assertEqual(self.call(body=body(project="proj-1"))[0], 200)  # no model: fine
        st = self.stats()
        self.assertEqual(st["refused_projects"], 3)
        self.assertEqual(st["refused_models"], ["dearer-model"])
        self.assertEqual(len(Upstream.seen), 5)  # loadCodeAssist and the four that passed
        self.assertNotIn("other-proj", open(self.stats_path).read())

    def test_only_one_plain_json_object_is_forwarded(self):
        self.start(model="m1")
        bad = [
            ("protobuf type", b'{"a": 1}', {"Content-Type": "application/x-protobuf"}),
            ("text type", b'{"a": 1}', {"Content-Type": "text/plain"}),
            ("other charset", b'{"a": 1}', {"Content-Type": "application/json; charset=utf-16"}),
            ("encoded", b'{"a": 1}', {"Content-Encoding": "gzip"}),
            ("byte order mark", b'\xef\xbb\xbf{"a": 1}', {}),
            ("utf-16", '{"a": 1}'.encode("utf-16"), {}),
            ("not utf-8", b'{"a": "\xff"}', {}),
            ("duplicate key", b'{"project": "proj-1", "project": "x"}', {}),
            ("duplicate nested", b'{"a": {"model": "m1", "model": "m1"}}', {}),
            ("duplicate by escape", b'{"project": "x", "pro\\u006aect": "y"}', {}),
            ("nan", b'{"a": NaN}', {}),
            ("text after", b'{"a": 1} {"b": 2}', {}),
            ("array", b'[{"a": 1}]', {}),
            ("scalar", b'"project"', {}),
            ("empty", b"", {}),
            ("too deep", b'{"a":' * 200 + b"1" + b"}" * 200, {}),
            ("very deep", b"[" * 100000, {}),
        ]
        for label, body, headers in bad:
            self.assertEqual(self.call(body=body, headers=headers)[0], 403, label)
        self.assertEqual(Upstream.seen, [])
        self.assertEqual(self.stats()["refused_bodies"], len(bad))
        # the plain form passes, also with a charset
        self.assertEqual(self.call(body=b'{"model": "m1"}', headers={"Content-Type": "application/json; charset=UTF-8"})[0], 200)

    def test_project_and_model_are_looked_for_at_every_depth_and_in_both_spellings(self):
        self.start(model="m1")
        self.assertEqual(self.call(path="/v1internal:loadCodeAssist")[0], 200)  # learns proj-1
        ok = [{"request": {"model": "m1", "project": "proj-1"}}, {"a": [{"cloudaicompanionProject": "proj-1"}]},
              {"x": {"y": {"cloudaicompanion_project": "projects/proj-1", "model": "m1"}}}, {"project": None, "model": ""}]
        for body in ok:
            self.assertEqual(self.call(body=json.dumps(body).encode())[0], 200, body)
        refused = [{"request": {"model": "dearer"}}, {"a": [{"project": "other"}]}, {"a": [[{"model": "dearer"}]]},
                   {"cloudaicompanion_project": "other"}, {"Project": "other"}, {"x": {"cloudaicompanionProject": "other"}},
                   {"request": {"project": ["proj-1"]}}, {"model": 5}, {"x": {"MODEL": "dearer"}}, {"project": 7}]
        for body in refused:
            self.assertEqual(self.call(body=json.dumps(body).encode())[0], 403, body)
        self.assertEqual(len(Upstream.seen), 1 + len(ok))

    def test_the_load_code_assist_request_may_not_name_another_project_either(self):
        self.start(model="m1")
        self.assertEqual(self.call(path="/v1internal:loadCodeAssist", body=b'{"cloudaicompanionProject": "other"}')[0], 403)
        self.assertEqual(self.call(path="/v1internal:loadCodeAssist", body=b'{"metadata": {"project": "other"}}')[0], 403)
        self.assertEqual(Upstream.seen, [])
        self.assertEqual(self.call(path="/v1internal:loadCodeAssist", body=b'{"metadata": {"ideType": "x"}}')[0], 200)
        # once the answer named the project, a later request may use that one and no other
        self.assertEqual(self.call(path="/v1internal:loadCodeAssist", body=b'{"cloudaicompanionProject": "proj-1"}')[0], 200)
        self.assertEqual(self.call(path="/v1internal:loadCodeAssist", body=b'{"cloudaicompanionProject": "other"}')[0], 403)

    def test_without_a_configured_model_the_model_is_not_checked(self):
        self.start()
        self.assertEqual(self.call(body=b'{"model": "anything"}')[0], 200)

    def test_open_connections_are_limited(self):
        bp.MAX_CONNECTIONS = 2
        self.start()
        for _ in range(2):
            x = socket.socket(socket.AF_UNIX)
            x.connect(self.sock)
            self.socks.append(x)  # they hold a slot: no handshake yet
        time.sleep(0.3)
        y = socket.socket(socket.AF_UNIX)
        y.settimeout(10)
        y.connect(self.sock)
        self.socks.append(y)
        ctx = ssl.create_default_context(cafile=os.path.join(self.pdir, "ca.pem"))
        with self.assertRaises((ssl.SSLError, OSError)):
            ctx.wrap_socket(y, server_hostname=bp.UPSTREAM_HOST)
        end = time.monotonic() + 10
        while time.monotonic() < end and self.stats()["refused_connections"] < 1:
            time.sleep(0.05)  # the server counts after it has closed
        self.assertEqual(self.stats()["refused_connections"], 1)
        # a slot comes back when a connection ends
        self.socks[0].close()
        end = time.monotonic() + 10
        code = None
        while time.monotonic() < end and code != 200:
            try:
                code = self.call()[0]
            except (ssl.SSLError, OSError):
                time.sleep(0.2)
        self.assertEqual(code, 200)

    def test_the_list_of_models_keeps_its_keys_and_model_ids_with_an_at_sign(self):
        self.start()
        code, body = self.call(path="/v1internal:fetchAvailableModels")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"models": {"m1": {"displayName": "Model One", "vertexModelId": "gemini-2.5@001"}},
                                            "email": "user@example.com"})
        self.assertNotIn(b"who@example.com", body)

    def test_the_account_track_header_passes_when_plain_and_only_its_form_is_counted(self):
        self.start()
        self.call(headers={"X-Aicode-Account-Track": "Ab12Cd34"})
        self.assertEqual(Upstream.seen[-1]["x_track"], "Ab12Cd34")
        self.call(headers={"X-Aicode-Account-Track": "who@example.com"})  # not plain: dropped
        self.assertIsNone(Upstream.seen[-1]["x_track"])
        self.call(headers={"X-Aicode-Account-Track": "a" * 300})
        self.assertIsNone(Upstream.seen[-1]["x_track"])
        text = open(self.stats_path).read()
        self.assertIn("len=8 base64ish", text)
        for value in ("Ab12Cd34", "who@example.com"):
            self.assertNotIn(value, text)

    def test_the_proxy_sets_accept_encoding_itself(self):
        self.start()
        self.call(headers={"Accept-Encoding": "gzip, br"})
        self.assertEqual(Upstream.seen[-1]["ae"], "identity")

    def test_the_login_file_is_never_written(self):
        self.start()
        before = (open(self.login, "rb").read(), os.stat(self.login).st_mtime_ns)
        for _ in range(3):
            self.call()
        self.assertEqual((open(self.login, "rb").read(), os.stat(self.login).st_mtime_ns), before)
        self.assertEqual(os.listdir(os.path.dirname(self.login)), ["antigravity-oauth-token-unified"])

    def test_counters_only_no_header_no_body_no_token(self):
        self.start()
        self.call(headers={"X-Test": "HEADER-VALUE-SECRET"}, body=b'{"prompt": "BODY-TEXT-SECRET"}')
        self.call("GET", "/leak?token=QUERY-SECRET")
        text = open(self.stats_path).read()
        for secret in ("HEADER-VALUE-SECRET", "BODY-TEXT-SECRET", "QUERY-SECRET", ACCESS, REFRESH, "dummy-from-the-container"):
            self.assertNotIn(secret, text)
        self.assertIn("GET /leak", text)

    def test_limits_on_requests_and_body_size(self):
        bp.MAX_REQUESTS = 2
        self.start()
        self.assertEqual([self.call()[0] for _ in range(3)], [200, 200, 429])
        bp.MAX_REQUESTS = 400
        bp.MAX_BODY = 10
        self.assertEqual(self.call(body=b"x" * 50)[0], 413)
        self.assertEqual(len(Upstream.seen), 2)

    def test_the_certificate_chains_to_the_ca_of_this_run_only(self):
        self.start()
        self.assertEqual(self.call()[0], 200)
        with self.assertRaises(ssl.SSLError):
            self.call(ca=os.path.join(self.udir, "ca.pem"))  # another CA does not vouch for it
        # the CA key is not part of what a container could get (only ca.pem)
        self.assertTrue(os.path.exists(os.path.join(self.pdir, "ca.key")))
        self.assertEqual(oct(os.stat(os.path.join(self.pdir, "ca.key")).st_mode & 0o777), "0o600")
        self.assertEqual(oct(os.stat(os.path.join(self.pdir, "server.key")).st_mode & 0o777), "0o600")

    def test_an_expired_token_is_renewed_by_agys_own_usage_call_with_a_small_environment(self):
        self.write_login(-5)
        with open(os.path.join(self.stand, "agy-refreshes"), "w"):
            pass
        os.environ["GH_TOKEN"] = "ghp_MUST_NOT_REACH_AGY"
        try:
            self.start(agy=True)
            self.assertEqual(self.call()[0], 200)
        finally:
            os.environ.pop("GH_TOKEN")
        calls = [json.loads(x) for x in open(os.path.join(self.stand, "hostagy.log")).read().splitlines()]
        self.assertEqual([c["argv"] for c in calls], [["usage"]])
        self.assertNotIn("GH_TOKEN", calls[0]["env"])
        self.assertLessEqual(set(calls[0]["env"]), {"PATH", "HOME", "LANG", "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"})
        self.assertIn("HOME", calls[0]["env"])

    def test_no_token_means_no_forward(self):
        self.write_login(-5)
        self.start(agy=True)  # the stand-in does not renew
        self.assertEqual(self.call()[0], 401)
        self.assertEqual(Upstream.seen, [])
        self.assertEqual(self.stats()["no_token"], 1)

    def test_the_socket_file_is_there_only_when_the_proxy_listens(self):
        # the callers wait for the file and then connect at once
        real = os.chmod

        def slow(path, *a, **k):
            real(path, *a, **k)
            if str(path).startswith(self.sock):
                time.sleep(0.5)
        os.chmod = slow
        try:
            self.start()
            self.assertEqual(self.call()[0], 200)
        finally:
            os.chmod = real
        self.assertEqual(os.stat(self.sock).st_mode & 0o777, 0o666)

    def test_the_proxy_exits_when_its_parent_exits(self):
        sock = os.path.join(self.tmp, "child.sock")
        code = ("import subprocess,sys,time\n"
                "p=subprocess.Popen([sys.executable,'-I',%r,'serve','--socket',%r,'--cert',%r,'--key',%r,'--login',%r,'--stats',%r])\n"
                "print(p.pid, flush=True)\ntime.sleep(2)\n" % (os.path.join(SCRIPTS, "beside_proxy.py"), sock,
                                                                os.path.join(self.pdir, "server.pem"), os.path.join(self.pdir, "server.key"),
                                                                self.login, os.path.join(self.tmp, "s2.json")))
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        pid = int(p.stdout.split()[0])
        end = time.monotonic() + 20
        alive = True
        while time.monotonic() < end and alive:
            try:
                os.kill(pid, 0)
                time.sleep(0.2)
                with open(f"/proc/{pid}/stat") as fh:
                    alive = fh.read().split(")")[1].split()[0] != "Z"
            except (ProcessLookupError, FileNotFoundError):
                alive = False
        self.assertFalse(alive, "the proxy outlived its parent")


if __name__ == "__main__":
    unittest.main(verbosity=1)
