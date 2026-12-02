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
  workflow_run begin a grant run, start one pinned, approved workflow version with a
               fresh per-cycle nonce as its load_nonce input, read the execution until
               it ends, end the run. Not in the default scenarios: an operator creates
               and approves the workflow once (README.md has the contract)

Steps (scenario/step): api_read/{run_begin, stewards, steward, steward_dna, run_end},
script_run/{run_begin, submit, complete, run_end}, web_session/session,
workflow_run/{run_begin, start, completed, run_end}. Every step is recorded on
success and on failure, so none is failure-only.
"""

import os
import re
import secrets
import urllib.parse

import cell
import credstore
import fence
import grant
import term

SCRIPT_RUN = "script_run"
# The longest script_run.timeout_seconds the cycle budget can pass with no other long
# wait enabled: driver.UNIT_TIMEOUT_SECONDS - driver.CYCLE_MARGIN_SECONDS - 1 (a test
# pins the two). With other long waits enabled, the budget in driver.load_settings is
# the binding limit.
SCRIPT_RUN_TIMEOUT_MAX = 899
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

WORKFLOW_RUN = "workflow_run"
# The one input the load workflow declares; the scenario supplies a fresh value each
# cycle and checks the execution carries it back (features/workflow/inputs.go
# ResolveInputs puts supplied inputs into the execution's variables).
WORKFLOW_NONCE_INPUT = "load_nonce"
# features/workflow/types.go ExecutionStatus. A restricted execution can never wait
# for approval (an approval step is refused in restricted mode), so only these end it.
TERMINAL_EXECUTION = ("completed", "failed", "cancelled")
KNOWN_EXECUTION = TERMINAL_EXECUTION + ("pending", "running", "paused", "awaiting_approval")
# cmd/cfg/cmd/workflow.go workflowNameRE and workflowExecutionIDRE.
WORKFLOW_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
EXECUTION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# features/workflow ParseSemanticVersion: an exact MAJOR.MINOR.PATCH, no "latest".
# No leading zeros: the controller answers the version in canonical form ("1.0.0"),
# so a configured "01.0.0" could never match an execution.
WORKFLOW_VERSION_RE = re.compile(r"^(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})$")

SECTIONS = {
    "grant": ({"api_url", "credential"}, {"ca_file"}),
    "api_read": (set(), {"operations"}),
    "script_run": ({"script_id", "version"}, {"params", "timeout_seconds"}),
    "web_session": ({"authenticator"}, set()),
    WORKFLOW_RUN: ({"workflow", "version"}, {"timeout_seconds"}),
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
    elif "api_read" in enabled or SCRIPT_RUN in enabled or WORKFLOW_RUN in enabled:
        _err("load.grant (api_url, credential) is required by api_read, script_run and workflow_run")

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
        if not isinstance(timeout, int) or isinstance(timeout, bool) or \
                not 30 <= timeout <= SCRIPT_RUN_TIMEOUT_MAX:
            # The upper end is what the cycle budget allows alone (see
            # SCRIPT_RUN_TIMEOUT_MAX); it is also well inside the hour after which the
            # controller ends a grant run, the only run whose results it may read.
            _err(f"load.script_run.timeout_seconds must be an integer from 30 to {SCRIPT_RUN_TIMEOUT_MAX} "
                 "(with other long waits enabled, the cycle budget is lower)")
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

    wr = _section(raw, WORKFLOW_RUN)
    if wr is not None:
        if not isinstance(wr["workflow"], str) or not WORKFLOW_NAME_RE.match(wr["workflow"]) or \
                ".." in wr["workflow"]:
            _err("load.workflow_run.workflow must be a workflow name")
        # An exact version: the grant route has no "latest" and refuses one.
        if not isinstance(wr["version"], str) or not WORKFLOW_VERSION_RE.match(wr["version"]):
            _err("load.workflow_run.version must be the exact approved version, e.g. 1.0.0")
        timeout = wr.get("timeout_seconds", 120)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 30 <= timeout <= 600:
            _err("load.workflow_run.timeout_seconds must be an integer from 30 to 600")
        s[WORKFLOW_RUN] = {"workflow": wr["workflow"], "version": wr["version"], "timeout_seconds": timeout}
    elif WORKFLOW_RUN in enabled:
        _err("load.workflow_run (workflow, version) is required by the workflow_run scenario")
    return s


def _data(doc):
    return doc.get("data") if isinstance(doc, dict) else None


def _with_run(ctx, scenario, body):
    """Begin a grant run, call body(client, run_id), and always end the run. Records
    <scenario>/run_begin and, once a run was opened, <scenario>/run_end.

    The try opens before begin(), so an exception or SIGTERM after begin() returned
    (while run_begin is recorded, or before body starts) still ends the run. The run is
    ended only when begin() returned its ID: a SIGTERM inside begin(), after the
    controller opened the run but before the ID came back, leaves that run open until
    the controller ends it (after an hour)."""
    client = grant.open_client(ctx)
    opened = {}

    def end():
        t1 = ctx.clock()
        try:
            client.end(opened["run_id"])
            ok, detail = True, ""
        except grant.GrantError as e:
            ok, detail = False, str(e)
        ctx.record(scenario, "run_end", ok, (ctx.clock() - t1) * 1000, detail)

    propagating = False
    try:
        t0 = ctx.clock()
        try:
            opened["run_id"] = client.begin()
        except grant.GrantError as e:
            ctx.record(scenario, "run_begin", False, (ctx.clock() - t0) * 1000, str(e))
            return
        ctx.record(scenario, "run_begin", True, (ctx.clock() - t0) * 1000)
        body(client, opened["run_id"])
    except Exception:
        raise   # the run still ends; a SIGTERM noted during the end outranks this error
    except BaseException:
        # Terminated (SIGTERM, raised by the driver's sigterm_raises) or KeyboardInterrupt
        # is already ending the cycle: the run still ends, and this one leaves.
        propagating = True
        raise
    finally:
        # SIGTERM cannot abort the end call (one HTTP call, grant.HTTP_TIMEOUT_S, well
        # inside the unit's TimeoutStopSec); one noted during it raises Terminated after.
        if "run_id" in opened:
            term.cleanup(end, propagating)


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
        elif not isinstance(data, dict) or not isinstance(data.get("run_id"), str) or \
                not grant.RUN_ID_RE.match(data["run_id"]):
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
                pst, pdoc = client.call("GET", result_path, what="script_run/poll",
                                        timeout=deadline - ctx.clock())
            except grant.GrantError as e:
                last_err = str(e)
                continue
            pdata = _data(pdoc)
            if pst != 200 or not isinstance(pdata, dict):
                last_err = client.error_code(pst, pdoc)
                continue
            rec, state, last_err = pdata, str(pdata.get("status", "")), ""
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


def _check_started(data, wr, tenant):
    """Why a workflow start answer is not this cycle's execution, or None."""
    if not isinstance(data, dict) or not isinstance(data.get("execution_id"), str) or \
            not EXECUTION_ID_RE.match(data["execution_id"]):
        return "malformed-response"
    if data.get("tenant_id") != tenant:
        return "tenant-mismatch"
    if data.get("workflow_name") != wr["workflow"] or data.get("version") != wr["version"]:
        return "unexpected-execution: not the pinned workflow version"
    return None


