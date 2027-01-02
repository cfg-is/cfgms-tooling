#!/usr/bin/env python3
"""
audit_close.py: the closeout of one epic audit (cfgms-tooling issue #150).

  po-act.sh audit-close <N> --verdict COMPLETE|INCOMPLETE [--gaps-file <path>]
                         [--scope in|out] [--closeout-file <path>] [--expect-run <run id>]
                         [--base <sha>] [--mode full|incremental|light]
                         [--repaired <id>,<id>...] [--listed <id>,<id>...]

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

--scope (INCOMPLETE only; canon decisions/2026-12-20-pipeline-speed-plan.md
item 2): `in` when every gap is inside the epic's declared scope. The block
comment then says that orc starts a fix run (`po-act.sh dispatch --epic <N>
--audit-fix <run id>`, which epic_audit.py fix-check allows only on this
marker), not that the founder decides. `out` (or no --scope) keeps the
founder's gate. The base (the origin commit the audit verified; the next audit
checks what changed since it) and the mode come from the record that
epic_audit.py context wrote, so orc passes neither. --base is read only when
there is no record; one that differs from the record is refused
(`base_mismatch:<recorded>`). The marker:
  <!-- cfgms-owner-epic-audit run=<id> verdict=<V>[ scope=in|out][ base=<sha>][ mode=<m>] -->
With AUDIT_CONTEXT_DIR set (po-act.sh sets it), the mode comes from the
record epic_audit.py context wrote for this run (<dir>/epic-<N>.json); no
record, or one for another run, means full. A --mode that disagrees is
refused (`mode_mismatch:<recorded>`); without --mode the recorded one is used.

A COMPLETE needs (checked before anything is written; a replay of a recorded
COMPLETE needs none): every open finding to repair named in --repaired
(`<PR>-<8 hex>`, comma list; repair_findings.py: the findings that a PASS review of a
merged slice PR of the epic left open, read again now and joined with the ids of
the audit-context record; `repair_open (<ids>)`; `repair_unknown (<why>)` when they
cannot be read, which is never counted as none; a PR without the heading adds
none), or in --listed: a wording point that is not repaired and waits on the
shared list of the notes folder (repair_findings.py `listable`; refused with
`listed_unknown_id (<ids>)`, `listed_can_hurt (<ids>)`, `listed_not_on_list
(<ids>)` or `listed_unreadable (<why>)`; the closeout comment then ends with a
line that names these ids as not repaired, and AUDIT_LISTED:<N>:<ids> is
printed); --mode (the workflow's mode; refused when it differs from
the record); a record of exactly this audit (this run id, a manual id too), at
most 24 hours old (`complete_needs_context:no_record|other_run|stale`); a
`full` audit, or the `light` audit of a fix issue with one merged slice
(epic_audit.py context decides): a repeat (`incremental`) audit is refused
(`complete_needs_full_audit`) and leaves <dir>/epic-<N>-full.json, so the next
audit-context makes a full audit; a known base (`complete_needs_base`: the
fetch failed); and origin/main at close time: the base must be on it, and no
commit since may touch a path of the epic's `## Files In Scope`
(`complete_head_moved`; unrelated PRs landing do not stop a close; an epic
with no Files In Scope cannot be attributed and closes; `complete_head_unknown`
when git cannot say). A record serves one close-out and is removed after it. An
INCOMPLETE without a base is recorded without one. A full or light audit
recorded removes the note.
--closeout-file (COMPLETE): the closeout comment, checked like the gaps file
and posted before the epic is closed. --expect-run manual-<yyyymmddThhmm>: an
audit that the founder asked for; it needs no ended run (a live run or lease
still refuses) and takes the epic's record. A later audit of the same run
replaces an INCOMPLETE marker when its base is a newer origin commit
(AUDIT_CLOSE_REPO_DIR: a descendant of the old base) and for an INCOMPLETE
with the same scope when the base differs; a COMPLETE is never replaced
(`audited_as:COMPLETE`), and an INCOMPLETE that does not follow is refused
(`audited_as:INCOMPLETE`).
A marker with a repeated key counts as no marker. For one run the newest
marker wins: a call whose verdict and scope differ from the newest marker
of the run posts a new marker (and block comment) after it.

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

Each step prints one line (AUDIT_BASE:<N>:<sha>, before the marker line, when
the audit has a base: the one that `dispatch --audit-base` takes): AUDIT_EPIC_CLOSED:<N> | AUDIT_EPIC_ALREADY_CLOSED:<N> |
AUDIT_EPIC_KEPT:<N>:marker_exists,
AUDIT_STATUS_SET:<N>:<status> | AUDIT_STATUS_KEPT:<N>:marker_exists,
AUDIT_BLOCK_POSTED:<N> | AUDIT_BLOCK_EXISTS:<N>,
AUDIT_MARKER_POSTED:<N>:<verdict>:run=<id> | AUDIT_MARKER_EXISTS:<N>:<verdict>:run=<id>.

Refusals: AUDIT_CLOSE_REFUSED:usage, :<N>:verdict_required,
:<N>:complete_takes_no_gaps_file, :<N>:incomplete_needs_gaps_file,
:<N>:complete_takes_no_scope (exit 2);
:<N>:gaps_file_missing | gaps_file_not_regular | gaps_file_too_large |
gaps_file_not_utf8 | gaps_file_control_chars (NUL or a C0 control other than
tab and newline) | gaps_file_empty | gaps_file_has_marker |
gaps_file_secret:<rule> (a credential shape of STRICT_SECRET_RULES, checked
by `pipeline-helper.sh secret-check`; the gap text goes into a public
comment) | gaps_secret_check_failed (the check did not run) | incomplete_takes_no_repaired
| incomplete_takes_no_listed | listed_and_repaired (one id in both flags) (exit 2) | autonomous (CFGMS_AUTONOMOUS set, not
empty/0/false/no) and the run refusals above (exit 3).
COMPLETE is refused while a held question of the epic is open (canon
2026-12-09-an-epic-closes-only-when-each-held-question-is-settled; open_held):
settled only when a canon decision, or a `Settled held question:` line of an
epic body written only by Reeve's App (body_settles), names its file (also for
a held file that cannot be parsed, when its name `<date>-<epic>-...` ties it
to the epic; one without such an answer still refuses);
:<N>:held_open (<file>, ...) | :<N>:held_unknown:<why> (exit 3).

Environment (po-act.sh sets these): AUDIT_CLOSE_REPO, AUDIT_CLOSE_PROJECT_QUEUE,
AUDIT_CLOSE_PIPELINE_HELPER, CFGMS_FSM_RUNS_DIR, AUDIT_CLOSE_MEMORY_DIR,
AUDIT_CLOSE_CANON_DIR.
"""
import fnmatch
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

