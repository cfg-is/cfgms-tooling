#!/usr/bin/env python3
"""The host-side proxy of the agy verdict container (beside_review.py starts it).

WHY. The agy login asks for the scope cloud-platform, Google serves every
*.googleapis.com API on the same addresses, and agy runs its own tools over
text written by other people. A token inside the container could therefore open
the user's cloud projects for an hour. So the container holds NO real token:
its login files hold dummy values, it has no network (`--network=none`), and
its only way out is a unix socket to this proxy.

WHAT IT DOES. It is a child of beside_review.py and listens on a unix socket in
the run's work folder. The container maps the one model host name to a
forwarder that sends bytes to the socket. TLS ends here, with a certificate of
a CA that was made for this run (the key never leaves the host and is deleted
with the work folder; the container only gets the public ca.pem). For each
request it:
  - refuses it unless host, method and path are on the list below (the
    list was measured once from a real run; a refused request is counted in
    the record, with method and path, never headers or body);
  - reads the real access token from the user's own login file at the START of
    the request, so the user's own agy can renew it; this code never writes to
    the login file;
  - sets the Authorization header to that token and forwards the request to
    the one real host over verified TLS;
  - strips server-side tools of the model (web search, URL reading, code
    execution) from a JSON request body, and counts that;
  - never logs a header or a body; it keeps counters only;
  - limits the number of requests and the size of a request body;
  - holds the run to what the host reserved for it (RunLimits): each MODEL call is counted before it goes out,
    and refused with 429 beyond the reserved calls and the reserved prompt tokens (an estimate from the size of
    the request, corrected by the usage in the answer when it can be read); the setup calls have a small limit
    of their own; and for agy the percent left of the quota is asked again on the host after every N model
    calls or M seconds, and below the floor no further model call goes out.
It exits when its parent exits.

Usage (by beside_review.py only):
  beside_proxy.py serve --socket <path> --cert <pem> --key <pem> --login <file> --stats <file> \
      --max-calls <n> --max-tokens <n> [--setup-max <n>] [--use <file>] [--recheck-calls <n>] [--recheck-seconds <n>]
  beside_proxy.py make-ca <dir>        writes ca.pem, ca.key, server.pem, server.key (mode 600)
"""
import argparse
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time

UPSTREAM_HOST = "daily-cloudcode-pa.googleapis.com"
# Method and path (without the query) a normal run needs. Measured from one
# real agy run through this proxy; everything else is refused and counted.
ALLOWED = [
    ("POST", re.compile(r"/v1internal:(loadCodeAssist|fetchAvailableModels|fetchUserInfo|fetchAdminControls|streamGenerateContent)")),
]
MAX_REQUESTS = 400
SETUP_MAX = 40   # calls that are not model calls (loadCodeAssist and so on) in one run
MODEL_CALL_PATHS = {"/v1internal:streamGenerateContent"}   # the requests that spend model quota
MAX_BODY = 16 << 20
MAX_HEADER = 64 << 10
MAX_RESPONSE = 256 << 20
# keys of a model request's tool entries that run on the provider's side
SERVER_TOOL_KEYS = ("googleSearch", "googleSearchRetrieval", "urlContext", "codeExecution", "google_search",
                     "url_context", "code_execution", "googleMaps", "fileSearch")
MIN_TOKEN_SECONDS = 20


