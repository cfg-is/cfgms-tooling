#!/usr/bin/env python3
"""gh_usage: count the gh commands the host pipeline helpers run, record
GitHub's rate_limit numbers, and report use per tool (cfgms-tooling #172).

Every host pipeline helper shares one GitHub login. Each shell entry sources
lib/gh-usage.sh and each Python entry calls activate(<tool>); both put
lib/gh-shim first on PATH, so every `gh` command those helpers (and their
children) run passes the shim, which appends one line per command to the
host log. Nothing here runs in a container: the lib and activate() do
nothing when /.dockerenv or /run/.containerenv exists.

Log directory: ${CFGMS_GH_USAGE_DIR:-${XDG_STATE_HOME:-~/.local/state}/cfgms/gh-usage}
(mode 700, files 600).

  calls-<UTC date>.jsonl      one line per gh command:
      {"ts", "tool", "root", "kind", "exit", "rate_limit"?}
      No arguments, no stdout, no stderr text.
  snapshots-<UTC date>.jsonl  one line per `snapshot`:
      {"ts", "core": {limit, used, remaining, reset}, "graphql": {...}}

Command line (pipeline-helper.sh gh-usage runs this):
  gh_usage.py snapshot                      append one rate_limit snapshot, delete
                                            files older than 14 days; prints nothing
                                            on success
  gh_usage.py report [--since <N>m|<N>h]    commands per tool, rate-limit failures,
                                            budget used and the other-callers estimate
                                            (default window 1h)
"""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

# The rate-limit pattern of pipeline-helper.sh lock-sweep (check_rate_limit),
# po-act.sh and audit_close.py.
RATE_LIMIT_RE = re.compile(r"rate.?limit|abuse|secondary rate|HTTP 429|retry-after", re.I)
SECONDARY_RE = re.compile(r"secondary rate|abuse", re.I)

DEFAULT_CONTAINER_FILES = "/.dockerenv:/run/.containerenv"
RETENTION_DAYS = 14
RESOURCES = ("core", "graphql")
FIELDS = ("limit", "used", "remaining", "reset")
# A tool name in a log line: what the entries set, never free text.
_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SUBCOMMAND_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
_SINCE_RE = re.compile(r"([1-9][0-9]{0,5})([mh])")
_FILE_DATE_RE = re.compile(r"(calls|snapshots)-(\d{4}-\d{2}-\d{2})\.jsonl")

SHIM_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "lib", "gh-shim")


# ── host-only activation ──────────────────────────────────────────────────

def in_container():
    """True when one of the container marker files exists. The test-only
    override CFGMS_GH_USAGE_CONTAINER_FILES (colon-separated) replaces them."""
    files = os.environ.get("CFGMS_GH_USAGE_CONTAINER_FILES", DEFAULT_CONTAINER_FILES)
    return any(f and os.path.exists(f) for f in files.split(":"))


def activate(tool):
    """Count this process's gh commands (and its children's) as <tool>.

    Sets CFGMS_GH_TOOL (the innermost helper wins), CFGMS_GH_TOOL_ROOT only
    when unset, and puts lib/gh-shim first on PATH. Does nothing inside a
    container or when the shim is missing. Never raises."""
    try:
        if in_container() or not os.access(os.path.join(SHIM_DIR, "gh"), os.X_OK):
            return False
        os.environ["CFGMS_GH_TOOL"] = tool
        if not os.environ.get("CFGMS_GH_TOOL_ROOT"):
            os.environ["CFGMS_GH_TOOL_ROOT"] = tool
        path = os.environ.get("PATH", "")
        if SHIM_DIR not in path.split(os.pathsep):
            os.environ["PATH"] = SHIM_DIR + (os.pathsep + path if path else "")
        return True
    except Exception:
        return False


# ── log records ───────────────────────────────────────────────────────────

def log_dir():
    d = os.environ.get("CFGMS_GH_USAGE_DIR")
    if d:
        return d
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "cfgms", "gh-usage")


def _now():
    return datetime.now(timezone.utc)


