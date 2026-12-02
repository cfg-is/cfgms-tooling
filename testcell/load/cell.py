#!/usr/bin/env python3
"""Cell composition for virtual stewards (cfg-is/cfgms#5981, criteria 3 and 7).

A composition file (JSON, kept on the harness host, never in this repository)
declares the virtual stewards of one cell and the real stewards that share it:

  {
    "image": "localhost/cfgms-vsteward:<version>",
    "count": 5,
    "name_prefix": "vsteward-",
    "mac_prefix": "02:cf:00:00",
    "network": {"name": "vsteward", "mtu": 1500},
    "controller_url": "https://<controller>:<port>",
    "controller_ca": "/etc/cfgms-testcell/controller-ca.crt",
    "token_secret": "cfgms-load-regtoken",
    "load_tenant": "<tenant the load registration token enrolls into>",
    "tags": ["synthetic", "vsteward"],
    "real_stewards": ["steward-..."],
    "controller_cli": ["cfg", "--authenticator", "<name>"]
  }

Virtual steward i (1-based) is the container <name_prefix><i:03d> with the MAC
<mac_prefix>:<i // 256>:<i % 256>, a state volume and an install-root volume named
after it, the token secret and the controller CA. The same index always gets the same
name, MAC and volumes, so a recreated container keeps its identity.

Only containers carrying the label cfgms.testcell=vsteward (set by this tool) are
ever started, stopped, recreated or reported as members. A container that has a
member's name but not the label is reported as a conflict and never touched.

Commands:
  plan     show what "up" would do, change nothing
  up       create missing stewards, start stopped ones, recreate ones whose image
           differs from the composition's (compared by image ID; volumes and MAC
           kept), create the network if missing
  down     stop the virtual stewards; containers and volumes are kept
  status   per steward: container state, steward ID and tenant once enrolled, and
           the pending registration ID while it waits for approval; plus the real
           stewards declared in the composition
  tag      add the composition's tags to enrolled virtual stewards through the
           controller CLI, only where both the steward's own identity and the
           controller report the load tenant. Each CLI call is a passkey login and
           the controller caps login begins per client, so a run reads the cell with
           two calls, skips stewards already tagged and makes at most
           "max_controller_calls" (default 12) calls in all; the rest are deferred

This tool approves nothing: a new steward waits until an operator approves the
pending registration ID that "status" shows (or the load tenant trusts the harness
host's source range). Stewards beyond "count" are reported as surplus and never
removed. Exit codes: 0 ok, 1 an operation failed, 2 usage or composition error.
"""

import argparse
import json
import os
import re
import stat
import subprocess
import sys

LABEL_KEY, LABEL_VALUE = "cfgms.testcell", "vsteward"
TAG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,40}$")
OCTET_RE = re.compile(r"^[0-9a-f]{2}$")
STEWARD_ID_RE = re.compile(r"^steward-[A-Za-z0-9-]{1,120}$")
TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# A host path may start with a drive letter (a Windows podman client); after that no
# ':' or ',' that could add mount options.
HOST_PATH_RE = re.compile(r"^(?:[A-Za-z]:)?[^:,\s]+$")
SECRET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PENDING_RE = re.compile(r'"pending_id"\s*:\s*"(pending-[0-9a-f]{16,128})"')
IDENTITY_PATH = "/var/lib/cfgms/steward/certs/steward-identity.json"
PENDING_PATH = "/var/lib/cfgms/steward/certs/steward-pending.json"
OCTAL_RE = re.compile(r"^[0-7]{3,4}$")
MAX_COUNT = 4096
PODMAN_TIMEOUT_S = 180       # "podman run" may pull; no call may hang a caller forever
CLI_TIMEOUT_S = 180
# The environment a controller CLI or podman child gets is an allowlist: what the
# programs need to find the user's profile, OS secret storage and tools, and nothing
# else (no tokens or API keys of the harness host's other tools).
CHILD_ENV_NAMES = frozenset({
    # Locating programs and the user's profile on Linux, macOS and Windows. The cfg
    # CLI keeps its software authenticators in OS secret storage (Windows: the user
    # profile and platform key provider; Linux: TPM or the Secret Service over D-Bus;
    # macOS: the keychain), cmd/cfg/cmd/authenticator.go.
    "PATH", "PATHEXT", "HOME", "USER", "LOGNAME", "USERNAME", "USERDOMAIN", "USERPROFILE",
    "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "SYSTEMROOT",
    "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "LANG", "LANGUAGE", "TZ",
    "DBUS_SESSION_BUS_ADDRESS",
    # Network: a proxy the host needs, and extra trust anchors (they add trust; they
    # cannot turn verification off).
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    # podman's connection to its machine or remote service.
    "CONTAINER_HOST", "CONTAINER_CONNECTION", "CONTAINER_SSHKEY", "CONTAINERS_CONF",
    "CONTAINERS_STORAGE_CONF", "CONTAINERS_REGISTRIES_CONF",
    # The controller URL an operator may give by environment instead of a flag
    # (cmd/cfg/cmd: CFGMS_API_URL). Identity never comes from the environment:
    # controller_cli must name it (explicit_identity), and CFGMS_AUTHENTICATOR would
    # override a --bundle flag, so neither it nor CFGMS_ADMIN_BUNDLE passes. The driver
    # sets no CFGMS_* name itself. CFGMS_TLS_INSECURE* never passes.
    "CFGMS_API_URL",
})
CHILD_ENV_PREFIXES = ("XDG_", "LC_")


