#!/usr/bin/env python3
"""
epic: the driver of one `epic` run (epic-mode design §1-§8).

One run holds one owner session and many slices. This module connects the
parts that exist on their own:

    owner.py          which owner turn comes next, the event queue
    owner_session.py  the owner container and one turn
    submit.py         the owner's slice-submit requests and the answers
    slices.py         the state machine of each slice
    snapshot / validator / publish   the same code a story run uses

The run has three phases, recorded as `transition` records like a story run:

    PREPARE ─gates_ok─▶ OWNER ─done─▶ REPORT
       │                  └─failed──▶ FAILED
       └─gate_refused──▶ REFUSED

OWNER is one loop on the supervisor's main thread. Each pass it

  1. takes the result of a finished validator,
  2. moves every slice that needs a supervisor step (VALIDATE, SYNC, PUBLISH),
  3. answers new slice-submit requests (the snapshot is taken here, while
     `slice-submit` waits in the container),
  4. looks at the pull request of every published slice: merged, closed, and
     for a slice in LANDING the signals of landing.py (checks failed, review
     findings, removed from the merge queue),
  5. takes the result of a finished owner turn, and when no turn runs asks
     `owner.next_step` what comes next.

Beside the loop run threads that only wait for a container: the owner's turn
and up to VALIDATORS_PER_RUN validators (design §8). Every record is written
by the main thread.

Restart. Everything the loop needs is rebuilt from state.jsonl, and the
slice book sends the parent events a crash cut off. A slice left
in SNAPSHOT goes to REJECTED(interrupted): its snapshot would be of a later
workspace than the one the owner submitted. Requests found at a restart are
answered "submit again". A turn that was open is run again with the same
events (at least once, never zero times); the turn script's lock makes that
wait while the old process still runs.

Work in progress: at the end of each owner turn, and when the run ends
FAILED, the workspace is snapshot and pushed to feature/epic-<N>-wip, never
forced (push_wip). A later run of the epic is told where it is
(deliver_wip_note). No pull request is opened for it. The branches stay
after the run (REPORT included): they are for the epic's next run until the
epic is closed.

Not in this module: the owner's read-only GitHub token, ledger and board
records.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import cilog                         # noqa: E402
import ciflake                       # noqa: E402
import landing                       # noqa: E402
import outputs                       # noqa: E402
import protected_approval            # noqa: E402
import owner as O                    # noqa: E402
import owner_session                 # noqa: E402
import publish                       # noqa: E402
import retry_rule                    # noqa: E402
import safefs                        # noqa: E402
import slices as S                   # noqa: E402
import snapshot                      # noqa: E402
import state as statemod             # noqa: E402
import stop_request                  # noqa: E402
import submit                        # noqa: E402
import transitions as T              # noqa: E402
import validator                     # noqa: E402
import wake                          # noqa: E402
import warm                          # noqa: E402
import workflow_pins                 # noqa: E402
import agent_session                 # noqa: E402
import adapters                      # noqa: E402
import banned_phrases                # noqa: E402
import basebranch                    # noqa: E402
import gitops                        # noqa: E402
import runindex                      # noqa: E402
import publicguard                   # noqa: E402
import workkey                       # noqa: E402

# supervisor.py is the program that starts this module. When it runs as a
# script it is the module `__main__`; a second import under its own name would
# give two copies of its exception classes (Interrupted, Refused).
_main = sys.modules.get("__main__")
if hasattr(_main, "Supervisor") and hasattr(_main, "Interrupted"):
    sup = _main
else:
    import supervisor as sup         # noqa: E402

OWNER = "OWNER"
TICK_SECS = float(os.environ.get("CFGMS_FSM_EPIC_TICK_SECS", "2"))
LANDING_POLL_SECS = float(os.environ.get("CFGMS_FSM_EPIC_LANDING_POLL_SECS", "60"))
CAPACITY_RETRY_SECS = float(os.environ.get("CFGMS_FSM_EPIC_CAPACITY_RETRY_SECS", "30"))
# A busy host capacity lock (another validator or review-pr is between its
# capacity check and its container start) is tried again sooner.
CAPACITY_LOCK_RETRY_SECS = float(os.environ.get("CFGMS_FSM_EPIC_CAPACITY_LOCK_RETRY_SECS", "5"))
#: The most seconds that write_checks_log spends reading CI jobs and logs
#: (the loop waits meanwhile), and the most for one read.
CHECKS_LOG_BUDGET_SECS = 150
CHECKS_LOG_READ_SECS = 60
#: CFGMS_FSM_CI_RERUN=0 (or false, off, no) turns off the one rerun of the
#: failed CI jobs of a head that looks like a flake (ciflake.py).
CI_RERUN_ENV = "CFGMS_FSM_CI_RERUN"
#: The most seconds to wait for the workflow runs of a head to end before the
#: failed jobs are rerun (GitHub refuses a run that is in progress); then the
#: owner is woken as before. The most seconds from the rerun request until
#: GitHub shows a new attempt of every run, and until all of them end.
CI_RERUN_WAIT_SECS = float(os.environ.get("CFGMS_FSM_CI_RERUN_WAIT_SECS", "3600"))
CI_RERUN_START_SECS = float(os.environ.get("CFGMS_FSM_CI_RERUN_START_SECS", "600"))
CI_RERUN_FINISH_SECS = float(os.environ.get("CFGMS_FSM_CI_RERUN_FINISH_SECS", "7200"))
#: The runs of the rerun passed but the rollup of the head still says failed:
#: the most seconds to wait for GitHub to show it before the owner is woken.
CI_RERUN_SETTLE_SECS = float(os.environ.get("CFGMS_FSM_CI_RERUN_SETTLE_SECS", "180"))
#: The most seconds for all the GitHub reads of one rerun decision, and of one
#: look at a rerun that runs. Over it, the owner is woken as before.
CI_RERUN_DECIDE_SECS = float(os.environ.get("CFGMS_FSM_CI_RERUN_DECIDE_SECS", "60"))
CI_RERUN_FOLLOW_SECS = 30.0


def ci_now():
    """The time to compare with a stored time, for the limits of the rerun
    (a stored time is always the real one). A test moves it forward by
    writing seconds to the file named by CFGMS_FSM_CI_RERUN_SKEW_FILE, so no
    test waits for a limit in real time."""
    skew = 0.0
    path = os.environ.get("CFGMS_FSM_CI_RERUN_SKEW_FILE")
    if path:
        try:
            skew = max(0.0, float(Path(path).read_text().strip() or 0))
        except (OSError, ValueError):
            skew = 0.0
    return time.time() + skew


CiRerunTimeout = ciflake.CiRerunTimeout
#: The `ci_rerun` phases after which nothing more is done for the head.
CI_RERUN_FINAL = frozenset({"skipped", "refused", "passed", "failed_again", "not_started",
                            "timed_out"})


def ci_rerun_enabled():
    return os.environ.get(CI_RERUN_ENV, "1").strip().lower() not in ("0", "false", "off", "no")
#: How often a slice in NEEDS_OWNER(checks_failed) fetches the base branch to
#: see whether it moved (check_base_moved). A fetch, so not at every poll.
BASE_MOVED_POLL_SECS = float(os.environ.get("CFGMS_FSM_EPIC_BASE_MOVED_POLL_SECS", "600"))
BUSY_RETRY_SECS = float(os.environ.get("CFGMS_FSM_EPIC_BUSY_RETRY_SECS", "30"))
DONE_CAP = 64 * 1024
#: The most validators one run runs at a time (CFGMS_FSM_VALIDATORS_PER_RUN,
#: default 2; 1 is one at a time). Each start still needs the host capacity
#: gate, and a run's second validator waits while another epic run waits for
#: its first (runindex.first_validator_waiting).
VALIDATORS_PER_RUN_ENV = "CFGMS_FSM_VALIDATORS_PER_RUN"
DEFAULT_VALIDATORS_PER_RUN = 2


def validators_per_run():
    v = os.environ.get(VALIDATORS_PER_RUN_ENV, "").strip()
    return int(v) if v.isdigit() and int(v) >= 1 else DEFAULT_VALIDATORS_PER_RUN


#: Orc wakes (`po-act.sh wake`, wake.py) delivered to the owner per slice and
#: round. A wake changes no slice state and spends no round and no wake of
#: the slice's own budget, so this bounds the turns orc can start.
ORC_WAKE_LIMIT = 2

#: "1": start the owner with the host's credentials file when the long-life
#: token is there and cannot be read. For a host that has no other way.
ALLOW_CREDENTIALS_FILE_ENV = "CFGMS_FSM_ALLOW_CREDENTIALS_FILE"
#: A token read that timed out is tried again this often, with this wait.
TOKEN_TIMEOUT_RETRIES = 2
TOKEN_RETRY_SECS = float(os.environ.get("CFGMS_FSM_EPIC_TOKEN_RETRY_SECS", "10"))
TOKEN_UNREADABLE_TEXT = (
    "The long-life Claude token of this host is there, but this process cannot read it "
    "({why}). The owner is not started with the short-life credentials file: that login "
    "ends in the middle of an epic. The token is sealed with the TPM, which only group "
    "tss can read: start the run with po-act.sh from a shell of an account in group tss "
    "(po-act.sh changes to the group by itself when the account is a member). "
    "CFGMS_FSM_ALLOW_CREDENTIALS_FILE=1 starts the owner with the credentials file.")
LOGIN_FAILED_TEXT = (
    "Claude Code refused the login of the owner (the turn log has the line). A new turn "
    "gets the same refusal, so the run ends. Repair the login on the host, then start "
    "the epic again.")


def token_must_be_read(why):
    """The host has the long-life token and this process cannot read it
    (`why` from Services.claude_token is not "absent"). The credentials file
    is a short-life login: an owner session that outlives it stops in the
    middle of the epic, so the owner is not started with it."""
    return why != "absent" and os.environ.get(ALLOW_CREDENTIALS_FILE_ENV) != "1"


#: Refusals by the public-text check of a private run that cost no round,
#: for each slice (guard_free_base).
GUARD_FREE_ROUNDS = 5
#: Returns to the owner after a repeated OOM kill or Go test timeout that cost
#: no round, for each slice (kill_free_base). A real hang must end somewhere.
KILL_FREE_ROUNDS = 2


class PrivateKeyMismatch(RuntimeError):
    """The private flag, token and number of a run do not agree
    (workkey.check_params). Nothing is written to GitHub."""


class ParentUnclear(Exception):
    """The supervisor cannot say what a `--builds-on` slice is measured
    against: the slice it builds on does not apply on the base of the
    workspace, or the workspace is on an older develop commit than that
    slice."""


class TokenUnreadable(Exception):
    """The long-life token is on the host and cannot be read. `why` is the
    reason from Services.claude_token (decrypt_failed, timeout)."""

    def __init__(self, why):
        super().__init__(why)
        self.why = why
#: First line of validate.log when a slice is REJECTED because an OOM kill or
#: a Go test timeout came back on the validator's free retry of the same head.
REPEATED_KILL_NOTE = "OOM/timeout repeated on the same head; likely the candidate"
#: The mode of a recorded snap_patch_id (`git patch-id --verbatim`). A value
#: without it is of another mode and is computed again, never compared.
PATCH_ID_PREFIX = "verbatim:"
#: Files in canon and memory smaller than this are not compared with the
#: candidate: an empty file or a one-line file is equal to many public files.
PRIVATE_MIN_BYTES = 64
PRIVATE_MAX_BYTES = 5 * 1024 * 1024
PRIVATE_MAX_FILES = 20000
PRIVATE_MAX_TOTAL_BYTES = 256 * 1024 * 1024
#: Author and committer date of the commit a `--builds-on` slice is measured
#: against when it is built for a submit (`parent_for_workspace`).
BUILT_PARENT_DATE = "2000-01-01T00:00:00+0000"

#: A network step of SYNC or PUBLISH (fetch, ls-remote, push, a GitHub call)
#: that fails is tried again; a slice that fails NET_RETRIES times takes
#: `error` in SYNC and `step_failed` in PUBLISH.
NET_RETRY_SECS = float(os.environ.get("CFGMS_FSM_EPIC_NET_RETRY_SECS", "30"))
NET_RETRY_MAX_SECS = 600.0
#: The wait grows with every try (30 s, 60 s, ... at most 10 min): 30 tries
#: are about four hours.
NET_RETRIES = 30
#: Agent definitions passed to the owner session from the harness, when the
#: cfgms checkout has them. A definition of the same name in the workspace
#: does not replace them.
HARNESS_AGENTS = ("owner", "judge")
#: The end reason of a run that orc ended (`po-act.sh stop-run`, stop_request.py).
STOPPED_BY_ORC = "stopped_by_orc"


def slice_branch(epic, number):
    return f"feature/epic-{int(epic)}-slice-{int(number)}"


def wip_branch(epic):
    """The branch on GitHub that keeps the owner's work in progress
    (push_wip). No pull request is opened for it. A change under .github/
    is never pushed to it, whatever the epic's allowlist says
    (WIP_REFUSED_PREFIXES): a workflow file on a pushed branch can run on
    that push with the repository's secrets, before any validation."""
    return f"feature/epic-{int(epic)}-wip"


def run_wip_branch(epic, run_id):
    """The WIP branch of one run, used when the shared one (wip_branch)
    holds an earlier run's files that this run's workspace does not have:
    pushing there would hide them from the next run (push_wip)."""
    return f"{wip_branch(epic)}-{run_id}"


def is_wip_branch(epic, name):
    """True for wip_branch(epic) and for run_wip_branch(epic, <run id>) where
    the run id has the exact shape of state.new_run_id for this epic's key
    (`epic-<N>-<YYYYMMDD>T<HHMMSS>Z-<6 hex>`). A person's branch such as
    `feature/epic-<N>-wip-notes` is not one."""
    run_id = rf"epic-{int(epic)}-[0-9]{{8}}T[0-9]{{6}}Z-[0-9a-f]{{6}}"
    return bool(re.fullmatch(re.escape(wip_branch(epic)) + rf"(-{run_id})?", name or ""))


#: The first words of the owner event that names an earlier run's work in
#: progress (deliver_wip_note); a PREPARE that runs again queues no second one.
WIP_EVENT_PREFIX = "Work in progress of an earlier run of this epic"
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
#: A WIP push with a change under these paths is refused whole, also when the
#: epic's `## Protected Paths` unlocks them for slices (a slice is validated
#: before it is pushed; a WIP commit is not).
WIP_REFUSED_PREFIXES = (".github/",)


def wip_blocking(violations):
    """The snapshot violations that stop a WIP push. A file that the
    snapshot left out (over the size cap, a special file, a nested
    repository) is not in the tree, so it does not stop it; every other
    violation is a path that must never reach GitHub unchecked (a protected
    path, a credential-like name, a link that leaves the repository, the
    changed-bytes cap)."""
    return [v for v in violations
            if not v.reason.endswith("(left out)") and not v.reason.startswith("nested git")]


def wip_event_text(heads):
    """The owner event for the WIP branches of earlier runs: `heads` is
    [(branch, sha)]. Every part is the supervisor's own: branch names it
    checked (is_wip_branch) and checked commit ids."""
    names = "; ".join(f"branch {b}, commit {s[:12]}" for b, s in heads)
    return (f"{WIP_EVENT_PREFIX} is on GitHub: {names}. This /workspace is a fresh clone "
            f"and does not have it. For each branch, run `git fetch origin <branch>` and take "
            f"what still applies (`git diff HEAD FETCH_HEAD`, `git checkout FETCH_HEAD -- "
            f"<path>`) before you build it again. The supervisor pushes your workspace to "
            f"such a branch at the end of each turn.")


#: Parts of git's error text (LC_ALL=C, lower case) for a gate fetch that
#: cannot reach the remote now: the run is deferred (base_branch_fetch_failed).
#: git prints "unable to access '<url>': <cause>"; the cause is matched.
#: Every other fetch error (a login that fails, a repository that is not
#: found, ...) is prepare_error, and the item is set Blocked.
NETWORK_FETCH_ERRORS = (
    "could not resolve host",
    "connection timed out",
    "operation timed out",
    "connection refused",
    "failed to connect to",
    "network is unreachable",
)


def fetch_error_kind(stderr):
    """"missing_ref" (the remote has no such branch), "network"
    (NETWORK_FETCH_ERRORS) or None (any other error) for the stderr bytes of
    a failed fetch. gitops runs git with LC_ALL=C, so the text is git's own
    English text on every host."""
    err = (stderr or b"").decode("utf-8", "replace").lower()
    if "couldn't find remote ref" in err:
        return "missing_ref"
    if any(m in err for m in NETWORK_FETCH_ERRORS):
        return "network"
    return None

MEMORY_SYNC = Path(__file__).resolve().parent.parent / "memory-sync.py"


