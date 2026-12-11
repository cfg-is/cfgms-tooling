#!/usr/bin/env python3
"""
audit_close.py: the closeout of one epic audit (cfgms-tooling issue #150).

  po-act.sh audit-close <N> --verdict COMPLETE|INCOMPLETE [--gaps-file <path>]
                         [--expect-run <run id>]

po-act.sh runs this file. The /orc main session calls it after the
`epic-completion-audit` workflow, in place of the 3 to 5 commands of cfgms
`.claude/commands/orc.md` "Epic audit".

The run: the epic's last owner run on this host (fsm/runindex.py), as the
preflight picks it for `epics_audit_due` (owner_run_rows: epic-mode runs of
key or target `epic-<N>`, a finished run that never passed its gates left
out, the newest by `created`). Refused (exit 3) when a run of the epic is
not ended (`run_live:<run>:<status>`), when an unexpired `epic-<N>` lease is
held (`run_live:lease:<holder>`; `pipeline-helper.sh lease-status`), when no
run ended (`no_ended_run`), and when the last run did not end in REPORT
(`last_run_not_report:<run>:<state>`). --expect-run: refused when the run
found is another (`run_mismatch:<found>`). A lease-status answer that is not a
FREE: or HELD: line for the key stops: AUDIT_CLOSE_FAILED:<N>:lease:error
(exit 1).

The steps, in this order. The marker goes last: a marker on the epic means
that every step before it was done, so the preflight never drops an epic from
`epics_audit_due` while a step is missing. For COMPLETE the epic is closed
after the status write: `epics_audit_due` lists open epics only, so a closed
epic whose status write failed would never be listed again.
  COMPLETE    set the item to Done, close the epic when it is open (REST
              PATCH, state_reason completed), post the marker.
  INCOMPLETE  refuse a closed epic (`epic_closed`), set the item to Blocked,
              post the block comment (the text of `po-act.sh block`, naming
              the run), post the marker followed by the lines of --gaps-file.

The item: the run's item id (run.json `item_id`), else `project-queue.sh
add-issue <N>`. The status write is the only GraphQL step. Every issue read,
comment and close is REST (`gh api`), so a spent GraphQL limit does not stop
the comments. A rate-limited step reads the reset (`gh api rate_limit`, which
counts against no limit): the latest reset of the limits that are spent
(remaining 0). When none is spent (a secondary limit), the wait is the
retry-after seconds of the error text, else 60 seconds. It waits when that is
at most CFGMS_AUDIT_CLOSE_MAX_WAIT_SECS away (default 120) and runs once more;
else it stops: AUDIT_CLOSE_FAILED:<N>:<step>:rate_limited reset=<UTC> (exit 75).
Another failure: AUDIT_CLOSE_FAILED:<N>:<step>:error (exit 1). Steps: lease,
issue_read, comments_read, item, status, epic_close, block_comment, marker.

Repeat safe: the comments of the epic are read first (REST, every page). A
trusted marker (author association OWNER, MEMBER or COLLABORATOR, the rule of
the preflight) for this run with this verdict, or a trusted block comment
naming this run, is not posted again. A trusted marker for this run with the
other verdict refuses (`audited_as:<verdict>`). When the marker is there, the
item status is not written (AUDIT_STATUS_KEPT): a person may have moved the
item since, and a replay must not undo that. For the same reason a COMPLETE
replay does not close an epic that is open again (AUDIT_EPIC_KEPT). The last line is AUDIT_CLOSED:<N>:<verdict>:run=<id>
when the call posted or closed something, else
AUDIT_CLOSED_ALREADY:<N>:<verdict>:run=<id>.

Each step prints one line: AUDIT_EPIC_CLOSED:<N> | AUDIT_EPIC_ALREADY_CLOSED:<N> |
AUDIT_EPIC_KEPT:<N>:marker_exists,
AUDIT_STATUS_SET:<N>:<status> | AUDIT_STATUS_KEPT:<N>:marker_exists,
AUDIT_BLOCK_POSTED:<N> | AUDIT_BLOCK_EXISTS:<N>,
AUDIT_MARKER_POSTED:<N>:<verdict>:run=<id> | AUDIT_MARKER_EXISTS:<N>:<verdict>:run=<id>.

Refusals: AUDIT_CLOSE_REFUSED:usage, :<N>:verdict_required,
:<N>:complete_takes_no_gaps_file, :<N>:incomplete_needs_gaps_file (exit 2);
:<N>:gaps_file_missing | gaps_file_not_regular | gaps_file_too_large |
gaps_file_not_utf8 | gaps_file_control_chars (NUL or a C0 control other than
tab and newline) | gaps_file_empty | gaps_file_has_marker |
gaps_file_secret:<rule> (a credential shape of STRICT_SECRET_RULES, checked
by `pipeline-helper.sh secret-check`; the gap text goes into a public
comment) | gaps_secret_check_failed (the check did not run) | autonomous (CFGMS_AUTONOMOUS set, not
empty/0/false/no), held_open, no_canon_or_memory_dir (below) and the run
refusals above (exit 3).

Held questions (cfgms-tooling #162; canon decisions/2026-12-09-an-epic-
closes-only-when-each-held-question-is-settled.md). For COMPLETE only, after
the comments are read and before the first write: every regular top-level
<memory>/held/*.md file of epic N (no link followed; held/settled/ and other
subfolders are not read) needs a settle marker on issue N, else the call
prints AUDIT_HELD_OPEN:<N>:<held file name> per open file (sorted), then
AUDIT_CLOSE_REFUSED:<N>:held_open (exit 3), and writes nothing. The epic of
a held file: the `epic:` key of its front matter (a `---` block of
`key: value` lines at the top, closed by `---` within 64 lines; the key in
any case, white space before the colon allowed); with no front matter or no
`epic:` key, the number after the date in the file name
(YYYY-MM-DD-<number>-...). A file with neither belongs to no epic. An
`epic:` value that is not one number (`7`, `#7`, `"7"`) does not parse: the
file then blocks the close of every epic (it is named in AUDIT_HELD_OPEN)
until a marker settles it. The settle comment: a comment on issue N whose
user.login is exactly cfg-reeve[bot] and whose user.type is Bot (never the
author association), and whose updated_at equals its created_at: a
collaborator can edit any comment and the author stays the same, so an
edited comment does not count (Reeve posts a new comment instead of editing
one). Each line of it that is exactly a marker (spaces, tabs and CR around
it aside) settles one held file:
  <!-- held-settled file="<held file name>" outcome="answered|superseded|follow-up" X="..." -->
with X by outcome, and no other attribute, none repeated:
  answered    decision="<file>": a plain file name (no `/`, no `..`) of a
              regular file (no link) in <canon>/decisions/
  superseded  reason="<one sentence>", not empty
  follow-up   item="<issue or project item>", not empty
A value holds no `"` and no `-->`. A marker that breaks a rule settles
nothing; text outside the markers is not read. The canon or memory folder
not a directory, <memory>/held not a readable directory, or a held file that
cannot be read: AUDIT_CLOSE_REFUSED:<N>:no_canon_or_memory_dir (exit 3),
nothing written. INCOMPLETE does not run this check.

Environment (po-act.sh sets these): AUDIT_CLOSE_REPO, AUDIT_CLOSE_PROJECT_QUEUE,
AUDIT_CLOSE_PIPELINE_HELPER, CFGMS_FSM_RUNS_DIR, AUDIT_CLOSE_CANON_DIR and
AUDIT_CLOSE_MEMORY_DIR (po-act.sh _host_clone_dir canon / memory).
"""
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "fsm"))