def cli_env():
    """The environment for a controller CLI or podman child: the allowlisted names of
    this process's environment only. Names compare case-insensitively on Windows."""
    names = {n.upper() for n in CHILD_ENV_NAMES} if os.name == "nt" else CHILD_ENV_NAMES

    def allowed(k):
        key = k.upper() if os.name == "nt" else k
        return key in names or key.startswith(CHILD_ENV_PREFIXES)
    return {k: v for k, v in os.environ.items() if allowed(k)}


# cfg's identity flags, both persistent on the root command:
#   --authenticator  cmd/cfg/cmd/authenticator_login.go:61
#   --bundle         cmd/cfg/cmd/root.go:45
IDENTITY_FLAGS = ("--authenticator", "--bundle")
# Flags whose value is the next argument, so that argument is never read as a flag:
#   --output/-o      cmd/cfg/cmd/root.go:42 (the only other persistent root flag with a
#                    value; --verbose/-v root.go:41, --no-bundle root.go:46 and
#                    --no-browser stepup.go:94 are booleans)
#   --url, --server-name, --tls-ca-cert, --format, --username: persistent flags of
#                    command groups (account, controller, directory, module, refresh,
#                    registration, tenant, token, webauthn, health ...) that a
#                    controller_cli prefix may carry
VALUE_FLAGS = ("--output", "-o", "--url", "--server-name", "--tls-ca-cert", "--format", "--username")


NAME_IDENTITY = "name the identity once with --authenticator <name> or --bundle <path>"


class IdentityError(ValueError):
    pass


def controller_identity(cli):
    """("authenticator", name) or ("bundle", path): the one identity the controller CLI
    argv names. cobra/pflag keeps the last value of a repeated flag, and an empty value
    or --no-bundle sends cfg to CFGMS_AUTHENTICATOR, CFGMS_ADMIN_BUNDLE, a stored
    session or the default bundle paths (cmd/cfg/cmd/client_helpers.go
    resolveSessionOrBundleClient, findBundlePath). So the whole argv is scanned and it
    must hold exactly one identity flag, with a non-empty value that is not a flag, and
    no --no-bundle. Raises IdentityError otherwise."""
    found, i = [], 0
    while i < len(cli):
        a = cli[i]
        if a == "--":
            break   # what follows is positional
        name, eq, value = a.partition("=")
        if name == "--no-bundle":
            raise IdentityError("controller_cli must not pass --no-bundle")
        if name in IDENTITY_FLAGS:
            if not eq:
                if i + 1 >= len(cli):
                    raise IdentityError(f"controller_cli has {name} without a value; {NAME_IDENTITY}")
                value, i = cli[i + 1], i + 1
            if not value or value.startswith("-"):
                raise IdentityError(f"controller_cli has {name} without a value; {NAME_IDENTITY}")
            found.append((name[2:], value))
        elif name in VALUE_FLAGS and not eq:
            i += 1   # skip this flag's value
        i += 1
    if not found:
        raise IdentityError("controller_cli must name its identity with --authenticator <name> or "
                            "--bundle <path>; it is never taken from the environment or default paths")
    if len(found) > 1:
        raise IdentityError("controller_cli must name exactly one identity flag (--authenticator or "
                            "--bundle); cfg would use only the last one")
    return found[0]