def _ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def append_line(prefix, record, now=None):
    """Append one JSON line to <dir>/<prefix>-<UTC date>.jsonl (dir 700,
    file 600) with one write."""
    now = now or _now()
    d = log_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    path = os.path.join(d, f"{prefix}-{now.strftime('%Y-%m-%d')}.jsonl")
    data = (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _name(value):
    return value if value and _NAME_RE.fullmatch(value) else "unknown"


def kind_of(args):
    """The API kind of one gh command. Only the subcommand word (and, for
    `gh api`, whether the endpoint is graphql or rate_limit) is read."""
    if not args:
        return "cli:none"
    sub = args[0]
    if sub == "api":
        rest = args[1:]
        if "graphql" in rest:
            return "graphql"
        if "rate_limit" in rest or "/rate_limit" in rest:
            return "rate_limit"
        return "rest"
    if sub == "auth" and len(args) > 1 and args[1] == "token":
        return "local"
    return "cli:" + (sub if _SUBCOMMAND_RE.fullmatch(sub) else "other")


def classify(exit_code, stderr_tail):
    """`primary`, `secondary` or None. Only a non-zero exit is classified."""
    if exit_code == 0:
        return None
    text = stderr_tail.decode("utf-8", "replace") if isinstance(stderr_tail, bytes) else (stderr_tail or "")
    if not RATE_LIMIT_RE.search(text):
        return None
    return "secondary" if SECONDARY_RE.search(text) else "primary"


def record_call(args, exit_code, stderr_tail):
    """Append the call line for one gh command. Never raises."""
    try:
        if in_container():
            return
        rec = {
            "ts": _ts(_now()),
            "tool": _name(os.environ.get("CFGMS_GH_TOOL")),
            "root": _name(os.environ.get("CFGMS_GH_TOOL_ROOT")),
            "kind": kind_of(args),
            "exit": int(exit_code),
        }
        rl = classify(exit_code, stderr_tail)
        if rl:
            rec["rate_limit"] = rl
        append_line("calls", rec)
    except Exception:
        pass


# ── snapshot ──────────────────────────────────────────────────────────────

def prune(now=None):
    """Delete calls-* and snapshots-* files older than RETENTION_DAYS."""
    now = now or _now()
    cutoff = (now - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
    d = log_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return
    for n in names:
        m = _FILE_DATE_RE.fullmatch(n)
        if m and m.group(2) < cutoff:
            try:
                os.unlink(os.path.join(d, n))
            except OSError:
                pass


def cmd_snapshot():
    try:
        r = subprocess.run(["gh", "api", "rate_limit"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"GH_USAGE_SNAPSHOT_FAILED:gh:{type(e).__name__}", file=sys.stderr)
        return 1
    if r.returncode != 0:
        print(f"GH_USAGE_SNAPSHOT_FAILED:gh_exit_{r.returncode}", file=sys.stderr)
        return 1
    try:
        res = json.loads(r.stdout)["resources"]
        rec = {"ts": _ts(_now())}
        for k in RESOURCES:
            rec[k] = {f: int(res[k][f]) for f in FIELDS}
    except (ValueError, KeyError, TypeError):
        print("GH_USAGE_SNAPSHOT_FAILED:unreadable_answer", file=sys.stderr)
        return 1
    try:
        append_line("snapshots", rec)
    except OSError as e:
        print(f"GH_USAGE_SNAPSHOT_FAILED:write:{e.strerror}", file=sys.stderr)
        return 1
    prune()
    return 0


# ── report ────────────────────────────────────────────────────────────────

def _read(prefix, start):
    """Records of <prefix>-*.jsonl with ts >= start, oldest first. A line that
    does not parse (a half-written last line) is skipped."""
    d = log_dir()
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    first = start.strftime("%Y-%m-%d")
    out = []
    for n in names:
        m = _FILE_DATE_RE.fullmatch(n)
        if not m or m.group(1) != prefix or m.group(2) < first:
            continue
        try:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            ts = _parse_ts(rec.get("ts")) if isinstance(rec, dict) else None
            if ts and ts >= start:
                rec["_ts"] = ts
                out.append(rec)
    out.sort(key=lambda r: r["_ts"])
    return out


def budget_used(snaps):
    """{resource: (used, lower_bound)} over consecutive snapshots: the sum of
    increases of `used` while `reset` stays the same; across a reset the
    later snapshot's `used` counts and the total is a lower bound."""
    out = {}
    for k in RESOURCES:
        rows = [s[k] for s in snaps if isinstance(s.get(k), dict)]
        total, lower = 0, False
        for a, b in zip(rows, rows[1:]):
            if a.get("reset") == b.get("reset"):
                total += max(0, int(b.get("used", 0)) - int(a.get("used", 0)))
            else:
                total += int(b.get("used", 0))
                lower = True
        out[k] = (total, lower)
    return out


def parse_since(value):
    m = _SINCE_RE.fullmatch(value or "")
    if not m:
        return None
    n = int(m.group(1))
    return timedelta(minutes=n) if m.group(2) == "m" else timedelta(hours=n)


def cmd_report(argv):
    since = "1h"
    if argv:
        if len(argv) != 2 or argv[0] != "--since":
            print("usage: gh-usage report [--since <N>m|<N>h]", file=sys.stderr)
            return 2
        since = argv[1]
    window = parse_since(since)
    if window is None:
        print("usage: gh-usage report [--since <N>m|<N>h]", file=sys.stderr)
        return 2
    now = _now()
    start = now - window
    calls = _read("calls", start)
    snaps = _read("snapshots", start)

    per_tool, per_root, rl_tool = {}, {}, {}
    host = 0
    for c in calls:
        tool, root = str(c.get("tool", "unknown")), str(c.get("root", "unknown"))
        per_tool[tool] = per_tool.get(tool, 0) + 1
        per_root[root] = per_root.get(root, 0) + 1
        rl = c.get("rate_limit")
        if rl in ("primary", "secondary"):
            t = rl_tool.setdefault(tool, {"primary": 0, "secondary": 0})
            t[rl] += 1
        if c.get("kind") not in ("rate_limit", "local"):
            host += 1

    print(f"gh usage since {_ts(start)} (window {since})")
    print(f"commands per tool ({len(calls)} total):")
    for t in sorted(per_tool):
        print(f"  {t}: {per_tool[t]}")
    if not per_tool:
        print("  none")
    print("commands per root:")
    for t in sorted(per_root):
        print(f"  {t}: {per_root[t]}")
    if not per_root:
        print("  none")
    print("rate-limit failures per tool:")
    for t in sorted(rl_tool):
        print(f"  {t}: primary={rl_tool[t]['primary']} secondary={rl_tool[t]['secondary']}")
    if not rl_tool:
        print("  none")
    print(f"host-logged commands (excluding rate_limit and local): {host}")
    if len(snaps) < 2:
        print("budget used: no snapshots in window" if not snaps
              else "budget used: one snapshot in window, no interval to measure")
        print("other callers (estimate): unknown (needs two snapshots in window)")
        return 0
    # The budget is measured from the first to the last snapshot, so only the
    # host commands in that span are set against it: a command at or before
    # the first snapshot is in its `used` already, one after the last in none.
    first, last = snaps[0]["_ts"], snaps[-1]["_ts"]
    span_host = sum(1 for c in calls
                    if first < c["_ts"] <= last and c.get("kind") not in ("rate_limit", "local"))
    used = budget_used(snaps)
    lower = any(lb for _, lb in used.values())
    print(f"snapshot span: {_ts(first)} .. {_ts(last)}")
    print(f"budget used over the span ({len(snaps)} snapshots):")
    for k in RESOURCES:
        n, lb = used[k]
        print(f"  {k}: {n}" + (" (lower bound: the span crosses a reset)" if lb else ""))
    print(f"host-logged commands in the span: {span_host}")
    total = sum(n for n, _ in used.values())
    other = total - span_host
    print(f"other callers (estimate): {other}"
          + (" (lower bound: the span crosses a reset)" if lower else "")
          + " = budget used - host-logged commands in the span; containers, interactive"
            " sessions and unlisted scripts")
    return 0


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        sys.stdout.write(__doc__)
        return 0 if argv else 2
    if argv[0] == "snapshot" and len(argv) == 1:
        return cmd_snapshot()
    if argv[0] == "report":
        return cmd_report(argv[1:])
    print("usage: gh-usage snapshot | report [--since <N>m|<N>h]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