import runindex  # noqa: E402

VERDICTS = ("COMPLETE", "INCOMPLETE")
STATUS_OF = {"COMPLETE": "Done", "INCOMPLETE": "Blocked"}
TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")
# The marker of cfgms orc.md "Epic audit", read as the preflight reads it
# (_AUDIT_MARKER_RE): a greedy run id group, so a run id matches only whole.
MARKER_RE = re.compile(r"cfgms-owner-epic-audit run=([A-Za-z0-9][A-Za-z0-9._-]*)(?: verdict=([A-Z]+))?")
# The rate-limit pattern of pipeline-helper.sh lock-sweep (check_rate_limit).
RATE_LIMIT_RE = re.compile(r"rate.?limit|abuse|secondary rate|HTTP 429|retry-after", re.I)
EPIC_KEY_RE = re.compile(r"^epic-(\d+)$")
GAPS_MAX_BYTES = 16 * 1024
COMMENT_PAGES_MAX = 50
PER_PAGE = 100
CALL_TIMEOUT = 60
SECONDARY_BACKOFF_SECS = 60
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RETRY_AFTER_RE = re.compile(r"retry-after:?\s*(\d+)", re.I)
# The credential-shape check of pipeline-helper.sh (secret-check), used, not
# copied: always the helper beside this file, never a test stand-in.
SECRET_CHECK_HELPER = HERE / "pipeline-helper.sh"
# Held questions (cfgms-tooling #162): the settle comment of Reeve's App.
REEVE_LOGIN = "cfg-reeve[bot]"
SETTLE_LINE_RE = re.compile(r'^<!-- held-settled((?: [a-z-]+="[^"]*")+) -->$')
SETTLE_ATTR_RE = re.compile(r' ([a-z-]+)="([^"]*)"')
SETTLE_EXTRA = {"answered": "decision", "superseded": "reason", "follow-up": "item"}
HELD_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-(\d+)(?:-|\.md$)")
HELD_FM_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:(.*)$")
HELD_FM_EPIC_VALUE_RE = re.compile(r"""^\s*(["']?)#?([0-9]+)\1\s*$""")
HELD_FM_MAX_LINES = 64
ANY_EPIC = object()     # an epic: value that does not parse: blocks every epic
HELD_READ_BYTES = 64 * 1024