def identity_problem(cli):
    """None when the identity controller_cli names can be used now, else why not.
    cfg treats a --bundle path that is missing as only its first candidate and falls
    through to the default bundle paths, so the file must exist as a regular file;
    checked at load and again before every load cycle."""
    try:
        kind, value = controller_identity(cli)
    except IdentityError as e:
        return str(e)
    if kind == "bundle":
        try:
            st = os.stat(value)
        except OSError:
            st = None
        if st is None or not stat.S_ISREG(st.st_mode):
            return "controller_cli --bundle must name an existing regular file"
    return None


def explicit_identity(cli):
    try:
        controller_identity(cli)
    except IdentityError:
        return False
    return True


def run_cli(runner, args):
    """One controller CLI call: no stdin, a timeout, a safe environment. Output
    is decoded as UTF-8 with undecodable bytes replaced by U+FFFD, so a raw
    byte (an 8-bit control such as 0x9B) cannot raise UnicodeDecodeError; the
    replacement character then withholds any detail built from it
    (realstewards.clean_detail)."""
    try:
        return runner(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                      timeout=CLI_TIMEOUT_S, stdin=subprocess.DEVNULL, env=cli_env())
    except subprocess.TimeoutExpired:
        raise RuntimeFailure(f"controller CLI timed out after {CLI_TIMEOUT_S}s") from None


class CompositionError(Exception):
    pass


class RuntimeFailure(Exception):
    pass


class NothingChanged(RuntimeFailure):
    """Podman.chmod ran, and find matched nothing: the file is not a regular file, or
    not at the from mode, so nothing was changed."""


def load_composition(path):
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise CompositionError(f"cannot read composition {path}: {e}") from e
    return validate(doc)


def _no_space(v):
    return isinstance(v, str) and v != "" and not any(c.isspace() for c in v)


