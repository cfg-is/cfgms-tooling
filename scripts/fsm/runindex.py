#!/usr/bin/env python3
"""
runindex: read-only view of FSM runs for the host-side consumers (DESIGN.md
§11, §12): po-act.sh launch/status/resume, preflight, pipeline-watch,
capacity, cleanup and `agent-dispatch.sh fsm-status`.

Every run is classified from its run dir, never from container state:

  done      `terminal_done` recorded: the supervisor finished every terminal
            side effect (manifest, ledger, lease release)
  live      the run lock is held and the heartbeat is fresh
  hung      the run lock is held but the heartbeat is stale
  starting  no lock and no heartbeat yet, run dir younger than the start grace
            (`supervisor.py run` creates the dir, snapshots the tooling and
            re-execs before it takes the lock)
  crashed   not done, not locked, past the start grace: resumable with
            `po-act.sh dispatch resume` (which re-runs the PREPARE gates)
  abandoned terminal without finishing: `supervisor.py abandon` recorded it
            (the work finished elsewhere: story closed, PR merged or closed,
            item Done), or the run stayed crashed past
            CFGMS_FSM_CRASHED_TTL_HOURS (24 h). Treated like done.

In flight = live, hung or starting. Unfinished = in flight or crashed. A
cycle must neither launch a second run for an unfinished key nor reap an
unfinished run's containers, session dirs, trust dirs or run dir.

Usage:
  runindex.py list [--json]
  runindex.py rows                         TSV for pipeline-watch: run_id status state
                                           container age_min key flags (flags:
                                           protected_paths_unapproved or -)
  runindex.py show <RUN_ID>
  runindex.py launch-status <RUN_ID>
  runindex.py in-flight-keys
  runindex.py find [--key K] [--item-id I]  unfinished runs for a key / item
  runindex.py reserved [--running-run-ids ID,ID...]
                                           in-flight runs that hold a capacity
                                           reservation (see `reserves`)
  runindex.py protected-sessions
  runindex.py gc [--retention-hours H] [--trust-retention-hours H] [--dry-run]

Environment: CFGMS_FSM_RUNS_DIR (runs base), CFGMS_FSM_STALE_SECS (heartbeat
staleness, default 300), CFGMS_FSM_START_GRACE_SECS (default 120),
CFGMS_AGENT_SESSIONS_BASE, CFGMS_AGENT_TRUST_BASE,
CFGMS_AGENT_MEM_WARMUP_SECONDS (the idle window of `reserved`, default 600).
"""

import argparse
import calendar
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import retry_rule                    # noqa: E402
import safefs                        # noqa: E402
import state as statemod             # noqa: E402
import validator                     # noqa: E402

TERMINAL = ("REPORT", "NO_OP", "REFUSED", "FAILED")
IN_FLIGHT = ("live", "hung", "starting")
UNFINISHED = IN_FLIGHT + ("crashed",)
FINISHED = ("done", "abandoned")
STALE = ("hung", "crashed")


def crashed_ttl_secs():
    try:
        return float(os.environ.get("CFGMS_FSM_CRASHED_TTL_HOURS", "24")) * 3600
    except ValueError:
        return 24 * 3600.0


def fsm_trust_base(trust_base=None):
    """Per-session trust dirs the FSM owns (agent_session.trust_file). Review,
    interactive and other launches keep theirs directly under the trust base
    and are never touched here."""
    return Path(trust_base or os.environ.get("CFGMS_AGENT_TRUST_BASE")
                or Path.home() / ".cache" / "cfgms-agent-trust") / "fsm"


def failed_epic_retention_secs():
    """How long the run dir of a FAILED epic run is kept. Its workspace holds
    the owner's work that no pull request has: a story run pushes that as a
    WIP draft, an epic run does not do so yet."""
    try:
        return float(os.environ.get("CFGMS_FSM_FAILED_EPIC_RETENTION_HOURS", "336")) * 3600
    except ValueError:
        return 336 * 3600.0


def stale_secs():
    try:
        return float(os.environ.get("CFGMS_FSM_STALE_SECS", "300"))
    except ValueError:
        return 300.0


def start_grace_secs():
    try:
        return float(os.environ.get("CFGMS_FSM_START_GRACE_SECS", "120"))
    except ValueError:
        return 120.0