EXIT_USAGE, EXIT_REFUSED, EXIT_FAILED, EXIT_RATE = 2, 3, 1, 75


class StepFailed(Exception):
    def __init__(self, step, text):
        super().__init__(step)
        self.step = step
        self.text = text or ""


def refuse(n, reason, rc=EXIT_REFUSED):
    print("AUDIT_CLOSE_REFUSED:%s%s" % ("%d:" % n if n is not None else "", reason))
    sys.exit(rc)


def marker(run_id, verdict):
    return "<!-- cfgms-owner-epic-audit run=%s verdict=%s -->" % (run_id, verdict)


def block_reason(run_id):
    return ("Epic audit of owner run %s: INCOMPLETE. No new owner run starts until "
            "the founder decides." % run_id)


def block_body(run_id):
    # The body of `po-act.sh block <N> <reason>`.
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    return "## Pipeline blocked — %s\n\n%s\n\n_Escalated to founder by PO cycle._\n" % (ts, block_reason(run_id))


# --- arguments -----------------------------------------------------------

def parse_args(argv):
    if not argv or not re.fullmatch(r"[1-9][0-9]{0,9}", argv[0]):
        refuse(None, "usage", EXIT_USAGE)
    n = int(argv[0])
    verdict, gaps, expect = None, None, None
    rest = argv[1:]
    while rest:
        flag = rest[0]
        if flag not in ("--verdict", "--gaps-file", "--expect-run") or len(rest) < 2:
            refuse(None, "usage", EXIT_USAGE)
        if flag == "--verdict":
            verdict = rest[1]
        elif flag == "--gaps-file":
            gaps = rest[1]
        else:
            expect = rest[1]
            if not RUN_ID_RE.match(expect):
                refuse(None, "usage", EXIT_USAGE)
        rest = rest[2:]
    if verdict not in VERDICTS:
        refuse(n, "verdict_required", EXIT_USAGE)
    if verdict == "COMPLETE" and gaps is not None:
        refuse(n, "complete_takes_no_gaps_file", EXIT_USAGE)
    if verdict == "INCOMPLETE" and gaps is None:
        refuse(n, "incomplete_needs_gaps_file", EXIT_USAGE)
    return n, verdict, gaps, expect