def validate(doc):
    if not isinstance(doc, dict):
        raise CompositionError("composition must be a JSON object")
    need = ("image", "count", "name_prefix", "mac_prefix", "network", "controller_url",
            "controller_ca", "token_secret", "load_tenant")
    missing = [k for k in need if k not in doc]
    if missing:
        raise CompositionError(f"composition is missing {', '.join(missing)}")
    if not _no_space(doc["image"]) or doc["image"].startswith("-"):
        raise CompositionError("image must be a non-empty string without whitespace")
    count = doc["count"]
    if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= MAX_COUNT:
        raise CompositionError(f"count must be an integer from 0 to {MAX_COUNT}")
    prefix = doc["name_prefix"]
    if not isinstance(prefix, str) or not NAME_RE.match(prefix):
        raise CompositionError("name_prefix must be 3-41 lowercase letters, digits and hyphens")
    octets = str(doc["mac_prefix"]).lower().split(":")
    if len(octets) != 4 or not all(OCTET_RE.match(o) for o in octets):
        raise CompositionError("mac_prefix must be four hex octets, e.g. 02:cf:00:00")
    first = int(octets[0], 16)
    if not first & 0x02 or first & 0x01:
        raise CompositionError("mac_prefix must be a locally administered unicast prefix")
    net = doc["network"]
    if not isinstance(net, dict) or not NAME_RE.match(str(net.get("name", ""))):
        raise CompositionError("network.name must be 3-41 lowercase letters, digits and hyphens")
    mtu = net.get("mtu", 1500)
    if not isinstance(mtu, int) or isinstance(mtu, bool) or not 1280 <= mtu <= 9000:
        raise CompositionError("network.mtu must be an integer from 1280 to 9000")
    url = doc["controller_url"]
    if not _no_space(url) or not url.startswith("https://"):
        raise CompositionError("controller_url must be an https:// URL without whitespace")
    if not isinstance(doc["controller_ca"], str) or not HOST_PATH_RE.match(doc["controller_ca"]):
        raise CompositionError("controller_ca must be a path without ':' (after a drive letter), ',' or whitespace")
    if not isinstance(doc["token_secret"], str) or not SECRET_RE.match(doc["token_secret"]):
        raise CompositionError("token_secret must be a podman secret name (letters, digits, '.', '_', '-')")
    if not isinstance(doc["load_tenant"], str) or not TENANT_RE.match(doc["load_tenant"]):
        raise CompositionError("load_tenant must be a tenant ID")
    tags = doc.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(t, str) and len(t) <= 64 and TAG_RE.match(t) for t in tags):
        raise CompositionError("tags must be lowercase alphanumeric words joined by hyphens, 1-64 chars")
    real = doc.get("real_stewards", [])
    if not isinstance(real, list) or not all(isinstance(s, str) and STEWARD_ID_RE.match(s) for s in real):
        raise CompositionError("real_stewards must be a list of steward IDs")
    calls = doc.get("max_controller_calls", DEFAULT_MAX_CONTROLLER_CALLS)
    if not isinstance(calls, int) or isinstance(calls, bool) or not 3 <= calls <= 20:
        raise CompositionError("max_controller_calls must be an integer from 3 to 20")
    cli = doc.get("controller_cli", [])
    if not isinstance(cli, list) or not all(isinstance(a, str) and a for a in cli):
        raise CompositionError("controller_cli must be a list of non-empty strings")
    if any("insecure" in a.lower() for a in cli):
        # --tls-insecure (cmd/cfg) turns off TLS verification for every call made
        # through controller_cli; the cell never runs the CLI that way.
        raise CompositionError("controller_cli must not turn off TLS verification (--tls-insecure)")
    problem = identity_problem(cli) if cli else None
    if problem:
        raise CompositionError(problem)
    out = dict(doc)
    out["mac_prefix"] = ":".join(octets)
    out["network"] = {"name": net["name"], "mtu": mtu}
    out["tags"], out["real_stewards"], out["controller_cli"] = tags, real, cli
    out["max_controller_calls"] = calls
    return out


def steward_name(comp, i):
    return f"{comp['name_prefix']}{i:03d}"


def steward_mac(comp, i):
    return f"{comp['mac_prefix']}:{i // 256:02x}:{i % 256:02x}"


def desired(comp):
    return {steward_name(comp, i): {"index": i, "mac": steward_mac(comp, i)}
            for i in range(1, comp["count"] + 1)}


def plan(comp, observed, image_id):
    """Actions for "up".

    observed maps container name -> {"state", "image_id", "labeled"} for every
    container whose name starts with the prefix; image_id is the ID of the
    composition's image (None when it is not present locally).
    """
    want = desired(comp)
    actions = []
    for name, d in want.items():
        o = observed.get(name)
        if o is None:
            actions.append({"action": "create", "name": name, "mac": d["mac"]})
        elif not o.get("labeled"):
            actions.append({"action": "conflict", "name": name,
                            "reason": f"exists without the {LABEL_KEY}={LABEL_VALUE} label"})
        elif image_id is None or o.get("image_id") != image_id:
            actions.append({"action": "recreate", "name": name, "mac": d["mac"]})
        elif o.get("state") != "running":
            actions.append({"action": "start", "name": name})
        else:
            actions.append({"action": "ok", "name": name})
    for name in sorted(n for n, o in observed.items() if n not in want and o.get("labeled")):
        actions.append({"action": "surplus", "name": name})
    return actions


def run_args(comp, name, mac):
    """The podman run arguments for one virtual steward (no shell, one list)."""
    return [
        "run", "-d", "--name", name, "--hostname", name,
        "--network", comp["network"]["name"], "--mac-address", mac,
        "--restart", "always",
        "-v", f"{name}-state:/var/lib/cfgms",
        "-v", f"{name}-opt:/opt/cfgms",
        "-v", f"{comp['controller_ca']}:/run/vsteward/controller-ca.crt:ro",
        "--secret", f"{comp['token_secret']},target=regtoken",
        "-e", f"VSTEWARD_CONTROLLER_URL={comp['controller_url']}",
        "--label", f"{LABEL_KEY}={LABEL_VALUE}",
        comp["image"],
    ]


