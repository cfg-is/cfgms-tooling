#!/usr/bin/env python3
"""Loopback scrape relay for a test cell's controller signals (cfg-is/cfgms#5979, #5981).

The controllers serve their service-level signals on the private metrics listener
(GET /api/v1/health/metrics/prometheus, permission monitoring:read-metrics). The
observer credential that reads them must never sit in cleartext on disk, so it cannot
go into a Prometheus configuration or credentials file. This relay holds it in memory
instead:

  Prometheus --http--> 127.0.0.1:<port>/scrape/<node> --https + observer key--> <node>:9090

- It binds a loopback address only and refuses any other bind address.
- It reads the credential once at start-up, from the Windows Credential Manager (a
  generic credential by target name) or from a file in $CREDENTIALS_DIRECTORY (for
  example a systemd LoadCredentialEncrypted= unit), and keeps it in memory only.
- It answers GET /scrape/<node> for the nodes in its configuration and nothing else,
  forwards to that node's fixed signals path with the controller CA pinned, refuses
  redirects (so the key is never sent elsewhere), and returns the upstream status
  and body. The key never appears in a response, a log line or argv.

Configuration (JSON, on the harness host):

  {
    "listen": "127.0.0.1:9187",
    "controller_ca": "/etc/cfgms-testcell/controller-ca.crt",
    "credential": {"windows_target": "cfgms-lab-observer-credential"}
                  or {"systemd_credential": "observer-key"},
    "nodes": {"ctrl-a": "https://<node-a>:9090", "ctrl-b": "https://<node-b>:9090"}
  }

Prometheus scrapes it like this (one target per node; prometheus.example.yml):

  - job_name: cfgms-controller
    metrics_path: /scrape/ctrl-a     # per target, via relabelling
    static_configs: [{targets: ["127.0.0.1:9187"], labels: {node: ctrl-a}}]

Usage: scrape_relay.py --config FILE [--check]
  --check  load the configuration and credential, scrape every node once, report the
           status and size per node, and exit (0 when every node answered 200).
Exit codes: 0 ok, 1 a node failed (--check) or the relay stopped on an error, 2 usage
or configuration error.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SIGNALS_PATH = "/api/v1/health/metrics/prometheus"
NODE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
CRED_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_BODY = 32 * 1024 * 1024
UPSTREAM_TIMEOUT = 20


class RelayError(Exception):
    pass


def load_config(path):
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise RelayError(f"cannot read configuration {path}: {e}") from e
    return validate(doc)


def validate(doc):
    if not isinstance(doc, dict):
        raise RelayError("configuration must be a JSON object")
    unknown = set(doc) - {"listen", "controller_ca", "credential", "nodes"}
    if unknown:
        raise RelayError(f"unknown configuration keys: {', '.join(sorted(unknown))}")
    host, _, port = str(doc.get("listen", "")).rpartition(":")
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
        port = int(port)
    except ValueError as e:
        raise RelayError("listen must be <loopback-ip>:<port>") from e
    if not ip.is_loopback:
        raise RelayError("listen must be a loopback address; the relay never binds another interface")
    if not 1024 <= port <= 65535:
        raise RelayError("listen port must be 1024-65535")
    ca = doc.get("controller_ca")
    if not isinstance(ca, str) or not ca:
        raise RelayError("controller_ca must be the path of the controller CA certificate")
    cred = doc.get("credential")
    if not isinstance(cred, dict) or len(cred) != 1:
        raise RelayError("credential must name exactly one of windows_target or systemd_credential")
    (kind, name), = cred.items()
    if kind not in ("windows_target", "systemd_credential") or not isinstance(name, str) or not CRED_NAME_RE.match(name):
        raise RelayError("credential must be {\"windows_target\": NAME} or {\"systemd_credential\": NAME}")
    nodes = doc.get("nodes")
    if not isinstance(nodes, dict) or not nodes:
        raise RelayError("nodes must map node names to https://host:port URLs")
    clean = {}
    for node, url in nodes.items():
        if not NODE_RE.match(str(node)):
            raise RelayError(f"node name {node!r} must be lowercase letters, digits and hyphens")
        u = urllib.parse.urlparse(str(url))
        if u.scheme != "https" or not u.hostname or u.path not in ("", "/") or u.query or u.fragment or u.username:
            raise RelayError(f"node {node}: URL must be https://host:port with no path, query or user")
        clean[node] = f"https://{u.netloc}"
    return {"listen": (str(ip), port), "controller_ca": ca, "credential": (kind, name), "nodes": clean}


def read_windows_credential(target):
    """The blob of a generic Windows credential, as text. Windows only."""
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    p = ctypes.POINTER(CREDENTIAL)()
    if not advapi.CredReadW(target, 1, 0, ctypes.byref(p)):
        raise RelayError(f"credential {target!r} not found in the Windows Credential Manager "
                         f"(error {ctypes.get_last_error()})")
    try:
        c = p.contents
        raw = bytes(c.CredentialBlob[:c.CredentialBlobSize])
    finally:
        advapi.CredFree(p)
    return raw.decode("utf-16-le")


def read_systemd_credential(name, env=os.environ):
    d = env.get("CREDENTIALS_DIRECTORY")
    if not d:
        raise RelayError("CREDENTIALS_DIRECTORY is not set; run the relay from a unit with LoadCredentialEncrypted=")
    try:
        with open(os.path.join(d, name), encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        raise RelayError(f"cannot read credential {name!r}: {e.strerror or e}") from e


def load_key(cred, env=os.environ):
    kind, name = cred
    key = read_windows_credential(name) if kind == "windows_target" else read_systemd_credential(name, env)
    key = key.strip()
    if len(key) < 20 or any(c.isspace() for c in key):
        raise RelayError("the credential does not look like an API key")
    return key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # never follow: the key would go to the new location


def make_fetch(ca_path, key, timeout=UPSTREAM_TIMEOUT):
    """fetch(base_url) -> (status, content_type, body) for the node's signals path."""
    ctx = ssl.create_default_context(cafile=ca_path)
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _NoRedirect())

    def fetch(base_url):
        req = urllib.request.Request(base_url + SIGNALS_PATH, headers={"X-API-Key": key, "Accept": "text/plain"})
        try:
            with opener.open(req, timeout=timeout) as r:
                body = r.read(MAX_BODY + 1)
                if len(body) > MAX_BODY:
                    return 502, "text/plain", b"upstream response too large\n"
                return r.status, r.headers.get("Content-Type", "text/plain"), body
        except urllib.error.HTTPError as e:
            # Upstream refusals pass through by status only; the body is not relayed.
            e.close()
            return e.code, "text/plain", f"upstream answered {e.code}\n".encode()
        except (urllib.error.URLError, OSError, ssl.SSLError) as e:
            reason = getattr(e, "reason", e)
            return 502, "text/plain", f"upstream unreachable: {type(reason).__name__}\n".encode()

    return fetch


