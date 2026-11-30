"""Load scenarios over the automation grant REST routes and the web session
(cfg-is/cfgms#5981, criterion 2). driver.py registers them in RUNNERS; each has the
runner's signature fn(ctx, stewards, cycle_no) and records through ctx.record and
ctx.cli. stewards is the fenced target list (fence.confirmed_targets).

  api_read     begin a grant run on the load tenant, read the run tenant's stewards,
               one steward (rotating) and its DNA, end the run
  script_run   begin a grant run, run one pre-approved library script on one fenced
               steward (rotating), poll its result until it ends, end the run. Not in
               the default scenarios: it cannot run live until the product has a
               script publish route (cfg-is/cfgms#6537); README.md has the contract
  web_session  one controller CLI call through a second software authenticator: the
               full web-session ceremony (csrf, passkey login begin and finish, the
               read, logout; cmd/cfg/cmd/authenticator_login.go)

Steps (scenario/step): api_read/{run_begin, stewards, steward, steward_dna, run_end},
script_run/{run_begin, submit, complete, run_end}, web_session/session. Every step
is recorded on success and on failure, so none is failure-only.
"""

import os
import re
import urllib.parse

import cell
import credstore
import fence
import grant

SCRIPT_RUN = "script_run"
API_READ_OPERATIONS = ("stewards", "steward", "steward_dna")
TERMINAL_RUN = ("completed", "failed", "cancelled")   # features/controller/run/run.go RunStatus
POLL_EVERY_S = 5

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SCRIPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# features/modules/stdlib/script/versioning.go ParseVersion, without the optional "v":
# the controller answers the pinned version in this form.
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
                        r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$")
PARAM_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
PARAM_VALUE_MAX = 4096   # handlers_automation_script_run.go automationParamValueMaxLen

SECTIONS = {
    "grant": ({"api_url", "credential"}, {"ca_file"}),
    "api_read": (set(), {"operations"}),
    "script_run": ({"script_id", "version"}, {"params", "timeout_seconds"}),
    "web_session": ({"authenticator"}, set()),
}


def _err(msg):
    raise cell.CompositionError(msg)


def abs_path(v, what):
    """An absolute path on the harness host's platform (os.path.isabs: /x on Linux,
    C:\\x or \\\\server\\share\\x on Windows). Spaces are allowed (the path never goes
    through a shell); control characters are not."""
    if not isinstance(v, str) or not v or not os.path.isabs(v) or \
            any(ord(c) < 32 or ord(c) == 127 for c in v):
        _err(f"{what} must be an absolute path without control characters")
    return v


def _credential_source(cred):
    try:
        return credstore.parse_source(cred)
    except credstore.CredentialError as e:
        _err(f"load.grant.{e}")


def _section(raw, name):
    sec = raw.get(name)
    if sec is None:
        return None
    if not isinstance(sec, dict):
        _err(f"load.{name} must be an object")
    need, optional = SECTIONS[name]
    missing = sorted(need - set(sec))
    if missing:
        _err(f"load.{name} is missing {', '.join(missing)}")
    unknown = sorted(set(sec) - need - optional)
    if unknown:
        _err(f"load.{name} has unknown keys {', '.join(unknown)}")
    return sec


def web_session_cli(controller_cli, authenticator):
    """controller_cli with its --authenticator value replaced. controller_cli must log
    in with --authenticator, so the web session is a login and every other flag (API
    URL, CA) stays the same."""
    out, i = [], 0
    while i < len(controller_cli):
        a = controller_cli[i]
        if a == "--authenticator" and i + 1 < len(controller_cli):
            out += [a, authenticator]
            i += 2
            continue
        out.append("--authenticator=" + authenticator if a.startswith("--authenticator=") else a)
        i += 1
    # The copy must name exactly this authenticator as its one identity (the same rule
    # cell.validate applies to controller_cli); a --bundle controller_cli is refused.
    try:
        identity = cell.controller_identity(out)
    except cell.IdentityError:
        identity = None
    if identity != ("authenticator", authenticator):
        _err("web_session needs controller_cli to log in with --authenticator <name>")
    return out