def container_for(mode, target, epic=None):
    """Agent container name of a run (agent_session.container_name; the owner
    container of an epic run, owner_session.container_name)."""
    if mode == "epic":
        return f"cfg-owner-{epic}" if epic else ""
    if not target:
        return ""
    if mode == "fix-pr":
        return f"cfg-agent-pr-fix-{target}"
    if mode == "resolve-conflict":
        return f"cfg-agent-resolve-conflict-{target}"
    if mode == "item":
        return f"cfg-agent-item-{target}"
    return f"cfg-agent-{target}"


def idle_window_secs():
    """The window of `reserves`: CFGMS_AGENT_MEM_WARMUP_SECONDS, the same
    setting and the same rule as the memory gate of agent-dispatch.sh (a
    finite number > 0; any other value uses the default 600). The default
    stays 600 here while the memory gate's is 300 (Issue #149): a run
    between containers (a clone build, a sync) can take longer than 300 s
    and must keep its reservation until it starts its container."""
    raw = os.environ.get("CFGMS_AGENT_MEM_WARMUP_SECONDS")
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return 600.0
    return v if math.isfinite(v) and v > 0 else 600.0


# state.jsonl records that do not show the run moving: the supervisor writes
# them while it waits (a lease renewal every 30 min, a warning noted while it
# polls a pull request, an interrupt). Every other record type, a future one
# too, is activity: a transition, an owner turn or event, a container or
# validator start, a slice step, a publish step, a snapshot, a checkpoint.
PASSIVE_RECORDS = ("lease", "note")


def _ts_epoch(ts):
    """Epoch seconds of a record's `ts` (state.now_iso), or None."""
    try:
        return float(calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError, OverflowError):
        return None


def last_moved(recs, created, lock_mtime, now):
    """When the run last moved: its newest activity record, the creation of
    its run dir, or the time its supervisor took the run lock (a resume goes on
    from a state between containers before it records anything). An activity
    record whose time cannot be read counts as now."""
    t = max(x for x in (created, lock_mtime) if x is not None)
    for rec in recs:
        if rec.get("type") in PASSIVE_RECORDS:
            continue
        ts = _ts_epoch(rec.get("ts"))
        t = max(t, now if ts is None else ts)
    return t


def reserves(r, running_ids=()):
    """True when an in-flight run holds a capacity reservation (a slot, and in
    the live memory mode a burst). An in-flight run between containers
    (PREPARE, SNAPSHOT, SYNC, PUBLISH, ...) starts its next agent or validator
    without asking the gate again, so it keeps a reservation. A run whose
    container runs is counted as running instead. A run that has not moved for
    longer than the window (idle_window_secs) waits for an outside signal (an
    epic run waits for a pull request signal before it starts its owner
    container again): it holds no reservation. A run whose state file cannot
    be read is never idle.

    An epic run with a slice in VALIDATE whose validator has not started
    (validate_waiting) keeps its reservation however long it waits: it waits
    for capacity, not for an outside signal, and retries every 30 s. Without
    it every cycle starts new owners into the free slots first and the
    validator of a live run starves."""
    return (r["status"] in IN_FLIGHT and r["run_id"] not in running_ids
            and (not r["idle"] or r.get("validate_waiting", False)))


def validate_waiting(recs, lock_mtime=None):
    """True when an epic run has a slice whose last slice_transition is to
    VALIDATE and no validate_start for that slice and round follows it: the
    validator waits for capacity (fsm/epic.py start_validation). describe()
    counts it only for a live run: a hung run's validator may never start. A
    validate_start written before the supervisor took the run lock belongs to
    a supervisor that is gone (a resume starts the validator again), so it
    does not count."""
    last = {}       # slice -> (round, started)
    for rec in recs:
        typ = rec.get("type")
        if typ == "slice_transition":
            last[rec.get("slice")] = (rec.get("round"), rec.get("to") != "VALIDATE")
        elif typ == "validate_start":
            n = rec.get("slice")
            if n not in last or last[n][0] != rec.get("round"):
                continue
            ts = _ts_epoch(rec.get("ts"))
            if lock_mtime is not None and ts is not None and ts + 1 < lock_mtime:
                continue
            last[n] = (last[n][0], True)
    return any(not started for _rnd, started in last.values())