def make_ca(directory):
    """CA and server certificate for UPSTREAM_HOST, by the openssl command. Keys mode 600."""
    d = directory
    os.makedirs(d, mode=0o700, exist_ok=True)

    def run(*args, **kw):
        subprocess.run(["openssl", *args], cwd=d, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60, **kw)

    old = os.umask(0o077)
    try:
        run("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "ca.key",
            "-out", "ca.pem", "-days", "2", "-subj", "/CN=cfgms beside run CA",
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        run("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "server.key",
            "-out", "server.csr", "-subj", f"/CN={UPSTREAM_HOST}")
        with open(os.path.join(d, "ext.cnf"), "w") as fh:
            fh.write(f"subjectAltName=DNS:{UPSTREAM_HOST}\nbasicConstraints=CA:FALSE\n"
                     "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n")
        run("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "server.pem",
            "-days", "2", "-extfile", "ext.cnf")
    finally:
        os.umask(old)
    # the server file carries the chain the client needs
    with open(os.path.join(d, "server.pem"), "ab") as out, open(os.path.join(d, "ca.pem"), "rb") as ca:
        out.write(ca.read())
    for n in ("ca.pem", "ca.key", "server.pem", "server.key"):
        os.chmod(os.path.join(d, n), 0o600)


def connect_upstream():
    """The one connection the proxy ever makes: verified TLS to the model host."""
    return http.client.HTTPSConnection(UPSTREAM_HOST, 443, timeout=600, context=ssl.create_default_context())


def read_login_token(path):
    """The real access token, or None when it is missing or runs out within a few seconds."""
    try:
        with open(path, "rb") as fh:
            data = json.loads(fh.read(1 << 20).decode("utf-8"))
        tok = data["token"]
        access = tok["access_token"]
        expiry = tok.get("expiry")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(access, str) or not access:
        return None
    left = _seconds_left(expiry)
    if left is None or left < MIN_TOKEN_SECONDS:
        return None
    return access


def _seconds_left(expiry):
    import datetime
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", expiry or "")
    if not m:
        return None
    frac = (m.group(2) or "0")[:6].ljust(6, "0")
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        when = datetime.datetime.fromisoformat(f"{m.group(1)}.{frac}{tz}")
    except ValueError:
        return None
    return (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds()


RENEW_LOCK = threading.Lock()
STOP = threading.Event()  # a test stops an in-process server with this


def ensure_token(login, agy_bin, agy_home):
    """The real access token, renewed when it is about to run out; None when it cannot be.

    agy renews its own login (the user's own tool, as always) when it is asked
    something that needs a token and the token has run out. So: wait the few
    seconds until it has, then run `agy usage` (a quota question, no model
    call) with a SMALL environment. That touches only what agy itself touches:
    ~/.gemini/antigravity-cli (its log and its own login file) and a quota
    request to Google. This code never writes the login file."""
    tok = read_login_token(login)
    if tok is not None or not agy_bin:
        return tok
    with RENEW_LOCK:
        tok = read_login_token(login)
        if tok is not None:
            return tok
        try:
            with open(login, "rb") as fh:
                left = _seconds_left(json.loads(fh.read(1 << 20).decode("utf-8"))["token"].get("expiry"))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if left is None:
            return None
        if 0 < left < MIN_TOKEN_SECONDS:
            time.sleep(left + 1)
        env = {k: os.environ[k] for k in ("PATH", "LANG", "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY") if k in os.environ}
        env["HOME"] = agy_home
        try:
            subprocess.run([agy_bin, "usage"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return read_login_token(login)


# Answered on the host with a fixed body; never forwarded. Their real answers can hold the account's
# name, email or picture, and the container reads hostile text.
# loadCodeAssist is needed (it names the project). Its answer is scrubbed of anything about the account.
SCRUB_FIRST = {"/v1internal:loadCodeAssist"}  # the answer to this call tells which project is this run's
SCRUB_PATHS = {"/v1internal:loadCodeAssist", "/v1internal:fetchAvailableModels", "/v1internal:fetchUserInfo",
               "/v1internal:fetchAdminControls"}
IDENTITY_KEY = re.compile(r"(e-?mail|picture|photo|avatar|given_?name|family_?name|full_?name|user_?name)", re.I)
EMAIL_LIKE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
MAX_SCRUB_BYTES = 4 << 20
MAX_CONNECTIONS = 32
# Request headers that may pass from the container. All others are dropped (names are counted).
# No Authorization (the host puts it in), no Accept-Encoding (an answer we scrub must be plain),
# no X-Goog-User-Project, no X-HTTP-Method-Override.
HEADER_ALLOW = {"content-type", "accept", "user-agent", "x-goog-api-client"}
# agy sends this one itself. The container holds dummy values only, so the value can hold nothing of the
# account; it passes when it is short and plain, else it is dropped.
HEADER_PLAIN = {"x-aicode-account-track"}
PLAIN_VALUE = re.compile(r"^[A-Za-z0-9_.:=+/ ,-]{1,200}$")


def header_form(value):
    """Length and form of a header value, never the value."""
    if re.fullmatch(r"[0-9a-f]+", value):
        form = "hex"
    elif re.fullmatch(r"[0-9]+", value):
        form = "numeric"
    elif re.fullmatch(r"[A-Za-z0-9+/=_-]+", value):
        form = "base64ish"
    elif PLAIN_VALUE.match(value):
        form = "plain-text"
    else:
        form = "other"
    return f"len={len(value)} {form}"


IDENTITY_KEY_STRICT = re.compile(IDENTITY_KEY.pattern[:-1] + r"|display_?name|account_?name)", re.I)


def scrub_identity(node, key_re=None, names=None):
    """Return (clean node, number of fields removed). Drops identity keys and any text with an email in it."""
    removed = 0
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if (key_re or IDENTITY_KEY).search(str(k)) and not isinstance(v, (dict, list)):
                removed += 1
                if names is not None:
                    names.append(re.sub(r"[^A-Za-z0-9_.-]", "?", str(k))[:40])
                continue
            c, n = scrub_identity(v, key_re, names)
            removed += n
            out[k] = c
        return out, removed
    if isinstance(node, list):
        out = []
        for v in node:
            c, n = scrub_identity(v, key_re, names)
            removed += n
            out.append(c)
        return out, removed
    if isinstance(node, str) and EMAIL_LIKE.search(node):
        if names is not None:
            names.append("<text with an email>")
        return "", 1
    return node, 0


def learn_projects(raw):
    """The project names a loadCodeAssist answer gives (strings agy may send back as `project`)."""
    out = set()
    try:
        node = json.loads(raw.decode("utf-8")).get("cloudaicompanionProject")
    except (ValueError, AttributeError):
        return out
    if isinstance(node, dict):
        node = node.get("id") or node.get("name")
    if isinstance(node, str) and 0 < len(node) < 200:
        out.add(node)
        out.add(node.split("/")[-1])
        out.add("projects/" + node.split("/")[-1])
    return out


class BadBody(Exception):
    """The body is not exactly one plain JSON object with unique keys in UTF-8 without a mark."""


JSON_TYPE = re.compile(r"^application/json(?:\s*;\s*charset=utf-8)?$", re.I)
MAX_DEPTH = 64


def parse_strict(body):
    """The one JSON object in `body`, or BadBody. No byte-order mark, no other encoding, no duplicate key at any
    depth, no NaN or Infinity, no text after the object."""
    if body.startswith(b"\xef\xbb\xbf"):
        raise BadBody("mark")

    def pairs(items):
        keys = [k for k, _ in items]
        if len(set(keys)) != len(keys):
            raise BadBody("duplicate key")
        return dict(items)

    def constant(name):
        raise BadBody("constant")

    try:
        obj = json.loads(body.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        raise BadBody("not json")
    if not isinstance(obj, dict):
        raise BadBody("not an object")
    return obj


def all_pairs(obj):
    """Every (key, value) at every depth, lists included. BadBody when the nesting is too deep."""
    stack = [(obj, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise BadBody("too deep")
        if isinstance(node, dict):
            for k, v in node.items():
                yield k, v
                stack.append((v, depth + 1))
        elif isinstance(node, list):
            for v in node:
                stack.append((v, depth + 1))


def _norm(key):
    return str(key).lower().replace("_", "")


PROJECT_KEYS = {"project", "cloudaicompanionproject"}


def body_refusal(obj, counter):
    """None, or "project" / "model" with the cleaned value: some key at ANY depth names a project this run was
    not given, or a model that is not the configured one. Both spellings of a name (camelCase, snake_case) count."""
    with counter["lock"]:
        known = set(counter["projects"])
    for key, val in all_pairs(obj):
        n = _norm(key)
        if n in PROJECT_KEYS:
            if val not in (None, "") and (not isinstance(val, str) or val not in known):
                return "project", ""
        elif n == "model" and counter["models"]:
            if val not in (None, "") and (not isinstance(val, str) or val not in counter["models"]):
                return "model", clean_key("", str(val))[:60].strip()
    return None


# Answers are not cut: every key stays, only the VALUES that are about the account change.
REPLACE_PATHS = {"/v1internal:fetchUserInfo", "/v1internal:fetchAdminControls", "/v1internal:loadCodeAssist",
                 "/v1internal:fetchAvailableModels"}
ID_PATHS = {"/v1internal:fetchUserInfo", "/v1internal:fetchAdminControls"}  # ids get a dummy of the same form
NEUTRAL_EMAIL = "user@example.com"
EMAIL_KEY = re.compile(r"e-?mail", re.I)
PICTURE_KEY = re.compile(r"(picture|photo|avatar)", re.I)
NAME_KEY = re.compile(r"(given_?name|family_?name|full_?name|user_?name|display_?name|account_?name|^name$)", re.I)
ID_KEY = re.compile(r"(^id$|^sub$|[a-z0-9]Id$|_id$)")


def same_form(text):
    """A fixed dummy of the same length and form: digits stay digits, letters stay letters (same case)."""
    return "".join("1" if c.isdigit() else ("a" if c.islower() else ("A" if c.isupper() else c)) for c in text)


# loadCodeAssist and fetchAvailableModels hold tier and model names: only account names change there
NAME_KEY_ACCOUNT = re.compile(r"(given_?name|family_?name|full_?name|user_?name|account_?name)", re.I)


def neutralize(node, ids, names, key="", name_re=None):
    """Return (clean node, number of values replaced): same keys, same shape, neutral values."""
    removed = 0
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            c, n = neutralize(v, ids, names, str(k), name_re)
            removed += n
            out[k] = c
        return out, removed
    if isinstance(node, list):
        out = []
        for v in node:
            c, n = neutralize(v, ids, names, key, name_re)
            removed += n
            out.append(c)
        return out, removed
    if isinstance(node, bool) or node is None:
        return node, 0
    new = node
    if EMAIL_KEY.search(key) and isinstance(node, str):
        new = NEUTRAL_EMAIL
    elif PICTURE_KEY.search(key) and isinstance(node, str):
        new = ""
    elif (name_re or NAME_KEY).search(key) and isinstance(node, str):
        new = "user"
    elif ids and ID_KEY.search(key) and isinstance(node, (str, int)):
        new = same_form(node) if isinstance(node, str) else int("1" * len(str(abs(node))))
    elif isinstance(node, str) and EMAIL_LIKE.search(node):
        new = EMAIL_LIKE.sub(NEUTRAL_EMAIL, node)
    if new != node:
        names.append(re.sub(r"[^A-Za-z0-9_.-]", "?", key or "<list item>")[:40])
        return new, 1
    return node, 0


def clean_key(method, path):
    """Method and path only, cut and cleaned, for the counters."""
    return re.sub(r"[^A-Za-z0-9/:._ -]", "?", f"{method[:10]} {path}")[:120]


CHARS_PER_TOKEN = 4   # the estimate for a request body: the same as the Ollama loop uses
PROMPT_TOKENS_RE = re.compile(rb'"promptTokenCount"\s*:\s*([0-9]{1,12})')


class RunLimits:
    """What the host reserved for this run, held HERE (the container cannot hold itself to it).

    A model call is counted before it goes out, with the estimate size/4; beyond the reserved calls or the
    reserved prompt tokens it is refused. The count is written to `use_path` at once (counts only), so a run that
    is killed still counts: the host adds the file to the sums. For agy the quota is asked again every
    `recheck_calls` model calls or `recheck_seconds` seconds; a quota that is below the floor, or cannot be
    read, refuses every further model call."""

    def __init__(self, use_path, max_calls, max_tokens, setup_max, quota=None, recheck_calls=10, recheck_seconds=300,
                 clock=time.monotonic):
        self.use_path = use_path
        self.max_calls, self.max_tokens, self.setup_max = int(max_calls), int(max_tokens), int(setup_max)
        self.quota = quota
        self.recheck_calls, self.recheck_seconds, self.clock = int(recheck_calls), float(recheck_seconds), clock
        self.lock = threading.Lock()
        self.check_lock = threading.Lock()
        self.calls = self.tokens = self.setup = self.since = 0
        self.last = clock()
        self.budget_refused = False
        self.quota_refused = ""

    def _write(self):
        if not self.use_path:
            return
        tmp = self.use_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"model_calls": self.calls, "prompt_tokens": self.tokens, "budget_refused": self.budget_refused,
                       "quota_refused": self.quota_refused}, fh)
        os.replace(tmp, self.use_path)

    def admit_setup(self):
        with self.lock:
            if self.setup >= self.setup_max:
                return False
            self.setup += 1
            return True

    def _due(self):
        with self.lock:
            return bool(self.quota) and (self.since >= self.recheck_calls or self.clock() - self.last >= self.recheck_seconds)

    def _recheck(self):
        if not self._due():
            return
        with self.check_lock:
            if not self._due():
                return   # another request asked while this one waited
            try:
                ok, why = self.quota()
            except Exception:
                ok, why = False, "usage_unreadable"
            with self.lock:
                self.since = 0
                self.last = self.clock()
                if not ok:
                    self.quota_refused = (why if isinstance(why, str) and why else "quota_low")[:60]
                    self._write()

    def admit_model(self, nbytes):
        """(None, estimate) when the model call may go out, and it is counted; else ("budget" or "quota", 0)."""
        self._recheck()
        with self.lock:
            if self.quota_refused:
                return "quota", 0
            est = int(nbytes) // CHARS_PER_TOKEN + 1
            if self.calls + 1 > self.max_calls or self.tokens + est > self.max_tokens:
                self.budget_refused = True
                self._write()
                return "budget", 0
            self.calls += 1
            self.tokens += est
            self.since += 1
            self._write()
            return None, est

    def correct(self, estimate, real):
        """The answer told the real prompt tokens of the call: replace the estimate."""
        with self.lock:
            self.tokens = max(0, self.tokens - int(estimate) + int(real))
            self._write()


class Stats:
    """Counters only. Never a header, a body, a query or a token."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.d = {"refused_projects": 0, "refused_models": [], "refused_connections": 0, "dropped_headers": [], "requests": 0, "forwarded": 0, "refused": 0, "refused_paths": [], "paths": {}, "body_keys": [],
                  "tool_keys": [], "stripped_server_tools": 0, "uninspected_bodies": 0, "body_types": [], "no_token": 0, "upstream_errors": 0, "answered_locally": 0, "scrubbed_fields": 0, "scrubbed_keys": [], "header_forms": []}

    def add(self, **inc):
        with self.lock:
            for k, v in inc.items():
                self.d[k] += v

    def note_path(self, method, path):
        key = clean_key(method, path)
        with self.lock:
            if key in self.d["paths"] or len(self.d["paths"]) < 30:
                self.d["paths"][key] = self.d["paths"].get(key, 0) + 1

    def refused(self, method, path):
        key = clean_key(method, path)
        with self.lock:
            self.d["refused"] += 1
            if key not in self.d["refused_paths"] and len(self.d["refused_paths"]) < 20:
                self.d["refused_paths"].append(key)

    def note_status(self, method, path, status):
        key = clean_key(method, path) + " " + str(int(status))
        with self.lock:
            st = self.d.setdefault("statuses", {})
            if key in st or len(st) < 40:
                st[key] = st.get(key, 0) + 1

    def refused_body(self, kind, value):
        with self.lock:
            field = {"project": "refused_projects", "body": "refused_bodies"}.get(kind, "refused_models_count")
            self.d[field] = self.d.get(field, 0) + 1
            if kind == "model" and value and value not in self.d["refused_models"] and len(self.d["refused_models"]) < 10:
                self.d["refused_models"].append(value)

    def note_keys(self, field, keys):
        with self.lock:
            for k in keys:
                k = str(k)[:40]
                if k not in self.d[field] and len(self.d[field]) < 40:
                    self.d[field].append(k)

    def flush(self):
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(self.d, fh)
            os.replace(tmp, self.path)


def strip_server_tools(body, obj):
    """(new body bytes, number removed, top-level keys, tool keys). Only a JSON object is touched.

    Tool entries of a model request look like {"googleSearch": {}} or hold
    function declarations; an entry that names a server-side tool is removed."""
    removed, tool_keys = 0, []

    def clean(node):
        nonlocal removed
        if isinstance(node, dict):
            tools = node.get("tools")
            if isinstance(tools, list):
                kept = []
                for t in tools:
                    if isinstance(t, dict):
                        tool_keys.extend(t.keys())
                        if any(k in t for k in SERVER_TOOL_KEYS):
                            removed += 1
                            rest = {k: v for k, v in t.items() if k not in SERVER_TOOL_KEYS}
                            if rest:
                                kept.append(rest)
                            continue
                    kept.append(t)
                node["tools"] = kept
            for v in node.values():
                clean(v)
        elif isinstance(node, list):
            for v in node:
                clean(v)

    clean(obj)
    if not removed:
        return body, 0, sorted(obj.keys()), tool_keys
    return json.dumps(obj).encode("utf-8"), removed, sorted(obj.keys()), tool_keys


def _read_head(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(8192)
        if not chunk:
            return None, b""
        buf += chunk
        if len(buf) > MAX_HEADER:
            return None, b""
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head, rest


def _read_exact(sock, rest, n):
    buf = rest
    while len(buf) < n:
        chunk = sock.recv(min(65536, n - len(buf)))
        if not chunk:
            raise ValueError("short body")
        buf += chunk
    return buf[:n], buf[n:]


def _read_chunked(sock, rest):
    out = b""
    buf = rest
    while True:
        while b"\r\n" not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                raise ValueError("short chunked body")
            buf += chunk
        line, _, buf = buf.partition(b"\r\n")
        size = int(line.split(b";")[0].strip() or b"0", 16)
        if size == 0:
            while len(buf) < 2:  # the closing CRLF; trailers are not used
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
            return out
        if len(out) + size > MAX_BODY:
            raise ValueError("body too big")
        data, buf = _read_exact(sock, buf, size + 2)
        out += data[:size]


def _reply(sock, code, reason, body=b""):
    head = f"HTTP/1.1 {code} {reason}\r\nContent-Length: {len(body)}\r\nConnection: close\r\nContent-Type: text/plain\r\n\r\n"
    try:
        sock.sendall(head.encode() + body)
    except OSError:
        pass


HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade", "host",
       "authorization", "content-length", "expect"}


def _close_tls(tls):
    """End the TLS session the clean way: send close_notify, wait a moment for the peer's, then close.
    A bare close makes newer Python/OpenSSL clients fail with a broken pipe on their last read."""
    try:
        tls.settimeout(2)
        tls.unwrap()
    except (OSError, ssl.SSLError, ValueError):
        pass
    try:
        tls.close()
    except OSError:
        pass


def _reply_body(tls, data, status=200):
    head = (f"HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n"
            "Connection: close\r\n\r\n")
    tls.sendall(head.encode("latin-1") + data)


def handle(conn, ctx, login_file, stats, counter, renew):
    try:
        conn.settimeout(120)
        tls = ctx.wrap_socket(conn, server_side=True)
    except (ssl.SSLError, OSError):
        conn.close()
        return
    try:
        head, rest = _read_head(tls)
        if head is None:
            return
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3:
            _reply(tls, 400, "Bad Request")
            return
        method, target = parts[0], parts[1]
        headers = []
        for ln in lines[1:]:
            k, _, v = ln.partition(":")
            headers.append((k.strip(), v.strip()))
        hmap = {k.lower(): v for k, v in headers}
        path = target.split("?")[0]
        with counter["lock"]:
            counter["n"] += 1
            over = counter["n"] > MAX_REQUESTS
        stats.add(requests=1)
        stats.note_path(method, path)
        ok = (hmap.get("host", "").split(":")[0].lower() == UPSTREAM_HOST
              and any(m == method and rx.fullmatch(path) for m, rx in ALLOWED))
        if ok and not over and path not in MODEL_CALL_PATHS and not counter["limits"].admit_setup():
            over = True   # the setup calls of one run have a small limit of their own
        if over or not ok:
            stats.refused(method, path)
            stats.flush()
            _reply(tls, 429 if over else 403, "Refused")
            return
        try:
            if "chunked" in hmap.get("transfer-encoding", "").lower():
                body = _read_chunked(tls, rest)
            else:
                n = int(hmap.get("content-length", "0") or "0")
                if n < 0 or n > MAX_BODY:
                    stats.refused(method, path)
                    stats.flush()
                    _reply(tls, 413, "Too Large")
                    return
                body, _ = _read_exact(tls, rest, n)
        except (ValueError, OSError):
            _reply(tls, 400, "Bad Request")
            return
        stats.note_keys("body_types", [(hmap.get("content-type", "none").split(";")[0][:40] + " " + hmap.get("content-encoding", "plain")[:20])])
        why = None
        obj = None
        if not JSON_TYPE.match(hmap.get("content-type", "")) or "content-encoding" in hmap:
            why = ("body", "")
        else:
            try:
                obj = parse_strict(body)
                why = body_refusal(obj, counter)
            except BadBody:
                why = ("body", "")
        if why:
            stats.refused(method, path)
            stats.refused_body(why[0], why[1])
            stats.flush()
            _reply(tls, 403, "Refused")
            return
        body, removed, keys, tkeys = strip_server_tools(body, obj)
        est = 0
        if path in MODEL_CALL_PATHS:
            why_not, est = counter["limits"].admit_model(len(body))
            if why_not:
                stats.refused(method, path)
                stats.flush()
                _reply(tls, 429, "Refused")
                return
        stats.note_keys("body_keys", keys)
        stats.note_keys("tool_keys", tkeys)
        if removed:
            stats.add(stripped_server_tools=removed)
        token = ensure_token(login_file, renew[0], renew[1])
        if token is None:
            stats.add(no_token=1)
            stats.flush()
            _reply(tls, 401, "No Token")
            return
        out_headers = {k: v for k, v in headers if k.lower() in HEADER_ALLOW
                       or (k.lower() in HEADER_PLAIN and PLAIN_VALUE.match(v))}
        stats.note_keys("header_forms", [f"{clean_key('', k)[:40].strip()}: {header_form(v)}" for k, v in headers
                                         if k.lower() in HEADER_PLAIN])
        stats.note_keys("dropped_headers", [clean_key("", k)[:40].strip() for k, _ in headers
                                            if k and k.lower() not in HEADER_ALLOW and k.lower() not in HEADER_PLAIN and k.lower() not in HOP
                                            and k.lower() != "content-length"])
        out_headers["Authorization"] = "Bearer " + token
        out_headers["Accept-Encoding"] = "identity"
        out_headers["Content-Length"] = str(len(body))
        up = connect_upstream()
        try:
            up.request(method, target, body=body, headers=out_headers)
            resp = up.getresponse()
            stats.add(forwarded=1)
            stats.note_status(method, path, resp.status)
            if path in SCRUB_PATHS:
                raw = resp.read(MAX_SCRUB_BYTES + 1)
                try:
                    if len(raw) > MAX_SCRUB_BYTES or resp.getheader("Content-Encoding"):
                        raise ValueError("not inspectable")
                    gone = []
                    parsed = json.loads(raw.decode("utf-8"))
                    if path in REPLACE_PATHS:
                        clean, n = neutralize(parsed, path in ID_PATHS, gone,
                                              name_re=None if path in ID_PATHS else NAME_KEY_ACCOUNT)
                    else:
                        clean, n = scrub_identity(parsed, IDENTITY_KEY_STRICT if path in SCRUB_FIRST else None, gone)
                    stats.note_keys("scrubbed_keys", gone)
                except ValueError:
                    stats.add(upstream_errors=1)
                    _reply(tls, 502, "Bad Gateway")
                    return
                if path in SCRUB_FIRST and resp.status == 200:
                    with counter["lock"]:
                        if not counter["projects"]:
                            counter["projects"] |= learn_projects(raw)
                stats.add(scrubbed_fields=n)
                _reply_body(tls, json.dumps(clean).encode("utf-8"), resp.status)
                stats.flush()
                return
            rh = [(k, v) for k, v in resp.getheaders() if k.lower() not in HOP]
            head_out = f"HTTP/1.1 {resp.status} {resp.reason}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in rh) + "Connection: close\r\n\r\n"
            tls.sendall(head_out.encode("latin-1", "replace"))
            sent = 0
            tail = b""
            while True:
                chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                if not chunk:
                    break
                sent += len(chunk)
                if sent > MAX_RESPONSE:
                    break
                if est:
                    tail = (tail + chunk)[-4096:]
                tls.sendall(chunk)
            found = PROMPT_TOKENS_RE.findall(tail) if est else []
            if found:
                counter["limits"].correct(est, int(found[-1]))
        except (OSError, http.client.HTTPException, ssl.SSLError):
            stats.add(upstream_errors=1)
            _reply(tls, 502, "Bad Gateway")
        finally:
            up.close()
        stats.flush()
    except (OSError, ssl.SSLError):
        pass
    finally:
        _close_tls(tls)


def serve(args):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(args.cert, args.key)
    ctx.set_alpn_protocols(["http/1.1"])
    stats = Stats(args.stats)
    quota = None
    if args.agy_bin:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import beside_usage as bu
        quota = lambda: bu.agy_quota(args.agy_bin, args.agy_home)   # noqa: E731
    limits = RunLimits(args.use, args.max_calls, args.max_tokens, args.setup_max, quota, args.recheck_calls,
                       args.recheck_seconds)
    stats.flush()
    parent = os.getppid()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    new = args.socket + ".n"  # the callers wait for args.socket, so it gets its name only when it listens
    old = os.umask(0o000)
    try:
        srv.bind(new)
    finally:
        os.umask(old)
    os.chmod(new, 0o666)  # the folder is the access control: only the container mounts it
    srv.listen(32)
    os.rename(new, args.socket)
    srv.settimeout(1.0)
    counter = {"n": 0, "lock": threading.Lock(), "projects": set(), "limits": limits,
               "models": {m for m in (getattr(args, "model", "") or "").split(",") if m}}
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def run(conn):
        try:
            handle(conn, ctx, args.login, stats, counter, (args.agy_bin, args.agy_home))
        finally:
            slots.release()

    while os.getppid() == parent and not STOP.is_set():
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        if not slots.acquire(blocking=False):
            conn.close()
            stats.add(refused_connections=1)
            stats.flush()
            continue
        threading.Thread(target=run, args=(conn,), daemon=True).start()
    srv.close()
    return 0


def main(argv):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    mc = sub.add_parser("make-ca")
    mc.add_argument("dir")
    sv = sub.add_parser("serve")
    for a in ("socket", "cert", "key", "login", "stats"):
        sv.add_argument("--" + a, required=True)
    sv.add_argument("--model", default="")
    sv.add_argument("--use", default="")
    sv.add_argument("--max-calls", dest="max_calls", type=int, required=True)
    sv.add_argument("--max-tokens", dest="max_tokens", type=int, required=True)
    sv.add_argument("--setup-max", dest="setup_max", type=int, default=SETUP_MAX)
    sv.add_argument("--recheck-calls", dest="recheck_calls", type=int, default=10)
    sv.add_argument("--recheck-seconds", dest="recheck_seconds", type=float, default=300.0)
    sv.add_argument("--agy-bin", default="")
    sv.add_argument("--agy-home", default="")
    args = ap.parse_args(argv)
    if args.cmd == "make-ca":
        make_ca(args.dir)
        return 0
    return serve(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
