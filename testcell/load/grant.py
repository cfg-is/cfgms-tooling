"""REST client for the automation grant routes the load scenarios use
(cfg-is/cfgms#5981, criterion 2).

Routes (cfgms develop):
  POST /api/v1/automation/runs                         begin a run on one tenant
       (features/controller/api/routes_automation.go, handlers_automation_runs.go)
  POST /api/v1/automation/runs/{run_id}/end            end it (same files)
  GET  /api/v1/automation/runs/{run_id}/stewards       the run tenant's stewards
  GET  /api/v1/automation/runs/{run_id}/stewards/{id}  one steward (404 outside the run tenant)
  GET  /api/v1/automation/runs/{run_id}/stewards/{id}/dna
  GET  /api/v1/automation/runs/{run_id}/results/{result_run_id}
       (routes_automation_reads.go, handlers_automation_reads.go)
  POST /api/v1/automation/runs/{run_id}/scripts        run one library script
       (routes_automation.go, handlers_automation_script_run.go)
Every success answers {"data": ...}; every error {"error": {"code", "message"}}
(features/controller/api/types.go).

The grant credential (cfgag_<hex id>_<base64url secret>, automation_grant_store.go)
is read from a private file and sent only in the Authorization header
(automation_grant_auth.go bearerGrantCredential). It never goes into argv, a result
row, an exception message or a log. The client refuses every redirect, because
urllib would otherwise resend the Authorization header to the Location (another
host, or plain http). Only https URLs are accepted; the controller is verified
against the cell's CA with hostname checks on. Every call has a timeout, and the
kill switch is checked before every call except the cleanup "end".
"""

import http.client
import json
import os
import re
import ssl
import stat
import urllib.error
import urllib.parse
import urllib.request
import uuid

HTTP_TIMEOUT_S = 30
GRANT_RE = re.compile(r"^cfgag_[0-9a-f]+_[A-Za-z0-9_-]+$")
REDACT_RE = re.compile(r"cfgag_[A-Za-z0-9_-]*")
BEARER_RE = re.compile(r"(?i)(bearer\s+)\S+")
# Cookie headers (the web session cookies, cmd/cfg/cmd/authenticator_login.go) and
# csrf tokens a CLI error might echo: the value after the name is dropped.
COOKIE_HEADER_RE = re.compile(r"(?i)((?:set-)?cookie\s*:\s*)[^\r\n]*")
COOKIE_PAIR_RE = re.compile(r"(?i)((?:__host-)?cfgms_[a-z_]+\s*=\s*)[^;\s]+")
CSRF_RE = re.compile(r"(?i)(x?-?csrf[-_]?token\b[\"']?\s*[:=]\s*[\"']?)[^\s\"';,]+")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
CODE_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
EVENT_SOURCE = "testcell-load"


class CredentialError(Exception):
    """The credential file is missing, unsafe or does not hold a credential."""


class GrantError(Exception):
    """A grant call could not be made or was refused. The message is a short code."""


def redact(text, secrets=()):
    """Text safe for a result row: no grant credential, bearer token, cookie value,
    csrf token or given secret."""
    out = str(text or "")
    for s in secrets:
        if s:
            out = out.replace(s, "<redacted>")
    out = REDACT_RE.sub("cfgag_<redacted>", out)
    out = BEARER_RE.sub(r"\1<redacted>", out)
    out = COOKIE_HEADER_RE.sub(r"\1<redacted>", out)
    out = COOKIE_PAIR_RE.sub(r"\1<redacted>", out)
    return CSRF_RE.sub(r"\1<redacted>", out)