def validate_waiting_since(recs, lock_mtime=None):
    """When the slice that waits longest for its validator went to VALIDATE
    (epoch), or None. The same slices as validate_waiting: a validate_start
    from before the lock does not count, so a resumed run keeps its place."""
    last = {}       # slice -> (round, since or None)
    for rec in recs:
        typ = rec.get("type")
        n, ts = rec.get("slice"), _ts_epoch(rec.get("ts"))
        if typ == "slice_transition":
            last[n] = (rec.get("round"), ts if rec.get("to") == "VALIDATE" else None)
        elif typ == "validate_start" and n in last and last[n][0] == rec.get("round"):
            if lock_mtime is None or ts is None or ts + 1 >= lock_mtime:
                last[n] = (last[n][0], None)
    return min((since for _rnd, since in last.values() if since is not None), default=None)


def validators_running(recs, lock_mtime=None):
    """How many validators of an epic run run now: `validate_start` records
    with no `validate` record of the same validate_seq. A start written
    before the supervisor took the run lock belongs to a supervisor that is
    gone (a resume removes its container), so it does not count."""
    open_seqs = set()
    for rec in recs:
        typ = rec.get("type")
        if typ == "validate_start":
            ts = _ts_epoch(rec.get("ts"))
            if lock_mtime is not None and ts is not None and ts + 1 < lock_mtime:
                continue
            open_seqs.add(rec.get("validate_seq"))
        elif typ == "validate":
            open_seqs.discard(rec.get("validate_seq"))
    return len(open_seqs)


