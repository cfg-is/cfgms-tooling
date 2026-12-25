#!/usr/bin/env bash
# pipeline-watch.sh — event watcher for the autonomous pipeline.
#
# Replaces a fixed loop cadence with edge-triggered wake-ups.
# The loop runs as a host process and prints NOTHING while pipeline state is
# unchanged, so a quiet pipeline costs zero model tokens. Every printed line is
# one event that wakes the session; `.claude/commands/orc.md` (watch mode) maps
# each event name to the steps that event justifies running.
#
# Two probe tiers keep the poll cheap:
#   fast (default 60s)  — local only: git ls-remote, docker ps, container age,
#                         FSM run index (scripts/fsm/runindex.py rows).
#   slow (default 300s) — GitHub: board status counts, PR check rollups, and
#                         one `pipeline-helper.sh gh-usage snapshot` (silent).
#                         `project-queue.sh list-by-status` costs ~15s per call,
#                         which is why board polling is not on the fast tier.
#
# Subcommands:
#   watch                          run the loop (this is what Monitor runs)
#   record-cycle <result> [trigger]  report a finished cycle: drained | work
#   state                          print the persisted state
#   reset                          clear the state (next tick re-baselines)
#
# FSM runs (DESIGN.md §11): one supervisor run starts several agent and
# validator containers in turn, so its containers are not tracked one by one.
# `container_exited name=<agent container> run=<id> state=<STATE>` is emitted
# once, when the run reaches a terminal state (terminal_done recorded, or
# abandoned) or its run dir disappears (state=gone); `container_stalled name=<c> age_min=<m>
# run=<id> reason=heartbeat` once, when the run's heartbeat goes stale (hung)
# or its supervisor is gone without finishing (crashed);
# `protected_paths_unapproved name=<c> run=<id>` once, for a run that is not
# terminal and whose `## Protected Paths` section unlocked nothing (no
# matching approval record, scripts/fsm/protected_approval.py). Containers labelled
# with a run_id are left out of the per-container exit and age tracking.
#
# PR validator (scripts/fsm/DESIGN.md §7.1): `container_exited
# name=cfg-validate-pr-<N>` (or `name=cfg-validate-develop`) once, when a
# validator container that ran at the last fast tick is gone (its status is
# posted); `pr_head pr=<N> head=<sha>` (slow tier) once per new head of an open,
# non-draft PR, the first run only seeds the set. The `validator` status counts
# in checks_green / checks_red only while the gate is live (validator_gate_live).
#
# Held questions and Reeve hand-offs (scripts/held_watch.py): `held_new name=<file>`
# once per new file in <memory>/held/, `handoff_new name=<file>` once per new file
# in <memory>/areas/shared/handoffs/reeve/. New = a file name not in the state
# (held_seen, handoff_seen: the names already reported or recorded). An edit
# never reports a file again; a name that left the folder and came back does.
# First run (no state file): hand-off files that exist are all reported (when in
# doubt, report); held files are reported only when open by the rule of
# audit_close.open_held. A folder that does not exist counts as empty, so the
# first file in it is reported; an unreadable folder keeps its state. At most
# HELD_EVENT_LIMIT events per kind in one poll: the rest follow in the next. The
# poll lists names only; it reads file contents on the first run alone. Names
# are cut to [A-Za-z0-9._-] with `~<hash>` when changed. A start re-emits what
# its baseline found, so a restart does not lose a file.
#
# Drained shutdown: two consecutive `record-cycle drained full_cycle` reports
# mean two scheduled full cycles in a row found no work. The watcher then emits
# `EVENT stop reason=drained` and exits, ending the Monitor. Any `record-cycle
# work` resets the streak to 0. Bundle cycles never increment it — only the
# every-2h full cycle counts, so a no-op bundle cannot shut the watcher down.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
# shellcheck source=lib/atomic-lock.sh
source "${SCRIPT_DIR}/lib/atomic-lock.sh"
# Container runtime selection (docker or rootless podman); defines `docker`.
# shellcheck source=lib/container-runtime.sh
source "${SCRIPT_DIR}/lib/container-runtime.sh"
# The cfgms base branch (CFGMS_BASE_BRANCH, default main) whose tip, PRs
# and merge queue are watched. The state key and event name `develop_sha` keep
# their names: the watcher's readers parse them.
# shellcheck source=lib/base-branch.sh
source "${SCRIPT_DIR}/lib/base-branch.sh"
# The PR validator gate (validator_gate_live).
# shellcheck source=lib/validator-gate.sh
source "${SCRIPT_DIR}/lib/validator-gate.sh"
# Count the watcher's gh commands in the host usage log (host only; #172).
# shellcheck source=lib/gh-usage.sh
if [[ -f "${SCRIPT_DIR}/lib/gh-usage.sh" ]]; then source "${SCRIPT_DIR}/lib/gh-usage.sh" watcher; fi