import repair_findings  # noqa: E402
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
SCOPES = ("in", "out")
REPAIR_ID_RE = re.compile(r"^[1-9][0-9]{0,9}-[0-9a-f]{8}$")
MODES = ("full", "incremental", "light")
# The run id of an audit that the founder asked for (orc.md "Epic audit").
MANUAL_RUN_RE = re.compile(r"^manual-[0-9]{8}T[0-9]{4}Z?$")
# A context record older than this is not the audit being closed out.
RECORD_MAX_AGE_SECS = 24 * 3600
RECORD_MAX_BYTES = 32 * 1024
FULL_MARKER_RE = re.compile(
    r"<!-- cfgms-owner-epic-audit run=([A-Za-z0-9][A-Za-z0-9._-]*)((?: [a-z]+=[A-Za-z0-9._-]+)*) -->")
ATTR_RE = re.compile(r" ([a-z]+)=([A-Za-z0-9._-]+)")
BASE_RE = re.compile(r"^[0-9a-f]{40}$")
RETRY_AFTER_RE = re.compile(r"retry-after:?\s*(\d+)", re.I)
# The credential-shape check of pipeline-helper.sh (secret-check), used, not
# copied: always the helper beside this file, never a test stand-in.
SECRET_CHECK_HELPER = HERE / "pipeline-helper.sh"
HELD_MAX = 64 * 1024
DECISION_MAX = 256 * 1024
SETTLED_PREFIX = "Settled held question:"
BODY_EDITS_QUERY = ("query($owner: String!, $name: String!, $n: Int!) { repository(owner: $owner, "
                    "name: $name) { issue(number: $n) { body author { __typename login } "
                    "userContentEdits(first: 100) { totalCount nodes { editor { __typename login } diff } } "
                    "} } }")

EXIT_USAGE, EXIT_REFUSED, EXIT_FAILED, EXIT_RATE = 2, 3, 1, 75


class StepFailed(Exception):
    def __init__(self, step, text):
        super().__init__(step)
        self.step = step
        self.text = text or ""


def refuse(n, reason, rc=EXIT_REFUSED):
    print("AUDIT_CLOSE_REFUSED:%s%s" % ("%d:" % n if n is not None else "", reason))
    sys.exit(rc)


def marker(run_id, verdict, scope=None, base=None, mode=None):
    attrs = "".join(" %s=%s" % (k, v) for k, v in (("scope", scope), ("base", base), ("mode", mode))
                    if v)
    return "<!-- cfgms-owner-epic-audit run=%s verdict=%s%s -->" % (run_id, verdict, attrs)