def first_validator_waiting(runs, exclude=""):
    """The run ids of live epic runs (not `exclude`) that have a slice
    waiting for its validator and no validator running. A run that already
    has one starts no second validator while such a run waits
    (fsm/epic.py start_validation): the first validator of every run comes
    before the second of any."""
    return [r["run_id"] for r in runs
            if r.get("run_id") != exclude and r.get("mode") == "epic"
            and r.get("validate_waiting") and not r.get("validators_running")]


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def describe(run_id, base=None, now=None):
    """One run as a dict, or None when the run dir has no run.json."""
    now = time.time() if now is None else now
    try:
        run = statemod.RunDir(run_id, base=base)
    except ValueError:
        return None
    if not run.exists():
        return None
    params_unreadable = False
    try:
        params = run.params()
    except (OSError, ValueError):
        params, params_unreadable = {}, True
    try:
        recs = run.records()
        state_unreadable = False
    except (OSError, UnicodeDecodeError):
        # never read as idle (`reserves`), never as done or abandoned
        recs, state_unreadable = [], True
    state, reason, frm = "PREPARE", "", ""
    refused_deferred = None
    unapproved = None
    for rec in recs:
        if rec.get("type") == "note" and isinstance(rec.get("protected_paths_unapproved"), str):
            unapproved = rec["protected_paths_unapproved"]
        if rec.get("type") == "transition":
            state, reason, frm = rec.get("to", state), rec.get("reason") or "", rec.get("frm", "")
        elif rec.get("type") == "note" and isinstance(rec.get("refused_deferred"), bool):
            refused_deferred = rec["refused_deferred"]
    ended = [r for r in recs if r.get("type") == "terminal_done"]
    done = bool(ended)
    abandoned = [r for r in recs if r.get("type") == "abandoned"]
    launched = [r for r in recs if r.get("type") == "agent_launched"]
    gates_passed = any(r.get("type") == "transition" and r.get("frm") == "PREPARE"
                       and r.get("event") == "gates_ok" for r in recs)
    locked = run.is_locked()
    hb = run.heartbeat_age()
    created = _mtime(run.p("run.json")) or now
    last = max([t for t in (_mtime(run.state_file), _mtime(run.p("heartbeat")), created) if t])
    if abandoned:
        status = "abandoned"
        state, reason = "ABANDONED", abandoned[-1].get("reason") or reason
    elif done:
        status = "done"
    elif locked:
        status = "live" if (hb is not None and hb < stale_secs()) else "hung"
    elif hb is None and now - created < start_grace_secs():
        status = "starting"
    elif not state_unreadable and now - last >= (failed_epic_retention_secs()
                                                 if params.get("mode") == "epic"
                                                 else crashed_ttl_secs()):
        # An unreadable state file (EACCES, EIO) is never aged into
        # "abandoned": gc would delete a run nobody could read. It stays
        # "crashed" until a person looks.
        # An epic run lives for days and its owner's work is in its run dir: a
        # host that was down over a weekend must find it resumable.
        status = "abandoned"
        state, reason = "ABANDONED", "crashed_ttl"
    else:
        status = "crashed"
    moved = last_moved(recs, created, _mtime(run.p("lock")), now)
    idle = (not state_unreadable) and now - moved >= idle_window_secs()
    # only a live run (lock held, heartbeat fresh): a hung run's validator
    # may never start, and its slot must not be held for ever
    vwait = status == "live" and validate_waiting(recs, _mtime(run.p("lock")))
    vrunning = validators_running(recs, _mtime(run.p("lock"))) if status == "live" else 0
    mode = params.get("mode", "")
    target = params.get("target", "")
    return {
        "run_id": run_id, "key": params.get("key") or "", "mode": mode, "target": target,
        "issue": params.get("issue"), "pr": params.get("pr"), "item_id": params.get("item_id"),
        "branch": params.get("branch") or "", "lease_key": params.get("lease_key") or "",
        "container": container_for(mode, target, params.get("epic")), "state": state, "from": frm,
        "reason": reason, "status": status, "locked": locked,
        # a REFUSED run: True when it was a deferral (tried again later),
        # False when not; None when the run is not REFUSED or did not record
        # it (an epic run records it, fsm/epic.py)
        "refused_deferred": refused_deferred if state == "REFUSED" else None,
        "heartbeat_age": None if hb is None else round(hb, 1),
        "agent_launched": bool(launched), "sessions": len(launched),
        "gates_passed": gates_passed, "created": created, "last_activity": last,
        # newest activity (last_moved): lease and note records do not count.
        # idle: nothing moved for longer than CFGMS_AGENT_MEM_WARMUP_SECONDS,
        # so the run holds no capacity reservation (`reserves`)
        "last_moved": moved, "idle": idle,
        # a slice in VALIDATE whose validator waits for capacity: the run
        # keeps its reservation even when idle (`reserves`)
        "validate_waiting": vwait,
        # since when (epoch; validator_queue.py), None when none waits
        "validate_waiting_since": (validate_waiting_since(recs, _mtime(run.p("lock")))
                                   if vwait else None),
        # validators of a live run running now (validators_running)
        "validators_running": vrunning,
        # state.jsonl could not be read: state and records are not known
        "state_unreadable": state_unreadable,
        # when the supervisor recorded the end of the run (ISO, UTC). None while
        # it runs, and for a run that was abandoned with no recorded end
        "ended_at": (ended[-1].get("ts") or None) if ended else None,
        "path": str(run.path),
        # run.json could not be read: mode, key and target are not known
        "params_unreadable": params_unreadable,
        # an epic run that orc started as a retry after a FAILED run
        # (`dispatch --epic ... --retry flake|diagnosed`, run.json `retry`):
        # {kind, diagnosis, change, note_sha256, prior_run_id}; None for a
        # run that a person started (retry_rule.retry_of_params)
        "retry": retry_rule.retry_of_params(params),
        # orc's escalation of this FAILED run to a person (`po-act.sh
        # escalate`, <run dir>/escalation.json): {reason, detail, at}; None
        # when there is none (retry_rule.escalation_of)
        "escalation": retry_rule.escalation_of(run.path) if mode == "epic" else None,
        # orc's record that the item of this FAILED run waits for a fix issue
        # (`po-act.sh retry-wait`, <run dir>/retry-wait.json): {fix, at}; None
        # when there is none (retry_rule.wait_of)
        "retry_wait": retry_rule.wait_of(run.path) if mode == "epic" else None,
        # "ready" or "flag": a run that a person started after a FAILED run
        # (po-act.sh dispatch --epic: item at Ready, or --person-start)
        "person_start": retry_rule.person_start_of(params),
        # an epic run whose `## Protected Paths` section has no matching
        # approval record (fsm/epic.py, fsm/protected_approval.py): the text
        # names `pipeline-helper.sh approve-protected <n> <sha256>`; None otherwise
        "protected_paths_unapproved": unapproved,
    }


def list_runs(base=None, now=None):
    base = Path(base) if base else statemod.runs_base()
    out = []
    try:
        names = sorted(os.listdir(base))
    except FileNotFoundError:
        return out
    for name in names:
        if name in ("active", "launch-logs") or name.startswith("."):
            continue
        if not (base / name / "run.json").is_file():
            continue
        d = describe(name, base=base, now=now)
        if d:
            out.append(d)
    return out