def parse_ps(text, prefix):
    """Container name -> {"state", "image_id", "labeled"} from `podman ps --format json`."""
    out = {}
    for c in json.loads(text or "[]"):
        names = c.get("Names") or []
        name = names[0] if names else ""
        if not name.startswith(prefix):
            continue
        labels = c.get("Labels") or {}
        out[name] = {"state": c.get("State", ""), "image_id": c.get("ImageID", ""),
                     "labeled": labels.get(LABEL_KEY) == LABEL_VALUE}
    return out


class Podman:
    """Thin wrapper over the podman CLI. Every call is an argument list."""

    def __init__(self, binary="podman", runner=subprocess.run):
        self.binary, self.runner = binary, runner

    def _run(self, args, check=True, timeout=PODMAN_TIMEOUT_S):
        try:
            r = self.runner([self.binary] + args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            stdin=subprocess.DEVNULL, timeout=timeout, env=cli_env())
        except subprocess.TimeoutExpired:
            raise RuntimeFailure(f"podman {args[0]} timed out after {timeout}s") from None
        if check and r.returncode != 0:
            raise RuntimeFailure(f"podman {args[0]} failed: {r.stderr.strip()[:300]}")
        return r

    def observed(self, prefix):
        return parse_ps(self._run(["ps", "-a", "--format", "json"]).stdout, prefix)

    def image_id(self, image):
        r = self._run(["image", "inspect", "--format", "{{.Id}}", image], check=False)
        ident = r.stdout.strip()
        return ident if r.returncode == 0 and ident else None

    def ensure_network(self, name, mtu):
        if self._run(["network", "exists", name], check=False).returncode == 0:
            return False
        self._run(["network", "create", "--opt", f"mtu={mtu}", name])
        return True

    def labeled(self, name, timeout=PODMAN_TIMEOUT_S):
        r = self._run(["inspect", "--format", "{{index .Config.Labels \"%s\"}}" % LABEL_KEY, name],
                      check=False, timeout=timeout)
        return r.returncode == 0 and r.stdout.strip() == LABEL_VALUE

    def _require_label(self, name, timeout=PODMAN_TIMEOUT_S):
        if not self.labeled(name, timeout=timeout):
            raise RuntimeFailure(f"refusing to touch {name}: no {LABEL_KEY}={LABEL_VALUE} label")

    def create(self, comp, name, mac):
        self._run(run_args(comp, name, mac))

    def start(self, name):
        self._require_label(name)
        self._run(["start", name])

    def stop(self, name):
        self._require_label(name)
        self._run(["stop", name])

    def remove(self, name):
        self._require_label(name)
        self._run(["rm", "-f", name])

    def read_file(self, name, path):
        r = self._run(["exec", name, "cat", path], check=False)
        return r.stdout if r.returncode == 0 else None

    def file_mode(self, name, path, timeout=30):
        """The permission bits of path inside the container as an octal string
        ("644"), or None when it cannot be read (missing file, exec failure). Only
        the mode leaves the container."""
        r = self._run(["exec", name, "stat", "-c", "%a", "--", path], check=False, timeout=timeout)
        mode = (r.stdout or "").strip() if r.returncode == 0 else ""
        return mode if OCTAL_RE.fullmatch(mode) else None

    def chmod(self, name, mode, path, from_mode=None, timeout=30):
        """Set the permission bits of path inside a labeled container (the drift
        check's hand-made drift and its restore). mode and from_mode are octal
        strings. One exec runs find, which does not follow a symlink at path
        (-maxdepth 0 -type f), so only a regular file is changed, and with from_mode
        only while its mode is exactly that; find prints the path only when chmod
        succeeded. Raises NothingChanged (a RuntimeFailure) when the exec ran and
        changed nothing, RuntimeFailure when it could not run.

        Limits: the label check and the exec are two podman calls, so a container
        replaced under the same name between them is not caught (that needs the
        podman host itself). Inside the exec, find's file-type test and chmod's
        own path lookup are separate steps; a process inside the container could
        swap the file for a symlink between them, and chmod would follow it. Both
        are reachable only by something already in control of the host or of that
        container."""
        for m in (mode, from_mode):
            if m is not None and (not isinstance(m, str) or not OCTAL_RE.fullmatch(m)):
                raise RuntimeFailure(f"refusing chmod: {m!r} is not an octal mode")
        self._require_label(name, timeout=timeout)
        perm = ["-perm", from_mode] if from_mode is not None else []
        r = self._run(["exec", name, "find", path, "-maxdepth", "0", "-type", "f", *perm,
                       "-exec", "chmod", mode, "{}", ";", "-print"], timeout=timeout)
        if (r.stdout or "").strip() != path:
            want = f"a regular file at mode {from_mode}" if from_mode else "a regular file"
            raise NothingChanged(f"chmod {mode}: {path} is not {want}; nothing changed")

    def pending_id(self, name):
        # Only the pending_id field leaves the container: the pending-state file also
        # holds the steward's private key for its CSR.
        r = self._run(["exec", name, "grep", "-o", '"pending_id" *: *"pending-[0-9a-f]*"', PENDING_PATH],
                      check=False)
        m = PENDING_RE.search(r.stdout or "") if r.returncode == 0 else None
        return m.group(1) if m else None