def block_reason(run_id, scope=None):
    if scope == "in":
        return ("Epic audit of owner run %s: INCOMPLETE. Every gap is inside the epic's "
                "scope: orc starts a fix run." % run_id)
    return ("Epic audit of owner run %s: INCOMPLETE. No new owner run starts until "
            "the founder decides." % run_id)


def block_body(run_id, scope=None):
    # The body of `po-act.sh block <N> <reason>`; an in-scope audit goes to
    # orc's fix run, not to the founder.
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    tail = ("_A fix run by orc; no founder start._" if scope == "in"
            else "_Escalated to founder by PO cycle._")
    return "## Pipeline blocked — %s\n\n%s\n\n%s\n" % (ts, block_reason(run_id, scope), tail)


# --- arguments -----------------------------------------------------------

def parse_args(argv):
    if not argv or not re.fullmatch(r"[1-9][0-9]{0,9}", argv[0]):
        refuse(None, "usage", EXIT_USAGE)
    n = int(argv[0])
    verdict, gaps, expect, scope, base, mode, closeout = None, None, None, None, None, None, None
    repair, listed = [], []
    rest = argv[1:]
    while rest:
        flag = rest[0]
        if (flag not in ("--verdict", "--gaps-file", "--expect-run", "--scope", "--base", "--mode",
                         "--closeout-file", "--repaired", "--listed")
                or len(rest) < 2):
            refuse(None, "usage", EXIT_USAGE)
        if flag == "--verdict":
            verdict = rest[1]
        elif flag == "--gaps-file":
            gaps = rest[1]
        elif flag == "--closeout-file":
            closeout = rest[1]
        elif flag == "--repaired":
            repair = rest[1].split(",")
            if not all(REPAIR_ID_RE.match(i) for i in repair):
                refuse(None, "usage", EXIT_USAGE)
        elif flag == "--listed":
            listed = rest[1].split(",")
            if not all(REPAIR_ID_RE.match(i) for i in listed):
                refuse(None, "usage", EXIT_USAGE)
        elif flag == "--scope":
            scope = rest[1]
            if scope not in SCOPES:
                refuse(None, "usage", EXIT_USAGE)
        elif flag == "--mode":
            mode = rest[1]
            if mode not in MODES:
                refuse(None, "usage", EXIT_USAGE)
        elif flag == "--base":
            base = rest[1]
            if not BASE_RE.match(base):
                refuse(None, "usage", EXIT_USAGE)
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
    if verdict == "COMPLETE" and scope is not None:
        refuse(n, "complete_takes_no_scope", EXIT_USAGE)
    if verdict == "INCOMPLETE" and closeout is not None:
        refuse(n, "incomplete_takes_no_closeout_file", EXIT_USAGE)
    if verdict == "INCOMPLETE" and repair:
        refuse(n, "incomplete_takes_no_repaired", EXIT_USAGE)
    if verdict == "INCOMPLETE" and listed:
        refuse(n, "incomplete_takes_no_listed", EXIT_USAGE)
    if set(repair) & set(listed):
        refuse(n, "listed_and_repaired", EXIT_USAGE)
    return n, verdict, gaps, expect, scope, base, mode, closeout, set(repair), set(listed)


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