def in_flight(runs):
    return [r for r in runs if r["status"] in IN_FLIGHT]


def unfinished(runs):
    return [r for r in runs if r["status"] in UNFINISHED]


def launch_status(run_id, base=None):
    """One token for po-act's launch wait:
      LAUNCHED:<container>   an agent container was started
      AGENTLESS:<state>      gates passed and the run moved on without an agent
                             (resolve-conflict: PREPARE -> SYNC)
      TERMINAL:<state>:<reason>
      GATES_OK               gates passed, the first agent not launched yet
      PREPARE                still in PREPARE
      NOREC                  no run.json yet
    """
    d = describe(run_id, base=base)
    if d is None:
        return "NOREC"
    if d["agent_launched"]:
        return f"LAUNCHED:{d['container']}"
    if d["state"] in TERMINAL:
        return f"TERMINAL:{d['state']}:{d['reason'] or ''}"
    if d["gates_passed"]:
        # OWNER: an epic run has passed its gates and starts the owner
        # container before the first turn
        if d["state"] not in ("PREPARE", "AGENT", "OWNER"):
            return f"AGENTLESS:{d['state']}"
        return "GATES_OK"
    return "PREPARE"


def find_unfinished(runs, key=None, item_id=None):
    """Runs that are not `done` and match `key` (run key or lease key) or
    `item_id`: a launch for the same work must not start beside them."""
    out = []
    for r in runs:
        if r["status"] in FINISHED:
            continue
        if (key and key in (r["key"], r["lease_key"])) or (item_id and item_id == r["item_id"]):
            out.append(r)
    return out


def protected_session_dirs(runs, sessions_base=None):
    """Session dir names (<container>-<seq>) of unfinished runs (crashed included)."""
    base = Path(sessions_base or os.environ.get("CFGMS_AGENT_SESSIONS_BASE")
                or Path.home() / ".cache" / "cfgms-agent-sessions")
    live_ids = {r["run_id"] for r in unfinished(runs)}
    out = []
    try:
        names = sorted(os.listdir(base))
    except FileNotFoundError:
        return out
    for name in names:
        meta = base / name / "meta.json"
        if os.path.islink(base / name) or not meta.is_file() or os.path.islink(meta):
            continue
        try:
            rid = json.loads(meta.read_text()).get("run_id")
        except (OSError, ValueError):
            continue
        if rid in live_ids:
            out.append(name)
    return out


#: The folders of a retained run dir (retry_rule.retained_run_ids) that gc
#: removes past the retention: the repository, the workspace and the scratch.
#: run.json, state.jsonl, logs/, out/, context/ and the records stay.
RETAINED_RUN_DROP = ("R", "A", "validate", "cache", "scan", "tooling")