FAST_INTERVAL="${PIPELINE_WATCH_FAST:-60}"
SLOW_INTERVAL="${PIPELINE_WATCH_SLOW:-300}"
FULL_INTERVAL="${PIPELINE_WATCH_FULL:-7200}"
STALL_MINUTES="${PIPELINE_WATCH_STALL_MIN:-90}"
DRAINED_LIMIT="${PIPELINE_WATCH_DRAINED_LIMIT:-2}"
HELD_EVENT_LIMIT="${PIPELINE_WATCH_HELD_LIMIT:-20}"

usage() {
  sed -n '2,/^set -euo pipefail$/p' "${BASH_SOURCE[0]}" | sed '$d' | sed 's/^# \{0,1\}//'
}

# ---------------------------------------------------------------- state

state_dir() {
  if [[ -n "${PO_CACHE_DIR:-}" ]]; then
    printf '%s\n' "${PO_CACHE_DIR}/watch"
  elif [[ -n "${XDG_CACHE_HOME:-}" ]]; then
    printf '%s\n' "${XDG_CACHE_HOME}/cfgms-po/watch"
  else
    printf '%s\n' "${HOME}/.cache/cfgms-po/watch"
  fi
}

STATE_DIR="$(state_dir)"

sget() { cat "${STATE_DIR}/$1" 2>/dev/null || true; }
sset() { mkdir -p "${STATE_DIR}"; printf '%s\n' "$2" > "${STATE_DIR}/$1"; }

# ---------------------------------------------------------------- probes
# Each probe honours a *_CMD env override so the test suite can run hermetically
# with no docker, no network and no gh.