def make_handler(nodes, fetch, log=sys.stderr):
    class Handler(BaseHTTPRequestHandler):
        server_version = "cfgms-scrape-relay"
        sys_version = ""

        def do_GET(self):  # noqa: N802
            m = re.fullmatch(r"/scrape/([a-z0-9][a-z0-9-]{0,31})", self.path)
            if not m or m.group(1) not in nodes:
                self._send(404, "text/plain", b"not found\n")
                return
            status, ctype, body = fetch(nodes[m.group(1)])
            self._send(status, ctype, body)

        def do_POST(self):  # noqa: N802
            self._send(405, "text/plain", b"method not allowed\n")

        do_PUT = do_DELETE = do_PATCH = do_POST

        def _send(self, status, ctype, body):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            # Request line and status only; the relay never sees the key in a request.
            print(f"scrape-relay: {self.address_string()} {fmt % args}", file=log)

    return Handler


def make_server(listen, handler):
    """A threading HTTP server on the (loopback) listen address, IPv4 or IPv6."""
    cls = ThreadingHTTPServer
    if ":" in listen[0]:
        import socket

        class _V6(ThreadingHTTPServer):
            address_family = socket.AF_INET6
        cls = _V6
    return cls(listen, handler)


def check(cfg, fetch, out=sys.stdout):
    ok = True
    for node, url in sorted(cfg["nodes"].items()):
        status, _, body = fetch(url)
        print(f"{node}: {status} ({len(body)} bytes)", file=out)
        ok = ok and status == 200
    return ok


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
        fetch = make_fetch(cfg["controller_ca"], load_key(cfg["credential"]))
    except RelayError as e:
        print(f"scrape-relay: {e}", file=sys.stderr)
        return 2
    if args.check:
        return 0 if check(cfg, fetch) else 1
    srv = make_server(cfg["listen"], make_handler(cfg["nodes"], fetch))
    print(f"scrape-relay: listening on {cfg['listen'][0]}:{cfg['listen'][1]} for {len(cfg['nodes'])} node(s)",
          file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        srv.server_close()
    return 1


if __name__ == "__main__":
    sys.exit(main())