def quarantine_memory_git(memory_dir):
    """Move a `.git` entry at the top of the memory folder away with
    `memory-sync.py quarantine-top-git` (the one helper that the launch and
    resume gates of po-act.sh use too). Returns (exit code, line): 0 moved
    or nothing there, 3 no trusted git directory of the notes (notes-setup
    not done), 4 the entry cannot be moved, 5 the state directory of
    notes-sync overlaps the memory folder. The git directory and the state
    directory are the ones that notes-sync uses."""
    home = os.path.expanduser("~")
    git_dir = os.environ.get("CFGMS_MEMORY_GIT_DIR") or os.path.join(home, ".local/state/cfgms/memory-git")
    state = os.environ.get("CFGMS_MEMORY_STATE_DIR") or os.path.join(home, ".local/state/cfgms/memory-sync")
    sd, md = os.path.realpath(state), os.path.realpath(memory_dir)
    if sd == md or sd.startswith(md + os.sep) or md.startswith(sd + os.sep):
        return 5, "STATE_DIR_IN_FOLDER"          # agents would write the host's records
    if not os.path.lexists(os.path.join(memory_dir, ".git")):
        return 0, "NONE"
    try:
        r = subprocess.run([sys.executable, str(MEMORY_SYNC), "quarantine-top-git", "--git-dir", git_dir,
                            "--work-tree", memory_dir, "--state-dir", state],
                           capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 4, f"NOT_MOVABLE:{type(exc).__name__}"
    line = (r.stdout.decode("utf-8", "replace").strip().splitlines() or [""])[-1]
    if r.returncode not in (0, 3, 4, 5):
        err = r.stderr.decode("utf-8", "replace").strip().replace("\n", " | ")
        return 4, f"NOT_MOVABLE:memory-sync.py exited {r.returncode}: {err[-200:]}"
    return r.returncode, line[:300]


#: The violation text for a protected path that the run's allowlist does not
#: name (rejected.md, read by the owner).
PROTECTED_REASON = ("protected path not unlocked: only `## Protected Paths` unlocks it "
                    "(`## Files In Scope` unlocks only the root dependency manifests)")

#: The owner follow-up marker as a first line, in any case or spacing.
_OWNER_FOLLOWUP_LINE_RE = re.compile(r"<!--\s*owner-followup\s*-->", re.I)
#: The marker of a private item (any case, any spacing, anywhere in the body).
PRIVATE_MARKER_RE = re.compile(r"<!--\s*private-security-draft\s*-->", re.I)
#: The first line of a follow-up that a private run files (file_followups).
PRIVATE_MARKER_LINE = "<!-- private-security-draft -->"


def is_owner_followup_body(body):
    """True when the first non-blank line of the body is the owner follow-up
    marker (`outputs.OWNER_FOLLOWUP_MARKER`, written by `file_followups`),
    in any case or spacing."""
    for line in (body or "").splitlines():
        line = line.replace("﻿", "").strip()
        if line:
            return bool(_OWNER_FOLLOWUP_LINE_RE.fullmatch(line))
    return False


def protected_allowlist(tooling_root, body, extra_protected=(), *, issue=None, title=None,
                        approval_dir=None):
    """The protected paths an owner run may change (design §7), each once.
    `protected_allowlist_checked` without the approval state."""
    return protected_allowlist_checked(tooling_root, body, extra_protected, issue=issue,
                                       title=title, approval_dir=approval_dir)[0]


def protected_allowlist_checked(tooling_root, body, extra_protected=(), *, issue=None,
                                title=None, approval_dir=None):
    """(paths, approval state, detail): the protected paths an owner run may
    change (design §7), each once: every protected path of the body's
    `## Protected Paths` section, then each path of its `## Files In Scope`
    section that is one of `snapshot.FILES_IN_SCOPE_UNLOCKS` (the root
    dependency manifests; a dependency-bump issue lists them there). Files In
    Scope unlocks nothing else: an owner must not be able to change the rules
    it runs under. Both sections are read with the story flow's parser.
    Entries are normalised as `snapshot.filter_entries` does (`./go.mod` is
    `go.mod`), and only paths that are protected (`snapshot.PROTECTED_GLOBS`
    plus `extra_protected`, the run's gate scripts) are kept, so the list is
    what the run unlocked. `filter_entries` allows only an exact path: a glob
    or a directory allows nothing, and the checks for `.git`, gitlinks,
    symlinks and credential-like names come before the allowlist.

    `## Protected Paths` unlocks a path only when this host holds a person's
    approval record for `issue` whose hash equals the hash of the body
    read now with `title`, the title the owner start writes to spec.md
    (`protected_approval.check`), and
    the path is one the record lists. The approval state is
    `protected_approval.APPROVED`, NO_SECTION, NO_RECORD, CHANGED,
    OLD_FORMAT or INVALID; any state but APPROVED unlocks nothing
    through the section, and so do `issue` None and `title` None. `approval_dir` None is
    the host's directory (`protected_approval.approval_dir`); a test passes
    its own.

    A body that is still an owner's follow-up draft (first line
    `<!-- owner-followup -->`) unlocks nothing through `## Protected Paths`,
    with or without a record: an owner must not be able to grant a later
    owner access to the rules owners run under. `outputs.parse_followups`
    already removes the section from every follow-up; this is the second
    layer. Its state is NO_SECTION."""
    named, state, detail = [], protected_approval.NO_SECTION, ""
    if not is_owner_followup_body(body):
        try:
            pf = sup._load_preflight(tooling_root)
            section = protected_approval.section_text(body, pf)
            if section is not None:
                if issue is None:
                    state, detail = protected_approval.INVALID, "no issue number"
                elif not isinstance(title, str):
                    state, detail = protected_approval.INVALID, "no issue title"
                else:
                    d = approval_dir if approval_dir is not None else protected_approval.approval_dir()[0]
                    state, rec, detail = protected_approval.check(issue, title, body, pf, d, sup.REPO)
                    if state == protected_approval.APPROVED:
                        approved = {snapshot.normalize_allow_path(p) for p in rec["paths"]}
                        named = [p for p in pf.extract_scope_paths(section)
                                 if snapshot.normalize_allow_path(p) in approved]
        except Exception as exc:
            named, state, detail = [], protected_approval.INVALID, f"{type(exc).__name__}"
    in_scope = [p for p in sup.scope_allowlist(tooling_root, body)
                if snapshot.normalize_allow_path(p) in snapshot.FILES_IN_SCOPE_UNLOCKS]
    protected = tuple(snapshot.PROTECTED_GLOBS) + tuple(extra_protected)
    out = []
    for path in list(named) + in_scope:
        path = snapshot.normalize_allow_path(path)
        if path and path not in out and snapshot.is_protected(path, protected):
            out.append(path)
    return out, state, detail


def parse_agent_definition(text):
    """{"description", "prompt"[, "model"][, "tools"]} from an agent .md file,
    or None when it has no front matter."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    try:
        end = lines.index("---", 1)
    except ValueError:
        return None
    meta = {}
    for ln in lines[1:end]:
        key, sep, val = ln.partition(":")
        if sep and key.strip() and not key.startswith((" ", "\t", "#")):
            meta[key.strip()] = val.strip().strip('"').strip("'")
    out = {"description": meta.get("description", ""),
           "prompt": "\n".join(lines[end + 1:]).strip() + "\n"}
    if meta.get("model"):
        out["model"] = meta["model"]
    if meta.get("tools"):
        out["tools"] = [t.strip() for t in meta["tools"].split(",") if t.strip()]
    return out


#: files that a tool writes: their lines are not real content for `real_line`
GENERATED_RE = re.compile(r"\.pb\.go$|_gen\.go$|\.sum$|lock(\.json|\.yaml)?$|\.lock$")
_BOILERPLATE_RE = re.compile(r"(import|package|from|using|#include|#import|require)\b")
#: lines that every Go file has: they say nothing about where content came from
_COMMON_RE = re.compile(
    r"(if err != nil \{|return nil, err|return err|return nil|return false|return true|"
    r"defer cancel\(\)|defer \w+(\.\w+)*\.(Close|Unlock|RUnlock|Done)\(\)|t\.Helper\(\)|"
    r"\} else \{|\} else if .*\{|for _, \w+ := range \w+(\.\w+)* \{|"
    r"ctx, cancel := context\.With\w+\(.*\)|t\.Parallel\(\)|"
    r"require\.NoError\(t, err\)|assert\.NoError\(t, err\))")
#: a line that the base branch has this often (or more) in all its files is not rare
RARE_BELOW = 3


def real_line(text):
    """True for a line with real content: 12 characters or more (trimmed), with
    a word in it. A lone brace, an import, a blank line and a generated-code
    marker are not content."""
    t = text.strip()
    return (len(t) >= 12 and re.search(r"[A-Za-z]{3}", t) is not None
            and not _BOILERPLATE_RE.match(t) and not _COMMON_RE.fullmatch(t)
            and "Code generated" not in t and "DO NOT EDIT" not in t)


def public_claim(text):
    """The claim as it goes into a pull request: sanitised like every agent
    text, without a marker that makes GitHub skip the checks (the body can
    become a squash commit message), and without the line the supervisor
    itself writes to mark a pull request as made by a run."""
    text = outputs.sanitize(text)
    text = submit._SKIP_RE.sub("(skip marker removed)", text)
    return text.replace("FSM run:", "FSM run (quoted):")


def normalise(data):
    """Bytes as the private-text rule compares them: no byte-order mark, line
    ends as LF, no white space at the end of a line or at the two ends of the
    text. A copy that an editor saved with other line ends, a mark at the
    start or trimmed lines is still a copy."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    lines = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    return b"\n".join(ln.rstrip() for ln in lines).strip()


class PrivateText:
    """The content of the canon and memory directories, to compare with what
    is about to be published.

    What the rule gives: a changed file whose content is the same as a whole
    private file (after `normalise`) is found, and so is a claim that holds a
    whole private file. What it does not give: a part of a file, an edited
    copy, a quoted or indented copy, another encoding, a file under
    PRIVATE_MIN_BYTES or over PRIVATE_MAX_BYTES (`truncated` is then set). It
    is a net for the careless copy, not a guard against an owner that wants
    to leak.

    The memory directory is written by the owner: no link is followed, sizes
    are capped, and a file that cannot be read is skipped.
    """

    TOO_LARGE = object()

    def __init__(self, *dirs):
        self.digests = set()
        self.texts = []          # normalised content of the files a claim could hold
        self.truncated = False
        files = total = 0
        for root in dirs:
            for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if d != ".git")
                files += 1                       # a directory counts: the walk is bounded too
                for name in sorted(filenames):
                    files += 1
                    if files > PRIVATE_MAX_FILES or total > PRIVATE_MAX_TOTAL_BYTES:
                        self.truncated = True
                        return
                    data = self._read(os.path.join(dirpath, name))
                    if data is None:
                        continue
                    if data is self.TOO_LARGE:
                        self.truncated = True    # a private file the rule cannot compare
                        continue
                    total += len(data)
                    norm = normalise(data)
                    if len(norm) < PRIVATE_MIN_BYTES:
                        continue
                    self.digests.add(hashlib.sha256(norm).hexdigest())
                    if len(norm) <= submit.CLAIM_CAP:
                        self.texts.append(norm)

    @staticmethod
    def _read(path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return None
            if st.st_size > PRIVATE_MAX_BYTES:
                return PrivateText.TOO_LARGE
            data = b""
            while len(data) <= PRIVATE_MAX_BYTES:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                data += chunk
            return data if len(data) <= PRIVATE_MAX_BYTES else PrivateText.TOO_LARGE
        except OSError:
            return None
        finally:
            os.close(fd)

    def is_copy(self, data):
        """`data` (bytes) is the content of a private file."""
        norm = normalise(data)
        return len(norm) >= PRIVATE_MIN_BYTES and hashlib.sha256(norm).hexdigest() in self.digests

    def holds_copy(self, text):
        """`text` (str) holds the whole content of a private file."""
        norm = normalise(text.encode("utf-8", "replace"))
        return any(t in norm for t in self.texts)


class EpicSupervisor(sup.Supervisor):
    def __init__(self, run, services=None, out=None):
        super().__init__(run, services=services, out=out)
        p = self.params
        self.epic = int(p["epic"])
        self.name = owner_session.container_name(self.epic)
        # A run that builds a private item (fsm/workkey.py): its key error,
        # when the private flag, the token and the number do not agree. Such a
        # run is refused at PREPARE and ended at the start of the loop, and
        # it writes nothing to GitHub (is_private raises).
        try:
            self.private, self.token = workkey.check_params(p)
            self.key_error = ""
        except workkey.WorkKeyError as exc:
            self.private, self.token, self.key_error = True, None, str(exc)
        self.book = S.SliceBook(run, round_budget=int(p.get("round_budget", S.DEFAULT_ROUND_BUDGET)),
)
        self.olog = O.OwnerLog(run)
        self.inbox = submit.Inbox(run)
        self.validated = {}       # (slice, round) -> {"base", "tree", ...}
        self.heads = {}           # slice -> the commit that is its pull request's head
        self.pushed_at = {}       # slice -> when that commit was pushed
        self._ci_rerun = {}       # (slice, head) -> the last ci_rerun note of that head
        self._ci_poster = None          # the login the flake issues are trusted by, read once
        self._ci_passed_at = {}   # (slice, head) -> when the rerun's runs passed and the rollup still failed
        self._job_logs = {}       # CI job id -> its log, read for a rerun decision (ci_rerun_decide)
        self._trusted = {}        # GitHub login -> may post a review verdict
        self._publish_started = {}  # (slice, round) -> when its publish began
        self.containers = 0       # owner containers started in this run
        self.orc_wakes = {}       # (slice, round) -> orc wakes delivered (ORC_WAKE_LIMIT)
        self._wake_stuck = set()  # request files that could not be removed
        self._wake_answered = False  # the request in hand has its result line
        for rec in run.records():
            if rec.get("type") == "slice_validated":
                self.validated[(rec["slice"], rec["round"])] = rec
            elif rec.get("type") == "slice_published":
                self.heads[rec["slice"]] = rec["sha"]
                self.pushed_at[rec["slice"]] = rec.get("started") or rec["ts"]
            elif rec.get("type") == "owner_container":
                self.containers += 1
            elif rec.get("type") == "note" and isinstance(rec.get("ci_rerun"), dict):
                d = rec["ci_rerun"]
                self._ci_rerun[(d.get("slice"), d.get("head"))] = d
            elif rec.get("type") == "note" and isinstance(rec.get("orc_wake"), dict):
                w = rec["orc_wake"]
                key = (w.get("slice"), w.get("round"))
                self.orc_wakes[key] = self.orc_wakes.get(key, 0) + 1
        self._turn = None         # {"turn", "kind", "thread", "result", "submits"}
        self._vals = {}           # validate_seq -> {"slice", "round", "tree", "base", "seq", ...}
        self.max_validators = validators_per_run()
        self._landing_due = {}
        self._base_due = {}       # slice -> when check_base_moved fetches again
        self._base_tips = {}      # slice -> (round, staked base tip, base_moved fired)
        self._net_due = {}        # slice -> when a failed network step is tried again
        self._net_tries = {}
        self._capacity_due = 0.0
        self._pending_clone = None  # a clone kept across lock-busy tries
        self._noted = set()
        self._stop = threading.Event()
        self.warm = warm.Warmer(run, self.svc.docker, self.name, self.transcript, self.log,
                                 stopped=self._stop)

    def transcript(self):
        """The host path of the owner session's transcript, or None."""
        sdir, sid = self.x.get("session_dir"), self.olog.session_id
        return Path(sdir) / "-workspace" / f"{sid}.jsonl" if sdir and sid else None

    # --- phase records ------------------------------------------------------------
    def _phase(self, event, to, reason=""):
        frm = self.state
        if to in T.TERMINAL:
            self.x["final_reason"] = reason
        self.state = to
        self.run.append("transition", frm=frm, event=event, to=to, kind="", reason=reason,
                        guard="", info={}, ctx=self.ctx.to_dict())
        self.log(f"{frm} --{event}--> {to}{' reason=' + reason if reason else ''}")

    def board_status(self, status):
        """Set the epic's project item to `status`. The preflight reads the
        item: Ready means "an owner may start", so a run that started or that
        ended FAILED must not leave it at Ready. The write is best effort: a
        write that fails is recorded and logged, and never fails the run.
        Nothing is posted on the issue."""
        item = self.params.get("item_id")
        ok = False
        error = ""
        try:
            ok = bool(item) and bool(self.svc.board.update_field(item, "status", status))
            if not ok:
                error = (getattr(self.svc.board, "last_error", "") or "") if item else "no item id"
        except Exception as exc:
            text = " ".join("".join(c if c.isprintable() else " " for c in str(exc)).split())
            error = f"{type(exc).__name__}: {text[:300]}"
        if ok:
            self.run.append("note", board_status=status, ok=ok)
        else:
            self.run.append("note", board_status=status, ok=ok, error=error)
            self.log(f"board: the epic item was not set to {status}; set it by hand"
                     + (f" ({error})" if error else ""))
        return ok

    # --- a private run -------------------------------------------------------------
    def is_private(self):
        """True for a run that builds a private item. Raises
        PrivateKeyMismatch when its keys do not agree: the caller writes
        nothing public (fail closed)."""
        if self.key_error:
            raise PrivateKeyMismatch(self.key_error)
        return self.private

    def slice_branch(self, n):
        if self.is_private():
            return workkey.slice_branch(self.token, n)
        return slice_branch(self.epic, n)

    def public_run_id(self):
        """The run id as it is written on GitHub (workkey.public_run_id)."""
        if self.is_private():
            return workkey.public_run_id(self.run.run_id, self.token)
        return self.run.run_id

    def guard(self):
        """The publicguard.Guard of a private run (raises GuardUnavailable).
        Read from the run directory at every check, not kept: a file that
        is gone or changed after the submit counts at publish."""
        return publicguard.Guard.load(self.run.path)

    def guard_now(self):
        """guard() with the names of the judge verdicts written so far in
        the run's private epic folder (design c.6)."""
        g = self.guard()
        extra = publicguard.verdict_terms(self.params.get("memory_dir") or "", self.epic)
        return g.with_terms(extra) if extra else g

    def guard_lines(self, hits):
        """The private lines of a refusal (rejected.md only), and a note and
        a log line that name the kinds and places only."""
        self.run.append("note", public_text_refused=[h.to_dict() for h in hits[:50]])
        self.log("public-text check: " + ", ".join(sorted({h.kind for h in hits})))
        return [f"- {h.private_line()}" for h in hits[:100]]

    def ensure_epic_label(self):
        """The issue carries the `epic` label after this, or False. A plain
        issue (a feature or a bug fix with no label) can get an owner
        (EPIC-DESIGN.md §9); the preflight finds a run's epic lists
        (epics_owner_run, epics_audit_due, owner_attention), the story
        dispatch hold and the stalled-dispatch skip by that label. A plain
        issue must carry `internal` (the pipeline's own issues do; an
        outside party cannot set a label): without it the run is refused
        `not_internal` and `epic` is never added. Recorded as a note:
        `epic_label` present, added or failed. A private run has no issue:
        nothing is read or written (`epic_label` private)."""
        if self.is_private():
            self.run.append("note", epic_label="private")
            return True
        try:
            labels = self.github_gate("issue labels", self.svc.gh.issue_labels, self.epic)
            names = [lb.lower() for lb in labels] if labels is not None else None
            if names is not None and "epic" in names:
                self.run.append("note", epic_label="present")
                return True
            if names is not None and "internal" not in names:
                self.run.append("note", epic_label="not_internal")
                raise sup.Refused("not_internal")
            if names is not None and self.github_gate("add label", self.svc.gh.add_issue_label,
                                                       self.epic, "epic"):
                self.run.append("note", epic_label="added")
                return True
        except sup.Refused:
            raise
        except Exception as exc:
            self.log(f"epic label: {type(exc).__name__}: {str(exc)[:300]}")
        self.run.append("note", epic_label="failed")
        self.log("epic label: the issue has no `epic` label and it could not be added")
        return False

    def story_work_in_flight(self):
        """None, or why a story run may be working on this issue now: a
        live `story-<item>` lease (any host) or an unfinished FSM run of
        another mode on this host for the same issue or item. The preflight
        leaves such an issue to the story path; this is the launch-time
        check of the same thing. A lease status that cannot be read is
        "unknown" (fail closed)."""
        item = self.params.get("item_id") or ""
        if item:
            # The key every start makes now (workkey.item_lease_key: a lease
            # is a public ref, so it never names the item), then the old
            # form `story-<item>` that a start before that made.
            try:
                keys = [workkey.item_lease_key("story", item), f"story-{item}"]
            except workkey.WorkKeyError:
                return "unknown"
            for key in keys:
                st, _ = self.github_gate("story lease", self.svc.helper.lease_status, key)
                if st in ("held_by_me", "held_by_other"):
                    return f"{key} lease"
                if st not in ("free", "expired"):
                    return "unknown"
        for r in runindex.unfinished(runindex.list_runs(self.run.base)):
            if r.get("run_id") == self.run.run_id or r.get("mode") == "epic":
                continue
            if str(r.get("issue") or "") == str(self.epic) or (item and r.get("item_id") == item):
                return f"run {r.get('run_id')}"
        return None

    def dependency_hold(self, body):
        """None, or the hold of the issue's `## Dependencies` section: the
        preflight's own owner_dependency_hold over the states that its
        resolve_dependency_states reads (the story dispatch decides with the
        same dependency_blockers), so there is one rule. A file-conflict
        dependency is no hold, whatever its state (open or not read): a
        `file_overlap_with` note records it. A draft dependency
        is resolved through the board service. Fails closed: a preflight
        that cannot be loaded or a read that fails is dependency_unknown."""
        try:
            pf = sup._load_preflight(self.svc.tooling_root)
            story = pf.parse_story({"body": body or "", "number": self.epic})
            degraded = []
            states, drafts, bodies = pf.resolve_dependency_states(
                [story], degraded, get_item=self.svc.board.get_item)
            for line in degraded:
                self.log(f"dependencies: {line}"[:400])
            # a file-conflict dependency is no hold (open or unknown): recorded only
            overlap = pf.owner_file_overlap(story, states)
            if overlap:
                self.run.append("note", file_overlap_with=overlap)
                self.log("dependencies: file overlap only with "
                         + ", ".join(f"#{n}" for n in overlap) + " (no hold)")
            return pf.owner_dependency_hold(self.epic, story, states, drafts, bodies)
        except subprocess.TimeoutExpired:
            raise
        except Exception as exc:
            self.log(f"dependencies: {type(exc).__name__}: {str(exc)[:300]}")
            return {"reason": "dependency_unknown", "blocked_by": [],
                    "dependency_detail": "the dependency check failed"}

    def note_once(self, key, **fields):
        if key not in self._noted:
            self._noted.add(key)
            self.run.append("note", **fields)

    # --- main ---------------------------------------------------------------------
    def drive(self):
        """_drive; a signal (Interrupted) drops the orc wake requests left
        (run_ended), so each still ends in one line when this run is not
        resumed, and kills the run's validators (a resume starts them again).
        The owner container is left as an interrupt leaves it."""
        try:
            return self._drive()
        except sup.Interrupted:
            # a resume starts them again; left running each holds 4 CPUs
            self._kill_validators()
            try:
                self.clear_wakes("run_ended")
            except Exception as exc:
                self._wake_log(f"orc wake: requests not cleared: {type(exc).__name__}")
            raise

    def _drive(self):
        self.restore()
        if self.state == T.PREPARE:
            try:
                self.prepare()
            except sup.Interrupted:
                raise
            except sup.Refused as r:
                self.x["refused_deferred"] = r.deferred
                self.x["refused_exit"] = r.exit_code
                # for the run index: a deferral is tried again, a refusal
                # needs a person (preflight owner_attention)
                self.run.append("note", refused_deferred=bool(r.deferred))
                self._phase("gate_refused", T.REFUSED, r.reason)
            except Exception as exc:
                self.run.append("note", error=f"{type(exc).__name__}: {str(exc)[:800]}",
                                state=self.state)
                self.log(f"host error in PREPARE: {type(exc).__name__}: {exc}")
                self._phase("error", T.FAILED, "prepare_error")
                # FAILED before the gates: if the item stayed Ready, the next
                # cycle starts the same run again, each cycle. REFUSED and
                # deferred write nothing: they are retried.
                self.board_status("Blocked")
        if self.state == OWNER:
            try:
                state, reason = self.loop()
            except sup.Interrupted:
                raise
            except Exception as exc:
                self.run.append("note", error=f"{type(exc).__name__}: {str(exc)[:800]}",
                                state=self.state)
                self.log(f"host error in OWNER: {type(exc).__name__}: {exc}")
                state, reason = T.FAILED, "owner_error"
            self.shutdown()
            self._phase("done" if state == T.REPORT else "failed", state, reason)
            # FAILED after the gates: nobody builds the epic now. REPORT writes
            # nothing: the item stays In Progress until the epic audit.
            # lease_lost writes nothing: another holder can own the item now.
            if state == T.FAILED and reason != "lease_lost":
                self.board_status("Blocked")
        return self.finish()

    # --- PREPARE --------------------------------------------------------------------
    def github_gate(self, what, fn, *args):
        """fn(*args) for a PREPARE gate that asks GitHub (a lease or the
        project item). A call that runs out of time can work at the next
        cycle: the run is deferred, not FAILED."""
        try:
            return fn(*args)
        except subprocess.TimeoutExpired:
            self.log(f"{what}: no answer from GitHub in time")
            raise sup.Refused("github_timeout", deferred=True)

    def prepare(self):
        p, x = self.params, self.x
        x.update({"lease_acquired": bool(p.get("lease_handoff") and p.get("lease_key"))})
        if not agent_session.uid_matches():
            self.run.append("note", warning=f"supervisor uid {os.getuid()} != agent uid "
                                            f"{agent_session.AGENT_UID}: agent files may be unreadable")
        other = statemod.active_run(p["key"], base=self.run.base)
        if other and other != self.run.run_id and statemod.RunDir(other, base=self.run.base).is_locked():
            raise sup.Refused("active_run")
        if self.key_error:
            self.log(f"private run keys: {self.key_error}")
            raise sup.Refused("private_key_mismatch")
        key = p.get("lease_key")
        if self.private and key and key != f"w-{self.token}":
            # a lease is a ref in the public repository: a private run takes
            # only the lease of its public token, never `epic-<N>`
            raise sup.Refused("private_lease_key")
        if not key and os.environ.get("CFGMS_FSM_ALLOW_NO_LEASE") != "1":
            raise sup.Refused("no_lease")
        if key:
            ttl = int(p.get("lease_ttl", sup.LEASE_TTL))
            if p.get("acquire_lease"):
                # Set before the call: when the call runs out of time, the
                # lease can be ours. release() releases it only when the
                # lease status says it is held by this host.
                was_acquired, x["lease_acquired"] = x["lease_acquired"], True
                ok, _line = self.github_gate("lease-acquire", self.svc.helper.lease_acquire, key, ttl)
                if not ok:
                    x["lease_acquired"] = was_acquired
                    raise sup.Refused("lease_held", deferred=True)
            else:
                st, _ = self.github_gate("lease-status", self.svc.helper.lease_status, key)
                if st != "held_by_me":
                    raise sup.Refused("lease_not_held")
                rs, _line = self.github_gate("lease-renew", self.svc.helper.lease_renew, key, ttl)
                if rs == "not_holder":
                    raise sup.Refused("lease_not_held")
            self._last_renew = time.time()
        tok, why = self.read_token()
        if not tok and token_must_be_read(why):
            # refused before anything is started. "timeout" can be gone at
            # the next cycle (deferred); the other reasons are not.
            self.log(TOKEN_UNREADABLE_TEXT.format(why=why))
            raise sup.Refused(f"claude_token_{why}", deferred=(why == "timeout"))
        if not tok and not os.path.isfile(self.svc.credentials_file()):
            raise sup.Refused("creds", deferred=True, exit_code=sup.EXIT_CREDS_DEFERRED)
        # the owner asks kind "launch": once it runs, the review reserve
        # stays free for its validator (start_validation)
        ok, why = self.svc.capacity("launch")
        if not ok:
            raise sup.Refused(f"capacity:{why}"[:120], deferred=True)
        # The spec comes from the project item. For an issue-backed item that
        # IS the issue body: the protection is not the source but who could
        # write it (an epic, or an issue with the `internal` label, which the
        # pipeline locks; ensure_epic_label refuses any other issue).
        if not p.get("item_id"):
            raise sup.Refused("no_epic_item")
        item = self.github_gate("project item", self.svc.board.get_item, p["item_id"])
        if item is None:
            raise sup.Refused("epic_item_unreadable")
        if item.get("issue_num") not in (None, self.epic):
            raise sup.Refused("item_mismatch")
        # A private item is built only by a private run, and a private run
        # builds only a private item with no issue (fail closed both ways).
        marked = bool(PRIVATE_MARKER_RE.search(item.get("body") or ""))
        if marked and not self.private:
            raise sup.Refused("private_item_public_run")
        if self.private and not marked:
            raise sup.Refused("private_run_unmarked_item")
        if self.private and item.get("issue_num") is not None:
            raise sup.Refused("private_item_has_issue")
        if self.private and str((item.get("fields") or {}).get("WorkKey") or "").strip() != self.token:
            # The board's WorkKey is the registry of the token (po-act.sh
            # dispatch --private): a person who changed or cleared it stops
            # the run before anything is public.
            raise sup.Refused("private_work_key_mismatch")
        # An open dependency: the owner would build on code that is not on
        # develop yet. The preflight holds such an issue too; its list can be
        # stale, so the same check runs here (EPIC-DESIGN.md §9).
        hold = self.github_gate("dependencies", self.dependency_hold, item.get("body", ""))
        if hold:
            self.run.append("note", dependency_hold=hold)
            self.log(f"dependencies: {hold['reason']}: {hold.get('dependency_detail', '')}"[:400])
            raise sup.Refused(hold["reason"], deferred=True)
        for name in ("canon_dir", "memory_dir"):
            d = p.get(name)
            if not d or not os.path.isabs(d) or os.path.islink(d) or not os.path.isdir(d):
                raise sup.Refused(f"no_{name}")
        # Agents write the memory folder: a `.git` entry at its top is never
        # trusted. When the trusted git directory of the notes is there, the
        # entry is moved into the quarantine and the run goes on; one owner
        # must not stop the runs of the others.
        qrc, qline = quarantine_memory_git(p["memory_dir"])
        if qrc == 5:
            raise sup.Refused("state_dir_in_folder")
        if qrc == 3:
            raise sup.Refused("memory_dir_has_git")
        if qrc != 0:
            self.log(f"memory folder .git: {qline}")
            raise sup.Refused("memory_dir_git_not_movable")
        if qline.startswith("MOVED:"):
            self.run.append("note", memory_git_quarantined=qline[len("MOVED:"):])
            self.log(f"memory folder: a .git entry was moved to {qline[len('MOVED:'):]}")
        real = [os.path.realpath(p["canon_dir"]), os.path.realpath(p["memory_dir"]),
                os.path.realpath(str(self.run.path))]
        for i, a_ in enumerate(real):
            for b_ in real[i + 1:]:
                if a_ == b_ or a_.startswith(b_.rstrip("/") + "/") or b_.startswith(a_.rstrip("/") + "/"):
                    raise sup.Refused("canon_memory_overlap")
        # The Protected Paths approval records (fsm/protected_approval.py)
        # must not be in, or hold, a folder that the owner container mounts:
        # the owner would then write its own approvals. When the directory
        # cannot be named, the reader below fails closed anyway.
        try:
            adir_real = os.path.realpath(protected_approval.approval_dir()[0])
        except protected_approval.ApprovalError:
            adir_real = None
        if adir_real:
            for a_ in real:
                if (a_ == adir_real or a_.startswith(adir_real.rstrip("/") + "/")
                        or adir_real.startswith(a_.rstrip("/") + "/")):
                    raise sup.Refused("approval_dir_overlap")

        if self.run.repo_dir.exists():
            import shutil
            shutil.rmtree(self.run.repo_dir)
        gitops.init_bare(self.run.repo_dir, self.run.path, self.run.gitconfig)
        publish.write_askpass(self.run.path)
        try:
            develop = self.fetch_develop()
        except subprocess.TimeoutExpired as exc:
            self.log(f"fetch of {p['base_branch']} ran out of time: {str(exc)[:200]}")
            raise sup.Refused("base_branch_fetch_failed", deferred=True)
        except gitops.GitError as exc:
            kind = fetch_error_kind(exc.stderr)
            if kind == "missing_ref":
                raise sup.Refused("base_branch_missing")
            if kind == "network":
                # the remote cannot be reached now: it can be at the next cycle
                self.log(f"fetch of {p['base_branch']} failed (network): {str(exc)[:300]}")
                raise sup.Refused("base_branch_fetch_failed", deferred=True)
            raise              # a login that fails, no such repository, ...: prepare_error
        if not develop:
            raise sup.Refused("base_branch_missing")
        title, body = item.get("title", ""), item.get("body", "")
        x["title"] = title
        if self.private:
            self.prepare_private(title, body)
        # Read once, here. The list is kept in the run's state (ctx.extra)
        # and a resume restores it from state.jsonl; nothing reads the item
        # body again, so a later edit of the issue does not widen this run.
        x["gate_scripts"] = snapshot.makefile_gate_scripts(
            self.repo.git("cat-file", "blob", f"{develop}:Makefile", check=False)
            .stdout.decode("utf-8", "replace"))
        try:
            adir, seam = protected_approval.approval_dir()
        except protected_approval.ApprovalError:
            adir, seam = None, False      # the check fails closed (INVALID)
        if seam:
            self.run.append("note", protected_approval_seam=adir)
            self.log(f"TEST SEAM: Protected Paths approval records are read from {adir}")
        x["allowlist"], pp_state, pp_detail = protected_allowlist_checked(
            self.svc.tooling_root, body, extra_protected=x["gate_scripts"],
            issue=item.get("issue_num"), title=title, approval_dir=adir)
        if pp_state not in (protected_approval.APPROVED, protected_approval.NO_SECTION):
            # The run still starts; the section unlocks nothing.
            text = protected_approval.NOT_APPROVED_TEXT.format(issue=self.epic)
            why = {protected_approval.NO_RECORD: "no approval record",
                   protected_approval.CHANGED: "title or body changed after approval",
                   protected_approval.OLD_FORMAT: "old record format: needs a new judgement"}.get(
                       pp_state, f"record not usable: {pp_detail}")
            if pp_state in (protected_approval.CHANGED, protected_approval.OLD_FORMAT):
                self.log(f"PROTECTED_STALE:#{self.epic}:{why}")
            self.run.append("note", protected_paths_unapproved=f"{text} ({why})"[:400])
            self.log(f"{text} ({why})"[:400])
            x["protected_paths_unapproved"] = f"{text} ({why})"[:400]
        snapshot.materialize_workspace(self.repo, self.run.path, self.run.workspace, develop,
                                       develop, p["branch"], publish.PUBLIC_URL,
                                       populate=self.tooling_populate(develop),
                                       base_branch=p["base_branch"])
        x["workspace_develop"] = develop
        safefs.fresh_dir(self.run.out_dir)
        cdir = self.run.context_dir
        safefs.write_file(cdir, "spec.md", f"# {title}\n\n{body}\n")
        self.deliver_retry_note(cdir)
        self.deliver_wip_note()
        safefs.write_file(cdir, "session.json", json.dumps({
            "run_id": self.run.run_id, "mode": "epic", "kind": "owner", "epic": self.epic,
            **({"private": True} if self.private else {}),
            "protected_paths": x["allowlist"],
            **({"protected_paths_unapproved": x["protected_paths_unapproved"]}
               if x.get("protected_paths_unapproved") else {})}, indent=2))
        model, effort = p.get("model"), p.get("effort")
        if not model or not effort:
            m2, e2 = self.svc.resolve_model("owner")
            model, effort = model or m2, effort or e2
        x["model"], x["effort"] = model, effort
        session_id = owner_session.new_session_id()
        self.olog.set_session(session_id)
        owner_session.write_owner_file(cdir, epic=self.epic, session_id=session_id, model=model,
                                       effort=effort, timeout_min=self.turn_timeout())
        self.write_agents_file()
        sdir = agent_session.prepare_session_dir(self.name, 1, {
            "mode": "epic", "epic": self.epic, "run_id": self.run.run_id, "kind": "owner"})
        x["session_dir"] = str(sdir)
        # A story run on the same issue or item: the owner must not start
        # beside it (the preflight checks this too; here at launch).
        why = self.story_work_in_flight()
        if why:
            self.run.append("note", story_work_in_flight=why)
            raise sup.Refused("story_work_in_flight", deferred=True)
        # The issue must carry the `epic` label: without it the preflight
        # does not see this run in its epic lists, and the story dispatch
        # could take the issue. A plain issue gets it here. Before the board
        # write, so that an item left Ready has no owner and is tried again.
        if not self.ensure_epic_label():
            raise sup.Refused("label_write_failed", deferred=True)
        # The last gate, one time for a run: a resume starts in OWNER and does
        # not come back, so a status that a person set later is not written
        # over. An item that stays Ready would get a second owner later, so a
        # write that fails ends the run as a deferral: no owner is started.
        if not self.board_status("In Progress"):
            raise sup.Refused("board_write_failed", deferred=True)
        self.run.register_active(p["key"])
        self._phase("gates_ok", OWNER)

    def prepare_private(self, title, body):
        """The PREPARE steps of a private run: no `## Protected Paths`
        section (a private item unlocks nothing; refused), and the guard
        data of the run (fsm/publicguard.py), written before anything is
        published. A step that cannot run refuses the run."""
        try:
            pf = sup._load_preflight(self.svc.tooling_root)
            section = protected_approval.section_text(body, pf)
        except Exception as exc:
            self.log(f"private run: Protected Paths not read: {type(exc).__name__}")
            raise sup.Refused("private_item_unreadable")
        if section is not None:
            raise sup.Refused("private_protected_paths")
        try:
            data = publicguard.Guard.build(self.params.get("item_id"), self.epic, title, body)
            publicguard.Guard.write(self.run.path, data)
            publicguard.Guard(data)
            # ids only (the exception phrases of the guard, not item text)
            self.run.append("note", guard_off_exceptions=data["off_exceptions"])
        except (ValueError, OSError, publicguard.GuardUnavailable) as exc:
            self.log(f"private run: guard data not written: {type(exc).__name__}")
            raise sup.Refused("private_guard_unwritable")
        self.run.append("note", private_run=True, public_token=self.token)

    def deliver_retry_note(self, cdir):
        """A retry run (run.json `retry`, canon 2026-12-05-retry-with-a-
        reason-not-by-count): tell the owner why this run follows a failed
        one. The note that orc wrote (the supervisor copied it to the run
        dir, retry_rule.NOTE_FILE) goes to the context dir, and one owner
        event gives the diagnosis, the change and the note's text in the
        first turn. The note is read from the run dir, never from an
        argument; one whose hash is not the recorded one is left out. A
        PREPARE that runs again after a crash queues no second event."""
        rec = retry_rule.retry_of_params(self.params)
        if not rec:
            return
        note_text = None
        if rec.get("note_sha256"):
            try:
                data = retry_rule.read_note(self.run.p(retry_rule.NOTE_FILE))
            except retry_rule.NoteError as exc:
                data = None
                self.run.append("note", retry_note_error=str(exc))
            if data is not None and retry_rule.sha256_hex(data) == rec["note_sha256"]:
                safefs.write_file(cdir, retry_rule.NOTE_FILE, data)
                note_text = data.decode("utf-8")
            elif data is not None:
                self.run.append("note", retry_note_error="hash_mismatch")
        if any(e["text"].startswith(retry_rule.EVENT_PREFIX) for e in self.olog.events):
            return
        self.olog.push(retry_rule.owner_event_text(rec, note_text))
        self.run.append("note", retry_delivered=rec["kind"], retry_note=bool(note_text))

    def deliver_wip_note(self):
        """An earlier run of this epic left work in progress on GitHub
        (wip_branch and every run_wip_branch, push_wip): one owner event in
        the first turn names every such branch. The new workspace is a fresh
        clone of the base branch, and the owner, not the supervisor, decides
        what of it still applies. Branches that cannot be listed are a note;
        the run goes on. A PREPARE that runs again queues no second event."""
        if any(e["text"].startswith(WIP_EVENT_PREFIX) for e in self.olog.events):
            return
        if self.private:
            return              # a private run pushes no WIP branch (push_wip)
        try:
            heads = self.wip_heads()
        except (gitops.GitError, subprocess.TimeoutExpired) as exc:
            self.run.append("note", wip_push={"result": "not_read", "why": "prepare",
                                              "error": str(exc)[:300]})
            return
        if not heads:
            return
        self.olog.push(wip_event_text(heads))
        self.run.append("note", wip_found=[{"branch": b, "sha": s} for b, s in heads])

    def wip_heads(self):
        """[(branch, sha)] of the epic's WIP branches on GitHub, the shared
        one first, then by name. Raises on a failed read."""
        found = []
        for sha, ref in self.remote.list_heads(f"refs/heads/{wip_branch(self.epic)}*"):
            name = ref[len("refs/heads/"):]
            if is_wip_branch(self.epic, name) and _COMMIT_RE.fullmatch(sha):
                found.append((name, sha))
        return sorted(found, key=lambda h: (h[0] != wip_branch(self.epic), h[0]))

    def turn_timeout(self):
        return int(self.params.get("turn_timeout_min", owner_session.DEFAULT_TURN_TIMEOUT_MIN))

    def write_agents_file(self):
        """context/agents.json from the harness copy of the agent definitions."""
        root = Path(self.svc.tooling_root).parent.parent / ".claude" / "agents"
        agents = {}
        for name in HARNESS_AGENTS:
            try:
                d = parse_agent_definition((root / f"{name}.md").read_text())
            except OSError:
                d = None
            if d:
                agents[name] = d
        if "owner" in agents:
            safefs.write_file(self.run.context_dir, "agents.json",
                              json.dumps(agents, indent=1, sort_keys=True) + "\n", mode=0o644)
        else:
            safefs.remove_nofollow(self.run.context_dir / "agents.json")
        self.run.append("note", harness_agents=sorted(agents))

    # --- git helpers ----------------------------------------------------------------
    def fetch_develop(self):
        self.remote.fetch(f"+{basebranch.heads_ref(self.params['base_branch'])}:refs/fsm/develop")
        self.x["develop"] = self.repo.rev("refs/fsm/develop")
        return self.x["develop"]

    def try_fetch_develop(self):
        """fetch_develop, or False when GitHub cannot be reached now. The run
        lives for days; one failed fetch must not end it."""
        try:
            return bool(self.fetch_develop())
        except gitops.GitError as exc:
            self.log(f"fetch of {self.params['base_branch']} failed: {str(exc)[:200]}")
            return False

    def on_develop(self, sha):
        dev = self.x.get("develop")
        return bool(dev) and self.repo.has_object(sha + "^{commit}") \
            and self.repo.is_ancestor(sha, dev)

    # --- slice files ------------------------------------------------------------------
    def slice_dir(self, n):
        d = self.run.context_dir / "slices" / str(int(n))
        os.makedirs(d, mode=0o755, exist_ok=True)
        return d

    def write_status(self, n):
        s = self.book.get(n)
        if s is None:
            return
        data = dict(s.status(), develop=self.x.get("develop", ""), updated=statemod.now_iso())
        safefs.write_file(self.slice_dir(n), "status.json",
                          json.dumps(data, indent=2, sort_keys=True) + "\n", mode=0o644)

    def write_rejected(self, n, title, lines):
        text = f"# {title}\n\n" + "\n".join(lines) + "\n"
        safefs.write_file(self.slice_dir(n), "rejected.md", text[:200000], mode=0o644)

    def answer(self, req, accepted, **kw):
        submit.write_answer(self.run.context_dir, req.slice, req.request_id, accepted=accepted, **kw)

    # --- one transition of one slice --------------------------------------------------
    def stake(self, n, event, info=None, quiet=False, **kw):
        """Take `event` on slice `n`, then do what every transition needs:
        the status file, the owner's events, and the slices it moved."""
        res = self.book.take(n, event, info, **kw)
        s = self.book.get(n)
        self.log(f"slice {n} round {s.ctx.round}: --{event}--> {res.state}"
                 f"{' (' + s.reason + ')' if s.reason else ''}")
        self._after(n, res, quiet, (info or {}).get("merge_commit", ""),
                    conflicted=(info or {}).get("conflicted", ()))
        return res

    def _after(self, n, res, quiet=False, commit="", conflicted=()):
        s = self.book.get(n)
        self.write_status(n)
        if s.state not in (S.SYNC, S.PUBLISH):
            self._net_tries.pop(n, None)
            self._net_due.pop(n, None)
        if res.wakes_owner and not quiet:
            if s.state == S.STALE and s.reason == "carry_conflict":
                text = O.carry_conflict_text(n, s.ctx.round, s.ctx.builds_on, conflicted)
            elif s.state == S.STALE and s.reason == "parent_versions":
                text = O.parent_versions_text(n, s.ctx.round, s.ctx.builds_on,
                                              self.book.get(s.ctx.builds_on).ctx.round)
            else:
                text = O.slice_event_text(n, s.ctx.round, s.state, s.reason, pr=s.pr,
                                          commit=commit, base=self.params["base_branch"],
                                          differ=self.differing_files(s) if s.state == S.MERGED
                                          else ())
            self.olog.push(text)
        elif res.consume == "carry":
            # a note, not a wake: the owner reads it in a turn that something
            # else starts
            self.olog.push(O.carried_text(n, s.ctx.round, s.ctx.builds_on, s.ctx.parent_round),
                           wake=False)
        elif res.state == S.CARRY and res.frm != S.CARRY and O.waits_for_owner(self.book, s):
            self.olog.push(O.carry_waits_text(n, s.ctx.round, s.ctx.builds_on), wake=False)
        if res.state == S.REJECTED:
            self._tell_waiting_dependents(n, res)
        for m, r in res.cascade:
            self._after(m, r)
        self._cancel_stale_validation()

    def _tell_waiting_dependents(self, n, res):
        """Slice `n` was REJECTED. A slice that stands on it and already waits
        in CARRY (it went there when `n` got the round that was refused, and
        the book sends it nothing now) must still read that it waits and why:
        a note, no wake, as for a slice that goes to CARRY at this moment."""
        moved, todo = set(), list(res.cascade)
        while todo:
            m, r = todo.pop()
            moved.add(m)
            todo.extend(r.cascade)
        seen, queue = set(), [n]
        while queue:
            for d in self.book.dependents(queue.pop()):
                if d.number in seen:
                    continue
                seen.add(d.number)
                queue.append(d.number)
                if d.state == S.CARRY and d.number not in moved and O.waits_for_owner(self.book, d):
                    self.olog.push(O.carry_waits_text(d.number, d.ctx.round, d.ctx.builds_on),
                                   wake=False)

    def slice_error(self, n, exc):
        """A host error while the supervisor worked on slice `n`."""
        s = self.book.get(n)
        self.run.append("note", error=f"{type(exc).__name__}: {str(exc)[:800]}", slice=n,
                        slice_state=s.state if s else "")
        self.log(f"host error on slice {n}: {type(exc).__name__}: {exc}")
        if s is not None and s.state in S.ACTIVE:
            self.stake(n, "error")

    # --- 1. submit requests -----------------------------------------------------------
    def handle_submits(self, stale=False):
        sc = self.inbox.new(self.run.out_dir)
        if sc.problem:
            self.note_once(("submit_problem", sc.problem), warning=f"submit: {sc.problem}")
        for name, why in sc.ignored:
            self.note_once(("submit_ignored", name, why), warning=f"submit {name}: {why}"[:300])
        for req in sc.requests:
            if isinstance(req, submit.Refused):
                self.answer(req, False, reason=req.reason)
                self.inbox.mark(req, "refused")
                continue
            if stale:
                self.answer(req, False, reason="the supervisor restarted before it took this "
                                               "snapshot. Submit again.")
                self.inbox.mark(req, "stale")
                continue
            try:
                outcome = self.submit_one(req)
            except sup.Interrupted:
                raise
            except Exception as exc:
                # Only a slice this request itself moved into SNAPSHOT is
                # failed. An error before that leaves the slice, and a round
                # of it that is in flight, as they were.
                s = self.book.get(req.slice)
                if s is not None and s.state == S.SNAPSHOT:
                    self.slice_error(req.slice, exc)
                else:
                    self.run.append("note", error=f"{type(exc).__name__}: {str(exc)[:800]}",
                                    slice=req.slice, at="submit")
                self.answer(req, False, reason="the supervisor could not take the snapshot "
                                               "(host error). Submit again.")
                outcome = "error"
            if outcome == "accepted" and self._turn is not None:
                self._turn["submits"] += 1       # progress: a snapshot was accepted
            self.inbox.mark(req, outcome)

    def submit_one(self, req):
        n = req.slice
        s = self.book.get(n)
        if s is not None and s.pr and s.state not in S.TERMINAL:
            self.poll_slice(s)        # it may have merged a moment ago
        if s is not None and s.state in S.TERMINAL:
            self.answer(req, False, reason=f"slice {n} is {s.state}. Use a new slice number.")
            return "refused"
        if s is not None and s.state in (S.SNAPSHOT, S.SYNC, S.PUBLISH):
            self.answer(req, False, reason=f"slice {n} is in {s.state}. Submit again in a moment.")
            return "refused"
        if s is not None and s.state == S.REJECTED and s.reason == "branch_moved":
            self.answer(req, False, reason=f"the branch of slice {n} on GitHub is not what the "
                                           f"supervisor pushed. Use another slice number.")
            return "refused"
        if not self.try_fetch_develop():
            self.answer(req, False, reason="the supervisor cannot reach GitHub now. Submit again "
                                           "in a few minutes.")
            return "no_network"
        if (s is None or not s.pr) and not self.heads.get(n):
            # the name of this slice's branch must be free: an earlier run of
            # this epic may have used the number
            try:
                taken = self.remote.ls_remote(f"refs/heads/{self.slice_branch(n)}")
            except gitops.GitError:
                taken = None
            if taken:
                self.answer(req, False, reason=f"the branch {self.slice_branch(n)} is already "
                                               f"on GitHub (an earlier run of this epic used slice "
                                               f"{n}). Use another slice number.")
                return "refused"
        if not self.request_there(req):
            # slice-submit gave up while the supervisor was busy: the owner
            # may have changed the workspace since
            self.answer(req, False, reason="the request was withdrawn before the snapshot. "
                                           "Submit again.")
            return "withdrawn"
        if s is not None and s.state == S.STALE and s.reason == "parent_versions" and \
                self.olog.last_event_read(f"slice {n} round {s.ctx.round}: STALE: ") is False:
            self.answer(req, False, reason=f"slice {n} is STALE, and the event that says what to "
                                           f"merge first has not reached you yet. Read it in your "
                                           f"next turn. This request used no round.")
            return "refused"
        ps = self.book.get(req.builds_on) if req.builds_on else None
        if ps is not None and ps.state == S.CARRY:
            self.answer(req, False, reason=f"slice {req.builds_on} waits to be carried onto a new "
                                           f"round of the slice it builds on. Submit it again "
                                           f"first, or wait for the carry. This request used no "
                                           f"round.")
            return "refused"
        if ps is not None and ps.state == S.STALE:
            self.answer(req, False, reason=f"slice {req.builds_on} is STALE: submit it again "
                                           f"first. This request used no round.")
            return "refused"
        bad, parent, view, own_ver, own_on = "", None, None, [0, 0], 0
        drop_view = None        # the view that --brings-back set aside
        try:
            parent = S.resolve_parent(self.book, n, req.base, req.builds_on, self.on_develop)
            if parent.builds_on:
                own_on = parent.builds_on
                view, own_ver = self.owner_view(n, s, parent)
                parent = self.parent_for_workspace(parent, req.base)
                if view is not None and view.commit != parent.commit:
                    view = self.parent_for_workspace(view, req.base)
                else:
                    view = None
            else:
                view, own_ver, own_on = self.merged_view(n, s)
                if view is not None and getattr(req, "brings_back", ""):
                    # on purpose: everything the workspace holds is the slice's own
                    drop_view, view, own_ver, own_on = view, None, [0, 0], 0
        except S.BadRequest as exc:
            bad, parent = str(exc), None
        except ParentUnclear as exc:
            # Known before anything is taken: no round, and the slice (it can
            # be a validated round that waits for its parent) stays as it is.
            self.answer(req, False, reason=f"{exc}. This request used no round.")
            return "refused"
        # A STALE slice must get a new round: what it stood on has a new
        # round, and that round can have the tree of the old one.
        was_stale = s is not None and s.state == S.STALE
        # The snapshot of the round the slice is in. A round that took no
        # snapshot (a refused request, a refused snapshot) has none, and an
        # older round is not what the slice is now: the submit is a new round.
        last = s.candidates.get(s.ctx.round) if s is not None and not was_stale else None
        # A round refused by the public-text check (at the snapshot or at
        # publish) is submitted again to change its words: the subject, the
        # claim or the PR texts. The same tree is then a new round, not
        # "no change"; the check runs on it again.
        # So is a round refused because the check could not run: after a
        # person repairs the check data, the same tree is checked again. And a
        # free return after a repeated kill: a loaded host may be the cause,
        # so the same tree is validated again.
        if s is not None and s.state == S.REJECTED and \
                s.reason in ("public_text_refused", "guard_unavailable", "repeated_kill"):
            last = None
        measured = view or parent       # what the workspace is measured against
        pre = ""                        # the tree this submit would make, read before a round is taken
        if parent is not None and not bad and (parent.builds_on or view is not None):
            refused, pre = self.look_before_round(n, parent, view, req, own_on)
            if refused:
                self.answer(req, False, reason=refused)
                return "refused"
        elif parent is not None and not bad:
            hits = [] if drop_view is not None else self.reintroduced(parent.commit)
            why = getattr(req, "brings_back", "")
            if hits and why:
                # on purpose: the reason goes to the run state only
                self.run.append("note", slice=n, brings_back=why,
                                files=[h[0] for h in hits][:20])
            elif hits:
                self.answer(req, False, reason=O.reintroduced_text(hits, self.params["base_branch"]))
                return "refused"
        if parent is not None and last:
            # A request that brings the same tree on the same parent changes
            # nothing. It uses no round: a round in flight goes on, a pull
            # request stays as it is, a rejected round stays rejected.
            same = ((lambda t: bool(pre) and t == pre) if pre
                    else (lambda t: self.same_tree(t, parent.commit)))
            if self.repeats(last, parent.commit, same):
                what = (f"Round {s.ctx.round} goes on." if s.state not in S.OWNER_TURN
                        else O.repeat_text(n, s.ctx.round, s.state, self.params["base_branch"]))
                self.answer(req, False, round_no=s.ctx.round,
                            reason=f"the workspace has no change since this slice's last "
                                   f"snapshot. {what}")
                return "no_change"
        # The reviewer's banned phrases: known before a round is taken.
        found = self.banned_hits(measured.commit) if parent is not None and not bad else []
        if found:
            self.run.append("note", banned_phrases=len(found), slice=n)
            self.answer(req, False, round_no=s.ctx.round if s is not None else 0,
                        reason=banned_phrases.refusal(found))
            return "refused"
        # The owner merged a newer base and the slice's own diff is the same
        # patch: the new round uses no round of the budget (canon
        # 2026-12-09). Computed here from git; any doubt takes a round.
        free = self.free_resubmit(n, parent) if parent is not None and not bad else None
        gfree = "" if free else self.guard_free_base(s)
        kfree = "" if free or gfree else self.kill_free_base(s)
        res = self.stake(n, "submitted", builds_on=parent.builds_on if parent else 0,
                         free_base=free["base"] if free else gfree or kfree,
                         info=({"free_request": dict(free)} if free else
                               {"free_request": {"kind": "public_text"}} if gfree else
                               {"free_request": {"kind": "repeated_kill"}} if kfree else None))
        s = self.book.get(n)
        if res.consume != "free_round":
            free = None              # the book refused it (one per base): a round was taken
        if res.state == S.FAILED:
            self.answer(req, False, reason=f"slice {n} has no round left.")
            return "budget"
        rnd = s.ctx.round
        if bad:
            self.write_rejected(n, "Submit request refused", [bad])
            self.stake(n, "bad_request", quiet=True)
            self.answer(req, False, round_no=rnd, reason=bad)
            return "bad_request"

        base_tree = self.repo.tree_of(measured.commit)
        where = f"Read {O.SLICES_DIR}/{n}/rejected.md"
        try:
            snap = snapshot.snapshot(self.repo, self.run.path, self.run.workspace, base_tree,
                                     allowlist=self.x.get("allowlist", []),
                                     extra_protected=self.x.get("gate_scripts", []),
                                     protected_reason=PROTECTED_REASON,
                                     ref_resolver=self.tag_resolver())
        except snapshot.SnapshotTooLarge as exc:
            self.write_rejected(n, "Snapshot refused", [f"- {exc}", "",
                                "Remove build output and large generated files from the workspace."])
            self.stake(n, "violation", quiet=True)
            self.answer(req, False, round_no=rnd, reason=f"the snapshot was refused. {where}")
            return "rejected"
        self.run.append("snapshot", slice=n, round=rnd, **snap.summary())
        if free and snap.tree != free["tree"]:
            # The free round was granted for the tree read a moment ago. The
            # workspace changed since: this snapshot is not that patch.
            self.write_rejected(n, "Snapshot refused", [
                "- the workspace changed while the supervisor took the snapshot.", "",
                "Submit the slice again when the workspace is ready."])
            self.stake(n, "bad_request", quiet=True, info={"reason": "changed_during_submit"})
            self.answer(req, False, round_no=rnd, reason=f"the workspace changed during the "
                                                         f"submit. {where}")
            return "rejected"
        sc = self.scanner()
        findings = sc.scan_candidate(self.repo, base_tree, snap.tree, snap.entries,
                                     scan_dir=self.run.p("scan"))
        findings += sc.scan_texts({"subject": req.subject, "claim": req.claim},
                                  scan_dir=self.run.p("scan"))
        private = self.private_text()
        lines = [f"- `{v.path}`: {v.reason}" for v in snap.violations]
        lines += [f"- secret: {f.describe()}" for f in findings]
        lines += [f"- `{e.path}`: the content is the same as a file in /canon or /memory"
                  for e in snap.entries
                  if e.status != "D" and e.new_mode != "160000" and self.blob_is_private(private, e.new_sha)]
        if private.holds_copy(req.claim) or private.holds_copy(req.subject):
            lines.append("- the claim: it holds the content of a file in /canon or /memory. "
                         + ("Write the claim in your own words." if self.is_private()
                          else "The claim is published; write it in your own words."))
        guard_lines, guard_reason = (self.private_submit_lines(req, base_tree, snap.tree)
                                     if self.is_private() else ([], ""))
        guard_only = bool(guard_lines) and not lines and not snap.markers
        lines += guard_lines
        lines += [f"- `{path}` line {ln}: conflict marker" for path, ln in snap.markers[:100]]
        if lines:
            if snap.ignored:
                lines += ["", "Ignored files (left out by the base ignore rules):"]
                lines += [f"- `{path}`" for path in snap.ignored[:50]]
            self.write_rejected(n, "Snapshot refused", lines + [
                "", "Fix these in the workspace and submit the slice again."])
            info = {"violations": len(snap.violations), "secrets": len(findings)}
            if guard_only:
                # only the public-text check refused it. Its words
                # (public_text_refused): the next submit of this slice can be
                # a free round (guard_free_base). The check could not run
                # (guard_unavailable), or a file could not be read
                # (diff_unreadable): not the owner's words.
                info["reason"] = guard_reason
            self.stake(n, "violation", quiet=True, info=info)
            self.answer(req, False, round_no=rnd, reason=f"the snapshot was refused. {where}")
            return "rejected"
        if not self.request_there(req):
            # withdrawn while the snapshot was taken: the copy may be of a
            # workspace the owner was already changing again
            self.stake(n, "bad_request", info={"reason": "withdrawn"})
            self.answer(req, False, round_no=rnd, reason="the request was withdrawn while the "
                                                         "snapshot was taken. Submit again.")
            return "withdrawn"
        own = None                      # the owner's own snapshot, when it is not the candidate
        final = snap.tree
        notice = ""                     # said to the owner with the answer, nothing is refused
        if view is not None:
            # The workspace stands on an older version of the parent than the
            # supervisor holds (the parent was carried, or has a new round the
            # workspace never merged). Measured against that older version,
            # the owner's own change is put on the version held now: what the
            # parent changed since is neither undone nor taken as this slice's.
            mine = self.repo.commit_tree(snap.tree, [view.commit], "fsm slice owner snapshot (internal)\n")
            final, conflicted = self.merge_onto(parent.commit, mine, base=view.commit)
            if conflicted:
                self.write_rejected(n, "Does not merge with the held round", [
                    self.conflict_text(parent, own_on, conflicted)])
                self.stake(n, "bad_request", quiet=True, info={"reason": "changed_during_submit"})
                self.answer(req, False, round_no=rnd, reason=f"the workspace changed during the "
                                                             f"submit. {where}")
                return "rejected"
            own = (mine, snap.tree, view.commit)
            if not parent.builds_on:
                # the parent merged: what the merged version took out or changed is not put
                # back by the workspace; the owner is told which files (--brings-back: no)
                taken = self.old_items(final, snap.tree, view)
                if taken:
                    notice = O.taken_from_base_text(taken, self.params["base_branch"])
        elif drop_view is not None:
            mine = self.repo.commit_tree(snap.tree, [drop_view.commit],
                                         "fsm slice owner snapshot (internal)\n")
            would, conflicted = self.merge_onto(parent.commit, mine, base=drop_view.commit)
            back = self.old_items(would, snap.tree, drop_view) if not conflicted \
                else [(c, ()) for c in conflicted]
            if back:
                self.run.append("note", slice=n, brings_back=req.brings_back,
                                files=[p for p, _l in back],
                                old_lines={p: list(lines)[:3] for p, lines in back if lines})
                notice = O.brought_back_text(back)
        if snap.tree == base_tree or final == self.repo.tree_of(parent.commit) or (
                last and self.repeats(last, parent.commit, lambda t: t == final)):
            self.stake(n, "unchanged", quiet=True)
            self.answer(req, False, round_no=rnd,
                        reason="the workspace has no change since this slice's last snapshot.")
            return "no_change"
        commit = self.repo.commit_tree(final, [parent.commit], "fsm slice candidate (internal)\n")
        self.repo.update_ref(f"refs/fsm/slices/{n}/r{rnd}", commit)
        self.book.set_candidate(n, commit, final, parent.commit, own=own, own_ver=own_ver,
                                own_on=own_on,
                                patch_id=free["patch_id"] if free else self.patch_id(parent.commit, final))
        self.wtext(f"slice-{n}-r{rnd}-subject.txt", req.subject)
        self.wtext(f"slice-{n}-r{rnd}-claim.md", public_claim(req.claim))
        if not self.rtext(f"slice-{n}-subject.txt") or not self.heads.get(n):
            # The PR title: the subject of the round that opens the pull
            # request. A round refused before its publish (a marker or a
            # public-text hit in its subject) must not fix the title.
            self.wtext(f"slice-{n}-subject.txt", req.subject)
        self.stake(n, "ok", info={"tree": final, "files": len(snap.entries)})
        self.answer(req, True, round_no=rnd, files=len(snap.entries), commit=commit,
                    parent=parent.commit,
                    reason=" ".join(x for x in (
                        "the slice's own diff is the same as in its last snapshot, on a newer "
                        "base: this round used no round of the budget." if free else "",
                        notice) if x))
        return "accepted"

    def owner_view(self, n, s, parent):
        """(view, own_ver): what the owner's workspace stands on.

        `view` is the version of the parent that the workspace holds, as a
        Parent, when that is not the version the supervisor holds; else None.
        `own_ver` is the [round, carries] of the parent version that this
        submit stands on, which a carry never moves (`do_slice_carry` counts
        the versions after it).

        A carry changes the commit that a slice's candidate stands on, and the
        owner's workspace does not follow: it may hold the old version of the
        parent, with this slice or the slice that builds on it on top. A
        submit measured against the held commit would then undo what the
        parent changed (and take it back from the pull request). Two cases:

          - a new round of a slice whose last snapshot stood on another
            version than the parent has now: the version its last submit
            stood on;
          - a slice that builds on a slice whose candidate differs from the
            owner's own snapshot (carried): that own snapshot.

        A slice in STALE has no first case: the owner was told to merge the
        newest rounds, so it is measured against the held version.
        `parent` is the held version (`resolve_parent`); the caller brings
        the result onto the workspace's base like the parent itself."""
        m = parent.builds_on
        ps = self.book.get(m)
        pc = ps.candidates.get(ps.ctx.round) if ps is not None else None
        own_ver = list(ps.versions[-1]) if ps is not None and ps.versions else [0, 0]
        # the latest round that took a snapshot: a round that the snapshot
        # refused has none, and the owner's workspace is the one of the round before
        last = (self.book.latest_candidate(s.number)
                if s is not None and s.state != S.STALE and s.ctx.builds_on == m else None)
        if last and tuple(last["own_ver"]) != ps.versions[-1]:
            return S.Parent(last["own_parent"], m), list(last["own_ver"])
        if pc and pc["own_commit"] != pc["snap_commit"]:
            return S.Parent(pc["own_commit"], m), [ps.ctx.round, 0]   # the workspace holds its own snapshot
        return None, own_ver

    def conflict_text(self, parent, m, conflicted):
        """The text for a submit whose own change does not merge with the
        version of slice `m` that is held (an unmerged parent) or that merged."""
        rnd = self.book.get(m).ctx.round
        if parent.builds_on:
            return O.carried_submit_conflict_text(m, rnd, conflicted)
        return O.merged_conflict_text(conflicted, m, rnd, self.params["base_branch"])

    def changed_paths(self, tree_a, tree_b):
        """The paths in which two trees differ (sorted)."""
        return sorted(e.path for e in snapshot.diff_entries(self.repo, tree_a, tree_b))

    def old_items(self, result, ws_tree, view):
        """[(path, old lines)] of every file in which the workspace `ws_tree`
        differs from `result` (what the submit makes of it with the old version
        `view` as the merge base) and the old version differs from the merged
        one: the old content is dropped (no flag) or kept (--brings-back). A
        file that the workspace holds exactly as the old version had it has no
        lines; any other file has up to 3 of its old lines (lines of the
        workspace that `result` lacks)."""
        old = self.repo.tree_of(view.commit)
        dev = self.repo.tree_of(self.x["develop"])
        blob = lambda tr, p: self.repo.out("rev-parse", "-q", "--verify", f"{tr}:{p}", check=False)  # noqa: E731
        paths = [p for p in self.changed_paths(result, ws_tree) if blob(old, p) != blob(dev, p)]
        plus = self.diff_lines(result, ws_tree)[0] if paths else {}
        items = []
        for p in paths:
            if blob(ws_tree, p) == blob(old, p):
                items.append((p, ()))
            else:
                lines = [ln for ln in sorted(plus.get(p, {})) if ln.strip()]
                items.append((p, tuple(lines[:3])))
        return items

    def merged_view(self, n, s):
        """(view, own_ver, own_on) for a submit of a slice whose parent has
        merged: the version of the parent that the owner's last submit of this
        slice stood on, as a Parent; else (None, [0, 0], 0). The old version is
        not brought onto the base: the three-way merge of the submit takes it
        as the merge base, and a merge of it onto the base would conflict in
        every file that the merged version also changed.

        The workspace is then "the old version of the parent, plus this
        slice": a tree measured against the base branch would bring back what
        the merged version took out (a file it deleted, a hunk it took back)
        as this slice's own change, with a clean merge. Measured against the
        old version the slice's own change is what is left, and it is put on
        the base branch like a change on an unmerged parent."""
        last = self.book.latest_candidate(n) if s is not None else None
        m = last.get("own_on", 0) if last else 0
        ps = self.book.get(m) if m else None
        if ps is None or ps.state != S.MERGED:
            return None, [0, 0], 0
        view = S.Parent(last["own_parent"], m)
        return view, list(last["own_ver"]), m

    def diff_lines(self, tree_a, tree_b):
        """({path: {line: count}}, {path: {line: count}}): the lines that
        `tree_b` has and `tree_a` lacks, and the lines that `tree_a` has and
        `tree_b` lacks (`git diff tree_a tree_b`). A line is compared with its
        spaces and tabs squeezed (gofmt)."""
        text = self.repo.git("diff", "--no-color", "--no-ext-diff", "--no-renames", "-U0",
                             "--src-prefix=a/", "--dst-prefix=b/", tree_a, tree_b,
                             "--", timeout=600).stdout.decode("utf-8", "replace")
        plus, minus, path = {}, {}, None
        for ln in text.split("\n"):
            if ln.startswith("+++ "):
                path = ln[6:] if ln.startswith("+++ b/") else None
            elif ln.startswith("--- "):
                continue
            elif ln.startswith(("+", "-")) and path is not None:
                bucket = plus if ln[0] == "+" else minus
                key = " ".join(ln[1:].split())
                bucket.setdefault(path, {})
                bucket[path][key] = bucket[path].get(key, 0) + 1
        return plus, minus

    def added_lines(self, tree_a, tree_b):
        """{path: {line: count}} of the lines that `tree_b` has and `tree_a`
        has not. A line that the diff also removes, in the same file, is not
        counted: a line that only changed its spaces or moved is not content
        that came back."""
        plus, minus = self.diff_lines(tree_a, tree_b)
        out = {}
        for path, lines in plus.items():
            kept = {k: c - minus.get(path, {}).get(k, 0) for k, c in lines.items()}
            out[path] = {k: c for k, c in kept.items() if c > 0}
        return out

    def reintroduced(self, base_commit):
        """[(path, slice number, round had, round out, pure, lines, in_base)]
        of the files whose
        added lines in this workspace (measured on `base_commit`) are lines
        that a merged slice had in one of its rounds and that the base branch
        does not have: content that the merged version took out, brought back
        by an old branch as the next slice's own change. Only lines with real
        content count (`real_line`). `round had` is the first round that had
        a line, `round out` the first later round without it. `pure` is True
        when the workspace differs from the base branch in this file only by
        what that round of the merged slice added or removed: the
        file can be taken from the base branch without losing own work.
        `lines` are up to 3 of the old lines, `in_base` tells whether the base
        branch has the file. [] when none, or when git cannot say."""
        try:
            merged = sorted((m for m in self.book.slices.values()
                             if m.state == S.MERGED and m.candidates), key=lambda m: m.number)
            if not merged:
                return []
            ws = self.workspace_tree(base_commit)
            if not ws:
                return []
            wplus, wminus = self.diff_lines(self.repo.tree_of(base_commit), ws)
            added = {p: {ln: c for ln, c in lines.items() if real_line(ln)
                         and c - wminus.get(p, {}).get(ln, 0) > 0}
                     for p, lines in wplus.items() if not GENERATED_RE.search(p)}
            added = {p: lines for p, lines in added.items() if lines}
            if not added:
                return []
            dev = self.repo.tree_of(self.x["develop"])
            hits = []
            for m in merged:
                done, seen = set(), set()
                for rnd in sorted(m.candidates):
                    cand = m.candidates[rnd]
                    tree = cand["own_tree"]
                    if tree in done:
                        continue
                    done.add(tree)
                    own_paths = {e.path for e in snapshot.diff_entries(
                        self.repo, self.repo.tree_of(cand["own_parent"]), tree)}
                    gone = self.added_lines(dev, tree)
                    gplus, gminus = self.diff_lines(dev, tree)
                    for path in sorted(own_paths & set(added) & set(gone)):
                        back = {ln for ln in added[path] if gone[path].get(ln, 0)}
                        back = self.not_in_base_file(back, dev, path)
                        # one line is enough only when the base branch has it nowhere or
                        # seldom (`RARE_BELOW`): two lines of content are not a coincidence
                        if len(back) == 1 and not self.rare_in(next(iter(back)), dev):
                            back = set()
                        if back and (path not in seen):
                            seen.add(path)
                            pure = self.holds_old_blob(ws, path, m)
                            in_base = bool(self.repo.out("rev-parse", "-q", "--verify",
                                                         f"{dev}:{path}", check=False))
                            hits.append((path, m.number, rnd, self.round_out(m, rnd, path, back),
                                         pure, sorted(back)[:3], in_base))
            return hits
        except sup.Interrupted:
            raise
        except (RuntimeError, gitops.GitError, subprocess.SubprocessError, OSError, ValueError) as exc:
            self.note_once(("reintroduced", type(exc).__name__),
                           warning=f"brought-back content not checked: {type(exc).__name__}")
            return []

    def holds_old_blob(self, ws_tree, path, m):
        """True only when the file `path` of the workspace is, byte for byte,
        the file of one round of the merged slice `m` (the same blob), or the
        clean merge of exactly that blob with the base branch. Anything else
        may hold the owner's own work, and must not be checked out."""
        blob = lambda tr, p: self.repo.out("rev-parse", "-q", "--verify", f"{tr}:{p}", check=False)  # noqa: E731
        mine = blob(ws_tree, path)
        if not mine:
            return False
        for rnd in sorted(m.candidates):
            cand = m.candidates[rnd]
            if blob(cand["own_tree"], path) == mine:
                return True
            try:
                merged, conflicted = self.merge_onto(self.x["develop"], cand["own_commit"],
                                                     base=cand["own_parent"])
            except RuntimeError:
                continue
            if not conflicted and blob(merged, path) == mine:
                return True
        return False

    def not_in_base_file(self, lines, tree, path):
        """`lines` without those that the file `path` of `tree` has anywhere."""
        text = self.repo.out("cat-file", "-p", f"{tree}:{path}", check=False)
        have = {" ".join(x.split()) for x in text.split("\n")}
        return {ln for ln in lines if ln not in have}

    def rare_in(self, line, tree):
        """True when `tree` has `line` fewer than RARE_BELOW times in all its
        files (`git grep -F -c`)."""
        out = self.repo.out("grep", "-F", "-c", "-e", line, tree, check=False)
        total = 0
        for row in out.split("\n"):
            tail = row.rsplit(":", 1)[-1]
            total += int(tail) if tail.isdigit() else 0
        return total < RARE_BELOW

    def round_out(self, m, rnd, path, lines):
        """The first round of slice `m` after `rnd` whose own snapshot of
        `path` has none of `lines`; the last round when none is found."""
        later = [r for r in sorted(m.candidates) if r > rnd]
        for r in later:
            text = self.repo.out("cat-file", "-p", f"{m.candidates[r]['own_tree']}:{path}",
                                 check=False)
            if not lines & {" ".join(x.split()) for x in text.split("\n")}:
                return r
        return later[-1] if later else rnd

    def differing_files(self, s):
        """The files of slice `s` (it has just merged) in which a version of
        it that an owner's workspace may hold (the owner's own snapshot of
        any round) differs from the base branch. [] when none."""
        try:
            dev = self.repo.tree_of(self.x["develop"])
            differ, done = set(), set()
            for cand in s.candidates.values():
                own = cand["own_tree"]
                if own in done:
                    continue
                done.add(own)
                for e in snapshot.diff_entries(self.repo, self.repo.tree_of(cand["own_parent"]), own):
                    if (self.repo.out("rev-parse", "-q", "--verify", f"{own}:{e.path}", check=False)
                            != self.repo.out("rev-parse", "-q", "--verify", f"{dev}:{e.path}", check=False)):
                        differ.add(e.path)
            return sorted(differ)
        except sup.Interrupted:
            raise
        except (RuntimeError, gitops.GitError, subprocess.SubprocessError, OSError, ValueError,
                KeyError, AttributeError):
            return []

    def look_before_round(self, n, parent, view, req, m=0):
        """For a submit on an unmerged parent, before a round is taken:
        (refusal, tree). `refusal` is the text for the owner, or "". `tree` is
        the tree this submit would make as a candidate on `parent`, or "" when
        it could not be read. Two things are looked at, and neither costs a
        round:

          - the workspace, measured against `view`, must merge onto `parent`
            (the version the supervisor holds, see `owner_view`);
          - the early look at the base branch (design section 4): a conflict in
            a file this slice changed is told now, not at SYNC after the
            validator. A conflict that only the parent has is the parent's.

        Nothing is recorded: a slice that stays as it is can still be carried
        or go on; the owner merges and submits again. Any git error: no
        refusal (the snapshot and SYNC look again)."""
        try:
            ws = self.workspace_tree((view or parent).commit)
            if not ws:
                return "", ""
            tree = ws
            if view is not None:
                mine = self.repo.commit_tree(ws, [view.commit], "fsm slice owner snapshot (internal)\n")
                tree, conflicted = self.merge_onto(parent.commit, mine, base=view.commit)
                if conflicted:
                    return self.conflict_text(parent, m or parent.builds_on, conflicted), ""
            probe = self.repo.commit_tree(tree, [parent.commit], "fsm slice trial (internal)\n")
            dev, own = self.early_conflicts({"parent": parent.commit, "commit": probe})
            if own:
                return O.early_refusal_text(dev, own, self.params["base_branch"]), tree
            return "", tree
        except sup.Interrupted:
            raise
        except (RuntimeError, gitops.GitError, subprocess.SubprocessError, OSError) as exc:
            self.note_once(("look_before_round", type(exc).__name__),
                           warning=f"look before a round not done: {type(exc).__name__}")
            return "", ""

    def gate_lines(self, n, base_commit, tree, subject, claim):
        """The refusal lines of the checks of a submit, run on the diff
        `base_commit` -> `tree`, which is the diff that will be published:
        the export filter and the protected paths, conflict markers, the
        reviewer's banned phrases and, in a private run, the public-text
        check. [] when the diff passes. The secret scan runs at publish on
        this diff. Used for a carried tree, which the supervisor merged
        itself: the owner's own snapshot passed these checks on its own diff,
        with the lists as they were then."""
        base_tree = self.repo.tree_of(base_commit)
        entries = snapshot.diff_entries(self.repo, base_tree, tree)
        protected = tuple(snapshot.PROTECTED_GLOBS) + tuple(self.x.get("gate_scripts", []))
        lines = [f"- `{v.path}`: {v.reason}" for v in snapshot.filter_entries(
            self.repo, entries, self.x.get("allowlist", []), protected, PROTECTED_REASON,
            ref_resolver=self.tag_resolver())]
        lines += [f"- `{path}` line {ln}: conflict marker"
                  for path, ln in snapshot.conflict_markers(self.repo, entries)[:100]]
        found = self.banned_hits(base_commit, tree)
        lines += [f"- `{path}` line {ln}: a phrase that the reviewer refuses (\"{w}\")"
                  for path, ln, w in found[:12]]
        if self.is_private():
            lines += self.private_submit_lines(types.SimpleNamespace(subject=subject, claim=claim),
                                               base_tree, tree)[0]
        return lines

    def private_submit_lines(self, req, base_tree, tree):
        """The refusal lines of the public-text check of a private run for one
        submit: the subject and the claim, and the added lines of the
        snapshot's diff (publicguard). [] when nothing is found. A check that
        cannot run refuses the snapshot (fail closed)."""
        head = ("- the public-text check: this run builds a private item. The claim "
                "goes to the reviewer only, but it is still checked, and every added line "
                "is published. Write both in plain words that name no weakness, no attack "
                "and no private item:")
        try:
            g = self.guard_now()
            hits = g.check_texts({"subject": req.subject, "claim": req.claim})
            proc = self.repo.git(*publicguard.DIFF_CONFIG, *publicguard.DIFF_OPTIONS,
                                 base_tree, tree, "--", timeout=600)
            diff = proc.stdout
            if proc.returncode != 0:
                raise gitops.GitError(["diff"], proc.returncode, b"", b"")
            if len(diff) > publicguard.DIFF_CAP:
                return [head, "  - the diff is larger than the check reads; split the slice"], \
                    "public_text_refused"
            # the exact base of this diff, for names that are public already
            base = publicguard.BaseFiles(
                lambda *a: self.repo.git(*a, check=False, timeout=120), base_tree, tree)
            hits += g.check_diff(publicguard.decode_diff(diff), base=base)
        except publicguard.DiffUnreadable as exc:
            # The content of a file, not the host: say which file. The file
            # name goes to rejected.md only.
            self.log("public-text check: a file of the snapshot could not be read")
            return ["- the public-text check could not read a file of this slice, so it "
                    "cannot be published as it is:",
                    f"  - `{exc.path or 'unknown file'}`: {exc}",
                    "  Change or remove that file (a binary file is read for its text "
                    "runs; a text file must be UTF-8, UTF-16 or Latin-1), then submit "
                    "again."], "diff_unreadable"
        except (publicguard.GuardUnavailable, gitops.GitError, subprocess.TimeoutExpired) as exc:
            self.log(f"public-text check could not run: {type(exc).__name__}")
            return ["- the public-text check could not run on the host. This is not a fault "
                    "in the slice's text: do not reword it. A person repairs the run's check "
                    "data."], "guard_unavailable"
        if not hits:
            return [], ""
        return [head] + ["  " + line for line in self.guard_lines(hits)], "public_text_refused"

    def guard_free_base(self, s):
        """The free-round key of a submit that follows a refusal by the
        public-text check alone, or "". Wording is not a wrong fix, so it
        uses no round of the budget, up to GUARD_FREE_ROUNDS times for each
        slice (`guard:<round>` in the slice's free_bases); after that a
        refusal takes a round, so a slice still ends."""
        if s is None or not self.private or s.state != S.REJECTED or \
                s.reason != "public_text_refused":
            return ""
        return self._free_key(s, "guard", GUARD_FREE_ROUNDS)

    def kill_free_base(self, s):
        """The free-round key of a submit that follows a repeated OOM kill or
        Go test timeout, or "". That is an infrastructure error, so it uses no
        round of the budget, up to KILL_FREE_ROUNDS times for each slice
        (`kill:<round>` in the slice's free_bases). `_collect_one` gives the
        reason `repeated_kill` only while a free return is left."""
        if s is None or s.state != S.REJECTED or s.reason != "repeated_kill":
            return ""
        return self._free_key(s, "kill", KILL_FREE_ROUNDS)

    @staticmethod
    def _free_key(s, prefix, limit):
        """`<prefix>:<round>`, or "" when slice `s` used `limit` such keys."""
        used = sum(1 for b in s.ctx.free_bases if str(b).startswith(f"{prefix}:"))
        return f"{prefix}:{s.ctx.round}" if used < limit else ""

    def tag_resolver(self):
        """The resolver that verifies a changed `uses:` ref in a CI file
        against GitHub with the supervisor's credential (one per run, its
        answers cached). Any gh error refuses the line."""
        if getattr(self, "_tag_resolver", None) is None:
            self._tag_resolver = workflow_pins.gh_tag_resolver(self.svc.gh.api_json)
        return self._tag_resolver

    def private_text(self):
        p = PrivateText(self.params["canon_dir"], self.params["memory_dir"])
        if p.truncated:
            self.note_once("private_truncated", warning="canon and memory are larger than the "
                           "private-text rule reads: the rule does not cover all of them")
        return p

    def blob_is_private(self, private, sha):
        size = self.repo.out("cat-file", "-s", sha, check=False)
        if not size.isdigit() or not PRIVATE_MIN_BYTES <= int(size) <= PRIVATE_MAX_BYTES + 65536:
            return False
        return private.is_copy(self.repo.blob(sha))

    def repeats(self, cand, parent_commit, same_tree):
        """True when a submit on `parent_commit` repeats the round `cand`:
        its snapshot, or what SYNC made of it (the owner merged develop and
        submits the tree that is already validated or published).
        `same_tree(tree)` says whether the workspace is that tree.

        The base of a submit is read from git in the workspace, so the same
        parent commit means the same develop commit: an owner that wants the
        slice validated on a newer one merges it, and that is another parent."""
        pairs = {(cand["snap_parent"], cand["snap_tree"]), (cand["parent"], cand["tree"])}
        return any(p == parent_commit and same_tree(t) for p, t in sorted(pairs))

    def merge_onto(self, onto, commit, base=None):
        """Three-way merge of `commit` onto `onto`, no work tree. Returns
        (tree, []) or ("", [conflicted paths]). `base` is the merge base; None
        lets git find it."""
        opts = [f"--merge-base={base}"] if base else []
        proc = self.repo.git("merge-tree", "--write-tree", "--name-only", "--no-messages",
                             *opts, onto, commit, check=False)
        lines = proc.stdout.decode("utf-8", "replace").splitlines()
        if proc.returncode not in (0, 1) or not lines:
            raise RuntimeError(f"merge-tree failed ({proc.returncode})")
        if proc.returncode == 1:
            return "", ([ln for ln in lines[1:] if ln.strip()] or ["(unknown)"])[:100]
        return lines[0].strip(), []

    def parent_for_workspace(self, stood, base):
        """The commit a `--builds-on` slice is measured against.

        `stood` is the snapshot commit of the slice it builds on (slice m).
        `base` is the develop commit the workspace is built on; slice-submit
        read it from git in the workspace (submit.py takes no other). So the
        workspace is "`base`, plus slice m, plus this slice":

          `base` is the develop commit of `stood`  -> `stood`
          `base` is newer (the owner merged)       -> slice m's snapshot
                                                      merged onto `base`
          `base` is older, or slice m does not
          apply on it                              -> ParentUnclear

        A diff against the wrong one would undo, or bring again, the develop
        commits between the two."""
        m = stood.builds_on
        b = self.params["base_branch"]
        if self.repo.is_ancestor(base, stood.commit):
            under = self.repo.out("merge-base", stood.commit, self.x["develop"], check=False)
            if under == base:
                return stood
            raise ParentUnclear(O.parent_newer_text(m, base, under, b))
        tree, conflicted = self.merge_onto(base, stood.commit)
        if conflicted:
            raise ParentUnclear(O.parent_conflict_text(m, base, conflicted, b))
        # A fixed date: the same slice m on the same base is the same commit
        # at every submit, so "the same parent" can be read from the id.
        built = self.repo.commit_tree(tree, [base], "fsm slice parent (internal)\n",
                                      ident={"GIT_AUTHOR_DATE": BUILT_PARENT_DATE,
                                             "GIT_COMMITTER_DATE": BUILT_PARENT_DATE})
        return S.Parent(built, m)

    def request_there(self, req):
        """The request directory is still where slice-submit put it."""
        return os.path.lexists(os.path.join(str(self.run.out_dir), submit.SUBMIT_DIR, req.dirname))

    def same_tree(self, tree, parent_commit):
        """True when the workspace, as a snapshot on `parent_commit`, is `tree`."""
        got = self.workspace_tree(parent_commit)
        return bool(got) and got == tree

    def workspace_tree(self, parent_commit):
        """The tree of the workspace as a snapshot on `parent_commit`, or ""."""
        try:
            snap = snapshot.snapshot(self.repo, self.run.path, self.run.workspace,
                                     self.repo.tree_of(parent_commit),
                                     allowlist=self.x.get("allowlist", []),
                                     extra_protected=self.x.get("gate_scripts", []),
                                     protected_reason=PROTECTED_REASON)
        except snapshot.SnapshotTooLarge:
            return ""
        return snap.tree

    def banned_hits(self, parent_commit, tree=""):
        """The added lines of the workspace, as a snapshot on `parent_commit`,
        that hold a banned phrase of the reviewer (banned_phrases.py). The
        list is the one on the base branch. []: nothing found, or the check
        cannot run (no list, a workspace or a diff that cannot be read): the
        snapshot says what is wrong with it, and the reviewer still scans."""
        try:
            proc = self.repo.git("cat-file", "blob",
                                 f"{self.x['develop']}:{banned_phrases.REVIEWER_FILE}", check=False)
            words = (banned_phrases.phrases(proc.stdout.decode("utf-8", "replace"))
                     if proc.returncode == 0 else [])
            tree = (tree or self.workspace_tree(parent_commit)) if words else ""
            if not tree:
                return []
            diff = self.repo.git(*publicguard.DIFF_CONFIG, *publicguard.DIFF_OPTIONS,
                                 parent_commit, tree, "--", timeout=600).stdout
            if len(diff) > publicguard.DIFF_CAP:
                return []
            text = publicguard.decode_diff(diff)
            return banned_phrases.hits(publicguard.added_lines(text),
                                       [ln[1:] for ln in text.split("\n") if ln.startswith("-")], words)
        except (KeyError, gitops.GitError, publicguard.GuardUnavailable, OSError,
                subprocess.SubprocessError) as exc:
            self.note_once(("banned_phrases",), warning=f"banned phrases not checked: {type(exc).__name__}")
            return []

    def patch_id(self, parent_commit, tree):
        """`git patch-id --verbatim` of the diff `parent_commit` -> `tree`,
        as PATCH_ID_PREFIX + the id, or "" when the diff is empty or git fails
        (a git older than 2.39 has no --verbatim: "", so a round is taken).
        Line numbers do not change it, so the same change on a newer base has
        the same id. White space does: a dedent or a tab for spaces is a
        change. The prefix names the mode; a stored value without it (an
        older mode) is never compared."""
        try:
            diff = self.repo.git("diff-tree", "-p", "--no-color", "--no-renames", "--full-index",
                                 "--binary", parent_commit, tree, check=False)
            if diff.returncode != 0 or not diff.stdout.strip():
                return ""
            out = self.repo.git("patch-id", "--verbatim", input_bytes=diff.stdout, check=False)
        except (gitops.GitError, OSError, subprocess.SubprocessError):
            return ""
        words = out.stdout.decode("ascii", "replace").split() if out.returncode == 0 else []
        ok = words and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", words[0])
        return PATCH_ID_PREFIX + words[0] if ok else ""

    def free_resubmit(self, n, parent):
        """The facts of a free resubmit of slice `n` on `parent`, or None.

        Free (canon 2026-12-09, "develop-merge-with-unchanged-slice-diff-costs-
        no-round"): the base moved forward, from the parent of the slice's
        latest snapshot to the base branch tip the supervisor fetched (which
        has it as an ancestor), and the workspace's diff on the new base is
        the same patch (`git patch-id --verbatim`) as that snapshot's diff on
        its own base. Only the tip: an owner cannot step the base one commit
        at a time for a free round each. Every value comes from git and the
        supervisor's own records, none from the owner's request. Anything
        missing, any git error, any difference: None, and the submit takes a
        round. The book allows one free round per base."""
        try:
            prev = self.book.latest_candidate(n)
            if not prev:
                return None
            tip = self.x.get("develop")
            if parent.builds_on or not tip or parent.commit != tip:
                return None                   # only a submit on the base branch tip
            prev_parent, prev_tree = prev.get("snap_parent", ""), prev.get("snap_tree", "")
            if not prev_parent or not prev_tree or prev_parent == parent.commit:
                return None                   # no earlier diff, or the base did not move
            if not self.repo.is_ancestor(prev_parent, parent.commit):
                return None                   # not a newer base: an older one or another line
            s = self.book.get(n)
            if parent.commit in s.ctx.free_bases:
                return None                   # this base had its free round
            prev_pid = prev.get("snap_patch_id", "")
            if not prev_pid.startswith(PATCH_ID_PREFIX):
                # not recorded, or recorded in another mode: computed again
                prev_pid = self.patch_id(prev_parent, prev_tree)
            if not prev_pid:
                return None
            tree = self.workspace_tree(parent.commit)
            if not tree:
                return None
            pid = self.patch_id(parent.commit, tree)
            if pid != prev_pid:
                return None
            return {"base": parent.commit, "previous_base": prev_parent, "tree": tree,
                    "patch_id": pid}
        except Exception as exc:
            self.log(f"slice {n}: free resubmit not checked: {type(exc).__name__}: "
                     f"{str(exc)[:200]}")
            return None

    # --- 2. the validators -------------------------------------------------------------
    def _job_current(self, v):
        """True while job `v` validates what its slice waits for: the slice is
        in VALIDATE in the job's round, on the job's tree and base."""
        s = self.book.get(v["slice"])
        cand = s.candidates.get(s.ctx.round, {}) if s else {}
        return (s is not None and s.state == S.VALIDATE and s.ctx.round == v["round"]
                and cand.get("tree") == v["tree"] and cand.get("parent") == v["base"])

    def _cancel_stale_validation(self):
        """Kill each validator whose result would no longer count (its slice
        left VALIDATE, took a new round, or its parent changed). Its result is
        recorded as discarded when its thread ends (collect_validation)."""
        for v in list(self._vals.values()):
            if not v.get("cancelled") and not self._job_current(v):
                v["cancelled"] = True
                try:
                    self.svc.docker.kill(v["name"])
                except Exception:
                    pass

    def _kill_validators(self, join=0):
        """Kill every validator of this run; wait up to `join` seconds for
        each thread."""
        for v in list(self._vals.values()):
            v["cancelled"] = True
            try:
                self.svc.docker.kill(v["name"])
            except Exception:
                pass
        if join:
            for v in list(self._vals.values()):
                v["thread"].join(join)

    def remove_leftover_validators(self):
        """At a (re)start: remove the validator containers an earlier
        supervisor of this run left (a crash or a signal), running or
        exited, found by the `run_id` label, so none runs on beside the ones
        this process starts and none stays on disk. No other process drives
        this run (the run lock), so none of them is in use. Their temp
        folders go with them."""
        try:
            names = self.svc.docker.container_names(
                "cfg-validate-", label=f"run_id={self.run.run_id}", all_states=True)
        except Exception as exc:
            self.run.append("note", warning=f"validator containers not checked: {type(exc).__name__}")
            names = []
        for name in names:
            try:
                if self.svc.docker.label(name, "run_id") != self.run.run_id:
                    continue
                self.svc.docker.rm_force(name)
                self.run.append("note", validator_container_removed=name)
            except Exception as exc:
                self.run.append("note", warning=f"{name} not removed: {type(exc).__name__}")
        # their clones and temp folders (cache/tmp: the one temp folder of a
        # run from before each validator had its own)
        vroot = self.run.p("validate")
        for d in (vroot.iterdir() if vroot.is_dir() else ()):
            if d.is_dir() and re.fullmatch(r"v[0-9]+", d.name):
                shutil.rmtree(d / "repo", ignore_errors=True)
        for sub_ in ("tmp-v", "tmp"):
            shutil.rmtree(self.run.p("cache", sub_), ignore_errors=True)

    def _validation_wanted(self):
        """The slices in VALIDATE with no validator of their own, by number."""
        busy = {v["slice"] for v in self._vals.values()
                if not v.get("cancelled") and self._job_current(v)}
        return sorted((s for s in self.book.slices.values()
                       if s.state == S.VALIDATE and s.number not in busy),
                      key=lambda s: s.number)

    def _next_seq(self):
        """One more than the highest validate_seq in use or on disk."""
        seqs = [int(d.name[1:]) for d in self.run.p("validate").iterdir()
                if d.is_dir() and re.fullmatch(r"v[0-9]+", d.name)]
        return max(seqs + list(self._vals) + [0]) + 1

    def _others_wait_for_a_first(self, n, rnd, now):
        """True when another live epic run waits for its first validator (it
        has a slice in VALIDATE and none running): this run's second one
        waits for it. A list that cannot be read counts as such a run."""
        try:
            others = runindex.first_validator_waiting(runindex.list_runs(self.run.base),
                                                      exclude=self.run.run_id)
        except Exception as exc:
            others = [f"unknown ({type(exc).__name__})"]
        if not others:
            return False
        self._capacity_due = now + CAPACITY_RETRY_SECS
        self.note_once(("first_waits", n, rnd),
                       info=f"slice {n}: a second validator waits: run {others[0]} waits for "
                            f"its first"[:300])
        return True

    def start_validation(self):
        if len(self._vals) >= self.max_validators:
            return
        waiting = self._validation_wanted()
        if not waiting:
            return
        s = waiting[0]
        n, rnd = s.number, s.ctx.round
        cand = s.candidates[rnd]
        base, tree = cand["parent"], cand["tree"]
        develop = self.x.get("develop") or base
        cache = validator.ValidationCache(self.run.p("validate", "cache.json"))
        image = validator.image_id(self.svc.docker)
        hit = cache.hit(base, develop, tree, image)
        if hit:
            self._drop_pending_clone()
            self._validated(n, rnd, base, tree, hit, cache_hit=True)
            return
        now = time.time()
        if now < self._capacity_due:
            return
        # A second validator of this run comes after the first one of every
        # other run.
        if self._vals and self._others_wait_for_a_first(n, rnd, now):
            return
        # kind "review": the validator may use the shared review reserve,
        # which the owners' "launch" gate leaves free. This early check runs
        # without the host capacity lock: it only saves a clone build while
        # the host is full. The check that admits the container is the
        # recheck under the lock, right before `docker run -d`.
        if not self._validator_capacity(n, rnd, now):
            return
        # A clone built for a try that found the lock busy is kept and used
        # again while the slice, its round, its base, develop and its tree
        # are the same; otherwise it is removed and a new one built.
        key = [n, rnd, base, develop, tree]
        pend = self._pending_clone
        if pend and pend["key"] == key and Path(pend["vdir"]).is_dir():
            seq, vdir = pend["seq"], Path(pend["vdir"])
        else:
            self._drop_pending_clone()
            seq = self._next_seq()
            vdir = self.run.p("validate", f"v{seq}")
            validator.build_clone(self.repo, vdir / "repo", base, develop, tree,
                                  publish.PUBLIC_URL, populate=self.tooling_populate(base),
                                  base_branch=self.params["base_branch"])
        # The host-wide capacity lock is held from the recheck until the
        # validator container exists (or its start failed): a `review` is
        # admitted at one free raw slot, and its container counts only once
        # it exists, so without the lock two validators (or a validator and
        # `review-pr` or the PR validator) could both pass at one free slot.
        # The clone build and the tooling populate run before the lock, so
        # the lock is held only for the recheck and `docker run -d`.
        lock = validator.CapacityLock()
        started = keep = False
        try:
            try:
                got = lock.try_acquire()
            except OSError as exc:
                # the lock file cannot be opened or locked (EACCES, ELOOP,
                # ENOSPC): treated as a busy lock, tried again later
                self.log(f"slice {n}: capacity lock: {type(exc).__name__}: {str(exc)[:200]}")
                got = False
            if not got:
                self._capacity_due = now + CAPACITY_LOCK_RETRY_SECS
                self.note_once(("capacity_lock", n, rnd),
                               info=f"slice {n}: validator waits for the host capacity lock")
                keep = True
            elif self._vals and self._others_wait_for_a_first(n, rnd, time.time()):
                # another run began to wait for its first validator while
                # this clone was built: the slot is its; the clone is kept
                keep = True
            elif self._validator_capacity(n, rnd, now):
                started = self._start_validator_container(lock, n, rnd, base, tree, develop,
                                                          image, seq, vdir)
        finally:
            if not started:
                lock.release()
            if keep:
                self._pending_clone = {"key": key, "seq": seq, "vdir": str(vdir)}
            else:
                self._pending_clone = None
                if not started:
                    shutil.rmtree(vdir, ignore_errors=True)

    def _drop_pending_clone(self):
        """Remove a clone kept from a try that found the lock busy."""
        pend, self._pending_clone = self._pending_clone, None
        if pend:
            shutil.rmtree(pend["vdir"], ignore_errors=True)

    def _validator_capacity(self, n, rnd, now):
        """True when the host admits a validator (kind `review`); else the
        next try waits CAPACITY_RETRY_SECS."""
        ok, why = self.svc.capacity("review")
        if not ok:
            self._capacity_due = now + CAPACITY_RETRY_SECS
            self.note_once(("capacity", n, rnd), info=f"slice {n}: validator waits for capacity "
                                                       f"({str(why)[:100]})")
        return ok

    def _start_validator_container(self, lock, n, rnd, base, tree, develop, image, seq, vdir):
        """Start the validator thread, with the capacity lock held and the
        clone built. True when it started: the thread releases the lock once
        `docker run -d` has returned."""
        cache_dir = self.run.p("cache")
        safefs.ensure_plain_dir(cache_dir)
        for sub_ in ("go-build", "tmp-v"):
            safefs.ensure_plain_dir(cache_dir / sub_)
        # each validator has its own temp folder, removed when it ends
        tmp_dir = safefs.fresh_dir(cache_dir / "tmp-v" / str(seq))
        name = validator.container_name(self.params["target"], seq)
        # A slice whose every changed path (base -> tree) is on the non-Go
        # allowlist skips the Go race groups here; the merge queue still runs
        # every group. A diff that cannot be read runs them.
        skip_go_race = validator.skip_go_race(self.repo, base, tree)
        argv = validator.docker_argv(name, self.run.run_id, seq, "epic", f"epic={self.epic}",
                                     vdir / "repo", cache_dir, image or validator.IMAGE,
                                     base_branch=self.params["base_branch"],
                                     shared_cache=validator.shared_cache(image),
                                     skip_go_race=skip_go_race, tmp_dir=tmp_dir)
        log_path = self.run.p("logs", f"validate-{seq}.log")
        timeout = int(self.params.get("validate_timeout_min", validator.DEFAULT_TIMEOUT_MIN))
        job = {"slice": n, "round": rnd, "base": base, "tree": tree, "develop": develop,
               "seq": seq, "name": name, "vdir": vdir, "tmp": tmp_dir, "result": None,
               "image": image}
        # the open flake issues, read only if the run fails (validator flake rerun)
        flakes = getattr(getattr(self.svc, "gh", None), "open_flake_issues", None)

        def work():
            try:
                job["result"] = validator.run_validator(self.svc.docker, argv, name, timeout, log_path,
                                                        on_started=lock.release, flakes=flakes)
            except Exception as exc:       # never leave the loop waiting for a dead thread
                job["result"] = {"verdict": "infra_error", "exit_code": None, "timed_out": False,
                                 "duration_seconds": 0, "log_tail": f"{type(exc).__name__}: {exc}"}
            finally:
                lock.release()

        job["thread"] = threading.Thread(target=work, name=f"fsm-validate-{seq}", daemon=True)
        self.run.append("validate_start", slice=n, round=rnd, validate_seq=seq, validator=name,
                        base=base, tree=tree, develop=develop, skip_go_race=skip_go_race)
        self._vals[seq] = job
        job["thread"].start()
        return True

    def _validated(self, n, rnd, base, tree, rec, cache_hit=False):
        fields = {k: rec.get(k) for k in ("validator", "validate_seq", "duration_seconds")}
        r = self.run.append("slice_validated", slice=n, round=rnd, base=base, tree=tree,
                            cache_hit=cache_hit, **fields)
        self.validated[(n, rnd)] = r
        self.stake(n, "pass", info={"tree": tree, "cache_hit": cache_hit})

    def collect_validation(self):
        """Take the result of each validator that ended, by validate_seq. A
        result taken first can make a later one stale (its slice's parent was
        REJECTED, its slice moved): that one is then discarded."""
        for seq in sorted(self._vals):
            v = self._vals.get(seq)
            if v is None or v["thread"].is_alive():
                continue
            del self._vals[seq]
            self._collect_one(v)

    def _collect_one(self, v):
        res = v["result"]
        n, rnd = v["slice"], v["round"]
        shutil.rmtree(v["vdir"] / "repo", ignore_errors=True)
        if v.get("tmp"):
            shutil.rmtree(v["tmp"], ignore_errors=True)
        current = (not v.get("cancelled")) and self._job_current(v)
        kind = res.get("infra_kind", "")
        # A second OOM kill or Go test timeout on the same head (slice,
        # round, base, tree) is most likely the candidate's (a leak, a
        # deadlock): it goes back to the owner instead of ending the run. It
        # can also be a loaded host, so the first KILL_FREE_ROUNDS such
        # returns of a slice use no round (kill_free_base).
        repeated = (current and res["verdict"] == "infra_error" and kind == "killed"
                    and self._killed_before(n, rnd, v["base"], v["tree"]))
        self.run.append("validate", slice=n, round=rnd, verdict=res["verdict"],
                        infra_kind=kind, exit_code=res["exit_code"], validator=v["name"],
                        validate_seq=v["seq"], tree=v["tree"], base=v["base"],
                        timed_out=res["timed_out"], duration_seconds=res["duration_seconds"],
                        discarded=not current, repeated_kill=repeated)
        if not current:
            return
        if res["verdict"] == "pass":
            rec = {"validator": v["name"], "validate_seq": v["seq"],
                   "duration_seconds": res["duration_seconds"]}
            validator.ValidationCache(self.run.p("validate", "cache.json")).record_pass(
                v["base"], v["develop"], v["tree"], rec, v.get("image", ""))
            self._validated(n, rnd, v["base"], v["tree"], rec)
        elif res["verdict"] == "fail" or repeated:
            tail = res["log_tail"]           # at most 20000 characters, the failure excerpt first
            free = repeated and bool(self._free_key(self.book.get(n), "kill", KILL_FREE_ROUNDS))
            cost = (f"Your next submit of this slice uses no round (at most {KILL_FREE_ROUNDS} "
                    "times for each slice; after that it uses a round). If you find no cause, "
                    "the same tree may be submitted again." if free else
                    f"This slice had its {KILL_FREE_ROUNDS} free returns for this: your next "
                    "submit uses a round.")
            note = (f"{REPEATED_KILL_NOTE}: the validator ran this head twice and a process "
                    "was killed (out of memory) or a Go test timed out both times, with no "
                    f"--- FAIL line. Look for a leak or a hang in the change (the timeout can hide a failed "
                    f"subtest). {cost}\n\n"
                    if repeated else "")
            safefs.write_file(self.slice_dir(n), "validate.log",
                              f"{note}round {rnd}: `make test-agent-complete` exited "
                              f"{res['exit_code']}. Log tail:\n\n{tail}\n", mode=0o644)
            info = {"exit_code": res["exit_code"], "repeated_kill": repeated}
            if free:
                info["reason"] = "repeated_kill"      # read by kill_free_base
            self.stake(n, "fail", info=info)
        else:
            self.stake(n, "infra_error", info={"exit_code": res["exit_code"],
                                               "timed_out": res["timed_out"]})

    def _killed_before(self, n, rnd, base, tree):
        """True when an earlier validator run of this slice, round, base and
        tree was an infra_error of kind "killed" (read from the run's
        records, so a supervisor restart keeps it)."""
        return any(r.get("type") == "validate" and r.get("slice") == n and r.get("round") == rnd
                   and r.get("base") == base and r.get("tree") == tree
                   and r.get("verdict") == "infra_error" and r.get("infra_kind") == "killed"
                   and not r.get("discarded")
                   for r in self.run.records())

    # --- 3. supervisor steps of a slice -----------------------------------------------
    def step_slices(self):
        """SYNC and PUBLISH are short steps the supervisor finishes at once. A
        cached validator result can put a slice into one of them, so this
        repeats until no slice is left there. (A slice can still be in SYNC
        when a request is read: an accepted submit leaves it there until
        this runs, and a failed fetch keeps it there. Such a request is
        refused with "submit again in a moment".)"""
        for _ in range(8):
            self._step_slices_once()
            if not any(s.state in (S.SYNC, S.PUBLISH) for s in self.book.slices.values()):
                return

    def _step_slices_once(self):
        for s in sorted(self.book.slices.values(), key=lambda s: s.number):
            try:
                if s.state == S.SYNC:
                    self.do_slice_sync(s)
                if s.state == S.PUBLISH:
                    self.do_slice_publish(s)
                if s.state == S.CARRY:
                    self.do_slice_carry(s)
            except sup.Interrupted:
                raise
            except Exception as exc:
                self.slice_error(s.number, exc)
        try:
            self.start_validation()
        except sup.Interrupted:
            raise
        except Exception as exc:
            waiting = self._validation_wanted()
            if waiting:
                self.slice_error(waiting[0].number, exc)

    def net_wait(self, n):
        """True while slice `n` waits to try a network step again."""
        return time.time() < self._net_due.get(n, 0)

    def net_failed(self, n, exc, step):
        """A network step of slice `n` failed. Returns True when it may be
        tried again later, False when it failed too often."""
        tries = self._net_tries.get(n, 0) + 1
        self._net_tries[n] = tries
        self._net_due[n] = time.time() + min(NET_RETRY_SECS * tries, NET_RETRY_MAX_SECS)
        self.run.append("note", warning=f"slice {n}: {step} failed (try {tries}): {str(exc)[:300]}")
        return tries < NET_RETRIES

    def do_slice_sync(self, s):
        n, rnd = s.number, s.ctx.round
        if self.net_wait(n):
            return
        try:
            dev = self.fetch_develop()
        except gitops.GitError as exc:
            if self.net_failed(n, exc, "fetch"):
                return
            raise
        cand = s.candidates[rnd]
        base, tree = cand["parent"], cand["tree"]
        if self.repo.is_ancestor(dev, base):
            self.stake(n, "up_to_date", info={"develop": dev})
            return
        merged, conflicted = self.merge_onto(dev, cand["commit"])
        if conflicted:
            self.write_rejected(n, *O.sync_conflict_rejected(rnd, dev, conflicted,
                                                             self.params["base_branch"]))
            self.stake(n, "conflict", info={"develop": dev, "conflicted": conflicted})
            return
        commit = self.repo.commit_tree(merged, [dev], "fsm slice candidate (internal)\n")
        self.repo.update_ref(f"refs/fsm/slices/{n}/r{rnd}", commit)
        self.book.set_candidate(n, commit, merged, dev, synced=True)
        self.stake(n, "rebased", info={"develop": dev, "tree": merged})

    # --- carry (design section 4, "Carry") ------------------------------------------------
    #: A parent in one of these states has a current candidate that a slice
    #: that builds on it can be carried onto. A parent that is being snapshotted
    #: or carried has none yet; one that waits for the owner (REJECTED, STALE)
    #: has none that will ship.
    CARRY_ONTO = frozenset({S.VALIDATE, S.WAIT_PARENT, S.SYNC, S.PUBLISH, S.LANDING, S.NEEDS_OWNER})

    def early_conflicts(self, cand):
        """(develop commit, [paths]) of a trial merge of a round on an unmerged
        parent with the fetched base branch. The paths are conflicts in files
        that this round itself changed; a conflict that the parent alone has
        with the base branch is the parent's matter and gives none. Two merges:
        the parent onto the base branch tip (a conflict there ends the look),
        then this round's own change onto that result, with the parent as the
        merge base. Any git error: no paths (SYNC still looks)."""
        dev = self.x.get("develop") or ""
        if not dev:
            return "", []
        try:
            parent = cand["parent"]
            if self.repo.is_ancestor(dev, parent):
                return dev, []                     # the base branch has nothing the parent lacks
            tree, conflicted = self.merge_onto(dev, parent)
            if conflicted:
                return dev, []
            trial = self.repo.commit_tree(tree, [dev], "fsm slice trial merge (internal)\n",
                                          ident={"GIT_AUTHOR_DATE": BUILT_PARENT_DATE,
                                                 "GIT_COMMITTER_DATE": BUILT_PARENT_DATE})
            _, own = self.merge_onto(trial, cand["commit"], base=parent)
            return dev, own
        except (RuntimeError, gitops.GitError, subprocess.SubprocessError, OSError) as exc:
            self.note_once(("early_look", type(exc).__name__),
                           warning=f"early look at {self.params['base_branch']} not done: "
                                   f"{type(exc).__name__}")
            return dev, []

    def do_slice_carry(self, s):
        """One step of a slice in CARRY: its parent has a new round and the
        slice's own change is put on that round's candidate.

        The slice waits (no record, no wake) while the parent has no candidate
        to carry onto: it is being snapshotted or carried itself, or it waits
        for the owner (REJECTED, STALE). It goes to STALE, as before carry
        existed, when the change does not apply (the owner gets the files), is
        already in the parent's round, the parent's round was merged or the
        parent is gone, or git fails. Otherwise a merge of the slice's snapshot
        onto the parent's snapshot, with the old parent commit as the merge
        base, becomes the slice's candidate and the slice is validated in
        full: the result of the validator for the old tree never counts for
        the new one (`_job_current`, and publish compares tree and base).

        Idempotent after a restart: the candidate records the commit it stands
        on (`snap_parent`); when that is the parent's candidate already, only
        the transition is left to take."""
        n, rnd, m = s.number, s.ctx.round, s.ctx.builds_on
        parent, cand = self.book.get(m), s.candidates.get(s.ctx.round)
        if parent is None or cand is None:
            self.stake(n, "carry_failed", info={"why": "no parent or no candidate"})
            return
        if parent.state in (S.MERGED, S.CLOSED, S.FAILED):
            # the round that this slice stood on will never ship as it is
            self.stake(n, "carry_failed", info={"why": f"parent {parent.state}"})
            return
        pc = parent.candidates.get(parent.ctx.round)
        if parent.state not in self.CARRY_ONTO or not pc:
            return
        ours, onto = pc["snap_commit"], (parent.ctx.round, parent.ctx.carries)
        if parent.versions_after(cand["own_ver"]) > 1:
            # The owner's workspace may hold any version of the parent that
            # came after the one this slice's last submit stood on: with two
            # newer ones, the version measured against can no longer be told
            # from what the owner took back. The owner merges and submits again.
            self.stake(n, "carry_failed", info={"why": "parent versions", "reason": "parent_versions"})
            return
        try:
            if cand["snap_parent"] != ours:
                merged, conflicted = self.merge_onto(ours, cand["snap_commit"],
                                                     base=cand["snap_parent"])
                if conflicted:
                    self.write_rejected(n, f"Does not apply on the new round of slice {m}", [
                        f"Round {rnd} was carried onto round {parent.ctx.round} of slice {m}. "
                        "Files that do not merge:", ""]
                        + [f"- `{c}`" for c in conflicted]
                        + ["", f"Merge slice {m} as it is now in your workspace, fix the files, "
                               "and submit this slice again."])
                    self.stake(n, "carry_conflict", info={"conflicted": conflicted,
                                                          "parent_round": parent.ctx.round})
                    return
                if merged == self.repo.tree_of(ours):
                    self.write_rejected(n, f"Already in the new round of slice {m}", [
                        f"Round {rnd} has nothing left on round {parent.ctx.round} of slice "
                        f"{m}: its change is there."])
                    self.stake(n, "carry_failed", info={"why": "no change on the new parent"})
                    return
                gate = self.gate_lines(n, ours, merged, self.rtext(f"slice-{n}-r{rnd}-subject.txt"),
                                       self.rtext(f"slice-{n}-r{rnd}-claim.md"))
                if gate:
                    self.write_rejected(n, "The carried round is refused", gate + [
                        "", f"Round {rnd} on the new round of slice {m} does not pass the checks. "
                            "Merge that round, fix these, and submit this slice again."])
                    self.stake(n, "carry_failed", info={"why": "gate", "reason": "carry_refused"})
                    return
                k = s.ctx.carries + 1
                commit = self.repo.commit_tree(merged, [ours], "fsm slice candidate (internal)\n")
                self.repo.update_ref(f"refs/fsm/slices/{n}/r{rnd}c{k}", commit)
                self.repo.update_ref(f"refs/fsm/slices/{n}/r{rnd}", commit)
                self.book.set_candidate(n, commit, merged, ours,
                                        patch_id=self.patch_id(ours, merged), carry=k)
            cand = s.candidates[rnd]
        except sup.Interrupted:
            raise
        except (RuntimeError, gitops.GitError, subprocess.SubprocessError, OSError) as exc:
            self.log(f"slice {n}: carry failed: {type(exc).__name__}: {str(exc)[:200]}")
            self.stake(n, "carry_failed", info={"why": f"git: {type(exc).__name__}"})
            return
        dev, own = self.early_conflicts(cand)
        if own:
            self.write_rejected(n, *O.sync_conflict_rejected(rnd, dev, own,
                                                             self.params["base_branch"]))
            self.stake(n, "early_conflict", info={"develop": dev, "conflicted": own})
            return
        self.stake(n, "carried", carried_onto=onto,
                   info={"parent": m, "parent_round": onto[0], "parent_carries": onto[1],
                         "commit": cand["commit"], "tree": cand["tree"]})

    def do_slice_publish(self, s):
        n, rnd, p = s.number, s.ctx.round, self.params
        if self.net_wait(n):
            return
        if s.pr:
            # the pull request of an earlier round may have merged or closed
            # since the last look
            try:
                self.poll_slice(s)
            except sup.Interrupted:
                raise
            except Exception as exc:
                if self.net_failed(n, exc, "pull request state"):
                    return
                raise
            if s.state != S.PUBLISH:
                return
        key = p.get("lease_key")
        if key:
            st, _ = self.svc.helper.lease_status(key)
            if st != "held_by_me" or self.lease_lost:
                self.lease_lost = True
                self.stake(n, "lease_lost", info={"lease": st})
                return
        cand = s.candidates[rnd]
        base, tree = cand["parent"], cand["tree"]
        v = self.validated.get((n, rnd)) or {}
        if v.get("tree") != tree or v.get("base") != base:
            raise RuntimeError("validated (base, tree) differs from the slice's candidate")
        try:
            private = self.is_private()
            rid = f"{self.public_run_id()}.s{n}r{rnd}"
            branch = self.slice_branch(n)
        except (PrivateKeyMismatch, workkey.WorkKeyError) as exc:
            self.log(f"publish refused: private run keys: {exc}")
            self.stake(n, "step_failed", info={"step": "private_keys"})
            return
        # What happens on GitHub after this moment is about this round. The
        # time is taken before the push (and kept across the retries of one
        # publish), so nothing that follows the push is older than it.
        started = self._publish_started.setdefault((n, rnd), statemod.now_iso())
        name_skip = frozenset()       # deny words of directory names that are public in the base
        sc = self.scanner()
        base_tree = self.repo.tree_of(base)
        changed = snapshot.diff_entries(self.repo, base_tree, tree)
        claim = self.rtext(f"slice-{n}-r{rnd}-claim.md").strip()
        # A private run names no issue: its item has none, and the internal
        # number is never public (workkey).
        ref = "" if private else f" (Issue #{self.epic})"
        title = f"{self.rtext(f'slice-{n}-subject.txt').strip()}{ref}"
        round_subject = f"{self.rtext(f'slice-{n}-r{rnd}-subject.txt').strip()}{ref}"
        if private:
            # What the owner wrote (subject and claim) goes to the reviewer
            # only (private_review.py claim-file). GitHub gets a fixed form
            # that the host makes from the diff: the directories it changes
            # and the number of files. Not a word of the owner's.
            form = self.neutral_form(n, changed, base_tree)
            if form is None:
                return
            title = round_subject = form[0]
            claim = form[1]
            name_skip = form[2]
        validation = ("## Validation (supervisor)\n\n"
                      f"- base: `{base}`\n- tree: `{tree}`\n"
                      # the validator's container name holds the epic number
                      + (f"- validator: run {v.get('validate_seq', '')}, " if private else
                         f"- validator: `{v.get('validator', '')}` run {v.get('validate_seq', '')}, ")
                      + f"`make test-agent-complete` exit 0 in {v.get('duration_seconds', '?')} s\n"
                      f"- FSM run: `{rid}`\n\n"
                      "CI evidence is in the PR's checks.\n")
        body = (f"{claim}\n\n{validation}\n"
                + (f"Slice {n}.\n" if private else f"Part of epic #{self.epic} (slice {n}).\n"))
        round_body = (publish.ROUND_MARKER.format(run_id=rid) + "\n" +
                      f"## Slice round {rnd}\n\n{claim}\n\n{validation}")
        head = self.heads.get(n, "")
        message = publish.commit_message(round_subject if head else title, run_id=rid)
        findings = sc.scan_candidate(self.repo, base_tree, tree, changed, scan_dir=self.run.p("scan"))
        findings += sc.scan_texts({"pr_body": body, "round_comment": round_body,
                                   "commit_message": message}, scan_dir=self.run.p("scan"))
        if findings:
            self.write_rejected(n, "Secret detected before publish",
                                [f"- {f.describe()}" for f in findings])
            self.stake(n, "secret_detected", info={"secrets": [f.to_dict() for f in findings]})
            return
        try:
            marked = adapters.GhCLI.private_marker_in([title, body, round_body, message])
        except adapters.PublicTextRefused:
            marked = True
        if marked:
            # Before the push: the marker in a text that would go to GitHub
            # (GhCLI refuses it too, but only after the branch is pushed).
            self.write_rejected(n, "Public text refused before publish", [
                "- the pull request title, body, round comment or commit message has the "
                "private-security-draft marker", "",
                "Nothing was published. Submit the slice again without the marker."])
            self.stake(n, "public_text_refused", info={"kinds": ["marker"]})
            return
        if private:
            try:
                guard = self.guard_now()
                hits = []
                for where, text in {"pull request title": title, "pull request body": body,
                                    "round comment": round_body, "commit message": message,
                                    "branch": branch}.items():
                    # a deny word in the name of a directory that is in the base counts no
                    # more here than in neutral_form: the owner cannot reword it
                    hits += guard.check_prose(where, text, deny_skip=name_skip)
                why = None
            except publicguard.GuardUnavailable as exc:
                hits, why = [], str(exc)
            if hits:
                self.write_rejected(n, "Public text refused before publish", self.guard_lines(hits) + [
                    "", "Nothing was published. Submit the slice again with plain text that "
                    "names no weakness, no attack and no private item. The same tree may "
                    "be submitted again with new words."])
                self.stake(n, "public_text_refused",
                           info={"kinds": sorted({h.kind for h in hits})})
                return
            if why:
                self.refuse_guard_unavailable(n)
                return
        body_file = self.wtext(f"slice-{n}-r{rnd}-pr-body.md", body)
        round_file = self.wtext(f"slice-{n}-r{rnd}-round-comment.md", round_body)
        pub = publish.Publisher(self.run, self.repo, self.remote, self.svc.gh,
                                mode="fix-pr" if head else "branch", branch=branch, run_id=rid,
                                base_branch=p["base_branch"], scope=f"s{n}r{rnd}")
        try:
            if head:
                # A later round: one new commit on the pull request's head.
                # The push below goes through only when the branch on GitHub
                # is still the supervisor's last push. A branch with anything
                # else on it (also a merge of develop from "Update branch") is
                # left alone: a commit on top of it would carry a tree that
                # was validated on another base.
                extra = [] if self.repo.is_ancestor(base, head) else [base]
                sha = pub.commit(tree, head, message, extra_parents=extra)
            else:
                sha = pub.commit(tree, base, message)
            pub.push(sha, head)
            number, url = pub.pr(title, body_file, round_body_file=round_file, replace=private)
            pub.landed(sha, number, tree)
            pub.status(sha)
        except sup.Interrupted:
            raise
        except adapters.PublicTextRefused as exc:
            # Never tried again: the same texts would be refused again.
            self.run.append("note", publish_refused=str(exc)[:300], slice=n)
            self.write_rejected(n, "Public text refused before publish", [
                f"- {exc}", "", "Submit the slice again with other text."])
            self.stake(n, "public_text_refused", info={"kinds": ["gh_refused"]})
            return
        except (publish.PublishError, gitops.GitError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.run.append("note", publish_error=str(exc)[:500], slice=n)
            step = getattr(exc, "step", "network")
            if step == "push" and "remote head moved" in str(exc):
                self.branch_moved(n, branch)
                return
            if step == "landed" and self.pushed_commit_is_not_the_head(n, rnd, branch):
                # someone pushed between the supervisor's push and its check:
                # a moved branch, not an outage
                self.branch_moved(n, branch)
                return
            # A push, a GitHub call or the landed check that failed: GitHub
            # may be away for a while. The steps are recorded one by one, so
            # the same publish goes on from where it stopped. Only a commit
            # whose tree is not the validated tree is never tried again.
            if step != "commit" and self.net_failed(n, exc, f"publish ({step})"):
                return
            self.stake(n, "step_failed", info={"step": step})
            return
        self.run.append("slice_published", slice=n, round=rnd, sha=sha, pr=number, url=url,
                        started=started)
        self.heads[n] = sha
        self.pushed_at[n] = started
        self.book.set_pr(n, number, branch)
        self._landing_due[n] = time.time() + LANDING_POLL_SECS
        self.stake(n, "published", info={"sha": sha, "pr": number})

    def refuse_guard_unavailable(self, n):
        """Not the owner's words: the run's check data is gone or cannot be
        read. Nothing is published until a person repairs the run; a new
        submit is refused the same way."""
        self.write_rejected(n, "Public-text check unavailable", [
            "- the public-text check could not run on the host, so nothing was "
            "published. This is not a fault in the slice's text; the run waits "
            "for a person to repair the check data."])
        self.stake(n, "guard_unavailable", info={"kinds": ["guard_unavailable"]})

    def neutral_form(self, n, changed, base_tree):
        """(title, summary, skip) of a private run's pull request for the diff
        `changed`: the fixed form of publish.neutral_title and
        publish.neutral_summary, from the directories of the changed files.
        A directory name that the public-text check refuses is left out
        (a directory that exists in the base has its deny words let through, as
        in check_diff: the name is public already; `skip` holds those deny
        words, for the checks of the whole texts). None
        (the round is refused, nothing is published) when the check cannot
        run, or when it refuses every name there is to show."""
        packages = publish.changed_packages(e.path for e in changed)
        try:
            guard = self.guard_now()
            shown, hits, skip = [], [], set()
            for pkg in packages:
                if not publish.showable(pkg):
                    continue        # a name with other characters is left out, not refused
                name = publish._shown(pkg)
                if pkg != "." and self.base_has_dir(base_tree, pkg):
                    found = guard.check_prose("pull request title", name, deny=False)
                    skip |= publicguard.deny_terms(name, guard.off)
                else:
                    found = guard.check_texts({"pull request title": name})
                if found:
                    hits += found
                else:
                    shown.append(pkg)
        except publicguard.GuardUnavailable:
            self.refuse_guard_unavailable(n)
            return None
        if hits and not shown:
            self.write_rejected(n, "Public text refused before publish", self.guard_lines(hits) + [
                "", "Nothing was published. Every directory that this slice changes has a "
                "name that the public-text check refuses, and the pull request names the "
                "directories that a slice changes."])
            self.stake(n, "public_text_refused", info={"kinds": sorted({h.kind for h in hits})})
            return None
        title = publish.neutral_title(shown, len(packages))
        summary = publish.neutral_summary(shown, len(packages), len(changed)).strip()
        skip = frozenset(skip)
        if (guard.check_prose("pull request title", title, deny_skip=skip)
                or guard.check_prose("pull request body", summary, deny_skip=skip)):
            # each name is plain alone, but the words together are not: no
            # directory name at all, a form the owner has nothing to repair in
            title = publish.GENERIC_TITLE
            summary = publish.neutral_summary([], len(packages), len(changed)).strip()
        return title, summary, skip

    def base_has_dir(self, base_tree, path):
        """True when `path` is a directory of the base tree."""
        try:
            proc = self.repo.git("cat-file", "-t", f"{base_tree}:{path}", check=False, timeout=60)
        except (gitops.GitError, subprocess.TimeoutExpired):
            return False
        return proc.returncode == 0 and proc.stdout.strip() == b"tree"

    def branch_moved(self, n, branch):
        """The slice's branch on GitHub is not the supervisor's last push.
        The round is not published. The supervisor closes the slice's pull
        request, with a comment that says why, so that it does not stay open
        with nobody working on it; the owner delivers the change under
        another slice number."""
        s = self.book.get(n)
        if s is not None and s.pr:
            # a pull request that merged and whose branch GitHub then removed
            # looks the same from the push: ask first
            try:
                self.poll_slice(s)
            except sup.Interrupted:
                raise
            except Exception:
                pass
            if s.state != S.PUBLISH:
                return
        self.write_rejected(n, "The branch on GitHub is not what the supervisor pushed", [
            f"`{branch}` exists on GitHub with content the supervisor did not push, or it was "
            "replaced or removed. This round was not published.", "",
            "Deliver the change under another slice number."])
        self.stake(n, "branch_moved")
        self.close_moved(s)

    def close_moved(self, s):
        """Close the pull request of a slice that ended in
        REJECTED(branch_moved). Called again at every look at the pull request
        until it is closed: a pull request left open would keep the slice, and
        with it done.md, open for ever. The comment is posted once, after the
        close worked."""
        if s is None or not s.pr or s.state != S.REJECTED or s.reason != "branch_moved":
            return
        n = s.number
        try:
            rid = self.public_run_id()
            self.svc.gh.close_pr(s.pr)
            marker = f"<!-- cfgms-fsm-branch-moved:{rid}.s{n} -->"
            if not any(marker in b for b in self.svc.gh.pr_comment_bodies(s.pr)):
                self.svc.gh.comment(s.pr, self.wtext(
                    f"slice-{n}-branch-moved.md",
                    f"{marker}\nThe supervisor of FSM run `{rid}` closed this pull "
                    f"request: its branch holds commits the supervisor did not push, so it cannot "
                    f"add a round to it. The change will come in a new pull request.\n"))
        except sup.Interrupted:
            raise
        except Exception as exc:
            self.note_once(("close_moved", n, type(exc).__name__),
                           warning=f"slice {n}: pull request #{s.pr} not closed yet: "
                                   f"{type(exc).__name__}: {str(exc)[:200]}")

    def pushed_commit_is_not_the_head(self, n, rnd, branch):
        done = self.run.publish_steps(f"s{n}r{rnd}").get("commit")
        try:
            current = self.remote.ls_remote(f"refs/heads/{branch}")
        except gitops.GitError:
            return False
        return bool(done) and current != done["sha"]

    # --- 4. published slices --------------------------------------------------------------
    def poll_landing(self):
        now = time.time()
        for s in sorted(self.book.slices.values(), key=lambda s: s.number):
            if not s.pr or s.state in S.TERMINAL or s.state == S.PUBLISH:
                continue
            if now < self._landing_due.get(s.number, 0):
                continue
            self._landing_due[s.number] = now + LANDING_POLL_SECS
            try:
                self.poll_slice(s)
            except sup.Interrupted:
                raise
            except Exception as exc:
                self.note_once(("landing", s.number, type(exc).__name__),
                               warning=f"slice {s.number}: pull request state not read: "
                                       f"{type(exc).__name__}: {str(exc)[:200]}")

    def poll_slice(self, s):
        st = self.svc.gh.pr_state(s.pr)
        if not st:
            return
        if st["state"] == "MERGED":
            self.try_fetch_develop()
            self.stake(s.number, "merged", info={"merge_commit": st["merge_commit"], "pr": s.pr})
        elif st["state"] == "CLOSED":
            self.stake(s.number, "closed", info={"pr": s.pr})
        elif s.state in (S.LANDING, S.NEEDS_OWNER):
            view = self.svc.gh.pr_signals(s.pr)
            if view is None:
                # no read, no answer: neither a wake nor "it has gone away"
                self.note_once(("signals", s.number), warning=f"slice {s.number}: the signals of "
                               f"pull request #{s.pr} cannot be read; the owner is not woken for "
                               "checks, review or queue until they can")
                return
            sig = landing.signal(view, head=self.heads.get(s.number),
                                 since=self.pushed_at.get(s.number), trusted=self.trusted_login)
            hold, sig = self.ci_rerun_step(s, view, sig)
            if hold:
                return          # the failed jobs are being run again: no wake yet
            if sig and (s.state == S.LANDING or sig != s.reason):
                # LANDING: something needs the owner. NEEDS_OWNER: something
                # else than what the owner was told needs it now.
                if s.ctx.wakes > 0:
                    info = {"pr": s.pr}
                    if sig == "checks_failed":
                        info.update(self.base_tip_stake(s.number))
                        self.write_checks_log(s, view.get("head") or "")
                    self.stake(s.number, sig, info=info)
                elif ("wakes", s.number, s.ctx.round) not in self._noted:
                    self.note_once(("wakes", s.number, s.ctx.round), warning=f"slice {s.number} round "
                                   f"{s.ctx.round}: {sig}, and no wake is left for this round")
                    self.log(f"slice {s.number}: {sig} on pull request #{s.pr}; the owner was woken "
                             f"{S.DEFAULT_WAKE_BUDGET} times for this round and is not woken again. "
                             "The slice waits for a merge, a close or a new round.")
            elif (s.state == S.NEEDS_OWNER and not sig and view.get("head") == self.heads.get(s.number)
                  and landing.gone(view, s.reason)):
                # what the owner was woken for has gone away without a new round
                self.stake(s.number, "cleared", info={"pr": s.pr})
            elif s.state == S.NEEDS_OWNER and s.reason == "checks_failed" and sig == "checks_failed":
                self.check_base_moved(s)
        else:
            self.close_moved(s)

    # --- the one rerun of the failed jobs of a head that looks like a flake ---------------
    def ci_note(self, n, head, phase, **fields):
        """Record a step of the rerun of `head` of slice `n` in state.jsonl
        (a `note` with a `ci_rerun` dict) and in memory. A phase in
        CI_RERUN_FINAL ends it: the head is never rerun again, also after a
        restart of the supervisor."""
        s = self.book.get(n)
        d = dict(self._ci_rerun.get((n, head)) or {}, slice=n, head=head, phase=phase,
                 round=s.ctx.round if s else None, **fields)
        self._ci_rerun[(n, head)] = d
        self.run.append("note", ci_rerun=d)
        return d

    def ci_rerun_step(self, s, view, sig):
        """(hold, sig) for the signal of a slice. `hold` is True when the owner
        must not be woken for `sig` now, because the failed CI jobs of the head
        are waiting to be run again or are being run again (ciflake.py judges;
        at most one rerun for each head sha). Only "no signal" and
        `checks_failed` are ever held, and only in LANDING. A conflict, a
        review verdict, a removal from the merge queue (also when the failed
        rollup of the old attempt hides it: `sig` is then the one it hid) act
        at once as before. A slice that is not in LANDING is never held: the
        owner is already woken, and only the end of a rerun is noted."""
        head = self.heads.get(s.number)
        if not ci_rerun_enabled() or not head or view.get("head") != head:
            return False, sig
        rec = self._ci_rerun.get((s.number, head))
        phase = (rec or {}).get("phase")
        try:
            if phase == "requested":
                held = self.ci_rerun_follow(s, head, rec, sig)
            elif phase in CI_RERUN_FINAL or sig != landing.CHECKS_FAILED or s.state != S.LANDING:
                return False, sig
            else:
                # the failed rollup hides a conflict, a review verdict or a
                # queue kick: act on that, before any request is sent
                hidden = landing.signal(dict(view, rollup=""), head=head,
                                        since=self.pushed_at.get(s.number), trusted=self.trusted_login)
                if hidden:
                    return False, hidden
                held = self.ci_rerun_decide(s, head, rec)
            if not held or s.state != S.LANDING:
                return False, sig
            # the failed rollup of the old attempt takes the place of every
            # signal after a conflict: ask again without it. Only what is
            # left empty (or is still checks_failed) is held.
            hidden = landing.signal(dict(view, rollup=""), head=head, since=self.pushed_at.get(s.number),
                                    trusted=self.trusted_login)
            return (False, hidden) if hidden else (True, sig)
        except sup.Interrupted:
            raise
        except Exception as exc:
            self.ci_note(s.number, head, "skipped",
                         why=f"error: {type(exc).__name__}: {str(exc)[:150]}")
            return False, sig

    def ci_rerun_decide(self, s, head, rec):
        """The first look at the failed checks of a head: skip (the owner is
        woken as before), wait until the failed workflow runs have ended, or
        ask GitHub to run their failed jobs again. True: wait."""
        n = s.number
        # one deadline for every GitHub read of this decision (the loop does
        # nothing else meanwhile); when it is over, the owner is woken as before
        deadline = time.monotonic() + CI_RERUN_DECIDE_SECS

        def left(cap=CHECKS_LOG_READ_SECS):
            rest = deadline - time.monotonic()
            if rest < 1:
                raise CiRerunTimeout()
            return min(cap, rest)

        try:
            got = self.svc.gh.head_checks(head, timeout=left(), deadline=deadline)
            if not got or not got[1]:
                self.ci_note(n, head, "skipped", why="the check runs cannot be listed in full")
                return False

            def read_log(job_id):
                if job_id not in self._job_logs:
                    if deadline - time.monotonic() < 5:
                        return None
                    while len(self._job_logs) >= 12:        # a bound on what is kept
                        self._job_logs.pop(next(iter(self._job_logs)))
                    self._job_logs[job_id] = self.svc.gh.job_log(job_id, timeout=left())
                return self._job_logs[job_id]

            def poster():
                # the login the flake issues are trusted by: read once for
                # the run, inside the deadline (not through epic_audit's
                # retry, which waits up to 120 s)
                if not self._ci_poster:  # an empty answer is not kept
                    login = os.environ.get("CFGMS_AUDIT_POSTER", "").strip()
                    if not login:
                        login = self.svc.gh._gh(["api", "user", "--jq", ".login"], timeout=left()
                                                ).stdout.decode().strip()
                    self._ci_poster = login
                return self._ci_poster

            verdict = ciflake.judge(
                got[0], read_log,
                lambda: self.svc.gh.compare_files(self.params["base_branch"], head, timeout=left(),
                                                  deadline=deadline),
                lambda: self.svc.gh.open_flake_issues(timeout=left(), poster=poster))
            if not verdict.rerun:
                self.ci_note(n, head, "skipped", **verdict.to_note())
                return False
            started = None if verdict.pending else self.ci_rerun_request(s, head, verdict, deadline)
        except CiRerunTimeout:
            self.ci_note(n, head, "skipped", why=f"the reads took more than {CI_RERUN_DECIDE_SECS:g} s")
            return False
        if started is not None:
            return started
        # a failed workflow run has jobs that still run (or does not show that
        # it ended): GitHub refuses to rerun it until it ends
        since = (rec or {}).get("waiting_since") or time.time()
        if ci_now() - since > CI_RERUN_WAIT_SECS:
            self.ci_note(n, head, "skipped", why="the workflow runs did not end in time",
                         waited=round(ci_now() - since, 1))
            return False
        if not rec:
            self.ci_note(n, head, "waiting", waiting_since=since, **verdict.to_note())
        return True

    def ci_rerun_request(self, s, head, verdict, deadline):
        """Ask GitHub to run the failed jobs of every failed workflow run of
        the head again. The request is recorded before it is sent: a restart
        in between never sends a second one. True: asked, wait for the
        result. False: not asked (noted). None: a run does not show that it
        ended yet. A run with an attempt after the first was run again by
        somebody: not again."""
        n = s.number

        def left():
            rest = deadline - time.monotonic()
            if rest < 1:
                raise CiRerunTimeout()
            return min(CHECKS_LOG_READ_SECS, rest)

        attempts = {}
        for run in verdict.runs:
            info = self.svc.gh.run_info(run, timeout=left())
            if info is None:
                self.ci_note(n, head, "skipped", why=f"workflow run {run} cannot be read")
                return False
            if info["status"] != "completed":
                return None
            if info["attempt"] > 1:
                self.ci_note(n, head, "skipped",
                             why=f"workflow run {run} is at attempt {info['attempt']}: run again already")
                return False
            attempts[str(run)] = info["attempt"]
        self.ci_note(n, head, "requested", requested_at=time.time(), attempts=attempts,
                     **verdict.to_note())
        self._job_logs.clear()
        for run in verdict.runs:
            # from here on the request may be on its way: only a clear refusal
            # of GitHub ends it. A timeout, a late answer or a run whose
            # attempt has not moved yet stays "requested"; ci_rerun_follow
            # watches run_attempt up to CFGMS_FSM_CI_RERUN_START_SECS.
            try:
                ok, why = self.svc.gh.rerun_failed_jobs(run, timeout=left())
                if ok or not adapters.rerun_refused(why):
                    continue
                info = self.svc.gh.run_info(run, timeout=left()) or {}
            except CiRerunTimeout:
                self.log(f"slice {n}: the time for the reads ended while the rerun was asked for; "
                         "its run_attempt is watched")
                return True
            if info.get("attempt", 0) > attempts[str(run)] or info.get("status") != "completed":
                continue            # someone else (the orchestrator) ran it again just now
            self.ci_note(n, head, "refused", refused_run=run, refused_why=why.strip()[:150])
            self.log(f"slice {n}: GitHub refused the rerun of workflow run {run}")
            return False
        self.log(f"slice {n}: the failed jobs of {head[:12]} were run again once "
                 f"({len(verdict.tests)} failing tests, {len(verdict.runner)} runner faults); "
                 "the owner is not woken for them")
        return True

    def ci_rerun_follow(self, s, head, rec, sig=""):
        """After the rerun request: True while the rerun has not ended (the
        old failure is still shown, or the jobs run). False when it passed or
        failed again (noted: the normal signal then decides) or when GitHub
        did not start it or did not end it in time. The reads of one look
        take at most CI_RERUN_FOLLOW_SECS in all."""
        n = s.number
        age = ci_now() - float(rec.get("requested_at") or 0)
        deadline = time.monotonic() + CI_RERUN_FOLLOW_SECS
        infos = {}
        for run in (rec.get("attempts") or {}):
            rest = deadline - time.monotonic()
            infos[run] = self.svc.gh.run_info(int(run), timeout=min(CHECKS_LOG_READ_SECS, rest)) \
                if rest >= 1 else None
        if any(i is None for i in infos.values()):
            if age > CI_RERUN_FINISH_SECS:
                self.ci_note(n, head, "timed_out", why="the workflow runs cannot be read", age=round(age, 1))
                return False
            return True
        if any(i["attempt"] <= rec["attempts"][run] for run, i in infos.items()):
            if age > CI_RERUN_START_SECS:
                self.ci_note(n, head, "not_started", age=round(age, 1))
                self.log(f"slice {n}: GitHub did not start the rerun of {head[:12]}")
                return False
            return True
        if any(i["status"] != "completed" for i in infos.values()):
            if age > CI_RERUN_FINISH_SECS:
                self.ci_note(n, head, "timed_out", age=round(age, 1))
                return False
            return True
        extra = {}
        if all(i["conclusion"] == "success" for i in infos.values()):
            if sig == landing.CHECKS_FAILED and s.state == S.LANDING:
                # the runs passed and the rollup still says failed: give GitHub
                # a moment to catch up before the owner is woken for it
                since = self._ci_passed_at.setdefault((n, head), time.time())   # memory only
                if ci_now() - since < CI_RERUN_SETTLE_SECS:
                    return True
                extra["settled_after"] = round(ci_now() - since, 1)
            self.ci_note(n, head, "passed", **extra)
            tests = ", ".join(f"{p} {t}" for p, t, *_ in (rec.get("tests") or [])[:10])
            self.log(f"slice {n}: the rerun of {head[:12]} passed (flaky: {tests or 'runner fault'})")
        else:
            self.ci_note(n, head, "failed_again")
        return False

    def ci_rerun_notes(self, n, head, jobs):
        """The lines for the top of checks.log when the failed jobs of this
        head were run again once: what failed both times and what failed only
        once (ciflake.rerun_notes). `jobs` carry the logs just read."""
        rec = self._ci_rerun.get((n, head))
        if not rec or rec.get("phase") in (None, "skipped", "waiting"):
            return []
        second, agg = set(), ciflake.aggregators()
        try:
            for j in jobs or []:
                if j.get("name") in agg or j.get("conclusion") == "cancelled":
                    continue
                if j.get("log") is None:
                    second = None
                    break
                second |= ciflake.parse_job_log(j["log"])["tests"]
            return ciflake.rerun_notes(rec, None if second is None else sorted(second))
        except Exception as exc:
            self.note_once(("ci_rerun_notes", n), warning=f"slice {n}: rerun notes not written: "
                                                       f"{type(exc).__name__}")
            return []

    def write_checks_log(self, s, head):
        """Before the owner is woken for checks_failed: the failed CI job
        logs of the head commit, read on the host (the owner has no GitHub
        credential), cleaned and capped (cilog.build), into the slice's
        context folder as checks.log. All reads together take at most
        CHECKS_LOG_BUDGET_SECS, because the loop does nothing else meanwhile
        (a stop request included). Never stops the wake: what cannot be read
        is said in the file. The supervisor's known credentials are redacted,
        and a text in which the credential scan still finds one is withheld;
        the file says so."""
        n = s.number
        deadline = time.monotonic() + CHECKS_LOG_BUDGET_SECS
        try:
            listed = (self.svc.gh.failed_check_jobs(head, timeout=CHECKS_LOG_READ_SECS, deadline=deadline)
                      if head else None)
            jobs, complete = listed if listed else (None, True)
            for j in (jobs or [])[:cilog.MAX_JOBS]:
                left = deadline - time.monotonic()
                if left < 5:
                    j["log"], j["why"] = None, "not read: the time for reading logs ran out"
                    continue
                j["log"] = (self._job_logs[j["id"]] if self._job_logs.get(j["id"]) is not None
                            else self.svc.gh.job_log(j["id"], timeout=min(CHECKS_LOG_READ_SECS, left)))
            text = cilog.build(n, s.ctx.round, s.pr, head, jobs, complete=complete,
                               notes=self.ci_rerun_notes(n, head, jobs))
            token, _ = self.svc.claude_token()
            for secret in (token, self.svc.gh.token()):
                if secret:
                    text = text.replace(secret, "[REDACTED]")
            if self.scanner().scan_texts({cilog.FILE_NAME: text}):
                text = (f"The CI failure logs of slice {n} round {s.ctx.round} were withheld: "
                        "the credential scan found a credential in them.\n")
                self.note_once(("checks_log_secret", n, s.ctx.round),
                               warning=f"slice {n}: checks.log withheld (credential scan)")
        except sup.Interrupted:
            raise
        except Exception as exc:
            self.note_once(("checks_log", n, type(exc).__name__),
                           warning=f"slice {n}: CI logs not read: {type(exc).__name__}: {str(exc)[:200]}")
            text = (f"The CI failure logs of slice {n} round {s.ctx.round} could not be read "
                    "by the supervisor.\n")
        self._job_logs.clear()
        try:
            safefs.write_file(self.slice_dir(n), cilog.FILE_NAME, text, mode=0o644)
        except (OSError, safefs.UnsafePath) as exc:
            self.note_once(("checks_log_write", n, type(exc).__name__),
                           warning=f"slice {n}: checks.log not written: {type(exc).__name__}")

    def base_tip_stake(self, n):
        """The base-branch tip to stake when slice `n` enters
        NEEDS_OWNER(checks_failed): {"base_tip": <sha>} for the slice_transition
        record, or {} when the base branch cannot be fetched now (the first
        fetch of check_base_moved stakes it then, without a wake). A new
        failure starts a new stake: what this supervisor remembers of the
        last one is dropped, and base_state reads the new one back from the
        record."""
        self._base_due[n] = time.time() + BASE_MOVED_POLL_SECS
        self._base_tips.pop(n, None)
        if not self.try_fetch_develop():
            return {}
        return {"base_tip": self.x["develop"]}

    def base_state(self, n, rnd):
        """(staked tip or None, fired) of slice `n` round `rnd` in
        NEEDS_OWNER(checks_failed): the base tip staked for the current
        failure, and whether that failure has had its one base_moved wake.
        Read from state.jsonl unless this supervisor knows it: the newest
        checks_failed slice_transition of the slice in this round starts a
        failure (its info.base_tip, not fired); a base_moved one marks it
        fired; a later `note` with base_stake gives the tip; any other
        transition of the slice, or another round, ends the failure."""
        got = self._base_tips.get(n)
        if got and got[0] == rnd:
            return got[1], got[2]
        tip, fired = None, False
        for rec in self.run.records():
            if rec.get("type") == "slice_transition" and rec.get("slice") == n:
                info = rec.get("info") or {}
                if rec.get("round") != rnd:
                    tip, fired = None, False
                elif rec.get("event") == "base_moved":
                    tip, fired = info.get("base_tip") or tip, True
                elif rec.get("event") == "checks_failed":
                    tip, fired = info.get("base_tip"), False
                else:
                    tip, fired = None, False
            elif rec.get("type") == "note" and isinstance(rec.get("base_stake"), dict):
                b = rec["base_stake"]
                if b.get("slice") == n and b.get("round") == rnd:
                    tip = b.get("tip")
        if tip:
            self._base_tips[n] = (rnd, tip, fired)
        return tip, fired

    def check_base_moved(self, s):
        """A slice in NEEDS_OWNER(checks_failed) whose base branch moved since
        the failure: the owner is woken (`base_moved`) to merge the base
        branch and submit again. A run again of the checks would test the old
        merge ref, so a failure that the base branch caused and fixed later
        never clears by itself. One such wake per failure: a busy base branch
        must not spend the round's wakes, which a review or a conflict needs.
        It can come again only after a new checks_failed or in a new round. At
        most one fetch per BASE_MOVED_POLL_SECS; a failed fetch wakes no one."""
        n, rnd = s.number, s.ctx.round
        now = time.time()
        if now < self._base_due.get(n, 0):
            return
        self._base_due[n] = now + BASE_MOVED_POLL_SECS
        staked, fired = self.base_state(n, rnd)
        if fired:
            return
        if not self.try_fetch_develop():
            return
        tip = self.x["develop"]
        if not staked:
            # no tip was staked (the fetch failed at checks_failed, or the
            # record is older than this check): this tip is the stake
            self._base_tips[n] = (rnd, tip, False)
            self.run.append("note", base_stake={"slice": n, "round": rnd, "tip": tip})
            return
        if tip == staked:
            return
        if s.ctx.wakes <= 0:
            self.note_once(("base_moved_wakes", n, rnd),
                           warning=f"slice {n} round {rnd}: {self.params['base_branch']} moved "
                                   "since its checks failed, and no wake is left for this round")
            return
        self.stake(n, "base_moved", info={"pr": s.pr, "base_tip": tip, "previous_base_tip": staked},
                   quiet=True)
        self._base_tips[n] = (rnd, tip, True)
        self.olog.push(O.base_moved_text(n, rnd, s.pr, self.params["base_branch"]))

    # --- orc wakes (po-act.sh wake) --------------------------------------------------------
    def _wake_requests(self):
        """wake.take_requests, one request at a time (a request is removed
        only when the one before it is handled), with a request file that
        cannot be removed recorded once and never read again, and a folder
        that cannot be read noted once (the loop goes on)."""
        taken = wake.take_requests(self.run.path, skip=self._wake_stuck)
        while True:
            try:
                name, req, removed = next(taken)
            except StopIteration:
                return
            except OSError as exc:
                self.note_once(("wake_dir", type(exc).__name__),
                               warning=f"{wake.REQUEST_DIR}/ cannot be read: {type(exc).__name__}")
                return
            if removed:
                yield name, req
                continue
            self._wake_stuck.add(name)
            self._drop_wake(0, "not_removable", request=name)

    def handle_wakes(self, stale_before_ns=None):
        """The requests of `po-act.sh wake` (wake.py): each is removed, then
        delivered or dropped (wake_one). A request whose file name says it was
        written before `stale_before_ns` is dropped (stale_at_start). Any
        error while one is handled drops it with internal_error, and an
        interrupt drops it with run_ended (the requests not yet taken stay on
        disk for drive() to drop), each only when its result line is not out
        yet: every request ends in one FSM_WAKE_DELIVERED or FSM_WAKE_DROPPED
        line (README: the signal windows that remain)."""
        for name, req in self._wake_requests():
            n, rel = (req["slice"], req["path"]) if req else (0, "")
            if req is not None and stale_before_ns is not None \
                    and wake.request_time_ns(name) < stale_before_ns:
                self._drop_wake(n, "stale_at_start", rel)
                continue
            self._wake_answered = False
            try:
                self.wake_one(req)
            except sup.Interrupted:
                if not self._wake_answered:
                    self._drop_wake(n, "run_ended", rel)
                raise
            except Exception as exc:
                if not self._wake_answered:
                    self._drop_wake(n, "internal_error", rel,
                                    error=f"{type(exc).__name__}: {str(exc)[:300]}")
                self._wake_log(f"orc wake: {type(exc).__name__} while a request was handled"
                               f" (its result line was written once)")

    def _wake_result(self, line):
        """The one result line of the request in hand (FSM_WAKE_DELIVERED or
        FSM_WAKE_DROPPED). Marked first, so a signal can never add a second
        line for it (at worst it leaves none: README)."""
        self._wake_answered = True
        self._wake_log(line)

    def _wake_log(self, line):
        """Supervisor.log, where a log file that cannot be written (a full
        disk) does not stop the wake handling: the line is on stdout first."""
        try:
            self.log(line)
        except OSError:
            pass

    def start_wakes(self):
        """At the start of the owner loop: a request written before this
        supervisor took the run lock was meant for an earlier supervisor and
        is dropped; one written since (a wake sent while this resumed run was
        getting ready) is handled. `po-act.sh wake` takes a request only
        while some supervisor holds the lock, and acquire_lock writes the lock
        file, so its mtime is when this one took it."""
        try:
            locked_ns = self.run.p("lock").stat().st_mtime_ns
        except OSError:
            locked_ns = 0
        self.handle_wakes(stale_before_ns=locked_ns)

    def clear_wakes(self, reason):
        """Drop every request there is: at the end of the run."""
        for _name, req in self._wake_requests():
            self._drop_wake(req["slice"] if req else 0, reason, req["path"] if req else "")

    def _drop_wake(self, n, reason, rel="", **extra):
        # the log line first (stdout, then supervisor.log): it is the result
        # po-act's caller reads, and it must be there even when the record
        # cannot be written. Neither failure stops the wake handling.
        self._wake_result(f"FSM_WAKE_DROPPED:{self.run.run_id}:{n}:{reason}")
        try:
            self.run.append("note", orc_wake_dropped={"slice": n, "reason": reason, "path": rel},
                            **extra)
        except OSError as exc:
            self._wake_log(f"orc wake: the drop was not recorded in state.jsonl:"
                           f" {type(exc).__name__}")

    def wake_one(self, req):
        """Deliver one orc wake, or drop it. Delivered: the note is in the
        epic's own folder, the slice waits for the owner (slices.OWNER_TURN:
        REJECTED, STALE or NEEDS_OWNER) in the round the request recorded, fewer
        than ORC_WAKE_LIMIT orc wakes reached it in that round, the note is still a regular file with the recorded
        SHA-256, and the run's secret scanner finds nothing in it. The checked
        bytes are copied to context/orc-notes/<sha256>.md (read-only in the
        container: every owner container has the memory clone read-write, so
        the owner must read the copy), then one owner event
        (owner.orc_note_text) points there. The slice's state, round, round
        budget and wakes do not change. A wake is counted (and its `orc_wake`
        note written) only after the event is queued: a failure before that
        spends no wake. A restart between the event and the note can give
        the slice one more wake than ORC_WAKE_LIMIT in that round."""
        if req is None:
            return self._drop_wake(0, "bad_request")
        n, rel, sha = req["slice"], req["path"], req["sha256"]
        if not wake.in_epic_folder(rel, self.epic):
            return self._drop_wake(n, "note_not_in_epic_folder", rel)
        s = self.book.get(n)
        if s is None or s.state not in S.OWNER_TURN:
            return self._drop_wake(n, "slice_not_waiting", rel)
        rnd = s.ctx.round
        if req["round"] != rnd:
            return self._drop_wake(n, "round_changed", rel)
        if self.orc_wakes.get((n, rnd), 0) >= ORC_WAKE_LIMIT:
            return self._drop_wake(n, "orc_wake_limit", rel)
        try:
            data = wake.read_note(self.params["memory_dir"], rel)
        except wake.Refused:
            data = None
        if data is None or retry_rule.sha256_hex(data) != sha:
            return self._drop_wake(n, "note_changed", rel)
        if self.scanner().scan_texts({"orc_note": data.decode("utf-8")},
                                     scan_dir=self.run.p("scan")):
            # the finding is never logged or recorded
            return self._drop_wake(n, "note_secret_detected", rel)
        ndir = self.run.context_dir / wake.NOTES_DIR
        os.makedirs(ndir, mode=0o755, exist_ok=True)
        safefs.write_file(ndir, wake.copy_name(sha), data, mode=0o644)
        self.olog.push(O.orc_note_text(n, rnd, s.pr, sha))
        # counted only once the event is queued: a failure before this point
        # spends no wake (handle_wakes drops it with internal_error)
        self.orc_wakes[(n, rnd)] = self.orc_wakes.get((n, rnd), 0) + 1
        self._wake_result(f"FSM_WAKE_DELIVERED:{self.run.run_id}:{n}")
        try:
            self.run.append("note", orc_wake={"slice": n, "round": rnd, "path": rel, "sha256": sha})
        except OSError as exc:
            # the event is queued; only the count after a restart misses it
            self._wake_log(f"orc wake: the delivery was not recorded in state.jsonl:"
                           f" {type(exc).__name__}")

    def trusted_login(self, login):
        """True when `login` may write to the repository: its review verdict
        counts. Only an answer GitHub gave is remembered: a lookup that failed
        is asked again at the next poll."""
        if not login:
            return False
        if login not in self._trusted:
            perm = self.svc.gh.permission(login)
            if not perm:
                return False
            self._trusted[login] = perm in sup.TRUSTED_PERMS
        return self._trusted[login]

    # --- 5. the owner ---------------------------------------------------------------------
    def read_claim_file(self, name):
        text, problem = outputs.read_nofollow(self.run.out_dir, name, DONE_CAP)
        if problem and problem != "absent":
            self.note_once(("out", name, problem), warning=f"out/{name}: {problem}")
        return text if text and text.strip() else None

    def facts(self):
        return self.olog.facts(self.book, done=self.read_claim_file("done.md") is not None,
                               blocked=self.read_claim_file("blocked.md") is not None)

    def read_token(self):
        """Services.claude_token, tried again when the read timed out."""
        token, why = self.svc.claude_token()
        for _ in range(TOKEN_TIMEOUT_RETRIES):
            if token or why != "timeout":
                break
            time.sleep(TOKEN_RETRY_SECS)
            token, why = self.svc.claude_token()
        return token, why

    def ensure_container(self):
        status, _code = self.svc.docker.inspect_exit(self.name)
        if status == "running":
            if self.svc.docker.label(self.name, "run_id") == self.run.run_id:
                return
            # a container of another run of this epic (ended or abandoned): its
            # mounts are that run's workspace and context
            self.run.append("note", warning=f"{self.name} belongs to another run: replaced")
        p, x = self.params, self.x
        token, why = self.read_token()
        if not token and token_must_be_read(why):
            # the launch gate refuses this; here it is a container that is
            # started again later in the run
            raise TokenUnreadable(why)
        cred_args = agent_session.claude_credential_args(bool(token), self.svc.credentials_file())
        if not token:
            self.run.append("note", warning=f"agent token {why}: using credentials file mount")
        # The same move of a `.git` entry at the top of the memory folder as at
        # the gates. It never stops the run: that would let one owner stop the
        # run of another. When it cannot move the entry, the container starts
        # and the note says so; notes-sync moves or holds the entry later.
        qrc, qline = quarantine_memory_git(p["memory_dir"])
        if qline != "NONE":
            self.run.append("note", memory_git=qline, memory_git_rc=qrc)
            self.log(f"memory folder .git at container start: {qline}")
        env_extra = {"CLAUDE_CODE_OAUTH_TOKEN": token} if token else {}
        metrics = Path(p["tooling_root"]) / "metrics"
        self.containers += 1
        argv = owner_session.docker_argv(
            epic=self.epic, run_id=self.run.run_id, workspace=self.run.workspace,
            context_dir=self.run.context_dir, out_dir=self.run.out_dir,
            session_dir=x["session_dir"], trust=agent_session.trust_file(self.name, self.containers),
            canon_dir=p["canon_dir"], memory_dir=p["memory_dir"], cred_args=cred_args,
            metrics_dir=str(metrics) if metrics.is_dir() else None, base_branch=p["base_branch"])
        try:
            gh_token = self.svc.gh.token()
        except Exception:
            gh_token = None
        res = owner_session.start(self.svc.docker, argv, self.name, env_extra,
                                  canon_dir=p["canon_dir"], memory_dir=p["memory_dir"],
                                  gh_token=gh_token)
        self.run.append("owner_container", container=self.name, n=self.containers, ok=res["ok"],
                        container_id=str(res["container_id"])[:80], error=res["error"][:300])
        if not res["ok"]:
            self.run.p("logs", f"owner-start-{self.containers}.log").write_text(res["log_tail"] or "")
            raise RuntimeError(res["error"])
        # the record the run index and po-act's launch wait read
        self.run.append("agent_launched", container=self.name, kind="owner", seq=self.containers,
                        container_id=str(res["container_id"])[:80])
        if self.olog.turns > 0 or self.olog.open_turn is not None:
            self.olog.push(O.RESTART_TEXT)

    def start_turn(self, kind):
        self.ensure_container()
        extra = ""
        again = self.olog.resume_turn()
        if again is not None:
            # a turn the supervisor did not see end: run it again, same events
            turn, kind, texts = again
        else:
            turn, texts = self.olog.begin_turn(kind)
        if kind == O.DONE_REFUSED:
            safefs.remove_nofollow(self.run.out_dir / "done.md")
            extra = O.done_refused_text({s.number: s.state for s in self.book.slices.values()
                                         if s.state != S.NEW and not O.given_up(s, self.book)})
        text = O.render_turn(kind, texts, extra)
        while len(text.encode("utf-8")) > owner_session.TURN_TEXT_CAP - 200 and len(texts) > 1:
            texts = O.drop_older(texts)
            if texts is None:
                break
            text = O.render_turn(kind, ["(earlier events are left out; read every "
                                        f"{O.SLICES_DIR}/<n>/status.json)"] + texts, extra)
        owner_session.write_turn_file(self.run.context_dir, turn, text)
        job = {"turn": turn, "kind": kind, "result": None, "submits": 0}
        timeout = self.turn_timeout()
        states = self.facts().states
        merged = sum(s == S.MERGED for s in states)

        def work():
            # a keep-alive that runs now ends first (seconds; never two calls
            # on the session at once), then a compact when one is due
            self.warm.join()
            if kind != O.START:
                try:
                    self.warm.compact_if_due(merged, states)
                except Exception as exc:      # never stops the turn
                    self.log(f"owner compact: skipped ({type(exc).__name__})")
            # "busy": an earlier process of this turn still holds the turn
            # lock (after a supervisor restart). Wait for it, but not longer
            # than one turn may take: a process the owner left behind can hold
            # the lock for ever.
            give_up = time.time() + timeout * 60
            while True:
                res = owner_session.run_turn(self.svc.docker, self.name, turn, timeout)
                if not res["busy"]:
                    break
                if time.time() >= give_up:
                    res = dict(res, timed_out=True, busy=False,
                               error="the turn lock was held for a whole turn time limit")
                    break
                if self._stop.wait(BUSY_RETRY_SECS):
                    break
            job["result"] = res

        job["thread"] = threading.Thread(target=work, name="fsm-owner-turn", daemon=True)
        self.log(f"owner turn {turn} ({kind}): {len(texts)} event(s)")
        self._turn = job
        job["thread"].start()

    def collect_turn(self):
        t = self._turn
        if t is None or t["thread"].is_alive():
            return
        self._turn = None
        res = t["result"]
        token, _ = self.svc.claude_token()
        tail = res["output_tail"] or ""
        if token:
            tail = tail.replace(token, "[REDACTED]")
        self.run.p("logs", f"owner-turn-{t['turn']}.log").write_text(tail)
        login_failed = (not res["ok"] and not res["timed_out"]
                        and owner_session.is_login_failure(tail))
        self.olog.end_turn(ok=res["ok"], progress=t["submits"] > 0, exit_code=res["exit_code"],
                           timed_out=res["timed_out"], seconds=res["duration_seconds"],
                           login_failed=login_failed)
        self.warm.turn_ended()
        if login_failed:
            self.run.append("note", state="owner_turn", error=LOGIN_FAILED_TEXT)
            self.log(f"owner turn {t['turn']}: {LOGIN_FAILED_TEXT}")
        self.log(f"owner turn {t['turn']} ended: exit={res['exit_code']} "
                 f"seconds={res['duration_seconds']} submits={t['submits']}"
                 f"{' ' + res['error'] if res['error'] else ''}")
        self.push_wip(f"turn {t['turn']}")

    # --- work in progress ------------------------------------------------------------------
    def push_wip(self, why):
        """Push the owner's workspace to wip_branch(epic) on GitHub, so that
        a run that crashes, fails or is stopped loses nothing the owner did:
        a later run starts from a fresh clone (snapshot.materialize_workspace)
        and is told where the branch is (deliver_wip_note).

        The workspace's own .git is never read (gitops: the agent's git
        directory is not trusted). What is pushed is a snapshot of its files,
        as a submit takes it: committed and uncommitted changes alike, one
        supervisor commit per turn. The snapshot passes the checks of a
        submit first (snapshot filters, the secret scan, the private-text
        rule); a workspace that fails one is not pushed, and the note says
        which. The parent is the branch's head on GitHub (fetched when this
        run does not have it), else the base-branch commit: every push is a
        fast-forward. It is a plain push, never forced: a branch that someone
        else moved in between rejects it, and that is a note, not an error
        of the run. Never raises.

        A private run pushes nothing (its WIP would publish unvalidated work
        early, and a WIP branch names the epic): the note says `private`, and
        the workspace stays in the run directory. So does a run whose private
        keys do not agree."""
        if self.lease_lost or not self.x.get("workspace_develop"):
            return
        if self.key_error or self.private:
            try:
                self.run.append("note", wip_push={"result": "skipped", "why": why,
                                                  "reason": "private"})
            except OSError:
                pass
            return
        try:
            result = self._push_wip()
        except sup.Interrupted:
            raise
        except Exception as exc:
            result = {"result": "error", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        result["why"] = why
        try:
            self.run.append("note", wip_push=result)
        except OSError:
            pass
        if result["result"] in ("pushed", "push_failed", "refused", "error"):
            self.log(f"work in progress ({why}): {result['result']}"
                     f"{' ' + result['sha'][:12] if result.get('sha') else ''}"
                     f"{' ' + result['error'] if result.get('error') else ''}")

    def _wip_pushed_by_run(self):
        """{sha: branch} of the WIP commits this run pushed (its notes)."""
        out = {}
        for r in self.run.records():
            w = r.get("wip_push") if r.get("type") == "note" else None
            if isinstance(w, dict) and w.get("result") == "pushed" and w.get("sha"):
                out[w["sha"]] = w.get("branch", "")
        return out

    def _wip_head(self, branch):
        """The head of `branch` on GitHub, fetched into this run's repository,
        or "" when the branch is not there."""
        current = self.remote.ls_remote(f"refs/heads/{branch}") or ""
        if not current:
            return ""
        if not _COMMIT_RE.fullmatch(current):
            raise RuntimeError("the branch head is not a commit id")
        if not self.repo.has_object(current):
            self.remote.fetch(f"+refs/heads/{branch}:refs/fsm/wip", timeout=600)
        if self.repo.rev(current) != current:
            raise RuntimeError("the branch head was not fetched")
        return current

    def _blob_at(self, tree, path):
        """The object id at `path` in `tree`, or None when it has none."""
        out = self.repo.git("rev-parse", "--verify", "--quiet", f"{tree}:{path}", check=False)
        if out.returncode != 0:
            return None
        return out.stdout.decode().strip() or None

    def _wip_lost(self, base_tree, tip, tree, current_base_tree):
        """What a push of `tree` over `tip` would hide from the next run: each
        path that `tip` changed against `base_tree` (its merge base: an add,
        an edit or a delete) where `tree` has no change of its own there: the
        blob of `base_tree` or of `current_base_tree` (the base the run is on
        now, which may have changed the same path since), or, for a path
        that `tip` added or edited, no file at all. A path that `tree`
        changed in its own way is this run's work, not a loss. A gitlink
        (.claude/tooling) is not work of the owner: a WIP snapshot never
        changes one (snapshot.filter_entries refuses it)."""
        lost = []
        for e in snapshot.diff_entries(self.repo, base_tree, self.repo.tree_of(tip)):
            if "160000" in (e.old_mode, e.new_mode):
                continue
            unchanged = {None if e.status == "A" else e.old_sha,
                         self._blob_at(current_base_tree, e.path)} - {None}
            now = self._blob_at(tree, e.path)
            if now in unchanged or (now is None and e.status != "D"):
                lost.append(e.path)
        return lost

    def _push_wip(self):
        if not Path(self.run.workspace).is_dir():
            return {"result": "no_workspace"}
        # The base the snapshot is measured against: the base-branch tip the
        # run knows now, else the one the workspace was made from. A workspace
        # on an older tip shows the newer base commits as its own changes,
        # and they can touch protected paths.
        bases = []
        for c in (self.x.get("develop"), self.x.get("workspace_develop")):
            if c and c not in bases:
                bases.append(c)
        snap = base = None
        for c in bases:
            try:
                snap = snapshot.snapshot(self.repo, self.run.path, self.run.workspace,
                                         self.repo.tree_of(c),
                                         allowlist=self.x.get("allowlist", []),
                                         extra_protected=self.x.get("gate_scripts", []),
                                         protected_reason=PROTECTED_REASON)
            except snapshot.SnapshotTooLarge as exc:
                return {"result": "refused", "error": str(exc)[:300]}
            base = c
            if not wip_blocking(snap.violations):
                break
        blocking = wip_blocking(snap.violations)
        # whatever the allowlist: never a workflow file on a pushed branch. A
        # CI file that is not pin-only (workflow_pins) is a violation rather
        # than an entry, so both are checked and named the same way.
        refused = sorted({v.path for v in blocking if v.path.startswith(WIP_REFUSED_PREFIXES)}
                         | {e.path for e in snap.entries if e.path.startswith(WIP_REFUSED_PREFIXES)})
        if refused:
            return {"result": "refused", "github": refused[:20]}
        if blocking:
            return {"result": "refused", "violations": [v.path for v in blocking][:20]}
        if not snap.entries:
            return {"result": "no_change"}
        base_tree = self.repo.tree_of(base)
        findings = self.scanner().scan_candidate(self.repo, base_tree, snap.tree, snap.entries,
                                                 scan_dir=self.run.p("scan"))
        if findings:
            return {"result": "refused", "secrets": len(findings)}
        private = self.private_text()
        copies = [e.path for e in snap.entries
                  if e.status != "D" and e.new_mode != "160000"
                  and self.blob_is_private(private, e.new_sha)]
        if copies:
            return {"result": "refused", "private": copies[:20]}
        # Where to push: the shared branch, unless its head is an earlier
        # run's work that this workspace does not have (a file there that is
        # missing here). Then this run uses a branch of its own from then on,
        # so the next run is still told of both (deliver_wip_note).
        mine = self._wip_pushed_by_run()
        shared, own = wip_branch(self.epic), run_wip_branch(self.epic, self.run.run_id)
        branch, lost, kept = shared, [], ""
        if own in mine.values():
            branch = own
        else:
            kept = self._wip_head(shared)
            if kept and kept not in mine:
                # The tip's own changes are measured against the base it was
                # built on (its merge base with this run's base), not against
                # this run's base: what the base changed since is not the
                # earlier run's work. No merge base, or git fails: keep the
                # tip (the safe side).
                mb = self.repo.out("merge-base", kept, base, check=False)
                if _COMMIT_RE.fullmatch(mb):
                    lost = self._wip_lost(self.repo.tree_of(mb), kept, snap.tree, base_tree)
                else:
                    lost = ["(no merge base with the base branch)"]
                if lost:
                    branch = own
        current = self._wip_head(branch)
        # the first commit of a run's own branch has the kept tip as its
        # parent: the history links the two runs' work
        parent = current or (kept if lost else base)
        if current and self.repo.tree_of(current) == snap.tree:
            return {"result": "unchanged", "sha": current, "branch": branch}
        msg = (f"WIP: epic {int(self.epic)} owner work in progress\n\n"
               f"The owner's workspace at the end of an owner turn, as the supervisor\n"
               f"snapshot it. Not validated; not for merge.\n\n"
               f"FSM-Run: {self.run.run_id}\n")
        sha = self.repo.commit_tree(snap.tree, [parent], msg, ident=publish.AGENT_IDENT)
        out = {"sha": sha, "parent": parent, "branch": branch}
        if lost:
            out["kept_branch"], out["kept_files"] = shared, lost[:20]
        try:
            self.remote.push(sha, branch, None)
        except gitops.GitError as exc:
            return dict(out, result="push_failed", error=str(exc)[:300])
        return dict(out, result="pushed", files=len(snap.entries))

    def stop_requested(self):
        """True when orc asked to end this run (`po-act.sh stop-run`,
        stop_request.py). The reason is recorded once, as a note with an
        `error` text that `po-act.sh run-failure` shows. The loop then ends
        the run as FAILED(stopped_by_orc): the normal end stops the owner
        container and a running turn, releases the lease and sets the
        project item Blocked."""
        reason = stop_request.read_request(self.run.path)
        if reason is None:
            return False
        if not any(r.get("type") == "note" and "stopped_by_orc" in r for r in self.run.records()):
            self.run.append("note", state="owner", stopped_by_orc=reason,
                            error=f"orc ended the run: {reason}")
            self.log(f"orc ended the run: {reason}")
        return True

    # --- the loop ----------------------------------------------------------------------------
    def loop(self):
        if self.key_error:
            # a resumed run whose run.json no longer holds together: stop
            # before anything is read from or written to GitHub
            self.log(f"private run keys: {self.key_error}")
            return T.FAILED, "private_key_mismatch"
        self.try_fetch_develop()      # after a restart GitHub may be away; the last known tip stays
        self.remove_leftover_validators()
        # a restart: nothing of the earlier process is still in hand
        for n, res in self.book.reconcile():
            self._after(n, res)
        if self.book.limited:
            self.log(f"reconcile stopped: the parent events of slices {self.book.limited} did not "
                     "settle. They are STALE now and the owner is told. See the note "
                     "reconcile_limit in the run records.")
        for s in list(self.book.slices.values()):
            if s.state == S.SNAPSHOT:
                self.stake(s.number, "bad_request", info={"reason": "interrupted"})
            self.write_status(s.number)
        self.handle_submits(stale=True)
        self.start_wakes()
        while True:
            if self.lease_lost:
                return T.FAILED, "lease_lost"
            self.collect_validation()
            self.step_slices()
            self.handle_submits()
            self.step_slices()
            self.poll_landing()
            self.handle_wakes()
            if self.stop_requested():
                return T.FAILED, STOPPED_BY_ORC
            self.collect_turn()
            if self._turn is None:
                step = O.next_step(self.facts())
                if step.step == O.REPORT:
                    return T.REPORT, ""
                if step.step == O.FAILED:
                    return T.FAILED, step.reason
                if step.step == O.TURN or self.olog.open_turn is not None:
                    try:
                        self.start_turn(step.kind or O.EVENTS)
                    except (sup.Interrupted, agent_session.CredentialLeak):
                        raise
                    except TokenUnreadable as exc:
                        # The run has work in it (this is a container that is
                        # started again). It stops as an interrupted run, not
                        # FAILED, so `dispatch resume` continues it when the
                        # host can read the token.
                        text = TOKEN_UNREADABLE_TEXT.format(why=exc.why)
                        self.run.append("note", state="owner_container", error=text)
                        self.log(text)
                        raise sup.Interrupted(f"claude_token_{exc.why}")
                    except Exception as exc:
                        self.run.append("note", error=f"{type(exc).__name__}: {str(exc)[:800]}",
                                        state="owner_container")
                        return T.FAILED, "owner_container"
                elif step.step == O.WAIT:
                    self.warm.tick()
            time.sleep(TICK_SECS)

    def shutdown(self):
        """Stop what this run started: the validators and the owner container.
        Orc wake requests left now are dropped (run_ended)."""
        self._stop.set()
        try:
            self.clear_wakes("run_ended")
        except Exception as exc:
            self.run.append("note", warning=f"wake requests not cleared: {type(exc).__name__}")
        self._kill_validators(join=60)
        try:
            owner_session.stop(self.svc.docker, self.name)
        except Exception as exc:
            self.run.append("note", warning=f"owner container not removed: {type(exc).__name__}")
        if self._turn is not None:
            self._turn["thread"].join(30)
        self.warm.join(30)

    # --- terminal handlers ----------------------------------------------------------------------
    def _keep_claim(self, name):
        text, _problem = outputs.read_nofollow(self.run.out_dir, name, DONE_CAP)
        if text and not self.scanner().scan_texts({name: text}):
            self.wtext(f"owner-{name}", outputs.sanitize(text))

    def file_followups(self):
        """out/followups.json -> fix issues with no epic parent (design §6):
        a defect found beside an epic must not grow that epic. Sanitised,
        capped and scanned like a story run's follow-ups."""
        raw, problem = outputs.read_nofollow(self.run.out_dir, "followups.json", DONE_CAP)
        if problem and problem != "absent":
            self.run.append("note", followups=f"followups.json: {problem}")
        fups, probs = outputs.parse_followups(raw or "", epic=self.epic)
        for pr_ in probs:
            self.run.append("note", followups=pr_)
        sc = self.scanner()
        private = self.private_text() if fups else None
        filed = self._followups_filed()
        for i, f in enumerate(fups):
            digest = self._followup_digest(f)
            if digest in filed or (i, None) in filed:
                # supervisor.finish runs this handler again on resume when
                # the run ended before `terminal_done`: never file twice
                self.run.append("note", followups=f"follow-up {i} already filed")
                continue
            if sc.scan_texts({"followup_title": f["title"], "followup_body": f["body"]}):
                self.run.append("note", followups=f"follow-up {i} dropped: secret scan hit")
                continue
            if private.holds_copy(f["body"]) or private.holds_copy(f["title"]):
                self.run.append("note", followups=f"follow-up {i} dropped: it holds a private file")
                continue
            if self.key_error or self.private:
                self.file_private_followup(i, f, digest)
                continue
            # The marker goes on here, after parse_followups sanitised the
            # owner's text and stripped any marker the owner wrote, so line 1
            # is always the supervisor's own (outputs.OWNER_FOLLOWUP_MARKER).
            body = f"{outputs.OWNER_FOLLOWUP_MARKER}\n\n{f['body']}"
            bf = self.wtext(f"followup-{i}.md", body)
            ok, _out = self.svc.helper.create_fix_issue_defer(f["title"], bf)
            self.run.append("note", followup=i, filed=ok, followup_sha=digest)

    def file_private_followup(self, i, f, digest):
        """A follow-up of a private run: a private draft through
        `pipeline-helper.sh file-private-fix`, line 1 the private marker
        (set here; parse_followups removed any marker the owner wrote). Only
        that verb: when it is missing or fails, nothing is filed by another
        way. The body stays in the run directory (followup-<i>.md) and the
        note says `kept`, for a person to file. A run whose private keys do
        not agree files nothing at all."""
        body = f"{PRIVATE_MARKER_LINE}\n\n{f['body']}"
        bf = self.wtext(f"followup-{i}.md", body)
        if self.key_error:
            self.run.append("note", followup=i, filed=False, kept=str(bf), followup_sha=digest)
            return
        fn = getattr(self.svc.helper, "file_private_fix", None)
        ok, half = False, ""
        if fn is not None:
            try:
                ok, half = fn(f["title"], bf)
            except (OSError, subprocess.SubprocessError):
                ok = False
        if ok:
            self.run.append("note", followup=i, filed=True, private=True, followup_sha=digest)
        elif half:
            # The draft exists, only its status is missing. It is not filed
            # again (a resume would make a second draft): a person sets the
            # status of that draft.
            self.run.append("note", followup=i, filed=False, kept=str(bf), followup_sha=digest,
                            half_draft=half)
            self.log(f"follow-up {i} of this private run was made as a draft without a "
                     f"status; its body is kept at {bf}")
        else:
            self.run.append("note", followup=i, filed=False, kept=str(bf), followup_sha=digest)
            self.log(f"follow-up {i} of this private run was not filed; its body is kept at {bf}")

    @staticmethod
    def _followup_digest(f):
        return hashlib.sha256(f"{f['title']}\0{f['body']}".encode()).hexdigest()

    def _followups_filed(self):
        """What earlier passes of file_followups filed, from the run record:
        `note` records with `followup` (index), `filed` and `followup_sha`.
        A failed filing (`filed: false`) is not counted, so a resume retries
        it. A record without `followup_sha` (written before the field
        existed) counts by index, as (index, None)."""
        done = set()
        for r in self.run.records():
            if r.get("type") != "note" or "followup" not in r:
                continue
            if r.get("filed") is True or r.get("half_draft"):
                done.add(r.get("followup_sha") or (r["followup"], None))
        return done

    def _followups_kept(self):
        """The private follow-ups that were not filed: [{path, half_made}]
        from the run record, the last note of each follow-up wins (a resume
        can file one that failed before). Paths only: no title, no body, no
        id."""
        last = {}
        for r in self.run.records():
            if r.get("type") != "note" or "followup" not in r or "filed" not in r:
                continue
            last[r.get("followup_sha") or r["followup"]] = r
        return [{"path": r["kept"], "half_made": bool(r.get("half_draft"))}
                for r in last.values() if r.get("filed") is not True and r.get("kept")]

    def fin_report(self):
        # The WIP branches stay: REPORT is not the end of the epic. The epic
        # audit can find it INCOMPLETE and a follow-up run then needs them.
        # The epic is closed by `po-act.sh audit-close <N> --verdict COMPLETE`
        # (scripts/audit_close.py), outside the supervisor.
        # TODO: delete every feature/epic-<N>-wip* branch there (wip_heads
        # names them; is_wip_branch is the match rule).
        self._keep_claim("done.md")
        self.file_followups()
        merged = sorted(s.number for s in self.book.slices.values() if s.state == S.MERGED)
        self.log(f"Epic #{self.epic}: the owner is done. Merged slices: {merged}")

    def fin_failed(self):
        # the last turn may have been cut off (a stop request, a host error)
        # before collect_turn pushed it
        self.push_wip("run end")
        self._keep_claim("blocked.md")
        self.file_followups()
        self.log(f"Epic #{self.epic} run failed ({self.x.get('final_reason', 'failed')}). "
                 f"The workspace is kept at {self.run.workspace}")

    def write_manifest(self):
        data = {
            "schema": 1, "mode": "epic", "epic": self.epic, "run_id": self.run.run_id,
            "final_state": self.state, "reason": self.x.get("final_reason", ""),
            "model": self.x.get("model", ""), "effort": self.x.get("effort", ""),
            "turns": self.olog.turns, "session_id": self.olog.session_id,
            "session_dir": self.x.get("session_dir", ""),
            "slices": [s.status() for s in sorted(self.book.slices.values(),
                                                  key=lambda s: s.number) if s.state != S.NEW],
            # private follow-ups that a person must file (orc reads this)
            "followups_kept": self._followups_kept(),
        }
        tmp = self.run.p("epic-result.json.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, self.run.p("epic-result.json"))