def scenario_workflow_run(ctx, stewards, cycle_no):
    """One pinned, approved workflow version per cycle through the grant workflow
    routes (handlers_automation_workflow_run.go). The start supplies a fresh nonce as
    the workflow's load_nonce input, and the completed step is ok only when the
    execution ended "completed" with that nonce in its variables, so an earlier
    execution can never pass for this one. Only validated values are quoted: a known
    status word and fixed reasons, never a value the workflow produced."""
    if not stewards:
        return   # the fence contract: no confirmed targets, no action
    wr, tenant = ctx.settings[WORKFLOW_RUN], ctx.comp["load_tenant"]
    nonce = f"c{cycle_no}-{secrets.token_hex(8)}"

    def body(client, run_id):
        path = client.run_path(run_id, "/workflows/" + urllib.parse.quote(wr["workflow"], safe=""))
        req = {"version": wr["version"], "inputs": {WORKFLOW_NONCE_INPUT: nonce}}
        t0 = ctx.clock()
        try:
            status, doc = client.call("POST", path, req, what="workflow_run/start")
        except grant.GrantError as e:
            ctx.record(WORKFLOW_RUN, "start", False, (ctx.clock() - t0) * 1000, str(e))
            return
        data = _data(doc)
        why = client.error_code(status, doc) if status != 202 else _check_started(data, wr, tenant)
        ctx.record(WORKFLOW_RUN, "start", why is None, (ctx.clock() - t0) * 1000,
                   why or f"execution {data['execution_id']}")
        if why:
            return
        exec_path = client.run_path(run_id, "/executions/" + urllib.parse.quote(data["execution_id"], safe=""))
        deadline, state, rec, last_err = t0 + wr["timeout_seconds"], "", {}, ""
        while ctx.clock() < deadline:
            ctx.sleep(POLL_EVERY_S)
            if ctx.clock() >= deadline:
                break
            # A failed read is not the workflow's result: keep reading until the deadline.
            try:
                pst, pdoc = client.call("GET", exec_path, what="workflow_run/poll",
                                        timeout=deadline - ctx.clock())
            except grant.GrantError as e:
                last_err = str(e)
                continue
            pdata = _data(pdoc)
            if pst != 200 or not isinstance(pdata, dict):
                last_err = client.error_code(pst, pdoc)
                continue
            if pdata.get("id") != data["execution_id"]:
                last_err = "malformed-response"
                continue
            rec = pdata
            state = str(pdata.get("status", ""))
            if state not in KNOWN_EXECUTION:
                state, last_err = "", "unknown-status"
                continue
            last_err = ""   # a valid read: an earlier read's error no longer describes the run
            if state in TERMINAL_EXECUTION:
                break
        ms = (ctx.clock() - t0) * 1000
        if state == "completed":
            variables = rec.get("variables")
            if isinstance(variables, dict) and variables.get(WORKFLOW_NONCE_INPUT) == nonce:
                ctx.record(WORKFLOW_RUN, "completed", True, ms)
            else:
                ctx.record(WORKFLOW_RUN, "completed", False, ms,
                           "nonce-mismatch: the completed execution does not carry this cycle's load_nonce")
        elif state in TERMINAL_EXECUTION:
            ctx.record(WORKFLOW_RUN, "completed", False, ms, f"execution {state}")
        else:
            why = f"; last read error: {last_err}" if last_err else ""
            ctx.record(WORKFLOW_RUN, "completed", False, ms,
                       f"execution not finished after {wr['timeout_seconds']}s "
                       f"(last status {state or 'unknown'}){why}")

    _with_run(ctx, WORKFLOW_RUN, body)


RUNNERS = {"api_read": scenario_api_read, SCRIPT_RUN: scenario_script_run,
           "web_session": scenario_web_session, WORKFLOW_RUN: scenario_workflow_run}