probe_sha() {
  if [[ -n "${PIPELINE_WATCH_SHA_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_SHA_CMD}" || true
    return
  fi
  git -C "${REPO_ROOT}" ls-remote origin "refs/heads/${CFGMS_BASE_BRANCH}" 2>/dev/null | awk '{print $1}' || true
}

# Prints "<name><TAB><age_minutes>" per running agent container.
probe_containers() {
  if [[ -n "${PIPELINE_WATCH_CONTAINERS_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_CONTAINERS_CMD}" || true
    return
  fi
  local now name started epoch
  now="$(date +%s)"
  while read -r name; do
    [[ -n "${name}" ]] || continue
    started="$(docker inspect -f '{{.State.StartedAt}}' "${name}" 2>/dev/null)" || continue
    epoch="$(container_time_epoch "${started}")" || continue
    printf '%s\t%s\n' "${name}" "$(( (now - epoch) / 60 ))"
  done < <(container_label_rows run_id --filter name=cfg-agent- 2>/dev/null \
             | awk -F'\t' 'NF && $2 == "" {print $1}' || true)
}

# Prints "<run_id><TAB><status><TAB><state><TAB><container><TAB><age_min><TAB><key><TAB><flags>"
# per FSM run (runindex.py rows). age_min is the heartbeat age, or the age of a
# run that never beat. flags is `protected_paths_unapproved` or `-`.
probe_fsm_runs() {
  if [[ -n "${PIPELINE_WATCH_FSM_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_FSM_CMD}" || true
    return
  fi
  python3 "${SCRIPT_DIR}/fsm/runindex.py" rows 2>/dev/null || true
}

# Prints the item count for one project-board status.
probe_board() {
  local status="$1"
  if [[ -n "${PIPELINE_WATCH_BOARD_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_BOARD_CMD} \"\${status}\"" || true
    return
  fi
  "${REPO_ROOT}/.claude/tooling/scripts/project-queue.sh" list-by-status "${status}" 2>/dev/null \
    | grep -m1 '^\[' \
    | python3 -c 'import json,sys; d=sys.stdin.read().strip(); print(len(json.loads(d)) if d else 0)' \
    2>/dev/null || printf '\n'
}

# Records one GitHub rate_limit snapshot in the host usage log (#172). Its
# output is discarded: every printed line is an event, and this is not one.
probe_snapshot() {
  if [[ -n "${PIPELINE_WATCH_SNAPSHOT_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_SNAPSHOT_CMD}" >/dev/null 2>&1 || true
    return 0
  fi
  "${SCRIPT_DIR}/pipeline-helper.sh" gh-usage snapshot >/dev/null 2>&1 || true
}

# Collects the review runs whose container has ended (review_record.py
# collect): the verdict is counted and a keyed review's private-findings.md is
# copied from its outbox. Every printed line is an event and this is not one,
# so its output is discarded; a failure or a hang is left behind after 60 s.
probe_collect() {
  if [[ -n "${PIPELINE_WATCH_COLLECT_CMD:-}" ]]; then
    ( eval "${PIPELINE_WATCH_COLLECT_CMD}" ) >/dev/null 2>&1 || true
    return 0
  fi
  timeout 60 python3 "${SCRIPT_DIR}/review_record.py" collect >/dev/null 2>&1 || true
}

# Prints the names of the running PR and base-branch validator containers, or
# `?` when the runtime cannot be asked.
probe_validators() {
  if [[ -n "${PIPELINE_WATCH_VALIDATORS_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_VALIDATORS_CMD}" || true
    return
  fi
  local out
  if ! out="$(docker ps --filter name=cfg-validate- --format '{{.Names}}' 2>/dev/null)"; then
    printf '?\n'
    return
  fi
  printf '%s\n' "${out}" | grep -E '^cfg-validate-(pr-[0-9]+|develop)$' || true
}

# Prints "<pr_number><TAB><head sha>" per open, non-draft PR against the base branch.
probe_heads() {
  if [[ -n "${PIPELINE_WATCH_HEADS_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_HEADS_CMD}" || true
    return
  fi
  gh pr list --repo cfg-is/cfgms --state open --base "$CFGMS_BASE_BRANCH" --limit 100 \
    --json number,isDraft,headRefOid \
    --jq '.[] | select(.isDraft | not) | "\(.number)\t\(.headRefOid)"' 2>/dev/null || true
}

# Prints "<pr_number><TAB>success|failure|pending" per open PR against the base branch.
probe_prs() {
  if [[ -n "${PIPELINE_WATCH_PRS_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_PRS_CMD}" || true
    return
  fi
  gh pr list --repo cfg-is/cfgms --state open --base "$CFGMS_BASE_BRANCH" --limit 50 \
    --json number,isDraft,statusCheckRollup 2>/dev/null \
    | python3 -c '
import json, sys
raw = sys.stdin.read().strip()
if not raw:
    sys.exit(0)
PENDING = {"PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED", "EXPECTED", ""}
BAD = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE", "ERROR"}
GATE = sys.argv[1] == "1"
for pr in json.loads(raw):
    if pr.get("isDraft"):
        continue
    checks = pr.get("statusCheckRollup") or []
    if not GATE:
        # the validator status counts only while the gate is live
        checks = [c for c in checks if c.get("context") != "validator"]
    if not checks:
        state = "pending"
    else:
        vals = [(c.get("conclusion") or c.get("state") or c.get("status") or "").upper() for c in checks]
        if any(v in PENDING for v in vals):
            state = "pending"
        elif any(v in BAD for v in vals):
            state = "failure"
        else:
            state = "success"
    print("%s\t%s" % (pr["number"], state))
' "$(validator_gate_live && echo 1 || echo 0)" 2>/dev/null || true
}

# Prints "<pr_number><TAB>queued|open" per open PR against the base branch, drafts
# included. "queued" means the PR is in the merge queue now. Merge-queue checks
# run on a gh-readonly-queue ref, so a queue failure never shows up in the PR
# head's rollup that probe_prs tracks; this is the only view of a removal. A
# merged PR is not open and is not listed, so it cannot look like a removal.
probe_queue() {
  if [[ -n "${PIPELINE_WATCH_QUEUE_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_QUEUE_CMD}" || true
    return
  fi
  # `gh pr list --json` has no merge-queue field, so ask GraphQL for the queue
  # entries and the open PR list together. A failed call prints nothing and the
  # caller keeps its previous set.
  gh api graphql -f branch="$CFGMS_BASE_BRANCH" -f query='query($branch: String!) {
    repository(owner: "cfg-is", name: "cfgms") {
      mergeQueue(branch: $branch) { entries(first: 100) { nodes { pullRequest { number } } } }
      pullRequests(states: OPEN, baseRefName: $branch, first: 100) { nodes { number } }
    }
  }' --jq '
    .data.repository as $r
    | [$r.mergeQueue.entries.nodes[]?.pullRequest.number] as $q
    | $r.pullRequests.nodes[]
    | "\(.number)\t\(if (.number as $n | $q | index($n)) != null then "queued" else "open" end)"
  ' 2>/dev/null || true
}

# Prints the GitHub reason (lower-cased, e.g. failed_checks) of the PR's latest
# RemovedFromMergeQueueEvent, or nothing when it cannot be read.
probe_removal_reason() {
  if [[ -n "${PIPELINE_WATCH_REASON_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_REASON_CMD}" "$1" || true
    return
  fi
  gh api graphql -F num="$1" -f query='query($num: Int!) {
    repository(owner: "cfg-is", name: "cfgms") {
      pullRequest(number: $num) { timelineItems(last: 1, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT]) { nodes { ... on RemovedFromMergeQueueEvent { reason } } } }
    }
  }' --jq '.data.repository.pullRequest.timelineItems.nodes[0].reason // empty | ascii_downcase' 2>/dev/null || true
}

# Prints MERGED / CLOSED / OPEN for a PR, or nothing when unreadable.
probe_pr_state() {
  if [[ -n "${PIPELINE_WATCH_PRSTATE_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_PRSTATE_CMD}" "$1" || true
    return
  fi
  gh pr view "$1" --repo cfg-is/cfgms --json state --jq .state 2>/dev/null || true
}

# Prints the held-question and hand-off rows of scripts/held_watch.py
# ("ok<TAB>held|handoff", "held<TAB><name>", "handoff<TAB><name>"). The folders
# are the host clones of cfgms-memory and cfgms-canon, found as po-act.sh does.
probe_held() {
  if [[ -n "${PIPELINE_WATCH_HELD_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_HELD_CMD}" "$1" || true
    return
  fi
  local memory="${CFGMS_MEMORY_DIR:-${REPO_ROOT}/../cfgms-memory}"
  local canon="${CFGMS_CANON_DIR:-${REPO_ROOT}/../cfgms-canon}"
  python3 "${SCRIPT_DIR}/held_watch.py" "${memory}" "${canon}" "$1" 2>/dev/null || true
}

# ---------------------------------------------------------------- ticks

# emit — one stdout line per event. A failed write means the reader (the
# Monitor) is gone, so leave through the normal exit path and let the EXIT trap
# release watch.pid. cmd_watch ignores SIGPIPE so the failure is seen as a
# status here instead of killing the shell first.
emit() {
  printf 'EVENT %s\n' "$*" 2>/dev/null || exit 0
}

# Local-only probes. Runs every FAST_INTERVAL.
fast_tick() {
  local sha prev_sha containers names prev_names name age stalled prev_stalled

  probe_collect

  sha="$(probe_sha)"
  prev_sha="$(sget develop_sha)"
  if [[ -n "${sha}" && -n "${prev_sha}" && "${sha}" != "${prev_sha}" ]]; then
    emit "merged develop_sha=${sha}"
  fi
  [[ -n "${sha}" ]] && sset develop_sha "${sha}"

  containers="$(probe_containers)"
  names="$(printf '%s\n' "${containers}" | awk 'NF{print $1}' | sort | tr '\n' ' ')"
  prev_names="$(sget containers)"
  if [[ -n "${prev_names}" ]]; then
    for name in ${prev_names}; do
      if [[ " ${names} " != *" ${name} "* ]]; then
        emit "container_exited name=${name}"
      fi
    done
  fi
  sset containers "${names}"

  # Stall detection: report a long-running container once, not every tick.
  prev_stalled="$(sget stalled)"
  stalled=""
  while IFS=$'\t' read -r name age; do
    [[ -n "${name:-}" && -n "${age:-}" ]] || continue
    if (( age >= STALL_MINUTES )); then
      stalled+="${name} "
      if [[ " ${prev_stalled} " != *" ${name} "* ]]; then
        emit "container_stalled name=${name} age_min=${age}"
      fi
    fi
  done < <(printf '%s\n' "${containers}")
  sset stalled "${stalled}"

  validator_tick
  fsm_tick
  held_tick
}

# held_tick — `held_new` and `handoff_new` (see the header). A section whose
# `ok` row is missing was unreadable and keeps its state.
held_tick() {
  local rows kind name held_ok=0 hand_ok=0 held_cur="" hand_cur="" first_held=0 first_hand=0
  local prev_held prev_hand n_held=0 n_hand=0
  [[ -f "${STATE_DIR}/held_seen" ]] || first_held=1
  [[ -f "${STATE_DIR}/handoff_seen" ]] || first_hand=1
  prev_held="$(sget held_seen)"
  prev_hand="$(sget handoff_seen)"
  rows="$(probe_held "${first_held}")"
  while IFS=$'\t' read -r kind name; do
    case "${kind:-}" in
      ok)
        [[ "${name:-}" == "held" ]] && held_ok=1
        [[ "${name:-}" == "handoff" ]] && hand_ok=1
        ;;
      held_quiet)
        [[ "${name:-}" =~ ^[A-Za-z0-9._?~-]+$ && ${held_ok} -eq 1 ]] || continue
        held_cur+="${name} "
        ;;
      held)
        [[ "${name:-}" =~ ^[A-Za-z0-9._?~-]+$ && ${held_ok} -eq 1 ]] || continue
        if [[ " ${prev_held} " == *" ${name} "* && ${first_held} -eq 0 ]]; then
          held_cur+="${name} "
        elif (( n_held < HELD_EVENT_LIMIT )); then
          n_held=$((n_held + 1))
          held_cur+="${name} "
          emit "held_new name=${name}"
        fi
        ;;
      handoff)
        [[ "${name:-}" =~ ^[A-Za-z0-9._?~-]+$ && ${hand_ok} -eq 1 ]] || continue
        if [[ " ${prev_hand} " == *" ${name} "* && ${first_hand} -eq 0 ]]; then
          hand_cur+="${name} "
        elif (( n_hand < HELD_EVENT_LIMIT )); then
          n_hand=$((n_hand + 1))
          hand_cur+="${name} "
          emit "handoff_new name=${name}"
        fi
        ;;
    esac
  done < <(printf '%s\n' "${rows}")
  # An empty list is recorded too (the file exists, so the next file is new).
  if (( held_ok )); then sset held_seen "${held_cur}"; fi
  if (( hand_ok )); then sset handoff_seen "${hand_cur}"; fi
  return 0
}

# validator_tick — `container_exited` for a PR or base-branch validator
# container that ran at the last tick and is gone. An unreadable runtime (`?`)
# keeps the previous set.
validator_tick() {
  local rows names="" prev name
  rows="$(probe_validators)"
  [[ "${rows}" != "?" ]] || return 0
  for name in ${rows}; do
    [[ "${name}" =~ ^cfg-validate-(pr-[0-9]+|develop)$ ]] && names+="${name} "
  done
  prev="$(sget validators)"
  for name in ${prev}; do
    if [[ " ${names} " != *" ${name} "* ]]; then
      emit "container_exited name=${name}"
    fi
  done
  sset validators "${names}"
}

# heads_tick — `pr_head` once per new head of an open, non-draft PR. The first
# run only seeds the set; an empty probe (unreadable) keeps it.
heads_tick() {
  local first_run=0 rows prev num head cur=""
  [[ -f "${STATE_DIR}/pr_heads" ]] || first_run=1
  prev="$(sget pr_heads)"
  rows="$(probe_heads)"
  [[ -n "${rows}" || ${first_run} -eq 1 ]] || return 0
  while IFS=$'\t' read -r num head; do
    [[ "${num:-}" =~ ^[0-9]+$ && "${head:-}" =~ ^[0-9a-f]{40}$ ]] || continue
    cur+="${num}=${head} "
    if (( ! first_run )) && [[ " ${prev} " != *" ${num}=${head} "* ]]; then
      emit "pr_head pr=${num} head=${head}"
    fi
  done < <(printf '%s\n' "${rows}")
  sset pr_heads "${cur}"
}

# fsm_tick — run-terminal and stale-heartbeat events for FSM runs. State:
# fsm_open = "<run_id>=<container> ..." of runs not yet terminal at the last
# tick; fsm_stalled = run ids already reported stalled. A run first seen
# already terminal (a fresh watcher, or a run that started and ended between
# two ticks) emits nothing.
fsm_tick() {
  local rows prev_open prev_stalled prev_unapproved open="" stalled="" unapproved="" seen=" "
  local rid status state container age key flags entry
  rows="$(probe_fsm_runs)"
  prev_open="$(sget fsm_open)"
  prev_stalled="$(sget fsm_stalled)"
  prev_unapproved="$(sget fsm_unapproved)"
  while IFS=$'\t' read -r rid status state container age key flags; do
    [[ -n "${rid:-}" && -n "${status:-}" ]] || continue
    seen+="${rid} "
    # The run's `## Protected Paths` section unlocked nothing (no matching
    # approval record): once per run, while the run is not terminal.
    if [[ ",${flags:-}," == *",protected_paths_unapproved,"* \
          && "${status}" != "done" && "${status}" != "abandoned" ]]; then
      unapproved+="${rid} "
      if [[ " ${prev_unapproved} " != *" ${rid} "* ]]; then
        emit "protected_paths_unapproved name=${container} run=${rid}"
      fi
    fi
    if [[ "${status}" == "done" || "${status}" == "abandoned" ]]; then
      if [[ " ${prev_open} " == *" ${rid}="* ]]; then
        emit "container_exited name=${container} run=${rid} state=${state}"
      fi
      continue
    fi
    open+="${rid}=${container} "
    if [[ "${status}" == "hung" || "${status}" == "crashed" ]]; then
      stalled+="${rid} "
      if [[ " ${prev_stalled} " != *" ${rid} "* ]]; then
        emit "container_stalled name=${container} age_min=${age:-0} run=${rid} reason=heartbeat"
      fi
    fi
  done < <(printf '%s\n' "${rows}")
  for entry in ${prev_open}; do
    rid="${entry%%=*}"
    if [[ "${seen}" != *" ${rid} "* ]]; then
      emit "container_exited name=${entry#*=} run=${rid} state=gone"
    fi
  done
  sset fsm_open "${open}"
  sset fsm_stalled "${stalled}"
  sset fsm_unapproved "${unapproved}"
}

# queue_tick — emit `queue_removed` for a PR that was in the merge queue last
# tick and is still open but no longer queued. The first call only seeds the set.
queue_tick() {
  local first_run=0 rows queued="" num state prev reason seen=" "
  [[ -f "${STATE_DIR}/queue_set" ]] || first_run=1
  prev="$(sget queue_set)"
  rows="$(probe_queue)"
  while IFS=$'\t' read -r num state; do
    [[ "${num:-}" =~ ^[0-9]+$ ]] || continue
    seen+="${num} "
    [[ "${state:-}" == "queued" ]] && queued+="${num} "
  done < <(printf '%s\n' "${rows}")
  if (( ! first_run )) && [[ -n "${rows}" ]]; then
    for num in ${prev}; do
      [[ "${num}" =~ ^[0-9]+$ ]] || continue
      [[ " ${queued} " != *" ${num} "* ]] || continue
      # Still open and unqueued: removed. Gone from the open list: merged
      # (silent) or closed (a removal that also closed the PR).
      if [[ "${seen}" != *" ${num} "* && "$(probe_pr_state "${num}")" != "CLOSED" ]]; then
        continue
      fi
      reason="$(probe_removal_reason "${num}" | head -n 1)"
      [[ "${reason}" =~ ^[a-z_]+$ ]] || reason=""
      emit "queue_removed pr=${num} reason=${reason:-left_queue}"
    done
  fi
  # An unreadable probe (no rows at all) keeps the previous set rather than
  # forgetting every queued PR.
  if [[ -n "${rows}" || ${first_run} -eq 1 ]]; then
    sset queue_set "${queued}"
  fi
}

# GitHub probes. Runs every SLOW_INTERVAL.
slow_tick() {
  local status count prev num state prev_states cur_states line

  # The budget snapshot for `pipeline-helper.sh gh-usage report`: once per
  # slow tick, no event line.
  probe_snapshot

  for status in Ready Fix Failed; do
    count="$(probe_board "${status}")"
    [[ "${count}" =~ ^[0-9]+$ ]] || continue
    prev="$(sget "board_${status}")"
    if [[ -n "${prev}" && "${count}" -gt "${prev}" ]]; then
      emit "board_up status=${status} count=${count} prev=${prev}"
    fi
    sset "board_${status}" "${count}"
  done

  # First run ever: baseline the PR set silently. Without this a watcher armed
  # while a PR already sits green would wake the session for a transition that
  # happened before it was watching.
  local first_run=0
  [[ -f "${STATE_DIR}/pr_states" ]] || first_run=1
  prev_states="$(sget pr_states)"
  cur_states="$(probe_prs)"
  queue_tick
  heads_tick
  if (( first_run )); then
    sset pr_states "${cur_states}"
    return 0
  fi
  while IFS=$'\t' read -r num state; do
    [[ -n "${num:-}" && -n "${state:-}" ]] || continue
    line="$(printf '%s\n' "${prev_states}" | awk -v n="${num}" -F'\t' '$1==n{print $2}')"
    if [[ "${state}" != "pending" && "${line}" != "${state}" ]]; then
      if [[ "${state}" == "success" ]]; then
        emit "checks_green pr=${num}"
      else
        emit "checks_red pr=${num}"
      fi
    fi
  done < <(printf '%s\n' "${cur_states}")
  sset pr_states "${cur_states}"
}

# ---------------------------------------------------------------- single instance

# pid_alive <pid> — true when <pid> names a process that exists, including one
# this user cannot signal. `kill -0` fails with EPERM on a live process owned by
# another user; reading that failure as "dead" fails the guard open on a shared
# host. Only ESRCH ("No such process") means the process is gone.
pid_alive() {
  local pid="$1" err
  [[ "${pid}" =~ ^[0-9]+$ ]] || return 1
  kill -0 "${pid}" 2>/dev/null && return 0
  err="$(export LC_ALL=C; kill -0 "${pid}" 2>&1 || true)"
  [[ "${err}" == *"not permitted"* ]]
}

# claim_pidfile — the single-instance guard. Reading the pid file, checking it
# and writing it must be ONE step: done separately, two starts racing from cold
# state both read "nobody running", both write, and both emit a startup cycle
# (issue #4137). A lock file serialises the three: atomic_lock_try (bash O_EXCL
# creation) is atomic on every filesystem, unlike the mkdir binary under
# uutils coreutils; flock is not shipped with Git Bash.
claim_pidfile() {
  local lockdir="${STATE_DIR}/watch.lock" waited=0 existing rc=0
  until atomic_lock_try "${lockdir}"; do
    waited=$((waited + 1))
    if (( waited > 50 )); then
      # The critical section below takes milliseconds, so a lock older than a
      # minute belongs to a start that died inside it. Reclaim it instead of
      # locking the host out until someone deletes it by hand.
      if [[ -n "$(find "${lockdir}" -maxdepth 0 -mmin +1 2>/dev/null)" ]]; then
        rm -f "${lockdir}" 2>/dev/null || true
        waited=0
        continue
      fi
      printf 'pipeline-watch: another start holds %s\n' "${lockdir}" >&2
      return 1
    fi
    sleep 0.2
  done
  existing="$(cat "${pidfile}" 2>/dev/null || true)"
  if pid_alive "${existing}"; then
    printf 'pipeline-watch already running (pid %s)\n' "${existing}" >&2
    rc=1
  else
    # Absent, empty or naming a dead process: a crashed watcher's file is
    # reclaimed here.
    printf '%s\n' "$$" > "${pidfile}"
  fi
  rm -f "${lockdir}" 2>/dev/null || true
  return "${rc}"
}

# release_pidfile — the EXIT trap. Removes the pid file only while it still
# names this watcher; deleting another instance's claim would let the next start
# run alongside it.
release_pidfile() {
  if [[ "$(cat "${pidfile}" 2>/dev/null || true)" == "$$" ]]; then
    rm -f "${pidfile}"
  fi
}

# ---------------------------------------------------------------- orphan check

# live_ppid — the parent PID the kernel reports now. bash's $PPID is fixed at
# startup and does not follow a re-parenting.
live_ppid() {
  local stat
  if [[ -n "${PIPELINE_WATCH_LIVE_PPID_CMD:-}" ]]; then
    eval "${PIPELINE_WATCH_LIVE_PPID_CMD}"
    return
  fi
  if [[ -r "/proc/$$/stat" ]]; then
    stat="$(cat "/proc/$$/stat" 2>/dev/null || true)"
    stat="${stat##*) }"      # drop "pid (comm) "; the rest is "state ppid ..."
    stat="${stat#* }"
    printf '%s\n' "${stat%% *}"
  else
    ps -o ppid= -p "$$" 2>/dev/null | tr -d ' ' || true
  fi
}

# host_gone — true when the process that started this watcher is gone: the
# recorded parent no longer exists, or the watcher was re-parented to PID 1
# although it was not started by PID 1.
host_gone() {
  if [[ "${watch_parent}" =~ ^[0-9]+$ ]] && ! pid_alive "${watch_parent}"; then
    return 0
  fi
  if [[ "$(live_ppid)" == "1" ]]; then
    return 0
  fi
  return 1
}

# ---------------------------------------------------------------- loop

cmd_watch() {
  # NOT `local`: the EXIT trap below runs after this function has returned, so a
  # function-scoped name is already out of scope by then and `set -u` turns the
  # clean drained shutdown into an "unbound variable" exit 1 — the watcher did
  # its job, reported `EVENT stop`, and then died dirty, leaving the pid file it
  # was trying to remove. Measured on the first real drained shutdown.
  pidfile="${STATE_DIR}/watch.pid"
  # Same scoping reason: host_gone reads it on every tick.
  watch_parent="${PPID}"
  trap '' PIPE
  local now
  mkdir -p "${STATE_DIR}"
  claim_pidfile || return 1
  trap release_pidfile EXIT

  # Re-baseline the edge-triggered probes against current reality on EVERY
  # start, resume included. Replaying the gap event by event would wake the
  # session with a burst of stale lines, which is worse than the problem being
  # solved. But the baseline is a DROP, not a deferral: whatever changed while
  # the watcher was down is consumed here and never reported again. On a cold
  # start the startup cycle below covers it. On a resume nothing would, so the
  # output is captured rather than discarded and one `reason=resume_gap` cycle
  # is emitted when it is non-empty — one event for the whole gap instead of a
  # burst, and silence when nothing actually moved.
  local baseline
  baseline="$( { fast_tick; slow_tick; } 2>/dev/null || true )"
  now="$(date +%s)"

  # A restart is NOT a cold start, and it is not rare: the harness Monitor that
  # hosts this watcher caps a watch at 30 minutes, so a long-lived
  # `/orc watch` IS a chain of restarts. Resetting the persisted state on
  # each one (issue #4130) broke three things at once:
  #
  #   - every restart emitted `full_cycle reason=startup`, and each such event
  #     justifies a full §4 cycle -- measured at $1.24-$2.37 a cycle, so ~$2
  #     per half hour against a design rate of one per two hours;
  #   - `last_full` was reset to now on each start, so `now - last_full` could
  #     never reach FULL_INTERVAL (7200s) across 1800s restarts and the
  #     `reason=interval` cycle below was unreachable;
  #   - `drained_streak` was zeroed on each start, so the two consecutive
  #     drained cycles that trigger the clean shutdown could never accumulate,
  #     and the watcher ran forever on exactly the idle pipeline it exists to
  #     detect and exit on.
  #
  # So the cold-start work is gated on there being no prior state at all. A
  # recorded last_full means some earlier start already baselined and already
  # asked for its cycle; asking again is the bug.
  #
  # Deliberately NOT gated on the state being recent. Carrying a stale
  # last_full forward is what makes the interval branch below do the right
  # thing: a watcher that was down for three hours resumes, the loop's own
  # `now - last_full >= FULL_INTERVAL` test is already true, and it emits
  # `reason=interval` on the first tick. Treating stale state as a cold start
  # instead would fire the same cycle mislabelled `reason=startup` and reset
  # the drained streak with it, which is the bug wearing a different hat.
  # `reset` is the way to force a genuine cold start.
  # A last_full in the FUTURE is treated as a cold start, not a resume. Syntax
  # alone is not enough: an NTP step backwards, a suspend/resume or a VM
  # snapshot restore leaves a timestamp ahead of the clock, and `now -
  # last_full` then stays negative forever — so the interval branch below never
  # fires either, and the 2-hourly safety net is silently dead until wall-clock
  # catches up. The old code self-healed this by re-stamping last_full on every
  # start; dropping that re-stamp is what exposes it.
  local prior_full
  prior_full="$(sget last_full)"
  if [[ ! "${prior_full}" =~ ^[0-9]+$ ]] || (( prior_full > now )); then
    # Genuine cold start: no usable prior state. Ask for one cycle so arming
    # the watcher does not leave already-queued work sitting until the first
    # state change.
    sset drained_streak 0
    sset last_full "${now}"
    emit "full_cycle reason=startup"
  elif [[ -n "${baseline}" ]]; then
    # Resume that found the world already moved. One cycle covers the gap.
    sset last_full "${now}"
    local prs_green prs_red gap_line="full_cycle reason=resume_gap"
    prs_green="$(printf '%s\n' "${baseline}" | sed -n 's/^EVENT checks_green pr=\([0-9]*\)$/\1/p' | paste -sd, -)"
    prs_red="$(printf '%s\n' "${baseline}" | sed -n 's/^EVENT checks_red pr=\([0-9]*\)$/\1/p' | paste -sd, -)"
    [[ -z "${prs_green}" ]] || gap_line+=" prs_green=${prs_green}"
    [[ -z "${prs_red}" ]] || gap_line+=" prs_red=${prs_red}"
    emit "${gap_line}"
    # A queue removal during the gap is consumed by the baseline like any
    # other edge; name it here so it is reported once, not lost.
    local qline
    while IFS= read -r qline; do
      emit "${qline#EVENT }"
    done < <(printf '%s\n' "${baseline}" | grep '^EVENT queue_removed ' || true)
  fi
  # A held question or a hand-off file found by the baseline is reported on a
  # cold start and on a resume alike: the baseline already recorded it, so
  # nothing else would ever name it.
  local hline
  while IFS= read -r hline; do
    emit "${hline#EVENT }"
  done < <(printf '%s\n' "${baseline}" | grep -E '^EVENT (held_new|handoff_new) name=[A-Za-z0-9._?~-]+$' || true)

  local last_slow="${now}" streak
  while true; do
    sleep "${FAST_INTERVAL}"
    # The hosting process is gone, so nothing reads stdout. Exit through the
    # normal path so the EXIT trap releases watch.pid (issue #5098).
    if host_gone; then
      return 0
    fi
    now="$(date +%s)"

    streak="$(sget drained_streak)"
    if [[ "${streak}" =~ ^[0-9]+$ ]] && (( streak >= DRAINED_LIMIT )); then
      # Clear the streak as we stop. It has done its job, and leaving it set
      # makes the drained shutdown a STICKY TERMINAL STATE: the next arm would
      # resume (so emit no startup cycle), hit this check on its very first
      # tick, and exit again — while the start-path baseline had already
      # consumed whatever merge or board change prompted the re-arm. The
      # watcher would be dead one tick after arming with no signal why, and
      # only an out-of-band `reset` or `record-cycle work` would revive it.
      # Making the shutdown reachable (issue #4130) is what turned that from
      # unreachable into a live trap, so the re-entry path belongs with it.
      sset drained_streak 0
      emit "stop reason=drained cycles=${streak}"
      return 0
    fi

    fast_tick || true

    if (( now - last_slow >= SLOW_INTERVAL )); then
      slow_tick || true
      last_slow="${now}"
    fi

    local last_full; last_full="$(sget last_full)"
    [[ "${last_full}" =~ ^[0-9]+$ ]] || { last_full="${now}"; sset last_full "${now}"; }
    if (( now - last_full >= FULL_INTERVAL )); then
      sset last_full "${now}"
      emit "full_cycle reason=interval"
    fi
  done
}

cmd_record_cycle() {
  local result="${1:-}" trigger="${2:-bundle}" streak
  case "${result}" in
    drained|work) ;;
    *) printf 'record-cycle: result must be drained|work (got %q)\n' "${result}" >&2; return 2 ;;
  esac
  streak="$(sget drained_streak)"
  [[ "${streak}" =~ ^[0-9]+$ ]] || streak=0
  if [[ "${result}" == "work" ]]; then
    streak=0
  elif [[ "${trigger}" == "full_cycle" ]]; then
    streak=$(( streak + 1 ))
  fi
  sset drained_streak "${streak}"
  printf 'DRAINED_STREAK:%s/%s\n' "${streak}" "${DRAINED_LIMIT}"
}

cmd_state() {
  local f
  for f in develop_sha containers stalled validators pr_heads fsm_open fsm_stalled fsm_unapproved held_seen handoff_seen queue_set board_Ready board_Fix board_Failed drained_streak last_full; do
    printf '%s=%s\n' "${f}" "$(sget "${f}" | tr '\n' ' ')"
  done
}

case "${1:-}" in
  watch)        cmd_watch ;;
  tick-fast)    fast_tick ;;   # single tick, for tests
  tick-slow)    slow_tick ;;   # single tick, for tests
  tick-fsm)     fsm_tick ;;    # single FSM-runs tick, for tests
  tick-validators) validator_tick ;;  # single validator-containers tick, for tests
  tick-heads)   heads_tick ;;  # single PR-heads tick, for tests
  tick-held)    held_tick ;;   # single held-question tick, for tests
  record-cycle) shift; cmd_record_cycle "$@" ;;
  state)        cmd_state ;;
  reset)        rm -rf "${STATE_DIR}"; printf 'reset %s\n' "${STATE_DIR}" ;;
  -h|--help|"") usage ;;
  *)            printf 'unknown subcommand: %q\n' "$1" >&2; usage >&2; exit 2 ;;
esac