def gc(base=None, retention_hours=24.0, trust_retention_hours=24.0, dry_run=False, now=None,
       trust_base=None, validator_root=None):
    """Remove only what belongs to finished runs. Returns output lines.

    - run dirs: `done` or `abandoned`, not locked, last activity older than
      retention. An epic run that did not end in REPORT is kept for
      CFGMS_FSM_FAILED_EPIC_RETENTION_HOURS (default 336): its workspace is
      the only copy of the owner's unpublished work.
      A run of the history window of an epic whose last run ended FAILED
      (retry_rule.retained_run_ids: orc diagnoses it, or a person has its
      escalation) is never removed: past the retention only its big folders
      go (R/, A/, validate/, cache/, scan/, tooling/), and its records and
      logs stay (CLEANED:fsm-run-workspace:<id>:<state>).
    - the `cache/` dir (validator build cache) of a `done` or `abandoned`,
      not locked run still inside retention: the supervisor drops it at the
      terminal state; this covers a supervisor that died before doing so
    - active/<key> entries naming a missing or done run
    - FSM trust dirs (<trust base>/fsm/<container>-<seq>, the per-session
      .claude.json) older than the trust retention whose container is not an
      unfinished run's; review / interactive trust dirs are never touched
    - validator shared-cache generations (<validator root>/shared/<gen>, the
      root defaults to validator.validator_home()) no run has used for
      CFGMS_VALIDATOR_SHARED_KEEP_HOURS, by the same rule a validator start
      uses (validator.prune_shared): CLEANED:validator-shared:<gen>:<bytes>
    - the go-build cache of every remaining generation over
      CFGMS_VALIDATOR_SHARED_MAX_GB (default 60, 0 = off): the files with the
      oldest mtime go first down to 80% of the limit, none changed in the last
      2 hours (validator.trim_shared): CLEANED:validator-shared-size:<gen>:<bytes>
    Nothing of a live, hung, starting or crashed run is touched: a crashed run
    is resumable and keeps its run dir until a resume finishes it or it is
    abandoned.
    """
    now = time.time() if now is None else now
    base = Path(base) if base else statemod.runs_base()
    lines = []
    runs = list_runs(base, now=now)
    by_id = {r["run_id"]: r for r in runs}
    retained = retry_rule.retained_run_ids(runs)
    for r in runs:
        if r["status"] not in FINISHED or r["locked"]:
            continue
        keep = retention_hours * 3600
        if r["mode"] == "epic" and r["state"] != "REPORT":
            keep = max(keep, failed_epic_retention_secs())
        if now - r["last_activity"] < keep:
            # retained for diagnosis; its validator cache is not needed for that
            cache = Path(r["path"]) / "cache"
            if os.path.lexists(cache):
                if not dry_run:
                    safefs.remove_tree(cache)
                if dry_run or not os.path.lexists(cache):
                    lines.append(f"CLEANED:fsm-run-cache:{r['run_id']}:{r['state']}")
            continue
        if r["run_id"] in retained:
            # orc's retry history and the failure that it reads
            big = [Path(r["path"]) / d for d in RETAINED_RUN_DROP
                   if os.path.lexists(Path(r["path"]) / d)]
            if big:
                if not dry_run:
                    for d in big:
                        if os.path.islink(d) or not os.path.isdir(d):
                            safefs.remove_nofollow(d)
                        else:
                            safefs.remove_tree(d)
                lines.append(f"CLEANED:fsm-run-workspace:{r['run_id']}:{r['state']}")
            continue
        if not dry_run:
            shutil.rmtree(r["path"], ignore_errors=True)
        lines.append(f"CLEANED:fsm-run:{r['run_id']}:{r['state']}")
    active = base / "active"
    try:
        keys = sorted(os.listdir(active))
    except FileNotFoundError:
        keys = []
    for key in keys:
        if key.endswith(".tmp"):
            continue
        rid = statemod.active_run(key, base=base)
        r = by_id.get(rid or "")
        if r is None or r["status"] in FINISHED:
            if not dry_run:
                try:
                    (active / key).unlink()
                except OSError:
                    pass
            lines.append(f"CLEANED:fsm-active:{key}")
    logs = base / "launch-logs"
    try:
        lnames = sorted(os.listdir(logs))
    except FileNotFoundError:
        lnames = []
    for name in lnames:
        p = logs / name
        mt = _mtime(p)
        if mt is None or now - mt < retention_hours * 3600 or not p.is_file() or p.is_symlink():
            continue
        if not dry_run:
            try:
                p.unlink()
            except OSError:
                pass
        lines.append(f"CLEANED:fsm-launch-log:{name}")
    tbase = fsm_trust_base(trust_base)
    live_containers = {r["container"] for r in unfinished(runs) if r["container"]}
    try:
        tnames = sorted(os.listdir(tbase))
    except FileNotFoundError:
        tnames = []
    for name in tnames:
        p = tbase / name
        owner = name.rsplit("-", 1)[0] if "-" in name else name
        if owner in live_containers:
            continue
        mt = _mtime(p)
        if mt is None or now - mt < trust_retention_hours * 3600:
            continue
        if not dry_run:
            if os.path.islink(p) or not os.path.isdir(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass
            else:
                shutil.rmtree(p, ignore_errors=True)
        lines.append(f"CLEANED:fsm-trust:{name}")
    for gen, freed in validator.prune_shared(now=now, root=validator_root, dry_run=dry_run):
        lines.append(f"CLEANED:validator-shared:{gen}:{freed}")
    try:
        for gen, freed in validator.trim_shared(now=now, root=validator_root, dry_run=dry_run):
            lines.append(f"CLEANED:validator-shared-size:{gen}:{freed}")
    except Exception:
        pass
    return lines


def _fmt_age(v):
    return "-" if v is None else f"{int(v)}s"


#: The flag of a run whose `## Protected Paths` section unlocked nothing
#: (no matching approval record, fsm/protected_approval.py).
UNAPPROVED_FLAG = "protected_paths_unapproved"


def _flags(r):
    """The `rows` flags column: UNAPPROVED_FLAG or `-`."""
    return UNAPPROVED_FLAG if r.get("protected_paths_unapproved") else "-"


def _reason_column(r):
    """The REASON column of `list`: the run's reason, with UNAPPROVED_FLAG
    added when its Protected Paths section unlocked nothing."""
    parts = [p for p in ((r.get("reason") or ""),
                         UNAPPROVED_FLAG if r.get("protected_paths_unapproved") else "") if p]
    return ",".join(parts) or "-"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="runindex.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--json", action="store_true")
    sub.add_parser("rows")
    sh = sub.add_parser("show")
    sh.add_argument("run_id")
    lst = sub.add_parser("launch-status")
    lst.add_argument("run_id")
    sub.add_parser("in-flight-keys")
    fd = sub.add_parser("find")
    fd.add_argument("--key")
    fd.add_argument("--item-id")
    rv = sub.add_parser("reserved")
    rv.add_argument("--running-run-ids", default="")
    sub.add_parser("protected-sessions")
    g = sub.add_parser("gc")
    g.add_argument("--retention-hours", type=float,
                   default=float(os.environ.get("CFGMS_FSM_RUN_RETENTION_HOURS", "24")))
    g.add_argument("--trust-retention-hours", type=float,
                   default=float(os.environ.get("CFGMS_FSM_TRUST_RETENTION_HOURS", "24")))
    g.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    if a.cmd == "list":
        runs = list_runs()
        if a.json:
            print(json.dumps(runs, indent=2))
            return 0
        if not runs:
            print("FSM_RUNS:none")
            return 0
        print("RUN_ID\tSTATUS\tSTATE\tMODE\tTARGET\tCONTAINER\tHEARTBEAT\tSESSIONS\tREASON")
        for r in runs:
            print("\t".join([r["run_id"], r["status"], r["state"], r["mode"], str(r["target"]),
                             r["container"], _fmt_age(r["heartbeat_age"]), str(r["sessions"]),
                             _reason_column(r)]))
        return 0
    if a.cmd == "rows":
        for r in list_runs():
            hb = r["heartbeat_age"]
            age_min = int((hb if hb is not None else time.time() - r["created"]) // 60)
            print("\t".join([r["run_id"], r["status"], r["state"], r["container"] or "-",
                             str(age_min), r["key"] or "-", _flags(r)]))
        return 0
    if a.cmd == "show":
        try:
            d = describe(a.run_id)
        except Exception as exc:          # unreadable index: callers fail safe
            print(json.dumps({"run_id": a.run_id, "status": "unknown", "error": type(exc).__name__}))
            return 1
        if d is None:
            # no run dir: `missing` (not `unknown`, which means the index
            # could not be read)
            print(json.dumps({"run_id": a.run_id, "status": "missing", "error": "unknown run"}))
            return 1
        print(json.dumps(d, indent=2))
        return 0
    if a.cmd == "launch-status":
        print(launch_status(a.run_id))
        return 0
    if a.cmd == "in-flight-keys":
        for r in in_flight(list_runs()):
            if r["key"]:
                print(r["key"])
        return 0
    if a.cmd == "find":
        for r in find_unfinished(list_runs(), key=a.key, item_id=a.item_id):
            print(f"{r['run_id']}\t{r['status']}\t{r['state']}")
        return 0
    if a.cmd == "reserved":
        running = {x for x in a.running_run_ids.split(",") if x}
        # the asking run (its own PREPARE capacity gate) is not a reservation
        if os.environ.get("CFGMS_FSM_RUN_ID"):
            running.add(os.environ["CFGMS_FSM_RUN_ID"])
        print(sum(1 for r in list_runs() if reserves(r, running)))
        return 0
    if a.cmd == "protected-sessions":
        for name in protected_session_dirs(list_runs()):
            print(name)
        return 0
    if a.cmd == "gc":
        for line in gc(retention_hours=a.retention_hours,
                       trust_retention_hours=a.trust_retention_hours, dry_run=a.dry_run):
            print(line)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