def apply_up(comp, rt, actions):
    """Apply a plan. Returns (done, error): the actions completed, and the error that
    stopped the run (None when all completed)."""
    done = []
    try:
        if rt.ensure_network(comp["network"]["name"], comp["network"]["mtu"]):
            done.append({"action": "network-created", "name": comp["network"]["name"]})
        for a in actions:
            if a["action"] == "create":
                rt.create(comp, a["name"], a["mac"])
            elif a["action"] == "recreate":
                rt.remove(a["name"])
                rt.create(comp, a["name"], a["mac"])
            elif a["action"] == "start":
                rt.start(a["name"])
            done.append(a)
    except RuntimeFailure as e:
        return done, str(e)
    return done, None


def steward_status(rt, name, state):
    row = {"name": name, "state": state, "steward_id": None, "tenant_id": None, "pending_id": None}
    if state != "running":
        return row
    raw = rt.read_file(name, IDENTITY_PATH)
    if raw:
        try:
            ident = json.loads(raw)
            sid = ident.get("steward_id")
            if isinstance(sid, str) and STEWARD_ID_RE.match(sid):
                row["steward_id"], row["tenant_id"] = sid, ident.get("tenant_id")
        except json.JSONDecodeError:
            pass
    if row["steward_id"] is None:
        row["pending_id"] = rt.pending_id(name)
    return row


def status(comp, rt):
    observed = rt.observed(comp["name_prefix"])
    want = desired(comp)
    rows = []
    for name in sorted(set(want) | {n for n, o in observed.items() if o["labeled"]}):
        o = observed.get(name)
        if o is not None and not o["labeled"]:
            rows.append({"name": name, "state": "conflict", "steward_id": None, "tenant_id": None,
                         "pending_id": None, "declared": True})
            continue
        row = steward_status(rt, name, o["state"] if o else "absent")
        row["declared"] = name in want
        rows.append(row)
    return {"virtual": rows, "real": [{"steward_id": s} for s in comp["real_stewards"]]}


CONTROLLER_SELECTOR = "os:linux"   # every virtual steward runs the Linux image
DEFAULT_MAX_CONTROLLER_CALLS = 12   # the controller caps passkey login begins per client


def controller_stewards(comp, selector, runner):
    """{steward_id: tenant_id} for the stewards a selector matches, through one
    controller CLI call. An empty match is an empty dict. A steward ID whose rows
    disagree on the tenant is left out: an ambiguous record confirms nothing."""
    args = list(comp["controller_cli"]) + ["steward", "status", selector, "--json"]
    r = run_cli(runner, args)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "").strip()
        if "matched no stewards" in msg:
            return {}
        raise RuntimeFailure(f"controller status failed: {msg[:300]}")
    try:
        pairs = []
        for entry in json.loads(r.stdout):
            data = (entry.get("payload") or {}).get("data") or {}
            if entry.get("success"):
                pairs.append((data.get("id"), data.get("tenant_id")))
        return unique_tenants(pairs)
    except (json.JSONDecodeError, AttributeError, TypeError) as e:
        raise RuntimeFailure("controller status output was not the expected JSON") from e