def read_gaps(n, path, what="gaps_file"):
    """The gap text (`what` names the refusals; the closeout text too): a plain UTF-8 file (no link), at most 16 KiB, with at
    least one line that is not white space, and no audit marker (a marker in
    the gaps would count for its run in the preflight)."""
    try:
        # O_NONBLOCK: a FIFO at the path cannot hang the open
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        refuse(n, what + "_missing")
    except OSError:
        refuse(n, what + "_not_regular")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            refuse(n, what + "_not_regular")
        data = os.read(fd, GAPS_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > GAPS_MAX_BYTES:
        refuse(n, what + "_too_large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        refuse(n, "gaps_file_not_utf8")
    if any(ord(c) < 0x20 and c not in "\t\n" for c in text):
        refuse(n, what + "_control_chars")
    if not text.strip():
        refuse(n, what + "_empty")
    if "cfgms-owner-epic-audit" in text:
        refuse(n, what + "_has_marker")
    rc, line = secret_rule_hit(text)
    if rc == 1 and re.fullmatch(r"SECRET_RULE:[a-z0-9-]+", line):
        refuse(n, what + "_secret:%s" % line.split(":", 1)[1])
    if not (rc == 0 and line == "SECRET_CLEAN"):
        refuse(n, what.split("_")[0] + "_secret_check_failed")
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
    if expect is not None and MANUAL_RUN_RE.match(expect):
        # an audit that the founder asked for: it needs no ended run (the
        # live checks above still hold); the item comes from the newest run
        newest = sorted(runs, key=lambda r: r.get("created") or 0)[-1] if runs else {}
        return {"run_id": expect, "item_id": newest.get("item_id") or ""}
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


def post_comment(repo, n, body, step):
    gh_json(["-X", "POST", "repos/%s/issues/%d/comments" % (repo, n)], step, {"body": body})


# --- main -----------------------------------------------------------------

def _read_text(path, cap, strict=False):
    """Text of a regular file (no link), at most `cap` bytes; None when it is
    not one or (strict) not UTF-8."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, cap)
    finally:
        os.close(fd)
    try:
        return data.decode("utf-8", errors="strict" if strict else "replace")
    except UnicodeDecodeError:
        return None


def _front_matter(text):
    """{key: value} of the front matter (BOM and a trailing ` # comment`
    dropped), or None when there is none."""
    lines = (text or "").lstrip("\ufeff").split("\n")
    if lines[0].strip() != "---":
        return None
    fm = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fm
        k, sep, v = line.partition(":")
        if sep:
            fm[k.strip()] = re.sub(r"\s+#.*$", "", v.strip()).strip().strip("'\"")
    return None


HELD_NAME_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-([0-9]+)-")


def _held_meta(name, path):
    """(epics, outcome) of a held file. `epics` is the set of epic numbers the
    file is unknown for (outcome None), the set of its one epic with its
    outcome, or None when no epic can be read (unknown for every epic). The
    front matter `epic:` and the judge's name form `<date>-<epic>-` must agree
    when both are readable; if they differ the file is unknown for both."""
    fm = _front_matter(_read_text(path, HELD_MAX, strict=True)) or {}
    e_fm = fm.get("epic", "")
    e_fm = int(e_fm) if re.fullmatch(r"[0-9]+", e_fm) else None
    m = HELD_NAME_RE.match(name)
    e_name = int(m.group(1)) if m else None
    epics = {e for e in (e_fm, e_name) if e is not None}
    if not epics:
        return None, None
    outcome = fm.get("outcome", "").lower()
    if len(epics) == 1 and e_fm is not None and outcome in ("held", "decided", "sent-back"):
        return epics, outcome
    return epics, None


FACTS_SUFFIX = "-owner-facts.md"


def _facts_note(name, held_dir, held_names):
    """True for an owner's fact note beside a judge's question: the name form
    <date>-<epic>-...-owner-facts.md, front matter with no `outcome` and no
    other epic, that names a question file of the same epic in the folder
    whose outcome can be read. The note is not a question; the question that
    it names still counts."""
    m = HELD_NAME_RE.match(name)
    if not m or not name.endswith(FACTS_SUFFIX):
        return False
    epic = int(m.group(1))
    fm = _front_matter(_read_text(os.path.join(held_dir, name), HELD_MAX, strict=True))
    if not fm or "outcome" in fm or fm.get("epic", str(epic)) != str(epic):
        return False
    text = "\n".join(fm.values())
    return any(_held_meta(q, os.path.join(held_dir, q)) in
               [({epic}, o) for o in ("held", "decided", "sent-back")]
               for q in held_names
               if q != name and q.endswith(".md") and _names(text, q))


def _names(text, name):
    """True when `name` is a whole token of `text` (not part of a longer name)."""
    return re.search(r"(?<![A-Za-z0-9._-])%s(?![A-Za-z0-9_~-]|\.[A-Za-z0-9])" % re.escape(name),
                     text) is not None


def open_held(n, memory, canon, settle=None):
    """(open held file names, None) or (None, why). A held file is
    <memory>/held/*.md with `epic: n` and `outcome: held`; any held/*.md that
    cannot be read or parsed makes the answer unknown for the epic it names (by
    front matter or by the name form <date>-<epic>-; for every epic when it
    names none, for both when they differ), but not an owner's fact note
    (_facts_note). A held file is settled when a
    canon decisions/*.md names its file name. An unparsable file that the name
    form ties to the epic is settled the same way, or when settle([name])
    (the `Settled held question:` line of the epic body) names it."""
    held_dir = os.path.join(memory or "", "held")
    dec_dir = os.path.join(canon or "", "decisions")
    if not memory or not os.path.isdir(held_dir):
        return None, "no_memory_dir"
    if not canon or not os.path.isdir(dec_dir):
        return None, "no_canon_dir"
    try:
        held_names = sorted(os.listdir(held_dir))
        dec_names = sorted(os.listdir(dec_dir))
    except OSError:
        return None, "unreadable"
    found, bad = [], []
    for name in held_names:
        if not name.endswith(".md"):
            continue
        epics, outcome = _held_meta(name, os.path.join(held_dir, name))
        if epics is None or (outcome is None and n in epics):
            if _facts_note(name, held_dir, held_names):
                continue
            m = HELD_NAME_RE.match(name)
            if m and int(m.group(1)) == n:
                bad.append(name)
                continue
            return None, "unparsable (%s)" % re.sub(r"[^A-Za-z0-9._-]", "?", name)
        if outcome == "held" and n in epics:
            found.append(name)
    if not found and not bad:
        return [], None
    canon_text = "\n".join(_read_text(os.path.join(dec_dir, d), DECISION_MAX) or ""
                           for d in dec_names if d.endswith(".md"))
    for name in bad:
        if not _names(canon_text, name) and not (settle and name in settle([name])):
            return None, "unparsable (%s)" % re.sub(r"[^A-Za-z0-9._-]", "?", name)
    return [name for name in found if not _names(canon_text, name)], None


def _settled_lines(body):
    return [ln for ln in body.splitlines() if ln.startswith(SETTLED_PREFIX)]


def reeve_added_lines(issue, rest_body, is_reeve):
    """The `Settled held question:` lines of the body that Reeve's App added.
    A line counts when the version before a Reeve edit lacks it, that edit's
    body (the `diff` field, the body after the edit) has it, and every later
    version, up to the current body, has it byte for byte. The version before
    the oldest edit is not readable, so the oldest edit counts only when
    Reeve's App also wrote the original. An incomplete or unreadable edit
    history, or a REST body that differs from the GraphQL one: none."""
    edits = issue["userContentEdits"]
    nodes = edits["nodes"]
    body = issue.get("body")
    if (not isinstance(nodes, list) or not isinstance(body, str) or body != (rest_body or "")
            or not isinstance(edits.get("totalCount"), int) or edits["totalCount"] > len(nodes)):
        return set()
    # the API lists the newest edit first
    versions = []  # (editor is Reeve, set of lines)
    for e in reversed(nodes):
        if not isinstance(e, dict) or not isinstance(e.get("diff"), str):
            return set()
        versions.append((is_reeve(e.get("editor")), set(_settled_lines(e["diff"]))))
    if versions and nodes[0].get("diff") != body:
        return set()  # the newest edit is not the current body
    original_reeve = is_reeve(issue.get("author"))
    out = set()
    for line in _settled_lines(body):
        first = next((i for i, (_, ls) in enumerate(versions) if line in ls), None)
        if first is None:
            ok = original_reeve and not versions
        elif first == 0:
            ok = versions[0][0] and original_reeve
        else:
            ok = versions[first][0]
        if ok and first is not None and not all(line in ls for _, ls in versions[first:]):
            ok = False
        if ok:
            out.add(line)
    return out


def body_settles(repo, n, names, rest_body=None):
    """The `names` that a line starting `Settled held question:` of epic n's
    body names, counting only the lines Reeve's App added
    (reeve_added_lines). Any read or check that fails: none."""
    owner, _, name = repo.partition("/")
    try:
        import adr_publish  # noqa: E402
        if rest_body is None:
            rest_body = gh_json(["repos/%s/issues/%d" % (repo, n)], "issue_read").get("body")
        issue = gh_json(["graphql", "-f", "query=%s" % BODY_EDITS_QUERY, "-F", "owner=%s" % owner,
                         "-F", "name=%s" % name, "-F", "n=%d" % n],
                        "body_edits")["data"]["repository"]["issue"]
        lines = [ln[len(SETTLED_PREFIX):]
                 for ln in reeve_added_lines(issue, rest_body, adr_publish._is_reeve)]
    except Exception:  # noqa: BLE001 -- any failure leaves the question open
        return set()
    return {x for x in names if any(_names(ln, x) for ln in lines)}


def held_gate(n, repo):
    """Refuse (change nothing) while a held question of epic n is open."""
    names, why = open_held(n, os.environ.get("AUDIT_CLOSE_MEMORY_DIR"),
                           os.environ.get("AUDIT_CLOSE_CANON_DIR"),
                           lambda ns: body_settles(repo, n, ns))
    if why:
        refuse(n, "held_unknown:%s" % why)
    if names:
        settled = body_settles(repo, n, names)
        names = [x for x in names if x not in settled]
    if names:
        refuse(n, "held_open (%s)" % ", ".join(re.sub(r"[^A-Za-z0-9._-]", "?", x) for x in names))


def autonomous():
    v = (os.environ.get("CFGMS_AUTONOMOUS") or "").strip().lower()
    return v not in ("", "0", "false", "no")


def newest_marker(bodies, run_id):
    """The attributes of the newest well-formed marker for `run_id` in
    `bodies`, or None. A marker with a repeated key is no marker."""
    newest = None
    for body in bodies:
        for m in FULL_MARKER_RE.finditer(body):
            if m.group(1) != run_id:
                continue
            attrs = {}
            for k, v in ATTR_RE.findall(m.group(2) or ""):
                if k in attrs:
                    attrs = None
                    break
                attrs[k] = v
            if attrs is not None:
                newest = attrs
    return newest


def record_path(n):
    d = os.environ.get("AUDIT_CONTEXT_DIR") or ""
    return os.path.join(d, "epic-%d.json" % n) if d else None


def context_mode(n, run_id, mode):
    """(mode, base, why): the mode and the origin commit that audit-context
    recorded for exactly this audit (`run_id`, a manual id too) in the last
    24 hours. `why` names the reason there is none (no_record, other_run,
    stale, bad_mode); then the mode is full and there is no base."""
    path = record_path(n)
    if not path:
        return mode, None, "no_record"
    why, recorded, base = None, "full", None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        fd = None
        why = "no_record"
    except OSError:
        refuse(n, "context_record_unreadable")
    if fd is not None:
        with os.fdopen(fd) as fh:
            try:
                rec = json.loads(fh.read(RECORD_MAX_BYTES))
            except ValueError:
                rec = None
        if not isinstance(rec, dict):
            refuse(n, "context_record_unreadable")
        at = rec.get("at")
        if rec.get("run") != run_id:
            why = "other_run"
        elif not isinstance(at, (int, float)) or not (0 <= time.time() - at <= RECORD_MAX_AGE_SECS):
            why = "stale"
        elif rec.get("mode") not in MODES:
            why = "bad_mode"
        else:
            recorded = rec["mode"]
            if BASE_RE.match(str(rec.get("base") or "")):
                base = rec["base"]
    if why:
        # no record of this audit (a replay after the record was used up): the
        # mode the caller names is all there is; a COMPLETE is refused later
        return (mode or recorded), None, why
    if mode is not None and mode != recorded:
        refuse(n, "mode_mismatch:%s" % recorded)
    return recorded, base, why


def record_repair(n):
    """The finding to repair ids that audit-context recorded (none when there is no
    record, or none in it)."""
    path = record_path(n)
    try:
        with open(path, "rb") as fh:
            ids = json.loads(fh.read(RECORD_MAX_BYTES)).get("repair")
    except (OSError, ValueError, AttributeError, TypeError):
        return set()
    return {i for i in ids if isinstance(i, str) and REPAIR_ID_RE.match(i)} if isinstance(ids, list) else set()


def by_pr(ids):
    return sorted(ids, key=lambda i: (int(i.split("-")[0]), i.split("-")[1]))


def listed_gate(n, listed, items):
    """None, or the refusal text: a --listed id that is no open finding of a
    review now, that a review does not call harmless, or that the shared
    wording list does not name."""
    points, why = repair_findings.wording_points(os.environ.get("AUDIT_CLOSE_MEMORY_DIR"))
    if why:
        return "listed_unreadable (%s)" % why
    known = {i["id"]: i for i in items}
    bad = {}
    for iid in listed:
        reason = (repair_findings.listable(n, known[iid], points) if iid in known
                  else "unknown_id")
        if reason:
            bad.setdefault(reason, []).append(iid)
    for reason in ("unknown_id", "can_hurt", "not_on_list"):
        if reason in bad:
            return "listed_%s (%s)" % (reason, ", ".join(by_pr(bad[reason])))
    return None


def listed_line(listed):
    return ("On the shared wording list, not repaired yet: %s. One later change repairs the "
            "whole list.\n" % ", ".join(by_pr(listed)))


def repair_gate(repo, n, repaired, listed=frozenset()):
    """None, or the refusal text: an open finding to repair (read again now, and
    the ids of the record) that neither --repaired nor --listed names, a
    --listed id that may not stay open, or an unknown state."""
    items, why = repair_findings.collect(
        repo, n, lambda args: gh_json(args, "repair"), read_comments,
        repair_findings.run_pr_numbers(epic_runs(runindex.list_runs(), n)))
    if why:
        return "repair_unknown (%s)" % why
    ids = {i["id"] for i in items} | record_repair(n)
    if listed:
        why = listed_gate(n, listed, items)
        if why:
            return why
    left = by_pr(ids - repaired - listed)
    return "repair_open (%s)" % ", ".join(left) if left else None


def files_in_scope(body):
    """The path patterns of the `## Files In Scope` section of an issue body:
    the first backticked text of each list item, else its first word."""
    pats, inside = [], False
    for line in (body or "").splitlines():
        if line.startswith("## "):
            inside = line.strip().lower() == "## files in scope"
            continue
        if not inside:
            continue
        m = re.match(r"\s*[-*]\s+(?:`([^`]+)`|(\S+))", line)
        if m:
            p = re.sub(r":[0-9][0-9,-]*$", "", (m.group(1) or m.group(2) or "").strip())
            if p and p.lower() != "none":
                pats.append(p)
    return pats


def in_scope(path, pats):
    for p in pats:
        q = p.rstrip("/")
        if path == q or path.startswith(q + "/") or fnmatch.fnmatchcase(path, p):
            return True
    return False


def head_check(n, base, body):
    """None when a COMPLETE from an audit at origin commit `base` may close
    the epic now, else the reason. origin/main is fetched; `base` must be on
    it. Commits that landed since only matter when one changed a path of the
    epic's `## Files In Scope` (head_moved): on a busy main unrelated PRs do
    not stop a close, a change inside the scope means audit again. An epic
    with no Files In Scope cannot be attributed, so it closes, and says so
    (AUDIT_HEAD_UNCHECKED) when commits landed since `base`."""
    d = os.environ.get("AUDIT_CLOSE_REPO_DIR") or ""

    def git(*args):
        try:
            return subprocess.run(["git", "-C", d, "-c", "core.quotepath=false"] + list(args),
                                  capture_output=True, text=True, timeout=CALL_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            return None
    if not d or not base:
        return "head_unknown"
    for args in (["fetch", "--quiet", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main"],
                 ["merge-base", "--is-ancestor", base, "origin/main"]):
        r = git(*args)
        if r is None or r.returncode != 0:
            return "head_unknown"
    r = git("diff", "--no-ext-diff", "--no-textconv", "--name-only", base, "origin/main", "--")
    if r is None or r.returncode != 0:
        return "head_unknown"
    pats = files_in_scope(body)
    changed = [f for f in r.stdout.splitlines() if f]
    if pats and any(in_scope(f, pats) for f in changed):
        return "head_moved"
    if not pats and changed:
        print("AUDIT_HEAD_UNCHECKED:%d:no_files_in_scope" % n)
    return None


def full_hint(n):
    """The path of the note `audit-close` leaves when it refused a COMPLETE
    from a repeat audit: the next audit-context makes a full audit."""
    d = os.environ.get("AUDIT_CONTEXT_DIR") or ""
    return os.path.join(d, "epic-%d-full.json" % n) if d else None


def is_ancestor(old, new):
    d = os.environ.get("AUDIT_CLOSE_REPO_DIR") or ""
    if not d:
        return False
    try:
        r = subprocess.run(["git", "-C", d, "merge-base", "--is-ancestor", old, new],
                           capture_output=True, timeout=CALL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def newer_head(new, old):
    """True when an audit at origin commit `new` follows one at `old`: `new`
    is known, differs and (with AUDIT_CLOSE_REPO_DIR) descends from `old`."""
    if not new:
        return False
    if not old:
        return True
    if new == old:
        return False
    d = os.environ.get("AUDIT_CLOSE_REPO_DIR") or ""
    if not d:
        return True
    try:
        r = subprocess.run(["git", "-C", d, "merge-base", "--is-ancestor", old, new],
                           capture_output=True, timeout=CALL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def close_out(repo, n, verdict, gaps_text, run_row, pq, scope=None, base=None, mode=None,
              closeout_text=None, record_why=None, base_given=False, repaired=frozenset(),
              listed=frozenset()):
    run_id = run_row["run_id"]
    changed = False

    issue = gh_json(["repos/%s/issues/%d" % (repo, n)], "issue_read")
    is_open = str(issue.get("state") or "").lower() == "open"
    if verdict == "INCOMPLETE" and not is_open:
        refuse(n, "epic_closed")

    bodies = trusted_bodies(read_comments(repo, n))
    verdicts = set()
    for body in bodies:
        for m in MARKER_RE.finditer(body):
            if m.group(1) == run_id:
                verdicts.add(m.group(2) or "unknown")
    other = sorted(verdicts - {verdict})
    # A COMPLETE is never replaced. An INCOMPLETE is replaced by an audit at a
    # newer origin commit (a repeat audit of the same run); without one it is
    # refused.
    last = newest_marker(bodies, run_id)
    if other and not (other == ["INCOMPLETE"] and verdict == "COMPLETE"
                      and newer_head(base, (last or {}).get("base"))):
        refuse(n, "audited_as:%s" % ",".join(other))
    # the newest marker of the run wins: the same verdict with another scope
    # (INCOMPLETE: or another base) is a new close-out, posted after the old
    # marker
    marker_exists = (last is not None and last.get("verdict") == verdict
                     and (verdict == "COMPLETE"
                          or (last.get("scope") == scope and (base is None or last.get("base") == base))))

    if verdict == "COMPLETE" and not marker_exists:
        # Only the audit just made may close: a fresh record of exactly this
        # audit, a full (or light) mode, a known base, and no change in the
        # epic's scope since. All checked before anything is written.
        if record_why:
            refuse(n, "complete_needs_context:%s" % record_why)
        if mode not in ("full", "light"):
            hint = full_hint(n)
            if hint:
                try:
                    Path(hint).parent.mkdir(parents=True, exist_ok=True)
                    Path(hint).write_text(json.dumps({"run": run_id, "at": time.time()}) + "\n")
                except OSError:
                    pass
            refuse(n, "complete_needs_full_audit")
        if not base or not base_given:
            refuse(n, "complete_needs_base")
        why = head_check(n, base, str(issue.get("body") or ""))
        if why:
            refuse(n, "complete_" + why)
        why = repair_gate(repo, n, repaired, listed)
        if why:
            refuse(n, why)
        if listed:
            print("AUDIT_LISTED:%d:%s" % (n, ",".join(by_pr(listed))))
            # the record says what is true: these are open, not repaired
            closeout_text = (closeout_text + "\n" if closeout_text else "") + listed_line(listed)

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
            if closeout_text and not any(b.strip() == closeout_text.strip() for b in bodies):
                post_comment(repo, n, closeout_text, "closeout")
                print("AUDIT_CLOSEOUT_POSTED:%d" % n)
            gh_json(["-X", "PATCH", "repos/%s/issues/%d" % (repo, n)], "epic_close",
                    {"state": "closed", "state_reason": "completed"})
            changed = True
            print("AUDIT_EPIC_CLOSED:%d" % n)
        else:
            print("AUDIT_EPIC_ALREADY_CLOSED:%d" % n)

    if verdict == "INCOMPLETE":
        if any(block_reason(run_id, scope) in b for b in bodies):
            print("AUDIT_BLOCK_EXISTS:%d" % n)
        else:
            post_comment(repo, n, block_body(run_id, scope), "block_comment")
            changed = True
            print("AUDIT_BLOCK_POSTED:%d" % n)

    if base:
        print("AUDIT_BASE:%d:%s" % (n, base))  # orc passes it as `dispatch --audit-base`
    if marker_exists:
        print("AUDIT_MARKER_EXISTS:%d:%s:run=%s" % (n, verdict, run_id))
    else:
        body = marker(run_id, verdict, scope, base, mode) + ("\n" + gaps_text if gaps_text else "")
        post_comment(repo, n, body, "marker")
        changed = True
        print("AUDIT_MARKER_POSTED:%d:%s:run=%s" % (n, verdict, run_id))

    print("AUDIT_CLOSED%s:%d:%s:run=%s" % ("" if changed else "_ALREADY", n, verdict, run_id))


def main(argv):
    n, verdict, gaps_path, expect, scope, base, mode, closeout_path, repaired, listed = parse_args(argv)
    if autonomous():
        refuse(n, "autonomous")
    gaps_text = read_gaps(n, gaps_path) if gaps_path is not None else None
    closeout_text = (read_gaps(n, closeout_path, "closeout_file")
                     if closeout_path is not None else None)
    repo = os.environ.get("AUDIT_CLOSE_REPO") or "cfg-is/cfgms"
    if verdict == "COMPLETE":
        held_gate(n, repo)
    pq = os.environ["AUDIT_CLOSE_PROJECT_QUEUE"]
    helper = os.environ["AUDIT_CLOSE_PIPELINE_HELPER"]
    run_row = find_run(n, helper, expect)
    if verdict == "COMPLETE" and mode is None:
        refuse(n, "complete_needs_mode", EXIT_USAGE)
    mode, rec_base, record_why = context_mode(n, run_row["run_id"], mode)
    base_given = bool(base)
    if base and rec_base and base != rec_base:
        # the audit's own base (the workflow's baseSha) may be newer than the
        # record's, never older: a second audit-context moves the record up
        if not is_ancestor(rec_base, base):
            refuse(n, "base_mismatch:%s" % rec_base)
    else:
        base = rec_base or base
    hint = full_hint(n)
    try:
        close_out(repo, n, verdict, gaps_text, run_row, pq, scope, base, mode, closeout_text,
                  record_why, base_given, repaired, listed)
        # a record serves one close-out
        for path in ([record_path(n)] if not record_why and record_path(n) else []) + \
                ([hint] if hint and not record_why and mode in ("full", "light") else []):
            try:
                os.unlink(path)
            except OSError:
                pass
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