def read_secret_file(path, pattern=GRANT_RE, what="grant credential"):
    """A one-line secret from a regular file owned by this user and readable by its
    owner only. The file is opened without following a symlink and checked on the
    open descriptor, so it cannot be swapped between check and read. Error messages
    never contain the file's content."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as e:
        raise CredentialError(f"cannot open the {what} file {path} (a symlink is refused): "
                              f"{e.strerror}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CredentialError(f"the {what} file {path} is not a regular file")
        if st.st_mode & 0o077:
            raise CredentialError(f"the {what} file {path} is readable or writable by group or others "
                                  "(chmod 600)")
        if st.st_uid != os.geteuid():
            raise CredentialError(f"the {what} file {path} is not owned by this user")
        try:
            with os.fdopen(fd, encoding="utf-8") as f:
                fd = None
                value = f.read(4096).strip()
        except (OSError, UnicodeDecodeError):
            raise CredentialError(f"cannot read the {what} file {path}") from None
    finally:
        if fd is not None:
            os.close(fd)
    if not pattern.match(value):
        raise CredentialError(f"the {what} file {path} does not hold a {what}")
    return value


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the 3xx comes back to the caller as a failed call."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urllib_transport(ssl_context):
    """transport(method, url, headers, body, timeout) -> (status, body bytes)."""
    handlers = [_RefuseRedirects()]
    if ssl_context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
    opener = urllib.request.build_opener(*handlers)

    def transport(method, url, headers, body, timeout):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with opener.open(req, timeout=timeout) as resp:  # noqa: S310 - validated https URL
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read()
            finally:
                e.close()
    transport.ssl_context = ssl_context
    return transport


class GrantClient:
    """Acts as one automation grant, bound to one tenant."""

    def __init__(self, api_url, credential, tenant, guard, ca_file=None, transport=None):
        parts = urllib.parse.urlsplit(api_url or "")
        if parts.scheme != "https" or not parts.hostname:
            raise GrantError("the controller API URL must be https://")
        if not GRANT_RE.match(credential or ""):
            raise GrantError("the grant credential is not a grant credential")
        self.base = api_url.rstrip("/")
        self._credential = credential
        self.tenant, self.guard = tenant, guard
        if transport is None:
            try:
                ctx = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
            except (OSError, ssl.SSLError) as e:
                raise GrantError(f"cannot load the controller CA {ca_file}: "
                                 f"{getattr(e, 'strerror', None) or type(e).__name__}") from None
            transport = urllib_transport(ctx)
        self.transport = transport

    def __repr__(self):
        return f"GrantClient({self.base!r}, tenant={self.tenant!r})"

    @staticmethod
    def error_code(status, doc):
        err = doc.get("error") if isinstance(doc, dict) else None
        code = err.get("code") if isinstance(err, dict) else None
        return code if isinstance(code, str) and CODE_RE.match(code) else f"HTTP_{status}"

    def call(self, method, path, body=None, what=None, guarded=True):
        """(status, doc). Raises GrantError when the call could not be made, and
        fence.Stopped (from the guard) when the kill switch says stop."""
        if guarded:
            self.guard.check(what or f"{method} {path}")
        headers = {"Authorization": f"Bearer {self._credential}", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            status, raw = self.transport(method, self.base + path, headers, data, HTTP_TIMEOUT_S)
        except (OSError, ValueError, http.client.HTTPException) as e:
            # URLError, TLS failure, timeout; IncompleteRead, BadStatusLine and
            # RemoteDisconnected from a controller that goes away mid-response.
            raise GrantError(f"transport: {type(e).__name__}") from None
        try:
            doc = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            doc = None
        return status, doc

    def begin(self):
        """Open a run on the client's tenant; returns the run ID. A run the controller
        binds to any other tenant is never used."""
        body = {"tenant_id": self.tenant, "event_ref": f"load-{uuid.uuid4().hex[:24]}",
                "event_source": EVENT_SOURCE}
        status, doc = self.call("POST", "/api/v1/automation/runs", body, what="run begin")
        if status != 201:
            raise GrantError(self.error_code(status, doc))
        data = doc.get("data") if isinstance(doc, dict) else None
        if not isinstance(data, dict) or not RUN_ID_RE.match(str(data.get("run_id", ""))):
            raise GrantError("malformed-response")
        if data.get("tenant_id") != self.tenant:
            raise GrantError("tenant-mismatch")
        return data["run_id"]

    def run_path(self, run_id, suffix):
        return f"/api/v1/automation/runs/{urllib.parse.quote(run_id, safe='')}{suffix}"

    def end(self, run_id):
        """Cleanup only: frees one of the grant's open-run slots. It is the one call
        made after the kill switch says stop, and it drives no load."""
        status, doc = self.call("POST", self.run_path(run_id, "/end"), {}, guarded=False)
        if status != 200:
            raise GrantError(self.error_code(status, doc))


def open_client(ctx):
    """A GrantClient from the composition's load.grant settings. Reads the credential
    file on every call, so a rotated credential is picked up on the next cycle."""
    g = ctx.settings["grant"]
    cred = read_secret_file(g["credential_file"])
    return GrantClient(g["api_url"], cred, ctx.comp["load_tenant"], ctx.kill,
                       ca_file=g.get("ca_file") or ctx.comp.get("controller_ca"), transport=ctx.transport)