def load_settings(raw, comp, enabled):
    """The validated grant, api_read, script_run and web_session sections. A section
    that is present is validated even when its scenario is not enabled."""
    s = {}
    if isinstance(raw.get("grant"), dict) and "credential_file" in raw["grant"]:
        # The grant credential is never a cleartext file (cfg-is/cfgms-tooling#67).
        _err("load.grant.credential_file is no longer accepted: the grant credential must not be a "
             "cleartext file. Use load.grant.credential {\"windows_target\": NAME} (Windows Credential "
             "Manager) or {\"systemd_credential\": NAME} (systemd LoadCredentialEncrypted=)")
    g = _section(raw, "grant")
    if g is not None:
        url = g["api_url"]
        if not isinstance(url, str) or not url.startswith("https://") or len(url) <= 8 or \
                any(c.isspace() for c in url):
            _err("load.grant.api_url must be an https:// URL without whitespace")
        s["grant"] = {"api_url": url.rstrip("/"),
                      "credential": _credential_source(g["credential"]),
                      "ca_file": abs_path(g["ca_file"], "load.grant.ca_file") if "ca_file" in g else None}
    elif "api_read" in enabled or SCRIPT_RUN in enabled:
        _err("load.grant (api_url, credential) is required by api_read and script_run")

    a = _section(raw, "api_read") or {}
    ops = a.get("operations", list(API_READ_OPERATIONS))
    if not isinstance(ops, list) or not ops or len(set(ops)) != len(ops) or \
            not all(o in API_READ_OPERATIONS for o in ops):
        _err(f"load.api_read.operations must be a non-empty list from {', '.join(API_READ_OPERATIONS)}")
    s["api_read"] = {"operations": list(ops)}

    sr = _section(raw, "script_run")
    if sr is not None:
        if not isinstance(sr["script_id"], str) or not SCRIPT_ID_RE.match(sr["script_id"]):
            _err("load.script_run.script_id must be a library script ID")
        # An exact version, so the grant never runs "latest" by accident.
        if not isinstance(sr["version"], str) or not VERSION_RE.match(sr["version"]):
            _err("load.script_run.version must be the exact approved version, e.g. 1.0.0")
        params = sr.get("params", {})
        if not isinstance(params, dict) or len(params) > 32 or not all(
                isinstance(k, str) and PARAM_KEY_RE.match(k) and isinstance(v, str)
                and len(v) <= PARAM_VALUE_MAX for k, v in params.items()):
            _err("load.script_run.params must map parameter names to literal strings")
        timeout = sr.get("timeout_seconds", 300)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 30 <= timeout <= 1800:
            # A run's results are readable only under the grant run that started it,
            # and the controller ends a grant run after an hour.
            _err("load.script_run.timeout_seconds must be an integer from 30 to 1800")
        s[SCRIPT_RUN] = {"script_id": sr["script_id"], "version": sr["version"],
                         "params": dict(params), "timeout_seconds": timeout}
    elif SCRIPT_RUN in enabled:
        _err("load.script_run (script_id, version) is required by the script_run scenario")

    w = _section(raw, "web_session")
    if w is not None:
        if not isinstance(w["authenticator"], str) or not NAME_RE.match(w["authenticator"]):
            _err("load.web_session.authenticator must be a software authenticator name")
        s["web_session"] = {"authenticator": w["authenticator"],
                            "cli": web_session_cli(comp.get("controller_cli") or [], w["authenticator"])}
    elif "web_session" in enabled:
        _err("load.web_session (authenticator) is required by the web_session scenario")
    return s


def _data(doc):
    return doc.get("data") if isinstance(doc, dict) else None


def _with_run(ctx, scenario, body):
    """Begin a grant run, call body(client, run_id), and always end the run. Records
    <scenario>/run_begin and, once a run was opened, <scenario>/run_end."""
    client = grant.open_client(ctx)
    t0 = ctx.clock()
    try:
        run_id = client.begin()
    except grant.GrantError as e:
        ctx.record(scenario, "run_begin", False, (ctx.clock() - t0) * 1000, str(e))
        return
    ctx.record(scenario, "run_begin", True, (ctx.clock() - t0) * 1000)
    try:
        body(client, run_id)
    finally:
        t0 = ctx.clock()
        try:
            client.end(run_id)
            ok, detail = True, ""
        except grant.GrantError as e:
            ok, detail = False, str(e)
        ctx.record(scenario, "run_end", ok, (ctx.clock() - t0) * 1000, detail)


def _get(ctx, client, run_id, step, suffix, check):
    """One read under the run, recorded as api_read/<step>. check(data) returns an
    error string or None."""
    t0 = ctx.clock()
    try:
        status, doc = client.call("GET", client.run_path(run_id, suffix), what=f"api_read/{step}")
    except grant.GrantError as e:
        ctx.record("api_read", step, False, (ctx.clock() - t0) * 1000, str(e))
        return
    ms = (ctx.clock() - t0) * 1000
    data = _data(doc)
    if status != 200 or data is None:
        ctx.record("api_read", step, False, ms, client.error_code(status, doc))
        return
    why = check(data)
    ctx.record("api_read", step, why is None, ms, why or "")


