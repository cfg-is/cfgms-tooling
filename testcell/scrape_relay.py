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

Accepted limit: the relay has no client authentication, so any process or account on
the harness host can read the controllers' signals through it, though never the key
itself. It is meant for a single-purpose harness host. The signals are platform
metrics that by contract carry no tenant, steward or credential identifier as a label
value (cfgms docs/operations/service-level-signals.md), and the relay grants nothing
beyond reading them. Do not run it on a shared host. Where that is unavoidable, put a
host rule in front of the port that admits only the Prometheus account.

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
import http.client
import ipaddress
import threading
import time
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
    try:
        return raw.decode("utf-16-le")
    except UnicodeDecodeError as e:
        raise RelayError(f"credential {target!r} is not text") from e


def read_systemd_credential(name, env=os.environ):
    d = env.get("CREDENTIALS_DIRECTORY")
    if not d:
        raise RelayError("CREDENTIALS_DIRECTORY is not set; run the relay from a unit with LoadCredentialEncrypted=")
    try:
        with open(os.path.join(d, name), encoding="utf-8") as f:
            return f.read()
    except UnicodeDecodeError as e:
        raise RelayError(f"credential {name!r} is not text") from e
    except OSError as e:
        raise RelayError(f"cannot read credential {name!r}: {e.strerror or e}") from e


def load_key(cred, env=os.environ, platform=sys.platform):
    kind, name = cred
    if kind == "windows_target":
        if platform != "win32":
            raise RelayError("a windows_target credential needs the Windows Credential Manager; "
                             "use systemd_credential on this host")
        key = read_windows_credential(name)
    else:
        key = read_systemd_credential(name, env)
    key = key.strip()
    if len(key) < 20 or any(c.isspace() for c in key):
        raise RelayError("the credential does not look like an API key")
    return key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # never follow: the key would go to the new location


PROM_TEXT = "text/plain; version=0.0.4; charset=utf-8"


def make_context(ca_path):
    """TLS client context trusting the pinned controller CA and nothing else, with
    hostname checking on. (create_default_context with cafile does not load the system
    store.)"""
    ctx = ssl.create_default_context(cafile=ca_path)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if not ctx.check_hostname or ctx.verify_mode != ssl.CERT_REQUIRED:
        raise RelayError("TLS context must verify the certificate and hostname")
    return ctx


def make_fetch(ca_path, key, timeout=UPSTREAM_TIMEOUT, max_body=None):
    """fetch(base_url) -> (status, content_type, body) for the node's signals path.

    timeout is a deadline for the scrape. Connecting and reading the response headers
    use it as their socket timeout; after that, each body read gets only the time left
    before the deadline, so a slowly dripping upstream cannot hold a relay thread. A
    scrape therefore ends within about twice timeout in the worst case (a slow connect
    followed by slow headers) and within timeout once headers have arrived. A body larger than max_body,
    or shorter than its Content-Length, is answered 502 so Prometheus never ingests a
    partial or unbounded scrape. Environment proxies are ignored."""
    max_body = MAX_BODY if max_body is None else max_body
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         urllib.request.HTTPSHandler(context=make_context(ca_path)), _NoRedirect())

    def fetch(base_url):
        req = urllib.request.Request(base_url + SIGNALS_PATH, headers={"X-API-Key": key, "Accept": "text/plain"})
        deadline = time.monotonic() + timeout
        try:
            with opener.open(req, timeout=timeout) as r:
                expected = r.headers.get("Content-Length")
                chunks, size = [], 0
                sock = getattr(getattr(r.fp, "raw", None), "_sock", None)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return 504, "text/plain", b"upstream too slow\n"
                    if sock is not None:
                        try:
                            sock.settimeout(left)  # one read can never outlast the deadline
                        except OSError:
                            pass  # http.client closed it after the full body; the next read is EOF
                    try:
                        chunk = r.read1(64 * 1024)  # returns what has arrived
                    except TimeoutError:
                        return 504, "text/plain", b"upstream too slow\n"
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_body:
                        return 502, "text/plain", b"upstream response too large\n"
                    chunks.append(chunk)
                body = b"".join(chunks)
                if expected is not None and (not expected.isdigit() or int(expected) != len(body)):
                    return 502, "text/plain", b"upstream response truncated\n"
                if r.status != 200:
                    return r.status, "text/plain", f"upstream answered {r.status}\n".encode()
                return 200, PROM_TEXT, body
        except urllib.error.HTTPError as e:
            # Upstream refusals pass through by status only; the body is not relayed.
            e.close()
            return e.code, "text/plain", f"upstream answered {e.code}\n".encode()
        except http.client.IncompleteRead:
            return 502, "text/plain", b"upstream response truncated\n"
        except (urllib.error.URLError, OSError, ssl.SSLError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", e)
            return 502, "text/plain", f"upstream unreachable: {type(reason).__name__}\n".encode()

    return fetch


MAX_CONCURRENT_SCRAPES = 8


def make_handler(nodes, fetch, log=sys.stderr, max_concurrent=MAX_CONCURRENT_SCRAPES):
    slots = threading.BoundedSemaphore(max_concurrent)

    class Handler(BaseHTTPRequestHandler):
        server_version = "cfgms-scrape-relay"
        sys_version = ""

        def do_GET(self):  # noqa: N802
            m = re.fullmatch(r"/scrape/([a-z0-9][a-z0-9-]{0,31})", self.path)
            if not m or m.group(1) not in nodes:
                self._send(404, "text/plain", b"not found\n")
                return
            # Bound concurrent upstream scrapes (and their buffers); Prometheus scrapes
            # each node once per interval, so more than a few at once is abuse.
            if not slots.acquire(blocking=False):
                self._send(503, "text/plain", b"too many concurrent scrapes\n")
                return
            try:
                status, ctype, body = fetch(nodes[m.group(1)])
            finally:
                slots.release()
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
        import resource  # POSIX only: no core file can carry the in-memory key
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, ValueError, OSError):
        pass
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