def unique_tenants(pairs):
    """{steward_id: tenant_id} from (id, tenant) pairs. An id whose rows disagree on
    the tenant is dropped: an ambiguous record never confirms a target."""
    out, bad = {}, set()
    for sid, tenant in pairs:
        if not isinstance(sid, str):
            continue
        if sid in out and out[sid] != tenant:
            bad.add(sid)
        out.setdefault(sid, tenant)
    return {s: t for s, t in out.items() if s not in bad}


def tag(comp, rows, runner=subprocess.run):
    """Tag enrolled virtual stewards that both their own identity and the controller
    place in the load tenant and that do not carry every tag yet.

    Every controller CLI call is a passkey login, and the controller caps login begins
    per client, so a run makes two reads for the whole cell and then at most
    max_controller_calls - 2 tag calls; the rest are reported as deferred and are
    tagged on a later run."""
    if not comp["tags"]:
        return []
    if not comp["controller_cli"]:
        raise CompositionError("controller_cli is required to tag stewards")
    candidates = [r for r in rows if r.get("steward_id")]
    if not candidates:
        return []
    tenants = controller_stewards(comp, CONTROLLER_SELECTOR, runner)
    tagged = controller_stewards(comp, " ".join(f"tag:{t}" for t in comp["tags"]), runner)
    budget = comp.get("max_controller_calls", DEFAULT_MAX_CONTROLLER_CALLS) - 2
    results = []
    for row in candidates:
        sid = row["steward_id"]
        res = {"name": row["name"], "steward_id": sid, "ok": False, "error": None}
        if row.get("tenant_id") != comp["load_tenant"]:
            res["error"] = "skipped: the steward's identity names another tenant"
        elif tenants.get(sid) != comp["load_tenant"]:
            res["error"] = "skipped: the controller does not report this steward in the load tenant"
        elif sid in tagged:
            res["ok"], res["already"] = True, True
        elif budget <= 0:
            res["error"] = "deferred: controller call budget for this run is used"
        else:
            budget -= 1
            args = list(comp["controller_cli"]) + ["steward", "tag", "add", sid] + list(comp["tags"])
            try:
                r = run_cli(runner, args)
            except RuntimeFailure as e:
                res["error"] = str(e)
                results.append(res)
                continue
            res["ok"] = r.returncode == 0
            res["error"] = None if res["ok"] else (r.stderr or r.stdout or "").strip()[:300]
        results.append(res)
    return results


def _emit(doc, out):
    json.dump(doc, out, indent=2)
    print(file=out)


def main(argv=None, rt=None, runner=subprocess.run, out=sys.stdout):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--composition", required=True)
    ap.add_argument("command", choices=["plan", "up", "down", "status", "tag"])
    args = ap.parse_args(argv)
    try:
        comp = load_composition(args.composition)
        rt = rt or Podman()
        if args.command in ("plan", "up"):
            actions = plan(comp, rt.observed(comp["name_prefix"]), rt.image_id(comp["image"]))
            if args.command == "plan":
                _emit(actions, out)
                return 0
            done, err = apply_up(comp, rt, actions)
            _emit({"done": done, "error": err}, out)
            return 1 if err or any(a["action"] == "conflict" for a in actions) else 0
        if args.command == "down":
            done = []
            for name, o in sorted(rt.observed(comp["name_prefix"]).items()):
                if o["labeled"] and o["state"] == "running":
                    rt.stop(name)
                    done.append({"action": "stop", "name": name})
            _emit(done, out)
            return 0
        if args.command == "status":
            _emit(status(comp, rt), out)
            return 0
        results = tag(comp, status(comp, rt)["virtual"], runner)
        _emit(results, out)
        failed = [r for r in results if not r["ok"] and not str(r["error"]).startswith("deferred")]
        return 1 if failed else 0
    except CompositionError as e:
        print(f"cell: {e}", file=sys.stderr)
        return 2
    except RuntimeFailure as e:
        print(f"cell: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