def scenario_api_read(ctx, stewards, cycle_no):
    ops, tenant = ctx.settings["api_read"]["operations"], ctx.comp["load_tenant"]

    if not stewards:
        return

    def list_ok(data):
        if not isinstance(data, list):
            return "malformed-response"
        if any(not isinstance(s, dict) or s.get("tenant_id") != tenant for s in data):
            return "tenant-mismatch"
        return None

    def body(client, run_id):
        if "stewards" in ops:
            _get(ctx, client, run_id, "stewards", "/stewards", list_ok)
        sid = stewards[cycle_no % len(stewards)]
        path = "/stewards/" + urllib.parse.quote(sid, safe="")
        if "steward" in ops:
            _get(ctx, client, run_id, "steward", path,
                 lambda d: None if isinstance(d, dict) and d.get("id") == sid else "malformed-response")
        if "steward_dna" in ops:
            _get(ctx, client, run_id, "steward_dna", path + "/dna", lambda d: None)

    _with_run(ctx, "api_read", body)


def scenario_script_run(ctx, stewards, cycle_no):
    sr = ctx.settings[SCRIPT_RUN]
    if not stewards:
        return
    sid = stewards[cycle_no % len(stewards)]
    tenant = ctx.comp["load_tenant"]

    def body(client, run_id):
        req = {"target": f"id:{sid}", "script_id": sr["script_id"], "version": sr["version"],
               "params": dict(sr["params"])}
        t0 = ctx.clock()
        try:
            status, doc = client.call("POST", client.run_path(run_id, "/scripts"), req, what="script_run/submit")
        except grant.GrantError as e:
            ctx.record(SCRIPT_RUN, "submit", False, (ctx.clock() - t0) * 1000, str(e))
            return
        data = _data(doc)
        why = None
        if status != 201:
            why = client.error_code(status, doc)
        elif not isinstance(data, dict) or not grant.RUN_ID_RE.match(str(data.get("run_id", ""))):
            why = "malformed-response"
        elif data.get("tenant_id") != tenant:
            why = "tenant-mismatch"
        elif data.get("device_count") != 1 or data.get("version") != sr["version"]:
            why = "unexpected-run: not exactly the one target at the pinned version"
        # A successful submit names the result run, so an operator can cancel it with
        # "cfg steward run-cancel <id>" after a kill switch stop.
        ctx.record(SCRIPT_RUN, "submit", why is None, (ctx.clock() - t0) * 1000,
                   why or f"result run {data['run_id']}")
        if why:
            return
        result_path = client.run_path(run_id, "/results/" + urllib.parse.quote(data["run_id"], safe=""))
        deadline, state, rec, last_err = t0 + sr["timeout_seconds"], "", {}, ""
        while ctx.clock() < deadline:
            ctx.sleep(POLL_EVERY_S)
            if ctx.clock() >= deadline:
                break
            # A failed poll is not the script's result: keep polling until the deadline.
            try:
                pst, pdoc = client.call("GET", result_path, what="script_run/poll")
            except grant.GrantError as e:
                last_err = str(e)
                continue
            pdata = _data(pdoc)
            if pst != 200 or not isinstance(pdata, dict):
                last_err = client.error_code(pst, pdoc)
                continue
            rec, state = pdata, str(pdata.get("status", ""))
            if state in TERMINAL_RUN:
                break
        ms = (ctx.clock() - t0) * 1000
        if state == "completed" and rec.get("failed_jobs") == 0:
            ctx.record(SCRIPT_RUN, "complete", True, ms)
        elif state in TERMINAL_RUN:
            ctx.record(SCRIPT_RUN, "complete", False, ms,
                       f"run {state}; failed jobs: {rec.get('failed_jobs')}")
        else:
            why = f"; last poll error: {last_err}" if last_err else ""
            ctx.record(SCRIPT_RUN, "complete", False, ms,
                       f"run not finished after {sr['timeout_seconds']}s (last status {state or 'unknown'}){why}")

    _with_run(ctx, SCRIPT_RUN, body)


def scenario_web_session(ctx, stewards, cycle_no):
    if not stewards:
        return
    ctx.cli("web_session", "session", ["steward", "status", fence.target_selector(stewards), "--json"],
            prefix=ctx.settings["web_session"]["cli"])


RUNNERS = {"api_read": scenario_api_read, SCRIPT_RUN: scenario_script_run,
           "web_session": scenario_web_session}