def secret_rule_hit(text):
    """(rc, line) of `pipeline-helper.sh secret-check` over `text`: the
    STRICT_SECRET_RULES check of the helper itself (one regex engine, grep -E),
    always the real helper beside this file. rc 0 SECRET_CLEAN, 1
    SECRET_RULE:<name>, anything else: the check did not run."""
    try:
        r = subprocess.run(["bash", str(SECRET_CHECK_HELPER), "secret-check"], input=text,
                           capture_output=True, text=True, timeout=CALL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    lines = (r.stdout or "").strip().splitlines()
    return r.returncode, (lines[-1] if lines else "")


def read_gaps(n, path):
    """The gap text: a plain UTF-8 file (no link), at most 16 KiB, with at
    least one line that is not white space, and no audit marker (a marker in
    the gaps would count for its run in the preflight)."""
    try:
        # O_NONBLOCK: a FIFO at the path cannot hang the open
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        refuse(n, "gaps_file_missing")
    except OSError:
        refuse(n, "gaps_file_not_regular")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            refuse(n, "gaps_file_not_regular")
        data = os.read(fd, GAPS_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > GAPS_MAX_BYTES:
        refuse(n, "gaps_file_too_large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        refuse(n, "gaps_file_not_utf8")
    if any(ord(c) < 0x20 and c not in "\t\n" for c in text):
        refuse(n, "gaps_file_control_chars")
    if not text.strip():
        refuse(n, "gaps_file_empty")
    if "cfgms-owner-epic-audit" in text:
        refuse(n, "gaps_file_has_marker")
    rc, line = secret_rule_hit(text)
    if rc == 1 and re.fullmatch(r"SECRET_RULE:[a-z0-9-]+", line):
        refuse(n, "gaps_file_secret:%s" % line.split(":", 1)[1])
    if not (rc == 0 and line == "SECRET_CLEAN"):
        refuse(n, "gaps_secret_check_failed")
    return text if text.endswith("\n") else text + "\n"


# --- the run ---------------------------------------------------------------

def epic_runs(runs, n):
    out = []
    for r in runs:
        if r.get("mode") != "epic":
            continue
        for field in ("key", "target"):
            m = EPIC_KEY_RE.match(str(r.get(field) or ""))
            if m and int(m.group(1)) == n:
                out.append(r)
                break
    return out


def find_run(n, helper, expect=None):
    runs = epic_runs(runindex.list_runs(), n)
    for r in runs:
        if r.get("status") in runindex.UNFINISHED:
            refuse(n, "run_live:%s:%s" % (r.get("run_id"), r.get("status")))
    key = "epic-%d" % n
    lease = helper_out(helper, "lease-status", key)
    parts = lease.split(":")
    if lease == "FREE:" + key:
        pass
    elif (len(parts) == 5 and parts[0] == "HELD" and parts[1] == key
          and parts[4] in ("expired=true", "expired=false")):
        if parts[4] == "expired=false":
            refuse(n, "run_live:lease:%s" % parts[2])
    else:
        # empty, timed out, crashed or another shape: not known to be free
        print("AUDIT_CLOSE_FAILED:%d:lease:error" % n)
        sys.exit(EXIT_FAILED)
    # owner_run_rows of the preflight: a finished run that never passed its
    # gates had no owner and is not the run an audit covers
    owned = [r for r in runs if r.get("gates_passed")]
    if not owned:
        refuse(n, "no_ended_run")
    last = sorted(owned, key=lambda r: r.get("created") or 0)[-1]
    if not (last.get("status") == "done" and last.get("state") == "REPORT"):
        refuse(n, "last_run_not_report:%s:%s" % (last.get("run_id"), last.get("state")))
    if expect is not None and last.get("run_id") != expect:
        refuse(n, "run_mismatch:%s" % last.get("run_id"))
    return last


def helper_out(script, *args):
    try:
        r = subprocess.run(["bash", script] + list(args), capture_output=True, text=True,
                           timeout=CALL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (r.stdout or "").strip().splitlines()[-1] if (r.stdout or "").strip() else ""


# --- GitHub calls ----------------------------------------------------------

def run(cmd, step, stdin=None):
    """stdout of one call; StepFailed(step, stderr) when it fails."""
    try:
        r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=CALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise StepFailed(step, "timeout")
    except OSError as exc:
        raise StepFailed(step, type(exc).__name__)
    if r.returncode != 0:
        raise StepFailed(step, (r.stderr or "") + (r.stdout or ""))
    return r.stdout


def rate_reset(error_text):
    """When to try again (epoch), or None when not known: the latest reset of
    the limits that are spent (remaining 0). When none is spent (a secondary
    limit), now plus the retry-after seconds of the error text, else plus
    SECONDARY_BACKOFF_SECS."""
    try:
        data = json.loads(run(["gh", "api", "rate_limit"], "rate_limit"))
        res = data.get("resources") or {}
        spent = [int(v.get("reset") or 0) for v in res.values()
                 if isinstance(v, dict) and v.get("remaining") == 0]
    except (StepFailed, ValueError, TypeError, AttributeError):
        return None
    if spent:
        return max(spent) or None
    m = RETRY_AFTER_RE.search(error_text or "")
    return int(time.time()) + (int(m.group(1)) if m else SECONDARY_BACKOFF_SECS)


def with_retry(fn, step):
    """fn() once; on a rate-limit answer wait for a near reset and run it once
    more. A far or unknown reset, or a second rate-limit answer, stops."""
    try:
        return fn()
    except StepFailed as exc:
        if not RATE_LIMIT_RE.search(exc.text):
            raise
        reset = rate_reset(exc.text)
        try:
            max_wait = float(os.environ.get("CFGMS_AUDIT_CLOSE_MAX_WAIT_SECS", "120"))
        except ValueError:
            max_wait = 120.0
        wait = None if reset is None else reset - time.time()
        if wait is None or wait > max_wait:
            exc.reset = reset
            raise
        if wait > 0:
            time.sleep(wait + 1)
        return fn()


def gh_json(args, step, payload=None):
    stdin = json.dumps(payload) if payload is not None else None
    if payload is not None:
        args = args + ["--input", "-"]
    out = with_retry(lambda: run(["gh", "api"] + args, step, stdin), step)
    try:
        return json.loads(out)
    except ValueError:
        raise StepFailed(step, "bad_json")


def read_comments(repo, n):
    comments = []
    for page in range(1, COMMENT_PAGES_MAX + 1):
        got = gh_json(["repos/%s/issues/%d/comments?per_page=%d&page=%d" % (repo, n, PER_PAGE, page)],
                      "comments_read")
        if not isinstance(got, list):
            raise StepFailed("comments_read", "bad_json")
        comments.extend(got)
        if len(got) < PER_PAGE:
            return comments
    raise StepFailed("comments_read", "too_many_comments")


def trusted_bodies(comments):
    return [str(c.get("body") or "") for c in comments
            if isinstance(c, dict) and c.get("author_association") in TRUSTED]


# --- held questions (cfgms-tooling #162) ----------------------------------

class NoDirs(Exception):
    """The canon or memory folder, or <memory>/held, cannot be read."""


def held_epics(name, text):
    """The epics a held file belongs to, or ANY_EPIC. The `epic:` values of
    its front matter (the key in any case, white space before the colon
    allowed); with no front matter or no `epic:` key, the number after the
    date in the file name. Front matter is a `---` block closed within
    HELD_FM_MAX_LINES lines (else a rule at the top, not front matter). Fail
    closed: an `epic:` value that is not one number (`7`, `#7`, `"7"`) is
    ANY_EPIC, so the file blocks the close of every epic until settled."""
    epics = set()
    lines = text.splitlines()
    front = []
    if lines and lines[0].lstrip("﻿").rstrip() == "---":
        for i, line in enumerate(lines[1:HELD_FM_MAX_LINES + 1], 1):
            if line.rstrip() == "---":
                front = lines[1:i]
                break
    for line in front:
        m = HELD_FM_KEY_RE.match(line)
        if not m or m.group(1).lower() != "epic":
            continue
        v = HELD_FM_EPIC_VALUE_RE.match(m.group(2))
        if not v:
            return ANY_EPIC
        epics.add(int(v.group(2)))
    if not epics:
        m = HELD_NAME_RE.match(name)
        if m:
            epics.add(int(m.group(1)))
    return epics


def read_held(memory_dir, n):
    """The names of the top-level held/*.md files of epic N: regular files
    only, no link followed. NoDirs when held/ or one of its files cannot be
    read."""
    held_dir = os.path.join(memory_dir, "held")
    try:
        if not stat.S_ISDIR(os.stat(held_dir).st_mode):
            raise NoDirs()
        entries = sorted(os.listdir(held_dir))
    except OSError:
        raise NoDirs()
    names = []
    for name in entries:
        if not name.endswith(".md"):
            continue
        path = os.path.join(held_dir, name)
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            raise NoDirs()
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                continue
            data = os.read(fd, HELD_READ_BYTES)
        except OSError:
            raise NoDirs()
        finally:
            os.close(fd)
        epics = held_epics(name, data.decode("utf-8", "replace"))
        if epics is ANY_EPIC or n in epics:
            names.append(name)
    return names


def is_reeve(c):
    """A comment Reeve's App wrote and nobody edited since: a collaborator
    can edit another author's comment and the author stays the same, so an
    edited comment (updated_at not created_at, or either missing) does not
    count. Reeve posts a new comment instead of editing one."""
    user = c.get("user") if isinstance(c, dict) else None
    created = c.get("created_at") if isinstance(c, dict) else None
    return (isinstance(user, dict) and user.get("login") == REEVE_LOGIN
            and user.get("type") == "Bot"
            and isinstance(created, str) and created != ""
            and c.get("updated_at") == created)


def settle_marker(line):
    """The attributes of one held-settled marker line, or None when the line
    is not a marker or breaks a rule of the format."""
    m = SETTLE_LINE_RE.match(line.strip(" \t\r"))
    if not m:
        return None
    attrs = {}
    for key, value in SETTLE_ATTR_RE.findall(m.group(1)):
        if key in attrs or "-->" in value:
            return None
        attrs[key] = value
    outcome = attrs.get("outcome")
    if outcome not in SETTLE_EXTRA or set(attrs) != {"file", "outcome", SETTLE_EXTRA[outcome]}:
        return None
    if not attrs["file"] or not attrs[SETTLE_EXTRA[outcome]].strip():
        return None
    return attrs


def decision_exists(canon_dir, name):
    """A plain file name (no `/`, no `..`) of a regular file (no link) in
    <canon>/decisions/."""
    if name != name.strip() or "/" in name or "\\" in name or ".." in name or name in ("", "."):
        return False
    try:
        return stat.S_ISREG(os.lstat(os.path.join(canon_dir, "decisions", name)).st_mode)
    except (OSError, ValueError):
        return False


def settled_files(comments, canon_dir):
    """The held file names that a valid marker of cfg-reeve[bot] settles."""
    out = set()
    for c in comments:
        if not is_reeve(c):
            continue
        for line in str(c.get("body") or "").split("\n"):
            attrs = settle_marker(line)
            if attrs is None:
                continue
            if attrs["outcome"] == "answered" and not decision_exists(canon_dir, attrs["decision"]):
                continue
            out.add(attrs["file"])
    return out


def check_held(n, comments):
    """Refuse (exit 3, before any write) while a held file of epic N has no
    settle marker from Reeve's App."""
    canon_dir = os.environ.get("AUDIT_CLOSE_CANON_DIR") or ""
    memory_dir = os.environ.get("AUDIT_CLOSE_MEMORY_DIR") or ""
    if not (canon_dir and memory_dir and os.path.isdir(canon_dir) and os.path.isdir(memory_dir)):
        refuse(n, "no_canon_or_memory_dir")
    try:
        held = read_held(memory_dir, n)
    except NoDirs:
        refuse(n, "no_canon_or_memory_dir")
    settled = settled_files(comments, canon_dir)
    open_ = sorted(h for h in held if h not in settled)
    if open_:
        for name in open_:
            print("AUDIT_HELD_OPEN:%d:%s" % (n, name))
        refuse(n, "held_open")


def post_comment(repo, n, body, step):
    gh_json(["-X", "POST", "repos/%s/issues/%d/comments" % (repo, n)], step, {"body": body})


# --- main -----------------------------------------------------------------

def autonomous():
    v = (os.environ.get("CFGMS_AUTONOMOUS") or "").strip().lower()
    return v not in ("", "0", "false", "no")


def close_out(repo, n, verdict, gaps_text, run_row, pq):
    run_id = run_row["run_id"]
    changed = False

    issue = gh_json(["repos/%s/issues/%d" % (repo, n)], "issue_read")
    is_open = str(issue.get("state") or "").lower() == "open"
    if verdict == "INCOMPLETE" and not is_open:
        refuse(n, "epic_closed")

    comments = read_comments(repo, n)
    if verdict == "COMPLETE":
        # before the first write: a refused close changes nothing
        check_held(n, comments)
    bodies = trusted_bodies(comments)
    verdicts = set()
    for body in bodies:
        for m in MARKER_RE.finditer(body):
            if m.group(1) == run_id:
                verdicts.add(m.group(2) or "unknown")
    other = sorted(verdicts - {verdict})
    if other:
        refuse(n, "audited_as:%s" % ",".join(other))
    marker_exists = verdict in verdicts

    status = STATUS_OF[verdict]
    if marker_exists:
        # the audit was closed out before; a person may have moved the item
        # since (to Ready, say), and a replay must not undo that
        print("AUDIT_STATUS_KEPT:%d:marker_exists" % n)
    else:
        item_id = run_row.get("item_id") or ""
        if not item_id:
            out = with_retry(lambda: run(["bash", pq, "add-issue", str(n)], "item"), "item")
            try:
                item_id = json.loads(out).get("item_id") or ""
            except (ValueError, AttributeError):
                item_id = ""
            if not item_id:
                raise StepFailed("item", "no_item_id")
        with_retry(lambda: run(["bash", pq, "update-field", item_id, "status", status], "status"),
                   "status")
        print("AUDIT_STATUS_SET:%d:%s" % (n, status))

    # after the status write: epics_audit_due lists open epics only, so an
    # epic closed before a failed status write would never be listed again
    if verdict == "COMPLETE":
        if marker_exists and is_open:
            # closed out before, and open now: a person reopened it
            print("AUDIT_EPIC_KEPT:%d:marker_exists" % n)
        elif is_open:
            gh_json(["-X", "PATCH", "repos/%s/issues/%d" % (repo, n)], "epic_close",
                    {"state": "closed", "state_reason": "completed"})
            changed = True
            print("AUDIT_EPIC_CLOSED:%d" % n)
        else:
            print("AUDIT_EPIC_ALREADY_CLOSED:%d" % n)

    if verdict == "INCOMPLETE":
        if any(block_reason(run_id) in b for b in bodies):
            print("AUDIT_BLOCK_EXISTS:%d" % n)
        else:
            post_comment(repo, n, block_body(run_id), "block_comment")
            changed = True
            print("AUDIT_BLOCK_POSTED:%d" % n)

    if marker_exists:
        print("AUDIT_MARKER_EXISTS:%d:%s:run=%s" % (n, verdict, run_id))
    else:
        body = marker(run_id, verdict) + ("\n" + gaps_text if gaps_text else "")
        post_comment(repo, n, body, "marker")
        changed = True
        print("AUDIT_MARKER_POSTED:%d:%s:run=%s" % (n, verdict, run_id))

    print("AUDIT_CLOSED%s:%d:%s:run=%s" % ("" if changed else "_ALREADY", n, verdict, run_id))


def main(argv):
    n, verdict, gaps_path, expect = parse_args(argv)
    if autonomous():
        refuse(n, "autonomous")
    gaps_text = read_gaps(n, gaps_path) if gaps_path is not None else None
    repo = os.environ.get("AUDIT_CLOSE_REPO") or "cfg-is/cfgms"
    pq = os.environ["AUDIT_CLOSE_PROJECT_QUEUE"]
    helper = os.environ["AUDIT_CLOSE_PIPELINE_HELPER"]
    run_row = find_run(n, helper, expect)
    try:
        close_out(repo, n, verdict, gaps_text, run_row, pq)
    except StepFailed as exc:
        if RATE_LIMIT_RE.search(exc.text):
            reset = getattr(exc, "reset", None)
            when = (datetime.fromtimestamp(reset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if reset else "unknown")
            print("AUDIT_CLOSE_FAILED:%d:%s:rate_limited reset=%s" % (n, exc.step, when))
            return EXIT_RATE
        print("AUDIT_CLOSE_FAILED:%d:%s:error" % (n, exc.step))
        return EXIT_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
